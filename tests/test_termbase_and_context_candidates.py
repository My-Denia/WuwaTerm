"""ADR 0021 candidates: user termbase references, a document anchor, `zh->en` `auto`."""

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
    MAX_TERMBASE_ENTRIES,
    MAX_USER_GLOSSARY_REFERENCES,
    TermbaseEntry,
    TermbaseError,
    UserGlossaryReference,
    match_user_glossary,
    parse_termbase,
    select_prompt_references,
)
from wuwaterm.translation_plan import (
    DEFAULT_PROMPT_TEMPLATES,
    DEFAULT_PROVIDER_PROFILE,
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
    select_en_zh_auto_thinking,
    select_zh_en_auto_thinking,
    sha256_bytes,
)

ZH_EN_GLOSSARY = "User preference references (non-binding; judge by context; official game terms take precedence):"
DOCUMENT_BACKGROUND = "Document background (read-only; do not translate, repeat, or force pronoun binding):"


def _make_db(tmp_path: Path) -> Path:
    return make_terms_db(
        tmp_path / "terms.db",
        [TermRecord("resonator", "fixture", "1", "1", "今汐", "Jinhsi"), TermRecord("core_term", "fixture", "2", "2", "声骸", "Echo")],
    )


def _entry(
    entry_id: str = "tb-001",
    source: str = "主C",
    target: str = "main DPS",
    direction: str = "en",
    kind: str = "community_term",
    note: str = "Team role shorthand.",
    updated_at: str = "2026-11-25T00:00:00Z",
) -> dict[str, str]:
    return {"id": entry_id, "source": source, "target": target, "direction": direction, "kind": kind, "note": note, "updated_at": updated_at}


def _tb_entry(source: str, target: str, direction: str = "en", kind: str = "preferred_term", entry_id: str = "tb-001", note: str = "") -> TermbaseEntry:
    return TermbaseEntry(id=entry_id, source=source, target=target, direction=direction, kind=kind, note=note)  # type: ignore[arg-type]


def _payload(*entries: dict[str, str]) -> dict[str, object]:
    return {"format": "wuwaterm-termbase-v1", "schema_version": 1, "updated_at": "2026-11-25T00:00:00Z", "entries": list(entries) or [_entry()]}


def _text(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False)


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


def _glossary(*entries: TermbaseEntry, direction: str = "en") -> tuple[UserGlossaryReference, ...]:
    return tuple(
        UserGlossaryReference(id=e.id, source=e.source, target=e.target, direction=e.direction, kind=e.kind, note=e.note)  # type: ignore[arg-type]
        for e in entries
        if e.direction == direction
    )


def _prompt(plan: TranslationPlan) -> str:
    return build_translation_prompt(plan).messages[0]["content"]


def _op_identity(plan: TranslationPlan, policy: RequestPolicy):
    return build_translation_request_spec(plan, policy=policy, model="m").operation_identity(policy, DEFAULT_PROVIDER_PROFILE)


# --------------------------------------------------------------------------
# `wuwaterm-termbase-v1`: the format
# --------------------------------------------------------------------------


def test_termbase_parses_the_adr_example_and_keeps_file_order():
    text = _text(_payload(_entry(), _entry("tb-002", source="双爆", target="crit rate / crit damage", kind="preferred_term", note="")))
    entries = parse_termbase(text)
    assert [e.id for e in entries] == ["tb-001", "tb-002"]
    assert entries[0].source == "主C" and entries[0].target == "main DPS"
    assert entries[1].kind == "preferred_term" and entries[1].note == ""
    assert parse_termbase(text.encode("utf-8")) == entries


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda d: d.update({"extra": 1}), id="unknown-top-level-key"),
        pytest.param(lambda d: d["entries"][0].update({"scope": "document"}), id="unknown-entry-key"),
        pytest.param(lambda d: d.pop("entries"), id="missing-entries"),
        pytest.param(lambda d: d["entries"][0].pop("note"), id="missing-entry-note"),
        pytest.param(lambda d: d.update({"format": "termbase-v2"}), id="format"),
        pytest.param(lambda d: d.update({"schema_version": 2}), id="schema-version"),
        pytest.param(lambda d: d.update({"schema_version": True}), id="bool-schema-version"),
        pytest.param(lambda d: d.update({"entries": [1]}), id="entry-not-object"),
        pytest.param(lambda d: d["entries"][0].update({"direction": "en->zh"}), id="direction"),
        pytest.param(lambda d: d["entries"][0].update({"kind": "official"}), id="kind"),
    ],
)
def test_termbase_rejects_a_shape_the_format_does_not_allow(mutate):
    data = _payload(_entry())
    mutate(data)
    with pytest.raises(TermbaseError):
        parse_termbase(_text(data))


