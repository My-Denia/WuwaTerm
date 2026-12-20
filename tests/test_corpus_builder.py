from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from wuwaterm.constants import DEFAULT_SOURCE_PROFILE_NAME, get_source_profile
from wuwaterm.data_source import SourceProvenance
from wuwaterm.knowledge_builder import KnowledgeBuildStats, build_knowledge_database
from wuwaterm.knowledge_db import KnowledgeBaseReader, initialize_knowledge_db

REV = "a" * 64

# One entity so the build has something to index, then the corpus cases.
ZH_ROWS: list[dict[str, Any]] = [
    {"Id": "ElementInfo_1_Name", "Content": "冷凝", "RedirectDbIndex": 0},
    {"Id": "Line_A", "Content": "确认操作"},
    {"Id": "Line_B", "Content": "确认操作"},
    {"Id": "Line_C", "Content": "确认操作"},
    {"Id": "Line_D", "Content": "<color=#ffd12f>大</color>\n测试文本"},
    {"Id": "Line_E", "Content": "仅中文"},
    {"Id": "Line_F", "Content": "   "},
    {"Id": "Line_G", "Content": "只在中文"},
    {"Id": "Line_H", "Content": "******", "RedirectDbIndex": 1},
    # Unusable records: empty, blank, missing and numeric keys; null and numeric text.
    {"Id": "", "Content": "空键"},
    {"Id": "  ", "Content": "空白键"},
    {"Id": None, "Content": "无键"},
    {"Id": 7, "Content": "数字键"},
    {"Id": "Line_N", "Content": None},
    {"Id": "Line_O", "Content": 5},
]
EN_ROWS: list[dict[str, Any]] = [
    {"Id": "ElementInfo_1_Name", "Content": "Glacio", "RedirectDbIndex": 0},
    {"Id": "Line_A", "Content": "Confirm"},
    {"Id": "Line_B", "Content": "Confirm"},
    {"Id": "Line_C", "Content": "OK"},
    {"Id": "Line_D", "Content": "<color=#ffd12f>Big</color>\nDnt/ TBA"},
    {"Id": "Line_E", "Content": ""},
    {"Id": "Line_F", "Content": "Blank zh"},
    {"Id": "Line_H", "Content": "*****", "RedirectDbIndex": 1},
    {"Id": "", "Content": "Empty key"},
    {"Id": "  ", "Content": "Blank key"},
    {"Id": None, "Content": "No key"},
    {"Id": 7, "Content": "Numeric key"},
    {"Id": "Line_N", "Content": "Null text"},
    {"Id": "Line_O", "Content": "Five"},
]


def _provenance() -> SourceProvenance:
    profile = get_source_profile(DEFAULT_SOURCE_PROFILE_NAME)
    assert profile.expected_game_version is not None
    assert profile.expected_resource_version is not None
    assert profile.expected_changelist is not None
    return SourceProvenance(
        profile=profile.name,
        repo_url=profile.repo_url,
        commit=profile.pinned_commit,
        game_version=profile.expected_game_version,
        resource_version=profile.expected_resource_version,
        changelist=profile.expected_changelist,
    )


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _build(
    tmp_path: Path,
    name: str,
    zh_rows: list[dict[str, Any]] = ZH_ROWS,
    en_rows: list[dict[str, Any]] = EN_ROWS,
    *,
    first_half: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None,
    include_corpus: bool = True,
) -> tuple[Path, KnowledgeBuildStats]:
    root = tmp_path / f"{name}_data"
    _write_json(
        root / "BinData" / "element_info" / "elementinfo.json",
        [{"Id": 1, "Name": "ElementInfo_1_Name"}],
    )
    _write_json(root / "Textmaps" / "zh-Hans" / "multi_text" / "MultiText.json", zh_rows)
    _write_json(root / "Textmaps" / "en" / "multi_text" / "MultiText.json", en_rows)
    if first_half is not None:
        for lang, rows in zip(("zh-Hans", "en"), first_half):
            _write_json(root / "Textmaps" / lang / "multi_text_1sthalf" / "MultiText.json", rows)
    db_path = tmp_path / f"{name}.db"
    stats = build_knowledge_database(
        root,
        db_path,
        terms_db_revision=REV,
        source_provenance=_provenance(),
        include_parallel_corpus=include_corpus,
    )
    return db_path, stats


def _metadata(db_path: Path) -> dict[str, str]:
    with closing(sqlite3.connect(db_path)) as conn:
        return dict(conn.execute("SELECT key, value FROM kb_metadata").fetchall())


