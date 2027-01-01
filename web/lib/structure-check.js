// @ts-check
// structure-check-v1 (Core ADR 0022, `POST /v1/structure-checks`): the wire rules the Web BFF enforces, and the pure Layer 1 helpers
// the workbench uses: request batching, whole-text placement of findings and the rule by which a Layer 1 finding takes precedence
// over a semantic (Layer 2) issue that describes the same break. Browser-safe; every length is in Unicode scalars, as Core counts.
// Nothing here is stored: structure findings never enter a manuscript file (ADR 0022 "Deterministic and stateless").
import {
  isUnique,
  matches,
  matchesSpan,
  scalarCount,
  schemaKeys,
  z,
  zCount,
  zRequestId,
  zScalarString,
  zSegmentId,
  zSpan,
} from './wire-schema.js';

export const CAPABILITY_STRUCTURE_CHECK = 'structure-check-v1';
export const STRUCTURE_CHECK_VERSION = 'structure-check-v1';
/** Every rule_id Core can return, in Core's order (findings are sorted by rule, then by offset). */
export const STRUCTURE_RULES = Object.freeze(/** @type {const} */ ([
  'empty_target', 'paragraph_count_mismatch', 'line_count_mismatch', 'placeholder_missing', 'placeholder_unexpected',
  'tag_unbalanced', 'number_missing', 'number_unexpected',
]));
/** The checks a response lists as run. */
export const STRUCTURE_CHECKS = Object.freeze(/** @type {const} */ (['empty_target', 'numbers', 'placeholders', 'paragraphs']));
export const STRUCTURE_LIMITS = Object.freeze({
  segments: 64,
  side: 2000,
  total: 20_000,
  findings: 16,
  // Core's body limit is 64 KiB; a client batch stays under 60 KiB so the BFF's own 64 KiB cap is never the one that answers.
  batchBytes: 61_440,
  requestBytes: 65_536,
  // 1,024 findings measured 124 KB (ADR 0022); every other endpoint keeps the 64 KiB upstream bound.
  responseBytes: 262_144,
});

const REQUEST_SEGMENT_SCHEMA = z.strictObject({
  segment_id: z.optional(z.nullable(zSegmentId)),
  source: zScalarString(STRUCTURE_LIMITS.side),
  target: zScalarString(STRUCTURE_LIMITS.side),
});

const REQUEST_SCHEMA = z.strictObject({
  check_version: z.literal(STRUCTURE_CHECK_VERSION),
  segments: z.array(REQUEST_SEGMENT_SCHEMA).check(z.minLength(1), z.maxLength(STRUCTURE_LIMITS.segments)),
}).check(z.refine((body) => {
  const ids = new Set();
  let total = 0;
  for (const segment of body.segments) {
    total += scalarCount(segment.source) + scalarCount(segment.target);
    if (segment.segment_id != null) {
      if (ids.has(segment.segment_id)) return false;
      ids.add(segment.segment_id);
    }
  }
  return total <= STRUCTURE_LIMITS.total;
}));

const LAYOUT_SCHEMA = z.strictObject({
  source_paragraphs: zCount,
  target_paragraphs: zCount,
  source_lines: zCount,
  target_lines: zCount,
});

const FINDING_SCHEMA = z.strictObject({
  rule_id: z.enum(STRUCTURE_RULES),
  source_span: z.nullable(zSpan),
  target_span: z.nullable(zSpan),
});

const SEGMENT_RESULT_SCHEMA = z.strictObject({
  index: zCount,
  segment_id: z.nullable(z.string()),
  findings: z.array(FINDING_SCHEMA).check(z.maxLength(STRUCTURE_LIMITS.findings)),
  omitted_findings: zCount,
  layout: LAYOUT_SCHEMA,
});

export const STRUCTURE_CHECK_SCHEMA = z.strictObject({
  request_id: zRequestId,
  check_version: z.literal(STRUCTURE_CHECK_VERSION),
  checks: z.array(z.enum(STRUCTURE_CHECKS)).check(z.refine(isUnique)),
  segments: z.array(SEGMENT_RESULT_SCHEMA),
});

/** Every wire object's key set, named as Core's OpenAPI names it; the contract suite compares them with the pinned Core. */
export const STRUCTURE_WIRE_KEYS = Object.freeze({
  StructureCheckRequestBody: schemaKeys(REQUEST_SCHEMA),
  StructureCheckSegmentBody: schemaKeys(REQUEST_SEGMENT_SCHEMA),
  StructureCheckResponseBody: schemaKeys(STRUCTURE_CHECK_SCHEMA),
  StructureSegmentResultBody: schemaKeys(SEGMENT_RESULT_SCHEMA),
  StructureFindingBody: schemaKeys(FINDING_SCHEMA),
  StructureLayoutBody: schemaKeys(LAYOUT_SCHEMA),
  StructureSpanBody: schemaKeys(zSpan),
});

/**
 * A request the BFF forwards: exactly `check_version` and `segments`; 1 to 64 segments of `source`, `target` and an optional
 * `segment_id` (unique, `^[A-Za-z0-9._:-]{1,128}$`, or null); each side at most 2,000 scalars and 20,000 across the request, with
 * no isolated surrogate. Core gives the same answers (400 or 422); the BFF refuses first so no malformed request costs quota.
 * @param {unknown} value
 * @returns {boolean}
 */
export function validStructureCheckRequest(value) {
  return matches(REQUEST_SCHEMA, value);
}

