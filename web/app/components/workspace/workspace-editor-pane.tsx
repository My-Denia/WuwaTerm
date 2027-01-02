'use client';

import { memo, useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode, type RefObject } from 'react';
import { SEGMENT_LIMIT } from '../../../lib/segmentation';
import { offsets, type AlignmentCell } from '../../../lib/ownership';
import { hasTargetContent, projection, sourceChars, targetChars } from '../../../lib/draft-ownership';
import { spanAt } from '../../../lib/text-offsets.js';
import { fill, msg } from '../../../lib/messages';
import type { PoolView } from '../../../lib/runtime-store';
import { semanticMsg } from '../../../lib/semantic-messages';
import type { ManualAttentionDetail } from '../semantic-workbench';
import type { ProofsheetDelimiter } from '../../../lib/structured-formats';
import { numberLocale, type UiLanguage } from '../../../lib/ui-language';
import { usesSharedQuota } from '../../../lib/ui-runtime';
import { shallowEqual, useSettledSlice, useWorkbenchSelector } from '../../../lib/use-workbench-selector';
import { selectEditorPaneSnapshot } from '../../../lib/workbench-selector';
import type { WorkbenchController, WorkbenchSnapshot } from '../../../lib/workbench-controller';
import { userMemoryContextOn as sharingSupported } from '../../../lib/workbench-store';
import type { ScalarOffset, Span, TranslationPart } from '../../../lib/workbench-model';
import {
  EditorSurfaceAdapter,
  type EditorEdit,
  type EditorHighlight,
  type EditorHighlightClickInfo,
  type EditorSurfaceHandle,
} from '../editor-surface';
import type { TermbaseExternalFeedback } from '../my-terms';
import { PromptReferencesPanel } from '../prompt-references-panel';
import { RequestId } from '../request-feedback';
import { LocalDraftBar } from './local-draft-bar';
import type { LocalDraftControls } from './use-local-draft';
import { TargetEditor } from './target-editor';
import { TranslateRun } from './translate-run';
import { WORKSPACE_HIGHLIGHT_CAP } from './workspace-highlights';

const selectSendingRun = (s: WorkbenchSnapshot) => s.run.kind === 'translate' && (s.run.phase === 'running' || s.run.phase === 'waiting');

const EditorCharCount = memo(function EditorCharCount({ doc, lang, quick }: {
  doc: WorkbenchController;
  lang: UiLanguage;
  quick: boolean;
}) {
  const { sourceLength, targetLength } = useWorkbenchSelector(
    doc,
    useCallback((s: WorkbenchSnapshot) => ({
      sourceLength: sourceChars(s.draft),
      targetLength: quick ? 0 : targetChars(s.draft),
    }), [quick]),
    shallowEqual,
  );
  const m = msg(lang);
  const locale = numberLocale(lang);
  const text = !(sourceLength || targetLength) ? ''
    : quick ? fill(m.translation.charCount, { n: sourceLength.toLocaleString(locale) })
    : fill(m.review.charCounts, { s: sourceLength.toLocaleString(locale), t: targetLength.toLocaleString(locale) });
  return <span aria-live="polite">{text}</span>;
});

const DocumentPromptReferences = memo(function DocumentPromptReferences({ doc, enabled }: {
  doc: WorkbenchController;
  enabled: boolean;
}) {
  const { docRef, stale } = useWorkbenchSelector(
    doc,
    (s: WorkbenchSnapshot) => {
      const ref = s.documentPromptReference;
      return {
        docRef: ref,
        stale: !!ref && (
          ref.sourceRevision !== s.sourceRevision
          || ref.targetRevision !== s.targetRevision
          || ref.sourceText !== s.draft.source
          || ref.targetText !== s.draft.target
        ),
      };
    },
    shallowEqual,
  );
  if (!enabled || !docRef) return null;
  return (
    <PromptReferencesPanel
      enabled={enabled}
      record={docRef}
      stale={stale}
      onClear={() => doc.clearPromptReferences()}
      idPrefix="doc-prompt-refs"
    />
  );
});

function TranslationElapsed({ lang }: { lang: UiLanguage }) {
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    const start = Date.now();
    const tick = () => setSeconds(Math.floor((Date.now() - start) / 1000));
    let timer: number | undefined;
    function updateVisibility() {
      window.clearInterval(timer);
      if (document.hidden) return;
      tick();
      timer = window.setInterval(tick, 1000);
    }
    updateVisibility();
    document.addEventListener('visibilitychange', updateVisibility);
    return () => {
      document.removeEventListener('visibilitychange', updateVisibility);
      window.clearInterval(timer);
    };
  }, []);
  return seconds < 2 ? null : <p className="notice-state wait-elapsed" data-waited={seconds}>
    {fill(msg(lang).translation.loadingElapsed, { n: seconds })}
  </p>;
}

/** Rarely used tools, exports and switches, folded so the main actions stay few. */
function MoreActions({ label, testId, children }: { label: string; testId: 'tools-menu' | 'export-menu'; children: ReactNode }) {
  return (
    <details className="more-actions-menu" data-testid={testId}>
      <summary className="secondary-button">{label}</summary>
      <div className="more-actions-list">{children}</div>
    </details>
  );
}

type Props = {
  lang: UiLanguage;
  doc: WorkbenchController;
  pool: PoolView;
  quick: boolean;
  promptRefsOn: boolean;
  contextOn: boolean;
  validInput: boolean;
  reviewsClosed: boolean;
  semanticRunActive: boolean;
  holdsWork: boolean;
  basisChanged: boolean;
  copied: 'done' | 'failed' | null;
  saveStateText: string;
  localDraft: LocalDraftControls;
  noticeText: string;
  errorTextValue: string;
  errorDetails: string[];
  termbaseFeedback: TermbaseExternalFeedback | null;
  editorLayout: 'split' | 'stacked';
  onToggleEditorLayout: () => void;
  syncScroll: boolean;
  onToggleSyncScroll: () => void;
  markdownPreview: boolean;
  onToggleMarkdownPreview: () => void;
  onLookupSelection: (side: 'source' | 'target') => void;
  onInspectSelection: (side: 'source' | 'target') => void;
  onHighlightClick: (side: 'source' | 'target', info: EditorHighlightClickInfo) => void;
  onPromoteSelection: () => void;
  onConcordanceSelection: () => void;
  sourceHighlights: readonly EditorHighlight[] | null | undefined;
  targetHighlights: readonly EditorHighlight[] | null | undefined;
  omittedHighlights?: number;
  pairingOpen: boolean;
  setPairing: (open: boolean) => void;
  onTranslateSegment: (part: TranslationPart) => void;
  onJumpTo: (side: 'source' | 'target', span: Span) => void;
  sourceEditor: RefObject<EditorSurfaceHandle | null>;
  targetEditor: RefObject<EditorSurfaceHandle | null>;
  fileBox: RefObject<HTMLInputElement | null>;
  onSubmit: (event: FormEvent) => void;
  /** The review panel beside the manuscript: closed until asked for, with the number of things it holds to handle. */
  reviewOpen: boolean;
  reviewCount: number;
  /** Parts that have to be split by hand; said next to the texts while the panel is closed. */
  manualSplits: number;
  manualDetail?: ManualAttentionDetail;
  onToggleReview: () => void;
  onOpenPanel: (tab: 'review' | 'terms' | 'memory') => void;
  hasPersonalEntries: boolean;
  semanticOn: boolean;
  onTranslate: () => void;
  onEditorScroll: (origin: 'source' | 'target', ratio: number) => void;
  onCursorChange: (side: 'source' | 'target', offset: ScalarOffset) => void;
  onEditSide: (side: 'source' | 'target') => (value: string, edit: EditorEdit) => void;
  onCopyTranslation: () => void;
  onImportFile: (file?: File) => void;
  onClearDraft: () => void;
  onSave: (resolveConflicts: boolean) => void;
  onExportProseTxt: () => void;
  onExportTxt: () => void;
  onExportStructured: (bilingual?: boolean) => void;
  onExportProofsheet: (delimiter?: ProofsheetDelimiter) => void;
  onChangeStructuredColumns: (sourceColIndex: number, targetColIndex: number) => void;
  onExportResult: () => void;
  onExportMarkdown: () => void;
};

