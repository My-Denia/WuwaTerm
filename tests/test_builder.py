from __future__ import annotations

import asyncio
import json
import subprocess
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from tests._product_test_helpers import pin_readme
from wuwaterm.constants import SOURCE_PROFILES, get_source_profile
from wuwaterm.data_source import DataSourceError, SourceProvenance
from wuwaterm.builder import (
    ARIKATSU_BIN_SPECS,
    BuildError,
    build_database,
    build_database_atomic,
    iter_records,
    measure_free_text_exclusions,
    measure_free_text_zh_exclusions,
    source_profile_for_data_dir,
)
from wuwaterm.db import SCHEMA_VERSION, category_counts, connect, create_database
from wuwaterm.english_plural import number_variants, plural_forms, plural_suffix_candidates
from wuwaterm.lookup import TermService, lowercase_english_pairs
from wuwaterm.models import TermRecord


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


def _init_git_checkout(root: Path, profile_name: str, monkeypatch: pytest.MonkeyPatch):
    _git("init", "-b", "main", cwd=root)
    _git("add", ".", cwd=root)
    _git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "fixture", cwd=root)
    commit = _git("rev-parse", "HEAD", cwd=root)
    profile = replace(SOURCE_PROFILES[profile_name], pinned_commit=commit)
    monkeypatch.setitem(SOURCE_PROFILES, profile_name, profile)
    _git("remote", "add", "origin", profile.repo_url, cwd=root)
    return root, profile


@pytest.fixture()
def legacy_checkout(monkeypatch, sample_data_dir):
    return _init_git_checkout(sample_data_dir, "dimbreath_legacy", monkeypatch)


def test_builder_extracts_required_categories(sample_db):
    with connect(sample_db) as conn:
        counts = category_counts(conn)

    for category in (
        "core_term",
        "resonator",
        "weapon",
        "echo",
        "item",
        "skill",
        "sonata_effect",
        "location",
    ):
        assert counts[category] > 0


def test_builder_uses_multitext_symbol_keys(sample_db):
    with connect(sample_db) as conn:
        row = conn.execute(
            "SELECT zh, en FROM terms WHERE text_key = 'RoleInfo_1304_Name'"
        ).fetchone()

    assert row["zh"] == "今汐"
    assert row["en"] == "Jinhsi"


def test_builder_selects_legacy_profile_from_configdb_layout(sample_data_dir):
    profile = source_profile_for_data_dir(sample_data_dir)

    assert profile.name == "dimbreath_legacy"


def test_build_database_accepts_measured_legacy_source(legacy_checkout, tmp_path):
    sample_data_dir, profile = legacy_checkout
    db_path = tmp_path / "profiled.db"
    build_database(sample_data_dir, db_path, profile_name="dimbreath_legacy")

    with connect(db_path) as conn:
        metadata = dict(conn.execute("SELECT key, value FROM metadata").fetchall())

    assert metadata["source_profile"] == "dimbreath_legacy"
    assert metadata["wutheringdata_commit"] == profile.pinned_commit
    assert metadata["schema_version"] == SCHEMA_VERSION
    assert metadata["source_commit"] == metadata["wutheringdata_commit"]
    assert metadata["source_game_version"] == "unavailable"


def test_build_database_rejects_non_git_legacy_source(sample_data_dir, tmp_path):
    with pytest.raises(DataSourceError, match="not a Git checkout"):
        build_database(
            sample_data_dir,
            tmp_path / "profiled.db",
            profile_name="dimbreath_legacy",
        )


def test_build_database_atomic_replaces_target_after_success(legacy_checkout, tmp_path):
    sample_data_dir, _profile = legacy_checkout
    db_path = tmp_path / "terms.db"
    db_path.write_text("old database", encoding="utf-8")

    count = build_database_atomic(
        sample_data_dir, db_path, profile_name="dimbreath_legacy"
    )

    assert count > 0
    with connect(db_path) as conn:
        counts = category_counts(conn)
    assert counts["resonator"] > 0
    assert not list(tmp_path.glob(".terms.db.*.tmp"))


