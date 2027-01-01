import type { EntityProfile } from './entity-profiles.ts';
import type { StructuredFormatEnvelope, StructuredParseResult } from './structured-formats.ts';
import type {
  ChoiceKind,
  ContractFormatEnvelopeV6,
  ContractParagraphProtectionEntryV6,
  Direction,
  ReasonValueV5,
  RecordStatus,
  SemanticCategory,
  SemanticConfidence,
  SemanticDecisionKind,
  SemanticOrigin,
  SemanticResponseStatus,
  SuggestionWithheldReason,
  TermEffect,
  TruncatedReason,
  Verdict,
} from './generated/manuscript-contract.ts';

export type ScalarOffset = number & { readonly __coordinate?: 'scalar' };
export type Utf16Offset = number & { readonly __coordinate?: 'utf16' };
export type SegmentIndex = number & { readonly __coordinate?: 'segment-index' };

export const scalarOffset = (value: number): ScalarOffset => value as ScalarOffset;
export const utf16Offset = (value: number): Utf16Offset => value as Utf16Offset;
export const segmentIndex = (value: number): SegmentIndex => value as SegmentIndex;

/** Every reason the runtime handles: the v4 five and `ambiguous_mention`; a file label decides which of them it may hold. */
export type ReasonValue = ReasonValueV5;
export type {
  ChoiceKind,
  Direction,
  RecordStatus,
  SemanticCategory,
  SemanticConfidence,
  SemanticDecisionKind,
  SemanticOrigin,
  SemanticResponseStatus,
  SuggestionWithheldReason,
  TermEffect,
  TruncatedReason,
  Verdict,
};
export type PairStatus = 'ready' | 'needs_manual_split' | 'untranslated' | 'unpaired_target';
export type RecordState = 'pending' | 'saved' | 'current' | 'stale';
export type ChoiceView = 'applies' | 'needs_reconfirmation' | 'waiting';
export type RunPhase = 'idle' | 'running' | 'waiting' | 'paused' | 'stopped' | 'done';
export type RunItemStatus = 'queued' | 'sending' | 'done' | 'failed' | 'skipped';
export type PrecedentChoice = 'official_pair' | 'not_a_term' | 'user_rendering';

