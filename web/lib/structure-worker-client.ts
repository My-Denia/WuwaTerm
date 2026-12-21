// Lazy Web Worker client and direct Node/main-thread loader for the shared Core
// Rust WASM text kernel (`0.4.0`: `structure-check-v1`, `structured-formats-v1`,
// `subtitle-qa-v1`, `proofsheet-export-v1`, `consistency-lqa-v1`,
// `document-anchor-extract-v1`).
// Supports AbortSignal cancellation (discarding stale in-flight replies) and
// background Worker warm-up so structured exports stay inside browser transient
// user-activation windows. Zero React imports.
import { STRUCTURE_LIMITS } from './structure-check.js';
import type {
  LqaPlanSelectionRequest,
  StructureKernelWorkerFailureReason,
  TextKernelLqaScanReply,
  TextKernelLqaScanResult,
  TextKernelWorkerRequest,
  TextKernelWorkerResponse,
} from './structure-kernel.worker.ts';
import {
  acquireFormatsDocument,
  createKernelSessions,
  exportFormatsFromSession,
  exportProofsheetFromSession,
  lqaSnapshotKey,
  planLqaSession,
  planLqaWithSnapshot,
  reconfigureFormatsSession,
  releaseFormatsSession,
  releaseKernelSessions,
  scanLqaSession,
  srtQaFormatsFromSession,
} from './kernel-sessions.ts';
import { workbenchPath } from './ui-runtime.ts';
import {
  CONSISTENCY_LQA_VERSION,
  DOCUMENT_ANCHOR_EXTRACT_VERSION,
  PROOFSHEET_EXPORT_VERSION,
  SEGMENT_LIMIT,
  STRUCTURED_FORMATS_VERSION,
  STRUCTURE_CHECK_VERSION,
  SUBTITLE_QA_VERSION,
  loadKernel,
  type AnchorHarvest,
  type AnchorSegment,
  type ColumnSelection,
  type FormatsExportData,
  type FormatsExportProofsheetRequest,
  type FormatsExportRequest,
  type FormatsHandleExportRequest,
  type FormatsParseData,
  type FormatsParseRequest,
  type FormatsProofsheetData,
  type FormatsResult,
  type FormatsSrtQaRequest,
  type FormatsValidateSlotsData,
  type FormatsValidateSlotsRequest,
  type LqaPlanRequest,
  type LqaPlanWithoutExpectedTarget,
  type LqaReport,
  type LqaSnapshot,
  type ProofsheetSelection,
  type ReviewResult,
  type Rfc4180FormatRowsData,
  type Rfc4180FormatRowsRequest,
  type Rfc4180ParseRowsData,
  type Rfc4180ParseRowsRequest,
  type SrtQaData,
  type SrtQaSelection,
  type StructureBatchResult,
  type StructureBatchSegmentInput,
  type WuwaTermTextKernel,
} from './wasm/index.mjs';

/** Pinned static asset path and manifest metadata for `wuwaterm_text_kernel_wasm.wasm`. */
export const STRUCTURE_KERNEL_WASM_PATH = '/wasm/wuwaterm_text_kernel_wasm.wasm';
export const STRUCTURE_KERNEL_VERSION = '0.4.0';
export const STRUCTURE_KERNEL_SOURCE_COMMIT = '3b63aedb3a837412c035fef1ba6663cdf5108a0d';
export const STRUCTURE_KERNEL_WASM_SHA256 = 'e45032ba26808ce4f5390333a2f43a5946c36a09d33a7d9bd5d09d8fa962ecf1';
export const STRUCTURE_KERNEL_TIMEOUT_MS = 10_000;

export const TEXT_KERNEL_REQUIRED_CAPABILITIES = [
  STRUCTURE_CHECK_VERSION,
  STRUCTURED_FORMATS_VERSION,
  SUBTITLE_QA_VERSION,
  PROOFSHEET_EXPORT_VERSION,
  CONSISTENCY_LQA_VERSION,
  DOCUMENT_ANCHOR_EXTRACT_VERSION,
] as const;

export type LocalStructureFailureReason =
  | 'aborted'
  | 'unavailable'
  | 'timeout'
  | 'worker_error'
  | StructureKernelWorkerFailureReason;

export type TextKernelOutcome<T> =
  | { ok: true; result: T }
  | { ok: false; reason: LocalStructureFailureReason };

export type LocalStructureCheckOutcome = TextKernelOutcome<StructureBatchResult>;

export type LocalStructureChecker = (
  segments: StructureBatchSegmentInput[],
  signal?: AbortSignal,
) => Promise<LocalStructureCheckOutcome>;