def test_build_database_atomic_failure_keeps_existing_db(
    monkeypatch, legacy_checkout, tmp_path
):
    sample_data_dir, _profile = legacy_checkout
    db_path = tmp_path / "terms.db"
    db_path.write_text("old database", encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise BuildError("boom")

    monkeypatch.setattr("wuwaterm.builder.iter_records", boom)

    with pytest.raises(BuildError):
        build_database_atomic(sample_data_dir, db_path, profile_name="dimbreath_legacy")

    assert db_path.read_text(encoding="utf-8") == "old database"
    assert not list(tmp_path.glob(".terms.db.*.tmp"))


# Free-text lock exclusions. Synthetic names and corpus lines only.
def _make_terms_db(
    tmp_path: Path, name: str, records: list[TermRecord], *, profile_name: str = "dimbreath_legacy"
) -> Path:
    profile = get_source_profile(profile_name)
    db_path = tmp_path / name
    create_database(
        db_path,
        records,
        source_profile=profile,
        source_provenance=SourceProvenance(
            profile=profile.name,
            repo_url=profile.repo_url,
            commit=profile.pinned_commit,
            game_version="fixture-unavailable",
            resource_version="fixture-unavailable",
            changelist="fixture-unavailable",
        ),
    )
    return db_path


def _records_only_db(tmp_path: Path) -> Path:
    return _make_terms_db(
        tmp_path,
        "exclusions.db",
        [
            TermRecord("speaker", "fixture", "1", "1", "雷恩", "Wren"),
            TermRecord("speaker", "fixture", "2", "2", "布鲁克", "Brook"),
            TermRecord("location", "fixture", "3", "3", "布鲁克谷", "Brook Vale"),
            TermRecord("resonator", "fixture", "4", "4", "维米拉", "Velmira"),
        ],
    )


def _exclusion_corpus() -> tuple[dict[str, str], dict[str, str]]:
    en: dict[str, str] = {}
    zh: dict[str, str] = {}
    for index in range(12):
        # Wren is an ordinary word in its official lines: never 雷恩 in zh.
        en[f"wren_{index}"] = f"Wren is raining, line {index}."
        zh[f"wren_{index}"] = f"在下雨，第{index}行。"
        # Velmira is a name: the parallel line always carries 维米拉.
        en[f"velmira_{index}"] = f"Velmira waves, line {index}."
        zh[f"velmira_{index}"] = f"维米拉挥手，第{index}行。"
        # Only the longer Brook Vale span is selected in these unaligned
        # lines; were the inner Brook counted, it would reach 15 unaligned.
        en[f"vale_{index}"] = f"Brook Vale is quiet, line {index}."
        zh[f"vale_{index}"] = f"第{index}行，很安静。"
        # Case variants are not measured, and lines without zh are skipped.
        en[f"lower_{index}"] = f"velmira and wren, line {index}."
        zh[f"lower_{index}"] = f"第{index}行。"
        en[f"no_zh_{index}"] = f"Wren has no zh line {index}."
    for index in range(3):
        en[f"brook_{index}"] = f"Brook runs, line {index}."
        zh[f"brook_{index}"] = f"溪流在流，第{index}行。"
    en["mixed"] = "Wren 说话了。"
    zh["mixed"] = "有人说话了。"
    return en, zh


def test_measure_free_text_exclusions_counts_exact_selected_spans(tmp_path):
    db_path = _records_only_db(tmp_path)
    en, zh = _exclusion_corpus()

    value = measure_free_text_exclusions(db_path, en, zh)

    assert value == (
        '{"max_aligned_ratio":[1,5],"min_occurrences":10,'
        '"surfaces":[["Brook Vale",12,0],["Wren",13,0]],"version":1}'
    )
    assert measure_free_text_exclusions(db_path, dict(reversed(en.items())), zh) == value


class _CountingMap(dict[str, str]):
    """A corpus map that counts how many lines the scan actually consumed."""

    def __init__(self, values: dict[str, str]) -> None:
        super().__init__(values)
        self.yielded = 0

    def items(self):
        for item in super().items():
            self.yielded += 1
            yield item


@pytest.mark.parametrize(
    "measure", [measure_free_text_exclusions, measure_free_text_zh_exclusions]
)
def test_free_text_exclusion_scan_aborts_mid_scan(tmp_path: Path, measure):
    db_path = _records_only_db(tmp_path)
    en = _CountingMap({f"line_{index}": "Wren" for index in range(1000)})
    zh = _CountingMap({f"line_{index}": "雷恩" for index in range(1000)})

    def check_cancelled() -> None:
        if en.yielded + zh.yielded > 0:
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        measure(db_path, en, zh, check_cancelled=check_cancelled)
    # The stop landed after some lines were consumed, not at either edge of
    # the scan; the exact count stays a batch-size detail.
    assert 0 < en.yielded + zh.yielded < 1000


def test_create_database_alone_writes_no_exclusions(tmp_path):
    db_path = _records_only_db(tmp_path)
    with connect(db_path) as conn:
        keys = {row[0] for row in conn.execute("SELECT key FROM metadata")}
    assert "free_text_lock_exclusions" not in keys


def _zh_records_only_db(tmp_path: Path) -> Path:
    return _make_terms_db(
        tmp_path,
        "zh_exclusions.db",
        [
            TermRecord("speaker", "fixture", "1", "1", "雷恩", "Wren"),
            TermRecord("speaker", "fixture", "2", "2", "布鲁克", "Brook"),
            TermRecord("location", "fixture", "3", "3", "布鲁克谷", "Brook Vale"),
            TermRecord("resonator", "fixture", "4", "4", "维米拉", "Velmira"),
            TermRecord("speaker", "fixture", "5", "5", "角先生", '"Jue"'),
            TermRecord("speaker", "fixture", "6", "6", "布鲁克", "Brook the Guard"),
            TermRecord("speaker", "fixture", "7", "7", "小小", "Teensy"),
            TermRecord("speaker", "fixture", "8", "8", "岸鹭", "「Heron」"),
        ],
    )


def _zh_exclusion_corpus() -> tuple[dict[str, str], dict[str, str]]:
    zh: dict[str, str] = {}
    en: dict[str, str] = {}
    for index in range(12):
        # 雷恩 is an ordinary word in its official lines: never Wren in en.
        zh[f"wren_{index}"] = f"雷恩在下雨，第{index}行。"
        en[f"wren_{index}"] = f"It is raining, line {index}."
        # 维米拉 is a name: the parallel line carries it in another case.
        zh[f"velmira_{index}"] = f"维米拉挥手，第{index}行。"
        en[f"velmira_{index}"] = f"VELMIRA waves, line {index}."
        # 角先生's official English is quote-wrapped; the parallel line is
        # bare and lower-case, aligned only via casefold + quote-strip.
        zh[f"jue_{index}"] = f"角先生说话，第{index}行。"
        en[f"jue_{index}"] = f"mr jue spoke, line {index}."
        # The owner of 布鲁克 is Brook, but these parallel lines render the
        # other record carrying that surface; any record's English aligns.
        zh[f"brook_{index}"] = f"布鲁克挥手，第{index}行。"
        en[f"brook_{index}"] = f"Brook the Guard waves, line {index}."
        # Only the longer 布鲁克谷 span is selected in these unaligned
        # lines; were the inner 布鲁克 counted, it would reach 24.
        zh[f"vale_{index}"] = f"布鲁克谷很安静，第{index}行。"
        en[f"vale_{index}"] = f"Quiet valley, line {index}."
        # 岸鹭's official English is wrapped in corner brackets; without
        # stripping the closing 」 the bare parallel line never aligns and
        # the surface would be wrongly excluded.
        zh[f"heron_{index}"] = f"岸鹭飞过，第{index}行。"
        en[f"heron_{index}"] = f"heron flew by, line {index}."
    for index in range(4):
        # Below the occurrence floor even with zero alignment.
        zh[f"teensy_{index}"] = f"小小很生气，第{index}行。"
        en[f"teensy_{index}"] = f"Someone is angry, line {index}."
    # Lines without a parallel en are skipped.
    for index in range(5):
        zh[f"no_en_{index}"] = f"雷恩没有英文，第{index}行。"
    # Only the CJK span counts in a mixed line.
    zh["mixed"] = "雷恩 Wren 说话了。"
    en["mixed"] = "Someone spoke."
    return zh, en


def test_measure_free_text_zh_exclusions_counts_exact_selected_spans(tmp_path):
    db_path = _zh_records_only_db(tmp_path)
    zh, en = _zh_exclusion_corpus()

    value = measure_free_text_zh_exclusions(db_path, zh, en)

    assert value == (
        '{"max_aligned_ratio":[1,5],"min_occurrences":10,'
        '"surfaces":[["布鲁克谷",12,0],["雷恩",13,0]],"version":1}'
    )
    assert measure_free_text_zh_exclusions(db_path, dict(reversed(zh.items())), en) == value


def test_measure_free_text_zh_exclusions_keeps_high_alignment_surfaces(tmp_path):
    db_path = _zh_records_only_db(tmp_path)
    zh, en = _zh_exclusion_corpus()

    surfaces = {
        row[0]
        for row in json.loads(measure_free_text_zh_exclusions(db_path, zh, en))["surfaces"]
    }

    # Casefolding aligns VELMIRA; quote-strip + casefold aligns bare jue;
    # any record's English aligns 布鲁克; corner-bracket strip (both sides)
    # aligns bare heron; 小小 stays under the floor.
    assert surfaces == {"雷恩", "布鲁克谷"}
    assert surfaces.isdisjoint({"维米拉", "角先生", "布鲁克", "小小", "岸鹭"})


def test_create_database_alone_writes_no_zh_exclusions(tmp_path):
    db_path = _zh_records_only_db(tmp_path)
    with connect(db_path) as conn:
        keys = {row[0] for row in conn.execute("SELECT key FROM metadata")}
    assert "free_text_lock_exclusions_zh" not in keys


def test_build_database_records_exclusions_deterministically(
    legacy_checkout, tmp_path
):
    sample_data_dir, _profile = legacy_checkout
    first, second = tmp_path / "first.db", tmp_path / "second.db"
    build_database(sample_data_dir, first, profile_name="dimbreath_legacy")
    build_database(sample_data_dir, second, profile_name="dimbreath_legacy")

    def exclusion(path: Path, key: str) -> str:
        with connect(path) as conn:
            return conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()[0]

    for key in ("free_text_lock_exclusions", "free_text_lock_exclusions_zh"):
        assert json.loads(exclusion(first, key)) == {
            "version": 1, "min_occurrences": 10, "max_aligned_ratio": [1, 5], "surfaces": [],
        }
        assert exclusion(first, key) == exclusion(second, key)

    with connect(first) as conn:
        keys = [k for (k,) in conn.execute("SELECT key FROM metadata ORDER BY rowid") if k.startswith("free_text_lock_exclusions")]
    assert keys == ["free_text_lock_exclusions", "free_text_lock_exclusions_zh"]


def test_measure_free_text_exclusions_stays_on_raw_surfaces(tmp_path: Path):
    db_path = _make_terms_db(
        tmp_path, "raw-surface-exclusions.db",
        [TermRecord("term", "fixture", "1", "1", "回声（稀有）", "Echo（Rare）")],
    )
    en = {f"line_{index}": "Echo(Rare) appears here." for index in range(12)}
    zh = {f"line_{index}": "这里没有对应内容。" for index in range(12)}

    assert json.loads(measure_free_text_exclusions(db_path, en, zh))["surfaces"] == []


def test_english_plural_number_variants_bidirectional_and_guards():
    for surface, expected in (
        ("Waveworn Phenomena", ("Waveworn Phenomenon",)),
        ("Waveworn Phenomenon", ("Waveworn Phenomena",)),
        ("WAVEWORN PHENOMENA", ("WAVEWORN PHENOMENON",)),
        ("Main Quests", ("Main Quest",)),
        ("Main Quest", ("Main Quests",)),
        ("Companion Stories", ("Companion Story",)),
        ("Companion Story", ("Companion Stories",)),
        ("Bosses", ("Boss",)),
        ("Boss", ("Bosses",)),
        ("Solaris", ()),
        ("Genesis", ()),
        ("Status", ()),
    ):
        assert number_variants(surface) == expected
    for regular_on in ("Weapon", "Beacon", "Dragon", "Subphenomenon"):
        assert number_variants(regular_on) == (f"{regular_on}s",)
    assert plural_forms("Waveworn Phenomena") == ("Waveworn Phenomenas",)
    assert plural_suffix_candidates("Solaris", ("索拉里斯", "Solaris")) == ()


def test_number_variants_never_invents_a_short_ordinary_word():
    for surface, expected in (("Prizes", ("Prize",)), ("Shoes", ("Shoe",)), ("Toes", ("Toe",)), ("Lies", ("Lie",)), ("Ties", ("Tie",)), ("Stories", ("Story",))):
        assert number_variants(surface) == expected
    for invariant in ("Chaos", "Kronos", "Atlas", "Elias", "Nas", "Lens", "News", "Series", "Species", "TDs"):
        assert number_variants(invariant) == ()


def test_measure_free_text_zh_exclusions_aligns_singular_and_plural_variants(tmp_path: Path):
    db_path = _make_terms_db(
        tmp_path,
        "plural-zh-exclusions.db",
        [
            TermRecord("core_term", "fixture", "1", "1", "海蚀", "Waveworn Phenomena"),
            TermRecord("core_term", "fixture", "2", "2", "潮汐任务", "Main Quests"),
            TermRecord("core_term", "fixture", "3", "3", "伴星任务", "Companion Stories"),
            TermRecord("core_term", "fixture", "4", "4", "索拉里斯", "Solaris"),
        ],
    )
    zh = {}
    en = {}
    for index in range(12):
        zh[f"p_{index}"] = f"海蚀异象出现，第{index}行。"
        en[f"p_{index}"] = f"A Waveworn Phenomenon appeared, line {index}."
        zh[f"q_{index}"] = f"完成潮汐任务与伴星任务，第{index}行。"
        en[f"q_{index}"] = f"Complete the Main Quest and Companion Story, line {index}."
        # "Solari" is not a singular variant of "Solaris", so these stay unaligned.
        zh[f"s_{index}"] = f"索拉里斯记录，第{index}行。"
        en[f"s_{index}"] = f"Solari log entry, line {index}."

    excluded = json.loads(measure_free_text_zh_exclusions(db_path, zh, en))["surfaces"]
    assert excluded == [["索拉里斯", 12, 0]]


def test_build_lists_pairs_official_sentences_write_in_lowercase(tmp_path, monkeypatch):
    def lines(count: int, zh: str, en: str) -> list[tuple[str, str]]:
        return [(zh.format(n), en.format(n)) for n in range(count)]

    names = {
        1: ("士兵", "Soldier"),
        2: ("黑海岸", "Black Shores"),
        3: ("画外音", "Narrator"),
        4: ("人群", "Crowd"),
        5: ("雕像", "Statue"),
    }
    prose = [
        # One capitalized use in eleven is noise.
        *lines(10, "他看见士兵，第{}次。", "Then he saw a soldier, time {}."),
        ("那个士兵走了。", "Then the Soldier left."),
        *lines(12, "他回到黑海岸，第{}次。", "He went back to the Black Shores, time {}."),
        # Nine uses are too few to tell a word from a rarely quoted name.
        *lines(9, "画外音响起，第{}次。", "Then a narrator spoke, time {}."),
        # The start of a sentence capitalizes every word, so those do not count.
        *lines(10, "他看着人群，第{}次。", "He watched the crowd, time {}."),
        *lines(12, "他停下。人群散了，第{}次。", "He stopped. Crowd gone, time {}."),
        # One objective repeated under many keys is one piece of evidence.
        *[("调查雕像吧", "Investigate the statue")] * 12,
    ]
    texts = {f"Speaker_{n}_Name": pair for n, pair in names.items()}
    texts |= {f"Line_{n}": pair for n, pair in enumerate(prose)}
    root = _write_speaker_json(_write_arikatsu(tmp_path / "arikatsu", texts, {}), list(names))
    (root / "README.md").write_bytes(pin_readme())
    _init_git_checkout(root, "arikatsu", monkeypatch)
    db_path = tmp_path / "terms.db"
    build_database(root, db_path, profile_name="arikatsu")

    with connect(db_path) as conn:
        assert {row["zh"] for row in conn.execute("SELECT zh FROM terms")} >= {
            zh for zh, _en in names.values()
        }
    with closing(TermService(db_path)) as service:
        assert lowercase_english_pairs(service.metadata()) == {
            ("士兵", "Soldier"),
            ("人群", "Crowd"),
        }


def _write_speaker_json(root: Path, ids: list[int]) -> Path:
    path = root / "BinData" / "speaker" / "speaker.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([{"Id": item_id} for item_id in ids]), encoding="utf-8")
    return root


def _write_arikatsu(
    root: Path,
    texts: dict[str, tuple[str, str]],
    table_rows: dict[str, list[dict[str, object]]],
) -> Path:
    """Write a synthetic Arikatsu checkout; every spec table not given is empty."""
    for lang, idx in (("zh-Hans", 0), ("en", 1)):
        path = root / "Textmaps" / lang / "multi_text" / "MultiText.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps([{"Id": k, "Content": v[idx]} for k, v in texts.items()]),
            encoding="utf-8",
        )
    for spec in ARIKATSU_BIN_SPECS:
        cfg = root / "BinData" / spec.config_file
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(
            json.dumps(table_rows.get(spec.config_file, [])), encoding="utf-8"
        )
    return root


