"""A result built on an unstable knowledge read is not kept in the cache."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from tests.conftest import make_knowledge_db, make_terms_db
from wuwaterm import knowledge_runtime, llm_transport
from wuwaterm.application import TranslationJob, build_translator, translate_request_async
from wuwaterm.knowledge_builder import EntitySpec
from wuwaterm.knowledge_db import KnowledgeBaseError
from wuwaterm.knowledge_runtime import (
    KnowledgeReadScope,
    KnowledgeRuntime,
    KnowledgeUnavailableError,
)
from wuwaterm.lookup import TermService
from wuwaterm.translation_cache import TranslationCache


def test_a_failed_knowledge_read_is_not_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, kb = tmp_path / "terms.db", tmp_path / "knowledge.db"
    revision = make_terms_db(db)
    make_knowledge_db(
        kb, terms_db_revision=revision,
        entities=(EntitySpec("element:glacio", "element", "fixture", "2", "冷凝", "Glacio"),),
    )
    translator = build_translator(
        db, knowledge_db_path=kb,
        llm_config=llm_transport.LlmRuntimeConfig("https://llm.invalid/v1", "fixture", "model"),
    )
    cache = TranslationCache()
    reads: list[None] = []
    posts: list[None] = []
    enrich = knowledge_runtime._enrich_with_structured_evidence

    def read(*args, **kwargs):
        reads.append(None)
        if len(reads) == 1:
            raise KnowledgeBaseError("temporary failure")
        return enrich(*args, **kwargs)

    async def post(client, messages, **kwargs):
        posts.append(None)
        return "天黑之前请回来。"

    monkeypatch.setattr(knowledge_runtime, "_enrich_with_structured_evidence", read)
    monkeypatch.setattr(llm_transport, "post_chat_completion", post)

    async def run() -> None:
        job = TranslationJob("Please return before nightfall.", forced_to_chinese=True)
        try:
            for expected in (1, 2, 2):
                result = await translate_request_async(
                    translator.service, translator, job, translation_cache=cache
                )
                assert result.text == "天黑之前请回来。"
                assert len(posts) == expected
        finally:
            await translator.aclose()
            translator.service.close()

    asyncio.run(run())


def test_a_revision_change_keeps_term_lookup_and_marks_the_result_uncacheable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "terms.db"
    make_terms_db(db)
    service = TermService(db)
    runtime = KnowledgeRuntime(tmp_path / "knowledge.db")
    revisions = iter(("first", "second"))
    reads: list[str] = []

    class Reader:
        def query(self, text, **kwargs):
            reads.append(text)
            return ()

    @contextmanager
    def session(service):
        yield Reader(), next(revisions)

    monkeypatch.setattr(runtime, "_query_session", session)
    scope = KnowledgeReadScope(cache_revision="first")
    texts = ["Return before nightfall.", "Come back before nightfall."]
    try:
        with scope.track():
            for text, cacheable in zip(texts, (True, False), strict=True):
                runtime.query_candidates_with_revision(service, text, source_to_chinese=True)
                assert scope.cacheable is cacheable
    finally:
        runtime.close()
        service.close()
    assert reads == texts


def test_a_replaced_knowledge_db_is_read_from_the_next_batch_on(tmp_path: Path) -> None:
    db, kb, update = (tmp_path / name for name in ("terms.db", "knowledge.db", "update.db"))
    # The dictionary stays the same, so only the replaced file can cause a reload.
    revision = make_terms_db(db)
    for path, name in ((kb, "Glacio"), (update, "Frost")):
        make_knowledge_db(
            path, terms_db_revision=revision,
            entities=(EntitySpec("element:glacio", "element", "fixture", "2", "冷凝", name),),
        )
    service = TermService(db)
    runtime = KnowledgeRuntime(kb)

    def read() -> list[str]:
        result = runtime.query_candidates_with_revision(service, "冷凝伤害", source_to_chinese=False)
        return [candidate.en for candidate in result.candidates]

    try:
        with runtime.read_session(service):
            assert read() == ["Glacio"]
            os.replace(update, kb)
            assert read() == ["Glacio"]
        assert read() == ["Frost"]
    finally:
        runtime.close()
        service.close()


@pytest.mark.parametrize("missing_table", [False, True], ids=["miss", "missing-table"])
def test_only_successful_fts_misses_are_cacheable(tmp_path: Path, missing_table: bool) -> None:
    db, kb = tmp_path / "terms.db", tmp_path / "knowledge.db"
    revision = make_terms_db(db)
    make_knowledge_db(
        kb, terms_db_revision=revision,
        entities=(EntitySpec("element:glacio", "element", "fixture", "2", "冷凝", "Glacio"),),
    )
    service = TermService(db)
    runtime = KnowledgeRuntime(kb)
    try:
        with runtime.read_session(service), runtime._query_session(service) as (reader, rev):
            # Break the index after validation so the MATCH itself fails.
            if missing_table:
                with closing(sqlite3.connect(kb)) as conn:
                    conn.execute("DROP TABLE kb_fts_trigram")
            scope = KnowledgeReadScope(cache_revision=rev)
            with scope.track():
                result = runtime.query_candidates_with_revision(
                    service, '"Unknown phrase"', source_to_chinese=True
                )
            assert result.candidates == ()
            cache = reader._fts_session_cache()
            if missing_table:
                assert not scope.cacheable
                assert cache == {}
                assert runtime._reader is None
            else:
                assert scope.cacheable
                assert cache and all(rows == () for rows in cache.values())
    finally:
        runtime.close()
        service.close()


def test_read_session_reuses_fts_probes_and_clears_cache_on_exit(
    tmp_path: Path,
) -> None:
    db, kb = tmp_path / "terms.db", tmp_path / "knowledge.db"
    revision = make_terms_db(db)
    make_knowledge_db(
        kb,
        terms_db_revision=revision,
        entities=(
            EntitySpec(
                "resonator:jinhsi",
                "resonator",
                "fixture",
                "1",
                "今汐",
                "Jinhsi",
                context_gloss="Magistrate of Jinzhou in Huanglong.",
            ),
        ),
    )
    service = TermService(db)
    runtime = KnowledgeRuntime(kb)
    traced: list[str] = []
    try:
        baseline = runtime.query_candidates_with_revision(
            service, "Sentinel Jinhsi Magistrate.", source_to_chinese=True
        )
        with runtime.read_session(service):
            with runtime._query_session(service) as (reader, _rev):
                reader._conn.set_trace_callback(traced.append)
                first = runtime.query_candidates_with_revision(
                    service, "Sentinel Jinhsi Magistrate.", source_to_chinese=True
                )
                first_fts = [s for s in traced if "kb_fts_trigram" in s and "MATCH" in s]
                traced.clear()
                second = runtime.query_candidates_with_revision(
                    service, "Sentinel Jinhsi Magistrate.", source_to_chinese=True
                )
                second_fts = [s for s in traced if "kb_fts_trigram" in s and "MATCH" in s]
                assert first == baseline
                assert second == baseline
                assert first_fts
                assert not second_fts
                assert not any("context_gloss" in s for s in first_fts)
                fts_cache = reader._fts_session_cache()
                assert fts_cache is not None
                assert all(isinstance(v, tuple) for v in fts_cache.values())
        assert reader._fts_session_cache() is None
        with pytest.raises(KnowledgeUnavailableError, match="inner error"):
            with runtime.read_session(service):
                raise KnowledgeUnavailableError("inner error")
        assert reader._fts_session_cache() is None
        traced.clear()
        after = runtime.query_candidates_with_revision(
            service, "Sentinel Jinhsi Magistrate.", source_to_chinese=True
        )
        assert after == baseline
        assert any("kb_fts_trigram" in s and "MATCH" in s for s in traced)
    finally:
        runtime.close()
        service.close()
