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
import {
  HEX64,
  isPlainObject,
  isUnique,
  matches,
  matchesSpan,
  scalarCount,
  stripWire,
  z,
  zBoundedText,
  zCount,
  zFiniteNumber,
  zHex64,
  zNonBlankScalarString,
  zNullableBoundedText,
  zRequestId,
  zSpan,
} from './wire-schema.js';
export { configuredUpstream, runtimeEnvironment } from './hosted-core.js';
import { MAX_CHOICES, MAX_V4_CHOICES, REASON_VALUES, REASON_VALUES_V5, validAlignments, validReport } from './manuscript.js';
import { revisionOf } from './review-report.js';
import {
  CAPABILITIES_SCHEMA,
  CAPABILITY_DICTIONARY_IDENTITY,
  CAPABILITY_KNOWLEDGE_RETRIEVAL,
  CAPABILITY_SEMANTIC_REVIEW,
  SEMANTIC_REVIEW_SCHEMA,
  projectCapabilities,
  validCapabilitiesResponse,
  validSemanticReviewRequest,
  validSemanticReviewResponse,
  verifySemanticReviewIdentity,
} from './semantic-review.js';
import {
  KNOWLEDGE_LIMITS,
  KNOWLEDGE_QUERY_SCHEMA,
  buildUpstreamKnowledgeQueryBody,
  validKnowledgeQueryRequest,
  validKnowledgeQueryResponse,
} from './knowledge-query.js';
import {
  CAPABILITY_KNOWLEDGE_INSPECT,
  KNOWLEDGE_INSPECT_LIMITS,
  KNOWLEDGE_INSPECT_SCHEMA,
  buildUpstreamKnowledgeInspectBody,
  validKnowledgeInspectRequest,
  validKnowledgeInspectResponse,
} from './knowledge-inspect.js';
import {
  CAPABILITY_LOCALIZED_TERMS,
  CAPABILITY_LOCALIZED_TERMS_CANDIDATES,
  LOCALIZED_TERM_CANDIDATES_SCHEMA,
  LOCALIZED_TERM_LIMITS,
  LOCALIZED_TERMS_SCHEMA,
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
  OFFICIAL_COLLISIONS_SCHEMA,
  validOfficialCollisionsRequest,
  validOfficialCollisionsResponse,
} from './official-collisions.js';
import {
  CAPABILITY_STRUCTURE_CHECK,
  STRUCTURE_CHECK_SCHEMA,
  STRUCTURE_LIMITS,
  validStructureCheckRequest,
  validStructureCheckResponse,
} from './structure-check.js';
import {
  CAPABILITY_TARGETED_REPAIR,
  CAPABILITY_TARGETED_REVIEW,
  TARGETED_REPAIR_LIMITS,
  TARGETED_REPAIR_SCHEMA,
  TARGETED_REVIEW_LIMITS,
  TARGETED_REVIEW_SCHEMA,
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

// Core statuses whose JSON error body carries a code the client sees, mapped by `projectApiError`.
const PROJECTED_ERROR_STATUSES = Object.freeze([400, 401, 403, 413, 422, 429, 500, 503, 504]);
const API_ERROR_CODES = Object.freeze([
  'unauthorized', 'forbidden', 'rate_limited', 'payload_too_large',
  'invalid_request', 'input_too_long', 'llm_unavailable',
  'llm_budget_exhausted', 'knowledge_unavailable', 'localized_terms_unavailable', 'internal', 'done_misaligned',
]);
const ALLOWED_ERROR_CODES_BY_STATUS = Object.freeze({
  400: ['invalid_request'],
  401: ['unauthorized'],
  403: ['forbidden'],
  413: ['payload_too_large'],
  422: ['input_too_long', 'invalid_request', 'done_misaligned'],
  429: ['rate_limited'],
  500: ['internal'],
  503: ['internal', 'llm_unavailable', 'llm_budget_exhausted', 'knowledge_unavailable', 'localized_terms_unavailable'],
  504: ['internal'],
});

const UTF8_ENCODER = new TextEncoder();

function jsonResponse(status, body, extraHeaders) {
  return new Response(JSON.stringify(body), { status, headers: extraHeaders ? { ...JSON_HEADERS, ...extraHeaders } : JSON_HEADERS });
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

// ---- Review feature header helpers ----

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

function reviewFeatureTokens(features) {
  const tokens = REVIEW_FEATURE_TOKENS.filter((token) => featureOn(token, features));
  return tokens.length ? tokens.join(',') : null;
}

function honoredReviewFeatures(headerValue, asked) {
  if (headerValue === null) return null;
  const echoed = new Set(headerValue.split(',').map((token) => token.trim()));
  const honored = REVIEW_FEATURE_TOKENS.filter((token) => echoed.has(token) && featureOn(token, asked));
  return honored.length ? honored.join(',') : null;
}

// ---- Zod v4-mini schemas for proxy-owned Core routes ----

const META_SCHEMA = z.strictObject({
  api_version: zBoundedText(128),
  llm_configured: z.boolean(),
  request_id: zRequestId,
  schema_version: zNullableBoundedText(),
  service_version: zBoundedText(128),
  source_changelist: zNullableBoundedText(),
  source_commit: zNullableBoundedText(),
  source_game_version: zNullableBoundedText(),
  source_profile: zNullableBoundedText(),
  source_resource_version: zNullableBoundedText(),
  term_count: zCount,
});

const DICTIONARY_SCHEMA = z.strictObject({
  request_id: zRequestId,
  revision: zHex64,
  schema_version: zNullableBoundedText(),
  source_commit: zNullableBoundedText(),
  source_game_version: zNullableBoundedText(),
  term_count: zCount,
});

const TERMS_SCHEMA = z.strictObject({
  matches: z.array(z.strictObject({
    category: zBoundedText(256),
    en: zBoundedText(2_000),
    reason: zBoundedText(256),
    score: zFiniteNumber.check(z.gte(0), z.lte(100)),
    zh: zBoundedText(2_000),
  })).check(z.maxLength(5)),
  query: zBoundedText(4_096),
  request_id: zRequestId,
});

const ERROR_SCHEMA = z.strictObject({
  error: z.strictObject({
    code: z.enum(API_ERROR_CODES),
    message: zBoundedText(2_000),
    detail: z.optional(z.nullable(zBoundedText(128))),
  }),
  request_id: zRequestId,
});

const REVIEW_SOURCE_SCHEMA = z.strictObject({
  source_file: zBoundedText(4_096),
  source_id: zBoundedText(1_024),
});

function reviewResponseSchema(v2) {
  const candidateFields = {
    category: zBoundedText(256),
    en: zBoundedText(2_000),
    sources: z.array(REVIEW_SOURCE_SCHEMA).check(z.maxLength(8)),
    zh: zBoundedText(2_000),
    ...(v2 ? { candidate_id: zHex64 } : {}),
  };
  const findingFields = {
    candidates: z.array(z.strictObject(candidateFields)).check(z.maxLength(8)),
    candidates_truncated: z.boolean(),
    id: zBoundedText(8_192),
    rule_id: zBoundedText(256),
    source_span: z.nullable(zSpan),
    target_span: z.nullable(zSpan),
    verdict: z.enum(['verified_constraint', 'confirmed_conflict', 'needs_review', 'not_evaluated']),
    ...(v2 ? { reason: z.optional(z.nullable(z.string())) } : {}),
  };
  return z.strictObject({
    coverage: z.strictObject({
      evaluated: zCount,
      not_evaluated: zCount,
      rules: z.array(zBoundedText(256)),
    }),
    dictionary: z.strictObject({
      schema_version: zNullableBoundedText(),
      source_commit: zNullableBoundedText(),
      term_count: zCount,
      ...(v2 ? { revision: zHex64 } : {}),
    }),
    findings: z.array(z.strictObject(findingFields)).check(z.maxLength(v2 ? MAX_V4_CHOICES : 32)),
    request_id: zRequestId,
    rule_version: z.literal(v2 ? 'review-v2' : 'review-v1'),
    source_revision: zHex64,
    target_revision: zHex64,
    truncated: z.boolean(),
    ...(v2 ? { matcher_revision: zHex64 } : {}),
  });
}

const REVIEW_V1_SCHEMA = reviewResponseSchema(false);
const REVIEW_V2_SCHEMA = reviewResponseSchema(true);

const REVIEW_V1_RESOLUTION_SCHEMA = z.union([
  z.strictObject({ choice: z.literal('official_pair'), mention_id: zBoundedText(8_192), zh: zBoundedText(2_000), en: zBoundedText(2_000) }),
  z.strictObject({ choice: z.literal('not_a_term'), mention_id: zBoundedText(8_192) }),
]);

const REVIEW_V1_INPUT_SCHEMA = z.strictObject({
  source: zNonBlankScalarString(2_000),
  target: zNonBlankScalarString(2_000),
  direction: z.enum(['en', 'zh']),
  review_version: z.optional(z.literal('review-v1')),
  resolutions: z.optional(z.array(REVIEW_V1_RESOLUTION_SCHEMA)),
}).check(z.refine((body) => !Object.hasOwn(body, 'review_version') || body.review_version === 'review-v1'));

const REVIEW_V2_RESOLUTION_SCHEMA = z.union([
  z.strictObject({ mention_id: zBoundedText(8_192), choice: z.literal('not_a_term') }),
  z.strictObject({ mention_id: zBoundedText(8_192), choice: z.literal('official_pair'), candidate_id: zHex64 }),
]);

const REVIEW_V2_CONTEXT_SCHEMA = z.strictObject({
  dictionary_revision: zHex64,
  matcher_revision: zHex64,
  rule_version: z.literal('review-v2'),
  source_revision: zHex64,
});

const REVIEW_V2_INPUT_SCHEMA = z.strictObject({
  source: zNonBlankScalarString(2_000),
  target: zNonBlankScalarString(2_000),
  direction: z.enum(['en', 'zh']),
  review_version: z.literal('review-v2'),
  alignments: z.optional(z.array(z.unknown())),
  resolutions: z.optional(z.array(REVIEW_V2_RESOLUTION_SCHEMA)),
  resolution_context: z.optional(REVIEW_V2_CONTEXT_SCHEMA),
}).check(z.refine((body) => (
  ['alignments', 'resolutions', 'resolution_context'].every((key) => !Object.hasOwn(body, key) || body[key] !== undefined)
  && (!Object.hasOwn(body, 'alignments') || validAlignments(body.alignments, body.source, body.target))
  && (!(body.resolutions?.length || Object.hasOwn(body, 'resolution_context')) || body.resolution_context !== undefined)
)));

function validReviewInput(value, features = NO_REVIEW_FEATURES) {
  if (!isPlainObject(value)) return false;
  if (value.review_version === 'review-v2') {
    if (!matches(REVIEW_V2_INPUT_SCHEMA, value)) return false;
    const resolutions = value.resolutions ?? [];
    const maxItems = features.dense ? MAX_V4_CHOICES : MAX_CHOICES;
    return resolutions.length <= maxItems && isUnique(resolutions.map((item) => item.mention_id));
  }
  return matches(REVIEW_V1_INPUT_SCHEMA, value);
}

function validReviewBody(value, input, features = NO_REVIEW_FEATURES) {
  if (input.review_version === 'review-v2') {
    const limits = {
      items: features.dense ? MAX_V4_CHOICES : MAX_CHOICES,
      reason: features.reason,
      reasons: features.ambiguous ? REASON_VALUES_V5 : REASON_VALUES,
    };
    return validReport(value, input.source, input.target, limits)
      && value.rule_version === 'review-v2'
      && typeof value.matcher_revision === 'string' && HEX64.test(value.matcher_revision);
  }
  if (!matches(REVIEW_V1_SCHEMA, value)) return false;
  const sourceChars = Array.from(input.source);
  const targetChars = Array.from(input.target);
  return value.findings.every((finding) => (
    (finding.source_span === null || (finding.source_span.text.length <= 8_000 && matchesSpan(finding.source_span, sourceChars, { allowEmpty: true })))
    && (finding.target_span === null || (finding.target_span.text.length <= 8_000 && matchesSpan(finding.target_span, targetChars, { allowEmpty: true })))
  ));
}

// ---- Stream & HTTP transport primitives ----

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
      .some((directive) => directive.trim().toLowerCase() === 'no-store');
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

const strictContentType = (value, expected) => value.split(';', 1)[0].trim().toLowerCase() === expected;
const strictJsonContentType = (value) => strictContentType(value, 'application/json');
const strictEventStreamContentType = (value) => strictContentType(value, 'text/event-stream');

async function readWithAbort(reader, signal) {
  if (!signal) return reader.read();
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
    cancelable.cancel()?.catch?.(() => {});
  } catch {
    // Cancellation errors are intentionally not exposed or logged.
  }
}

function rejectUpstream(upstream, reason) {
  cancelWithoutWaiting(upstream.body);
  return errorResponse(reason);
}

async function readBoundedStream(body, { limit, signal = null, tooLarge, onError, badUtf8 }) {
  if (!body) return { ok: true, text: '' };
  const reader = body.getReader();
  const chunks = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await readWithAbort(reader, signal);
      if (done) break;
      total += value.byteLength;
      if (total > limit) {
        cancelWithoutWaiting(reader);
        return { ok: false, reason: tooLarge };
      }
      chunks.push(value);
    }
  } catch {
    cancelWithoutWaiting(reader);
    return { ok: false, reason: onError() };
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
    return { ok: false, reason: badUtf8 };
  }
}

