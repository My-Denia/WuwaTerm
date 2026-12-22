// @ts-check
// knowledge-inspect-v1 and translation-stream-v1 wire rules (Core PR #668).
// Pure and browser-safe: zero runtime .ts imports; every length is counted in Unicode scalars (Array.from), as Core does.

export const CAPABILITY_KNOWLEDGE_INSPECT = 'knowledge-inspect-v1';
export const CAPABILITY_TRANSLATION_STREAM = 'translation-stream-v1';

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

export const TRANSLATION_STREAM_SEGMENT_KINDS = Object.freeze(/** @type {const} */ ([
  'noop',
  'exact',
  'fuzzy',
  'llm',
  'dictionary_fallback',
]));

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

const CLIENT_REQUEST_KEYS = Object.freeze(['surface', 'direction', 'context_excerpt', 'include_examples', 'limit']);

/** Property-name sets of the Core OpenAPI wire schemas for knowledge-inspect-v1. */
export const KNOWLEDGE_INSPECT_WIRE_KEYS = Object.freeze({
  KnowledgeInspectRequestBody: Object.freeze(['surface', 'direction', 'context_excerpt', 'include_examples', 'limit']),
  KnowledgeInspectResponseBody: Object.freeze([
    'request_id',
    'surface',
    'provenance',
    'provenance_reason',
    'knowledge_status',
    'knowledge_revision',
    'official',
    'dossiers',
    'senses',
    'phrases',
    'relations',
    'examples',
    'examples_available',
    'truncated',
    'truncated_reason',
  ]),
  InspectDictionaryMetaBody: Object.freeze([
    'revision',
    'schema_version',
    'source_commit',
    'source_game_version',
  ]),
  InspectOfficialMatchBody: Object.freeze(['zh', 'en', 'ja', 'ko', 'category', 'dictionary']),
  InspectDossierRelationBody: Object.freeze(['relation_type', 'target', 'label_zh', 'label_en']),
  InspectDossierBody: Object.freeze([
    'card_id',
    'entity_id',
    'entity_type',
    'field_role',
    'zh',
    'zh_hant',
    'en',
    'pronoun',
    'summary',
    'relations',
  ]),
  InspectSenseBody: Object.freeze([
    'surface',
    'en_norm',
    'field_role',
    'key_family',
    'occurrence_count',
    'is_multi_translation',
    'is_multi_role',
  ]),
  InspectPhraseBody: Object.freeze(['phrase_zh', 'phrase_en', 'support', 'dice', 'pmi']),
  InspectRelationBody: Object.freeze([
    'relation_type',
    'direction',
    'related_entity_id',
    'related_zh',
    'related_en',
    'source_file',
  ]),
  InspectDialogueInfoBody: Object.freeze([
    'state_key',
    'speaker_zh',
    'speaker_en',
    'previous_zh',
    'previous_en',
    'following_zh',
    'following_en',
  ]),
  InspectExampleBody: Object.freeze(['text_key', 'zh', 'en', 'match_kind', 'dialogue']),
});

/** Property-name sets of the Core SSE event schemas for translation-stream-v1. */
export const TRANSLATION_STREAM_WIRE_KEYS = Object.freeze({
  TranslationStreamSegmentSpanBody: Object.freeze(['index', 'start', 'end']),
  TranslationStreamStartEventBody: Object.freeze([
    'request_id',
    'protocol_version',
    'direction',
    'total_segments',
    'segments',
  ]),
  TranslationStreamSegmentEventBody: Object.freeze([
    'index',
    'start',
    'end',
    'text',
    'kind',
    'dictionary_miss',
    'preview',
  ]),
  TranslationStreamProgressEventBody: Object.freeze([
    'completed_segments',
    'total_segments',
    'stage',
  ]),
  TranslationStreamErrorEventBody: Object.freeze([
    'request_id',
    'code',
    'message',
    'completed_segments',
    'retryable',
  ]),
});

const K = KNOWLEDGE_INSPECT_WIRE_KEYS;
const S = TRANSLATION_STREAM_WIRE_KEYS;
const HEX64 = /^[0-9a-f]{64}$/u;
const ISOLATED_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u;
const CONTROL = /[\u0000-\u001f\u007f]/u;
const TEXT_CONTROL = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/u;

