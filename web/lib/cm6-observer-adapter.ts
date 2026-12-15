// Adapter isolating CodeMirror 6's private DOMObserver fields (`flush`, `delayedFlush`,
// `delayedAndroidKey`) behind one validated function. Tested against the locked
// `@codemirror/view` release; fails closed (returns `false`) if any private field is
// missing or changes shape in a future CM6 upgrade. Zero React or DOM imports.

type Cm6ObserverShape = {
  flush: () => unknown;
  delayedFlush: number;
  delayedAndroidKey: object | null;
};

function isValidObserver(value: unknown): value is Cm6ObserverShape {
  if (!value || typeof value !== 'object') return false;
  const candidate = value as Record<string, unknown>;
  if (typeof candidate.flush !== 'function') return false;
  if (!('delayedFlush' in candidate) || typeof candidate.delayedFlush !== 'number' || !Number.isFinite(candidate.delayedFlush)) {
    return false;
  }
  if (!('delayedAndroidKey' in candidate)) return false;
  const androidKey = candidate.delayedAndroidKey;
  if (androidKey !== null && typeof androidKey !== 'object') return false;
  return true;
}

function hasDeferredFlush(observer: Cm6ObserverShape): boolean {
  const delayedFlush = observer.delayedFlush;
  const androidKey = observer.delayedAndroidKey;
  return (typeof delayedFlush === 'number' && Number.isFinite(delayedFlush) && delayedFlush >= 0)
    || (androidKey !== null && typeof androidKey === 'object');
}

/**
 * Flush queued CM6 DOMObserver mutations when no deferred Android/rAF flush is active.
 * Returns `true` when CM6 still holds a deferred flush (`delayedFlush >= 0` or a
 * `delayedAndroidKey` object) so the caller keeps an open IME composition transaction
 * alive for the upcoming frame; returns `false` in all other cases, including when
 * the private observer fields are absent or have unexpected types.
 */
export function flushCm6Observer(view: unknown): boolean {
  if (!view || typeof view !== 'object') return false;
  const observer = (view as { observer?: unknown }).observer;
  if (!isValidObserver(observer)) return false;
  if (hasDeferredFlush(observer)) return true;
  const flushed = observer.flush();
  return flushed === false && hasDeferredFlush(observer);
}
