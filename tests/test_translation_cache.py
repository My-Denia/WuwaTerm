"""Behavioral tests for bounded in-memory translation cache."""

from __future__ import annotations

import asyncio
import shutil
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.test_api import build_settings, issue_device
from tests.test_local_control import AUTH, _managed_app
from wuwaterm.application import (
    KIND_DICTIONARY_FALLBACK,
    KIND_ERROR,
    KIND_LLM,
    DocumentAnchor,
    EntityProfile,
    EstablishedRendering,
    LlmCallBudget,
    ProtectedStructure,
    ProtectedTranslationJob,
    TranslationContext,
    TranslationJob,
    collect_prompt_references,
    project_prompt_references,
    translate_protected_request_async,
    translate_request_async,
)
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import connect
from wuwaterm.knowledge_builder import EntitySpec
from wuwaterm.knowledge_runtime import KnowledgeRuntime
from wuwaterm.models import TermRecord
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.translation_cache import (
    DEFAULT_MAX_BYTES,
    TranslationCache,
    build_translation_cache_key,
)
from wuwaterm.translation_plan import canonical_json, sha256_bytes
from wuwaterm_api.app import create_app
from wuwaterm_api.auth import DeviceStore
from tests.conftest import make_knowledge_db, make_terms_db, post, provenance
from wuwaterm_api.settings import (
    ApiConfigError,
    ApiSettings,
    validate_serve_numeric_settings,
)


TERMS_RECORDS = (
    TermRecord("resonator", "fixture", "101", "Role_101", "今汐", "Jinhsi"),
    TermRecord("item", "fixture", "103", "Item_103", "星声", "Astrite"),
    TermRecord("echo", "fixture", "104", "Echo_104", "声骸", "Echo"),
)

SOURCE_CHANGELIST = "300001"
SOURCE_COMMIT = "commit-cache-v1"


def _provenance(
    commit: str = SOURCE_COMMIT, game_version: str = "2.4"
) -> SourceProvenance:
    return provenance(commit, game_version, changelist=SOURCE_CHANGELIST)


def _create_terms_db(
    db_path: Path,
    *,
    extra_records: tuple[TermRecord, ...] = (),
    commit: str = SOURCE_COMMIT,
) -> str:
    return make_terms_db(
        db_path,
        records=(*TERMS_RECORDS, *extra_records),
        commit=commit,
        changelist=SOURCE_CHANGELIST,
    )


def _create_kb_db(
    kb_path: Path,
    *,
    terms_db_revision: str,
    gloss_suffix: str = "",
    english_name: str = "Glacio",
) -> None:
    make_knowledge_db(
        kb_path,
        terms_db_revision=terms_db_revision,
        entities=(
            EntitySpec(
                "element:glacio",
                "element",
                "BinData/element.json",
                "1",
                "冷凝",
                english_name,
                "official_authoritative",
                f"Ice-aligned Resonator damage attribute.{gloss_suffix}",
            ),
        ),
        commit=SOURCE_COMMIT,
        changelist=SOURCE_CHANGELIST,
    )


def _configure_llm(
    monkeypatch: pytest.MonkeyPatch,
    *,
    base_url: str = "https://llm.invalid/v1",
    api_key: str = "sk-secret-value-never-in-key",
    model: str = "model-v1",
) -> None:
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", base_url)
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", api_key)
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", model)
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_ZH_EN", "disabled")
    monkeypatch.setenv("WUWATERM_TRANSLATION_THINKING_EN_ZH", "disabled")


def _ok_json(text: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})


def test_exact_hit_skips_upstream_llm_before_llm_call_and_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure_llm(monkeypatch)
    db_path = tmp_path / "terms.db"
    _create_terms_db(db_path)

    llm_calls = 0
    guard_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        return _ok_json("Jinhsi gathered Astrite on the shore.")

    translator = SentenceTranslator(
        db_path,
        en_zh_protocol=True,
        llm_transport=httpx.MockTransport(handler),
    )
    service = translator.service
    cache = TranslationCache(max_entries=16, ttl_seconds=60.0)
    budget = LlmCallBudget(1)

    def before_llm_call() -> None:
        nonlocal guard_calls
        guard_calls += 1
        budget()

    async def exercise() -> tuple[Any, Any]:
        job = TranslationJob(text="今汐在岸边收集星声。")
        first = await translate_request_async(
            service,
            translator,
            job,
            before_llm_call=before_llm_call,
            translation_cache=cache,
        )
        second = await translate_request_async(
            service,
            translator,
            job,
            before_llm_call=before_llm_call,
            translation_cache=cache,
        )
        return first, second

    first, second = asyncio.run(exercise())
    assert first.kind == KIND_LLM
    assert second == first
    assert llm_calls == 1
    assert guard_calls == 1
    assert budget.in_window() == 1
    assert cache.stats()["hits"] == 1
    assert cache.stats()["misses"] == 1
    assert cache.stats()["entries"] == 1


