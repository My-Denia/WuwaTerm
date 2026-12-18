"""Deterministic post-verify check and its one bounded corrective call.

The checker is the request's own term evidence plus Layer-1 structure
checks; with ``WUWATERM_TRANSLATION_EN_ZH_SOFT_ALL`` off it falls back to
``review-v2``. Only a high-confidence defect earns a retry, the retry is one
minimal call, and an answer that does not strictly improve is thrown away so
a valid draft can never become a failure.
"""

from __future__ import annotations

import asyncio
import dataclasses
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
from wuwaterm.sentence import SentenceTranslator, _offered_expected_terms
from wuwaterm.term_preparation import TermOccurrence, TermReference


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
        payload = json.loads(request.content)
        calls.append(payload)
        answer = scripted[min(len(calls) - 1, len(scripted) - 1)]
        if callable(answer):
            answer = answer(payload)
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


def _traced(translator, call):
    """Run ``call`` inside one request trace and return ``(result, trace)``."""
    from wuwaterm import request_trace

    async def run():
        trace = request_trace.start()
        try:
            result = await call()
        finally:
            request_trace.reset()
            await translator.aclose()
        return result, trace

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
        source, draft, to_chinese=True, expected_terms=()
    )
    after = translator._deterministic_translation_defects(
        source, retry, to_chinese=True, expected_terms=()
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
        source, draft, to_chinese=True, expected_terms=()
    )
    after = translator._deterministic_translation_defects(
        source, retry, to_chinese=True, expected_terms=()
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

    locked = translator._lock_terms_with_references(
        source,
        to_chinese=True,
        allow_plural_inflection=True,
        allow_nfkc_spelling=True,
        single_newline_paragraphs=True,
    )
    # The same request evidence the production path prepares for this source:
    # the draft's official-term loss is half of what the retry trades against.
    expected = _offered_expected_terms(source, locked.references)
    assert expected
    baseline = translator._deterministic_translation_defects(
        source, draft, to_chinese=True, expected_terms=expected
    )
    after = translator._deterministic_translation_defects(
        source, retry, to_chinese=True, expected_terms=expected
    )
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
    # term review is simply skipped. This fixture leaves the soft-all switch
    # off, so the checker really reaches the dictionary-review fallback that
    # can raise (a weapon is a hard lock in en->zh as well).
    import wuwaterm.sentence as sentence_module

    def echo_lock(payload):
        locked = payload["messages"][-1]["content"]
        placeholder = re.search(
            r"__WUWA_TERM_[0-9a-f]{16}_[0-9]{4}__", locked
        ).group(0)
        return f"{placeholder}出现了。"

    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi", category="weapon"),),
        (echo_lock,),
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
# These judge the request evidence directly: the references are what the
# preparation would hand the model for the same source text, and only knowledge
# retrieval is replaced because the companion knowledge database is not part of
# this fixture.


def _offered(
    source: str,
    surface: str,
    zh: str,
    *,
    tier: str = "exact_alias",
    spans: tuple[tuple[int, int], ...] | None = None,
    entity_id: str = "term:750059",
) -> DomainKnowledgeCandidate:
    start = source.index(surface)
    return DomainKnowledgeCandidate(
        entity_id=entity_id,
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


def _reference(
    source: str,
    surface: str,
    zh: str,
    *,
    category: str = "weapon",
    reason: str = "",
    spans: tuple[tuple[int, int], ...] | None = None,
) -> TermReference:
    """The reference a request carries for one dictionary surface."""
    if spans is None:
        found: list[tuple[int, int]] = []
        start = source.find(surface)
        while start >= 0:
            found.append((start, start + len(surface)))
            start = source.find(surface, start + 1)
        spans = tuple(found)
    return TermReference(
        source=surface,
        zh=zh,
        en=surface,
        category=category,
        occurrences=tuple(
            TermOccurrence(start=start, end=end, matched_text=source[start:end])
            for start, end in spans
        ),
        reason=reason,
    )


def _term_messages(
    translator,
    source: str,
    target: str,
    offered: tuple[DomainKnowledgeCandidate, ...] = (),
    references: tuple[TermReference, ...] = (),
    *,
    reviewed: bool = False,
) -> list[str]:
    return [
        defect.message
        for defect in translator._deterministic_translation_defects(
            source,
            target,
            to_chinese=True,
            expected_terms=(
                None if reviewed else _offered_expected_terms(source, references)
            ),
            offered_names=offered,
        )
        if defect.rule_id in ("missing_term", "untranslated_term")
    ]


def test_a_term_inside_an_inline_tag_is_not_a_body_miss(tmp_path):
    translator, _calls = _translator(
        tmp_path, (_record("符文", "Rune", category="weapon"),), ()
    )
    tagged = "The <ano=Rune>sky</ano> is clear."
    assert (
        _term_messages(
            translator,
            tagged,
            "The <ano=Rune>天空</ano> 晴朗。",
            references=(_reference(tagged, "Rune", "符文"),),
        )
        == []
    )
    # The same word in body prose still earns the concrete defect, exactly
    # once: the tagged occurrence is filtered before the message dedup, so it
    # neither hides nor duplicates the real one. The filter is positional, not
    # a whole-word pass.
    tagged_body = "The <ano=Rune>sky</ano> hides a Rune."
    assert _term_messages(
        translator,
        tagged_body,
        "<ano=Rune>天空</ano>藏着秘密。",
        references=(_reference(tagged_body, "Rune", "符文"),),
    ) == ["missing official term Rune (official: 符文)"]
    asyncio.run(translator.aclose())


def test_a_short_term_inside_a_longer_offered_name_is_not_demanded_again(tmp_path):
    translator, _calls = _translator(
        tmp_path, (_record("棱镜", "Prism", category="weapon"),), ()
    )
    source = "The Prisms of Fate are safe."
    references = (_reference(source, "Prisms", "棱镜"),)
    offered = (_offered(source, "Prisms of Fate", "宿镜"),)

    # The longer official name is translated here and the short term's own
    # official Chinese is not part of it: the short word is covered.
    assert (
        _term_messages(translator, source, "宿镜安然无恙。", offered, references)
        == []
    )
    # Both exact tiers count; a partial hit is source evidence, not a name.
    exact_surface = (
        _offered(source, "Prisms of Fate", "宿镜", tier="exact_surface"),
    )
    assert (
        _term_messages(translator, source, "宿镜安然无恙。", exact_surface, references)
        == []
    )
    partial = (_offered(source, "Prisms of Fate", "宿镜", tier="partial_surface"),)
    assert _term_messages(translator, source, "宿镜安然无恙。", partial, references) == [
        "missing official term Prisms (official: 棱镜)"
    ]
    # The longer name's translation is not in the answer, and no knowledge
    # base keeps today's behavior.
    assert _term_messages(translator, source, "安然无恙。", offered, references) == [
        "missing official term Prisms (official: 棱镜)"
    ]
    assert _term_messages(translator, source, "宿镜安然无恙。", references=references) == [
        "missing official term Prisms (official: 棱镜)"
    ]
    # An independent occurrence of the same short word is still a miss: the
    # exemption is the recorded span, not the surface, so the second Prisms is
    # never inferred from the first. The message names that occurrence's exact
    # surface, the matched plural, not the official singular form.
    with_independent = "The Prisms of Fate are safe. Bring me the Prisms."
    independent_offered = (_offered(with_independent, "Prisms of Fate", "宿镜"),)
    assert _term_messages(
        translator,
        with_independent,
        "宿镜安然无恙。给我一面镜子。",
        independent_offered,
        (_reference(with_independent, "Prisms", "棱镜"),),
    ) == ["missing official term Prisms (official: 棱镜)"]
    asyncio.run(translator.aclose())


def test_offered_name_spans_follow_the_lf_view_and_every_recorded_occurrence(
    tmp_path,
):
    translator, _calls = _translator(
        tmp_path, (_record("棱镜", "Prism", category="weapon"),), ()
    )
    source = "\r\nThe Prisms of Fate are safe. Another Prisms of Fate waits."
    assert layout_text(source) != source
    first = source.index("Prisms of Fate")
    second = source.index("Prisms of Fate", first + 1)
    spans = (
        (first, first + len("Prisms of Fate")),
        (second, second + len("Prisms of Fate")),
    )
    offered = (_offered(source, "Prisms of Fate", "宿镜", spans=spans),)
    references = (_reference(source, "Prisms", "棱镜"),)
    # Both occurrences are covered, so the CRLF shift and the second span are
    # mapped correctly: an identity mapping or a single span would leave one.
    assert (
        _term_messages(
            translator, source, "宿镜安然无恙。又一面宿镜在等。", offered, references
        )
        == []
    )
    # A recorded span that covers only part of the surface is not the complete
    # name and cannot cover the short word.
    short_span = (
        _offered(
            source, "Prisms of Fate", "宿镜", spans=((first, first + len("Prisms")),)
        ),
    )
    assert _term_messages(
        translator, source, "宿镜安然无恙。又一面宿镜在等。", short_span, references
    ) == ["missing official term Prisms (official: 棱镜)"]
    # A slice clips an out-of-range end and can still match the full name.
    # Such a span cannot verify an occurrence.
    at_end = "\r\nPrisms of Fate"
    clipped = (
        _offered(at_end, "Prisms of Fate", "宿镜", spans=((2, len(at_end) + 5),)),
    )
    assert _term_messages(
        translator,
        at_end,
        "宿镜安然无恙。",
        clipped,
        (_reference(at_end, "Prisms", "棱镜"),),
    ) == ["missing official term Prisms (official: 棱镜)"]
    asyncio.run(translator.aclose())


def test_hard_lock_fallback_keeps_tags_and_crlf_coordinates(tmp_path):
    # With the soft-all switch off the checker falls back to the dictionary
    # review. That review runs on the LF source: a term inside an inline tag is
    # still markup, and an official name the answer already carries is not
    # demanded again.
    translator, _calls = _translator(
        tmp_path,
        (
            _record("符文", "Rune", category="weapon"),
            _record("霜冻摇篮曲", "Frosted Lullaby", category="weapon"),
        ),
        (),
        en_zh_soft_all=False,
    )
    source = "\r\nThe <ano=Rune>sky</ano> is clear.\r\nFrosted Lullaby plays."
    translated = "天空晴朗。霜冻摇篮曲响起。"
    assert _term_messages(translator, source, translated, reviewed=True) == []
    assert _term_messages(
        translator, source + "\r\nAnother Rune waits.", translated, reviewed=True
    ) == ["missing official term Rune (official: 符文)"]
    asyncio.run(translator.aclose())


def test_a_compatible_long_translation_does_not_withdraw_the_short_term(tmp_path):
    # The short term's official form is a substring of the longer Chinese but
    # not a term in the answer: the ordinary check still fails, and the longer
    # name must not excuse that. ASCII forms are the only shape where the
    # substring and term readings differ observably.
    translator, _calls = _translator(
        tmp_path, (_record("Lumi", "Prism", category="weapon"),), ()
    )
    source = "The Prisms of Fate are safe."
    offered = (_offered(source, "Prisms of Fate", "Lumina"),)

    assert _term_messages(
        translator,
        source,
        "Lumina 安然无恙。",
        offered,
        (_reference(source, "Prisms", "Lumi"),),
    ) == ["missing official term Prisms (official: Lumi)"]
    asyncio.run(translator.aclose())


def test_a_removed_reference_is_no_longer_demanded(tmp_path):
    # The request is the only evidence: the dictionary still holds Prism and
    # the source still writes Prisms, but once the preparation no longer
    # offers the term the post-verify check must not invent it back.
    translator, _calls = _translator(
        tmp_path, (_record("棱镜", "Prism", category="weapon"),), ()
    )
    source = "The Prisms of Fate are safe."
    references = (_reference(source, "Prisms", "棱镜"),)
    assert _term_messages(
        translator, source, "宿镜安然无恙。", references=references
    ) == ["missing official term Prisms (official: 棱镜)"]
    assert _term_messages(translator, source, "宿镜安然无恙。") == []
    asyncio.run(translator.aclose())


def test_identity_and_empty_targets_are_not_demanded(tmp_path):
    # The prompt drops a reference whose target is empty or is the source
    # itself (a speaker rewrite such as QUEEN = QUEEN), so the model never saw
    # it; the checker must judge that same evidence, not the raw rows.
    translator, _calls = _translator(tmp_path, (), ())
    source = "In Jinzhou, QUEEN appears."
    translated = "在锦州，女王出现了。"
    assert _term_messages(
        translator,
        source,
        translated,
        references=(_reference(source, "QUEEN", "QUEEN"),),
    ) == []
    assert _term_messages(
        translator,
        source,
        translated,
        references=(_reference(source, "QUEEN", ""),),
    ) == []
    # A renderable target at the same position is still required.
    assert _term_messages(
        translator,
        source,
        "在锦州，她出现了。",
        references=(_reference(source, "QUEEN", "女王"),),
    ) == ["missing official term QUEEN (official: 女王)"]
    asyncio.run(translator.aclose())


def test_a_split_full_name_withdraws_a_conflicting_fragment(tmp_path):
    # The tag cuts Fusion Cube, so the request evidence holds only Fusion
    # (热熔), which conflicts with the complete official name 聚变魔方. The
    # joined-text match may withdraw that fragment; it never demands the full
    # name it was not given.
    source = ProtectedText(
        ("News: ", "Fusion", " Cube."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("热熔", "Fusion", category="weapon"),
            _record("聚变魔方", "Fusion Cube", category="weapon"),
        ),
        (f"新闻：{placeholders[0]}聚变魔方{placeholders[1]}。",),
        en_zh_soft_all=True,
    )
    assert "聚变魔方" in _translate_protected(translator, source).render()
    assert len(calls) == 1


def test_an_entity_split_name_withdraws_a_conflicting_fragment(tmp_path):
    # A Telegram entity such as &#x27; is a structure too, so the apostrophe
    # of Young Changli's Mirage splits the name. Mirage = 蜃境状态 conflicts
    # with the complete name, so it is withdrawn instead of forcing a rewrite.
    source = ProtectedText(
        ("Status: Young Changli", "s Mirage"),
        (ProtectedStructure("&#x27;", "'"),),
    )
    placeholder = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )[0]
    translator, calls = _translator(
        tmp_path,
        (
            _record("蜃境状态", "Mirage", category="weapon"),
            _record("幼年长离的幻影", "Young Changli's Mirage", category="weapon"),
        ),
        (f"状态：幻影{placeholder}",),
        en_zh_soft_all=True,
    )
    assert "幻影" in _translate_protected(translator, source).render()
    assert len(calls) == 1


def test_a_split_full_name_does_not_hide_an_independent_occurrence(tmp_path):
    # The first Fusion is a fragment of the split Fusion Cube and is withdrawn;
    # the last one is independent and untranslated, so it is still reported
    # and repaired.
    source = ProtectedText(
        ("The ", "Fusion", " Cube boosts Fusion."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("热熔", "Fusion", category="weapon"),
            _record("聚变魔方", "Fusion Cube", category="weapon"),
        ),
        (
            f"这个{placeholders[0]}聚变魔方{placeholders[1]}增强了。",
            f"这个{placeholders[0]}聚变魔方{placeholders[1]}增强了热熔。",
        ),
        en_zh_soft_all=True,
    )
    assert "热熔" in _translate_protected(translator, source).render()
    assert len(calls) == 2
    assert "- Fusion (official: 热熔)" in calls[1]["messages"][0]["content"]


def _offer_kb(translator, surface: str, zh: str) -> None:
    """Replace only knowledge retrieval, keeping the request's real spans."""

    def retrieve(prepared_text: str, **_kwargs) -> DomainKnowledgeCandidatesResult:
        return DomainKnowledgeCandidatesResult(
            candidates=(_offered(prepared_text, surface, zh),),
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

    # An independent short occurrence is repaired: the repair prompt names it,
    # so the one call above is the exemption and not a silent no-op.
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
    repair_system = calls[1]["messages"][0]["content"]
    assert "- Prism (official: 棱镜)" in repair_system
    assert "- Prisms (official:" not in repair_system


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


def test_a_split_kb_name_accepts_any_admitted_translation(tmp_path):
    # One English name, two official entries with different ids. The first
    # answer may use either one: a request that gave both must not demand the
    # other, and a request that gave none names them on a single repair line.
    source = ProtectedText(
        ("", "Energy", " Hub stands."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    candidates = (
        _offered(
            "Energy Hub stands.", "Energy Hub", "能源中心", entity_id="area:1505"
        ),
        _offered(
            "Energy Hub stands.", "Energy Hub", "蓄能中枢", entity_id="area:3207"
        ),
    )

    def offer(translator) -> None:
        def retrieve(
            _prepared_text: str, **_kwargs
        ) -> DomainKnowledgeCandidatesResult:
            return DomainKnowledgeCandidatesResult(
                candidates=candidates, knowledge_revision=None
            )

        translator.retrieve_domain_knowledge_with_revision = retrieve

    translator, calls = _translator(
        tmp_path,
        (),
        (f"{placeholders[0]}能源中心{placeholders[1]}矗立着。",),
        en_zh_soft_all=True,
    )
    offer(translator)
    assert _translate_protected(translator, source).render() == (
        "<b>能源中心</b>矗立着。"
    )
    assert len(calls) == 1

    translator, calls = _translator(
        tmp_path,
        (),
        (
            f"{placeholders[0]}能量枢纽{placeholders[1]}矗立着。",
            f"{placeholders[0]}蓄能中枢{placeholders[1]}矗立着。",
        ),
        en_zh_soft_all=True,
        name="post-verify-kb-alternatives.db",
    )
    offer(translator)
    assert _translate_protected(translator, source).render() == (
        "<b>蓄能中枢</b>矗立着。"
    )
    assert len(calls) == 2
    defect_lines = [
        line
        for line in calls[1]["messages"][0]["content"].splitlines()
        if line.startswith("- Energy Hub (official:")
    ]
    assert defect_lines == [
        "- Energy Hub (official: 能源中心, 蓄能中枢)"
    ]


def test_a_split_fragment_surface_is_not_demanded_as_its_longer_name():
    # The prompt offers "Energy Hub" as part of the longer official name for
    # the model to accept or reject, so a tag-split occurrence of that
    # fragment must not demand the longer name's Chinese; a complete name
    # still does.
    source = "Energy Hub stands."
    boundaries = (0, 6)
    complete = _offered(source, "Energy Hub", "能源中心")
    fragment = dataclasses.replace(complete, en="Energy Hub Core")

    demanded = _offered_expected_terms(source, (), boundaries, (complete,))
    assert [(term.surface, term.targets) for term in demanded] == [
        ("Energy Hub", ("能源中心",))
    ]
    assert _offered_expected_terms(source, (), boundaries, (fragment,)) == ()


def test_each_position_is_judged_on_its_own_longer_name(tmp_path):
    # One short surface at two positions: the first is covered by an offered
    # knowledge-base name, the second by a name the tag split. Neither covers
    # the other position, so the two kinds of evidence must be combined per
    # position, not as two whole-term alternatives.
    source = ProtectedText(
        ("Fusion Burst and ", "Fusion", " Cube."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("热熔", "Fusion", category="weapon"),
            _record("聚变魔方", "Fusion Cube", category="weapon"),
        ),
        (f"聚变爆发和{placeholders[0]}聚变魔方{placeholders[1]}。",),
        en_zh_soft_all=True,
    )
    _offer_kb(translator, "Fusion Burst", "聚变爆发")

    assert _translate_protected(translator, source).render() == (
        "聚变爆发和<b>聚变魔方</b>。"
    )
    assert len(calls) == 1


def test_a_delivered_complete_name_is_not_forced_to_change(tmp_path):
    # Two complete names for the same English span: 热熔方块 is compatible
    # with the fragment (热熔) and 聚变魔方 is not. The answer delivered the
    # second, a legitimate official name: demanding the fragment would force
    # it to change, so it is withdrawn even though a compatible name exists.
    source = ProtectedText(
        ("News: ", "Fusion", " Cube."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("热熔", "Fusion", category="weapon"),
            _record("热熔方块", "Fusion Cube", category="weapon"),
            _record("聚变魔方", "Fusion Cube", category="weapon"),
        ),
        (f"新闻：{placeholders[0]}聚变魔方{placeholders[1]}。",),
        en_zh_soft_all=True,
    )

    assert "聚变魔方" in _translate_protected(translator, source).render()
    assert len(calls) == 1


def test_a_compatible_complete_name_keeps_the_fragment_requirement(tmp_path):
    # Not every complete name conflicts with the fragment (热熔方块 contains
    # 热熔), and none is delivered: the fragment stays a requirement and the
    # repair may still add it.
    source = ProtectedText(
        ("News: ", "Fusion", " Cube."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("热熔", "Fusion", category="weapon"),
            _record("热熔方块", "Fusion Cube", category="weapon"),
            _record("聚变魔方", "Fusion Cube", category="weapon"),
        ),
        (
            f"新闻：{placeholders[0]}魔法方块{placeholders[1]}。",
            f"新闻：{placeholders[0]}热熔方块{placeholders[1]}。",
        ),
        en_zh_soft_all=True,
    )

    assert "热熔方块" in _translate_protected(translator, source).render()
    assert len(calls) == 2


def _reference_only_record(zh: str, en: str, key: str) -> TermRecord:
    """A derived name row: its surfaces are references, never hard locks."""
    return TermRecord(
        category="term",
        source_file="BinData/role/roletag.json",
        source_id=key,
        text_key=key,
        zh=zh,
        en=en,
    )


def test_a_reference_only_full_name_still_withdraws_a_fragment(tmp_path):
    # The complete name is reference-only (a derived row), so it is optional
    # guidance; the withdrawal side must still see it, or a correctly
    # translated name gets repaired into the literal short fragment.
    source = ProtectedText(
        ("Lamplight in ", "Mirage", " glows."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("蜃境状态", "Mirage", category="resonator"),
            _reference_only_record("灯影", "Lamplight in Mirage", "fixture:ro:1"),
        ),
        (f"{placeholders[0]}灯影{placeholders[1]}发光。",),
        en_zh_soft_all=True,
    )

    assert "灯影" in _translate_protected(translator, source).render()
    assert len(calls) == 1


def test_a_delivered_dictionary_name_withdraws_the_kb_alternative(tmp_path):
    # The KB's complete name differs from the dictionary's, and the answer used
    # the dictionary's official translation. At the same complete position a
    # delivered official name must not be forced to change.
    source = ProtectedText(
        ("", "Gang", " Member."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("帮派", "Gang", category="weapon"),
            _record("帮派成员", "Gang Member", category="weapon"),
        ),
        (f"{placeholders[0]}帮派成员{placeholders[1]}。",),
        en_zh_soft_all=True,
    )
    _offer_kb(translator, "Gang Member", "帮派打手")

    assert "帮派成员" in _translate_protected(translator, source).render()
    assert len(calls) == 1


def test_the_soft_all_switch_keeps_the_dictionary_review(tmp_path):
    # With the switch off the request goes back to the dictionary review even
    # when this segment happens to have no hard lock: the fragment is a
    # resonator reference, while the complete name is a weapon hard lock on the
    # joined text, so the joined-text withdrawal cannot see it. Routing by the
    # segment's locks here would build request evidence and repair.
    source = ProtectedText(
        ("We talked about ", "Reminiscence", ": Denia."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    translator, calls = _translator(
        tmp_path,
        (
            _record("追忆状态", "Reminiscence", category="resonator"),
            _record("共鸣回响·达妮娅", "Reminiscence: Denia", category="weapon"),
        ),
        (f"我们聊到了{placeholders[0]}共鸣回响{placeholders[1]}·达妮娅。",),
        en_zh_soft_all=False,
    )

    final = _translate_protected(translator, source)
    assert "共鸣回响" in final.render() and "达妮娅" in final.render()
    assert len(calls) == 1


# --- Conditional term-review repair ------------------------------------------
#
# A pure missing-term defect set with the request's own term evidence open may
# keep the draft: the repair restates the reference as guidance instead of
# ordering a substitution. Every other defect set keeps the original request.


def test_a_pure_missing_term_gets_the_conditional_review(tmp_path):
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"),),
        ("共鸣者出现了。", "今汐出现了。"),
        en_zh_soft_all=True,
    )

    assert _translate(translator, "The Resonator Jinhsi appears.") == "今汐出现了。"
    assert len(calls) == 2
    repair_system = calls[1]["messages"][0]["content"]
    assert "They are guidance, not confirmed errors." in repair_system
    assert "- Jinhsi (official: 今汐)" in repair_system
    assert "A deterministic checker flagged these defects" not in repair_system


def test_the_term_review_keeps_an_ordinary_meaning_and_counts_it_retained(tmp_path):
    draft = "架子上的那面镜子落灰了。"
    translator, calls = _translator(
        tmp_path,
        (_record("棱镜", "Prism", category="weapon"),),
        (draft,),
        en_zh_soft_all=True,
    )

    result, trace = _traced(
        translator,
        lambda: translator.translate_async(
            "The Prism on the shelf is dusty.", to_chinese=True
        ),
    )

    assert result == draft
    assert len(calls) == 2
    assert "They are guidance, not confirmed errors." in calls[1]["messages"][0]["content"]
    assert trace.post_verify_repair_attempts == 1
    assert trace.post_verify_repair_succeeded == 0
    assert trace.post_verify_repair_retained == 1


def test_a_term_review_without_a_strict_improvement_falls_back_to_the_draft(tmp_path):
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"),),
        ("她出现了。", "他出现了。"),
        en_zh_soft_all=True,
    )

    result, trace = _traced(
        translator,
        lambda: translator.translate_async("Jinhsi appears.", to_chinese=True),
    )

    assert result == "她出现了。"
    assert len(calls) == 2
    assert trace.post_verify_repair_attempts == 1
    assert trace.post_verify_repair_succeeded == 0
    assert trace.post_verify_repair_retained == 0


def test_a_mixed_defect_set_keeps_the_original_repair_request(tmp_path):
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"),),
        ("她造成了伤害。", "今汐造成了 350 点伤害。"),
        en_zh_soft_all=True,
    )

    assert _translate(translator, "Jinhsi dealt 350 damage.") == "今汐造成了 350 点伤害。"
    assert len(calls) == 2
    repair_system = calls[1]["messages"][0]["content"]
    assert "A deterministic checker flagged these defects" in repair_system
    assert "They are guidance, not confirmed errors." not in repair_system


def test_the_protected_term_review_counts_an_unchanged_answer_as_retained(tmp_path):
    source = ProtectedText(
        ("", "Jinhsi appears.", ""),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    placeholders = re.findall(
        r"__WUWA_HTML_[0-9a-f]{16}_\d{4}__", source.for_model()
    )
    draft = f"{placeholders[0]}她出现了。{placeholders[1]}"
    translator, calls = _translator(
        tmp_path,
        (_record("今汐", "Jinhsi"),),
        (draft,),
        en_zh_soft_all=True,
    )

    final, trace = _traced(
        translator,
        lambda: translator.translate_protected_async(source, to_chinese=True),
    )

    assert final.render() == "<b>她出现了。</b>"
    assert len(calls) == 2
    assert "They are guidance, not confirmed errors." in calls[1]["messages"][0]["content"]
    assert trace.post_verify_repair_attempts == 1
    assert trace.post_verify_repair_succeeded == 0
    assert trace.post_verify_repair_retained == 1
