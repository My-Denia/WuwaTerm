from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from wuwaterm.constants import SOURCE_PROFILES
from wuwaterm.builder import build_database
from wuwaterm.data_source import (
    DataSourceError,
    inspect_data_source,
    parse_source_version,
    refresh_data,
)
from wuwaterm.db import connect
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


@pytest.fixture()
def local_source(monkeypatch, tmp_path):
    source = tmp_path / "upstream"
    source.mkdir()
    _git("init", "-b", "main", cwd=source)
    (source / "README.md").write_text(
        "# Data\n\n"
        "> Game Version: 3.8.0\n"
        "> Resource Version: 3.8.9\n"
        "> Changelist: 9436312\n",
        encoding="utf-8",
    )
    (source / "BinData").mkdir()
    (source / "BinData" / "placeholder.json").write_text("[]\n", encoding="utf-8")
    (source / "Textmaps").mkdir()
    (source / "Textmaps" / "placeholder.json").write_text("[]\n", encoding="utf-8")
    _git("add", ".", cwd=source)
    _git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "fixture",
        cwd=source,
    )
    commit = _git("rev-parse", "HEAD", cwd=source)
    profile = replace(
        SOURCE_PROFILES["arikatsu"],
        repo_url=str(source),
        pinned_commit=commit,
    )
    monkeypatch.setitem(SOURCE_PROFILES, "arikatsu", profile)
    return source, profile


def test_parse_source_version_requires_all_exact_fields(tmp_path):
    version = tmp_path / "README.md"
    version.write_text(
        "> Game Version: 3.6.0\n"
        "> Resource Version: 3.6.4\n"
        "> Changelist: 8464573\n",
        encoding="utf-8",
    )

    assert parse_source_version(version) == {
        "game_version": "3.6.0",
        "resource_version": "3.6.4",
        "changelist": "8464573",
    }

    version.write_text("> Game Version: 3.6.0\n", encoding="utf-8")
    with pytest.raises(DataSourceError, match="missing version fields"):
        parse_source_version(version)


def test_parse_source_version_accepts_upstream_trailing_html_breaks(tmp_path):
    version = tmp_path / "README.md"
    version.write_text(
        "> Game Version: 3.6.0</br>\n"
        "> Resource Version: 3.6.4<br />\n"
        "> Changelist: 8464573\n",
        encoding="utf-8",
    )

    assert parse_source_version(version) == {
        "game_version": "3.6.0",
        "resource_version": "3.6.4",
        "changelist": "8464573",
    }


def test_refresh_data_measures_checkout_and_includes_version_file(local_source, tmp_path):
    source, profile = local_source
    checkout = refresh_data(tmp_path / "checkout", profile_name="arikatsu")

    provenance = inspect_data_source(checkout, "arikatsu")

    assert (checkout / "README.md").is_file()
    assert provenance.repo_url == str(source)
    assert provenance.commit == profile.pinned_commit
    assert provenance.game_version == profile.expected_game_version
    assert provenance.resource_version == profile.expected_resource_version
    assert provenance.changelist == profile.expected_changelist


def test_refresh_data_honors_explicit_repo_url_override(local_source, tmp_path):
    source, _profile = local_source
    mirror = tmp_path / "mirror.git"
    _git("clone", "--bare", str(source), str(mirror), cwd=tmp_path)

    checkout = refresh_data(
        tmp_path / "checkout-from-mirror",
        repo_url=str(mirror),
        profile_name="arikatsu",
    )

    provenance = inspect_data_source(
        checkout,
        "arikatsu",
        expected_repo_url=str(mirror),
    )
    assert provenance.repo_url == str(mirror)
    with pytest.raises(DataSourceError, match="expected origin"):
        inspect_data_source(checkout, "arikatsu")

    _git("remote", "set-url", "origin", str(tmp_path / "other"), cwd=checkout)
    with pytest.raises(DataSourceError, match="expected origin"):
        inspect_data_source(
            checkout,
            "arikatsu",
            expected_repo_url=str(mirror),
        )