// Keep selection and keyboard navigation in whole-lane indices. Only the
// visible range needs preview text, DOM nodes or event handlers.
const PASSAGES = 100;
const Pairing = memo(function Pairing({ pairingOpen: open, setPairing: setOpen, doc, lang, sourceEditor, targetEditor, onJumpTo, onTranslateSegment, disabled, pool }:
  Pick<Props, 'pairingOpen' | 'setPairing' | 'doc' | 'lang' | 'sourceEditor' | 'targetEditor' | 'onJumpTo' | 'onTranslateSegment' | 'pool'> & {
    disabled: boolean;
  }) {
  const m = msg(lang).review;
  const s = semanticMsg(lang);
  const header = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!open || !header.current) return;
    header.current.focus({ preventScroll: true });
    header.current.closest('.pair-tools')?.scrollIntoView({ block: 'nearest' });
  }, [open]);
  const liveOpenDraft = useWorkbenchSelector(doc, useCallback((snap: WorkbenchSnapshot) => (open ? snap.draft : null), [open]));
  const collapsed = useSettledSlice(doc, snap => {
    const { proposed, unresolved, omitted } = projection(snap.draft).overview;
    return { proposed, unresolved, omitted };
  }, { active: !open, isEqual: shallowEqual, shouldDebounce: (p, n) => n.draft !== p.draft });
  const shown = liveOpenDraft;
  const { proposed, unresolved, omitted } = open && shown ? projection(shown).overview : collapsed;
  const busy = disabled;
  type Side = 'source' | 'target';
  type Range = [number, number];
  const layout = useMemo(() => open && shown ? projection(shown).query<{
    lanes: [AlignmentCell[], AlignmentCell[]];
    together: boolean;
    attention: [0 | 1, number][];
  }>({ op: 'pairing' }) : null, [open, shown]);
  const lanes = layout?.lanes;
  type Picked = { draft: WorkbenchSnapshot['draft']; source?: Range; target?: Range };
  const [pick, setPick] = useState<Picked>();
  // Open on the first passage to check, without selecting or accepting
  // either side. Explicit navigation always takes precedence.
  const [page, setPosition] = useState<Record<Side, number>>();
  const position = page ?? {
    source: layout?.attention.find(([col]) => col === 0)?.[1] ?? 0,
    target: layout?.attention.find(([col]) => col === 1)?.[1] ?? 0,
  };
  function first(side: Side, size: number) {
    const last = Math.max(0, size - 1);
    const row = Math.min(position[layout?.together ? 'source' : side], last);
    return row - row % PASSAGES;
  }
  function visit(side: Side, i: number, focus = true, partner?: number | null) {
    const other = side === 'source' ? 'target' : 'source';
    const start = i - i % PASSAGES;
    const peerStart = layout?.together ? start : partner == null ? position[other] : partner - partner % PASSAGES;
    if (!page || start !== position[side] || peerStart !== position[other]) {
      setPosition({ ...position, [side]: start, [other]: peerStart });
    }
    if (!focus) return;
    const row = () => document.querySelector<HTMLButtonElement>(`#pair-list [data-side="${side}"] [data-row="${i}"]`);
    const now = row();
    if (now) now.focus();
    else requestAnimationFrame(() => row()?.focus());
  }
  function choose(side: Side, i: number, next: Picked, focus = false) {
    setPick(next);
    const r = next[side];
    const partner = r && r[0] === r[1] && !(next.source && next.target)
      ? lanes?.[side === 'source' ? 0 : 1][i]?.other : null;
    visit(side, i, focus, partner);
  }
  const selected = shown && pick?.draft === shown && (pick.source || pick.target) ? pick : null;
  const oneSide = selected && (!selected.source || !selected.target) ? (selected.source ? 'source' : 'target') : null;
  const singlePick = oneSide && selected?.[oneSide];
  const cell = singlePick && lanes && singlePick[0] === singlePick[1]
    ? lanes[oneSide === 'source' ? 0 : 1][singlePick[0]] : null;
  const peer = cell?.other == null ? null : { side: oneSide === 'source' ? 'target' : 'source', index: cell.other };
  const otherSide = peer?.side;
  const otherIndex = peer?.index;
  useEffect(() => {
    if (otherSide && !layout?.together) {
      document.querySelector(`#pair-list [data-side="${otherSide}"] [aria-current="true"]`)?.scrollIntoView({ block: 'nearest' });
    }
  }, [layout, otherSide, otherIndex]);
  function nextGap() {
    if (!layout?.attention.length) return;
    const sides = ['source', 'target'] as const;
    const at = layout.attention.findIndex(([col, i]) => selected?.[sides[col]]?.[1] === i);
    const [col, i] = (at >= 0 ? layout.attention[at + 1]
      : layout.attention.find(([col, i]) => i >= first(sides[col], layout.lanes[col].length)))
      ?? layout.attention[0]!;
    const side = sides[col];
    choose(side, i, { draft: shown!, [side]: [i, i] }, true);
  }
  const labels = { proposal: m.uncertain, linked: m.paired, changed: m.changedSource, pending: m.waiting,
    omitted: m.skipped, uncertain: m.uncertain, loose: m.loose };
  const span = (side: Side, coordinates: Range) => spanAt(offsets(shown![side]), coordinates);
  const range = (side: Side, includePeer = false) => {
    if (!lanes || !selected) return (side === 'source' ? sourceEditor : targetEditor).current?.selection() ?? null;
    const lane = lanes[side === 'source' ? 0 : 1];
    if (includePeer && peer?.side === side) return span(side, lane[peer.index]!.span);
    const r = selected[side];
    return r ? span(side, [lane[r[0]]!.span[0], lane[r[1]]!.span[1]]) : null;
  };
  function record(action: 'align' | 'order' | 'release' | 'pending' | 'omit') {
    if (shown && doc.recordAlignment(range('source', action === 'align'), range('target', action === 'align'), action, shown)) setPick(undefined);
  }
  function locate() {
    if (!shown || doc.getSnapshot().draft !== shown) return;
    for (const side of ['source', 'target'] as const) {
      const place = range(side, true);
      if (place) onJumpTo(side, place);
      else {
        const editor = (side === 'source' ? sourceEditor : targetEditor).current;
        const old = editor?.selection();
        if (old) editor?.setCaret(old.end, shown[side]);
      }
    }
    setPick(undefined);
  }
  function jump(side: Side, size: number, title: string) {
    return size > PASSAGES && <select aria-label={title} disabled={busy} value={first(side, size)}
      onChange={e => visit(side, Number(e.target.value))}>
      {Array.from({ length: Math.ceil(size / PASSAGES) }, (_, index) =>
        <option value={index * PASSAGES} key={index}>{index * PASSAGES + 1}–{Math.min(size, (index + 1) * PASSAGES)}</option>)}
    </select>;
  }
  function marked(side: Side, title: string) {
    const r = selected?.[side] ?? (peer?.side === side ? [peer.index, peer.index] as const : null);
    return r && <button type="button" className="text-button" onClick={() => visit(side, r[0])}>
      {title} {r[0] + 1}{r[0] !== r[1] && '–' + (r[1] + 1)}
    </button>;
  }
  function column(side: Side, lane: AlignmentCell[], title: string) {
    const r = selected?.[side];
    const start = first(side, lane.length);
    const visible = lane.slice(start, start + PASSAGES);
    const activeRow = r?.[0] ?? (peer?.side === side ? peer.index : start);
    const entry = activeRow >= start && activeRow < start + visible.length ? activeRow : start;
    return <ol key={side + start} aria-label={title} data-side={side} start={start + 1}
      style={layout?.together && visible.length ? { gridRow: `1 / span ${visible.length}` } : undefined}>
      {visible.map((cell, offset) => {
        const i = start + offset;
        const active = !!r && r[0] <= i && i <= r[1];
        const related = peer?.side === side && peer.index === i;
        const [a, b] = cell.span;
        const cut = !related && !(active && r?.[0] === r?.[1]) && b - a > 160;
        return <li key={a} aria-posinset={i + 1} aria-setsize={lane.length}>
          <button type="button" className="secondary-button" aria-pressed={active} aria-current={related || undefined}
            disabled={busy} data-row={i} tabIndex={i === entry ? 0 : -1}
            onKeyDown={e => {
              if (e.altKey || e.ctrlKey || e.metaKey || e.nativeEvent.isComposing) return;
              const j = e.key === 'ArrowDown' ? i + 1 : e.key === 'ArrowUp' ? i - 1
                : e.key === 'Home' ? 0 : e.key === 'End' ? lane.length - 1 : -1;
              if (j < 0 || j >= lane.length) return;
              e.preventDefault();
              if (e.shiftKey) {
                const anchor = !r ? i : i === r[0] ? r[1] : r[0];
                choose(side, j, { ...selected, draft: shown!, [side]: [Math.min(anchor, j), Math.max(anchor, j)] }, true);
              } else visit(side, j);
            }}
            onClick={() => {
              const value: Range | undefined = active ? undefined
                : r && r[0] === r[1] ? [Math.min(r[0], i), Math.max(r[0], i)] : [i, i];
              choose(side, i, { ...selected, draft: shown!, [side]: value });
            }}>
            <span className="pair-number">{i + 1} · {labels[cell.kind]}{cell.other === null ? '' : ' ↔ ' + (cell.other + 1)}</span>
            <span dir="auto">{span(side, [a, cut ? a + 160 : b]).text}{cut ? '…' : ''}</span>
          </button>
        </li>;
      })}</ol>;
  }
  const summary = proposed ? s.compareOrder : unresolved
    ? fill(m.uncertainCount, { n: unresolved }) : m.pairing;
  const both = !selected || !!(selected.source && selected.target);
  const equal = selected?.source && selected.target && selected.source[1] - selected.source[0] === selected.target[1] - selected.target[0];
  const single = !selected && lanes?.[0].length === 1 && lanes[0][0]?.divisions ? lanes[0][0] : null;
  const index = selected?.source?.[0];
  const unit = oneSide === 'source' ? cell : null;
  const divide = single ?? unit;
  const paired = unit?.other != null && (unit.kind === 'linked' || unit.kind === 'changed')
    ? lanes?.[1][unit.other] : null;
  const part = unit && typeof index === 'number' && (paired || unit.kind === 'pending') && unit.span[1] - unit.span[0] <= SEGMENT_LIMIT
    ? { index, sourceSpan: span('source', unit.span), targetSpan: paired ? span('target', paired.span) : null } : null;
  const splitGroup = !!divide?.divisions && divide.other !== null && lanes && <button type="button" className="secondary-button" disabled={busy}
      onClick={() => {
        const target = lanes[1][divide.other!];
        if (shown && target && doc.recordAlignment(span('source', divide.span), span('target', target.span), 'order', shown)) setPick(undefined);
      }}>{fill(m.pairDivide, { n: divide.divisions })}</button>;
  const commands = <>
    {peer && (cell?.kind === 'proposal' || cell?.kind === 'changed') &&
      <button type="button" disabled={busy} onClick={() => record('align')}>{m.confirmThisPair}</button>}
    {part && <button type="button" disabled={busy || doc.translationClosed(pool, part)} onClick={() => {
      if (shown && doc.getSnapshot().draft === shown) onTranslateSegment(part);
    }}>{paired ? s.segRetranslate + ' ↔ ' + (unit!.other! + 1) : s.segTranslate}</button>}
    {both && (!selected || (equal && selected.source![0] !== selected.source![1])) &&
      <button type="button" className="secondary-button" disabled={busy} onClick={() => record('order')}>{m.pairOrder}</button>}
    {both && <button type="button" className="secondary-button" disabled={busy || !shown || !hasTargetContent(shown)} onClick={() => record('align')}>{m.alignmentConfirm}</button>}
    {(!selected || (selected.source && !selected.target)) && <>
      <button type="button" className="secondary-button" disabled={busy} onClick={() => record('pending')}>{m.alignmentPending}</button>
      <button type="button" className="secondary-button" disabled={busy} onClick={() => record('omit')}>{m.alignmentOmit}</button>
      <button type="button" className="secondary-button" disabled={busy} onClick={() => record('release')}>{m.alignmentRemove}</button>
    </>}
  </>;
  return <div className={proposed ? 'pair-tools pair-check' : 'pair-tools'}>
    <div className="pair-header">
      <button ref={header} type="button" className="text-button" aria-expanded={open} aria-controls="pair-list"
        onClick={() => { setOpen(!open); setPick(undefined); }}>{summary}</button>
      {!open && proposed > 0 && <span>{fill(s.checkOrder, { count: proposed })}</span>}
      {!!omitted && <span>{fill(m.skippedCount, { n: omitted })}</span>}
    </div>
    <div id="pair-list" hidden={!open}>
      {layout && lanes && <>
        <div className="pair-guide">
          <span>{m.alignmentIntro}</span>
          {layout.together && jump('source', lanes[0].length, m.pairRange)}
          {!!layout.attention.length && <button type="button" className="text-button" disabled={busy} onClick={nextGap}>
            {fill(m.pairNext, { n: layout.attention.length })}</button>}
        </div>
        <div className="pair-titles">
          <div><strong>{m.sourceLabel} · {lanes[0].length}</strong>
            {!layout.together && jump('source', lanes[0].length, m.sourceLabel + ' · ' + m.pairRange)}</div>
          <div><strong>{m.targetLabel} · {lanes[1].length}</strong>
            {!layout.together && jump('target', lanes[1].length, m.targetLabel + ' · ' + m.pairRange)}</div>
        </div>
        <div className="pair-lanes" data-together={layout.together}
          key={layout.together ? first('source', lanes[0].length) : 'separate'}>
          {column('source', lanes[0], m.sourceLabel)}
          {column('target', lanes[1], m.targetLabel)}
        </div>
      </>}
      <div className="pair-actions">
        {!selected && proposed > 0 && <button type="button" disabled={busy}
          onClick={() => {
            if (shown && doc.confirmOrder(shown)) {
              setOpen(false);
              header.current?.focus({ preventScroll: true });
            }
          }}>{s.confirmOrder}</button>}
        {lanes?.some(lane => lane.length > PASSAGES) && (selected
          ? <>{marked('source', m.sourceLabel)}{marked('target', m.targetLabel)}</>
          : proposed > 0 && <span>{fill(m.allPairs, { n: proposed })}</span>)}
        {selected && <button type="button" className="text-button" disabled={busy} onClick={locate}>{m.locatePair}</button>}
        {splitGroup}
        {selected ? commands : <details className="pair-selection">
          <summary>{m.pairSelection}</summary>
          <div className="pair-actions">{commands}</div>
        </details>}
      </div>
    </div>
  </div>;
});

