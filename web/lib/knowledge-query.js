// @ts-check
// knowledge-retrieval-v1 and prompt-references-v1 wire rules (Core ADR 0025, MY-18).
// Pure and browser-safe: zero runtime .ts imports; every length is counted in Unicode scalars (Array.from), as Core does.

export const CAPABILITY_KNOWLEDGE_RETRIEVAL = 'knowledge-retrieval-v1';
export const CAPABILITY_PROMPT_REFERENCES = 'prompt-references-v1';
export const CAPABILITY_USER_MEMORY_CONTEXT = 'user-memory-context-v1';
// Core ADR 0026: widens the document anchor with a heading breadcrumb, graded
// rendering authority, and character profiles. A Core without it keeps the
// pre-ledger DocumentAnchorBody shape.
export const CAPABILITY_LONG_DOC_LEDGER = 'long-doc-ledger-v1';

export const USER_GLOSSARY_DIRECTIONS = Object.freeze(/** @type {const} */ (['en', 'zh']));
export const USER_GLOSSARY_KINDS = Object.freeze(/** @type {const} */ ([
  'community_term',
  'preferred_term',
  'do_not_translate',
]));
export const MEMORY_REFERENCE_MATCH_KINDS = Object.freeze(/** @type {const} */ ([
  'similar',
  'normalized',
  'masked',
]));
/** long-doc-ledger-v1: who stands behind an established rendering, strongest first (`auto` is the pre-ledger meaning). */
export const DOCUMENT_ANCHOR_RENDERING_AUTHORITIES = Object.freeze(/** @type {const} */ (['human', 'auto']));
/** long-doc-ledger-v1: the empty string means "not stated", not a pronoun error. */
export const DOCUMENT_ANCHOR_ENTITY_PROFILE_PRONOUNS = Object.freeze(
  /** @type {const} */ (['', 'he', 'she', 'it', 'they']),
);

export const USER_MEMORY_CONTEXT_LIMITS = Object.freeze({
  userGlossaryReferences: 16,
  termbaseId: 64,
  termbaseSource: 120,
  termbaseTarget: 160,
  termbaseNote: 160,
  documentAnchorBase: 280,
  documentAnchorTotal: 420,
  documentAnchorTopic: 120,
  documentAnchorHeading: 120,
  documentAnchorEntities: 8,
  documentAnchorEntity: 60,
  documentAnchorEstablishedRenderings: 6,
  documentAnchorRenderingSide: 60,
  memoryReferences: 3,
  memoryReferenceSide: 400,
});

/**
 * long-doc-ledger-v1 bounds (Core ADR 0026). Kept apart from USER_MEMORY_CONTEXT_LIMITS so the
 * pre-ledger extractor and the old Core contract stay exactly as they were; the BFF projects an
 * anchor back to the old bounds when Core does not advertise this capability.
 */
export const LONG_DOC_LEDGER_LIMITS = Object.freeze({
  documentAnchorTotal: 720,
  documentAnchorEstablishedRenderings: 12,
  documentAnchorEntityProfiles: 6,
  documentAnchorEntityProfileScalars: 180,
  documentAnchorPathLevels: 3,
  documentAnchorPath: 120,
  documentAnchorProfileAddress: 24,
});

export const KNOWLEDGE_TRUST_TIERS = Object.freeze(/** @type {const} */ ([
  'official_authoritative',
  'official_derived',
  'community_curated',
]));
export const KNOWLEDGE_RETRIEVAL_CHANNELS = Object.freeze(/** @type {const} */ ([
  'lexical_alias',
  'short_ngram',
  'fts5_trigram',
  'dense_semantic',
  'graph_neighbor',
]));
export const KNOWLEDGE_EVIDENCE_KINDS = Object.freeze(/** @type {const} */ (['surface', 'gloss']));
/**
 * Why Core kept references or refused to (Core MY-558). `matched` comes with the hits it kept;
 * the other three are abstentions, which carry no hits.
 */
