'use client';

// Semantic review, segmented runs and manual splitting for the review workbench (W2).
// Thin React view layer over lib/workbench-controller.ts.
import { memo, useCallback, useDeferredValue, useEffect, useLayoutEffect, useMemo, useRef, useState, type MutableRefObject, type ReactNode } from 'react';
import { createRawTextMapper, isBmpText, scalarLength, scalarToRawUtf16, type RawTextMapper } from '../../lib/editor-coords';
import { SEGMENT_LIMIT } from '../../lib/segmentation.ts';
import {
  classifyFailure, isQuotaPause, itemDisplayState, runDisplayState, runProgress,
} from '../../lib/semantic-run.js';
import {
  TERM_GROUP_FILTERS, filterTermGroups, groupTermOccurrences, isLong, restorableHistory, sessionReviewFeatures, splitAmbiguousSegments,
  summarizeTermCandidates, termGroupCounts, termPlan, termSegments, uncheckedTermSegments,
} from '../../lib/long-review.ts';
import { layerTwoRows, structureViews } from '../../lib/structure-layer';
import {
  CAPABILITY_PROMPT_REFERENCES,
  CAPABILITY_SEMANTIC_REVIEW, CAPABILITY_TRANSLATION_CONTEXT, SEMANTIC_CATEGORIES,
} from '../../lib/semantic-review.js';
import { PromptReferencesPanel } from './prompt-references-panel';
import { RepairPreviewBox } from './review-layers';
import { isHandled, issueStatus, semanticSegmentViews } from '../../lib/semantic-state.js';
import { pairShape, singleBreaks, splitLayout } from '../../lib/manual-split.ts';
import { categoryLabel, labelJoiner } from '../../lib/dictionary-labels';
import { highlightSegments } from '../../lib/review-report.js';
import { compactScalarContext } from '../../lib/review-navigation.js';
import { failureDetails, fill, msg } from '../../lib/messages';
import { semanticMsg, type SemanticMessages } from '../../lib/semantic-messages';
import type { PoolView } from '../../lib/runtime-store';
import { numberLocale, type UiLanguage } from '../../lib/ui-language';
import { longExportRows as rowsOf } from '../../lib/workbench-persistence';
import { historyEntryMatchesLive, isRunActive, liveSegmentMatchesView, PRECEDENTS_DEFAULT_ON, type WorkbenchController, type WorkbenchSnapshot } from '../../lib/workbench-controller';
import type { Decision, Draft, LongCtx, LongState, Pair, PairView, Placed, PromptReferenceRecord, RecordView, Region, RunItem, RunState, SemanticDecisionKind, SemanticState, Span } from '../../lib/workbench-model';
import { findMatchingTermbaseEntry, type TermbaseDirection, type TermbaseEntry } from '../../lib/termbase';
export { PRECEDENTS_DEFAULT_ON };
export type { Commit, Draft, LongState, SemanticState, SessionBasis } from '../../lib/workbench-model';

// "上一条（K）" as its label and its keyboard key; phones, which have no such key, hide the key.
function withShortcut(label: string): ReactNode {
  const parts = /^(.*?)([（(][^（）()]+[）)])$/u.exec(label);
  return parts ? <>{parts[1]}<span className="shortcut-hint">{parts[2]}</span></> : label;
}

/**
 * The adopt button of an ambiguous one-character name. Core can offer two entries with the same pair (心 / Hsin as a resonator
 * and as a speaker); two identical buttons would look like a duplicate, so each then names its category.
 */
export function ambiguousAdoptLabel(lang: UiLanguage, c: { zh: string; en: string; category: string }, all: readonly { zh: string; en: string }[]): string {
  const s = semanticMsg(lang);
  const shared = all.filter(o => o.zh === c.zh && o.en === c.en).length > 1;
  return fill(s.ambiguous.adopt, { zh: c.zh, en: c.en }) + (shared ? fill(s.ambiguous.adoptCategory, { category: categoryLabel(lang, c.category) }) : '');
}

/** Longest list of segment numbers a banner spells out. */
const NUMBERS_SHOWN = 8;
type GroupFilter = import('../../lib/long-review.ts').TermGroupFilter;
type TermCandidate = { candidate_id: string; zh: string; en: string; category: string };
type TermFinding = { id: string; verdict: string; source_span: Span; target_span: Span | null; candidates: TermCandidate[]; candidates_truncated: boolean; reason?: string };
type TermGroup = import('../../lib/long-review.ts').TermGroup;
type Occurrence = import('../../lib/long-review.ts').Occurrence;
type ContextSnippet = import('../../lib/long-review.ts').Snippet;
type Props = {
  doc: WorkbenchController;
  snapshot: WorkbenchSnapshot;
  lang: UiLanguage;
  pool: PoolView;
  locate: (side: 'source' | 'target', span: Span) => void;
  /** The term section; long-mode term findings, choices and history are rendered into it. */
  termTrack: (longTerms: ReactNode) => ReactNode;
  termbaseEntries: readonly TermbaseEntry[];
  onPromoteToTermbase: (item: { source: string; target: string; direction?: TermbaseDirection }) => void;
  onActiveSemanticChange?: (placedId: string | null) => void;
  active?: boolean;
};

const chars = (text: string) => Array.from(text);
const slice = (list: string[], start: number, end: number) => list.slice(start, end).join('');
const overlaps = (a: Region, b: Region) => a.start < b.end && b.start < a.end;

const EMPTY_PROJECTION: { long: boolean; pairs: Pair[]; items: PairView[] } = { long: false, pairs: [], items: [] };
const EMPTY_STRUCTURE_VIEWS: ReturnType<typeof structureViews> = [];
const EMPTY_PLACED_ROWS: ReturnType<typeof layerTwoRows> = [];
const EMPTY_TERM_ROWS: ReturnType<typeof rowsOf> = [];
const EMPTY_RESTORABLE: (number | null)[] = [];
const EMPTY_SPLIT_TERMS: ReturnType<typeof splitAmbiguousSegments> = { judged: [], ambiguous: [] };
const EMPTY_TERM_GROUPS: TermGroup[] = [];
const EMPTY_FILTERED_GROUPS: ReturnType<typeof filterTermGroups> = [];
const EMPTY_OCCURRENCES: Occurrence[] = [];
const EMPTY_GROUP_COUNTS: Record<GroupFilter, number> = termGroupCounts([]);

function sliceScalarRange(text: string, start: number, end: number): string {
  if (start >= end) return '';
  if (isBmpText(text)) return text.slice(start, end);
  const from = scalarToRawUtf16(text, start);
  const to = scalarToRawUtf16(text, end);
  return text.slice(from ?? text.length, to ?? text.length);
}

function createSpanMatcher(text: string): (span: Span) => boolean {
  if (isBmpText(text)) {
    return (span) => span.start >= 0 && span.end <= text.length && text.slice(span.start, span.end) === span.text;
  }
  let mapper: RawTextMapper | null = null;
  return (span) => {
    mapper ??= createRawTextMapper(text);
    return mapper.matchesSpan(span.start, span.end, span.text);
  };
}

/** Text with the active issue (and quieter marks for others) highlighted. */
function Marked({ text, offset, marks, activeRef }: { text: string; offset: number; marks: { span: Span; active: boolean }[]; activeRef: MutableRefObject<HTMLElement | null> }) {
  const list = chars(text);
  const sorted = marks
    .map(m => ({ start: m.span.start - offset, end: m.span.end - offset, active: m.active }))
    .filter(m => m.start >= 0 && m.end <= list.length && m.start < m.end)
    .sort((a, b) => a.start - b.start || Number(b.active) - Number(a.active));
  const parts: { text: string; mark: null | 'active' | 'other' }[] = [];
  let at = 0;
  for (const m of sorted) {
    if (m.start < at) continue;
    if (m.start > at) parts.push({ text: slice(list, at, m.start), mark: null });
    parts.push({ text: slice(list, m.start, m.end), mark: m.active ? 'active' : 'other' });
    at = m.end;
  }
  if (at < list.length) parts.push({ text: slice(list, at, list.length), mark: null });
  return <p className="compare-text">{parts.map((part, i) => part.mark === null ? <span key={i}>{part.text}</span>
    : <mark key={i} className={part.mark === 'active' ? 'compare-active' : 'compare-other'} ref={part.mark === 'active' ? el => { activeRef.current = el; } : undefined}>{part.text}</mark>)}</p>;
}

/** A context snippet of the term view: the hit marked, with a hint where text was cut. */
function ContextLine({ context, missing }: { context: ContextSnippet | null; missing: string }) {
  if (!context) return <p className="review-excerpt">{missing}</p>;
  return <p className="review-excerpt">{context.clippedBefore ? '…' : null}{context.before}<mark>{context.hit}</mark>{context.after}{context.clippedAfter ? '…' : null}</p>;
}

function Snippet({ text, span, missing }: { text: string; span: Span | null; missing: string }) {
  const compact = span && highlightSegments(text, span) ? compactScalarContext(text, span) : null;
  if (!compact) return <p className="review-excerpt">{missing}</p>;
  return <p className="review-excerpt">{compact.clippedBefore ? '…' : null}{compact.before}<mark>{compact.hit}</mark>{compact.after}{compact.clippedAfter ? '…' : null}</p>;
}

