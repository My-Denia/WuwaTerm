export const SEGMENTATION_VERSION: "segmentation-v1";
export const GAP_SEGMENTATION_VERSION: "segmentation-v1-gaps";
export const STRUCTURE_CHECK_VERSION: "structure-check-v1";
export const CONSISTENCY_LQA_VERSION: "consistency-lqa-v1";
export const DOCUMENT_ANCHOR_EXTRACT_VERSION: "document-anchor-extract-v1";
export const STRUCTURED_FORMATS_VERSION: "structured-formats-v1";
export const SUBTITLE_QA_VERSION: "subtitle-qa-v1";
export const PROOFSHEET_EXPORT_VERSION: "proofsheet-export-v1";
export const SEGMENT_LIMIT: number;

export type SegmentationVersion = "segmentation-v1" | "segmentation-v1-gaps";

export class WuwaTermKernelError extends Error {}

export interface Segment {
  start: number;
  end: number;
  core_start: number;
  core_end: number;
  hard_cut: boolean;
  utf16_start?: number;
  utf16_end?: number;
  utf16_core_start?: number;
  utf16_core_end?: number;
}

export interface Region {
  start: number;
  end: number;
  core_start: number;
  core_end: number;
  utf16_start?: number;
  utf16_end?: number;
  utf16_core_start?: number;
  utf16_core_end?: number;
}

export type PairStatus =
  | "ready"
  | "needs_manual_split"
  | "untranslated"
  | "unpaired_target";

export interface SegmentPair {
  index: number;
  status: PairStatus;
  hard_cut: boolean;
  source: Region;
  target: Region;
}

export interface PairSegmentsWithGapsResult {
  pairs: SegmentPair[];
  version: SegmentationVersion;
}

export interface AlignmentSpan {
  start: number;
  end: number;
  text: string;
}

export interface AlignmentItem {
  source: AlignmentSpan;
  target: AlignmentSpan | null;
}

export interface UnitSlots { units: [[number, number], [number, number]][] }

export interface TextSpansResult {
  core: [number, number];
  paragraphs: [number, number][];
  sentences: [number, number][];
  sentences_v2: [number, number][];
  review_sentences_v2: [number, number][];
}

export type PatternSpec = string | { surface: string; order: number };

export interface TermMatch {
  start: number;
  end: number;
  order: number;
  pattern_idx: number;
  utf16_start?: number;
  utf16_end?: number;
}

export interface CoordinateMaps {
  scalar_len: number;
  utf16_len: number;
  scalar_to_utf16: number[];
  utf16_to_scalar: number[];
}

export interface ScanOptions {
  select?: boolean;
  includeUtf16?: boolean;
}

export interface CoordinateOptions {
  includeUtf16?: boolean;
}

export type StructureCheckName =
  | "empty_target"
  | "numbers"
  | "placeholders"
  | "paragraphs";

export type StructureRuleId =
  | "empty_target"
  | "paragraph_count_mismatch"
  | "line_count_mismatch"
  | "placeholder_missing"
  | "placeholder_unexpected"
  | "tag_unbalanced"
  | "number_missing"
  | "number_unexpected";

export interface StructureBatchSegmentInput {
  segment_id?: string | null;
  source: string;
  target: string;
}

export interface StructureSpan {
  start: number;
  end: number;
  text: string;
  utf16_start?: number;
  utf16_end?: number;
}

export interface StructureFinding {
  rule_id: StructureRuleId;
  source_span: StructureSpan | null;
  target_span: StructureSpan | null;
}

export interface StructureLayout {
  source_paragraphs: number;
  target_paragraphs: number;
  source_lines: number;
  target_lines: number;
}

export interface StructureSegmentResult {
  index: number;
  segment_id: string | null;
  findings: StructureFinding[];
  omitted_findings: number;
  layout: StructureLayout;
}

export interface StructureBatchResult {
  check_version: "structure-check-v1";
  checks: StructureCheckName[];
  segments: StructureSegmentResult[];
}

