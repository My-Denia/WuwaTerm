// Unit, BFF proxy, route, SSE parser, content-intent, and controller tests for
// translation-stream-v1 and knowledge-inspect-v1 (Wave 2 W2-W2).
import assert from 'node:assert/strict';
import test from 'node:test';
import { POST as postKnowledgeInspectRoute } from '../app/api/knowledge/inspect/route.ts';
import { POST as postTranslationStreamRoute } from '../app/api/translations/stream/route.ts';
import {
  applySelectedReplacements,
  buildReplacementPreviews,
  detectSingleTermCandidate,
  findSurfaceOccurrences,
  isAdoptedPair,
  resolveFallbackInspectOutcome,
  resolveInspectDirection,
} from '../lib/content-intent.ts';
import {
  CAPABILITY_KNOWLEDGE_INSPECT,
  CAPABILITY_TRANSLATION_STREAM,
  KNOWLEDGE_INSPECT_LIMITS,
  projectKnowledgeInspectResponse,
  validKnowledgeInspectRequest,
  validKnowledgeInspectResponse,
} from '../lib/knowledge-inspect.js';
import { NODE_ENVIRONMENT, createNodeEnvironment } from '../lib/runtime/node.js';
import { projectCapabilities } from '../lib/semantic-review.js';
import { POOL_LIMITS } from '../lib/shared-pool.js';
import {
  assembleStreamPreview,
  consumeTranslationStream,
  createTranslationStreamParser,
} from '../lib/translation-stream.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import {
  parseKnowledgeInspectRequest,
  proxyKnowledgeInspectRequest,
  proxyTranslationStreamRequest,
} from '../lib/wuwaterm-proxy.js';
import { createPool, fixtureEnvironment } from './helpers/pool-fixture.mjs';

const REV = 'a'.repeat(64);
const KB_REV = 'b'.repeat(64);

const json = (body, status = 200, extraHeaders = {}) => new Response(JSON.stringify(body), {
  status,
  headers: { 'content-type': 'application/json', ...extraHeaders },
});

const sseResponse = (frames, { chunkSize, delayMs = 0, signal } = {}) => {
  const encoder = new TextEncoder();
  const payload = encoder.encode(frames.join(''));
  const step = chunkSize ?? payload.byteLength;
  const stream = new ReadableStream({
    async start(controller) {
      for (let offset = 0; offset < payload.byteLength; offset += step) {
        if (signal?.aborted) {
          controller.close();
          return;
        }
        if (delayMs > 0) await new Promise(resolve => setTimeout(resolve, delayMs));
        controller.enqueue(payload.slice(offset, Math.min(payload.byteLength, offset + step)));
      }
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { 'content-type': 'text/event-stream; charset=utf-8' },
  });
};

const sampleInspectResponse = (over = {}) => ({
  request_id: 'req-inspect-1',
  surface: '今汐',
  provenance: 'official_confirmed',
  provenance_reason: 'Exact match in official terms dictionary.',
  knowledge_status: 'available',
  knowledge_revision: KB_REV,
  official: {
    zh: '今汐',
    en: 'Jinhsi',
    ja: '今汐',
    ko: '금희',
    category: 'resonator',
    dictionary: {
      revision: REV,
      schema_version: '3.7.0',
      source_commit: 'abc1234',
      source_game_version: '3.7.0',
    },
  },
  dossiers: [{
    card_id: 'card:jinhsi',
    entity_id: 'resonator:jinhsi',
    entity_type: 'resonator',
    field_role: 'character',
    zh: '今汐',
    zh_hant: '今汐',
    en: 'Jinhsi',
    pronoun: 'she',
    summary: 'Magistrate of Jinzhou.',
    relations: [{
      relation_type: 'affiliated_with',
      target: 'region:jinzhou',
      label_zh: '今州',
      label_en: 'Jinzhou',
    }],
  }],
  senses: [{
    surface: '今汐',
    en_norm: 'jinhsi',
    field_role: 'character',
    key_family: 'role',
    occurrence_count: 42,
    is_multi_translation: false,
    is_multi_role: false,
  }],
  phrases: [{
    phrase_zh: '今州令尹',
    phrase_en: 'Jinzhou Magistrate',
    support: 12,
    dice: 0.85,
    pmi: 6.2,
  }],
  relations: [{
    relation_type: 'located_in',
    direction: 'outgoing',
    related_entity_id: 'region:jinzhou',
    related_zh: '今州',
    related_en: 'Jinzhou',
    source_file: 'BinData/role.json',
  }],
  examples: [{
    text_key: 'Plot_1',
    zh: '今汐抵达了今州城。',
    en: 'Jinhsi arrived in Jinzhou.',
    match_kind: 'exact',
    dialogue: {
      state_key: 'Plot_1_State',
      speaker_zh: '秧秧',
      speaker_en: 'Yangyang',
      previous_zh: null,
      previous_en: null,
      following_zh: null,
      following_en: null,
    },
  }],
  examples_available: true,
  truncated: false,
  truncated_reason: null,
  ...over,
});

function makeUpstream({
  capabilities = [CAPABILITY_KNOWLEDGE_INSPECT, CAPABILITY_TRANSLATION_STREAM],
  inspect = () => json(sampleInspectResponse()),
  stream = () => sseResponse([
    `event: start\ndata: ${JSON.stringify({ request_id: 'req-s1', protocol_version: 1, direction: 'en', total_segments: 1, segments: [{ index: 0, start: 0, end: 2 }] })}\n\n`,
    ': keepalive\n\n',
    `event: progress\ndata: ${JSON.stringify({ completed_segments: 0, total_segments: 1, stage: 'translating' })}\n\n`,
    `event: segment\ndata: ${JSON.stringify({ index: 0, start: 0, end: 2, text: 'Jinhsi', kind: 'exact', dictionary_miss: false, preview: true })}\n\n`,
    `event: complete\ndata: ${JSON.stringify({ kind: 'exact', text: 'Jinhsi', direction: 'en', dictionary_miss: false, request_id: 'req-s1' })}\n\n`,
  ]),
} = {}) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    const path = url.pathname.replace('/wuwaterm-api/', '');
    calls.push({ path, method: init.method, body: init.body ? JSON.parse(init.body) : undefined, signal: init.signal });
    if (path === 'v1/capabilities') {
      return json({ api_version: 'v1', capabilities, request_id: 'req-caps' });
    }
    if (path === 'v1/knowledge/inspect') return typeof inspect === 'function' ? inspect(calls, init) : inspect;
    if (path === 'v1/translations/stream') return typeof stream === 'function' ? stream(calls, init) : stream;
    throw new Error(`unexpected path: ${path}`);
  };
  return { fetchImpl, calls, count: p => calls.filter(c => c.path === p).length };
}

