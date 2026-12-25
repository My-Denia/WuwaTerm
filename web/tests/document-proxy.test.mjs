// The document route of the same-origin proxy: what the shared pool is charged, and what reaches the browser.
import assert from 'node:assert/strict';
import test from 'node:test';
import { POOL_LIMITS } from '../lib/shared-pool.js';
import { parseDocumentTranslationRequest, proxyDocumentTranslationRequest } from '../lib/wuwaterm-proxy.js';
import { createPool, fixtureEnvironment } from './helpers/pool-fixture.mjs';

const SOURCE = `${'潮'.repeat(1500)}\n\n${'灯'.repeat(1500)}`;
const UNIT = { start: 0, end: 1502, core_start: 0, core_end: 1500 };
const UNIT_TWO = { start: 1502, end: 3002, core_start: 1502, core_end: 3002 };
const INPUT = { source: SOURCE, to: 'en' };
const sse = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
const START = sse('start', { request_id: 'req-1', direction: 'en', units: 2, remaining: 2 });
const SEGMENT = sse('segment', { ...UNIT, text: 'tide', kind: 'llm', dictionary_miss: false, secret_field: 'dropped' });
const SEGMENT_TWO = sse('segment', { ...UNIT_TWO, text: 'lamp', kind: 'llm', dictionary_miss: false });
const COMPLETE = sse('complete', { status: 'done', usage: { model_calls: 2 } });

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

test('multiple units stream with explicit max_units, default omitted max_units to 1, and charge each unit incrementally', async () => {
  const { db, environment, used } = pool();
  const upstream = core();
  const response = await proxyDocumentTranslationRequest({ environment, input: { ...INPUT, max_units: 100 }, fetchImpl: upstream.fetchImpl });
  assert.equal(response.status, 200);
  assert.equal(upstream.sent[0].max_units, 100);
  assert.equal(used(), 2000, 'admission reserves at most one unit (2,000 chars), not the whole document');
  upstream.stream().push(START, sse('unit', UNIT), SEGMENT, sse('unit', UNIT_TWO), SEGMENT_TWO, COMPLETE);
  const text = await response.text();
  assert.equal(used(), 3000);
  assert.equal(db.row().translation_used, 1);
  assert.equal([...text.matchAll(/event: segment/gu)].length, 2);
  assert.equal(text.includes('secret_field'), false);

  // Older clients omit max_units and must receive single-unit requests.
  db.advance(61);
  const legacy = core();
  const legacyRes = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: legacy.fetchImpl });
  assert.equal(legacy.sent[0].max_units, 1);
  legacy.stream().push(START, sse('unit', UNIT), SEGMENT, COMPLETE);
  await legacyRes.text();
});

test('two concurrent long streams share the pool without false exhaustion, and a stream stops cleanly at the daily boundary', async () => {
  const { db, environment, used } = pool();
  const upstreamA = core();
  const resA = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: upstreamA.fetchImpl });
  assert.equal(resA.status, 200);
  assert.equal(used(), 2000);
  db.advance(61);
  const upstreamB = core();
  const resB = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: upstreamB.fetchImpl });
  assert.equal(resB.status, 200, 'second long-document user is admitted while first is still streaming');
  assert.equal(used(), 4000);
  upstreamA.stream().push(START, sse('unit', UNIT), SEGMENT, sse('unit', UNIT_TWO), SEGMENT_TWO, COMPLETE);
  upstreamB.stream().push(START, sse('unit', UNIT), SEGMENT, sse('unit', UNIT_TWO), SEGMENT_TWO, COMPLETE);
  await Promise.all([resA.text(), resB.text()]);
  assert.equal(used(), 6000);

  // Fill to 10,000 used (2,000 remaining), then stream a 3,000-char doc: unit 1 (1,500) lands and unit 2 (1,500) stops at the boundary.
  for (let i = 0; i < 2; i += 1) {
    db.advance(61);
    const fillerUp = core();
    const filler = await proxyDocumentTranslationRequest({ environment, input: { source: '潮'.repeat(2000), to: 'en' }, fetchImpl: fillerUp.fetchImpl });
    const full = { start: 0, end: 2000, core_start: 0, core_end: 2000 };
    fillerUp.stream().push(START, sse('unit', full), sse('segment', { ...full, text: 'ok', kind: 'llm', dictionary_miss: false }), COMPLETE);
    await filler.text();
  }
  assert.equal(used(), POOL_LIMITS.charactersPerDay - 2000);
  db.advance(61);
  const tailUp = core();
  const tail = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: tailUp.fetchImpl });
  tailUp.stream().push(
    START,
    sse('unit', UNIT),
    sse('draft', { start: UNIT.start, text: 'tide-draft\n\nunpaid-unit-two-draft' }),
    SEGMENT,
    sse('unit', UNIT_TWO),
    sse('draft', { start: UNIT_TWO.start, text: 'secret-draft' }),
    SEGMENT_TWO,
  );
  const text = await tail.text();
  assert.equal([...text.matchAll(/event: segment/gu)].length, 1);
  assert.match(text, /"code":"translation_pool_exhausted"/u);
  assert.equal(text.includes('tide-draft'), true, 'paid unit 1 draft reaches client');
  assert.equal(text.includes('unpaid-unit-two-draft'), false, 'metered unit 1 draft never leaks unit 2 text');
  assert.equal(text.includes('secret-draft'), false, 'exhausted unit draft never reaches client');
  assert.equal(text.includes('lamp'), false, 'exhausted unit segment never reaches client');
  assert.equal(used(), POOL_LIMITS.charactersPerDay - 500);
});

