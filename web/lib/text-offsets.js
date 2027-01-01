// @ts-check
// Each surrogate pair consumes two UTF-16 code units but one Unicode scalar.
// Keep just their UTF-16 starts. The ith pair starts at starts[i] - i after folding.
/** @param {readonly number[]} starts */
function pairs(starts) {
  /** @param {number} before @param {boolean} folded */
  function count(before, folded) {
    let lo = 0, hi = starts.length;
    while (lo < hi) {
      const mid = (lo + hi) >>> 1;
      if ((/** @type {number} */ (starts[mid])) - (folded ? mid : 0) < before) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  }
  return {
    point: /** @param {number} raw */ (raw) => raw - count(raw - 1, false),
    unit: /** @param {number} point */ (point) => point + count(point, true),
  };
}

/** @param {string} text */
function indexText(text) {
  const astral = [];
  for (const match of text.matchAll(/[\ud800-\udbff][\udc00-\udfff]/g)) astral.push(match.index);
  return { text, length: text.length - astral.length, ...pairs(astral) };
}

// Share immutable text coordinates across editing, ownership and highlights.
// Keep the existing four-text bound, independent of undo history.
/** @type {Map<string, ReturnType<typeof indexText>>} */
const recent = new Map();
/** @param {string} text */
export function offsets(text) {
  // Only a browser tab owns a working manuscript. Never retain request text in a server isolate.
  if (typeof window === 'undefined') return indexText(text);
  const found = recent.get(text);
  if (found) recent.delete(text);
  else if (recent.size === 4) recent.delete(/** @type {string} */ (recent.keys().next().value));
  const at = found ?? indexText(text);
  recent.set(text, at);
  return at;
}

/** @param {string} text @param {number} from @param {number} to @returns {import('./workbench-model.ts').Span | null} */
export function utf16Span(text, from, to) {
  if (from === to) return null;
  const lo = Math.min(from, to), hi = Math.max(from, to);
  if (!Number.isInteger(lo) || !Number.isInteger(hi) || lo < 0 || hi > text.length) return null;
  const at = offsets(text);
  return /** @type {import('./workbench-model.ts').Span} */ ({ start: at.point(lo), end: at.point(hi), text: text.slice(lo, hi) });
}

/** @param {ReturnType<typeof offsets>} at @param {[number, number]} range @returns {import('./workbench-model.ts').Span} */
export function spanAt(at, [a, b]) {
  return { start: a, end: b, text: scalarSlice(at, a, b) };
}

/** @param {ReturnType<typeof offsets>} at @param {number} start @param {number} end */
export function scalarSlice(at, start, end) {
  return at.text.slice(at.unit(start), at.unit(end));
}

/** @param {string} text @param {import('./workbench-model.ts').Span} span */
export function sliceEquals(text, span) {
  const at = offsets(text);
  return span.start >= 0 && span.end <= at.length && scalarSlice(at, span.start, span.end) === span.text;
}

/** @param {string} text */
export function isBmpText(text) {
  return offsets(text).length === text.length;
}

/** @param {string} text @param {number} [end] */
export function scalarLength(text, end = text.length) {
  const at = offsets(text);
  return end >= text.length ? at.length : at.point(Math.max(0, end));
}

/** @param {string} text @param {number} pos @returns {import('./workbench-model.ts').ScalarOffset | null} */
export function utf16ToScalar(text, pos) {
  return Number.isInteger(pos) && pos >= 0 && pos <= text.length ? offsets(text).point(pos) : null;
}

/** @typedef {{ from: number; to: number; insert: string }} RawChange */
/** @typedef {{ base: string; ranges: readonly RawChange[]; transfer?: string; pasted?: boolean }} TypedChanges */

/** Only a cut carrying this local clipboard entry can transfer an occurrence. */
export const cutType = 'application/x-wuwaterm-cut';
/** @param {DataTransfer} data @param {string} text */
export function cutText(data, text) {
  const transfer = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
  data.setData('text/plain', text);
  data.setData(cutType, transfer);
  return transfer;
}

/**
 * One edit in one place that made a long text out of an empty box, or replaced most of what was there: a pasted
 * article. A passage added to text that stays is work on the user's own manuscript.
 * @param {string} previous @param {string} next @param {TypedChanges} [typed]
 */
export function pastedArticle(previous, next, typed) {
  if (next.length <= 2000 || previous === next) return false;
  if (typed?.base === previous && typed.ranges.length === 1) {
    const { from, to, insert } = typed.ranges[0];
    if (from >= 0 && from <= to && to <= previous.length
      && previous.length - (to - from) + insert.length === next.length
      && insert.length <= next.length / 2) return false;
  }
  let start = 0;
  const minLen = Math.min(previous.length, next.length);
  while (start < minLen && previous.charCodeAt(start) === next.charCodeAt(start)) start += 1;
  let oldEnd = previous.length;
  let newEnd = next.length;
  while (oldEnd > start && newEnd > start && previous.charCodeAt(oldEnd - 1) === next.charCodeAt(newEnd - 1)) {
    oldEnd -= 1;
    newEnd -= 1;
  }
  if (newEnd - start <= next.length / 2) return false;
  return !previous.trim() || oldEnd - start > previous.length / 2;
}

/**
 * Convert one disjoint run of sequential journal edits to simultaneous CM ranges.
 * An undo often travels left to right, a redo right to left. A group that revisits
 * an edited region starts another run in the resulting text.
 * @param {string} before @param {readonly import('./ownership.ts').Splice[]} edits @param {number} [first]
 * @returns {RawChange[]}
 */
export function editorChanges(before, edits, first = 0) {
  const at = offsets(before);
  /** @type {RawChange[]} */
  const changes = [];
  const backwards = first + 1 < edits.length && edits[first + 1].end <= edits[first].start;
  let delta = 0;
  for (let i = first; i < edits.length; i++) {
    const { start, end, text } = edits[i];
    const from = at.unit(start - delta), to = at.unit(end - delta);
    const last = changes.at(-1);
    if (last && (backwards ? to > last.from : from < last.to)) break;
    changes.push({ from, to, insert: text });
    if (!backwards && i + 1 < edits.length) delta += scalarLength(text) - (end - start);
  }
  return backwards ? changes.reverse() : changes;
}
