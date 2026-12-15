#!/usr/bin/env python3
"""Exercise one unpacked Core bundle the way a user runs it.

Build a dictionary from an offline fixture, look up its one term, then
start a managed runtime and import that dictionary through its control
surface, the way a desktop client does. Only the fixture generator imports
the installed wheel. Run with the release build environment:
    python scripts/core_bundle_smoke.py --bundle dist/wuwaterm-core
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

# A managed session token is 64 lowercase hex characters. This one is not a
# credential: it lives only for the smoke process, which talks to a loopback
# server it started and then shuts down.
SESSION_TOKEN = "0" * 64
# The bearer a managed client presents for that session. Held in this process
# only and never printed.
MANAGED_AUTH = f"wtd1.local.{SESSION_TOKEN}"

# One exact term from the fixture, in both directions. Every surface is
# invented: the smoke proves the pipeline, and no game text is shipped.
PINNED_TERM = "测试角色"
PINNED_RENDERING = "Smoke Character"

# The legacy profile needs all seven tables, but only one record.
CONFIG_TABLES: dict[str, list[dict[str, object]]] = {
    "RoleInfo.json": [{"Id": 1, "Name": "RoleInfo_1_Name"}],
    "WeaponConf.json": [],
    "PhantomItem.json": [],
    "ItemInfo.json": [],
    "Skill.json": [],
    "PhantomFetterGroup.json": [],
    "Area.json": [],
}
ZH_TEXT = {"RoleInfo_1_Name": PINNED_TERM}
EN_TEXT = {"RoleInfo_1_Name": PINNED_RENDERING}


def prepare_source(root: Path) -> Path:
    """Write a minimal prepared source tree and its HTTP provenance metadata."""
    from wuwaterm.constants import get_source_profile

    profile = get_source_profile("dimbreath_legacy")
    (root / "ConfigDB").mkdir(parents=True)
    (root / "TextMap" / "zh-Hans").mkdir(parents=True)
    (root / "TextMap" / "en").mkdir(parents=True)
    for name, rows in CONFIG_TABLES.items():
        (root / "ConfigDB" / name).write_text(
            json.dumps(rows, ensure_ascii=False), encoding="utf-8"
        )
    for lang, mapping in (("zh-Hans", ZH_TEXT), ("en", EN_TEXT)):
        (root / "TextMap" / lang / "MultiText.json").write_text(
            json.dumps(mapping, ensure_ascii=False), encoding="utf-8"
        )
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
    """One authenticated managed-control request on the loopback server."""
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
        with urllib.request.urlopen(request, timeout=120) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise SystemExit(
            f"core bundle smoke: {method} {path} answered {exc.code}: {detail}"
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
            "dimbreath_legacy",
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
        log_path = root / "managed.log"
        with log_path.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                [
                    str(exe),
                    "serve",
                    "--local-managed",
                    "--data-dir",
                    str(managed),
                    "--auth-stdin",
                    "--port",
                    "0",
                ],
                cwd=root,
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
                document = read_handshake(process.stdout)
                if document.get("ready") is not True:
                    raise SystemExit(
                        f"core bundle smoke: managed runtime not ready: {document}"
                    )
                port = int(document["port"])
                # The data directory starts empty, so this is the real first-run
                # import a desktop performs: validate, copy and activate the
                # dictionary built above through the managed control surface.
                imported = request_json(
                    port, "POST", "/v1/local/data/import", {"path": str(terms_db)}
                )
                status = request_json(port, "GET", "/v1/local/data/status")
                identity = request_json(port, "GET", "/v1/dictionary")
            finally:
                if process.stdin is not None and not process.stdin.closed:
                    process.stdin.close()
                try:
                    returncode = process.wait(timeout=120)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    raise SystemExit(
                        "core bundle smoke: managed runtime did not stop"
                    ) from None
                if returncode != 0:
                    sys.stderr.write(log_path.read_text(encoding="utf-8", errors="replace"))
                    raise SystemExit(
                        f"core bundle smoke: managed runtime exited {returncode}"
                    )
        if imported.get("terms_ready") is not True or status.get("terms_ready") is not True:
            raise SystemExit(
                f"core bundle smoke: managed import did not activate the dictionary: "
                f"{imported} {status}"
            )
        if identity.get("revision") != imported.get("revision") or not identity.get(
            "term_count"
        ):
            raise SystemExit(
                f"core bundle smoke: managed runtime serves a different dictionary: "
                f"{identity} vs {imported}"
            )
    print(
        "Core bundle user-operations smoke ok:",
        manifest["version"],
        manifest["platform"],
        f"terms_ready={status['terms_ready']}",
        f"term_count={identity['term_count']}",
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
