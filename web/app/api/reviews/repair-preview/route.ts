import {
  parseTargetedRepairPreviewRequest,
  proxyTargetedRepairPreviewRequest,
  runtimeEnvironment,
} from '@/lib/wuwaterm-proxy.js';

export const dynamic = 'force-dynamic';

export async function POST(request: Request): Promise<Response> {
  const parsed = await parseTargetedRepairPreviewRequest(request);
  if (!parsed.ok) return parsed.response;
  return proxyTargetedRepairPreviewRequest({ environment: await runtimeEnvironment(), input: parsed.input });
}
