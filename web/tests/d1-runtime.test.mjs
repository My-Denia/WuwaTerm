import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { Miniflare, convertV4MiniflareOptions } from 'miniflare';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { fixtureEnvironment } from './helpers/pool-fixture.mjs';
import { WORKER_LIB_MODULES, runtimeWorkerModules } from './helpers/runtime-worker-modules.mjs';

test('0000-only D1 schema keeps the original 10 columns and is not exercised by review UPSERT', async () => {
  const bindings = fixtureEnvironment(null);
  delete bindings.DB;
  const workerOptions = { modulesRoot: fileURLToPath(new URL('../', import.meta.url)), modules: runtimeWorkerModules(), compatibilityDate: '2026-08-27', compatibilityFlags: ['nodejs_compat'], d1Databases: { DB: 'shared-beta' }, bindings };
  const mf = new Miniflare(convertV4MiniflareOptions({ workers: [{ ...workerOptions, name: 'first' }], cf: false }));
  try {
    const db = await mf.getD1Database('DB', 'first');
    const sql = readFileSync(new URL('../drizzle/0000_shared_pool.sql', import.meta.url), 'utf8');
    await db.prepare(sql).run();
    const table = await db.prepare('PRAGMA table_info(shared_pool)').all();
    assert.deepEqual(table.results.map(r => r.name), ['id','second_key','minute_key','day_key','upstream_used','translation_minute_used','terms_used','translation_used','character_used','meta_used']);
    assert.equal((await db.prepare('SELECT count(*) n FROM shared_pool').first()).n, 0);
  } finally { await mf.dispose(); }
});

