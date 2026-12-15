// Unit, BFF proxy, and route tests for WB: knowledge-retrieval-v1 and prompt-references-v1 (Core ADR 0025, MY-18).
import assert from 'node:assert/strict';
import test from 'node:test';
import { POST as postKnowledgeQueryRoute } from '../app/api/knowledge/query/route.ts';
import {
  CAPABILITY_KNOWLEDGE_RETRIEVAL,
  CAPABILITY_PROMPT_REFERENCES,
  KNOWLEDGE_LIMITS,
  buildUpstreamKnowledgeQueryBody,
  projectKnowledgeQueryResponse,
  projectPromptReferences,
  validKnowledgeQueryRequest,
  validKnowledgeQueryResponse,
  validPromptReferences,
} from '../lib/knowledge-query.js';
import { NODE_ENVIRONMENT } from '../lib/runtime/node.js';
import {
  CAPABILITY_TRANSLATION_CONTEXT,
  KNOWN_CAPABILITIES,
  projectCapabilities,
  validTranslationContext,
} from '../lib/semantic-review.js';
import { POOL_LIMITS } from '../lib/shared-pool.js';
import {
  parseKnowledgeQueryRequest,
  parseTranslationRequest,
  proxyCapabilitiesRequest,
  proxyKnowledgeQueryRequest,
  proxyTranslationRequest,
} from '../lib/wuwaterm-proxy.js';
import { createPool, fixtureEnvironment } from './helpers/pool-fixture.mjs';

const KB_REV = 'a'.repeat(64);
const KB_REV_2 = 'b'.repeat(64);
const TERMS_REV = 'c'.repeat(64);

const json = (body, status = 200) => new Response(JSON.stringify(body), {
  status,
  headers: { 'content-type': 'application/json' },
});

const legacyHit = (over = {}) => ({
  entity_id: 'faction:midnight_rangers',
  source_surface: '夜归',
  zh: '夜归',
  en: 'Midnight Rangers',
  entity_type: 'faction',
  trust_tier: 'official_authoritative',
  retrieval_channel: 'lexical_alias',
  score: 0.91,
  context_gloss: 'Huanglong military defense corps.',
  lock_eligible: false,
  ...over,
});

const k1Hit = (over = {}) => ({
  ...legacyHit(),
  source_file: 'BinData/faction.json',
  source_id: '2',
  match_reason: {
    primary_channel: 'lexical_alias',
    channels: ['lexical_alias', 'fts5_trigram'],
    evidence_kind: 'surface',
    matched_spans: [{ start: 0, end: 2 }],
    graph_boosted: false,
    anchor_entity_ids: [],
  },
  contexts: [{
    context_kind: 'lore',
    source_file: 'BinData/faction.json',
    text_key: 'Faction_2_Desc',
    zh_text: '驻守瑝珑边境的军队。',
    en_text: 'Military defense corps stationed at the Huanglong border.',
    truncated: false,
  }],
  relations: [{
    relation_type: 'located_in',
    direction: 'outgoing',
    related_entity_id: 'region:huanglong',
    related_zh: '瑝珑',
    related_en: 'Huanglong',
    source_file: 'BinData/faction.json',
    evidence_key: 'Faction_2_Region',
  }],
  ...over,
});

const legacyResponse = (over = {}) => ({
  request_id: 'req-kb-legacy',
  knowledge_revision: KB_REV,
  mode_used: 'lexical',
  hits: [legacyHit()],
  ...over,
});

const k1Response = (over = {}) => ({
  request_id: 'req-kb-k1',
  knowledge_revision: KB_REV,
  mode_used: 'lexical',
  source_provenance: {
    source_profile: 'arikatsu',
    source_commit: '9218d612abcd',
    source_game_version: '3.7.0',
    source_resource_version: '3.7.8',
    source_changelist: '8975829',
    terms_db_revision: TERMS_REV,
  },
  hits: [k1Hit()],
  ...over,
});

// Core MY-558: the abstain decision that adds `abstained` and `decision_reason` to the K1 shape.
const abstainResponse = (over = {}) => ({
  ...k1Response({ hits: [] }),
  abstained: true,
  decision_reason: 'below_evidence_threshold',
  ...over,
});

const samplePromptReferences = (over = {}) => ({
  calls: [{
    index: 0,
    attempt_kind: 'initial',
    outcome: 'response_received',
    knowledge_revision: KB_REV,
  }],
  items: [
    {
      kind: 'locked_term',
      source: '今汐',
      zh: '今汐',
      en: 'Jinhsi',
      category: null,
      entity_id: null,
      entity_type: null,
      trust_tier: null,
      retrieval_channel: null,
      gloss: null,
      call_indexes: [0],
    },
    {
      kind: 'dictionary_reference',
      source: '声骸',
      zh: '声骸',
      en: 'Echo',
      category: 'echo',
      entity_id: null,
      entity_type: null,
      trust_tier: null,
      retrieval_channel: null,
      gloss: null,
      call_indexes: [0],
    },
    {
      kind: 'domain_knowledge',
      source: '夜归',
      zh: '夜归',
      en: 'Midnight Rangers',
      category: null,
      entity_id: 'faction:midnight_rangers',
      entity_type: 'faction',
      trust_tier: 'official_authoritative',
      retrieval_channel: 'lexical_alias',
      gloss: 'Huanglong military defense corps.',
      call_indexes: [0],
    },
  ],
  knowledge_revisions: [KB_REV],
  truncated: false,
  ...over,
});

