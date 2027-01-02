// Standalone, React-free document controller facade for the WuwaTerm review workbench.
// Orchestrates state store, document ops, long-manuscript ops, serial batch runner,
// incremental TM translation, and workfile I/O via orthogonal submodules.
import type {
  ConsistencyPropagationRequest,
  ConsistencyScanResult,
  OfficialTermIndex,
} from './consistency-lqa.ts';
import {
  sameEntityProfile,
  validateEntityProfileDraft,
  type EntityProfile,
  type EntityProfileValidationErrorCode,
} from './entity-profiles.ts';
import { materializeDraft, projection, readText, summary, releaseSession, editedByHand, canTranslatePart, hasTargetContent, sourceChars, translationKeys, translationPart } from './draft-ownership.ts';
import type { ManuscriptSessionHandle, PairAction } from './ownership.ts';
import { carryDirection, directionOf } from './direction.js';
import type { TypedChanges } from './text-offsets.js';
import { captureChoiceBases, emptyTargetedReview, isLong, sessionReviewFeatures } from './long-review.ts';
import type { PoolView } from './runtime-store.ts';
import { initialRun } from './semantic-run.js';
import { emptySemantic, mapSemanticEdit, reconcileState, semanticSegmentViews } from './semantic-state.js';
import { emptyStructure } from './structure-layer.ts';
import { releaseStructuredDocument, type SrtQaData, type SrtQaPreset } from './structured-formats.ts';
import { checkLocalStructure } from './structure-worker-client.ts';
import type { TermbaseEntry } from './termbase.ts';
import type { TmServiceBasis } from './tm-live-provenance.ts';
import type { TmEntry } from './translation-memory.ts';
import { translationNumber } from './translation-number.ts';
import { isLocalCore } from './ui-runtime.ts';
import type { UiLanguage } from './ui-language.ts';
import { protectedParagraphs } from './workbench-protection.ts';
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
  clearDraft as docClearDraft,
  confirmChoice as docConfirmChoice,
  dismissTranslationStream as docDismissTranslationStream,
  editDraft,
  writeDraft,
  replacements,
  priorFields,
  replacement,
  saveManuscript,
  editText as docEditText,
  isRevisionEligible as docIsRevisionEligible,
  recordAlignment as docRecordAlignment,
  redoStep,
  removeChoice as docRemoveChoice,
  replaceTerm as docReplaceTerm,
  replaceWithStructured as docReplaceWithStructured,
  replaceWithText as docReplaceWithText,
  replaceWithWorkfile as docReplaceWithWorkfile,
  restoreDocumentCheckpoint as docRestoreDocumentCheckpoint,
  setDirection as docSetDirection,
  setStructuredCsvColumns as docSetStructuredCsvColumns,
  translateInReviewDocument,
  undoStep,
} from './workbench-document-ops.ts';
import {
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
  Candidate, DocumentCheckpoint, Draft, ErrorState, ExportArtifact, Finding,
  ImportFileLike, ImportOutcome, LineEnding, LongCtx, LongState, NoticeState, Pair, PairView, TranslationPart,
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
  canonicalOf,
  cleanSnapshot,
  currentSubtitleQaView,
  defaultClock,
  defaultUid,
  effectiveSubtitleQaPreset,
  emptySubtitleQa,
  historyEntryMatchesLive,
  isRunActive,
  liveSegmentMatchesView,
  manuscriptBody,
  reviewSelection,
  snapshotMatchesDocument,
  workPresent,
  type CommitInput,
  type CurrentSubtitleQaView,
  type QuickTranslation,
  type SubtitleQaState,
  type TranslationStreamState,
  type TimelineStep,
  type MetaDelta,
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
import type { SegmentRowSnapshotStamp } from './workbench-segment-filter.ts';
import { shallowEqual } from './workbench-selector.ts';
import {
  canResumeTranslateRun as tmCanResumeTranslateRun,
  translateRunMatches as tmTranslateRunMatches,
  holdsFinishedTranslation as tmHoldsFinishedTranslation,
  resumableTranslate as tmResumableTranslate,
  pendingTranslateSources as tmPendingTranslateSources,
  sendTranslate,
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
  runSubtitleQa as ioRunSubtitleQa,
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
  reviewSelection,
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
  private tmEntries: readonly TmEntry[] = [];
  private termbaseEntries: readonly TermbaseEntry[] = [];

  private state: WorkbenchSnapshot;
  private active?: ManuscriptSessionHandle;
  // The server-rendered quick editor can mount before WASM is ready.
  get session() { return this.active ??= projection(this.state.draft).session; }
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
    this.rt = {
      disposed: false,
      docAbort: null,
      docGeneration: 0,
      activeStream: null,
      importAttempt: 0,
      columnChangeAttempt: 0,
      saveDigestSeq: 0,
      historySerial: 0,
      lastTyping: null,
      future: [],
      composingSide: null,
      editorComposingSide: null,
      documentEpoch: 0,
      reconcileGeneration: 0,
      capabilitiesAbort: null,
      capabilitiesPromise: null,
      structureAbort: null,
      subtitleQaAbort: null,
      subtitleQaSeq: 0,
      proofsheetExportAbort: null,
      proofsheetExportSeq: 0,
      targetedAbort: null,
      tmPrepareAbort: null,
      tmPrepareGeneration: 0,
      tmPrepareReplaceDraft: null,
      runGeneration: 0,
      runAbort: null,
      inflight: null,
      translateRun: null,
      translationNumber: translationNumber(!isLocalCore()),
      pairRequest: null,
      waitTimeout: null,
      waitInterval: null,
      waitTarget: null,
      pumping: false,
    };
    this.state = {
      draft: { ...EMPTY_DRAFT },
      sourceEol: '\n',
      targetEol: '\n',
      choices: [],
      imported: [],
      reports: [],
      history: [],
      documentCheckpoint: null,
      semantic: emptySemantic() as SemanticState,
      basis: null,
      capabilities: options.initialCapabilities ?? null,
      phase: 'idle',
      translating: false,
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
      translationStream: null,
      segmentDraft: null,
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
      autoPropagateOnConfirm: true,
      lastAutoPropagate: null,
      entityProfiles: [],
    };

    const currentSession = () => this.session;
    this.host = {
      get session() { return currentSession(); },
      endTyping: () => this.endTyping(),
      post: this.post,
      streamPost: this.streamPost,
      fetchCapabilities: this.fetchCapabilities,
      clock: this.clock,
      onPoolRefresh: this.onPoolRefresh,
      uid: this.uid,
      resolveTmAutoReuseBasis: this.resolveTmAutoReuseBasis,
      runLocalStructureChecks: options.localStructureCheck ?? checkLocalStructure,
      rt: this.rt,
      getState: () => this.state,
      setState: update => this.setState(update),
      currentTmEntries: () => (this.getTmEntriesOption ? this.getTmEntriesOption() : this.tmEntries),
      currentTermbaseEntries: () => (this.getTermbaseEntriesOption ? this.getTermbaseEntriesOption() : this.termbaseEntries),
      currentTmServiceBasis: () => (this.getTmServiceBasisOption
        ? this.getTmServiceBasisOption(this.state.reports.at(-1) ?? null)
        : { currentTermsDbRevision: null, currentGameVersion: null }),
      reviewFeatures: () => this.reviewFeatures(),
      longCtx: basis => this.longCtx(basis),
      requestFeatures: () => this.requestFeatures(),
      discardInFlight: () => this.discardInFlight(),
      abortRunInternal: () => this.abortRunInternal(),
      replaceDocumentState: (nextPatch, nextSemantic) => this.replaceDocumentState(nextPatch, nextSemantic),
      pushUndo: (patch, native) => this.pushUndo(patch, native),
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
    this.endTyping();
    this.rt.editorComposingSide = null;
    this.stopDocumentWork();
    releaseSession(this.state.draft, this.active);
    this.active = undefined;
    for (const entry of [...this.state.history, ...this.rt.future]) {
      if (entry.kind === 'replace' && entry.session) releaseSession(entry.draft, entry.session);
    }
    if (typeof window !== 'undefined') window.removeEventListener('storage', this.restoreUserMemoryPreference);
    this.rt.importAttempt += 1;
    this.rt.reconcileGeneration += 1;
    this.rt.capabilitiesAbort?.abort();
    this.rt.capabilitiesAbort = null;
    this.rt.capabilitiesPromise = null;
  }

  // Stop work before notifying listeners about a different document. A
  // cancelled request and its notices both belong to the previous one.
  private stopDocumentWork(): void {
    this.rt.documentEpoch += 1;
    this.rt.docGeneration += 1;
    this.abortRunInternal();
    this.rt.activeStream?.abort.abort();
    this.rt.activeStream = null;
    this.rt.docAbort?.abort();
    this.rt.docAbort = null;
    this.rt.pairRequest?.abort();
    this.rt.pairRequest = null;
    this.rt.structureAbort?.abort();
    this.rt.structureAbort = null;
    this.rt.subtitleQaAbort?.abort();
    this.rt.subtitleQaAbort = null;
    this.rt.subtitleQaSeq += 1;
    this.rt.proofsheetExportAbort?.abort();
    this.rt.proofsheetExportAbort = null;
    this.rt.proofsheetExportSeq += 1;
    this.rt.targetedAbort?.abort();
    this.rt.targetedAbort = null;
  }

  private setState(update: Partial<WorkbenchSnapshot>): void {
    if (this.rt.disposed) return;
    const prev = this.state;
    const patch: Partial<WorkbenchSnapshot> = { ...update, redoCount: this.rt.future.length };
    if (update.draft && update.draft !== prev.draft) {
      const prevView = summary(prev.draft), nextView = summary(update.draft);
      const sameSession = !!prevView && prevView.session === nextView?.session;
      const srcChanged = update.sourceRevision !== undefined ? update.sourceRevision !== prev.sourceRevision
        : sameSession ? prevView.sourceRev !== nextView.sourceRev : readText(update.draft, 'source') !== readText(prev.draft, 'source');
      const tgtChanged = update.targetRevision !== undefined ? update.targetRevision !== prev.targetRevision
        : sameSession ? prevView.targetRev !== nextView.targetRev : readText(update.draft, 'target') !== readText(prev.draft, 'target');
      carryDirection(prev.draft, update.draft, !srcChanged);
      if (!('quickReply' in patch)) patch.quickReply = undefined;
      patch.editorSplices = update.editorSplices;
      if (update.sourceRevision === undefined && srcChanged) patch.sourceRevision = prev.sourceRevision + 1;
      if (update.targetRevision === undefined && tgtChanged) patch.targetRevision = prev.targetRevision + 1;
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
    // A run can span multiple partial streams and automatic quota waits.
    // End its step before listeners can edit or undo a stopped run.
    if (prev.run.kind === 'translate' && next.run !== prev.run && (next.run.kind !== 'translate' || !isRunActive(next.run))) {
      if (!this.rt.translateRun?.staged) this.rt.translateRun?.group.end?.();
    }
    if (next.draft !== prev.draft) this.active = summary(next.draft)?.session;
    if (next.draft !== prev.draft || next.semantic.long.records !== prev.semantic.long.records) {
      captureChoiceBases(next.draft, next.semantic.long);
    }
    this.state = next;
    for (const listener of this.listeners) listener();
    this.interruptRequests(prev, next);
    if (next.semantic.results !== prev.semantic.results || next.semantic.decisions !== prev.semantic.decisions) {
      this.scheduleReconcileSemantic();
    }
  }

  // Only the kernel knows whether a change moved a pair or disturbed it.
  private interruptRequests(prev: WorkbenchSnapshot, next: WorkbenchSnapshot): void {
    const revoked = prev.sendUserMemoryReferences && !next.sendUserMemoryReferences;
    const pair = this.rt.pairRequest;
    if (!revoked && (next.draft === prev.draft || (!pair && next.run.kind !== 'translate'))) return;
    const directionChanged = directionOf(next.draft) !== directionOf(prev.draft);
    const textChanged = directionChanged || next.sourceRevision !== prev.sourceRevision;
    if (pair && (revoked || directionChanged || (next.draft !== prev.draft && !pair.current(next.draft)))) {
      pair.abort();
      this.setState({ notice: 'sem:segmentChanged' });
    }
    if (!textChanged && !revoked) return;
    if (!revoked && !this.rt.translateRun?.staged && !directionChanged) return;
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
    const code = directionChanged ? 'translateDirectionChanged' : 'translateSourceChanged';
    runFail(this.host, { type: 'failed', key: sending.key, code, classification: { action: 'stop' }, now: this.clock.now() });
    this.setState({ notice: `sem:${code}` });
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
    this.rt.translateRun?.group.end?.();
    const staged = this.rt.translateRun?.staged;
    if (staged) releaseSession(staged.draft, staged.session);
    this.rt.translateRun = null;
  }

  private replaceDocumentState(nextPatch: Partial<WorkbenchSnapshot>, nextSemantic: SemanticState): void {
    const previousStructured = this.state.structuredFormat;
    this.endTyping();
    this.rt.editorComposingSide = null;
    this.rt.columnChangeAttempt += 1;
    this.stopDocumentWork();

    this.setState({
      sourceEol: '\n',
      targetEol: '\n',
      structuredFormat: null,
      subtitleQa: emptySubtitleQa(),
      subtitleQaPresetChoice: null,
      formatEnvelope: null,
      entityProfiles: [],
      importedCanonical: null,
      downloadedCanonical: null,
      ...nextPatch,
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
    // The document the cached kernel handle belonged to is gone (or was
    // replaced); free its slot instead of leaving it to the next acquire.
    if (previousStructured && this.state.structuredFormat !== previousStructured) {
      releaseStructuredDocument(previousStructured);
    }
  }

  private endTyping() {
    this.rt.lastTyping?.group?.end?.();
    this.rt.lastTyping = null;
    this.rt.composingSide = null;
  }

  private append(step: TimelineStep) {
    this.endTyping();
    for (const item of this.rt.future) if (item.kind === 'replace' && item.session) releaseSession(item.draft, item.session);
    this.rt.future = [];
    const history = this.state.history.slice();
    if (history.length === MAX_UNDO) {
      const old = history.shift()!;
      if (old.kind === 'replace' && old.session) {
        const prev = old.draft;
        if (this.state.documentCheckpoint?.entry === old) {
          old.manuscript = saveManuscript(prev);
          old.draft = materializeDraft(prev);
        }
        releaseSession(prev, old.session);
        old.session = undefined;
      }
    }
    history.push(step);
    return history;
  }

  private pushUndo(patch: MetaDelta = {}, native = false) {
    const serial = ++this.rt.historySerial;
    return { serial, history: this.append({ kind: native ? 'session' : 'meta', serial, patch }) };
  }

  private pushDocumentUndo(kind?: DocumentCheckpoint['kind']) {
    this.endTyping();
    const saved = replacement(this.host, ++this.rt.historySerial);
    const history = this.append(saved);
    const { draft, choices, reports, semantic, documentCheckpoint, formatEnvelope, entityProfiles } = this.state;
    const checkpoint = kind && workPresent(draft, choices, reports, semantic, formatEnvelope, entityProfiles)
      ? { entry: saved, kind, createdAt: this.clock.now() }
      : documentCheckpoint;
    return { history, checkpoint };
  }

  private applySemantic(update: (state: SemanticState) => SemanticState): void {
    this.setState({ semantic: update(this.state.semantic) });
  }

  private commit({
    draft: next,
    splices,
    semantic: update,
    notice: code,
    remember: push = true,
    extraPatch,
  }: CommitInput): number | null {
    const before = this.state;
    const editing = next && next !== before.draft;
    if (editing || push) this.endTyping();
    const written = editing && !summary(next) ? writeDraft(this.host, next, splices) : undefined;
    const edits = written?.edits ?? (editing && splices && !summary(next)?.utf16?.length ? replacements(before.draft, next, splices) : undefined);
    const native = !!editing && summary(next)?.info !== summary(before.draft)?.info;
    const patch = priorFields(before, next, !!update);
    const pushed = push ? this.pushUndo(patch, native) : null;
    const serial = pushed?.serial ?? null;
    let history = pushed?.history ?? before.history;
    const last = history.at(-1);
    if (!push && native && last && last.kind !== 'replace') {
      // The first delivery fills the step reserved when the run started.
      history = [...history.slice(0, -1), { kind: 'session', serial: last.serial, patch: { ...patch, ...last.patch } }];
    }
    const draft = next ?? before.draft;
    let semantic = before.semantic;
    let swapped = false;
    if (editing) {
      if (push) {
        this.rt.docAbort?.abort();
        this.rt.docAbort = null;
        this.rt.docGeneration += 1;
      }
      semantic = mapSemanticEdit(semantic, before.draft, draft, written?.splices ?? splices) as SemanticState;
      // A completed replacement preview is a fork with the same prior journal.
      if (summary(draft)?.session !== this.session) {
        releaseSession(before.draft);
        swapped = true;
      }
    }
    if (update) semantic = update(semantic);
    const extra = extraPatch?.(semantic, serial);
    this.setState({
      history, draft, semantic,
      ...(swapped ? { sourceRevision: before.sourceRevision, targetRevision: before.targetRevision + 1 } : {}),
      editorSplices: edits?.length ? { base: before.draft, edits } : undefined,
      ...(editing ? { contextTrimmed: false } : {}),
      ...(editing && push ? {
        phase: 'idle', translating: false, error: null, generation: this.rt.docGeneration, inFlight: false,
      } as const : {}),
      ...(code !== undefined && code !== null ? { notice: code } : {}),
      ...extra,
    });
    return serial;
  }

  private commitLong(
    update: (state: LongState) => { long: LongState; error?: string | null } | LongState,
    notice: string | null = null,
  ): boolean {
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

  // ---- Environment & configuration ----

  setLang(lang: UiLanguage): void { this.setState({ lang }); }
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
    const { history } = this.pushUndo({ entityProfiles: this.state.entityProfiles });
    const next = isEditing
      ? existing.map((item, idx) => (idx === editingIndex ? validated.profile : item))
      : [...existing, validated.profile];
    this.setState({ history, entityProfiles: next });
    return { ok: true, profiles: next, totalScalars: validated.totalScalars };
  }

  removeEntityProfile(index: number): boolean {
    const existing = this.state.entityProfiles;
    if (!Number.isInteger(index) || index < 0 || index >= existing.length) return false;
    const { history } = this.pushUndo({ entityProfiles: this.state.entityProfiles });
    this.setState({ history, entityProfiles: existing.filter((_, idx) => idx !== index) });
    return true;
  }

  clearEntityProfiles(): void {
    if (this.state.entityProfiles.length === 0) return;
    const { history } = this.pushUndo({ entityProfiles: this.state.entityProfiles });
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
    if (this.rt.translateRun?.staged) delete this.rt.translateRun.staged.segmentPromptReferences;
    this.setState({ documentPromptReference: null, segmentPromptReferences: {} });
  }
  setNotice(notice: NoticeState): void { this.setState({ notice }); }
  setError(error: ErrorState): void { this.setState({ error }); }
  setCapabilities(capabilities: string[] | null): void { this.setState({ capabilities }); }
  setTmEntries(entries: readonly TmEntry[]): void { this.tmEntries = entries; }
  setTermbaseEntries(entries: readonly TermbaseEntry[]): void { this.termbaseEntries = entries; }
  reviewFeatures(): string[] | null { return sessionReviewFeatures(this.state.capabilities); }
  runStructureChecks(): Promise<void> { return longRunStructureChecks(this.host); }
  runTargetedReview(plan: Parameters<typeof longRunTargetedReview>[1]): Promise<void> { return longRunTargetedReview(this.host, plan); }
  previewTargetedRepair(input: Parameters<typeof longPreviewTargetedRepair>[1], signal?: AbortSignal) {
    return longPreviewTargetedRepair(this.host, input, signal);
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
    this.endTyping();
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
  setComposition(side: 'source' | 'target', active: boolean) {
    if (active || this.rt.editorComposingSide === side) this.rt.editorComposingSide = active ? side : null;
  }
  editText(side: 'source' | 'target', value: string | Omit<TypedChanges, 'base'>, options: { composing?: boolean; coalesce?: boolean; eol?: LineEnding; typed?: TypedChanges } = {}): void { docEditText(this.host, side, value, options); }
  /** Stores the user's pick; null follows the source language. */
  setDirection(direction: 'en' | 'zh' | null): void {
    if (direction !== this.state.draft.direction) docSetDirection(this.host, direction);
  }
  recordAlignment(source: Span | null, target: Span | null, action: Exclude<PairAction, 'confirm'> = 'align', shown?: Draft): boolean {
    return docRecordAlignment(this.host, source, target, action, shown);
  }
  confirmOrder(shown: Draft): boolean { return docRecordAlignment(this.host, null, null, 'confirm', shown); }

  applyMemorySuggestion(activeIndex: number, suggestionText: string): boolean { return docApplyMemorySuggestion(this.host, activeIndex, suggestionText); }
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
  previewConsistencyFix(request: ConsistencyPropagationRequest, officialTerms: OfficialTermIndex, scan?: ConsistencyScanResult) {
    return longPreviewConsistencyFix(this.host, request, officialTerms, scan);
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

  replacementNeedsConfirm(cachedCanonicalHash?: string | null): boolean { return ioShouldConfirmImport(this.host, cachedCanonicalHash); }
  importFile(file?: ImportFileLike, options?: { localDraft?: boolean; cachedCanonicalHash?: string | null }): Promise<ImportOutcome> { return ioImportFile(this.host, file, options); }
  save(options?: Parameters<typeof ioSaveWorkfile>[1]): ExportArtifact | null { return ioSaveWorkfile(this.host, options); }
  recordConfirmedTargetProtection(rows: Parameters<typeof longRecordConfirmedTargetProtection>[1]): void {
    longRecordConfirmedTargetProtection(this.host, rows);
  }
  exportProseTxt(): ExportArtifact { return ioExportProseTxt(this.host); }
  exportTxt(): ExportArtifact { return ioExportTxt(this.host); }
  exportStructured(options?: { bilingual?: boolean }): Promise<ExportArtifact | null> { return ioExportStructured(this.host, options); }
  runSubtitleQa(options?: RunSubtitleQaOptions): Promise<SrtQaData | null> { return ioRunSubtitleQa(this.host, options); }
  exportProofsheet(options?: ExportProofsheetControllerOptions): Promise<ExportArtifact | null> { return ioExportProofsheet(this.host, options); }
  exportResult(): ExportArtifact { return ioExportResult(this.host); }
  exportMarkdown(lang: UiLanguage = this.state.lang): ExportArtifact { return ioExportMarkdown(this.host, lang); }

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
  resumableTranslate(d: Draft = this.state.draft): 'known' | null {
    return tmResumableTranslate(d);
  }
  canResumeTranslateRun(): boolean { return tmCanResumeTranslateRun(this.host); }
  /** Both layouts continue the same run, with progress and pause alongside the manuscript. */
  continueTranslation(): void {
    const paused = this.canResumeTranslateRun();
    if (!paused && !this.resumableTranslate()) return;
    this.setWorkspaceMode('manuscript');
    if (paused) this.resumeRun();
    else void this.startTranslateRun();
  }
  translateRunMatches(): boolean { return tmTranslateRunMatches(this.host); }
  holdsFinishedTranslation(): boolean { return tmHoldsFinishedTranslation(this.host); }
  pendingTranslateSources(run: RunState): { start: number; end: number }[] { return tmPendingTranslateSources(this.host, run); }
  startSemanticRun(only?: PairView[], lang?: UiLanguage): void { runStartSemantic(this.host, only, lang); }
  startTermRun(onlyIndices?: readonly number[]): void {
    // Short manuscripts have one review unit and no long-run records.
    if (onlyIndices?.includes(0) && !isLong(this.state.draft)) {
      void this.check();
      return;
    }
    runStartTerm(this.host, onlyIndices);
  }
  startTranslateRun(): Promise<void> { return tmStartTranslateRun(this.host); }
  replaceTranslationByRun(): Promise<void> { return tmReplaceTranslationByRun(this.host); }
  /** How many paragraphs a person confirmed or changed that translating again, all or the segment of `view`, would replace. */
  retranslationReplaces(view?: PairView | TranslationPart): number {
    const span = view && translationPart(view)?.targetSpan;
    return view && !span ? 0 : protectedParagraphs(this.state.draft, span ?? undefined);
  }
  /**
   * Translating again, all or the segment of `view`, would replace what a person confirmed, changed or wrote; or, all of it, a
   * long translation that is not just the last result.
   */
  retranslationNeedsConfirm(view?: PairView | TranslationPart): boolean {
    const { draft } = this.state;
    if (view) {
      const part = translationPart(view);
      if (!part?.targetSpan || !canTranslatePart(draft, part)) return false;
      return this.retranslationReplaces(part) > 0 || editedByHand(draft, part.sourceSpan, part.targetSpan);
    }
    return hasTargetContent(draft) && (this.retranslationReplaces() > 0
      || (this.state.quickReply === undefined && (sourceChars(draft) > 2000 || editedByHand(draft))));
  }
  /** The user said to replace it. */
  retranslate(options: { translationClosed?: boolean } = {}): Promise<void> {
    return translateInReviewDocument(this.host, { ...options, replace: true });
  }
  /** The quota can be empty while a specific delivery is still owed. */
  translationClosed(pool: PoolView, view?: PairView | TranslationPart | 'resume'): boolean {
    if (pool.kind !== 'success') return false;
    if (!pool.data.translation_enabled) return true;
    if (pool.data.translations.remaining && pool.data.characters.remaining) return false;
    const draft = this.state.draft;
    if (view && view !== 'resume') return !this.pendingPairs(draft, [view]).has(view);
    return !this.rt.translationNumber.pending(draft, this.rt.documentEpoch, view !== 'resume' && hasTargetContent(draft));
  }

  pendingPairs(draft: Draft, views: readonly (PairView | TranslationPart)[]) {
    const pending = new Set<PairView | TranslationPart>();
    const numbers = this.rt.translationNumber.pendingPairs();
    if (numbers.size) {
      const candidates = views.flatMap(view => {
        const part = translationPart(view);
        return part ? [{ view, part }] : [];
      });
      const prefix = directionOf(draft) + '.';
      translationKeys(draft, candidates.map(c => c.part)).forEach((key, i) => {
        if (key && numbers.has(prefix + key)) pending.add(candidates[i]!.view);
      });
    }
    return pending;
  }
  translatePair(viewOrIndex: PairView | TranslationPart | number, asked?: Draft): Promise<void> { return tmTranslatePair(this.host, viewOrIndex, asked); }
}

export function createWorkbenchController(options?: WorkbenchControllerOptions): WorkbenchController {
  return new WorkbenchController(options);
}
