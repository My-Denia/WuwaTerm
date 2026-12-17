"""Deterministic post-verify check and its one bounded corrective call.

The checker is ``review-v2`` plus Layer-1 structure checks. Only a
high-confidence defect earns a retry, the retry is one minimal call, and an
answer that does not strictly improve is thrown away so a valid draft can
never become a failure.
"""

from __future__ import annotations

import asyncio
import json
import re

import httpx
import pytest

from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.domain_knowledge import DomainKnowledgeCandidate
from wuwaterm.knowledge_runtime import DomainKnowledgeCandidatesResult
from wuwaterm.models import TermRecord
from wuwaterm.normalize import layout_text
from wuwaterm.protected_text import ProtectedStructure, ProtectedText
from wuwaterm.review import (
    ReviewCandidate,
    ReviewCoverage,
    ReviewDictionary,
    ReviewFinding,
    ReviewReport,
    ReviewSpan,
)
from wuwaterm.sentence import SentenceTranslator


@pytest.fixture(autouse=True)
def _llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "fixture")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_ZH_EN", "omit")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_EN_ZH", "omit")


def _record(zh: str, en: str, category: str = "resonator") -> TermRecord:
    return TermRecord(
        category=category,
        source_file="fixture.json",
        source_id=f"{zh}:{en}",
        text_key=f"{zh}:{en}",
        zh=zh,
        en=en,
    )


def _translator(
    tmp_path,
    records,
    answers,
    *,
    post_verify_repair=True,
    en_zh_soft_all=False,
    name="post-verify.db",
):
    path = tmp_path / name
    with connect(path) as conn:
        initialize(conn)
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (("schema_version", "synthetic-v1"), ("source_commit", "fixture")),
        )
        insert_records(conn, records)
        conn.commit()
    calls: list[dict] = []
    scripted = list(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        answer = scripted[min(len(calls) - 1, len(scripted) - 1)]
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}}]})

    translator = SentenceTranslator(
        path,
        en_zh_soft_all=en_zh_soft_all,
        post_verify_repair=post_verify_repair,
        llm_transport=httpx.MockTransport(handler),
    )
    return translator, calls


def _translate(translator, text: str, *, to_chinese: bool = True) -> str:
    async def run() -> str:
        try:
            return await translator.translate_async(text, to_chinese=to_chinese)
        finally:
            await translator.aclose()

    return asyncio.run(run())


def test_number_defects_name_the_value_and_excess(tmp_path):
    # The event-announcement shape: the source states each rarity once, the
    # draft restates it before and inside the list. Layer 1 flags one extra
    # occurrence per value, and each stays its own defect (not one deduped
    # "number_unexpected" line), so fixing only one of them is still a strict
    # decrease and the partial fix is kept.
    source = "5-Star Resonator and 4-Star Resonator: available now."
    draft = "5星共鸣者及4星共鸣者的5星共鸣者，4星共鸣者"
    retry = "5星共鸣者及4星共鸣者的4星共鸣者"
    translator, calls = _translator(tmp_path, (), (draft, retry))

    baseline = translator._deterministic_translation_defects(
        source, draft, to_chinese=True
    )
    after = translator._deterministic_translation_defects(
        source, retry, to_chinese=True
    )
    assert [item.rule_id for item in baseline] == [
        "number_unexpected",
        "number_unexpected",
    ]
    assert len(after) == 1

    assert _translate(translator, source) == retry
    assert len(calls) == 2
    repair_system = calls[1]["messages"][0]["content"]
    # The repair line names the number and the kernel's exact excess instead
    # of only the rule id, and it never claims a total it cannot know.
    assert "number_unexpected" in repair_system
    assert "「5」 appears 1 time more in the draft than in the source" in repair_system
    assert "「4」 appears 1 time more in the draft than in the source" in repair_system