/** @param {unknown} x @returns {x is Record<string, any>} */
function plain(x) { return Boolean(x) && typeof x === 'object' && !Array.isArray(x); }
/** @param {unknown} x @param {readonly string[]} keys @returns {x is Record<string, any>} */
function exactKeys(x, keys) {
  return plain(x) && Object.keys(x).length === keys.length && keys.every(key => Object.hasOwn(x, key));
}
/** @param {unknown} x @returns {x is number} */
function nonNegInt(x) { return Number.isSafeInteger(x) && /** @type {number} */ (x) >= 0; }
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
/** @param {unknown} x @param {number} [max] @returns {x is string | null} */
function nullableSafeText(x, max = 512) {
  return x === null || safeText(x, max);
}
/** @param {unknown} x @param {number} [max] @returns {x is string | null} */
function nullableNoControl(x, max = 256) {
  return x === null || (safeNoControl(x, max) && x.trim().length > 0);
}
/** @param {readonly string[]} list @param {unknown} value @returns {boolean} */
function includesStr(list, value) { return typeof value === 'string' && list.includes(value); }
/** @param {unknown} x @returns {x is string} */
function requestId(x) {
  return typeof x === 'string' && x.trim().length > 0 && x.length <= 256
    && !ISOLATED_SURROGATE.test(x) && !CONTROL.test(x);
}

/**
 * Validate a client POST /api/knowledge/inspect request payload.
 * Accepts only `surface`, optional `direction` (`en` | `zh` | `null`), optional
 * `context_excerpt` (`string | null`, <= 400 scalars), optional `include_examples` (`boolean`),
 * and optional `limit` (1..5).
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
  if (!plain(value)) return false;
  const keys = Object.keys(value);
  if (!Object.hasOwn(value, 'surface') || keys.some(key => !CLIENT_REQUEST_KEYS.includes(key))) return false;
  if (!safeText(value.surface, KNOWLEDGE_INSPECT_LIMITS.surface) || value.surface.trim().length === 0) return false;
  if (Object.hasOwn(value, 'direction') && value.direction !== undefined && value.direction !== null) {
    if (!includesStr(KNOWLEDGE_INSPECT_DIRECTIONS, value.direction)) return false;
  }
  if (Object.hasOwn(value, 'context_excerpt') && value.context_excerpt !== undefined && value.context_excerpt !== null) {
    if (!safeText(value.context_excerpt, KNOWLEDGE_INSPECT_LIMITS.contextExcerpt)) return false;
  }
  if (Object.hasOwn(value, 'include_examples') && value.include_examples !== undefined) {
    if (typeof value.include_examples !== 'boolean') return false;
  }
  if (Object.hasOwn(value, 'limit') && value.limit !== undefined) {
    if (
      !Number.isSafeInteger(value.limit)
      || value.limit < KNOWLEDGE_INSPECT_LIMITS.minExamples
      || value.limit > KNOWLEDGE_INSPECT_LIMITS.maxExamples
    ) {
      return false;
    }
  }
  return true;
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

/** @param {unknown} value @returns {boolean} */
function validDictionaryMeta(value) {
  return exactKeys(value, K.InspectDictionaryMetaBody)
    && typeof value.revision === 'string' && HEX64.test(value.revision)
    && nullableNoControl(value.schema_version)
    && nullableNoControl(value.source_commit)
    && nullableNoControl(value.source_game_version);
}

/** @param {unknown} value @returns {boolean} */
function validOfficialMatch(value) {
  return exactKeys(value, K.InspectOfficialMatchBody)
    && safeText(value.zh, 2_000) && value.zh.trim().length > 0
    && safeText(value.en, 2_000) && value.en.trim().length > 0
    && nullableSafeText(value.ja, 2_000)
    && nullableSafeText(value.ko, 2_000)
    && safeNoControl(value.category, 256)
    && validDictionaryMeta(value.dictionary);
}

/** @param {unknown} value @returns {boolean} */
function validDossierRelation(value) {
  return exactKeys(value, K.InspectDossierRelationBody)
    && safeNoControl(value.relation_type, 256)
    && safeText(value.target, 512)
    && safeText(value.label_zh, 512)
    && safeText(value.label_en, 512);
}

