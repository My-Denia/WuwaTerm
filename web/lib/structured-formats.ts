// Thin async WASM adapter for lossless structured localization formats (SRT
// subtitles, RFC 4180 CSV/TSV bilingual tables, and flat/nested key-value JSON),
// deterministic SubRip QA (`subtitle-qa-v1`), and bilingual LQA proofsheet
// export (`proofsheet-export-v1`) backed by the shared Core Rust text kernel
// (`0.4.0`). Stateless raw-text-driven envelopes: no cross-language AST, zero
// React imports.
import type { ConsistencyScanResult } from './consistency-lqa.ts';
import { MAX_SEGMENTS, MAX_WORKFILE_BYTES } from './manuscript.js';
import { formatsEnvelopeKey } from './kernel-sessions.ts';
import { semanticMsg } from './semantic-messages.ts';
import type { StructureView } from './structure-layer.ts';
import {
  TextKernelUnavailableError,
  wasmFormatsExport,
  wasmFormatsExportProofsheet,
  wasmFormatsParse,
  wasmFormatsReconfigure,
  wasmFormatsRelease,
  wasmFormatsSrtQa,
  wasmFormatsValidateSlots,
  wasmRfc4180FormatRows,
  wasmRfc4180ParseRows,
} from './structure-worker-client.ts';
import type { UiLanguage } from './ui-language.ts';
import type {
  AlignmentItem,
  FormatsParseData,
  FormatsProofsheetData,
  FormatsValidateSlotsData,
  ProofsheetDelimiter,
  ProofsheetHeaderLocale,
  ProofsheetQaConfig,
  SrtCueMetric,
  SrtQaData,
  SrtQaFinding,
  SrtQaPreset,
  SrtQaRuleCode,
  SrtQaSeverity,
  SrtQaSummary,
  SrtQaThresholdOverrides,
  SrtQaThresholds,
  StructuredError,
  StructuredFormatErrorCode as KernelStructuredFormatErrorCode,
  StructuredFormatKind as KernelStructuredFormatKind,
} from './wasm/index.mjs';
import { scalarOffset, type Alignment, type Direction } from './workbench-model.ts';

export const MAX_STRUCTURED_FILE_BYTES = MAX_WORKFILE_BYTES; // 1 MiB
export const MAX_STRUCTURED_SEGMENTS = MAX_SEGMENTS; // 512
export const MAX_JSON_DEPTH = 64;
export const MAX_PROOFSHEET_SEGMENT_NOTES = 512;
export const MAX_PROOFSHEET_NOTE_BYTES = 1024;
export const SRT_QA_PRESETS = ['cjk_standard', 'latin_standard', 'cjk_strict', 'latin_strict'] as const;

export type {
  FormatsProofsheetData,
  ProofsheetDelimiter,
  ProofsheetHeaderLocale,
  ProofsheetQaConfig,
  SrtCueMetric,
  SrtQaData,
  SrtQaFinding,
  SrtQaPreset,
  SrtQaRuleCode,
  SrtQaSeverity,
  SrtQaSummary,
  SrtQaThresholdOverrides,
  SrtQaThresholds,
};

export type StructuredFormatKind = KernelStructuredFormatKind;

export type StructuredFormatErrorCode =
  | KernelStructuredFormatErrorCode
  | 'structured_kernel_unavailable';

export class StructuredFormatError extends Error {
  readonly code: StructuredFormatErrorCode;
  readonly line?: number;
  readonly slotIndex?: number;
  readonly cueIndex?: number;

  constructor(
    code: StructuredFormatErrorCode,
    message?: string,
    meta?: { line?: number; slotIndex?: number; cueIndex?: number },
  ) {
    super(message ?? code);
    this.name = 'StructuredFormatError';
    this.code = code;
    this.line = meta?.line;
    this.slotIndex = meta?.slotIndex;
    this.cueIndex = meta?.cueIndex;
  }
}

export type SrtEnvelope = {
  kind: 'srt';
  filename: string;
  raw: string;
  hasBom: boolean;
  eol: '\r\n' | '\n';
  segmentCount: number;
  slotCount: number;
  rawSha256: string;
  sourceSlotsSha256: string;
  srtMetrics: SrtCueMetric[] | null;
};