const plainTranslation = (over = {}) => ({
  kind: 'llm',
  text: 'Jinhsi commands the Midnight Rangers.',
  direction: 'en',
  dictionary_miss: false,
  request_id: 'req-tr-1',
  ...over,
});

function makeUpstream({
  capabilities = [CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_PROMPT_REFERENCES, CAPABILITY_TRANSLATION_CONTEXT],
  capStatus = 200,
  knowledge = () => json(k1Response()),
  translation = () => json(plainTranslation()),
} = {}) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    const path = url.pathname.replace('/wuwaterm-api/', '');
    calls.push({ path, method: init.method, body: init.body === undefined ? undefined : JSON.parse(init.body) });
    if (path === 'v1/capabilities') {
      return capStatus === 404
        ? new Response('not found', { status: 404 })
        : json({ api_version: 'v1', capabilities, request_id: 'req-caps' }, capStatus);
    }
    if (path === 'v1/knowledge/query') return typeof knowledge === 'function' ? knowledge(calls) : knowledge;
    if (path === 'v1/translations') return typeof translation === 'function' ? translation(calls) : translation;
    throw new Error(`unexpected path: ${path}`);
  };
  return { fetchImpl, calls, count: p => calls.filter(c => c.path === p).length };
}

async function withPool(run) {
  const DB = createPool();
  try { return await run(DB, fixtureEnvironment(DB)); } finally { DB.close(); }
}

test('capabilities include knowledge-retrieval-v1 and prompt-references-v1', async () => {
  assert.ok(KNOWN_CAPABILITIES.includes(CAPABILITY_KNOWLEDGE_RETRIEVAL));
  assert.ok(KNOWN_CAPABILITIES.includes(CAPABILITY_PROMPT_REFERENCES));
  assert.deepEqual(
    projectCapabilities({
      capabilities: [CAPABILITY_KNOWLEDGE_RETRIEVAL, 'unknown-v9', CAPABILITY_PROMPT_REFERENCES],
      request_id: 'req-cap',
    }),
    { capabilities: [CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_PROMPT_REFERENCES], request_id: 'req-cap' },
  );
  const up = makeUpstream({ capabilities: [CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_PROMPT_REFERENCES, 'other-v2'] });
  const res = await proxyCapabilitiesRequest({ environment: fixtureEnvironment(null), fetchImpl: up.fetchImpl });
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), {
    capabilities: [CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_PROMPT_REFERENCES],
    request_id: 'req-caps',
  });
});

test('knowledge query request validation: allowed keys, server-fixed lexical mode, bounds, unpaired surrogates, request bytes', async () => {
  assert.equal(validKnowledgeQueryRequest({ query: '夜归' }), true);
  assert.equal(validKnowledgeQueryRequest({ query: '😀夜归', top_k: 10, categories: ['faction', 'element'] }), true);
  assert.equal(validKnowledgeQueryRequest({ query: '夜归', categories: null }), true);
  assert.equal(validKnowledgeQueryRequest({ query: '夜归', categories: [] }), true);
  assert.equal(validKnowledgeQueryRequest({ query: '甲'.repeat(500) }), true);
  assert.deepEqual(buildUpstreamKnowledgeQueryBody({ query: '夜归' }), { query: '夜归', mode: 'lexical' });
  assert.deepEqual(
    buildUpstreamKnowledgeQueryBody({ query: '夜归', top_k: 3, categories: ['faction'] }),
    { query: '夜归', mode: 'lexical', top_k: 3, categories: ['faction'] },
  );
  assert.deepEqual(buildUpstreamKnowledgeQueryBody({ query: '夜归', categories: null }), { query: '夜归', mode: 'lexical' });

  const badRequests = [
    null,
    {},
    { query: '' },
    { query: '   \t\n ' },
    { query: '甲'.repeat(501) },
    { query: '夜归\uD800' },
    { query: '夜归\uDC00' },
    { query: '夜归\u0000' },
    { query: '夜归', mode: 'lexical' },
    { query: '夜归', mode: 'hybrid' },
    { query: '夜归', extra: true },
    { query: '夜归', top_k: 0 },
    { query: '夜归', top_k: 11 },
    { query: '夜归', top_k: 1.5 },
    { query: '夜归', top_k: null },
    { query: '夜归', top_k: '5' },
    { query: '夜归', categories: 'faction' },
    { query: '夜归', categories: [''] },
    { query: '夜归', categories: ['  '] },
    { query: '夜归', categories: ['faction\uD800'] },
    { query: '夜归', categories: ['a'.repeat(129)] },
    { query: '夜归', categories: Array.from({ length: 33 }, (_, i) => `cat${i}`) },
  ];
  for (const bad of badRequests) {
    assert.equal(validKnowledgeQueryRequest(bad), false, JSON.stringify(bad));
  }

  // Raw JSON with escaped unpaired surrogate is rejected by parseKnowledgeQueryRequest.
  const surrogateReq = new Request('https://site.test/api/knowledge/query', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: '{"query":"夜归\\uD800"}',
  });
  const parsedSurrogate = await parseKnowledgeQueryRequest(surrogateReq);
  assert.equal(parsedSurrogate.ok, false);
  assert.equal(parsedSurrogate.response.status, 400);
  assert.equal((await parsedSurrogate.response.json()).reason, 'site_invalid_request');

  // Oversized request body (> 32 KiB) returns 413 site_request_too_large (both via header and streaming).
  const hugeHeader = await parseKnowledgeQueryRequest(new Request('https://site.test/api/knowledge/query', {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'content-length': String(KNOWLEDGE_LIMITS.requestBytes + 1) },
    body: '{}',
  }));
  assert.equal(hugeHeader.ok, false);
  assert.equal(hugeHeader.response.status, 413);
  assert.equal((await hugeHeader.response.json()).reason, 'site_request_too_large');

  const hugeBody = await parseKnowledgeQueryRequest(new Request('https://site.test/api/knowledge/query', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ query: 'a'.repeat(KNOWLEDGE_LIMITS.requestBytes + 10) }),
  }));
  assert.equal(hugeBody.ok, false);
  assert.equal(hugeBody.response.status, 413);
  assert.equal((await hugeBody.response.json()).reason, 'site_request_too_large');
});