async function withPool(run) {
  const DB = createPool();
  try { return await run(DB, fixtureEnvironment(DB)); } finally { DB.close(); }
}

test('capabilities whitelist includes knowledge-inspect-v1 and translation-stream-v1', () => {
  assert.deepEqual(
    projectCapabilities({
      capabilities: [CAPABILITY_KNOWLEDGE_INSPECT, CAPABILITY_TRANSLATION_STREAM, 'unknown-v99'],
      request_id: 'req-cap',
    }),
    {
      capabilities: [CAPABILITY_KNOWLEDGE_INSPECT, CAPABILITY_TRANSLATION_STREAM],
      request_id: 'req-cap',
    },
  );
});

test('knowledge-inspect BFF: request validation, strict whitelisted projection, capability gating, and secret scrubbing', async () => {
  assert.equal(validKnowledgeInspectRequest({ surface: '今汐' }), true);
  assert.equal(validKnowledgeInspectRequest({
    surface: 'Jinhsi', direction: 'zh', context_excerpt: 'Jinhsi speaks.', include_examples: false, limit: 5,
  }), true);
  for (const bad of [
    null,
    {},
    { surface: '   ' },
    { surface: '甲'.repeat(201) },
    { surface: '今汐\uD800' },
    { surface: '今汐', direction: 'ja' },
    { surface: '今汐', limit: 0 },
    { surface: '今汐', limit: 6 },
    { surface: '今汐', include_examples: 'yes' },
    { surface: '今汐', extra: true },
  ]) {
    assert.equal(validKnowledgeInspectRequest(bad), false, JSON.stringify(bad));
  }

  // Valid inspect response passes and debits terms pool with 0 chars.
  await withPool(async (DB, environment) => {
    const up = makeUpstream();
    const res = await proxyKnowledgeInspectRequest({
      environment,
      input: { surface: '今汐', direction: 'en', limit: 3 },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), sampleInspectResponse());
    assert.equal(DB.row().terms_used, 1);
    assert.equal(DB.row().character_used, 0);
  });

  // Corpus-free / unavailable KB / truncated shapes validate & project cleanly.
  const kbUnavailableBody = sampleInspectResponse({
    provenance: null,
    provenance_reason: 'No exact official term match; companion knowledge base is unavailable.',
    knowledge_status: 'unavailable',
    knowledge_revision: null,
    official: null,
    dossiers: [],
    senses: [],
    phrases: [],
    relations: [],
    examples: [],
    examples_available: false,
    truncated: true,
    truncated_reason: 'byte_limit',
  });
  assert.equal(validKnowledgeInspectResponse(kbUnavailableBody), true);
  assert.deepEqual(projectKnowledgeInspectResponse(kbUnavailableBody), kbUnavailableBody);

  // Absent capability returns 503 knowledge_inspect_unavailable with 0 upstream calls and 0 pool debit.
  await withPool(async (DB, environment) => {
    const up = makeUpstream({ capabilities: [] });
    const res = await proxyKnowledgeInspectRequest({ environment, input: { surface: '今汐' }, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 503);
    assert.deepEqual(await res.json(), { status: 'unavailable', reason: 'knowledge_inspect_unavailable' });
    assert.equal(up.count('v1/knowledge/inspect'), 0);
    assert.equal(DB.count(), 0);
  });

  // Sensitive upstream token leakage fails closed with 502.
  await withPool(async (_DB, environment) => {
    const tainted = sampleInspectResponse();
    tainted.dossiers[0].summary = `leaked ${environment.WUWATERM_SITE_DEVICE_TOKEN}`;
    const up = makeUpstream({ inspect: () => json(tainted) });
    const res = await proxyKnowledgeInspectRequest({ environment, input: { surface: '今汐' }, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 502);
    assert.equal((await res.json()).reason, 'upstream_schema_mismatch');
  });

  // Oversized > 16 KiB response fails closed with 502 upstream_response_too_large.
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({
      inspect: () => new Response('x'.repeat(KNOWLEDGE_INSPECT_LIMITS.responseBytes + 1), {
        headers: { 'content-type': 'application/json' },
      }),
    });
    const res = await proxyKnowledgeInspectRequest({ environment, input: { surface: '今汐' }, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 502);
    assert.equal((await res.json()).reason, 'upstream_response_too_large');
  });

  const parsedBad = await parseKnowledgeInspectRequest(new Request('https://site.test/api/knowledge/inspect', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ surface: '今汐', extra: 1 }),
  }));
  assert.equal(parsedBad.ok, false);
  assert.equal(parsedBad.response.status, 400);
});

