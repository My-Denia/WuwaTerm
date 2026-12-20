"""Parallel passages are first-pass background, independent of term admission."""

import asyncio
import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from tests.conftest import make_knowledge_db, make_terms_db, provenance
from wuwaterm import llm_transport
from wuwaterm.application import (
    ContextBefore,
    ProtectedStructure,
    ProtectedTranslationJob,
    TranslationContext,
    TranslationJob,
    build_translator,
    translate_protected_request_async,
    translate_request_async,
)
from wuwaterm.corpus_builder import ParallelText
from wuwaterm.knowledge_builder import ContextSpec, EntitySpec, RelationSpec, create_knowledge_database
from wuwaterm.knowledge_db import KnowledgeBaseReader
from wuwaterm.knowledge_runtime import KnowledgeReadScope, KnowledgeRuntime
from wuwaterm.lookup import TermService
from wuwaterm.models import TermRecord
from wuwaterm.parallel_example import ParallelExample, render_parallel_example
from wuwaterm.translation_cache import TranslationCache
from wuwaterm.translation_plan import (
    RequestPolicy,
    TranslationPlan,
    build_translation_request_spec,
)


PASSAGE = ParallelExample("Line_42", "请在天黑前回来。", "Return before nightfall.", "near")


def test_passages_are_optional_and_never_repair_instructions() -> None:
    text = "Please return before nightfall."
    base = TranslationPlan(text, text, text, (), (), True)
    plan = replace(base, parallel_examples=(PASSAGE,), knowledge_revision="a" * 64)
    policy = RequestPolicy(timeout_seconds=30)

    def build(value, **kwargs):
        return build_translation_request_spec(value, policy=policy, model="fixture", **kwargs)

    spec = build(plan)
    assert spec.user_prompt == text
    assert PASSAGE.zh in spec.system_prompt and PASSAGE.en in spec.system_prompt
    assert '"match_kind":"near"' in spec.system_prompt
    assert PASSAGE.text_key not in spec.system_prompt
    assert spec.rendered_prompt_references.knowledge_revision == "a" * 64
    assert not spec.rendered_prompt_references.items
    assert build(plan, attempt_kind="paragraph_repair").messages == build(base).messages
    term = ParallelExample("Item_1", "星声", "Astrite", "related")
    assert build(replace(plan, parallel_examples=(term,))).messages == build(base).messages
    unsafe = replace(PASSAGE, text_key="../private/file")
    oversized = replace(PASSAGE, en="long " * 200)
    assert build(replace(plan, parallel_examples=(unsafe, oversized))).messages == build(base).messages


def test_shared_first_pass_recovers_without_caching_degradation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, kb = tmp_path / "terms.db", tmp_path / "knowledge.db"
    revision = make_terms_db(
        db, records=(TermRecord("item", "fixture", "1", "Item_1", "星声", "Astrite"),)
    )
    make_knowledge_db(
        kb, terms_db_revision=revision, include_parallel_corpus=True,
        entities=(EntitySpec("element:glacio", "element", "fixture", "2", "冷凝", "Glacio"),),
    )
    translator = build_translator(
        db, knowledge_db_path=kb, parallel_examples_enabled=True,
        llm_config=llm_transport.LlmRuntimeConfig("https://llm.invalid/v1", "fixture", "model"),
    )
    monkeypatch.setenv("WUWATERM_TRANSLATION_PARALLEL_EXAMPLES", "on")
    control = build_translator(
        db, service=translator.service, knowledge_runtime=translator.knowledge_runtime,
        llm_config=translator.llm_config,
    )
    cache = TranslationCache()
    queries: list[str] = []
    prompts: list[list[dict[str, str]]] = []
    source = "Please return before nightfall."

    def read(self, text, *, to_chinese, entity_ids, limit, before_source):
        assert before_source == ("The sun is setting." if len(queries) < 2 else "")
        assert to_chinese and not entity_ids and limit == 2
        queries.append(text)
        if len(queries) == 1:
            raise sqlite3.OperationalError("temporary failure")
        return (PASSAGE,)

    async def post(client, messages, **kwargs):
        prompts.append(messages)
        return messages[-1]["content"].replace(source, "天黑之前请回来。")

    monkeypatch.setattr(KnowledgeBaseReader, "parallel_examples", read)
    # The eval fixture's knowledge.db predates the opt-in corpus; this test
    # covers the runtime plumbing, not the artifact shape.
    monkeypatch.setattr(
        KnowledgeBaseReader, "has_parallel_corpus", property(lambda self: True)
    )
    monkeypatch.setattr(llm_transport, "post_chat_completion", post)

    async def exercise() -> None:
        job = TranslationJob(
            source, forced_to_chinese=True,
            context=TranslationContext(before=ContextBefore("The sun is setting.", "日落了。")),
        )
        # A bound config ignores the ambient opt-in. Reuse the exact DB and
        # cache to catch either a disabled term lookup or a cross-policy hit.
        _, plan = control.plan_translation("Deal Glacio damage.", to_chinese=True)
        assert plan is not None and any(c.en == "Glacio" for c in plan.domain_knowledge_candidates)
        await translate_request_async(control.service, control, job, translation_cache=cache)
        assert not queries
        for mode in ("auto", "auto", "auto", "off"):
            result = await translate_request_async(
                translator.service, translator, job, translation_cache=cache, retrieval_mode=mode
            )
            assert result.text == "天黑之前请回来。"
        protected = await translate_protected_request_async(
            translator.service, translator,
            ProtectedTranslationJob((source, ""), (ProtectedStructure("<opaque>"),), True),
        )
        assert protected.protected_used

    async def run() -> None:
        try:
            await exercise()
        finally:
            await control.aclose()
            await translator.aclose()
            translator.service.close()

    asyncio.run(run())
    assert queries == [source] * 3
    for call, expected in zip(prompts, (False, False, True, False, True), strict=True):
        system = call[0]["content"]
        assert (PASSAGE.zh in system) is expected
        assert (PASSAGE.en in system) is expected
        assert all(PASSAGE.text_key not in message["content"] for message in call)
    assert prompts[0] == prompts[1] == prompts[3]
    assert prompts[2][-1]["content"] == source
    assert "<opaque>" not in str(prompts[-1])


