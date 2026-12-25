// Standalone, React-free document controller facade for the WuwaTerm review workbench.
// Orchestrates state store, document ops, long-manuscript ops, serial batch runner,
// incremental TM translation, and workfile I/O via orthogonal submodules.
import type {
  ConsistencyPropagationRequest,
  OfficialTermIndex,
} from './consistency-lqa.ts';
import {
  sameEntityProfile,
  validateEntityProfileDraft,
  type EntityProfile,
  type EntityProfileValidationErrorCode,
} from './entity-profiles.ts';
import { changeOf, documentOf, editedByHand, followDraft, isUnsaid, ownershipRevision, planOf, settleUnsaid, startDocument } from './draft-ownership.ts';
import { directionOf } from './direction.js';
import type { EditRangeHint, TypedChanges } from './editor-coords.ts';
import { emptyTargetedReview, isLong, reconcileLong, sessionReviewFeatures, type RepairPreviewResult } from './long-review.ts';
import { initialRun } from './semantic-run.js';
import { emptySemantic, mapSemanticEdit, reconcileState, semanticSegmentViews } from './semantic-state.js';
import { emptyStructure } from './structure-layer.ts';
import { releaseStructuredDocument, type SrtQaData, type SrtQaPreset } from './structured-formats.ts';
import { createStructureKernelClient, type LocalStructureChecker } from './structure-worker-client.ts';
import type { TermbaseEntry } from './termbase.ts';
import type { TmServiceBasis } from './tm-live-provenance.ts';
import type { TmEntry } from './translation-memory.ts';
import type { TmApplySegmentResult } from './tm-segment.ts';
import type { UiLanguage } from './ui-language.ts';
import {
  clearWaitTimers,
  dispatchRun as runDispatch,
  failRun as runFail,
  precedentItems as buildPrecedentItems,
  resetRun as runReset,
  retryFailedRunItems as runRetryFailed,
  sendSemantic,
  sendTerm,
  startBatch as runStartBatch,
  startSemanticRun as runStartSemantic,
  startTermRun as runStartTerm,
  syncWaitTimer,
} from './workbench-batch-runner.ts';
import {
  adoptPendingStreamTranslation as docAdoptPendingStreamTranslation,
  applyMemorySuggestion as docApplyMemorySuggestion,
  applyTargetRevision as docApplyTargetRevision,
  applyTargetSpansReplacement as docApplyTargetSpansReplacement,
  canConfirmChoice as docCanConfirmChoice,
  checkDocument,
  chooseFinding,
  clearAlignments as docClearAlignments,
  clearDraft as docClearDraft,
  confirmChoice as docConfirmChoice,
  dismissTranslationStream as docDismissTranslationStream,
  editDraft,
  editText as docEditText,
  isRevisionEligible as docIsRevisionEligible,
  recordAlignment as docRecordAlignment,
  redoStep,
  removeAlignment as docRemoveAlignment,
  removeChoice as docRemoveChoice,
  replaceTerm as docReplaceTerm,
  replaceWithStructured as docReplaceWithStructured,
  replaceWithText as docReplaceWithText,
  replaceWithWorkfile as docReplaceWithWorkfile,
  resetAlignments as docResetAlignments,
  restoreDocumentCheckpoint as docRestoreDocumentCheckpoint,
  setDirection as docSetDirection,
  setStructuredCsvColumns as docSetStructuredCsvColumns,
  translateInReviewDocument,
  undoStep,
} from './workbench-document-ops.ts';
import {
  applyPreviewedRepair as longApplyPreviewedRepair,
  applySemanticDecision as longApplySemanticDecision,
  applyTermOccurrenceAction as longApplyTermOccurrenceAction,
  autoPropagateConfirmedSegment as longAutoPropagateConfirmedSegment,
  canUndoSemanticDecision as longCanUndoSemanticDecision,
  chooseLong as longChooseLong,
  convertLinesToParagraphs as longConvertLinesToParagraphs,
  mergeParagraphsAt as longMergeParagraphsAt,
  previewTargetedRepair as longPreviewTargetedRepair,
  previewConsistencyFix as longPreviewConsistencyFix,
  removeTermHistoryEntry as longRemoveTermHistoryEntry,
  restoreTermHistoryEntry as longRestoreTermHistoryEntry,
  reviseSegmentText as longReviseSegmentText,
  runStructureChecks as longRunStructureChecks,
  recordConfirmedTargetProtection as longRecordConfirmedTargetProtection,
  runTargetedReview as longRunTargetedReview,
  segmentTargetCore as longSegmentTargetCore,
  selectLongSegment as longSelectLongSegment,
  splitParagraphs as longSplitParagraphs,
  toggleSegmentFinished as longToggleSegmentFinished,
  undoSemanticDecision as longUndoSemanticDecision,
  type AutoPropagateResult,
} from './workbench-long-ops.ts';
import type {
  Candidate, CompatibleCopyTarget, DocumentCheckpoint, Draft, ErrorState, ExportArtifact, Finding,
  ImportFileLike, ImportOutcome, LongCtx, LongState, NoticeState, Pair, PairView,
  ParagraphCut, PendingStructuredImport, PendingWorkfile, PromptReferenceCall, PromptReferenceEntryKind,
  PromptReferenceItem, PromptReferenceRecord, PromptReferencesData, Region, RunItem,
  RunKind, RunState, SemanticDecisionCommand, SemanticDecisionResult, SemanticState,
  SessionBasis, Snapshot, Span, StructuredColumnChangeOutcome, TargetRevisionCommand, TargetRevisionResult,
  TermCandidateRef, TermFindingRef, TermOccurrenceAction,
} from './workbench-model.ts';
import {
  EMPTY_DRAFT,
  MAX_CHOICES,
  MAX_UNDO,
  PRECEDENTS_DEFAULT_ON,
  TYPING_COALESCE_MS,
  appendInvalidations,
  canonicalOf,
  cleanSnapshot,
  currentSubtitleQaView,
  defaultClock,
  defaultUid,
  effectiveSubtitleQaPreset,
  emptySubtitleQa,
  historyEntryMatchesLive,
  chars,
  isRunActive,
  liveSegmentMatchesView,
  manuscriptBody,
  snapshotMatchesDocument,
  workPresent,
  type CommitInput,
  type CurrentSubtitleQaView,
  type QuickTranslation,
  type SubtitleQaState,
  type TranslationBaseline,
  type TranslationStreamState,
  type UndoEntry,
  type WorkbenchClock,
  type WorkbenchControllerOptions,
  type WorkbenchFetchCapabilities,
  type WorkbenchHost,
  type WorkbenchPost,
  type WorkbenchRuntimeState,
  type WorkbenchSnapshot,
  type WorkbenchStreamPost,
  type WorkspaceMode,
} from './workbench-store.ts';
import {
  remapUntouchedMachineTargetParagraphs,
  type SegmentRowSnapshotStamp,
} from './workbench-segment-filter.ts';
import { shallowEqual } from './workbench-selector.ts';
import { paragraphProtectionNeeded, remapParagraphProtection } from './workbench-protection.ts';
import {
  canResumeTranslateRun as tmCanResumeTranslateRun,
  translateRunMatches as tmTranslateRunMatches,
  holdsFinishedTranslation as tmHoldsFinishedTranslation,
  resumableTranslate as tmResumableTranslate,
  pendingTranslateSources as tmPendingTranslateSources,
  sendTranslate,
  startIncrementalTmTranslateRun as tmStartIncrementalRun,
  replaceTranslationByRun as tmReplaceTranslationByRun,
  startTranslateRun as tmStartTranslateRun,
  translatePair as tmTranslatePair,
} from './workbench-tm-translate.ts';
import { postWorkbench, postWorkbenchStream } from './workbench-transport.ts';
import {
  exportMarkdown as ioExportMarkdown,
  exportProofsheet as ioExportProofsheet,
  exportProseTxt as ioExportProseTxt,
  exportResult as ioExportResult,
  exportStructured as ioExportStructured,
  exportTxt as ioExportTxt,
  importFile as ioImportFile,
  resolveConflictingChoicesAndSave as ioResolveConflictsAndSave,
  runSubtitleQa as ioRunSubtitleQa,
  saveCompatibleCopy as ioSaveCompatibleCopy,
  saveWorkfile as ioSaveWorkfile,
  shouldConfirmImport as ioShouldConfirmImport,
  type ExportProofsheetControllerOptions,
  type RunSubtitleQaOptions,
} from './workbench-workfile-io.ts';

