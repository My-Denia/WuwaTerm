// @ts-check
// targeted-review-v1 (`POST /v1/reviews/targets`) and targeted-repair-v1 (`POST /v1/reviews/repair-preview`),
// Core ADR 0024 stages 2-5. Pure and browser-safe: the BFF validates and projects responses with it and the
// workbench reuses the same constants and batching rules. Every length is in Unicode scalars, as Core counts.
// Nothing here is persisted: targeted scan results and repair previews stay in page memory only.
import { revisionOf } from './review-report.js';
import { reviewBatches, STRUCTURE_RULES } from './structure-check.js';
import {
  isUnique,
  matches,
  matchesSpan,
  scalarCount,
  schemaKeys,
  z,
  zCount,
  zHex64,
  zRequestId,
  zScalarString,
  zSegmentId,
} from './wire-schema.js';

export const CAPABILITY_TARGETED_REVIEW = 'targeted-review-v1';
export const CAPABILITY_TARGETED_REPAIR = 'targeted-repair-v1';
export const TARGETED_REVIEW_VERSION = 'targeted-review-v1';
export const TARGETED_REPAIR_VERSION = 'targeted-repair-v1';

/** Every target reason Core can report, most urgent first (priority = 1 + index). */
export const TARGETED_REVIEW_REASONS = Object.freeze(/** @type {const} */ ([
  'structure',
  'numeric_attribution',
  'negation_polarity',
  'term_ambiguity',
  'extreme_length_ratio',
]));

/** Valid term_effect values on repair-preview responses (matches Core SemanticTermEffect). */
export const REPAIR_TERM_EFFECTS = Object.freeze(/** @type {const} */ ([
  'none',
  'alters_official_match',
  'introduces_official_form',
  'not_checked',
]));

/** Term effects that do not break a verified official term (Core _SAFE_TERM_EFFECTS). */
export const SAFE_REPAIR_TERM_EFFECTS = Object.freeze(/** @type {const} */ ([
  'none',
  'introduces_official_form',
]));

export const TARGETED_REVIEW_LIMITS = Object.freeze({
  segments: 64,
  side: 2000,
  total: 20_000,
  // Core's body limit is 64 KiB; client batches stay under 60 KiB so UTF-8 expansion never trips the cap.
  batchBytes: 61_440,
  requestBytes: 65_536,
  responseBytes: 65_536,
});

export const TARGETED_REPAIR_LIMITS = Object.freeze({
  side: 2000,
  span: 200,
  replacement: 240,
  requestBytes: 32_768,
  responseBytes: 65_536,
});

const REVIEW_SEGMENT_SCHEMA = z.strictObject({
  segment_id: z.optional(z.nullable(zSegmentId)),
  source: zScalarString(TARGETED_REVIEW_LIMITS.side),
  target: zScalarString(TARGETED_REVIEW_LIMITS.side),
});

const REVIEW_REQUEST_SCHEMA = z.strictObject({
  targets_version: z.literal(TARGETED_REVIEW_VERSION),
  direction: z.enum(['en', 'zh']),
  segments: z.array(REVIEW_SEGMENT_SCHEMA).check(z.minLength(1), z.maxLength(TARGETED_REVIEW_LIMITS.segments)),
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
  return total <= TARGETED_REVIEW_LIMITS.total;
}));

const REVIEW_TARGET_SCHEMA = z.strictObject({
  index: zCount,
  segment_id: z.nullable(z.string()),
  priority: z.int(),
  reasons: z.array(z.enum(TARGETED_REVIEW_REASONS)).check(z.minLength(1), z.refine(isUnique)),
});

export const TARGETED_REVIEW_SCHEMA = z.strictObject({
  request_id: zRequestId,
  targets_version: z.literal(TARGETED_REVIEW_VERSION),
  reasons: z.array(z.enum(TARGETED_REVIEW_REASONS)).check(z.minLength(1), z.refine(isUnique)),
  segments_checked: zCount,
  targets: z.array(REVIEW_TARGET_SCHEMA),
});

