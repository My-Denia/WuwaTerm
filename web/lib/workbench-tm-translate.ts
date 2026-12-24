// Segmented translation runs, incremental TM auto-reuse (ADR 0023) and per-pair translation for WorkbenchController.
// Core cuts the units and derives their context (ADR 0030); this module says which ranges to translate and writes what
// comes back where it belongs. Zero React imports.
import {
  addUnit,
  documentRequest,
  hasHadReceipts,
  ledgerOf,
  pairHistory,
  paragraphHistory,
  readGaps,
  runHistory,
  seedLedger,
  setLedger,
  receiptParts,
  unitEntry,
  type Choice,
  type Range,
  type Translated,
} from './document-plan.ts';
import { draftSlot, translateUnit, type DocumentSegment, type DocumentUnit } from './document-stream.ts';
import { CAPABILITY_DOCUMENT_TRANSLATION } from './document-wire.js';
import { CAPABILITY_PROMPT_REFERENCES } from './knowledge-query.js';
import { contentHash, isLong, sameAlignments, segmentInputs } from './long-review.ts';
import { remapForSplice, remapForTargetFill, validAlignments, type AlignmentRemap } from './manuscript.js';
import { SEGMENT_LIMIT, alignmentsLeaveGaps, core, paragraphRanges, segmentText } from './segmentation.ts';
import { initialRun } from './semantic-run.js';
import { semanticSegmentViews } from './semantic-state.js';
import { CAPABILITY_STRUCTURE_CHECK, STRUCTURE_LIMITS, structureCheckBatches } from './structure-check.js';
import { runStructureChecksLocalFirst } from './structure-check-runner.ts';
import type { StructureState } from './structure-layer.ts';
import type { TmServiceBasis } from './tm-live-provenance.ts';
import { applySegmentSuggestionResult, segmentParagraphs } from './tm-segment.ts';
import {
  TM_FRESHNESS_STALE,
  TM_FRESHNESS_UNKNOWN,
  TM_FRESHNESS_VERIFIED,
  TM_MATCH_CONTEXT_EXACT,
  buildTmLookupIndex,
  buildTmSimilarIndex,
  matchTmLookupIndex,
  type TmEntry,
  type TmSimilarIndex,
} from './translation-memory.ts';
import { scalarOffset } from './workbench-model.ts';
import type {
  Draft, DraftEditSplices, PairView, PromptReferenceRecord, RunItem, RunState, SemanticState, SessionBasis, Span, Splice,
  TmRunReceipt,
} from './workbench-model.ts';
import { remapUntouchedMachineTargetParagraphs } from './workbench-segment-filter.ts';
import { remapParagraphProtection } from './workbench-protection.ts';
import {
  alignmentNotice,
  chars,
  emptyPromptReferencesData,
  isRunActive,
  nextDraftRevisions,
  promptReferencesOn,
  resolvePromptReferences,
  slice,
  type TranslateRunPlan,
  type WorkbenchHost,
  type WorkbenchSnapshot,
} from './workbench-store.ts';
import { NetworkError, runFailure, thrownCode } from './workbench-transport.ts';
import { directionOf } from './direction.js';

/**
 * What a new run over the translation in the box would do: the source ranges still to translate and how many units that
 * makes. With receipts that is what their gaps hold, and 'blocked' when it cannot be placed. A manuscript that never had
 * one is read by its paragraphs: the box holds the first ones of a long source.
 */
function resumableRanges(d: Draft) {
  if (d.alignments !== null || !d.source.trim() || !d.target.trim()) return null;
  const sc = chars(d.source);
  if (hasHadReceipts(d)) {
    const { pending, blocked } = readGaps(d);
    if (blocked) return 'blocked';
    if (!pending.length) return null;
    return { scope: pending, count: pending.reduce((sum, range) => sum + segmentText(slice(sc, range.start, range.end)).length, 0) };
  }
  if (!isLong(d) || segmentText(d.source).length < 2) return null;
  const sParas = paragraphRanges(sc);
  const tParas = paragraphRanges(chars(d.target));
  if (!(1 <= tParas.length && tParas.length < sParas.length)) return null;
  const tailStart = sParas[tParas.length][0];
  const count = segmentText(slice(sc, tailStart, sc.length)).length;
  return count ? { scope: [{ start: tailStart, end: sc.length }], count } : null;
}

const runItems = (count: number) => Array.from({ length: count }, (_, index) => ({ key: `tr#${index}`, index }));

/** What a new run would translate, and how many units the editor's segments lead it to expect. Core's `start` corrects that. */
export function buildTranslatePlan(
  host: WorkbenchHost,
  d: Draft,
  semanticState: SemanticState = host.getState().semantic,
  basis: SessionBasis = host.getState().basis,
): { plan: TranslateRunPlan; items: { key: string; index: number }[] } | null {
  if (!d.source.trim()) return null;
  const run = { source: d.source, direction: directionOf(d), received: [], expectedTarget: d.target };
  if (!d.target.trim()) {
    const count = segmentText(d.source).length;
    return count ? { plan: { ...run, kind: 'blank', scope: null, expectedTarget: '' }, items: runItems(count) } : null;
  }
  if (d.alignments !== null && d.alignments.length > 0) {
    const views = semanticSegmentViews(d, semanticState, basis, host.reviewFeatures()) as { items: PairView[] };
    const scope = views.items
      .filter(v => v.pair.status === 'untranslated' && !!v.sCore.trim() && chars(v.sCore).length <= SEGMENT_LIMIT)
      .map(v => ({ start: v.pair.source.core_start, end: v.pair.source.core_end }));
    if (scope.length > 0) return { plan: { ...run, kind: 'untranslated_pairs', scope }, items: runItems(scope.length) };
  }
  const rest = resumableRanges(d);
  if (!rest || rest === 'blocked') return null;
  return { plan: { ...run, kind: 'partial_prefix', scope: rest.scope }, items: runItems(rest.count) };
}

const paragraphCount = (text: string) => paragraphRanges(chars(text)).length;

/**
 * Whether the run can still write where it means to. The translation may have been edited since the last unit; the source and
 * direction may not, the units already written must still be there, and no new paragraph may stand where the next one goes.
 */
function runCanWrite(host: WorkbenchHost, plan: TranslateRunPlan, draft: Draft): boolean {
  if (draft.source !== plan.source || directionOf(draft) !== plan.direction) return false;
  if (plan.staged) return draft.target === plan.expectedTarget && sameAlignments(draft.alignments, plan.staged.baseAlignments);
  const ledger = ledgerOf(draft);
  if (plan.received.some(unit => !ledger.some(entry => entry.units.includes(`${unit.start}:${unit.end}`)))) return false;
  if (plan.kind === 'untranslated_pairs') return true;
  if (hasHadReceipts(draft)) {
    // Something in the run's scope still has a place for it.
    return readGaps(draft).pending.some(left => !plan.scope || plan.scope.some(range => range.start < left.end && left.start < range.end));
  }
  return plan.kind === 'blank' ? !draft.target.trim() : paragraphCount(draft.target) === paragraphCount(plan.expectedTarget);
}

/** Whether the run in memory can go on where it paused or stopped. The same test `sendTranslate` makes before each unit. */
export function canResumeTranslateRun(host: WorkbenchHost): boolean {
  const { run, draft } = host.getState();
  const plan = host.rt.translateRun;
  return run.kind === 'translate' && (run.phase === 'paused' || run.phase === 'stopped')
    && run.items.some(item => item.status === 'queued' || item.status === 'sending')
    && !!plan && runCanWrite(host, plan, draft);
}

