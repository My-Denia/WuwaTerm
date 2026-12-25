// Document-level editing, choices, undo/redo, target revision, and single-request
// check/translate operations for WorkbenchController. Zero React imports.
import type { EditRangeHint, TypedChanges } from './editor-coords.ts';
import {
  REPORT_V4,
  REPORT_V5,
  REVIEW_FEATURE_AMBIGUOUS_MENTION,
  makeChoice,
  mentionId,
  reconcileChoices,
  recoverSpan,
  remapForFreeEdit,
  remapForSplice,
  validAlignments,
  validReport,
  validSpan,
} from './manuscript.js';
import { CAPABILITY_PROMPT_REFERENCES } from './knowledge-query.js';
import { applySelectedReplacements } from './content-intent.ts';
import { refsFrom } from './document-plan.ts';
import {
  alignDraft, changeOf, changesFromEditor, followDraft, noteChosen, noteReplaced, ownershipRevision, type TextChange, unalignDraft,
} from './draft-ownership.ts';
import { draftSlot, translateDocument } from './document-stream.ts';
import { highlightSegments, revisionOf } from './review-report.js';
import { diffSplice } from './semantic-run.js';
import { emptySemantic, freshSemantic, longHoldsWork, mapSemanticEdit } from './semantic-state.js';
import { reconfigureCsvColumns } from './structured-formats.ts';
import { formatEnvelopeOf, paragraphProtectionNeeded, remapParagraphProtection } from './workbench-protection.ts';
import { spliceOccurrence } from './target-revision.js';
import { applySegmentSuggestionResult, segmentParagraphs, type TmApplySegmentResult } from './tm-segment.ts';
import { remapUntouchedMachineTargetParagraphs } from './workbench-segment-filter.ts';
import { documentBlocker, documentBody } from './workbench-tm-translate.ts';
import { scalarOffset } from './workbench-model.ts';
import type {
  Candidate, Draft, ErrorState, Finding, NoticeState, PendingStructuredImport, PendingWorkfile,
  PromptReferenceRecord, Report, SemanticState, Snapshot, Span,
  StructuredColumnChangeOutcome, TargetRevisionCommand, TargetRevisionResult,
} from './workbench-model.ts';
import {
  EMPTY_DRAFT,
  MAX_CHOICES,
  MAX_UNDO,
  TYPING_COALESCE_MS,
  alignmentNotice,
  appendInvalidations,
  chars,
  detailOf,
  emptyPromptReferencesData,
  errorFrom,
  failureFields,
  invalidationsOf,
  isRunActive,
  nextDraftRevisions,
  promptReferencesOn,
  resolvePromptReferences,
  workPresent,
  type ActiveTranslationStream,
  type PendingCompletedTranslation,
  type TranslationStreamState,
  type UndoEntry,
  type WorkbenchHost,
  type WorkbenchSnapshot,
} from './workbench-store.ts';
import { REVIEW_REQUEST_LIMIT, thrownCode } from './workbench-transport.ts';
import { directionOf } from './direction.js';

function abortActiveStream(host: WorkbenchHost): void {
  if (host.rt.activeStream) {
    host.rt.activeStream.abort.abort();
    host.rt.activeStream = null;
  }
}

/** A new text in manuscript review starts without a pick; quick translation's choice stays, its select shows it. */
function keptPick(state: Pick<WorkbenchSnapshot, 'workspaceMode' | 'draft'>): Draft['direction'] {
  return state.workspaceMode === 'quick' ? state.draft.direction : null;
}

export function editDraft(host: WorkbenchHost, next: Draft, message: NoticeState = ''): void {
  host.flushPendingLong();
  const state = host.getState();
  const before = state.draft;
  const { history } = host.pushUndo();
  abortActiveStream(host);
  host.rt.docAbort?.abort();
  host.rt.docAbort = null;
  host.rt.docGeneration += 1;
  followDraft(before, next);
  const nextSemantic = mapSemanticEdit(state.semantic, before, next) as SemanticState;
  host.rt.longSynced = { draft: next, rev: ownershipRevision(next) };
  const nextUntouchedMachine = next.target !== before.target
    ? remapUntouchedMachineTargetParagraphs(before.target, next.target, state.untouchedMachineTargetSegments)
    : state.untouchedMachineTargetSegments;
  host.setState({
    history,
    phase: 'idle',
    translating: false,
    translationStream: null,
    error: null,
    generation: host.rt.docGeneration,
    inFlight: false,
    draft: next,
    semantic: nextSemantic,
    untouchedMachineTargetSegments: nextUntouchedMachine,
    alignmentInvalidations: [],
    notice: message,
    contextTrimmed: false,
    tmReceipt: null,
  });
}