test('0000 then 0001 D1 admits mixed traffic, keeps review off the translation counter, and exhausts reviews independently', async () => {
  const bindings = fixtureEnvironment(null);
  delete bindings.DB;
  const workerOptions = { modulesRoot: fileURLToPath(new URL('../', import.meta.url)), modules: runtimeWorkerModules(), compatibilityDate: '2026-08-27', compatibilityFlags: ['nodejs_compat'], d1Databases: { DB: 'shared-beta' }, bindings };
  const mf = new Miniflare(convertV4MiniflareOptions({ workers: [{ ...workerOptions, name: 'first' }, { ...workerOptions, name: 'second' }], cf: false }));
  try {
    const db = await mf.getD1Database('DB', 'first');
    await db.prepare(readFileSync(new URL('../drizzle/0000_shared_pool.sql', import.meta.url), 'utf8')).run();
    await db.prepare(readFileSync(new URL('../drizzle/0001_review_used.sql', import.meta.url), 'utf8')).run();
    const table = await db.prepare('PRAGMA table_info(shared_pool)').all();
    assert.deepEqual(table.results.map(r => r.name), ['id','second_key','minute_key','day_key','upstream_used','translation_minute_used','terms_used','translation_used','character_used','meta_used','review_used']);
  const other = await mf.getWorker('second');
  // upstream_used is a minute-window counter that legitimately resets when
  // the burst crosses a minute boundary (and the day counters when it
  // crosses UTC midnight), so capture the clock and only assert equality
  // within a window the burst provably did not leave.
  const clockBefore = await db.prepare('SELECT unixepoch() AS clock').first();
  // Sixteen contenders still put more than 2.5x the six-per-minute ceiling on one
  // singleton row from two workers, which is the property under test. Forty also
  // queued that many D1 statements behind a single row on a shared runner, so the
  // denial's classification read passed its 1s deadline and turned into a 503 that
  // never described this pool (MY-344). Each /api/terms contender uses a distinct
  // query so none bypasses D1 through proxyTermsRequest's per-isolate termsCache.
  const results = await Promise.all(Array.from({ length: 16 }, async (_, i) => {
    const started = performance.now();
    const response = await (i % 2 ? other.fetch.bind(other) : mf.dispatchFetch)('http://site.test/api/' + (i % 2 ? `terms?q=今汐-${i}` : 'meta'));
    const body = await response.text();
    return { index: i, status: response.status, elapsedMs: Math.round(performance.now() - started), body };
  }));
  const clockAfter = await db.prepare('SELECT unixepoch() AS clock').first();
  const endClock = Math.max(clockBefore.clock, clockAfter.clock);
  const secondsSpanned = endClock - clockBefore.clock + 1;
  const minutesSpanned = Math.floor(endClock / 60) - Math.floor(clockBefore.clock / 60) + 1;
  const maxAdmitted = Math.min(secondsSpanned, minutesSpanned * 6);
  const minuteFlipped = Math.floor(clockBefore.clock / 60) !== Math.floor(clockAfter.clock / 60);
  const dayFlipped = Math.floor(clockBefore.clock / 86400) !== Math.floor(clockAfter.clock / 86400);
  const admitted = results.filter(r => r.status === 200).length;
  // Report fixed error codes only: this synthetic fixture must never print a
  // raw response body, even when checking an unexpected response.
  const knownReasons = new Set([
    'shared_pool_unavailable', 'site_not_configured', 'site_invalid_request', 'site_request_too_large',
    'upstream_timeout', 'upstream_unauthorized', 'upstream_forbidden', 'upstream_not_found',
    'upstream_unavailable', 'upstream_redirect', 'upstream_invalid_content_type', 'upstream_response_too_large',
    'upstream_invalid_json', 'upstream_schema_mismatch', 'upstream_network_error',
    'invalid_request', 'payload_too_large', 'input_too_long', 'llm_unavailable', 'llm_budget_exhausted',
  ]);
  const unexpected = results.filter(r => ![200, 429].includes(r.status));
  assert.deepEqual(unexpected.map(r => {
    try {
      const reason = JSON.parse(r.body)?.reason;
      return { index: r.index, status: r.status, elapsedMs: r.elapsedMs, reason: knownReasons.has(reason) ? reason : 'unknown' };
    } catch { return { index: r.index, status: r.status, elapsedMs: r.elapsedMs, reason: 'invalid_json' }; }
  }), [], 'unexpected synthetic responses');
  assert.ok(admitted >= 1 && admitted <= maxAdmitted, `admitted=${admitted} outside [1, ${maxAdmitted}]`);
  // Cross-worker D1 reads can settle just after the responses under CI
  // scheduling; poll briefly for the counters to match the admissions
  // instead of racing one immediate read. A genuinely lost update still
  // fails once the bounded wait expires.
  let row;
  for (let attempt = 0; ; attempt++) {
    row = await db.prepare('SELECT * FROM shared_pool').first();
    const daySettled = dayFlipped || row.terms_used + row.meta_used === admitted;
    const minuteSettled = minuteFlipped || row.upstream_used === admitted;
    if (daySettled && minuteSettled) break;
    assert.ok(attempt < 80, `counters did not settle: admitted=${admitted} terms+meta=${row.terms_used + row.meta_used} upstream=${row.upstream_used}`);
    await new Promise(resolve => setTimeout(resolve, 25));
  }
  if (!dayFlipped) assert.equal(row.terms_used + row.meta_used, admitted);
  else assert.ok(row.terms_used + row.meta_used >= 1 && row.terms_used + row.meta_used <= admitted);
  if (!minuteFlipped) assert.equal(row.upstream_used, admitted);
  else assert.ok(row.upstream_used >= 1 && row.upstream_used <= admitted);
  assert.equal(row.translation_used, 0);
    assert.equal(row.review_used, 0);
    assert.equal((await db.prepare('SELECT count(*) n FROM shared_pool').first()).n, 1);
    for (const r of results) {
      const body = r.body;
      for (const secret of ['SYNTHETIC_PRODUCT_TOKEN_61E8','api.wuwaterm-test.net','Authorization','Bearer ']) assert.equal(body.includes(secret), false);
      if (r.status === 200) assert.equal(JSON.parse(body).request_id, 'synthetic-correlation-1');
    }
    await db.prepare('UPDATE shared_pool SET second_key=0,minute_key=0,day_key=unixepoch()/86400,upstream_used=0,translation_minute_used=0,translation_used=30,character_used=12000').run();
    const denied = await mf.dispatchFetch('http://site.test/api/documents/translations', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ source: '今汐' }) });
    assert.equal(denied.status, 429);
    assert.equal((await denied.json()).reason, 'translation_pool_exhausted');
    const review = await mf.dispatchFetch('http://site.test/api/reviews', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ source: '今汐', target: 'Jinhsi', direction: 'en' }) });
    assert.equal(review.status, 200, await review.clone().text());
    assert.equal((await db.prepare('SELECT translation_used, review_used FROM shared_pool').first()).translation_used, 30);
    assert.equal((await db.prepare('SELECT review_used FROM shared_pool').first()).review_used, 1);
    const status = await mf.dispatchFetch('http://site.test/api/pool');
    const poolBody = await status.json();
    assert.equal(poolBody.translations.remaining, 0);
    assert.equal(poolBody.reviews.remaining, poolBody.reviews.limit - 1);
    await db.prepare('UPDATE shared_pool SET second_key=0,minute_key=0,day_key=unixepoch()/86400,upstream_used=0,review_used=60').run();
    const reviewDenied = await mf.dispatchFetch('http://site.test/api/reviews', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ source: '今汐', target: 'Jinhsi', direction: 'en' }) });
    assert.equal(reviewDenied.status, 429);
    assert.equal((await reviewDenied.json()).reason, 'reviews_pool_exhausted');
  } finally { await mf.dispose(); }
});

