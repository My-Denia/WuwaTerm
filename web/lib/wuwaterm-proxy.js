import { inferAutoTranslationDirection } from './direction.js';
import { FRAME_SEPARATOR } from './sse-frame.js';
import { admitRequest, chargeCharacters, chargeUnit, configuredUpstream, coreAuth, sensitiveToUpstream, unitFits } from './hosted-core.js';
import {
  CAPABILITY_DOCUMENT_TRANSLATION,
  decodeDocumentFrame,
  LLM_FAILURE_DETAILS,
  pendingDocument,
  TRANSLATION_RUN_HEADER,
  DOCUMENT_CONTENT,
  documentSource,
} from './document-wire.js';
import { boundedText, nonEmptyString, retryAfterSeconds, SEGMENT_LIMIT } from './wire-text.js';
import { pickWire, wireShape } from './wire-pick.js';
export { configuredUpstream, runtimeEnvironment } from './hosted-core.js';
import { MAX_CHOICES, MAX_V4_CHOICES, REASON_VALUES, REASON_VALUES_V5, validAlignments, validReport } from './manuscript.js';
import { revisionOf } from './review-report.js';
import {
  CAPABILITY_DICTIONARY_IDENTITY,
  CAPABILITY_KNOWLEDGE_RETRIEVAL,
  CAPABILITY_SEMANTIC_REVIEW,
  CAPABILITIES_SHAPE,
  SEMANTIC_REVIEW_SHAPE,
  projectCapabilities,
  validCapabilitiesResponse,
  validSemanticReviewRequest,
  validSemanticReviewResponse,
  verifySemanticReviewIdentity,
} from './semantic-review.js';
import {
  KNOWLEDGE_LIMITS,
  KNOWLEDGE_QUERY_SHAPE,
  buildUpstreamKnowledgeQueryBody,
  validKnowledgeQueryRequest,
  validKnowledgeQueryResponse,
} from './knowledge-query.js';
import {
  CAPABILITY_KNOWLEDGE_INSPECT,
  KNOWLEDGE_INSPECT_LIMITS,
  KNOWLEDGE_INSPECT_SHAPE,
  buildUpstreamKnowledgeInspectBody,
  validKnowledgeInspectRequest,
  validKnowledgeInspectResponse,
} from './knowledge-inspect.js';
import {
  CAPABILITY_LOCALIZED_TERMS,
  CAPABILITY_LOCALIZED_TERMS_CANDIDATES,
  LOCALIZED_TERM_CANDIDATES_SHAPE,
  LOCALIZED_TERM_LIMITS,
  LOCALIZED_TERMS_SHAPE,
  isLocalizedMatchMode,
  isLocalizedSourceLang,
  validLocalizedTermCandidatesBody,
  validLocalizedTermLimit,
  validLocalizedTermQuery,
  validLocalizedTermsBody,
} from './localized-terms.js';
import {
  CAPABILITY_OFFICIAL_TERM_COLLISIONS,
  OFFICIAL_COLLISION_LIMITS,
  OFFICIAL_COLLISIONS_SHAPE,
  validOfficialCollisionsRequest,
  validOfficialCollisionsResponse,
} from './official-collisions.js';
import {
  CAPABILITY_STRUCTURE_CHECK,
  STRUCTURE_CHECK_SHAPE,
  STRUCTURE_LIMITS,
  validStructureCheckRequest,
  validStructureCheckResponse,
} from './structure-check.js';
import {
  CAPABILITY_TARGETED_REPAIR,
  CAPABILITY_TARGETED_REVIEW,
  TARGETED_REPAIR_LIMITS,
  TARGETED_REPAIR_SHAPE,
  TARGETED_REVIEW_LIMITS,
  TARGETED_REVIEW_SHAPE,
  validTargetedRepairRequest,
  validTargetedRepairResponse,
  validTargetedReviewRequest,
  validTargetedReviewResponse,
  verifyTargetedRepairIdentity,
} from './targeted-review.js';

const MAX_UPSTREAM_BYTES = 65_536;
const MAX_SITE_REQUEST_BYTES = 32_768;
// Only /api/documents/translations: the whole manuscript travels with every request, up to Core's own limit for that route.
const MAX_SITE_DOCUMENT_REQUEST_BYTES = 4 * 1024 * 1024;
// Only /api/reviews: a dense review-v2 request (up to 128 resolutions) is larger than the 32 KiB every other endpoint allows.
const MAX_SITE_REVIEW_REQUEST_BYTES = 65_536;
// Opt-in review-v2 features a client asks for in X-WuwaTerm-Review-Features (comma-separated, any order, no repeats):
// dense-128 raises the per-request resolutions and returned findings from 32 to 128, reason-v1 lets a not_evaluated finding carry a
// reason, and ambiguous-mention-v1 (only with reason-v1, as Core requires) reports unsettled one-character names as not_evaluated
// findings with the reason `ambiguous_mention`. A request without the header, and every review-v1 request, keeps the
// 32/32/seven-key behaviour.
const REVIEW_FEATURES_HEADER = 'x-wuwaterm-review-features';
const REVIEW_FEATURE_TOKENS = Object.freeze(['dense-128', 'reason-v1', 'ambiguous-mention-v1']);
const NO_REVIEW_FEATURES = Object.freeze({ dense: false, reason: false, ambiguous: false });
/** @param {string} token @param {{dense: boolean, reason: boolean, ambiguous: boolean}} features */
const featureOn = (token, features) => (token === 'dense-128' ? features.dense : token === 'reason-v1' ? features.reason : features.ambiguous);
const JSON_HEADERS = Object.freeze({
  'cache-control': 'no-store',
  'content-type': 'application/json; charset=utf-8',
  'x-robots-tag': 'noindex, nofollow, noarchive',
});
const STREAM_HEADERS = Object.freeze({
  'cache-control': 'no-store',
  'content-type': 'text/event-stream; charset=utf-8',
  'x-accel-buffering': 'no',
  'x-robots-tag': 'noindex, nofollow, noarchive',
});
const MAX_SSE_FRAME_BYTES = 131_072;
// A full-manuscript multi-unit stream (up to 200k source scalars + optional prompt_references) can span several MiB.
const MAX_SSE_TOTAL_BYTES = 8 * 1024 * 1024;
const DOCUMENT_STREAM_TIMEOUT_MS = 600_000;
const DOCUMENT_STREAM_IDLE_TIMEOUT_MS = 90_000;

const ERROR_STATUSES = Object.freeze({
  site_not_configured: 503,
  site_invalid_request: 400,
  site_request_too_large: 413,
  upstream_timeout: 504,
  upstream_unauthorized: 401,
  upstream_forbidden: 403,
  upstream_not_found: 502,
  upstream_rate_limited: 429,
  upstream_unavailable: 503,
  upstream_redirect: 502,
  upstream_invalid_content_type: 502,
  upstream_response_too_large: 502,
  upstream_invalid_json: 502,
  upstream_schema_mismatch: 502,
  upstream_network_error: 502,
  invalid_request: 400,
  payload_too_large: 413,
  input_too_long: 422,
  llm_unavailable: 503,
  llm_budget_exhausted: 503,
  dictionary_identity_unavailable: 503,
  knowledge_inspect_unavailable: 503,
  knowledge_unavailable: 503,
  localized_terms_unavailable: 503,
  official_collisions_unavailable: 503,
  semantic_review_unavailable: 503,
  structure_check_unavailable: 503,
  targeted_review_unavailable: 503,
  targeted_repair_unavailable: 503,
  document_translation_unavailable: 503,
  done_misaligned: 422,
});

// The Core statuses whose JSON error body carries a code the client sees, mapped by `projectApiError`; every other status keeps the
// coarse mapping below.
const PROJECTED_ERROR_STATUSES = Object.freeze([400, 401, 403, 413, 422, 429, 500, 503, 504]);

const API_ERROR_CODES = new Set([
  'unauthorized', 'forbidden', 'rate_limited', 'payload_too_large',
  'invalid_request', 'input_too_long', 'llm_unavailable',
  'llm_budget_exhausted', 'knowledge_unavailable', 'localized_terms_unavailable', 'internal', 'done_misaligned',
]);

function jsonResponse(status, body, extraHeaders) {
  return new Response(JSON.stringify(body), { status, headers: extraHeaders ? { ...JSON_HEADERS, ...extraHeaders } : JSON_HEADERS });
}

// The features a client asked for: `{dense, reason, ambiguous}`, or null when the header holds an unknown or repeated token, an
// empty item, ambiguous-mention-v1 without reason-v1, or tokens at all on anything but a review-v2 request. A missing or blank
// header asks for none.
function parseReviewFeatures(headerValue, reviewVersion) {
  if (headerValue === null || headerValue.trim() === '') return NO_REVIEW_FEATURES;
  const tokens = headerValue.split(',').map((token) => token.trim());
  if (reviewVersion !== 'review-v2' || tokens.some((token) => !REVIEW_FEATURE_TOKENS.includes(token))
    || new Set(tokens).size !== tokens.length) return null;
  const features = { dense: tokens.includes('dense-128'), reason: tokens.includes('reason-v1'), ambiguous: tokens.includes('ambiguous-mention-v1') };
  return features.ambiguous && !features.reason ? null : features;
}
const normalizeReviewFeatures = (features) => ({
  dense: features?.dense === true, reason: features?.reason === true, ambiguous: features?.ambiguous === true,
});
// The header value for a feature set, in the fixed token order; null when it asks for nothing.
function reviewFeatureTokens(features) {
  const tokens = REVIEW_FEATURE_TOKENS.filter((token) => featureOn(token, features));
  return tokens.length ? tokens.join(',') : null;
}
// What the upstream confirmed of what was asked: its echoed tokens, minus anything not asked for or unknown, in the fixed order.
function honoredReviewFeatures(headerValue, asked) {
  if (headerValue === null) return null;
  const echoed = new Set(headerValue.split(',').map((token) => token.trim()));
  const honored = REVIEW_FEATURE_TOKENS.filter((token) => echoed.has(token) && featureOn(token, asked));
  return honored.length ? honored.join(',') : null;
}

function exposeLlmDetail(environment) {
  return environment?.WUWATERM_RUNTIME_MODE === 'selfhost' || environment?.WUWATERM_RUNTIME_MODE === 'local';
}

function errorResponse(reason, requestId, detail) {
  const body = { status: 'unavailable', reason };
  if (boundedText(requestId)) body.request_id = requestId;
  if (typeof detail === 'string' && LLM_FAILURE_DETAILS.includes(detail)) body.detail = detail;
  return jsonResponse(ERROR_STATUSES[reason] ?? 502, body);
}

function nullableText(value) {
  return value === null || boundedText(value);
}

