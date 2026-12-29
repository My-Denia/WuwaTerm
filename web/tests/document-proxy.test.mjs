// The document route of the same-origin proxy: what the shared pool is charged, and what reaches the browser.
import assert from 'node:assert/strict';
import test from 'node:test';
import { parseDocumentTranslationRequest, proxyDocumentTranslationRequest } from '../lib/wuwaterm-proxy.js';
import { POOL_LIMITS } from '../lib/shared-pool.js';
import { createPool, fixtureEnvironment } from './helpers/pool-fixture.mjs';

const SOURCE = `${'潮'.repeat(1500)}\n\n${'灯'.repeat(1500)}`;
const UNIT = { start: 0, end: 1502, core_start: 0, core_end: 1500 };
const UNIT_TWO = { start: 1502, end: 3002, core_start: 1502, core_end: 3002 };
const INPUT = { source: SOURCE, to: 'en' };
const sse = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
const START = sse('start', { request_id: 'req-1', direction: 'en', units: 2, remaining: 2 });
const SEGMENT = sse('segment', { ...UNIT, text: 'tide', kind: 'llm', dictionary_miss: false, secret_field: 'dropped' });
const SEGMENT_TWO = sse('segment', { ...UNIT_TWO, text: 'lamp', kind: 'llm', dictionary_miss: false });
const PARTIAL = sse('complete', { status: 'partial', reason: 'unit_limit', usage: { model_calls: 1 } });
const LAST = sse('start', { request_id: 'req-1', direction: 'en', units: 1, remaining: 1 });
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
  assert.equal(used(), 0, 'admission only checks that the day has room');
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
  legacy.stream().push(START, sse('unit', UNIT), SEGMENT, PARTIAL);
  assert.match(await legacyRes.text(), /"status":"partial"/u);
});

test('a continuing document can recover a suffix and a replacement has its own attempt', async () => {
  for (const [max_units, run, expected] of [
    [100, 'recovered-document', /^resume$/u],
    [undefined, 'translate-new-unit', null],
    [100, '1.r-' + 'a'.repeat(32), /^retranslate=[a-f0-9]{32}$/u],
    [undefined, '1.r-' + 'b'.repeat(32), /^retranslate=[a-f0-9]{32}$/u],
  ]) {
    const { db, environment } = pool();
    const upstream = core();
    const input = { ...INPUT, max_units, done: [{ start: 0, end: UNIT.end, target: 'tide', origin: 'machine' }],
      scope: [{ start: UNIT.end, end: UNIT_TWO.end }] };
    const response = await proxyDocumentTranslationRequest({ environment, input, run, fetchImpl: async (url, init) => {
      if (init.method === 'POST') {
        if (expected) assert.match(init.headers.prefer, expected);
        else assert.equal(init.headers.prefer, undefined);
        assert.ok(!JSON.stringify(init.headers).includes(run));
      }
      return upstream.fetchImpl(url, init);
    } });
    upstream.stream().push(LAST, sse('unit', UNIT_TWO), SEGMENT_TWO, COMPLETE);
    const wire = await response.text();
    assert.match(wire, /"text":"lamp"/u);
    assert.match(wire, /"status":"done"/u);
    db.close();
  }
});

test('only a covered source can finish a batch, and empty or misplaced segments cost no characters', async () => {
  const prefix = [sse('unit', UNIT), SEGMENT];
  const skip = { ...UNIT, core_start: 1 };
  const blank = sse('segment', { ...UNIT, text: '\n\u3000', kind: 'llm', dictionary_miss: false });
  for (const [name, frames, charged] of [
    ['nothing', [sse('start', { request_id: 'r', direction: 'en', units: 0, remaining: 0 })], 0],
    ['late start', [LAST, sse('unit', UNIT_TWO), SEGMENT_TWO], 0],
    ['missing within bounds', [START, sse('unit', skip)], 0],
    ['empty', [START, sse('unit', UNIT), blank], 0],
    ['missing tail', [LAST, ...prefix], 1500],
    ['wrong position', [START, ...prefix, ...prefix], 1500],
  ]) {
    const { db, environment, used } = pool();
    const upstream = core();
    const response = await proxyDocumentTranslationRequest({
      environment, input: { ...INPUT, max_units: 100 }, run: 'missing-passage-test', fetchImpl: upstream.fetchImpl,
    });
    upstream.stream().push(...frames, COMPLETE);
    const wire = await response.text();
    assert.doesNotMatch(wire, /event: complete/u, name);
    assert.match(wire, /"code":"document_incomplete"/u, name);
    assert.equal(used(), charged, name);
    assert.equal((wire.match(/event: segment/gu) ?? []).length, Number(charged > 0), name);
    db.close();
  }
});

