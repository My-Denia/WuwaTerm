// @ts-check
// official-term-collisions-v1 wire rules for POST /v1/terms/official-collisions.
// Pure and browser-safe: the BFF validates with it and the local workbench transport reuses it.

export const CAPABILITY_OFFICIAL_TERM_COLLISIONS = 'official-term-collisions-v1';

export const OFFICIAL_COLLISION_DIRECTIONS = Object.freeze(/** @type {const} */ (['en_to_zh', 'zh_to_en']));

export const OFFICIAL_COLLISION_LIMITS = Object.freeze({
  maxSources: 256,
  maxSourceScalars: 200,
  maxSourceRawChars: 1_024,
  requestBytes: 32_768,
  responseBytes: 65_536,
});

const REQUEST_KEYS = Object.freeze(['direction', 'sources']);
const MATCH_KEYS = Object.freeze(['direction', 'en', 'source', 'zh']);
const RESPONSE_KEYS = Object.freeze(['direction', 'matches', 'request_id']);

/** Property-name sets of the wire schemas, keyed by Core's OpenAPI schema name. */
export const OFFICIAL_COLLISIONS_WIRE_KEYS = Object.freeze({
  OfficialCollisionsRequestBody: REQUEST_KEYS,
  OfficialCollisionMatchBody: MATCH_KEYS,
  OfficialCollisionsResponseBody: RESPONSE_KEYS,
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

/** @param {unknown} value @returns {value is 'en_to_zh' | 'zh_to_en'} */
export function isOfficialCollisionDirection(value) {
  return typeof value === 'string' && /** @type {readonly string[]} */ (OFFICIAL_COLLISION_DIRECTIONS).includes(value);
}

/** @param {unknown} value @returns {value is string} */
function validRequestSource(value) {
  if (typeof value !== 'string') return false;
  if (value.length > OFFICIAL_COLLISION_LIMITS.maxSourceRawChars) return false;
  if (ISOLATED_SURROGATE.test(value) || CONTROL_CHARS.test(value)) return false;
  return Array.from(value.trim()).length <= OFFICIAL_COLLISION_LIMITS.maxSourceScalars;
}

/**
 * Strict validator for client / upstream `POST /v1/terms/official-collisions` requests.
 * @param {unknown} value
 * @returns {value is { direction: 'en_to_zh' | 'zh_to_en', sources: string[] }}
 */
export function validOfficialCollisionsRequest(value) {
  if (!exactKeys(value, REQUEST_KEYS)) return false;
  if (!isOfficialCollisionDirection(value.direction)) return false;
  return Array.isArray(value.sources)
    && value.sources.length >= 1
    && value.sources.length <= OFFICIAL_COLLISION_LIMITS.maxSources
    && value.sources.every(validRequestSource);
}

/**
 * @param {unknown} value
 * @param {'en' | 'zh'} expectedSide
 * @returns {boolean}
 */
function validOfficialCollisionMatch(value, expectedSide) {
  return exactKeys(value, MATCH_KEYS)
    && boundedText(value.source, OFFICIAL_COLLISION_LIMITS.maxSourceRawChars)
    && boundedText(value.zh, 2_000)
    && boundedText(value.en, 2_000)
    && value.direction === expectedSide;
}

/**
 * Strict validator for upstream `POST /v1/terms/official-collisions` responses.
 * @param {unknown} value
 * @param {{ direction: 'en_to_zh' | 'zh_to_en', sources: string[] }} request
 * @returns {boolean}
 */
export function validOfficialCollisionsResponse(value, request) {
  if (!exactKeys(value, RESPONSE_KEYS)) return false;
  if (value.direction !== request.direction) return false;
  const expectedSide = request.direction === 'en_to_zh' ? 'en' : 'zh';
  return Array.isArray(value.matches)
    && value.matches.length <= request.sources.length
    && value.matches.every(match => validOfficialCollisionMatch(match, expectedSide))
    && boundedText(value.request_id, 256);
}

/**
 * Whitelist projection of a validated `POST /v1/terms/official-collisions` response.
 * @param {{ direction: 'en_to_zh' | 'zh_to_en', matches: Array<{ source: string, zh: string, en: string, direction: 'en' | 'zh' }>, request_id: string }} body
 */
export function projectOfficialCollisionsResponse(body) {
  return {
    direction: body.direction,
    matches: body.matches.map(match => ({
      source: match.source,
      zh: match.zh,
      en: match.en,
      direction: match.direction,
    })),
    request_id: body.request_id,
  };
}