export const KNOWLEDGE_DECISION_REASONS = Object.freeze(/** @type {const} */ ([
  'matched',
  'no_candidates',
  'below_evidence_threshold',
  'homograph_suppressed',
]));
export const KNOWLEDGE_RELATION_DIRECTIONS = Object.freeze(/** @type {const} */ (['outgoing', 'incoming']));
/** Web BFF supports auto/off/lexical only; hybrid is rejected until hybrid-rag-v1 is explicitly adopted. */
export const TRANSLATION_RETRIEVAL_MODES = Object.freeze(/** @type {const} */ (['auto', 'off', 'lexical']));
export const PROMPT_REFERENCE_KINDS_BASE = Object.freeze(/** @type {const} */ ([
  'locked_term',
  'dictionary_reference',
  'domain_knowledge',
]));
export const PROMPT_REFERENCE_KINDS = Object.freeze(/** @type {const} */ ([
  ...PROMPT_REFERENCE_KINDS_BASE,
  'user_glossary',
  'memory_reference',
]));
export const PROMPT_CALL_ATTEMPT_KINDS = Object.freeze(/** @type {const} */ ([
  'initial',
  'timeout_fallback',
  'paragraph_repair',
]));
export const PROMPT_CALL_OUTCOMES = Object.freeze(/** @type {const} */ (['response_received', 'failed']));

export const KNOWLEDGE_LIMITS = Object.freeze({
  query: 500,
  topKMin: 1,
  topKMax: 10,
  defaultTopK: 5,
  categories: 32,
  categoryLength: 128,
  requestBytes: 32_768,
  responseBytes: 65_536,
  contextsPerHit: 2,
  contextZhScalars: 160,
  contextEnScalars: 320,
  relationsPerHit: 3,
  promptReferenceCalls: 64,
  promptReferenceItems: 128,
});

const LEGACY_RESPONSE_KEYS = Object.freeze(['request_id', 'knowledge_revision', 'mode_used', 'hits']);
const K1_RESPONSE_KEYS = Object.freeze([...LEGACY_RESPONSE_KEYS, 'source_provenance']);
const LEGACY_HIT_KEYS = Object.freeze([
  'entity_id', 'source_surface', 'zh', 'en', 'entity_type', 'trust_tier',
  'retrieval_channel', 'score', 'context_gloss', 'lock_eligible',
]);
const K1_HIT_EXTRA_KEYS = Object.freeze(['source_file', 'source_id', 'match_reason', 'contexts', 'relations']);
const CLIENT_REQUEST_KEYS = Object.freeze(['query', 'top_k', 'categories']);

/** Property-name sets of the Core OpenAPI wire schemas for knowledge query, prompt references, and translation context. */
export const KNOWLEDGE_WIRE_KEYS = Object.freeze({
  KnowledgeQueryRequestBody: Object.freeze(['query', 'top_k', 'mode', 'categories']),
  KnowledgeQueryResponseBody: Object.freeze([
    'request_id', 'knowledge_revision', 'mode_used', 'source_provenance', 'hits',
    'abstained', 'decision_reason',
  ]),
  KnowledgeSourceProvenanceBody: Object.freeze([
    'source_profile', 'source_commit', 'source_game_version',
    'source_resource_version', 'source_changelist', 'terms_db_revision',
  ]),
  KnowledgeHitBody: Object.freeze([...LEGACY_HIT_KEYS, ...K1_HIT_EXTRA_KEYS]),
  KnowledgeMatchReasonBody: Object.freeze([
    'primary_channel', 'channels', 'evidence_kind', 'matched_spans', 'graph_boosted', 'anchor_entity_ids',
  ]),
  KnowledgeMatchedSpanBody: Object.freeze(['start', 'end']),
  KnowledgeContextBody: Object.freeze(['context_kind', 'source_file', 'text_key', 'zh_text', 'en_text', 'truncated']),
  KnowledgeRelationBody: Object.freeze([
    'relation_type', 'direction', 'related_entity_id', 'related_zh', 'related_en', 'source_file', 'evidence_key',
  ]),
  PromptReferencesBody: Object.freeze(['calls', 'items', 'knowledge_revisions', 'truncated']),
  PromptReferenceCallBody: Object.freeze(['index', 'attempt_kind', 'outcome', 'knowledge_revision']),
  PromptReferenceItemBody: Object.freeze([
    'kind', 'source', 'zh', 'en', 'category', 'entity_id',
    'entity_type', 'trust_tier', 'retrieval_channel', 'gloss', 'call_indexes',
  ]),
  TranslationContextBody: Object.freeze(['before', 'precedents', 'retrieval_mode']),
});