export type CsvRowEntry = {
  values: string[];
  rowEol: '\r\n' | '\n' | '\r' | '';
  /** 1-based physical line number where this record starts in the source body. */
  startLine: number;
  isBlank: boolean;
};

export type CsvEnvelope = {
  kind: 'csv' | 'tsv';
  filename: string;
  raw: string;
  delimiter: ',' | '\t';
  hasBom: boolean;
  eol: '\r\n' | '\n';
  headers: string[];
  sourceColIndex: number;
  targetColIndex: number;
  appendedTargetHeader: string;
  initialSource: string;
  initialTarget: string;
  segmentCount: number;
  slotCount: number;
  rawSha256: string;
  sourceSlotsSha256: string;
};

export type JsonEnvelope = {
  kind: 'json';
  filename: string;
  raw: string;
  hasBom: boolean;
  eol: '\r\n' | '\n';
  segmentCount: number;
  slotCount: number;
  rawSha256: string;
  sourceSlotsSha256: string;
};

export type StructuredFormatEnvelope = SrtEnvelope | CsvEnvelope | JsonEnvelope;

export type StructuredParseResult = {
  cellPairs?: FormatsParseData['cell_pairs'];
  envelope: StructuredFormatEnvelope;
  source: string;
  target: string;
  alignments: Alignment[] | null;
};

export type StructuredExportOptions = {
  sourceText?: string;
  bilingual?: boolean;
  bilingualOrder?: 'target-first' | 'source-first';
  alignments?: readonly Alignment[] | null;
  includeSrtMetrics?: boolean;
};

export type StructuredExportResult = {
  filename: string;
  content: string;
  mimeType: string;
  exportedCount: number;
  totalCount: number;
  untranslatedCount: number;
  srtMetrics: SrtCueMetric[] | null;
};

export type SubtitleQaOptions = {
  sourceText?: string | null;
  alignments?: readonly Alignment[] | null;
  preset: SrtQaPreset;
  thresholds?: SrtQaThresholdOverrides | null;
  reportUntranslated?: boolean;
  signal?: AbortSignal;
};

export type ProofsheetExportOptions = {
  sourceText?: string | null;
  alignments?: readonly Alignment[] | null;
  segmentNotes?: Readonly<Record<number, string>> | null;
  delimiter?: ProofsheetDelimiter;
  includeBom?: boolean;
  eol?: '\r\n' | '\n';
  headerLocale?: ProofsheetHeaderLocale;
  neutralizeFormulas?: boolean;
  qaConfig?: ProofsheetQaConfig | null;
  signal?: AbortSignal;
};

export type ProofsheetExportResult = {
  filename: string;
  content: string;
  mimeType: string;
  delimiter: ProofsheetDelimiter;
  headerLocale: ProofsheetHeaderLocale;
  includeBom: boolean;
  eol: '\r\n' | '\n';
  columnCount: number;
  rowCount: number;
  translatedCount: number;
  untranslatedCount: number;
  nonTranslatableCount: number;
};

/** Default subtitle QA preset for a translation direction (`zh` target -> CJK, `en` target -> Latin). */
export function defaultSrtQaPreset(direction: Direction): SrtQaPreset {
  return direction === 'zh' ? 'cjk_standard' : 'latin_standard';
}

const SRT_QA_THRESHOLD_KEYS = [
  'max_cps',
  'max_line_chars',
  'max_lines',
  'min_duration_ms',
  'max_duration_ms',
] as const;

/**
 * Reject non-finite threshold numbers fail-closed before serialization so
 * `JSON.stringify` can never turn `NaN` / `Infinity` into `null` ("disabled").
 */
function assertFiniteQaThresholds(thresholds?: SrtQaThresholdOverrides | null): void {
  if (thresholds === undefined || thresholds === null) return;
  for (const key of SRT_QA_THRESHOLD_KEYS) {
    const value = thresholds[key];
    if (value === undefined || value === null) continue;
    if (typeof value === 'number' && !Number.isFinite(value)) {
      throw new StructuredFormatError('structured_invalid_request', `thresholds.${key} must be a finite number or null`);
    }
  }
}

