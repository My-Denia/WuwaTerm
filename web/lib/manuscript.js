// @ts-check
// Device-local workfiles hold user intent. A saved v3/v4 segment result is reused only when the content hashes, the request inputs and a
// live basis all match (contracts/manuscript-v3/SPEC.md, design note); v1/v2 reports and choices stay history, never certification.
// v4 (contracts/manuscript-v4/SPEC.md) lifts the per-list caps from 32 to 128 and lets a not_evaluated finding carry a reason.
// v5 (contracts/manuscript-v5/SPEC.md) adds `review_features`, the `ambiguous_mention` reason and gap-tolerant segment records.
// v6 (contracts/manuscript-v6/SPEC.md) adds `format_envelope` and `paragraph_protection`, and is written only when one is non-empty.
// v7 (contracts/manuscript-v7/SPEC.md) adds `entity_profiles` (session character profiles), and is written only when it is non-empty.
import { DOCUMENT_ANCHOR_ENTITY_PROFILE_PRONOUNS, LONG_DOC_LEDGER_LIMITS, USER_MEMORY_CONTEXT_LIMITS } from './knowledge-query.js';
import { highlightSegments } from './review-report.js';
import { SEMANTIC_CATEGORIES, SEMANTIC_REVIEW_VERSION, validSemanticReviewResponse } from './semantic-review.js';
import { directionOf } from './direction.js';

/**
 * @typedef {import('./workbench-model.ts').Alignment} Alignment
 * @typedef {import('./workbench-model.ts').Candidate} Candidate
 * @typedef {import('./workbench-model.ts').Choice} Choice
 * @typedef {import('./workbench-model.ts').ChoiceBasis} ChoiceBasis
 * @typedef {import('./workbench-model.ts').Decision} Decision
 * @typedef {import('./workbench-model.ts').Direction} Direction
 * @typedef {import('./workbench-model.ts').Draft} Draft
 * @typedef {import('./workbench-model.ts').Finding} Finding
 * @typedef {import('./workbench-model.ts').ReasonValue} ReasonValue
 * @typedef {import('./workbench-model.ts').Report} Report
 * @typedef {import('./workbench-model.ts').Resolution} Resolution
 * @typedef {import('./workbench-model.ts').ScalarOffset} ScalarOffset
 * @typedef {import('./workbench-model.ts').SegmentIndex} SegmentIndex
 * @typedef {import('./workbench-model.ts').SemanticReport} SemanticReport
 * @typedef {import('./workbench-model.ts').Snapshot} Snapshot
 * @typedef {import('./workbench-model.ts').Span} Span
 * @typedef {import('./workbench-model.ts').Verdict} Verdict
 * @typedef {import('./long-review.ts').HistoryEntry} HistoryEntry
 * @typedef {import('./long-review.ts').RuntimeRecord} RuntimeRecord
 * @typedef {{
 *   source: string,
 *   target: string,
 *   direction: Direction,
 *   segments: Array<{
 *     segment_index: SegmentIndex,
 *     source_start: ScalarOffset,
 *     source_end: ScalarOffset,
 *     target_start: ScalarOffset,
 *     target_end: ScalarOffset,
 *     report: SemanticReport,
 *   }>,
 * }} SemanticHistoryEntry
 * @typedef {{
 *   format: typeof WORKFILE_FORMAT | typeof WORKFILE_FORMAT_V2 | typeof WORKFILE_FORMAT_V3 | typeof WORKFILE_FORMAT_V4 | typeof WORKFILE_FORMAT_V5 | typeof WORKFILE_FORMAT_V6 | typeof WORKFILE_FORMAT_V7 | typeof WORKFILE_FORMAT_V8,
 *   source: string,
 *   target: string,
 *   direction: Direction,
 *   alignments: Alignment[] | null,
 *   choices: Choice[],
 *   history: Array<Draft & { direction: Direction, report: Report, resolutions?: Resolution[] }>,
 *   semantic_decisions?: Decision[],
 *   semantic_texts?: Array<{ revision: string, text: string }>,
 *   semantic_history?: SemanticHistoryEntry[],
 *   segments?: RuntimeRecord[],
 *   segment_choice_history?: HistoryEntry[],
 *   progress?: { current: SegmentIndex | null, completed: SegmentIndex[] },
 *   review_features?: string[],
 *   format_envelope?: FormatEnvelopeV6 | null,
 *   paragraph_protection?: ParagraphProtectionEntryV6[],
 *   entity_profiles?: EntityProfileV7[],
 *   translation_state?: unknown,
 * }} ParsedWorkfile
 * @typedef {{kind: 'srt' | 'csv' | 'tsv' | 'json', raw: string, columns: { source: number, target: number | null } | null, raw_sha256: string, slot_count: number, source_slots_sha256: string}} FormatEnvelopeV6
 * @typedef {{target_index: number, target_hash: string, origin: 'manual' | 'confirmed', source_hash: string | null, direction: 'en-zh' | 'zh-en' | null}} ParagraphProtectionEntryV6
 * @typedef {{name: string, rendering: string, pronoun: '' | 'he' | 'she' | 'it' | 'they', address: string}} EntityProfileV7
 */

export const WORKFILE_FORMAT = 'wuwaterm-manuscript-v1';
export const WORKFILE_FORMAT_V2 = 'wuwaterm-manuscript-v2';
export const WORKFILE_FORMAT_V3 = 'wuwaterm-manuscript-v3';
export const WORKFILE_FORMAT_V4 = 'wuwaterm-manuscript-v4';
export const WORKFILE_FORMAT_V5 = 'wuwaterm-manuscript-v5';
export const WORKFILE_FORMAT_V6 = 'wuwaterm-manuscript-v6';
export const WORKFILE_FORMAT_V7 = 'wuwaterm-manuscript-v7';
export const WORKFILE_FORMAT_V8 = 'wuwaterm-manuscript-v8';
export const MAX_SEMANTIC_DECISIONS = 128;
export const MAX_SEMANTIC_TEXTS = 16;
export const MAX_SEMANTIC_HISTORY = 2;
export const MAX_WORKFILE_BYTES = 1_048_576; // v1 and v2
export const MAX_V3_WORKFILE_BYTES = 46_137_344; // v3: 44 MiB
export const MAX_V4_WORKFILE_BYTES = 46_137_344; // v4: the same 44 MiB
export const MAX_V5_WORKFILE_BYTES = 46_137_344; // v5: the same 44 MiB
export const MAX_V6_WORKFILE_BYTES = 46_137_344; // v6: the same 44 MiB
export const MAX_V7_WORKFILE_BYTES = 46_137_344; // v7: the same 44 MiB
export const MAX_V8_WORKFILE_BYTES = 46_137_344; // v8: the same 44 MiB
export const MAX_SEGMENTS = 512;
/** The largest `format_envelope.raw` a v6 file may hold, in UTF-8 bytes (the structured import cap). */
export const MAX_FORMAT_ENVELOPE_RAW_BYTES = 1_048_576;
/** The most `paragraph_protection` entries a v6 file may hold (one per segment). */
export const MAX_PROTECTED_PARAGRAPHS = MAX_SEGMENTS;
/** The structured formats a `format_envelope` may name. */
export const FORMAT_ENVELOPE_KINDS = Object.freeze(/** @type {const} */ (['srt', 'csv', 'tsv', 'json']));
/** Where a protected target paragraph came from: a manual edit, or a confirmed translation. */
export const PARAGRAPH_PROTECTION_ORIGINS = Object.freeze(/** @type {const} */ (['manual', 'confirmed']));
/** The language-pair strings a confirmed protection may record, as `source-target` of the app's Direction (the target language). */
export const LANGUAGE_DIRECTIONS_V6 = Object.freeze(/** @type {const} */ (['en-zh', 'zh-en']));
/** The most entity profiles a v7 file may hold (Core ADR 0026; the anchor's own bounds). */
export const MAX_ENTITY_PROFILES = LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfiles;
/** The scalar caps of one entity-profile field (Core ADR 0026; the anchor's own bounds). */
export const MAX_ENTITY_PROFILE_NAME_SCALARS = USER_MEMORY_CONTEXT_LIMITS.documentAnchorEntity;
export const MAX_ENTITY_PROFILE_RENDERING_SCALARS = USER_MEMORY_CONTEXT_LIMITS.documentAnchorRenderingSide;
export const MAX_ENTITY_PROFILE_ADDRESS_SCALARS = LONG_DOC_LEDGER_LIMITS.documentAnchorProfileAddress;
/** The scalar budget of all four fields of every profile together. */
export const MAX_ENTITY_PROFILE_SCALARS = LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfileScalars;
/** The pronouns a profile may name; `''` means not stated (`DocumentAnchorEntityProfilePayload`). */
export const ENTITY_PROFILE_PRONOUNS = DOCUMENT_ANCHOR_ENTITY_PROFILE_PRONOUNS;
export const MAX_SEGMENT_HISTORY = 512;
export const MAX_CHOICES = 32; // v1, v2 and v3: choices, resolutions and findings per list
export const MAX_V4_CHOICES = 128; // v4: the same lists
export const MAX_HISTORY = 2;
/** The longest span text, in scalars, an alignment or finding span may hold. */
export const MAX_SPAN_SCALARS = 2000;
/** Why Core did not evaluate a finding (review-v2 `reason`, only on `not_evaluated`). Everything that reads or labels one imports this list. */
export const REASON_VALUES = Object.freeze(/** @type {const} */ (['not_a_term', 'ordinary_word', 'no_target_region', 'found_outside_region', 'ambiguous_repeat']));
/** A one-character name Core could not settle (review-v2 feature `ambiguous-mention-v1`). Only a v5 file may hold it. */
export const REASON_AMBIGUOUS_MENTION = 'ambiguous_mention';
/** The reasons a v5 file may carry: the five v4 reasons and `ambiguous_mention`. v1 to v4 readers keep REASON_VALUES. */
export const REASON_VALUES_V5 = Object.freeze(/** @type {const} */ ([...REASON_VALUES, REASON_AMBIGUOUS_MENTION]));
/** The review-v2 feature that makes Core report ambiguous one-character names (it needs `reason-v1` on the same request). */
export const REVIEW_FEATURE_AMBIGUOUS_MENTION = 'ambiguous-mention-v1';
/** The review features a v5 file records in `review_features`: the ones that change which findings a result holds. */
export const REVIEW_FEATURE_VALUES = Object.freeze(/** @type {const} */ ([REVIEW_FEATURE_AMBIGUOUS_MENTION]));
export const MAX_REVIEW_FEATURES = 8;
/** segmentation-v1, and segmentation-v1 with gap regions (lib/segmentation.ts GAP_SEGMENTATION_VERSION); only v5 records may carry the second. */
export const SEGMENTATION_VERSIONS_V5 = Object.freeze(/** @type {const} */ (['segmentation-v1', 'segmentation-v1-gaps']));
/**
 * @typedef {{items: number, reason: boolean, reasons?: readonly string[], v5?: boolean, v6?: boolean, v7?: boolean, v8?: boolean}} ReportLimits The findings cap of a list,
 * whether a not_evaluated finding may carry a reason and which reasons (REASON_VALUES when absent), and whether the v5/v6/v7 parts apply.
 */
/** @type {Readonly<ReportLimits>} v1, v2 and v3 readers: at most 32 per list, no reason */
const LIMITS = Object.freeze({ items: MAX_CHOICES, reason: false });
/** @type {Readonly<ReportLimits>} */
const LIMITS_V4 = Object.freeze({ items: MAX_V4_CHOICES, reason: true });
/** The limits of a v4 report, for a reader that accepts the dense, reason-carrying shape (Web BFF response, v4 files). */
export const REPORT_V4 = LIMITS_V4;
/** @type {Readonly<ReportLimits>} v5: the v4 limits, the `ambiguous_mention` reason, `review_features` and gap-tolerant records */
const LIMITS_V5 = Object.freeze({ items: MAX_V4_CHOICES, reason: true, reasons: REASON_VALUES_V5, v5: true });
/** @type {Readonly<ReportLimits>} v6: the v5 limits plus the format envelope and paragraph protection */
const LIMITS_V6 = Object.freeze({ ...LIMITS_V5, v6: true });
/** @type {Readonly<ReportLimits>} v7: the v6 limits plus entity profiles */
const LIMITS_V7 = Object.freeze({ ...LIMITS_V6, v7: true });
/** @type {Readonly<ReportLimits>} v8: the v7 limits plus the translation state */
const LIMITS_V8 = Object.freeze({ ...LIMITS_V7, v8: true });
/** The limits of a report that may hold `ambiguous_mention` findings (a review sent with ambiguous-mention-v1, v5 files). */
export const REPORT_V5 = LIMITS_V5;
const V2 = 'review-v2';
const FINDING_FIELDS = ['id', 'rule_id', 'verdict', 'source_span', 'target_span', 'candidates', 'candidates_truncated'];
const HEX = /^[a-f0-9]{64}$/u;
const HEX32 = /^[a-f0-9]{32}$/u;
const VERDICTS = ['verified_constraint', 'confirmed_conflict', 'needs_review', 'not_evaluated'];