export function SemanticWorkbench(props: Props) {
  const { doc, snapshot, lang, pool, locate, termbaseEntries, onPromoteToTermbase, onActiveSemanticChange, active: panelActive = true } = props;
  const { draft, semantic, capabilities, basis, resetSignal, run, now, pairTranslating, usePrecedents, lastSemanticAction, structure, tmReceipt } = snapshot;
  const s = semanticMsg(lang);
  const m = msg(lang);
  const locale = numberLocale(lang);
  const [statusFilter, setStatusFilter] = useState<'pending' | 'handled' | 'reconfirm' | 'all'>('pending');
  const [categoryFilter, setCategoryFilter] = useState<string>('all');
  const [segmentFilter, setSegmentFilter] = useState<number | 'all'>('all');
  const [scopedView, setScopedView] = useState<{
    resetSignal: number;
    activeId: string | null;
    localSegment: number | null;
    splitOpen: number | null;
    revising: { key: string; index: number; base: string; text: string; draft: Draft; record: LongState['records'][number] | undefined; stale?: boolean } | null;
  }>({ resetSignal, activeId: null, localSegment: null, splitOpen: null, revising: null });
  const currentScoped = scopedView.resetSignal === resetSignal
    ? scopedView
    : { resetSignal, activeId: null, localSegment: null, splitOpen: null, revising: null };
  const { activeId, localSegment, splitOpen, revising } = currentScoped;
  const setActiveId = useCallback((next: string | null) => {
    setScopedView(prev => ({
      ...(prev.resetSignal === resetSignal ? prev : { resetSignal, activeId: null, localSegment: null, splitOpen: null, revising: null }),
      activeId: next,
    }));
  }, [resetSignal]);
  const setLocalSegment = useCallback((next: number | null) => {
    setScopedView(prev => ({
      ...(prev.resetSignal === resetSignal ? prev : { resetSignal, activeId: null, localSegment: null, splitOpen: null, revising: null }),
      localSegment: next,
    }));
  }, [resetSignal]);
  const setSplitOpen = useCallback((next: number | null) => {
    setScopedView(prev => ({
      ...(prev.resetSignal === resetSignal ? prev : { resetSignal, activeId: null, localSegment: null, splitOpen: null, revising: null }),
      splitOpen: next,
    }));
  }, [resetSignal]);
  const setRevising = useCallback((next:
    | { key: string; index: number; base: string; text: string; draft: Draft; record: LongState['records'][number] | undefined; stale?: boolean }
    | null
    | ((prev: { key: string; index: number; base: string; text: string; draft: Draft; record: LongState['records'][number] | undefined; stale?: boolean } | null) => { key: string; index: number; base: string; text: string; draft: Draft; record: LongState['records'][number] | undefined; stale?: boolean } | null),
  ) => {
    setScopedView(prev => {
      const base = prev.resetSignal === resetSignal ? prev : { resetSignal, activeId: null, localSegment: null, splitOpen: null, revising: null };
      return { ...base, revising: typeof next === 'function' ? next(base.revising) : next };
    });
  }, [resetSignal]);
  const [choiceState, setChoiceState] = useState<{ id: string | null; value: 'suggestion' | 'alternative' }>({ id: null, value: 'suggestion' });
  const [adjusting, setAdjusting] = useState<{ placedId: string; text: string } | null>(null);
  const [pendingCut, setPendingCut] = useState<{ side: 'source' | 'target'; offset: number; label: string; draft: Draft } | null>(null);
  const activePendingCut = pendingCut && pendingCut.draft === draft ? pendingCut : null;
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [termView, setTermView] = useState<'groups' | 'segments'>('groups');
  const [groupFilter, setGroupFilterState] = useState<GroupFilter>('unresolved');
  const [openGroups, setOpenGroups] = useState<ReadonlySet<string>>(() => new Set());
  const setGroupFilter = (id: GroupFilter) => { setGroupFilterState(id); setOpenGroups(new Set()); };
  const toggleGroup = (key: string) => setOpenGroups(prev => { const next = new Set(prev); if (!next.delete(key)) next.add(key); return next; });
  const [lowOpen, setLowOpen] = useState(false);
  const splitRef = useRef<HTMLDivElement | null>(null);
  const activeMark = useRef<HTMLElement | null>(null);
  const sectionRef = useRef<HTMLElement | null>(null);

  const semanticOn = !!capabilities?.includes(CAPABILITY_SEMANTIC_REVIEW);
  const contextOn = !!capabilities?.includes(CAPABILITY_TRANSLATION_CONTEXT);
  const promptRefsOn = !!capabilities?.includes(CAPABILITY_PROMPT_REFERENCES);
  // The session's review features decide whether a stored term result is current (manuscript-v5 SPEC "Review features").
  const features = useMemo(() => sessionReviewFeatures(capabilities), [capabilities]);
  // Defer heavy draft-dependent inspector projections during rapid typing so keystrokes stay responsive;
  // all mutating actions read live controller state rather than deferred render derivations.
  const displayInput = useMemo(() => ({
    draft,
    semantic,
    basis,
    features,
    structure,
    segmentPromptReferences: snapshot.segmentPromptReferences,
  }), [draft, semantic, basis, features, structure, snapshot.segmentPromptReferences]);
  const deferred = useDeferredValue(displayInput);
  const isDeferred = deferred !== displayInput;
  const deferredDraft = deferred.draft;
  const deferredSemantic = deferred.semantic;
  const deferredBasis = deferred.basis;
  const deferredFeatures = deferred.features;
  const deferredStructure = deferred.structure;
  const deferredSegmentPromptRefs = deferred.segmentPromptReferences;
  const { source: deferredSource, target: deferredTarget, direction: deferredDirection } = deferredDraft;

  const projection = useMemo(
    () => (panelActive
      ? semanticSegmentViews(deferredDraft, { results: deferredSemantic.results, long: deferredSemantic.long }, deferredBasis, deferredFeatures) as { long: boolean; pairs: Pair[]; items: PairView[] }
      : EMPTY_PROJECTION),
    [panelActive, deferredDraft, deferredSemantic.results, deferredSemantic.long, deferredBasis, deferredFeatures],
  );
  const { long, pairs, items: views } = projection;
  const longCtx: LongCtx = useMemo(
    () => ({ draft: deferredDraft, basis: deferredBasis, features: deferredFeatures }),
    [deferredDraft, deferredBasis, deferredFeatures],
  );
  const layer1 = useMemo(
    () => (panelActive && deferredSemantic.placed.length > 0 ? structureViews(deferredDraft, deferredStructure) : EMPTY_STRUCTURE_VIEWS),
    [panelActive, deferredSemantic.placed.length, deferredDraft, deferredStructure],
  );
  const selectedSegment = long ? semantic.long.progress.current : localSegment;
  const selectSegment = useCallback((index: number | null, view?: PairView) => {
    const live = doc.getSnapshot();
    if (index !== null && view && !liveSegmentMatchesView(live, { draft: deferredDraft, index: view.pair.index, sCore: view.sCore, tCore: view.tCore })) {
      return false;
    }
    if (isLong(live.draft)) doc.selectLongSegment(index);
    else setLocalSegment(index);
    return true;
  }, [doc, deferredDraft, setLocalSegment]);
  const runActive = isRunActive(run);

  const viewSummary = useMemo(() => {
    const readyList: PairView[] = [];
    const pendingList: PairView[] = [];
    const manualList: PairView[] = [];
    const choicesList: { index: number; view: PairView; choice: NonNullable<PairView['record']>['choices'][number] }[] = [];
    const countsByTerm = { current: 0, saved: 0, stale: 0, finished: 0 };
    let reviewed = 0;
    let recheck = 0;
    let unchecked = 0;
    let estimate = 0;
    let hasNonReady = false;
    for (let index = 0; index < views.length; index += 1) {
      const v = views[index];
      if (v.pair.status === 'ready') {
        readyList.push(v);
        if (v.result) {
          reviewed += 1;
        } else {
          pendingList.push(v);
          if (semanticOn) estimate += Math.max(scalarLength(v.sCore), scalarLength(v.tCore));
        }
        if (v.record) {
          if (v.record.state === 'current') countsByTerm.current += 1;
          else if (v.record.state === 'saved') countsByTerm.saved += 1;
          else if (v.record.state === 'stale') countsByTerm.stale += 1;
          else if (v.record.state === 'pending') unchecked += 1;
          if (v.record.finished) countsByTerm.finished += 1;
          if (long && v.record.needsCheck) recheck += 1;
        }
      } else {
        hasNonReady = true;
        if (v.pair.status === 'needs_manual_split') manualList.push(v);
      }
      if (long && v.record?.choices.length) {
        for (const c of v.record.choices) choicesList.push({ index, view: v, choice: c });
      }
    }
    return {
      ready: readyList,
      pendingViews: pendingList,
      manualViews: manualList,
      longChoices: choicesList,
      termCounts: countsByTerm,
      reviewedCount: reviewed,
      needsRecheck: recheck,
      uncheckedSegments: unchecked,
      estimateChars: estimate,
      hasNonReady,
    };
  }, [views, long, semanticOn]);
  const { ready, pendingViews, manualViews, longChoices, termCounts, reviewedCount, needsRecheck, uncheckedSegments, estimateChars, hasNonReady } = viewSummary;

  // ---- issue list ----
  const segmentOfPlaced = (p: Placed) => {
    const span = p.live.source_span ?? p.live.target_span;
    const found = span ? views.find(v => (p.live.source_span ? v.pair.source.core_start <= span.start && span.end <= v.pair.source.core_end : v.pair.target.core_start <= span.start && span.end <= v.pair.target.core_end)) : null;
    if (found) return found;
    const result = deferredSemantic.results.find(r => r.id === p.resultId);
    return result ? views.find(v => overlaps(result.region.source, { start: v.pair.source.core_start, end: v.pair.source.core_end })) ?? null : null;
  };
  // Layer 1 wins an overlap (Core ADR 0022): an unhandled issue that a structure finding of its segment already describes is not
  // raised again. Its decisions and the saved manuscript are untouched; only the list leaves it out, and says how many it left out.
  const placedRows = useMemo(
    () => (panelActive && deferredSemantic.placed.length > 0 ? layerTwoRows(deferredSemantic, views, layer1) : EMPTY_PLACED_ROWS),
    [panelActive, deferredSemantic, views, layer1],
  );
  const rows = placedRows.filter(r => !r.covered);
  const coveredCount = placedRows.length - rows.length;
  const statusMatch = (status: string, filter: typeof statusFilter) => filter === 'all'
    || (filter === 'handled' ? isHandled(status) : filter === 'reconfirm' ? status === 'needs_reconfirmation' || status === 'previously_applied' : !isHandled(status));
  const filtered = rows.filter(r => statusMatch(r.status, statusFilter)
    && (categoryFilter === 'all' || r.placed.issue.category === categoryFilter)
    && (segmentFilter === 'all' || r.segment === segmentFilter));
  // Layer 2 lists high- and medium-confidence findings; low-confidence ones are folded at the end until the user opens them.
  const lowRows = filtered.filter(r => r.placed.issue.confidence === 'low');
  const visible = [...filtered.filter(r => r.placed.issue.confidence !== 'low'), ...(lowOpen ? lowRows : [])];
  const counts = {
    pending: rows.filter(r => statusMatch(r.status, 'pending')).length,
    handled: rows.filter(r => statusMatch(r.status, 'handled')).length,
    reconfirm: rows.filter(r => statusMatch(r.status, 'reconfirm')).length,
    all: rows.length,
  };
  const activeIndex = visible.findIndex(r => r.placed.id === activeId);
  const active = activeIndex >= 0 ? visible[activeIndex] : visible[0] ?? null;
  const activeView = active ? segmentOfPlaced(active.placed) : null;
  const omittedSemanticIssues = useMemo(() => {
    let total = 0;
    for (const res of deferredSemantic.results) {
      if (segmentFilter !== 'all' && res.index !== segmentFilter) continue;
      const omitted = (res.report as { omitted_issues?: unknown } | null)?.omitted_issues;
      if (typeof omitted === 'number' && omitted > 0) total += omitted;
    }
    return total;
  }, [deferredSemantic.results, segmentFilter]);
  const choice = active && choiceState.id === active.placed.id ? choiceState.value : 'suggestion';
  const setChoice = (value: 'suggestion' | 'alternative') => setChoiceState({ id: active?.placed.id ?? null, value });
  useEffect(() => {
    if (!panelActive || isDeferred) return;
    activeMark.current?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }, [panelActive, isDeferred, active?.placed.id, activeView?.pair.index]);
  useEffect(() => {
    if (!panelActive || isDeferred) return;
    onActiveSemanticChange?.(active?.placed.id ?? null);
  }, [panelActive, isDeferred, active?.placed.id, onActiveSemanticChange]);

  const move = (step: number) => {
    if (!visible.length) return;
    const from = activeIndex < 0 ? 0 : activeIndex;
    const next = visible[Math.min(visible.length - 1, Math.max(0, from + step))];
    if (next) { setActiveId(next.placed.id); document.querySelector(`[data-semantic-id="${CSS.escape(next.placed.id)}"]`)?.scrollIntoView({ block: 'nearest' }); }
  };
  const locateActive = () => {
    if (!active) return;
    if (active.placed.live.target_span) locate('target', active.placed.live.target_span);
    else if (active.placed.live.source_span) locate('source', active.placed.live.source_span);
  };
  const keyHandler = useRef<(event: KeyboardEvent) => void>(() => {});
  function onKey(event: KeyboardEvent) {
    if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.isComposing) return;
    const el = event.target as HTMLElement | null;
    const typing = !!el && (el.isContentEditable || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT'
      || (el.tagName === 'INPUT' && !['checkbox', 'radio', 'button'].includes((el as HTMLInputElement).type)));
    if (typing || document.querySelector('dialog[open]') || !rows.length) return;
    const key = event.key.toLowerCase();
    if (key === 'j') { event.preventDefault(); move(1); }
    else if (key === 'k') { event.preventDefault(); move(-1); }
    else if (event.key === 'Enter' && !(el && ['BUTTON', 'A', 'SUMMARY', 'INPUT'].includes(el.tagName))) { event.preventDefault(); locateActive(); }
  }
  useLayoutEffect(() => { keyHandler.current = onKey; });
  useEffect(() => {
    const listener = (event: KeyboardEvent) => keyHandler.current(event);
    document.addEventListener('keydown', listener);
    return () => document.removeEventListener('keydown', listener);
  }, []);

  const startRunForSegment = useCallback((expectedView: PairView) => {
    const live = doc.getSnapshot();
    if (!liveSegmentMatchesView(live, { draft: deferredDraft, index: expectedView.pair.index, sCore: expectedView.sCore, tCore: expectedView.tCore })) {
      return;
    }
    const liveFeatures = sessionReviewFeatures(live.capabilities);
    const liveItems = (semanticSegmentViews(
      live.draft,
      { results: live.semantic.results, long: live.semantic.long },
      live.basis,
      liveFeatures,
    ) as { items: PairView[] }).items;
    const liveView = liveItems[expectedView.pair.index];
    if (!liveView || liveView.pair.index !== expectedView.pair.index || liveView.itemKey !== expectedView.itemKey || liveView.pair.status !== 'ready') {
      return;
    }
    setLocalSegment(null);
    doc.startSemanticRun([liveView], lang);
  }, [doc, lang, deferredDraft, setLocalSegment]);

  const translateSegment = useCallback((expectedView: PairView) => {
    const live = doc.getSnapshot();
    if (!liveSegmentMatchesView(live, { draft: deferredDraft, index: expectedView.pair.index, sCore: expectedView.sCore, tCore: expectedView.tCore })) {
      return;
    }
    const liveFeatures = sessionReviewFeatures(live.capabilities);
    const liveItems = (semanticSegmentViews(
      live.draft,
      { results: live.semantic.results, long: live.semantic.long },
      live.basis,
      liveFeatures,
    ) as { items: PairView[] }).items;
    const liveView = liveItems[expectedView.pair.index];
    if (!liveView || liveView.pair.index !== expectedView.pair.index || liveView.itemKey !== expectedView.itemKey || liveView.pair.status !== expectedView.pair.status) {
      return;
    }
    void doc.translatePair(liveView);
  }, [doc, deferredDraft]);

  const toggleSegmentFinishedForView = useCallback((expectedView: PairView, nextFinished: boolean) => {
    const live = doc.getSnapshot();
    if (!liveSegmentMatchesView(live, {
      draft: deferredDraft,
      index: expectedView.pair.index,
      sCore: expectedView.sCore,
      tCore: expectedView.tCore,
      record: deferredSemantic.long.records[expectedView.pair.index],
    })) {
      return;
    }
    doc.toggleSegmentFinished(expectedView.pair.index, nextFinished);
  }, [doc, deferredDraft, deferredSemantic.long.records]);

  function startRunAll() {
    setLocalSegment(null);
    doc.startSemanticRun(undefined, lang);
  }

  /** After handling, the next item that still needs work, after the current one. */
  function advanceFrom(placedId: string, nextState: SemanticState) {
    const order = rows.map(r => r.placed.id);
    const at = order.indexOf(placedId);
    const rotated = [...order.slice(at + 1), ...order.slice(0, Math.max(0, at))];
    const nextId = rotated.find(id => {
      const p = nextState.placed.find(x => x.id === id);
      return p && !isHandled((issueStatus(nextState, p) as { status: string }).status) && !p.stale;
    }) ?? null;
    setActiveId(nextId);
    if (nextId && statusFilter !== 'pending' && statusFilter !== 'all') setStatusFilter('pending');
  }

  async function decide(row: (typeof rows)[number], kind: SemanticDecisionKind, text?: string) {
    const outcome = await doc.applySemanticDecision(
      kind === 'accepted'
        ? { placedId: row.placed.id, kind, useAlternative: choice === 'alternative' }
        : kind === 'adjusted'
          ? { placedId: row.placed.id, kind, text: text ?? '' }
          : { placedId: row.placed.id, kind },
    );
    if (!outcome.applied) return;
    setAdjusting(null);
    advanceFrom(row.placed.id, doc.getSnapshot().semantic);
  }

  function undoDecision(row: (typeof rows)[number]) {
    if (doc.undoSemanticDecision(row.placed.id)) setActiveId(row.placed.id);
  }

  // ---- manual split: explicit, one-click text edits, each its own undo step ----
  function splitAt(side: 'source' | 'target', offset: number, paired: boolean, label: string) {
    const liveDraft = doc.getSnapshot().draft;
    if (liveDraft !== deferredDraft) return;
    const currentPending = activePendingCut && activePendingCut.draft === liveDraft ? activePendingCut : null;
    if (paired && (!currentPending || currentPending.side === side)) {
      setPendingCut(currentPending?.side === side && currentPending.offset === offset ? null : { side, offset, label, draft: liveDraft });
      return;
    }
    const cuts = paired && currentPending
      ? [{ side, offset }, { side: currentPending.side, offset: currentPending.offset }]
      : [{ side, offset }];
    setPendingCut(null);
    doc.splitParagraphs(cuts);
  }
  function splitPendingOnly() {
    const liveDraft = doc.getSnapshot().draft;
    if (!activePendingCut || activePendingCut.draft !== liveDraft || liveDraft !== deferredDraft) return;
    const cut = activePendingCut;
    setPendingCut(null);
    doc.splitParagraphs([{ side: cut.side, offset: cut.offset }]);
  }
  function linesEverywhere() {
    if (doc.convertLinesToParagraphs()) setPendingCut(null);
  }
  function merge(side: 'source' | 'target', gapStart: number, gapEnd: number) {
    if (doc.getSnapshot().draft !== deferredDraft) return;
    if (doc.mergeParagraphsAt(side, gapStart, gapEnd)) setPendingCut(null);
  }
  function linesAsParagraphs(side: 'source' | 'target', region: Region) {
    if (doc.getSnapshot().draft !== deferredDraft) return;
    if (doc.convertLinesToParagraphs({ side, region })) setPendingCut(null);
  }

  // ---- derived view state ----
  const progress = runProgress(run) as { done: number; failed: number; skipped: number; total: number };
  const plan = useMemo(
    () => (panelActive && long ? termPlan(deferredSemantic.long, longCtx) : null),
    [panelActive, long, deferredSemantic.long, longCtx],
  );
  const sendingItem = run.items.find(i => i.status === 'sending') ?? null;
  const runState = runDisplayState(run) as 'idle' | 'running' | 'retrying' | 'waiting' | 'paused' | 'failed' | 'done';
  const waitSeconds = run.waitUntil ? Math.max(0, Math.ceil((run.waitUntil - now) / 1000)) : 0;
  const poolData = pool.kind === 'success' ? pool.data : null;
  const runItemsByKey = useMemo(() => {
    if (run.kind !== 'term' && run.kind !== 'semantic') return null;
    const map = new Map<string, RunItem>();
    for (const item of run.items) map.set(item.key, item);
    return map;
  }, [run]);
  const stopDetails = () => failureDetails(lang, {
    kind: run.kind === 'translate' ? 'translation' : 'review', reason: run.stopCode,
    requestId: run.stopRequestId, inRun: true,
  });
  const stopText = (code: string | null) => {
    if (!code) return s.stopGeneric;
    if (['llm_unavailable', 'semantic_review_unavailable', 'site_not_configured'].includes(code)) return run.kind === 'semantic' ? s.stopUnavailable : (m.rMsg as Record<string, string>)[code] ?? s.stopGeneric;
    if (code === 'translateTargetChanged') return s.notices.translateTargetChanged;
    if (code === 'upstream_rate_limited' && run.stopRetryAfter) {
      return fill(s.translationRateLimit, { n: run.stopRetryAfter, button: s.resumeTranslate });
    }
    if (run.kind === 'translate') return `${(m.tMsg as Record<string, string>)[code] ?? s.stopGeneric} ${s.translateStopped}`;
    if (['upstream_rate_limited', 'rate_limited'].includes(code)) return `${(m.tMsg as Record<string, string>)[code] ?? s.stopGeneric} ${s.chargedNoResend}`;
    if ((classifyFailure({ reason: code }) as { action: string }).action === 'stop') return (m.tMsg as Record<string, string>)[code] ?? (m.rMsg as Record<string, string>)[code] ?? s.stopGeneric;
    return code === 'upstream_timeout' ? `${s.stopRepeated} ${s.phaseTimeout}` : s.stopRepeated;
  };
  const deferredSourceLength = useMemo(() => scalarLength(deferredSource), [deferredSource]);
  const translateBlankLong = useMemo(
    () => deferredSourceLength > 2000 && !deferredTarget.trim() && !!deferredSource.trim(),
    [deferredSourceLength, deferredSource, deferredTarget],
  );
  const translateResumable = useMemo(
    () => panelActive && !translateBlankLong && (long || (deferredDraft.alignments !== null && deferredDraft.alignments.length > 0))
      && doc.hasResumableTranslate(deferredDraft, deferredSemantic, deferredBasis),
    [panelActive, translateBlankLong, long, doc, deferredDraft, deferredSemantic, deferredBasis],
  );
  const showSegments = panelActive && (pairs.length > 1 || long || deferredSemantic.results.length > 0 || hasNonReady || run.kind !== null);
  const translationClosed = !!poolData && (!poolData.translation_enabled || poolData.translations.remaining === 0 || poolData.characters.remaining === 0);
  const reviewsClosed = !!poolData && poolData.reviews.remaining === 0;
  const runPhaseLine = (() => {
    if (runState === 'idle') return null;
    const done = progress.done; const total = progress.total;
    const i = (sendingItem?.index ?? 0) + 1;
    if (runState === 'running') return fill(run.kind === 'term' ? s.phaseTermRunning : run.kind === 'translate' ? s.phaseTranslateRunning : s.phaseRunning, { i });
    if (runState === 'retrying') {
      const waited = sendingItem?.waited;
      return waited ? fill(s.phaseRetryingAfterWait, { i, a: sendingItem?.attempt ?? 2, w: waited }) : fill(s.phaseRetrying, { i, a: sendingItem?.attempt ?? 2 });
    }
    if (runState === 'waiting') return fill(s.phaseWaiting, { s: waitSeconds });
    if (runState === 'paused') {
      if (run.stopCode && isQuotaPause(run.stopCode)) return fill(run.kind === 'term' ? s.phaseTermQuota : s.phaseQuota, { done, total });
      if (sendingItem) return fill(s.phasePausedInFlight, { done, total, i });
      if (run.stopCode) {
        const failedItem = run.items.find(item => item.status === 'queued' && (item.attempt ?? 0) > 0);
        // The paused line already says that continuing resends the segment; the run advice would say it twice.
        const details = stopDetails()
          .filter(line => line !== m.failure.adviceTranslationRun);
        return [fill(s.phasePausedFailed, { done, total, i: (failedItem?.index ?? 0) + 1, reason: stopText(run.stopCode) }), ...details].join(' ');
      }
      return fill(s.phasePaused, { done, total });
    }
    if (runState === 'failed') {
      if (run.phase !== 'stopped') return fill(s.phaseDoneFailed, { n: progress.failed });
      const details = stopDetails();
      return [fill(s.phaseStopped, { reason: stopText(run.stopCode) }), ...details].join(' ');
    }
    if (run.kind === 'term') return needsRecheck > 0 ? fill(s.phaseTermDoneRecheck, { n: needsRecheck }) : s.phaseTermDone;
    return run.kind === 'translate' ? s.phaseTranslateDone : s.phaseDone;
  })();
  const issueRegion = activeView ?? null;

  // ---- long manuscripts: term findings, choices and history per segment ----
  const termRows = useMemo(
    () => (panelActive && long ? rowsOf(deferredSemantic.long, longCtx) : EMPTY_TERM_ROWS),
    [panelActive, long, deferredSemantic.long, longCtx],
  );
  const restorable = useMemo(
    () => (panelActive && long && deferredSemantic.long.history.length ? restorableHistory(deferredSemantic.long, longCtx) as (number | null)[] : EMPTY_RESTORABLE),
    [panelActive, long, deferredSemantic.long, longCtx],
  );
  const choiceAt = (view: PairView | undefined, span: Span) => view?.record?.choices.find(c => c.source_span.start === span.start && c.source_span.end === span.end) ?? null;
  const choiceViewText = (v: 'applies' | 'needs_reconfirmation' | 'waiting') => ({ applies: s.choiceApplies, needs_reconfirmation: s.choiceNeedsReconfirm, waiting: s.choiceWaiting }[v]);
  const LONG_ROWS = 100;
  const splitTerms = useMemo(
    () => (panelActive && long ? splitAmbiguousSegments(termSegments(deferredSemantic.long, longCtx)) : EMPTY_SPLIT_TERMS),
    [panelActive, long, deferredSemantic.long, longCtx],
  );
  const termGroups = useMemo(
    () => (panelActive && long ? groupTermOccurrences(splitTerms.judged, deferredSource, deferredTarget, deferredDirection, uncheckedTermSegments(deferredSemantic.long, longCtx)) as TermGroup[] : EMPTY_TERM_GROUPS),
    [panelActive, long, splitTerms, deferredSemantic.long, longCtx, deferredSource, deferredTarget, deferredDirection],
  );
  const ambiguousPlaces = useMemo(() => (panelActive && long && splitTerms.ambiguous.length
    ? (groupTermOccurrences(splitTerms.ambiguous, deferredSource, deferredTarget, deferredDirection) as TermGroup[]).flatMap(g => g.occurrences)
      .sort((a, b) => a.segmentIndex - b.segmentIndex || a.docSource.start - b.docSource.start)
    : EMPTY_OCCURRENCES), [panelActive, long, splitTerms, deferredSource, deferredTarget, deferredDirection]);
  const groupCounts = useMemo(
    () => (panelActive && long ? termGroupCounts(termGroups, selectedSegment) : EMPTY_GROUP_COUNTS),
    [panelActive, long, termGroups, selectedSegment],
  );
  const filteredGroups = useMemo(
    () => (panelActive && long ? filterTermGroups(termGroups, groupFilter, { segment: selectedSegment, expanded: openGroups }) : EMPTY_FILTERED_GROUPS),
    [panelActive, long, termGroups, groupFilter, selectedSegment, openGroups],
  );
  const placeCount = filteredGroups.reduce((n, g) => n + g.occurrences.length, 0);
  const collapsedCount = filteredGroups.reduce((n, g) => n + (openGroups.has(g.key) ? 0 : g.hidden), 0);
  let budget = selectedSegment === null ? LONG_ROWS : Infinity;
  const shownGroups = filteredGroups.flatMap(g => {
    if (budget <= 0) return [];
    const part = g.occurrences.slice(0, budget);
    budget -= part.length;
    return [{ ...g, occurrences: part }];
  });
  const shownFlat = shownGroups.flatMap(g => g.occurrences);
  const orderedFlat = termView === 'segments'
    ? filteredGroups.flatMap(g => g.occurrences).sort((a, b) => a.segmentIndex - b.segmentIndex || a.docSource.start - b.docSource.start).slice(0, selectedSegment === null ? LONG_ROWS : undefined)
    : [];
  const truncatedRows = termRows.filter(r => r.report.truncated && (selectedSegment === null || r.index === selectedSegment));

  const singleBreakCounts = useMemo(
    () => (panelActive && manualViews.length > 0
      ? { source: singleBreaks(deferredSource), target: singleBreaks(deferredTarget) }
      : { source: 0, target: 0 }),
    [panelActive, manualViews.length, deferredSource, deferredTarget],
  );
  const splitView = splitOpen === null ? null : manualViews.find(v => v.pair.index === splitOpen) ?? manualViews.find(v => v.pair.index >= splitOpen) ?? manualViews.at(-1) ?? null;
  function jumpToManual() {
    const first = manualViews[0];
    if (!first) return;
    if (!selectSegment(first.pair.index, first)) return;
    setSegmentFilter(first.pair.index);
    setSplitOpen(first.pair.index);
    requestAnimationFrame(() => {
      splitRef.current?.scrollIntoView({ block: 'start' });
      splitRef.current?.focus({ preventScroll: true });
    });
  }
  const runTermLabel = !plan ? '' : plan.probe !== null && plan.saved > 0
    ? (plan.due > 0 ? fill(s.runTermConfirmAnd, { n: plan.cost }) : s.runTermConfirm)
    : fill(s.runTerm, { n: plan.cost });

  // ---- per-place edits in the term view: one place at a time, each its own undo step ----
  const rendering = (candidate: TermCandidate) => (deferredDirection === 'en' ? candidate.en : candidate.zh);
  const targetSpanMatches = createSpanMatcher(deferredTarget);
  function runTermOccurrenceAction(
    expectedView: PairView | undefined,
    action: Parameters<WorkbenchController['applyTermOccurrenceAction']>[0],
    expectedChoice?: { source_span: Span; choice: string; candidate_id?: string | null },
  ) {
    if (!expectedView || !liveSegmentMatchesView(doc.getSnapshot(), {
      draft: deferredDraft,
      index: expectedView.pair.index,
      sCore: expectedView.sCore,
      tCore: expectedView.tCore,
      record: deferredSemantic.long.records[expectedView.pair.index],
      ...(expectedChoice ? { choice: expectedChoice } : {}),
    })) return;
    doc.applyTermOccurrenceAction(action);
  }
  function openRevise(occ: Occurrence, expectedView: PairView | undefined) {
    const live = doc.getSnapshot();
    if (!expectedView || !liveSegmentMatchesView(live, {
      draft: deferredDraft,
      index: expectedView.pair.index,
      sCore: expectedView.sCore,
      tCore: expectedView.tCore,
      record: deferredSemantic.long.records[expectedView.pair.index],
    })) return;
    const base = doc.segmentTargetCore(occ.segmentIndex);
    if (base !== null) setRevising({ key: occ.key, index: occ.segmentIndex, base, text: base, draft: live.draft, record: live.semantic.long.records[occ.segmentIndex] });
  }
  function applyRevise() {
    if (!revising) return;
    if (!liveSegmentMatchesView(doc.getSnapshot(), {
      draft: revising.draft,
      index: revising.index,
      record: revising.record,
    })) {
      setRevising(prev => (prev ? { ...prev, stale: true } : null));
      return;
    }
    const outcome = doc.reviseSegmentText(revising.index, revising.base, revising.text);
    if (outcome.applied) setRevising(null);
  }
  function restoreHistoryAt(position: number, entry: LongState['history'][number]) {
    const live = doc.getSnapshot();
    if (!historyEntryMatchesLive(live.semantic.long.history, position, entry)) return;
    doc.restoreTermHistoryEntry(position);
  }
  function removeHistoryAt(position: number, entry: LongState['history'][number]) {
    const live = doc.getSnapshot();
    if (!historyEntryMatchesLive(live.semantic.long.history, position, entry)) return;
    doc.removeTermHistoryEntry(position);
  }
  const numberList = (numbers: number[]) => numbers.slice(0, NUMBERS_SHOWN).join(lang === 'en' ? ', ' : '、') + (numbers.length > NUMBERS_SHOWN ? '…' : '');
  const renderOccurrence = (occ: Occurrence) => {
    const finding = occ.finding as TermFinding;
    const view = views[occ.segmentIndex];
    const chosen = choiceAt(view, finding.source_span);
    const live = occ.docTarget !== null && targetSpanMatches(occ.docTarget);
    const at = { index: occ.segmentIndex, start: finding.source_span.start, end: finding.source_span.end };
    const editing = revising?.key === occ.key ? revising : null;
    const reviseStale = editing !== null && (
      editing.stale === true
      || draft !== editing.draft
      || (editing.record !== undefined && semantic.long.records[editing.index] !== editing.record)
    );
    const stateText = { saved: s.segTermSaved, current: s.segTermChecked, stale: s.segTermStale }[occ.freshness];
    return <article className="term-result long-term" key={occ.key} data-segment={occ.segmentIndex} data-mention-id={finding.id} data-term-state={occ.freshness} data-verdict={occ.verdict} data-attention={occ.attention}>
      <p className="result-summary"><span className={`verdict-badge verdict-${occ.verdict}`}>{(m.review.verdicts as Record<string, string>)[occ.verdict]}</span> · {fill(s.segmentLabel, { n: occ.segmentNumber })} · {finding.source_span.text}{occ.freshness !== 'current' ? ` · ${stateText}` : ''}{finding.candidates_truncated ? m.review.truncatedMark : ''}</p>
      {occ.reason && <p className="finding-reason" data-reason={occ.reason}>{fill(m.review.reasonLabel, { reason: (m.review.reasons as Record<string, string>)[occ.reason] ?? occ.reason })}</p>}
      <p className="occurrence-position">{fill(m.review.spanRange, { start: occ.docSource.start + 1, end: occ.docSource.end })}</p>
      <div className="excerpt-labeled"><span className="excerpt-tag">{m.review.excerptSourceLabel}</span><ContextLine context={occ.sourceContext} missing={s.sourceMissing} /></div>
      <div className="excerpt-labeled"><span className="excerpt-tag">{m.review.excerptTargetLabel}</span>
        {occ.targetContext ? <ContextLine context={occ.targetContext} missing={m.review.excerptMissingTarget} />
          : occ.targetExcerpt ? <><p className="review-excerpt target-excerpt">{occ.targetExcerpt.text}{occ.targetExcerpt.clipped ? '…' : ''}</p><p className="track-note">{s.occurrenceExcerpt}</p></>
            : <p className="review-excerpt">{m.review.excerptMissingTarget}</p>}
      </div>
      {(occ.translation !== null || occ.verdict !== 'not_evaluated') && <p className="occurrence-translation" data-hit={occ.translation === null ? 'false' : 'true'}>{occ.translation === null ? s.occurrenceNoHit : fill(s.occurrenceTranslation, { text: occ.translation })}</p>}
      {occ.candidates.map(c => {
        const pairSource = deferredDirection === 'en' ? c.zh : c.en;
        const pairTarget = deferredDirection === 'en' ? c.en : c.zh;
        const inTermbase = !!findMatchingTermbaseEntry(termbaseEntries, { source: pairSource, target: pairTarget, direction: deferredDirection });
        return <div className="term-pair" key={c.candidate_id}><strong>{c.zh}</strong><span>{c.en}</span><small>{m.terms.category}{labelJoiner(lang)}{categoryLabel(lang, c.category)}</small>
          <div className="finding-actions">
            <button type="button" className="text-button" onClick={() => runTermOccurrenceAction(view, { type: 'adopt', segmentIndex: occ.segmentIndex, finding, candidate: c })}>{m.review.adopt}</button>
            {live && rendering(c) !== occ.translation && <button type="button" className="text-button" title={fill(s.occReplaceAria, { n: occ.segmentNumber, term: rendering(c) })} onClick={() => runTermOccurrenceAction(view, { type: 'replace', docTarget: occ.docTarget, candidate: c })}>{fill(s.occReplace, { term: rendering(c) })}</button>}
            <button type="button" className="text-button" onClick={() => onPromoteToTermbase({ source: pairSource, target: pairTarget, direction: deferredDirection })}>{inTermbase ? m.termbase.alreadyInTermbase : m.termbase.promoteButton}</button>
          </div>
          {live && rendering(c) !== occ.translation && occ.docTarget && (
            <RepairPreviewBox doc={doc} snapshot={snapshot} lang={lang} pool={pool} segmentIndex={occ.segmentIndex} targetSpan={occ.docTarget} replacement={rendering(c)} />
          )}
        </div>;
      })}
      <div className="finding-actions">
        <button type="button" className="text-button" onClick={() => runTermOccurrenceAction(view, { type: 'not_a_term', segmentIndex: occ.segmentIndex, finding })}>{m.review.notTerm}</button>
        <button type="button" className="text-button" onClick={() => locate('source', occ.docSource)}>{m.review.jumpSource}</button>
        <button type="button" className="text-button" disabled={!occ.docTarget} onClick={() => { if (occ.docTarget) locate('target', occ.docTarget); }}>{m.review.jumpTarget}</button>
        {!occ.docTarget && <button type="button" className="text-button" aria-expanded={!!editing} onClick={() => (editing ? setRevising(null) : openRevise(occ, view))}>{s.occRevise}</button>}
      </div>
      {chosen && <p className="long-choice-state" data-choice-view={chosen.view}>{chosen.candidate ? fill(m.review.choicePair, { span: chosen.source_span.text, zh: chosen.candidate.zh, en: chosen.candidate.en }) : fill(m.review.choiceNotTerm, { span: chosen.source_span.text })} — {choiceViewText(chosen.view)}
        {chosen.view === 'needs_reconfirmation' && view?.record?.state !== 'pending' && <> <button type="button" className="text-button" onClick={() => runTermOccurrenceAction(view, { type: 'reconfirm', at }, { source_span: chosen.source_span, choice: chosen.choice, candidate_id: chosen.candidate?.candidate_id ?? null })}>{s.choiceReconfirm}</button></>}</p>}
      {editing && <div className="term-revise" role="group" aria-label={fill(s.reviseTitle, { n: occ.segmentNumber })}>
        <h5>{fill(s.reviseTitle, { n: occ.segmentNumber })}</h5>
        <p className="track-note">{s.reviseHint}</p>
        {reviseStale && <p className="review-stale" role="status">{s.notices.longReviseInvalid}</p>}
        <label htmlFor={`revise-${occ.key}`}>{fill(s.reviseLabel, { n: occ.segmentNumber })}</label>
        <textarea id={`revise-${occ.key}`} rows={Math.min(14, Math.max(4, Math.ceil(scalarLength(editing.text) / 60)))} value={editing.text} onChange={e => setRevising({ ...editing, text: e.target.value })} />
        <div className="actions">
          <button type="button" className="primary-button" disabled={!editing.text.trim() || editing.text === editing.base} onClick={applyRevise}>{s.reviseApply}</button>
          <button type="button" className="secondary-button" onClick={() => setRevising(null)}>{s.reviseCancel}</button>
        </div>
      </div>}
    </article>;
  };

  // An ambiguous one-character name: not evaluated and not a problem until the user adopts a candidate or ignores it.
  const renderAmbiguous = (occ: Occurrence) => {
    const finding = occ.finding as TermFinding;
    const view = views[occ.segmentIndex];
    const chosen = choiceAt(view, finding.source_span);
    return <article className="term-result ambiguous-mention" key={occ.key} data-segment={occ.segmentIndex} data-mention-id={finding.id} data-term-state={occ.freshness}>
      <p className="result-summary"><span className="verdict-badge verdict-not_evaluated">{(m.review.verdicts as Record<string, string>).not_evaluated}</span> · {fill(s.ambiguous.item, { text: finding.source_span.text, n: occ.segmentNumber })}</p>
      <div className="excerpt-labeled"><span className="excerpt-tag">{m.review.excerptSourceLabel}</span><ContextLine context={occ.sourceContext} missing={s.sourceMissing} /></div>
      <div className="finding-actions">
        {occ.candidates.map(c => <button key={c.candidate_id} type="button" className="text-button" onClick={() => runTermOccurrenceAction(view, { type: 'adopt', segmentIndex: occ.segmentIndex, finding, candidate: c })}>{ambiguousAdoptLabel(lang, c, occ.candidates)}</button>)}
        <button type="button" className="text-button" onClick={() => runTermOccurrenceAction(view, { type: 'not_a_term', segmentIndex: occ.segmentIndex, finding })}>{s.ambiguous.ignore}</button>
        <button type="button" className="text-button" onClick={() => locate('source', occ.docSource)}>{m.review.jumpSource}</button>
      </div>
      {chosen && <p className="long-choice-state" data-choice-view={chosen.view}>{chosen.candidate ? fill(m.review.choicePair, { span: chosen.source_span.text, zh: chosen.candidate.zh, en: chosen.candidate.en }) : fill(m.review.choiceNotTerm, { span: chosen.source_span.text })} — {choiceViewText(chosen.view)}</p>}
    </article>;
  };

  const longTerms: ReactNode = panelActive && (long || semantic.long.history.length > 0) ? <div className="long-term-list" role="region" aria-label={s.longTermsTitle}>
    <h4>{s.longTermsTitle}</h4>
    {long && <p className="track-note">{s.longTermsNote}</p>}
    {long && termRows.length === 0 && <p>{s.longTermsNone}</p>}
    {long && selectedSegment !== null && <p className="track-note">{fill(s.longTermsFiltered, { n: selectedSegment + 1 })}</p>}
    {long && termGroups.length > 0 && <div className="term-view-bar">
      <div className="term-view-toggle" role="group" aria-label={s.termViewAria}>
        {(['groups', 'segments'] as const).map(id => <button key={id} type="button" className="secondary-button" aria-pressed={termView === id} onClick={() => setTermView(id)}>{id === 'groups' ? s.termViewGroups : s.termViewSegments}</button>)}
      </div>
      <div className="semantic-filters term-group-filters" role="group" aria-label={s.groupFilterAria}>
        {TERM_GROUP_FILTERS.map(id => <button key={id} type="button" className="secondary-button" aria-pressed={groupFilter === id} data-group-filter={id} data-group-count={groupCounts[id]}
          aria-label={fill(s.groupFilterPill, { label: s.groupFilters[id], n: groupCounts[id] })} onClick={() => setGroupFilter(id)}>{s.groupFilters[id]} {groupCounts[id]}</button>)}
      </div>
    </div>}
    {long && termGroups.length > 0 && <p className="track-note group-filter-summary" role="status" aria-live="polite" data-groups={filteredGroups.length} data-places={placeCount} data-collapsed={collapsedCount}>
      {fill(s.groupFilterSummary, { label: s.groupFilters[groupFilter], groups: filteredGroups.length, places: placeCount })}{collapsedCount > 0 ? fill(termView === 'groups' ? s.groupHiddenInGroups : s.groupHiddenInSegments, { n: collapsedCount }) : ''}</p>}
    {long && truncatedRows.map(r => <p key={`${r.index}:truncated`} className="track-note long-term-truncated" data-segment={r.index}>{fill(s.longTermsTruncated, { n: r.index + 1, k: r.report.findings.length })}</p>)}
    {long && termGroups.length > 0 && uncheckedSegments > 0 && <p className="track-note groups-unchecked" role="status">{fill(s.groupsUnchecked, { n: uncheckedSegments })}</p>}
    {long && termGroups.length > 0 && groupFilter === 'unresolved' && groupCounts.confirmed > 0 && (
      <div className="hidden-confirmed-bar" role="status" data-hidden-confirmed-groups={groupCounts.confirmed}>
        <span>{filteredGroups.length === 0 ? fill(s.groupsAllConfirmedHidden, { n: groupCounts.confirmed }) : `${s.groupFilters.confirmed} ${groupCounts.confirmed}`}</span>
        <button type="button" className="text-button" onClick={() => setGroupFilter('all')}>{s.groupsShowAllConfirmed}</button>
      </div>
    )}
    {long && termGroups.length > 0 && filteredGroups.length === 0 && !(groupFilter === 'unresolved' && groupCounts.confirmed > 0) && <p className="track-note">{s.groupsNone}</p>}
    {long && termView === 'groups' && shownGroups.map(g => <section className="term-group" key={g.key} data-group-status={g.status} data-group-key={g.key} data-group-surface={g.surface} data-group-saved={g.savedCount} aria-label={g.surface}>
      <header className="term-group-head">
        <h5 className="term-group-title"><span className="term-surface">{g.surface}</span>{g.surfaces.length > 1 && <span className="term-variants">（{g.surfaces.slice(1).join('、')}）</span>} <span className={`group-status group-status-${g.status}`}>{s.groupStatuses[g.status]}</span></h5>
        <p className="term-group-meta">{fill(s.groupHead, { n: g.occurrenceCount, segments: numberList(g.segments) })}</p>
        <p className="term-group-tally" data-pending={g.pendingCount} data-not-evaluated={g.notEvaluatedCount} data-confirmed={g.confirmedCount}>{[
          g.pendingCount > 0 && fill(s.groupTallyPending, { n: g.pendingCount }), g.notEvaluatedCount > 0 && fill(s.groupTallyNotEvaluated, { n: g.notEvaluatedCount }),
          g.confirmedCount > 0 && fill(s.groupTallyConfirmed, { n: g.confirmedCount }),
        ].filter(Boolean).join(' · ')}</p>
        {g.unverifiedSegments.length > 0 && <p className="term-group-unverified"><span className="group-status group-status-pending" data-unverified={g.unverifiedSegments.join(',')}>{fill(s.groupUnverified, { list: numberList(g.unverifiedSegments) })}</span></p>}
        {g.savedCount > 0 && <p className="term-group-saved" data-saved={g.savedCount}><span className="group-status group-status-pending">{s.groupSaved}</span></p>}
        <p className="term-group-renderings">{fill(s.groupRenderings, { items: g.renderings.map(r => fill(s.renderingItem, { text: r.kind === 'not_evaluated' ? s.renderingNotEvaluated : r.text ?? s.renderingNone, n: r.count })).join(' · ') })}</p>
        {g.candidates.length > 0 && <p className="term-group-candidates">{fill(s.groupCandidates, { items: summarizeTermCandidates(g.candidates).map(c => {
          const categories = c.categories.map((category: string) => categoryLabel(lang, category)).join(lang === 'en' ? ', ' : '、');
          return `${c.zh} / ${c.en}${c.categories.length > 1 ? ` (${categories})` : ''}`;
        }).join(lang === 'en' ? '; ' : '；') })}</p>}
        {g.hidden > 0 && <button type="button" className="text-button group-rest-toggle" aria-expanded={openGroups.has(g.key)} onClick={() => toggleGroup(g.key)}>{fill(openGroups.has(g.key) ? s.groupHideRest : s.groupShowRest, { n: g.hidden })}</button>}
      </header>
      {g.occurrences.map(renderOccurrence)}
    </section>)}
    {long && termView === 'segments' && orderedFlat.map(renderOccurrence)}
    {long && selectedSegment === null && placeCount > (termView === 'groups' ? shownFlat.length : orderedFlat.length) && <p className="track-note">{fill(s.longTermsMore, { n: placeCount - (termView === 'groups' ? shownFlat.length : orderedFlat.length) })}</p>}
    {long && ambiguousPlaces.length > 0 && <details className="ambiguous-mentions" data-count={ambiguousPlaces.length}>
      <summary>{fill(s.ambiguous.title, { n: ambiguousPlaces.length })}</summary>
      <p className="track-note">{s.ambiguous.note}</p>
      {ambiguousPlaces.map(renderAmbiguous)}
    </details>}
    {longChoices.length > 0 && <div className="choice-records long-choices"><h4>{fill(s.longChoicesTitle, { n: longChoices.length })}</h4>
      {longChoices.map(({ index, view, choice: c }) => {
        const at = { index, start: c.source_span.start, end: c.source_span.end };
        return <div className="choice-record" key={`${index}:${c.source_span.start}:${c.source_span.end}`} data-segment={index} data-choice-view={c.view}>
          <p>{fill(s.segmentLabel, { n: index + 1 })} · {c.candidate ? fill(m.review.choicePair, { span: c.source_span.text, zh: c.candidate.zh, en: c.candidate.en }) : fill(m.review.choiceNotTerm, { span: c.source_span.text })} — {choiceViewText(c.view)}</p>
          <div className="finding-actions">
            {c.view === 'needs_reconfirmation' && view.record?.state !== 'pending' && <button type="button" className="text-button" onClick={() => runTermOccurrenceAction(view, { type: 'reconfirm', at }, { source_span: c.source_span, choice: c.choice, candidate_id: c.candidate?.candidate_id ?? null })}>{s.choiceReconfirm}</button>}
            <button type="button" className="text-button" onClick={() => runTermOccurrenceAction(view, { type: 'clear_choice', at }, { source_span: c.source_span, choice: c.choice, candidate_id: c.candidate?.candidate_id ?? null })}>{m.review.choiceRemove}</button>
          </div>
        </div>;
      })}
    </div>}
    {semantic.long.history.length > 0 && <details className="long-history"><summary>{fill(s.historyTitle, { n: semantic.long.history.length })}</summary>
      <p className="track-note">{s.historyNote}</p>
      {semantic.long.history.map((entry, position) => {
        const restorableSegment = deferredSemantic.long.history === semantic.long.history ? restorable[position] : null;
        return <div className="choice-record" key={`${position}:${entry.source_hash}:${entry.source_span.start}`}>
          <p>{entry.candidate ? fill(m.review.choicePair, { span: entry.source_span.text, zh: entry.candidate.zh, en: entry.candidate.en }) : fill(m.review.choiceNotTerm, { span: entry.source_span.text })}</p>
          <div className="finding-actions">
            {restorableSegment !== null && restorableSegment !== undefined && <button type="button" className="text-button" onClick={() => restoreHistoryAt(position, entry)}>{fill(s.historyRestore, { n: restorableSegment + 1 })}</button>}
            <button type="button" className="text-button" onClick={() => removeHistoryAt(position, entry)}>{s.historyRemove}</button>
          </div>
        </div>;
      })}
    </details>}
  </div> : null;

  return <>
    {tmReceipt && (
      <section
        className="tm-run-receipt"
        data-testid="tm-run-receipt"
        data-reused={tmReceipt.reused}
        data-model-calls={tmReceipt.modelCalls}
        data-retranslated={tmReceipt.retranslated}
        data-pending-retranslate={tmReceipt.pendingRetranslate}
        data-demoted={tmReceipt.demotedByStructureCheck}
        data-structure-status={tmReceipt.structureCheckStatus}
        role="status"
        aria-live="polite"
      >
        <h4>{s.tmReceipt.title}</h4>
        <p className="tm-receipt-summary">
          {fill(s.tmReceipt.summary, {
            reused: tmReceipt.reused,
            baseline: tmReceipt.baselineRequests,
            modelCalls: tmReceipt.modelCalls,
            retranslated: tmReceipt.retranslated,
          })}
          {tmReceipt.pendingRetranslate > 0
            ? fill(s.tmReceipt.pendingSuffix, { pending: tmReceipt.pendingRetranslate })
            : ''}
        </p>
        {tmReceipt.modelCalls === 0 && tmReceipt.pendingRetranslate === 0 && (
          tmReceipt.reused > 0 && tmReceipt.retranslated === 0 ? (
            <p className="tm-receipt-no-model" data-testid="tm-receipt-no-model">{s.tmReceipt.noModelCalled}</p>
          ) : tmReceipt.retranslated > 0 ? (
            <p className="tm-receipt-no-model" data-testid="tm-receipt-no-model">{s.tmReceipt.noModelCalledGeneral}</p>
          ) : null
        )}
        <p className="track-note">
          {fill(s.tmReceipt.detail, {
            referenced: tmReceipt.referenced,
            stale: tmReceipt.staleOrUnknown,
          })}
        </p>
        {tmReceipt.reused > 0 && (
          <p className={tmReceipt.demotedByStructureCheck > 0 ? 'my-memory-recheck-hint' : 'track-note'}>
            {tmReceipt.structureCheckStatus === 'passed'
              ? s.tmReceipt.structurePassed
              : tmReceipt.structureCheckStatus === 'unavailable'
                ? s.tmReceipt.structureUnavailable
                : tmReceipt.structureCheckStatus === 'failed'
                  ? s.tmReceipt.structureFailed
                  : fill(s.tmReceipt.structureDemoted, {
                    n: tmReceipt.demotedByStructureCheck,
                    segments: numberList(tmReceipt.demotedSegmentIndices.map(i => i + 1)),
                  })}
          </p>
        )}
        <p className="track-note">
          {tmReceipt.termsDbRevision
            ? tmReceipt.gameVersion
              ? fill(s.tmReceipt.provenance, { rev: tmReceipt.termsDbRevision.slice(0, 12), game: tmReceipt.gameVersion })
              : fill(s.tmReceipt.provenanceNoGame, { rev: tmReceipt.termsDbRevision.slice(0, 12) })
            : s.tmReceipt.provenanceUnknown}
          {' · '}
          {s.tmReceipt.noTextNote}
        </p>
      </section>
    )}
    {panelActive && (long || translateResumable) && <div className="long-tools" role="group" aria-label={s.segmentsTitle}>
      {translateBlankLong && <div className="long-translate">
        <p>{s.translateLongHint}</p>
        <div className="actions">
          <button type="button" className="primary-button" disabled={runActive || snapshot.tmPreparing || translationClosed} onClick={() => void doc.startTranslateRun()}>{s.translateLong}</button>
        </div>
      </div>}
      {translateResumable && <div className="long-translate">
        <p>{s.translateResumeHint}</p>
        <div className="actions">
          <button type="button" className="primary-button" disabled={pairTranslating !== null || runActive || snapshot.tmPreparing || translationClosed} onClick={() => void doc.startTranslateRun()}>{s.translateResume}</button>
        </div>
      </div>}
      {long && !translateBlankLong && <div className="long-terms">
        <p>{s.runTermHint}</p>
        <div className="actions">
          <button type="button" className={`${translateResumable ? 'secondary-button' : 'primary-button'}${needsRecheck > 0 && termRows.length > 0 && !runActive ? ' recheck-prominent' : ''}`} data-recheck={needsRecheck > 0 && termRows.length > 0 ? 'true' : undefined} disabled={runActive || reviewsClosed || !plan?.cost} onClick={() => doc.startTermRun()}>{runTermLabel}</button>
        </div>
      </div>}
      {long && deferredDraft.alignments !== null && <div className="actions">
        <button type="button" className="secondary-button" disabled={runActive} onClick={() => doc.resetAlignments()}>{s.useAutoAlignment}</button>
      </div>}
    </div>}

    {showSegments && <section className="segment-panel" aria-label={s.segmentsAria}>
      <div className="segment-head">
        <h3>{s.segmentsTitle}</h3>
        {run.kind === 'translate'
          ? <p>{fill(s.translateProgress, { done: progress.done, total: progress.total })}</p>
          : <p>{semanticOn ? fill(s.progress, { done: reviewedCount, total: ready.length }) : fill(s.termProgress, { done: termCounts.current, total: ready.length })}{progress.failed ? fill(s.progressFailed, { n: progress.failed }) : ''}{progress.skipped ? fill(s.progressSkipped, { n: progress.skipped }) : ''}{semanticOn && long ? ` · ${fill(s.termProgress, { done: termCounts.current, total: ready.length })}` : ''}{long && termCounts.saved ? fill(s.termProgressSaved, { n: termCounts.saved }) : ''}{long && termCounts.stale ? fill(s.termProgressStale, { n: termCounts.stale }) : ''}{long && termCounts.finished ? fill(s.termProgressFinished, { n: termCounts.finished }) : ''}</p>}
      </div>
      {runState !== 'idle' && <progress max={Math.max(1, progress.total)} value={progress.done} aria-label={runPhaseLine ?? ''} />}
      {runPhaseLine && <p className="run-phase" role="status" aria-live="polite" data-run-state={runState} data-run-kind={run.kind ?? undefined}>{runPhaseLine}</p>}
      {manualViews.length > 0 && <div className="mismatch-banner" role="status" aria-live="polite" data-mismatch-count={manualViews.length}>
        <p className="mismatch-title"><strong>{fill(s.mismatchTitle, { n: manualViews.length })}</strong></p>
        <p>{s.mismatchBody}</p>
        <p className="track-note">{fill(s.mismatchList, { list: numberList(manualViews.map(v => v.pair.index + 1)) })}</p>
        <button type="button" className="secondary-button" onClick={jumpToManual}>{s.mismatchJump}</button>
      </div>}
      {(semanticOn || contextOn) && <label className="inline-check"><input type="checkbox" checked={usePrecedents} onChange={e => doc.setUsePrecedents(e.target.checked)} />{s.precedents}</label>}
      <div className="actions">
        {(run.phase === 'running' || run.phase === 'waiting') && <button type="button" className="secondary-button" onClick={() => doc.pauseRun()}>{s.pause}</button>}
        {/* Also while the request sent before a pause is still out: continuing then sends nothing until it answers. */}
        {(run.phase === 'paused' || run.phase === 'stopped') && run.items.some(i => i.status === 'queued' || i.status === 'sending')
          && <button type="button" className="secondary-button" onClick={() => doc.resumeRun()}>{run.kind === 'translate' ? s.resumeTranslate : s.resume}</button>}
        {progress.failed > 0 && !runActive && <button type="button" className="secondary-button" onClick={() => doc.retryFailedRunItems()}>{s.retryFailed}</button>}
      </div>
      {manualViews.length > 0 && (singleBreakCounts.source > 0 || singleBreakCounts.target > 0) && <div className="split-lines">
        <p>{fill(s.linesEverywhereHint, { n: manualViews.length, s: singleBreakCounts.source, t: singleBreakCounts.target })}</p>
        <button type="button" className="secondary-button" onClick={linesEverywhere}>{s.linesEverywhere}</button>
      </div>}
      <SegmentChips
        lang={lang}
        views={views}
        deferredSource={deferredSource}
        deferredTarget={deferredTarget}
        deferredSegmentPromptRefs={deferredSegmentPromptRefs}
        run={run}
        runItemsByKey={runItemsByKey}
        runActive={runActive}
        pairTranslating={pairTranslating}
        semanticOn={semanticOn}
        translationClosed={translationClosed}
        promptRefsOn={promptRefsOn}
        selectedSegment={selectedSegment}
        splitOpen={splitOpen}
        doc={doc}
        onSelectSegment={selectSegment}
        onFilterSegment={setSegmentFilter}
        onStartRunForSegment={startRunForSegment}
        onTranslateSegment={translateSegment}
        onToggleSegmentFinished={toggleSegmentFinishedForView}
        onToggleSplit={setSplitOpen}
      />
      {splitOpen !== null && (splitView
        ? <SplitHelper s={s} locale={locale} source={deferredSource} target={deferredTarget} view={splitView} splitAt={splitAt} merge={merge} linesAsParagraphs={linesAsParagraphs}
          pending={activePendingCut} cancelPending={() => setPendingCut(null)} splitPendingOnly={splitPendingOnly} innerRef={splitRef} />
        : <p className="split-helper" role="status">{s.splitResolved} <button type="button" className="text-button" onClick={() => setSplitOpen(null)}>{s.manualClose}</button></p>)}
    </section>}

    {props.termTrack(longTerms)}

    {semanticOn && <section className="semantic-track" aria-labelledby="semantic-title" ref={sectionRef}>
      <div className="track-head">
        <p className="layer-kicker" data-layer="2">{s.layers.l2Title}</p>
        <h3 id="semantic-title">{s.semanticTrackTitle} <span className="tag experimental-tag">{s.experimental}</span></h3>
        <p className="track-note">{s.semanticTrackNote}</p>
        <p className="layer-note">{s.layers.l2Note}</p>
        {coveredCount > 0 && <p className="layer-note layer-covered" data-covered={coveredCount}>{fill(s.layers.l2Covered, { n: coveredCount })}</p>}
        {omittedSemanticIssues > 0 && (
          <p className="review-stale semantic-omitted-notice" role="status" data-testid="semantic-omitted-notice" data-omitted-issues={omittedSemanticIssues}>
            {fill(s.layers.l2Omitted, { n: omittedSemanticIssues })}
          </p>
        )}
      </div>
      {<>
        {pendingViews.length > 0 && !runActive && <p className="run-estimate">{fill(s.estimate, { n: pendingViews.length, chars: estimateChars.toLocaleString(locale) })}
          {poolData ? ` ${fill(s.estimateRemaining, { n: poolData.translations.remaining.toLocaleString(locale), chars: poolData.characters.remaining.toLocaleString(locale) })}` : ''}
          {poolData && (poolData.translations.remaining < pendingViews.length || poolData.characters.remaining < estimateChars) ? ` ${s.estimateShort}` : ''}</p>}
        <div className="actions">
          <button type="button" className="primary-button" disabled={runActive || pendingViews.length === 0 || translationClosed} onClick={startRunAll}>{deferredSemantic.results.length ? s.startPending : s.start}</button>
        </div>
      </>}
      {lastSemanticAction && doc.canUndoLast(lastSemanticAction.marker) && (() => {
        const row = rows.find(r => r.placed.id === lastSemanticAction.placedId);
        return row && row.decision ? <p className="semantic-last" role="status">{s.statuses[row.decision.decision]} · {s.categories[row.placed.issue.category]}
          <button type="button" className="text-button" onClick={() => undoDecision(row)}>{s.undoDecision}</button></p> : null;
      })()}
      {rows.length > 0 && <div className="semantic-body">
        <div className={`semantic-list${drawerOpen ? ' open' : ''}`}>
          <button type="button" className="drawer-toggle secondary-button" aria-expanded={drawerOpen} onClick={() => setDrawerOpen(!drawerOpen)}>{drawerOpen ? s.listClose : fill(s.listToggle, { n: counts.pending })}</button>
          <div className="semantic-filters" role="group" aria-label={s.filterAria}>
            {(['pending', 'reconfirm', 'handled', 'all'] as const).map(id => <button key={id} type="button" className="secondary-button" aria-pressed={statusFilter === id} onClick={() => setStatusFilter(id)}>
              {{ pending: s.statusPending, reconfirm: s.statusReconfirm, handled: s.statusHandled, all: s.statusAll }[id]} {counts[id]}</button>)}
            <label>{s.filterCategory}<select value={categoryFilter} onChange={e => setCategoryFilter(e.target.value)}>
              <option value="all">{s.categoryAll}</option>
              {SEMANTIC_CATEGORIES.map((c: string) => <option key={c} value={c}>{s.categories[c]}</option>)}
            </select></label>
            <label>{s.filterSegment}<select value={segmentFilter === 'all' ? 'all' : String(segmentFilter)} onChange={e => setSegmentFilter(e.target.value === 'all' ? 'all' : Number(e.target.value))}>
              <option value="all">{s.segmentAll}</option>
              {ready.map(v => <option key={v.pair.index} value={v.pair.index}>{fill(s.segmentLabel, { n: v.pair.index + 1 })}</option>)}
            </select></label>
          </div>
          <ol className="semantic-items" role="list" aria-label={s.semanticTrackTitle}>
            {visible.map(r => <li key={r.placed.id}>
              <button type="button" className="semantic-item" data-semantic-id={r.placed.id} aria-current={active?.placed.id === r.placed.id ? 'true' : undefined} onClick={() => { setActiveId(r.placed.id); setDrawerOpen(false); }}>
                <span className="semantic-category">{s.categories[r.placed.issue.category]}</span>
                <span className="semantic-where">{r.segment === null ? '' : fill(s.segmentLabel, { n: r.segment + 1 })}</span>
                <span className="semantic-quote">{r.placed.issue.target_excerpt ?? r.placed.issue.source_excerpt}</span>
                <span className="semantic-state" data-status={r.status}>{s.statuses[r.status]}</span>
              </button>
            </li>)}
          </ol>
          {lowRows.length > 0 && <button type="button" className="text-button low-confidence-toggle" aria-expanded={lowOpen} data-low={lowRows.length}
            onClick={() => setLowOpen(!lowOpen)}>{fill(lowOpen ? s.layers.l2LowHide : s.layers.l2LowShow, { n: lowRows.length })}</button>}
          {visible.length === 0 && <p>{s.emptyFiltered}</p>}
        </div>
        {active && <IssueCard doc={doc} snapshot={snapshot} lang={lang} pool={pool} s={s} m={m} row={active} source={deferredSource} target={deferredTarget} direction={deferredDirection} view={issueRegion} rows={rows} choice={choice} setChoice={setChoice}
          adjusting={adjusting} setAdjusting={setAdjusting} decide={(kind, text) => void decide(active, kind, text)} undo={() => undoDecision(active)}
          canUndo={doc.canUndoSemanticDecision(active.placed.id)}
          position={fill(s.position, { i: activeIndex < 0 ? 1 : activeIndex + 1, n: visible.length })} prev={() => move(-1)} next={() => move(1)} locate={locateActive}
          locateSide={locate} activeMark={activeMark} onReview={activeView && activeView.pair.status === 'ready' && semanticOn && !runActive ? () => startRunForSegment(activeView) : null}
          termbaseEntries={termbaseEntries} onPromoteToTermbase={onPromoteToTermbase} />}
      </div>}
      {rows.length === 0 && deferredSemantic.results.length > 0 && <p>{s.emptyAll}</p>}
    </section>}
  </>;
}

