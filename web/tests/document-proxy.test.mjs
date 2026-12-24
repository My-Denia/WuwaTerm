// The document route of the same-origin proxy: what the shared pool is charged, and what reaches the browser.
import assert from 'node:assert/strict';
import test from 'node:test';
import { POOL_LIMITS } from '../lib/shared-pool.js';
import { parseDocumentTranslationRequest, proxyDocumentTranslationRequest } from '../lib/wuwaterm-proxy.js';
import { createPool, fixtureEnvironment } from './helpers/pool-fixture.mjs';

const SOURCE = `${'潮'.repeat(1500)}\n\n${'灯'.repeat(1500)}`;
const UNIT = { start: 0, end: 1502, core_start: 0, core_end: 1500 };
const INPUT = { source: SOURCE, to: 'en' };
const sse = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
const START = sse('start', { request_id: 'req-1', direction: 'en', units: 2, remaining: 2 });
const SEGMENT = sse('segment', { ...UNIT, text: 'tide', kind: 'llm', dictionary_miss: false, secret_field: 'dropped' });
const COMPLETE = sse('complete', { status: 'partial', reason: 'unit_limit', usage: { model_calls: 1 } });

/** A Core whose document stream is fed by the test, one frame at a time. */
function core(respond) {
  const sent = [];
  let feed;
  const fetchImpl = async (url, init) => {
    if (url.pathname.endsWith('/v1/capabilities')) {
      return Response.json({ api_version: 'v1', capabilities: ['document-translation-v1'], request_id: 'cap' });
    }
    sent.push(JSON.parse(init.body));
    if (respond) return respond();
    const encoder = new TextEncoder();
    const body = new ReadableStream({
      start(controller) {
        feed = {
          push: (...frames) => frames.forEach(frame => controller.enqueue(encoder.encode(frame))),
          end: () => controller.close(),
        };
        init.signal.addEventListener('abort', () => controller.error(new DOMException('aborted', 'AbortError')), { once: true });
      },
    });
    return new Response(body, { headers: { 'content-type': 'text/event-stream' } });
  };
  return { fetchImpl, sent, stream: () => feed };
}

function pool() {
  const db = createPool();
  return { db, environment: fixtureEnvironment(db), used: () => db.row().character_used };
}

test('one unit is asked for and only its own characters stay charged', async () => {
  const { db, environment, used } = pool();
  const upstream = core();
  const response = await proxyDocumentTranslationRequest({ environment, input: { ...INPUT, max_units: 9 }, fetchImpl: upstream.fetchImpl });
  assert.equal(response.status, 200);
  assert.equal(upstream.sent[0].max_units, 1);
  assert.equal(used(), 2000, 'admission reserves up to one unit');
  upstream.stream().push(START, sse('unit', UNIT), SEGMENT, COMPLETE);
  const text = await response.text();
  assert.equal(used(), 1500);
  assert.equal(db.row().translation_used, 1);
  assert.match(text, /event: segment/u);
  assert.equal(text.includes('secret_field'), false);
});

test('two requests cannot both take the last quota, and the refund frees what the first did not use', async () => {
  const { db, environment, used } = pool();
  const upstream = core();
  for (let i = 0; i < 5; i += 1) {
    db.advance(61);
    const filler = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: upstream.fetchImpl });
    upstream.stream().push(START, sse('unit', { ...UNIT, end: 2000, core_end: 2000 }), COMPLETE);
    await filler.text();
  }
  assert.equal(used(), POOL_LIMITS.charactersPerDay - 2000);
  db.advance(61);
  const first = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: upstream.fetchImpl });
  const firstStream = upstream.stream();
  db.advance(61);
  const second = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: upstream.fetchImpl });
  assert.equal((await second.json()).reason, 'translation_pool_exhausted');
  firstStream.push(START, sse('unit', UNIT), COMPLETE);
  await first.text();
  assert.equal(used(), POOL_LIMITS.charactersPerDay - 500);
});

test('a refund never lands on the next day', async () => {
  const { db, environment, used } = pool();
  const upstream = core();
  const late = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: upstream.fetchImpl });
  const lateStream = upstream.stream();
  db.advance(86400);
  const next = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: upstream.fetchImpl });
  upstream.stream().push(START, sse('unit', UNIT), COMPLETE);
  await next.text();
  assert.equal(used(), 1500);
  lateStream.push(START, sse('unit', { ...UNIT, core_end: 100 }), COMPLETE);
  await late.text();
  assert.equal(used(), 1500);
});

