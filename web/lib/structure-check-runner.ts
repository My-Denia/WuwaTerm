// Unified local-first Layer 1 structure-check runner shared by manual workbench
// checks (workbench-long-ops.ts) and incremental TM reuse verification
// (workbench-tm-translate.ts). Runs all checkable segments in a single local
// WASM Web Worker batch (0 HTTP requests) and transparently falls back to
// POST /api/structure-checks whenever the local kernel is unavailable, fails to
// load, or returns a response that fails strict structure-check-v1 validation.
// Zero React imports.
import { validStructureCheckResponse } from './structure-check.js';
import type { StructureFinding, StructureState } from './structure-layer.ts';
import type { WorkbenchHost } from './workbench-store.ts';
import { runFailure } from './workbench-transport.ts';

export type StructureCheckItem = {
  id: string;
  key: string;
  source: string;
  target: string;
};

export type StructureCheckBatch = {
  check_version: string;
  segments: Array<{ segment_id: string; source: string; target: string }>;
};

export type StructureCheckRunOutcome =
  | {
      status: 'aborted';
    }
  | {
      status: 'done';
      mode: 'local-wasm' | 'http';
      results: StructureState['results'];
      checks: string[];
      checkedIds: string[];
    }
  | {
      status: 'failed';
      mode: 'http';
      results: StructureState['results'];
      checks: string[];
      checkedIds: string[];
      error: { reason: string; requestId?: string };
    };

type ValidatedStructureAnswer = {
  checks: string[];
  segments: Array<{
    segment_id: string | null;
    findings: StructureFinding[];
    omitted_findings: number;
    layout: StructureState['results'][string]['layout'];
  }>;
};

function recordAnswer(
  answer: ValidatedStructureAnswer,
  keyOf: ReadonlyMap<string, string>,
  results: StructureState['results'],
  checkedIds: string[],
): string[] {
  for (const segment of answer.segments) {
    if (typeof segment.segment_id !== 'string') continue;
    checkedIds.push(segment.segment_id);
    const key = keyOf.get(segment.segment_id);
    if (key) {
      results[key] = {
        findings: segment.findings,
        omitted: segment.omitted_findings,
        layout: segment.layout,
      };
    }
  }
  return [...answer.checks];
}

export async function runStructureChecksLocalFirst(input: {
  host: WorkbenchHost;
  items: readonly StructureCheckItem[];
  batches: readonly StructureCheckBatch[];
  signal: AbortSignal;
  isLive: () => boolean;
}): Promise<StructureCheckRunOutcome> {
  const { host, items, batches, signal, isLive } = input;
  if (!batches.length) {
    return { status: 'done', mode: 'local-wasm', results: {}, checks: [], checkedIds: [] };
  }

  const keyOf = new Map(items.map(item => [item.id, item.key]));
  const allSegments = batches.flatMap(batch => batch.segments);

  // 1. Prefer the local WASM text kernel in a Web Worker: all segments in one
  //    batch with 0 HTTP requests and 0 review quota cost.
  if (!isLive() || signal.aborted) return { status: 'aborted' };
  const local = await host.runLocalStructureChecks(allSegments, signal);
  if (!isLive() || signal.aborted) {
    return { status: 'aborted' };
  }
  if (local.ok) {
    const candidate = { request_id: 'local-wasm', ...local.result };
    if (validStructureCheckResponse(candidate, { segments: allSegments })) {
      const results: StructureState['results'] = {};
      const checkedIds: string[] = [];
      const checks = recordAnswer(local.result as ValidatedStructureAnswer, keyOf, results, checkedIds);
      return { status: 'done', mode: 'local-wasm', results, checks, checkedIds };
    }
    // Defensive protocol/schema mismatch: fall through transparently to HTTP.
  } else if (local.reason === 'aborted') {
    return { status: 'aborted' };
  }

  // 2. Transparent HTTP fallback when running in SSR/Node, when Web Workers are
  //    unavailable, or if the local WASM asset fails to load or validate.
  const results: StructureState['results'] = {};
  const checkedIds: string[] = [];
  let checks: string[] = [];
  try {
    for (const batch of batches) {
      const { response, value } = await host.post('/api/structure-checks', batch, {
        signal,
        allowInvalidJson: true,
      });
      if (!isLive()) return { status: 'aborted' };
      host.onPoolRefresh();
      const body = value && typeof value === 'object' ? value as Record<string, unknown> : null;
      if (!response.ok) {
        const failure = runFailure(response, body);
        return {
          status: 'failed',
          mode: 'http',
          results,
          checks,
          checkedIds,
          error: { reason: failure.code, ...(failure.requestId ? { requestId: failure.requestId } : {}) },
        };
      }
      if (!validStructureCheckResponse(body, batch)) {
        return {
          status: 'failed',
          mode: 'http',
          results,
          checks,
          checkedIds,
          error: { reason: 'responseInvalid' },
        };
      }
      checks = recordAnswer(body as unknown as ValidatedStructureAnswer, keyOf, results, checkedIds);
    }
    return { status: 'done', mode: 'http', results, checks, checkedIds };
  } catch {
    if (!isLive()) return { status: 'aborted' };
    return {
      status: 'failed',
      mode: 'http',
      results,
      checks,
      checkedIds,
      error: { reason: 'requestFailed' },
    };
  }
}