def test_number_repair_that_raises_a_layer1_count_is_reverted(tmp_path):
    # Fewer defects overall, but one Layer-1 rule now fires more often: the
    # retry restored two missing numbers and duplicated the extra one. The
    # rule id was already present, so only the per-rule count guard can reject
    # it; both a plain total-count check and the old rule-id set check keep it.
    source = "Deal 350 damage, gain 20% ATK, and restore 15 HP."
    draft = "造成伤害，获得攻击力，恢复15点生命，15点。"
    retry = "造成350点伤害，获得20%攻击力，恢复15点生命，15点，15点。"
    translator, calls = _translator(tmp_path, (), (draft, retry))

    baseline = translator._deterministic_translation_defects(
        source, draft, to_chinese=True
    )
    after = translator._deterministic_translation_defects(
        source, retry, to_chinese=True
    )
    assert (len(baseline), len(after)) == (3, 2)
    assert (
        sum(item.rule_id == "number_unexpected" for item in baseline),
        sum(item.rule_id == "number_unexpected" for item in after),
    ) == (1, 2)

    assert _translate(translator, source) == draft
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("source", "draft"),
    [
        ("Encore!", "返场！"),
        ("Echoes in the valley.", "山谷中的回声。"),
    ],
)
def test_multi_sense_words_never_trigger_a_repair(tmp_path, source, draft):
    # Both surfaces are game terms and ordinary English at once. Without other
    # game-domain evidence in the source, leaving them translated as ordinary
    # English is correct, so the checker must stay quiet: one call only.
    translator, calls = _translator(
        tmp_path,
        (_record("安可", "Encore"), _record("声骸", "Echo", category="echo")),
        (draft,),
        en_zh_soft_all=True,
    )

    assert _translate(translator, source) == draft
    assert len(calls) == 1


def test_real_defect_triggers_one_repair_and_keeps_the_improved_answer(tmp_path):
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"),),
        ("共鸣者出现了。", "今汐出现了。"),
    )

    assert _translate(translator, "The Resonator Jinhsi appears.") == "今汐出现了。"
    assert len(calls) == 2


def test_repair_that_introduces_a_new_structure_error_is_reverted(tmp_path):
    # The draft loses a number and an official term; the retry fixes both but
    # invents a template field. The defect count strictly drops, so only the
    # new Layer-1 error can reject it. The draft stays.
    source = "Jinhsi dealt 350 damage to Ciaccona."
    draft = "今汐造成了伤害。"
    retry = "今汐对夏空造成了 350 点伤害{0}。"
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"), _record("夏空", "Ciaccona")),
        (draft, retry),
    )

    baseline = translator._deterministic_translation_defects(source, draft, to_chinese=True)
    after = translator._deterministic_translation_defects(source, retry, to_chinese=True)
    assert len(after) < len(baseline)
    assert set(after) - set(baseline)

    assert _translate(translator, source) == draft
    assert len(calls) == 2
    # The corrective call carries no reference table, so the defect line has to
    # name the official target itself.
    repair_system = calls[1]["messages"][0]["content"]
    assert "official: 夏空" in repair_system


def test_segment_spends_at_most_two_llm_calls(tmp_path):
    # A retry that is just as defective is dropped, and it earns no second
    # retry either: the shared segment budget is one corrective call on top of
    # the first attempt.
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"),),
        ("共鸣者出现了。", "共鸣者又出现了。"),
    )

    assert _translate(translator, "The Resonator Jinhsi appears.") == "共鸣者出现了。"
    assert len(calls) == 2


def test_disabled_flag_keeps_the_single_call_path(tmp_path):
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"),),
        ("共鸣者出现了。", "今汐出现了。"),
        post_verify_repair=False,
    )

    assert _translate(translator, "The Resonator Jinhsi appears.") == "共鸣者出现了。"
    assert len(calls) == 1


def test_review_request_error_skips_term_review_without_failing(tmp_path, monkeypatch):
    # A pair the reviewer refuses (too many scalars, a lone surrogate) must not
    # turn a valid answer into an exception: structure findings still count,
    # term review is simply skipped.
    import wuwaterm.sentence as sentence_module

    translator, calls = _translator(
        tmp_path, (_record("今汐", "Jinhsi"),), ("今汐出现了。",)
    )

    def refuse(*_args, **_kwargs):
        raise sentence_module.ReviewRequestError("too_many_scalars")

    monkeypatch.setattr(sentence_module, "_review_pair", refuse)
    assert _translate(translator, "Jinhsi appears.") == "今汐出现了。"
    assert len(calls) == 1


