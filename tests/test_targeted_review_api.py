"""HTTP surface of `targeted-review-v1` and `targeted-repair-v1` (ADR 0024).

Stage 2 selects the segments worth a second look, stages 4-5 preview one
bounded edit and recheck only what it can move. Both endpoints are
deterministic and stateless: no model, no storage, nothing applied
server-side. The last test pins the two endpoints that must not move.
"""

from __future__ import annotations

import hashlib
import json

from tests.test_api import bearer, build_client_app, call, issue_device, run
from wuwaterm_api.auth import SCOPE_META

BODY_LIMIT = 32 * 1024
REPAIR_KEYS = [
    "request_id",
    "repair_version",
    "segment_id",
    "repaired_target",
    "target_revision_before",
    "target_revision_after",
    "term_effect",
    "structure_delta",
    "attribution_cleared",
    "safe_to_apply",
]
TARGETS_KEYS = ["request_id", "targets_version", "reasons", "segments_checked", "targets"]
REASONS = [
    "structure",
    "numeric_attribution",
    "negation_polarity",
    "term_ambiguity",
    "extreme_length_ratio",
]


def targeted_app(tmp_path, sample_db):
    app, store = build_client_app(tmp_path, sample_db, max_body_bytes=BODY_LIMIT)
    _, token = issue_device(store, "owner desktop")
    return app, store, token


def post(app, token, path, body):
    return run(
        call(
            app,
            "POST",
            path,
            content=json.dumps(body).encode(),
            headers={**bearer(token), "Content-Type": "application/json"},
        )
    )


def preview(app, token, source, target, span, replacement, direction="en", segment_id=None):
    body = {
        "repair_version": "targeted-repair-v1",
        "source": source,
        "target": target,
        "direction": direction,
        "edit": {"target_span": span, "replacement": replacement},
    }
    if segment_id is not None:
        body["segment_id"] = segment_id
    return post(app, token, "/v1/reviews/repair-preview", body)


def assert_refused(response, code):
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == code


def test_repair_preview_refuses_a_stale_span_and_every_oversized_edit(tmp_path, sample_db):
    app, _, token = targeted_app(tmp_path, sample_db)
    source, target = "造成300点伤害{0}", "Deals 30 damage {0}"
    # The span must describe the submitted target: a stale or reversed one
    # would silently rewrite the wrong characters.
    assert_refused(
        preview(app, token, source, target, {"start": 6, "end": 8, "text": "99"}, "300"),
        "invalid_request",
    )
    assert_refused(
        preview(app, token, source, target, {"start": 17, "end": 20, "text": "{0}"}, "x"),
        "invalid_request",
    )
    assert_refused(
        preview(app, token, source, target, {"start": 8, "end": 6, "text": ""}, "x"),
        "invalid_request",
    )
    # A span outside the target is a stale edit even when it is also long.
    assert_refused(
        preview(app, token, source, target, {"start": -500, "end": 0, "text": ""}, "x"),
        "invalid_request",
    )
    # Limits answer 422 too, and say which limit it was.
    assert_refused(
        preview(app, token, "x", "a" * 250, {"start": 0, "end": 201, "text": "a" * 201}, "b"),
        "input_too_long",
    )
    assert_refused(
        preview(app, token, "x", "abc", {"start": 0, "end": 1, "text": "a"}, "b" * 241),
        "input_too_long",
    )
    assert_refused(
        preview(app, token, "x", "a" * 1990, {"start": 0, "end": 1, "text": "a"}, "b" * 240),
        "input_too_long",
    )