def test_parallel_examples_are_opt_in_for_both_directions(monkeypatch, sample_db):
    key = "WUWATERM_TRANSLATION_PARALLEL_EXAMPLES"
    monkeypatch.delenv(key, raising=False)
    default = build_translator(sample_db)
    monkeypatch.setenv(key, "on")
    enabled = build_translator(sample_db, service=default.service)
    disabled = build_translator(sample_db, service=default.service, parallel_examples_enabled=False)

    def identity(translator, direction):
        policy = translator.request_policy(to_chinese=direction)
        return policy.to_identity_dict(to_chinese=direction)

    try:
        for direction in (True, False):
            baseline = identity(default, direction)
            assert identity(disabled, direction) == baseline
            assert identity(enabled, direction) == {**baseline, "parallel_examples_enabled": True}
            assert "parallel_examples_enabled" not in baseline
    finally:
        default.service.close()


def test_document_switch_keeps_term_lookup_but_skips_new_passages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "terms.db"
    make_terms_db(db)
    service = TermService(db)
    runtime = KnowledgeRuntime(tmp_path / "knowledge.db")
    revisions = iter(("first", "second"))
    term_reads: list[str] = []
    passage_reads: list[str] = []

    class Reader:
        has_parallel_corpus = True

        def query(self, text, **kwargs):
            term_reads.append(text)
            return ()

        def parallel_examples(self, text, **kwargs):
            passage_reads.append(text)
            return (PASSAGE,)

        def skill_effect(self, *args, **kwargs):
            return None

    @contextmanager
    def session(service):
        yield Reader(), next(revisions)

    monkeypatch.setattr(runtime, "_query_session", session)
    scope = KnowledgeReadScope(cache_revision="first")
    try:
        with scope.track():
            results = [
                runtime.query_candidates_with_revision(
                    service, text, source_to_chinese=True, include_parallel_examples=True
                )
                for text in ("Return before nightfall.", "Come back before nightfall.")
            ]
    finally:
        runtime.close()
        service.close()
    assert term_reads == ["Return before nightfall.", "Come back before nightfall."]
    assert passage_reads == term_reads[:1]
    assert results[0].parallel_examples == (PASSAGE,)
    assert results[1].parallel_examples == ()
    assert not scope.cacheable


