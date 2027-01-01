# Shared Rust Text Kernel (`crates/` & `wuwaterm.native_kernel`)

WuwaTerm ships a multi-target Rust Cargo workspace under [`crates/`](../crates/README.md) alongside the thin Python bridge [`src/wuwaterm/native_kernel.py`](../src/wuwaterm/native_kernel.py).

## Why a Shared Pure-Algorithm Kernel

`text_spans`, `segmentation-v1`, `segmentation-v1-gaps`, `structure-check-v1`, `structured-formats-v1`, Unicode scalar <-> UTF-16 coordinate mapping, multi-pattern exact term scanning, and FST-backed CJK boundary gating are deterministic pure text algorithms shared by Core (Python), Windows, and Web/Worker clients (JavaScript/TypeScript). Centralizing them in a pure-Rust crate (using mature `aho-corasick`, `fst`, `memchr`, `serde`, and `serde_json` libraries, with zero network, SQLite, or UI dependencies) eliminates cross-runtime drift and duplicate pure-Python implementations.

## Workspace Layout

- [`crates/wuwaterm-text-kernel/`](../crates/wuwaterm-text-kernel/): Pure-algorithm core library (`text_spans`, `segmentation`, `structure_check`, `formats`, `aho_corasick`, `gating`) built on `aho-corasick` (`ContiguousNFA` + `MatchKind::Standard`), `fst` (`SetBuilder::memory()` with `default-features = false`), `memchr`, `serde`, and `serde_json`. Compatible with Linux/Windows PyO3 and `wasm32-unknown-unknown`. `formats` implements the stateless raw-text-driven `structured-formats-v1` contract ([`contracts/structured-formats-v1/SPEC.md`](../contracts/structured-formats-v1/SPEC.md)) with seven parity JSON endpoints (`formats_parse_v1`, `formats_export_v1`, `formats_validate_slots_v1`, `rfc4180_parse_rows_v1`, `rfc4180_format_rows_v1`, plus `subtitle-qa-v1` `formats_srt_qa_v1` and `proofsheet-export-v1` `formats_export_proofsheet_v1`) and advertises capabilities via `KERNEL_CAPABILITIES` / `wasm_version().capabilities`.
- [`crates/wuwaterm-text-kernel-py/`](../crates/wuwaterm-text-kernel-py/): PyO3 extension building the `_wuwaterm_text_kernel` Python module (maturin builds the wheel; its `pyproject.toml` declares maturin as build backend with `features = ["extension-module"]` and `module-name = "_wuwaterm_text_kernel"`; the `extension-module` feature enables PyO3 `abi3-py311`, so one wheel covers Python 3.11-3.14).
- [`crates/wuwaterm-text-kernel-wasm/`](../crates/wuwaterm-text-kernel-wasm/): `wasm32-unknown-unknown` `cdylib` plus a zero-bundler ESM wrapper ([`js/index.mjs`](../crates/wuwaterm-text-kernel-wasm/js/index.mjs)) and TypeScript definitions ([`js/index.d.mts`](../crates/wuwaterm-text-kernel-wasm/js/index.d.mts)) for Browser, Web Worker, and Node.js runtimes.

## Bilingual manuscripts

Both editor bindings provide `manuscript-units-v1` through
`ManuscriptSession`. Core's HTTP service does not retain editor sessions.
Use a matching WebAssembly binary and wrapper. Clients that still depend on
the old snapshot API need their pinned release until they migrate.

Open one session per editor with a fresh 32-hex-digit namespace. Python
accepts `ManuscriptSession(key, source, target)`, `from_v8_state` or
`open_json` with an `op: "open"` request. JavaScript accepts
`kernel.openManuscriptSession({ key, source, target, state })` and requires
`free()` in a `finally` block when the editor closes. The WASM module
allows 16 live manuscript sessions.