def test_a_speaker_only_term_never_triggers_a_body_repair(tmp_path):
    # "Jin" is recorded only as a speaker label, while the body names the
    # resonator 瑾. The draft is correct, so the checker must stay quiet
    # instead of reporting a missing official term and rewriting 瑾 -> 矜.
    translator, calls = _translator(
        tmp_path,
        (_record("矜", "Jin", category="speaker"),),
        ("瑾出现了。", "矜出现了。"),
    )

    assert _translate(translator, "Jin appears.") == "瑾出现了。"
    assert len(calls) == 1


def test_a_speaker_term_with_a_body_sense_still_reports_a_real_miss(tmp_path):
    # The same surface is also a body term: only an all-speaker candidate set
    # is exempt, so a genuinely missing official form still earns one repair.
    translator, calls = _translator(
        tmp_path,
        (_record("矜", "Jin", category="speaker"), _record("瑾", "Jin")),
        ("金出现了。", "瑾出现了。"),
    )

    assert _translate(translator, "Jin appears.") == "瑾出现了。"
    assert len(calls) == 2


# --- Term evidence: tag spans and longer offered names -----------------------
#
# Review findings are built by hand here so the two filters are judged on their
# own contract, not on how today's matcher happens to tokenize a fixture. The
# wiring into the production paths is covered separately below with the real
# matcher and only the knowledge retrieval replaced.


def _finding(
    source: str,
    surface: str,
    *,
    start: int | None = None,
    official: str = "",
    candidates_truncated: bool = False,
) -> ReviewFinding:
    span_start = source.index(surface) if start is None else start
    assert source[span_start : span_start + len(surface)] == surface
    return ReviewFinding(
        id=f"finding-{span_start}",
        verdict="needs_review",
        rule_id="term",
        source_span=ReviewSpan(span_start, span_start + len(surface), surface),
        target_span=None,
        candidates=(
            (
                ReviewCandidate(zh=official, en=surface, category="term", sources=()),
            )
            if official
            else ()
        ),
        candidates_truncated=candidates_truncated,
    )


def _report(*findings: ReviewFinding) -> ReviewReport:
    return ReviewReport(
        source_revision="fixture",
        target_revision="fixture",
        rule_version="review-v2",
        dictionary=ReviewDictionary(
            schema_version="fixture", source_commit="fixture", term_count=1
        ),
        coverage=ReviewCoverage(evaluated=1, not_evaluated=0, rules=("term",)),
        findings=findings,
    )


def _offered(
    source: str,
    surface: str,
    zh: str,
    *,
    tier: str = "exact_alias",
    spans: tuple[tuple[int, int], ...] | None = None,
) -> DomainKnowledgeCandidate:
    start = source.index(surface)
    return DomainKnowledgeCandidate(
        entity_id="term:750059",
        source_surface=surface,
        zh=zh,
        en=surface,
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="lexical_alias",
        score=1.0,
        matched_source_spans=(
            ((start, start + len(surface)),) if spans is None else spans
        ),
        evidence_tier=tier,
    )


def _term_defects(
    translator,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    target: str,
    finding: ReviewFinding,
    offered: tuple[DomainKnowledgeCandidate, ...] = (),
):
    import wuwaterm.sentence as sentence_module

    monkeypatch.setattr(
        sentence_module, "_review_pair", lambda *_args, **_kwargs: _report(finding)
    )
    return translator._deterministic_translation_defects(
        source, target, to_chinese=True, offered_names=offered
    )


def test_a_term_inside_an_inline_tag_is_not_a_body_miss(tmp_path, monkeypatch):
    translator, _calls = _translator(tmp_path, ())
    tagged = "The <ano=Rune>sky</ano> is clear."
    tagged_target = "The <ano=Rune>天空</ano> 晴朗。"
    tagged_finding = _finding(layout_text(tagged), "Rune", official="符文")
    assert (
        _term_defects(translator, monkeypatch, tagged, tagged_target, tagged_finding)
        == ()
    )

    # The same word in body prose is still a real miss: the tag filter is
    # positional, not a whole-word pass.
    body = "A Rune glows."
    body_finding = _finding(layout_text(body), "Rune", official="符文")
    assert [
        defect.rule_id
        for defect in _term_defects(
            translator, monkeypatch, body, "光芒闪耀。", body_finding
        )
    ] == ["missing_term"]


