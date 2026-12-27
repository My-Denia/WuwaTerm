// @ts-check
// Each surrogate pair or CRLF consumes two raw units but one destination unit.
// Keep just their raw starts. The ith pair starts at starts[i] - i after folding.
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
  /** @type {ReturnType<typeof pairs> | undefined} */
  let lines;
  return {
    text, length: text.length - astral.length, ...pairs(astral),
    get dom() {
      if (!lines) {
        const breaks = [];
        for (let i = text.indexOf('\r\n'); i >= 0; i = text.indexOf('\r\n', i + 2)) breaks.push(i);
        lines = pairs(breaks);
      }
      return lines;
    },
  };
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