/** Whether the run's progress still counts what is in the translation box: merged or added paragraphs outdate it. */
export function translateRunMatches(host: WorkbenchHost, d: Draft = host.getState().draft): boolean {
  const plan = host.rt.translateRun;
  return !!plan && paragraphCount(d.target) === paragraphCount(plan.expectedTarget);
}

function runPlanFor(host: WorkbenchHost, d: Draft): TranslateRunPlan | null {
  const plan = host.rt.translateRun;
  return host.getState().run.kind === 'translate' && plan && d.source === plan.source && directionOf(d) === plan.direction ? plan : null;
}

/**
 * Whether the boxes hold exactly what a translation finished writing: one whole-text reply, or a run with every segment
 * done. Not while a run is unfinished, and not once either box has been edited.
 */
export function holdsFinishedTranslation(host: WorkbenchHost, d: Draft = host.getState().draft): boolean {
  const { run, lastTranslation } = host.getState();
  if (lastTranslation?.source === d.source && lastTranslation.text === d.target) return true;
  const plan = runPlanFor(host, d);
  return !!plan && !plan.edited && plan.expectedTarget === d.target && run.items.every(item => item.status === 'done');
}

/**
 * How a new run could go on from the boxes, if at all. 'known' when something says which part is missing: the manuscript
 * marks it untranslated, or this session's run stopped short of it - and still has as many translated paragraphs as the
 * run wrote, whatever words were touched up since. 'guess' when only the paragraph counts say so, which a finished
 * translation that lost its blank lines matches just as well.
 */
export function resumableTranslate(
  host: WorkbenchHost,
  d: Draft = host.getState().draft,
  semanticState: SemanticState = host.getState().semantic,
  basis: SessionBasis = host.getState().basis,
  last: WorkbenchSnapshot['lastTranslation'] = host.getState().lastTranslation,
): 'known' | 'guess' | 'blocked' | null {
  if (!d.source.trim() || !d.target.trim()) return null;
  // A quick result left over from another source is not the start of this one.
  if (last && last.text === d.target && last.source !== d.source) return null;
  if (holdsFinishedTranslation(host, d)) return null;
  if (!buildTranslatePlan(host, d, semanticState, basis)) return resumableRanges(d) === 'blocked' ? 'blocked' : null;
  if (d.alignments !== null) return 'known';
  // Receipts say which part is missing.
  if (hasHadReceipts(d)) return 'known';
  const plan = runPlanFor(host, d);
  // A run that has written nothing says nothing about which part of the text in the box is missing.
  return plan && !plan.staged && host.getState().run.items.some(item => item.status !== 'done')
    && translateRunMatches(host, d) ? 'known' : 'guess';
}

/**
 * The source ranges the run in memory has not translated yet, while it is sending or can still be continued. Until it
 * finishes the translation has fewer paragraphs than the source, so the texts alone cannot say which are still to come.
 */
export function pendingTranslateSources(host: WorkbenchHost, run: RunState): { start: number; end: number }[] {
  const plan = host.rt.translateRun;
  // A staged run has written nothing yet: the boxes still hold the previous translation.
  if (run.kind !== 'translate' || !plan || plan.staged) return [];
  if (!isRunActive(run) && !canResumeTranslateRun(host)) return [];
  return (plan.scope ?? [{ start: 0, end: chars(plan.source).length }]).flatMap(range => {
    const from = plan.received.reduce((at, unit) => (unit.start >= range.start && unit.end <= range.end ? Math.max(at, unit.end) : at), range.start);
    return from < range.end ? [{ start: from, end: range.end }] : [];
  });
}

function cachedTmSimilarIndex(host: WorkbenchHost, entries: readonly TmEntry[]): TmSimilarIndex {
  const cached = host.rt.tmSimilarIndex;
  if (cached && cached.entries === entries) return cached.index;
  const index = buildTmSimilarIndex(entries);
  host.rt.tmSimilarIndex = { entries, index };
  return index;
}

function resolveFewShotTmBasis(host: WorkbenchHost, planBasis?: TmServiceBasis | null): TmServiceBasis {
  const fromOpt = host.currentTmServiceBasis();
  const state = host.getState();
  const fromReceipt = state.tmReceipt;
  const fromSession = state.basis && typeof state.basis === 'object' ? state.basis.dictionary.revision : null;
  const fromReport = state.reports.at(-1)?.trusted ? state.reports.at(-1)!.report.dictionary.revision : null;
  return {
    currentTermsDbRevision: planBasis?.currentTermsDbRevision
      ?? fromOpt.currentTermsDbRevision
      ?? fromReceipt?.termsDbRevision
      ?? fromSession
      ?? fromReport
      ?? null,
    currentGameVersion: planBasis?.currentGameVersion
      ?? fromOpt.currentGameVersion
      ?? fromReceipt?.gameVersion
      ?? null,
  };
}

const tmPairKey = (direction: 'en' | 'zh', source: string, target: string) => `${direction}\u0000${source.trim()}\u0000${target.trim()}`;

/** A translation a person stands behind: saved to the memory as it is, or in a segment whose review was finished. */
function confirmedBy(host: WorkbenchHost, draft: Draft, semantic: SemanticState) {
  const saved = new Set(host.currentTmEntries().map(e => tmPairKey(e.direction, e.source_text, e.target_text)));
  const finished = new Set<number>(semantic.long.progress.completed);
  const segments = finished.size ? segmentInputs(draft).items.filter(item => finished.has(item.pair.index)) : [];
  return (part: Translated, source: string, target: string) => saved.has(tmPairKey(directionOf(draft), source, target))
    || segments.some(item => item.pair.source.core_start < part.end && part.start < item.pair.source.core_end);
}

/** The user's choices in source offsets: from lookups and reviews of the whole manuscript, and from the segment term checks. */
function documentChoices(host: WorkbenchHost, draft: Draft, semantic: SemanticState): Choice[] {
  const byRange = new Map<string, Choice>();
  const add = (start: number, end: number, choice: string, rendering: string | null) => {
    if (!byRange.has(`${start}:${end}`)) byRange.set(`${start}:${end}`, { start, end, choice: choice as Choice['choice'], rendering });
  };
  for (const item of host.precedentItems(draft, semantic)) {
    add(item.span.start, item.span.end, item.choice, item.choice === 'not_a_term' ? null : item.rendering);
  }
  if (semantic.long.records.some(record => record?.choices.length)) {
    const source = chars(draft.source);
    const segments = segmentInputs(draft).items;
    semantic.long.records.forEach((record, index) => {
      const offset = segments[index]?.pair.source.core_start;
      if (offset === undefined) return;
      for (const choice of record?.choices ?? []) {
        const start = offset + choice.source_span.start;
        const end = offset + choice.source_span.end;
        if (slice(source, start, end) !== choice.source_span.text) continue;
        const rendering = directionOf(draft) === 'en' ? choice.candidate?.en : choice.candidate?.zh;
        add(start, end, choice.choice, choice.choice === 'not_a_term' ? null : rendering ?? null);
      }
    });
  }
  return [...byRange.values()];
}

