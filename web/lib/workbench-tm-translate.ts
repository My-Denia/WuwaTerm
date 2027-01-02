// Segmented translation runs, incremental TM auto-reuse (ADR 0023) and per-pair translation for WorkbenchController.
// Core cuts the units and derives their context (ADR 0030); this module says which ranges to translate and writes what
// comes back where it belongs. Zero React imports.
import { documentRequest, refsFrom, type Choice, type Range } from './document-plan.ts';
import {
  canTranslatePart, hasSourceContent, hasTargetContent, projection, isTranslated, planOf, releaseSession, summary,
  sameOwnershipForPairing, project, translationKeys, translationPart,
} from './draft-ownership.ts';
import { draftSlot, StreamCutError, translateDocument } from './document-stream.ts';
import { CAPABILITY_DOCUMENT_TRANSLATION } from './document-wire.js';
import { CAPABILITY_PROMPT_REFERENCES } from './knowledge-query.js';
import { contentHash, segmentInputs } from './long-review.ts';
import { groupWrites, land, offsets, query, strip, type DoneRow, type HistoryGroup, type ManuscriptStep, type Plan } from './ownership.ts';
import { scalarLength, scalarSlice } from './text-offsets.js';
import { SEGMENT_LIMIT, core, segmentText } from './segmentation.ts';
import { initialRun } from './semantic-run.js';
import { CAPABILITY_STRUCTURE_CHECK, STRUCTURE_LIMITS, structureCheckBatches } from './structure-check.js';
import { runStructureChecksLocalFirst } from './structure-check-runner.ts';
import type { StructureState } from './structure-layer.ts';
import type { TmServiceBasis } from './tm-live-provenance.ts';
import { adopt, memorySlots, receiptAt, segmentParagraphs } from './tm-segment.ts';
import {
  TM_FRESHNESS_STALE,
  TM_FRESHNESS_UNKNOWN,
  TM_FRESHNESS_VERIFIED,
  TM_MATCH_CONTEXT_EXACT,
  matchTmBatch,
  type TmEntry,
} from './translation-memory.ts';
import { scalarOffset } from './workbench-model.ts';
import type {
  Draft, DraftEditSplices, PairView, TranslationPart, PromptReferenceRecord, RunItem, RunState, SemanticState, Splice,
  TmRunReceipt,
} from './workbench-model.ts';
import {
  emptyPromptReferencesData,
  isRunActive,
  nextDraftRevisions,
  promptReferencesOn,
  resolvePromptReferences,
  type TranslateRunPlan,
  type WorkbenchHost,
} from './workbench-store.ts';
import { NetworkError, runFailure, thrownCode } from './workbench-transport.ts';
import { directionOf } from './direction.js';

const TRANSLATE_RUN_ITEMS = [{ key: 'tr', index: 0 }];

function stampPlan(
  plan: TranslateRunPlan,
  state: Pick<import('./workbench-store.ts').WorkbenchSnapshot, 'draft' | 'sourceRevision' | 'targetRevision'>,
  d: Draft = state.draft,
): void {
  const view = summary(d);
  plan.sourceUtf16 = view ? view.stats.source_utf16 : plan.source.length;
  plan.targetUtf16 = view && plan.expectedTarget === d.target ? view.stats.target_utf16 : plan.expectedTarget.length;
  if (state.draft === d && plan.expectedTarget === d.target) {
    plan.sourceRevision = state.sourceRevision;
    plan.targetRevision = state.targetRevision;
  } else {
    plan.sourceRevision = undefined;
    plan.targetRevision = undefined;
  }
}

function matchesPlanText(host: WorkbenchHost, plan: TranslateRunPlan, d: Draft): boolean {
  if (directionOf(d) !== plan.direction) return false;
  const state = host.getState();
  if (d === state.draft && plan.sourceRevision !== undefined && plan.targetRevision !== undefined
      && state.sourceRevision === plan.sourceRevision && state.targetRevision === plan.targetRevision) {
    return true;
  }
  const view = summary(d);
  if (view && plan.sourceUtf16 !== undefined && plan.targetUtf16 !== undefined
      && (view.stats.source_utf16 !== plan.sourceUtf16 || view.stats.target_utf16 !== plan.targetUtf16)) {
    return false;
  }
  return d.source === plan.source && d.target === plan.expectedTarget;
}

