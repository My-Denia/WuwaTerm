/**
 * Zero-dependency ESM wrapper for `wuwaterm_text_kernel_wasm.wasm`.
 * Works identically in Browsers, Web Workers, and Node.js.
 */

const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8");

export const SEGMENTATION_VERSION = "segmentation-v1";
export const GAP_SEGMENTATION_VERSION = "segmentation-v1-gaps";
export const STRUCTURE_CHECK_VERSION = "structure-check-v1";
export const CONSISTENCY_LQA_VERSION = "consistency-lqa-v1";
export const DOCUMENT_ANCHOR_EXTRACT_VERSION = "document-anchor-extract-v1";
export const STRUCTURED_FORMATS_VERSION = "structured-formats-v1";
export const SUBTITLE_QA_VERSION = "subtitle-qa-v1";
export const PROOFSHEET_EXPORT_VERSION = "proofsheet-export-v1";
export const SEGMENT_LIMIT = 1800;

/** Threshold fields `subtitle-qa-v1` accepts (and that `null` disables). */
const SRT_QA_THRESHOLD_KEYS = Object.freeze([
  "max_cps",
  "max_line_chars",
  "max_lines",
  "min_duration_ms",
  "max_duration_ms",
]);

/**
 * `JSON.stringify` turns `NaN` and `Infinity` into `null`, which the kernel
 * reads as "disable this limit". Refuse those values before serializing so the
 * request fails closed instead of silently switching a check off.
 *
 * @param {Record<string, unknown> | null | undefined} thresholds
 * @param {string} label
 */
function assertFiniteQaThresholds(thresholds, label) {
  if (thresholds === undefined || thresholds === null) {
    return;
  }
  for (const key of SRT_QA_THRESHOLD_KEYS) {
    const value = thresholds[key];
    if (value === undefined || value === null) {
      continue;
    }
    if (typeof value === "number" && !Number.isFinite(value)) {
      throw new WuwaTermKernelError(
        `${label}: thresholds.${key} must be a finite number or null`,
      );
    }
  }
}

export class WuwaTermKernelError extends Error {
  constructor(message) {
    super(message);
    this.name = "WuwaTermKernelError";
  }
}

export class TermAutomatonHandle {
  /**
   * @param {WuwaTermTextKernel} kernel
   * @param {number} handle
   * @param {{ pattern_count: number, state_count: number, memory_usage?: number }} stats
   */
  constructor(kernel, handle, stats) {
    this._kernel = kernel;
    this._handle = handle;
    this.patternCount = stats.pattern_count;
    this.stateCount = stats.state_count;
    this.memoryUsage = stats.memory_usage ?? 0;
    this._freed = false;
  }

  /**
   * @param {string} text
   * @param {{ select?: boolean, includeUtf16?: boolean }} [options]
   */
  scan(text, options = {}) {
    if (this._freed) {
      throw new WuwaTermKernelError("TermAutomatonHandle has been freed");
    }
    return this._kernel._scanWithHandle(this._handle, text, options);
  }

  free() {
    if (!this._freed) {
      this._kernel._freeHandle(this._handle);
      this._freed = true;
    }
  }
}

export class LqaSessionHandle {
  /**
   * @param {WuwaTermTextKernel} kernel
   * @param {number} handle
   */
  constructor(kernel, handle) {
    this._kernel = kernel;
    this._handle = handle;
    this._freed = false;
  }

  _assertLive() {
    if (this._freed) {
      throw new WuwaTermKernelError("LqaSessionHandle has been freed");
    }
  }

  /** @param {{ includeAnchorRenderings?: boolean, includePositions?: boolean }} [options] */
  scan(options = {}) {
    this._assertLive();
    return this._kernel._scanLqaSession(this._handle, options);
  }

  /**
   * @param {{ source: string, replacement: string, segment_indices: number[] | "matching", omit_expected_target?: boolean }} request
   */
  plan(request) {
    this._assertLive();
    return this._kernel._planLqaSession(this._handle, request);
  }

  free() {
    if (!this._freed) {
      this._kernel._freeTableHandle("wasm_lqa_free", this._handle);
      this._freed = true;
    }
  }
}

