import {
  parseOfficialCollisionsRequest,
  proxyOfficialCollisionsRequest,
  runtimeEnvironment,
} from '@/lib/wuwaterm-proxy.js';

export const dynamic = 'force-dynamic';

export async function POST(request: Request): Promise<Response> {
  const parsed = await parseOfficialCollisionsRequest(request);
  if (!parsed.ok) return parsed.response;
  return proxyOfficialCollisionsRequest({
    environment: await runtimeEnvironment(),
    input: parsed.input,
  });
}
