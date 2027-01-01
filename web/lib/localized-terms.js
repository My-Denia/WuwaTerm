// @ts-check
// localized-terms-v1 (Core ADR 0027) and localized-terms-candidates-v1 (Core ADR 0028)
// wire rules for GET /v1/terms/localized.
// Pure and browser-safe: the BFF validates with it and the quick lookup UI reuses it.
// Lengths are counted in Unicode scalars (Array.from), matching Core.
import {
  ISOLATED_SURROGATE,
  matches,
  scalarCount,
  schemaKeys,
  z,
  zBoundedText,
  zNullableBoundedText,
  zRequestId,
} from './wire-schema.js';

export const CAPABILITY_LOCALIZED_TERMS = 'localized-terms-v1';
export const CAPABILITY_LOCALIZED_TERMS_CANDIDATES = 'localized-terms-candidates-v1';

/** Supported explicit query languages for GET /v1/terms/localized. */
export const LOCALIZED_SOURCE_LANGS = Object.freeze(/** @type {const} */ (['zh', 'en', 'ja', 'ko']));

/** Supported `match` query parameter values for GET /v1/terms/localized. */
export const LOCALIZED_MATCH_MODES = Object.freeze(/** @type {const} */ (['exact', 'candidates']));

/** Supported per-match tiers returned by `match=candidates` (strongest first). */
export const LOCALIZED_MATCH_KINDS = Object.freeze(/** @type {const} */ (['exact', 'prefix', 'contains']));

export const LOCALIZED_TERM_LIMITS = Object.freeze({
  query: 200,
  queryRawChars: 4_096,
  minLimit: 1,
  maxLimit: 5,
  defaultLimit: 5,
});

const SURFACE_FIELDS = {
  category: zBoundedText(256),
  en: zBoundedText(2_000),
  ja: zNullableBoundedText(2_000),
  ko: zNullableBoundedText(2_000),
  zh: zBoundedText(2_000),
};

const MATCH_SCHEMA = z.strictObject(SURFACE_FIELDS);
const CANDIDATE_MATCH_SCHEMA = z.strictObject({
  ...SURFACE_FIELDS,
  match_kind: z.enum(LOCALIZED_MATCH_KINDS),
});

const zResponseQuery = zBoundedText(LOCALIZED_TERM_LIMITS.queryRawChars).check(
  z.refine((value) => value === value.trim() && scalarCount(value) <= LOCALIZED_TERM_LIMITS.query),
);

/** @param {any} matchSchema */
const envelopeSchema = (matchSchema) => z.strictObject({
  matches: z.array(matchSchema),
  query: zResponseQuery,
  request_id: zRequestId,
  source_lang: z.enum(LOCALIZED_SOURCE_LANGS),
});

export const LOCALIZED_TERMS_SCHEMA = envelopeSchema(MATCH_SCHEMA);
export const LOCALIZED_TERM_CANDIDATES_SCHEMA = envelopeSchema(CANDIDATE_MATCH_SCHEMA);

/** Property-name sets of the exact wire schemas, keyed by Core's OpenAPI schema name (checked by the contract test). */
export const LOCALIZED_TERMS_WIRE_KEYS = Object.freeze({
  LocalizedTermsResponseBody: schemaKeys(LOCALIZED_TERMS_SCHEMA),
  LocalizedTermMatchBody: schemaKeys(MATCH_SCHEMA),
});

/** Property-name sets of the candidate wire schemas, keyed by Core's OpenAPI schema name (checked by the contract test). */
export const LOCALIZED_TERM_CANDIDATES_WIRE_KEYS = Object.freeze({
  LocalizedTermCandidatesResponseBody: schemaKeys(LOCALIZED_TERM_CANDIDATES_SCHEMA),
  LocalizedTermCandidateMatchBody: schemaKeys(CANDIDATE_MATCH_SCHEMA),
});

/** @param {unknown} value @returns {value is 'zh' | 'en' | 'ja' | 'ko'} */
export function isLocalizedSourceLang(value) {
  return typeof value === 'string' && /** @type {readonly string[]} */ (LOCALIZED_SOURCE_LANGS).includes(value);
}

/** @param {unknown} value @returns {value is 'exact' | 'candidates'} */
export function isLocalizedMatchMode(value) {
  return typeof value === 'string' && /** @type {readonly string[]} */ (LOCALIZED_MATCH_MODES).includes(value);
}