const REPAIR_SPAN_SCHEMA = z.strictObject({
  start: zCount,
  end: zCount,
  text: zScalarString(TARGETED_REPAIR_LIMITS.span),
});

const REPAIR_EDIT_SCHEMA = z.strictObject({
  target_span: REPAIR_SPAN_SCHEMA,
  replacement: zScalarString(TARGETED_REPAIR_LIMITS.replacement),
});

const REPAIR_REQUEST_SCHEMA = z.strictObject({
  repair_version: z.literal(TARGETED_REPAIR_VERSION),
  segment_id: z.optional(z.nullable(zSegmentId)),
  source: zScalarString(TARGETED_REPAIR_LIMITS.side),
  target: zScalarString(TARGETED_REPAIR_LIMITS.side),
  direction: z.enum(['en', 'zh']),
  edit: REPAIR_EDIT_SCHEMA,
}).check(z.refine((body) => {
  const targetChars = Array.from(body.target);
  const { target_span: span, replacement } = body.edit;
  return matchesSpan(span, targetChars, { allowEmpty: true, maxLen: TARGETED_REPAIR_LIMITS.span })
    && targetChars.length - (span.end - span.start) + scalarCount(replacement) <= TARGETED_REPAIR_LIMITS.side;
}));

const STRUCTURE_DELTA_SCHEMA = z.strictObject({
  resolved_rules: z.array(z.enum(STRUCTURE_RULES)).check(z.refine(isUnique)),
  introduced_rules: z.array(z.enum(STRUCTURE_RULES)).check(z.refine(isUnique)),
});

export const TARGETED_REPAIR_SCHEMA = z.strictObject({
  request_id: zRequestId,
  repair_version: z.literal(TARGETED_REPAIR_VERSION),
  segment_id: z.nullable(z.string()),
  repaired_target: z.string(),
  target_revision_before: zHex64,
  target_revision_after: zHex64,
  term_effect: z.enum(REPAIR_TERM_EFFECTS),
  structure_delta: STRUCTURE_DELTA_SCHEMA,
  attribution_cleared: z.boolean(),
  safe_to_apply: z.boolean(),
});

/** Every wire object's key set, named as Core's OpenAPI names it; the contract suite checks parity. */
export const TARGETED_WIRE_KEYS = Object.freeze({
  TargetedReviewRequestBody: schemaKeys(REVIEW_REQUEST_SCHEMA),
  TargetedReviewSegmentBody: schemaKeys(REVIEW_SEGMENT_SCHEMA),
  TargetedReviewResponseBody: schemaKeys(TARGETED_REVIEW_SCHEMA),
  TargetedReviewTargetBody: schemaKeys(REVIEW_TARGET_SCHEMA),
  TargetedRepairPreviewRequestBody: schemaKeys(REPAIR_REQUEST_SCHEMA),
  TargetedRepairEditBody: schemaKeys(REPAIR_EDIT_SCHEMA),
  TargetedRepairSpanBody: schemaKeys(REPAIR_SPAN_SCHEMA),
  TargetedRepairPreviewResponseBody: schemaKeys(TARGETED_REPAIR_SCHEMA),
  TargetedRepairStructureDeltaBody: schemaKeys(STRUCTURE_DELTA_SCHEMA),
});

/**
 * Compute the exact repaired target string Core produces for a validated edit.
 * @param {string} target
 * @param {{target_span: {start: number, end: number}, replacement: string}} edit
 * @returns {string}
 */
export function expectedRepairedTarget(target, edit) {
  const chars = Array.from(target);
  return chars.slice(0, edit.target_span.start).join('')
    + edit.replacement
    + chars.slice(edit.target_span.end).join('');
}

/**
 * Validate a `POST /v1/reviews/targets` request body strictly before admitting or forwarding.
 * @param {unknown} value
 * @returns {boolean}
 */
export function validTargetedReviewRequest(value) {
  return matches(REVIEW_REQUEST_SCHEMA, value);
}