export function editText(
  host: WorkbenchHost,
  side: 'source' | 'target',
  value: string,
  options: {
    composing?: boolean; coalesce?: boolean; range?: EditRangeHint;
    /** Where the editor, or a replacement of several places, wrote. */
    typed?: TypedChanges; changes?: readonly TextChange[];
  } = {},
): void {
  const state = host.getState();
  const composing = options.composing === true;
  const allowCoalesce = options.coalesce !== false;
  if (host.rt.composition && host.rt.composition.side !== side) host.rt.composition = null;
  const open = host.rt.composition;
  if (open && !composing && value === state.draft[side]) {
    host.rt.composition = null;
    host.rt.activeTypingTx = null;
    return;
  }
  if (!open && value === state.draft[side]) return;
  const { draft, reports } = state;
  const latest = reports.at(-1) ?? null;
  const sourceDirtyForTranslation = side === 'source' ? Boolean(value.trim() && draft.target.trim()) : false;
  const before = state.draft;
  const base = open ? open.base : before;
  const baseInvalidations = open ? open.invalidations : state.alignmentInvalidations;
  const nextSource = side === 'source' ? value : draft.source;
  const nextTarget = side === 'target' ? value : draft.target;
  // Never pass an incremental range hint during IME composition (or its closing commit against `open.base`),
  // or when the hint's revision does not match the controller's live text revision.
  const currentRevision = side === 'source' ? state.sourceRevision : state.targetRevision;
  const rangeHint = !composing && !open && options.range && options.range.beforeRevision === currentRevision
    ? options.range
    : undefined;
  const remap = remapForFreeEdit(base.alignments, side, base.source, base.target, nextSource, nextTarget, rangeHint);
  const splice = diffSplice(before[side], value, rangeHint);
  // Replacing or emptying the whole source in manuscript review starts a new text, so its pick is dropped.
  const replacedAll = side === 'source' && !!before.source && (rangeHint
    ? rangeHint.fromUtf16 === 0 && rangeHint.oldToUtf16 === before.source.length
    : splice?.start === 0 && splice.oldEnd === chars(before.source).length);
  const newText = side === 'source' && state.workspaceMode === 'manuscript' && (replacedAll || !value.trim());
  const next: Draft = { ...draft, [side]: value, direction: newText ? null : draft.direction, alignments: remap.alignments };
  const { typed } = options;
  // A composition is one change of the text it started from, which stands only while nothing else wrote meanwhile.
  const other = side === 'source' ? 'target' : 'source';
  const from = open && typed?.base === open.base[side] && open.base[other] === before[other] ? open.base : before;
  followDraft(from, next, () => ({
    [side]: options.changes ?? (typed && typed.base === from[side]
      // Not when stray line breaks were joined on the way, which moves what the ranges do not cover.
      && typed.ranges.reduce((length, range) => length + range.insert.length - (range.to - range.from), from[side].length) === value.length
      ? changesFromEditor(typed.base, typed.ranges) : undefined),
  }));
  const touched = remap.invalidated.length > 0 || remap.emptiedTargets.length > 0 || remap.fallbackAll;
  const message = alignmentNotice(base.alignments, remap) ?? (latest ? 'editedText' : '');
  const now = host.clock.now();
  // Protection is only maintained when the document needs it (a skeleton, existing protection, or a mixed session);
  // ordinary typing therefore never turns a manifest into v6.
  const nextProtection = side === 'target'
    ? remapParagraphProtection(before.target, next.target, state.paragraphProtection, { splice, protectTouched: paragraphProtectionNeeded(state) })
    : state.paragraphProtection;
  const deltaLen = splice ? Math.max(splice.oldEnd - splice.start, splice.newEnd - splice.start) : 0;
  const top = state.history.at(-1);
  const typing = host.rt.activeTypingTx;
  const canCoalesce = allowCoalesce && !open && !composing && !touched
    && typing !== null
    && typing.side === side
    && now - typing.at <= TYPING_COALESCE_MS
    && deltaLen <= 1
    && top !== undefined
    && top.serial === typing.serial
    && !top.replacedDocument;
  let history = state.history;
  let serial = typing?.serial ?? 0;
  if (!open && !canCoalesce) {
    const pushed = host.pushUndo();
    history = pushed.history;
    serial = pushed.serial;
  }
  host.rt.future = [];
  host.rt.activeTypingTx = allowCoalesce && !composing && !open && !touched && deltaLen <= 1 ? { side, at: now, serial } : null;
  const activeStream = host.rt.activeStream;
  const preserveTargetStream = side === 'target' && activeStream !== null && !activeStream.abort.signal.aborted;
  if (preserveTargetStream) {
    // Keep streaming translation alive when the user edits the target editor; late segment and
    // complete events see `userEditedTarget: true` and never overwrite the user's manual edits.
    activeStream.userEditedTarget = true;
  } else {
    abortActiveStream(host);
    host.rt.docAbort?.abort();
    host.rt.docAbort = null;
    host.rt.docGeneration += 1;
  }
  const fromBase = open !== null && open.mapped === state.semantic;
  const semanticBefore = fromBase ? open.base : before;
  const semanticSplice = fromBase ? diffSplice(open.base[side], value) : splice;
  const splices = {
    source: side === 'source' ? semanticSplice : null,
    target: side === 'target' ? semanticSplice : null,
  };
  const baseSemantic = fromBase ? open.semantic : state.semantic;
  const hasTrackedLong = longHoldsWork(baseSemantic.long)
    || baseSemantic.long.progress.current !== null
    || baseSemantic.long.progress.completed.length > 0;
  const deferLong = !host.rt.reviewOpen || !hasTrackedLong;
  if (deferLong && !host.rt.pendingLong) {
    host.rt.pendingLong = { baseDraft: semanticBefore, baseLong: baseSemantic.long };
  }
  const nextSemantic = mapSemanticEdit(
    baseSemantic,
    semanticBefore,
    next,
    splices,
    deferLong ? { skipLong: true } : undefined,
  ) as SemanticState;
  if (!deferLong) {
    host.rt.longSynced = { draft: next, rev: ownershipRevision(next) };
  }
  host.rt.composition = composing
    ? (open ? { ...open, mapped: nextSemantic } : { side, base: before, invalidations: baseInvalidations, semantic: state.semantic, mapped: nextSemantic })
    : null;
  const nextUntouchedMachine = side === 'target'
    ? remapUntouchedMachineTargetParagraphs(before.target, next.target, state.untouchedMachineTargetSegments, {
        splice,
      })
    : state.untouchedMachineTargetSegments;
  const nextStreamState: TranslationStreamState | null = side === 'source'
    ? null
    : preserveTargetStream && state.translationStream
      ? { ...state.translationStream, userEditedTarget: true }
      : state.translationStream;
  host.setState({
    history,
    phase: preserveTargetStream ? state.phase : 'idle',
    translating: preserveTargetStream ? state.translating : false,
    translationStream: nextStreamState,
    error: null,
    generation: preserveTargetStream ? state.generation : host.rt.docGeneration,
    inFlight: preserveTargetStream ? state.inFlight : false,
    draft: next,
    semantic: nextSemantic,
    untouchedMachineTargetSegments: nextUntouchedMachine,
    paragraphProtection: nextProtection,
    alignmentInvalidations: appendInvalidations(baseInvalidations, remap.invalidated),
    sourceDirtyForTranslation,
    notice: message,
    contextTrimmed: false,
    tmReceipt: null,
  });
}

/** Alignments are cleared only when the pick changes the effective direction. */
export function setDirection(host: WorkbenchHost, direction: Draft['direction']): void {
  const { draft } = host.getState();
  const next = { ...draft, direction };
  if (directionOf(next) === directionOf(draft)) host.setState({ draft: next });
  else editDraft(host, { ...next, alignments: draft.alignments === null ? null : [] }, 'directionChanged');
}

export function recordAlignment(host: WorkbenchHost, sourceSpan: Span | null, targetSpan: Span | null, omit = false, whole = false): boolean {
  const { draft } = host.getState();
  const a = whole ? { start: scalarOffset(0), end: scalarOffset(chars(draft.source).length), text: draft.source } : sourceSpan;
  const b = omit ? null : whole ? { start: scalarOffset(0), end: scalarOffset(chars(draft.target).length), text: draft.target } : targetSpan;
  if (!a || (!omit && !b)) {
    host.setState({ notice: 'alignmentHint' });
    return false;
  }
  const next = [...(whole ? [] : draft.alignments ?? []), { source: a, target: b }]
    .sort((x, y) => x.source.start - y.source.start);
  if (!validAlignments(next, draft.source, draft.target)) {
    host.setState({ notice: 'alignmentInvalid' });
    return false;
  }
  const aligned: Draft = { ...draft, alignments: next };
  alignDraft(draft, aligned);
  editDraft(host, aligned, 'alignmentRecorded');
  return true;
}

function unalign(host: WorkbenchHost, alignments: Draft['alignments'], message: string): void {
  const { draft } = host.getState();
  const next: Draft = { ...draft, alignments };
  unalignDraft(draft, next);
  editDraft(host, next, message);
}

export function clearAlignments(host: WorkbenchHost): void {
  unalign(host, [], 'alignmentsCleared');
}

export function resetAlignments(host: WorkbenchHost): void {
  unalign(host, null, 'alignmentsReset');
}