test('a refund never lands on the next day, while subsequent units roll over UTC midnight and DB errors stay retryable', async () => {
  const { db, environment, used } = pool();
  const upstream = core();
  const late = await proxyDocumentTranslationRequest({ environment, input: { ...INPUT, max_units: 10 }, fetchImpl: upstream.fetchImpl });
  const lateStream = upstream.stream();
  db.advance(86400);
  const next = await proxyDocumentTranslationRequest({ environment, input: { ...INPUT, max_units: 10 }, fetchImpl: upstream.fetchImpl });
  upstream.stream().push(START, sse('unit', UNIT), SEGMENT, COMPLETE);
  await next.text();
  assert.equal(used(), 1500);
  lateStream.push(START, sse('unit', { ...UNIT, core_end: 100 }), sse('segment', { ...UNIT, core_end: 100, text: 'x', kind: 'llm', dictionary_miss: false }), sse('unit', UNIT_TWO), SEGMENT_TWO, COMPLETE);
  const rolledText = await late.text();
  assert.doesNotMatch(rolledText, /translation_pool_exhausted/u);
  assert.equal(used(), 3000, 'unit 0 refund ignored on new day; unit 2 charged cleanly on new day');

  // A DB error on unit 2 reports retryable internal error, never translation_pool_exhausted.
  db.advance(61);
  const flakyEnv = {
    ...environment,
    DB: {
      prepare(sql) {
        const stmt = db.prepare(sql);
        return {
          bind(...args) { stmt.bind(...args); return this; },
          async first() {
            if (sql.includes('RETURNING day_key')) throw new Error('d1 unavailable');
            return stmt.first();
          },
        };
      },
    },
  };
  const flakyUp = core();
  const flakyRes = await proxyDocumentTranslationRequest({ environment: flakyEnv, input: { ...INPUT, max_units: 10 }, fetchImpl: flakyUp.fetchImpl });
  flakyUp.stream().push(START, sse('unit', UNIT), SEGMENT, sse('unit', UNIT_TWO), SEGMENT_TWO);
  const flakyText = await flakyRes.text();
  assert.match(flakyText, /"code":"internal".*"retryable":true/u);
  assert.doesNotMatch(flakyText, /translation_pool_exhausted/u);
  assert.equal(flakyText.includes('lamp'), false);
  assert.equal(used(), 4500);
});

