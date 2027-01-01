from __future__ import annotations

from contextlib import closing

from tests.conftest import make_terms_db
from wuwaterm.db import connect, insert_records
from wuwaterm.lookup import TermService
from wuwaterm.models import TermRecord
from wuwaterm.normalize import normalize_text


GOLDEN_SEEDS = {
    "共鸣者": "Resonator",
    "声骸": "Echo",
    "漂泊者": "Rover",
    "今汐": "Jinhsi",
    "守岸人": "Shorekeeper",
    "安可": "Encore",
    "卡卡罗": "Calcharo",
    "椿": "Camellya",
}

PINYIN_SEEDS = {
    "gongmingzhe": "Resonator",
    "shenghai": "Echo",
    "piaobozhe": "Rover",
    "jinxi": "Jinhsi",
    "shouanren": "Shorekeeper",
    "anke": "Encore",
    "kakaluo": "Calcharo",
    "chun": "Camellya",
}


def test_exact_hit_returns_db_english_byte_for_byte(sample_db):
    service = TermService(sample_db)

    for zh, en in GOLDEN_SEEDS.items():
        assert service.term_text(zh) == en


def test_exact_hit_prefers_sorted_top_candidate_on_db_conflict(sample_db):
    with connect(sample_db) as conn:
        insert_records(
            conn,
            [
                TermRecord(
                    category="resonator",
                    source_file="BinData/role/roleinfo.json",
                    source_id="5103",
                    text_key="RoleInfo_5103_Name",
                    zh="守岸人",
                    en="The Shorekeeper",
                )
            ],
        )
        conn.commit()

    service = TermService(sample_db)

    assert service.term_text("守岸人") == "Shorekeeper"


def test_exact_lookup_does_not_truncate_high_priority_zh_candidate(sample_db):
    records = [
        TermRecord(
            category="resonator",
            source_file=f"A_Generic_{idx:02d}.json",
            source_id=str(idx),
            text_key=f"Generic_{idx:02d}_Name",
            zh="重复测试词",
            en=f"Generic {idx:02d}",
        )
        for idx in range(25)
    ]
    records.append(
        TermRecord(
            category="resonator",
            source_file="RoleInfo.json",
            source_id="9999",
            text_key="RoleInfo_9999_Name",
            zh="重复测试词",
            en="Priority Official",
        )
    )
    with connect(sample_db) as conn:
        insert_records(conn, records)
        conn.commit()

    result = TermService(sample_db).lookup("重复测试词", limit=5)

    assert result.exact is True
    assert result.best is not None
    assert result.best.entry.en == "Priority Official"
    assert result.best.entry.source_file == "RoleInfo.json"


def test_exact_lookup_does_not_truncate_high_priority_en_candidate(sample_db):
    records = [
        TermRecord(
            category="resonator",
            source_file=f"A_Generic_{idx:02d}.json",
            source_id=str(idx),
            text_key=f"Generic_{idx:02d}_Name",
            zh=f"普通候选{idx:02d}",
            en="Shared Exact Term",
        )
        for idx in range(25)
    ]
    records.append(
        TermRecord(
            category="resonator",
            source_file="RoleInfo.json",
            source_id="9999",
            text_key="RoleInfo_9999_Name",
            zh="高优先候选但是长度更长",
            en="Shared Exact Term",
        )
    )
    with connect(sample_db) as conn:
        insert_records(conn, records)
        conn.commit()

    result = TermService(sample_db).lookup("Shared Exact Term", limit=5)

    assert result.exact is True
    assert result.best is not None
    assert result.best.entry.zh == "高优先候选但是长度更长"
    assert result.best.entry.source_file == "RoleInfo.json"

def test_reverse_lookup_is_same_table_only(sample_db):
    service = TermService(sample_db)

    assert service.term_text("Echo") == "Echo"


def test_lookup_exact_does_not_use_fuzzy_path(monkeypatch, sample_db):
    service = TermService(sample_db)

    def fail_fuzzy(*_args, **_kwargs):
        raise AssertionError("lookup_exact must not call fuzzy lookup")

    monkeypatch.setattr(service, "_fuzzy", fail_fuzzy)

    hit = service.lookup_exact("声骸")
    assert hit.exact is True
    assert hit.best is not None
    assert hit.best.entry.en == "Echo"

    miss = service.lookup_exact("今汐说声骸很强")
    assert miss.exact is False
    assert miss.candidates == ()


def test_pinyin_fuzzy_returns_top_candidate(sample_db):
    service = TermService(sample_db)

    for query, expected in PINYIN_SEEDS.items():
        result = service.lookup(query)
        assert result.best is not None
        assert result.best.entry.en == expected
        assert result.best.reason == "pinyin"


