// @ts-check
// knowledge-inspect-v1 wire rules (Core PR #668).
// Pure and browser-safe: zero runtime .ts imports; every length is counted in Unicode scalars (Array.from), as Core does.
import {
  matches,
  schemaKeys,
  z,
  zCount,
  zFiniteNumber,
  zHex64,
  zNonBlankSafeText,
  zNullableNoControl,
  zNullableSafeText,
  zRequestId,
  zSafeNoControl,
  zSafeText,
} from './wire-schema.js';

export const CAPABILITY_KNOWLEDGE_INSPECT = 'knowledge-inspect-v1';

export const KNOWLEDGE_INSPECT_PROVENANCES = Object.freeze(/** @type {const} */ ([
  'official_confirmed',
  'retrieval_candidate',
  'unrecorded_model',
]));

export const KNOWLEDGE_INSPECT_STATUSES = Object.freeze(/** @type {const} */ ([
  'available',
  'corpus_free',
  'unavailable',
]));

export const KNOWLEDGE_INSPECT_DIRECTIONS = Object.freeze(/** @type {const} */ (['en', 'zh']));
export const KNOWLEDGE_INSPECT_RELATION_DIRECTIONS = Object.freeze(/** @type {const} */ (['outgoing', 'incoming']));
export const KNOWLEDGE_INSPECT_EXAMPLE_MATCH_KINDS = Object.freeze(/** @type {const} */ (['exact', 'linked', 'fts']));
export const KNOWLEDGE_INSPECT_TRUNCATED_REASONS = Object.freeze(/** @type {const} */ (['byte_limit']));

export const KNOWLEDGE_INSPECT_LIMITS = Object.freeze({
  surface: 200,
  contextExcerpt: 400,
  minExamples: 1,
  maxExamples: 5,
  defaultExamples: 3,
  requestBytes: 32_768,
  responseBytes: 16_384,
  maxDossiers: 8,
  maxDossierRelations: 12,
  maxSenses: 12,
  maxPhrases: 12,
  maxRelations: 16,
});

const REQUEST_SCHEMA = z.strictObject({
  surface: zNonBlankSafeText(KNOWLEDGE_INSPECT_LIMITS.surface),
  direction: z.optional(z.nullable(z.enum(KNOWLEDGE_INSPECT_DIRECTIONS))),
  context_excerpt: z.optional(z.nullable(zSafeText(KNOWLEDGE_INSPECT_LIMITS.contextExcerpt))),
  include_examples: z.optional(z.boolean()),
  limit: z.optional(z.int().check(
    z.gte(KNOWLEDGE_INSPECT_LIMITS.minExamples),
    z.lte(KNOWLEDGE_INSPECT_LIMITS.maxExamples),
  )),
});

const DICTIONARY_META_SCHEMA = z.strictObject({
  revision: zHex64,
  schema_version: zNullableNoControl(),
  source_commit: zNullableNoControl(),
  source_game_version: zNullableNoControl(),
});

const OFFICIAL_MATCH_SCHEMA = z.strictObject({
  zh: zNonBlankSafeText(2_000),
  en: zNonBlankSafeText(2_000),
  ja: zNullableSafeText(2_000),
  ko: zNullableSafeText(2_000),
  category: zSafeNoControl(256),
  dictionary: DICTIONARY_META_SCHEMA,
});

const DOSSIER_RELATION_SCHEMA = z.strictObject({
  relation_type: zSafeNoControl(256),
  target: zSafeText(512),
  label_zh: zSafeText(512),
  label_en: zSafeText(512),
});

const DOSSIER_SCHEMA = z.strictObject({
  card_id: zSafeNoControl(512),
  entity_id: zSafeNoControl(512),
  entity_type: zSafeNoControl(256),
  field_role: zSafeNoControl(256),
  zh: zSafeText(512),
  zh_hant: zSafeText(512),
  en: zSafeText(512),
  pronoun: zSafeText(128),
  summary: zSafeText(1_000),
  relations: z.array(DOSSIER_RELATION_SCHEMA).check(z.maxLength(KNOWLEDGE_INSPECT_LIMITS.maxDossierRelations)),
});

const SENSE_SCHEMA = z.strictObject({
  surface: zSafeText(512),
  en_norm: zSafeText(512),
  field_role: zSafeNoControl(256),
  key_family: zSafeNoControl(256),
  occurrence_count: zCount,
  is_multi_translation: z.boolean(),
  is_multi_role: z.boolean(),
});

const PHRASE_SCHEMA = z.strictObject({
  phrase_zh: zSafeText(512),
  phrase_en: zSafeText(512),
  support: zCount,
  dice: zFiniteNumber,
  pmi: zFiniteNumber,
});

const RELATION_SCHEMA = z.strictObject({
  relation_type: zSafeNoControl(256),
  direction: z.enum(KNOWLEDGE_INSPECT_RELATION_DIRECTIONS),
  related_entity_id: zSafeNoControl(512),
  related_zh: zSafeText(512),
  related_en: zSafeText(512),
  source_file: zSafeNoControl(1_024),
});

const DIALOGUE_INFO_SCHEMA = z.strictObject({
  state_key: zSafeNoControl(256),
  speaker_zh: zNullableSafeText(256),
  speaker_en: zNullableSafeText(256),
  previous_zh: zNullableSafeText(512),
  previous_en: zNullableSafeText(512),
  following_zh: zNullableSafeText(512),
  following_en: zNullableSafeText(512),
});