const PROOFSHEET_UTF8 = new TextEncoder();
const DISALLOWED_NOTE_CONTROL_RE = /[\u0000-\u0008\u000B\u000C\u000E-\u001F]/gu;
const LONE_SURROGATE_RE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/gu;

function sanitizeProofsheetNoteText(raw: string): string {
  return raw
    .replace(DISALLOWED_NOTE_CONTROL_RE, '')
    .replace(LONE_SURROGATE_RE, '')
    .replace(/\r\n?|[\n\t]/gu, ' ')
    .trim();
}

/** Truncates a note to at most `maxBytes` UTF-8 bytes without splitting Unicode scalars. */
export function truncateUtf8Bytes(text: string, maxBytes = MAX_PROOFSHEET_NOTE_BYTES): string {
  if (maxBytes <= 0) return '';
  if (PROOFSHEET_UTF8.encode(text).byteLength <= maxBytes) return text;
  const ellipsis = '…';
  const ellipsisBytes = PROOFSHEET_UTF8.encode(ellipsis).byteLength;
  const budget = maxBytes >= ellipsisBytes ? maxBytes - ellipsisBytes : maxBytes;
  let used = 0;
  let out = '';
  for (const ch of text) {
    const len = PROOFSHEET_UTF8.encode(ch).byteLength;
    if (used + len > budget) break;
    out += ch;
    used += len;
  }
  return maxBytes >= ellipsisBytes ? `${out}${ellipsis}` : out;
}

/**
 * Extracts bounded per-segment reviewer notes (`<= 512` entries, each `<= 1024`
 * UTF-8 bytes, valid `0 <= slot_index < slotCount`, C0-free) from active Layer 1
 * structure findings and cross-segment consistency LQA results.
 */
export function buildProofsheetSegmentNotes(input: {
  slotCount: number;
  consistencyScan?: ConsistencyScanResult | null;
  layer1?: readonly StructureView[] | null;
  lang?: UiLanguage;
}): Record<number, string> | null {
  const slotLimit = Math.min(Math.max(0, Math.floor(input.slotCount)), MAX_PROOFSHEET_SEGMENT_NOTES);
  if (slotLimit === 0) return null;
  const lang: UiLanguage = input.lang ?? 'zh';
  const rules = semanticMsg(lang).layers.rules;
  const bySlot = new Map<number, string[]>();

  const appendNote = (slotIndex: number, text: string) => {
    if (!Number.isInteger(slotIndex) || slotIndex < 0 || slotIndex >= slotLimit) return;
    const clean = sanitizeProofsheetNoteText(text);
    if (!clean) return;
    let bucket = bySlot.get(slotIndex);
    if (!bucket) {
      if (bySlot.size >= MAX_PROOFSHEET_SEGMENT_NOTES) return;
      bucket = [];
      bySlot.set(slotIndex, bucket);
    }
    if (!bucket.includes(clean)) bucket.push(clean);
  };

  if (input.layer1) {
    const joiner = lang === 'en' ? ', ' : '、';
    for (const view of input.layer1) {
      const result = view.result;
      if (!result || (result.findings.length === 0 && result.omitted === 0)) continue;
      const labels: string[] = [];
      for (const finding of result.findings) {
        const label = rules[finding.rule_id] ?? finding.rule_id;
        if (!labels.includes(label)) labels.push(label);
      }
      if (result.omitted > 0) {
        labels.push(lang === 'en' ? `+${result.omitted} more` : `另有 ${result.omitted} 项`);
      }
      if (labels.length > 0) {
        appendNote(
          view.index,
          lang === 'en'
            ? `Structure: ${labels.join(joiner)}`
            : `结构：${labels.join(joiner)}`,
        );
      }
    }
  }

  if (input.consistencyScan?.issues?.length) {
    for (const issue of input.consistencyScan.issues) {
      if (issue.kind === 'source_rendering_inconsistency') {
        const variants = issue.variants.slice(0, 3).map(v => v.display).join(' / ');
        const text = lang === 'en'
          ? `Inconsistent "${issue.source}": ${variants}`
          : `异译「${issue.source}」：${variants}`;
        for (const idx of issue.segmentIndices) {
          appendNote(idx, text);
        }
      } else {
        const text = lang === 'en'
          ? `My terms "${issue.source}" -> "${issue.expectedTarget}"`
          : `我的术语：「${issue.source}」应为「${issue.expectedTarget}」`;
        for (const idx of issue.segmentIndices) {
          appendNote(idx, text);
        }
      }
    }
  }

  if (bySlot.size === 0) return null;
  const noteJoiner = lang === 'en' ? '; ' : '；';
  const sortedIndices = [...bySlot.keys()].sort((a, b) => a - b).slice(0, MAX_PROOFSHEET_SEGMENT_NOTES);
  const out: Record<number, string> = {};
  for (const idx of sortedIndices) {
    const joined = truncateUtf8Bytes(bySlot.get(idx)!.join(noteJoiner), MAX_PROOFSHEET_NOTE_BYTES);
    if (joined) out[idx] = joined;
  }
  return Object.keys(out).length > 0 ? out : null;
}