export interface StructureBatchOptions {
  maxFindings?: number | null;
  includeUtf16?: boolean;
}

export type StructuredFormatKind = "srt" | "csv" | "tsv" | "json";
export type BilingualOrder = "target-first" | "source-first";

export type StructuredFormatErrorCode =
  | "structured_unsupported_type"
  | "structured_empty_file"
  | "structured_binary_content"
  | "structured_too_large"
  | "structured_too_many_segments"
  | "structured_too_deep"
  | "structured_invalid_srt"
  | "structured_invalid_csv"
  | "structured_invalid_json"
  | "structured_no_segments"
  | "structured_reserved_wuwaterm_json"
  | "structured_forbidden_key"
  | "structured_alignments_unrepresentable"
  | "structured_export_alignment_mismatch"
  | "structured_srt_blank_line"
  | "structured_invalid_request";

export interface StructuredError {
  code: StructuredFormatErrorCode;
  line?: number;
  slot_index?: number;
  cue_index?: number;
}

export type FormatsResult<T> =
  | { ok: true; data: T }
  | { ok: false; error: StructuredError };

export interface ColumnSelection {
  source: number;
  target?: number | null;
}

/** The outer workfile skeleton. The kernel verifies it again on open. */
export interface ManuscriptFormatEnvelope {
  kind: StructuredFormatKind;
  raw: string;
  columns: Required<ColumnSelection> | null;
  raw_sha256: string;
  slot_count: number;
  source_slots_sha256: string;
}

export interface SrtCueMetric {
  cue_index: number;
  slot_start: number | null;
  slot_count: number;
  translatable: boolean;
  start_ms: number;
  end_ms: number;
  duration_ms: number;
  invalid_duration: boolean;
  line_count: number;
  visible_chars: number;
  max_line_chars: number;
  cps: number | null;
}

export interface FormatsParseRequest {
  raw: string;
  kind?: StructuredFormatKind;
  filename?: string;
  columns?: ColumnSelection | null;
  include_srt_metrics?: boolean;
}

export interface FormatsParseData {
  format_version: "structured-formats-v1";
  kind: StructuredFormatKind;
  filename: string;
  has_bom: boolean;
  eol: "\r\n" | "\n";
  segment_count: number;
  slot_count: number;
  source: string;
  target: string;
  cell_pairs?: { start: number; end: number; left: number; right: number }[];
  alignments: AlignmentItem[] | null;
  raw_sha256: string;
  source_slots_sha256: string;
  columns: { source: number; target: number | null } | null;
  headers: string[] | null;
  appended_target_header: string | null;
  srt_metrics: SrtCueMetric[] | null;
}

export interface FormatsExportRequest {
  raw: string;
  kind?: StructuredFormatKind;
  filename?: string;
  columns?: ColumnSelection | null;
  source?: string | null;
  target: string;
  alignments?: AlignmentItem[] | UnitSlots | null;
  bilingual?: boolean;
  bilingual_order?: BilingualOrder;
  include_srt_metrics?: boolean;
}

export interface FormatsExportData {
  format_version: "structured-formats-v1";
  filename: string;
  content: string;
  mime_type: string;
  exported_count: number;
  total_count: number;
  untranslated_count: number;
  srt_metrics: SrtCueMetric[] | null;
}

export interface FormatsValidateSlotsRequest {
  raw: string;
  kind?: StructuredFormatKind;
  filename?: string;
  columns?: ColumnSelection | null;
  source?: string | null;
  target: string;
  alignments?: AlignmentItem[] | UnitSlots | null;
  expected_raw_sha256?: string | null;
  expected_source_slots_sha256?: string | null;
}

export interface FormatsValidateSlotsData {
  format_version: "structured-formats-v1";
  valid: boolean;
  slot_count: number;
  segment_count: number;
  translated_count: number;
  untranslated_count: number;
  raw_sha256: string;
  source_slots_sha256: string;
}

