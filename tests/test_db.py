from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from wuwaterm.constants import get_source_profile
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import create_database
from wuwaterm.models import TermRecord
from wuwaterm.name_boundary import load_name_boundary_table

from scripts import verify_db as verify_db_module
from tests.conftest import provenance


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def _verified_template(tmp_path_factory):
    profile = get_source_profile("arikatsu")
    provenance = SourceProvenance(
        profile=profile.name,
        repo_url=profile.repo_url,
        commit=profile.pinned_commit,
        game_version=profile.expected_game_version or "",
        resource_version=profile.expected_resource_version or "",
        changelist=profile.expected_changelist or "",
    )
    records = [
        TermRecord(
            category=category,
            source_file=f"{category}.json",
            source_id=str(index),
            text_key=f"{category}_{index}",
            zh="景燃" if category == "resonator" else f"测试{index}",
            en="Jingran" if category == "resonator" else f"Test {index}",
            localizations=(
                ("ja", f"テスト{index}"),
                ("ko", f"테스트{index}"),
            ),
        )
        for index, category in enumerate(
            (
                "core_term",
                "resonator",
                "weapon",
                "echo",
                "item",
                "skill",
                "sonata_effect",
                "location",
            ),
            start=1,
        )
    ]
    path = tmp_path_factory.mktemp("verified") / "terms.candidate.db"
    create_database(
        path,
        records,
        source_profile=profile,
        source_provenance=provenance,
    )
    path.chmod(0o444)
    return path


@pytest.fixture
def verified_db(tmp_path, _verified_template):
    return shutil.copyfile(_verified_template, tmp_path / _verified_template.name)


def _verify(path: Path, *args: str, interpreter_flags: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *interpreter_flags, str(ROOT / "scripts" / "verify_db.py"), str(path), *args],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )


def _copy_db(source: Path, tmp_path: Path, name: str) -> Path:
    target = tmp_path / name
    shutil.copy2(source, target)
    return target


@pytest.mark.parametrize("interpreter_flags", [(), ("-I", "-S")])
def test_strong_verifier_accepts_complete_candidate_read_only(verified_db, interpreter_flags):
    before = hashlib.sha256(verified_db.read_bytes()).hexdigest()

    result = _verify(verified_db, interpreter_flags=interpreter_flags)

    assert result.returncode == 0, result.stderr
    profile = get_source_profile("arikatsu")
    assert f"source_commit\t{profile.pinned_commit}" in result.stdout
    assert f"source_changelist\t{profile.expected_changelist}" in result.stdout
    assert hashlib.sha256(verified_db.read_bytes()).hexdigest() == before


def test_verifier_rejects_a_name_table_measured_on_other_game_data(
    monkeypatch, capsys, verified_db
):
    stale = replace(load_name_boundary_table(), source_commit="0" * 40)
    monkeypatch.setattr(verify_db_module, "load_name_boundary_table", lambda: stale)
    monkeypatch.setattr(sys, "argv", ["verify_db.py", str(verified_db)])

    assert verify_db_module.main() == 1
    assert "build_name_boundary.py" in capsys.readouterr().err


def test_imported_verifier_closes_read_only_connection(monkeypatch, verified_db):
    closed = []
    real_connect = sqlite3.connect

    class TrackingConnection(sqlite3.Connection):
        def close(self):
            closed.append(True)
            super().close()

    def tracking_connect(*args, **kwargs):
        return real_connect(*args, factory=TrackingConnection, **kwargs)

    monkeypatch.setattr(verify_db_module.sqlite3, "connect", tracking_connect)

    verify_db_module.verify_database(verified_db)

    assert closed == [True]


@pytest.mark.parametrize(
    "measured, message",
    [(None, "measured source_provenance"), (provenance(), "profile and measured provenance disagree")],
    ids=["missing", "conflict"],
)
def test_database_creation_requires_measured_provenance(verified_db, measured, message):
    before = verified_db.read_bytes()
    with pytest.raises(ValueError, match=message):
        create_database(verified_db, [], get_source_profile("dimbreath_legacy"), measured)
    assert verified_db.read_bytes() == before


