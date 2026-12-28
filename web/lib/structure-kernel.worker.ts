// Dedicated Web Worker for off-main-thread deterministic text operations via the
// shared Core Rust WASM text kernel (`0.4.0`: `structure-check-v1`,
// `structured-formats-v1`, `subtitle-qa-v1`, `proofsheet-export-v1`,
// `consistency-lqa-v1`, `document-anchor-extract-v1`).
// The editor sends its verified, compiled module before the first request.
// Each worker owns a separate instance, linear memory and handles.
// Zero React imports.
import {
  acquireFormatsDocument,
  createKernelSessions,
  exportFormatsFromSession,
  exportProofsheetFromSession,
  planLqaSession,
  planLqaWithSnapshot,
  reconfigureFormatsSession,
  releaseFormatsSession,
  scanLqaSession,
  srtQaFormatsFromSession,
} from './kernel-sessions.ts';
import {
  STRUCTURE_CHECK_VERSION,
  WuwaTermTextKernel,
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
} from './wasm/index.mjs';

type TextKernelWorkerBaseRequest = { id: number };

export type StructureCheckWorkerRequest = TextKernelWorkerBaseRequest & {
  op?: 'structure_check';
  segments: StructureBatchSegmentInput[];
  maxFindings: number;
};

/** A conflict location always comes from the scan that produced it. */
export type TextKernelLqaScanReply = { scan: ReviewResult<LqaReport>; sessionKey: string };

/** Selection fields of a plan; the snapshot is omitted when `sessionKey` names a live session. */
export type LqaPlanSelectionRequest = {
  source: string;
  replacement: string;
  segment_indices: number[];
};

export type TextKernelWorkerRequest =
  | StructureCheckWorkerRequest
  | (TextKernelWorkerBaseRequest & { op: 'warmup' })
  | (TextKernelWorkerBaseRequest & { op: 'formats_parse'; request: FormatsParseRequest })
  | (TextKernelWorkerBaseRequest & { op: 'formats_export'; request: FormatsExportRequest })
  | (TextKernelWorkerBaseRequest & { op: 'formats_export_handle'; documentKey: string; request: FormatsHandleExportRequest })
  | (TextKernelWorkerBaseRequest & { op: 'formats_srt_qa'; request: FormatsSrtQaRequest })
  | (TextKernelWorkerBaseRequest & { op: 'formats_srt_qa_handle'; documentKey: string; request: SrtQaSelection })
  | (TextKernelWorkerBaseRequest & { op: 'formats_export_proofsheet'; request: FormatsExportProofsheetRequest })
  | (TextKernelWorkerBaseRequest & { op: 'formats_export_proofsheet_handle'; documentKey: string; request: ProofsheetSelection })
  | (TextKernelWorkerBaseRequest & { op: 'formats_reconfigure_handle'; documentKey: string; request: { columns: ColumnSelection } })
  | (TextKernelWorkerBaseRequest & { op: 'formats_release'; documentKey?: string })
  | (TextKernelWorkerBaseRequest & { op: 'formats_validate_slots'; request: FormatsValidateSlotsRequest })
  | (TextKernelWorkerBaseRequest & { op: 'rfc4180_parse_rows'; request: Rfc4180ParseRowsRequest })
  | (TextKernelWorkerBaseRequest & { op: 'rfc4180_format_rows'; request: Rfc4180FormatRowsRequest })
  | (TextKernelWorkerBaseRequest & { op: 'lqa_scan'; request: LqaSnapshot })
  | (TextKernelWorkerBaseRequest & { op: 'lqa_plan'; request: LqaPlanSelectionRequest; snapshot?: LqaSnapshot; snapshotKey?: string; sessionKey?: string });

export type StructureKernelWorkerFailureReason =
  | 'wasm_load_failed'
  | 'version_mismatch'
  | 'execution_failed'
  // The cached session/document is gone (Worker restarted or another document
  // was opened); the caller retries once with the full stateless request.
  | 'handle_miss';

export type TextKernelWorkerResult =
  | { version: string }
  | StructureBatchResult
  | FormatsResult<FormatsParseData>
  | FormatsResult<FormatsExportData>
  | FormatsResult<SrtQaData>
  | FormatsResult<FormatsProofsheetData>
  | FormatsResult<FormatsValidateSlotsData>
  | FormatsResult<Rfc4180ParseRowsData>
  | FormatsResult<Rfc4180FormatRowsData>
  | TextKernelLqaScanReply
  | ReviewResult<LqaPlanWithoutExpectedTarget>
  | Record<string, never>;

export type TextKernelWorkerResponse<T = TextKernelWorkerResult> =
  | { id: number; ok: true; result: T }
  | { id: number; ok: false; reason: StructureKernelWorkerFailureReason; message: string };

class KernelFailure extends Error {
  readonly reason: StructureKernelWorkerFailureReason;
  constructor(reason: StructureKernelWorkerFailureReason, message: string) {
    super(message);
    this.reason = reason;
  }
}

let kernel: WuwaTermTextKernel;
const sessions = createKernelSessions();