export function removeAlignment(host: WorkbenchHost, index: number): void {
  const { alignments } = host.getState().draft;
  if (alignments) unalign(host, alignments.filter((_, j) => index !== j), 'alignmentRemoved');
}

export function applyMemorySuggestion(host: WorkbenchHost, activeIndex: number, suggestionText: string): TmApplySegmentResult {
  const state = host.getState();
  const { draft, reports } = state;
  const sourceSegments = segmentParagraphs(draft.source);
  const outcome = applySegmentSuggestionResult(draft.target, sourceSegments, activeIndex, suggestionText, {
    source: draft.source,
    alignments: draft.alignments,
  });
  if (!outcome.applied) return outcome;
  const alignmentsChanged = JSON.stringify(outcome.alignments) !== JSON.stringify(draft.alignments);
  if (outcome.target === draft.target && !alignmentsChanged) return outcome;
  const latest = reports.at(-1) ?? null;
  const message = alignmentNotice(draft.alignments, {
    alignments: outcome.alignments,
    invalidated: outcome.invalidated,
    emptiedTargets: [],
    fallbackAll: false,
  }) ?? (latest ? 'editedText' : '');
  const nextDraft: Draft = { ...draft, target: outcome.target, alignments: outcome.alignments };
  const recordPromptRef = Boolean(
    state.capabilities?.includes(CAPABILITY_PROMPT_REFERENCES) && state.includePromptReferences,
  );
  const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = nextDraftRevisions(state, nextDraft);
  const segmentSourceText = sourceSegments[activeIndex]?.text ?? draft.source;
  // Picked from memory, so it is the user's own translation of that paragraph.
  const chosen = sourceSegments[Math.min(Math.max(activeIndex, 0), sourceSegments.length - 1)];
  if (outcome.splice && chosen) {
    noteChosen(draft, nextDraft, outcome.splice, { start: chosen.coreStart, end: chosen.coreEnd }, suggestionText);
  }
  host.recordTranslationBaseline(directionOf(draft), segmentSourceText, {
    targetText: suggestionText,
    promptReferences: null,
    origin: 'human',
  });
  host.commit({
    draft: nextDraft,
    ...(outcome.splice ? { splices: { target: outcome.splice } } : {}),
    ...(outcome.invalidated.length ? { invalidated: outcome.invalidated } : {}),
    notice: message,
    remember: true,
    extraPatch: () => {
      const paragraphProtection = remapParagraphProtection(draft.target, nextDraft.target, state.paragraphProtection,
        { splice: outcome.splice, protectTouched: paragraphProtectionNeeded(state) });
      if (!recordPromptRef) return { tmReceipt: null, paragraphProtection };
      const segRecord: PromptReferenceRecord = {
        scope: 'segment',
        segmentIndex: activeIndex,
        entryKind: 'tm_reuse',
        translationKind: 'tm',
        sourceText: segmentSourceText,
        targetText: suggestionText,
        sourceRevision: nextSourceRevision,
        targetRevision: nextTargetRevision,
        references: emptyPromptReferencesData(),
        requestId: null,
      };
      const patch: Partial<WorkbenchSnapshot> = {
        tmReceipt: null,
        paragraphProtection,
        segmentPromptReferences: {
          ...host.getState().segmentPromptReferences,
          [activeIndex]: segRecord,
        },
      };
      if (sourceSegments.length === 1) {
        patch.documentPromptReference = {
          scope: 'document',
          segmentIndex: null,
          entryKind: 'tm_reuse',
          translationKind: 'tm',
          sourceText: draft.source,
          targetText: outcome.target,
          sourceRevision: nextSourceRevision,
          targetRevision: nextTargetRevision,
          references: emptyPromptReferencesData(),
          requestId: null,
        };
      }
      return patch;
    },
  });
  return outcome;
}

export function chooseFinding(host: WorkbenchHost, finding: Finding, candidate: Candidate | null): void {
  const { draft, choices, imported, reports } = host.getState();
  const latest = reports.at(-1) ?? null;
  const sourceCompatible = !!latest?.trusted && latest.source === draft.source && latest.direction === directionOf(draft);
  if (!sourceCompatible || !latest) return;
  const span = recoverSpan(latest.source, finding.source_span, draft.source);
  if (!span) return;
  const selected = makeChoice({
    source: draft.source, direction: directionOf(draft), alignments: draft.alignments,
    report: latest.report, finding: { ...finding, source_span: span }, candidate,
  });
  const existing = choices.findIndex(c => {
    const recovered = recoverSpan(c.source, c.source_span, draft.source);
    return !!recovered && mentionId(recovered) === mentionId(span);
  });
  if (existing < 0 && choices.length >= MAX_CHOICES) {
    host.setState({ notice: 'choiceLimit' });
    return;
  }
  const { history } = host.pushUndo();
  host.rt.docAbort?.abort();
  host.rt.docAbort = null;
  host.rt.docGeneration += 1;
  const nextChoices = existing < 0 ? [...choices, selected] : choices.map((c, i) => (i === existing ? selected : c));
  const nextImported = existing < 0 ? imported : imported.filter(c => c !== choices[existing]);
  host.setState({
    history,
    phase: 'idle',
    translating: false,
    error: null,
    generation: host.rt.docGeneration,
    inFlight: false,
    choices: nextChoices,
    imported: nextImported,
    notice: 'choiceStaged',
  });
}

export function removeChoice(host: WorkbenchHost, index: number): void {
  const { choices, imported } = host.getState();
  const targetChoice = choices[index];
  if (!targetChoice) return;
  const { history } = host.pushUndo();
  host.rt.docAbort?.abort();
  host.rt.docAbort = null;
  host.rt.docGeneration += 1;
  host.setState({
    history,
    phase: 'idle',
    translating: false,
    error: null,
    generation: host.rt.docGeneration,
    inFlight: false,
    choices: choices.filter((_, j) => index !== j),
    imported: imported.filter(c => c !== targetChoice),
  });
}

function confirmableChoiceTarget(host: WorkbenchHost, index: number): { finding: Finding; candidate: Candidate | null } | null {
  const { draft, choices, reports } = host.getState();
  const choice = choices[index];
  const latest = reports.at(-1) ?? null;
  const sourceCompatible = !!latest?.trusted && latest.source === draft.source && latest.direction === directionOf(draft);
  if (!choice || !sourceCompatible || !latest || latest.report.truncated) return null;
  const span = recoverSpan(choice.source, choice.source_span, draft.source);
  if (!span) return null;
  const finding = latest.report.findings.find(f => f.id === mentionId(span));
  if (!finding) return null;
  if (choice.choice === 'not_a_term') return { finding, candidate: null };
  const candidate = choice.candidate
    ? finding.candidates.find(c => c.candidate_id === choice.candidate!.candidate_id
        && c.zh === choice.candidate!.zh && c.en === choice.candidate!.en && c.category === choice.candidate!.category) ?? null
    : null;
  return candidate ? { finding, candidate } : null;
}

export function canConfirmChoice(host: WorkbenchHost, index: number): boolean {
  return confirmableChoiceTarget(host, index) !== null;
}