export {
  EMPTY_DRAFT,
  MAX_CHOICES,
  MAX_UNDO,
  PRECEDENTS_DEFAULT_ON,
  TYPING_COALESCE_MS,
  canonicalOf,
  cleanSnapshot,
  currentSubtitleQaView,
  effectiveSubtitleQaPreset,
  historyEntryMatchesLive,
  isRunActive,
  liveSegmentMatchesView,
  manuscriptBody,
  shallowEqual,
  snapshotMatchesDocument,
  workPresent,
};
export type {
  AutoPropagateResult,
  CurrentSubtitleQaView,
  EntityProfile,
  EntityProfileValidationErrorCode,
  ExportProofsheetControllerOptions,
  PromptReferenceCall,
  PromptReferenceEntryKind,
  PromptReferenceItem,
  PromptReferenceRecord,
  PromptReferencesData,
  QuickTranslation,
  RunSubtitleQaOptions,
  SubtitleQaState,
  TranslationBaseline,
  TranslationStreamState,
  WorkbenchClock,
  WorkbenchControllerOptions,
  WorkbenchFetchCapabilities,
  WorkbenchPost,
  WorkbenchSnapshot,
  WorkbenchStreamPost,
  WorkspaceMode,
};

const USER_MEMORY_PREFERENCE = 'wuwaterm.sendUserMemoryReferences';

export class WorkbenchController {
  private readonly post: WorkbenchPost;
  private readonly streamPost: WorkbenchStreamPost;
  private readonly fetchCapabilities: WorkbenchFetchCapabilities;
  private readonly clock: WorkbenchClock;
  private readonly onPoolRefresh: () => void;
  private readonly uid: () => string;
  private readonly getTmEntriesOption?: () => readonly TmEntry[];
  private readonly getTermbaseEntriesOption?: () => readonly TermbaseEntry[];
  private readonly getTmServiceBasisOption?: (latest: Snapshot | null) => TmServiceBasis;
  private readonly resolveTmAutoReuseBasis: (latest: Snapshot | null) => Promise<TmServiceBasis>;
  private readonly localStructureCheckOption?: LocalStructureChecker;
  private readonly disableLocalStructureWorker: boolean;
  private tmEntries: readonly TmEntry[] = [];
  private termbaseEntries: readonly TermbaseEntry[] = [];
  private readonly translationBaselines = new Map<string, TranslationBaseline>();

  private state: WorkbenchSnapshot;
  private readonly listeners = new Set<() => void>();
  private readonly rt: WorkbenchRuntimeState;
  private readonly host: WorkbenchHost;

  constructor(options: WorkbenchControllerOptions = {}) {
    this.post = options.post ?? postWorkbench;
    this.streamPost = options.streamPost ?? postWorkbenchStream;
    this.fetchCapabilities = options.fetchCapabilities ?? (async () => []);
    this.clock = options.clock ?? defaultClock;
    this.onPoolRefresh = options.onPoolRefresh ?? (() => {});
    this.uid = options.uid ?? defaultUid;
    this.getTmEntriesOption = options.getTmEntries;
    this.getTermbaseEntriesOption = options.getTermbaseEntries;
    this.getTmServiceBasisOption = options.getTmServiceBasis;
    this.resolveTmAutoReuseBasis = options.resolveTmAutoReuseBasis ?? (async () => ({ currentTermsDbRevision: null, currentGameVersion: null }));
    this.localStructureCheckOption = options.localStructureCheck;
    this.disableLocalStructureWorker = options.disableLocalStructureWorker === true;
    this.rt = {
      disposed: false,
      docAbort: null,
      docGeneration: 0,
      activeStream: null,
      importAttempt: 0,
      columnChangeAttempt: 0,
      historySerial: 0,
      activeTypingTx: null,
      future: [],
      composition: null,
      documentEpoch: 0,
      reconcileGeneration: 0,
      capabilitiesAbort: null,
      capabilitiesPromise: null,
      structureAbort: null,
      structureWorker: null,
      subtitleQaAbort: null,
      subtitleQaSeq: 0,
      proofsheetExportAbort: null,
      proofsheetExportSeq: 0,
      targetedAbort: null,
      tmPrepareAbort: null,
      tmPrepareGeneration: 0,
      tmPrepareReplaceDraft: null,
      tmSimilarIndex: null,
      runGeneration: 0,
      runAbort: null,
      inflight: null,
      translateRun: null,
      pairAbort: null,
      waitTimeout: null,
      waitInterval: null,
      waitTarget: null,
      pumping: false,
      reviewOpen: false,
      pendingLong: null,
      longSynced: { draft: EMPTY_DRAFT, rev: 0 },
    };
    this.state = {
      draft: EMPTY_DRAFT,
      choices: [],
      imported: [],
      reports: [],
      history: [],
      documentCheckpoint: null,
      alignmentInvalidations: [],
      semantic: emptySemantic() as SemanticState,
      basis: null,
      capabilities: options.initialCapabilities ?? null,
      phase: 'idle',
      translating: false,
      sourceDirtyForTranslation: false,
      notice: null,
      contextTrimmed: false,
      error: null,
      pairTranslating: null,
      importedCanonical: null,
      downloadedCanonical: null,
      run: initialRun() as RunState,
      now: this.clock.now(),
      sourceRevision: 0,
      targetRevision: 0,
      resetSignal: 0,
      documentEpoch: 0,
      generation: 0,
      inFlight: false,
      lang: options.initialLang ?? 'zh',
      usePrecedents: PRECEDENTS_DEFAULT_ON,
      lastSemanticAction: null,
      workspaceMode: options.initialMode ?? 'quick',
      lastTranslation: null,
      translationStream: null,
      segmentDraft: null,
      handNotices: null,
      redoCount: 0,
      structure: emptyStructure(),
      targetedReview: emptyTargetedReview(),
      tmReceipt: null,
      tmPreparing: false,
      includePromptReferences: true,
      sendUserMemoryReferences: false,
      documentPromptReference: null,
      segmentPromptReferences: {},
      structuredFormat: null,
      subtitleQa: emptySubtitleQa(),
      subtitleQaPresetChoice: null,
      formatEnvelope: null,
      paragraphProtection: [],
      untouchedMachineTargetSegments: [],
      autoPropagateOnConfirm: true,
      lastAutoPropagate: null,
      entityProfiles: [],
    };

    this.host = {
      post: this.post,
      streamPost: this.streamPost,
      fetchCapabilities: this.fetchCapabilities,
      clock: this.clock,
      onPoolRefresh: this.onPoolRefresh,
      uid: this.uid,
      resolveTmAutoReuseBasis: this.resolveTmAutoReuseBasis,
      runLocalStructureChecks: (segments, signal) => this.runLocalStructureChecks(segments, signal),
      rt: this.rt,
      getState: () => this.state,
      setState: update => this.setState(update),
      flushPendingLong: () => this.flushPendingLong(),
      currentTmEntries: () => (this.getTmEntriesOption ? this.getTmEntriesOption() : this.tmEntries),
      currentTermbaseEntries: () => (this.getTermbaseEntriesOption ? this.getTermbaseEntriesOption() : this.termbaseEntries),
      currentTmServiceBasis: () => (this.getTmServiceBasisOption
        ? this.getTmServiceBasisOption(this.state.reports.at(-1) ?? null)
        : { currentTermsDbRevision: null, currentGameVersion: null }),
      recordTranslationBaseline: (direction, sourceText, baseline) => this.recordTranslationBaseline(direction, sourceText, baseline),
      getTranslationBaseline: (direction, sourceText) => this.getTranslationBaseline(direction, sourceText),
      reviewFeatures: () => this.reviewFeatures(),
      longCtx: basis => this.longCtx(basis),
      requestFeatures: () => this.requestFeatures(),
      discardInFlight: () => this.discardInFlight(),
      abortRunInternal: () => this.abortRunInternal(),
      replaceDocumentState: (nextPatch, nextSemantic) => this.replaceDocumentState(nextPatch, nextSemantic),
      pushUndo: () => this.pushUndo(),
      pushDocumentUndo: kind => this.pushDocumentUndo(kind),
      canUndoLast: serial => this.canUndoLast(serial),
      applySemantic: update => this.applySemantic(update),
      commit: input => this.commit(input),
      commitLong: (update, notice) => this.commitLong(update, notice),
      viewsFor: () => this.viewsFor(),
      precedentItems: (d, st) => buildPrecedentItems(this.host, d, st),
      clearWaitTimers: () => clearWaitTimers(this.host),
      syncWaitTimer: () => syncWaitTimer(this.host),
      dispatchRun: event => this.dispatchRun(event),
      failRun: event => runFail(this.host, event),
      startBatch: (kind, items) => runStartBatch(this.host, kind, items),
      resetRun: () => this.resetRun(),
      undo: () => this.undo(),
      executeRunItem: (kind, item, signal, generation, epoch) => this.executeRunItem(kind, item, signal, generation, epoch),
      startTranslateRun: () => this.startTranslateRun(),
      replaceTranslationByRun: () => this.replaceTranslationByRun(),
      startIncrementalTmTranslateRun: (startDraft, entries, isBlankMode, opts) =>
        tmStartIncrementalRun(this.host, startDraft, entries, isBlankMode, opts),
    };
  }