export type StructureKernelClient = {
  warmup(signal?: AbortSignal): Promise<TextKernelOutcome<{ version: string }>>;
  checkBatch: LocalStructureChecker;
  formatsParse(request: FormatsParseRequest, signal?: AbortSignal): Promise<TextKernelOutcome<FormatsResult<FormatsParseData>>>;
  formatsExport(request: FormatsExportRequest, signal?: AbortSignal): Promise<TextKernelOutcome<FormatsResult<FormatsExportData>>>;
  formatsExportHandle(documentKey: string, request: FormatsHandleExportRequest, signal?: AbortSignal): Promise<TextKernelOutcome<FormatsResult<FormatsExportData>>>;
  formatsSrtQa(request: FormatsSrtQaRequest, signal?: AbortSignal): Promise<TextKernelOutcome<FormatsResult<SrtQaData>>>;
  formatsSrtQaHandle(documentKey: string, request: SrtQaSelection, signal?: AbortSignal): Promise<TextKernelOutcome<FormatsResult<SrtQaData>>>;
  formatsExportProofsheet(request: FormatsExportProofsheetRequest, signal?: AbortSignal): Promise<TextKernelOutcome<FormatsResult<FormatsProofsheetData>>>;
  formatsExportProofsheetHandle(documentKey: string, request: ProofsheetSelection, signal?: AbortSignal): Promise<TextKernelOutcome<FormatsResult<FormatsProofsheetData>>>;
  formatsReconfigure(documentKey: string, columns: ColumnSelection, signal?: AbortSignal): Promise<TextKernelOutcome<FormatsResult<FormatsParseData>>>;
  formatsRelease(documentKey?: string): void;
  formatsValidateSlots(request: FormatsValidateSlotsRequest, signal?: AbortSignal): Promise<TextKernelOutcome<FormatsResult<FormatsValidateSlotsData>>>;
  rfc4180ParseRows(request: Rfc4180ParseRowsRequest, signal?: AbortSignal): Promise<TextKernelOutcome<FormatsResult<Rfc4180ParseRowsData>>>;
  rfc4180FormatRows(request: Rfc4180FormatRowsRequest, signal?: AbortSignal): Promise<TextKernelOutcome<FormatsResult<Rfc4180FormatRowsData>>>;
  lqaScan(
    request: LqaSnapshot,
    options?: { includeAnchorsOnConflict?: boolean; signal?: AbortSignal },
  ): Promise<TextKernelOutcome<TextKernelLqaScanResult>>;
  lqaPlan(request: LqaPlanRequest, signal?: AbortSignal, snapshotKey?: string): Promise<TextKernelOutcome<ReviewResult<LqaPlanWithoutExpectedTarget>>>;
  /** Plans on the session named by `sessionKey`; `handle_miss` when it is gone. */
  lqaPlanSelection(selection: LqaPlanSelectionRequest, sessionKey: string, signal?: AbortSignal): Promise<TextKernelOutcome<ReviewResult<LqaPlanWithoutExpectedTarget>>>;
  anchorExtract(request: { segments: AnchorSegment[] }, signal?: AbortSignal): Promise<TextKernelOutcome<ReviewResult<AnchorHarvest[]>>>;
  dispose(): void;
};

export type StructureKernelClientOptions = {
  disableWorker?: boolean;
  /**
   * When true, a broken Worker is torn down and may respawn on the next call (used
   * by the shared text kernel for user-initiated retry on structured/LQA ops that
   * never fall back to HTTP). Defaults to false for Layer 1 structure checks.
   */
  allowRespawnAfterFailure?: boolean;
  wasmUrl?: string;
  expectedSha256?: string;
  expectedKernelVersion?: string;
  maxFindings?: number;
  /** Per-request timeout in ms before tearing down a hung Worker. */
  timeoutMs?: number;
  /** Injectable Worker factory for deterministic unit testing. */
  workerFactory?: () => Worker;
};

type PendingRequest = {
  resolve: (outcome: TextKernelOutcome<unknown>) => void;
  cleanup: () => void;
};

/**
 * Resolve the same-origin WASM URL with self-host basePath and a short SHA-256
 * cache-busting query so browser/CDN caches track kernel updates cleanly.
 */
export function resolveStructureKernelWasmUrl(
  baseHref?: string,
  sha256 = STRUCTURE_KERNEL_WASM_SHA256,
): string | null {
  const path = `${workbenchPath(STRUCTURE_KERNEL_WASM_PATH)}?v=${sha256.slice(0, 12)}`;
  const origin = baseHref ?? (typeof window !== 'undefined' && window.location ? window.location.href : undefined);
  if (!origin) return null;
  try {
    return new URL(path, origin).href;
  } catch {
    return null;
  }
}

