// Single-slot lifetimes for the Core text kernel's stateful handles
// (`LqaSession` and `FormatsDocument`).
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
type CachedHandle<T extends KernelHandle, Key = string> = { kernel: WuwaTermTextKernel; key: Key; handle: T };
// The direct caller has the immutable object. A worker has the unique
// request number that carried that object into this particular worker.
type ReviewKey = LqaSnapshot | number;

export type KernelSessions = {
  lqa: CachedHandle<LqaSessionHandle, ReviewKey> | null;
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

function freeQuietly(handle: KernelHandle | null | undefined): void {
  if (!handle) return;
  try {
    handle.free();
  } catch {
    // The owning kernel instance may already be gone; the slot went with it.
  }
}

function withLqaSession<T>(
  sessions: KernelSessions, kernel: WuwaTermTextKernel, snapshot: LqaSnapshot, key: ReviewKey,
  ask: (handle: LqaSessionHandle) => ReviewResult<T>,
): ReviewResult<T> {
  try {
    if (sessions.lqa?.kernel !== kernel || sessions.lqa.key !== key) {
      releaseLqaSession(sessions);
      sessions.lqa = { kernel, key, handle: kernel.openLqaSession(snapshot) };
    }
    return ask(sessions.lqa.handle);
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

export function scanLqaSession(
  sessions: KernelSessions, kernel: WuwaTermTextKernel, snapshot: LqaSnapshot, key: ReviewKey = snapshot,
): ReviewResult<LqaReport> {
  return withLqaSession(sessions, kernel, snapshot, key, handle => handle.scan({ includePositions: true }));
}

/** A missing worker handle never grants access to the document that replaced it. */
export function planLqaSession(
  sessions: KernelSessions, kernel: WuwaTermTextKernel, selection: LqaPlanSelection, key: ReviewKey,
): ReviewResult<LqaPlanWithoutExpectedTarget> | null {
  const cached = sessions.lqa;
  if (!cached || cached.kernel !== kernel || cached.key !== key) return null;
  return cached.handle.plan({ ...selection, omit_expected_target: true });
}

export function planLqaWithSnapshot(
  sessions: KernelSessions, kernel: WuwaTermTextKernel, snapshot: LqaSnapshot,
  selection: LqaPlanSelection, key: ReviewKey = snapshot,
): ReviewResult<LqaPlanWithoutExpectedTarget> {
  return withLqaSession(sessions, kernel, snapshot, key, handle => handle.plan({ ...selection, omit_expected_target: true }));
}

// The editor and the save worker each have a single native cursor. Drafts
// carry a position, never a WASM handle. A delayed reader, an IME replacement
// or an undo can ask for an earlier position. Keep the actual commands, not
// copies of the document, for a switched-out file or an undo group longer
// than the native 50-step journal (for example a streaming translation).
type ManuscriptInput = Parameters<WuwaTermTextKernel['openManuscriptSession']>[0];
type Handle = ReturnType<WuwaTermTextKernel['openManuscriptSession']>;
export type Command = Parameters<Handle['request']>[0];
type Entry = { command: Command; step: number };
let active: { owner: ManuscriptJournal; handle: Handle; position: number; tip: number } | undefined;

export class ManuscriptJournal {
  private entries: Entry[] = [];
  private readonly input: ManuscriptInput;
  private readonly kernel: WuwaTermTextKernel;

  constructor(kernel: WuwaTermTextKernel, input: ManuscriptInput) {
    this.kernel = kernel;
    this.input = input;
  }

  free() {
    if (active?.owner !== this) return;
    active.handle.free();
    active = undefined;
  }

  at(position: number): Handle {
    if (active?.owner === this) {
      const { handle, position: from } = active;
      if (from === position) return handle;
      // Marks have no step id. A branch cut or a change of tickets
      // requires the original commands, not a different step with that id.
      const between = this.entries.slice(Math.min(from, position), Math.max(from, position));
      if (position <= active.tip && position >= active.tip - 50 && between.every(e => e.command.op !== 'mark' && e.command.op !== 'undo_to')) {
        if (from > position) {
          if (between.length === 1) handle.undo();
          else handle.undoTo(this.entries[position - 1]?.step ?? 0);
        } else {
          for (const entry of between) {
            if (handle.redo().step_id !== entry.step) throw new Error('Unexpected manuscript step');
          }
        }
        active.position = position;
        return handle;
      }
    }
    active?.owner.free();
    const handle = this.kernel.openManuscriptSession(this.input);
    try {
      for (let i = 0; i < position; i++) handle.request(this.entries[i]!.command);
      active = { owner: this, handle, position, tip: position };
      return handle;
    } catch (error) {
      handle.free();
      throw error;
    }
  }

  record(position: number, command: Command, step: number) {
    const live = active!;
    // An edit made after undo starts a new branch. Retain the old timeline
    // only for readers still displaying it. Replaying the undo also preserves
    // Rust's occurrence counter when the edits consumed fresh ids.
    if (live.tip < this.entries.length) {
      live.owner = new ManuscriptJournal(this.kernel, this.input);
      live.owner.entries = this.entries.slice(0, live.tip);
    }
    if (position < live.tip) {
      const before = this.entries[position - 1]?.step ?? 0;
      live.owner.entries.push({ command: { op: 'undo_to', step_id: before }, step: before });
    }
    live.owner.entries.push({ command, step });
    live.tip = live.position = live.owner.entries.length;
    return live;
  }
}
