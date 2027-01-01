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
import { CAPABILITY_DICTIONARY_IDENTITY } from '../lib/semantic-review.js';
import {
  parseLocalizedTermsRequest,
  proxyDictionaryRequest,
  proxyLocalizedTermsRequest,
  proxyTermsRequest,
} from '../lib/wuwaterm-proxy.js';
import {
  hasUnsavedTermbaseDraft,
  shouldConfirmTermbaseDraftSeed,
} from '../lib/termbase.ts';

import { json, withPool } from './helpers/bff.mjs';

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

const jinhsi = { zh: '今汐', en: 'Jinhsi', ja: '今汐', ko: '금희', category: 'resonator' };
const exactMatch = { zh: '声骸', en: 'Echo', ja: '音骸', ko: '에코', category: 'item' };
const candExact = { ...exactMatch, match_kind: 'exact' };
const candPrefix = { zh: '声骸共鸣', en: 'Echo Resonance', ja: '音骸共鳴', ko: null, category: 'mechanic', match_kind: 'prefix' };
const candContains = { zh: '共鸣音骸', en: 'Resonating Echo', ja: '共鳴音骸', ko: '공명 에코', category: 'item', match_kind: 'contains' };
const candidates = [candExact, candPrefix, candContains];

test('localized terms parse languages, exact/candidate mode, scalar and result limits', async () => {
  const parse = params => parseLocalizedTermsRequest(new Request('https://site.test/api/terms/localized?' + params));
  for (const sourceLang of LOCALIZED_SOURCE_LANGS) {
    assert.deepEqual(parse('q=今汐&source_lang=' + sourceLang), { ok: true, query: '今汐', sourceLang });
  }
  const ja = { ok: true, sourceLang: 'ja' };
  assert.deepEqual(parse('q=%20今汐%20&source_lang=ja&limit=3'), { ...ja, query: ' 今汐 ', limit: 3 });
  assert.deepEqual(parse('q=音&source_lang=ja&match=exact'), { ...ja, query: '音', match: 'exact' });
  assert.deepEqual(parse('q=音&source_lang=ja&limit=5&match=candidates'), { ...ja, query: '音', limit: 5, match: 'candidates' });
  assert.equal(parse('q=' + '😀'.repeat(200) + '&source_lang=ko').ok, true);
  for (const params of [
    'source_lang=ja', 'q=&source_lang=ja', 'q=%20%20&source_lang=ja', 'q=Jinhsi',
    'q=Jinhsi&source_lang=fr', 'q=Jinhsi&source_lang=JA', 'q=a&q=b&source_lang=ja',
    'q=' + '😀'.repeat(201) + '&source_lang=ko',
    ...['source_lang=zh', 'limit=0', 'limit=6', 'limit=1.5', 'limit=abc', 'limit=', 'limit=1&limit=2',
      'match=fuzzy', 'match=EXACT', 'match=', 'match=exact&match=candidates'].map(s => 'q=Jinhsi&source_lang=ja&' + s),
  ]) {
    const result = parse(params);
    assert.equal(result.ok, false, params);
    assert.equal(result.response.status, 400, params);
    assert.deepEqual(await result.response.json(), { status: 'unavailable', reason: 'site_invalid_request' });
  }
});

function localizedCore(reply, capabilities = [CAPABILITY_LOCALIZED_TERMS]) {
  return async (url, init) => {
    if (url.pathname === '/wuwaterm-api/v1/capabilities') {
      return json({ api_version: 'v1', capabilities, request_id: 'req-caps' });
    }
    assert.equal(url.pathname, '/wuwaterm-api/v1/terms/localized');
    assert.equal(init.method, 'GET');
    return reply(url.searchParams);
  };
}

