"""Ambiguous one-character name mentions in review-v2 (``ambiguous-mention-v1``)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path

import pytest

from tests._product_test_helpers import clear_llm_env, resolution_context_for
from tests.test_api import bearer, build_client_app, call, issue_device, run
from wuwaterm.application import (
    REVIEW_FEATURE_AMBIGUOUS_MENTION,
    REVIEW_MAX_JSON_BYTES,
    ReviewRequestError,
    project_review_report,
    review_pair,
    service_capabilities,
)
from wuwaterm.cjk_span import MATCHER_REVISION
from wuwaterm.lookup import TermService
from wuwaterm.review import (
    REASON_AMBIGUOUS_MENTION,
    RULE_TERM_PAIR,
    VERDICT_CONFLICT,
    VERDICT_NEEDS_REVIEW,
    VERDICT_NOT_EVALUATED,
    VERDICT_VERIFIED,
    ReviewCandidate,
    ReviewCoverage,
    ReviewDictionary,
    ReviewFinding,
    ReviewReport,
    ReviewSource,
    ReviewSpan,
)

MATCHER_V10 = "57428b88978597d95840f56ba0080a4f8fb11d4860fe8ea5532d3c1e7c6a918a"
MATCHER_PLACEHOLDER = "<matcher-revision>"
REQUEST_ID = "req-snapshot"

REVIEW_CASES: tuple[tuple[str, str, str, str], ...] = (
    ("enumeration", "今汐、椿姐、守岸人一起出发。", "Jinhsi, Camellya and the Shorekeeper set out.", "en"),
    ("compound_alone", "红椿蕊开了。", "The red camellia bloomed.", "en"),
    ("topic_title", "椿姐配队攻略\n\n共鸣者椿姐和今汐一起出发，椿姐很强。", "Camellya team guide\n\nResonator Camellya set out with Jinhsi; Camellya is strong.", "en"),
    ("speaker_labels", "椿姐：你好。\n今汐：你好。", "Camellya: Hello.\nJinhsi: Hello.", "en"),
    ("build_tokens", "0+1 椿姐 配今汐，椿姐和声骸。", "S0R1 Camellya with Jinhsi, Camellya and an Echo.", "en"),
    ("name_and_compound", "椿加入队伍。红椿蕊开了，今汐、椿姐也在。", "Camellya joined the team. The red camellia bloomed; Jinhsi and Camellya are here too.", "en"),
    ("mismatch", "今汐、椿姐、守岸人一起出发。", "Jinhsi, Changli and the Shorekeeper set out.", "en"),
    ("repeat_shortage", "今汐和今汐、椿姐一起出发。", "Jinhsi set out with Camellya.", "en"),
    ("no_target_region", "今汐出发。椿姐也在。\n\n守岸人、椿姐来了。", "Jinhsi set out.", "en"),
    ("en_source", "Camellya and Jinhsi met an Echo.", "椿和今汐遇到了声骸。", "zh"),
    ("page_overflow", "今汐，" * 30 + "守岸人、椿姐、今汐一起出发。" + "今汐、椿姐。" * 4, "Jinhsi, " * 30 + "The Shorekeeper, Camellya and Jinhsi set out. " + "Jinhsi, Camellya. " * 4, "en"),
)
FEATURE_HEADERS: tuple[str | None, ...] = (None, "dense-128", "reason-v1", "dense-128,reason-v1")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _normalized(data: bytes) -> bytes:
    return data.replace(MATCHER_REVISION.encode("ascii"), MATCHER_PLACEHOLDER.encode("ascii"))


def _report_bytes(report) -> bytes:
    return _normalized(json.dumps(dataclasses.asdict(report), ensure_ascii=False, sort_keys=True).encode("utf-8"))


def _projection_bytes(body: dict[str, object]) -> bytes:
    return _normalized(json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))


def _ambiguous_mention_id(source: str) -> str:
    start = source.index("椿姐")
    return f"{start}:{start + 1}:椿"


def _response_entry(response) -> dict[str, object]:
    content = response.content
    request_id = response.headers.get("X-Request-Id")
    if request_id:
        content = content.replace(request_id.encode("utf-8"), REQUEST_ID.encode("utf-8"))
    return {"status": response.status_code, "features": response.headers.get("X-WuwaTerm-Review-Features"), "sha256": _sha(_normalized(content))}


def _post_review(app, token: str, payload: dict[str, object], headers: dict[str, str] | None = None):
    return run(call(app, "POST", "/v1/reviews", json=payload, headers={**bearer(token), **(headers or {})}))


def _review_snapshot(tmp_path: Path, sample_db: Path) -> dict[str, object]:
    service = TermService(sample_db)
    out: dict[str, object] = {}

    for name, source, target, direction in REVIEW_CASES:
        v1 = review_pair(service, source, target, direction, review_version="review-v1")
        v2 = review_pair(service, source, target, direction, review_version="review-v2")
        entry: dict[str, object] = {"v1_report": _sha(_report_bytes(v1)), "v2_report": _sha(_report_bytes(v2)), "v2_findings": len(v2.findings)}
        for max_findings in (32, 128):
            for include_reason in (False, True):
                body = project_review_report(v2, REQUEST_ID, max_findings=max_findings, include_reason=include_reason)
                entry[f"v2_projection_{max_findings}_{'reason' if include_reason else 'plain'}"] = _sha(_projection_bytes(body))
        out[name] = entry

    source, target = "今汐、椿姐、守岸人一起出发。", "Jinhsi, Camellya and the Shorekeeper set out."
    base = review_pair(service, source, target, "en", review_version="review-v2")
    jinhsi = next(f for f in base.findings if f.source_span.text == "今汐")
    resolution = {"mention_id": jinhsi.id, "choice": "official_pair", "candidate_id": jinhsi.candidates[0].candidate_id}
    out["resolved_official_pair"] = _sha(
        _report_bytes(review_pair(service, source, target, "en", (resolution,), review_version="review-v2", resolution_context=resolution_context_for(base)))
    )
    out["aligned"] = _sha(
        _report_bytes(
            review_pair(
                service, source, target, "en", review_version="review-v2",
                alignments=[{"source": {"start": 0, "end": len(source), "text": source}, "target": {"start": 0, "end": len(target), "text": target}}],
            )
        )
    )

    app, store = build_client_app(tmp_path, sample_db, max_body_bytes=64 * 1024)
    _, token = issue_device(store, "snapshot reviewer")
    http: dict[str, object] = {}
    for name, source, target, direction in REVIEW_CASES:
        for basis in (False, True):
            for features in FEATURE_HEADERS:
                headers = {}
                if basis:
                    headers["X-WuwaTerm-Matcher-Basis"] = "1"
                if features is not None:
                    headers["X-WuwaTerm-Review-Features"] = features
                resp = _post_review(app, token, {"review_version": "review-v2", "source": source, "target": target, "direction": direction}, headers)
                http[f"{name}|basis={int(basis)}|features={features or '-'}"] = _response_entry(resp)
        http[f"{name}|review-v1"] = _response_entry(_post_review(app, token, {"review_version": "review-v1", "source": source, "target": target, "direction": direction}))

    source, target = "今汐、椿姐、守岸人一起出发。", "Jinhsi, Camellya and the Shorekeeper set out."
    base = review_pair(service, source, target, "en", review_version="review-v2")
    stray = _post_review(
        app, token,
        {
            "review_version": "review-v2", "source": source, "target": target, "direction": "en",
            "resolutions": [{"mention_id": _ambiguous_mention_id(source), "choice": "not_a_term"}],
            "resolution_context": resolution_context_for(base),
        },
        {"X-WuwaTerm-Matcher-Basis": "1", "X-WuwaTerm-Review-Features": "dense-128,reason-v1"},
    )
    http["stray_ambiguous_resolution"] = _response_entry(stray)
    out["http"] = http
    return out


def test_review_without_the_feature_matches_the_frozen_main_snapshot(tmp_path, sample_db):
    snapshot = _review_snapshot(tmp_path, sample_db)
    assert snapshot.keys() == MAIN_REVIEW_SNAPSHOT.keys()
    for key in sorted(snapshot):
        if key != "http":
            assert snapshot[key] == MAIN_REVIEW_SNAPSHOT[key], key
    http, frozen = snapshot["http"], MAIN_REVIEW_SNAPSHOT["http"]
    assert isinstance(http, dict) and isinstance(frozen, dict) and http.keys() == frozen.keys()
    for key in sorted(http):
        assert http[key] == frozen[key], key


def _case(name: str) -> tuple[str, str, str]:
    for case_name, source, target, direction in REVIEW_CASES:
        if case_name == name:
            return source, target, direction
    raise KeyError(name)


def _v2(service, source, target, direction="en", resolutions=(), **kwargs):
    return review_pair(service, source, target, direction, resolutions, review_version="review-v2", **kwargs)


def _ambiguous(report) -> list[ReviewFinding]:
    return [f for f in report.findings if f.reason == REASON_AMBIGUOUS_MENTION]


def test_v10_resolution_context_is_stale(sample_db):
    assert MATCHER_REVISION != MATCHER_V10
    service = TermService(sample_db)
    source, target, direction = _case("enumeration")
    base = _v2(service, source, target, direction)
    jinhsi = next(f for f in base.findings if f.source_span.text == "今汐")
    resolution = {"mention_id": jinhsi.id, "choice": "official_pair", "candidate_id": jinhsi.candidates[0].candidate_id}
    with pytest.raises(ReviewRequestError, match="resolution_context is stale"):
        _v2(service, source, target, direction, (resolution,), resolution_context=resolution_context_for(base, matcher_revision=MATCHER_V10))


def test_supported_ambiguous_name_and_invariants(sample_db):
    service = TermService(sample_db)
    source, target, direction = _case("enumeration")
    off = _v2(service, source, target, direction)
    on = _v2(service, source, target, direction, ambiguous_mentions=True)
    assert [f.source_span.text for f in off.findings] == ["今汐", "守岸人"]
    assert on.findings[: len(off.findings)] == off.findings
    [finding] = _ambiguous(on)
    assert on.findings[-1] is finding and finding.id == f"{source.index('椿姐')}:{source.index('椿姐') + 1}:椿"
    assert finding.verdict == VERDICT_NOT_EVALUATED and finding.rule_id == RULE_TERM_PAIR and finding.target_span is None
    assert [(c.zh, c.en, c.category) for c in finding.candidates] == [("椿", "Camellya", "resonator")]
    assert finding.candidates[0].candidate_id is not None
    assert on.coverage.evaluated == off.coverage.evaluated == 2 and on.coverage.not_evaluated == off.coverage.not_evaluated + 1

    seen = 0
    for name, s, t, d in REVIEW_CASES:
        r_off = _v2(service, s, t, d)
        r_on = _v2(service, s, t, d, ambiguous_mentions=True)
        extra = _ambiguous(r_on)
        seen += len(extra)
        assert r_on.findings == r_off.findings + tuple(extra), name
        assert all(f.verdict == VERDICT_NOT_EVALUATED and f.target_span is None for f in extra), name
        assert r_on.coverage.evaluated == r_off.coverage.evaluated and r_on.coverage.not_evaluated == r_off.coverage.not_evaluated + len(extra), name
        assert r_on.matcher_revision == r_off.matcher_revision == MATCHER_REVISION, name
    assert seen == 16


@pytest.mark.parametrize(("name", "unreported"), (("compound_alone", "红椿蕊"), ("topic_title", "椿姐配队攻略"), ("no_target_region", "今汐出发。椿姐也在。")))
def test_ambiguous_name_below_the_threshold_is_not_reported(sample_db, name, unreported):
    source, target, direction = _case(name)
    on = _v2(TermService(sample_db), source, target, direction, ambiguous_mentions=True)
    lo = source.index(unreported)
    assert not any(lo <= f.source_span.start < lo + len(unreported) for f in _ambiguous(on))


@pytest.mark.parametrize(("name", "choice", "verdict", "reason"), (("enumeration", "official_pair", VERDICT_VERIFIED, None), ("mismatch", "official_pair", VERDICT_CONFLICT, None), ("enumeration", "not_a_term", VERDICT_NOT_EVALUATED, "not_a_term")))
def test_only_a_resolution_judges_an_ambiguous_name(sample_db, name, choice, verdict, reason):
    service = TermService(sample_db)
    source, target, direction = _case(name)
    base = _v2(service, source, target, direction, ambiguous_mentions=True)
    [finding] = _ambiguous(base)
    resolution: dict[str, object] = {"mention_id": finding.id, "choice": choice}
    if choice == "official_pair":
        resolution["candidate_id"] = finding.candidates[0].candidate_id
    report = _v2(service, source, target, direction, (resolution,), resolution_context=resolution_context_for(base), ambiguous_mentions=True)
    [judged] = [f for f in report.findings if f.id == finding.id]
    assert (judged.verdict, judged.reason) == (verdict, reason) and _ambiguous(report) == []
    assert [f.source_span.start for f in report.findings] == sorted(f.source_span.start for f in report.findings)


def test_ambiguous_resolution_rejections_and_v1_guard(sample_db):
    service = TermService(sample_db)
    s_enum, t_enum, d_enum = _case("enumeration")
    b_enum = _v2(service, s_enum, t_enum, d_enum)
    with pytest.raises(ReviewRequestError, match="does not match a finding"):
        _v2(service, s_enum, t_enum, d_enum, ({"mention_id": _ambiguous_mention_id(s_enum), "choice": "not_a_term"},), resolution_context=resolution_context_for(b_enum))

    s_comp, t_comp, d_comp = _case("compound_alone")
    b_comp = _v2(service, s_comp, t_comp, d_comp, ambiguous_mentions=True)
    with pytest.raises(ReviewRequestError, match="does not match a finding"):
        _v2(service, s_comp, t_comp, d_comp, ({"mention_id": f"{s_comp.index('椿')}:{s_comp.index('椿') + 1}:椿", "choice": "not_a_term"},), resolution_context=resolution_context_for(b_comp), ambiguous_mentions=True)

    with pytest.raises(ReviewRequestError, match="review-v1 does not accept"):
        review_pair(service, "今汐、椿姐。", "Jinhsi, Camellya.", "en", ambiguous_mentions=True)


def _synthetic_finding(index: int, verdict: str, reason: str | None, *, sources: int = 1, pad: int = 0):
    start = index * 2
    candidate = ReviewCandidate(
        zh="今汐", en="Jinhsi", category="resonator",
        sources=tuple(ReviewSource(source_file=f"RoleInfo.json/{'N' * pad}{n}", source_id=f"Role_{index}_{n}") for n in range(sources)),
        candidate_id="ab" * 32,
    )
    return ReviewFinding(id=f"{start}:{start + 1}:x{index}", verdict=verdict, rule_id=RULE_TERM_PAIR, source_span=ReviewSpan(start=start, end=start + 1, text="x"), target_span=None, candidates=(candidate,), reason=reason)


def _synthetic_report(findings) -> ReviewReport:
    evaluated = sum(1 for f in findings if f.verdict != VERDICT_NOT_EVALUATED)
    return ReviewReport(
        source_revision="0" * 64, target_revision="1" * 64, rule_version="review-v2", matcher_revision=MATCHER_REVISION,
        dictionary=ReviewDictionary(schema_version="2", source_commit="fixture", term_count=1, revision="2" * 64),
        coverage=ReviewCoverage(evaluated=evaluated, not_evaluated=1 + len(findings) - evaluated, rules=("review.term_pair", "review.sentence_meaning")),
        findings=tuple(findings),
    )


def test_projection_ordering_and_truncation():
    verdicts = (VERDICT_VERIFIED, VERDICT_CONFLICT, VERDICT_NEEDS_REVIEW)
    amb5 = [_synthetic_finding(i, VERDICT_NOT_EVALUATED, REASON_AMBIGUOUS_MENTION) for i in range(5)]
    judged128 = [_synthetic_finding(5 + i, verdicts[i % 3], None) for i in range(128)]
    body128 = project_review_report(_synthetic_report([*amb5, *judged128]), REQUEST_ID, max_findings=128, include_reason=True)
    assert len(_projection_bytes(body128)) <= REVIEW_MAX_JSON_BYTES and len(body128["findings"]) == 128
    assert [item["id"] for item in body128["findings"]] == [f.id for f in judged128]
    assert all("reason" not in item for item in body128["findings"]) and body128["truncated"] is True
    assert body128["coverage"] == {"evaluated": 128, "not_evaluated": 6, "rules": ["review.term_pair", "review.sentence_meaning"]}

    ordered = [
        _synthetic_finding(0, VERDICT_NOT_EVALUATED, REASON_AMBIGUOUS_MENTION),
        _synthetic_finding(1, VERDICT_NOT_EVALUATED, "ambiguous_repeat"),
        _synthetic_finding(2, VERDICT_VERIFIED, None),
        _synthetic_finding(3, VERDICT_NOT_EVALUATED, REASON_AMBIGUOUS_MENTION),
        _synthetic_finding(4, VERDICT_NOT_EVALUATED, "no_target_region"),
    ]
    b_ord = project_review_report(_synthetic_report(ordered), REQUEST_ID, include_reason=True)
    assert [item.get("reason") for item in b_ord["findings"]] == ["ambiguous_repeat", None, "no_target_region", REASON_AMBIGUOUS_MENTION, REASON_AMBIGUOUS_MENTION]
    assert b_ord["truncated"] is False

    judged20 = [_synthetic_finding(10 + i, VERDICT_VERIFIED, None, sources=8, pad=200) for i in range(20)]
    amb10 = [_synthetic_finding(i, VERDICT_NOT_EVALUATED, REASON_AMBIGUOUS_MENTION, sources=8, pad=200) for i in range(10)]
    b_ceil = project_review_report(_synthetic_report([*amb10, *judged20]), REQUEST_ID, max_findings=128, include_reason=True)
    assert len(_projection_bytes(b_ceil)) <= REVIEW_MAX_JSON_BYTES and len(b_ceil["findings"]) < 30 and b_ceil["truncated"] is True
    assert [item["id"] for item in b_ceil["findings"][:20]] == [f.id for f in judged20]


def test_byte_budget_trims_evidence_before_losing_the_only_finding():
    finding = _synthetic_finding(
        0, VERDICT_CONFLICT, None, sources=2, pad=REVIEW_MAX_JSON_BYTES // 2
    )
    later = _synthetic_finding(1, VERDICT_VERIFIED, None)
    for findings in ([finding], [finding, later]):
        body = project_review_report(_synthetic_report(findings), REQUEST_ID)
        (kept,) = body["findings"]
        assert body["truncated"] is (len(findings) == 2)
        assert kept["id"] == finding.id and kept["candidates_truncated"] is True
        assert len(kept["candidates"][0]["sources"]) == 1
        assert len(_projection_bytes(body)) <= REVIEW_MAX_JSON_BYTES


def _http_review(app, token, source, target, *, features, direction="en", extra=None):
    headers = {"X-WuwaTerm-Matcher-Basis": "1"}
    if features is not None:
        headers["X-WuwaTerm-Review-Features"] = features
    return _post_review(app, token, {"review_version": "review-v2", "source": source, "target": target, "direction": direction, **(extra or {})}, headers)


@pytest.mark.parametrize("features", ("ambiguous-mention-v1", "dense-128,ambiguous-mention-v1"))
def test_http_ambiguous_mention_requires_reason_v1(tmp_path, sample_db, features):
    app, store = build_client_app(tmp_path, sample_db)
    _, token = issue_device(store, "owner desktop")
    source, target, _ = _case("enumeration")
    response = _http_review(app, token, source, target, features=features)
    assert response.status_code == 400 and response.json()["error"]["code"] == "invalid_request"
    assert "X-WuwaTerm-Review-Features" not in response.headers


def test_http_ambiguous_mention_on_review_v1_full_page_and_resolution(tmp_path, sample_db):
    app, store = build_client_app(tmp_path, sample_db, max_body_bytes=64 * 1024)
    _, token = issue_device(store, "owner desktop")
    r_v1 = _post_review(app, token, {"review_version": "review-v1", "source": "今汐。", "target": "Jinhsi.", "direction": "en"}, {"X-WuwaTerm-Review-Features": "ambiguous-mention-v1,reason-v1"})
    assert r_v1.status_code == 400

    source, target, _ = _case("page_overflow")
    without = _http_review(app, token, source, target, features="reason-v1")
    page = _http_review(app, token, source, target, features="ambiguous-mention-v1,reason-v1")
    assert page.status_code == 200 and page.headers["X-WuwaTerm-Review-Features"] == "ambiguous-mention-v1,reason-v1"
    body = page.json()
    assert [item["id"] for item in body["findings"]] == [item["id"] for item in without.json()["findings"]]
    assert body["truncated"] is True and body["coverage"]["evaluated"] == without.json()["coverage"]["evaluated"] == 36
    assert body["coverage"]["not_evaluated"] == without.json()["coverage"]["not_evaluated"] + 5

    dense = _http_review(app, token, source, target, features="dense-128,reason-v1,ambiguous-mention-v1")
    assert dense.status_code == 200 and dense.headers["X-WuwaTerm-Review-Features"] == "ambiguous-mention-v1,dense-128,reason-v1"
    findings = dense.json()["findings"]
    assert len(findings) == 41 and [i.get("reason") for i in findings[36:]] == [REASON_AMBIGUOUS_MENTION] * 5
    assert all(i.get("reason") != REASON_AMBIGUOUS_MENTION for i in findings[:36]) and all(i["verdict"] == "not_evaluated" for i in findings[36:])
    assert dense.json()["truncated"] is False

    s_mis, t_mis, _ = _case("mismatch")
    features = "ambiguous-mention-v1,reason-v1"
    first = _http_review(app, token, s_mis, t_mis, features=features).json()
    [finding] = [f for f in first["findings"] if f.get("reason") == REASON_AMBIGUOUS_MENTION]
    resolved = _http_review(
        app, token, s_mis, t_mis, features=features,
        extra={
            "resolutions": [{"mention_id": finding["id"], "choice": "official_pair", "candidate_id": finding["candidates"][0]["candidate_id"]}],
            "resolution_context": {"source_revision": first["source_revision"], "rule_version": "review-v2", "dictionary_revision": first["dictionary"]["revision"], "matcher_revision": first["matcher_revision"]},
        },
    )
    assert resolved.status_code == 200
    [judged] = [f for f in resolved.json()["findings"] if f["id"] == finding["id"]]
    assert judged["verdict"] == "confirmed_conflict" and "reason" not in judged


def test_capabilities_always_list_ambiguous_mention(tmp_path, sample_db, monkeypatch):
    clear_llm_env(monkeypatch)
    expected = [
        REVIEW_FEATURE_AMBIGUOUS_MENTION,
        "dictionary-fallback-v1",
        "dictionary-identity-v1",
        "document-translation-v1",
        "knowledge-inspect-v1",
        "official-term-collisions-v1",
        "prompt-references-v1",
        "structure-check-v1",
        "targeted-repair-v1",
        "targeted-review-v1",
    ]
    assert list(service_capabilities()) == expected
    app, store = build_client_app(tmp_path, sample_db)
    _, token = issue_device(store, "owner desktop")
    response = run(call(app, "GET", "/v1/capabilities", headers=bearer(token)))
    assert response.status_code == 200 and response.json()["capabilities"] == expected


# fmt: off
# Frozen on main with terms-database schema 2, then re-recorded for schema 3
# (localized JA/KO surfaces). Every entry that embeds the review dictionary
# changed only in the dictionary's `schema_version` string: rebuilding the same
# snapshot with `schema_version` forced back to "2" reproduces the previous
# values byte for byte, so no matching, ordering or revision behavior moved.
MAIN_REVIEW_SNAPSHOT: dict[str, object] = {
    'aligned': 'b148a7f87e0a5787807ca3e638186bd13eb303b57850095ec21e0ef5d8a7fc32',
    'build_tokens': {'v1_report': '49269ebc34b0b7bc5a3591ee857d95be2c6731704821f9efd50311d3ae9fe025', 'v2_findings': 2, 'v2_projection_128_plain': '8859331f5f259330365b2cb05f884228d6bd5af88b2b22e0276f39a842819d6e', 'v2_projection_128_reason': '8859331f5f259330365b2cb05f884228d6bd5af88b2b22e0276f39a842819d6e', 'v2_projection_32_plain': '8859331f5f259330365b2cb05f884228d6bd5af88b2b22e0276f39a842819d6e', 'v2_projection_32_reason': '8859331f5f259330365b2cb05f884228d6bd5af88b2b22e0276f39a842819d6e', 'v2_report': 'e0c92b8bb4eb00e0bb7a2f93ce55e4231d04c5608a304a37323cc905a6371da0'},
    'compound_alone': {'v1_report': '6848feeb08712dbe8c68d6a20b97c39b5bbe65170746ad4b5618a88fad1aff56', 'v2_findings': 0, 'v2_projection_128_plain': '49efbff9223410d563f92705b315958656f7d751ccbf0d92fb236cc994a0c347', 'v2_projection_128_reason': '49efbff9223410d563f92705b315958656f7d751ccbf0d92fb236cc994a0c347', 'v2_projection_32_plain': '49efbff9223410d563f92705b315958656f7d751ccbf0d92fb236cc994a0c347', 'v2_projection_32_reason': '49efbff9223410d563f92705b315958656f7d751ccbf0d92fb236cc994a0c347', 'v2_report': '9853a4eea6ba58f450f1d998916b04240fceedd58d04746ffb9178aa7aac9458'},
    'en_source': {'v1_report': 'b6dabe84e54eef2f8d658933b4404093e879ac4457d17de945899aca17e4a783', 'v2_findings': 3, 'v2_projection_128_plain': 'd9d94a6ec6232d3a9d953d6f98263023456deb84c4c33d130789d0f09e9e62ec', 'v2_projection_128_reason': 'd9d94a6ec6232d3a9d953d6f98263023456deb84c4c33d130789d0f09e9e62ec', 'v2_projection_32_plain': 'd9d94a6ec6232d3a9d953d6f98263023456deb84c4c33d130789d0f09e9e62ec', 'v2_projection_32_reason': 'd9d94a6ec6232d3a9d953d6f98263023456deb84c4c33d130789d0f09e9e62ec', 'v2_report': '78f50359767bc73bf0e94cadd06a1c3641704f51dfeb454424377c821b0a4bd1'},
    'enumeration': {'v1_report': '784de2524bc95adcb2434481ff71dd5e59dd10bfaebb46694d0f10d07f4e5672', 'v2_findings': 2, 'v2_projection_128_plain': '7dfa513cef6e7b557ee09cf6200c313e10e8d944c697b8706f6c5c2368ba8dd9', 'v2_projection_128_reason': '7dfa513cef6e7b557ee09cf6200c313e10e8d944c697b8706f6c5c2368ba8dd9', 'v2_projection_32_plain': '7dfa513cef6e7b557ee09cf6200c313e10e8d944c697b8706f6c5c2368ba8dd9', 'v2_projection_32_reason': '7dfa513cef6e7b557ee09cf6200c313e10e8d944c697b8706f6c5c2368ba8dd9', 'v2_report': 'b148a7f87e0a5787807ca3e638186bd13eb303b57850095ec21e0ef5d8a7fc32'},
    'http': {'build_tokens|basis=0|features=-': {'features': None, 'sha256': 'ebf5ed44c8f09d2e18d462c449cc2d6ce9c7d8219cef4207ecb8724acff84d84', 'status': 200}, 'build_tokens|basis=0|features=dense-128': {'features': 'dense-128', 'sha256': 'ebf5ed44c8f09d2e18d462c449cc2d6ce9c7d8219cef4207ecb8724acff84d84', 'status': 200}, 'build_tokens|basis=0|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': 'ebf5ed44c8f09d2e18d462c449cc2d6ce9c7d8219cef4207ecb8724acff84d84', 'status': 200}, 'build_tokens|basis=0|features=reason-v1': {'features': 'reason-v1', 'sha256': 'ebf5ed44c8f09d2e18d462c449cc2d6ce9c7d8219cef4207ecb8724acff84d84', 'status': 200}, 'build_tokens|basis=1|features=-': {'features': None, 'sha256': '8859331f5f259330365b2cb05f884228d6bd5af88b2b22e0276f39a842819d6e', 'status': 200}, 'build_tokens|basis=1|features=dense-128': {'features': 'dense-128', 'sha256': '8859331f5f259330365b2cb05f884228d6bd5af88b2b22e0276f39a842819d6e', 'status': 200}, 'build_tokens|basis=1|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': '8859331f5f259330365b2cb05f884228d6bd5af88b2b22e0276f39a842819d6e', 'status': 200}, 'build_tokens|basis=1|features=reason-v1': {'features': 'reason-v1', 'sha256': '8859331f5f259330365b2cb05f884228d6bd5af88b2b22e0276f39a842819d6e', 'status': 200}, 'build_tokens|review-v1': {'features': None, 'sha256': '589f9525cf69459c119f9e41323a671b1f8fc3b5ae02d12c9cacf0e00e687736', 'status': 200}, 'compound_alone|basis=0|features=-': {'features': None, 'sha256': '3bbceaab0711f77d6ee6b02cc4e7a17522dd6710758430d8bc4f61181e71a5f7', 'status': 200}, 'compound_alone|basis=0|features=dense-128': {'features': 'dense-128', 'sha256': '3bbceaab0711f77d6ee6b02cc4e7a17522dd6710758430d8bc4f61181e71a5f7', 'status': 200}, 'compound_alone|basis=0|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': '3bbceaab0711f77d6ee6b02cc4e7a17522dd6710758430d8bc4f61181e71a5f7', 'status': 200}, 'compound_alone|basis=0|features=reason-v1': {'features': 'reason-v1', 'sha256': '3bbceaab0711f77d6ee6b02cc4e7a17522dd6710758430d8bc4f61181e71a5f7', 'status': 200}, 'compound_alone|basis=1|features=-': {'features': None, 'sha256': '49efbff9223410d563f92705b315958656f7d751ccbf0d92fb236cc994a0c347', 'status': 200}, 'compound_alone|basis=1|features=dense-128': {'features': 'dense-128', 'sha256': '49efbff9223410d563f92705b315958656f7d751ccbf0d92fb236cc994a0c347', 'status': 200}, 'compound_alone|basis=1|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': '49efbff9223410d563f92705b315958656f7d751ccbf0d92fb236cc994a0c347', 'status': 200}, 'compound_alone|basis=1|features=reason-v1': {'features': 'reason-v1', 'sha256': '49efbff9223410d563f92705b315958656f7d751ccbf0d92fb236cc994a0c347', 'status': 200}, 'compound_alone|review-v1': {'features': None, 'sha256': 'b7b12054a187b9bff7f0bbba1eec68674079811a009850aa9b126e45cc67b884', 'status': 200}, 'en_source|basis=0|features=-': {'features': None, 'sha256': '0660c01797127d2c13cf24a67df6d5e85a0f53241db59a92feb6950efc9848b6', 'status': 200}, 'en_source|basis=0|features=dense-128': {'features': 'dense-128', 'sha256': '0660c01797127d2c13cf24a67df6d5e85a0f53241db59a92feb6950efc9848b6', 'status': 200}, 'en_source|basis=0|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': '0660c01797127d2c13cf24a67df6d5e85a0f53241db59a92feb6950efc9848b6', 'status': 200}, 'en_source|basis=0|features=reason-v1': {'features': 'reason-v1', 'sha256': '0660c01797127d2c13cf24a67df6d5e85a0f53241db59a92feb6950efc9848b6', 'status': 200}, 'en_source|basis=1|features=-': {'features': None, 'sha256': 'd9d94a6ec6232d3a9d953d6f98263023456deb84c4c33d130789d0f09e9e62ec', 'status': 200}, 'en_source|basis=1|features=dense-128': {'features': 'dense-128', 'sha256': 'd9d94a6ec6232d3a9d953d6f98263023456deb84c4c33d130789d0f09e9e62ec', 'status': 200}, 'en_source|basis=1|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': 'd9d94a6ec6232d3a9d953d6f98263023456deb84c4c33d130789d0f09e9e62ec', 'status': 200}, 'en_source|basis=1|features=reason-v1': {'features': 'reason-v1', 'sha256': 'd9d94a6ec6232d3a9d953d6f98263023456deb84c4c33d130789d0f09e9e62ec', 'status': 200}, 'en_source|review-v1': {'features': None, 'sha256': 'dd6d340e601da55ecb968f257bb004f5e53df24efb5416cc4b47778272830bdc', 'status': 200}, 'enumeration|basis=0|features=-': {'features': None, 'sha256': 'fca3c09137767e09a03005d91c059ae3601ec9fbead09a3b6a2fb80a4fec69a4', 'status': 200}, 'enumeration|basis=0|features=dense-128': {'features': 'dense-128', 'sha256': 'fca3c09137767e09a03005d91c059ae3601ec9fbead09a3b6a2fb80a4fec69a4', 'status': 200}, 'enumeration|basis=0|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': 'fca3c09137767e09a03005d91c059ae3601ec9fbead09a3b6a2fb80a4fec69a4', 'status': 200}, 'enumeration|basis=0|features=reason-v1': {'features': 'reason-v1', 'sha256': 'fca3c09137767e09a03005d91c059ae3601ec9fbead09a3b6a2fb80a4fec69a4', 'status': 200}, 'enumeration|basis=1|features=-': {'features': None, 'sha256': '7dfa513cef6e7b557ee09cf6200c313e10e8d944c697b8706f6c5c2368ba8dd9', 'status': 200}, 'enumeration|basis=1|features=dense-128': {'features': 'dense-128', 'sha256': '7dfa513cef6e7b557ee09cf6200c313e10e8d944c697b8706f6c5c2368ba8dd9', 'status': 200}, 'enumeration|basis=1|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': '7dfa513cef6e7b557ee09cf6200c313e10e8d944c697b8706f6c5c2368ba8dd9', 'status': 200}, 'enumeration|basis=1|features=reason-v1': {'features': 'reason-v1', 'sha256': '7dfa513cef6e7b557ee09cf6200c313e10e8d944c697b8706f6c5c2368ba8dd9', 'status': 200}, 'enumeration|review-v1': {'features': None, 'sha256': 'b468b6926f5c54acce219c2b770a4685d7caba6473d046f3f5376785ef25b3c0', 'status': 200}, 'mismatch|basis=0|features=-': {'features': None, 'sha256': '759a5657e5fb34096309f8fd94ece0edc42ff8f94446c89c9b566e5082980952', 'status': 200}, 'mismatch|basis=0|features=dense-128': {'features': 'dense-128', 'sha256': '759a5657e5fb34096309f8fd94ece0edc42ff8f94446c89c9b566e5082980952', 'status': 200}, 'mismatch|basis=0|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': '759a5657e5fb34096309f8fd94ece0edc42ff8f94446c89c9b566e5082980952', 'status': 200}, 'mismatch|basis=0|features=reason-v1': {'features': 'reason-v1', 'sha256': '759a5657e5fb34096309f8fd94ece0edc42ff8f94446c89c9b566e5082980952', 'status': 200}, 'mismatch|basis=1|features=-': {'features': None, 'sha256': '6a1c43a2a7f802f5395ae30c6195320cf7f1ae88b610f003b45b94337e21cc84', 'status': 200}, 'mismatch|basis=1|features=dense-128': {'features': 'dense-128', 'sha256': '6a1c43a2a7f802f5395ae30c6195320cf7f1ae88b610f003b45b94337e21cc84', 'status': 200}, 'mismatch|basis=1|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': '6a1c43a2a7f802f5395ae30c6195320cf7f1ae88b610f003b45b94337e21cc84', 'status': 200}, 'mismatch|basis=1|features=reason-v1': {'features': 'reason-v1', 'sha256': '6a1c43a2a7f802f5395ae30c6195320cf7f1ae88b610f003b45b94337e21cc84', 'status': 200}, 'mismatch|review-v1': {'features': None, 'sha256': 'fc19513bcbd5d8783b842aeb5072eea3b9017e4951c7d2fb050421af2af61590', 'status': 200}, 'name_and_compound|basis=0|features=-': {'features': None, 'sha256': 'baad4e2aff33b9fe45b75ef94d52e1506438d21ee68ad4a702bb7adc1161c4ee', 'status': 200}, 'name_and_compound|basis=0|features=dense-128': {'features': 'dense-128', 'sha256': 'baad4e2aff33b9fe45b75ef94d52e1506438d21ee68ad4a702bb7adc1161c4ee', 'status': 200}, 'name_and_compound|basis=0|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': 'baad4e2aff33b9fe45b75ef94d52e1506438d21ee68ad4a702bb7adc1161c4ee', 'status': 200}, 'name_and_compound|basis=0|features=reason-v1': {'features': 'reason-v1', 'sha256': 'baad4e2aff33b9fe45b75ef94d52e1506438d21ee68ad4a702bb7adc1161c4ee', 'status': 200}, 'name_and_compound|basis=1|features=-': {'features': None, 'sha256': '087dcc92ab5b5f99029239e5f7d121b818edd7259c188219591a48b08a5a4837', 'status': 200}, 'name_and_compound|basis=1|features=dense-128': {'features': 'dense-128', 'sha256': '087dcc92ab5b5f99029239e5f7d121b818edd7259c188219591a48b08a5a4837', 'status': 200}, 'name_and_compound|basis=1|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': '087dcc92ab5b5f99029239e5f7d121b818edd7259c188219591a48b08a5a4837', 'status': 200}, 'name_and_compound|basis=1|features=reason-v1': {'features': 'reason-v1', 'sha256': '087dcc92ab5b5f99029239e5f7d121b818edd7259c188219591a48b08a5a4837', 'status': 200}, 'name_and_compound|review-v1': {'features': None, 'sha256': 'd691f58eb6fdcbd4bb2ab13b419dc03b2f0ac72cc310c70a6a042d5d783b2624', 'status': 200}, 'no_target_region|basis=0|features=-': {'features': None, 'sha256': 'b038edde14a59b82f1fe1f1b4731de9cf8b208ef81ef36b9217be1b773f21f9f', 'status': 200}, 'no_target_region|basis=0|features=dense-128': {'features': 'dense-128', 'sha256': 'b038edde14a59b82f1fe1f1b4731de9cf8b208ef81ef36b9217be1b773f21f9f', 'status': 200}, 'no_target_region|basis=0|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': 'af731e5f0f578df3e1c67c3aba0c09849fa836ba77a6c57bbde0bbb1f089d4f3', 'status': 200}, 'no_target_region|basis=0|features=reason-v1': {'features': 'reason-v1', 'sha256': 'af731e5f0f578df3e1c67c3aba0c09849fa836ba77a6c57bbde0bbb1f089d4f3', 'status': 200}, 'no_target_region|basis=1|features=-': {'features': None, 'sha256': 'c4f40a7ea1e3c36d52388e80671f3825dfdc81a12831ff2984ed38b2214d6990', 'status': 200}, 'no_target_region|basis=1|features=dense-128': {'features': 'dense-128', 'sha256': 'c4f40a7ea1e3c36d52388e80671f3825dfdc81a12831ff2984ed38b2214d6990', 'status': 200}, 'no_target_region|basis=1|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': 'c49775d1a50d6807952be810bf58371cb8f96b5a58cabe4608906d07bcff5e70', 'status': 200}, 'no_target_region|basis=1|features=reason-v1': {'features': 'reason-v1', 'sha256': 'c49775d1a50d6807952be810bf58371cb8f96b5a58cabe4608906d07bcff5e70', 'status': 200}, 'no_target_region|review-v1': {'features': None, 'sha256': '762048028a6e7584a1c98a3377c7fdb39386b78ad20471fa9da0241b9dbd0e86', 'status': 200}, 'page_overflow|basis=0|features=-': {'features': None, 'sha256': '6d564627291bfa930419f14df9454247764958d23c3a6ed8ff5cb0adc99170b9', 'status': 200}, 'page_overflow|basis=0|features=dense-128': {'features': 'dense-128', 'sha256': 'eb2fe22e0bf6129409617ed70523a51ec3df8b5c18e139a8a64b0bf975df781d', 'status': 200}, 'page_overflow|basis=0|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': 'eb2fe22e0bf6129409617ed70523a51ec3df8b5c18e139a8a64b0bf975df781d', 'status': 200}, 'page_overflow|basis=0|features=reason-v1': {'features': 'reason-v1', 'sha256': '6d564627291bfa930419f14df9454247764958d23c3a6ed8ff5cb0adc99170b9', 'status': 200}, 'page_overflow|basis=1|features=-': {'features': None, 'sha256': 'b891c9f8d4e56675812b939d9fb7d1656c09e4f4e006b9901fba27e7a3ace867', 'status': 200}, 'page_overflow|basis=1|features=dense-128': {'features': 'dense-128', 'sha256': '0ba451c695e57a19fa416c515d97702312ca7557d784374cf7da773c55ec4be6', 'status': 200}, 'page_overflow|basis=1|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': '0ba451c695e57a19fa416c515d97702312ca7557d784374cf7da773c55ec4be6', 'status': 200}, 'page_overflow|basis=1|features=reason-v1': {'features': 'reason-v1', 'sha256': 'b891c9f8d4e56675812b939d9fb7d1656c09e4f4e006b9901fba27e7a3ace867', 'status': 200}, 'page_overflow|review-v1': {'features': None, 'sha256': 'ba29672a1b40a212d2922d695970f4e1cf4409359e4f5612b85c6ca583f09fd8', 'status': 200}, 'repeat_shortage|basis=0|features=-': {'features': None, 'sha256': '8d8ce7a3160228d12edc5385c0354993acb686e0a3278f0c0fba46fba901a29f', 'status': 200}, 'repeat_shortage|basis=0|features=dense-128': {'features': 'dense-128', 'sha256': '8d8ce7a3160228d12edc5385c0354993acb686e0a3278f0c0fba46fba901a29f', 'status': 200}, 'repeat_shortage|basis=0|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': '8f5900512b8bd2a7f3b219f5a7a3969468f14fbb4950b20be0536d7e09daab2f', 'status': 200}, 'repeat_shortage|basis=0|features=reason-v1': {'features': 'reason-v1', 'sha256': '8f5900512b8bd2a7f3b219f5a7a3969468f14fbb4950b20be0536d7e09daab2f', 'status': 200}, 'repeat_shortage|basis=1|features=-': {'features': None, 'sha256': '34dd6df2cdbc3135ac39d1ddec2098c3636e285049103f2b6e75591bc5f2999a', 'status': 200}, 'repeat_shortage|basis=1|features=dense-128': {'features': 'dense-128', 'sha256': '34dd6df2cdbc3135ac39d1ddec2098c3636e285049103f2b6e75591bc5f2999a', 'status': 200}, 'repeat_shortage|basis=1|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': '7be7047cda2a2273f5f45c8fea84808534584c5026dc033738dda02487b0b418', 'status': 200}, 'repeat_shortage|basis=1|features=reason-v1': {'features': 'reason-v1', 'sha256': '7be7047cda2a2273f5f45c8fea84808534584c5026dc033738dda02487b0b418', 'status': 200}, 'repeat_shortage|review-v1': {'features': None, 'sha256': 'e9082e0dc2d3c8592bce64bbc7a1c5f4ee49914509db59a2ff637989c90e2971', 'status': 200}, 'speaker_labels|basis=0|features=-': {'features': None, 'sha256': 'e96c2c74c78ddf97e699d11b658c41f4c84cf4fc7106578c34bc1bc0d329306d', 'status': 200}, 'speaker_labels|basis=0|features=dense-128': {'features': 'dense-128', 'sha256': 'e96c2c74c78ddf97e699d11b658c41f4c84cf4fc7106578c34bc1bc0d329306d', 'status': 200}, 'speaker_labels|basis=0|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': 'e96c2c74c78ddf97e699d11b658c41f4c84cf4fc7106578c34bc1bc0d329306d', 'status': 200}, 'speaker_labels|basis=0|features=reason-v1': {'features': 'reason-v1', 'sha256': 'e96c2c74c78ddf97e699d11b658c41f4c84cf4fc7106578c34bc1bc0d329306d', 'status': 200}, 'speaker_labels|basis=1|features=-': {'features': None, 'sha256': '252050651b92e21b88444766daecd6de234a1d5f472f7327d18bba678ad8c36e', 'status': 200}, 'speaker_labels|basis=1|features=dense-128': {'features': 'dense-128', 'sha256': '252050651b92e21b88444766daecd6de234a1d5f472f7327d18bba678ad8c36e', 'status': 200}, 'speaker_labels|basis=1|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': '252050651b92e21b88444766daecd6de234a1d5f472f7327d18bba678ad8c36e', 'status': 200}, 'speaker_labels|basis=1|features=reason-v1': {'features': 'reason-v1', 'sha256': '252050651b92e21b88444766daecd6de234a1d5f472f7327d18bba678ad8c36e', 'status': 200}, 'speaker_labels|review-v1': {'features': None, 'sha256': '7562e5df94a986c38d3e1e32cd31b4780947bf9ad7a9a53a096b4c5de736fe83', 'status': 200}, 'stray_ambiguous_resolution': {'features': None, 'sha256': '46986250912bfa978fe270252b704f85122d2713eb4c7452e1520fbb38c4dd23', 'status': 400}, 'topic_title|basis=0|features=-': {'features': None, 'sha256': '37a0f9148687a7ef6024c4860a2a6685c7349dc699c469c8de4daea5f8b89f0d', 'status': 200}, 'topic_title|basis=0|features=dense-128': {'features': 'dense-128', 'sha256': '37a0f9148687a7ef6024c4860a2a6685c7349dc699c469c8de4daea5f8b89f0d', 'status': 200}, 'topic_title|basis=0|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': '37a0f9148687a7ef6024c4860a2a6685c7349dc699c469c8de4daea5f8b89f0d', 'status': 200}, 'topic_title|basis=0|features=reason-v1': {'features': 'reason-v1', 'sha256': '37a0f9148687a7ef6024c4860a2a6685c7349dc699c469c8de4daea5f8b89f0d', 'status': 200}, 'topic_title|basis=1|features=-': {'features': None, 'sha256': '44a0a0acdb85925612d3ab1fc173aa50ba229d3da81812811f0f6a734ce55b01', 'status': 200}, 'topic_title|basis=1|features=dense-128': {'features': 'dense-128', 'sha256': '44a0a0acdb85925612d3ab1fc173aa50ba229d3da81812811f0f6a734ce55b01', 'status': 200}, 'topic_title|basis=1|features=dense-128,reason-v1': {'features': 'dense-128,reason-v1', 'sha256': '44a0a0acdb85925612d3ab1fc173aa50ba229d3da81812811f0f6a734ce55b01', 'status': 200}, 'topic_title|basis=1|features=reason-v1': {'features': 'reason-v1', 'sha256': '44a0a0acdb85925612d3ab1fc173aa50ba229d3da81812811f0f6a734ce55b01', 'status': 200}, 'topic_title|review-v1': {'features': None, 'sha256': '8b95e8958b0647b90b423dd9411eec0b7341f952249f7f1ffec0baff22db521e', 'status': 200}},
    'mismatch': {'v1_report': 'd36b0d0aef41f85560ce4820368ddf1c12d028ac0caf1f36ee7644e79c2fce32', 'v2_findings': 2, 'v2_projection_128_plain': '6a1c43a2a7f802f5395ae30c6195320cf7f1ae88b610f003b45b94337e21cc84', 'v2_projection_128_reason': '6a1c43a2a7f802f5395ae30c6195320cf7f1ae88b610f003b45b94337e21cc84', 'v2_projection_32_plain': '6a1c43a2a7f802f5395ae30c6195320cf7f1ae88b610f003b45b94337e21cc84', 'v2_projection_32_reason': '6a1c43a2a7f802f5395ae30c6195320cf7f1ae88b610f003b45b94337e21cc84', 'v2_report': '5e71615be566f69d2cc5698fa496500f844af572a189d38ec690ea2653b47d52'},
    'name_and_compound': {'v1_report': 'e99105f7b089937b762ec385467ee2cc0b72eb794037fb695ba72261dcfbfcbc', 'v2_findings': 2, 'v2_projection_128_plain': '087dcc92ab5b5f99029239e5f7d121b818edd7259c188219591a48b08a5a4837', 'v2_projection_128_reason': '087dcc92ab5b5f99029239e5f7d121b818edd7259c188219591a48b08a5a4837', 'v2_projection_32_plain': '087dcc92ab5b5f99029239e5f7d121b818edd7259c188219591a48b08a5a4837', 'v2_projection_32_reason': '087dcc92ab5b5f99029239e5f7d121b818edd7259c188219591a48b08a5a4837', 'v2_report': 'e30bbd824b53dbfb30133fa450d495915c4f32bf60ab686ce2122134ec7301d1'},
    'no_target_region': {'v1_report': '04ed8ce7ef1b9dbcfc6dd2e8af57ced88b39566ce783b6cadd13c1a3ed057f9b', 'v2_findings': 2, 'v2_projection_128_plain': 'c4f40a7ea1e3c36d52388e80671f3825dfdc81a12831ff2984ed38b2214d6990', 'v2_projection_128_reason': 'c49775d1a50d6807952be810bf58371cb8f96b5a58cabe4608906d07bcff5e70', 'v2_projection_32_plain': 'c4f40a7ea1e3c36d52388e80671f3825dfdc81a12831ff2984ed38b2214d6990', 'v2_projection_32_reason': 'c49775d1a50d6807952be810bf58371cb8f96b5a58cabe4608906d07bcff5e70', 'v2_report': '78707ae9826906e52e80680fc9faed1b23116f0d1707dd134dfc098df8f2d358'},
    'page_overflow': {'v1_report': '71bc6085d05eaac715651517b5a60d695ad15f3f49339f9a487020d90206dbfa', 'v2_findings': 36, 'v2_projection_128_plain': '0ba451c695e57a19fa416c515d97702312ca7557d784374cf7da773c55ec4be6', 'v2_projection_128_reason': '0ba451c695e57a19fa416c515d97702312ca7557d784374cf7da773c55ec4be6', 'v2_projection_32_plain': 'b891c9f8d4e56675812b939d9fb7d1656c09e4f4e006b9901fba27e7a3ace867', 'v2_projection_32_reason': 'b891c9f8d4e56675812b939d9fb7d1656c09e4f4e006b9901fba27e7a3ace867', 'v2_report': 'f5ce7a56196d787bee27ced016a916b4960632e2518cde390a017d88595a13a5'},
    'repeat_shortage': {'v1_report': '1dd0c0cc651efc40fe70e145824fa96e7dcfd0c14f84443d484756c9d9e38be3', 'v2_findings': 2, 'v2_projection_128_plain': '34dd6df2cdbc3135ac39d1ddec2098c3636e285049103f2b6e75591bc5f2999a', 'v2_projection_128_reason': '7be7047cda2a2273f5f45c8fea84808534584c5026dc033738dda02487b0b418', 'v2_projection_32_plain': '34dd6df2cdbc3135ac39d1ddec2098c3636e285049103f2b6e75591bc5f2999a', 'v2_projection_32_reason': '7be7047cda2a2273f5f45c8fea84808534584c5026dc033738dda02487b0b418', 'v2_report': '39a59038cf447d07c06a4e3836326b286c3f0c5f436601599c9ccf37d5d12a18'},
    'resolved_official_pair': 'b148a7f87e0a5787807ca3e638186bd13eb303b57850095ec21e0ef5d8a7fc32',
    'speaker_labels': {'v1_report': '290a3cfb8dbf216df1a398724d5601549b6bbe081babb51570828d3e90a84e3f', 'v2_findings': 1, 'v2_projection_128_plain': '252050651b92e21b88444766daecd6de234a1d5f472f7327d18bba678ad8c36e', 'v2_projection_128_reason': '252050651b92e21b88444766daecd6de234a1d5f472f7327d18bba678ad8c36e', 'v2_projection_32_plain': '252050651b92e21b88444766daecd6de234a1d5f472f7327d18bba678ad8c36e', 'v2_projection_32_reason': '252050651b92e21b88444766daecd6de234a1d5f472f7327d18bba678ad8c36e', 'v2_report': 'a5e95940454f630881f3bc5753e18a61801eab0b1d5a4871f91c104f0c9efe37'},
    'topic_title': {'v1_report': 'c4d5f7fc5d45984a88e7b9858a658c93562ddf4b70042a6dfead786649432705', 'v2_findings': 2, 'v2_projection_128_plain': '44a0a0acdb85925612d3ab1fc173aa50ba229d3da81812811f0f6a734ce55b01', 'v2_projection_128_reason': '44a0a0acdb85925612d3ab1fc173aa50ba229d3da81812811f0f6a734ce55b01', 'v2_projection_32_plain': '44a0a0acdb85925612d3ab1fc173aa50ba229d3da81812811f0f6a734ce55b01', 'v2_projection_32_reason': '44a0a0acdb85925612d3ab1fc173aa50ba229d3da81812811f0f6a734ce55b01', 'v2_report': 'c2dda95d7a2bd84cbfabbe43b7d4131f284a954ce97eb00bd6ceb8dd13985e60'},
}
# fmt: on