export function confirmChoice(host: WorkbenchHost, index: number): boolean {
  const target = confirmableChoiceTarget(host, index);
  if (!target) return false;
  chooseFinding(host, target.finding, target.candidate);
  return true;
}

export function isRevisionEligible(host: WorkbenchHost, finding: Finding, candidate: Candidate): boolean {
  const { draft, reports } = host.getState();
  const latest = reports.at(-1) ?? null;
  return !!latest?.trusted && latest.report.rule_version === 'review-v2' && !latest.report.truncated
    && latest.source === draft.source && latest.target === draft.target && latest.direction === directionOf(draft)
    && JSON.stringify(latest.alignments) === JSON.stringify(draft.alignments)
    && finding.target_span === null && validSpan(finding.source_span, draft.source)
    && latest.report.findings.includes(finding) && finding.candidates.includes(candidate);
}

function commitTargetSplice(host: WorkbenchHost, nextTarget: string, spliceStart: number, spliceEnd: number, replacementLength: number): void {
  const state = host.getState();
  const { draft, reports } = state;
  const latest = reports.at(-1) ?? null;
  const remap = remapForSplice(draft.alignments, 'target', draft.source, nextTarget, spliceStart, spliceEnd, replacementLength);
  const next: Draft = { ...draft, target: nextTarget, alignments: remap.alignments };
  const message = alignmentNotice(draft.alignments, remap) ?? (latest ? 'editedText' : '');
  const { history } = host.pushUndo();
  host.rt.docAbort?.abort();
  host.rt.docAbort = null;
  host.rt.docGeneration += 1;
  const targetSplice = {
    start: scalarOffset(spliceStart),
    oldEnd: scalarOffset(spliceEnd),
    newEnd: scalarOffset(spliceStart + replacementLength),
  };
  followDraft(draft, next, () => ({ target: [changeOf(targetSplice, next.target)] }));
  const nextSemantic = mapSemanticEdit(state.semantic, draft, next, {
    target: targetSplice,
  }) as SemanticState;
  const nextUntouchedMachine = remapUntouchedMachineTargetParagraphs(draft.target, next.target, state.untouchedMachineTargetSegments, {
    splice: targetSplice,
  });
  host.setState({
    history,
    phase: 'idle',
    translating: false,
    error: null,
    generation: host.rt.docGeneration,
    inFlight: false,
    draft: next,
    semantic: nextSemantic,
    untouchedMachineTargetSegments: nextUntouchedMachine,
    paragraphProtection: remapParagraphProtection(draft.target, next.target, state.paragraphProtection,
      { splice: targetSplice, protectTouched: paragraphProtectionNeeded(state) }),
    alignmentInvalidations: appendInvalidations(state.alignmentInvalidations, remap.invalidated),
    sourceDirtyForTranslation: false,
    notice: message,
    contextTrimmed: false,
  });
}

export function applyTargetRevision(host: WorkbenchHost, input: TargetRevisionCommand): TargetRevisionResult {
  const state = host.getState();
  const latest = state.reports.at(-1) ?? null;
  const isCurrent = state.generation === input.generation
    && !state.inFlight
    && latest === input.snapshot
    && state.draft === input.draft
    && state.choices === input.choices
    && state.imported === input.imported
    && isRevisionEligible(host, input.finding, input.candidate);
  if (!isCurrent) {
    host.setState({ notice: 'revisionStale' });
    return { status: 'stale' };
  }
  const replacement = directionOf(input.draft) === 'en' ? input.candidate.en : input.candidate.zh;
  const result = spliceOccurrence(state.draft.target, input.fragment, input.selected, replacement);
  if (result.error || result.target === undefined || !result.span) {
    return { status: 'invalid', error: result.error };
  }
  const selected = input.selected!;
  commitTargetSplice(host, result.target, selected.start, selected.end, chars(replacement).length);
  return { status: 'applied', target: result.target, span: result.span };
}

export function replaceTerm(host: WorkbenchHost, finding: Finding, candidate: Candidate): void {
  const { draft, reports } = host.getState();
  const latest = reports.at(-1) ?? null;
  const sourceCompatible = !!latest?.trusted && latest.source === draft.source && latest.direction === directionOf(draft);
  if (!latest || latest.target !== draft.target || !sourceCompatible || !finding.target_span) return;
  const parts = highlightSegments(draft.target, finding.target_span);
  const forms = finding.candidates.flatMap(c => [c.zh, c.en]);
  if (!parts || !forms.includes(finding.target_span.text)) return;
  const replacement = directionOf(draft) === 'en' ? candidate.en : candidate.zh;
  const result = spliceOccurrence(draft.target, finding.target_span.text, finding.target_span, replacement);
  if (result.error === 'revisionTooLong') host.setState({ notice: 'revisionTooLong' });
  if (result.target !== undefined) {
    commitTargetSplice(host, result.target, finding.target_span.start, finding.target_span.end, chars(replacement).length);
  }
}

function applyStep(host: WorkbenchHost, patch: Partial<WorkbenchSnapshot>, step: UndoEntry): void {
  if (step.replacedDocument) {
    host.replaceDocumentState(patch, step.semantic);
    return;
  }
  abortActiveStream(host);
  host.rt.docAbort?.abort();
  host.rt.docAbort = null;
  host.rt.docGeneration += 1;
  host.rt.pendingLong = step.pendingLong ?? null;
  if (!host.rt.pendingLong && patch.draft) {
    host.rt.longSynced = { draft: patch.draft, rev: ownershipRevision(patch.draft) };
  }
  host.setState({
    ...patch,
    phase: 'idle',
    translating: false,
    translationStream: null,
    error: null,
    generation: host.rt.docGeneration,
    inFlight: false,
    semantic: step.semantic,
    contextTrimmed: false,
    tmReceipt: null,
  });
  if (host.rt.reviewOpen) host.flushPendingLong();
}