def test_ttl_expiration_evicts_and_triggers_retranslation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure_llm(monkeypatch)
    db_path = tmp_path / "terms.db"
    _create_terms_db(db_path)

    now = 1000.0
    llm_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        return _ok_json(f"Translation #{llm_calls}.")

    translator = SentenceTranslator(
        db_path,
        en_zh_protocol=True,
        llm_transport=httpx.MockTransport(handler),
    )
    cache = TranslationCache(max_entries=16, ttl_seconds=30.0, clock=lambda: now)
    job = TranslationJob(text="这是一句需要过期重译的文本。")

    first = asyncio.run(
        translate_request_async(
            translator.service, translator, job, translation_cache=cache
        )
    )
    now = 1029.0
    second = asyncio.run(
        translate_request_async(
            translator.service, translator, job, translation_cache=cache
        )
    )
    now = 1030.0  # monotonic() < expires_at fails at exact expiry
    third = asyncio.run(
        translate_request_async(
            translator.service, translator, job, translation_cache=cache
        )
    )

    assert first.text == "Translation #1."
    assert second.text == "Translation #1."
    assert third.text == "Translation #2."
    assert llm_calls == 2
    assert cache.stats()["evictions"] == 1


def test_lru_eviction_by_entries_and_4mib_byte_cap_and_oversized_entry_skip() -> None:
    cache_small = TranslationCache(max_entries=2, ttl_seconds=60.0)
    assert cache_small.put("k1", text="one", to_chinese=False)
    assert cache_small.put("k2", text="two", to_chinese=False)
    assert cache_small.get("k1") is not None  # refresh k1; k2 becomes LRU
    assert cache_small.put("k3", text="three", to_chinese=False)
    assert cache_small.get("k2") is None
    assert cache_small.get("k1") is not None
    assert cache_small.get("k3") is not None
    assert cache_small.stats()["evictions"] == 1

    # Single entry > 256 KiB is skipped without evicting existing entries.
    cache_default = TranslationCache()
    assert cache_default.put("keep", text="short entry", to_chinese=False)
    oversized_text = "x" * (257 * 1024)
    assert not cache_default.put("huge", text=oversized_text, to_chinese=False)
    assert cache_default.get("huge") is None
    assert cache_default.get("keep") is not None

    # 4 MiB total byte cap evicts LRU entries even when max_entries=256 is not reached.
    chunk_text = "a" * (200 * 1024)  # < 256 KiB each; ~25 entries would exceed 4 MiB
    for idx in range(30):
        assert cache_default.put(f"item-{idx}", text=chunk_text, to_chinese=False)
    stats = cache_default.stats()
    assert stats["bytes"] <= DEFAULT_MAX_BYTES
    assert stats["entries"] < 30
    assert stats["evictions"] > 0
    assert cache_default.get("item-0") is None
    assert cache_default.get("item-29") is not None


