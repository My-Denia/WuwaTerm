"""Traditional Chinese text finds the same official names as simplified text.

Matching reads its text through ``fold_script``, so a traditional or mixed
spelling needs no row of its own; only an official ``zh-Hant`` surface with its
own wording does. These tests use real ``TermService``/``SentenceTranslator``
instances over a temporary schema-3 database, plus the pure snapshot builder for
the policy edges.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tests._product_test_helpers import (
    exclusion_metadata_json,
    make_terms_db,
    set_metadata_value,
)
from wuwaterm.constants import FREE_TEXT_LOCK_ZH_EXCLUSIONS_KEY
from wuwaterm.lookup import TermService, build_lockable_snapshot
from wuwaterm.models import TermEntry, TermRecord
from wuwaterm.normalize import normalize_text
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.term_matching import TermSpanMatcher
from wuwaterm.term_preparation import prepare_term_segment


def _record(
    zh: str,
    en: str,
    *,
    hant: str | None = None,
    category: str = "core_term",
    source_id: str,
) -> TermRecord:
    return TermRecord(
        category=category,
        source_file="fixture",
        source_id=source_id,
        text_key=f"Fixture_{source_id}",
        zh=zh,
        en=en,
        localizations=(("zh-Hant", hant),) if hant else (),
    )


def _entry(
    index: int,
    zh: str,
    en: str,
    *,
    category: str = "core_term",
) -> TermEntry:
    return TermEntry(
        id=index,
        category=category,
        source_file="fixture",
        source_id=str(index),
        text_key=f"Fixture_{index}",
        zh=zh,
        en=en,
        pinyin="",
        pinyin_abbrev="",
    )


def _hant_rows(*rows: tuple[int, str]) -> tuple[tuple[int, str, str], ...]:
    return tuple((term_id, surface, normalize_text(surface)) for term_id, surface in rows)


# One hant surface per official meaning used by the end-to-end article below.
ARTICLE_RECORDS = (
    _record("炽霞", "Chixia", hant="熾霞", category="resonator", source_id="1"),
    _record("维里奈", "Verina", hant="維里奈", category="resonator", source_id="2"),
    _record("瑝珑", "Huanglong", hant="瑝瓏", category="location", source_id="3"),
    _record("残象", "Tacet Discord", hant="殘象", source_id="4"),
)


def test_zh_hant_surfaces_lock_and_reference_official_pairs(tmp_path: Path) -> None:
    db_path = make_terms_db(tmp_path / "terms.db", ARTICLE_RECORDS)
    translator = SentenceTranslator(db_path)
    try:
        text = "熾霞與維里奈在瑝瓏遭遇殘象。"
        locked = translator.lock_terms(text)
        assert {(zh, en) for _, zh, en in locked.locks} == {
            ("炽霞", "Chixia"),
            ("维里奈", "Verina"),
            ("瑝珑", "Huanglong"),
            ("残象", "Tacet Discord"),
        }
        assert locked.restore(locked.locked_text) == (
            "Chixia與Verina在Huanglong遭遇Tacet Discord。"
        )

        referenced = translator._lock_terms_with_references(text, to_chinese=False)
        assert referenced.locks == ()
        assert {
            (ref.source, ref.zh, ref.en) for ref in referenced.references
        } == {
            ("熾霞", "炽霞", "Chixia"),
            ("維里奈", "维里奈", "Verina"),
            ("瑝瓏", "瑝珑", "Huanglong"),
            ("殘象", "残象", "Tacet Discord"),
        }
    finally:
        translator.service.close()


@pytest.mark.parametrize(
    ("text", "written", "names"),
    [
        ("隊伍：維裡奈。", "維裡奈", ["Verina"]),
        ("隊伍：維里奈。", "維里奈", ["Verina"]),
        ("队伍：维里奈。", "维里奈", ["Verina"]),
        ("固有技能：潜謀。", "潜謀", ["Secret Strategist"]),
        # The two-character speaker 赛里 is only ever written 赛里 or 賽里.
        ("一場競賽裡的事。", "", []),
        ("賽里來了。", "賽里", ["Sari"]),
        # An official surface with its own wording never lends its folded form.
        ("她叫迷霧。", "迷霧", ["Misty"]),
        ("海边起了迷雾。", "", []),
        ("敵人：夢魘亞當・碎骨", "夢魘亞當・碎骨", ["Nightmare: Adam Smasher"]),
        ("技能：佩洛，悠著點", "佩洛，悠著點", ["Pero, Easy"]),
        # Several official names: a model chooses, nothing is written without one.
        ("父親來了。", "父親", ["Father", "Chisa's Father"]),
        # Of the two names of 巧手烹调 only one has this traditional spelling.
        ("巧手烹調。", "巧手烹調", ["Skillful Cooking"]),
        # A name as written goes before one of the same length found by folding.
        ("小九離開了。", "小九", ["Jiu"]),
        ("九離來了。", "九離", ["Jiuli"]),
    ],
)
def test_a_name_is_found_in_any_script_and_shown_as_written(
    text: str, written: str, names: list[str]
) -> None:
    entries = (
        _entry(1, "维里奈", "Verina", category="resonator"),
        _entry(2, "潜谋", "Secret Strategist", category="skill"),
        _entry(3, "赛里", "Sari", category="speaker"),
        _entry(4, "米丝蒂", "Misty", category="speaker"),
        _entry(5, "梦魇亚当·重锤", "Nightmare: Adam Smasher", category="echo"),
        _entry(6, "碎骨", "Skull Thrasher", category="weapon"),
        _entry(7, "佩洛，悠着点", "Pero, Easy", category="skill"),
        _entry(8, "父亲", "Father", category="speaker"),
        _entry(9, "父亲", "Chisa's Father", category="speaker"),
        _entry(10, "巧手烹调", "Skillful Cooking", category="skill"),
        _entry(11, "巧手烹调", "Life Skill", category="core_term"),
        _entry(12, "九离", "Jiuli", category="resonator"),
        _entry(13, "小九", "Jiu", category="resonator"),
    )
    bundle = build_lockable_snapshot(
        {},
        entries,
        zh_hant_surfaces=_hant_rows(
            (1, "維里奈"),
            (3, "賽里"),
            (4, "迷霧"),
            (5, "夢魘亞當·碎骨"),
            (7, "佩洛，悠著點"),
            (8, "父親"),
            (9, "父親"),
            (10, "巧手烹調"),
            (12, "九離"),
        ),
    )

    def prepare(to_chinese: bool | None):
        return prepare_term_segment(
            text,
            lockable=bundle.eligible_lockable,
            context_text=text,
            context_offset=0,
            categories=bundle.source_categories,
            reference_only=bundle.reference_only_sources,
            to_chinese=to_chinese,
            allow_plural_inflection=False,
            nfkc_spellings=bundle.nfkc_spellings,
            placeholder_prefix="__WUWA_TERM_0123456789abcdef_",
            reference_candidates=bundle.reference_candidates,
            soft_sources=bundle.soft_sources,
            matcher=bundle.matcher,
        )

    prepared = prepare(False)
    assert prepared.locked_text == text
    assert [
        (ref.source, ref.en, [text[o.start : o.end] for o in ref.occurrences])
        for ref in prepared.references
    ] == [(written, name, [written]) for name in names]

    # Without a model every lock is written out in English.
    without_model = prepare(None)
    assert [en for _, _, en in without_model.locks] == (names if len(names) == 1 else [])
    assert without_model.locked_text.endswith(text.partition(written)[2] if names else text)


def test_zh_hans_exact_surface_keeps_ownership_over_zh_hant_alias(
    tmp_path: Path,
) -> None:
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (
            _record(
                "星炬学院",
                "Startorch Academy",
                hant="星炬學院",
                category="location",
                source_id="10",
            ),
            _record(
                "星炬學院", "Simplified Owner", category="location", source_id="11"
            ),
        ),
    )
    translator = SentenceTranslator(db_path)
    try:
        bundle = translator._lockable_bundle()
        assert dict(bundle.eligible_lockable)["星炬學院"] == ("星炬學院", "Simplified Owner")

        # The canonical row owns the surface and is the only pair the no-model
        # path can substitute; the traditional alias never replaces it.
        assert [(zh, en) for _, zh, en in translator.lock_terms("星炬學院").locks] == [
            ("星炬學院", "Simplified Owner")
        ]
        references = translator._lock_terms_with_references(
            "星炬學院", to_chinese=False
        ).references
        assert {ref.as_tuple() for ref in references} == {
            ("星炬學院", "星炬學院", "Simplified Owner", "location"),
            ("星炬學院", "星炬学院", "Startorch Academy", "location"),
        }
    finally:
        translator.service.close()


def test_ambiguous_zh_hant_surface_is_a_reference_with_every_meaning(
    tmp_path: Path,
) -> None:
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (
            _record("威严", "Dignity", hant="神威", source_id="20"),
            _record("神武", "Awe", hant="神威", source_id="21"),
        ),
    )
    translator = SentenceTranslator(db_path)
    try:
        # The no-model path never hard-locks a multi-meaning traditional
        # surface: it keeps the source text.
        locked = translator.lock_terms("神威")
        assert locked.locks == ()
        assert locked.locked_text == "神威"
        references = translator._lock_terms_with_references(
            "神威", to_chinese=False
        ).references
        assert {(ref.zh, ref.en) for ref in references} == {
            ("威严", "Dignity"),
            ("神武", "Awe"),
        }
        # Neither meaning is ever substituted into the text.
        assert all(ref.source == "神威" for ref in references)
    finally:
        translator.service.close()


def test_single_meaning_zh_hant_surface_keeps_its_own_candidates(
    tmp_path: Path,
) -> None:
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (
            _record("回声", "Echo", hant="回聲", source_id="30"),
            _record("声骸", "Echo", source_id="31"),
        ),
    )
    translator = SentenceTranslator(db_path)
    try:
        # ``Echo`` is shared by two official pairs, but the traditional surface
        # belongs to 回声 only. Falling back to the English candidate table here
        # used to pull the unrelated 声骸 meaning into the prompt.
        references = translator._lock_terms_with_references(
            "回聲", to_chinese=False
        ).references
        assert {(ref.zh, ref.en) for ref in references} == {("回声", "Echo")}
    finally:
        translator.service.close()


def test_zh_hant_alias_collision_does_not_leak_into_a_single_meaning_alias(
    tmp_path: Path,
) -> None:
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (
            _record("回声", "Echo", hant="回聲", source_id="40"),
            _record("代号", "Codename", hant="Echo", source_id="41"),
        ),
    )
    translator = SentenceTranslator(db_path)
    try:
        # ``Echo`` is both 回声's English surface and 代号's traditional alias,
        # so the English key carries two pairs. 回聲 still means 回声 only, and
        # its own candidate entry has to be decided after that merge.
        assert {pair[:2] for pair in translator._reference_candidates()["Echo"]} == {
            ("回声", "Echo"),
            ("代号", "Codename"),
        }
        references = translator._lock_terms_with_references(
            "回聲", to_chinese=False
        ).references
        assert {(ref.zh, ref.en) for ref in references} == {("回声", "Echo")}
    finally:
        translator.service.close()


def test_zh_hant_inherits_reference_only_policy() -> None:
    entries = (_entry(1, "米丝蒂", "Misty"), _entry(2, "雅各布", "Jacob"))
    snapshot = build_lockable_snapshot(
        {},
        entries,
        reference_only=frozenset({"米丝蒂"}),
        zh_hant_surfaces=_hant_rows((1, "迷霧"), (2, "雅各")),
    )
    assert "迷霧" in snapshot.reference_only_sources
    assert "迷霧" in snapshot.context_gated_reference_only_sources
    assert "雅各" not in snapshot.reference_only_sources
    assert dict(snapshot.eligible_lockable)["迷霧"] == ("米丝蒂", "Misty")


def test_zh_hant_inherits_exclusion_policy(tmp_path: Path) -> None:
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (
            _record("声骸", "Echo", hant="聲骸", source_id="1"),
            _record("米丝蒂", "Misty", hant="迷霧", source_id="2"),
        ),
    )
    set_metadata_value(
        db_path,
        FREE_TEXT_LOCK_ZH_EXCLUSIONS_KEY,
        exclusion_metadata_json([("声骸", 12, 2), ("米丝蒂", 12, 2)]),
    )
    translator = SentenceTranslator(db_path)
    try:
        locked = translator._lock_terms_with_references(
            "聲骸與迷霧。", to_chinese=False
        )
        assert (locked.locks, locked.references) == ((), ())
    finally:
        translator.service.close()


def test_single_character_zh_hant_gate_is_not_bypassed() -> None:
    entries = (
        _entry(1, "灯", "Lamp"),
        _entry(2, "椿", "Camellya", category="resonator"),
    )
    snapshot = build_lockable_snapshot(
        {},
        entries,
        zh_hant_surfaces=_hant_rows((1, "炬"), (2, "椿")),
    )
    eligible = {source for source, _official in snapshot.eligible_lockable}
    # A one-character alias that is not the simplified character itself stays
    # out of the matcher; the gate is the same one the simplified path uses.
    assert "炬" not in eligible
    assert "炬" in snapshot.source_categories
    assert "椿" in eligible


def test_en_to_zh_keeps_the_simplified_target(tmp_path: Path) -> None:
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (
            _record("瑝珑", "Huanglong", hant="瑝瓏", category="location", source_id="1"),
            _record("炽霞", "Chixia", hant="熾霞", category="resonator", source_id="2"),
        ),
    )
    translator = SentenceTranslator(db_path)
    try:
        # en -> zh guidance always targets the simplified ``entry.zh``; the
        # traditional alias only widens zh -> en span matching.
        references = translator._lock_terms_with_references(
            "Huanglong and Chixia", to_chinese=True
        ).references
        assert {ref.as_tuple() for ref in references} == {
            ("Huanglong", "瑝珑", "Huanglong", "location"),
            ("Chixia", "炽霞", "Chixia", "resonator"),
        }
        assert all("瑝瓏" not in ref.zh for ref in references)
        assert all("熾霞" not in ref.zh for ref in references)
    finally:
        translator.service.close()


def test_database_without_zh_hant_rows_keeps_the_previous_snapshot(
    tmp_path: Path,
) -> None:
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (_record("声骸", "Echo", source_id="1"), _record("长离", "Changli", source_id="2")),
    )
    service = TermService(db_path)
    try:
        snapshot = service.snapshot()
        assert snapshot.zh_hant_exact_index == {}
        bundle = snapshot.lockable_snapshot()
        manual = build_lockable_snapshot(service.metadata(), service.entries())
        assert bundle.source_categories == manual.source_categories
        assert bundle.reference_candidates == manual.reference_candidates
        assert bundle.reference_only_sources == manual.reference_only_sources
        assert bundle.eligible_lockable == manual.eligible_lockable
        translator = SentenceTranslator(db_path)
        try:
            assert translator.lock_terms("声骸").locks[0][1:] == (
                "声骸",
                "Echo",
            )
        finally:
            translator.service.close()
    finally:
        service.close()


def test_database_without_localization_table_still_reads(tmp_path: Path) -> None:
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (_record("声骸", "Echo", source_id="1"),),
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TABLE term_localizations")
        conn.commit()
    service = TermService(db_path)
    try:
        snapshot = service.snapshot()
        assert snapshot.zh_hant_exact_index == {}
        assert dict(snapshot.lockable_snapshot().eligible_lockable)["声骸"] == (
            "声骸",
            "Echo",
        )
    finally:
        service.close()


def test_matcher_treats_only_named_sources_as_official_equivalents() -> None:
    lockable = (("熾霞", ("炽霞", "Chixia")),)
    plain = TermSpanMatcher.build(lockable, include_plural=False)
    assert plain.select_spans("DOT熾霞", "DOT熾霞", 0) == []
    gated = TermSpanMatcher.build(
        lockable,
        include_plural=False,
        official_equivalent_sources=frozenset({"熾霞"}),
    )
    assert [
        (span.source, span.official)
        for span in gated.select_spans("DOT熾霞", "DOT熾霞", 0)
    ] == [("熾霞", ("炽霞", "Chixia"))]


def test_zh_hant_surface_locks_between_latin_neighbours(tmp_path: Path) -> None:
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (
            _record("炽霞", "Chixia", hant="熾霞", category="resonator", source_id="1"),
            _record("维里奈", "Verina", hant="維里奈", category="resonator", source_id="2"),
        ),
    )
    translator = SentenceTranslator(db_path)
    try:
        for text, hant, pair in (
            ("DOT熾霞", "熾霞", ("炽霞", "Chixia")),
            ("熾霞DOT", "熾霞", ("炽霞", "Chixia")),
            ("DOT熾霞DOT", "熾霞", ("炽霞", "Chixia")),
            ("A維里奈", "維里奈", ("维里奈", "Verina")),
            ("維里奈A", "維里奈", ("维里奈", "Verina")),
        ):
            locked = translator.lock_terms(text)
            # The lock keeps the canonical simplified/English pair; the
            # traditional surface is only the matched text.
            assert [(zh, en) for _, zh, en in locked.locks] == [pair]
            assert locked.restore(locked.locked_text) == text.replace(hant, pair[1])
    finally:
        translator.service.close()


def test_longest_zh_hant_surface_wins_next_to_latin(tmp_path: Path) -> None:
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (
            _record("风蚀", "Aero Erosion", hant="風蝕", source_id="1"),
            _record("风蚀效应", "Aero Erosion Effect", hant="風蝕效應", source_id="2"),
        ),
    )
    translator = SentenceTranslator(db_path)
    try:
        # Before the official-equivalent gate the long surface was rejected by
        # the following Latin word and the matcher fell back to its prefix.
        locked = translator.lock_terms("風蝕效應DOT")
        assert [(zh, en) for _, zh, en in locked.locks] == [
            ("风蚀效应", "Aero Erosion Effect")
        ]
        assert locked.restore(locked.locked_text) == "Aero Erosion EffectDOT"
    finally:
        translator.service.close()


def test_ambiguous_zh_hant_surface_next_to_latin_stays_a_reference(
    tmp_path: Path,
) -> None:
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (
            _record("威严", "Dignity", hant="神威", source_id="20"),
            _record("神武", "Awe", hant="神威", source_id="21"),
        ),
    )
    translator = SentenceTranslator(db_path)
    try:
        # A multi-meaning traditional surface is still never hard-locked, and
        # the Latin neighbour no longer hides it from the model as a reference.
        locked = translator.lock_terms("DOT神威")
        assert locked.locks == ()
        assert locked.locked_text == "DOT神威"
        references = translator._lock_terms_with_references(
            "DOT神威", to_chinese=False
        ).references
        assert {(ref.zh, ref.en) for ref in references} == {
            ("威严", "Dignity"),
            ("神武", "Awe"),
        }
    finally:
        translator.service.close()


def test_non_official_alias_next_to_latin_still_rejects(tmp_path: Path) -> None:
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (_record("炽霞", "Chixia", category="resonator", source_id="1"),),
    )
    translator = SentenceTranslator(db_path)
    try:
        # The synthesized lowercase spelling is an ordinary alias, not an
        # official surface: a glued Latin letter still rejects it, exactly as
        # it did before the zh-Hant gate existed.
        assert [(zh, en) for _, zh, en in translator.lock_terms("chixia").locks] == [
            ("炽霞", "Chixia")
        ]
        assert translator.lock_terms("échixia").locks == ()
        assert translator.lock_terms("chixiaé").locks == ()
    finally:
        translator.service.close()


def test_zh_hant_gate_keeps_the_ordinary_lockable_landscape(
    tmp_path: Path,
) -> None:
    db_path = make_terms_db(tmp_path / "terms.db", ARTICLE_RECORDS)
    service = TermService(db_path)
    try:
        metadata = service.metadata()
        entries = service.entries()
        with_hant = service.snapshot().lockable_snapshot()
    finally:
        service.close()
    # A spelling that only differs in script costs no row and no pattern.
    without_hant = build_lockable_snapshot(metadata, entries)
    assert with_hant.eligible_lockable == without_hant.eligible_lockable
    assert with_hant.matcher.pattern_count == without_hant.matcher.pattern_count