/**
 * Validate Core's `POST /v1/reviews/targets` response against the submitted request.
 * @param {unknown} body
 * @param {{segments: Array<{source: string, target: string, segment_id?: string | null}>}} input
 * @returns {boolean}
 */
export function validTargetedReviewResponse(body, input) {
  if (!matches(TARGETED_REVIEW_SCHEMA, body)) return false;
  const parsed = /** @type {any} */ (body);
  if (parsed.segments_checked !== input.segments.length || parsed.targets.length > input.segments.length) return false;
  const seen = new Set();
  let prevPriority = 0;
  let prevIndex = -1;
  for (const target of parsed.targets) {
    if (target.index >= input.segments.length || seen.has(target.index)) return false;
    seen.add(target.index);
    const sent = input.segments[target.index];
    if (target.segment_id !== (sent.segment_id ?? null)) return false;
    if (!target.reasons.every((/** @type {string} */ reason) => parsed.reasons.includes(reason))) return false;
    const expectedPriority = 1 + parsed.reasons.indexOf(target.reasons[0]);
    if (target.priority !== expectedPriority) return false;
    if (target.priority < prevPriority || (target.priority === prevPriority && target.index <= prevIndex)) return false;
    prevPriority = target.priority;
    prevIndex = target.index;
  }
  return true;
}

/**
 * Batch paired segments for `POST /v1/reviews/targets`, obeying 64 segments, 20,000 scalars and `maxBytes` UTF-8 bytes.
 * @param {Array<{id: string, source: string, target: string}>} items
 * @param {'en' | 'zh'} direction
 * @param {number} [maxBytes]
 * @returns {{
 *   batches: Array<{targets_version: 'targeted-review-v1', direction: 'en' | 'zh', segments: Array<{segment_id: string, source: string, target: string}>}>,
 *   skipped: string[],
 * }}
 */
export function targetedReviewBatches(items, direction, maxBytes = TARGETED_REVIEW_LIMITS.batchBytes) {
  return reviewBatches(items, /** @type {const} */ ({ targets_version: TARGETED_REVIEW_VERSION, direction }), TARGETED_REVIEW_LIMITS, maxBytes);
}

/**
 * Validate a `POST /v1/reviews/repair-preview` request body strictly before admitting or forwarding.
 * @param {unknown} value
 * @returns {boolean}
 */
export function validTargetedRepairRequest(value) {
  return matches(REPAIR_REQUEST_SCHEMA, value);
}

/**
 * Validate Core's `POST /v1/reviews/repair-preview` response structurally against the submitted request.
 * Revision hashes are checked separately by `verifyTargetedRepairIdentity`.
 * @param {unknown} body
 * @param {{segment_id?: string | null, target: string, edit: {target_span: {start: number, end: number}, replacement: string}}} input
 * @returns {boolean}
 */
export function validTargetedRepairResponse(body, input) {
  if (!matches(TARGETED_REPAIR_SCHEMA, body)) return false;
  const parsed = /** @type {any} */ (body);
  if (parsed.segment_id !== (input.segment_id ?? null)) return false;
  if (parsed.repaired_target !== expectedRepairedTarget(input.target, input.edit)) return false;
  const expectedSafe = parsed.structure_delta.introduced_rules.length === 0
    && /** @type {readonly string[]} */ (SAFE_REPAIR_TERM_EFFECTS).includes(parsed.term_effect);
  return parsed.safe_to_apply === expectedSafe;
}

/**
 * Verify that `target_revision_before` and `target_revision_after` match the SHA-256 of the submitted and repaired target.
 * @param {{target_revision_before: string, target_revision_after: string, repaired_target: string}} body
 * @param {{target: string}} input
 * @returns {Promise<boolean>}
 */
export async function verifyTargetedRepairIdentity(body, input) {
  const [before, after] = await Promise.all([revisionOf(input.target), revisionOf(body.repaired_target)]);
  return body.target_revision_before === before && body.target_revision_after === after;
}
