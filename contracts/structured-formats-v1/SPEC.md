# `structured-formats-v1` Contract Specification

Version: `structured-formats-v1` (shipped in `wuwaterm-text-kernel` `0.2.0`).

Single authoritative specification for lossless structured localization format
parsing, slot validation, splice export, and shared RFC 4180 tabular row
primitives across Core (Rust/PyO3) and Web (Rust/WASM).

## Design Principles

1. **Stateless raw-text-driven ABI (no cross-language AST)**:
   Callers pass the original UTF-8 file text `raw` (capped at `1_048_576` UTF-8
   bytes = 1 MiB) and optional `columns` selection. Export and validation
   deterministically re-scan `raw` inside the Rust kernel and assemble output
   in a single forward pass `O(input + output + slots)`.
2. **Unicode scalar coordinates**:
   Every alignment span `[start, end)` uses half-open Unicode scalar indices
   matching `segmentation-v1`. Clients convert to UTF-16 at the DOM/Qt edge.
3. **Fail-closed, raw-text-free errors**:
   Every endpoint returns `{"ok": true, "data": ...}` or
   `{"ok": false, "error": {"code": "...", "line"?: ..., "slot_index"?: ..., "cue_index"?: ...}}`.
   Error payloads never echo user raw text. Unknown request fields are rejected
   with `structured_invalid_request`.
4. **Strict text hygiene**:
   Both raw inputs and decoded JSON string literals reject NUL (`U+0000`), lone
   UTF-16 surrogates (`U+D800..=U+DFFF`), and C0 control characters other than
   `\t` (`0x09`), `\n` (`0x0A`), and `\r` (`0x0D`) with
   `structured_binary_content`.

## Limits

| Constant | Value | Scope |
| --- | ---: | --- |
| `MAX_STRUCTURED_FILE_BYTES` | `1_048_576` | Max UTF-8 bytes of `raw` for SRT / CSV / TSV / JSON |
| `MAX_STRUCTURED_SEGMENTS` | `512` | Max paragraph slots per file |
| `MAX_JSON_DEPTH` | `64` | Max container nesting depth (iterative stack, zero recursion) |
| `MAX_AUTO_ALIGNMENTS` | `64` | Max explicit alignment entries (manuscript cap) |
| `MAX_ALIGNMENT_SPAN_SCALARS` | `2_000` | Max Unicode scalars per explicit alignment span |
| `DEFAULT_RFC4180_MAX_BYTES` | `4_194_304` | Default max UTF-8 bytes for `rfc4180_parse_rows_v1` (cap `8_388_608`) |

## Endpoints

All five endpoints exist with identical JSON request/response contracts on both
PyO3 (`_wuwaterm_text_kernel.<name>(request_json: str) -> str`, releasing the
GIL) and WASM (`wasm_<name>` via `WuwaTermTextKernel` methods in `js/index.mjs`):

1. `formats_parse_v1` (`kernel.formatsParse`):
   - Parses `srt`, `csv`, `tsv`, or `json` (explicit `kind`, or inferred from
     `filename` extension; unknown extension returns `structured_unsupported_type`).
   - Returns `source`, `target`, `alignments`, `has_bom`, `eol`, `segment_count`,
     `slot_count`, `raw_sha256`, `source_slots_sha256`, CSV/TSV `columns` /
     `headers` / `appended_target_header`, and optional `srt_metrics`.
   - `source_slots_sha256` is the lowercase hex SHA-256 of the source slots
     joined with NUL (`\u0000`).
2. `formats_export_v1` (`kernel.formatsExport`):
   - Re-scans `raw`, resolves target slots fail-closed against `source`,
     `target`, and optional `alignments`, enforces SRT blank-line safety, and
     returns lossless `content`, `filename`, `mime_type`, counts, and optional
     post-export `srt_metrics`.
3. `formats_validate_slots_v1` (`kernel.formatsValidateSlots`):
   - Verifies slot alignment, optional `expected_raw_sha256` /
     `expected_source_slots_sha256` integrity digests, and SRT blank-line safety
     without constructing the exported document.
4. `rfc4180_parse_rows_v1` (`kernel.rfc4180ParseRows`):
   - Shared bounded RFC 4180 parser for batch callers (such as personal termbase
     CSV/TSV import). Reports 1-based physical `start_line` per record and
     1-based `error.line` on malformed quoting without rejecting cell-level NUL
     or control characters (allowing callers to report per-row diagnostics).
