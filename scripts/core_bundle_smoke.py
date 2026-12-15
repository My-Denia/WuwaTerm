#!/usr/bin/env python3
"""Exercise one unpacked Core bundle the way a user runs it.

Build a dictionary from an offline fixture, look its one term up, import it
into a managed runtime through the control surface a desktop client uses,
then build the companion knowledge database from the same fixture and query
its one character back over the same managed process configuration. Only the
fixture generator imports the installed wheel. Run with the release build
environment:
    python scripts/core_bundle_smoke.py --bundle dist/wuwaterm-core
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

# A managed session token is 64 lowercase hex characters. This one is not a
# credential: it lives only for the smoke process, which talks to a loopback
# server it started and then shuts down.
SESSION_TOKEN = "0" * 64
# The bearer a managed client presents for that session. Held in this process
# only and never printed.
MANAGED_AUTH = f"wtd1.local.{SESSION_TOKEN}"

# One fixture character: a resonator with a name and a nickname, the same
# minimal Arikatsu shape the runtime dual-db tests build. It stays inline
# because this smoke runs against an unpacked bundle, outside the checkout.
ROLE_ID = 1603
PINNED_TERM = "椿"
PINNED_RENDERING = "Camellya"
PINNED_NICK_TERM = "黑海岸执花"
PINNED_NICK_RENDERING = "Bloom Bearer"
PINNED_ROLE = f"resonator:{ROLE_ID}"

ZH_TEXT = {
    f"RoleInfo_{ROLE_ID}_Name": PINNED_TERM,
    f"RoleInfo_{ROLE_ID}_NickName": PINNED_NICK_TERM,
}
EN_TEXT = {
    f"RoleInfo_{ROLE_ID}_Name": PINNED_RENDERING,
    f"RoleInfo_{ROLE_ID}_NickName": PINNED_NICK_RENDERING,
}

# A managed runtime is only reachable on loopback. An empty proxy handler
# keeps a release environment's http_proxy from intercepting those requests.
LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def prepare_source(root: Path) -> Path:
    """Write a minimal Arikatsu source tree and its HTTP provenance metadata.

    The required-file list is the profile's own contract, so the fixture stays
    a valid source even when that list grows. Only the role table and the two
    TextMaps carry content; every other table is an empty array.
    """
    from wuwaterm.constants import ARIKATSU_REQUIRED_SOURCE_FILES, get_source_profile

    profile = get_source_profile("arikatsu")
    role = {
        "Id": ROLE_ID,
        "Name": f"RoleInfo_{ROLE_ID}_Name",
        "NickName": f"RoleInfo_{ROLE_ID}_NickName",
        "Introduction": "",
        "Tag": [],
        "ElementId": 0,
        "PartyId": 0,
        "InitWeaponItemId": 0,
    }
    texts = {"zh-Hans": ZH_TEXT, "en": EN_TEXT}
    for relative in ARIKATSU_REQUIRED_SOURCE_FILES:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if relative == "README.md":
            body = (
                "# WW_Data\n\n"
                f"> Game Version: {profile.expected_game_version}</br>\n"
                f"> Resource Version: {profile.expected_resource_version}</br>\n"
                f"> Changelist: {profile.expected_changelist}\n"
            )
        elif relative.startswith("Textmaps/"):
            mapping = texts.get(relative.split("/")[1], {})
            body = json.dumps(
                [{"Id": key, "Content": value} for key, value in mapping.items()],
                ensure_ascii=False,
            )
        elif relative == "BinData/role/roleinfo.json":
            body = json.dumps([role], ensure_ascii=False)
        else:
            body = "[]"
        path.write_text(body, encoding="utf-8")
    files = {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }
    metadata = {
        "format_version": 1,
        "fetch_method": "http",
        "profile": profile.name,
        "repo_url": profile.repo_url,
        "commit": profile.pinned_commit,
        "files": files,
    }
    (root / ".wuwaterm-source.json").write_text(
        json.dumps(metadata, indent=2, sort_keys=True), encoding="utf-8"
    )
    return root


def request_json(
    port: int, method: str, path: str, payload: dict[str, object] | None = None
) -> dict[str, object]:
    """One authenticated managed request on the loopback server."""
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=None if payload is None else json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {MANAGED_AUTH}",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with LOOPBACK_OPENER.open(request, timeout=120) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise SystemExit(
            f"core bundle smoke: {method} {path} answered {exc.code}: {detail}"
        ) from None
    except urllib.error.URLError as exc:
        raise SystemExit(
            f"core bundle smoke: {method} {path} failed: {exc.reason}"
        ) from None
    document = json.loads(body.decode("utf-8"))
    if not isinstance(document, dict):
        raise SystemExit(f"core bundle smoke: {method} {path} returned no document")
    return document


def read_handshake(stream) -> dict[str, object]:
    """The first readiness line the managed runtime prints on stdout."""
    while True:
        line = stream.readline()
        if not line:
            raise SystemExit(
                "core bundle smoke: managed runtime exited before its handshake"
            )
        text = line.strip()
        if text.startswith("{") and '"ready"' in text:
            document = json.loads(text)
            if isinstance(document, dict):
                return document


def run(
    exe: Path,
    *arguments: str,
    cwd: Path,
    env: dict[str, str],
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [str(exe), *arguments],
        cwd=cwd,
        env=env,
        input=stdin,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    if result.returncode != 0:
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        raise SystemExit(
            f"core bundle smoke: {exe.name} {' '.join(arguments)} "
            f"exited {result.returncode}"
        )
    return result


def _tail(path: Path, limit: int = 4000) -> str:
    """The end of a log file, or nothing when it cannot be read."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-limit:].strip()