const SegmentChips = memo(function SegmentChips({
  lang,
  views,
  deferredSource,
  deferredTarget,
  deferredSegmentPromptRefs,
  run,
  runItemsByKey,
  runActive,
  pairTranslating,
  semanticOn,
  translationClosed,
  promptRefsOn,
  selectedSegment,
  splitOpen,
  doc,
  onSelectSegment,
  onFilterSegment,
  onStartRunForSegment,
  onTranslateSegment,
  onToggleSegmentFinished,
  onToggleSplit,
}: {
  lang: UiLanguage;
  views: PairView[];
  deferredSource: string;
  deferredTarget: string;
  deferredSegmentPromptRefs: Record<number, PromptReferenceRecord>;
  run: RunState;
  runItemsByKey: Map<string, RunItem> | null;
  runActive: boolean;
  pairTranslating: number | null;
  semanticOn: boolean;
  translationClosed: boolean;
  promptRefsOn: boolean;
  selectedSegment: number | null;
  splitOpen: number | null;
  doc: WorkbenchController;
  onSelectSegment: (index: number | null, view?: PairView) => boolean;
  onFilterSegment: (segment: number | 'all') => void;
  onStartRunForSegment: (view: PairView) => void;
  onTranslateSegment: (view: PairView) => void;
  onToggleSegmentFinished: (view: PairView, nextFinished: boolean) => void;
  onToggleSplit: (segment: number | null) => void;
}) {
  const s = semanticMsg(lang);
  const locale = numberLocale(lang);
  const termStateText = (record: RecordView) => {
    const base = { pending: s.segTermPending, saved: s.segTermSaved, current: s.segTermChecked, stale: s.segTermStale }[record.state];
    if (!record.finished) return base;
    return record.state === 'current' ? s.segFinished : record.state === 'stale' ? s.segFinishedRecheck : `${s.segFinished} · ${base}`;
  };
  return <ol className="segment-chips" role="list">
    {views.map(view => {
      const item = runItemsByKey
        ? (run.kind === 'term' ? runItemsByKey.get(view.termKey) ?? null : runItemsByKey.get(view.itemKey) ?? null)
        : null;
      const itemState = item ? itemDisplayState(run, item) as string : null;
      const record = view.record;
      let label: string;
      if (view.pair.status === 'needs_manual_split') label = s.segManual;
      else if (view.pair.status === 'untranslated') label = s.segUntranslated;
      else if (view.pair.status === 'unpaired_target') label = s.segUnpaired;
      else {
        const runText = itemState === null || itemState === 'done' ? null
          : { queued: s.segQueued, sending: run.kind === 'term' ? s.segTermSending : s.segSending, retrying: s.segRetrying, waiting: s.segWaiting, paused: s.segPaused, failed: s.segFailed, skipped: s.segSkipped }[itemState] ?? null;
        const term = record ? termStateText(record) : null;
        if (runText) label = term ? `${runText} · ${term}` : runText;
        else if (!semanticOn) label = term ?? s.segTermPending;
        else {
          const semanticText = view.result ? (view.result.imported ? s.segImported : s.segReviewed) : view.edited ? s.segEdited : s.segPending;
          label = term ? `${semanticText} · ${term}` : semanticText;
        }
      }
      const sourceCoreLength = view.pair.status === 'untranslated' || (view.pair.status === 'ready' && !view.pair.hard_cut)
        ? scalarLength(view.sCore)
        : 0;
      const segRef = promptRefsOn ? (deferredSegmentPromptRefs[view.pair.index] ?? null) : null;
      const segStale = segRef ? (segRef.sourceText !== view.sCore || segRef.targetText !== view.tCore) : false;
      return <li key={view.itemKey + view.pair.index} className="segment-chip" data-status={view.pair.status} data-current={selectedSegment === view.pair.index ? 'true' : undefined}
        data-run-state={itemState ?? undefined} data-term-state={record?.state} data-finished={record?.finished ? 'true' : undefined}>
        <button type="button" className="text-button" aria-pressed={selectedSegment === view.pair.index} onClick={() => {
          const deselect = selectedSegment === view.pair.index;
          if (!onSelectSegment(deselect ? null : view.pair.index, deselect ? undefined : view)) return;
          onFilterSegment(deselect ? 'all' : view.pair.index);
        }}>
          {fill(s.segmentLabel, { n: view.pair.index + 1 })} · {label}{view.pair.hard_cut ? ` · ${s.segHardCut}` : ''}
        </button>
        {item?.status === 'failed' && !runActive && <button type="button" className="text-button" onClick={() => doc.retryRunItem(item.key)}>{s.segRetry}</button>}
        {record && (record.finished || record.state !== 'pending') && <button type="button" className="text-button" aria-pressed={record.finished}
          onClick={() => onToggleSegmentFinished(view, !record.finished)}>{record.finished ? s.segUnmarkFinished : s.segMarkFinished}</button>}
        {semanticOn && view.pair.status === 'ready' && !runActive && (view.edited || (!view.result && item?.status !== 'failed')) && !translationClosed
          && <button type="button" className="text-button" onClick={() => onStartRunForSegment(view)}>{s.segReview}</button>}
        {view.pair.status === 'untranslated' && <button type="button" className="text-button" disabled={pairTranslating !== null || runActive || translationClosed || sourceCoreLength > SEGMENT_LIMIT} onClick={() => onTranslateSegment(view)}>{s.segTranslate}</button>}
        {view.pair.status === 'ready' && !view.pair.hard_cut && sourceCoreLength <= SEGMENT_LIMIT && <button type="button" className="text-button" disabled={pairTranslating !== null || runActive || translationClosed} onClick={() => onTranslateSegment(view)}>{s.segRetranslate}</button>}
        {view.pair.status === 'needs_manual_split' && <button type="button" className="text-button" aria-expanded={splitOpen === view.pair.index} onClick={() => onToggleSplit(splitOpen === view.pair.index ? null : view.pair.index)}>{splitOpen === view.pair.index ? s.manualClose : s.manualOpen}</button>}
        {view.pair.hard_cut && <p className="segment-hint">{s.hardCutHint}</p>}
        {view.pair.status === 'untranslated' && <p className="segment-hint">{s.untranslatedHint}</p>}
        {view.pair.status === 'unpaired_target' && <p className="segment-hint">{s.unpairedHint}</p>}
        {view.pair.status === 'needs_manual_split' && (() => { const sh = pairShape(deferredSource, deferredTarget, view.pair); return <p className="segment-hint">{fill(s.manualHint, { sp: sh.sourceParagraphs, ss: sh.sourceSentences, sl: sh.sourceLength.toLocaleString(locale), tp: sh.targetParagraphs, ts: sh.targetSentences, tl: sh.targetLength.toLocaleString(locale) })}</p>; })()}
        {segRef && (
          <PromptReferencesPanel
            enabled={promptRefsOn}
            record={segRef}
            stale={segStale}
            compact
            idPrefix={`seg-prompt-refs-${view.pair.index}`}
          />
        )}
      </li>;
    })}
  </ol>;
});