  // ---- External store contract (compatible with React useSyncExternalStore) ----

  readonly getSnapshot = (): WorkbenchSnapshot => this.state;

  readonly subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  /**
   * Fine-grained slice subscription: only invokes `listener` when `selector(snapshot)`
   * changes according to `isEqual` (default `Object.is`), preventing unrelated state
   * updates (such as keystrokes) from notifying unaffected inspector panels.
   */
  subscribeSelector<T>(
    selector: (snapshot: WorkbenchSnapshot) => T,
    listener: (next: T, prev: T) => void,
    isEqual: (a: T, b: T) => boolean = Object.is,
  ): () => void {
    let current = selector(this.state);
    const wrapped = () => {
      const next = selector(this.state);
      if (isEqual(current, next)) return;
      const prev = current;
      current = next;
      listener(next, prev);
    };
    this.listeners.add(wrapped);
    return () => { this.listeners.delete(wrapped); };
  }

  /** Re-enable after a prior dispose() (used by React StrictMode double-effects). */
  activate(): void {
    this.rt.disposed = false;
    if (typeof window !== 'undefined') {
      this.restoreUserMemoryPreference();
      window.addEventListener('storage', this.restoreUserMemoryPreference);
    }
  }

  /** Abort all in-flight requests, clear timers, and prevent any late async commits. */
  dispose(): void {
    this.rt.disposed = true;
    if (typeof window !== 'undefined') window.removeEventListener('storage', this.restoreUserMemoryPreference);
    clearWaitTimers(this.host);
    this.rt.docGeneration += 1;
    this.rt.runGeneration += 1;
    this.rt.documentEpoch += 1;
    this.rt.importAttempt += 1;
    this.rt.reconcileGeneration += 1;
    this.rt.activeStream?.abort.abort();
    this.rt.activeStream = null;
    this.rt.docAbort?.abort();
    this.rt.docAbort = null;
    this.rt.runAbort?.abort();
    this.rt.runAbort = null;
    this.rt.pairAbort?.abort();
    this.rt.pairAbort = null;
    this.rt.capabilitiesAbort?.abort();
    this.rt.capabilitiesAbort = null;
    this.rt.capabilitiesPromise = null;
    this.rt.structureAbort?.abort();
    this.rt.structureAbort = null;
    this.rt.structureWorker?.dispose();
    this.rt.structureWorker = null;
    this.rt.subtitleQaAbort?.abort();
    this.rt.subtitleQaAbort = null;
    this.rt.subtitleQaSeq += 1;
    this.rt.proofsheetExportAbort?.abort();
    this.rt.proofsheetExportAbort = null;
    this.rt.proofsheetExportSeq += 1;
    this.rt.targetedAbort?.abort();
    this.rt.targetedAbort = null;
    this.rt.tmPrepareAbort?.abort();
    this.rt.tmPrepareAbort = null;
    this.rt.tmPrepareGeneration += 1;
    this.rt.inflight = null;
    this.rt.translateRun = null;
    this.translationBaselines.clear();
  }

  private setState(update: Partial<WorkbenchSnapshot>): void {
    if (this.rt.disposed) return;
    const prev = this.state;
    const patch: Partial<WorkbenchSnapshot> = { ...update, redoCount: this.rt.future.length };
    if (update.draft && update.draft !== prev.draft) {
      if (update.draft.source !== prev.draft.source && update.sourceRevision === undefined) {
        patch.sourceRevision = prev.sourceRevision + 1;
      }
      if (update.draft.target !== prev.draft.target && update.targetRevision === undefined) {
        patch.targetRevision = prev.targetRevision + 1;
      }
    }
    if (update.draft && update.draft !== prev.draft && prev.workspaceMode === 'quick' && update.workspaceMode !== 'quick' && isLong(update.draft)) {
      patch.workspaceMode = 'manuscript';
      if (!update.notice) patch.notice = 'switchedToManuscript';
    }
    let changed = false;
    for (const key of Object.keys(patch) as (keyof WorkbenchSnapshot)[]) {
      if (!Object.is(prev[key], patch[key])) {
        changed = true;
        break;
      }
    }
    if (!changed) return;
    const next = { ...prev, ...patch };
    if (next.draft !== prev.draft) followDraft(prev.draft, next.draft);
    this.state = next;
    for (const listener of this.listeners) listener();
    this.interruptRequests(prev, next);
    if (next.semantic.results !== prev.semantic.results || next.semantic.decisions !== prev.semantic.decisions) {
      this.scheduleReconcileSemantic();
    }
  }

