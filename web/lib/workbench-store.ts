// Shared store types, constants, pure manuscript helpers, and internal host
// contract for the WuwaTerm workbench controller submodules. Zero React imports.
import { normalizeEntityProfilesForSave, type EntityProfile } from './entity-profiles.ts';
import { alignmentsForCopy, hasDocument, readTranslationState, translationStateFor } from './draft-ownership.ts';
import type { TranslationState } from './ownership-state.ts';
import type { Notice } from './ownership.ts';
import type { SegmentDraft } from './document-stream.ts';
import {
  CAPABILITY_PROMPT_REFERENCES,
  CAPABILITY_USER_MEMORY_CONTEXT,
  PROMPT_REFERENCES_SHAPE,
  validPromptReferences,
} from './knowledge-query.js';
import { reconcileLong, sameAlignments, segmentInputs, workfileParts, type TargetedReviewState } from './long-review.ts';
import {
  MAX_V4_CHOICES,
  canonicalManuscript,
  recoverableWorkPresent,
  type AlignmentRemap,
  type InvalidatedAlignment,
} from './manuscript.js';
import { msg } from './messages.ts';
import { paragraphProtectionForSave } from './workbench-protection.ts';
import { CAPABILITY_DOCUMENT_TRANSLATION } from './document-wire.js';
import { longHoldsWork } from './semantic-state.js';
import type { StructureState } from './structure-layer.ts';
import {
  defaultSrtQaPreset,
  type SrtQaData,
  type SrtQaPreset,
  type StructuredFormatEnvelope,
} from './structured-formats.ts';
import type { LocalStructureChecker, StructureKernelClient } from './structure-worker-client.ts';
import type { TermbaseEntry } from './termbase.ts';
import type { TmServiceBasis } from './tm-live-provenance.ts';
import type { TmEntry, TmSimilarIndex } from './translation-memory.ts';
import type { UiLanguage } from './ui-language.ts';
import { pickWire } from './wire-pick.js';
import { semanticWorkfileParts } from './workbench-persistence.ts';
import type {
  AutoPropagateFeedback, Choice, DocumentCheckpoint, DocumentPhase, Draft, DraftEditSplices, ErrorState,
  FormatEnvelopeV6, LongCtx, LongState, NoticeState, Pair, PairView, ParagraphProtectionEntry, PromptReferenceItem, PromptReferenceRecord, PromptReferencesData,
  Resolution, RunItem, RunKind, RunState, SemanticActionRecord, SemanticState, SessionBasis, Snapshot, Span,
  TmRunReceipt, Undo,
} from './workbench-model.ts';
import { directionOf } from './direction.js';

export const MAX_CHOICES = MAX_V4_CHOICES;
export const MAX_UNDO = 50;
export const TYPING_COALESCE_MS = 1200;
export const EMPTY_DRAFT: Draft = { source: '', target: '', direction: null, alignments: null };

/**
 * Deterministic SubRip QA (`subtitle-qa-v1`) session state. Never persisted to
 * manuscripts, undo history, or browser storage; cleared when the document is
 * replaced or is not an SRT file.
 */
export type SubtitleQaState = {
  phase: 'idle' | 'running' | 'ready' | 'error';
  preset: SrtQaPreset | null;
  data: SrtQaData | null;
  errorCode: string | null;
  documentEpoch: number;
  sourceRevision: number;
  targetRevision: number;
  draft: Draft | null;
  structuredFormat: StructuredFormatEnvelope | null;
};

export const emptySubtitleQa = (): SubtitleQaState => ({
  phase: 'idle',
  preset: null,
  data: null,
  errorCode: null,
  documentEpoch: 0,
  sourceRevision: 0,
  targetRevision: 0,
  draft: null,
  structuredFormat: null,
});

export type CurrentSubtitleQaView =
  | { status: 'hidden' }
  | { status: 'loading'; preset: SrtQaPreset }
  | { status: 'error'; preset: SrtQaPreset; errorCode: string }
  | { status: 'ready'; preset: SrtQaPreset; data: SrtQaData };

/** Effective SubRip QA preset for the live document: explicit session choice or direction default. */
export function effectiveSubtitleQaPreset(
  snapshot: Pick<WorkbenchSnapshot, 'draft' | 'subtitleQaPresetChoice'>,
): SrtQaPreset {
  return snapshot.subtitleQaPresetChoice ?? defaultSrtQaPreset(directionOf(snapshot.draft));
}