/** The request for the next unit of `draft`, with the preferences and sharing consent as they are now. */
export function documentBody(host: WorkbenchHost, input: {
  draft: Draft;
  to?: 'en' | 'zh';
  scope: readonly Range[] | null;
  history: readonly Translated[];
  drafts: boolean;
  tmBasis?: TmServiceBasis | null;
}) {
  const state = host.getState();
  const { draft } = input;
  const entries = host.currentTmEntries();
  return documentRequest({
    draft,
    ...(input.to ? { to: input.to } : {}),
    direction: directionOf(draft),
    scope: input.scope,
    history: input.history,
    drafts: input.drafts,
    confirmed: confirmedBy(host, draft, state.semantic),
    baselineOf: source => host.getTranslationBaseline(directionOf(draft), source),
    documentMemory: state.usePrecedents,
    promptReferences: promptReferencesOn(state),
    choices: documentChoices(host, draft, state.semantic),
    profiles: state.entityProfiles,
    references: state.sendUserMemoryReferences ? {
      termbase: host.currentTermbaseEntries(),
      memory: entries.length ? cachedTmSimilarIndex(host, entries) : null,
      basis: entries.length ? resolveFewShotTmBasis(host, input.tmBasis) : null,
    } : null,
  });
}

/** The longest source Core takes in one request (`document-translation-v1`); every request carries the whole source. */
const DOCUMENT_SOURCE_LIMIT = 200_000;

/**
 * Why nothing of `source` can be translated, if so, before anything is sent. Unknown capabilities send the request: the
 * proxy then answers with the reason.
 */
export async function documentBlocker(host: WorkbenchHost, source: string): Promise<'document_too_long' | 'document_translation_unavailable' | null> {
  if (source.length > DOCUMENT_SOURCE_LIMIT && chars(source).length > DOCUMENT_SOURCE_LIMIT) return 'document_too_long';
  const known = host.getState().capabilities ?? await host.rt.capabilitiesPromise?.catch(() => null) ?? null;
  // An empty list is a failed capability read, not an old Core: the request goes out and the proxy asks Core itself.
  return !known?.length || known.includes(CAPABILITY_DOCUMENT_TRANSLATION) ? null : 'document_translation_unavailable';
}

const translationKind = (kind: string) => (kind === 'noop' || kind === 'exact' || kind === 'fuzzy' || kind === 'llm' ? kind : null);

/**
 * The translation with a unit put where its source stands: behind the part before it and in front of the part after it,
 * separated as the source separates them.
 */
function insertedTarget(plan: TranslateRunPlan, draft: Draft, source: string[], segment: DocumentSegment) {
  const parts = hasHadReceipts(draft)
    ? [...receiptParts(draft), ...readGaps(draft).pairs]
    : plan.kind === 'partial_prefix' ? paragraphHistory(draft, segment.core_start) : [];
  const target = chars(draft.target);
  const before = parts.filter(part => part.end <= segment.core_start).sort((a, b) => a.at.end - b.at.end).at(-1);
  const after = parts.filter(part => part.start >= segment.core_end).sort((a, b) => a.at.start - b.at.start)[0];
  const head = before ? slice(target, 0, before.at.end) : '';
  const lead = before
    ? /\s*$/u.exec(slice(source, core(source, before.start, before.end)[1], segment.core_start))![0]
    : slice(source, segment.start, segment.core_start);
  const trail = after
    ? /^\s*/u.exec(slice(source, segment.core_end, core(source, after.start, after.end)[0]))![0]
    : slice(source, segment.core_end, segment.end);
  const from = chars(head).length;
  const to = after ? after.at.start : target.length;
  const inserted = chars(lead + segment.text + trail);
  // Only what differs is replaced: whitespace already standing at either end stays, so the paragraphs beside it are untouched.
  const old = target.slice(from, to);
  const same = (a: string | undefined, b: string | undefined) => a !== undefined && a === b && !a.trim();
  let kept = 0;
  while (kept < chars(lead).length && same(old[kept], inserted[kept])) kept += 1;
  let tail = 0;
  while (tail < Math.min(chars(trail).length, old.length - kept) && same(old[old.length - 1 - tail], inserted[inserted.length - 1 - tail])) tail += 1;
  const start = from + chars(lead).length;
  return {
    target: head + inserted.join('') + slice(target, to, target.length),
    splice: {
      start: scalarOffset(from + kept),
      oldEnd: scalarOffset(to - tail),
      newEnd: scalarOffset(from + inserted.length - tail),
    },
    at: { start, end: start + chars(segment.text).length },
  };
}