@pytest.mark.parametrize(
    "text",
    [
        pytest.param('{"format": "wuwaterm-termbase-v1", "format": "x"}', id="duplicate-key"),
        pytest.param('{"a": NaN}', id="nan"),
        pytest.param('{"a": Infinity}', id="infinity"),
        pytest.param('{"a": -Infinity}', id="negative-infinity"),
        pytest.param('{"a": "\\ud800"}', id="isolated-surrogate"),
        pytest.param('{"a": "\x00"}', id="nul-byte"),
        pytest.param("[1, 2, 3]", id="not-an-object"),
        pytest.param("{", id="truncated-json"),
    ],
)
def test_termbase_rejects_unsafe_or_unparseable_json(text):
    with pytest.raises(TermbaseError):
        parse_termbase(text)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param('{"__proto__": 1}', id="prototype"),
        pytest.param('{"constructor": 1}', id="constructor"),
        pytest.param('{"prototype": 1}', id="prototype-plain"),
        pytest.param('{"entries": [{"__proto__": {}}]}', id="nested-prototype"),
        pytest.param('{"a": {"prototype": 1}}', id="deeper-prototype"),
    ],
)
def test_termbase_refuses_reserved_keys_at_any_depth(text):
    with pytest.raises(TermbaseError, match="reserved object key"):
        parse_termbase(text)


def test_termbase_stack_bytes_encoding_and_redaction():
    with pytest.raises(TermbaseError, match="nests too deeply"):
        parse_termbase("[" * 2000 + "]" * 2000)
    with pytest.raises(TermbaseError, match="not valid UTF-8"):
        parse_termbase(b'{"format": "\xff\xfe"}')
    with pytest.raises(TermbaseError, match="text or bytes"):
        parse_termbase(None)  # type: ignore[arg-type]
    with pytest.raises(TermbaseError, match="unique"):
        parse_termbase(_text(_payload(_entry(), _entry(source="双爆", target="crit"))))

    secret = "LEAK-CANARY-0123456789"
    with pytest.raises(TermbaseError) as excinfo:
        parse_termbase(_text(_payload(_entry(source=secret, direction="nope"))))
    assert secret not in str(excinfo.value) and "nope" not in str(excinfo.value)


@pytest.mark.parametrize(
    ("mutation", "match"),
    [
        ({"entry_id": ""}, "entry id"), ({"entry_id": "x" * 65}, "entry id"),
        ({"source": ""}, "entry source"), ({"source": "   "}, "entry source"), ({"source": "x" * 121}, "entry source"),
        ({"target": ""}, "entry target"), ({"target": "x" * 161}, "entry target"), ({"note": "x" * 161}, "entry note"),
    ],
)
def test_termbase_enforces_every_declared_field_bound(mutation, match):
    with pytest.raises(TermbaseError, match=match):
        parse_termbase(_text(_payload(_entry(**mutation))))


