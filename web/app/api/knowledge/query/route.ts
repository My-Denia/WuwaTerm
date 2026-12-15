import {
  parseKnowledgeQueryRequest,
  proxyKnowledgeQueryRequest,
  runtimeEnvironment,
} from '../../../../lib/wuwaterm-proxy.js';

export const dynamic = 'force-dynamic';

export async function POST(request: Request): Promise<Response> {
  const parsed = await parseKnowledgeQueryRequest(request);
  if (!parsed.ok) return parsed.response;
  return proxyKnowledgeQueryRequest({ environment: await runtimeEnvironment(), input: parsed.input });
}