test('translation-stream BFF: SSE passthrough headers, kill switch, capability gating, pre-stream error projection, and secret scrubbing', async () => {
  // 1. Happy path SSE passthrough with required headers and shared pool admission.
  await withPool(async (DB, environment) => {
    const up = makeUpstream();
    const res = await proxyTranslationStreamRequest({
      environment,
      input: { text: '今汐', to: 'en' },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 200);
    assert.equal(res.headers.get('cache-control'), 'no-store');
    assert.equal(res.headers.get('x-accel-buffering'), 'no');
    assert.match(res.headers.get('content-type') ?? '', /^text\/event-stream/u);
    const events = [];
    const { sawComplete } = await consumeTranslationStream(res, { onEvent: e => events.push(e) });
    assert.equal(sawComplete, true);
    assert.deepEqual(events.map(e => e.type), ['start', 'progress', 'segment', 'complete']);
    assert.equal(DB.row().translation_used, 1);
    assert.equal(DB.row().character_used, 2);
  });

  // 2. Kill switch WUWATERM_DISABLE_STREAM_PROXY=1 returns 503 with 0 upstream calls and 0 pool debit.
  await withPool(async (DB, environment) => {
    const up = makeUpstream();
    const res = await proxyTranslationStreamRequest({
      environment: { ...environment, WUWATERM_DISABLE_STREAM_PROXY: '1' },
      input: { text: '今汐' },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 503);
    assert.deepEqual(await res.json(), { status: 'unavailable', reason: 'translation_stream_unavailable' });
    assert.equal(up.count('v1/translations/stream'), 0);
    assert.equal(DB.count(), 0);
  });

  // 3. Absent translation-stream-v1 capability returns 503 with 0 upstream calls and 0 pool debit.
  await withPool(async (DB, environment) => {
    const up = makeUpstream({ capabilities: [] });
    const res = await proxyTranslationStreamRequest({
      environment,
      input: { text: '今汐' },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 503);
    assert.deepEqual(await res.json(), { status: 'unavailable', reason: 'translation_stream_unavailable' });
    assert.equal(up.count('v1/translations/stream'), 0);
    assert.equal(DB.count(), 0);
  });

  // 4. Pre-stream 429 reuses standard JSON error projection and retry-after header.
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({
      stream: () => json({ error: { code: 'rate_limited', message: 'slow down' }, request_id: 'req-429' }, 429, { 'retry-after': '12' }),
    });
    const res = await proxyTranslationStreamRequest({
      environment,
      input: { text: '今汐' },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 429);
    assert.equal(res.headers.get('retry-after'), '12');
    assert.deepEqual(await res.json(), { status: 'unavailable', reason: 'upstream_rate_limited', request_id: 'req-429' });
  });

  // 5. Sensitive upstream secret inside an SSE frame is blocked and never reaches the client.
  await withPool(async (_DB, environment) => {
    const secret = environment.WUWATERM_SITE_DEVICE_TOKEN;
    const up = makeUpstream({
      stream: () => sseResponse([
        `event: start\ndata: ${JSON.stringify({ request_id: 'req-s2', protocol_version: 1, direction: 'en', total_segments: 1, segments: [{ index: 0, start: 0, end: 2 }] })}\n\n`,
        `event: segment\ndata: ${JSON.stringify({ index: 0, start: 0, end: 2, text: `leak:${secret}`, kind: 'llm', dictionary_miss: false, preview: true })}\n\n`,
      ]),
    });
    const res = await proxyTranslationStreamRequest({
      environment,
      input: { text: '今汐' },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 200);
    const rawText = await res.text();
    assert.equal(rawText.includes(secret), false);
    assert.match(rawText, /event: error/u);
  });
});

test('translation-stream BFF: SSE frame size limit counts UTF-8 bytes of one event frame, not the whole chunk', async () => {
  const FRAME_LIMIT = 131_072;
  const encoder = new TextEncoder();
  const bigAscii = 'a'.repeat(60_000);
  const bigCjk = '中'.repeat(60_000);
  const startFrame = `event: start\ndata: ${JSON.stringify({ request_id: 'req-limit', protocol_version: 1, direction: 'en', total_segments: 1, segments: [{ index: 0, start: 0, end: 2 }] })}\n\n`;
  const completeFrame = `event: complete\ndata: ${JSON.stringify({ kind: 'llm', text: 'done', direction: 'en', dictionary_miss: false, request_id: 'req-limit' })}\n\n`;
  // A schema-valid segment frame (raw block, without the event separator) whose UTF-8 size is exactly FRAME_LIMIT + extraBytes.
  const segmentFrame = extraBytes => {
    const build = text => `event: segment\ndata: ${JSON.stringify({ index: 0, start: 0, end: 2, text, kind: 'llm', dictionary_miss: false, preview: true })}`;
    const padding = FRAME_LIMIT - encoder.encode(build('')).byteLength + extraBytes;
    return build('中'.repeat(Math.floor(padding / 3)) + 'a'.repeat(padding % 3));
  };
  const sseResponseSplitAt = (payload, offset) => {
    const bytes = encoder.encode(payload);
    return new Response(new ReadableStream({
      start(controller) {
        controller.enqueue(bytes.slice(0, offset));
        controller.enqueue(bytes.slice(offset));
        controller.close();
      },
    }), { status: 200, headers: { 'content-type': 'text/event-stream; charset=utf-8' } });
  };

  // 1. One network chunk carries several individually valid frames whose UTF-8 sum is over the frame limit: all pass through.
  await withPool(async (DB, environment) => {
    const up = makeUpstream({
      stream: () => sseResponse([
        `event: start\ndata: ${JSON.stringify({ request_id: 'req-combined', protocol_version: 1, direction: 'en', total_segments: 3, segments: [{ index: 0, start: 0, end: 1 }, { index: 1, start: 1, end: 2 }, { index: 2, start: 2, end: 3 }] })}\n\n`,
        `event: segment\ndata: ${JSON.stringify({ index: 0, start: 0, end: 1, text: bigAscii, kind: 'llm', dictionary_miss: false, preview: true })}\n\n`,
        `event: segment\ndata: ${JSON.stringify({ index: 1, start: 1, end: 2, text: bigAscii, kind: 'llm', dictionary_miss: false, preview: true })}\n\n`,
        `event: segment\ndata: ${JSON.stringify({ index: 2, start: 2, end: 3, text: bigAscii, kind: 'llm', dictionary_miss: false, preview: true })}\n\n`,
        `event: complete\ndata: ${JSON.stringify({ kind: 'llm', text: 'done', direction: 'en', dictionary_miss: false, request_id: 'req-combined' })}\n\n`,
      ]),
    });
    const res = await proxyTranslationStreamRequest({
      environment,
      input: { text: '今汐呀', to: 'en' },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 200);
    const events = [];
    const { sawComplete, sawError } = await consumeTranslationStream(res, { onEvent: e => events.push(e) });
    assert.equal(sawComplete, true);
    assert.equal(sawError, false);
    assert.deepEqual(events.map(e => e.type), ['start', 'segment', 'segment', 'segment', 'complete']);
    assert.deepEqual(events.filter(e => e.type === 'segment').map(e => e.text.length), [60_000, 60_000, 60_000]);
    assert.equal(DB.row().translation_used, 1);
  });

  // 2. One multi-byte frame is under the limit in UTF-16 code units but over it in UTF-8 bytes: rejected with an error frame.
  await withPool(async (_DB, environment) => {
    assert.equal(bigCjk.length <= 131_072, true);
    assert.equal(new TextEncoder().encode(bigCjk).byteLength > 131_072, true);
    const up = makeUpstream({
      stream: () => sseResponse([
        `event: start\ndata: ${JSON.stringify({ request_id: 'req-cjk', protocol_version: 1, direction: 'en', total_segments: 1, segments: [{ index: 0, start: 0, end: 2 }] })}\n\n`,
        `event: segment\ndata: ${JSON.stringify({ index: 0, start: 0, end: 2, text: bigCjk, kind: 'llm', dictionary_miss: false, preview: true })}\n\n`,
      ]),
    });
    const res = await proxyTranslationStreamRequest({
      environment,
      input: { text: '今汐', to: 'en' },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 200);
    const events = [];
    const { sawComplete, sawError } = await consumeTranslationStream(res, { onEvent: e => events.push(e) });
    assert.equal(sawComplete, false);
    assert.equal(sawError, true);
    assert.deepEqual(events.map(e => e.type), ['start', 'error']);
    assert.equal(events.at(-1).message, 'Upstream stream frame exceeded size limit.');
    assert.equal(events.at(-1).retryable, false);
  });

  // 3. A frame of exactly the limit is accepted when the separator is split across reads; one extra byte is rejected.
  for (const separator of ['\n\n', '\r\n\r\n']) {
    await withPool(async (_DB, environment) => {
      const frame = segmentFrame(0);
      assert.equal(encoder.encode(frame).byteLength, FRAME_LIMIT);
      const splitAt = encoder.encode(startFrame + frame + separator.slice(0, separator.length / 2)).byteLength;
      const up = makeUpstream({ stream: () => sseResponseSplitAt(startFrame + frame + separator + completeFrame + '\n\n', splitAt) });
      const res = await proxyTranslationStreamRequest({
        environment,
        input: { text: '今汐', to: 'en' },
        fetchImpl: up.fetchImpl,
      });
      assert.equal(res.status, 200);
      const events = [];
      const { sawComplete, sawError } = await consumeTranslationStream(res, { onEvent: e => events.push(e) });
      assert.equal(sawError, false);
      assert.equal(sawComplete, true);
      assert.deepEqual(events.map(e => e.type), ['start', 'segment', 'complete']);
    });
    await withPool(async (_DB, environment) => {
      const frame = segmentFrame(1);
      assert.equal(encoder.encode(frame).byteLength, FRAME_LIMIT + 1);
      const splitAt = encoder.encode(startFrame + frame + separator.slice(0, separator.length / 2)).byteLength;
      const up = makeUpstream({ stream: () => sseResponseSplitAt(startFrame + frame + separator, splitAt) });
      const res = await proxyTranslationStreamRequest({
        environment,
        input: { text: '今汐', to: 'en' },
        fetchImpl: up.fetchImpl,
      });
      assert.equal(res.status, 200);
      const events = [];
      const { sawError } = await consumeTranslationStream(res, { onEvent: e => events.push(e) });
      assert.equal(sawError, true);
      assert.deepEqual(events.map(e => e.type), ['start', 'error']);
      assert.equal(events.at(-1).message, 'Upstream stream frame exceeded size limit.');
    });
  }

  // 4. An oversized whitespace-only block is rejected too, not skipped as an empty block.
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({ stream: () => sseResponse([' '.repeat(FRAME_LIMIT + 1) + '\n\n']) });
    const res = await proxyTranslationStreamRequest({
      environment,
      input: { text: '今汐', to: 'en' },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 200);
    const events = [];
    const { sawError } = await consumeTranslationStream(res, { onEvent: e => events.push(e) });
    assert.equal(sawError, true);
    assert.deepEqual(events.map(e => e.type), ['error']);
    assert.equal(events[0].message, 'Upstream stream frame exceeded size limit.');
  });

  // 4b. At EOF the raw remainder is judged before trimming: a whitespace block plus a dangling separator prefix is rejected.
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({ stream: () => sseResponse([' '.repeat(FRAME_LIMIT) + '\n']) });
    const res = await proxyTranslationStreamRequest({
      environment,
      input: { text: '今汐', to: 'en' },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 200);
    const events = [];
    const { sawError } = await consumeTranslationStream(res, { onEvent: e => events.push(e) });
    assert.equal(sawError, true);
    assert.deepEqual(events.map(e => e.type), ['error']);
    assert.equal(events[0].message, 'Upstream stream frame exceeded size limit.');
  });

  // 5. An unclosed remainder over the limit is rejected before EOF, and the upstream reader is cancelled while it is still open.
  await withPool(async (_DB, environment) => {
    let upstreamCancelled = false;
    let guard;
    const upstreamBody = new ReadableStream({
      start(controller) {
        controller.enqueue(encoder.encode(bigCjk));
        // Safety net only: if the proxy neither rejects nor cancels, the test fails on upstreamCancelled instead of hanging.
        guard = setTimeout(() => controller.close(), 2_000);
      },
      cancel() {
        upstreamCancelled = true;
        clearTimeout(guard);
      },
    });
    const up = makeUpstream({
      stream: () => new Response(upstreamBody, { status: 200, headers: { 'content-type': 'text/event-stream; charset=utf-8' } }),
    });
    const res = await proxyTranslationStreamRequest({
      environment,
      input: { text: '今汐', to: 'en' },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 200);
    const events = [];
    const { sawError } = await consumeTranslationStream(res, { onEvent: e => events.push(e) });
    assert.equal(sawError, true);
    assert.equal(upstreamCancelled, true);
    assert.deepEqual(events.map(e => e.type), ['error']);
    assert.equal(events[0].message, 'Upstream stream frame exceeded size limit.');
  });
});

test('POST /api/knowledge/inspect and POST /api/translations/stream route handlers wire cleanly', async () => {
  const prevMode = process.env.WUWATERM_RUNTIME_MODE;
  const prevEnv = globalThis[NODE_ENVIRONMENT];
  const prevFetch = globalThis.fetch;
  const DB = createPool();
  try {
    process.env.WUWATERM_RUNTIME_MODE = 'selfhost';
    globalThis[NODE_ENVIRONMENT] = { ...fixtureEnvironment(DB), WUWATERM_RUNTIME_MODE: 'selfhost', WUWATERM_LOCAL_LIMITS: POOL_LIMITS };
    const up = makeUpstream();
    globalThis.fetch = up.fetchImpl;

    const inspectRes = await postKnowledgeInspectRoute(new Request('http://127.0.0.1/api/knowledge/inspect', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ surface: '今汐' }),
    }));
    assert.equal(inspectRes.status, 200);
    assert.equal((await inspectRes.json()).official.en, 'Jinhsi');

    DB.prepare('UPDATE shared_pool SET second_key = second_key - 5 WHERE id = 1').first();
    const streamRes = await postTranslationStreamRoute(new Request('http://127.0.0.1/api/translations/stream', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ text: '今汐', to: 'en' }),
    }));
    assert.equal(streamRes.status, 200);
    assert.match(streamRes.headers.get('content-type') ?? '', /^text\/event-stream/u);
    const events = [];
    await consumeTranslationStream(streamRes, { onEvent: e => events.push(e) });
    assert.equal(events.at(-1).type, 'complete');
  } finally {
    globalThis.fetch = prevFetch;
    DB.close();
    if (prevEnv === undefined) delete globalThis[NODE_ENVIRONMENT];
    else globalThis[NODE_ENVIRONMENT] = prevEnv;
    if (prevMode === undefined) delete process.env.WUWATERM_RUNTIME_MODE;
    else process.env.WUWATERM_RUNTIME_MODE = prevMode;
  }
});