const RESERVED_WUWATERM_FORMAT_RE = /^wuwaterm-/iu;

/**
 * Checks whether a parsed JSON value is a reserved WuwaTerm envelope
 * (`wuwaterm-manuscript-*`, `wuwaterm-result-*`, `wuwaterm-termbase-*`, `wuwaterm-tm-*`).
 */
export function isReservedWuwaTermJson(parsed: unknown): string | null {
  if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
  const format = (parsed as Record<string, unknown>).format;
  if (typeof format === 'string' && RESERVED_WUWATERM_FORMAT_RE.test(format.trim())) {
    return format.trim();
  }
  return null;
}

function toStructuredError(error: StructuredError): StructuredFormatError {
  return new StructuredFormatError(error.code, error.code, {
    line: error.line,
    slotIndex: error.slot_index,
    cueIndex: error.cue_index,
  });
}

function wrapKernelFailure(cause: unknown): never {
  if (cause instanceof StructuredFormatError) throw cause;
  if (cause instanceof TextKernelUnavailableError) {
    throw new StructuredFormatError('structured_kernel_unavailable', cause.message);
  }
  throw new StructuredFormatError(
    'structured_kernel_unavailable',
    cause instanceof Error ? cause.message : 'WASM structured format error',
  );
}

function toWebAlignments(items: AlignmentItem[] | null): Alignment[] | null {
  if (!items) return null;
  return items.map(item => ({
    source: {
      start: scalarOffset(item.source.start),
      end: scalarOffset(item.source.end),
      text: item.source.text,
    },
    target: item.target
      ? {
          start: scalarOffset(item.target.start),
          end: scalarOffset(item.target.end),
          text: item.target.text,
        }
      : null,
  }));
}

function toKernelAlignments(items: readonly Alignment[] | null | undefined): AlignmentItem[] | null {
  if (!items) return null;
  return items.map(item => ({
    source: {
      start: Number(item.source.start),
      end: Number(item.source.end),
      text: item.source.text,
    },
    target: item.target
      ? {
          start: Number(item.target.start),
          end: Number(item.target.end),
          text: item.target.text,
        }
      : null,
  }));
}

function toEnvelope(data: FormatsParseData, raw: string): StructuredFormatEnvelope {
  if (data.kind === 'srt') {
    return {
      kind: 'srt',
      filename: data.filename,
      raw,
      hasBom: data.has_bom,
      eol: data.eol,
      segmentCount: data.segment_count,
      slotCount: data.slot_count,
      rawSha256: data.raw_sha256,
      sourceSlotsSha256: data.source_slots_sha256,
      srtMetrics: data.srt_metrics ?? null,
    };
  }
  if (data.kind === 'json') {
    return {
      kind: 'json',
      filename: data.filename,
      raw,
      hasBom: data.has_bom,
      eol: data.eol,
      segmentCount: data.segment_count,
      slotCount: data.slot_count,
      rawSha256: data.raw_sha256,
      sourceSlotsSha256: data.source_slots_sha256,
    };
  }
  return {
    kind: data.kind,
    filename: data.filename,
    raw,
    delimiter: data.kind === 'tsv' ? '\t' : ',',
    hasBom: data.has_bom,
    eol: data.eol,
    headers: data.headers ?? [],
    sourceColIndex: data.columns?.source ?? 0,
    targetColIndex: data.columns?.target ?? -1,
    appendedTargetHeader: data.appended_target_header ?? 'translation',
    initialSource: data.source,
    initialTarget: data.target,
    segmentCount: data.segment_count,
    slotCount: data.slot_count,
    rawSha256: data.raw_sha256,
    sourceSlotsSha256: data.source_slots_sha256,
  };
}

