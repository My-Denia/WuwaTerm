import assert from 'node:assert/strict';
import test from 'node:test';
import {
  CAPABILITY_LOCALIZED_TERMS,
  CAPABILITY_LOCALIZED_TERMS_CANDIDATES,
  LOCALIZED_MATCH_KINDS,
  LOCALIZED_SOURCE_LANGS,
  filterExactLocalizedMatches,
  localizedTermPair,
  validLocalizedTermCandidatesBody,
  validLocalizedTermsBody,
} from '../lib/localized-terms.js';
import {
  CAPABILITY_DICTIONARY_IDENTITY,
  KNOWN_CAPABILITIES,
  projectCapabilities,
} from '../lib/semantic-review.js';
import {
  parseLocalizedTermsRequest,
  proxyCapabilitiesRequest,
  proxyDictionaryRequest,
  proxyLocalizedTermsRequest,
  proxyTermsRequest,
} from '../lib/wuwaterm-proxy.js';
import {
  hasUnsavedTermbaseDraft,
  shouldConfirmTermbaseDraftSeed,
} from '../lib/termbase.ts';

import { createPool, fixtureEnvironment } from './helpers/pool-fixture.mjs';

test('termbase draft-seed guard protects unsaved edits and active entry editing without blocking blank forms', () => {
  const blank = { source: '', target: '', direction: null, kind: 'community_term', note: '' };
  const seedA = { source: '黑海岸新词', target: '', direction: 'en', kind: 'community_term', note: '' };
  const seedB = { source: '另一个词', target: '', direction: 'en', kind: 'community_term', note: '' };

  assert.equal(hasUnsavedTermbaseDraft(blank, null), false);
  assert.equal(shouldConfirmTermbaseDraftSeed(blank, null, seedA, 'en'), false);

  // Unsaved target or note or different source requires confirmation.
  const withTarget = { ...blank, source: '黑海岸新词', target: 'Black Shores New Term', direction: 'en' };
  assert.equal(hasUnsavedTermbaseDraft(withTarget, null), true);
  assert.equal(shouldConfirmTermbaseDraftSeed(withTarget, null, seedB, 'en'), true);
  assert.equal(shouldConfirmTermbaseDraftSeed({ ...blank, note: 'draft note' }, null, seedA, 'en'), true);

  // Identical unedited seed does not prompt redundantly, while any different seed does.
  const sameAsSeedA = { source: '黑海岸新词', target: '', direction: 'en', kind: 'community_term', note: '' };
  assert.equal(shouldConfirmTermbaseDraftSeed(sameAsSeedA, null, seedA, 'en'), false);
  assert.equal(shouldConfirmTermbaseDraftSeed(sameAsSeedA, null, seedB, 'en'), true);

  // Active editing of an existing entry always requires confirmation even if fields match.
  assert.equal(hasUnsavedTermbaseDraft(blank, 't1'), true);
  assert.equal(shouldConfirmTermbaseDraftSeed(sameAsSeedA, 't1', seedA, 'en'), true);
});

const json = (body, status = 200) => new Response(JSON.stringify(body), {
  status,
  headers: { 'content-type': 'application/json' },
});

function resetSecondGate(DB) {
  DB.prepare('UPDATE shared_pool SET second_key = second_key - 5 WHERE id = 1').first();
}

test('capabilities projection preserves localized-terms-v1 and localized-terms-candidates-v1 and drops unknown names', async () => {
  assert.ok(KNOWN_CAPABILITIES.includes(CAPABILITY_LOCALIZED_TERMS));
  assert.ok(KNOWN_CAPABILITIES.includes(CAPABILITY_LOCALIZED_TERMS_CANDIDATES));
  assert.deepEqual(
    projectCapabilities({
      capabilities: [CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES, 'future-cap-v9'],
      request_id: 'req-cap',
    }),
    {
      capabilities: [CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES],
      request_id: 'req-cap',
    },
  );
  const DB = createPool();
  try {
    const env = fixtureEnvironment(DB);
    const res = await proxyCapabilitiesRequest({
      environment: env,
      fetchImpl: async (url) => {
        assert.equal(url.pathname, '/wuwaterm-api/v1/capabilities');
        return json({
          api_version: 'v1',
          capabilities: [CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES, 'unknown-v1'],
          request_id: 'req-c1',
        });
      },
    });
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), {
      capabilities: [CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES],
      request_id: 'req-c1',
    });
  } finally {
    DB.close();
  }
});