def test_a_short_term_inside_a_longer_offered_name_is_not_demanded_again(
    tmp_path, monkeypatch
):
    translator, _calls = _translator(tmp_path, ())
    source = "The Prisms of Fate are safe. Bring me the Prism."
    view = layout_text(source)
    inside = _finding(view, "Prisms", official="棱镜")
    independent = _finding(view, "Prism", official="棱镜", start=view.rindex("Prism"))
    offered = (_offered(source, "Prisms of Fate", "宿镜"),)

    # The longer official name is translated here, and the short term's own
    # official Chinese is not part of it: the short word is covered.
    assert (
        _term_defects(translator, monkeypatch, source, "宿镜安然无恙。", inside, offered)
        == ()
    )
    # Both exact tiers count; anything less is not a complete official name.
    exact_surface = (
        _offered(source, "Prisms of Fate", "宿镜", tier="exact_surface"),
    )
    assert (
        _term_defects(
            translator, monkeypatch, source, "宿镜安然无恙。", inside, exact_surface
        )
        == ()
    )
    # A separate occurrence of the same short word is still a real miss.
    assert [
        defect.rule_id
        for defect in _term_defects(
            translator, monkeypatch, source, "宿镜安然无恙。", independent, offered
        )
    ] == ["missing_term"]
    # The longer name's translation is not in the answer: nothing proves the
    # short word is covered, so the requirement stays.
    assert [
        defect.rule_id
        for defect in _term_defects(
            translator, monkeypatch, source, "安然无恙。", inside, offered
        )
    ] == ["missing_term"]
    # No knowledge base keeps today's behavior.
    assert [
        defect.rule_id
        for defect in _term_defects(
            translator, monkeypatch, source, "宿镜安然无恙。", inside, ()
        )
    ] == ["missing_term"]
    # A partial candidate is source evidence, not an official name.
    partial = (_offered(source, "Prisms of Fate", "宿镜", tier="partial_surface"),)
    assert [
        defect.rule_id
        for defect in _term_defects(
            translator, monkeypatch, source, "宿镜安然无恙。", inside, partial
        )
    ] == ["missing_term"]
    # A truncated candidate list cannot prove that every official form of the
    # short term is absent from the longer name.
    truncated = _finding(view, "Prisms", official="棱镜", candidates_truncated=True)
    assert [
        defect.rule_id
        for defect in _term_defects(
            translator, monkeypatch, source, "宿镜安然无恙。", truncated, offered
        )
    ] == ["missing_term"]


def test_offered_name_spans_follow_the_lf_view_and_every_recorded_occurrence(
    tmp_path, monkeypatch
):
    translator, _calls = _translator(tmp_path, ())
    source = "\r\nThe Prisms of Fate are safe. Another Prisms of Fate waits."
    view = layout_text(source)
    second = view.rindex("Prisms")
    finding = _finding(view, "Prisms", start=second, official="棱镜")
    first = source.index("Prisms of Fate")
    second_start = source.index("Prisms of Fate", first + 1)
    spans = (
        (first, first + len("Prisms of Fate")),
        (second_start, second_start + len("Prisms of Fate")),
    )
    offered = (_offered(source, "Prisms of Fate", "宿镜", spans=spans),)

    assert (
        _term_defects(
            translator, monkeypatch, source, "宿镜安然无恙。又一面宿镜在等。", finding, offered
        )
        == ()
    )
    # A recorded span whose slice is only part of the candidate surface is not
    # the full name, so it cannot cover the short word.
    short_span = (
        _offered(
            source, "Prisms of Fate", "宿镜", spans=((first, first + len("Prisms")),)
        ),
    )
    assert [
        defect.rule_id
        for defect in _term_defects(
            translator,
            monkeypatch,
            source,
            "宿镜安然无恙。又一面宿镜在等。",
            finding,
            short_span,
        )
    ] == ["missing_term"]


