// @ts-check
// document-translation-v1 wire rules, read by the same-origin proxy and the workbench. Pure and browser-safe; every offset counts
// Unicode scalars, as Core does.
import { PROMPT_REFERENCES_SCHEMA } from './knowledge-query.js';
import { readSseBlock } from './sse-frame.js';
import { offsets } from './text-offsets.js';
import {
  isPlainObject,
  matches,
  schemaKeys,
  stripWire,
  TEXT_CONTROL,
  z,
  zBoundedText,
  zCount,
  zNonNegNumber,
  zRequestId,
} from './wire-schema.js';

// Segmentation ignores whitespace, but U+FEFF is part of the source.
export const DOCUMENT_CONTENT = /[\S\uFEFF]/u;
export const CAPABILITY_DOCUMENT_TRANSLATION = 'document-translation-v1';
/** The page's number for one translation (lib/translation-number.ts). For the proxy only: Core never sees it. */
export const TRANSLATION_RUN_HEADER = 'x-wuwaterm-translation-run';

export const DOCUMENT_SEGMENT_KINDS = Object.freeze(/** @type {const} */ (['noop', 'exact', 'fuzzy', 'llm', 'dictionary_fallback']));
export const DOCUMENT_PARTIAL_REASONS = Object.freeze(/** @type {const} */ (['unit_limit', 'time_limit', 'rate_limited', 'call_limit']));
export const LLM_FAILURE_DETAILS = Object.freeze(/** @type {const} */ ([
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
]));

const zOutput = z.string().check(z.maxLength(60_000), z.refine((value) => !TEXT_CONTROL.test(value)));
const zDelay = z.optional(z.nullable(zNonNegNumber));
const USAGE_SCHEMA = z.strictObject({ model_calls: zCount });

const BOUNDS_FIELDS = {
  start: zCount,
  end: zCount,
  core_start: zCount,
  core_end: zCount,
};
/** @param {{ start: number, core_start: number, core_end: number, end: number }} value */
const orderedBounds = (value) => value.start <= value.core_start && value.core_start <= value.core_end && value.core_end <= value.end;

const EVENT_SCHEMAS = Object.freeze({
  start: z.strictObject({
    request_id: zRequestId,
    direction: z.enum(['en', 'zh']),
    units: zCount,
    remaining: zCount,
  }),
  unit: z.strictObject(BOUNDS_FIELDS).check(z.refine(orderedBounds)),
  draft: z.strictObject({
    start: zCount,
    text: zOutput,
  }),
  segment: z.strictObject({
    ...BOUNDS_FIELDS,
    text: zOutput,
    kind: z.enum(DOCUMENT_SEGMENT_KINDS),
    prompt_references: z.optional(z.nullable(PROMPT_REFERENCES_SCHEMA)),
    dictionary_miss: z.boolean(),
  }).check(z.refine(orderedBounds)),
  complete: z.strictObject({
    status: z.enum(['done', 'partial']),
    reason: z.optional(z.nullable(z.enum(DOCUMENT_PARTIAL_REASONS))),
    retry_after: zDelay,
    usage: USAGE_SCHEMA,
  }),
  error: z.strictObject({
    request_id: zRequestId,
    code: zBoundedText(128),
    message: zBoundedText(1_000),
    detail: z.optional(z.nullable(zBoundedText(128))),
    retryable: z.boolean(),
    retry_after: zDelay,
    usage: USAGE_SCHEMA,
  }),
});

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
  DocumentStartEventBody: schemaKeys(EVENT_SCHEMAS.start),
  DocumentUnitEventBody: schemaKeys(EVENT_SCHEMAS.unit),
  DocumentDraftEventBody: schemaKeys(EVENT_SCHEMAS.draft),
  DocumentSegmentEventBody: schemaKeys(EVENT_SCHEMAS.segment),
  DocumentUsageBody: schemaKeys(USAGE_SCHEMA),
  DocumentCompleteEventBody: schemaKeys(EVENT_SCHEMAS.complete),
  DocumentErrorEventBody: schemaKeys(EVENT_SCHEMAS.error),
});

/**
 * Decode one event block. Null for a block with no event (a keepalive comment) and for a draft that cannot be read: a preview
 * must never fail a paid translation. Throws for anything else this Web does not accept. `value` is cut to the fields read here;
 * `raw` is all of it, for the sensitive-value check.
 * @param {string} block
 */
export function decodeDocumentFrame(block) {
  const { eventName, data, hasComment } = readSseBlock(block);
  if (!eventName && !data) return { eventName: '', value: null, raw: null, hasComment };
  if (!Object.hasOwn(EVENT_SCHEMAS, eventName)) throw new Error('unknown document event');
  const schema = EVENT_SCHEMAS[/** @type {keyof typeof EVENT_SCHEMAS} */ (eventName)];
  const raw = JSON.parse(data);
  const value = stripWire(schema, raw);
  if (matches(schema, value)) return { eventName, value, raw, hasComment };
  if (eventName === 'draft') return { eventName: '', value: null, raw: null, hasComment };
  throw new Error(`invalid document ${eventName} event`);
}

const REQUEST_ENVELOPE_SCHEMA = z.strictObject({
  source: z.string().check(z.minLength(1), z.refine((s) => !/\p{Surrogate}/u.test(s))),
  to: z.optional(z.enum(['en', 'zh'])),
  scope: z.optional(z.array(z.unknown())),
  done: z.optional(z.array(z.unknown())),
  choices: z.optional(z.array(z.unknown())),
  profiles: z.optional(z.array(z.unknown())),
  glossary: z.optional(z.array(z.unknown())),
  examples: z.optional(z.array(z.unknown())),
  document_memory: z.optional(z.unknown()),
  retrieval_mode: z.optional(z.unknown()),
  include_prompt_references: z.optional(z.unknown()),
  include_drafts: z.optional(z.unknown()),
  max_units: z.optional(z.int().check(z.gte(1))),
});

/** @param {unknown} list @param {number} length */
const ranges = (list, length) => Array.isArray(list) && list.every((item, i) => isPlainObject(item)
  && Number.isSafeInteger(item.start) && item.start >= 0
  && Number.isSafeInteger(item.end) && item.start < item.end && item.end <= length
  && (!i || /** @type {any} */ (list[i - 1]).end <= item.start));

/**
 * The envelope and the ranges the pool is charged by. Everything else in the request is Core's to judge.
 * @param {unknown} value
 */
export function documentSource(value) {
  if (!matches(REQUEST_ENVELOPE_SCHEMA, value)) return null;
  const input = /** @type {Record<string, any>} */ (value);
  const source = offsets(input.source);
  return (input.scope === undefined || ranges(input.scope, source.length))
    && (input.done === undefined || ranges(input.done, source.length))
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