test('parseLocalizedTermsRequest validates q, source_lang enum, and limit 1..5 strictly', async () => {
  for (const lang of LOCALIZED_SOURCE_LANGS) {
    const parsed = parseLocalizedTermsRequest(
      new Request(`https://site.test/api/terms/localized?q=${encodeURIComponent('今汐')}&source_lang=${lang}`),
    );
    assert.deepEqual(parsed, { ok: true, query: '今汐', sourceLang: lang });
  }
  assert.deepEqual(
    parseLocalizedTermsRequest(new Request('https://site.test/api/terms/localized?q=%20%E4%BB%8A%E6%B1%90%20&source_lang=ja&limit=3')),
    { ok: true, query: ' 今汐 ', sourceLang: 'ja', limit: 3 },
  );
  assert.deepEqual(
    parseLocalizedTermsRequest(new Request('https://site.test/api/terms/localized?q=%E9%9F%B3&source_lang=ja&match=exact')),
    { ok: true, query: '音', sourceLang: 'ja', match: 'exact' },
  );
  assert.deepEqual(
    parseLocalizedTermsRequest(new Request('https://site.test/api/terms/localized?q=%E9%9F%B3&source_lang=ja&limit=5&match=candidates')),
    { ok: true, query: '音', sourceLang: 'ja', limit: 5, match: 'candidates' },
  );
  // 200 Unicode scalars (astral emoji) allowed; 201 rejected.
  assert.equal(
    parseLocalizedTermsRequest(new Request(`https://site.test/api/terms/localized?q=${encodeURIComponent('😀'.repeat(200))}&source_lang=ko`)).ok,
    true,
  );
  assert.equal(
    parseLocalizedTermsRequest(new Request(`https://site.test/api/terms/localized?q=${encodeURIComponent('😀'.repeat(201))}&source_lang=ko`)).ok,
    false,
  );

  for (const badUrl of [
    'https://site.test/api/terms/localized?source_lang=ja',
    'https://site.test/api/terms/localized?q=&source_lang=ja',
    'https://site.test/api/terms/localized?q=%20%20&source_lang=ja',
    'https://site.test/api/terms/localized?q=Jinhsi',
    'https://site.test/api/terms/localized?q=Jinhsi&source_lang=fr',
    'https://site.test/api/terms/localized?q=Jinhsi&source_lang=JA',
    'https://site.test/api/terms/localized?q=Jinhsi&source_lang=zh&source_lang=ja',
    'https://site.test/api/terms/localized?q=a&q=b&source_lang=ja',
    'https://site.test/api/terms/localized?q=Jinhsi&source_lang=ja&limit=0',
    'https://site.test/api/terms/localized?q=Jinhsi&source_lang=ja&limit=6',
    'https://site.test/api/terms/localized?q=Jinhsi&source_lang=ja&limit=1.5',
    'https://site.test/api/terms/localized?q=Jinhsi&source_lang=ja&limit=abc',
    'https://site.test/api/terms/localized?q=Jinhsi&source_lang=ja&limit=',
    'https://site.test/api/terms/localized?q=Jinhsi&source_lang=ja&limit=1&limit=2',
    'https://site.test/api/terms/localized?q=Jinhsi&source_lang=ja&match=fuzzy',
    'https://site.test/api/terms/localized?q=Jinhsi&source_lang=ja&match=EXACT',
    'https://site.test/api/terms/localized?q=Jinhsi&source_lang=ja&match=',
    'https://site.test/api/terms/localized?q=Jinhsi&source_lang=ja&match=exact&match=candidates',
  ]) {
    const res = parseLocalizedTermsRequest(new Request(badUrl));
    assert.equal(res.ok, false, badUrl);
    assert.equal(res.response.status, 400, badUrl);
    assert.deepEqual(await res.response.json(), { status: 'unavailable', reason: 'site_invalid_request' });
  }
});