export class FormatsDocumentHandle {
  /**
   * @param {WuwaTermTextKernel} kernel
   * @param {number} handle
   * @param {object} parsed
   */
  constructor(kernel, handle, parsed) {
    this._kernel = kernel;
    this._handle = handle;
    this.parsed = parsed;
    this._freed = false;
  }

  _assertLive() {
    if (this._freed) {
      throw new WuwaTermKernelError("FormatsDocumentHandle has been freed");
    }
  }

  /**
   * @param {{
   *   target: string,
   *   source?: string | null,
   *   alignments?: Array<{ source: { start: number, end: number, text: string }, target: { start: number, end: number, text: string } | null }> | null,
   *   bilingual?: boolean,
   *   bilingual_order?: "target-first" | "source-first",
   *   include_srt_metrics?: boolean,
   * }} request
   */
  export(request) {
    this._assertLive();
    return this._kernel._exportFormatsHandle(this._handle, request);
  }

  /**
   * Switch CSV/TSV columns without re-sending the raw document; `parsed` is
   * updated on success.
   *
   * @param {{ columns: { source: number, target?: number | null } }} request
   */
  reconfigureCsv(request) {
    this._assertLive();
    const result = this._kernel._reconfigureFormatsHandle(this._handle, request);
    if (result.ok) {
      this.parsed = result.data;
    }
    return result;
  }

  /**
   * Run `subtitle-qa-v1` against the cached document.
   *
   * @param {object} request
   */
  srtQa(request) {
    this._assertLive();
    return this._kernel._srtQaFormatsHandle(this._handle, request);
  }

  /**
   * Build the `proofsheet-export-v1` sheet for the cached document.
   *
   * @param {object} request
   */
  exportProofsheet(request) {
    this._assertLive();
    return this._kernel._exportProofsheetFormatsHandle(this._handle, request);
  }

  free() {
    if (!this._freed) {
      this._kernel._freeTableHandle("wasm_formats_free", this._handle);
      this._freed = true;
    }
  }
}

const U32_MAX = 0xffffffff;

function parseSideCode(side) {
  if (side === "source") return 0;
  if (side === "target") return 1;
  throw new WuwaTermKernelError(`invalid manuscript side: ${String(side)}`);
}

function parseCoordDirCode(dir) {
  if (dir === "scalar_to_utf16") return 0;
  if (dir === "utf16_to_scalar") return 1;
  throw new WuwaTermKernelError(`invalid coordinate mapping direction: ${String(dir)}`);
}

function assertUint32Coord(value, label) {
  if (typeof value !== "number" || !Number.isInteger(value) || value < 0 || value > U32_MAX) {
    throw new WuwaTermKernelError(`${label} must be a non-negative 32-bit integer`);
  }
  return value;
}

/** One mutable timeline per editor. Release explicitly on close. */
export class ManuscriptSessionHandle {
  constructor(kernel, handle, lengths = null) {
    this._kernel = kernel;
    this._handle = handle;
    this._lengths = lengths
      ? {
          source: { ...lengths.source },
          target: { ...lengths.target },
        }
      : null;
  }

  _assertLive() {
    if (!this._handle) throw new WuwaTermKernelError("Manuscript session has been freed");
  }

  _syncStats(stats) {
    if (
      stats &&
      typeof stats.source_chars === "number" &&
      typeof stats.source_utf16 === "number" &&
      typeof stats.target_chars === "number" &&
      typeof stats.target_utf16 === "number"
    ) {
      this._lengths = {
        source: { chars: stats.source_chars, utf16: stats.source_utf16 },
        target: { chars: stats.target_chars, utf16: stats.target_utf16 },
      };
    }
  }

  request(action) {
    this._assertLive();
    const res = this._kernel._callHandle(
      "wasm_manuscript_session_call",
      this._handle,
      action,
      action.op === "save",
    );
    if (res && typeof res === "object") {
      if (res.stats) {
        this._syncStats(res.stats);
      } else if (action.op === "land" && res.step?.stats) {
        this._syncStats(res.step.stats);
      } else if (action.op === "unit_stats") {
        this._syncStats(res);
      }
    }
    return res;
  }

