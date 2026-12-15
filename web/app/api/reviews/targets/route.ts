import {
  parseTargetedReviewRequest,
  proxyTargetedReviewRequest,
  runtimeEnvironment,
} from '@/lib/wuwaterm-proxy.js';

export const dynamic = 'force-dynamic';

export async function POST(request: Request): Promise<Response> {
  const parsed = await parseTargetedReviewRequest(request);
  if (!parsed.ok) return parsed.response;
  return proxyTargetedReviewRequest({ environment: await runtimeEnvironment(), input: parsed.input });
}