export type Span = { start: ScalarOffset; end: ScalarOffset; text: string };
export type Splice = { start: ScalarOffset; oldEnd: ScalarOffset; newEnd: ScalarOffset };
/** Simultaneous, ascending edits in the original text. Each newEnd is local to its splice. */
export type DraftEditSplices = { readonly source?: readonly Splice[]; readonly target?: readonly Splice[] };
export type Alignment = { source: Span; target: Span | null };
export type Region = { start: ScalarOffset; end: ScalarOffset };
export type PairRegion = { start: ScalarOffset; end: ScalarOffset; core_start: ScalarOffset; core_end: ScalarOffset };
export type Pair = { index: SegmentIndex; status: PairStatus; hard_cut: boolean; source: PairRegion; target: PairRegion };
/** `direction` is the user's pick, or null; `directionOf` (lib/direction.js) gives the effective one. */
export type Draft = { source: string; target: string; direction: Direction | null; alignments: Alignment[] | null };
/** The persisted structured skeleton (contracts/manuscript-v6/SPEC.md): raw text, columns and content digests. */
export type FormatEnvelopeV6 = ContractFormatEnvelopeV6;
/** One target paragraph that automatic propagation must never overwrite. */
export type ParagraphProtectionEntry = ContractParagraphProtectionEntryV6;
export type Candidate = { candidate_id: string; zh: string; en: string; category: string; sources: { source_file: string; source_id: string }[] };
export type Finding = { id: string; rule_id: string; verdict: Verdict; source_span: Span; target_span: Span | null; candidates: Candidate[]; candidates_truncated: boolean; reason?: ReasonValue };
export type Report = {
  request_id: string; source_revision: string; target_revision: string; rule_version: string; matcher_revision?: string;
  dictionary: { schema_version: string | null; source_commit: string | null; term_count: number; revision: string };
  coverage: { evaluated: number; not_evaluated: number; rules: string[] };
  findings: Finding[]; truncated: boolean;
};
export type ChoiceBasis = {
  rule_version: string;
  dictionary: { schema_version: string | null; source_commit: string | null; term_count: number; revision: string };
  matcher_revision?: string | null;
};
export type Choice = {
  source: string; direction: Direction; source_span: Span; scope: string; choice: ChoiceKind;
  candidate: Pick<Candidate, 'candidate_id' | 'zh' | 'en' | 'category'> | null;
  basis: ChoiceBasis;
};
export type Resolution = { mention_id: string; choice: ChoiceKind; candidate_id?: string };
export type Snapshot = Omit<Draft, 'direction'> & { direction: Direction; report: Report; trusted: boolean; resolutions: Resolution[] | null };
export type LineEnding = '\n' | '\r\n';
/** `importedCanonical` / `downloadedCanonical` hold 64-character SHA-256 baseline digests (or `null` / `""`), never full workfile JSON. */
export type Undo = { draft: Draft; choices: Choice[]; imported: Choice[]; reports?: Snapshot[]; semantic: SemanticState; serial?: number; replacedDocument?: boolean; structuredFormat?: StructuredFormatEnvelope | null; formatEnvelope?: FormatEnvelopeV6 | null; entityProfiles?: EntityProfile[]; importedCanonical?: string | null; downloadedCanonical?: string | null; sourceEol?: LineEnding; targetEol?: LineEnding };
export type AutoPropagateFeedback = {
  undoSerial: number | null;
  sourceSegmentIndex: number;
  applied: number;
  skippedProtected: number;
  skippedConfirmed: number;
  skippedDifferentContext: number;
  appliedSegments: number[];
};
export type DocumentCheckpoint = { entry: Undo; kind: 'import' | 'replace' | 'clear'; createdAt: number };
export type NoticeState = string | null;
export type ErrorState = { reason?: string; detail?: string; code?: string; text?: string; kind?: 'translation' | 'review'; requestId?: string; retryAfter?: number; waitedSeconds?: number; saveConflict?: boolean } | null;
export type DocumentPhase = 'idle' | 'loading' | 'success' | 'error' | 'cancelled';

