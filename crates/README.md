# WuwaTerm Shared Text Kernel Workspace (`crates/`)

Multi-target Rust workspace promoted from the retired `research/rust-text-kernel/` prototype (historical snapshot retained in Git history) so Core (Python/PyO3) and Web/Workers (WASM) can share one deterministic pure-algorithm implementation without runtime network, SQLite, or UI dependencies.

## Workspace Members

| Crate | Purpose | Runtime Dependencies |
| --- | --- | --- |
| [`wuwaterm-text-kernel`](wuwaterm-text-kernel/) | Pure-algorithm core library (`text_spans`, `segmentation`, `manuscript`, `tm`, `structure_check`, `formats`, `anchor`, `consistency_lqa`, `aho_corasick`, `gating`) | `aho-corasick`, `fst` (no default features), `memchr`, `ropey`, `sha2`, `serde`, `serde_json`, `regex`, `unicode-general-category`, `unicode-normalization` |
| [`wuwaterm-text-kernel-py`](wuwaterm-text-kernel-py/) | Required PyO3 Python native extension (`_wuwaterm_text_kernel`); one `cp311-abi3` wheel covers Python 3.11-3.14 | `pyo3`, core crate |
| [`wuwaterm-text-kernel-wasm`](wuwaterm-text-kernel-wasm/) | Optional `wasm32-unknown-unknown` `cdylib` + zero-bundler ESM wrapper (`js/index.mjs`) | `serde`, `serde_json`, core crate |

## Core Algorithms

