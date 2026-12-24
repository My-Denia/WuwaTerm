import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';
import { parseSemanticReviewRequest, proxySemanticReviewRequest } from '../../lib/wuwaterm-proxy.js';
import { SEMANTIC_WIRE_KEYS } from '../../lib/semantic-review.js';
import {
  CAPABILITY_DOCUMENT_TRANSLATION,
  DOCUMENT_PARTIAL_REASONS,
  DOCUMENT_SEGMENT_KINDS,
  DOCUMENT_TRANSLATION_WIRE_KEYS,
} from '../../lib/document-wire.js';
import {
  CAPABILITY_LONG_DOC_LEDGER,
  CAPABILITY_USER_MEMORY_CONTEXT,
  DOCUMENT_ANCHOR_ENTITY_PROFILE_PRONOUNS,
  DOCUMENT_ANCHOR_RENDERING_AUTHORITIES,
  KNOWLEDGE_EVIDENCE_KINDS,
  KNOWLEDGE_RELATION_DIRECTIONS,
  KNOWLEDGE_RETRIEVAL_CHANNELS,
  KNOWLEDGE_TRUST_TIERS,
  KNOWLEDGE_WIRE_KEYS,
  LONG_DOC_LEDGER_WIRE_KEYS,
  MEMORY_REFERENCE_MATCH_KINDS,
  PROMPT_CALL_ATTEMPT_KINDS,
  PROMPT_CALL_OUTCOMES,
  PROMPT_REFERENCE_KINDS,
  PROMPT_REFERENCE_KINDS_BASE,
  TRANSLATION_RETRIEVAL_MODES,
  USER_GLOSSARY_DIRECTIONS,
  USER_GLOSSARY_KINDS,
  USER_MEMORY_CONTEXT_WIRE_KEYS,
} from '../../lib/knowledge-query.js';
import {
  CAPABILITY_KNOWLEDGE_INSPECT,
  KNOWLEDGE_INSPECT_DIRECTIONS,
  KNOWLEDGE_INSPECT_EXAMPLE_MATCH_KINDS,
  KNOWLEDGE_INSPECT_PROVENANCES,
  KNOWLEDGE_INSPECT_RELATION_DIRECTIONS,
  KNOWLEDGE_INSPECT_STATUSES,
  KNOWLEDGE_INSPECT_TRUNCATED_REASONS,
  KNOWLEDGE_INSPECT_WIRE_KEYS,
} from '../../lib/knowledge-inspect.js';
import {
  CAPABILITY_LOCALIZED_TERMS,
  CAPABILITY_LOCALIZED_TERMS_CANDIDATES,
  LOCALIZED_MATCH_KINDS,
  LOCALIZED_MATCH_MODES,
  LOCALIZED_SOURCE_LANGS,
  LOCALIZED_TERM_CANDIDATES_WIRE_KEYS,
  LOCALIZED_TERMS_WIRE_KEYS,
} from '../../lib/localized-terms.js';
import {
  CAPABILITY_OFFICIAL_TERM_COLLISIONS,
  OFFICIAL_COLLISIONS_WIRE_KEYS,
} from '../../lib/official-collisions.js';
import { STRUCTURE_RULES, STRUCTURE_CHECKS, STRUCTURE_WIRE_KEYS } from '../../lib/structure-check.js';
import {
  REPAIR_TERM_EFFECTS,
  TARGETED_REVIEW_REASONS,
  TARGETED_WIRE_KEYS,
} from '../../lib/targeted-review.js';
import { createPool, fixtureEnvironment } from '../helpers/pool-fixture.mjs';
import { requireBackendCheckout } from './backend-source.mjs';

const root = requireBackendCheckout();
const dir = join(root, 'contracts', 'semantic-review-v1');
const cases = JSON.parse(readFileSync(join(dir, 'cases.json'), 'utf8')).cases;
const bytes = name => readFileSync(join(dir, name));
const jsonHeaders = length => ({ 'content-type': 'application/json', ...(length === undefined ? {} : { 'content-length': String(length) }) });

