// @ts-check
// Shared Zod v4-mini wire schema primitives and recursive stripping helpers.
// Pure and browser-safe: zero runtime .ts imports; scalar lengths count Unicode code points (Array.from), as Core does.
import * as z from 'zod/v4-mini';

export { z };

export const HEX64 = /^[0-9a-f]{64}$/u;
export const HEX32 = /^[0-9a-f]{32}$/u;
export const SEGMENT_ID = /^[A-Za-z0-9._:-]{1,128}$/u;
export const ISOLATED_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u;
export const CONTROL = /[\u0000-\u001f\u007f]/u;
export const TEXT_CONTROL = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/u;
export const UNICODE_BLANK = /^[\s\u001c-\u001f\u0085]*$/u;

/** @param {string} text @returns {number} */
export const scalarCount = (text) => Array.from(text).length;

/** @param {unknown} value @returns {value is Record<string, any>} */
export const isPlainObject = (value) => Boolean(value) && typeof value === 'object' && !Array.isArray(value);

/** @param {readonly unknown[]} list @returns {boolean} */
export const isUnique = (list) => new Set(list).size === list.length;

export const zHex64 = z.string().check(z.regex(HEX64));
export const zHex32 = z.string().check(z.regex(HEX32));
export const zSegmentId = z.string().check(z.regex(SEGMENT_ID));
export const zCount = z.int().check(z.gte(0));
export const zFiniteNumber = z.number();
export const zNonNegNumber = z.number().check(z.gte(0));

/**
 * Non-blank UTF-16 bounded text without isolated surrogates or ASCII control characters.
 * Matches `wire-text.js:boundedText` (UTF-16 `.length` bound).
 * @param {number} [maxLength]
 */
export const zBoundedText = (maxLength = 256) => z.string().check(
  z.maxLength(maxLength),
  z.refine((value) => value.trim().length > 0 && !ISOLATED_SURROGATE.test(value) && !CONTROL.test(value)),
);

/** @param {number} [maxLength] */
export const zNullableBoundedText = (maxLength = 256) => z.nullable(zBoundedText(maxLength));

export const zRequestId = zBoundedText(256);

/**
 * Scalar-bounded string without isolated surrogates.
 * @param {number} maxScalars
 */
export const zScalarString = (maxScalars) => z.string().check(
  z.refine((value) => !ISOLATED_SURROGATE.test(value) && scalarCount(value) <= maxScalars),
);

/**
 * Non-blank scalar-bounded string without isolated surrogates.
 * @param {number} maxScalars
 */
export const zNonBlankScalarString = (maxScalars) => z.string().check(
  z.refine((value) => value.trim().length > 0 && !ISOLATED_SURROGATE.test(value) && scalarCount(value) <= maxScalars),
);

/**
 * Scalar-bounded text allowing `\t`, `\n`, `\r` (rejects other ASCII control characters and isolated surrogates).
 * @param {number} maxScalars
 */
export const zSafeText = (maxScalars) => z.string().check(
  z.refine((value) => !ISOLATED_SURROGATE.test(value) && !TEXT_CONTROL.test(value) && scalarCount(value) <= maxScalars),
);

/** @param {number} maxScalars */
export const zNonBlankSafeText = (maxScalars) => z.string().check(
  z.refine((value) => value.trim().length > 0 && !ISOLATED_SURROGATE.test(value) && !TEXT_CONTROL.test(value) && scalarCount(value) <= maxScalars),
);

/** @param {number} [maxScalars] */
export const zNullableSafeText = (maxScalars = 512) => z.nullable(zSafeText(maxScalars));

/**
 * Scalar-bounded string rejecting all ASCII control characters (`0x00..0x1f`, `0x7f`) and isolated surrogates.
 * @param {number} maxScalars
 */
export const zSafeNoControl = (maxScalars) => z.string().check(
  z.refine((value) => !ISOLATED_SURROGATE.test(value) && !CONTROL.test(value) && scalarCount(value) <= maxScalars),
);

/** @param {number} maxScalars */
export const zNonBlankNoControl = (maxScalars) => z.string().check(
  z.refine((value) => value.trim().length > 0 && !ISOLATED_SURROGATE.test(value) && !CONTROL.test(value) && scalarCount(value) <= maxScalars),
);

/** @param {number} [maxScalars] */
export const zNullableNoControl = (maxScalars = 256) => z.nullable(zNonBlankNoControl(maxScalars));

/** Strict `{ start, end, text }` span shape. */
export const zSpan = z.strictObject({
  start: zCount,
  end: zCount,
  text: z.string(),
});

/**
 * Check that a parsed span points to the exact slice of `chars` (Unicode scalar array).
 * @param {{ start: number, end: number, text: string } | null} span
 * @param {readonly string[]} chars
 * @param {{ allowEmpty?: boolean, maxLen?: number }} [options]
 * @returns {boolean}
 */
export function matchesSpan(span, chars, { allowEmpty = false, maxLen = Infinity } = {}) {
  if (span === null) return true;
  if (allowEmpty ? span.start > span.end : span.start >= span.end) return false;
  if (span.end > chars.length || span.end - span.start > maxLen) return false;
  return chars.slice(span.start, span.end).join('') === span.text;
}

/**
 * Frozen array of property keys of a `z.object` / `z.strictObject` schema (single source of truth for `*_WIRE_KEYS`).
 * @param {any} schema
 * @returns {readonly string[]}
 */
export function schemaKeys(schema) {
  return Object.freeze(Object.keys(schema._zod.def.shape));
}

/**
 * Recursively copy only the keys declared in `schema`, dropping any unknown fields Core may add while leaving missing
 * or mistyped values intact for the strict validator to reject.
 * @param {any} schema
 * @param {any} value
 * @returns {any}
 */
export function stripWire(schema, value) {
  const def = schema?._zod?.def;
  if (!def || value === null || value === undefined) return value;
  if (def.type === 'nullable' || def.type === 'optional') return stripWire(def.innerType, value);
  if (def.type === 'array') return Array.isArray(value) ? value.map((item) => stripWire(def.element, item)) : value;
  if (def.type === 'object') {
    if (typeof value !== 'object' || Array.isArray(value)) return value;
    /** @type {Record<string, any>} */
    const out = {};
    for (const key of Object.keys(def.shape)) {
      if (Object.hasOwn(value, key)) out[key] = stripWire(def.shape[key], value[key]);
    }
    return out;
  }
  return value;
}

/**
 * Return whether `value` satisfies `schema`.
 * @param {any} schema
 * @param {unknown} value
 * @returns {boolean}
 */
export function matches(schema, value) {
  return schema.safeParse(value).success;
}