test('proxyLocalizedTermsRequest forwards explicit source_lang, preserves null surfaces and homonym order, and works with translation disabled', async () => {
  const DB = createPool();
  try {
    const env = { ...fixtureEnvironment(DB), WUWATERM_TRANSLATION_ENABLED: 'false' };
    const seen = [];
    const matches = [
      { zh: '今汐', en: 'Jinhsi', ja: '今汐', ko: '금희', category: 'resonator' },
      { zh: '今汐（测试衍生）', en: 'Jinhsi (Derived)', ja: '今汐', ko: null, category: 'item' },
    ];
    const fetchImpl = async (url, init) => {
      const path = url.pathname.replace('/wuwaterm-api/', '');
      seen.push({ path, search: url.search, method: init.method });
      if (path === 'v1/capabilities') {
        return json({ api_version: 'v1', capabilities: [CAPABILITY_LOCALIZED_TERMS], request_id: 'req-caps' });
      }
      if (path === 'v1/terms/localized') {
        assert.equal(url.searchParams.get('q'), '今汐');
        assert.equal(url.searchParams.get('source_lang'), 'ja');
        assert.equal(url.searchParams.get('limit'), '2');
        return json({
          query: '今汐',
          source_lang: 'ja',
          matches,
          request_id: 'req-loc-1',
        });
      }
      throw new Error(`unexpected path: ${path}`);
    };

    const res = await proxyLocalizedTermsRequest({
      environment: env,
      query: ' 今汐 ',
      sourceLang: 'ja',
      limit: 2,
      fetchImpl,
    });
    assert.equal(res.status, 200);
    assert.equal(res.headers.get('cache-control'), 'no-store');
    assert.equal(res.headers.get('x-robots-tag'), 'noindex, nofollow, noarchive');
    assert.deepEqual(await res.json(), {
      query: '今汐',
      source_lang: 'ja',
      matches,
      request_id: 'req-loc-1',
    });
    assert.equal(seen.length, 2);
    assert.equal(seen[1].path, 'v1/terms/localized');
    assert.equal(seen[1].method, 'GET');
    assert.equal(DB.row().terms_used, 1);
    assert.equal(DB.row().translation_used, 0);
  } finally {
    DB.close();
  }
});

test('proxyLocalizedTermsRequest returns 503 localized_terms_unavailable without hitting Core or debiting quota when capability is absent', async () => {
  const DB = createPool();
  try {
    const env = fixtureEnvironment(DB);
    let localizedCalls = 0;
    const fetchImpl = async (url) => {
      const path = url.pathname.replace('/wuwaterm-api/', '');
      if (path === 'v1/capabilities') {
        return json({ api_version: 'v1', capabilities: ['translation-context-v1'], request_id: 'req-caps-off' });
      }
      if (path === 'v1/terms/localized') {
        localizedCalls += 1;
      }
      throw new Error(`unexpected path: ${path}`);
    };

    const res = await proxyLocalizedTermsRequest({
      environment: env,
      query: '금희',
      sourceLang: 'ko',
      fetchImpl,
    });
    assert.equal(res.status, 503);
    assert.deepEqual(await res.json(), { status: 'unavailable', reason: 'localized_terms_unavailable' });
    assert.equal(localizedCalls, 0);
    assert.equal(DB.row(), undefined);
  } finally {
    DB.close();
  }
});

test('proxyLocalizedTermsRequest passes through 503 localized_terms_unavailable with request_id on post-cache degradation', async () => {
  const DB = createPool();
  try {
    const env = fixtureEnvironment(DB);
    const fetchImpl = async (url) => {
      const path = url.pathname.replace('/wuwaterm-api/', '');
      if (path === 'v1/capabilities') {
        return json({ api_version: 'v1', capabilities: [CAPABILITY_LOCALIZED_TERMS], request_id: 'req-caps' });
      }
      if (path === 'v1/terms/localized') {
        return json({
          error: { code: 'localized_terms_unavailable', message: 'schema 2 database' },
          request_id: 'req-loc-503',
        }, 503);
      }
      throw new Error(`unexpected path: ${path}`);
    };

    const res = await proxyLocalizedTermsRequest({
      environment: env,
      query: '금희',
      sourceLang: 'ko',
      fetchImpl,
    });
    assert.equal(res.status, 503);
    assert.deepEqual(await res.json(), {
      status: 'unavailable',
      reason: 'localized_terms_unavailable',
      request_id: 'req-loc-503',
    });
  } finally {
    DB.close();
  }
});

