"""Tests for TranslationPlan, RequestPolicy, ProviderProfile, and request identity."""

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
    DEFAULT_PROVIDER_PROFILE,
    PromptTemplates,
    ProviderProfile,
    RequestPolicy,
    SegmentExecutionBudget,
    TranslationPlan,
    build_paragraph_repair_request_spec,
    build_timeout_fallback_request_spec,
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
        configured_thinking_mode=spec.configured_thinking_mode,
    )
    with pytest.raises(ValueError, match="extra_body may not replace model"):
        bad.wire_payload()


def test_request_policy_fallback_repair_and_segment_budget():
    auto_policy = RequestPolicy(configured_thinking_en_zh="auto", timeout_seconds=45.0)
    assert auto_policy.resolve_initial_thinking_mode(
        to_chinese=True, locked_text="Short line.", lock_count=1
    ) == "low"
    assert auto_policy.resolve_initial_thinking_mode(
        to_chinese=True, locked_text="Short line.", lock_count=4
    ) == "disabled"
    assert auto_policy.allows_timeout_fallback(to_chinese=True, initial_thinking_mode="low")
    assert not auto_policy.allows_timeout_fallback(
        to_chinese=True, initial_thinking_mode="disabled"
    )
    assert not auto_policy.allows_timeout_fallback(to_chinese=False, initial_thinking_mode="low")

    assert auto_policy.timeout_fallback_seconds(None) == 20.0
    assert auto_policy.timeout_fallback_seconds(19.0) == 17.0
    assert auto_policy.timeout_fallback_seconds(9.5) is None

    assert (
        auto_policy.paragraph_repair_thinking_mode(
            to_chinese=True, initial_thinking_mode="disabled", lock_count=2
        )
        == "low"
    )
    assert (
        auto_policy.paragraph_repair_thinking_mode(
            to_chinese=True, initial_thinking_mode="disabled", lock_count=4
        )
        == "disabled"
    )
    explicit_disabled = RequestPolicy(configured_thinking_en_zh="disabled")
    assert (
        explicit_disabled.paragraph_repair_thinking_mode(
            to_chinese=True, initial_thinking_mode="disabled", lock_count=0
        )
        == "disabled"
    )
    assert auto_policy.paragraph_repair_timeout_seconds(14.9) == (False, None)
    assert auto_policy.paragraph_repair_timeout_seconds(20.0) == (True, 18.0)

    budget = SegmentExecutionBudget(max_corrective_calls=1)
    assert budget.can_use_corrective_call
    budget.consume_corrective_call()
    assert not budget.can_use_corrective_call
    with pytest.raises(RuntimeError, match="exhausted"):
        budget.consume_corrective_call()


