// Core uses this limit for a passage of a long document, even when only
// the last passage remains. Editor and proxy must use the same bound.
export const SEGMENT_LIMIT = 1800;

export function nonEmptyString(value) {
  return typeof value === 'string' && value.trim().length > 0 && !/[\uD800-\uDFFF]/u.test(value);
}

export function boundedText(value, maxLength = 256) {
  return nonEmptyString(value) && value.length <= maxLength && !/[\u0000-\u001f\u007f]/u.test(value);
}

// Core emits positive delay-seconds. Dates, combined headers and numeric expressions are not delays.
export function retryAfterSeconds(value) {
  if (typeof value !== 'string' || !/^[0-9]+$/.test(value)) return undefined;
  const seconds = Number(value);
  return Number.isSafeInteger(seconds) && seconds > 0 ? seconds : undefined;
}