5. `rfc4180_format_rows_v1` (`kernel.rfc4180FormatRows`):
   - Shared batch RFC 4180 serializer with configurable delimiter, EOL, BOM,
     and trailing newline. Single empty-field records (`[""]`) are serialized as
     `""` so `rfc4180_parse_rows_v1` recovers them losslessly even when
     `trailing_newline` is `false`.

## Format Rules

### SRT (`.srt`)
- Preserves leading UTF-8 BOM, per-line terminators (including mixed CRLF/LF on
  index, timing, and body lines), optional timing coordinate suffixes, timing-only
  cues, and trailing gaps byte-for-byte.
- Rejects any translated cue containing a blank line (`\n\n`, `\r\n\r\n`,
  whitespace-only line, leading/trailing newline) with `structured_srt_blank_line`.
- Computes per-cue `start_ms`, `end_ms`, `duration_ms`, `invalid_duration`
  (`duration_ms <= 0`), `line_count`, `visible_chars` (excluding newlines and
  recognized SubRip tags `<i>`/`<b>`/`<u>`/`<s>`/`<font ...>` and `{\...}`
  override tags while keeping spaces and `{0}` placeholders), `max_line_chars`,
  and `cps` (`null` when `invalid_duration` is true). No hardcoded CPS threshold
  is assumed.

### CSV / TSV (`.csv`, `.tsv`)
- Bounded RFC 4180 state machine tracking raw cell byte ranges, per-row line
  terminators (`\r\n`, `\n`, or bare `\r`, handled consistently for both quoted
  and unquoted fields and preserved verbatim on round-trip), and 1-based
  physical line numbers.
- Untouched cells preserve original bytes, quoting, and whitespace padding
  verbatim; untouched ragged rows never gain spurious trailing delimiters.
- Both half-filled and fully-filled target columns fail closed with
  `structured_alignments_unrepresentable` whenever existing translations cannot
  be mapped unambiguously (exceeding `> 64` partial entries, `> 2000` scalars,
  or per-cell paragraph count mismatch), rather than silently dropping existing
  translations.

### Key-Value JSON (`.json`)
- Iterative bounded-depth (`<= 64` containers, including empty `{}` and `[]`)
  RFC 8259 scanner; top-level must be an object or array.
- Numbers (including 64-bit / 30-digit integers and float formatting like `1.00`),
  key order, indentation, whitespace, and unchanged string literals (including
  mixed `\n`/`\r\n` newlines and `\uXXXX` escapes) stay byte-for-byte intact.
- Rejects `__proto__`, `constructor`, and `prototype` keys (after escape
  decoding) with `structured_forbidden_key`.
- Rejects top-level `{"format": "wuwaterm-*"}` documents with
  `structured_reserved_wuwaterm_json`.

## Golden Fixtures

[`cases.json`](cases.json) holds the canonical cross-runtime test vectors run by:
- Rust unit tests (`cargo test --locked -p wuwaterm-text-kernel`)
- WASM Node.js contract tests (`node crates/wuwaterm-text-kernel-wasm/js/test_contracts.mjs`)
- Python PyO3 parity tests (`tests/test_native_parity.py`)

## Cached Document (WASM)

`wasm_formats_open(request) -> handle` accepts a `formats_parse_v1` request
(`raw`, optional `kind`, `filename`, `columns`, `include_srt_metrics`), parses the
document once and keeps it. It returns a 1-based handle and the
`formats_parse_v1` envelope for that document, or `0` with an error envelope.
`wasm_formats_export_handle(handle, request)` accepts only the target-side
fields (`target`, optional `source`, `alignments`, `bilingual`,
`bilingual_order`, `include_srt_metrics`) and answers with the same envelope as
`formats_export_v1`. `wasm_formats_reconfigure_csv_handle(handle,
{"columns": {"source": ..., "target": ...}})` re-scans a cached CSV/TSV document
with a different column selection (raw text stays in the handle) and returns the
new `formats_parse_v1` envelope; it rejects SRT/JSON with
`structured_invalid_request`. `wasm_formats_free(handle)` releases the slot.
Documents share a 16-slot table: a freed slot is reused, and opening a 17th live
document fails with a "handle table is full" message instead of growing WASM
memory. The JS wrapper exposes `kernel.openFormatsDocument(request)` returning a
`FormatsDocumentHandle` with `parsed`, `export`, `reconfigureCsv` and `free`.
The stateless endpoints above are unchanged and remain the contract of record.
