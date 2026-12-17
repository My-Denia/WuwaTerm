"""Paired inline tags are a delivery condition, not a repair hint.

The shared kernel decides whether a source's valid paired tags survive in the
answer (``paired_tag_integrity``); these tests pin the Python policy around it:
no tag never reaches the kernel, a broken pair is never delivered, one
corrective call may fix it in either direction, and a valid draft is still
returned when the repair finds only term or number defects.
"""

from __future__ import annotations

import asyncio

import pytest

from tests._product_test_helpers import ScriptedLlm, enable_llm_env
from tests.conftest import make_terms_db
from wuwaterm import native_kernel
from wuwaterm.llm_transport import LLMTranslationError
from wuwaterm.models import TermRecord
from wuwaterm.protected_text import ProtectedStructure, ProtectedText
from wuwaterm.sentence import SentenceTranslator, _structure_message
from wuwaterm.structural_checks import StructureFinding, StructureSpan
from wuwaterm.translation_plan import (
    INLINE_TAG_INSTRUCTION,
    TranslationPlan,
    build_translation_prompt,
)

SOURCE_TAGGED = "暮色里，<te href=123>旧灯塔</te>亮着。"


@pytest.fixture(autouse=True)
def _llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    enable_llm_env(monkeypatch)
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_ZH_EN", "omit")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_EN_ZH", "omit")


def _scripted_integrity(monkeypatch: pytest.MonkeyPatch, *answers):
    """Patch the kernel answer and record every call the wrapper makes.

    Patching ``native_kernel`` (not the wrapper) leaves the wrapper's own
    no-tag short circuit in place, so ``calls`` proves whether a tag-less
    source reached the kernel at all.
    """
    calls: list[tuple[str, str]] = []
    scripted = list(answers)

    def fake(source: str, target: str) -> bool | None:
        calls.append((source, target))
        return scripted[min(len(calls) - 1, len(scripted) - 1)]

    monkeypatch.setattr(native_kernel, "paired_tag_integrity", fake, raising=False)
    return calls


def _translator(
    tmp_path, answers, *, records=(), post_verify_repair=True, en_zh_soft_all=False
):
    db_path = make_terms_db(tmp_path / "terms.db", records)
    llm = ScriptedLlm(*answers)
    translator = SentenceTranslator(
        db_path,
        en_zh_soft_all=en_zh_soft_all,
        post_verify_repair=post_verify_repair,
        llm_transport=llm.transport,
    )
    return translator, llm


def _translate(translator, text, *, to_chinese, propagate_errors=True):
    async def run():
        try:
            return await translator.translate_async(
                text,
                to_chinese=to_chinese,
                propagate_errors=propagate_errors,
            )
        finally:
            await translator.aclose()

    return asyncio.run(run())


# --------------------------------------------------------------------------
# Prompt: the instruction exists only for a source that carries tags
# --------------------------------------------------------------------------


def _plan(source: str) -> TranslationPlan:
    return TranslationPlan(
        source_text=source,
        prepared_text=source,
        locked_text=source,
        locks=(),
        references=(),
        to_chinese=False,
    )


def test_source_tag_instruction_lists_the_tags_and_stays_out_of_untagged_prompts():
    tagged = build_translation_prompt(_plan(SOURCE_TAGGED)).messages[0]["content"]
    assert INLINE_TAG_INSTRUCTION in tagged
    assert "Source tags: <te href=123>, </te>" in tagged
    assert "around the translation of the text it encloses" in tagged

    plain = build_translation_prompt(_plan("暮色里，灯塔亮着。")).messages[0]["content"]
    assert "Visible inline tags" not in plain
    assert "Source tags:" not in plain


# --------------------------------------------------------------------------
# The kernel is not reached without a tag, even through the delivery check
# --------------------------------------------------------------------------


def test_no_tags_never_reaches_the_tag_kernel(monkeypatch, tmp_path):
    calls = _scripted_integrity(monkeypatch, False)
    translator, llm = _translator(tmp_path, ("The lighthouse is lit.",))

    assert _translate(translator, "灯塔亮着。", to_chinese=False) == (
        "The lighthouse is lit."
    )
    assert llm.calls == 1
    assert calls == []


# --------------------------------------------------------------------------
# zh->en: one tag-only repair, and never a success without the pair
# --------------------------------------------------------------------------


def test_zh_en_tag_loss_gets_one_tag_only_repair(monkeypatch, tmp_path):
    calls = _scripted_integrity(monkeypatch, False, True)
    translator, llm = _translator(
        tmp_path,
        (
            "At dusk, the old lighthouse is lit.",
            "At dusk, <te href=123>the old lighthouse</te> is lit.",
        ),
    )

    assert _translate(translator, SOURCE_TAGGED, to_chinese=False) == (
        "At dusk, <te href=123>the old lighthouse</te> is lit."
    )
    assert llm.calls == 2
    assert len(calls) == 3
    repair_system = llm.system(1)
    assert "exactly as many occurrences" in repair_system
    assert "never collapse repeated tags to one" in repair_system
    assert "change nothing else" in repair_system
    assert "missing official term" not in repair_system