test('SSE client parser handles 1-byte UTF-8 splits, keepalive, zero-length protected segments, and AbortController cancel', async () => {
  const frames = [
    ': keepalive\n\n',
    `event: start\ndata: ${JSON.stringify({
      request_id: 'req-z0',
      protocol_version: 1,
      direction: 'zh',
      total_segments: 2,
      segments: [{ index: 0, start: 0, end: 0 }, { index: 1, start: 0, end: 6 }],
    })}\n\n`,
    `event: segment\ndata: ${JSON.stringify({
      index: 0, start: 0, end: 0, text: '', kind: 'noop', dictionary_miss: false, preview: true,
    })}\n\n`,
    `event: segment\ndata: ${JSON.stringify({
      index: 1, start: 0, end: 6, text: '今汐与声骸✨', kind: 'llm', dictionary_miss: false, preview: true,
    })}\n\n`,
    `event: complete\ndata: ${JSON.stringify({
      kind: 'llm', text: '今汐与声骸✨', direction: 'zh', dictionary_miss: false, request_id: 'req-z0',
    })}\n\n`,
  ];

  // Feed 1 byte at a time so multi-byte CJK + emoji UTF-8 sequences split across chunks.
  const bytes = new TextEncoder().encode(frames.join(''));
  const events = [];
  const parser = createTranslationStreamParser(e => events.push(e));
  for (let i = 0; i < bytes.length; i += 1) {
    parser.push(bytes.slice(i, i + 1));
  }
  parser.finish();
  assert.deepEqual(events.map(e => e.type), ['start', 'segment', 'segment', 'complete']);
  assert.equal(events[1].start, 0);
  assert.equal(events[1].end, 0);
  assert.equal(events[2].text, '今汐与声骸✨');
  assert.equal(assembleStreamPreview([events[1], events[2]]), '今汐与声骸✨');

  // AbortController cancels consumption promptly.
  const abort = new AbortController();
  const slow = sseResponse(frames, { chunkSize: 8, delayMs: 20, signal: abort.signal });
  abort.abort();
  await assert.rejects(
    consumeTranslationStream(slow, { signal: abort.signal, onEvent: () => {} }),
    err => err?.name === 'AbortError',
  );
});