  /**
   * A changed direction makes the request in flight useless, and withdrawing the sharing consent takes back what it
   * carries: both cut it at once. So does a changed source for a single pair and for a retranslation that replaces as it
   * goes; a segment run keeps its unit, whose reply lands only if what was sent is still there.
   */
  private interruptRequests(prev: WorkbenchSnapshot, next: WorkbenchSnapshot): void {
    const textChanged = next.draft !== prev.draft
      && (next.draft.source !== prev.draft.source || directionOf(next.draft) !== directionOf(prev.draft));
    const revoked = prev.sendUserMemoryReferences && !next.sendUserMemoryReferences;
    if (!textChanged && !revoked) return;
    this.rt.pairAbort?.abort();
    if (!revoked && !this.rt.translateRun?.staged && directionOf(next.draft) === directionOf(prev.draft)) return;
    if (revoked && this.rt.docAbort) {
      this.rt.docAbort.abort();
      this.rt.docAbort = null;
      this.rt.activeStream = null;
      this.setState({ translating: false, inFlight: false, translationStream: null });
    }
    const sending = this.state.run.kind === 'translate' ? this.state.run.items.find(item => item.status === 'sending') : undefined;
    if (!sending) return;
    this.rt.runAbort?.abort();
    this.rt.runAbort = null;
    this.rt.inflight = null;
    // A revoked consent pauses the run: continuing sends the unit again without the references.
    if (revoked && !textChanged) {
      this.dispatchRun({ type: 'pause' });
      this.dispatchRun({ type: 'failed', key: sending.key, code: 'consent', classification: { action: 'wait', seconds: 0 } });
      return;
    }
    runFail(this.host, { type: 'failed', key: sending.key, code: 'translateTargetChanged', classification: { action: 'stop' }, now: this.clock.now() });
    this.setState({ notice: 'sem:translateTargetChanged' });
  }

  private scheduleReconcileSemantic(): void {
    this.rt.reconcileGeneration += 1;
    const gen = this.rt.reconcileGeneration;
    const snapshotSemantic = this.state.semantic;
    const snapshotDraft = this.state.draft;
    if (snapshotSemantic.decisions.length === 0 || snapshotSemantic.placed.length === 0) {
      if (snapshotSemantic.outcomes.length > 0) {
        this.setState({ semantic: { ...snapshotSemantic, outcomes: [] } });
      }
      return;
    }
    void reconcileState(snapshotSemantic, { source: snapshotDraft.source, target: snapshotDraft.target }).then(next => {
      if (this.rt.disposed || this.rt.reconcileGeneration !== gen) return;
      if (this.state.semantic !== snapshotSemantic || this.state.draft !== snapshotDraft) return;
      const merged = next as SemanticState;
      if (JSON.stringify(merged.decisions) === JSON.stringify(snapshotSemantic.decisions)
        && JSON.stringify(merged.outcomes) === JSON.stringify(snapshotSemantic.outcomes)) return;
      this.setState({ semantic: merged });
    }).catch(() => {});
  }

  private longCtx(basis: SessionBasis = this.state.basis): LongCtx {
    return { draft: this.state.draft, basis, features: this.reviewFeatures() };
  }

  private async requestFeatures(): Promise<string[]> {
    if (this.state.capabilities === null && this.rt.capabilitiesPromise) await this.rt.capabilitiesPromise.catch(() => []);
    return this.reviewFeatures() ?? [];
  }

  private abortRunInternal(): void {
    clearWaitTimers(this.host);
    this.rt.runGeneration += 1;
    this.rt.runAbort?.abort();
    this.rt.runAbort = null;
    this.rt.tmPrepareAbort?.abort();
    this.rt.tmPrepareAbort = null;
    this.rt.tmPrepareGeneration += 1;
    this.rt.inflight = null;
    this.rt.translateRun = null;
  }

  private replaceDocumentState(nextPatch: Partial<WorkbenchSnapshot>, nextSemantic: SemanticState): void {
    const previousStructured = this.state.structuredFormat;
    this.rt.activeTypingTx = null;
    this.rt.composition = null;
    this.rt.pendingLong = null;
    const nextReports = nextPatch.reports ?? [];
    const nextChoices = nextPatch.choices ?? [];
    this.rt.reviewOpen = nextReports.length > 0 || nextChoices.length > 0
      || nextSemantic.results.length > 0 || nextSemantic.long.records.some(record => record?.result);
    this.rt.activeStream?.abort.abort();
    this.rt.activeStream = null;
    this.rt.docAbort?.abort();
    this.rt.docAbort = null;
    this.rt.docGeneration += 1;
    this.rt.columnChangeAttempt += 1;
    this.abortRunInternal();
    this.rt.documentEpoch += 1;
    if (nextPatch.draft) {
      startDocument(nextPatch.draft);
      // A state this page translated itself, brought back by undo, is not one read from its texts.
      settleUnsaid(nextPatch.draft);
    }
    const opened = nextPatch.draft && isUnsaid(nextPatch.draft) ? nextPatch.draft : null;
    const syncedDraft = nextPatch.draft ?? this.state.draft;
    this.rt.longSynced = { draft: syncedDraft, rev: ownershipRevision(syncedDraft) };
    this.setState({
      alignmentInvalidations: [],
      structuredFormat: null,
      subtitleQa: emptySubtitleQa(),
      subtitleQaPresetChoice: null,
      formatEnvelope: null,
      paragraphProtection: [],
      entityProfiles: [],
      importedCanonical: null,
      downloadedCanonical: null,
      untouchedMachineTargetSegments: [],
      ...nextPatch,
      // Paired by lines, one paragraph's translation can be taken for the next one's. With nothing left to translate
      // there is no press to say it at, so it is said on opening.
      handNotices: opened && documentOf(opened).by_line && !planOf(opened).pending.length
        ? { source: opened.source, notices: planOf(opened).notices.filter(notice => notice.kind === 'kept') } : null,
      phase: 'idle',
      translating: false,
      translationStream: null,
      error: null,
      contextTrimmed: false,
      generation: this.rt.docGeneration,
      inFlight: false,
      semantic: nextSemantic,
      basis: null,
      pairTranslating: null,
      run: initialRun() as RunState,
      documentEpoch: this.rt.documentEpoch,
      sourceRevision: this.state.sourceRevision + 1,
      targetRevision: this.state.targetRevision + 1,
      resetSignal: this.state.resetSignal + 1,
      lastSemanticAction: null,
      lastAutoPropagate: null,
      structure: emptyStructure(),
      targetedReview: emptyTargetedReview(),
      tmReceipt: null,
      tmPreparing: false,
      documentPromptReference: null,
      segmentPromptReferences: {},
    });
    this.rt.structureAbort?.abort();
    this.rt.structureAbort = null;
    this.rt.structureWorker?.dispose();
    this.rt.structureWorker = null;
    this.rt.subtitleQaAbort?.abort();
    this.rt.subtitleQaAbort = null;
    this.rt.subtitleQaSeq += 1;
    this.rt.proofsheetExportAbort?.abort();
    this.rt.proofsheetExportAbort = null;
    this.rt.proofsheetExportSeq += 1;
    // The document the cached kernel handle belonged to is gone (or was
    // replaced); free its slot instead of leaving it to the next acquire.
    if (previousStructured && this.state.structuredFormat !== previousStructured) {
      releaseStructuredDocument(previousStructured);
    }
    this.rt.targetedAbort?.abort();
    this.rt.targetedAbort = null;
    this.translationBaselines.clear();
  }