export function createStructureKernelClient(options: StructureKernelClientOptions = {}): StructureKernelClient {
  const expectedSha256 = options.expectedSha256 ?? STRUCTURE_KERNEL_WASM_SHA256;
  const expectedKernelVersion = options.expectedKernelVersion ?? STRUCTURE_KERNEL_VERSION;
  const maxFindings = options.maxFindings ?? STRUCTURE_LIMITS.findings;
  const timeoutMs = options.timeoutMs ?? STRUCTURE_KERNEL_TIMEOUT_MS;
  const allowRespawn = options.allowRespawnAfterFailure === true;
  let worker: Worker | null = null;
  let workerBroken = options.disableWorker === true;
  let disposed = false;
  let nextId = 0;
  // Identity of the LQA session the Worker holds for this client; cleared
  // whenever the Worker (and with it every handle) is torn down.
  let lqaSessionKey: string | null = null;
  const pending = new Map<number, PendingRequest>();

  function teardownWorker(reason: LocalStructureFailureReason, markBroken: boolean) {
    lqaSessionKey = null;
    if (markBroken && !allowRespawn) {
      workerBroken = true;
    }
    if (worker) {
      try { worker.terminate(); } catch { /* ignore */ }
      worker = null;
    }
    const entries = [...pending.values()];
    pending.clear();
    for (const entry of entries) {
      entry.cleanup();
      entry.resolve({ ok: false, reason });
    }
  }

  function ensureWorker(): Worker | null {
    if (disposed || workerBroken) return null;
    if (worker) return worker;
    if (!options.workerFactory && (typeof window === 'undefined' || typeof Worker === 'undefined')) {
      workerBroken = true;
      return null;
    }
    try {
      const instance = options.workerFactory
        ? options.workerFactory()
        : new Worker(new URL('./structure-kernel.worker.ts', import.meta.url), { type: 'module' });
      instance.addEventListener('message', (event: MessageEvent<TextKernelWorkerResponse>) => {
        const payload = event.data;
        if (!payload || typeof payload.id !== 'number') return;
        const entry = pending.get(payload.id);
        if (!entry) return;
        pending.delete(payload.id);
        entry.cleanup();
        if (payload.ok) {
          entry.resolve({ ok: true, result: payload.result });
          return;
        }
        if (
          payload.reason === 'wasm_load_failed'
          || payload.reason === 'integrity_mismatch'
          || payload.reason === 'version_mismatch'
        ) {
          teardownWorker(payload.reason, true);
        }
        entry.resolve({ ok: false, reason: payload.reason });
      });
      instance.addEventListener('error', () => {
        teardownWorker('worker_error', true);
      });
      instance.addEventListener('messageerror', () => {
        teardownWorker('worker_error', true);
      });
      worker = instance;
      return worker;
    } catch {
      if (!allowRespawn) workerBroken = true;
      return null;
    }
  }

  function send<T>(
    buildPayload: (base: { id: number; wasmUrl: string; expectedSha256: string; expectedKernelVersion: string }) => TextKernelWorkerRequest,
    signal?: AbortSignal,
  ): Promise<TextKernelOutcome<T>> {
    if (disposed || signal?.aborted) {
      return Promise.resolve({ ok: false, reason: 'aborted' });
    }
    const wasmUrl = options.wasmUrl ?? resolveStructureKernelWasmUrl(undefined, expectedSha256);
    if (!wasmUrl) {
      return Promise.resolve({ ok: false, reason: 'unavailable' });
    }
    const instance = ensureWorker();
    if (!instance) {
      return Promise.resolve({ ok: false, reason: 'unavailable' });
    }
    const id = ++nextId;
    return new Promise<TextKernelOutcome<T>>(resolve => {
      let timerId: ReturnType<typeof globalThis.setTimeout> | null = null;
      const onAbort = () => {
        const entry = pending.get(id);
        if (!entry) return;
        pending.delete(id);
        entry.cleanup();
        resolve({ ok: false, reason: 'aborted' });
      };
      const cleanup = () => {
        signal?.removeEventListener('abort', onAbort);
        if (timerId !== null) {
          globalThis.clearTimeout(timerId);
          timerId = null;
        }
      };
      if (timeoutMs > 0 && Number.isFinite(timeoutMs)) {
        timerId = globalThis.setTimeout(() => {
          if (!pending.has(id)) return;
          teardownWorker('timeout', true);
        }, timeoutMs);
      }
      signal?.addEventListener('abort', onAbort, { once: true });
      pending.set(id, {
        resolve: resolve as (outcome: TextKernelOutcome<unknown>) => void,
        cleanup,
      });
      const request = buildPayload({ id, wasmUrl, expectedSha256, expectedKernelVersion });
      try {
        instance.postMessage(request);
      } catch {
        pending.delete(id);
        cleanup();
        teardownWorker('worker_error', true);
        resolve({ ok: false, reason: 'worker_error' });
      }
    });
  }

  return {
    warmup(signal?: AbortSignal) {
      return send<{ version: string }>(base => ({ ...base, op: 'warmup' }), signal);
    },
    checkBatch(segments: StructureBatchSegmentInput[], signal?: AbortSignal) {
      return send<StructureBatchResult>(
        base => ({ ...base, op: 'structure_check', segments, maxFindings }),
        signal,
      );
    },
    formatsParse(request: FormatsParseRequest, signal?: AbortSignal) {
      return send<FormatsResult<FormatsParseData>>(base => ({ ...base, op: 'formats_parse', request }), signal);
    },
    formatsExport(request: FormatsExportRequest, signal?: AbortSignal) {
      return send<FormatsResult<FormatsExportData>>(base => ({ ...base, op: 'formats_export', request }), signal);
    },
    formatsExportHandle(documentKey: string, request: FormatsHandleExportRequest, signal?: AbortSignal) {
      return send<FormatsResult<FormatsExportData>>(
        base => ({ ...base, op: 'formats_export_handle', documentKey, request }),
        signal,
      );
    },
    formatsSrtQa(request: FormatsSrtQaRequest, signal?: AbortSignal) {
      return send<FormatsResult<SrtQaData>>(base => ({ ...base, op: 'formats_srt_qa', request }), signal);
    },
    formatsSrtQaHandle(documentKey: string, request: SrtQaSelection, signal?: AbortSignal) {
      return send<FormatsResult<SrtQaData>>(
        base => ({ ...base, op: 'formats_srt_qa_handle', documentKey, request }),
        signal,
      );
    },
    formatsExportProofsheet(request: FormatsExportProofsheetRequest, signal?: AbortSignal) {
      return send<FormatsResult<FormatsProofsheetData>>(
        base => ({ ...base, op: 'formats_export_proofsheet', request }),
        signal,
      );
    },
    formatsExportProofsheetHandle(documentKey: string, request: ProofsheetSelection, signal?: AbortSignal) {
      return send<FormatsResult<FormatsProofsheetData>>(
        base => ({ ...base, op: 'formats_export_proofsheet_handle', documentKey, request }),
        signal,
      );
    },
    formatsReconfigure(documentKey: string, columns: ColumnSelection, signal?: AbortSignal) {
      return send<FormatsResult<FormatsParseData>>(
        base => ({ ...base, op: 'formats_reconfigure_handle', documentKey, request: { columns } }),
        signal,
      );
    },
    formatsRelease(documentKey?: string) {
      if (!worker) return;
      void send(base => ({ ...base, op: 'formats_release', ...(documentKey === undefined ? {} : { documentKey }) }))
        .catch(() => {});
    },
    formatsValidateSlots(request: FormatsValidateSlotsRequest, signal?: AbortSignal) {
      return send<FormatsResult<FormatsValidateSlotsData>>(base => ({ ...base, op: 'formats_validate_slots', request }), signal);
    },
    rfc4180ParseRows(request: Rfc4180ParseRowsRequest, signal?: AbortSignal) {
      return send<FormatsResult<Rfc4180ParseRowsData>>(base => ({ ...base, op: 'rfc4180_parse_rows', request }), signal);
    },
    rfc4180FormatRows(request: Rfc4180FormatRowsRequest, signal?: AbortSignal) {
      return send<FormatsResult<Rfc4180FormatRowsData>>(base => ({ ...base, op: 'rfc4180_format_rows', request }), signal);
    },
    lqaScan(request: LqaSnapshot, scanOptions = {}) {
      return send<TextKernelLqaScanReply>(
        base => ({
          ...base,
          op: 'lqa_scan',
          request,
          includeAnchorsOnConflict: scanOptions.includeAnchorsOnConflict === true,
        }),
        scanOptions.signal,
      ).then(outcome => {
        if (!outcome.ok) return outcome;
        lqaSessionKey = outcome.result.sessionKey;
        const result: TextKernelLqaScanResult = {
          scan: outcome.result.scan,
          anchors: outcome.result.anchors,
        };
        return { ok: true as const, result };
      });
    },
    lqaPlan(request: LqaPlanRequest, signal?: AbortSignal, snapshotKey?: string) {
      const selection: LqaPlanSelectionRequest = {
        source: request.source,
        replacement: request.replacement,
        segment_indices: request.segment_indices,
      };
      return send<ReviewResult<LqaPlanWithoutExpectedTarget>>(
        base => ({
          ...base,
          op: 'lqa_plan',
          request: selection,
          snapshot: request.snapshot,
          ...(snapshotKey === undefined ? {} : { snapshotKey }),
        }),
        signal,
      );
    },
    lqaPlanSelection(selection: LqaPlanSelectionRequest, sessionKey: string, signal?: AbortSignal) {
      if (!lqaSessionKey || lqaSessionKey !== sessionKey) {
        return Promise.resolve({ ok: false, reason: 'handle_miss' } as const);
      }
      return send<ReviewResult<LqaPlanWithoutExpectedTarget>>(
        base => ({ ...base, op: 'lqa_plan', request: selection, sessionKey }),
        signal,
      ).then(outcome => {
        if (!outcome.ok && outcome.reason === 'handle_miss') lqaSessionKey = null;
        return outcome;
      });
    },
    anchorExtract(request: { segments: AnchorSegment[] }, signal?: AbortSignal) {
      return send<ReviewResult<AnchorHarvest[]>>(base => ({ ...base, op: 'anchor_extract', request }), signal);
    },
    dispose(): void {
      if (disposed) return;
      disposed = true;
      teardownWorker('aborted', true);
    },
  };
}