function plainObject(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function exactKeys(value, keys) {
  return Object.keys(value).sort().join('\u0000') === [...keys].sort().join('\u0000');
}

const META_SHAPE = wireShape([
  'api_version', 'llm_configured', 'request_id', 'schema_version', 'service_version', 'source_changelist',
  'source_commit', 'source_game_version', 'source_profile', 'source_resource_version', 'term_count',
]);

function validMetaBody(value) {
  return plainObject(value)
    && boundedText(value.api_version, 128)
    && boundedText(value.service_version, 128)
    && Number.isInteger(value.term_count)
    && value.term_count >= 0
    && boundedText(value.request_id)
    && typeof value.llm_configured === 'boolean'
    && nullableText(value.schema_version)
    && nullableText(value.source_profile)
    && nullableText(value.source_commit)
    && nullableText(value.source_game_version)
    && nullableText(value.source_resource_version)
    && nullableText(value.source_changelist);
}

const DICTIONARY_SHAPE = wireShape([
  'request_id', 'revision', 'schema_version', 'source_commit', 'source_game_version', 'term_count',
]);

function validDictionaryBody(value) {
  return plainObject(value)
    && typeof value.revision === 'string'
    && /^[0-9a-f]{64}$/u.test(value.revision)
    && nullableText(value.schema_version)
    && nullableText(value.source_commit)
    && nullableText(value.source_game_version)
    && Number.isInteger(value.term_count)
    && value.term_count >= 0
    && boundedText(value.request_id);
}

const TERMS_SHAPE = wireShape(['matches', 'query', 'request_id'], {
  matches: wireShape(['category', 'en', 'reason', 'score', 'zh']),
});

function validTermMatch(value) {
  return plainObject(value)
    && boundedText(value.zh, 2_000)
    && boundedText(value.en, 2_000)
    && boundedText(value.category, 256)
    && Number.isFinite(value.score)
    && value.score >= 0
    && value.score <= 100
    && boundedText(value.reason, 256);
}

function validTermsBody(value) {
  return plainObject(value)
    && boundedText(value.query, 4_096)
    && Array.isArray(value.matches)
    && value.matches.length <= 5
    && value.matches.every(validTermMatch)
    && boundedText(value.request_id);
}

// The Core review report as this Web reads it. `review-v1` has no matcher basis, candidate ids or finding reasons.
function reviewShape(v2) {
  const only = (key) => (v2 ? [key] : []);
  const span = wireShape(['end', 'start', 'text']);
  return wireShape([
    'coverage', 'dictionary', 'findings', 'request_id', 'rule_version', 'source_revision', 'target_revision', 'truncated',
    ...only('matcher_revision'),
  ], {
    dictionary: wireShape(['schema_version', 'source_commit', 'term_count', ...only('revision')]),
    coverage: wireShape(['evaluated', 'not_evaluated', 'rules']),
    findings: wireShape([
      'candidates', 'candidates_truncated', 'id', 'rule_id', 'source_span', 'target_span', 'verdict', ...only('reason'),
    ], {
      source_span: span,
      target_span: span,
      candidates: wireShape(['category', 'en', 'sources', 'zh', ...only('candidate_id')], {
        sources: wireShape(['source_file', 'source_id']),
      }),
    }),
  });
}
const REVIEW_V1_SHAPE = reviewShape(false);
const REVIEW_V2_SHAPE = reviewShape(true);

function validReviewSpan(value, haystack) {
  if (value === null) return true;
  if (!plainObject(value)) return false;
  if (!Number.isInteger(value.start) || !Number.isInteger(value.end) || value.start < 0 || value.end < value.start) return false;
  if (typeof value.text !== 'string' || value.text.length > 8_000) return false;
  const scalars = Array.from(haystack);
  if (value.end > scalars.length) return false;
  return scalars.slice(value.start, value.end).join('') === value.text;
}

function validReviewSource(value) {
  return plainObject(value)
    && boundedText(value.source_file, 4_096)
    && boundedText(value.source_id, 1_024);
}

function validReviewCandidate(value) {
  return plainObject(value)
    && boundedText(value.zh, 2_000)
    && boundedText(value.en, 2_000)
    && boundedText(value.category, 256)
    && Array.isArray(value.sources)
    && value.sources.length <= 8
    && value.sources.every(validReviewSource);
}

function validReviewFinding(value, source, target) {
  if (!plainObject(value)) return false;
  if (!['verified_constraint', 'confirmed_conflict', 'needs_review', 'not_evaluated'].includes(value.verdict)) return false;
  if (!boundedText(value.id, 8_192) || !boundedText(value.rule_id, 256)) return false;
  if (typeof value.candidates_truncated !== 'boolean') return false;
  if (!Array.isArray(value.candidates) || value.candidates.length > 8) return false;
  if (!value.candidates.every(validReviewCandidate)) return false;
  return validReviewSpan(value.source_span, source) && validReviewSpan(value.target_span, target);
}

function validReviewBody(value, input, features = NO_REVIEW_FEATURES) {
  if (input.review_version === 'review-v2') {
    // Findings: 32 and seven keys unless the client asked for dense-128 and reason-v1 (an upstream that did not honour them returns
    // the old shape, which stays valid). `ambiguous_mention` is a valid reason only when ambiguous-mention-v1 was asked for.
    const limits = {
      items: features.dense ? MAX_V4_CHOICES : MAX_CHOICES, reason: features.reason,
      reasons: features.ambiguous ? REASON_VALUES_V5 : REASON_VALUES,
    };
    return validReport(value, input.source, input.target, limits) && value.rule_version === 'review-v2'
      && typeof value.matcher_revision === 'string' && /^[0-9a-f]{64}$/u.test(value.matcher_revision);
  }
  if (!plainObject(value)) return false;
  if (!boundedText(value.request_id) || value.rule_version !== 'review-v1') return false;
  if (!/^[0-9a-f]{64}$/u.test(value.source_revision) || !/^[0-9a-f]{64}$/u.test(value.target_revision)) return false;
  if (typeof value.truncated !== 'boolean') return false;
  if (!plainObject(value.dictionary)) return false;
  if (!nullableText(value.dictionary.schema_version) || !nullableText(value.dictionary.source_commit)) return false;
  if (!Number.isInteger(value.dictionary.term_count) || value.dictionary.term_count < 0) return false;
  if (!plainObject(value.coverage)) return false;
  if (!Number.isInteger(value.coverage.evaluated) || value.coverage.evaluated < 0) return false;
  if (!Number.isInteger(value.coverage.not_evaluated) || value.coverage.not_evaluated < 0) return false;
  if (!Array.isArray(value.coverage.rules) || !value.coverage.rules.every((rule) => boundedText(rule, 256))) return false;
  if (!Array.isArray(value.findings) || value.findings.length > 32) return false;
  return value.findings.every((finding) => validReviewFinding(finding, input.source, input.target));
}

function validReviewResolution(value) {
  if (!plainObject(value) || !boundedText(value.mention_id, 8_192)) return false;
  if (value.choice === 'official_pair') {
    return boundedText(value.zh, 2_000) && boundedText(value.en, 2_000)
      && exactKeys(value, ['choice', 'en', 'mention_id', 'zh']);
  }
  if (value.choice === 'not_a_term') {
    return exactKeys(value, ['choice', 'mention_id']);
  }
  return false;
}

function validReviewInput(value, features = NO_REVIEW_FEATURES) {
  if (!plainObject(value)) return false;
  if (value.review_version === 'review-v2') {
    const required = ['source', 'target', 'direction', 'review_version'];
    const optional = ['alignments', 'resolutions', 'resolution_context'].filter(key => Object.hasOwn(value, key));
    if (!exactKeys(value, [...required, ...optional]) || !nonEmptyString(value.source) || !nonEmptyString(value.target)
      || Array.from(value.source).length > 2000 || Array.from(value.target).length > 2000
      || !['en', 'zh'].includes(value.direction)) return false;
    if (Object.hasOwn(value, 'alignments') && (!Array.isArray(value.alignments) || !validAlignments(value.alignments, value.source, value.target))) return false;
    const resolutions = value.resolutions ?? [];
    if (Object.hasOwn(value, 'resolutions') && !Array.isArray(value.resolutions)) return false;
    if (resolutions.length > (features.dense ? MAX_V4_CHOICES : MAX_CHOICES) || new Set(resolutions.map(item => item?.mention_id)).size !== resolutions.length) return false;
    if (!resolutions.every(item => plainObject(item) && boundedText(item.mention_id, 8192)
      && (item.choice === 'not_a_term' ? exactKeys(item, ['mention_id', 'choice'])
        : item.choice === 'official_pair' && exactKeys(item, ['mention_id', 'choice', 'candidate_id'])
        && typeof item.candidate_id === 'string' && /^[0-9a-f]{64}$/u.test(item.candidate_id)))) return false;
    const context = value.resolution_context;
    if (resolutions.length || Object.hasOwn(value, 'resolution_context')) {
      if (!plainObject(context) || !exactKeys(context, ['dictionary_revision', 'matcher_revision', 'rule_version', 'source_revision'])
        || context.rule_version !== 'review-v2' || typeof context.source_revision !== 'string' || !/^[0-9a-f]{64}$/u.test(context.source_revision)
        || typeof context.dictionary_revision !== 'string' || !/^[0-9a-f]{64}$/u.test(context.dictionary_revision)
        || typeof context.matcher_revision !== 'string' || !/^[0-9a-f]{64}$/u.test(context.matcher_revision)) return false;
    }
    return true;
  }
  if (Object.hasOwn(value, 'review_version') && value.review_version !== 'review-v1') return false;
  const keys = value.resolutions === undefined
    ? ['direction', 'source', 'target']
    : ['direction', 'resolutions', 'source', 'target'];
  if (Object.hasOwn(value, 'review_version')) keys.push('review_version');
  if (!exactKeys(value, keys)) return false;
  if (!nonEmptyString(value.source) || !nonEmptyString(value.target)) return false;
  if (Array.from(value.source).length > 2000 || Array.from(value.target).length > 2000) return false;
  if (value.direction !== 'en' && value.direction !== 'zh') return false;
  if (value.resolutions === undefined) return true;
  return Array.isArray(value.resolutions) && value.resolutions.every(validReviewResolution);
}

const ERROR_SHAPE = wireShape(['error', 'request_id'], { error: wireShape(['code', 'message', 'detail']) });

function validErrorBody(value) {
  return plainObject(value)
    && plainObject(value.error)
    && API_ERROR_CODES.has(value.error.code)
    && boundedText(value.error.message, 2_000)
    && (value.error.detail === undefined || value.error.detail === null || boundedText(value.error.detail, 128))
    && boundedText(value.request_id);
}

// A private Web session must not outlive revocation of its server-held device
// token. Core authenticates this probe separately from its business allowance.
export async function probeUpstreamAuthentication(environment, fetchImpl = globalThis.fetch) {
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return 'unavailable';
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 3_000);
  try {
    const upstream = await fetchImpl(new URL('v1/auth/status', configured.baseUrl), {
      method: 'GET',
      headers: { accept: 'application/json', ...coreAuth(configured).headers },
      cache: 'no-store', credentials: 'omit', redirect: 'manual', signal: controller.signal,
    });
    if (upstream.status === 401 || upstream.status === 403) {
      cancelWithoutWaiting(upstream.body);
      return 'rejected';
    }
    const noStore = (upstream.headers.get('cache-control') ?? '').split(',')
      .some(directive => directive.trim().toLowerCase() === 'no-store');
    const length = upstream.headers.get('content-length');
    const empty = upstream.body === null && (length === null || length === '0')
      && !upstream.headers.has('transfer-encoding');
    if (upstream.status === 204 && empty && noStore) return 'valid';
    cancelWithoutWaiting(upstream.body);
    return 'unavailable';
  } catch {
    return 'unavailable';
  } finally {
    clearTimeout(timer);
  }
}

