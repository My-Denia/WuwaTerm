"""Differential parity and regression tests for ``wuwaterm.fuzzy_index``."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from wuwaterm.constants import CATEGORY_ORDER
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.fuzzy_index import (
    FuzzyIndex,
    allow_pinyin_abbrev,
    allow_pinyin_partial,
    source_priority,
)
from wuwaterm.lookup import TermService
from wuwaterm.models import LookupCandidate, TermEntry, TermRecord
from wuwaterm.normalize import has_cjk, normalize_ascii, normalize_text


def _candidate_signature(
    candidates: list[LookupCandidate],
) -> list[tuple[str, str, str, str, float, str]]:
    return [
        (
            c.entry.zh,
            c.entry.en,
            c.entry.category,
            c.entry.source_id,
            c.score,
            c.reason,
        )
        for c in candidates
    ]


@dataclass(frozen=True)
class _OracleRow:
    """One dictionary row with the normalized forms an all-rows scorer needs."""

    entry: TermEntry
    zh_norm: str
    en_norm: str
    pinyin: str
    pinyin_abbrev: str
    zh_chars: frozenset[str]
    en_chars: frozenset[str]
    pinyin_chars: frozenset[str]
    zh_counter: Counter[str]
    en_counter: Counter[str]
    pinyin_counter: Counter[str]


@dataclass(frozen=True)
class _OracleQuery:
    """Per-query precomputations for the oracle's row scoring."""

    q_norm: str
    q_ascii: str
    allow_partial: bool
    allow_abbrev: bool
    q_norm_chars: frozenset[str]
    q_ascii_chars: frozenset[str]
    q_norm_counter: Counter[str]
    q_ascii_counter: Counter[str]
    # Best possible SequenceMatcher ratio given character multisets alone
    # (2 * sum(min-counts) / total length). A side whose upper bound cannot
    # reach the publish floor of 45.0 can never be the published max: either
    # another side reaches the floor (max unaffected) or none does (the row
    # is rejected as low-score either way).
    floor: float = 45.0


def _oracle_row(entry: TermEntry) -> _OracleRow:
    zh_norm = normalize_text(entry.zh)
    en_norm = normalize_text(entry.en)
    py = entry.pinyin if has_cjk(entry.zh) else ""
    ab = entry.pinyin_abbrev if py else ""
    return _OracleRow(
        entry=entry,
        zh_norm=zh_norm,
        en_norm=en_norm,
        pinyin=py,
        pinyin_abbrev=ab,
        zh_chars=frozenset(zh_norm),
        en_chars=frozenset(en_norm),
        pinyin_chars=frozenset(py),
        zh_counter=Counter(zh_norm),
        en_counter=Counter(en_norm),
        pinyin_counter=Counter(py),
    )


def _bounded_ratio(
    numerator_counter: Counter[str],
    denominator_counter: Counter[str],
    left_len: int,
    right_len: int,
) -> float:
    """Upper bound for 2*M/T over shared character multisets.

    SequenceMatcher's match count M can never exceed the sum of per-char
    minima, so this bounds ratio() without running it.
    """
    total = left_len + right_len
    if total == 0:
        return 0.0
    matched = sum(
        min(count, denominator_counter.get(char, 0))
        for char, count in numerator_counter.items()
    )
    return 2.0 * matched / total