def test_zh_en_repair_names_the_source_tag_counts(monkeypatch, tmp_path):
    # A repeated tag is legitimate: two identical <te> pairs must be reported as
    # two, never collapsed to one by the repair wording.
    _scripted_integrity(monkeypatch, False, True)
    source = "甲说：<te href=1>乙</te>和<te href=1>丙</te>。"
    translator, llm = _translator(
        tmp_path,
        (
            "Jia said: <te href=1>Yi</te> and Bing.",
            "Jia said: <te href=1>Yi</te> and <te href=1>Bing</te>.",
        ),
    )

    assert _translate(translator, source, to_chinese=False) == (
        "Jia said: <te href=1>Yi</te> and <te href=1>Bing</te>."
    )
    repair_system = llm.system(1)
    assert "<te href=1>×2" in repair_system
    assert "</te>×2" in repair_system
    assert "exactly once" not in repair_system


def test_zh_en_tag_loss_is_never_delivered_when_repair_is_off(monkeypatch, tmp_path):
    calls = _scripted_integrity(monkeypatch, False)
    translator, llm = _translator(
        tmp_path,
        ("At dusk, the old lighthouse is lit.",),
        post_verify_repair=False,
    )

    with pytest.raises(LLMTranslationError) as excinfo:
        _translate(translator, SOURCE_TAGGED, to_chinese=False)
    assert excinfo.value.reason == "invalid_response"
    assert excinfo.value.diagnostic.detail == "missing_placeholder"
    assert llm.calls == 1
    assert len(calls) == 1


def test_zh_en_repair_that_leaves_tags_broken_is_not_delivered(monkeypatch, tmp_path):
    _scripted_integrity(monkeypatch, False)
    translator, llm = _translator(
        tmp_path,
        (
            "At dusk, the old lighthouse is lit.",
            "At dusk, the old lighthouse shines.",
        ),
    )

    with pytest.raises(LLMTranslationError) as excinfo:
        _translate(translator, SOURCE_TAGGED, to_chinese=False)
    assert excinfo.value.reason == "invalid_response"
    assert llm.calls == 2


def test_zh_en_valid_draft_with_a_term_defect_is_not_killed(monkeypatch, tmp_path):
    # A term miss is repair material, never a delivery failure: the kernel says
    # the tags are intact, the retry does not improve the term, and the draft
    # still comes back.
    _scripted_integrity(monkeypatch, True)
    translator, llm = _translator(
        tmp_path,
        ("共鸣者出现了。", "共鸣者又出现了。"),
        records=(TermRecord("resonator", "fixture", "1", "1", "今汐", "Jinhsi"),),
        en_zh_soft_all=True,
    )

    assert _translate(translator, "The Resonator Jinhsi appears.", to_chinese=True) == (
        "共鸣者出现了。"
    )
    assert llm.calls == 2


# --------------------------------------------------------------------------
# en->zh: the existing post-verify call carries the tag criterion too
# --------------------------------------------------------------------------


def test_en_zh_tag_damage_joins_the_post_verify_repair(monkeypatch, tmp_path):
    _scripted_integrity(monkeypatch, False, True)
    translator, llm = _translator(
        tmp_path,
        (
            "暮色里，<color=Red>灯</color>亮着。",
            "暮色里，<color=Red>灯塔</color>闪烁着。",
        ),
    )

    assert _translate(
        translator, "暮色里，<color=Red>灯塔</color>亮着。", to_chinese=True
    ) == "暮色里，<color=Red>灯塔</color>闪烁着。"
    assert llm.calls == 2
    assert "inline_tag_integrity" in llm.system(1)


# --------------------------------------------------------------------------
# Protected path: structural placeholders are not body tags, visible tags are
# --------------------------------------------------------------------------


def test_protected_structural_placeholders_are_not_body_tags(monkeypatch, tmp_path):
    calls = _scripted_integrity(monkeypatch, False)
    translator, _llm = _translator(tmp_path, ())

    async def echo(locked_text, *_args, **_kwargs):
        return locked_text

    monkeypatch.setattr("wuwaterm.sentence._call_llm_async", echo)
    protected = ProtectedText(
        ("暮色里，", "亮着。", ""),
        (ProtectedStructure("<b>", ""), ProtectedStructure("</b>", "")),
    )

    async def run():
        try:
            return await translator.translate_protected_async(
                protected, to_chinese=False
            )
        finally:
            await translator.aclose()

    result = asyncio.run(run())
    assert result.render() == "暮色里，<b>亮着。</b>"
    assert calls == []


