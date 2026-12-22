import {
  parseKnowledgeInspectRequest,
  proxyKnowledgeInspectRequest,
  runtimeEnvironment,
} from '../../../../lib/wuwaterm-proxy.js';

export const dynamic = 'force-dynamic';

export async function POST(request: Request): Promise<Response> {
  const parsed = await parseKnowledgeInspectRequest(request);
  if (!parsed.ok) return parsed.response;
  return proxyKnowledgeInspectRequest({ environment: await runtimeEnvironment(), input: parsed.input });
}