  private pushUndo(): { history: UndoEntry[]; serial: number } {
    this.rt.activeTypingTx = null;
    this.rt.composition = null;
    this.rt.future = [];
    const serial = ++this.rt.historySerial;
    const { draft, choices, imported, semantic, history, alignmentInvalidations: invalidations, formatEnvelope, paragraphProtection, entityProfiles, untouchedMachineTargetSegments, sourceDirtyForTranslation } = this.state;
    return {
      serial,
      history: [...history.slice(-(MAX_UNDO - 1)), {
        draft,
        choices,
        imported,
        semantic,
        serial,
        invalidations,
        formatEnvelope: formatEnvelope ?? null,
        paragraphProtection: paragraphProtection ? [...paragraphProtection] : [],
        entityProfiles: entityProfiles.map(profile => ({ ...profile })),
        untouchedMachineTargetSegments: [...untouchedMachineTargetSegments],
        sourceDirtyForTranslation,
        pendingLong: this.rt.pendingLong,
      }],
    };
  }

  private pushDocumentUndo(kind?: DocumentCheckpoint['kind']): { history: UndoEntry[]; checkpoint: DocumentCheckpoint | null } {
    this.flushPendingLong();
    this.rt.activeTypingTx = null;
    this.rt.composition = null;
    this.rt.future = [];
    const serial = ++this.rt.historySerial;
    const { draft, choices, imported, reports, semantic, history, documentCheckpoint, alignmentInvalidations: invalidations, structuredFormat, formatEnvelope, paragraphProtection, entityProfiles, untouchedMachineTargetSegments, sourceDirtyForTranslation, importedCanonical, downloadedCanonical } = this.state;
    const saved: UndoEntry = {
      draft,
      choices,
      imported,
      reports,
      semantic,
      serial,
      replacedDocument: true,
      invalidations,
      structuredFormat,
      formatEnvelope: formatEnvelope ?? null,
      paragraphProtection: paragraphProtection ? [...paragraphProtection] : [],
      entityProfiles: entityProfiles.map(profile => ({ ...profile })),
      untouchedMachineTargetSegments: [...untouchedMachineTargetSegments],
      sourceDirtyForTranslation,
      importedCanonical,
      downloadedCanonical,
    };
    const nextHistory = [...history.slice(-(MAX_UNDO - 1)), saved];
    const checkpoint = kind && workPresent(draft, choices, reports, semantic, paragraphProtection, formatEnvelope, entityProfiles)
      ? { entry: saved, kind, createdAt: this.clock.now() }
      : documentCheckpoint;
    return { history: nextHistory, checkpoint };
  }

  private applySemantic(update: (state: SemanticState) => SemanticState): void {
    this.flushPendingLong();
    this.setState({ semantic: update(this.state.semantic) });
  }

  private commit({
    draft: next,
    splices,
    semantic: update,
    notice: code,
    remember: push = true,
    invalidated,
    extraPatch,
  }: CommitInput): number | null {
    this.flushPendingLong();
    const before = this.state;
    let serial: number | null = null;
    let history = before.history;
    if (push) {
      const pushed = this.pushUndo();
      serial = pushed.serial;
      history = pushed.history;
    }
    let nextDraft = before.draft;
    let nextSemantic = before.semantic;
    let sourceDirtyForTranslation = before.sourceDirtyForTranslation;
    let contextTrimmed = before.contextTrimmed;
    let phase = before.phase;
    let translating = before.translating;
    let error = before.error;
    let generation = before.generation;
    let inFlight = before.inFlight;

    if (next && next !== before.draft) {
      this.rt.activeTypingTx = null;
      this.rt.composition = null;
      this.rt.future = [];
      if (push) {
        this.rt.docAbort?.abort();
        this.rt.docAbort = null;
        this.rt.docGeneration += 1;
        phase = 'idle';
        translating = false;
        error = null;
        generation = this.rt.docGeneration;
        inFlight = false;
      }
      followDraft(before.draft, next, () => ({
        source: splices?.source ? [changeOf(splices.source, next.source)] : undefined,
        target: splices?.target ? [changeOf(splices.target, next.target)] : undefined,
      }));
      nextSemantic = mapSemanticEdit(nextSemantic, before.draft, next, splices) as SemanticState;
      this.rt.longSynced = { draft: next, rev: ownershipRevision(next) };
      nextDraft = next;
      sourceDirtyForTranslation = false;
      contextTrimmed = false;
    }
    if (update) {
      nextSemantic = update(nextSemantic);
    }
    const extra = extraPatch ? extraPatch(nextSemantic, serial) : {};
    const remappedMachine = next && next !== before.draft && next.target !== before.draft.target && extra.untouchedMachineTargetSegments === undefined
      ? remapUntouchedMachineTargetParagraphs(
          before.draft.target,
          next.target,
          before.untouchedMachineTargetSegments,
          {
            splice: splices?.target ?? null,
            markTouchedAsMachine: false,
          },
        )
      : null;
    const autoRemappedMachine = remappedMachine !== null
      && (remappedMachine.length > 0 || before.untouchedMachineTargetSegments.length > 0)
      ? { untouchedMachineTargetSegments: remappedMachine }
      : {};
    const remappedProtection = next && next !== before.draft && next.target !== before.draft.target && extra.paragraphProtection === undefined
      ? remapParagraphProtection(
          before.draft.target,
          next.target,
          before.paragraphProtection,
          { splice: splices?.target ?? null, protectTouched: paragraphProtectionNeeded(before) },
        )
      : null;
    const autoRemappedProtection = remappedProtection !== null
      && (remappedProtection.length > 0 || before.paragraphProtection.length > 0)
      ? { paragraphProtection: remappedProtection }
      : {};
    this.setState({
      history,
      draft: nextDraft,
      semantic: nextSemantic,
      ...autoRemappedMachine,
      ...autoRemappedProtection,
      ...(invalidated && invalidated.length ? { alignmentInvalidations: appendInvalidations(before.alignmentInvalidations, invalidated) } : {}),
      sourceDirtyForTranslation,
      contextTrimmed,
      phase,
      translating,
      error,
      generation,
      inFlight,
      ...(code !== undefined && code !== null ? { notice: code } : {}),
      ...extra,
    });
    return serial;
  }

  private commitLong(
    update: (state: LongState) => { long: LongState; error?: string | null } | LongState,
    notice: string | null = null,
  ): boolean {
    this.flushPendingLong();
    const unwrap = (out: { long: LongState; error?: string | null } | LongState) =>
      ('records' in out ? { long: out, error: null } : { long: out.long, error: out.error ?? null });
    const probe = unwrap(update(this.state.semantic.long));
    if (probe.error) {
      if (probe.error === 'too_many_choices') this.commit({ notice: 'choiceLimit', remember: false });
      return false;
    }
    if (probe.long === this.state.semantic.long) return false;
    this.commit({
      semantic: state => {
        const out = unwrap(update(state.long));
        return out.error || out.long === state.long ? state : { ...state, long: out.long };
      },
      notice,
    });
    return true;
  }