function fakeUpstream({ response, status = 200 } = {}) {
  const sent = [];
  const fetchImpl = async (url, init) => {
    const path = url.pathname.replace('/wuwaterm-api/', '');
    if (path === 'v1/capabilities') {
      return new Response(JSON.stringify({ api_version: 'v1', capabilities: ['semantic-review-v1'], request_id: 'req-caps' }), { headers: jsonHeaders() });
    }
    assert.equal(path, 'v1/semantic-reviews');
    sent.push(init.body);
    return new Response(response ?? JSON.stringify({ error: { code: 'llm_unavailable', message: 'x' }, request_id: 'req-x' }), { status, headers: jsonHeaders(response?.length) });
  };
  return { fetchImpl, sent };
}

async function run(input, upstream) {
  const DB = createPool();
  try { return await proxySemanticReviewRequest({ environment: fixtureEnvironment(DB), input, fetchImpl: upstream.fetchImpl }); } finally { DB.close(); }
}

for (const fixtureCase of cases) {
  test(`Core semantic-review-v1 case ${fixtureCase.name} passes the Web parser and BFF`, async () => {
    const requestBytes = bytes(fixtureCase.request);
    assert.ok(requestBytes.length <= 32_768);
    const parsed = await parseSemanticReviewRequest(new Request('https://site.test/api/semantic-reviews', {
      method: 'POST', headers: { 'content-type': 'application/json' }, body: requestBytes,
    }));
    assert.equal(parsed.ok, true, parsed.ok ? '' : await parsed.response.clone().text());
    if (fixtureCase.response === undefined || fixtureCase.response === null) {
      const upstream = fakeUpstream();
      await run(parsed.input, upstream);
      assert.equal(upstream.sent.length, 1);
      assert.equal(upstream.sent[0], requestBytes.toString('utf8'), 'forwarded body is byte-identical to the fixture');
      assert.ok(Buffer.byteLength(upstream.sent[0]) <= 32_768);
      return;
    }
    // The server's exact bytes, never re-serialized.
    const raw = bytes(fixtureCase.response);
    const upstream = fakeUpstream({ response: raw });
    const response = await run(parsed.input, upstream);
    assert.equal(response.status, 200, await response.clone().text());
    assert.deepEqual(await response.json(), JSON.parse(raw.toString('utf8')));
  });
}

test('the fixtures include the 56,651-byte max response and the byte-limit response', () => {
  assert.ok(cases.some(item => item.name === 'max') && cases.some(item => item.name === 'byte-limit'));
  assert.ok(bytes('max-response.json').length > 56_000);
});