// ---- Shared runtime facade (Browser Web Worker + direct Node / no-Worker real WASM) ----

let sharedWorkerClient: StructureKernelClient | null = null;
let sharedClientOverride: StructureKernelClient | null = null;
let directKernelPromise: Promise<WuwaTermTextKernel> | null = null;
const directSessions = createKernelSessions();

/** Internal signal: the cached kernel handle is gone, retry stateless. */
class HandleMissError extends Error {
  constructor() {
    super('kernel handle miss');
    this.name = 'HandleMissError';
  }
}

function verifyKernelInfo(kernel: WuwaTermTextKernel): void {
  const info = kernel.version();
  const caps = Array.isArray(info?.capabilities) ? info.capabilities : [];
  const hasAllCaps = TEXT_KERNEL_REQUIRED_CAPABILITIES.every(cap => caps.includes(cap));
  if (!info || info.version !== STRUCTURE_KERNEL_VERSION || info.segment_limit !== SEGMENT_LIMIT || !hasAllCaps) {
    throw new Error(`Unexpected WASM kernel version: ${JSON.stringify(info)}`);
  }
}

async function loadDirectWasmKernel(): Promise<WuwaTermTextKernel> {
  if (directKernelPromise) return directKernelPromise;
  const promise = (async () => {
    // Node.js runtime (unit tests, scripts, server-side): load the committed WASM binary directly.
    if (typeof window === 'undefined' && typeof process !== 'undefined' && Boolean(process.versions?.node)) {
      const fsSpec = ['node', 'fs/promises'].join(':');
      const cryptoSpec = ['node', 'crypto'].join(':');
      const urlSpec = ['node', 'url'].join(':');
      const pathSpec = ['node', 'path'].join(':');
      const [{ readFile }, { createHash }, { fileURLToPath }, { dirname, join }] = await Promise.all([
        import(/* @vite-ignore */ /* webpackIgnore: true */ fsSpec) as Promise<typeof import('node:fs/promises')>,
        import(/* @vite-ignore */ /* webpackIgnore: true */ cryptoSpec) as Promise<typeof import('node:crypto')>,
        import(/* @vite-ignore */ /* webpackIgnore: true */ urlSpec) as Promise<typeof import('node:url')>,
        import(/* @vite-ignore */ /* webpackIgnore: true */ pathSpec) as Promise<typeof import('node:path')>,
      ]);
      const wasmPath = join(dirname(fileURLToPath(import.meta.url)), '..', 'public', 'wasm', 'wuwaterm_text_kernel_wasm.wasm');
      const bytes = await readFile(wasmPath);
      const actualSha = createHash('sha256').update(bytes).digest('hex');
      if (actualSha !== STRUCTURE_KERNEL_WASM_SHA256) {
        throw new Error('WASM SHA-256 mismatch');
      }
      const kernel = await loadKernel(bytes);
      verifyKernelInfo(kernel);
      return kernel;
    }

    // Browser without Web Worker support: fetch and verify the same-origin WASM binary directly.
    const wasmUrl = resolveStructureKernelWasmUrl();
    if (!wasmUrl || typeof fetch === 'undefined') {
      throw new Error('WASM kernel unavailable');
    }
    const response = await fetch(wasmUrl, { credentials: 'same-origin' });
    if (!response.ok) {
      throw new Error(`WASM fetch failed with HTTP ${response.status}`);
    }
    const bytes = await response.arrayBuffer();
    if (typeof globalThis.crypto === 'undefined' || !globalThis.crypto.subtle) {
      throw new Error('Web Crypto subtle.digest unavailable for WASM verification');
    }
    const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes);
    const actualSha = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
    if (actualSha !== STRUCTURE_KERNEL_WASM_SHA256) {
      throw new Error('WASM SHA-256 mismatch');
    }
    const kernel = await loadKernel(bytes);
    verifyKernelInfo(kernel);
    return kernel;
  })();

  directKernelPromise = promise;
  try {
    return await promise;
  } catch (error) {
    if (directKernelPromise === promise) directKernelPromise = null;
    throw error;
  }
}

