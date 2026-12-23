// Document-level editing, choices, undo/redo, target revision, and single-request
// check/translate operations for WorkbenchController. Zero React imports.
import type { EditRangeHint } from './editor-coords.ts';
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
import { CAPABILITY_TRANSLATION_STREAM } from './knowledge-inspect.js';
import { CAPABILITY_PROMPT_REFERENCES } from './knowledge-query.js';
import { applySelectedReplacements } from './content-intent.ts';
import {
  assembleStreamPreview,
  consumeTranslationStream,
  type TranslationStreamCompleteEvent,
  type TranslationStreamErrorEvent,
  type TranslationStreamSegmentEvent,
} from './translation-stream.ts';
import { highlightSegments, revisionOf } from './review-report.js';
import { diffSplice, fitRequestBody } from './semantic-run.js';
import { emptySemantic, freshSemantic, longHoldsWork, mapSemanticEdit } from './semantic-state.js';
import { reconfigureCsvColumns } from './structured-formats.ts';
import { formatEnvelopeOf, paragraphProtectionNeeded, remapParagraphProtection } from './workbench-protection.ts';
import { spliceOccurrence } from './target-revision.js';
import { inferAutoTranslationDirection } from './termbase.ts';
import { applySegmentSuggestionResult, segmentParagraphs, type TmApplySegmentResult } from './tm-segment.ts';
import { remapUntouchedMachineTargetParagraphs } from './workbench-segment-filter.ts';
import { buildUserMemoryContext } from './workbench-tm-translate.ts';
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
  resolvePromptReferences,
  translationRequestFlags,
  workPresent,
  type PendingCompletedTranslation,
  type TranslationStreamState,
  type UndoEntry,
  type WorkbenchHost,
  type WorkbenchSnapshot,
} from './workbench-store.ts';
import { REVIEW_REQUEST_LIMIT } from './workbench-transport.ts';

function abortActiveStream(host: WorkbenchHost): void {
  if (host.rt.activeStream) {
    host.rt.activeStream.abort.abort();
    host.rt.activeStream = null;
  }
}

/**
 * Manuscript review has no "automatic" entry in its direction select. Until a direction is picked for this
 * manuscript, it follows the source language, as quick translation would.
 */
export function followedDirection(follow: boolean, source: string, current: Draft['direction']): Draft['direction'] {
  return follow && source.trim() ? inferAutoTranslationDirection(source) : current;
}

/** A new text follows its own language, unless it arrives under an explicit quick-translation choice. */
export function newTextDirection(
  state: Pick<WorkbenchSnapshot, 'workspaceMode' | 'autoDirection'>,
  source: string,
  current: Draft['direction'],
): { direction: Draft['direction']; directionPicked: boolean } {
  const directionPicked = state.workspaceMode === 'quick' && !state.autoDirection;
  return { directionPicked, direction: followedDirection(!directionPicked, source, current) };
}

/** A restored draft whose direction differs from its source language had that direction picked. */
function restoredPick(draft: Draft): boolean {
  return followedDirection(true, draft.source, draft.direction) !== draft.direction;
}

export function editDraft(host: WorkbenchHost, next: Draft, message: NoticeState = ''): void {
  const state = host.getState();
  const before = state.draft;
  const { history } = host.pushUndo();
  abortActiveStream(host);
  host.rt.docAbort?.abort();
  host.rt.docAbort = null;
  host.rt.docGeneration += 1;
  const nextSemantic = mapSemanticEdit(state.semantic, before, next) as SemanticState;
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
  options: { composing?: boolean; coalesce?: boolean; range?: EditRangeHint } = {},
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
  // Pasting over the whole source, or clearing it, ends that text; so does any quick-translation edit.
  const replacedAll = side === 'source' && !!before.source && (rangeHint
    ? rangeHint.fromUtf16 === 0 && rangeHint.oldToUtf16 === before.source.length
    : splice?.start === 0 && splice.oldEnd === chars(before.source).length);
  const directionPicked = state.directionPicked
    && !(side === 'source' && (replacedAll || !value.trim() || state.workspaceMode === 'quick'));
  // A new source sets the direction even beside an old translation, but not from its first typed character;
  // further typing only while nothing depends on the direction.
  const newText = (!before.source.trim() || replacedAll) && value.trim().length > 1;
  const direction = side === 'source' && state.workspaceMode === 'manuscript'
    && (newText || (!draft.target.trim() && !draft.alignments?.length))
    ? followedDirection(!directionPicked, value, draft.direction)
    : draft.direction;
  const next: Draft = { ...draft, [side]: value, direction, alignments: remap.alignments };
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
  const nextSemantic = mapSemanticEdit(fromBase ? open.semantic : state.semantic, semanticBefore, next, splices) as SemanticState;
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
    directionPicked,
    notice: message,
    contextTrimmed: false,
    tmReceipt: null,
  });
}