def _oracle_score(row: _OracleRow, query: _OracleQuery) -> tuple[float, str]:
    py = row.pinyin
    q_norm = query.q_norm
    q_ascii = query.q_ascii
    if q_ascii and py:
        # normalize_ascii strips to [0-9A-Za-z] and casefolds, the same shape
        # pinyin columns are stored in, so raw comparison and character sets
        # are sound on this side.
        if py == q_ascii:
            return 100.0, "pinyin"
        if query.allow_partial and py.startswith(q_ascii):
            return max(80.0, 96.0 - (len(py) - len(q_ascii)) * 0.5), "pinyin-prefix"
        if query.allow_abbrev and row.pinyin_abbrev == q_ascii:
            return 92.0, "pinyin-abbrev"
        if query.allow_partial and q_ascii in py:
            return 86.0, "pinyin-substring"
    # A ratio is 0 when the sides share no characters, and cannot reach the
    # publish floor when the multiset upper bound says so; both gates skip
    # SequenceMatcher, which dominates the per-row cost.
    if not query.q_norm_chars & row.zh_chars or (
        _bounded_ratio(
            query.q_norm_counter,
            row.zh_counter,
            len(q_norm),
            len(row.zh_norm),
        )
        * 80.0
        < query.floor
    ):
        zh_ratio = 0.0
    else:
        zh_ratio = SequenceMatcher(None, q_norm, row.zh_norm).ratio() * 80.0
    if not query.q_norm_chars & row.en_chars or (
        _bounded_ratio(
            query.q_norm_counter,
            row.en_counter,
            len(q_norm),
            len(row.en_norm),
        )
        * 70.0
        < query.floor
    ):
        en_ratio = 0.0
    else:
        en_ratio = SequenceMatcher(None, q_norm, row.en_norm).ratio() * 70.0
    if not q_ascii or not query.q_ascii_chars & row.pinyin_chars:
        py_ratio = 0.0
    elif (
        _bounded_ratio(
            query.q_ascii_counter,
            row.pinyin_counter,
            len(q_ascii),
            len(py),
        )
        * 82.0
        < query.floor
    ):
        py_ratio = 0.0
    else:
        py_ratio = SequenceMatcher(None, q_ascii, py).ratio() * 82.0
    score = max(zh_ratio, en_ratio, py_ratio)
    if score < query.floor:
        return 0.0, "low-score"
    return score, "fuzzy"


def _oracle_rows(service: TermService) -> tuple[_OracleRow, ...]:
    """Normalize every snapshot entry once for repeated oracle calls."""
    return tuple(_oracle_row(entry) for entry in service.snapshot().entries)


def _full_scan(
    service: TermService,
    query: str,
    limit: int,
    rows: tuple[_OracleRow, ...] | None = None,
) -> list[LookupCandidate]:
    """Reference all-rows fuzzy scan that :class:`FuzzyIndex` must match.

    This is the pre-index scorer, kept as the parity oracle. Production resolves
    fuzzy queries through :meth:`FuzzyIndex.search` only, so an all-rows scorer
    is test machinery and lives here rather than on the runtime path. Pass
    ``rows`` from :func:`_oracle_rows` to reuse one prepared row set across a
    parity loop instead of rebuilding it per query.
    """
    if rows is None:
        rows = _oracle_rows(service)
    q_norm = normalize_text(query)
    q_ascii = normalize_ascii(query)
    oracle_query = _OracleQuery(
        q_norm=q_norm,
        q_ascii=q_ascii,
        allow_partial=allow_pinyin_partial(q_ascii),
        allow_abbrev=allow_pinyin_abbrev(q_ascii),
        q_norm_chars=frozenset(q_norm),
        q_ascii_chars=frozenset(q_ascii),
        q_norm_counter=Counter(q_norm),
        q_ascii_counter=Counter(q_ascii),
    )
    scored: list[LookupCandidate] = []
    for row in rows:
        score, reason = _oracle_score(row, oracle_query)
        if score <= 0:
            continue
        scored.append(LookupCandidate(entry=row.entry, score=score, reason=reason))
    scored.sort(
        key=lambda c: (
            -c.score,
            CATEGORY_ORDER.get(c.entry.category, 999),
            source_priority(c.entry),
            len(c.entry.zh),
            c.entry.en,
            c.entry.source_id,
        )
    )
    deduped: list[LookupCandidate] = []
    seen: set[tuple[str, str]] = set()
    for candidate in scored:
        key = (candidate.entry.zh, candidate.entry.en)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(candidate)
        if len(deduped) >= limit:
            break
    return deduped


