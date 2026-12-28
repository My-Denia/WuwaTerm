// Single-slot lifetimes for the Core text kernel's stateful handles
// (`LqaSession` and `FormatsDocument`, Web wrapper 0.4.0 / Core 0.27.0).
//
// Both kernel handle tables are fixed size (16 slots), so a cache holds at most
// one handle of each kind: acquiring a new identity frees the previous handle
// first, and every path that can drop a kernel frees what it owned. The cache is
// shared by the Worker realm (`structure-kernel.worker.ts`) and the direct
// main-thread fallback (`structure-worker-client.ts`); it only depends on the
// wrapper types, never on React or the Workbench.
import {
  WuwaTermKernelError,
  type ColumnSelection,
  type FormatsDocumentHandle,
  type FormatsExportData,
  type FormatsHandleExportRequest,
  type FormatsParseData,
  type FormatsParseRequest,
  type FormatsProofsheetData,
  type FormatsResult,
  type LqaPlanSelection,
  type LqaPlanWithoutExpectedTarget,
  type LqaReport,
  type LqaSessionHandle,
  type LqaSnapshot,
  type ProofsheetSelection,
  type ReviewResult,
  type SrtQaData,
  type SrtQaSelection,
  type StructuredError,
  type WuwaTermTextKernel,
} from './wasm/index.mjs';

type KernelHandle = { free(): void };
type CachedHandle<T extends KernelHandle> = { kernel: WuwaTermTextKernel; key: string; handle: T };

export type KernelSessions = {
  lqa: CachedHandle<LqaSessionHandle> | null;
  formats: CachedHandle<FormatsDocumentHandle> | null;
};

export function createKernelSessions(): KernelSessions {
  return { lqa: null, formats: null };
}

/**
 * Deterministic identity of a parsed document: its format, file name, the
 * kernel's SHA-256 of the exact raw text, and the column selection the handle
 * was parsed with. The name is part of the identity because the cached
 * document owns the export file name (`b-translated.csv`) and the reconfigure
 * result (`b.csv`): two files with identical bytes but different names must
 * never share a handle. The digest is content-addressed, so different bytes
 * cannot collide.
 */
export function formatsDocumentKey(data: {
  kind: string;
  filename: string;
  raw_sha256: string;
  columns?: { source: number; target?: number | null } | null;
}): string {
  const target = data.columns?.target;
  return `${data.kind}|${data.filename}|${data.raw_sha256}|${data.columns?.source ?? ''}|${target === null || target === undefined ? '' : target}`;
}

/** Key of a Web structured envelope (`sourceColIndex`/`targetColIndex`, -1 = none). */
export function formatsEnvelopeKey(envelope: {
  kind: string;
  filename: string;
  rawSha256: string;
  sourceColIndex?: number;
  targetColIndex?: number;
}): string {
  const target = envelope.targetColIndex !== undefined && envelope.targetColIndex >= 0
    ? envelope.targetColIndex
    : null;
  return formatsDocumentKey({
    kind: envelope.kind,
    filename: envelope.filename,
    raw_sha256: envelope.rawSha256,
    columns: envelope.sourceColIndex === undefined
      ? null
      : { source: envelope.sourceColIndex, target },
  });
}

function canonicalLqaSnapshotJson(snapshot: LqaSnapshot): string {
  const normalized: Record<string, unknown> = { direction: snapshot.direction };
  if (snapshot.official_pairs !== undefined) {
    normalized.official_pairs = snapshot.official_pairs;
  }
  normalized.segments = snapshot.segments.map(seg => {
    const entry: Record<string, unknown> = {};
    if (seg.ignored !== undefined) entry.ignored = seg.ignored;
    if (seg.protected !== undefined) entry.protected = seg.protected;
    entry.source = seg.source;
    entry.target = seg.target;
    return entry;
  });
  if (snapshot.terms !== undefined) {
    normalized.terms = snapshot.terms.map(term => ({
      direction: term.direction,
      kind: term.kind,
      source: term.source,
      target: term.target,
    }));
  }
  if (snapshot.truncated !== undefined) {
    normalized.truncated = snapshot.truncated;
  }
  return JSON.stringify(normalized);
}

