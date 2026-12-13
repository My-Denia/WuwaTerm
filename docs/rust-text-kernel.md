# Shared Rust Text Kernel (`crates/` & `wuwaterm.native_kernel`)

WuwaTerm ships a multi-target Rust Cargo workspace under [`crates/`](../crates/README.md) alongside an optional, non-breaking Python adapter [`src/wuwaterm/native_kernel.py`](../src/wuwaterm/native_kernel.py).

## Why a Shared Pure-Algorithm Kernel

`segmentation-v1`, `segmentation-v1-gaps`, Unicode scalar <-> UTF-16 coordinate mapping, multi-pattern exact term scanning, and FST-backed CJK boundary gating are deterministic pure text algorithms shared by Core (Python) and Web/Worker clients (JavaScript/TypeScript). Centralizing them in a pure-Rust crate (using mature `aho-corasick`, `fst`, and `memchr` libraries, with zero network, SQLite, or UI dependencies) eliminates cross-runtime Unicode drift without introducing mandatory native builds into the Python package.

## Workspace Layout

- [`crates/wuwaterm-text-kernel/`](../crates/wuwaterm-text-kernel/): Pure-algorithm core library (`text_spans`, `segmentation`, `aho_corasick`, `gating`) built on `aho-corasick` (`ContiguousNFA` + `MatchKind::Standard`), `fst` (`SetBuilder::memory()` with `default-features = false`), and `memchr`. Compatible with Linux/Windows PyO3 and `wasm32-unknown-unknown`.
- [`crates/wuwaterm-text-kernel-py/`](../crates/wuwaterm-text-kernel-py/): Optional PyO3 extension building the `_wuwaterm_text_kernel` Python module (maturin builds the wheel; its `pyproject.toml` declares maturin as build backend with `features = ["extension-module"]` and `module-name = "_wuwaterm_text_kernel"`; the `extension-module` feature enables PyO3 `abi3-py311`, so one wheel covers Python 3.11-3.14).
- [`crates/wuwaterm-text-kernel-wasm/`](../crates/wuwaterm-text-kernel-wasm/): `wasm32-unknown-unknown` `cdylib` plus a zero-bundler ESM wrapper ([`js/index.mjs`](../crates/wuwaterm-text-kernel-wasm/js/index.mjs)) and TypeScript definitions ([`js/index.d.mts`](../crates/wuwaterm-text-kernel-wasm/js/index.d.mts)) for Browser, Web Worker, and Node.js runtimes.

## Non-Breaking Python Adoption (`wuwaterm.native_kernel` & `wuwaterm.native_gate`)

`src/wuwaterm/native_kernel.py` and `src/wuwaterm/native_gate.py` form the optional pure-matching adapter (the runtime image installs it; `WUWATERM_DISABLE_NATIVE_KERNEL=1` turns it off):

1. It probes for the optional `_wuwaterm_text_kernel` native extension lazily on first call.
2. When the native extension is absent (the default for pure-Python installs) or `WUWATERM_DISABLE_NATIVE_KERNEL=1` is set, every function (`segment_text`, `pair_segments`, `pair_segments_with_gaps`, `text_spans` helpers) and `TermScanner` transparently delegates to pure Python with identical return types and Unicode-scalar semantics. The `TermScanner` fallback is the shared [`term_matching.AhoCorasickAutomaton`](../src/wuwaterm/term_matching.py), not a second Aho-Corasick implementation.
3. The Rust core ships Python 3.12's Unicode 15.0.0 `str.isdigit()` table. On a runtime with a different Unicode database (Python 3.11 reports 14.0.0) the adapter derives the delta from the running interpreter and installs it into the kernel once, so the native path follows the runtime instead of being disabled for digit-dependent calls.
4. Admission gates (ASCII/Latin word boundaries, plural rules, single-character name context, and the pinned CJK word boundary) run in Rust over a single immutable `fst::Set<Vec<u8>>` with zero-copy UTF-8 local windows. `GatedTermMatcher` exposes both `select_spans` and batch `select_spans_batch`, and `ReviewScanner` exposes batch source-side `collect_mentions` releasing the GIL once per call.
5. Existing runtime modules (`lookup.py`, `term_matching.py`, `application.py`, `wuwaterm_api/`) and `pyproject.toml` require no Rust toolchain and incur zero breaking changes.

