// Pure helpers for the semantic-review workbench: text-edit tracking, precedent
// and context selection, request fitting, failure classification, the serial run
// state machine and export shaping. Browser-safe; every coordinate is a Unicode
// scalar index (Array.from), as in Core.
import { serializeWorkfile, MAX_SEMANTIC_TEXTS } from './manuscript.js';
import { validPrecedent } from './semantic-review.js';
import { toDocumentIssue } from './semantic-decisions.js';
import { isBmpText } from './editor-coords.ts';
import { sentenceRangesV2 } from './segmentation.ts';

const scalars = text => Array.from(text);

/** Whether two UTF-16 ranges read the same, compared code unit by code unit (no sliced copies). */
function utf16RangeEquals(a, aFrom, aTo, b, bFrom) {
  const len = aTo - aFrom;
  if (len < 0 || bFrom + len > b.length) return false;
  for (let i = 0; i < len; i++) {
    if (a.charCodeAt(aFrom + i) !== b.charCodeAt(bFrom + i)) return false;
  }
  return true;
}

function scalarLengthRange(text, start, end) {
  if (isBmpText(text)) return end - start;
  let n = end - start;
  for (let i = start; i < end - 1; i++) {
    const high = text.charCodeAt(i);
    if (high >= 0xD800 && high <= 0xDBFF) {
      const low = text.charCodeAt(i + 1);
      if (low >= 0xDC00 && low <= 0xDFFF) { n--; i++; }
    }
  }
  return n;
}

function nextScalarEnd(text, pos) {
  const c = text.charCodeAt(pos);
  if (c >= 0xD800 && c <= 0xDBFF && pos + 1 < text.length) {
    const low = text.charCodeAt(pos + 1);
    if (low >= 0xDC00 && low <= 0xDFFF) return pos + 2;
  }
  return pos + 1;
}

function prevScalarStart(text, end, limit) {
  if (end - 2 >= limit) {
    const low = text.charCodeAt(end - 1);
    if (low >= 0xDC00 && low <= 0xDFFF) {
      const high = text.charCodeAt(end - 2);
      if (high >= 0xD800 && high <= 0xDBFF) return end - 2;
    }
  }
  return end - 1;
}

// ---- edit tracking ----

/**
 * Single replacement turning oldText into newText: longest common Unicode-scalar
 * prefix and suffix (never overlapping). null when the texts are equal.
 * When a raw UTF-16 `range` hint `{ fromUtf16, oldToUtf16, newToUtf16 }` is provided,
 * verifies that text outside the range is identical before expanding common scalar
 * prefix/suffix inward from the range boundaries, falling back to full scan on any
 * mismatch so the result is always value-identical to the full scalar scan.
 * @param {string} oldText
 * @param {string} newText
 * @param {{ fromUtf16: number, oldToUtf16: number, newToUtf16: number } | null} [range]
 * @returns {{start: number, oldEnd: number, newEnd: number} | null}
 */