test('knowledge query BFF: v0.17.0 legacy shape and K1 full shape both pass; partial/mixed shapes are rejected', async () => {
  const queryInput = { query: '夜归', top_k: 3, categories: ['faction'] };

  // K1 full response passes and server fixes mode: "lexical"; reuses terms quota with 0 characters.
  await withPool(async (DB, environment) => {
    const up = makeUpstream({ knowledge: () => json(k1Response()) });
    const res = await proxyKnowledgeQueryRequest({ environment, input: queryInput, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), k1Response());
    assert.equal(up.count('v1/knowledge/query'), 1);
    assert.deepEqual(up.calls.find(c => c.path === 'v1/knowledge/query').body, {
      query: '夜归',
      mode: 'lexical',
      top_k: 3,
      categories: ['faction'],
    });
    const row = DB.row();
    assert.equal(row.terms_used, 1);
    assert.equal(row.character_used, 0);
    assert.equal(row.translation_used, 0);
    assert.equal(row.review_used, 0);
    assert.equal(row.meta_used, 0);
  });

  // v0.17.0 legacy response (4 top-level keys, 10 hit keys) passes cleanly.
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({ knowledge: () => json(legacyResponse()) });
    const res = await proxyKnowledgeQueryRequest({ environment, input: queryInput, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), legacyResponse());
  });

  // Empty hits are valid in both v0.17.0 and K1 shapes.
  assert.equal(validKnowledgeQueryResponse(legacyResponse({ hits: [] }), queryInput), true);
  assert.equal(validKnowledgeQueryResponse(k1Response({ hits: [] }), queryInput), true);
  assert.deepEqual(projectKnowledgeQueryResponse(legacyResponse({ hits: [] })), legacyResponse({ hits: [] }));
  assert.deepEqual(projectKnowledgeQueryResponse(k1Response({ hits: [] })), k1Response({ hits: [] }));

  // Half-baked / partial / mixed shapes MUST all be rejected with 502 upstream_schema_mismatch.
  const halfBaked = [
    // Top-level has source_provenance, but hit is legacy (missing K1 hit fields).
    k1Response({ hits: [legacyHit()] }),
    // Top-level lacks source_provenance, but hit has K1 fields.
    legacyResponse({ hits: [k1Hit()] }),
    // Mixed hits array (one K1 hit, one legacy hit).
    k1Response({ hits: [k1Hit(), legacyHit()] }),
    // K1 hit missing just one of the 5 K1 fields.
    k1Response({ hits: [(() => { const h = k1Hit(); delete h.relations; return h; })()] }),
    k1Response({ hits: [(() => { const h = k1Hit(); delete h.contexts; return h; })()] }),
    k1Response({ hits: [(() => { const h = k1Hit(); delete h.match_reason; return h; })()] }),
    k1Response({ hits: [(() => { const h = k1Hit(); delete h.source_id; return h; })()] }),
    k1Response({ hits: [(() => { const h = k1Hit(); delete h.source_file; return h; })()] }),
    // Legacy hit with only one K1 field added.
    legacyResponse({ hits: [{ ...legacyHit(), source_file: 'BinData/faction.json' }] }),
    // Partial source_provenance (missing one field).
    k1Response({ source_provenance: { source_profile: 'arikatsu', terms_db_revision: TERMS_REV } }),
    // Extra unknown key at top-level or hit.
    k1Response({ extra: 1 }),
    k1Response({ hits: [k1Hit({ extra: 1 })] }),
    // lock_eligible !== false or mode_used !== 'lexical'.
    k1Response({ hits: [k1Hit({ lock_eligible: true })] }),
    k1Response({ mode_used: 'hybrid' }),
    // matched_span out of query scalar bounds.
    k1Response({ hits: [k1Hit({ match_reason: { ...k1Hit().match_reason, matched_spans: [{ start: 0, end: 99 }] } })] }),
    // graph_boosted inconsistent with anchor_entity_ids.
    k1Response({ hits: [k1Hit({ match_reason: { ...k1Hit().match_reason, graph_boosted: true, anchor_entity_ids: [] } })] }),
    k1Response({ hits: [k1Hit({ match_reason: { ...k1Hit().match_reason, graph_boosted: false, anchor_entity_ids: ['a:1'] } })] }),
    // primary_channel mismatch with retrieval_channel or channels[0].
    k1Response({ hits: [k1Hit({ match_reason: { ...k1Hit().match_reason, primary_channel: 'fts5_trigram', channels: ['fts5_trigram'] } })] }),
    // contexts > 2 or relations > 3.
    k1Response({ hits: [k1Hit({ contexts: [k1Hit().contexts[0], k1Hit().contexts[0], k1Hit().contexts[0]] })] }),
    k1Response({ hits: [k1Hit({ relations: Array.from({ length: 4 }, () => k1Hit().relations[0]) })] }),
    // hits.length > top_k.
    k1Response({ hits: [k1Hit(), k1Hit(), k1Hit(), k1Hit()] }),
  ];
  for (const bad of halfBaked) {
    await withPool(async (_DB, environment) => {
      const up = makeUpstream({ knowledge: () => json(bad) });
      const res = await proxyKnowledgeQueryRequest({ environment, input: queryInput, fetchImpl: up.fetchImpl });
      assert.equal(res.status, 502, JSON.stringify(bad));
      assert.equal((await res.json()).reason, 'upstream_schema_mismatch');
    });
  }
});

