// Knowledge inspect (BFF and route), the document translation stream as the browser reads it, what an edit during a
// translation does, and the zero-LLM content helpers.
import assert from 'node:assert/strict';
import test from 'node:test';
import { memorySlots } from '../lib/tm-segment.ts';
import { POST as postDocumentTranslationRoute } from '../app/api/documents/translations/route.ts';
import { POST as postKnowledgeInspectRoute } from '../app/api/knowledge/inspect/route.ts';
import {
  applySelectedReplacements,
  isAdoptedPair,
  resolveFallbackInspectOutcome,
  resolveInspectDirection,
} from '../lib/content-intent.ts';
import { findScalarSpans } from '../lib/text-surface-helpers.ts';
import { translateDocument } from '../lib/document-stream.ts';
import { CAPABILITY_DOCUMENT_TRANSLATION } from '../lib/document-wire.js';
import {
  CAPABILITY_KNOWLEDGE_INSPECT,
  KNOWLEDGE_INSPECT_LIMITS,
  validKnowledgeInspectRequest,
  validKnowledgeInspectResponse,
} from '../lib/knowledge-inspect.js';
import { NODE_ENVIRONMENT } from '../lib/runtime/node.js';
import { projectCapabilities } from '../lib/semantic-review.js';
import { POOL_LIMITS } from '../lib/shared-pool.js';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import {
  parseKnowledgeInspectRequest,
  proxyKnowledgeInspectRequest,
} from '../lib/wuwaterm-proxy.js';
import { documentResponse, documentRoute, frames, SSE_HEADERS } from './helpers/document-fake.mjs';
import { createPool, fixtureEnvironment } from './helpers/pool-fixture.mjs';

const REV = 'a'.repeat(64);
const KB_REV = 'b'.repeat(64);

const json = (body, status = 200, extraHeaders = {}) => new Response(JSON.stringify(body), {
  status,
  headers: { 'content-type': 'application/json', ...extraHeaders },
});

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
  capabilities = [CAPABILITY_KNOWLEDGE_INSPECT, CAPABILITY_DOCUMENT_TRANSLATION],
  inspect = () => json(sampleInspectResponse()),
} = {}) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    const path = url.pathname.replace('/wuwaterm-api/', '');
    calls.push({ path, method: init.method, body: init.body ? JSON.parse(init.body) : undefined, signal: init.signal });
    if (path === 'v1/capabilities') {
      return json({ api_version: 'v1', capabilities, request_id: 'req-caps' });
    }
    if (path === 'v1/knowledge/inspect') return typeof inspect === 'function' ? inspect(calls, init) : inspect;
    if (path === 'v1/documents/translations') return documentResponse(calls.at(-1).body, 'Jinhsi');
    throw new Error(`unexpected path: ${path}`);
  };
  return { fetchImpl, calls, count: p => calls.filter(c => c.path === p).length };
}

async function withPool(run) {
  const DB = createPool();
  try { return await run(DB, fixtureEnvironment(DB)); } finally { DB.close(); }
}

test('capabilities whitelist includes knowledge-inspect-v1 and document-translation-v1', () => {
  assert.deepEqual(
    projectCapabilities({
      capabilities: [CAPABILITY_KNOWLEDGE_INSPECT, CAPABILITY_DOCUMENT_TRANSLATION, 'unknown-v99'],
      request_id: 'req-cap',
    }),
    {
      capabilities: [CAPABILITY_KNOWLEDGE_INSPECT, CAPABILITY_DOCUMENT_TRANSLATION],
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

test('POST /api/knowledge/inspect and POST /api/documents/translations route handlers wire cleanly', async () => {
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
    const streamRes = await postDocumentTranslationRoute(new Request('http://127.0.0.1/api/documents/translations', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ source: '今汐', to: 'en' }),
    }));
    assert.equal(streamRes.status, 200);
    assert.match(streamRes.headers.get('content-type') ?? '', /^text\/event-stream/u);
    const text = await streamRes.text();
    assert.match(text, /event: segment\n.*Jinhsi/u);
    assert.match(text, /event: complete/u);
  } finally {
    globalThis.fetch = prevFetch;
    DB.close();
    if (prevEnv === undefined) delete globalThis[NODE_ENVIRONMENT];
    else globalThis[NODE_ENVIRONMENT] = prevEnv;
    if (prevMode === undefined) delete process.env.WUWATERM_RUNTIME_MODE;
    else process.env.WUWATERM_RUNTIME_MODE = prevMode;
  }
});

