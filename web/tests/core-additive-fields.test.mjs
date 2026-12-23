// A newer Core may add fields to any response. Each BFF endpoint drops them at
// every depth and answers exactly as before; a missing field is still refused.
import assert from 'node:assert/strict';
import test from 'node:test';
import { revisionOf } from '../lib/review-report.js';
import * as proxy from '../lib/wuwaterm-proxy.js';
import { fixture } from './fixtures/manuscript.mjs';
import { createPool, fixtureEnvironment } from './helpers/pool-fixture.mjs';
import { semanticResponse } from './helpers/semantic-fixture.mjs';

const CAPABILITIES = [
  'dictionary-identity-v1', 'knowledge-inspect-v1', 'knowledge-retrieval-v1', 'localized-terms-candidates-v1',
  'localized-terms-v1', 'official-term-collisions-v1', 'prompt-references-v1', 'semantic-review-v1',
  'structure-check-v1', 'targeted-repair-v1', 'targeted-review-v1', 'translation-stream-v1',
];
const HEX = 'a'.repeat(64);
const MARK = 'added_by_newer_core';
const grow = value => {
  if (Array.isArray(value)) return value.map(grow);
  if (!value || typeof value !== 'object') return value;
  return { ...Object.fromEntries(Object.entries(value).map(([key, item]) => [key, grow(item)])), [MARK]: { nested: [1] } };
};
const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
const sse = events => new Response(events.map(([name, data]) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`).join(''),
  { headers: { 'content-type': 'text/event-stream' } });
const without = (body, key) => Object.fromEntries(Object.entries(body).filter(([name]) => name !== key));

const sample = fixture();
const review = { ...sample.report, matcher_revision: 'c'.repeat(64) };
const pair = { source: '获得 3 个声骸。', target: 'Obtain Echoes.' };
const semanticInput = { ...pair, direction: 'en', review_version: 'semantic-review-v1', explain_language: 'zh' };
const semantic = await semanticResponse(semanticInput, [
  { category: 'meaning_shift', source: [0, 2], target: [0, 6], suggestion: { target: [0, 6], replacement: 'Get' }, alternative: 'Gain' },
]);
const repaired = 'Obtain 3 Echoes.';
const promptReferences = {
  calls: [{ index: 0, attempt_kind: 'initial', outcome: 'response_received', knowledge_revision: HEX }],
  items: [{
    kind: 'locked_term', source: '今汐', zh: '今汐', en: 'Jinhsi', category: null, entity_id: null, entity_type: null,
    trust_tier: null, retrieval_channel: null, gloss: null, call_indexes: [0],
  }],
  knowledge_revisions: [HEX],
  truncated: false,
};
const translation = { kind: 'llm', text: 'Jinhsi.', direction: 'en', dictionary_miss: false, request_id: 'req' };
const hit = {
  entity_id: 'faction:x', source_surface: '夜归', zh: '夜归', en: 'Midnight Rangers', entity_type: 'faction',
  trust_tier: 'official_authoritative', retrieval_channel: 'lexical_alias', score: 0.9, context_gloss: 'gloss', lock_eligible: false,
  source_file: 'BinData/faction.json', source_id: '2',
  match_reason: {
    primary_channel: 'lexical_alias', channels: ['lexical_alias'], evidence_kind: 'surface',
    matched_spans: [{ start: 0, end: 2 }], graph_boosted: false, anchor_entity_ids: [],
  },
  contexts: [{ context_kind: 'lore', source_file: 'BinData/faction.json', text_key: 'k', zh_text: '军队', en_text: 'corps', truncated: false }],
  relations: [{
    relation_type: 'located_in', direction: 'outgoing', related_entity_id: 'region:x', related_zh: '瑝珑', related_en: 'Huanglong',
    source_file: 'BinData/faction.json', evidence_key: 'k',
  }],
};
const inspect = {
  request_id: 'req', surface: '今汐', provenance: 'official_confirmed', provenance_reason: 'reason',
  knowledge_status: 'available', knowledge_revision: HEX,
  official: {
    zh: '今汐', en: 'Jinhsi', ja: null, ko: null, category: 'resonator',
    dictionary: { revision: HEX, schema_version: '2', source_commit: 'abc', source_game_version: '4.0' },
  },
  dossiers: [{
    card_id: 'card:x', entity_id: 'resonator:x', entity_type: 'resonator', field_role: 'character', zh: '今汐', zh_hant: '今汐',
    en: 'Jinhsi', pronoun: 'she', summary: 'summary',
    relations: [{ relation_type: 'affiliated_with', target: 'region:x', label_zh: '今州', label_en: 'Jinzhou' }],
  }],
  senses: [{ surface: '今汐', en_norm: 'jinhsi', field_role: 'character', key_family: 'role', occurrence_count: 1, is_multi_translation: false, is_multi_role: false }],
  phrases: [{ phrase_zh: '今州令尹', phrase_en: 'Jinzhou Magistrate', support: 1, dice: 0.5, pmi: 1 }],
  relations: [{ relation_type: 'located_in', direction: 'outgoing', related_entity_id: 'region:x', related_zh: '今州', related_en: 'Jinzhou', source_file: 'BinData/role.json' }],
  examples: [{
    text_key: 'k', zh: '今汐到了。', en: 'Jinhsi arrived.', match_kind: 'exact',
    dialogue: { state_key: 'k', speaker_zh: '秧秧', speaker_en: 'Yangyang', previous_zh: null, previous_en: null, following_zh: null, following_en: null },
  }],
  examples_available: true, truncated: false, truncated_reason: null,
};

// [name, call(environment, fetchImpl), the Core response, a field whose absence is refused]
const ENDPOINTS = [
  ['meta', (environment, fetchImpl) => proxy.proxyMetaRequest({ environment, fetchImpl }), {
    api_version: 'v1', service_version: '1', schema_version: '2', source_profile: 'official', source_commit: 'abc',
    source_game_version: '4.0', source_resource_version: '4.0.1', source_changelist: '1', term_count: 1, llm_configured: true, request_id: 'req',
  }, 'source_changelist'],
  ['terms', (environment, fetchImpl) => proxy.proxyTermsRequest({ environment, query: '今汐', fetchImpl }),
    { query: '今汐', matches: [{ zh: '今汐', en: 'Jinhsi', category: 'resonator', score: 100, reason: 'exact' }], request_id: 'req' }, 'matches'],
  ['localized terms', (environment, fetchImpl) => proxy.proxyLocalizedTermsRequest({ environment, query: '今汐', sourceLang: 'zh', fetchImpl }),
    { query: '今汐', source_lang: 'zh', matches: [{ zh: '今汐', en: 'Jinhsi', ja: null, ko: null, category: 'resonator' }], request_id: 'req' }, 'source_lang'],
  ['localized candidates', (environment, fetchImpl) => proxy.proxyLocalizedTermsRequest({ environment, query: '今', sourceLang: 'zh', match: 'candidates', fetchImpl }),
    { query: '今', source_lang: 'zh', matches: [{ zh: '今汐', en: 'Jinhsi', ja: null, ko: null, category: 'resonator', match_kind: 'prefix' }], request_id: 'req' }, 'matches'],
  ['capabilities', (environment, fetchImpl) => proxy.proxyCapabilitiesRequest({ environment, fetchImpl }),
    { api_version: 'v1', capabilities: ['semantic-review-v1'], request_id: 'req' }, 'capabilities'],
  ['dictionary', (environment, fetchImpl) => proxy.proxyDictionaryRequest({ environment, fetchImpl }),
    { revision: HEX, schema_version: '2', source_commit: 'abc', source_game_version: '4.0', term_count: 1, request_id: 'req' }, 'revision'],
  ['translation', (environment, fetchImpl) => proxy.proxyTranslationRequest({ environment, input: { text: '今汐', to: 'en', include_prompt_references: true }, fetchImpl }),
    { ...translation, prompt_references: promptReferences }, 'prompt_references'],
  ['review', (environment, fetchImpl) => proxy.proxyReviewRequest({ environment, input: { source: sample.source, target: sample.target, direction: 'en', review_version: 'review-v2' }, fetchImpl }),
    review, 'matcher_revision'],
  ['semantic review', (environment, fetchImpl) => proxy.proxySemanticReviewRequest({ environment, input: semanticInput, fetchImpl }), semantic, 'term_basis'],
  ['structure check', (environment, fetchImpl) => proxy.proxyStructureCheckRequest({ environment, input: { check_version: 'structure-check-v1', segments: [{ segment_id: 's0', ...pair }] }, fetchImpl }), {
    request_id: 'req', check_version: 'structure-check-v1', checks: ['empty_target', 'numbers', 'placeholders', 'paragraphs'],
    segments: [{
      index: 0, segment_id: 's0', omitted_findings: 0,
      findings: [{ rule_id: 'number_missing', source_span: { start: 3, end: 4, text: '3' }, target_span: null }],
      layout: { source_paragraphs: 1, target_paragraphs: 1, source_lines: 1, target_lines: 1 },
    }],
  }, 'checks'],
  ['targeted review', (environment, fetchImpl) => proxy.proxyTargetedReviewRequest({ environment, input: { targets_version: 'targeted-review-v1', direction: 'en', segments: [{ segment_id: 's0', ...pair }] }, fetchImpl }), {
    request_id: 'req', targets_version: 'targeted-review-v1', reasons: ['structure'], segments_checked: 1,
    targets: [{ index: 0, segment_id: 's0', priority: 1, reasons: ['structure'] }],
  }, 'targets'],
  ['repair preview', (environment, fetchImpl) => proxy.proxyTargetedRepairPreviewRequest({ environment, input: {
    repair_version: 'targeted-repair-v1', segment_id: 's0', ...pair, direction: 'en',
    edit: { target_span: { start: 7, end: 13, text: 'Echoes' }, replacement: '3 Echoes' },
  }, fetchImpl }), {
    request_id: 'req', repair_version: 'targeted-repair-v1', segment_id: 's0', repaired_target: repaired,
    target_revision_before: await revisionOf(pair.target), target_revision_after: await revisionOf(repaired), term_effect: 'none',
    structure_delta: { resolved_rules: ['number_missing'], introduced_rules: [] }, attribution_cleared: false, safe_to_apply: true,
  }, 'safe_to_apply'],
  ['knowledge query', (environment, fetchImpl) => proxy.proxyKnowledgeQueryRequest({ environment, input: { query: '夜归' }, fetchImpl }), {
    request_id: 'req', knowledge_revision: HEX, mode_used: 'lexical',
    source_provenance: { source_profile: 'p', source_commit: 'abc', source_game_version: '4.0', source_resource_version: '4.0.1', source_changelist: '1', terms_db_revision: HEX },
    abstained: false, decision_reason: 'matched', hits: [hit],
  }, 'source_provenance'],
  ['knowledge inspect', (environment, fetchImpl) => proxy.proxyKnowledgeInspectRequest({ environment, input: { surface: '今汐', direction: 'en' }, fetchImpl }), inspect, 'dossiers'],
  ['official collisions', (environment, fetchImpl) => proxy.proxyOfficialCollisionsRequest({ environment, input: { direction: 'zh_to_en', sources: ['今汐'] }, fetchImpl }),
    { direction: 'zh_to_en', matches: [{ source: '今汐', zh: '今汐', en: 'Jinhsi', direction: 'zh' }], request_id: 'req' }, 'matches'],
];

async function answer(call, body, extend, { isCapabilities = false } = {}) {
  const DB = createPool();
  try {
    const response = await call(fixtureEnvironment(DB), async url => {
      // The capability document is itself a Core response: it grows too.
      if (url.pathname.endsWith('/v1/capabilities') && !isCapabilities) {
        return json(extend({ api_version: 'v1', capabilities: CAPABILITIES, request_id: 'req-caps' }));
      }
      return json(extend(body));
    });
    return { status: response.status, text: await response.text() };
  } finally { DB.close(); }
}

test('every Core response may grow new fields without changing what the browser gets', async () => {
  for (const [name, call, body, required] of ENDPOINTS) {
    const options = { isCapabilities: name === 'capabilities' };
    const plain = await answer(call, body, value => value, options);
    assert.equal(plain.status, 200, `${name}: ${plain.text}`);
    const grown = await answer(call, body, grow, options);
    assert.deepEqual(grown, plain, name);
    assert.equal(grown.text.includes(MARK), false, name);
    const missing = await answer(call, without(body, required), grow, options);
    assert.equal(missing.status, 502, `${name} without ${required}`);
  }
});

test('grown stream events and error bodies are read the same way', async () => {
  const events = [
    ['start', { request_id: 'req', protocol_version: 1, direction: 'en', total_segments: 1, segments: [{ index: 0, start: 0, end: 2 }] }],
    ['progress', { completed_segments: 0, total_segments: 1, stage: 'translating' }],
    ['segment', { index: 0, start: 0, end: 2, text: 'Jinhsi.', kind: 'llm', dictionary_miss: false, preview: true }],
    ['complete', translation],
  ];
  const stream = async (extend, list = events) => {
    const DB = createPool();
    try {
      const response = await proxy.proxyTranslationStreamRequest({
        environment: fixtureEnvironment(DB), input: { text: '今汐', to: 'en' },
        fetchImpl: async url => (url.pathname.endsWith('/v1/capabilities')
          ? json({ api_version: 'v1', capabilities: CAPABILITIES, request_id: 'req-caps' })
          : sse(list.map(([event, data]) => [event, extend(data)]))),
      });
      return { status: response.status, text: await response.text() };
    } finally { DB.close(); }
  };
  const plain = await stream(value => value);
  assert.equal(plain.status, 200);
  assert.match(plain.text, /event: complete/u);
  assert.deepEqual(await stream(grow), plain);

  const failed = [events[0], ['error', { request_id: 'req', code: 'llm_unavailable', message: 'cut', completed_segments: 0, retryable: true }]];
  const cut = await stream(value => value, failed);
  assert.match(cut.text, /"code":"llm_unavailable"/u);
  assert.deepEqual(await stream(grow, failed), cut);

  const refusal = async extend => answer(
    (environment, fetchImpl) => proxy.proxyTranslationRequest({ environment, input: { text: '今汐' }, fetchImpl: async (...args) => {
      const ok = await fetchImpl(...args);
      return new Response(ok.body, { status: 503, headers: ok.headers });
    } }),
    { error: { code: 'llm_unavailable', message: 'down' }, request_id: 'req' }, extend);
  const refused = await refusal(value => value);
  assert.equal(refused.status, 503);
  assert.deepEqual(await refusal(grow), refused);
});