- Frozen Unicode predicates (`is_spec_whitespace`, `is_py_isspace`, frozen Unicode 15.0.0 `is_py_isdigit` with runtime delta override support)
- Exact Unicode scalar <-> UTF-16 <-> UTF-8 coordinate conversion and O(N) batch maps
- [Bilingual manuscript units](../docs/rust-text-kernel.md#bilingual-manuscripts) with immutable snapshots and an incremental editing session for both bindings
- Full `segmentation-v1` and gap-tolerant `segmentation-v1-gaps` (`segment_core`, `paragraph_ranges`, `sentence_ranges`, `sentence_ranges_v2`, `review_sentence_ranges_v2`, `segment_text`, `pair_segments`, `pair_segments_with_gaps`)
- `aho-corasick` ContiguousNFA multi-pattern scanner (`MatchKind::Standard`) with streaming UTF-8 scalar tracking (zero allocation on miss), deduplicated CSR payload mapping, and shared O(h log h) / stack-bitmap longest non-overlapping interval selection
- `fst::Set<Vec<u8>>`-backed CJK lexicon gating (`LexiconGate`, `GatedTermMatcher` with `select_spans_batch`, and batch `ReviewScanner`) operating directly on UTF-8 windows without full-text `Vec<char>` copies
- Stateless, raw-text-driven lossless structured localization format engine (`structured-formats-v1` in `formats/`): SubRip `.srt` (with per-line mixed EOL preservation, coordinate suffixes, fail-closed blank-line guard, and per-cue timing/CPS/line-width metrics), RFC 4180 `.csv`/`.tsv` (with column detection/switching, fail-closed partial alignment, verbatim untouched cell/ragged-row preservation, and batch `rfc4180_parse_rows_v1`/`rfc4180_format_rows_v1`), and iterative bounded-depth (`<= 64`) key-value `.json` splicing with strict decoded-escape hygiene. Golden contract spec and fixtures live in [`contracts/structured-formats-v1/`](../contracts/structured-formats-v1/SPEC.md).
- Batch document anchors and consistency review via `anchor_extract_v1_json`, `lqa_scan_v1_json` and `lqa_plan_v1_json` ([shared ABI and golden cases](../contracts/consistency-lqa-v1/SPEC.md)), plus WASM handles: `LqaSession` (one snapshot and analysis reused across scans and plans, optional inline conflict anchor renderings) and `FormatsDocument` (one SRT/CSV/TSV/JSON parse reused across exports and re-columned without re-sending the raw text). PyO3 opens the same consistency session on trusted manuscript units via `Manuscript.consistency`, with lazy link access. Both WASM tables are 1-based, capped at 16 live slots, explicitly freed, and reject a full table instead of growing memory.
- Deterministic SubRip QA (`subtitle-qa-v1`) and the bilingual LQA proofsheet export (`proofsheet-export-v1`), sharing the `formats/` SRT scanner, per-cue metrics and structure-check markup tokens: `formats_srt_qa_v1` / `formats_export_proofsheet_v1` exist on both runtimes with WASM handle exports (`wasm_formats_srt_qa_handle`, `wasm_formats_export_proofsheet_handle`), and golden vectors live in [`contracts/structured-formats-v1/qa_cases.json`](../contracts/structured-formats-v1/qa_cases.json).
- Capability discovery via `KERNEL_CAPABILITIES` (PyO3) and `wasm_version().capabilities` (WASM) alongside `KERNEL_VERSION` (`0.4.0`).

## Personal translation memory

The `wuwaterm-tm-v1` capability exposes the [ADR 0023](../docs/adr/0023-local-translation-memory.md)
portable format and local matching rules. Call Python `tm_dispatch(json.dumps(request))`
and decode the returned JSON, or call `kernel.tmDispatch(request)` in JavaScript
(raw WASM export `wasm_tm_dispatch`). Both return `{ok: true, data}` or
`{ok: false, error: {code}}`. No file, clock or storage access occurs in the kernel.

| Request `op` | Other request fields | Success data |
| --- | --- | --- |
| `parse` | `raw` as the original UTF-8 text, including any BOM | Validated file in input order |
| `format` | `file` | Two-space JSON in input order, including the final LF |
| `keys` | `source` | Raw SHA-256, nullable context hash, case-sensitive whitespace key and ASCII digit mask |
| `identity` | `entry` | NUL-separated candidate key |
| `merge_pair` | `existing`, `incoming` entries with the same identity | One merged entry |
| `merge` | `file`, `incoming` entry array | Merged file in local order |
| `confirm_entry` | `candidate`, UTC `stamp`, optional `existing` entry | New or updated entry |
| `confirm` | `file`, `candidate`, UTC `stamp` | Updated file |
| `lookup` | `entries`, `queries` | Ranked hits per query with zero-based `entry_index`, match kind, freshness and reasons |
| `few_shot` | `entries`, `queries`, optional `config` | Read-only `{source, target, match_kind}` references per query |

Decode bytes strictly before passing `raw`. Parsing and formatting enforce the
8 MiB UTF-8 limit. File mutations check the complete canonical size. Callers
using individual row operations must check the resulting file before commit.
A candidate requires `direction`, `source_text` and `target_text`, with optional
`prev_source`, `next_source`, `origin` (default `human_confirmed`), `note`,
`terms_db_revision` and `game_version`. Omitted evidence survives a repeat
confirmation. Explicit null clears that field. Repeating the same game version
preserves the recorded revision. A changed game version alone clears it.

Queries require `direction` and `source`, with optional
`limit`, `current_terms_db_revision`, `current_game_version`, `prev_source`,
`next_source`, `prev_unhashable` and `next_unhashable`. Normalized lookup collapses
whitespace and preserves case. Only raw source and two-sided context equality
can produce `context_exact`. Only verified fresh context matches qualify for
reuse. Export keeps entry order to preserve ranking ties.

The reference selector indexes up to 32 queries at once and applies Unicode
case folding to 2/3-gram similarity and pair deduplication. It ranks
normalized, masked, then similar hits by score, verified freshness, usage,
update time and input order. Its defaults are `config.min_score = 0.35` and
`config.max_total_scalars = 1200`, with at most three pairs and 400 scalars per side.

Web uses the verified editor WASM module for both page memory and the
self-hosted Node store. The latter escapes the numeric mask's NUL sentinel
for SQLite. See the [Web adapter](../web/lib/translation-memory.ts).

## Build & Verification

### 1. Core pure-Rust & WASM-host unit tests

```bash
cd crates && cargo test --locked -p wuwaterm-text-kernel && cargo test --locked -p wuwaterm-text-kernel-wasm
```

### 2. WASM target build + Node.js contract verification

```bash
rustup target add wasm32-unknown-unknown
cd crates && cargo build --locked -p wuwaterm-text-kernel-wasm --target wasm32-unknown-unknown --release
node wuwaterm-text-kernel-wasm/js/test_contracts.mjs
```

The 512-segment handle-vs-stateless comparison benchmark runs against the same built module:

```bash
node wuwaterm-text-kernel-wasm/js/bench_handles.mjs
```

### 3. Delivery PyO3 wheel build & full Python/Rust parity

```bash
WUWATERM_KERNEL_SOURCE_COMMIT="$(git rev-parse HEAD)" maturin build --locked --release --manifest-path crates/wuwaterm-text-kernel-py/Cargo.toml --interpreter python --out crates/target/wheels
python -m pip install --force-reinstall crates/target/wheels/*.whl
PYTHONPATH=src python -m pytest tests/test_native_kernel.py tests/test_native_parity.py
```

The `extension-module` feature enables PyO3's `abi3-py311`, so a build under any Python 3.11+ interpreter produces the single `cp311-abi3` wheel the release and CI workflows ship and test.

All three targets (core unit tests, WASM + Node.js contracts, PyO3 delivery wheel + 1.1M Unicode scalar / contract / fuzz / gating / review parity) run automatically on GitHub Actions via [`.github/workflows/rust-text-kernel.yml`](../.github/workflows/rust-text-kernel.yml). The former `scripts/benchmark_rust_adoption.py` benchmark script and its test were retired with the duplicate pure-Python paths (#496), and the workflow has no benchmark step.