export function diffSplice(oldText, newText, range = null) {
  if (oldText === newText) return null;
  let prefixU = 0;
  let safeTailU = 0;
  if (
    range
    && Number.isSafeInteger(range.fromUtf16)
    && Number.isSafeInteger(range.oldToUtf16)
    && Number.isSafeInteger(range.newToUtf16)
    && range.fromUtf16 >= 0
    && range.fromUtf16 <= range.oldToUtf16
    && range.oldToUtf16 <= oldText.length
    && range.fromUtf16 <= range.newToUtf16
    && range.newToUtf16 <= newText.length
    && oldText.length - range.oldToUtf16 === newText.length - range.newToUtf16
    && utf16RangeEquals(oldText, 0, range.fromUtf16, newText, 0)
    && utf16RangeEquals(oldText, range.oldToUtf16, oldText.length, newText, range.newToUtf16)
  ) {
    prefixU = range.fromUtf16;
    if (prefixU > 0) {
      const prev = oldText.charCodeAt(prefixU - 1);
      if (prev >= 0xD800 && prev <= 0xDBFF) prefixU--;
    }
    safeTailU = oldText.length - range.oldToUtf16;
    if (safeTailU > 0) {
      const first = oldText.charCodeAt(oldText.length - safeTailU);
      if (first >= 0xDC00 && first <= 0xDFFF) safeTailU--;
    }
  }
  while (prefixU < oldText.length && prefixU < newText.length) {
    const oldNext = nextScalarEnd(oldText, prefixU);
    const newNext = nextScalarEnd(newText, prefixU);
    const len = oldNext - prefixU;
    if (len !== newNext - prefixU) break;
    if (oldText.charCodeAt(prefixU) !== newText.charCodeAt(prefixU)) break;
    if (len === 2 && oldText.charCodeAt(prefixU + 1) !== newText.charCodeAt(prefixU + 1)) break;
    prefixU = oldNext;
  }
  const maxSuffixU = Math.min(oldText.length - prefixU, newText.length - prefixU);
  let initSuffixU = Math.min(safeTailU, maxSuffixU);
  if (initSuffixU > 0) {
    const first = oldText.charCodeAt(oldText.length - initSuffixU);
    if (first >= 0xDC00 && first <= 0xDFFF) initSuffixU--;
  }
  let oldEndU = oldText.length - initSuffixU;
  let newEndU = newText.length - initSuffixU;
  while (oldEndU > prefixU && newEndU > prefixU) {
    const oldPrev = prevScalarStart(oldText, oldEndU, prefixU);
    const newPrev = prevScalarStart(newText, newEndU, prefixU);
    const len = oldEndU - oldPrev;
    if (len !== newEndU - newPrev) break;
    if (oldText.charCodeAt(oldPrev) !== newText.charCodeAt(newPrev)) break;
    if (len === 2 && oldText.charCodeAt(oldPrev + 1) !== newText.charCodeAt(newPrev + 1)) break;
    oldEndU = oldPrev;
    newEndU = newPrev;
  }
  const start = scalarLengthRange(oldText, 0, prefixU);
  const oldMid = scalarLengthRange(oldText, prefixU, oldEndU);
  const newMid = scalarLengthRange(newText, prefixU, newEndU);
  return { start, oldEnd: start + oldMid, newEnd: start + newMid };
}

/** Coordinates only: where the span sits after the edit, or null when the edit touches it. */
export function shiftSpan(span, splice) {
  if (span === null || span === undefined) return null;
  if (splice === null || splice === undefined) return { start: span.start, end: span.end, text: span.text };
  const { start: s, oldEnd, newEnd } = splice;
  if (span.end <= s) return { start: span.start, end: span.end, text: span.text };
  if (oldEnd <= span.start) {
    const delta = newEnd - oldEnd;
    return { start: span.start + delta, end: span.end + delta, text: span.text };
  }
  return null;
}

function sliceEquals(text, span) {
  return scalars(text).slice(span.start, span.end).join('') === span.text;
}

/** Map a span through one edit and check it still reads the same in newText. */
export function mapSpan(span, splice, newText) {
  if (span === null || span === undefined) return null;
  if (splice === null || splice === undefined) return span;
  const mapped = shiftSpan(span, splice);
  return mapped !== null && sliceEquals(newText, mapped) ? mapped : null;
}

/** A region boundary always maps: inside the edit, start goes to the edit start and end to its new end. */
export function mapRegion(region, splice) {
  if (splice === null || splice === undefined) return { start: region.start, end: region.end };
  const { start: s, oldEnd, newEnd } = splice;
  const point = (p, isEnd) => {
    if (p <= s) return p;
    if (p >= oldEnd) return p + (newEnd - oldEnd);
    return isEnd ? newEnd : s;
  };
  const start = point(region.start, false);
  return { start, end: Math.max(start, point(region.end, true)) };
}

export function segmentKey(direction, sourceCore, targetCore) {
  return JSON.stringify([direction, sourceCore, targetCore]);
}

// ---- precedents and context ----

const WS_RE = /\s/u;

