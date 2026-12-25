// Segmented translation runs, incremental TM auto-reuse (ADR 0023) and per-pair translation for WorkbenchController.
// Core cuts the units and derives their context (ADR 0030); this module says which ranges to translate and writes what
// comes back where it belongs. Zero React imports.
import { documentRequest, refsFrom, type Choice, type Range } from './document-plan.ts';
import {
  answered, changeOf, documentOf, hasWritten, insertionOf, isTaken, isTranslated, isUnsaid, markSaid, noteWritten, pairingKnown, planOf,
  sameOwnershipForPairing, segmentRows, setDocument, writePair, writtenAt,
} from './draft-ownership.ts';
import { draftSlot, StreamCutError, translateDocument } from './document-stream.ts';
import { CAPABILITY_DOCUMENT_TRANSLATION } from './document-wire.js';
import { CAPABILITY_PROMPT_REFERENCES } from './knowledge-query.js';
import { contentHash, reconcileLong, sameAlignments, segmentInputs } from './long-review.ts';
import { MAX_ALIGNMENTS, remapForSplice, remapForTargetFill, validAlignments, type AlignmentRemap } from './manuscript.js';
import { asked, Document, SPACE, _rows, kept_notices, land, land_over, mark, offsets, spacing, strip, type DoneRow, type Notice, type Plan, type Rule } from './ownership.ts';
import { SEGMENT_LIMIT, alignmentsLeaveGaps, core, paragraphRanges, segmentText } from './segmentation.ts';
import { initialRun } from './semantic-run.js';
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
import { newTranslationNumber } from './translation-number.ts';
import { scalarOffset } from './workbench-model.ts';
import type {
  Draft, DraftEditSplices, PairView, PromptReferenceRecord, RunItem, RunState, SemanticState, Span, Splice,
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

/** The untranslated parts of source `[start, end)` (scalar offsets). */
function within(slots: readonly Range[], source: string, start: number, end: number): Range[] {
  const at = offsets(source);
  return slots.flatMap(slot => {
    const a = Math.max(slot.start, start);
    const b = Math.min(slot.end, end);
    return a < b && strip(source.slice(at.unit(a), at.unit(b))) ? [{ start: a, end: b }] : [];
  });
}

function mergeHandNotices(host: WorkbenchHost, source: string, added: readonly Notice[]): void {
  if (!added.length) return;
  const current = host.getState().handNotices;
  const existing = current?.source === source ? current.notices : [];
  const seen = new Set(existing.map(n => `${n.kind}:${n.first}:${n.last}`));
  const fresh = added.filter(n => !seen.has(`${n.kind}:${n.first}:${n.last}`));
  if (fresh.length) host.setState({ handNotices: { source, notices: existing.concat(fresh) } });
}

const TRANSLATE_RUN_ITEMS = [{ key: 'tr', index: 0 }];

const doneRanges = (planned: Plan) => planned.done.map(row => `${row.start}-${row.end}`).join();

/**
 * The pending ranges as a request names them. With alignments made by hand they are also cut at the rows still without a
 * translation, so that no unit runs two rows together.
 */
function scopeOf(draft: Draft, pending: readonly Range[]): Range[] {
  const cuts = (draft.alignments ?? []).flatMap(row => (row.target === null ? [row.source.start, row.source.end] : []));
  if (!cuts.length) return pending.map(({ start, end }) => ({ start, end }));
  const source = chars(draft.source);
  return pending.flatMap(({ start, end }) => {
    const at = [start, ...cuts.filter(cut => cut > start && cut < end).sort((a, b) => a - b), end];
    return at.slice(1).flatMap((to, index) => (slice(source, at[index]!, to).trim() ? [{ start: at[index]!, end: to }] : []));
  });
}

/** What a new run would translate, and how many units the editor's segments lead it to expect. Core's `start` corrects that. */
export function buildTranslatePlan(
  host: WorkbenchHost,
  d: Draft,
): { plan: TranslateRunPlan; total: number } | null {
  if (!d.source.trim()) return null;
  const run = { source: d.source, direction: directionOf(d), received: 0, expectedTarget: d.target, serials: [] };
  if (!d.target.trim()) {
    const total = segmentText(d.source).length;
    return total ? { plan: { ...run, kind: 'blank', expectedTarget: '' }, total } : null;
  }
  const source = chars(d.source);
  const total = scopeOf(d, planOf(d).pending)
    .reduce((sum, range) => sum + segmentText(slice(source, range.start, range.end)).length, 0);
  return total ? { plan: { ...run, kind: 'resume' }, total } : null;
}

function beginTranslateBatch(host: WorkbenchHost, built: { plan: TranslateRunPlan; total: number }): void {
  if (built.plan.kind === 'blank' || built.plan.staged) host.rt.translationNumber.startOver(!!built.plan.staged);
  host.startBatch('translate', TRANSLATE_RUN_ITEMS);
  host.dispatchRun({ type: 'progress', done: built.plan.received, total: built.total });
}

const paragraphCount = (text: string) => paragraphRanges(chars(text)).length;

/**
 * Whether the run can still write where it means to. A retranslation that has written nothing yet needs the boxes as they
 * were; after that each reply is written only where its source still stands, so the run goes on through edits.
 */
function runCanWrite(plan: TranslateRunPlan, draft: Draft): boolean {
  if (directionOf(draft) !== plan.direction) return false;
  if (plan.staged) {
    return draft.source === plan.source && draft.target === plan.expectedTarget
      && sameAlignments(draft.alignments, plan.staged.baseAlignments);
  }
  return !draft.target.trim() || planOf(draft).pending.length > 0;
}

/** Whether the run in memory can go on where it paused or stopped. The same test `sendTranslate` makes before each unit. */
export function canResumeTranslateRun(host: WorkbenchHost): boolean {
  const { run, draft } = host.getState();
  const plan = host.rt.translateRun;
  return run.kind === 'translate' && (run.phase === 'paused' || run.phase === 'stopped')
    && run.items.some(item => item.status === 'queued' || item.status === 'sending')
    && !!plan && runCanWrite(plan, draft);
}

/** Whether the run's progress still counts what is in the translation box: merged or added paragraphs outdate it. */
export function translateRunMatches(host: WorkbenchHost, d: Draft = host.getState().draft): boolean {
  const plan = host.rt.translateRun;
  return !!plan && paragraphCount(d.target) === paragraphCount(plan.expectedTarget);
}

/**
 * Whether the boxes hold exactly what a translation finished writing: one whole-text reply, or a run with every segment
 * done. Not while a run is unfinished, and not once either box has been edited.
 */
export function holdsFinishedTranslation(host: WorkbenchHost, d: Draft = host.getState().draft): boolean {
  const { run, lastTranslation } = host.getState();
  if (lastTranslation?.source === d.source && lastTranslation.text === d.target) return true;
  const plan = host.rt.translateRun;
  return run.kind === 'translate' && !!plan && !plan.edited && plan.source === d.source && plan.direction === directionOf(d)
    && plan.expectedTarget === d.target && run.items.every(item => item.status === 'done');
}

/**
 * How a new run could go on from the boxes, if at all. 'ask' when there are fewer paragraphs of translation than of source
 * and nothing says which are missing: the person has to, and nothing is sent before. 'known' when the rest is.
 */
export function resumableTranslate(
  host: WorkbenchHost,
  d: Draft = host.getState().draft,
  last: WorkbenchSnapshot['lastTranslation'] = host.getState().lastTranslation,
): 'known' | 'ask' | null {
  if (!d.source.trim() || !d.target.trim()) return null;
  // Where something says which part translates which, what waits says whether this translation is finished.
  if (!hasWritten(d) && holdsFinishedTranslation(host, d)) return null;
  const { short, done } = planOf(d);
  const asks = short.length > 0;
  // With none of the source translated, and nothing saying which part is, what stands in the box is another text's.
  if (!asks && ((!done.length && !pairingKnown(d)) || !buildTranslatePlan(host, d))) return null;
  // A quick result left over from another source is not the start of this one.
  if (!hasWritten(d) && last && last.text === d.target && last.source !== d.source) return null;
  return asks ? 'ask' : 'known';
}

/**
 * The source ranges not translated yet, while a run is sending or can still be continued. Until it finishes the translation
 * has fewer paragraphs than the source, so the texts alone cannot say which are still to come.
 */
export function pendingTranslateSources(host: WorkbenchHost, run: RunState): { start: number; end: number }[] {
  const plan = host.rt.translateRun;
  // A staged run has written nothing yet: the boxes still hold the previous translation.
  if (run.kind !== 'translate' || !plan || plan.staged) return [];
  if (!isRunActive(run) && !canResumeTranslateRun(host)) return [];
  return planOf(host.getState().draft).pending.map(({ start, end }) => ({ start, end }));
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

/** A translation a person stands behind: in the memory as it is, in a reviewed segment, or in a protected paragraph. */
function confirmedBy(host: WorkbenchHost, draft: Draft, semantic: SemanticState) {
  const saved = new Set(host.currentTmEntries().map(e => tmPairKey(e.direction, e.source_text, e.target_text)));
  const finished = new Set<number>(semantic.long.progress.completed);
  const segments = finished.size ? segmentInputs(draft).items.filter(item => finished.has(item.pair.index)) : [];
  const { paragraphProtection } = host.getState();
  const paragraphs = paragraphProtection.length ? segmentParagraphs(draft.target) : [];
  const lines = (text: string) => `\n${text.replace(/\r\n?/gu, '\n')}\n`;
  const kept = paragraphProtection.flatMap(entry => (paragraphs[entry.target_index] ? [lines(paragraphs[entry.target_index]!.text.trim())] : []));
  return (part: DoneRow, source: string) => {
    const target = part.target;
    return (target !== undefined && (saved.has(tmPairKey(directionOf(draft), source, target))
      || kept.some(paragraph => lines(target).includes(paragraph))))
      || segments.some(item => item.pair.source.core_start < part.end && part.start < item.pair.source.core_end);
  };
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
  whole?: boolean;
  done: readonly DoneRow[];
  drafts: boolean;
  maxUnits?: number;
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
    ...(input.whole ? { whole: true } : {}),
    done: input.done,
    drafts: input.drafts,
    ...(input.maxUnits ? { maxUnits: input.maxUnits } : {}),
    confirmed: confirmedBy(host, draft, state.semantic),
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

/** The untranslated rows, cut so that the unit Core delivered has a row of its own to fill. */
function rowsAround(alignments: NonNullable<Draft['alignments']>, source: string[], unit: Range): NonNullable<Draft['alignments']> {
  const rows = alignments.flatMap(row => {
    if (row.target !== null || row.source.end <= unit.start || unit.end <= row.source.start) return [row];
    const [from, to] = [Math.max(row.source.start, unit.start), Math.min(row.source.end, unit.end)];
    return [[row.source.start, from], [from, to], [to, row.source.end]].flatMap(([a, b]) => {
      const [start, end] = core(source, a!, b!);
      return end > start
        ? [{ source: { start: scalarOffset(start), end: scalarOffset(end), text: slice(source, start, end) }, target: null }]
        : [];
    });
  });
  return rows.length > MAX_ALIGNMENTS ? alignments : rows;
}

// One per request, never used again: undo can bring back the marks of an earlier one.
let requests = 0;

/** An input method composing in a box would write its own text over a change made now: wait until it has finished. */
async function composed(host: WorkbenchHost, live: () => boolean): Promise<void> {
  while (host.rt.composition && live()) await new Promise<void>(resolve => { host.clock.setTimeout(() => resolve(), 100); });
}

export async function sendTranslate(host: WorkbenchHost, item: RunItem, signal: AbortSignal, generation: number, epoch: number): Promise<void> {
  const live = () => !host.rt.disposed && host.rt.runGeneration === generation && host.rt.documentEpoch === epoch && !signal.aborted;
  const inOrder = (failure: ReturnType<typeof runFailure>) => (
    ['wait', 'pause_quota'].includes((failure.classification as { action: string }).action)
      ? failure
      : { ...failure, classification: { action: 'stop' } }
  );
  let stoppedByTargetChange = false;
  const fail = (code: string) => host.failRun({ type: 'failed', key: item.key, code, classification: { action: 'stop' }, now: host.clock.now() });
  const targetChanged = () => {
    stoppedByTargetChange = true;
    fail('translateTargetChanged');
    host.commit({ semantic: x => x, notice: 'sem:translateTargetChanged', remember: false });
  };
  const plan = host.rt.translateRun;
  if (!plan || !runCanWrite(plan, host.getState().draft)) {
    targetChanged();
    return;
  }
  const finishDone = () => {
    host.rt.translationNumber.finish();
    host.dispatchRun({ type: 'progress', done: plan.received, total: plan.received });
    host.dispatchRun({ type: 'done', key: item.key });
  };
  const blocked = await documentBlocker(host, host.getState().draft.source);
  if (blocked) {
    if (live()) fail(blocked);
    return;
  }
  await composed(host, live);
  if (!live()) return;
  const sentDraft = plan.staged ? plan.staged.draft : host.getState().draft;
  const planned = planOf(sentDraft);
  // Said once, by the press that takes it in: translation the user wrote, and what an opened manuscript already holds.
  let hand = planned.notices.filter(notice => isTaken(notice) || notice.kind === 'kept');
  if (isUnsaid(sentDraft) && planned.pending.length) {
    markSaid(sentDraft);
    // Keep long-mode records aligned with the now-said ownership on the live draft even if the run is cancelled before landing.
    if (!plan.staged && host.getState().draft === sentDraft) {
      host.applySemantic(s => ({ ...s, long: reconcileLong(s.long, { ...sentDraft }, sentDraft) }));
    }
    hand = [...hand.filter(notice => notice.kind !== 'kept'), ...kept_notices(sentDraft.source, planned)];
  }
  if (hand.length) host.setState({ handNotices: { source: sentDraft.source, notices: hand } });
  const scope = scopeOf(sentDraft, planned.pending);
  if (!scope.length) {
    finishDone();
    return;
  }
  // Without a scope Core cuts the whole source itself and `done` must be its own units: the rows this run left, in the
  // texts it left. After an edit, or a pairing made or dropped by hand, they need not be.
  const asLeft = !planned.done.length || (!plan.edited && sentDraft.source === plan.source
    && sentDraft.target === plan.expectedTarget && doneRanges(planned) === plan.leftDone);
  const request = ++requests;
  setDocument(sentDraft, mark(planned, request));
  const body = documentBody(host, {
    draft: sentDraft,
    to: plan.direction,
    scope,
    // Core's own cut runs past a gap left before translated paragraphs, so only a trailing remainder goes without a scope.
    whole: plan.kind === 'blank' && !planned.notices.length && asLeft && planned.done.every(row => row.start < planned.pending[0]!.start),
    done: planned.done,
    drafts: true,
    maxUnits: DOCUMENT_SOURCE_LIMIT,
    tmBasis: plan.tmBasis,
  });
  let liveDraft: ReturnType<typeof draftSlot> | null = null;
  let deliveredCount = 0;
  let handledCount = 0;
  let skipped = false;
  /**
   * Stops the run when translation was put where this request writes and has to be asked about first: nothing waits there
   * then, but not because it is translated, and what comes next could not be written.
   */
  const stoppedToAsk = (): boolean => {
    if (plan.staged || !asked(documentOf(host.getState().draft), request)) return false;
    targetChanged();
    return true;
  };
  const sourceEdited = (latest: Draft) => !plan.staged && Boolean(latest.source.trim())
    && (latest.source !== sentDraft.source || latest.target === plan.expectedTarget);
  const commitSegment = (
    segStart: number, segEnd: number, segText: string, segKind: string,
    segPromptRefs: unknown, requestId: string,
  ): boolean => {
    const curState = host.getState();
    const latest = curState.draft;
    const staged = plan.staged;
    const workingDraft = staged ? staged.draft : latest;
    const kind = translationKind(segKind);
    const references = promptReferencesOn(curState) ? resolvePromptReferences(segPromptRefs, kind) : null;
    const before = documentOf(workingDraft);
    const result = land_over(before, request, sentDraft.source, segStart, segEnd, segText,
      refsFrom(references?.items, plan.direction));
    if (!result) return false;
    const [landed, over] = result;
    const at = writtenAt(before, landed);
    if (!at) return false;
    noteWritten(before, landed);
    const source = chars(workingDraft.source);
    // Where the unit's source is now, which edits since it was sent may have moved.
    const unitCore = writtenAt(before, landed, 'source')!;
    const sourceCore = slice(source, unitCore.start, unitCore.end);
    const nextTarget = landed.target;
    const replaceLen = over ? chars(nextTarget).length - chars(workingDraft.target).length + (over[1] - over[0]) : 0;
    const machineSplice: Splice = over
      ? { start: scalarOffset(over[0]), oldEnd: scalarOffset(over[1]), newEnd: scalarOffset(over[0] + replaceLen) }
      : insertionOf(workingDraft.target, nextTarget, at);
    let nextAlignments = workingDraft.alignments;
    let fillRemap: AlignmentRemap | null = null;
    if (plan.kind === 'blank') nextAlignments = nextAlignments === null ? null : [];
    else if (nextAlignments?.length) {
      fillRemap = over
        ? remapForSplice(nextAlignments, 'target', workingDraft.source, nextTarget, over[0], over[1], replaceLen)
        : remapForTargetFill(
            rowsAround(nextAlignments, source, unitCore), workingDraft.source, nextTarget, unitCore.start, unitCore.end,
            machineSplice.start, at.start, at.end, machineSplice.newEnd - machineSplice.start,
          );
      nextAlignments = fillRemap.alignments;
    }
    const splices: DraftEditSplices | undefined = staged || plan.kind === 'blank' ? undefined : { target: machineSplice };
    const nextDraft: Draft = { ...workingDraft, target: nextTarget, alignments: nextAlignments };
    setDocument(nextDraft, landed);
    // A run that starts over writes into a state of its own, not the one on screen.
    markSaid(nextDraft);
    // The review view's segment holding this unit's source, which may hold several units: as the view was cut before the
    // reply landed, or else after it. While the whole manuscript counts as one segment, the view cannot say which.
    const segmentIndex = references
      ? ([workingDraft, nextDraft].map(draft => segmentInputs(draft).items).find(items => items.length > 1)
          ?.find(({ pair }) => pair.source.core_start <= unitCore.start && unitCore.start < pair.source.core_end)?.pair.index
          ?? plan.received)
      : plan.received;
    host.recordTranslationBaseline(plan.direction, sourceCore, {
      // Without the space Core puts before a continuation: it is no part of the translation.
      targetText: segText.replace(/^ /, ''),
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
    const editedSince = !staged && (latest.target !== plan.expectedTarget || latest.source !== plan.source);
    const countModelCall = plan.trackTmModelCalls && segKind === 'llm';
    if (staged) plan.staged = undefined;
    if (editedSince) plan.edited = true;
    plan.source = nextDraft.source;
    plan.expectedTarget = nextTarget;
    const left = planOf(nextDraft);
    plan.leftDone = 'scope' in body ? undefined : doneRanges(left);
    plan.received += 1;
    deliveredCount += 1;
    handledCount += 1;
    // Text added or a translation removed while the stream was open still waits.
    const done = isTranslated(nextDraft);
    const lostAlignments = fillRemap ? alignmentNotice(workingDraft.alignments, fillRemap) : null;
    const activeReceipt = staged ? staged.tmReceipt : curState.tmReceipt;
    const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = nextDraftRevisions(curState, nextDraft);
    const segmentRecord: PromptReferenceRecord | null = references ? {
      scope: 'segment',
      segmentIndex,
      entryKind: 'batch_segment',
      translationKind: kind,
      sourceText: sourceCore,
      targetText: segText.replace(/^ /, ''),
      sourceRevision: nextSourceRevision,
      targetRevision: nextTargetRevision,
      references,
      requestId: requestId || null,
    } : null;
    const undoSerial = host.commit({
      draft: nextDraft,
      ...(splices ? { splices } : {}),
      ...(fillRemap ? { invalidated: fillRemap.invalidated } : {}),
      remember: Boolean(staged) || editedSince,
      notice: lostAlignments ?? (done ? 'sem:translateRunDone' : null),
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
    if (undoSerial !== null) plan.serials.push(undoSerial);
    // Taking this step back brings the previous translation back.
    if (staged && latest.target.trim() && undoSerial !== null) plan.replacedSerial = undoSerial;
    if (live()) {
      if (host.rt.inflight?.key === item.key) host.rt.inflight = { key: item.key, attempt: 1 };
      const total = done ? plan.received : Math.max(host.getState().run.progress?.total ?? 0, plan.received + 1);
      host.dispatchRun({ type: 'progress', done: plan.received, total });
    }
    return true;
  };
  /**
   * Someone typed a translation for part of this unit while it was on its way. Where its lines answer the source one for
   * one, they still fill the paragraphs left waiting, so none of them is asked for again.
   */
  const writeWaiting = (
    latest: Draft, segStart: number, segEnd: number, segText: string, segKind: string,
    segPromptRefs: unknown, requestId: string,
  ): boolean => {
    if (plan.staged || latest.source !== sentDraft.source) return false;
    const latestPlan = planOf(latest);
    mergeHandNotices(host, latest.source, latestPlan.notices.filter(isTaken));
    const waiting = within(latestPlan.pending, sentDraft.source, segStart, segEnd);
    if (!waiting.length) {
      // All of it was typed: nothing to write, however the answer is cut.
      plan.edited = true;
      plan.expectedTarget = latest.target;
      handledCount += 1;
      return true;
    }
    const sentAt = offsets(sentDraft.source);
    const raw = sentDraft.source.slice(sentAt.unit(segStart), sentAt.unit(segEnd));
    const lines = _rows(raw);
    const answers = _rows(segText);
    if (lines.length !== answers.length
        || (waiting.length === 1 && waiting[0]!.start === segStart && waiting[0]!.end === segEnd)) {
      return false;
    }
    const rawAt = offsets(raw);
    const linePoints = lines.map(([x, y]) => [rawAt.point(x), rawAt.point(y)] as const);
    const srcChars = chars(sentDraft.source);
    const pieces: { start: number; end: number; text: string }[] = [];
    for (const { start: ws, end: we } of waiting) {
      const ours: number[] = [];
      linePoints.forEach(([x, y], idx) => {
        if (ws < segStart + y && segStart + x < we) ours.push(idx);
      });
      if (!ours.length) return false;
      let first = segStart + linePoints[ours[0]!]![0];
      const last = segStart + linePoints[ours.at(-1)!]![1];
      if (first < ws || last > we) return false;
      // The line's indentation belongs to it: the module copies it over.
      while (first > ws && srcChars[first - 1] !== '\n' && srcChars[first - 1] !== '\r' && SPACE.test(srcChars[first - 1]!)) {
        first -= 1;
      }
      const [ansStart] = answers[ours[0]!]!;
      const [, ansEnd] = answers[ours.at(-1)!]!;
      pieces.push({ start: first, end: last, text: segText.slice(ansStart, ansEnd) });
    }
    for (const piece of pieces) {
      if (!commitSegment(piece.start, piece.end, piece.text, segKind, segPromptRefs, requestId)) return false;
    }
    return true;
  };
  try {
    const result = await translateDocument(host.streamPost, body, signal, {
      start: event => {
        if (live()) {
          host.dispatchRun({ type: 'progress', done: plan.received, total: Math.max(host.getState().run.progress?.total ?? 0, plan.received + event.remaining) });
        }
      },
      unit: unit => {
        if (!live() || stoppedToAsk()) return false;
        if (deliveredCount > 0 && host.getState().run.phase === 'paused') return 'pause';
        const typed = host.getState().draft;
        if (sourceEdited(typed) && !land(documentOf(typed), request, sentDraft.source, unit.start, unit.end, 'x', [])) {
          skipped = true;
          return 'pause';
        }
        // A staged run still has the previous translation on screen. When all of it is being replaced, the draft of the first
        // unit goes above it; with reused segments not yet written, the draft's offset is not on screen, so none shows.
        if (plan.staged?.draft.target) return;
        const latest = host.getState().draft;
        const at = plan.staged ? 0
          : latest.source === sentDraft.source
            ? planOf(latest).pending.find(slot => slot.start <= unit.core_start && unit.core_end <= slot.end)?.at
            : undefined;
        if (at !== undefined) liveDraft = draftSlot(host, at);
      },
      draft: text => { if (live()) liveDraft?.write(text); },
      segment: async (segment, start) => {
        host.rt.translationNumber.arrived();
        liveDraft?.clear();
        liveDraft = null;
        if (!live()) return false;
        await composed(host, live);
        if (!live() || stoppedToAsk()) return false;
        const curState = host.getState();
        const latest = curState.draft;
        if (host.rt.translateRun !== plan || !runCanWrite(plan, latest)) {
          if (host.rt.translateRun === plan && directionOf(latest) === plan.direction
              && writeWaiting(latest, segment.start, segment.end, segment.text, segment.kind, segment.prompt_references, start.request_id)) {
            return !live() ? false : host.getState().run.phase === 'paused' ? 'pause' : true;
          }
          if (sourceEdited(latest)) { skipped = true; return host.getState().run.phase === 'paused' ? 'pause' : true; }
          targetChanged();
          return false;
        }
        if (!commitSegment(segment.start, segment.end, segment.text, segment.kind, segment.prompt_references, start.request_id)) {
          if (writeWaiting(latest, segment.start, segment.end, segment.text, segment.kind, segment.prompt_references, start.request_id)) {
            return !live() ? false : host.getState().run.phase === 'paused' ? 'pause' : true;
          }
          if (sourceEdited(latest)) { skipped = true; return host.getState().run.phase === 'paused' ? 'pause' : true; }
          targetChanged();
          return false;
        }
        if (!live()) return false;
        return host.getState().run.phase === 'paused' ? 'pause' : true;
      },
    }, host.rt.translationNumber.take());
    if (!live() || stoppedByTargetChange) return;
    host.onPoolRefresh();
    if (stoppedToAsk()) return;
    const remaining = planOf(host.getState().draft).pending.length;
    if (handledCount > 0 && remaining === 0) {
      finishDone();
      return;
    }
    if (!result.ok) {
      host.failRun({ type: 'failed', key: item.key, ...inOrder(runFailure(result.response, result.body)), now: host.clock.now() });
      return;
    }
    if (remaining > 0 && handledCount === 0 && skipped) {
      fail('translateSourceChanged');
      host.commit({ semantic: x => x, notice: 'sem:translateSourceChanged', remember: false });
      return;
    }
    if (remaining === 0 || handledCount === 0) {
      finishDone();
      return;
    }
    host.rt.inflight = null;
    host.dispatchRun({ type: 'requeue', key: item.key });
  } catch (cause) {
    if (!live() || stoppedByTargetChange) return;
    if (deliveredCount > 0) host.onPoolRefresh();
    if (stoppedToAsk()) return;
    if (handledCount > 0 && planOf(host.getState().draft).pending.length === 0) {
      finishDone();
      return;
    }
    // Paused, the run was only waiting for the unit on its way. If the connection is lost then, that unit just stays
    // untranslated, as if the pause had come before it; only an answer that refuses it is a failure to show.
    if (host.getState().run.phase === 'paused' && (cause instanceof NetworkError || cause instanceof StreamCutError)) {
      host.rt.inflight = null;
      host.dispatchRun({ type: 'requeue', key: item.key });
      return;
    }
    fail(thrownCode(cause));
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
  host.setState({ notice: null, error: null, tmReceipt: null, handNotices: null });
  if (tmEntries.length > 0 && segmentParagraphs(draft.source).length > 1
    && await startIncrementalTmTranslateRun(host, draft, tmEntries, true, { stageUntilFirstSuccess: true })) return;
  const blank: Draft = { ...draft, target: '', alignments: null };
  const built = buildTranslatePlan(host, blank);
  if (!built) return;
  built.plan.staged = { draft: blank, baseAlignments: draft.alignments };
  built.plan.expectedTarget = draft.target;
  host.rt.translateRun = built.plan;
  beginTranslateBatch(host, built);
}

/** `missing`: which paragraphs the translation lacks, as the person answered where `resumableTranslate` asks. */
export async function startTranslateRun(host: WorkbenchHost, missing?: Rule['missing']): Promise<void> {
  const state = host.getState();
  if (state.tmPreparing || isRunActive(state.run, state.pairTranslating)) return;
  const answer = missing && answered(state.draft, missing);
  const d = answer ? answer.draft : state.draft;
  if (!d.source.trim()) return;
  if (state.handNotices || answer) host.setState({ handNotices: answer ? { source: d.source, notices: answer.notices } : null });
  const tmEntries = host.currentTmEntries();
  const hasExplicitAlignments = d.alignments !== null && d.alignments.length > 0;
  const blankMultiParagraph = !d.target.trim() && d.alignments === null && segmentParagraphs(d.source).length > 1;
  const explicitUntranslatedEligible =
    hasExplicitAlignments
    && !alignmentsLeaveGaps(d.source, d.target, d.alignments)
    && d.alignments!.some(item => item.target === null);

  if (!answer && tmEntries.length > 0 && (blankMultiParagraph || explicitUntranslatedEligible)) {
    const handled = await startIncrementalTmTranslateRun(host, d, tmEntries, blankMultiParagraph);
    if (handled) return;
  }

  const built = buildTranslatePlan(host, answer ? d : host.getState().draft);
  if (!built) return;
  host.rt.translateRun = built.plan;
  const serial = host.commit({
    ...(answer ? { draft: d } : built.plan.kind === 'blank' ? { draft: { ...host.getState().draft, target: '' } } : {}),
    remember: true, notice: null, extraPatch: () => ({ tmReceipt: null }),
  });
  if (serial !== null) built.plan.serials.push(serial);
  beginTranslateBatch(host, built);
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
  host.setState({ tmPreparing: true });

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
          // The line breaks the source has before this paragraph, as a translation landing there would get.
          if (targetParts.length > 0) {
            const gap = slice(chars(startDraft.source), sourceSegments[i - 1]!.coreEnd, sourceSegments[i]!.coreStart);
            const breaks = (gap.match(/\r\n|\r|\n/g) ?? []).slice(0, 2).join('');
            targetParts.push(breaks);
            cursor += chars(breaks).length;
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
          const reused = Document.seed(startDraft.source, nextTarget, nextAlignments.flatMap(row => (row.target
            ? [{ start: row.source.start, end: row.source.end, left: row.target.start, right: row.target.end, human: true }]
            : [])));
          noteWritten(Document.seed(startDraft.source), reused);
          setDocument(candidateDraft, reused);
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
        let doc = documentOf(startDraft);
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
            const filled = applied.alignments?.[unit.segmentIndex]?.target;
            if (applied.splice && filled) {
              doc = writePair(doc, changeOf(applied.splice, applied.target), { start: aCoreStart, end: aCoreEnd }, filled, [], true);
            }
            curTarget = applied.target;
            curAlignments = applied.alignments;
            appliedReusedUnits.push(unit);
          }
        }
        if (appliedReusedUnits.length > 0) {
          updatedDraft = { ...startDraft, target: curTarget, alignments: curAlignments };
          setDocument(updatedDraft, doc);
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
        notice: isTranslated(updatedDraft) ? 'sem:translateRunDone' : null,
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
      beginTranslateBatch(host, built);
      return true;
    }
    host.rt.translateRun = built.plan;
    let serial: number | null;
    if (built.plan.kind === 'blank') {
      serial = host.commit({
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
      serial = host.commit({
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
    if (serial !== null) built.plan.serials.push(serial);
    // With paragraphs from the memory it is no longer blank, and still a start.
    if (isBlankMode) host.rt.translationNumber.startOver();
    beginTranslateBatch(host, built);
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
  host.setState({ pairTranslating: view.pair.index, tmReceipt: null });
  const gone = () => host.rt.disposed || host.rt.documentEpoch !== epoch || abort.signal.aborted;
  const changed = () => {
    const latest = host.getState().draft;
    if (latest.source === d.source && latest.target === d.target && directionOf(latest) === directionOf(d)
      && sameAlignments(latest.alignments, d.alignments) && sameOwnershipForPairing(latest, d)) return false;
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
    // The other segments that already have their translation, cut as the review view cuts them.
    const others = segmentInputs(d).items
      .filter(({ pair, sourceCore, targetCore }) => pair.index !== view.pair.index && pair.status === 'ready'
        && sourceCore.trim() && targetCore.trim())
      .map(({ pair, sourceCore }) => ({
        source: { start: pair.source.core_start, end: pair.source.core_end },
        target: { start: pair.target.core_start, end: pair.target.core_end },
        text: sourceCore,
      }));
    const body = documentBody(host, {
      draft: d,
      to: directionOf(d),
      scope: [range],
      done: segmentRows(d, others),
      drafts: false,
    });
    if (changed()) return;
    const number = host.rt.pairNumbers.get(view.sCore) ?? newTranslationNumber();
    host.rt.pairNumbers.set(view.sCore, number);
    const result = await translateDocument(host.streamPost, body, abort.signal, {}, number);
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
    host.rt.pairNumbers.delete(view.sCore);
    const curState = host.getState();
    const latest = curState.draft;
    const tc = chars(latest.target);
    const region = view.pair.target;
    const kind = translationKind(segment.kind);
    const references = promptReferencesOn(curState) ? resolvePromptReferences(segment.prompt_references, kind) : null;
    // Without the space Core puts before a continuation: it is written only where nothing else separates the two.
    const said = segment.text.replace(/^ /, '');
    const buildPairRecord = (nextDraft: Draft): PromptReferenceRecord | null => {
      if (references === null) return null;
      const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = nextDraftRevisions(curState, nextDraft);
      return {
        scope: 'segment',
        segmentIndex: view.pair.index,
        entryKind: 'pair',
        translationKind: kind,
        sourceText: view.sCore,
        targetText: said,
        sourceRevision: nextSourceRevision,
        targetRevision: nextTargetRevision,
        references,
        requestId: result.start.request_id || null,
      };
    };
    const note = (nextDraft: Draft, splice: Splice, at: Range) => {
      setDocument(nextDraft, writePair(documentOf(latest), changeOf(splice, nextDraft.target), range, at,
        refsFrom(references?.items, directionOf(d))));
      host.recordTranslationBaseline(directionOf(d), view.sCore, {
        targetText: said,
        promptReferences: references?.items ?? null,
        origin: 'machine',
      });
    };
    const commitPair = (nextDraft: Draft, splice: Splice, remap: AlignmentRemap, notice: string) => {
      // A machine write never creates protection, and what it replaced is no longer the user's.
      const paragraphs = segmentParagraphs(latest.target);
      const kept = curState.paragraphProtection.filter(entry => {
        const paragraph = paragraphs[entry.target_index];
        return !paragraph || paragraph.coreStart < splice.start || paragraph.coreEnd > splice.oldEnd;
      });
      const nextProtection = remapParagraphProtection(latest.target, nextDraft.target, kept, { splice, protectTouched: false });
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
        extraPatch: () => ({
          untouchedMachineTargetSegments: nextUntouchedMachine,
          paragraphProtection: nextProtection,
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
      const [pad] = spacing(slice(tc, Math.max(region.core_start - 1, 0), region.core_start), segment.text);
      const nextTarget = slice(tc, 0, region.core_start) + pad + said + slice(tc, region.core_end, tc.length);
      const replacementLen = chars(pad + said).length;
      const remap = remapForSplice(latest.alignments, 'target', latest.source, nextTarget, region.core_start, region.core_end, replacementLen);
      const nextDraft: Draft = { ...latest, target: nextTarget, alignments: remap.alignments };
      const splice: Splice = {
        start: region.core_start,
        oldEnd: region.core_end,
        newEnd: scalarOffset(region.core_start + replacementLen),
      };
      note(nextDraft, splice, { start: region.core_start + pad.length, end: region.core_start + replacementLen });
      commitPair(nextDraft, splice, remap, 'sem:retranslated');
      return;
    }
    const head = slice(tc, 0, region.start);
    const ws = slice(tc, region.start, region.end);
    const tail = slice(tc, region.end, tc.length);
    const lead = head && !/\n[ \t\r]*\n[ \t\r]*$/u.test(head + ws) ? '\n\n' : '';
    const trail = tail && !/^[ \t\r]*\n[ \t\r]*\n/u.test(tail) ? '\n\n' : '';
    const [pad] = spacing((head + ws + lead).slice(-1), segment.text);
    const nextTarget = head + ws + lead + pad + said + trail + tail;
    const insertAt = chars(head + ws).length;
    const coreStart = insertAt + chars(lead + pad).length;
    const coreEnd = coreStart + chars(said).length;
    const delta = chars(lead + pad + said + trail).length;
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