test('knowledge query BFF: Core MY-558 abstain shape passes and is projected verbatim; partial or contradictory decisions are rejected', async () => {
  const queryInput = { query: '夜归', top_k: 3 };

  // Every refusal passes and reaches the client with the reason that explains it.
  for (const decision_reason of ['no_candidates', 'below_evidence_threshold', 'homograph_suppressed']) {
    const refused = abstainResponse({ decision_reason });
    assert.equal(validKnowledgeQueryResponse(refused, queryInput), true, decision_reason);
    assert.deepEqual(projectKnowledgeQueryResponse(refused), refused);
    await withPool(async (_DB, environment) => {
      const up = makeUpstream({ knowledge: () => json(refused) });
      const res = await proxyKnowledgeQueryRequest({ environment, input: queryInput, fetchImpl: up.fetchImpl });
      assert.equal(res.status, 200, decision_reason);
      assert.deepEqual(await res.json(), refused);
    });
  }

  // A kept result says so and carries the K1 hits unchanged.
  const matched = { ...k1Response(), abstained: false, decision_reason: 'matched' };
  assert.equal(validKnowledgeQueryResponse(matched, queryInput), true);
  assert.deepEqual(projectKnowledgeQueryResponse(matched), matched);
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({ knowledge: () => json(matched) });
    const res = await proxyKnowledgeQueryRequest({ environment, input: queryInput, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), matched);
  });

  // The two older complete shapes keep their exact projection: nothing is added to them.
  assert.deepEqual(projectKnowledgeQueryResponse(legacyResponse()), legacyResponse());
  assert.deepEqual(projectKnowledgeQueryResponse(k1Response()), k1Response());

  // Half an abstain field, an unknown reason, or a decision that contradicts the hits is a wire
  // mismatch: the BFF never repairs it and never shows the user a reason Core did not send.
  const bad = [
    { ...k1Response({ hits: [] }), abstained: true },
    { ...k1Response({ hits: [] }), decision_reason: 'no_candidates' },
    abstainResponse({ decision_reason: 'maybe' }),
    abstainResponse({ decision_reason: null }),
    abstainResponse({ hits: [k1Hit()] }),
    abstainResponse({ decision_reason: 'matched' }),
    { ...k1Response(), abstained: false, decision_reason: 'below_evidence_threshold' },
    { ...k1Response(), abstained: true, decision_reason: 'matched' },
    // Not abstained and named a match, yet nothing came back: the reason contradicts the hits.
    { ...k1Response({ hits: [] }), abstained: false, decision_reason: 'matched' },
    { ...legacyResponse({ hits: [] }), abstained: true, decision_reason: 'no_candidates' },
    abstainResponse({ abstained: 'true' }),
    abstainResponse({ abstained: 1 }),
    abstainResponse({ extra: 1 }),
  ];
  for (const body of bad) {
    assert.equal(validKnowledgeQueryResponse(body, queryInput), false, JSON.stringify(body));
    await withPool(async (_DB, environment) => {
      const up = makeUpstream({ knowledge: () => json(body) });
      const res = await proxyKnowledgeQueryRequest({ environment, input: queryInput, fetchImpl: up.fetchImpl });
      assert.equal(res.status, 502, JSON.stringify(body));
      assert.equal((await res.json()).reason, 'upstream_schema_mismatch');
    });
  }
});

