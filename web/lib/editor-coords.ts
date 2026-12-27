// Bidirectional coordinate conversions between raw document Unicode scalar
// offsets (preserving CRLF / CR) and LF-normalized UTF-16 DOM/CodeMirror offsets.
// Zero React or DOM dependencies so unit tests and workers can share it.
import { scalarOffset, type ScalarOffset, type Span, type Utf16Offset } from './workbench-model.ts';

// Each surrogate pair or CRLF consumes two raw units but one destination unit.
// Keep just their raw starts. The ith pair starts at starts[i] - i after folding.
function pairs(starts: readonly number[]) {
  function count(before: number, folded: boolean) {
    let lo = 0, hi = starts.length;
    while (lo < hi) {
      const mid = (lo + hi) >>> 1;
      if (starts[mid]! - (folded ? mid : 0) < before) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  }
  return {
    point: (raw: number) => raw - count(raw - 1, false),
    unit: (point: number) => point + count(point, true),
  };
}

function indexText(text: string) {
  const astral: number[] = [];
  for (const match of text.matchAll(/[\ud800-\udbff][\udc00-\udfff]/g)) astral.push(match.index);
  let lines: ReturnType<typeof pairs> | undefined;
  return {
    text, length: text.length - astral.length, ...pairs(astral),
    get dom() {
      if (!lines) {
        const breaks: number[] = [];
        for (let i = text.indexOf('\r\n'); i >= 0; i = text.indexOf('\r\n', i + 2)) breaks.push(i);
        lines = pairs(breaks);
      }
      return lines;
    },
  };
}

// Share immutable text coordinates across editing, ownership and highlights.
// Keep the existing four-text bound, independent of undo history.
const recent = new Map<string, ReturnType<typeof indexText>>();
export function offsets(text: string) {
  const found = recent.get(text);
  if (found) recent.delete(text);
  else if (recent.size === 4) recent.delete(recent.keys().next().value!);
  const at = found ?? indexText(text);
  recent.set(text, at);
  return at;
}

export function isBmpText(text: string): boolean {
  return offsets(text).length === text.length;
}

export function scalarLength(text: string, end = text.length): number {
  const at = offsets(text);
  return end >= text.length ? at.length : at.point(Math.max(0, end));
}

export function normalizeLineBreaks(text: string): string {
  return text.indexOf('\r') === -1 ? text : text.replace(/\r\n?/g, '\n');
}

export function domOffset(rawText: string, offset: Utf16Offset | number): number {
  const end = offset < 0 ? Math.max(0, rawText.length + offset) : Math.min(rawText.length, offset);
  return offsets(rawText).dom.point(end);
}

export function rawOffset(rawText: string, domPos: number): number | null {
  if (!Number.isInteger(domPos) || domPos < 0) return null;
  const raw = offsets(rawText).dom.unit(domPos);
  return raw <= rawText.length ? raw : null;
}

function locate(at: ReturnType<typeof offsets>, scalar: number) {
  return Number.isInteger(scalar) && scalar >= 0 && scalar <= at.length ? at.unit(scalar) : null;
}

export function scalarToRawUtf16(rawText: string, scalar: number): number | null {
  return locate(offsets(rawText), scalar);
}

export function scalarToDomUtf16(rawText: string, scalar: number): number | null {
  const at = offsets(rawText);
  const raw = locate(at, scalar);
  return raw === null ? null : at.dom.point(raw);
}

export type RawTextMapper = {
  readonly totalScalars: number;
  scalarToRawUtf16(scalar: number): number | null;
  scalarToDomUtf16(scalar: number): number | null;
  matchesSpan(start: number, end: number, expectedText: string): boolean;
  locateDomSpan(start: number, end: number, expectedText?: string): { from: number; to: number } | null;
};

export function createRawTextMapper(rawText: string): RawTextMapper {
  const at = offsets(rawText);
  const raw = (s: number) => locate(at, s);
  return {
    totalScalars: at.length,
    scalarToRawUtf16: raw,
    scalarToDomUtf16(scalar) {
      const pos = raw(scalar);
      return pos === null ? null : at.dom.point(pos);
    },
    matchesSpan(start, end, expectedText) {
      const a = raw(start), b = raw(end);
      return a !== null && b !== null && a <= b && rawText.slice(a, b) === expectedText;
    },
    locateDomSpan(start, end, expectedText) {
      const a = raw(start), b = raw(end);
      if (a === null || b === null || a > b) return null;
      if (expectedText !== undefined && rawText.slice(a, b) !== expectedText) return null;
      return { from: at.dom.point(a), to: at.dom.point(b) };
    },
  };
}

/** Map an LF-normalized UTF-16 offset to a raw Unicode scalar offset. */
export function domUtf16ToScalar(rawText: string, domPos: number): ScalarOffset | null {
  const raw = rawOffset(rawText, domPos);
  if (raw === null) return null;
  return scalarOffset(scalarLength(rawText, raw));
}

export type DomChange = {
  fromA: number;
  toA: number;
  inserted: string;
};

export type EditRangeHint = {
  beforeRevision: number;
  fromUtf16: number;
  oldToUtf16: number;
  newToUtf16: number;
};

/** One change in raw offsets of the text before it. */
export type RawChange = { from: number; to: number; insert: string };

/** The changes one edit made to `base`, each by itself. `hand`: the keyboard or an input method made them, not a paste. */
export type TypedChanges = { base: string; ranges: readonly RawChange[]; hand?: boolean };

export type AppliedRawDomChanges = {
  ranges?: RawChange[];
  text: string;
  fromUtf16: number;
  oldToUtf16: number;
  newToUtf16: number;
};

/**
 * Append `right` to `left` without allowing a standalone trailing `\r` in `left`
 * to fuse with a leading `\n` in `right` into a single `\r\n` (which would swallow
 * one newline when normalized back to LF).
 */
function appendWithoutCrLfFusion(left: string, right: string): string {
  if (left.endsWith('\r') && right.startsWith('\n')) {
    return left.slice(0, -1) + '\n' + right;
  }
  return left + right;
}

/**
 * Compute a single minimal LF-coordinate change between two normalized DOM strings,
 * or null when they are identical.
 */
export function diffDomChange(oldDom: string, newDom: string): DomChange | null {
  if (oldDom === newDom) return null;
  let start = 0;
  const minLen = Math.min(oldDom.length, newDom.length);
  while (start < minLen && oldDom.charCodeAt(start) === newDom.charCodeAt(start)) start += 1;
  let oldEnd = oldDom.length;
  let newEnd = newDom.length;
  while (oldEnd > start && newEnd > start && oldDom.charCodeAt(oldEnd - 1) === newDom.charCodeAt(newEnd - 1)) {
    oldEnd -= 1;
    newEnd -= 1;
  }
  return { fromA: start, toA: oldEnd, inserted: newDom.slice(start, newEnd) };
}

/**
 * Apply ascending, disjoint LF-normalized DOM/CodeMirror change ranges back onto
 * the raw document text and return both the next raw text and one merged covering
 * raw UTF-16 range (`[fromUtf16, oldToUtf16)` -> `[fromUtf16, newToUtf16)`).
 * Guarantees that `rawText.slice(0, fromUtf16) === text.slice(0, fromUtf16)` and
 * `rawText.slice(oldToUtf16) === text.slice(newToUtf16)`, including when standalone
 * `\r` before the edit is normalized to `\n` to prevent CRLF fusion.
 * Returns null if any offset falls outside the raw text.
 */
export function applyDomChangesToRawWithRange(rawText: string, changes: readonly DomChange[]): AppliedRawDomChanges | null {
  if (changes.length === 0) {
    return { text: rawText, fromUtf16: 0, oldToUtf16: 0, newToUtf16: 0 };
  }
  let out = '';
  let rawCursor = 0;
  let fromUtf16 = rawText.length;
  let oldToUtf16 = 0;
  let first = true;
  const ranges: RawChange[] = [];
  for (const change of changes) {
    const rawFrom = rawOffset(rawText, change.fromA);
    const rawTo = rawOffset(rawText, change.toA);
    if (rawFrom === null || rawTo === null || rawFrom < rawCursor || rawTo < rawFrom) {
      return null;
    }
    if (first) {
      fromUtf16 = rawFrom;
      first = false;
    }
    oldToUtf16 = rawTo;
    const prefixChunk = rawText.slice(rawCursor, rawFrom);
    if (out.endsWith('\r') && prefixChunk.startsWith('\n') && out.length - 1 < fromUtf16) {
      fromUtf16 = out.length - 1;
    }
    out = appendWithoutCrLfFusion(out, prefixChunk);
    if (out.endsWith('\r') && change.inserted.startsWith('\n') && out.length - 1 < fromUtf16) {
      fromUtf16 = out.length - 1;
    }
    out = appendWithoutCrLfFusion(out, change.inserted);
    ranges.push({ from: rawFrom, to: rawTo, insert: change.inserted });
    rawCursor = rawTo;
  }
  const suffixChunk = rawText.slice(rawCursor);
  if (out.endsWith('\r') && suffixChunk.startsWith('\n') && out.length - 1 < fromUtf16) {
    fromUtf16 = out.length - 1;
  }
  out = appendWithoutCrLfFusion(out, suffixChunk);
  const tailLen = rawText.length - oldToUtf16;
  const newToUtf16 = out.length - tailLen;
  return { text: out, fromUtf16, oldToUtf16, newToUtf16, ranges };
}

/**
 * Apply ascending, disjoint LF-normalized DOM/CodeMirror change ranges back onto
 * the raw document text so untouched regions keep their exact `\r\n` / `\r` bytes
 * while guaranteeing the invariant `normalizeLineBreaks(result) === expectedDom`.
 * Returns null if any offset falls outside the raw text.
 */
export function applyDomChangesToRaw(rawText: string, changes: readonly DomChange[]): string | null {
  return applyDomChangesToRawWithRange(rawText, changes)?.text ?? null;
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
   * in `updateListener` (so the caller closes with the pre-change raw text instead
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
   * Returns the `composing` flag to pass to `onEdit(nextRaw, { composing })`.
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

/** Build a raw-text Span (preserving CRLF bytes) from an LF-normalized UTF-16 range. */
export function rawSpanFromDomRange(rawText: string, domFrom: number, domTo: number): Span | null {
  if (domFrom === domTo) return null;
  const lo = Math.min(domFrom, domTo);
  const hi = Math.max(domFrom, domTo);
  const start = rawOffset(rawText, lo);
  const end = rawOffset(rawText, hi);
  if (start === null || end === null) return null;
  return {
    start: scalarOffset(scalarLength(rawText, start)),
    end: scalarOffset(scalarLength(rawText, end)),
    text: rawText.slice(start, end),
  };
}