/**
 * The response of Core for `input`, strictly: the four top-level keys, the checks it ran (known names, no repeats), and one segment
 * per request segment in request order with its index, its echoed segment_id (or null), at most 16 findings of a known rule whose
 * spans are the exact text of the submitted side, `omitted_findings` and the four layout counts.
 * @param {unknown} body
 * @param {{segments: Array<{source: string, target: string, segment_id?: string | null}>}} input
 * @returns {boolean}
 */
export function validStructureCheckResponse(body, input) {
  if (!matches(STRUCTURE_CHECK_SCHEMA, body)) return false;
  const parsed = /** @type {any} */ (body);
  if (parsed.segments.length !== input.segments.length) return false;
  return parsed.segments.every((/** @type {any} */ segment, /** @type {number} */ index) => {
    const sent = input.segments[index];
    if (segment.index !== index || segment.segment_id !== (sent.segment_id ?? null)) return false;
    const source = Array.from(sent.source);
    const target = Array.from(sent.target);
    return segment.findings.every((/** @type {any} */ finding) => matchesSpan(finding.source_span, source)
      && matchesSpan(finding.target_span, target));
  });
}

/**
 * Request bodies for paired segments, in order: each batch holds at most 64 segments and 20,000 scalars, and its JSON stays under
 * `maxBytes` UTF-8 bytes (Chinese text at the scalar limits is larger than Core's 64 KiB body limit, so bytes decide as well). A
 * segment with a side over 2,000 scalars, or alone over the byte cap, cannot be sent and is returned in `skipped`.
 * @param {Array<{id: string, source: string, target: string}>} items
 * @param {number} [maxBytes]
 * @returns {{batches: Array<{check_version: string, segments: Array<{segment_id: string, source: string, target: string}>}>, skipped: string[]}}
 */
export function structureCheckBatches(items, maxBytes = STRUCTURE_LIMITS.batchBytes) {
  return reviewBatches(items, { check_version: STRUCTURE_CHECK_VERSION }, STRUCTURE_LIMITS, maxBytes);
}

/**
 * Both deterministic checks send a JSON object with one segments array.
 * Only the commas and encoded segment objects change its empty byte count.
 * @template {object} T
 * @param {Array<{id: string, source: string, target: string}>} items
 * @param {T} header
 * @param {{segments: number, side: number, total: number}} limits
 * @param {number} maxBytes
 */
export function reviewBatches(items, header, limits, maxBytes) {
  const encoder = new TextEncoder();
  const budget = maxBytes - encoder.encode(JSON.stringify({ ...header, segments: [] })).length;
  /** @type {string[]} */
  const skipped = [];
  /** @type {Array<{segment_id: string, source: string, target: string}>} */
  let current = [];
  /** @type {Array<T & {segments: typeof current}>} */
  const batches = [];
  let scalars = 0;
  let bytes = 0;
  for (const item of items) {
    const segment = { segment_id: item.id, source: item.source, target: item.target };
    const source = scalarCount(item.source);
    const target = scalarCount(item.target);
    const size = encoder.encode(JSON.stringify(segment)).length;
    if (source > limits.side || target > limits.side || source + target > limits.total || size > budget) {
      skipped.push(item.id);
      continue;
    }
    if (!current.length || current.length === limits.segments || scalars + source + target > limits.total || bytes + 1 + size > budget) {
      current = [];
      batches.push({ ...header, segments: current });
      scalars = 0;
      bytes = 0;
    }
    bytes += (current.length ? 1 : 0) + size;
    scalars += source + target;
    current.push(segment);
  }
  return { batches, skipped };
}

/**
 * The semantic categories a structure rule can restate, and the side on which their spans must meet. `empty_target` restates an
 * omission anywhere in its segment; layout counts and unbalanced tags restate no semantic category.
 */
const PRECEDENCE = Object.freeze({
  empty_target: { categories: ['omission'], side: null },
  number_missing: { categories: ['quantity_change', 'omission'], side: 'source' },
  number_unexpected: { categories: ['quantity_change', 'unsupported_addition'], side: 'target' },
  placeholder_missing: { categories: ['omission'], side: 'source' },
  placeholder_unexpected: { categories: ['unsupported_addition'], side: 'target' },
});

/** @param {{start: number, end: number} | null | undefined} a @param {{start: number, end: number} | null | undefined} b */
const meet = (a, b) => !!a && !!b && a.start < b.end && b.start < a.end;

/**
 * Whether a structure finding of the same segment describes the break of a semantic issue, so the Layer 1 finding is shown and the
 * issue is not shown again (ADR 0022 "Layer 1 wins an overlap"). Both carry whole-text spans. Same segment and a category the rule
 * restates are required; except for `empty_target`, the spans must also overlap on the rule's side.
 * @param {{category: string, source_span: {start: number, end: number} | null, target_span: {start: number, end: number} | null}} issue
 * @param {{rule_id: string, source_span: {start: number, end: number} | null, target_span: {start: number, end: number} | null}} finding
 * @returns {boolean}
 */
export function structureFindingCovers(issue, finding) {
  const rule = /** @type {Record<string, {categories: string[], side: 'source' | 'target' | null}>} */ (PRECEDENCE)[finding.rule_id];
  if (!rule || !rule.categories.includes(issue.category)) return false;
  if (rule.side === null) return true;
  return rule.side === 'source' ? meet(finding.source_span, issue.source_span) : meet(finding.target_span, issue.target_span);
}