test('controller streaming: cross-stream edit protection, no fallback after first segment, and abort on cancel/source edit', async () => {
  // 1. User manually edits target during streaming -> late segment & complete NEVER overwrite user's edits!
  let pushFrame;
  let closeStream;
  const controlledStream = new ReadableStream({
    start(controller) {
      const enc = new TextEncoder();
      pushFrame = frame => controller.enqueue(enc.encode(frame));
      closeStream = () => controller.close();
    },
  });
  let syncCalls = 0;
  const ctrl = createWorkbenchController({
    initialCapabilities: [CAPABILITY_TRANSLATION_STREAM],
    post: async () => {
      syncCalls += 1;
      return { response: json({ kind: 'llm', text: 'SYNC', direction: 'en', dictionary_miss: false, request_id: 'sync' }), value: {} };
    },
    streamPost: async () => new Response(controlledStream, {
      status: 200,
      headers: { 'content-type': 'text/event-stream; charset=utf-8' },
    }),
  });
  ctrl.editText('source', '第一段。\n\n第二段。');
  const runPromise = ctrl.translateInReview();
  await new Promise(resolve => setTimeout(resolve, 10));

  pushFrame(`event: start\ndata: ${JSON.stringify({
    request_id: 'req-edit-protect', protocol_version: 1, direction: 'en', total_segments: 2,
    segments: [{ index: 0, start: 0, end: 4 }, { index: 1, start: 6, end: 10 }],
  })}\n\n`);
  pushFrame(`event: segment\ndata: ${JSON.stringify({
    index: 1, start: 6, end: 10, text: 'Second paragraph.', kind: 'llm', dictionary_miss: false, preview: true,
  })}\n\n`);
  await new Promise(resolve => setTimeout(resolve, 10));

  assert.equal(ctrl.getSnapshot().translationStream?.status, 'streaming');
  assert.equal(ctrl.getSnapshot().translationStream?.previewText, 'Second paragraph.');
  // Hard invariant 1: preview segment did not mutate draft.target or record a baseline.
  assert.equal(ctrl.getSnapshot().draft.target, '');
  assert.equal(ctrl.getTranslationBaseline('en', '第一段。\n\n第二段。'), null);

  // User starts manually editing target during streaming!
  ctrl.editText('target', 'My hand-crafted translation.');
  assert.equal(ctrl.getSnapshot().draft.target, 'My hand-crafted translation.');
  assert.equal(ctrl.getSnapshot().translationStream?.userEditedTarget, true);

  // The first segment arrives last. Restore the paragraph gap from the source.
  pushFrame(`event: segment\ndata: ${JSON.stringify({
    index: 0, start: 0, end: 4, text: 'First paragraph.', kind: 'llm', dictionary_miss: false, preview: true,
  })}\n\n`);
  await new Promise(resolve => setImmediate(resolve));
  const preview = ctrl.getSnapshot().translationStream;
  assert.equal(preview?.status, 'streaming');
  assert.deepEqual(preview.segments.map(segment => segment.index), [0, 1]);
  assert.equal(preview.previewText, 'First paragraph.\n\nSecond paragraph.');

  pushFrame(`event: complete\ndata: ${JSON.stringify({
    kind: 'llm', text: 'First paragraph.\n\nSecond paragraph.', direction: 'en', dictionary_miss: false, request_id: 'req-edit-protect',
  })}\n\n`);
  closeStream();
  await runPromise;

  // Hard invariant 2: user's manual target was NEVER overwritten; banner offers Adopt / Dismiss!
  assert.equal(ctrl.getSnapshot().draft.target, 'My hand-crafted translation.');
  assert.equal(ctrl.getSnapshot().translationStream?.status, 'ready_unapplied');
  assert.equal(ctrl.getSnapshot().translationStream?.previewText, 'First paragraph.\n\nSecond paragraph.');
  assert.equal(syncCalls, 0);

  // Explicit Adopt replaces target and supports Undo back to user's manual edit!
  assert.equal(ctrl.adoptPendingStreamTranslation(), true);
  assert.equal(ctrl.getSnapshot().draft.target, 'First paragraph.\n\nSecond paragraph.');
  assert.equal(ctrl.getSnapshot().translationStream, null);
  ctrl.undo();
  assert.equal(ctrl.getSnapshot().draft.target, 'My hand-crafted translation.');

  // 2. Hard invariant 3: Stream error AFTER first segment MUST NOT fall back to /api/translations.
  let fallbackCalls = 0;
  const ctrlBroken = createWorkbenchController({
    initialCapabilities: [CAPABILITY_TRANSLATION_STREAM],
    post: async () => {
      fallbackCalls += 1;
      return { response: json({ kind: 'llm', text: 'SHOULD_NOT_CALL', direction: 'en', dictionary_miss: false, request_id: 's' }), value: {} };
    },
    streamPost: async () => sseResponse([
      `event: start\ndata: ${JSON.stringify({ request_id: 'req-fail', protocol_version: 1, direction: 'en', total_segments: 2, segments: [{ index: 0, start: 0, end: 5 }, { index: 1, start: 5, end: 10 }] })}\n\n`,
      `event: segment\ndata: ${JSON.stringify({ index: 0, start: 0, end: 5, text: 'Partial segment 1.', kind: 'llm', dictionary_miss: false, preview: true })}\n\n`,
      `event: error\ndata: ${JSON.stringify({ request_id: 'req-fail', code: 'llm_unavailable', message: 'dropped', completed_segments: 1, retryable: true })}\n\n`,
    ]),
  });
  ctrlBroken.editText('source', '今汐与声骸。\n\n第二段。');
  await ctrlBroken.translateInReview();
  assert.equal(fallbackCalls, 0);
  assert.equal(ctrlBroken.getSnapshot().translationStream?.status, 'incomplete');
  assert.equal(ctrlBroken.getSnapshot().translationStream?.previewText, 'Partial segment 1.');

  // 3. Pre-stream 503 translation_stream_unavailable seamlessly falls back to /api/translations.
  let syncFallbackCount = 0;
  const ctrlFallback = createWorkbenchController({
    initialCapabilities: [CAPABILITY_TRANSLATION_STREAM],
    streamPost: async () => json({ status: 'unavailable', reason: 'translation_stream_unavailable' }, 503),
    post: async () => {
      syncFallbackCount += 1;
      const body = { kind: 'exact', text: 'Jinhsi', direction: 'en', dictionary_miss: false, request_id: 'req-sync-fb' };
      return { response: json(body), value: body };
    },
  });
  ctrlFallback.editText('source', '今汐');
  await ctrlFallback.translateInReview();
  assert.equal(syncFallbackCount, 1);
  assert.equal(ctrlFallback.getSnapshot().draft.target, 'Jinhsi');
  assert.equal(ctrlFallback.getSnapshot().translationStream, null);

  // 4. Pre-header manual target edit does NOT cancel stream or fallback translation and preserves user's edit.
  let releaseHeaders;
  const headersGate = new Promise(resolve => { releaseHeaders = resolve; });
  let preHeaderAborted = false;
  const ctrlPreHeader = createWorkbenchController({
    initialCapabilities: [CAPABILITY_TRANSLATION_STREAM],
    streamPost: async (_path, _body, opts) => {
      opts?.signal?.addEventListener('abort', () => { preHeaderAborted = true; });
      await headersGate;
      return sseResponse([
        `event: start\ndata: ${JSON.stringify({ request_id: 'req-pre', protocol_version: 1, direction: 'en', total_segments: 1, segments: [{ index: 0, start: 0, end: 2 }] })}\n\n`,
        `event: segment\ndata: ${JSON.stringify({ index: 0, start: 0, end: 2, text: 'Jinhsi', kind: 'exact', dictionary_miss: false, preview: true })}\n\n`,
        `event: complete\ndata: ${JSON.stringify({ kind: 'exact', text: 'Jinhsi', direction: 'en', dictionary_miss: false, request_id: 'req-pre' })}\n\n`,
      ]);
    },
  });
  ctrlPreHeader.editText('source', '今汐');
  const preHeaderPromise = ctrlPreHeader.translateInReview();
  // Edit target BEFORE stream headers resolve!
  ctrlPreHeader.editText('target', 'Hand edit before headers');
  assert.equal(preHeaderAborted, false);
  releaseHeaders();
  await preHeaderPromise;
  assert.equal(preHeaderAborted, false);
  assert.equal(ctrlPreHeader.getSnapshot().draft.target, 'Hand edit before headers');
  assert.equal(ctrlPreHeader.getSnapshot().translationStream?.status, 'ready_unapplied');
  assert.equal(ctrlPreHeader.getSnapshot().translationStream?.previewText, 'Jinhsi');

  // 5. Fallback path (503 translation_stream_unavailable -> /api/translations) also preserves manual target edits.
  let releaseFallback;
  const fallbackGate = new Promise(resolve => { releaseFallback = resolve; });
  const ctrlFallbackEdit = createWorkbenchController({
    initialCapabilities: [CAPABILITY_TRANSLATION_STREAM],
    streamPost: async () => json({ status: 'unavailable', reason: 'translation_stream_unavailable' }, 503),
    post: async () => {
      await fallbackGate;
      const body = { kind: 'exact', text: 'Jinhsi', direction: 'en', dictionary_miss: false, request_id: 'req-fb-edit' };
      return { response: json(body), value: body };
    },
  });
  ctrlFallbackEdit.editText('source', '今汐');
  const fbPromise = ctrlFallbackEdit.translateInReview();
  ctrlFallbackEdit.editText('target', 'Hand edit during fallback');
  releaseFallback();
  await fbPromise;
  assert.equal(ctrlFallbackEdit.getSnapshot().draft.target, 'Hand edit during fallback');
  assert.equal(ctrlFallbackEdit.getSnapshot().translationStream?.status, 'ready_unapplied');
  assert.equal(ctrlFallbackEdit.getSnapshot().translationStream?.previewText, 'Jinhsi');
});