Submit half-open scalar edits in application order. Use `edit_text` or
`edit_batch` in Python and `editText` or `editBatch` in JS. Pass
`coalesce` only for consecutive typing within the editor's 1,200 ms interval.
An adjacent single-scalar insertion, backspace or forward delete can join
the previous keystroke on the same side. Pass false after moving the caret.
Line breaks, replacements, paste, inferred edits and multi-edit batches
break the run.
An IME commit is one net replacement. Undo and redo return editor splices
in application order and a unit delta. Python returns each splice as
`(side, start, end, text)`. The journal retains 50 transactions. A new edit
after undo discards the redo branch. Each step includes the current `stats`
and `info`, so an editor can refresh both from one reply.

Use `mark_step()` (JS `markStep()`, JSON `{"op":"mark_step"}`) for a
client-only decision. It uses one slot without changing the text or units.
Key client metadata by `tx_id` within the session. A new transaction gets a
monotonically increasing ID. Continued typing and grouped writes keep it.
On undo or redo, `tx_id` identifies the transaction just traversed, while
`step_id` is the resulting position (initially 0). A multi-step seek reports
the last transaction crossed, or the current position if already there.
Remove metadata for `evicted_tx_ids` and `truncated_tx_ids` (in redo order)
from each reply. Use `can_undo` and `can_redo` for journal availability.

Wrap a single user action such as streamed delivery in `begin_group()` and
`end_group()` (JS `beginGroup()` and `endGroup()`). Close it in a finally
block. The first write, including a mark, allocates one step ID. To receive
the ID and removal lists when starting with the void request-dispatch
operation `mark`, call `mark_step()` first inside the group. All
subsequent writes reuse it. Empty groups cost no history. A failed request
leaves earlier successful writes in the group. Close the group before
undo, redo or an independent edit. Groups cannot nest. Use `undo_to` and
`redo_to` (JS `undoTo` and `redoTo`) with retained step IDs. `fork()`
copies the current timeline into an independent session. Free both JS
handles when done.

For paragraph navigation use `step_unit(side, at, delta)` (JS `stepUnit`).
The zero-based index and count follow the chosen side's reading order.
The target side visits only linked units. Delta zero selects the current
unit, negative values go back and positive values advance. The result
includes scalar `source_start`, `source_end`, `target_start` and `target_end`.
Missing translations have null target coordinates. A step outside the
unit list returns null. Navigation never starts a review partition.

Use `info()` for document identity, progress and any delivery hint.
`delivery_check()` in Python and `deliveryCheck()` in JS return just the
hint fields (`unchanged`, `repeated` with a focus span, or an empty object).
`overview()` reports notices, unresolved work and available actions. These
queries cache their results until a change.

`review_slice` and `reviewSlice` return the requested window range. Python
uses the same pair tuples as `pair_segments`. The per-side SHA-256 hashes
are available from `review_hashes` or `reviewHashes`. Use `review_keys` or
`reviewKeys` for all keys in the active partition. For individual requests,
pass a list of `[[sourceStart, sourceEnd], [targetStart, targetEnd]]` pairs to
`review_keys_for_ranges` or `reviewKeysForRanges`. The lookup leaves the
partition and its cache intact. It locates ranges by index and hashes the
selected text, identities and links. A partial source unit yields a missing
key and cannot certify a result after an edit.

Once a review partition is active, each edit, undo and redo includes
`step.review` for its current limit and merge settings. `window_count` is the
new total. If `window_structural_change` is true, discard the old window
indices and request the visible slice again. Otherwise refresh only the
zero-based indices in `changed_windows`. Later windows that only shifted
retain their projections. Read current positions from the session when needed.
`step.delta.changed_units` continues to index source occurrences.

`save_state_json(draft)` and `saveStateJson(draft)`
return version 3 translation state for the v8 container. Clients write v8
and can reopen v1–v7 files through the existing migration paths. When a
historical alignment no longer fits, JSON open preserves both texts and
marks the units uncertain. Plans, file
state, structural transactions and streaming deliveries can inspect the
whole manuscript. Ordinary typing changes one unit and a suffix offset on the
edited side. Moving the edit point adjusts only intervening spans.
Structural history shares Rope roots and snapshots the ordered units.
For an active partition, a structural change computes the exact window
count immediately and defers window caches until the next read.