/** Extended wire key sets when Core advertises `user-memory-context-v1`. */
export const USER_MEMORY_CONTEXT_WIRE_KEYS = Object.freeze({
  TranslationContextBody: Object.freeze([
    'before',
    'precedents',
    'user_glossary_references',
    'document_anchor',
    'memory_references',
    'retrieval_mode',
  ]),
  UserGlossaryReferenceBody: Object.freeze(['id', 'source', 'target', 'direction', 'kind', 'note']),
  DocumentAnchorBody: Object.freeze(['topic', 'section_heading', 'active_entities', 'established_renderings']),
  DocumentAnchorRenderingBody: Object.freeze(['source', 'target']),
  MemoryReferenceBody: Object.freeze(['source', 'target', 'match_kind']),
});

/** Wire key sets Core publishes only when it advertises `long-doc-ledger-v1` (Core ADR 0026). */
export const LONG_DOC_LEDGER_WIRE_KEYS = Object.freeze({
  DocumentAnchorBody: Object.freeze([
    'topic',
    'section_heading',
    'section_path',
    'active_entities',
    'established_renderings',
    'entity_profiles',
  ]),
  DocumentAnchorRenderingBody: Object.freeze(['source', 'target', 'authority']),
  DocumentAnchorEntityProfileBody: Object.freeze(['name', 'rendering', 'pronoun', 'address']),
});

const K = KNOWLEDGE_WIRE_KEYS;
const HEX64 = /^[0-9a-f]{64}$/u;
const ISOLATED_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u;
const CONTROL = /[\u0000-\u001f\u007f]/u;
const TEXT_CONTROL = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/u;
const UNICODE_BLANK = /^[\s\u001c-\u001f\u0085]*$/u;

/** @param {unknown} x @returns {x is Record<string, any>} */
function plain(x) { return Boolean(x) && typeof x === 'object' && !Array.isArray(x); }
/** @param {unknown} x @param {readonly string[]} keys @returns {x is Record<string, any>} */
function exactKeys(x, keys) {
  return plain(x) && Object.keys(x).length === keys.length && keys.every(key => Object.hasOwn(x, key));
}
/** @param {unknown} x @returns {x is number} */
function count(x) { return Number.isSafeInteger(x) && /** @type {number} */ (x) >= 0; }
/** @param {string} x @returns {number} */
function scalarCount(x) { return Array.from(x).length; }
/** @param {unknown} x @returns {x is string} */
function scalarString(x) { return typeof x === 'string' && !ISOLATED_SURROGATE.test(x); }
/** @param {unknown} x @param {number} max @returns {x is string} */
function safeText(x, max) {
  return scalarString(x) && !TEXT_CONTROL.test(x) && scalarCount(x) <= max;
}
/** @param {unknown} x @param {number} max @returns {x is string} */
function safeNoControl(x, max) {
  return scalarString(x) && !CONTROL.test(x) && scalarCount(x) <= max;
}
/** @param {unknown} x @param {number} max @returns {x is string} */
function nonBlankNoControl(x, max) {
  return safeNoControl(x, max) && x.trim().length > 0;
}
/** @param {unknown} x @param {number} [max] @returns {x is string | null} */
function nullableNoControl(x, max = 256) {
  return x === null || nonBlankNoControl(x, max);
}
/** @param {readonly string[]} list @param {unknown} value @returns {boolean} */
function includesStr(list, value) { return typeof value === 'string' && list.includes(value); }
/** @param {unknown} x @returns {x is string} */
function requestId(x) {
  return typeof x === 'string' && x.trim().length > 0 && x.length <= 256
    && !ISOLATED_SURROGATE.test(x) && !CONTROL.test(x);
}