export async function sendTranslate(host: WorkbenchHost, item: RunItem, signal: AbortSignal, generation: number, epoch: number): Promise<void> {
  const live = () => !host.rt.disposed && host.rt.runGeneration === generation && host.rt.documentEpoch === epoch && !signal.aborted;
  const inOrder = (failure: ReturnType<typeof runFailure>) => (
    ['wait', 'pause_quota'].includes((failure.classification as { action: string }).action)
      ? failure
      : { ...failure, classification: { action: 'stop' } }
  );
  const fail = (code: string) => host.failRun({ type: 'failed', key: item.key, code, classification: { action: 'stop' }, now: host.clock.now() });
  const targetChanged = () => {
    fail('translateTargetChanged');
    host.commit({ semantic: x => x, notice: 'sem:translateTargetChanged', remember: false });
  };
  const plan = host.rt.translateRun;
  if (!plan || !runCanWrite(host, plan, host.getState().draft)) {
    targetChanged();
    return;
  }
  const blocked = await documentBlocker(host, plan.source);
  if (blocked) {
    if (live()) fail(blocked);
    return;
  }
  if (!live()) return;
  const sentDraft = plan.staged ? plan.staged.draft : host.getState().draft;
  const body = documentBody(host, {
    draft: sentDraft,
    to: plan.direction,
    scope: plan.scope,
    history: runHistory(sentDraft, ledgerOf(sentDraft), plan.scope, plan.received),
    drafts: true,
    tmBasis: plan.tmBasis,
  });
  let liveDraft: ReturnType<typeof draftSlot> | null = null;
  /** The pair of the review view that a unit fills, in a run over the gaps of an aligned manuscript. */
  const gapView = (draft: Draft, unit: DocumentUnit) => {
    const { semantic, basis } = host.getState();
    const views = plan.staged || draft !== host.getState().draft
      ? (semanticSegmentViews(draft, { results: semantic.results, long: semantic.long }, basis, host.reviewFeatures()) as { items: PairView[] }).items
      : host.viewsFor().items;
    return views.find(v => v.pair.status === 'untranslated'
      && v.pair.source.core_start === unit.core_start && v.pair.source.core_end === unit.core_end);
  };
  try {
    const result = await translateUnit(host.streamPost, body, signal, {
      start: event => { if (live()) host.dispatchRun({ type: 'size', total: plan.received.length + event.remaining }); },
      unit: unit => {
        if (!live()) return;
        // A staged run still has the previous translation on screen. When all of it is being replaced, the draft of the first
        // unit goes above it; with reused segments not yet written, the draft's offset is not on screen, so none shows.
        if (plan.staged?.draft.target) return;
        const at = plan.staged ? 0 : plan.kind === 'untranslated_pairs'
          ? gapView(host.getState().draft, unit)?.pair.target.end
          : chars(host.getState().draft.target).length;
        if (at !== undefined) liveDraft = draftSlot(host, at);
      },
      draft: text => { if (live()) liveDraft?.write(text); },
    });
    if (!live()) return;
    host.onPoolRefresh();
    if (!result.ok) {
      host.failRun({ type: 'failed', key: item.key, ...inOrder(runFailure(result.response, result.body)), now: host.clock.now() });
      return;
    }
    const { segment } = result;
    if (!segment) {
      host.dispatchRun({ type: 'size', total: plan.received.length });
      host.dispatchRun({ type: 'done', key: item.key });
      return;
    }
    // An input method composing in a box would write its own text over the unit: wait until it has finished.
    while (host.rt.composition && live()) await new Promise<void>(resolve => { host.clock.setTimeout(() => resolve(), 100); });
    if (!live()) return;
    const curState = host.getState();
    const latest = curState.draft;
    // The unit still has to be untranslated where it goes: the user may have written it while it was on the way.
    const taken = () => !plan.staged && plan.kind !== 'untranslated_pairs' && hasHadReceipts(latest)
      && !readGaps(latest).pending.some(range => range.start <= segment.core_start && segment.core_end <= range.end);
    if (host.rt.translateRun !== plan || !runCanWrite(host, plan, latest) || taken()) {
      targetChanged();
      return;
    }
    const staged = plan.staged;
    const workingDraft = staged ? staged.draft : latest;
    const source = chars(plan.source);
    const sourceCore = slice(source, segment.core_start, segment.core_end);
    let nextTarget: string;
    let nextAlignments: Draft['alignments'] = workingDraft.alignments === null ? null : [];
    let fillRemap: AlignmentRemap | null = null;
    let splices: DraftEditSplices | undefined;
    let machineSplice: Splice;
    let at: Range;
    let segmentIndex = item.index;
    if (plan.kind === 'untranslated_pairs') {
      const view = gapView(workingDraft, segment);
      if (!view) {
        targetChanged();
        return;
      }
      segmentIndex = view.pair.index;
      const tc = chars(workingDraft.target);
      const region = view.pair.target;
      const head = slice(tc, 0, region.start);
      const ws = slice(tc, region.start, region.end);
      const tail = slice(tc, region.end, tc.length);
      const lead = head && !/\n[ \t\r]*\n[ \t\r]*$/u.test(head + ws) ? '\n\n' : '';
      const trail = tail && !/^[ \t\r]*\n[ \t\r]*\n/u.test(tail) ? '\n\n' : '';
      nextTarget = head + ws + lead + segment.text + trail + tail;
      const insertAt = chars(head + ws).length;
      const coreStart = insertAt + chars(lead).length;
      const coreEnd = coreStart + chars(segment.text).length;
      const delta = chars(lead + segment.text + trail).length;
      fillRemap = remapForTargetFill(
        workingDraft.alignments, workingDraft.source, nextTarget, view.pair.source.start, view.pair.source.end,
        insertAt, coreStart, coreEnd, delta,
      );
      nextAlignments = fillRemap.alignments;
      machineSplice = { start: scalarOffset(insertAt), oldEnd: scalarOffset(insertAt), newEnd: scalarOffset(insertAt + delta) };
      if (!staged) splices = { target: machineSplice };
      at = { start: coreStart, end: coreEnd };
    } else {
      const inserted = insertedTarget(plan, workingDraft, source, segment);
      nextTarget = inserted.target;
      at = inserted.at;
      machineSplice = inserted.splice;
      if (plan.kind === 'partial_prefix') {
        nextAlignments = null;
        if (!staged) splices = { target: machineSplice };
      }
    }
    const nextDraft: Draft = { ...workingDraft, target: nextTarget, alignments: nextAlignments };
    if (plan.kind !== 'untranslated_pairs') {
      segmentIndex = segmentInputs(nextDraft).items.find(entry => entry.pair.source.core_start === segment.core_start)?.pair.index ?? item.index;
    }
    const kind = translationKind(segment.kind);
    const references = promptReferencesOn(curState) ? resolvePromptReferences(segment.prompt_references, kind) : null;
    setLedger(nextDraft, addUnit(seedLedger(workingDraft), machineSplice, unitEntry(source, segment, at, segment.text)));
    host.recordTranslationBaseline(plan.direction, sourceCore, {
      targetText: segment.text,
      promptReferences: references?.items ?? null,
      origin: 'machine',
    });
    for (const rec of Object.values(staged?.segmentPromptReferences ?? {})) {
      if (rec.entryKind === 'tm_reuse' && rec.sourceText && rec.targetText) {
        host.recordTranslationBaseline(plan.direction, rec.sourceText, { targetText: rec.targetText, promptReferences: null, origin: 'human' });
      }
    }
    // A machine write never creates protection, but existing entries must follow the paragraphs it shifts.
    const nextProtection = remapParagraphProtection(workingDraft.target, nextTarget, curState.paragraphProtection,
      { splice: machineSplice, protectTouched: false });
    const nextUntouchedMachine = remapUntouchedMachineTargetParagraphs(
      workingDraft.target,
      nextTarget,
      staged ? [] : curState.untouchedMachineTargetSegments,
      { splice: machineSplice, markTouchedAsMachine: true },
    );
    // What the user changed since the last write gets its own undo step, so undoing that edit keeps the later units.
    const editedSince = !staged && latest.target !== plan.expectedTarget;
    const countModelCall = plan.trackTmModelCalls && segment.kind === 'llm';
    if (staged) plan.staged = undefined;
    if (editedSince) plan.edited = true;
    plan.expectedTarget = nextTarget;
    plan.received.push({ start: segment.start, end: segment.end, core_start: segment.core_start, core_end: segment.core_end });
    const done = result.start.remaining <= 1;
    const lostAlignments = fillRemap ? alignmentNotice(workingDraft.alignments, fillRemap) : null;
    const activeReceipt = staged ? staged.tmReceipt : curState.tmReceipt;
    const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = nextDraftRevisions(curState, nextDraft);
    const segmentRecord: PromptReferenceRecord | null = references ? {
      scope: 'segment',
      segmentIndex,
      entryKind: 'batch_segment',
      translationKind: kind,
      sourceText: sourceCore,
      targetText: segment.text,
      sourceRevision: nextSourceRevision,
      targetRevision: nextTargetRevision,
      references,
      requestId: result.start.request_id || null,
    } : null;
    const undoSerial = host.commit({
      draft: nextDraft,
      ...(splices ? { splices } : {}),
      ...(fillRemap ? { invalidated: fillRemap.invalidated } : {}),
      remember: Boolean(staged) || editedSince,
      notice: lostAlignments ?? (done ? 'sem:translateRunDone' : null),
      contextTrimmed: host.getState().contextTrimmed,
      extraPatch: () => {
        const liveState = host.getState();
        const stagedRefs = staged?.segmentPromptReferences
          ? Object.fromEntries(
              Object.entries(staged.segmentPromptReferences).map(([k, rec]) => [
                k,
                { ...rec, sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision },
              ]),
            )
          : undefined;
        const segmentRefsPatch = (stagedRefs || segmentRecord)
          ? {
              segmentPromptReferences: {
                ...liveState.segmentPromptReferences,
                ...(stagedRefs ?? {}),
                ...(segmentRecord ? { [segmentIndex]: segmentRecord } : {}),
              },
            }
          : {};
        if ((plan.trackTmModelCalls && activeReceipt) || staged) {
          const baseReceipt = staged ? staged.tmReceipt : liveState.tmReceipt;
          const nextReceipt = plan.trackTmModelCalls && baseReceipt ? {
            ...baseReceipt,
            modelCalls: baseReceipt.modelCalls + (countModelCall ? 1 : 0),
            retranslated: done
              ? Math.max(0, baseReceipt.baselineRequests - baseReceipt.reused)
              : baseReceipt.retranslated + 1,
            pendingRetranslate: done
              ? 0
              : Math.max(0, baseReceipt.pendingRetranslate - 1),
          } : liveState.tmReceipt;
          return {
            ...(staged?.structure ? { structure: staged.structure } : {}),
            tmReceipt: nextReceipt,
            untouchedMachineTargetSegments: nextUntouchedMachine,
            paragraphProtection: nextProtection,
            ...segmentRefsPatch,
          };
        }
        return {
          untouchedMachineTargetSegments: nextUntouchedMachine,
          paragraphProtection: nextProtection,
          ...segmentRefsPatch,
        };
      },
    });
    if (staged && latest.target.trim() && undoSerial !== null) plan.replacedSerial = undoSerial;
    host.dispatchRun({ type: 'done', key: item.key });
  } catch (cause) {
    if (live()) fail(thrownCode(cause));
  } finally {
    (liveDraft as ReturnType<typeof draftSlot> | null)?.clear();
  }
}