def test_prompt_references_replay_matches_initial_response(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure_llm(monkeypatch)
    db_path = tmp_path / "terms.db"
    kb_path = tmp_path / "knowledge.db"
    rev = _create_terms_db(db_path)
    _create_kb_db(kb_path, terms_db_revision=rev)

    llm_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        return _ok_json("Jinhsi uses Glacio damage.")

    kb_runtime = KnowledgeRuntime(kb_path)
    translator = SentenceTranslator(
        db_path,
        en_zh_protocol=True,
        llm_transport=httpx.MockTransport(handler),
        knowledge_runtime=kb_runtime,
    )
    cache = TranslationCache(max_entries=16, ttl_seconds=60.0)
    job = TranslationJob(text="今汐造成冷凝伤害。")

    async def run_once() -> tuple[Any, dict[str, Any]]:
        with collect_prompt_references() as collector:
            outcome = await translate_request_async(
                translator.service,
                translator,
                job,
                translation_cache=cache,
            )
            snapshot = collector.snapshot()
        projected = project_prompt_references(snapshot)
        return outcome, projected

    out1, refs1 = asyncio.run(run_once())
    out2, refs2 = asyncio.run(run_once())

    assert llm_calls == 1
    assert out1 == out2
    assert refs1 == refs2
    assert len(refs2["calls"]) == 1
    assert any(item["kind"] == "dictionary_reference" for item in refs2["items"])
    assert any(item["kind"] == "domain_knowledge" for item in refs2["items"])

    # A request without include_prompt_references must not hit the snapshot-bearing entry
    # and must not reuse a non-reference cache entry for include_prompt_references=true.
    out3 = asyncio.run(
        translate_request_async(
            translator.service, translator, job, translation_cache=cache
        )
    )
    assert out3 == out1
    assert llm_calls == 2


def test_managed_cache_follows_knowledge_reload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        prompt = request.content.decode()
        (marker,) = [word for word in ("Frost", "Rime") if word in prompt]
        calls.append(marker)
        return _ok_json(f"Jinhsi deals {marker} damage.")

    monkeypatch.setattr(
        "wuwaterm.application.SentenceTranslator",
        partial(SentenceTranslator, llm_transport=httpx.MockTransport(handler)),
    )
    runtime, app = _managed_app(tmp_path)
    layout = runtime.layout
    payload = {"text": "今汐造成冷凝伤害。", "include_prompt_references": True}
    try:
        runtime.update_llm_config(
            {"base_url": "https://llm.invalid/v1", "model": "test", "api_key": "fixture"}
        )
        # Keep the dictionary byte-identical so it cannot mask stale KB evidence.
        terms = tmp_path / "source.db"
        revision = _create_terms_db(terms)
        for name, marker in (("rev-a", "Frost"), ("rev-b", "Rime")):
            layout.revision_dir(name).mkdir(parents=True)
            shutil.copyfile(terms, layout.terms_db_path(name))
            _create_kb_db(
                layout.knowledge_db_path(name),
                terms_db_revision=revision,
                english_name=marker,
            )
            pointer = layout.write_active(name, terms=True, knowledge=True)
            runtime.reload_from_disk(expected=pointer)

            for _ in range(2):
                response = post(app, "/v1/translations", payload, token=AUTH)
                assert response.status_code == 200, response.text
                body = response.json()
                assert body["text"] == f"Jinhsi deals {marker} damage."
                items = body["prompt_references"]["items"]
                assert [
                    item["en"] for item in items if item["kind"] == "domain_knowledge"
                ] == [marker]
    finally:
        runtime.close()
    assert calls == ["Frost", "Rime"]


def test_cache_key_dimensions_and_privacy_invariants(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure_llm(monkeypatch, api_key="sk-secret-one")
    db_path_a = tmp_path / "terms_a.db"
    db_path_b = tmp_path / "terms_b.db"
    kb_path = tmp_path / "knowledge.db"
    rev_a = _create_terms_db(db_path_a, commit="commit-a")
    _create_terms_db(
        db_path_b,
        commit="commit-b",
        extra_records=(TermRecord("item", "fixture", "999", "Item_999", "新词", "NewTerm"),),
    )
    _create_kb_db(kb_path, terms_db_revision=rev_a)

    translator_a = SentenceTranslator(
        db_path_a, en_zh_protocol=True, knowledge_runtime=KnowledgeRuntime(kb_path)
    )
    translator_b = SentenceTranslator(
        db_path_b, en_zh_protocol=True, knowledge_runtime=KnowledgeRuntime(kb_path)
    )

    source = "今汐在测试缓存键唯一性。"
    prepared = translator_a.prepare_text(source)
    base_key = build_translation_cache_key(
        translator_a,
        request_kind="plain",
        to_chinese=False,
        retrieval_mode="auto",
        include_prompt_references=False,
        source_text=source,
        prepared_text=prepared,
        context=None,
    )
    assert len(base_key) == 64
    assert all(ch in "0123456789abcdef" for ch in base_key)
    assert "sk-secret" not in base_key
    assert source not in base_key

    # Rotating API key does not invalidate the cache key.
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "sk-secret-two")
    assert (
        build_translation_cache_key(
            translator_a,
            request_kind="plain",
            to_chinese=False,
            retrieval_mode="auto",
            include_prompt_references=False,
            source_text=source,
            prepared_text=prepared,
            context=None,
        )
        == base_key
    )

    # Every dimension change produces a distinct key.
    variants = [
        # Direction
        build_translation_cache_key(
            translator_a,
            request_kind="plain",
            to_chinese=True,
            retrieval_mode="auto",
            include_prompt_references=False,
            source_text=source,
            prepared_text=prepared,
            context=None,
        ),
        # Terms DB identity
        build_translation_cache_key(
            translator_b,
            request_kind="plain",
            to_chinese=False,
            retrieval_mode="auto",
            include_prompt_references=False,
            source_text=source,
            prepared_text=prepared,
            context=None,
        ),
        # retrieval_mode: auto vs off
        build_translation_cache_key(
            translator_a,
            request_kind="plain",
            to_chinese=False,
            retrieval_mode="off",
            include_prompt_references=False,
            source_text=source,
            prepared_text=prepared,
            context=None,
        ),
        # context is None vs empty TranslationContext()
        build_translation_cache_key(
            translator_a,
            request_kind="plain",
            to_chinese=False,
            retrieval_mode="auto",
            include_prompt_references=False,
            source_text=source,
            prepared_text=prepared,
            context=TranslationContext(),
        ),
        # include_prompt_references
        build_translation_cache_key(
            translator_a,
            request_kind="plain",
            to_chinese=False,
            retrieval_mode="auto",
            include_prompt_references=True,
            source_text=source,
            prepared_text=prepared,
            context=None,
        ),
        # request_kind
        build_translation_cache_key(
            translator_a,
            request_kind="long_plain",
            to_chinese=False,
            retrieval_mode="auto",
            include_prompt_references=False,
            source_text=source,
            prepared_text=prepared,
            context=None,
        ),
    ]
    assert len(set(variants) | {base_key}) == len(variants) + 1

    # KB version change invalidates key when retrieval_mode != "off".
    _create_kb_db(kb_path, terms_db_revision=rev_a, gloss_suffix=" v2")
    assert (
        build_translation_cache_key(
            translator_a,
            request_kind="plain",
            to_chinese=False,
            retrieval_mode="auto",
            include_prompt_references=False,
            source_text=source,
            prepared_text=prepared,
            context=None,
        )
        != base_key
    )

    # Model change invalidates key.
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "model-v2")
    assert (
        build_translation_cache_key(
            translator_a,
            request_kind="plain",
            to_chinese=False,
            retrieval_mode="auto",
            include_prompt_references=False,
            source_text=source,
            prepared_text=prepared,
            context=None,
        )
        != base_key
    )