/**
 * Validate a client POST /api/knowledge/query payload.
 * Only `query`, optional `top_k`, and optional `categories` are accepted; `mode` is rejected on
 * client requests and pinned to `"lexical"` by the server when forwarding to Core.
 * @param {unknown} value
 * @returns {value is {query: string, top_k?: number, categories?: string[] | null}}
 */
export function validKnowledgeQueryRequest(value) {
  if (!plain(value)) return false;
  const keys = Object.keys(value);
  if (!Object.hasOwn(value, 'query') || keys.some(key => !CLIENT_REQUEST_KEYS.includes(key))) return false;
  if (!safeText(value.query, KNOWLEDGE_LIMITS.query) || value.query.trim().length === 0) return false;
  if (Object.hasOwn(value, 'top_k') && value.top_k !== undefined) {
    if (!Number.isSafeInteger(value.top_k) || value.top_k < KNOWLEDGE_LIMITS.topKMin || value.top_k > KNOWLEDGE_LIMITS.topKMax) {
      return false;
    }
  }
  if (Object.hasOwn(value, 'categories') && value.categories !== undefined && value.categories !== null) {
    if (!Array.isArray(value.categories) || value.categories.length > KNOWLEDGE_LIMITS.categories) return false;
    if (!value.categories.every(item => nonBlankNoControl(item, KNOWLEDGE_LIMITS.categoryLength))) return false;
  }
  return true;
}

/**
 * Build the upstream Core POST /v1/knowledge/query payload with server-fixed `mode: "lexical"`.
 * @param {{query: string, top_k?: number, categories?: string[] | null}} input
 */
export function buildUpstreamKnowledgeQueryBody(input) {
  /** @type {{query: string, mode: 'lexical', top_k?: number, categories?: string[]}} */
  const payload = { query: input.query, mode: 'lexical' };
  if (input.top_k !== undefined) payload.top_k = input.top_k;
  if (Array.isArray(input.categories)) payload.categories = [...input.categories];
  return payload;
}

/** @param {unknown} value @returns {boolean} */
function validProvenance(value) {
  if (!exactKeys(value, K.KnowledgeSourceProvenanceBody)) return false;
  return nullableNoControl(value.source_profile)
    && nullableNoControl(value.source_commit)
    && nullableNoControl(value.source_game_version)
    && nullableNoControl(value.source_resource_version)
    && nullableNoControl(value.source_changelist)
    && typeof value.terms_db_revision === 'string' && HEX64.test(value.terms_db_revision);
}

/** @param {unknown} value @param {number | null} queryScalars @returns {boolean} */
function validMatchedSpan(value, queryScalars) {
  if (!exactKeys(value, K.KnowledgeMatchedSpanBody)) return false;
  if (!count(value.start) || !count(value.end) || value.start >= value.end) return false;
  return queryScalars === null || value.end <= queryScalars;
}