test('localized lookup preserves homonym order and nulls with translation disabled', () => withPool(async (DB, env) => {
  const body = {
    query: '今汐', source_lang: 'ja', request_id: 'req-loc-1',
    matches: [jinhsi, { zh: '今汐（测试衍生）', en: 'Jinhsi (Derived)', ja: '今汐', ko: null, category: 'item' }],
  };
  const calls = [];
  const res = await proxyLocalizedTermsRequest({
    environment: { ...env, WUWATERM_TRANSLATION_ENABLED: 'false' }, query: ' 今汐 ', sourceLang: 'ja', limit: 2,
    fetchImpl: localizedCore(params => { calls.push(Object.fromEntries(params)); return json(body); }),
  });
  assert.deepEqual(calls, [{ q: '今汐', source_lang: 'ja', limit: '2' }]);
  assert.equal(res.status, 200);
  assert.equal(res.headers.get('cache-control'), 'no-store');
  assert.equal(res.headers.get('x-robots-tag'), 'noindex, nofollow, noarchive');
  assert.deepEqual(await res.json(), body);
  assert.equal(DB.row().terms_used, 1);
  assert.equal(DB.row().translation_used, 0);
}));

test('localized lookup distinguishes Core degradation from invalid echoes or missing surfaces', async () => {
  for (const [sourceLang, body, status, expected] of [
    ['ko', { error: { code: 'localized_terms_unavailable', message: 'schema 2' }, request_id: 'req-loc-503' },
      503, { reason: 'localized_terms_unavailable', request_id: 'req-loc-503' }],
    ['ja', { query: '音骸', source_lang: 'ja', matches: [], request_id: 'r' }, 502, { reason: 'upstream_schema_mismatch' }],
    ['ja', { query: '今汐', source_lang: 'ja', matches: [{ ...jinhsi, ja: null }], request_id: 'r' },
      502, { reason: 'upstream_schema_mismatch' }],
  ]) {
    await withPool(async (_, environment) => {
      const res = await proxyLocalizedTermsRequest({
        environment, query: sourceLang === 'ko' ? '금희' : '今汐', sourceLang,
        fetchImpl: localizedCore(() => json(body, body.error ? 503 : 200)),
      });
      assert.equal(res.status, status);
      assert.deepEqual(await res.json(), { status: 'unavailable', ...expected });
    });
  }
});

test('localized lookups see updates immediately without invalidating cached bilingual terms', () => withPool(async (DB, environment) => {
  let bilingual = 0;
  let localized = 0;
  let ko = '금희';
  let clock = 1_700_000_000_000;
  const lookup = localizedCore(params => json({
    query: '今汐', source_lang: params.get('source_lang'), matches: [{ ...jinhsi, ko }], request_id: 'loc-' + ++localized,
  }), [CAPABILITY_DICTIONARY_IDENTITY, CAPABILITY_LOCALIZED_TERMS]);
  const fetchImpl = async (url, init) => {
    if (url.pathname.endsWith('/v1/dictionary')) return json({
      revision: 'a'.repeat(64), schema_version: '3', source_commit: 'commit-1', source_game_version: '3.8.0',
      term_count: 100, request_id: 'req-dict',
    });
    if (url.pathname.endsWith('/v1/terms')) return json({
      query: '今汐', request_id: 'bi-' + ++bilingual,
      matches: [{ zh: '今汐', en: 'Jinhsi', category: 'resonator', score: 100, reason: 'exact' }],
    });
    return lookup(url, init);
  };
  const options = { environment, fetchImpl, now: () => clock };
  assert.equal((await proxyDictionaryRequest(options)).status, 200);
  for (const [sourceLang, id] of [[null, 'bi-1'], ['zh', 'loc-1'], ['ja', 'loc-2'], ['ja', 'loc-3'], [null, 'bi-1']]) {
    DB.advance(5);
    if (id === 'loc-3') ko = '금희-신규';
    if (localized === 3) clock += 10_000;
    const res = sourceLang
      ? await proxyLocalizedTermsRequest({ ...options, query: '今汐', sourceLang })
      : await proxyTermsRequest({ ...options, query: '今汐' });
    assert.equal(res.status, 200);
    const body = await res.json();
    assert.equal(body.request_id, id);
    if (sourceLang) assert.equal(body.matches[0].ko, ko);
  }
  assert.equal(bilingual, 1);
  assert.equal(localized, 3);
}));