test('mid-unit complete(partial) preserves retry_after and refunds; mid-unit complete(done) is rejected; concurrent cancel never double-refunds', async () => {
  const { db, environment, used } = pool();
  const up = core();
  const partialRes = await proxyDocumentTranslationRequest({ environment, input: { ...INPUT, max_units: 10 }, fetchImpl: up.fetchImpl });
  up.stream().push(START, sse('unit', UNIT), sse('complete', { status: 'partial', reason: 'rate_limited', retry_after: 7, usage: { model_calls: 1 } }));
  const partialText = await partialRes.text();
  assert.match(partialText, /event: complete\ndata:.*"reason":"rate_limited".*"retry_after":7/u);
  assert.equal(used(), 0);

  db.advance(61);
  const badDone = core();
  const badDoneRes = await proxyDocumentTranslationRequest({ environment, input: { ...INPUT, max_units: 10 }, fetchImpl: badDone.fetchImpl });
  badDone.stream().push(START, sse('unit', UNIT), COMPLETE);
  assert.match(await badDoneRes.text(), /violated schema/u);
  assert.equal(used(), 0);

  // Slow first-unit refund + concurrent cancel must never refund twice below the pre-request balance.
  db.advance(61);
  const preload = core();
  const preRes = await proxyDocumentTranslationRequest({ environment, input: { source: '潮'.repeat(2000), to: 'en' }, fetchImpl: preload.fetchImpl });
  const full = { start: 0, end: 2000, core_start: 0, core_end: 2000 };
  preload.stream().push(START, sse('unit', full), sse('segment', { ...full, text: 'ok', kind: 'llm', dictionary_miss: false }), COMPLETE);
  await preRes.text();
  assert.equal(used(), 2000);

  db.advance(61);
  const slowEnv = {
    ...environment,
    DB: {
      prepare(sql) {
        const stmt = db.prepare(sql);
        return {
          bind(...args) { stmt.bind(...args); return this; },
          async first() {
            if (sql.includes('MAX(0')) await new Promise(r => setTimeout(r, 80));
            return stmt.first();
          },
        };
      },
    },
  };
  const slowUp = core();
  const smallUnit = { start: 0, end: 10, core_start: 0, core_end: 10 };
  const slowRes = await proxyDocumentTranslationRequest({ environment: slowEnv, input: { ...INPUT, max_units: 10 }, fetchImpl: slowUp.fetchImpl });
  const reader = slowRes.body.getReader();
  const dec = new TextDecoder();
  slowUp.stream().push(START, sse('unit', smallUnit), sse('draft', { start: 0, text: 'x' }));
  // Read start, unit, and both liveness keepalive probes; the next read enters slow refundCharacters.
  let seen = '';
  while ((seen.match(/: keepalive/gu)?.length ?? 0) < 2) seen += dec.decode((await reader.read()).value, { stream: true });
  const pendingRead = reader.read().catch(() => {});
  await new Promise(r => setTimeout(r, 45));
  await reader.cancel();
  await pendingRead;
  await new Promise(r => setTimeout(r, 120));
  assert.equal(used(), 2000, 'balance never drops below pre-request usage');
});

