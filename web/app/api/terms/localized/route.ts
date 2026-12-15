import {
  parseLocalizedTermsRequest,
  proxyLocalizedTermsRequest,
  runtimeEnvironment,
} from '@/lib/wuwaterm-proxy.js';

export const dynamic = 'force-dynamic';

export async function GET(request: Request): Promise<Response> {
  const parsed = parseLocalizedTermsRequest(request);
  if (!parsed.ok) return parsed.response;
  return proxyLocalizedTermsRequest({
    environment: await runtimeEnvironment(),
    query: parsed.query,
    sourceLang: parsed.sourceLang,
    limit: parsed.limit,
    match: parsed.match,
  });
}