function snippetOf(chars, span, limit) {
  const spanLen = span.end - span.start;
  if (spanLen > limit) return null;
  let lo = 0; let hi = chars.length;
  const sentence = sentenceRangesV2(chars).find(([a, b]) => a <= span.start && span.end <= b);
  if (sentence) [lo, hi] = sentence;
  else { lo = Math.max(0, span.start - limit); hi = Math.min(chars.length, span.end + limit); }
  while (lo < span.start && WS_RE.test(chars[lo])) lo++;
  while (hi > span.end && WS_RE.test(chars[hi - 1])) hi--;
  if (hi - lo > limit) {
    const extra = limit - spanLen;
    const left = Math.floor(extra / 2);
    let a = Math.max(lo, span.start - left);
    let b = Math.min(hi, span.end + (extra - (span.start - a)));
    a = Math.max(lo, Math.min(a, b - limit));
    b = Math.min(hi, a + limit);
    lo = a; hi = b;
  }
  return chars.slice(lo, hi).join('');
}

/**
 * Earlier decisions of this document as precedents for the segment at
 * `segmentIndex` (translation-context-v1 / semantic-review-v1, Core ADR 0019).
 * `items` are already in current whole-text coordinates.
 */
export function selectPrecedents({ items, source, pairs, segmentIndex, limit = 12 }) {
  const current = pairs[segmentIndex];
  if (!current) return [];
  const chars = scalars(source);
  const coreStart = current.source.core_start;
  const currentCore = chars.slice(coreStart, current.source.core_end).join('');
  const found = new Map();
  for (const item of items) {
    const span = item?.span;
    if (!span || !(span.end <= coreStart) || span.start < 0 || span.start >= span.end || !sliceEquals(source, span)) continue;
    const surface = span.text;
    const surfaceLen = span.end - span.start;
    if (surfaceLen < 1 || surfaceLen > 32) continue;
    const rendering = item.rendering ?? null;
    if (item.choice === 'not_a_term') { if (rendering !== null) continue; }
    else {
      if (typeof rendering !== 'string') continue;
      const n = scalars(rendering).length;
      if (n < 1 || n > 48) continue;
    }
    const pair = pairs.find(p => span.start >= p.source.core_start && span.end <= p.source.core_end);
    if (!pair) continue;
    const snippet = snippetOf(chars, span, 80);
    if (snippet === null || !snippet.includes(surface)) continue;
    const precedent = {
      surface, choice: item.choice, rendering, snippet,
      anchor: { segment_index: pair.index, source_start: span.start - pair.source.core_start, source_end: span.end - pair.source.core_start },
      scope: 'occurrence',
    };
    if (!validPrecedent(precedent)) continue;
    const entry = { precedent, distance: coreStart - span.end, start: span.start, inCurrent: currentCore.includes(surface) };
    const key = JSON.stringify([surface, item.choice, rendering]);
    const prev = found.get(key);
    if (!prev || entry.distance < prev.distance) found.set(key, entry);
  }
  return [...found.values()]
    .sort((x, y) => Number(y.inCurrent) - Number(x.inCurrent) || x.distance - y.distance || y.start - x.start)
    .slice(0, limit)
    .map(entry => entry.precedent);
}

/** Tail (<= 400 scalars) of the previous pair's cores, or null when there is nothing to say. */
export function contextBefore({ pairs, segmentIndex, source, target }) {
  const prev = segmentIndex > 0 ? pairs[segmentIndex - 1] : undefined;
  if (!prev) return null;
  const tail = (text, region) => scalars(text).slice(region.core_start, region.core_end).slice(-400).join('');
  const before = { source: tail(source, prev.source), target: tail(target, prev.target) };
  return before.source === '' && before.target === '' ? null : before;
}

// ---- request fitting ----

const byteLength = body => new TextEncoder().encode(JSON.stringify(body)).length;

function halve(text) { const chars = scalars(text); return chars.slice(chars.length - Math.floor(chars.length / 2)).join(''); }

/**
 * Trim a request to the byte limit without touching the input or the source
 * text: furthest precedents first, then the previous-segment context, then
 * the user's explicit references (memory references, document anchor and user
 * glossary, in that order).
 * @returns {{body: object, bytes: number, droppedPrecedents: number, contextTrimmed: boolean, fits: boolean}}
 */