/**
 * Single source of truth for Subtitle QA freshness across the QA panel,
 * overview button, review badge, and proofsheet export. Requires an exact match
 * on `(structuredFormat, documentEpoch, sourceRevision, targetRevision, draft, preset)`
 * so stale or loading states never show old findings or report a false pass.
 */
export function currentSubtitleQaView(
  snapshot: Pick<
    WorkbenchSnapshot,
    'structuredFormat' | 'documentEpoch' | 'sourceRevision' | 'targetRevision' | 'draft' | 'subtitleQa' | 'subtitleQaPresetChoice'
  >,
): CurrentSubtitleQaView {
  if (snapshot.structuredFormat?.kind !== 'srt') return { status: 'hidden' };
  const preset = effectiveSubtitleQaPreset(snapshot);
  const qa = snapshot.subtitleQa;
  const fresh = qa.structuredFormat === snapshot.structuredFormat
    && qa.documentEpoch === snapshot.documentEpoch
    && qa.sourceRevision === snapshot.sourceRevision
    && qa.targetRevision === snapshot.targetRevision
    && qa.draft === snapshot.draft
    && qa.preset === preset;
  if (!fresh) return { status: 'loading', preset };
  if (qa.phase === 'ready' && qa.data !== null) {
    return { status: 'ready', preset, data: qa.data };
  }
  if (qa.phase === 'error' && qa.errorCode !== null) {
    return { status: 'error', preset, errorCode: qa.errorCode };
  }
  return { status: 'loading', preset };
}

/**
 * Precedents are sent by default only because the Core evaluation's M′ gates
 * (same-sense reuse and led-astray) were met for them; re-read the C2 receipt
 * when the backend pin moves and turn this off if they are not.
 */
export const PRECEDENTS_DEFAULT_ON = true;

export const chars = (text: string) => Array.from(text);
export const slice = (list: string[], start: number, end: number) => list.slice(start, end).join('');
export const sliceEquals = (text: string, span: Span | null) => !!span && slice(chars(text), span.start, span.end) === span.text;

/**
 * The notice of an edit transaction that touched explicit alignments: `editedAlignments` when it left none of them,
 * `editedAlignmentsPartial` when it invalidated only some, else null (kept, shifted, resized or emptied-target entries only).
 */
export const alignmentNotice = (prev: Draft['alignments'], remap: AlignmentRemap): 'editedAlignments' | 'editedAlignmentsPartial' | null =>
  prev === null || prev.length === 0 ? null
    : remap.alignments !== null && remap.alignments.length === 0 ? 'editedAlignments'
      : remap.invalidated.length > 0 ? 'editedAlignmentsPartial' : null;

/** The session list of invalidated alignments keeps the latest entries, at most the 64 an alignment list can hold. */
export const MAX_SESSION_INVALIDATIONS = 64;
export const appendInvalidations = (list: readonly InvalidatedAlignment[], added: readonly InvalidatedAlignment[]): InvalidatedAlignment[] =>
  (added.length ? [...list, ...added].slice(-MAX_SESSION_INVALIDATIONS) : [...list]);

/**
 * One undo or redo step: the workbench state before (undo) or after (redo) one edit transaction, with the session list of
 * alignments that edits invalidated, so stepping back restores every entry a transaction took out. `checkpoint` is the protected
 * document checkpoint an undo of a document replacement cleared, restored when that replacement is redone.
 */
export type PendingLongReconcile = { baseDraft: Draft; baseLong: LongState };

