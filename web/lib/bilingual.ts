import type { UiLanguage } from './ui-language';

/** Paired `[zh, en]` copy tuple. */
export type Bi = readonly [string, string];

/** Maps a paired `[zh, en]` tree into a single-language catalog with the exact same shape. */
export type Localized<T> = T extends Bi
  ? string
  : T extends readonly (infer U)[]
    ? Localized<U>[]
    : T extends object
      ? { -readonly [K in keyof T]: Localized<T[K]> }
      : T;

function resolve(node: unknown, idx: 0 | 1): unknown {
  if (Array.isArray(node)) {
    if (node.length === 2 && typeof node[0] === 'string' && typeof node[1] === 'string') return node[idx];
    return node.map(item => resolve(item, idx));
  }
  if (node && typeof node === 'object') {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(node)) out[k] = resolve(v, idx);
    return out;
  }
  return node;
}

/** Pick Chinese (index 0) or English (index 1) from a paired bilingual tree. */
export function pickLang<T>(tree: T, lang: UiLanguage): Localized<T> {
  return resolve(tree, lang === 'en' ? 1 : 0) as Localized<T>;
}

/** Tag a dynamic-key lookup table so `Localized<T>` preserves `Record<string, string>`. */
export const biMap = (entries: Record<string, Bi>): Record<string, Bi> => entries;