def test_request_identity_separation_and_random_lock_rules():
    plan = _plan("你好", references=(TermReference(source="声骸", zh="声骸", en="Echo", category="core_term"),))
    policy_a = RequestPolicy(
        configured_thinking_zh_en="disabled",
        max_corrective_calls=1,
    )
    policy_b = RequestPolicy(
        configured_thinking_zh_en="disabled",
        max_corrective_calls=0,
    )
    spec_a = _spec(plan, policy=policy_a)
    spec_b = _spec(plan, policy=policy_b)

    req_a = spec_a.request_identity()
    req_b = spec_b.request_identity()
    assert req_a.request_sha256 == req_b.request_sha256
    assert req_a.exact_reuse_allowed is True
    # Policy separation lives in the translation cache key, which covers this dict.
    assert policy_a.to_identity_dict(to_chinese=False) != policy_b.to_identity_dict(
        to_chinese=False
    )

    # Random placeholder nonces keep normalized_request_sha256 equal while keeping
    # exact request_sha256 distinct and forbidding exact reuse.
    locked = [
        _plan("Astrite", to_chinese=True, locked_text=f"__WUWA_TERM_{nonce}_0000__",
              locks=((f"__WUWA_TERM_{nonce}_0000__", "星声", "Astrite"),))
        for nonce in ("1111111111111111", "2222222222222222")
    ]
    id_1, id_2 = [
        _spec(plan, policy=policy_a).request_identity(effective_timeout_seconds=45.0) for plan in locked
    ]
    assert id_1.exact_reuse_allowed is False
    assert id_1.request_sha256 != id_2.request_sha256
    assert id_1.normalized_request_sha256 == id_2.normalized_request_sha256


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
        en_zh_protocol=True,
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
    en_zh_plan = _plan("Hello.", to_chinese=True)
    policy_omit = RequestPolicy(configured_thinking_en_zh="omit")
    policy_auto = RequestPolicy(configured_thinking_en_zh="auto")

    zh_spec_omit = _spec(zh_en_plan, policy=policy_omit)
    zh_spec_auto = _spec(zh_en_plan, policy=policy_auto)
    assert zh_spec_omit.request_identity() == zh_spec_auto.request_identity()
    # The cache key hashes this direction-scoped policy dict.
    assert policy_omit.to_identity_dict(to_chinese=False) == policy_auto.to_identity_dict(
        to_chinese=False
    )

    en_spec_omit = _spec(en_zh_plan, policy=policy_omit, thinking_mode_override="disabled")
    en_spec_auto = _spec(en_zh_plan, policy=policy_auto, thinking_mode_override="disabled")
    assert en_spec_omit.request_identity() == en_spec_auto.request_identity()
    assert policy_omit.to_identity_dict(to_chinese=True) != policy_auto.to_identity_dict(
        to_chinese=True
    )


def test_en_zh_auto_retry_ignores_hostile_failure_reason(tmp_path: Path, monkeypatch):
    db_path = _make_db(tmp_path)
    configure_llm(monkeypatch, semantic_enabled=False)
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_EN_ZH", "auto")

    class HostileObject:
        def __hash__(self) -> int:
            raise RuntimeError("boom")

        def __eq__(self, other: object) -> bool:
            raise RuntimeError("boom")

        def __str__(self) -> str:
            raise RuntimeError("boom")

    class RaisingReasonError(llm_transport.LLMTranslationError):
        def __init__(self) -> None:
            RuntimeError.__init__(self, "unavailable")
            self.user_message = "unavailable"

        @property
        def reason(self) -> str:
            raise RuntimeError("boom")

    async def fail_with_hostile(*args, **kwargs):
        raise RaisingReasonError()

    monkeypatch.setattr("wuwaterm.sentence._call_llm_async", fail_with_hostile)
    translator = SentenceTranslator(db_path)
    try:
        with pytest.raises(RaisingReasonError):
            asyncio.run(
                translator.translate_async(
                    "Should this short line retry safely?",
                    to_chinese=True,
                    propagate_errors=True,
                )
            )

        async def fail_with_object(*args, **kwargs):
            raise llm_transport.LLMTranslationError(
                "unavailable", reason=HostileObject()  # type: ignore[arg-type]
            )

        monkeypatch.setattr("wuwaterm.sentence._call_llm_async", fail_with_object)
        with pytest.raises(llm_transport.LLMTranslationError):
            asyncio.run(
                translator.translate_async(
                    "Should this short line retry safely?",
                    to_chinese=True,
                    propagate_errors=True,
                )
            )
    finally:
        asyncio.run(translator.aclose())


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