/** @param {unknown} value @param {string} retrievalChannel @param {number | null} queryScalars @returns {boolean} */
function validMatchReason(value, retrievalChannel, queryScalars) {
  if (!exactKeys(value, K.KnowledgeMatchReasonBody)) return false;
  if (!includesStr(KNOWLEDGE_RETRIEVAL_CHANNELS, value.primary_channel) || value.primary_channel !== retrievalChannel) {
    return false;
  }
  if (!Array.isArray(value.channels) || value.channels.length < 1 || value.channels.length > KNOWLEDGE_RETRIEVAL_CHANNELS.length) {
    return false;
  }
  if (new Set(value.channels).size !== value.channels.length || value.channels[0] !== value.primary_channel) return false;
  if (!value.channels.every(ch => includesStr(KNOWLEDGE_RETRIEVAL_CHANNELS, ch))) return false;
  if (!includesStr(KNOWLEDGE_EVIDENCE_KINDS, value.evidence_kind)) return false;
  if (!Array.isArray(value.matched_spans) || !value.matched_spans.every(span => validMatchedSpan(span, queryScalars))) {
    return false;
  }
  if (typeof value.graph_boosted !== 'boolean') return false;
  if (!Array.isArray(value.anchor_entity_ids) || new Set(value.anchor_entity_ids).size !== value.anchor_entity_ids.length) {
    return false;
  }
  if (!value.anchor_entity_ids.every(id => nonBlankNoControl(id, 512))) return false;
  return value.graph_boosted ? value.anchor_entity_ids.length > 0 : value.anchor_entity_ids.length === 0;
}

/** @param {unknown} value @returns {boolean} */
function validContext(value) {
  return exactKeys(value, K.KnowledgeContextBody)
    && nonBlankNoControl(value.context_kind, 256)
    && safeNoControl(value.source_file, 1_024)
    && safeNoControl(value.text_key, 512)
    && safeText(value.zh_text, KNOWLEDGE_LIMITS.contextZhScalars)
    && safeText(value.en_text, KNOWLEDGE_LIMITS.contextEnScalars)
    && typeof value.truncated === 'boolean';
}

/** @param {unknown} value @returns {boolean} */
function validRelation(value) {
  return exactKeys(value, K.KnowledgeRelationBody)
    && nonBlankNoControl(value.relation_type, 256)
    && includesStr(KNOWLEDGE_RELATION_DIRECTIONS, value.direction)
    && nonBlankNoControl(value.related_entity_id, 512)
    && safeText(value.related_zh, 2_000)
    && safeText(value.related_en, 2_000)
    && safeNoControl(value.source_file, 1_024)
    && safeNoControl(value.evidence_key, 512);
}

/** @param {unknown} hit @param {boolean} expectK1 @param {number | null} queryScalars @returns {boolean} */
function validHit(hit, expectK1, queryScalars) {
  if (!plain(hit)) return false;
  const k1Count = K1_HIT_EXTRA_KEYS.filter(key => Object.hasOwn(hit, key)).length;
  if (expectK1 ? k1Count !== K1_HIT_EXTRA_KEYS.length : k1Count !== 0) return false;
  if (!exactKeys(hit, expectK1 ? K.KnowledgeHitBody : LEGACY_HIT_KEYS)) return false;
  if (!nonBlankNoControl(hit.entity_id, 512)) return false;
  if (!safeText(hit.source_surface, 2_000) || !safeText(hit.zh, 2_000) || !safeText(hit.en, 2_000)) return false;
  if (!nonBlankNoControl(hit.entity_type, 256)) return false;
  if (!includesStr(KNOWLEDGE_TRUST_TIERS, hit.trust_tier)) return false;
  if (!includesStr(KNOWLEDGE_RETRIEVAL_CHANNELS, hit.retrieval_channel)) return false;
  if (typeof hit.score !== 'number' || !Number.isFinite(hit.score) || hit.score < 0) return false;
  if (!safeText(hit.context_gloss, 4_000)) return false;
  if (hit.lock_eligible !== false) return false;
  if (!expectK1) return true;
  if (!safeNoControl(hit.source_file, 1_024) || !safeNoControl(hit.source_id, 512)) return false;
  if (!validMatchReason(hit.match_reason, hit.retrieval_channel, queryScalars)) return false;
  if (!Array.isArray(hit.contexts) || hit.contexts.length > KNOWLEDGE_LIMITS.contextsPerHit
    || !hit.contexts.every(validContext)) return false;
  return Array.isArray(hit.relations) && hit.relations.length <= KNOWLEDGE_LIMITS.relationsPerHit
    && hit.relations.every(validRelation);
}

