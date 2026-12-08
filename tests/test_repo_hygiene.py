from __future__ import annotations

import io
import sqlite3
import subprocess
import sys

import pytest

from scripts.check_repo_hygiene import is_game_text_path, is_runtime_state_path


# --- a cat-file that answers from bytes rather than from the local git -------
#
# Three of the reader's branches are reachable only under conditions this
# machine cannot be asked to produce: the ``<oid> submodule`` response is what
# Git 2.51+ answers and nothing older does, a missing response for a name with
# spaces is what OLDER git answers for the same index, and a pipe that closes
# before the first write needs a cat-file that exits early while still
# reporting success. Driving those through a real git makes the test measure
# the installed git version instead of the guard - which is exactly the defect
# issue #75 records: a test that stayed green while quietly ceasing to exercise
# what it was written for, because CI's git had moved to the other branch.
#
# So the response stream is written out here, byte for byte in the protocol the
# guard parses, and the same bytes are read on every platform and every git.
# What this cannot prove is that git really emits these shapes; that claim
# rests on git's documentation and on the real-git tests below, which run
# whatever the local version answers.


class _FakeStream:
    """A pipe end backed by bytes, supporting the reads the guard performs."""

    def __init__(self, payload: bytes = b"") -> None:
        self._buffer = io.BytesIO(payload)
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        return self._buffer.read(size)

    def close(self) -> None:
        self.closed = True


class _FakeStdin:
    """Records the request frames, or refuses them like a dead pipe."""

    def __init__(self, refuse_with: BaseException | None = None) -> None:
        self.frames = bytearray()
        self._refuse_with = refuse_with

    def write(self, data: bytes) -> int:
        if self._refuse_with is not None:
            raise self._refuse_with
        self.frames.extend(data)
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


class _FakeCatFile:
    """Enough of a Popen object for staged_database_paths to run against."""

    def __init__(
        self,
        response: bytes = b"",
        *,
        returncode: int = 0,
        stderr: bytes = b"",
        refuse_writes_with: BaseException | None = None,
    ) -> None:
        self.stdin = _FakeStdin(refuse_writes_with)
        self.stdout = _FakeStream(response)
        self.stderr = _FakeStream(stderr)
        self._returncode = returncode

    def wait(self) -> int:
        return self._returncode


def _resolved_record(oid: bytes, obj_type: bytes, body: bytes) -> bytes:
    """One resolved object exactly as ``cat-file --batch -Z`` frames it.

    NUL-terminated header, then the declared number of body bytes, then the
    NUL object delimiter that -Z adds.
    """
    return oid + b" " + obj_type + b" " + str(len(body)).encode() + b"\0" + body + b"\0"


def _install_fake_cat_file(monkeypatch, process: _FakeCatFile) -> _FakeCatFile:
    import subprocess

    def fake_popen(args, *rest, **kwargs):
        assert isinstance(args, (list, tuple)) and "cat-file" in list(args), args
        return process

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    return process


def _init_git(root, *, monkeypatch=None, guard=None):
    def git(*args, check=True):
        return subprocess.run(
            ["git", *args], cwd=root, check=check, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )

    git("init")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    if monkeypatch is not None and guard is not None:
        monkeypatch.setattr(guard, "ROOT", root)
    return git


def _write_sqlite_db(path, *, rows: int = 0) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("create table t(x)")
        if rows:
            conn.executemany("insert into t values (?)", [("x" * 2000,) for _ in range(rows)])
        conn.commit()


def test_repo_hygiene_path_predicates():
    for p in (
        "Textmaps/en/multi_text/MultiText.json", "BinData/role/roleinfo.json",
        "TextMap/en/MultiText.json", "ConfigDB/RoleInfo.json",
        "data/wutheringdata/Textmaps/en/file.json", "vendor/WutheringData/Textmaps/en/file.json",
    ):
        assert is_game_text_path(p)
    assert not is_game_text_path("src/wuwaterm/builder.py") and not is_game_text_path("README.md")
    for p in (
        "state/chat_settings.json", "state/chat_settings.json.lock",
        "state/channel_replies.json", "chat_settings.json", ".chat_settings.abc",
    ):
        assert is_runtime_state_path(p)
    assert not is_runtime_state_path("src/wuwaterm/settings.py")