test('proxyLocalizedTermsRequest rejects malformed upstream bodies and never shares termsCache with proxyTermsRequest', async () => {
  const DB = createPool();
  try {
    const env = fixtureEnvironment(DB);
    let clock = 1_700_000_000_000;
    let bilingualCalls = 0;
    let localizedCalls = 0;
    let koSurface = '금희';

    const fetchImpl = async (url) => {
      const path = url.pathname.replace('/wuwaterm-api/', '');
      if (path === 'v1/capabilities') {
        return json({
          api_version: 'v1',
          capabilities: [CAPABILITY_DICTIONARY_IDENTITY, CAPABILITY_LOCALIZED_TERMS],
          request_id: 'req-caps',
        });
      }
      if (path === 'v1/dictionary') {
        return json({
          revision: 'a'.repeat(64),
          schema_version: '3',
          source_commit: 'commit-1',
          source_game_version: '3.8.0',
          term_count: 100,
          request_id: 'req-dict',
        });
      }
      if (path === 'v1/terms') {
        bilingualCalls += 1;
        return json({
          query: '今汐',
          matches: [{ zh: '今汐', en: 'Jinhsi', category: 'resonator', score: 100, reason: 'exact' }],
          request_id: `req-bi-${bilingualCalls}`,
        });
      }
      if (path === 'v1/terms/localized') {
        localizedCalls += 1;
        const lang = url.searchParams.get('source_lang');
        return json({
          query: '今汐',
          source_lang: lang,
          matches: [{ zh: '今汐', en: 'Jinhsi', ja: '今汐', ko: koSurface, category: 'resonator' }],
          request_id: `req-loc-${localizedCalls}`,
        });
      }
      throw new Error(`unexpected path: ${path}`);
    };

    // Prime dictionary revision and bilingual termsCache for '今汐'.
    assert.equal((await proxyDictionaryRequest({ environment: env, fetchImpl, now: () => clock })).status, 200);
    resetSecondGate(DB);
    const bi1 = await proxyTermsRequest({ environment: env, query: '今汐', fetchImpl, now: () => clock });
    assert.equal(bi1.status, 200);
    assert.equal((await bi1.json()).request_id, 'req-bi-1');
    assert.equal(bilingualCalls, 1);

    // Localized lookup for the exact same query in zh and ja must NOT hit bilingual termsCache.
    resetSecondGate(DB);
    const locZh = await proxyLocalizedTermsRequest({ environment: env, query: '今汐', sourceLang: 'zh', fetchImpl, now: () => clock });
    assert.equal(locZh.status, 200);
    assert.equal((await locZh.json()).request_id, 'req-loc-1');

    resetSecondGate(DB);
    const locJa = await proxyLocalizedTermsRequest({ environment: env, query: '今汐', sourceLang: 'ja', fetchImpl, now: () => clock });
    assert.equal(locJa.status, 200);
    assert.equal((await locJa.json()).request_id, 'req-loc-2');

    // Even when terms_db_revision stays unchanged, a localized surface update is observed immediately.
    koSurface = '금희-신규';
    resetSecondGate(DB);
    const locJa2 = await proxyLocalizedTermsRequest({ environment: env, query: '今汐', sourceLang: 'ja', fetchImpl, now: () => clock });
    assert.equal(locJa2.status, 200);
    const locJa2Body = await locJa2.json();
    assert.equal(locJa2Body.request_id, 'req-loc-3');
    assert.equal(locJa2Body.matches[0].ko, '금희-신규');
    assert.equal(localizedCalls, 3);

    // Original bilingual /v1/terms cache still serves its cached entry without hitting upstream again.
    clock += 10_000;
    const bi2 = await proxyTermsRequest({ environment: env, query: '今汐', fetchImpl, now: () => clock });
    assert.equal(bi2.status, 200);
    assert.equal((await bi2.json()).request_id, 'req-bi-1');
    assert.equal(bilingualCalls, 1);

    // Strict response validator rejects mismatched echoed query, >200-scalar query,
    // missing queried-language surface, empty-string ja, mismatched source_lang, over-limit matches, and extra keys.
    assert.equal(validLocalizedTermsBody({
      query: '音骸', source_lang: 'ja', matches: [], request_id: 'r',
    }, { query: '今汐', sourceLang: 'ja', limit: 5 }), false);
    assert.equal(validLocalizedTermsBody({
      query: 'あ'.repeat(201), source_lang: 'ja', matches: [], request_id: 'r',
    }, { sourceLang: 'ja', limit: 5 }), false);
    assert.equal(validLocalizedTermsBody({
      query: ' 今汐 ', source_lang: 'ja', matches: [], request_id: 'r',
    }, { sourceLang: 'ja', limit: 5 }), false);
    assert.equal(validLocalizedTermsBody({
      query: '今汐', source_lang: 'ja', matches: [{ zh: '今汐', en: 'Jinhsi', ja: null, ko: '금희', category: 'resonator' }], request_id: 'r',
    }, { query: '今汐', sourceLang: 'ja', limit: 5 }), false);
    assert.equal(validLocalizedTermsBody({
      query: '금희', source_lang: 'ko', matches: [{ zh: '今汐', en: 'Jinhsi', ja: '今汐', ko: null, category: 'resonator' }], request_id: 'r',
    }, { query: '금희', sourceLang: 'ko', limit: 5 }), false);
    // Searching by zh legitimately allows both ja and ko to be null (unlocalized derived rows).
    assert.equal(validLocalizedTermsBody({
      query: '今汐', source_lang: 'zh', matches: [{ zh: '今汐', en: 'Jinhsi', ja: null, ko: null, category: 'item' }], request_id: 'r',
    }, { query: '今汐', sourceLang: 'zh', limit: 5 }), true);
    assert.equal(validLocalizedTermsBody({
      query: '今汐', source_lang: 'ja', matches: [{ zh: '今汐', en: 'Jinhsi', ja: '', ko: null, category: 'resonator' }], request_id: 'r',
    }, { query: '今汐', sourceLang: 'ja', limit: 5 }), false);
    assert.equal(validLocalizedTermsBody({
      query: '今汐', source_lang: 'zh', matches: [], request_id: 'r',
    }, { query: '今汐', sourceLang: 'ja', limit: 5 }), false);
    assert.equal(validLocalizedTermsBody({
      query: '今汐',
      source_lang: 'ja',
      matches: [
        { zh: '今汐', en: 'Jinhsi', ja: '今汐', ko: '금희', category: 'resonator' },
        { zh: '声骸', en: 'Echo', ja: '音骸', ko: '에코', category: 'item' },
      ],
      request_id: 'r',
    }, { query: '今汐', sourceLang: 'ja', limit: 1 }), false);
    assert.equal(validLocalizedTermsBody({
      query: '今汐', source_lang: 'ja', matches: [], request_id: 'r', extra: 1,
    }, { query: '今汐', sourceLang: 'ja', limit: 5 }), false);
  } finally {
    DB.close();
  }
});