test('knowledge query BFF: absent capability returns 503 knowledge_unavailable with 0 upstream calls and 0 quota', async () => {
  for (const opts of [{ capabilities: [] }, { capabilities: [CAPABILITY_PROMPT_REFERENCES] }, { capStatus: 404 }]) {
    await withPool(async (DB, environment) => {
      const up = makeUpstream(opts);
      const res = await proxyKnowledgeQueryRequest({ environment, input: { query: '夜归' }, fetchImpl: up.fetchImpl });
      assert.equal(res.status, 503);
      assert.deepEqual(await res.json(), { status: 'unavailable', reason: 'knowledge_unavailable' });
      assert.equal(up.count('v1/knowledge/query'), 0);
      assert.equal(DB.count(), 0);
    });
  }
  // Works even when WUWATERM_TRANSLATION_ENABLED is 'false' (read-only terms quota, not LLM).
  await withPool(async (DB, environment) => {
    const up = makeUpstream();
    const res = await proxyKnowledgeQueryRequest({
      environment: { ...environment, WUWATERM_TRANSLATION_ENABLED: 'false' },
      input: { query: '夜归' },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 200);
    assert.equal(DB.row().terms_used, 1);
    assert.equal(DB.row().character_used, 0);
  });
});

test('knowledge query BFF: post-cache KB degradation returns 503 knowledge_unavailable distinct from generic 503 internal', async () => {
  await withPool(async (_DB, environment) => {
    let degrade = false;
    const up = makeUpstream({
      knowledge: () => (degrade
        ? json({ error: { code: 'knowledge_unavailable', message: 'KB unmounted' }, request_id: 'req-kb-down' }, 503)
        : json(k1Response())),
    });
    const ok = await proxyKnowledgeQueryRequest({ environment, input: { query: '夜归' }, fetchImpl: up.fetchImpl });
    assert.equal(ok.status, 200);
    assert.equal(up.count('v1/capabilities'), 1);

    // Capabilities are cached (still lists knowledge-retrieval-v1), but KB degrades on Core.
    degrade = true;
    environment.DB.prepare('UPDATE shared_pool SET second_key = second_key - 5 WHERE id = 1').first();
    const degraded = await proxyKnowledgeQueryRequest({ environment, input: { query: '夜归' }, fetchImpl: up.fetchImpl });
    assert.equal(degraded.status, 503);
    assert.deepEqual(await degraded.json(), {
      status: 'unavailable',
      reason: 'knowledge_unavailable',
      request_id: 'req-kb-down',
    });
    assert.equal(up.count('v1/capabilities'), 1);
  });

  // Generic 503 internal still maps to upstream_unavailable (distinct from knowledge_unavailable).
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({
      knowledge: () => json({ error: { code: 'internal', message: 'store hiccup' }, request_id: 'req-503' }, 503),
    });
    const res = await proxyKnowledgeQueryRequest({ environment, input: { query: '夜归' }, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 503);
    assert.deepEqual(await res.json(), {
      status: 'unavailable',
      reason: 'upstream_unavailable',
      request_id: 'req-503',
    });
  });

  // Incompatible HTTP status (400 with knowledge_unavailable) is rejected as 502 upstream_schema_mismatch.
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({
      knowledge: () => json({ error: { code: 'knowledge_unavailable', message: 'bad status' }, request_id: 'req-bad' }, 400),
    });
    const res = await proxyKnowledgeQueryRequest({ environment, input: { query: '夜归' }, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 502);
    assert.equal((await res.json()).reason, 'upstream_schema_mismatch');
  });
});

