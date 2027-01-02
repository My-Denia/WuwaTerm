// Pure, React-free shallow equality comparator and narrow selectors for fine-grained workbench subscriptions.
import { directionOf } from './direction.js';
import {
  hasSourceContent, hasSourceText, hasTargetContent, hasTargetText, isTranslated, projection, sourceChars, summary,
} from './draft-ownership.ts';
import { isLong } from './long-review.ts';
import { basisOf, sameBasis } from './manuscript.js';
import type { Draft } from './workbench-model.ts';
import type { WorkbenchController, WorkbenchSnapshot } from './workbench-controller.ts';
import { isRunActive, workPresent } from './workbench-store.ts';
import { resumableTranslate } from './workbench-tm-translate.ts';

export function shallowEqual<T>(a: T, b: T): boolean {
  if (Object.is(a, b)) return true;
  if (typeof a !== 'object' || a === null || typeof b !== 'object' || b === null) return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) if (!Object.is(a[i], b[i])) return false;
    return true;
  }
  const objA = a as Record<string, unknown>, objB = b as Record<string, unknown>;
  const keysA = Object.keys(objA);
  if (keysA.length !== Object.keys(objB).length) return false;
  for (let i = 0; i < keysA.length; i += 1) {
    const key = keysA[i]!;
    if (!Object.prototype.hasOwnProperty.call(objB, key) || !Object.is(objA[key], objB[key])) return false;
  }
  return true;
}

export function isLargeManuscript(draft: Pick<Draft, 'source' | 'target' | 'alignments'>): boolean {
  const view = summary(draft);
  if (!view) return draft.source.length + draft.target.length > 16_384;
  return view.info.segmented || view.stats.total > 16 || view.stats.source_utf16 + view.stats.target_utf16 > 16_384;
}

export function selectWorkspaceCore(s: WorkbenchSnapshot) {
  const latestReport = s.reports.at(-1) ?? null;
  return {
    hasSource: hasSourceText(s.draft), hasTarget: hasTargetText(s.draft),
    hasSourceContent: hasSourceContent(s.draft), hasTargetContent: hasTargetContent(s.draft),
    long: isLong(s.draft),
    holdsWork: workPresent(s.draft, s.choices, s.reports, s.semantic, s.formatEnvelope, s.entityProfiles),
    direction: directionOf(s.draft), autoDirection: s.draft.direction === null,
    workspaceMode: s.workspaceMode, resetSignal: s.resetSignal, documentEpoch: s.documentEpoch,
    phase: s.phase, translating: s.translating, inFlight: s.inFlight, notice: s.notice,
    contextTrimmed: s.contextTrimmed, error: s.error,
    sourceLengthForError: s.error?.kind ? sourceChars(s.draft) : 0,
    runActive: isRunActive(s.run, s.pairTranslating), latestReport,
    basisChanged: !!latestReport?.trusted && s.choices.some(choice => !sameBasis(choice.basis, basisOf(latestReport.report))),
    capabilities: s.capabilities, importedCanonical: s.importedCanonical, downloadedCanonical: s.downloadedCanonical,
    structuredFormat: s.structuredFormat, subtitleQaPresetChoice: s.subtitleQaPresetChoice,
    autoPropagateOnConfirm: s.autoPropagateOnConfirm,
  };
}

export function selectEditorPaneSnapshot(s: WorkbenchSnapshot) {
  const hasSourceContentVal = hasSourceContent(s.draft);
  const hasTargetContentVal = hasTargetContent(s.draft);
  const view = summary(s.draft);
  return {
    capabilities: s.capabilities, includePromptReferences: s.includePromptReferences,
    sendUserMemoryReferences: s.sendUserMemoryReferences, usePrecedents: s.usePrecedents,
    hasSource: hasSourceText(s.draft), hasTarget: hasTargetText(s.draft),
    hasSourceContent: hasSourceContentVal, hasTargetContent: hasTargetContentVal,
    longSource: sourceChars(s.draft) > 2000,
    draftDirection: s.draft.direction, effectiveDirection: directionOf(s.draft),
    deliveryCheck: view?.deliveryCheck ?? null, deliveryCheckSingle: (view?.info.count ?? 0) === 1,
    quickResumeCandidate: s.workspaceMode === 'quick' && hasTargetContentVal && (view?.info.count ?? 0) > 1 && !!resumableTranslate(s.draft),
    quickReply: s.quickReply, hasLatestReport: s.reports.length > 0, canUndo: s.history.length > 0,
    canUndoAutoPropagate: s.lastAutoPropagate?.undoSerial != null && s.history.at(-1)?.serial === s.lastAutoPropagate.undoSerial,
    documentCheckpoint: s.documentCheckpoint, phase: s.phase, translating: s.translating, tmPreparing: s.tmPreparing,
    error: s.error, translationStream: s.translationStream, redoCount: s.redoCount, structuredFormat: s.structuredFormat,
    lastAutoPropagate: s.lastAutoPropagate, resetSignal: s.resetSignal,
    hasDocumentPromptReference: s.documentPromptReference !== null,
  };
}