function hasLoneSurrogate(text: string): boolean {
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = i + 1 < text.length ? text.charCodeAt(i + 1) : 0;
      if (next < 0xdc00 || next > 0xdfff) return true;
      i += 1;
    } else if (code >= 0xdc00 && code <= 0xdfff) {
      return true;
    }
  }
  return false;
}

async function runParse(
  raw: string,
  options: {
    kind?: StructuredFormatKind;
    filename?: string;
    columns?: { source: number; target: number | null } | null;
    includeSrtMetrics?: boolean;
  },
): Promise<StructuredParseResult> {
  if (hasLoneSurrogate(raw)) {
    throw new StructuredFormatError('structured_binary_content');
  }
  try {
    const res = await wasmFormatsParse({
      raw,
      ...(options.kind ? { kind: options.kind } : {}),
      ...(options.filename !== undefined ? { filename: options.filename } : {}),
      ...(options.columns !== undefined ? { columns: options.columns } : {}),
      ...(options.includeSrtMetrics !== undefined ? { include_srt_metrics: options.includeSrtMetrics } : {}),
    });
    if (!res.ok) throw toStructuredError(res.error);
    return {
      envelope: toEnvelope(res.data, raw),
      source: res.data.source,
      target: res.data.target,
      alignments: toWebAlignments(res.data.alignments),
      ...(res.data.cell_pairs ? { cellPairs: res.data.cell_pairs } : {}),
    };
  } catch (cause) {
    wrapKernelFailure(cause);
  }
}

export function parseSrt(
  text: string,
  filename = 'subtitles.srt',
  options: { includeSrtMetrics?: boolean } = {},
): Promise<StructuredParseResult> {
  return runParse(text, { kind: 'srt', filename, includeSrtMetrics: options.includeSrtMetrics });
}

function columnsArg(options?: { sourceColIndex?: number; targetColIndex?: number }): { source: number; target: number | null } | undefined {
  if (options?.sourceColIndex === undefined) return undefined;
  const target = options.targetColIndex !== undefined && options.targetColIndex >= 0 ? options.targetColIndex : null;
  return { source: options.sourceColIndex, target };
}

export function parseCsv(
  text: string,
  filename = 'table.csv',
  options?: { sourceColIndex?: number; targetColIndex?: number },
): Promise<StructuredParseResult> {
  return runParse(text, { kind: 'csv', filename, columns: columnsArg(options) });
}

export function parseTsv(
  text: string,
  filename = 'table.tsv',
  options?: { sourceColIndex?: number; targetColIndex?: number },
): Promise<StructuredParseResult> {
  return runParse(text, { kind: 'tsv', filename, columns: columnsArg(options) });
}

export function parseStructuredJson(text: string, filename = 'strings.json'): Promise<StructuredParseResult> {
  return runParse(text, { kind: 'json', filename });
}

export function parseStructuredFile(filename: string, text: string): Promise<StructuredParseResult> {
  const lower = filename.trim().toLowerCase();
  if (lower.endsWith('.srt')) return parseSrt(text, filename);
  if (lower.endsWith('.csv')) return parseCsv(text, filename);
  if (lower.endsWith('.tsv')) return parseTsv(text, filename);
  if (lower.endsWith('.json')) return parseStructuredJson(text, filename);
  return Promise.reject(new StructuredFormatError('structured_unsupported_type'));
}