test('knowledge query BFF: response byte limit (64 KiB) and sensitive value filtering', async () => {
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({
      knowledge: () => new Response('x'.repeat(KNOWLEDGE_LIMITS.responseBytes + 1), {
        headers: { 'content-type': 'application/json' },
      }),
    });
    const res = await proxyKnowledgeQueryRequest({ environment, input: { query: '夜归' }, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 502);
    assert.equal((await res.json()).reason, 'upstream_response_too_large');
  });

  // Oversized response (> 64 KiB) returns 502 upstream_response_too_large; near-48 KiB K1 response passes.
  await withPool(async (_DB, environment) => {
    const bigHits = Array.from({ length: 10 }, (_, idx) => k1Hit({
      entity_id: `entity:${idx}`,
      context_gloss: '甲'.repeat(1_000),
      contexts: [
        { ...k1Hit().contexts[0], zh_text: '乙'.repeat(160), en_text: 'a'.repeat(320), truncated: true },
        { ...k1Hit().contexts[0], text_key: `k_${idx}_2`, zh_text: '丙'.repeat(160), en_text: 'b'.repeat(320), truncated: true },
      ],
    }));
    const bigBody = k1Response({ hits: bigHits });
    const rawBytes = Buffer.byteLength(JSON.stringify(bigBody));
    assert.ok(rawBytes > 40_000 && rawBytes <= KNOWLEDGE_LIMITS.responseBytes, `size=${rawBytes}`);
    const up = makeUpstream({ knowledge: () => json(bigBody) });
    const res = await proxyKnowledgeQueryRequest({ environment, input: { query: '夜归', top_k: 10 }, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 200);
    assert.equal((await res.json()).hits.length, 10);
  });

  // Reused terms daily quota exhaustion denies knowledge query with 429 terms_pool_exhausted and 0 upstream calls.
  await withPool(async (DB, environment) => {
    const up = makeUpstream();
    const first = await proxyKnowledgeQueryRequest({ environment, input: { query: '夜归' }, fetchImpl: up.fetchImpl });
    assert.equal(first.status, 200);
    assert.equal(up.count('v1/knowledge/query'), 1);
    DB.prepare('UPDATE shared_pool SET second_key = second_key - 5, terms_used = ?1 WHERE id = 1').bind(POOL_LIMITS.termsPerDay).first();
    const denied = await proxyKnowledgeQueryRequest({ environment, input: { query: '夜归' }, fetchImpl: up.fetchImpl });
    assert.equal(denied.status, 429);
    assert.equal((await denied.json()).reason, 'terms_pool_exhausted');
    assert.equal(up.count('v1/knowledge/query'), 1);
  });

  // Sensitive value in nested context/gloss/provenance fails closed with 502 upstream_schema_mismatch.
  for (const mutate of [
    (body, env) => { body.hits[0].context_gloss = `leaked ${env.WUWATERM_SITE_DEVICE_TOKEN}`; },
    (body, env) => { body.hits[0].contexts[0].en_text = `see https://${env.WUWATERM_API_ALLOWED_HOST}/wuwaterm-api/`; },
    (body, env) => { body.source_provenance.source_profile = env.WUWATERM_API_ALLOWED_HOST; },
  ]) {
    await withPool(async (_DB, environment) => {
      const body = k1Response();
      mutate(body, environment);
      const up = makeUpstream({ knowledge: () => json(body) });
      const res = await proxyKnowledgeQueryRequest({ environment, input: { query: '夜归' }, fetchImpl: up.fetchImpl });
      assert.equal(res.status, 502);
      assert.equal((await res.json()).reason, 'upstream_schema_mismatch');
    });
  }
});

test('POST /api/knowledge/query route wires parseKnowledgeQueryRequest and proxyKnowledgeQueryRequest', async () => {
  const prevMode = process.env.WUWATERM_RUNTIME_MODE;
  const prevEnv = globalThis[NODE_ENVIRONMENT];
  const prevFetch = globalThis.fetch;
  const DB = createPool();
  try {
    const env = { ...fixtureEnvironment(DB), WUWATERM_RUNTIME_MODE: 'selfhost', WUWATERM_LOCAL_LIMITS: POOL_LIMITS };
    process.env.WUWATERM_RUNTIME_MODE = 'selfhost';
    globalThis[NODE_ENVIRONMENT] = env;
    const up = makeUpstream();
    globalThis.fetch = up.fetchImpl;

    const ok = await postKnowledgeQueryRoute(new Request('http://127.0.0.1/api/knowledge/query', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ query: '夜归', top_k: 2 }),
    }));
    assert.equal(ok.status, 200);
    assert.deepEqual(await ok.json(), k1Response());

    const rejected = await postKnowledgeQueryRoute(new Request('http://127.0.0.1/api/knowledge/query', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ query: '夜归', mode: 'hybrid' }),
    }));
    assert.equal(rejected.status, 400);
    assert.equal((await rejected.json()).reason, 'site_invalid_request');
  } finally {
    globalThis.fetch = prevFetch;
    DB.close();
    if (prevEnv === undefined) delete globalThis[NODE_ENVIRONMENT];
    else globalThis[NODE_ENVIRONMENT] = prevEnv;
    if (prevMode === undefined) delete process.env.WUWATERM_RUNTIME_MODE;
    else process.env.WUWATERM_RUNTIME_MODE = prevMode;
  }
});