function strictJsonContentType(value) {
  return value.split(';', 1)[0].trim().toLowerCase() === 'application/json';
}

function strictEventStreamContentType(value) {
  return value.split(';', 1)[0].trim().toLowerCase() === 'text/event-stream';
}

async function readWithAbort(reader, signal) {
  if (signal.aborted) throw new DOMException('aborted', 'AbortError');
  let onAbort;
  const aborted = new Promise((_resolve, reject) => {
    onAbort = () => reject(new DOMException('aborted', 'AbortError'));
    signal.addEventListener('abort', onAbort, { once: true });
  });
  try {
    return await Promise.race([reader.read(), aborted]);
  } finally {
    signal.removeEventListener('abort', onAbort);
  }
}

function cancelWithoutWaiting(cancelable) {
  if (!cancelable || typeof cancelable.cancel !== 'function') return;
  try {
    const cancellation = cancelable.cancel();
    cancellation?.catch?.(() => {});
  } catch {
    // Cancellation errors are intentionally not exposed or logged.
  }
}

function cancelUpstreamBody(upstream) {
  cancelWithoutWaiting(upstream.body);
}

function rejectUpstream(upstream, reason) {
  cancelUpstreamBody(upstream);
  return errorResponse(reason);
}

async function readBoundedBody(upstream, signal, limit = MAX_UPSTREAM_BYTES) {
  const contentLength = upstream.headers.get('content-length');
  if (contentLength !== null) {
    const parsed = Number(contentLength);
    if (!Number.isSafeInteger(parsed) || parsed < 0 || parsed > limit) {
      cancelUpstreamBody(upstream);
      return { ok: false, reason: 'upstream_response_too_large' };
    }
  }
  if (!upstream.body) return { ok: true, text: '' };

  const reader = upstream.body.getReader();
  const chunks = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await readWithAbort(reader, signal);
      if (done) break;
      total += value.byteLength;
      if (total > limit) {
        cancelWithoutWaiting(reader);
        return { ok: false, reason: 'upstream_response_too_large' };
      }
      chunks.push(value);
    }
  } catch {
    cancelWithoutWaiting(reader);
    return {
      ok: false,
      reason: signal.aborted ? 'upstream_timeout' : 'upstream_network_error',
    };
  } finally {
    try {
      reader.releaseLock();
    } catch {
      // A cancelled reader may already have released its lock.
    }
  }

  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  try {
    return { ok: true, text: new TextDecoder('utf-8', { fatal: true }).decode(bytes) };
  } catch {
    return { ok: false, reason: 'upstream_invalid_json' };
  }
}

function projectedErrorReason(code, status) {
  if (code === 'unauthorized') return 'upstream_unauthorized';
  if (code === 'forbidden') return 'upstream_forbidden';
  if (code === 'rate_limited') return 'upstream_rate_limited';
  if (code === 'internal') return status === 504 ? 'upstream_timeout' : 'upstream_unavailable';
  return code;
}

function compatibleErrorStatus(code, status) {
  const allowed = {
    400: ['invalid_request'],
    401: ['unauthorized'],
    403: ['forbidden'],
    413: ['payload_too_large'],
    422: ['input_too_long', 'invalid_request', 'done_misaligned'],
    429: ['rate_limited'],
    500: ['internal'],
    503: ['internal', 'llm_unavailable', 'llm_budget_exhausted', 'knowledge_unavailable', 'localized_terms_unavailable'],
    504: ['internal'],
  };
  return allowed[status]?.includes(code) === true;
}

async function projectApiError(upstream, controller, configured, upstreamUrl, endpoint = null, environment = null) {
  const raw = await readBoundedBody(upstream, controller.signal);
  if (!raw.ok) return errorResponse(raw.reason);
  let body;
  try {
    body = pickWire(JSON.parse(raw.text), ERROR_SHAPE);
  } catch {
    return errorResponse('upstream_invalid_json');
  }
  if (!validErrorBody(body) || !compatibleErrorStatus(body.error.code, upstream.status)) {
    return errorResponse('upstream_schema_mismatch');
  }
  const projectedReason = projectedErrorReason(body.error.code, upstream.status);
  const projectedDetail = exposeLlmDetail(environment)
    && projectedReason === 'llm_unavailable'
    && typeof body.error.detail === 'string'
    && LLM_FAILURE_DETAILS.includes(body.error.detail)
    ? body.error.detail
    : undefined;
  if (sensitiveToUpstream({ status: 'unavailable', reason: projectedReason, request_id: body.request_id }, configured, upstreamUrl)) {
    return errorResponse('upstream_schema_mismatch');
  }
  const response = errorResponse(projectedReason, body.request_id, projectedDetail);
  if (endpoint === 'v1/documents/translations' && projectedReason === 'upstream_rate_limited') {
    const seconds = retryAfterSeconds(upstream.headers.get('retry-after'));
    if (seconds !== undefined && !sensitiveToUpstream({ seconds }, configured, upstreamUrl)) {
      response.headers.set('retry-after', String(seconds));
    }
  }
  return response;
}

// Answers with Core's body cut to `shape`, judged by `valid`; the sensitive-value check reads everything Core sent, so a value
// that must not leave the server is refused even in a field this Web would drop.
function settleWith(configured, shape, valid, reply = (body) => jsonResponse(200, body)) {
  return async (upstreamBody, context) => {
    const body = pickWire(upstreamBody, shape);
    if (!await valid(body) || sensitiveToUpstream(upstreamBody, configured, context.upstreamUrl)) {
      return errorResponse('upstream_schema_mismatch');
    }
    return reply(body, context);
  };
}

// The generic read path: a Core route whose body the caller shapes, validates and projects, and whose errors stay coarse unless
// `projectErrors` asks for Core's own codes.
async function proxyRequest({
  environment,
  endpoint,
  method,
  shape,
  validator,
  projector = (value) => value,
  fetchImpl,
  timeoutMs,
  projectErrors = false,
  onAdmitted,
}) {
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  const kind = endpoint === 'v1/meta' || endpoint === 'v1/dictionary' ? 'meta' : 'terms';
  const admission = await admitRequest(environment, kind);
  if (!admission.ok) return admission.response;
  onAdmitted?.();
  return upstreamJsonCall({
    fetchImpl,
    configured,
    endpoint,
    method,
    timeoutMs,
    projectErrors,
    settle: settleWith(configured, shape, validator, (checked) => jsonResponse(200, projector(checked))),
  });
}

// The one fetch -> timeout -> redirect -> error projection -> bounded body -> strict JSON path of the BFF (reviews, semantic reviews,
// structure checks, knowledge queries, and the generic routes behind `proxyRequest`). `settle` (see `settleWith`) cuts the parsed
// body to its shape and validates it against the request, so nothing reaches the client unfiltered; `responseLimit` is the route's response cap.
/**
 * @param {{
 *   fetchImpl: typeof globalThis.fetch,
 *   configured: {baseValue: string, baseUrl: URL, token: string},
 *   endpoint: string,
 *   method?: string,
 *   body?: string,
 *   headers?: Record<string, string>,
 *   timeoutMs: number,
 *   projectErrors?: boolean,
 *   responseLimit?: number,
 *   settle: (body: any, context: {upstreamUrl: URL, upstream: Response}) => Response | Promise<Response>,
 * }} call
 * @returns {Promise<Response>}
 */
async function upstreamJsonCall({
  fetchImpl, configured, endpoint, method = 'POST', body, headers = {}, timeoutMs, projectErrors = true,
  responseLimit = MAX_UPSTREAM_BYTES, settle, environment = null,
}) {
  const upstreamUrl = new URL(endpoint, configured.baseUrl);
  const auth = coreAuth(configured);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    /** @type {RequestInit} */
    const init = {
      method,
      headers: {
        accept: 'application/json',
        ...auth.headers,
        ...(body === undefined ? {} : { 'content-type': 'application/json' }),
        ...headers,
      },
      cache: 'no-store',
      credentials: auth.credentials,
      redirect: 'manual',
      signal: controller.signal,
    };
    if (body !== undefined) init.body = body;
    const upstream = await fetchImpl(upstreamUrl, init);
    if (upstream.status >= 300 && upstream.status < 400) return rejectUpstream(upstream, 'upstream_redirect');
    if (projectErrors && PROJECTED_ERROR_STATUSES.includes(upstream.status)) {
      if (!strictJsonContentType(upstream.headers.get('content-type') ?? '')) {
        return rejectUpstream(upstream, 'upstream_invalid_content_type');
      }
      return await projectApiError(upstream, controller, configured, upstreamUrl, endpoint, environment);
    }
    if (upstream.status === 401) return rejectUpstream(upstream, 'upstream_unauthorized');
    if (upstream.status === 403) return rejectUpstream(upstream, 'upstream_forbidden');
    if (upstream.status === 404) return rejectUpstream(upstream, 'upstream_not_found');
    if (upstream.status === 429) return rejectUpstream(upstream, 'upstream_rate_limited');
    if (upstream.status === 504) return rejectUpstream(upstream, 'upstream_timeout');
    if (upstream.status >= 500) return rejectUpstream(upstream, 'upstream_unavailable');
    if (upstream.status !== 200) return rejectUpstream(upstream, 'upstream_network_error');
    if (!strictJsonContentType(upstream.headers.get('content-type') ?? '')) {
      return rejectUpstream(upstream, 'upstream_invalid_content_type');
    }
    const raw = await readBoundedBody(upstream, controller.signal, responseLimit);
    if (!raw.ok) return errorResponse(raw.reason);
    let upstreamBody;
    try {
      upstreamBody = JSON.parse(raw.text);
    } catch {
      return errorResponse('upstream_invalid_json');
    }
    return await settle(upstreamBody, { upstreamUrl, upstream });
  } catch {
    return errorResponse(controller.signal.aborted ? 'upstream_timeout' : 'upstream_network_error');
  } finally {
    clearTimeout(timer);
  }
}
/**
 * @param {{
 *   environment?: Record<string, unknown>,
 *   fetchImpl?: typeof globalThis.fetch,
 *   timeoutMs?: number,
 *   forceRefresh?: boolean,
 * }} [options]
 * @returns {Promise<Response>}
 */
export async function proxyMetaRequest({
  environment,
  fetchImpl = globalThis.fetch,
  timeoutMs = 8_000,
} = {}) {
  return proxyRequest({
    environment,
    endpoint: 'v1/meta',
    method: 'GET',
    shape: META_SHAPE,
    validator: validMetaBody,
    projector: (body) => ({
      schema_version: body.schema_version,
      source_commit: body.source_commit,
      game_version: body.source_game_version,
      resource_version: body.source_resource_version,
      changelist: body.source_changelist,
      term_count: body.term_count,
      request_id: body.request_id,
    }),
    fetchImpl,
    timeoutMs,
  });
}

const TERMS_CACHE_TTL_MS = 60_000;
const TERMS_CACHE_LIMIT = 256;
const termsCache = new WeakMap();