/** @param {unknown} x @returns {x is Record<string, any>} */
function object(x) { return !!x && typeof x === 'object' && !Array.isArray(x); }
/** @param {unknown} x @param {readonly string[]} required @returns {x is Record<string, any>} */
function keys(x, required) {
  return object(x) && Object.keys(x).length === required.length && required.every(k => Object.hasOwn(x, k));
}
// Same count as Array.from(x.slice(start, end)).length, without allocating an array or substring: a v3 text can be tens of MiB.
/** @param {string} x @param {number} [start] @param {number} [end] @returns {number} */
function scalarLengthRange(x, start = 0, end = x.length) {
  let n = end - start;
  for (let i = start; i < end - 1; i++) {
    const high = x.charCodeAt(i);
    if (high >= 0xD800 && high <= 0xDBFF) {
      const low = x.charCodeAt(i + 1);
      if (low >= 0xDC00 && low <= 0xDFFF) { n--; i++; }
    }
  }
  return n;
}
/** @param {string} x @returns {number} */
function scalarLength(x) {
  return scalarLengthRange(x, 0, x.length);
}
/** @param {unknown} x @param {number} [max] @param {boolean} [empty] @returns {x is string} */
function text(x, max = 2000, empty = true) {
  return typeof x === 'string' && (empty || x.length > 0) && scalarLength(x) <= max
    && !/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u.test(x);
}
/** @param {unknown} x @returns {x is Direction} */
function direction(x) { return x === 'en' || x === 'zh'; }
// Without surrogate pairs scalar offsets are string offsets. A list of spans asks once: counting from the start of a long text for
// each of them is what an edit then waits for.
/** @param {unknown} x @returns {x is string} */
function plainText(x) { return typeof x === 'string' && !/[\uD800-\uDBFF][\uDC00-\uDFFF]/.test(x); }
/** @param {unknown} span @param {unknown} content @param {boolean} [plain] `plainText(content)`, when known @returns {span is Span} */
export function validSpan(span, content, plain = false) {
  return keys(span, ['start', 'end', 'text']) && Number.isInteger(span.start) && Number.isInteger(span.end)
    && span.start >= 0 && span.end > span.start && text(span.text, MAX_SPAN_SCALARS, false)
    && (plain ? span.end <= /** @type {string} */ (content).length && /** @type {string} */ (content).slice(span.start, span.end) === span.text
      : highlightSegments(content, /** @type {Span} */ (span)) !== null);
}
/** The most alignments a manuscript holds. */
export const MAX_ALIGNMENTS = 64;
/** @param {unknown} items @param {unknown} source @param {unknown} target @returns {items is Alignment[] | null} */
export function validAlignments(items, source, target) {
  if (items === null) return true;
  if (!Array.isArray(items) || items.length > MAX_ALIGNMENTS) return false;
  let sourceEnd = 0; let targetEnd = 0;
  const [plainSource, plainTarget] = [plainText(source), plainText(target)];
  for (const item of items) {
    if (!keys(item, ['source', 'target']) || !validSpan(item.source, source, plainSource)
      || (item.target !== null && !validSpan(item.target, target, plainTarget)) || item.source.start < sourceEnd) return false;
    sourceEnd = item.source.end;
    if (item.target !== null) {
      if (item.target.start < targetEnd) return false;
      targetEnd = item.target.end;
    }
  }
  return true;
}
/**
 * Minimal Unicode-scalar splice `{ start, oldEnd, newEnd, replacementLength }` turning `before` into `after`, or null if equal.
 * Scans UTF-16 boundaries without allocating whole-document scalar arrays so 500-segment edits stay fast.
 * The raw UTF-16 `range` an editor reports `{ fromUtf16, oldToUtf16, newToUtf16 }` is only narrowed: a paragraph pasted
 * before one that begins alike stays outside it, where the texts alone would place it one character in. One that does not
 * describe this change is ignored.
 * @param {string} before
 * @param {string} after
 * @param {{ fromUtf16: number, oldToUtf16: number, newToUtf16: number } | null} [range]
 * @returns {{ start: number, oldEnd: number, newEnd: number, replacementLength: number } | null}
 */
export function computeMinimalScalarSplice(before, after, range = null) {
  if (before === after) return null;
  const minU = Math.min(before.length, after.length);
  let prefixU = 0;
  let initSuffixU = 0;
  if (
    range
    && Number.isSafeInteger(range.fromUtf16)
    && Number.isSafeInteger(range.oldToUtf16)
    && Number.isSafeInteger(range.newToUtf16)
    && range.fromUtf16 >= 0
    && range.fromUtf16 <= range.oldToUtf16
    && range.oldToUtf16 <= before.length
    && range.fromUtf16 <= range.newToUtf16
    && range.newToUtf16 <= after.length
    && before.length - range.oldToUtf16 === after.length - range.newToUtf16
    && before.slice(0, range.fromUtf16) === after.slice(0, range.fromUtf16)
    && before.slice(range.oldToUtf16) === after.slice(range.newToUtf16)
  ) {
    prefixU = range.fromUtf16;
    initSuffixU = before.length - range.oldToUtf16;
  }
  while (prefixU < minU - initSuffixU && before.charCodeAt(prefixU) === after.charCodeAt(prefixU)) prefixU++;
  if (prefixU > 0) {
    const prev = before.charCodeAt(prefixU - 1);
    if (prev >= 0xD800 && prev <= 0xDBFF) prefixU--;
  }
  const maxSuffixU = minU - prefixU;
  let suffixU = Math.min(initSuffixU, maxSuffixU);
  while (
    suffixU < maxSuffixU
    && before.charCodeAt(before.length - 1 - suffixU) === after.charCodeAt(after.length - 1 - suffixU)
  ) {
    suffixU++;
  }
  if (suffixU > 0) {
    const first = before.charCodeAt(before.length - suffixU);
    if (first >= 0xDC00 && first <= 0xDFFF) suffixU--;
  }
  const start = scalarLengthRange(before, 0, prefixU);
  const oldMid = scalarLengthRange(before, prefixU, before.length - suffixU);
  const newMid = scalarLengthRange(after, prefixU, after.length - suffixU);
  return { start, oldEnd: start + oldMid, newEnd: start + newMid, replacementLength: newMid };
}
/**
 * Why an edit transaction took an alignment out of the kept list (contracts/workbench-state/edit-transactions.json):
 * `crossed_boundary` the edit crosses one of the entry's span boundaries, or replaces the whole span together with text outside
 * it; `source_emptied` its source text was deleted; `fill_ambiguous` a target fill matched more than one untranslated entry; and
 * `span_too_long` an edit inside the span grew it past the span limit (R6: only that entry leaves the list).
 */
export const INVALIDATION_REASONS = Object.freeze(/** @type {const} */ (['crossed_boundary', 'source_emptied', 'fill_ambiguous', 'span_too_long']));
/**
 * @typedef {typeof INVALIDATION_REASONS[number]} InvalidationReason
 * @typedef {{ originalIndex: number, reason: InvalidationReason, entry: Alignment }} InvalidatedAlignment
 * @typedef {{ originalIndex: number, entry: Alignment }} EmptiedTarget
 * @typedef {{
 *   alignments: Alignment[] | null,
 *   invalidated: InvalidatedAlignment[],
 *   emptiedTargets: EmptiedTarget[],
 *   fallbackAll: boolean,
 * }} AlignmentRemap
 * @typedef {{ kind: 'edit', side: 'source' | 'target', text: string }
 *   | { kind: 'splice', side: 'source' | 'target', start: number, end: number, replacement: string }
 *   | { kind: 'fill', pairSource: { start: number, end: number }, at: number, insert: string, core: { start: number, end: number } }
 *   | { kind: 'direction', direction: Direction }} EditTransaction
 * @typedef {AlignmentRemap & { draft: Draft }} EditTransactionResult
 */
/** @param {Span} span @returns {Span} */
const copySpan = span => ({ start: span.start, end: span.end, text: span.text });
/** @param {Alignment} entry @returns {Alignment} */
const copyEntry = entry => ({ source: copySpan(entry.source), target: entry.target === null ? null : copySpan(entry.target) });
/** @param {string | readonly string[]} list @param {number} start @param {number} end @returns {Span} */
const sliceSpan = (list, start, end) => ({
  start: /** @type {ScalarOffset} */ (start),
  end: /** @type {ScalarOffset} */ (end),
  text: typeof list === 'string' ? list.slice(start, end) : list.slice(start, end).join(''),
});
/** @param {Alignment[] | null} alignments @returns {AlignmentRemap} */
const unchanged = alignments => ({ alignments, invalidated: [], emptiedTargets: [], fallbackAll: false });
/**
 * The safety net (R6): every alignment cleared. Only malformed input or a list that cannot be repaired entry by entry reaches it;
 * the contract cases prove that no edit does.
 * @param {InvalidatedAlignment[]} [invalidated]
 * @returns {AlignmentRemap}
 */
const fallbackAll = (invalidated = []) => ({ alignments: [], invalidated, emptiedTargets: [], fallbackAll: true });
/**
 * Where one non-empty span lands after the scalar splice `start..end` → `length` scalars: `kept` when it ends at or before the
 * splice (R1; an insertion at its end stays outside, R5), `shifted` when it starts at or after the splice end (R1, R5), `resized`
 * when the splice lies inside it and leaves text (R2), `emptied` when its text is deleted (an edit inside it that leaves nothing,
 * or a pure deletion that covers it) and `crossed` otherwise (R3).
 * @param {Span} span
 * @param {string | readonly string[]} nextChars
 * @param {number} start
 * @param {number} end
 * @param {number} length
 * @returns {{ kind: 'kept' | 'shifted' | 'resized', span: Span } | { kind: 'emptied' | 'crossed' }}
 */
function placeSpan(span, nextChars, start, end, length) {
  const delta = length - (end - start);
  const a = span.start;
  const b = span.end;
  if (b <= start) return { kind: 'kept', span: copySpan(span) };
  if (a >= end) return { kind: 'shifted', span: sliceSpan(nextChars, a + delta, b + delta) };
  if (a <= start && end <= b) {
    return b + delta > a ? { kind: 'resized', span: sliceSpan(nextChars, a, b + delta) } : { kind: 'emptied' };
  }
  if (start <= a && b <= end && length === 0) return { kind: 'emptied' };
  return { kind: 'crossed' };
}
/** @param {Span | null} span @returns {boolean} */
const overLimit = span => span !== null && scalarLength(span.text) > MAX_SPAN_SCALARS;
/**
 * R6 on the entries an edit kept: one whose span grew past the span limit leaves the list alone (`span_too_long`); a list that
 * still fails `validAlignments` falls back to clearing every alignment.
 * @param {readonly Alignment[]} alignments
 * @param {Array<{ originalIndex: number, entry: Alignment }>} kept
 * @param {InvalidatedAlignment[]} invalidated
 * @param {EmptiedTarget[]} emptiedTargets
 * @param {string} nextSource
 * @param {string} nextTarget
 * @returns {AlignmentRemap}
 */
function settle(alignments, kept, invalidated, emptiedTargets, nextSource, nextTarget) {
  const all = [...invalidated];
  const survivors = kept.filter(k => {
    if (!overLimit(k.entry.source) && !overLimit(k.entry.target)) return true;
    all.push({ originalIndex: k.originalIndex, reason: 'span_too_long', entry: copyEntry(alignments[k.originalIndex]) });
    return false;
  });
  all.sort((x, y) => x.originalIndex - y.originalIndex);
  const list = survivors.map(k => k.entry);
  if (!validAlignments(list, nextSource, nextTarget)) return fallbackAll(all);
  const live = new Set(survivors.map(k => k.originalIndex));
  return { alignments: list, invalidated: all, emptiedTargets: emptiedTargets.filter(e => live.has(e.originalIndex)), fallbackAll: false };
}
/**
 * The edit-transaction rules for one localized scalar splice on `side` (`start..end` of the old side text replaced by `length`
 * scalars, giving `nextSource` and `nextTarget`). Entries outside it are kept or shifted, an entry holding it is resized, and only
 * the entries it crosses, or whose source it empties, are invalidated; an emptied target becomes null and keeps its source anchor
 * (R4). `fill` places the one untranslated entry a target fill matched; `ambiguous` lists the candidates of an ambiguous fill.
 * @param {Alignment[] | null} alignments
 * @param {'source' | 'target'} side
 * @param {string} nextSource
 * @param {string} nextTarget
 * @param {number} start
 * @param {number} end
 * @param {number} length
 * @param {{ index: number, span: Span } | null} [fill]
 * @param {readonly number[]} [ambiguous]
 * @returns {AlignmentRemap}
 */
function remapSplice(alignments, side, nextSource, nextTarget, start, end, length, fill = null, ambiguous = []) {
  if (alignments === null) return unchanged(null);
  if (!alignments.length) return unchanged([]);
  const nextText = side === 'source' ? nextSource : nextTarget;
  // An array of a long text on every keystroke is dear; without surrogate pairs the string indexes alike.
  const nextChars = plainText(nextText) ? nextText : Array.from(nextText);
  if (![start, end, length].every(Number.isSafeInteger) || start < 0 || end < start || length < 0 || start + length > nextChars.length) {
    return fallbackAll();
  }
  /** @type {Array<{ originalIndex: number, entry: Alignment }>} */
  const kept = [];
  /** @type {InvalidatedAlignment[]} */
  const invalidated = [];
  /** @type {EmptiedTarget[]} */
  const emptiedTargets = [];
  alignments.forEach((entry, originalIndex) => {
    /** @param {InvalidationReason} reason */
    const invalidate = reason => { invalidated.push({ originalIndex, reason, entry: copyEntry(entry) }); };
    if (fill && fill.index === originalIndex) {
      kept.push({ originalIndex, entry: { source: copySpan(entry.source), target: fill.span } });
      return;
    }
    if (ambiguous.includes(originalIndex)) {
      invalidate('fill_ambiguous');
      return;
    }
    const span = side === 'source' ? entry.source : entry.target;
    if (span === null) {
      kept.push({ originalIndex, entry: copyEntry(entry) });
      return;
    }
    const placed = placeSpan(span, nextChars, start, end, length);
    if (!('span' in placed)) {
      if (placed.kind === 'crossed') invalidate('crossed_boundary');
      else if (side === 'source') invalidate('source_emptied');
      else {
        emptiedTargets.push({ originalIndex, entry: copyEntry(entry) });
        kept.push({ originalIndex, entry: { source: copySpan(entry.source), target: null } });
      }
    } else if (side === 'source') {
      kept.push({ originalIndex, entry: { source: placed.span, target: entry.target === null ? null : copySpan(entry.target) } });
    } else {
      kept.push({ originalIndex, entry: { source: copySpan(entry.source), target: placed.span } });
    }
  });
  return settle(alignments, kept, invalidated, emptiedTargets, nextSource, nextTarget);
}
/**
 * Alignments after a localized scalar splice on `side` (`start..end` replaced by `replacementLength` scalars), with the entries it
 * invalidated and the entries whose target it emptied.
 * @param {Alignment[] | null} alignments
 * @param {'source' | 'target'} side
 * @param {string} nextSource
 * @param {string} nextTarget
 * @param {number} start
 * @param {number} end
 * @param {number} replacementLength
 * @returns {AlignmentRemap}
 */