function SplitHelper({ s, locale, source, target, view, splitAt, merge, linesAsParagraphs, pending, cancelPending, splitPendingOnly, innerRef }: {
  s: SemanticMessages; locale: string; source: string; target: string; view: PairView;
  splitAt: (side: 'source' | 'target', offset: number, paired: boolean, label: string) => void; merge: (side: 'source' | 'target', a: number, b: number) => void;
  linesAsParagraphs: (side: 'source' | 'target', region: Region) => void;
  pending: { side: 'source' | 'target'; offset: number; label: string } | null; cancelPending: () => void; splitPendingOnly: () => void;
  innerRef: MutableRefObject<HTMLDivElement | null>;
}) {
  const sc = chars(source); const tc = chars(target);
  const layout = { source: splitLayout(source, view.pair.source), target: splitLayout(target, view.pair.target) };
  const rows = Math.max(layout.source.length, layout.target.length);
  const sideName = { source: s.splitSource, target: s.splitTarget };
  const paired = layout.source.length === layout.target.length;
  const breaks = { source: singleBreaks(source, view.pair.source), target: singleBreaks(target, view.pair.target) };
  const ratios = Array.from({ length: Math.min(layout.source.length, layout.target.length) }, (_, i) => layout.target[i].length / Math.max(1, layout.source[i].length)).sort((a, b) => a - b);
  const median = ratios.length ? ratios[Math.floor(ratios.length / 2)] : 1;
  const unusual = (i: number) => {
    const a = layout.source[i]; const b = layout.target[i];
    if (!a || !b || Math.max(a.length, b.length) < 24) return false;
    const r = b.length / Math.max(1, a.length);
    return r > median * 2.5 || r < median / 2.5;
  };
  const column = (side: 'source' | 'target', i: number) => {
    const para = layout[side][i];
    const list = side === 'source' ? sc : tc;
    if (!para) return <div className="split-cell split-missing">{s.splitMissing}</div>;
    const next = layout[side][i + 1];
    return <div className="split-cell" data-unusual={unusual(i) ? 'true' : undefined}>
      <p className="split-meta">{fill(s.splitRow, { n: i + 1, len: para.length.toLocaleString(locale) })}{unusual(i) ? ` · ${s.splitUnusual}` : ''}</p>
      {para.sentences.map((sentence, j) => <span key={sentence.start} className="split-sentence">
        <span>{slice(list, sentence.start, sentence.end)}</span>
        {j < para.sentences.length - 1 && (() => {
          const label = fill(s.splitInsertAria, { side: sideName[side], n: i + 1, i: j + 1 });
          return <button type="button" className="split-cut" aria-label={label} title={s.splitInsert}
            aria-pressed={pending?.side === side && pending.offset === sentence.end}
            onClick={() => splitAt(side, sentence.end, paired, label)}>↵</button>;
        })()}
      </span>)}
      {next && <button type="button" className="text-button split-merge" aria-label={fill(s.splitMergeAria, { side: sideName[side], n: i + 1 })} onClick={() => merge(side, para.coreEnd, next.coreStart)}>{s.splitMerge}</button>}
    </div>;
  };
  return <div className="split-helper" role="region" aria-label={s.splitTitle} tabIndex={-1} ref={innerRef}>
    <h4>{s.splitTitle}</h4>
    <p>{s.splitIntro}</p>
    {(['source', 'target'] as const).filter(side => breaks[side] > 0).map(side => <p key={side} className="split-lines">
      {fill(s.splitLinesHint, { side: sideName[side], n: breaks[side] })}
      <button type="button" className="secondary-button" onClick={() => linesAsParagraphs(side, view.pair[side])}>{fill(s.splitLines, { side: sideName[side] })}</button>
    </p>)}
    {paired && <p className="track-note">{s.splitPairedHint}</p>}
    {pending && <p className="split-pending" role="status">{fill(s.splitPending, { where: pending.label })}
      <button type="button" className="text-button" onClick={splitPendingOnly}>{fill(s.splitOneSide, { side: sideName[pending.side] })}</button>
      <button type="button" className="text-button" onClick={cancelPending}>{s.adjustCancel}</button></p>}
    <div className="split-grid">
      <p className="split-col-head">{s.splitSource} · {fill(s.splitCount, { n: layout.source.length })}</p>
      <p className="split-col-head">{s.splitTarget} · {fill(s.splitCount, { n: layout.target.length })}</p>
      {Array.from({ length: rows }, (_, i) => <div className="split-row" key={i}>{column('source', i)}{column('target', i)}</div>)}
    </div>
  </div>;
}

