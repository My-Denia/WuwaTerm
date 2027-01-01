// @ts-check
// semantic-review-v1 wire rules (Core ADR 0018/0019).
// Pure and browser-safe: the BFF validates with it and the workbench reuses it.
// Every length is counted in Unicode scalars (Array.from), as Core does.
import { revisionOf } from './review-report.js';
import { CAPABILITY_DOCUMENT_TRANSLATION } from './document-wire.js';
import {
  ISOLATED_SURROGATE,
  isPlainObject,
  isUnique,
  matches,
  matchesSpan,
  scalarCount,
  schemaKeys,
  z,
  zBoundedText,
  zCount,
  zHex32,
  zHex64,
  zNonBlankScalarString,
  zRequestId,
  zScalarString,
  zSpan,
} from './wire-schema.js';
import {
  CAPABILITY_KNOWLEDGE_RETRIEVAL,
  CAPABILITY_PROMPT_REFERENCES,
  CAPABILITY_USER_MEMORY_CONTEXT,
} from './knowledge-query.js';
import {
  CAPABILITY_KNOWLEDGE_INSPECT,
} from './knowledge-inspect.js';
import {
  CAPABILITY_LOCALIZED_TERMS,
  CAPABILITY_LOCALIZED_TERMS_CANDIDATES,
} from './localized-terms.js';
import { CAPABILITY_OFFICIAL_TERM_COLLISIONS } from './official-collisions.js';
import { CAPABILITY_STRUCTURE_CHECK } from './structure-check.js';
import { CAPABILITY_TARGETED_REPAIR, CAPABILITY_TARGETED_REVIEW } from './targeted-review.js';

/**
 * @typedef {import('./workbench-model.ts').Direction} Direction
 * @typedef {import('./workbench-model.ts').Issue} Issue
 * @typedef {import('./workbench-model.ts').PrecedentChoice} PrecedentChoice
 * @typedef {import('./workbench-model.ts').ScalarOffset} ScalarOffset
 * @typedef {import('./workbench-model.ts').SemanticCategory} SemanticCategory
 * @typedef {import('./workbench-model.ts').SemanticConfidence} SemanticConfidence
 * @typedef {import('./workbench-model.ts').SemanticReport} SemanticReport
 * @typedef {import('./workbench-model.ts').Span} Span
 * @typedef {import('./workbench-model.ts').SuggestionWithheldReason} SuggestionWithheldReason
 * @typedef {import('./workbench-model.ts').TermEffect} TermEffect
 * @typedef {import('./workbench-model.ts').TruncatedReason} TruncatedReason
 */

export const SEMANTIC_REVIEW_VERSION = 'semantic-review-v1';
export const CAPABILITY_SEMANTIC_REVIEW = 'semantic-review-v1';
/** review-v2 feature: unsettled one-character names reported as not_evaluated findings (Core lists it whenever it serves it). */
export const CAPABILITY_AMBIGUOUS_MENTION = 'ambiguous-mention-v1';
/** Read-only authoritative dictionary identity endpoint, `GET /v1/dictionary` (Core ADR 0023 / MY-491). */
export const CAPABILITY_DICTIONARY_IDENTITY = 'dictionary-identity-v1';
export {
  CAPABILITY_KNOWLEDGE_INSPECT,
  CAPABILITY_KNOWLEDGE_RETRIEVAL,
  CAPABILITY_LOCALIZED_TERMS,
  CAPABILITY_LOCALIZED_TERMS_CANDIDATES,
  CAPABILITY_OFFICIAL_TERM_COLLISIONS,
  CAPABILITY_PROMPT_REFERENCES,
  CAPABILITY_STRUCTURE_CHECK,
  CAPABILITY_TARGETED_REPAIR,
  CAPABILITY_TARGETED_REVIEW,
  CAPABILITY_USER_MEMORY_CONTEXT,
};
export const KNOWN_CAPABILITIES = Object.freeze([
  CAPABILITY_AMBIGUOUS_MENTION,
  CAPABILITY_DICTIONARY_IDENTITY,
  CAPABILITY_DOCUMENT_TRANSLATION,
  CAPABILITY_KNOWLEDGE_INSPECT,
  CAPABILITY_KNOWLEDGE_RETRIEVAL,
  CAPABILITY_LOCALIZED_TERMS,
  CAPABILITY_LOCALIZED_TERMS_CANDIDATES,
  CAPABILITY_OFFICIAL_TERM_COLLISIONS,
  CAPABILITY_PROMPT_REFERENCES,
  CAPABILITY_SEMANTIC_REVIEW,
  CAPABILITY_STRUCTURE_CHECK,
  CAPABILITY_TARGETED_REPAIR,
  CAPABILITY_TARGETED_REVIEW,
  CAPABILITY_USER_MEMORY_CONTEXT,
]);

