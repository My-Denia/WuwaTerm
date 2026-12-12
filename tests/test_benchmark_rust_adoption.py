from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "benchmark_rust_adoption.py"

sys.path.insert(0, str(ROOT / "scripts"))
import benchmark_rust_adoption as bench_mod  # noqa: E402


def _assert_no_local_home_paths(payload_text: str) -> None:
    assert "/home/" not in payload_text
    assert "/Users/" not in payload_text
    assert "C:\\Users\\" not in payload_text


def _assert_schema_complete(data: dict[str, object]) -> None:
    assert data["schema_version"] == "rust-adoption-bench-v1"
    assert data["mode"] in {"quick", "full"}
    env = data["environment"]
    assert isinstance(env, dict)
    for key in (
        "python_version",
        "unicode_version",
        "platform",
        "native_kernel_available",
        "node_available",
        "wasm_available",
        "dictionary_surfaces",
    ):
        assert key in env

    artifacts = data["artifacts"]
    assert isinstance(artifacts, dict)
    for key in ("pyo3_so", "pyo3_wheel", "wasm_binary", "wasm_esm_wrapper"):
        assert key in artifacts

    cold = data["cold_start"]
    assert isinstance(cold, dict)
    assert "python_baseline" in cold
    assert "python_text_spans_import" in cold
    assert "pyo3_module_import" in cold
    ac_iso = cold["ac_build_isolated"]
    assert isinstance(ac_iso, dict)
    for key in ("python_only", "native_only", "coexisting_both"):
        assert key in ac_iso
    py_iso = ac_iso["python_only"]
    assert py_iso["available"] is True
    assert py_iso["isolated_subprocess"] is True
    assert py_iso["rss_delta_mib"] >= 0.0
    assert py_iso["build_ms"] >= 0.0

    ffi = data["ffi_boundary"]
    assert isinstance(ffi, list)
    assert len(ffi) >= 6

    pw = data["product_workflows"]
    assert isinstance(pw, dict)
    for key in (
        "short_50",
        "long_2000",
        "manuscript_batch",
        "single_request_lock_and_structure",
        "bulk_corpus_scan",
    ):
        assert key in pw
    assert "wasm_benchmarks" in data


def test_benchmark_quick_outputs_without_native_kernel(tmp_path: Path) -> None:
    env = dict(os.environ)
    env["WUWATERM_DISABLE_NATIVE_KERNEL"] = "1"
    env["PYTHONPATH"] = str(ROOT / "src")
    json_out = tmp_path / "report.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--quick",
            "--json-out",
            str(json_out),
            "--data-dir",
            str(tmp_path / "missing-data"),
            "--wasm-path",
            str(tmp_path / "missing.wasm"),
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    _assert_no_local_home_paths(proc.stdout)
    # Stdout is the Markdown summary; --json-out carries the same report.
    assert "# Rust / PyO3 / WASM Adoption Benchmark (quick)" in proc.stdout
    assert "None ms" not in proc.stdout
    assert "Nonex" not in proc.stdout
    data = json.loads(json_out.read_text())
    _assert_schema_complete(data)
    assert data["mode"] == "quick"
    assert data["environment"]["native_kernel_available"] is False
    assert data["cold_start"]["pyo3_module_import"]["available"] is False
    assert data["wasm_benchmarks"]["available"] is False
    assert data["product_workflows"]["bulk_corpus_scan"]["source"] == "synthetic"
    assert data["product_workflows"]["bulk_corpus_scan"]["native_ac_scan_ms"] is None


def test_benchmark_small_real_multitext_is_not_padded_with_synthetic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("WUWATERM_DISABLE_NATIVE_KERNEL", "1")
    from wuwaterm import native_kernel

    native_kernel.reset_native_kernel_cache()
    mt_path = tmp_path / "wutheringdata" / "Textmaps" / "zh-Hans" / "multi_text" / "MultiText.json"
    mt_path.parent.mkdir(parents=True)
    mt_path.write_text(
        json.dumps(
            [
                {"Id": "1", "Content": "在黑海岸开启声骸技能。"},
                {"Id": "2", "Content": "   "},
                {"Id": "3", "Content": "今州城共鸣者集结。"},
                {"Id": "4", "Content": "共鸣解放测试。"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    try:
        report = bench_mod.run_benchmark(
            quick=True,
            data_dir=tmp_path,
            wasm_path=tmp_path / "missing.wasm",
            wheel_path=None,
            warmup=1,
            iterations=2,
        )
    finally:
        native_kernel.reset_native_kernel_cache()

    assert report["environment"]["real_multitext_available"] is True
    bulk = report["product_workflows"]["bulk_corpus_scan"]
    assert bulk["source"] == "real_multitext"
    assert bulk["line_count"] == 3