def test_repair_preview_settles_layer_one_rules_and_refuses_to_break_them(
    tmp_path, sample_db
):
    app, _, token = targeted_app(tmp_path, sample_db)
    source, target = "造成300点伤害{0}", "Deals 30 damage {0}"
    response = preview(app, token, source, target, {"start": 6, "end": 8, "text": "30"}, "300", segment_id="intro")
    assert response.status_code == 200, response.text
    body = response.json()
    assert list(body) == REPAIR_KEYS
    assert (body["repair_version"], body["segment_id"]) == ("targeted-repair-v1", "intro")
    assert body["repaired_target"] == "Deals 300 damage {0}"
    assert body["target_revision_before"] == hashlib.sha256(target.encode()).hexdigest()
    assert body["target_revision_after"] == hashlib.sha256(
        body["repaired_target"].encode()
    ).hexdigest()
    assert body["structure_delta"] == {
        "resolved_rules": ["number_missing", "number_unexpected"],
        "introduced_rules": [],
    }
    assert (body["term_effect"], body["attribution_cleared"]) == ("none", False)
    assert body["safe_to_apply"] is True

    # Dropping the placeholder fixes nothing and breaks Layer 1: not safe.
    broken = preview(app, token, source, "Deals 300 damage {0}", {"start": 17, "end": 20, "text": "{0}"}, "").json()
    assert broken["repaired_target"] == "Deals 300 damage "
    assert broken["structure_delta"] == {
        "resolved_rules": [],
        "introduced_rules": ["placeholder_missing"],
    }
    assert broken["safe_to_apply"] is False


def test_repair_preview_reports_cleared_attribution_and_a_term_regression(
    tmp_path, sample_db
):
    app, _, token = targeted_app(tmp_path, sample_db)
    source = "攻击力提升20%，暴击率提升10%。"
    target = "ATK is increased by 10% and CRIT Rate by 20%."
    # Moving one value clears the candidate but breaks the numbers: not safe.
    half = preview(app, token, source, target, {"start": 20, "end": 23, "text": "10%"}, "20%").json()
    assert half["repaired_target"] == "ATK is increased by 20% and CRIT Rate by 20%."
    assert half["attribution_cleared"] is True
    assert half["structure_delta"] == {
        "resolved_rules": [],
        "introduced_rules": ["number_missing", "number_unexpected"],
    }
    assert half["safe_to_apply"] is False

    # Swapping both values clears the candidate and changes nothing else.
    whole = preview(
        app,
        token,
        source,
        target,
        {"start": 20, "end": 44, "text": "10% and CRIT Rate by 20%"},
        "20% and CRIT Rate by 10%",
    ).json()
    assert whole["attribution_cleared"] is True
    assert whole["structure_delta"] == {"resolved_rules": [], "introduced_rules": []}
    assert whole["safe_to_apply"] is True

    # Breaking a verified official term is a regression with no rule broken.
    terms = preview(
        app,
        token,
        "The crowd shouted Encore after the show.",
        "演出结束后，人群高喊安可。",
        {"start": 10, "end": 12, "text": "安可"},
        "返场",
        direction="zh",
    ).json()
    assert terms["term_effect"] == "alters_official_match"
    assert terms["structure_delta"] == {"resolved_rules": [], "introduced_rules": []}
    assert terms["safe_to_apply"] is False


def test_review_targets_returns_only_the_segments_worth_a_look_most_urgent_first(
    tmp_path, sample_db
):
    app, store, token = targeted_app(tmp_path, sample_db)
    body = {
        "targets_version": "targeted-review-v1",
        "direction": "en",
        "segments": [
            {"segment_id": "clean", "source": "获得1.5万星声", "target": "Obtain 15,000 Astrite"},
            {"segment_id": "structure", "source": "造成300点伤害{0}", "target": "Deals 30 damage {0}"},
            {
                "segment_id": "attribution",
                "source": "攻击力提升20%，暴击率提升10%。",
                "target": "ATK is increased by 10% and CRIT Rate by 20%.",
            },
            {"source": "守岸人在云陵谷。", "target": "Shorekeeper is in Mt. Firmament."},
            {"segment_id": "negation", "source": "甲乙不会出发。", "target": "Jia and Yi will leave."},
            {
                "segment_id": "length",
                "source": "当角色释放技能时，队伍中所有角色都会得到增益，并且持续时间大幅延长。",
                "target": "When casting a skill, allies benefit.",
            },
        ],
    }
    response = post(app, token, "/v1/reviews/targets", body)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert list(payload) == TARGETS_KEYS
    assert payload["targets_version"] == "targeted-review-v1"
    assert payload["reasons"] == REASONS
    assert payload["segments_checked"] == 6
    # The clean segment is absent; the rest are ordered by priority, then index.
    assert [
        (target["index"], target["segment_id"], target["priority"], target["reasons"])
        for target in payload["targets"]
    ] == [
        (1, "structure", 1, ["structure"]),
        (2, "attribution", 2, ["numeric_attribution"]),
        (4, "negation", 3, ["negation_polarity"]),
        (3, None, 4, ["term_ambiguity"]),
        (5, "length", 5, ["extreme_length_ratio"]),
    ]
    assert post(app, token, "/v1/reviews/targets", body).json()["targets"] == payload["targets"]

    _, meta_only = issue_device(store, "meta reader", scopes=[SCOPE_META])
    assert post(app, meta_only, "/v1/reviews/targets", body).json()["error"]["code"] == "forbidden"