def test_cache_key_separates_long_doc_ledger_anchor_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A breadcrumb, an authority and a character card each change the key.

    The anchor enters the key through its dataclass shape, so a field that is
    not part of that shape would silently share a cache entry between two
    requests whose prompts differ. The two rendering variants differ only in
    `authority`, which is the narrowest case of that risk.
    """
    _configure_llm(monkeypatch)
    db_path = tmp_path / "terms.db"
    _create_terms_db(db_path)
    translator = SentenceTranslator(db_path, en_zh_protocol=True)
    source = "锁暝在等。"
    prepared = translator.prepare_text(source)

    def key(anchor: DocumentAnchor) -> str:
        return build_translation_cache_key(
            translator,
            request_kind="plain",
            to_chinese=False,
            retrieval_mode="off",
            include_prompt_references=False,
            source_text=source,
            prepared_text=prepared,
            context=TranslationContext(document_anchor=anchor),
        )

    path = ("第三章 潮汐之下", "二、黑海岸会面")
    anchors = [
        DocumentAnchor(topic="潮汐之下", section_path=path),
        DocumentAnchor(topic="潮汐之下", section_heading="二、黑海岸会面"),
        DocumentAnchor(topic="潮汐之下", section_path=path[:1]),
        DocumentAnchor(
            topic="潮汐之下",
            section_path=path,
            established_renderings=(EstablishedRendering("锁暝", "Suoming"),),
        ),
        DocumentAnchor(
            topic="潮汐之下",
            section_path=path,
            established_renderings=(
                EstablishedRendering("锁暝", "Suoming", "human"),
            ),
        ),
        DocumentAnchor(
            topic="潮汐之下",
            section_path=path,
            entity_profiles=(EntityProfile("锁暝", "Suoming", "she"),),
        ),
    ]
    keys = [key(anchor) for anchor in anchors]
    assert len(set(keys)) == len(keys)
    # The same context hashes the same twice. Anchor identity is deterministic.
    assert key(anchors[0]) == keys[0]


def test_cache_key_covers_doc_state_long_window_and_brief_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Document state and long-text dimensions must each separate cache keys."""
    _configure_llm(monkeypatch)
    db_path = tmp_path / "terms.db"
    _create_terms_db(db_path)
    translator = SentenceTranslator(db_path, en_zh_protocol=True)
    source = "今汐在长文缓存键里。"
    prepared = translator.prepare_text(source)
    from wuwaterm.evidence import DocLedgerEntry, DocState
    from wuwaterm.translation_cache import _serialize_context

    def key(*, request_kind: str = "plain", context: Any = None, **extra: Any) -> str:
        return build_translation_cache_key(
            translator,
            request_kind=request_kind,
            to_chinese=False,
            retrieval_mode="off",
            include_prompt_references=False,
            source_text=source,
            prepared_text=prepared,
            context=context,
            **extra,
        )

    def protected_key(**extra: Any) -> str:
        return build_translation_cache_key(
            translator,
            request_kind="protected",
            to_chinese=False,
            retrieval_mode="off",
            include_prompt_references=False,
            visible_segments=("visible",),
            visible_contexts=("ctx",),
            forced_to_chinese=None,
            fallback_to_plain=False,
            fallback_text=None,
            context=TranslationContext(),
            **extra,
        )

    empty_context = TranslationContext()
    assert _serialize_context(None) is None
    assert "doc_state" not in _serialize_context(empty_context)
    state_a = DocState(
        genre="story",
        register="neutral",
        topic="甲",
        renderings=(DocLedgerEntry("心", "Hsin", "official"),),
    )
    state_b = DocState(
        genre="story",
        register="neutral",
        topic="甲",
        renderings=(DocLedgerEntry("心", "Hsin", "auto_unconfirmed"),),
    )
    assert _serialize_context(TranslationContext(doc_state=state_a))["doc_state"] is not None
    empty_key = key(context=empty_context)
    state_a_key = key(context=TranslationContext(doc_state=state_a))
    state_b_key = key(context=TranslationContext(doc_state=state_b))
    assert len({empty_key, state_a_key, state_b_key}) == 3

    # Long-text-only dimensions do not alter plain or protected cache keys.
    long_params = {
        "long_text_segment_limit": 4500,
        "document_brief_enabled": True,
    }
    assert key(context=empty_context, **long_params) == empty_key
    assert protected_key(**long_params) == protected_key()

    # Long-text keys separate window limits and the DocumentBrief switch.
    long_default = key(request_kind="long_plain", context=empty_context)
    long_4500 = key(
        request_kind="long_plain",
        context=empty_context,
        long_text_segment_limit=4500,
        document_brief_enabled=False,
    )
    long_1800 = key(
        request_kind="long_plain",
        context=empty_context,
        long_text_segment_limit=1800,
        document_brief_enabled=False,
    )
    long_brief = key(
        request_kind="long_plain",
        context=empty_context,
        long_text_segment_limit=4500,
        document_brief_enabled=True,
    )
    assert len({long_default, long_4500, long_1800, long_brief}) == 4