test('a request that ends before any unit hands every character back, and invalid unit/segment order is rejected', async () => {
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
    [START, sse('unit', UNIT), sse('unit', UNIT_TWO)],
    [START, sse('unit', UNIT), SEGMENT_TWO],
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

test('a caller that leaves is settled once: untranslated units never charge, drafted or delivered units stay charged', async () => {
  const { db, environment, used } = pool();
  const cases = [
    [[START], 0],
    [[START, sse('unit', UNIT)], 0],
    [[START, sse('unit', UNIT), sse('draft', { start: 0, text: 'partial' })], 1500],
    [[START, sse('unit', UNIT), SEGMENT, sse('unit', UNIT_TWO)], 1500],
  ];
  for (const [frames, expected] of cases) {
    db.advance(86400);
    const upstream = core();
    const abort = new AbortController();
    const response = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: upstream.fetchImpl, signal: abort.signal });
    const reader = response.body.getReader();
    const dec = new TextDecoder();
    upstream.stream().push(...frames);
    let received = '';
    let eventCount = 0;
    while (eventCount < frames.length) {
      const { done, value } = await reader.read();
      if (done) break;
      received += dec.decode(value, { stream: true });
      eventCount = [...received.matchAll(/^event: /gmu)].length;
    }
    abort.abort();
    await reader.cancel();
    assert.equal(used(), expected);
  }

  // Unit 2 announced and even drafted on Core, but client cancels right when the liveness probe is emitted: unit 2 never charges.
  db.advance(86400);
  const upstream = core();
  const abort = new AbortController();
  const response = await proxyDocumentTranslationRequest({ environment, input: { ...INPUT, max_units: 10 }, fetchImpl: upstream.fetchImpl, signal: abort.signal });
  const reader = response.body.getReader();
  const dec = new TextDecoder();
  upstream.stream().push(START, sse('unit', UNIT), SEGMENT, sse('unit', UNIT_TWO));
  let text = '';
  while (!text.includes('"core_start":1502')) text += dec.decode((await reader.read()).value, { stream: true });
  assert.equal(used(), 1500, 'announcing unit 2 never pre-charges D1');
  upstream.stream().push(sse('draft', { start: UNIT_TWO.start, text: 'unseen-draft' }), SEGMENT_TWO);
  const probeChunk = dec.decode((await reader.read()).value, { stream: true });
  assert.equal(probeChunk, ': keepalive\n\n');
  assert.equal(used(), 1500, 'probe precedes unit 2 charge');
  abort.abort();
  await reader.cancel();
  assert.equal(used(), 1500, 'cancelling on probe prevents charging unseen unit 2');

  // Unit 2's draft arrives right after unit 1's segment, and the client disconnects one network round-trip later:
  // the inter-unit wait holds unit 2's probe and charge until the cancel lands, while unit 1 streams immediately.
  db.advance(86400);
  const fastUp = core();
  const fastAbort = new AbortController();
  const startedAt = performance.now();
  const fastRes = await proxyDocumentTranslationRequest({ environment, input: { ...INPUT, max_units: 10 }, fetchImpl: fastUp.fetchImpl, signal: fastAbort.signal });
  const fastReader = fastRes.body.getReader();
  fastUp.stream().push(
    START,
    sse('unit', UNIT),
    sse('draft', { start: UNIT.start, text: 'first-draft' }),
    SEGMENT,
    sse('unit', UNIT_TWO),
    sse('draft', { start: UNIT_TWO.start, text: 'unseen-next-draft' }),
    SEGMENT_TWO,
  );
  let seen = '';
  let firstDraftMs = null;
  let cancelTimer = null;
  try {
    while (true) {
      const { done, value } = await fastReader.read();
      if (done) break;
      seen += dec.decode(value, { stream: true });
      if (firstDraftMs === null && seen.includes('first-draft')) firstDraftMs = performance.now() - startedAt;
      if (cancelTimer === null && seen.includes('"text":"tide"')) {
        cancelTimer = setTimeout(() => {
          fastAbort.abort();
          void fastReader.cancel().catch(() => {});
        }, 150);
      }
    }
  } finally {
    if (cancelTimer !== null) clearTimeout(cancelTimer);
  }
  assert.ok(firstDraftMs !== null && firstDraftMs < 250, `unit 1 draft was delayed (${firstDraftMs}ms)`);
  assert.equal(seen.includes('unseen-next-draft'), false, 'unit 2 draft must not reach a pausing client');
  assert.equal(used(), 1500, 'delayed cancel after segment 1 must not charge unit 2');
});

test('the upstream token never reaches the browser, and a request with nothing left to translate is not charged', async () => {
  const { db, environment, used } = pool();
  const upstream = core();
  const response = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: upstream.fetchImpl });
  upstream.stream().push(START, sse('unit', UNIT), sse('segment', { ...UNIT, text: environment.WUWATERM_SITE_DEVICE_TOKEN, kind: 'llm', dictionary_miss: false }));
  const text = await response.text();
  assert.equal(text.includes(environment.WUWATERM_SITE_DEVICE_TOKEN), false);
  assert.match(text, /violated schema/u);
  assert.equal(used(), 0);
  db.advance(61);
  const done = await proxyDocumentTranslationRequest({ environment, fetchImpl: upstream.fetchImpl, input: { ...INPUT, scope: [{ start: 0, end: 4 }], done: [{ start: 0, end: 4, origin: 'machine', target: 'x' }] } });
  assert.equal(done.status, 400);
  assert.equal(db.row().translation_used, 1);
});

