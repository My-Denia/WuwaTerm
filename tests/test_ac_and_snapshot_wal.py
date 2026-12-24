"""Differential Aho-Corasick parity tests and SQLite WAL snapshot regression tests."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from tests._product_test_helpers import clear_llm_env, make_terms_db, run_sqlite_probe
from wuwaterm.application import build_term_service, build_translator, dictionary_identity
from wuwaterm.builder import BuildError, build_database_atomic
from wuwaterm.cjk_span import crosses_cjk_word_boundary, single_character_name_context_ok
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.english_plural import plural_suffix_candidates as _plural_suffix_candidates
from wuwaterm.lookup import DictionarySnapshot, TermService
from wuwaterm.models import TermRecord
from wuwaterm.sentence import SentenceTranslator
from wuwaterm.term_matching import (
    TermSpan,
    TermSpanMatcher,
    exact_lockable_sources,
    has_latin_word_boundaries,
    spelling_candidates,
    select_term_spans,
)
from wuwaterm_api.app import create_app
from wuwaterm_api.auth import DeviceStore, SCOPE_META, SCOPE_TRANSLATE, TOKEN_SCHEME
from wuwaterm_api.settings import ApiSettings


def _ascii_word_boundaries_ok(text: str, start: int, end: int, source: str) -> bool:
    if source[0].isascii() and source[0].isalnum() and start > 0 and text[start - 1].isascii() and text[start - 1].isalnum():
        return False
    if source[-1].isascii() and source[-1].isalnum() and end < len(text) and text[end].isascii() and text[end].isalnum():
        return False
    return True


def _matched_span_ok(
    context_text: str,
    context_offset: int,
    start: int,
    end: int,
    spelling: str,
    official: tuple[str, str],
) -> bool:
    return (
        _ascii_word_boundaries_ok(context_text, context_offset + start, context_offset + end, spelling)
        and (spelling in official or has_latin_word_boundaries(context_text, context_offset + start, context_offset + end))
        and (len(spelling) > 1 or single_character_name_context_ok(context_text, context_offset + start, context_offset + end))
        and not crosses_cjk_word_boundary(context_text, context_offset + start, context_offset + end)
    )


def _naive_select_term_spans(
    text: str,
    lockable: tuple[tuple[str, tuple[str, str]], ...],
    context_text: str,
    context_offset: int,
    *,
    allow_plural_inflection: bool = False,
    nfkc_spellings: frozenset[str] = frozenset(),
    uninflected: frozenset[str] = frozenset(),
) -> list[TermSpan]:
    """Reference pre-Aho-Corasick per-surface ``text.find()`` selector."""
    spans: list[TermSpan] = []

    def _scan_surface(surface: str, official: tuple[str, str], order: int, pred) -> None:
        start = text.find(surface)
        while start != -1:
            end = start + len(surface)
            if pred(start, end):
                spans.append(TermSpan(start=start, end=end, source=surface, official=official, order=order))
            start = text.find(surface, start + 1)

    for order, (source, official) in enumerate(lockable):
        if source:
            _scan_surface(
                source,
                official,
                order,
                lambda s, e, src=source, off=official: _matched_span_ok(context_text, context_offset, s, e, src, off),
            )

    if nfkc_spellings:
        exact_bounds = {(span.start, span.end) for span in spans}
        for order, (source, official) in enumerate(lockable):
            for spelling in spelling_candidates(source):
                if spelling not in nfkc_spellings:
                    continue
                start = text.find(spelling)
                while start != -1:
                    end = start + len(spelling)
                    if (start, end) not in exact_bounds and _matched_span_ok(
                        context_text, context_offset, start, end, spelling, official
                    ):
                        spans.append(TermSpan(start=start, end=end, source=source, official=official, order=order))
                    start = text.find(spelling, start + 1)

    if allow_plural_inflection:
        exact_bounds = {(span.start, span.end) for span in spans}
        for order, (source, official) in enumerate(lockable):
            if source in uninflected or official[1] in uninflected:
                continue
            for suffix in _plural_suffix_candidates(source, official):
                inflected = source + suffix
                _scan_surface(
                    inflected,
                    official,
                    order,
                    lambda s, e, inf=inflected, src=source, off=official: (
                        (s, e) not in exact_bounds
                        and _ascii_word_boundaries_ok(context_text, context_offset + s, context_offset + e, inf)
                        and (src in off or has_latin_word_boundaries(context_text, context_offset + s, context_offset + e))
                        and (len(src) > 1 or single_character_name_context_ok(context_text, context_offset + s, context_offset + e))
                        and not crosses_cjk_word_boundary(context_text, context_offset + s, context_offset + e)
                    ),
                )

    selected: list[TermSpan] = []
    occupied: list[tuple[int, int]] = []
    for span in sorted(spans, key=lambda item: (-(item.end - item.start), item.order, item.start, item.source)):
        if any(span.start < end and start < span.end for start, end in occupied):
            continue
        selected.append(span)
        occupied.append((span.start, span.end))
    selected.sort(key=lambda item: item.start)
    return selected


def _locate_real_db() -> Path | None:
    root = Path(__file__).resolve().parents[1]
    candidates = [root / "data" / "cjk-census-3.7.db"]
    try:
        common_dir = subprocess.check_output(["git", "rev-parse", "--git-common-dir"], cwd=root, text=True).strip()
        if common_dir:
            candidates.append((root / common_dir).resolve().parent / "data" / "cjk-census-3.7.db")
    except (OSError, subprocess.SubprocessError):
        pass
    return next((p for p in candidates if p.is_file() and p.stat().st_size > 0), None)


def _item(source_id: str, zh: str, en: str, source_file: str = "wal_test.json") -> TermRecord:
    return TermRecord("item", source_file, source_id, f"Item_{source_id}", zh, en)


def _copy_with_mode(src: Path, dst: Path, mode: str = "WAL") -> Path:
    shutil.copy2(src, dst)
    with connect(dst) as conn:
        res = conn.execute(f"PRAGMA journal_mode={mode}").fetchone()
        assert res is not None and res[0].upper() == mode.upper()
        conn.commit()
    return dst


@contextlib.contextmanager
def _wal_writer(db_path: Path) -> Iterator[sqlite3.Connection]:
    writer = connect(db_path)
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        yield writer
    finally:
        writer.close()


def _wal_commit_records(db_path: Path, *records: TermRecord) -> None:
    with _wal_writer(db_path) as writer:
        insert_records(writer, records)
        writer.commit()


def _stat_tuple(path: Path) -> tuple[int, int, int, int, int]:
    st = os.stat(path)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _assert_other_process_busy(db_path: Path, sql: str = "BEGIN IMMEDIATE") -> None:
    rc, stderr = run_sqlite_probe(db_path, sql)
    assert rc != 0, f"other process unexpectedly succeeded: {sql}"
    assert "locked" in stderr.lower()


@contextlib.contextmanager
def _readonly_dir(directory: Path, file_path: Path | None = None) -> Iterator[None]:
    if file_path is not None:
        os.chmod(file_path, 0o444)
    os.chmod(directory, 0o555)
    try:
        yield
    finally:
        os.chmod(directory, 0o755)
        if file_path is not None:
            os.chmod(file_path, 0o644)


def _leave_hot_journal(
    target: Path, *, update_sql: str | tuple[str, ...], table: str = "dirty_spill", pad: str = "z", exit_code: int = 1
) -> Path:
    statements = (update_sql,) if isinstance(update_sql, str) else update_sql
    exec_updates = " ".join(f"c.execute({stmt!r});" for stmt in statements)
    script = (
        "import os, sqlite3, sys; "
        "c = sqlite3.connect(sys.argv[1], isolation_level=None); "
        "c.execute('PRAGMA journal_mode = DELETE'); "
        "c.execute('PRAGMA cache_size = 1'); "
        "c.execute('BEGIN IMMEDIATE'); "
        f"{exec_updates} "
        f"c.execute('CREATE TABLE {table}(pad TEXT)'); "
        f"c.executemany('INSERT INTO {table} VALUES (?)', [({pad!r} * 3000,) for _ in range(32)]); "
        f"os._exit({exit_code})"
    )
    proc = subprocess.run([sys.executable, "-c", script, str(target)], capture_output=True, text=True, check=False)
    assert proc.returncode == exit_code, proc.stderr
    journal = Path(f"{target}-journal")
    assert journal.exists() and journal.stat().st_size > 0
    return journal


def _install_fake_atomic_builder(
    monkeypatch, *, zh: str = "原子新词", en: str = "Atomic Replacement", commit: str = "atomic-replacement-commit"
) -> None:
    def fake_build_database(
        _data_dir: str | Path,
        db_path: str | Path,
        profile_name: str | None = None,
        *,
        check_cancelled: object = None,
    ) -> int:
        del profile_name, check_cancelled
        make_terms_db(
            Path(db_path),
            [_item("an-1", zh, en, "atomic_new.json")],
            metadata=[("schema_version", "2"), ("source_commit", commit), ("source_game_version", "3.8")],
        )
        return 1

    monkeypatch.setattr("wuwaterm.builder.build_database", fake_build_database)


def _track_ro_connects(monkeypatch, lookup_mod, target: Path) -> list[sqlite3.Connection]:
    real_connect_ro = lookup_mod._connect_readonly
    resolved = target.resolve(strict=False)
    opened: list[sqlite3.Connection] = []

    def tracking(path: Path) -> sqlite3.Connection:
        conn = real_connect_ro(path)
        if path.resolve(strict=False) == resolved:
            opened.append(conn)
        return conn

    monkeypatch.setattr(lookup_mod, "_connect_readonly", tracking)
    return opened


@pytest.mark.parametrize("allow_plural", [False, True])
@pytest.mark.parametrize("use_nfkc", [False, True])
def test_ac_select_term_spans_differential_boundary_and_priority_cases(allow_plural: bool, use_nfkc: bool):
    lockable: tuple[tuple[str, tuple[str, str]], ...] = (
        ("声骸", ("声骸", "Echo")),
        ("声骸技能", ("声骸技能", "Echo Skill")),
        ("技能", ("技能", "Skill")),
        ("椿", ("椿", "Camellya")),
        ("Star", ("星星", "Star")),
        ("Stars", ("群星", "Stars")),
        ("Echo", ("声骸", "Echo")),
        ("Resonator", ("共鸣者", "Resonator")),
        ("jinhsi", ("今汐", "Jinhsi")),
        ("élodie", ("艾洛迪", "Élodie")),
        ("ab", ("甲乙", "ab")),
        ("bab", ("乙甲乙", "bab")),
        ("🌊术语", ("海浪术语", "Wave Term")),
        ("术语", ("普通术语", "Term")),
        ("镜锁妄世，心照红尘", ("镜锁妄世，心照红尘", "Mirror Locked")),
        ("ﬁre", ("火焰", "fire")),
        ("fire", ("火", "fire")),
        ("Echo", ("重复声骸", "Duplicate Echo")),
    )
    nfkc_spellings = frozenset({"镜锁妄世,心照红尘", "fire"}) if use_nfkc else frozenset()
    matcher = TermSpanMatcher.build(lockable, nfkc_spellings=nfkc_spellings, include_plural=True, uninflected=frozenset())
    cases: list[tuple[str, str, int]] = [
        ("", "", 0),
        ("🌊使用声骸技能ababa✨🌊术语声骸", "🌊使用声骸技能ababa✨🌊术语声骸", 0),
        ("回声骸骨里没有声骸，但欢迎椿和红椿蕊。", "回声骸骨里没有声骸，但欢迎椿和红椿蕊。", 0),
        (
            "Star and Stars with Echoes, New Echoes, Resonators, Resonatorses, jinhsi, xjinhsi, élodie, xélodie.",
            "Star and Stars with Echoes, New Echoes, Resonators, Resonatorses, jinhsi, xjinhsi, élodie, xélodie.",
            0,
        ),
        ("镜锁妄世,心照红尘 and fire and ﬁre.", "镜锁妄世,心照红尘 and fire and ﬁre.", 0),
        ("Resonator", "Use Resonators now", 4),
        ("Echo", "New Echos here", 4),
        ("Echo", "Use Echo here", 4),
    ]
    for text, context_text, context_offset in cases:
        expected = _naive_select_term_spans(
            text, lockable, context_text, context_offset, allow_plural_inflection=allow_plural, nfkc_spellings=nfkc_spellings
        )
        assert (
            select_term_spans(
                text, lockable, context_text, context_offset, allow_plural_inflection=allow_plural, nfkc_spellings=nfkc_spellings, uninflected=frozenset()
            )
            == expected
        )
        assert (
            select_term_spans(
                text, lockable, context_text, context_offset, allow_plural_inflection=allow_plural, nfkc_spellings=nfkc_spellings, uninflected=frozenset(), matcher=matcher
            )
            == expected
        )


def test_ac_select_term_spans_differential_against_real_dictionary(sample_db):
    db_path = _locate_real_db() or sample_db
    translator = SentenceTranslator(db_path)
    bundle = translator.service.snapshot().lockable_snapshot()
    lockable = bundle.eligible_lockable
    exact_only = exact_lockable_sources(translator.service.entries())
    texts = [
        "今汐和守岸人在共鸣者测试中装备了声骸技能，给椿留下一份记录，同时避开回声骸骨与红椿蕊。",
        "Resonators equipped Echoes while Jinhsi and Shorekeeper reviewed Stars and Echo Skill interactions.",
        "🌊✨ 漂泊者、卡卡罗、安可与声骸共振；jinhsi 与 JINHSI，New Echoes 以及 Resonatorses。",
    ]
    for allow_plural in (False, True):
        for active_nfkc in (frozenset(), bundle.nfkc_spellings):
            for text in texts:
                expected = _naive_select_term_spans(
                    text,
                    lockable,
                    text,
                    0,
                    allow_plural_inflection=allow_plural,
                    nfkc_spellings=active_nfkc,
                    uninflected=bundle.uninflected_sources,
                )
                assert (
                    select_term_spans(
                        text, lockable, text, 0, allow_plural_inflection=allow_plural, nfkc_spellings=active_nfkc, uninflected=bundle.uninflected_sources, matcher=bundle.matcher
                    )
                    == expected
                )
    for text in texts:
        assert select_term_spans(text, exact_only, text, 0, uninflected=bundle.uninflected_sources) == _naive_select_term_spans(text, exact_only, text, 0)


def test_wal_commit_with_unchanged_main_stat_refreshes_all_paths_and_isolates_inflight(
    monkeypatch, tmp_path: Path, sample_db: Path
):
    """Zero-network SQLite WAL regression: unchanged main-file stat must invalidate all caches."""
    clear_llm_env(monkeypatch)
    wal_db = _copy_with_mode(sample_db, tmp_path / "wal-unified.db")
    service = build_term_service(wal_db)
    translator = build_translator(wal_db, service=service)
    standalone_translator = SentenceTranslator(wal_db)

    device_db = tmp_path / "devices.db"
    store = DeviceStore(device_db)
    secret = "wal-test-secret-0123456789abcdef"
    device = store.issue("wal-test-device", [SCOPE_META, SCOPE_TRANSLATE], secret=secret)
    token = f"{TOKEN_SCHEME}.{device.device_id}.{secret}"
    app = create_app(ApiSettings(db_path=wal_db, device_db_path=device_db), device_store=store, term_service=service, translator=translator)

    async def get_dictionary() -> dict[str, object]:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api.test") as client:
            resp = await client.get("/v1/dictionary", headers={"Authorization": f"Bearer {token}"})
            assert resp.status_code == 200, resp.text
            return resp.json()

    dict_before = asyncio.run(get_dictionary())
    identity_before = dictionary_identity(service)
    assert dict_before["revision"] == identity_before.revision
    assert service.dictionary_identity() == identity_before
    assert service._version_conn is None
    assert all(c.entry.zh != "星尘魔核" for c in service.lookup("xingchenmohe").candidates)
    assert service.lookup("shenghai").best is not None
    assert translator.lock_terms("请携带星尘魔核进入副本。").locks == ()
    assert standalone_translator.lock_terms("请携带星尘魔核进入副本。").locks == ()

    inflight_snapshot: DictionarySnapshot = service.snapshot()
    inflight_lockable = inflight_snapshot.lockable_snapshot()
    inflight_exact_surfaces = frozenset(inflight_snapshot.exact_index)
    inflight_identity = inflight_snapshot.dictionary_identity
    main_stat_before = _stat_tuple(wal_db)

    with _wal_writer(wal_db) as writer:
        insert_records(writer, [_item("990001", "星尘魔核", "Stardust Core", "BinData/item/wal_test.json")])
        writer.commit()

        assert _stat_tuple(wal_db) == main_stat_before, "main DB file stat changed unexpectedly; test must exercise uncheckpointed WAL"
        assert Path(f"{wal_db}-wal").stat().st_size > 0

        dict_after = asyncio.run(get_dictionary())
        identity_after = dictionary_identity(service)
        assert dict_after["revision"] == identity_after.revision != dict_before["revision"]
        assert dict_after["term_count"] == int(dict_before["term_count"]) + 1  # type: ignore[arg-type]

        fuzzy_after = service.lookup("xingchenmohe")
        assert fuzzy_after.best is not None and (fuzzy_after.best.entry.zh, fuzzy_after.best.entry.en) == ("星尘魔核", "Stardust Core")
        exact_after = service.lookup_exact("星尘魔核")
        assert exact_after.exact is True and exact_after.best is not None and exact_after.best.entry.en == "Stardust Core"

        for t in (translator, standalone_translator):
            locked = t.lock_terms("请携带星尘魔核进入副本。")
            assert locked.restore(locked.locked_text) == "请携带Stardust Core进入副本。"

        assert service.snapshot() is not inflight_snapshot
        assert inflight_snapshot.dictionary_identity == inflight_identity
        assert inflight_snapshot.term_count == len(inflight_snapshot.entries)
        assert "星尘魔核" not in inflight_exact_surfaces
        assert "星尘魔核" in service.snapshot().exact_index
        assert all(entry.zh != "星尘魔核" for entry in inflight_snapshot.entries)
        assert inflight_snapshot.lockable_snapshot() is inflight_lockable
        assert all(src != "星尘魔核" for src, _ in inflight_lockable.eligible_lockable)

    service.close()
    standalone_translator.service.close()


def test_two_term_services_atomic_wal_db_replacement_does_not_corrupt_new_db(tmp_path: Path, sample_db: Path):
    """Two TermServices reading a WAL DB must not corrupt an atomically replaced DB."""
    live_db = _copy_with_mode(sample_db, tmp_path / "live.db")
    svc_a, svc_b = TermService(live_db), TermService(live_db)

    with _wal_writer(live_db) as old_writer:
        insert_records(old_writer, [_item("old-1", "旧库词条", "Old WAL Term", "old_wal.json")])
        old_writer.commit()
        assert svc_a.lookup_exact("旧库词条").exact is True
        assert svc_b.lookup_exact("旧库词条").exact is True
        old_rev = svc_a.dictionary_identity().revision

    candidate = make_terms_db(
        tmp_path / "candidate.db",
        [_item("new-1", "新库词条", "Fresh Replaced Term", "new_db.json")],
        metadata=[("schema_version", "2"), ("source_commit", "replacement-commit"), ("source_game_version", "3.8")],
    )
    os.replace(candidate, live_db)

    try:
        for svc in (svc_a, svc_b):
            assert svc.lookup_exact("新库词条").exact is True
            assert svc.lookup_exact("旧库词条").exact is False
        assert svc_a.dictionary_identity().revision == svc_b.dictionary_identity().revision != old_rev
    finally:
        svc_a.close()
        svc_b.close()

    with sqlite3.connect(live_db) as verify_conn:
        assert verify_conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert verify_conn.execute("SELECT zh, en FROM terms").fetchall() == [("新库词条", "Fresh Replaced Term")]


def test_asgi_lifespan_exit_leaves_no_open_sqlite_handles_for_wal_mode_switch(monkeypatch, tmp_path: Path, sample_db: Path):
    """After ASGI lifespan shutdown, no open SQLite handle may block PRAGMA journal_mode=DELETE."""
    clear_llm_env(monkeypatch)
    wal_db = _copy_with_mode(sample_db, tmp_path / "lifespan-wal.db")
    device_db = tmp_path / "devices.db"
    store = DeviceStore(device_db)
    secret = "lifespan-test-secret-0123456789abcdef"
    device = store.issue("lifespan-device", [SCOPE_META, SCOPE_TRANSLATE], secret=secret)
    headers = {"Authorization": f"Bearer {TOKEN_SCHEME}.{device.device_id}.{secret}"}
    app = create_app(ApiSettings(db_path=wal_db, device_db_path=device_db), device_store=store)
    with TestClient(app) as client:
        assert client.get("/v1/dictionary", headers=headers).status_code == 200
        assert client.get("/v1/terms", params={"q": "声骸"}, headers=headers).status_code == 200

    with sqlite3.connect(wal_db, timeout=0.0) as conn:
        switched = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        assert switched is not None and switched[0].lower() == "delete"


def test_review_snapshot_metadata_mutation_does_not_pollute_cache(sample_db: Path):
    """Mutating metadata on one review_snapshot() must never pollute subsequent reads."""
    service = TermService(sample_db)
    snap1 = service.review_snapshot()
    original_commit = snap1.metadata.get("source_commit")
    snap1.metadata["source_commit"] = "poisoned-commit"
    snap1.metadata["injected_key"] = "bad"

    snap2 = service.review_snapshot()
    assert snap2.metadata.get("source_commit") == original_commit
    assert "injected_key" not in snap2.metadata
    assert service.metadata().get("source_commit") == original_commit
    assert "injected_key" not in service.metadata()
    assert service.dictionary_identity().source_commit == original_commit


def test_review_snapshot_reads_a_side_table_only_change(tmp_path: Path):
    """A zh-Hant-only commit refreshes the snapshot without moving metadata."""
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (
            TermRecord(
                "item",
                "fixture.json",
                "echo",
                "echo",
                "声骸",
                "Echo",
                localizations=(("zh-Hant", "聲骸"), ("ja", "音骸")),
            ),
        ),
    )
    service = TermService(db_path)
    try:
        first = service.snapshot()
        first_review = service.review_snapshot()
        first_revision = first.zh_hant_revision
        metadata = dict(first.metadata)
        assert first_revision is not None
        assert [row[1] for row in first_review.zh_hant_surfaces] == ["聲骸"]

        with connect(db_path) as writer:
            writer.execute(
                "UPDATE term_localizations SET surface = '聲駭', "
                "normalized = '聲駭' WHERE lang = 'zh-Hant'"
            )
            writer.commit()

        second = service.snapshot()
        second_review = service.review_snapshot()
        assert second is not first
        assert dict(second.metadata) == metadata
        assert second.zh_hant_revision != first_revision
        assert [row[1] for row in second_review.zh_hant_surfaces] == ["聲駭"]
        # The snapshot a request already holds stays isolated.
        assert first.zh_hant_revision == first_revision
        assert [row[1] for row in first_review.zh_hant_surfaces] == ["聲骸"]

        with connect(db_path) as writer:
            writer.execute(
                "UPDATE term_localizations SET surface = 'エコー', "
                "normalized = 'エコー' WHERE lang = 'ja'"
            )
            writer.commit()
        assert service.snapshot().zh_hant_revision == second.zh_hant_revision
    finally:
        service.close()


def test_wal_side_table_only_change_is_visible_to_new_reads(tmp_path: Path):
    """WAL readers see a new zh-Hant commit; the old snapshot does not move."""
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (
            TermRecord(
                "item",
                "fixture.json",
                "echo",
                "echo",
                "声骸",
                "Echo",
                localizations=(("zh-Hant", "聲骸"),),
            ),
        ),
    )
    wal_db = _copy_with_mode(db_path, tmp_path / "wal.db")
    service = TermService(wal_db)
    try:
        first = service.snapshot()
        first_revision = first.zh_hant_revision
        assert first_revision is not None
        with _wal_writer(wal_db) as writer:
            writer.execute(
                "UPDATE term_localizations SET surface = '聲駭', "
                "normalized = '聲駭' WHERE lang = 'zh-Hant'"
            )
            writer.commit()
        second = service.snapshot()
        assert second.zh_hant_revision != first_revision
        assert first.zh_hant_revision == first_revision
    finally:
        service.close()


def test_atomic_replacement_refreshes_zh_hant_snapshot(tmp_path: Path):
    """A replaced database file is a new inode: the Hant view follows it."""
    db_path = make_terms_db(
        tmp_path / "terms.db",
        (
            TermRecord(
                "item",
                "fixture.json",
                "echo",
                "echo",
                "声骸",
                "Echo",
                localizations=(("zh-Hant", "聲骸"),),
            ),
        ),
    )
    service = TermService(db_path)
    try:
        first = service.snapshot()
        first_revision = first.zh_hant_revision
        assert first_revision is not None

        replacement = tmp_path / "replacement.db"
        shutil.copy2(db_path, replacement)
        with connect(replacement) as writer:
            writer.execute(
                "UPDATE term_localizations SET surface = '聲駭', "
                "normalized = '聲駭' WHERE lang = 'zh-Hant'"
            )
            writer.commit()
        os.replace(replacement, db_path)

        second = service.snapshot()
        assert second is not first
        assert second.zh_hant_revision != first_revision
        assert first.zh_hant_revision == first_revision
    finally:
        service.close()


def test_exact_lookup_tie_breaking_matches_sqlite_id_order_for_shared_en_surface(tmp_path: Path):
    """Tied exact candidates sharing English surface preserve SQLite id ASC order."""
    tie_db = tmp_path / "tie-order.db"
    with connect(tie_db) as conn:
        initialize(conn)
        conn.execute("INSERT INTO metadata(key, value) VALUES ('schema_version', '2')")
        conn.executemany(
            "INSERT INTO terms(id, category, source_file, source_id, text_key, zh, en, zh_norm, en_norm, pinyin, pinyin_abbrev, priority) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "resonator", "RoleInfo.json", "shared-id", "k1", "长离", "Shared Hero", "长离", "sharedhero", "changli", "cl", 1),
                (2, "resonator", "RoleInfo.json", "shared-id", "k2", "今汐", "Shared Hero", "今汐", "sharedhero", "jinxi", "jx", 1),
            ],
        )
        conn.commit()
        sql_order = [
            row["zh"]
            for row in conn.execute(
                "SELECT zh FROM terms WHERE zh_norm = ? OR en_norm = ? ORDER BY priority, length(zh), category, source_file, source_id",
                ("sharedhero", "sharedhero"),
            ).fetchall()
        ]
    assert sql_order == ["长离", "今汐"]
    result = TermService(tie_db).lookup_exact("Shared Hero", limit=10)
    assert result.exact is True
    assert [cand.entry.zh for cand in result.candidates] == ["长离", "今汐"]


def test_wal_visibility_window_does_not_cache_stale_snapshot_before_shm_commit(tmp_path: Path, sample_db: Path):
    """Non-empty -wal bypasses caching so WAL visibility windows can never pin stale data."""
    wal_db = _copy_with_mode(sample_db, tmp_path / "wal-window.db")
    service = TermService(wal_db)
    with _wal_writer(wal_db) as writer:
        insert_records(writer, [_item("w1", "窗口初始词", "Window Initial", "win.json")])
        writer.commit()
        assert service.lookup_exact("窗口初始词").exact is True
        rev_v1 = service.dictionary_identity().revision
        wal_path = Path(f"{wal_db}-wal")
        assert wal_path.stat().st_size > 0 and service._snapshot_cache is None

        wal_before = wal_path.read_bytes()
        with open(wal_path, "ab") as wal_handle:
            wal_handle.write(b"\x00" * 4120)
        try:
            assert service.dictionary_identity().revision == rev_v1
            assert service._snapshot_cache is None
        finally:
            wal_path.write_bytes(wal_before)

        insert_records(writer, [_item("w2", "窗口新词", "Window Committed", "win.json")])
        writer.commit()
        assert service.lookup_exact("窗口新词").exact is True
        assert service.dictionary_identity().revision != rev_v1
    service.close()


@pytest.mark.parametrize("journal_mode", ["DELETE", "WAL"])
def test_cross_process_write_lock_preserved_across_queries_close_and_gc(tmp_path: Path, sample_db: Path, journal_mode: str):
    """TermService queries, close(), and GC must never release another in-process write lock."""
    db_path = _copy_with_mode(sample_db, tmp_path / f"lock-{journal_mode.lower()}.db", journal_mode)
    writer = sqlite3.connect(db_path, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE terms SET en = en WHERE id = (SELECT MIN(id) FROM terms)")
        _assert_other_process_busy(db_path)

        service = TermService(db_path)
        if journal_mode != "WAL":
            _ = service._identity()
        assert service.lookup_exact("声骸").exact is True
        assert service.dictionary_identity().term_count > 0
        _assert_other_process_busy(db_path)

        service.close()
        _assert_other_process_busy(db_path)
        del service
        gc.collect()
        _assert_other_process_busy(db_path)
    finally:
        if writer.in_transaction:
            writer.execute("ROLLBACK")
        writer.close()


def test_stale_nonempty_wal_atomic_replace_never_corrupts_new_db_bytes(tmp_path: Path, sample_db: Path):
    """?mode=ro never writes old WAL pages into an atomically replaced DB; clean checkpoint swaps cleanly."""
    live_db = _copy_with_mode(sample_db, tmp_path / "stale-wal-replace.db")
    pinned_reader = connect(live_db)
    pinned_reader.execute("BEGIN")
    pinned_reader.execute("SELECT COUNT(*) FROM terms").fetchone()
    _wal_commit_records(live_db, _item("o1", "旧尾词条", "Old Tail Term", "old.json"))
    assert Path(f"{live_db}-wal").stat().st_size > 0

    candidate = make_terms_db(
        tmp_path / "clean-candidate.db",
        [_item("c1", "干净新词", "Clean Replacement", "clean.json")],
        metadata=[("schema_version", "2")],
    )
    expected_sha = hashlib.sha256(candidate.read_bytes()).hexdigest()
    os.replace(candidate, live_db)

    service = TermService(live_db)
    try:
        _ = service.lookup_exact("干净新词")
        _ = service.dictionary_identity()
    finally:
        service.close()
        pinned_reader.close()
    assert hashlib.sha256(live_db.read_bytes()).hexdigest() == expected_sha

    promo_db = _copy_with_mode(sample_db, tmp_path / "promo.db")
    _wal_commit_records(promo_db, _item("po1", "旧升级词", "Old Promo Term", "p_old.json"))
    promo_svc = TermService(promo_db)
    assert promo_svc.lookup_exact("旧升级词").exact is True
    with connect(promo_db) as ckpt:
        ckpt.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

    promo_cand = make_terms_db(
        tmp_path / "promo-candidate.db",
        [_item("pn1", "新升级词", "New Promo Term", "p_new.json")],
        metadata=[("schema_version", "2")],
    )
    os.replace(promo_cand, promo_db)
    assert promo_svc.lookup_exact("新升级词").exact is True
    assert promo_svc.lookup_exact("旧升级词").exact is False
    promo_svc.close()

    ro_dir = tmp_path / "ro-dir"
    ro_dir.mkdir()
    ro_db = ro_dir / "ro.db"
    shutil.copy2(promo_db, ro_db)
    with _readonly_dir(ro_dir, ro_db):
        ro_svc = TermService(ro_db)
        assert ro_svc.lookup_exact("新升级词").exact is True
        ro_svc.close()


def test_delete_mode_coarse_timestamp_same_size_inplace_update_invalidates_cache(
    monkeypatch, tmp_path: Path, sample_db: Path
):
    """Coarse whole-second timestamps stay cached in DELETE mode and still invalidate on same-second in-place UPDATE."""
    db_path = tmp_path / "coarse-delete.db"
    shutil.copy2(sample_db, db_path)
    whole_sec_ns = int(os.stat(db_path).st_mtime) * 1_000_000_000
    os.utime(db_path, ns=(whole_sec_ns, whole_sec_ns))
    frozen_stat = os.stat(db_path)

    from wuwaterm import lookup as lookup_mod

    real_stat_tuple = lookup_mod._stat_tuple
    monkeypatch.setattr(
        lookup_mod,
        "_stat_tuple",
        lambda path: (frozen_stat.st_dev, frozen_stat.st_ino, frozen_stat.st_size, whole_sec_ns, whole_sec_ns)
        if path == db_path.resolve(strict=False)
        else real_stat_tuple(path),
    )

    service = TermService(db_path)
    snap_before = service.snapshot()
    before_id = service.dictionary_identity()
    before_exact = service.lookup_exact("声骸")
    assert before_exact.best is not None and before_exact.best.entry.en == "Echo"
    assert service._snapshot_cache is snap_before and service.snapshot() is snap_before

    with connect(db_path) as w:
        w.execute("UPDATE terms SET en = ?, en_norm = ? WHERE zh = ?", ("Ech0", "ech0", "声骸"))
        w.commit()

    assert service.dictionary_identity().revision != before_id.revision
    assert service._snapshot_cache is not snap_before
    after_exact = service.lookup_exact("声骸")
    assert after_exact.best is not None and after_exact.best.entry.en == "Ech0"
    service.close()


@pytest.mark.parametrize("run_analyze", [False, True])
def test_exact_lookup_cross_index_tie_is_plan_independent(tmp_path: Path, run_analyze: bool):
    """Exact lookup pins row id order for rows the retired statement left tied.

    ``Foo`` matches row 2 through ``zh_norm``/``en_norm`` and row 1 through
    ``en_norm``, and both rows tie on every ``ORDER BY`` key, so the old
    statement answered from whichever plan SQLite picked: the two-index OR
    union returned the ``zh_norm`` hit first, while an ANALYZE-assisted scan
    returned table order. The snapshot index holds one deterministic order,
    row id, in both modes.
    """
    tie_db = tmp_path / f"cross-index-tie-{run_analyze}.db"
    with connect(tie_db) as conn:
        initialize(conn)
        conn.execute("INSERT INTO metadata(key, value) VALUES ('schema_version', '2')")
        conn.executemany(
            "INSERT INTO terms(id, category, source_file, source_id, text_key, zh, en, zh_norm, en_norm, pinyin, pinyin_abbrev, priority) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "term", "a.json", "s1", "k1", "甲乙", "Foo", "甲乙", "foo", "jiayi", "jy", 5),
                (2, "term", "a.json", "s1", "k2", "fo", "Foo", "foo", "foo", "fo", "f", 5),
            ],
        )
        conn.commit()
        if run_analyze:
            conn.execute("ANALYZE")
            conn.commit()

    service = TermService(tie_db)
    result = service.lookup_exact("Foo", limit=10)
    assert result.exact is True
    assert [(c.entry.id, c.entry.zh) for c in result.candidates] == [
        (1, "甲乙"),
        (2, "fo"),
    ]
    service.close()


def test_build_database_atomic_checkpoints_wal_and_fails_closed_when_reader_blocks(
    monkeypatch, tmp_path: Path, sample_db: Path
):
    """build_database_atomic drains WAL before os.replace and fails closed if a reader blocks."""
    _install_fake_atomic_builder(monkeypatch)
    blocked_target = _copy_with_mode(sample_db, tmp_path / "blocked-wal.db")
    _wal_commit_records(blocked_target, _item("ow-1", "旧阻断词", "Old Blocked Term", "old_wal.json"))

    pinned_reader = connect(blocked_target)
    try:
        pinned_reader.execute("BEGIN")
        assert pinned_reader.execute("SELECT COUNT(*) FROM terms").fetchone()[0] > 0
        _wal_commit_records(blocked_target, _item("ow-2", "旧未刷词", "Old Uncheckpointed Term", "old_wal.json"))
        assert Path(f"{blocked_target}-wal").stat().st_size > 0

        with pytest.raises(BuildError, match="wal_checkpoint|active WAL|active database|locked"):
            build_database_atomic(tmp_path, blocked_target)

        assert not list(tmp_path.glob(f".{blocked_target.name}.*.tmp"))
        check_svc = TermService(blocked_target)
        try:
            assert check_svc.lookup_exact("旧未刷词").exact is True
            assert check_svc.lookup_exact("原子新词").exact is False
        finally:
            check_svc.close()

        unblocked_target = tmp_path / "unblocked-wal.db"
        shutil.copy2(blocked_target, unblocked_target)
        shutil.copy2(Path(f"{blocked_target}-wal"), Path(f"{unblocked_target}-wal"))
    finally:
        pinned_reader.close()

    assert Path(f"{unblocked_target}-wal").stat().st_size > 0
    existing_svc = TermService(unblocked_target)
    try:
        assert existing_svc.lookup_exact("旧未刷词").exact is True
        assert build_database_atomic(tmp_path, unblocked_target) == 1
        assert not Path(f"{unblocked_target}-wal").exists()
        assert not Path(f"{unblocked_target}-shm").exists()
        assert not list(tmp_path.glob(f".{unblocked_target.name}.*.tmp"))
        assert existing_svc.lookup_exact("原子新词").exact is True
        assert existing_svc.lookup_exact("旧未刷词").exact is False
        assert existing_svc.dictionary_identity().source_commit == "atomic-replacement-commit"
    finally:
        existing_svc.close()

    with sqlite3.connect(unblocked_target) as verify_conn:
        assert verify_conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert verify_conn.execute("SELECT zh, en FROM terms").fetchall() == [("原子新词", "Atomic Replacement")]


def test_same_subsecond_tick_equal_length_metadata_and_terms_update_invalidates_cache(
    monkeypatch, tmp_path: Path, sample_db: Path
):
    """Same-subsecond-tick equal-length metadata or terms updates must invalidate cached snapshots."""
    db_path = tmp_path / "subsec-probe.db"
    shutil.copy2(sample_db, db_path)
    frozen = os.stat(db_path)
    subsec_ns = int(frozen.st_mtime) * 1_000_000_000 + 123_456_789

    from wuwaterm import lookup as lookup_mod

    real_stat_tuple = lookup_mod._stat_tuple
    monkeypatch.setattr(
        lookup_mod,
        "_stat_tuple",
        lambda path: (frozen.st_dev, frozen.st_ino, frozen.st_size, subsec_ns, subsec_ns)
        if path == db_path.resolve(strict=False)
        else real_stat_tuple(path),
    )

    service = TermService(db_path)
    try:
        snap1 = service.snapshot()
        id1 = service.dictionary_identity()
        assert service._snapshot_cache is snap1 and service.dictionary_identity() is id1

        old_commit = service.metadata().get("source_commit")
        assert old_commit
        replacement_commit = ("f" if old_commit[0] != "f" else "0") + old_commit[1:]
        assert len(replacement_commit) == len(old_commit)

        with connect(db_path) as w:
            w.execute("UPDATE metadata SET value = ? WHERE key = 'source_commit'", (replacement_commit,))
            w.commit()

        snap2 = service.snapshot()
        assert snap2 is not snap1 and service._snapshot_cache is snap2
        assert service.metadata()["source_commit"] == replacement_commit
        assert service.dictionary_identity().source_commit == replacement_commit
        assert service.review_snapshot().metadata["source_commit"] == replacement_commit

        with connect(db_path) as w:
            insert_records(w, [_item("ss-1", "子秒新词", "Subsecond Term", "subsec.json")])
            w.commit()

        snap3 = service.snapshot()
        assert snap3 is not snap2 and service._snapshot_cache is snap3
        id3 = service.dictionary_identity()
        assert id3.term_count == id1.term_count + 1 and id3.revision != id1.revision
        assert service.review_snapshot().term_count == id1.term_count + 1
        exact = service.lookup_exact("子秒新词")
        assert exact.exact is True and exact.best is not None and exact.best.entry.en == "Subsecond Term"
    finally:
        service.close()


def test_build_database_atomic_preserves_in_process_delete_write_lock(monkeypatch, tmp_path: Path, sample_db: Path):
    """build_database_atomic must fail closed and never release another in-process DELETE write lock."""
    _install_fake_atomic_builder(monkeypatch)
    target = tmp_path / "delete-locked.db"
    shutil.copy2(sample_db, target)

    writer = sqlite3.connect(target, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE terms SET en = en WHERE id = (SELECT MIN(id) FROM terms)")
        _assert_other_process_busy(target)

        with pytest.raises(BuildError, match="active database|locked"):
            build_database_atomic(tmp_path, target)

        assert not list(tmp_path.glob(f".{target.name}.*.tmp"))
        _assert_other_process_busy(target)
    finally:
        if writer.in_transaction:
            writer.execute("ROLLBACK")
        writer.close()


def test_build_database_atomic_holds_exclusive_lock_through_replace_and_rejects_orphan_wal(
    monkeypatch, tmp_path: Path, sample_db: Path
):
    """Exclusive lock stays held across os.replace and missing-target orphaned non-empty WAL fails closed."""
    _install_fake_atomic_builder(monkeypatch)
    target = _copy_with_mode(sample_db, tmp_path / "replace-mutex.db")

    from wuwaterm import builder as builder_mod

    real_replace = os.replace
    probe_results: list[tuple[int, str]] = []

    def intercepted_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst) == target:
            probe_results.append(run_sqlite_probe(target, "PRAGMA journal_mode = WAL"))
        real_replace(src, dst)

    monkeypatch.setattr(builder_mod.os, "replace", intercepted_replace)

    assert build_database_atomic(tmp_path, target) == 1
    assert len(probe_results) == 1 and probe_results[0][0] != 0 and "locked" in probe_results[0][1].lower()
    assert not Path(f"{target}-wal").exists() and not Path(f"{target}-shm").exists()

    orphan_target = tmp_path / "orphan-missing.db"
    orphan_wal = Path(f"{orphan_target}-wal")
    orphan_wal.write_bytes(b"orphaned-wal-frames" * 16)
    with pytest.raises(BuildError, match="non-empty WAL sidecar"):
        build_database_atomic(tmp_path, orphan_target)
    assert not orphan_target.exists() and orphan_wal.exists()
    assert not list(tmp_path.glob(f".{orphan_target.name}.*.tmp"))

    orphan_wal.write_bytes(b"")
    Path(f"{orphan_target}-shm").write_bytes(b"")
    assert build_database_atomic(tmp_path, orphan_target) == 1
    assert orphan_target.exists() and not orphan_wal.exists() and not Path(f"{orphan_target}-shm").exists()


def test_same_subsecond_tick_equal_length_terms_inplace_update_invalidates_cache(tmp_path: Path, sample_db: Path):
    """Equal-length in-place UPDATE terms with frozen sub-second mtime/ctime must invalidate cache."""
    db_path = tmp_path / "subsec-inplace-terms.db"
    shutil.copy2(sample_db, db_path)
    subsec_ns = int(os.stat(db_path).st_mtime) * 1_000_000_000 + 234_567_891
    os.utime(db_path, ns=(subsec_ns, subsec_ns))

    service = TermService(db_path)
    try:
        snap_before = service.snapshot()
        assert service._snapshot_cache is snap_before and service._version_conn is not None
        id_before = service.dictionary_identity()
        rev_before = service.review_snapshot()
        meta_before = service.metadata()
        count_before = service.term_count()
        assert service.lookup_exact("声骸").best.entry.en == "Echo"  # type: ignore[union-attr]

        size_before = os.stat(db_path).st_size
        with sqlite3.connect(db_path) as check_conn:
            max_id_before = check_conn.execute("SELECT MAX(id) FROM terms").fetchone()[0]

        with connect(db_path) as w:
            w.execute("UPDATE terms SET en = 'Ech0', en_norm = 'ech0' WHERE en = 'Echo'")
            w.commit()
        os.utime(db_path, ns=(subsec_ns, subsec_ns))

        assert os.stat(db_path).st_size == size_before
        with sqlite3.connect(db_path) as check_conn:
            assert check_conn.execute("SELECT COUNT(*) FROM terms").fetchone()[0] == count_before
            assert check_conn.execute("SELECT MAX(id) FROM terms").fetchone()[0] == max_id_before

        assert service.lookup_exact("声骸").best.entry.en == "Ech0"  # type: ignore[union-attr]
        snap_after = service.snapshot()
        assert snap_after is not snap_before
        assert any(e.zh == "声骸" and e.en == "Ech0" for e in snap_after.entries)
        rev_after = service.review_snapshot()
        assert rev_after.revision != rev_before.revision
        assert any(e.zh == "声骸" and e.en == "Ech0" for e in rev_after.entries)
        id_after = service.dictionary_identity()
        assert id_after.revision != id_before.revision and id_after.term_count == count_before
        assert service.metadata() == meta_before
    finally:
        service.close()


def test_idle_term_service_in_delete_mode_does_not_block_atomic_replace_exclusive_or_wal(
    monkeypatch, tmp_path: Path, sample_db: Path
):
    """Idle DELETE-mode TermService must never block BEGIN EXCLUSIVE, WAL switch, or build_database_atomic."""
    _install_fake_atomic_builder(monkeypatch)
    db_a = tmp_path / "idle-a.db"
    shutil.copy2(sample_db, db_a)
    svc_a = TermService(db_a)
    try:
        snap_a = svc_a.snapshot()
        assert svc_a._snapshot_cache is snap_a and svc_a._version_conn is not None
        with contextlib.closing(sqlite3.connect(db_a, timeout=0.0, isolation_level=None)) as excl:
            excl.execute("PRAGMA locking_mode = EXCLUSIVE")
            excl.execute("BEGIN EXCLUSIVE")
            excl.execute("COMMIT")
        with contextlib.closing(sqlite3.connect(db_a, timeout=0.0, isolation_level=None)) as wal_conn:
            mode = wal_conn.execute("PRAGMA journal_mode = WAL").fetchone()
            assert mode is not None and mode[0].lower() == "wal"
        assert svc_a.dictionary_identity().term_count > 0
        assert svc_a._version_conn is None
    finally:
        svc_a.close()

    db_b = tmp_path / "idle-b.db"
    shutil.copy2(sample_db, db_b)
    svc_b = TermService(db_b)
    try:
        snap_b = svc_b.snapshot()
        assert svc_b._snapshot_cache is snap_b and svc_b._version_conn is not None
        assert build_database_atomic(tmp_path, db_b) == 1
        assert svc_b.lookup_exact("原子新词").exact is True
        assert svc_b.dictionary_identity().source_commit == "atomic-replacement-commit"
    finally:
        svc_b.close()


def test_build_database_atomic_close_never_unlinks_new_db_rollback_journal(monkeypatch, tmp_path: Path, sample_db: Path):
    """Switching old conn to journal_mode=MEMORY before os.replace protects a new DB's -journal."""
    _install_fake_atomic_builder(monkeypatch)
    target = tmp_path / "journal-isolated.db"
    shutil.copy2(sample_db, target)

    from wuwaterm import builder as builder_mod

    real_fsync_dir = builder_mod._fsync_dir
    journal_path = Path(f"{target}-journal")
    journal_created_before_close = False

    def intercepted_fsync_dir(directory: Path) -> None:
        nonlocal journal_created_before_close
        real_fsync_dir(directory)
        if directory == target.parent and target.exists():
            _leave_hot_journal(
                target,
                update_sql="UPDATE terms SET en = 'UncommittedCrash' WHERE zh = '原子新词'",
                table="crash_spill",
                pad="x",
                exit_code=0,
            )
            journal_created_before_close = True

    monkeypatch.setattr(builder_mod, "_fsync_dir", intercepted_fsync_dir)

    assert build_database_atomic(tmp_path, target) == 1
    assert journal_created_before_close is True and journal_path.exists() and journal_path.stat().st_size > 0

    with sqlite3.connect(target) as verify_conn:
        assert verify_conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert verify_conn.execute("SELECT zh, en FROM terms").fetchall() == [("原子新词", "Atomic Replacement")]
        tables = {r[0] for r in verify_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "crash_spill" not in tables


def test_missing_db_closes_and_releases_version_conn_on_pre_and_post_stat_failure(
    monkeypatch, tmp_path: Path, sample_db: Path
):
    """When the DB file disappears before pre-stat or post-stat, TermService leaks no handle/fd."""
    from wuwaterm import lookup as lookup_mod

    def open_fds_referencing(filename: str) -> list[str]:
        proc_fd = Path("/proc/self/fd")
        if not proc_fd.is_dir():
            return []
        matches = []
        for entry in proc_fd.iterdir():
            with contextlib.suppress(OSError):
                target = os.readlink(entry)
                if filename in target:
                    matches.append(target)
        return matches

    db_pre = tmp_path / "vanish-pre.db"
    shutil.copy2(sample_db, db_pre)
    svc_pre = TermService(db_pre)
    snap_pre = svc_pre.snapshot()
    assert svc_pre._snapshot_cache is snap_pre and svc_pre._version_conn is not None
    db_pre.unlink()
    with pytest.raises(FileNotFoundError):
        svc_pre.snapshot()
    assert svc_pre._version_conn is None and svc_pre._snapshot_cache is None
    assert open_fds_referencing(db_pre.name) == []

    db_post = tmp_path / "vanish-post.db"
    shutil.copy2(sample_db, db_post)
    resolved_post = db_post.resolve(strict=False)
    opened_conns = _track_ro_connects(monkeypatch, lookup_mod, db_post)
    real_stat_tuple = lookup_mod._stat_tuple
    post_stat_calls = 0

    def vanish_on_post_stat(path: Path) -> tuple[int, int, int, int, int]:
        nonlocal post_stat_calls
        if path == resolved_post:
            post_stat_calls += 1
            if post_stat_calls == 2 and db_post.exists():
                db_post.unlink()
        return real_stat_tuple(path)

    monkeypatch.setattr(lookup_mod, "_stat_tuple", vanish_on_post_stat)

    svc_post = TermService(db_post)
    with pytest.raises(FileNotFoundError):
        svc_post.snapshot()
    assert post_stat_calls == 2 and len(opened_conns) == 1
    assert svc_post._version_conn is None and svc_post._snapshot_cache is None
    with pytest.raises(sqlite3.ProgrammingError):
        opened_conns[0].execute("SELECT 1")
    assert open_fds_referencing(db_post.name) == []


def test_hot_rollback_journal_recovers_on_snapshot_and_exact_lookup_while_ro_stays_ro(tmp_path: Path, sample_db: Path):
    """DELETE-mode hot -journal auto-recovers on snapshot()/lookup_exact() while 0444 DB stays ?mode=ro."""
    expected_svc = TermService(sample_db)
    expected_commit = expected_svc.metadata().get("source_commit")
    expected_rev = expected_svc.dictionary_identity().revision
    expected_svc.close()

    crash_sql = (
        "UPDATE terms SET en = 'CorruptedUncommitted', en_norm = 'corrupteduncommitted' WHERE zh = '声骸'",
        "UPDATE metadata SET value = 'crashed-commit' WHERE key = 'source_commit'",
    )

    db_snap = tmp_path / "hot-journal-snap.db"
    shutil.copy2(sample_db, db_snap)
    _leave_hot_journal(db_snap, update_sql=crash_sql)
    svc_snap = TermService(db_snap)
    try:
        snap = svc_snap.snapshot()
        assert snap.metadata.get("source_commit") == expected_commit
        assert snap.dictionary_identity.revision == expected_rev
        assert any(e.zh == "声骸" and e.en == "Echo" for e in snap.entries)
        assert not Path(f"{db_snap}-journal").exists()
    finally:
        svc_snap.close()

    db_exact = tmp_path / "hot-journal-exact.db"
    shutil.copy2(sample_db, db_exact)
    _leave_hot_journal(db_exact, update_sql=crash_sql)
    svc_exact = TermService(db_exact)
    try:
        res = svc_exact.lookup_exact("声骸")
        assert res.exact is True and res.best is not None and res.best.entry.en == "Echo"
        assert svc_exact.dictionary_identity().revision == expected_rev
        assert not Path(f"{db_exact}-journal").exists()
    finally:
        svc_exact.close()

    db_warm = tmp_path / "hot-journal-warm.db"
    shutil.copy2(sample_db, db_warm)
    svc_warm = TermService(db_warm)
    try:
        _ = svc_warm.snapshot()
        assert svc_warm._version_conn is not None
        _leave_hot_journal(db_warm, update_sql=crash_sql)
        snap_after = svc_warm.snapshot()
        assert snap_after.dictionary_identity.revision == expected_rev
        assert snap_after.metadata.get("source_commit") == expected_commit
        assert not Path(f"{db_warm}-journal").exists()
    finally:
        svc_warm.close()

    ro_dir = tmp_path / "ro-hot-check"
    ro_dir.mkdir()
    ro_db = ro_dir / "readonly.db"
    shutil.copy2(sample_db, ro_db)
    with _readonly_dir(ro_dir, ro_db):
        ro_svc = TermService(ro_db)
        try:
            assert ro_svc.lookup_exact("声骸").best is not None
            assert ro_svc.dictionary_identity().revision == expected_rev
        finally:
            ro_svc.close()


def test_validation_probe_closes_conn_on_notadb_and_skips_recovery_in_ro_dir(
    monkeypatch, tmp_path: Path, sample_db: Path
):
    """_read_validation_probe closes conn on DatabaseError and ro parent dir blocks half-recovery."""
    from wuwaterm import lookup as lookup_mod

    not_a_db = tmp_path / "not-a-db.bin"
    not_a_db.write_bytes(b"definitely not a sqlite database header")
    opened_bad = _track_ro_connects(monkeypatch, lookup_mod, not_a_db)

    with pytest.raises(sqlite3.DatabaseError):
        lookup_mod._read_validation_probe(not_a_db)
    assert len(opened_bad) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened_bad[0].execute("SELECT 1")

    ro_parent = tmp_path / "ro-parent-hot"
    ro_parent.mkdir()
    hot_db = ro_parent / "hot.db"
    shutil.copy2(sample_db, hot_db)
    hot_journal = _leave_hot_journal(hot_db, update_sql="UPDATE terms SET en = 'DirtyHalf' WHERE zh = '声骸'", table="spill", pad="y")
    db_sha_before = hashlib.sha256(hot_db.read_bytes()).hexdigest()
    journal_sha_before = hashlib.sha256(hot_journal.read_bytes()).hexdigest()

    os.chmod(hot_db, 0o644)
    with _readonly_dir(ro_parent):
        svc = TermService(hot_db)
        try:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                svc.snapshot()
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                svc.lookup_exact("声骸")
        finally:
            svc.close()
        assert hashlib.sha256(hot_db.read_bytes()).hexdigest() == db_sha_before
        assert hashlib.sha256(hot_journal.read_bytes()).hexdigest() == journal_sha_before