def test_omit_all_auto_skips_futile_timeout_fallback_and_repair_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = _make_db(tmp_path)
    configure_llm(monkeypatch, semantic_enabled=False)
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "omit-auto-model")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_EN_ZH", "auto")

    omit_profile = ProviderProfile(name="omit_gateway", thinking_protocol="omit_all")
    auto_policy = RequestPolicy(configured_thinking_en_zh="auto", timeout_seconds=45.0)
    assert DEFAULT_PROVIDER_PROFILE.distinguishes_thinking_modes("low", "disabled") is True
    assert omit_profile.distinguishes_thinking_modes("low", "disabled") is False
    assert (
        auto_policy.allows_timeout_fallback(
            to_chinese=True, initial_thinking_mode="low", provider_profile=omit_profile
        )
        is False
    )
    assert (
        auto_policy.paragraph_repair_thinking_mode(
            to_chinese=True,
            initial_thinking_mode="disabled",
            lock_count=1,
            provider_profile=omit_profile,
        )
        == "disabled"
    )

    calls = 0

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("timed out", request=request)

    translator = SentenceTranslator(
        db_path,
        llm_transport=httpx.MockTransport(timeout_handler),
        provider_profile=omit_profile,
    )
    try:
        with pytest.raises(llm_transport.LLMTranslationError):
            asyncio.run(
                translator.translate_async(
                    "Short line that times out.",
                    to_chinese=True,
                    propagate_errors=True,
                )
            )
        assert calls == 1
    finally:
        asyncio.run(translator.aclose())


def test_corrective_attempt_kinds_and_prompt_template_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = _make_db(tmp_path)
    configure_llm(monkeypatch, semantic_enabled=False)
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "corrective-model")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_EN_ZH", "auto")

    # Direct corrective spec helper unit checks
    repair_plan = _plan("One.\n\nTwo.", to_chinese=True)
    policy_auto = RequestPolicy(configured_thinking_en_zh="auto", timeout_seconds=45.0)
    timeout_spec = build_timeout_fallback_request_spec(
        repair_plan, policy=policy_auto, model="m", timeout_override=20.0
    )
    assert timeout_spec.attempt_kind == "timeout_fallback"
    assert timeout_spec.thinking_mode == "disabled"
    assert timeout_spec.timeout_seconds == 20.0

    repair_spec = build_paragraph_repair_request_spec(
        repair_plan,
        policy=policy_auto,
        paragraphs=2,
        initial_thinking_mode="disabled",
        model="m",
        timeout_override=30.0,
    )
    assert repair_spec.attempt_kind == "paragraph_repair"
    assert repair_spec.thinking_mode == "low"
    assert "exactly 2 paragraphs" in repair_spec.system_prompt

    # Corrective template change leaves the initial RequestIdentity alone but
    # changes the paragraph-repair prompt; the cache key additionally covers
    # the templates digest.
    altered_plan = _plan(
        "One.\n\nTwo.",
        to_chinese=True,
        prompt_templates=PromptTemplates(
            paragraph_repair_template="\nReturn {paragraphs} paragraphs strictly matching source breaks."
        ),
    )
    init_a = _spec(repair_plan, policy=policy_auto)
    init_b = _spec(altered_plan, policy=policy_auto)
    assert init_a.request_identity() == init_b.request_identity()
    assert build_paragraph_repair_request_spec(
        altered_plan,
        policy=policy_auto,
        paragraphs=2,
        initial_thinking_mode="disabled",
        model="m",
        timeout_override=30.0,
    ).system_prompt != repair_spec.system_prompt

    # Production translate_async timeout_fallback and paragraph_repair pass attempt_kind cleanly.
    recorded_specs: list[tuple[str, str]] = []
    real_build_spec = sentence.build_translation_request_spec

    def spy_build_spec(plan, **kwargs):
        spec = real_build_spec(plan, **kwargs)
        recorded_specs.append((spec.attempt_kind, spec.system_prompt))
        return spec

    monkeypatch.setattr(sentence, "build_translation_request_spec", spy_build_spec)

    timeout_phase = {"n": 0}

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        timeout_phase["n"] += 1
        if timeout_phase["n"] == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "好的。"}}]})

    t_timeout = SentenceTranslator(
        db_path, llm_transport=httpx.MockTransport(fallback_handler)
    )
    try:
        out = asyncio.run(t_timeout.translate_async("Short line.", to_chinese=True))
        assert out == "好的。"
        assert [kind for kind, _ in recorded_specs] == ["initial", "timeout_fallback"]
    finally:
        asyncio.run(t_timeout.aclose())

    recorded_specs.clear()
    repair_calls: list[dict] = []
    orig_template = sentence._PARAGRAPH_REPAIR_INSTRUCTION_TEMPLATE
    monkeypatch.setattr(
        sentence,
        "_PARAGRAPH_REPAIR_INSTRUCTION_TEMPLATE",
        orig_template + " Do not merge them.",
    )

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
        assert "Do not merge them." in repair_calls[1]["messages"][0]["content"]
    finally:
        asyncio.run(t_repair.aclose())