  /**
   * Returns whether `side` is currently known to be pure BMP (`chars === utf16`),
   * allowing O(1) identity coordinate mapping without crossing WASM.
   * Returns `null` if stats have not been observed yet on this handle.
   */
  isBmp(side) {
    this._assertLive();
    parseSideCode(side);
    const len = this._lengths?.[side];
    return len ? len.chars === len.utf16 : null;
  }

  textLen(side) {
    this._assertLive();
    parseSideCode(side);
    if (!this._lengths) {
      this.unitStats();
    }
    return this._lengths[side].chars;
  }

  textLenUtf16(side) {
    this._assertLive();
    parseSideCode(side);
    if (!this._lengths) {
      this.unitStats();
    }
    return this._lengths[side].utf16;
  }

  stateRev() {
    this._assertLive();
    const rev = this._kernel._exports.wasm_ms_state_rev(this._handle);
    if (rev < 0 || !Number.isFinite(rev)) {
      throw new WuwaTermKernelError(
        this._kernel._readResultString() || "wasm_ms_state_rev failed",
      );
    }
    return rev;
  }

  markSaved() {
    this._assertLive();
    const status = this._kernel._exports.wasm_ms_mark_saved(this._handle);
    if (status !== 0) {
      throw new WuwaTermKernelError(
        this._kernel._readResultString() || `wasm_ms_mark_saved failed with status ${status}`,
      );
    }
  }

  clearSaved() {
    this._assertLive();
    const status = this._kernel._exports.wasm_ms_clear_saved(this._handle);
    if (status !== 0) {
      throw new WuwaTermKernelError(
        this._kernel._readResultString() || `wasm_ms_clear_saved failed with status ${status}`,
      );
    }
  }

  isDirty() {
    this._assertLive();
    const res = this._kernel._exports.wasm_ms_is_dirty(this._handle) >>> 0;
    if (res === U32_MAX) {
      throw new WuwaTermKernelError(
        this._kernel._readResultString() || "wasm_ms_is_dirty failed",
      );
    }
    return res !== 0;
  }

  stateDigest() {
    return this.request({ op: "state_digest" });
  }

  utf16ToScalar(side, utf16) {
    this._assertLive();
    const sideCode = parseSideCode(side);
    const offset = assertUint32Coord(utf16, "utf16");
    const len = this._lengths?.[side];
    if (len && len.chars === len.utf16) {
      if (offset > len.utf16) {
        throw new WuwaTermKernelError("invalid manuscript range or state");
      }
      return offset;
    }
    const res = this._kernel._exports.wasm_ms_utf16_to_scalar(this._handle, sideCode, offset) >>> 0;
    if (res === U32_MAX) {
      throw new WuwaTermKernelError(
        this._kernel._readResultString() || "wasm_ms_utf16_to_scalar failed",
      );
    }
    return res;
  }

  scalarToUtf16(side, scalar) {
    this._assertLive();
    const sideCode = parseSideCode(side);
    const offset = assertUint32Coord(scalar, "scalar");
    const len = this._lengths?.[side];
    if (len && len.chars === len.utf16) {
      if (offset > len.chars) {
        throw new WuwaTermKernelError("invalid manuscript range or state");
      }
      return offset;
    }
    const res = this._kernel._exports.wasm_ms_scalar_to_utf16(this._handle, sideCode, offset) >>> 0;
    if (res === U32_MAX) {
      throw new WuwaTermKernelError(
        this._kernel._readResultString() || "wasm_ms_scalar_to_utf16 failed",
      );
    }
    return res;
  }