export function remapForSplice(alignments, side, nextSource, nextTarget, start, end, replacementLength) {
  if (side !== 'source' && side !== 'target') return alignments === null ? unchanged(null) : fallbackAll();
  return remapSplice(alignments, side, nextSource, nextTarget, start, end, replacementLength);
}
/**
 * Alignments after a free edit on `source` or `target`: the minimal Unicode-scalar splice between the old and the new side text
 * (`computeMinimalScalarSplice`) goes through the edit-transaction rules.
 * @param {Alignment[] | null} alignments
 * @param {'source' | 'target'} side
 * @param {string} oldSource
 * @param {string} oldTarget
 * @param {string} nextSource
 * @param {string} nextTarget
 * @param {{ fromUtf16: number, oldToUtf16: number, newToUtf16: number } | null} [range]
 * @returns {AlignmentRemap}
 */
export function remapForFreeEdit(alignments, side, oldSource, oldTarget, nextSource, nextTarget, range = null) {
  if (alignments === null) return unchanged(null);
  if (!alignments.length) return unchanged([]);
  if (side !== 'source' && side !== 'target') return fallbackAll();
  const splice = computeMinimalScalarSplice(side === 'source' ? oldSource : oldTarget, side === 'source' ? nextSource : nextTarget, range);
  if (!splice) {
    const kept = alignments.map((entry, originalIndex) => ({ originalIndex, entry: copyEntry(entry) }));
    return settle(alignments, kept, [], [], nextSource, nextTarget);
  }
  return remapSplice(alignments, side, nextSource, nextTarget, splice.start, splice.oldEnd, splice.replacementLength);
}
/**
 * Alignments after a target fill: `delta` scalars inserted at `splicePos`, whose core `coreStart..coreEnd` is the translation of
 * the one untranslated (`target === null`) entry inside the pair source region `pairSourceStart..pairSourceEnd`. Two or more such
 * entries make the fill ambiguous: only they are invalidated (`fill_ambiguous`) and the others shift. With none, the fill is a plain
 * insertion.
 * @param {Alignment[] | null} alignments
 * @param {string} source
 * @param {string} nextTarget
 * @param {number} pairSourceStart
 * @param {number} pairSourceEnd
 * @param {number} splicePos
 * @param {number} coreStart
 * @param {number} coreEnd
 * @param {number} delta
 * @returns {AlignmentRemap}
 */
export function remapForTargetFill(alignments, source, nextTarget, pairSourceStart, pairSourceEnd, splicePos, coreStart, coreEnd, delta) {
  if (alignments === null) return unchanged(null);
  if (!alignments.length) return unchanged([]);
  if (![splicePos, coreStart, coreEnd, delta].every(Number.isSafeInteger)
    || splicePos < 0 || delta < 0 || coreStart < splicePos || coreEnd <= coreStart || coreEnd > splicePos + delta) return fallbackAll();
  /** @type {number[]} */
  const matching = [];
  alignments.forEach((entry, i) => {
    if (entry.target === null && entry.source.start >= pairSourceStart && entry.source.end <= pairSourceEnd) matching.push(i);
  });
  const fill = matching.length === 1 ? { index: matching[0], span: sliceSpan(Array.from(nextTarget), coreStart, coreEnd) } : null;
  return remapSplice(alignments, 'target', source, nextTarget, splicePos, splicePos, delta, fill, matching.length > 1 ? matching : []);
}
/**
 * One edit transaction on a draft (contracts/workbench-state/edit-transactions.json, schema wuwaterm-edit-transaction-cases-v1):
 * the next draft with the alignments it keeps, the entries it invalidated with their reasons, the entries whose target it emptied
 * (now `target: null`), and whether the safety net cleared every alignment. A direction change still clears every alignment to `[]`
 * (R7). All offsets are Unicode scalars.
 * @param {Draft} draft
 * @param {EditTransaction} tx
 * @returns {EditTransactionResult}
 */
export function applyEditTransaction(draft, tx) {
  if (tx.kind === 'direction') {
    const remap = unchanged(draft.alignments === null ? null : []);
    return { ...remap, draft: { ...draft, direction: tx.direction, alignments: remap.alignments } };
  }
  if (tx.kind === 'edit' || tx.kind === 'splice') {
    if (tx.side !== 'source' && tx.side !== 'target') throw new TypeError('edit transaction side must be source or target');
    let text = tx.kind === 'edit' ? tx.text : '';
    if (tx.kind === 'splice') {
      const list = Array.from(draft[tx.side]);
      if (!Number.isSafeInteger(tx.start) || !Number.isSafeInteger(tx.end) || tx.start < 0 || tx.end < tx.start || tx.end > list.length) {
        throw new RangeError('edit transaction splice is outside the text');
      }
      text = list.slice(0, tx.start).join('') + tx.replacement + list.slice(tx.end).join('');
    }
    const nextSource = tx.side === 'source' ? text : draft.source;
    const nextTarget = tx.side === 'target' ? text : draft.target;
    const remap = tx.kind === 'edit'
      ? remapForFreeEdit(draft.alignments, tx.side, draft.source, draft.target, nextSource, nextTarget)
      : remapSplice(draft.alignments, tx.side, nextSource, nextTarget, tx.start, tx.end, scalarLength(tx.replacement));
    return { ...remap, draft: { ...draft, source: nextSource, target: nextTarget, alignments: remap.alignments } };
  }
  if (tx.kind === 'fill') {
    const list = Array.from(draft.target);
    if (!Number.isSafeInteger(tx.at) || tx.at < 0 || tx.at > list.length) throw new RangeError('edit transaction fill is outside the text');
    const nextTarget = list.slice(0, tx.at).join('') + tx.insert + list.slice(tx.at).join('');
    const remap = remapForTargetFill(draft.alignments, draft.source, nextTarget, tx.pairSource.start, tx.pairSource.end, tx.at,
      tx.core.start, tx.core.end, scalarLength(tx.insert));
    return { ...remap, draft: { ...draft, target: nextTarget, alignments: remap.alignments } };
  }
  throw new TypeError('unknown edit transaction kind');
}
/**
 * Explicit target alignment spans after a localized target splice (`spliceStart..spliceEnd` replaced by `replacementLength`
 * scalars): the kept alignments of `remapForSplice`. Only the entries the splice crosses leave the list.
 * @param {Alignment[] | null} alignments
 * @param {string} source
 * @param {string} nextTarget
 * @param {number} spliceStart
 * @param {number} spliceEnd
 * @param {number} replacementLength
 * @returns {Alignment[] | null}
 */
export function remapAlignmentsForTargetSplice(alignments, source, nextTarget, spliceStart, spliceEnd, replacementLength) {
  return remapSplice(alignments, 'target', source, nextTarget, spliceStart, spliceEnd, replacementLength).alignments;
}
/**
 * Explicit alignments after a free edit on either `source` or `target`: the kept alignments of `remapForFreeEdit`.
 * @param {Alignment[] | null} alignments
 * @param {'source' | 'target'} side
 * @param {string} oldSource
 * @param {string} oldTarget
 * @param {string} nextSource
 * @param {string} nextTarget
 * @returns {Alignment[] | null}
 */
export function remapAlignmentsForFreeEdit(alignments, side, oldSource, oldTarget, nextSource, nextTarget) {
  return remapForFreeEdit(alignments, side, oldSource, oldTarget, nextSource, nextTarget).alignments;
}
/**
 * Fill one explicitly untranslated (`target === null`) alignment entry after inserting its translation at `[splicePos, splicePos)`
 * and shift subsequent spans: the kept alignments of `remapForTargetFill`.
 * @param {Alignment[] | null} alignments
 * @param {string} source
 * @param {string} nextTarget
 * @param {number} pairSourceStart
 * @param {number} pairSourceEnd
 * @param {number} splicePos
 * @param {number} coreStart
 * @param {number} coreEnd
 * @param {number} delta
 * @returns {Alignment[] | null}
 */
export function remapAlignmentsForTargetFill(
  alignments,
  source,
  nextTarget,
  pairSourceStart,
  pairSourceEnd,
  splicePos,
  coreStart,
  coreEnd,
  delta,
) {
  return remapForTargetFill(alignments, source, nextTarget, pairSourceStart, pairSourceEnd, splicePos, coreStart, coreEnd, delta).alignments;
}
/** @param {unknown} x @param {string} version @returns {boolean} */
function validDictionary(x, version) {
  const fields = ['schema_version', 'source_commit', 'term_count'];
  if (version === V2) fields.push('revision');
  return keys(x, fields) && (x.schema_version === null || text(x.schema_version, 4096))
    && (x.source_commit === null || text(x.source_commit, 4096)) && Number.isSafeInteger(x.term_count) && x.term_count >= 0
    && (version !== V2 || HEX.test(x.revision));
}
/** @param {unknown} x @param {string} version @returns {boolean} */
function validCandidate(x, version) {
  const fields = ['zh', 'en', 'category', 'sources'];
  if (version === V2) fields.push('candidate_id');
  return keys(x, fields) && text(x.zh, 2000, false) && text(x.en, 2000, false) && text(x.category, 256, false)
    && Array.isArray(x.sources) && x.sources.length <= 8
    && x.sources.every(s => keys(s, ['source_file', 'source_id']) && text(s.source_file, 4096, false) && text(s.source_id, 1024, false))
    && (version !== V2 || HEX.test(x.candidate_id));
}
/**
 * A review report with its findings valid for the text it was made for. `limits`: the findings cap and whether a not_evaluated finding
 * may carry a `reason` (default: the v1-v3 shape, 32 and no reason).
 * @param {unknown} x @param {unknown} source @param {unknown} target @param {Readonly<ReportLimits>} [limits]
 * @returns {x is Report}
 */
export function validReport(x, source, target, limits = LIMITS) {
  if (!object(x)) return false;
  const fields = ['request_id', 'source_revision', 'target_revision', 'rule_version', 'dictionary', 'coverage', 'findings', 'truncated'];
  if (Object.hasOwn(x, 'matcher_revision')) fields.push('matcher_revision');
  return keys(x, fields)
    && text(x.request_id, 256, false) && HEX.test(x.source_revision) && HEX.test(x.target_revision)
    && ['review-v1', V2].includes(x.rule_version) && validDictionary(x.dictionary, x.rule_version)
    && (!Object.hasOwn(x, 'matcher_revision') || HEX.test(x.matcher_revision))
    && keys(x.coverage, ['evaluated', 'not_evaluated', 'rules'])
    && Number.isSafeInteger(x.coverage.evaluated) && x.coverage.evaluated >= 0
    && Number.isSafeInteger(x.coverage.not_evaluated) && x.coverage.not_evaluated >= 0
    && Array.isArray(x.coverage.rules) && x.coverage.rules.length <= 16 && x.coverage.rules.every(r => text(r, 256, false))
    && typeof x.truncated === 'boolean' && Array.isArray(x.findings) && x.findings.length <= limits.items
    && new Set(x.findings.map((/** @type {any} */ f) => f?.id)).size === x.findings.length
    && x.findings.every((/** @type {any} */ f) => keys(f, withReason(f, limits))
      && text(f.id, 8192, false) && text(f.rule_id, 256, false) && VERDICTS.includes(f.verdict)
      && validSpan(f.source_span, source) && f.id === mentionId(f.source_span)
      && (f.target_span === null || validSpan(f.target_span, target))
      && typeof f.candidates_truncated === 'boolean' && Array.isArray(f.candidates) && f.candidates.length <= 8
      && f.candidates.every((/** @type {any} */ c) => validCandidate(c, x.rule_version)));
}
// A finding's keys: the seven, plus `reason` only where the limits allow it and only on not_evaluated with a known reason (anything else
// is a wrong key set, so the report is invalid).
/** @param {unknown} f @param {Readonly<ReportLimits>} limits @returns {string[]} */
function withReason(f, limits) {
  return object(f) && Object.hasOwn(f, 'reason') && limits.reason && f.verdict === 'not_evaluated'
    && typeof f.reason === 'string' && (limits.reasons ?? REASON_VALUES).includes(f.reason)
    ? [...FINDING_FIELDS, 'reason'] : FINDING_FIELDS;
}
/** @param {Report} report @returns {ChoiceBasis} */
export function basisOf(report) {
  /** @type {ChoiceBasis} */
  const basis = { rule_version: report.rule_version, dictionary: { ...report.dictionary } };
  if (Object.hasOwn(report, 'matcher_revision')) basis.matcher_revision = report.matcher_revision;
  return basis;
}
/** @param {Record<string, any> | null | undefined} basis @returns {string | null | false} */
function matcherId(basis) {
  if (!basis || !Object.hasOwn(basis, 'matcher_revision')) return null;
  return typeof basis.matcher_revision === 'string' && HEX.test(basis.matcher_revision) ? basis.matcher_revision : false;
}
/** @param {ChoiceBasis | Record<string, any> | null | undefined} a @param {ChoiceBasis | Record<string, any> | null | undefined} b @returns {boolean} */
export function sameBasis(a, b) {
  const left = matcherId(a);
  const right = matcherId(b);
  return !!a && !!b && a.rule_version === V2 && b.rule_version === V2
    && text(a.dictionary?.schema_version, 4096, false) && text(b.dictionary?.schema_version, 4096, false)
    && text(a.dictionary?.source_commit, 4096, false) && text(b.dictionary?.source_commit, 4096, false)
    && typeof a.dictionary?.revision === 'string' && HEX.test(a.dictionary.revision) && a.dictionary.revision === b.dictionary?.revision
    && a.dictionary.source_commit === b.dictionary.source_commit
    && a.dictionary.schema_version === b.dictionary.schema_version && a.dictionary.term_count === b.dictionary.term_count
    && left !== false && right !== false && left === right;
}
/** @param {{ start: number, end: number, text: string }} span @returns {string} */
export function mentionId(span) { return `${span.start}:${span.end}:${span.text}`; }
/** @param {Alignment[] | null} alignments @param {Span} span @returns {string} */
export function scopeOf(alignments, span) {
  if (alignments === null) return 'positional';
  const region = alignments.find(a => a.source.start <= span.start && a.source.end >= span.end);
  return region ? JSON.stringify(region) : 'unmapped';
}
/** @param {string} source */
function sourceBlocks(source) {
  let start = 0;
  return source.split('\n').map(value => {
    const block = { start, end: start + Array.from(value).length, text: value };
    start = block.end + 1;
    return block;
  });
}
// Relocation is permitted only inside an identical, unique, complete source block.
/** @param {string} oldSource @param {Span} span @param {string} source @returns {Span | null} */
export function recoverSpan(oldSource, span, source) {
  if (!validSpan(span, oldSource)) return null;
  if (oldSource === source) return { ...span };
  const oldBlocks = sourceBlocks(oldSource); const newBlocks = sourceBlocks(source);
  const block = oldBlocks.find(b => b.start <= span.start && b.end >= span.end);
  if (!block || oldBlocks.filter(b => b.text === block.text).length !== 1) return null;
  const matches = newBlocks.filter(b => b.text === block.text);
  if (matches.length !== 1) return null;
  const start = matches[0].start + span.start - block.start;
  const recovered = /** @type {Span} */ ({ start, end: start + span.end - span.start, text: span.text });
  return validSpan(recovered, source) ? recovered : null;
}
/**
 * @param {{
 *   source: string,
 *   direction: Direction,
 *   alignments: Alignment[] | null,
 *   report: Report,
 *   finding: Finding,
 *   candidate: Pick<Candidate, 'candidate_id' | 'zh' | 'en' | 'category'> | null,
 * }} params
 * @returns {Choice}
 */
