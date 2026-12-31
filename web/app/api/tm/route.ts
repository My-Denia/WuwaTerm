import {
  MAX_TM_BYTES,
  TM_ERROR_CODES,
  type TmConfirmCandidate,
  type TmConfirmResult,
  type TmEntry,
} from '../../../lib/translation-memory.ts';
import { runtimeEnvironment } from '../../../lib/wuwaterm-proxy.js';

export const dynamic = 'force-dynamic';

const JSON_HEADERS = Object.freeze({
  'cache-control': 'no-store',
  'content-type': 'application/json; charset=utf-8',
  'x-robots-tag': 'noindex, nofollow, noarchive',
});

// Allow small JSON envelope overhead above the 8 MiB `wuwaterm-tm-v1` document cap.
const MAX_TM_REQUEST_BYTES = MAX_TM_BYTES + 16_384;

const TM_ERROR_CODE_SET = new Set<string>(TM_ERROR_CODES);

type Snapshot = { entries: TmEntry[]; storageVersion: string };
type TmStoreAdapter = {
  getSnapshot: () => Snapshot;
  replaceEntries: (payload: unknown, options: { expectedVersion: string | null; forceReplace: boolean }) => Snapshot & { conflict: boolean };
  confirmEntry: (candidate: TmConfirmCandidate) => TmConfirmResult & { storageVersion: string };
  mergeEntries: (payload: unknown) => Snapshot;
  deleteEntry: (identity: Pick<TmEntry, 'direction' | 'source_text' | 'target_text' | 'prev_source_hash' | 'next_source_hash'>) => Snapshot & { deleted: boolean };
  clearEntries: () => Snapshot;
};

function jsonResponse(status: number, body: Record<string, unknown>): Response {
  return new Response(JSON.stringify(body), { status, headers: JSON_HEADERS });
}

function strictJsonContentType(value: string): boolean {
  return value.split(';', 1)[0]!.trim().toLowerCase() === 'application/json';
}

function resolveSelfhostStore(env: Record<string, unknown>): { mode: 'public' } | { mode: 'unavailable' } | { mode: 'selfhost'; store: TmStoreAdapter } {
  if (env.WUWATERM_RUNTIME_MODE !== 'selfhost') return { mode: 'public' };
  const store = env.TM_DB as TmStoreAdapter | undefined;
  if (!store || typeof store.getSnapshot !== 'function' || typeof store.replaceEntries !== 'function'
    || typeof store.confirmEntry !== 'function' || typeof store.mergeEntries !== 'function'
    || typeof store.deleteEntry !== 'function' || typeof store.clearEntries !== 'function') {
    return { mode: 'unavailable' };
  }
  return { mode: 'selfhost', store };
}

async function readBoundedText(request: Request, limit: number): Promise<{ ok: true; text: string } | { ok: false; status: number; reason: string }> {
  const contentLength = request.headers.get('content-length');
  if (contentLength !== null) {
    const parsed = Number(contentLength);
    if (!Number.isSafeInteger(parsed) || parsed < 0 || parsed > limit) {
      return { ok: false, status: 413, reason: 'tm_too_large' };
    }
  }
  if (!request.body) return { ok: true, text: '' };
  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > limit) {
        try { void reader.cancel(); } catch { /* ignore */ }
        return { ok: false, status: 413, reason: 'tm_too_large' };
      }
      chunks.push(value);
    }
  } catch {
    return { ok: false, status: 400, reason: 'site_invalid_request' };
  } finally {
    try { reader.releaseLock(); } catch { /* ignore */ }
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  try {
    return { ok: true, text: new TextDecoder('utf-8', { fatal: true }).decode(bytes) };
  } catch {
    return { ok: false, status: 400, reason: 'tm_not_json' };
  }
}

export async function GET(): Promise<Response> {
  const env = await runtimeEnvironment();
  const resolved = resolveSelfhostStore(env);
  if (resolved.mode === 'public') {
    return jsonResponse(404, { status: 'unavailable', mode: 'memory_only' });
  }
  if (resolved.mode === 'unavailable') {
    return jsonResponse(503, { status: 'unavailable', reason: 'tm_store_unavailable' });
  }
  try {
    return jsonResponse(200, { mode: 'selfhost_sqlite', ...resolved.store.getSnapshot() });
  } catch {
    return jsonResponse(503, { status: 'unavailable', reason: 'tm_store_unavailable' });
  }
}