function knownDictionaryRevision(environment, configured) {
  if (typeof environment !== 'object' || environment === null) return 'unverified';
  const slot = dictionaryCache.get(environment);
  if (!slot || slot.baseValue !== configured.baseValue) return 'unverified';
  return slot.entry?.status === 200 && typeof slot.entry.revision === 'string'
    ? slot.entry.revision
    : 'unverified';
}

/**
 * @param {{
 *   environment?: Record<string, unknown>,
 *   query?: string,
 *   fetchImpl?: typeof globalThis.fetch,
 *   timeoutMs?: number,
 *   now?: () => number,
 * }} [options]
 * @returns {Promise<Response>}
 */
export async function proxyTermsRequest({
  environment,
  query,
  fetchImpl = globalThis.fetch,
  timeoutMs = 8_000,
  now = Date.now,
} = {}) {
  if (!nonEmptyString(query) || Array.from(query.trim()).length > 200 || query.length > 4096) return errorResponse('site_invalid_request');
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  const normalizedQuery = query.trim();
  const revision = knownDictionaryRevision(environment, configured);
  const cacheKey = `${revision}\u0000${normalizedQuery}`;
  const cacheable = typeof environment === 'object' && environment !== null;
  let slot = cacheable ? termsCache.get(environment) : undefined;
  if (cacheable && (!slot || slot.baseValue !== configured.baseValue)) {
    slot = { baseValue: configured.baseValue, entries: new Map() };
    termsCache.set(environment, slot);
  }
  const currentTime = now();
  if (slot) {
    const cached = slot.entries.get(cacheKey);
    if (cached) {
      if (cached.expires > currentTime) {
        slot.entries.delete(cacheKey);
        slot.entries.set(cacheKey, cached);
        return new Response(cached.text, { status: 200, headers: JSON_HEADERS });
      }
      slot.entries.delete(cacheKey);
    }
  }
  const search = new URLSearchParams({ q: normalizedQuery });
  const response = await proxyRequest({
    environment,
    endpoint: `v1/terms?${search}`,
    method: 'GET',
    shape: TERMS_SHAPE,
    validator: validTermsBody,
    fetchImpl,
    timeoutMs,
    projectErrors: true,
  });
  if (slot && response.status === 200) {
    const text = await response.text();
    if (slot.entries.has(cacheKey)) {
      slot.entries.delete(cacheKey);
    } else if (slot.entries.size >= TERMS_CACHE_LIMIT) {
      const oldest = slot.entries.keys().next().value;
      if (oldest !== undefined) slot.entries.delete(oldest);
    }
    slot.entries.set(cacheKey, { text, expires: now() + TERMS_CACHE_TTL_MS });
    return new Response(text, { status: 200, headers: JSON_HEADERS });
  }
  return response;
}

/**
 * Explicit-language four-language official term lookup (`GET /v1/terms/localized`,
 * capabilities `localized-terms-v1` (Core ADR 0027) and `localized-terms-candidates-v1`
 * (Core ADR 0028)). Intentionally bypasses `termsCache` (which is keyed only by
 * `terms_db_revision` + bilingual query) so localized lookups can never collide with
 * bilingual cache entries or serve stale JA/KO surfaces across localized-only dictionary
 * updates, and never caches candidate responses. Checks `localized-terms-v1` before
 * debiting the shared `terms` pool, only forwards `match=candidates` when Core advertises
 * `localized-terms-candidates-v1` (falling back to the exact-only request on older Core
 * backends), and projects `503 localized_terms_unavailable` cleanly on post-cache degradation.
 * @param {{
 *   environment?: Record<string, unknown>,
 *   query?: string,
 *   sourceLang?: 'zh' | 'en' | 'ja' | 'ko',
 *   limit?: number,
 *   match?: 'exact' | 'candidates',
 *   fetchImpl?: typeof globalThis.fetch,
 *   timeoutMs?: number,
 *   now?: () => number,
 * }} [options]
 * @returns {Promise<Response>}
 */
export async function proxyLocalizedTermsRequest({
  environment,
  query,
  sourceLang,
  limit,
  match,
  fetchImpl = globalThis.fetch,
  timeoutMs = 8_000,
  now = Date.now,
} = {}) {
  if (!validLocalizedTermQuery(query) || !isLocalizedSourceLang(sourceLang)) {
    return errorResponse('site_invalid_request');
  }
  if (limit !== undefined && !validLocalizedTermLimit(limit)) {
    return errorResponse('site_invalid_request');
  }
  if (match !== undefined && !isLocalizedMatchMode(match)) {
    return errorResponse('site_invalid_request');
  }
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  const found = await lookupCapabilities({ environment, fetchImpl, timeoutMs, now });
  if (!found.ok) return found.response;
  if (!found.capabilities.includes(CAPABILITY_LOCALIZED_TERMS)) {
    return errorResponse('localized_terms_unavailable');
  }
  const useCandidates = match === 'candidates' && found.capabilities.includes(CAPABILITY_LOCALIZED_TERMS_CANDIDATES);
  const admission = await admitRequest(environment, 'terms', 0);
  if (!admission.ok) return admission.response;
  const normalizedQuery = query.trim();
  const search = new URLSearchParams({ q: normalizedQuery, source_lang: sourceLang });
  if (limit !== undefined) search.set('limit', String(limit));
  if (useCandidates) search.set('match', 'candidates');
  const expectedLimit = limit ?? LOCALIZED_TERM_LIMITS.defaultLimit;
  return upstreamJsonCall({
    fetchImpl,
    configured,
    endpoint: `v1/terms/localized?${search}`,
    method: 'GET',
    timeoutMs,
    projectErrors: true,
    settle: settleWith(
      configured,
      useCandidates ? LOCALIZED_TERM_CANDIDATES_SHAPE : LOCALIZED_TERMS_SHAPE,
      (body) => (useCandidates ? validLocalizedTermCandidatesBody : validLocalizedTermsBody)(
        body, { query: normalizedQuery, sourceLang, limit: expectedLimit },
      ),
    ),
  });
}

function formatProjectedSseFrame(eventName, payload) {
  return `event: ${eventName}\ndata: ${JSON.stringify(payload)}\n\n`;
}

// Opens one of Core's event streams. `response` is the refusal to hand on as it is; otherwise `upstream` is a 200 event stream
// whose total deadline, idle deadline (reset via `touch` on each received chunk) and caller cancellation stay armed until `cleanup`.
async function openCoreEventStream({ configured, path, body, fetchImpl, timeoutMs, idleTimeoutMs = timeoutMs, signal, environment = null, prefer = null }) {
  const upstreamUrl = new URL(path, configured.baseUrl);
  const auth = coreAuth(configured);
  const controller = new AbortController();
  let timedOut = false;
  const abortOnTimeout = () => {
    timedOut = true;
    controller.abort();
  };
  const totalTimer = setTimeout(abortOnTimeout, timeoutMs);
  let idleTimer = null;
  const touch = () => {
    if (idleTimer !== null) clearTimeout(idleTimer);
    if (idleTimeoutMs < timeoutMs) idleTimer = setTimeout(abortOnTimeout, idleTimeoutMs);
  };
  touch();
  const onCallerAbort = () => controller.abort();
  if (signal) {
    if (signal.aborted) {
      clearTimeout(totalTimer);
      if (idleTimer !== null) clearTimeout(idleTimer);
      controller.abort();
      return { response: errorResponse('upstream_network_error') };
    }
    signal.addEventListener('abort', onCallerAbort, { once: true });
  }
  const cleanup = () => {
    clearTimeout(totalTimer);
    if (idleTimer !== null) {
      clearTimeout(idleTimer);
      idleTimer = null;
    }
    if (signal) signal.removeEventListener('abort', onCallerAbort);
  };
  const refuse = (response) => {
    cleanup();
    return { response };
  };

  let upstream;
  try {
    upstream = await fetchImpl(upstreamUrl, {
      method: 'POST',
      headers: {
        accept: 'text/event-stream',
        'content-type': 'application/json',
        ...(prefer ? { prefer } : {}),
        ...auth.headers,
      },
      body: JSON.stringify(body),
      cache: 'no-store',
      credentials: auth.credentials,
      redirect: 'manual',
      signal: controller.signal,
    });
  } catch {
    return refuse(errorResponse(timedOut ? 'upstream_timeout' : 'upstream_network_error'));
  }

  if (upstream.status >= 300 && upstream.status < 400) return refuse(rejectUpstream(upstream, 'upstream_redirect'));
  if (PROJECTED_ERROR_STATUSES.includes(upstream.status)) {
    try {
      if (!strictJsonContentType(upstream.headers.get('content-type') ?? '')) {
        return { response: rejectUpstream(upstream, 'upstream_invalid_content_type') };
      }
      return { response: await projectApiError(upstream, controller, configured, upstreamUrl, path, environment) };
    } finally {
      cleanup();
    }
  }
  if (upstream.status === 404) return refuse(rejectUpstream(upstream, 'upstream_not_found'));
  if (upstream.status !== 200) {
    return refuse(rejectUpstream(upstream, upstream.status >= 500 ? 'upstream_unavailable' : 'upstream_network_error'));
  }
  if (!strictEventStreamContentType(upstream.headers.get('content-type') ?? '') || !upstream.body) {
    return refuse(rejectUpstream(upstream, 'upstream_invalid_content_type'));
  }
  touch();
  return { upstream, upstreamUrl, controller, cleanup, touch, hasTimedOut: () => timedOut };
}