export const SEMANTIC_CATEGORIES = Object.freeze(/** @type {const} */ ([
  'omission', 'unsupported_addition', 'meaning_shift', 'negation_change',
  'quantity_change', 'reference_inconsistency', 'term_sense',
]));
export const SEMANTIC_CONFIDENCES = Object.freeze(/** @type {const} */ (['high', 'medium', 'low']));
export const TERM_EFFECTS = Object.freeze(/** @type {const} */ (['none', 'alters_official_match', 'introduces_official_form', 'not_checked']));
export const WITHHELD_REASONS = Object.freeze(/** @type {const} */ (['span_too_long', 'replacement_too_long']));
export const TRUNCATED_REASONS = Object.freeze(/** @type {const} */ (['issue_limit', 'byte_limit']));
export const PRECEDENT_CHOICES = Object.freeze(/** @type {const} */ (['official_pair', 'not_a_term', 'user_rendering']));

export const SEMANTIC_LIMITS = Object.freeze({
  side: 2000,
  context: 400,
  precedents: 12,
  surface: 32,
  rendering: 48,
  snippet: 80,
  excerpt: 200,
  excerptHead: 95,
  excerptTail: 95,
  rationale: 240,
  suggestionSpan: 200,
  replacement: 240,
  alternatives: 1,
  issues: 16,
  requestBytes: 32_768,
  responseBudgetBytes: 57_344,
});

const CAPABILITY_NAME = /^[a-z0-9][a-z0-9.-]{0,63}$/u;

const TERM_BASIS_SCHEMA = z.strictObject({
  dictionary_revision: zHex64,
  matcher_revision: zHex64,
});

const ALTERNATIVE_SCHEMA = z.strictObject({
  replacement: zScalarString(SEMANTIC_LIMITS.replacement),
  term_effect: z.enum(TERM_EFFECTS),
});

const SUGGESTION_SCHEMA = z.strictObject({
  target_span: zSpan,
  replacement: zScalarString(SEMANTIC_LIMITS.replacement),
  term_effect: z.enum(TERM_EFFECTS),
});

const ISSUE_SCHEMA = z.strictObject({
  id: zHex32,
  fingerprint: zHex32,
  category: z.enum(SEMANTIC_CATEGORIES),
  origin: z.literal('model'),
  confidence: z.enum(SEMANTIC_CONFIDENCES),
  source_span: z.nullable(zSpan),
  target_span: z.nullable(zSpan),
  source_excerpt: z.nullable(z.string()),
  target_excerpt: z.nullable(z.string()),
  rationale: zScalarString(SEMANTIC_LIMITS.rationale),
  suggestion: z.nullable(SUGGESTION_SCHEMA),
  suggestion_withheld: z.nullable(z.enum(WITHHELD_REASONS)),
  alternatives: z.array(ALTERNATIVE_SCHEMA).check(z.maxLength(SEMANTIC_LIMITS.alternatives)),
}).check(z.refine((issue) => (
  (issue.source_span !== null || issue.target_span !== null)
  && issue.source_excerpt === (issue.source_span === null ? null : excerptOf(issue.source_span.text))
  && issue.target_excerpt === (issue.target_span === null ? null : excerptOf(issue.target_span.text))
  && (issue.suggestion === null ? issue.alternatives.length === 0 : issue.suggestion_withheld === null)
)));

export const SEMANTIC_REVIEW_SCHEMA = z.strictObject({
  request_id: zRequestId,
  review_version: z.literal(SEMANTIC_REVIEW_VERSION),
  source_revision: zHex64,
  target_revision: zHex64,
  term_basis: TERM_BASIS_SCHEMA,
  status: z.enum(['complete', 'not_reviewed']),
  status_reason: z.nullable(z.literal('invalid_model_output')),
  dropped_unanchored: zCount,
  checked: z.array(z.enum(SEMANTIC_CATEGORIES)).check(z.refine(isUnique)),
  issues: z.array(ISSUE_SCHEMA).check(z.maxLength(SEMANTIC_LIMITS.issues)),
  truncated: z.boolean(),
  truncated_reason: z.nullable(z.enum(TRUNCATED_REASONS)),
  omitted_issues: zCount,
}).check(z.refine((body) => {
  if (body.status === 'complete' && body.status_reason !== null) return false;
  if (body.status === 'not_reviewed' && (body.status_reason !== 'invalid_model_output' || body.checked.length !== 0 || body.issues.length !== 0)) {
    return false;
  }
  if (body.truncated !== (body.omitted_issues > 0)) return false;
  if (body.truncated ? body.truncated_reason === null : body.truncated_reason !== null) return false;
  if (body.truncated_reason === 'issue_limit' && body.issues.length !== SEMANTIC_LIMITS.issues) return false;
  return isUnique(body.issues.map((issue) => issue.id));
}));