def test_refresh_data_measures_unversioned_legacy_checkout(
    local_source, monkeypatch, tmp_path
):
    source, source_profile = local_source
    profile = replace(
        SOURCE_PROFILES["dimbreath_legacy"],
        repo_url=str(source),
        pinned_commit=source_profile.pinned_commit,
        sparse_paths=("BinData", "Textmaps"),
    )
    monkeypatch.setitem(SOURCE_PROFILES, "dimbreath_legacy", profile)

    checkout = refresh_data(
        tmp_path / "legacy-checkout", profile_name="dimbreath_legacy"
    )
    provenance = inspect_data_source(checkout, "dimbreath_legacy")

    assert provenance.repo_url == str(source)
    assert provenance.commit == source_profile.pinned_commit
    assert provenance.game_version == "unavailable"
    assert provenance.resource_version == "unavailable"
    assert provenance.changelist == "unavailable"


def test_builder_stamps_observed_checkout_provenance(
    local_source, monkeypatch, tmp_path
):
    source, profile = local_source
    checkout = refresh_data(tmp_path / "checkout", profile_name="arikatsu")
    monkeypatch.setattr(
        "wuwaterm.builder.iter_records",
        lambda *_args, **_kwargs: [
            TermRecord(
                category="resonator",
                source_file="fixture.json",
                source_id="1212",
                text_key="RoleInfo_1212_Name",
                zh="景燃",
                en="Jingran",
            )
        ],
    )
    db_path = tmp_path / "candidate.db"

    build_database(checkout, db_path, profile_name="arikatsu")

    with connect(db_path) as conn:
        metadata = dict(conn.execute("SELECT key, value FROM metadata"))
    assert metadata["source_repo_url"] == str(source)
    assert metadata["source_commit"] == profile.pinned_commit
    assert metadata["wutheringdata_commit"] == profile.pinned_commit
    assert metadata["source_game_version"] == profile.expected_game_version
    assert metadata["source_resource_version"] == profile.expected_resource_version
    assert metadata["source_changelist"] == profile.expected_changelist


def test_inspect_data_source_rejects_wrong_remote(local_source, tmp_path):
    _source, _profile = local_source
    checkout = refresh_data(tmp_path / "checkout", profile_name="arikatsu")
    _git("remote", "set-url", "origin", str(tmp_path / "other"), cwd=checkout)

    with pytest.raises(DataSourceError, match="expected origin"):
        inspect_data_source(checkout, "arikatsu")


def test_inspect_data_source_rejects_dirty_or_wrong_version(local_source, tmp_path):
    _source, _profile = local_source
    checkout = refresh_data(tmp_path / "checkout", profile_name="arikatsu")
    readme = checkout / "README.md"
    readme.write_text(readme.read_text().replace("3.8.9", "3.8.8"), encoding="utf-8")

    with pytest.raises(DataSourceError, match="modifications or untracked files"):
        inspect_data_source(checkout, "arikatsu")

    _git("checkout", "--", "README.md", cwd=checkout)
    rogue = checkout / "BinData" / "rogue.json"
    rogue.write_text("[]\n", encoding="utf-8")
    with pytest.raises(DataSourceError, match="modifications or untracked files"):
        inspect_data_source(checkout, "arikatsu")
    rogue.unlink()

    profile = replace(SOURCE_PROFILES["arikatsu"], expected_resource_version="9.9.9")
    SOURCE_PROFILES["arikatsu"] = profile
    with pytest.raises(DataSourceError, match="expected resource_version"):
        inspect_data_source(checkout, "arikatsu")


