import {
  parseDocumentTranslationRequest,
  proxyDocumentTranslationRequest,
  runtimeEnvironment,
} from '../../../../lib/wuwaterm-proxy.js';

export const dynamic = 'force-dynamic';

export async function POST(request: Request): Promise<Response> {
  const parsed = await parseDocumentTranslationRequest(request);
  if (!parsed.ok) return parsed.response;
  return proxyDocumentTranslationRequest({
    environment: await runtimeEnvironment(),
    input: parsed.input,
    run: parsed.run,
    signal: request.signal,
  });
}
