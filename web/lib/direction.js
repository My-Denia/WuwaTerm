// @ts-check
// The one place the effective translation direction is decided. A draft stores only the direction the user picked.
// Plain JavaScript: lib/manuscript.js imports it, and the Worker modules load without a TypeScript step.

/** @typedef {'en' | 'zh'} EffectiveDirection */
/** @typedef {{source: string, direction: EffectiveDirection | null}} Directed */

// Matches shipped Core 0.30.0 `normalize.py` `CJK_RE` (`[㐀-䶿一-鿿豈-\ufaff\U00020000-\U0002ebef]`,
// where literal `豈` is U+8C48, merging U+4E00..U+9FFF and U+8C48..U+FAFF into U+4E00..U+FAFF).
// The compatibility range is kept verbatim so quick-mode reference routing stays aligned with released Core 0.30.0.
const CORE_CJK = /[\u3400-\u4dbf\u4e00-\ufaff\u{20000}-\u{2ebef}]/gu;
const CORE_LATIN = /[A-Za-z]/g;

/**
 * Automatic translation direction matching shipped Core 0.30.0's
 * `_resolve_to_chinese(normalize_prose_text(text), None)`: after NFKC normalization,
 * zero Core-CJK characters or ASCII Latin letters strictly exceeding 4x Core-CJK count
 * resolve to `'zh'` (`en->zh`); otherwise `'en'` (`zh->en`).
 * @param {string} text @returns {EffectiveDirection}
 */
export function inferAutoTranslationDirection(text) {
  const normalized = text.normalize('NFKC');
  const cjk = normalized.match(CORE_CJK)?.length ?? 0;
  if (cjk === 0) return 'zh';
  const latin = normalized.match(CORE_LATIN)?.length ?? 0;
  return latin > cjk * 4 ? 'zh' : 'en';
}

/** Inference scans the whole source; drafts are immutable, so the answer is kept per draft. */
const inferred = /** @type {WeakMap<Directed, EffectiveDirection>} */ (new WeakMap());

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
