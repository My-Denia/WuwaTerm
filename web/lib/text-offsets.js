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