def test_corpus_keeps_every_nonblank_pair_verbatim(tmp_path: Path) -> None:
    db_path, stats = _build(tmp_path, "keep")

    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT id, text_key, zh, en FROM parallel_text ORDER BY id"
        ).fetchall()
    # Same text under two keys and one Chinese line with two translations all
    # stay; markup and developer-style text are not cleaned or filtered; a
    # missing, empty or blank side, a redirect placeholder, an unusable key and
    # a non-string text never enter.
    assert rows == [
        (1, "ElementInfo_1_Name", "冷凝", "Glacio"),
        (2, "Line_A", "确认操作", "Confirm"),
        (3, "Line_B", "确认操作", "Confirm"),
        (4, "Line_C", "确认操作", "OK"),
        (
            5,
            "Line_D",
            "<color=#ffd12f>大</color>\n测试文本",
            "<color=#ffd12f>Big</color>\nDnt/ TBA",
        ),
    ]
    assert stats.parallel_rows == 5
    assert stats.parallel_source_files == 2
    # Line_H redirects to a table this data directory does not carry.
    assert stats.parallel_redirects_excluded == 1
    assert json.loads(_metadata(db_path)["parallel_sources"]) == [
        "Textmaps/zh-Hans/multi_text/MultiText.json",
        "Textmaps/en/multi_text/MultiText.json",
    ]


def test_redirected_keys_resolve_only_from_their_own_table(tmp_path: Path) -> None:
    placeholder = "******"
    zh_main = [
        {"Id": "ElementInfo_1_Name", "Content": "冷凝"},
        {"Id": "Line_H", "Content": placeholder, "RedirectDbIndex": 1},
        {"Id": "Line_I", "Content": placeholder, "RedirectDbIndex": 1},
        {"Id": "Line_J", "Content": placeholder, "RedirectDbIndex": 1},
        {"Id": "Line_K", "Content": placeholder, "RedirectDbIndex": 7},
        {"Id": "Line_L", "Content": placeholder, "RedirectDbIndex": 1},
    ]
    en_main = [
        {"Id": "ElementInfo_1_Name", "Content": "Glacio"},
        {"Id": "Line_H", "Content": placeholder, "RedirectDbIndex": 1},
        {"Id": "Line_I", "Content": placeholder, "RedirectDbIndex": 1},
        {"Id": "Line_J", "Content": placeholder, "RedirectDbIndex": 1},
        {"Id": "Line_K", "Content": placeholder, "RedirectDbIndex": 7},
        {"Id": "Line_L", "Content": placeholder, "RedirectDbIndex": 1},
    ]
    zh_half = [
        {"Id": "Line_H", "Content": "这是真实台词"},
        {"Id": "Line_I", "Content": placeholder},
        {"Id": "Line_K", "Content": "未知索引的文本"},
        {"Id": "Line_L", "Content": "只有中文有真文"},
    ]
    en_half = [
        {"Id": "Line_H", "Content": "This is the real line"},
        {"Id": "Line_I", "Content": "Real text"},
        {"Id": "Line_K", "Content": "Text under an unknown index"},
    ]
    db_path, stats = _build(
        tmp_path, "redirect", zh_main, en_main, first_half=(zh_half, en_half)
    )

    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute("SELECT text_key, zh, en FROM parallel_text ORDER BY id").fetchall()
    # I has a mask-only Chinese text, J is missing from both tables, K names an
    # index no table is known for, and L has no English text: none are guessed.
    assert rows == [
        ("ElementInfo_1_Name", "冷凝", "Glacio"),
        ("Line_H", "这是真实台词", "This is the real line"),
    ]
    assert stats.parallel_redirects_excluded == 4
    assert stats.parallel_source_files == 4
    assert json.loads(_metadata(db_path)["parallel_sources"])[2:] == [
        "Textmaps/zh-Hans/multi_text_1sthalf/MultiText.json",
        "Textmaps/en/multi_text_1sthalf/MultiText.json",
    ]


def test_index_rowids_match_ids_and_revision_tracks_content(tmp_path: Path) -> None:
    db_path, _ = _build(tmp_path, "base")

    with closing(sqlite3.connect(db_path)) as conn:
        english = conn.execute(
            "SELECT rowid FROM parallel_fts WHERE parallel_fts MATCH '\"confirm\"' "
            "ORDER BY rowid"
        ).fetchall()
        chinese = conn.execute(
            "SELECT rowid FROM parallel_fts WHERE parallel_fts MATCH '\"确认操\"' "
            "ORDER BY rowid"
        ).fetchall()
        ids = dict(conn.execute("SELECT text_key, id FROM parallel_text").fetchall())
    assert english == [(ids["Line_A"],), (ids["Line_B"],)]
    assert chinese == [(ids["Line_A"],), (ids["Line_B"],), (ids["Line_C"],)]

    same_db, _ = _build(tmp_path, "same")
    changed_en = [dict(row) for row in EN_ROWS]
    changed_en[3]["Content"] = "Okay"
    changed_db, _ = _build(tmp_path, "changed", en_rows=changed_en)
    base_revision = _metadata(db_path)["parallel_revision"]
    assert _metadata(same_db)["parallel_revision"] == base_revision
    assert _metadata(changed_db)["parallel_revision"] != base_revision


