"""Tests for scripts/check_release_manifest.py and release manifest integrity."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import tomllib

import pytest

from scripts import check_release_manifest as gate

ROOT = Path(__file__).resolve().parents[1]


def _copy_manifest_inputs(tmp_path: Path) -> Path:
    for rel in (
        "pyproject.toml",
        "contracts/products.json",
        "contracts/web-ref.txt",
        "contracts/windows-ref.txt",
        "contracts/ci-source-epochs.json",
        "docs/api/openapi.json",
        "docs/products.md",
    ):
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dest)
    return tmp_path


def _recorded_core_version(root: Path) -> str:
    manifest = json.loads(
        (root / "contracts" / "products.json").read_text(encoding="utf-8")
    )
    core = next(item for item in manifest["products"] if item["id"] == "core")
    return core["release"]["version"]


def _bump_patch(version: str, delta: int) -> str:
    major, minor, patch = (int(part) for part in version.split("."))
    return f"{major}.{minor}.{patch + delta}"


def _older_version(version: str) -> str:
    major, minor, patch = (int(part) for part in version.split("."))
    if patch > 0:
        return f"{major}.{minor}.{patch - 1}"
    if minor > 0:
        return f"{major}.{minor - 1}.0"
    if major > 0:
        return f"{major - 1}.0.0"
    raise ValueError(f"cannot construct older semver below {version!r}")


def test_real_repository_release_manifest_converges() -> None:
    assert gate.check_manifest(ROOT) == []
    assert gate.main(["--root", str(ROOT)]) == 0


def test_core_version_bump_ahead_of_snapshot_is_allowed_when_openapi_matches(
    tmp_path: Path,
) -> None:
    """Release prep bumps pyproject.toml + openapi.json before products.json is tagged."""
    root = _copy_manifest_inputs(tmp_path)

    pyproject_path = root / "pyproject.toml"
    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    current_pkg_ver = tomllib.loads(pyproject_text)["project"]["version"]
    next_version = _bump_patch(current_pkg_ver, 1)
    pyproject_path.write_text(
        pyproject_text.replace(
            f'version = "{current_pkg_ver}"', f'version = "{next_version}"', 1
        ),
        encoding="utf-8",
    )

    openapi_path = root / "docs" / "api" / "openapi.json"
    openapi = json.loads(openapi_path.read_text(encoding="utf-8"))
    openapi["info"]["version"] = next_version
    openapi_path.write_text(
        json.dumps(openapi, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    assert gate.check_manifest(root) == []
    assert gate.main(["--root", str(root)]) == 0


def test_core_version_regression_below_snapshot_is_rejected(tmp_path: Path) -> None:
    root = _copy_manifest_inputs(tmp_path)
    recorded = _recorded_core_version(root)
    older_version = _older_version(recorded)

    pyproject_path = root / "pyproject.toml"
    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    current_pkg_ver = tomllib.loads(pyproject_text)["project"]["version"]
    pyproject_path.write_text(
        pyproject_text.replace(
            f'version = "{current_pkg_ver}"', f'version = "{older_version}"', 1
        ),
        encoding="utf-8",
    )

    openapi_path = root / "docs" / "api" / "openapi.json"
    openapi = json.loads(openapi_path.read_text(encoding="utf-8"))
    openapi["info"]["version"] = older_version
    openapi_path.write_text(
        json.dumps(openapi, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    errors = gate.check_manifest(root)
    assert any("core version regression" in err for err in errors), errors
    assert gate.main(["--root", str(root)]) == 1


def test_pyproject_and_openapi_mismatch_is_rejected(tmp_path: Path) -> None:
    root = _copy_manifest_inputs(tmp_path)

    pyproject_path = root / "pyproject.toml"
    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    current_pkg_ver = tomllib.loads(pyproject_text)["project"]["version"]
    next_version = _bump_patch(current_pkg_ver, 1)
    pyproject_path.write_text(
        pyproject_text.replace(
            f'version = "{current_pkg_ver}"', f'version = "{next_version}"', 1
        ),
        encoding="utf-8",
    )

    errors = gate.check_manifest(root)
    assert any("core/openapi version mismatch" in err for err in errors), errors
    assert gate.main(["--root", str(root)]) == 1


def test_release_manifest_gate_rejects_mismatched_markdown_link_target(
    tmp_path: Path,
) -> None:
    """Link label saying v0.7.0 while URL still points to v0.6.0 must fail."""
    root = _copy_manifest_inputs(tmp_path)
    manifest = json.loads(
        (root / "contracts" / "products.json").read_text(encoding="utf-8")
    )
    web = next(item for item in manifest["products"] if item["id"] == "web")
    web_tag = web["release"]["tag"]
    prev_tag = web["previous_release"]["tag"]
    current_url = web["release"]["url"]
    stale_url = web["previous_release"]["url"]

    products_md = root / "docs" / "products.md"
    text = products_md.read_text(encoding="utf-8")
    assert f"[{web_tag}]({current_url})" in text
    assert f"[Web {web_tag} 发布页]({current_url})" in text

    # Keep the visible label as current tag, point only the URL at the previous tag.
    tampered = text.replace(
        f"[{web_tag}]({current_url})", f"[{web_tag}]({stale_url})"
    ).replace(
        f"[Web {web_tag} 发布页]({current_url})",
        f"[Web {web_tag} 发布页]({stale_url})",
    )
    assert prev_tag in stale_url
    products_md.write_text(tampered, encoding="utf-8")

    errors = gate.check_manifest(root)
    assert any("top section missing link" in err for err in errors), errors
    assert any("row 'Web' release" in err for err in errors), errors
    assert gate.main(["--root", str(root)]) == 1


@pytest.mark.parametrize(
    ("rel_path", "mutator", "expected_fragment"),
    [
        (
            "contracts/web-ref.txt",
            lambda _text: "0" * 40 + "\n",
            "web pin drift",
        ),
        (
            "contracts/windows-ref.txt",
            lambda _text: "1" * 40 + "\n",
            "windows pin drift",
        ),
    ],
)
def test_release_manifest_gate_rejects_pin_drift(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    rel_path: str,
    mutator,
    expected_fragment: str,
) -> None:
    root = _copy_manifest_inputs(tmp_path)
    target = root / rel_path
    target.write_text(mutator(target.read_text(encoding="utf-8")), encoding="utf-8")

    errors = gate.check_manifest(root)
    assert any(expected_fragment in err for err in errors), errors
    assert gate.main(["--root", str(root)]) == 1
    captured = capsys.readouterr()
    assert expected_fragment in captured.err


def test_release_manifest_gate_rejects_bad_ci_pins_and_contracts(tmp_path: Path) -> None:
    root = _copy_manifest_inputs(tmp_path)
    epochs_path = root / "contracts" / "ci-source-epochs.json"
    epochs = json.loads(epochs_path.read_text(encoding="utf-8"))
    epochs["consumers"]["web_revision"] = "a" * 40
    epochs_path.write_text(json.dumps(epochs, indent=2) + "\n", encoding="utf-8")

    errors = gate.check_manifest(root)
    assert any("web_revision" in err for err in errors), errors


def _move_web_release(root: Path, version: str, tag: str, repository: str) -> None:
    """Rewrite the recorded Web release and the docs links that describe it."""
    manifest_path = root / "contracts" / "products.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    web = next(item for item in manifest["products"] if item["id"] == "web")
    old = web["release"]
    old_version, old_tag, old_url = old["version"], old["tag"], old["url"]
    url = f"https://github.com/{repository}/releases/tag/{tag}"
    old.update(version=version, tag=tag, url=url)
    web["source_version"] = version
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    products_md = root / "docs" / "products.md"
    text = products_md.read_text(encoding="utf-8")
    text = text.replace(
        f"[Web {old_tag} 发布页]({old_url})", f"[Web v{version} 发布页]({url})", 1
    )
    lines = text.splitlines(keepends=True)
    (index,) = (i for i, line in enumerate(lines) if line.startswith("| Web |"))
    row = lines[index]
    source = f"源码 `{old_version}`"
    assert source in row.split("|")[2], row
    lines[index] = row.replace(source, f"源码 `{version}`", 1).replace(
        f"[{old_tag}]({old_url})", f"[v{version}]({url})", 1
    )
    products_md.write_text("".join(lines), encoding="utf-8")


@pytest.mark.parametrize(
    ("version", "tag", "repository"),
    [
        ("0.17.0", "v0.17.0", "My-Denia/WuwaTerm-Web"),
        ("0.17.9", "v0.17.9", "My-Denia/WuwaTerm-Web"),
        ("0.18.0", "web-v0.18.0", "My-Denia/WuwaTerm"),
    ],
)
def test_web_release_identity_follows_the_release_host(
    tmp_path: Path, version: str, tag: str, repository: str
) -> None:
    root = _copy_manifest_inputs(tmp_path)
    _move_web_release(root, version, tag, repository)

    assert gate.check_manifest(root) == []


@pytest.mark.parametrize(
    ("version", "tag", "repository"),
    [
        ("0.17.9", "web-v0.17.9", "My-Denia/WuwaTerm"),
        ("0.18.0", "v0.18.0", "My-Denia/WuwaTerm-Web"),
        ("0.18.0", "web-v0.18.0", "My-Denia/WuwaTerm-Web"),
    ],
)
def test_web_release_identity_rejects_the_other_line(
    tmp_path: Path, version: str, tag: str, repository: str
) -> None:
    root = _copy_manifest_inputs(tmp_path)
    _move_web_release(root, version, tag, repository)

    errors = gate.check_manifest(root)
    assert any("release.tag" in err or "release.url" in err for err in errors), errors


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def test_products_json_preserves_full_previous_and_archived_release_digests() -> None:
    manifest = json.loads(
        (ROOT / "contracts" / "products.json").read_text(encoding="utf-8")
    )
    products = manifest["products"]
    assert products

    for product in products:
        pid = product["id"]
        release = product["release"]
        previous = product["previous_release"]
        archived = product["archived_releases"]
        assert isinstance(release, dict), pid
        assert isinstance(previous, dict), pid
        assert isinstance(archived, list) and archived, pid

        entries = [release, previous, *archived]
        seen_tags: set[str] = set()
        for entry in entries:
            assert isinstance(entry, dict), pid
            tag = entry.get("tag")
            assert isinstance(tag, str) and tag.strip(), pid
            assert tag not in seen_tags, f"{pid} duplicate tag {tag}"
            seen_tags.add(tag)

            note = entry.get("note")
            assert isinstance(note, str) and note.strip(), f"{pid} {tag} missing note"

            asset_sha256 = entry.get("asset_sha256")
            assert isinstance(asset_sha256, dict) and asset_sha256, (
                f"{pid} {tag} missing asset_sha256"
            )
            for asset_name, digest in asset_sha256.items():
                assert isinstance(asset_name, str) and asset_name.strip(), (
                    f"{pid} {tag} invalid asset key"
                )
                assert isinstance(digest, str) and _SHA256_RE.fullmatch(digest), (
                    f"{pid} {tag} invalid sha256 for {asset_name}: {digest!r}"
                )

            assets = entry.get("assets")
            if assets is not None:
                assert isinstance(assets, list) and len(assets) == len(set(assets)), (
                    f"{pid} {tag} duplicate assets"
                )
                assert set(assets) == set(asset_sha256), (
                    f"{pid} {tag} assets vs asset_sha256 mismatch"
                )

            builds = entry.get("builds")
            if isinstance(builds, dict):
                assert builds, f"{pid} {tag} empty builds"
                for build_name, build in builds.items():
                    assert isinstance(build, dict), f"{pid} {tag} {build_name}"
                    for field in ("manifest", "archive"):
                        filename = build.get(field)
                        assert (
                            isinstance(filename, str)
                            and filename in asset_sha256
                        ), f"{pid} {tag} {build_name}.{field} missing from asset_sha256"
                        if assets is not None:
                            assert filename in assets, (
                                f"{pid} {tag} {build_name}.{field} missing from assets"
                            )


# --------------------------------------------------------------------------
# release-manifest.json documents
# --------------------------------------------------------------------------

RELEASE_VERSION = "0.29.0"
DATA_COMMIT = "a96f6c6e87717d528a340de37374d9fc5a5ba563"

API_PROTOCOL = {
    "version": "v1",
    "min_client_protocol": "v1",
    "max_client_protocol": "v1",
    "local_control_version": "local-v1",
}
SELFHOST_REQUIRES = {
    "docker": True,
    "docker_compose_v2": True,
    "curl": True,
    "python3_for_web": True,
}


def _release_workflow() -> str:
    return (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")


def _release_manifest(
    *, version: str = RELEASE_VERSION, manifest_version: int = 2
) -> dict:
    payload = {
        f"wuwaterm-{version}-py3-none-any.whl": "1" * 64,
        f"wuwaterm-{version}.tar.gz": "2" * 64,
        "wuwaterm_text_kernel-0.1.0-cp311-abi3-manylinux_2_34_x86_64.whl": "3" * 64,
        "wuwaterm_text_kernel-0.1.0-cp311-abi3-win_amd64.whl": "4" * 64,
        f"wuwaterm-text-kernel-wasm-{version}.tar.gz": "5" * 64,
    }
    document = {
        "tag": f"v{version}",
        "version": version,
        "source_commit": "a" * 40,
        "built_utc": "2026-12-16T00:00:00Z",
        "dry_run": False,
        "images": {
            "runtime": {
                "name": "ghcr.io/my-denia/wuwaterm",
                "tags": ["sha-abcdef0"],
                "digest": "sha256:" + "b" * 64,
            },
            "builder": {
                "name": "ghcr.io/my-denia/wuwaterm-builder",
                "tags": ["sha-abcdef0"],
                "digest": "sha256:" + "c" * 64,
            },
        },
        "assets": [{"name": name, "sha256": digest} for name, digest in payload.items()],
        "native_wheels": sorted(n for n in payload if n.startswith("wuwaterm_text_kernel-")),
        "wasm_bundle": f"wuwaterm-text-kernel-wasm-{version}.tar.gz",
        "data": {
            "profile": "arikatsu",
            "repo": "https://github.com/Arikatsu/WutheringWaves_Data",
            "commit": DATA_COMMIT,
            "game_version": "3.8.0",
            "resource_version": "3.8.9",
            "changelist": "9436312",
        },
    }
    if manifest_version == 1:
        return document
    additions = {
        f"wuwaterm-core-{version}-windows-x64.zip": "6" * 64,
        f"wuwaterm-core-{version}-linux-x64.tar.gz": "7" * 64,
        f"wuwaterm-selfhost-{version}.tar.gz": "8" * 64,
    }
    payload.update(additions)
    document["assets"].extend(
        {"name": name, "sha256": digest} for name, digest in additions.items()
    )
    document.update(
        {
            "manifest_version": 2,
            "api_protocol": dict(API_PROTOCOL),
            "data_contract": {
                "terms_schema_version": 3,
                "min_readable_terms_schema": 2,
                "kb_builder_version": "2",
                "data_profile": "arikatsu",
                "game_version": "3.8.0",
                "data_commit": DATA_COMMIT,
            },
            "core_bundles": {
                "windows-x64": {
                    "filename": f"wuwaterm-core-{version}-windows-x64.zip",
                    "sha256": additions[f"wuwaterm-core-{version}-windows-x64.zip"],
                    "size": 1234,
                    "entrypoint": "wuwaterm-core.exe",
                },
                "linux-x64": {
                    "filename": f"wuwaterm-core-{version}-linux-x64.tar.gz",
                    "sha256": additions[f"wuwaterm-core-{version}-linux-x64.tar.gz"],
                    "size": 2345,
                    "entrypoint": "wuwaterm-core",
                },
            },
            "selfhost": {
                "format": "wuwaterm-selfhost-v1",
                "filename": f"wuwaterm-selfhost-{version}.tar.gz",
                "sha256": additions[f"wuwaterm-selfhost-{version}.tar.gz"],
                "size": 3456,
                "manifest": "selfhost-manifest.json",
                "entrypoint": "deploy/setup.sh",
                "requires": dict(SELFHOST_REQUIRES),
            },
        }
    )
    return document


def test_release_manifest_document_v1_is_still_accepted() -> None:
    assert gate.check_release_manifest_document(_release_manifest(manifest_version=1)) == []


def test_release_manifest_document_v2_matches_the_workflow() -> None:
    assert gate.check_release_manifest_document(_release_manifest(), _release_workflow()) == []


def test_release_manifest_document_v2_rejects_a_dry_run_with_published_digests() -> None:
    document = _release_manifest()
    document["dry_run"] = True
    errors = gate.check_release_manifest_document(document)
    assert any("not null in a dry run" in err for err in errors), errors


def test_release_manifest_document_v2_requires_the_core_bundles() -> None:
    document = _release_manifest()
    del document["core_bundles"]
    errors = gate.check_release_manifest_document(document, _release_workflow())
    assert any("core_bundles" in err for err in errors), errors


def test_release_manifest_document_v2_rejects_a_tampered_core_bundle_digest() -> None:
    document = _release_manifest()
    document["core_bundles"]["windows-x64"]["sha256"] = "0" * 64
    errors = gate.check_release_manifest_document(document)
    assert any("core_bundles.windows-x64.sha256" in err for err in errors), errors


def test_release_manifest_document_v2_rejects_a_tampered_selfhost_digest() -> None:
    document = _release_manifest()
    document["selfhost"]["sha256"] = "0" * 64
    errors = gate.check_release_manifest_document(document)
    assert any("selfhost.sha256" in err for err in errors), errors


def test_release_manifest_document_v2_rejects_a_missing_selfhost() -> None:
    document = _release_manifest()
    del document["selfhost"]
    errors = gate.check_release_manifest_document(document)
    assert any("selfhost" in err for err in errors), errors


def test_release_manifest_document_v2_rejects_asset_count_drift_with_the_workflow() -> None:
    workflow = _release_workflow()
    assert '-ne 10 ]' in workflow
    errors = gate.check_release_manifest_document(
        _release_manifest(), workflow.replace('-ne 10 ]', '-ne 7 ]')
    )
    assert any("draft asset count" in err for err in errors), errors


def test_release_manifest_document_v2_rejects_checksum_glob_drift_with_the_workflow() -> None:
    workflow = _release_workflow()
    assert "sha256sum *.whl *.tar.gz *.zip > SHA256SUMS" in workflow
    errors = gate.check_release_manifest_document(
        _release_manifest(),
        workflow.replace(
            "sha256sum *.whl *.tar.gz *.zip > SHA256SUMS",
            "sha256sum *.whl *.tar.gz > SHA256SUMS",
        ),
    )
    assert any("SHA256SUMS globs" in err for err in errors), errors


def test_release_manifest_document_cli_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "release-manifest.json"
    path.write_text(json.dumps(_release_manifest()), encoding="utf-8")
    assert gate.main(["--manifest", str(path)]) == 0
    document = _release_manifest()
    document["selfhost"]["sha256"] = "0" * 64
    path.write_text(json.dumps(document), encoding="utf-8")
    assert gate.main(["--manifest", str(path)]) == 1