async function dispatchKernelRequest(kernel: WuwaTermTextKernel, req: TextKernelWorkerRequest): Promise<TextKernelWorkerResult> {
  const op = req.op ?? 'structure_check';
  if (op === 'warmup') {
    return { version: kernel.version().version };
  }
  if (op === 'structure_check') {
    const checkReq = req as StructureCheckWorkerRequest;
    const result = kernel.checkStructureBatch(checkReq.segments, {
      maxFindings: checkReq.maxFindings,
      includeUtf16: false,
    });
    if (!result || result.check_version !== STRUCTURE_CHECK_VERSION) {
      throw new KernelFailure('version_mismatch', `Unexpected check_version: ${String(result?.check_version)}`);
    }
    return result;
  }
  if (op === 'formats_parse') {
    // Opens (or replaces) the single cached document; the reply is the same
    // parse envelope the stateless endpoint returns.
    return acquireFormatsDocument(sessions, kernel, (req as Extract<TextKernelWorkerRequest, { op: 'formats_parse' }>).request);
  }
  if (op === 'formats_export_handle') {
    const handleReq = req as Extract<TextKernelWorkerRequest, { op: 'formats_export_handle' }>;
    const result = exportFormatsFromSession(sessions, kernel, handleReq.documentKey, handleReq.request);
    if (!result) throw new KernelFailure('handle_miss', 'formats document handle is not cached');
    return result;
  }
  if (op === 'formats_srt_qa_handle') {
    const handleReq = req as Extract<TextKernelWorkerRequest, { op: 'formats_srt_qa_handle' }>;
    const result = srtQaFormatsFromSession(sessions, kernel, handleReq.documentKey, handleReq.request);
    if (!result) throw new KernelFailure('handle_miss', 'formats document handle is not cached');
    return result;
  }
  if (op === 'formats_export_proofsheet_handle') {
    const handleReq = req as Extract<TextKernelWorkerRequest, { op: 'formats_export_proofsheet_handle' }>;
    const result = exportProofsheetFromSession(sessions, kernel, handleReq.documentKey, handleReq.request);
    if (!result) throw new KernelFailure('handle_miss', 'formats document handle is not cached');
    return result;
  }
  if (op === 'formats_reconfigure_handle') {
    const handleReq = req as Extract<TextKernelWorkerRequest, { op: 'formats_reconfigure_handle' }>;
    const result = reconfigureFormatsSession(sessions, kernel, handleReq.documentKey, handleReq.request.columns);
    if (!result) throw new KernelFailure('handle_miss', 'formats document handle is not cached');
    return result;
  }
  if (op === 'formats_release') {
    releaseFormatsSession(sessions, (req as Extract<TextKernelWorkerRequest, { op: 'formats_release' }>).documentKey);
    return {};
  }
  if (op === 'formats_export') {
    return kernel.formatsExport((req as Extract<TextKernelWorkerRequest, { op: 'formats_export' }>).request);
  }
  if (op === 'formats_srt_qa') {
    return kernel.formatsSrtQa((req as Extract<TextKernelWorkerRequest, { op: 'formats_srt_qa' }>).request);
  }
  if (op === 'formats_export_proofsheet') {
    return kernel.formatsExportProofsheet((req as Extract<TextKernelWorkerRequest, { op: 'formats_export_proofsheet' }>).request);
  }
  if (op === 'formats_validate_slots') {
    return kernel.formatsValidateSlots((req as Extract<TextKernelWorkerRequest, { op: 'formats_validate_slots' }>).request);
  }
  if (op === 'rfc4180_parse_rows') {
    return kernel.rfc4180ParseRows((req as Extract<TextKernelWorkerRequest, { op: 'rfc4180_parse_rows' }>).request);
  }
  if (op === 'rfc4180_format_rows') {
    return kernel.rfc4180FormatRows((req as Extract<TextKernelWorkerRequest, { op: 'rfc4180_format_rows' }>).request);
  }
  if (op === 'lqa_scan') {
    const scanReq = req as Extract<TextKernelWorkerRequest, { op: 'lqa_scan' }>;
    const { result: scan, sessionKey } = await scanLqaSession(sessions, kernel, scanReq.request);
    return { scan, sessionKey };
  }
  if (op === 'lqa_plan') {
    const planReq = req as Extract<TextKernelWorkerRequest, { op: 'lqa_plan' }>;
    if (planReq.sessionKey !== undefined) {
      const planned = planLqaSession(sessions, kernel, planReq.request, planReq.sessionKey);
      if (planned) return planned;
      throw new KernelFailure('handle_miss', 'LQA session is not cached');
    }
    if (planReq.snapshot) {
      return planLqaWithSnapshot(sessions, kernel, planReq.snapshot, planReq.request, planReq.snapshotKey);
    }
    throw new KernelFailure('handle_miss', 'LQA plan has neither a snapshot nor a session');
  }
  throw new KernelFailure('execution_failed', `Unknown kernel operation: ${String(op)}`);
}

// One WASM instance, one handle table: serialize requests so an interleaved
// async key computation can never free another request's session mid-flight.
let kernelQueue: Promise<void> = Promise.resolve();

async function handleMessage(req: TextKernelWorkerRequest): Promise<void> {
  try {
    if (!kernel) throw new KernelFailure('wasm_load_failed', 'Missing editor module');
    const result = await dispatchKernelRequest(kernel, req);
    const reply: TextKernelWorkerResponse = { id: req.id, ok: true, result };
    self.postMessage(reply);
  } catch (error) {
    const reason: StructureKernelWorkerFailureReason = error instanceof KernelFailure
      ? error.reason
      : 'execution_failed';
    const message = error instanceof Error ? error.message : 'WASM kernel operation failed';
    const reply: TextKernelWorkerResponse = { id: req.id, ok: false, reason, message };
    self.postMessage(reply);
  }
}

self.addEventListener('message', (event: MessageEvent<WebAssembly.Module | TextKernelWorkerRequest>) => {
  const req = event.data;
  if (req instanceof WebAssembly.Module) {
    kernel = new WuwaTermTextKernel(new WebAssembly.Instance(req));
    return;
  }
  kernelQueue = kernelQueue.then(() => handleMessage(req)).catch(() => {});
});
