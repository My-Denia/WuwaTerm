"""Parallel passages are first-pass background, independent of term admission."""

import asyncio
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from tests.conftest import make_knowledge_db, make_terms_db
from wuwaterm import llm_transport
from wuwaterm.application import (
    ProtectedStructure,
    ProtectedTranslationJob,
    TranslationContext,
    TranslationJob,
    build_translator,
    translate_protected_request_async,
    translate_request_async,
)
from wuwaterm.knowledge_builder import EntitySpec
from wuwaterm.knowledge_db import KnowledgeBaseReader
from wuwaterm.knowledge_runtime import KnowledgeReadScope, KnowledgeRuntime
from wuwaterm.lookup import TermService
from wuwaterm.models import TermRecord
from wuwaterm.parallel_example import ParallelExample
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
        kb, terms_db_revision=revision,
        entities=(EntitySpec("element:glacio", "element", "fixture", "2", "冷凝", "Glacio"),),
    )
    translator = build_translator(
        db, knowledge_db_path=kb,
        llm_config=llm_transport.LlmRuntimeConfig("https://llm.invalid/v1", "fixture", "model"),
    )
    cache = TranslationCache()
    queries: list[str] = []
    prompts: list[list[dict[str, str]]] = []
    source = "Please return before nightfall."

    def read(self, text, *, to_chinese, entity_ids, limit):
        assert to_chinese and not entity_ids and limit == 2
        queries.append(text)
        if len(queries) == 1:
            raise sqlite3.OperationalError("temporary failure")
        return (PASSAGE,)

    async def post(client, messages, **kwargs):
        prompts.append(messages)
        return messages[-1]["content"].replace(source, "天黑之前请回来。")

    monkeypatch.setattr(KnowledgeBaseReader, "parallel_examples", read)
    monkeypatch.setattr(llm_transport, "post_chat_completion", post)

    async def exercise() -> None:
        job = TranslationJob(source, forced_to_chinese=True, context=TranslationContext())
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
            await translator.aclose()
            translator.service.close()

    asyncio.run(run())
    assert queries == [source] * 3
    for call, expected in zip(prompts, (False, True, False, True), strict=True):
        system = call[0]["content"]
        assert (PASSAGE.zh in system) is expected
        assert (PASSAGE.en in system) is expected
        assert all(PASSAGE.text_key not in message["content"] for message in call)
    assert prompts[0] == prompts[2]
    assert prompts[1][-1]["content"] == source
    assert "<opaque>" not in str(prompts[-1])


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
        def query(self, text, **kwargs):
            term_reads.append(text)
            return ()

        def parallel_examples(self, text, **kwargs):
            passage_reads.append(text)
            return (PASSAGE,)

    @contextmanager
    def session(service):
        yield Reader(), next(revisions)

    monkeypatch.setattr(runtime, "_query_session", session)
    scope = KnowledgeReadScope(cache_revision="first")
    try:
        with scope.track():
            results = [
                runtime.query_candidates_with_revision(service, text, source_to_chinese=True)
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