def test_cache_key_changes_with_dictionary_identity_and_matcher_revision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure_llm(monkeypatch)
    db_path = tmp_path / "terms.db"
    _create_terms_db(db_path)
    translator = SentenceTranslator(db_path, en_zh_protocol=True)
    source = "今汐在测试缓存键。"
    prepared = translator.prepare_text(source)

    def key() -> str:
        return build_translation_cache_key(
            translator,
            request_kind="plain",
            to_chinese=False,
            retrieval_mode="off",
            include_prompt_references=False,
            source_text=source,
            prepared_text=prepared,
            context=None,
        )

    base_key = key()

    # A new terms.db revision must not reuse translations cached under the old one.
    original_digest = translator.dictionary_identity_digest
    monkeypatch.setattr(
        translator, "dictionary_identity_digest", lambda: "other-dictionary-digest"
    )
    assert key() != base_key
    monkeypatch.setattr(translator, "dictionary_identity_digest", original_digest)
    assert key() == base_key

    # A matcher label bump must invalidate keys cached under the previous label.
    monkeypatch.setattr("wuwaterm.translation_cache.MATCHER_REVISION", "0" * 64)
    assert key() != base_key


def test_cache_key_tracks_zh_hant_without_a_metadata_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure_llm(monkeypatch)
    db_path = tmp_path / "terms.db"
    _create_terms_db(db_path)
    translator = SentenceTranslator(db_path, en_zh_protocol=True)
    source = "今汐在测试繁中缓存键。"
    prepared = translator.prepare_text(source)

    def key() -> str:
        return build_translation_cache_key(
            translator,
            request_kind="plain",
            to_chinese=False,
            retrieval_mode="off",
            include_prompt_references=False,
            source_text=source,
            prepared_text=prepared,
            context=None,
        )

    base_key = key()
    snapshot = translator.service.snapshot()
    # With no Hant rows the digest is exactly the pre-Hant payload, so every
    # existing cache entry stays valid.
    assert translator.dictionary_identity_digest() == sha256_bytes(
        canonical_json(
            {
                "revision": snapshot.dictionary_identity.revision,
                "metadata": tuple(sorted(snapshot.metadata.items())),
            }
        )
    )
    metadata = translator.service.metadata()
    with connect(db_path) as writer:
        term_id = writer.execute(
            "SELECT id FROM terms WHERE zh = '声骸'"
        ).fetchone()[0]
        writer.execute(
            "INSERT INTO term_localizations(term_id, lang, surface, normalized) "
            "VALUES (?, 'zh-Hant', '聲骸', '聲骸')",
            (term_id,),
        )
        writer.commit()

    # The side table changed but no metadata row did: the Hant digest alone
    # must separate the key, because 聲骸 now participates in term locking.
    assert translator.service.metadata() == metadata
    hant_key = key()
    assert hant_key != base_key

    # Japanese/Korean rows do not participate in locking, so they never move
    # the key on their own.
    with connect(db_path) as writer:
        writer.execute(
            "INSERT INTO term_localizations(term_id, lang, surface, normalized) "
            "VALUES (?, 'ja', 'エコー', 'エコー')",
            (term_id,),
        )
        writer.commit()
    assert key() == hant_key