const lqaSnapshotKeys = new WeakMap<LqaSnapshot, Promise<string>>();

/**
 * Content key of an LQA snapshot. Keys are emitted in canonical alphabetical
 * order before hashing, so the same snapshot built twice hashes the same; the
 * digest is what crosses the Worker boundary instead of the full snapshot.
 * Snapshots are immutable, so one object keeps its computed key across the
 * scan→plan and fallback calls instead of canonicalizing and hashing again.
 */
export function lqaSnapshotKey(snapshot: LqaSnapshot): Promise<string> {
  const cached = lqaSnapshotKeys.get(snapshot);
  if (cached) return cached;
  const key = computeLqaSnapshotKey(snapshot);
  lqaSnapshotKeys.set(snapshot, key);
  key.catch(() => {
    if (lqaSnapshotKeys.get(snapshot) === key) lqaSnapshotKeys.delete(snapshot);
  });
  return key;
}

async function computeLqaSnapshotKey(snapshot: LqaSnapshot): Promise<string> {
  const text = canonicalLqaSnapshotJson(snapshot);
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) {
    // No digest available: the exact canonical text is still a safe identity
    // as long as it stays inside one realm (the direct fallback path).
    return text;
  }
  const digest = await subtle.digest('SHA-256', new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
}

function freeQuietly(handle: KernelHandle | null | undefined): void {
  if (!handle) return;
  try {
    handle.free();
  } catch {
    // The owning kernel instance may already be gone; the slot went with it.
  }
}

export function acquireLqaSession(
  sessions: KernelSessions,
  kernel: WuwaTermTextKernel,
  key: string,
  snapshot: LqaSnapshot,
): LqaSessionHandle {
  const cached = sessions.lqa;
  if (cached && cached.kernel === kernel && cached.key === key) return cached.handle;
  sessions.lqa = null;
  freeQuietly(cached?.handle);
  const handle = kernel.openLqaSession(snapshot);
  sessions.lqa = { kernel, key, handle };
  return handle;
}

function withLqaSession<T>(
  sessions: KernelSessions, kernel: WuwaTermTextKernel, key: string, snapshot: LqaSnapshot,
  ask: (handle: LqaSessionHandle) => ReviewResult<T>,
): ReviewResult<T> {
  try {
    return ask(acquireLqaSession(sessions, kernel, key, snapshot));
  } catch (error) {
    const recovered = recoverError(error);
    if (recovered) return recovered;
    throw error;
  }
}

export function releaseLqaSession(sessions: KernelSessions): void {
  const cached = sessions.lqa;
  sessions.lqa = null;
  freeQuietly(cached?.handle);
}

/**
 * Parse a document once and keep it. The previous document is freed first so
 * the table holds this cache's single slot even when parsing fails.
 */
export function acquireFormatsDocument(
  sessions: KernelSessions,
  kernel: WuwaTermTextKernel,
  request: FormatsParseRequest,
): FormatsResult<FormatsParseData> {
  const cached = sessions.formats;
  sessions.formats = null;
  freeQuietly(cached?.handle);
  try {
    const handle = kernel.openFormatsDocument(request);
    sessions.formats = { kernel, key: formatsDocumentKey(handle.parsed), handle };
    return { ok: true, data: handle.parsed };
  } catch (error) {
    const recovered = recoverError(error);
    if (recovered) return recovered;
    throw error;
  }
}

/**
 * Opening a document or an LQA session reports failures by throwing the serialized
 * `{ ok:false, error }` envelope; recover it so callers keep the same
 * structured error (code, line, slot, cue) the stateless endpoint returns.
 */
function recoverError(error: unknown): { ok: false; error: StructuredError } | null {
  if (!(error instanceof WuwaTermKernelError)) return null;
  try {
    const parsed = JSON.parse(error.message) as { ok?: unknown; error?: StructuredError };
    if (parsed && parsed.ok === false && parsed.error && typeof parsed.error.code === 'string') {
      return { ok: false, error: parsed.error };
    }
  } catch {
    // Not an envelope: a table/allocation failure stays a hard error.
  }
  return null;
}

