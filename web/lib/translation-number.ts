import { directionOf } from './direction.js';
import { hasSourceText, hasTargetContent, projection, summary } from './draft-ownership.ts';
import { sha256Hex } from './review-report.js';
import type { Draft } from './workbench-model.ts';

const KEY = 'wuwaterm-unfinished-translation';
const PREFIX = KEY + ':';
const today = () => `${Math.floor(Date.now() / 86_400_000)}.`;
const fresh = (replace: boolean) => today() + (replace ? 'r-' : '') + Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
const current = (s: string | null): s is string => !!s && s.startsWith(today()) && /^\d+\.(?:r-)?[a-f0-9]{32}(?:\.[a-f0-9]{64})?$/u.test(s);
const numberOf = (s: string) => s.split('.', 2).join('.');

// The receipt lives at the site. Each unfinished operation keeps only a random
// number and a local key. Different tabs can finish different documents without
// rewriting a shared list. A reload prefers its own tab's still-missing result.
export type Delivery = { number: string; arrived(): void; declined(): void; finish(): void };
export function translationNumber(keep: boolean) {
  const local = new Map<string, string>();
  const received = new Set<string>();
  const stores = (visit: (store: Storage) => void) => {
    if (keep) for (const name of ['sessionStorage', 'localStorage'] as const) {
      try { visit(window[name]); } catch { /* Same-page retries still work. */ }
    }
  };
  const unfinished = () => {
    const numbers = new Map<string, string>();
    for (const [key, value] of local) {
      if (current(value)) numbers.set(key, value);
      else local.delete(key);
    }
    stores(store => {
      for (let i = store.length - 1; i >= 0; i--) {
        const name = store.key(i);
        if (!name?.startsWith(PREFIX) && name !== KEY) continue;
        const key = name.slice(PREFIX.length);
        const value = store.getItem(name);
        if (!current(value)) store.removeItem(name);
        else if (!numbers.has(key)) numbers.set(key, value);
      }
    });
    return numbers;
  };
  function claim(key: string | null, replacing: boolean, prior?: string, paste?: string): Delivery {
    const number = prior ? numberOf(prior) : fresh(replacing);
    // Only a source typed on an empty page can later be pasted back without
    // a file. No reusable unsalted fingerprint of a short chat message.
    const value = paste ? number + '.' + sha256Hex(number + paste) : number;
    if (key) {
      local.set(key, value);
      stores(store => {
        store.setItem(PREFIX + key, value);
        if (store.getItem(KEY) === number) store.removeItem(KEY);
      });
    }
    return {
      number,
      arrived: () => received.add(number),
      // The first request was turned away before the stream opened. A later
      // refusal cannot revoke a receipt that may exist for an earlier attempt.
      declined() { if (!prior) this.finish(); },
      finish() {
        received.delete(number);
        if (!key) return;
        // A re-paste can give the same job a second document identity.
        for (const [k, v] of local) if (numberOf(v) === number) local.delete(k);
        stores(store => {
          for (let i = store.length - 1; i >= 0; i--) {
            const name = store.key(i);
            if (name?.startsWith(PREFIX) && numberOf(store.getItem(name) ?? '') === number) store.removeItem(name);
          }
        });
      },
    };
  }
  function whole(draft: Draft, epoch: number, replacing: boolean, entries: Map<string, string>) {
    const direction = directionOf(draft);
    const id = projection(draft).info.id;
    // Replacing an existing translation is a separate request. An interrupted
    // replacement is retryable only against the same original on both sides.
    const key = replacing ? `replace.${direction}.${sha256Hex(JSON.stringify([id, draft.source, draft.target]))}`
      : `doc.${direction}.${id}`;
    const blank = !hasTargetContent(draft);
    const paste = !epoch && blank ? draft.source : undefined;
    let prior = entries.get(key);
    if (!prior && paste) {
      for (const [k, value] of entries) {
        if (!k.startsWith('doc.' + direction + '.') || value === numberOf(value)) continue;
        if (value.endsWith('.' + sha256Hex(numberOf(value) + paste))) {
          prior = value;
          break;
        }
      }
    }
    // A pre-upgrade page left just one number, valid for this UTC day.
    if (!prior && !replacing && (paste || !blank)) prior = entries.get('');
    if (prior && (blank || replacing) && received.has(numberOf(prior))) prior = undefined;
    return { key, prior, paste };
  }
  return {
    pendingPairs: () => new Set([...unfinished().keys()].filter(k => /^(en|zh)\.[a-f0-9]{64}$/u.test(k))),
    pair: (key: string | null, replacing: boolean) => claim(key, replacing, key ? unfinished().get(key) : undefined),
    pending(draft: Draft, epoch: number, replacing = false) {
      if (!hasSourceText(draft) || !summary(draft)) return false;
      const entries = unfinished();
      if (replacing && ![...entries.keys()].some(k => k.startsWith('replace.'))) return false;
      return !!entries.size && !!whole(draft, epoch, replacing, entries).prior;
    },
    take(draft: Draft, epoch: number, replacing = false) {
      const { key, prior, paste } = whole(draft, epoch, replacing, unfinished());
      return claim(key, replacing, prior, paste);
    },
  };
}