export function makeChoice({ source, direction, alignments, report, finding, candidate }) {
  return {
    source, direction, source_span: { ...finding.source_span }, scope: scopeOf(alignments, finding.source_span),
    choice: candidate ? 'official_pair' : 'not_a_term',
    candidate: candidate ? { candidate_id: candidate.candidate_id, zh: candidate.zh, en: candidate.en, category: candidate.category } : null,
    basis: basisOf(report),
  };
}
/** @param {unknown} x @returns {boolean} */
function validBasis(x) {
  if (!object(x)) return false;
  const fields = ['rule_version', 'dictionary'];
  if (Object.hasOwn(x, 'matcher_revision')) fields.push('matcher_revision');
  return keys(x, fields) && x.rule_version === V2 && validDictionary(x.dictionary, V2)
    && (!Object.hasOwn(x, 'matcher_revision') || HEX.test(x.matcher_revision));
}
/** @param {unknown} x @returns {boolean} */
function validChoice(x) {
  return keys(x, ['source', 'direction', 'source_span', 'scope', 'choice', 'candidate', 'basis'])
    && text(x.source) && direction(x.direction) && validSpan(x.source_span, x.source) && text(x.scope, 20000)
    && validBasis(x.basis)
    && (x.choice === 'not_a_term' ? x.candidate === null : x.choice === 'official_pair'
      && keys(x.candidate, ['candidate_id', 'zh', 'en', 'category']) && HEX.test(x.candidate.candidate_id)
      && text(x.candidate.zh, 2000, false) && text(x.candidate.en, 2000, false) && text(x.candidate.category, 256, false));
}
/** @param {unknown} x @param {Readonly<ReportLimits>} limits @returns {boolean} */
function validSnapshot(x, limits) {
  const fields = ['source', 'target', 'direction', 'alignments', 'report'];
  if (object(x) && Object.hasOwn(x, 'resolutions')) fields.push('resolutions');
  return keys(x, fields) && text(x.source) && text(x.target)
    && direction(x.direction) && validAlignments(x.alignments, x.source, x.target) && validReport(x.report, x.source, x.target, limits)
    && (!Object.hasOwn(x, 'resolutions') || validSubmittedResolutions(x.resolutions, limits.items));
}
/** @param {unknown} items @param {number} max @returns {boolean} */
function validSubmittedResolutions(items, max) {
  return Array.isArray(items) && items.length <= max
    && new Set(items.map(item => item?.mention_id)).size === items.length
    && items.every(item => object(item) && text(item.mention_id, 8192, false)
      && (item.choice === 'not_a_term' ? keys(item, ['mention_id', 'choice'])
        : item.choice === 'official_pair' && keys(item, ['mention_id', 'choice', 'candidate_id']) && HEX.test(item.candidate_id)));
}
// Localized UIs render reason codes from lib/messages.ts; the Chinese strings
// stay the canonical data form (result JSON keeps them verbatim).
const MESSAGES = {
  workfile_not_json: '无法读取 JSON 稿件文件。',
  workfile_too_large: '稿件文件超过大小上限（v1/v2 为 1 MiB，v3 为 44 MiB）；请把稿件拆成较小的几份。',
  workfile_too_deep: '稿件文件嵌套过深。',
  workfile_too_many_entries: '稿件文件条目过多；v6 兼容副本最多保存 512 个受保护的段落，超过时请拆成几份另存；选择历史过多时请先移除部分记录。',
  workfile_too_many_fields: '稿件文件字段过多。',
  workfile_forbidden_field: '稿件文件含不支持的字段。',
  workfile_unsupported_format: '不支持此稿件格式或版本。请导入“保存稿件”生成的文件。',
  workfile_invalid_content: '稿件内容、选择或位置依据无效；当前稿件未被替换。',
  workfile_duplicate_choices: '稿件包含同一位置的重复选择，未导入。',
  workfile_segment_invalid: '稿件的分段记录无效；当前稿件未被替换。',
  workfile_segment_order: '稿件的分段顺序或位置无效；当前稿件未被替换。',
  workfile_segment_anchor_invalid: '稿件的逐段术语选择位置无效；当前稿件未被替换。',
  workfile_progress_invalid: '稿件的进度记录无效；当前稿件未被替换。',
};
/** @param {keyof typeof MESSAGES} code */
function fail(code) {
  return Object.assign(new Error(MESSAGES[code]), { code });
}
// v1/v2 arrays hold at most 128 items; a v3 file at most 512 (SPEC "Limits"). The other tree caps are the same.
/** @param {unknown} x @param {number} maxItems @param {number} [depth] */
function safeTree(x, maxItems, depth = 0) {
  if (depth > 16) throw fail('workfile_too_deep');
  if (Array.isArray(x)) {
    if (x.length > maxItems) throw fail('workfile_too_many_entries');
    x.forEach(v => safeTree(v, maxItems, depth + 1));
  } else if (object(x)) {
    if (Object.keys(x).length > 32) throw fail('workfile_too_many_fields');
    for (const [key, value] of Object.entries(x)) {
      if (['__proto__', 'constructor', 'prototype'].includes(key)) throw fail('workfile_forbidden_field');
      safeTree(value, maxItems, depth + 1);
    }
  }
}
// The keys `safeTree` refuses, wherever they are, without its size and depth limits.
/** @param {unknown} x */
function forbidKeys(x) {
  const rest = [x];
  while (rest.length) {
    const next = rest.pop();
    if (!Array.isArray(next) && !object(next)) continue;
    for (const [key, value] of Object.entries(next)) {
      if (['__proto__', 'constructor', 'prototype'].includes(key)) throw fail('workfile_forbidden_field');
      rest.push(value);
    }
  }
}
const UTF8 = new TextEncoder();
/** @param {string} value @returns {number} */
function utf8Bytes(value) { return UTF8.encode(value).length; }
// The object JSON.stringify writes: an `undefined` value is no key at all, so the value the writer validates is the value the reader
// would parse back. Key order is kept.
/** @param {Record<string, any>} value @returns {Record<string, any>} */
function jsonObject(value) {
  return Object.fromEntries(Object.entries(value).filter(([, item]) => item !== undefined));
}
// Whether the UTF-8 encoding is longer than max bytes. A UTF-16 unit takes one to three bytes, which decides most inputs without encoding.
/** @param {string} content @param {number} max @returns {boolean} */
function bytesOver(content, max) {
  if (content.length > max) return true;
  if (content.length * 3 <= max) return false;
  return utf8Bytes(content) > max;
}
/** Reads a v1 to v8 manuscript (SPEC "Reading"). Throws an Error with a `code`; returns the parsed value. @param {unknown} content @returns {ParsedWorkfile} */
export function parseWorkfile(content) {
  if (typeof content !== 'string' || bytesOver(content, MAX_V3_WORKFILE_BYTES)) throw fail('workfile_too_large');
  return readWorkfile(content, true);
}
// `limited` false skips the byte caps; canonicalManuscript uses that to give an over-cap draft its canonical string.
/** @param {string} content @param {boolean} limited @returns {ParsedWorkfile} */
function readWorkfile(content, limited) {
  let x;
  try { x = JSON.parse(content); } catch {
    if (limited && bytesOver(content, MAX_WORKFILE_BYTES)) throw fail('workfile_too_large');
    throw fail('workfile_not_json');
  }
  // A text naming the v6, v7 or v8 label is scanned for duplicate keys before JSON.parse can hide one (a later duplicate
  // "format":"wuwaterm-manuscript-v5" or an escaped v6/v7 label would otherwise skip the check); a writer-built value has none.
  // `\u` alone also triggers it: an escaped label or an escaped duplicate key is invisible to the literal check above, and a JSON
  // escape for a letter is always `\u`, so the bounded scan cannot be bypassed by spelling the label differently.
  if ((object(x) && [WORKFILE_FORMAT_V6, WORKFILE_FORMAT_V7, WORKFILE_FORMAT_V8].includes(x.format))
    || content.includes(WORKFILE_FORMAT_V6) || content.includes(WORKFILE_FORMAT_V7) || content.includes(WORKFILE_FORMAT_V8)
    || content.includes('\\u')) rejectDuplicateKeys(content);
  return readWorkfileValue(x, content, limited);
}
// Everything the reader does after JSON.parse, over a value the writer itself built: `content` supplies only the byte caps, so
// serializeWorkfile and canonicalManuscript validate their own output instead of parsing it back (up to 44 MiB).
/** @param {unknown} x @param {string} content @param {boolean} limited @returns {ParsedWorkfile} */
function readWorkfileValue(x, content, limited) {
  if (object(x) && x.format === WORKFILE_FORMAT_V3) return readSegmentFile(x, LIMITS);
  if (object(x) && x.format === WORKFILE_FORMAT_V4) return readSegmentFile(x, LIMITS_V4);
  if (object(x) && x.format === WORKFILE_FORMAT_V5) return readSegmentFile(x, LIMITS_V5);
  if (object(x) && x.format === WORKFILE_FORMAT_V6) return readSegmentFile(x, LIMITS_V6);
  if (object(x) && x.format === WORKFILE_FORMAT_V7) return readSegmentFile(x, LIMITS_V7);
  if (object(x) && x.format === WORKFILE_FORMAT_V8) return readSegmentFile(x, LIMITS_V8);
  // Every other input is read exactly as the v2 reader did, starting with its 1 MiB check.
  if (limited && bytesOver(content, MAX_WORKFILE_BYTES)) throw fail('workfile_too_large');
  return readV2(x);
}
// The reader's checks on the value the writer just built, with its JSON.parse only where those checks and the bytes disagree: a
// runtime field JSON cannot represent (an `undefined` passed through unprojected) is in the value but not in `content`, so re-reading
// the bytes gives that payload the reader's verdict, and its code, either way.
/** @param {{value: Record<string, any>, content: string}} written @param {boolean} limited @returns {ParsedWorkfile} */
function readWrittenWorkfile({ value, content }, limited) {
  try { return readWorkfileValue(value, content, limited); } catch { return readWorkfile(content, limited); }
}
const V1_KEYS = ['format', 'source', 'target', 'direction', 'alignments', 'choices', 'history'];
const V2_KEYS = [...V1_KEYS, 'semantic_decisions', 'semantic_texts', 'semantic_history'];

/** @param {unknown} span @returns {boolean} */
function plainSpan(span) {
  return keys(span, ['start', 'end', 'text']) && Number.isSafeInteger(span.start) && Number.isSafeInteger(span.end)
    && span.start >= 0 && span.end > span.start && text(span.text, 2000, false)
    && span.end - span.start === Array.from(span.text).length;
}
/** @param {unknown} x @returns {boolean} */
function validDecision(x) {
  return keys(x, ['issue_id', 'fingerprint', 'category', 'segment_index', 'source_revision', 'target_revision',
    'source_span', 'target_span', 'decision', 'applied_text', 'basis'])
    && HEX32.test(x.issue_id) && HEX32.test(x.fingerprint) && /** @type {readonly string[]} */ (SEMANTIC_CATEGORIES).includes(x.category)
    && Number.isSafeInteger(x.segment_index) && x.segment_index >= 0
    && HEX.test(x.source_revision) && HEX.test(x.target_revision)
    && (x.source_span === null || plainSpan(x.source_span)) && (x.target_span === null || plainSpan(x.target_span))
    && !(x.source_span === null && x.target_span === null)
    && ['accepted', 'adjusted', 'ignored'].includes(x.decision)
    && (x.decision === 'ignored' ? x.applied_text === null : text(x.applied_text, 2000))
    && keys(x.basis, ['review_version', 'term_basis']) && x.basis.review_version === SEMANTIC_REVIEW_VERSION
    && keys(x.basis.term_basis, ['dictionary_revision', 'matcher_revision'])
    && HEX.test(x.basis.term_basis.dictionary_revision) && HEX.test(x.basis.term_basis.matcher_revision);
}
/** @param {Record<string, any>} d @returns {string} */
function occurrenceKey(d) {
  /** @param {Record<string, any> | null} s */
  const range = s => (s === null ? null : [s.start, s.end]);
  return JSON.stringify([d.category, d.source_revision, d.target_revision, range(d.source_span), range(d.target_span)]);
}
/** @param {unknown} x @param {number} textMax @returns {boolean} */
function validSemanticText(x, textMax) {
  return keys(x, ['revision', 'text']) && HEX.test(x.revision) && text(x.text, textMax);
}
/** @param {Record<string, any>} item @param {string} prefix @param {number} length @returns {boolean} */
function validRange(item, prefix, length) {
  const a = item[`${prefix}_start`]; const b = item[`${prefix}_end`];
  return Number.isSafeInteger(a) && Number.isSafeInteger(b) && a >= 0 && a <= b && b <= length;
}
/** @param {unknown} x @param {number} textMax @returns {boolean} */
function validHistorySnapshot(x, textMax) {
  if (!keys(x, ['source', 'target', 'direction', 'segments']) || !text(x.source, textMax)
    || !text(x.target, textMax) || !direction(x.direction) || !Array.isArray(x.segments) || x.segments.length > 64) return false;
  const source = Array.from(x.source); const target = Array.from(x.target);
  return x.segments.every(item => keys(item, ['segment_index', 'source_start', 'source_end', 'target_start', 'target_end', 'report'])
    && Number.isSafeInteger(item.segment_index) && item.segment_index >= 0
    && validRange(item, 'source', source.length) && validRange(item, 'target', target.length)
    && validSemanticReviewResponse(item.report, source.slice(item.source_start, item.source_end).join(''),
      target.slice(item.target_start, item.target_end).join('')));
}
/** @param {Record<string, any>} x @param {number} textMax @returns {boolean} */
function validSemantic(x, textMax) {
  const decisions = x.semantic_decisions; const texts = x.semantic_texts; const history = x.semantic_history;
  if (!Array.isArray(decisions) || decisions.length > MAX_SEMANTIC_DECISIONS || !decisions.every(validDecision)
    || !Array.isArray(texts) || texts.length > MAX_SEMANTIC_TEXTS || !texts.every(t => validSemanticText(t, textMax))
    || !Array.isArray(history) || history.length > MAX_SEMANTIC_HISTORY || !history.every(h => validHistorySnapshot(h, textMax))) return false;
  return new Set(texts.map(t => t.revision)).size === texts.length;
}