/** What a new run would translate, and how many units the editor's segments lead it to expect. Core's `start` corrects that. */
export function buildTranslatePlan(
  host: WorkbenchHost,
  d: Draft,
  group: HistoryGroup = {},
): { plan: TranslateRunPlan; total: number } | null {
  if (!hasSourceContent(d)) return null;
  const run = { group, source: d.source, direction: directionOf(d), received: 0, expectedTarget: d.target, serials: [] };
  const current = planOf(d);
  if (!hasTargetContent(d) && !current.omitted.length && !current.unresolved.length) {
    const total = segmentText(d.source).length;
    if (!total) return null;
    const plan: TranslateRunPlan = { ...run, kind: 'blank', expectedTarget: '' };
    stampPlan(plan, host.getState(), d);
    return { plan, total };
  }
  const source = offsets(d.source);
  const total = current.pending
    .reduce((sum, range) => sum + segmentText(scalarSlice(source, range.start, range.end)).length, 0);
  if (!total) return null;
  const plan: TranslateRunPlan = { ...run, kind: 'resume' };
  stampPlan(plan, host.getState(), d);
  return { plan, total };
}

function installPlan(host: WorkbenchHost, plan: TranslateRunPlan) {
  host.rt.translateRun?.group.end?.();
  const old = host.rt.translateRun?.staged;
  if (old) releaseSession(old.draft, old.session);
  host.rt.translateRun = plan;
}

function beginTranslateBatch(host: WorkbenchHost, built: { plan: TranslateRunPlan; total: number }): void {
  host.startBatch('translate', TRANSLATE_RUN_ITEMS);
  host.dispatchRun({ type: 'progress', done: built.plan.received, total: built.total });
}

/**
 * Explicit replacement is a single edit against a frozen baseline. A regular run
 * lands each reply on its surviving source occurrence.
 */
function runCanWrite(host: WorkbenchHost, plan: TranslateRunPlan, draft: Draft): boolean {
  if (directionOf(draft) !== plan.direction) return false;
  if (plan.staged) {
    const base = projection(plan.staged.base);
    const current = projection(draft);
    if (current.session !== base.session || current.step !== base.step) return false;
    const state = host.getState();
    if (draft === state.draft && plan.staged.baseSourceRevision !== undefined && plan.staged.baseTargetRevision !== undefined
        && state.sourceRevision === plan.staged.baseSourceRevision && state.targetRevision === plan.staged.baseTargetRevision) {
      return true;
    }
    if (plan.staged.baseSourceUtf16 !== undefined && plan.staged.baseTargetUtf16 !== undefined
        && (current.stats.source_utf16 !== plan.staged.baseSourceUtf16 || current.stats.target_utf16 !== plan.staged.baseTargetUtf16)) {
      return false;
    }
    return draft.source === plan.staged.base.source && draft.target === plan.staged.base.target;
  }
  return !hasTargetContent(draft) || projection(draft).info.resumable;
}

/** Whether the run in memory can go on where it paused or stopped. The same test `sendTranslate` makes before each unit. */
export function canResumeTranslateRun(host: WorkbenchHost): boolean {
  const { run, draft } = host.getState();
  const plan = host.rt.translateRun;
  return run.kind === 'translate' && (run.phase === 'paused' || run.phase === 'stopped')
    && run.items.some(item => item.status === 'queued' || item.status === 'sending')
    && !!plan && runCanWrite(host, plan, draft);
}

/** Equal paragraph counts give no guarantee that a progress display is current. */
export function translateRunMatches(host: WorkbenchHost, d: Draft = host.getState().draft): boolean {
  const plan = host.rt.translateRun;
  return !!plan && matchesPlanText(host, plan, d);
}

/**
 * Whether the boxes hold exactly what a translation finished writing: one whole-text reply, or a run with every segment
 * done. Not while a run is unfinished, and not once either box has been edited.
 */
export function holdsFinishedTranslation(host: WorkbenchHost, d: Draft = host.getState().draft): boolean {
  if (d === host.getState().draft && host.getState().quickReply) return true;
  const { run } = host.getState();
  const plan = host.rt.translateRun;
  return run.kind === 'translate' && !!plan && !plan.edited && run.items.every(item => item.status === 'done')
    && matchesPlanText(host, plan, d);
}

/** An unfinished run may be retried independently. A new run may only
 * fill the locations the current manuscript still offers. */