const sse = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
const DISCONNECT_WORKER = `
import { parseDocumentTranslationRequest, proxyDocumentTranslationRequest, runtimeEnvironment } from './lib/wuwaterm-proxy.js';

let settled = Promise.resolve();

export default {
  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === '/__settled') {
      await settled;
      return new Response('ok');
    }
    const env = await runtimeEnvironment();
    const fetchImpl = (targetUrl, init) => {
      const target = new URL(targetUrl);
      return fetch(new URL(target.pathname + url.search, env.TEST_CORE_ORIGIN), init);
    };
    const parsed = await parseDocumentTranslationRequest(request);
    if (!parsed.ok) return parsed.response;
    const response = await proxyDocumentTranslationRequest({ environment: env, input: parsed.input, fetchImpl, signal: request.signal });
    if (!response.body) return response;
    let markSettled;
    settled = new Promise(resolve => { markSettled = resolve; });
    const reader = response.body.getReader();
    let pendingRead = Promise.resolve();
    const body = new ReadableStream({
      async pull(controller) {
        const reading = reader.read();
        pendingRead = reading.catch(() => {});
        const { done, value } = await reading;
        if (done) { markSettled(); controller.close(); }
        else controller.enqueue(value);
      },
      async cancel(reason) {
        try { await reader.cancel(reason); await pendingRead; } finally { markSettled(); }
      },
    }, { highWaterMark: 0 });
    return new Response(body, { status: response.status, headers: response.headers });
  },
};
`;

function streamUntilAndDisconnect(url, body, stopOn, beforeDestroy, { pause = true } = {}) {
  return new Promise((resolve, reject) => {
    const target = new URL(url);
    const payload = JSON.stringify(body);
    let received = '';
    let done = false;
    let destroying = false;
    const finish = () => { if (!done) { done = true; resolve(received); } };
    const req = http.request({
      hostname: target.hostname, port: target.port, path: target.pathname + target.search, method: 'POST',
      headers: { 'content-type': 'application/json', 'content-length': Buffer.byteLength(payload) },
    }, res => {
      res.on('data', async chunk => {
        received += chunk.toString('utf8');
        if (!destroying && received.includes(stopOn)) {
          destroying = true;
          if (pause) res.pause();
          try { await beforeDestroy?.(); } catch (err) { req.destroy(); if (!done) { done = true; reject(err); } return; }
          req.once('close', finish);
          req.destroy();
        }
      });
      res.on('end', finish);
      res.on('close', finish);
      res.on('error', finish);
    });
    req.on('error', err => { if (!destroying && !done) { done = true; reject(err); } });
    req.write(payload);
    req.end();
  });
}