  mapCoords(side, dir, coords) {
    this._assertLive();
    const sideCode = parseSideCode(side);
    const dirCode = parseCoordDirCode(dir);
    const count = coords.length >>> 0;
    if (count === 0) {
      return new Uint32Array(0);
    }
    const len = this._lengths?.[side];
    if (len && len.chars === len.utf16) {
      const limit = len.chars;
      const out = new Uint32Array(count);
      for (let i = 0; i < count; i += 1) {
        const value = assertUint32Coord(coords[i], "coords");
        if (value > limit) {
          throw new WuwaTermKernelError("invalid manuscript range or state");
        }
        out[i] = value;
      }
      return out;
    }
    const byteLen = count * 4;
    return this._kernel._withInputRegion(byteLen, (ptr) => {
      const view = new Uint32Array(this._kernel._memory.buffer, ptr, count);
      for (let i = 0; i < count; i += 1) {
        view[i] = assertUint32Coord(coords[i], "coords");
      }
      const status = this._kernel._exports.wasm_ms_map_coords(
        this._handle,
        sideCode,
        dirCode,
        ptr,
        count,
      );
      if (status !== 0) {
        throw new WuwaTermKernelError(
          this._kernel._readResultString() || `wasm_ms_map_coords failed with status ${status}`,
        );
      }
      return new Uint32Array(this._kernel._memory.buffer, ptr, count).slice();
    });
  }

  readSlice(side, startScalar = 0, endScalar = U32_MAX) {
    this._assertLive();
    const sideCode = parseSideCode(side);
    const start = assertUint32Coord(startScalar, "startScalar");
    const end =
      endScalar === undefined || endScalar === null
        ? U32_MAX
        : assertUint32Coord(endScalar, "endScalar");
    const status = this._kernel._exports.wasm_ms_read_slice(this._handle, sideCode, start, end);
    const text = this._kernel._readResultString();
    if (status !== 0) {
      throw new WuwaTermKernelError(text || `wasm_ms_read_slice failed with status ${status}`);
    }
    return text;
  }

  readText(side) {
    return this.readSlice(side, 0, U32_MAX);
  }

  editUtf16(side, fromU16, toU16, text, options = false) {
    this._assertLive();
    const sideCode = parseSideCode(side);
    const from = assertUint32Coord(fromU16, "fromU16");
    const to = assertUint32Coord(toU16, "toU16");
    if (typeof text !== "string") {
      throw new WuwaTermKernelError("text must be a string");
    }
    let flags = 0;
    if (typeof options === "boolean") {
      if (options) flags |= 1;
    } else if (options && typeof options === "object") {
      if (options.coalesce) flags |= 1;
      if (options.pasted) flags |= 2;
      if (options.inferred) flags |= 4;
    }
    const step = this._kernel._withInputUtf8(text, (ptr, len) => {
      const status = this._kernel._exports.wasm_ms_edit_utf16(
        this._handle,
        sideCode,
        from,
        to,
        flags,
        ptr,
        len,
      );
      const out = this._kernel._readResultString();
      if (status !== 0) {
        throw new WuwaTermKernelError(out || `wasm_ms_edit_utf16 failed with status ${status}`);
      }
      return JSON.parse(out);
    });
    this._syncStats(step?.stats);
    return step;
  }

  editText(side, start, end, text, coalesce = false) {
    return this.editBatch([{ side, start, end, text }], coalesce);
  }
  editBatch(edits, coalesce = false, coord = "scalar") {
    const action = { op: "edit", edits, coalesce };
    if (coord && coord !== "scalar") {
      action.coord = coord;
    }
    return this.request(action);
  }
  focus(side, at) { return this.request({ op: "focus", side, at }); }
  reading(side, at) { return this.request({ op: "reading", side, at }); }
  info() { return this.request({ op: "info" }); }
  overview() { return this.request({ op: "overview" }); }
  deliveryCheck() { return this.request({ op: "delivery_check" }); }
  unitStats() { return this.request({ op: "unit_stats" }); }
  reviewSlice(from, to, limit = SEGMENT_LIMIT, merge = true) {
    return this.request({ op: "review_slice", from, to, limit, merge });
  }
  reviewHashes(from, to) { return this.request({ op: "review_hashes", from, to }); }
  reviewKeysForRanges(ranges) { return this.request({ op: "review_keys", ranges }); }
  reviewKeys() { return this.request({ op: "review_keys" }); }
  undo() { return this.request({ op: "undo" }); }
  redo() { return this.request({ op: "redo" }); }
  markStep() { return this.request({ op: "mark_step" }); }
  beginGroup() { return this.request({ op: "begin_group" }); }
  endGroup() { return this.request({ op: "end_group" }); }
  stepUnit(side, at, delta) { return this.request({ op: "step_unit", side, at, delta }); }
  fork() {
    this._assertLive();
    const handle = this._kernel._exports.wasm_manuscript_session_fork(this._handle);
    if (!handle) throw new WuwaTermKernelError(this._kernel._readResultString());
    return new ManuscriptSessionHandle(this._kernel, handle, this._lengths);
  }
  redoTo(step_id) { return this.request({ op: "redo_to", step_id }); }
  undoTo(step_id) { return this.request({ op: "undo_to", step_id }); }
  saveStateJson(draft = false) { return this.request({ op: "save", draft }); }
  plan(split = false) { return this.request({ op: "plan", split }); }
  mark(ranges = null, over = null) { return this.request({ op: "mark", ranges, over }); }
  land(reply) { return this.request({ ...reply, op: "land" }); }
  splitUnit(source, target) { return this.request({ op: "align", action: "order", pairs: [{ source, target }] }); }
  mergeUnits(source, target) { return this.request({ op: "align", action: "align", pairs: [{ source, target }] }); }
  transfer(side, [start, end], at, text, transfer) {
    if (!transfer) throw new WuwaTermKernelError("invalid manuscript range or state");
    return this.editBatch([
      { side, start, end, text: "", transfer },
      { side, start: at, end: at, text, transfer },
    ]);
  }
  protection(range, count = false, listed = false) {
    return this.request({ op: "protection", range, count, listed });
  }
  free() {
    if (this._handle) {
      this._kernel._freeTableHandle("wasm_manuscript_session_free", this._handle);
      this._handle = 0;
      this._lengths = null;
    }
  }
}