function hasInconsistencyConflict(report: LqaReport): boolean {
  for (const variantMap of Object.values(report.variants)) {
    if (Object.keys(variantMap).length >= 2) return true;
  }
  return false;
}

function canUseBrowserWorker(): boolean {
  return typeof window !== 'undefined' && typeof Worker !== 'undefined';
}

function getSharedWorkerClient(): StructureKernelClient {
  sharedWorkerClient ??= createStructureKernelClient({ allowRespawnAfterFailure: true });
  return sharedWorkerClient;
}

/**
 * Installs or clears a custom `StructureKernelClient` override for deterministic
 * unit tests (e.g. simulating Worker load failures or out-of-order async replies).
 */
export function setSharedTextKernelClientOverride(client: StructureKernelClient | null): void {
  sharedClientOverride = client;
}

/**
 * Best-effort background warm-up of the shared WASM Worker in browser sessions.
 * Safe no-op in Node/SSR and never throws.
 */
export function warmupTextKernel(): void {
  if (!canUseBrowserWorker()) return;
  void getSharedWorkerClient().warmup().catch(() => {});
}

export class TextKernelUnavailableError extends Error {
  readonly code = 'structured_kernel_unavailable' as const;
  readonly reason: LocalStructureFailureReason;
  constructor(reason: LocalStructureFailureReason, message?: string) {
    super(message ?? `WASM text kernel unavailable (${reason})`);
    this.name = 'TextKernelUnavailableError';
    this.reason = reason;
  }
}

