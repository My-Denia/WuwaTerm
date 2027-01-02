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
  return decide(counts(text));
}

/** @param {string} text */
function counts(text) {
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
  let letters = 0;
  for (const char of text) if (/\p{L}/u.test(char)) letters++;
  // Combining sequences and Hangul Jamo can compose across splice boundaries.
  return { cjk, latin, letters, independent: !/[\p{M}\u1100-\u11ff]/u.test(text.normalize('NFKD')) };
}

/** @param {ReturnType<typeof counts>} counts @returns {EffectiveDirection} */
function decide({ cjk, latin }) {
  if (!cjk) return 'zh';
  return latin > cjk * 4 ? 'zh' : 'en';
}

/** Inference scans the whole source; drafts are immutable, so the answer is kept per draft. */
const inferred = /** @type {WeakMap<Directed, ReturnType<typeof counts>>} */ (new WeakMap());

/** A translation or a target correction leaves the source language alone.
 * @param {Directed} before @param {Directed} after @param {boolean} [sameSource]
 */
export function carryDirection(before, after, sameSource) {
  if (after.direction || inferred.has(after)) return;
  const answer = inferred.get(before);
  if (!answer) return;
  if (sameSource === true || (sameSource === undefined && before.source === after.source)) {
    inferred.set(after, answer);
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
    answer = counts(draft.source);
    inferred.set(draft, answer);
  }
  return answer.letters ? decide(answer) : 'en';
}

/** @param {Directed} before @param {Directed} after @param {string} removed @param {string} inserted */
export function editDirection(before, after, removed, inserted) {
  const base = inferred.get(before);
  if (after.direction || !base?.independent) return;
  const add = counts(inserted);
  if (!add.independent) return;
  const drop = counts(removed);
  inferred.set(after, {
    cjk: base.cjk + add.cjk - drop.cjk,
    latin: base.latin + add.latin - drop.latin,
    letters: base.letters + add.letters - drop.letters,
    independent: true,
  });
}