// The v1 and v2 parts. Their text limit follows the file size: 1 Mi scalars in a v1/v2 file, 44 Mi in a v3 file.
/** @param {Record<string, any>} x @param {boolean} v2 @param {number} textMax @param {Readonly<ReportLimits>} limits */
function checkV1V2Part(x, v2, textMax, limits) {
  if (!text(x.source, textMax) || !text(x.target, textMax) || !direction(x.direction) || !validAlignments(x.alignments, x.source, x.target)
    || !Array.isArray(x.choices) || x.choices.length > limits.items || !x.choices.every(validChoice)
    || !Array.isArray(x.history) || x.history.length > MAX_HISTORY || !x.history.every(h => validSnapshot(h, limits))
    || (v2 && !validSemantic(x, textMax))) {
    throw fail('workfile_invalid_content');
  }
  const recoveredIds = x.choices
    .map((/** @type {any} */ c) => recoverSpan(c.source, c.source_span, x.source))
    .filter(/** @param {Span | null} s @returns {s is Span} */ s => s !== null)
    .map(mentionId);
  const originalIds = x.choices.map((/** @type {any} */ c) => JSON.stringify([c.source, c.direction, mentionId(c.source_span)]));
  const semanticKeys = v2 ? x.semantic_decisions.map(occurrenceKey) : [];
  if (new Set(recoveredIds).size !== recoveredIds.length || new Set(originalIds).size !== originalIds.length
    || new Set(semanticKeys).size !== semanticKeys.length) throw fail('workfile_duplicate_choices');
}

/** @param {unknown} x @returns {ParsedWorkfile} */
function readV2(x) {
  safeTree(x, 128);
  const v2 = object(x) && x.format === WORKFILE_FORMAT_V2;
  if (!keys(x, v2 ? V2_KEYS : V1_KEYS) || (!v2 && x.format !== WORKFILE_FORMAT)) throw fail('workfile_unsupported_format');
  // Saving work is independent of the per-request review limit. The complete
  // file remains bounded by MAX_WORKFILE_BYTES, including long translations.
  checkV1V2Part(x, v2, MAX_WORKFILE_BYTES, LIMITS);
  // No runtime trust or active flags come from the file.
  return /** @type {ParsedWorkfile} */ (x);
}

// ---- v3: segment records, segment choice history and progress (SPEC "Reading", steps 3 to 10) ----

const V3_KEYS = [...V2_KEYS, 'segments', 'segment_choice_history', 'progress'];
const V5_KEYS = [...V3_KEYS, 'review_features'];
const V6_KEYS = [...V5_KEYS, 'format_envelope', 'paragraph_protection'];
const V7_KEYS = [...V6_KEYS, 'entity_profiles'];
const V8_KEYS = [...V7_KEYS, 'translation_state'];
const RECORD_KEYS = ['index', 'segmentation_version', 'source_start', 'source_end', 'target_start', 'target_end', 'source_hash', 'target_hash',
  'status', 'direction', 'alignment_input', 'basis', 'result', 'choices'];
const RESULT_KEYS = ['truncated', 'evaluated', 'not_evaluated', 'findings'];
const FINDING_KEYS = ['verdict', 'source', 'target', 'candidates', 'candidates_truncated'];
const CHOICE_KEYS = ['source_span', 'choice', 'candidate', 'offered', 'confirmed'];
const HISTORY_KEYS = ['source_hash', 'source_span', 'choice', 'candidate', 'offered'];
const REASON_KEYS = [...FINDING_KEYS, 'reason'];
const MAX_CANDIDATES = 8;
const MAX_CORE_SCALARS = 2000;

// v3 code is stricter than the v2 helpers above: a hash is a real string (HEX.test would accept a one-item array) and nothing is null.
/** @param {unknown} x @returns {x is string} */
const hex = x => typeof x === 'string' && HEX.test(x);
/** @param {unknown} x @returns {x is number} */
const int = x => Number.isSafeInteger(x);
const invalid = () => fail('workfile_segment_invalid');
const tooMany = () => fail('workfile_too_many_entries');

// ---- v6: the format envelope and paragraph protection (contracts/manuscript-v6/SPEC.md) ----

/**
 * Whether `raw` is a string the v6 envelope may carry: at most 1 MiB of UTF-8, no NUL, no lone surrogate, and none of the C0
 * controls the structured import rejects (tab, newline and carriage return are allowed; a leading BOM is kept).
 * @param {unknown} raw
 * @returns {raw is string}
 */
export function validEnvelopeRaw(raw) {
  if (typeof raw !== 'string' || bytesOver(raw, MAX_FORMAT_ENVELOPE_RAW_BYTES)) return false;
  for (let i = 0; i < raw.length; i++) {
    const code = raw.charCodeAt(i);
    if (code === 0 || (code >= 0x01 && code <= 0x08) || code === 0x0b || code === 0x0c || (code >= 0x0e && code <= 0x1f)) return false;
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = i + 1 < raw.length ? raw.charCodeAt(i + 1) : 0;
      if (next < 0xdc00 || next > 0xdfff) return false;
      i++;
    } else if (code >= 0xdc00 && code <= 0xdfff) return false;
  }
  return true;
}
/** @param {unknown} kind @param {unknown} columns @returns {boolean} */
function validEnvelopeColumns(kind, columns) {
  if (kind === 'srt' || kind === 'json') return columns === null;
  if (!keys(columns, ['source', 'target'])) return false;
  return int(columns.source) && columns.source >= 0
    && (columns.target === null || (int(columns.target) && columns.target >= 0 && columns.target !== columns.source));
}
/** The exact six fields of `format_envelope` (the object; the field itself may be null). @param {unknown} x @returns {x is FormatEnvelopeV6} */
export function validFormatEnvelope(x) {
  return keys(x, ['kind', 'raw', 'columns', 'raw_sha256', 'slot_count', 'source_slots_sha256'])
    && /** @type {readonly string[]} */ (FORMAT_ENVELOPE_KINDS).includes(x.kind)
    && validEnvelopeRaw(x.raw)
    && validEnvelopeColumns(x.kind, x.columns)
    && hex(x.raw_sha256)
    && int(x.slot_count) && x.slot_count >= 1 && x.slot_count <= MAX_SEGMENTS
    && hex(x.source_slots_sha256);
}
/**
 * The exact five fields of each protection entry, strictly ascending by `target_index` (so unique), at most 512 of them. A
 * `confirmed` entry carries both the source hash and the language direction; a `manual` one may leave them null.
 * @param {unknown} list
 * @returns {list is ParagraphProtectionEntryV6[]}
 */
export function validParagraphProtection(list) {
  if (!Array.isArray(list) || list.length > MAX_PROTECTED_PARAGRAPHS) return false;
  for (let i = 0; i < list.length; i++) {
    const e = list[i];
    if (!keys(e, ['target_index', 'target_hash', 'origin', 'source_hash', 'direction'])) return false;
    if (!int(e.target_index) || e.target_index < 0 || (i > 0 && list[i - 1].target_index >= e.target_index)) return false;
    if (!hex(e.target_hash) || !/** @type {readonly string[]} */ (PARAGRAPH_PROTECTION_ORIGINS).includes(e.origin)) return false;
    if (e.source_hash !== null && !hex(e.source_hash)) return false;
    if (e.direction !== null && !/** @type {readonly string[]} */ (LANGUAGE_DIRECTIONS_V6).includes(e.direction)) return false;
    if (e.origin === 'confirmed' && (e.source_hash === null || e.direction === null)) return false;
  }
  return true;
}
/**
 * The characters trimmed from the edges of an entity-profile field and collapsed in its name key: the runtime's
 * Unicode edge blanks (JS `\s`, U+001C..U+001F and U+0085), enumerated in contracts/manuscript-v7/SPEC.md so that no
 * runtime's Unicode table decides the contract.
 */
const ENTITY_PROFILE_EDGE_TRIM = /^[\s\u001c-\u001f\u0085]+|[\s\u001c-\u001f\u0085]+$/gu;
const ENTITY_PROFILE_BLANK_RUN = /[\s\u001c-\u001f\u0085]+/gu;
/** @param {string} value @returns {string} */
const trimEdgeBlanks = value => value.replace(ENTITY_PROFILE_EDGE_TRIM, '');
/**
 * The frozen cross-end name key of an entity profile (contracts/manuscript-v7/SPEC.md "Name identity"): trim the edge
 * blanks, collapse every inner blank run to one U+0020, then fold ASCII A-Z only. Non-ASCII case pairs stay distinct
 * (`Straße` and `STRASSE` are two names), because JS has no casefold and its lowercase table already differs from
 * Python's on newer code points: an ASCII fold is the one rule both ends compute byte for byte with no extra table.
 * @param {string} name
 * @returns {string}
 */
export function entityProfileNameKey(name) {
  return trimEdgeBlanks(name).replace(ENTITY_PROFILE_BLANK_RUN, ' ').replace(/[A-Z]/gu, c => c.toLowerCase());
}
/** A profile string: a bounded scalar text without NUL or a lone surrogate. @param {unknown} x @param {number} max @returns {x is string} */
const profileText = (x, max) => text(x, max) && !x.includes('\u0000');
/**
 * The strict shape of `entity_profiles` (contracts/manuscript-v7/SPEC.md): an array of at most 6 entries, each exactly
 * `name`, `rendering`, `pronoun`, `address`, all strings already trimmed at the edges; the name is non-empty, the pronoun is
 * known, the four fields fit their own caps and 180 scalars together, and no two names share the frozen key.
 * @param {unknown} list
 * @returns {list is EntityProfileV7[]}
 */
export function validEntityProfiles(list) {
  if (!Array.isArray(list) || list.length > MAX_ENTITY_PROFILES) return false;
  const seen = new Set();
  let total = 0;
  for (const profile of list) {
    if (!keys(profile, ['name', 'rendering', 'pronoun', 'address'])) return false;
    if (!profileText(profile.name, MAX_ENTITY_PROFILE_NAME_SCALARS) || !profileText(profile.rendering, MAX_ENTITY_PROFILE_RENDERING_SCALARS)
      || !profileText(profile.address, MAX_ENTITY_PROFILE_ADDRESS_SCALARS)) return false;
    if (!/** @type {readonly string[]} */ (ENTITY_PROFILE_PRONOUNS).includes(profile.pronoun)) return false;
    // Stored values are already trimmed: the writer normalizes, so an untrimmed value is a non-conforming producer.
    for (const value of [profile.name, profile.rendering, profile.address]) if (trimEdgeBlanks(value) !== value) return false;
    if (profile.name.length === 0) return false;
    const key = entityProfileNameKey(profile.name);
    if (seen.has(key)) return false;
    seen.add(key);
    total += scalarLength(profile.name) + scalarLength(profile.rendering) + scalarLength(profile.pronoun) + scalarLength(profile.address);
    if (total > MAX_ENTITY_PROFILE_SCALARS) return false;
  }
  return true;
}
/**
 * Rejects a duplicate object key in a v6 or v7 JSON text before JSON.parse flattens it. Iterative and bounded by the manuscript's
 * depth limit; a string followed by `:` is a key, which holds because the text already parsed as JSON.
 * @param {string} content
 */
function rejectDuplicateKeys(content) {
  /** @type {Array<Set<string> | null>} */
  const stack = [];
  const push = () => { if (stack.length > 17) throw fail('workfile_too_deep'); };
  let duplicate = false;
  for (let i = 0; i < content.length; i++) {
    const ch = content[i];
    if (ch === '{') { stack.push(new Set()); push(); continue; }
    if (ch === '[') { stack.push(null); push(); continue; }
    if (ch === '}' || ch === ']') { stack.pop(); continue; }
    if (ch !== '"') continue;
    let end = i + 1;
    for (; end < content.length; end++) {
      if (content[end] === '\\') { end++; continue; }
      if (content[end] === '"') break;
    }
    let after = end + 1;
    while (after < content.length && /\s/u.test(content[after])) after++;
    if (content[after] === ':' && stack.length > 0 && stack[stack.length - 1] !== null) {
      const key = JSON.parse(content.slice(i, end + 1));
      // A dangerous name is rejected by the same rule safeTree applies to the parsed value. It wins over a duplicate seen
      // earlier in the file: the scan continues after a duplicate instead of returning, so the verdict does not depend on order.
      if (['__proto__', 'constructor', 'prototype'].includes(key)) throw fail('workfile_forbidden_field');
      const seen = /** @type {Set<string>} */ (stack[stack.length - 1]);
      if (seen.has(key)) duplicate = true;
      else seen.add(key);
    }
    i = end;
  }
  if (duplicate) throw fail('workfile_invalid_content');
}

/** @param {unknown} b @returns {boolean} */
function validV3Basis(b) {
  return keys(b, ['rule_version', 'dictionary', 'matcher_revision']) && b.rule_version === V2
    && keys(b.dictionary, ['schema_version', 'source_commit', 'term_count', 'revision'])
    && text(b.dictionary.schema_version, 4096, false) && text(b.dictionary.source_commit, 4096, false)
    && int(b.dictionary.term_count) && b.dictionary.term_count >= 0 && hex(b.dictionary.revision) && hex(b.matcher_revision);
}
/** @param {unknown} x @returns {boolean} */
const pairShape = x => Array.isArray(x) && x.length === 2 && int(x[0]) && int(x[1]) && x[0] >= 0 && x[0] < x[1];
/** @param {unknown} k @returns {boolean} */
const candidateShape = k => keys(k, ['candidate_id', 'zh', 'en', 'category']) && hex(k.candidate_id)
  && text(k.zh, 2000, false) && text(k.en, 2000, false) && text(k.category, 256, false);