@pytest.mark.parametrize(
    "updated_at",
    [
        "2026-11-25T00:00:00Z\n", "2026-11-25T00:00:00Z\r\n",
        "2026-11-25T00:00:00+08:00", "2026-11-25 00:00:00Z", "2026-13-01T00:00:00Z",
        "2026-11-25T00:00:00", "not-a-timestamp", "2026-11-25T00:00:00.1234567891234Z",
    ],
)
def test_termbase_requires_an_rfc3339_utc_timestamp(updated_at):
    with pytest.raises(TermbaseError, match="timestamp"):
        parse_termbase(_text(_payload(_entry(updated_at=updated_at))))
    data = _payload(_entry())
    data["updated_at"] = updated_at
    with pytest.raises(TermbaseError, match="updated_at"):
        parse_termbase(_text(data))


def test_termbase_enforces_the_entry_count_and_byte_bounds():
    too_many = _payload(*[_entry(f"tb-{i:04d}", source=f"词条{i}", target=f"term {i}") for i in range(MAX_TERMBASE_ENTRIES + 1)])
    with pytest.raises(TermbaseError, match="2,000 entry"):
        parse_termbase(_text(too_many))

    oversized = _payload(*[_entry(f"tb-{i:04d}", source="词" * 120, target="t" * 160, note="n" * 160) for i in range(1_500)])
    text = _text(oversized)
    assert len(text.encode("utf-8")) > 1024 * 1024
    with pytest.raises(TermbaseError, match="1 MiB"):
        parse_termbase(text)


# --------------------------------------------------------------------------
# Matching and official precedence
# --------------------------------------------------------------------------


def _entries(*rows: tuple[str, str, str]) -> tuple[TermbaseEntry, ...]:
    return tuple(_tb_entry(src, tgt, kind="community_term", entry_id=f"tb-{i:04d}") for i, (src, tgt, _k) in enumerate(rows))


def test_match_direction_count_order_boundaries_and_exclusions():
    entries = _entries(*((f"词条{i}", f"term {i}", "community_term") for i in range(20)))
    text = "".join(f"词条{i} " for i in range(20))
    matched = match_user_glossary(entries, text, direction="en")
    assert len(matched) == MAX_USER_GLOSSARY_REFERENCES and [i.source for i in matched] == [f"词条{i}" for i in range(16)]
    assert len(match_user_glossary(entries, text, direction="en", limit=3)) == 3
    assert len(match_user_glossary(entries, text, direction="en", limit=999)) == 16
    assert match_user_glossary(entries, text, direction="en", limit=0) == () and match_user_glossary(entries, text, direction="zh") == ()
    with pytest.raises(ValueError, match="direction"):
        match_user_glossary(entries, text, direction="fr")  # type: ignore[arg-type]

    assert [i.source for i in match_user_glossary(_entries(("甲词", "alpha", ""), ("乙词", "beta", "")), "先出现乙词，后来才是甲词。", direction="en")] == ["乙词", "甲词"]

    edge_entries = _entries(("DPS", "damage per second", ""), ("主C", "main DPS", ""))
    for sample, exp in (("3 DPS here", ["DPS"]), ("DPS-meter", ["DPS"]), ("xDPS", []), ("DPS5", []), ("dps 也可以", ["DPS"]), ("二号主C位", ["主C"])):
        assert [i.source for i in match_user_glossary(edge_entries, sample, direction="en")] == exp

    drop_entries = _entries(("今汐", "Jinxi", ""), ("主C", "main DPS", ""))
    assert [i.source for i in match_user_glossary(drop_entries, "今汐是主C。", direction="en", excluded_surfaces=("今汐",))] == ["主C"]