@pytest.mark.parametrize(
    ("name", "mutation"),
    [
        (
            "metadata",
            "UPDATE metadata SET value = 'wrong' WHERE key = 'source_commit'",
        ),
        ("schema", "CREATE TABLE unexpected(value TEXT)"),
        ("index", "DROP INDEX idx_terms_zh_norm"),
        ("category", "DELETE FROM terms WHERE category = 'item'"),
        ("exact", "UPDATE terms SET en = 'Wrong' WHERE zh = '景燃'"),
        # A second zh row carrying the same en breaks the reverse direction of
        # the representative pair while the forward direction still looks fine.
        # This is exactly how the retired 3.5 pair 穗穗 -> Suisui failed on the
        # 3.6 data, so the verifier has to reject it.
        (
            "exact_reverse",
            "INSERT INTO terms (category, source_file, source_id, text_key, zh, en, "
            "zh_norm, en_norm, pinyin, pinyin_abbrev, priority) VALUES "
            "('speaker', 'speaker.json', '9001', 'Speaker_9001_Name', "
            "'通讯中的景燃', 'Jingran', '通讯中的景燃', 'jingran', '', '', 80)",
        ),
    ],
)
def test_strong_verifier_rejects_invalid_candidate(
    verified_db, tmp_path, name, mutation
):
    candidate = _copy_db(verified_db, tmp_path, f"{name}.db")
    with sqlite3.connect(candidate) as conn:
        conn.execute(mutation)

    result = _verify(candidate)

    assert result.returncode == 1
    assert "database verification failed" in result.stderr


def test_strong_verifier_rejects_corrupt_database(verified_db, tmp_path):
    candidate = _copy_db(verified_db, tmp_path, "corrupt.db")
    data = candidate.read_bytes()
    candidate.write_bytes(data[: len(data) // 2])

    result = _verify(candidate)

    assert result.returncode == 1
    assert "database verification failed" in result.stderr


def _with_exclusions(source: Path, tmp_path: Path, name: str, value: str) -> Path:
    candidate = _copy_db(source, tmp_path, name)
    with sqlite3.connect(candidate) as conn:
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES ('free_text_lock_exclusions', ?)",
            (value,),
        )
    return candidate


def _exclusions(surfaces: list[list[object]], **overrides: object) -> str:
    value: dict[str, object] = {
        "version": 1,
        "min_occurrences": 10,
        "max_aligned_ratio": [1, 5],
        "surfaces": surfaces,
    }
    value.update(overrides)
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


@pytest.mark.parametrize("flags", [(), ("--require-free-text-exclusions",)])
def test_verifier_accepts_valid_free_text_exclusions(verified_db, tmp_path, flags):
    candidate = _with_exclusions(
        verified_db, tmp_path, "valid.db", _exclusions([["Test 3", 12, 1]])
    )

    result = _verify(candidate, *flags)

    assert result.returncode == 0, result.stderr
    assert "free_text_lock_exclusions\t1 surfaces" in result.stdout


def test_verifier_treats_missing_free_text_exclusions_by_flag(verified_db):
    plain = _verify(verified_db)
    assert plain.returncode == 0, plain.stderr
    assert "free_text_lock_exclusions\tabsent" in plain.stdout

    required = _verify(verified_db, "--require-free-text-exclusions")
    assert required.returncode == 1
    assert "free_text_lock_exclusions is missing" in required.stderr


@pytest.mark.parametrize(
    "value",
    [
        "not json",
        _exclusions([["Test 3", 12, 1]], version=2),
        _exclusions([["Test 3", 12, 1]], max_aligned_ratio=[1, 4]),
        _exclusions([["Test 3", 12, 3]]),
        _exclusions([["Not A Term", 12, 0]]),
    ],
)
@pytest.mark.parametrize("flags", [(), ("--require-free-text-exclusions",)])
def test_verifier_rejects_invalid_free_text_exclusions(
    verified_db, tmp_path, value, flags
):
    candidate = _with_exclusions(verified_db, tmp_path, "invalid.db", value)

    result = _verify(candidate, *flags)

    assert result.returncode == 1
    assert "free_text_lock_exclusions" in result.stderr


def test_builder_verify_db_requires_free_text_exclusions(verified_db, tmp_path):
    env = os.environ.copy()
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env.get('PATH', '')}"
    env["WUWATERM_DB_PATH"] = str(verified_db)
    entrypoint = ["sh", str(ROOT / "deploy" / "builder-entrypoint.sh"), "verify-db"]

    missing = subprocess.run(
        entrypoint, cwd=ROOT, env=env, text=True, capture_output=True,
        timeout=20, check=False,
    )
    assert missing.returncode == 1
    assert "free_text_lock_exclusions is missing" in missing.stderr

    env["WUWATERM_DB_PATH"] = str(
        _with_exclusions(verified_db, tmp_path, "built.db", _exclusions([]))
    )
    zh_missing = subprocess.run(
        entrypoint, cwd=ROOT, env=env, text=True, capture_output=True,
        timeout=20, check=False,
    )
    assert zh_missing.returncode == 1
    assert "free_text_lock_exclusions_zh is missing" in zh_missing.stderr

    env["WUWATERM_DB_PATH"] = str(
        _with_zh_exclusions(
            _with_exclusions(verified_db, tmp_path, "both.db", _exclusions([])),
            tmp_path,
            "both-zh.db",
            _zh_exclusions([]),
        )
    )
    present = subprocess.run(
        entrypoint, cwd=ROOT, env=env, text=True, capture_output=True,
        timeout=20, check=False,
    )
    assert present.returncode == 0, present.stderr


