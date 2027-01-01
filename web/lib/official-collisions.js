// @ts-check
// official-term-collisions-v1 wire rules for POST /v1/terms/official-collisions.
// Pure and browser-safe: the BFF validates with it and the local workbench transport reuses it.
import {
  CONTROL,
  ISOLATED_SURROGATE,
  matches,
  scalarCount,
  schemaKeys,
  z,
  zBoundedText,
  zRequestId,
} from './wire-schema.js';

export const CAPABILITY_OFFICIAL_TERM_COLLISIONS = 'official-term-collisions-v1';

export const OFFICIAL_COLLISION_DIRECTIONS = Object.freeze(/** @type {const} */ (['en_to_zh', 'zh_to_en']));

export const OFFICIAL_COLLISION_LIMITS = Object.freeze({
  maxSources: 256,
  maxSourceScalars: 200,
  maxSourceRawChars: 1_024,
  requestBytes: 32_768,
  responseBytes: 65_536,
});

const zRequestSource = z.string().check(
  z.maxLength(OFFICIAL_COLLISION_LIMITS.maxSourceRawChars),
  z.refine((value) => !ISOLATED_SURROGATE.test(value) && !CONTROL.test(value)
    && scalarCount(value.trim()) <= OFFICIAL_COLLISION_LIMITS.maxSourceScalars),
);

const REQUEST_SCHEMA = z.strictObject({
  direction: z.enum(OFFICIAL_COLLISION_DIRECTIONS),
  sources: z.array(zRequestSource).check(z.minLength(1), z.maxLength(OFFICIAL_COLLISION_LIMITS.maxSources)),
});

const MATCH_SCHEMA = z.strictObject({
  direction: z.enum(['en', 'zh']),
  en: zBoundedText(2_000),
  source: zBoundedText(OFFICIAL_COLLISION_LIMITS.maxSourceRawChars),
  zh: zBoundedText(2_000),
});

export const OFFICIAL_COLLISIONS_SCHEMA = z.strictObject({
  direction: z.enum(OFFICIAL_COLLISION_DIRECTIONS),
  matches: z.array(MATCH_SCHEMA),
  request_id: zRequestId,
});

/** Property-name sets of the wire schemas, keyed by Core's OpenAPI schema name. */
export const OFFICIAL_COLLISIONS_WIRE_KEYS = Object.freeze({
  OfficialCollisionsRequestBody: schemaKeys(REQUEST_SCHEMA),
  OfficialCollisionMatchBody: schemaKeys(MATCH_SCHEMA),
  OfficialCollisionsResponseBody: schemaKeys(OFFICIAL_COLLISIONS_SCHEMA),
});

/** @param {unknown} value @returns {value is 'en_to_zh' | 'zh_to_en'} */
export function isOfficialCollisionDirection(value) {
  return typeof value === 'string' && /** @type {readonly string[]} */ (OFFICIAL_COLLISION_DIRECTIONS).includes(value);
}

/**
 * Strict validator for client / upstream `POST /v1/terms/official-collisions` requests.
 * @param {unknown} value
 * @returns {value is { direction: 'en_to_zh' | 'zh_to_en', sources: string[] }}
 */
export function validOfficialCollisionsRequest(value) {
  return matches(REQUEST_SCHEMA, value);
}

/**
 * Strict validator for upstream `POST /v1/terms/official-collisions` responses.
 * @param {unknown} value
 * @param {{ direction: 'en_to_zh' | 'zh_to_en', sources: string[] }} request
 * @returns {value is { direction: 'en_to_zh' | 'zh_to_en', request_id: string,
 *   matches: Array<{ source: string, direction: 'en' | 'zh', zh: string, en: string }> }}
 */
export function validOfficialCollisionsResponse(value, request) {
  if (!matches(OFFICIAL_COLLISIONS_SCHEMA, value)) return false;
  const body = /** @type {any} */ (value);
  const expectedSide = request.direction === 'en_to_zh' ? 'en' : 'zh';
  return body.direction === request.direction
    && body.matches.length <= request.sources.length
    && body.matches.every((/** @type {any} */ match) => match.direction === expectedSide);
}