/** @param {unknown} value @returns {value is 'exact' | 'prefix' | 'contains'} */
export function isLocalizedMatchKind(value) {
  return typeof value === 'string' && /** @type {readonly string[]} */ (LOCALIZED_MATCH_KINDS).includes(value);
}

/** @param {unknown} value @returns {value is string} */
export function validLocalizedTermQuery(value) {
  return typeof value === 'string'
    && value.trim().length > 0
    && !ISOLATED_SURROGATE.test(value)
    && value.length <= LOCALIZED_TERM_LIMITS.queryRawChars
    && scalarCount(value.trim()) <= LOCALIZED_TERM_LIMITS.query;
}

/** @param {unknown} value @returns {boolean} */
export function validLocalizedTermLimit(value) {
  return Number.isInteger(value)
    && /** @type {number} */ (value) >= LOCALIZED_TERM_LIMITS.minLimit
    && /** @type {number} */ (value) <= LOCALIZED_TERM_LIMITS.maxLimit;
}

/** @param {unknown} value @returns {boolean} */
export function validLocalizedTermMatch(value) {
  return matches(MATCH_SCHEMA, value);
}

/** @param {unknown} value @returns {boolean} */
export function validLocalizedTermCandidateMatch(value) {
  return matches(CANDIDATE_MATCH_SCHEMA, value);
}

/**
 * @param {any} schema
 * @param {unknown} value
 * @param {{ query?: string, sourceLang?: 'zh' | 'en' | 'ja' | 'ko', limit?: number } | undefined} expected
 * @returns {boolean}
 */
function validLocalizedEnvelope(schema, value, expected) {
  if (!matches(schema, value)) return false;
  const body = /** @type {any} */ (value);
  if (expected?.query !== undefined && body.query !== expected.query) return false;
  if (expected?.sourceLang !== undefined && body.source_lang !== expected.sourceLang) return false;
  const ceiling = expected?.limit !== undefined && validLocalizedTermLimit(expected.limit)
    ? expected.limit
    : LOCALIZED_TERM_LIMITS.maxLimit;
  return body.matches.length <= ceiling
    && body.matches.every((/** @type {any} */ match) => typeof match[body.source_lang] === 'string');
}

/**
 * Strict validator for `match=exact` responses (`localized-terms-v1`, zero extra keys).
 * @param {unknown} value
 * @param {{ query?: string, sourceLang?: 'zh' | 'en' | 'ja' | 'ko', limit?: number }} [expected]
 * @returns {boolean}
 */
export function validLocalizedTermsBody(value, expected) {
  return validLocalizedEnvelope(LOCALIZED_TERMS_SCHEMA, value, expected);
}

/**
 * Strict validator for `match=candidates` responses (`localized-terms-candidates-v1`, required `match_kind`).
 * @param {unknown} value
 * @param {{ query?: string, sourceLang?: 'zh' | 'en' | 'ja' | 'ko', limit?: number }} [expected]
 * @returns {boolean}
 */
export function validLocalizedTermCandidatesBody(value, expected) {
  return validLocalizedEnvelope(LOCALIZED_TERM_CANDIDATES_SCHEMA, value, expected);
}

/**
 * Only exact matches (`match_kind === undefined` from legacy `localized-terms-v1`, or `match_kind === 'exact'`
 * from `localized-terms-candidates-v1`) may feed the session official-term collision index.
 * Non-exact candidates (`prefix` / `contains`) are lexical suggestions and must never be treated as exact official hits.
 * @template {{ match_kind?: 'exact' | 'prefix' | 'contains' }} T
 * @param {readonly T[] | null | undefined} matchesList
 * @returns {T[] | null}
 */
export function filterExactLocalizedMatches(matchesList) {
  if (!Array.isArray(matchesList) || matchesList.length === 0) return null;
  const exact = matchesList.filter((match) => match.match_kind === undefined || match.match_kind === 'exact');
  return exact.length > 0 ? exact : null;
}

/** Only the two validated dictionary surfaces cross the personal termbase boundary.
 * @param {{zh: string, en: string}} pair
 * @param {'en'|'zh'} direction
 */
export function localizedTermPair({ zh, en }, direction) {
  if (!zh?.trim() || !en?.trim()) return null;
  return { source: (direction === 'en' ? zh : en).trim(), target: (direction === 'en' ? en : zh).trim(), direction };
}