/**
 * Core's abstain decision has to agree with what it returned: an abstention carries no references
 * and never claims a match, and a non-abstention claims `matched` with at least one hit.
 * @param {Record<string, any>} body
 * @returns {boolean}
 */
function validAbstainDecision(body) {
  if (typeof body.abstained !== 'boolean') return false;
  if (!includesStr(KNOWLEDGE_DECISION_REASONS, body.decision_reason)) return false;
  if (body.abstained) return body.decision_reason !== 'matched' && body.hits.length === 0;
  return body.decision_reason === 'matched' && body.hits.length > 0;
}

/**
 * Validate a Core POST /v1/knowledge/query response.
 * Exactly three complete shapes are accepted: the v0.17.0 legacy shape (4 top-level keys, 10 keys
 * per hit), the K1 full evidence shape (5 top-level keys, 15 keys per hit), and the K2 abstain
 * shape (K1 plus `abstained` and `decision_reason`, which selects it). Any partial/mixed shape is
 * rejected, so a Core that adds one new field without the other is a wire mismatch, not a guess.
 * @param {unknown} body
 * @param {{query?: string, top_k?: number}} [input]
 * @returns {boolean}
 */
export function validKnowledgeQueryResponse(body, input) {
  if (!plain(body)) return false;
  const hasK1 = Object.hasOwn(body, 'source_provenance');
  const abstains = Object.hasOwn(body, 'abstained') || Object.hasOwn(body, 'decision_reason');
  if (!exactKeys(body, abstains ? K.KnowledgeQueryResponseBody : hasK1 ? K1_RESPONSE_KEYS : LEGACY_RESPONSE_KEYS)) {
    return false;
  }
  if (!requestId(body.request_id)) return false;
  if (typeof body.knowledge_revision !== 'string' || !HEX64.test(body.knowledge_revision)) return false;
  if (body.mode_used !== 'lexical') return false;
  if (hasK1 && !validProvenance(body.source_provenance)) return false;
  const maxHits = input && input.top_k !== undefined ? input.top_k : (input ? KNOWLEDGE_LIMITS.defaultTopK : KNOWLEDGE_LIMITS.topKMax);
  if (!Array.isArray(body.hits) || body.hits.length > maxHits) return false;
  const queryScalars = typeof input?.query === 'string' ? scalarCount(input.query) : null;
  if (!body.hits.every(hit => validHit(hit, hasK1, queryScalars))) return false;
  return !abstains || validAbstainDecision(body);
}

/**
 * Rebuild a validated knowledge query response from whitelisted fields only, preserving the
 * v0.17.0 legacy shape, the K1 evidence shape, or the K2 abstain fields when Core sent them.
 * @param {Record<string, any>} body
 */