export function selectTranslateRun(doc: WorkbenchController, s: WorkbenchSnapshot) {
  const hasTarget = hasTargetContent(s.draft);
  const view = summary(s.draft);
  return {
    hasSource: hasSourceContent(s.draft), hasTarget,
    sourceOver2000: sourceChars(s.draft) > 2000, long: isLong(s.draft),
    resumable: hasTarget && (view ? view.info.resumable : projection(s.draft).info.resumable),
    translated: view ? (!view.info.pending && !view.deliveryCheck) : isTranslated(s.draft),
    canResumeRun: doc.canResumeTranslateRun(),
    runMatches: s.run.kind === 'translate' && doc.translateRunMatches(),
    quickReply: s.quickReply, run: s.run, now: s.run.phase === 'waiting' ? s.now : 0,
    pairTranslating: s.pairTranslating, tmPreparing: s.tmPreparing, resetSignal: s.resetSignal,
  };
}

export function hasNonTypingReviewChange(prev: WorkbenchSnapshot, next: WorkbenchSnapshot): boolean {
  if (prev === next) return false;
  if (
    prev.documentEpoch !== next.documentEpoch || prev.resetSignal !== next.resetSignal
    || prev.reports !== next.reports || prev.choices !== next.choices || prev.imported !== next.imported
    || prev.structure !== next.structure || prev.targetedReview !== next.targetedReview
    || prev.basis !== next.basis || prev.capabilities !== next.capabilities || prev.phase !== next.phase
    || prev.inFlight !== next.inFlight || prev.translating !== next.translating || prev.tmPreparing !== next.tmPreparing
    || prev.run !== next.run || (next.run.phase === 'waiting' && prev.now !== next.now)
    || prev.pairTranslating !== next.pairTranslating || prev.structuredFormat !== next.structuredFormat
    || prev.subtitleQa !== next.subtitleQa || prev.subtitleQaPresetChoice !== next.subtitleQaPresetChoice
    || prev.segmentPromptReferences !== next.segmentPromptReferences
    || prev.documentPromptReference !== next.documentPromptReference
    || prev.lastSemanticAction !== next.lastSemanticAction || prev.tmReceipt !== next.tmReceipt
    || prev.entityProfiles !== next.entityProfiles || directionOf(prev.draft) !== directionOf(next.draft)
  ) return true;
  if (prev.semantic !== next.semantic) {
    return prev.draft === next.draft
      || prev.semantic.decisions !== next.semantic.decisions || prev.semantic.outcomes !== next.semantic.outcomes
      || prev.semantic.results.length !== next.semantic.results.length
      || prev.semantic.placed.length !== next.semantic.placed.length
      || prev.semantic.long.progress !== next.semantic.long.progress
      || prev.semantic.long.history !== next.semantic.long.history
      || prev.semantic.long.records.length !== next.semantic.long.records.length;
  }
  return false;
}

export function selectInspectorState(s: WorkbenchSnapshot) {
  return {
    choices: s.choices, semantic: s.semantic, structure: s.structure, targetedReview: s.targetedReview,
    basis: s.basis, phase: s.phase, inFlight: s.inFlight, translating: s.translating, tmPreparing: s.tmPreparing,
    run: s.run, pairTranslating: s.pairTranslating, resetSignal: s.resetSignal, entityProfiles: s.entityProfiles,
    capabilities: s.capabilities, structuredFormat: s.structuredFormat, subtitleQa: s.subtitleQa,
    subtitleQaPresetChoice: s.subtitleQaPresetChoice, documentEpoch: s.documentEpoch,
    segmentPromptReferences: s.segmentPromptReferences, direction: directionOf(s.draft),
  };
}