export class WuwaTermTextKernel {
  /**
   * @param {WebAssembly.Instance} instance
   */
  constructor(instance) {
    this._exports = instance.exports;
    this._memory = /** @type {WebAssembly.Memory} */ (this._exports.memory);
    this._inputBufPtr =
      typeof this._exports.wasm_input_buf_ptr === "function"
        ? this._exports.wasm_input_buf_ptr() >>> 0
        : 0;
    this._inputBufCap =
      typeof this._exports.wasm_input_buf_cap === "function"
        ? this._exports.wasm_input_buf_cap() >>> 0
        : 0;
  }

  _withInputRegion(byteLen, run) {
    if (this._inputBufPtr !== 0 && byteLen <= this._inputBufCap) {
      return run(this._inputBufPtr, byteLen);
    }
    const ptr = this._exports.wasm_alloc(byteLen) >>> 0;
    if (ptr === 0) {
      throw new WuwaTermKernelError("WASM allocation failed");
    }
    try {
      return run(ptr, byteLen);
    } finally {
      this._exports.wasm_dealloc(ptr, byteLen);
    }
  }

  _withInputUtf8(str, run) {
    if (this._inputBufPtr !== 0) {
      if (str.length === 0) {
        return run(this._inputBufPtr, 0);
      }
      if (str.length * 3 <= this._inputBufCap) {
        const dst = new Uint8Array(this._memory.buffer, this._inputBufPtr, this._inputBufCap);
        const { written } = encoder.encodeInto(str, dst);
        return run(this._inputBufPtr, written);
      }
    }
    const encoded = encoder.encode(str);
    return this._withInputRegion(encoded.length, (ptr) => {
      new Uint8Array(this._memory.buffer, ptr, encoded.length).set(encoded);
      return run(ptr, encoded.length);
    });
  }

  openManuscriptSession(input) {
    const { handle } = this._openHandle("wasm_manuscript_session_open", { ...input, op: "open" });
    return new ManuscriptSessionHandle(this, handle);
  }

  _readResultString() {
    const ptr = this._exports.wasm_result_ptr();
    const len = this._exports.wasm_result_len();
    if (len === 0) {
      return "";
    }
    const view = new Uint8Array(this._memory.buffer, ptr, len);
    return decoder.decode(view);
  }

  _callJson(fnName, payload) {
    return this._withInputUtf8(JSON.stringify(payload), (ptr, len) => {
      const status = this._exports[fnName](ptr, len);
      const text = this._readResultString();
      if (status !== 0) {
        throw new WuwaTermKernelError(text || `${fnName} failed with status ${status}`);
      }
      return text ? JSON.parse(text) : null;
    });
  }

