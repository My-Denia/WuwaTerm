#!/usr/bin/env python3
"""Verify release contracts: product metadata drift, and a release manifest document.

With no ``--manifest``, checks that ``contracts/products.json`` matches
``pyproject.toml``, ``docs/api/openapi.json``, ``contracts/web-ref.txt``,
``contracts/windows-ref.txt``, ``contracts/ci-source-epochs.json``, and the
current-status sections (including Markdown link target URLs) of
``docs/products.md``.

Allows ``pyproject.toml`` and ``docs/api/openapi.json`` to advance ahead of
``contracts/products.json`` during release preparation (as long as both match
each other and are >= the recorded Core release version).

With ``--manifest PATH``, checks a generated ``release-manifest.json``
instead. Schema v1 documents (no ``manifest_version``) must carry the
original fields unchanged. A ``manifest_version`` of 2 additionally has to
carry ``api_protocol``, ``data_contract``, ``core_bundles`` and ``selfhost``,
with every bundle-recorded filename and sha256 agreeing with ``assets``, and
the counts and checksum globs it implies agreeing with
``.github/workflows/release.yml``. ``workbench_bundles`` is the full
workbench package beside each lightweight Core bundle; it is optional so a
manifest written before it existed still validates, and when present it is
checked as strictly as ``core_bundles``.

Usage:
    python scripts/check_release_manifest.py
    python scripts/check_release_manifest.py --manifest staging/release-manifest.json
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_PRODUCT_IDS = ("core", "telegram", "windows", "web")
TABLE_ROW_NAMES = {
    "core": "Core / API",
    "telegram": "Telegram",
    "windows": "Windows",
    "web": "Web",
}
SHA40 = re.compile(r"[0-9a-f]{40}\Z")
VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+\Z")
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")

# The release-manifest.json contract. v1 is the original document and stays
# valid unchanged; v2 adds fields, never renames or retypes a v1 one.
MANIFEST_V1_KEYS = (
    "tag",
    "version",
    "source_commit",
    "built_utc",
    "dry_run",
    "images",
    "assets",
    "native_wheels",
    "wasm_bundle",
    "data",
)
API_PROTOCOL_KEYS = (
    "version",
    "min_client_protocol",
    "max_client_protocol",
    "local_control_version",
)
DATA_CONTRACT_KEYS = (
    "terms_schema_version",
    "min_readable_terms_schema",
    "kb_builder_version",
    "data_profile",
    "game_version",
    "data_commit",
)
CORE_BUNDLE_PLATFORMS = {"windows-x64": ".zip", "linux-x64": ".tar.gz"}
CORE_BUNDLE_ENTRYPOINTS = {
    "windows-x64": "wuwaterm-core.exe",
    "linux-x64": "wuwaterm-core",
}
WORKBENCH_BUNDLE_PLATFORMS = CORE_BUNDLE_PLATFORMS
WORKBENCH_WEB_ENTRYPOINT = "wuwaterm-core/web/index.html"
SELFHOST_FORMAT = "wuwaterm-selfhost-v1"
SELFHOST_MANIFEST = "selfhost-manifest.json"
SELFHOST_ENTRYPOINT = "deploy/setup.sh"
SELFHOST_REQUIRES = {
    "docker": True,
    "docker_compose_v2": True,
    "curl": True,
    "python3_for_web": True,
}
BUILT_UTC_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
IMAGE_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")


def _missing(document: dict[str, Any], keys: tuple[str, ...]) -> list[str]:
    return [key for key in keys if key not in document]


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_semver(version: str) -> tuple[int, int, int] | None:
    if not VERSION_RE.fullmatch(version):
        return None
    major, minor, patch = version.split(".")
    return (int(major), int(minor), int(patch))


def _parse_products_table(text: str) -> dict[str, tuple[str, str, str]]:
    """Return ``{product_label: (snapshot_col, release_col, adoption_col)}``."""
    section = text.split("## 版本与兼容", 1)[-1]
    rows: dict[str, tuple[str, str, str]] = {}
    for line in section.splitlines():
        if not line.startswith("|"):
            if rows:
                break
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 4 or cells[0] in {"产品", "---"} or set(cells[0]) == {"-"}:
            continue
        rows[cells[0]] = (cells[1], cells[2], cells[3])
    return rows


def check_manifest(root: Path) -> list[str]:
    """Return a list of drift or schema errors; empty list means consistent."""
    errors: list[str] = []

    manifest_path = root / "contracts" / "products.json"
    if not manifest_path.is_file():
        return [f"missing manifest: {manifest_path}"]
    manifest = _load_json(manifest_path)
    if manifest.get("schema") != 1:
        errors.append(
            f"contracts/products.json: expected schema 1, got {manifest.get('schema')!r}"
        )

    raw_products = manifest.get("products")
    if not isinstance(raw_products, list):
        return [*errors, "contracts/products.json: products must be a list"]

    by_id: dict[str, dict[str, Any]] = {}
    for item in raw_products:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            errors.append("contracts/products.json: product entry missing string id")
            continue
        pid = item["id"]
        if pid in by_id:
            errors.append(f"contracts/products.json: duplicate product id {pid!r}")
        by_id[pid] = item

    for pid in EXPECTED_PRODUCT_IDS:
        if pid not in by_id:
            errors.append(f"contracts/products.json: missing product {pid!r}")

    if errors:
        return errors

    for pid in EXPECTED_PRODUCT_IDS:
        product = by_id[pid]
        release = product.get("release")
        main = product.get("main")
        if not isinstance(release, dict) or not isinstance(main, dict):
            errors.append(f"{pid}: missing release or main object")
            continue
        version = release.get("version")
        tag = release.get("tag")
        source_commit = release.get("source_commit")
        main_commit = main.get("commit")
        if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
            errors.append(f"{pid}: invalid release.version {version!r}")
        if tag != f"v{version}":
            errors.append(
                f"{pid}: release.tag {tag!r} does not match release.version {version!r}"
            )
        if not isinstance(source_commit, str) or not SHA40.fullmatch(source_commit):
            errors.append(f"{pid}: invalid release.source_commit {source_commit!r}")
        if not isinstance(main_commit, str) or not SHA40.fullmatch(main_commit):
            errors.append(f"{pid}: invalid main.commit {main_commit!r}")
        url = release.get("url", "")
        if not isinstance(url, str) or not url.endswith(f"/releases/tag/{tag}"):
            errors.append(
                f"{pid}: release.url {url!r} does not end with /releases/tag/{tag}"
            )
        if "source_version" in product and product["source_version"] != version:
            errors.append(
                f"{pid}: source_version {product['source_version']!r} != release.version {version!r}"
            )

    if errors:
        return errors

    core = by_id["core"]
    core_version = core["release"]["version"]
    core_semver = _parse_semver(core_version)
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    pyproject_version = pyproject["project"]["version"]
    pyproject_semver = (
        _parse_semver(pyproject_version)
        if isinstance(pyproject_version, str)
        else None
    )

    openapi = _load_json(root / "docs" / "api" / "openapi.json")
    openapi_version = openapi.get("info", {}).get("version")
    openapi_semver = (
        _parse_semver(openapi_version) if isinstance(openapi_version, str) else None
    )

    if pyproject_semver is None:
        errors.append(f"invalid pyproject.toml version {pyproject_version!r}")
    if openapi_semver is None:
        errors.append(f"invalid docs/api/openapi.json info.version {openapi_version!r}")
    if pyproject_version != openapi_version:
        errors.append(
            f"core/openapi version mismatch: pyproject.toml={pyproject_version!r} != docs/api/openapi.json={openapi_version!r}"
        )
    if core_semver is not None and pyproject_semver is not None:
        if pyproject_semver < core_semver:
            errors.append(
                f"core version regression: pyproject.toml={pyproject_version!r} < contracts/products.json={core_version!r}"
            )
        elif pyproject_semver == core_semver:
            if core.get("source_version") != core_version:
                errors.append(
                    f"core source_version {core.get('source_version')!r} != {core_version!r}"
                )
            if core["release"].get("tag") != f"v{core_version}":
                errors.append(
                    f"core release.tag {core['release'].get('tag')!r} != v{core_version!r}"
                )

    web_allowed = {
        by_id["web"]["release"]["source_commit"],
        by_id["web"]["main"]["commit"],
    }
    windows_allowed = {
        by_id["windows"]["release"]["source_commit"],
        by_id["windows"]["main"]["commit"],
    }
    web_ref = (root / "contracts" / "web-ref.txt").read_text(encoding="utf-8").strip()
    windows_ref = (
        (root / "contracts" / "windows-ref.txt").read_text(encoding="utf-8").strip()
    )
    if web_ref not in web_allowed:
        errors.append(
            f"web pin drift: contracts/web-ref.txt={web_ref!r} not in products.web release/main commits {sorted(web_allowed)!r}"
        )
    if windows_ref not in windows_allowed:
        errors.append(
            f"windows pin drift: contracts/windows-ref.txt={windows_ref!r} not in products.windows release/main commits {sorted(windows_allowed)!r}"
        )

    ci_pins = manifest.get("ci_pins", {})
    if ci_pins.get("core_tests_web") != web_ref:
        errors.append(
            f"ci_pins.core_tests_web={ci_pins.get('core_tests_web')!r} != contracts/web-ref.txt={web_ref!r}"
        )
    if ci_pins.get("core_tests_windows") != windows_ref:
        errors.append(
            f"ci_pins.core_tests_windows={ci_pins.get('core_tests_windows')!r} != contracts/windows-ref.txt={windows_ref!r}"
        )

    epochs = _load_json(root / "contracts" / "ci-source-epochs.json")
    consumers = epochs.get("consumers", {})
    if consumers.get("web_revision") != web_ref:
        errors.append(
            f"ci-source-epochs web_revision={consumers.get('web_revision')!r} != contracts/web-ref.txt={web_ref!r}"
        )
    if consumers.get("windows_revision") != windows_ref:
        errors.append(
            f"ci-source-epochs windows_revision={consumers.get('windows_revision')!r} != contracts/windows-ref.txt={windows_ref!r}"
        )

    products_doc = (root / "docs" / "products.md").read_text(encoding="utf-8")
    top_section = products_doc.split("## 版本与兼容", 1)[0]
    expected_tg_ver = by_id["telegram"]["release"]["version"]
    expected_win_tag = by_id["windows"]["release"]["tag"]
    expected_win_url = by_id["windows"]["release"]["url"]
    expected_web_tag = by_id["web"]["release"]["tag"]
    expected_web_url = by_id["web"]["release"]["url"]

    if f"当前 `{expected_tg_ver}` 已正式发布" not in top_section:
        errors.append(
            f"docs/products.md top section does not recommend Telegram {expected_tg_ver}"
        )
    if f"[Windows {expected_win_tag} 发布页]({expected_win_url})" not in top_section:
        errors.append(
            f"docs/products.md top section missing link [Windows {expected_win_tag} 发布页]({expected_win_url})"
        )
    if f"[Web {expected_web_tag} 发布页]({expected_web_url})" not in top_section:
        errors.append(
            f"docs/products.md top section missing link [Web {expected_web_tag} 发布页]({expected_web_url})"
        )

    table_rows = _parse_products_table(products_doc)
    for pid, row_name in TABLE_ROW_NAMES.items():
        if row_name not in table_rows:
            errors.append(f"docs/products.md table missing row {row_name!r}")
            continue
        snapshot_col, release_col, _ = table_rows[row_name]
        prod = by_id[pid]
        ver = prod["release"]["version"]
        tag = prod["release"]["tag"]
        expected_url = prod["release"]["url"]
        short_sha = prod["main"]["commit"][:7]
        if ver not in snapshot_col or short_sha not in snapshot_col:
            errors.append(
                f"docs/products.md row {row_name!r} snapshot {snapshot_col!r} missing {ver!r} or {short_sha!r}"
            )
        links = MD_LINK_RE.findall(release_col)
        if (tag, expected_url) not in links:
            errors.append(
                f"docs/products.md row {row_name!r} release {release_col!r} missing exact link [{tag}]({expected_url})"
            )

    return errors


def _payload_assets(manifest: dict[str, Any], errors: list[str]) -> dict[str, str]:
    payload: dict[str, str] = {}
    assets = manifest.get("assets")
    if not isinstance(assets, list) or not assets:
        errors.append("assets must be a non-empty list")
        return payload
    for asset in assets:
        if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
            errors.append(f"assets: entry is not a named object: {asset!r}")
            continue
        name = asset["name"]
        digest = asset.get("sha256")
        if name in payload:
            errors.append(f"assets: duplicate name {name!r}")
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            errors.append(f"assets: {name!r} has no valid sha256")
        else:
            payload[name] = digest
    return payload


def _check_v1_document(
    manifest: dict[str, Any], payload: dict[str, str], errors: list[str]
) -> None:
    version = manifest.get("version")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        errors.append(f"version is not X.Y.Z: {version!r}")
    if manifest.get("tag") != f"v{version}":
        errors.append(f"tag {manifest.get('tag')!r} != v{version}")
    source_commit = manifest.get("source_commit")
    if not isinstance(source_commit, str) or not SHA40.fullmatch(source_commit):
        errors.append(f"source_commit is not a full sha: {source_commit!r}")
    built_utc = manifest.get("built_utc")
    if not isinstance(built_utc, str) or not BUILT_UTC_RE.fullmatch(built_utc):
        errors.append(f"built_utc is not an ISO-8601 UTC stamp: {built_utc!r}")
    dry_run = manifest.get("dry_run")
    if not isinstance(dry_run, bool):
        errors.append(f"dry_run is not a boolean: {dry_run!r}")
        dry_run = False

    images = manifest.get("images")
    for key in ("runtime", "builder"):
        image = images.get(key) if isinstance(images, dict) else None
        if not isinstance(image, dict):
            errors.append(f"images.{key} must be an object")
            continue
        if not isinstance(image.get("name"), str) or not image["name"]:
            errors.append(f"images.{key}.name must be a non-empty string")
        tags = image.get("tags")
        if not isinstance(tags, list) or not all(
            isinstance(tag, str) and tag for tag in tags
        ):
            errors.append(f"images.{key}.tags must be a list of tags")
        digest = image.get("digest")
        if dry_run:
            if digest is not None:
                errors.append(f"images.{key}.digest is not null in a dry run")
        elif not isinstance(digest, str) or not IMAGE_DIGEST_RE.fullmatch(digest):
            errors.append(f"images.{key}.digest is not a published digest: {digest!r}")

    native = manifest.get("native_wheels")
    if not isinstance(native, list) or len(native) != 2:
        errors.append(f"native_wheels must list exactly two wheels: {native!r}")
    else:
        for name in native:
            if name not in payload:
                errors.append(f"native_wheels: {name!r} is not in assets")
        if not any(isinstance(n, str) and n.endswith("-win_amd64.whl") for n in native):
            errors.append("native_wheels has no Windows wheel")
        if not any(
            isinstance(n, str) and "linux" in n and n.endswith(".whl")
            for n in native
        ):
            errors.append("native_wheels has no Linux wheel")

    wasm = manifest.get("wasm_bundle")
    if not isinstance(wasm, str) or wasm not in payload:
        errors.append(f"wasm_bundle {wasm!r} is not in assets")
    elif not wasm.startswith("wuwaterm-text-kernel-wasm-") or not wasm.endswith(
        ".tar.gz"
    ):
        errors.append(f"wasm_bundle has an unexpected name: {wasm!r}")

    data = manifest.get("data")
    if not isinstance(data, dict):
        errors.append("data must be an object")
        return
    for key in ("profile", "repo", "commit", "game_version", "resource_version", "changelist"):
        value = data.get(key)
        if not isinstance(value, str) or not value:
            errors.append(f"data.{key} must be a non-empty string")
    commit = data.get("commit")
    if not isinstance(commit, str) or not SHA40.fullmatch(commit):
        errors.append(f"data.commit is not a full sha: {commit!r}")


def _check_api_protocol(manifest: dict[str, Any], errors: list[str]) -> None:
    document = manifest.get("api_protocol")
    if not isinstance(document, dict):
        errors.append("api_protocol must be an object")
        return
    for key in _missing(document, API_PROTOCOL_KEYS):
        errors.append(f"api_protocol: missing {key}")
    extra = sorted(set(document) - set(API_PROTOCOL_KEYS))
    if extra:
        errors.append(f"api_protocol: unexpected keys {extra}")
    for key in API_PROTOCOL_KEYS:
        value = document.get(key)
        if not isinstance(value, str) or not value:
            errors.append(f"api_protocol.{key} must be a non-empty string")


def _check_data_contract(manifest: dict[str, Any], errors: list[str]) -> None:
    document = manifest.get("data_contract")
    if not isinstance(document, dict):
        errors.append("data_contract must be an object")
        return
    for key in _missing(document, DATA_CONTRACT_KEYS):
        errors.append(f"data_contract: missing {key}")
    extra = sorted(set(document) - set(DATA_CONTRACT_KEYS))
    if extra:
        errors.append(f"data_contract: unexpected keys {extra}")
    terms = document.get("terms_schema_version")
    readable = document.get("min_readable_terms_schema")
    for label, value in (("terms_schema_version", terms), ("min_readable_terms_schema", readable)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"data_contract.{label} must be a positive integer")
    if isinstance(terms, int) and isinstance(readable, int) and readable > terms:
        errors.append("data_contract.min_readable_terms_schema exceeds terms_schema_version")
    builder = document.get("kb_builder_version")
    if not isinstance(builder, str) or not builder:
        errors.append(f"data_contract.kb_builder_version is empty: {builder!r}")
    data_entry = manifest.get("data")
    data: dict[str, Any] = data_entry if isinstance(data_entry, dict) else {}
    for key, source in (
        ("data_profile", "profile"),
        ("game_version", "game_version"),
        ("data_commit", "commit"),
    ):
        if document.get(key) != data.get(source):
            errors.append(
                f"data_contract.{key} {document.get(key)!r} != data.{source} {data.get(source)!r}"
            )


def _check_core_bundles(
    manifest: dict[str, Any], payload: dict[str, str], errors: list[str]
) -> None:
    bundles = manifest.get("core_bundles")
    if not isinstance(bundles, dict):
        errors.append("core_bundles must be an object")
        return
    if set(bundles) != set(CORE_BUNDLE_PLATFORMS):
        errors.append(
            f"core_bundles must be exactly {sorted(CORE_BUNDLE_PLATFORMS)}, got {sorted(bundles)}"
        )
    version = manifest.get("version")
    filenames: set[str] = set()
    for platform, suffix in CORE_BUNDLE_PLATFORMS.items():
        entry = bundles.get(platform)
        if not isinstance(entry, dict):
            errors.append(f"core_bundles.{platform} must be an object")
            continue
        for key in ("filename", "sha256", "size", "entrypoint"):
            if key not in entry:
                errors.append(f"core_bundles.{platform}: missing {key}")
        filename = entry.get("filename")
        expected = f"wuwaterm-core-{version}-{platform}{suffix}"
        if filename != expected:
            errors.append(f"core_bundles.{platform}.filename {filename!r} != {expected!r}")
        elif filename in filenames:
            errors.append(f"core_bundles: duplicate filename {filename!r}")
        else:
            filenames.add(filename)
        digest = entry.get("sha256")
        if not isinstance(filename, str) or filename not in payload:
            errors.append(f"core_bundles.{platform}: {filename!r} is not in assets")
        elif digest != payload[filename]:
            errors.append(
                f"core_bundles.{platform}.sha256 does not match the asset {filename!r}"
            )
        size = entry.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            errors.append(f"core_bundles.{platform}.size must be a positive integer")
        if entry.get("entrypoint") != CORE_BUNDLE_ENTRYPOINTS[platform]:
            errors.append(
                f"core_bundles.{platform}.entrypoint {entry.get('entrypoint')!r} "
                f"!= {CORE_BUNDLE_ENTRYPOINTS[platform]!r}"
            )


def _check_workbench_bundles(
    manifest: dict[str, Any], payload: dict[str, str], errors: list[str]
) -> None:
    """Check the full workbench packages when a manifest carries them.

    Optional on purpose: ``manifest_version`` stays 2, so a v2 document
    written before the workbench package existed must keep validating.
    """
    if "workbench_bundles" not in manifest:
        return
    bundles = manifest.get("workbench_bundles")
    if not isinstance(bundles, dict):
        errors.append("workbench_bundles must be an object")
        return
    if set(bundles) != set(WORKBENCH_BUNDLE_PLATFORMS):
        errors.append(
            "workbench_bundles must be exactly "
            f"{sorted(WORKBENCH_BUNDLE_PLATFORMS)}, got {sorted(bundles)}"
        )
    version = manifest.get("version")
    filenames: set[str] = set()
    core_bundles = manifest.get("core_bundles")
    for platform, suffix in WORKBENCH_BUNDLE_PLATFORMS.items():
        entry = bundles.get(platform)
        if not isinstance(entry, dict):
            errors.append(f"workbench_bundles.{platform} must be an object")
            continue
        for key in ("filename", "sha256", "size", "entrypoint", "web_entrypoint"):
            if key not in entry:
                errors.append(f"workbench_bundles.{platform}: missing {key}")
        filename = entry.get("filename")
        expected = f"wuwaterm-workbench-{version}-{platform}{suffix}"
        if filename != expected:
            errors.append(
                f"workbench_bundles.{platform}.filename {filename!r} != {expected!r}"
            )
        elif filename in filenames:
            errors.append(f"workbench_bundles: duplicate filename {filename!r}")
        else:
            filenames.add(filename)
        digest = entry.get("sha256")
        if not isinstance(filename, str) or filename not in payload:
            errors.append(
                f"workbench_bundles.{platform}: {filename!r} is not in assets"
            )
        elif digest != payload[filename]:
            errors.append(
                f"workbench_bundles.{platform}.sha256 does not match the asset "
                f"{filename!r}"
            )
        size = entry.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            errors.append(
                f"workbench_bundles.{platform}.size must be a positive integer"
            )
        expected_entrypoint = CORE_BUNDLE_ENTRYPOINTS[platform]
        if entry.get("entrypoint") != expected_entrypoint:
            errors.append(
                f"workbench_bundles.{platform}.entrypoint {entry.get('entrypoint')!r} "
                f"!= {expected_entrypoint!r}"
            )
        if entry.get("web_entrypoint") != WORKBENCH_WEB_ENTRYPOINT:
            errors.append(
                f"workbench_bundles.{platform}.web_entrypoint "
                f"{entry.get('web_entrypoint')!r} != {WORKBENCH_WEB_ENTRYPOINT!r}"
            )
        core = (
            core_bundles.get(platform) if isinstance(core_bundles, dict) else None
        )
        if isinstance(core, dict) and core.get("entrypoint") != entry.get("entrypoint"):
            errors.append(
                f"workbench_bundles.{platform}.entrypoint does not match the "
                f"lightweight Core bundle"
            )


def _check_selfhost(
    manifest: dict[str, Any], payload: dict[str, str], errors: list[str]
) -> None:
    entry = manifest.get("selfhost")
    if not isinstance(entry, dict):
        errors.append("selfhost must be an object")
        return
    for key in ("format", "filename", "sha256", "size", "manifest", "entrypoint", "requires"):
        if key not in entry:
            errors.append(f"selfhost: missing {key}")
    expected = f"wuwaterm-selfhost-{manifest.get('version')}.tar.gz"
    filename = entry.get("filename")
    if filename != expected:
        errors.append(f"selfhost.filename {filename!r} != {expected!r}")
    if entry.get("format") != SELFHOST_FORMAT:
        errors.append(f"selfhost.format {entry.get('format')!r} != {SELFHOST_FORMAT!r}")
    digest = entry.get("sha256")
    if not isinstance(filename, str) or filename not in payload:
        errors.append(f"selfhost: {filename!r} is not in assets")
    elif digest != payload[filename]:
        errors.append(f"selfhost.sha256 does not match the asset {filename!r}")
    size = entry.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        errors.append("selfhost.size must be a positive integer")
    if entry.get("manifest") != SELFHOST_MANIFEST:
        errors.append(f"selfhost.manifest {entry.get('manifest')!r} != {SELFHOST_MANIFEST!r}")
    if entry.get("entrypoint") != SELFHOST_ENTRYPOINT:
        errors.append(f"selfhost.entrypoint {entry.get('entrypoint')!r} != {SELFHOST_ENTRYPOINT!r}")
    if entry.get("requires") != SELFHOST_REQUIRES:
        errors.append(f"selfhost.requires {entry.get('requires')!r} != {SELFHOST_REQUIRES!r}")


def _check_workflow_contract(
    payload: dict[str, str], workflow_text: str
) -> list[str]:
    """Cross-check the manifest against what release.yml actually builds."""
    errors: list[str] = []
    checksum = re.search(r"^[ \t]*sha256sum (.*) > SHA256SUMS$", workflow_text, re.MULTILINE)
    globs: list[str] = []
    if checksum is None:
        errors.append("release.yml: no SHA256SUMS generation line")
    else:
        globs = checksum.group(1).split()
        if globs != ["*.whl", "*.tar.gz", "*.zip"]:
            errors.append(
                f"release.yml: SHA256SUMS globs {globs} != ['*.whl', '*.tar.gz', '*.zip']"
            )
    for name in sorted(payload):
        if globs and not any(fnmatch.fnmatch(name, pattern) for pattern in globs):
            errors.append(f"release.yml: SHA256SUMS globs do not cover {name}")
    for pattern in globs:
        if not any(fnmatch.fnmatch(name, pattern) for name in payload):
            errors.append(f"release.yml: SHA256SUMS glob {pattern} matches no asset")
    counted = re.search(r"if len\(payload\) != ([0-9]+):", workflow_text)
    if counted is None:
        errors.append("release.yml: no staged payload count check")
    elif int(counted.group(1)) != len(payload):
        errors.append(
            f"release.yml: staged payload count {counted.group(1)} != {len(payload)}"
        )
    drafted = re.search(r'if \[ "\$count" -ne ([0-9]+) \]; then', workflow_text)
    if drafted is None:
        errors.append("release.yml: no draft asset count check")
    elif int(drafted.group(1)) != len(payload) + 2:
        errors.append(
            f"release.yml: draft asset count {drafted.group(1)} != {len(payload) + 2}"
        )
    if "staging/*.zip" not in workflow_text:
        errors.append("release.yml: the draft upload does not include staging/*.zip")
    if '"manifest_version": 2' not in workflow_text:
        errors.append("release.yml: the release manifest is not written as manifest_version 2")
    return errors


def check_release_manifest_document(
    manifest: Any, workflow_text: str | None = None
) -> list[str]:
    """Return schema errors for one release-manifest.json document.

    v1 documents (no ``manifest_version``) keep their original contract.
    v2 adds fields and is also checked against ``release.yml`` when its text
    is supplied.
    """
    if not isinstance(manifest, dict):
        return ["release-manifest.json is not a JSON object"]
    errors: list[str] = []
    for key in MANIFEST_V1_KEYS:
        if key not in manifest:
            errors.append(f"v1 field {key} is missing")
    payload = _payload_assets(manifest, errors)
    _check_v1_document(manifest, payload, errors)

    manifest_version = manifest.get("manifest_version", 1)
    if isinstance(manifest_version, bool) or manifest_version not in (1, 2):
        return errors + [f"manifest_version {manifest_version!r} is not 1 or 2"]
    if manifest_version == 2:
        _check_api_protocol(manifest, errors)
        _check_data_contract(manifest, errors)
        _check_core_bundles(manifest, payload, errors)
        _check_workbench_bundles(manifest, payload, errors)
        _check_selfhost(manifest, payload, errors)
        if workflow_text is not None:
            errors.extend(_check_workflow_contract(payload, workflow_text))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", type=Path, default=ROOT, help="repository root to check"
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="check this release-manifest.json instead of the product contracts",
    )
    args = parser.parse_args(argv)

    if args.manifest is not None:
        document = _load_json(args.manifest)
        workflow = args.root / ".github" / "workflows" / "release.yml"
        workflow_text = (
            workflow.read_text(encoding="utf-8") if workflow.is_file() else None
        )
        errors = check_release_manifest_document(document, workflow_text)
        label = "release manifest document"
    else:
        errors = check_manifest(args.root.resolve())
        label = "release manifest"
    if errors:
        for err in errors:
            print(f"{label} drift: {err}", file=sys.stderr)
        return 1
    print(f"{label} ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
