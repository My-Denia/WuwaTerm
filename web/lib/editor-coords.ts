// Bidirectional coordinate conversions between raw document Unicode scalar
// offsets (preserving CRLF / CR) and LF-normalized UTF-16 DOM/CodeMirror offsets.
// Zero React or DOM dependencies so unit tests and workers can share it.
import { scalarOffset, type ScalarOffset, type Span, type Utf16Offset } from './workbench-model.ts';

const BMP_CACHE_LIMIT = 4;
const bmpCache = new Map<string, boolean>();

/**
 * Whether `text` holds no surrogate pair (pure BMP; lone surrogates are BMP scalars), cached by the text itself in a bounded
 * LRU. Texts are immutable, so a hit is exact; a miss costs one scan and the entry evicts the oldest beyond the limit.
 */
export function isBmpText(text: string): boolean {
  const cached = bmpCache.get(text);
  if (cached !== undefined) {
    bmpCache.delete(text);
    bmpCache.set(text, cached);
    return cached;
  }
  let bmp = true;
  for (let i = 0; i < text.length - 1; i++) {
    const code = text.charCodeAt(i);
    if (code >= 0xD800 && code <= 0xDBFF) {
      const low = text.charCodeAt(i + 1);
      if (low >= 0xDC00 && low <= 0xDFFF) { bmp = false; break; }
    }
  }
  if (bmpCache.size >= BMP_CACHE_LIMIT) {
    const oldest = bmpCache.keys().next().value;
    if (oldest !== undefined) bmpCache.delete(oldest);
  }
  bmpCache.set(text, bmp);
  return bmp;
}

/** Count Unicode scalars in `text.slice(0, end)` without allocating an array; identical to `Array.from(text.slice(0, end)).length` including lone surrogates. Pure-BMP texts answer in O(1) (scalar count = UTF-16 length); anything else is counted exactly. */
export function scalarLength(text: string, end = text.length): number {
  const limit = Math.max(0, Math.min(text.length, end));
  if (isBmpText(text)) return limit;
  let n = limit;
  for (let i = 0; i < limit - 1; i += 1) {
    const high = text.charCodeAt(i);
    if (high >= 0xD800 && high <= 0xDBFF) {
      const low = text.charCodeAt(i + 1);
      if (low >= 0xDC00 && low <= 0xDFFF) {
        n -= 1;
        i += 1;
      }
    }
  }
  return n;
}

/** Normalize CRLF and lone CR to LF for DOM/CodeMirror display without mutating raw document bytes. */
export function normalizeLineBreaks(text: string): string {
  return text.indexOf('\r') === -1 ? text : text.replace(/\r\n?/g, '\n');
}

/** Map a UTF-16 offset in raw text (with CRLF/CR) to an LF-normalized UTF-16 offset. */
export function domOffset(rawText: string, offset: Utf16Offset | number): number {
  const end = offset < 0 ? Math.max(0, rawText.length + offset) : Math.min(rawText.length, offset);
  if (rawText.indexOf('\r') === -1) return end;
  let dom = end;
  for (let i = 0; i < end - 1; i += 1) {
    if (rawText.charCodeAt(i) === 13 && rawText.charCodeAt(i + 1) === 10) {
      dom -= 1;
      i += 1;
    }
  }
  return dom;
}

/** Map an LF-normalized UTF-16 offset back to a UTF-16 offset in raw text. */
export function rawOffset(rawText: string, domPos: number): number | null {
  if (domPos < 0) return null;
  if (rawText.indexOf('\r') === -1) return domPos <= rawText.length ? domPos : null;
  let raw = 0;
  for (let dom = 0; dom < domPos; dom += 1) {
    if (raw >= rawText.length) return null;
    raw += rawText.charCodeAt(raw) === 13 && rawText.charCodeAt(raw + 1) === 10 ? 2 : 1;
  }
  return raw;
}

/** Map a raw Unicode scalar offset to a raw UTF-16 offset without allocating a scalar array. */
export function scalarToRawUtf16(rawText: string, scalar: number): number | null {
  if (!Number.isInteger(scalar) || scalar < 0) return null;
  if (isBmpText(rawText)) return scalar <= rawText.length ? scalar : null;
  let raw = 0;
  let count = 0;
  while (count < scalar) {
    if (raw >= rawText.length) return null;
    const high = rawText.charCodeAt(raw);
    if (high >= 0xD800 && high <= 0xDBFF && raw + 1 < rawText.length) {
      const low = rawText.charCodeAt(raw + 1);
      if (low >= 0xDC00 && low <= 0xDFFF) {
        raw += 2;
        count += 1;
        continue;
      }
    }
    raw += 1;
    count += 1;
  }
  return raw;
}