test('proxyLocalizedTermsRequest returns 502 upstream_schema_mismatch on wrong query echo or null queried-language surface', async () => {
  const DB = createPool();
  try {
    const env = fixtureEnvironment(DB);
    let replyBody;
    const fetchImpl = async (url) => {
      const path = url.pathname.replace('/wuwaterm-api/', '');
      if (path === 'v1/capabilities') {
        return json({ api_version: 'v1', capabilities: [CAPABILITY_LOCALIZED_TERMS], request_id: 'req-caps' });
      }
      if (path === 'v1/terms/localized') {
        return json(replyBody);
      }
      throw new Error(`unexpected path: ${path}`);
    };

    replyBody = { query: '音骸', source_lang: 'ja', matches: [], request_id: 'req-mismatch-q' };
    const badQuery = await proxyLocalizedTermsRequest({ environment: env, query: '今汐', sourceLang: 'ja', fetchImpl });
    assert.equal(badQuery.status, 502);
    assert.deepEqual(await badQuery.json(), { status: 'unavailable', reason: 'upstream_schema_mismatch' });

    resetSecondGate(DB);
    replyBody = {
      query: '今汐',
      source_lang: 'ja',
      matches: [{ zh: '今汐', en: 'Jinhsi', ja: null, ko: '금희', category: 'resonator' }],
      request_id: 'req-null-ja',
    };
    const badNull = await proxyLocalizedTermsRequest({ environment: env, query: '今汐', sourceLang: 'ja', fetchImpl });
    assert.equal(badNull.status, 502);
    assert.deepEqual(await badNull.json(), { status: 'unavailable', reason: 'upstream_schema_mismatch' });
  } finally {
    DB.close();
  }
});

