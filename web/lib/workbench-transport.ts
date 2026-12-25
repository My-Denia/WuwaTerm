import { TRANSLATION_RUN_HEADER } from './document-wire.js';
import { classifyFailure } from './semantic-run.js';
import { retryAfterSeconds } from './wire-text.js';
import { workbenchFetch } from './ui-runtime.ts';

export const REVIEW_FEATURES = 'dense-128,reason-v1';
export const REVIEW_REQUEST_LIMIT = 65_536;

/**
 * The X-WuwaTerm-Review-Features value of a review: always dense-128 and reason-v1, and the session's recorded features
 * (ambiguous-mention-v1, which needs reason-v1) after them. `true` asks for the base pair only.
 */
export function reviewFeatureHeader(features: boolean | readonly string[]): string {
  const extra = Array.isArray(features) ? features.filter(token => token === 'ambiguous-mention-v1') : [];
  return [REVIEW_FEATURES, ...extra].join(',');
}

/** No response at all: offline, or the address could not be reached. A response that could not be read is not this. */
export class NetworkError extends Error {}

/** The failure code of a request that threw. */
export function thrownCode(cause: unknown): 'networkFailed' | 'requestFailed' {
  return cause instanceof NetworkError ? 'networkFailed' : 'requestFailed';
}

async function send(path: string, init: RequestInit): Promise<Response> {
  try {
    return await workbenchFetch(path, init);
  } catch (cause) {
    // fetch rejects with a TypeError only when nothing came back; an abort rejects with its own AbortError.
    throw cause instanceof TypeError ? new NetworkError(cause.message, { cause }) : cause;
  }
}

/** Send one workbench request. Callers decide when its result is still applicable. */
export async function postWorkbench(path: string, body: object, options: { signal?: AbortSignal; reviewFeatures?: boolean | readonly string[]; allowInvalidJson?: boolean } = {}) {
  const headers: Record<string, string> = { 'content-type': 'application/json' };
  if (options.reviewFeatures) headers['X-WuwaTerm-Review-Features'] = reviewFeatureHeader(options.reviewFeatures);
  const response = await send(path, {
    method: 'POST', headers, cache: 'no-store', body: JSON.stringify(body), signal: options.signal,
  });
  let value: unknown;
  if (options.allowInvalidJson) {
    try { value = await response.json(); } catch { value = null; }
  } else {
    value = await response.json();
  }
  return { response, value };
}

/** Send one streaming SSE workbench request and return the raw Response for incremental reading. */
export async function postWorkbenchStream(
  path: string,
  body: object,
  options: { signal?: AbortSignal; run?: string } = {},
): Promise<Response> {
  return send(path, {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      accept: 'text/event-stream',
      ...(options.run ? { [TRANSLATION_RUN_HEADER]: options.run } : {}),
    },
    cache: 'no-store',
    body: JSON.stringify(body),
    signal: options.signal,
  });
}

/** Translate a failed response to the existing serial-run actions. */
export function runFailure(response: Response, body: Record<string, unknown> | null) {
  const reason = typeof body?.reason === 'string' ? body.reason : 'fallback';
  const rawHeader = response.headers.get('retry-after');
  const header = Number(rawHeader);
  const retry = typeof body?.retry_after_seconds === 'number' ? body.retry_after_seconds : Number.isFinite(header) && header > 0 ? header : undefined;
  const requestId = typeof body?.request_id === 'string' && body.request_id ? body.request_id : undefined;
  const detail = typeof body?.detail === 'string' && body.detail ? body.detail : undefined;
  // An admitted refusal is advisory only. Never schedule it as a pool retry.
  const retryAfter = response.status === 429 && reason === 'upstream_rate_limited' ? retryAfterSeconds(rawHeader) : undefined;
  return {
    code: reason,
    ...(detail ? { detail } : {}),
    ...(requestId ? { requestId } : {}),
    ...(retryAfter !== undefined ? { retryAfter } : {}),
    classification: classifyFailure({ status: response.status, reason, retryAfterSeconds: retry }),
  };
}