export const WorkspaceEditorPane = memo(function WorkspaceEditorPane({
  lang,
  doc,
  pool,
  quick,
  promptRefsOn,
  contextOn,
  validInput,
  reviewsClosed,
  semanticRunActive,
  holdsWork,
  basisChanged,
  copied,
  saveStateText,
  localDraft,
  noticeText,
  errorTextValue,
  errorDetails,
  termbaseFeedback,
  editorLayout,
  onToggleEditorLayout,
  syncScroll,
  onToggleSyncScroll,
  markdownPreview,
  onToggleMarkdownPreview,
  onLookupSelection,
  onInspectSelection,
  onHighlightClick,
  onPromoteSelection,
  onConcordanceSelection,
  sourceHighlights,
  targetHighlights,
  omittedHighlights = 0,
  onJumpTo,
  pairingOpen,
  setPairing,
  onTranslateSegment,
  sourceEditor,
  targetEditor,
  fileBox,
  onSubmit,
  reviewOpen,
  reviewCount,
  manualSplits,
  manualDetail = null,
  onToggleReview,
  onOpenPanel,
  hasPersonalEntries,
  semanticOn,
  onTranslate,
  onEditorScroll,
  onCursorChange,
  onEditSide,
  onCopyTranslation,
  onImportFile,
  onClearDraft,
  onSave,
  onExportProseTxt,
  onExportTxt,
  onExportStructured,
  onExportProofsheet,
  onChangeStructuredColumns,
  onExportResult,
  onExportMarkdown,
}: Props) {
  const m = msg(lang);
  const w = m.workspace;
  const snapshot = useWorkbenchSelector(doc, selectEditorPaneSnapshot, shallowEqual);
  // A translation that can go on has its continue button; starting it over is not offered beside it.
  const canResumeRun = useWorkbenchSelector(doc, useCallback(() => doc.canResumeTranslateRun(), [doc]));
  const userMemoryContextOn = sharingSupported(snapshot.capabilities);
  const {
    hasTarget, hasSourceContent, hasTargetContent, longSource,
    hasLatestReport, canUndo, canUndoAutoPropagate, documentCheckpoint,
    phase, translating, error,
    translationStream, redoCount, structuredFormat, lastAutoPropagate,
  } = snapshot;
  const [streamReadyOpenKey, setStreamReadyOpenKey] = useState<string | null>(null);
  const [streamCopyState, setStreamCopyState] = useState<string | null>(null);
  const streamReadyKey = translationStream?.status === 'ready_unapplied'
    ? `${translationStream.requestId ?? ''}:${translationStream.previewText.length}`
    : null;
  const streamReadyExpanded = streamReadyKey !== null && streamReadyOpenKey === streamReadyKey;
  async function copyStreamPreview(key: string, text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setStreamCopyState(key);
      setTimeout(() => setStreamCopyState(prev => (prev === key ? null : prev)), 1800);
    } catch {
      /* clipboard unavailable */
    }
  }
  const autoPropagateSkipped = lastAutoPropagate
    ? lastAutoPropagate.skippedProtected + lastAutoPropagate.skippedConfirmed
    : 0;
  const autoPropagateDiffContext = lastAutoPropagate?.skippedDifferentContext ?? 0;
  const autoPropagateText = !lastAutoPropagate
    ? ''
    : lastAutoPropagate.applied === 0
      ? fill(m.segmentFilter.propagatedBannerOnlyDiffContext, { diffContext: autoPropagateDiffContext })
      : autoPropagateSkipped > 0 && autoPropagateDiffContext > 0
        ? fill(m.segmentFilter.propagatedBannerSkippedAndDiffContext, {
            n: lastAutoPropagate.applied,
            skipped: autoPropagateSkipped,
            diffContext: autoPropagateDiffContext,
          })
        : autoPropagateDiffContext > 0
          ? fill(m.segmentFilter.propagatedBannerDiffContext, {
              n: lastAutoPropagate.applied,
              diffContext: autoPropagateDiffContext,
            })
          : autoPropagateSkipped > 0
            ? fill(m.segmentFilter.propagatedBannerSkipped, {
                n: lastAutoPropagate.applied,
                skipped: autoPropagateSkipped,
              })
            : fill(m.segmentFilter.propagatedBanner, { n: lastAutoPropagate.applied });
  const structuredPillText = structuredFormat
    ? fill(
      structuredFormat.kind === 'srt'
        ? m.structured.pillSrt
        : structuredFormat.kind === 'csv'
          ? m.structured.pillCsv
          : structuredFormat.kind === 'tsv'
            ? m.structured.pillTsv
            : m.structured.pillJson,
      { n: structuredFormat.segmentCount },
    )
    : null;
  const structuredExportLabel = structuredFormat
    ? structuredFormat.kind === 'srt'
      ? m.structured.exportOriginalSrt
      : structuredFormat.kind === 'csv'
        ? m.structured.exportOriginalCsv
        : structuredFormat.kind === 'tsv'
          ? m.structured.exportOriginalTsv
          : m.structured.exportOriginalJson
    : null;
  // The last whole-text translation describes the editors only while both texts are still the ones it produced.
  const quickResult = snapshot.quickReply;
  // Translating leads with no translation yet, or when the source moved on from a translation still as the machine wrote
  // it: an edited one must not be one click on the main button from being replaced. Where the run can go on from what is
  // there, that is the main action and translating everything again is not.
  const translatePrimary = !hasTargetContent;
  // Over 2,000 characters the whole-text check is disabled; the segment panel checks segment by segment.
  const kindLabel = quickResult?.kind
    ? ({ exact: m.translation.kindExact, fuzzy: m.translation.kindFuzzy, noop: m.translation.kindNoop, llm: m.translation.kindLlm })[quickResult.kind]
    : null;

  const highlightsReady = sourceHighlights !== null && targetHighlights !== null;
  const [legend, setLegend] = useState({ epoch: snapshot.resetSignal, visible: false });
  const showHighlightLegend = highlightsReady ? !!(sourceHighlights?.length || targetHighlights?.length || omittedHighlights)
    : legend.epoch === snapshot.resetSignal && legend.visible;
  if (highlightsReady && (legend.epoch !== snapshot.resetSignal || legend.visible !== showHighlightLegend)) {
    setLegend({ epoch: snapshot.resetSignal, visible: showHighlightLegend });
  }
  const lastSide = useRef<'source' | 'target'>('source');
  const promptRefsToggle = (
    <label className="inline-check prompt-refs-toggle">
      <input
        type="checkbox"
        data-testid="prompt-references-include-toggle"
        checked={snapshot.includePromptReferences}
        disabled={phase === 'loading' || translating || semanticRunActive}
        onChange={e => doc.setIncludePromptReferences(e.target.checked)}
      />
      {m.promptRefs.includeToggle}
    </label>
  );
  const busy = semanticRunActive || translating || snapshot.tmPreparing || phase === 'loading';
  // Switching layouts must not turn a gap in a manuscript into a request to replace both the gap and the work around it.
  const quickResume = quick && (canResumeRun || snapshot.quickResumeCandidate);
  const quickDone = quick && !translating && !!quickResult && !quickResume;
  const translationClosed = useWorkbenchSelector(
    doc,
    useCallback(() => doc.translationClosed(pool), [doc, pool]),
  );
  const resumeClosed = useWorkbenchSelector(
    doc,
    useCallback(() => (!quick || quickResume) && doc.translationClosed(pool, 'resume'), [doc, pool, quick, quickResume]),
  );
  const quickClosed = quickResume ? !canResumeRun && resumeClosed : translationClosed;
  const quickDisabled = !hasSourceContent || longSource || busy || quickClosed;
  const translationClosedNotice = (quick ? quickClosed && !quickDone : translationClosed && resumeClosed) && <p className="notice-state">{pool.kind === 'success' && !pool.data.translation_enabled ? m.tMsg.translation_disabled : m.tMsg.translation_pool_exhausted}</p>;
  const check = useMemo(() => {
    const hint = snapshot.deliveryCheck;
    if (!hint) return null;
    const liveDraft = doc.getSnapshot().draft;
    const at = offsets(liveDraft.target);
    return {
      draft: liveDraft,
      part: { index: hint.index, sourceSpan: spanAt(offsets(liveDraft.source), hint.source), targetSpan: spanAt(at, hint.target) },
      focus: hint.focus && spanAt(at, hint.focus),
      single: snapshot.deliveryCheckSingle,
    };
  }, [doc, snapshot.deliveryCheck, snapshot.deliveryCheckSingle]);
  const part = check?.part;
  const retryHere = !quick && part && !check?.single && part.sourceSpan.end - part.sourceSpan.start <= SEGMENT_LIMIT;
  const translateButton = !canResumeRun && (hasSourceContent || translating) && (translatePrimary || (!semanticRunActive && !translating && !snapshot.tmPreparing))
    && <button className={translatePrimary ? undefined : 'secondary-button'} type="button" disabled={!hasSourceContent || busy || translationClosed} onClick={onTranslate}>{translating || snapshot.tmPreparing ? m.review.translateLoading : hasTargetContent ? m.review.translateUpdate : semanticMsg(lang).translateLong}</button>;
  const sendingRun = useWorkbenchSelector(doc, selectSendingRun);
  const hasText = hasSourceContent || hasTargetContent;
  const bothTexts = hasSourceContent && hasTargetContent;
  // One way into the review at a time, under one name: texts that did not come from this page and have no result yet
  // get a submit button, which asks for one; otherwise a button that only opens and closes the panel.
  const checkSubmit = !quick && bothTexts && !hasLatestReport && !reviewOpen && reviewCount === 0 && validInput && !reviewsClosed && quickResult === undefined;
  // A translation on its way is not offered for checking yet; an open panel can still be closed.
  const reviewToggle = !quick && !checkSubmit && (reviewOpen || (!sendingRun && !translating && (reviewCount > 0 || bothTexts)))
    && <button type="button" className="secondary-button" data-testid="review-toggle" aria-expanded={reviewOpen} aria-controls="workspace-inspector" onClick={onToggleReview}>
      {reviewOpen ? w.reviewClose : w.reviewOpen}{reviewCount > 0 && ` · ${reviewCount}`}
    </button>;
  const showManualSplits = () => {
    onOpenPanel('review');
    requestAnimationFrame(() => {
      const banner = document.querySelector('.mismatch-banner');
      banner?.scrollIntoView({ block: 'nearest' });
      banner?.querySelector('button')?.focus({ preventScroll: true });
    });
  };
  const sm = semanticMsg(lang);
  const compare = check && part && !busy && <div className="long-translate" data-testid="delivery-check">
    <p role="status">{fill(check.focus ? sm.repeated : sm.unchanged, { n: part.index + 1 })}</p>
    <div className="actions">
      <button type="button" onClick={() => {
        if (doc.getSnapshot().draft !== check.draft) return;
        onJumpTo('source', part.sourceSpan);
        onJumpTo('target', check.focus ?? part.targetSpan);
      }}>{sm.compareUnchanged}</button>
      {retryHere && <button type="button" className="secondary-button" disabled={doc.translationClosed(pool, part)}
        onClick={() => { if (doc.getSnapshot().draft === check.draft) onTranslateSegment(part); }}>{sm.segRetranslate}</button>}
      <button type="button" className="text-button" onClick={() => doc.recordConfirmedTargetProtection({ reviewDraft: check.draft })}>{check.focus ? sm.keepRepeated : sm.keepUnchanged}</button>
    </div>
  </div>;
  const mismatchNotice = !reviewOpen && manualSplits > 0 && <p className="notice-state manual-split-notice" role="status">
    {manualDetail?.kind === 'order'
      ? fill(sm.mismatchOrderInEditor, { n: manualDetail.n })
      : manualDetail?.kind === 'counts'
        ? fill(sm.mismatchCountsInEditor, { sp: manualDetail.sp, tp: manualDetail.tp })
        : fill(sm.mismatchInEditor, { n: manualSplits })}{' '}
    <button type="button" className="text-button" onClick={showManualSplits}>{sm.mismatchOpen}</button>
  </p>;
  const pairing = (!quick || pairingOpen) && hasSourceContent && !markdownPreview && <Pairing
    key={snapshot.resetSignal} doc={doc} lang={lang}
    pairingOpen={pairingOpen} setPairing={setPairing} disabled={busy}
    sourceEditor={sourceEditor} targetEditor={targetEditor} onJumpTo={onJumpTo}
    onTranslateSegment={onTranslateSegment} pool={pool} />;
  const translateRun = !quick && <TranslateRun doc={doc} lang={lang} translationClosed={resumeClosed} copied={copied}
    onCopy={onCopyTranslation} translate={longSource && !retryHere && translateButton} mismatch={<>{compare}{mismatchNotice}</>}>{reviewToggle}</TranslateRun>;
  const viewTools = <>
    <button
      type="button"
      className="secondary-button toolbar-toggle"
      aria-pressed={syncScroll}
      data-sync-scroll={syncScroll ? 'on' : 'off'}
      onClick={onToggleSyncScroll}
    >
      {w.syncScroll}
    </button>
    <button
      type="button"
      className="secondary-button toolbar-toggle"
      aria-pressed={markdownPreview}
      data-markdown-preview={markdownPreview ? 'on' : 'off'}
      onClick={onToggleMarkdownPreview}
    >
      {w.markdownPreview}
    </button>
  </>;
  const selectionTools = <>
    <button
      type="button"
      className="secondary-button toolbar-toggle"
      onClick={onPromoteSelection}
    >
      {m.termbase.promoteSelection}
    </button>
    <button
      type="button"
      className="secondary-button toolbar-toggle"
      data-testid="toolbar-concordance-btn"
      title={m.concordance.toolbarTitle}
      onClick={onConcordanceSelection}
    >
      {m.concordance.toolbarButton}
    </button>
  </>;
  const hint = (
    <div className="field-hint">
      <span>{m.review.hintSafety}{reviewOpen && <span className="shortcut-hint"> · {w.shortcutBar}</span>}</span>
      <EditorCharCount doc={doc} lang={lang} quick={quick} />
    </div>
  );
  const handleSourceScroll = useCallback((ratio: number) => onEditorScroll('source', ratio), [onEditorScroll]);
  const handleTargetScroll = useCallback((ratio: number) => onEditorScroll('target', ratio), [onEditorScroll]);
  const handleSourceCursor = useCallback((offset: ScalarOffset) => onCursorChange('source', offset), [onCursorChange]);
  const handleTargetCursor = useCallback((offset: ScalarOffset) => onCursorChange('target', offset), [onCursorChange]);
  const handleSourceHighlightClick = useCallback((info: EditorHighlightClickInfo) => onHighlightClick('source', info), [onHighlightClick]);
  const handleTargetHighlightClick = useCallback((info: EditorHighlightClickInfo) => onHighlightClick('target', info), [onHighlightClick]);
  const handleSourceEdit = useMemo(() => onEditSide('source'), [onEditSide]);
  const handleTargetEdit = useMemo(() => onEditSide('target'), [onEditSide]);
  const handleUndo = useCallback(() => doc.undo(), [doc]);
  const handleRedo = useCallback(() => doc.redo(), [doc]);
  const inspect = hasText && (
    <button
      type="button"
      className="secondary-button toolbar-toggle"
      data-testid="inspect-selection"
      title={m.contextInspect.toolbarTitle}
      onClick={() => onInspectSelection(lastSide.current)}
    >
      {quick ? m.contextInspect.quickTermOpen : m.contextInspect.toolbarButton}
    </button>
  );
  const importSource = <button className="secondary-button" type="button" onClick={() => fileBox.current?.click()}>{m.translation.importFile}</button>;
  const tools = (
    <MoreActions label={w.toolsMore} testId="tools-menu">
      {quick && !translatePrimary && importSource}
      {(quickDone || quickResume || retryHere) && translateButton}
      {!quick && (
        <button
          type="button"
          className="secondary-button toolbar-toggle layout-toggle"
          aria-pressed={editorLayout === 'split'}
          data-editor-layout={editorLayout}
          onClick={onToggleEditorLayout}
        >
          {editorLayout === 'split' ? w.layoutSplit : w.layoutStacked}
        </button>
      )}
      {viewTools}
      {!quick && <button type="button" className="secondary-button toolbar-toggle" data-testid="lookup-selection"
        onClick={() => onLookupSelection(lastSide.current)}>{m.consistency.lookup}</button>}
      {selectionTools}
      {!quick && <>
        <button type="button" className="secondary-button toolbar-toggle" data-open-panel="terms" onClick={() => onOpenPanel('terms')}>{w.inspectorTerms}</button>
        <button type="button" className="secondary-button toolbar-toggle" data-open-panel="memory" onClick={() => onOpenPanel('memory')}>{w.inspectorMemory}</button>
        {(semanticOn || contextOn) && <label className="inline-check"><input type="checkbox" checked={snapshot.usePrecedents} onChange={e => doc.setUsePrecedents(e.target.checked)} />{semanticMsg(lang).precedents}</label>}
      </>}
      {userMemoryContextOn && (hasPersonalEntries || snapshot.sendUserMemoryReferences) && (
        <label className="inline-check prompt-refs-toggle">
          <input
            type="checkbox"
            checked={snapshot.sendUserMemoryReferences}
            onChange={e => doc.setSendUserMemoryReferences(e.target.checked)}
          />
          <span>{m.promptRefs.sendUserMemory} · {m.promptRefs.sendUserMemoryHint}</span>
        </label>
      )}
      {!quick && promptRefsOn && promptRefsToggle}
    </MoreActions>
  );
  return <div className="manuscript-editor-pane" onFocusCapture={event => {
    if (event.target.closest('#review-target, [data-editor-id="review-target"]')) lastSide.current = 'target';
    if (event.target.closest('#review-source, [data-editor-id="review-source"]')) lastSide.current = 'source';
  }}>
    <form onKeyDown={quick ? event => {
      if (event.defaultPrevented || event.key !== 'Enter' || !(event.metaKey || event.ctrlKey) || event.altKey || event.shiftKey
        || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229 || (event.target as HTMLElement).id !== 'review-source') return;
      event.preventDefault();
      if (!event.repeat) event.currentTarget.querySelector<HTMLButtonElement>('button[type="submit"]')?.click();
    } : undefined} onSubmit={quick ? event => {
      event.preventDefault();
      if (quickDisabled || quickDone) return;
      if (quickResume) {
        doc.continueTranslation();
        return;
      }
      // Make room for the answer on submit, while the reader is still here.
      // A later reply must never move them back to the translation.
      if (!hasTargetContent) event.currentTarget.querySelector('#review-target')?.scrollIntoView({ block: 'nearest' });
      onTranslate();
    } : onSubmit}>
      {!quick && <div className="editor-toolbar" role="group" aria-label={w.editorToolbarAria}>
        {inspect}{tools}
        {omittedHighlights > 0 && <span className="highlight-cap-notice" data-testid="highlight-cap-notice">
          {fill(w.highlightCapNotice, { cap: WORKSPACE_HIGHLIGHT_CAP, n: omittedHighlights })}
        </span>}
        {showHighlightLegend && <details key={snapshot.resetSignal} className="highlight-legend">
          <summary aria-label={w.highlightLegendAria} title={w.highlightLegendAria}>
            <span aria-hidden="true" className="legend-dot legend-term" />
            <span aria-hidden="true" className="legend-dot legend-conflict" />
            <span aria-hidden="true" className="legend-dot legend-structure" />
            <span aria-hidden="true" className="legend-dot legend-semantic" />
          </summary>
          <div role="note" aria-label={w.highlightLegendAria}>
            <span className="legend-dot legend-term">{w.highlightLegendTerm}</span>
            <span className="legend-dot legend-conflict">{w.highlightLegendConflict}</span>
            <span className="legend-dot legend-structure">{w.highlightLegendStructure}</span>
            <span className="legend-dot legend-semantic">{w.highlightLegendSemantic}</span>
          </div>
        </details>}
      </div>}
      {userMemoryContextOn && snapshot.sendUserMemoryReferences && (
        <p className="local-reference-notice" role="status">
          {lang === 'zh' ? '翻译时会将命中的个人参考发送给当前后端和模型。' : 'Translation will send matching personal references to the current backend and model.'}
        </p>
      )}
      <div className="editor-panes" data-layout={quick ? 'split' : editorLayout} data-long={!quick && longSource ? true : undefined}>
        <div className="editor-pane">
          <div className="label-row">
            <label id="review-source-label" htmlFor="review-source">{m.review.sourceLabel}</label>
            <select aria-label={quick ? m.translation.directionAria : m.review.directionAria} value={quick ? snapshot.draftDirection ?? 'auto' : snapshot.effectiveDirection} onChange={e => {
              const value = e.target.value as 'auto' | 'en' | 'zh';
              if (quick) doc.setQuickDirection(value);
              else if (value !== 'auto') doc.setDirection(value);
            }}>
              {quick && <option value="auto">{m.translation.directionAuto}</option>}
              <option value="en">{quick ? m.translation.directionToEn : m.review.directionEn}</option>
              <option value="zh">{quick ? m.translation.directionToZh : m.review.directionZh}</option>
            </select>
            {!quick && structuredPillText && <span className="toolbar-format-pill" data-testid="structured-format-pill">{structuredPillText}</span>}
          </div>
          <EditorSurfaceAdapter
            ref={sourceEditor}
            id="review-source"
            labelledBy="review-source-label"
            resetSignal={snapshot.resetSignal}
            doc={doc} side="source"
            rows={6}
            placeholder={quick ? m.translation.placeholder : hasTarget ? m.review.sourcePlaceholder : m.review.emptyGuide}
            enhanced={!quick}
            highlights={sourceHighlights}
            preview={markdownPreview}
            previewEmptyText={w.markdownPreviewEmpty}
            previewAriaLabel={w.markdownSourcePreviewAria}
            onScrollRatio={handleSourceScroll}
            onCursorChange={handleSourceCursor}
            onHighlightClick={handleSourceHighlightClick}
            onEdit={handleSourceEdit}
            onUndo={handleUndo}
            onRedo={handleRedo}
          />
          {quick && <>
            {hint}
            <div className="actions quick-run">
              {quickDone
                ? <div className="translation-result">{kindLabel && <span>{kindLabel}</span>}<span>{quickResult.direction === 'en' ? m.translation.directionEn : m.translation.directionZh}</span></div>
                : <button type="submit" aria-keyshortcuts="Control+Enter Meta+Enter" title={m.translation.submitShortcut}
                    disabled={quickDisabled}>{translating ? m.translation.submitLoading : quickResume ? sm.resumeTranslate : m.translation.submitIdle}</button>}
              {translating && <button className="secondary-button" type="button" onClick={() => doc.cancelWait()}>{m.translation.cancelWait}</button>}
              {inspect}
            </div>
          </>}
        </div>
        {!quick && longSource && <div className="long-run">
          {translationClosedNotice}
          {translateRun}
          {pairing}
        </div>}
        <div className="editor-pane">
          <div className="label-row">
            <label id="review-target-label" htmlFor="review-target">{quick ? w.targetLabel : m.review.targetLabel}</label>
            {quick && hasTarget && <button type="button" className="text-button" onClick={onCopyTranslation}>{copied === 'done' ? m.translation.copied : m.translation.copy}</button>}
          </div>
          <TargetEditor
            doc={doc}
            draftLabel={m.streaming.previewTag}
            ref={targetEditor}
            id="review-target"
            labelledBy="review-target-label"
            resetSignal={snapshot.resetSignal}
            side="target"
            rows={6}
            placeholder={quick ? m.translation.idlePlaceholder : m.review.targetPlaceholder}
            enhanced={!quick}
            highlights={targetHighlights}
            preview={markdownPreview}
            previewEmptyText={w.markdownPreviewEmpty}
            previewAriaLabel={w.markdownTargetPreviewAria}
            onScrollRatio={handleTargetScroll}
            onCursorChange={handleTargetCursor}
            onHighlightClick={handleTargetHighlightClick}
            onEdit={handleTargetEdit}
            onUndo={handleUndo}
            onRedo={handleRedo}
          />
        </div>
      </div>
      {!quick && hint}
      {quick && compare}
      {quick && translationClosedNotice}
      {reviewOpen && pool.kind !== 'off' && (usesSharedQuota() || reviewsClosed) && <div className="review-quota">
        {pool.kind === 'success' ? <>
          {usesSharedQuota() && <p>{fill(m.review.quotaSnapshot, { n: pool.data.reviews.remaining, limit: pool.data.reviews.limit })}</p>}
          {reviewsClosed && <p>{m.rMsg.reviews_pool_exhausted}</p>}
        </> : <p>{pool.kind === 'error' ? m.pool.unavailable : m.pool.loading}</p>}
      </div>}
      {!quick && !longSource && translateRun}
      <div className="actions">
        {quick ? <>
          {hasText && tools}
          {!translatePrimary
            ? <button className="secondary-button" type="button" disabled={busy} onClick={onClearDraft}>{m.translation.clearQuick}</button>
            : importSource}
        </> : <>
          {checkSubmit && <button type="submit" disabled={phase === 'loading' || translating}>{w.reviewOpen}</button>}
          {!longSource && !retryHere && translatePrimary && translateButton}
          {(phase === 'loading' || translating) && <button className="secondary-button" type="button" onClick={() => doc.cancelWait()}>{m.review.cancelWait}</button>}
        </>}
        {(holdsWork || canUndo || redoCount > 0) && <>
          <button className="secondary-button" type="button" onClick={handleUndo} disabled={!canUndo}>{m.review.undo}</button>
          {(!quick || redoCount > 0) && <button className="secondary-button" type="button" onClick={handleRedo} disabled={redoCount === 0}>{w.redo}</button>}
        </>}
        {!quick && !longSource && !retryHere && !translatePrimary && translateButton}
      </div>
      {(!longSource || quick) && pairing}
      {/* Keep the live region mounted. Errors and cancellations have their own alert and notice below. */}
      <span className="visually-hidden" role="status">
        {translating ? m.translation.loadingStatus
          : translationStream?.status === 'ready_unapplied' || (quickDone && !error && phase !== 'cancelled')
            ? m.streaming.readyTitle : ''}
      </span>
    </form>
    {quick && <LocalDraftBar lang={lang} quick localDraft={localDraft} />}
    {/* One hidden file input for both modes, opened by the visible import buttons and kept out of the tab order. */}
    <input ref={fileBox} className="visually-hidden" type="file" tabIndex={-1} accept=".json,.wuwaterm,.txt,.md,.srt,.csv,.tsv,application/json,text/plain,text/markdown,text/csv,text/tab-separated-values,application/x-subrip" aria-label={m.review.importFileAria} onChange={e => {
      const file = e.target.files?.[0];
      e.target.value = '';
      onImportFile(file);
    }} />
    {quick && translating && !translationStream && <p className="notice-state">{m.translation.loadingStatus}</p>}
    {quick && translating && <TranslationElapsed lang={lang} />}
    {translationStream?.status === 'streaming' && (
      <section className="streaming-preview-card" aria-label={m.streaming.previewAria} data-testid="streaming-preview-card">
        <div className="streaming-preview-head">
          <strong>
            {translationStream.stage === 'connecting'
              ? m.streaming.stageConnecting
              : translationStream.stage === 'starting'
                ? m.streaming.stageStarting
                : translationStream.stage === 'finalizing'
                  ? fill(m.streaming.stageFinalizing, { done: translationStream.completedSegments, total: translationStream.totalSegments })
                  : fill(m.streaming.stageTranslating, { done: translationStream.completedSegments, total: translationStream.totalSegments })}
          </strong>
        </div>
        <progress aria-label={m.streaming.progressAria} max={Math.max(1, translationStream.totalSegments)} value={Math.min(translationStream.completedSegments, translationStream.totalSegments)} />
        {translationStream.previewText ? (
          <div className="streaming-preview-body">
            <pre className="stream-preview-text" data-testid="streaming-preview-text">{translationStream.previewText}</pre>
            <div className="term-actions">
              <button
                type="button"
                className={`chip-button${streamCopyState === 'streaming' ? ' chip-copied' : ''}`}
                data-testid="streaming-copy-preview"
                onClick={() => void copyStreamPreview('streaming', translationStream.previewText)}
              >
                {streamCopyState === 'streaming' ? m.streaming.copied : m.streaming.copyPreview}
              </button>
            </div>
          </div>
        ) : null}
        {translationStream.totalSegments > translationStream.completedSegments && (
          <ul className="stream-skeleton-list" data-testid="streaming-skeleton-list">
            {Array.from({ length: Math.min(4, translationStream.totalSegments - translationStream.completedSegments) }, (_, idx) => (
              <li className="stream-skeleton-row" key={idx}>
                {fill(m.streaming.skeletonSegment, { n: translationStream.completedSegments + idx + 1 })}
              </li>
            ))}
          </ul>
        )}
      </section>
    )}
    {translationStream?.status === 'ready_unapplied' && (
      <section className="stream-ready-banner" data-testid="stream-ready-banner">
        <div className="stream-banner-head">
          <div>
            <strong>{m.streaming.readyTitle}</strong>
            <p className="stream-banner-hint">{m.streaming.readyHint}</p>
          </div>
          <div className="stream-banner-actions">
            <button
              type="button"
              className="secondary-button"
              data-testid="stream-ready-view"
              aria-expanded={streamReadyExpanded}
              onClick={() => setStreamReadyOpenKey(prev => (prev === streamReadyKey ? null : streamReadyKey))}
            >
              {streamReadyExpanded ? m.streaming.readyHide : m.streaming.readyView}
            </button>
            <button
              type="button"
              className="primary-button stream-adopt-btn"
              data-testid="stream-ready-adopt"
              onClick={() => { doc.adoptPendingStreamTranslation(); setStreamReadyOpenKey(null); }}
            >
              {m.streaming.readyAdopt}
            </button>
            <button
              type="button"
              className="text-button"
              data-testid="stream-ready-dismiss"
              onClick={() => { doc.dismissTranslationStream(); setStreamReadyOpenKey(null); }}
            >
              {m.streaming.readyIgnore}
            </button>
          </div>
        </div>
        {streamReadyExpanded && (
          <pre className="stream-preview-text" data-testid="stream-ready-preview">{translationStream.previewText}</pre>
        )}
      </section>
    )}
    {quick && quickResult?.dictionaryMiss && <p className="field-hint">{m.translation.dictionaryMiss}</p>}
    {quick && copied === 'failed' && <p role="status">{m.translation.copyFailed}</p>}
    {quick && quickResult?.requestId && <RequestId value={quickResult.requestId} />}
    {promptRefsOn && snapshot.hasDocumentPromptReference && (
      <DocumentPromptReferences doc={doc} enabled={promptRefsOn} />
    )}
    {!quick && <>
      <div className="actions draft-actions">
        <div className="draft-primary-actions">
          {holdsWork && <>
            <button type="button" className="secondary-button" onClick={onClearDraft}>{m.review.clearDraft}</button>
            <button type="button" className="secondary-button" onClick={() => onSave(false)}>{m.review.save}</button>
          </>}
          <button type="button" className="secondary-button" onClick={() => fileBox.current?.click()}>{m.review.import}</button>
          {documentCheckpoint && <button type="button" className="secondary-button" onClick={() => doc.restoreDocumentCheckpoint()}>{m.review.restoreCheckpoint}</button>}
        </div>
        {holdsWork && <MoreActions label={m.review.exportMenu} testId="export-menu">
          <button type="button" className="secondary-button" onClick={onExportTxt}>{m.review.exportTxt}</button>
          <button type="button" className="secondary-button" onClick={onExportResult}>{m.review.exportResult}</button>
          <button type="button" className="secondary-button" onClick={onExportMarkdown}>{m.review.exportMarkdown}</button>
          {structuredFormat?.kind === 'srt' && (
            <button type="button" className="secondary-button" onClick={() => onExportStructured(true)}>{m.structured.exportBilingualSrt}</button>
          )}
          {structuredFormat && <button type="button" className="secondary-button" data-testid="export-proofsheet-csv" onClick={() => onExportProofsheet(',')}>{m.structured.exportProofsheetCsv}</button>}
        </MoreActions>}
      </div>
      <LocalDraftBar lang={lang} localDraft={localDraft} saveStateText={saveStateText} />
      {structuredFormat && structuredPillText && structuredExportLabel && (
        <div className="structured-format-bar" role="region" aria-label={m.structured.barAria} data-testid="structured-format-bar">
          <div className="structured-format-meta">
            <span className="structured-format-badge">{structuredPillText}</span>
            <span className="structured-format-file">{structuredFormat.filename}</span>
          </div>
          {(structuredFormat.kind === 'csv' || structuredFormat.kind === 'tsv') && (
            <div className="structured-column-controls">
              <label className="structured-column-field">
                <span>{m.structured.sourceColumnLabel}</span>
                <select
                  aria-label={m.structured.sourceColumnLabel}
                  value={structuredFormat.sourceColIndex}
                  onChange={e => {
                    const nextSource = Number(e.target.value);
                    const nextTarget = structuredFormat.targetColIndex === nextSource ? -1 : structuredFormat.targetColIndex;
                    onChangeStructuredColumns(nextSource, nextTarget);
                  }}
                >
                  {structuredFormat.headers.map((header, idx) => (
                    <option key={idx} value={idx}>{header || fill(m.structured.columnUnnamed, { n: idx + 1 })}</option>
                  ))}
                </select>
              </label>
              <label className="structured-column-field">
                <span>{m.structured.targetColumnLabel}</span>
                <select
                  aria-label={m.structured.targetColumnLabel}
                  value={structuredFormat.targetColIndex}
                  onChange={e => onChangeStructuredColumns(structuredFormat.sourceColIndex, Number(e.target.value))}
                >
                  <option value={-1}>{fill(m.structured.targetColumnAutoAdd, { header: structuredFormat.appendedTargetHeader })}</option>
                  {structuredFormat.headers.map((header, idx) => (
                    idx === structuredFormat.sourceColIndex ? null : (
                      <option key={idx} value={idx}>{header || fill(m.structured.columnUnnamed, { n: idx + 1 })}</option>
                    )
                  ))}
                </select>
              </label>
            </div>
          )}
          <div className="structured-export-actions">
            <button type="button" className="secondary-button structured-export-primary" onClick={() => onExportStructured(false)}>{structuredExportLabel}</button>
          </div>
        </div>
      )}
    </>}
    {termbaseFeedback && <p className={termbaseFeedback.kind === 'error' ? 'termbase-promote-status termbase-promote-error' : 'termbase-promote-status'} role={termbaseFeedback.kind === 'error' ? 'alert' : 'status'}>{termbaseFeedback.text}</p>}
    {lastAutoPropagate && (
      <div
        className="auto-propagate-banner"
        role="status"
        aria-live="polite"
        data-testid="auto-propagate-banner"
        data-applied={lastAutoPropagate.applied}
        data-skipped-different-context={autoPropagateDiffContext}
      >
        <span className="auto-propagate-text">{autoPropagateText}</span>
        <div className="auto-propagate-actions">
          {canUndoAutoPropagate && (
            <button
              type="button"
              className="secondary-button auto-propagate-undo-btn"
              data-testid="auto-propagate-undo-btn"
              onClick={() => doc.undo()}
            >
              {m.segmentFilter.propagatedUndo}
            </button>
          )}
          <button
            type="button"
            className="text-button auto-propagate-dismiss-btn"
            aria-label={m.segmentFilter.propagatedDismiss}
            onClick={() => doc.dismissAutoPropagateFeedback()}
          >
            {m.segmentFilter.propagatedDismiss}
          </button>
        </div>
      </div>
    )}
    {noticeText && <p className="notice-state" role="status">{noticeText}</p>}
    {error && <div className="error-panel" role="alert"><p>{errorTextValue}</p>{errorDetails.map(line => <p key={line} className="error-detail">{line}</p>)}{error.saveConflict && <div className="actions save-conflict-actions"><button type="button" className="secondary-button" onClick={() => onSave(true)}>{m.review.resolveConflictsAndSave}</button><button type="button" className="secondary-button" onClick={onExportProseTxt}>{m.review.exportProseTxt}</button></div>}</div>}
    {!quick && phase === 'loading' && <p role="status">{m.review.loadingStatus}</p>}
    {!quick && basisChanged && <p className="review-stale">{m.review.staleBasis}</p>}
  </div>;
});