test('dossier adoption covers a folded sense only for the same pair and direction', () => {
  const entries = [{ source: '夜归', target: 'Midnight Rangers', direction: 'en' }];
  const sense = { source: '夜归', target: 'midnight rangers', direction: 'en' };
  assert.equal(isAdoptedPair(entries, sense), true);
  assert.equal(isAdoptedPair(entries, { ...sense, direction: 'zh' }), false);
  assert.equal(isAdoptedPair(entries, { ...sense, target: 'Rangers' }), false);
  assert.equal(isAdoptedPair([], sense), false);
});

test('content-intent: zero-LLM term detection, target-box direction flip, fallback provenance matrix, and selective replacement', () => {
  assert.equal(detectSingleTermCandidate('今汐').isTermCandidate, true);
  assert.equal(detectSingleTermCandidate('Midnight Rangers').isTermCandidate, true);
  assert.equal(detectSingleTermCandidate('今汐抵达了今州城。').isTermCandidate, false);
  assert.equal(detectSingleTermCandidate('Jinhsi arrived in Jinzhou yesterday and met everyone.').isTermCandidate, false);

  // Crucial direction flip for target-box selection!
  assert.equal(resolveInspectDirection('source', 'en', false, '今汐'), 'en');
  assert.equal(resolveInspectDirection('target', 'en', false, 'Jinhsi'), 'zh');
  assert.equal(resolveInspectDirection('source', 'zh', false, 'Jinhsi'), 'zh');
  assert.equal(resolveInspectDirection('target', 'zh', false, '今汐'), 'en');

  // Fallback provenance matrix: failed dictionary must NEVER be mislabeled as unrecorded_model!
  assert.deepEqual(
    resolveFallbackInspectOutcome({ termsOk: false, hasOfficial: false, kbOk: true, hasKbEvidence: false }),
    { error: false, dictionaryUnavailable: true, provenance: null },
  );
  assert.deepEqual(
    resolveFallbackInspectOutcome({ termsOk: false, hasOfficial: false, kbOk: true, hasKbEvidence: true }),
    { error: false, dictionaryUnavailable: true, provenance: 'retrieval_candidate' },
  );
  assert.deepEqual(
    resolveFallbackInspectOutcome({ termsOk: false, hasOfficial: false, kbOk: false, hasKbEvidence: false }),
    { error: true, dictionaryUnavailable: true, provenance: null },
  );
  assert.deepEqual(
    resolveFallbackInspectOutcome({ termsOk: true, hasOfficial: false, kbOk: true, hasKbEvidence: false }),
    { error: false, dictionaryUnavailable: false, provenance: 'unrecorded_model' },
  );
  assert.deepEqual(
    resolveFallbackInspectOutcome({ termsOk: true, hasOfficial: false, kbOk: false, hasKbEvidence: false }),
    { error: false, dictionaryUnavailable: false, provenance: null },
  );

  const occ = findSurfaceOccurrences('Echo and echo in Echoes.', 'Echo');
  assert.equal(occ.length, 2);
  assert.deepEqual(occ.map(o => o.text), ['Echo', 'echo']);

  const previews = buildReplacementPreviews('Sound shell and Sound shell.', 'Sound shell', 'Echo');
  assert.equal(previews.length, 2);
  // Select only the first occurrence (avoiding second homograph).
  const applied = applySelectedReplacements('Sound shell and Sound shell.', [previews[0].span], 'Echo');
  assert.equal(applied?.appliedCount, 1);
  assert.equal(applied?.nextText, 'Echo and Sound shell.');
});