test('a stream that outlives its day charges the day on which each unit is finished', async () => {
  const { db, environment } = pool();
  const upstream = core();
  const response = await proxyDocumentTranslationRequest({ environment, input: { ...INPUT, max_units: 10 }, fetchImpl: upstream.fetchImpl });
  db.advance(86400);
  upstream.stream().push(START, sse('unit', UNIT), SEGMENT, sse('unit', UNIT_TWO), SEGMENT_TWO, COMPLETE);
  assert.match(await response.text(), /"status":"done"/u);
  assert.equal(db.row().character_used, 3000);
  assert.equal(db.row().translation_used, 0);
});

test('a late replay cannot refund a different day’s request', async () => {
  const { db, environment } = pool();
  const send = async () => {
    const up = core();
    const response = await proxyDocumentTranslationRequest({
      environment, input: { ...INPUT, max_units: 10 }, run: 'same-run-over-two-days', fetchImpl: up.fetchImpl,
    });
    assert.equal(response.status, 200);
    return async () => {
      up.stream().push(START, sse('unit', UNIT), SEGMENT, sse('unit', UNIT_TWO), SEGMENT_TWO, COMPLETE);
      assert.match(await response.text(), /"status":"done"/u);
    };
  };
  // Let tomorrow's tab pay for both units before yesterday's stream finishes.
  const delayed = await send();
  db.advance(86400);
  const today = await send();
  await today();
  await delayed();
  assert.equal(db.row().character_used, 3000);
  assert.equal(db.row().translation_used, 1);
  assert.equal(db.row().resends_used, 0);
});

test('mid-unit complete(partial) keeps retry_after, mid-unit complete(done) is rejected, and neither is charged', async () => {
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
  assert.match(await badDoneRes.text(), /"code":"document_incomplete"/u);
  assert.equal(used(), 0);
});