export type SrtQaPreset =
  | "cjk_standard"
  | "latin_standard"
  | "cjk_strict"
  | "latin_strict"
  | "custom";

export interface SrtQaThresholds {
  max_cps: number | null;
  max_line_chars: number | null;
  max_lines: number | null;
  min_duration_ms: number | null;
  max_duration_ms: number | null;
}

/** An absent field keeps the preset value; `null` disables that one check. */
export interface SrtQaThresholdOverrides {
  max_cps?: number | null;
  max_line_chars?: number | null;
  max_lines?: number | null;
  min_duration_ms?: number | null;
  max_duration_ms?: number | null;
}

export type SrtQaSeverity = "error" | "warning";

export type SrtQaRuleCode =
  | "invalid_duration"
  | "timing_overlap"
  | "duration_too_short"
  | "duration_too_long"
  | "cps_exceeded"
  | "line_too_long"
  | "too_many_lines"
  | "blank_line_in_target"
  | "empty_target"
  | "tag_mismatch"
  | "placeholder_mismatch"
  | "untranslated_cue";

export interface SrtQaFinding {
  cue_index: number;
  slot_start: number | null;
  start_ms: number;
  end_ms: number;
  code: SrtQaRuleCode;
  severity: SrtQaSeverity;
  observed?: number;
  threshold?: number;
  detail?: string;
}

export interface SrtQaSummary {
  cue_count: number;
  translatable_count: number;
  translated_count: number;
  untranslated_count: number;
  error_count: number;
  warning_count: number;
  max_cps: number | null;
  max_line_chars: number | null;
  max_lines: number | null;
}

export interface SrtQaData {
  qa_version: "subtitle-qa-v1";
  preset: SrtQaPreset;
  thresholds: SrtQaThresholds;
  summary: SrtQaSummary;
  cue_metrics: SrtCueMetric[];
  findings: SrtQaFinding[];
}

/** Target-side selection shared by the stateless and cached QA calls. */
export interface SrtQaSelection {
  target: string;
  source?: string | null;
  alignments?: AlignmentItem[] | UnitSlots | null;
  preset: SrtQaPreset;
  thresholds?: SrtQaThresholdOverrides | null;
  report_untranslated?: boolean;
}

export interface FormatsSrtQaRequest extends SrtQaSelection {
  raw: string;
  kind?: StructuredFormatKind;
  filename?: string;
  columns?: ColumnSelection | null;
}

export type ProofsheetDelimiter = "," | "\t";
export type ProofsheetHeaderLocale = "en" | "zh";

export interface ProofsheetQaConfig {
  preset: SrtQaPreset;
  thresholds?: SrtQaThresholdOverrides | null;
}

/** Target-side selection shared by the stateless and cached proofsheet calls. */
export interface ProofsheetSelection {
  target: string;
  source?: string | null;
  alignments?: AlignmentItem[] | UnitSlots | null;
  segment_notes?: Record<number, string> | null;
  delimiter?: ProofsheetDelimiter;
  include_bom?: boolean;
  eol?: "\r\n" | "\n";
  header_locale?: ProofsheetHeaderLocale;
  neutralize_formulas?: boolean;
  qa_config?: ProofsheetQaConfig | null;
}

export interface FormatsExportProofsheetRequest extends ProofsheetSelection {
  raw: string;
  kind?: StructuredFormatKind;
  filename?: string;
  columns?: ColumnSelection | null;
}

export interface FormatsProofsheetData {
  proofsheet_version: "proofsheet-export-v1";
  filename: string;
  content: string;
  mime_type: string;
  delimiter: ProofsheetDelimiter;
  header_locale: ProofsheetHeaderLocale;
  include_bom: boolean;
  eol: "\r\n" | "\n";
  column_count: number;
  row_count: number;
  translated_count: number;
  untranslated_count: number;
  non_translatable_count: number;
}