export function undoStep(host: WorkbenchHost): void {
  host.rt.activeTypingTx = null;
  host.rt.composition = null;
  const state = host.getState();
  // A retranslation that has written nothing yet is what undo takes back first: the boxes still hold the state it
  // started from, and the step before it is the user's own edit.
  const plan = host.rt.translateRun;
  if (plan?.staged && state.run.kind === 'translate' && isRunActive(state.run)
    && state.draft.source === plan.source && state.draft.target === plan.expectedTarget) {
    host.resetRun();
    return;
  }
  if (state.tmPreparing && state.draft === host.rt.tmPrepareReplaceDraft) {
    host.rt.tmPrepareAbort?.abort();
    host.setState({ tmPreparing: false });
    return;
  }
  const last = state.history.at(-1) as UndoEntry | undefined;
  if (!last) return;
  // Taking back what a run wrote ends the run. For its first segment that brings the previous translation back, and
  // continuing would send only the rest.
  if (state.run.kind === 'translate' && last.serial !== undefined && plan?.serials.includes(last.serial)) host.resetRun();
  const nextHistory = state.history.slice(0, -1);
  const notice = last.reports ? 'undoWithReports' : 'undoLocal';
  const clearLastSemantic = state.lastSemanticAction?.marker === last.serial;
  const clearLastAutoPropagate = state.lastAutoPropagate !== null
    && state.lastAutoPropagate.undoSerial !== null
    && state.lastAutoPropagate.undoSerial === last.serial;
  const cp = state.documentCheckpoint;
  const clearCheckpoint = !!(last.replacedDocument && cp && cp.entry.serial !== undefined && cp.entry.serial === last.serial);
  const { draft, choices, imported, reports, semantic, alignmentInvalidations, structuredFormat, formatEnvelope, paragraphProtection, entityProfiles, untouchedMachineTargetSegments, sourceDirtyForTranslation, importedCanonical, downloadedCanonical } = state;
  const redoEntry: UndoEntry = {
    draft, choices, imported, semantic, serial: last.serial, invalidations: alignmentInvalidations,
    formatEnvelope: formatEnvelope ?? null, paragraphProtection: paragraphProtection ? [...paragraphProtection] : [],
    entityProfiles: entityProfiles.map(profile => ({ ...profile })),
    untouchedMachineTargetSegments: [...untouchedMachineTargetSegments],
    sourceDirtyForTranslation,
    pendingLong: host.rt.pendingLong,
    ...(last.replacedDocument ? { reports, replacedDocument: true, structuredFormat, importedCanonical, downloadedCanonical } : {}),
    ...(clearCheckpoint && cp ? { checkpoint: cp } : {}),
  };
  host.rt.future = [...host.rt.future.slice(-(MAX_UNDO - 1)), redoEntry];
  const restoredSourceDirty = last.sourceDirtyForTranslation
    ?? (last.draft.source === draft.source && last.draft.target === draft.target ? sourceDirtyForTranslation : false);
  const basePatch: Partial<WorkbenchSnapshot> = {
    draft: last.draft,
    choices: last.choices,
    imported: last.imported,
    history: nextHistory,
    alignmentInvalidations: invalidationsOf(last),
    formatEnvelope: last.formatEnvelope ?? null,
    paragraphProtection: last.paragraphProtection ? [...last.paragraphProtection] : [],
    entityProfiles: last.entityProfiles ? last.entityProfiles.map(profile => ({ ...profile })) : [],
    untouchedMachineTargetSegments: last.untouchedMachineTargetSegments ? [...last.untouchedMachineTargetSegments] : [],
    sourceDirtyForTranslation: restoredSourceDirty,
    ...(clearCheckpoint ? { documentCheckpoint: null } : {}),
    ...(last.reports ? { reports: last.reports } : {}),
    ...(last.replacedDocument ? {
      structuredFormat: last.structuredFormat ?? null,
      importedCanonical: last.importedCanonical ?? null,
      downloadedCanonical: last.downloadedCanonical ?? null,
    } : {}),
    ...(clearLastSemantic ? { lastSemanticAction: null } : {}),
    ...(clearLastAutoPropagate ? { lastAutoPropagate: null } : {}),
    notice,
  };
  applyStep(host, basePatch, last);
}

export function redoStep(host: WorkbenchHost): boolean {
  host.rt.activeTypingTx = null;
  host.rt.composition = null;
  const step = host.rt.future.at(-1);
  if (!step) return false;
  host.rt.future = host.rt.future.slice(0, -1);
  const { draft, choices, imported, reports, semantic, history, alignmentInvalidations, structuredFormat, formatEnvelope, paragraphProtection, entityProfiles, untouchedMachineTargetSegments, sourceDirtyForTranslation, importedCanonical, downloadedCanonical } = host.getState();
  const back: UndoEntry = {
    draft, choices, imported, semantic, serial: step.serial, invalidations: alignmentInvalidations,
    formatEnvelope: formatEnvelope ?? null, paragraphProtection: paragraphProtection ? [...paragraphProtection] : [],
    entityProfiles: entityProfiles.map(profile => ({ ...profile })),
    untouchedMachineTargetSegments: [...untouchedMachineTargetSegments],
    sourceDirtyForTranslation,
    pendingLong: host.rt.pendingLong,
    ...(step.replacedDocument ? { reports, replacedDocument: true, structuredFormat, importedCanonical, downloadedCanonical } : {}),
  };
  const restoredSourceDirty = step.sourceDirtyForTranslation
    ?? (step.draft.source === draft.source && step.draft.target === draft.target ? sourceDirtyForTranslation : false);
  applyStep(host, {
    draft: step.draft,
    choices: step.choices,
    imported: step.imported,
    history: [...history.slice(-(MAX_UNDO - 1)), back],
    alignmentInvalidations: invalidationsOf(step),
    formatEnvelope: step.formatEnvelope ?? null,
    paragraphProtection: step.paragraphProtection ? [...step.paragraphProtection] : [],
    entityProfiles: step.entityProfiles ? step.entityProfiles.map(profile => ({ ...profile })) : [],
    untouchedMachineTargetSegments: step.untouchedMachineTargetSegments ? [...step.untouchedMachineTargetSegments] : [],
    sourceDirtyForTranslation: restoredSourceDirty,
    ...(step.reports ? { reports: step.reports } : {}),
    ...(step.replacedDocument ? {
      structuredFormat: step.structuredFormat ?? null,
      importedCanonical: step.importedCanonical ?? null,
      downloadedCanonical: step.downloadedCanonical ?? null,
    } : {}),
    ...(step.checkpoint ? { documentCheckpoint: { ...step.checkpoint, entry: back } } : {}),
    notice: 'redoLocal',
  }, step);
  return true;
}

export function restoreDocumentCheckpoint(host: WorkbenchHost): boolean {
  const cp = host.getState().documentCheckpoint;
  if (!cp) return false;
  const { history } = host.pushDocumentUndo();
  const restored = cp.entry;
  host.replaceDocumentState({
    draft: restored.draft,
    choices: restored.choices,
    imported: restored.imported,
    ...(restored.reports ? { reports: restored.reports } : {}),
    structuredFormat: restored.structuredFormat ?? null,
    formatEnvelope: restored.formatEnvelope ?? null,
    paragraphProtection: restored.paragraphProtection ? [...restored.paragraphProtection] : [],
    entityProfiles: restored.entityProfiles ? restored.entityProfiles.map(profile => ({ ...profile })) : [],
    alignmentInvalidations: invalidationsOf(restored),
    untouchedMachineTargetSegments: restored.untouchedMachineTargetSegments ? [...restored.untouchedMachineTargetSegments] : [],
    history,
    documentCheckpoint: null,
    importedCanonical: restored.importedCanonical ?? null,
    downloadedCanonical: restored.downloadedCanonical ?? null,
    sourceDirtyForTranslation: false,
    notice: 'restoredCheckpoint',
  }, restored.semantic);
  return true;
}

export function replaceWithText(host: WorkbenchHost, text: string, notice: NoticeState = 'importedSourceText'): void {
  const { history: nextHistory, checkpoint } = host.pushDocumentUndo('replace');
  const textDraft: Draft = { source: text, target: '', direction: keptPick(host.getState()), alignments: null };
  host.replaceDocumentState({
    draft: textDraft,
    choices: [],
    imported: [],
    reports: [],
    history: nextHistory,
    documentCheckpoint: checkpoint,
    importedCanonical: null,
    structuredFormat: null,
    sourceDirtyForTranslation: false,
    notice,
  }, freshSemantic(textDraft) as SemanticState);
}