async function runSharedOp<T>(
  workerCall: (client: StructureKernelClient) => Promise<TextKernelOutcome<T>>,
  directCall: (kernel: WuwaTermTextKernel) => T | Promise<T>,
  signal?: AbortSignal,
): Promise<T> {
  if (signal?.aborted) {
    throw new TextKernelUnavailableError('aborted', 'Operation aborted');
  }
  if (sharedClientOverride) {
    const out = await workerCall(sharedClientOverride);
    if (!out.ok) {
      if (out.reason === 'handle_miss') throw new HandleMissError();
      throw new TextKernelUnavailableError(out.reason);
    }
    return out.result;
  }
  if (canUseBrowserWorker()) {
    const out = await workerCall(getSharedWorkerClient());
    if (!out.ok) {
      if (out.reason === 'handle_miss') throw new HandleMissError();
      throw new TextKernelUnavailableError(out.reason);
    }
    return out.result;
  }
  let kernel: WuwaTermTextKernel;
  try {
    kernel = await loadDirectWasmKernel();
  } catch (error) {
    throw new TextKernelUnavailableError(
      'wasm_load_failed',
      error instanceof Error ? error.message : 'WASM kernel load failed',
    );
  }
  if (signal?.aborted) {
    throw new TextKernelUnavailableError('aborted', 'Operation aborted');
  }
  try {
    return await directCall(kernel);
  } catch (error) {
    if (error instanceof HandleMissError) throw error;
    throw new TextKernelUnavailableError(
      'execution_failed',
      error instanceof Error ? error.message : 'WASM kernel execution failed',
    );
  }
}

function toSessionExport(request: FormatsExportRequest): FormatsHandleExportRequest {
  return {
    target: request.target,
    source: request.source ?? null,
    alignments: request.alignments ?? null,
    bilingual: request.bilingual === true,
    bilingual_order: request.bilingual_order ?? 'target-first',
    include_srt_metrics: request.include_srt_metrics === true,
  };
}

function toSessionSrtQa(request: FormatsSrtQaRequest): SrtQaSelection {
  return {
    target: request.target,
    ...(request.source !== undefined ? { source: request.source } : {}),
    ...(request.alignments !== undefined ? { alignments: request.alignments } : {}),
    preset: request.preset,
    ...(request.thresholds !== undefined ? { thresholds: request.thresholds } : {}),
    ...(request.report_untranslated !== undefined ? { report_untranslated: request.report_untranslated } : {}),
  };
}

