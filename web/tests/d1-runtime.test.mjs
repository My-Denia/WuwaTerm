import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { Miniflare, convertV4MiniflareOptions } from 'miniflare';
import { readFileSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { fixtureEnvironment } from './helpers/pool-fixture.mjs';
import { WORKER_LIB_MODULES, runtimeWorkerModules } from './helpers/runtime-worker-modules.mjs';

const migrate = async db => {
  const files = new URL('../drizzle/', import.meta.url);
  for (const name of readdirSync(files).filter(n => n.endsWith('.sql')).sort()) await db.prepare(readFileSync(new URL(name, files), 'utf8')).run();
};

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

test('migrated D1 admits mixed traffic, keeps review off the translation counter, and exhausts reviews independently', async () => {
  const bindings = fixtureEnvironment(null);
  delete bindings.DB;
  const workerOptions = { modulesRoot: fileURLToPath(new URL('../', import.meta.url)), modules: runtimeWorkerModules(), compatibilityDate: '2026-08-27', compatibilityFlags: ['nodejs_compat'], d1Databases: { DB: 'shared-beta' }, bindings };
  const mf = new Miniflare(convertV4MiniflareOptions({ workers: [{ ...workerOptions, name: 'first' }, { ...workerOptions, name: 'second' }], cf: false }));
  try {
    const db = await mf.getD1Database('DB', 'first');
    await migrate(db);
    const table = await db.prepare('PRAGMA table_info(shared_pool)').all();
    assert.deepEqual(table.results.map(r => r.name), ['id','second_key','minute_key','day_key','upstream_used','translation_minute_used','terms_used','translation_used','character_used','meta_used','review_used','receipts','resends_used']);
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
const DOCUMENT_WORKER = `
import { parseDocumentTranslationRequest, proxyDocumentTranslationRequest, runtimeEnvironment } from './lib/wuwaterm-proxy.js';

export default {
  async fetch(request) {
    const { search } = new URL(request.url);
    const environment = await runtimeEnvironment();
    const parsed = await parseDocumentTranslationRequest(request);
    if (!parsed.ok) return parsed.response;
    const fetchImpl = (upstream, init) => fetch(new URL(new URL(upstream).pathname + search, environment.TEST_CORE_ORIGIN), init);
    return proxyDocumentTranslationRequest({ environment, input: parsed.input, run: parsed.run, fetchImpl, signal: request.signal });
  },
};
`;

test('workerd + D1 stop Core when the client leaves, charge only what was finished, and another instance sends that again for free', { timeout: 60_000 }, async () => {
  const source = `${'潮'.repeat(978)}\n\n${'汐'.repeat(911)}\n\n${'灯'.repeat(908)}`;
  const units = [
    { start: 0, end: 980, core_start: 0, core_end: 978 },
    { start: 980, end: 1893, core_start: 980, core_end: 1891 },
    { start: 1893, end: 2801, core_start: 1893, core_end: 2801 },
  ];
  const segment = (unit, i) => sse('segment', { ...unit, text: `Tide-${i + 1}`, kind: 'llm', dictionary_miss: false });
  let coreStopped;
  const server = http.createServer(async (req, res) => {
    if (req.url.includes('/v1/capabilities')) {
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ api_version: 'v1', capabilities: ['document-translation-v1'], request_id: 'cap-1' }));
      return;
    }
    req.resume();
    res.writeHead(200, { 'content-type': 'text/event-stream; charset=utf-8' });
    res.write(sse('start', { request_id: 'req-1', direction: 'en', units: 3, remaining: 3 }));
    for (const [i, unit] of units.entries()) {
      res.write(sse('unit', unit));
      if (i === 2 && req.url.includes('drafts-until-closed')) {
        coreStopped = new Promise(resolve => {
          const beat = setInterval(() => res.write(sse('draft', { start: unit.start, text: 'Tide' })), 50);
          res.on('close', () => { clearInterval(beat); resolve(); });
        });
        return;
      }
      res.write(segment(unit, i));
    }
    res.end(sse('complete', { status: 'done', usage: { model_calls: 3 } }));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const bindings = { ...fixtureEnvironment(null), TEST_CORE_ORIGIN: `http://127.0.0.1:${server.address().port}` };
  delete bindings.DB;
  const mf = new Miniflare(convertV4MiniflareOptions({
    workers: ['documents', 'restarted'].map(name => ({
      name,
      modulesRoot: fileURLToPath(new URL('../', import.meta.url)),
      modules: [
        { type: 'ESModule', path: fileURLToPath(new URL('../__document-worker.mjs', import.meta.url)), contents: DOCUMENT_WORKER },
        ...WORKER_LIB_MODULES.map(rel => ({ type: 'ESModule', path: fileURLToPath(new URL('../' + rel, import.meta.url)) })),
      ],
      compatibilityDate: '2026-08-27',
      compatibilityFlags: ['nodejs_compat'],
      d1Databases: { DB: 'shared-beta' },
      bindings,
    })),
    cf: false,
  }));
  try {
    const base = await mf.ready;
    const db = await mf.getD1Database('DB', 'documents');
    await migrate(db);
    const used = async () => db.prepare('SELECT character_used, translation_used FROM shared_pool').first();
    const ask = (scenario, signal, send = fetch) => send(new URL(`/api/documents/translations?${scenario}`, base), {
      method: 'POST', headers: { 'content-type': 'application/json', 'x-wuwaterm-translation-run': 'test-translation-1' },
      body: JSON.stringify({ source, to: 'en', max_units: 10, include_drafts: true }), signal,
    });

    const page = new AbortController();
    let seen = '';
    await assert.rejects(async () => {
      for await (const chunk of (await ask('drafts-until-closed', page.signal)).body.pipeThrough(new TextDecoderStream())) {
        seen += chunk;
        if (seen.includes('event: draft')) page.abort();
      }
    }, { name: 'AbortError' });
    assert.match(seen, /Tide-2/u);
    await coreStopped;
    assert.deepEqual({ ...await used() }, { character_used: 978 + 911, translation_used: 1 });

    // The whole document again, from an instance that has not seen it: only the third unit, which was never finished, is charged.
    await db.prepare('UPDATE shared_pool SET second_key = 0, minute_key = 0').run();
    const restarted = await mf.getWorker('restarted');
    assert.match(await (await ask('whole', undefined, restarted.fetch.bind(restarted))).text(), /Tide-1[\s\S]*Tide-2[\s\S]*Tide-3[\s\S]*event: complete/u);
    assert.deepEqual({ ...await used() }, { character_used: 978 + 911 + 908, translation_used: 2 });
  } finally {
    await mf.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});
