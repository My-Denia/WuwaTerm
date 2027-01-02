"""Dictionary lookup contracts across snapshot updates and fuzzy ranking."""

from __future__ import annotations

import heapq
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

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


def test_dense_fuzzy_ties_do_not_rescan_growing_candidate_sets() -> None:
    # Distinct surfaces force 4,000 updates. Reverse order puts the best last.
    entries = [
        TermEntry(i, "item", "Item.json", str(i), "K", f"词{i:04}", "abcdefgh" + chr(0x4E00 + i), "", "")
        for i in reversed(range(4000))
    ]
    index = FuzzyIndex.build(entries)
    with patch("wuwaterm.fuzzy_index.heapq.nsmallest", wraps=heapq.nsmallest) as select:
        hits = index.search("abcdefgh", limit=5)
    assert [hit.entry.id for hit in hits] == [0, 1, 2, 3, 4]
    # Bound full selections independently of runner speed.
    assert select.call_count <= 1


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


def test_fuzzy_length_slice_and_dynamic_cutoff_tie_break():
    from wuwaterm.fuzzy_index import EN_WEIGHT, FUZZY_FLOOR, _length_bounds

    # At EN_WEIGHT=70 and floor=45, query len 9 allows lengths [5, 19] inclusive.
    lo, hi = _length_bounds(9, FUZZY_FLOOR / EN_WEIGHT)
    assert lo <= 5 and hi >= 19

    # Dynamic cutoff must keep tied kth_score entries with better static rank,
    # including across channels (ZH fuzzy vs EN fuzzy) and wing lengths.
    low_rank = TermEntry(1, "speaker", "Talk.json", "9", "K9", "abcdefgx", "zzzzzzzz", "", "")
    mid_rank = TermEntry(2, "item", "Item.json", "2", "K2", "11111111", "abcdefgh", "", "")
    high_rank = TermEntry(3, "resonator", "RoleInfo.json", "1", "K1", "22222222", "abcdefgh", "", "")
    # low_rank scores 7/8 * 80 = 70.0 via ZH; mid_rank & high_rank score 70.0 via EN.
    index = FuzzyIndex.build([low_rank, mid_rank, high_rank])
    hits = index.search("abcdefgh", limit=2)
    assert [(h.entry.id, h.score, h.reason) for h in hits] == [
        (3, 70.0, "fuzzy"),
        (2, 70.0, "fuzzy"),
    ]


def test_lookup_trusted_pinyin_matches_search_best_and_handles_competitors():
    exact_row = TermEntry(1, "core_term", "Core.json", "1", "K1", "声骸", "Echo", "shenghai", "sh")
    short_prefix = TermEntry(2, "item", "Item.json", "2", "K2", "守岸人", "Shorekeeper", "shouanren", "sar")
    # Prefix score for "shouan" (len 6) vs len 20 = 96 - 14*0.5 = 89.0 < abbrev 92.0.
    long_prefix = TermEntry(3, "item", "Item.json", "3", "K3", "守岸测试超长名", "LongPrefix", "shouan" + "ba" * 7, "sacs")
    abbrev_win = TermEntry(4, "resonator", "RoleInfo.json", "4", "K4", "手安", "AbbrevWin", "shouxian", "shouan")
    # Very long prefix (score 80.0) beaten by substring (86.0).
    very_long_prefix = TermEntry(5, "item", "Item.json", "5", "K5", "长离超长", "VeryLong", "changli" + "ma" * 20, "clcc")
    substring_win = TermEntry(6, "item", "Item.json", "6", "K6", "异相长离", "SubWin", "yixiangchangli", "yxcl")

    index = FuzzyIndex.build([exact_row, short_prefix, long_prefix, abbrev_win, very_long_prefix, substring_win])

    assert index.lookup_trusted_pinyin("shenghai") == LookupCandidate(exact_row, 100.0, "pinyin")
    # short_prefix scores 94.5 (> 92.0 abbrev) -> trusted prefix wins.
    assert index.lookup_trusted_pinyin("shouan") == LookupCandidate(short_prefix, 94.5, "pinyin-prefix")
    # Plain unmatched English word returns None immediately.
    assert index.lookup_trusted_pinyin("computer") is None

    # When abbrev (92.0) beats the best prefix (89.0), trusted pinyin returns None.
    index_abbrev_wins = FuzzyIndex.build([long_prefix, abbrev_win])
    assert index_abbrev_wins.search("shouan", limit=1)[0].reason == "pinyin-abbrev"
    assert index_abbrev_wins.lookup_trusted_pinyin("shouan") is None

    # When substring (86.0) beats a long-tail prefix (80.0), trusted pinyin returns None.
    index_sub_wins = FuzzyIndex.build([very_long_prefix, substring_win])
    assert index_sub_wins.search("changli", limit=1)[0].reason == "pinyin-substring"
    assert index_sub_wins.lookup_trusted_pinyin("changli") is None