  version() {
    const status = this._exports.wasm_version();
    const text = this._readResultString();
    if (status !== 0) {
      throw new WuwaTermKernelError(text);
    }
    return JSON.parse(text);
  }

  textSpans(text) {
    return this._callJson("wasm_text_spans", { text });
  }

  segmentText(text, limit = SEGMENT_LIMIT, options = {}) {
    return this._callJson("wasm_segment_text", {
      text,
      limit,
      include_utf16: Boolean(options.includeUtf16),
    });
  }

  pairSegments(source, target, limit = SEGMENT_LIMIT, alignments = null, options = {}) {
    return this._callJson("wasm_pair_segments", {
      source,
      target,
      limit,
      alignments,
      include_utf16: Boolean(options.includeUtf16),
    });
  }

  pairSegmentsWithGaps(source, target, limit = SEGMENT_LIMIT, alignments = null, options = {}) {
    return this._callJson("wasm_pair_segments_with_gaps", {
      source,
      target,
      limit,
      alignments,
      include_utf16: Boolean(options.includeUtf16),
    });
  }

  scanTerms(surfaces, text, options = {}) {
    return this._callJson("wasm_scan_terms", {
      surfaces,
      text,
      select: options.select ?? true,
      include_utf16: Boolean(options.includeUtf16),
    });
  }

  createTermAutomaton(surfaces) {
    return this._withInputUtf8(JSON.stringify(surfaces), (ptr, len) => {
      let handle = 0;
      try {
        handle = this._exports.wasm_ac_create(ptr, len);
        const text = this._readResultString();
        if (handle === 0) {
          throw new WuwaTermKernelError(text || "wasm_ac_create failed");
        }
        const stats = JSON.parse(text);
        const result = new TermAutomatonHandle(this, handle, stats);
        handle = 0;
        return result;
      } catch (err) {
        if (handle !== 0) {
          try {
            this._exports.wasm_ac_free(handle);
          } catch {
            // Best-effort cleanup of newly created handle on parse/init failure.
          }
        }
        throw err;
      }
    });
  }

  _scanWithHandle(handle, text, options = {}) {
    return this._withInputUtf8(
      JSON.stringify({
        text,
        select: options.select ?? true,
        include_utf16: Boolean(options.includeUtf16),
      }),
      (ptr, len) => {
        const status = this._exports.wasm_ac_scan_terms(handle, ptr, len);
        const out = this._readResultString();
        if (status !== 0) {
          throw new WuwaTermKernelError(out || `wasm_ac_scan_terms failed (${status})`);
        }
        return JSON.parse(out);
      },
    );
  }

  _freeHandle(handle) {
    const status = this._exports.wasm_ac_free(handle);
    if (status !== 0) {
      throw new WuwaTermKernelError(this._readResultString());
    }
  }

  _callHandle(fnName, handle, payload, raw = false) {
    return this._withInputUtf8(JSON.stringify(payload), (ptr, len) => {
      const status = this._exports[fnName](handle, ptr, len);
      const text = this._readResultString();
      if (status !== 0) {
        throw new WuwaTermKernelError(text || `${fnName} failed with status ${status}`);
      }
      if (raw) return text;
      return text ? JSON.parse(text) : null;
    });
  }

  _openHandle(fnName, payload) {
    return this._withInputUtf8(JSON.stringify(payload), (ptr, len) => {
      const handle = this._exports[fnName](ptr, len);
      const text = this._readResultString();
      if (handle === 0) {
        throw new WuwaTermKernelError(text || `${fnName} failed`);
      }
      return { handle, text };
    });
  }

  _freeTableHandle(fnName, handle) {
    const status = this._exports[fnName](handle);
    if (status !== 0) {
      throw new WuwaTermKernelError(this._readResultString());
    }
  }

  /**
   * Parse a snapshot once and keep the analysis for repeated scans/plans.
   * @param {object} snapshot
   */
  openLqaSession(snapshot) {
    const { handle } = this._openHandle("wasm_lqa_open", snapshot);
    return new LqaSessionHandle(this, handle);
  }

