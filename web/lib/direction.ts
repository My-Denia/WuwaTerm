// The one place the effective translation direction is decided. A draft stores only the direction the user picked.
import { inferAutoTranslationDirection } from './termbase.ts';

export type EffectiveDirection = 'en' | 'zh';

type Directed = { source: string; direction: EffectiveDirection | null };

/** Inference scans the whole source; drafts are immutable, so the answer is kept per draft. */
const inferred = new WeakMap<Directed, EffectiveDirection>();

/** The pick; otherwise the source language; English while the source has no letters yet. */
export function directionOf(draft: Directed): EffectiveDirection {
  if (draft.direction) return draft.direction;
  let answer = inferred.get(draft);
  if (!answer) {
    answer = /\p{L}/u.test(draft.source) ? inferAutoTranslationDirection(draft.source) : 'en';
    inferred.set(draft, answer);
  }
  return answer;
}
