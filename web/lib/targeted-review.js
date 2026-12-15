// @ts-check
// targeted-review-v1 (`POST /v1/reviews/targets`) and targeted-repair-v1 (`POST /v1/reviews/repair-preview`),
// Core ADR 0024 stages 2-5. Pure and browser-safe: the BFF validates and projects responses with it and the
// workbench reuses the same constants and batching rules. Every length is in Unicode scalars, as Core counts.
// Nothing here is persisted: targeted scan results and repair previews stay in page memory only.
import { revisionOf } from './review-report.js';
import { STRUCTURE_RULES } from './structure-check.js';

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

/** Every wire object's key set, named as Core's OpenAPI names it; the contract suite checks parity. */
export const TARGETED_WIRE_KEYS = Object.freeze({
  TargetedReviewRequestBody: Object.freeze(['targets_version', 'direction', 'segments']),
  TargetedReviewSegmentBody: Object.freeze(['segment_id', 'source', 'target']),
  TargetedReviewResponseBody: Object.freeze(['request_id', 'targets_version', 'reasons', 'segments_checked', 'targets']),
  TargetedReviewTargetBody: Object.freeze(['index', 'segment_id', 'priority', 'reasons']),
  TargetedRepairPreviewRequestBody: Object.freeze(['repair_version', 'segment_id', 'source', 'target', 'direction', 'edit']),
  TargetedRepairEditBody: Object.freeze(['target_span', 'replacement']),
  TargetedRepairSpanBody: Object.freeze(['start', 'end', 'text']),
  TargetedRepairPreviewResponseBody: Object.freeze([
    'request_id',
    'repair_version',
    'segment_id',
    'repaired_target',
    'target_revision_before',
    'target_revision_after',
    'term_effect',
    'structure_delta',
    'attribution_cleared',
    'safe_to_apply',
  ]),
  TargetedRepairStructureDeltaBody: Object.freeze(['resolved_rules', 'introduced_rules']),
});

const K = TARGETED_WIRE_KEYS;
const SEGMENT_ID = /^[A-Za-z0-9._:-]{1,128}$/u;
const HEX64 = /^[0-9a-f]{64}$/u;
const ISOLATED_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u;
const CONTROL = /[\u0000-\u001f\u007f]/u;

/** @param {unknown} x @returns {x is Record<string, any>} */
const plain = x => !!x && typeof x === 'object' && !Array.isArray(x);
/** @param {Record<string, unknown>} x @param {readonly string[]} keys */
const exactKeys = (x, keys) => Object.keys(x).length === keys.length && keys.every(k => Object.hasOwn(x, k));
/** @param {unknown} x @returns {x is number} */
const count = x => Number.isSafeInteger(x) && /** @type {number} */ (x) >= 0;
/** @param {unknown} x @returns {x is string} */
const scalarString = x => typeof x === 'string' && !ISOLATED_SURROGATE.test(x);
/** @param {string} text */
const scalarCount = text => Array.from(text).length;
/** @param {unknown} x @returns {x is string} */
const validRequestId = x => typeof x === 'string' && x.trim().length > 0 && x.length <= 256 && !ISOLATED_SURROGATE.test(x) && !CONTROL.test(x);
/** @param {unknown} x @returns {boolean} */
const validOptionalSegmentId = x => x === undefined || x === null || (typeof x === 'string' && SEGMENT_ID.test(x));
/** @param {readonly string[]} list @param {unknown} value */
const includesStr = (list, value) => typeof value === 'string' && list.includes(value);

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
  if (!plain(value) || !exactKeys(value, K.TargetedReviewRequestBody)) return false;
  if (value.targets_version !== TARGETED_REVIEW_VERSION) return false;
  if (value.direction !== 'en' && value.direction !== 'zh') return false;
  const segments = value.segments;
  if (!Array.isArray(segments) || segments.length < 1 || segments.length > TARGETED_REVIEW_LIMITS.segments) return false;
  const ids = new Set();
  let total = 0;
  for (const segment of segments) {
    if (!plain(segment)) return false;
    const keys = Object.hasOwn(segment, 'segment_id') ? K.TargetedReviewSegmentBody : ['source', 'target'];
    if (!exactKeys(segment, keys)) return false;
    for (const side of [segment.source, segment.target]) {
      if (!scalarString(side)) return false;
      const length = scalarCount(side);
      if (length > TARGETED_REVIEW_LIMITS.side) return false;
      total += length;
    }
    const id = segment.segment_id;
    if (id !== undefined && id !== null) {
      if (typeof id !== 'string' || !SEGMENT_ID.test(id) || ids.has(id)) return false;
      ids.add(id);
    }
  }
  return total <= TARGETED_REVIEW_LIMITS.total;
}