def test_a_compatible_long_translation_does_not_withdraw_the_short_term(
    tmp_path, monkeypatch
):
    translator, _calls = _translator(tmp_path, ())
    source = "The Prisms of Fate are safe."
    view = layout_text(source)
    # The short term's official form is a substring of the longer Chinese but
    # not a term in the answer: the ordinary check still fails, and the longer
    # name must not be used to excuse that.
    finding = _finding(view, "Prisms", official="Lumi")
    offered = (_offered(source, "Prisms of Fate", "Lumina"),)

    assert [
        defect.rule_id
        for defect in _term_defects(
            translator, monkeypatch, source, "Lumina 安然无恙。", finding, offered
        )
    ] == ["missing_term"]


def _offer_kb(translator, surface: str, zh: str, *, tier: str = "exact_alias") -> None:
    """Replace only knowledge retrieval, keeping the request's real spans."""

    def retrieve(prepared_text: str, **_kwargs) -> DomainKnowledgeCandidatesResult:
        start = prepared_text.index(surface)
        return DomainKnowledgeCandidatesResult(
            candidates=(
                DomainKnowledgeCandidate(
                    entity_id="term:750059",
                    source_surface=surface,
                    zh=zh,
                    en=surface,
                    entity_type="term",
                    trust_tier="official_authoritative",
                    retrieval_channel="lexical_alias",
                    score=1.0,
                    matched_source_spans=((start, start + len(surface)),),
                    evidence_tier=tier,
                ),
            ),
            knowledge_revision=None,
        )

    translator.retrieve_domain_knowledge_with_revision = retrieve


def _translate_protected(translator, source: ProtectedText) -> ProtectedText:
    async def run() -> ProtectedText:
        try:
            return await translator.translate_protected_async(source, to_chinese=True)
        finally:
            await translator.aclose()

    return asyncio.run(run())


def test_the_offered_name_reaches_the_plain_post_verify_path(tmp_path):
    # Without the filter the review's plural rule flags Prisms as missing 棱镜
    # and spends the corrective call, so the one-call assertion fails exactly
    # when the candidates are not wired through to the checker.
    translator, calls = _translator(
        tmp_path,
        (_record("棱镜", "Prism", category="weapon"),),
        ("宿镜安然无恙。",),
        en_zh_soft_all=True,
    )
    _offer_kb(translator, "Prisms of Fate", "宿镜")

    assert _translate(translator, "The Prisms of Fate are safe.") == "宿镜安然无恙。"
    assert len(calls) == 1

    # The same request with an independent short occurrence is repaired: this
    # half proves the matcher does flag the short term, so the one call above
    # is the exemption and not a silent no-op.
    translator, calls = _translator(
        tmp_path,
        (_record("棱镜", "Prism", category="weapon"),),
        ("宿镜安然无恙。给我一面镜子。", "宿镜安然无恙。给我一面棱镜。"),
        en_zh_soft_all=True,
        name="post-verify-independent.db",
    )
    _offer_kb(translator, "Prisms of Fate", "宿镜")

    assert (
        _translate(translator, "The Prisms of Fate are safe. Bring me a Prism.")
        == "宿镜安然无恙。给我一面棱镜。"
    )
    assert len(calls) == 2


def test_the_offered_name_reaches_the_protected_post_verify_path(tmp_path):
    # The longer name is split by a structure in the model text. Its recorded
    # span is in visible-text coordinates, so the exemption must not assume
    # that raw markup offsets equal visible ones.
    source = ProtectedText(
        ("The Prisms ", "of Fate are safe."),
        (ProtectedStructure("<b>"),),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    draft = f"{placeholders[0]}宿镜安然无恙。"
    translator, calls = _translator(
        tmp_path,
        (_record("棱镜", "Prism", category="weapon"),),
        (draft,),
        en_zh_soft_all=True,
    )
    _offer_kb(translator, "Prisms of Fate", "宿镜")

    final = _translate_protected(translator, source)
    assert final.render() == "<b>宿镜安然无恙。"
    assert len(calls) == 1