/** @param {unknown} value @returns {boolean} */
function validDossier(value) {
  return exactKeys(value, K.InspectDossierBody)
    && safeNoControl(value.card_id, 512)
    && safeNoControl(value.entity_id, 512)
    && safeNoControl(value.entity_type, 256)
    && safeNoControl(value.field_role, 256)
    && safeText(value.zh, 512)
    && safeText(value.zh_hant, 512)
    && safeText(value.en, 512)
    && safeText(value.pronoun, 128)
    && safeText(value.summary, 1_000)
    && Array.isArray(value.relations)
    && value.relations.length <= KNOWLEDGE_INSPECT_LIMITS.maxDossierRelations
    && value.relations.every(validDossierRelation);
}

/** @param {unknown} value @returns {boolean} */
function validSense(value) {
  return exactKeys(value, K.InspectSenseBody)
    && safeText(value.surface, 512)
    && safeText(value.en_norm, 512)
    && safeNoControl(value.field_role, 256)
    && safeNoControl(value.key_family, 256)
    && nonNegInt(value.occurrence_count)
    && typeof value.is_multi_translation === 'boolean'
    && typeof value.is_multi_role === 'boolean';
}

/** @param {unknown} value @returns {boolean} */
function validPhrase(value) {
  return exactKeys(value, K.InspectPhraseBody)
    && safeText(value.phrase_zh, 512)
    && safeText(value.phrase_en, 512)
    && nonNegInt(value.support)
    && typeof value.dice === 'number' && Number.isFinite(value.dice)
    && typeof value.pmi === 'number' && Number.isFinite(value.pmi);
}

/** @param {unknown} value @returns {boolean} */
function validInspectRelation(value) {
  return exactKeys(value, K.InspectRelationBody)
    && safeNoControl(value.relation_type, 256)
    && includesStr(KNOWLEDGE_INSPECT_RELATION_DIRECTIONS, value.direction)
    && safeNoControl(value.related_entity_id, 512)
    && safeText(value.related_zh, 512)
    && safeText(value.related_en, 512)
    && safeNoControl(value.source_file, 1_024);
}

/** @param {unknown} value @returns {boolean} */
function validDialogueInfo(value) {
  return exactKeys(value, K.InspectDialogueInfoBody)
    && safeNoControl(value.state_key, 256)
    && nullableSafeText(value.speaker_zh, 256)
    && nullableSafeText(value.speaker_en, 256)
    && nullableSafeText(value.previous_zh, 512)
    && nullableSafeText(value.previous_en, 512)
    && nullableSafeText(value.following_zh, 512)
    && nullableSafeText(value.following_en, 512);
}

/** @param {unknown} value @returns {boolean} */
function validExample(value) {
  return exactKeys(value, K.InspectExampleBody)
    && safeNoControl(value.text_key, 512)
    && safeText(value.zh, 1_000)
    && safeText(value.en, 1_000)
    && includesStr(KNOWLEDGE_INSPECT_EXAMPLE_MATCH_KINDS, value.match_kind)
    && (value.dialogue === null || validDialogueInfo(value.dialogue));
}

/**
 * Strictly validate a Core POST /v1/knowledge/inspect response.
 * @param {unknown} body
 * @param {{ limit?: number }} [input]
 * @returns {boolean}
 */