export async function reconfigureCsvColumns(
  envelope: CsvEnvelope,
  sourceColIndex: number,
  targetColIndex: number,
): Promise<StructuredParseResult> {
  const columns = {
    source: sourceColIndex,
    target: targetColIndex >= 0 ? targetColIndex : null,
  };
  try {
    // Reuses the document already parsed into the kernel (no raw text crosses
    // the Worker boundary); falls back to a full parse when the handle is gone.
    const res = await wasmFormatsReconfigure(formatsEnvelopeKey(envelope), {
      raw: envelope.raw,
      kind: envelope.kind,
      filename: envelope.filename,
      columns,
    });
    if (!res.ok) throw toStructuredError(res.error);
    return {
      envelope: toEnvelope(res.data, envelope.raw),
      source: res.data.source,
      target: res.data.target,
      alignments: toWebAlignments(res.data.alignments),
      ...(res.data.cell_pairs ? { cellPairs: res.data.cell_pairs } : {}),
    };
  } catch (cause) {
    wrapKernelFailure(cause);
  }
}

/** Frees the kernel document handle cached for `envelope` (all when omitted). */
export function releaseStructuredDocument(envelope?: StructuredFormatEnvelope | null): void {
  wasmFormatsRelease(envelope ? formatsEnvelopeKey(envelope) : undefined);
}

export async function exportStructuredDocument(
  envelope: StructuredFormatEnvelope,
  targetText: string,
  options: StructuredExportOptions = {},
): Promise<StructuredExportResult> {
  try {
    const res = await wasmFormatsExport({
      raw: envelope.raw,
      kind: envelope.kind,
      filename: envelope.filename,
      columns: envelope.kind === 'csv' || envelope.kind === 'tsv'
        ? { source: envelope.sourceColIndex, target: envelope.targetColIndex >= 0 ? envelope.targetColIndex : null }
        : null,
      source: options.sourceText ?? null,
      target: targetText,
      alignments: toKernelAlignments(options.alignments),
      bilingual: options.bilingual === true,
      bilingual_order: options.bilingualOrder ?? 'target-first',
      include_srt_metrics: options.includeSrtMetrics === true,
    }, undefined, formatsEnvelopeKey(envelope));
    if (!res.ok) throw toStructuredError(res.error);
    return {
      filename: res.data.filename,
      content: res.data.content,
      mimeType: res.data.mime_type,
      exportedCount: res.data.exported_count,
      totalCount: res.data.total_count,
      untranslatedCount: res.data.untranslated_count,
      srtMetrics: res.data.srt_metrics ?? null,
    };
  } catch (cause) {
    wrapKernelFailure(cause);
  }
}

export async function runSubtitleQaDocument(
  envelope: StructuredFormatEnvelope,
  targetText: string,
  options: SubtitleQaOptions,
): Promise<SrtQaData> {
  assertFiniteQaThresholds(options.thresholds);
  try {
    const res = await wasmFormatsSrtQa({
      raw: envelope.raw,
      kind: envelope.kind,
      filename: envelope.filename,
      source: options.sourceText ?? null,
      target: targetText,
      alignments: toKernelAlignments(options.alignments),
      preset: options.preset,
      ...(options.thresholds !== undefined ? { thresholds: options.thresholds } : {}),
      ...(options.reportUntranslated !== undefined ? { report_untranslated: options.reportUntranslated } : {}),
    }, options.signal, formatsEnvelopeKey(envelope));
    if (!res.ok) throw toStructuredError(res.error);
    return res.data;
  } catch (cause) {
    wrapKernelFailure(cause);
  }
}