export function replaceWithStructured(host: WorkbenchHost, pending: PendingStructuredImport): void {
  const { history: nextHistory, checkpoint } = host.pushDocumentUndo('import');
  const nextDraft: Draft = {
    source: pending.source,
    target: pending.target,
    direction: keptPick(host.getState()),
    alignments: pending.alignments,
  };
  host.replaceDocumentState({
    draft: nextDraft,
    choices: [],
    imported: [],
    reports: [],
    history: nextHistory,
    documentCheckpoint: checkpoint,
    importedCanonical: null,
    structuredFormat: pending.envelope,
    formatEnvelope: pending.formatEnvelope,
    paragraphProtection: [],
    sourceDirtyForTranslation: false,
    notice: pending.notice,
    workspaceMode: 'manuscript',
  }, freshSemantic(nextDraft) as SemanticState);
}

export async function setStructuredCsvColumns(
  host: WorkbenchHost,
  sourceColIndex: number,
  targetColIndex: number,
  options: { force?: boolean } = {},
): Promise<StructuredColumnChangeOutcome> {
  const attempt = ++host.rt.columnChangeAttempt;
  const state = host.getState();
  const current = state.structuredFormat;
  if (!current || (current.kind !== 'csv' && current.kind !== 'tsv')) return { status: 'error' };
  if (current.sourceColIndex === sourceColIndex && current.targetColIndex === targetColIndex) {
    return { status: 'unchanged' };
  }
  const mineGen = host.rt.docGeneration;
  const mineEpoch = host.rt.documentEpoch;
  const mineImport = host.rt.importAttempt;
  try {
    const next = await reconfigureCsvColumns(current, sourceColIndex, targetColIndex);
    const live = host.getState();
    if (
      host.rt.disposed
      || host.rt.columnChangeAttempt !== attempt
      || host.rt.importAttempt !== mineImport
      || host.rt.docGeneration !== mineGen
      || host.rt.documentEpoch !== mineEpoch
      || live.structuredFormat !== current
    ) {
      return { status: 'unchanged' };
    }
    const pendingStructured: PendingStructuredImport = {
      envelope: next.envelope,
      formatEnvelope: live.formatEnvelope ? formatEnvelopeOf(next.envelope, live.formatEnvelope.raw) : null,
      source: next.source,
      target: next.target,
      alignments: next.alignments,
      notice: 'structuredColumnsUpdated',
    };
    const hasUnsavedColumnEdits = !options.force && (
      live.draft.source !== current.initialSource
      || live.draft.target !== current.initialTarget
      || live.paragraphProtection.length > 0
      || live.entityProfiles.length > 0
      || live.choices.length > 0
      || live.reports.length > 0
      || live.semantic.decisions.length > 0
      || live.semantic.results.length > 0
      || longHoldsWork(live.semantic.long)
    );
    if (hasUnsavedColumnEdits) {
      return { status: 'needs_confirm', pendingStructured };
    }
    const { history: nextHistory, checkpoint } = host.pushDocumentUndo('replace');
    const nextDraft: Draft = {
      source: pendingStructured.source,
      target: pendingStructured.target,
      direction: keptPick(live),
      alignments: pendingStructured.alignments,
    };
    host.replaceDocumentState({
      draft: nextDraft,
      choices: [],
      imported: [],
      reports: [],
      history: nextHistory,
      documentCheckpoint: checkpoint,
      importedCanonical: null,
      structuredFormat: pendingStructured.envelope,
      formatEnvelope: pendingStructured.formatEnvelope,
      paragraphProtection: [],
      sourceDirtyForTranslation: false,
      notice: pendingStructured.notice,
      workspaceMode: 'manuscript',
    }, freshSemantic(nextDraft) as SemanticState);
    return { status: 'updated' };
  } catch (cause) {
    const live = host.getState();
    if (
      !host.rt.disposed
      && host.rt.columnChangeAttempt === attempt
      && host.rt.importAttempt === mineImport
      && host.rt.docGeneration === mineGen
      && host.rt.documentEpoch === mineEpoch
      && live.structuredFormat === current
    ) {
      host.setState({ error: errorFrom(cause, 'structured_invalid_csv') });
    }
    return { status: 'error' };
  }
}

export function replaceWithWorkfile(host: WorkbenchHost, pending: PendingWorkfile): void {
  const { history: nextHistory, checkpoint } = host.pushDocumentUndo('import');
  host.replaceDocumentState({
    draft: pending.draft,
    choices: pending.choices,
    imported: pending.choices,
    reports: pending.reports,
    history: nextHistory,
    documentCheckpoint: checkpoint,
    sourceDirtyForTranslation: false,
    importedCanonical: pending.importedBody,
    structuredFormat: pending.structuredFormat ?? null,
    formatEnvelope: pending.formatEnvelope ?? null,
    paragraphProtection: pending.paragraphProtection ? [...pending.paragraphProtection] : [],
    entityProfiles: pending.entityProfiles ? pending.entityProfiles.map(profile => ({ ...profile })) : [],
    notice: pending.notice ?? 'imported',
    workspaceMode: 'manuscript',
  }, pending.semantic);
}

export function clearDraft(host: WorkbenchHost): boolean {
  const { draft, choices, reports, semantic, paragraphProtection, formatEnvelope, entityProfiles } = host.getState();
  if (!workPresent(draft, choices, reports, semantic, paragraphProtection, formatEnvelope, entityProfiles)) return false;
  const { history: nextHistory, checkpoint } = host.pushDocumentUndo('clear');
  host.replaceDocumentState({
    draft: EMPTY_DRAFT,
    choices: [],
    imported: [],
    reports: [],
    history: nextHistory,
    documentCheckpoint: checkpoint,
    structuredFormat: null,
    formatEnvelope: null,
    paragraphProtection: [],
    entityProfiles: [],
    sourceDirtyForTranslation: false,
    notice: 'clearedDraft',
  }, emptySemantic() as SemanticState);
  return true;
}