A manuscript has a durable ID and ordered source units. Each unit has its
own ID, source range, optional target range, provenance and any recorded
confirmation. A unit can cover several paragraphs or part of one. Text
and coordinates can change independently of identity. The ID generator
belongs to the editing session, so undo followed by a new edit and two
clients reopening the same file cannot allocate the same new unit ID.

- Pairing navigation and synchronized scrolling use the same inspected
  links on both clients. `pairing` returns the two lanes, proposals and
  attention rows. `review_links` returns each trusted pair's original index,
  scalar ranges and protection flag. A gap never renumbers a later occurrence.
- Clipboard moves can preserve identities once within the same document.
  A plain paste cannot.
- Imported free text may have a proposed order. Only a recorded decision,
  a trusted bilingual cell or a successful write links the two sides.
  Uncertain passages remain visible and cannot supply memory or completion.
  A deliberate omission belongs to the source and survives clearing the
  translation. Ordinary editing keeps unmodified neighbours intact.
- Session metadata distinguishes unfinished work (`pending`, including
  passages that need a decision) from a safe opportunity to continue
  (`resumable`, at least one insertion or replacement). `overview` reads
  notices, counts of unverified regions, proposals and omissions, and the
  kinds of writes available. Neither read returns translated text, baselines
  or evidence. The same decisions drive the detailed dispatch plan.
- `confirm_order` confirms only the proposals in the displayed revision.
  Call it after the user accepts that order, on the same revision that
  supplied the preview. It rejects a document with no proposals. Manual
  selections still use explicit source and target ranges.
- A memory lookup at the caret reads the selected unit and its two
  source neighbours. A target cursor needs a current link. Loose text
  and whitespace between passages never inherit a nearby receipt.
  Batch reuse requests the full table. Consistency checks read trusted
  ranges with their write protection. To check translation evidence against
  the current source, `receipts` returns just the live delivery identifiers
  in reading order. Replacing a translation changes its receipt even if
  its text stays identical. Editing a target can leave the original reference
  available for comparison. It does not certify the revised wording.
