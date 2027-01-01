// Unit tests for Part 1: GET /api/dictionary proxy, capability gating, schema validation,
// quota charging (kind = 'meta'), sensitive value redaction, and bounded server-side TTL cache.
import assert from 'node:assert/strict';
import test from 'node:test';
import { GET as getDictionaryRoute } from '../app/api/dictionary/route.ts';
import { RuntimeStore } from '../lib/runtime-store.ts';
import { CAPABILITY_DICTIONARY_IDENTITY } from '../lib/semantic-review.js';
import { resolveTmAutoReuseBasisFromRuntime } from '../lib/tm-live-provenance.ts';
import { proxyCapabilitiesRequest, proxyDictionaryRequest } from '../lib/wuwaterm-proxy.js';
import { fixtureEnvironment } from './helpers/pool-fixture.mjs';
import { core, json, withPool, withRoutes } from './helpers/bff.mjs';

const REV = 'd9f5e4ae' + '0'.repeat(56);
const REV_2 = 'e'.repeat(64);
const validCoreDict = (over = {}) => ({
  revision: REV,
  schema_version: '2',
  source_commit: '9ddee819abcd',
  source_game_version: '3.7.0',
  term_count: 12097,
  request_id: 'req-dict-1',
  ...over,
});

function dictionary(reply) {
  return core([CAPABILITY_DICTIONARY_IDENTITY], path => {
    assert.equal(path, 'v1/dictionary');
    return reply();
  });
}

const projected = {
  revision: REV, schema_version: '2', source_commit: '9ddee819abcd', game_version: '3.7.0',
  term_count: 12097, request_id: 'req-dict-1',
};

for (const [status, ttl, body] of [
  [200, 60, validCoreDict()],
  [503, 10, { error: { code: 'internal', message: 'boom' }, request_id: 'req-err' }],
]) {
  test('dictionary caches ' + status + ' for ' + ttl + ' seconds without another charge', () => withPool(async (DB, environment) => {
    const up = dictionary(() => json(body, status));
    let clock = 1_700_000_000_000;
    for (const [elapsed, calls] of [[0, 1], [ttl - 1, 1], [2, 2]]) {
      clock += elapsed * 1000;
      DB.advance(elapsed);
      const res = await proxyDictionaryRequest({ environment, fetchImpl: up.fetchImpl, now: () => clock });
      assert.equal(res.status, status);
      if (status === 200) {
        assert.deepEqual(await res.json(), projected);
        assert.equal(DB.row().meta_used, calls);
        assert.equal(DB.row().review_used, 0);
        assert.equal(DB.row().translation_used, 0);
      } else {
        assert.equal((await res.json()).reason, 'upstream_unavailable');
      }
      assert.equal(up.count('v1/dictionary'), calls);
    }
  }));
}

test('dictionary rejects malformed or sensitive responses', async () => {
  for (const bad of [
    { revision: 'not-hex' }, { revision: 'A'.repeat(64) }, { term_count: -1 },
    { source_commit: fixtureEnvironment(null).WUWATERM_SITE_DEVICE_TOKEN },
  ]) {
    await withPool(async (_, environment) => {
      const up = dictionary(() => json(validCoreDict(bad)));
      const res = await proxyDictionaryRequest({ environment, fetchImpl: up.fetchImpl });
      assert.equal(up.count('v1/dictionary'), 1);
      assert.equal(res.status, 502);
      assert.equal((await res.json()).reason, 'upstream_schema_mismatch');
    });
  }
});

function runtimeProxy(environment, fetchImpl, now) {
  const paths = [];
  const runtime = new RuntimeStore({
    pool: false, now,
    fetch: async path => {
      paths.push(path);
      const url = new URL(path, 'http://127.0.0.1');
      if (url.pathname === '/api/capabilities') return proxyCapabilitiesRequest({ environment, fetchImpl });
      assert.equal(url.pathname, '/api/dictionary');
      return proxyDictionaryRequest({ environment, fetchImpl, now, forceRefresh: url.searchParams.get('refresh') === '1' });
    },
  });
  return { paths, runtime };
}