  private viewsFor() {
    this.flushPendingLong();
    const { draft, semantic, basis } = this.state;
    return {
      draft,
      ...(semanticSegmentViews(draft, semantic, basis, this.reviewFeatures()) as { long: boolean; pairs: Pair[]; items: PairView[] }),
    };
  }

  private executeRunItem(kind: RunKind, item: RunItem, signal: AbortSignal, generation: number, epoch: number): Promise<void> {
    if (kind === 'term') return sendTerm(this.host, item, signal, generation, epoch);
    if (kind === 'translate') return sendTranslate(this.host, item, signal, generation, epoch);
    return sendSemantic(this.host, item, signal, generation, epoch);
  }

  private runLocalStructureChecks: LocalStructureChecker = (segments, signal) => {
    if (this.rt.disposed || signal?.aborted) {
      return Promise.resolve({ ok: false, reason: 'aborted' });
    }
    if (this.localStructureCheckOption) {
      return this.localStructureCheckOption(segments, signal);
    }
    if (this.disableLocalStructureWorker) {
      return Promise.resolve({ ok: false, reason: 'unavailable' });
    }
    this.rt.structureWorker ??= createStructureKernelClient();
    return this.rt.structureWorker.checkBatch(segments, signal);
  };

  // ---- Environment & configuration ----

  setLang(lang: UiLanguage): void { this.setState({ lang }); }
  setReviewOpen(open: boolean): void {
    this.rt.reviewOpen = open;
    if (open) this.flushPendingLong();
  }
  hasPendingLong(): boolean {
    const cur = this.state;
    return this.rt.pendingLong !== null
      || this.rt.longSynced.draft !== cur.draft
      || this.rt.longSynced.rev !== ownershipRevision(cur.draft);
  }
  flushPendingLong(): void {
    const cur = this.state;
    const curRev = ownershipRevision(cur.draft);
    if (!this.rt.pendingLong && this.rt.longSynced.draft === cur.draft && this.rt.longSynced.rev === curRev) return;
    const baseDraft = this.rt.pendingLong?.baseDraft ?? this.rt.longSynced.draft;
    const baseLong = this.rt.pendingLong?.baseLong ?? cur.semantic.long;
    this.rt.pendingLong = null;
    const reconciled = reconcileLong(baseLong, baseDraft, cur.draft);
    this.rt.longSynced = { draft: cur.draft, rev: curRev };
    if (reconciled !== cur.semantic.long) {
      this.setState({ semantic: { ...cur.semantic, long: reconciled } });
    }
  }
  setUsePrecedents(usePrecedents: boolean): void { this.setState({ usePrecedents }); }
  toggleUsePrecedents(): void { this.setState({ usePrecedents: !this.state.usePrecedents }); }
  setAutoPropagateOnConfirm(enabled: boolean): void { this.setState({ autoPropagateOnConfirm: enabled }); }
  dismissAutoPropagateFeedback(): void { this.setState({ lastAutoPropagate: null }); }
  setIncludePromptReferences(include: boolean): void { this.setState({ includePromptReferences: include }); }
  setSubtitleQaPreset(preset: SrtQaPreset): void {
    const prevEffective = effectiveSubtitleQaPreset(this.state);
    if (this.state.subtitleQaPresetChoice === preset && prevEffective === preset) return;
    this.rt.proofsheetExportAbort?.abort();
    this.rt.proofsheetExportAbort = null;
    this.rt.proofsheetExportSeq += 1;
    this.rt.subtitleQaAbort?.abort();
    this.rt.subtitleQaAbort = null;
    this.rt.subtitleQaSeq += 1;
    this.setState({
      subtitleQaPresetChoice: preset,
      ...(this.state.subtitleQa.preset !== preset ? { subtitleQa: emptySubtitleQa() } : {}),
    });
  }

  upsertEntityProfile(
    input: { name: string; rendering?: string; pronoun?: string; address?: string },
    editingIndex: number | null = null,
  ): { ok: true; profiles: readonly EntityProfile[]; totalScalars: number } | { ok: false; code: EntityProfileValidationErrorCode; max?: number } {
    const existing = this.state.entityProfiles;
    const validated = validateEntityProfileDraft(input, existing, editingIndex);
    if (!validated.ok) return validated;
    const isEditing = editingIndex !== null && Number.isInteger(editingIndex) && editingIndex >= 0 && editingIndex < existing.length;
    if (isEditing && sameEntityProfile(existing[editingIndex]!, validated.profile)) {
      return { ok: true, profiles: existing, totalScalars: validated.totalScalars };
    }
    const { history } = this.pushUndo();
    const next = isEditing
      ? existing.map((item, idx) => (idx === editingIndex ? validated.profile : item))
      : [...existing, validated.profile];
    this.setState({ history, entityProfiles: next });
    return { ok: true, profiles: next, totalScalars: validated.totalScalars };
  }

  removeEntityProfile(index: number): boolean {
    const existing = this.state.entityProfiles;
    if (!Number.isInteger(index) || index < 0 || index >= existing.length) return false;
    const { history } = this.pushUndo();
    this.setState({ history, entityProfiles: existing.filter((_, idx) => idx !== index) });
    return true;
  }

  clearEntityProfiles(): void {
    if (this.state.entityProfiles.length === 0) return;
    const { history } = this.pushUndo();
    this.setState({ history, entityProfiles: [] });
  }

  private restoreUserMemoryPreference = (event?: StorageEvent): void => {
    if (event?.key != null && event.key !== USER_MEMORY_PREFERENCE) return;
    let enabled = false;
    try {
      enabled = window.localStorage.getItem(USER_MEMORY_PREFERENCE) === 'true';
    } catch {
      // Blocked storage cannot establish consent.
    }
    this.setState({ sendUserMemoryReferences: enabled });
  };

  setSendUserMemoryReferences(enabled: boolean): void {
    this.setState({ sendUserMemoryReferences: enabled });
    if (typeof window === 'undefined') return;
    try {
      if (enabled) window.localStorage.setItem(USER_MEMORY_PREFERENCE, 'true');
      else window.localStorage.removeItem(USER_MEMORY_PREFERENCE);
    } catch {
      // The explicit choice still applies to this page when storage is blocked.
    }
  }