# Chinese-surface free-text lock exclusions (the zh metadata key).
def _with_zh_exclusions(source: Path, tmp_path: Path, name: str, value: str) -> Path:
    candidate = _copy_db(source, tmp_path, name)
    with sqlite3.connect(candidate) as conn:
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES "
            "('free_text_lock_exclusions_zh', ?)",
            (value,),
        )
    return candidate


def _zh_exclusions(surfaces: list[list[object]], **overrides: object) -> str:
    value: dict[str, object] = {
        "version": 1,
        "min_occurrences": 10,
        "max_aligned_ratio": [1, 5],
        "surfaces": surfaces,
    }
    value.update(overrides)
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


@pytest.mark.parametrize("flags", [(), ("--require-free-text-zh-exclusions",)])
def test_verifier_accepts_valid_free_text_zh_exclusions(verified_db, tmp_path, flags):
    candidate = _with_zh_exclusions(
        verified_db, tmp_path, "valid-zh.db", _zh_exclusions([["测试3", 12, 1]])
    )

    result = _verify(candidate, *flags)

    assert result.returncode == 0, result.stderr
    assert "free_text_lock_exclusions_zh\t1 surfaces" in result.stdout


def test_verifier_treats_missing_free_text_zh_exclusions_by_flag(verified_db):
    plain = _verify(verified_db)
    assert plain.returncode == 0, plain.stderr
    assert "free_text_lock_exclusions_zh\tabsent" in plain.stdout

    required = _verify(verified_db, "--require-free-text-zh-exclusions")
    assert required.returncode == 1
    assert "free_text_lock_exclusions_zh is missing" in required.stderr


@pytest.mark.parametrize(
    "value",
    [
        "not json",
        _zh_exclusions([["测试3", 12, 1]], version=2),
        _zh_exclusions([["测试3", 12, 1]], max_aligned_ratio=[1, 4]),
        _zh_exclusions([["测试3", 12, 3]]),
        _zh_exclusions([["无此词面", 12, 0]]),
        _zh_exclusions([["Test 3", 12, 0]]),
    ],
)
@pytest.mark.parametrize("flags", [(), ("--require-free-text-zh-exclusions",)])
def test_verifier_rejects_invalid_free_text_zh_exclusions(
    verified_db, tmp_path, value, flags
):
    candidate = _with_zh_exclusions(verified_db, tmp_path, "invalid-zh.db", value)

    result = _verify(candidate, *flags)

    assert result.returncode == 1
    assert "free_text_lock_exclusions_zh" in result.stderr


