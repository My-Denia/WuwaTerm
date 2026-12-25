"""The game-data bump: unreadable versions, half-written pins, public summaries."""

from __future__ import annotations

import errno
import importlib.util
import io
import stat
import subprocess
from collections import Counter
from pathlib import Path

import pytest

from wuwaterm.data_source import DataSourceError

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("bump_game_data", ROOT / "scripts" / "bump_game_data.py")
assert _spec is not None and _spec.loader is not None
bump = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bump)


def _upstream_readme(monkeypatch, text: str) -> None:
    monkeypatch.setattr(bump.urllib.request, "urlopen", lambda *_, **__: io.BytesIO(text.encode()))


def test_an_unreadable_upstream_version_is_an_error_not_silence(monkeypatch):
    monkeypatch.setattr(bump, "latest_commit", lambda _url: "1" * 40)
    profile = bump.get_source_profile(bump.PROFILE)

    _upstream_readme(monkeypatch, "> Game Version: 4.1.0</br>\n> Changelist: 1</br>\n")
    with pytest.raises(DataSourceError):
        bump.notify(profile, profile.pinned_commit, dry_run=True)

    _upstream_readme(
        monkeypatch,
        '> Game Version: 4.1.0"#</br>\n> Resource Version: 4.1.1</br>\n> Changelist: 1</br>\n',
    )
    with pytest.raises(SystemExit, match="not a version number"):
        bump.notify(profile, profile.pinned_commit, dry_run=True)


def _pin_files(root: Path) -> dict[str, bytes]:
    return {name: (root / "src" / "wuwaterm" / name).read_bytes() for name in bump.PIN_FILES}


def test_a_failed_bump_leaves_the_pin_files_as_they_were(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    package = repo / "src" / "wuwaterm"
    package.mkdir(parents=True)
    for name in bump.PIN_FILES:
        (package / name).write_bytes((ROOT / "src" / "wuwaterm" / name).read_bytes())
    for command in (["init", "-q"], ["add", "."], ["commit", "-qm", "pin"]):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(["git", *identity, *command], cwd=repo, check=True)
    before = _pin_files(repo)

    def fail_at_verify(tree, *args, capture=False):
        if args[0] == "scripts/verify_db.py":
            raise subprocess.CalledProcessError(1, args)
        return "0" * 64 if capture else ""

    monkeypatch.setattr(bump, "ROOT", repo)
    monkeypatch.setattr(bump, "run", fail_at_verify)
    monkeypatch.setattr(bump, "upstream_version", lambda _commit: dict.fromkeys(bump.VERSION_FIELDS, "9.9"))
    monkeypatch.setattr("wuwaterm.native_kernel.native_kernel_available", lambda: True)
    assert bump.main(["--commit", "1" * 40]) == 1
    assert _pin_files(repo) == before

    # A disk that fills up while writing back costs no pin file, uncommitted
    # edits included.
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    for name in bump.PIN_FILES:
        (candidate / name).write_bytes(b"new")
    edited = package / bump.PIN_FILES[0]
    edited.write_bytes(b"uncommitted edit")
    edited.chmod(0o640)
    before = _pin_files(repo)
    write_bytes, written = Path.write_bytes, []

    def disk_fills(path, data):
        written.append(path)
        if len(written) > 2:
            write_bytes(path, b"")  # truncated, and no room to put anything back
            raise OSError(errno.ENOSPC, "No space left on device")
        return write_bytes(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_bytes", disk_fills)
        with pytest.raises(OSError, match="No space left"):
            bump.publish(candidate, package)
    assert _pin_files(repo) == before
    assert sorted(path.name for path in package.iterdir()) == sorted(bump.PIN_FILES)

    bump.publish(candidate, package)
    assert set(_pin_files(repo).values()) == {b"new"}
    assert stat.S_IMODE(edited.stat().st_mode) == 0o640


def test_the_public_summary_truncates_name_lists():
    def snapshot(english: str):
        terms = tuple(
            bump.diff_terms_db.TermRow("echo", "f", str(n), f"Key_{n:02d}", f"名{n:02d}", f"{english}{n:02d}")
            for n in range(bump.LISTED + 10)
        )
        return bump.diff_terms_db.DbSnapshot(Path("db"), terms, {}, {"echo": len(terms)})

    report = bump.diff_terms_db.diff_snapshots(snapshot("Old"), snapshot("New"))
    text = bump.summarize(report, "heading", "url", Counter(), {}, [])

    assert f"Changed under the same key ({bump.LISTED + 10})" in text
    assert text.count(" -> 名") == bump.LISTED
    assert "- 10 more (see --report-dir)" in text