export function fitRequestBody(body, maxBytes = 32768) {
  const next = JSON.parse(JSON.stringify(body));
  let bytes = byteLength(next);
  let droppedPrecedents = 0;
  let contextTrimmed = false;
  const semantic = Object.hasOwn(next, 'review_version') || Array.isArray(next.precedents);
  const precedents = semantic ? next.precedents : next.context?.precedents;
  if (Array.isArray(precedents)) {
    while (bytes > maxBytes && precedents.length > 0) {
      precedents.pop();
      droppedPrecedents++;
      contextTrimmed = true;
      bytes = byteLength(next);
    }
  }
  while (bytes > maxBytes && next.context && typeof next.context === 'object' && next.context.before) {
    const before = next.context.before;
    contextTrimmed = true;
    before.source = halve(before.source);
    before.target = halve(before.target);
    if (before.source === '' && before.target === '') {
      if (semantic) delete next.context;
      else {
        delete next.context.before;
        if (Object.keys(next.context).length === 0) delete next.context;
      }
    }
    bytes = byteLength(next);
  }
  if (!semantic && next.context && typeof next.context === 'object') {
    if (Array.isArray(next.context.memory_references)) {
      let trimmedMemory = false;
      while (bytes > maxBytes && next.context.memory_references.length > 0) {
        next.context.memory_references.pop();
        contextTrimmed = true;
        trimmedMemory = true;
        bytes = byteLength(next);
      }
      if (trimmedMemory && next.context.memory_references.length === 0) {
        delete next.context.memory_references;
        bytes = byteLength(next);
      }
    }
    if (bytes > maxBytes && Object.hasOwn(next.context, 'document_anchor')) {
      delete next.context.document_anchor;
      contextTrimmed = true;
      bytes = byteLength(next);
    }
    if (Array.isArray(next.context.user_glossary_references)) {
      let trimmedGlossary = false;
      while (bytes > maxBytes && next.context.user_glossary_references.length > 0) {
        next.context.user_glossary_references.pop();
        contextTrimmed = true;
        trimmedGlossary = true;
        bytes = byteLength(next);
      }
      if (trimmedGlossary && next.context.user_glossary_references.length === 0) {
        delete next.context.user_glossary_references;
        bytes = byteLength(next);
      }
    }
  }
  return { body: next, bytes, droppedPrecedents, contextTrimmed, fits: bytes <= maxBytes };
}

// ---- failures and the serial run ----

// Only a refusal the Site makes BEFORE admitting (and charging) a request may be
// retried automatically. Every failure after admission, including an upstream
// rate limit, was already charged to the shared pool: it is never resent without
// the user asking for it.
const WAIT = new Set(['shared_pool_busy']);
const PAUSE = new Set(['translation_pool_exhausted', 'reviews_pool_exhausted', 'llm_budget_exhausted', 'translation_disabled']);
const STOP = new Set(['llm_unavailable', 'semantic_review_unavailable', 'site_not_configured', 'upstream_unauthorized',
  'upstream_forbidden', 'unauthorized', 'forbidden', 'upstream_rate_limited', 'rate_limited']);

/** @returns {{action: 'wait', seconds: number} | {action: 'pause_quota' | 'stop' | 'manual_retry' | 'segment_failed'}} */
export function classifyFailure({ reason, retryAfterSeconds } = {}) {
  if (WAIT.has(reason)) {
    const seconds = Number.isFinite(retryAfterSeconds) ? Math.min(600, Math.max(5, retryAfterSeconds)) : 30;
    return { action: 'wait', seconds };
  }
  if (PAUSE.has(reason)) return { action: 'pause_quota' };
  if (STOP.has(reason)) return { action: 'stop' };
  if (reason === 'upstream_timeout') return { action: 'manual_retry' };
  return { action: 'segment_failed' };
}

/** Whether a paused run's code is a used-up quota (the run paused itself) rather than a failure that arrived during a user pause. */
export function isQuotaPause(code) {
  return PAUSE.has(code);
}

export function initialRun() {
  return { kind: null, phase: 'idle', items: [], waitUntil: null, stopCode: null, stopRequestId: null, stopRetryAfter: null, streak: { code: null, count: 0 } };
}

const patchItem = (state, key, patch) => state.items.map(item => (item.key === key ? { ...item, ...patch } : item));
const open = state => state.items.some(item => item.status === 'queued' || item.status === 'sending');
// Nothing queued or in flight any more: a running, paused or waiting run is complete.
const settle = state => (['running', 'paused', 'waiting'].includes(state.phase) && !open(state)
  ? { ...state, phase: 'done', waitUntil: null } : state);