def _minimal_arikatsu_http_payloads(
    *,
    game_version: str = "3.8.0",
    resource_version: str = "3.8.9",
    changelist: str = "9436312",
) -> dict[str, bytes]:
    import json

    from wuwaterm.constants import ARIKATSU_REQUIRED_SOURCE_FILES

    readme = (
        "# WW_Data\n\n"
        f"> Game Version: {game_version}</br>\n"
        f"> Resource Version: {resource_version}</br>\n"
        f"> Changelist: {changelist}\n"
    ).encode("utf-8")
    zh_mt = [
        {"Id": "RoleInfo_1212_Name", "Content": "景燃"},
        {"Id": "RoleInfo_1212_Intro", "Content": "测试角色介绍"},
        {"Id": "Term850082_Title", "Content": "声骸"},
        {"Id": "Term850082_Desc", "Content": "测试术语描述"},
    ]
    en_mt = [
        {"Id": "RoleInfo_1212_Name", "Content": "Jingran"},
        {"Id": "RoleInfo_1212_Intro", "Content": "Test character intro"},
        {"Id": "Term850082_Title", "Content": "Echo"},
        {"Id": "Term850082_Desc", "Content": "Test term description"},
    ]
    payloads: dict[str, bytes] = {
        rel: b"[]\n" for rel in ARIKATSU_REQUIRED_SOURCE_FILES if rel.endswith(".json")
    }
    payloads["README.md"] = readme
    payloads["Textmaps/zh-Hans/multi_text/MultiText.json"] = json.dumps(
        zh_mt, ensure_ascii=False
    ).encode("utf-8")
    payloads["Textmaps/en/multi_text/MultiText.json"] = json.dumps(
        en_mt, ensure_ascii=False
    ).encode("utf-8")
    payloads["BinData/role/roleinfo.json"] = json.dumps(
        [{"Id": 1212, "Name": "RoleInfo_1212_Name", "Introduction": "RoleInfo_1212_Intro"}],
        ensure_ascii=False,
    ).encode("utf-8")
    payloads["BinData/Term/termconfig.json"] = json.dumps(
        [{"Id": 850082, "Term": "声骸"}],
        ensure_ascii=False,
    ).encode("utf-8")
    return payloads


