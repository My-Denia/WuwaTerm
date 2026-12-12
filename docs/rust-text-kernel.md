# Shared Rust Text Kernel (`crates/` & `wuwaterm.native_kernel`)

WuwaTerm ships a multi-target Rust Cargo workspace under [`crates/`](../crates/README.md) alongside an optional, non-breaking Python adapter [`src/wuwaterm/native_kernel.py`](../src/wuwaterm/native_kernel.py).

## Why a Shared Pure-Algorithm Kernel

`segmentation-v1`, Unicode scalar <-> UTF-16 coordinate mapping, and multi-pattern exact term scanning are deterministic pure text algorithms shared by Core (Python) and Web/Worker clients (JavaScript/TypeScript). Centralizing them in a zero-dependency (`std`-only) Rust crate eliminates cross-runtime Unicode drift (such as host-language `isdigit()` version differences or UTF-16 surrogate slicing bugs) without introducing mandatory native builds into the Python package.

## Workspace Layout

- [`crates/wuwaterm-text-kernel/`](../crates/wuwaterm-text-kernel/): Pure `std`-only core library (`text_spans`, `segmentation`, `aho_corasick`) and `wuwaterm-kernel-cli` binary. Zero network, SQLite, or UI dependencies.
- [`crates/wuwaterm-text-kernel-py/`](../crates/wuwaterm-text-kernel-py/): Optional PyO3 / maturin extension building the `_wuwaterm_text_kernel` Python module.
- [`crates/wuwaterm-text-kernel-wasm/`](../crates/wuwaterm-text-kernel-wasm/): `wasm32-unknown-unknown` `cdylib` plus a zero-bundler ESM wrapper ([`js/index.mjs`](../crates/wuwaterm-text-kernel-wasm/js/index.mjs)) and TypeScript definitions ([`js/index.d.mts`](../crates/wuwaterm-text-kernel-wasm/js/index.d.mts)) for Browser, Web Worker, and Node.js runtimes.
- [`crates/scripts/run_differential_and_bench.py`](../crates/scripts/run_differential_and_bench.py): Differential parity harness against `contracts/segmentation-v1.json` (40/40 fixtures), all 1,112,064 non-surrogate Unicode scalars, seeded fuzz corpora, and optional real dictionary benchmarks.

## Non-Breaking Python Adoption (`wuwaterm.native_kernel`)

`src/wuwaterm/native_kernel.py` is the optional pure-matching adapter (the runtime image installs it; `WUWATERM_DISABLE_NATIVE_KERNEL=1` turns it off):

1. It probes for the optional `_wuwaterm_text_kernel` native extension lazily on first call.
2. When the native extension is absent (the default for pure-Python installs) or `WUWATERM_DISABLE_NATIVE_KERNEL=1` is set, every function and `TermScanner` transparently delegates to the pure-Python implementation with identical return types and Unicode-scalar semantics. The `TermScanner` fallback is the shared [`term_matching.AhoCorasickAutomaton`](../src/wuwaterm/term_matching.py), not a second Aho-Corasick implementation.
3. The Rust core ships Python 3.12's Unicode 15.0.0 `str.isdigit()` table. On a runtime with a different Unicode database (Python 3.11 reports 14.0.0) the adapter derives the delta from the running interpreter and installs it into the kernel once, so the native path follows the runtime instead of being disabled for digit-dependent calls.
4. The admission gates (ASCII/Latin word boundaries, plural rules, single-character name context, and the pinned CJK word boundary) run in Rust too. `crates/wuwaterm-text-kernel/src/gating.rs` receives the policy data from Python: the jieba-derived word list, the compound/honorific/particle sets, and the runtime Latin ranges. Scanning is shared; review and translation keep their own decisions.
5. Existing runtime modules (`lookup.py`, `term_matching.py`, `application.py`, `wuwaterm_api/`) and `pyproject.toml` require no Rust toolchain and incur zero breaking changes.

## Wheel and Runtime Image

- Build the wheel after a Cargo build: `python scripts/build_native_wheel.py --out dist --commit "$(git rev-parse HEAD)" --python .venv/bin/python`. It embeds the source commit, so a delivered image can prove which Rust tree it loads.
- `scripts/build-delivery.sh` requires `--kernel-wheel` and copies it into the build context (`deploy/wheels/`) and the bundle inputs; `scripts/component_artifact.py` verifies the installed extension files against that wheel.
- `deploy/Dockerfile` installs `deploy/wheels/*.whl` when present and records the distribution in the install probe. The probe step asserts the extension's `SOURCE_COMMIT` equals the image's `SOURCE_COMMIT` before it runs.
- A plain `docker compose build` with no wheel keeps the pure-Python path. That fallback is a transition for environments without a wheel and goes away once self-host builds stage one.

## Build & CI Verification

The Rust unit tests, the `wasm32-unknown-unknown` release build with its Node.js contracts, the PyO3 wheel build via `maturin`, the full differential parity run and the Python-vs-Rust benchmark all execute on `ubuntu-latest` in [`.github/workflows/rust-text-kernel.yml`](../.github/workflows/rust-text-kernel.yml), on every pull request that changes `crates/**`, the Python kernel files it mirrors, `contracts/segmentation-v1.json` or the workflow itself. Push the branch, open a pull request (a draft is enough) and read the workflow result.

The PyO3 job also runs the Python/Rust differential parity tests in `tests/test_native_gate_parity.py` (selection, batch API and lexicon helpers). The benchmark step runs `scripts/benchmark_rust_adoption.py --quick` against the installed PyO3 wheel and uploads the JSON report as an artifact; the Markdown table is in the job summary.

To reproduce one failing test, run it by node id, for example one Python fallback test:

```bash
python -m pytest tests/test_native_kernel.py::test_term_scanner_overlaps_priority_and_empty_inputs
```

[`crates/README.md`](../crates/README.md) lists the Cargo, WASM and PyO3 build commands for reproducing a red workflow job. [`docs/research/rust-text-kernel-and-aho-corasick.md`](research/rust-text-kernel-and-aho-corasick.md) holds the earlier research baseline and phase timing analysis.
