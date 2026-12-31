"""Reference admission and prompt scoping on TermReference/TermOccurrence (MY-18 / MY-380).

The dictionary can offer several official pairs for one surface, a soft casing
of a derived name, and occurrence ranges for an admitted one-character name.
All three are opt-in per request: a sentence that needs none of them must reach
the model carrying the exact prompt bytes it carried ahead of these mechanisms.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

import httpx
import pytest

from tests._product_test_helpers import enable_llm_env, lowercase_pairs_json
from wuwaterm.application import (
    KIND_EXACT,
    ProtectedStructure,
    ProtectedText,
    TranslationJob,
    lookup_official_collisions,
    translate_request_async,
)
from wuwaterm.constants import LOWERCASE_ENGLISH_PAIRS_KEY
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.models import TermEntry, TermRecord
from wuwaterm.sentence import (
    SentenceTranslator,
    TRANSLATION_UNAVAILABLE_NOTICE,
    LLMTranslationError,
    _call_llm_async_with_client,
)
from wuwaterm.term_classification import (
    generic_speaker_label_sources,
    generic_speaker_system_label_sources,
)
from wuwaterm.term_preparation import (
    TermOccurrence,
    TermReference,
    format_scoped_reference_lines,
    references_need_scope_instruction,
    validated_reference_ranges,
)
from wuwaterm.translation_plan import (
    CONTEXTUAL_REFERENCE_INSTRUCTION,
    DOMAIN_KNOWLEDGE_HEADER,
    DOMAIN_KNOWLEDGE_INSTRUCTION,
    SCOPED_REFERENCE_HEADER,
    SCOPED_REFERENCE_INSTRUCTION,
    UNTRUSTED_SOURCE_INSTRUCTION,
    ZH_EN_ARTICLE_HINT,
)


def _service(tmp_path, records, metadata=(), transport=None):
    path = tmp_path / "sentence-refs.db"
    with connect(path) as conn:
        initialize(conn)
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (("schema_version", "synthetic-v1"), ("source_commit", "fixture"), *metadata),
        )
        insert_records(conn, records)
        conn.commit()
    return SentenceTranslator(path, llm_transport=transport)


def _record(zh: str, en: str, category: str = "resonator", table: str = "a") -> TermRecord:
    return TermRecord(
        category=category,
        source_file=f"{table}.json",
        source_id=f"{table}:{zh}:{en}",
        text_key=f"{table}:{zh}:{en}",
        zh=zh,
        en=en,
    )


def _lock(translator, text: str, *, to_chinese: bool):
    return translator._lock_terms_with_references(
        translator.prepare_text(text),
        to_chinese=to_chinese,
        allow_plural_inflection=to_chinese,
        allow_nfkc_spelling=True,
    )


def _lock_paragraphs(translator, text: str, *, to_chinese: bool = False, single_newline_paragraphs=None):
    """Lock a request whose paragraph breaks the caller kept (or folded) itself."""
    options = {} if single_newline_paragraphs is None else {"single_newline_paragraphs": single_newline_paragraphs}
    return translator._lock_terms_with_references(
        translator.prepare_text(text),
        to_chinese=to_chinese,
        allow_plural_inflection=to_chinese,
        allow_nfkc_spelling=True,
        **options,
    )


def _prompt(locked, *, to_chinese: bool = False, context=None, html_mode: bool = False) -> str:
    """The system prompt this lock produces on the wire."""
    options: dict = {"html_mode": True} if html_mode else {"references": locked.references}
    if context is not None:
        options["context"] = context
    return _system_prompt(locked_text=locked.locked_text, locks=locked.locks, to_chinese=to_chinese, **options)


def _item(zh: str, en: str, number: int | str) -> TermRecord:
    return TermRecord("item", "BinData/item/iteminfo.json", f"tier-base:{number}", f"tier-base:{number}", zh, en)


def _location(zh: str, en: str, key: str) -> TermRecord:
    return TermRecord("location", "Textmaps/multi_text/MultiText.json", key, key, zh, en)


ACADEMIA_HALL = _location("教学楼", "Academia Hall", "Area_41043_Title")
RABELLE_COLLEGE = _location("拉贝尔学部", "Rabelle College", "Area_41037_Title")
ENERGY_CORE = _item("能源核心", "Energy Core", 43020001)
SEALED_TUBE = _item("密音筒", "Sealed Tube", 36000001)
TUNER_ITEM = _item("调谐器", "Tuner", 36000011)


def _reference(source: str, zh: str, en: str, category: str, spans, *, origin: str = "dictionary",
               reason: str = "contextual") -> TermReference:
    """A reference whose occurrences sit at ``spans`` in one segment."""
    return TermReference(
        source,
        zh,
        en,
        category,
        occurrences=tuple(TermOccurrence(start, end, source, 0, start, end) for start, end in spans),
        origin=origin,
        reason=reason,
    )


def _stem_reference(positions) -> TermReference:
    """A 变奏 skill stem scoped to its own admitted occurrences."""
    return _reference("变奏", "变奏技能", "Intro Skill", "core_term", tuple((p, p + 2) for p in positions),
                      origin="scoped_skill_stem", reason="local_skill_action")


@pytest.fixture(autouse=True)
def _llm_env(monkeypatch):
    # The transport takes its endpoint from the environment. No request here
    # leaves the process: a mock transport replies to each one.
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "http://127.0.0.1:4000/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "test-model")


def _system_prompt(**kwargs) -> str:
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content.decode())
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": " ok "}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await _call_llm_async_with_client(client, **kwargs)
        return seen["body"]["messages"][0]["content"]

    return asyncio.run(go())


# The pre-admission prompt, byte for byte: the four blocks every model request
# already carried, with no scope explanation and no occurrence ranges.
_PLAIN_PROMPT_ZH_EN = (
    "Translate Chinese into English. Unknown names may be translated naturally or kept as written. "
    + UNTRUSTED_SOURCE_INSTRUCTION
    + "Return English only.\n"
    + "\n"
    + CONTEXTUAL_REFERENCE_INSTRUCTION
    + ZH_EN_ARTICLE_HINT
    + "Dictionary term references:\n今汐 = Jinhsi"
)


def test_plain_references_keep_the_prompt_bytes_unchanged(tmp_path):
    # One surface, one meaning, two tables: the reference list is one line and
    # the prompt gains neither the scope explanation nor occurrence ranges.
    translator = _service(
        tmp_path,
        (
            _record("今汐", "Jinhsi", table="a"),
            _record("今汐", "Jinhsi", table="b"),
            _record("今汐", "Jinhsi", category="speaker", table="c"),
        ),
    )

    locked = _lock(translator, "今汐登场。", to_chinese=False)

    assert tuple(ref.as_tuple() for ref in locked.references) == (
        ("今汐", "今汐", "Jinhsi", "resonator"),
    )
    assert references_need_scope_instruction(locked.references) is False
    assert (
        validated_reference_ranges(
            locked.locked_text, locked.references, to_chinese=False
        )
        == []
    )
    prompt = _prompt(locked)
    assert prompt == _PLAIN_PROMPT_ZH_EN


def test_one_character_name_scopes_its_occurrences(tmp_path):
    translator = _service(tmp_path, (_record("椿", "Camellya"),))

    locked = _lock(translator, "欢迎椿来到。", to_chinese=False)

    assert tuple(ref.as_tuple() for ref in locked.references) == (
        ("椿", "椿", "Camellya", "resonator"),
    )
    ref = locked.references[0]
    assert ref.origin == "dictionary"
    assert ref.reason == "single_char_name_mention"
    assert ref.occurrences == (
        TermOccurrence(
            start=2, end=3, matched_text="椿", segment_index=0, model_start=2, model_end=3
        ),
    )
    assert references_need_scope_instruction(locked.references) is True
    prompt = _prompt(locked)
    assert SCOPED_REFERENCE_INSTRUCTION in prompt
    assert SCOPED_REFERENCE_HEADER in prompt
    assert "Dictionary term references:\n" not in prompt
    assert "椿 = Camellya (resonator) — ONLY at: 欢迎「椿」来到。" in prompt
    assert "Reference occurrence ranges" not in prompt
    assert locked.locked_text == "欢迎椿来到。"


def test_mixed_valid_mention_and_embedded_compound_selectively_locks_only_valid_mention(
    tmp_path,
):
    translator = _service(tmp_path, (_record("椿", "Camellya"),))

    locked = _lock(translator, "椿的红椿蕊很强。", to_chinese=False)

    # Admitted 椿 is selectively locked in place; unadmitted 红椿蕊 stays plain
    # text and 椿 = Camellya is completely absent from the system prompt.
    assert locked.references == ()
    assert [(zh, en) for _, zh, en in locked.locks] == [("椿", "Camellya")]
    assert locked.locked_text.endswith("的红椿蕊很强。")
    assert locked.restore(locked.locked_text, to_en=True) == "Camellya的红椿蕊很强。"
    prompt = _prompt(locked)
    assert "椿" not in prompt
    assert f"{locked.locks[0][0]} = Camellya" in prompt
    assert "Dictionary term references:\n" not in prompt
    assert "Scoped term references:\n" not in prompt


def test_single_char_heart_mixed_with_ordinary_paragraphs_locks_only_admitted_mention(
    tmp_path,
):
    translator = _service(tmp_path, (_record("心", "Hsin"),))
    source = "心很重要。\n\n她的心很痛。\n\n心加入队伍。"
    locked = _lock_paragraphs(translator, source)
    assert locked.references == ()
    assert [(zh, en) for _, zh, en in locked.locks] == [("心", "Hsin")]
    assert locked.locked_text.startswith("心很重要。\n\n她的心很痛。\n\n__WUWA_TERM_")
    assert locked.restore(locked.locked_text, to_en=True) == (
        "心很重要。\n\n她的心很痛。\n\nHsin加入队伍。"
    )
    prompt = _prompt(locked)
    assert "心" not in prompt
    assert f"{locked.locks[0][0]} = Hsin" in prompt
    assert "Dictionary term references:\n" not in prompt
    assert "Scoped term references:\n" not in prompt


def test_mixed_single_char_locking_realigns_remaining_scoped_skill_coordinates(tmp_path):
    # D-003 shape: mixed 心 (admitted + unadmitted) coexists with a scoped skill
    # stem 变奏. Locking 心 must shift 变奏's model_start/model_end coordinates so
    # validated_reference_ranges and Scoped term references stay exact.
    translator = _service(
        tmp_path,
        (
            _record("心", "Hsin", category="resonator", table="res"),
            TermRecord("core_term", "BinData/skill/skilltype.json", "5", "SkillType_5_TypeName",
                       "变奏技能", "Intro Skill"),
        ),
    )
    source = "心很重要。\r\n\r\n心加入队伍，切换角色触发" + " " * 20 + "变奏入场。舞曲的变奏。"
    locked = translator._lock_terms_with_references(source, to_chinese=False)
    assert [(zh, en) for _, zh, en in locked.locks] == [("心", "Hsin")]
    assert [ref.source for ref in locked.references] == ["变奏"]
    skill_ref = locked.references[0]
    occ = skill_ref.occurrences[0]
    assert occ.start == source.index("变奏")
    assert occ.model_start is not None and occ.model_end is not None
    assert locked.locked_text[occ.model_start : occ.model_end] == "变奏"
    prompt = _prompt(locked)
    assert "心 = Hsin" not in prompt
    assert f"{locked.locks[0][0]} = Hsin" in prompt
    assert "Scoped term references:\n变奏 = Intro Skill (core_term) — ONLY at:" in prompt
    assert "| NOT at:" in prompt


def test_many_admitted_occurrences_compress_only_when_zero_raw_other_occurrences(tmp_path):
    translator = _service(tmp_path, (_record("椿", "Camellya"),))
    all_valid = "欢迎椿，找椿，看椿，带椿，选椿。"
    locked = _lock(translator, all_valid, to_chinese=False)
    # Unmixed (raw_other_count == 0): stays a contextual reference (0 locks)
    # and compresses to "(all occurrences in this text)".
    assert locked.locks == ()
    assert format_scoped_reference_lines(
        locked.locked_text, locked.references, to_chinese=False
    ) == ("椿 = Camellya (resonator) — (all occurrences in this text)",)

    # Mixed single-char (raw_other_count > 0): selectively locks all 5 admitted
    # mentions and leaves 红椿蕊 untouched with zero prompt reference leakage.
    mixed_many = "欢迎椿，找椿，看椿，带椿，选椿。红椿蕊很强。"
    locked_mixed = _lock(translator, mixed_many, to_chinese=False)
    assert len(locked_mixed.locks) == 5
    assert locked_mixed.references == ()
    assert locked_mixed.restore(locked_mixed.locked_text, to_en=True) == (
        "欢迎Camellya,找Camellya,看Camellya,带Camellya,选Camellya。红椿蕊很强。"
    )

    # Direct compression guard on format_scoped_reference_lines when a scoped
    # reference has >4 admitted occurrences plus 1 unadmitted occurrence.
    skill_text = "打变奏，打变奏，打变奏，打变奏，打变奏。舞曲的变奏。"
    positions = []
    pos = skill_text.find("变奏")
    while pos != -1:
        positions.append(pos)
        pos = skill_text.find("变奏", pos + 1)
    skill_ref = _stem_reference(positions[:-1])
    [skill_line] = format_scoped_reference_lines(
        skill_text, (skill_ref,), to_chinese=False
    )
    assert "(all occurrences in this text)" not in skill_line
    assert "ONLY at:" in skill_line
    assert "| NOT at:" in skill_line


def test_long_term_covered_occurrence_prevents_all_occurrences_compression():
    # Finding #3 regression on format_scoped_reference_lines: 5 admitted 变奏
    # skill stems + 1 变奏 covered by global 变奏技能 = Intro Skill. Even though
    # 变奏技能 is excluded from NOT at:, raw_other_count is 1, so 变奏 must keep
    # ONLY at: instead of compressing to "(all occurrences in this text)" and
    # must NOT add 变奏技能 to NOT at:.
    text = "先用变奏技能。切人变奏1，切人变奏2，切人变奏3，切人变奏4，切人变奏5。"
    global_pos = text.index("变奏技能")
    global_ref = _reference("变奏技能", "变奏技能", "Intro Skill", "core_term",
                            ((global_pos, global_pos + 4),))
    stem_positions = []
    pos = text.find("变奏", global_pos + 4)
    while pos != -1:
        stem_positions.append(pos)
        pos = text.find("变奏", pos + 1)
    assert len(stem_positions) == 5
    scoped_ref = _stem_reference(stem_positions)
    scoped_lines = format_scoped_reference_lines(
        text, (global_ref, scoped_ref), to_chinese=False
    )
    assert len(scoped_lines) == 1
    line = scoped_lines[0]
    assert line.startswith("变奏 = Intro Skill (core_term) — ONLY at: ")
    assert "(all occurrences in this text)" not in line
    assert "NOT at:" not in line


def test_single_newline_non_context_text_uses_line_level_derived_context_gate(tmp_path):
    translator = _service(
        tmp_path,
        (
            _record("共鸣者", "Resonator", category="core_term"),
            ACADEMIA_HALL,
            RABELLE_COLLEGE,
        ),
    )
    # No blank line: the non-context path (single_newline_paragraphs=True)
    # gates each non-empty line on its own, so line 1 (with 共鸣者) must not
    # admit 教学楼 on line 2, while context mode
    # (single_newline_paragraphs=False) keeps single \n in one paragraph.
    non_context = translator.prepare_text("共鸣者前往拉贝尔学部。\n我们学校的教学楼很旧。")
    assert "\n\n" not in non_context and "\n" in non_context
    locked = translator._lock_terms_with_references(
        non_context,
        to_chinese=False,
        allow_nfkc_spelling=True,
        single_newline_paragraphs=True,
    )
    sources = [ref.source for ref in locked.references]
    assert "共鸣者" in sources
    assert "拉贝尔学部" in sources
    assert "教学楼" not in sources

    # Under translation-context-v1 (single_newline_paragraphs=False), an
    # intra-paragraph single \n does NOT split the paragraph.
    intra_para = _lock_paragraphs(
        translator, "共鸣者前往\n教学楼。", single_newline_paragraphs=False
    )
    assert "教学楼" in [ref.source for ref in intra_para.references]


def test_paragraph_gated_derived_ref_with_unadmitted_occurrence_routes_to_scoped(
    tmp_path,
):
    # Finding #1 regression: when the same derived common-noun surface (or
    # soft-cased derived surface) passes paragraph gating in one paragraph and
    # fails it in another, it MUST route to Scoped term references with ONLY at
    # and NOT at — never into global Dictionary term references.
    translator = _service(
        tmp_path,
        (
            _record("共鸣者", "Resonator", category="core_term"),
            ACADEMIA_HALL,
            ENERGY_CORE,
        ),
    )

    zh_mixed = "共鸣者前往教学楼。\n\n我们学校的教学楼很旧。"
    zh_locked = _lock_paragraphs(translator, zh_mixed)
    zh_prompt = _prompt(zh_locked)
    global_block = zh_prompt.split("Dictionary term references:\n", 1)[1].split(
        "\nScoped term references:\n", 1
    )[0]
    scoped_block = zh_prompt.split("\nScoped term references:\n", 1)[1]
    assert "共鸣者 = Resonator" in global_block
    assert "教学楼" not in global_block
    assert (
        "教学楼 = Academia Hall (location) — ONLY at: 共鸣者前往「教学楼」。 | NOT at: 我们学校的「教学楼」很旧。"
        in scoped_block
    )

    # When every occurrence of 教学楼 in the text is admitted, it stays global.
    zh_all_admitted = "共鸣者前往教学楼。"
    zh_all_locked = _lock_paragraphs(translator, zh_all_admitted)
    zh_all_prompt = _prompt(zh_all_locked)
    assert "Scoped term references:\n" not in zh_all_prompt
    assert "教学楼 = Academia Hall" in zh_all_prompt

    # Same rule for derived_soft_casing in en->zh.
    from wuwaterm.application import TranslationContext

    for ordinary, admitted, gap, context in (
        ("energy  core", "energy core", "\n\n", None),
        ("ｅｎｅｒｇｙ core", "energy  core", "\r\r", TranslationContext()),
        ("energy core", "energy core", "\n", None),
        ("energy core", "energy core", "\r\n", None),
        ("energy core", "energy core", "\u2028 \t\u2029", TranslationContext()),
    ):
        en_mixed = f"\n \nThe {ordinary} of a star.{gap}A Resonator upgrades the {admitted}.\n\n"
        _, plan = translator.plan_translation(en_mixed, to_chinese=True, context=context)
        assert plan is not None
        en_prompt = _prompt(plan, to_chinese=True)
        if "Dictionary term references:\n" in en_prompt:
            global_block = en_prompt.split("Dictionary term references:\n", 1)[1].split(
                "\nExtra game terms", 1
            )[0]
            assert "energy core = " not in global_block
        assert "Extra game terms (reference only):\n" in en_prompt
        extra_block = en_prompt.split("Extra game terms (reference only):\n", 1)[1]
        assert "energy core = 能源核心 (item) — ONLY at:" in extra_block
        only, excluded = extra_block.split("| NOT at:", 1)
        assert f"「{admitted}」" in only
        assert f"「{ordinary}」" in excluded

    # A single CRLF stays inside a paragraph with context, even with outer padding.
    _, plan = translator.plan_translation(
        "\n\nThe energy core of a star.\r\nA Resonator upgrades the energy core.\n\n",
        to_chinese=True,
        context=TranslationContext(),
    )
    assert plan is not None
    assert "energy core = 能源核心" in _prompt(plan, to_chinese=True)
    assert "Scoped term references:" not in _prompt(plan, to_chinese=True)

    # The paragraph break can span visible text and a structure's context.
    protected = ProtectedText(
        ("The energy core of a star.\r", "A Resonator upgrades the energy core."),
        (ProtectedStructure("<br>", "\r"),),
    )
    locked = translator._lock_protected_terms_with_references(protected, to_chinese=True)
    scoped, = format_scoped_reference_lines(locked.locked_text, locked.references, to_chinese=True)
    only, excluded = scoped.split("| NOT at:", 1)
    assert "ONLY at:" in only and "「energy core」." in only
    assert "The 「energy core」 of a" in excluded


def test_nfkc_middle_dot_scoped_reference_passes_range_validation(tmp_path):
    # A paragraph-gated derived reference with one admitted "・" spelling and
    # one unadmitted raw "·" occurrence is promoted to the scoped block. Its
    # range check must accept the NFKC spelling instead of failing closed.
    translator = _service(
        tmp_path,
        (
            _record("漂泊者", "Rover", category="core_term"),
            TermRecord(
                "item",
                "BinData/item/iteminfo.json",
                "tier-base:1",
                "tier-base:1",
                "拾遗封装箱·拉海洛",
                "Enclosure Tank - Lahai-Roi",
            ),
        ),
    )
    source = "漂泊者看到了拾遗封装箱・拉海洛。\n\n拾遗封装箱·拉海洛很好。"
    locked = _lock_paragraphs(translator, source)
    prompt = _prompt(locked)
    assert (
        "拾遗封装箱·拉海洛 = Enclosure Tank - Lahai-Roi (item) — ONLY at: "
        "漂泊者看到了「拾遗封装箱・拉海洛」。 | NOT at: 「拾遗封装箱·拉海洛」很好。"
    ) in prompt


def test_colliding_scoped_snippets_escalate_until_strictly_disjoint():
    # Finding #2 regression: identical 6-char left/right windows must expand,
    # cross-paragraph identical texts must add [P1]/[P2], and same-paragraph
    # identical texts must add [start,end) so ONLY at and NOT at never collide.
    # 1. Same 6-char context on both sides, different full line -> window expands.
    line_text = (
        "共鸣者先释放再衔接变奏入场并打满循环。\n\n"
        "乐队先释放再衔接变奏入场并打满循环。"
    )
    pos_admitted = line_text.index("变奏")
    ref_line = _stem_reference((pos_admitted,))
    [line_out] = format_scoped_reference_lines(line_text, (ref_line,), to_chinese=False)
    only_part, not_part = line_out.split(" — ONLY at: ", 1)[1].split(" | NOT at: ", 1)
    assert only_part != not_part
    assert "共鸣者" in only_part
    assert "乐队" in not_part

    # 2. Identical text across two paragraphs -> [P1] / [P2] prefixes disambiguate.
    para_text = "直接触发变奏入场。\n\n直接触发变奏入场。"
    p1_pos = para_text.index("变奏")
    ref_para = _stem_reference((p1_pos,))
    [para_out] = format_scoped_reference_lines(para_text, (ref_para,), to_chinese=False)
    p_only, p_not = para_out.split(" — ONLY at: ", 1)[1].split(" | NOT at: ", 1)
    assert p_only != p_not
    assert p_only.startswith("[P1] ")
    assert p_not.startswith("[P2] ")

    # 3. Identical text inside the same paragraph (e.g. separated by an opaque
    # placeholder) -> exact [start,end) coordinates disambiguate.
    ph = "__WUWA_HTML_0123456789abcdef_0000__"
    same_p_collide = f"触发变奏入场{ph}触发变奏入场"
    c1 = same_p_collide.index("变奏")
    c2 = same_p_collide.rindex("变奏")
    ref_c = _stem_reference((c1,))
    [c_out] = format_scoped_reference_lines(same_p_collide, (ref_c,), to_chinese=False)
    c_only, c_not = c_out.split(" — ONLY at: ", 1)[1].split(" | NOT at: ", 1)
    assert c_only != c_not
    assert f"[{c1},{c1 + 2})" in c_only
    assert f"[{c2},{c2 + 2})" in c_not


def test_paragraph_level_official_term_context_gates_derived_and_soft_casing_references(
    tmp_path,
):
    translator = _service(
        tmp_path,
        (
            _record("共鸣者", "Resonator", category="core_term"),
            ACADEMIA_HALL,
            RABELLE_COLLEGE,
            ENERGY_CORE,
            SEALED_TUBE,
        ),
    )

    # zh->en multi-paragraph: p0 has official 共鸣者 -> 拉贝尔学部 admitted;
    # p1 is ordinary prose with no official term -> 教学楼 dropped.
    zh_multi = "共鸣者前往拉贝尔学部。\n\n我们学校的教学楼很旧。"
    zh_locked = _lock_paragraphs(translator, zh_multi)
    zh_sources = [ref.source for ref in zh_locked.references]
    assert "共鸣者" in zh_sources
    assert "拉贝尔学部" in zh_sources
    assert "教学楼" not in zh_sources

    # en->zh multi-paragraph: p0 is ordinary prose -> energy core dropped;
    # p1 has official Resonator -> sealed tubes admitted.
    en_multi = "The energy core of a star.\n\nA Resonator uses sealed tubes."
    en_locked = _lock_paragraphs(translator, en_multi, to_chinese=True)
    en_sources = [ref.source for ref in en_locked.references]
    assert "sealed tubes" in en_sources
    assert "energy core" not in en_sources


def test_embedded_character_compound_is_not_a_reference(tmp_path):
    # matcher v9: the 椿 of 红椿蕊 is a component of another word, so it is not
    # a mention at all, and the segment keeps the prompt it would have without
    # any dictionary hit.
    translator = _service(tmp_path, (_record("椿", "Camellya"),))

    locked = _lock(translator, "红椿蕊很强。", to_chinese=False)

    assert locked.references == ()
    assert references_need_scope_instruction(locked.references) is False
    assert locked.locked_text == "红椿蕊很强。"


def test_competing_official_pairs_are_alternatives_not_a_lock(tmp_path):
    # The speaker 调音师 and the derived material 调谐器 share "Tuner". Both pairs
    # reach the model and neither is forced.
    translator = _service(
        tmp_path,
        (
            _record("调音师", "Tuner", category="speaker", table="speaker"),
            TUNER_ITEM,
        ),
    )

    locked = _lock(translator, "Tuner: hold that note.", to_chinese=True)

    assert locked.locks == ()
    assert tuple(ref.as_tuple() for ref in locked.references) == (
        ("Tuner", "调音师", "Tuner", "speaker"),
        ("Tuner", "调谐器", "Tuner", "item"),
    )
    assert all(ref.reason == "ambiguous_alternative" for ref in locked.references)
    assert references_need_scope_instruction(locked.references) is True
    prompt = _prompt(locked, to_chinese=True)
    assert SCOPED_REFERENCE_INSTRUCTION in prompt
    # The speaker-label exception is part of the scoped instruction now.
    assert "use (speaker) only for a dialogue speaker label" in prompt
    assert "Reference occurrence ranges" not in prompt


def test_competing_speaker_pair_gets_the_speaker_label_rule(tmp_path):
    # ordinary-en-zh#p1: "Use a Basic Tuner first, then the Tuner." came back as
    # 调音师 because the (speaker) pair reached the model first with nothing
    # saying a speaker label is not an item. Only a surface that carries both a
    # (speaker) entry and another kind of entry earns the rule.
    translator = _service(
        tmp_path,
        (
            _record("调音师", "Tuner", category="speaker", table="speaker"),
            TUNER_ITEM,
        ),
    )

    locked = _lock(translator, "Use a Tuner first, then the Tuner.", to_chinese=True)
    prompt = _prompt(locked, to_chinese=True)

    assert "Tuner = 调音师 (speaker) / 调谐器 (item)" in prompt
    # The label exception rides inside the competing-pairs instruction, so a
    # reader of the prompt sees it in the same block.
    assert SCOPED_REFERENCE_INSTRUCTION in prompt
    assert "use (speaker) only for a dialogue speaker label" in prompt


def test_plain_references_keep_the_prompt_without_the_speaker_label_rule(tmp_path):
    # No competing (speaker) pair: speaker-only references demote to the
    # reference-only section and never trigger the competing-pair speaker rule.
    translator = _service(
        tmp_path,
        (
            _record("今汐", "Jinhsi"),
            _record("调音师", "Tuner", category="speaker", table="speaker"),
        ),
    )

    locked = _lock(translator, "今汐登场，调音师到场。", to_chinese=False)
    prompt = _prompt(locked)

    assert SCOPED_REFERENCE_INSTRUCTION not in prompt
    assert prompt == (
        "Translate Chinese into English. Unknown names may be translated naturally or kept as written. "
        + UNTRUSTED_SOURCE_INSTRUCTION
        + "Return English only.\n"
        + "\n"
        + CONTEXTUAL_REFERENCE_INSTRUCTION
        + ZH_EN_ARTICLE_HINT
        + DOMAIN_KNOWLEDGE_INSTRUCTION
        + "Dictionary term references:\n"
        "今汐 = Jinhsi\n"
        + DOMAIN_KNOWLEDGE_HEADER
        + "调音师 = Tuner\n"
    )


def test_competing_pairs_without_a_speaker_keep_the_prompt_without_the_rule(tmp_path):
    # 守岸人 carries two resonator pairs (Shorekeeper / The Shorekeeper). That is
    # a competing-pair request and still gets the alternatives instruction, but
    # no speaker is involved, so the label rule must not appear: it talks about
    # (speaker) meanings that this request does not offer.
    translator = _service(
        tmp_path,
        (
            _record("守岸人", "Shorekeeper"),
            _record("守岸人", "The Shorekeeper"),
        ),
    )

    locked = _lock(translator, "守岸人登场。", to_chinese=False)
    prompt = _prompt(locked)

    assert references_need_scope_instruction(locked.references) is True
    assert SCOPED_REFERENCE_INSTRUCTION in prompt
    assert "守岸人 = Shorekeeper (resonator) / The Shorekeeper (resonator)" in prompt
    assert "speaker)" not in prompt.split("Dictionary term references:")[-1]


def test_exact_choice_uses_original_rows_before_display_ranking_and_dedup(tmp_path):
    translator = _service(
        tmp_path,
        (
            _record("母亲", "Mother", "speaker", "a"),
            _record("母亲", "Chisa's Mother", "speaker", "b"),
            _record("杜克", "Duke", "speaker", "a"),
            _record("杜柯", "Du Ke", "speaker", "b"),
            _record("伴星任务", "Companion Stories", "core_term", "BinData/function/functioncondition"),
            _record("伴星任务", "Companion Stories", "core_term", "BinData/questtype/questmaintype"),
        ),
    )
    # Alphabetical English order is for browsing. The same localized pair
    # may have both a contextual and an established source.
    assert translator.service.lookup_exact("母亲").best.entry.en == "Chisa's Mother"
    assert translator.preferred_exact_entry("母亲").en == "Mother"
    assert translator.prepare_text("伴星任务：你好。") == "Companion Stories: 你好。"
    assert translator.preferred_exact_entry("Duke").zh == "杜克"
    assert translator.preferred_exact_entry("du  ke").zh == "杜柯"


def test_standalone_name_and_collision_hint_respect_the_same_source_pair(tmp_path):
    translator = _service(
        tmp_path,
        (
            _record("流放者", "Exile Commoner", "speaker", "speaker"),
            _record("马仔", "Exile", "speaker", "speaker"),
            _record("流放者", "Exile", "echo", "BinData/monster_Info/monsterinfo"),
            _record("风蚀", "Aero Erosion", "core_term", "BinData/role/roletag"),
            _record("风蚀", "Aero Erosion", "core_term", "Textmaps/multi_text/MultiText"),
            _record("风蚀效应", "Aero Erosion", "core_term", "term"),
        ),
    )
    service = translator.service
    for source, target in (("流放者", "Exile"), ("Exile", "流放者"), ("Aero Erosion", "风蚀效应")):
        outcome = asyncio.run(
            translate_request_async(service, translator, TranslationJob(text=source))
        )
        assert (outcome.kind, outcome.text) == (KIND_EXACT, target)

    # Direction is the language of the surface being checked.
    hits = lookup_official_collisions(
        service, [("Exile", "zh"), ("Exile", "en"), ("流放者", "zh")]
    )
    assert [(h.source, h.zh, h.en) for h in hits] == [
        ("Exile", "流放者", "Exile"),
        ("流放者", "流放者", "Exile"),
    ]
    assert translator.prepare_text("流放者：你好。") == "Exile Commoner: 你好。"
    locked = _lock(translator, "Where can I find Exile?", to_chinese=True)
    assert not locked.locks
    assert {ref.as_tuple()[1] for ref in locked.references} == {"流放者", "马仔"}


@pytest.mark.parametrize("derived_count", [1, 6])
def test_exact_translation_keeps_established_owner_across_entry_points(
    tmp_path, monkeypatch, derived_count
):
    records = [_record("调音师", "Tuner", category="speaker", table="speaker")]
    records.extend(
        TermRecord(
            category="item",
            source_file="BinData/item/iteminfo.json",
            source_id=f"tier-base:{number}",
            text_key=f"tier-base:{number}",
            zh=f"调谐器{number}",
            en="Tuner",
        )
        for number in range(derived_count)
    )
    translator = _service(tmp_path, records)
    service = translator.service
    assert service.lookup_exact("Tuner").best.entry.category == "item"

    def unexpected_model(*_args, **_kwargs):
        pytest.fail("exact translations must not call the model")

    monkeypatch.setattr("wuwaterm.sentence._call_llm_async", unexpected_model)

    assert asyncio.run(translator.translate_async("Tuner", to_chinese=True)) == "调音师"
    async_outcome = asyncio.run(
        translate_request_async(service, translator, TranslationJob(text="Tuner"))
    )
    assert (async_outcome.kind, async_outcome.text) == (KIND_EXACT, "调音师")
    results = service.lookup_exact("Tuner", limit=derived_count + 1).candidates
    assert {result.entry.zh for result in results} == {record.zh for record in records}


def test_exact_translation_keeps_a_derived_entry_when_it_is_the_only_hit(tmp_path):
    translator = _service(
        tmp_path,
        (
            _item("调谐器", "Tuner", 1),
        ),
    )
    assert asyncio.run(translator.translate_async("Tuner", to_chinese=True)) == "调谐器"


def test_soft_casing_needs_term_context_in_the_segment(tmp_path):
    # A derived base gains lowercase/uppercase spellings only where the segment
    # already references a term. Isolated ordinary prose stays prose.
    translator = _service(
        tmp_path,
        (
            SEALED_TUBE,
            _record("声骸", "Echo", category="item"),
        ),
    )

    with_context = _lock(translator, "Use the Echo to open sealed tubes.", to_chinese=True)
    assert ("sealed tubes", "密音筒", "Sealed Tube", "item") in {
        ref.as_tuple() for ref in with_context.references
    }
    soft_ref = next(ref for ref in with_context.references if ref.source == "sealed tubes")
    assert soft_ref.origin == "derived_soft_casing"
    assert soft_ref.reason == "soft_casing"
    assert references_need_scope_instruction(with_context.references) is True

    plain = _lock(translator, "The energy core of a star.", to_chinese=True)
    assert plain.references == ()
    assert references_need_scope_instruction(plain.references) is False


def test_derived_version_title_is_a_reference_not_a_lock(tmp_path):
    translator = _service(
        tmp_path,
        (
            TermRecord("core_term", "Textmaps/multi_text/MultiText.json", "Advertising_VersionTitle_34",
                       "Advertising_VersionTitle_34", "测试标题丁", "Test Title Delta"),
        ),
    )

    locked = _lock(translator, "Test Title Delta is here.", to_chinese=True)

    assert locked.locks == ()
    assert tuple(ref.as_tuple() for ref in locked.references) == (
        ("Test Title Delta", "测试标题丁", "Test Title Delta", "core_term"),
    )
    assert locked.references[0].reason == "reference_only"
    assert references_need_scope_instruction(locked.references) is False


def test_context_request_without_reference_scope_omits_the_scope_block(tmp_path):
    translator = _service(tmp_path, (_record("今汐", "Jinhsi", table="a"),))

    locked = _lock(translator, "今汐登场。", to_chinese=False)
    prompt = _prompt(locked, context=_context())

    assert SCOPED_REFERENCE_INSTRUCTION not in prompt
    assert "Reference occurrence ranges" not in prompt
    assert "Context rules" in prompt
    assert "3+1, S0R1" in prompt


class _Context:
    before = None
    precedents = ()


def _context():
    return _Context()


# The zh->en counterpart of the en->zh protocol sentence: a locked span is a
# placeholder the model has to hand back untouched, and saying so only as
# "keep all placeholders exactly unchanged" sat next to a `Locked terms:` line
# that spells out the same term's English.
_ZH_EN_PLACEHOLDER_PROTOCOL = (
    "Placeholder tokens (such as __WUWA_TERM_...__) are mandatory syntax: "
    "copy each exactly once, byte-for-byte (including inside parentheses or "
    "formulas like '(TOKEN+A+B)'); never replace one with the term listed "
    "below.\n"
)
_PLAIN_PLACEHOLDER_SENTENCE = "Keep all placeholders exactly unchanged. "
_HTML_LOCK_PLACEHOLDER_PROTOCOL = (
    "Placeholder tokens (__WUWA_TERM_...__ and __WUWA_HTML_...__) are mandatory "
    "syntax: copy each exactly once, byte-for-byte; never replace one with "
    "the term listed below.\n"
)
_PLACEHOLDER_TOKEN_RE = re.compile(r"__WUWA_TERM_[0-9a-f]{16}_[0-9]{4,}__")


def test_zh_en_locked_spans_carry_the_placeholder_protocol(tmp_path):
    # 椿的红椿蕊很强: the admitted 椿 is locked in place, so the request now
    # carries a token the model could be tempted to write as `Camellya` --
    # exactly the shape that made D-003's parenthesised team formulas fail
    # fail-closed restore on a 200 OK answer.
    translator = _service(tmp_path, (_record("椿", "Camellya"),))

    locked = _lock(translator, "椿的红椿蕊很强。", to_chinese=False)
    assert len(locked.locks) == 1
    prompt = _prompt(locked)

    assert _ZH_EN_PLACEHOLDER_PROTOCOL in prompt
    assert _PLAIN_PLACEHOLDER_SENTENCE not in prompt
    assert prompt.startswith(
        "Translate Chinese into English. Unknown names may be translated naturally or kept as written. "
        + UNTRUSTED_SOURCE_INSTRUCTION
        + "Return English only.\n"
        + _ZH_EN_PLACEHOLDER_PROTOCOL
        + "Locked terms:\n"
    )


def test_zh_en_without_locked_spans_keeps_the_plain_prompt(tmp_path):
    # The protocol sentence is paid for only by a request that carries a
    # placeholder. A plain non-locked zh->en request keeps the pre-admission
    # prompt byte for byte, which is what makes the change auditable.
    translator = _service(tmp_path, (_record("今汐", "Jinhsi"),))

    locked = _lock(translator, "今汐登场。", to_chinese=False)
    assert locked.locks == ()
    prompt = _prompt(locked)

    assert prompt == _PLAIN_PROMPT_ZH_EN
    assert _ZH_EN_PLACEHOLDER_PROTOCOL not in prompt
    assert _PLAIN_PLACEHOLDER_SENTENCE not in prompt


def test_zh_en_html_mode_keeps_its_structural_placeholder_instruction(tmp_path):
    # Markup requests carry the structural-placeholder sentence, which alone
    # governs HTML token order; with locks present they additionally carry
    # the HTML lock sentence naming both token kinds. The plain-text zh->en
    # protocol sentence (with its parenthesised-formula wording) is not used.
    translator = _service(tmp_path, (_record("椿", "Camellya"),))

    locked = _lock(translator, "椿的红椿蕊很强。", to_chinese=False)
    prompt = _prompt(locked, html_mode=True)

    assert _HTML_LOCK_PLACEHOLDER_PROTOCOL in prompt
    assert _ZH_EN_PLACEHOLDER_PROTOCOL not in prompt
    assert _PLAIN_PLACEHOLDER_SENTENCE not in prompt
    assert "copy every structural placeholder exactly once" in prompt


def test_restore_rejection_carries_its_detail_and_logs_no_source_text(
    tmp_path, caplog
):
    # D-003's actual failure: the model answered 200 OK with the official
    # English term where the token was. The answer is rejected fail-closed and
    # the diagnostic has to say which placeholder rule broke -- and how many
    # tokens it saw -- so an offline harness can tell this apart from a
    # provider timeout. Neither the log nor the diagnostic carries text.
    def expand_token(request):
        user_text = json.loads(request.content.decode())["messages"][-1]["content"]
        content = _PLACEHOLDER_TOKEN_RE.sub("Camellya", user_text)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    translator = _service(
        tmp_path,
        (_record("椿", "Camellya"),),
        transport=httpx.MockTransport(expand_token),
    )
    locked = _lock(translator, "椿的红椿蕊很强。", to_chinese=False)
    placeholder = locked.locks[0][0]
    with pytest.raises(LLMTranslationError) as excinfo:
        locked.restore("Camellya的红椿蕊很强。", to_en=True)
    assert excinfo.value.reason == "invalid_response"
    assert excinfo.value.diagnostic.detail == "missing_placeholder"
    assert excinfo.value.diagnostic.expected_count == 1
    assert excinfo.value.diagnostic.actual_count == 0

    with caplog.at_level(logging.WARNING, logger="wuwaterm.llm_transport"):
        swallowed = asyncio.run(translator.translate_async("椿的红椿蕊很强。"))

    assert swallowed == TRANSLATION_UNAVAILABLE_NOTICE
    assert "reason=invalid_response detail=missing_placeholder" in caplog.text
    assert "expected=1 actual=0" in caplog.text
    assert "椿的红椿蕊很强" not in caplog.text
    assert "Camellya的红椿蕊很强" not in caplog.text
    assert placeholder not in caplog.text


def test_generic_speaker_label_sources_require_a_listed_label_and_speaker_only_records():
    def entry(category, zh, en):
        return TermEntry(
            id=0, category=category, source_file="x.json", source_id=zh,
            text_key=zh, zh=zh, en=en, pinyin="", pinyin_abbrev="",
        )

    entries = (
        entry("speaker", "视界", "The Eye"),
        entry("speaker", "主角", "Protagonist"),
        entry("speaker", "主角", "Main Character"),
        entry("speaker", "调音师", "Tuner"),
        entry("speaker", "公告", "Notice"),
        entry("core_term", "公告", "Announcement"),
        entry("speaker", "伤痕", "Scar"),
    )
    # 视界/主角 are generic labels whose every record is a speaker row.
    # 调音师 is a speaker-only job title the curated set does not carry; 公告
    # is on the list but shares its surface with a core_term row, so only the
    # all-speaker condition keeps it out; 伤痕 is a speaker-only name that is
    # also an ordinary word.
    assert generic_speaker_label_sources(entries) == frozenset({"视界", "主角"})
    # review-v2 withholds both halves, translation references only the
    # system/interface label: 主角 is a role label and stays a soft reference.
    assert generic_speaker_system_label_sources(entries) == frozenset({"视界"})


def test_named_speaker_label_keeps_its_reference_beside_generic_labels(tmp_path):
    translator = _service(
        tmp_path,
        (
            _record("伤痕", "Scar", category="speaker", table="speaker"),
            _record("白莲", "Baizhi", category="speaker", table="speaker"),
            _record("视界", "The Eye", category="speaker", table="speaker"),
            _record("主角", "Protagonist", category="speaker", table="speaker"),
        ),
    )

    locked = _lock(
        translator,
        "漂泊者遇到了伤痕。伤痕加入了残星会。白莲在湖边。主角登场。异常视界变得模糊。",
        to_chinese=False,
    )
    # A name and a role label stay references; the system/interface label is
    # withheld from the translation prompt.
    assert {(ref.zh, ref.en) for ref in locked.references} == {
        ("伤痕", "Scar"),
        ("白莲", "Baizhi"),
        ("主角", "Protagonist"),
    }


def test_reference_uses_the_lowercase_official_sentences_use(tmp_path):
    def pairs(name: str, value: str) -> dict[str, str]:
        (tmp_path / name).mkdir()
        translator = _service(
            tmp_path / name,
            (
                _record("学生", "Student", category="speaker", table="speaker"),
                _record("今汐", "Jinhsi"),
            ),
            metadata=((LOWERCASE_ENGLISH_PAIRS_KEY, value),),
        )
        zh_en = _lock(translator, "今汐问学生。", to_chinese=False)
        # Chinese output never spells the English form, so it is left alone.
        en_zh = _lock(translator, "Jinhsi asked the Student.", to_chinese=True)
        assert ("学生", "Student") in {(ref.zh, ref.en) for ref in en_zh.references}
        formatted = translator._lock_protected_terms_with_references(
            ProtectedText(("今汐问学生。",), ()), to_chinese=False
        )
        assert formatted.references == zh_en.references
        return {ref.zh: ref.en for ref in zh_en.references}

    value = lowercase_pairs_json([("学生", "Student", 12, 2)])
    assert pairs("built", value) == {"学生": "student", "今汐": "Jinhsi"}
    # A damaged value must not stop translation.
    assert pairs("damaged", "{}") == {"学生": "Student", "今汐": "Jinhsi"}


def test_generic_speaker_label_is_not_a_reference_but_exact_hit_still_answers(
    tmp_path, monkeypatch
):
    translator = _service(
        tmp_path,
        (
            _record("视界", "The Eye", category="speaker", table="speaker"),
            _record("声骸", "Echo", category="item"),
        ),
    )

    locked = _lock(translator, "视界变得模糊，声骸散落。", to_chinese=False)
    assert {(ref.zh, ref.en, ref.category) for ref in locked.references} == {
        ("声骸", "Echo", "item")
    }

    def unexpected_model(*_args, **_kwargs):
        pytest.fail("exact translations must not call the model")

    monkeypatch.setattr("wuwaterm.sentence._call_llm_async", unexpected_model)
    assert asyncio.run(translator.translate_async("视界", to_chinese=False)) == "The Eye"


def test_protected_text_uses_the_nfkc_middle_dot_spelling(tmp_path):
    # Protected segments are not normalized, but they consult the same spelling
    # channel as plain text: the pure NFKC candidate stays, and a stored "·"
    # surface also mentions U+30FB "・" or halfwidth U+FF65 "･" in both its
    # raw and NFKC spellings. Plain text is NFKC-prepared, so only the raw
    # paths can show the halfwidth dot.
    translator = _service(
        tmp_path,
        (
            _record("异相·巡霄枪卫", "Phantom: Skywatch Lancer", category="echo"),
            _record("巡霄枪卫", "Skywatch Lancer", category="echo"),
            _record(
                "梦魇·绿熔蜥（稚形）",
                "Nightmare: Baby Viridblaze Saurian",
                category="echo",
            ),
        ),
    )
    protected = ProtectedText(
        ("", "异相・巡霄枪卫", ""),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    locked = translator._lock_protected_terms_with_references(
        protected, to_chinese=False
    )
    assert [ref.source for ref in locked.references] == ["异相·巡霄枪卫"]
    assert locked.references[0].occurrences[0].matched_text == "异相・巡霄枪卫"

    # Fullwidth parentheses fold under NFKC, so prepared text carries the
    # ASCII form; adding the dot writings must not lose that pure candidate.
    surface = "梦魇·绿熔蜥（稚形）"
    plain = translator._lock_terms_with_references(
        translator.prepare_text(f"击败{surface}。"),
        to_chinese=False,
        allow_nfkc_spelling=True,
    )
    assert [ref.source for ref in plain.references] == [surface]

    for dot in ("\u30fb", "\uff65"):
        raw = surface.replace("\u00b7", dot)
        protected = ProtectedText(
            ("", raw, ""),
            (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
        )
        locked = translator._lock_protected_terms_with_references(
            protected, to_chinese=False
        )
        assert [ref.source for ref in locked.references] == [surface]
        assert locked.references[0].occurrences[0].matched_text == raw


def test_position_uncertain_name_is_not_preferred_and_keeps_its_span(tmp_path):
    # A quoted spelling and a one-word name continued by an unknown capitalized
    # word are only formal evidence. They keep their exact spans and render as
    # POSSIBLY at, never as a hard NOT at.
    translator = _service(
        tmp_path,
        (_record("阿尔法", "Alpha"), _record("贝塔", "Beta")),
    )
    source = (
        "Alpha greeted the team. "
        "The exhibit labeled \u201cAlpha\u201d stood nearby. "
        "Alpha Voss signed the sheet. "
        "Alpha returned."
    )
    _answer, plan = translator.plan_translation(source, to_chinese=True)
    assert plan is not None

    by_surface = {
        ref.source: [occ.position for occ in ref.occurrences]
        for ref in plan.references
    }
    assert by_surface == {
        "Alpha": ["admitted", "uncertain", "uncertain", "admitted"],
    }

    prompt = _prompt(plan, to_chinese=True)
    assert "Scoped term references:\n" in prompt
    assert "At a 'POSSIBLY at:' context" in prompt
    assert "Alpha = 阿尔法 (resonator) — ONLY at:" in prompt
    assert "| POSSIBLY at:" in prompt
    scoped_block = prompt.split("Scoped term references:\n", 1)[1]
    assert "NOT at:" not in scoped_block

    # A lone odd spelling is uncertain, not upgraded to the known character
    # and not excluded either.
    lone = _lock(translator, "The exhibit labeled \u201cAlpha\u201d rolled on.", to_chinese=True)
    assert [
        occ.position for ref in lone.references for occ in ref.occurrences
    ] == ["uncertain"]

    # Another known character and a game location in the same sentence are not
    # evidence that the unknown full name's head is the known character.
    same_sentence = _lock(
        translator, "Alpha Voss interviewed Beta in Jinzhou.", to_chinese=True
    )
    alpha = next(ref for ref in same_sentence.references if ref.source == "Alpha")
    assert [occ.position for occ in alpha.occurrences] == ["uncertain"]


def test_formal_position_evidence_yields_to_context_and_titles(tmp_path):
    # Quotation alone is not a label: a quoted name beside game context or in
    # clause-initial emphasis stays attached. A capitalized continuation that
    # reads as a title is not a two-word person name either.
    translator = _service(
        tmp_path,
        (
            _record("阿尔法", "Alpha"),
            _record("贝塔", "Beta"),
            _record("伽马", "Gamma"),
        ),
    )

    for text in (
        "Alpha joined the team. \u201cAlpha\u201d is the Resonator I selected.",
        "Alpha joined the team. \u201cAlpha\u201d nodded.",
        "Alpha arrived. Alpha Build Guide.",
        "Alpha F2P Team.",
    ):
        locked = _lock(translator, text, to_chinese=True)
        assert all(
            occ.position == "admitted"
            for ref in locked.references
            for occ in ref.occurrences
        ), text

    # Formal shape alone stays uncertain, even beside known words on the next
    # line, a lowercase use of the same English word, or a punctuation change.
    for text in (
        "Alpha Rotations looked odd. The rotations were fast.",
        "Alpha DMG is high.",
        "Alpha Build. The build is done.",
        "Alpha Build in a Guide\nBeta Gamma",
        "Alpha Voss spoke today\nBeta Gamma",
        "Alpha Voss arrived\nBeta Gamma",
        "Alpha Voss arrived.\nBeta Gamma",
        "Alpha Stone signed the report. The wall was made of stone.",
    ):
        locked = _lock(translator, text, to_chinese=True)
        alpha_refs = [ref for ref in locked.references if ref.source == "Alpha"]
        assert alpha_refs, text
        assert all(
            occ.position == "uncertain"
            for ref in alpha_refs
            for occ in ref.occurrences
        ), text


def test_official_full_name_and_explicit_alias_keep_their_references(tmp_path):
    # The position rules never take a reference away from a name the
    # dictionary states in full, nor from a quoted spelling the source itself
    # introduces as an alias.
    translator = _service(
        tmp_path,
        (
            _record("阿尔法", "Alpha", table="short"),
            _record("阿尔法·沃斯", "Alpha Voss", table="full"),
        ),
    )

    full = _lock(translator, "Alpha Voss signed. Alpha waved.", to_chinese=True)
    assert {ref.source for ref in full.references} == {"Alpha Voss", "Alpha"}
    assert all(occ.admitted for ref in full.references for occ in ref.occurrences)

    alias = _lock(
        translator,
        "The unit known as \u201cAlpha\u201d returned. Alpha waved.",
        to_chinese=True,
    )
    assert all(occ.admitted for ref in alias.references for occ in ref.occurrences)


def test_protected_segment_position_evidence_uses_full_context(tmp_path):
    # A protected segment indexes its text locally, while the shared context
    # spans every visible segment. Position evidence must be read in the full
    # context, otherwise the span is looked up at the wrong place.
    translator = _service(
        tmp_path,
        (
            _record("阿尔法", "Alpha", table="a"),
            _record("贝塔", "Beta", table="b"),
        ),
    )
    protected = ProtectedText(
        ("Earlier today, ", "Alpha Voss", "."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    locked = translator._lock_protected_terms_with_references(
        protected, to_chinese=True
    )
    [reference] = [ref for ref in locked.references if ref.source == "Alpha"]
    assert [occ.position for occ in reference.occurrences] == ["uncertain"]
    [line] = format_scoped_reference_lines(
        locked.locked_text, locked.references, to_chinese=True
    )
    assert line.startswith("Alpha = 阿尔法 (resonator) — POSSIBLY at:")
    assert "Voss" in line

    # A selected term in a following segment is still a selected term for the
    # neighbour check: the segment-local span list alone would read it as an
    # unknown capitalized word.
    known = ProtectedText(
        ("Alpha ", "Beta", " arrived."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    known_locked = translator._lock_protected_terms_with_references(
        known, to_chinese=True
    )
    known_alpha = next(
        ref for ref in known_locked.references if ref.source == "Alpha"
    )
    assert [occ.position for occ in known_alpha.occurrences] == ["admitted"]

    # The same shape with an unknown word stays uncertain; the known term is
    # what admits the position, not the mere presence of another segment.
    unknown = ProtectedText(
        ("Alpha ", "Voss", " arrived."),
        (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
    )
    unknown_locked = translator._lock_protected_terms_with_references(
        unknown, to_chinese=True
    )
    unknown_alpha = next(
        ref for ref in unknown_locked.references if ref.source == "Alpha"
    )
    assert [occ.position for occ in unknown_alpha.occurrences] == ["uncertain"]


def test_plural_reference_range_accepts_the_recorded_spelling(tmp_path):
    # A soft reference keeps the dictionary surface as ``source`` while the
    # occurrence records the plural the matcher actually located. Range
    # validation has to accept that same matcher-derived spelling instead of
    # failing closed on a legitimate scoped reference.
    translator = _service(
        tmp_path, (_record("声骸", "Echo", category="core_term"),)
    )
    source = "Echoes in the valley. The horn played \u201cEchoes\u201d again."
    locked = _lock(translator, source, to_chinese=True)
    [line] = format_scoped_reference_lines(
        locked.locked_text, locked.references, to_chinese=True
    )
    assert line.startswith("Echo = 声骸 (core_term) — ONLY at:")
    assert "| POSSIBLY at:" in line


def test_repeated_uncertain_positions_render_one_snippet(tmp_path):
    # A hundred equal positions must stay one snippet per distinct context,
    # never widen to a hundred copies of the full line.
    translator = _service(tmp_path, (_record("阿尔法", "Alpha"),))
    source = "Alpha waved. " + "Alpha Voss, " * 100
    locked = _lock(translator, source, to_chinese=True)
    [line] = format_scoped_reference_lines(
        locked.locked_text, locked.references, to_chinese=True
    )
    assert line.count("POSSIBLY at:") == 1
    assert len(line) < 250


def test_a_batch_keeps_the_official_name_and_its_lowercase_mention_as_separate_references(
    tmp_path, monkeypatch
):
    enable_llm_env(monkeypatch)
    translator = _service(
        tmp_path, (_record("共鸣者", "Resonator", category="core_term"), ENERGY_CORE)
    )
    groups = (
        "The Resonator found the Energy Core.",
        "The Resonator saw an energy core.",
        "The committee met on a rainy morning.",
    )
    prepared = translator.prepare_batch_request(
        groups, "\n\n".join(groups), to_chinese=True
    )
    energy = [
        {item.source for item in group.items if "nergy" in item.source}
        for group in prepared.group_prompt_references
    ]
    assert energy == [{"Energy Core"}, {"energy core"}, set()]
    prompt = prepared.spec.messages[0]["content"]
    assert "\nEnergy Core = 能源核心" in prompt
    assert "\nenergy core = 能源核心" in prompt