export interface Rfc4180ParseRowsRequest {
  raw: string;
  delimiter: "," | "\t";
  strip_bom?: boolean;
  max_bytes?: number | null;
}

export interface Rfc4180Row {
  values: string[];
  start_line: number;
  row_eol: "\r\n" | "\n" | "\r" | "";
  is_blank: boolean;
}

export interface Rfc4180ParseRowsData {
  format_version: "structured-formats-v1";
  has_bom: boolean;
  has_trailing_newline: boolean;
  rows: Rfc4180Row[];
}

export interface Rfc4180FormatRowsRequest {
  rows: string[][];
  delimiter: "," | "\t";
  eol?: "\r\n" | "\n";
  include_bom?: boolean;
  trailing_newline?: boolean;
}

export interface Rfc4180FormatRowsData {
  format_version: "structured-formats-v1";
  content: string;
}

export type RenderingPair = [string, string];
export interface AnchorSegment {
  source_text: string;
  target_text: string;
  official_pairs?: RenderingPair[];
  already_established?: RenderingPair[];
}
export interface AnchorHarvest {
  headings: [number, string][];
  renderings: RenderingPair[];
  bounded: RenderingPair[];
}
export interface LqaSnapshot {
  direction: "en" | "zh";
  segments: { source: string; target: string; protected?: boolean; ignored?: boolean }[];
  terms?: {
    direction: "en" | "zh";
    source: string;
    target: string;
    kind: "prefer" | "avoid" | "do_not_translate";
  }[];
  official_pairs?: RenderingPair[];
  truncated?: boolean;
}
export interface LqaAnchorRenderings {
  renderings: RenderingPair[];
  bounded: RenderingPair[];
  truncated: boolean;
}
export interface LqaReport {
  direction: "en" | "zh";
  variants: Record<string, Record<string, {
    target: string; count: number; first_segment: number;
    positions?: [segment: number, sourceStart: number, sourceEnd: number, targetStart: number, targetEnd: number][];
  }>>;
  drifts: Record<string, number[]>;
  collisions: number[];
  truncated: boolean;
  anchor_renderings?: LqaAnchorRenderings;
}
export interface LqaScanRequest extends LqaSnapshot {
  include_anchor_renderings?: boolean;
  include_positions?: boolean;
}
export interface LqaScanOptions {
  includeAnchorRenderings?: boolean;
  includePositions?: boolean;
}
export interface LqaPlanSelection {
  source: string;
  replacement: string;
  segment_indices: number[] | "matching";
  omit_expected_target?: boolean;
}
export interface LqaPlanRequest extends LqaPlanSelection {
  snapshot: LqaSnapshot;
}
export type LqaSkipReason = "truncated" | "ignored" | "protected" | "official_collision"
  | "empty_replacement" | "stale_selection" | "not_applicable" | "not_found"
  | "ambiguous" | "already_matches" | "overlap";
export interface LqaPlanPatch {
  segment_index: number;
  expected_target: string;
  start: number;
  end: number;
  expected_slice: string;
  replacement: string;
}
export interface LqaPlanPatchWithoutExpectedTarget {
  segment_index: number;
  expected_target?: undefined;
  start: number;
  end: number;
  expected_slice: string;
  replacement: string;
}
export interface LqaPlan {
  truncated: boolean;
  patches: LqaPlanPatch[];
  skipped: { segment_index: number; reason: LqaSkipReason }[];
}
export interface LqaPlanWithoutExpectedTarget {
  truncated: boolean;
  patches: LqaPlanPatchWithoutExpectedTarget[];
  skipped: { segment_index: number; reason: LqaSkipReason }[];
}
export type ReviewResult<T> = { ok: true; data: T } | { ok: false; error: { code: string } };

export interface KernelVersionInfo {
  version: string;
  segment_limit: number;
  consistency_lqa_version: "consistency-lqa-v1";
  document_anchor_extract_version: "document-anchor-extract-v1";
  structured_formats_version: "structured-formats-v1";
  capabilities: string[];
}