test('the stream client reads a reply cut at any byte, with keepalives and CRLF, and stops on abort', async () => {
  const source = '声骸与今汐✨';
  const reply = frames({ source, to: 'en' }, 'Echoes and Jinhsi ✨ 今汐', { drafts: ['Echoes'] });
  const bytes = new TextEncoder().encode([': keepalive\n\n', ...reply].join('').replaceAll('\n', '\r\n'));
  const stream = () => new Response(new ReadableStream({
    start(controller) {
      for (let i = 0; i < bytes.length; i += 1) controller.enqueue(bytes.slice(i, i + 1));
      controller.close();
    },
  }), { headers: SSE_HEADERS });
  const drafts = [];
  const result = await translateDocument(async () => stream(), {}, new AbortController().signal, { draft: text => drafts.push(text) });
  assert.equal(result.ok, true);
  assert.equal(result.segment.text, 'Echoes and Jinhsi ✨ 今汐');
  assert.deepEqual(drafts, ['Echoes']);
  // A fault of the page while it handles an event is not reported as the network's.
  const fault = new TypeError('page fault');
  await assert.rejects(translateDocument(async () => stream(), {}, new AbortController().signal, { draft: () => { throw fault; } }),
    error => error === fault);

  const abort = new AbortController();
  const hanging = async () => new Response(new ReadableStream({ pull: () => new Promise(() => {}) }), { headers: SSE_HEADERS });
  const pending = translateDocument(hanging, {}, abort.signal);
  setTimeout(() => abort.abort(), 5);
  await assert.rejects(pending, error => error?.name === 'AbortError');
});

test('single-unit review and pair translations keep a delivered segment even if the stream cuts or errors before complete', async t => {
  for (const tail of ['', 'event: error\ndata: {"request_id":"r","code":"internal","message":"x","retryable":true,"usage":{"model_calls":1}}\n\n']) {
    const streamPost = async (_path, body) => {
      const all = frames(body, 'Jinhsi arrives.');
      return new Response(all.slice(0, -1).join('') + tail, { headers: SSE_HEADERS });
    };
    const ctrl = createWorkbenchController({ initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION], streamPost });
    t.after(() => ctrl.dispose());
    ctrl.editText('source', '今汐来了。');
    await ctrl.translateInReview();
    assert.equal(ctrl.getSnapshot().draft.target, 'Jinhsi arrives.');
    assert.equal(ctrl.getSnapshot().error, null);

    // Open a second manuscript. A full source change in the first one
    // would leave the previous reply attached to its earlier version.
    const other = createWorkbenchController({ initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION], streamPost });
    t.after(() => other.dispose());
    other.editText('source', `${'甲'.repeat(1100)}。\n\n${'乙'.repeat(1100)}。`);
    other.editText('target', 'Old A.\n\nOld B.');
    assert.ok(other.confirmOrder(other.getSnapshot().draft));
    await other.translatePair(1);
    assert.equal(other.getSnapshot().draft.target, 'Old A.\n\nJinhsi arrives.');
    assert.equal(other.getSnapshot().error, null);
  }
});

