// @ts-check
// document-translation-v1 wire rules, read by the same-origin proxy and the workbench. Pure and browser-safe; every offset counts
// Unicode scalars, as Core does.
import { PROMPT_REFERENCES_SHAPE, validPromptReferences } from './knowledge-query.js';
import { readSseBlock } from './sse-frame.js';
import { offsets } from './text-offsets.js';
import { boundedText } from './wire-text.js';
import { pickWire, wireShape } from './wire-pick.js';

// Segmentation ignores whitespace, but U+FEFF is part of the source.
export const DOCUMENT_CONTENT = /[\S\uFEFF]/u;
export const CAPABILITY_DOCUMENT_TRANSLATION = 'document-translation-v1';
/** The page's number for one translation (lib/translation-number.ts). For the proxy only: Core never sees it. */
export const TRANSLATION_RUN_HEADER = 'x-wuwaterm-translation-run';

// The request fields this Web sends. It never sends protected structures, dictionary fallback or a call budget.
export const DOCUMENT_TRANSLATION_WIRE_KEYS = Object.freeze({
  DocumentTranslationRequest: Object.freeze([
    'source', 'to', 'scope', 'done', 'choices', 'profiles', 'glossary', 'examples',
    'document_memory', 'retrieval_mode', 'include_prompt_references', 'include_drafts', 'max_units',
  ]),
  DocumentDoneBody: Object.freeze(['start', 'end', 'target', 'origin', 'baseline', 'refs']),
  DocumentReferenceBody: Object.freeze(['kind', 'source', 'target']),
  DocumentChoiceBody: Object.freeze(['start', 'end', 'choice', 'rendering']),
  DocumentAnchorEntityProfileBody: Object.freeze(['name', 'rendering', 'pronoun', 'address']),
  UserGlossaryReferenceBody: Object.freeze(['id', 'source', 'target', 'direction', 'kind', 'note']),
  DocumentExampleBody: Object.freeze(['start', 'end', 'source', 'target', 'match_kind']),
  DocumentStartEventBody: Object.freeze(['request_id', 'direction', 'units', 'remaining']),
  DocumentUnitEventBody: Object.freeze(['start', 'end', 'core_start', 'core_end']),
  DocumentDraftEventBody: Object.freeze(['start', 'text']),
  DocumentSegmentEventBody: Object.freeze([
    'start', 'end', 'core_start', 'core_end', 'text', 'kind', 'prompt_references', 'dictionary_miss',
  ]),
  DocumentUsageBody: Object.freeze(['model_calls']),
  DocumentCompleteEventBody: Object.freeze(['status', 'reason', 'retry_after', 'usage']),
  DocumentErrorEventBody: Object.freeze(['request_id', 'code', 'message', 'detail', 'retryable', 'retry_after', 'usage']),
});
const W = DOCUMENT_TRANSLATION_WIRE_KEYS;
const usage = { usage: wireShape(W.DocumentUsageBody) };
const SHAPES = Object.freeze({
  start: wireShape(W.DocumentStartEventBody),
  unit: wireShape(W.DocumentUnitEventBody),
  draft: wireShape(W.DocumentDraftEventBody),
  segment: wireShape(W.DocumentSegmentEventBody, { prompt_references: PROMPT_REFERENCES_SHAPE }),
  complete: wireShape(W.DocumentCompleteEventBody, usage),
  error: wireShape(W.DocumentErrorEventBody, usage),
});

export const DOCUMENT_SEGMENT_KINDS = Object.freeze(['noop', 'exact', 'fuzzy', 'llm', 'dictionary_fallback']);
export const DOCUMENT_PARTIAL_REASONS = Object.freeze(['unit_limit', 'time_limit', 'rate_limited', 'call_limit']);
export const LLM_FAILURE_DETAILS = Object.freeze([
  'not_configured',
  'auth_failed',
  'insufficient_balance',
  'model_not_found',
  'invalid_parameters',
  'timeout',
  'truncated_output',
  'upstream_error',
  'invalid_response',
  'connection_failed',
]);

/** @param {unknown} value @returns {value is Record<string, any>} */
const plain = value => Boolean(value) && typeof value === 'object' && !Array.isArray(value);
/** @param {unknown} value @returns {value is number} */
const count = value => Number.isSafeInteger(value) && /** @type {number} */ (value) >= 0;
/** @param {unknown} value */
const output = value => typeof value === 'string' && value.length <= 60_000
  && !/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/u.test(value);
/** @param {Record<string, any>} value */
const bounds = value => [value.start, value.core_start, value.core_end, value.end].every(count)
  && value.start <= value.core_start && value.core_start <= value.core_end && value.core_end <= value.end;
/** @param {unknown} value */
const delay = value => value === undefined || value === null || (typeof value === 'number' && value >= 0);