def _stop(process: subprocess.Popen[str]) -> str | None:
    """Close both pipes and end one managed runtime.

    Returns a problem description instead of raising, so a caller that is
    already failing keeps its own error. Closing stdin is the shutdown the
    desktop parent performs; a child that does not stop is killed.
    """
    for stream in (process.stdin, process.stdout):
        if stream is not None and not stream.closed:
            with contextlib.suppress(OSError):
                stream.close()
    try:
        returncode = process.wait(timeout=120)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=120)
        return "managed runtime did not stop and was killed"
    if returncode != 0:
        return f"managed runtime exited {returncode}"
    return None


@contextlib.contextmanager
def managed_runtime(
    exe: Path,
    data_dir: Path,
    *,
    cwd: Path,
    env: dict[str, str],
    log_path: Path,
) -> Iterator[tuple[int, dict[str, object]]]:
    """Start one managed runtime and yield its port and handshake.

    The process is configured the way a desktop launches it, and both runs in
    this smoke use this one start/stop path. Whatever the body does, stdin and
    stdout are closed and the child is waited for or killed.
    """
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [
                str(exe),
                "serve",
                "--local-managed",
                "--data-dir",
                str(data_dir),
                "--auth-stdin",
                "--port",
                "0",
            ],
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(f"{SESSION_TOKEN}\n")
            process.stdin.flush()
            handshake = read_handshake(process.stdout)
            if handshake.get("ready") is not True:
                raise SystemExit(
                    f"core bundle smoke: managed runtime not ready: {handshake}"
                )
            yield int(handshake["port"]), handshake
        finally:
            problem = _stop(process)
        if problem is not None:
            raise SystemExit(f"core bundle smoke: {problem}\n{_tail(log_path)}")