test('quick translation never fills a missing tail with the user’s original words', async t => {
  const source = '  🌧 今汐来了。\n还有人没到。';
  for (const short of [true, false]) {
    const streamPost = async (_path, body) => {
      const subset = short ? { ...body, source: source.split('\n')[0] } : body;
      return new Response(frames(subset, short ? 'Jinhsi arrived.' : '  ').join(''), { headers: SSE_HEADERS });
    };
    const ctrl = createWorkbenchController({ initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION], streamPost });
    t.after(() => ctrl.dispose());
    ctrl.editText('source', source);
    await ctrl.translateInReview();
    assert.equal(ctrl.getSnapshot().draft.target, '');
    assert.equal(ctrl.getSnapshot().error?.reason, 'document_incomplete');
  }
});

test('an edit of the translation during a request is never overwritten; an edit of the source drops the request', async t => {
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const route = documentRoute(async () => { await gate; return 'Jinhsi'; });
  const ctrl = createWorkbenchController({ initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION], streamPost: route.streamPost });
  t.after(() => ctrl.dispose());
  ctrl.editText('source', '今汐');
  const pending = ctrl.translateInReview();
  ctrl.editText('target', 'Hand edit meanwhile');
  release();
  await pending;
  assert.equal(route.calls.length, 1);
  assert.equal(route.calls[0].signal.aborted, false);
  assert.equal(ctrl.getSnapshot().draft.target, 'Hand edit meanwhile');
  assert.equal(ctrl.getSnapshot().translationStream?.status, 'ready_unapplied');
  assert.equal(ctrl.getSnapshot().translationStream?.previewText, 'Jinhsi');
  assert.ok(memorySlots(ctrl.getSnapshot().draft).every(row => !row.receipt));
  // Adopting replaces the text as one step, and undo brings the hand edit back.
  assert.equal(ctrl.adoptPendingStreamTranslation(), true);
  assert.equal(ctrl.getSnapshot().draft.target, 'Jinhsi');
  assert.equal(ctrl.getSnapshot().translationStream, null);
  ctrl.undo();
  assert.equal(ctrl.getSnapshot().draft.target, 'Hand edit meanwhile');

  const silent = documentRoute(() => new Promise(() => {}));
  const dropped = createWorkbenchController({ initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION], streamPost: silent.streamPost });
  t.after(() => dropped.dispose());
  dropped.editText('source', '今汐');
  const inflight = dropped.translateInReview();
  for (let i = 0; i < 100 && !silent.calls.length; i += 1) await new Promise(resolve => setTimeout(resolve, 2));
  dropped.editText('source', '长离');
  await inflight;
  assert.equal(silent.calls[0].signal.aborted, true);
  assert.equal(dropped.getSnapshot().draft.target, '');
  assert.equal(dropped.getSnapshot().translating, false);
  assert.equal(dropped.getSnapshot().error, null);
});

test('dossier adoption covers a folded sense only for the same pair and direction', () => {
  const entries = [{ source: '夜归', target: 'Midnight Rangers', direction: 'en' }];
  const sense = { source: '夜归', target: 'midnight rangers', direction: 'en' };
  assert.equal(isAdoptedPair(entries, sense), true);
  assert.equal(isAdoptedPair(entries, { ...sense, direction: 'zh' }), false);
  assert.equal(isAdoptedPair(entries, { ...sense, target: 'Rangers' }), false);
  assert.equal(isAdoptedPair([], sense), false);
});

test('content-intent: target-box direction flip, fallback provenance and selective replacement', () => {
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

  const occ = findScalarSpans('🌙 Echo and echo in Echoes. éEcho, 声骸Echoes.', 'Echo');
  assert.deepEqual(occ.map(o => o.start), [2, 11]);
  assert.equal(occ.length, 2);
  assert.deepEqual(occ.map(o => o.text), ['Echo', 'echo']);

  const previews = findScalarSpans('Sound shell and Sound shell.', 'Sound shell');
  assert.equal(previews.length, 2);
  // Select only the first occurrence (avoiding second homograph).
  const applied = applySelectedReplacements('Sound shell and Sound shell.', [previews[0]], 'Echo');
  assert.equal(applied?.appliedCount, 1);
  assert.equal(applied?.nextText, 'Echo and Sound shell.');
});
