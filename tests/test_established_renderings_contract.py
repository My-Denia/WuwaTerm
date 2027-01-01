"""Fixture shape for established-renderings-v1. Native parity checks the values."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "contracts" / "established-renderings-v1.json"

DOC = json.loads(FIXTURES.read_text(encoding="utf-8"))
CASES = DOC["cases"]


def test_established_renderings_contract_shape() -> None:
    assert DOC["version"] == "established-renderings-v1"
    assert DOC["function"] == "wuwaterm.document_anchor.extract_established_renderings"
    names = [case["name"] for case in CASES]
    assert len(names) == len(set(names))
    assert len(names) >= 12
    for case in CASES:
        assert case["source_text"] and case["target_text"]
        assert case["description"]