/**
 * Validate Core's `POST /v1/reviews/targets` response against the submitted request.
 * @param {unknown} body
 * @param {{segments: Array<{source: string, target: string, segment_id?: string | null}>}} input
 * @returns {boolean}
 */
export function validTargetedReviewResponse(body, input) {
  if (!plain(body) || !exactKeys(body, K.TargetedReviewResponseBody)) return false;
  if (!validRequestId(body.request_id) || body.targets_version !== TARGETED_REVIEW_VERSION) return false;
  if (!Array.isArray(body.reasons) || body.reasons.length === 0 || new Set(body.reasons).size !== body.reasons.length
    || !body.reasons.every(reason => includesStr(TARGETED_REVIEW_REASONS, reason))) return false;
  if (body.segments_checked !== input.segments.length) return false;
  if (!Array.isArray(body.targets) || body.targets.length > input.segments.length) return false;
  const seen = new Set();
  let prevPriority = 0;
  let prevIndex = -1;
  for (const target of body.targets) {
    if (!plain(target) || !exactKeys(target, K.TargetedReviewTargetBody)) return false;
    if (!count(target.index) || target.index >= input.segments.length || seen.has(target.index)) return false;
    seen.add(target.index);
    const sent = input.segments[target.index];
    if (target.segment_id !== (sent.segment_id ?? null)) return false;
    if (!Array.isArray(target.reasons) || target.reasons.length === 0
      || new Set(target.reasons).size !== target.reasons.length
      || !target.reasons.every(reason => body.reasons.includes(reason))) return false;
    const expectedPriority = 1 + body.reasons.indexOf(target.reasons[0]);
    if (!Number.isSafeInteger(target.priority) || target.priority !== expectedPriority) return false;
    if (target.priority < prevPriority || (target.priority === prevPriority && target.index <= prevIndex)) return false;
    prevPriority = target.priority;
    prevIndex = target.index;
  }
  return true;
}

/**
 * Rebuild a validated `POST /v1/reviews/targets` response from whitelisted keys only.
 * @param {Record<string, any>} body
 */
export function projectTargetedReviewResponse(body) {
  return {
    request_id: body.request_id,
    targets_version: body.targets_version,
    reasons: [...body.reasons],
    segments_checked: body.segments_checked,
    targets: body.targets.map((/** @type {Record<string, any>} */ target) => ({
      index: target.index,
      segment_id: target.segment_id,
      priority: target.priority,
      reasons: [...target.reasons],
    })),
  };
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
  const encoder = new TextEncoder();
  /** @param {Array<{segment_id: string, source: string, target: string}>} segments */
  const bytes = segments => encoder.encode(JSON.stringify({ targets_version: TARGETED_REVIEW_VERSION, direction, segments })).length;
  /** @type {Array<{targets_version: 'targeted-review-v1', direction: 'en' | 'zh', segments: Array<{segment_id: string, source: string, target: string}>}>} */
  const batches = [];
  /** @type {string[]} */
  const skipped = [];
  /** @type {Array<{segment_id: string, source: string, target: string}>} */
  let current = [];
  let scalars = 0;
  const flush = () => {
    if (current.length) batches.push({ targets_version: TARGETED_REVIEW_VERSION, direction, segments: current });
    current = [];
    scalars = 0;
  };
  for (const item of items) {
    const segment = { segment_id: item.id, source: item.source, target: item.target };
    const sourceLen = scalarCount(item.source);
    const targetLen = scalarCount(item.target);
    const length = sourceLen + targetLen;
    if (sourceLen > TARGETED_REVIEW_LIMITS.side || targetLen > TARGETED_REVIEW_LIMITS.side || bytes([segment]) > maxBytes) {
      skipped.push(item.id);
      continue;
    }
    if (current.length >= TARGETED_REVIEW_LIMITS.segments || scalars + length > TARGETED_REVIEW_LIMITS.total || bytes([...current, segment]) > maxBytes) {
      flush();
    }
    current.push(segment);
    scalars += length;
  }
  flush();
  return { batches, skipped };
}

/**
 * Validate a `POST /v1/reviews/repair-preview` request body strictly before admitting or forwarding.
 * @param {unknown} value
 * @returns {boolean}
 */