/** Serial run state machine; the caller performs the request and reports back with sent/done/failed. */
export function runReducer(state, event) {
  const item = event.key === undefined ? undefined : state.items.find(i => i.key === event.key);
  switch (event.type) {
    case 'start': {
      const items = event.items.map(i => ({ key: i.key, index: i.index, status: 'queued', code: null, attempt: 0 }));
      return { ...initialRun(), kind: event.kind, items, phase: items.length ? 'running' : 'done' };
    }
    case 'sent':
      return item && item.status === 'queued' ? { ...state, items: patchItem(state, event.key, { status: 'sending', attempt: (item.attempt ?? 0) + 1 }) } : state;
    case 'done':
      return item ? settle({ ...state, items: patchItem(state, event.key, { status: 'done', code: null }), streak: { code: null, count: 0 } }) : state;
    case 'failed': {
      if (!item) return state;
      const action = event.classification?.action;
      // The failed response's request id, shown with the failure; `waited` is the wait a refused send was told to make before the
      // same item goes out again, shown while it is resent.
      const requestId = typeof event.requestId === 'string' && event.requestId ? event.requestId : null;
      if (action === 'segment_failed' || action === 'manual_retry') {
        const count = state.streak.code === event.code ? state.streak.count + 1 : 1;
        const next = { ...state, items: patchItem(state, event.key, { status: 'failed', code: event.code, requestId, waited: null }), streak: { code: event.code, count } };
        return count >= 2 ? { ...next, phase: 'stopped', stopCode: event.code, stopRequestId: requestId, waitUntil: null } : settle(next);
      }
      if (action === 'wait') {
        const items = patchItem(state, event.key, { status: 'queued', code: null, waited: event.classification.seconds });
        // A user pause stays a pause: the run must not resume on its own.
        if (state.phase === 'paused') return { ...state, items };
        return { ...state, items, phase: 'waiting', waitUntil: event.now + event.classification.seconds * 1000 };
      }
      const items = patchItem(state, event.key, { status: 'queued', code: null, waited: null });
      if (action === 'pause_quota') return { ...state, items, phase: 'paused', waitUntil: null, stopCode: event.code, stopRequestId: requestId };
      // The user paused while this request was in flight: the run stays paused rather than turning into a stop, keeps the
      // failure for the paused line, and continuing resends the item.
      return {
        ...state, items, phase: state.phase === 'paused' ? 'paused' : 'stopped', waitUntil: null,
        stopCode: event.code, stopRequestId: requestId, stopRetryAfter: state.kind === 'translate' ? event.retryAfter ?? null : null,
      };
    }
    case 'pause':
      return state.phase === 'running' || state.phase === 'waiting' ? { ...state, phase: 'paused', waitUntil: null } : state;
    case 'resume':
      return ['paused', 'waiting', 'stopped'].includes(state.phase)
        ? settle({ ...state, phase: 'running', waitUntil: null, stopCode: null, stopRequestId: null, stopRetryAfter: null, streak: { code: null, count: 0 } }) : state;
    case 'retry': {
      if (!item || item.status !== 'failed') return state;
      const next = { ...state, items: patchItem(state, event.key, { status: 'queued', code: null }) };
      return state.phase === 'done' || state.phase === 'idle' ? { ...next, phase: 'running' } : next;
    }
    case 'extend': {
      // Items that became due during the run (a long-manuscript term run after the live basis changed): new keys only,
      // queued, the whole list kept in segment order. Items already in the list, whatever their status, are left alone.
      const known = new Set(state.items.map(i => i.key));
      const added = (event.items ?? []).filter(i => !known.has(i.key) && known.add(i.key))
        .map(i => ({ key: i.key, index: i.index, status: 'queued', code: null, attempt: 0 }));
      if (!added.length || !['running', 'paused', 'waiting', 'stopped'].includes(state.phase)) return state;
      return { ...state, items: [...state.items, ...added].sort((a, b) => a.index - b.index) };
    }
    case 'size': {
      // Core says how many units a translation run has; the count shown until then came from the editor's segments.
      if (!['running', 'paused', 'waiting', 'stopped'].includes(state.phase)) return state;
      const items = state.items.filter(i => i.index < event.total || i.status !== 'queued');
      for (let index = items.length; index < event.total; index += 1) {
        items.push({ key: `tr#${index}`, index, status: 'queued', code: null, attempt: 0 });
      }
      return items.length === state.items.length ? state : { ...state, items };
    }
    case 'skip':
      // The segment text changed under the run: neither a success nor a failure.
      return item && (item.status === 'queued' || item.status === 'sending')
        ? settle({ ...state, items: patchItem(state, event.key, { status: 'skipped', code: 'segment_changed' }) }) : state;
    case 'reset':
      return initialRun();
    default:
      return state;
  }
}

