"""Deterministic post-verify check and its one bounded corrective call.

The checker is ``review-v2`` plus Layer-1 structure checks. Only a
high-confidence defect earns a retry, the retry is one minimal call, and an
answer that does not strictly improve is thrown away so a valid draft can
never become a failure.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.models import TermRecord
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


def _translator(tmp_path, records, answers, *, post_verify_repair=True, en_zh_soft_all=False):
    path = tmp_path / "post-verify.db"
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