type Suggestion = { target_span: Span; replacement: string; term_effect: TermEffect };
export type Issue = {
  id: string; fingerprint: string; category: SemanticCategory; origin: SemanticOrigin; confidence: SemanticConfidence;
  source_span: Span | null; target_span: Span | null; source_excerpt: string | null; target_excerpt: string | null;
  rationale: string; suggestion: Suggestion | null; suggestion_withheld: SuggestionWithheldReason | null;
  alternatives: { replacement: string; term_effect: TermEffect }[]; segment_index: SegmentIndex;
};
export type SemanticReport = { source_revision: string; target_revision: string; term_basis: { dictionary_revision: string; matcher_revision: string }; issues: Issue[]; status: SemanticResponseStatus; truncated: boolean; omitted_issues: number; dropped_unanchored: number } & Record<string, unknown>;
export type SegResult = {
  id: string; direction: Direction; invalid?: boolean; sentSource: string; sentTarget: string; report: SemanticReport;
  doc: { source: string; target: string; sourceRevision: string; targetRevision: string } | null;
  region: { source: Region; target: Region }; imported: boolean;
};
export type Placed = {
  id: string; resultId: string; issue: Issue; occurrence: string; stale: boolean;
  live: { source_span: Span | null; target_span: Span | null; suggestion_span: Span | null };
};
export type Basis = { rule_version: string; dictionary: { schema_version: string; source_commit: string; term_count: number; revision: string }; matcher_revision: string };
export type SessionBasis = Basis | null | false;
export type LongState = import('./long-review.ts').LongState;
export type SegmentRange = { source_start: ScalarOffset; source_end: ScalarOffset; target_start: ScalarOffset; target_end: ScalarOffset };
export type ManualReason = 'order_crossed';
export type SegmentInput = { sourceKey?: string | null; pair: Pair; range: SegmentRange; sourceCore: string; targetCore: string; sourceHash: string; targetHash: string; alignments: Alignment[] | null; alignmentInput: string; manualReason?: ManualReason };
export type RecordView = { state: RecordState; ready: boolean; needsCheck: boolean; finished: boolean; choices: (import('./long-review.ts').Choice & { view: ChoiceView })[] };
export type LongCtx = { draft: Draft; basis: SessionBasis; features?: readonly string[] | null };
export type Decision = {
  issue_id: string; fingerprint: string; category: SemanticCategory; segment_index: SegmentIndex; source_revision: string; target_revision: string;
  source_span: Span | null; target_span: Span | null; decision: SemanticDecisionKind; applied_text: string | null;
  basis: { review_version: string; term_basis: { dictionary_revision: string; matcher_revision: string } };
};
type Outcome = { placedId: string; resultId: string; status: 'carried' | 'previously_applied' | 'needs_reconfirmation'; code: string; decision: Decision };
export type SemanticState = {
  results: SegResult[]; placed: Placed[]; decisions: Decision[]; texts: { revision: string; text: string }[];
  outcomes: Outcome[]; history: unknown[]; long: LongState;
};
export type Commit = (next: {
  draft?: Draft;
  splices?: DraftEditSplices;
  semantic?: (state: SemanticState) => SemanticState;
  notice?: string | null;
  remember?: boolean;
}) => number | null;
/** An occurrence can be translated even if it cannot form an ordered review window. */
export type TranslationPart = { index: number; sourceSpan: Span; targetSpan: Region | null };
export type PairView = {
  pair: Pair; sCore: string; tCore: string;
  result: SegResult | null; edited: boolean; record: RecordView | null; manualReason?: ManualReason;
};

export type RunKind = 'term' | 'semantic' | 'translate';
export type RunItem = { key: string; index: SegmentIndex; status: RunItemStatus; code: string | null; attempt?: number; waited?: number | null; requestId?: string | null };
export type RunState = {
  /** The exact draft the user asked to check. Shared with history, never written to a workfile. */
  review?: { draft: Draft; whole: boolean };
  kind: RunKind | null; phase: RunPhase; items: RunItem[]; waitUntil: number | null; stopCode: string | null; stopDetail?: string | null; stopRequestId?: string | null; stopRetryAfter?: number | null;
  streak?: { code: string | null; count: number }; progress?: { done: number; total: number } | null;
};
/** Non-text incremental TM reuse receipt (ADR 0023): counts and provenance only, never segment text. */
export type TmRunReceipt = {
  reused: number;
  referenced: number;
  staleOrUnknown: number;
  retranslated: number;
  demotedByStructureCheck: number;
  demotedSegmentIndices: number[];
  /** Null if a stream ended without Core reporting usage. */
  modelCalls: number | null;
  termsDbRevision: string | null;
  gameVersion: string | null;
  structureCheckStatus: 'skipped' | 'passed' | 'findings' | 'unavailable' | 'failed';
};
export type SemanticActionRecord = { placedId: string; marker: number; kind: SemanticDecisionKind };
export type SemanticDecisionCommand =
  | { placedId: string; kind: 'accepted'; useAlternative?: boolean }
  | { placedId: string; kind: 'adjusted'; text: string }
  | { placedId: string; kind: 'ignored' };
export type SemanticDecisionResult =
  | { applied: true; placedId: string; kind: SemanticDecisionKind; serial: number | null; allHandled: boolean }
  | { applied: false; reason: 'missing' | 'invalid' | 'needs_reconfirm' | 'decision_limit' | 'stale' };