test('every Web wire key is published by Core OpenAPI; Core may add fields the BFF drops', () => {
  const openapi = JSON.parse(readFileSync(join(root, 'docs/api/openapi.json'), 'utf8'));
  const schemas = openapi.components.schemas;
  const capabilitiesEnum = schemas.CapabilitiesResponseBody?.properties?.capabilities?.items?.enum ?? [];
  const hasUserMemoryContext = Array.isArray(capabilitiesEnum) && capabilitiesEnum.includes(CAPABILITY_USER_MEMORY_CONTEXT);
  const hasLongDocLedger = Array.isArray(capabilitiesEnum) && capabilitiesEnum.includes(CAPABILITY_LONG_DOC_LEDGER);
  const hasLocalizedTerms = Array.isArray(capabilitiesEnum) && capabilitiesEnum.includes(CAPABILITY_LOCALIZED_TERMS);
  const hasLocalizedTermsCandidates = Array.isArray(capabilitiesEnum)
    && capabilitiesEnum.includes(CAPABILITY_LOCALIZED_TERMS_CANDIDATES);
  const hasOfficialCollisions = Array.isArray(capabilitiesEnum)
    && capabilitiesEnum.includes(CAPABILITY_OFFICIAL_TERM_COLLISIONS);
  const hasKnowledgeInspect = Array.isArray(capabilitiesEnum)
    && capabilitiesEnum.includes(CAPABILITY_KNOWLEDGE_INSPECT);
  const hasDocumentTranslation = Array.isArray(capabilitiesEnum) && capabilitiesEnum.includes(CAPABILITY_DOCUMENT_TRANSLATION);
  const wireKeys = {
    ...SEMANTIC_WIRE_KEYS,
    ...STRUCTURE_WIRE_KEYS,
    ...KNOWLEDGE_WIRE_KEYS,
    ...TARGETED_WIRE_KEYS,
    ...(hasUserMemoryContext ? USER_MEMORY_CONTEXT_WIRE_KEYS : {}),
    ...(hasLongDocLedger ? LONG_DOC_LEDGER_WIRE_KEYS : {}),
    ...(hasLocalizedTerms ? LOCALIZED_TERMS_WIRE_KEYS : {}),
    ...(hasLocalizedTermsCandidates ? LOCALIZED_TERM_CANDIDATES_WIRE_KEYS : {}),
    ...(hasOfficialCollisions ? OFFICIAL_COLLISIONS_WIRE_KEYS : {}),
    ...(hasKnowledgeInspect ? KNOWLEDGE_INSPECT_WIRE_KEYS : {}),
    ...(hasDocumentTranslation ? DOCUMENT_TRANSLATION_WIRE_KEYS : {}),
  };
  for (const [name, keys] of Object.entries(wireKeys)) {
    assert.ok(schemas[name], `${name} missing from Core OpenAPI`);
    const published = Object.keys(schemas[name].properties);
    assert.deepEqual(keys.filter(key => !published.includes(key)), [], name);
  }
  // structure-check-v1: the rule ids and check names the BFF accepts are exactly the published enums.
  assert.deepEqual([...STRUCTURE_RULES], schemas.StructureFindingBody.properties.rule_id.enum);
  assert.deepEqual([...STRUCTURE_CHECKS], schemas.StructureCheckResponseBody.properties.checks.items.enum);
  // targeted-review-v1 and targeted-repair-v1: published enums match Core OpenAPI.
  assert.deepEqual([...TARGETED_REVIEW_REASONS], schemas.TargetedReviewResponseBody.properties.reasons.items.enum);
  assert.deepEqual([...REPAIR_TERM_EFFECTS], schemas.TargetedRepairPreviewResponseBody.properties.term_effect.enum);
  // knowledge-retrieval-v1 and prompt-references-v1: published enums match Core OpenAPI.
  assert.deepEqual([...KNOWLEDGE_TRUST_TIERS], schemas.KnowledgeHitBody.properties.trust_tier.enum);
  assert.deepEqual([...KNOWLEDGE_RETRIEVAL_CHANNELS], schemas.KnowledgeHitBody.properties.retrieval_channel.enum);
  assert.deepEqual([...KNOWLEDGE_EVIDENCE_KINDS], schemas.KnowledgeMatchReasonBody.properties.evidence_kind.enum);
  assert.deepEqual([...KNOWLEDGE_RELATION_DIRECTIONS], schemas.KnowledgeRelationBody.properties.direction.enum);
  assert.deepEqual(
    hasUserMemoryContext ? [...PROMPT_REFERENCE_KINDS] : [...PROMPT_REFERENCE_KINDS_BASE],
    schemas.PromptReferenceItemBody.properties.kind.enum,
  );
  assert.deepEqual([...PROMPT_CALL_ATTEMPT_KINDS], schemas.PromptReferenceCallBody.properties.attempt_kind.enum);
  assert.deepEqual([...PROMPT_CALL_OUTCOMES], schemas.PromptReferenceCallBody.properties.outcome.enum);
  if (hasUserMemoryContext) {
    assert.deepEqual([...USER_GLOSSARY_DIRECTIONS], schemas.UserGlossaryReferenceBody.properties.direction.enum);
    assert.deepEqual([...USER_GLOSSARY_KINDS], schemas.UserGlossaryReferenceBody.properties.kind.enum);
    assert.deepEqual([...MEMORY_REFERENCE_MATCH_KINDS], schemas.MemoryReferenceBody.properties.match_kind.enum);
  }
  if (hasLongDocLedger) {
    assert.deepEqual([...DOCUMENT_ANCHOR_RENDERING_AUTHORITIES], schemas.DocumentAnchorRenderingBody.properties.authority.enum);
    assert.deepEqual([...DOCUMENT_ANCHOR_ENTITY_PROFILE_PRONOUNS], schemas.DocumentAnchorEntityProfileBody.properties.pronoun.enum);
  }
  // Web deliberately supports a strict subset of Core's retrieval_mode enum (auto/off/lexical; no hybrid).
  const coreRetrievalEnum = schemas.TranslationContextBody.properties.retrieval_mode.anyOf.find(s => Array.isArray(s.enum)).enum;
  for (const mode of TRANSLATION_RETRIEVAL_MODES) assert.ok(coreRetrievalEnum.includes(mode), mode);
  assert.equal(TRANSLATION_RETRIEVAL_MODES.includes('hybrid'), false);
  // knowledge_unavailable is in Core's KnowledgeErrorDetailBody enum.
  assert.ok(schemas.KnowledgeErrorDetailBody.properties.code.enum.includes('knowledge_unavailable'));
  if (hasLocalizedTerms) {
    assert.deepEqual([...LOCALIZED_SOURCE_LANGS], schemas.LocalizedTermsResponseBody.properties.source_lang.enum);
    assert.ok(schemas.LocalizedTermsErrorDetailBody.properties.code.enum.includes('localized_terms_unavailable'));
  }
  if (hasLocalizedTermsCandidates) {
    assert.deepEqual([...LOCALIZED_SOURCE_LANGS], schemas.LocalizedTermCandidatesResponseBody.properties.source_lang.enum);
    assert.deepEqual([...LOCALIZED_MATCH_KINDS], schemas.LocalizedTermCandidateMatchBody.properties.match_kind.enum);
    const matchParam = openapi.paths['/v1/terms/localized'].get.parameters.find(p => p.name === 'match');
    assert.ok(matchParam, 'match query parameter missing from GET /v1/terms/localized');
    assert.deepEqual([...LOCALIZED_MATCH_MODES], matchParam.schema.enum);
  }
  if (hasDocumentTranslation) {
    assert.deepEqual([...DOCUMENT_SEGMENT_KINDS], schemas.DocumentSegmentEventBody.properties.kind.enum);
    const reasons = schemas.DocumentCompleteEventBody.properties.reason.anyOf.find(s => Array.isArray(s.enum)).enum;
    assert.deepEqual([...DOCUMENT_PARTIAL_REASONS], reasons);
  }
  if (hasKnowledgeInspect) {
    const dirEnum = schemas.KnowledgeInspectRequestBody.properties.direction.anyOf.find(s => Array.isArray(s.enum)).enum;
    assert.deepEqual([...KNOWLEDGE_INSPECT_DIRECTIONS], dirEnum);
    const provEnum = schemas.KnowledgeInspectResponseBody.properties.provenance.anyOf.find(s => Array.isArray(s.enum)).enum;
    assert.deepEqual([...KNOWLEDGE_INSPECT_PROVENANCES], provEnum);
    assert.deepEqual([...KNOWLEDGE_INSPECT_STATUSES], schemas.KnowledgeInspectResponseBody.properties.knowledge_status.enum);
    assert.deepEqual([...KNOWLEDGE_INSPECT_RELATION_DIRECTIONS], schemas.InspectRelationBody.properties.direction.enum);
    assert.deepEqual([...KNOWLEDGE_INSPECT_EXAMPLE_MATCH_KINDS], schemas.InspectExampleBody.properties.match_kind.enum);
    const truncBranch = schemas.KnowledgeInspectResponseBody.properties.truncated_reason.anyOf.find(
      s => Array.isArray(s.enum) || typeof s.const === 'string',
    );
    const truncEnum = Array.isArray(truncBranch?.enum) ? truncBranch.enum : [truncBranch?.const];
    assert.deepEqual([...KNOWLEDGE_INSPECT_TRUNCATED_REASONS], truncEnum);
  }
});
