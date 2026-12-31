"""Tests for TranslationPlan, RequestPolicy and ProviderProfile."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path

import httpx
import pytest

from tests.test_api_semantic_review import configure_llm
from wuwaterm import llm_transport, sentence
from wuwaterm.application import ContextBefore, Precedent, TranslationContext
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.models import TermRecord
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.term_preparation import TermOccurrence, TermReference
from wuwaterm.translation_plan import (
    PromptTemplates,
    ProviderProfile,
    RequestPolicy,
    SegmentExecutionBudget,
    TranslationPlan,
    build_translation_request_spec,
)


def _plan(text: str, *, locked_text: str | None = None, locks=(), references=(), to_chinese: bool = False,
          **fields) -> TranslationPlan:
    """A plan whose prepared text is the source text unless a test says otherwise."""
    return TranslationPlan(
        source_text=text,
        prepared_text=text,
        locked_text=text if locked_text is None else locked_text,
        locks=locks,
        references=references,
        to_chinese=to_chinese,
        **fields,
    )


def _spec(plan: TranslationPlan, *, policy: RequestPolicy | None = None, **options):
    return build_translation_request_spec(plan, policy=policy or RequestPolicy(), model="m", **options)


def _make_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "terms.db"
    with connect(db_path) as conn:
        initialize(conn)
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (("schema_version", "2"), ("source_commit", "test-commit")),
        )
        insert_records(
            conn,
            [
                TermRecord("resonator", "fixture", "1", "1", "今汐", "Jinhsi"),
                TermRecord("item", "fixture", "2", "2", "星声", "Astrite"),
            ],
        )
        conn.commit()
    return db_path


def test_provider_profile_wire_mapping_and_transport_options():
    deepseek = ProviderProfile()
    assert deepseek.reasoning_extra_body("omit") == {}
    assert deepseek.reasoning_extra_body("disabled") == {"thinking": {"type": "disabled"}}
    assert deepseek.reasoning_extra_body("low") == {
        "thinking": {"type": "enabled"},
        "reasoning_effort": "low",
    }
    assert deepseek.reasoning_extra_body("high") == {
        "thinking": {"type": "enabled"},
        "reasoning_effort": "high",
    }

    omit_all = ProviderProfile(name="no_reasoning_gateway", thinking_protocol="omit_all")
    assert omit_all.reasoning_extra_body("disabled") == {}
    assert omit_all.reasoning_extra_body("low") == {}

    plan = _plan("你好")
    omit_spec = _spec(plan, policy=RequestPolicy(configured_thinking_zh_en="omit"), provider_profile=deepseek)
    assert omit_spec.transport_options() == {}
    assert omit_spec.wire_payload() == {
        "model": "m",
        "messages": [
            {"role": "system", "content": omit_spec.system_prompt},
            {"role": "user", "content": "你好"},
        ],
        "temperature": 0,
    }

    timed_spec = _spec(plan, policy=RequestPolicy(configured_thinking_zh_en="disabled"),
                       provider_profile=deepseek, timeout_override=12.5)
    assert timed_spec.transport_options() == {
        "extra_body": {"thinking": {"type": "disabled"}},
        "timeout_seconds": 12.5,
    }


def test_wire_payload_rejects_extra_body_collision():
    plan = _plan("你好")
    spec = _spec(plan)
    bad = type(spec)(
        model=spec.model,
        messages=spec.messages,
        temperature=spec.temperature,
        extra_body={"model": "override"},
        timeout_seconds=None,
        direction=spec.direction,
        thinking_mode=spec.thinking_mode,
    )
    with pytest.raises(ValueError, match="extra_body may not replace model"):
        bad.wire_payload()


def test_request_policy_repair_window_and_segment_budget():
    policy = RequestPolicy(timeout_seconds=45.0)
    assert policy.paragraph_repair_timeout_seconds(14.9) == (False, None)
    assert policy.paragraph_repair_timeout_seconds(20.0) == (True, 18.0)

    budget = SegmentExecutionBudget(max_corrective_calls=1)
    assert budget.can_use_corrective_call
    budget.consume_corrective_call()
    assert not budget.can_use_corrective_call
    with pytest.raises(RuntimeError, match="exhausted"):
        budget.consume_corrective_call()


def test_translator_plan_and_spec_match_wire_transport(tmp_path: Path, monkeypatch):
    db_path = _make_db(tmp_path)
    configure_llm(monkeypatch, semantic_enabled=False)
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "plan-test-model")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_ZH_EN", "disabled")

    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Jinhsi arrived."}}]}
        )

    translator = SentenceTranslator(
        db_path,
        llm_transport=httpx.MockTransport(handler),
    )
    try:
        # Exact dictionary hit skips planning an LLM call.
        exact, exact_plan = translator.plan_translation("今汐", to_chinese=False)
        assert exact == "Jinhsi"
        assert exact_plan is None

        ctx = TranslationContext(
            before=ContextBefore(source="前置", target="Before"),
            precedents=(
                Precedent(
                    surface="星声",
                    choice="official_pair",
                    rendering="Astrite",
                    snippet="星声",
                    segment_index=0,
                    source_start=0,
                    source_end=2,
                ),
            ),
        )
        ans, plan = translator.plan_translation(
            "今汐来了。", to_chinese=False, context=ctx
        )
        assert ans is None
        assert plan is not None
        spec = translator.build_request_spec(plan)

        out = asyncio.run(
            translator.translate_async(
                "今汐来了。", to_chinese=False, context=ctx
            )
        )
        assert out == "Jinhsi arrived."
        assert len(captured) == 1
        assert captured[0] == spec.wire_payload()
    finally:
        asyncio.run(translator.aclose())
        assert llm_transport.resolve_llm_config()[2] == "plan-test-model"


def test_scoped_speaker_disambiguation_in_plan_messages():
    plan = _plan(
        "椿和Tuner",
        references=(
            TermReference(
                source="椿",
                zh="椿",
                en="Camellya",
                category="resonator",
                occurrences=(TermOccurrence(0, 1, "椿", 0, 0, 1),),
                reason="single_char_name_mention",
            ),
            TermReference(
                source="Tuner",
                zh="调音师",
                en="Tuner",
                category="speaker",
                occurrences=(TermOccurrence(2, 7, "Tuner", 0, 2, 7),),
            ),
            TermReference(
                source="Tuner",
                zh="调谐器",
                en="Tuner",
                category="item",
                occurrences=(TermOccurrence(2, 7, "Tuner", 0, 2, 7),),
            ),
        ),
    )
    spec = _spec(plan)
    assert "Scoped term references:" in spec.system_prompt
    assert "(speaker)" in spec.system_prompt


def test_direction_scoped_policy_identity():
    zh_en_plan = _plan("你好")
    policy_omit = RequestPolicy(configured_thinking_en_zh="omit")
    policy_high = RequestPolicy(configured_thinking_en_zh="high")

    assert _spec(zh_en_plan, policy=policy_omit).wire_payload() == (
        _spec(zh_en_plan, policy=policy_high).wire_payload()
    )
    # The cache key hashes this direction-scoped policy dict.
    assert policy_omit.to_identity_dict(to_chinese=False) == policy_high.to_identity_dict(
        to_chinese=False
    )
    assert policy_omit.to_identity_dict(to_chinese=True) != policy_high.to_identity_dict(
        to_chinese=True
    )
    assert RequestPolicy(max_corrective_calls=1).to_identity_dict(to_chinese=False) != (
        RequestPolicy(max_corrective_calls=0).to_identity_dict(to_chinese=False)
    )


def test_provider_profile_propagates_across_sync_async_and_protected_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from wuwaterm.protected_text import ProtectedStructure, ProtectedText

    db_path = _make_db(tmp_path)
    configure_llm(monkeypatch, semantic_enabled=False)
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "profile-model")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_ZH_EN", "disabled")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_EN_ZH", "disabled")

    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": body["messages"][-1]["content"]}}]},
        )

    omit_profile = ProviderProfile(name="omit_gateway", thinking_protocol="omit_all")
    omit_translator = SentenceTranslator(
        db_path,
        llm_transport=httpx.MockTransport(handler),
        provider_profile=omit_profile,
    )
    default_translator = SentenceTranslator(
        db_path,
        llm_transport=httpx.MockTransport(handler),
    )
    try:
        protected = ProtectedText(
            ("", "你好世界", ""),
            (ProtectedStructure("<b>"), ProtectedStructure("</b>")),
        )
        asyncio.run(omit_translator.translate_async("你好世界", to_chinese=False))
        asyncio.run(
            omit_translator.translate_protected_async(protected, to_chinese=False)
        )
        assert len(captured) == 2
        for body in captured:
            assert "thinking" not in body
            assert "reasoning_effort" not in body

        captured.clear()
        asyncio.run(default_translator.translate_async("你好世界", to_chinese=False))
        assert len(captured) == 1
        for body in captured:
            assert body.get("thinking") == {"type": "disabled"}
    finally:
        asyncio.run(omit_translator.aclose())
        asyncio.run(default_translator.aclose())


def test_paragraph_repair_passes_its_attempt_kind_and_instruction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = _make_db(tmp_path)
    configure_llm(monkeypatch, semantic_enabled=False)
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "corrective-model")

    recorded_specs: list[tuple[str, str]] = []
    real_build_spec = sentence.build_translation_request_spec

    def spy_build_spec(plan, **kwargs):
        spec = real_build_spec(plan, **kwargs)
        recorded_specs.append((spec.attempt_kind, spec.system_prompt))
        return spec

    monkeypatch.setattr(sentence, "build_translation_request_spec", spy_build_spec)

    repair_calls: list[dict] = []

    def repair_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        repair_calls.append(body)
        if len(repair_calls) == 1:
            return httpx.Response(200, json={"choices": [{"message": {"content": "一段话。"}}]})
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "<te href=1>第一段。</te>\n\n第二段。"}}]}
        )

    t_repair = SentenceTranslator(
        db_path, llm_transport=httpx.MockTransport(repair_handler)
    )
    try:
        ctx = TranslationContext(before=ContextBefore(source="Prev", target="前文"))
        out = asyncio.run(
            t_repair.translate_async("<te href=1>Para one.</te>\n\nPara two.", to_chinese=True, context=ctx)
        )
        assert out == "<te href=1>第一段。</te>\n\n第二段。"
        assert [kind for kind, _ in recorded_specs] == ["initial", "paragraph_repair"]
        instruction = PromptTemplates().format_paragraph_repair_instruction(2)
        first, second = (call["messages"][0]["content"] for call in repair_calls)
        assert instruction not in first and instruction in second
    finally:
        asyncio.run(t_repair.aclose())


def test_build_translation_prompt_shares_structured_references_without_changing_the_request():
    from wuwaterm.domain_knowledge import DomainKnowledgeCandidate
    from wuwaterm.translation_plan import build_translation_prompt

    plan = _plan(
        "今汐与冷凝",
        references=(TermReference(source="今汐", zh="今汐", en="Jinhsi", category="resonator"),),
        domain_knowledge_candidates=(
            DomainKnowledgeCandidate(
                entity_id="element:glacio",
                source_surface="冷凝",
                zh="冷凝",
                en="Glacio",
                entity_type="element",
                trust_tier="official_authoritative",
                retrieval_channel="lexical_alias",
                score=0.9,
                context_gloss="Ice-aligned element.",
            ),
        ),
        knowledge_revision="f" * 64,
    )
    built = build_translation_prompt(plan)
    assert built.rendered_references.knowledge_revision == "f" * 64
    assert [
        (item.kind, item.source, item.zh, item.en, item.entity_id, item.gloss)
        for item in built.rendered_references.items
    ] == [
        ("dictionary_reference", "今汐", "今汐", "Jinhsi", None, None),
        (
            "domain_knowledge",
            "冷凝",
            "冷凝",
            "Glacio",
            "element:glacio",
            None,
        ),
    ]

    plan_without_rev = replace(plan, knowledge_revision=None)
    policy = RequestPolicy()
    spec_with = _spec(plan, policy=policy)
    spec_without = _spec(plan_without_rev, policy=policy)
    assert spec_with.wire_payload() == spec_without.wire_payload()


def test_zh_en_prompt_bytes_unchanged_after_en_zh_naturalness_update():
    from wuwaterm.application import DocumentAnchor
    from wuwaterm.termbase import UserGlossaryReference
    from wuwaterm.translation_plan import EN_ZH_NATURALNESS_INSTRUCTION

    lock_tok = "__WUWA_TERM_0123456789abcdef_0000__"
    ctx = TranslationContext(
        before=ContextBefore(source="前置", target="Prev"),
        precedents=(
            Precedent(
                surface="星声",
                choice="official_pair",
                rendering="Astrite",
                snippet="星声",
                segment_index=0,
                source_start=0,
                source_end=2,
            ),
        ),
        document_anchor=DocumentAnchor(topic="战斗", active_entities=("今汐",)),
        user_glossary_references=(
            UserGlossaryReference(
                id="ug-1",
                source="主C",
                target="main DPS",
                direction="en",
                kind="community_term",
                note="Role.",
            ),
        ),
    )
    zh_en_plan = _plan(
        "今汐和声骸来了",
        locked_text=f"今汐和{lock_tok}来了",
        locks=((lock_tok, "声骸", "Echo"),),
        references=(TermReference(source="今汐", zh="今汐", en="Jinhsi", category="resonator"),),
        context=ctx,
    )
    assert EN_ZH_NATURALNESS_INSTRUCTION not in _spec(zh_en_plan).system_prompt


def test_singular_pronoun_and_media_identifier_instructions_are_conditional():
    from wuwaterm.translation_plan import (
        EN_ZH_SINGULAR_PRONOUN_INSTRUCTION,
        MEDIA_IDENTIFIER_INSTRUCTION,
    )

    plain = _spec(_plan("The Resonator listens.", to_chinese=True)).system_prompt
    assert EN_ZH_SINGULAR_PRONOUN_INSTRUCTION not in plain
    assert MEDIA_IDENTIFIER_INSTRUCTION not in plain

    pronoun = _spec(_plan("Rover drew their blade.", to_chinese=True)).system_prompt
    assert EN_ZH_SINGULAR_PRONOUN_INSTRUCTION in pronoun
    assert MEDIA_IDENTIFIER_INSTRUCTION not in pronoun
    # A word that merely starts with the letters is not a pronoun.
    assert EN_ZH_SINGULAR_PRONOUN_INSTRUCTION not in _spec(
        _plan("Themisto is a star.", to_chinese=True)
    ).system_prompt

    media = _spec(_plan("See File:Map_Layer.png for details.", to_chinese=True)).system_prompt
    assert MEDIA_IDENTIFIER_INSTRUCTION in media
    assert EN_ZH_SINGULAR_PRONOUN_INSTRUCTION not in media

    # The file-name rule is two-way; the English pronoun rule is en->zh only.
    zh_media = _spec(_plan("见 File:地图.png。")).system_prompt
    assert MEDIA_IDENTIFIER_INSTRUCTION in zh_media
    assert EN_ZH_SINGULAR_PRONOUN_INSTRUCTION not in _spec(
        _plan("他们来了。")
    ).system_prompt
    assert EN_ZH_SINGULAR_PRONOUN_INSTRUCTION in _spec(
        _plan("They hurt themself.", to_chinese=True)
    ).system_prompt


def test_media_identifier_detection_is_linear_and_ascii_bounded():
    import time

    from wuwaterm.translation_plan import _MEDIA_IDENTIFIER_RE

    # A prefix that merely ends in "file:" is not a File: identifier.
    assert _MEDIA_IDENTIFIER_RE.search("profile:foo") is None
    assert _MEDIA_IDENTIFIER_RE.search("File:Map_Layer.png")
    # A following CJK character is not an ASCII word character, so the
    # extension still ends at a boundary there.
    assert _MEDIA_IDENTIFIER_RE.search("请看icon.png文件")
    assert _MEDIA_IDENTIFIER_RE.search("附件地图.webp。")
    assert _MEDIA_IDENTIFIER_RE.search("icon.pngx") is None

    # Linear in the source length: one character looked ahead per position,
    # never a quadratic backtrack over a long Chinese run.
    started = time.perf_counter()
    assert _MEDIA_IDENTIFIER_RE.search("鸣" * 20000) is None
    assert time.perf_counter() - started < 0.1


def test_en_zh_official_terms_are_references_beside_the_naturalness_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from wuwaterm.translation_plan import EN_ZH_NATURALNESS_INSTRUCTION

    db_path = tmp_path / "terms.db"
    with connect(db_path) as conn:
        initialize(conn)
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (("schema_version", "2"), ("source_commit", "test-commit")),
        )
        insert_records(
            conn,
            [
                TermRecord("echo", "fixture", "1", "1", "声骸", "Echo"),
                TermRecord("item", "fixture", "2", "2", "星声", "Astrite"),
            ],
        )
        conn.commit()
    configure_llm(monkeypatch, semantic_enabled=False)

    translator = SentenceTranslator(db_path)
    try:
        _exact, plan = translator.plan_translation(
            "Use Echo and Astrite on PC.", to_chinese=True
        )
        assert plan is not None
        spec = translator.build_request_spec(plan)
        assert EN_ZH_NATURALNESS_INSTRUCTION in spec.system_prompt
        assert plan.locks == ()
        assert [ref.en for ref in plan.references] == ["Echo", "Astrite"]
    finally:
        asyncio.run(translator.aclose())


def test_collision_references_need_document_evidence():
    from wuwaterm.document_anchor import DocumentAnchor
    from wuwaterm.domain_knowledge import DomainKnowledgeCandidate, StructuredEntityFact
    from wuwaterm.termbase import UserGlossaryReference
    from wuwaterm.translation_plan import assemble_domain_knowledge

    nasa = (
        "NASA sent a Rover to the station on Mars. The vehicle took photographs of "
        "the surrounding rocks and sent the results back to Earth."
    )
    station = DomainKnowledgeCandidate(
        "area:station", "station", "天槎空间站", "SkyArk Space Station", "area",
        "official_authoritative", "lexical_alias", 0.9,
    )
    for source, allowed in (
        (nasa, False),
        ("Zenless Zone Zero: Rover arrives.", False),
        ("Rover fights an Echo.", True),
        (nasa + " Rover fights an Echo.", True),
        (nasa + " Rover and Encore arrive.", True),
        (nasa + " Jinhsi arrives.", True),
    ):
        refs = tuple(
            TermReference(
                en, zh, en, category,
                occurrences=(TermOccurrence(source.index(en), source.index(en) + len(en), en),),
            )
            for en, zh, category in (
                ("Rover", "漂泊者", "core_term"), ("Mars", "马尔斯", "speaker"),
                ("Echo", "声骸", "core_term"), ("Encore", "安可", "resonator"),
                ("Jinhsi", "今汐", "resonator"),
            )
            if en in source
        )
        render = assemble_domain_knowledge(
            source_text=source, to_chinese=True, references=refs,
            domain_knowledge_candidates=(station,) if "station" in source else (),
            structured_facts=(
                StructuredEntityFact("role:1", "Rover", "性别: 女", anchored=True),
            ),
        )
        spec = _spec(_plan(
            source, to_chinese=True, references=refs,
            domain_knowledge_render=render,
        ))
        for ref in refs:
            assert (ref.zh in spec.system_prompt) is allowed
        if not allowed:
            assert "天槎空间站" not in spec.system_prompt
            assert "性别: 女" not in spec.system_prompt
            assert not spec.rendered_prompt_references.items

    rover = TermReference("Rover", "漂泊者", "Rover", "core_term")
    for context in (
        TranslationContext(document_anchor=DocumentAnchor(section_path=("Wuthering Waves",))),
        TranslationContext(before=ContextBefore("Resonator training", "共鸣者训练")),
        TranslationContext(user_glossary_references=(
            UserGlossaryReference("1", "station", "基地", "zh", "preferred_term"),
        )),
    ):
        spec = _spec(_plan(nasa, to_chinese=True, references=(rover,), context=context))
        assert "Rover = 漂泊者" in spec.system_prompt


def test_multi_batch_system_prompt_shares_long_static_prefix():
    from wuwaterm.document_anchor import DocumentAnchor
    from wuwaterm.termbase import UserGlossaryReference
    from wuwaterm.translation_plan import (
        CONTEXT_RULES_INSTRUCTION,
        CONTEXTUAL_REFERENCE_INSTRUCTION,
        EN_ZH_NATURALNESS_INSTRUCTION,
        EN_ZH_SINGULAR_PRONOUN_INSTRUCTION,
        MEMORY_REFERENCE_INSTRUCTION,
        UNTRUSTED_SOURCE_INSTRUCTION,
        USER_GLOSSARY_INSTRUCTION,
        ZH_EN_ARTICLE_HINT,
        ZH_EN_FIDELITY_INSTRUCTION,
        MemoryReference,
        build_translation_prompt,
    )

    def lcp_len(a: str, b: str) -> int:
        for i, (ca, cb) in enumerate(zip(a, b)):
            if ca != cb:
                return i
        return min(len(a), len(b))

    ctx1_zh = TranslationContext(
        before=ContextBefore(source="第一段原文", target="First paragraph."),
        document_anchor=DocumentAnchor(topic="版本更新", section_heading="角色"),
        user_glossary_references=(
            UserGlossaryReference("1", "主C", "main DPS", "en", "community_term"),
        ),
        memory_references=(
            MemoryReference("测试句一", "Test sentence one.", "similar"),
        ),
    )
    ctx2_zh = TranslationContext(
        before=ContextBefore(source="第二段原文", target="Second paragraph."),
        document_anchor=DocumentAnchor(topic="版本更新", section_heading="武器"),
        user_glossary_references=(
            UserGlossaryReference("2", "副C", "sub DPS", "en", "community_term"),
        ),
        memory_references=(
            MemoryReference("测试句二", "Test sentence two.", "similar"),
        ),
    )
    p1_zh = _plan(
        "今汐和声骸。",
        locked_text="__WUWA_TERM_0123456789abcdef_0000__和声骸。",
        locks=(("__WUWA_TERM_0123456789abcdef_0000__", "今汐", "Jinhsi"),),
        references=(TermReference("声骸", "声骸", "Echo", "core_term"),),
        context=ctx1_zh,
    )
    p2_zh = _plan(
        "长离和星声。",
        locked_text="__WUWA_TERM_0123456789abcdef_0001__和星声。",
        locks=(("__WUWA_TERM_0123456789abcdef_0001__", "长离", "Changli"),),
        references=(TermReference("星声", "星声", "Astrite", "item"),),
        context=ctx2_zh,
    )
    zh1 = build_translation_prompt(p1_zh).messages[0]["content"]
    zh2 = build_translation_prompt(p2_zh).messages[0]["content"]
    zh_lcp = lcp_len(zh1, zh2)
    assert zh_lcp >= 1500
    assert zh_lcp / min(len(zh1), len(zh2)) >= 0.60
    zh_required = (
        UNTRUSTED_SOURCE_INSTRUCTION,
        CONTEXT_RULES_INSTRUCTION,
        ZH_EN_FIDELITY_INSTRUCTION,
        CONTEXTUAL_REFERENCE_INSTRUCTION,
        ZH_EN_ARTICLE_HINT,
        USER_GLOSSARY_INSTRUCTION,
        MEMORY_REFERENCE_INSTRUCTION,
        "Placeholder tokens (such as __WUWA_TERM_...__) are mandatory syntax:",
    )
    for prompt in (zh1, zh2):
        dynamic_start = prompt.index("Locked terms:\n")
        assert dynamic_start < prompt.index("Dictionary term references:\n")
        for block in zh_required:
            assert prompt.index(block) < dynamic_start

    ctx1_en = TranslationContext(
        before=ContextBefore(source="Prev one.", target="前一段。"),
        document_anchor=DocumentAnchor(topic="Guide", section_heading="Build"),
        user_glossary_references=(
            UserGlossaryReference("1", "main DPS", "主C", "zh", "community_term"),
        ),
    )
    ctx2_en = TranslationContext(
        before=ContextBefore(source="Prev two.", target="第二段。"),
        document_anchor=DocumentAnchor(topic="Guide", section_heading="Team"),
        user_glossary_references=(
            UserGlossaryReference("2", "sub DPS", "副C", "zh", "community_term"),
        ),
    )
    p1_en = _plan(
        "They used {0} and an Echo.",
        references=(TermReference("Echo", "声骸", "Echo", "core_term"),),
        to_chinese=True,
        context=ctx1_en,
    )
    p2_en = _plan(
        "Changli collects Astrite.",
        references=(
            TermReference("Changli", "长离", "Changli", "resonator"),
            TermReference("Astrite", "星声", "Astrite", "item"),
        ),
        to_chinese=True,
        context=ctx2_en,
    )
    en1 = build_translation_prompt(p1_en).messages[0]["content"]
    en2 = build_translation_prompt(p2_en).messages[0]["content"]
    en_lcp = lcp_len(en1, en2)
    assert en_lcp >= 1500
    assert en_lcp / min(len(en1), len(en2)) >= 0.60
    en_required = (
        UNTRUSTED_SOURCE_INSTRUCTION,
        EN_ZH_NATURALNESS_INSTRUCTION,
        CONTEXT_RULES_INSTRUCTION,
        CONTEXTUAL_REFERENCE_INSTRUCTION,
        USER_GLOSSARY_INSTRUCTION,
    )
    for prompt in (en1, en2):
        dynamic_start = prompt.index("Dictionary term references:\n")
        for block in en_required:
            assert prompt.index(block) < dynamic_start
    assert EN_ZH_SINGULAR_PRONOUN_INSTRUCTION in en1
    assert en1.index(EN_ZH_SINGULAR_PRONOUN_INSTRUCTION) >= en_lcp
    assert EN_ZH_SINGULAR_PRONOUN_INSTRUCTION not in en2
    assert "Keep all placeholders exactly unchanged." in en1
    assert "Keep all placeholders exactly unchanged." not in en2


def test_selected_address_disambiguates_only_speaker_references():
    from wuwaterm.domain_knowledge import AtomicFact
    from wuwaterm.translation_plan import assemble_domain_knowledge

    text = "Elaine is called Detective in Wuthering Waves."
    speaker = TermReference(
        "Elaine", "伊莱", "Elaine", "speaker", (TermOccurrence(0, 6, "Elaine", 0, 0, 6),),
    )
    fact = AtomicFact(
        "address", 1, "伊蕾因被称为警探", "favor_address", "伊蕾因", "Elaine",
        (("elaine",),), ("Detective",),
    )

    def prompt(*refs: TermReference) -> str:
        render = assemble_domain_knowledge(
            source_text=text, to_chinese=True, references=refs, atomic_facts=(fact,),
        )
        plan = _plan(text, references=refs, to_chinese=True, domain_knowledge_render=render)
        return _spec(plan).system_prompt

    assert "Elaine = 伊莱 (speaker) / 伊蕾因 (speaker)" in prompt(speaker)
    official = replace(speaker, category="resonator")
    assert "Elaine = 伊莱 (speaker) / 伊蕾因" not in prompt(speaker, official)
    assert "Elaine = 伊莱\n" in prompt(official)