def test_build_translation_prompt_shares_structured_references_without_changing_identity():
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
    assert spec_with.request_identity() == spec_without.request_identity()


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
    default_policy = RequestPolicy()
    exp_policy = RequestPolicy(en_zh_soft_reference_categories=("echo", "item"))
    default_prompt = _spec(zh_en_plan, policy=default_policy).system_prompt
    assert _spec(zh_en_plan, policy=exp_policy).system_prompt == default_prompt
    assert EN_ZH_NATURALNESS_INSTRUCTION not in default_prompt
    assert default_policy.to_identity_dict(to_chinese=False) == exp_policy.to_identity_dict(to_chinese=False)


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


def test_en_zh_naturalness_boundary_and_soft_reference_categories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from wuwaterm.translation_plan import EN_ZH_NATURALNESS_INSTRUCTION

    default_policy = RequestPolicy()
    soft_policy = RequestPolicy(en_zh_soft_reference_categories=("echo",))
    assert default_policy.en_zh_soft_reference_categories == ()
    assert "en_zh_soft_reference_categories" not in default_policy.to_identity_dict(to_chinese=True)
    assert soft_policy.to_identity_dict(to_chinese=True)["en_zh_soft_reference_categories"] == ["echo"]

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

    # The default G4 translator delivers official en->zh terms as soft
    # references and keeps EN_ZH_NATURALNESS_INSTRUCTION.
    default_translator = SentenceTranslator(db_path)
    try:
        _ex, default_plan = default_translator.plan_translation(
            "Use Echo and Astrite on PC.", to_chinese=True
        )
        assert default_plan is not None
        default_spec = default_translator.build_request_spec(default_plan)
        assert EN_ZH_NATURALNESS_INSTRUCTION in default_spec.system_prompt
        assert default_plan.locks == ()
        assert [ref.en for ref in default_plan.references] == ["Echo", "Astrite"]
        assert default_spec.term_planning is not None
        assert default_spec.term_planning.guidance_mode == "contextual_candidates"
    finally:
        asyncio.run(default_translator.aclose())

    # Enabled soft_reference_categories demotes matching category to reference and restores cleanly.
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": body["messages"][1]["content"].replace("Echo", "声骸")}}]}
        )

    soft_translator = SentenceTranslator(
        db_path,
        llm_transport=httpx.MockTransport(handler),
        en_zh_soft_reference_categories=("echo",),
    )
    try:
        out = asyncio.run(soft_translator.translate_async("Use Echo and Astrite on PC.", to_chinese=True))
        assert out == "Use 声骸 and 星声 on PC."
        assert len(captured) == 1
        locked_section, ref_section = captured[0]["messages"][0]["content"].split(
            "Dictionary term references:", 1
        )
        assert "= 声骸" not in locked_section
        assert "= 星声" in locked_section
        assert "Echo = 声骸" in ref_section
        assert "Echo" in captured[0]["messages"][1]["content"]
    finally:
        asyncio.run(soft_translator.aclose())