/**
 * Translates the whole source segment by segment, replacing the current translation as one undo step. That translation
 * stays in the box until the first new text is written, so a run interrupted before then leaves it as it was.
 */
export async function replaceTranslationByRun(host: WorkbenchHost): Promise<void> {
  const state = host.getState();
  const { draft } = state;
  if (state.tmPreparing || isRunActive(state.run, state.pairTranslating) || !draft.source.trim()) return;
  const tmEntries = host.currentTmEntries();
  host.discardInFlight();
  host.setState({ notice: null, error: null, tmReceipt: null });
  if (tmEntries.length > 0 && segmentParagraphs(draft.source).length > 1
    && await startIncrementalTmTranslateRun(host, draft, tmEntries, true, { stageUntilFirstSuccess: true })) return;
  const blank: Draft = { ...draft, target: '', alignments: null };
  const built = buildTranslatePlan(host, blank);
  if (!built) return;
  built.plan.staged = { draft: blank, baseAlignments: draft.alignments };
  built.plan.expectedTarget = draft.target;
  host.rt.translateRun = built.plan;
  host.startBatch('translate', built.items);
}

export async function startTranslateRun(host: WorkbenchHost): Promise<void> {
  const state = host.getState();
  if (state.tmPreparing || isRunActive(state.run, state.pairTranslating)) return;
  const d = state.draft;
  if (!d.source.trim()) return;
  const tmEntries = host.currentTmEntries();
  const hasExplicitAlignments = d.alignments !== null && d.alignments.length > 0;
  const blankMultiParagraph = !d.target.trim() && d.alignments === null && segmentParagraphs(d.source).length > 1;
  const explicitUntranslatedEligible =
    hasExplicitAlignments
    && !alignmentsLeaveGaps(d.source, d.target, d.alignments)
    && d.alignments!.some(item => item.target === null);

  if (tmEntries.length > 0 && (blankMultiParagraph || explicitUntranslatedEligible)) {
    const handled = await startIncrementalTmTranslateRun(host, d, tmEntries, blankMultiParagraph);
    if (handled) return;
  }

  const built = buildTranslatePlan(host, host.getState().draft);
  if (!built) return;
  host.rt.translateRun = built.plan;
  if (built.plan.kind === 'blank') {
    host.commit({ draft: { ...host.getState().draft, target: '' }, remember: true, notice: null, extraPatch: () => ({ tmReceipt: null }) });
  } else {
    host.commit({ remember: true, notice: null, extraPatch: () => ({ tmReceipt: null }) });
  }
  host.startBatch('translate', built.items);
}