test('proxyLocalizedTermsRequest forwards match=candidates only when Core advertises localized-terms-candidates-v1 and falls back to exact on older Core', async () => {
  const DB = createPool();
  try {
    const env = fixtureEnvironment(DB);
    let capabilities = [CAPABILITY_LOCALIZED_TERMS];
    const upstreamCalls = [];
    const fetchImpl = async (url) => {
      const path = url.pathname.replace('/wuwaterm-api/', '');
      if (path === 'v1/capabilities') {
        return json({ api_version: 'v1', capabilities, request_id: 'req-caps' });
      }
      if (path === 'v1/terms/localized') {
        const matchParam = url.searchParams.get('match');
        upstreamCalls.push({ q: url.searchParams.get('q'), lang: url.searchParams.get('source_lang'), match: matchParam });
        if (matchParam === 'candidates') {
          return json({
            query: url.searchParams.get('q'),
            source_lang: url.searchParams.get('source_lang'),
            matches: [
              { zh: '声骸', en: 'Echo', ja: '音骸', ko: '에코', category: 'item', match_kind: 'exact' },
              { zh: '声骸共鸣', en: 'Echo Resonance', ja: '音骸共鳴', ko: null, category: 'mechanic', match_kind: 'prefix' },
              { zh: '共鸣音骸', en: 'Resonating Echo', ja: '共鳴音骸', ko: '공명 에코', category: 'item', match_kind: 'contains' },
            ],
            request_id: `req-cand-${upstreamCalls.length}`,
          });
        }
        return json({
          query: url.searchParams.get('q'),
          source_lang: url.searchParams.get('source_lang'),
          matches: [
            { zh: '声骸', en: 'Echo', ja: '音骸', ko: '에코', category: 'item' },
          ],
          request_id: `req-exact-${upstreamCalls.length}`,
        });
      }
      throw new Error(`unexpected path: ${path}`);
    };

    // Older Core with only localized-terms-v1: client asks for candidates, BFF falls back to exact (never sends match=candidates).
    let clock = 1_700_000_000_000;
    const fallbackRes = await proxyLocalizedTermsRequest({
      environment: env,
      query: '音骸',
      sourceLang: 'ja',
      match: 'candidates',
      fetchImpl,
      now: () => clock,
    });
    assert.equal(fallbackRes.status, 200);
    assert.deepEqual(upstreamCalls[0], { q: '音骸', lang: 'ja', match: null });
    assert.deepEqual(await fallbackRes.json(), {
      query: '音骸',
      source_lang: 'ja',
      matches: [{ zh: '声骸', en: 'Echo', ja: '音骸', ko: '에코', category: 'item' }],
      request_id: 'req-exact-1',
    });

    // Advance past capability cache TTL (300s) and advertise localized-terms-candidates-v1.
    clock += 301_000;
    capabilities = [CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES];
    resetSecondGate(DB);
    const candRes1 = await proxyLocalizedTermsRequest({
      environment: env,
      query: '音骸',
      sourceLang: 'ja',
      match: 'candidates',
      fetchImpl,
      now: () => clock,
    });
    assert.equal(candRes1.status, 200);
    assert.deepEqual(upstreamCalls[1], { q: '音骸', lang: 'ja', match: 'candidates' });
    const candBody1 = await candRes1.json();
    assert.equal(candBody1.request_id, 'req-cand-2');
    assert.deepEqual(candBody1.matches.map(m => m.match_kind), [...LOCALIZED_MATCH_KINDS]);

    // Candidates are never cached: a second identical lookup hits Core again with a fresh request_id.
    resetSecondGate(DB);
    const candRes2 = await proxyLocalizedTermsRequest({
      environment: env,
      query: '音骸',
      sourceLang: 'ja',
      match: 'candidates',
      fetchImpl,
      now: () => clock,
    });
    assert.equal(candRes2.status, 200);
    assert.equal((await candRes2.json()).request_id, 'req-cand-3');
    assert.equal(upstreamCalls.length, 3);

    // Explicit match=exact on a candidates-capable Core never sends match=candidates and stays strictly 5-key.
    resetSecondGate(DB);
    const exactRes = await proxyLocalizedTermsRequest({
      environment: env,
      query: '音骸',
      sourceLang: 'ja',
      match: 'exact',
      fetchImpl,
      now: () => clock,
    });
    assert.equal(exactRes.status, 200);
    assert.deepEqual(upstreamCalls[3], { q: '音骸', lang: 'ja', match: null });
    assert.equal(Object.hasOwn((await exactRes.json()).matches[0], 'match_kind'), false);

    // Invalid match mode is rejected before touching capabilities or quota.
    const badMatch = await proxyLocalizedTermsRequest({
      environment: env,
      query: '音骸',
      sourceLang: 'ja',
      match: /** @type {any} */ ('fuzzy'),
      fetchImpl,
      now: () => clock,
    });
    assert.equal(badMatch.status, 400);
    assert.deepEqual(await badMatch.json(), { status: 'unavailable', reason: 'site_invalid_request' });
  } finally {
    DB.close();
  }
});