/** The next item to send: only while running and nothing is in flight. */
export function nextQueued(state) {
  if (state.phase !== 'running' || state.items.some(item => item.status === 'sending')) return null;
  return state.items.find(item => item.status === 'queued') ?? null;
}

/**
 * The next item to send, given the send the caller has just started (`pending`,
 * `{key, attempt}`) and may not see in `state` yet. Whether the run moves on
 * depends only on this state: an earlier send that has finished never holds the
 * run back, however late its promise settles.
 */
export function nextToSend(state, pending) {
  if (pending) {
    const item = state.items.find(i => i.key === pending.key);
    if (item && (item.attempt ?? 0) < pending.attempt) return null;
  }
  return nextQueued(state);
}

/**
 * What the run is doing, as a stable word for the UI (text and a data attribute): idle, running, retrying (the
 * request in flight is not the item's first), waiting (rate limited, resumes on its own), paused (by the user or a
 * used-up quota), failed (stopped by a failure, or finished with failed segments) or done.
 */
export function runDisplayState(state) {
  if (state.kind === null || state.phase === 'idle') return 'idle';
  if (state.phase === 'running') return state.items.some(i => i.status === 'sending' && (i.attempt ?? 0) > 1) ? 'retrying' : 'running';
  if (state.phase === 'waiting' || state.phase === 'paused') return state.phase;
  if (state.phase === 'stopped') return 'failed';
  return state.items.some(i => i.status === 'failed') ? 'failed' : 'done';
}

/**
 * One item's state for the UI: queued, sending, retrying (attempt > 1), waiting (the item a rate limit put back,
 * resent on its own), paused (queued in a paused run), failed (including the item a stop put back), skipped or done.
 */
export function itemDisplayState(state, item) {
  if (item.status === 'sending') return (item.attempt ?? 0) > 1 ? 'retrying' : 'sending';
  if (item.status === 'queued') {
    const tried = (item.attempt ?? 0) > 0;
    if (state.phase === 'waiting' && tried) return 'waiting';
    if (state.phase === 'stopped') return tried ? 'failed' : 'paused';
    // A failure that arrived during a user pause is shown as one; a quota pause or a plain pause is not.
    if (state.phase === 'paused') return tried && state.stopCode && !PAUSE.has(state.stopCode) ? 'failed' : 'paused';
    return 'queued';
  }
  return item.status;
}

export function runProgress(state) {
  return {
    done: state.items.filter(item => item.status === 'done').length,
    failed: state.items.filter(item => item.status === 'failed').length,
    skipped: state.items.filter(item => item.status === 'skipped').length,
    total: state.items.length,
  };
}

// ---- issues, decisions, history, export ----

/** A segment report's issues in whole-document coordinates, tagged with the segment index. */
export function placeSegmentIssues({ report, pair }) {
  return report.issues.map(issue => toDocumentIssue(issue, pair));
}

function through(span, splices, finalText) {
  if (span === null || span === undefined) return null;
  let mapped = span;
  for (const splice of splices ?? []) {
    mapped = shiftSpan(mapped, splice);
    if (mapped === null) return null;
  }
  return sliceEquals(finalText, mapped) ? mapped : null;
}

/**
 * Follow an issue through the edits made since it was reported. Splices are
 * applied in order (coordinates only); the text is checked once, against the
 * current text. A span that cannot be followed makes the issue stale.
 */