def test_official_precedence_rules_and_render_gate():
    official = TermReference(source="今汐", zh="今汐", en="Jinhsi", category="resonator")
    beside_ref = _plan("今汐来了。", context=TranslationContext(user_glossary_references=_glossary(_tb_entry("今汐", "Jinxi"))), references=(official,))
    assert ZH_EN_GLOSSARY not in _prompt(beside_ref) and "Jinhsi" in _prompt(beside_ref)

    echo = _tb_entry("Echo", "回音", direction="zh")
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
        assert ZH_EN_GLOSSARY not in _prompt(_plan("延奏技能", context=TranslationContext(user_glossary_references=_glossary(_tb_entry(source, "intro", kind="community_term"))), references=(stem,)))

    derived = TermReference("Resonators", "共鸣者", "Resonator", "resonator")
    assert set(official_source_surfaces((), (derived,), to_chinese=True)) == {"Resonators", "Resonator"}
    for source in ("Resonators", "Resonator"):
        p_der = _plan("Resonators", to_chinese=True, context=TranslationContext(user_glossary_references=_glossary(_tb_entry(source, "共鸣者们", direction="zh"), direction="zh")), references=(derived,))
        assert ZH_EN_GLOSSARY not in _prompt(p_der)

    padded = _tb_entry("  今汐  ", "Jinxi")
    assert select_prompt_references(_glossary(padded), direction="en", official_surfaces=("今汐",)) == ()
    assert match_user_glossary((padded,), "  今汐  ", direction="en", excluded_surfaces=("今汐",)) == ()
    assert ZH_EN_GLOSSARY not in _prompt(_plan("  今汐  ", context=TranslationContext(user_glossary_references=_glossary(padded)), references=(official,)))

    glossary20 = _glossary(*_entries(*((f"词条{i}", f"term {i}", "") for i in range(20))))
    ctx = TranslationContext(
        user_glossary_references=(
            *glossary20,
            UserGlossaryReference("tb-x", "今汐", "x" * 400, "en", "community_term", ""),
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
    plan = _plan("今汐是主C。", context=TranslationContext(user_glossary_references=_glossary(_tb_entry("主C", "main DPS", kind="community_term"))))
    messages = build_translation_prompt(plan).messages
    assert plan.locks == () and plan.locked_text == "今汐是主C。" and "__WUWA_TERM_" not in messages[0]["content"]
    assert messages[1]["content"] == "今汐是主C。" and "main DPS" in messages[0]["content"] and "untrusted data" in messages[0]["content"]

    translator = SentenceTranslator(_make_db(tmp_path))
    anchor = DocumentAnchor(topic="今汐", section_heading="声骸", active_entities=("今汐", "声骸"))
    plain = translator.plan_translation("今汐的声骸不错。", to_chinese=False)
    decorated = translator.plan_translation(
        "今汐的声骸不错。", to_chinese=False,
        context=TranslationContext(document_anchor=anchor, user_glossary_references=_glossary(_tb_entry("声骸", "echo shard", kind="community_term"))),
    )
    assert plain[1] is not None and decorated[1] is not None and decorated[1].locks == plain[1].locks == ()
    assert [r.as_tuple() for r in decorated[1].references] == [r.as_tuple() for r in plain[1].references]
    assert ZH_EN_GLOSSARY not in _prompt(decorated[1]) and DOCUMENT_BACKGROUND in _prompt(decorated[1])


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"topic": "x" * 120, "section_heading": "y" * 120, "active_entities": ("e" * 60,)}, "total"),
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
        TranslationContext(document_anchor=DocumentAnchor(topic="t"), user_glossary_references=_glossary(_tb_entry("主C", "main DPS", kind="community_term"))),
        to_chinese=False, templates=templates,
    )
    assert "BG:\n" in rendered and "GLOSS:\nREFS:\n" in rendered


# --------------------------------------------------------------------------
# `zh->en` adaptive thinking & official-surface gates
# --------------------------------------------------------------------------


def _paragraphs(count: int) -> str:
    return "\n\n".join(f"第 {i} 段有一个普通句子。" for i in range(count))