def test_only_opted_in_candidate_queries_examples_across_long_segments(tmp_path, monkeypatch):
    import httpx

    from scripts import eval_quality_v2 as ev

    # This test observes querying across at least two long-text segments; pin
    # the previous execution window while the default is 4,500 scalars.
    monkeypatch.setenv("WUWATERM_TRANSLATION_SEGMENT_LIMIT", "1800")
    terms, knowledge = ev._dry_run_databases(tmp_path)
    doc = {
        "id": "long", "layer": "unseen_real", "direction": "zh->en", "split": "dev",
        "source": "天黑之前请回来。" * 160 + "\n\n" + "天亮之后再出发。" * 160,
    }
    config = ev.ModelConfig(base_url="https://dry.invalid/v1", model="m", api_key=ev.Secret("dry"))
    reads: list[str] = []
    sent: list[bool] = []
    answers: list[str] = []

    def read(self, text, **kwargs):
        reads.append(text)
        return (replace(PASSAGE, zh="天黑之前请回来。"),)

    monkeypatch.setattr(KnowledgeBaseReader, "parallel_examples", read)
    # The eval fixture's knowledge.db predates the opt-in corpus; this test
    # covers the runtime plumbing, not the artifact shape.
    monkeypatch.setattr(
        KnowledgeBaseReader, "has_parallel_corpus", property(lambda self: True)
    )

    async def run():
        async with ev._echo_transport() as echo:
            async def capture(request):
                sent.append(PASSAGE.en.encode() in request.content)
                response = await echo.handle_async_request(request)
                answers.append(response.json()["choices"][0]["message"]["content"])
                return response

            async with httpx.MockTransport(capture) as inner:
                for arm, opt_in in (("candidate", False), ("prod", True), ("candidate", True)):
                    reads.clear()
                    sent.clear()
                    answers.clear()
                    record = await ev._run_one_arm(
                        doc, arm, model_config=config,
                        policy=ev.RequestPolicyConfig(candidate_parallel_examples=opt_in),
                        terms_db=terms, knowledge_db=knowledge, inner_transport=inner,
                        timeout_seconds=10.0, max_requests=8,
                    )
                    assert not record["failed"]
                    expected = arm == "candidate" and opt_in
                    assert record["policy"]["parallel_examples_enabled"] is expected
                    assert len(sent) >= 2 and all(flag == expected for flag in sent)
                    assert [call["segment_index"] for call in record["calls"]] == list(range(len(answers)))
                    assert [segment["first_response_raw"] for segment in record["segments"]] == answers
                    assert len(reads) == (len(sent) if expected else 0)

    with ev._scoped_llm_env(config):
        asyncio.run(run())