def test_arikatsu_imports_the_version_title_family(tmp_path: Path):
    # MY-18: the TextMap carries the whole Advertising_VersionTitle_<n> family,
    # not just the curated title. Each member is imported by its key shape with
    # its own source key, and a curated member keeps its one existing row.
    # Synthetic titles: the pinned data's real ones belong to release
    # announcements, which this repository does not copy into its tests.
    titles = {
        "Advertising_VersionTitle_33": ("测试标题甲", "Test Title Alpha"),
        "Advertising_VersionTitle_34": ("测试标题乙", "Test Title Beta"),
        # This member is curated, so it is already in CORE_TERM_KEYS.
        "Advertising_VersionTitle_37": ("测试标题丙", "Test Title Gamma"),
        # A made-up future member checks that import follows the key shape.
        "Advertising_VersionTitle_100": ("测试标题丁", "Test Title Delta"),
    }
    ordinary = {
        key: ("普通界面文本", "Ordinary UI text")
        for key in (
            "Advertising_VersionTitle_",
            "Advertising_VersionTitle_next",
            "Advertising_VersionTitle_34_Subtitle",
            "Other_Advertising_VersionTitle_34",
            "Advertising_VersionDesc_34",
        )
    }
    root = _write_arikatsu(tmp_path / "arikatsu", {**titles, **ordinary}, {})
    multitext = "Textmaps/multi_text/MultiText.json"

    records = iter_records(root, "arikatsu")

    imported = sorted(
        (r.source_id, r.text_key, r.zh, r.en)
        for r in records
        if r.source_file == multitext
        and r.text_key.startswith("Advertising_VersionTitle_")
    )
    assert imported == [
        (key, key, titles[key][0], titles[key][1]) for key in sorted(titles)
    ]
    assert sum(r.text_key == "Advertising_VersionTitle_37" for r in records) == 1
    assert not [r for r in records if r.text_key in ordinary]


def test_arikatsu_system_bindata_tables_skip_default_rows(tmp_path: Path):
    root = tmp_path / "arikatsu"
    texts = {
        "t_def_theme": ("默认主题", "Default Theme"),
        "t_moon_theme": ("朝月清辉", "Light of Waking Moon"),
        "t_def_charm": ("默认摆件", "Default Decor"),
        "t_mica_charm": ("云母小铃", "Mica Chime"),
        "t_def_bg": ("默认背景", "Default Background"),
        "t_def_bubble": ("默认气泡", "Default Bubble"),
        "t_pangu_bubble": ("盘古终端", "Pangu Terminal"),
        "t_quest_all": ("任务", "Quests"),
        "t_quest_test": ("存在异常", "Test Task. Main"),
        "t_quest_main": ("潮汐任务", "Main Quests"),
        "t_skill_norm": ("常态攻击", "Normal Attack"),
        "t_gacha_res": ("角色活动唤取", "Featured Resonator Convene"),
        # Ordinary English words a removed cosmetic table would have imported.
        "t_sonic": ("索尼克", "Sonic"),
        "t_shadow": ("夏特", "Shadow"),
    }
    table_rows = {
        "PhoneMsg/chattheme.json": [
            {"Id": 80891001, "SortId": 0, "ItemAccess": [], "BgDescription": "", "Name": "t_def_theme"},
            {"Id": 80891002, "SortId": 1, "ItemAccess": [914601], "BgDescription": "d", "Name": "t_moon_theme"},
        ],
        "PhoneMsg/chatcharm.json": [
            {"Id": 80890001, "SortId": 0, "ItemAccess": [], "BgDescription": "", "Name": "t_def_charm"},
            {"Id": 80890002, "SortId": 1, "ItemAccess": [914602], "BgDescription": "d", "Name": "t_mica_charm"},
        ],
        "PhoneMsg/chatbg.json": [
            {"Id": 80820001, "SortId": 1, "ItemAccess": [], "BgDescription": "", "Name": "t_def_bg"},
        ],
        "PhoneMsg/chatdialog.json": [
            {"Id": 80810001, "SortId": 1, "ItemAccess": [], "BgDescription": "", "Name": "t_def_bubble"},
            {"Id": 80810002, "SortId": 2, "ItemAccess": [], "BgDescription": "", "Name": "t_pangu_bubble"},
        ],
        "questtype/questmaintype.json": [
            {"Id": 0, "MainTypeName": "t_quest_all"},
            {"Id": 100, "MainTypeName": "t_quest_test"},
            {"Id": 1, "MainTypeName": "t_quest_main"},
        ],
        "skill/skilltype.json": [{"Id": 1, "TypeName": "t_skill_norm"}],
        "gacha/gachaviewtypeinfo.json": [{"Type": 2, "TypeText": "t_gacha_res"}],
    }
    _write_arikatsu(root, texts, table_rows)
    # A cosmetic table may still exist in the checkout; no spec reads it, which
    # is how one table import cannot drag an unrelated everyday word in.
    for config_file, row in (
        ("MotorDIY/motorsticker.json", {"Id": 89103070, "Title": "t_sonic"}),
        ("Ornament/ornament.json", {"Id": 80871006, "Name": "t_shadow"}),
    ):
        cfg = root / "BinData" / config_file
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps([row]), encoding="utf-8")

    records = iter_records(root, "arikatsu")
    bin_pairs = {
        (r.zh, r.en, r.category)
        for r in records
        if r.source_file.startswith("BinData/")
    }
    assert bin_pairs == {
        ("朝月清辉", "Light of Waking Moon", "item"),
        ("云母小铃", "Mica Chime", "item"),
        ("盘古终端", "Pangu Terminal", "item"),
        ("潮汐任务", "Main Quests", "core_term"),
        ("常态攻击", "Normal Attack", "core_term"),
        ("角色活动唤取", "Featured Resonator Convene", "core_term"),
    }
    # The ordinary words those cosmetic tables also carry never enter.
    assert {r.en for r in records} & {"Sonic", "Shadow"} == set()