export function validTargetedRepairRequest(value) {
  if (!plain(value)) return false;
  const keys = Object.hasOwn(value, 'segment_id')
    ? K.TargetedRepairPreviewRequestBody
    : ['repair_version', 'source', 'target', 'direction', 'edit'];
  if (!exactKeys(value, keys)) return false;
  if (value.repair_version !== TARGETED_REPAIR_VERSION) return false;
  if (!validOptionalSegmentId(value.segment_id)) return false;
  if (value.direction !== 'en' && value.direction !== 'zh') return false;
  if (!scalarString(value.source) || !scalarString(value.target)) return false;
  const sourceLen = scalarCount(value.source);
  const targetChars = Array.from(value.target);
  if (sourceLen > TARGETED_REPAIR_LIMITS.side || targetChars.length > TARGETED_REPAIR_LIMITS.side) return false;
  const edit = value.edit;
  if (!plain(edit) || !exactKeys(edit, K.TargetedRepairEditBody)) return false;
  if (!scalarString(edit.replacement)) return false;
  const replacementLen = scalarCount(edit.replacement);
  if (replacementLen > TARGETED_REPAIR_LIMITS.replacement) return false;
  const span = edit.target_span;
  if (!plain(span) || !exactKeys(span, K.TargetedRepairSpanBody)) return false;
  if (!count(span.start) || !count(span.end) || span.start > span.end || span.end > targetChars.length) return false;
  if (span.end - span.start > TARGETED_REPAIR_LIMITS.span) return false;
  if (!scalarString(span.text) || targetChars.slice(span.start, span.end).join('') !== span.text) return false;
  return targetChars.length - (span.end - span.start) + replacementLen <= TARGETED_REPAIR_LIMITS.side;
}

/**
 * Validate Core's `POST /v1/reviews/repair-preview` response structurally against the submitted request.
 * Revision hashes are checked separately by `verifyTargetedRepairIdentity`.
 * @param {unknown} body
 * @param {{segment_id?: string | null, target: string, edit: {target_span: {start: number, end: number}, replacement: string}}} input
 * @returns {boolean}
 */
export function validTargetedRepairResponse(body, input) {
  if (!plain(body) || !exactKeys(body, K.TargetedRepairPreviewResponseBody)) return false;
  if (!validRequestId(body.request_id) || body.repair_version !== TARGETED_REPAIR_VERSION) return false;
  if (body.segment_id !== (input.segment_id ?? null)) return false;
  if (typeof body.repaired_target !== 'string' || body.repaired_target !== expectedRepairedTarget(input.target, input.edit)) return false;
  if (typeof body.target_revision_before !== 'string' || !HEX64.test(body.target_revision_before)) return false;
  if (typeof body.target_revision_after !== 'string' || !HEX64.test(body.target_revision_after)) return false;
  if (!includesStr(REPAIR_TERM_EFFECTS, body.term_effect)) return false;
  const delta = body.structure_delta;
  if (!plain(delta) || !exactKeys(delta, K.TargetedRepairStructureDeltaBody)) return false;
  for (const list of [delta.resolved_rules, delta.introduced_rules]) {
    if (!Array.isArray(list) || new Set(list).size !== list.length
      || !list.every(rule => includesStr(STRUCTURE_RULES, rule))) return false;
  }
  if (typeof body.attribution_cleared !== 'boolean' || typeof body.safe_to_apply !== 'boolean') return false;
  const expectedSafe = delta.introduced_rules.length === 0 && includesStr(SAFE_REPAIR_TERM_EFFECTS, body.term_effect);
  return body.safe_to_apply === expectedSafe;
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

/**
 * Rebuild a validated `POST /v1/reviews/repair-preview` response from whitelisted keys only.
 * @param {Record<string, any>} body
 */
export function projectTargetedRepairResponse(body) {
  return {
    request_id: body.request_id,
    repair_version: body.repair_version,
    segment_id: body.segment_id,
    repaired_target: body.repaired_target,
    target_revision_before: body.target_revision_before,
    target_revision_after: body.target_revision_after,
    term_effect: body.term_effect,
    structure_delta: {
      resolved_rules: [...body.structure_delta.resolved_rules],
      introduced_rules: [...body.structure_delta.introduced_rules],
    },
    attribution_cleared: body.attribution_cleared,
    safe_to_apply: body.safe_to_apply,
  };
}
