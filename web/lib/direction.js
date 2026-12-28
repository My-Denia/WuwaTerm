// @ts-check
// The one place the effective translation direction is decided. A draft stores only the direction the user picked.
// Plain JavaScript: lib/manuscript.js imports it, and the Worker modules load without a TypeScript step.

/** @typedef {'en' | 'zh'} EffectiveDirection */
/** @typedef {{source: string, direction: EffectiveDirection | null}} Directed */

/**
 * Automatic translation direction matching Core's
 * `_resolve_to_chinese(normalize_prose_text(text), None)`: after NFKC normalization,
 * zero Core-CJK characters or ASCII Latin letters strictly exceeding 4x Core-CJK count
 * resolve to `'zh'` (`en->zh`); otherwise `'en'` (`zh->en`).
 * @param {string} text @returns {EffectiveDirection}
 */
export function inferAutoTranslationDirection(text) {
  const normalized = text.normalize('NFKC');
  // Count in one pass. Matching all letters creates two arrays of
  // individual strings on every keystroke. Keep Core's compatibility
  // range (the literal 豈 in CJK_RE makes U+4E00..U+FAFF continuous).
  let cjk = 0, latin = 0;
  for (let i = 0; i < normalized.length; i++) {
    const c = normalized.codePointAt(i) ?? 0;
    if ((c >= 0x3400 && c <= 0x4dbf) || (c >= 0x4e00 && c <= 0xfaff) || (c >= 0x20000 && c <= 0x2ebef)) cjk++;
    else if ((c >= 65 && c <= 90) || (c >= 97 && c <= 122)) latin++;
    if (c > 0xffff) i++;
  }
  if (!cjk) return 'zh';
  return latin > cjk * 4 ? 'zh' : 'en';
}

/** Inference scans the whole source; drafts are immutable, so the answer is kept per draft. */
const inferred = /** @type {WeakMap<Directed, EffectiveDirection>} */ (new WeakMap());

/** A translation or a target correction leaves the source language alone.
 * @param {Directed} before @param {Directed} after
 */
export function carryDirection(before, after) {
  if (!after.direction && before.source === after.source) {
    const answer = inferred.get(before);
    if (answer) inferred.set(after, answer);
  }
}

/**
 * The pick; otherwise the source language; English while the source has no letters yet.
 * @param {Directed} draft @returns {EffectiveDirection}
 */
export function directionOf(draft) {
  if (draft.direction) return draft.direction;
  let answer = inferred.get(draft);
  if (!answer) {
    answer = /\p{L}/u.test(draft.source) ? inferAutoTranslationDirection(draft.source) : 'en';
    inferred.set(draft, answer);
  }
  return answer;
}