/** @type {Record<string, (value: Record<string, any>) => boolean>} */
const VALID = {
  start: value => boundedText(value.request_id) && (value.direction === 'en' || value.direction === 'zh')
    && count(value.units) && count(value.remaining),
  unit: bounds,
  draft: value => count(value.start) && output(value.text),
  segment: value => bounds(value) && output(value.text) && DOCUMENT_SEGMENT_KINDS.includes(value.kind)
    && typeof value.dictionary_miss === 'boolean'
    && (value.prompt_references === undefined || value.prompt_references === null || validPromptReferences(value.prompt_references)),
  complete: value => (value.status === 'done' || value.status === 'partial')
    && (value.reason === undefined || value.reason === null || DOCUMENT_PARTIAL_REASONS.includes(value.reason))
    && delay(value.retry_after) && plain(value.usage) && count(value.usage.model_calls),
  error: value => boundedText(value.request_id) && boundedText(value.code, 128) && boundedText(value.message, 1_000)
    && (value.detail === undefined || value.detail === null || boundedText(value.detail, 128))
    && typeof value.retryable === 'boolean' && delay(value.retry_after) && plain(value.usage) && count(value.usage.model_calls),
};

/**
 * Decode one event block. Null for a block with no event (a keepalive comment) and for a draft that cannot be read: a preview
 * must never fail a paid translation. Throws for anything else this Web does not accept. `value` is cut to the fields read here;
 * `raw` is all of it, for the sensitive-value check.
 * @param {string} block
 */
export function decodeDocumentFrame(block) {
  const { eventName, data, hasComment } = readSseBlock(block);
  if (!eventName && !data) return { eventName: '', value: null, raw: null, hasComment };
  if (!Object.hasOwn(SHAPES, eventName)) throw new Error('unknown document event');
  const raw = JSON.parse(data);
  const value = pickWire(raw, SHAPES[/** @type {keyof typeof SHAPES} */ (eventName)]);
  if (plain(value) && VALID[eventName](value)) return { eventName, value, raw, hasComment };
  if (eventName === 'draft') return { eventName: '', value: null, raw: null, hasComment };
  throw new Error(`invalid document ${eventName} event`);
}

/** @param {unknown} list @param {number} length */
const ranges = (list, length) => Array.isArray(list) && list.every((item, i) => plain(item)
  && count(item.start) && count(item.end) && item.start < item.end && item.end <= length
  && (!i || list[i - 1].end <= item.start));

/**
 * The envelope and the ranges the pool is charged by. Everything else in the request is Core's to judge.
 * @param {unknown} value
 */
export function documentSource(value) {
  if (!plain(value) || Object.keys(value).some(key => !W.DocumentTranslationRequest.includes(key))) return null;
  // A lone surrogate is refused by Core, after the pool has been charged.
  if (typeof value.source !== 'string' || !value.source || /\p{Surrogate}/u.test(value.source)) return null;
  if (value.to !== undefined && value.to !== 'en' && value.to !== 'zh') return null;
  if (value.max_units !== undefined && (!count(value.max_units) || value.max_units < 1)) return null;
  const source = offsets(value.source);
  return ['scope', 'done'].every(key => value[key] === undefined || ranges(value[key], source.length))
    && ['choices', 'profiles', 'glossary', 'examples'].every(key => value[key] === undefined || Array.isArray(value[key]))
    ? source : null;
}

/**
 * Subtract checked ranges once in source order. Each gap belongs to a single
 * scope, even when scopes touch. Never use an upstream count to certify it.
 * @param {ReturnType<typeof offsets>} source
 * @param {{scope: {start: number, end: number}[], done?: {start: number, end: number}[]}} input
 */
export function pendingDocument(source, { scope, done = [] }) {
  /** @type {{start: number, end: number}[]} */
  const gaps = [];
  let prior = 0;
  for (const { start, end } of scope) {
    let cursor = start;
    while (prior < done.length && done[prior].start < end) {
      const row = done[prior];
      if (cursor < row.start) gaps.push({ start: cursor, end: row.start });
      cursor = Math.max(cursor, row.end);
      if (cursor > end) break;
      prior++;
    }
    if (cursor < end) gaps.push({ start: cursor, end });
  }

  let next = 0;
  // Core can leave separator-only ranges between checked spans.
  /** @param {number} start @param {number} end */
  const blank = (start, end) => start === end || !DOCUMENT_CONTENT.test(source.text.slice(source.unit(start), source.unit(end)));
  /** @param {number} before */
  const skipBlanks = before => {
    while (next < gaps.length && gaps[next].end <= before && blank(gaps[next].start, gaps[next].end)) next++;
  };
  return {
    done: done.map(({ start, end }) => ({ start, end })),
    count: gaps.reduce((sum, { start, end }) => sum + end - start, 0),
    /** @param {{start: number, end: number, core_start: number, core_end: number}} unit */
    claim({ start, end, core_start: a, core_end: b }) {
      skipBlanks(start);
      const gap = gaps[next];
      if (!gap || start < gap.start || end > gap.end || a >= b || !blank(gap.start, a) || !blank(b, end)) return false;
      if (end === gap.end) next++;
      else gap.start = end;
      return true;
    },
    covered() {
      skipBlanks(source.length);
      return next === gaps.length;
    },
  };
}