def test_default_build_omits_the_corpus_and_still_serves(tmp_path: Path) -> None:
    db_path, stats = _build(tmp_path, "lean", include_corpus=False)

    with closing(sqlite3.connect(db_path)) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        marker = dict(
            conn.execute("SELECT key, value FROM kb_metadata").fetchall()
        ).get("parallel_corpus")
    assert "parallel_text" not in tables and "dialogue_occurrence" not in tables
    assert marker == "absent"
    assert stats.parallel_rows == 0 and stats.dialogue_occurrences == 0

    with KnowledgeBaseReader(db_path, expected_terms_db_revision=REV) as reader:
        assert reader.has_parallel_corpus is False
        assert reader.parallel_examples("请确认操作。", to_chinese=False) == ()


def test_reader_serves_corpus_and_degrades_without_tables(tmp_path: Path) -> None:
    db_path, _ = _build(
        tmp_path, "serve",
        zh_rows=[*ZH_ROWS, {"Id": "Line_I", "Content": "请确认操作。"}],
        en_rows=[*EN_ROWS, {"Id": "Line_I", "Content": "Please confirm."}],
    )

    with KnowledgeBaseReader(db_path, expected_terms_db_revision=REV) as reader:
        assert reader.parallel_examples("冷凝", to_chinese=False) == ()
        examples = reader.parallel_examples("请确认操作。", to_chinese=False, limit=1)
    assert [(item.zh, item.en) for item in examples] == [("请确认操作。", "Please confirm.")]

    # An artifact built before the corpus existed has neither table nor marker.
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("DROP TABLE dialogue_occurrence")
        conn.execute("DROP TABLE parallel_fts")
        conn.execute("DROP TABLE parallel_text")
        conn.execute("DELETE FROM kb_metadata WHERE key = 'parallel_corpus'")
        conn.execute("DELETE FROM kb_metadata WHERE key = 'parallel_revision'")
        conn.commit()
    with KnowledgeBaseReader(db_path, expected_terms_db_revision=REV) as reader:
        assert reader.parallel_examples("请确认操作。", to_chinese=False) == ()


def test_schema_rejects_null_and_blank_rows() -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        initialize_knowledge_db(conn)
        for row in (
            ("", "中", "en"),
            (" ", "中", "en"),
            (None, "中", "en"),
            ("k", " ", "en"),
            ("k", None, "en"),
            ("k", "中", ""),
            ("k", "中", None),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO parallel_text(text_key, zh, en) VALUES (?, ?, ?)", row
                )


def test_flow_changes_revision_and_ranks_existing_pairs(tmp_path: Path) -> None:
    pairs = [
        ("alternate", "快进来吧。", "Step inside."),
        ("before", "下雨了。", "It's raining."),
        ("line", "快进来吧。", "Come inside."),
    ]
    zh = ZH_ROWS + [{"Id": key, "Content": text} for key, text, _ in pairs]
    en = EN_ROWS + [{"Id": key, "Content": text} for key, _, text in pairs]
    revisions = []
    for name in ("line", "alternate"):
        items = [
            {"Type": "Talk", "Id": 9, "TidTalk": "before"},
            {"Type": "Talk", "Id": 0, "TidTalk": name, "WhoId": 7},
        ]
        actions = [{"Name": "ShowTalk", "Params": {"TalkItems": items}}]
        _write_json(
            tmp_path / f"{name}_data/BinData/flowState/flowstate.json",
            [{"StateKey": "scene", "Actions": json.dumps(actions)}],
        )
        path, stats = _build(tmp_path, name, zh, en)
        assert stats.dialogue_occurrences == 2
        revisions.append(_metadata(path)["parallel_revision"])
        with KnowledgeBaseReader(path, expected_terms_db_revision=REV) as reader:
            hits = reader.parallel_examples(
                "快进来吧。", to_chinese=False, before_source="下雨了。", limit=1
            )
            assert hits[0].text_key == name
    assert revisions[0] != revisions[1]