def test_verifier_checks_each_exclusion_key_independently(verified_db, tmp_path):
    # A valid English key does not excuse an invalid zh key, and the zh
    # flag does not require the English key.
    both = _with_zh_exclusions(
        _with_exclusions(verified_db, tmp_path, "en.db", _exclusions([["Test 3", 12, 1]])),
        tmp_path,
        "both.db",
        "not json",
    )
    result = _verify(both, "--require-free-text-zh-exclusions")
    assert result.returncode == 1
    assert "free_text_lock_exclusions_zh is invalid" in result.stderr

    zh_only = _with_zh_exclusions(
        verified_db, tmp_path, "zh-only.db", _zh_exclusions([["测试3", 12, 1]])
    )
    result = _verify(zh_only, "--require-free-text-zh-exclusions")
    assert result.returncode == 0, result.stderr


# Localized (Japanese/Korean) term rows, schema 3.
def test_verifier_reports_and_requires_localized_terms(verified_db):
    plain = _verify(verified_db)
    assert plain.returncode == 0, plain.stderr
    assert "term_localizations_ja\t8" in plain.stdout
    assert "term_localizations_ko\t8" in plain.stdout
    assert "term_localizations_zh-Hant\t0" in plain.stdout
    assert "localized_terms_revision\t" in plain.stdout

    required = _verify(verified_db, "--require-localized-terms")
    assert required.returncode == 0, required.stderr


def test_verifier_accepts_full_zh_hant_and_rejects_partial_zh_hant(verified_db, tmp_path):
    from wuwaterm.db import compute_localized_terms_revision

    full = _copy_db(verified_db, tmp_path, "zh-hant-full.db")
    with sqlite3.connect(full) as conn:
        rows = conn.execute("SELECT id, zh FROM terms ORDER BY id").fetchall()
        conn.executemany(
            "INSERT INTO term_localizations(term_id, lang, surface, normalized) "
            "VALUES (?, 'zh-Hant', ?, ?)",
            [(term_id, f"繁{zh}", f"繁{zh}") for term_id, zh in rows],
        )
        conn.execute(
            "UPDATE metadata SET value = ? WHERE key = 'localized_terms_revision'",
            (compute_localized_terms_revision(conn),),
        )
    ok = _verify(full, "--require-localized-terms")
    assert ok.returncode == 0, ok.stderr
    assert "term_localizations_zh-Hant\t8" in ok.stdout

    partial = _copy_db(verified_db, tmp_path, "zh-hant-partial.db")
    with sqlite3.connect(partial) as conn:
        term_id = conn.execute("SELECT id FROM terms ORDER BY id LIMIT 1").fetchone()[0]
        conn.execute(
            "INSERT INTO term_localizations(term_id, lang, surface, normalized) "
            "VALUES (?, 'zh-Hant', '繁體', '繁體')",
            (term_id,),
        )
        conn.execute(
            "UPDATE metadata SET value = ? WHERE key = 'localized_terms_revision'",
            (compute_localized_terms_revision(conn),),
        )
    bad = _verify(partial, "--require-localized-terms")
    assert bad.returncode == 1
    assert "term_localizations zh-Hant coverage is 1/8" in bad.stderr