export function setDirection(host: WorkbenchHost, direction: 'en' | 'zh'): void {
  const { draft } = host.getState();
  editDraft(host, { ...draft, direction, alignments: draft.alignments === null ? null : [] }, 'directionChanged');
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
  editDraft(host, { ...draft, alignments: next }, 'alignmentRecorded');
  return true;
}

export function clearAlignments(host: WorkbenchHost): void {
  editDraft(host, { ...host.getState().draft, alignments: [] }, 'alignmentsCleared');
}

export function resetAlignments(host: WorkbenchHost): void {
  editDraft(host, { ...host.getState().draft, alignments: null }, 'alignmentsReset');
}

export function removeAlignment(host: WorkbenchHost, index: number): void {
  const { draft } = host.getState();
  if (!draft.alignments) return;
  editDraft(host, { ...draft, alignments: draft.alignments.filter((_, j) => index !== j) }, 'alignmentRemoved');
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
  host.recordTranslationBaseline(draft.direction, segmentSourceText, {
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
  const sourceCompatible = !!latest?.trusted && latest.source === draft.source && latest.direction === draft.direction;
  if (!sourceCompatible || !latest) return;
  const span = recoverSpan(latest.source, finding.source_span, draft.source);
  if (!span) return;
  const selected = makeChoice({
    source: draft.source, direction: draft.direction, alignments: draft.alignments,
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
  const sourceCompatible = !!latest?.trusted && latest.source === draft.source && latest.direction === draft.direction;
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
    && latest.source === draft.source && latest.target === draft.target && latest.direction === draft.direction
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
  const replacement = input.draft.direction === 'en' ? input.candidate.en : input.candidate.zh;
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
  const sourceCompatible = !!latest?.trusted && latest.source === draft.source && latest.direction === draft.direction;
  if (!latest || latest.target !== draft.target || !sourceCompatible || !finding.target_span) return;
  const parts = highlightSegments(draft.target, finding.target_span);
  const forms = finding.candidates.flatMap(c => [c.zh, c.en]);
  if (!parts || !forms.includes(finding.target_span.text)) return;
  const replacement = draft.direction === 'en' ? candidate.en : candidate.zh;
  const result = spliceOccurrence(draft.target, finding.target_span.text, finding.target_span, replacement);
  if (result.error === 'revisionTooLong') host.setState({ notice: 'revisionTooLong' });
  if (result.target !== undefined) {
    commitTargetSplice(host, result.target, finding.target_span.start, finding.target_span.end, chars(replacement).length);
  }
}

function applyStep(host: WorkbenchHost, patch: Partial<WorkbenchSnapshot>, step: UndoEntry): void {
  if (step.replacedDocument) {
    host.replaceDocumentState(patch.draft ? { ...patch, directionPicked: restoredPick(patch.draft) } : patch, step.semantic);
    return;
  }
  abortActiveStream(host);
  host.rt.docAbort?.abort();
  host.rt.docAbort = null;
  host.rt.docGeneration += 1;
  host.setState({
    ...patch,
    ...(patch.draft ? { directionPicked: host.getState().directionPicked || restoredPick(patch.draft) } : {}),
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
}

export function undoStep(host: WorkbenchHost): void {
  host.rt.activeTypingTx = null;
  host.rt.composition = null;
  const state = host.getState();
  const last = state.history.at(-1) as UndoEntry | undefined;
  if (!last) return;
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
    directionPicked: restoredPick(restored.draft),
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
  const { direction, directionPicked } = newTextDirection(host.getState(), text, host.getState().draft.direction);
  const textDraft: Draft = { source: text, target: '', direction, alignments: null };
  host.replaceDocumentState({
    draft: textDraft,
    directionPicked,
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
  const { direction, directionPicked } = newTextDirection(host.getState(), pending.source, host.getState().draft.direction);
  const nextDraft: Draft = {
    source: pending.source,
    target: pending.target,
    direction,
    alignments: pending.alignments,
  };
  host.replaceDocumentState({
    draft: nextDraft,
    directionPicked,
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
    const { direction, directionPicked } = newTextDirection(live, pendingStructured.source, live.draft.direction);
    const nextDraft: Draft = {
      source: pendingStructured.source,
      target: pendingStructured.target,
      direction,
      alignments: pendingStructured.alignments,
    };
    host.replaceDocumentState({
      draft: nextDraft,
      directionPicked,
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
    // The saved file's direction is this manuscript's own choice.
    directionPicked: true,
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
  const { source, target, direction, alignments } = draft;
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
    const snapshot: Snapshot = { ...submitted, report, trusted: true, resolutions };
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
          : { code: 'requestFailed' };
      host.setState({ phase: 'error', error: nextError, inFlight: false });
      host.onPoolRefresh();
    }
  } finally {
    if (host.rt.docAbort === abort) host.rt.docAbort = null;
  }
}

function commitCompletedTranslation(host: WorkbenchHost, pending: PendingCompletedTranslation): void {
  const { source, auto, alignments, promptRefsOn, reply } = pending;
  const translated = reply.text;
  const replied = reply.direction === 'en' || reply.direction === 'zh' ? reply.direction : null;
  const current = host.getState();
  const before = current.draft;
  const nextDirection = auto && replied ? replied : before.direction;
  const { history } = host.pushUndo();
  const translatedDraft: Draft = { ...before, target: translated, direction: nextDirection, alignments: alignments === null ? null : [] };
  const nextSemantic = mapSemanticEdit(current.semantic, before, translatedDraft) as SemanticState;
  const kind = reply.kind;
  const requestId = reply.request_id;
  const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = nextDraftRevisions(current, translatedDraft);
  const resolvedReferences = promptRefsOn ? resolvePromptReferences(reply.prompt_references, kind) : null;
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
      source, text: translated, kind, direction: nextDirection,
      dictionaryMiss: reply.dictionary_miss === true,
      requestId,
    },
    ...(documentPromptReference ? { documentPromptReference } : {}),
  });
  const refItems = resolvedReferences?.items ?? null;
  host.recordTranslationBaseline(nextDirection, source, {
    targetText: translated,
    promptReferences: refItems,
    origin: 'machine',
  });
  const srcParas = segmentParagraphs(source);
  if (srcParas.length > 1 && srcParas.length === tgtParas.length) {
    for (let i = 0; i < srcParas.length; i += 1) {
      host.recordTranslationBaseline(nextDirection, srcParas[i]!.text, {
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
  editText(host, 'target', applied.nextText, { coalesce: false });
  return { appliedCount: applied.appliedCount, firstSpan: applied.firstSpan };
}

function isStreamFallbackReason(status: number, reason: string): boolean {
  return status === 404
    || status === 405
    || reason === 'translation_stream_unavailable'
    || reason === 'upstream_not_found';
}

export async function translateInReviewDocument(host: WorkbenchHost, options: { translationClosed?: boolean } = {}): Promise<void> {
  const state = host.getState();
  const { draft, phase, translating, tmPreparing, run, pairTranslating, sourceDirtyForTranslation } = state;
  const { source, target, direction, alignments } = draft;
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
  // Register stream edit-protection BEFORE any async capability/context/stream request
  // whenever streaming may be used, so manual target edits before SSE headers arrive never
  // abort the in-flight translation and stay protected across stream and fallback paths.
  const preCaps = host.getState().capabilities;
  const activeStream = preCaps === null || preCaps.includes(CAPABILITY_TRANSLATION_STREAM)
    ? {
        abort,
        generation: mine,
        epoch: startEpoch,
        source,
        startTargetRevision,
        userEditedTarget: false,
        receivedAnySegment: false,
      }
    : null;
  if (activeStream) host.rt.activeStream = activeStream;
  host.setState({ translating: true, translationStream: null, notice: null, contextTrimmed: false, inFlight: true, tmReceipt: null });
  const startedAt = host.clock.now();

  const auto = host.getState().workspaceMode === 'quick' && host.getState().autoDirection;
  try {
    const known = host.getState().capabilities ?? await (host.rt.capabilitiesPromise ?? Promise.resolve([]));
    if (host.rt.disposed || abort.signal.aborted || host.rt.docGeneration !== mine || host.rt.documentEpoch !== startEpoch) return;
    const beforePost = host.getState();
    const { contextOn, retrievalOn, userMemoryContextOn, longDocLedgerOn, promptRefsOn } = translationRequestFlags(known, beforePost.includePromptReferences);
    const effectiveDirection = auto ? inferAutoTranslationDirection(source) : direction;
    const userMemory = userMemoryContextOn
      ? await buildUserMemoryContext(host, {
          coreText: source,
          direction: effectiveDirection,
          longDocLedger: longDocLedgerOn,
        })
      : {};
    if (host.rt.disposed || abort.signal.aborted || host.rt.docGeneration !== mine || host.rt.documentEpoch !== startEpoch) return;
    const prePostState = host.getState();
    if (!prePostState.sendUserMemoryReferences) {
      delete userMemory.user_glossary_references;
      delete userMemory.memory_references;
    }
    if (!prePostState.usePrecedents) {
      delete userMemory.document_anchor;
    }
    const context = contextOn
      ? {
          context: {
            ...userMemory,
            ...(retrievalOn ? { retrieval_mode: beforePost.retrievalMode } : {}),
          },
        }
      : {};
    const rawBody = {
      text: source,
      ...(auto ? {} : { to: direction }),
      ...context,
      ...(promptRefsOn ? { include_prompt_references: true } : {}),
    };
    const fitted = fitRequestBody(rawBody);
    if (!fitted.fits) {
      host.setState({ translating: false, inFlight: false, error: { reason: 'site_request_too_large' } });
      return;
    }
    if (fitted.contextTrimmed) host.setState({ contextTrimmed: true });
    const body = fitted.body;

    // Progressive SSE streaming path when backend advertises `translation-stream-v1`.
    if (known.includes(CAPABILITY_TRANSLATION_STREAM)) {
      const streamTracker = activeStream ?? {
        abort,
        generation: mine,
        epoch: startEpoch,
        source,
        startTargetRevision,
        userEditedTarget: host.getState().targetRevision !== startTargetRevision,
        receivedAnySegment: false,
      };
      host.rt.activeStream = streamTracker;
      let shouldFallbackToSync = false;
      let response: Response | null = null;
      try {
        response = await host.streamPost('/api/translations/stream', body, { signal: abort.signal });
      } catch (cause) {
        if (host.rt.disposed || abort.signal.aborted || host.rt.docGeneration !== mine || host.rt.documentEpoch !== startEpoch) return;
        throw cause;
      }
      if (host.rt.disposed || abort.signal.aborted || host.rt.docGeneration !== mine || host.rt.documentEpoch !== startEpoch) return;

      const contentType = (response.headers.get('content-type') ?? '').split(';', 1)[0]!.trim().toLowerCase();
      if (!response.ok) {
        let value: unknown = null;
        try { value = await response.json(); } catch { value = null; }
        const reason = value && typeof value === 'object' && 'reason' in value && typeof (value as { reason?: unknown }).reason === 'string'
          ? String((value as { reason: string }).reason) : '';
        if (isStreamFallbackReason(response.status, reason)) {
          shouldFallbackToSync = true;
        } else {
          throw Object.assign(new Error(), { gahReason: reason, gahDetail: failureFields(response, value) });
        }
      } else if (contentType !== 'text/event-stream' || !response.body) {
        shouldFallbackToSync = true;
      }

      if (!shouldFallbackToSync && response) {
        const segmentMap = new Map<number, TranslationStreamSegmentEvent>();
        let streamView: TranslationStreamState = {
          status: 'streaming',
          source,
          direction: effectiveDirection,
          totalSegments: 1,
          completedSegments: 0,
          stage: 'connecting',
          spans: [],
          segments: [],
          previewText: '',
          userEditedTarget: streamTracker.userEditedTarget || host.getState().targetRevision !== streamTracker.startTargetRevision,
          errorCode: null,
          errorMessage: null,
          retryable: false,
          requestId: null,
          pendingComplete: null,
        };
        host.setState({ translationStream: streamView });

        let completedEvent: TranslationStreamCompleteEvent | null = null;
        let errorEvent: TranslationStreamErrorEvent | null = null;
        let streamReadError = false;

        try {
          await consumeTranslationStream(response, {
            signal: abort.signal,
            onEvent: event => {
              if (
                host.rt.disposed
                || abort.signal.aborted
                || host.rt.docGeneration !== mine
                || host.rt.documentEpoch !== startEpoch
                || host.getState().draft.source !== source
              ) return;
              if (event.type === 'start') {
                streamView = {
                  ...streamView,
                  direction: event.direction,
                  totalSegments: event.total_segments,
                  completedSegments: 0,
                  stage: 'starting',
                  spans: event.segments,
                  requestId: event.request_id,
                  userEditedTarget: streamTracker.userEditedTarget,
                };
                host.setState({ translationStream: streamView });
              } else if (event.type === 'progress') {
                streamView = {
                  ...streamView,
                  completedSegments: event.completed_segments,
                  totalSegments: event.total_segments,
                  stage: event.stage,
                  userEditedTarget: streamTracker.userEditedTarget,
                };
                host.setState({ translationStream: streamView });
              } else if (event.type === 'segment') {
                streamTracker.receivedAnySegment = true;
                segmentMap.set(event.index, event);
                const ordered = [...segmentMap.values()].sort((a, b) => a.index - b.index);
                streamView = {
                  ...streamView,
                  segments: ordered,
                  completedSegments: Math.max(streamView.completedSegments, ordered.length),
                  previewText: assembleStreamPreview(ordered, source),
                  userEditedTarget: streamTracker.userEditedTarget,
                };
                host.setState({ translationStream: streamView });
              } else if (event.type === 'complete') {
                completedEvent = event;
              } else if (event.type === 'error') {
                errorEvent = event;
              }
            },
          });
        } catch {
          streamReadError = true;
        }

        if (
          host.rt.disposed
          || abort.signal.aborted
          || host.rt.docGeneration !== mine
          || host.rt.documentEpoch !== startEpoch
          || host.getState().draft.source !== source
        ) {
          return;
        }

        const terminalComplete = completedEvent as TranslationStreamCompleteEvent | null;
        if (terminalComplete !== null) {
          const kind = terminalComplete.kind === 'noop'
            || terminalComplete.kind === 'exact'
            || terminalComplete.kind === 'fuzzy'
            || terminalComplete.kind === 'llm'
            ? terminalComplete.kind
            : null;
          const pending: PendingCompletedTranslation = {
            source,
            direction: terminalComplete.direction,
            auto,
            alignments,
            promptRefsOn,
            reply: {
              text: terminalComplete.text,
              kind,
              direction: terminalComplete.direction,
              dictionary_miss: terminalComplete.dictionary_miss === true,
              request_id: terminalComplete.request_id || streamView.requestId,
              prompt_references: terminalComplete.prompt_references,
            },
          };
          const live = host.getState();
          const userEdited = streamTracker.userEditedTarget || live.targetRevision !== streamTracker.startTargetRevision;
          if (!userEdited) {
            commitCompletedTranslation(host, pending);
          } else {
            // Hard invariant: never silently overwrite manual target edits made during streaming.
            host.setState({
              translating: false,
              inFlight: false,
              translationStream: {
                ...streamView,
                status: 'ready_unapplied',
                stage: 'complete',
                completedSegments: streamView.totalSegments,
                previewText: terminalComplete.text,
                userEditedTarget: true,
                requestId: pending.reply.request_id,
                pendingComplete: pending,
              },
            });
          }
          host.onPoolRefresh();
          return;
        }

        const terminalError = errorEvent as TranslationStreamErrorEvent | null;
        if (streamTracker.receivedAnySegment) {
          // Hard invariant: once the first segment has arrived, NEVER auto-fallback to /api/translations.
          host.setState({
            translating: false,
            inFlight: false,
            translationStream: {
              ...streamView,
              status: 'incomplete',
              stage: 'error',
              errorCode: terminalError?.code ?? (streamReadError ? 'stream_interrupted' : 'stream_incomplete'),
              errorMessage: terminalError?.message ?? null,
              retryable: terminalError?.retryable ?? true,
              requestId: terminalError?.request_id ?? streamView.requestId,
              pendingComplete: null,
            },
          });
          host.onPoolRefresh();
          return;
        }

        if (terminalError && terminalError.code === 'translation_stream_unavailable') {
          shouldFallbackToSync = true;
          host.setState({ translationStream: null });
        } else {
          const reason = terminalError?.code ?? '';
          host.setState({
            translating: false,
            translationStream: null,
            inFlight: false,
            error: reason
              ? {
                  reason,
                  kind: 'translation',
                  ...(terminalError?.request_id ? { requestId: terminalError.request_id } : {}),
                  waitedSeconds: Math.max(0, Math.round((host.clock.now() - startedAt) / 1000)),
                }
              : { code: 'requestFailed' },
          });
          host.onPoolRefresh();
          return;
        }
      }
    }

    const { response, value } = await host.post('/api/translations', body, { signal: abort.signal });
    if (host.rt.disposed || abort.signal.aborted || host.rt.docGeneration !== mine || host.rt.documentEpoch !== startEpoch) return;
    if (!response.ok || !value || typeof value !== 'object' || typeof (value as { text?: unknown }).text !== 'string') {
      const reason = value && typeof value === 'object' && 'reason' in value && typeof (value as { reason?: unknown }).reason === 'string'
        ? String((value as { reason: string }).reason) : '';
      throw Object.assign(new Error(), { gahReason: reason, gahDetail: failureFields(response, value) });
    }
    const reply = value as {
      text: string;
      kind?: unknown;
      direction?: unknown;
      dictionary_miss?: unknown;
      request_id?: unknown;
      prompt_references?: unknown;
    };
    const replied = reply.direction === 'en' || reply.direction === 'zh' ? reply.direction : null;
    const kind = reply.kind === 'noop' || reply.kind === 'exact' || reply.kind === 'fuzzy' || reply.kind === 'llm' ? reply.kind : null;
    const requestId = typeof reply.request_id === 'string' && reply.request_id ? reply.request_id : null;
    const pending: PendingCompletedTranslation = {
      source,
      direction: replied ?? direction,
      auto,
      alignments,
      promptRefsOn,
      reply: {
        text: reply.text,
        kind,
        direction: replied,
        dictionary_miss: reply.dictionary_miss === true,
        request_id: requestId,
        prompt_references: reply.prompt_references,
      },
    };
    const liveAfterSync = host.getState();
    const userEditedDuringFallback = Boolean(
      activeStream && (activeStream.userEditedTarget || liveAfterSync.targetRevision !== activeStream.startTargetRevision),
    );
    if (userEditedDuringFallback) {
      host.setState({
        translating: false,
        inFlight: false,
        translationStream: {
          status: 'ready_unapplied',
          source,
          direction: pending.direction,
          totalSegments: 1,
          completedSegments: 1,
          stage: 'complete',
          spans: [{ index: 0, start: 0, end: chars(source).length }],
          segments: [],
          previewText: reply.text,
          userEditedTarget: true,
          errorCode: null,
          errorMessage: null,
          retryable: false,
          requestId,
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
        : { code: 'requestFailed' };
      host.setState({ translating: false, translationStream: null, inFlight: false, error: nextError });
      host.onPoolRefresh();
    }
  } finally {
    if (host.rt.activeStream && host.rt.activeStream.abort === abort) host.rt.activeStream = null;
    if (host.rt.docAbort === abort) host.rt.docAbort = null;
  }
}
