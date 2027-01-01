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
    now = 0.0
    monkeypatch.setattr(translator.knowledge_runtime, "_clock", lambda: now)
    lexicon = knowledge_runtime.KnowledgeBaseReader.translation_lexicon

    def read(*args, **kwargs):
        reads.append(None)
        if len(reads) == 1:
            raise KnowledgeBaseError("temporary failure")
        return lexicon(*args, **kwargs)

    async def post(client, messages, **kwargs):
        posts.append(None)
        return "冷凝伤害。" if "Glacio -> 冷凝" in messages[0]["content"] else "冰伤害。"

    monkeypatch.setattr(knowledge_runtime.KnowledgeBaseReader, "translation_lexicon", read)
    monkeypatch.setattr(llm_transport, "post_chat_completion", post)

    async def run() -> None:
        nonlocal now
        job = TranslationJob("Glacio damage.", forced_to_chinese=True)
        try:
            for expected in (1, 2, 2):
                result = await translate_request_async(
                    translator.service, translator, job, translation_cache=cache
                )
                assert result.text == ("冰伤害。" if expected == 1 else "冷凝伤害。")
                now += 60.0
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
        metadata = {"terms_db_revision": service.snapshot().dictionary_identity.revision}

        def translation_lexicon(self):
            reads.append(self.metadata["terms_db_revision"])
            return ()

    @contextmanager
    def session(service):
        yield Reader(), next(revisions)

    monkeypatch.setattr(runtime, "_query_session", session)
    scope = KnowledgeReadScope(cache_revision="first")

    try:
        with scope.track():
            for cacheable in (True, False):
                runtime.translation_scanner(service, use_knowledge=True)
                assert scope.cacheable is cacheable
    finally:
        runtime.close()
        service.close()
    assert len(reads) == 2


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
        scanner, _ = runtime.translation_scanner(service, use_knowledge=True)
        return [ref.en for ref in scanner.scan("冷凝伤害", to_chinese=False)]

    try:
        with runtime.read_session(service):
            assert read() == ["Glacio"]
            os.replace(update, kb)
            assert read() == ["Glacio"]
        assert read() == ["Frost"]
    finally:
        runtime.close()
        service.close()


def test_standalone_query_distinguishes_fts_failure_from_no_matches(tmp_path: Path) -> None:
    db, kb = tmp_path / "terms.db", tmp_path / "knowledge.db"
    revision = make_terms_db(db)
    make_knowledge_db(
        kb, terms_db_revision=revision,
        entities=(EntitySpec("element:glacio", "element", "fixture", "2", "冷凝", "Glacio"),),
    )
    service = TermService(db)
    runtime = KnowledgeRuntime(kb)
    try:
        # Pin the validated reader so the second query fails during MATCH.
        with runtime.read_session(service):
            assert runtime.query_domain_knowledge(service, "Unknown phrase").hits == ()
            with closing(sqlite3.connect(kb)) as conn:
                conn.execute("DROP TABLE kb_fts_trigram")
            with pytest.raises(KnowledgeUnavailableError):
                runtime.query_domain_knowledge(service, "Unknown phrase")
            assert runtime._reader is None
    finally:
        runtime.close()
        service.close()