type Row = { placed: Placed; status: string; decision: Decision | null; reference: Decision | null; segment: number | null; imported: boolean };
function IssueCard({ doc, snapshot, lang, pool, s, m, row, source, target, direction, view, rows, choice, setChoice, adjusting, setAdjusting, decide, undo, canUndo, position, prev, next, locate, locateSide, activeMark, onReview, termbaseEntries, onPromoteToTermbase }: {
  doc: WorkbenchController; snapshot: WorkbenchSnapshot; lang: UiLanguage; pool: PoolView;
  s: SemanticMessages; m: ReturnType<typeof msg>; row: Row; source: string; target: string; direction: TermbaseDirection; view: PairView | null; rows: Row[];
  choice: 'suggestion' | 'alternative'; setChoice: (c: 'suggestion' | 'alternative') => void;
  adjusting: { placedId: string; text: string } | null; setAdjusting: (a: { placedId: string; text: string } | null) => void;
  decide: (kind: 'accepted' | 'adjusted' | 'ignored', text?: string) => void; undo: () => void; canUndo: boolean;
  position: string; prev: () => void; next: () => void; locate: () => void; locateSide: (side: 'source' | 'target', span: Span) => void;
  activeMark: MutableRefObject<HTMLElement | null>; onReview: (() => void) | null;
  termbaseEntries: readonly TermbaseEntry[];
  onPromoteToTermbase: (item: { source: string; target: string; direction?: TermbaseDirection }) => void;
}) {
  const { placed } = row;
  const issue = placed.issue;
  const handled = isHandled(row.status);
  const withheld = issue.suggestion_withheld !== null;
  const suggestionLive = !!issue.suggestion && !withheld && !!placed.live.suggestion_span;
  const alternative = issue.alternatives[0] ?? null;
  const replacement = choice === 'alternative' && alternative ? alternative.replacement : issue.suggestion?.replacement ?? '';
  const effect = choice === 'alternative' && alternative ? alternative.term_effect : issue.suggestion?.term_effect ?? 'none';
  const range = placed.live.suggestion_span ?? placed.live.target_span;
  const editing = adjusting?.placedId === placed.id ? adjusting : null;
  const others = view ? rows.filter(r => r.placed.id !== placed.id && !isHandled(r.status) && r.segment === view.pair.index) : [];
  const marks = (side: 'source' | 'target') => [
    ...(placed.live[side === 'source' ? 'source_span' : 'target_span'] ? [{ span: placed.live[side === 'source' ? 'source_span' : 'target_span']!, active: true }] : []),
    ...others.flatMap(r => r.placed.live[side === 'source' ? 'source_span' : 'target_span'] ? [{ span: r.placed.live[side === 'source' ? 'source_span' : 'target_span']!, active: false }] : []),
  ];
  const promoteSource = (placed.live.source_span?.text ?? issue.source_excerpt ?? '').trim();
  const promoteTarget = (editing?.text.trim() || replacement.trim() || placed.live.target_span?.text || issue.target_excerpt || '').trim();
  const issueInTermbase = !!promoteSource && !!promoteTarget
    && !!findMatchingTermbaseEntry(termbaseEntries, { source: promoteSource, target: promoteTarget, direction });
  return <article className="semantic-card" aria-labelledby="semantic-card-title">
    <div className="finding-nav">
      <button type="button" className="secondary-button" onClick={prev}>{withShortcut(s.navPrev)}</button>
      <button type="button" className="secondary-button" onClick={next}>{withShortcut(s.navNext)}</button>
      <button type="button" className="secondary-button" onClick={locate}>{withShortcut(s.locate)}</button>
      <p className="finding-position">{position}</p>
    </div>
    <h4 id="semantic-card-title"><span className="semantic-category">{s.categories[issue.category]}</span>{row.segment === null ? '' : ` · ${fill(s.segmentLabel, { n: row.segment + 1 })}`}</h4>
    <p className="semantic-meta">{fill(s.confidence, { c: (s.confidences as Record<string, string>)[issue.confidence] ?? issue.confidence })} · <span className="semantic-state" data-status={row.status}>{s.statuses[row.status]}</span>{row.imported ? ` · ${s.importedBadge}` : ''}</p>
    {row.reference && <p className="semantic-reference">{fill(s.reference, { d: s.statuses[row.reference.decision] })}{row.reference.applied_text ? `：${row.reference.applied_text}` : ''}</p>}
    <div className="excerpt-labeled"><span className="excerpt-tag">{s.sourceLabel}</span><Snippet text={source} span={placed.live.source_span} missing={issue.source_span ? s.statuses.stale : s.sourceMissing} /></div>
    <div className="excerpt-labeled"><span className="excerpt-tag">{s.targetLabel}</span><Snippet text={target} span={placed.live.target_span} missing={issue.target_span ? s.statuses.stale : s.targetMissing} /></div>
    <p className="semantic-rationale"><strong>{s.rationale}</strong> {issue.rationale}</p>
    {withheld ? <p className="semantic-withheld">{s.withheld}</p>
      : issue.suggestion ? <div className="semantic-suggestion">
        {alternative && <div className="suggestion-choice" role="radiogroup" aria-label={s.suggestionChoiceAria}>
          <label><input type="radio" name={`choice-${placed.id}`} checked={choice === 'suggestion'} onChange={() => setChoice('suggestion')} />{s.suggestion}</label>
          <label><input type="radio" name={`choice-${placed.id}`} checked={choice === 'alternative'} onChange={() => setChoice('alternative')} />{s.alternative}</label>
        </div>}
        <p className="review-excerpt"><strong>{choice === 'alternative' && alternative ? s.alternative : s.suggestion}</strong> {placed.live.suggestion_span ? <><del>{placed.live.suggestion_span.text}</del> → </> : null}<ins>{replacement}</ins></p>
        {s.termEffects[effect] && <p className="term-effect">{s.termEffects[effect]}</p>}
        {!handled && !placed.stale && suggestionLive && placed.live.suggestion_span && row.segment !== null && (
          <RepairPreviewBox key={`${placed.id}:${choice}`} doc={doc} snapshot={snapshot} lang={lang} pool={pool} segmentIndex={row.segment} targetSpan={placed.live.suggestion_span} replacement={replacement} />
        )}
      </div> : <p className="semantic-withheld">{s.noSuggestion}</p>}
    {editing && range && <div className="semantic-adjust">
      <p><strong>{s.adjustRange}</strong> <span className="review-excerpt">{range.text}</span></p>
      <label htmlFor={`adjust-${placed.id}`}>{s.adjustText}</label>
      <textarea id={`adjust-${placed.id}`} rows={3} value={editing.text} onChange={e => setAdjusting({ placedId: placed.id, text: e.target.value })} />
      <p className="review-excerpt">{s.adjustPreview}：<del>{range.text}</del> → <ins>{editing.text}</ins></p>
      {row.segment !== null && editing.text.trim() && editing.text !== range.text && (
        <RepairPreviewBox key={`${placed.id}:adjust`} doc={doc} snapshot={snapshot} lang={lang} pool={pool} segmentIndex={row.segment} targetSpan={range} replacement={editing.text} onApplied={() => setAdjusting(null)} />
      )}
      <div className="actions">
        <button type="button" className="primary-button" disabled={!editing.text.trim() || editing.text === range.text} onClick={() => decide('adjusted', editing.text)}>{s.adjustApply}</button>
        <button type="button" className="secondary-button" onClick={() => setAdjusting(null)}>{s.adjustCancel}</button>
      </div>
    </div>}
    <div className="finding-actions semantic-actions">
      {!handled && <>
        {!withheld && issue.suggestion && <button type="button" className="primary-button" disabled={!suggestionLive || placed.stale} onClick={() => decide('accepted')}>{s.accept}</button>}
        <button type="button" className="secondary-button" disabled={!range || placed.stale} onClick={() => setAdjusting({ placedId: placed.id, text: suggestionLive && !withheld ? replacement : range?.text ?? '' })}>{s.adjust}</button>
        <button type="button" className="secondary-button" onClick={() => decide('ignored')}>{s.ignore}</button>
      </>}
      {handled && <button type="button" className="secondary-button" disabled={!canUndo} title={canUndo ? undefined : s.undoBlocked} onClick={undo}>{s.undoDecision}</button>}
      {placed.stale && onReview && <button type="button" className="secondary-button" onClick={onReview}>{s.segReview}</button>}
      {placed.live.source_span && <button type="button" className="text-button" onClick={() => locateSide('source', placed.live.source_span!)}>{m.review.jumpSource}</button>}
      {placed.live.target_span && <button type="button" className="text-button" onClick={() => locateSide('target', placed.live.target_span!)}>{m.review.jumpTarget}</button>}
      {promoteSource && <button type="button" className="text-button" onClick={() => onPromoteToTermbase({ source: promoteSource, target: promoteTarget, direction })}>{issueInTermbase ? m.termbase.alreadyInTermbase : m.termbase.promoteButton}</button>}
    </div>
    {handled && !canUndo && <p className="track-note">{s.undoBlocked}</p>}
    {view && <div className="compare-view" role="group" aria-label={s.compareAria}>
      <p className="compare-title">{fill(s.compareTitle, { n: view.pair.index + 1 })}</p>
      <div className="compare-columns">
        <div className="compare-side"><span className="excerpt-tag">{s.sourceLabel}</span>
          <Marked text={sliceScalarRange(source, view.pair.source.core_start, view.pair.source.core_end)} offset={view.pair.source.core_start} marks={marks('source')} activeRef={activeMark} /></div>
        <div className="compare-side"><span className="excerpt-tag">{s.targetLabel}</span>
          <Marked text={sliceScalarRange(target, view.pair.target.core_start, view.pair.target.core_end)} offset={view.pair.target.core_start} marks={marks('target')} activeRef={activeMark} /></div>
      </div>
    </div>}
  </article>;
}