export async function startIncrementalTmTranslateRun(
  host: WorkbenchHost,
  startDraft: Draft,
  tmEntries: readonly TmEntry[],
  isBlankMode: boolean,
  options: { requireReuse?: boolean; stageUntilFirstSuccess?: boolean } = {},
): Promise<boolean> {
  host.rt.tmPrepareAbort?.abort();
  const abort = new AbortController();
  host.rt.tmPrepareAbort = abort;
  host.rt.tmPrepareReplaceDraft = options.stageUntilFirstSuccess ? startDraft : null;
  const prepGen = ++host.rt.tmPrepareGeneration;
  const epoch = host.rt.documentEpoch;
  const live = () =>
    !host.rt.disposed
    && !abort.signal.aborted
    && host.rt.tmPrepareGeneration === prepGen
    && host.rt.documentEpoch === epoch
    && host.getState().draft === startDraft;
  host.setState({ tmPreparing: true, contextTrimmed: false });

  try {
    if (host.getState().capabilities === null && host.rt.capabilitiesPromise) {
      await host.rt.capabilitiesPromise.catch(() => []);
      if (!live()) return true;
    }

    let basis: TmServiceBasis = { currentTermsDbRevision: null, currentGameVersion: null };
    try {
      basis = await host.resolveTmAutoReuseBasis(host.getState().reports.at(-1) ?? null);
    } catch {
      basis = { currentTermsDbRevision: null, currentGameVersion: null };
    }
    if (!live()) return true;

    type CandidateUnit = {
      segmentIndex: number;
      sourceText: string;
      prevSource: string | null;
      nextSource: string | null;
    };

    const sourceSegments = segmentParagraphs(startDraft.source);
    const candidates: CandidateUnit[] = [];

    if (isBlankMode) {
      if (sourceSegments.length > 64) {
        return false;
      }
      for (let i = 0; i < sourceSegments.length; i += 1) {
        candidates.push({
          segmentIndex: i,
          sourceText: sourceSegments[i]!.text,
          prevSource: i > 0 ? sourceSegments[i - 1]!.text : null,
          nextSource: i + 1 < sourceSegments.length ? sourceSegments[i + 1]!.text : null,
        });
      }
    } else {
      const sc = chars(startDraft.source);
      const tc = chars(startDraft.target);
      const alignments = startDraft.alignments!;
      const sourceCoreOf = (span: Span): string => {
        const [cs, ce] = core(sc, span.start, span.end);
        return slice(sc, cs, ce);
      };
      for (let i = 0; i < alignments.length; i += 1) {
        const entry = alignments[i]!;
        if (entry.target !== null) continue;
        let prevEnd = 0;
        for (let j = i - 1; j >= 0; j -= 1) {
          if (alignments[j]!.target !== null) {
            prevEnd = alignments[j]!.target!.end;
            break;
          }
        }
        let nextStart = tc.length;
        for (let j = i + 1; j < alignments.length; j += 1) {
          if (alignments[j]!.target !== null) {
            nextStart = alignments[j]!.target!.start;
            break;
          }
        }
        if (prevEnd > nextStart || slice(tc, prevEnd, nextStart).trim().length > 0) continue;
        const srcText = sourceCoreOf(entry.source);
        if (!srcText) continue;
        candidates.push({
          segmentIndex: i,
          sourceText: srcText,
          prevSource: i > 0 ? sourceCoreOf(alignments[i - 1]!.source) || null : null,
          nextSource: i + 1 < alignments.length ? sourceCoreOf(alignments[i + 1]!.source) || null : null,
        });
      }
    }

    if (candidates.length === 0) return false;

    let referenced = 0;
    let staleOrUnknown = 0;
    const reusedUnits: (CandidateUnit & { targetText: string })[] = [];

    // One index over the whole TM for this batch: each entry is normalized
    // and numeric-masked once here instead of once per candidate segment.
    const tmIndex = buildTmLookupIndex(tmEntries);

    for (const unit of candidates) {
      const matches = matchTmLookupIndex(tmIndex, unit.sourceText, directionOf(startDraft), {
        prevSource: unit.prevSource,
        nextSource: unit.nextSource,
        currentTermsDbRevision: basis.currentTermsDbRevision,
        currentGameVersion: basis.currentGameVersion,
        limit: 1,
      });
      const top = matches[0] ?? null;
      if (
        basis.currentTermsDbRevision !== null
        && top !== null
        && top.matchKind === TM_MATCH_CONTEXT_EXACT
        && top.freshness === TM_FRESHNESS_VERIFIED
        && segmentParagraphs(top.entry.target_text).length === 1
        && chars(unit.sourceText).length <= SEGMENT_LIMIT
        && chars(top.entry.target_text).length <= SEGMENT_LIMIT
      ) {
        reusedUnits.push({ ...unit, targetText: top.entry.target_text });
      } else if (top !== null) {
        if (top.freshness === TM_FRESHNESS_STALE || top.freshness === TM_FRESHNESS_UNKNOWN) {
          staleOrUnknown += 1;
        } else {
          referenced += 1;
        }
      }
    }

    if (options.requireReuse && reusedUnits.length === 0) {
      return false;
    }

    // Replacing a whole translation starts from an empty one, also when the memory gives nothing back: the receipt
    // still says what was looked up.
    let updatedDraft: Draft = isBlankMode && options.stageUntilFirstSuccess
      ? { ...startDraft, target: '', alignments: null }
      : startDraft;
    let appliedReusedUnits: (CandidateUnit & { targetText: string })[] = [];
    let scheduledRemainingCount = candidates.length;

    if (reusedUnits.length > 0) {
      if (isBlankMode) {
        const reusedByIndex = new Map(reusedUnits.map(u => [u.segmentIndex, u]));
        const targetParts: string[] = [];
        const targetSpans = new Map<number, Span>();
        let cursor = 0;
        for (let i = 0; i < sourceSegments.length; i += 1) {
          const unit = reusedByIndex.get(i);
          if (!unit) continue;
          if (targetParts.length > 0) {
            targetParts.push('\n\n');
            cursor += 2;
          }
          const len = chars(unit.targetText).length;
          targetParts.push(unit.targetText);
          targetSpans.set(i, {
            start: scalarOffset(cursor),
            end: scalarOffset(cursor + len),
            text: unit.targetText,
          });
          cursor += len;
        }
        const nextTarget = targetParts.join('');
        const nextAlignments: { source: Span; target: Span | null }[] = [];
        let unreusedScheduled = 0;
        for (let i = 0; i < sourceSegments.length; i += 1) {
          const seg = sourceSegments[i]!;
          const reusedTarget = targetSpans.get(i);
          if (reusedTarget) {
            nextAlignments.push({
              source: { start: seg.coreStart, end: seg.coreEnd, text: seg.text },
              target: reusedTarget,
            });
            continue;
          }
          const segChars = chars(seg.text);
          if (segChars.length <= SEGMENT_LIMIT) {
            nextAlignments.push({
              source: { start: seg.coreStart, end: seg.coreEnd, text: seg.text },
              target: null,
            });
            unreusedScheduled += 1;
          } else {
            const subSegments = segmentText(seg.text);
            for (const sub of subSegments) {
              const subText = slice(segChars, sub.core_start, sub.core_end);
              if (!subText.trim()) continue;
              nextAlignments.push({
                source: {
                  start: scalarOffset(seg.coreStart + sub.core_start),
                  end: scalarOffset(seg.coreStart + sub.core_end),
                  text: subText,
                },
                target: null,
              });
              unreusedScheduled += 1;
            }
          }
        }
        if (nextAlignments.length <= 64 && validAlignments(nextAlignments, startDraft.source, nextTarget)) {
          const candidateDraft: Draft = { ...startDraft, target: nextTarget, alignments: nextAlignments };
          if (unreusedScheduled === 0 || buildTranslatePlan(host, candidateDraft) !== null) {
            updatedDraft = candidateDraft;
            appliedReusedUnits = reusedUnits;
            scheduledRemainingCount = unreusedScheduled;
          }
        } else if (reusedUnits.length < candidates.length) {
          return false;
        }
      } else {
        let curTarget = startDraft.target;
        let curAlignments = startDraft.alignments ? [...startDraft.alignments] : null;
        const sc = chars(startDraft.source);
        for (const unit of reusedUnits) {
          const alignmentEntry = curAlignments?.[unit.segmentIndex];
          if (!alignmentEntry || alignmentEntry.target !== null) continue;
          const [aCoreStart, aCoreEnd] = core(sc, alignmentEntry.source.start, alignmentEntry.source.end);
          const segIdx = sourceSegments.findIndex(seg => seg.coreStart === aCoreStart && seg.coreEnd === aCoreEnd);
          if (segIdx < 0) continue;
          const applied = applySegmentSuggestionResult(curTarget, sourceSegments, segIdx, unit.targetText, {
            source: startDraft.source,
            alignments: curAlignments,
          });
          if (applied.applied) {
            curTarget = applied.target;
            curAlignments = applied.alignments;
            appliedReusedUnits.push(unit);
          }
        }
        if (appliedReusedUnits.length > 0) {
          updatedDraft = { ...startDraft, target: curTarget, alignments: curAlignments };
          scheduledRemainingCount = candidates.length - appliedReusedUnits.length;
        }
      }
    }

    const curStructure = host.getState().structure;
    let structureCheckStatus: TmRunReceipt['structureCheckStatus'] = 'skipped';
    const demotedSet = new Set<number>();
    const mergedStructureResults: StructureState['results'] = { ...curStructure.results };
    let structureChecks = curStructure.checks;
    let structurePhase = curStructure.phase;
    let structureError = curStructure.error;

    if (appliedReusedUnits.length > 0) {
      if (
        host.fetchCapabilities
        && (host.getState().capabilities === null || !host.getState().capabilities!.includes(CAPABILITY_STRUCTURE_CHECK))
      ) {
        const refreshed = await host.fetchCapabilities(abort.signal).catch(() => null);
        if (!live()) return true;
        if (Array.isArray(refreshed)) {
          host.setState({ capabilities: refreshed });
        }
      }
      const structureOn = !!host.getState().capabilities?.includes(CAPABILITY_STRUCTURE_CHECK);
      if (!structureOn) {
        structureCheckStatus = 'unavailable';
        for (const unit of appliedReusedUnits) demotedSet.add(unit.segmentIndex);
      } else {
        const trimCore = (value: string) => {
          const list = chars(value);
          const [cs, ce] = core(list, 0, list.length);
          return slice(list, cs, ce);
        };
        const checkItems: { id: string; key: string; source: string; target: string; segmentIndex?: number }[] = [];
        for (const unit of appliedReusedUnits) {
          const sourceCore = trimCore(unit.sourceText);
          const targetCore = trimCore(unit.targetText);
          const key = `${contentHash(sourceCore)}:${contentHash(targetCore)}`;
          checkItems.push({
            id: `tm-${unit.segmentIndex}`,
            key,
            source: sourceCore,
            target: targetCore,
            segmentIndex: unit.segmentIndex,
          });
        }
        const byId = new Map(checkItems.map(item => [item.id, item]));
        const { batches, skipped } = structureCheckBatches(
          checkItems.map(({ id, source, target }) => ({ id, source, target })),
          STRUCTURE_LIMITS.batchBytes,
        );
        for (const skippedId of skipped) {
          const item = byId.get(skippedId);
          if (item?.segmentIndex !== undefined) demotedSet.add(item.segmentIndex);
        }

        const checkedSegmentIndices = new Set<number>();
        const outcome = await runStructureChecksLocalFirst({
          host,
          items: checkItems,
          batches,
          signal: abort.signal,
          isLive: live,
        });
        if (outcome.status === 'aborted' || !live()) return true;

        if (outcome.checks.length > 0) {
          structureChecks = outcome.checks;
        }
        for (const id of outcome.checkedIds) {
          const item = byId.get(id);
          const result = item ? outcome.results[item.key] : undefined;
          if (!item || !result) continue;
          mergedStructureResults[item.key] = result;
          if (item.segmentIndex !== undefined) {
            checkedSegmentIndices.add(item.segmentIndex);
            if (result.findings.length > 0 || result.omitted > 0) {
              demotedSet.add(item.segmentIndex);
            }
          }
        }

        if (outcome.status === 'failed') {
          structureCheckStatus = 'failed';
          structurePhase = 'failed';
          structureError = outcome.error;
          for (const unit of appliedReusedUnits) {
            if (!checkedSegmentIndices.has(unit.segmentIndex)) {
              demotedSet.add(unit.segmentIndex);
            }
          }
        } else {
          structurePhase = 'done';
          structureError = null;
          structureCheckStatus = demotedSet.size > 0 ? 'findings' : 'passed';
        }
      }
    }

    const demotedSegmentIndices = [...demotedSet].sort((a, b) => a - b);
    const remainingCount = appliedReusedUnits.length > 0
      ? scheduledRemainingCount
      : candidates.length;
    const baselineRequests = appliedReusedUnits.length + remainingCount;
    const tmReceipt: TmRunReceipt = {
      reused: appliedReusedUnits.length,
      referenced,
      staleOrUnknown,
      retranslated: 0,
      pendingRetranslate: remainingCount,
      demotedByStructureCheck: demotedSegmentIndices.length,
      demotedSegmentIndices,
      modelCalls: 0,
      baselineRequests,
      termsDbRevision: basis.currentTermsDbRevision,
      gameVersion: basis.currentGameVersion,
      structureCheckStatus,
    };

    const nextStructure: StructureState = {
      ...host.getState().structure,
      phase: structurePhase,
      results: mergedStructureResults,
      checks: structureChecks,
      error: structureError,
    };

    const curStateAfterCheck = host.getState();
    const recordTmPromptRefs = Boolean(
      curStateAfterCheck.capabilities?.includes(CAPABILITY_PROMPT_REFERENCES)
      && curStateAfterCheck.includePromptReferences
      && appliedReusedUnits.length > 0,
    );
    const buildReusedPromptRefs = (srcRev: number, tgtRev: number): Record<number, PromptReferenceRecord> => {
      const out: Record<number, PromptReferenceRecord> = {};
      for (const unit of appliedReusedUnits) {
        out[unit.segmentIndex] = {
          scope: 'segment',
          segmentIndex: unit.segmentIndex,
          entryKind: 'tm_reuse',
          translationKind: 'tm',
          sourceText: unit.sourceText,
          targetText: unit.targetText,
          sourceRevision: srcRev,
          targetRevision: tgtRev,
          references: emptyPromptReferencesData(),
          requestId: null,
        };
      }
      return out;
    };

    if (remainingCount === 0 && appliedReusedUnits.length > 0) {
      for (const unit of appliedReusedUnits) {
        host.recordTranslationBaseline(directionOf(startDraft), unit.sourceText, {
          targetText: unit.targetText,
          promptReferences: null,
          origin: 'human',
        });
      }
      const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = nextDraftRevisions(
        curStateAfterCheck,
        updatedDraft,
      );
      host.commit({
        draft: updatedDraft,
        remember: true,
        notice: 'sem:translateRunDone',
        extraPatch: () => ({
          structure: nextStructure,
          tmReceipt,
          run: initialRun() as RunState,
          ...(recordTmPromptRefs ? {
            segmentPromptReferences: {
              ...host.getState().segmentPromptReferences,
              ...buildReusedPromptRefs(nextSourceRevision, nextTargetRevision),
            },
          } : {}),
        }),
      });
      return true;
    }

    const built = buildTranslatePlan(host, updatedDraft);
    if (!built) {
      const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = nextDraftRevisions(
        curStateAfterCheck,
        updatedDraft,
      );
      host.commit({
        draft: updatedDraft,
        remember: true,
        notice: null,
        extraPatch: () => ({
          structure: nextStructure,
          tmReceipt,
          ...(recordTmPromptRefs ? {
            segmentPromptReferences: {
              ...host.getState().segmentPromptReferences,
              ...buildReusedPromptRefs(nextSourceRevision, nextTargetRevision),
            },
          } : {}),
        }),
      });
      return true;
    }

    built.plan.trackTmModelCalls = true;
    built.plan.tmBasis = basis;
    if (options.stageUntilFirstSuccess && updatedDraft !== startDraft) {
      const { sourceRevision: stagedSourceRevision, targetRevision: stagedTargetRevision } = nextDraftRevisions(
        curStateAfterCheck,
        updatedDraft,
      );
      built.plan.staged = {
        draft: updatedDraft,
        structure: nextStructure,
        tmReceipt,
        baseAlignments: startDraft.alignments,
        ...(recordTmPromptRefs ? {
          segmentPromptReferences: buildReusedPromptRefs(stagedSourceRevision, stagedTargetRevision),
        } : {}),
      };
      built.plan.expectedTarget = startDraft.target;
      host.rt.translateRun = built.plan;
      host.startBatch('translate', built.items);
      return true;
    }
    host.rt.translateRun = built.plan;
    if (built.plan.kind === 'blank') {
      host.commit({
        draft: { ...updatedDraft, target: '' },
        remember: true,
        notice: null,
        extraPatch: () => ({ structure: nextStructure, tmReceipt }),
      });
    } else {
      const committedDraft = updatedDraft !== startDraft ? updatedDraft : undefined;
      const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = committedDraft
        ? nextDraftRevisions(curStateAfterCheck, committedDraft)
        : { sourceRevision: curStateAfterCheck.sourceRevision, targetRevision: curStateAfterCheck.targetRevision };
      if (committedDraft && appliedReusedUnits.length > 0) {
        for (const unit of appliedReusedUnits) {
          host.recordTranslationBaseline(directionOf(startDraft), unit.sourceText, {
            targetText: unit.targetText,
            promptReferences: null,
            origin: 'human',
          });
        }
      }
      host.commit({
        draft: committedDraft,
        remember: true,
        notice: null,
        extraPatch: () => ({
          structure: nextStructure,
          tmReceipt,
          ...(recordTmPromptRefs && committedDraft ? {
            segmentPromptReferences: {
              ...host.getState().segmentPromptReferences,
              ...buildReusedPromptRefs(nextSourceRevision, nextTargetRevision),
            },
          } : {}),
        }),
      });
    }
    host.startBatch('translate', built.items);
    return true;
  } finally {
    if (host.rt.tmPrepareAbort === abort) host.rt.tmPrepareAbort = null;
    if (!host.rt.disposed && host.rt.tmPrepareGeneration === prepGen && host.getState().tmPreparing) {
      host.setState({ tmPreparing: false });
    }
  }
}