test('TM reuse refreshes a cached identity after 15s and updates normal display reads', () => withPool(async (DB, environment) => {
  let clock = 1_700_000_000_000;
  let active = validCoreDict();
  const up = dictionary(() => json(active));
  const now = () => clock;
  const { paths, runtime } = runtimeProxy(environment, up.fetchImpl, now);
  const read = async (revision, count) => {
    const response = await proxyDictionaryRequest({ environment, fetchImpl: up.fetchImpl, now });
    assert.equal(response.status, 200);
    assert.equal((await response.json()).revision, revision);
    assert.equal(up.count('v1/dictionary'), count);
  };
  await read(REV, 1);
  clock += 15_000;
  DB.advance(15);
  active = validCoreDict({ revision: REV_2, source_game_version: '3.8.0', request_id: 'req-dict-2' });
  await read(REV, 1);
  await runtime.loadDictionary();
  assert.equal(runtime.getSnapshot().dictionary.data.revision, REV);
  assert.equal(up.count('v1/dictionary'), 1);
  const basis = await resolveTmAutoReuseBasisFromRuntime(runtime, null, { now: clock });
  assert.deepEqual(paths, ['/api/capabilities', '/api/dictionary', '/api/dictionary?refresh=1']);
  assert.deepEqual(basis, { currentTermsDbRevision: REV_2, currentGameVersion: '3.8.0' });
  assert.equal(up.count('v1/dictionary'), 2);
  await read(REV_2, 2);
}));

test('only explicit refresh bypasses the dictionary route cache, even with Cache-Control: no-cache', async () => {
  let active = validCoreDict();
  const up = dictionary(() => json(active));
  await withRoutes(up.fetchImpl, async DB => {
    const read = async (refresh = false) => {
      const url = 'http://127.0.0.1/api/dictionary' + (refresh ? '?refresh=1' : '');
      const res = await getDictionaryRoute(new Request(url, refresh ? {} : { headers: { 'cache-control': 'no-cache' } }));
      assert.equal(res.status, 200);
      assert.equal((await res.json()).revision, refresh ? REV_2 : REV);
      assert.equal(up.count('v1/dictionary'), refresh ? 2 : 1);
    };
    await read();
    active = validCoreDict({ revision: REV_2, request_id: 'req-route-2' });
    await read();
    DB.advance(5);
    await read();
    await read(true);
  });
});

function pausedDictionary() {
  const entered = Promise.withResolvers();
  const gate = Promise.withResolvers();
  const up = dictionary(async () => {
    entered.resolve();
    await gate.promise;
    return json(validCoreDict({ revision: REV_2, source_game_version: '3.8.0', request_id: 'req-pool' }));
  });
  return { ...up, started: entered.promise, release: gate.resolve };
}

test('a denied refresh cannot prevent the admitted refresh from filling the cache', () => withPool(async (_, environment) => {
  const up = pausedDictionary();
  const ask = forceRefresh => proxyDictionaryRequest({ environment, fetchImpl: up.fetchImpl, forceRefresh });
  const pending = ask(true);
  await up.started;
  const denied = await ask(true);
  assert.equal(denied.status, 429);
  assert.equal((await denied.json()).reason, 'shared_pool_busy');
  assert.equal(up.count('v1/dictionary'), 1);
  up.release();
  const admitted = await pending;
  assert.equal(admitted.status, 200);
  assert.equal((await admitted.json()).revision, REV_2);
  const cached = await ask(false);
  assert.equal(cached.status, 200);
  assert.equal((await cached.json()).revision, REV_2);
  assert.equal(up.count('v1/dictionary'), 1);
}));

test('concurrent force-refresh RuntimeStore calls coalesce before hitting 1/s shared_pool', () => withPool(async (_, environment) => {
  const up = pausedDictionary();
  const clock = 1_700_000_000_000;
  const { runtime, paths } = runtimeProxy(environment, up.fetchImpl, () => clock);
  await runtime.capabilities(true);

  // Trigger two concurrent forced refreshes (e.g. batch auto-reuse + manual forced refresh) in the same second.
  const pBasis = resolveTmAutoReuseBasisFromRuntime(runtime, null, { now: clock });
  const pManual = runtime.loadDictionary(true);
  await up.started;
  assert.deepEqual(paths, ['/api/capabilities', '/api/dictionary?refresh=1']);
  assert.equal(up.count('v1/dictionary'), 1);

  up.release();
  const [basis] = await Promise.all([pBasis, pManual]);
  assert.equal(up.count('v1/dictionary'), 1);
  assert.equal(paths.length, 2);
  assert.deepEqual(basis, { currentTermsDbRevision: REV_2, currentGameVersion: '3.8.0' });
  assert.deepEqual(runtime.getSnapshot().dictionary, {
    kind: 'success',
    data: { ...projected, revision: REV_2, game_version: '3.8.0', request_id: 'req-pool' },
    fetchedAt: clock,
  });
}));