export function liveIssue(issue, { sourceSplices, targetSplices, source, target }) {
  const sourceSpan = through(issue.source_span, sourceSplices, source);
  const targetSpan = through(issue.target_span, targetSplices, target);
  const original = issue.suggestion?.target_span ?? null;
  const suggestionSpan = through(original, targetSplices, target);
  const stale = (issue.source_span != null && sourceSpan === null)
    || (issue.target_span != null && targetSpan === null)
    || (original !== null && suggestionSpan === null);
  return { ...issue, live: { source_span: sourceSpan, target_span: targetSpan, suggestion_span: suggestionSpan }, stale };
}

/**
 * Choose the old whole texts that `ignored` decisions need and that still fit in
 * the workfile. `candidates` are {revision, text}, newest first, revisions already
 * computed by the caller. The oldest candidate goes first when the file is too large.
 * @returns {{texts: {revision: string, text: string}[], dropped: number}}
 */
export function semanticTextsWithinBudget({ payload, candidates, currentTexts }) {
  const needed = new Set((payload.semantic_decisions ?? []).filter(d => d.decision === 'ignored')
    .flatMap(d => [d.source_revision, d.target_revision]));
  const seen = new Set();
  const texts = [];
  for (const entry of candidates) {
    if (!needed.has(entry.revision) || seen.has(entry.revision)
      || entry.text === currentTexts.source || entry.text === currentTexts.target) continue;
    seen.add(entry.revision);
    texts.push({ revision: entry.revision, text: entry.text });
    if (texts.length === MAX_SEMANTIC_TEXTS) break;
  }
  let dropped = 0;
  for (;;) {
    try {
      serializeWorkfile({ ...payload, semantic_texts: texts });
      return { texts, dropped };
    } catch (error) {
      if (error?.code !== 'workfile_too_large') throw error;
      if (texts.length === 0) return { texts, dropped };
      texts.pop();
      dropped++;
    }
  }
}

/** Reference snapshot of the segments whose current text still equals what was sent. */
export function historySnapshot({ source, target, direction, segments }) {
  const s = scalars(source);
  const t = scalars(target);
  const ok = (chars, region, sent) => Number.isSafeInteger(region?.start) && Number.isSafeInteger(region?.end)
    && region.start >= 0 && region.start <= region.end && region.end <= chars.length
    && chars.slice(region.start, region.end).join('') === sent;
  const kept = segments
    .filter(seg => ok(s, seg.sourceRegion, seg.sentSource) && ok(t, seg.targetRegion, seg.sentTarget))
    .sort((a, b) => a.segment_index - b.segment_index)
    .slice(0, 64)
    .map(seg => ({
      segment_index: seg.segment_index,
      source_start: seg.sourceRegion.start, source_end: seg.sourceRegion.end,
      target_start: seg.targetRegion.start, target_end: seg.targetRegion.end,
      report: seg.report,
    }));
  return kept.length === 0 ? null : { source, target, direction, segments: kept };
}

export const EXPORT_STATUSES = Object.freeze(['pending', 'accepted', 'adjusted', 'ignored', 'needs_reconfirmation', 'previously_applied', 'stale']);

const statusOf = (statuses, id) => (statuses instanceof Map ? statuses.get(id) : statuses?.[id]);

/** Flat rows for the Markdown export; `statuses` is a Map or object keyed by issue id. */
export function semanticExportItems({ issues, statuses }) {
  return issues.map(issue => {
    const given = statusOf(statuses, issue.id);
    return {
      issue_id: issue.id,
      category: issue.category,
      confidence: issue.confidence,
      segment_index: issue.segment_index ?? null,
      source_excerpt: issue.source_excerpt ?? null,
      target_excerpt: issue.target_excerpt ?? null,
      rationale: issue.rationale,
      suggestion: issue.suggestion ? issue.suggestion.replacement : null,
      suggestion_withheld: issue.suggestion_withheld ?? null,
      status: EXPORT_STATUSES.includes(given) ? given : (issue.stale ? 'stale' : 'pending'),
    };
  });
}

export function semanticIssuesResolved(statuses) {
  const values = statuses instanceof Map ? [...statuses.values()] : Object.values(statuses ?? {});
  return values.filter(v => v === 'accepted' || v === 'adjusted' || v === 'ignored').length;
}