export class TermAutomatonHandle {
  readonly patternCount: number;
  readonly stateCount: number;
  readonly memoryUsage: number;
  scan(text: string, options?: ScanOptions): TermMatch[];
  free(): void;
}

export class LqaSessionHandle {
  scan(options?: LqaScanOptions): ReviewResult<LqaReport>;
  plan(
    request: LqaPlanSelection & { omit_expected_target: true },
  ): ReviewResult<LqaPlanWithoutExpectedTarget>;
  plan(
    request: LqaPlanSelection & { omit_expected_target?: false },
  ): ReviewResult<LqaPlan>;
  plan(
    request: LqaPlanSelection & { omit_expected_target?: boolean },
  ): ReviewResult<LqaPlan | LqaPlanWithoutExpectedTarget>;
  free(): void;
}

export interface FormatsHandleExportRequest {
  target: string;
  source?: string | null;
  alignments?: AlignmentItem[] | UnitSlots | null;
  bilingual?: boolean;
  bilingual_order?: "target-first" | "source-first";
  include_srt_metrics?: boolean;
}

export class FormatsDocumentHandle {
  readonly parsed: FormatsParseData;
  export(request: FormatsHandleExportRequest): FormatsResult<FormatsExportData>;
  reconfigureCsv(request: {
    columns: { source: number; target?: number | null };
  }): FormatsResult<FormatsParseData>;
  srtQa(request: SrtQaSelection): FormatsResult<SrtQaData>;
  exportProofsheet(request: ProofsheetSelection): FormatsResult<FormatsProofsheetData>;
  free(): void;
}