def test_kth_heap_upgrades_evictions_and_substring_blob_edges():
    # Repeated substring inside a prefix must stay `pinyin-prefix` (not overridden
    # by `pinyin-substring`), and a substring-filled top-K (> PY_WEIGHT) must keep
    # better-ranked tied 86.0 substrings while pruning lower-scoring fuzzy rows.
    dup_prefix = TermEntry(1, "item", "A.json", "1", "K1", "守岸重复", "DupPrefix", "shouanshouan", "sazf")
    sub_low = TermEntry(2, "speaker", "Talk.json", "2", "K2", "异守岸一", "SubLow", "yishouanyi", "ysay")
    sub_high = TermEntry(3, "resonator", "RoleInfo.json", "3", "K3", "异守岸二", "SubHigh", "yishouaner", "ysae")
    fuzzy_only = TermEntry(4, "core_term", "Core.json", "4", "K4", "守岸模糊", "FuzzyOnly", "shxuan", "sam")
    idx = FuzzyIndex.build([dup_prefix, sub_low, sub_high, fuzzy_only])

    hits = idx.search("shouan", limit=2)
    assert [(h.entry.id, h.reason) for h in hits] == [(1, "pinyin-prefix"), (3, "pinyin-substring")]

    # Upgrading an existing (zh, en) pair at the heap minimum creates a stale heap
    # entry that must be discarded without corrupting kth_score or evicting winners.
    # For "abcdefgh" (len 8): py len=9 ("abcdefgxy") gives 14/17*82 = 67.53 before
    # en len=8 ("abcdefgh") upgrades the same pair to 70.0.
    pair_a_py = TermEntry(10, "item", "A.json", "10", "K10", "声骸甲", "abcdefgh", "abcdefgxy", "")
    pair_b = TermEntry(11, "item", "A.json", "11", "K11", "声骸乙", "zzzzzzzz", "abcdefghx", "")
    pair_c = TermEntry(12, "item", "A.json", "12", "K12", "声骸丙", "yyyyyyyy", "abcdefgxx", "")
    pair_d = TermEntry(13, "core_term", "Core.json", "13", "K13", "声骸丁", "abcdefgh", "", "")
    idx2 = FuzzyIndex.build([pair_a_py, pair_b, pair_c, pair_d])
    hits2 = idx2.search("abcdefgh", limit=3)
    assert [(h.entry.id, round(h.score, 2), h.reason) for h in hits2] == [
        (11, 77.18, "fuzzy"),
        (13, 70.0, "fuzzy"),
        (10, 70.0, "fuzzy"),
    ]


def test_best_first_pruning_preserves_exact_upper_bound_ties_across_buckets():
    # Query len 8: EN length 8 has exact upper bound 70.0; ZH length 10 has upper
    # bound 16/18 * 80 = 71.11; PY length 11 has upper bound 16/19 * 82 = 69.05.
    # A better-ranked EN row at exact 70.0 must beat a lower-ranked ZH row at 70.0.
    zh_tie = TermEntry(1, "speaker", "Talk.json", "1", "K1", "abcdefgx", "zzzzzzzz", "", "")
    en_tie = TermEntry(2, "core_term", "Core.json", "2", "K2", "11111111", "abcdefgh", "", "")
    py_near = TermEntry(3, "item", "Item.json", "3", "K3", "声骸名", "Other", "abcdefghxyz", "")
    idx = FuzzyIndex.build([zh_tie, en_tie, py_near])
    hits = idx.search("abcdefgh", limit=2)
    assert [(h.entry.id, round(h.score, 2)) for h in hits] == [(2, 70.0), (1, 70.0)]