def test_errors_fallbacks_markup_and_disabled_cache_never_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = tmp_path / "terms.db"
    _create_terms_db(db_path)

    # 1. Error response never enters cache.
    _configure_llm(monkeypatch)
    attempts = 0

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(500, json={"error": "upstream down"})
        return _ok_json("Recovered answer.")

    translator = SentenceTranslator(
        db_path,
        en_zh_protocol=True,
        llm_transport=httpx.MockTransport(flaky_handler),
    )
    cache = TranslationCache(max_entries=16, ttl_seconds=60.0)
    job = TranslationJob(text="这句第一次会失败。")

    err_out = asyncio.run(
        translate_request_async(
            translator.service, translator, job, translation_cache=cache
        )
    )
    assert err_out.kind == KIND_ERROR
    assert cache.stats()["entries"] == 0

    ok_out = asyncio.run(
        translate_request_async(
            translator.service, translator, job, translation_cache=cache
        )
    )
    assert ok_out.kind == KIND_LLM
    assert ok_out.text == "Recovered answer."
    assert cache.stats()["entries"] == 1
    assert attempts == 2

    # 2. Dictionary fallback when LLM is not configured never enters cache.
    monkeypatch.delenv("WUWATERM_OPENAI_API_KEY", raising=False)
    fallback_out = asyncio.run(
        translate_request_async(
            translator.service,
            translator,
            TranslationJob(text="今汐前往星声之地。"),
            allow_dictionary_fallback=True,
            translation_cache=cache,
        )
    )
    assert fallback_out.kind == KIND_DICTIONARY_FALLBACK
    assert cache.stats()["entries"] == 1

    # 3. markup_translator path bypasses cache completely.
    _configure_llm(monkeypatch)
    markup_calls = 0

    async def fake_markup(markup: str, *, to_chinese: bool, before_llm_call=None):
        nonlocal markup_calls
        markup_calls += 1
        from wuwaterm.application import MarkupTranslation

        return MarkupTranslation(text="<b>Markup</b>")

    markup_job = TranslationJob(text="Markup text", markup="<b>Markup text</b>")
    asyncio.run(
        translate_request_async(
            translator.service,
            translator,
            markup_job,
            markup_translator=fake_markup,
            translation_cache=cache,
        )
    )
    asyncio.run(
        translate_request_async(
            translator.service,
            translator,
            markup_job,
            markup_translator=fake_markup,
            translation_cache=cache,
        )
    )
    assert markup_calls == 2

    # 4. max_entries=0 disables caching.
    disabled_cache = TranslationCache(max_entries=0, ttl_seconds=60.0)
    assert not disabled_cache.enabled
    assert not disabled_cache.put("k", text="v", to_chinese=False)
    assert disabled_cache.get("k") is None
    assert disabled_cache.stats()["entries"] == 0
    asyncio.run(
        translate_request_async(
            translator.service,
            translator,
            TranslationJob(text="这句不应进入禁用缓存。"),
            translation_cache=disabled_cache,
        )
    )
    assert disabled_cache.stats()["entries"] == 0
    assert attempts == 3