test('a request that ends before any unit hands every character back, and the count stays spent', async () => {
  const { db, environment, used } = pool();
  const refusals = [
    () => { throw new Error('network'); },
    () => Response.json({ error: { code: 'rate_limited', message: 'slow down' }, request_id: 'r' }, { status: 429, headers: { 'retry-after': '7' } }),
    () => Response.json({ error: { code: 'done_misaligned', message: 'misaligned' }, request_id: 'r' }, { status: 422 }),
  ];
  const statuses = [];
  for (const respond of refusals) {
    db.advance(61);
    const response = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: core(respond).fetchImpl });
    statuses.push([response.status, (await response.json()).reason, response.headers.get('retry-after')]);
    assert.equal(used(), 0);
  }
  assert.deepEqual(statuses, [[502, 'upstream_network_error', null], [429, 'upstream_rate_limited', '7'], [422, 'done_misaligned', null]]);
  const endings = [
    [START, sse('error', { request_id: 'r', code: 'llm_unavailable', message: 'down', retryable: true, usage: { model_calls: 0 } })],
    [START, sse('complete', { status: 'partial', reason: 'call_limit', usage: { model_calls: 0 } })],
    [START],
    [START, sse('unit', { ...UNIT, core_end: 3002, end: 3002, core_start: 3001, start: 3001 })],
    [START, SEGMENT],
  ];
  for (const frames of endings) {
    db.advance(61);
    const upstream = core();
    const response = await proxyDocumentTranslationRequest({ environment, input: { ...INPUT, scope: [{ start: 0, end: 3002 }], done: [{ start: 3001, end: 3002, origin: 'machine' }] }, fetchImpl: upstream.fetchImpl });
    upstream.stream().push(...frames);
    upstream.stream().end();
    await response.text();
    assert.equal(used(), 0, frames.at(-1));
  }
  assert.equal(db.row().translation_used, refusals.length + endings.length);
});

test('a caller that leaves is settled once: everything back before the unit, the unit charged after it', async () => {
  const { db, environment, used } = pool();
  for (const [frames, expected] of [[[START], 0], [[START, sse('unit', UNIT)], 1500]]) {
    db.advance(86400);
    const upstream = core();
    const abort = new AbortController();
    const response = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: upstream.fetchImpl, signal: abort.signal });
    const reader = response.body.getReader();
    upstream.stream().push(...frames);
    for (let i = 0; i < frames.length; i += 1) await reader.read();
    abort.abort();
    await reader.cancel();
    assert.equal(used(), expected);
  }
});

test('the upstream token never reaches the browser, and a request with nothing left to translate is not charged', async () => {
  const { db, environment, used } = pool();
  const upstream = core();
  const response = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: upstream.fetchImpl });
  upstream.stream().push(START, sse('unit', UNIT), sse('segment', { ...UNIT, text: environment.WUWATERM_SITE_DEVICE_TOKEN, kind: 'llm', dictionary_miss: false }));
  const text = await response.text();
  assert.equal(text.includes(environment.WUWATERM_SITE_DEVICE_TOKEN), false);
  assert.match(text, /violated schema/u);
  assert.equal(used(), 1500);
  db.advance(61);
  const done = await proxyDocumentTranslationRequest({ environment, fetchImpl: upstream.fetchImpl, input: { ...INPUT, scope: [{ start: 0, end: 4 }], done: [{ start: 0, end: 4, origin: 'machine', target: 'x' }] } });
  assert.equal(done.status, 400);
  assert.equal(db.row().translation_used, 1);
});

test('only this route takes a body as large as a whole manuscript', async () => {
  const request = body => new Request('https://web.example.test/api/documents/translations', {
    method: 'POST', headers: { 'content-type': 'application/json' }, body,
  });
  const long = JSON.stringify({ source: '潮'.repeat(200_000), to: 'en' });
  assert.equal((await parseDocumentTranslationRequest(request(long))).ok, true);
  assert.equal((await parseDocumentTranslationRequest(request(' '.repeat(4 * 1024 * 1024 + 1)))).response.status, 413);
  for (const body of ['{"source":"a","structures":[]}', '{"source":"a","done":[{"start":0,"end":9}]}']) {
    assert.equal((await parseDocumentTranslationRequest(request(body))).response.status, 400, body);
  }
});
