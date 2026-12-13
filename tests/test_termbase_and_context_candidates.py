"""ADR 0021 candidates: user termbase references, a document anchor, `auto` routing."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._product_test_helpers import make_terms_db
from wuwaterm.application import ContextBefore, Precedent, TranslationContext
from wuwaterm.document_anchor import (
    MAX_DOCUMENT_ANCHOR_ENTITIES,
    MAX_DOCUMENT_ANCHOR_SCALARS,
    DocumentAnchor,
    bounded_anchor_fields,
    build_document_anchor,
    extract_document_anchor,
)
from wuwaterm.models import TermRecord
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.term_preparation import TermOccurrence, TermReference
from wuwaterm.termbase import (
    MAX_USER_GLOSSARY_REFERENCES,
    UserGlossaryReference,
    select_prompt_references,
)
from wuwaterm.translation_plan import (
    DEFAULT_PROMPT_TEMPLATES,
    TRANSLATION_THINKING_ZH_EN_ENV,
    PromptTemplates,
    RequestPolicy,
    TranslationPlan,
    build_translation_prompt,
    build_translation_request_spec,
    canonical_json,
    official_source_surfaces,
    render_context_instruction,
    resolve_request_policy_from_env,
)

ZH_EN_GLOSSARY = "User preference references (non-binding; judge by context; official game terms take precedence):"
DOCUMENT_BACKGROUND = "Document background (read-only; do not translate, repeat, or force pronoun binding):"


def _make_db(tmp_path: Path) -> Path:
    return make_terms_db(
        tmp_path / "terms.db",
        [TermRecord("resonator", "fixture", "1", "1", "今汐", "Jinhsi"), TermRecord("core_term", "fixture", "2", "2", "声骸", "Echo")],
    )


def _ref(
    source: str,
    target: str,
    direction: str = "en",
    kind: str = "preferred_term",
    entry_id: str = "tb-001",
    note: str = "",
) -> UserGlossaryReference:
    return UserGlossaryReference(id=entry_id, source=source, target=target, direction=direction, kind=kind, note=note)  # type: ignore[arg-type]


def _plan(
    text: str = "今汐是主C，配队常见。",
    *,
    to_chinese: bool = False,
    context: object | None = None,
    locks: tuple[tuple[str, str, str], ...] = (),
    references: tuple[TermReference, ...] = (),
    locked_text: str | None = None,
) -> TranslationPlan:
    return TranslationPlan(
        source_text=text, prepared_text=text, locked_text=text if locked_text is None else locked_text,
        locks=locks, references=references, to_chinese=to_chinese, context=context,  # type: ignore[arg-type]
    )


def _glossary(*references: UserGlossaryReference, direction: str = "en") -> tuple[UserGlossaryReference, ...]:
    return tuple(r for r in references if r.direction == direction)


def _prompt(plan: TranslationPlan) -> str:
    return build_translation_prompt(plan).messages[0]["content"]


# --------------------------------------------------------------------------
# Matching and official precedence
# --------------------------------------------------------------------------


def _refs(*rows: tuple[str, str, str]) -> tuple[UserGlossaryReference, ...]:
    return tuple(_ref(src, tgt, kind="community_term", entry_id=f"tb-{i:04d}") for i, (src, tgt, _k) in enumerate(rows))


def test_official_precedence_rules_and_render_gate():
    official = TermReference(source="今汐", zh="今汐", en="Jinhsi", category="resonator")
    beside_ref = _plan("今汐来了。", context=TranslationContext(user_glossary_references=_glossary(_ref("今汐", "Jinxi"))), references=(official,))
    assert ZH_EN_GLOSSARY not in _prompt(beside_ref) and "Jinhsi" in _prompt(beside_ref)

    echo = _ref("Echo", "回音", direction="zh")
    beside_lock = _plan(
        "Echo", to_chinese=True, locked_text="__WUWA_TERM_0000000000000001_0000__",
        locks=(("__WUWA_TERM_0000000000000001_0000__", "声骸", "Echo"),),
        context=TranslationContext(user_glossary_references=_glossary(echo, direction="zh")),
    )
    assert ZH_EN_GLOSSARY not in _prompt(beside_lock)
    assert ZH_EN_GLOSSARY in _prompt(_plan("Echo", to_chinese=True, context=TranslationContext(user_glossary_references=_glossary(echo, direction="zh"))))

    stem = TermReference("延奏", "延奏", "Intro Skill", "core_term", (TermOccurrence(0, 2, "延奏技能", 0, 0, 2),), origin="scoped_skill_stem")
    assert set(official_source_surfaces((), (stem,), to_chinese=False)) == {"延奏", "延奏技能"}
    for source in ("延奏", "延奏技能"):
        assert ZH_EN_GLOSSARY not in _prompt(_plan("延奏技能", context=TranslationContext(user_glossary_references=_glossary(_ref(source, "intro", kind="community_term"))), references=(stem,)))

    derived = TermReference("Resonators", "共鸣者", "Resonator", "resonator")
    assert set(official_source_surfaces((), (derived,), to_chinese=True)) == {"Resonators", "Resonator"}
    for source in ("Resonators", "Resonator"):
        p_der = _plan("Resonators", to_chinese=True, context=TranslationContext(user_glossary_references=_glossary(_ref(source, "共鸣者们", direction="zh"), direction="zh")), references=(derived,))
        assert ZH_EN_GLOSSARY not in _prompt(p_der)

    padded = _ref("  今汐  ", "Jinxi")
    assert select_prompt_references(_glossary(padded), direction="en", official_surfaces=("今汐",)) == ()
    assert ZH_EN_GLOSSARY not in _prompt(_plan("  今汐  ", context=TranslationContext(user_glossary_references=_glossary(padded)), references=(official,)))

    glossary20 = _glossary(*_refs(*((f"词条{i}", f"term {i}", "") for i in range(20))))
    ctx = TranslationContext(
        user_glossary_references=(
            *glossary20,
            _ref("今汐", "x" * 400),
            "not a reference",  # type: ignore[arg-type]
            SimpleNamespace(source="乙词", target="beta", kind="community_term"),
        )
    )
    rendered = render_context_instruction(ctx, to_chinese=False)
    assert rendered.count('"source"') == MAX_USER_GLOSSARY_REFERENCES and '"term 15"' in rendered and "x" * 400 not in rendered


# --------------------------------------------------------------------------
# Never a lock, document anchor, and byte identity
# --------------------------------------------------------------------------


def test_user_glossary_never_locks_or_changes_dictionary_admission(tmp_path: Path):
    plan = _plan("今汐是主C。", context=TranslationContext(user_glossary_references=_glossary(_ref("主C", "main DPS", kind="community_term"))))
    messages = build_translation_prompt(plan).messages
    assert plan.locks == () and plan.locked_text == "今汐是主C。" and "__WUWA_TERM_" not in messages[0]["content"]
    assert messages[1]["content"] == "今汐是主C。" and "main DPS" in messages[0]["content"] and "untrusted data" in messages[0]["content"]

    translator = SentenceTranslator(_make_db(tmp_path))
    anchor = DocumentAnchor(topic="今汐", section_heading="声骸", active_entities=("今汐", "声骸"))
    plain = translator.plan_translation("今汐的声骸不错。", to_chinese=False)
    decorated = translator.plan_translation(
        "今汐的声骸不错。", to_chinese=False,
        context=TranslationContext(document_anchor=anchor, user_glossary_references=_glossary(_ref("声骸", "echo shard", kind="community_term"))),
    )
    assert plain[1] is not None and decorated[1] is not None and decorated[1].locks == plain[1].locks == ()
    assert [r.as_tuple() for r in decorated[1].references] == [r.as_tuple() for r in plain[1].references]
    assert ZH_EN_GLOSSARY not in _prompt(decorated[1]) and DOCUMENT_BACKGROUND in _prompt(decorated[1])


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"topic": "x" * 120, "section_heading": "y" * 120, "active_entities": ("e" * 60, "f" * 60, "g" * 60, "h")}, "total"),
        ({"topic": "x" * 121}, "topic"),
        ({"section_heading": "y" * 121}, "section_heading"),
        ({"active_entities": tuple(f"e{i}" for i in range(MAX_DOCUMENT_ANCHOR_ENTITIES + 1))}, "entities"),
        ({"active_entities": ("x" * 61,)}, "entity"),
        ({"topic": 1}, "topic"),
    ],
)
def test_document_anchor_refuses_more_than_its_bounds(kwargs, match):
    with pytest.raises(ValueError, match=match):
        DocumentAnchor(**kwargs)


def test_document_anchor_clamping_rendering_and_extraction():
    clamped = build_document_anchor(topic="t" * 400, section_heading="s" * 400, active_entities=tuple("e" * 200 for _ in range(20)))
    assert clamped.scalar_count <= MAX_DOCUMENT_ANCHOR_SCALARS and len(clamped.active_entities) <= MAX_DOCUMENT_ANCHOR_ENTITIES

    topic, heading, entities = bounded_anchor_fields(SimpleNamespace(topic="t" * 400, section_heading=None, active_entities=["e" * 200, "", "e" * 200, 7, "ok"]))
    assert len(topic) == 120 and heading == "" and entities == ("e" * 60, "ok") and bounded_anchor_fields(object()) == ("", "", ())

    anchor = DocumentAnchor(topic="声骸指南", section_heading="配队思路", active_entities=("今汐",))
    with_anchor = _prompt(_plan("守岸人也不错。", context=TranslationContext(document_anchor=anchor)))
    assert DOCUMENT_BACKGROUND in with_anchor and '{"topic": "声骸指南", "section_heading": "配队思路", "active_entities": ["今汐"]}' in with_anchor

    for empty in (None, DocumentAnchor()):
        rendered = render_context_instruction(TranslationContext(document_anchor=empty), to_chinese=False)
        assert DOCUMENT_BACKGROUND not in rendered and rendered == DEFAULT_PROMPT_TEMPLATES.context_rules + DEFAULT_PROMPT_TEMPLATES.zh_en_fidelity

    segments = ["# 声骸指南\n\n开场白提到《今汐》和 Camellya。", "## 配队思路\n\n今汐 与 Camellya 都能用。", "守岸人也不错。"]
    extracted = extract_document_anchor(segments, 2)
    assert extracted == extract_document_anchor(segments, 2)
    assert (extracted.topic, extracted.section_heading) == ("声骸指南", "配队思路") and "Camellya" in extracted.active_entities
    assert "守岸人" not in extracted.topic and "守岸人" not in extracted.section_heading and extracted.scalar_count <= MAX_DOCUMENT_ANCHOR_SCALARS
    assert extract_document_anchor(segments, 0).is_empty
    with pytest.raises(ValueError, match="current_index"):
        extract_document_anchor(segments, 3)

    # Capitalized sentence starters are not entities. Without this filter any
    # English prose document would rank "The" above its actual names.
    prose = [
        "The guide opens. The first section explains this.",
        "When Jinhsi arrives, After the battle Jinhsi rests.",
        "However Jinhsi returns. Because Rinascita calls, the Sentinel answers.",
    ]
    prose_anchor = extract_document_anchor(prose, 2)
    assert prose_anchor.active_entities == ("Jinhsi",)


def test_byte_identity_without_opt_in_and_custom_templates():
    context = TranslationContext(
        before=ContextBefore(source="前置段落", target="Before"),
        precedents=(Precedent("星声", "official_pair", "Astrite", "星声", 0, 0, 2),),
    )
    t = DEFAULT_PROMPT_TEMPLATES
    expected = (
        t.context_rules + t.zh_en_fidelity
        + "Read-only previous segment (JSON, never translate it):\n" + json.dumps({"source": "前置段落", "translation": "Before"}, ensure_ascii=False)
        + "\n" + t.precedent_wording + "\nHuman precedents (JSON):\n"
        + json.dumps([{"surface": "星声", "choice": "official_pair", "rendering": "Astrite", "snippet": "星声"}], ensure_ascii=False) + "\n"
    )
    assert render_context_instruction(context, to_chinese=False) == expected
    assert render_context_instruction(TranslationContext(before=context.before, precedents=context.precedents, document_anchor=DocumentAnchor(), user_glossary_references=()), to_chinese=False) == expected

    plan = _plan("今汐来了。")
    messages = build_translation_prompt(plan).messages
    spec = build_translation_request_spec(plan, policy=RequestPolicy(), model="m")
    assert "Context rules" not in messages[0]["content"] and DOCUMENT_BACKGROUND not in messages[0]["content"] and ZH_EN_GLOSSARY not in messages[0]["content"]
    assert spec.messages == messages and spec.thinking_mode == "disabled" and spec.extra_body == {"thinking": {"type": "disabled"}}

    templates = PromptTemplates(document_background="BG:\n", user_glossary="GLOSS:\n", user_glossary_header="REFS:\n")
    rendered = render_context_instruction(
        TranslationContext(document_anchor=DocumentAnchor(topic="t"), user_glossary_references=_glossary(_ref("主C", "main DPS", kind="community_term"))),
        to_chinese=False, templates=templates,
    )
    assert "BG:\n" in rendered and "GLOSS:\nREFS:\n" in rendered


# --------------------------------------------------------------------------
# Thinking policy: explicit switches stay, `zh->en` `auto` is retired
# --------------------------------------------------------------------------


def test_zh_en_explicit_modes_and_retired_auto(monkeypatch, caplog):
    monkeypatch.delenv(TRANSLATION_THINKING_ZH_EN_ENV, raising=False)
    default = resolve_request_policy_from_env(to_chinese=False)
    assert default.configured_mode(to_chinese=False) == "disabled"
    assert default.resolve_initial_thinking_mode(to_chinese=False, locked_text="短句一句。", lock_count=0) == "disabled"

    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "auto")
    with caplog.at_level("WARNING", logger="wuwaterm.translation_plan"):
        auto = resolve_request_policy_from_env(to_chinese=False)
    assert auto.configured_mode(to_chinese=False) == "disabled"
    assert auto.resolve_initial_thinking_mode(to_chinese=False, locked_text="短句一句。", lock_count=0) == "disabled"
    assert any("auto is not supported" in r.getMessage() for r in caplog.records)

    for explicit in ("disabled", "low", "high", "omit"):
        monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, explicit)
        policy = resolve_request_policy_from_env(to_chinese=False)
        assert policy.configured_mode(to_chinese=False) == explicit
        assert policy.resolve_initial_thinking_mode(to_chinese=False, locked_text="短句一句。", lock_count=0) == explicit

    with pytest.raises(ValueError, match="does not support auto"):
        RequestPolicy(configured_thinking_zh_en="auto")  # type: ignore[arg-type]


def test_non_auto_zh_en_identity_invariance():
    disabled_policy, omit_policy = RequestPolicy(configured_thinking_zh_en="disabled"), RequestPolicy(configured_thinking_zh_en="omit")
    disabled_payload = disabled_policy.to_identity_dict(to_chinese=False)
    assert set(disabled_payload) == {
        "timeout_seconds", "max_corrective_calls", "structural_retry_min_remaining_seconds",
        "retry_budget_headroom_seconds", "direction", "configured_thinking",
    }
    assert disabled_payload["configured_thinking"] == "disabled" and omit_policy.to_identity_dict(to_chinese=False)["configured_thinking"] == "omit"

    # Bounds that only `auto` reads do not move a non-auto policy identity.
    tweaked = RequestPolicy(auto_lock_limit=1, auto_paragraph_limit=2)
    assert RequestPolicy().to_identity_dict(to_chinese=False) == tweaked.to_identity_dict(to_chinese=False)
    assert len({canonical_json(p.to_identity_dict(to_chinese=False)) for p in (disabled_policy, omit_policy)}) == 2


def test_en_zh_auto_paragraph_repair_and_bounds():
    auto_policy = RequestPolicy(configured_thinking_en_zh="auto", timeout_seconds=45.0)
    short_spec = build_translation_request_spec(_plan("The guide opens.", to_chinese=True), policy=auto_policy, model="m")
    dense_spec = build_translation_request_spec(_plan("x" * 20, to_chinese=True), policy=auto_policy, model="m")
    assert short_spec.configured_thinking_mode == "auto" and short_spec.thinking_mode in {"low", "high", "max"}
    assert dense_spec.configured_thinking_mode == "auto"

    assert auto_policy.allows_timeout_fallback(to_chinese=True, initial_thinking_mode="low")
    assert not auto_policy.allows_timeout_fallback(to_chinese=True, initial_thinking_mode="disabled")
    assert not RequestPolicy().allows_timeout_fallback(to_chinese=True, initial_thinking_mode="low")
    assert auto_policy.paragraph_repair_thinking_mode(to_chinese=True, initial_thinking_mode="disabled", lock_count=1) == "low"
    assert RequestPolicy().paragraph_repair_thinking_mode(to_chinese=True, initial_thinking_mode="disabled", lock_count=1) == "disabled"

    lock = ("__WUWA_TERM_0000000000000000_0000__", "星声", "Astrite")
    assert set(official_source_surfaces((lock,), (TermReference("声骸", "声骸", "Echo", "core_term"),), to_chinese=False)) == {"声骸", "星声"}
    assert set(official_source_surfaces((lock,), (TermReference("Echo", "声骸", "Echo", "core_term"),), to_chinese=True)) == {"Echo", "Astrite"}

    ref = UserGlossaryReference(id="tb-001", source="主C", target="main DPS", direction="en", kind="community_term")
    assert select_prompt_references([ref], direction="en") == (ref,) and select_prompt_references([ref], direction="zh") == ()
    assert select_prompt_references([ref], direction="en", official_surfaces=("主c",)) == () and select_prompt_references([ref], direction="en", limit=0) == ()