export async function checkDocument(host: WorkbenchHost, withChoices = true, options: { reviewsClosed?: boolean } = {}): Promise<void> {
  const { draft, choices, imported, reports } = host.getState();
  const { source, target, alignments } = draft;
  const direction = directionOf(draft);
  const validInput = !!source.trim() && !!target.trim() && chars(source).length <= 2000 && chars(target).length <= 2000;
  if (!validInput || options.reviewsClosed) return;

  const latest = reports.at(-1) ?? null;
  const reconciled = reconcileChoices(choices, draft, latest, imported);
  const ready = reconciled.flatMap(item => (item.resolution ? [item.resolution] : []));

  host.discardInFlight();
  const mine = host.rt.docGeneration;
  const abort = new AbortController();
  host.rt.docAbort = abort;
  const resolutions = withChoices ? ready : [];
  const submitted = draft;
  host.setState({ phase: 'loading', notice: null, inFlight: true });

  const body = {
    source, target, direction, review_version: 'review-v2',
    ...(alignments === null ? {} : { alignments }),
    ...(resolutions.length && latest ? {
      resolutions,
      resolution_context: {
        source_revision: latest.report.source_revision,
        rule_version: latest.report.rule_version,
        dictionary_revision: latest.report.dictionary.revision,
        matcher_revision: latest.report.matcher_revision,
      },
    } : {}),
  };
  if (new TextEncoder().encode(JSON.stringify(body)).length > REVIEW_REQUEST_LIMIT) {
    if (host.rt.docAbort === abort) host.rt.docAbort = null;
    host.setState({ phase: 'error', error: { code: 'bodyTooLarge' }, inFlight: false });
    return;
  }

  try {
    const features = host.getState().capabilities === null && host.rt.capabilitiesPromise
      ? await host.requestFeatures()
      : host.reviewFeatures() ?? [];
    if (host.rt.disposed || abort.signal.aborted || host.rt.docGeneration !== mine) return;
    const { response, value } = await host.post('/api/reviews', body, { signal: abort.signal, reviewFeatures: features.length ? features : true });
    if (host.rt.disposed || abort.signal.aborted || host.rt.docGeneration !== mine) return;
    if (!response.ok) {
      const reason = value && typeof value === 'object' && 'reason' in value && typeof value.reason === 'string' ? value.reason : '';
      throw Object.assign(new Error(), { gahReason: reason, gahDetail: failureFields(response, value) });
    }
    if (!validReport(value, source, target, features.includes(REVIEW_FEATURE_AMBIGUOUS_MENTION) ? REPORT_V5 : REPORT_V4)) {
      throw Object.assign(new Error(), { gahCode: 'responseInvalid' });
    }
    const report = value as Report;
    if (report.rule_version !== 'review-v2'
      || !/^[0-9a-f]{64}$/u.test(report.matcher_revision ?? '')
      || report.source_revision !== await revisionOf(source)
      || report.target_revision !== await revisionOf(target)) {
      throw Object.assign(new Error(), { gahCode: 'responseBasisMismatch' });
    }
    if (host.rt.disposed || abort.signal.aborted || host.rt.docGeneration !== mine) return;
    const snapshot: Snapshot = { ...submitted, direction, report, trusted: true, resolutions };
    host.setState({
      reports: [...host.getState().reports.slice(-1), snapshot],
      phase: 'success',
      notice: 'checked',
      inFlight: false,
    });
    host.onPoolRefresh();
  } catch (cause) {
    if (!host.rt.disposed && !abort.signal.aborted && host.rt.docGeneration === mine) {
      const nextError: ErrorState = cause instanceof Error && 'gahReason' in cause
        ? { reason: String((cause as Error & { gahReason?: unknown }).gahReason), kind: 'review', ...detailOf(cause) }
        : cause instanceof Error && 'gahCode' in cause
          ? { code: String((cause as Error & { gahCode?: unknown }).gahCode) }
          : { code: thrownCode(cause) };
      host.setState({ phase: 'error', error: nextError, inFlight: false });
      host.onPoolRefresh();
    }
  } finally {
    if (host.rt.docAbort === abort) host.rt.docAbort = null;
  }
}

function commitCompletedTranslation(host: WorkbenchHost, pending: PendingCompletedTranslation): void {
  host.flushPendingLong();
  const { source, alignments, promptRefsOn, reply } = pending;
  const translated = reply.text;
  // What the translation was made into: the direction the service detected, else the one sent. Never stored as a pick.
  const translatedTo = pending.direction;
  const current = host.getState();
  const before = current.draft;
  const { history } = host.pushUndo();
  const translatedDraft: Draft = { ...before, target: translated, alignments: alignments === null ? null : [] };
  const { unit } = pending;
  const kind = reply.kind;
  const requestId = reply.request_id;
  const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = nextDraftRevisions(current, translatedDraft);
  const resolvedReferences = promptRefsOn ? resolvePromptReferences(reply.prompt_references, kind) : null;
  noteReplaced(translatedDraft, [{
    start: unit.core_start, end: unit.core_end, left: unit.at.start, right: unit.at.end,
    refs: refsFrom(resolvedReferences?.items, translatedTo), drafted: true,
  }]);
  const nextSemantic = mapSemanticEdit(current.semantic, before, translatedDraft) as SemanticState;
  host.rt.longSynced = { draft: translatedDraft, rev: ownershipRevision(translatedDraft) };
  const documentPromptReference: PromptReferenceRecord | null = promptRefsOn && resolvedReferences !== null ? {
    scope: 'document',
    segmentIndex: null,
    entryKind: current.workspaceMode === 'quick' ? 'quick' : 'single',
    translationKind: kind,
    sourceText: source,
    targetText: translated,
    sourceRevision: nextSourceRevision,
    targetRevision: nextTargetRevision,
    references: resolvedReferences,
    requestId,
  } : null;
  const tgtParas = segmentParagraphs(translated);
  host.setState({
    history,
    draft: translatedDraft,
    semantic: nextSemantic,
    paragraphProtection: [],
    untouchedMachineTargetSegments: Array.from({ length: tgtParas.length }, (_, i) => i),
    translating: false,
    translationStream: null,
    inFlight: false,
    sourceDirtyForTranslation: false,
    notice: alignments !== null ? 'editedAlignments' : current.workspaceMode === 'quick' ? null : 'translatedInReview',
    lastTranslation: {
      source, text: translated, kind, direction: translatedTo,
      dictionaryMiss: reply.dictionary_miss === true,
      requestId,
    },
    ...(documentPromptReference ? { documentPromptReference } : {}),
  });
  const refItems = resolvedReferences?.items ?? null;
  host.recordTranslationBaseline(translatedTo, source, {
    targetText: translated,
    promptReferences: refItems,
    origin: 'machine',
  });
  const srcParas = segmentParagraphs(source);
  if (srcParas.length > 1 && srcParas.length === tgtParas.length) {
    for (let i = 0; i < srcParas.length; i += 1) {
      host.recordTranslationBaseline(translatedTo, srcParas[i]!.text, {
        targetText: tgtParas[i]!.text,
        promptReferences: refItems,
        origin: 'machine',
      });
    }
  }
}

export function adoptPendingStreamTranslation(host: WorkbenchHost): boolean {
  const state = host.getState();
  const stream = state.translationStream;
  if (!stream || stream.status !== 'ready_unapplied' || !stream.pendingComplete) return false;
  if (stream.pendingComplete.source !== state.draft.source) {
    host.setState({ translationStream: null });
    return false;
  }
  commitCompletedTranslation(host, stream.pendingComplete);
  return true;
}

export function dismissTranslationStream(host: WorkbenchHost): void {
  abortActiveStream(host);
  if (host.getState().translationStream !== null) {
    host.setState({ translationStream: null });
  }
}