export function validKnowledgeInspectResponse(body, input) {
  if (!exactKeys(body, K.KnowledgeInspectResponseBody)) return false;
  if (!requestId(body.request_id)) return false;
  if (!safeText(body.surface, KNOWLEDGE_INSPECT_LIMITS.surface) || body.surface.trim().length === 0) return false;
  if (body.provenance !== null && !includesStr(KNOWLEDGE_INSPECT_PROVENANCES, body.provenance)) return false;
  if (!safeText(body.provenance_reason, 512)) return false;
  if (!includesStr(KNOWLEDGE_INSPECT_STATUSES, body.knowledge_status)) return false;
  if (body.knowledge_revision !== null && (typeof body.knowledge_revision !== 'string' || !HEX64.test(body.knowledge_revision))) {
    return false;
  }
  if (body.official !== null && !validOfficialMatch(body.official)) return false;
  if (body.official !== null && body.provenance !== 'official_confirmed') return false;
  if (body.provenance === null && (body.official !== null || body.knowledge_status !== 'unavailable')) return false;
  if (!Array.isArray(body.dossiers) || body.dossiers.length > KNOWLEDGE_INSPECT_LIMITS.maxDossiers || !body.dossiers.every(validDossier)) {
    return false;
  }
  if (!Array.isArray(body.senses) || body.senses.length > KNOWLEDGE_INSPECT_LIMITS.maxSenses || !body.senses.every(validSense)) {
    return false;
  }
  if (!Array.isArray(body.phrases) || body.phrases.length > KNOWLEDGE_INSPECT_LIMITS.maxPhrases || !body.phrases.every(validPhrase)) {
    return false;
  }
  if (!Array.isArray(body.relations) || body.relations.length > KNOWLEDGE_INSPECT_LIMITS.maxRelations || !body.relations.every(validInspectRelation)) {
    return false;
  }
  const maxExamples = input?.limit ?? KNOWLEDGE_INSPECT_LIMITS.maxExamples;
  if (!Array.isArray(body.examples) || body.examples.length > maxExamples || !body.examples.every(validExample)) {
    return false;
  }
  if (typeof body.examples_available !== 'boolean') return false;
  if (typeof body.truncated !== 'boolean') return false;
  if (body.truncated ? !includesStr(KNOWLEDGE_INSPECT_TRUNCATED_REASONS, body.truncated_reason) : body.truncated_reason !== null) {
    return false;
  }
  return true;
}

/**
 * Rebuild a validated POST /v1/knowledge/inspect response from whitelisted fields only.
 * @param {Record<string, any>} body
 */
export function projectKnowledgeInspectResponse(body) {
  return {
    request_id: body.request_id,
    surface: body.surface,
    provenance: body.provenance,
    provenance_reason: body.provenance_reason,
    knowledge_status: body.knowledge_status,
    knowledge_revision: body.knowledge_revision,
    official: body.official === null ? null : {
      zh: body.official.zh,
      en: body.official.en,
      ja: body.official.ja,
      ko: body.official.ko,
      category: body.official.category,
      dictionary: {
        revision: body.official.dictionary.revision,
        schema_version: body.official.dictionary.schema_version,
        source_commit: body.official.dictionary.source_commit,
        source_game_version: body.official.dictionary.source_game_version,
      },
    },
    dossiers: body.dossiers.map((/** @type {Record<string, any>} */ d) => ({
      card_id: d.card_id,
      entity_id: d.entity_id,
      entity_type: d.entity_type,
      field_role: d.field_role,
      zh: d.zh,
      zh_hant: d.zh_hant,
      en: d.en,
      pronoun: d.pronoun,
      summary: d.summary,
      relations: d.relations.map((/** @type {Record<string, any>} */ r) => ({
        relation_type: r.relation_type,
        target: r.target,
        label_zh: r.label_zh,
        label_en: r.label_en,
      })),
    })),
    senses: body.senses.map((/** @type {Record<string, any>} */ s) => ({
      surface: s.surface,
      en_norm: s.en_norm,
      field_role: s.field_role,
      key_family: s.key_family,
      occurrence_count: s.occurrence_count,
      is_multi_translation: s.is_multi_translation,
      is_multi_role: s.is_multi_role,
    })),
    phrases: body.phrases.map((/** @type {Record<string, any>} */ p) => ({
      phrase_zh: p.phrase_zh,
      phrase_en: p.phrase_en,
      support: p.support,
      dice: p.dice,
      pmi: p.pmi,
    })),
    relations: body.relations.map((/** @type {Record<string, any>} */ r) => ({
      relation_type: r.relation_type,
      direction: r.direction,
      related_entity_id: r.related_entity_id,
      related_zh: r.related_zh,
      related_en: r.related_en,
      source_file: r.source_file,
    })),
    examples: body.examples.map((/** @type {Record<string, any>} */ ex) => ({
      text_key: ex.text_key,
      zh: ex.zh,
      en: ex.en,
      match_kind: ex.match_kind,
      dialogue: ex.dialogue === null ? null : {
        state_key: ex.dialogue.state_key,
        speaker_zh: ex.dialogue.speaker_zh,
        speaker_en: ex.dialogue.speaker_en,
        previous_zh: ex.dialogue.previous_zh,
        previous_en: ex.dialogue.previous_en,
        following_zh: ex.dialogue.following_zh,
        following_en: ex.dialogue.following_en,
      },
    })),
    examples_available: body.examples_available,
    truncated: body.truncated,
    truncated_reason: body.truncated_reason,
  };
}