export async function exportProofsheetDocument(
  envelope: StructuredFormatEnvelope,
  targetText: string,
  options: ProofsheetExportOptions = {},
): Promise<ProofsheetExportResult> {
  assertFiniteQaThresholds(options.qaConfig?.thresholds);
  try {
    const res = await wasmFormatsExportProofsheet({
      raw: envelope.raw,
      kind: envelope.kind,
      filename: envelope.filename,
      columns: envelope.kind === 'csv' || envelope.kind === 'tsv'
        ? { source: envelope.sourceColIndex, target: envelope.targetColIndex >= 0 ? envelope.targetColIndex : null }
        : null,
      source: options.sourceText ?? null,
      target: targetText,
      alignments: toKernelAlignments(options.alignments),
      ...(options.segmentNotes !== undefined ? { segment_notes: options.segmentNotes } : {}),
      ...(options.delimiter !== undefined ? { delimiter: options.delimiter } : {}),
      ...(options.includeBom !== undefined ? { include_bom: options.includeBom } : {}),
      ...(options.eol !== undefined ? { eol: options.eol } : {}),
      ...(options.headerLocale !== undefined ? { header_locale: options.headerLocale } : {}),
      ...(options.neutralizeFormulas !== undefined ? { neutralize_formulas: options.neutralizeFormulas } : {}),
      ...(options.qaConfig !== undefined ? { qa_config: options.qaConfig } : {}),
    }, options.signal, formatsEnvelopeKey(envelope));
    if (!res.ok) throw toStructuredError(res.error);
    return {
      filename: res.data.filename,
      content: res.data.content,
      mimeType: res.data.mime_type,
      delimiter: res.data.delimiter,
      headerLocale: res.data.header_locale,
      includeBom: res.data.include_bom,
      eol: res.data.eol,
      columnCount: res.data.column_count,
      rowCount: res.data.row_count,
      translatedCount: res.data.translated_count,
      untranslatedCount: res.data.untranslated_count,
      nonTranslatableCount: res.data.non_translatable_count,
    };
  } catch (cause) {
    wrapKernelFailure(cause);
  }
}

export async function validateStructuredSlots(
  envelope: StructuredFormatEnvelope,
  targetText: string,
  options: {
    sourceText?: string | null;
    alignments?: readonly Alignment[] | null;
    expectedRawSha256?: string | null;
    expectedSourceSlotsSha256?: string | null;
  } = {},
): Promise<FormatsValidateSlotsData> {
  try {
    const res = await wasmFormatsValidateSlots({
      raw: envelope.raw,
      kind: envelope.kind,
      filename: envelope.filename,
      columns: envelope.kind === 'csv' || envelope.kind === 'tsv'
        ? { source: envelope.sourceColIndex, target: envelope.targetColIndex >= 0 ? envelope.targetColIndex : null }
        : null,
      source: options.sourceText ?? null,
      target: targetText,
      alignments: toKernelAlignments(options.alignments),
      expected_raw_sha256: options.expectedRawSha256 ?? null,
      expected_source_slots_sha256: options.expectedSourceSlotsSha256 ?? null,
    });
    if (!res.ok) throw toStructuredError(res.error);
    return res.data;
  } catch (cause) {
    wrapKernelFailure(cause);
  }
}

/** Shared bounded RFC 4180 row parser backed by `rfc4180_parse_rows_v1`. */
export async function parseRfc4180Rows(
  body: string,
  delimiter: ',' | '\t',
  options: { stripBom?: boolean; maxBytes?: number | null } = {},
): Promise<{ rows: CsvRowEntry[]; hasTrailingNewline: boolean; hasBom: boolean }> {
  try {
    const res = await wasmRfc4180ParseRows({
      raw: body,
      delimiter,
      strip_bom: options.stripBom === true,
      ...(options.maxBytes !== undefined ? { max_bytes: options.maxBytes } : {}),
    });
    if (!res.ok) throw toStructuredError(res.error);
    return {
      hasBom: res.data.has_bom,
      hasTrailingNewline: res.data.has_trailing_newline,
      rows: res.data.rows.map(row => ({
        values: row.values,
        rowEol: row.row_eol,
        startLine: row.start_line,
        isBlank: row.is_blank,
      })),
    };
  } catch (cause) {
    wrapKernelFailure(cause);
  }
}

/** Shared batch RFC 4180 serializer backed by `rfc4180_format_rows_v1`. */
export async function formatRfc4180Rows(
  rows: string[][],
  delimiter: ',' | '\t',
  options: { eol?: '\r\n' | '\n'; includeBom?: boolean; trailingNewline?: boolean } = {},
): Promise<string> {
  try {
    const res = await wasmRfc4180FormatRows({
      rows,
      delimiter,
      eol: options.eol ?? '\r\n',
      include_bom: options.includeBom === true,
      trailing_newline: options.trailingNewline ?? true,
    });
    if (!res.ok) throw toStructuredError(res.error);
    return res.data.content;
  } catch (cause) {
    wrapKernelFailure(cause);
  }
}
