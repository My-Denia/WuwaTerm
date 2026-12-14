"""established-renderings-v1: Core extractor against the shared contract cases.

The JSON cases are the cross-end contract: another consumer implementing the
same pure harvest rules must reproduce every `expected` list exactly. This
test only pins Core's side of that contract; it does not import any
consumer-specific code.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from wuwaterm.document_anchor import (
    MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS,
    build_document_anchor,
    extract_established_renderings,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "contracts" / "established-renderings-v1.json"

DOC = json.loads(FIXTURES.read_text(encoding="utf-8"))
CASES = DOC["cases"]


def _pairs(raw: list[list[str]]) -> tuple[tuple[str, str], ...]:
    return tuple((source, target) for source, target in raw)


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_established_renderings_contract_case(case: dict) -> None:
    got = extract_established_renderings(
        case["source_text"],
        case["target_text"],
        official_pairs=_pairs(case.get("official_pairs", [])),
        already_established=_pairs(case.get("already_established", [])),
    )
    assert got == _pairs(case["expected"]), case["name"]
    if "bounded_expected" in case:
        bounded = build_document_anchor(established_renderings=got)
        assert [item.as_pair() for item in bounded.established_renderings] == list(
            _pairs(case["bounded_expected"])
        )
        assert (
            len(bounded.established_renderings)
            == MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS
        )


def test_established_renderings_contract_shape() -> None:
    assert DOC["version"] == "established-renderings-v1"
    assert DOC["function"] == "wuwaterm.document_anchor.extract_established_renderings"
    names = [case["name"] for case in CASES]
    assert len(names) == len(set(names))
    assert len(names) >= 12
    for case in CASES:
        assert case["source_text"] and case["target_text"]
        assert case["description"]