test('selfhost createNodeEnvironment forwards WUWATERM_DISABLE_STREAM_PROXY', async () => {
  const { mkdtempSync, rmSync } = await import('node:fs');
  const { tmpdir } = await import('node:os');
  const { join } = await import('node:path');
  const dir = mkdtempSync(join(tmpdir(), 'wuwaterm-node-stream-flag-'));
  try {
    const env = createNodeEnvironment({
      WUWATERM_RUNTIME_MODE: 'selfhost',
      WUWATERM_TRANSLATION_ENABLED: 'true',
      WUWATERM_API_BASE_URL: 'http://127.0.0.1:8788/',
      WUWATERM_SITE_DEVICE_TOKEN: 'SYNTHETIC_TOKEN_1234',
      WUWATERM_LOCAL_DB_PATH: join(dir, 'pool.sqlite3'),
      WUWATERM_DISABLE_STREAM_PROXY: '1',
    });
    try {
      assert.equal(env.WUWATERM_DISABLE_STREAM_PROXY, '1');
      const res = await proxyTranslationStreamRequest({ environment: env, input: { text: '今汐' } });
      assert.equal(res.status, 503);
      assert.deepEqual(await res.json(), { status: 'unavailable', reason: 'translation_stream_unavailable' });
    } finally {
      env.DB.close();
      env.TM_DB.close();
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