def test_protected_translation_and_api_end_to_end_cache_and_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _configure_llm(monkeypatch)
    db_path = tmp_path / "terms.db"
    _create_terms_db(db_path)

    llm_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        payload = request.read().decode("utf-8")
        if "__WUWA_HTML_" in payload:
            # Echo structure placeholder token back intact.
            import re

            tokens = re.findall(r"__WUWA_HTML_[0-9a-f]{16}_\d{4,}__", payload)
            content = f"Hello {tokens[0]} world" if tokens else "Hello world"
            return _ok_json(content)
        return _ok_json("Plain cached response.")

    settings = build_settings(
        tmp_path,
        db_path,
        llm_calls_per_minute=1,
        rate_limit_per_minute=20,
    )
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    _, token = issue_device(store, "cache-test-device")
    translator = SentenceTranslator(
        db_path,
        en_zh_protocol=True,
        llm_transport=httpx.MockTransport(handler),
    )
    app = create_app(settings, device_store=store, translator=translator)

    # First plain API call uses the single llm_calls_per_minute slot; second identical call hits cache.
    r1 = post(app, "/v1/translations", {"text": "今汐在测试接口缓存。"}, token=token)
    r2 = post(app, "/v1/translations", {"text": "今汐在测试接口缓存。"}, token=token)
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.json()["text"] == r2.json()["text"] == "Plain cached response."
    assert set(r2.json()) == {"kind", "text", "direction", "dictionary_miss", "request_id"}
    assert "X-WuwaTerm-Cache" not in r2.headers
    assert llm_calls == 1

    # Protected translation cache hit directly via application layer.
    p_cache = TranslationCache(max_entries=16, ttl_seconds=60.0)
    p_job = ProtectedTranslationJob(
        visible_segments=("你好 ", " 世界"),
        structures=(ProtectedStructure(original="<b>", visible_context=""),),
    )
    p1 = asyncio.run(
        translate_protected_request_async(
            translator.service, translator, p_job, translation_cache=p_cache
        )
    )
    p2 = asyncio.run(
        translate_protected_request_async(
            translator.service, translator, p_job, translation_cache=p_cache
        )
    )
    assert p1.kind == KIND_LLM
    assert p1.protected_used is True
    assert p2 == p1
    assert llm_calls == 2

    metrics_snap = app.state.metrics.snapshot()
    assert metrics_snap["cache"] == {"hits": 1, "misses": 1, "hit_rate": 0.5}
    assert metrics_snap["llm"]["requests"] == 1

    # ApiSettings validation for cache env vars.
    monkeypatch.setenv("WUWATERM_API_TRANSLATION_CACHE_MAX_ENTRIES", "0")
    monkeypatch.setenv("WUWATERM_API_TRANSLATION_CACHE_TTL_SECONDS", "60")
    valid_settings = ApiSettings.from_env()
    validate_serve_numeric_settings(valid_settings)
    assert valid_settings.translation_cache_max_entries == 0
    assert valid_settings.translation_cache_ttl_seconds == 60

    monkeypatch.setenv("WUWATERM_API_TRANSLATION_CACHE_MAX_ENTRIES", "9999")
    bad_settings = ApiSettings.from_env()
    with pytest.raises(ApiConfigError):
        validate_serve_numeric_settings(bad_settings)


