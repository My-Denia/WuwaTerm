// Segmented translation planning, incremental TM auto-reuse (ADR 0023),
// and per-pair translation for WorkbenchController. Zero React imports.
import {
  createEstablishedRenderingAccumulator,
  extractDocumentAnchor,
  extractDocumentAnchorBase,
  extractSectionPath,
  finalizeDocumentAnchor,
  type DocumentAnchorRenderingAuthority,
  type DocumentAnchorRenderingPayload,
  type EstablishedRenderingPromptRef,
  type EstablishedRenderingSegment,
} from './document-anchor.ts';
import { CAPABILITY_TRANSLATION_STREAM } from './knowledge-inspect.js';
import { CAPABILITY_PROMPT_REFERENCES } from './knowledge-query.js';
import { contentHash, isLong, sameAlignments, segmentInputs } from './long-review.ts';
import { remapForSplice, remapForTargetFill, validAlignments, type AlignmentRemap } from './manuscript.js';
import { SEGMENT_LIMIT, alignmentsLeaveGaps, core, paragraphRanges, segmentText } from './segmentation.ts';
import { contextBefore, fitRequestBody, initialRun, selectPrecedents } from './semantic-run.js';
import { semanticSegmentViews } from './semantic-state.js';
import { CAPABILITY_STRUCTURE_CHECK, STRUCTURE_LIMITS, structureCheckBatches } from './structure-check.js';
import { runStructureChecksLocalFirst } from './structure-check-runner.ts';
import type { StructureState } from './structure-layer.ts';
import { TextKernelUnavailableError } from './structure-worker-client.ts';
import { selectUserGlossaryReferences } from './termbase.ts';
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
  selectTmFewShotReferences,
  type TmEntry,
  type TmSimilarIndex,
} from './translation-memory.ts';
import { scalarOffset } from './workbench-model.ts';
import type {
  Draft, DraftEditSplices, PairView, PromptReferenceItem, PromptReferenceRecord, RunItem, RunState,
  SegmentInput, SemanticState, SessionBasis, Span, Splice, TmRunReceipt,
} from './workbench-model.ts';
import { remapUntouchedMachineTargetParagraphs } from './workbench-segment-filter.ts';
import { remapParagraphProtection } from './workbench-protection.ts';
import {
  alignmentNotice,
  chars,
  emptyPromptReferencesData,
  isRunActive,
  nextDraftRevisions,
  resolvePromptReferences,
  slice,
  translationRequestFlags,
  type TranslateRunPlan,
  type TranslateRunStep,
  type WorkbenchHost,
  type WorkbenchSnapshot,
} from './workbench-store.ts';
import { NetworkError, runFailure, thrownCode } from './workbench-transport.ts';
import { draftSlot, translateOverStream } from './translation-stream.ts';
import { directionOf } from './direction.js';

function resumablePartialPrefix(d: Draft) {
  if (d.alignments !== null || !d.source.trim() || !d.target.trim()) return null;
  if (!isLong(d) || segmentText(d.source).length < 2) return null;
  const sc = chars(d.source);
  const tc = chars(d.target);
  const sParas = paragraphRanges(sc);
  const tParas = paragraphRanges(tc);
  if (!(1 <= tParas.length && tParas.length < sParas.length)) return null;
  const prefixCount = tParas.length;
  const tailStart = sParas[prefixCount][0];
  const tailText = slice(sc, tailStart, sc.length);
  const [sPrevCs, sPrevCe] = core(sc, sParas[prefixCount - 1][0], sParas[prefixCount - 1][1]);
  const [tLastCs, tLastCe] = core(tc, tParas[prefixCount - 1][0], tParas[prefixCount - 1][1]);
  const sep = slice(sc, sPrevCe, tailStart) || '\n\n';
  const existingTrail = slice(tc, tLastCe, tc.length);
  const base = existingTrail === sep ? d.target : slice(tc, 0, tLastCe);
  const appendPrefix = existingTrail === sep ? '' : sep;
  const tailSegments = segmentText(tailText);
  if (!tailSegments.length) return null;
  return {
    base,
    appendPrefix,
    tailStart,
    tailSegments,
    initialBefore: {
      source: chars(slice(sc, sPrevCs, sPrevCe)).slice(-400).join(''),
      target: chars(slice(tc, tLastCs, tLastCe)).slice(-400).join(''),
    },
  };
}

export function buildTranslatePlan(
  host: WorkbenchHost,
  d: Draft,
  semanticState: SemanticState = host.getState().semantic,
  basis: SessionBasis = host.getState().basis,
): { plan: TranslateRunPlan; items: { key: string; index: number }[] } | null {
  if (!d.source.trim()) return null;
  if (!d.target.trim()) {
    const segments = segmentText(d.source);
    if (!segments.length) return null;
    const steps: TranslateRunStep[] = segments.map(segment => ({ kind: 'blank', segment }));
    return {
      plan: {
        kind: 'blank',
        source: d.source,
        direction: directionOf(d),
        steps,
        pieces: [],
        base: '',
        expectedTarget: '',
        appendPrefix: '',
        tailStart: 0,
        initialBefore: null,
      },
      items: steps.map((_, index) => ({ key: `tr#${index}`, index })),
    };
  }
  const hasExplicitAlignments = d.alignments !== null && d.alignments.length > 0;
  if (hasExplicitAlignments) {
    const views = semanticSegmentViews(d, semanticState, basis, host.reviewFeatures()) as { items: PairView[] };
    const untranslated = views.items.filter(
      v => v.pair.status === 'untranslated' && !!v.sCore.trim() && chars(v.sCore).length <= SEGMENT_LIMIT,
    );
    if (untranslated.length > 0) {
      const steps: TranslateRunStep[] = untranslated.map(v => ({
        kind: 'pair',
        sourceCoreStart: v.pair.source.core_start,
        sourceCoreEnd: v.pair.source.core_end,
      }));
      return {
        plan: {
          kind: 'untranslated_pairs',
          source: d.source,
          direction: directionOf(d),
          steps,
          pieces: [],
          base: d.target,
          expectedTarget: d.target,
          appendPrefix: '',
          tailStart: 0,
          initialBefore: null,
        },
        items: steps.map((s, index) => ({
          key: `trp#${s.kind === 'pair' ? s.sourceCoreStart : index}:${index}`,
          index,
        })),
      };
    }
  }
  const partial = resumablePartialPrefix(d);
  if (!partial) return null;
  const steps: TranslateRunStep[] = partial.tailSegments.map(segment => ({ kind: 'partial_tail', segment }));
  return {
    plan: {
      kind: 'partial_prefix',
      source: d.source,
      direction: directionOf(d),
      steps,
      pieces: [],
      base: partial.base,
      expectedTarget: d.target,
      appendPrefix: partial.appendPrefix,
      tailStart: partial.tailStart,
      initialBefore: partial.initialBefore,
    },
    items: steps.map((_, index) => ({ key: `trpfx#${index}`, index })),
  };
}