export const CAPABILITIES_SCHEMA = z.strictObject({
  api_version: zBoundedText(128),
  capabilities: z.array(z.string().check(z.regex(CAPABILITY_NAME))).check(z.maxLength(32), z.refine(isUnique)),
  request_id: zRequestId,
});

const PRECEDENT_ANCHOR_SCHEMA = z.strictObject({
  segment_index: zCount,
  source_start: zCount,
  source_end: zCount,
}).check(z.refine((anchor) => anchor.source_start < anchor.source_end));

const PRECEDENT_SCHEMA = z.strictObject({
  surface: zScalarString(SEMANTIC_LIMITS.surface).check(z.minLength(1)),
  choice: z.enum(PRECEDENT_CHOICES),
  rendering: z.nullable(zScalarString(SEMANTIC_LIMITS.rendering)),
  snippet: zScalarString(SEMANTIC_LIMITS.snippet),
  anchor: PRECEDENT_ANCHOR_SCHEMA,
  scope: z.literal('occurrence'),
}).check(z.refine((item) => (
  item.choice === 'not_a_term' ? item.rendering === null : (item.rendering !== null && item.rendering.length > 0)
)));

const CONTEXT_SCHEMA = z.strictObject({
  before: z.strictObject({
    source: zScalarString(SEMANTIC_LIMITS.context),
    target: zScalarString(SEMANTIC_LIMITS.context),
  }),
});

const REQUEST_SCHEMA = z.strictObject({
  source: zNonBlankScalarString(SEMANTIC_LIMITS.side),
  target: zNonBlankScalarString(SEMANTIC_LIMITS.side),
  direction: z.enum(['en', 'zh']),
  review_version: z.literal(SEMANTIC_REVIEW_VERSION),
  explain_language: z.enum(['zh', 'en']),
  context: z.optional(z.nullable(CONTEXT_SCHEMA)),
  precedents: z.optional(z.array(PRECEDENT_SCHEMA).check(z.maxLength(SEMANTIC_LIMITS.precedents))),
}).check(z.refine((body) => (
  (!Object.hasOwn(body, 'context') || body.context !== undefined)
  && (!Object.hasOwn(body, 'precedents') || body.precedents !== undefined)
)));

/** Property-name sets of the wire schemas, keyed by Core's OpenAPI schema name (checked by the contract test). */
export const SEMANTIC_WIRE_KEYS = Object.freeze({
  CapabilitiesResponseBody: schemaKeys(CAPABILITIES_SCHEMA),
  SemanticReviewResponseBody: schemaKeys(SEMANTIC_REVIEW_SCHEMA),
  SemanticIssueBody: schemaKeys(ISSUE_SCHEMA),
  SemanticSuggestionBody: schemaKeys(SUGGESTION_SCHEMA),
  SemanticAlternativeBody: schemaKeys(ALTERNATIVE_SCHEMA),
  SemanticSpanBody: schemaKeys(zSpan),
  SemanticTermBasisBody: schemaKeys(TERM_BASIS_SCHEMA),
  SemanticReviewRequestBody: schemaKeys(REQUEST_SCHEMA),
  SemanticPrecedentBody: schemaKeys(PRECEDENT_SCHEMA),
  SemanticPrecedentAnchorBody: schemaKeys(PRECEDENT_ANCHOR_SCHEMA),
});

/** Display-only excerpt, exactly as Core builds it: the text up to 200 scalars, else head…tail. @param {string} text @returns {string} */
export function excerptOf(text) {
  const chars = Array.from(text);
  if (chars.length <= SEMANTIC_LIMITS.excerpt) return text;
  return chars.slice(0, SEMANTIC_LIMITS.excerptHead).join('') + '…' + chars.slice(-SEMANTIC_LIMITS.excerptTail).join('');
}

/**
 * Exact-key structural check of a semantic-review-v1 response for the segment
 * that was sent. Revisions and ids are checked by verifySemanticReviewIdentity.
 * @param {unknown} body
 * @param {unknown} source
 * @param {unknown} target
 * @returns {body is SemanticReport}
 */