def test_zh_en_auto_bounds_and_env_modes(monkeypatch):
    assert select_zh_en_auto_thinking("短句一句。", lock_count=0) == "low"
    assert select_zh_en_auto_thinking("x" * 900, lock_count=3) == "low"
    assert select_zh_en_auto_thinking("x" * 901, lock_count=0) == "disabled"
    assert select_zh_en_auto_thinking("短句一句。", lock_count=4) == "disabled"
    assert select_zh_en_auto_thinking(_paragraphs(24), lock_count=0) == "low"
    assert select_zh_en_auto_thinking(_paragraphs(25), lock_count=0) == "disabled"
    assert select_en_zh_auto_thinking("x" * 901, lock_count=0) == "low"

    monkeypatch.delenv(TRANSLATION_THINKING_ZH_EN_ENV, raising=False)
    default = resolve_request_policy_from_env(to_chinese=False)
    assert default.configured_mode(to_chinese=False) == "disabled" and default.resolve_initial_thinking_mode(to_chinese=False, locked_text="短句一句。", lock_count=0) == "disabled"

    monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, "auto")
    auto = resolve_request_policy_from_env(to_chinese=False)
    assert auto.configured_mode(to_chinese=False) == "auto"
    assert auto.resolve_initial_thinking_mode(to_chinese=False, locked_text="短句一句。", lock_count=0) == "low"
    assert auto.resolve_initial_thinking_mode(to_chinese=False, locked_text="x" * 901, lock_count=0) == "disabled"

    for explicit in ("disabled", "low", "high", "omit"):
        monkeypatch.setenv(TRANSLATION_THINKING_ZH_EN_ENV, explicit)
        policy = resolve_request_policy_from_env(to_chinese=False)
        assert policy.configured_mode(to_chinese=False) == explicit and policy.resolve_initial_thinking_mode(to_chinese=False, locked_text="短句一句。", lock_count=0) == explicit


def test_zh_en_auto_identity_and_non_auto_invariance():
    plan = _plan("短句一句。")
    disabled_policy, omit_policy, auto_policy = RequestPolicy(configured_thinking_zh_en="disabled"), RequestPolicy(configured_thinking_zh_en="omit"), RequestPolicy(zh_en_auto_thinking=True)
    disabled_payload = disabled_policy.to_identity_dict(to_chinese=False)
    assert set(disabled_payload) == {
        "timeout_seconds", "max_corrective_calls", "structural_retry_min_remaining_seconds",
        "retry_budget_headroom_seconds", "paragraph_regroup_enabled", "paragraph_repair_enabled", "direction", "configured_thinking",
    }
    assert disabled_payload["configured_thinking"] == "disabled" and omit_policy.to_identity_dict(to_chinese=False)["configured_thinking"] == "omit"
    assert sha256_bytes(canonical_json(disabled_payload)) == _op_identity(plan, disabled_policy).policy_sha256

    auto_payload = auto_policy.to_identity_dict(to_chinese=False)
    assert auto_payload["configured_thinking"] == "auto"
    assert set(auto_payload) - set(disabled_payload) == {
        "auto_lock_limit", "auto_paragraph_limit", "zh_en_auto_scalar_limit",
        "timeout_fallback_min_remaining_seconds", "timeout_fallback_timeout_seconds",
    }
    ids = {n: _op_identity(plan, p) for n, p in (("disabled", disabled_policy), ("omit", omit_policy), ("auto", auto_policy))}
    assert len({v.policy_sha256 for v in ids.values()}) == 3 and ids["auto"].operation_sha256 not in {ids["disabled"].operation_sha256, ids["omit"].operation_sha256}
    assert ids["auto"].request.thinking_mode == "low" and ids["auto"].request.request_sha256 != ids["disabled"].request.request_sha256

    tweaked = RequestPolicy(auto_lock_limit=1, auto_paragraph_limit=2, zh_en_auto_scalar_limit=3)
    assert RequestPolicy().to_identity_dict(to_chinese=False) == tweaked.to_identity_dict(to_chinese=False)
    for k in ("auto_lock_limit", "auto_paragraph_limit", "zh_en_auto_scalar_limit"):
        assert k not in RequestPolicy().to_identity_dict(to_chinese=False)
    assert _op_identity(plan, RequestPolicy()).policy_sha256 == _op_identity(plan, tweaked).policy_sha256
    assert _op_identity(plan, RequestPolicy()).operation_sha256 == _op_identity(plan, tweaked).operation_sha256
    assert RequestPolicy(configured_thinking_zh_en="omit").to_identity_dict(to_chinese=False) == RequestPolicy(configured_thinking_zh_en="omit", auto_lock_limit=1).to_identity_dict(to_chinese=False)