function toSessionProofsheet(request: FormatsExportProofsheetRequest): ProofsheetSelection {
  return {
    target: request.target,
    ...(request.source !== undefined ? { source: request.source } : {}),
    ...(request.alignments !== undefined ? { alignments: request.alignments } : {}),
    ...(request.segment_notes !== undefined ? { segment_notes: request.segment_notes } : {}),
    ...(request.delimiter !== undefined ? { delimiter: request.delimiter } : {}),
    ...(request.include_bom !== undefined ? { include_bom: request.include_bom } : {}),
    ...(request.eol !== undefined ? { eol: request.eol } : {}),
    ...(request.header_locale !== undefined ? { header_locale: request.header_locale } : {}),
    ...(request.neutralize_formulas !== undefined ? { neutralize_formulas: request.neutralize_formulas } : {}),
    ...(request.qa_config !== undefined ? { qa_config: request.qa_config } : {}),
  };
}

export function wasmFormatsParse(
  request: FormatsParseRequest,
  signal?: AbortSignal,
): Promise<FormatsResult<FormatsParseData>> {
  return runSharedOp(
    client => client.formatsParse(request, signal),
    kernel => acquireFormatsDocument(directSessions, kernel, request),
    signal,
  );
}

export async function wasmFormatsExport(
  request: FormatsExportRequest,
  signal?: AbortSignal,
  documentKey?: string,
): Promise<FormatsResult<FormatsExportData>> {
  if (documentKey) {
    const selection = toSessionExport(request);
    try {
      return await runSharedOp(
        client => typeof client.formatsExportHandle === 'function'
          ? client.formatsExportHandle(documentKey, selection, signal)
          : Promise.resolve({ ok: false, reason: 'handle_miss' } as const),
        kernel => {
          const result = exportFormatsFromSession(directSessions, kernel, documentKey, selection);
          if (!result) throw new HandleMissError();
          return result;
        },
        signal,
      );
    } catch (error) {
      if (!(error instanceof HandleMissError)) throw error;
    }
  }
  return runSharedOp(
    client => client.formatsExport(request, signal),
    kernel => kernel.formatsExport(request),
    signal,
  );
}

export async function wasmFormatsSrtQa(
  request: FormatsSrtQaRequest,
  signal?: AbortSignal,
  documentKey?: string,
): Promise<FormatsResult<SrtQaData>> {
  if (documentKey) {
    const selection = toSessionSrtQa(request);
    try {
      return await runSharedOp(
        client => typeof client.formatsSrtQaHandle === 'function'
          ? client.formatsSrtQaHandle(documentKey, selection, signal)
          : Promise.resolve({ ok: false, reason: 'handle_miss' } as const),
        kernel => {
          const result = srtQaFormatsFromSession(directSessions, kernel, documentKey, selection);
          if (!result) throw new HandleMissError();
          return result;
        },
        signal,
      );
    } catch (error) {
      if (!(error instanceof HandleMissError)) throw error;
    }
  }
  return runSharedOp(
    client => client.formatsSrtQa(request, signal),
    kernel => kernel.formatsSrtQa(request),
    signal,
  );
}

export async function wasmFormatsExportProofsheet(
  request: FormatsExportProofsheetRequest,
  signal?: AbortSignal,
  documentKey?: string,
): Promise<FormatsResult<FormatsProofsheetData>> {
  if (documentKey) {
    const selection = toSessionProofsheet(request);
    try {
      return await runSharedOp(
        client => typeof client.formatsExportProofsheetHandle === 'function'
          ? client.formatsExportProofsheetHandle(documentKey, selection, signal)
          : Promise.resolve({ ok: false, reason: 'handle_miss' } as const),
        kernel => {
          const result = exportProofsheetFromSession(directSessions, kernel, documentKey, selection);
          if (!result) throw new HandleMissError();
          return result;
        },
        signal,
      );
    } catch (error) {
      if (!(error instanceof HandleMissError)) throw error;
    }
  }
  return runSharedOp(
    client => client.formatsExportProofsheet(request, signal),
    kernel => kernel.formatsExportProofsheet(request),
    signal,
  );
}

/**
 * Re-scan a cached CSV/TSV document with different columns without sending the
 * raw text again; falls back to a full stateless parse when the handle is gone.
 */