export function validSemanticReviewResponse(body, source, target) {
  if (typeof source !== 'string' || typeof target !== 'string' || !matches(SEMANTIC_REVIEW_SCHEMA, body)) return false;
  const sourceChars = Array.from(source);
  const targetChars = Array.from(target);
  return /** @type {any} */ (body).issues.every((/** @type {any} */ issue) => (
    matchesSpan(issue.source_span, sourceChars)
    && matchesSpan(issue.target_span, targetChars)
    && (issue.suggestion === null
      || matchesSpan(issue.suggestion.target_span, targetChars, { maxLen: SEMANTIC_LIMITS.suggestionSpan }))
  ));
}

/**
 * Core's occurrence id: sha256 of a compact JSON array, first 32 hex digits.
 * @param {SemanticCategory | string} category
 * @param {string} sourceRevision
 * @param {string} targetRevision
 * @param {Span | null} sourceSpan
 * @param {Span | null} targetSpan
 * @returns {Promise<string>}
 */
export async function semanticIssueId(category, sourceRevision, targetRevision, sourceSpan, targetSpan) {
  const parts = [
    category, sourceRevision, targetRevision,
    sourceSpan === null ? null : [sourceSpan.start, sourceSpan.end],
    targetSpan === null ? null : [targetSpan.start, targetSpan.end],
  ];
  return (await revisionOf(JSON.stringify(parts))).slice(0, 32);
}

/**
 * The response belongs to exactly the texts that were sent, and every id is
 * bound to its occurrence. The fingerprint is not recomputed: it needs Python's
 * casefold, and it only finds candidates.
 * @param {SemanticReport} body
 * @param {string} source
 * @param {string} target
 * @returns {Promise<boolean>}
 */
export async function verifySemanticReviewIdentity(body, source, target) {
  if (body.source_revision !== await revisionOf(source) || body.target_revision !== await revisionOf(target)) return false;
  for (const issue of body.issues) {
    const expected = await semanticIssueId(issue.category, body.source_revision, body.target_revision, issue.source_span, issue.target_span);
    if (issue.id !== expected) return false;
  }
  return true;
}

/** @param {unknown} x @returns {boolean} */
export function validPrecedent(x) {
  return matches(PRECEDENT_SCHEMA, x);
}

/**
 * One paired segment for POST /v1/semantic-reviews. The Web only sends `ready`
 * pairs, so both sides must hold text (Core also accepts empty sides).
 * @param {unknown} value
 * @returns {boolean}
 */
export function validSemanticReviewRequest(value) {
  return matches(REQUEST_SCHEMA, value);
}

/** @param {unknown} body @returns {boolean} */
export function validCapabilitiesResponse(body) {
  return matches(CAPABILITIES_SCHEMA, body);
}

/**
 * Unknown capability names are dropped: the client cannot use them anyway.
 * @param {{ capabilities: string[], request_id: string }} body
 */
export function projectCapabilities(body) {
  return { capabilities: body.capabilities.filter((name) => KNOWN_CAPABILITIES.includes(name)), request_id: body.request_id };
}

/**
 * Adopt a suggestion only when its complete executable range still reads the
 * same in the current translation. `offset` maps segment scalars to the whole
 * document (the pair's target core_start). A withheld suggestion is never
 * adoptable; a range that no longer matches needs reconfirmation and nothing is
 * replaced.
 * @param {{ target: string, issue: Issue | { suggestion: Issue['suggestion'], suggestion_withheld: Issue['suggestion_withheld'] }, offset?: number, replacement?: string }} params
 * @returns {{ target: string, span: Span, error?: undefined } | { error: 'suggestion_unavailable' | 'needs_reconfirmation', target?: undefined, span?: undefined }}
 */
export function applySemanticSuggestion({ target, issue, offset = 0, replacement }) {
  if (!isPlainObject(issue) || issue.suggestion === null || issue.suggestion_withheld !== null) return { error: 'suggestion_unavailable' };
  const span = issue.suggestion.target_span;
  const text = replacement ?? issue.suggestion.replacement;
  if (typeof target !== 'string' || ISOLATED_SURROGATE.test(target)
    || typeof text !== 'string' || ISOLATED_SURROGATE.test(text)
    || !Number.isSafeInteger(offset) || offset < 0) return { error: 'needs_reconfirmation' };
  const chars = Array.from(target);
  const start = offset + span.start;
  const end = offset + span.end;
  if (!(Number.isSafeInteger(start) && Number.isSafeInteger(end) && start < end && end <= chars.length)
    || chars.slice(start, end).join('') !== span.text) return { error: 'needs_reconfirmation' };
  const next = chars.slice(0, start).join('') + text + chars.slice(end).join('');
  return { target: next, span: { start: /** @type {ScalarOffset} */ (start), end: /** @type {ScalarOffset} */ (start + scalarCount(text)), text } };
}
