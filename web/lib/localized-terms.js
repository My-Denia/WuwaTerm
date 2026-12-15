// @ts-check
// localized-terms-v1 (Core ADR 0027) and localized-terms-candidates-v1 (Core ADR 0028)
// wire rules for GET /v1/terms/localized.
// Pure and browser-safe: the BFF validates with it and the quick lookup UI reuses it.
// Lengths are counted in Unicode scalars (Array.from), matching Core.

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

const MATCH_KEYS = Object.freeze(['category', 'en', 'ja', 'ko', 'zh']);
const CANDIDATE_MATCH_KEYS = Object.freeze(['category', 'en', 'ja', 'ko', 'match_kind', 'zh']);
const RESPONSE_KEYS = Object.freeze(['matches', 'query', 'request_id', 'source_lang']);

/** Property-name sets of the exact wire schemas, keyed by Core's OpenAPI schema name (checked by the contract test). */
export const LOCALIZED_TERMS_WIRE_KEYS = Object.freeze({
  LocalizedTermsResponseBody: RESPONSE_KEYS,
  LocalizedTermMatchBody: MATCH_KEYS,
});

/** Property-name sets of the candidate wire schemas, keyed by Core's OpenAPI schema name (checked by the contract test). */
export const LOCALIZED_TERM_CANDIDATES_WIRE_KEYS = Object.freeze({
  LocalizedTermCandidatesResponseBody: RESPONSE_KEYS,
  LocalizedTermCandidateMatchBody: CANDIDATE_MATCH_KEYS,
});

const ISOLATED_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u;
const CONTROL_CHARS = /[\u0000-\u001f\u007f]/u;

/** @param {unknown} value @returns {value is Record<string, any>} */
function plainObject(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

/** @param {unknown} value @param {readonly string[]} keys @returns {value is Record<string, any>} */
function exactKeys(value, keys) {
  return plainObject(value) && Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
}

/** @param {unknown} value @param {number} [maxLength] @returns {value is string} */
function boundedText(value, maxLength = 256) {
  return typeof value === 'string'
    && value.trim().length > 0
    && value.length <= maxLength
    && !ISOLATED_SURROGATE.test(value)
    && !CONTROL_CHARS.test(value);
}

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
    && Array.from(value.trim()).length <= LOCALIZED_TERM_LIMITS.query;
}

/** @param {unknown} value @returns {boolean} */
export function validLocalizedTermLimit(value) {
  return Number.isInteger(value)
    && /** @type {number} */ (value) >= LOCALIZED_TERM_LIMITS.minLimit
    && /** @type {number} */ (value) <= LOCALIZED_TERM_LIMITS.maxLimit;
}

/** @param {Record<string, any>} value @returns {boolean} */
function validLocalizedTermSurfaces(value) {
  return boundedText(value.zh, 2_000)
    && boundedText(value.en, 2_000)
    && (value.ja === null || boundedText(value.ja, 2_000))
    && (value.ko === null || boundedText(value.ko, 2_000))
    && boundedText(value.category, 256);
}

/** @param {unknown} value @returns {boolean} */
export function validLocalizedTermMatch(value) {
  return exactKeys(value, MATCH_KEYS) && validLocalizedTermSurfaces(value);
}

/** @param {unknown} value @returns {boolean} */
export function validLocalizedTermCandidateMatch(value) {
  return exactKeys(value, CANDIDATE_MATCH_KEYS)
    && validLocalizedTermSurfaces(value)
    && isLocalizedMatchKind(value.match_kind);
}

/**
 * @param {unknown} value
 * @param {{ query?: string, sourceLang?: 'zh' | 'en' | 'ja' | 'ko', limit?: number } | undefined} expected
 * @param {(match: unknown) => boolean} matchValidator
 * @returns {boolean}
 */
function validLocalizedEnvelope(value, expected, matchValidator) {
  if (!exactKeys(value, RESPONSE_KEYS)) return false;
  if (
    !boundedText(value.query, LOCALIZED_TERM_LIMITS.queryRawChars)
    || !validLocalizedTermQuery(value.query)
    || value.query !== value.query.trim()
  ) return false;
  if (expected?.query !== undefined && value.query !== expected.query) return false;
  if (!isLocalizedSourceLang(value.source_lang)) return false;
  if (expected?.sourceLang !== undefined && value.source_lang !== expected.sourceLang) return false;
  const ceiling = expected?.limit !== undefined && validLocalizedTermLimit(expected.limit)
    ? expected.limit
    : LOCALIZED_TERM_LIMITS.maxLimit;
  const matchedLang = value.source_lang;
  return Array.isArray(value.matches)
    && value.matches.length <= ceiling
    && value.matches.every(match => matchValidator(match) && typeof match[matchedLang] === 'string')
    && boundedText(value.request_id, 256);
}

/**
 * Strict validator for `match=exact` responses (`localized-terms-v1`, zero extra keys).
 * @param {unknown} value
 * @param {{ query?: string, sourceLang?: 'zh' | 'en' | 'ja' | 'ko', limit?: number }} [expected]
 * @returns {boolean}
 */
export function validLocalizedTermsBody(value, expected) {
  return validLocalizedEnvelope(value, expected, validLocalizedTermMatch);
}

/**
 * Strict validator for `match=candidates` responses (`localized-terms-candidates-v1`, required `match_kind`).
 * @param {unknown} value
 * @param {{ query?: string, sourceLang?: 'zh' | 'en' | 'ja' | 'ko', limit?: number }} [expected]
 * @returns {boolean}
 */
export function validLocalizedTermCandidatesBody(value, expected) {
  return validLocalizedEnvelope(value, expected, validLocalizedTermCandidateMatch);
}

/**
 * @param {{
 *   query: string,
 *   source_lang: 'zh' | 'en' | 'ja' | 'ko',
 *   matches: Array<{ zh: string, en: string, ja: string | null, ko: string | null, category: string }>,
 *   request_id: string,
 * }} body
 */
export function projectLocalizedTermsBody(body) {
  return {
    query: body.query,
    source_lang: body.source_lang,
    matches: body.matches.map((match) => ({
      zh: match.zh,
      en: match.en,
      ja: match.ja,
      ko: match.ko,
      category: match.category,
    })),
    request_id: body.request_id,
  };
}

/**
 * @param {{
 *   query: string,
 *   source_lang: 'zh' | 'en' | 'ja' | 'ko',
 *   matches: Array<{ zh: string, en: string, ja: string | null, ko: string | null, category: string, match_kind: 'exact' | 'prefix' | 'contains' }>,
 *   request_id: string,
 * }} body
 */
export function projectLocalizedTermCandidatesBody(body) {
  return {
    query: body.query,
    source_lang: body.source_lang,
    matches: body.matches.map((match) => ({
      zh: match.zh,
      en: match.en,
      ja: match.ja,
      ko: match.ko,
      category: match.category,
      match_kind: match.match_kind,
    })),
    request_id: body.request_id,
  };
}

/**
 * Only exact matches (`match_kind === undefined` from legacy `localized-terms-v1`, or `match_kind === 'exact'`
 * from `localized-terms-candidates-v1`) may feed the session official-term collision index.
 * Non-exact candidates (`prefix` / `contains`) are lexical suggestions and must never be treated as exact official hits.
 * @template {{ match_kind?: 'exact' | 'prefix' | 'contains' }} T
 * @param {readonly T[] | null | undefined} matches
 * @returns {T[] | null}
 */
export function filterExactLocalizedMatches(matches) {
  if (!Array.isArray(matches) || matches.length === 0) return null;
  const exact = matches.filter((match) => match.match_kind === undefined || match.match_kind === 'exact');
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