export async function wasmFormatsReconfigure(
  documentKey: string,
  request: FormatsParseRequest,
  signal?: AbortSignal,
): Promise<FormatsResult<FormatsParseData>> {
  const columns = request.columns;
  // A partial test override that only implements the stateless ops must not
  // pay an extra async round-trip before the parse it does implement.
  const canTryHandle = columns !== null && columns !== undefined
    && (sharedClientOverride ? typeof sharedClientOverride.formatsReconfigure === 'function' : true);
  if (columns && canTryHandle) {
    try {
      return await runSharedOp(
        client => typeof client.formatsReconfigure === 'function'
          ? client.formatsReconfigure(documentKey, columns, signal)
          : Promise.resolve({ ok: false, reason: 'handle_miss' } as const),
        kernel => {
          const result = reconfigureFormatsSession(directSessions, kernel, documentKey, columns);
          if (!result) throw new HandleMissError();
          return result;
        },
        signal,
      );
    } catch (error) {
      if (!(error instanceof HandleMissError)) throw error;
    }
  }
  return wasmFormatsParse(request, signal);
}

/** Frees the cached structured document (all documents when `documentKey` is omitted). */
export function wasmFormatsRelease(documentKey?: string): void {
  if (sharedClientOverride) {
    sharedClientOverride.formatsRelease?.(documentKey);
    return;
  }
  if (canUseBrowserWorker()) {
    sharedWorkerClient?.formatsRelease(documentKey);
    return;
  }
  releaseFormatsSession(directSessions, documentKey);
}

export function wasmFormatsValidateSlots(
  request: FormatsValidateSlotsRequest,
  signal?: AbortSignal,
): Promise<FormatsResult<FormatsValidateSlotsData>> {
  return runSharedOp(
    client => client.formatsValidateSlots(request, signal),
    kernel => kernel.formatsValidateSlots(request),
    signal,
  );
}

export function wasmRfc4180ParseRows(
  request: Rfc4180ParseRowsRequest,
  signal?: AbortSignal,
): Promise<FormatsResult<Rfc4180ParseRowsData>> {
  return runSharedOp(
    client => client.rfc4180ParseRows(request, signal),
    kernel => kernel.rfc4180ParseRows(request),
    signal,
  );
}

export function wasmRfc4180FormatRows(
  request: Rfc4180FormatRowsRequest,
  signal?: AbortSignal,
): Promise<FormatsResult<Rfc4180FormatRowsData>> {
  return runSharedOp(
    client => client.rfc4180FormatRows(request, signal),
    kernel => kernel.rfc4180FormatRows(request),
    signal,
  );
}

export async function wasmLqaScan(
  request: LqaSnapshot,
  options: { includeAnchorsOnConflict?: boolean; signal?: AbortSignal } = {},
): Promise<TextKernelLqaScanResult> {
  return runSharedOp(
    client => client.lqaScan(request, options),
    async kernel => {
      const { result: scan } = await scanLqaSession(directSessions, kernel, request);
      let anchors: ReviewResult<AnchorHarvest[]> | null = null;
      if (options.includeAnchorsOnConflict && scan.ok && hasInconsistencyConflict(scan.data)) {
        anchors = kernel.anchorExtract({
          segments: request.segments.map(seg => ({
            source_text: seg.source,
            target_text: seg.target,
          })),
        });
      }
      return { scan, anchors };
    },
    options.signal,
  );
}

export async function wasmLqaPlan(
  request: LqaPlanRequest,
  signal?: AbortSignal,
): Promise<ReviewResult<LqaPlanWithoutExpectedTarget>> {
  const selection = {
    source: request.source,
    replacement: request.replacement,
    segment_indices: request.segment_indices,
  };
  // Only reuse the scan's session when the plan runs on exactly that snapshot;
  // the key is content-derived, so a changed draft can never hit it.
  const sessionKey = await lqaSnapshotKey(request.snapshot);
  try {
    return await runSharedOp(
      client => typeof client.lqaPlanSelection === 'function'
        ? client.lqaPlanSelection(selection, sessionKey, signal)
        : Promise.resolve({ ok: false, reason: 'handle_miss' } as const),
      kernel => {
        const planned = planLqaSession(directSessions, kernel, selection, sessionKey);
        if (!planned) throw new HandleMissError();
        return planned;
      },
      signal,
    );
  } catch (error) {
    if (!(error instanceof HandleMissError)) throw error;
  }
  return runSharedOp(
    client => client.lqaPlan(request, signal, sessionKey),
    kernel => planLqaWithSnapshot(directSessions, kernel, request.snapshot, selection, sessionKey),
    signal,
  );
}

export function wasmAnchorExtract(
  request: { segments: AnchorSegment[] },
  signal?: AbortSignal,
): Promise<ReviewResult<AnchorHarvest[]>> {
  return runSharedOp(
    client => client.anchorExtract(request, signal),
    kernel => kernel.anchorExtract(request),
    signal,
  );
}

export function disposeSharedTextKernelClient(): void {
  releaseKernelSessions(directSessions);
  directKernelPromise = null;
  if (sharedWorkerClient) {
    sharedWorkerClient.dispose();
    sharedWorkerClient = null;
  }
}