def test_repeated_single_pair_upgrades_and_large_limit_ties():
    # 26 rows share one (zh, en) pair with strictly ascending prefix scores while
    # len(top_scores) < cap; the dict tracker stays bounded without heapq.heappush.
    entries = [
        TermEntry(
            i, "item", "Item.json", str(i), f"K{i}", "声骸", "Echo",
            "shouan" + chr(ord("a") + i) + "z" * (25 - i), "",
        )
        for i in range(26)
    ]
    idx = FuzzyIndex.build(entries)
    with patch("wuwaterm.fuzzy_index.heapq.heappush", side_effect=AssertionError("heappush unused")):
        hits = idx.search("shouan", limit=5)
    assert len(hits) == 1
    assert (hits[0].entry.id, hits[0].score, hits[0].reason) == (25, 95.5, "pinyin-prefix")

    # Large limits (> 32) keep bounded top-K pruning and preserve exact tie-break ranking.
    many = [
        TermEntry(i, "item", "Item.json", str(i), "K", f"词{i:03}", "abcdefgh" + chr(0x4E00 + i), "", "")
        for i in reversed(range(80))
    ]
    # Add low-scoring longer entries in a lower-UB bucket that must be pruned once cap=50 is full.
    low_bucket = [
        TermEntry(1000 + i, "item", "Item.json", str(1000 + i), "K", f"低{i:03}", "abcdefgh" + "z" * 4 + chr(0x4E00 + i), "", "")
        for i in range(10)
    ]
    from rapidfuzz import process

    large_idx = FuzzyIndex.build(many + low_bucket)
    with patch("wuwaterm.fuzzy_index.process.extract", wraps=process.extract) as extract_spy:
        large_hits = large_idx.search("abcdefgh", limit=50)
    assert [h.entry.id for h in large_hits] == list(range(50))
    # Every extract call uses bounded limit (cap + 1), never limit=None, and skips the lower-UB bucket.
    assert extract_spy.call_count == 1
    assert all(call.kwargs.get("limit") == 51 for call in extract_spy.call_args_list)


def test_prenormalized_term_entry_reuse_fallback_and_cjk_guard(sample_db: Path):
    plain = TermEntry(1, "core_term", "Core.json", "1", "K1", "「守岸人」", "Shore Keeper", "shouanren", "sar")
    prenorm = TermEntry(
        1, "core_term", "Core.json", "1", "K1", "「守岸人」", "Shore Keeper", "shouanren", "sar",
        zh_norm="「守岸人」", en_norm="shorekeeper",
    )
    assert prenorm == plain and hash(prenorm) == hash(plain) and repr(prenorm) == repr(plain)

    # Pre-normalized entries build FuzzyIndex without recomputing normalize_text.
    non_cjk_punct = TermEntry(
        2, "item", "Item.json", "2", "K2", "「All Eyes」", "All Eyes", "alleyes", "ae",
        zh_norm="「alleyes」", en_norm="alleyes",
    )
    ascii_stale = TermEntry(
        3, "speaker", "Talk.json", "3", "K3", "S.I.G.M.A.", "S.I.G.M.A.", "sigma", "sigma",
        zh_norm="s.i.g.m.a.", en_norm="s.i.g.m.a.",
    )
    with patch("wuwaterm.fuzzy_index.normalize_text", side_effect=AssertionError("unexpected normalize")):
        idx_fast = FuzzyIndex.build([prenorm, non_cjk_punct, ascii_stale])
    idx_fallback = FuzzyIndex.build([plain, replace(non_cjk_punct, zh_norm="", en_norm=""), replace(ascii_stale, zh_norm="", en_norm="")])
    for q in ("shouanren", "shouan", "alleyes", "sigma", "Shorekeper"):
        assert idx_fast.search(q, limit=5) == idx_fallback.search(q, limit=5)
    assert idx_fast.search("shouanren")[0].reason == "pinyin"
    assert all(not c.reason.startswith("pinyin") for c in idx_fast.search("alleyes"))
    assert all(not c.reason.startswith("pinyin") for c in idx_fast.search("sigma"))

    # Snapshot rows loaded from SQLite populate zh_norm/en_norm for both indexes.
    service = TermService(sample_db)
    try:
        snap = service.snapshot()
        assert snap.entries and all(e.zh_norm and e.en_norm for e in snap.entries)
        with (
            patch("wuwaterm.lookup.normalize_text", side_effect=AssertionError("unexpected normalize")),
            patch("wuwaterm.fuzzy_index.normalize_text", side_effect=AssertionError("unexpected normalize")),
        ):
            _ = snap.exact_index
            _ = snap.fuzzy_index
    finally:
        service.close()


def test_pinyin_substring_handles_embedded_nul_without_corruption():
    before_nul = TermEntry(1, "item", "A.json", "1", "K1", "守岸前", "BeforeNul", "xxshouan\0zz", "")
    after_nul = TermEntry(2, "resonator", "RoleInfo.json", "2", "K2", "守岸后", "AfterNul", "xx\0shouan", "")
    prefix_nul = TermEntry(3, "item", "A.json", "3", "K3", "守岸缀", "PrefixNul", "shouan\0zz", "")
    normal_sub = TermEntry(4, "item", "A.json", "4", "K4", "守岸常", "NormalSub", "yishouan", "")
    idx = FuzzyIndex.build([before_nul, after_nul, prefix_nul, normal_sub])

    hits = idx.search("shouan", limit=5)
    assert [(h.entry.id, h.score, h.reason) for h in hits] == [
        (3, 94.5, "pinyin-prefix"),
        (2, 86.0, "pinyin-substring"),
        (1, 86.0, "pinyin-substring"),
        (4, 86.0, "pinyin-substring"),
    ]