export type TermCandidateRef = Pick<Candidate, 'candidate_id' | 'zh' | 'en' | 'category'>;
export type TermFindingRef = { source?: [ScalarOffset, ScalarOffset] | ScalarOffset[]; source_span?: Span };
export type TermChoiceRef = { index: SegmentIndex; start: ScalarOffset; end: ScalarOffset };
export type TermOccurrenceAction =
  | { type: 'adopt'; segmentIndex: SegmentIndex; finding: TermFindingRef; candidate: TermCandidateRef }
  | { type: 'not_a_term'; segmentIndex: SegmentIndex; finding: TermFindingRef }
  | { type: 'replace'; docTarget: Span | null; candidate: TermCandidateRef }
  | { type: 'reconfirm'; at: TermChoiceRef }
  | { type: 'clear_choice'; at: TermChoiceRef };

export type ParagraphCut = { side: 'source' | 'target'; offset: ScalarOffset };
export type TargetRevisionCommand = {
  snapshot: Snapshot;
  generation: number;
  draft: Draft;
  choices: Choice[];
  imported: Choice[];
  finding: Finding;
  candidate: Candidate;
  fragment: string;
  selected: Span | null;
};
export type TargetRevisionResult =
  | { status: 'applied'; target: string; span: Span }
  | { status: 'stale' }
  | { status: 'invalid'; error?: string };

export type ExportArtifact = { filename: string; content: string; mimeType: string };
export type ImportFileLike = { name: string; size: number; arrayBuffer: () => Promise<ArrayBuffer> };
export type PendingWorkfile = {
  draft: Draft;
  choices: Choice[];
  reports: Snapshot[];
  semantic: SemanticState;
  /** 64-character SHA-256 digest of the imported canonical workfile (or `null` / `""`). */
  importedBody: string | null;
  structuredFormat: StructuredFormatEnvelope | null;
  formatEnvelope: FormatEnvelopeV6 | null;
  entityProfiles: EntityProfile[];
  notice: string | null;
  sourceEol?: LineEnding;
  targetEol?: LineEnding;
  fromLocalDraft?: boolean;
};
export type PendingStructuredImport = StructuredParseResult & {
  formatEnvelope: FormatEnvelopeV6 | null;
  notice: string;
};
export type ImportOutcome =
  | { status: 'imported' | 'error' | 'ignored' }
  | { status: 'needs_confirm_text'; pendingText: string }
  | { status: 'needs_confirm_workfile'; pendingWorkfile: PendingWorkfile }
  | { status: 'needs_confirm_structured'; pendingStructured: PendingStructuredImport };

export type StructuredColumnChangeOutcome =
  | { status: 'updated' | 'unchanged' | 'error' }
  | { status: 'needs_confirm'; pendingStructured: PendingStructuredImport };

export type PromptReferenceCall = {
  index: number;
  attempt_kind: 'initial' | 'timeout_fallback' | 'paragraph_repair';
  outcome: 'response_received' | 'failed';
  knowledge_revision: string | null;
};

export type PromptReferenceItem = {
  kind: 'locked_term' | 'dictionary_reference' | 'domain_knowledge' | 'user_glossary' | 'memory_reference';
  source: string;
  zh: string;
  en: string;
  category: string | null;
  entity_id: string | null;
  entity_type: string | null;
  trust_tier: 'official_authoritative' | 'official_derived' | 'community_curated' | null;
  retrieval_channel: 'lexical_alias' | 'short_ngram' | 'fts5_trigram' | 'dense_semantic' | 'graph_neighbor' | null;
  gloss: string | null;
  call_indexes: number[];
};

export type PromptReferencesData = {
  calls: PromptReferenceCall[];
  items: PromptReferenceItem[];
  knowledge_revisions: string[];
  truncated: boolean;
};

export type PromptReferenceEntryKind = 'quick' | 'single' | 'batch_segment' | 'pair' | 'tm_reuse';

export type PromptReferenceRecord = {
  receipt?: string;
  scope: 'document' | 'segment';
  segmentIndex: number | null;
  entryKind: PromptReferenceEntryKind;
  translationKind: 'noop' | 'exact' | 'fuzzy' | 'llm' | 'tm' | null;
  sourceText: string;
  targetText: string;
  sourceRevision: number;
  targetRevision: number;
  references: PromptReferencesData | null;
  requestId: string | null;
};