const EXAMPLE_SCHEMA = z.strictObject({
  text_key: zSafeNoControl(512),
  zh: zSafeText(1_000),
  en: zSafeText(1_000),
  match_kind: z.enum(KNOWLEDGE_INSPECT_EXAMPLE_MATCH_KINDS),
  dialogue: z.nullable(DIALOGUE_INFO_SCHEMA),
});

export const KNOWLEDGE_INSPECT_SCHEMA = z.strictObject({
  request_id: zRequestId,
  surface: zNonBlankSafeText(KNOWLEDGE_INSPECT_LIMITS.surface),
  provenance: z.nullable(z.enum(KNOWLEDGE_INSPECT_PROVENANCES)),
  provenance_reason: zSafeText(512),
  knowledge_status: z.enum(KNOWLEDGE_INSPECT_STATUSES),
  knowledge_revision: z.nullable(zHex64),
  official: z.nullable(OFFICIAL_MATCH_SCHEMA),
  dossiers: z.array(DOSSIER_SCHEMA).check(z.maxLength(KNOWLEDGE_INSPECT_LIMITS.maxDossiers)),
  senses: z.array(SENSE_SCHEMA).check(z.maxLength(KNOWLEDGE_INSPECT_LIMITS.maxSenses)),
  phrases: z.array(PHRASE_SCHEMA).check(z.maxLength(KNOWLEDGE_INSPECT_LIMITS.maxPhrases)),
  relations: z.array(RELATION_SCHEMA).check(z.maxLength(KNOWLEDGE_INSPECT_LIMITS.maxRelations)),
  examples: z.array(EXAMPLE_SCHEMA),
  examples_available: z.boolean(),
  truncated: z.boolean(),
  truncated_reason: z.nullable(z.enum(KNOWLEDGE_INSPECT_TRUNCATED_REASONS)),
}).check(z.refine((body) => (
  (body.official === null || body.provenance === 'official_confirmed')
  && (body.provenance !== null || (body.official === null && body.knowledge_status === 'unavailable'))
  && (body.truncated ? body.truncated_reason !== null : body.truncated_reason === null)
)));

/** Property-name sets of the Core OpenAPI wire schemas for knowledge-inspect-v1. */
export const KNOWLEDGE_INSPECT_WIRE_KEYS = Object.freeze({
  KnowledgeInspectRequestBody: schemaKeys(REQUEST_SCHEMA),
  KnowledgeInspectResponseBody: schemaKeys(KNOWLEDGE_INSPECT_SCHEMA),
  InspectDictionaryMetaBody: schemaKeys(DICTIONARY_META_SCHEMA),
  InspectOfficialMatchBody: schemaKeys(OFFICIAL_MATCH_SCHEMA),
  InspectDossierRelationBody: schemaKeys(DOSSIER_RELATION_SCHEMA),
  InspectDossierBody: schemaKeys(DOSSIER_SCHEMA),
  InspectSenseBody: schemaKeys(SENSE_SCHEMA),
  InspectPhraseBody: schemaKeys(PHRASE_SCHEMA),
  InspectRelationBody: schemaKeys(RELATION_SCHEMA),
  InspectDialogueInfoBody: schemaKeys(DIALOGUE_INFO_SCHEMA),
  InspectExampleBody: schemaKeys(EXAMPLE_SCHEMA),
});

/**
 * Validate a client POST /api/knowledge/inspect request payload.
 * @param {unknown} value
 * @returns {value is {
 *   surface: string,
 *   direction?: 'en' | 'zh' | null,
 *   context_excerpt?: string | null,
 *   include_examples?: boolean,
 *   limit?: number,
 * }}
 */
export function validKnowledgeInspectRequest(value) {
  return matches(REQUEST_SCHEMA, value);
}

/**
 * Build the whitelisted upstream Core POST /v1/knowledge/inspect request body.
 * @param {{
 *   surface: string,
 *   direction?: 'en' | 'zh' | null,
 *   context_excerpt?: string | null,
 *   include_examples?: boolean,
 *   limit?: number,
 * }} input
 */
export function buildUpstreamKnowledgeInspectBody(input) {
  /** @type {Record<string, unknown>} */
  const payload = { surface: input.surface };
  if (input.direction !== undefined) payload.direction = input.direction;
  if (input.context_excerpt !== undefined) payload.context_excerpt = input.context_excerpt;
  if (input.include_examples !== undefined) payload.include_examples = input.include_examples;
  if (input.limit !== undefined) payload.limit = input.limit;
  return payload;
}

/**
 * Strictly validate a Core POST /v1/knowledge/inspect response.
 * @param {unknown} body
 * @param {{ limit?: number }} [input]
 * @returns {body is import('./inspect-contract').InspectDisplay}
 */
export function validKnowledgeInspectResponse(body, input) {
  if (!matches(KNOWLEDGE_INSPECT_SCHEMA, body)) return false;
  const maxExamples = input?.limit ?? KNOWLEDGE_INSPECT_LIMITS.maxExamples;
  return /** @type {any} */ (body).examples.length <= maxExamples;
}