// Passes Core's event stream on frame by frame. `project` judges each frame; `errorFrame` words the proxy's own final event when
// the limits or the protocol break.
function relayEventStream({ opened, signal, project, errorFrame }) {
  const { upstream, controller, cleanup, touch, hasTimedOut } = opened;
  const upstreamReader = upstream.body.getReader();
  const encoder = new TextEncoder();
  const decoder = new TextDecoder('utf-8', { fatal: false });
  let buffer = '';
  let totalBytes = 0;
  let closed = false;

  // One SSE event frame is limited by its UTF-8 byte size, not by UTF-16 code units: CJK text is one
  // code unit per character but three UTF-8 bytes. Checked per complete frame and on the unclosed remainder.
  const frameBytes = text => encoder.encode(text).byteLength;
  // A read can end inside an event separator; that suffix belongs to the separator, not to the unclosed frame,
  // so hold back the longest legal separator prefix before measuring the remainder.
  const pendingSeparatorLength = text => {
    for (const prefix of ['\r\n\r', '\r\n', '\n', '\r']) {
      if (text.endsWith(prefix)) return prefix.length;
    }
    return 0;
  };
  const stop = () => {
    closed = true;
    controller.abort();
    cancelWithoutWaiting(upstreamReader);
    cleanup();
  };
  const fail = (streamController, message, retryable = false) => {
    stop();
    streamController.enqueue(encoder.encode(errorFrame(message, retryable)));
    streamController.close();
  };
  const rejectOversizeFrame = streamController => fail(streamController, 'Upstream stream frame exceeded size limit.');

  const emitBlock = async (streamController, rawBlock) => {
    if (closed) return 'stop';
    const projected = await project(rawBlock);
    if (closed) return 'stop';
    if (!projected.ok) {
      fail(streamController, 'Upstream stream event violated schema.');
      return 'stop';
    }
    // Each draft repeats the text so far; counted, they could end a long translation at the size limit.
    if (projected.isDraft) totalBytes -= frameBytes(rawBlock);
    if (projected.frame) streamController.enqueue(encoder.encode(projected.frame));
    if (projected.terminal) {
      stop();
      streamController.close();
      return 'stop';
    }
    return projected.frame ? 'emitted' : 'continue';
  };

  const drainBuffer = async (streamController) => {
    let emitted = false;
    while (true) {
      const match = FRAME_SEPARATOR.exec(buffer);
      if (!match) {
        // The unclosed remainder is at most one event frame: bound it too, so a separator-free stream cannot grow the buffer.
        // A trailing partial separator is excluded here and judged again on the next read or at EOF.
        const pendingSeparator = pendingSeparatorLength(buffer);
        if (frameBytes(buffer.slice(0, buffer.length - pendingSeparator)) > MAX_SSE_FRAME_BYTES) {
          rejectOversizeFrame(streamController);
          return 'stop';
        }
        return emitted ? 'emitted' : 'continue';
      }
      const rawBlock = buffer.slice(0, match.index);
      buffer = buffer.slice(match.index + match[0].length);
      // Several individually valid events may share one network chunk; only a single event frame over the limit is rejected.
      // The size check precedes the emptiness check so an oversized whitespace block cannot slip through.
      if (frameBytes(rawBlock) > MAX_SSE_FRAME_BYTES) {
        rejectOversizeFrame(streamController);
        return 'stop';
      }
      if (!rawBlock.trim()) continue;
      const step = await emitBlock(streamController, rawBlock);
      if (step === 'stop') return step;
      if (step === 'emitted') emitted = true;
    }
  };

  const stream = new ReadableStream({
    async pull(streamController) {
      try {
        while (!closed) {
          if (await drainBuffer(streamController) !== 'continue') return;
          const { done, value } = await upstreamReader.read();
          // Cancelling ends a waiting read as if Core had finished.
          if (closed) return;
          if (done) {
            buffer += decoder.decode();
            // The raw remainder, including any whitespace or dangling separator prefix, must fit the frame limit.
            if (frameBytes(buffer) > MAX_SSE_FRAME_BYTES) {
              rejectOversizeFrame(streamController);
              return;
            }
            const trailing = buffer.trim();
            buffer = '';
            if (trailing && await emitBlock(streamController, trailing) === 'stop') return;
            closed = true;
            cleanup();
            streamController.close();
            return;
          }
          if (value.byteLength > 0) touch?.();
          totalBytes += value.byteLength;
          if (totalBytes > MAX_SSE_TOTAL_BYTES) {
            fail(streamController, 'Upstream stream exceeded size limit.');
            return;
          }
          buffer += decoder.decode(value, { stream: true });
        }
      } catch {
        stop();
        if (!signal?.aborted) {
          try {
            streamController.enqueue(encoder.encode(errorFrame(
              hasTimedOut() ? 'Upstream translation stream timed out.' : 'Upstream translation stream interrupted.', true)));
          } catch {
            // Stream controller already closed.
          }
        }
        try { streamController.close(); } catch { /* already closed */ }
      }
    },
    cancel() { stop(); },
  }, { highWaterMark: 0 });

  return new Response(stream, { status: 200, headers: STREAM_HEADERS });
}

const clampDraftLines = (text, maxLines) => {
  if (maxLines <= 0) return '';
  const kept = [];
  let seen = 0;
  for (const line of text.split('\n')) {
    kept.push(line);
    if (/\S/u.test(line)) {
      seen += 1;
      if (seen >= maxLines) break;
    }
  }
  return kept.join('\n');
};

/**
 * The proxy of `POST /v1/documents/translations` (`document-translation-v1`): streams one or more units in one request.
 * Requests without `max_units` default to `1` so tabs opened before deploy keep single-unit behavior.
 * Admission counts the request and checks that the day has room for a first unit (at most 2,000 scalars). A unit is charged once,
 * when its translation is finished and about to be forwarded: announcements and drafts are free, so whatever ends a request early
 * leaves nothing to give back. A unit that no longer fits is stopped when Core announces it. The request count stays spent.
 * `run` is the number the page keeps for one translation until all of it has arrived: what was charged under it is sent again free.
 * @param {{
 *   environment?: Record<string, unknown>,
 *   input?: Record<string, any>,
 *   run?: string | null,
 *   fetchImpl?: typeof globalThis.fetch,
 *   timeoutMs?: number,
 *   idleTimeoutMs?: number,
 *   signal?: AbortSignal,
 * }} [options]
 * @returns {Promise<Response>}
 */
export async function proxyDocumentTranslationRequest({
  environment,
  input,
  run = null,
  fetchImpl = globalThis.fetch,
  timeoutMs = DOCUMENT_STREAM_TIMEOUT_MS,
  idleTimeoutMs = DOCUMENT_STREAM_IDLE_TIMEOUT_MS,
  signal,
} = {}) {
  const source = documentSource(input);
  if (!source) return errorResponse('site_invalid_request');
  const ranges = { scope: input.scope ?? [{ start: 0, end: source.length }], done: input.done };
  const pending = pendingDocument(source, ranges);
  if (!pending.count) return errorResponse('site_invalid_request');
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  const found = await lookupCapabilities({ environment, fetchImpl });
  if (!found.ok) return found.response;
  if (!found.capabilities.includes(CAPABILITY_DOCUMENT_TRANSLATION)) {
    return errorResponse('document_translation_unavailable');
  }
  // Core limits the content, not its surrounding paragraph breaks. Walk disjoint
  // ranges once, using segmentation whitespace (unlike JS trim, U+FEFF is text).
  // Equal source units may have different translations. Number their occurrences
  // across the completed ranges and the stream, keeping retries of the same
  // work on the same receipts without storing positions or text in the DB.
  const counts = new Map();
  const occurrence = text => {
    const index = counts.get(text) ?? 0;
    counts.set(text, index + 1);
    return { text, index };
  };
  const unitText = ({ start, end }, limit = 2_000) => {
    start = source.unit(start);
    end = source.unit(end);
    while (start < end && !DOCUMENT_CONTENT.test(source.text[start])) start++;
    while (start < end && !DOCUMENT_CONTENT.test(source.text[end - 1])) end--;
    return end > start && source.point(end) - source.point(start) <= limit ? source.text.slice(start, end) : '';
  };
  const received = [];
  // A selected passage has its own run. Other completed passages supply
  // context only. An edit to a namesake must not renumber this receipt.
  const selected = input.max_units === undefined && input.scope?.length === 1
    && input.scope[0].end - input.scope[0].start === pending.count;
  if (run && !selected) {
    for (const [i, range] of pending.done.entries()) {
      const text = unitText(range);
      if (text) {
        const unit = occurrence(text);
        if (input.to && i >= pending.done.length - 512) received.push(unit);
      }
    }
  }
  // Only claim an exact retry if all pending text fits in one range.
  // Core remains authoritative for its boundaries and direction at settlement.
  const [scope] = ranges.scope;
  let single = null;
  if (run && ranges.scope.length === 1 && pending.count <= 2_000 && scope.end - scope.start === pending.count) {
    const text = unitText(scope, source.length > 2_000 && input.max_units > 1 ? SEGMENT_LIMIT : 2_000);
    if (text) single = { text, direction: input.to || inferAutoTranslationDirection(input.source), index: counts.get(text) ?? 0 };
  }
  // Neither guess Core's segments nor turn a partially delivered run into a
  // free retry. A distinct prefix keeps the request digest out of unit lookups.
  const batch = run && !single && input.max_units > 1
    ? 'g' + (await revisionOf(JSON.stringify([run, input.to, input.source,
      ranges.scope.map(({ start, end }) => [start, end]), pending.done]))).slice(0, 32) : null;
  const admission = await admitRequest(environment, 'translations', Math.min(pending.count, 2_000),
    { run, direction: input.to, received, single, batch });
  if (!admission.ok) return admission.response;
  const metered = admission.left !== undefined;
  const { paidOnly } = admission;
  // The room the day had when the pool last answered. Other requests spend it too, so it only says when to ask early.
  let left = admission.left;
  // A resume can change the scope, or another tab can settle first.
  // Stop checking on the first fresh charge. Never move an existing resend.
  let allPaid = Boolean(!paidOnly && run);
  let remaining = 0;
  let activeUnit = null;
  let activeUnitLines = null;
  let billing = null;

  const opened = await openCoreEventStream({
    configured,
    path: 'v1/documents/translations',
    // Keep the site ticket local. A retry of an explicit replacement must
    // find that attempt, not the ordinary translation it was meant to change.
    prefer: run && /^\d+\.r-[0-9a-f]{32}$/u.test(run)
      ? 'retranslate=' + (await revisionOf(run)).slice(0, 32)
      : run && input.max_units > 1 && input.done?.length ? 'resume' : null,
    body: input.max_units === undefined || (paidOnly && !admission.batchPaid) ? { ...input, max_units: 1 } : input,
    fetchImpl,
    timeoutMs,
    idleTimeoutMs: Math.min(idleTimeoutMs, timeoutMs),
    signal,
    environment,
  });
  if (opened.response) return opened.response;

  let started = false;
  let requestId = 'proxy';
  let direction = null;
  let modelCalls = 0;
  const refuse = (code, message) => ({
    ok: true,
    frame: formatProjectedSseFrame('error', {
      request_id: requestId, code, message, retryable: code !== 'translation_pool_exhausted', usage: { model_calls: modelCalls },
    }),
    terminal: true,
  });
  const quotaError = exhausted => exhausted
    ? refuse('translation_pool_exhausted', 'Today’s shared translation quota is exhausted.')
    : refuse('internal', 'Shared translation quota check is temporarily unavailable.');
  const incomplete = () => refuse('document_incomplete', 'The requested text was not fully delivered.');

  return relayEventStream({
    opened,
    signal,
    project: async (rawBlock) => {
      let frame;
      try {
        frame = decodeDocumentFrame(rawBlock);
      } catch {
        return { ok: false };
      }
      const { eventName, value, raw, hasComment } = frame;
      if (!eventName) return { ok: true, frame: hasComment ? ': keepalive\n\n' : null };
      if (sensitiveToUpstream(raw, configured, opened.upstreamUrl)) return { ok: false };
      if (value.usage) modelCalls = value.usage.model_calls;
      if (eventName === 'start') {
        if (started || (input.to && input.to !== value.direction)) return { ok: false };
        started = true;
        requestId = value.request_id;
        direction = value.direction;
        remaining = value.remaining;
      } else if (eventName === 'unit') {
        if (!started || activeUnit || remaining === 0 || !pending.claim(value)) return incomplete();
        activeUnit = value;
        activeUnitLines = null;
        if (metered) {
          const text = source.text.slice(source.unit(value.core_start), source.unit(value.core_end));
          billing = { run, direction, paidOnly, ...(run ? occurrence(text) : { text }) };
          if ((paidOnly || value.core_end - value.core_start > left)
            && !await unitFits(environment, billing)) return quotaError(true);
        }
      } else if (eventName === 'draft' || eventName === 'segment') {
        const valid = activeUnit && value.start === activeUnit.start && (eventName === 'draft' || (
          value.end === activeUnit.end && value.core_start === activeUnit.core_start && value.core_end === activeUnit.core_end
        ));
        if (!valid) return { ok: false };
        if (eventName === 'draft' && metered) {
          activeUnitLines ??= billing.text.split('\n').filter(line => /\S/u.test(line)).length;
          value.text = clampDraftLines(value.text, activeUnitLines);
        }
        if (eventName === 'segment') {
          if (!DOCUMENT_CONTENT.test(value.text)) return incomplete();
          remaining -= 1;
          if (metered) {
            const last = remaining === 0 && pending.covered();
            const charged = await chargeUnit(environment, billing, { batch, day: admission.day, allPaid, last });
            if (!charged.ok) return quotaError(charged.exhausted);
            left = charged.left ?? left;
            allPaid = charged.resent;
          }
          activeUnit = null;
        }
      } else if (eventName === 'complete') {
        if (!started || (value.status === 'done' && (activeUnit || remaining || !pending.covered()))) return incomplete();
      } else if (eventName === 'error') {
        if (
          !exposeLlmDetail(environment)
          || value.code !== 'llm_unavailable'
          || typeof value.detail !== 'string'
          || !LLM_FAILURE_DETAILS.includes(value.detail)
        ) {
          delete value.detail;
        }
      }
      if (input.include_prompt_references !== true) delete value.prompt_references;
      const terminal = eventName === 'complete' || eventName === 'error';
      return { ok: true, frame: formatProjectedSseFrame(eventName, value), terminal, isDraft: eventName === 'draft' };
    },
    errorFrame: (message, retryable) => formatProjectedSseFrame('error', {
      request_id: requestId, code: 'internal', message, retryable, usage: { model_calls: modelCalls },
    }),
  });
}

