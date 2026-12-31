from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from tests._product_test_helpers import pin_readme
from wuwaterm.constants import (
    ARIKATSU_REQUIRED_SOURCE_FILES,
    KNOWLEDGE_ARCHIVE_TABLE_PATHS,
    SOURCE_PROFILES,
)
from wuwaterm.builder import build_database
from wuwaterm.data_source import (
    HTTP_SOURCE_METADATA_FILENAME,
    DataSourceError,
    describe_source_failure,
    fetch_pinned_source_http,
    inspect_data_source,
    parse_source_version,
    refresh_data,
    source_failure_reason,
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
    (source / "README.md").write_bytes(pin_readme())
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
    readme.write_text(
        readme.read_text().replace(SOURCE_PROFILES["arikatsu"].expected_resource_version, "0.0.0"), encoding="utf-8"
    )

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


_HTTP_COMMIT = SOURCE_PROFILES["arikatsu"].pinned_commit


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def _http_payloads(manifest) -> dict[str, bytes]:
    """Smallest valid payload for every file in a manifest."""
    payloads = {rel: b"[]\n" for rel in manifest if rel.endswith(".json")}
    payloads["README.md"] = pin_readme()
    return payloads


_TINY_HTTP_MANIFEST = ("README.md", "BinData/role/roleinfo.json")


def _http_handler(payloads, *, seen=None, override=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(str(request.url))
        replacement = override(request) if override is not None else None
        if replacement is not None:
            return replacement
        marker = f"/{_HTTP_COMMIT}/"
        url = str(request.url)
        rel = url.split(marker, 1)[1] if marker in url else ""
        if rel not in payloads:
            return httpx.Response(404)
        return httpx.Response(200, content=payloads[rel])

    return handler


@pytest.fixture()
def tiny_http_payloads(monkeypatch):
    """Shrink the pinned manifest for error-path tests."""
    from wuwaterm import data_source

    monkeypatch.setattr(
        data_source, "ARIKATSU_REQUIRED_SOURCE_FILES", _TINY_HTTP_MANIFEST
    )
    return _http_payloads(_TINY_HTTP_MANIFEST)


def test_fetch_pinned_source_http_writes_manifest_and_builds_non_git(
    monkeypatch, tmp_path
):
    from wuwaterm import builder as builder_mod
    from wuwaterm import knowledge_builder as kb_mod

    # Single-source-of-truth check: manifest covers every Arikatsu file read by both builders.
    assert set(ARIKATSU_REQUIRED_SOURCE_FILES) == {
        "README.md",
        "Textmaps/zh-Hans/multi_text/MultiText.json",
        "Textmaps/en/multi_text/MultiText.json",
        "Textmaps/ja/multi_text/MultiText.json",
        "Textmaps/ko/multi_text/MultiText.json",
        "Textmaps/zh-Hant/multi_text/MultiText.json",
        "Textmaps/zh-Hans/multi_text_1sthalf/MultiText.json",
        "Textmaps/en/multi_text_1sthalf/MultiText.json",
        "Textmaps/zh-Hant/multi_text_1sthalf/MultiText.json",
        "Textmaps/zh-Hans/multi_text_2ndhalf/MultiText.json",
        "Textmaps/en/multi_text_2ndhalf/MultiText.json",
        "Textmaps/zh-Hant/multi_text_2ndhalf/MultiText.json",
        "BinData/flowState/flowstate.json",
        "BinData/speaker/speaker.json",
        "BinData/skill/skilldescription.json",
        "BinData/weapon/weaponreson.json",
        "BinData/phantom/phantomfettergroup.json",
        "BinData/phantom/phantomskill.json",
        "BinData/property/propertyindex.json",
        *(f"BinData/{spec.config_file}" for spec in builder_mod.ARIKATSU_BIN_SPECS),
        *(f"BinData/{spec.rel_path}" for spec in kb_mod._SIMPLE_TABLE_SPECS),
        *(
            f"BinData/{spec.rel_path}"
            for spec in (
                kb_mod._TERM_SPEC,
                kb_mod._ROLE_SPEC,
                kb_mod._SKILL_SPEC,
                kb_mod._WEAPON_SPEC,
                kb_mod._SONATA_SPEC,
            )
        ),
        *KNOWLEDGE_ARCHIVE_TABLE_PATHS.values(),
    }

    payloads = _http_payloads(ARIKATSU_REQUIRED_SOURCE_FILES)
    payloads["Textmaps/zh-Hans/multi_text/MultiText.json"] = _json_bytes(
        [
            {"Id": "RoleInfo_1212_Name", "Content": "景燃"},
            {"Id": "RoleInfo_1212_Intro", "Content": "测试角色介绍"},
            {"Id": "Term850082_Title", "Content": "声骸"},
            {"Id": "Term850082_Desc", "Content": "测试术语描述"},
        ]
    )
    payloads["Textmaps/en/multi_text/MultiText.json"] = _json_bytes(
        [
            {"Id": "RoleInfo_1212_Name", "Content": "Jingran"},
            {"Id": "RoleInfo_1212_Intro", "Content": "Test character intro"},
            {"Id": "Term850082_Title", "Content": "Echo"},
            {"Id": "Term850082_Desc", "Content": "Test term description"},
        ]
    )
    payloads["BinData/role/roleinfo.json"] = _json_bytes(
        [{"Id": 1212, "Name": "RoleInfo_1212_Name", "Introduction": "RoleInfo_1212_Intro"}]
    )
    payloads["BinData/Term/termconfig.json"] = _json_bytes(
        [{"Id": 850082, "Term": "声骸"}]
    )

    seen: list[str] = []
    dest = tmp_path / "http-source"
    # The same pinned commit was previously installed without redirect targets.
    previous = tuple(
        rel for rel in ARIKATSU_REQUIRED_SOURCE_FILES if "/multi_text_1sthalf/" not in rel
    )
    with monkeypatch.context() as old:
        old.setattr("wuwaterm.data_source.ARIKATSU_REQUIRED_SOURCE_FILES", previous)
        fetch_pinned_source_http(
            dest, commit=_HTTP_COMMIT, transport=httpx.MockTransport(_http_handler(payloads))
        )
    with pytest.raises(DataSourceError, match="missing required files: .*multi_text_1sthalf"):
        inspect_data_source(dest, "arikatsu")

    prefix = "https://mirror.example.invalid/ww-data/"
    # Seeding from the previous cache fetches only the newly required files
    # and falls back to copying when hard-linking is unavailable (e.g. EXDEV/FAT32).
    seeded_seen: list[str] = []
    seeded_dest = tmp_path / "http-source-seeded"
    with monkeypatch.context() as no_link:
        no_link.setattr(os, "link", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("EXDEV")))
        seeded_provenance = fetch_pinned_source_http(
            seeded_dest,
            commit=_HTTP_COMMIT,
            base_url_prefix=prefix,
            seed_dir=dest,
            transport=httpx.MockTransport(_http_handler(payloads, seen=seeded_seen)),
        )
    missing_from_previous = sorted(set(ARIKATSU_REQUIRED_SOURCE_FILES) - set(previous))
    assert sorted(seeded_seen) == [
        f"{prefix}{_HTTP_COMMIT}/{rel}" for rel in missing_from_previous
    ]
    assert inspect_data_source(seeded_dest, "arikatsu") == seeded_provenance

    provenance = fetch_pinned_source_http(
        dest,
        commit=_HTTP_COMMIT,
        base_url_prefix=prefix,
        transport=httpx.MockTransport(_http_handler(payloads, seen=seen)),
    )
    assert sorted(seen) == sorted(f"{prefix}{_HTTP_COMMIT}/{rel}" for rel in payloads)
    assert not (dest / ".git").exists()
    metadata = json.loads((dest / HTTP_SOURCE_METADATA_FILENAME).read_text("utf-8"))
    assert metadata["commit"] == _HTTP_COMMIT
    assert metadata["files"] == {
        rel: hashlib.sha256(body).hexdigest() for rel, body in payloads.items()
    }
    assert inspect_data_source(dest, "arikatsu") == provenance

    # A non-git HTTP-fetched directory builds both databases.
    exclusion_meta = '{"max_aligned_ratio":[1,5],"min_occurrences":10,"surfaces":[],"version":1}'
    monkeypatch.setattr(builder_mod, "measure_free_text_exclusions", lambda *_a, **_kw: exclusion_meta)
    monkeypatch.setattr(builder_mod, "measure_free_text_zh_exclusions", lambda *_a, **_kw: exclusion_meta)
    monkeypatch.setattr(kb_mod, "load_curated_aliases", lambda *_a, **_kw: ())
    monkeypatch.setattr(kb_mod, "is_ordinary_cjk_word", lambda _s: False)
    terms_db = tmp_path / "terms.db"
    assert builder_mod.build_database_atomic(dest, terms_db, profile_name="arikatsu") >= 2
    kb_stats = kb_mod.build_knowledge_database(
        dest,
        tmp_path / "knowledge.db",
        terms_db_path=terms_db,
        profile_name="arikatsu",
    )
    assert kb_stats.entities >= 2

    # Without metadata a non-git tree is accepted only with an explicit source_commit.
    (dest / HTTP_SOURCE_METADATA_FILENAME).unlink()
    with pytest.raises(DataSourceError, match="not a Git checkout"):
        inspect_data_source(dest, "arikatsu")
    assert inspect_data_source(dest, "arikatsu", source_commit=_HTTP_COMMIT) == provenance


@pytest.mark.parametrize(
    ("body", "match", "reason"),
    [
        pytest.param(None, "HTTP 404", "http_status", id="missing"),
        pytest.param(b"{not valid json", "invalid JSON", "data_validation", id="malformed"),
        pytest.param(b"", "invalid JSON", "data_validation", id="empty"),
        pytest.param(b'["\xff"]', "invalid JSON", "data_validation", id="non-utf8"),
        pytest.param(b'{"Id": 1212}', "expected JSON array", "data_validation", id="not-an-array"),
    ],
)
def test_fetch_pinned_source_http_fails_closed(
    tiny_http_payloads, tmp_path, body, match, reason
):
    attempts = 0

    def override(request):
        nonlocal attempts
        if str(request.url).endswith("BinData/role/roleinfo.json"):
            attempts += 1
            return httpx.Response(404) if body is None else httpx.Response(200, content=body)
        return None

    dest = tmp_path / "failed"
    with pytest.raises(DataSourceError, match=match) as caught:
        fetch_pinned_source_http(
            dest,
            commit=_HTTP_COMMIT,
            transport=httpx.MockTransport(
                _http_handler(tiny_http_payloads, override=override)
            ),
        )
    # Locatable without repeating any message text: the fixed reason, the
    # numeric HTTP status and the manifest member are the whole report.
    assert caught.value.reason == reason
    assert caught.value.resource == "BinData/role/roleinfo.json"
    assert caught.value.http_status == (404 if reason == "http_status" else None)
    # HTTP status and data validation failures are never retried.
    assert attempts == 1
    assert not dest.exists()
    assert not list(tmp_path.glob(".*.staging"))


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        pytest.param(httpx.ConnectTimeout("slow"), "timeout", id="timeout"),
        pytest.param(httpx.ConnectError("refused"), "connection", id="connect"),
        pytest.param(httpx.ProxyError("proxy refused"), "connection", id="proxy"),
        pytest.param(httpx.ReadError("reset"), "transfer_interrupted", id="read"),
        pytest.param(
            httpx.WriteError("broken pipe"), "transfer_interrupted", id="write"
        ),
        pytest.param(
            httpx.CloseError("closed"), "transfer_interrupted", id="close"
        ),
        pytest.param(
            httpx.RemoteProtocolError("truncated"),
            "transfer_interrupted",
            id="protocol",
        ),
        pytest.param(
            httpx.DecodingError("bad encoding"),
            "transfer_interrupted",
            id="decoding",
        ),
        # Counterexample: an HTTP error outside the classified families keeps
        # the generic text instead of claiming a reason it does not have.
        pytest.param(httpx.HTTPError("other"), None, id="unclassified"),
    ],
)
def test_fetch_pinned_source_http_classifies_transport_failures(
    tiny_http_payloads, tmp_path, failure, reason
):
    attempts = 0

    def override(request):
        nonlocal attempts
        if str(request.url).endswith("BinData/role/roleinfo.json"):
            attempts += 1
            raise failure
        return None

    with pytest.raises(DataSourceError) as caught:
        fetch_pinned_source_http(
            tmp_path / "transport-failure",
            commit=_HTTP_COMMIT,
            transport=httpx.MockTransport(
                _http_handler(tiny_http_payloads, override=override)
            ),
        )
    assert caught.value.reason == reason
    if reason is None:
        assert caught.value.resource is None
    else:
        assert caught.value.resource == "BinData/role/roleinfo.json"
    # Only timeout and transfer interruption get exactly one retry; the
    # final error keeps its original classification either way.
    assert attempts == (2 if reason in ("timeout", "transfer_interrupted") else 1)