def _tier_rows(first_id: int, key: str) -> list[dict[str, object]]:
    return [{"Id": first_id + tier, "Name": f"{key}_{tier}"} for tier in range(4)]


def _tier_texts(key: str, zh: str, en: str, *, en_premium: str | None = None):
    names = [("初级", "Basic"), ("中级", "Medium"), ("高级", "Advanced"), ("特级", "Premium")]
    texts = {
        f"{key}_{tier}": (f"{zh_prefix}{zh}", f"{en_prefix} {en}")
        for tier, (zh_prefix, en_prefix) in enumerate(names)
    }
    if en_premium is not None:
        texts[f"{key}_3"] = (f"特级{zh}", f"Premium {en_premium}")
    return texts


@pytest.fixture()
def names_checkout(tmp_path: Path) -> Path:
    # Upstream names on synthetic keys and ids; "Revival Mist" is synthetic.
    texts = {
        "Area_2103_Title": ("泊金港", "Gold's Landing"),
        "Area_41037_Title": ("拉贝尔学部", "Rabelle College"),
        "Area_41039_Title": ("学院公寓", "Academy Dormitory"),
        "Area_41040_Title": ("生活中枢", "Living Commons"),
        "Area_41043_Title": ("教学楼", "Academia Hall"),
        "Term900001_Title": ("核心", "Core"),
        "Term900002_Title": ("营养块", "Nutrient Block"),
        "Term900003_Title": ("复苏吸雾", "Revival Mist"),
        "Speaker_1513_Name": ("调音师", "Tuner"),
        **_tier_texts("core", "能源核心", "Energy Core"),
        **_tier_texts("bag", "能量袋", "Energy Bag"),
        # Only three tiers ship: no base row.
        **{
            key: value
            for key, value in _tier_texts("potion", "共鸣促剂", "Resonance Potion").items()
            if not key.endswith("_3")
        },
        # Same Chinese base, a different English suffix on one tier: no base row.
        **_tier_texts("tube", "密音筒", "Sealed Tube", en_premium="Sealed Canister"),
        # The base pair is already an official record: kept once.
        **_tier_texts("block", "营养块", "Nutrient Block"),
        # A base surface another record pairs with a different counterpart
        # (the speaker 调音师 / Tuner, 复苏吸雾 / Revival Mist): no base row.
        **_tier_texts("tuner", "调谐器", "Tuner"),
        **_tier_texts("inhaler", "复苏吸雾", "Revival Inhaler"),
    }
    table_rows = {
        "area/area.json": [{"AreaId": 2103, "Title": "Area_2103_Title"}],
        "item/iteminfo.json": [
            # Two Basic rows: the derived id is the smallest one.
            {"Id": 43020009, "Name": "core_0"},
            *_tier_rows(43020001, "core"),
            *_tier_rows(42100022, "bag"),
            *_tier_rows(43010001, "potion")[:3],
            *_tier_rows(36000001, "tube"),
            *_tier_rows(42100017, "block"),
            *_tier_rows(36000011, "tuner"),
            *_tier_rows(42100013, "inhaler"),
        ],
    }
    root = _write_arikatsu(tmp_path / "arikatsu", texts, table_rows)
    return _write_speaker_json(root, [1513])


@pytest.fixture()
def names_db(names_checkout: Path, tmp_path: Path) -> Path:
    """A terms DB built from names_checkout."""
    return _make_terms_db(
        tmp_path, "names.db", iter_records(names_checkout, "arikatsu"), profile_name="arikatsu",
    )


@pytest.fixture()
def names_lock(names_db: Path):
    """Lock or reference a sentence against a DB built from names_checkout."""
    from wuwaterm.sentence import SentenceTranslator

    translator = SentenceTranslator(names_db)

    def lock(text: str, *, to_chinese: bool):
        return translator._lock_terms_with_references(
            translator.prepare_text(text),
            to_chinese=to_chinese,
            allow_plural_inflection=to_chinese,
            allow_nfkc_spelling=True,
        )

    return lock


def test_arikatsu_imports_area_titles_no_area_row_references(names_checkout: Path):
    records = iter_records(names_checkout, "arikatsu")
    area_records = sorted(
        (r.category, r.source_file, r.source_id, r.zh, r.en)
        for r in records
        if r.text_key.startswith("Area_")
    )
    multitext = "Textmaps/multi_text/MultiText.json"
    assert area_records == [
        ("location", "BinData/area/area.json", "2103", "泊金港", "Gold's Landing"),
        ("location", multitext, "Area_41037_Title", "拉贝尔学部", "Rabelle College"),
        ("location", multitext, "Area_41039_Title", "学院公寓", "Academy Dormitory"),
        ("location", multitext, "Area_41040_Title", "生活中枢", "Living Commons"),
        ("location", multitext, "Area_41043_Title", "教学楼", "Academia Hall"),
    ]


def test_arikatsu_derives_base_row_only_for_complete_tier_families(
    names_checkout: Path,
):
    records = iter_records(names_checkout, "arikatsu")
    # MY-18: one surface naming different things no longer kills a complete
    # family. 调谐器 / Tuner sits beside the speaker 调音师 / Tuner, and 复苏吸雾 /
    # Revival Inhaler beside the core term 复苏吸雾 / Revival Mist; a repeated
    # identical pair is still dropped.
    assert [r for r in records if r.source_id.startswith("tier-base:")] == [
        TermRecord("item", "BinData/item/iteminfo.json", f"tier-base:{sid}", f"tier-base:{sid}", zh, en)
        for sid, zh, en in (
            ("42100013", "复苏吸雾", "Revival Inhaler"),
            ("43020001", "能源核心", "Energy Core"),
            ("42100022", "能量袋", "Energy Bag"),
            ("36000011", "调谐器", "Tuner"),
        )
    ]
    assert [(r.category, r.source_id) for r in records if r.zh == "营养块"] == [
        ("core_term", "Term900002_Title")
    ]


def test_tier_base_row_owns_its_span_in_both_directions(names_lock):
    # MY-18: "Energy Cores" is one material, not "Energy" plus 核心 / Core,
    # and the lowercase ordinary phrase stays prose.
    plural = names_lock("Farm Energy Cores.", to_chinese=True)
    # G4: the official en->zh pair is a soft reference, so the source stays.
    assert plural.locks == ()
    assert [(ref.zh, ref.en) for ref in plural.references] == [("能源核心", "Energy Core")]
    assert plural.locked_text == "Farm Energy Cores."

    ordinary = names_lock("The energy core of a star.", to_chinese=True)
    assert (ordinary.locks, ordinary.references) == ((), ())
    assert ordinary.locked_text == "The energy core of a star."

    # Isolated Chinese prose without an official game term in the paragraph
    # suppresses the derived common-noun reference while still owning its span
    # so inner 核心 is not extracted on its own.
    isolated_zh = names_lock("今天去刷能源核心。", to_chinese=False)
    assert isolated_zh.locks == ()
    assert isolated_zh.references == ()

    # Inside a paragraph with an official game term (泊金港), the derived base
    # reaches the model as a contextual reference.
    with_context_zh = names_lock("今天去泊金港刷能源核心。", to_chinese=False)
    assert with_context_zh.locks == ()
    assert [ref.as_tuple() for ref in with_context_zh.references] == [
        ("泊金港", "泊金港", "Gold's Landing", "location"),
        ("能源核心", "能源核心", "Energy Core", "item"),
    ]