/**
 * @param {{
 *   environment?: Record<string, unknown>,
 *   input?: {source: string, target: string, direction: 'en' | 'zh', resolutions?: object[]},
 *   features?: {dense?: boolean, reason?: boolean, ambiguous?: boolean},
 *   fetchImpl?: typeof globalThis.fetch,
 *   timeoutMs?: number,
 * }} [options]
 * @returns {Promise<Response>}
 */
export async function proxyReviewRequest({
  environment,
  input,
  features: requested,
  fetchImpl = globalThis.fetch,
  timeoutMs = 30_000,
} = {}) {
  const features = normalizeReviewFeatures(requested);
  // Features belong to review-v2 only, and ambiguous-mention-v1 needs reason-v1; the parser enforces the same on the header.
  if ((features.dense || features.reason || features.ambiguous) && input?.review_version !== 'review-v2') return errorResponse('site_invalid_request');
  if (features.ambiguous && !features.reason) return errorResponse('site_invalid_request');
  if (!validReviewInput(input, features)) return errorResponse('site_invalid_request');
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  const admission = await admitRequest(environment, 'review', 0);
  if (!admission.ok) return admission.response;
  const tokens = reviewFeatureTokens(features);
  return upstreamJsonCall({
    fetchImpl,
    configured,
    endpoint: 'v1/reviews',
    body: JSON.stringify(input),
    timeoutMs,
    headers: {
      ...(input.review_version === 'review-v2' ? { 'X-WuwaTerm-Matcher-Basis': '1' } : {}),
      ...(tokens ? { 'X-WuwaTerm-Review-Features': tokens } : {}),
    },
    settle: settleWith(
      configured,
      input.review_version === 'review-v2' ? REVIEW_V2_SHAPE : REVIEW_V1_SHAPE,
      async (report) => validReviewBody(report, input, features)
        && (input.review_version !== 'review-v2' || (report.source_revision === await revisionOf(input.source)
          && report.target_revision === await revisionOf(input.target))),
      (report, { upstream }) => {
        const honored = honoredReviewFeatures(upstream.headers.get(REVIEW_FEATURES_HEADER), features);
        return jsonResponse(200, report, honored ? { 'X-WuwaTerm-Review-Features': honored } : undefined);
      },
    ),
  });
}

// ---- capabilities (GET /v1/capabilities) and semantic review ----

const CAPABILITY_TTL_MS = 300_000;
const CAPABILITY_FAILURE_TTL_MS = 30_000;
const capabilityCache = new WeakMap();
const DICTIONARY_TTL_MS = 60_000;
const DICTIONARY_FAILURE_TTL_MS = 10_000;
const dictionaryCache = new WeakMap();

