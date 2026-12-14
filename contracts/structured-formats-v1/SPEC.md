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

All five stateless format endpoints (plus the two QA/proofsheet endpoints
described below) exist with identical JSON request/response contracts on both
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
6. `formats_srt_qa_v1` (`kernel.formatsSrtQa`), `subtitle-qa-v1`:
   - Deterministic SubRip QA pass over an explicit preset (see
     [Subtitle QA](#subtitle-qa-subtitle-qa-v1)).
7. `formats_export_proofsheet_v1` (`kernel.formatsExportProofsheet`),
   `proofsheet-export-v1`:
   - Bilingual LQA proofsheet for SRT, CSV, TSV and JSON documents (see
     [Proofsheet export](#proofsheet-export-proofsheet-export-v1)).

Endpoints 6 and 7 sit in the crate's `structure-check` feature tier because they
reuse the shared markup tokenizer and `Cf`-aware blank predicates; the PyO3 and
WASM crates always enable that feature, and `KERNEL_CAPABILITIES` lists both
contract versions only where the endpoints exist.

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

## Subtitle QA (`subtitle-qa-v1`)

`formats_srt_qa_v1` is SubRip-only (`structured_unsupported_type` for any other
kind, `structured_invalid_request` for `columns`) and returns
`{ qa_version, preset, thresholds, summary, cue_metrics, findings }`. It reuses
the parser, the fail-closed target-slot resolution and the per-cue metrics of
`formats_export_v1`, so a report and an export of the same `raw`/`target`
measure exactly the same text.

### Presets

`preset` is required; nothing is inferred from the text. Every limit can be
overridden in `thresholds`: an absent field keeps the preset value, an explicit
`null` disables that one check, and `custom` starts with all five disabled.
Invalid values fail closed with `structured_invalid_request`: `max_cps <= 0` or
non-finite, `max_line_chars == 0`, `max_lines == 0`, `min_duration_ms == 0`,
`max_duration_ms == 0`, or `min_duration_ms > max_duration_ms`. A binding must
reject a non-finite threshold before serializing: JavaScript stringifies `NaN`
and `Infinity` as `null`, which the kernel would read as "disabled".

| Preset | `max_cps` | `max_line_chars` | `max_lines` | `min_duration_ms` | `max_duration_ms` |
| --- | ---: | ---: | ---: | ---: | ---: |
| `cjk_standard` | 15 | 20 | 2 | 833 | 7000 |
| `latin_standard` | 20 | 42 | 2 | 833 | 7000 |
| `cjk_strict` | 12 | 16 | 2 | 1000 | 6000 |
| `latin_strict` | 17 | 37 | 2 | 1000 | 6000 |
| `custom` | — | — | — | — | — |

`thresholds` is echoed back as the effective configuration.

### Rules

Findings are ordered by `(cue_index, severity, rule order)`, where `severity` is
`error` or `warning`. `observed` and `threshold` are JSON numbers; `detail` is
present only where the table names one.

| # | `code` | Severity | Condition | `observed` / `threshold` / `detail` |
| ---: | --- | --- | --- | --- |
| 1 | `invalid_duration` | error | `duration_ms <= 0` | `duration_ms`; — |
| 2 | `timing_overlap` | error | `start_ms < previous.end_ms` | `previous.end_ms - start_ms`; `0`; `prev_cue:<index>` |
| 3 | `duration_too_short` | warning | translated, visible, `min_duration_ms` set, `duration_ms < min_duration_ms` | `duration_ms`; `min_duration_ms` |
| 4 | `duration_too_long` | warning | translated, visible, `max_duration_ms` set, `duration_ms > max_duration_ms` | `duration_ms`; `max_duration_ms` |
| 5 | `cps_exceeded` | warning | translated, valid duration, `max_cps` set, `cps > max_cps` | `cps`; `max_cps` |
| 6 | `line_too_long` | warning | translated, `max_line_chars` set, `max_line_chars > threshold` | `max_line_chars`; threshold |
| 7 | `too_many_lines` | warning | translated, `max_lines` set, `line_count > threshold` | `line_count`; threshold |
| 8 | `blank_line_in_target` | error | a translated cue contains a blank line (`\n\n`, whitespace-only line, leading/trailing newline); every offending cue is reported | — |
| 9 | `empty_target` | error | a translated slot is non-empty but shows no scalar after SRT/ASS tag, whitespace and `Cf` removal, while its source has one | — |
| 10 | `tag_mismatch` / `placeholder_mismatch` | error | the structure-check markup set differs; HTML/game tags and `{\...}` override tags are `tag_mismatch`, every other token (`{0}`, `%d`, `__WUWA_*__`) is `placeholder_mismatch` | —; —; `missing:<token>` / `unexpected:<token>` / `unbalanced:<token>` |
| 11 | `untranslated_cue` | warning | `report_untranslated` is set and at least one cue is translated | — |

Rules 3-10 only look at cues whose target slot resolved. A cue without a target
text (untranslated, or non-translatable) is counted in
`summary.untranslated_count` when it is translatable and never measured against
the source text: its `cue_metrics` row keeps `line_count`, `visible_chars` and
`max_line_chars` at `0` and `cps` at `null`. Without explicit `alignments` a
blank line at either end of the whole target is reported on the first and the
last translatable cue (the export endpoints reject the same input with
`structured_srt_blank_line`), so the pass collects both ends instead of stopping
at the first. `report_untranslated` defaults to
`false`, so a partly translated file names its missing cues only on request and a
file with no translations at all stays silent (the summary already says so). A
target that cannot be mapped one-to-one onto the document's slots fails closed
with `structured_export_alignment_mismatch`.

`summary` carries `cue_count`, `translatable_count`, `translated_count`,
`untranslated_count`, `error_count`, `warning_count` and the effective
`max_cps` / `max_line_chars` / `max_lines`.

## Proofsheet export (`proofsheet-export-v1`)

`formats_export_proofsheet_v1` accepts the `formats_export_v1` document fields
plus the sheet options below and returns `{ proofsheet_version, filename,
content, mime_type, delimiter, header_locale, include_bom, eol, column_count,
row_count, translated_count, untranslated_count, non_translatable_count }`.
`content` is assembled by the shared RFC 4180 formatter.

### Columns

SubRip rows are one row per cue, keyed by the same 0-based `cue_index` the QA
findings use, and own 12 columns: `index`, `start`, `end`, `duration_s`
(`HH:MM:SS,mmm`, three decimals for the seconds), `source`, `target`, `status`
(`translated` / `untranslated` / `non_translatable`), `cps`,
`max_line_chars`, `line_count`, `qa_flags`, `lqa_notes`. An untranslated cue
leaves `target`, `cps`, `max_line_chars` and `line_count` empty; `cps` and both
line columns also stay empty when the cue duration is invalid. `source` and
`target` are the raw slot text: a multi-line cell is quoted, never flattened.

CSV/TSV/JSON rows are one row per slot and own 5 columns: `index` (0-based slot
index, the key `segment_notes` uses), `source`, `target`, `status`
(`translated` / `untranslated`), `lqa_notes`. `translated_count`,
`untranslated_count` and `non_translatable_count` therefore count cues for SRT
and slots for the other formats.

### Sheet options

- `segment_notes`: optional `Record<slot_index, string>` reviewer notes; at most
  `512` entries, each at most `1024` UTF-8 bytes, every key inside the
  document's slot range, and no NUL or other C0 control characters (TAB, CR and
  LF stay legal and are quoted by RFC 4180). Anything else fails closed with
  `structured_invalid_request`. An SRT row takes the note of its
  first slot.
- `delimiter`: `,` (default, `-proofsheet.csv`, `text/csv;charset=utf-8`) or
  `\t` (`-proofsheet.tsv`, `text/tab-separated-values;charset=utf-8`).
- `include_bom`: defaults to `true` for CSV and `false` for TSV; an explicit
  value wins.
- `eol`: `\r\n` (default) or `\n`.
- `header_locale`: `en` (default) or `zh` (`序号`, `开始`, `结束`, `时长(秒)`,
  `原文`, `译文`, `状态`, `CPS`, `最长行字符数`, `行数`, `QA 标记`, `校对备注`).
- `qa_config`: optional `{ preset, thresholds }` using the `subtitle-qa-v1`
  configuration and evaluated in the same single pass, filling `qa_flags` with
  that cue's finding codes in rule order, `,`-joined without spaces. It is
  rejected for the 5-column sheets with `structured_invalid_request` because they
  have no `qa_flags` column.

### Formula neutralization

`neutralize_formulas` (default `true`) guards the free-text columns only
(`source`, `target`, `qa_flags`, `lqa_notes`): when the first non-space
character of the cell, after skipping its leading ASCII spaces, is `=`, `+`, `-`
or `@`, or when its first character is TAB or CR, the cell keeps its content and
gains a leading ASCII apostrophe `'`. Structured columns (`index`, `start`,
`end`, `duration_s`, `status`, `cps`, `max_line_chars`, `line_count`) are never
rewritten. Set the flag to `false` for a byte-exact sheet.

### Cached document (WASM)

`wasm_formats_srt_qa_handle(handle, request)` and
`wasm_formats_export_proofsheet_handle(handle, request)` take the same
target-side selection without `raw`, `kind`, `filename` and `columns`
(`<handle>.srtQa(request)` / `<handle>.exportProofsheet(request)` in
`js/index.mjs`) and answer with the stateless envelope for the cached document.
They share the existing 16-slot `wasm_formats_*` table, and QA rejects a
non-SRT document with `structured_unsupported_type`.

## Golden Fixtures

[`cases.json`](cases.json) holds the canonical cross-runtime test vectors for the
format endpoints and [`qa_cases.json`](qa_cases.json) those for
`subtitle-qa-v1` and `proofsheet-export-v1` (golden findings, summary, full
`cue_metrics` and sheet content). Both are run by:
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