def _build_rich_synthetic_db(db_path: Path) -> None:
    cjk_pool = "星海鸣潮声骸共鸣今汐守岸长离椿风雷冰火光暗裂隙残象律动核心"
    records: list[TermRecord] = [
        # Tie-breaking and category/source priority cases
        TermRecord("item", "Generic.json", "g1", "k1", "守岸人", "Shorekeeper"),
        TermRecord("resonator", "RoleInfo.json", "r1", "RoleInfo_1_Name", "守岸人", "Shorekeeper"),
        TermRecord("speaker", "Talk.json", "s1", "Talk_1", "守岸人", "Shorekeeper"),
        TermRecord(
            "core_term",
            "Core.json",
            "OccupationConfig_漂泊者_Name",
            "OccupationConfig_漂泊者_Name",
            "漂泊者",
            "Rover",
        ),
        TermRecord("resonator", "RoleInfo.json", "r2", "RoleInfo_2_Name", "漂泊者", "Rover"),
        # Duplicate (zh, en) with different pinyin-like / category rows
        TermRecord("term", "Term.json", "t1", "T1", "声骸", "Echo"),
        TermRecord("core_term", "Core.json", "Term850082_Title", "Term850082_Title", "声骸", "Echo"),
        TermRecord("echo", "Echo.json", "e1", "E1", "声骸技能", "Echo Skill"),
        TermRecord("skill", "Skill.json", "sk1", "Sk1", "共鸣技能", "Resonance Skill"),
        TermRecord("resonator", "RoleInfo.json", "1304", "RoleInfo_1304_Name", "今汐", "Jinhsi"),
        TermRecord("resonator", "RoleInfo.json", "1207", "RoleInfo_1207_Name", "椿", "Camellya"),
        # NFKC / punctuation / mixed-script terms
        TermRecord("item", "Item.json", "nfkc1", "N1", "ＡＢＣ核心", "ABC Core"),
        TermRecord("item", "Item.json", "nfkc2", "N2", "Café 咖啡", "Cafe Coffee"),
        TermRecord("item", "Item.json", "sym1", "S1", "α-原型", "Alpha Prototype"),
        # Long pinyin to exercise max(80.0, 96.0 - delta * 0.5) clamping
        TermRecord(
            "skill",
            "Skill.json",
            "longpy",
            "LongPy",
            "超长技能测试名称用于验证拼音前缀分值下限夹紧逻辑是否完全一致",
            "Ultra Long Pinyin Prefix Clamping Test Skill",
        ),
    ]

    # Add >300 entries to exceed both _OCC_BITSET_THRESHOLD (64) and _ZH_BITSET_THRESHOLD (128).
    categories = ("item", "skill", "term", "resonator", "echo", "location")
    for idx in range(320):
        cat = categories[idx % len(categories)]
        a = cjk_pool[idx % len(cjk_pool)]
        b = cjk_pool[(idx // len(cjk_pool)) % len(cjk_pool)]
        c = cjk_pool[(idx + 7) % len(cjk_pool)]
        zh = f"合成{a}{b}{c}{idx:03d}"
        en = f"Synth {cat.title()} Alpha{idx:03d}"
        records.append(
            TermRecord(
                category=cat,
                source_file="Synthetic.json",
                source_id=f"synth_{idx:03d}",
                text_key=f"Synth_{idx:03d}",
                zh=zh,
                en=en,
            )
        )

    with connect(db_path) as conn:
        initialize(conn)
        insert_records(conn, records)
        conn.commit()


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


def test_differential_parity_against_full_scan_on_rich_synthetic_db(tmp_path: Path):
    db_path = tmp_path / "rich.db"
    _build_rich_synthetic_db(db_path)

    service = TermService(db_path)
    try:
        queries = [
            "",
            "   ",
            "a",
            "s",
            "z",
            "声",
            "今",
            "今汐",
            "今汐声",
            "守岸",
            "守岸人人",
            "漂泊者",
            "声骸",
            "shenghai",
            "shenghaii",
            "shanghai",
            "sh",
            "sr",
            "sx",
            "sar",
            "jinhsi",
            "jinhsii",
            "jinxi",
            "shouanren",
            "shouanrenn",
            "chun",
            "echo",
            "Echo",
            "echoo",
            "Echo Skil",
            "Shorekeeper",
            "Shorekeper",
            "Resonance Skil",
            "Synth",
            "synth",
            "hecheng",
            "hecheng050",
            "hechengx",
            "chaochangjineng",
            "ＡＢＣ",
            "abc",
            "café",
            "cafe",
            "α-原型",
            "Alpha Prototyp",
            "---",
            "123",
            "050",
            "不存在的查询词",
            "xyz999notfound",
            "a" * 400,
            "合" * 400,
        ]

        oracle_rows = _oracle_rows(service)
        for limit in (0, 1, 3, 5, 25):
            for query in queries:
                indexed = service._fuzzy(query, limit)
                reference = _full_scan(service, query, limit, oracle_rows)
                assert _candidate_signature(indexed) == _candidate_signature(
                    reference
                ), f"Parity mismatch for query={query!r}, limit={limit}"
    finally:
        service.close()


def test_differential_parity_on_sample_db_and_warm_snapshot(sample_db: Path):
    service = TermService(sample_db)
    try:
        snap = service.snapshot().warm()
        assert snap.fuzzy_index is service.snapshot().fuzzy_index

        entries = service.entries()
        queries: list[str] = [
            "gongmingzhe",
            "shenghai",
            "shenghaii",
            "piaobozhe",
            "jinxi",
            "shouanren",
            "anke",
            "kakaluo",
            "chun",
            "今汐声",
            "共鸣",
            "Shorekeper",
            "Jinhsi",
            "Resonator",
            "巧手",
            "Freezing Frost",
            "Gorges",
        ]
        for entry in entries:
            if entry.zh:
                queries.append(entry.zh[: max(1, len(entry.zh) - 1)])
            if entry.en:
                queries.append(entry.en[: max(1, len(entry.en) - 1)])
            if entry.pinyin:
                queries.append(entry.pinyin[:-1] + "x")

        oracle_rows = _oracle_rows(service)
        for limit in (1, 5, 20):
            for query in queries:
                assert _candidate_signature(
                    service._fuzzy(query, limit)
                ) == _candidate_signature(
                    _full_scan(service, query, limit, oracle_rows)
                )
    finally:
        service.close()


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


def test_six_tuple_tie_preserves_snapshot_row_order_across_distinct_pairs(
    tmp_path: Path,
):
    """Exact 6-tuple ties across distinct (zh, en) pairs must break by row index."""
    db_path = tmp_path / "tie_distinct.db"
    with connect(db_path) as conn:
        initialize(conn)
        conn.executemany(
            """
            INSERT INTO terms(
              category, source_file, source_id, text_key, zh, en, zh_norm, en_norm,
              pinyin, pinyin_abbrev, priority
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "item",
                    "A.json",
                    "same_id",
                    "k1",
                    "00000000",
                    "abcdefgh",
                    "00000000",
                    "abcdefgh",
                    "p0",
                    "a0",
                    5,
                ),
                (
                    "item",
                    "B.json",
                    "same_id",
                    "k2",
                    "abcdefgx",
                    "abcdefgh",
                    "abcdefgx",
                    "abcdefgh",
                    "p1",
                    "a1",
                    5,
                ),
            ],
        )
        conn.commit()

    service = TermService(db_path)
    try:
        for limit in (1, 2):
            indexed = service._fuzzy("abcdefgh", limit)
            reference = _full_scan(service, "abcdefgh", limit)
            assert _candidate_signature(indexed) == _candidate_signature(reference)
            assert indexed[0].entry.zh == "00000000"
    finally:
        service.close()


def test_six_tuple_tie_preserves_snapshot_row_order_for_same_pair(tmp_path: Path):
    """Exact 6-tuple ties on the same (zh, en) pair must keep the smaller row index."""
    db_path = tmp_path / "tie_same.db"
    with connect(db_path) as conn:
        initialize(conn)
        conn.executemany(
            """
            INSERT INTO terms(
              category, source_file, source_id, text_key, zh, en, zh_norm, en_norm,
              pinyin, pinyin_abbrev, priority
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "item",
                    "A.json",
                    "s1",
                    "k1",
                    "xyzwvuts",
                    "Star Sea",
                    "xyzwvuts",
                    "starsea",
                    "zzzzzz",
                    "z",
                    5,
                ),
                (
                    "item",
                    "B.json",
                    "s1",
                    "k2",
                    "xyzwvuts",
                    "Star Sea",
                    "xyzwvuts",
                    "starsea",
                    "xyzwvuts" + "q" * 32,
                    "x",
                    5,
                ),
            ],
        )
        conn.commit()

    service = TermService(db_path)
    try:
        indexed = service._fuzzy("xyzwvuts", 5)
        reference = _full_scan(service, "xyzwvuts", 5)
        assert _candidate_signature(indexed) == _candidate_signature(reference)
        assert indexed[0].entry.source_file == "A.json"
        assert indexed[0].reason == "fuzzy"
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
            assert _candidate_signature(service._fuzzy(query, 5)) == _candidate_signature(
                _full_scan(service, query, 5)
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
    from wuwaterm.fuzzy_index import allow_pinyin_abbrev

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
            assert _candidate_signature(service._fuzzy(query, 5)) == _candidate_signature(
                _full_scan(service, query, 5)
            )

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
