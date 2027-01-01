// @ts-check
// knowledge-retrieval-v1 and prompt-references-v1 wire rules (Core ADR 0025, MY-18).
// Pure and browser-safe: zero runtime .ts imports; every length is counted in Unicode scalars (Array.from), as Core does.
import {
  isUnique,
  matches,
  scalarCount,
  schemaKeys,
  UNICODE_BLANK,
  z,
  zCount,
  zHex64,
  zNonBlankNoControl,
  zNonBlankSafeText,
  zNonNegNumber,
  zNullableNoControl,
  zRequestId,
  zSafeNoControl,
  zSafeText,
} from './wire-schema.js';

export const CAPABILITY_KNOWLEDGE_RETRIEVAL = 'knowledge-retrieval-v1';
export const CAPABILITY_PROMPT_REFERENCES = 'prompt-references-v1';
export const CAPABILITY_USER_MEMORY_CONTEXT = 'user-memory-context-v1';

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
  documentAnchorEntity: 60,
  documentAnchorRenderingSide: 60,
  memoryReferences: 3,
  memoryReferenceSide: 400,
});

/** Bounds of the character profiles a document request carries (Core ADR 0026). */
export const LONG_DOC_LEDGER_LIMITS = Object.freeze({
  documentAnchorEntityProfiles: 6,
  documentAnchorEntityProfileScalars: 180,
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

const REQUEST_SCHEMA = z.strictObject({
  query: zNonBlankSafeText(KNOWLEDGE_LIMITS.query),
  top_k: z.optional(z.int().check(z.gte(KNOWLEDGE_LIMITS.topKMin), z.lte(KNOWLEDGE_LIMITS.topKMax))),
  categories: z.optional(z.nullable(
    z.array(zNonBlankNoControl(KNOWLEDGE_LIMITS.categoryLength)).check(z.maxLength(KNOWLEDGE_LIMITS.categories)),
  )),
});

const PROVENANCE_SCHEMA = z.strictObject({
  source_profile: zNullableNoControl(),
  source_commit: zNullableNoControl(),
  source_game_version: zNullableNoControl(),
  source_resource_version: zNullableNoControl(),
  source_changelist: zNullableNoControl(),
  terms_db_revision: zHex64,
});

const MATCHED_SPAN_SCHEMA = z.strictObject({
  start: zCount,
  end: zCount,
}).check(z.refine((span) => span.start < span.end));

const MATCH_REASON_SCHEMA = z.strictObject({
  primary_channel: z.enum(KNOWLEDGE_RETRIEVAL_CHANNELS),
  channels: z.array(z.enum(KNOWLEDGE_RETRIEVAL_CHANNELS)).check(
    z.minLength(1),
    z.maxLength(KNOWLEDGE_RETRIEVAL_CHANNELS.length),
    z.refine(isUnique),
  ),
  evidence_kind: z.enum(KNOWLEDGE_EVIDENCE_KINDS),
  matched_spans: z.array(MATCHED_SPAN_SCHEMA),
  graph_boosted: z.boolean(),
  anchor_entity_ids: z.array(zNonBlankNoControl(512)).check(z.refine(isUnique)),
}).check(z.refine((reason) => (
  reason.channels[0] === reason.primary_channel
  && (reason.graph_boosted ? reason.anchor_entity_ids.length > 0 : reason.anchor_entity_ids.length === 0)
)));

const CONTEXT_SCHEMA = z.strictObject({
  context_kind: zNonBlankNoControl(256),
  source_file: zSafeNoControl(1_024),
  text_key: zSafeNoControl(512),
  zh_text: zSafeText(KNOWLEDGE_LIMITS.contextZhScalars),
  en_text: zSafeText(KNOWLEDGE_LIMITS.contextEnScalars),
  truncated: z.boolean(),
});

const RELATION_SCHEMA = z.strictObject({
  relation_type: zNonBlankNoControl(256),
  direction: z.enum(KNOWLEDGE_RELATION_DIRECTIONS),
  related_entity_id: zNonBlankNoControl(512),
  related_zh: zSafeText(2_000),
  related_en: zSafeText(2_000),
  source_file: zSafeNoControl(1_024),
  evidence_key: zSafeNoControl(512),
});

const HIT_SCHEMA = z.strictObject({
  entity_id: zNonBlankNoControl(512),
  source_surface: zSafeText(2_000),
  zh: zSafeText(2_000),
  en: zSafeText(2_000),
  entity_type: zNonBlankNoControl(256),
  trust_tier: z.enum(KNOWLEDGE_TRUST_TIERS),
  retrieval_channel: z.enum(KNOWLEDGE_RETRIEVAL_CHANNELS),
  score: zNonNegNumber,
  context_gloss: zSafeText(4_000),
  lock_eligible: z.literal(false),
  source_file: zSafeNoControl(1_024),
  source_id: zSafeNoControl(512),
  match_reason: MATCH_REASON_SCHEMA,
  contexts: z.array(CONTEXT_SCHEMA).check(z.maxLength(KNOWLEDGE_LIMITS.contextsPerHit)),
  relations: z.array(RELATION_SCHEMA).check(z.maxLength(KNOWLEDGE_LIMITS.relationsPerHit)),
}).check(z.refine((hit) => hit.match_reason.primary_channel === hit.retrieval_channel));

export const KNOWLEDGE_QUERY_SCHEMA = z.strictObject({
  request_id: zRequestId,
  knowledge_revision: zHex64,
  mode_used: z.literal('lexical'),
  source_provenance: PROVENANCE_SCHEMA,
  hits: z.array(HIT_SCHEMA),
  abstained: z.boolean(),
  decision_reason: z.enum(KNOWLEDGE_DECISION_REASONS),
}).check(z.refine((body) => (
  body.abstained
    ? body.decision_reason !== 'matched' && body.hits.length === 0
    : body.decision_reason === 'matched' && body.hits.length > 0
)));

const PROMPT_CALL_SCHEMA = z.strictObject({
  index: zCount,
  attempt_kind: z.enum(PROMPT_CALL_ATTEMPT_KINDS),
  outcome: z.enum(PROMPT_CALL_OUTCOMES),
  knowledge_revision: z.nullable(zHex64),
});

const zTermbaseId = zSafeText(USER_MEMORY_CONTEXT_LIMITS.termbaseId).check(
  z.refine((value) => !UNICODE_BLANK.test(value)),
);

const PROMPT_ITEM_SCHEMA = z.strictObject({
  kind: z.enum(PROMPT_REFERENCE_KINDS),
  source: zSafeText(2_000),
  zh: zSafeText(2_000),
  en: zSafeText(2_000),
  category: z.nullable(z.string()),
  entity_id: z.nullable(z.string()),
  entity_type: z.nullable(z.string()),
  trust_tier: z.nullable(z.enum(KNOWLEDGE_TRUST_TIERS)),
  retrieval_channel: z.nullable(z.enum(KNOWLEDGE_RETRIEVAL_CHANNELS)),
  gloss: z.nullable(zSafeText(4_000)),
  call_indexes: z.array(zCount).check(z.minLength(1)),
}).check(z.refine((item) => {
  for (let i = 1; i < item.call_indexes.length; i += 1) {
    if (item.call_indexes[i] <= item.call_indexes[i - 1]) return false;
  }
  const noKnowledge = item.entity_type === null && item.trust_tier === null && item.retrieval_channel === null;
  if (item.kind === 'locked_term') {
    return item.category === null && item.entity_id === null && noKnowledge && item.gloss === null;
  }
  if (item.kind === 'dictionary_reference') {
    return (item.category === null || matches(zNonBlankNoControl(256), item.category))
      && item.entity_id === null && noKnowledge && item.gloss === null;
  }
  if (item.kind === 'user_glossary') {
    return item.category !== null && /** @type {readonly string[]} */ (USER_GLOSSARY_KINDS).includes(item.category)
      && matches(zTermbaseId, item.entity_id) && noKnowledge
      && (item.gloss === null || matches(zSafeText(USER_MEMORY_CONTEXT_LIMITS.termbaseNote), item.gloss));
  }
  if (item.kind === 'memory_reference') {
    return item.category !== null && /** @type {readonly string[]} */ (MEMORY_REFERENCE_MATCH_KINDS).includes(item.category)
      && item.entity_id === null && noKnowledge && item.gloss === null;
  }
  return item.category === null
    && matches(zNonBlankNoControl(512), item.entity_id)
    && matches(zNonBlankNoControl(256), item.entity_type)
    && item.trust_tier !== null
    && item.retrieval_channel !== null;
}));

export const PROMPT_REFERENCES_SCHEMA = z.strictObject({
  calls: z.array(PROMPT_CALL_SCHEMA).check(z.maxLength(KNOWLEDGE_LIMITS.promptReferenceCalls)),
  items: z.array(PROMPT_ITEM_SCHEMA).check(z.maxLength(KNOWLEDGE_LIMITS.promptReferenceItems)),
  knowledge_revisions: z.array(zHex64),
  truncated: z.boolean(),
}).check(z.refine((body) => {
  /** @type {string[]} */
  const expectedRevisions = [];
  for (let i = 0; i < body.calls.length; i += 1) {
    const call = body.calls[i];
    if (call.index !== i) return false;
    if (call.knowledge_revision !== null && !expectedRevisions.includes(call.knowledge_revision)) {
      expectedRevisions.push(call.knowledge_revision);
    }
  }
  if (body.knowledge_revisions.length !== expectedRevisions.length) return false;
  for (let i = 0; i < expectedRevisions.length; i += 1) {
    if (body.knowledge_revisions[i] !== expectedRevisions[i]) return false;
  }
  return body.items.every((item) => item.call_indexes.length <= body.calls.length
    && item.call_indexes[item.call_indexes.length - 1] < body.calls.length);
}));

/** Property-name sets of the Core OpenAPI wire schemas for knowledge query, prompt references, and translation context. */
export const KNOWLEDGE_WIRE_KEYS = Object.freeze({
  KnowledgeQueryRequestBody: Object.freeze(['query', 'top_k', 'mode', 'categories']),
  KnowledgeQueryResponseBody: schemaKeys(KNOWLEDGE_QUERY_SCHEMA),
  KnowledgeSourceProvenanceBody: schemaKeys(PROVENANCE_SCHEMA),
  KnowledgeHitBody: schemaKeys(HIT_SCHEMA),
  KnowledgeMatchReasonBody: schemaKeys(MATCH_REASON_SCHEMA),
  KnowledgeMatchedSpanBody: schemaKeys(MATCHED_SPAN_SCHEMA),
  KnowledgeContextBody: schemaKeys(CONTEXT_SCHEMA),
  KnowledgeRelationBody: schemaKeys(RELATION_SCHEMA),
  PromptReferencesBody: schemaKeys(PROMPT_REFERENCES_SCHEMA),
  PromptReferenceCallBody: schemaKeys(PROMPT_CALL_SCHEMA),
  PromptReferenceItemBody: schemaKeys(PROMPT_ITEM_SCHEMA),
});

/**
 * Validate a client POST /api/knowledge/query payload.
 * Only `query`, optional `top_k`, and optional `categories` are accepted; `mode` is rejected on
 * client requests and pinned to `"lexical"` by the server when forwarding to Core.
 * @param {unknown} value
 * @returns {value is {query: string, top_k?: number, categories?: string[] | null}}
 */
export function validKnowledgeQueryRequest(value) {
  return matches(REQUEST_SCHEMA, value);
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

/**
 * Validate a Core POST /v1/knowledge/query response: the source provenance, evidence-bearing hits and the abstain decision.
 * @param {unknown} body
 * @param {{query?: string, top_k?: number}} [input]
 * @returns {boolean}
 */
export function validKnowledgeQueryResponse(body, input) {
  if (!matches(KNOWLEDGE_QUERY_SCHEMA, body)) return false;
  const parsed = /** @type {any} */ (body);
  const maxHits = input && input.top_k !== undefined ? input.top_k : (input ? KNOWLEDGE_LIMITS.defaultTopK : KNOWLEDGE_LIMITS.topKMax);
  if (parsed.hits.length > maxHits) return false;
  const queryScalars = typeof input?.query === 'string' ? scalarCount(input.query) : null;
  return queryScalars === null || parsed.hits.every((/** @type {any} */ hit) => hit.match_reason.matched_spans.every(
    (/** @type {{ end: number }} */ span) => span.end <= queryScalars,
  ));
}

/**
 * Strict validation of a Core K2 `prompt_references` object (`prompt-references-v1`).
 * @param {unknown} value
 * @param {{allowUserMemoryKinds?: boolean}} [options]
 * @returns {boolean}
 */
export function validPromptReferences(value, { allowUserMemoryKinds = true } = {}) {
  if (!matches(PROMPT_REFERENCES_SCHEMA, value)) return false;
  if (allowUserMemoryKinds) return true;
  return /** @type {any} */ (value).items.every((/** @type {{ kind: string }} */ item) => (
    /** @type {readonly string[]} */ (PROMPT_REFERENCE_KINDS_BASE).includes(item.kind)
  ));
}