  clearPromptReferences(): void {
    for (const [key, baseline] of this.translationBaselines.entries()) {
      if (baseline.promptReferences !== null) {
        this.translationBaselines.set(key, {
          targetText: baseline.targetText,
          promptReferences: null,
          ...(baseline.origin ? { origin: baseline.origin } : {}),
        });
      }
    }
    if (this.rt.translateRun?.staged) delete this.rt.translateRun.staged.segmentPromptReferences;
    this.setState({ documentPromptReference: null, segmentPromptReferences: {} });
  }
  setNotice(notice: NoticeState): void { this.setState({ notice }); }
  setError(error: ErrorState): void { this.setState({ error }); }
  setCapabilities(capabilities: string[] | null): void { this.setState({ capabilities }); }
  setTmEntries(entries: readonly TmEntry[]): void { this.tmEntries = entries; }
  setTermbaseEntries(entries: readonly TermbaseEntry[]): void { this.termbaseEntries = entries; }
  recordTranslationBaseline(direction: 'en' | 'zh', sourceText: string, baseline: TranslationBaseline): void {
    const trimmedSource = sourceText.trim();
    const trimmedTarget = baseline.targetText.trim();
    if (!trimmedSource || !trimmedTarget) return;
    const key = `${direction}\u0000${trimmedSource}`;
    if (this.translationBaselines.has(key)) this.translationBaselines.delete(key);
    this.translationBaselines.set(key, {
      targetText: baseline.targetText,
      promptReferences: baseline.promptReferences ? [...baseline.promptReferences] : null,
      ...(baseline.origin ? { origin: baseline.origin } : {}),
    });
    if (this.translationBaselines.size > 128) {
      const oldest = this.translationBaselines.keys().next().value;
      if (oldest !== undefined) this.translationBaselines.delete(oldest);
    }
  }
  getTranslationBaseline(direction: 'en' | 'zh', sourceText: string): TranslationBaseline | null {
    const trimmedSource = sourceText.trim();
    if (!trimmedSource) return null;
    return this.translationBaselines.get(`${direction}\u0000${trimmedSource}`) ?? null;
  }
  reviewFeatures(): string[] | null { return sessionReviewFeatures(this.state.capabilities); }
  runStructureChecks(): Promise<void> { return longRunStructureChecks(this.host); }
  runTargetedReview(): Promise<void> { return longRunTargetedReview(this.host); }
  previewTargetedRepair(input: { segmentIndex: number; targetSpan: Span; replacement: string }): Promise<{ ok: true; preview: RepairPreviewResult } | { ok: false; reason: string; requestId?: string }> {
    return longPreviewTargetedRepair(this.host, input);
  }
  applyPreviewedRepair(preview: RepairPreviewResult): { applied: boolean; error?: string } {
    return longApplyPreviewedRepair(this.host, preview);
  }

  setWorkspaceMode(mode: WorkspaceMode): boolean {
    if (mode === this.state.workspaceMode) return true;
    if (mode === 'quick' && isLong(this.state.draft)) return false;
    this.setState({ workspaceMode: mode });
    return true;
  }

  setQuickDirection(choice: 'auto' | 'en' | 'zh'): void {
    this.setDirection(choice === 'auto' ? null : choice);
  }

  loadCapabilities(): Promise<string[]> {
    this.rt.capabilitiesAbort?.abort();
    const abort = new AbortController();
    this.rt.capabilitiesAbort = abort;
    const promise = (async () => {
      try {
        const list = await this.fetchCapabilities(abort.signal);
        if (!this.rt.disposed && !abort.signal.aborted && this.rt.capabilitiesAbort === abort) {
          this.setState({ capabilities: list });
        }
        return list;
      } catch {
        if (!this.rt.disposed && !abort.signal.aborted && this.rt.capabilitiesAbort === abort) {
          this.setState({ capabilities: [] });
        }
        return [];
      } finally {
        if (this.rt.capabilitiesAbort === abort) this.rt.capabilitiesAbort = null;
      }
    })();
    this.rt.capabilitiesPromise = promise;
    return promise;
  }

  // ---- Lifecycle & undo/redo ----

  discardInFlight(): void {
    this.rt.activeTypingTx = null;
    this.rt.activeStream?.abort.abort();
    this.rt.activeStream = null;
    this.rt.docAbort?.abort();
    this.rt.docAbort = null;
    this.rt.docGeneration += 1;
    this.setState({
      phase: 'idle',
      translating: false,
      translationStream: null,
      error: null,
      generation: this.rt.docGeneration,
      inFlight: false,
    });
  }

  cancelWait(): void {
    this.discardInFlight();
    this.setState({ phase: 'cancelled', notice: 'cancelledWait' });
    this.onPoolRefresh();
  }

  adoptPendingStreamTranslation(): boolean { return docAdoptPendingStreamTranslation(this.host); }
  dismissTranslationStream(): void { docDismissTranslationStream(this.host); }
  applyTargetSpansReplacement(spans: readonly Span[], replacement: string): { appliedCount: number; firstSpan: Span | null } {
    return docApplyTargetSpansReplacement(this.host, spans, replacement);
  }

  canUndoLast(serial: number): boolean { return this.state.history.at(-1)?.serial === serial; }
  canRedo(): boolean { return this.rt.future.length > 0; }
  redoDepth(): number { return this.rt.future.length; }

  // ---- Document edits & choices ----

  edit(next: Draft, message: NoticeState = ''): void { editDraft(this.host, next, message); }
  editText(side: 'source' | 'target', value: string, options: { composing?: boolean; coalesce?: boolean; range?: EditRangeHint; typed?: TypedChanges } = {}): void { docEditText(this.host, side, value, options); }
  /** Stores the user's pick; null follows the source language. */
  setDirection(direction: 'en' | 'zh' | null): void {
    if (direction !== this.state.draft.direction) docSetDirection(this.host, direction);
  }
  recordAlignment(sourceSpan: Span | null, targetSpan: Span | null, omit = false, whole = false): boolean { return docRecordAlignment(this.host, sourceSpan, targetSpan, omit, whole); }
  clearAlignments(): void { docClearAlignments(this.host); }
  resetAlignments(): void { docResetAlignments(this.host); }
  removeAlignment(index: number): void { docRemoveAlignment(this.host, index); }
  applyMemorySuggestion(activeIndex: number, suggestionText: string): TmApplySegmentResult { return docApplyMemorySuggestion(this.host, activeIndex, suggestionText); }
  choose(finding: Finding, candidate: Candidate | null): void { chooseFinding(this.host, finding, candidate); }
  removeChoice(index: number): void { docRemoveChoice(this.host, index); }
  canConfirmChoice(index: number): boolean { return docCanConfirmChoice(this.host, index); }
  confirmChoice(index: number): boolean { return docConfirmChoice(this.host, index); }
  isRevisionEligible(finding: Finding, candidate: Candidate): boolean { return docIsRevisionEligible(this.host, finding, candidate); }
  applyTargetRevision(input: TargetRevisionCommand): TargetRevisionResult { return docApplyTargetRevision(this.host, input); }
  replaceTerm(finding: Finding, candidate: Candidate): void { docReplaceTerm(this.host, finding, candidate); }
  undo(): void { undoStep(this.host); }
  redo(): boolean { return redoStep(this.host); }
  restoreDocumentCheckpoint(): boolean { return docRestoreDocumentCheckpoint(this.host); }
  replaceWithText(text: string, notice: NoticeState = 'importedSourceText'): void { docReplaceWithText(this.host, text, notice); }
  replaceWithStructured(pending: PendingStructuredImport): void { docReplaceWithStructured(this.host, pending); }
  setStructuredCsvColumns(sourceColIndex: number, targetColIndex: number, options?: { force?: boolean }): Promise<StructuredColumnChangeOutcome> {
    return docSetStructuredCsvColumns(this.host, sourceColIndex, targetColIndex, options);
  }
  replaceWithWorkfile(pending: PendingWorkfile): void { docReplaceWithWorkfile(this.host, pending); }
  clearDraft(): boolean { return docClearDraft(this.host); }