export type UndoEntry = Undo & {
  invalidations?: InvalidatedAlignment[];
  checkpoint?: DocumentCheckpoint;
  pendingLong?: PendingLongReconcile | null;
};
export const invalidationsOf = (entry: Undo): InvalidatedAlignment[] => (entry as UndoEntry).invalidations ?? [];
export const defaultUid = () => (typeof crypto !== 'undefined' && 'randomUUID' in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`);

export type WorkbenchPost = (
  path: string,
  body: object,
  options?: { signal?: AbortSignal; reviewFeatures?: boolean | readonly string[]; allowInvalidJson?: boolean },
) => Promise<{ response: Response; value: unknown }>;

export type WorkbenchStreamPost = (
  path: string,
  body: object,
  options?: { signal?: AbortSignal },
) => Promise<Response>;

export type PendingCompletedTranslation = {
  source: string;
  direction: 'en' | 'zh';
  alignments: Draft['alignments'];
  promptRefsOn: boolean;
  /** The unit Core delivered: the source range it translated and where its text is in the reply. */
  unit: { core_start: number; core_end: number; at: { start: number; end: number } };
  reply: {
    text: string;
    kind: 'noop' | 'exact' | 'fuzzy' | 'llm' | null;
    direction: 'en' | 'zh' | null;
    dictionary_miss: boolean;
    request_id: string | null;
    prompt_references?: unknown;
  };
};

/**
 * Session-only state of a quick translation as it streams in.
 * Never persisted to manuscripts, undo history, TM, or browser storage.
 */
export type TranslationStreamState = {
  status: 'streaming' | 'ready_unapplied';
  source: string;
  direction: 'en' | 'zh';
  totalSegments: number;
  completedSegments: number;
  stage: string;
  previewText: string;
  userEditedTarget: boolean;
  requestId: string | null;
  pendingComplete: PendingCompletedTranslation | null;
};

export type ActiveTranslationStream = {
  abort: AbortController;
  generation: number;
  epoch: number;
  source: string;
  startTargetRevision: number;
  userEditedTarget: boolean;
  receivedAnySegment: boolean;
};

export type WorkbenchFetchCapabilities = (signal: AbortSignal) => Promise<string[]>;

/**
 * How the one document workspace is laid out. `quick`: a short source and its translation side by side; `manuscript`: the
 * same document with alignments, term and semantic review, save and export. Both modes edit the same draft, history and
 * reports; a long document, an imported manuscript or the user's explicit switch moves to `manuscript`, never back on its own.
 */
export type WorkspaceMode = 'quick' | 'manuscript';

/** What the last whole-text translation returned, for the quick view; it describes the draft only while both texts match. */
export type QuickTranslation = {
  source: string;
  text: string;
  kind: 'noop' | 'exact' | 'fuzzy' | 'llm' | null;
  direction: 'en' | 'zh';
  dictionaryMiss: boolean;
  requestId: string | null;
};

export type WorkbenchClock = {
  now: () => number;
  setTimeout: (fn: () => void, ms: number) => unknown;
  clearTimeout: (id: unknown) => void;
  setInterval: (fn: () => void, ms: number) => unknown;
  clearInterval: (id: unknown) => void;
};

export type WorkbenchControllerOptions = {
  post?: WorkbenchPost;
  streamPost?: WorkbenchStreamPost;
  fetchCapabilities?: WorkbenchFetchCapabilities;
  clock?: WorkbenchClock;
  onPoolRefresh?: () => void;
  uid?: () => string;
  initialCapabilities?: string[] | null;
  initialLang?: UiLanguage;
  initialMode?: WorkspaceMode;
  /** Current confirmed TM entries held by the workspace (page memory or self-hosted SQLite). */
  getTmEntries?: () => readonly TmEntry[];
  /** Current local termbase entries held by the workspace (page memory only). */
  getTermbaseEntries?: () => readonly TermbaseEntry[];
  /** Synchronous best-known server dictionary/game-version basis for filtering stale TM few-shot candidates. */
  getTmServiceBasis?: (latest: Snapshot | null) => TmServiceBasis;
  /** Freshly resolves live server dictionary identity before batch TM auto-reuse; must fail closed when unavailable. */
  resolveTmAutoReuseBasis?: (latest: Snapshot | null) => Promise<TmServiceBasis>;
  /** Optional local structure-check runner override (defaults to the lazy WASM Web Worker client). */
  localStructureCheck?: LocalStructureChecker;
  /** Disable spawning the local WASM Web Worker (forces transparent HTTP fallback). */
  disableLocalStructureWorker?: boolean;
};

export type WorkbenchSnapshot = {
  draft: Draft;
  choices: Choice[];
  imported: Choice[];
  reports: Snapshot[];
  history: UndoEntry[];
  documentCheckpoint: DocumentCheckpoint | null;
  /**
   * Alignments that edit transactions took out of the list this session (reason and the entry before the edit). Session state
   * only: undo entries and the document checkpoint carry it, a saved manuscript never does, and nothing writes it to browser storage.
   */
  alignmentInvalidations: InvalidatedAlignment[];
  semantic: SemanticState;
  basis: SessionBasis;
  capabilities: string[] | null;
  phase: DocumentPhase;
  translating: boolean;
  sourceDirtyForTranslation: boolean;
  notice: NoticeState;
  /** The latest translation or semantic-review request had context trimmed to fit the 32 KiB body limit. */
  contextTrimmed: boolean;
  error: ErrorState;
  pairTranslating: number | null;
  importedCanonical: string | null;
  downloadedCanonical: string | null;
  run: RunState;
  now: number;
  /** Monotonic per-side raw-text revision counters used to validate editor EditRangeHint ranges. */
  sourceRevision: number;
  targetRevision: number;
  resetSignal: number;
  documentEpoch: number;
  generation: number;
  inFlight: boolean;
  lang: UiLanguage;
  usePrecedents: boolean;
  lastSemanticAction: SemanticActionRecord | null;
  workspaceMode: WorkspaceMode;
  lastTranslation: QuickTranslation | null;
  /** Session-only progressive streaming preview & edit-protected completion state; never persisted or auto-committed to TM. */
  translationStream: TranslationStreamState | null;
  segmentDraft: SegmentDraft | null;
  /**
   * What the last press said about translation the user wrote: the run takes it in as done, so the draft no longer
   * reports it afterwards. Holds while the source is the one it names lines of.
   */
  handNotices: { source: string; notices: Notice[] } | null;
  /** How many undone steps redo can bring back; kept in the snapshot so a view re-renders when it changes. */
  redoCount: number;
  /**
   * Layer 1 structure checks (Core ADR 0022): session state only. Undo entries, the document checkpoint and every manuscript
   * format leave it out, and nothing writes it to browser storage; a result shows only while its segment's texts are unchanged.
   */
  structure: StructureState;
  /**
   * Targeted review targets (Core ADR 0024 stage 2, `POST /v1/reviews/targets`): session state only. Keyed by segment content
   * hashes, never persisted to manuscripts, undo history or browser storage.
   */
  targetedReview: TargetedReviewState;
  /**
   * Non-text TM incremental reuse receipt for the most recent multi-segment translation run (ADR 0023):
   * counts and provenance only, never segment text, never written to manuscripts or browser storage.
   */
  tmReceipt: TmRunReceipt | null;
  /** True while an incremental TM run is resolving dictionary identity or Layer 1 structure checks before batch translation. */
  tmPreparing: boolean;
  /** Session-only toggle for requesting `prompt_references` with a translation; never persisted. */
  includePromptReferences: boolean;
  /** Opt-in for personal glossary and similar TM matches, independent of manuscript context. */
  sendUserMemoryReferences: boolean;
  /** Session-only prompt-references record for the latest whole-document translation; never persisted. */
  documentPromptReference: PromptReferenceRecord | null;
  /** Session-only prompt-references records keyed by 0-based segment index; never persisted. */
  segmentPromptReferences: Record<number, PromptReferenceRecord>;
  /** Session-only parsed structured localization skeleton (SRT/CSV/TSV/KV JSON); its persisted form is `formatEnvelope`. Never written to browser storage. */
  structuredFormat: StructuredFormatEnvelope | null;
  /** Session-only deterministic SubRip QA (`subtitle-qa-v1`) state for the active SRT document; never persisted. */
  subtitleQa: SubtitleQaState;
  /** Session-only explicit Subtitle QA preset choice for the current document (`null` follows the effective direction). */
  subtitleQaPresetChoice: SrtQaPreset | null;
  /**
   * The persisted form of `structuredFormat` (the v6 format envelope), with its content digests computed once when the
   * skeleton was imported or its columns changed, never per keystroke. Session state; written only to a saved v6 file.
   */
  formatEnvelope: FormatEnvelopeV6 | null;
  /** Target paragraphs a person edited or confirmed; automatic propagation never overwrites them (v6 paragraph protection). */
  paragraphProtection: ParagraphProtectionEntry[];
  /** Session-only 0-based target paragraph indices written by machine translation and still untouched (whitelist; carried in undo/redo, never persisted). */
  untouchedMachineTargetSegments: readonly number[];
  /** Session-only toggle: auto-propagate confirmed segment translations to untouched same-context identical segments (default ON). */
  autoPropagateOnConfirm: boolean;
  /** Session-only feedback for the most recent auto-propagation check/batch, carrying its optional single-step undo serial. */
  lastAutoPropagate: AutoPropagateFeedback | null;
  /**
   * Character profiles for `long-doc-ledger-v1` (Core ADR 0026): at most 6 entries / 180 scalars.
   * Persisted in `.wuwaterm` v7 workfiles, cleared when the manuscript is cleared or replaced, and never written to browser storage.
   */
  entityProfiles: readonly EntityProfile[];
};

/** Session-only baseline translation recorded per segment (page memory only; never persisted). */
export type TranslationBaseline = {
  targetText: string;
  promptReferences: readonly PromptReferenceItem[] | null;
  origin?: 'machine' | 'human';
};

export type TranslateRunPlan = {
  /** `blank` fills an empty translation; `resume` adds what is missing from one. */
  kind: 'blank' | 'resume';
  source: string;
  direction: 'en' | 'zh';
  /** How many units Core has delivered to this run: one per finished item. */
  received: number;
  /** The undo steps of this run's own writes; taking one back ends the run. */
  serials: number[];
  /** The translation as the run last left it. */
  expectedTarget: string;
  /** The user changed the translation while the run was writing it. */
  edited?: boolean;
  /** The rows the run's last write left translated: a pairing made or dropped since names other ones. */
  leftDone?: string;
  trackTmModelCalls?: boolean;
  /** Freshly resolved server basis captured when an incremental TM run started, used to filter stale few-shot candidates. */
  tmBasis?: TmServiceBasis;
  /**
   * Deferred commit for `sourceDirtyForTranslation` incremental updates: keeps the user's
   * existing target untouched in the editor until the first untranslated segment succeeds.
   */
  staged?: {
    draft: Draft;
    structure?: StructureState;
    tmReceipt?: TmRunReceipt;
    /** The alignments the run started from; a later change to them ends the staged commit (compared by value, never serialized). */
    baseAlignments: Draft['alignments'];
    segmentPromptReferences?: Record<number, PromptReferenceRecord>;
  };
  /** The undo step taken when the run first wrote over a translation; undoing it brings that translation back. */
  replacedSerial?: number;
};

export type CompositionState = {
  side: 'source' | 'target';
  base: Draft;
  invalidations: InvalidatedAlignment[];
  semantic: SemanticState;
  mapped: SemanticState | null;
};

export type CommitInput = {
  draft?: Draft;
  splices?: DraftEditSplices;
  semantic?: (state: SemanticState) => SemanticState;
  notice?: string | null;
  remember?: boolean;
  invalidated?: readonly InvalidatedAlignment[];
  extraPatch?: (nextSemantic: SemanticState, serial: number | null) => Partial<WorkbenchSnapshot>;
};

export type WorkbenchRuntimeState = {
  disposed: boolean;
  docAbort: AbortController | null;
  docGeneration: number;
  activeStream: ActiveTranslationStream | null;
  importAttempt: number;
  columnChangeAttempt: number;
  historySerial: number;
  activeTypingTx: { side: 'source' | 'target'; at: number; serial: number } | null;
  future: UndoEntry[];
  composition: CompositionState | null;
  documentEpoch: number;
  reconcileGeneration: number;
  capabilitiesAbort: AbortController | null;
  capabilitiesPromise: Promise<string[]> | null;
  structureAbort: AbortController | null;
  structureWorker: StructureKernelClient | null;
  subtitleQaAbort: AbortController | null;
  subtitleQaSeq: number;
  proofsheetExportAbort: AbortController | null;
  proofsheetExportSeq: number;
  targetedAbort: AbortController | null;
  tmPrepareAbort: AbortController | null;
  tmPrepareGeneration: number;
  /** The draft a retranslation is being prepared from; undo cancels that preparation instead of an earlier edit. */
  tmPrepareReplaceDraft: Draft | null;
  tmSimilarIndex: { entries: readonly TmEntry[]; index: TmSimilarIndex } | null;
  runGeneration: number;
  runAbort: AbortController | null;
  inflight: { key: string; attempt: number } | null;
  translateRun: TranslateRunPlan | null;
  pairAbort: AbortController | null;
  waitTimeout: unknown;
  waitInterval: unknown;
  waitTarget: number | null;
  pumping: boolean;
  /** Whether the review inspector panel is open; when closed, editText defers reconcileLong until needed. */
  reviewOpen: boolean;
  pendingLong: PendingLongReconcile | null;
  /** The draft and ownership revision that `state.semantic.long` was last reconciled against. */
  longSynced: { draft: Draft; rev: number };
};

/** Internal narrow host interface shared by controller submodules. */
export type WorkbenchHost = {
  readonly post: WorkbenchPost;
  readonly streamPost: WorkbenchStreamPost;
  readonly fetchCapabilities: WorkbenchFetchCapabilities;
  readonly clock: WorkbenchClock;
  readonly onPoolRefresh: () => void;
  readonly uid: () => string;
  readonly resolveTmAutoReuseBasis: (latest: Snapshot | null) => Promise<TmServiceBasis>;
  readonly runLocalStructureChecks: LocalStructureChecker;
  readonly rt: WorkbenchRuntimeState;
  getState(): WorkbenchSnapshot;
  setState(update: Partial<WorkbenchSnapshot>): void;
  flushPendingLong(): void;
  currentTmEntries(): readonly TmEntry[];
  currentTermbaseEntries(): readonly TermbaseEntry[];
  currentTmServiceBasis(): TmServiceBasis;
  recordTranslationBaseline(direction: 'en' | 'zh', sourceText: string, baseline: TranslationBaseline): void;
  getTranslationBaseline(direction: 'en' | 'zh', sourceText: string): TranslationBaseline | null;
  reviewFeatures(): string[] | null;
  longCtx(basis?: SessionBasis): LongCtx;
  requestFeatures(): Promise<string[]>;
  discardInFlight(): void;
  abortRunInternal(): void;
  replaceDocumentState(nextPatch: Partial<WorkbenchSnapshot>, nextSemantic: SemanticState): void;
  pushUndo(): { history: UndoEntry[]; serial: number };
  pushDocumentUndo(kind?: DocumentCheckpoint['kind']): { history: UndoEntry[]; checkpoint: DocumentCheckpoint | null };
  canUndoLast(serial: number): boolean;
  applySemantic(update: (state: SemanticState) => SemanticState): void;
  commit(input: CommitInput): number | null;
  commitLong(update: (state: LongState) => { long: LongState; error?: string | null } | LongState, notice?: string | null): boolean;
  viewsFor(): { draft: Draft; long: boolean; pairs: Pair[]; items: PairView[] };
  precedentItems(d: Draft, state: SemanticState): { span: Span; choice: string; rendering: string | null }[];
  clearWaitTimers(): void;
  syncWaitTimer(): void;
  dispatchRun(event: Record<string, unknown>): void;
  failRun(event: Record<string, unknown> & { now: number }): void;
  startBatch(kind: RunKind, items: { key: string; index: number }[]): void;
  resetRun(): void;
  undo(): void;
  executeRunItem(kind: RunKind, item: RunItem, signal: AbortSignal, generation: number, epoch: number): Promise<void>;
  startTranslateRun(): Promise<void>;
  replaceTranslationByRun(): Promise<void>;
  startIncrementalTmTranslateRun(
    startDraft: Draft,
    tmEntries: readonly TmEntry[],
    isBlankMode: boolean,
    options?: { requireReuse?: boolean; stageUntilFirstSuccess?: boolean },
  ): Promise<boolean>;
};

export const defaultClock: WorkbenchClock = {
  now: () => Date.now(),
  setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
  clearTimeout: id => globalThis.clearTimeout(id as ReturnType<typeof setTimeout>),
  setInterval: (fn, ms) => globalThis.setInterval(fn, ms),
  clearInterval: id => globalThis.clearInterval(id as ReturnType<typeof setInterval>),
};

function sameResolutions(a: readonly Resolution[] | null, b: readonly Resolution[]): boolean {
  if (a === b) return true;
  if (a === null || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    const x = a[i];
    const y = b[i];
    if (x === y) continue;
    if (!x || !y
      || x.mention_id !== y.mention_id
      || x.choice !== y.choice
      || (x.candidate_id ?? undefined) !== (y.candidate_id ?? undefined)) {
      return false;
    }
  }
  return true;
}

/**
 * Whether a stored report snapshot still matches the current draft and active resolutions by direct
 * value comparison (no full-manuscript serialization or cache).
 */
export function snapshotMatchesDocument(
  snapshot: Pick<Snapshot, 'source' | 'target' | 'direction' | 'alignments' | 'resolutions'> | null | undefined,
  draft: Draft,
  resolutions: readonly Resolution[],
): boolean {
  if (!snapshot) return false;
  return snapshot.direction === directionOf(draft)
    && snapshot.source === draft.source
    && snapshot.target === draft.target
    && sameAlignments(snapshot.alignments, draft.alignments)
    && sameResolutions(snapshot.resolutions, resolutions);
}

/**
 * Verify a deferred segment view still binds to the exact live draft (and, when given, the exact live
 * target segment record and choice identity), rejecting edits that shifted absolute offsets or swapped
 * the target record while allowing unrelated edits to other segments' records.
 */
export function liveSegmentMatchesView(
  live: Pick<WorkbenchSnapshot, 'draft' | 'semantic'>,
  expected: {
    draft: Draft;
    index: number;
    sCore?: string;
    tCore?: string;
    record?: LongState['records'][number];
    choice?: { source_span: Span; choice: string; candidate_id?: string | null };
  },
): boolean {
  if (live.draft !== expected.draft) return false;
  if (expected.record !== undefined && live.semantic.long.records[expected.index] !== expected.record) return false;
  const liveItem = segmentInputs(live.draft).items[expected.index];
  if (!liveItem || liveItem.pair.index !== expected.index) return false;
  if (expected.sCore !== undefined && liveItem.sourceCore !== expected.sCore) return false;
  if (expected.tCore !== undefined && liveItem.targetCore !== expected.tCore) return false;
  if (expected.choice !== undefined) {
    const rec = live.semantic.long.records[expected.index];
    if (!rec) return false;
    const match = rec.choices.find(
      c => c.source_span.start === expected.choice!.source_span.start
        && c.source_span.end === expected.choice!.source_span.end
        && c.source_span.text === expected.choice!.source_span.text,
    );
    if (!match
      || match.choice !== expected.choice.choice
      || (match.candidate?.candidate_id ?? null) !== (expected.choice.candidate_id ?? null)) {
      return false;
    }
  }
  return true;
}

/** Verify a deferred long-choice history position still refers to the same live history entry. */
export function historyEntryMatchesLive(
  liveHistory: readonly LongState['history'][number][],
  position: number,
  expectedEntry: LongState['history'][number],
): boolean {
  const current = liveHistory[position];
  if (!current) return false;
  if (current === expectedEntry) return true;
  return current.source_hash === expectedEntry.source_hash
    && current.source_span.start === expectedEntry.source_span.start
    && current.source_span.end === expectedEntry.source_span.end
    && current.source_span.text === expectedEntry.source_span.text
    && current.choice === expectedEntry.choice
    && (current.candidate?.candidate_id ?? null) === (expectedEntry.candidate?.candidate_id ?? null);
}

export function cleanSnapshot(snapshot: Snapshot) {
  const { source, target, direction, alignments, report } = snapshot;
  return { source, target, direction, alignments, report, ...(snapshot.resolutions === null ? {} : { resolutions: snapshot.resolutions }) };
}

export type WorkfileExtras = {
  formatEnvelope?: FormatEnvelopeV6 | null;
  paragraphProtection?: readonly ParagraphProtectionEntry[];
  entityProfiles?: readonly EntityProfile[];
  /** Who translated what. Left out, it is taken from the draft; null writes a copy without it, for older clients. */
  translationState?: TranslationState | null;
};

/**
 * The manuscript payload: the v1/v2 parts, for long-mode term review the v3 parts (manuscript-v3 SPEC "Writing"), and the
 * translation state (manuscript-v8).
 * `basis` is the session basis, so a record whose result another live response superseded is written stale.
 * Throws long_state_out_of_sync when the long state does not line up with the segments.
 */
export function manuscriptBody(
  nextDraft: Draft,
  nextChoices: Choice[],
  nextReports: Snapshot[],
  semantic: SemanticState,
  basis: SessionBasis,
  extras: WorkfileExtras = {},
) {
  const state = extras.translationState === undefined ? translationStateFor(nextDraft) : extras.translationState;
  // Off-thread callers (canonical.worker.ts) pass a structuredClone Draft without the main thread's WeakMap entry;
  // restore the encoded translationState so workfileParts computes the exact same pairing.
  if (state && !hasDocument(nextDraft)) readTranslationState(nextDraft, state);
  // Without the state the alignments are all a file says about what is translated; the records follow what it keeps.
  const draft = state ? nextDraft : { ...nextDraft, alignments: alignmentsForCopy(nextDraft) };
  const long = draft === nextDraft ? semantic.long : reconcileLong(semantic.long, nextDraft, draft);
  const parts = workfileParts(long, draft, { basis });
  const base = {
    ...draft,
    direction: directionOf(nextDraft),
    choices: nextChoices,
    history: nextReports.map(cleanSnapshot),
    ...parts,
    // Empty extras write no key, so an ordinary manuscript keeps its lower format and its exact bytes.
    ...(extras.formatEnvelope ? { format_envelope: extras.formatEnvelope } : {}),
    // Anchored the same way for the leave guard and for a save, so the two can never disagree.
    ...(extras.paragraphProtection?.length ? { paragraph_protection: paragraphProtectionForSave(extras.paragraphProtection, nextDraft.target) } : {}),
    // Trimmed before handing to the v7 container writer; empty profiles keep v6 or lower.
    ...(extras.entityProfiles?.length ? { entity_profiles: normalizeEntityProfilesForSave(extras.entityProfiles) } : {}),
    ...(state ? { translation_state: state } : {}),
  };
  return semanticWorkfileParts(base, semantic);
}

/**
 * Whether the workbench holds work that replacing the manuscript would lose: the texts, alignments, choices and reports,
 * semantic decisions and results, v6 envelope/protection, v7 character profiles, and the long-mode records, choices and
 * choice history. One predicate for the save state, clearing and a received draft, so they cannot disagree.
 */
export function workPresent(
  draft: Draft,
  choices: Choice[],
  reports: Snapshot[],
  semantic: SemanticState,
  protection: readonly ParagraphProtectionEntry[] = [],
  envelope: FormatEnvelopeV6 | null = null,
  entityProfiles: readonly EntityProfile[] = [],
): boolean {
  return recoverableWorkPresent({ ...draft, choices, reports })
    || semantic.decisions.length > 0
    || semantic.results.length > 0
    || protection.length > 0
    || envelope !== null
    || entityProfiles.length > 0
    || longHoldsWork(semantic.long);
}

export function canonicalOf(
  nextDraft: Draft,
  nextChoices: Choice[],
  nextReports: Snapshot[],
  semantic: SemanticState,
  basis: SessionBasis,
  extras: WorkfileExtras = {},
): string | null {
  try { return canonicalManuscript(manuscriptBody(nextDraft, nextChoices, nextReports, semantic, basis, extras)); } catch { return null; }
}

export function isRunActive(run: RunState, pairTranslating: number | null = null): boolean {
  return run.phase === 'running'
    || run.phase === 'waiting'
    || (run.phase === 'paused' && run.items.some(i => i.status === 'sending'))
    || pairTranslating !== null;
}

export function failureFields(response: Response, value: unknown): { requestId?: string; retryAfter?: number } {
  const body = value && typeof value === 'object' ? value as { request_id?: unknown; retry_after_seconds?: unknown } : {};
  const header = Number(response.headers.get('retry-after'));
  const retryAfter = typeof body.retry_after_seconds === 'number'
    ? body.retry_after_seconds
    : Number.isFinite(header) && header > 0 ? header : undefined;
  return {
    ...(typeof body.request_id === 'string' && body.request_id ? { requestId: body.request_id } : {}),
    ...(retryAfter !== undefined ? { retryAfter } : {}),
  };
}

export function errorFrom(cause: unknown, fallbackKey: string): ErrorState {
  const code = cause instanceof Error && 'code' in cause ? String((cause as Error & { code?: unknown }).code) : '';
  const errors = msg('zh').errors as Record<string, string>;
  return code && Object.hasOwn(errors, code) ? { code } : { code: fallbackKey };
}

export function detailOf(cause: unknown): { requestId?: string; retryAfter?: number } {
  return cause && typeof cause === 'object' && 'gahDetail' in cause
    ? (cause as { gahDetail: { requestId?: string; retryAfter?: number } }).gahDetail
    : {};
}

export function emptyPromptReferencesData(): PromptReferencesData {
  return { calls: [], items: [], knowledge_revisions: [], truncated: false };
}

export function resolvePromptReferences(
  rawPromptReferences: unknown,
  kind: PromptReferenceRecord['translationKind'],
): PromptReferencesData | null {
  const references = pickWire(rawPromptReferences, PROMPT_REFERENCES_SHAPE);
  if (validPromptReferences(references)) return references as PromptReferencesData;
  if (rawPromptReferences === undefined && (kind === 'exact' || kind === 'fuzzy' || kind === 'noop')) {
    return emptyPromptReferencesData();
  }
  return null;
}

/** Whether personal references can be shared with the model: a translation takes them when Core says both. */
export function userMemoryContextOn(capabilities: readonly string[] | null): boolean {
  return Boolean(capabilities?.includes(CAPABILITY_DOCUMENT_TRANSLATION) && capabilities.includes(CAPABILITY_USER_MEMORY_CONTEXT));
}

/** Whether a translation reports the references it used: Core can, and the user asked for them. */
export function promptReferencesOn(state: { capabilities: readonly string[] | null; includePromptReferences: boolean }): boolean {
  return Boolean(state.includePromptReferences && state.capabilities?.includes(CAPABILITY_PROMPT_REFERENCES));
}

export function nextDraftRevisions(
  state: Pick<WorkbenchSnapshot, 'draft' | 'sourceRevision' | 'targetRevision'>,
  nextDraft: Draft,
): { sourceRevision: number; targetRevision: number } {
  return {
    sourceRevision: nextDraft.source !== state.draft.source ? state.sourceRevision + 1 : state.sourceRevision,
    targetRevision: nextDraft.target !== state.draft.target ? state.targetRevision + 1 : state.targetRevision,
  };
}