export async function translatePair(host: WorkbenchHost, viewOrIndex: PairView | number): Promise<void> {
  const state = host.getState();
  if (host.rt.disposed || state.pairTranslating !== null) return;
  const view = typeof viewOrIndex === 'number'
    ? host.viewsFor().items.find(v => v.pair.index === viewOrIndex) ?? null
    : viewOrIndex;
  if (!view || !view.sCore.trim() || chars(view.sCore).length > SEGMENT_LIMIT) return;
  const isRetranslate = view.pair.status === 'ready';
  if (view.pair.status !== 'untranslated' && (!isRetranslate || view.pair.hard_cut)) return;
  const d = state.draft;
  const epoch = host.rt.documentEpoch;
  const range = { start: view.pair.source.core_start, end: view.pair.source.core_end };
  const abort = new AbortController();
  host.rt.pairAbort = abort;
  host.setState({ pairTranslating: view.pair.index, tmReceipt: null, contextTrimmed: false });
  const gone = () => host.rt.disposed || host.rt.documentEpoch !== epoch || abort.signal.aborted;
  const changed = () => {
    const latest = host.getState().draft;
    if (latest.source === d.source && latest.target === d.target && directionOf(latest) === directionOf(d)
      && sameAlignments(latest.alignments, d.alignments)) return false;
    host.commit({ semantic: x => x, notice: 'sem:segmentChanged', remember: false });
    return true;
  };
  try {
    const blocked = await documentBlocker(host, d.source);
    if (gone()) return;
    if (blocked) {
      host.commit({ semantic: x => x, notice: `t:${blocked}`, remember: false });
      return;
    }
    const body = documentBody(host, {
      draft: d,
      to: directionOf(d),
      scope: [range],
      history: pairHistory(d, ledgerOf(d), view.pair.index),
      drafts: false,
    });
    if (changed()) return;
    const result = await translateUnit(host.streamPost, body, abort.signal);
    if (!host.rt.disposed) host.onPoolRefresh();
    if (gone()) return;
    const segment = result.ok ? result.segment : null;
    if (!result.ok || !segment) {
      const failure = result.ok ? null : result.body;
      const id = typeof failure?.request_id === 'string' && failure.request_id ? `#${failure.request_id}` : '';
      host.commit({ semantic: x => x, notice: `t:${typeof failure?.reason === 'string' ? failure.reason : 'fallback'}${id}`, remember: false });
      return;
    }
    if (changed()) return;
    const curState = host.getState();
    const latest = curState.draft;
    const tc = chars(latest.target);
    const region = view.pair.target;
    const kind = translationKind(segment.kind);
    const references = promptReferencesOn(curState) ? resolvePromptReferences(segment.prompt_references, kind) : null;
    const buildPairRecord = (nextDraft: Draft): PromptReferenceRecord | null => {
      if (references === null) return null;
      const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = nextDraftRevisions(curState, nextDraft);
      return {
        scope: 'segment',
        segmentIndex: view.pair.index,
        entryKind: 'pair',
        translationKind: kind,
        sourceText: view.sCore,
        targetText: segment.text,
        sourceRevision: nextSourceRevision,
        targetRevision: nextTargetRevision,
        references,
        requestId: result.start.request_id || null,
      };
    };
    const note = (nextDraft: Draft, splice: Splice, at: Range) => {
      const unit = { ...range, core_start: range.start, core_end: range.end };
      setLedger(nextDraft, addUnit(seedLedger(latest), splice, unitEntry(chars(latest.source), unit, at, segment.text)));
      host.recordTranslationBaseline(directionOf(d), view.sCore, {
        targetText: segment.text,
        promptReferences: references?.items ?? null,
        origin: 'machine',
      });
    };
    const commitPair = (nextDraft: Draft, splice: Splice, remap: AlignmentRemap, notice: string) => {
      const pairRecord = buildPairRecord(nextDraft);
      const nextUntouchedMachine = remapUntouchedMachineTargetParagraphs(
        latest.target,
        nextDraft.target,
        curState.untouchedMachineTargetSegments,
        { splice, markTouchedAsMachine: true },
      );
      host.commit({
        draft: nextDraft,
        invalidated: remap.invalidated,
        splices: { target: splice },
        notice: alignmentNotice(latest.alignments, remap) ?? notice,
        contextTrimmed: host.getState().contextTrimmed,
        extraPatch: () => ({
          untouchedMachineTargetSegments: nextUntouchedMachine,
          ...(pairRecord ? {
            segmentPromptReferences: {
              ...host.getState().segmentPromptReferences,
              [view.pair.index]: pairRecord,
            },
          } : {}),
        }),
      });
    };
    if (isRetranslate) {
      const nextTarget = slice(tc, 0, region.core_start) + segment.text + slice(tc, region.core_end, tc.length);
      const replacementLen = chars(segment.text).length;
      const remap = remapForSplice(latest.alignments, 'target', latest.source, nextTarget, region.core_start, region.core_end, replacementLen);
      const nextDraft: Draft = { ...latest, target: nextTarget, alignments: remap.alignments };
      const splice: Splice = {
        start: region.core_start,
        oldEnd: region.core_end,
        newEnd: scalarOffset(region.core_start + replacementLen),
      };
      note(nextDraft, splice, { start: region.core_start, end: region.core_start + replacementLen });
      commitPair(nextDraft, splice, remap, 'sem:retranslated');
      return;
    }
    const head = slice(tc, 0, region.start);
    const ws = slice(tc, region.start, region.end);
    const tail = slice(tc, region.end, tc.length);
    const lead = head && !/\n[ \t\r]*\n[ \t\r]*$/u.test(head + ws) ? '\n\n' : '';
    const trail = tail && !/^[ \t\r]*\n[ \t\r]*\n/u.test(tail) ? '\n\n' : '';
    const nextTarget = head + ws + lead + segment.text + trail + tail;
    const insertAt = chars(head + ws).length;
    const coreStart = insertAt + chars(lead).length;
    const coreEnd = coreStart + chars(segment.text).length;
    const delta = chars(lead + segment.text + trail).length;
    const remap = remapForTargetFill(
      latest.alignments, latest.source, nextTarget, view.pair.source.start, view.pair.source.end,
      insertAt, coreStart, coreEnd, delta,
    );
    const nextDraft: Draft = { ...latest, target: nextTarget, alignments: remap.alignments };
    const splice: Splice = { start: scalarOffset(insertAt), oldEnd: scalarOffset(insertAt), newEnd: scalarOffset(insertAt + delta) };
    note(nextDraft, splice, { start: coreStart, end: coreEnd });
    commitPair(nextDraft, splice, remap, 'sem:translated');
  } catch (cause) {
    if (!gone()) {
      host.commit({ semantic: x => x, notice: cause instanceof NetworkError ? 't:networkFailed' : 't:fallback', remember: false });
    }
  } finally {
    if (host.rt.pairAbort === abort) host.rt.pairAbort = null;
    if (!host.rt.disposed && host.rt.documentEpoch === epoch) {
      host.setState({ pairTranslating: null });
    }
  }
}