export type ManuscriptSide = "source" | "target";
export type ManuscriptCoord = "scalar" | "utf16";
export type ManuscriptCoordDir = "scalar_to_utf16" | "utf16_to_scalar";
export type ManuscriptSpan = [number, number];
interface SelectionRange { start: number; end: number; text?: string }
export interface ManuscriptEdit extends SelectionRange {
  side: ManuscriptSide;
  text: string;
  transfer?: string;
  pasted?: boolean;
  inferred?: boolean;
}
export interface ManuscriptEditUtf16Options {
  coalesce?: boolean;
  pasted?: boolean;
  inferred?: boolean;
}
export interface ManuscriptUtf16Splice {
  side: ManuscriptSide;
  from_u16: number;
  to_u16: number;
  text: string;
}
export interface ManuscriptDeliveryItem {
  index: number; id: string; source: ManuscriptSpan | null; target: ManuscriptSpan | null;
}
export interface ManuscriptDeliveryHints {
  unchanged?: ManuscriptDeliveryItem;
  repeated?: ManuscriptDeliveryItem & { focus: ManuscriptSpan };
}
export interface ManuscriptInfo extends ManuscriptDeliveryHints {
  id: string; count: number; inferred: boolean; segmented: boolean;
  linked: boolean; pending: boolean; resumable: boolean;
}
export interface ManuscriptOverview {
  notices: { kind: string; first: number; last: number }[];
  unresolved: number; omitted: number; proposed: number; insert: boolean; replace: boolean;
}
export interface ManuscriptStep {
  step_id: number;
  tx_id: number;
  evicted_tx_ids: number[];
  truncated_tx_ids: number[];
  can_undo: boolean;
  can_redo: boolean;
  stats: ManuscriptStats;
  info: ManuscriptInfo;
  delta: {
    changed_units: number[];
    unit_count: number;
    structural_change: boolean;
    removed_range?: ManuscriptSpan;
    inserted_count: number;
  };
  /** Present after requesting a review partition. Re-read indices on structural change. */
  review?: { changed_windows: number[]; window_count: number; window_structural_change: boolean };
  splices: ManuscriptEdit[];
  /** Present whenever `splices` is non-empty, giving application-order UTF-16 ranges. */
  utf16_splices?: ManuscriptUtf16Splice[];
}
export interface ManuscriptStats {
  total: number; linked: number; unlinked: number; trusted: number; stale: number;
  protected: number; confirmed: number; machine: number; hand: number; memory: number;
  imported: number; pending: number; ready: number; omitted: number; doubt: number;
  orphans: number; inferred: boolean; segmented: boolean; source_chars: number;
  target_chars: number; source_utf16: number; target_utf16: number;
  source_non_ws_chars: number; target_non_ws_chars: number;
}
export class ManuscriptSessionHandle {
  request(action: { op: string; [field: string]: unknown }): unknown;
  isBmp(side: ManuscriptSide): boolean | null;
  textLen(side: ManuscriptSide): number;
  textLenUtf16(side: ManuscriptSide): number;
  stateRev(): number;
  markSaved(): void;
  clearSaved(): void;
  isDirty(): boolean;
  stateDigest(): string;
  utf16ToScalar(side: ManuscriptSide, utf16: number): number;
  scalarToUtf16(side: ManuscriptSide, scalar: number): number;
  mapCoords(side: ManuscriptSide, dir: ManuscriptCoordDir, coords: ArrayLike<number>): Uint32Array;
  readSlice(side: ManuscriptSide, startScalar?: number, endScalar?: number | null): string;
  readText(side: ManuscriptSide): string;
  editUtf16(
    side: ManuscriptSide,
    fromU16: number,
    toU16: number,
    text: string,
    options?: boolean | ManuscriptEditUtf16Options,
  ): ManuscriptStep;
  editText(side: ManuscriptSide, start: number, end: number, text: string, coalesce?: boolean): ManuscriptStep;
  editBatch(edits: ManuscriptEdit[], coalesce?: boolean, coord?: ManuscriptCoord): ManuscriptStep;
  focus(side: ManuscriptSide | null, at: number): null | { loose: ManuscriptSpan } | {
    index: number; anchor: number | null; prev: ManuscriptSpan | null; next: ManuscriptSpan | null;
    row: { id: string; source: ManuscriptSpan; target: ManuscriptSpan | null; trusted: boolean;
      protected: boolean; origin: string; confirmed: string | null; automatic: boolean;
      receipt: string | null; previous: string | null; fillable: boolean };
  };
  reading(side: ManuscriptSide, at: number): [ManuscriptSpan, ManuscriptSpan] | null;
  info(): ManuscriptInfo;
  overview(): ManuscriptOverview;
  deliveryCheck(): ManuscriptDeliveryHints;
  unitStats(): ManuscriptStats;
  reviewSlice(from: number, to: number, limit?: number, merge?: boolean): PairSegmentsWithGapsResult & {
    from: number; to: number; total: number; windows: [number, number, number, number][][] | null;
    reasons: (string | null)[]; proportionalCuts: boolean[];
  };
  reviewHashes(from: number, to: number): [string, string][];
  reviewKeys(): (string | null)[];
  reviewKeysForRanges(ranges: readonly (readonly [ManuscriptSpan, ManuscriptSpan])[]): (string | null)[];
  undo(): ManuscriptStep;
  redo(): ManuscriptStep;
  markStep(): ManuscriptStep;
  beginGroup(): null;
  endGroup(): null;
  stepUnit(side: ManuscriptSide, at: number, delta: number): null | {
    index: number; count: number; source_start: number; source_end: number;
    target_start: number | null; target_end: number | null;
  };
  fork(): ManuscriptSessionHandle;
  redoTo(stepId: number): ManuscriptStep;
  undoTo(stepId: number): ManuscriptStep;
  saveStateJson(draft?: boolean): string;
  plan(split?: boolean): object;
  mark(ranges?: ManuscriptSpan[] | null, over?: ManuscriptSpan | null): null;
  land(reply: { range: ManuscriptSpan; sent: string; text: string; human?: boolean; refs?: object[] }): { step: ManuscriptStep; landing: object } | null;
  splitUnit(source: SelectionRange, target: SelectionRange): ManuscriptStep;
  mergeUnits(source: SelectionRange, target: SelectionRange): ManuscriptStep;
  transfer(side: ManuscriptSide, range: ManuscriptSpan, at: number, text: string, transfer: string): ManuscriptStep;
  protection(range?: ManuscriptSpan | null, count?: boolean, listed?: boolean): number | object[];
  free(): void;
}
export class WuwaTermTextKernel {
  openManuscriptSession(input: { key: string; source: string; target: string; state?: object;
    units?: object[]; alignments?: object[] | null; confirmed?: ManuscriptSpan[];
    format_envelope?: ManuscriptFormatEnvelope | null }): ManuscriptSessionHandle;
  constructor(instance: WebAssembly.Instance);
  version(): KernelVersionInfo;
  tmDispatch(request: { op: string; [field: string]: unknown }):
    | { ok: true; data: unknown }
    | { ok: false; error: { code: string } };
  anchorExtract(request: { segments: AnchorSegment[] }): ReviewResult<AnchorHarvest[]>;
  lqaScan(request: LqaScanRequest): ReviewResult<LqaReport>;
  lqaPlan(
    request: LqaPlanRequest & { omit_expected_target: true },
  ): ReviewResult<LqaPlanWithoutExpectedTarget>;
  lqaPlan(
    request: LqaPlanRequest & { omit_expected_target?: false },
  ): ReviewResult<LqaPlan>;
  lqaPlan(
    request: LqaPlanRequest & { omit_expected_target?: boolean },
  ): ReviewResult<LqaPlan | LqaPlanWithoutExpectedTarget>;
  textSpans(text: string): TextSpansResult;
  segmentText(text: string, limit?: number, options?: CoordinateOptions): Segment[];
  pairSegments(
    source: string,
    target: string,
    limit?: number,
    alignments?: AlignmentItem[] | null,
    options?: CoordinateOptions,
  ): SegmentPair[];
  pairSegmentsWithGaps(
    source: string,
    target: string,
    limit?: number,
    alignments?: AlignmentItem[] | null,
    options?: CoordinateOptions,
  ): PairSegmentsWithGapsResult;
  scanTerms(surfaces: PatternSpec[], text: string, options?: ScanOptions): TermMatch[];
  createTermAutomaton(surfaces: PatternSpec[]): TermAutomatonHandle;
  scalarToUtf16(text: string, scalar: number): number;
  utf16ToScalar(text: string, utf16: number): number;
  coordinateMaps(text: string): CoordinateMaps;
  checkStructureBatch(
    segments: StructureBatchSegmentInput[],
    options?: StructureBatchOptions,
  ): StructureBatchResult;
  formatsParse(request: FormatsParseRequest): FormatsResult<FormatsParseData>;
  openFormatsDocument(request: FormatsParseRequest): FormatsDocumentHandle;
  openLqaSession(snapshot: LqaSnapshot): LqaSessionHandle;
  formatsExport(request: FormatsExportRequest): FormatsResult<FormatsExportData>;
  formatsValidateSlots(
    request: FormatsValidateSlotsRequest,
  ): FormatsResult<FormatsValidateSlotsData>;
  formatsSrtQa(request: FormatsSrtQaRequest): FormatsResult<SrtQaData>;
  formatsExportProofsheet(
    request: FormatsExportProofsheetRequest,
  ): FormatsResult<FormatsProofsheetData>;
  rfc4180ParseRows(request: Rfc4180ParseRowsRequest): FormatsResult<Rfc4180ParseRowsData>;
  rfc4180FormatRows(request: Rfc4180FormatRowsRequest): FormatsResult<Rfc4180FormatRowsData>;
}

export function loadKernel(
  source: BufferSource | WebAssembly.Module | Response | Promise<Response>,
): Promise<WuwaTermTextKernel>;