// ---- translation-stream-v1 SSE event validators and projectors ----

/**
 * Allows zero-length protected segments (`0 <= start <= end`).
 * @param {unknown} span
 * @returns {boolean}
 */
export function validStreamSegmentSpan(span) {
  return exactKeys(span, S.TranslationStreamSegmentSpanBody)
    && nonNegInt(span.index)
    && nonNegInt(span.start)
    && nonNegInt(span.end)
    && span.start <= span.end;
}

/** @param {unknown} value @returns {boolean} */
export function validTranslationStreamStartEvent(value) {
  return exactKeys(value, S.TranslationStreamStartEventBody)
    && requestId(value.request_id)
    && value.protocol_version === 1
    && includesStr(KNOWLEDGE_INSPECT_DIRECTIONS, value.direction)
    && Number.isSafeInteger(value.total_segments) && value.total_segments >= 1 && value.total_segments <= 256
    && Array.isArray(value.segments)
    && value.segments.length === value.total_segments
    && value.segments.every(validStreamSegmentSpan);
}

/** @param {Record<string, any>} value */
export function projectTranslationStreamStartEvent(value) {
  return {
    request_id: value.request_id,
    protocol_version: 1,
    direction: value.direction,
    total_segments: value.total_segments,
    segments: value.segments.map((/** @type {{index: number, start: number, end: number}} */ span) => ({
      index: span.index,
      start: span.start,
      end: span.end,
    })),
  };
}

/** @param {unknown} value @returns {boolean} */
export function validTranslationStreamSegmentEvent(value) {
  return exactKeys(value, S.TranslationStreamSegmentEventBody)
    && nonNegInt(value.index)
    && nonNegInt(value.start)
    && nonNegInt(value.end)
    && value.start <= value.end
    && typeof value.text === 'string' && value.text.length <= 60_000 && !TEXT_CONTROL.test(value.text)
    && includesStr(TRANSLATION_STREAM_SEGMENT_KINDS, value.kind)
    && typeof value.dictionary_miss === 'boolean'
    && value.preview === true;
}

/** @param {Record<string, any>} value */
export function projectTranslationStreamSegmentEvent(value) {
  return {
    index: value.index,
    start: value.start,
    end: value.end,
    text: value.text,
    kind: value.kind,
    dictionary_miss: value.dictionary_miss,
    preview: true,
  };
}

/** @param {unknown} value @returns {boolean} */
export function validTranslationStreamProgressEvent(value) {
  return exactKeys(value, S.TranslationStreamProgressEventBody)
    && nonNegInt(value.completed_segments)
    && Number.isSafeInteger(value.total_segments) && value.total_segments >= 1
    && value.completed_segments <= value.total_segments
    && safeNoControl(value.stage, 64) && value.stage.trim().length > 0;
}

/** @param {Record<string, any>} value */
export function projectTranslationStreamProgressEvent(value) {
  return {
    completed_segments: value.completed_segments,
    total_segments: value.total_segments,
    stage: value.stage,
  };
}

/** @param {unknown} value @returns {boolean} */
export function validTranslationStreamErrorEvent(value) {
  return exactKeys(value, S.TranslationStreamErrorEventBody)
    && requestId(value.request_id)
    && safeNoControl(value.code, 128) && value.code.trim().length > 0
    && safeText(value.message, 2_000)
    && nonNegInt(value.completed_segments)
    && typeof value.retryable === 'boolean';
}

/** @param {Record<string, any>} value */
export function projectTranslationStreamErrorEvent(value) {
  return {
    request_id: value.request_id,
    code: value.code,
    message: value.message,
    completed_segments: value.completed_segments,
    retryable: value.retryable,
  };
}