- Once no safe automatic writes remain, session info can include
  `unchanged`, the first unconfirmed machine unit whose entire sequence
  of Unicode letters matches the source (at least 32 letters). The unit
  ID and both scalar ranges let a reader inspect it, approve keeping it,
  edit or explicitly retranslate just that occurrence. Numbers and layout
  may differ. This is a [CAT review prompt](https://docs.weblate.org/en/latest/user/checks.html#unchanged-translation).
  It never invalidates an alignment, schedules another request or writes
  to translation memory. A fresh open recomputes it from the existing state.
- `reuse` validates all memory choices against one revision and returns a
  step with target splices in descending original coordinate order. Apply
  them in the supplied order. Several units can share one insertion.
  Only the inserted text crosses the binding. Live request tickets end
  with the transaction. The persisted manuscript format is unchanged.
- A review window may group several units or split an oversized one. It
  cannot create a new mapping. A request can carry up to 64 confirmed
  rows. Crossed links remain usable for editing even where a sequential
  API cannot check them together.
- `reading` returns the closest linked span on the scrolling side and its
  counterpart, in that order. Only usable pairs participate. Editors map
  positions inside those bounds with their own layout, clamping in gaps.
  With no links they can follow scroll fraction. This read has no effect
  on confirmation, review or reuse.
- Merged review windows carry the exact confirmed links that apply
  to their two cores, in relative scalar offsets. The whole-document
  projection is available only in short mode. An absent list on a plain
  text check delegates to automatic matching. An explicit empty list
  forbids it. Unmerged local structure checks need neither projection.
- `review_keys` is for late responses and undo or redo. The key covers
  the document, ordered unit occurrences, both texts and the applicable
  request links. It excludes absolute editor positions. A fragment of
  a unit has no key. Bindings still check direction, status, choices and
  service freshness. No key is saved.
- Both `review_map` and `review_positions` take nonoverlapping
  replacements in ascending order in the original text. Each entry
  holds the scalar start, exclusive end and inserted length. A boundary
  insertion shifts the next occurrence, leaving the previous one alone.
  Edits before and after a passage never invalidate the middle. A range
  touched by a replacement can still be located for rechecking. It cannot
  authorize a correction, even when the replacement has the same length.
- `review_map` moves review choices and progress with the surviving
  source ranges. A saved file without the editor's transaction can also recover a shifted
  source fingerprint unique on both sides. Count duplicates before
  assignment, including records already matched by position. Only ranges
  and progress cross the binding while editing. A matching location
  alone cannot validate a result against new text or a new dictionary.
- `term_groups` reads places from the open manuscript. An English
  spelling can join another form only with the same complete set of
  official candidates. A passage supplied for a missing name is a trusted
  link for navigation. It never becomes a matched or replaceable span.
- The request snapshot records the actual units sent. A reply can follow
  an unchanged occurrence past edits elsewhere. A replaced source,
  changed destination or different document cannot accept that reply.
  For an explicit retranslation, `mark` takes one source range and the
  existing target range as `over` before dispatch. Both `preview` and
  `land` follow these two occurrences. Confirming the requested pair or
  replacing part of it, even with the same text, revokes the request.
  Clients pinned to this bridge no longer call a separate `write`.
  Pending requests and automatic write rights never come from a file.

The [ownership tests](../crates/wuwaterm-text-kernel/src/manuscript/tests/ownership.rs)
cover migration and editing rules. The [session tests](../crates/wuwaterm-text-kernel/src/manuscript/tests/session.rs)
compare incremental results with a full recomputation. The text kernel keeps
no I/O or model logic. The UI owns selection, undo order, disk access,
and deciding when to ask for confirmation.

## Python Integration (`wuwaterm.native_kernel`)

`src/wuwaterm/native_kernel.py` is the zero-internal-import leaf bridge binding Python to `_wuwaterm_text_kernel` (install a release `wuwaterm-text-kernel` `cp311-abi3` wheel or build locally with `maturin develop --release -m crates/wuwaterm-text-kernel-py/Cargo.toml`):

1. **Required native kernel (no pure-Python fallback):** `text_spans`, `segmentation` (`segment_text`, `pair_segments`, `pair_segments_with_gaps`, `alignments_leave_gaps`), `structural_checks` (`check_segment_structure`, `check_segments_batch`, `paired_tag_integrity`, `attribute_signature`, `extract_placeholders`, `extract_tags`, `is_gender_switch`, `same_tag_repair_body`, `hidden_markup_ranges`), `cjk_span` (`LexiconGate`), `term_matching` (`GatedTermMatcher`), `review` (`ReviewScanner`), `document_anchor` (`extract_established_renderings`), `TermScanner`, and UTF-16 coordinate helpers (`scalar_to_utf16`, `utf16_to_scalar`) delegate unconditionally to `_wuwaterm_text_kernel`. Missing the extension raises a `RuntimeError` with install instructions.
2. **Built-in Unicode 16.0 single source of truth:** `is_py_isdigit`, `structure-check-v1`, and `LexiconGate` Latin word boundaries use the kernel's built-in Unicode 16.0 tables (`unicode-general-category` + Unicode standard properties) across both PyO3 and WASM, with no Python startup codepoint scan or FFI override hook.
3. Admission gates (ASCII/Latin word boundaries, plural rules, single-character name context, and the pinned CJK word boundary) run in Rust over a single immutable `fst::Set<Vec<u8>>` with zero-copy UTF-8 local windows. `GatedTermMatcher` exposes both `select_spans` and batch `select_spans_batch`, and `ReviewScanner` exposes batch source-side `collect_mentions` releasing the GIL once per call.

The Python loader checks for callable methods, not a package version.
Core requires the document planner and single-source markup helpers
(`GatedTermMatcher.select_projected_spans_batch`, `paired_tag_integrity`,
`attribute_signature`, `plan_document`, `extract_markup_tokens`, `extract_tags`,
`extract_internal_placeholders`, `is_gender_switch`, `same_tag_repair_body`,
and `hidden_markup_ranges`). Install the native wheel
from the same Core release. If an older wheel is already installed, run
`python -m pip install --force-reinstall <matching-wheel.whl>`. The binding
version is independent of the shared kernel and WebAssembly version (0.4.0).

For normalized translation input, the batch method takes scalar boundaries
from the retrieval text back to the original source. Literal spellings,
ordinary matches, compatibility spellings and plurals compete in one scan.
A verified literal owner wins only for an identical interval. Longer spans
still take precedence across overlapping intervals. Unchanged text uses the
existing batch method.

## Wheel and Runtime Image

- `deploy/Dockerfile` builds the PyO3 wheel in its own `kernel-build` stage on the same `python:3.11-slim` base via maturin (`WUWATERM_KERNEL_SOURCE_COMMIT` env var at compile time) and installs it into the runtime image. No entry point stages a wheel, and the runtime image never carries a Rust toolchain.
- The wheel embeds the Core source commit (`SOURCE_COMMIT`). The probe step requires the extension to import and its commit to equal the image's `SOURCE_COMMIT`.
- A plain source or compose build may leave `SOURCE_COMMIT` at `unknown`; the extension still has to import and its embedded value must equal the image label. The production delivery passes the real SHA, and `deploy/vps-update.sh` / `scripts/runtime_update.py` verify the image revision against it.

## Subtitle QA and proofsheet export (kernel 0.4.0)

`subtitle-qa-v1` (`formats_srt_qa_v1`, JS `formatsSrtQa`) and
`proofsheet-export-v1` (`formats_export_proofsheet_v1`, JS
`formatsExportProofsheet`) are new modules under `formats/`, not new tables or
Cargo features: both reuse the SubRip scanner, the fail-closed target-slot
resolution, the per-cue metrics and — for markup mismatches — the
structure-check tokenizer, so a QA report, an export and a proofsheet of one
document cannot disagree about what the text is. The kernel workspace moves to
`0.4.0`; the stateless format endpoints, their golden outputs and every existing
PyO3 export are unchanged.

`subtitle-qa-v1` reports `invalid_duration`, `timing_overlap`,
`duration_too_short`, `duration_too_long`, `cps_exceeded`, `line_too_long`,
`too_many_lines`, `blank_line_in_target`, `empty_target`, `tag_mismatch`,
`placeholder_mismatch` and (on request) `untranslated_cue` against an explicit
`cjk_standard` / `latin_standard` / `cjk_strict` / `latin_strict` / `custom`
preset plus per-field overrides. No language is guessed and an untranslated cue
is never measured against its source text. `proofsheet-export-v1` emits the
12-column SubRip cue sheet or the 5-column slot sheet through the shared RFC 4180
formatter, with reviewer notes, inline `qa_flags` and spreadsheet formula
neutralization. The WASM bindings add `wasm_formats_srt_qa_v1` /
`wasm_formats_export_proofsheet_v1` and the cached
`wasm_formats_srt_qa_handle` / `wasm_formats_export_proofsheet_handle` on the
existing 16-slot `wasm_formats_*` table; PyO3 adds `formats_srt_qa_v1` and
`formats_export_proofsheet_v1` plus `SUBTITLE_QA_VERSION`,
`PROOFSHEET_EXPORT_VERSION`, `SUBTITLE_QA_RULES` and `PROOFSHEET_SRT_COLUMNS` /
`PROOFSHEET_SLOT_COLUMNS` / `MAX_SEGMENT_NOTES` / `MAX_SEGMENT_NOTE_BYTES`.
Both capability strings are advertised in `KERNEL_CAPABILITIES` and both
endpoints live in the `structure-check` feature tier (always enabled by the PyO3
and WASM crates). `contracts/structured-formats-v1/qa_cases.json` holds their
golden vectors for Rust, Node.js and Python.

## Release Artifacts (native wheels and WASM bundle)

- The release workflow builds two maturin native wheels on hosted runners, one `cp311-abi3` wheel per platform covering Python 3.11-3.14: Linux (built through the Dockerfile `kernel-wheel` stage, so its glibc matches the `python:3.11-slim` runtime exactly, and import-checked under both Python 3.11 and 3.12) and Windows (`win_amd64` for the Windows desktop consumer). Each wheel is import-checked with its embedded `SOURCE_COMMIT` assertion on its own platform.
- The versioned WASM bundle (`wuwaterm-text-kernel-wasm-<version>.tar.gz`) carries `wuwaterm_text_kernel_wasm.wasm`, `index.mjs`, `index.d.mts` and a `manifest.json` (kernel version, source commit, per-file sha256). It passes `node crates/wuwaterm-text-kernel-wasm/js/test_contracts.mjs` before packaging.
- All eight payloads (pure-Python wheel and sdist, two native wheels, WASM bundle, the Windows and Linux standalone Core bundles, and the selfhost installer package) are covered by `SHA256SUMS` and listed in `release-manifest.json` (`assets`, `native_wheels`, `wasm_bundle`, `core_bundles`, `selfhost`) beside the two checksum/manifest files, for ten release assets in total.
- The image jobs reuse the sha256-verified Linux abi3 wheel by overriding the Dockerfile `kernel-wheel` stage with a build context, so Rust compiles once per release run instead of once per image job. Plain source, compose and delivery builds pass no such context and still compile the wheel from source inside the Dockerfile; that default path is unchanged.

## Build & CI Verification

[Rust Text Kernel](../.github/workflows/rust-text-kernel.yml) runs the Rust unit tests and the WASM release build with Node.js contracts. For the same kernel paths, [CI](../.github/workflows/ci.yml) runs Python parity with the verified `native-wheel-cp311-abi3` artifact shared by the pytest, locked-runtime, package and consumer contract jobs. The [parity action](../.github/actions/native-parity/action.yml) verifies the checkout and embedded source commit, then runs the native contracts and differential tests. Python 3.12 scans all 1,112,064 Unicode scalars and 3.11 checks boundary ranges. A manual Rust Text Kernel run builds its own wheel and runs the same parity checks.

To reproduce one failing native-kernel guard test locally, run it by node id:

```bash
python -m pytest tests/test_native_kernel.py::test_missing_native_kernel_raises_clear_runtime_error
```

[`crates/README.md`](../crates/README.md) lists the Cargo, WASM and PyO3 build commands for reproducing a red workflow job. [`docs/research/rust-text-kernel-and-aho-corasick.md`](https://github.com/My-Denia/WuwaTerm/blob/5e11cc45fa9ac33ca6c8f99f1c70b13d714b3169/docs/research/rust-text-kernel-and-aho-corasick.md) holds the earlier research baseline and phase timing analysis.

## Document anchors and consistency review (kernel 0.3.0)

Discover `document-anchor-extract-v1` and `consistency-lqa-v1` via
`KERNEL_CAPABILITIES` or `kernel.version().capabilities`. The PyO3 batch
functions `anchor_extract_v1_json`, `lqa_scan_v1_json` and `lqa_plan_v1_json`
release the GIL. The JS methods are `anchorExtract`, `lqaScan` and `lqaPlan`.
The [ABI and fixtures](../contracts/consistency-lqa-v1/SPEC.md) cover
directional term rules, incomplete snapshots and scalar patch preconditions.
Core's `extract_established_renderings` delegates to `anchor_extract_v1_json`,
so the Python ledger and the WASM client run one implementation of the
established-rendering rules; `tests/test_native_parity.py` still checks the
Python facade and anchor bounds against the batch kernel and shared vectors.

The WASM bindings also expose cached handles: `wasm_lqa_open` /
`wasm_lqa_scan_handle` / `wasm_lqa_plan_handle` / `wasm_lqa_free` keep one
parsed snapshot and its analysis, and `wasm_formats_open` /
`wasm_formats_export_handle` / `wasm_formats_reconfigure_csv_handle` /
`wasm_formats_free` keep one structured-format parse. The session and
document tables are 1-based, reuse freed slots, and cap at 16 live handles;
handles carry a per-slot generation, so a freed handle stays rejected after
its slot is reused. The automaton table, which shipped uncapped, now uses the
same table implementation with a 64-slot cap: that bounds a leak, but a
client holding more than 64 live automata would now get an explicit error
instead of unbounded growth. Clients detect the cached exports by name
because the capability list and version string are unchanged. The stateless
endpoints and the PyO3 exports are unchanged.
`crates/wuwaterm-text-kernel-wasm/js/bench_handles.mjs` reproduces the
512-segment comparison.