  // ---- Semantic decisions, long-manuscript & paragraph commands ----

  applySemanticDecision(command: SemanticDecisionCommand): Promise<SemanticDecisionResult> { return longApplySemanticDecision(this.host, command); }
  canUndoSemanticDecision(placedId: string): boolean { return longCanUndoSemanticDecision(this.host, placedId); }
  undoSemanticDecision(placedId: string): boolean { return longUndoSemanticDecision(this.host, placedId); }
  applyTermOccurrenceAction(action: TermOccurrenceAction): boolean { return longApplyTermOccurrenceAction(this.host, action); }
  chooseLong(index: number, finding: TermFindingRef, candidate: TermCandidateRef | null): boolean { return longChooseLong(this.host, index, finding, candidate); }
  segmentTargetCore(index: number): string | null { return longSegmentTargetCore(this.host, index); }
  reviseSegmentText(index: number, expectedBase: string, nextText: string): { applied: boolean; error?: string } { return longReviseSegmentText(this.host, index, expectedBase, nextText); }
  previewConsistencyFix(request: ConsistencyPropagationRequest, officialTerms: OfficialTermIndex) {
    return longPreviewConsistencyFix(this.host, request, officialTerms);
  }
  autoPropagateConfirmedSegment(input: {
    segmentIndex: number;
    sourceText: string;
    targetText: string;
    tmEntries?: readonly TmEntry[];
    expectedStamp?: SegmentRowSnapshotStamp;
  }): AutoPropagateResult {
    return longAutoPropagateConfirmedSegment(this.host, input);
  }
  toggleSegmentFinished(index: number, finished?: boolean): boolean { return longToggleSegmentFinished(this.host, index, finished); }
  restoreTermHistoryEntry(position: number, targetSegmentIndex?: number): boolean { return longRestoreTermHistoryEntry(this.host, position, targetSegmentIndex); }
  removeTermHistoryEntry(position: number): boolean { return longRemoveTermHistoryEntry(this.host, position); }
  selectLongSegment(index: number | null): void { longSelectLongSegment(this.host, index); }
  splitParagraphs(cuts: ParagraphCut[]): boolean { return longSplitParagraphs(this.host, cuts); }
  mergeParagraphsAt(side: 'source' | 'target', gapStart: number, gapEnd: number): boolean { return longMergeParagraphsAt(this.host, side, gapStart, gapEnd); }
  convertLinesToParagraphs(scope?: { side: 'source' | 'target'; region?: Region }): boolean { return longConvertLinesToParagraphs(this.host, scope); }

  // ---- Import / Save / Export ----

  replacementNeedsConfirm(): boolean { return ioShouldConfirmImport(this.host); }
  importFile(file?: ImportFileLike): Promise<ImportOutcome> { return ioImportFile(this.host, file); }
  save(): ExportArtifact | null { this.flushPendingLong(); return ioSaveWorkfile(this.host); }
  saveCompatibleCopy(options?: { target?: CompatibleCopyTarget }): ExportArtifact | null { this.flushPendingLong(); return ioSaveCompatibleCopy(this.host, options); }
  recordConfirmedTargetProtection(segmentIndex: number, sourceText: string): boolean {
    return longRecordConfirmedTargetProtection(this.host, segmentIndex, sourceText);
  }
  resolveConflictingChoicesAndSave(): ExportArtifact | null { this.flushPendingLong(); return ioResolveConflictsAndSave(this.host); }
  exportProseTxt(): ExportArtifact { return ioExportProseTxt(this.host); }
  exportTxt(): ExportArtifact { return ioExportTxt(this.host); }
  exportStructured(options?: { bilingual?: boolean }): Promise<ExportArtifact | null> { return ioExportStructured(this.host, options); }
  runSubtitleQa(options?: RunSubtitleQaOptions): Promise<SrtQaData | null> { return ioRunSubtitleQa(this.host, options); }
  exportProofsheet(options?: ExportProofsheetControllerOptions): Promise<ExportArtifact | null> { this.flushPendingLong(); return ioExportProofsheet(this.host, options); }
  exportResult(): ExportArtifact { this.flushPendingLong(); return ioExportResult(this.host); }
  exportMarkdown(lang: UiLanguage = this.state.lang): ExportArtifact { this.flushPendingLong(); return ioExportMarkdown(this.host, lang); }

  // ---- Document & serial run orchestration ----

  check(withChoices = true, options: { reviewsClosed?: boolean } = {}): Promise<void> { return checkDocument(this.host, withChoices, options); }
  translateInReview(options: { translationClosed?: boolean } = {}): Promise<void> { return translateInReviewDocument(this.host, options); }
  dispatchRun(event: Record<string, unknown>): void { runDispatch(this.host, event); }
  pauseRun(): void { this.dispatchRun({ type: 'pause' }); }
  resumeRun(): void { this.dispatchRun({ type: 'resume' }); }
  retryRunItem(key: string): void { this.dispatchRun({ type: 'retry', key }); }
  retryFailedRunItems(): void { runRetryFailed(this.host); }
  resetRun(): void { runReset(this.host); }
  stopRun(): void { this.resetRun(); }
  resumableTranslate(d: Draft = this.state.draft, last = this.state.lastTranslation): 'known' | 'guess' | null {
    return tmResumableTranslate(this.host, d, last);
  }
  canResumeTranslateRun(): boolean { return tmCanResumeTranslateRun(this.host); }
  canRestorePreviousTranslation(): boolean {
    const serial = this.rt.translateRun?.replacedSerial;
    return serial !== undefined && this.canUndoLast(serial);
  }
  translateRunMatches(): boolean { return tmTranslateRunMatches(this.host); }
  holdsFinishedTranslation(): boolean { return tmHoldsFinishedTranslation(this.host); }
  pendingTranslateSources(run: RunState): { start: number; end: number }[] { return tmPendingTranslateSources(this.host, run); }
  startSemanticRun(only?: PairView[], lang?: UiLanguage): void { runStartSemantic(this.host, only, lang); }
  startTermRun(onlyIndices?: readonly number[]): void {
    this.flushPendingLong();
    // Short manuscripts have one review unit and no long-run records.
    if (onlyIndices?.includes(0) && !isLong(this.state.draft)) {
      void this.check();
      return;
    }
    runStartTerm(this.host, onlyIndices);
  }
  startTranslateRun(): Promise<void> { return tmStartTranslateRun(this.host); }
  replaceTranslationByRun(): Promise<void> { return tmReplaceTranslationByRun(this.host); }
  /** Translating again would replace a long translation, or one the user worked on, that is not just the last result. */
  retranslationNeedsConfirm(): boolean {
    const { draft, lastTranslation } = this.state;
    return !!draft.target.trim() && lastTranslation?.text !== draft.target
      && (chars(draft.source).length > 2000 || editedByHand(draft));
  }
  /** The user said to replace it. */
  retranslate(options: { translationClosed?: boolean } = {}): Promise<void> {
    return chars(this.state.draft.source).length > 2000 ? this.replaceTranslationByRun() : this.translateInReview(options);
  }
  translatePair(viewOrIndex: PairView | number): Promise<void> { return tmTranslatePair(this.host, viewOrIndex); }
}

export function createWorkbenchController(options?: WorkbenchControllerOptions): WorkbenchController {
  return new WorkbenchController(options);
}
