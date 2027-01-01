// Literal text matching in LF-normalized manuscript coordinates.
import { validSpan } from './manuscript.js';
import { offsets } from './text-offsets.js';

function scalarText(value) {
  return typeof value === 'string' && !/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u.test(value);
}
export function fragmentOccurrences(target, fragment) {
  if (!scalarText(target) || !scalarText(fragment) || !fragment.trim()) return [];
  const needle = fragment.replace(/\r\n?/g, '\n');
  const at = offsets(target);
  const matches = [];
  for (let offset = target.indexOf(needle); offset >= 0; offset = target.indexOf(needle, offset + 1)) {
    const span = { start: at.point(offset), end: at.point(offset + needle.length), text: needle };
    if (validSpan(span, target)) matches.push(span);
  }
  return matches;
}
export function spliceOccurrence(target, fragment, selected, replacement) {
  if (!scalarText(replacement) || !replacement.trim()) return { error: 'revisionInvalid' };
  if (!validSpan(selected, target) || !fragmentOccurrences(target, fragment).some(span => span.start === selected.start && span.end === selected.end && span.text === selected.text)) return { error: 'revisionSelect' };
  if (selected.text === replacement) return { error: 'revisionNoop' };
  const at = offsets(target);
  const next = target.slice(0, at.unit(selected.start)) + replacement + target.slice(at.unit(selected.end));
  if (offsets(next).length > 2000) return { error: 'revisionTooLong' };
  return { target: next, span: { start: selected.start, end: selected.start + offsets(replacement).length, text: replacement } };
}