export function projectKnowledgeQueryResponse(body) {
  const hasK1 = Object.hasOwn(body, 'source_provenance');
  const hits = body.hits.map((/** @type {Record<string, any>} */ hit) => {
    const base = {
      entity_id: hit.entity_id,
      source_surface: hit.source_surface,
      zh: hit.zh,
      en: hit.en,
      entity_type: hit.entity_type,
      trust_tier: hit.trust_tier,
      retrieval_channel: hit.retrieval_channel,
      score: hit.score,
      context_gloss: hit.context_gloss,
      lock_eligible: false,
    };
    if (!hasK1) return base;
    return {
      ...base,
      source_file: hit.source_file,
      source_id: hit.source_id,
      match_reason: {
        primary_channel: hit.match_reason.primary_channel,
        channels: [...hit.match_reason.channels],
        evidence_kind: hit.match_reason.evidence_kind,
        matched_spans: hit.match_reason.matched_spans.map((/** @type {{start: number, end: number}} */ span) => ({
          start: span.start,
          end: span.end,
        })),
        graph_boosted: hit.match_reason.graph_boosted,
        anchor_entity_ids: [...hit.match_reason.anchor_entity_ids],
      },
      contexts: hit.contexts.map((/** @type {Record<string, any>} */ ctx) => ({
        context_kind: ctx.context_kind,
        source_file: ctx.source_file,
        text_key: ctx.text_key,
        zh_text: ctx.zh_text,
        en_text: ctx.en_text,
        truncated: ctx.truncated,
      })),
      relations: hit.relations.map((/** @type {Record<string, any>} */ rel) => ({
        relation_type: rel.relation_type,
        direction: rel.direction,
        related_entity_id: rel.related_entity_id,
        related_zh: rel.related_zh,
        related_en: rel.related_en,
        source_file: rel.source_file,
        evidence_key: rel.evidence_key,
      })),
    };
  });
  if (!hasK1) {
    return {
      request_id: body.request_id,
      knowledge_revision: body.knowledge_revision,
      mode_used: body.mode_used,
      hits,
    };
  }
  return {
    request_id: body.request_id,
    knowledge_revision: body.knowledge_revision,
    mode_used: body.mode_used,
    source_provenance: {
      source_profile: body.source_provenance.source_profile,
      source_commit: body.source_provenance.source_commit,
      source_game_version: body.source_provenance.source_game_version,
      source_resource_version: body.source_provenance.source_resource_version,
      source_changelist: body.source_provenance.source_changelist,
      terms_db_revision: body.source_provenance.terms_db_revision,
    },
    hits,
    ...(Object.hasOwn(body, 'abstained')
      ? { abstained: body.abstained, decision_reason: body.decision_reason }
      : {}),
  };
}

/** @param {unknown} value @param {number} expectedIndex @returns {boolean} */
function validPromptReferenceCall(value, expectedIndex) {
  if (!exactKeys(value, K.PromptReferenceCallBody)) return false;
  if (value.index !== expectedIndex) return false;
  if (!includesStr(PROMPT_CALL_ATTEMPT_KINDS, value.attempt_kind)) return false;
  if (!includesStr(PROMPT_CALL_OUTCOMES, value.outcome)) return false;
  return value.knowledge_revision === null
    || (typeof value.knowledge_revision === 'string' && HEX64.test(value.knowledge_revision));
}