test('strict exact and candidate validators stay disjoint on match_kind and filterExactLocalizedMatches isolates non-exact tiers', () => {
  const exactMatch = { zh: '声骸', en: 'Echo', ja: '音骸', ko: '에코', category: 'item' };
  const candExact = { ...exactMatch, match_kind: 'exact' };
  const candPrefix = { zh: '声骸共鸣', en: 'Echo Resonance', ja: '音骸共鳴', ko: null, category: 'mechanic', match_kind: 'prefix' };
  const candContains = { zh: '共鸣音骸', en: 'Resonating Echo', ja: '共鳴音骸', ko: '공명 에코', category: 'item', match_kind: 'contains' };

  // Exact validator forbids match_kind (even null or 'exact').
  assert.equal(validLocalizedTermsBody({ query: '音骸', source_lang: 'ja', matches: [exactMatch], request_id: 'r1' }), true);
  assert.equal(validLocalizedTermsBody({ query: '音骸', source_lang: 'ja', matches: [candExact], request_id: 'r1' }), false);
  assert.equal(validLocalizedTermsBody({ query: '音骸', source_lang: 'ja', matches: [{ ...exactMatch, match_kind: null }], request_id: 'r1' }), false);

  // Candidate validator requires match_kind in exact|prefix|contains and forbids unknown kinds or extra keys.
  assert.equal(validLocalizedTermCandidatesBody({
    query: '音骸', source_lang: 'ja', matches: [candExact, candPrefix, candContains], request_id: 'r2',
  }, { query: '音骸', sourceLang: 'ja', limit: 5 }), true);
  assert.equal(validLocalizedTermCandidatesBody({
    query: '音骸', source_lang: 'ja', matches: [exactMatch], request_id: 'r2',
  }, { query: '音骸', sourceLang: 'ja', limit: 5 }), false);
  assert.equal(validLocalizedTermCandidatesBody({
    query: '音骸', source_lang: 'ja', matches: [{ ...exactMatch, match_kind: 'fuzzy' }], request_id: 'r2',
  }, { query: '音骸', sourceLang: 'ja', limit: 5 }), false);
  assert.equal(validLocalizedTermCandidatesBody({
    query: '音骸', source_lang: 'ja', matches: [{ ...candExact, extra: true }], request_id: 'r2',
  }, { query: '音骸', sourceLang: 'ja', limit: 5 }), false);

  // Selecting a candidate transfers only the complete pair, never the original query or other surfaces.
  assert.deepEqual(localizedTermPair({ ...candPrefix, query: '音骸' }, 'en'),
    { source: '声骸共鸣', target: 'Echo Resonance', direction: 'en' });
  assert.deepEqual(localizedTermPair({ ...candContains, query: '에코' }, 'zh'),
    { source: 'Resonating Echo', target: '共鸣音骸', direction: 'zh' });
  assert.equal(localizedTermPair({ ...candExact, en: '' }, 'zh'), null);

  // Official-term conflict index isolation: only exact hits pass through.
  assert.deepEqual(filterExactLocalizedMatches([exactMatch]), [exactMatch]);
  assert.deepEqual(filterExactLocalizedMatches([candExact, candPrefix, candContains]), [candExact]);
  assert.equal(filterExactLocalizedMatches([candPrefix, candContains]), null);
  assert.equal(filterExactLocalizedMatches([]), null);
});
