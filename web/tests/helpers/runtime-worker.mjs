// Synthetic upstream only. This module is not a production entrypoint.
import { parseDocumentTranslationRequest, proxyDocumentTranslationRequest, proxyMetaRequest, proxyReviewRequest, proxyTermsRequest } from '../../lib/wuwaterm-proxy.js';
import { poolStatus } from '../../lib/shared-pool.js';
import { syntheticUpstreamFetch } from './synthetic-upstream.mjs';

// Core's document route for one short single-unit source. Raw ESModules cannot load the `.ts` cutter the Node fake uses.
function syntheticDocumentFetch(upstream, init) {
  const path = new URL(upstream).pathname;
  if (path.endsWith('/v1/capabilities')) {
    return Response.json({ api_version: 'v1', capabilities: ['document-translation-v1'], request_id: 'synthetic-correlation-1' });
  }
  if (!path.endsWith('/v1/documents/translations')) return syntheticUpstreamFetch(upstream);
  const length = Array.from(JSON.parse(init.body).source).length;
  const unit = { start: 0, end: length, core_start: 0, core_end: length };
  const events = [
    ['start', { request_id: 'synthetic-correlation-1', direction: 'en', units: 1, remaining: 1 }],
    ['unit', unit],
    ['segment', { ...unit, text: 'Jinhsi', kind: 'exact', dictionary_miss: false }],
    ['complete', { status: 'done', usage: { model_calls: 0 } }],
  ];
  return new Response(events.map(([event, data]) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`).join(''),
    { headers: { 'content-type': 'text/event-stream' } });
}

const worker = {
  async fetch(request, environment) {
    const url = new URL(request.url);
    if (url.pathname === '/api/pool') return poolStatus(environment);
    const fetchImpl = syntheticUpstreamFetch;
    if (url.pathname === '/api/meta') return proxyMetaRequest({ environment, fetchImpl });
    if (url.pathname === '/api/terms') return proxyTermsRequest({ environment, query: url.searchParams.get('q'), fetchImpl });
    if (url.pathname === '/api/documents/translations') {
      const parsed = await parseDocumentTranslationRequest(request);
      if (!parsed.ok) return parsed.response;
      return proxyDocumentTranslationRequest({ environment, input: parsed.input, fetchImpl: syntheticDocumentFetch, signal: request.signal });
    }
    if (url.pathname === '/api/reviews') {
      const input = await request.json();
      return proxyReviewRequest({ environment, input, fetchImpl });
    }
    return new Response(JSON.stringify({ status: 'unavailable', reason: 'not_found' }), {
      status: 404,
      headers: {
        'content-type': 'application/json; charset=utf-8',
        'cache-control': 'no-store',
        'x-robots-tag': 'noindex, nofollow, noarchive',
      },
    });
  },
};
export default worker;