def test_repo_hygiene_detects_a_database_by_content_not_by_name(tmp_path):
    from scripts.check_repo_hygiene import SQLITE_MAGIC, looks_like_a_database

    disguised = tmp_path / "!!not-a-valid-value!!"
    disguised.write_bytes(SQLITE_MAGIC + b"\x00" * 64)
    assert looks_like_a_database(disguised)
    (tmp_path / "notes.md").write_text("just text", encoding="utf-8")
    assert not looks_like_a_database(tmp_path / "notes.md")
    (tmp_path / "empty.bin").write_bytes(b"")
    assert not looks_like_a_database(tmp_path / "empty.bin")
    assert not looks_like_a_database(tmp_path / "does-not-exist")


def test_repo_hygiene_reads_the_index_not_the_working_tree(tmp_path, monkeypatch):
    import scripts.check_repo_hygiene as guard

    git = _init_git(tmp_path, monkeypatch=monkeypatch, guard=guard)
    disguised = tmp_path / "disguised"
    _write_sqlite_db(disguised)
    git("add", "disguised")
    disguised.unlink()  # staged, then removed: the AD state
    assert guard.staged_blob_is_a_database("disguised")
    assert guard.main() == 1
    git("rm", "--cached", "disguised")
    assert guard.main() == 0


def test_repo_hygiene_reads_only_the_header_of_a_staged_blob(tmp_path, monkeypatch):
    import tracemalloc
    import scripts.check_repo_hygiene as guard

    git = _init_git(tmp_path, monkeypatch=monkeypatch, guard=guard)
    big = tmp_path / "big"
    _write_sqlite_db(big, rows=4000)
    assert big.stat().st_size > 4_000_000
    git("add", "big")
    tracemalloc.start()
    detected = guard.staged_blob_is_a_database("big")
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert detected and peak < 1_000_000


def test_repo_hygiene_does_not_follow_symlinks_out_of_the_repository(tmp_path, monkeypatch):
    import scripts.check_repo_hygiene as guard

    outside = tmp_path / "outside.db"
    _write_sqlite_db(outside)
    repo = tmp_path / "repo"
    repo.mkdir()
    try:
        (repo / "linkonly").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("this platform does not permit creating symlinks")
    _init_git(repo, monkeypatch=monkeypatch, guard=guard)
    assert guard.main() == 0
    _write_sqlite_db(repo / "realdb")
    assert guard.main() == 1