export function exportFormatsFromSession(
  sessions: KernelSessions,
  kernel: WuwaTermTextKernel,
  documentKey: string,
  request: FormatsHandleExportRequest,
): FormatsResult<FormatsExportData> | null {
  const cached = sessions.formats;
  if (!cached || cached.kernel !== kernel || cached.key !== documentKey) return null;
  return cached.handle.export(request);
}

export function srtQaFormatsFromSession(
  sessions: KernelSessions,
  kernel: WuwaTermTextKernel,
  documentKey: string,
  request: SrtQaSelection,
): FormatsResult<SrtQaData> | null {
  const cached = sessions.formats;
  if (!cached || cached.kernel !== kernel || cached.key !== documentKey) return null;
  return cached.handle.srtQa(request);
}

export function exportProofsheetFromSession(
  sessions: KernelSessions,
  kernel: WuwaTermTextKernel,
  documentKey: string,
  request: ProofsheetSelection,
): FormatsResult<FormatsProofsheetData> | null {
  const cached = sessions.formats;
  if (!cached || cached.kernel !== kernel || cached.key !== documentKey) return null;
  return cached.handle.exportProofsheet(request);
}

export function reconfigureFormatsSession(
  sessions: KernelSessions,
  kernel: WuwaTermTextKernel,
  documentKey: string,
  columns: ColumnSelection,
): FormatsResult<FormatsParseData> | null {
  const cached = sessions.formats;
  if (!cached || cached.kernel !== kernel || cached.key !== documentKey) return null;
  const result = cached.handle.reconfigureCsv({ columns });
  if (result.ok) cached.key = formatsDocumentKey(result.data);
  return result;
}

/** Frees the cached document when `documentKey` is omitted or matches it. */
export function releaseFormatsSession(sessions: KernelSessions, documentKey?: string): boolean {
  const cached = sessions.formats;
  if (!cached) return false;
  if (documentKey !== undefined && cached.key !== documentKey) return false;
  sessions.formats = null;
  freeQuietly(cached.handle);
  return true;
}

export function releaseKernelSessions(sessions: KernelSessions): void {
  releaseLqaSession(sessions);
  releaseFormatsSession(sessions);
}

export async function scanLqaSession(
  sessions: KernelSessions,
  kernel: WuwaTermTextKernel,
  snapshot: LqaSnapshot,
): Promise<{ result: ReviewResult<LqaReport>; sessionKey: string }> {
  const key = await lqaSnapshotKey(snapshot);
  return { result: withLqaSession(sessions, kernel, key, snapshot, handle => handle.scan({ includePositions: true })), sessionKey: key };
}

/** Plans on the cached session when `sessionKey` still names it; `null` means fall back. */
export function planLqaSession(
  sessions: KernelSessions,
  kernel: WuwaTermTextKernel,
  selection: LqaPlanSelection,
  sessionKey: string | null,
): ReviewResult<LqaPlanWithoutExpectedTarget> | null {
  if (!sessionKey) return null;
  const cached = sessions.lqa;
  if (!cached || cached.kernel !== kernel || cached.key !== sessionKey) return null;
  const request: LqaPlanSelection & { omit_expected_target: true } = { ...selection, omit_expected_target: true };
  return cached.handle.plan(request);
}

export async function planLqaWithSnapshot(
  sessions: KernelSessions,
  kernel: WuwaTermTextKernel,
  snapshot: LqaSnapshot,
  selection: LqaPlanSelection,
  knownKey?: string,
): Promise<ReviewResult<LqaPlanWithoutExpectedTarget>> {
  const key = knownKey ?? await lqaSnapshotKey(snapshot);
  return withLqaSession(sessions, kernel, key, snapshot, handle => handle.plan({ ...selection, omit_expected_target: true }));
}
