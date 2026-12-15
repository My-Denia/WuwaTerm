#!/usr/bin/env python3
"""Exercise one unpacked Core bundle the way a user runs it.

Build a dictionary from an offline fixture, look up its one term, then
start a managed runtime with that revision. Only the fixture generator
imports the installed wheel. Run with the release build environment:
    python scripts/core_bundle_smoke.py --bundle dist/wuwaterm-core
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# A managed session token is 64 lowercase hex characters. This one is not a
# credential: it lives only for the smoke process, which talks to a loopback
# server it started and then shuts down.
SESSION_TOKEN = "0" * 64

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


def prepare_managed(data_dir: Path, terms_db: Path) -> Path:
    """Publish one built dictionary as the active managed revision."""
    revision = data_dir / "revisions" / "smoke"
    revision.mkdir(parents=True)
    shutil.copy2(terms_db, revision / "terms.db")
    active = {
        "format": 1,
        "revision": "smoke",
        "terms": True,
        "knowledge": False,
    }
    (data_dir / "active.json").write_text(
        json.dumps(active, indent=2, sort_keys=True), encoding="utf-8"
    )
    return data_dir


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


def handshake(stdout: str) -> dict[str, object]:
    for line in stdout.splitlines():
        text = line.strip()
        if text.startswith("{") and '"ready"' in text:
            document = json.loads(text)
            if isinstance(document, dict):
                return document
    raise SystemExit(f"core bundle smoke: no readiness handshake in {stdout!r}")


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

        managed = prepare_managed(root / "managed", terms_db)
        served = run(
            exe,
            "serve",
            "--local-managed",
            "--data-dir",
            str(managed),
            "--auth-stdin",
            "--port",
            "0",
            cwd=root,
            env=env,
            stdin=f"{SESSION_TOKEN}\n",
        )
        document = handshake(served.stdout)
    if document.get("ready") is not True or document.get("terms_ready") is not True:
        raise SystemExit(f"core bundle smoke: managed runtime not ready: {document}")
    print(
        "Core bundle user-operations smoke ok:",
        manifest["version"],
        manifest["platform"],
        f"terms_ready={document['terms_ready']}",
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