def test_tuner_collision_keeps_both_meanings_as_contextual_references(names_lock):
    # MY-18: the same English surface names a speaker and an item, so both
    # pairs reach the model as alternatives and neither becomes a hard
    # replacement. A tier name still locks.
    tuners = (
        ("Tuner", "调音师", "Tuner", "speaker"),
        ("Tuner", "调谐器", "Tuner", "item"),
    )
    speaker = names_lock("Tuner: Hold that note.", to_chinese=True)
    assert speaker.locks == ()
    assert tuple(ref.as_tuple() for ref in speaker.references) == tuners

    item = names_lock("Use a Basic Tuner first, then the Tuner.", to_chinese=True)
    # G4: even the tier base is a soft reference now.
    assert item.locks == ()
    assert set(tuners) <= {ref.as_tuple() for ref in item.references}
    assert ("初级调谐器", "Basic Tuner") in {
        (ref.zh, ref.en) for ref in item.references
    }

    # Lowercase prose is not the surface at all: the ordinary word stays as
    # written and gains no reference.
    ordinary = names_lock("Bring a guitar tuner.", to_chinese=True)
    assert ordinary.locks == ()
    assert ordinary.references == ()
    assert ordinary.locked_text == "Bring a guitar tuner."


def test_orphan_area_title_on_an_ordinary_word_is_only_a_reference(names_lock):
    # MY-18: 教学楼 is the Area title of Academia Hall and the everyday word
    # for a school building. In an isolated ordinary paragraph with no official
    # game term it emits no reference; inside a paragraph with an official game
    # term it reaches zh->en as a reference, never a lock. en->zh locks only
    # the capitalized name.
    school = names_lock("我们学校的教学楼很旧。", to_chinese=False)
    assert school.locks == ()
    assert school.references == ()

    in_game = names_lock("泊金港旁边的教学楼很旧。", to_chinese=False)
    assert in_game.locks == ()
    assert tuple(ref.as_tuple() for ref in in_game.references) == (
        ("泊金港", "泊金港", "Gold's Landing", "location"),
        ("教学楼", "教学楼", "Academia Hall", "location"),
    )

    name = names_lock("Meet me at Academia Hall.", to_chinese=True)
    assert name.locks == ()
    assert [(ref.zh, ref.en) for ref in name.references] == [("教学楼", "Academia Hall")]

    ordinary = names_lock("Our old academia hall has no lift.", to_chinese=True)
    assert (ordinary.locks, ordinary.references) == ((), ())


# Ordinary sentences whose everyday word is also a surface only the derived
# name rows (orphan area titles, four-tier item bases) carry.
DERIVED_NAME_PROSE = (
    "我们学校的教学楼很旧。",
    "她住在学院公寓三楼。",
    "背包里有一个能量袋。",
    "这里是社区的生活中枢。",
)