  _scanLqaSession(handle, options = {}) {
    return this._callHandle("wasm_lqa_scan_handle", handle, {
      include_anchor_renderings: Boolean(options.includeAnchorRenderings),
      ...(options.includePositions ? { include_positions: true } : {}),
    });
  }

  _planLqaSession(handle, request) {
    const payload = {
      source: request.source,
      replacement: request.replacement,
      segment_indices: request.segment_indices,
    };
    if (request.omit_expected_target !== undefined) {
      payload.omit_expected_target = Boolean(request.omit_expected_target);
    }
    return this._callHandle("wasm_lqa_plan_handle", handle, payload);
  }

  /**
   * Parse a structured document once and keep it for repeated exports.
   * @param {object} request
   */
  openFormatsDocument(request) {
    const { handle, text } = this._openHandle("wasm_formats_open", request);
    try {
      const envelope = JSON.parse(text);
      if (!envelope.ok) {
        throw new WuwaTermKernelError(envelope.error?.code ?? "wasm_formats_open failed");
      }
      return new FormatsDocumentHandle(this, handle, envelope.data);
    } catch (err) {
      this._freeTableHandle("wasm_formats_free", handle);
      throw err;
    }
  }

  _exportFormatsHandle(handle, request) {
    return this._callHandle("wasm_formats_export_handle", handle, request);
  }

  _reconfigureFormatsHandle(handle, request) {
    return this._callHandle("wasm_formats_reconfigure_csv_handle", handle, request);
  }

  scalarToUtf16(text, scalar) {
    return this._callJson("wasm_scalar_to_utf16", { text, scalar }).utf16;
  }

  utf16ToScalar(text, utf16) {
    return this._callJson("wasm_utf16_to_scalar", { text, utf16 }).scalar;
  }

  coordinateMaps(text) {
    return this._callJson("wasm_coordinate_maps", { text });
  }

  /**
   * Run deterministic Layer 1 structure checks (`structure-check-v1`) on a batch
   * of paired segments in one WASM call.
   *
   * @param {Array<{ segment_id?: string | null, source: string, target: string }>} segments
   * @param {{ maxFindings?: number | null, includeUtf16?: boolean }} [options]
   */
  checkStructureBatch(segments, options = {}) {
    const payload = {
      segments,
      include_utf16: Boolean(options.includeUtf16),
    };
    if (options.maxFindings !== undefined && options.maxFindings !== null) {
      payload.max_findings = options.maxFindings;
    }
    return this._callJson("wasm_check_structure_batch", payload);
  }

  tmDispatch(request) {
    return this._callJson("wasm_tm_dispatch", request);
  }

  anchorExtract(request) {
    return this._callJson("wasm_anchor_extract_v1", request);
  }

  lqaScan(request) {
    return this._callJson("wasm_lqa_scan_v1", request);
  }

  lqaPlan(request) {
    return this._callJson("wasm_lqa_plan_v1", request);
  }

  /**
   * Parse a structured localization file (SRT / CSV / TSV / key-value JSON)
   * into lossless paragraph slots without crossing FFI with an AST.
   *
   * @param {{
   *   raw: string,
   *   kind?: "srt" | "csv" | "tsv" | "json",
   *   filename?: string,
   *   columns?: { source: number, target?: number | null } | null,
   *   include_srt_metrics?: boolean,
   * }} request
   */
  formatsParse(request) {
    return this._callJson("wasm_formats_parse_v1", request);
  }

  /**
   * Losslessly re-scan `raw` and splice translated paragraph slots back into
   * the original file skeleton in a single forward pass.
   *
   * @param {{
   *   raw: string,
   *   kind?: "srt" | "csv" | "tsv" | "json",
   *   filename?: string,
   *   columns?: { source: number, target?: number | null } | null,
   *   source?: string | null,
   *   target: string,
   *   alignments?: Array<{ source: { start: number, end: number, text: string }, target: { start: number, end: number, text: string } | null }> | null,
   *   bilingual?: boolean,
   *   bilingual_order?: "target-first" | "source-first",
   *   include_srt_metrics?: boolean,
   * }} request
   */
  formatsExport(request) {
    return this._callJson("wasm_formats_export_v1", request);
  }

