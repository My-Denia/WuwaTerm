// Unicode scalar <-> UTF-16 coordinate helpers for LF-normalized editor buffers.
// Zero React or DOM dependencies so unit tests and workers can share it.
import { scalarOffset, type ScalarOffset, type Span } from './workbench-model.ts';

import { offsets, utf16Span } from './text-offsets.js';
export { offsets, utf16Span };

export function spanAt(at: ReturnType<typeof offsets>, [a, b]: [number, number]): Span {
  return { start: scalarOffset(a), end: scalarOffset(b), text: at.text.slice(at.unit(a), at.unit(b)) };
}

export function isBmpText(text: string): boolean {
  return offsets(text).length === text.length;
}

export function scalarLength(text: string, end = text.length): number {
  const at = offsets(text);
  return end >= text.length ? at.length : at.point(Math.max(0, end));
}

export function scalarToRawUtf16(text: string, scalar: number): number | null {
  const at = offsets(text);
  return Number.isInteger(scalar) && scalar >= 0 && scalar <= at.length ? at.unit(scalar) : null;
}

export function utf16ToScalar(text: string, pos: number): ScalarOffset | null {
  return Number.isInteger(pos) && pos >= 0 && pos <= text.length ? scalarOffset(offsets(text).point(pos)) : null;
}

/** One change in UTF-16 offsets of the LF text before it. */
export type RawChange = { from: number; to: number; insert: string };

/** Only a cut carrying this local clipboard entry can transfer an occurrence. */
export const cutType = 'application/x-wuwaterm-cut';
export function cutText(data: DataTransfer, text: string) {
  const transfer = Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-');
  data.setData('text/plain', text);
  data.setData(cutType, transfer);
  return transfer;
}

export type TypedChanges = { base: string; ranges: readonly RawChange[]; transfer?: string; pasted?: boolean };

/**
 * One edit in one place that made a long text out of an empty box, or replaced most of what was there: a pasted
 * article. A passage added to text that stays is work on the user's own manuscript.
 */
export function pastedArticle(previous: string, next: string, typed?: TypedChanges): boolean {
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

export type CompositionTrackerCallbacks = {
  /** Schedule a cross-frame fallback (e.g. requestAnimationFrame -> setTimeout 50ms) and return a cancel function. */
  scheduleFallback(onFire: () => void): () => void;
  /**
   * Flush any queued CM6 DOMObserver mutations synchronously before closing a pending
   * composition on interrupt. Return `true` if CM6 still has a deferred flush queued
   * (e.g. Android `delayedFlush >= 0`), signaling that composition must stay open for
   * the upcoming next-frame flush instead of closing prematurely.
   */
  flushPendingObserver?(): boolean | void;
  /**
   * Flush a closing `{ composing: false }` edit.
   * `syncFromView` is `false` when closing right before applying a new `docChanged`
   * in `updateListener` (so the caller closes with the pre-change text instead
   * of reading the already-mutated `view.state.doc`).
   */
  onFinalize(syncFromView: boolean): void;
};

export type CompositionTracker = {
  isComposing(): boolean;
  isPendingEnd(): boolean;
  /** Called on capture-phase compositionstart or compose-type beforeinput. */
  begin(): void;
  /** Called on capture-phase non-composition beforeinput / keydown / blur. */
  onNonComposeEvent(): void;
  /** Called on bubble-phase contentDOM compositionend (after CM6's own listener). */
  onCompositionEnd(): void;
  /** Close immediately (e.g. EditContext compositionend where textupdate already committed synchronously). */
  finalizeNow(): void;
  /** Close an unclosed prior composition using pre-change text right before applying a new non-IME docChanged. */
  closeBeforeNewEdit(): void;
  /**
   * Called inside CM6 updateListener for every local docChanged.
   * Returns the `composing` flag to pass to `onEdit(nextText, { composing })`.
   */
  onLocalDocChange(viewComposing: boolean, isComposeEvent: boolean): boolean;
  /** Cancel timers and reset state on unmount. */
  dispose(): void;
};

/**
 * Coordinates CodeMirror 6 IME composition boundaries across desktop microtask
 * flushes, Android Chrome's next-frame `DOMObserver.flushSoon()`, and EditContext.
 * Keeps the composition transaction open until the final deferred `docChanged`
 * lands, flushes queued observer mutations on interrupting non-compose events
 * (deferring close if CM6 still holds a queued `delayedFlush`), or closes via the
 * cross-frame fallback for a cancelled/unchanged composition.
 */
export function createCompositionTracker(callbacks: CompositionTrackerCallbacks): CompositionTracker {
  let composing = false;
  let pendingEnd = false;
  let cancelFallback: (() => void) | null = null;

  const clearFallback = () => {
    if (cancelFallback) {
      cancelFallback();
      cancelFallback = null;
    }
  };

  const finalize = (syncFromView: boolean) => {
    clearFallback();
    if (!composing && !pendingEnd) return;
    composing = false;
    pendingEnd = false;
    callbacks.onFinalize(syncFromView);
  };

  const flushAndFinalizeIfPending = () => {
    if (!pendingEnd) return;
    const stillDeferred = callbacks.flushPendingObserver?.() === true;
    if (!stillDeferred && pendingEnd) finalize(true);
  };

  return {
    isComposing: () => composing,
    isPendingEnd: () => pendingEnd,
    begin() {
      flushAndFinalizeIfPending();
      clearFallback();
      composing = true;
      pendingEnd = false;
    },
    onNonComposeEvent() {
      flushAndFinalizeIfPending();
    },
    onCompositionEnd() {
      if (!composing) return;
      clearFallback();
      pendingEnd = true;
      cancelFallback = callbacks.scheduleFallback(() => {
        cancelFallback = null;
        if (pendingEnd) finalize(true);
      });
    },
    finalizeNow() {
      if (!composing && !pendingEnd) return;
      finalize(true);
    },
    closeBeforeNewEdit() {
      if (!composing && !pendingEnd) return;
      finalize(false);
    },
    onLocalDocChange(viewComposing: boolean, isComposeEvent: boolean): boolean {
      if (pendingEnd && !viewComposing) {
        clearFallback();
        composing = false;
        pendingEnd = false;
        return false;
      }
      if (isComposeEvent || viewComposing) {
        clearFallback();
        composing = true;
        pendingEnd = false;
      }
      return composing || viewComposing || isComposeEvent;
    },
    dispose() {
      clearFallback();
      composing = false;
      pendingEnd = false;
    },
  };
}