test('workerd + D1 multi-unit stream skips unseen unit 3 after disconnect and refunds full reservation before first draft', async () => {
  const source = `${'潮'.repeat(978)}\n\n${'汐'.repeat(911)}\n\n${'灯'.repeat(908)}`;
  const u1 = { start: 0, end: 980, core_start: 0, core_end: 978 };
  const u2 = { start: 980, end: 1893, core_start: 980, core_end: 1891 };
  const u3 = { start: 1893, end: 2801, core_start: 1893, core_end: 2801 };
  const start = sse('start', { request_id: 'req-1', direction: 'en', units: 3, remaining: 3 });
  const seg1 = sse('segment', { ...u1, text: 'Tide-1', kind: 'llm', dictionary_miss: false });
  const seg2 = sse('segment', { ...u2, text: 'Tide-2', kind: 'llm', dictionary_miss: false });
  const seg3 = sse('segment', { ...u3, text: 'Tide-3', kind: 'llm', dictionary_miss: false });

  let gate = Promise.resolve();
  let releaseGate = () => {};
  let upstreamDone = Promise.resolve();
  let markUpstreamDone = () => {};
  const arm = () => {
    gate = new Promise(resolve => { releaseGate = resolve; });
    upstreamDone = new Promise(resolve => { markUpstreamDone = resolve; });
  };

  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1');
    if (url.pathname.endsWith('/v1/capabilities')) {
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ api_version: 'v1', capabilities: ['document-translation-v1'], request_id: 'cap-1' }));
      return;
    }
    for await (const chunk of req) { void chunk; }
    const scenario = url.searchParams.get('scenario');
    res.writeHead(200, { 'content-type': 'text/event-stream; charset=utf-8' });
    let closed = false;
    res.on('close', () => { closed = true; markUpstreamDone(); });
    const write = frame => { if (!closed && !res.destroyed && !res.writableEnded) res.write(frame); };
    if (scenario === 'after-u2') {
      write(start + sse('unit', u1) + seg1 + sse('unit', u2) + seg2 + sse('unit', u3));
      await gate;
      if (!closed) {
        write(sse('draft', { start: u3.start, text: 'UNSEEN_D3' }) + seg3 + sse('complete', { status: 'done', usage: { model_calls: 3 } }));
        res.end();
      }
    } else if (scenario === 'before-d1') {
      write(start + sse('unit', u1));
      await gate;
      if (!closed) {
        write(sse('draft', { start: u1.start, text: 'UNSEEN_D1' }) + seg1 + sse('complete', { status: 'done', usage: { model_calls: 1 } }));
        res.end();
      }
    } else if (scenario === 'fast-next') {
      write(start + sse('unit', u1) + seg1 + sse('unit', u2) + sse('draft', { start: u2.start, text: 'UNSEEN_D2' }) + seg2 + sse('complete', { status: 'done', usage: { model_calls: 2 } }));
      res.end();
    }
    markUpstreamDone();
  });

  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const coreOrigin = `http://127.0.0.1:${server.address().port}`;
  const bindings = fixtureEnvironment(null);
  delete bindings.DB;
  bindings.WUWATERM_RUNTIME_MODE = 'public';
  bindings.TEST_CORE_ORIGIN = coreOrigin;

  const mf = new Miniflare(convertV4MiniflareOptions({
    workers: [{
      name: 'disconnect',
      modulesRoot: fileURLToPath(new URL('../', import.meta.url)),
      modules: [
        { type: 'ESModule', path: fileURLToPath(new URL('../__disconnect-worker.mjs', import.meta.url)), contents: DISCONNECT_WORKER },
        ...WORKER_LIB_MODULES.map(rel => ({ type: 'ESModule', path: fileURLToPath(new URL('../' + rel, import.meta.url)) })),
      ],
      compatibilityDate: '2026-08-27',
      compatibilityFlags: ['nodejs_compat'],
      d1Databases: { DB: 'shared-beta' },
      bindings,
    }],
    cf: false,
  }));

  try {
    const baseUrl = (await mf.ready).toString().replace(/\/$/u, '');
    const db = await mf.getD1Database('DB', 'disconnect');
    await db.prepare(readFileSync(new URL('../drizzle/0000_shared_pool.sql', import.meta.url), 'utf8')).run();
    await db.prepare(readFileSync(new URL('../drizzle/0001_review_used.sql', import.meta.url), 'utf8')).run();

    // 1. Client disconnects after seeing segment 2 (and unit 3 announcement), before unit 3's draft arrives.
    arm();
    const seenAfterU2 = await streamUntilAndDisconnect(
      `${baseUrl}/api/documents/translations?scenario=after-u2`,
      { source, to: 'en', max_units: 10 },
      '"core_start":1893',
    );
    assert.ok(seenAfterU2.includes('Tide-2'));
    assert.equal(seenAfterU2.includes('UNSEEN_D3'), false);
    releaseGate();
    await upstreamDone;
    assert.equal((await fetch(`${baseUrl}/__settled`)).status, 200);
    const afterU2Row = await db.prepare('SELECT character_used, translation_used FROM shared_pool WHERE id = 1').first();
    assert.equal(afterU2Row.character_used, 978 + 911);
    assert.equal(afterU2Row.translation_used, 1);

    // 2. Client disconnects before the first unit's draft appears; full 2,000-char admission reservation is refunded.
    await db.prepare('DELETE FROM shared_pool').run();
    arm();
    let reservedBeforeAbort = null;
    const seenBeforeD1 = await streamUntilAndDisconnect(
      `${baseUrl}/api/documents/translations?scenario=before-d1`,
      { source, to: 'en', max_units: 10 },
      '"core_end":978',
      async () => {
        reservedBeforeAbort = (await db.prepare('SELECT character_used FROM shared_pool WHERE id = 1').first())?.character_used;
      },
    );
    assert.equal(reservedBeforeAbort, 2000);
    assert.equal(seenBeforeD1.includes('UNSEEN_D1'), false);
    releaseGate();
    await upstreamDone;
    assert.equal((await fetch(`${baseUrl}/__settled`)).status, 200);
    const beforeD1Row = await db.prepare('SELECT character_used, translation_used FROM shared_pool WHERE id = 1').first();
    assert.equal(beforeD1Row.character_used, 0);
    assert.equal(beforeD1Row.translation_used, 1);

    // 3. Unit 2's draft follows segment 1 immediately while the client leaves ~160 ms later:
    // keepalives flow through the hold window and unit 2 is never leaked or charged.
    await db.prepare('DELETE FROM shared_pool').run();
    const seenFastNext = await streamUntilAndDisconnect(
      `${baseUrl}/api/documents/translations?scenario=fast-next`,
      { source, to: 'en', max_units: 10 },
      'Tide-1',
      () => new Promise(resolve => setTimeout(resolve, 160)),
      { pause: false },
    );
    assert.ok(seenFastNext.includes('Tide-1'));
    assert.equal(seenFastNext.includes('UNSEEN_D2'), false);
    const keepalivesAfterSeg1 = (seenFastNext.slice(seenFastNext.indexOf('Tide-1')).match(/: keepalive/gu) ?? []).length;
    assert.ok(keepalivesAfterSeg1 >= 2, `expected continuous keepalives during hold, got ${keepalivesAfterSeg1}`);
    assert.equal((await fetch(`${baseUrl}/__settled`)).status, 200);
    const fastNextRow = await db.prepare('SELECT character_used, translation_used FROM shared_pool WHERE id = 1').first();
    assert.equal(fastNextRow.character_used, 978);
    assert.equal(fastNextRow.translation_used, 1);
  } finally {
    await mf.dispose();
    server.closeAllConnections?.();
    await new Promise(resolve => server.close(resolve));
  }
});