test('translation BFF: include_prompt_references strict capability gating and strict presence/absence validation', async () => {
  // 1. Plain translation without context or include_prompt_references: zero capabilities call, exact 5 keys.
  await withPool(async (DB, environment) => {
    const up = makeUpstream({ translation: () => json(plainTranslation()) });
    const res = await proxyTranslationRequest({ environment, input: { text: '今汐', to: 'en' }, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), plainTranslation());
    assert.equal(up.count('v1/capabilities'), 0);
    assert.deepEqual(up.calls.find(c => c.path === 'v1/translations').body, { text: '今汐', to: 'en' });
    assert.equal(DB.row().translation_used, 1);
    assert.equal(DB.row().character_used, 2);
  });

  // 2. include_prompt_references: false does not probe capabilities, does not forward the flag, forbids prompt_references.
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({ translation: () => json(plainTranslation()) });
    const res = await proxyTranslationRequest({
      environment,
      input: { text: '今汐', include_prompt_references: false },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 200);
    assert.equal(up.count('v1/capabilities'), 0);
    assert.deepEqual(up.calls.find(c => c.path === 'v1/translations').body, { text: '今汐' });
  });

  // 3. include_prompt_references: true WITH prompt-references-v1: forwarded, requires valid prompt_references (6 keys).
  await withPool(async (_DB, environment) => {
    const withRefs = plainTranslation({ prompt_references: samplePromptReferences() });
    const up = makeUpstream({
      capabilities: [CAPABILITY_PROMPT_REFERENCES],
      translation: () => json(withRefs),
    });
    const res = await proxyTranslationRequest({
      environment,
      input: { text: '今汐', to: 'en', include_prompt_references: true },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), withRefs);
    assert.deepEqual(up.calls.find(c => c.path === 'v1/translations').body, {
      text: '今汐',
      to: 'en',
      include_prompt_references: true,
    });
  });

  // 4. Forwarded include_prompt_references: true, but upstream OMITS prompt_references or sends null -> 502!
  for (const badBody of [plainTranslation(), plainTranslation({ prompt_references: null })]) {
    await withPool(async (_DB, environment) => {
      const up = makeUpstream({
        capabilities: [CAPABILITY_PROMPT_REFERENCES],
        translation: () => json(badBody),
      });
      const res = await proxyTranslationRequest({
        environment,
        input: { text: '今汐', include_prompt_references: true },
        fetchImpl: up.fetchImpl,
      });
      assert.equal(res.status, 502);
      assert.equal((await res.json()).reason, 'upstream_schema_mismatch');
    });
  }

  // 5. include_prompt_references: true WITHOUT prompt-references-v1: stripped on forward, 5-key response passes,
  //    and unexpected prompt_references in response is REJECTED with 502!
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({
      capabilities: [CAPABILITY_TRANSLATION_CONTEXT],
      translation: () => json(plainTranslation()),
    });
    const res = await proxyTranslationRequest({
      environment,
      input: { text: '今汐', to: 'en', include_prompt_references: true },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 200);
    assert.deepEqual(await res.json(), plainTranslation());
    assert.deepEqual(up.calls.find(c => c.path === 'v1/translations').body, { text: '今汐', to: 'en' });
  });

  await withPool(async (_DB, environment) => {
    const up = makeUpstream({
      capabilities: [],
      translation: () => json(plainTranslation({ prompt_references: samplePromptReferences() })),
    });
    const res = await proxyTranslationRequest({
      environment,
      input: { text: '今汐', include_prompt_references: true },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 502);
    assert.equal((await res.json()).reason, 'upstream_schema_mismatch');
  });

  // 6. Plain translation where upstream unexpectedly returns prompt_references -> REJECTED with 502!
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({
      translation: () => json(plainTranslation({ prompt_references: samplePromptReferences() })),
    });
    const res = await proxyTranslationRequest({ environment, input: { text: '今汐' }, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 502);
    assert.equal((await res.json()).reason, 'upstream_schema_mismatch');
  });

  // 7. Sensitive value inside prompt_references fails closed with 502.
  await withPool(async (_DB, environment) => {
    const tainted = samplePromptReferences();
    tainted.items[2].gloss = `secret ${environment.WUWATERM_SITE_DEVICE_TOKEN}`;
    const up = makeUpstream({
      capabilities: [CAPABILITY_PROMPT_REFERENCES],
      translation: () => json(plainTranslation({ prompt_references: tainted })),
    });
    const res = await proxyTranslationRequest({
      environment,
      input: { text: '今汐', include_prompt_references: true },
      fetchImpl: up.fetchImpl,
    });
    assert.equal(res.status, 502);
    assert.equal((await res.json()).reason, 'upstream_schema_mismatch');
  });
});

