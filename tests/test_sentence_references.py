"""Exact dictionary precedence and competing soft alternatives."""

from __future__ import annotations

import asyncio

import pytest

from wuwaterm.application import (
    KIND_EXACT,
    TranslationJob,
    lookup_official_collisions,
    translate_request_async,
)
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.models import TermEntry, TermRecord
from wuwaterm.sentence import (
    SentenceTranslator,
)
from wuwaterm.term_classification import (
    generic_speaker_label_sources,
    generic_speaker_system_label_sources,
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


def _item(zh: str, en: str, number: int | str) -> TermRecord:
    return TermRecord("item", "BinData/item/iteminfo.json", f"tier-base:{number}", f"tier-base:{number}", zh, en)


@pytest.fixture(autouse=True)
def _llm_env(monkeypatch):
    # The transport takes its endpoint from the environment. No request here
    # leaves the process: a mock transport replies to each one.
    monkeypatch.setenv("WUWATERM_OPENAI_BASE_URL", "http://127.0.0.1:4000/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "test-model")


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
    assert translator.prepare_text("伴星任务：你好。") == "伴星任务:你好。"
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
    assert translator.prepare_text("流放者：你好。") == "流放者:你好。"
    unit = translator._prepare_unit("Where can I find Exile?", to_chinese=True)
    # Conflicting speaker variant (马仔 -> Exile) is dropped when canonical echo (流放者 -> Exile) exists.
    assert {ref.zh for ref in unit.references} == {"流放者"}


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