async function readBoundedBody(upstream, signal, limit = MAX_UPSTREAM_BYTES) {
  const contentLength = upstream.headers.get('content-length');
  if (contentLength !== null) {
    const parsed = Number(contentLength);
    if (!Number.isSafeInteger(parsed) || parsed < 0 || parsed > limit) {
      cancelWithoutWaiting(upstream.body);
      return { ok: false, reason: 'upstream_response_too_large' };
    }
  }
  return readBoundedStream(upstream.body, {
    limit,
    signal,
    tooLarge: 'upstream_response_too_large',
    onError: () => (signal.aborted ? 'upstream_timeout' : 'upstream_network_error'),
    badUtf8: 'upstream_invalid_json',
  });
}

function projectedErrorReason(code, status) {
  if (code === 'unauthorized') return 'upstream_unauthorized';
  if (code === 'forbidden') return 'upstream_forbidden';
  if (code === 'rate_limited') return 'upstream_rate_limited';
  if (code === 'internal') return status === 504 ? 'upstream_timeout' : 'upstream_unavailable';
  return code;
}

async function projectApiError(upstream, controller, configured, upstreamUrl, endpoint = null, environment = null) {
  const raw = await readBoundedBody(upstream, controller.signal);
  if (!raw.ok) return errorResponse(raw.reason);
  let body;
  try {
    body = stripWire(ERROR_SCHEMA, JSON.parse(raw.text));
  } catch {
    return errorResponse('upstream_invalid_json');
  }
  if (!matches(ERROR_SCHEMA, body) || ALLOWED_ERROR_CODES_BY_STATUS[upstream.status]?.includes(body.error.code) !== true) {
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

// Answers with Core's body stripped to `schema`, judged by `valid`; the sensitive-value check reads everything Core sent,
// so a value that must not leave the server is refused even in a field this Web would drop.
function settleWith(configured, schema, valid, reply = (body) => jsonResponse(200, body)) {
  return async (upstreamBody, context) => {
    const body = stripWire(schema, upstreamBody);
    if (!await valid(body) || sensitiveToUpstream(upstreamBody, configured, context.upstreamUrl)) {
      return errorResponse('upstream_schema_mismatch');
    }
    return reply(body, context);
  };
}

const COARSE_STATUS_REASONS = Object.freeze({
  401: 'upstream_unauthorized',
  403: 'upstream_forbidden',
  404: 'upstream_not_found',
  429: 'upstream_rate_limited',
  504: 'upstream_timeout',
});

async function upstreamJsonCall({
  fetchImpl, configured, endpoint, method = 'POST', body, headers = {}, timeoutMs, projectErrors = true,
  responseLimit = MAX_UPSTREAM_BYTES, settle, environment = null, nonProjected5xxReason = 'upstream_unavailable',
}) {
  const upstreamUrl = new URL(endpoint, configured.baseUrl);
  const auth = coreAuth(configured);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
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
    if (upstream.status !== 200) {
      const reason = COARSE_STATUS_REASONS[upstream.status]
        ?? (upstream.status >= 500 ? nonProjected5xxReason : 'upstream_network_error');
      return rejectUpstream(upstream, reason);
    }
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

// ---- Table-driven JSON endpoint registry ----

const JSON_ENDPOINTS = Object.freeze({
  meta: {
    endpoint: 'v1/meta',
    method: 'GET',
    quotaBucket: 'meta',
    defaultTimeoutMs: 8_000,
    projectErrors: false,
    responseSchema: META_SCHEMA,
    validateResponse: (body) => matches(META_SCHEMA, body),
    reply: (body) => jsonResponse(200, {
      schema_version: body.schema_version,
      source_commit: body.source_commit,
      game_version: body.source_game_version,
      resource_version: body.source_resource_version,
      changelist: body.source_changelist,
      term_count: body.term_count,
      request_id: body.request_id,
    }),
  },
  dictionary: {
    endpoint: 'v1/dictionary',
    method: 'GET',
    capability: CAPABILITY_DICTIONARY_IDENTITY,
    unavailableReason: 'dictionary_identity_unavailable',
    quotaBucket: 'meta',
    defaultTimeoutMs: 8_000,
    responseSchema: DICTIONARY_SCHEMA,
    validateResponse: (body) => matches(DICTIONARY_SCHEMA, body),
    reply: (body) => jsonResponse(200, {
      revision: body.revision,
      schema_version: body.schema_version,
      source_commit: body.source_commit,
      game_version: body.source_game_version,
      term_count: body.term_count,
      request_id: body.request_id,
    }),
  },
  terms: {
    endpoint: (_input, ctx) => `v1/terms?${new URLSearchParams({ q: ctx.normalizedQuery })}`,
    method: 'GET',
    quotaBucket: 'terms',
    defaultTimeoutMs: 8_000,
    responseSchema: TERMS_SCHEMA,
    validateResponse: (body) => matches(TERMS_SCHEMA, body),
  },
  localizedTerms: {
    endpoint: (_input, ctx) => `v1/terms/localized?${ctx.search}`,
    method: 'GET',
    quotaBucket: 'terms',
    defaultTimeoutMs: 8_000,
    responseSchema: (_input, ctx) => (ctx.useCandidates ? LOCALIZED_TERM_CANDIDATES_SCHEMA : LOCALIZED_TERMS_SCHEMA),
    validateResponse: (body, _input, ctx) => (
      ctx.useCandidates ? validLocalizedTermCandidatesBody : validLocalizedTermsBody
    )(body, { query: ctx.normalizedQuery, sourceLang: ctx.sourceLang, limit: ctx.expectedLimit }),
  },
  review: {
    endpoint: 'v1/reviews',
    quotaBucket: 'review',
    defaultTimeoutMs: 30_000,
    headers: (input, ctx) => ({
      ...(input.review_version === 'review-v2' ? { 'X-WuwaTerm-Matcher-Basis': '1' } : {}),
      ...(ctx.tokens ? { 'X-WuwaTerm-Review-Features': ctx.tokens } : {}),
    }),
    responseSchema: (input) => (input.review_version === 'review-v2' ? REVIEW_V2_SCHEMA : REVIEW_V1_SCHEMA),
    validateResponse: async (report, input, ctx) => validReviewBody(report, input, ctx.features)
      && (input.review_version !== 'review-v2'
        || (report.source_revision === await revisionOf(input.source)
          && report.target_revision === await revisionOf(input.target))),
    reply: (report, { upstream }, _input, ctx) => {
      const honored = honoredReviewFeatures(upstream.headers.get(REVIEW_FEATURES_HEADER), ctx.features);
      return jsonResponse(200, report, honored ? { 'X-WuwaTerm-Review-Features': honored } : undefined);
    },
  },
  semanticReview: {
    endpoint: 'v1/semantic-reviews',
    capability: CAPABILITY_SEMANTIC_REVIEW,
    unavailableReason: 'semantic_review_unavailable',
    quotaBucket: 'translations',
    characters: (input) => Math.max(scalarCount(input.source), scalarCount(input.target)),
    chargeAfter: true,
    passEnvironment: true,
    defaultTimeoutMs: 100_000,
    requestLimit: MAX_SITE_REQUEST_BYTES,
    validateInput: validSemanticReviewRequest,
    responseSchema: SEMANTIC_REVIEW_SCHEMA,
    validateResponse: async (body, input) => validSemanticReviewResponse(body, input.source, input.target)
      && verifySemanticReviewIdentity(body, input.source, input.target),
  },
  structureCheck: {
    endpoint: 'v1/structure-checks',
    capability: CAPABILITY_STRUCTURE_CHECK,
    unavailableReason: 'structure_check_unavailable',
    quotaBucket: 'review',
    defaultTimeoutMs: 30_000,
    requestLimit: STRUCTURE_LIMITS.requestBytes,
    responseLimit: STRUCTURE_LIMITS.responseBytes,
    validateInput: validStructureCheckRequest,
    responseSchema: STRUCTURE_CHECK_SCHEMA,
    validateResponse: validStructureCheckResponse,
  },
  targetedReview: {
    endpoint: 'v1/reviews/targets',
    capability: CAPABILITY_TARGETED_REVIEW,
    unavailableReason: 'targeted_review_unavailable',
    quotaBucket: 'review',
    defaultTimeoutMs: 30_000,
    requestLimit: TARGETED_REVIEW_LIMITS.requestBytes,
    responseLimit: TARGETED_REVIEW_LIMITS.responseBytes,
    validateInput: validTargetedReviewRequest,
    responseSchema: TARGETED_REVIEW_SCHEMA,
    validateResponse: validTargetedReviewResponse,
  },
  targetedRepair: {
    endpoint: 'v1/reviews/repair-preview',
    capability: CAPABILITY_TARGETED_REPAIR,
    unavailableReason: 'targeted_repair_unavailable',
    quotaBucket: 'review',
    defaultTimeoutMs: 30_000,
    requestLimit: TARGETED_REPAIR_LIMITS.requestBytes,
    responseLimit: TARGETED_REPAIR_LIMITS.responseBytes,
    validateInput: validTargetedRepairRequest,
    responseSchema: TARGETED_REPAIR_SCHEMA,
    validateResponse: async (body, input) => validTargetedRepairResponse(body, input)
      && verifyTargetedRepairIdentity(body, input),
  },
  knowledgeQuery: {
    endpoint: 'v1/knowledge/query',
    capability: CAPABILITY_KNOWLEDGE_RETRIEVAL,
    unavailableReason: 'knowledge_unavailable',
    quotaBucket: 'terms',
    defaultTimeoutMs: 8_000,
    requestLimit: KNOWLEDGE_LIMITS.requestBytes,
    responseLimit: KNOWLEDGE_LIMITS.responseBytes,
    validateInput: validKnowledgeQueryRequest,
    buildBody: buildUpstreamKnowledgeQueryBody,
    checkPayloadBytes: true,
    responseSchema: KNOWLEDGE_QUERY_SCHEMA,
    validateResponse: validKnowledgeQueryResponse,
  },
  knowledgeInspect: {
    endpoint: 'v1/knowledge/inspect',
    capability: CAPABILITY_KNOWLEDGE_INSPECT,
    unavailableReason: 'knowledge_inspect_unavailable',
    quotaBucket: 'terms',
    defaultTimeoutMs: 8_000,
    requestLimit: KNOWLEDGE_INSPECT_LIMITS.requestBytes,
    responseLimit: KNOWLEDGE_INSPECT_LIMITS.responseBytes,
    validateInput: validKnowledgeInspectRequest,
    buildBody: buildUpstreamKnowledgeInspectBody,
    checkPayloadBytes: true,
    responseSchema: KNOWLEDGE_INSPECT_SCHEMA,
    validateResponse: validKnowledgeInspectResponse,
  },
  officialCollisions: {
    endpoint: 'v1/terms/official-collisions',
    capability: CAPABILITY_OFFICIAL_TERM_COLLISIONS,
    unavailableReason: 'official_collisions_unavailable',
    capTimeout: true,
    quotaBucket: 'terms',
    defaultTimeoutMs: 8_000,
    requestLimit: OFFICIAL_COLLISION_LIMITS.requestBytes,
    responseLimit: OFFICIAL_COLLISION_LIMITS.responseBytes,
    validateInput: validOfficialCollisionsRequest,
    responseSchema: OFFICIAL_COLLISIONS_SCHEMA,
    validateResponse: validOfficialCollisionsResponse,
  },
});

async function proxyEndpoint(spec, {
  environment,
  input,
  fetchImpl = globalThis.fetch,
  timeoutMs = spec.defaultTimeoutMs,
  now,
  ctx = {},
  skipCapabilityCheck = false,
  onAdmitted,
} = {}) {
  if (spec.validateInput && !spec.validateInput(input, ctx)) return errorResponse('site_invalid_request');
  const method = spec.method ?? 'POST';
  let payload;
  if (method !== 'GET') {
    payload = JSON.stringify(spec.buildBody ? spec.buildBody(input) : input);
    if (spec.checkPayloadBytes && UTF8_ENCODER.encode(payload).byteLength > spec.requestLimit) {
      return errorResponse('site_request_too_large');
    }
  }
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  if (spec.capability && !skipCapabilityCheck) {
    const found = await lookupCapabilities({
      environment,
      fetchImpl,
      ...(spec.capTimeout ? { timeoutMs } : {}),
      ...(now ? { now } : {}),
    });
    if (!found.ok) return found.response;
    if (!found.capabilities.includes(spec.capability)) return errorResponse(spec.unavailableReason);
  }
  const characters = spec.characters ? spec.characters(input) : 0;
  const admission = await admitRequest(environment, spec.quotaBucket, characters);
  if (!admission.ok) return admission.response;
  onAdmitted?.();

  const endpoint = typeof spec.endpoint === 'function' ? spec.endpoint(input, ctx) : spec.endpoint;
  const schema = typeof spec.responseSchema === 'function' ? spec.responseSchema(input, ctx) : spec.responseSchema;
  const reply = spec.chargeAfter
    ? async (body) => {
      const charged = await chargeCharacters(environment, characters);
      return charged.ok ? jsonResponse(200, body) : charged.response;
    }
    : spec.reply
      ? (body, context) => spec.reply(body, context, input, ctx)
      : (body) => jsonResponse(200, body);

  return upstreamJsonCall({
    fetchImpl,
    configured,
    endpoint,
    method,
    body: payload,
    headers: spec.headers ? spec.headers(input, ctx) : undefined,
    timeoutMs,
    projectErrors: spec.projectErrors ?? true,
    responseLimit: spec.responseLimit ?? MAX_UPSTREAM_BYTES,
    environment: spec.passEnvironment ? environment : null,
    settle: settleWith(configured, schema, (body) => spec.validateResponse(body, input, ctx), reply),
  });
}

// ---- Capabilities & Dictionary / Terms caches ----

const CAPABILITY_TTL_MS = 300_000;
const CAPABILITY_FAILURE_TTL_MS = 30_000;
const capabilityCache = new WeakMap();
const DICTIONARY_TTL_MS = 60_000;
const DICTIONARY_FAILURE_TTL_MS = 10_000;
const dictionaryCache = new WeakMap();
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

// Not admitted through the shared pool: Core gives this probe its own window.
async function fetchCapabilities(configured, fetchImpl, timeoutMs) {
  let projected = null;
  const response = await upstreamJsonCall({
    fetchImpl,
    configured,
    endpoint: 'v1/capabilities',
    method: 'GET',
    timeoutMs,
    projectErrors: true,
    nonProjected5xxReason: 'upstream_network_error',
    settle: settleWith(configured, CAPABILITIES_SCHEMA, validCapabilitiesResponse, (listed) => {
      projected = projectCapabilities(listed);
      return jsonResponse(200, projected);
    }),
  });
  return projected ? { ok: true, ...projected } : { ok: false, response };
}

/**
 * Cached capability lookup (300 s for success, 30 s for failure).
 * Failures keep only status and body text so every caller gets a fresh Response.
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
  const replay = (entry) => (entry.ok
    ? { ok: true, capabilities: [...entry.capabilities], request_id: entry.request_id }
    : { ok: false, response: new Response(entry.text, { status: entry.status, headers: JSON_HEADERS }) });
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

// ---- Exported proxy handlers ----

/** @param {{ environment?: Record<string, unknown>, fetchImpl?: typeof globalThis.fetch, timeoutMs?: number }} [options] @returns {Promise<Response>} */
export async function proxyCapabilitiesRequest({ environment, fetchImpl = globalThis.fetch, timeoutMs = 8_000 } = {}) {
  const found = await lookupCapabilities({ environment, fetchImpl, timeoutMs });
  return found.ok ? jsonResponse(200, { capabilities: found.capabilities, request_id: found.request_id }) : found.response;
}

/** @param {{ environment?: Record<string, unknown>, fetchImpl?: typeof globalThis.fetch, timeoutMs?: number, forceRefresh?: boolean }} [options] @returns {Promise<Response>} */
export async function proxyMetaRequest(options = {}) {
  return proxyEndpoint(JSON_ENDPOINTS.meta, options);
}

/** @param {{ environment?: Record<string, unknown>, query?: string, fetchImpl?: typeof globalThis.fetch, timeoutMs?: number, now?: () => number }} [options] @returns {Promise<Response>} */
export async function proxyTermsRequest({
  environment,
  query,
  fetchImpl = globalThis.fetch,
  timeoutMs = 8_000,
  now = Date.now,
} = {}) {
  if (!nonEmptyString(query) || scalarCount(query.trim()) > 200 || query.length > 4096) return errorResponse('site_invalid_request');
  const configured = configuredUpstream(environment);
  if (!configured || typeof fetchImpl !== 'function') return errorResponse('site_not_configured');
  const normalizedQuery = query.trim();
  const cacheKey = `${knownDictionaryRevision(environment, configured)}\u0000${normalizedQuery}`;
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
  const response = await proxyEndpoint(JSON_ENDPOINTS.terms, {
    environment, fetchImpl, timeoutMs, ctx: { normalizedQuery },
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

/** @param {{ environment?: Record<string, unknown>, query?: string, sourceLang?: 'zh' | 'en' | 'ja' | 'ko', limit?: number, match?: 'exact' | 'candidates', fetchImpl?: typeof globalThis.fetch, timeoutMs?: number, now?: () => number }} [options] @returns {Promise<Response>} */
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
  if (!validLocalizedTermQuery(query) || !isLocalizedSourceLang(sourceLang)
    || (limit !== undefined && !validLocalizedTermLimit(limit))
    || (match !== undefined && !isLocalizedMatchMode(match))) {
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
  const normalizedQuery = query.trim();
  const search = new URLSearchParams({ q: normalizedQuery, source_lang: sourceLang });
  if (limit !== undefined) search.set('limit', String(limit));
  if (useCandidates) search.set('match', 'candidates');
  return proxyEndpoint(JSON_ENDPOINTS.localizedTerms, {
    environment,
    fetchImpl,
    timeoutMs,
    ctx: { normalizedQuery, sourceLang, expectedLimit: limit ?? LOCALIZED_TERM_LIMITS.defaultLimit, useCandidates, search },
  });
}

/** @param {{ environment?: Record<string, unknown>, fetchImpl?: typeof globalThis.fetch, timeoutMs?: number, now?: () => number, forceRefresh?: boolean }} [options] @returns {Promise<Response>} */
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
    const response = await proxyEndpoint(JSON_ENDPOINTS.dictionary, {
      environment,
      fetchImpl,
      timeoutMs,
      skipCapabilityCheck: true,
      onAdmitted: () => { if (slot) runGen = ++slot.generation; },
    });
    const text = await response.text();
    const retryAfter = response.headers.get('retry-after');
    let parsedReason = null;
    let revision = null;
    try {
      const parsed = JSON.parse(text);
      if (response.status === 200) revision = parsed?.revision ?? null;
      else parsedReason = parsed?.reason ?? null;
    } catch { /* non-JSON body */ }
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
  try { return replay(await run); } finally { if (slot && slot.inflight === run) slot.inflight = null; }
}

/** @param {{ environment?: Record<string, unknown>, input?: Record<string, any>, features?: { dense?: boolean, reason?: boolean, ambiguous?: boolean }, fetchImpl?: typeof globalThis.fetch, timeoutMs?: number }} [options] @returns {Promise<Response>} */
export async function proxyReviewRequest({
  environment,
  input,
  features: requested,
  fetchImpl = globalThis.fetch,
  timeoutMs = 30_000,
} = {}) {
  const features = normalizeReviewFeatures(requested);
  if ((features.dense || features.reason || features.ambiguous) && input?.review_version !== 'review-v2') return errorResponse('site_invalid_request');
  if (features.ambiguous && !features.reason) return errorResponse('site_invalid_request');
  if (!validReviewInput(input, features)) return errorResponse('site_invalid_request');
  return proxyEndpoint(JSON_ENDPOINTS.review, {
    environment, input, fetchImpl, timeoutMs, ctx: { features, tokens: reviewFeatureTokens(features) },
  });
}

/** @typedef {{ environment?: Record<string, unknown>, input?: Record<string, any>, fetchImpl?: typeof globalThis.fetch, timeoutMs?: number, now?: () => number }} ProxyJsonOptions */

/** @param {ProxyJsonOptions} [options] @returns {Promise<Response>} */
export const proxySemanticReviewRequest = (options = {}) => proxyEndpoint(JSON_ENDPOINTS.semanticReview, options);
/** @param {ProxyJsonOptions} [options] @returns {Promise<Response>} */
export const proxyStructureCheckRequest = (options = {}) => proxyEndpoint(JSON_ENDPOINTS.structureCheck, options);
/** @param {ProxyJsonOptions} [options] @returns {Promise<Response>} */
export const proxyTargetedReviewRequest = (options = {}) => proxyEndpoint(JSON_ENDPOINTS.targetedReview, options);
/** @param {ProxyJsonOptions} [options] @returns {Promise<Response>} */
export const proxyTargetedRepairPreviewRequest = (options = {}) => proxyEndpoint(JSON_ENDPOINTS.targetedRepair, options);
/** @param {ProxyJsonOptions} [options] @returns {Promise<Response>} */
export const proxyKnowledgeQueryRequest = (options = {}) => proxyEndpoint(JSON_ENDPOINTS.knowledgeQuery, options);
/** @param {ProxyJsonOptions} [options] @returns {Promise<Response>} */
export const proxyKnowledgeInspectRequest = (options = {}) => proxyEndpoint(JSON_ENDPOINTS.knowledgeInspect, options);
/** @param {ProxyJsonOptions} [options] @returns {Promise<Response>} */
export const proxyOfficialCollisionsRequest = (options = {}) => proxyEndpoint(JSON_ENDPOINTS.officialCollisions, options);

// ---- Document translation SSE stream proxy ----

function formatProjectedSseFrame(eventName, payload) {
  return `event: ${eventName}\ndata: ${JSON.stringify(payload)}\n\n`;
}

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

function relayEventStream({ opened, signal, project, errorFrame }) {
  const { upstream, controller, cleanup, touch, hasTimedOut } = opened;
  const upstreamReader = upstream.body.getReader();
  const decoder = new TextDecoder('utf-8', { fatal: false });
  let buffer = '';
  let totalBytes = 0;
  let closed = false;

  const frameBytes = (text) => UTF8_ENCODER.encode(text).byteLength;
  const pendingSeparatorLength = (text) => {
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
    streamController.enqueue(UTF8_ENCODER.encode(errorFrame(message, retryable)));
    streamController.close();
  };
  const rejectOversizeFrame = (streamController) => fail(streamController, 'Upstream stream frame exceeded size limit.');

  const emitBlock = async (streamController, rawBlock) => {
    if (closed) return 'stop';
    const projected = await project(rawBlock);
    if (closed) return 'stop';
    if (!projected.ok) {
      fail(streamController, 'Upstream stream event violated schema.');
      return 'stop';
    }
    if (projected.isDraft) totalBytes -= frameBytes(rawBlock);
    if (projected.frame) streamController.enqueue(UTF8_ENCODER.encode(projected.frame));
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
        const pendingSeparator = pendingSeparatorLength(buffer);
        if (frameBytes(buffer.slice(0, buffer.length - pendingSeparator)) > MAX_SSE_FRAME_BYTES) {
          rejectOversizeFrame(streamController);
          return 'stop';
        }
        return emitted ? 'emitted' : 'continue';
      }
      const rawBlock = buffer.slice(0, match.index);
      buffer = buffer.slice(match.index + match[0].length);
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
          if (closed) return;
          if (done) {
            buffer += decoder.decode();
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
            streamController.enqueue(UTF8_ENCODER.encode(errorFrame(
              hasTimedOut() ? 'Upstream translation stream timed out.' : 'Upstream translation stream interrupted.', true,
            )));
          } catch { /* Stream controller already closed. */ }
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

/** @param {{ environment?: Record<string, unknown>, input?: Record<string, any>, run?: string | null, fetchImpl?: typeof globalThis.fetch, timeoutMs?: number, idleTimeoutMs?: number, signal?: AbortSignal }} [options] @returns {Promise<Response>} */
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

  const counts = new Map();
  const occurrence = (text) => {
    const index = counts.get(text) ?? 0;
    counts.set(text, index + 1);
    return { text, index };
  };
  const unitText = ({ start, end }, limit = 2_000) => {
    let from = source.unit(start);
    let to = source.unit(end);
    while (from < to && !DOCUMENT_CONTENT.test(source.text[from])) from += 1;
    while (from < to && !DOCUMENT_CONTENT.test(source.text[to - 1])) to -= 1;
    return to > from && source.point(to) - source.point(from) <= limit ? source.text.slice(from, to) : '';
  };
  const received = [];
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
  const [scope] = ranges.scope;
  let single = null;
  if (run && ranges.scope.length === 1 && pending.count <= 2_000 && scope.end - scope.start === pending.count) {
    const text = unitText(scope, source.length > 2_000 && input.max_units > 1 ? SEGMENT_LIMIT : 2_000);
    if (text) single = { text, direction: input.to || inferAutoTranslationDirection(input.source), index: counts.get(text) ?? 0 };
  }
  const batch = run && !single && input.max_units > 1
    ? 'g' + (await revisionOf(JSON.stringify([run, input.to, input.source,
      ranges.scope.map(({ start, end }) => [start, end]), pending.done]))).slice(0, 32) : null;
  const admission = await admitRequest(environment, 'translations', Math.min(pending.count, 2_000),
    { run, direction: input.to, received, single, batch });
  if (!admission.ok) return admission.response;
  const metered = admission.left !== undefined;
  const { paidOnly } = admission;
  let left = admission.left;
  let allPaid = Boolean(!paidOnly && run);
  let remaining = 0;
  let activeUnit = null;
  let activeUnitLines = null;
  let billing = null;

  const opened = await openCoreEventStream({
    configured,
    path: 'v1/documents/translations',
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
  const quotaError = (exhausted) => (exhausted
    ? refuse('translation_pool_exhausted', 'Today’s shared translation quota is exhausted.')
    : refuse('internal', 'Shared translation quota check is temporarily unavailable.'));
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
          activeUnitLines ??= billing.text.split('\n').filter((line) => /\S/u.test(line)).length;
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

// ---- Request parsers ----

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
  const requestBody = await readBoundedStream(request.body, {
    limit,
    tooLarge: 'site_request_too_large',
    onError: () => 'site_invalid_request',
    badUtf8: 'site_invalid_request',
  });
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

/**
 * @param {any} spec
 * @returns {(request: Request) => Promise<{ ok: true, input: any } | { ok: false, response: Response }>}
 */
const makeEndpointParser = (spec) => (request) => parseTypedRequest(
  request, spec.requestLimit, (value) => (spec.validateInput(value) ? { input: value } : null),
);

export const parseSemanticReviewRequest = makeEndpointParser(JSON_ENDPOINTS.semanticReview);
export const parseStructureCheckRequest = makeEndpointParser(JSON_ENDPOINTS.structureCheck);
export const parseTargetedReviewRequest = makeEndpointParser(JSON_ENDPOINTS.targetedReview);
export const parseTargetedRepairPreviewRequest = makeEndpointParser(JSON_ENDPOINTS.targetedRepair);
export const parseKnowledgeQueryRequest = makeEndpointParser(JSON_ENDPOINTS.knowledgeQuery);
export const parseKnowledgeInspectRequest = makeEndpointParser(JSON_ENDPOINTS.knowledgeInspect);
export const parseOfficialCollisionsRequest = makeEndpointParser(JSON_ENDPOINTS.officialCollisions);

/** @param {Request} request @returns {{ ok: true, query: string } | { ok: false, response: Response }} */
export function parseTermsRequest(request) {
  let query;
  try { query = new URL(request.url).searchParams.get('q'); } catch { query = null; }
  if (!nonEmptyString(query) || scalarCount(query.trim()) > 200 || query.length > 4096) {
    return { ok: false, response: errorResponse('site_invalid_request') };
  }
  return { ok: true, query };
}

/** @param {Request} request @returns {{ ok: true, query: string, sourceLang: 'zh' | 'en' | 'ja' | 'ko', limit?: number, match?: 'exact' | 'candidates' } | { ok: false, response: Response }} */
export function parseLocalizedTermsRequest(request) {
  let params;
  try { params = new URL(request.url).searchParams; } catch {
    return { ok: false, response: errorResponse('site_invalid_request') };
  }
  const qValues = params.getAll('q');
  const langValues = params.getAll('source_lang');
  const limitValues = params.getAll('limit');
  const matchValues = params.getAll('match');
  if (qValues.length !== 1 || langValues.length !== 1 || limitValues.length > 1 || matchValues.length > 1) {
    return { ok: false, response: errorResponse('site_invalid_request') };
  }
  const [query] = qValues;
  const [sourceLang] = langValues;
  if (!validLocalizedTermQuery(query) || !isLocalizedSourceLang(sourceLang)) {
    return { ok: false, response: errorResponse('site_invalid_request') };
  }
  /** @type {{ ok: true, query: string, sourceLang: 'zh' | 'en' | 'ja' | 'ko', limit?: number, match?: 'exact' | 'candidates' }} */
  const parsed = { ok: true, query, sourceLang };
  if (limitValues.length === 1) {
    if (!/^[1-5]$/u.test(limitValues[0])) return { ok: false, response: errorResponse('site_invalid_request') };
    parsed.limit = Number(limitValues[0]);
  }
  if (matchValues.length === 1) {
    if (!isLocalizedMatchMode(matchValues[0])) return { ok: false, response: errorResponse('site_invalid_request') };
    parsed.match = matchValues[0];
  }
  return parsed;
}

/** @param {Request} request @returns {Promise<{ ok: true, input: Record<string, any>, run: string | null } | { ok: false, response: Response }>} */
export async function parseDocumentTranslationRequest(request) {
  const run = request.headers.get(TRANSLATION_RUN_HEADER) ?? '';
  return parseTypedRequest(request, MAX_SITE_DOCUMENT_REQUEST_BYTES,
    (value) => (documentSource(value) ? { input: value, run: /^[\w.-]{16,64}$/u.test(run) ? run : null } : null));
}

/** @param {Request} request @returns {Promise<{ ok: true, input: Record<string, any>, features: { dense: boolean, reason: boolean, ambiguous: boolean } } | { ok: false, response: Response }>} */
export async function parseReviewRequest(request) {
  return parseTypedRequest(request, MAX_SITE_REVIEW_REQUEST_BYTES, (value) => {
    const features = parseReviewFeatures(request.headers.get(REVIEW_FEATURES_HEADER),
      isPlainObject(value) ? value.review_version : undefined);
    return features !== null && validReviewInput(value, features) ? { input: value, features } : null;
  });
}