def test_repo_hygiene_inspects_the_index_in_one_git_process(tmp_path, monkeypatch):
    import tracemalloc
    import scripts.check_repo_hygiene as guard

    git = _init_git(tmp_path, monkeypatch=monkeypatch, guard=guard)
    for index in range(25):
        (tmp_path / f"file{index}.txt").write_text("ordinary", encoding="utf-8")
    _write_sqlite_db(tmp_path / "disguised", rows=2000)
    git("add", "-A")
    spawns, real_popen = [], subprocess.Popen

    def counting_popen(args, *rest, **kwargs):
        if isinstance(args, (list, tuple)) and "cat-file" in list(args):
            spawns.append(list(args))
        return real_popen(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", counting_popen)
    tracked = list(guard.tracked_paths())
    assert len(tracked) > 20
    tracemalloc.start()
    found = guard.staged_database_paths(tracked)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert found == {"disguised"} and len(spawns) == 1 and peak < 1_000_000


def test_repo_hygiene_drains_non_blob_objects(tmp_path, monkeypatch):
    import scripts.check_repo_hygiene as guard

    git = _init_git(tmp_path, monkeypatch=monkeypatch, guard=guard)
    (tmp_path / "readme").write_text("x", encoding="utf-8")
    git("add", "readme")
    git("commit", "--no-gpg-sign", "-m", "c")
    commit_sha = git("rev-parse", "HEAD").stdout.decode().strip()
    git("update-index", "--add", "--cacheinfo", f"160000,{commit_sha},aaa-sub")
    _write_sqlite_db(tmp_path / "disguised")
    git("add", "disguised")
    tracked = guard.tracked_paths()
    assert "aaa-sub" in tracked and "disguised" in tracked
    assert guard.staged_database_paths(tracked) == {"disguised"}


@pytest.mark.skipif(sys.platform == "win32", reason="git update-index --cacheinfo rejects a newline in a path on Windows")
def test_repo_hygiene_accepts_newline_in_staged_path(tmp_path, monkeypatch):
    import scripts.check_repo_hygiene as guard

    git = _init_git(tmp_path, monkeypatch=monkeypatch, guard=guard)
    payload = tmp_path / "payload.bin"
    _write_sqlite_db(payload)
    blob_sha = git("hash-object", "-w", str(payload)).stdout.decode().strip()
    weird_path = "dir/with\nnewline"
    git("update-index", "--add", "--cacheinfo", f"100644,{blob_sha},{weird_path}")
    tracked = guard.tracked_paths()
    assert weird_path in tracked and guard.staged_database_paths(tracked) == {weird_path}


@pytest.mark.parametrize(("header", "path_name"), [
    (b"sub module missing\0", "sub module"),
    (b"a" * 40 + b" submodule\0", "absent-sub"),
])
def test_repo_hygiene_skips_missing_and_submodule_responses(monkeypatch, header, path_name):
    import scripts.check_repo_hygiene as guard

    process = _install_fake_cat_file(
        monkeypatch,
        _FakeCatFile(header + _resolved_record(b"b" * 40, b"blob", guard.SQLITE_MAGIC + b"\x00" * 48)),
    )
    assert guard.staged_database_paths([path_name, "disguised"]) == {"disguised"}
    assert bytes(process.stdin.frames) == f":{path_name}\0:disguised\0".encode()


def test_repo_hygiene_tolerates_an_absent_gitlink_from_the_local_git(tmp_path, monkeypatch):
    import scripts.check_repo_hygiene as guard

    git = _init_git(tmp_path, monkeypatch=monkeypatch, guard=guard)
    git("update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},sub module")
    _write_sqlite_db(tmp_path / "disguised")
    git("add", "disguised")
    tracked = guard.tracked_paths()
    assert "sub module" in tracked and "disguised" in tracked
    assert guard.staged_database_paths(tracked) == {"disguised"}


def test_repo_hygiene_reports_cat_file_that_closed_stdin_early(monkeypatch):
    import scripts.check_repo_hygiene as guard

    _install_fake_cat_file(monkeypatch, _FakeCatFile(returncode=0, refuse_writes_with=BrokenPipeError(32, "Broken pipe")))
    with pytest.raises(RuntimeError) as raised:
        guard.staged_database_paths(["disguised"])
    message = str(raised.value)
    assert "closed stdin early" in message and "rc=" not in message and "ended before" not in message


def test_repo_hygiene_fails_closed_when_cat_file_batch_fails(tmp_path, monkeypatch):
    import scripts.check_repo_hygiene as guard

    git = _init_git(tmp_path, monkeypatch=monkeypatch, guard=guard)
    _write_sqlite_db(tmp_path / "disguised")
    git("add", "disguised")
    real_popen = subprocess.Popen

    def failing_popen(args, *rest, **kwargs):
        if isinstance(args, (list, tuple)) and "cat-file" in list(args):
            args = ["git", "cat-file", "--batch", "--not-a-real-flag"]
        return real_popen(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", failing_popen)
    with pytest.raises(RuntimeError, match=r"cat-file|failed"):
        guard.staged_database_paths(["disguised"])