/** @param {unknown} result @param {Readonly<ReportLimits>} limits */
function checkResultShape(result, limits) {
  if (!keys(result, RESULT_KEYS) || typeof result.truncated !== 'boolean' || !int(result.evaluated) || result.evaluated < 0
    || !int(result.not_evaluated) || result.not_evaluated < 0 || !Array.isArray(result.findings)) throw invalid();
  if (result.findings.length > limits.items) throw tooMany();
  for (const f of result.findings) {
    // `reason` only on not_evaluated with a known reason, and only where the limits allow it (v4); any other `reason` is an extra key.
    const fields = limits.reason && object(f) && Object.hasOwn(f, 'reason') && f.verdict === 'not_evaluated'
      && typeof f.reason === 'string' && (limits.reasons ?? REASON_VALUES).includes(f.reason)
      ? REASON_KEYS : FINDING_KEYS;
    if (!keys(f, fields) || !VERDICTS.includes(f.verdict) || !pairShape(f.source) || (f.target !== null && !pairShape(f.target))
      || typeof f.candidates_truncated !== 'boolean' || !Array.isArray(f.candidates)) throw invalid();
    if (f.candidates.length > MAX_CANDIDATES) throw tooMany();
    if (!f.candidates.every(candidateShape) || new Set(f.candidates.map((/** @type {any} */ k) => k.candidate_id)).size !== f.candidates.length) throw invalid();
  }
}

// Structure of a record choice (step 6) or a history choice (step 9, `history`).
/** @param {unknown} c @param {boolean} history */
function checkChoiceShape(c, history) {
  if (!keys(c, history ? HISTORY_KEYS : CHOICE_KEYS) || (history && !hex(c.source_hash)) || !plainSpan(c.source_span)) throw invalid();
  if (c.choice === 'official_pair') {
    if (!candidateShape(c.candidate)) throw invalid();
  } else if (c.choice !== 'not_a_term' || c.candidate !== null) throw invalid();
  if (!Array.isArray(c.offered)) throw invalid();
  if (c.offered.length > MAX_CANDIDATES) throw tooMany();
  const ascending = c.offered.every((id, i) => hex(id) && (i === 0 || c.offered[i - 1] < id));
  if (c.choice === 'official_pair' ? c.offered.length !== 0 : !ascending) throw invalid();
  if (!history && typeof c.confirmed !== 'boolean') throw invalid();
}

/** @param {unknown} r @param {number} sourceLength @param {number} targetLength @param {Readonly<ReportLimits>} limits */
function checkRecordShape(r, sourceLength, targetLength, limits) {
  if (!keys(r, RECORD_KEYS)) throw invalid();
  /** @param {unknown} a @param {unknown} b @param {number} length @returns {boolean} */
  const range = (a, b, length) => int(a) && int(b) && a >= 0 && a <= b && b <= length;
  const versions = limits.v5 ? SEGMENTATION_VERSIONS_V5 : ['segmentation-v1'];
  if (!int(r.index) || !versions.includes(r.segmentation_version) || !range(r.source_start, r.source_end, sourceLength)
    || !range(r.target_start, r.target_end, targetLength) || !hex(r.source_hash) || !hex(r.target_hash)
    || !['pending', 'done', 'stale'].includes(r.status)) throw invalid();
  // direction, alignment_input, basis and result are null exactly when the record is pending.
  const live = r.status !== 'pending';
  if (['direction', 'alignment_input', 'basis', 'result'].some(k => (r[k] === null) === live)) throw invalid();
  if (live && (!direction(r.direction) || !(r.alignment_input === 'automatic' || hex(r.alignment_input)))) throw invalid();
  if (r.basis !== null && !validV3Basis(r.basis)) throw invalid();
  if (r.result !== null) checkResultShape(r.result, limits);
  if (!Array.isArray(r.choices)) throw invalid();
  if (r.choices.length > limits.items) throw tooMany();
  r.choices.forEach(c => checkChoiceShape(c, false));
  if (r.status === 'pending' && r.choices.some((/** @type {any} */ c) => c.confirmed)) throw invalid();
}

// Scalar-indexed reads of a text. Array.from only when the text has surrogates; the common case slices the string itself.
/** @param {string} value @returns {{ length: number, slice: (a: number, b: number) => string }} */
function scalarView(value) {
  if (!/[\uD800-\uDFFF]/.test(value)) return { length: value.length, slice: (a, b) => value.slice(a, b) };
  const scalars = Array.from(value);
  return { length: scalars.length, slice: (a, b) => scalars.slice(a, b).join('') };
}

/** @param {Record<string, any>} r @param {{ length: number, slice: (a: number, b: number) => string }} source */
function checkRecordContent(r, source) {
  const sourceLength = r.source_end - r.source_start;
  const targetLength = r.target_end - r.target_start;
  const live = r.status !== 'pending';
  if (live) {
    /** @param {number} length */
    const inRange = length => length >= 1 && length <= MAX_CORE_SCALARS;
    if (!inRange(sourceLength) || !inRange(targetLength)) throw invalid();
    const sources = new Set();
    for (const f of r.result.findings) {
      if (f.source[1] > sourceLength || (f.target !== null && f.target[1] > targetLength) || sources.has(f.source.join(':'))) throw invalid();
      sources.add(f.source.join(':'));
    }
  }
  const anchor = () => fail('workfile_segment_anchor_invalid');
  for (const c of r.choices) {
    const { start, end, text: surface } = c.source_span;
    if (end > sourceLength || source.slice(r.source_start + start, r.source_start + end) !== surface) throw anchor();
    if (!live || !c.confirmed) continue;
    const finding = r.result.findings.find((/** @type {any} */ f) => f.source[0] === start && f.source[1] === end);
    if (!finding) throw anchor();
    if (c.choice === 'official_pair') {
      if (!finding.candidates.some((/** @type {any} */ k) => k.candidate_id === c.candidate.candidate_id && k.zh === c.candidate.zh && k.en === c.candidate.en
        && k.category === c.candidate.category)) throw anchor();
    } else {
      const ids = finding.candidates.map((/** @type {any} */ k) => k.candidate_id).sort();
      if (ids.length !== c.offered.length || ids.some((/** @type {string} */ id, /** @type {number} */ i) => id !== c.offered[i])) throw anchor();
    }
  }
  if (new Set(r.choices.map((/** @type {any} */ c) => `${c.source_span.start}:${c.source_span.end}`)).size !== r.choices.length) throw fail('workfile_duplicate_choices');
}

// `review_features` of a v5 file (v5 SPEC "Review features"): known tokens, strictly ascending, at most 8.
/** @param {unknown} list @returns {list is string[]} */
function validReviewFeatures(list) {
  return Array.isArray(list) && list.length <= MAX_REVIEW_FEATURES
    && list.every((token, i) => typeof token === 'string' && /** @type {readonly string[]} */ (REVIEW_FEATURE_VALUES).includes(token)
      && (i === 0 || list[i - 1] < token));
}
/** @param {unknown} f @returns {boolean} */
const ambiguousFinding = f => object(f) && f.reason === REASON_AMBIGUOUS_MENTION;

// The v3 to v8 reader (SPEC "Reading", steps 3 to 10): v3 and v4 differ only in the limits; v5 adds `review_features`, the
// `ambiguous_mention` reason (only with the ambiguous-mention-v1 feature recorded) and the gap-tolerant segmentation label; v6 adds
// the format envelope and paragraph protection; v7 adds entity profiles; v8 adds the translation state, which has its own reader
// (lib/ownership-state.ts) and limits: the tree limits do not apply to it, and a damaged one still leaves the manuscript readable.
/** @param {Record<string, any>} x @param {Readonly<ReportLimits>} limits @returns {ParsedWorkfile} */
function readSegmentFile(x, limits) {
  if (limits.v8) {
    const { translation_state: state, ...rest } = x;
    safeTree(rest, MAX_SEGMENTS);
    forbidKeys(state);
  } else safeTree(x, MAX_SEGMENTS);
  if (!keys(x, limits.v8 ? V8_KEYS : limits.v7 ? V7_KEYS : limits.v6 ? V6_KEYS : limits.v5 ? V5_KEYS : V3_KEYS)) {
    throw fail('workfile_unsupported_format');
  }
  if (limits.v5 && !validReviewFeatures(x.review_features)) throw fail('workfile_invalid_content');
  if (limits.v6) {
    if (x.format_envelope !== null && !validFormatEnvelope(x.format_envelope)) throw fail('workfile_invalid_content');
    if (!validParagraphProtection(x.paragraph_protection)) {
      throw Array.isArray(x.paragraph_protection) && x.paragraph_protection.length > MAX_PROTECTED_PARAGRAPHS
        ? tooMany() : fail('workfile_invalid_content');
    }
  }
  if (limits.v7 && !validEntityProfiles(x.entity_profiles)) {
    throw Array.isArray(x.entity_profiles) && x.entity_profiles.length > MAX_ENTITY_PROFILES ? tooMany() : fail('workfile_invalid_content');
  }
  // Step 5: the v1 and v2 parts keep the v2 array cap of 128 items (workfile_too_many_entries, as in a v2 file) before their content checks.
  for (const key of V2_KEYS) if (key !== 'format') safeTree(x[key], 128, 1);
  checkV1V2Part(x, true, MAX_V3_WORKFILE_BYTES, limits);
  const ambiguousOn = limits.v5 && x.review_features.includes(REVIEW_FEATURE_AMBIGUOUS_MENTION);
  if (limits.v5 && !ambiguousOn && x.history.some((/** @type {any} */ h) => h.report.findings.some(ambiguousFinding))) {
    throw fail('workfile_invalid_content');
  }
  if (!Array.isArray(x.segments)) throw invalid();
  const source = scalarView(x.source);
  const target = scalarView(x.target);
  x.segments.forEach(r => checkRecordShape(r, source.length, target.length, limits));
  x.segments.forEach((/** @type {any} */ r, /** @type {number} */ i) => {
    const previous = x.segments[i - 1];
    if (r.index !== i || (previous && (r.source_start < previous.source_end || r.target_start < previous.target_end))) throw fail('workfile_segment_order');
  });
  x.segments.forEach(r => checkRecordContent(r, source));
  // v5: one pairing per manuscript, so every record carries the same segmentation label; an ambiguous_mention finding needs the feature.
  if (limits.v5 && (new Set(x.segments.map((/** @type {any} */ r) => r.segmentation_version)).size > 1
    || (!ambiguousOn && x.segments.some((/** @type {any} */ r) => r.result?.findings.some(ambiguousFinding))))) throw invalid();
  if (!Array.isArray(x.segment_choice_history)) throw invalid();
  if (x.segment_choice_history.length > MAX_SEGMENT_HISTORY) throw tooMany();
  x.segment_choice_history.forEach(c => checkChoiceShape(c, true));
  const p = x.progress;
  const bad = () => fail('workfile_progress_invalid');
  if (!keys(p, ['current', 'completed'])) throw bad();
  if (p.current !== null && !(int(p.current) && p.current >= 0 && p.current < x.segments.length)) throw bad();
  if (!Array.isArray(p.completed) || !p.completed.every((n, i) => int(n) && (i === 0 || p.completed[i - 1] < n) && ['done', 'stale'].includes(x.segments[n]?.status))) throw bad();
  // No runtime trust comes from the file: parsing computes no hashes and sends nothing (SPEC "Reading", end).
  return /** @type {ParsedWorkfile} */ (x);
}

/** Semantic parts of a parsed manuscript; empty for v1. @param {Partial<ParsedWorkfile> | null | undefined} parsed */
export function semanticPartsOf(parsed) {
  return {
    semantic_decisions: parsed?.semantic_decisions ?? [],
    semantic_texts: parsed?.semantic_texts ?? [],
    semantic_history: parsed?.semantic_history ?? [],
  };
}
/** @param {Record<string, any>} payload @returns {boolean} */
function hasSemantic(payload) {
  return (payload.semantic_decisions?.length ?? 0) > 0 || (payload.semantic_history?.length ?? 0) > 0;
}
/** @param {Record<string, any>} param0 @returns {Record<string, any>} */
function v1Value({ source, target, direction, alignments, choices, history }) {
  return jsonObject({ format: WORKFILE_FORMAT, source, target, direction, alignments, choices, history: history.slice(-MAX_HISTORY) });
}
/** @param {Record<string, any>} payload @param {SemanticHistoryEntry[]} semanticHistory @returns {Record<string, any>} */
function v2Value(payload, semanticHistory) {
  const decisions = payload.semantic_decisions ?? [];
  const needed = new Set(decisions.filter((/** @type {any} */ d) => d.decision === 'ignored').flatMap((/** @type {any} */ d) => [d.source_revision, d.target_revision]));
  const seen = new Set();
  const texts = (payload.semantic_texts ?? []).filter((/** @type {any} */ t) => needed.has(t.revision) && !seen.has(t.revision) && seen.add(t.revision));
  const { source, target, direction, alignments, choices, history } = payload;
  return jsonObject({ format: WORKFILE_FORMAT_V2, source, target, direction, alignments, choices, history: history.slice(-MAX_HISTORY),
    semantic_decisions: decisions, semantic_texts: texts, semantic_history: semanticHistory });
}
// Semantic decisions are user work and are never trimmed; history is untrusted
// reference data and goes oldest-first until the file fits.
/** @param {Record<string, any>} payload @returns {{value: Record<string, any>, content: string, capExceeded: boolean}} */
function writeV1V2(payload) {
  if (!hasSemantic(payload)) {
    const value = v1Value(payload);
    return { value, content: JSON.stringify(value, null, 2), capExceeded: false };
  }
  const history = (payload.semantic_history ?? []).slice(-MAX_SEMANTIC_HISTORY);
  /** @param {SemanticHistoryEntry[]} semanticHistory */
  const build = (semanticHistory) => {
    const value = v2Value(payload, semanticHistory);
    return { value, content: JSON.stringify(value, null, 2), capExceeded: false };
  };
  let written = build(history);
  while (history.length > 0 && bytesOver(written.content, MAX_WORKFILE_BYTES)) {
    history.shift();
    written = build(history);
  }
  return written;
}