export function applyTargetSpansReplacement(
  host: WorkbenchHost,
  spans: readonly Span[],
  replacement: string,
): { appliedCount: number; firstSpan: Span | null } {
  const state = host.getState();
  const applied = applySelectedReplacements(state.draft.target, spans, replacement);
  if (!applied || applied.appliedCount === 0 || applied.nextText === state.draft.target) {
    return { appliedCount: 0, firstSpan: null };
  }
  editText(host, 'target', applied.nextText, {
    coalesce: false,
    changes: spans.map(span => ({ start: span.start, oldEnd: span.end, inserted: replacement })),
  });
  return { appliedCount: applied.appliedCount, firstSpan: applied.firstSpan };
}

export async function translateInReviewDocument(host: WorkbenchHost, options: { translationClosed?: boolean } = {}): Promise<void> {
  const state = host.getState();
  const { draft, phase, translating, tmPreparing, run, pairTranslating, sourceDirtyForTranslation } = state;
  const { source, target, alignments } = draft;
  const direction = directionOf(draft);
  if (
    !source.trim()
    || phase === 'loading'
    || translating
    || tmPreparing
    || isRunActive(run, pairTranslating)
    || options.translationClosed
  ) return;
  // Over 2,000 characters the same button runs the segment-by-segment translation. A translation the user may have
  // worked on is replaced only through replaceTranslationByRun, after the caller has asked.
  if (chars(source).length > 2000) {
    if (!target.trim()) await host.startTranslateRun();
    else if (state.lastTranslation?.text === target) await host.replaceTranslationByRun();
    return;
  }
  const tmEntries = host.currentTmEntries();
  if (
    state.workspaceMode === 'manuscript'
    && segmentParagraphs(source).length > 1
    && tmEntries.length > 0
  ) {
    if (!target.trim() && alignments === null) {
      await host.startTranslateRun();
      return;
    }
    if (sourceDirtyForTranslation && !!target.trim()) {
      const handled = await host.startIncrementalTmTranslateRun(draft, tmEntries, true, {
        requireReuse: true,
        stageUntilFirstSuccess: true,
      });
      if (handled) return;
    }
  }

  host.discardInFlight();
  const mine = host.rt.docGeneration;
  const startEpoch = host.rt.documentEpoch;
  const startTargetRevision = host.getState().targetRevision;
  const abort = new AbortController();
  host.rt.docAbort = abort;
  // Registered before anything is awaited: an edit of the translation from here on keeps the request and is never overwritten.
  const tracker: ActiveTranslationStream = {
    abort, generation: mine, epoch: startEpoch, source, startTargetRevision, userEditedTarget: false, receivedAnySegment: false,
  };
  host.rt.activeStream = tracker;
  host.setState({ translating: true, translationStream: null, notice: null, contextTrimmed: false, inFlight: true, tmReceipt: null });
  const startedAt = host.clock.now();
  // Over the box, also when it holds an older translation: the draft is what that translation is about to become.
  const liveDraft = draftSlot(host, 0);
  const auto = host.getState().workspaceMode === 'quick' && draft.direction === null;
  const gone = () => host.rt.disposed || abort.signal.aborted || host.rt.docGeneration !== mine
    || host.rt.documentEpoch !== startEpoch || host.getState().draft.source !== source;
  const userEdited = () => tracker.userEditedTarget || host.getState().targetRevision !== startTargetRevision;
  const failed = (reason: string, detail: object) => Object.assign(new Error(), { gahReason: reason, gahDetail: detail });
  try {
    const blocked = await documentBlocker(host, source);
    if (gone()) return;
    if (blocked) throw failed(blocked, {});
    const body = documentBody(host, {
      draft: host.getState().draft, ...(auto ? {} : { to: direction }), scope: null, done: [], drafts: true,
    });
    let view: TranslationStreamState = {
      status: 'streaming',
      source,
      direction,
      totalSegments: 1,
      completedSegments: 0,
      stage: 'connecting',
      previewText: '',
      userEditedTarget: userEdited(),
      requestId: null,
      pendingComplete: null,
    };
    const show = (patch: Partial<TranslationStreamState>) => {
      if (gone()) return;
      view = { ...view, ...patch, userEditedTarget: userEdited() };
      host.setState({ translationStream: view });
    };
    show({});
    const sourceChars = chars(source);
    // Core trims a draft; the checked text keeps the source's leading blank lines.
    const lead = source.slice(0, source.length - source.trimStart().length);
    const result = await translateDocument(host.streamPost, body, abort.signal, {
      start: event => show({ direction: event.direction, totalSegments: Math.max(1, event.units), stage: 'starting', requestId: event.request_id }),
      unit: () => show({ stage: 'translating' }),
      draft: text => { if (!gone()) liveDraft.write(lead + text); },
    });
    if (gone()) return;
    liveDraft.clear();
    if (!result.ok) {
      const reason = typeof result.body?.reason === 'string' ? result.body.reason : '';
      throw failed(reason, failureFields(result.response, result.body));
    }
    const { segment, start } = result;
    if (!segment) throw new Error();
    const head = sourceChars.slice(0, segment.core_start).join('');
    const text = head + segment.text + sourceChars.slice(segment.core_end).join('');
    const at = chars(head).length;
    const kind = segment.kind === 'noop' || segment.kind === 'exact' || segment.kind === 'fuzzy' || segment.kind === 'llm' ? segment.kind : null;
    const known = host.getState();
    const pending: PendingCompletedTranslation = {
      source,
      direction: start.direction,
      alignments,
      promptRefsOn: promptReferencesOn(known),
      unit: { core_start: segment.core_start, core_end: segment.core_end, at: { start: at, end: at + chars(segment.text).length } },
      reply: {
        text,
        kind,
        direction: start.direction,
        dictionary_miss: segment.dictionary_miss === true,
        request_id: start.request_id || null,
        prompt_references: segment.prompt_references,
      },
    };
    if (userEdited()) {
      // Never silently overwrite what the user typed into the translation meanwhile.
      host.setState({
        translating: false,
        inFlight: false,
        translationStream: {
          ...view,
          status: 'ready_unapplied',
          stage: 'complete',
          completedSegments: view.totalSegments,
          previewText: text,
          userEditedTarget: true,
          requestId: pending.reply.request_id,
          pendingComplete: pending,
        },
      });
    } else {
      commitCompletedTranslation(host, pending);
    }
    host.onPoolRefresh();
  } catch (cause) {
    if (!host.rt.disposed && !abort.signal.aborted && host.rt.docGeneration === mine) {
      const nextError: ErrorState = cause instanceof Error && 'gahReason' in cause
        ? { reason: String((cause as Error & { gahReason?: unknown }).gahReason), kind: 'translation', ...detailOf(cause),
          waitedSeconds: Math.max(0, Math.round((host.clock.now() - startedAt) / 1000)) }
        : { code: thrownCode(cause) };
      host.setState({ translating: false, translationStream: null, inFlight: false, error: nextError });
      host.onPoolRefresh();
    }
  } finally {
    liveDraft.clear();
    if (host.rt.activeStream && host.rt.activeStream.abort === abort) host.rt.activeStream = null;
    if (host.rt.docAbort === abort) host.rt.docAbort = null;
  }
}