/** Map a raw Unicode scalar offset to an LF-normalized UTF-16 offset (textarea / CM6). */
export function scalarToDomUtf16(rawText: string, scalar: number): number | null {
  const utf16 = scalarToRawUtf16(rawText, scalar);
  if (utf16 === null) return null;
  return domOffset(rawText, utf16);
}

export type RawTextMapper = {
  readonly totalScalars: number;
  scalarToRawUtf16(scalar: number): number | null;
  scalarToDomUtf16(scalar: number): number | null;
  matchesSpan(start: number, end: number, expectedText: string): boolean;
  locateDomSpan(start: number, end: number, expectedText?: string): { from: number; to: number } | null;
};

const MAPPER_BLOCK_SHIFT = 8; // 256 scalars per checkpoint

/**
 * Reusable zero-array-allocation scalar -> raw/DOM UTF-16 mapper for batch span
 * verification and highlight placement on large manuscripts.
 * Exact equivalent of `scalarToUtf16`, `scalarToDomUtf16`, and `highlightSegments`.
 */
export function createRawTextMapper(rawText: string): RawTextMapper {
  const len = rawText.length;
  const rawCheckpoints: number[] = [0];
  const domCheckpoints: number[] = [0];
  let raw = 0;
  let dom = 0;
  let scalars = 0;
  let hasAstral = false;
  let hasCrLf = false;
  while (raw < len) {
    const c = rawText.charCodeAt(raw);
    if (c >= 0xD800 && c <= 0xDBFF && raw + 1 < len) {
      const low = rawText.charCodeAt(raw + 1);
      if (low >= 0xDC00 && low <= 0xDFFF) {
        hasAstral = true;
        raw += 2;
        dom += 2;
        scalars += 1;
        if ((scalars & ((1 << MAPPER_BLOCK_SHIFT) - 1)) === 0) {
          rawCheckpoints.push(raw);
          domCheckpoints.push(dom);
        }
        continue;
      }
    }
    if (c === 10 && raw > 0 && rawText.charCodeAt(raw - 1) === 13) {
      hasCrLf = true;
      raw += 1;
    } else {
      raw += 1;
      dom += 1;
    }
    scalars += 1;
    if ((scalars & ((1 << MAPPER_BLOCK_SHIFT) - 1)) === 0) {
      rawCheckpoints.push(raw);
      domCheckpoints.push(dom);
    }
  }
  const totalScalars = scalars;
  const direct = !hasAstral && !hasCrLf;

  const lookup = (scalar: number): { raw: number; dom: number } | null => {
    if (!Number.isInteger(scalar) || scalar < 0 || scalar > totalScalars) return null;
    if (direct) return { raw: scalar, dom: scalar };
    const block = scalar >> MAPPER_BLOCK_SHIFT;
    let r = rawCheckpoints[block];
    let d = domCheckpoints[block];
    let s = block << MAPPER_BLOCK_SHIFT;
    while (s < scalar) {
      const c = rawText.charCodeAt(r);
      if (c >= 0xD800 && c <= 0xDBFF && r + 1 < len) {
        const low = rawText.charCodeAt(r + 1);
        if (low >= 0xDC00 && low <= 0xDFFF) {
          r += 2;
          d += 2;
          s += 1;
          continue;
        }
      }
      if (c === 10 && r > 0 && rawText.charCodeAt(r - 1) === 13) {
        r += 1;
      } else {
        r += 1;
        d += 1;
      }
      s += 1;
    }
    return { raw: r, dom: d };
  };

  return {
    totalScalars,
    scalarToRawUtf16(scalar: number): number | null {
      return lookup(scalar)?.raw ?? null;
    },
    scalarToDomUtf16(scalar: number): number | null {
      return lookup(scalar)?.dom ?? null;
    },
    matchesSpan(start: number, end: number, expectedText: string): boolean {
      if (start > end) return false;
      const a = lookup(start);
      const b = lookup(end);
      if (!a || !b || a.raw > b.raw) return false;
      return rawText.slice(a.raw, b.raw) === expectedText;
    },
    locateDomSpan(start: number, end: number, expectedText?: string): { from: number; to: number } | null {
      if (start > end) return null;
      const a = lookup(start);
      const b = lookup(end);
      if (!a || !b || a.raw > b.raw) return null;
      if (expectedText !== undefined && rawText.slice(a.raw, b.raw) !== expectedText) return null;
      return { from: a.dom, to: b.dom };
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