def test_protected_visible_tag_loss_is_not_delivered(monkeypatch, tmp_path):
    _scripted_integrity(monkeypatch, False)
    translator, _llm = _translator(tmp_path, ())

    async def untagged(_locked_text, *_args, **_kwargs):
        return "At dusk, the old lighthouse is lit."

    monkeypatch.setattr("wuwaterm.sentence._call_llm_async", untagged)
    protected = ProtectedText((SOURCE_TAGGED,), ())

    async def run():
        try:
            return await translator.translate_protected_async(
                protected, to_chinese=False
            )
        finally:
            await translator.aclose()

    with pytest.raises(LLMTranslationError) as excinfo:
        asyncio.run(run())
    assert excinfo.value.reason == "invalid_response"


# --------------------------------------------------------------------------
# Long text: the reassembled document is the delivery unit
# --------------------------------------------------------------------------


class _EchoLengthTranslator:
    """Stands in for SentenceTranslator in ``_translate_long_plain_text``."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.seen: list[str] = []

    async def translate_async(self, text, **_kwargs):
        self.seen.append(text)
        return self.reply


def _long_text() -> str:
    return ("暮色里，<color=Red>旧灯塔</color>亮着。" + "风" * 900) * 3


def test_long_text_tag_loss_fails_the_whole_document(monkeypatch):
    import wuwaterm.application as app_mod

    calls = _scripted_integrity(monkeypatch, False)
    translator = _EchoLengthTranslator("The wind is quiet.")
    text = _long_text()

    outcome = asyncio.run(
        app_mod._translate_long_plain_text(  # type: ignore[arg-type]
            translator, text, to_chinese=False
        )
    )
    assert outcome.kind == app_mod.KIND_ERROR
    assert outcome.error_code == app_mod.ERROR_LLM_UNAVAILABLE
    # The delivery check runs once, on the reassembled text rather than on a
    # fragment; the fake translator bypasses the per-segment acceptance.
    assert len(calls) == 1
    assert calls[0][0] == text


def test_long_text_with_intact_tags_still_delivers(monkeypatch):
    import wuwaterm.application as app_mod

    calls = _scripted_integrity(monkeypatch, True)
    translator = _EchoLengthTranslator("The wind is quiet.")

    outcome = asyncio.run(
        app_mod._translate_long_plain_text(  # type: ignore[arg-type]
            translator, _long_text(), to_chinese=False
        )
    )
    assert outcome.kind == app_mod.KIND_LLM
    assert len(calls) == 1


# --------------------------------------------------------------------------
# The repair line must not ask a repeated tag to appear once
# --------------------------------------------------------------------------


def test_tag_repair_lines_use_the_source_count_not_once():
    unbalanced = StructureFinding(
        "placeholder_unexpected", target_span=StructureSpan(0, 5, "</te>")
    )
    tag_line = _structure_message(unbalanced)
    assert "exactly once" not in tag_line
    assert "as often as the source writes it" in tag_line
    assert "do not collapse tags the source repeats" in tag_line

    template = StructureFinding(
        "placeholder_unexpected", target_span=StructureSpan(0, 3, "{0}")
    )
    assert "keep each exactly once" in _structure_message(template)


# --------------------------------------------------------------------------
# The agreed kernel contract (runs once the Rust worktree provides it)
# --------------------------------------------------------------------------


@pytest.mark.skipif(
    not hasattr(native_kernel, "paired_tag_integrity"),
    reason="paired_tag_integrity is supplied by the Rust kernel worktree",
)
def test_native_paired_tag_integrity_contract():
    check = native_kernel.paired_tag_integrity
    # No tag / no valid pair: nothing to judge.
    assert check("甲", "A") is None
    assert check("a < b > c", "a < b > c") is None
    # Preserved, lost and mismatched attribute.
    assert check("<te href=1>甲</te>", "<te href=1>A</te>") is True
    assert check("<te href=1>甲</te>", "A") is False
    assert check("<te href=1>甲</te>", "<te href=2>A</te>") is False
    # Repeated tags keep their multiplicity.
    source = "<te href=1>甲</te><te href=1>乙</te>"
    assert check(source, "<te href=1>A</te><te href=1>B</te>") is True
    assert check(source, "<te href=1>A</te>") is False
    # Complete sibling subtrees may swap; a subtree may not become a sibling.
    assert check("<b>甲</b><i>乙</i>", "<i>乙</i><b>甲</b>") is True
    assert check("<b>甲<i>乙</i></b>", "<b>甲</b><i>乙</i>") is False
