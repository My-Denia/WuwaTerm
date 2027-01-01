"""Dictionary lookup contracts across snapshot updates and fuzzy ranking."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.fuzzy_index import FuzzyIndex, allow_pinyin_abbrev
from wuwaterm.lookup import TermService
from wuwaterm.models import LookupCandidate, TermEntry, TermRecord


def test_empty_dictionary_fuzzy_index_returns_empty(tmp_path: Path):
    db_path = tmp_path / "empty.db"
    with connect(db_path) as conn:
        initialize(conn)
        conn.commit()

    service = TermService(db_path)
    try:
        assert service.lookup("shenghai").candidates == ()
        assert service._fuzzy("今汐", 5) == []
        assert service._fuzzy("", 5) == []
        assert FuzzyIndex.build(()).search("echo", limit=5) == []
    finally:
        service.close()


def test_warm_snapshot_lookup_handles_typo_and_normalization(sample_db: Path):
    service = TermService(sample_db)
    try:
        index = service.snapshot().warm().fuzzy_index
        assert index is service.snapshot().fuzzy_index
        assert index.search(" 　") == []
        for query, reason in (
            ("守岸人", "exact"),
            ("Ｓｈｏｒｅ Keeper", "exact"),
            ("守岸仁", "fuzzy"),
            ("Shorekeper", "fuzzy"),
            ("SHǑU ÀN RÉN", "pinyin"),
            ("shouanrenn", "fuzzy"),
            ("shouan", "pinyin-prefix"),
            ("anren", "pinyin-substring"),
        ):
            result = service.lookup(query)
            assert result.exact == (reason == "exact"), query
            assert result.best is not None, query
            assert (result.best.entry.zh, result.best.reason) == ("守岸人", reason), query
    finally:
        service.close()


def test_fuzzy_floor_is_inclusive_and_script_filter_keeps_shared_characters():
    # Nine common characters across 28 total are exactly 45 points in English.
    edge = TermEntry(1, "item", "Item.json", "1", "A", "共鸣", "Resonator" + "x" * 10, "", "")
    lower = replace(edge, en=edge.en + "x")
    mixed = replace(edge, zh="ＡＢＣ核心", en="ΩΣ")
    punctuation = replace(edge, zh="…", en="Ellipsis")
    index = FuzzyIndex.build([lower, edge, mixed, punctuation])
    assert index.search("RESONATOR") == [LookupCandidate(edge, 45.0, "fuzzy")]
    assert index.search("abc") == [LookupCandidate(mixed, 60.0, "fuzzy")]
    assert index.search("Ａｂｃ核")[0].entry == mixed
    assert index.search("ωσ") == [LookupCandidate(mixed, 70.0, "fuzzy")]
    assert index.search("...") == [LookupCandidate(punctuation, 80.0, "fuzzy")]


def test_fuzzy_ranking_deduplicates_and_breaks_ties_before_limiting():
    item = TermEntry(1, "item", "A.json", "1", "A", "守岸人", "Shorekeeper", "", "")
    role = replace(item, category="resonator", source_file="RoleInfo.json", source_id="9")
    generic = replace(item, category="resonator")
    core = replace(item, category="core_term", zh="守岸者")
    occupation = replace(core, source_id="OccupationConfig_守岸者_Name")
    # Even a long run of tied rows must not crowd out a later preferred source.
    index = FuzzyIndex.build([item] * 100 + [generic, role, core, occupation])
    assert [hit.entry for hit in index.search("Shorekeper")] == [occupation, role]
    for limit in (0, 1):
        assert [hit.entry for hit in index.search("Shorekeper", limit=limit)] == [occupation]


def test_ties_preserve_snapshot_order_within_and_across_pairs():
    # The second row ties the first via Chinese (7/8 * 80) before English
    # gives both rows 70. Only the original snapshot position breaks the tie.
    first = TermEntry(1, "item", "A.json", "s", "k1", "00000000", "abcdefgh", "", "")
    second = replace(first, zh="abcdefgx")
    duplicate = replace(first, source_file="B.json", text_key="k2")
    index = FuzzyIndex.build([first, second, duplicate])
    assert index.search("abcdefgh") == [
        LookupCandidate(first, 70.0, "fuzzy"),
        LookupCandidate(second, 70.0, "fuzzy"),
    ]
    assert index.search("abcdefgh", limit=1)[0].entry == first


def test_pinyin_priority_and_long_prefix_floor():
    prefix = TermEntry(1, "item", "A.json", "1", "A", "声骸", "Echo", "shenghai" + "ma" * 20, "shenghai")
    substring = replace(prefix, zh="异相声骸", pinyin="yixiangshenghai")
    exact = replace(prefix, zh="声骸一", pinyin="shenghai")
    assert FuzzyIndex.build([prefix, substring, exact]).search("shenghai") == [
        LookupCandidate(exact, 100.0, "pinyin"),
        LookupCandidate(substring, 92.0, "pinyin-abbrev"),
        LookupCandidate(prefix, 80.0, "pinyin-prefix"),
    ]


def test_fuzzy_index_tracks_wal_updates_and_isolates_inflight_snapshot(
    sample_db: Path,
):
    with connect(sample_db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.commit()

    service = TermService(sample_db)
    try:
        inflight_snap = service.snapshot()
        before = inflight_snap.fuzzy_index.search("星辰回响", limit=5)
        assert all(c.entry.zh != "星辰回响" for c in before)

        with connect(sample_db) as writer:
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            insert_records(
                writer,
                [
                    TermRecord(
                        category="item",
                        source_file="wal.json",
                        source_id="wal_1",
                        text_key="Wal_1",
                        zh="星辰回响",
                        en="Astral Echo",
                    )
                ],
            )
            writer.commit()

            # Held snapshot remains isolated.
            still_absent = inflight_snap.fuzzy_index.search("星辰回响", limit=5)
            assert all(c.entry.zh != "星辰回响" for c in still_absent)

            # New lookup sees the WAL-committed row via a fresh snapshot.
            hit = service.lookup("xingchenhuixiang", limit=5)
            assert hit.best is not None
            assert hit.best.entry.zh == "星辰回响"
            assert hit.best.entry.en == "Astral Echo"
    finally:
        service.close()


def test_pinyin_index_blocks_english_hijacks_and_preserves_valid_pinyin(tmp_path: Path):
    from wuwaterm.build_pinyin import pinyin_abbrev_for, pinyin_for

    assert pinyin_for("SQL") == "" and pinyin_abbrev_for("SQL") == ""
    assert pinyin_for("「All Eyes On You」") == "" and pinyin_abbrev_for("「All Eyes On You」") == ""
    assert pinyin_for("那颗星梦见的春日(Game Ver.)") == "nakexingmengjiandechunri"

    db_path = tmp_path / "pinyin_guard.db"
    records = [
        TermRecord("resonator", "RoleInfo.json", "1304", "RoleInfo_1304_Name", "今汐", "Jinhsi"),
        TermRecord("resonator", "RoleInfo.json", "1205", "RoleInfo_1205_Name", "长离", "Changli"),
        TermRecord("core_term", "Core.json", "t1", "T1", "声骸", "Echo"),
        TermRecord("speaker", "Talk.json", "s1", "S1", "伊尔萨", "Irsa"),
        TermRecord("item", "Item.json", "i1", "I1", "夜色织成的梦", "A Dream Spun from Night"),
        TermRecord("item", "Item.json", "i2", "I2", "寒地星苔", "Frostwort"),
        TermRecord("item", "Item.json", "i3", "I3", "大堂中机器人", "Lobby Robot"),
        TermRecord("speaker", "Talk.json", "s2", "S2", "阴狠的男人", "Ruthless Man"),
        TermRecord("echo", "Echo.json", "e1", "E1", "车刃镰", "Carapace"),
        TermRecord("item", "Item.json", "i4", "I4", "N.A.N.A.", "N.A.N.A."),
        TermRecord("item", "Item.json", "i5", "I5", "那颗星梦见的春日(Game Ver.)", "Vernal Days (Game Ver.)"),
    ]
    with connect(db_path) as conn:
        initialize(conn)
        insert_records(conn, records)
        # Pre-built DB compatibility: stale pinyin on a pure-ASCII zh row must be ignored.
        conn.execute(
            "INSERT INTO terms(category, source_file, source_id, text_key, zh, en, zh_norm, en_norm, pinyin, pinyin_abbrev, priority) "
            "VALUES ('speaker', 'Legacy.json', 'leg1', 'Leg1', 'S.I.G.M.A.', 'S.I.G.M.A.', 's.i.g.m.a.', 's.i.g.m.a.', 'sigma', 'sigma', 8)"
        )
        conn.commit()
        nana_row = conn.execute("SELECT pinyin, pinyin_abbrev FROM terms WHERE zh = 'N.A.N.A.'").fetchone()
        assert (nana_row["pinyin"], nana_row["pinyin_abbrev"]) == ("", "")

    service = TermService(db_path)
    try:
        blocked = ("yes", "hand", "want", "data", "here", "game", "nana", "sigma")
        for query in blocked:
            res = service.lookup(query, limit=5)
            assert res.exact is False
            for cand in res.candidates:
                assert cand.reason not in ("pinyin", "pinyin-abbrev", "pinyin-prefix", "pinyin-substring"), (
                    f"{query!r} matched {cand}"
                )

        assert (service.lookup("jinxi").best.entry.zh, service.lookup("jinxi").best.reason) == ("今汐", "pinyin")
        assert (service.lookup("shenghai").best.entry.zh, service.lookup("shenghai").best.reason) == ("声骸", "pinyin")
        assert (service.lookup("shengha").best.entry.zh, service.lookup("shengha").best.reason) == ("声骸", "pinyin-prefix")
        for term, expected_zh in (("jinhsi", "今汐"), ("changli", "长离"), ("echo", "声骸")):
            res = service.lookup(term)
            assert res.exact is True and res.best is not None and res.best.entry.zh == expected_zh
    finally:
        service.close()


def test_pinyin_consonant_abbreviations_resolve_without_english_hijacks(tmp_path: Path):
    # Gate shape: a vowel-free query is an initials query, not an English word.
    # `npc`/`dmg`/`fps`/... are admitted by shape like `gmz`; they stay harmless
    # only because the 3.8 dictionary has no initials row for them (recorded on
    # the PR), which is a property of the data, not of this gate.
    for query in (
        "gmz", "dps", "sql", "npc", "dmg", "fps", "rng", "bgm", "dlc", "lvl", "str", "spd",
        "sh", "zh", "ch",
    ):
        assert allow_pinyin_abbrev(query), query
    for query in ("hp", "cd", "st", "lb", "gg", "cc", "by", "my", "why", "yes", "hand", "want"):
        assert not allow_pinyin_abbrev(query), query

    db_path = tmp_path / "pinyin_abbrev.db"
    records = [
        TermRecord("core_term", "Core.json", "LoadingTipsText_1005_Title", "LoadingTipsText_1005_Title", "共鸣者", "Resonator"),
        TermRecord("core_term", "Core.json", "Term850082_Title", "Term850082_Title", "声骸", "Echo"),
        # Consonant pairs an English query would actually type: "hp", "cd".
        TermRecord("speaker", "Talk.json", "hp1", "HP1", "豪翩", "Haopian"),
        TermRecord("speaker", "Talk.json", "cd1", "CD1", "策电", "Strategist"),
        # Known cost of the 3+ letter half of the rule, pinned on purpose: a
        # vowel-free three-letter tech abbreviation whose letters match a
        # three-character term still gets an initials answer. Refusing it would
        # also refuse `gmz`, so it ships as `exact: false` instead.
        TermRecord("core_term", "Core.json", "Term110806_Title", "Term110806_Title", "常世身", "Present Self"),
        # The production dictionary really carries `SQL`; the exact hit must win.
        TermRecord("core_term", "Core.json", "sql1", "SQL1", "SQL", "SQL"),
        TermRecord("speaker", "Talk.json", "s1", "S1", "伊尔萨", "Irsa"),
        TermRecord("item", "Item.json", "i1", "I1", "寒地星苔", "Frostwort"),
        TermRecord("speaker", "Talk.json", "s2", "S2", "阴狠的男人", "Ruthless Man"),
    ]
    with connect(db_path) as conn:
        initialize(conn)
        insert_records(conn, records)
        conn.commit()

    service = TermService(db_path)
    try:
        for query, expected_zh in (("gmz", "共鸣者"), ("GMZ", "共鸣者"), ("sh", "声骸"), ("SH", "声骸")):
            best = service.lookup(query, limit=5).best
            assert best is not None and best.entry.zh == expected_zh
            assert best.reason == "pinyin-abbrev", (query, best.reason)

        blocked = ("hp", "cd", "st", "lb", "by", "my", "why", "yes", "hand", "want")
        for query in blocked:
            res = service.lookup(query, limit=5)
            assert res.exact is False
            for cand in res.candidates:
                assert not cand.reason.startswith("pinyin"), f"{query!r} matched {cand}"

        # `sql` is not a blocked word: the dictionary's own exact term wins, so
        # assert the exact hit rather than a rejection the gate does not deliver.
        exact_sql = service.lookup("sql", limit=5)
        assert exact_sql.exact is True
        assert (exact_sql.best.entry.zh, exact_sql.best.reason) == ("SQL", "exact")
        assert all(not cand.reason.startswith("pinyin") for cand in exact_sql.candidates)

        # 已知代价: CSS lands on an initials row. Asserted rather than tolerated
        # silently, so a later "clean this up" change has to face it explicitly;
        # it is `exact: false` and the translation short-circuit refuses the
        # `pinyin-abbrev` reason outright (see the application test).
        known_collision = service.lookup("css", limit=5).best
        assert known_collision is not None
        assert (known_collision.entry.zh, known_collision.reason) == ("常世身", "pinyin-abbrev")
    finally:
        service.close()