/** @param {unknown} value @param {number} callCount @param {boolean} [allowUserMemoryKinds] @returns {boolean} */
function validPromptReferenceItem(value, callCount, allowUserMemoryKinds = true) {
  if (!exactKeys(value, K.PromptReferenceItemBody)) return false;
  const allowedKinds = allowUserMemoryKinds ? PROMPT_REFERENCE_KINDS : PROMPT_REFERENCE_KINDS_BASE;
  if (!includesStr(allowedKinds, value.kind)) return false;
  if (!safeText(value.source, 2_000) || !safeText(value.zh, 2_000) || !safeText(value.en, 2_000)) return false;
  if (!Array.isArray(value.call_indexes) || value.call_indexes.length < 1 || value.call_indexes.length > callCount) {
    return false;
  }
  for (let i = 0; i < value.call_indexes.length; i += 1) {
    const idx = value.call_indexes[i];
    if (!count(idx) || idx >= callCount) return false;
    if (i > 0 && idx <= value.call_indexes[i - 1]) return false;
  }
  if (value.kind === 'locked_term') {
    return value.category === null && value.entity_id === null && value.entity_type === null
      && value.trust_tier === null && value.retrieval_channel === null && value.gloss === null;
  }
  if (value.kind === 'dictionary_reference') {
    return (value.category === null || nonBlankNoControl(value.category, 256))
      && value.entity_id === null && value.entity_type === null
      && value.trust_tier === null && value.retrieval_channel === null && value.gloss === null;
  }
  if (value.kind === 'user_glossary') {
    return includesStr(USER_GLOSSARY_KINDS, value.category)
      && safeText(value.entity_id, USER_MEMORY_CONTEXT_LIMITS.termbaseId) && !UNICODE_BLANK.test(value.entity_id)
      && value.entity_type === null && value.trust_tier === null && value.retrieval_channel === null
      && (value.gloss === null || safeText(value.gloss, USER_MEMORY_CONTEXT_LIMITS.termbaseNote));
  }
  if (value.kind === 'memory_reference') {
    return includesStr(MEMORY_REFERENCE_MATCH_KINDS, value.category)
      && value.entity_id === null && value.entity_type === null
      && value.trust_tier === null && value.retrieval_channel === null && value.gloss === null;
  }
  return value.category === null
    && nonBlankNoControl(value.entity_id, 512)
    && nonBlankNoControl(value.entity_type, 256)
    && includesStr(KNOWLEDGE_TRUST_TIERS, value.trust_tier)
    && includesStr(KNOWLEDGE_RETRIEVAL_CHANNELS, value.retrieval_channel)
    && (value.gloss === null || safeText(value.gloss, 4_000));
}

/**
 * Strict validation of a Core K2 `prompt_references` object (`prompt-references-v1`).
 * @param {unknown} value
 * @param {{allowUserMemoryKinds?: boolean}} [options]
 * @returns {boolean}
 */
export function validPromptReferences(value, { allowUserMemoryKinds = true } = {}) {
  if (!exactKeys(value, K.PromptReferencesBody)) return false;
  if (typeof value.truncated !== 'boolean') return false;
  if (!Array.isArray(value.calls) || value.calls.length > KNOWLEDGE_LIMITS.promptReferenceCalls) return false;
  if (!Array.isArray(value.items) || value.items.length > KNOWLEDGE_LIMITS.promptReferenceItems) return false;
  if (!Array.isArray(value.knowledge_revisions) || value.knowledge_revisions.length > value.calls.length) return false;
  /** @type {string[]} */
  const expectedRevisions = [];
  for (let i = 0; i < value.calls.length; i += 1) {
    const call = value.calls[i];
    if (!validPromptReferenceCall(call, i)) return false;
    if (call.knowledge_revision !== null && !expectedRevisions.includes(call.knowledge_revision)) {
      expectedRevisions.push(call.knowledge_revision);
    }
  }
  if (value.knowledge_revisions.length !== expectedRevisions.length) return false;
  for (let i = 0; i < expectedRevisions.length; i += 1) {
    if (value.knowledge_revisions[i] !== expectedRevisions[i]) return false;
  }
  return value.items.every(item => validPromptReferenceItem(item, value.calls.length, allowUserMemoryKinds));
}

/**
 * Rebuild a validated `prompt_references` payload from whitelisted fields only.
 * @param {Record<string, any>} value
 */
export function projectPromptReferences(value) {
  return {
    calls: value.calls.map((/** @type {Record<string, any>} */ call) => ({
      index: call.index,
      attempt_kind: call.attempt_kind,
      outcome: call.outcome,
      knowledge_revision: call.knowledge_revision,
    })),
    items: value.items.map((/** @type {Record<string, any>} */ item) => ({
      kind: item.kind,
      source: item.source,
      zh: item.zh,
      en: item.en,
      category: item.category,
      entity_id: item.entity_id,
      entity_type: item.entity_type,
      trust_tier: item.trust_tier,
      retrieval_channel: item.retrieval_channel,
      gloss: item.gloss,
      call_indexes: [...item.call_indexes],
    })),
    knowledge_revisions: [...value.knowledge_revisions],
    truncated: value.truncated,
  };
}