@pytest.mark.parametrize(
    ("overrides", "changed"),
    [({"auto_lock_limit": 2}, True), ({"auto_paragraph_limit": 3}, True), ({"zh_en_auto_scalar_limit": 5}, True), ({"timeout_fallback_timeout_seconds": 11.0}, True), ({}, False)],
)
def test_every_zh_en_auto_bound_moves_both_identities(overrides, changed):
    plan = _plan("短句一句。")
    base_id, other_id = _op_identity(plan, RequestPolicy(zh_en_auto_thinking=True)), _op_identity(plan, RequestPolicy(zh_en_auto_thinking=True, **overrides))
    assert (base_id.policy_sha256 != other_id.policy_sha256) is changed
    assert (base_id.operation_sha256 != other_id.operation_sha256) is changed


def test_zh_en_auto_selection_fallback_repair_and_official_gates():
    auto_policy = RequestPolicy(zh_en_auto_thinking=True, timeout_seconds=45.0)
    short_spec = build_translation_request_spec(_plan("短句一句。"), policy=auto_policy, model="m")
    long_spec = build_translation_request_spec(_plan("x" * 901), policy=auto_policy, model="m")
    assert (short_spec.thinking_mode, short_spec.extra_body) == ("low", {"thinking": {"type": "enabled"}, "reasoning_effort": "low"})
    assert (long_spec.thinking_mode, long_spec.extra_body) == ("disabled", {"thinking": {"type": "disabled"}})

    assert auto_policy.allows_timeout_fallback(to_chinese=False, initial_thinking_mode="low")
    assert not auto_policy.allows_timeout_fallback(to_chinese=False, initial_thinking_mode="disabled")
    assert not RequestPolicy().allows_timeout_fallback(to_chinese=False, initial_thinking_mode="low")
    assert auto_policy.paragraph_repair_thinking_mode(to_chinese=False, initial_thinking_mode="disabled", lock_count=1, prepared_scalars=200) == "low"
    assert auto_policy.paragraph_repair_thinking_mode(to_chinese=False, initial_thinking_mode="disabled", lock_count=1, prepared_scalars=901) == "disabled"
    assert auto_policy.paragraph_repair_thinking_mode(to_chinese=False, initial_thinking_mode="disabled", lock_count=1) == "disabled"
    assert RequestPolicy(configured_thinking_en_zh="auto").paragraph_repair_thinking_mode(to_chinese=True, initial_thinking_mode="disabled", lock_count=1) == "low"
    assert RequestPolicy().paragraph_repair_thinking_mode(to_chinese=False, initial_thinking_mode="disabled", lock_count=1) == "disabled"

    with pytest.raises(ValueError, match="replaces an explicit"):
        RequestPolicy(zh_en_auto_thinking=True, configured_thinking_zh_en="low")

    lock = ("__WUWA_TERM_0000000000000000_0000__", "星声", "Astrite")
    assert set(official_source_surfaces((lock,), (TermReference("声骸", "声骸", "Echo", "core_term"),), to_chinese=False)) == {"声骸", "星声"}
    assert set(official_source_surfaces((lock,), (TermReference("Echo", "声骸", "Echo", "core_term"),), to_chinese=True)) == {"Echo", "Astrite"}

    ref = UserGlossaryReference(id="tb-001", source="主C", target="main DPS", direction="en", kind="community_term")
    assert select_prompt_references([ref], direction="en") == (ref,) and select_prompt_references([ref], direction="zh") == ()
    assert select_prompt_references([ref], direction="en", official_surfaces=("主c",)) == () and select_prompt_references([ref], direction="en", limit=0) == ()