def _without_model(monkeypatch) -> None:
    for name in (
        "WUWATERM_OPENAI_BASE_URL",
        "OPENAI_BASE_URL",
        "WUWATERM_OPENAI_API_KEY",
        "OPENAI_API_KEY",
        "WUWATERM_OPENAI_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)


def test_derived_name_rows_never_rewrite_chinese_text_without_a_model(
    monkeypatch, names_db
):
    # MY-18: with no model there is nobody to weigh a reference, so a surface
    # only a derived name row carries is left as written instead of being
    # substituted with the name it may not mean.
    from wuwaterm.sentence import SentenceTranslator

    _without_model(monkeypatch)
    translator = SentenceTranslator(names_db)
    for sentence in DERIVED_NAME_PROSE:
        assert asyncio.run(translator.translate_async(sentence)) == sentence
    # The material still owns its span, so 核心 inside it is not locked alone.
    assert asyncio.run(translator.translate_async("今天去刷能源核心。")) == "今天去刷能源核心。"
    # Nor is a line that starts like a speaker prefix rewritten.
    assert asyncio.run(translator.translate_async("教学楼：门口集合。")) == "教学楼:门口集合。"


def test_rows_main_already_had_still_lock_without_a_model(monkeypatch, names_db):
    # An area.json location, an iteminfo tier item and a glossary term lock
    # as before; the capitalized English names of derived rows lock en->zh.
    from wuwaterm.sentence import SentenceTranslator

    _without_model(monkeypatch)
    translator = SentenceTranslator(names_db)
    assert asyncio.run(translator.translate_async("明天去泊金港。")) == "明天去Gold's Landing。"
    assert asyncio.run(translator.translate_async("泊金港：晴。")) == "Gold's Landing: 晴。"
    assert asyncio.run(translator.translate_async("先刷初级能源核心。")) == "先刷Basic Energy Core。"
    assert asyncio.run(translator.translate_async("核心很重要。")) == "Core很重要。"
    assert (
        asyncio.run(translator.translate_async("Meet me at Academia Hall.", to_chinese=True))
        == "Meet me at 教学楼."
    )
    assert (
        asyncio.run(translator.translate_async("Farm Energy Cores.", to_chinese=True))
        == "Farm 能源核心."
    )


def test_derived_name_rows_reach_the_zh_en_model_as_references(monkeypatch, names_db):
    from wuwaterm.sentence import SentenceTranslator

    for name, value in (
        ("WUWATERM_OPENAI_BASE_URL", "http://model.test/v1"),
        ("WUWATERM_OPENAI_API_KEY", "test-key"),
        ("WUWATERM_OPENAI_MODEL", "test-model"),
    ):
        monkeypatch.setenv(name, value)
    bodies = []

    def model(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "translated"},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    translator = SentenceTranslator(names_db, llm_transport=httpx.MockTransport(model))
    # Isolated ordinary prose without official game terms receives no derived hints.
    ordinary_text = "".join(DERIVED_NAME_PROSE)
    assert asyncio.run(translator.translate_async(ordinary_text)) == "translated"
    ordinary_system = bodies[-1]["messages"][0]["content"]
    for reference in (
        "教学楼 = Academia Hall",
        "学院公寓 = Academy Dormitory",
        "能量袋 = Energy Bag",
        "生活中枢 = Living Commons",
    ):
        assert reference not in ordinary_system

    # When the same paragraph contains an official game term (泊金港), the
    # derived names reach the model as contextual references.
    game_text = "在泊金港附近，" + "".join(DERIVED_NAME_PROSE)
    assert asyncio.run(translator.translate_async(game_text)) == "translated"

    system, user = (message["content"] for message in bodies[-1]["messages"])
    assert user == game_text
    for reference in (
        "泊金港 = Gold's Landing",
        "教学楼 = Academia Hall",
        "学院公寓 = Academy Dormitory",
        "能量袋 = Energy Bag",
        "生活中枢 = Living Commons",
    ):
        assert reference in system


def test_iter_records_filters_test_punct_non_cjk_and_error_noise(tmp_path: Path):
    texts = {
        # Official non-CJK acronyms, dotted initialisms, and titled items must stay.
        "Term151106_Title": ("SQL", "SQL"),
        "ItemInfo_54006_Name": ("VIOLET", "VIOLET"),
        "ItemInfo_71200009_Name": ("「All Eyes On You」", '"All Eyes On You"'),
        "ItemInfo_71200099_Name": ("《All Eyes On You》", '"All Eyes On You"'),
        "Speaker_100086_Name": ("N.A.N.A.", "N.A.N.A."),
        # Isolated test/ markers (zh has CJK, en has alpha).
        "Skill_1001908_SkillName": ("test/巧手烹调", "Skillful Cooking"),
        "Skill_1002008_SkillName": ("测试技能", "test/Skill"),
        "Area_1500001_Title": ("TD测试用例空气墙", "Invisible Walls for TD test cases"),
        # Isolated error placeholders (zh-only vs en-only) plus real Sundial.
        "ItemInfo_31000013_Name": ("存在异常，如有疑问请联系官方客服", "Sundial"),
        "ItemInfo_31000099_Name": (
            "占位文本",
            "An error happened. Please contact Customer Service",
        ),
        "Speaker_250058_Name": ("版本空置项", "2.7 Placeholder"),
        "ItemInfo_70139310_Name": ("日晷", "Sundial"),
        # Isolated [?？\dP]+ (en has alpha 'P' while zh has CJK) and non-alpha en.
        "Speaker_850743_Name": ("测试角色甲", "P"),
        "Speaker_850744_Name": ("空白代号", "---"),
        # Isolated non-CJK zh noise (en has valid alpha, not [?？\dP]+).
        "ItemInfo_80110401_Name": ("Saving Light", "Saving Light"),
        "ItemInfo_80110409_Name": ("승소산의 메아리", "Thawing Fates"),
        "Speaker_40_Name": ("os", "os"),
        "Speaker_750088_Name": ("{PlayerName}", "{PlayerName}"),
        "Speaker_1304_Name": ("今汐", "Jinhsi"),
    }
    table_rows = {
        "item/iteminfo.json": [
            {"Id": 54006, "Name": "ItemInfo_54006_Name"},
            {"Id": 71200009, "Name": "ItemInfo_71200009_Name"},
            {"Id": 71200099, "Name": "ItemInfo_71200099_Name"},
            {"Id": 31000013, "Name": "ItemInfo_31000013_Name"},
            {"Id": 31000099, "Name": "ItemInfo_31000099_Name"},
            {"Id": 70139310, "Name": "ItemInfo_70139310_Name"},
            {"Id": 80110401, "Name": "ItemInfo_80110401_Name"},
            {"Id": 80110409, "Name": "ItemInfo_80110409_Name"},
        ],
        "skill/skill.json": [
            {"Id": 1001908, "SkillName": "Skill_1001908_SkillName"},
            {"Id": 1002008, "SkillName": "Skill_1002008_SkillName"},
        ],
        "area/area.json": [
            {"AreaId": 1500001, "Title": "Area_1500001_Title"},
        ],
    }
    root = _write_speaker_json(
        _write_arikatsu(tmp_path / "arikatsu", texts, table_rows),
        [100086, 250058, 850743, 850744, 40, 750088, 1304],
    )

    records = [
        r
        for r in iter_records(root, "arikatsu")
        if r.source_file != "official_announcement"
    ]

    assert [(r.category, r.source_id, r.zh, r.en) for r in records] == [
        ("core_term", "Term151106_Title", "SQL", "SQL"),
        ("item", "54006", "VIOLET", "VIOLET"),
        ("item", "71200009", "「All Eyes On You」", '"All Eyes On You"'),
        ("item", "71200099", "《All Eyes On You》", '"All Eyes On You"'),
        ("item", "70139310", "日晷", "Sundial"),
        ("speaker", "100086", "N.A.N.A.", "N.A.N.A."),
        ("speaker", "1304", "今汐", "Jinhsi"),
    ]


def test_iter_records_cleans_speaker_comm_suffix_and_preserves_exact_lookup(
    tmp_path: Path,
):
    from wuwaterm.lookup import TermService

    texts = {
        "Speaker_288_Name": ("我", "Rover"),
        "Speaker_900220_Name": ("通讯", "Contacting"),
        # Exact-pair duplicate comm entry (same zh_norm & en_norm) is dropped.
        "Speaker_800498_Name": ("穗穗（通讯中）", "Suisui"),
        "Speaker_1110_Name": ("穗穗", "Suisui"),
        # Single-sided conflict comm entries keep their original suffix.
        "Speaker_850656_Name": ("知远（通讯中）", "Zhiyuan"),
        "Speaker_858_Name": ("致远", "Zhiyuan"),
        "Speaker_850632_Name": ("残星会会长（通讯中）", "Fractsidus Grand Architect"),
        "Speaker_250069_Name": ("残星会会长", "Grand Architect"),
        # Non-conflicting comm-suffix entries are stripped and kept.
        "Speaker_200014_Name": ("阿尔伯特先生（通讯中）", "Mr. Alberto"),
        "Speaker_750563_Name": ("认真的天工匠(通讯中）", "Focused Artisan"),
        "Speaker_100058_Name": ("布兰特（通讯）", "Brant (Contacting)"),
        "Speaker_50092_Name": ("？？？（通讯中）", "???"),
        "Speaker_50121_Name": ("{PlayerName}（通讯中）", "{PlayerName}"),
        "Speaker_1001_Name": ("景燃", "Jingran"),
        # Runtime slots, upstream ``dnt/`` labels and placeholders are dropped.
        "Speaker_50290_Name": ("{message}露希尔", "{message} Lucielle"),
        "Speaker_700167_Name": ("dnt/弗洛洛思考", "Phrolova (Contemplating)"),
        "Speaker_700001_Name": ("幸存者[临时名]", "Survivor"),
        # A past-state label folds into the plain name; a word "past" does not.
        "Speaker_50269_Name": ("露希尔", "Lucielle"),
        "Speaker_50384_Name": ("过去的露希尔", "Lucielle (Past)"),
        "Speaker_50385_Name": ("过去的拉比卢", "Larabel (Past)"),
        "Speaker_300091_Name": ("过去的声音", "Past Frequency"),
    }
    speaker_ids = [288, 900220, 800498, 1110, 850656, 858, 850632, 250069, 200014, 750563, 100058, 50092, 50121, 1001, 50290, 700167, 700001, 50269, 50384, 50385, 300091]
    root = _write_speaker_json(_write_arikatsu(tmp_path / "arikatsu", texts, {}), speaker_ids)

    records = [r for r in iter_records(root, "arikatsu") if r.source_file != "official_announcement"]
    assert [(r.source_id, r.zh, r.en) for r in records] == [
        ("1110", "穗穗", "Suisui"),
        ("858", "致远", "Zhiyuan"),
        ("250069", "残星会会长", "Grand Architect"),
        ("1001", "景燃", "Jingran"),
        ("50269", "露希尔", "Lucielle"),
        ("300091", "过去的声音", "Past Frequency"),
        ("850656", "知远（通讯中）", "Zhiyuan"),
        ("850632", "残星会会长（通讯中）", "Fractsidus Grand Architect"),
        ("200014", "阿尔伯特先生", "Mr. Alberto"),
        ("750563", "认真的天工匠", "Focused Artisan"),
        ("100058", "布兰特", "Brant"),
        ("50385", "拉比卢", "Larabel"),
    ]

    db_path = _make_terms_db(tmp_path, "speaker_lookup.db", iter_records(root, "arikatsu"), profile_name="arikatsu")
    service = TermService(db_path)
    for query, expected in (
        ("Zhiyuan", [("致远", "Zhiyuan"), ("知远（通讯中）", "Zhiyuan")]),
        ("知远（通讯中）", [("知远（通讯中）", "Zhiyuan")]),
        ("残星会会长", [("残星会会长", "Grand Architect")]),
        ("Fractsidus Grand Architect", [("残星会会长（通讯中）", "Fractsidus Grand Architect")]),
        ("《All Eyes On You》", []),
    ):
        assert [(c.entry.zh, c.entry.en) for c in service.lookup_exact(query).candidates] == expected


def test_titled_non_cjk_item_exact_lookup(tmp_path: Path):
    from wuwaterm.lookup import TermService

    texts = {
        "ItemInfo_71200009_Name": ("「All Eyes On You」", '"All Eyes On You"'),
        "ItemInfo_71200099_Name": ("《All Eyes On You》", '"All Eyes On You"'),
    }
    table_rows = {
        "item/iteminfo.json": [
            {"Id": 71200009, "Name": "ItemInfo_71200009_Name"},
            {"Id": 71200099, "Name": "ItemInfo_71200099_Name"},
        ],
    }
    root = _write_arikatsu(tmp_path / "arikatsu", texts, table_rows)
    db_path = _make_terms_db(tmp_path, "titled_lookup.db", iter_records(root, "arikatsu"), profile_name="arikatsu")
    service = TermService(db_path)
    for surface in ("「All Eyes On You」", "《All Eyes On You》"):
        assert [(c.entry.zh, c.entry.en) for c in service.lookup_exact(surface).candidates] == [(surface, '"All Eyes On You"')]


def test_iter_records_filters_generic_cooking_staple_items(tmp_path: Path):
    texts = {
        "ItemInfo_80050003_Name": ("糖", "Sugar"),
        "ItemInfo_80050008_Name": ("盐", "Salt"),
        "ItemInfo_80050006_Name": ("米", "Rice"),
        "ItemInfo_80020004_Name": ("豆腐", "Tofu"),
        "ItemInfo_42601210_Name": ("盐海珀", "Amber Halite"),
        "ItemInfo_2_Name": ("贝币", "Shell Credit"),
    }
    table_rows = {
        "item/iteminfo.json": [
            {"Id": 80050003, "ShowTypes": [26, 31], "Name": "ItemInfo_80050003_Name"},
            {"Id": 80050008, "ShowTypes": [26, 31], "Name": "ItemInfo_80050008_Name"},
            {"Id": 80050006, "ShowTypes": [26, 31], "Name": "ItemInfo_80050006_Name"},
            {"Id": 80020004, "ShowTypes": [25, 26], "Name": "ItemInfo_80020004_Name"},
            {"Id": 42601210, "ShowTypes": [26], "Name": "ItemInfo_42601210_Name"},
            {"Id": 2, "Name": "ItemInfo_2_Name"},
        ],
    }
    root = _write_arikatsu(tmp_path / "arikatsu", texts, table_rows)

    records = [
        r
        for r in iter_records(root, "arikatsu")
        if r.source_file != "official_announcement"
    ]

    assert [(r.source_id, r.zh, r.en) for r in records] == [
        ("42601210", "盐海珀", "Amber Halite"),
        ("2", "贝币", "Shell Credit"),
    ]


def test_build_database_excludes_cleaned_noise_and_keeps_current_schema(
    monkeypatch, tmp_path: Path
):
    texts = {
        "ItemInfo_80050003_Name": ("糖", "Sugar"),
        "ItemInfo_31000013_Name": ("存在异常，如有疑问请联系官方客服", "Sundial"),
        "ItemInfo_70139310_Name": ("日晷", "Sundial"),
        "Skill_1002008_SkillName": ("1", "test/"),
        "Speaker_288_Name": ("我", "Rover"),
        "Speaker_800498_Name": ("穗穗（通讯中）", "Suisui"),
    }
    for idx in range(12):
        texts[f"line_{idx}"] = (f"天气不错，第{idx}行。", f"test/ line {idx}.")
    table_rows = {
        "item/iteminfo.json": [
            {"Id": 80050003, "ShowTypes": [26, 31], "Name": "ItemInfo_80050003_Name"},
            {"Id": 31000013, "Name": "ItemInfo_31000013_Name"},
            {"Id": 70139310, "Name": "ItemInfo_70139310_Name"},
        ],
        "skill/skill.json": [
            {"Id": 1002008, "SkillName": "Skill_1002008_SkillName"},
        ],
    }
    root = _write_speaker_json(_write_arikatsu(tmp_path / "arikatsu", texts, table_rows), [288, 800498])
    (root / "README.md").write_bytes(pin_readme())
    _init_git_checkout(root, "arikatsu", monkeypatch)

    db_path = tmp_path / "cleaned.db"
    build_database(root, db_path, profile_name="arikatsu")

    with connect(db_path) as conn:
        metadata = dict(conn.execute("SELECT key, value FROM metadata").fetchall())
        rows = [
            (r["category"], r["zh"], r["en"])
            for r in conn.execute(
                "SELECT category, zh, en FROM terms WHERE source_file != 'official_announcement' ORDER BY id"
            )
        ]

    assert metadata["schema_version"] == SCHEMA_VERSION
    assert rows == [
        ("item", "日晷", "Sundial"),
        ("speaker", "穗穗", "Suisui"),
    ]
    assert json.loads(metadata["free_text_lock_exclusions"])["surfaces"] == []
    assert json.loads(metadata["free_text_lock_exclusions_zh"])["surfaces"] == []


def test_arikatsu_new_official_tables_grade_risk_and_filter_noise(
    monkeypatch,
    tmp_path: Path,
):
    from wuwaterm.sentence import SentenceTranslator
    from wuwaterm.term_classification import derived_reference_only_sources

    texts = {
        "ElementInfo_1_Name": ("冷凝", "Glacio"),
        "Country_0_Title": ("随机国家", "Random Nation"),
        "Country_3_Title": ("黎那汐塔", "Rinascita"),
        "Influence_0_Title": ("随机势力", "Random Force"),
        "Influence_1_Title": ("先行公约", "Pioneer Association"),
        "RoleTag7": ("共鸣解放伤害", "Resonance Liberation Damage"),
        "RoleTag10": ("凝滞", "Stagnation"),
        "PhantomItem_340000010_MonsterName": ("无冠者", "Crownless"),
        "MonsterInfo_340000010_Name": ("无冠者", "Crownless"),
        "MonsterInfo_340000120_Name": ("赫卡忒", "Hecate"),
        "Activity_100_Title": ("飞檐同好会", "Overdash Club"),
        "Activity_100100001_Title": (
            "<color=#c09c5d>初霁</color>赠礼",
            "Gifts of <color=#c09c5d>Thawing Frost</color>",
        ),
        "AchievementGroup_3001_Name": ("战斗的记忆", "Battle Memories"),
        "QuestChapter_2_ChapterName": ("但觉今州胜旧州", "Jinzhou Rising"),
        "QuestChapter_2_ActName": ("嘤鸣初相召", "First Resonance"),
        "QuestChapter_2_ChapterNum": ("瑝珑 第一章", "Huanglong I"),
        "QuestChapter_999_ChapterNum": ("索拉觉醒", "SOL3 Awakening"),
        "QuestTree_Chapter_3_Name": ("驶向尚未点亮之星", "To the Stars Yet to Shine"),
        "QuestTree_ChapterRegion_3": ("罗伊冰原", "Roya Frostlands"),
        "QuestTree_ChapterInfo_2": ("黎那汐塔 第二章", "Rinascita - Chapter II"),
        "QuestTree_Chapter_Hide": ("旅途未至", "New journey awaits"),
    }
    # High-collision unaligned lines to exercise free-text exclusion mining.
    for idx in range(12):
        texts[f"unaligned_{idx}"] = (
            f"共鸣解放伤害提高了，第{idx}行。",
            f"Battle Memories faded, line {idx}.",
        )
    table_rows = {
        "phantom/phantomitem.json": [{"ItemId": 6000001, "MonsterName": "PhantomItem_340000010_MonsterName"}],
        "element_info/elementinfo.json": [{"Id": 1, "Name": "ElementInfo_1_Name"}],
        "influence/country.json": [
            {"Id": 0, "Title": "Country_0_Title"},
            {"Id": 3, "Title": "Country_3_Title"},
        ],
        "influence/influence.json": [
            {"Id": 0, "Title": ""},
            {"Id": 1, "Title": ""},
        ],
        "role/roletag.json": [
            {"Id": 7, "TagName": "RoleTag7"},
            {"Id": 10, "TagName": "RoleTag10"},
        ],
        "monster_Info/monsterinfo.json": [
            {"Id": 340000010, "Name": "MonsterInfo_340000010_Name"},
            {"Id": 340000120, "Name": "MonsterInfo_340000120_Name"},
        ],
        "activity/activity.json": [
            {"Id": 100, "Name": "Activity_100_Title", "Title": "Activity_100_Title"},
            {"Id": 100100001, "Name": "Activity_100_Title", "Title": "Activity_100100001_Title"},
        ],
        "achievement/achievementgroup.json": [{"Id": 3001, "Name": "AchievementGroup_3001_Name"}],
        "quest_chapter/questchapter.json": [
            {
                "Id": 2,
                "ChapterName": "QuestChapter_2_ChapterName",
                "ActName": "QuestChapter_2_ActName",
                "ChapterNum": "QuestChapter_2_ChapterNum",
            },
            {
                "Id": 999,
                "ChapterName": "QuestChapter_999_ChapterNum",
                "ActName": "QuestChapter_999_ChapterNum",
                "ChapterNum": "QuestChapter_999_ChapterNum",
            },
        ],
        "QuestTree/questtreechapter.json": [
            {
                "Id": 3,
                "Name": "QuestTree_Chapter_3_Name",
                "RegionName": "QuestTree_ChapterRegion_3",
                "TitleText": "QuestTree_ChapterInfo_2",
            },
            {
                "Id": 5,
                "Name": "QuestTree_Chapter_Hide",
                "RegionName": "QuestTree_Chapter_Hide",
                "TitleText": "QuestTree_Chapter_Hide",
            },
        ],
    }

    root = _write_arikatsu(tmp_path / "arikatsu", texts, table_rows)
    (root / "README.md").write_bytes(pin_readme())
    _init_git_checkout(root, "arikatsu", monkeypatch)

    db_path = tmp_path / "terms.db"
    build_database(root, db_path, profile_name="arikatsu")

    with connect(db_path) as conn:
        meta = dict(conn.execute("SELECT key, value FROM metadata").fetchall())
        placeholders = conn.execute(
            "SELECT zh FROM terms WHERE zh IN ('随机国家', '随机势力', '索拉觉醒', '旅途未至')"
        ).fetchall()
        rows_by_key = {
            (row["source_file"], row["zh"], row["en"]): row["category"]
            for row in conn.execute("SELECT category, source_file, zh, en FROM terms").fetchall()
        }
    assert placeholders == []

    # High-collision EN & ZH surfaces from new tables enter automatic exclusions.
    en_exc = {item[0] for item in json.loads(meta["free_text_lock_exclusions"])["surfaces"]}
    zh_exc = {item[0] for item in json.loads(meta["free_text_lock_exclusions_zh"])["surfaces"]}
    assert "Battle Memories" in en_exc
    assert "共鸣解放伤害" in zh_exc

    _without_model(monkeypatch)
    translator = SentenceTranslator(db_path)
    ref_only = derived_reference_only_sources(translator.service.entries())
    # Established echo pair shared with phantomitem stays non-reference-only.
    assert "无冠者" not in ref_only and "Crownless" not in ref_only

    cases = (
        ("element_info/elementinfo.json", "冷凝", "Glacio", "core_term", False),
        ("influence/country.json", "黎那汐塔", "Rinascita", "location", False),
        ("influence/influence.json", "先行公约", "Pioneer Association", "core_term", False),
        ("role/roletag.json", "共鸣解放伤害", "Resonance Liberation Damage", "core_term", True),
        ("role/roletag.json", "凝滞", "Stagnation", "core_term", True),
        ("monster_Info/monsterinfo.json", "赫卡忒", "Hecate", "echo", True),
        ("activity/activity.json", "飞檐同好会", "Overdash Club", "core_term", True),
        ("activity/activity.json", "初霁赠礼", "Gifts of Thawing Frost", "core_term", True),
        ("achievement/achievementgroup.json", "战斗的记忆", "Battle Memories", "core_term", True),
        ("quest_chapter/questchapter.json", "但觉今州胜旧州", "Jinzhou Rising", "core_term", True),
        ("quest_chapter/questchapter.json", "嘤鸣初相召", "First Resonance", "core_term", True),
        ("quest_chapter/questchapter.json", "瑝珑 第一章", "Huanglong I", "core_term", True),
        ("QuestTree/questtreechapter.json", "驶向尚未点亮之星", "To the Stars Yet to Shine", "core_term", True),
        ("QuestTree/questtreechapter.json", "罗伊冰原", "Roya Frostlands", "core_term", True),
        ("QuestTree/questtreechapter.json", "黎那汐塔 第二章", "Rinascita - Chapter II", "core_term", True),
    )
    for config_file, zh, en, expected_category, reference_only in cases:
        assert rows_by_key[(f"BinData/{config_file}", zh, en)] == expected_category
        if reference_only:
            assert zh in ref_only and en in ref_only
            assert asyncio.run(translator.translate_async(f"Welcome to {en}.", to_chinese=True)) == f"Welcome to {en}."
            assert asyncio.run(translator.translate_async(f"欢迎来到{zh}。", to_chinese=False)) == f"欢迎来到{zh}。"
            if en not in en_exc:
                locked_en = translator._lock_terms_with_references(
                    translator.prepare_text(f"Welcome to {en}."), to_chinese=True
                )
                assert locked_en.locks == ()
                assert [(r.source, r.reason) for r in locked_en.references] == [(en, "reference_only")]
            if zh not in zh_exc:
                locked_zh = translator._lock_terms_with_references(
                    translator.prepare_text(f"欢迎来到{zh}。"), to_chinese=False
                )
                assert locked_zh.locks == ()
                assert [(r.source, r.reason) for r in locked_zh.references] == [(zh, "reference_only")]
        else:
            assert zh not in ref_only and en not in ref_only
            if en not in en_exc:
                locked_en = translator._lock_terms_with_references(
                    translator.prepare_text(f"Use {en} now."), to_chinese=True
                )
                # G4: official en->zh terms are soft references, not locks.
                assert locked_en.locks == ()
                assert [(r.source, r.zh) for r in locked_en.references] == [(en, zh)]


def test_official_mode_and_function_tables_keep_multi_sense_and_skip_ordinary_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wuwaterm.constants import TERMS_BUILDER_VERSION, TERMS_BUILDER_VERSION_KEY
    from wuwaterm.db import connect
    from wuwaterm.sentence import SentenceTranslator
    from wuwaterm.term_classification import derived_reference_only_sources
    from wuwaterm.translation_plan import build_translation_prompt

    texts = {
        "Area_1301_Title": ("原点科考站", "Tower of Adversity"),
        "MapMark_301203_MarkTitle": ("逆境深塔", "Tower of Adversity"),
        "DetectionText_61_Text": ("全息战略", "Tactical Hologram"),
        "DetectionText_15_Text": ("人类", "Human"),
        "DetectionText_8_Text": ("中型无音区（废弃）", "Medium Tacet Field"),
        "BackgroundCard_80060016_Title": ("悬丝", "Zapstring"),
        "MechaModel_90700009_ManouevreTraitName": ("回旋冲刺", "Spin Boost"),
        "FunctionCondition_10009_Title": ("唤取", "Convene"),
        "FunctionCondition_10023_Title": ("索拉指南", "Guidebook"),
        "FunctionCondition_10026_Title": ("探索模块", "Utilities"),
        "FunctionCondition_10040_Title": ("先约电台", "Pioneer Podcast"),
        "FunctionCondition_10059_Title": ("声之领域", "Sonoro Sphere"),
        "FunctionCondition_10118_Title": ("图鉴", "Gallery"),
        "FunctionCondition_10053_Title": ("活动", "Events"),
        "FunctionCondition_10027_Title": ("禁用入口", "Disabled Entry"),
        "FunctionCondition_10036_Title": ("协奏作用", "Obsolete"),
    }
    table_rows = {
        "area/area.json": [{"AreaId": 1301, "Title": "Area_1301_Title"}],
        "map/mapperiodicactivity.json": [{"Id": 2, "TitleKey": "MapMark_301203_MarkTitle"}],
        "adventure_detect/secondaryguidedata.json": [
            {"Id": 61, "SortNumber": 14, "Text": "DetectionText_61_Text"},
            {"Id": 15, "SortNumber": 6, "Text": "DetectionText_15_Text"},
            {"Id": 8, "SortNumber": 0, "Text": "DetectionText_8_Text"},
        ],
        "function/functioncondition.json": [
            {"FunctionId": 10009, "IsOn": True, "Title": "FunctionCondition_10009_Title"},
            {"FunctionId": 10023, "IsOn": True, "Title": "FunctionCondition_10023_Title"},
            {"FunctionId": 10026, "IsOn": True, "Title": "FunctionCondition_10026_Title"},
            {"FunctionId": 10040, "IsOn": True, "Title": "FunctionCondition_10040_Title"},
            {"FunctionId": 10059, "IsOn": True, "Title": "FunctionCondition_10059_Title"},
            {"FunctionId": 10118, "IsOn": True, "Title": "FunctionCondition_10118_Title"},
            {"FunctionId": 10053, "IsOn": True, "Title": "FunctionCondition_10053_Title"},
            {"FunctionId": 10027, "IsOn": False, "Title": "FunctionCondition_10027_Title"},
            {"FunctionId": 10036, "IsOn": True, "Title": "FunctionCondition_10036_Title"},
        ],
    }
    root = _write_arikatsu(tmp_path / "arikatsu", texts, table_rows)
    (root / "README.md").write_bytes(pin_readme())
    _init_git_checkout(root, "arikatsu", monkeypatch)

    db_path = tmp_path / "terms.db"
    build_database(root, db_path, profile_name="arikatsu")

    with connect(db_path) as conn:
        meta = dict(conn.execute("SELECT key, value FROM metadata").fetchall())
        pairs = {(row["zh"], row["en"]) for row in conn.execute("SELECT zh, en FROM terms")}
    assert meta[TERMS_BUILDER_VERSION_KEY] == TERMS_BUILDER_VERSION == "4"
    assert {
        ("悬丝", "Zapstring"),
        ("回旋冲刺", "Spin Boost"),
        ("原点科考站", "Tower of Adversity"),
        ("逆境深塔", "Tower of Adversity"),
        ("全息战略", "Tactical Hologram"),
        ("唤取", "Convene"),
        ("索拉指南", "Guidebook"),
        ("探索模块", "Utilities"),
        ("先约电台", "Pioneer Podcast"),
        ("声之领域", "Sonoro Sphere"),
        ("图鉴", "Gallery"),
    } <= pairs
    # Retired (SortNumber==0 / Obsolete marker), disabled (IsOn==False), and ordinary CJK rows are skipped.
    assert ("中型无音区（废弃）", "Medium Tacet Field") not in pairs
    assert ("禁用入口", "Disabled Entry") not in pairs
    assert ("协奏作用", "Obsolete") not in pairs
    assert ("人类", "Human") not in pairs
    assert ("活动", "Events") not in pairs

    translator = SentenceTranslator(db_path)
    ref_only = derived_reference_only_sources(translator.service.entries())
    assert {
        "全息战略",
        "Tactical Hologram",
        "唤取",
        "Convene",
        "索拉指南",
        "Guidebook",
        "探索模块",
        "Utilities",
        "图鉴",
        "Gallery",
        "先约电台",
        "Pioneer Podcast",
    } <= ref_only
    # Direct dictionary lookup still resolves single-word English system labels.
    assert {hit.entry.zh for hit in translator.service.lookup("Gallery").candidates} == {"图鉴"}
    assert {hit.entry.zh for hit in translator.service.lookup("Utilities").candidates} == {"探索模块"}
    assert {hit.entry.zh for hit in translator.service.lookup("Guidebook").candidates} == {"索拉指南"}

    # Isolated non-game prose stays free of single-word English UI references (including plurals).
    for plain in (
        "The National Gallery is closed on Mondays.",
        "Utilities are included in the rent.",
        "The museum published a Guidebook for visitors.",
        "The museum published Guidebooks for visitors.",
    ):
        _exact, plain_plan = translator.plan_translation(
            plain, to_chinese=True, retrieval_mode="off"
        )
        assert plain_plan is not None
        assert build_translation_prompt(plain_plan).rendered_references.items == ()

    # Inside game context, Tower of Adversity exposes both official Chinese meanings
    # and the context-gated single-word English system labels fire as references.
    _exact, plan = translator.plan_translation(
        "Reset Tower of Adversity and check Convene, Gallery, Utilities, and Guidebook rewards.",
        to_chinese=True,
        retrieval_mode="off",
    )
    assert plan is not None
    rendered = build_translation_prompt(plan)
    rendered_pairs = {(item.en, item.zh) for item in rendered.rendered_references.items}
    assert {
        ("Tower of Adversity", "逆境深塔"),
        ("Tower of Adversity", "原点科考站"),
        ("Convene", "唤取"),
        ("Gallery", "图鉴"),
        ("Utilities", "探索模块"),
        ("Guidebook", "索拉指南"),
    } <= rendered_pairs
