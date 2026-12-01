#!/usr/bin/env python3
"""Prepare fresh protocol-2 real-Docker acceptance cases for the current Git HEAD.

Generates:
- Two genuine completed-artifact API delivery bundles built via
  ``scripts/build-delivery.sh`` (``HEAD^1`` as old, ``HEAD`` as new).
- A local legacy tag on the old image for protocol-2 legacy adoption.
- Pinned standalone ``docker-compose`` binary + ``.sha256`` sidecar.
- Clean, isolated Git clones under ``goal-runs/full3-implementation/cases/<name>``
  with both API artifacts acquired via ``scripts/component_artifact.py acquire``.
- ``goal-runs/full3-implementation/cases.json`` consumed by
  ``tests/test_component_full_docker.py``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
CASE_NAMES = (
    "normal-running",
    "normal-stopped",
    "handoff-runtime-to-full",
    "handoff-full-to-runtime",
    "crash-promotion",
    "dual-db-lifecycle",
    "dual-db-crash-kb-only",
    "dual-db-install-keep-degrade",
)


def _clean_git_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GIT_", "PYTHON"))
    }
    env.update(
        PATH="/usr/local/bin:/usr/bin:/bin",
        LANG="C.UTF-8",
        LC_ALL="C",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        GIT_ATTR_NOSYSTEM="1",
    )
    return env


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 900,
) -> str:
    result = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        sys.stderr.write(
            f"[prepare_component_full_docker_cases] command failed (rc={result.returncode}): {cmd}\n"
        )
        if result.stdout:
            sys.stderr.write("--- stdout ---\n" + result.stdout + "\n")
        if result.stderr:
            sys.stderr.write("--- stderr ---\n" + result.stderr + "\n")
        sys.stderr.flush()
        raise RuntimeError(
            f"command failed ({result.returncode}): {cmd}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result.stdout.strip()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _find_compose_binary() -> Path:
    override = os.environ.get("DOCKER_COMPOSE_BIN")
    candidates = [
        *([] if not override else [Path(override)]),
        Path("/usr/libexec/docker/cli-plugins/docker-compose"),
        Path("/usr/local/lib/docker/cli-plugins/docker-compose"),
        Path("/usr/bin/docker-compose"),
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise RuntimeError(
        "standalone docker-compose v2 binary not found; set DOCKER_COMPOSE_BIN"
    )


def _pull_dockerfile_bases(repo: Path) -> None:
    dockerfile = repo / "deploy/Dockerfile"
    stages: set[str] = set()
    pulled: set[str] = set()
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        parts = line.strip().split()
        if len(parts) < 2 or parts[0].upper() != "FROM":
            continue
        ref = parts[1]
        if ref.lower() not in stages and ref not in pulled:
            probe = subprocess.run(
                ["docker", "image", "inspect", "--format", "{{.Id}}", ref],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if probe.returncode != 0:
                _run(["docker", "pull", ref], timeout=300)
            pulled.add(ref)
        if len(parts) >= 4 and parts[2].upper() == "AS":
            stages.add(parts[3].lower())


def _build_api_bundle(repo: Path, delivery_out: Path, commit: str) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHON"] = sys.executable
    out = _run(
        [
            "bash",
            str(repo / "scripts/build-delivery.sh"),
            "--product",
            "api",
            "--source",
            str(repo),
            "--out",
            str(delivery_out),
            "--commit",
            commit,
        ],
        cwd=repo,
        env=env,
        timeout=900,
    )
    sealed = json.loads(out)
    bundle_json = Path(sealed["bundle"]).resolve(strict=True)
    attempt_dir = bundle_json.parent.parent
    source_tar = (attempt_dir / "inputs/source.tar").resolve(strict=True)
    return {
        "bundle_dir": str(bundle_json.parent),
        "bundle_json": str(bundle_json),
        "bundle_sha256": sealed["bundle_sha256"],
        "source_tar": str(source_tar),
    }


def _acquire_bundle(case_root: Path, bundle: dict[str, str]) -> dict[str, str]:
    out = _run(
        [
            sys.executable,
            "-I",
            "-B",
            str(case_root / "scripts/component_artifact.py"),
            "acquire",
            "--bundle",
            bundle["bundle_json"],
            "--root",
            str(case_root),
            "--source-archive",
            bundle["source_tar"],
        ],
        cwd=case_root,
        timeout=300,
    )
    payload = json.loads(out)
    receipt = payload["receipt"]
    acq_id = receipt["acquisition_id"]
    receipt_path = (
        case_root / ".deployments/artifacts/acquisitions" / f"{acq_id}.json"
    ).resolve(strict=True)
    return {
        "receipt_path": str(receipt_path),
        "acquisition_id": acq_id,
        "native_image_id": receipt["native_image_id"],
        "bundle_sha256": receipt["bundle_sha256"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out",
        type=Path,
        default=ROOT / "goal-runs/full3-implementation",
        help="output directory under goal-runs/full3-implementation",
    )
    parser.add_argument(
        "--cases",
        default="",
        help="optional comma-separated subset of case names to prepare (default: all 8)",
    )
    args = parser.parse_args(argv)

    if args.cases:
        selected_cases = tuple(item.strip() for item in args.cases.split(",") if item.strip())
        unknown = [name for name in selected_cases if name not in CASE_NAMES]
        if unknown or not selected_cases or len(set(selected_cases)) != len(selected_cases):
            raise RuntimeError(f"invalid --cases selection: {args.cases!r} (allowed: {CASE_NAMES})")
    else:
        selected_cases = CASE_NAMES

    area = args.out.resolve()
    if area.exists():
        shutil.rmtree(area)
    area.mkdir(parents=True, mode=0o700)

    git_env = _clean_git_env()
    head = _run(["git", "-C", str(ROOT), "rev-parse", "--verify", "HEAD^{commit}"], env=git_env)
    tree = _run(["git", "-C", str(ROOT), "rev-parse", "--verify", "HEAD^{tree}"], env=git_env)
    old_commit = _run(["git", "-C", str(ROOT), "rev-parse", "--verify", "HEAD^1^{commit}"], env=git_env)
    if old_commit == head:
        raise RuntimeError("HEAD and HEAD^1 must be distinct commits")

    # Ensure deploy/Dockerfile base images are present locally for build-delivery.sh --pull=false.
    _pull_dockerfile_bases(ROOT)

    # Pin standalone docker-compose binary + .sha256 sidecar.
    compose_src = _find_compose_binary()
    compose_version = _run([str(compose_src), "version"], timeout=30)
    sys.stderr.write(f"[prepare_component_full_docker_cases] compose={compose_src} ({compose_version})\n")
    sys.stderr.flush()
    bin_dir = area / "bin"
    bin_dir.mkdir(mode=0o700)
    compose_dst = bin_dir / "docker-compose"
    shutil.copy2(compose_src, compose_dst)
    compose_dst.chmod(0o555)
    compose_sha = _sha256(compose_dst)
    compose_sum = bin_dir / "docker-compose.sha256"
    compose_sum.write_text(f"{compose_sha}  {compose_dst.name}\n", encoding="ascii")
    compose_sum.chmod(0o444)

    # Build two real protocol-2 completed-artifact API bundles outside all case roots.
    deliveries = area / "deliveries"
    deliveries.mkdir(mode=0o700)
    old_bundle = _build_api_bundle(ROOT, deliveries / "old", old_commit)
    new_bundle = _build_api_bundle(ROOT, deliveries / "new", head)

    legacy_tag = f"wuwaterm-api:legacy-{old_commit[:12]}"
    cases_dir = area / "cases"
    cases_dir.mkdir(mode=0o700)

    cases: dict[str, dict[str, str]] = {}
    tagged_legacy = False
    for name in selected_cases:
        case_root = (cases_dir / name).resolve()
        _run(
            ["git", "clone", "--no-hardlinks", "--no-checkout", str(ROOT), str(case_root)],
            env=git_env,
        )
        _run(
            ["git", "-C", str(case_root), "fetch", "--no-tags", str(ROOT), head, old_commit],
            env=git_env,
        )
        _run(["git", "-C", str(case_root), "checkout", "--detach", head], env=git_env)
        assert _run(["git", "-C", str(case_root), "rev-parse", "--verify", "HEAD^{commit}"], env=git_env) == head
        assert _run(["git", "-C", str(case_root), "rev-parse", "--verify", "HEAD^{tree}"], env=git_env) == tree
        assert _run(["git", "-C", str(case_root), "rev-parse", "--verify", f"{old_commit}^{{commit}}"], env=git_env) == old_commit

        (case_root / ".deployments").mkdir(mode=0o700, exist_ok=True)
        old_acq = _acquire_bundle(case_root, old_bundle)
        new_acq = _acquire_bundle(case_root, new_bundle)
        if not tagged_legacy:
            _run(["docker", "tag", old_acq["native_image_id"], legacy_tag])
            tagged_legacy = True

        cases[name] = {
            "root": str(case_root),
            "api_old_artifact": old_acq["receipt_path"],
            "api_new_artifact": new_acq["receipt_path"],
            "legacy_image_ref": legacy_tag,
            "source_b_commit": old_commit,
        }

    manifest_path = area / "cases.json"
    payload = {
        "source_commit": head,
        "source_tree": tree,
        "compose_path": str(compose_dst.resolve(strict=True)),
        "compose_sha256": compose_sha,
        "cases": cases,
    }
    manifest_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    manifest_path.chmod(0o444)
    print(json.dumps({"cases_json": str(manifest_path), "source_commit": head, "case_count": len(cases)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