test('a request that ends before a translation is finished charges no characters, and invalid unit/segment order is rejected', async () => {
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
    environment, input: INPUT, fetchImpl: active.fetchImpl, timeoutMs: 2_000, idleTimeoutMs: 400,
  });
  const activeReading = activeRes.text();
  active.stream().push(START, sse('unit', UNIT));
  await new Promise(resolve => setTimeout(resolve, 200));
  active.stream().push(': keepalive\n\n');
  await new Promise(resolve => setTimeout(resolve, 200));
  active.stream().push(SEGMENT, PARTIAL);
  const activeText = await activeReading;
  assert.match(activeText, /event: complete/u);
  assert.equal(used(), 1500);

  db.advance(61);
  const silent = core();
  const silentRes = await proxyDocumentTranslationRequest({
    environment, input: INPUT, fetchImpl: silent.fetchImpl, timeoutMs: 2_000, idleTimeoutMs: 300,
  });
  silent.stream().push(START, sse('unit', UNIT));
  const silentText = await silentRes.text();
  assert.match(silentText, /timed out/u);
  assert.equal(used(), 1500);

  // A draft on screen is not a translation: stalling after it charges nothing.
  db.advance(61);
  const drafted = core();
  const draftedRes = await proxyDocumentTranslationRequest({
    environment, input: { ...INPUT, include_drafts: true }, fetchImpl: drafted.fetchImpl, timeoutMs: 2_000, idleTimeoutMs: 300,
  });
  drafted.stream().push(START, sse('unit', UNIT), sse('draft', { start: 0, text: 'FULL' }));
  const draftedText = await draftedRes.text();
  assert.match(draftedText, /FULL/u);
  assert.equal(used(), 1500);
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
  const many = await ask([bytes([START, sse('unit', UNIT), ...Array(3).fill(sse('draft', { start: 0, text: 'a'.repeat(60_000) })), SEGMENT, PARTIAL].join(''))]);
  assert.doesNotMatch(many.text, oversized);
  assert.match(many.text, /event: complete/u);
  // Fewer UTF-16 units than the limit, more bytes.
  assert.match((await ask([bytes(`${START}${sse('unit', UNIT)}${sse('draft', { start: 0, text: '中'.repeat(60_000) })}`)])).text, oversized);
  // Exactly the limit passes when the separator is split across reads; one byte more does not.
  for (const separator of ['\n\n', '\r\n\r\n']) {
    for (const extra of [0, 1]) {
      const head = bytes(`${START}${sse('unit', UNIT)}${sized(extra)}${separator.slice(0, separator.length / 2)}`);
      const tail = bytes(`${separator.slice(separator.length / 2)}${SEGMENT}${PARTIAL}`);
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

test('document error detail is forwarded only to self-hosted/local runtimes and stripped on the public site', async () => {
  const { environment: publicEnv } = pool();
  const pubUp = core();
  const pubRes = await proxyDocumentTranslationRequest({ environment: publicEnv, input: INPUT, fetchImpl: pubUp.fetchImpl });
  pubUp.stream().push(
    START,
    sse('error', { request_id: 'r-pub', code: 'llm_unavailable', message: 'down', detail: 'auth_failed', retryable: true, usage: { model_calls: 0 } }),
  );
  pubUp.stream().end();
  const pubText = await pubRes.text();
  assert.match(pubText, /"code":"llm_unavailable"/u);
  assert.equal(pubText.includes('auth_failed'), false);

  const { db: selfDb, environment: selfBase } = pool();
  const selfhostEnv = {
    ...selfBase,
    WUWATERM_RUNTIME_MODE: 'selfhost',
    WUWATERM_LOCAL_LIMITS: {
      upstreamPerMinute: 120,
      translationsPerMinute: 60,
      termsPerDay: 10_000,
      translationsPerDay: 10_000,
      charactersPerDay: 10_000_000,
      metaPerDay: 10_000,
      reviewsPerDay: 10_000,
    },
  };
  const selfUp = core();
  const selfRes = await proxyDocumentTranslationRequest({ environment: selfhostEnv, input: INPUT, fetchImpl: selfUp.fetchImpl });
  selfUp.stream().push(
    START,
    sse('error', { request_id: 'r-self', code: 'llm_unavailable', message: 'down', detail: 'auth_failed', retryable: true, usage: { model_calls: 0 } }),
  );
  selfUp.stream().end();
  const selfText = await selfRes.text();
  assert.match(selfText, /"detail":"auth_failed"/u);

  // Unknown future Core detail code must not break error forwarding (filtered out instead of schema error).
  selfDb.advance(61);
  const futureUp = core();
  const futureRes = await proxyDocumentTranslationRequest({ environment: selfhostEnv, input: INPUT, fetchImpl: futureUp.fetchImpl });
  futureUp.stream().push(
    START,
    sse('error', { request_id: 'r-fut', code: 'llm_unavailable', message: 'down', detail: 'future_core_code', retryable: true, usage: { model_calls: 0 } }),
  );
  futureUp.stream().end();
  const futureText = await futureRes.text();
  assert.match(futureText, /"code":"llm_unavailable"/u);
  assert.equal(futureText.includes('future_core_code'), false);
});

test('received units match Core scalar bounds before spending a recovery request', async () => {
  for (const paid of ['潮'.repeat(1999) + '🐋', '\uFEFF漂泊者']) {
    const { db, environment } = pool();
    const upstream = core();
    const run = 'recovered-document';
    const length = Array.from(paid).length;
    const unit = { start: 0, end: length + 2, core_start: 0, core_end: length };
    const input = { source: paid + '\n\n下一段', to: 'en' };
    const ask = done => proxyDocumentTranslationRequest({ environment, input: { ...input, done }, run, fetchImpl: upstream.fetchImpl });
    const first = await ask([]);
    upstream.stream().push(START, sse('unit', unit), sse('segment', { ...unit, text: 'EN', kind: 'llm', dictionary_miss: false }), PARTIAL);
    assert.match(await first.text(), /event: segment/u);
    await db.prepare('UPDATE shared_pool SET translation_used = ?1 RETURNING id').bind(POOL_LIMITS.translationsPerDay).first();
    db.advance(61);
    const next = await ask([{ start: 0, end: unit.end, origin: 'machine', target: 'EN' }]);
    if (next.ok) await next.body.cancel();
    assert.equal(next.status, 429);
    assert.equal(upstream.sent.length, 1);
    assert.equal(db.row().resends_used, 0);
    db.close();
  }
});