export function resumableTranslate(d: Draft): 'known' | null {
  return hasTargetContent(d) && projection(d).info.resumable ? 'known' : null;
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
    const source = offsets(draft.source);
    const segments = segmentInputs(draft).items;
    semantic.long.records.forEach((record, index) => {
      const offset = segments[index]?.pair.source.core_start;
      if (offset === undefined) return;
      for (const choice of record?.choices ?? []) {
        const start = offset + choice.source_span.start;
        const end = offset + choice.source_span.end;
        if (scalarSlice(source, start, end) !== choice.source_span.text) continue;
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
  done: readonly DoneRow[];
  drafts: boolean;
  maxUnits?: number;
  tmBasis?: TmServiceBasis | null;
}) {
  const state = host.getState();
  const { draft } = input;
  const entries = state.sendUserMemoryReferences ? host.currentTmEntries() : [];
  return documentRequest({
    draft,
    ...(input.to ? { to: input.to } : {}),
    direction: directionOf(draft),
    scope: input.scope,
    done: input.done,
    drafts: input.drafts,
    ...(input.maxUnits ? { maxUnits: input.maxUnits } : {}),
    documentMemory: state.usePrecedents,
    promptReferences: promptReferencesOn(state),
    choices: state.usePrecedents ? documentChoices(host, draft, state.semantic) : [],
    profiles: state.entityProfiles,
    references: state.sendUserMemoryReferences ? {
      termbase: host.currentTermbaseEntries(),
      memory: entries.length ? entries : null,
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
  if (source.length > DOCUMENT_SOURCE_LIMIT && scalarLength(source) > DOCUMENT_SOURCE_LIMIT) return 'document_too_long';
  const known = host.getState().capabilities ?? await host.rt.capabilitiesPromise?.catch(() => null) ?? null;
  // An empty list is a failed capability read, not an old Core: the request goes out and the proxy asks Core itself.
  return !known?.length || known.includes(CAPABILITY_DOCUMENT_TRANSLATION) ? null : 'document_translation_unavailable';
}

const translationKind = (kind: string) => (kind === 'noop' || kind === 'exact' || kind === 'fuzzy' || kind === 'llm' ? kind : null);


/** An input method composing in a box would write its own text over a change made now: wait until it has finished. */
async function composed(host: WorkbenchHost, live: () => boolean): Promise<void> {
  while ((host.rt.composingSide || host.rt.editorComposingSide) && live()) await new Promise<void>(resolve => { host.clock.setTimeout(() => resolve(), 100); });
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
  if (!plan || !runCanWrite(host, plan, host.getState().draft)) {
    targetChanged();
    return;
  }
  const finishDone = () => {
    plan.delivery?.finish();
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
  if (!runCanWrite(host, plan, host.getState().draft)) return targetChanged();
  const working = () => plan.staged?.draft ?? host.getState().draft;
  const sentDraft = working();
  const session = plan.staged?.session ?? host.session;
  const planned = host.getState().structuredFormat || host.getState().formatEnvelope ? session.plan(true) as Plan : planOf(sentDraft);
  const scope = planned.pending.map(({ start, end }) => ({ start, end }));
  if (!scope.length) {
    finishDone();
    return;
  }
  host.endTyping();
  session.mark(scope.map(({ start, end }) => [start, end]));
  const body = documentBody(host, {
    draft: sentDraft,
    to: plan.direction,
    scope,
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
    const latest = host.getState().draft;
    if (plan.staged || (latest.source === plan.source && latest.target === plan.expectedTarget)
        || !session.request({ op: 'asked' })) return false;
    targetChanged();
    return true;
  };
  const sourceEdited = (latest: Draft) => !plan.staged && latest.source !== sentDraft.source;
  const sentOffsets = offsets(sentDraft.source);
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
    const editedSince = !staged && (latest.target !== plan.expectedTarget || latest.source !== plan.source);
    // Even a choice-only undo entry must separate the writes on either side.
    const intervening = !staged && curState.history.at(-1)?.serial !== plan.serials.at(-1);
    if (intervening) plan.group.end?.();
    const remember = !!staged || editedSince || intervening || !!plan.group.interrupted;
    host.endTyping();
    const result = land(session, workingDraft.target, sentOffsets, segStart, segEnd, segText,
      refsFrom(references?.items, plan.direction), false, plan.group);
    if (!result) return false;
    plan.group.interrupted = false;
    const { source: [a], at, over } = result;
    // The placement decision already knows which occurrence was written, even when several read alike.
    // The kernel verified the live slice against these exact sent coordinates.
    const raw = scalarSlice(sentOffsets, segStart, segEnd);
    const sourceCore = strip(raw);
    const start = a + raw.indexOf(sourceCore);
    const unitCore = { start, end: start + offsets(sourceCore).length };
    const nextTarget = result.target;
    const replaceLen = offsets(result.written).length;
    const machineSplice: Splice = {
      start: scalarOffset(at), oldEnd: scalarOffset(over?.[1] ?? at), newEnd: scalarOffset(at + replaceLen),
    };
    const splices: DraftEditSplices | undefined = staged ? undefined : { target: [machineSplice] };
    const nextDraft: Draft = { ...workingDraft, target: nextTarget, alignments: null };
    project(nextDraft, session, result.step, projection(workingDraft).restoredProtection);
    const delivery = references && receiptAt(nextDraft, unitCore.start);
    // What the user changed since the last write gets its own undo step, so undoing that edit keeps the later units.
    if (editedSince) plan.edited = true;
    plan.source = nextDraft.source;
    if (!staged) plan.expectedTarget = nextTarget;
    plan.received += 1;
    deliveredCount += 1;
    handledCount += 1;
    // Text added or a translation removed while the stream was open still waits.
    const done = !result.step.info.pending;
    const activeReceipt = staged ? staged.tmReceipt : curState.tmReceipt;
    const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = nextDraftRevisions(curState, nextDraft);
    const segmentRecord: PromptReferenceRecord | null = delivery && references ? {
      scope: 'segment',
      segmentIndex: delivery.index,
      entryKind: 'batch_segment',
      translationKind: kind,
      sourceText: sourceCore,
      targetText: segText.replace(/^ /, ''),
      sourceRevision: nextSourceRevision,
      targetRevision: nextTargetRevision,
      references,
      requestId: requestId || null,
    } : null;
    // One response can cover several source paragraphs or a fraction of
    // one. Its kind is not a measure of the number of upstream calls.
    const receipt = plan.tmBasis && activeReceipt
      ? { ...activeReceipt, modelCalls: null, retranslated: plan.received } : undefined;
    // The staged unit snapshot is the resume cursor. A truncated stream
    // must never replace the user's entire translation with its first page.
    let undoSerial: number | null = null;
    if (staged) {
      staged.draft = nextDraft;
      staged.tmReceipt = receipt;
      if (segmentRecord && delivery) (staged.segmentPromptReferences ??= {})[delivery.receipt] = segmentRecord;
    }
    if (!staged || done) {
      const extra = staged?.segmentPromptReferences ?? (segmentRecord && delivery ? { [delivery.receipt]: segmentRecord } : null);
      plan.staged = undefined;
      plan.expectedTarget = nextTarget;
      undoSerial = host.commit({
        draft: nextDraft,
        ...(splices ? { splices } : {}),
        remember,
        notice: isTranslated(nextDraft) ? 'sem:translateRunDone' : null,
        extraPatch: () => ({
          ...(staged?.structure ? { structure: staged.structure } : {}),
          ...(receipt ? { tmReceipt: receipt } : {}),
          ...(extra ? { segmentPromptReferences: { ...host.getState().segmentPromptReferences, ...extra } } : {}),
        }),
      });
      stampPlan(plan, host.getState(), nextDraft);
    }
    if (!staged || done) plan.delivery?.arrived();
    if (undoSerial !== null) plan.serials.push(undoSerial);
    if (live()) {
      if (host.rt.inflight?.key === item.key) host.rt.inflight = { key: item.key, attempt: 1 };
      const total = done ? plan.received : Math.max(host.getState().run.progress?.total ?? 0, plan.received + 1);
      host.dispatchRun({ type: 'progress', done: plan.received, total });
    }
    return true;
  };
  const priorCalls = (plan.staged?.tmReceipt ?? host.getState().tmReceipt)?.modelCalls;
  try {
    plan.delivery = host.rt.translationNumber.take(plan.staged?.base ?? sentDraft, epoch, !!plan.staged);
    const result = await translateDocument(host.streamPost, body, signal, {
      usage: calls => {
        if (!live() || !plan.tmBasis || priorCalls == null || host.rt.translateRun !== plan) return;
        const receipt = plan.staged ? plan.staged.tmReceipt : host.getState().tmReceipt;
        if (!receipt) return;
        const tmReceipt = { ...receipt, modelCalls: priorCalls + calls };
        if (plan.staged) plan.staged.tmReceipt = tmReceipt;
        else host.setState({ tmReceipt });
      },
      start: event => {
        if (live()) {
          host.dispatchRun({ type: 'progress', done: plan.received, total: Math.max(host.getState().run.progress?.total ?? 0, plan.received + event.remaining) });
        }
      },
      unit: unit => {
        if (!live() || stoppedToAsk()) return false;
        if (plan.staged && !runCanWrite(host, plan, host.getState().draft)) {
          targetChanged();
          return false;
        }
        if (deliveredCount > 0 && host.getState().run.phase === 'paused') return 'pause';
        // A staged replacement still shows the original. Its first draft
        // goes above it. Later offsets exist only in the staged document.
        if (plan.staged) {
          if (!plan.staged.draft.target) liveDraft = draftSlot(host, 0);
          return;
        }
        const typed = host.getState().draft;
        const place = query<{ at: number } | null>(session, { op: 'preview', range: [unit.start, unit.end] });
        if (!place && sourceEdited(typed)) {
          skipped = true;
          return 'pause';
        }
        if (place) liveDraft = draftSlot(host, place.at);
      },
      draft: text => { if (live()) liveDraft?.write(text); },
      segment: async (segment, start) => {
        liveDraft?.clear();
        liveDraft = null;
        if (!live()) return false;
        await composed(host, live);
        if (!live() || stoppedToAsk()) return false;
        const curState = host.getState();
        const latest = curState.draft;
        if (host.rt.translateRun !== plan) return false;
        const writable = runCanWrite(host, plan, latest);
        if (!writable || !commitSegment(segment.start, segment.end, segment.text, segment.kind, segment.prompt_references, start.request_id)) {
          // A model result owns its reported span only. Never match a
          // partly edited reply by line count or attach its evidence there.
          if (sourceEdited(latest)) skipped = true;
          else if (!plan.staged && latest.source === sentDraft.source && directionOf(latest) === plan.direction
              && !projection(latest).info.pending) {
            plan.edited = true;
            plan.expectedTarget = latest.target;
            stampPlan(plan, host.getState(), latest);
            handledCount += 1;
          } else {
            targetChanged();
            return false;
          }
        }
        if (!live()) return false;
        return host.getState().run.phase === 'paused' ? 'pause' : true;
      },
    }, plan.delivery);
    if (!live() || stoppedByTargetChange) return;
    host.onPoolRefresh();
    if (stoppedToAsk()) return;
    const remaining = projection(working()).info.resumable;
    if (!remaining && plan.staged) return targetChanged();
    if (handledCount > 0 && !remaining) {
      finishDone();
      return;
    }
    if (!result.ok) {
      host.failRun({ type: 'failed', key: item.key, ...inOrder(runFailure(result.response, result.body)), now: host.clock.now() });
      return;
    }
    if (remaining && handledCount === 0 && skipped) {
      fail('translateSourceChanged');
      host.commit({ semantic: x => x, notice: 'sem:translateSourceChanged', remember: false });
      return;
    }
    if (remaining && !handledCount) return fail('document_incomplete');
    if (!remaining) {
      finishDone();
      return;
    }
    host.rt.inflight = null;
    host.dispatchRun({ type: 'requeue', key: item.key });
  } catch (cause) {
    if (!live() || stoppedByTargetChange) return;
    if (deliveredCount > 0) host.onPoolRefresh();
    if (stoppedToAsk()) return;
    if (!plan.staged && handledCount > 0 && !projection(host.getState().draft).info.resumable) {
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

function emptyTranslation(draft: Draft, staged = false, group?: HistoryGroup): Draft {
  const blank = { ...draft, target: '', alignments: null };
  const live = projection(draft).session;
  const session = staged ? live.fork() : live;
  try {
    groupWrites(session, group);
    project(blank, session, query<ManuscriptStep>(session, { op: 'replace_target', target: '', units: [] }));
    return blank;
  } catch (error) {
    if (staged) session.free();
    throw error;
  }
}

/**
 * Translates the whole source segment by segment, replacing the current translation as one undo step. That translation
 * stays in the box until the complete replacement is ready, including across pauses and retries.
 */
export async function replaceTranslationByRun(host: WorkbenchHost): Promise<void> {
  const state = host.getState();
  const { draft } = state;
  if (state.tmPreparing || isRunActive(state.run, state.pairTranslating) || !hasSourceContent(draft)) return;
  const tmEntries = host.currentTmEntries();
  host.discardInFlight();
  host.setState({ notice: null, error: null, tmReceipt: null });
  if (tmEntries.length > 0 && segmentParagraphs(draft.source).length > 1
    && await startIncrementalTmTranslateRun(host, draft, tmEntries, true)) return;
  const group: HistoryGroup = {};
  const blank = emptyTranslation(draft, true, group);
  try {
    const built = buildTranslatePlan(host, blank, group);
    if (!built) return;
    const baseStats = projection(draft).stats;
    built.plan.staged = {
      session: projection(blank).session, draft: blank, base: draft,
      baseSourceRevision: state.sourceRevision, baseTargetRevision: state.targetRevision,
      baseSourceUtf16: baseStats.source_utf16, baseTargetUtf16: baseStats.target_utf16,
    };
    built.plan.expectedTarget = draft.target;
    stampPlan(built.plan, state, draft);
    installPlan(host, built.plan);
    beginTranslateBatch(host, built);
  } finally {
    if (host.rt.translateRun?.staged?.draft !== blank) {
      group.end?.();
      releaseSession(blank);
    }
  }
}

export async function startTranslateRun(host: WorkbenchHost): Promise<void> {
  const state = host.getState();
  if (state.tmPreparing || isRunActive(state.run, state.pairTranslating)) return;
  const d = state.draft;
  if (!hasSourceContent(d)) return;
  const tmEntries = host.currentTmEntries();
  if (tmEntries.length > 0 && projection(d).info.count > 1) {
    const handled = await startIncrementalTmTranslateRun(host, d, tmEntries, false);
    if (handled) return;
  }

  host.endTyping();
  const built = buildTranslatePlan(host, host.getState().draft);
  if (!built) return;
  installPlan(host, built.plan);
  try {
    const serial = host.commit({
      ...(built.plan.kind === 'blank' && d.target ? { draft: emptyTranslation(d, false, built.plan.group) } : {}),
      remember: true, notice: null, extraPatch: () => ({ tmReceipt: null }),
    });
    stampPlan(built.plan, host.getState());
    if (serial !== null) built.plan.serials.push(serial);
    beginTranslateBatch(host, built);
  } catch (error) {
    built.plan.group.end?.();
    throw error;
  }
}

async function startIncrementalTmTranslateRun(
  host: WorkbenchHost,
  startDraft: Draft,
  tmEntries: readonly TmEntry[],
  replaceAll: boolean,
): Promise<boolean> {
  host.rt.tmPrepareAbort?.abort();
  const abort = new AbortController();
  host.rt.tmPrepareAbort = abort;
  host.rt.tmPrepareReplaceDraft = replaceAll ? startDraft : null;
  const prepGen = ++host.rt.tmPrepareGeneration;
  const epoch = host.rt.documentEpoch;
  const live = () =>
    !host.rt.disposed
    && !abort.signal.aborted
    && host.rt.tmPrepareGeneration === prepGen
    && host.rt.documentEpoch === epoch
    && host.getState().draft === startDraft;
  let preview: Draft | undefined;
  const group: HistoryGroup = {};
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

    host.endTyping();
    if (replaceAll) preview = emptyTranslation(startDraft, true, group);
    const base = preview ?? startDraft;
    const slots = memorySlots(base);
    const candidates: CandidateUnit[] = slots.flatMap(({ index, aligned, sourceText, targetSpan }) =>
      aligned && !targetSpan ? [{
        segmentIndex: index, sourceText,
        prevSource: slots[index - 1]?.sourceText ?? null,
        nextSource: slots[index + 1]?.sourceText ?? null,
      }] : []);

    if (candidates.length === 0) return false;

    let referenced = 0;
    let staleOrUnknown = 0;
    const reusedUnits: (CandidateUnit & { targetText: string })[] = [];

    const matches = matchTmBatch(tmEntries, candidates, directionOf(startDraft), { ...basis, limit: 1 });
    for (const [i, unit] of candidates.entries()) {
      const top = matches[i]![0] ?? null;
      if (
        basis.currentTermsDbRevision !== null
        && top !== null
        && top.matchKind === TM_MATCH_CONTEXT_EXACT
        && top.freshness === TM_FRESHNESS_VERIFIED
        && segmentParagraphs(top.entry.target_text).length === 1
        && scalarLength(unit.sourceText) <= SEGMENT_LIMIT
        && scalarLength(top.entry.target_text) <= SEGMENT_LIMIT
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

    const curStructure = host.getState().structure;
    let structureCheckStatus: TmRunReceipt['structureCheckStatus'] = 'skipped';
    const demotedSet = new Set<number>();
    const mergedStructureResults: StructureState['results'] = { ...curStructure.results };
    let structureChecks = curStructure.checks;
    let structurePhase = curStructure.phase;
    let structureError = curStructure.error;

    if (reusedUnits.length > 0) {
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
        for (const unit of reusedUnits) demotedSet.add(unit.segmentIndex);
      } else {
        const trimCore = (value: string) => {
          const list = Array.from(value);
          const [cs, ce] = core(list, 0, list.length);
          return list.slice(cs, ce).join('');
        };
        const checkItems: { id: string; key: string; source: string; target: string; segmentIndex?: number }[] = [];
        for (const unit of reusedUnits) {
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
          for (const unit of reusedUnits) {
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

    // No provisional write may reach the live session while the checks
    // can still be cancelled or overtaken by another edit.
    if (!live()) return true;
    const filled = reusedUnits.length
      ? adopt(base, reusedUnits.map(unit => ({ slot: slots[unit.segmentIndex]!, text: unit.targetText })), group)
      : null;
    if (reusedUnits.length && !filled) {
      host.setState({ notice: 'sem:segmentApart' });
      return true;
    }
    const updatedDraft = filled?.draft ?? base;
    // A replacement starts from a different (empty) target. Its offsets
    // cannot describe an edit of the previous translation.
    const splices = filled && !replaceAll ? { target: filled.splices } : undefined;

    const demotedSegmentIndices = [...demotedSet].sort((a, b) => a - b);
    const tmReceipt: TmRunReceipt = {
      reused: reusedUnits.length,
      referenced,
      staleOrUnknown,
      retranslated: 0,
      demotedByStructureCheck: demotedSegmentIndices.length,
      demotedSegmentIndices,
      modelCalls: 0,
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
      && reusedUnits.length > 0,
    );
    const buildReusedPromptRefs = (srcRev: number, tgtRev: number): Record<string, PromptReferenceRecord> => {
      const out: Record<string, PromptReferenceRecord> = {};
      const slots = memorySlots(updatedDraft);
      for (const unit of reusedUnits) {
        const key = slots[unit.segmentIndex]?.receipt;
        if (!key) continue;
        out[key] = {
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

    const built = buildTranslatePlan(host, updatedDraft, group);
    if (!built) {
      const { sourceRevision, targetRevision } = nextDraftRevisions(curStateAfterCheck, updatedDraft);
      host.commit({
        draft: updatedDraft,
        splices,
        remember: true,
        notice: isTranslated(updatedDraft) ? 'sem:translateRunDone' : null,
        extraPatch: () => ({
          structure: nextStructure,
          tmReceipt,
          run: initialRun() as RunState,
          ...(recordTmPromptRefs ? {
            segmentPromptReferences: {
              ...host.getState().segmentPromptReferences,
              ...buildReusedPromptRefs(sourceRevision, targetRevision),
            },
          } : {}),
        }),
      });
      return true;
    }

    built.plan.tmBasis = basis;
    if (replaceAll && updatedDraft !== startDraft) {
      const { sourceRevision: stagedSourceRevision, targetRevision: stagedTargetRevision } = nextDraftRevisions(
        curStateAfterCheck,
        updatedDraft,
      );
      const baseStats = projection(startDraft).stats;
      built.plan.staged = {
        session: projection(updatedDraft).session,
        draft: updatedDraft,
        structure: nextStructure,
        tmReceipt,
        base: startDraft,
        baseSourceRevision: curStateAfterCheck.sourceRevision,
        baseTargetRevision: curStateAfterCheck.targetRevision,
        baseSourceUtf16: baseStats.source_utf16,
        baseTargetUtf16: baseStats.target_utf16,
        ...(recordTmPromptRefs ? {
          segmentPromptReferences: buildReusedPromptRefs(stagedSourceRevision, stagedTargetRevision),
        } : {}),
      };
      built.plan.expectedTarget = startDraft.target;
      stampPlan(built.plan, curStateAfterCheck, startDraft);
      installPlan(host, built.plan);
      beginTranslateBatch(host, built);
      return true;
    }
    installPlan(host, built.plan);
    let serial: number | null;
    if (built.plan.kind === 'blank') {
      serial = host.commit({
        draft: updatedDraft.target ? emptyTranslation(updatedDraft, false, group) : updatedDraft,
        remember: true,
        notice: null,
        extraPatch: () => ({ structure: nextStructure, tmReceipt }),
      });
    } else {
      const committedDraft = updatedDraft !== startDraft ? updatedDraft : undefined;
      const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = committedDraft
        ? nextDraftRevisions(curStateAfterCheck, committedDraft)
        : { sourceRevision: curStateAfterCheck.sourceRevision, targetRevision: curStateAfterCheck.targetRevision };
      serial = host.commit({
        draft: committedDraft,
        splices,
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
    stampPlan(built.plan, host.getState());
    if (serial !== null) built.plan.serials.push(serial);
    beginTranslateBatch(host, built);
    return true;
  } finally {
    if (host.rt.translateRun?.group !== group || !isRunActive(host.getState().run)) group.end?.();
    const staged = host.rt.translateRun?.staged;
    if (preview && summary(preview)?.session !== summary(host.getState().draft)?.session
      && summary(preview)?.session !== staged?.session) releaseSession(preview);
    if (host.rt.tmPrepareAbort === abort) host.rt.tmPrepareAbort = null;
    if (!host.rt.disposed && host.rt.tmPrepareGeneration === prepGen && host.getState().tmPreparing) {
      host.setState({ tmPreparing: false });
    }
  }
}

/** The question belongs to the displayed draft. Its reply belongs to the dispatched occurrence. */
export async function translatePair(host: WorkbenchHost, viewOrIndex: PairView | TranslationPart | number, d = host.getState().draft): Promise<void> {
  const state = host.getState();
  if (host.rt.disposed || state.tmPreparing || state.translating || isRunActive(state.run, state.pairTranslating)) return;
  const view = typeof viewOrIndex === 'number'
    ? host.viewsFor().items.find(v => v.pair.index === viewOrIndex)
    : viewOrIndex;
  const part = view && translationPart(view);
  if (!part) return;
  const { sourceSpan: source, targetSpan: region, index } = part;
  if (!source.text.trim() || source.end - source.start > SEGMENT_LIMIT) return;
  const epoch = host.rt.documentEpoch;
  const range = { start: source.start, end: source.end };
  if (directionOf(state.draft) !== directionOf(d) || !sameOwnershipForPairing(state.draft, d)) {
    host.commit({ semantic: x => x, notice: 'sem:segmentChanged', remember: false });
    return;
  }
  if (!canTranslatePart(d, part)) {
    host.commit({ semantic: x => x, notice: 'sem:segmentApart', remember: false });
    return;
  }
  const abort = new AbortController();
  host.endTyping();
  const session = host.session;
  const planned = planOf(state.draft);
  session.mark([[range.start, range.end]], region ? [region.start, region.end] : null);
  const pair = {
    abort: () => abort.abort(),
    current(draft: Draft) {
      return summary(draft)?.session === session && !!session.request({ op: 'preview', range: [range.start, range.end] });
    },
  };
  host.rt.pairRequest = pair;
  host.setState({ pairTranslating: index, tmReceipt: null });
  const gone = () => host.rt.disposed || host.rt.documentEpoch !== epoch || abort.signal.aborted;
  try {
    const blocked = await documentBlocker(host, d.source);
    if (gone()) return;
    if (blocked) {
      host.commit({ semantic: x => x, notice: `t:${blocked}`, remember: false });
      return;
    }
    // Keep each occurrence's actual correction and evidence. Review windows
    // can merge several replies or put a moved unit in an unsendable block.
    const body = documentBody(host, {
      draft: d,
      to: directionOf(d),
      scope: [range],
      done: planned.done.filter(row => row.end <= range.start || row.start >= range.end),
      drafts: false,
    });
    if (gone()) return;
    const [key] = translationKeys(d, [part]);
    const retry = host.rt.translationNumber.pair(key ? directionOf(d) + '.' + key : null, !!part.targetSpan);
    const result = await translateDocument(host.streamPost, body, abort.signal, {}, retry);
    if (!host.rt.disposed) host.onPoolRefresh();
    if (gone()) return;
    const segment = result.ok ? result.segment : null;
    if (!result.ok || !segment) {
      const failure = result.ok ? null : result.body;
      const reason = typeof failure?.reason === 'string' ? failure.reason : 'fallback';
      const detail = typeof failure?.detail === 'string' && failure.detail ? `@${failure.detail}` : '';
      const id = typeof failure?.request_id === 'string' && failure.request_id ? `#${failure.request_id}` : '';
      host.commit({ semantic: x => x, notice: `t:${reason}${detail}${id}`, remember: false });
      return;
    }
    await composed(host, () => !gone());
    if (gone()) return;
    const curState = host.getState();
    const latest = curState.draft;
    const kind = translationKind(segment.kind);
    const references = promptReferencesOn(curState) ? resolvePromptReferences(segment.prompt_references, kind) : null;
    // Without the space Core puts before a continuation: it is written only where nothing else separates the two.
    const said = segment.text.replace(/^ /, '');
    if (segment.core_start !== range.start || segment.core_end !== range.end || !said.trim()) {
      host.commit({ semantic: x => x, notice: 'sem:segmentApart', remember: false });
      return;
    }
    host.endTyping();
    const fill = land(session, latest.target, d.source, range.start, range.end,
      segment.text, refsFrom(references?.items, directionOf(d)));
    if (!fill) {
      host.commit({ semantic: x => x, notice: 'sem:segmentChanged', remember: false });
      return;
    }
    retry.finish();
    host.rt.pairRequest = null;
    const nextDraft = { ...latest, target: fill.target, alignments: null };
    project(nextDraft, session, fill.step, projection(latest).restoredProtection);
    const start = scalarOffset(fill.at);
    const oldEnd = scalarOffset(fill.over?.[1] ?? start);
    const newEnd = scalarOffset(start + offsets(fill.written).length);
    const delivery = references && receiptAt(nextDraft, fill.source[0]);
    const record: PromptReferenceRecord | null = references && delivery ? {
      scope: 'segment',
      segmentIndex: delivery.index,
      entryKind: 'pair',
      translationKind: kind,
      sourceText: source.text,
      targetText: said,
      ...nextDraftRevisions(curState, nextDraft),
      references,
      requestId: result.start.request_id || null,
    } : null;
    host.commit({
      draft: nextDraft,
      splices: { target: [{ start, oldEnd, newEnd }] },
      notice: projection(nextDraft).deliveryCheck ? null : region ? 'sem:retranslated' : 'sem:translated',
      ...(record && delivery ? {
        extraPatch: () => ({
          segmentPromptReferences: { ...curState.segmentPromptReferences, [delivery.receipt]: record },
        }),
      } : {}),
    });
  } catch (cause) {
    if (!gone()) {
      host.commit({ semantic: x => x, notice: cause instanceof NetworkError ? 't:networkFailed' : 't:fallback', remember: false });
    }
  } finally {
    if (host.rt.pairRequest === pair) host.rt.pairRequest = null;
    if (!host.rt.disposed && host.rt.documentEpoch === epoch) {
      host.setState({ pairTranslating: null });
    }
  }
}
