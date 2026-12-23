// @ts-check
// How the BFF reads a Core response: cut it down to the keys this Web uses, then judge what is left. A field Core adds is dropped
// there (never sent to the browser, never an error); a missing or mistyped one still fails the validator.

/** @typedef {{keys: readonly string[], nested: Record<string, any>}} WireShape */

/**
 * @param {readonly string[]} keys the keys read from this object
 * @param {Record<string, WireShape>} [nested] the shape of the object, or of each object in the array, under a key
 * @returns {WireShape}
 */
export function wireShape(keys, nested = {}) {
  return { keys, nested };
}

/**
 * A copy holding only the shape's keys that the value really has. Anything that is not an object comes back unchanged, for the
 * validator to reject.
 * @param {any} value @param {WireShape} shape @returns {any}
 */
export function pickWire(value, shape) {
  if (Array.isArray(value)) return value.map(item => pickWire(item, shape));
  if (value === null || typeof value !== 'object') return value;
  return Object.fromEntries(shape.keys.filter(key => Object.hasOwn(value, key))
    .map(key => [key, Object.hasOwn(shape.nested, key) ? pickWire(value[key], shape.nested[key]) : value[key]]));
}