  /**
   * Validate structural slot alignment, optional digest integrity, and SRT
   * blank-line safety fail-closed before editing, propagation, or export.
   *
   * @param {{
   *   raw: string,
   *   kind?: "srt" | "csv" | "tsv" | "json",
   *   filename?: string,
   *   columns?: { source: number, target?: number | null } | null,
   *   source?: string | null,
   *   target: string,
   *   alignments?: Array<{ source: { start: number, end: number, text: string }, target: { start: number, end: number, text: string } | null }> | null,
   *   expected_raw_sha256?: string | null,
   *   expected_source_slots_sha256?: string | null,
   * }} request
   */
  formatsValidateSlots(request) {
    return this._callJson("wasm_formats_validate_slots_v1", request);
  }

  /**
   * Run the deterministic `subtitle-qa-v1` pass over an SRT document with an
   * explicit preset. Untranslated cues are counted, never measured against the
   * source text.
   *
   * @param {object} request
   */
  formatsSrtQa(request) {
    assertFiniteQaThresholds(request?.thresholds, "formatsSrtQa");
    return this._callJson("wasm_formats_srt_qa_v1", request);
  }

  /**
   * Build the `proofsheet-export-v1` bilingual LQA sheet for an SRT, CSV, TSV
   * or JSON document.
   *
   * @param {object} request
   */
  formatsExportProofsheet(request) {
    assertFiniteQaThresholds(request?.qa_config?.thresholds, "formatsExportProofsheet");
    return this._callJson("wasm_formats_export_proofsheet_v1", request);
  }

  _srtQaFormatsHandle(handle, request) {
    assertFiniteQaThresholds(request?.thresholds, "srtQa");
    return this._callHandle("wasm_formats_srt_qa_handle", handle, request);
  }

  _exportProofsheetFormatsHandle(handle, request) {
    assertFiniteQaThresholds(request?.qa_config?.thresholds, "exportProofsheet");
    return this._callHandle("wasm_formats_export_proofsheet_handle", handle, request);
  }

  /**
   * Parse delimited text with the shared bounded RFC 4180 state machine in one
   * batch FFI call, returning decoded values, per-row EOLs (`\r\n`, `\n`, `\r`,
   * or `""`), and 1-based physical line numbers.
   *
   * @param {{
   *   raw: string,
   *   delimiter: "," | "\t",
   *   strip_bom?: boolean,
   *   max_bytes?: number | null,
   * }} request
   */
  rfc4180ParseRows(request) {
    return this._callJson("wasm_rfc4180_parse_rows_v1", request);
  }

  /**
   * Format rows into RFC 4180 CSV/TSV text in one batch FFI call.
   *
   * @param {{
   *   rows: string[][],
   *   delimiter: "," | "\t",
   *   eol?: "\r\n" | "\n",
   *   include_bom?: boolean,
   *   trailing_newline?: boolean,
   * }} request
   */
  rfc4180FormatRows(request) {
    return this._callJson("wasm_rfc4180_format_rows_v1", request);
  }
}

/**
 * Instantiate the WuwaTerm WASM text kernel from raw bytes, ArrayBuffer,
 * WebAssembly.Module, or a Fetch Response.
 *
 * @param {BufferSource | WebAssembly.Module | Response | Promise<Response>} source
 * @returns {Promise<WuwaTermTextKernel>}
 */
export async function loadKernel(source) {
  const resolved = await source;
  if (resolved instanceof WebAssembly.Module) {
    const instance = await WebAssembly.instantiate(resolved, {});
    return new WuwaTermTextKernel(instance);
  }
  if (typeof Response !== "undefined" && resolved instanceof Response) {
    if (typeof WebAssembly.instantiateStreaming === "function") {
      try {
        const { instance } = await WebAssembly.instantiateStreaming(resolved.clone(), {});
        return new WuwaTermTextKernel(instance);
      } catch {
        // Fallback when server Content-Type is not application/wasm
      }
    }
    const bytes = await resolved.arrayBuffer();
    const { instance } = await WebAssembly.instantiate(bytes, {});
    return new WuwaTermTextKernel(instance);
  }
  const { instance } = await WebAssembly.instantiate(resolved, {});
  return new WuwaTermTextKernel(instance);
}