def test_blank_sides_never_fail_the_request(tmp_path, sample_db):
    app, _, token = targeted_app(tmp_path, sample_db)
    # review-v2 refuses an empty side, so a blank one is read as a space here
    # too; without that, an empty target would answer 500.
    targets = post(
        app,
        token,
        "/v1/reviews/targets",
        {
            "targets_version": "targeted-review-v1",
            "direction": "en",
            "segments": [
                {"segment_id": "blank-target", "source": "造成300点伤害", "target": ""},
                {"segment_id": "blank-both", "source": "", "target": ""},
            ],
        },
    )
    assert targets.status_code == 200, targets.text
    assert [
        (target["index"], target["segment_id"], target["reasons"])
        for target in targets.json()["targets"]
    ] == [(0, "blank-target", ["structure"])]

    fix = preview(
        app,
        token,
        "造成300点伤害{0}",
        "",
        {"start": 0, "end": 0, "text": ""},
        "Deals 300 damage {0}",
    )
    assert fix.status_code == 200, fix.text
    body = fix.json()
    assert body["repaired_target"] == "Deals 300 damage {0}"
    assert body["structure_delta"] == {
        "resolved_rules": ["empty_target"],
        "introduced_rules": [],
    }
    assert body["safe_to_apply"] is True


def test_a_second_defect_of_an_already_broken_kind_is_not_safe(tmp_path, sample_db):
    app, _, token = targeted_app(tmp_path, sample_db)
    # One number is already missing; deleting the other makes it two, which a
    # set difference would have called "no new rule".
    response = preview(
        app,
        token,
        "获得5个声骸和3个星声",
        "Obtain 5 Echoes",
        {"start": 7, "end": 8, "text": "5"},
        "",
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["repaired_target"] == "Obtain  Echoes"
    assert body["structure_delta"] == {
        "resolved_rules": [],
        "introduced_rules": ["number_missing"],
    }
    assert body["safe_to_apply"] is False


def test_existing_review_endpoints_and_capabilities_are_unchanged(tmp_path, sample_db):
    app, _, token = targeted_app(tmp_path, sample_db)
    pair = {"source": "今汐拿到了声骸。", "target": "Jinhsi got an Echo.", "direction": "en"}
    review = post(app, token, "/v1/reviews", {**pair, "review_version": "review-v2"}).json()
    assert set(review) == {
        "request_id",
        "source_revision",
        "target_revision",
        "rule_version",
        "dictionary",
        "coverage",
        "findings",
        "truncated",
    }
    check = post(
        app,
        token,
        "/v1/structure-checks",
        {
            "check_version": "structure-check-v1",
            "segments": [{"source": pair["source"], "target": pair["target"]}],
        },
    ).json()
    assert list(check) == ["request_id", "check_version", "checks", "segments"]
    assert set(check["segments"][0]) == {
        "index",
        "segment_id",
        "findings",
        "omitted_findings",
        "layout",
    }
    capabilities = run(call(app, "GET", "/v1/capabilities", headers=bearer(token))).json()
    assert capabilities["capabilities"] == [
        "ambiguous-mention-v1",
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