// The v3 parts are rebuilt from these whitelists in the SPEC key order, so neither the input key order nor a caller's runtime fields
// (a cached report, bookkeeping) reach the file.
/** @param {Span} s */
const orderSpan = s => ({ start: s.start, end: s.end, text: s.text });
/** @param {Record<string, any>} b */
const orderBasis = b => ({
  rule_version: b.rule_version,
  dictionary: { schema_version: b.dictionary.schema_version, source_commit: b.dictionary.source_commit, term_count: b.dictionary.term_count, revision: b.dictionary.revision },
  matcher_revision: b.matcher_revision,
});
/** @param {Record<string, any> | null} c */
const orderCandidate = c => (c === null ? null : { candidate_id: c.candidate_id, zh: c.zh, en: c.en, category: c.category });
/** @param {Record<string, any>} c */
const orderChoice = c => ({
  source_span: orderSpan(c.source_span), choice: c.choice, candidate: orderCandidate(c.candidate), offered: [...c.offered], confirmed: c.confirmed,
});
/** @param {Record<string, any>} c */
const orderHistoryEntry = c => ({
  source_hash: c.source_hash, source_span: orderSpan(c.source_span), choice: c.choice, candidate: orderCandidate(c.candidate), offered: [...c.offered],
});
/** @param {Record<string, any>} f */
const orderFinding = f => ({
  verdict: f.verdict, source: [...f.source], target: f.target === null ? null : [...f.target], candidates: f.candidates.map(orderCandidate),
  candidates_truncated: f.candidates_truncated,
  // Last, and only where the finding has one: the writer picks v4 for any finding that does (see writeWorkfile). An `undefined`
  // reason writes no key, as JSON would, so the value validated below is the value the reader parses.
  ...(f.reason === undefined ? {} : { reason: f.reason }),
});
/** @param {Record<string, any>} r */
const orderResult = r => ({ truncated: r.truncated, evaluated: r.evaluated, not_evaluated: r.not_evaluated, findings: r.findings.map(orderFinding) });
/** @param {Record<string, any>} r */
const orderRecord = r => ({
  index: r.index, segmentation_version: r.segmentation_version, source_start: r.source_start, source_end: r.source_end,
  target_start: r.target_start, target_end: r.target_end, source_hash: r.source_hash, target_hash: r.target_hash, status: r.status,
  direction: r.direction, alignment_input: r.alignment_input, basis: r.basis === null ? null : orderBasis(r.basis),
  result: r.result === null ? null : orderResult(r.result), choices: r.choices.map(orderChoice),
});
/** Rebuilds a v6 `format_envelope` from its whitelist, so no runtime field can reach the file. @param {Record<string, any> | null | undefined} e */
const orderFormatEnvelope = e => (e === null || e === undefined ? null : {
  kind: e.kind,
  raw: e.raw,
  columns: e.columns === null ? null : { source: e.columns.source, target: e.columns.target },
  raw_sha256: e.raw_sha256,
  slot_count: e.slot_count,
  source_slots_sha256: e.source_slots_sha256,
});
/** @param {readonly Record<string, any>[] | undefined} list */
const orderParagraphProtection = list => (list ?? []).map(e => ({
  target_index: e.target_index, target_hash: e.target_hash, origin: e.origin, source_hash: e.source_hash, direction: e.direction,
}));
/** Rebuilds `entity_profiles` from its whitelist in the SPEC key order. @param {readonly Record<string, any>[] | undefined} list */
const orderEntityProfiles = list => (list ?? []).map(p => ({
  name: p.name, rendering: p.rendering, pronoun: p.pronoun, address: p.address,
}));

// Canonical v3 to v8 bytes (`format` says which): minified JSON, no trailing newline. Only semantic_history is ever dropped
// (oldest first), and only while over the cap. v5 appends `review_features`; v6 appends `format_envelope` and `paragraph_protection`;
// v7 appends `entity_profiles`; v8 `translation_state`.
/** @param {Record<string, any>} payload @param {string} format @returns {{value: Record<string, any>, content: string, capExceeded: boolean}} */
function writeSegmentFile(payload, format) {
  const decisions = payload.semantic_decisions ?? [];
  const needed = new Set(decisions.filter((/** @type {any} */ d) => d.decision === 'ignored').flatMap((/** @type {any} */ d) => [d.source_revision, d.target_revision]));
  const seen = new Set();
  const texts = (payload.semantic_texts ?? []).filter((/** @type {any} */ t) => needed.has(t.revision) && !seen.has(t.revision) && seen.add(t.revision));
  const history = (payload.semantic_history ?? []).slice(-MAX_SEMANTIC_HISTORY);
  let segments; let historyChoices; let progress;
  try {
    segments = (payload.segments ?? []).map(orderRecord);
    historyChoices = (payload.segment_choice_history ?? []).map(orderHistoryEntry);
    const given = payload.progress ?? { current: null, completed: [] };
    progress = { current: given.current, completed: [...given.completed] };
  } catch { throw fail('workfile_segment_invalid'); } // a record that is not even shaped like one
  const before = jsonObject({
    format, source: payload.source, target: payload.target, direction: payload.direction, alignments: payload.alignments,
    choices: payload.choices, history: payload.history.slice(-MAX_HISTORY), semantic_decisions: decisions, semantic_texts: texts,
  });
  const v8 = format === WORKFILE_FORMAT_V8;
  const v7 = v8 || format === WORKFILE_FORMAT_V7;
  const v6 = v7 || format === WORKFILE_FORMAT_V6;
  const after = jsonObject({
    segments, segment_choice_history: historyChoices, progress,
    ...(v6 || format === WORKFILE_FORMAT_V5 ? { review_features: [...(payload.review_features ?? [])] } : {}),
    ...(v6 ? {
      format_envelope: orderFormatEnvelope(payload.format_envelope),
      paragraph_protection: orderParagraphProtection(payload.paragraph_protection),
    } : {}),
    ...(v7 ? { entity_profiles: orderEntityProfiles(payload.entity_profiles) } : {}),
    ...(v8 ? { translation_state: payload.translation_state } : {}),
  });
  /** @param {number} kept how many of the newest snapshots are written @returns {Record<string, any>} */
  const valueFor = (kept) => ({ ...before, semantic_history: history.slice(history.length - kept), ...after });
  let kept = history.length;
  let value = valueFor(kept);
  let content = JSON.stringify(value);
  // A UTF-16 unit takes one to three bytes, so the string length alone settles every file that is not near the cap; a file that is
  // near it is measured once, and that measurement carries the trimming.
  let capExceeded = false;
  if (content.length * 3 > MAX_V3_WORKFILE_BYTES) {
    const totalBytes = utf8Bytes(content);
    capExceeded = totalBytes > MAX_V3_WORKFILE_BYTES;
    // Oldest snapshot first, while there is one. The file is `before`, then the semantic_history array, then `after`, so dropping a
    // snapshot costs that snapshot's own bytes and one comma, where re-writing the file cost a 44 MiB stringify and encoding each time.
    if (capExceeded && kept > 0) {
      const entries = history.map((/** @type {any} */ entry) => JSON.stringify(entry) ?? 'null');
      const entryBytes = entries.map(utf8Bytes);
      // `[` + the entries + `]` with one comma between them: the exact UTF-8 length of JSON.stringify(history).
      let bytes = 2 + Math.max(0, entries.length - 1);
      for (const size of entryBytes) bytes += size;
      const fixed = totalBytes - bytes;
      let from = 0;
      while (from < entries.length && fixed + bytes > MAX_V3_WORKFILE_BYTES) {
        bytes -= entryBytes[from] + (entries.length - from > 1 ? 1 : 0);
        from += 1;
      }
      capExceeded = fixed + bytes > MAX_V3_WORKFILE_BYTES;
      kept = history.length - from;
      value = valueFor(kept);
      content = `${JSON.stringify(before).slice(0, -1)},"semantic_history":[${entries.slice(from).join(',')}],${JSON.stringify(after).slice(1)}`;
    }
  }
  return { value, content, capExceeded };
}

// Whether the document-mode parts fit the v1-v3 limits: at most 32 choices, resolutions and findings per list, and no finding `reason`.
// Only the history that is written (the last two reports) counts.
/** @param {Record<string, any>} payload @returns {boolean} */
function documentFitsV3(payload) {
  try {
    return (payload.choices?.length ?? 0) <= MAX_CHOICES
      && (payload.history ?? []).slice(-MAX_HISTORY).every((/** @type {any} */ h) => (h.resolutions?.length ?? 0) <= MAX_CHOICES && h.report.findings.length <= MAX_CHOICES
        && h.report.findings.every((/** @type {any} */ f) => !Object.hasOwn(f, 'reason')));
  } catch { return true; } // not shaped like a report: the reader rejects it with its own code
}
// A segment record that does not fit v3 is not decided here: the writer's own shape checks fail it as workfile_segment_invalid.
/** @param {Record<string, any>} payload @returns {boolean} */
function segmentsFitV3(payload) {
  try {
    return (payload.segments ?? []).every((/** @type {any} */ r) => r.choices.length <= MAX_CHOICES
      && (r.result === null || (r.result.findings.length <= MAX_CHOICES && r.result.findings.every((/** @type {any} */ f) => !Object.hasOwn(f, 'reason')))));
  } catch { return true; }
}
/** @param {readonly string[]} a @param {readonly string[]} b @returns {boolean} */
const sameTokens = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);
/**
 * The v5 SPEC "Writing" preparation. `review_features` of the file is the sorted union of the features of every record written
 * `done` and, when any written finding has the `ambiguous_mention` reason, `ambiguous-mention-v1`. A record states its features in
 * a runtime `features` key (dropped by the writer; a record without it has the payload's `review_features`). A `done` record
 * whose features differ from the file's is written `stale`, so a reader never reuses a result made under another feature set.
 * @param {Record<string, any>} payload
 * @returns {Record<string, any>}
 */
function withFileFeatures(payload) {
  const own = Array.isArray(payload.review_features) ? payload.review_features : [];
  /** @param {Record<string, any>} r @returns {readonly string[]} */
  const featuresOf = r => (Array.isArray(r?.features) ? r.features : own);
  const tokens = new Set();
  try {
    for (const r of payload.segments ?? []) if (r?.status === 'done') featuresOf(r).forEach(t => tokens.add(t));
    const ambiguous = (payload.history ?? []).slice(-MAX_HISTORY).some((/** @type {any} */ h) => h.report.findings.some(ambiguousFinding))
      || (payload.segments ?? []).some((/** @type {any} */ r) => r.result?.findings.some(ambiguousFinding));
    if (ambiguous) tokens.add(REVIEW_FEATURE_AMBIGUOUS_MENTION);
  } catch { return { ...payload, review_features: [...own] }; } // not shaped like a payload: the reader rejects it with its own code
  const features = [...tokens].sort();
  const segments = (payload.segments ?? []).map((/** @type {any} */ r) => (
    r?.status === 'done' && !sameTokens([...featuresOf(r)].sort(), features) ? { ...r, status: 'stale' } : r));
  return { ...payload, segments, review_features: features };
}
// Whether the payload needs v5: recorded review features (which an ambiguous_mention finding always brings) or gap-tolerant records.
/** @param {Record<string, any>} payload @returns {boolean} */
function needsV5(payload) {
  try {
    return payload.review_features.length > 0 || (payload.segments ?? []).some((/** @type {any} */ r) => r.segmentation_version !== 'segmentation-v1');
  } catch { return false; }
}
// A v1/v2 file holds the whole manuscript within 1 MiB, and its texts are written verbatim (JSON escapes only grow them), so a payload
// whose texts are already larger cannot become one. Writing its pretty form first - up to 44 MiB, and again per dropped snapshot - only
// to discard it is most of the cost of saving a long manuscript as v3.
/** @param {Record<string, any>} payload @returns {boolean} */
function tooLargeForV1V2(payload) {
  return typeof payload.source === 'string' && typeof payload.target === 'string'
    && payload.source.length + payload.target.length > MAX_WORKFILE_BYTES;
}
// Whether the payload needs v6: a format envelope or at least one protected paragraph. Empty ones keep the lower format.
/** @param {Record<string, any>} payload @returns {boolean} */
function needsV6(payload) {
  return (payload.format_envelope ?? null) !== null || (payload.paragraph_protection?.length ?? 0) > 0;
}
// Whether the payload needs v7: at least one entity profile. An empty list keeps v6 or lower; any other value than
// `undefined`, an array or `[]` is rejected here, before version selection, instead of being dropped silently.
/** @param {Record<string, any>} payload @returns {boolean} */
function needsV7(payload) {
  const profiles = payload.entity_profiles;
  if (profiles === undefined) return false;
  if (!Array.isArray(profiles)) throw fail('workfile_invalid_content');
  return profiles.length > 0;
}
// v8 for a payload with a translation state (contracts/manuscript-v8/SPEC.md). Else the lowest format that holds it
// (SPEC "Writing", contracts/manuscript-v4/SPEC.md, -v5 and -v7): v7 when it carries
// entity profiles, else v6 when it carries a format envelope or protected paragraphs, else v5 when it records review features or
// gap-tolerant records; else the v1/v2 bytes when there is no segment state, nothing over the v1-v3 limits and they fit 1 MiB;
// else v3 when nothing is over the v1-v3 limits; else v4.
/** @param {Record<string, any>} input @returns {{value: Record<string, any>, content: string, capExceeded: boolean}} */
function writeWorkfile(input) {
  const payload = withFileFeatures(input);
  if ((payload.translation_state ?? null) !== null) return writeSegmentFile(payload, WORKFILE_FORMAT_V8);
  if (needsV7(payload)) return writeSegmentFile(payload, WORKFILE_FORMAT_V7);
  if (needsV6(payload)) return writeSegmentFile(payload, WORKFILE_FORMAT_V6);
  if (needsV5(payload)) return writeSegmentFile(payload, WORKFILE_FORMAT_V5);
  const fitsV3 = documentFitsV3(payload) && segmentsFitV3(payload);
  if (fitsV3 && (payload.segments?.length ?? 0) === 0 && (payload.segment_choice_history?.length ?? 0) === 0
    && !tooLargeForV1V2(payload)) {
    const written = writeV1V2(payload);
    if (!bytesOver(written.content, MAX_WORKFILE_BYTES)) return written;
  }
  return writeSegmentFile(payload, fitsV3 ? WORKFILE_FORMAT_V3 : WORKFILE_FORMAT_V4);
}
/** The manuscript file for a payload: v1/v2 fields plus optional `segments`, `segment_choice_history` and `progress`. Throws workfile_too_large over the cap. @param {Record<string, any>} payload @returns {string} */
export function serializeWorkfile(payload) {
  const written = writeWorkfile(payload);
  // What parseWorkfile(content) does, on the value `content` was just written from: the reader's own checks without its JSON.parse.
  if (written.capExceeded) throw fail('workfile_too_large');
  readWrittenWorkfile(written, true);
  return written.content;
}