## Wheel and Runtime Image

- `deploy/Dockerfile` builds the PyO3 wheel in its own `kernel-build` stage on the same `python:3.11-slim` base via maturin (`WUWATERM_KERNEL_SOURCE_COMMIT` env var at compile time) and installs it into the runtime image. No entry point stages a wheel, and the runtime image never carries a Rust toolchain.
- The wheel embeds the Core source commit (`SOURCE_COMMIT`). The probe step requires the extension to import and its commit to equal the image's `SOURCE_COMMIT`; `WUWATERM_DISABLE_NATIVE_KERNEL=1` is the explicit run-time rollback.
- `scripts/build-delivery.sh` exports that wheel from the same Docker stage and seals it with the image, so `scripts/component_artifact.py` verifies every installed extension file against it.
- A plain source or compose build may leave `SOURCE_COMMIT` at `unknown`; the extension still has to import and its embedded value must equal the image label. The production delivery passes the real SHA, and `deploy/vps-update.sh` / `scripts/runtime_update.py` verify the image revision against it.

## Release Artifacts (native wheels and WASM bundle)

- The release workflow builds two maturin native wheels on hosted runners, one `cp311-abi3` wheel per platform covering Python 3.11-3.14: Linux (built through the Dockerfile `kernel-wheel` stage, so its glibc matches the `python:3.11-slim` runtime exactly, and import-checked under both Python 3.11 and 3.12) and Windows (`win_amd64` for the Windows desktop consumer). Each wheel is import-checked with its embedded `SOURCE_COMMIT` assertion on its own platform.
- The versioned WASM bundle (`wuwaterm-text-kernel-wasm-<version>.tar.gz`) carries `wuwaterm_text_kernel_wasm.wasm`, `index.mjs`, `index.d.mts` and a `manifest.json` (kernel version, source commit, per-file sha256). It passes `node crates/wuwaterm-text-kernel-wasm/js/test_contracts.mjs` before packaging.
- All five payloads (pure-Python wheel and sdist, two native wheels, WASM bundle) are covered by `SHA256SUMS` and listed in `release-manifest.json` (`assets`, `native_wheels`, `wasm_bundle`) beside the two checksum/manifest files, for seven release assets in total.
- The image jobs reuse the sha256-verified Linux abi3 wheel by overriding the Dockerfile `kernel-wheel` stage with a build context, so Rust compiles once per release run instead of once per image job. Plain source, compose and delivery builds pass no such context and still compile the wheel from source inside the Dockerfile; that default path is unchanged.

## Build & CI Verification

The Rust unit tests, the `wasm32-unknown-unknown` release build with its Node.js contracts, the maturin PyO3 delivery wheel build, and the consolidated differential parity suite (`tests/test_native_parity.py`: 40/40 segmentation contracts, gap pairing, 200 fuzz texts, FST gating, batch `select_spans_batch`, and `ReviewScanner`) execute on `ubuntu-latest` in [`.github/workflows/rust-text-kernel.yml`](../.github/workflows/rust-text-kernel.yml) on every pull request touching the kernel or its Python mirrors. The full 1,112,064-scalar traversal runs only on that workflow's Python 3.12 leg (the 3.11 leg runs the rest of the parity suite), and the Python-vs-Rust benchmark runs only on `workflow_dispatch` there, not on daily pull-request CI. Core CI (`.github/workflows/ci.yml`) additionally builds the single `cp311-abi3` wheel once per workflow and installs it in the pytest legs, the locked-runtime job and the Web/Windows/Telegram contract jobs, asserting `native_kernel_available()` before their suites run; a historical source predating the abi3 feature skips that install and keeps its pure-Python run. The release workflow additionally publishes the native wheels and WASM bundle described above; building Rust again at release time is confined to those jobs.

To reproduce one failing Python fallback test locally, run it by node id:

```bash
python -m pytest tests/test_native_kernel.py::test_term_scanner_overlaps_priority_and_empty_inputs
```

[`crates/README.md`](../crates/README.md) lists the Cargo, WASM and PyO3 build commands for reproducing a red workflow job. [`docs/research/rust-text-kernel-and-aho-corasick.md`](research/rust-text-kernel-and-aho-corasick.md) holds the earlier research baseline and phase timing analysis.