def test_protected_fallback_to_plain_skips_cache_and_isolates_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import re

    _configure_llm(monkeypatch)
    db_path = tmp_path / "terms.db"
    _create_terms_db(db_path)

    responses: list[str] = [
        # 1. Protected attempt breaks placeholder -> triggers plain fallback.
        "broken output missing placeholder",
        "Plain fallback translation.",
    ]
    llm_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        if responses:
            return _ok_json(responses.pop(0))
        payload = request.read().decode("utf-8")
        tokens = re.findall(r"__WUWA_HTML_[0-9a-f]{16}_\d{4,}__", payload)
        content = f"Hello {tokens[0]} world" if tokens else "Plain response."
        return _ok_json(content)

    translator = SentenceTranslator(
        db_path,
        en_zh_protocol=True,
        llm_transport=httpx.MockTransport(handler),
    )
    cache = TranslationCache(max_entries=16, ttl_seconds=60.0)
    segments = ("你好 ", " 世界")
    structures = (ProtectedStructure(original="<b>", visible_context=""),)
    fallback_text = "你好 世界"

    # Degraded fallback_to_plain=True result (protected_used=False) skips TTL cache.
    fb_job = ProtectedTranslationJob(
        visible_segments=segments,
        structures=structures,
        forced_to_chinese=False,
        fallback_text=fallback_text,
        fallback_to_plain=True,
    )
    fb_out = asyncio.run(
        translate_protected_request_async(
            translator.service, translator, fb_job, translation_cache=cache
        )
    )
    assert (fb_out.kind, fb_out.protected_used, fb_out.text) == (
        KIND_LLM,
        False,
        "Plain fallback translation.",
    )
    assert cache.stats()["entries"] == 0
    assert llm_calls == 2

    # Subsequent healthy call with fallback_to_plain=True succeeds and caches.
    ok_fb = asyncio.run(
        translate_protected_request_async(
            translator.service, translator, fb_job, translation_cache=cache
        )
    )
    assert ok_fb.protected_used is True
    assert cache.stats()["entries"] == 1
    assert llm_calls == 3

    # Identical source/target with fallback_to_plain=False must NOT share cache entry.
    strict_job = ProtectedTranslationJob(
        visible_segments=segments,
        structures=structures,
        forced_to_chinese=False,
        fallback_text=fallback_text,
        fallback_to_plain=False,
    )
    strict_out = asyncio.run(
        translate_protected_request_async(
            translator.service, translator, strict_job, translation_cache=cache
        )
    )
    assert strict_out.protected_used is True
    assert llm_calls == 4
    assert cache.stats()["entries"] == 2
    assert cache.stats()["hits"] == 0

    # forced_to_chinese=None vs True must produce distinct keys even when
    # combined_visible resolves to the same direction (e.g. English visible text
    # paired with Chinese fallback_text).
    auto_key = build_translation_cache_key(
        translator,
        request_kind="protected",
        to_chinese=True,
        retrieval_mode="auto",
        include_prompt_references=False,
        visible_segments=("Hello ", " world"),
        visible_contexts=("",),
        forced_to_chinese=None,
        fallback_to_plain=True,
        fallback_text="你好世界",
    )
    forced_key = build_translation_cache_key(
        translator,
        request_kind="protected",
        to_chinese=True,
        retrieval_mode="auto",
        include_prompt_references=False,
        visible_segments=("Hello ", " world"),
        visible_contexts=("",),
        forced_to_chinese=True,
        fallback_to_plain=True,
        fallback_text="你好世界",
    )
    assert auto_key != forced_key
