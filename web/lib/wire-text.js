export function nonEmptyString(value) {
  return typeof value === 'string' && value.trim().length > 0 && !/[\uD800-\uDFFF]/u.test(value);
}

export function boundedText(value, maxLength = 256) {
  return nonEmptyString(value) && value.length <= maxLength && !/[\u0000-\u001f\u007f]/u.test(value);
}