test('translation BFF: retrieval_mode validation, no-context rejection, and capability-gated stripping', async () => {
  // Valid retrieval_mode values inside context: auto, off, lexical, null.
  for (const mode of ['auto', 'off', 'lexical', null]) {
    assert.equal(validTranslationContext({ retrieval_mode: mode }), true, String(mode));
    assert.equal(validTranslationContext({ before: { source: '甲', target: 'A' }, retrieval_mode: mode }), true);
  }
  // hybrid and other values are rejected.
  for (const bad of ['hybrid', 'dense', '', 123, true]) {
    assert.equal(validTranslationContext({ retrieval_mode: bad }), false, String(bad));
  }

  // BFF MUST NOT create context for retrieval_mode: top-level retrieval_mode (with or without context) is rejected 400!
  for (const badInput of [
    { text: '今汐', retrieval_mode: 'lexical' },
    { text: '今汐', to: 'en', retrieval_mode: 'off' },
    { text: '今汐', context: null, retrieval_mode: 'auto' },
    { text: '今汐', context: { before: { source: 'a', target: 'b' } }, retrieval_mode: 'lexical' },
    { text: '今汐', context: { retrieval_mode: 'hybrid' } },
    { text: '今汐', include_prompt_references: 'true' },
    { text: '今汐', include_prompt_references: null },
  ]) {
    const parsed = await parseTranslationRequest(new Request('https://site.test/api/translations', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(badInput),
    }));
    assert.equal(parsed.ok, false, JSON.stringify(badInput));
    assert.equal(parsed.response.status, 400);
    assert.equal((await parsed.response.json()).reason, 'site_invalid_request');
  }

  const before = { source: '上一句', target: 'Previous.' };
  const inputWithMode = { text: '今汐', to: 'en', context: { before, retrieval_mode: 'lexical' } };

  // Both translation-context-v1 and knowledge-retrieval-v1 present: full context including retrieval_mode is forwarded.
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({ capabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_KNOWLEDGE_RETRIEVAL] });
    const res = await proxyTranslationRequest({ environment, input: inputWithMode, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 200);
    assert.deepEqual(up.calls.find(c => c.path === 'v1/translations').body, inputWithMode);
  });

  // translation-context-v1 present, knowledge-retrieval-v1 ABSENT: ONLY retrieval_mode is stripped, rest of context kept!
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({ capabilities: [CAPABILITY_TRANSLATION_CONTEXT] });
    const res = await proxyTranslationRequest({ environment, input: inputWithMode, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 200);
    assert.deepEqual(up.calls.find(c => c.path === 'v1/translations').body, {
      text: '今汐',
      to: 'en',
      context: { before },
    });
    // Input object was not mutated.
    assert.equal(inputWithMode.context.retrieval_mode, 'lexical');
  });

  // translation-context-v1 ABSENT: entire context is stripped (even if knowledge-retrieval-v1 were listed).
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({ capabilities: [CAPABILITY_KNOWLEDGE_RETRIEVAL] });
    const res = await proxyTranslationRequest({ environment, input: inputWithMode, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 200);
    assert.deepEqual(up.calls.find(c => c.path === 'v1/translations').body, { text: '今汐', to: 'en' });
  });
});

test('prompt_references validator enforces K2 invariants (call indexes, revisions, per-kind nullability, bounds)', () => {
  const valid = samplePromptReferences();
  assert.equal(validPromptReferences(valid), true);
  assert.deepEqual(projectPromptReferences(valid), valid);

  // Empty arrays for exact/fuzzy/noop translations are valid.
  const empty = { calls: [], items: [], knowledge_revisions: [], truncated: false };
  assert.equal(validPromptReferences(empty), true);

  // Multiple calls with distinct revisions in first-seen order.
  const multi = {
    calls: [
      { index: 0, attempt_kind: 'initial', outcome: 'failed', knowledge_revision: KB_REV },
      { index: 1, attempt_kind: 'timeout_fallback', outcome: 'response_received', knowledge_revision: null },
      { index: 2, attempt_kind: 'paragraph_repair', outcome: 'response_received', knowledge_revision: KB_REV_2 },
    ],
    items: [{ ...valid.items[0], call_indexes: [0, 2] }],
    knowledge_revisions: [KB_REV, KB_REV_2],
    truncated: true,
  };
  assert.equal(validPromptReferences(multi), true);

  const badCases = [
    { ...valid, extra: 1 },
    { ...valid, knowledge_revisions: [] }, // inconsistent with call 0's knowledge_revision
    { ...valid, knowledge_revisions: [KB_REV_2] },
    { ...valid, calls: [{ ...valid.calls[0], index: 1 }] }, // non-contiguous call index
    { ...valid, calls: [{ ...valid.calls[0], attempt_kind: 'retry' }] },
    { ...valid, calls: [{ ...valid.calls[0], outcome: 'adopted' }] },
    { ...valid, items: [{ ...valid.items[0], call_indexes: [] }] },
    { ...valid, items: [{ ...valid.items[0], call_indexes: [1] }] }, // out of range
    { ...valid, items: [{ ...valid.items[0], call_indexes: [0, 0] }] }, // duplicate index
    { ...valid, items: [{ ...valid.items[0], category: 'echo' }] }, // locked_term must have null category
    { ...valid, items: [{ ...valid.items[1], entity_id: 'x' }] }, // dictionary_reference must have null entity_id
    { ...valid, items: [{ ...valid.items[2], entity_id: null }] }, // domain_knowledge needs entity_id
    { ...valid, items: [{ ...valid.items[2], category: 'faction' }] }, // domain_knowledge must have null category
    { ...valid, items: [{ ...valid.items[2], gloss: 'bad\uD800surrogate' }] },
  ];
  for (const bad of badCases) {
    assert.equal(validPromptReferences(bad), false, JSON.stringify(bad));
  }
});