/**
 * Whether the run in memory can go on where it paused or stopped: the draft is still the one it was writing. The same
 * test `sendTranslate` makes before each segment.
 */
export function canResumeTranslateRun(host: WorkbenchHost): boolean {
  const { run, draft } = host.getState();
  const plan = host.rt.translateRun;
  return run.kind === 'translate' && (run.phase === 'paused' || run.phase === 'stopped')
    && run.items.some(item => item.status === 'queued' || item.status === 'sending')
    && !!plan && draft.source === plan.source && directionOf(draft) === plan.direction && draft.target === plan.expectedTarget;
}

/** The plan of the translation run in memory, when it was writing the translation of this source. */
const paragraphCount = (text: string) => paragraphRanges(chars(text)).length;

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
  return runPlanFor(host, d)?.expectedTarget === d.target && run.items.every(item => item.status === 'done');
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
): 'known' | 'guess' | null {
  if (!d.source.trim() || !d.target.trim()) return null;
  // A quick result left over from another source is not the start of this one.
  if (last && last.text === d.target && last.source !== d.source) return null;
  if (holdsFinishedTranslation(host, d) || !buildTranslatePlan(host, d, semanticState, basis)) return null;
  if (d.alignments !== null) return 'known';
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
  return plan.steps.flatMap((step, index) => {
    if (plan.pieces[index] !== undefined) return [];
    if (step.kind === 'pair') return [{ start: step.sourceCoreStart, end: step.sourceCoreEnd }];
    const offset = step.kind === 'partial_tail' ? plan.tailStart : 0;
    return [{ start: offset + step.segment.core_start, end: offset + step.segment.core_end }];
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

function promptRefsForSegment(
  host: WorkbenchHost,
  segmentPromptReferences: Record<number, PromptReferenceRecord>,
  segmentIndex: number,
  sourceText: string,
  direction: 'en' | 'zh',
  stagedPromptReferences?: Record<number, PromptReferenceRecord>,
): readonly PromptReferenceItem[] | null {
  const staged = stagedPromptReferences?.[segmentIndex];
  if (staged && staged.sourceText === sourceText && staged.references?.items.length) {
    return staged.references.items;
  }
  const recorded = segmentPromptReferences[segmentIndex];
  if (recorded && recorded.sourceText === sourceText && recorded.references?.items.length) {
    return recorded.references.items;
  }
  const baseline = host.getTranslationBaseline(direction, sourceText);
  if (baseline?.promptReferences?.length) {
    return baseline.promptReferences;
  }
  return null;
}

function sameExplicitRenderings(
  a: readonly DocumentAnchorRenderingPayload[],
  b: readonly DocumentAnchorRenderingPayload[],
): boolean {
  if (a === b) return true;
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (
      a[i]!.source !== b[i]!.source
      || a[i]!.target !== b[i]!.target
      || (a[i]!.authority ?? 'human') !== (b[i]!.authority ?? 'human')
    ) return false;
  }
  return true;
}

function samePromptRefs(
  a: readonly PromptReferenceItem[] | readonly EstablishedRenderingPromptRef[] | null | undefined,
  b: readonly EstablishedRenderingPromptRef[] | null | undefined,
): boolean {
  if (a === b) return true;
  const aLen = a?.length ?? 0;
  const bLen = b?.length ?? 0;
  if (aLen === 0 && bLen === 0) return true;
  if (!a || !b || aLen !== bLen) return false;
  for (let i = 0; i < aLen; i += 1) {
    const x = a[i]!;
    const y = b[i]!;
    if (x.kind !== y.kind || x.source !== y.source || x.zh !== y.zh || x.en !== y.en) return false;
  }
  return true;
}

/**
 * Incrementally maintains the document-level established-rendering accumulator across
 * sequential translation steps, reusing the verified prefix and rebuilding whenever an
 * earlier segment, prompt reference, or explicit choice changes.
 */
async function projectIncrementalEstablishedRenderings(
  host: WorkbenchHost,
  options: {
    direction: 'en' | 'zh';
    explicit?: readonly DocumentAnchorRenderingPayload[];
    segments: readonly EstablishedRenderingSegment[];
    currentSource: string;
    longDocLedger?: boolean;
    maxTotalScalars?: number;
    signal?: AbortSignal;
  },
): Promise<DocumentAnchorRenderingPayload[]> {
  const explicit = options.explicit ?? [];
  const segments = options.segments;
  if (explicit.length === 0 && segments.length === 0) return [];
  if (options.signal?.aborted || host.rt.disposed) return [];

  const startEpoch = host.rt.documentEpoch;
  const startState = host.getState();
  let cache = host.rt.establishedRenderingsCache;
  let matchLen = 0;
  if (
    cache
    && cache.direction === options.direction
    && sameExplicitRenderings(cache.explicit, explicit)
    && segments.length >= cache.segments.length
  ) {
    while (matchLen < cache.segments.length) {
      const prev = cache.segments[matchLen]!;
      const curr = segments[matchLen]!;
      if (
        prev.source !== curr.source
        || prev.target !== curr.target
        || prev.authority !== (curr.authority ?? 'auto')
        || prev.baselineTarget !== (curr.baselineTarget ?? null)
        || !samePromptRefs(curr.promptReferences, prev.promptReferences)
      ) {
        break;
      }
      matchLen += 1;
    }
    if (matchLen < cache.segments.length) {
      cache = null;
    }
  } else {
    cache = null;
  }

  const reusedCache = cache;
  if (!cache) {
    cache = {
      direction: options.direction,
      explicit: explicit.map(pair => ({
        source: pair.source,
        target: pair.target,
        authority: pair.authority ?? 'human',
      })),
      segments: [],
      accumulator: createEstablishedRenderingAccumulator({
        direction: options.direction,
        explicit,
      }),
    };
    matchLen = 0;
  }

  const pendingSegments: EstablishedRenderingSegment[] = [];
  for (let i = matchLen; i < segments.length; i += 1) {
    const seg = segments[i]!;
    pendingSegments.push({
      ...seg,
      authority: seg.authority ?? 'auto',
      baselineTarget: seg.baselineTarget ?? null,
    });
  }

  let extractionSucceeded = true;
  if (pendingSegments.length > 0) {
    try {
      await cache.accumulator.addSegments(pendingSegments, options.signal);
    } catch (error) {
      if (
        options.signal?.aborted
        || (error instanceof TextKernelUnavailableError && error.reason === 'aborted')
      ) {
        return [];
      }
      // Established renderings are optional read-only prompt background: if the local
      // WASM kernel fails temporarily, degrade to explicit / already-cached pairs
      // without blocking translation or marking unextracted segments as cached.
      extractionSucceeded = false;
    }
    if (options.signal?.aborted || host.rt.disposed || host.rt.documentEpoch !== startEpoch) {
      return [];
    }
  }

  const liveState = host.getState();
  const cacheStillValid =
    !host.rt.disposed
    && host.rt.documentEpoch === startEpoch
    && liveState.draft === startState.draft
    && liveState.segmentPromptReferences === startState.segmentPromptReferences
    && (reusedCache === null || host.rt.establishedRenderingsCache === reusedCache);

  if (extractionSucceeded) {
    for (const seg of pendingSegments) {
      cache.segments.push({
        source: seg.source,
        target: seg.target,
        authority: seg.authority ?? 'auto',
        baselineTarget: seg.baselineTarget ?? null,
        promptReferences: seg.promptReferences ? [...seg.promptReferences] : null,
      });
    }
    if (cacheStillValid) {
      host.rt.establishedRenderingsCache = cache;
    }
  }

  return cache.accumulator.project({
    currentSource: options.currentSource,
    longDocLedger: options.longDocLedger === true,
    ...(options.maxTotalScalars !== undefined ? { maxTotalScalars: options.maxTotalScalars } : {}),
  });
}

function cachedBlankDocSegments(plan: TranslateRunPlan, sc: string[]): string[] {
  if (plan.cachedBlankSegments) return plan.cachedBlankSegments;
  const docSegments = plan.steps.map(s => (s.kind === 'blank' ? slice(sc, s.segment.core_start, s.segment.core_end) : ''));
  plan.cachedBlankSegments = docSegments;
  return docSegments;
}

function cachedPartialDocSegments(plan: TranslateRunPlan, sc: string[], tailSc: string[]): {
  prefixSegments: string[];
  prefixTargetSegments: string[];
  tailSegments: string[];
} {
  if (plan.cachedPartialSegments) return plan.cachedPartialSegments;
  const prefixSegments = paragraphRanges(sc)
    .filter(([, end]) => end <= plan.tailStart)
    .map(([start, end]) => {
      const [cs, ce] = core(sc, start, end);
      return slice(sc, cs, ce);
    });
  const baseTc = chars(plan.base);
  const prefixTargetSegments = paragraphRanges(baseTc).map(([start, end]) => {
    const [cs, ce] = core(baseTc, start, end);
    return slice(baseTc, cs, ce);
  });
  const tailSegments = plan.steps.map(s => (
    s.kind === 'partial_tail' ? slice(tailSc, s.segment.core_start, s.segment.core_end) : ''
  ));
  const cached = { prefixSegments, prefixTargetSegments, tailSegments };
  plan.cachedPartialSegments = cached;
  return cached;
}

function tmConfirmedPairKey(direction: 'en' | 'zh', sourceText: string, targetText: string): string {
  return `${direction}\u0000${sourceText.trim()}\u0000${targetText.trim()}`;
}

function buildTmConfirmedPairSet(entries: readonly TmEntry[]): Set<string> {
  const out = new Set<string>();
  for (const entry of entries) {
    out.add(tmConfirmedPairKey(entry.direction, entry.source_text, entry.target_text));
  }
  return out;
}

function isTargetSpanUntouchedMachine(
  targetParagraphs: readonly { coreStart: number; coreEnd: number }[],
  coreStart: number,
  coreEnd: number,
  untouchedMachineSet: ReadonlySet<number>,
): boolean {
  if (untouchedMachineSet.size === 0 || coreEnd <= coreStart) return false;
  let hitCount = 0;
  for (let i = 0; i < targetParagraphs.length; i += 1) {
    const para = targetParagraphs[i]!;
    if (para.coreStart >= coreEnd) break;
    if (para.coreEnd > coreStart) {
      hitCount += 1;
      if (!untouchedMachineSet.has(i)) return false;
    }
  }
  return hitCount > 0;
}

function classifySegmentRenderingAuthority(
  host: WorkbenchHost,
  direction: 'en' | 'zh',
  segSource: string,
  segTarget: string,
  segIndex: number,
  tmConfirmedSet: ReadonlySet<string>,
  finishedSet: ReadonlySet<number>,
  isUntouchedMachine: boolean,
): { authority: DocumentAnchorRenderingAuthority; baselineTarget: string | null } {
  if (
    tmConfirmedSet.has(tmConfirmedPairKey(direction, segSource, segTarget))
    || finishedSet.has(segIndex)
  ) {
    return { authority: 'human', baselineTarget: null };
  }
  if (isUntouchedMachine) {
    return { authority: 'auto', baselineTarget: null };
  }
  const baseline = host.getTranslationBaseline(direction, segSource);
  if (!baseline) {
    return { authority: 'auto', baselineTarget: null };
  }
  if (baseline.origin === 'human') {
    return { authority: 'human', baselineTarget: null };
  }
  if (baseline.targetText.trim() === segTarget.trim()) {
    return { authority: 'auto', baselineTarget: null };
  }
  // Edited machine-translated segment: pass pre-edit baseline so only changed pairs become `human`.
  return { authority: 'human', baselineTarget: baseline.targetText };
}

async function collectEstablishedRenderings(
  host: WorkbenchHost,
  draft: Draft,
  semantic: SemanticState,
  currentSegmentIndex: number,
  currentCoreStart: number,
  currentSource: string,
  options: {
    segEntries?: readonly SegmentInput[];
    segmentPromptReferences?: Record<number, PromptReferenceRecord>;
    stagedPromptReferences?: Record<number, PromptReferenceRecord>;
    untouchedMachineTargetSegments?: readonly number[];
    longDocLedger?: boolean;
    maxTotalScalars?: number;
    signal?: AbortSignal;
  } = {},
): Promise<DocumentAnchorRenderingPayload[]> {
  const explicit: DocumentAnchorRenderingPayload[] = [];
  for (const item of host.precedentItems(draft, semantic)) {
    if (item.choice === 'not_a_term' || !item.rendering || item.span.end > currentCoreStart) continue;
    explicit.push({ source: item.span.text, target: item.rendering, authority: 'human' });
  }
  for (let i = Math.min(currentSegmentIndex, semantic.long.records.length) - 1; i >= 0; i -= 1) {
    const rec = semantic.long.records[i];
    if (!rec) continue;
    for (const c of rec.choices) {
      if (c.choice !== 'official_pair' || !c.candidate) continue;
      const target = directionOf(draft) === 'en' ? c.candidate.en : c.candidate.zh;
      if (c.source_span.text && target) {
        explicit.push({ source: c.source_span.text, target, authority: 'human' });
      }
    }
  }
  const completed: EstablishedRenderingSegment[] = [];
  if (options.segEntries) {
    const refsMap = options.segmentPromptReferences ?? host.getState().segmentPromptReferences;
    const untouchedSet = new Set<number>(options.untouchedMachineTargetSegments ?? host.getState().untouchedMachineTargetSegments);
    const targetParagraphs = untouchedSet.size > 0 ? segmentParagraphs(draft.target) : [];
    const tmConfirmedSet = buildTmConfirmedPairSet(host.currentTmEntries());
    const finishedSet = new Set<number>(semantic.long.progress.completed);
    for (const entry of options.segEntries) {
      if (entry.pair.index >= currentSegmentIndex) break;
      if (entry.pair.status !== 'ready') continue;
      if (!entry.sourceCore.trim() || !entry.targetCore.trim()) continue;
      const isUntouchedMachine = isTargetSpanUntouchedMachine(
        targetParagraphs,
        entry.pair.target.core_start,
        entry.pair.target.core_end,
        untouchedSet,
      );
      const { authority, baselineTarget } = classifySegmentRenderingAuthority(
        host,
        directionOf(draft),
        entry.sourceCore,
        entry.targetCore,
        entry.pair.index,
        tmConfirmedSet,
        finishedSet,
        isUntouchedMachine,
      );
      completed.push({
        source: entry.sourceCore,
        target: entry.targetCore,
        authority,
        baselineTarget,
        promptReferences: promptRefsForSegment(
          host,
          refsMap,
          entry.pair.index,
          entry.sourceCore,
          directionOf(draft),
          options.stagedPromptReferences,
        ),
      });
    }
  }
  return projectIncrementalEstablishedRenderings(host, {
    direction: directionOf(draft),
    explicit,
    segments: completed,
    currentSource,
    longDocLedger: options.longDocLedger === true,
    maxTotalScalars: options.maxTotalScalars,
    signal: options.signal,
  });
}

export async function buildUserMemoryContext(
  host: WorkbenchHost,
  options: {
    coreText: string;
    direction: 'en' | 'zh';
    docSegments?: readonly string[];
    currentSegmentIndex?: number;
    sectionPath?: readonly string[];
    establishedRenderings?: readonly DocumentAnchorRenderingPayload[];
    projectEstablishedRenderings?: (
      maxTotalScalars: number,
    ) => Promise<DocumentAnchorRenderingPayload[]> | DocumentAnchorRenderingPayload[];
    longDocLedger?: boolean;
    planBasis?: TmServiceBasis | null;
  },
): Promise<Record<string, unknown>> {
  const extra: Record<string, unknown> = {};
  const initialState = host.getState();
  const longDocLedger = options.longDocLedger === true;
  if (initialState.usePrecedents) {
    if (options.docSegments && options.currentSegmentIndex !== undefined) {
      const sectionPath = options.sectionPath ?? extractSectionPath(options.docSegments, options.currentSegmentIndex);
      const base = extractDocumentAnchorBase(options.docSegments, options.currentSegmentIndex, {
        longDocLedger,
        sectionPath,
        entityProfiles: longDocLedger ? initialState.entityProfiles : undefined,
      });
      if (base !== null) {
        const renderings = options.projectEstablishedRenderings
          ? await options.projectEstablishedRenderings(base.remainingRenderingScalars)
          : (options.establishedRenderings ?? []);
        // Re-read live preferences after awaiting WASM so revoking precedents mid-flight
        // never leaks document anchors into the outgoing request.
        if (host.getState().usePrecedents) {
          const anchor = finalizeDocumentAnchor(base, renderings, {
            longDocLedger,
            currentSource: options.docSegments[options.currentSegmentIndex] ?? options.coreText,
          });
          if (anchor !== null) extra.document_anchor = anchor;
        }
      }
    } else if (longDocLedger && initialState.entityProfiles.length > 0) {
      const anchor = extractDocumentAnchor(
        [options.coreText],
        0,
        [],
        {
          longDocLedger: true,
          entityProfiles: initialState.entityProfiles,
        },
      );
      if (anchor !== null) extra.document_anchor = anchor;
    }
  }
  // Re-read live sharing consent after any async anchor extraction so opting out
  // mid-flight never attaches personal glossary or TM entries to the POST body.
  if (!host.getState().sendUserMemoryReferences) return extra;

  const termbaseEntries = host.currentTermbaseEntries();
  if (termbaseEntries.length > 0) {
    const glossary = selectUserGlossaryReferences(termbaseEntries, options.coreText, options.direction);
    if (glossary.length > 0) extra.user_glossary_references = glossary;
  }
  const tmEntries = host.currentTmEntries();
  if (tmEntries.length > 0) {
    const basis = resolveFewShotTmBasis(host, options.planBasis);
    const similarIndex = cachedTmSimilarIndex(host, tmEntries);
    const memoryRefs = selectTmFewShotReferences(similarIndex, options.coreText, options.direction, {
      currentTermsDbRevision: basis.currentTermsDbRevision,
      currentGameVersion: basis.currentGameVersion,
    });
    if (memoryRefs.length > 0) extra.memory_references = memoryRefs;
  }
  return extra;
}

function applyLiveContextConsent(
  host: WorkbenchHost,
  contextPayload: Record<string, unknown>,
): void {
  const ctx = contextPayload.context;
  if (!ctx || typeof ctx !== 'object') return;
  const liveState = host.getState();
  const mutable = ctx as Record<string, unknown>;
  if (!liveState.sendUserMemoryReferences) {
    delete mutable.user_glossary_references;
    delete mutable.memory_references;
  }
  if (!liveState.usePrecedents) {
    delete mutable.precedents;
    delete mutable.document_anchor;
  }
}

export async function sendTranslate(host: WorkbenchHost, item: RunItem, signal: AbortSignal, generation: number, epoch: number): Promise<void> {
  const live = () => !host.rt.disposed && host.rt.runGeneration === generation && host.rt.documentEpoch === epoch && !signal.aborted;
  const inOrder = (failure: ReturnType<typeof runFailure>) => (
    ['wait', 'pause_quota'].includes((failure.classification as { action: string }).action)
      ? failure
      : { ...failure, classification: { action: 'stop' } }
  );
  const plan = host.rt.translateRun;
  const state = host.getState();
  const d = state.draft;
  if (!plan || d.source !== plan.source || directionOf(d) !== plan.direction || d.target !== plan.expectedTarget) {
    host.failRun({ type: 'failed', key: item.key, code: 'translateTargetChanged', classification: { action: 'stop' }, now: host.clock.now() });
    host.commit({ semantic: x => x, notice: 'sem:translateTargetChanged', remember: false });
    return;
  }
  const step = plan.steps[item.index];
  if (!step) {
    host.dispatchRun({ type: 'skip', key: item.key });
    return;
  }
  const sc = chars(d.source);
  const { contextOn, retrievalOn, userMemoryContextOn, longDocLedgerOn, promptRefsOn } = translationRequestFlags(state.capabilities, state.includePromptReferences);
  let coreText = '';
  let contextPayload: Record<string, unknown> = {};
  let draftAt = chars(d.target).length;
  if (step.kind === 'blank') {
    coreText = slice(sc, step.segment.core_start, step.segment.core_end);
    const prevStep = item.index > 0 ? plan.steps[item.index - 1] : null;
    const prevSeg = prevStep?.kind === 'blank' ? prevStep.segment : null;
    const previousPiece = item.index > 0 ? plan.pieces[item.index - 1] ?? '' : '';
    const before = prevSeg ? {
      source: chars(slice(sc, prevSeg.core_start, prevSeg.core_end)).slice(-400).join(''),
      target: chars(previousPiece.trim()).slice(-400).join(''),
    } : null;
    if (contextOn) {
      const userMemory = userMemoryContextOn
        ? await (() => {
            const docSegments = cachedBlankDocSegments(plan, sc);
            return buildUserMemoryContext(host, {
              coreText,
              direction: plan.direction,
              docSegments,
              currentSegmentIndex: item.index,
              projectEstablishedRenderings: state.usePrecedents && item.index > 0
                ? (maxTotalScalars) => {
                    const completed: EstablishedRenderingSegment[] = [];
                    for (let i = 0; i < item.index; i += 1) {
                      const segSource = docSegments[i] ?? '';
                      const segTarget = (plan.pieces[i] ?? '').trim();
                      if (!segSource.trim() || !segTarget) continue;
                      completed.push({
                        source: segSource,
                        target: segTarget,
                        authority: 'auto',
                        promptReferences: plan.stepPromptReferences?.[i]
                          ?? promptRefsForSegment(host, state.segmentPromptReferences, i, segSource, plan.direction),
                      });
                    }
                    return projectIncrementalEstablishedRenderings(host, {
                      direction: plan.direction,
                      segments: completed,
                      currentSource: coreText,
                      longDocLedger: longDocLedgerOn,
                      maxTotalScalars,
                      signal,
                    });
                  }
                : undefined,
              longDocLedger: longDocLedgerOn,
              planBasis: plan.tmBasis,
            });
          })()
        : {};
      if (!live()) return;
      contextPayload = {
        context: {
          ...(before ? { before } : {}),
          ...userMemory,
          ...(retrievalOn ? { retrieval_mode: 'auto' } : {}),
        },
      };
    }
  } else if (step.kind === 'partial_tail') {
    const tailSc = chars(slice(sc, plan.tailStart, sc.length));
    coreText = slice(tailSc, step.segment.core_start, step.segment.core_end);
    const prevStep = item.index > 0 ? plan.steps[item.index - 1] : null;
    const prevSeg = prevStep?.kind === 'partial_tail' ? prevStep.segment : null;
    const previousPiece = item.index > 0 ? plan.pieces[item.index - 1] ?? '' : '';
    const before = item.index === 0
      ? plan.initialBefore
      : prevSeg
        ? {
            source: chars(slice(tailSc, prevSeg.core_start, prevSeg.core_end)).slice(-400).join(''),
            target: chars(previousPiece.trim()).slice(-400).join(''),
          }
        : null;
    if (contextOn) {
      const userMemory = userMemoryContextOn
        ? await (() => {
            const { prefixSegments, prefixTargetSegments, tailSegments } = cachedPartialDocSegments(plan, sc, tailSc);
            return buildUserMemoryContext(host, {
              coreText,
              direction: plan.direction,
              docSegments: [...prefixSegments, ...tailSegments],
              currentSegmentIndex: prefixSegments.length + item.index,
              projectEstablishedRenderings: state.usePrecedents
                ? (maxTotalScalars) => {
                    const completed: EstablishedRenderingSegment[] = [];
                    const prefixPairCount = Math.min(prefixSegments.length, prefixTargetSegments.length);
                    const untouchedSet = new Set<number>(state.untouchedMachineTargetSegments);
                    const tmConfirmedSet = buildTmConfirmedPairSet(host.currentTmEntries());
                    const finishedSet = new Set<number>(state.semantic.long.progress.completed);
                    for (let i = 0; i < prefixPairCount; i += 1) {
                      const segSource = prefixSegments[i] ?? '';
                      const segTarget = prefixTargetSegments[i] ?? '';
                      if (!segSource.trim() || !segTarget.trim()) continue;
                      const { authority, baselineTarget } = classifySegmentRenderingAuthority(
                        host,
                        plan.direction,
                        segSource,
                        segTarget,
                        i,
                        tmConfirmedSet,
                        finishedSet,
                        untouchedSet.has(i),
                      );
                      completed.push({
                        source: segSource,
                        target: segTarget,
                        authority,
                        baselineTarget,
                        promptReferences: promptRefsForSegment(host, state.segmentPromptReferences, i, segSource, plan.direction),
                      });
                    }
                    for (let j = 0; j < item.index; j += 1) {
                      const segSource = tailSegments[j] ?? '';
                      const segTarget = (plan.pieces[j] ?? '').trim();
                      if (!segSource.trim() || !segTarget) continue;
                      completed.push({
                        source: segSource,
                        target: segTarget,
                        authority: 'auto',
                        promptReferences: plan.stepPromptReferences?.[j]
                          ?? promptRefsForSegment(host, state.segmentPromptReferences, prefixSegments.length + j, segSource, plan.direction),
                      });
                    }
                    return projectIncrementalEstablishedRenderings(host, {
                      direction: plan.direction,
                      segments: completed,
                      currentSource: coreText,
                      longDocLedger: longDocLedgerOn,
                      maxTotalScalars,
                      signal,
                    });
                  }
                : undefined,
              longDocLedger: longDocLedgerOn,
              planBasis: plan.tmBasis,
            });
          })()
        : {};
      if (!live()) return;
      contextPayload = {
        context: {
          ...(before ? { before } : {}),
          ...userMemory,
          ...(retrievalOn ? { retrieval_mode: 'auto' } : {}),
        },
      };
    }
  } else {
    const pairDraft = plan.staged ? plan.staged.draft : d;
    const pairViews = plan.staged
      ? (semanticSegmentViews(pairDraft, { results: state.semantic.results, long: state.semantic.long }, state.basis, host.reviewFeatures()) as { items: PairView[] }).items
      : host.viewsFor().items;
    const pairView = pairViews.find(
      v => v.pair.status === 'untranslated'
        && v.pair.source.core_start === step.sourceCoreStart
        && v.pair.source.core_end === step.sourceCoreEnd,
    );
    if (!pairView) {
      host.failRun({ type: 'failed', key: item.key, code: 'translateTargetChanged', classification: { action: 'stop' }, now: host.clock.now() });
      host.commit({ semantic: x => x, notice: 'sem:translateTargetChanged', remember: false });
      return;
    }
    coreText = pairView.sCore;
    draftAt = pairView.pair.target.end;
    if (contextOn) {
      const segEntries = segmentInputs(pairDraft).items;
      const list = segEntries.map(entry => entry.pair);
      const before = contextBefore({ pairs: list, segmentIndex: pairView.pair.index, source: pairDraft.source, target: pairDraft.target });
      const precedents = state.usePrecedents
        ? selectPrecedents({ items: host.precedentItems(pairDraft, state.semantic), source: pairDraft.source, pairs: list, segmentIndex: pairView.pair.index })
        : [];
      const userMemory = userMemoryContextOn
        ? await buildUserMemoryContext(host, {
            coreText,
            direction: plan.direction,
            docSegments: segEntries.map(entry => entry.sourceCore),
            currentSegmentIndex: pairView.pair.index,
            projectEstablishedRenderings: state.usePrecedents
              ? (maxTotalScalars) => collectEstablishedRenderings(
                  host,
                  pairDraft,
                  state.semantic,
                  pairView.pair.index,
                  pairView.pair.source.core_start,
                  coreText,
                  {
                    segEntries,
                    segmentPromptReferences: state.segmentPromptReferences,
                    stagedPromptReferences: plan.staged?.segmentPromptReferences,
                    untouchedMachineTargetSegments: plan.staged ? [] : state.untouchedMachineTargetSegments,
                    longDocLedger: longDocLedgerOn,
                    maxTotalScalars,
                    signal,
                  },
                )
              : undefined,
            longDocLedger: longDocLedgerOn,
            planBasis: plan.tmBasis,
          })
        : {};
      if (!live()) return;
      contextPayload = {
        context: {
          ...(before ? { before } : {}),
          ...(precedents.length ? { precedents } : {}),
          ...userMemory,
          ...(retrievalOn ? { retrieval_mode: 'auto' } : {}),
        },
      };
    }
  }
  if (!live()) return;
  const prePostDraft = host.getState().draft;
  const prePostStagedChanged = plan.staged !== undefined
    && !sameAlignments(prePostDraft.alignments, plan.staged.baseAlignments);
  if (
    host.rt.translateRun !== plan
    || prePostDraft.source !== plan.source
    || directionOf(prePostDraft) !== plan.direction
    || prePostDraft.target !== plan.expectedTarget
    || prePostStagedChanged
  ) {
    host.failRun({ type: 'failed', key: item.key, code: 'translateTargetChanged', classification: { action: 'stop' }, now: host.clock.now() });
    host.commit({ semantic: x => x, notice: 'sem:translateTargetChanged', remember: false });
    return;
  }
  applyLiveContextConsent(host, contextPayload);
  const streams = !!state.capabilities?.includes(CAPABILITY_TRANSLATION_STREAM);
  const fitted = fitRequestBody({
    text: coreText,
    to: plan.direction,
    ...contextPayload,
    ...(promptRefsOn ? { include_prompt_references: true } : {}),
    ...(streams ? { include_drafts: true } : {}),
  });
  if (!fitted.fits) {
    host.failRun({ type: 'failed', key: item.key, code: 'bodyTooLarge', classification: { action: 'stop' }, now: host.clock.now() });
    return;
  }
  if (fitted.contextTrimmed) host.setState({ contextTrimmed: true });
  // A staged run still has the previous translation on screen. When all of it is being replaced, the draft of the first
  // segment goes above it; with reused segments not yet written, the draft's offset is not on screen, so none shows.
  const liveDraft = draftSlot(host, plan.staged ? 0 : draftAt);
  try {
    // The plain route here can go once every supported Core is 0.33 or later, WUWATERM_DISABLE_STREAM_PROXY is retired
    // and retranslating one segment streams too.
    const { response, value } = (streams
      ? await translateOverStream(host.streamPost, fitted.body, signal, text => { if (live() && !plan.staged?.draft.target) liveDraft.write(text); })
      : null) ?? await host.post('/api/translations', fitted.body, { signal, allowInvalidJson: true });
    const body = value && typeof value === 'object' ? value as Record<string, unknown> : null;
    if (!live()) return;
    host.onPoolRefresh();
    if (!response.ok || typeof body?.text !== 'string') {
      host.failRun({
        type: 'failed',
        key: item.key,
        ...(response.ok ? { code: 'responseInvalid', classification: { action: 'stop' } } : inOrder(runFailure(response, body))),
        now: host.clock.now(),
      });
      return;
    }
    const countModelCall = plan.trackTmModelCalls && body.kind === 'llm';
    const curState = host.getState();
    const latest = curState.draft;
    const stagedAlignmentsChanged = plan.staged !== undefined
      && !sameAlignments(latest.alignments, plan.staged.baseAlignments);
    if (latest.source !== plan.source || directionOf(latest) !== plan.direction || latest.target !== plan.expectedTarget || stagedAlignmentsChanged) {
      host.failRun({ type: 'failed', key: item.key, code: 'translateTargetChanged', classification: { action: 'stop' }, now: host.clock.now() });
      host.commit({ semantic: x => x, notice: 'sem:translateTargetChanged', remember: false });
      return;
    }
    const staged = plan.staged;
    const workingDraft = staged ? staged.draft : latest;
    let nextTarget = '';
    let nextAlignments: Draft['alignments'] = workingDraft.alignments === null ? null : [];
    let fillRemap: AlignmentRemap | null = null;
    let splices: DraftEditSplices | undefined;
    let machineSplice: Splice | null = null;
    let resolvedSegmentIndex = item.index;
    if (step.kind === 'blank') {
      const piece = slice(sc, step.segment.start, step.segment.core_start) + body.text + slice(sc, step.segment.core_end, step.segment.end);
      plan.pieces[item.index] = piece;
      nextTarget = plan.base + plan.pieces.join('');
      resolvedSegmentIndex = item.index;
      if (nextTarget.startsWith(workingDraft.target)) {
        const beforeLen = chars(workingDraft.target).length;
        machineSplice = {
          start: scalarOffset(beforeLen),
          oldEnd: scalarOffset(beforeLen),
          newEnd: scalarOffset(chars(nextTarget).length),
        };
      }
    } else if (step.kind === 'partial_tail') {
      const tailSc = chars(slice(sc, plan.tailStart, sc.length));
      const piece = slice(tailSc, step.segment.start, step.segment.core_start) + body.text + slice(tailSc, step.segment.core_end, step.segment.end);
      plan.pieces[item.index] = piece;
      const joined = plan.pieces.join('');
      nextTarget = plan.base + (joined ? plan.appendPrefix + joined : '');
      nextAlignments = null;
      if (nextTarget.startsWith(workingDraft.target)) {
        const beforeLen = chars(workingDraft.target).length;
        machineSplice = {
          start: scalarOffset(beforeLen),
          oldEnd: scalarOffset(beforeLen),
          newEnd: scalarOffset(chars(nextTarget).length),
        };
      }
    } else {
      const currentViews = staged
        ? (semanticSegmentViews(workingDraft, { results: curState.semantic.results, long: curState.semantic.long }, curState.basis, host.reviewFeatures()) as { items: PairView[] }).items
        : host.viewsFor().items;
      const currentView = currentViews.find(
        v => v.pair.status === 'untranslated'
          && v.pair.source.core_start === step.sourceCoreStart
          && v.pair.source.core_end === step.sourceCoreEnd,
      );
      if (!currentView) {
        host.failRun({ type: 'failed', key: item.key, code: 'translateTargetChanged', classification: { action: 'stop' }, now: host.clock.now() });
        host.commit({ semantic: x => x, notice: 'sem:translateTargetChanged', remember: false });
        return;
      }
      resolvedSegmentIndex = currentView.pair.index;
      const tc = chars(workingDraft.target);
      const region = currentView.pair.target;
      const head = slice(tc, 0, region.start);
      const ws = slice(tc, region.start, region.end);
      const tail = slice(tc, region.end, tc.length);
      const lead = head && !/\n[ \t\r]*\n[ \t\r]*$/u.test(head + ws) ? '\n\n' : '';
      const trail = tail && !/^[ \t\r]*\n[ \t\r]*\n/u.test(tail) ? '\n\n' : '';
      nextTarget = head + ws + lead + body.text + trail + tail;
      const insertAt = chars(head + ws).length;
      const coreStart = insertAt + chars(lead).length;
      const coreEnd = coreStart + chars(body.text).length;
      const delta = chars(lead + body.text + trail).length;
      fillRemap = remapForTargetFill(
        workingDraft.alignments,
        workingDraft.source,
        nextTarget,
        currentView.pair.source.start,
        currentView.pair.source.end,
        insertAt,
        coreStart,
        coreEnd,
        delta,
      );
      nextAlignments = fillRemap.alignments;
      machineSplice = {
        start: scalarOffset(insertAt),
        oldEnd: scalarOffset(insertAt),
        newEnd: scalarOffset(insertAt + delta),
      };
      if (!staged) {
        splices = { target: machineSplice };
      }
      plan.pieces[item.index] = body.text;
    }
    const nextDraft: Draft = { ...workingDraft, target: nextTarget, alignments: nextAlignments };
    // A machine write never creates protection, but existing entries must follow the paragraphs it shifts.
    const nextProtection = remapParagraphProtection(workingDraft.target, nextTarget, curState.paragraphProtection,
      { splice: machineSplice, protectTouched: false });
    const nextUntouchedMachine = remapUntouchedMachineTargetParagraphs(
      workingDraft.target,
      nextTarget,
      staged ? [] : curState.untouchedMachineTargetSegments,
      { splice: machineSplice, markTouchedAsMachine: true },
    );
    if (step.kind === 'partial_tail') {
      const foundIdx = segmentInputs(nextDraft).items.find(
        entry => entry.pair.source.core_start === plan.tailStart + step.segment.core_start,
      )?.pair.index;
      resolvedSegmentIndex = foundIdx ?? item.index;
    }
    if (staged) plan.staged = undefined;
    plan.expectedTarget = nextTarget;
    const done = plan.pieces.filter(p => p !== undefined).length === plan.steps.length;
    const lostAlignments = fillRemap ? alignmentNotice(workingDraft.alignments, fillRemap) : null;
    const activeReceipt = staged ? staged.tmReceipt : curState.tmReceipt;
    const kind = body.kind === 'noop' || body.kind === 'exact' || body.kind === 'fuzzy' || body.kind === 'llm'
      ? body.kind
      : null;
    const requestId = typeof body.request_id === 'string' && body.request_id ? body.request_id : null;
    const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = nextDraftRevisions(curState, nextDraft);
    const resolvedReferences = promptRefsOn ? resolvePromptReferences(body.prompt_references, kind) : null;
    if (resolvedReferences?.items.length) {
      plan.stepPromptReferences ??= {};
      plan.stepPromptReferences[item.index] = resolvedReferences.items;
    }
    host.recordTranslationBaseline(plan.direction, coreText, {
      targetText: body.text,
      promptReferences: resolvedReferences?.items ?? null,
      origin: 'machine',
    });
    if (staged?.segmentPromptReferences) {
      for (const rec of Object.values(staged.segmentPromptReferences)) {
        if (rec.entryKind === 'tm_reuse' && rec.sourceText && rec.targetText) {
          host.recordTranslationBaseline(plan.direction, rec.sourceText, {
            targetText: rec.targetText,
            promptReferences: null,
            origin: 'human',
          });
        }
      }
    }
    const segmentRecord: PromptReferenceRecord | null = promptRefsOn && resolvedReferences !== null ? {
      scope: 'segment',
      segmentIndex: resolvedSegmentIndex,
      entryKind: 'batch_segment',
      translationKind: kind,
      sourceText: coreText,
      targetText: body.text,
      sourceRevision: nextSourceRevision,
      targetRevision: nextTargetRevision,
      references: resolvedReferences,
      requestId,
    } : null;
    const undoSerial = host.commit({
      draft: nextDraft,
      ...(splices ? { splices } : {}),
      ...(fillRemap ? { invalidated: fillRemap.invalidated } : {}),
      remember: Boolean(staged),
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
                ...(segmentRecord ? { [resolvedSegmentIndex]: segmentRecord } : {}),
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
    if (live() && !signal.aborted) {
      host.failRun({ type: 'failed', key: item.key, code: thrownCode(cause), classification: { action: 'stop' }, now: host.clock.now() });
    }
  } finally {
    liveDraft.clear();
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
    const baseDraft: Draft = isBlankMode && options.stageUntilFirstSuccess
      ? { ...startDraft, target: '', alignments: null }
      : startDraft;
    let updatedDraft: Draft = baseDraft;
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
      // Nothing to reuse and no plan: the previous translation stays.
      if (baseDraft !== startDraft && !appliedReusedUnits.length) return false;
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
  const segEntries = segmentInputs(d).items;
  const list = segEntries.map(item => item.pair);
  const before = contextBefore({ pairs: list, segmentIndex: view.pair.index, source: d.source, target: d.target });
  const precedents = state.usePrecedents
    ? selectPrecedents({ items: host.precedentItems(d, state.semantic), source: d.source, pairs: list, segmentIndex: view.pair.index })
    : [];
  const { contextOn, retrievalOn, userMemoryContextOn, longDocLedgerOn, promptRefsOn } = translationRequestFlags(state.capabilities, state.includePromptReferences);
  const abort = new AbortController();
  host.rt.pairAbort = abort;
  host.setState({ pairTranslating: view.pair.index, tmReceipt: null, contextTrimmed: false });
  try {
    const userMemory = userMemoryContextOn
      ? await buildUserMemoryContext(host, {
          coreText: view.sCore,
          direction: directionOf(d),
          docSegments: segEntries.map(entry => entry.sourceCore),
          currentSegmentIndex: view.pair.index,
          projectEstablishedRenderings: state.usePrecedents
            ? (maxTotalScalars) => collectEstablishedRenderings(
                host,
                d,
                state.semantic,
                view.pair.index,
                view.pair.source.core_start,
                view.sCore,
                {
                  segEntries,
                  segmentPromptReferences: state.segmentPromptReferences,
                  untouchedMachineTargetSegments: state.untouchedMachineTargetSegments,
                  longDocLedger: longDocLedgerOn,
                  maxTotalScalars,
                  signal: abort.signal,
                },
              )
            : undefined,
          longDocLedger: longDocLedgerOn,
        })
      : {};
    if (host.rt.disposed || host.rt.documentEpoch !== epoch || abort.signal.aborted) return;
    const prePostDraft = host.getState().draft;
    if (
      prePostDraft.source !== d.source
      || prePostDraft.target !== d.target
      || directionOf(prePostDraft) !== directionOf(d)
      || !sameAlignments(prePostDraft.alignments, d.alignments)
    ) {
      host.commit({ semantic: x => x, notice: 'sem:segmentChanged', remember: false });
      return;
    }
    const context = contextOn
      ? {
          context: {
            ...(before ? { before } : {}),
            ...(precedents.length ? { precedents } : {}),
            ...userMemory,
            ...(retrievalOn ? { retrieval_mode: 'auto' } : {}),
          },
        }
      : {};
    applyLiveContextConsent(host, context);
    const fitted = fitRequestBody({
      text: view.sCore,
      to: directionOf(d),
      ...context,
      ...(promptRefsOn ? { include_prompt_references: true } : {}),
    });
    if (!fitted.fits) return;
    if (fitted.contextTrimmed) host.setState({ contextTrimmed: true });

    const { response, value } = await host.post('/api/translations', fitted.body, { signal: abort.signal, allowInvalidJson: true });
    const body = value && typeof value === 'object' ? value as Record<string, unknown> : null;
    if (!host.rt.disposed) host.onPoolRefresh();
    if (host.rt.disposed || host.rt.documentEpoch !== epoch || abort.signal.aborted) return;
    if (!response.ok || typeof body?.text !== 'string') {
      const id = typeof body?.request_id === 'string' && body.request_id ? `#${body.request_id}` : '';
      host.commit({ semantic: x => x, notice: `t:${typeof body?.reason === 'string' ? body.reason : 'fallback'}${id}`, remember: false });
      return;
    }
    const curState = host.getState();
    const latest = curState.draft;
    const tc = chars(latest.target);
    const region = view.pair.target;
    if (latest.source !== d.source || latest.target !== d.target || directionOf(latest) !== directionOf(d)
      || !sameAlignments(latest.alignments, d.alignments)) {
      host.commit({ semantic: x => x, notice: 'sem:segmentChanged', remember: false });
      return;
    }
    const kind = body.kind === 'noop' || body.kind === 'exact' || body.kind === 'fuzzy' || body.kind === 'llm'
      ? body.kind
      : null;
    const requestId = typeof body.request_id === 'string' && body.request_id ? body.request_id : null;
    const references = promptRefsOn ? resolvePromptReferences(body.prompt_references, kind) : null;
    host.recordTranslationBaseline(directionOf(d), view.sCore, {
      targetText: body.text,
      promptReferences: references?.items ?? null,
      origin: 'machine',
    });
    const buildPairRecord = (nextDraft: Draft): PromptReferenceRecord | null => {
      if (!promptRefsOn || references === null) return null;
      const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = nextDraftRevisions(curState, nextDraft);
      return {
        scope: 'segment',
        segmentIndex: view.pair.index,
        entryKind: 'pair',
        translationKind: kind,
        sourceText: view.sCore,
        targetText: body.text as string,
        sourceRevision: nextSourceRevision,
        targetRevision: nextTargetRevision,
        references,
        requestId,
      };
    };
    if (isRetranslate) {
      const nextTarget = slice(tc, 0, region.core_start) + body.text + slice(tc, region.core_end, tc.length);
      const replacementLen = chars(body.text).length;
      const remap = remapForSplice(latest.alignments, 'target', latest.source, nextTarget, region.core_start, region.core_end, replacementLen);
      const nextDraft: Draft = { ...latest, target: nextTarget, alignments: remap.alignments };
      const pairRecord = buildPairRecord(nextDraft);
      const targetSplice: Splice = {
        start: region.core_start,
        oldEnd: region.core_end,
        newEnd: scalarOffset(region.core_start + replacementLen),
      };
      const nextUntouchedMachine = remapUntouchedMachineTargetParagraphs(
        latest.target,
        nextTarget,
        curState.untouchedMachineTargetSegments,
        { splice: targetSplice, markTouchedAsMachine: true },
      );
      host.commit({
        draft: nextDraft,
        invalidated: remap.invalidated,
        splices: { target: targetSplice },
        notice: alignmentNotice(latest.alignments, remap) ?? 'sem:retranslated',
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
      return;
    }
    const head = slice(tc, 0, region.start);
    const ws = slice(tc, region.start, region.end);
    const tail = slice(tc, region.end, tc.length);
    const lead = head && !/\n[ \t\r]*\n[ \t\r]*$/u.test(head + ws) ? '\n\n' : '';
    const trail = tail && !/^[ \t\r]*\n[ \t\r]*\n/u.test(tail) ? '\n\n' : '';
    const nextTarget = head + ws + lead + body.text + trail + tail;
    const insertAt = chars(head + ws).length;
    const coreStart = insertAt + chars(lead).length;
    const coreEnd = coreStart + chars(body.text).length;
    const delta = chars(lead + body.text + trail).length;
    const remap = remapForTargetFill(
      latest.alignments,
      latest.source,
      nextTarget,
      view.pair.source.start,
      view.pair.source.end,
      insertAt,
      coreStart,
      coreEnd,
      delta,
    );
    const nextDraft: Draft = { ...latest, target: nextTarget, alignments: remap.alignments };
    const pairRecord = buildPairRecord(nextDraft);
    const targetSplice: Splice = {
      start: scalarOffset(insertAt),
      oldEnd: scalarOffset(insertAt),
      newEnd: scalarOffset(insertAt + delta),
    };
    const nextUntouchedMachine = remapUntouchedMachineTargetParagraphs(
      latest.target,
      nextTarget,
      curState.untouchedMachineTargetSegments,
      { splice: targetSplice, markTouchedAsMachine: true },
    );
    host.commit({
      draft: nextDraft,
      invalidated: remap.invalidated,
      splices: { target: targetSplice },
      notice: alignmentNotice(latest.alignments, remap) ?? 'sem:translated',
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
  } catch (cause) {
    if (!host.rt.disposed && host.rt.documentEpoch === epoch && !abort.signal.aborted) {
      host.commit({ semantic: x => x, notice: cause instanceof NetworkError ? 't:networkFailed' : 't:fallback', remember: false });
    }
  } finally {
    if (host.rt.pairAbort === abort) host.rt.pairAbort = null;
    if (!host.rt.disposed && host.rt.documentEpoch === epoch) {
      host.setState({ pairTranslating: null });
    }
  }
}