def test_fetch_pinned_source_http_and_non_git_builds(monkeypatch, tmp_path):
    import httpx

    from wuwaterm import builder as builder_mod
    from wuwaterm import knowledge_builder as kb_mod
    from wuwaterm.constants import ARIKATSU_REQUIRED_SOURCE_FILES
    from wuwaterm.data_source import (
        HTTP_SOURCE_METADATA_FILENAME,
        fetch_pinned_source_http,
    )

    # Single-source-of-truth check: manifest covers every Arikatsu file read by both builders.
    expected_manifest = {
        "README.md",
        "Textmaps/zh-Hans/multi_text/MultiText.json",
        "Textmaps/en/multi_text/MultiText.json",
        "BinData/speaker/speaker.json",
        *(f"BinData/{spec.config_file}" for spec in builder_mod.ARIKATSU_BIN_SPECS),
        *(f"BinData/{spec.rel_path}" for spec in kb_mod._SIMPLE_TABLE_SPECS),
        f"BinData/{kb_mod._TERM_SPEC.rel_path}",
        f"BinData/{kb_mod._ROLE_SPEC.rel_path}",
        f"BinData/{kb_mod._SKILL_SPEC.rel_path}",
        f"BinData/{kb_mod._WEAPON_SPEC.rel_path}",
        f"BinData/{kb_mod._SONATA_SPEC.rel_path}",
        "BinData/skill/skilldescription.json",
        "BinData/weapon/weaponreson.json",
        "BinData/phantom/phantomfettergroup.json",
        "BinData/phantom/phantomskill.json",
    }
    assert len(ARIKATSU_REQUIRED_SOURCE_FILES) == 33
    assert set(ARIKATSU_REQUIRED_SOURCE_FILES) == expected_manifest

    commit = SOURCE_PROFILES["arikatsu"].pinned_commit
    payloads = _minimal_arikatsu_http_payloads()
    seen_urls: list[str] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        marker = f"/{commit}/"
        if marker not in str(request.url):
            return httpx.Response(404)
        rel = str(request.url).split(marker, 1)[1]
        if rel not in payloads:
            return httpx.Response(404)
        return httpx.Response(200, content=payloads[rel])

    # 1. Successful 4-way concurrent fetch with custom HTTPS mirror prefix
    dest = tmp_path / "http-source"
    provenance = fetch_pinned_source_http(
        dest,
        commit=commit,
        base_url_prefix="https://mirror.example.invalid/ww-data/",
        max_concurrency=4,
        transport=httpx.MockTransport(ok_handler),
    )
    assert len(seen_urls) == 33
    assert all(
        url.startswith(f"https://mirror.example.invalid/ww-data/{commit}/")
        for url in seen_urls
    )
    assert not (dest / ".git").exists()
    assert (dest / HTTP_SOURCE_METADATA_FILENAME).is_file()
    assert provenance.commit == commit
    assert provenance.game_version == "3.8.0"
    assert inspect_data_source(dest, "arikatsu") == provenance

    # Non-git HTTP-fetched directory builds terms.db and knowledge.db cleanly.
    monkeypatch.setattr(builder_mod, "measure_free_text_exclusions", lambda *_a, **_kw: '{"max_aligned_ratio":[1,5],"min_occurrences":10,"surfaces":[],"version":1}')
    monkeypatch.setattr(builder_mod, "measure_free_text_zh_exclusions", lambda *_a, **_kw: '{"max_aligned_ratio":[1,5],"min_occurrences":10,"surfaces":[],"version":1}')
    terms_db = tmp_path / "terms.db"
    count = builder_mod.build_database_atomic(dest, terms_db, profile_name="arikatsu")
    assert count >= 2
    kb_db = tmp_path / "knowledge.db"
    monkeypatch.setattr(kb_mod, "load_curated_aliases", lambda *_a, **_kw: ())
    monkeypatch.setattr(kb_mod, "is_ordinary_cjk_word", lambda _s: False)
    kb_stats = kb_mod.build_knowledge_database_atomic(
        dest, kb_db, terms_db_path=terms_db, profile_name="arikatsu"
    )
    assert kb_stats.entities >= 2

    # Unpacked directory without .git and without .wuwaterm-source.json works only with explicit source_commit.
    (dest / HTTP_SOURCE_METADATA_FILENAME).unlink()
    with pytest.raises(DataSourceError, match="not a Git checkout"):
        inspect_data_source(dest, "arikatsu")
    assert inspect_data_source(dest, "arikatsu", source_commit=commit) == provenance

    # 2. Single-file 404 fail-closed leaves no half-baked directory
    def missing_one_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("BinData/speaker/speaker.json"):
            return httpx.Response(404)
        return ok_handler(request)

    failed_404_dir = tmp_path / "failed-404"
    with pytest.raises(DataSourceError, match="HTTP 404"):
        fetch_pinned_source_http(
            failed_404_dir,
            commit=commit,
            transport=httpx.MockTransport(missing_one_handler),
        )
    assert not failed_404_dir.exists()
    assert not list(tmp_path.glob(".failed-404.*.staging"))

    # 3. Corrupted JSON fail-closed leaves no half-baked directory
    def corrupt_json_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("BinData/role/roleinfo.json"):
            return httpx.Response(200, content=b"{not valid json")
        return ok_handler(request)

    failed_json_dir = tmp_path / "failed-json"
    with pytest.raises(DataSourceError, match="invalid JSON"):
        fetch_pinned_source_http(
            failed_json_dir,
            commit=commit,
            transport=httpx.MockTransport(corrupt_json_handler),
        )
    assert not failed_json_dir.exists()

    # 4. Unsafe mirror prefixes, non-pinned commits, and path-traversal entries are rejected fail-closed
    for bad_prefix in (
        "http://insecure.example.invalid/ww",
        "https://user:pass@mirror.example.invalid/ww",
        "https://mirror.example.invalid/ww?token=1",
        "https://mirror.example.invalid/ww/../other",
    ):
        with pytest.raises(DataSourceError):
            fetch_pinned_source_http(
                tmp_path / "bad-prefix",
                commit=commit,
                base_url_prefix=bad_prefix,
                transport=httpx.MockTransport(ok_handler),
            )
    with pytest.raises(DataSourceError, match="expected pinned commit"):
        fetch_pinned_source_http(
            tmp_path / "wrong-commit",
            commit="0" * 40,
            transport=httpx.MockTransport(ok_handler),
        )

    from wuwaterm.data_source import _validate_relative_source_path

    for bad_rel in ("../escape.json", "/etc/passwd", "BinData\\role.json", "BinData/../README.md"):
        with pytest.raises(DataSourceError, match="unsafe source file path"):
            _validate_relative_source_path(bad_rel)

    # 5. Tampering an HTTP-fetched file or metadata fails inspect_data_source
    tampered_dir = tmp_path / "tampered"
    fetch_pinned_source_http(
        tampered_dir,
        commit=commit,
        transport=httpx.MockTransport(ok_handler),
    )
    (tampered_dir / "BinData/role/roleinfo.json").write_text("[]\n", encoding="utf-8")
    with pytest.raises(DataSourceError, match="digest mismatch"):
        inspect_data_source(tampered_dir, "arikatsu")

    # 6. Never overwrite/rmtree a Git checkout or an unmanaged non-empty directory
    git_dir = tmp_path / "existing-git"
    git_dir.mkdir()
    (git_dir / ".git").mkdir()
    (git_dir / "keep.txt").write_text("precious-git", encoding="utf-8")
    with pytest.raises(DataSourceError, match="Git checkout"):
        fetch_pinned_source_http(
            git_dir,
            commit=commit,
            transport=httpx.MockTransport(ok_handler),
        )
    assert (git_dir / "keep.txt").read_text(encoding="utf-8") == "precious-git"

    unmanaged_dir = tmp_path / "existing-unmanaged"
    unmanaged_dir.mkdir()
    (unmanaged_dir / "notes.txt").write_text("do-not-delete", encoding="utf-8")
    with pytest.raises(DataSourceError, match="unmanaged non-empty directory"):
        fetch_pinned_source_http(
            unmanaged_dir,
            commit=commit,
            transport=httpx.MockTransport(ok_handler),
        )
    assert (unmanaged_dir / "notes.txt").read_text(encoding="utf-8") == "do-not-delete"

    # Empty dir and clean HTTP-managed dir (valid .wuwaterm-source.json, zero extra files) may be replaced.
    empty_dir = tmp_path / "empty-dest"
    empty_dir.mkdir()
    assert fetch_pinned_source_http(
        empty_dir,
        commit=commit,
        transport=httpx.MockTransport(ok_handler),
    ) == provenance
    assert fetch_pinned_source_http(
        empty_dir,
        commit=commit,
        transport=httpx.MockTransport(ok_handler),
    ) == provenance

    # Empty/corrupt .wuwaterm-source.json or any extra user file beside valid metadata is refused untouched.
    corrupt_meta_dir = tmp_path / "corrupt-meta-dest"
    corrupt_meta_dir.mkdir()
    (corrupt_meta_dir / HTTP_SOURCE_METADATA_FILENAME).write_text("", encoding="utf-8")
    (corrupt_meta_dir / "keep.txt").write_text("keep-corrupt-dir", encoding="utf-8")
    with pytest.raises(DataSourceError, match="cannot read HTTP source metadata"):
        fetch_pinned_source_http(
            corrupt_meta_dir,
            commit=commit,
            transport=httpx.MockTransport(ok_handler),
        )
    assert (corrupt_meta_dir / "keep.txt").read_text(encoding="utf-8") == "keep-corrupt-dir"

    (empty_dir / "notes.txt").write_text("user-file-must-survive", encoding="utf-8")
    with pytest.raises(DataSourceError, match="unmanaged file: notes.txt"):
        fetch_pinned_source_http(
            empty_dir,
            commit=commit,
            transport=httpx.MockTransport(ok_handler),
        )
    assert (empty_dir / "notes.txt").read_text(encoding="utf-8") == "user-file-must-survive"
    (empty_dir / "notes.txt").unlink()

    extra_subdir = empty_dir / "user_extra"
    extra_subdir.mkdir()
    with pytest.raises(DataSourceError, match="unmanaged subdirectory: user_extra"):
        fetch_pinned_source_http(
            empty_dir,
            commit=commit,
            transport=httpx.MockTransport(ok_handler),
        )
    assert extra_subdir.is_dir()

    # 7. Streaming byte limit enforced during iter_bytes() (all normal fixtures stay strictly below limit)
    max_normal_bytes = max(len(data) for data in payloads.values())
    stream_limit = max_normal_bytes + 64
    assert all(len(data) < stream_limit for data in payloads.values())
    stream_chunks_yielded = 0

    def oversized_stream_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("BinData/role/roleinfo.json"):
            class _BigStream(httpx.SyncByteStream):
                def __iter__(self):
                    nonlocal stream_chunks_yielded
                    chunk_size = (stream_limit // 2) + 32
                    for idx in range(5):
                        stream_chunks_yielded += 1
                        yield (b"[" if idx == 0 else b" ") + (b" " * (chunk_size - 1))

            resp = httpx.Response(200, stream=_BigStream())
            assert "content-length" not in resp.headers
            return resp
        return ok_handler(request)

    oversized_dir = tmp_path / "oversized"
    with httpx.Client(transport=httpx.MockTransport(oversized_stream_handler)) as injected_client:
        with pytest.raises(
            DataSourceError, match=r"BinData/role/roleinfo\.json exceeds max file size"
        ):
            fetch_pinned_source_http(
                oversized_dir,
                commit=commit,
                max_file_bytes=stream_limit,
                client=injected_client,
            )
    assert stream_chunks_yielded == 2
    assert not oversized_dir.exists()

    # 8. Hop-by-hop redirect validation: HTTPS redirect allowed, HTTP downgrade refused before follow
    downgrade_hits: list[str] = []

    def http_redirect_handler(request: httpx.Request) -> httpx.Response:
        if request.url.scheme == "http":
            downgrade_hits.append(str(request.url))
            return httpx.Response(200, content=b"[]\n")
        if str(request.url).endswith("BinData/role/roleinfo.json"):
            return httpx.Response(
                302,
                headers={"Location": "http://evil.example.invalid/roleinfo.json"},
            )
        return ok_handler(request)

    downgrade_dir = tmp_path / "downgrade"
    with httpx.Client(
        follow_redirects=True,
        transport=httpx.MockTransport(http_redirect_handler),
    ) as redirect_client:
        with pytest.raises(DataSourceError, match="non-HTTPS"):
            fetch_pinned_source_http(
                downgrade_dir,
                commit=commit,
                client=redirect_client,
            )
    assert downgrade_hits == []
    assert not downgrade_dir.exists()

    def https_redirect_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "cdn.example.invalid":
            return httpx.Response(200, content=payloads["BinData/role/roleinfo.json"])
        if str(request.url).endswith("BinData/role/roleinfo.json"):
            return httpx.Response(
                302,
                headers={"Location": "https://cdn.example.invalid/blobs/roleinfo.json?sig=ok"},
            )
        return ok_handler(request)

    cdn_dir = tmp_path / "cdn-ok"
    assert fetch_pinned_source_http(
        cdn_dir,
        commit=commit,
        transport=httpx.MockTransport(https_redirect_handler),
    ) == provenance


def test_windows_atomic_replace_closes_sqlite_handle_before_replace(monkeypatch, tmp_path):
    import os
    import sqlite3

    from wuwaterm import builder as builder_mod
    from wuwaterm import knowledge_builder as kb_mod
    from wuwaterm.data_source import SourceProvenance
    from wuwaterm.db import create_database

    profile = SOURCE_PROFILES["arikatsu"]
    provenance = SourceProvenance(
        profile=profile.name,
        repo_url=profile.repo_url,
        commit=profile.pinned_commit,
        game_version="3.8.0",
        resource_version="3.8.9",
        changelist="9436312",
    )

    target_db = tmp_path / "terms.db"
    create_database(
        target_db,
        [TermRecord("resonator", "fixture.json", "1", "k1", "旧词", "Old Term")],
        source_profile=profile,
        source_provenance=provenance,
    )
    # Put target in WAL mode so _prepare_and_replace_target executes full WAL drain.
    from contextlib import closing

    with closing(sqlite3.connect(target_db)) as wal_conn:
        wal_conn.execute("PRAGMA journal_mode = WAL")
        wal_conn.execute(
            "INSERT INTO terms(category, source_file, source_id, text_key, zh, en, zh_norm, en_norm, pinyin, pinyin_abbrev, priority) "
            "VALUES ('resonator', 'f', '2', 'k2', '旧二', 'Old Two', '旧二', 'old two', '', '', 10)"
        )
        wal_conn.commit()

    def fake_build(_data_dir, db_path, profile_name=None):
        create_database(
            db_path,
            [TermRecord("resonator", "fixture.json", "3", "k3", "新词", "New Term")],
            source_profile=profile,
            source_provenance=provenance,
        )
        return 1

    monkeypatch.setattr(builder_mod, "build_database", fake_build)
    monkeypatch.setattr(builder_mod.sys, "platform", "win32")

    real_connect = sqlite3.connect
    real_replace = os.replace
    target_uri_prefix = target_db.resolve(strict=False).as_uri()
    target_conns: list[TrackingConnection] = []
    replace_saw_target_closed: list[bool] = []

    class TrackingConnection(sqlite3.Connection):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.is_closed = False

        def close(self) -> None:
            self.is_closed = True
            super().close()

    def tracked_connect(*args, **kwargs):
        kwargs["factory"] = TrackingConnection
        conn = real_connect(*args, **kwargs)
        target_arg = str(args[0]) if args else str(kwargs.get("database", ""))
        if target_arg == str(target_db) or target_arg.startswith(target_uri_prefix):
            target_conns.append(conn)
        return conn

    def intercepted_replace(src, dst):
        if Path(dst) == target_db:
            assert len(target_conns) == 1, f"expected 1 target connection, got {len(target_conns)}"
            replace_saw_target_closed.append(target_conns[0].is_closed)
            if not target_conns[0].is_closed:
                raise PermissionError(13, "WinError 32: target handle still open")
        real_replace(src, dst)

    monkeypatch.setattr(builder_mod.sqlite3, "connect", tracked_connect)
    monkeypatch.setattr(builder_mod.os, "replace", intercepted_replace)

    assert builder_mod.build_database_atomic(tmp_path, target_db) == 1
    assert replace_saw_target_closed == [True]
    with connect(target_db) as conn:
        assert [row["zh"] for row in conn.execute("SELECT zh FROM terms")] == ["新词"]

    # Also verify knowledge_builder closes its specific tmp SQLite connection before os.replace.
    kb_target = tmp_path / "knowledge.db"
    kb_conns: list[TrackingConnection] = []
    kb_replace_saw_closed: list[bool] = []

    def kb_tracked_connect(*args, **kwargs):
        kwargs["factory"] = TrackingConnection
        conn = real_connect(*args, **kwargs)
        kb_conns.append(conn)
        return conn

    monkeypatch.setattr(kb_mod.sqlite3, "connect", kb_tracked_connect)

    def kb_intercepted_replace(src, dst):
        if Path(dst) == kb_target:
            assert len(kb_conns) == 1, f"expected 1 kb connection, got {len(kb_conns)}"
            kb_replace_saw_closed.append(kb_conns[0].is_closed)
        real_replace(src, dst)

    monkeypatch.setattr(kb_mod.os, "replace", kb_intercepted_replace)
    kb_mod.create_knowledge_database(
        kb_target,
        entities=[
            kb_mod.EntitySpec(
                entity_id="resonator:1212",
                entity_type="resonator",
                source_file="BinData/role/roleinfo.json",
                source_id="1212",
                zh="景燃",
                en="Jingran",
            )
        ],
        aliases=(),
        contexts=(),
        relations=(),
        terms_db_revision="a" * 64,
        source_provenance=provenance,
    )
    assert kb_replace_saw_closed == [True]