/**
 * Returns a copy of choices/decisions/segment choices with colliding duplicate
 * entries removed while preserving prose, alignments, history and non-colliding records.
 * @param {{ source: string, direction: Direction, choices?: Choice[], semantic_decisions?: Decision[], segments?: RuntimeRecord[] }} input
 */
export function sanitizeDuplicateChoices({ source, direction, choices = [], semantic_decisions = [], segments = [] }) {
  let dropped = 0;

  /** @type {Choice[]} */
  const keptExact = [];
  const seenExact = new Set();
  for (let i = choices.length - 1; i >= 0; i--) {
    const choice = choices[i];
    const key = JSON.stringify([choice.source, choice.direction, mentionId(choice.source_span)]);
    if (seenExact.has(key)) {
      dropped += 1;
      continue;
    }
    seenExact.add(key);
    keptExact.push(choice);
  }
  keptExact.reverse();

  /** @type {Map<string, number[]>} */
  const groups = new Map();
  keptExact.forEach((choice, idx) => {
    const recovered = recoverSpan(choice.source, choice.source_span, source);
    if (!recovered) return;
    const id = mentionId(recovered);
    const list = groups.get(id);
    if (list) list.push(idx);
    else groups.set(id, [idx]);
  });
  const conflictIndices = new Set();
  for (const list of groups.values()) {
    if (list.length > 1) list.forEach(idx => conflictIndices.add(idx));
  }
  const cleanedChoices = keptExact.filter((_, idx) => {
    if (conflictIndices.has(idx)) {
      dropped += 1;
      return false;
    }
    return true;
  });

  /** @type {Decision[]} */
  const keptDecisions = [];
  const seenDecisionKeys = new Set();
  for (let i = semantic_decisions.length - 1; i >= 0; i--) {
    const decision = semantic_decisions[i];
    const key = occurrenceKey(decision);
    if (seenDecisionKeys.has(key)) {
      dropped += 1;
      continue;
    }
    seenDecisionKeys.add(key);
    keptDecisions.push(decision);
  }
  keptDecisions.reverse();

  const cleanedSegments = segments.map(record => {
    /** @type {typeof record.choices} */
    const keptSeg = [];
    const seenPlaces = new Set();
    for (let i = record.choices.length - 1; i >= 0; i--) {
      const c = record.choices[i];
      const place = `${c.source_span.start}:${c.source_span.end}`;
      if (seenPlaces.has(place)) {
        dropped += 1;
        continue;
      }
      seenPlaces.add(place);
      keptSeg.push(c);
    }
    keptSeg.reverse();
    return keptSeg.length === record.choices.length ? record : { ...record, choices: keptSeg };
  });

  void direction;
  return {
    choices: cleanedChoices,
    semantic_decisions: keptDecisions,
    segments: cleanedSegments,
    dropped,
  };
}

/** The string serializeWorkfile writes for a valid manuscript. Save still rejects a string over the size cap;
 *  this returns that string so an imported file can stay the restore baseline. @param {Record<string, any>} payload @returns {string | null} */
export function canonicalManuscript(payload) {
  try {
    const written = writeWorkfile(payload);
    readWrittenWorkfile(written, false);
    return written.content;
  } catch { return null; }
}

/** @param {{ source: string, target: string, choices: readonly any[], alignments: any, reports: readonly any[] }} params @returns {boolean} */
export function recoverableWorkPresent({ source, target, choices, alignments, reports }) {
  return source.length > 0 || target.length > 0 || choices.length > 0 || alignments !== null || reports.length > 0;
}

/**
 * @param {{ holdsWork: boolean, canonical: string | null | undefined, importedCanonical: string | null | undefined, downloadedCanonical: string | null | undefined }} params
 * @returns {'empty' | 'not-serializable' | 'matches-import' | 'matches-download' | 'diverged' | 'page-only'}
 */
export function manuscriptSaveView({ holdsWork, canonical, importedCanonical, downloadedCanonical }) {
  const hasSavedBaseline = importedCanonical != null || downloadedCanonical != null;
  if (!holdsWork && !hasSavedBaseline) return 'empty';
  if (canonical == null) return 'not-serializable';
  if (importedCanonical != null && canonical === importedCanonical) return 'matches-import';
  if (downloadedCanonical != null && canonical === downloadedCanonical) return 'matches-download';
  if (hasSavedBaseline) return 'diverged';
  return 'page-only';
}

/** A matching download does not turn this off: the page never saw the file reach disk. @param {{ view: string, checkInFlight?: boolean }} params @returns {boolean} */
export function leaveGuardActive({ view, checkInFlight = false }) {
  if (checkInFlight) return true;
  return view === 'page-only' || view === 'matches-download' || view === 'diverged' || view === 'not-serializable';
}

/**
 * A fresh report can recover intent; only a later request can check that decision.
 * @param {Choice} choice
 * @param {Draft} draft
 * @param {Snapshot | null | undefined} fresh
 * @param {boolean} [imported]
 * @returns {{ status: 'pending', reason: string, code: string, span: Span | null, resolution: null } | { status: 'applicable', reason: string, code: string, span: Span, resolution: Resolution }}
 */
export function reconcileChoice(choice, draft, fresh, imported = false) {
  const span = recoverSpan(choice.source, choice.source_span, draft.source);
  /** @param {string} reason @param {string} code */
  const pending = (reason, code) => ({ status: /** @type {const} */ ('pending'), reason, code, span, resolution: null });
  if (choice.direction !== directionOf(draft)) return pending('翻译方向已变化，请重新选择', 'direction_changed');
  if (!span) return pending('原文段落已改变、删除或重复，不能迁移位置', 'source_block_changed');
  if (choice.scope !== scopeOf(draft.alignments, span)) return pending('分段对应已变化，请重新确认', 'scope_changed');
  if (!fresh || fresh.source !== draft.source || fresh.direction !== directionOf(draft) || !fresh.trusted) return pending('等待当前原文的新依据', 'awaiting_fresh_basis');
  if (!sameBasis(choice.basis, basisOf(fresh.report))) return pending('词典或规则依据已变化，请重新确认', 'basis_changed');
  const finding = fresh.report.findings.find(f => f.id === mentionId(span));
  if (!finding || fresh.report.truncated) return pending('本次发现缺失或报告截断，请重新确认', 'finding_missing_or_truncated');
  if (choice.choice === 'not_a_term') {
    if (imported) return pending('文件中的“不是术语”是历史决定，请重新确认', 'imported_not_a_term');
    return { status: 'applicable', reason: '用户决定；此处不评估术语', code: 'user_not_a_term', span, resolution: { mention_id: finding.id, choice: 'not_a_term' } };
  }
  const candidate = choice.candidate ? finding.candidates.find(c => c.candidate_id === choice.candidate?.candidate_id
    && c.zh === choice.candidate.zh && c.en === choice.candidate.en && c.category === choice.candidate.category) : undefined;
  if (!candidate) return pending('原词对或其来源已不在当前候选中', 'candidate_gone');
  return { status: 'applicable', reason: finding.candidates_truncated ? '展示来源不完整；具体词对身份与当前依据一致，提交时由服务端复核' : '位置与当前官方候选依据一致',
    code: finding.candidates_truncated ? 'candidate_partial_visible' : 'position_basis_match', span,
    resolution: { mention_id: finding.id, choice: 'official_pair', candidate_id: candidate.candidate_id } };
}

/**
 * @param {readonly Choice[]} choices
 * @param {Draft} draft
 * @param {Snapshot | null | undefined} fresh
 * @param {readonly Choice[]} [importedChoices]
 * @returns {Array<ReturnType<typeof reconcileChoice>>}
 */
export function reconcileChoices(choices, draft, fresh, importedChoices = []) {
  const results = choices.map(c => reconcileChoice(c, draft, fresh, importedChoices.includes(c)));
  const counts = new Map();
  for (const result of results) if (result.span) counts.set(mentionId(result.span), (counts.get(mentionId(result.span)) ?? 0) + 1);
  return results.map(result => result.span && counts.get(mentionId(result.span)) > 1
    ? { ...result, status: /** @type {const} */ ('pending'), reason: '多份历史选择汇聚到同一位置，请移除冲突记录后重新选择', code: 'duplicate_position', resolution: null } : result);
}

/** @param {{ source: string }} snapshot @param {Span} span @returns {string | null} */
function positionalSourceRegion(snapshot, span) {
  const ranges = [];
  const chars = Array.from(snapshot.source);
  let start = 0;
  for (let i = 0; i < chars.length; i++) {
    const decimal = chars[i] === '.' && /[0-9]/u.test(chars[i - 1] ?? '') && /[0-9]/u.test(chars[i + 1] ?? '');
    if (!decimal && /[。．.！？!?\n]/u.test(chars[i])) {
      const region = chars.slice(start, i + 1).join('');
      if (/[^。．.！？!?\n\s]/u.test(region)) ranges.push({ start, end: i + 1, text: region });
      start = i + 1;
    }
  }
  if (start < chars.length) ranges.push({ start, end: chars.length, text: chars.slice(start).join('') });
  return ranges.find(r => r.start <= span.start && r.end >= span.end)?.text ?? null;
}

/** @param {Snapshot} previous @param {Span} beforeSpan @param {Snapshot} current @param {Span} span @returns {boolean} */
function comparableScope(previous, beforeSpan, current, span) {
  if (previous.alignments === null && current.alignments === null) {
    const before = positionalSourceRegion(previous, beforeSpan);
    return before !== null && before === positionalSourceRegion(current, span);
  }
  return scopeOf(previous.alignments, beforeSpan) === scopeOf(current.alignments, span);
}

/** @param {Snapshot} snapshot @param {Finding} finding @returns {{ descriptor: string | null, candidate: Candidate | null }} */
function submittedDecision(snapshot, finding) {
  if (!Array.isArray(snapshot.resolutions)) return { descriptor: null, candidate: null };
  const item = snapshot.resolutions.find(r => r.mention_id === finding.id);
  if (!item) return { descriptor: 'automatic', candidate: null };
  return {
    descriptor: JSON.stringify([item.choice, item.candidate_id ?? null]),
    candidate: item.choice === 'official_pair' ? finding.candidates.find(c => c.candidate_id === item.candidate_id) ?? null : null,
  };
}

/**
 * @typedef {{
 *   label: string,
 *   mention: { text: string, start: number, historical: boolean },
 *   reason: string,
 *   code: string,
 * }} ComparisonEntry
 * @param {Snapshot | null | undefined} previous
 * @param {Snapshot} current
 * @returns {{ new: ComparisonEntry[], resolved: ComparisonEntry[], pending: ComparisonEntry[], incomparable: ComparisonEntry[] }}
 */
export function compareReports(previous, current) {
  /** @type {{ new: ComparisonEntry[], resolved: ComparisonEntry[], pending: ComparisonEntry[], incomparable: ComparisonEntry[] }} */
  const result = { new: [], resolved: [], pending: [], incomparable: [] };
  if (!previous) return result;
  const oldFindings = previous.report.findings;
  const newFindings = current.report.findings;
  const compatible = previous.trusted && current.trusted && previous.direction === current.direction
    && sameBasis(basisOf(previous.report), basisOf(current.report)) && !previous.report.truncated && !current.report.truncated;
  const seen = new Set();
  for (const before of oldFindings) {
    const span = recoverSpan(previous.source, before.source_span, current.source);
    const after = span ? newFindings.find(f => f.id === mentionId(span) && f.rule_id === before.rule_id) : undefined;
    const scopesMatch = !!span && comparableScope(previous, before.source_span, current, span);
    const oldDecision = submittedDecision(previous, before);
    const newDecision = after ? submittedDecision(current, after) : { descriptor: null, candidate: null };
    const decisionsMatch = oldDecision.descriptor !== null && oldDecision.descriptor === newDecision.descriptor;
    const sameExplicitCandidate = decisionsMatch && !!oldDecision.candidate && !!newDecision.candidate
      && oldDecision.candidate.candidate_id === newDecision.candidate.candidate_id
      && oldDecision.candidate.zh === newDecision.candidate.zh && oldDecision.candidate.en === newDecision.candidate.en
      && oldDecision.candidate.category === newDecision.candidate.category;
    if (after) seen.add(after.id);
    const mention = { text: before.source_span.text, start: (span ?? before.source_span).start, historical: !span };
    const label = `${before.source_span.text}（${span ? '原文' : '历史原文'} ${(span ?? before.source_span).start + 1}）`;
    if (!compatible || !after || !scopesMatch || !decisionsMatch
      || ((before.candidates_truncated || after.candidates_truncated) && !sameExplicitCandidate)
      || before.verdict === 'not_evaluated' || after.verdict === 'not_evaluated') {
      result.incomparable.push({ label, mention, reason: !previous.trusted ? '导入的历史报告未经本次验证'
        : !decisionsMatch ? '前后选择不同或选择记录未知，不能视为同一约束已解决' : '位置、依据、覆盖或对应范围不可比；消失不代表解决',
        code: !previous.trusted ? 'imported_history_unverified' : !decisionsMatch ? 'decision_changed_or_unknown' : 'scope_position_incomparable' });
    } else if (['needs_review', 'confirmed_conflict'].includes(before.verdict) && after.verdict === 'verified_constraint') {
      result.resolved.push({ label, mention, reason: '同一可比位置的新检查确认术语约束已满足，未评估句意', code: 'resolved_same_constraint' });
    } else if (['needs_review', 'confirmed_conflict'].includes(after.verdict)) {
      result.pending.push({ label, mention, reason: '本次仍需人工核对', code: 'still_needs_review' });
    }
  }
  for (const finding of newFindings) {
    if (!seen.has(finding.id)) result.new.push({ label: `${finding.source_span.text}（原文 ${finding.source_span.start + 1}）`,
      mention: { text: finding.source_span.text, start: finding.source_span.start, historical: false },
      reason: '本次发现；没有可比的旧位置', code: 'new_finding' });
  }
  return result;
}