test('idle timeout disconnects a silent stream while active frames keep a long stream alive', async () => {
  const { db, environment, used } = pool();
  const active = core();
  const activeRes = await proxyDocumentTranslationRequest({
    environment, input: INPUT, fetchImpl: active.fetchImpl, timeoutMs: 500, idleTimeoutMs: 40,
  });
  const activeReading = activeRes.text();
  active.stream().push(START, sse('unit', UNIT));
  await new Promise(resolve => setTimeout(resolve, 20));
  active.stream().push(': keepalive\n\n');
  await new Promise(resolve => setTimeout(resolve, 20));
  active.stream().push(SEGMENT, COMPLETE);
  const activeText = await activeReading;
  assert.match(activeText, /event: complete/u);
  assert.equal(used(), 1500);

  db.advance(61);
  const silent = core();
  const silentRes = await proxyDocumentTranslationRequest({
    environment, input: INPUT, fetchImpl: silent.fetchImpl, timeoutMs: 500, idleTimeoutMs: 30,
  });
  silent.stream().push(START, sse('unit', UNIT));
  const silentText = await silentRes.text();
  assert.match(silentText, /timed out/u);
  assert.equal(used(), 1500);

  // Once a draft reaches the client, stalling past idle timeout keeps that unit charged.
  db.advance(61);
  const drafted = core();
  const draftedRes = await proxyDocumentTranslationRequest({
    environment, input: { ...INPUT, include_drafts: true }, fetchImpl: drafted.fetchImpl, timeoutMs: 500, idleTimeoutMs: 30,
  });
  drafted.stream().push(START, sse('unit', UNIT), sse('draft', { start: 0, text: 'FULL' }));
  const draftedText = await draftedRes.text();
  assert.match(draftedText, /FULL/u);
  assert.equal(used(), 3000);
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

test('a Core without the capability is refused before anything is charged or sent', async () => {
  const { db, environment } = pool();
  const sent = [];
  const response = await proxyDocumentTranslationRequest({
    environment, input: INPUT,
    fetchImpl: async url => {
      sent.push(url.pathname);
      return Response.json({ api_version: 'v1', capabilities: [], request_id: 'cap' });
    },
  });
  assert.equal(response.status, 503);
  assert.equal((await response.json()).reason, 'document_translation_unavailable');
  assert.equal(sent.length, 1);
  assert.equal(db.count(), 0);
});

test('the frame size limit counts the UTF-8 bytes of one event, not the whole chunk', async () => {
  const limit = 131_072;
  const bytes = text => new TextEncoder().encode(text);
  const draft = text => sse('draft', { start: 0, text }).slice(0, -2);
  // A valid event of exactly `limit + extra` bytes without its separator.
  const sized = extra => {
    const padding = limit - bytes(draft('')).byteLength + extra;
    return draft('中'.repeat(Math.floor(padding / 3)) + 'a'.repeat(padding % 3));
  };
  const oversized = /Upstream stream frame exceeded size limit/u;
  const ask = async (chunks, { close = true } = {}) => {
    const { environment } = pool();
    let cancelled = false;
    let guard;
    const upstream = core(() => new Response(new ReadableStream({
      start(controller) {
        chunks.forEach(chunk => controller.enqueue(chunk));
        // Safety net: a proxy that neither refuses nor cancels fails on `cancelled` instead of hanging.
        if (close) controller.close();
        else guard = setTimeout(() => controller.close(), 2_000);
      },
      cancel() { cancelled = true; clearTimeout(guard); },
    }), { headers: { 'content-type': 'text/event-stream' } }));
    const response = await proxyDocumentTranslationRequest({ environment, input: INPUT, fetchImpl: upstream.fetchImpl });
    return { text: await response.text(), cancelled };
  };

  // Several events, each within the limit, arrive in one chunk that is far over it.
  const many = await ask([bytes([START, sse('unit', UNIT), ...Array(3).fill(sse('draft', { start: 0, text: 'a'.repeat(60_000) })), SEGMENT, COMPLETE].join(''))]);
  assert.doesNotMatch(many.text, oversized);
  assert.match(many.text, /event: complete/u);
  // Fewer UTF-16 units than the limit, more bytes.
  assert.match((await ask([bytes(`${START}${sse('unit', UNIT)}${sse('draft', { start: 0, text: '中'.repeat(60_000) })}`)])).text, oversized);
  // Exactly the limit passes when the separator is split across reads; one byte more does not.
  for (const separator of ['\n\n', '\r\n\r\n']) {
    for (const extra of [0, 1]) {
      const head = bytes(`${START}${sse('unit', UNIT)}${sized(extra)}${separator.slice(0, separator.length / 2)}`);
      const tail = bytes(`${separator.slice(separator.length / 2)}${SEGMENT}${COMPLETE}`);
      const { text } = await ask([head, tail]);
      assert.equal(oversized.test(text), extra === 1, `${JSON.stringify(separator)} +${extra}`);
      assert.equal(/event: complete/u.test(text), extra === 0);
    }
  }
  // A blank block is measured before it is skipped, also at the end of the stream.
  assert.match((await ask([bytes(`${' '.repeat(limit + 1)}\n\n`)])).text, oversized);
  assert.match((await ask([bytes(`${' '.repeat(limit)}\n`)])).text, oversized);
  // A block that never ends is refused while the upstream is still open, and the upstream is cancelled.
  const endless = await ask([bytes('中'.repeat(60_000))], { close: false });
  assert.match(endless.text, oversized);
  assert.equal(endless.cancelled, true);
});