def test_corpus_free_kb_warns_once_and_degrades_examples(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db, kb = tmp_path / "terms.db", tmp_path / "knowledge.db"
    revision = make_terms_db(
        db,
        records=(TermRecord("element", "fixture", "1", "Element_1", "冷凝", "Glacio"),),
    )
    make_knowledge_db(
        kb,
        terms_db_revision=revision,
        entities=(
            EntitySpec("element:glacio", "element", "fixture", "2", "冷凝", "Glacio"),
        ),
    )
    service = TermService(db)
    runtime = KnowledgeRuntime(kb)
    try:
        with caplog.at_level(logging.WARNING, logger="wuwaterm.knowledge_runtime"):
            results = [
                runtime.query_candidates_with_revision(
                    service,
                    "Glacio",
                    source_to_chinese=True,
                    include_parallel_examples=True,
                )
                for _ in range(2)
            ]
    finally:
        runtime.close()
        service.close()

    warnings = [
        record.getMessage()
        for record in caplog.records
        if "no parallel corpus" in record.getMessage()
    ]
    assert len(warnings) == 1
    for result in results:
        assert result.candidates
        assert result.parallel_examples == ()


def test_skill_passage_uses_current_sentence_and_exact_context(tmp_path: Path) -> None:
    db, kb = tmp_path / "terms.db", tmp_path / "knowledge.db"
    names = (
        ("resonator", "秧秧", "Yangyang"),
        ("skill", "风羽之域", "Zephyr Domain"),
        ("term", "流风印", "Wind Sigil"),
        ("skill", "共鸣之风", "Resonant Wind"),
        ("resonator", "今汐", "Jinhsi"),
        ("resonator", "长离", "Changli"),
        ("resonator", "散华", "Sanhua"),
        ("resonator", "炽霞", "Chixia"),
    )
    records = [
        TermRecord("core_term" if kind == "term" else kind, "fixture", str(i), f"Name_{i}", zh, en)
        for i, (kind, zh, en) in enumerate(names)
    ]
    records.append(TermRecord("item", "fixture", "99", "Alt_99", "赤霞", "Chixia"))
    revision = make_terms_db(db, records=records)
    resume = ParallelText("Resume", "聚集附近的敌人。", "Pull nearby enemies together.")
    full = "Please use Zephyr Domain now."
    exact = (
        ParallelText("First", "现在请使用风羽之域。", full),
        ParallelText("Second", "请立即使用风羽之域。", full),
    )
    detail = ParallelText(
        "Detail", "拥有2枚<te href=2>流风印</te>时，聚集敌人。",
        "With 2 <te href=2>Wind Sigil</te> stacks, pull enemies together.",
    )
    create_knowledge_database(
        kb, terms_db_revision=revision, source_provenance=provenance(),
        entities=[
            *(EntitySpec(f"{kind}:{i}", kind, "fixture", str(i), zh, en)
              for i, (kind, zh, en) in enumerate((*names, names[3]))),
            *(EntitySpec(f"resonator:d{i}", "resonator", "fixture", f"d{i}", zh, en,
                         "official_derived")
              for i, (_, zh, en) in enumerate([names[0]] + [names[4]] * 5)),
            EntitySpec("resonator:8", "resonator", "fixture", "8", "长离", "Changli"),
            EntitySpec("term:9", "term", "fixture", "9", "散华", "Sanhua"),
        ],
        aliases=(),
        contexts=[
            ContextSpec("skill:1", "skill_resume", "fixture", "Resume", resume.zh, resume.en),
            ContextSpec("skill:1", "skill_describe", "fixture", "Detail", detail.zh, detail.en),
            ContextSpec("skill:3", "skill_resume", "fixture", "Resume", resume.zh, resume.en),
        ],
        relations=[
            RelationSpec("skill:1", "skill_of", "resonator:0", "fixture", "role"),
            RelationSpec("skill:3", "skill_of", "resonator:0", "fixture", "other"),
            RelationSpec("skill:1", "mentions_term", "term:2", "fixture", "Detail:2"),
        ],
        include_parallel_corpus=True,
        parallel_texts=(resume, detail, *exact), parallel_sources=("fixture",),
    )
    translator = build_translator(db, knowledge_db_path=kb, parallel_examples_enabled=True)
    try:
        _, plan = translator.plan_translation("Use Zephyr Domain now.", to_chinese=True)
        assert plan is not None and plan.knowledge_revision
        effect = plan.parallel_examples[-1]
        assert effect.match_kind == "skill_resume" and effect.text_key == "Resume"
        assert effect.skill_of == ("秧秧", "Yangyang")
        assert effect.source_fragment == "Zephyr Domain"
        oversized = replace(effect, zh="风" * 400, en="Pull " * 100)
        assert render_parallel_example(oversized) is None
        _, plan = translator.plan_translation("今汐施放风羽之域。", to_chinese=False)
        assert plan is not None and not any(item.skill for item in plan.parallel_examples)
        _, plan = translator.plan_translation(full, to_chinese=True)
        assert plan is not None
        assert [item.text_key for item in plan.parallel_examples] == ["First", "Second"]
        _, plan = translator.plan_translation(
            "Yangyang waits, then YANGYANG consumes 2 Wind Sigil stacks.", to_chinese=True,
        )
        assert plan is not None
        effect = plan.parallel_examples[-1]
        assert effect.match_kind == "skill_describe" and effect.text_key == "Detail"
        assert effect.source_fragment == "Wind Sigil"
        assert render_parallel_example(replace(effect, zh=effect.zh.replace("2", "3"))) is None
        spec = build_translation_request_spec(
            plan,
            policy=RequestPolicy(timeout_seconds=30), model="fixture",
        )
        assert "With 2 Wind Sigil stacks, pull enemies together." in spec.system_prompt
        assert '"skill_of":{"zh":"秧秧","en":"Yangyang"}' in spec.system_prompt
        for text in (
            "Yangyang pulls enemies.", "Yangyang left. Wind Sigil is ready.",
            "Use Resonant Wind now.", "Jinhsi casts Zephyr Domain.",
            "jinhsi casts Zephyr Domain.", "JINHSI casts Zephyr Domain.",
            "Changli casts Zephyr Domain.", "Sanhua casts Zephyr Domain.",
            "Chixia casts Zephyr Domain.",
            "Pull nearby enemies together.",
            "Yangyang consumes Wind Sigil.", "Yangyang consumes 3 Wind Sigil stacks.",
            "Wait 2 seconds. Yangyang consumes Wind Sigil.",
            "Wait 2 seconds, then Yangyang consumes Wind Sigil.",
            "Yangyang waits, then consume 2 Wind Sigil stacks.",
            "Use Zephyr Domain 3 times.",
        ):
            _, plan = translator.plan_translation(text, to_chinese=True)
            assert plan is not None and not any(item.skill for item in plan.parallel_examples)
    finally:
        asyncio.run(translator.aclose())
        translator.service.close()


def test_unnamed_description_enriches_only_a_unique_complete_hit(tmp_path: Path) -> None:
    db, kb = tmp_path / "terms.db", tmp_path / "knowledge.db"
    revision = make_terms_db(db)
    plain = ParallelText(
        "Plain", "凝聚气流将附近敌人牵引至中心。",
        "Gather the surrounding winds to draw nearby enemies to the center.",
    )
    marked = ParallelText(
        "Marked",
        "".join(f"<color=Wind>{ch}</color>" for ch in "向前挥剑，造成气动伤害。") + "随后回到原位。",
        "".join(f"<color=Wind>{ch}</color>" for ch in "Swing the sword forward to deal Aero DMG.")
        + " Return to the starting position.",
    )
    other = ParallelText("Other", "聚集气流将附近敌人拉到中央。", plain.en)
    duplicate = ParallelText("Duplicate", "向目标连续发射三支箭矢。", "Fire three arrows at the target.")
    # Every visible trigram is broken in one raw row. Both keys must still
    # count toward ambiguity in the visible description index.
    hidden = ParallelText(
        "Again", "".join(f"<color=Wind>{ch}</color>" for ch in duplicate.zh),
        "".join(f"<color=Wind>{ch}</color>" for ch in duplicate.en),
    )
    rows = (plain._replace(text_key="Copy"), plain, marked, other, duplicate, hidden)
    create_knowledge_database(
        kb, terms_db_revision=revision, source_provenance=provenance(),
        entities=[
            EntitySpec("resonator:1", "resonator", "fixture", "1", "秧秧", "Yangyang"),
            EntitySpec("skill:1", "skill", "fixture", "1", "风羽之域", "Zephyr Domain"),
            EntitySpec("skill:2", "skill", "fixture", "2", "逐风之箭", "Wind Arrow"),
            EntitySpec("skill:3", "skill", "fixture", "3", "追风之箭", "Gale Arrow"),
        ],
        aliases=(),
        contexts=[
            ContextSpec(skill, kind, "fixture", row.text_key, row.zh, row.en)
            for skill, kind, row in (
                ("skill:1", "skill_resume", plain), ("skill:1", "skill_describe", marked),
                ("skill:2", "skill_resume", duplicate), ("skill:3", "skill_resume", rows[-1]),
            )
        ],
        relations=[
            RelationSpec(f"skill:{i}", "skill_of", "resonator:1", "fixture", str(i))
            for i in (1, 2, 3)
        ],
        include_parallel_corpus=True,
        parallel_texts=rows, parallel_sources=("fixture",),
    )
    translator = build_translator(db, knowledge_db_path=kb, parallel_examples_enabled=True)
    try:
        for source, reverse, key in (
            (plain.en, True, "Plain"), (plain.zh, False, "Plain"),
            ("Swing the sword forward to deal Aero DMG.", True, "Marked"),
            ("向前挥剑，造成气动伤害。", False, "Marked"),
        ):
            _, plan = translator.plan_translation(source, to_chinese=reverse)
            assert plan is not None
            if source == plain.en:
                assert [row.text_key for row in plan.parallel_examples] == ["Plain", "Other"]
            effect, = (row for row in plan.parallel_examples if row.skill)
            assert effect.text_key == key and effect.source_fragment == source
            assert effect.skill_of == ("秧秧", "Yangyang")
            assert effect.skill == ("风羽之域", "Zephyr Domain")
            if key == "Marked":
                assert effect.en.endswith("Return to the starting position.")
                assert effect.zh.endswith("随后回到原位。")
        for source, reverse in (
            (duplicate.zh, False), (duplicate.en, True),
            ("Swing the sword forward", True), ("造成气动伤害。", False),
        ):
            _, plan = translator.plan_translation(source, to_chinese=reverse)
            assert plan is not None and not any(row.skill for row in plan.parallel_examples)
    finally:
        asyncio.run(translator.aclose())
        translator.service.close()


def test_skill_identity_uses_whole_role_spans_and_official_ownership(tmp_path: Path) -> None:
    db, kb = tmp_path / "terms.db", tmp_path / "knowledge.db"
    roles = (
        ("秧秧", "Yangyang"), ("秧秧·玄翎", "Yangyang: Xuanling"),
        ("漂泊者·湮灭", "Rover: Havoc"), ("达妮娅", "Denia"),
        ("吟霖", "Yinlin"), ("心", "Hsin"),
    )
    skills = (
        ("流风载域", "Zephyr Domain"), ("羽拭苍锋", "Feather's Edge"),
        ("暗潮奔涌", "Dark Current"), ("织梦的飨宴", "Dreamweaver's Banquet"),
        ("悬丝华刃舞", "Zapstring's Dance"),
    )
    records = [
        TermRecord(kind, "fixture", str(i), f"{kind}_{i}", zh, en)
        for kind, names in (("resonator", roles), ("skill", skills))
        for i, (zh, en) in enumerate(names)
    ]
    key = "OccupationConfig_漂泊者_Name"
    records.append(TermRecord("core_term", "fixture", key, key, "漂泊者", "Rover"))
    revision = make_terms_db(db, records=records)
    entities = [
        EntitySpec(f"{row.category}:{row.source_id}", row.category, "fixture", row.source_id, row.zh, row.en)
        for row in records if row.category != "core_term"
    ]
    entities.extend((
        EntitySpec("resonator:6", "resonator", "fixture", "6", *roles[2]),
        EntitySpec("resonator:5002", "resonator", "fixture", "5002", "吟霖人偶", "Zapstring",
                   "official_derived"),
        EntitySpec("monster:5", "monster", "fixture", "5", *roles[3]),
    ))
    passages = (
        ParallelText("Base", "聚集附近的敌人。", "Pull nearby enemies together."),
        ParallelText("Variant", "召唤风场。", "Summon a field of wind."),
        ParallelText("Havoc", "向前突进。", "Dash forward."),
        ParallelText("Bubble", "为秧秧恢复协奏能量。", "Restore Concerto Energy for Yangyang."),
        ParallelText("Dance", "操控人偶攻击目标。", "Control the puppet to attack the target."),
    )
    create_knowledge_database(
        kb, terms_db_revision=revision, source_provenance=provenance(),
        entities=entities, aliases=(),
        contexts=[
            ContextSpec(f"skill:{i}", "skill_resume", "fixture", row.text_key, row.zh, row.en)
            for i, row in enumerate(passages)
        ],
        relations=[
            RelationSpec(f"skill:{i}", "skill_of", f"resonator:{i}", "fixture", str(i))
            for i in range(len(skills))
        ],
        include_parallel_corpus=True,
        parallel_texts=passages, parallel_sources=("fixture",),
    )
    translator = build_translator(db, knowledge_db_path=kb, parallel_examples_enabled=True)
    try:
        prefix = " ".join(f"word{i}" for i in range(150)) + ". "
        for source, reverse, index in (
            (prefix + "Yangyang casts Zephyr Domain.", True, 0),
            ("秧秧施放流风载域，将敌人聚集到中心。", False, 0),
            ("秧秧施放流风载域后，秧秧向前突进。", False, 0),
            ("Yangyang casts Zephyr Domain, then YANGYANG dashes forward.", True, 0),
            ("Yinlin casts Zapstring's Dance.", True, 4),
            ("Use Zapstring's Dance now.", True, 4),
            ("Yangyang: Xuanling casts Feather's Edge.", True, 1),
            ("秧秧·玄翎施放羽拭苍锋。", False, 1),
            ("Rover: Havoc casts Dark Current.", True, 2),
            ("漂泊者·湮灭施放暗潮奔涌。", False, 2),
            ("达妮娅施放织梦的飨宴。", False, 3),
            (passages[3].en, True, 3), (passages[3].zh, False, 3),
        ):
            _, plan = translator.plan_translation(source, to_chinese=reverse)
            assert plan is not None
            effect, = (item for item in plan.parallel_examples if item.skill)
            assert (effect.skill, effect.skill_of) == (skills[index], roles[index])
        for source, reverse in (
            ("Rover casts Zephyr Domain.", True), ("漂泊者施放流风载域。", False),
            ("Yangyang: Xuanling casts Zephyr Domain.", True),
            ("Yangyang and Rover: Havoc cast Zephyr Domain.", True),
            ("达妮娅施放流风载域。", False),
            ("心施放流风载域。", False),
            ("秧秧施放流风载域后，心向前突进。", False),
            ("Zapstring casts Zapstring's Dance.", True),
            ("Yangyang casts Zapstring's Dance.", True),
        ):
            _, plan = translator.plan_translation(source, to_chinese=reverse)
            assert plan is not None and not any(item.skill for item in plan.parallel_examples)
    finally:
        asyncio.run(translator.aclose())
        translator.service.close()