@pytest.mark.parametrize(
    ("prefix", "surface", "allowed"),
    [
        ("Zenless Zone Zero", "Lucy", False),
        ("Wuthering Waves\n\nZZZ", "Lucy", False),
        ("Wuthering Waves", "Lucy", True),
        ("", "Lucy", False),
        ("", "Mornye", True),
    ],
)
def test_archive_scope_keeps_pronouns_across_work_switches(prefix, surface, allowed):
    from wuwaterm.domain_knowledge import StructuredEntityFact
    from wuwaterm.translation_plan import assemble_request_evidence

    source = f"{surface} uses her ability."
    zh = "露西" if surface == "Lucy" else "莫宁"
    facts = tuple(
        StructuredEntityFact("resonator:1", surface, hint, zh=zh, en=surface, anchored=True)
        for hint in ("性别: 女", "共鸣能力: 能力名", "衣装: 服装名")
    )
    context = TranslationContext(before=ContextBefore(prefix, "前文")) if prefix else None
    evidence = assemble_request_evidence(
        source_text=source, to_chinese=True, context=context,
        locks=(("placeholder", zh, surface),), structured_facts=facts,
    )
    assert "性别: 女" in evidence.domain_knowledge.body
    assert ("共鸣能力:" in evidence.domain_knowledge.body) is allowed
    assert ("衣装:" in evidence.domain_knowledge.body) is allowed


@pytest.mark.parametrize(
    ("source", "zh", "en", "category", "allowed"),
    [
        ("本杰明下雨前到家了吗？", "本杰明", "Benjamin", "speaker", False),
        ("安娜下雨前到家了吗？", "安娜", "Anna", "resonator", False),
        ("安娜的共鸣链有必要抽满吗？", "安娜", "Anna", "resonator", True),
        ("露希尔值得抽吗？", "露希尔", "Lucielle", "resonator", True),
        # ADR 0017: a faction of the game is evidence for a dialogue label.
        ("伤痕加入了残星会", "伤痕", "Scar", "speaker", True),
        (
            "黑石集团周四公布第三季度财报，管理资产规模再创新高。公司首席执行官表示，"
            "房地产基金的赎回压力正在缓解。受此消息影响，股价盘前上涨。",
            "黑石", "Tacetite", "core_term", False,
        ),
    ],
)
def test_names_need_document_evidence_in_chinese_sources(source, zh, en, category, allowed):
    from wuwaterm.translation_plan import assemble_request_evidence

    occurrence = TermOccurrence(source.index(zh), source.index(zh) + len(zh), zh)
    evidence = assemble_request_evidence(
        source_text=source, to_chinese=False,
        references=(TermReference(zh, zh, en, category, occurrences=(occurrence,)),),
    )
    assert bool(evidence.domain_knowledge.admitted_references) is allowed
    # A hard lock already confirms the request.
    locked = assemble_request_evidence(
        source_text=source, to_chinese=False,
        locks=(("__WUWA_TERM_0__", "声骸", "Echo"),),
        references=(TermReference(zh, zh, en, category, occurrences=(occurrence,)),),
    )
    assert locked.domain_knowledge.admitted_references


def test_collision_references_need_document_evidence():
    from wuwaterm.document_anchor import DocumentAnchor
    from wuwaterm.domain_knowledge import DomainKnowledgeCandidate, StructuredEntityFact
    from wuwaterm.termbase import UserGlossaryReference
    from wuwaterm.translation_plan import assemble_request_evidence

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
        (nasa + " Rover left the Fractsidus's camp.", True),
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
        evidence = assemble_request_evidence(
            source_text=source, to_chinese=True, references=refs,
            domain_knowledge_candidates=(station,) if "station" in source else (),
            structured_facts=(
                StructuredEntityFact("role:1", "Rover", "性别: 女", anchored=True),
            ),
        )
        spec = _spec(_plan(
            source, to_chinese=True, references=refs,
            domain_knowledge_render=evidence.domain_knowledge, evidence_ledger=evidence.ledger,
        ))
        for ref in refs:
            assert (ref.zh in spec.system_prompt) is allowed
        if not allowed:
            assert "天槎空间站" not in spec.system_prompt
            assert "性别: 女" not in spec.system_prompt
            assert not spec.rendered_prompt_references.items
            assert not evidence.ledger.prompt_mentions()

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