def smoke(bundle: Path) -> None:
    manifest = json.loads((bundle / "core-manifest.json").read_text(encoding="utf-8"))
    exe = bundle / manifest["entrypoint"]
    if not exe.is_file():
        raise SystemExit(f"core bundle smoke: no entrypoint {exe}")
    # The bundle must run on its own: no checkout on the path, no PYTHON*
    # variables, and a working directory outside the source tree.
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    with tempfile.TemporaryDirectory(prefix="wuwaterm-core-ops-") as temporary:
        root = Path(temporary)
        source = prepare_source(root / "source")
        terms_db = root / "out" / "terms.db"

        run(
            exe,
            "build-db",
            "--data-dir",
            str(source),
            "--db",
            str(terms_db),
            "--profile",
            "arikatsu",
            "--atomic",
            cwd=root,
            env=env,
        )
        looked_up = run(
            exe, "lookup", PINNED_TERM, "--db", str(terms_db), cwd=root, env=env
        ).stdout.strip()
        if looked_up != PINNED_RENDERING:
            raise SystemExit(
                f"core bundle smoke: lookup {PINNED_TERM!r} returned {looked_up!r}, "
                f"expected {PINNED_RENDERING!r}"
            )

        managed = root / "managed"
        managed.mkdir()
        with managed_runtime(
            exe, managed, cwd=root, env=env, log_path=root / "managed.log"
        ) as (port, handshake):
            if handshake.get("terms_ready") is not False:
                raise SystemExit(
                    f"core bundle smoke: an empty data directory must not be "
                    f"terms_ready: {handshake}"
                )
            # The data directory starts empty, so this is the real first-run
            # import a desktop performs: validate, copy and activate the
            # dictionary built above through the managed control surface.
            imported = request_json(
                port, "POST", "/v1/local/data/import", {"path": str(terms_db)}
            )
            status = request_json(port, "GET", "/v1/local/data/status")
            identity = request_json(port, "GET", "/v1/dictionary")
        if imported.get("terms_ready") is not True or status.get("terms_ready") is not True:
            raise SystemExit(
                f"core bundle smoke: managed import did not activate the dictionary: "
                f"{imported} {status}"
            )
        if status.get("knowledge_ready") is not False:
            raise SystemExit(
                f"core bundle smoke: a dictionary imported alone must not be "
                f"knowledge_ready: {status}"
            )
        if identity.get("revision") != imported.get("revision") or not identity.get(
            "term_count"
        ):
            raise SystemExit(
                f"core bundle smoke: managed runtime serves a different dictionary: "
                f"{identity} vs {imported}"
            )

        # Build the companion from the same fixture against the dictionary the
        # runtime just imported, publish it beside that dictionary, and ask
        # the restarted runtime for the one character it describes.
        revision = imported.get("revision")
        if not isinstance(revision, str) or not revision:
            raise SystemExit(
                f"core bundle smoke: managed import returned no revision: {imported}"
            )
        imported_terms = managed / "revisions" / revision / "terms.db"
        knowledge_db = managed / "revisions" / revision / "knowledge.db"
        run(
            exe,
            "build-kb",
            "--data-dir",
            str(source),
            "--db",
            str(knowledge_db),
            "--terms-db",
            str(imported_terms),
            "--profile",
            "arikatsu",
            "--atomic",
            cwd=root,
            env=env,
        )
        active_path = managed / "active.json"
        active = json.loads(active_path.read_text(encoding="utf-8"))
        active["knowledge"] = True
        active_path.write_text(
            json.dumps(active, indent=2, sort_keys=True), encoding="utf-8"
        )

        with managed_runtime(
            exe, managed, cwd=root, env=env, log_path=root / "managed-knowledge.log"
        ) as (port, handshake):
            if handshake.get("terms_ready") is not True or handshake.get(
                "knowledge_ready"
            ) is not True:
                raise SystemExit(
                    f"core bundle smoke: managed runtime did not load the companion "
                    f"knowledge database: {handshake}"
                )
            status = request_json(port, "GET", "/v1/local/data/status")
            if status.get("knowledge_ready") is not True:
                raise SystemExit(
                    f"core bundle smoke: managed status lost the companion knowledge "
                    f"database: {status}"
                )
            answer = request_json(
                port,
                "POST",
                "/v1/knowledge/query",
                {"query": PINNED_RENDERING, "top_k": 5},
            )
            hits = answer.get("hits")
            if not isinstance(hits, list) or not any(
                isinstance(hit, dict) and hit.get("entity_id") == PINNED_ROLE
                for hit in hits
            ):
                raise SystemExit(
                    f"core bundle smoke: knowledge query {PINNED_RENDERING!r} did not "
                    f"return {PINNED_ROLE}: {answer}"
                )
    print(
        "Core bundle user-operations smoke ok:",
        manifest["version"],
        manifest["platform"],
        f"terms_ready={status['terms_ready']}",
        f"knowledge_ready={status['knowledge_ready']}",
        f"term_count={identity['term_count']}",
        f"knowledge_query={PINNED_ROLE}",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--bundle",
        type=Path,
        required=True,
        help="extracted Core bundle directory (holds core-manifest.json)",
    )
    args = parser.parse_args(argv)
    smoke(args.bundle)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