def test_exact_index_orders_and_deduplicates_both_languages(tmp_path):
    db_path = tmp_path / "exact-index.db"
    records = [
        # One English surface across categories and Chinese lengths.
        TermRecord("resonator", "RoleInfo.json", "1304", "RoleInfo_1304_Name", "今汐", "Shared Hero"),
        TermRecord("resonator", "RoleInfo.json", "1205", "RoleInfo_1205_Name", "长离", "Shared Hero"),
        TermRecord("item", "Item.json", "long1", "Long1", "回响声骸测试词", "Shared Hero"),
        # NFKC, width, case and whitespace differences collapse to one surface.
        TermRecord("item", "Item.json", "nfkc1", "N1", "ＡＢＣ核心", "ABC Core"),
        TermRecord("item", "Item.json", "nfkc2", "N2", "abc 核心", "abc core"),
        # One (zh, en, category) pair on two source rows: the second is deduped.
        TermRecord("item", "Item.json", "dup1", "Dup1", "重复候选", "Duplicate Surface"),
        TermRecord("item", "Item.json", "dup2", "Dup2", "重复候选", "Duplicate Surface"),
        # A surface that is one row's zh_norm and another row's en_norm.
        TermRecord("core_term", "Core.json", "c1", "C1", "Echo", "回声"),
        TermRecord("item", "Item.json", "e1", "E1", "回声", "Echo"),
        TermRecord("speaker", "Talk.json", "s1", "S1", "伊尔萨", "Irsa"),
    ]
    make_terms_db(db_path, records=records)
    by_id = {row.source_id: row for row in records}
    cases = [
        (["Shared Hero"], ["1205", "1304", "long1"]),
        (["今汐"], ["1304"]), (["长离"], ["1205"]), (["回响声骸测试词"], ["long1"]),
        (["ＡＢＣ核心", " abc核心 ", "ABC Core", "abc core"], ["nfkc1", "nfkc2"]),
        (["重复候选", "Duplicate Surface"], ["dup1"]),
        (["ECHO", "回声"], ["c1", "e1"]),
        (["伊尔萨", "Irsa"], ["s1"]),
        (["不存在的查询词"], []),
    ]
    with closing(TermService(db_path)) as service:
        for surfaces, ids in cases:
            for surface in surfaces:
                result = service.lookup_exact(surface)
                assert result.exact is bool(ids), surface
                assert all(c.reason == "exact" for c in result.candidates), surface
                assert [c.entry.source_id for c in result.candidates] == ids, surface
                for candidate in result.candidates:
                    entry = candidate.entry
                    row = by_id[entry.source_id]
                    assert (entry.zh, entry.en, entry.category) == (row.zh, row.en, row.category)


def test_exact_index_follows_external_db_updates_and_pins_inflight_snapshot(tmp_path):
    """A committed external write must reload the index; a held snapshot must not."""
    db_path = tmp_path / "exact-index-reload.db"
    make_terms_db(db_path, records=[TermRecord("item", "Item.json", "ext1", "Ext1", "外部更新词", "External Term")])
    with closing(TermService(db_path)) as service:
        assert service.lookup_exact("外部更新词").best.entry.en == "External Term"
        inflight = service.snapshot()

        with connect(db_path) as writer:
            writer.execute(
                "UPDATE terms SET en = 'External Term Rev2', en_norm = ? "
                "WHERE zh = '外部更新词'",
                (normalize_text("External Term Rev2"),),
            )
            insert_records(
                writer,
                [
                    TermRecord(
                        "item", "Item.json", "ext2", "Ext2", "外部新增词", "External Added"
                    )
                ],
            )
            writer.commit()

        updated = service.lookup_exact("外部更新词")
        assert updated.exact is True and updated.best is not None
        assert updated.best.entry.en == "External Term Rev2"
        added = service.lookup_exact("外部新增词")
        assert added.exact is True and added.best is not None
        assert added.best.entry.en == "External Added"

        # The pre-write snapshot keeps its own revision, index included.
        assert service.snapshot() is not inflight
        assert inflight.exact_index["外部更新词"][0].en == "External Term"
        assert "外部新增词" not in inflight.exact_index



def test_lockable_snapshot_single_char_index_tracks_its_own_revision(tmp_path):
    db_path = tmp_path / "single-char-index.db"
    make_terms_db(db_path, records=[
        TermRecord("resonator", "RoleInfo.json", "1", "R1", "椿", "Camellya"),
        TermRecord("resonator", "RoleInfo.json", "2", "R2", "心", "Hsin"),
        TermRecord("item", "Item.json", "3", "I3", "声骸", "Echo"),
    ])
    original = (("椿", ("椿", "Camellya")), ("心", ("心", "Hsin")))
    with closing(TermService(db_path)) as service:
        inflight = service.snapshot()
        assert inflight.lockable_snapshot().eligible_lockable.single_char_sources == original
        with connect(db_path) as writer:
            insert_records(
                writer,
                [
                    TermRecord(
                        "resonator", "RoleInfo.json", "4", "R4", "守", "Shorekeeper"
                    )
                ],
            )
            writer.commit()

        updated = service.snapshot()
        assert updated is not inflight
        assert updated.lockable_snapshot().eligible_lockable.single_char_sources == (
            *original, ("守", ("守", "Shorekeeper")),
        )
        assert inflight.lockable_snapshot().eligible_lockable.single_char_sources == original