// Not admitted through the shared pool: Core gives this probe its own window.
async function fetchCapabilities(configured, fetchImpl, timeoutMs) {
  const upstreamUrl = new URL('v1/capabilities', configured.baseUrl);
  const auth = coreAuth(configured);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const fail = (response) => ({ ok: false, response });
  try {
    const upstream = await fetchImpl(upstreamUrl, {
      method: 'GET',
      headers: { accept: 'application/json', ...auth.headers },
      cache: 'no-store',
      credentials: auth.credentials,
      redirect: 'manual',
      signal: controller.signal,
    });
    if (upstream.status >= 300 && upstream.status < 400) return fail(rejectUpstream(upstream, 'upstream_redirect'));
    if (upstream.status === 404) return fail(rejectUpstream(upstream, 'upstream_not_found'));
    if (PROJECTED_ERROR_STATUSES.includes(upstream.status)) {
      if (!strictJsonContentType(upstream.headers.get('content-type') ?? '')) {
        return fail(rejectUpstream(upstream, 'upstream_invalid_content_type'));
      }
      return fail(await projectApiError(upstream, controller, configured, upstreamUrl));
    }
    if (upstream.status !== 200) return fail(rejectUpstream(upstream, 'upstream_network_error'));
    if (!strictJsonContentType(upstream.headers.get('content-type') ?? '')) {
      return fail(rejectUpstream(upstream, 'upstream_invalid_content_type'));
    }
    const raw = await readBoundedBody(upstream, controller.signal);
    if (!raw.ok) return fail(errorResponse(raw.reason));
    let body;
    try { body = JSON.parse(raw.text); } catch { return fail(errorResponse('upstream_invalid_json')); }
    const listed = pickWire(body, CAPABILITIES_SHAPE);
    if (!validCapabilitiesResponse(listed) || sensitiveToUpstream(body, configured, upstreamUrl)) {
      return fail(errorResponse('upstream_schema_mismatch'));
    }
    return { ok: true, ...projectCapabilities(listed) };
  } catch {
    return fail(errorResponse(controller.signal.aborted ? 'upstream_timeout' : 'upstream_network_error'));
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Cached capability lookup (300 s for success, 30 s for failure).
 * Failures keep only status and body text so every caller gets a fresh Response.
 * @returns {Promise<{ok: true, capabilities: string[], request_id: string | null}
 *   | {ok: false, response: Response}>}
 */
export async function lookupCapabilities({
  environment,
  fetchImpl = globalThis.fetch,
  timeoutMs = 8_000,
  now = Date.now,
} = {}) {
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return { ok: false, response: errorResponse('site_not_configured') };
  const cacheable = typeof environment === 'object' && environment !== null;
  let slot = cacheable ? capabilityCache.get(environment) : undefined;
  if (cacheable && !slot) { slot = { entry: null, inflight: null }; capabilityCache.set(environment, slot); }
  const replay = (entry) => entry.ok
    ? { ok: true, capabilities: [...entry.capabilities], request_id: entry.request_id }
    : { ok: false, response: new Response(entry.text, { status: entry.status, headers: JSON_HEADERS }) };
  if (slot?.entry && slot.entry.expires > now()) return replay(slot.entry);
  if (slot?.inflight) return replay(await slot.inflight);
  const run = (async () => {
    const result = await fetchCapabilities(configured, fetchImpl, timeoutMs);
    const entry = result.ok
      ? { ok: true, capabilities: result.capabilities, request_id: result.request_id, expires: now() + CAPABILITY_TTL_MS }
      : { ok: false, status: result.response.status, text: await result.response.text(), expires: now() + CAPABILITY_FAILURE_TTL_MS };
    if (slot) slot.entry = entry;
    return entry;
  })();
  if (slot) slot.inflight = run;
  try { return replay(await run); } finally { if (slot) slot.inflight = null; }
}

/**
 * @param {{environment?: Record<string, unknown>, fetchImpl?: typeof globalThis.fetch, timeoutMs?: number}} [options]
 * @returns {Promise<Response>}
 */
export async function proxyCapabilitiesRequest({
  environment,
  fetchImpl = globalThis.fetch,
  timeoutMs = 8_000,
} = {}) {
  const found = await lookupCapabilities({ environment, fetchImpl, timeoutMs });
  if (!found.ok) return found.response;
  return jsonResponse(200, { capabilities: found.capabilities, request_id: found.request_id });
}

/**
 * Authoritative read-only dictionary identity (`GET /v1/dictionary`, capability `dictionary-identity-v1`).
 * Checks capabilities first (returning 503 `dictionary_identity_unavailable` without hitting Core 404 or charging
 * quota when absent), caches responses server-side (60 s success / 10 s upstream error) per environment/upstream so
 * clients do not hammer Core SHA-256 or burn `meta` quota, and charges `kind = 'meta'` on upstream fetch.
 * @param {{
 *   environment?: Record<string, unknown>,
 *   fetchImpl?: typeof globalThis.fetch,
 *   timeoutMs?: number,
 *   now?: () => number,
 *   forceRefresh?: boolean,
 * }} [options]
 * @returns {Promise<Response>}
 */
export async function proxyDictionaryRequest({
  environment,
  fetchImpl = globalThis.fetch,
  timeoutMs = 8_000,
  now = Date.now,
  forceRefresh = false,
} = {}) {
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  const found = await lookupCapabilities({ environment, fetchImpl, timeoutMs, now });
  if (!found.ok) return found.response;
  if (!found.capabilities.includes(CAPABILITY_DICTIONARY_IDENTITY)) {
    return errorResponse('dictionary_identity_unavailable');
  }

  const cacheable = typeof environment === 'object' && environment !== null;
  let slot = cacheable ? dictionaryCache.get(environment) : undefined;
  if (cacheable && (!slot || slot.baseValue !== configured.baseValue)) {
    slot = { baseValue: configured.baseValue, entry: null, inflight: null, generation: 0 };
    dictionaryCache.set(environment, slot);
  }
  const replay = (entry) => new Response(entry.text, {
    status: entry.status,
    headers: entry.retryAfter ? { ...JSON_HEADERS, 'retry-after': entry.retryAfter } : JSON_HEADERS,
  });
  if (!forceRefresh) {
    if (slot?.entry && slot.entry.expires > now()) return replay(slot.entry);
    if (slot?.inflight) return replay(await slot.inflight);
  }

  let runGen = 0;
  const run = (async () => {
    const response = await proxyRequest({
      environment,
      endpoint: 'v1/dictionary',
      method: 'GET',
      shape: DICTIONARY_SHAPE,
      validator: validDictionaryBody,
      projector: (body) => ({
        revision: body.revision,
        schema_version: body.schema_version,
        source_commit: body.source_commit,
        game_version: body.source_game_version,
        term_count: body.term_count,
        request_id: body.request_id,
      }),
      fetchImpl,
      timeoutMs,
      projectErrors: true,
      onAdmitted: () => {
        if (slot) runGen = ++slot.generation;
      },
    });
    const text = await response.text();
    const retryAfter = response.headers.get('retry-after');
    let parsedReason = null;
    let revision = null;
    if (response.status === 200) {
      try { revision = JSON.parse(text)?.revision ?? null; } catch { revision = null; }
    } else {
      try { parsedReason = JSON.parse(text)?.reason ?? null; } catch { parsedReason = null; }
    }
    const localPoolDenial = parsedReason === 'shared_pool_busy'
      || parsedReason === 'shared_pool_unavailable'
      || parsedReason === 'meta_pool_exhausted';
    const entry = {
      status: response.status,
      text,
      retryAfter,
      revision,
      expires: now() + (response.status === 200 ? DICTIONARY_TTL_MS : DICTIONARY_FAILURE_TTL_MS),
    };
    if (slot && !localPoolDenial && runGen > 0 && slot.generation === runGen) slot.entry = entry;
    return entry;
  })();
  if (slot && !forceRefresh) slot.inflight = run;
  try {
    return replay(await run);
  } finally {
    if (slot && slot.inflight === run) slot.inflight = null;
  }
}

/**
 * Semantic review of one paired segment, only when the service lists the capability. Counted as one translation; the characters of
 * the longer side are charged when a valid result is about to be sent.
 * @param {{environment?: Record<string, unknown>, input?: object, fetchImpl?: typeof globalThis.fetch, timeoutMs?: number}} [options]
 * @returns {Promise<Response>}
 */
export async function proxySemanticReviewRequest({
  environment,
  input,
  fetchImpl = globalThis.fetch,
  timeoutMs = 100_000,
} = {}) {
  if (!validSemanticReviewRequest(input)) return errorResponse('site_invalid_request');
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  const found = await lookupCapabilities({ environment, fetchImpl });
  if (!found.ok) return found.response;
  if (!found.capabilities.includes(CAPABILITY_SEMANTIC_REVIEW)) return errorResponse('semantic_review_unavailable');
  const characters = Math.max(Array.from(input.source).length, Array.from(input.target).length);
  const admission = await admitRequest(environment, 'translations', characters);
  if (!admission.ok) return admission.response;
  return upstreamJsonCall({
    fetchImpl,
    configured,
    endpoint: 'v1/semantic-reviews',
    body: JSON.stringify(input),
    timeoutMs,
    environment,
    settle: settleWith(configured, SEMANTIC_REVIEW_SHAPE, async (body) => validSemanticReviewResponse(body, input.source, input.target)
      && verifySemanticReviewIdentity(body, input.source, input.target), async (body) => {
      const charged = await chargeCharacters(environment, characters);
      return charged.ok ? jsonResponse(200, body) : charged.response;
    }),
  });
}

/**
 * Layer 1 deterministic structure checks (Core `POST /v1/structure-checks`, ADR 0022). Only when the service lists
 * `structure-check-v1`; each call counts as one review against the shared pool, as Core counts it against the device's review limit.
 * Nothing is stored and no model is called; the response is validated against the request and rebuilt from whitelists.
 * @param {{environment?: Record<string, unknown>, input?: object, fetchImpl?: typeof globalThis.fetch, timeoutMs?: number}} [options]
 * @returns {Promise<Response>}
 */
export async function proxyStructureCheckRequest({
  environment,
  input,
  fetchImpl = globalThis.fetch,
  timeoutMs = 30_000,
} = {}) {
  if (!validStructureCheckRequest(input)) return errorResponse('site_invalid_request');
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  const found = await lookupCapabilities({ environment, fetchImpl });
  if (!found.ok) return found.response;
  if (!found.capabilities.includes(CAPABILITY_STRUCTURE_CHECK)) return errorResponse('structure_check_unavailable');
  const admission = await admitRequest(environment, 'review', 0);
  if (!admission.ok) return admission.response;
  return upstreamJsonCall({
    fetchImpl,
    configured,
    endpoint: 'v1/structure-checks',
    body: JSON.stringify(input),
    timeoutMs,
    responseLimit: STRUCTURE_LIMITS.responseBytes,
    settle: settleWith(configured, STRUCTURE_CHECK_SHAPE, (body) => validStructureCheckResponse(body, /** @type {any} */ (input))),
  });
}

/**
 * A structure-check request: JSON of at most 64 KiB (Core's own body limit), shaped as validStructureCheckRequest requires.
 * @param {Request} request
 * @returns {Promise<{ok: true, input: object} | {ok: false, response: Response}>}
 */
export async function parseStructureCheckRequest(request) {
  return parseTypedRequest(request, STRUCTURE_LIMITS.requestBytes,
    (value) => (validStructureCheckRequest(value) ? { input: value } : null));
}

/**
 * Targeted review selection (Core `POST /v1/reviews/targets`, ADR 0024 stage 2). Only when the service lists
 * `targeted-review-v1`; each call counts as one review against the shared pool, matching Core's per-device limit.
 * Deterministic and stateless: no model is called, nothing is stored, and the response is validated and whitelisted.
 * @param {{environment?: Record<string, unknown>, input?: object, fetchImpl?: typeof globalThis.fetch, timeoutMs?: number}} [options]
 * @returns {Promise<Response>}
 */
export async function proxyTargetedReviewRequest({
  environment,
  input,
  fetchImpl = globalThis.fetch,
  timeoutMs = 30_000,
} = {}) {
  if (!validTargetedReviewRequest(input)) return errorResponse('site_invalid_request');
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  const found = await lookupCapabilities({ environment, fetchImpl });
  if (!found.ok) return found.response;
  if (!found.capabilities.includes(CAPABILITY_TARGETED_REVIEW)) return errorResponse('targeted_review_unavailable');
  const admission = await admitRequest(environment, 'review', 0);
  if (!admission.ok) return admission.response;
  return upstreamJsonCall({
    fetchImpl,
    configured,
    endpoint: 'v1/reviews/targets',
    body: JSON.stringify(input),
    timeoutMs,
    responseLimit: TARGETED_REVIEW_LIMITS.responseBytes,
    settle: settleWith(configured, TARGETED_REVIEW_SHAPE, (body) => validTargetedReviewResponse(body, /** @type {any} */ (input))),
  });
}

/**
 * Parse a client `POST /api/reviews/targets` request: JSON of at most 64 KiB, validated by `validTargetedReviewRequest`.
 * @param {Request} request
 * @returns {Promise<{ok: true, input: object} | {ok: false, response: Response}>}
 */
export async function parseTargetedReviewRequest(request) {
  return parseTypedRequest(request, TARGETED_REVIEW_LIMITS.requestBytes,
    (value) => (validTargetedReviewRequest(value) ? { input: value } : null));
}

/**
 * Bounded repair preview (Core `POST /v1/reviews/repair-preview`, ADR 0024 stages 4-5). Only when the service lists
 * `targeted-repair-v1`; each call counts as one review against the shared pool. Deterministic and stateless: nothing is
 * stored or applied server-side; the response revisions and repaired target are verified before whitelisting.
 * @param {{environment?: Record<string, unknown>, input?: object, fetchImpl?: typeof globalThis.fetch, timeoutMs?: number}} [options]
 * @returns {Promise<Response>}
 */
export async function proxyTargetedRepairPreviewRequest({
  environment,
  input,
  fetchImpl = globalThis.fetch,
  timeoutMs = 30_000,
} = {}) {
  if (!validTargetedRepairRequest(input)) return errorResponse('site_invalid_request');
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  const found = await lookupCapabilities({ environment, fetchImpl });
  if (!found.ok) return found.response;
  if (!found.capabilities.includes(CAPABILITY_TARGETED_REPAIR)) return errorResponse('targeted_repair_unavailable');
  const admission = await admitRequest(environment, 'review', 0);
  if (!admission.ok) return admission.response;
  return upstreamJsonCall({
    fetchImpl,
    configured,
    endpoint: 'v1/reviews/repair-preview',
    body: JSON.stringify(input),
    timeoutMs,
    responseLimit: TARGETED_REPAIR_LIMITS.responseBytes,
    settle: settleWith(configured, TARGETED_REPAIR_SHAPE, async (body) => validTargetedRepairResponse(body, /** @type {any} */ (input))
      && verifyTargetedRepairIdentity(body, /** @type {any} */ (input))),
  });
}

/**
 * Parse a client `POST /api/reviews/repair-preview` request: JSON of at most 32 KiB, validated by `validTargetedRepairRequest`.
 * @param {Request} request
 * @returns {Promise<{ok: true, input: object} | {ok: false, response: Response}>}
 */
export async function parseTargetedRepairPreviewRequest(request) {
  return parseTypedRequest(request, TARGETED_REPAIR_LIMITS.requestBytes,
    (value) => (validTargetedRepairRequest(value) ? { input: value } : null));
}

/**
 * Read-only companion domain knowledge retrieval (`POST /v1/knowledge/query`, capability
 * `knowledge-retrieval-v1`, Core ADR 0025). Modelled after `proxyStructureCheckRequest` (never
 * `proxyRequest`): requires `knowledge-retrieval-v1` before charging quota, pins `mode: "lexical"`
 * server-side, reuses `terms` quota with 0 characters (no DB migration), validates the response, and projects `503 knowledge_unavailable` separately
 * from generic upstream errors when the companion KB degrades after capability caching.
 * @param {{
 *   environment?: Record<string, unknown>,
 *   input?: {query: string, top_k?: number, categories?: string[] | null},
 *   fetchImpl?: typeof globalThis.fetch,
 *   timeoutMs?: number,
 * }} [options]
 * @returns {Promise<Response>}
 */
export async function proxyKnowledgeQueryRequest({
  environment,
  input,
  fetchImpl = globalThis.fetch,
  timeoutMs = 8_000,
} = {}) {
  if (!validKnowledgeQueryRequest(input)) return errorResponse('site_invalid_request');
  const upstreamPayload = JSON.stringify(buildUpstreamKnowledgeQueryBody(input));
  if (new TextEncoder().encode(upstreamPayload).byteLength > KNOWLEDGE_LIMITS.requestBytes) {
    return errorResponse('site_request_too_large');
  }
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  const found = await lookupCapabilities({ environment, fetchImpl });
  if (!found.ok) return found.response;
  if (!found.capabilities.includes(CAPABILITY_KNOWLEDGE_RETRIEVAL)) {
    return errorResponse('knowledge_unavailable');
  }
  const admission = await admitRequest(environment, 'terms', 0);
  if (!admission.ok) return admission.response;
  return upstreamJsonCall({
    fetchImpl,
    configured,
    endpoint: 'v1/knowledge/query',
    body: upstreamPayload,
    timeoutMs,
    responseLimit: KNOWLEDGE_LIMITS.responseBytes,
    settle: settleWith(configured, KNOWLEDGE_QUERY_SHAPE, (body) => validKnowledgeQueryResponse(body, input)),
  });
}

/**
 * Parse a client `POST /api/knowledge/query` request: JSON of at most 32 KiB with only `query`,
 * optional `top_k`, and optional `categories`.
 * @param {Request} request
 * @returns {Promise<{ok: true, input: {query: string, top_k?: number, categories?: string[] | null}} | {ok: false, response: Response}>}
 */
export async function parseKnowledgeQueryRequest(request) {
  return parseTypedRequest(request, KNOWLEDGE_LIMITS.requestBytes,
    (value) => (validKnowledgeQueryRequest(value) ? { input: value } : null));
}

/**
 * Zero-LLM contextual inspection (`POST /v1/knowledge/inspect`, capability `knowledge-inspect-v1`).
 * Checks capability before debiting the shared `terms` pool (0 characters), enforces Core's 16 KiB
 * response ceiling, checks sensitive upstream values, and passes on only the fields the Web reads.
 * @param {{
 *   environment?: Record<string, unknown>,
 *   input?: {
 *     surface: string,
 *     direction?: 'en' | 'zh' | null,
 *     context_excerpt?: string | null,
 *     include_examples?: boolean,
 *     limit?: number,
 *   },
 *   fetchImpl?: typeof globalThis.fetch,
 *   timeoutMs?: number,
 * }} [options]
 * @returns {Promise<Response>}
 */
export async function proxyKnowledgeInspectRequest({
  environment,
  input,
  fetchImpl = globalThis.fetch,
  timeoutMs = 8_000,
} = {}) {
  if (!validKnowledgeInspectRequest(input)) return errorResponse('site_invalid_request');
  const upstreamPayload = JSON.stringify(buildUpstreamKnowledgeInspectBody(input));
  if (new TextEncoder().encode(upstreamPayload).byteLength > KNOWLEDGE_INSPECT_LIMITS.requestBytes) {
    return errorResponse('site_request_too_large');
  }
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  const found = await lookupCapabilities({ environment, fetchImpl });
  if (!found.ok) return found.response;
  if (!found.capabilities.includes(CAPABILITY_KNOWLEDGE_INSPECT)) {
    return errorResponse('knowledge_inspect_unavailable');
  }
  const admission = await admitRequest(environment, 'terms', 0);
  if (!admission.ok) return admission.response;
  return upstreamJsonCall({
    fetchImpl,
    configured,
    endpoint: 'v1/knowledge/inspect',
    body: upstreamPayload,
    timeoutMs,
    responseLimit: KNOWLEDGE_INSPECT_LIMITS.responseBytes,
    settle: settleWith(configured, KNOWLEDGE_INSPECT_SHAPE, (body) => validKnowledgeInspectResponse(body, input)),
  });
}

/**
 * Parse a client `POST /api/knowledge/inspect` request: JSON of at most 32 KiB with only
 * `surface`, optional `direction`, optional `context_excerpt`, optional `include_examples`, and `limit`.
 * @param {Request} request
 * @returns {Promise<
 *   {ok: true, input: {surface: string, direction?: 'en' | 'zh' | null, context_excerpt?: string | null, include_examples?: boolean, limit?: number}}
 *   | {ok: false, response: Response}
 * >}
 */
export async function parseKnowledgeInspectRequest(request) {
  return parseTypedRequest(request, KNOWLEDGE_INSPECT_LIMITS.requestBytes,
    (value) => (validKnowledgeInspectRequest(value) ? { input: value } : null));
}

/**
 * Batch exact official-term collision check (`POST /v1/terms/official-collisions`, capability
 * `official-term-collisions-v1`). Checks capability before debiting the shared `terms` pool,
 * validates the response against the requested direction and source count, and passes on only the
 * fields the Web reads.
 * @param {{
 *   environment?: Record<string, unknown>,
 *   input?: { direction: 'en_to_zh' | 'zh_to_en', sources: string[] },
 *   fetchImpl?: typeof globalThis.fetch,
 *   timeoutMs?: number,
 *   now?: () => number,
 * }} [options]
 * @returns {Promise<Response>}
 */
export async function proxyOfficialCollisionsRequest({
  environment,
  input,
  fetchImpl = globalThis.fetch,
  timeoutMs = 8_000,
  now = Date.now,
} = {}) {
  if (!validOfficialCollisionsRequest(input)) return errorResponse('site_invalid_request');
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  const found = await lookupCapabilities({ environment, fetchImpl, timeoutMs, now });
  if (!found.ok) return found.response;
  if (!found.capabilities.includes(CAPABILITY_OFFICIAL_TERM_COLLISIONS)) {
    return errorResponse('official_collisions_unavailable');
  }
  const admission = await admitRequest(environment, 'terms', 0);
  if (!admission.ok) return admission.response;
  return upstreamJsonCall({
    fetchImpl,
    configured,
    endpoint: 'v1/terms/official-collisions',
    method: 'POST',
    body: JSON.stringify(input),
    timeoutMs,
    projectErrors: true,
    responseLimit: OFFICIAL_COLLISION_LIMITS.responseBytes,
    settle: settleWith(configured, OFFICIAL_COLLISIONS_SHAPE, (body) => validOfficialCollisionsResponse(body, input)),
  });
}

/**
 * Parse a client `POST /api/terms/official-collisions` request.
 * @param {Request} request
 * @returns {Promise<{ok: true, input: { direction: 'en_to_zh' | 'zh_to_en', sources: string[] }} | {ok: false, response: Response}>}
 */
export async function parseOfficialCollisionsRequest(request) {
  return parseTypedRequest(request, OFFICIAL_COLLISION_LIMITS.requestBytes,
    (value) => (validOfficialCollisionsRequest(value) ? { input: value } : null));
}

/**
 * @param {Request} request
 * @returns {{ok: true, query: string} | {ok: false, response: Response}}
 */
export function parseTermsRequest(request) {
  let query;
  try {
    query = new URL(request.url).searchParams.get('q');
  } catch {
    query = null;
  }
  if (!nonEmptyString(query) || Array.from(query.trim()).length > 200 || query.length > 4096) {
    return { ok: false, response: errorResponse('site_invalid_request') };
  }
  return { ok: true, query };
}

/**
 * Parse a client `GET /api/terms/localized` request (`q`, required `source_lang` in `zh|en|ja|ko`,
 * optional integer `limit` in `1..5`, optional `match` in `exact|candidates`).
 * @param {Request} request
 * @returns {{ok: true, query: string, sourceLang: 'zh' | 'en' | 'ja' | 'ko', limit?: number, match?: 'exact' | 'candidates'} | {ok: false, response: Response}}
 */
export function parseLocalizedTermsRequest(request) {
  let params;
  try {
    params = new URL(request.url).searchParams;
  } catch {
    return { ok: false, response: errorResponse('site_invalid_request') };
  }
  const qValues = params.getAll('q');
  const langValues = params.getAll('source_lang');
  const limitValues = params.getAll('limit');
  const matchValues = params.getAll('match');
  if (qValues.length !== 1 || langValues.length !== 1 || limitValues.length > 1 || matchValues.length > 1) {
    return { ok: false, response: errorResponse('site_invalid_request') };
  }
  const query = qValues[0];
  const sourceLang = langValues[0];
  if (!validLocalizedTermQuery(query) || !isLocalizedSourceLang(sourceLang)) {
    return { ok: false, response: errorResponse('site_invalid_request') };
  }
  /** @type {{ok: true, query: string, sourceLang: 'zh' | 'en' | 'ja' | 'ko', limit?: number, match?: 'exact' | 'candidates'}} */
  const parsed = { ok: true, query, sourceLang };
  if (limitValues.length === 1) {
    const rawLimit = limitValues[0];
    if (!/^[1-5]$/u.test(rawLimit)) {
      return { ok: false, response: errorResponse('site_invalid_request') };
    }
    parsed.limit = Number(rawLimit);
  }
  if (matchValues.length === 1) {
    const rawMatch = matchValues[0];
    if (!isLocalizedMatchMode(rawMatch)) {
      return { ok: false, response: errorResponse('site_invalid_request') };
    }
    parsed.match = rawMatch;
  }
  return parsed;
}

/**
 * @param {Request} request
 * @returns {Promise<{ok: true, input: Record<string, any>, run: string | null} | {ok: false, response: Response}>}
 */
export async function parseDocumentTranslationRequest(request) {
  // A header, so that the body stays what Core reads and an older server ignores it. An unusable one is no number: every send is charged.
  const run = request.headers.get(TRANSLATION_RUN_HEADER) ?? '';
  return parseTypedRequest(request, MAX_SITE_DOCUMENT_REQUEST_BYTES,
    (value) => (documentSource(value) ? { input: value, run: /^[\w.-]{16,64}$/u.test(run) ? run : null } : null));
}

/**
 * @param {Request} request
 * @returns {Promise<
 *   {ok: true, input: {source: string, target: string, direction: 'en' | 'zh', resolutions?: object[]}, features: {dense: boolean, reason: boolean, ambiguous: boolean}}
 *   | {ok: false, response: Response}
 * >}
 */
export async function parseReviewRequest(request) {
  return parseTypedRequest(request, MAX_SITE_REVIEW_REQUEST_BYTES, (value) => {
    const features = parseReviewFeatures(request.headers.get(REVIEW_FEATURES_HEADER),
      plainObject(value) ? value.review_version : undefined);
    return features !== null && validReviewInput(value, features) ? { input: value, features } : null;
  });
}

/**
 * @param {Request} request
 * @returns {Promise<{ok: true, input: object} | {ok: false, response: Response}>}
 */
export async function parseSemanticReviewRequest(request) {
  return parseTypedRequest(request, MAX_SITE_REQUEST_BYTES,
    (value) => (validSemanticReviewRequest(value) ? { input: value } : null));
}

/**
 * A client JSON body of at most `limit` bytes, handed to `accept`: the fields the caller gets on success, or null when the value (or
 * its headers) is unacceptable.
 * @param {Request} request
 * @param {number} limit
 * @param {(value: any) => (Record<string, unknown> | null)} accept
 * @returns {Promise<{ok: true} | {ok: false, response: Response}>}
 */
async function parseTypedRequest(request, limit, accept) {
  if (!strictJsonContentType(request.headers.get('content-type') ?? '')) {
    return { ok: false, response: errorResponse('site_invalid_request') };
  }
  const contentLength = request.headers.get('content-length');
  if (contentLength !== null) {
    const declared = Number(contentLength);
    if (!Number.isSafeInteger(declared) || declared < 0 || declared > limit) {
      return { ok: false, response: errorResponse('site_request_too_large') };
    }
  }
  const requestBody = await readBoundedRequestBody(request, limit);
  if (!requestBody.ok) return { ok: false, response: errorResponse(requestBody.reason) };
  let value;
  try {
    value = JSON.parse(requestBody.text);
  } catch {
    return { ok: false, response: errorResponse('site_invalid_request') };
  }
  const fields = accept(value);
  return fields === null ? { ok: false, response: errorResponse('site_invalid_request') } : { ok: true, ...fields };
}

async function readBoundedRequestBody(request, limit = MAX_SITE_REQUEST_BYTES) {
  if (!request.body) return { ok: true, text: '' };
  const reader = request.body.getReader();
  const chunks = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > limit) {
        cancelWithoutWaiting(reader);
        return { ok: false, reason: 'site_request_too_large' };
      }
      chunks.push(value);
    }
  } catch {
    cancelWithoutWaiting(reader);
    return { ok: false, reason: 'site_invalid_request' };
  } finally {
    try { reader.releaseLock(); } catch { /* already released */ }
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  try {
    return { ok: true, text: new TextDecoder('utf-8', { fatal: true }).decode(bytes) };
  } catch {
    return { ok: false, reason: 'site_invalid_request' };
  }
}