test('localized responses enforce language, limit, trimmed scalar bounds and strict keys', () => {
  const body = { query: '今汐', source_lang: 'ja', matches: [jinhsi], request_id: 'r' };
  for (const change of [
    { query: 'あ'.repeat(201) }, { query: ' 今汐 ' }, { source_lang: 'zh' },
    { matches: [{ ...jinhsi, ja: '' }] }, { matches: [jinhsi, exactMatch] }, { extra: 1 },
  ]) {
    assert.equal(validLocalizedTermsBody({ ...body, ...change }, { sourceLang: 'ja', limit: 1 }), false);
  }
  const matches = [{ ...jinhsi, ja: null, ko: null }];
  assert.equal(validLocalizedTermsBody({ ...body, matches, source_lang: 'zh' }), true);
  assert.equal(validLocalizedTermsBody({ ...body, matches, source_lang: 'ko', query: '금희' }), false);
});

test('only capable Core receives candidate requests, with no candidate caching', () => withPool(async (DB, environment) => {
  const capabilities = [CAPABILITY_LOCALIZED_TERMS];
  const sent = [];
  const fetchImpl = localizedCore(params => {
    sent.push([params.get('q'), params.get('source_lang'), params.get('match')]);
    const candidate = params.get('match') === 'candidates';
    return json({
      query: '音骸', source_lang: 'ja', matches: candidate ? candidates : [exactMatch],
      request_id: (candidate ? 'cand-' : 'exact-') + sent.length,
    });
  }, capabilities);
  let clock = 1_700_000_000_000;
  const ask = async match => {
    DB.advance(5);
    const res = await proxyLocalizedTermsRequest({ environment, query: '音骸', sourceLang: 'ja', match, fetchImpl, now: () => clock });
    assert.equal(res.status, match === 'fuzzy' ? 400 : 200);
    return res.json();
  };
  assert.deepEqual(await ask('candidates'), { query: '音骸', source_lang: 'ja', matches: [exactMatch], request_id: 'exact-1' });
  clock += 301_000;
  capabilities.push(CAPABILITY_LOCALIZED_TERMS_CANDIDATES);
  const first = await ask('candidates');
  assert.equal(first.request_id, 'cand-2');
  assert.deepEqual(first.matches.map(m => m.match_kind), [...LOCALIZED_MATCH_KINDS]);
  assert.equal((await ask('candidates')).request_id, 'cand-3');
  assert.equal(Object.hasOwn((await ask('exact')).matches[0], 'match_kind'), false);
  const used = DB.row().terms_used;
  assert.deepEqual(await ask('fuzzy'), { status: 'unavailable', reason: 'site_invalid_request' });
  assert.equal(DB.row().terms_used, used);
  assert.deepEqual(sent, [null, 'candidates', 'candidates', null].map(mode => ['音骸', 'ja', mode]));
}));

test('exact and candidate schemas are disjoint and only exact pairs reach conflict detection', () => {
  const body = (...matches) => ({ query: '音骸', source_lang: 'ja', matches, request_id: 'r' });
  assert.equal(validLocalizedTermsBody(body(exactMatch)), true);
  assert.equal(validLocalizedTermsBody(body(candExact)), false);
  assert.equal(validLocalizedTermsBody(body({ ...exactMatch, match_kind: null })), false);
  assert.equal(validLocalizedTermCandidatesBody(body(...candidates)), true);
  for (const match of [exactMatch, { ...exactMatch, match_kind: 'fuzzy' }, { ...candExact, extra: true }]) {
    assert.equal(validLocalizedTermCandidatesBody(body(match)), false);
  }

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