@pytest.mark.parametrize("interruption", ["half_packet", "close_error"])
def test_fetch_pinned_source_http_retries_one_interrupted_file(
    tiny_http_payloads, tmp_path, interruption
):
    role_path = "BinData/role/roleinfo.json"
    role_payload = tiny_http_payloads[role_path]
    attempts: list[tuple[str, str | None]] = []
    interrupted = False

    class _BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            if interruption == "half_packet":
                yield role_payload[: len(role_payload) // 2]
                raise httpx.ReadError("connection reset mid-file")
            yield role_payload

        def close(self) -> None:
            if interruption == "close_error":
                # The body was written, but the response context did not exit
                # normally, so this attempt must still count as failed.
                raise httpx.CloseError("close failed after the body")

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal interrupted
        url = str(request.url)
        rel = url.split(f"/{_HTTP_COMMIT}/", 1)[1]
        attempts.append((rel, request.headers.get("accept-encoding")))
        if rel == role_path and not interrupted:
            interrupted = True
            return httpx.Response(200, stream=_BrokenStream())
        return httpx.Response(200, content=tiny_http_payloads[rel])

    events: list[tuple[int, int, int]] = []
    dest = tmp_path / "retried"
    provenance = fetch_pinned_source_http(
        dest,
        commit=_HTTP_COMMIT,
        max_concurrency=1,
        transport=httpx.MockTransport(handler),
        on_progress=lambda completed, total, nbytes: events.append(
            (completed, total, nbytes)
        ),
    )
    assert provenance.commit == _HTTP_COMMIT

    # Only the interrupted file is requested twice; everything else once.
    by_file: dict[str, list[str | None]] = {}
    for rel, encoding in attempts:
        by_file.setdefault(rel, []).append(encoding)
    assert len(by_file[role_path]) == 2
    assert all(
        len(encodings) == 1
        for rel, encodings in by_file.items()
        if rel != role_path
    )
    # The retry asks for identity bytes on every hop; the first round keeps
    # the client's compression defaults.
    first_encoding, retry_encoding = by_file[role_path]
    assert first_encoding is not None and "identity" not in first_encoding
    assert retry_encoding == "identity"
    for rel, encodings in by_file.items():
        if rel != role_path:
            assert encodings[0] is not None
            assert "identity" not in encodings[0]

    # The digest comes from the successful attempt, not the interrupted one.
    metadata = json.loads((dest / HTTP_SOURCE_METADATA_FILENAME).read_text("utf-8"))
    assert metadata["files"][role_path] == hashlib.sha256(role_payload).hexdigest()

    # Retried bytes are not counted twice and a file completes only once.
    expected_bytes = sum(len(data) for data in tiny_http_payloads.values())
    assert events[-1] == (2, 2, expected_bytes)
    assert max(completed for completed, _total, _nbytes in events) == 2
    assert max(nbytes for _completed, _total, nbytes in events) == expected_bytes
    for prev, curr in zip(events, events[1:], strict=False):
        assert curr[0] >= prev[0]
        assert curr[2] >= prev[2]


def test_fetch_pinned_source_http_retry_delivers_cancellation(
    tiny_http_payloads, tmp_path
):
    role_path = "BinData/role/roleinfo.json"
    role_payload = tiny_http_payloads[role_path]
    attempts = 0

    class _HalfThenReset(httpx.SyncByteStream):
        def __iter__(self):
            yield role_payload[: len(role_payload) // 2]
            raise httpx.ReadError("connection reset mid-file")

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        url = str(request.url)
        rel = url.split(f"/{_HTTP_COMMIT}/", 1)[1]
        if rel == role_path:
            attempts += 1
            return httpx.Response(200, stream=_HalfThenReset())
        return httpx.Response(200, content=tiny_http_payloads[rel])

    events: list[tuple[int, int, int]] = []

    def progress(completed: int, total: int, nbytes: int) -> None:
        if events and nbytes and (completed, nbytes) == (
            events[-1][0],
            events[-1][2],
        ):
            raise RuntimeError("update cancelled")
        events.append((completed, total, nbytes))

    dest = tmp_path / "cancelled"
    with pytest.raises(DataSourceError, match="update cancelled"):
        fetch_pinned_source_http(
            dest,
            commit=_HTTP_COMMIT,
            max_concurrency=1,
            transport=httpx.MockTransport(handler),
            on_progress=progress,
        )
    # Cancellation arrives before the retry request is made.
    assert attempts == 1
    assert not dest.exists()


def test_describe_source_failure_renders_only_validated_fields():
    described = describe_source_failure(
        DataSourceError(
            "boom https://user:secret@example.invalid/example/path",
            reason="http_status",
            http_status=503,
            resource="BinData/role/roleinfo.json",
        )
    )
    assert described == (
        "DataSourceError: download failed with HTTP 503 "
        "(BinData/role/roleinfo.json)"
    )
    # The reason shares that one validation: classified in, anything else out.
    assert (
        source_failure_reason(
            DataSourceError("boom", reason="http_status", http_status=503)
        )
        == "http_status"
    )

    # Every unvalidated value is dropped at construction, and an unclassified
    # failure renders nothing at all, so the caller keeps its generic text.
    untrusted = DataSourceError(
        "boom /example/path/secret",
        reason="not-a-reason",
        http_status=999,
        resource="../../etc/passwd",
    )
    assert (untrusted.reason, untrusted.http_status, untrusted.resource) == (
        None,
        None,
        None,
    )
    assert describe_source_failure(untrusted) is None
    assert source_failure_reason(untrusted) is None
    assert describe_source_failure(ValueError("secret")) is None
    assert source_failure_reason(ValueError("secret")) is None


def test_fetch_pinned_source_http_enforces_streaming_byte_limit(
    tiny_http_payloads, tmp_path
):
    limit = max(len(data) for data in tiny_http_payloads.values()) + 64
    assert all(len(data) < limit for data in tiny_http_payloads.values())
    chunks_yielded = 0

    class _OversizedStream(httpx.SyncByteStream):
        def __iter__(self):
            nonlocal chunks_yielded
            chunk_size = (limit // 2) + 32
            for idx in range(5):
                chunks_yielded += 1
                yield (b"[" if idx == 0 else b" ") + b" " * (chunk_size - 1)

    def oversized(request):
        if str(request.url).endswith("BinData/role/roleinfo.json"):
            return httpx.Response(200, stream=_OversizedStream())
        return None

    dest = tmp_path / "oversized"
    # An injected client must get the same ceiling as an internally built one.
    with httpx.Client(
        transport=httpx.MockTransport(
            _http_handler(tiny_http_payloads, override=oversized)
        )
    ) as client:
        with pytest.raises(
            DataSourceError, match=r"BinData/role/roleinfo\.json exceeds max file size"
        ):
            fetch_pinned_source_http(
                dest, commit=_HTTP_COMMIT, max_file_bytes=limit, client=client
            )
    # The limit trips on the second chunk; the rest of the stream is never read.
    assert chunks_yielded == 2
    assert not dest.exists()


def test_fetch_pinned_source_http_validates_redirect_hops(
    tiny_http_payloads, tmp_path
):
    downgrade_hits: list[str] = []

    def downgrade(request):
        if request.url.scheme == "http":
            downgrade_hits.append(str(request.url))
            return httpx.Response(200, content=b"[]\n")
        if str(request.url).endswith("BinData/role/roleinfo.json"):
            return httpx.Response(
                302, headers={"Location": "http://evil.example.invalid/roleinfo.json"}
            )
        return None

    with httpx.Client(
        follow_redirects=True,
        transport=httpx.MockTransport(
            _http_handler(tiny_http_payloads, override=downgrade)
        ),
    ) as client:
        with pytest.raises(DataSourceError, match="non-HTTPS"):
            fetch_pinned_source_http(
                tmp_path / "downgrade", commit=_HTTP_COMMIT, client=client
            )
    assert downgrade_hits == []
    assert not (tmp_path / "downgrade").exists()

    def https_redirect(request):
        if request.url.host == "cdn.example.invalid":
            return httpx.Response(
                200, content=tiny_http_payloads["BinData/role/roleinfo.json"]
            )
        if str(request.url).endswith("BinData/role/roleinfo.json"):
            return httpx.Response(
                302,
                headers={
                    "Location": "https://cdn.example.invalid/blobs/roleinfo.json?sig=ok"
                },
            )
        return None

    provenance = fetch_pinned_source_http(
        tmp_path / "cdn-ok",
        commit=_HTTP_COMMIT,
        transport=httpx.MockTransport(
            _http_handler(tiny_http_payloads, override=https_redirect)
        ),
    )
    assert provenance.commit == _HTTP_COMMIT


def test_fetch_pinned_source_http_rejects_unsafe_parameters(tmp_path):
    from wuwaterm.data_source import _validate_relative_source_path

    transport = httpx.MockTransport(
        _http_handler(_http_payloads(_TINY_HTTP_MANIFEST))
    )
    for bad_prefix in (
        "http://insecure.example.invalid/ww",
        "https://user:pass@mirror.example.invalid/ww",
        "https://mirror.example.invalid/ww?token=1",
        "https://mirror.example.invalid/ww/../other",
    ):
        with pytest.raises(DataSourceError):
            fetch_pinned_source_http(
                tmp_path / "bad-prefix",
                commit=_HTTP_COMMIT,
                base_url_prefix=bad_prefix,
                transport=transport,
            )
    with pytest.raises(DataSourceError, match="expected pinned commit"):
        fetch_pinned_source_http(
            tmp_path / "wrong-commit", commit="0" * 40, transport=transport
        )
    for bad_rel in (
        "../escape.json",
        "/etc/passwd",
        "BinData\\role.json",
        "BinData/../README.md",
    ):
        with pytest.raises(DataSourceError, match="unsafe source file path"):
            _validate_relative_source_path(bad_rel)


def test_fetch_pinned_source_http_refuses_unmanaged_destinations(
    tiny_http_payloads, tmp_path
):
    transport = httpx.MockTransport(_http_handler(tiny_http_payloads))

    def fetch(dest):
        return fetch_pinned_source_http(dest, commit=_HTTP_COMMIT, transport=transport)

    def assert_refused(dest, match):
        with pytest.raises(DataSourceError, match=match):
            fetch(dest)

    git_dir = tmp_path / "existing-git"
    (git_dir / ".git").mkdir(parents=True)
    (git_dir / "keep.txt").write_text("precious-git", encoding="utf-8")
    assert_refused(git_dir, "Git checkout")
    assert (git_dir / "keep.txt").read_text(encoding="utf-8") == "precious-git"

    unmanaged = tmp_path / "existing-unmanaged"
    unmanaged.mkdir()
    (unmanaged / "notes.txt").write_text("do-not-delete", encoding="utf-8")
    assert_refused(unmanaged, "unmanaged non-empty directory")
    assert (unmanaged / "notes.txt").read_text(encoding="utf-8") == "do-not-delete"

    corrupt_meta = tmp_path / "corrupt-meta"
    corrupt_meta.mkdir()
    (corrupt_meta / HTTP_SOURCE_METADATA_FILENAME).write_text("", encoding="utf-8")
    (corrupt_meta / "keep.txt").write_text("keep-corrupt-dir", encoding="utf-8")
    assert_refused(corrupt_meta, "cannot read HTTP source metadata")
    assert (corrupt_meta / "keep.txt").read_text(encoding="utf-8") == "keep-corrupt-dir"

    # An empty directory and then a clean HTTP-managed directory may be replaced.
    replaceable = tmp_path / "replaceable"
    replaceable.mkdir()
    first = fetch(replaceable)
    assert fetch(replaceable) == first

    (replaceable / "notes.txt").write_text("user-file-must-survive", encoding="utf-8")
    assert_refused(replaceable, "unmanaged file: notes.txt")
    assert (
        replaceable / "notes.txt"
    ).read_text(encoding="utf-8") == "user-file-must-survive"
    (replaceable / "notes.txt").unlink()

    (replaceable / "user_extra").mkdir()
    assert_refused(replaceable, "unmanaged subdirectory: user_extra")
    assert (replaceable / "user_extra").is_dir()


def test_inspect_http_source_rejects_tampered_file(tiny_http_payloads, tmp_path):
    dest = tmp_path / "tampered"
    fetch_pinned_source_http(
        dest,
        commit=_HTTP_COMMIT,
        transport=httpx.MockTransport(_http_handler(tiny_http_payloads)),
    )
    (dest / "BinData/role/roleinfo.json").write_text(
        '[{"Id": 1}]\n', encoding="utf-8"
    )
    with pytest.raises(DataSourceError, match="digest mismatch"):
        inspect_data_source(dest, "arikatsu")


def test_windows_atomic_replace_closes_target_handle_before_replace(
    monkeypatch, tmp_path, sample_db
):
    from contextlib import closing

    from wuwaterm import builder as builder_mod
    from wuwaterm import knowledge_builder as kb_mod
    from wuwaterm.data_source import SourceProvenance

    target = sample_db
    # WAL frames on target make _prepare_and_replace_target drain a real WAL.
    with closing(sqlite3.connect(target)) as wal_conn:
        wal_conn.execute("PRAGMA journal_mode = WAL")
        wal_conn.execute(
            "INSERT INTO terms(category, source_file, source_id, text_key, zh, en, "
            "zh_norm, en_norm, pinyin, pinyin_abbrev, priority) VALUES "
            "('resonator', 'f', '2', 'k2', '旧二', 'Old Two', '旧二', 'old two', '', '', 10)"
        )
        wal_conn.commit()
    fresh = tmp_path / "fresh.db"
    shutil.copy2(target, fresh)
    with closing(sqlite3.connect(fresh)) as fresh_conn:
        fresh_conn.execute(
            "INSERT INTO terms(category, source_file, source_id, text_key, zh, en, "
            "zh_norm, en_norm, pinyin, pinyin_abbrev, priority) VALUES "
            "('resonator', 'f', '3', 'k3', '新词', 'New Term', '新词', 'new term', '', '', 10)"
        )
        fresh_conn.commit()

    monkeypatch.setattr(builder_mod.sys, "platform", "win32")
    real_connect = sqlite3.connect
    real_replace = os.replace
    conns: list[TrackedConnection] = []
    saw_closed: list[bool] = []

    class TrackedConnection(sqlite3.Connection):
        closed = False

        def close(self) -> None:
            self.closed = True
            super().close()

    def tracked_connect(*args, **kwargs):
        kwargs["factory"] = TrackedConnection
        conn = real_connect(*args, **kwargs)
        conns.append(conn)
        return conn

    def intercepted_replace(src, dst):
        if Path(dst) == target:
            assert len(conns) == 1
            saw_closed.append(conns[0].closed)
            if not conns[0].closed:
                raise PermissionError(13, "WinError 32: target handle still open")
        real_replace(src, dst)

    monkeypatch.setattr(builder_mod.sqlite3, "connect", tracked_connect)
    monkeypatch.setattr(builder_mod.os, "replace", intercepted_replace)

    builder_mod._prepare_and_replace_target(fresh, target)

    assert saw_closed == [True]
    assert not fresh.exists()
    with connect(target) as conn:
        assert conn.execute("SELECT count(*) FROM terms WHERE zh = '新词'").fetchone()[0] == 1

    # knowledge_builder closes its own SQLite connection before os.replace.
    profile = SOURCE_PROFILES["arikatsu"]
    kb_target = tmp_path / "knowledge.db"
    kb_conns: list[TrackedConnection] = []
    kb_saw_closed: list[bool] = []

    def kb_connect(*args, **kwargs):
        kwargs["factory"] = TrackedConnection
        conn = real_connect(*args, **kwargs)
        kb_conns.append(conn)
        return conn

    def kb_replace(src, dst):
        if Path(dst) == kb_target:
            assert len(kb_conns) == 1
            kb_saw_closed.append(kb_conns[0].closed)
        real_replace(src, dst)

    monkeypatch.setattr(kb_mod.sqlite3, "connect", kb_connect)
    monkeypatch.setattr(kb_mod.os, "replace", kb_replace)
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
        source_provenance=SourceProvenance(
            profile=profile.name,
            repo_url=profile.repo_url,
            commit=profile.pinned_commit,
            game_version=profile.expected_game_version,
            resource_version=profile.expected_resource_version,
            changelist=profile.expected_changelist,
        ),
    )
    assert kb_saw_closed == [True]