def test_verifier_rejects_tampered_localized_revision(verified_db, tmp_path):
    candidate = _copy_db(verified_db, tmp_path, "tampered.db")
    with sqlite3.connect(candidate) as conn:
        conn.execute(
            "UPDATE metadata SET value = ? WHERE key = 'localized_terms_revision'",
            ("0" * 64,),
        )

    result = _verify(candidate)

    assert result.returncode == 1
    assert "localized_terms_revision" in result.stderr


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (
            "DELETE FROM term_localizations WHERE lang = 'ja'",
            "term_localizations has no ja rows",
        ),
        (
            "INSERT INTO term_localizations(term_id, lang, surface, normalized) "
            "VALUES (99999, 'ko', '외톨이', '외톨이')",
            "no term row",
        ),
    ],
)
def test_verifier_rejects_broken_localized_rows(verified_db, tmp_path, mutation, message):
    candidate = _copy_db(verified_db, tmp_path, "broken.db")
    with sqlite3.connect(candidate) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(mutation)
        # Keep the recorded revision consistent with the mutated rows so the
        # failure under test is the coverage/integrity one, not the revision.
        from wuwaterm.db import compute_localized_terms_revision

        conn.execute(
            "UPDATE metadata SET value = ? WHERE key = 'localized_terms_revision'",
            (compute_localized_terms_revision(conn),),
        )

    result = _verify(candidate, "--require-localized-terms")

    assert result.returncode == 1
    assert message in result.stderr


def test_verifier_rejects_low_localized_coverage(verified_db):
    result = _verify(
        verified_db, "--require-localized-terms", "--min-localized-coverage", "1.01"
    )

    assert result.returncode == 1
    assert "coverage is 8/8" in result.stderr


def test_verifier_accepts_schema_2_only_when_explicitly_allowed(verified_db, tmp_path):
    candidate = _copy_db(verified_db, tmp_path, "legacy.db")
    with sqlite3.connect(candidate) as conn:
        conn.execute("DROP TABLE term_localizations")
        conn.execute("DELETE FROM metadata WHERE key = 'localized_terms_revision'")
        conn.execute("UPDATE metadata SET value = '2' WHERE key = 'schema_version'")

    default = _verify(candidate)
    assert default.returncode == 1
    assert "table set mismatch" in default.stderr

    allowed = _verify(candidate, "--allow-legacy-schema")
    assert allowed.returncode == 0, allowed.stderr
    assert "term_localizations\tabsent" in allowed.stdout


def test_verifier_rejects_a_schema_version_the_tables_contradict(
    verified_db, tmp_path
):
    version_2_with_table = _copy_db(verified_db, tmp_path, "v2-with-table.db")
    with sqlite3.connect(version_2_with_table) as conn:
        conn.execute("UPDATE metadata SET value = '2' WHERE key = 'schema_version'")

    result = _verify(version_2_with_table, "--allow-legacy-schema")

    assert result.returncode == 1
    assert "contradicts the present term_localizations table" in result.stderr

    version_3_without_table = _copy_db(verified_db, tmp_path, "v3-without-table.db")
    with sqlite3.connect(version_3_without_table) as conn:
        conn.execute("DROP TABLE term_localizations")
        conn.execute(
            "DELETE FROM metadata WHERE key = 'localized_terms_revision'"
        )

    result = _verify(version_3_without_table, "--allow-legacy-schema")

    assert result.returncode == 1
    assert "contradicts the missing term_localizations table" in result.stderr


def test_verifier_require_current_builder_checks_terms_builder_version(
    verified_db, tmp_path
):
    from wuwaterm.constants import TERMS_BUILDER_VERSION, TERMS_BUILDER_VERSION_KEY

    current = _verify(verified_db, "--require-current-builder")
    assert current.returncode == 0, current.stderr

    older = _copy_db(verified_db, tmp_path, "older-builder.db")
    with sqlite3.connect(older) as conn:
        conn.execute(
            "UPDATE metadata SET value = '2' WHERE key = ?",
            (TERMS_BUILDER_VERSION_KEY,),
        )
    stale = _verify(older, "--require-current-builder")
    assert stale.returncode == 1
    assert f"{TERMS_BUILDER_VERSION_KEY} mismatch" in stale.stderr
    assert repr(TERMS_BUILDER_VERSION) in stale.stderr

    missing = _copy_db(verified_db, tmp_path, "missing-builder.db")
    with sqlite3.connect(missing) as conn:
        conn.execute(
            "DELETE FROM metadata WHERE key = ?",
            (TERMS_BUILDER_VERSION_KEY,),
        )
    absent = _verify(missing, "--require-current-builder")
    assert absent.returncode == 1
    assert f"{TERMS_BUILDER_VERSION_KEY} mismatch" in absent.stderr