export async function POST(request: Request): Promise<Response> {
  const env = await runtimeEnvironment();
  const resolved = resolveSelfhostStore(env);
  if (resolved.mode === 'public') {
    return jsonResponse(404, { status: 'unavailable', mode: 'memory_only' });
  }
  if (resolved.mode === 'unavailable') {
    return jsonResponse(503, { status: 'unavailable', reason: 'tm_store_unavailable' });
  }
  if (!strictJsonContentType(request.headers.get('content-type') ?? '')) {
    return jsonResponse(400, { status: 'unavailable', reason: 'site_invalid_request' });
  }
  const raw = await readBoundedText(request, MAX_TM_REQUEST_BYTES);
  if (!raw.ok) {
    return jsonResponse(raw.status, { status: 'invalid', code: raw.reason });
  }
  let body: Record<string, unknown>;
  try {
    const parsed = JSON.parse(raw.text);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return jsonResponse(400, { status: 'unavailable', reason: 'site_invalid_request' });
    }
    body = parsed as Record<string, unknown>;
  } catch {
    return jsonResponse(400, { status: 'invalid', code: 'tm_not_json' });
  }

  const action = body.action;
  try {
    if (action === 'confirm') {
      const candidate = body.candidate;
      if (!candidate || typeof candidate !== 'object' || Array.isArray(candidate)) {
        return jsonResponse(400, { status: 'unavailable', reason: 'site_invalid_request' });
      }
      // Forward omissions unchanged. Explicit null clears recorded evidence.
      const result = resolved.store.confirmEntry(candidate as TmConfirmCandidate);
      if (result.status === 'invalid') {
        const status = result.error === 'list_too_large' ? 413 : 400;
        return jsonResponse(status, { mode: 'selfhost_sqlite', ...result });
      }
      return jsonResponse(200, {
        mode: 'selfhost_sqlite',
        status: result.status,
        entry: result.entry,
        entries: result.entries,
        storageVersion: result.storageVersion,
      });
    }

    if (action === 'replace') {
      const outcome = resolved.store.replaceEntries(body.file ?? body.entries, {
        forceReplace: body.forceReplace === true,
        expectedVersion: typeof body.expectedVersion === 'string' ? body.expectedVersion : null,
      });
      if (outcome.conflict) {
        return jsonResponse(409, {
          status: 'conflict',
          code: 'tm_storage_conflict',
          mode: 'selfhost_sqlite',
          entries: outcome.entries,
          storageVersion: outcome.storageVersion,
        });
      }
      return jsonResponse(200, {
        mode: 'selfhost_sqlite',
        entries: outcome.entries,
        storageVersion: outcome.storageVersion,
      });
    }

    if (action === 'merge') {
      return jsonResponse(200, { mode: 'selfhost_sqlite', ...resolved.store.mergeEntries(body.file ?? body.entries) });
    }

    if (action === 'delete') {
      const entry = body.entry;
      if (!entry || typeof entry !== 'object' || Array.isArray(entry)) {
        return jsonResponse(400, { status: 'unavailable', reason: 'site_invalid_request' });
      }
      const e = entry as Record<string, unknown>;
      if ((e.direction !== 'en' && e.direction !== 'zh')
        || typeof e.source_text !== 'string'
        || typeof e.target_text !== 'string'
        || (e.prev_source_hash !== null && typeof e.prev_source_hash !== 'string')
        || (e.next_source_hash !== null && typeof e.next_source_hash !== 'string')) {
        return jsonResponse(400, { status: 'unavailable', reason: 'site_invalid_request' });
      }
      const outcome = resolved.store.deleteEntry({
        direction: e.direction,
        source_text: e.source_text,
        target_text: e.target_text,
        prev_source_hash: e.prev_source_hash,
        next_source_hash: e.next_source_hash,
      });
      return jsonResponse(200, {
        mode: 'selfhost_sqlite',
        deleted: outcome.deleted,
        entries: outcome.entries,
        storageVersion: outcome.storageVersion,
      });
    }

    if (action === 'clear') {
      return jsonResponse(200, { mode: 'selfhost_sqlite', ...resolved.store.clearEntries() });
    }

    return jsonResponse(400, { status: 'unavailable', reason: 'site_invalid_request' });
  } catch (error) {
    const tmCode = error && typeof error === 'object' && typeof (error as { code?: unknown }).code === 'string'
      ? (error as { code: string; detail?: unknown }).code
      : null;
    if (tmCode && TM_ERROR_CODE_SET.has(tmCode)) {
      const status = tmCode === 'tm_too_large' ? 413 : 400;
      const detail = typeof (error as { detail?: unknown }).detail === 'string' ? (error as { detail: string }).detail : '';
      return jsonResponse(status, { status: 'invalid', code: tmCode, detail });
    }
    return jsonResponse(503, { status: 'unavailable', reason: 'tm_store_unavailable' });
  }
}
