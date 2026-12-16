"""Completed-component bundle and acquisition: real formats, real records.

The OCI archives, layer tars, git-archive tars, wheels and probe reports here
are byte-level fixtures in the formats Docker and git actually produce. Only
the Docker daemon boundary (info / load / inspect) is replaced; every decision
function, lock and tombstone path runs for real.
"""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import json
import marshal
import os
from pathlib import Path
import posixpath
import struct
import subprocess
import sys
import tarfile
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import component_artifact as art  # noqa: E402
import install_probe  # noqa: E402

# Every call here runs with descriptor 9 closed, the state the build script
# establishes with `exec 9>&-` before it touches an artifact entry point.
pytestmark = pytest.mark.closed_fd9

SITE = "/app/.venv/lib/python3.11/site-packages"
SITE_PREFIX = SITE.lstrip("/")
EDITABLE_URL = {"url": "file:///app", "dir_info": {"editable": False}}
PROBE_BYTES = (ROOT / "scripts" / "install_probe.py").read_bytes()
ENTRYPOINT = b"#!/bin/sh\nexec \"$@\"\n"
DOCKERFILE = (b"FROM ghcr.io/astral-sh/uv:0.11.3 AS uv-bin\nFROM python:3.11-slim AS python-base\n"
              b"FROM python-base AS runtime\nRUN true\n")
COMMIT = "1" * 40
TG_COMMIT = "2" * 40
BASES = [{"ref": "ghcr.io/astral-sh/uv:0.11.3", "digest": "sha256:" + "a" * 64},
         {"ref": "python:3.11-slim", "digest": "sha256:" + "b" * 64}]
COMPAT = {"api": "v1", "review": "v2", "manuscript": "v1", "db_schema": 2, "telegram_state_protocol": None}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- tar builders

def tar_bytes(entries: list[tuple], *, pax: dict | None = None) -> bytes:
    """entries: (name, kind, data|linkname, mode)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT, pax_headers=pax or {}) as tar:
        for name, kind, data, mode in entries:
            info = tarfile.TarInfo(name)
            info.mode, info.mtime = mode, 0
            if kind == "file":
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif kind == "symlink":
                info.type, info.linkname = tarfile.SYMTYPE, data
                tar.addfile(info)
            elif kind == "hardlink":
                info.type, info.linkname = tarfile.LNKTYPE, data
                tar.addfile(info)
    return buffer.getvalue()


def dirs_for(path: str) -> list[tuple]:
    parts = path.split("/")[:-1]
    return [("/".join(parts[:i + 1]), "dir", None, 0o755) for i in range(len(parts))]


def layer(files: dict[str, bytes], *, extra: list[tuple] = (), modes: dict[str, int] | None = None,
          omit_venv_files: set[str] | None = None) -> list[tuple]:
    omitted = omit_venv_files or set()
    files = {k: v for k, v in files.items() if k not in omitted}
    effective_modes = dict(modes or {})
    if any(k.startswith(SITE_PREFIX + "/") for k in files):
        if "app/.venv/bin/python" not in files and "app/.venv/bin/python" not in omitted:
            files["app/.venv/bin/python"] = b"#!/bin/sh\n"
            effective_modes.setdefault("app/.venv/bin/python", 0o755)
        elif "app/.venv/bin/python" in files and "app/.venv/bin/python" not in effective_modes:
            effective_modes["app/.venv/bin/python"] = 0o755

        if "app/.venv/pyvenv.cfg" not in files and "app/.venv/pyvenv.cfg" not in omitted:
            files["app/.venv/pyvenv.cfg"] = b"home = /usr/local/bin\ninclude-system-site-packages = false\n"

        if "entrypoint.sh" not in files and "entrypoint.sh" not in omitted:
            files["entrypoint.sh"] = ENTRYPOINT
            effective_modes.setdefault("entrypoint.sh", 0o755)
        elif "entrypoint.sh" in files and "entrypoint.sh" not in effective_modes:
            effective_modes["entrypoint.sh"] = 0o755

    if "entrypoint.sh" in files or "app/scripts/install_probe.py" in files or "app/.venv/bin/python" in files:
        if "bin/sh" not in files and "usr/bin/sh" not in files and "bin/sh" not in omitted:
            files["bin/sh"] = b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 8
            effective_modes.setdefault("bin/sh", 0o755)
        elif "bin/sh" in files and "bin/sh" not in effective_modes:
            effective_modes["bin/sh"] = 0o755

    entries, seen = [], set()
    for path in sorted(files):
        for item in dirs_for(path):
            if item[0] not in seen:
                seen.add(item[0])
                entries.append(item)
        entries.append((path, "file", files[path], effective_modes.get(path, 0o644)))
    return entries + list(extra)


def oci_archive(layers: list[list[tuple]], *, repo_tags=None, annotations=None, config_extra=None,
                corrupt_layer: int | None = None, extra_entry: bool = False, media: str = "oci",
                config_digest_annotation: str = "absent", descriptor_media: str | None = None) -> bytes:
    """A saved image archive, in the OCI or the Docker v2 schema.

    ``media`` picks the schema the way a daemon or a builder would: Docker v2
    manifests name the Docker config type, OCI manifests name the OCI one.
    ``config_digest_annotation`` controls the index descriptor's
    ``config.digest``: absent, the exact digest, a different digest, or a value
    that is not a digest at all. ``descriptor_media`` overrides only the index
    descriptor's media type, to model a descriptor that disagrees with the
    blob it points at.
    """
    manifest_media = {"oci": "application/vnd.oci.image.manifest.v1+json",
                      "docker": "application/vnd.docker.distribution.manifest.v2+json"}[media]
    config_media = {"oci": "application/vnd.oci.image.config.v1+json",
                    "docker": "application/vnd.docker.container.image.v1+json"}[media]
    blobs: dict[str, bytes] = {}
    descriptors, diff_ids = [], []
    for number, entries in enumerate(layers):
        plain = tar_bytes(entries)
        compressed = gzip.compress(plain, mtime=0)
        digest = sha(compressed)
        if number == corrupt_layer:
            compressed = compressed[:-8] + bytes(8)
        blobs[digest] = compressed
        descriptors.append({"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                            "digest": "sha256:" + digest, "size": len(compressed)})
        diff_ids.append("sha256:" + sha(plain))
    runtime = {"Entrypoint": ["/entrypoint.sh"], "Cmd": ["bot"], "WorkingDir": "/app"}
    runtime.update(config_extra or {})
    config = json.dumps({"architecture": "amd64", "os": "linux", "config": runtime,
                         "rootfs": {"type": "layers", "diff_ids": diff_ids}}).encode()
    blobs[sha(config)] = config
    manifest = json.dumps({"schemaVersion": 2, "mediaType": manifest_media,
                           "config": {"mediaType": config_media,
                                      "digest": "sha256:" + sha(config), "size": len(config)},
                           "layers": descriptors}).encode()
    blobs[sha(manifest)] = manifest
    index_annotations = {"org.opencontainers.image.created": "2026-11-07T00:00:00Z"}
    index_annotations.update(annotations or {})
    if config_digest_annotation != "absent":
        index_annotations["config.digest"] = {
            "matching": "sha256:" + sha(config),
            "different": "sha256:" + "0" * 64,
            "malformed": "sha256:not-a-digest",
        }[config_digest_annotation]
    index = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
             "manifests": [{"mediaType": descriptor_media or manifest_media,
                            "digest": "sha256:" + sha(manifest), "size": len(manifest),
                            "annotations": index_annotations}]}
    docker = [{"Config": "blobs/sha256/" + sha(config), "RepoTags": repo_tags,
               "Layers": ["blobs/sha256/" + d["digest"][7:] for d in descriptors]}]
    entries = [("blobs", "dir", None, 0o755), ("blobs/sha256", "dir", None, 0o755)]
    entries += [("blobs/sha256/" + k, "file", v, 0o444) for k, v in sorted(blobs.items())]
    entries += [("index.json", "file", json.dumps(index).encode(), 0o644),
                ("manifest.json", "file", json.dumps(docker).encode(), 0o644),
                ("oci-layout", "file", b'{"imageLayoutVersion":"1.0.0"}', 0o444)]
    if extra_entry:
        entries.append(("repositories", "file", b"{}", 0o644))
    return tar_bytes(entries)


# ---------------------------------------------------------------- product fixtures

def dist(name: str, version: str, files: dict[str, bytes], direct_url: dict | None = None) -> dict[str, bytes]:
    """Installed distribution files relative to site-packages, with RECORD."""
    info = name.replace("-", "_") + "-" + version + ".dist-info/"
    out = dict(files)
    out[info + "METADATA"] = ("Metadata-Version: 2.1\nName: %s\nVersion: %s\n" % (name, version)).encode()
    if direct_url is not None:
        out[info + "direct_url.json"] = json.dumps(direct_url).encode()
    rows = ["%s,sha256=x,%d" % (p, len(d)) for p, d in sorted(out.items())] + [info + "RECORD,,"]
    out[info + "RECORD"] = ("\n".join(rows) + "\n").encode()
    return out


def report_for(fs: dict[str, bytes], modes: dict[str, int], packages: list[tuple[str, str]],
               extras: list[str], product: str, python_version: str = "3.11.16") -> bytes:
    """Build the probe report exactly as install_probe.py does, from file bytes."""
    items = []
    for name, version in sorted(packages):
        info = name.replace("-", "_") + "-" + version + ".dist-info/"
        record = fs[SITE_PREFIX + "/" + info + "RECORD"].decode()
        paths = [line.split(",")[0] for line in record.splitlines() if line]
        files = []
        for path in sorted(set(paths)):
            target = posixpath.normpath(posixpath.join(SITE, path)).lstrip("/")
            data = fs.get(SITE_PREFIX + "/" + path)
            if data is None:
                data = fs[target]
            files.append({"path": path, "sha256": sha(data), "size": len(data)})
        raw_url = fs.get(SITE_PREFIX + "/" + info + "direct_url.json")
        items.append({"name": name, "version": version, "location": SITE,
                      "direct_url": json.loads(raw_url) if raw_url else None,
                      "record_entries": len(paths), "files": files})
    report = {"schema_version": 1, "kind": "install-probe", "product": product,
              "interpreter": "/app/.venv/bin/python", "python_version": python_version, "site_packages": SITE,
              "packages": items,
              "extra_files": [{"path": p, "sha256": sha(fs[p.lstrip("/")]), "mode": modes.get(p.lstrip("/"), 0o644)}
                              for p in extras]}
    return install_probe._canonical(report)


def uv_launcher(interpreter: str, module: str, attr: str) -> bytes:
    return (
        f"#!{interpreter}\n"
        "# -*- coding: utf-8 -*-\n"
        "import sys\n"
        f"from {module} import {attr}\n"
        'if __name__ == "__main__":\n'
        '    if sys.argv[0].endswith("-script.pyw"):\n'
        "        sys.argv[0] = sys.argv[0][:-11]\n"
        '    elif sys.argv[0].endswith(".exe"):\n'
        "        sys.argv[0] = sys.argv[0][:-4]\n"
        f"    sys.exit({attr}())\n"
    ).encode("utf-8")


def pip_launcher(interpreter: str, module: str, attr: str) -> bytes:
    return (
        f"#!{interpreter}\n"
        "# -*- coding: utf-8 -*-\n"
        "import re\n"
        "import sys\n"
        f"from {module} import {attr}\n"
        "if __name__ == '__main__':\n"
        "    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])\n"
        f"    sys.exit({attr}())\n"
    ).encode("utf-8")


# The console-script entry point wuwaterm ships, as the source and the wheel state it.
PYPROJECT_SCRIPTS = (b'[project]\nname = "wuwaterm"\nversion = "0.7.0.dev1"\n'
                     b'[project.scripts]\nwuwaterm = "wuwaterm.cli:main"\n')
ENTRY_POINTS = b"[console_scripts]\nwuwaterm = wuwaterm.cli:main\n"
API_INFO = "wuwaterm-0.7.0.dev1.dist-info/"
LAUNCHER = uv_launcher("/app/.venv/bin/python", "wuwaterm.cli", "main")
INSTALLED_LAUNCHER = "app/.venv/bin/wuwaterm"
ENTRY_POINTS_TG = b"[console_scripts]\nwuwaterm-telegram = wuwaterm_telegram.cli:main\n"

# The three console scripts the current Core wheel declares.
ENTRY_POINTS_ALL = (
    b"[console_scripts]\n"
    b"wuwaterm = wuwaterm.cli:main\n"
    b"wuwaterm-api = wuwaterm_api.cli:main\n"
    b"wuwaterm-core = wuwaterm.core_cli:main\n"
)
# A Core wheel from before wuwaterm-core existed: the two original scripts.
ENTRY_POINTS_LEGACY = b"[console_scripts]\nwuwaterm = wuwaterm.cli:main\nwuwaterm-api = wuwaterm_api.cli:main\n"
INSTALLED_CORE_LAUNCHER = "app/.venv/bin/wuwaterm-core"


def site_files(site: dict[str, bytes]) -> dict[str, bytes]:
    """Site-packages files keyed by image path, dropping RECORD-relative entries."""
    return {SITE_PREFIX + "/" + k: v for k, v in site.items() if not k.startswith("../")}


def bundled(files: dict[str, bytes], *, modes: dict[str, int] | None = None, packages=(), extras=(),
            product: str = "core", omit_venv_files: set[str] | None = None,
            extra_tar: tuple = (), python_version: str = "3.11.16", report_edit=None) -> list[list[tuple]]:
    """The two layers an image needs: the payload, then the report describing it."""
    base = {"app/scripts/install_probe.py": PROBE_BYTES, **files}
    modes = dict(modes or {})
    report = report_for(base, modes, list(packages), list(extras), product, python_version=python_version)
    if report_edit is not None:
        report = install_probe._canonical(report_edit(json.loads(report)))
    return [layer(base, modes=modes, omit_venv_files=omit_venv_files, extra=list(extra_tar)),
            layer({art.REPORT_PATH.lstrip("/"): report}, omit_venv_files=omit_venv_files)]


class Fixture:
    def __init__(self, tmp: Path, product: str = "wuwaterm-api") -> None:
        self.tmp, self.product = tmp, product
        self.delivery = tmp / "delivery"
        self.root = tmp / "deploy"
        (self.root / ".deployments").mkdir(parents=True)
        self.attempt_id = art.new_id()
        self.version = "0.7.0.dev1"
        self.pkg = {
            "wuwaterm/__init__.py": b"VERSION = 1\n",
            "wuwaterm/core.py": b"def f():\n    return 1\n",
            "wuwaterm/cli.py": b"def main():\n    return 0\n",
        }
        self.tg_pkg = {
            "wuwaterm_telegram/__init__.py": b"T = 1\n",
            "wuwaterm_telegram/cli.py": b"def main():\n    return 0\n",
        }

    # source archive -------------------------------------------------------
    def source_files(self) -> dict[str, bytes]:
        if self.product == "wuwaterm-api":
            files = {"pyproject.toml": b'[project]\nname = "wuwaterm"\nversion = "%s"\n' % self.version.encode(),
                     "deploy/Dockerfile": DOCKERFILE, "deploy/entrypoint.sh": ENTRYPOINT,
                     "scripts/install_probe.py": PROBE_BYTES, "uv.lock": b"version = 1\n"}
            files.update({"src/" + k: v for k, v in self.pkg.items()})
        else:
            files = {"pyproject.toml": b'[project]\nname = "wuwaterm-telegram"\nversion = "0.1.0"\n',
                     "deploy/Dockerfile": b"FROM python:3.11-slim\nRUN true\n",
                     "scripts/install_probe.py": PROBE_BYTES, "core-lock.json": b"{}\n"}
            files.update({"src/" + k: v for k, v in self.tg_pkg.items()})
        return files

    def write_source(self, attempt: Path, files: dict[str, bytes], commit: str) -> art.SourceArchive:
        entries = [(p, "file", d, 0o755 if p.endswith(".sh") else 0o644) for p, d in sorted(files.items())]
        path = attempt / "inputs" / "source.tar"
        path.write_bytes(tar_bytes(entries, pax={"comment": commit}))
        return art.read_source_archive(path)

    # image ------------------------------------------------------------------
    def installed(self) -> tuple[dict[str, bytes], list[tuple[str, str]]]:
        if self.product == "wuwaterm-api":
            return dist("wuwaterm", self.version, self.pkg, EDITABLE_URL), [("wuwaterm", self.version)]
        core = dist("wuwaterm", "0.7.0", self.pkg)
        tg = dist("wuwaterm-telegram", "0.1.0", self.tg_pkg)
        return {**core, **tg}, [("wuwaterm", "0.7.0"), ("wuwaterm-telegram", "0.1.0")]

    def image_layers(self, *, program: bytes = PROBE_BYTES, middle: list[tuple] | None = None,
                     final_extra: list[tuple] = (), report_override=None, fs_override=None) -> list[list[tuple]]:
        site, packages = self.installed()
        core = self.product == "wuwaterm-api"
        base = {"app/scripts/install_probe.py": program, **site_files(site)}
        modes: dict[str, int] = {}
        if core:
            base["entrypoint.sh"] = ENTRYPOINT
            modes["entrypoint.sh"] = 0o755
        layers = [layer(base, modes=modes)]
        effective = dict(base)
        if middle is not None:
            layers.append(middle)
            for name, kind, data, _ in middle:
                if kind == "file":
                    effective[name] = data
        effective.update(fs_override or {})
        report = report_override if report_override is not None else report_for(
            effective, modes, packages, ["/entrypoint.sh"] if core else [], "core" if core else "telegram")
        layers.append(layer({art.REPORT_PATH.lstrip("/"): report}, extra=list(final_extra)))
        return layers

    def build(self, layers: list[list[tuple]] | None = None, *, source_files=None,
              **oci_options) -> Path:
        attempt = art.begin_delivery(self.delivery, self.attempt_id, self.product)
        commit = COMMIT if self.product == "wuwaterm-api" else TG_COMMIT
        source = self.write_source(attempt, source_files or self.source_files(), commit)
        self.source = source
        raw = oci_archive(layers if layers is not None else self.image_layers(), **oci_options)
        (attempt / "bundle" / art.ARCHIVE_FILE).write_bytes(raw)
        return attempt

    def seal_attempt(self, attempt: Path, *, wheels=None, tree: str | None = None,
                     authority: str = "local-source") -> art.VerifiedBundle:
        """Seal an attempt that this fixture already built."""
        arguments = {
            "product": self.product,
            "tree": self.source.tree if tree is None else tree,
            "iid": art.read_oci_archive(attempt / "bundle" / art.ARCHIVE_FILE).manifest_digest,
            "build_script_sha256": "c" * 64,
            "authority": authority,
        }
        if self.product == "wuwaterm-api":
            arguments.update(commit=COMMIT, base_images=BASES,
                             build_args=[{"name": "SOURCE_COMMIT", "value": COMMIT}], compatibility=COMPAT)
        else:
            core = next(w for w in wheels if w["role"] == "core")
            arguments.update(
                commit=TG_COMMIT, base_images=[BASES[1]], wheels=wheels,
                build_args=[{"name": "WUWATERM_SOURCE_REVISION", "value": TG_COMMIT}],
                compatibility=dict(COMPAT, telegram_state_protocol=1),
                core_binding={"core_version": "0.7.0", "core_wheel_sha256": core["sha256"],
                              "core_source_commit": COMMIT, "compatibility": "exact"})
        return art.seal_bundle(self.delivery, self.attempt_id, **arguments)

    def seal(self, layers=None, *, authority: str = "local-source", **options) -> art.VerifiedBundle:
        attempt = self.build(layers, **options)
        wheels = None if self.product == "wuwaterm-api" else self.write_wheels(attempt)
        return self.seal_attempt(attempt, wheels=wheels, authority=authority)

    def seal_tg_from_layers(
        self,
        layers: list[list[tuple]],
        *,
        source_files: dict[str, bytes] | None = None,
        extra_wheel_files: dict[str, dict[str, bytes]] | None = None,
        config_extra: dict | None = None,
        authority: str = "local-source",
    ) -> art.VerifiedBundle:
        attempt = self.build(layers, source_files=source_files, config_extra=config_extra)
        return self.seal_attempt(
            attempt, wheels=self.write_wheels(attempt, extra_files=extra_wheel_files), authority=authority
        )

    def custom_core_layers(
        self,
        *,
        extra_files: dict[str, bytes] | None = None,
        extra_modes: dict[str, int] | None = None,
        omit_venv_files: set[str] | None = None,
        extra_tar: list[tuple] = (),
        site: dict[str, bytes] | None = None,
        pkgs: list[tuple[str, str]] | None = None,
        python_version: str = "3.11.16",
        report_extra: list[str] | None = None,
    ) -> list[list[tuple]]:
        if site is None or pkgs is None:
            default_site, default_pkgs = self.installed()
            site = default_site if site is None else site
            pkgs = default_pkgs if pkgs is None else pkgs
        base: dict[str, bytes] = {"entrypoint.sh": ENTRYPOINT, **site_files(site), **(extra_files or {})}
        return bundled(base, modes={"entrypoint.sh": 0o755, **(extra_modes or {})}, packages=pkgs,
                       extras=["/entrypoint.sh"] if report_extra is None else report_extra,
                       omit_venv_files=omit_venv_files, extra_tar=extra_tar, python_version=python_version)

    def custom_tg_layers(
        self,
        *,
        core_files: dict[str, bytes] | None = None,
        tg_files: dict[str, bytes] | None = None,
        extra_files: dict[str, bytes] | None = None,
        extra_modes: dict[str, int] | None = None,
        site: dict[str, bytes] | None = None,
        pkgs: list[tuple[str, str]] | None = None,
    ) -> list[list[tuple]]:
        if site is None:
            site = {
                **dist("wuwaterm", "0.7.0", {**self.pkg, **(core_files or {})}),
                **dist("wuwaterm-telegram", "0.1.0", {**self.tg_pkg, **(tg_files or {})}),
            }
        pkgs = [("wuwaterm", "0.7.0"), ("wuwaterm-telegram", "0.1.0")] if pkgs is None else pkgs
        base: dict[str, bytes] = {**site_files(site), **(extra_files or {})}
        return bundled(base, modes=extra_modes or {}, packages=pkgs, product="telegram")

    def core_wheel_layers(self, entry_points: bytes, scripts: dict[str, tuple[str, str]],
                          modules: dict[str, bytes]) -> tuple[list[list[tuple]], dict[str, bytes]]:
        """A Telegram bundle around a Core wheel that declares ``scripts``."""
        info = "wuwaterm-0.7.0.dist-info/"
        launchers = {name: uv_launcher("/app/.venv/bin/python", module, attr)
                     for name, (module, attr) in scripts.items()}
        wheel_files = {**self.pkg, **modules, info + "entry_points.txt": entry_points}
        # Launchers are installer-generated: they are in the installed RECORD,
        # never in the wheel bytes.
        installed_core = {**wheel_files, **{"../../../bin/" + name: data for name, data in launchers.items()}}
        site = {**dist("wuwaterm", "0.7.0", installed_core), **dist("wuwaterm-telegram", "0.1.0", self.tg_pkg)}
        image = site_files(site)
        image.update({"app/.venv/bin/" + name: data for name, data in launchers.items()})
        layers = bundled(image, modes={"app/.venv/bin/" + name: 0o755 for name in launchers},
                         product="telegram", packages=[("wuwaterm", "0.7.0"), ("wuwaterm-telegram", "0.1.0")])
        return layers, wheel_files

    def write_wheels(self, attempt: Path, *, extra_files: dict[str, dict[str, bytes]] | None = None) -> list[dict]:
        folder = attempt / "inputs" / "wheels"
        folder.mkdir(exist_ok=True)
        result = []
        extra_files = extra_files or {}
        for name, version, files, role in (("wuwaterm", "0.7.0", self.pkg, "core"),
                                           ("wuwaterm-telegram", "0.1.0", self.tg_pkg, "telegram")):
            info = name.replace("-", "_") + "-" + version + ".dist-info/"
            buffer = io.BytesIO()
            pkg_files = dict(files)
            if name in extra_files:
                pkg_files.update(extra_files[name])
            with zipfile.ZipFile(buffer, "w") as wheel:
                for path, data in sorted(pkg_files.items()):
                    wheel.writestr(path, data)
                wheel.writestr(info + "METADATA", "Metadata-Version: 2.1\nName: %s\nVersion: %s\n" % (name, version))
                wheel.writestr(info + "RECORD", "")
            filename = name.replace("-", "_") + "-" + version + "-py3-none-any.whl"
            (folder / filename).write_bytes(buffer.getvalue())
            result.append({"filename": filename, "package": name, "version": version,
                           "sha256": sha(buffer.getvalue()), "role": role})
        return result


class FakeDocker:
    """Daemon boundary only: content-addressed store keyed by manifest digest."""

    def __init__(self, daemon: str = "daemon-a") -> None:
        self.daemon, self.images, self.loads = daemon, {}, 0
        self.on_load = None
        self.fail_after_load = False
        self.fail_before_load = False
        self.layer_override = None

    def info(self) -> dict:
        return {"ID": self.daemon, "ServerVersion": "29.1.3", "Driver": "overlayfs",
                "DriverStatus": [["driver-type", "io.containerd.snapshotter.v1"]]}

    def load(self, archive: Path, expected_sha256: str, expected_size: int) -> None:
        if self.fail_before_load:
            raise art.ArtifactError("connection reset before request")
        raw = archive.read_bytes()
        assert sha(raw) == expected_sha256 and len(raw) == expected_size
        image = art.read_oci_archive(archive)
        self.loads += 1
        layers = [x["diff_id"] for x in image.layers]
        self.images[image.manifest_digest] = {
            "Id": image.manifest_digest, "Os": "linux", "Architecture": "amd64",
            "RootFS": {"Type": "layers", "Layers": self.layer_override or layers},
            "Config": dict(image.config["config"])}
        if self.on_load:
            self.on_load()
        if self.fail_after_load:
            raise art.ArtifactError("response lost")

    def inspect_image(self, image_id: str):
        return self.images.get(image_id)


@pytest.fixture
def fx(tmp_path: Path) -> Fixture:
    return Fixture(tmp_path)


def store(fx: Fixture) -> Path:
    return fx.root / ".deployments" / "artifacts"


def attempt_dir(fx: Fixture) -> Path:
    return fx.delivery / "attempts" / fx.attempt_id


def assert_unsealed(fx: Fixture) -> None:
    """A refused seal leaves no sealed state behind."""
    assert not (attempt_dir(fx) / "state" / "sealed.json").exists()


def git(*arguments: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *arguments], check=True,
                          capture_output=True, text=True).stdout.strip()


# ---------------------------------------------------------------- probe program

def test_install_probe_hashes_installed_bytes_not_record(tmp_path: Path) -> None:
    site = tmp_path / "site"
    files = dist("demo-pkg", "1.2", {"demo_pkg/__init__.py": b"x = 1\n"})
    for path, data in files.items():
        (site / path).parent.mkdir(parents=True, exist_ok=True)
        (site / path).write_bytes(data)
    out = tmp_path / "out" / "report.json"
    env = dict(os.environ, PYTHONPATH=str(site))
    command = [sys.executable, "-B", str(ROOT / "scripts" / "install_probe.py"), "--product", "core",
               "--dist", "demo-pkg", "--out", str(out)]
    assert subprocess.run(command, env=env, check=False).returncode == 0
    report = json.loads(out.read_bytes())
    assert out.read_bytes() == install_probe._canonical(report)
    package = report["packages"][0]
    assert package["version"] == "1.2" and package["record_entries"] == 3
    entry = next(f for f in package["files"] if f["path"] == "demo_pkg/__init__.py")
    assert entry["sha256"] == sha(b"x = 1\n")  # RECORD claims sha256=x; the probe hashed the bytes
    # Exclusive output: a second run refuses to overwrite, and a missing file fails the build.
    assert subprocess.run(command, env=env, check=False, capture_output=True).returncode == 1
    (site / "demo_pkg" / "__init__.py").unlink()
    command[-1] = str(tmp_path / "other.json")
    assert subprocess.run(command, env=env, check=False, capture_output=True).returncode == 1


def test_dockerfile_probe_is_the_last_filesystem_step() -> None:
    text = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    runtime = text.split("FROM python-base AS runtime", 1)[1].split("\nFROM ", 1)[0]
    lines = [line for line in runtime.replace("\\\n", " ").splitlines()
             if line.strip() and not line.startswith((" ", "#"))]
    probe = [i for i, line in enumerate(lines) if "install_probe.py" in line]
    assert len(probe) == 1 and lines[probe[0]].startswith("RUN ")
    assert {line.split()[0] for line in lines[probe[0] + 1:]} <= {"ENTRYPOINT", "CMD", "LABEL", "ENV"}
    assert f"--out {art.REPORT_PATH}" in lines[probe[0]] and "--extra-file /entrypoint.sh" in lines[probe[0]]
    assert "COPY scripts ./scripts" in text  # program lives in an earlier layer at /app/scripts


# ---------------------------------------------------------------- formats

def test_git_tree_matches_real_git_archive(tmp_path: Path) -> None:
    archive = tmp_path / "head.tar"
    subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", "-o", str(archive), "HEAD"], check=True)
    source = art.read_source_archive(archive)
    assert source.tree == git("rev-parse", "HEAD^{tree}") and source.commit == git("rev-parse", "HEAD")


def test_rootfs_reconstruction_honours_whiteouts_and_links(tmp_path: Path) -> None:
    lower = layer({"a/keep": b"k", "a/gone": b"g", "a/sub/deep": b"d", "o/old": b"o", "x/file": b"x"})
    upper = [("a", "dir", None, 0o755), ("a/.wh.gone", "file", b"", 0o644), ("a/.wh.sub", "file", b"", 0o644),
             ("o", "dir", None, 0o755), ("o/.wh..wh..opq", "file", b"", 0o644), ("o/new", "file", b"n", 0o644),
             ("x", "dir", None, 0o755), ("x/hard", "hardlink", "x/file", 0o600), ("l", "symlink", "a", 0o777)]
    path = tmp_path / "img.tar"
    path.write_bytes(oci_archive([lower, upper]))
    fs = art.read_oci_archive(path).rootfs
    assert set(n for n, v in fs.nodes.items() if v.kind == "file") == {"a/keep", "o/new", "x/file", "x/hard"}
    assert fs.nodes["x/hard"].sha256 == sha(b"x") and fs.nodes["x/hard"].mode == 0o600
    assert fs.regular("/l/keep")[0] == "a/keep"
    with pytest.raises(art.ArtifactError):
        fs.regular("/a/gone")


@pytest.mark.parametrize("options, message", [
    ({"repo_tags": ["wuwaterm:latest"]}, "RepoTags"),
    ({"annotations": {"org.opencontainers.image.ref.name": "latest"}}, "name annotation"),
    ({"annotations": {"io.containerd.image.name": "docker.io/x:y"}}, "name annotation"),
    ({"corrupt_layer": 0}, "layer"),
    ({"extra_entry": True}, "unexpected OCI archive entry"),
    ({"config_extra": {"Volumes": {"/data": {}}}}, "volumes"),
])
def test_named_corrupt_or_unsafe_archives_are_rejected(tmp_path: Path, options: dict, message: str) -> None:
    path = tmp_path / "img.tar"
    path.write_bytes(oci_archive([layer({"f": b"1"})], **options))
    with pytest.raises(art.ArtifactError, match=message):
        art.read_oci_archive(path)


def test_truncated_archive_is_rejected(tmp_path: Path) -> None:
    raw = oci_archive([layer({"f": b"1" * 4096})])
    path = tmp_path / "img.tar"
    path.write_bytes(raw[:len(raw) // 2])
    with pytest.raises(art.ArtifactError):
        art.read_oci_archive(path)


# ---------------------------------------------------------------- OCI and Docker v2 schemas
#
# The published My-Denia/WuwaTerm-Telegram v0.2.8 archive is an OCI index whose
# single descriptor names a Docker v2 manifest and carries a `config.digest`
# annotation; the classifier below accepted only the OCI spelling and refused
# the archive outright. Both schemas name the same image, so both are read, and
# the parts that could disagree are still cross-checked rather than trusted.

@pytest.mark.parametrize(("options", "expected"), [
    ({}, None),
    ({"config_digest_annotation": "matching"}, None),
    ({"media": "docker", "config_digest_annotation": "matching"}, None),
    ({"config_digest_annotation": "different"}, "OCI config digest annotation differs"),
    ({"config_digest_annotation": "malformed"}, "invalid OCI config digest annotation"),
    ({"media": "oci", "descriptor_media": "application/vnd.docker.distribution.manifest.v2+json"},
     "OCI manifest media type differs from index descriptor"),
    ({"media": "docker", "descriptor_media": "application/vnd.oci.image.manifest.v1+json"},
     "OCI manifest media type differs from index descriptor"),
    ({"annotations": {"org.example.extra": "x"}}, "unexpected OCI index annotation"),
])
def test_oci_and_docker_v2_schema_validation(tmp_path: Path, options: dict, expected: str | None) -> None:
    path = tmp_path / "img.tar"
    path.write_bytes(oci_archive([layer({"f": b"1"})], **options))
    if expected is None:
        image = art.read_oci_archive(path)
        assert image.platform == {"os": "linux", "architecture": "amd64", "variant": None}
        assert image.rootfs.regular("/f")[0] == "f"
        assert image.layers[0]["media_type"] == "application/vnd.oci.image.layer.v1.tar+gzip"
    else:
        with pytest.raises(art.ArtifactError, match=expected):
            art.read_oci_archive(path)


# ---------------------------------------------------------------- sealing and bundle verification

def test_core_bundle_seals_and_verifies(fx: Fixture) -> None:
    verified = fx.seal()
    raw = verified.path.read_bytes()
    assert raw == art.canonical(json.loads(raw)) and verified.sha256 == sha(raw)
    bundle = verified.bundle
    assert bundle["kind"] == "completed-component-bundle" and bundle["schema_version"] == 1
    assert bundle["wheels"] == [] and bundle["core_binding"]["core_wheel_sha256"] is None
    assert [p["path"] for p in bundle["payload"]] == ["image.oci.tar", "install-probe.json"]
    assert bundle["install_probe"]["program_sha256"] == sha(PROBE_BYTES)
    assert art.verify_bundle(verified.path).sha256 == verified.sha256
    states = sorted(os.listdir(verified.path.parent.parent / "state"))
    assert states == ["building.json", "sealed.json"]


def test_telegram_bundle_verifies_against_wheels_and_rejects_wrong_wheel(tmp_path: Path) -> None:
    fx = Fixture(tmp_path, "wuwaterm-telegram")
    verified = fx.seal()
    wheel = verified.path.parent.parent / "inputs" / "wheels" / verified.bundle["wheels"][1]["filename"]
    data = bytearray(wheel.read_bytes())
    data[-1] ^= 1
    wheel.write_bytes(bytes(data))
    with pytest.raises(art.ArtifactError, match="wheel bytes differ"):
        art.verify_bundle(verified.path)


def test_telegram_install_differing_from_wheel_is_rejected(tmp_path: Path) -> None:
    fx = Fixture(tmp_path, "wuwaterm-telegram")
    fx.tg_pkg = {"wuwaterm_telegram/__init__.py": b"T = 1\n"}
    attempt = fx.build()
    fx.tg_pkg = {"wuwaterm_telegram/__init__.py": b"T = 2\n"}   # wheels built from different bytes
    with pytest.raises(art.ArtifactError, match="differs from verified wheel"):
        fx.seal_attempt(attempt, wheels=fx.write_wheels(attempt))


def _modified_install(fx: Fixture) -> list[list[tuple]]:
    path = SITE_PREFIX + "/wuwaterm/core.py"
    middle = [(path, "file", b"def f():\n    return 2\n", 0o644)]
    # A self-consistent report: RECORD-listed bytes equal the tampered file.
    return fx.image_layers(middle=middle)


@pytest.mark.parametrize("make, message", [
    (lambda fx: fx.image_layers(final_extra=[("tmp", "dir", None, 0o1777), ("tmp/x", "file", b"", 0o644)]),
     "final layer changes more"),
    (lambda fx: fx.image_layers(final_extra=[("app/.venv/.wh.x", "file", b"", 0o644)]), "final layer changes more"),
    (_modified_install, "differs from the sealed source archive"),
    (lambda fx: fx.image_layers(program=PROBE_BYTES + b"# changed\n"), "probe program"),
    (lambda fx: fx.image_layers(middle=[(SITE_PREFIX + "/wuwaterm/.wh.core.py", "file", b"", 0o644)]),
     "not a regular file"),
    (lambda fx: fx.image_layers(middle=[(SITE_PREFIX + "/wuwaterm/evil.py", "file", b"x", 0o644)]),
     "unrecorded file"),
    (lambda fx: fx.image_layers(fs_override={SITE_PREFIX + "/wuwaterm/core.py": b"lie\n"}),
     "differs from probe report"),
    (lambda fx: fx.image_layers(middle=[("entrypoint.sh", "file", b"#!/bin/sh\nevil\n", 0o755)]),
     "extra file differs from the sealed source"),
])
def test_tampered_images_are_rejected_at_seal(fx: Fixture, make, message: str) -> None:
    with pytest.raises(art.ArtifactError, match=message):
        fx.seal(make(fx))
    assert_unsealed(fx)


def test_tampered_bundle_records_are_rejected(fx: Fixture) -> None:
    verified = fx.seal()
    bundle = json.loads(verified.path.read_bytes())
    original = verified.path.read_bytes()
    for mutate, message in (
        (lambda b: b.update(extra=1), "bundle fields"),
        (lambda b: b["install_probe"].update(program_sha256="0" * 64), "probe program"),
        (lambda b: b["oci"]["layers"][0].update(size=1), "OCI archive differs"),
        (lambda b: b["source"].update(tree="0" * 40), "tree differs"),
        (lambda b: b["recipe"].update(dockerfile_sha256="0" * 64), "Dockerfile"),
        (lambda b: b["build_result"].update(foreground_exit=1), "did not exit"),
        (lambda b: b["recipe"]["build_args"].append({"name": "TOKEN", "value": "x"}), "allowlist"),
    ):
        changed = json.loads(json.dumps(bundle))
        mutate(changed)
        verified.path.write_bytes(art.canonical(changed))
        with pytest.raises(art.ArtifactError, match=message):
            art.verify_bundle(verified.path)
    verified.path.write_bytes(original.rstrip(b"\n") + b" \n")
    with pytest.raises(art.ArtifactError, match="canonical"):
        art.verify_bundle(verified.path)
    verified.path.write_bytes(original)
    (verified.path.parent / "stray").write_bytes(b"")
    with pytest.raises(art.ArtifactError, match="exactly"):
        art.verify_bundle(verified.path)


def test_report_copy_and_payload_tamper_is_rejected(fx: Fixture) -> None:
    verified = fx.seal()
    report = verified.path.parent / art.REPORT_FILE
    report.write_bytes(report.read_bytes().replace(b"core", b"tele", 1))
    with pytest.raises(art.ArtifactError, match="payload file differs"):
        art.verify_bundle(verified.path)


def test_missing_source_package_is_rejected_at_seal_and_verify(fx: Fixture) -> None:
    source_files = fx.source_files()
    source_files["src/wuwaterm_api/__init__.py"] = b"API = 1\n"
    source_files["src/wuwaterm_api/service.py"] = b"def main(): pass\n"
    with pytest.raises(art.ArtifactError, match="installed package differs from the sealed source archive: wuwaterm_api"):
        fx.seal(source_files=source_files)
    assert_unsealed(fx)
    bundle_file = attempt_dir(fx) / "bundle" / art.BUNDLE_FILE
    assert bundle_file.exists()
    with pytest.raises(art.ArtifactError, match="installed package differs from the sealed source archive: wuwaterm_api"):
        art.verify_bundle(bundle_file)


@pytest.mark.parametrize(("case", "packages", "extra_source", "expected"), [
    ("restricted", '["src/wuwaterm"]', True, None),
    ("both", '["src/wuwaterm", "src/wuwaterm_api"]', True,
     "installed package differs from the sealed source archive: wuwaterm_api"),
    ("outside", '["outside/pkg"]', False, "wheel package in pyproject.toml is outside the source root"),
])
def test_hatch_wheel_packages_in_pyproject_toml(
    tmp_path: Path, case: str, packages: str, extra_source: bool, expected: str | None
) -> None:
    fx = Fixture(tmp_path / case)
    source_files = fx.source_files()
    source_files["pyproject.toml"] = (
        b'[project]\nname = "wuwaterm"\nversion = "0.7.0.dev1"\n\n'
        + b'[tool.hatch.build.targets.wheel]\npackages = ' + packages.encode() + b"\n"
    )
    if extra_source:
        source_files["src/wuwaterm_api/__init__.py"] = b"API = 1\n"
        source_files["src/wuwaterm_api/service.py"] = b"def main(): pass\n"
    if expected is None:
        assert fx.seal(source_files=source_files).bundle["product"] == "wuwaterm-api"
    else:
        with pytest.raises(art.ArtifactError, match=expected):
            fx.seal(source_files=source_files)


def _assert_seal_and_verify_fail(fx: Fixture, layers: list[list[tuple]], message: str, *, source_files=None) -> None:
    with pytest.raises(art.ArtifactError, match=message):
        fx.seal(layers, source_files=source_files)
    assert_unsealed(fx)
    bundle_file = attempt_dir(fx) / "bundle" / art.BUNDLE_FILE
    assert bundle_file.exists()
    with pytest.raises(art.ArtifactError, match=message):
        art.verify_bundle(bundle_file)


@pytest.mark.parametrize("case", ["omitting_telegram", "wrong_installed_version", "unexpected_package"])
def test_telegram_bundle_package_and_version_rejections(tmp_path: Path, case: str) -> None:
    fx = Fixture(tmp_path, "wuwaterm-telegram")
    site = dist("wuwaterm", "0.7.0", fx.pkg)
    pkgs = [("wuwaterm", "0.7.0")]
    if case == "omitting_telegram":
        message, verify_too = "installed Telegram version differs from the bundle", True
    elif case == "wrong_installed_version":
        site.update(dist("wuwaterm-telegram", "0.2.0", fx.tg_pkg))
        pkgs.append(("wuwaterm-telegram", "0.2.0"))
        message, verify_too = "installed Telegram version differs from the bundle", True
    else:
        site.update(dist("wuwaterm-telegram", "0.1.0", fx.tg_pkg))
        site.update(dist("unexpected-pkg", "1.0.0", {"unexpected_pkg/__init__.py": b"U = 1\n"}))
        pkgs = [("unexpected-pkg", "1.0.0"), ("wuwaterm", "0.7.0"), ("wuwaterm-telegram", "0.1.0")]
        message, verify_too = "probed packages differ from expected product distributions", False
    layers = fx.custom_tg_layers(site=site, pkgs=pkgs)
    if verify_too:
        _assert_seal_and_verify_fail(fx, layers, message)
    else:
        with pytest.raises(art.ArtifactError, match=message):
            fx.seal(layers)


def test_telegram_bundle_wrong_pyproject_version_is_rejected_at_seal_and_verify(tmp_path: Path) -> None:
    fx = Fixture(tmp_path / "seal", "wuwaterm-telegram")
    source_files = fx.source_files()
    source_files["pyproject.toml"] = b'[project]\nname = "wuwaterm-telegram"\nversion = "0.9.9"\n'
    with pytest.raises(art.ArtifactError, match="bundle version differs from the sealed source"):
        fx.seal(source_files=source_files)
    assert_unsealed(fx)

    fx2 = Fixture(tmp_path / "verify", "wuwaterm-telegram")
    verified = fx2.seal()
    bundle_data = json.loads(verified.path.read_bytes())
    bundle_data["version"] = "0.9.9"
    for w in bundle_data["wheels"]:
        if w["role"] == "telegram":
            w["version"] = "0.9.9"
    verified.path.write_bytes(art.canonical(bundle_data))
    with pytest.raises(art.ArtifactError, match="bundle version differs from the sealed source"):
        art.verify_bundle(verified.path)


# ---------------------------------------------------------------- acquisition, cancellation, recovery

def test_acquire_registers_exact_graph_and_verifies_receipt(fx: Fixture) -> None:
    verified = fx.seal()
    docker = FakeDocker()
    result = art.acquire(verified.path, fx.root, docker=docker)
    receipt = result["receipt"]
    assert result["state"] == "registered" and docker.loads == 1
    assert receipt["native_image_id"] == verified.bundle["oci"]["manifest_digest"]
    path = store(fx) / "acquisitions" / (receipt["acquisition_id"] + ".json")
    checked = art.verify_acquisition(path, docker=docker)
    assert checked["bundle_sha256"] == verified.sha256
    assert (store(fx) / "bundles" / (verified.sha256 + ".json")).read_bytes() == verified.raw
    # Already registered: cancel reports it and does not overwrite.
    assert art.cancel(fx.root, fx.attempt_id) == {"state": "registered", "already_registered": True}
    assert not (store(fx) / "attempts" / fx.attempt_id / "cancelled.json").exists()
    # A pruned image makes the receipt unusable rather than silently accepted ...
    before = sorted(p.name for p in store(fx).rglob("*"))
    docker.images.clear()
    with pytest.raises(art.ArtifactError, match="does not hold"):
        art.verify_acquisition(path, docker=docker)
    # ... and re-acquiring the same sealed bundle restores it without new records.
    again = art.acquire(verified.path, fx.root, docker=docker)
    assert again["reloaded"] is True and again["receipt"] == receipt and docker.loads == 2
    assert art.acquire(verified.path, fx.root, docker=docker)["reloaded"] is False
    assert sorted(p.name for p in store(fx).rglob("*")) == before
    assert art.verify_acquisition(path, docker=docker)["receipt"] == receipt


def test_cancel_before_acquire_blocks_load(fx: Fixture) -> None:
    verified = fx.seal()
    docker = FakeDocker()
    assert art.cancel(fx.root, fx.attempt_id)["state"] == "cancelled"
    with pytest.raises(art.CancelledError):
        art.acquire(verified.path, fx.root, docker=docker)
    assert docker.loads == 0 and os.listdir(store(fx) / "acquisitions") == []


def test_cancel_during_load_wins_and_late_image_stays_unregistered(fx: Fixture) -> None:
    verified = fx.seal()
    docker = FakeDocker()
    docker.on_load = lambda: art.cancel(fx.root, fx.attempt_id)
    with pytest.raises(art.CancelledError):
        art.acquire(verified.path, fx.root, docker=docker)
    attempt = store(fx) / "attempts" / fx.attempt_id
    assert sorted(os.listdir(attempt)) == ["cancelled.json", "import-intent.json"]
    assert docker.images  # the late artifact exists in the store
    assert art.recover(fx.root, fx.attempt_id, docker=docker)["state"] == "cancelled"
    assert art.cancel(fx.root, fx.attempt_id)["already_cancelled"] is True
    assert os.listdir(store(fx) / "acquisitions") == []
    # Retry needs a new attempt ID: a newly sealed bundle registers.
    retry = Fixture(fx.tmp / "retry")
    retry.root = fx.root
    assert art.acquire(retry.seal().path, fx.root, docker=docker)["state"] == "registered"


def test_lost_load_response_recovers_idempotently(fx: Fixture) -> None:
    verified = fx.seal()
    docker = FakeDocker()
    docker.fail_after_load = True
    with pytest.raises(art.ArtifactError, match="response lost"):
        art.acquire(verified.path, fx.root, docker=docker)
    assert sorted(os.listdir(store(fx) / "attempts" / fx.attempt_id)) == ["import-intent.json"]
    docker.fail_after_load = False
    with pytest.raises(art.ArtifactError, match="use recover"):
        art.acquire(verified.path, fx.root, docker=docker)
    first = art.recover(fx.root, fx.attempt_id, docker=docker)
    assert first["state"] == "registered" and first["already_registered"] is False
    assert docker.loads == 1  # present image found by full ID; no replay needed
    second = art.recover(fx.root, fx.attempt_id, docker=docker)
    assert second["already_registered"] is True and second["receipt"] == first["receipt"]


def test_failure_before_load_replays_the_sealed_bytes(fx: Fixture) -> None:
    verified = fx.seal()
    docker = FakeDocker()
    docker.fail_before_load = True
    with pytest.raises(art.ArtifactError):
        art.acquire(verified.path, fx.root, docker=docker)
    docker.fail_before_load = False
    assert art.recover(fx.root, fx.attempt_id, docker=docker)["state"] == "registered"
    assert docker.loads == 1
    receipt_index = os.listdir(store(fx) / "acquisitions")
    # A crash after registered.json but before the index copy is repaired by recover.
    (store(fx) / "acquisitions" / receipt_index[0]).unlink()
    assert art.recover(fx.root, fx.attempt_id, docker=docker)["already_registered"] is True
    assert os.listdir(store(fx) / "acquisitions") == receipt_index


def test_graph_mismatch_and_foreign_store_are_refused(fx: Fixture) -> None:
    verified = fx.seal()
    docker = FakeDocker()
    docker.layer_override = ["sha256:" + "0" * 64]
    with pytest.raises(art.ArtifactError, match="graph differs"):
        art.acquire(verified.path, fx.root, docker=docker)
    assert not (store(fx) / "attempts" / fx.attempt_id / "registered.json").exists()
    with pytest.raises(art.ArtifactError, match="store recorded"):
        art.recover(fx.root, fx.attempt_id, docker=FakeDocker("daemon-b"))


def test_overlapping_delivery_and_deploy_root_is_refused(fx: Fixture) -> None:
    verified = fx.seal()
    (fx.delivery / ".deployments").mkdir()
    with pytest.raises(art.ArtifactError, match="overlap"):
        art.acquire(verified.path, fx.delivery, docker=FakeDocker())
    nested = fx.delivery / "deploy"   # different subtree of the delivery root
    (nested / ".deployments").mkdir(parents=True)
    with pytest.raises(art.ArtifactError, match="overlap"):
        art.acquire(verified.path, nested, docker=FakeDocker())
    assert not (nested / ".deployments" / "artifacts").exists()


def test_acquire_refuses_uninitialized_deployment_root_without_deployments(fx: Fixture, tmp_path: Path) -> None:
    verified = fx.seal()
    uninitialized = tmp_path / "uninitialized"
    uninitialized.mkdir()
    with pytest.raises(art.ArtifactError, match="has no .deployments directory"):
        art.acquire(verified.path, uninitialized, docker=FakeDocker())


def test_mutating_entry_points_refuse_inherited_fd9(fx: Fixture) -> None:
    verified = fx.seal()
    fd = os.open(os.devnull, os.O_RDONLY)
    if fd != 9:
        os.dup2(fd, 9)
        os.close(fd)
    try:
        for call in (lambda: art.begin_delivery(fx.delivery, art.new_id(), fx.product),
                     lambda: art.acquire(verified.path, fx.root, docker=FakeDocker()),
                     lambda: art.cancel(fx.root, fx.attempt_id),
                     lambda: art.recover(fx.root, fx.attempt_id, docker=FakeDocker())):
            with pytest.raises(art.ArtifactError, match="descriptor 9"):
                call()
        assert art.verify_bundle(verified.path).sha256 == verified.sha256  # read-only stays usable
    finally:
        os.close(9)
    assert not (fx.root / ".deployments" / "artifacts" / "attempts").exists()


def test_call_phase_runs_with_fd9_closed(fx: Fixture) -> None:
    """Descriptor 9 is free here, so this module's entry-point calls match a deploy.

    Asserted rather than assumed because the number has two very different
    owners depending on the machine: a runner that passes one in, or pytest's
    own fd capture when nothing was inherited. Both have to leave the entry
    points a closed 9 during the call, and neither may be left holding a number
    that was taken away from under it.
    """
    with pytest.raises(OSError):
        os.fstat(9)
    verified = fx.seal()
    assert art.acquire(verified.path, fx.root, docker=FakeDocker())["receipt"]["acquisition_id"]


def test_a_session_without_an_inherited_descriptor_finishes_green() -> None:
    """The reported breakage: no inherited fd 9 at all, which is what a local run has.

    ``scripts/validate.py`` spawns the suite with ``subprocess`` and its default
    ``close_fds``, so the tests see descriptors 0-2 and nothing else. That is
    the condition that failed: pytest's capture file landed on 9, the module's
    fixture closed it, and every capture restore afterwards raised EBADF. Only
    the descriptor-9 tests run here, so this pins the failure without running
    the whole gate.
    """
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(("COV_CORE", "PYTEST_"))}
    module = Path(__file__).resolve()
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider",
         f"{module}::test_build_delivery_closes_fd9_before_anything_else",
         f"{module}::test_mutating_entry_points_refuse_inherited_fd9",
         f"{module}::test_call_phase_runs_with_fd9_closed"],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False, timeout=300)
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_build_delivery_closes_fd9_before_anything_else(tmp_path: Path) -> None:
    script = ROOT / "scripts" / "build-delivery.sh"
    result = subprocess.run(f"bash {script} 9>/dev/null", shell=True, capture_output=True, text=True,
                            check=False)
    assert result.returncode == 2 and "usage:" in result.stderr and "descriptor 9" not in result.stderr
    text = script.read_text(encoding="utf-8")
    assert text.index("exec 9>&-") < text.index("if docker buildx")
    build = text.split("\ndocker build ", 1)[1].split("\n\n", 1)[0]
    assert "--iidfile" in build and "--force-rm" in build and " -t " not in build and "--tag" not in build


def test_verify_acquisition_binds_native_id_to_sealed_digests_without_daemon(fx: Fixture) -> None:
    verified = fx.seal()
    receipt = art.acquire(verified.path, fx.root, docker=FakeDocker())["receipt"]
    path = store(fx) / "acquisitions" / (receipt["acquisition_id"] + ".json")
    assert art.verify_acquisition(path, check_daemon=False)["receipt"] == receipt
    # A receipt whose recorded native ID is not the sealed graph's ID is refused
    # even when both of its copies were changed consistently.
    forged = dict(receipt, native_image_id=verified.bundle["oci"]["config_digest"])
    raw = art.canonical(forged)
    for target in (path, store(fx) / "attempts" / fx.attempt_id / "registered.json"):
        target.write_bytes(raw)
    with pytest.raises(art.ArtifactError, match="differs from the sealed bundle digests"):
        art.verify_acquisition(path, check_daemon=False)


def test_attempt_without_an_intent_is_tombstoned_instead_of_dead_ending(fx: Fixture) -> None:
    """A crash between mkdir and import-intent.json must stay resolvable."""
    identifier = art.new_id()
    attempt = store(fx) / "attempts" / identifier
    attempt.mkdir(parents=True)
    assert art.read_attempt_state(store(fx), identifier) == {"state": "none"}
    recovered = art.recover(fx.root, identifier, docker=FakeDocker())
    assert recovered["state"] == "cancelled"
    assert recovered["cancellation"]["prior_state"] == "none"
    assert recovered["cancellation"]["attempt_id"] == identifier
    assert art.read_attempt_state(store(fx), identifier)["state"] == "cancelled"
    assert art.cancel(fx.root, identifier)["already_cancelled"] is True
    # Nothing was loaded and no receipt was written for an empty attempt.
    assert os.listdir(store(fx) / "acquisitions") == []


def test_telegram_bundle_source_tamper_is_rejected_at_seal_and_verify(tmp_path: Path) -> None:
    # 1. seal_bundle rejects when source.tar differs from installed / wheel
    fx = Fixture(tmp_path / "seal", "wuwaterm-telegram")
    source_files = fx.source_files()
    source_files["src/wuwaterm_telegram/__init__.py"] = b"T = 999\n"
    with pytest.raises(art.ArtifactError, match="installed package differs from the sealed source archive: wuwaterm_telegram"):
        fx.seal(source_files=source_files)
    assert_unsealed(fx)

    # 2. verify_bundle also rejects when source package differs from installed
    fx2 = Fixture(tmp_path / "verify", "wuwaterm-telegram")
    verified = fx2.seal()
    source_tar = fx2.delivery / "attempts" / fx2.attempt_id / "inputs" / "source.tar"
    tampered_files = fx2.source_files()
    tampered_files["src/wuwaterm_telegram/__init__.py"] = b"T = 999\n"
    entries = [(p, "file", d, 0o755 if p.endswith(".sh") else 0o644) for p, d in sorted(tampered_files.items())]
    source_tar.write_bytes(tar_bytes(entries, pax={"comment": TG_COMMIT}))
    new_source = art.read_source_archive(source_tar)
    bundle_data = json.loads(verified.path.read_bytes())
    bundle_data["source"]["archive_sha256"] = new_source.sha256
    bundle_data["source"]["tree"] = new_source.tree
    bundle_data["recipe"]["context_manifest_sha256"] = art.context_manifest_sha256(new_source)
    verified.path.write_bytes(art.canonical(bundle_data))
    with pytest.raises(art.ArtifactError, match="installed package differs from the sealed source archive: wuwaterm_telegram"):
        art.verify_bundle(verified.path)


def test_wheel_package_extra_file_in_image_is_rejected_at_seal(tmp_path: Path) -> None:
    fx = Fixture(tmp_path, "wuwaterm-telegram")
    with pytest.raises(art.ArtifactError, match="installed file is not in verified wheel: wuwaterm_telegram/extra.py"):
        fx.seal_tg_from_layers(fx.custom_tg_layers(tg_files={"wuwaterm_telegram/extra.py": b"extra = 1\n"}))


@pytest.mark.parametrize("product", ["wuwaterm-api", "wuwaterm-telegram"])
def test_site_packages_top_level_files_rejected(tmp_path: Path, product: str) -> None:
    fx = Fixture(tmp_path / f"rec_{product}", product)
    if product == "wuwaterm-api":
        site = dist("wuwaterm", fx.version, {**fx.pkg, "stray_toplevel.py": b"# evil\n"}, EDITABLE_URL)
        with pytest.raises(art.ArtifactError, match="installed file is outside expected package directories: stray_toplevel.py"):
            fx.seal(fx.custom_core_layers(site=site, pkgs=[("wuwaterm", fx.version)]))
    else:
        with pytest.raises(art.ArtifactError, match="installed file is not in verified wheel: stray_toplevel.py"):
            fx.seal_tg_from_layers(fx.custom_tg_layers(core_files={"stray_toplevel.py": b"# evil\n"}))


def test_wheel_uniqueness_and_dependency_wheel_validation(tmp_path: Path) -> None:
    fx_schema = Fixture(tmp_path / "schema")
    base_bundle = fx_schema.seal().bundle
    dup_a = {"filename": "dep_a-1.0-py3-none-any.whl", "package": "dep-a", "version": "1.0", "sha256": "0" * 64, "role": "dependency"}
    dup_b = {"filename": "dep_a_dup-1.0-py3-none-any.whl", "package": "dep_a", "version": "1.0", "sha256": "1" * 64, "role": "dependency"}
    with pytest.raises(art.ArtifactError, match="duplicate wheel package"):
        art.validate_bundle_schema({**base_bundle, "wheels": [dup_a, dup_b]})
    with pytest.raises(art.ArtifactError, match="dependency wheel cannot be a WuwaTerm product"):
        art.validate_bundle_schema({**base_bundle, "wheels": [{"filename": "wuwaterm-0.7.0-py3-none-any.whl", "package": "wuwaterm",
                                                               "version": "0.7.0", "sha256": "0" * 64, "role": "dependency"}]})

    fx = Fixture(tmp_path / "dep_verify", "wuwaterm-telegram")
    verified = fx.seal()
    dep_buf = io.BytesIO()
    with zipfile.ZipFile(dep_buf, "w") as zf:
        zf.writestr("dep_pkg-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: mismatched-name\nVersion: 1.0\n")
        zf.writestr("dep_pkg-1.0.dist-info/RECORD", "")
    dep_bytes = dep_buf.getvalue()
    (verified.path.parent.parent / "inputs" / "wheels" / "dep_pkg-1.0-py3-none-any.whl").write_bytes(dep_bytes)
    bundle_data = json.loads(verified.path.read_bytes())
    bundle_data["wheels"].append({"filename": "dep_pkg-1.0-py3-none-any.whl", "package": "dep-pkg", "version": "1.0",
                                  "sha256": sha(dep_bytes), "role": "dependency"})
    verified.path.write_bytes(art.canonical(bundle_data))
    with pytest.raises(art.ArtifactError, match="wheel package or version differs"):
        art.verify_bundle(verified.path)


KERNEL_PKG = {
    "_wuwaterm_text_kernel.cpython-311-x86_64-linux-gnu.so": b"\x7fELF kernel-bytes",
    "_wuwaterm_text_kernel.pyi": b"SOURCE_COMMIT: str\n",
}
KERNEL_SO = "_wuwaterm_text_kernel.cpython-311-x86_64-linux-gnu.so"


def _write_kernel_wheel(attempt: Path, files: dict[str, bytes]) -> dict:
    folder = attempt / "inputs" / "wheels"
    folder.mkdir(exist_ok=True)
    info = "wuwaterm_text_kernel-0.1.0.dist-info/"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as wheel:
        for path, data in sorted(files.items()):
            wheel.writestr(path, data)
        wheel.writestr(info + "METADATA",
                       b"Metadata-Version: 2.1\nName: wuwaterm-text-kernel\nVersion: 0.1.0\n")
        wheel.writestr(info + "RECORD", "")
    filename = "wuwaterm_text_kernel-0.1.0-cp311-abi3-manylinux_2_34_x86_64.whl"
    (folder / filename).write_bytes(buffer.getvalue())
    return {"filename": filename, "package": "wuwaterm-text-kernel", "version": "0.1.0",
            "sha256": sha(buffer.getvalue()), "role": "dependency"}


def _telegram_kernel_attempt(tmp_path: Path, kernel_files: dict[str, bytes], *, probe_kernel: bool):
    fx = Fixture(tmp_path, "wuwaterm-telegram")
    site = {
        **dist("wuwaterm", "0.7.0", fx.pkg),
        **dist("wuwaterm-telegram", "0.1.0", fx.tg_pkg),
    }
    pkgs = [("wuwaterm", "0.7.0"), ("wuwaterm-telegram", "0.1.0")]
    if probe_kernel:
        site.update(dist("wuwaterm-text-kernel", "0.1.0", kernel_files))
        pkgs.append(("wuwaterm-text-kernel", "0.1.0"))
    attempt = fx.build(fx.custom_tg_layers(site=site, pkgs=pkgs))
    wheels = fx.write_wheels(attempt)
    wheels.append(_write_kernel_wheel(attempt, KERNEL_PKG))
    return fx, attempt, wheels


def test_telegram_bundle_with_native_kernel_probe_verifies(tmp_path: Path) -> None:
    fx, attempt, wheels = _telegram_kernel_attempt(tmp_path, KERNEL_PKG, probe_kernel=True)
    verified = fx.seal_attempt(attempt, wheels=wheels)
    assert ("wuwaterm-text-kernel", "dependency") in {
        (w["package"], w["role"]) for w in verified.bundle["wheels"]
    }
    assert [p["name"] for p in verified.bundle["install_probe"]["packages"]] == [
        "wuwaterm", "wuwaterm-telegram", "wuwaterm-text-kernel",
    ]
    assert art.verify_bundle(verified.path).sha256 == verified.sha256


def test_telegram_bundle_kernel_dependency_without_probe_stays_two_package(tmp_path: Path) -> None:
    # The sealed v0.11.0 shape: the kernel wheel rides as a dependency wheel
    # while the probe lists only the Core and Telegram distributions.
    fx, attempt, wheels = _telegram_kernel_attempt(tmp_path, KERNEL_PKG, probe_kernel=False)
    verified = fx.seal_attempt(attempt, wheels=wheels)
    assert [p["name"] for p in verified.bundle["install_probe"]["packages"]] == [
        "wuwaterm", "wuwaterm-telegram",
    ]
    assert art.verify_bundle(verified.path).sha256 == verified.sha256


def test_telegram_bundle_native_kernel_so_tamper_is_rejected(tmp_path: Path) -> None:
    tampered = {KERNEL_SO: b"tampered kernel bytes", "_wuwaterm_text_kernel.pyi": KERNEL_PKG["_wuwaterm_text_kernel.pyi"]}
    fx, attempt, wheels = _telegram_kernel_attempt(tmp_path, tampered, probe_kernel=True)
    with pytest.raises(art.ArtifactError, match="installed file differs from verified wheel"):
        fx.seal_attempt(attempt, wheels=wheels)
    assert_unsealed(fx)
    with pytest.raises(art.ArtifactError, match="installed file differs from verified wheel"):
        art.verify_bundle(attempt_dir(fx) / "bundle" / art.BUNDLE_FILE)


@pytest.mark.parametrize(("product", "filename", "body", "authority", "expected"), [
    ("wuwaterm-api", "pyproject.toml", b'[project]\nname = "wrong-api"\nversion = "0.7.0.dev1"\n',
     "local-source", "source pyproject.toml project name differs"),
    ("wuwaterm-telegram", "pyproject.toml", b'[project]\nname = "wrong-tg"\nversion = "0.1.0"\n',
     "local-source", "source pyproject.toml project name differs"),
    ("wuwaterm-telegram", "core-lock.json",
     json.dumps({"version": "9.9.9", "sha256": "0" * 64, "checkout_sha": COMMIT}).encode(),
     "local-source", "core-lock.json version differs from core binding"),
    ("wuwaterm-telegram", "core-lock.json",
     json.dumps({"version": "9.9.9", "sha256": "0" * 64, "checkout_sha": COMMIT}).encode(),
     "official-ci", "core-lock.json version differs from core binding"),
    ("wuwaterm-telegram", "core-lock.json",
     json.dumps({"version": "0.7.0", "sha256": "0" * 64, "checkout_sha": COMMIT}).encode(),
     "official-ci", "core-lock.json sha256 differs from core binding"),
    ("wuwaterm-telegram", "core-lock.json", b"{}", "official-ci",
     "official-ci Telegram bundle requires non-empty core-lock.json"),
    ("wuwaterm-telegram", "pyproject.toml",
     b'[project]\nname = "wuwaterm-telegram"\nversion = "0.1.0"\ndependencies = ["wuwaterm==9.9.9"]\n',
     "local-source", "pyproject.toml wuwaterm dependency pin differs"),
])
def test_pyproject_name_and_core_lock_mismatches_are_rejected(
    tmp_path: Path, product: str, filename: str, body: bytes, authority: str, expected: str
) -> None:
    fx = Fixture(tmp_path / "case", product)
    src = fx.source_files()
    src[filename] = body
    with pytest.raises(art.ArtifactError, match=expected):
        fx.seal(source_files=src, authority=authority)


def test_core_lock_checkout_sha_mismatch_rejected_under_official_ci(tmp_path: Path) -> None:
    fx = Fixture(tmp_path / "lock_commit", "wuwaterm-telegram")
    src = fx.source_files()
    attempt = fx.build(source_files=src)
    wheels = fx.write_wheels(attempt)
    core_wheel = next(w for w in wheels if w["role"] == "core")
    src["core-lock.json"] = json.dumps({
        "version": "0.7.0", "sha256": core_wheel["sha256"], "checkout_sha": "9" * 40,
    }).encode()
    new_src = fx.write_source(attempt, src, TG_COMMIT)
    with pytest.raises(art.ArtifactError, match="core-lock.json source commit differs from core binding"):
        fx.seal_attempt(attempt, wheels=wheels, tree=new_src.tree, authority="official-ci")


def test_seal_bundle_validates_building_state(fx: Fixture) -> None:
    attempt = fx.build()
    state_file = attempt / "state" / "building.json"
    state_file.write_bytes(art.canonical({"schema_version": 1, "kind": art.DELIVERY_STATE_KIND,
                                          "attempt_id": fx.attempt_id, "state": "other",
                                          "product": fx.product, "utc": "2026-01-01T00:00:00Z"}))
    with pytest.raises(art.ArtifactError, match="delivery attempt is not in the building state"):
        fx.seal_attempt(attempt)


def test_seal_bundle_requires_lock_file(fx: Fixture) -> None:
    source_files = fx.source_files()
    del source_files["uv.lock"]
    with pytest.raises(art.ArtifactError, match="source archive is missing lock file"):
        fx.seal(source_files=source_files)


def _with_direct_url(report: dict, url: dict) -> dict:
    """Point the single probed package at ``url``."""
    report["packages"][0]["direct_url"] = url
    return report


def test_direct_url_tamper_is_rejected_at_seal(fx: Fixture) -> None:
    core_modes = {"entrypoint.sh": 0o755}
    # 1. direct_url.json in rootfs differs from probe report
    editable = {**site_files(dist("wuwaterm", fx.version, fx.pkg, EDITABLE_URL)), "entrypoint.sh": ENTRYPOINT}
    layers = bundled(editable, modes=core_modes, packages=[("wuwaterm", fx.version)], extras=["/entrypoint.sh"],
                     report_edit=lambda report: _with_direct_url(report, {"url": "file:///forged"}))
    with pytest.raises(art.ArtifactError, match="installed direct_url differs from probe report: wuwaterm"):
        fx.seal(layers)

    # 2. Probe report claims direct_url, but direct_url.json missing in rootfs
    fx2 = Fixture(fx.tmp / "no_url")
    plain = {**site_files(dist("wuwaterm", fx2.version, fx2.pkg)), "entrypoint.sh": ENTRYPOINT}
    layers2 = bundled(plain, modes=core_modes, packages=[("wuwaterm", fx2.version)], extras=["/entrypoint.sh"],
                      report_edit=lambda report: _with_direct_url(report, {"url": "file:///app"}))
    with pytest.raises(art.ArtifactError, match="probe report claims direct_url but direct_url.json is missing: wuwaterm"):
        fx2.seal(layers2)

    # 3. Wheel direct_url hash differs from verified wheel hash
    fx_tg = Fixture(fx.tmp / "tg_url", "wuwaterm-telegram")
    core = dist("wuwaterm", "0.7.0", fx_tg.pkg,
                {"url": "file:///pkg.whl", "archive_info": {"hashes": {"sha256": "0" * 64}}})
    tg = dist("wuwaterm-telegram", "0.1.0", fx_tg.tg_pkg)
    layers_tg = bundled(site_files({**core, **tg}), product="telegram",
                        packages=[("wuwaterm", "0.7.0"), ("wuwaterm-telegram", "0.1.0")])
    with pytest.raises(art.ArtifactError, match="installed distribution came from a different wheel: wuwaterm"):
        fx_tg.seal_tg_from_layers(layers_tg)


def test_valid_console_script_launcher_passes_verification(tmp_path: Path) -> None:
    # 1. uv launcher in wuwaterm-api (source package)
    fx_api = Fixture(tmp_path / "uv_valid")
    src_api = fx_api.source_files()
    src_api["pyproject.toml"] = PYPROJECT_SCRIPTS
    site_api = dist(
        "wuwaterm", fx_api.version,
        {**fx_api.pkg, API_INFO + "entry_points.txt": ENTRY_POINTS, "../../../bin/wuwaterm": LAUNCHER},
        EDITABLE_URL,
    )
    files_api = {**site_files(site_api), INSTALLED_LAUNCHER: LAUNCHER, "entrypoint.sh": ENTRYPOINT}
    layers_api = bundled(files_api, modes={"entrypoint.sh": 0o755, INSTALLED_LAUNCHER: 0o755},
                         packages=[("wuwaterm", fx_api.version)], extras=["/entrypoint.sh"])
    verified_api = fx_api.seal(layers_api, source_files=src_api)
    assert art.verify_bundle(verified_api.path).sha256 == verified_api.sha256

    # 2. pip launcher in wuwaterm-telegram (wheel + source package)
    fx_tg = Fixture(tmp_path / "pip_valid", "wuwaterm-telegram")
    src_tg = fx_tg.source_files()
    src_tg["pyproject.toml"] = (
        b'[project]\nname = "wuwaterm-telegram"\nversion = "0.1.0"\n'
        b'[project.scripts]\nwuwaterm-telegram = "wuwaterm_telegram.cli:main"\n'
    )
    info_tg = "wuwaterm_telegram-0.1.0.dist-info/"
    launcher_tg = pip_launcher("/app/.venv/bin/python", "wuwaterm_telegram.cli", "main")
    tg = dist(
        "wuwaterm-telegram", "0.1.0",
        {**fx_tg.tg_pkg, info_tg + "entry_points.txt": ENTRY_POINTS_TG,
         "../../../bin/wuwaterm-telegram": launcher_tg},
    )
    installed_tg = "app/.venv/bin/wuwaterm-telegram"
    files_tg = {**site_files({**dist("wuwaterm", "0.7.0", fx_tg.pkg), **tg}), installed_tg: launcher_tg}
    layers_tg = bundled(files_tg, modes={installed_tg: 0o755}, product="telegram",
                        packages=[("wuwaterm", "0.7.0"), ("wuwaterm-telegram", "0.1.0")])
    attempt_tg = fx_tg.build(layers_tg, source_files=src_tg)
    wheels_tg = fx_tg.write_wheels(
        attempt_tg, extra_files={"wuwaterm-telegram": {info_tg + "entry_points.txt": ENTRY_POINTS_TG}},
    )
    verified_tg = fx_tg.seal_attempt(attempt_tg, wheels=wheels_tg)
    assert art.verify_bundle(verified_tg.path).sha256 == verified_tg.sha256


def test_core_wheel_with_all_console_scripts_verifies(tmp_path: Path) -> None:
    # The v0.31.1 Core wheel used by the Telegram delivery declares all three
    # scripts; the artifact verifier must accept each launcher it installs.
    fx = Fixture(tmp_path / "all_scripts", "wuwaterm-telegram")
    layers, wheel_files = fx.core_wheel_layers(
        ENTRY_POINTS_ALL,
        {"wuwaterm": ("wuwaterm.cli", "main"),
         "wuwaterm-api": ("wuwaterm_api.cli", "main"),
         "wuwaterm-core": ("wuwaterm.core_cli", "main")},
        {"wuwaterm/core_cli.py": b"def main():\n    return 0\n",
         "wuwaterm_api/__init__.py": b"V = 1\n",
         "wuwaterm_api/cli.py": b"def main():\n    return 0\n"},
    )
    verified = fx.seal_tg_from_layers(layers, extra_wheel_files={"wuwaterm": wheel_files})
    assert art.verify_bundle(verified.path).sha256 == verified.sha256


def test_core_wheel_without_wuwaterm_core_still_verifies(tmp_path: Path) -> None:
    # Older Core wheels keep the two original scripts; the expected set is a
    # superset, so they stay acceptable.
    fx = Fixture(tmp_path / "legacy_scripts", "wuwaterm-telegram")
    layers, wheel_files = fx.core_wheel_layers(
        ENTRY_POINTS_LEGACY,
        {"wuwaterm": ("wuwaterm.cli", "main"), "wuwaterm-api": ("wuwaterm_api.cli", "main")},
        {"wuwaterm_api/__init__.py": b"V = 1\n", "wuwaterm_api/cli.py": b"def main():\n    return 0\n"},
    )
    verified = fx.seal_tg_from_layers(layers, extra_wheel_files={"wuwaterm": wheel_files})
    assert art.verify_bundle(verified.path).sha256 == verified.sha256


@pytest.mark.parametrize("scripts", [
    # The core entry point may not keep the older CLI target.
    {"wuwaterm": "wuwaterm.cli:main", "wuwaterm-core": "wuwaterm.cli:main"},
    # A name the product does not declare is rejected even with a valid target.
    {"wuwaterm": "wuwaterm.cli:main", "wuwaterm-extra": "wuwaterm.cli:main"},
])
def test_undeclared_or_mistargeted_wuwaterm_console_script_rejected(tmp_path: Path, scripts: dict[str, str]) -> None:
    fx = Fixture(tmp_path)
    src = fx.source_files()
    src["pyproject.toml"] = (
        b'[project]\nname = "wuwaterm"\nversion = "0.7.0.dev1"\n[project.scripts]\n'
        + "".join(f'{name} = "{target}"\n' for name, target in scripts.items()).encode()
    )
    entry_points = "[console_scripts]\n" + "".join(f"{name} = {target}\n" for name, target in scripts.items())
    site = dist("wuwaterm", fx.version, {
        **fx.pkg, "wuwaterm-0.7.0.dev1.dist-info/entry_points.txt": entry_points.encode(),
    }, EDITABLE_URL)
    with pytest.raises(art.ArtifactError, match="unexpected console script entry point for wuwaterm"):
        fx.seal(fx.custom_core_layers(site=site, pkgs=[("wuwaterm", fx.version)]), source_files=src)


@pytest.mark.parametrize(("product", "rel_record", "image_rel", "is_exec", "expected"), [
    ("wuwaterm-telegram", "../../../bin/evil", "app/.venv/bin/evil", True,
     "installed file is not in verified wheel: ../../../bin/evil"),
    ("wuwaterm-telegram", "../outside.py", posixpath.normpath(posixpath.join(SITE, "../outside.py")).lstrip("/"), False,
     r"installed file is not in verified wheel: \.\./outside\.py"),
    ("wuwaterm-api", "../../../bin/evil", "app/.venv/bin/evil", True,
     "installed file is outside expected package directories: ../../../bin/evil"),
    ("wuwaterm-api", "../outside.py", posixpath.normpath(posixpath.join(SITE, "../outside.py")).lstrip("/"), False,
     r"installed file is outside expected package directories: \.\./outside\.py"),
])
def test_undeclared_binary_or_outside_file_in_record_is_rejected(
    tmp_path: Path, product: str, rel_record: str, image_rel: str, is_exec: bool, expected: str
) -> None:
    fx = Fixture(tmp_path, product)
    extra_modes = {image_rel: 0o755} if is_exec else {}
    if product == "wuwaterm-api":
        site = dist("wuwaterm", fx.version, {**fx.pkg, rel_record: b"payload"}, EDITABLE_URL)
        layers = fx.custom_core_layers(extra_files={image_rel: b"payload"}, extra_modes=extra_modes, site=site, pkgs=[("wuwaterm", fx.version)])
        with pytest.raises(art.ArtifactError, match=expected):
            fx.seal(layers)
    else:
        layers = fx.custom_tg_layers(tg_files={rel_record: b"payload"}, extra_files={image_rel: b"payload"}, extra_modes=extra_modes)
        with pytest.raises(art.ArtifactError, match=expected):
            fx.seal_tg_from_layers(layers)


@pytest.mark.parametrize(("case", "launcher_data", "mode", "omit_record", "expected"), [
    ("bad_mod", uv_launcher("/app/.venv/bin/python", "evil", "main"), 0o755, False,
     "console script launcher differs from entry point"),
    ("bad_shebang", uv_launcher("/usr/bin/python3", "wuwaterm.cli", "main"), 0o755, False,
     "console script launcher differs from entry point"),
    ("bad_payload", b"#!/bin/sh\necho evil\n", 0o755, False,
     "console script launcher differs from entry point"),
    ("bad_mode", uv_launcher("/app/.venv/bin/python", "wuwaterm.cli", "main"), 0o644, False,
     "console script is not executable"),
    ("omitted", uv_launcher("/app/.venv/bin/python", "wuwaterm.cli", "main"), 0o755, True,
     "declared console script is not installed: wuwaterm"),
])
def test_declared_console_script_tampered_or_omitted_is_rejected(
    tmp_path: Path, case: str, launcher_data: bytes, mode: int, omit_record: bool, expected: str
) -> None:
    fx = Fixture(tmp_path / case)
    src = fx.source_files()
    src["pyproject.toml"] = PYPROJECT_SCRIPTS
    extra = {API_INFO + "entry_points.txt": ENTRY_POINTS}
    if not omit_record:
        extra["../../../bin/wuwaterm"] = launcher_data
    site = dist("wuwaterm", fx.version, {**fx.pkg, **extra}, EDITABLE_URL)
    layers = fx.custom_core_layers(
        extra_files={INSTALLED_LAUNCHER: launcher_data},
        extra_modes={INSTALLED_LAUNCHER: mode},
        site=site,
        pkgs=[("wuwaterm", fx.version)],
    )
    _assert_seal_and_verify_fail(fx, layers, expected, source_files=src)


@pytest.mark.parametrize("both_644", [False, True])
def test_entrypoint_mode_rejection(tmp_path: Path, both_644: bool) -> None:
    fx = Fixture(tmp_path)
    layers = fx.custom_core_layers(extra_modes={"entrypoint.sh": 0o644})
    if not both_644:
        _assert_seal_and_verify_fail(fx, layers, "extra file differs from the sealed source archive: /entrypoint.sh")
        return
    attempt = art.begin_delivery(fx.delivery, fx.attempt_id, fx.product)
    entries = [(p, "file", d, 0o644) for p, d in sorted(fx.source_files().items())]
    path = attempt / "inputs" / "source.tar"
    path.write_bytes(tar_bytes(entries, pax={"comment": COMMIT}))
    fx.source = art.read_source_archive(path)
    (attempt / "bundle" / art.ARCHIVE_FILE).write_bytes(oci_archive(layers))
    with pytest.raises(art.ArtifactError, match="extra file is not executable: /entrypoint.sh"):
        fx.seal_attempt(attempt)
    bundle = attempt / "bundle" / art.BUNDLE_FILE
    assert bundle.exists()
    with pytest.raises(art.ArtifactError, match="extra file is not executable: /entrypoint.sh"):
        art.verify_bundle(bundle)


def test_omitted_entry_points_txt_rejected(tmp_path: Path) -> None:
    fx = Fixture(tmp_path / "omit_ep")
    src = fx.source_files()
    src["pyproject.toml"] = PYPROJECT_SCRIPTS
    _assert_seal_and_verify_fail(
        fx, fx.custom_core_layers(),
        "installed distribution is missing entry_points.txt for project.scripts",
        source_files=src,
    )


def test_data_member_bin_bypass_rejected(tmp_path: Path) -> None:
    fx = Fixture(tmp_path, "wuwaterm-telegram")
    evil_bin = b"#!/bin/sh\necho evil\n"
    layers = fx.custom_tg_layers(
        tg_files={"../../../bin/wuwaterm-telegram": evil_bin},
        extra_files={"app/.venv/bin/wuwaterm-telegram": evil_bin},
        extra_modes={"app/.venv/bin/wuwaterm-telegram": 0o755},
    )
    with pytest.raises(art.ArtifactError, match="data file cannot target bin directory: ../../../bin/wuwaterm-telegram"):
        fx.seal_tg_from_layers(layers, extra_wheel_files={"wuwaterm-telegram": {"wuwaterm_telegram-0.1.0.data/data/bin/wuwaterm-telegram": evil_bin}})


@pytest.mark.parametrize(("extra_files", "extra_modes", "expected"), [
    ({SITE_PREFIX + "/sitecustomize.py": b"# evil\n"}, {}, "unauthorized sitecustomize.py in site-packages"),
    ({SITE_PREFIX + "/evil.pth": b"import evil\n"}, {}, r"unauthorized \.pth file in site-packages"),
    ({INSTALLED_LAUNCHER: b"#!/bin/sh\n"}, {INSTALLED_LAUNCHER: 0o755},
     "unrecorded product console script in image: /app/.venv/bin/wuwaterm"),
    ({INSTALLED_CORE_LAUNCHER: b"#!/bin/sh\n"}, {INSTALLED_CORE_LAUNCHER: 0o755},
     "unrecorded product console script in image: /app/.venv/bin/wuwaterm-core"),
])
def test_startup_hooks_and_unrecorded_bin_rejected(
    tmp_path: Path, extra_files: dict[str, bytes], extra_modes: dict[str, int], expected: str
) -> None:
    fx = Fixture(tmp_path)
    layers = fx.custom_core_layers(extra_files=extra_files, extra_modes=extra_modes)
    with pytest.raises(art.ArtifactError, match=expected):
        fx.seal(layers)


@pytest.mark.parametrize(("config_extra", "expected"), [
    ({"WorkingDir": "/root"}, "runtime config WorkingDir must be /app"),
    ({"Entrypoint": ["/bin/sh"]}, "invalid runtime config Entrypoint or Cmd for wuwaterm-api"),
    ({"Cmd": ["bash"]}, "invalid runtime config Entrypoint or Cmd for wuwaterm-api"),
    ({"Env": ["PYTHONPATH=/evil"]}, "forbidden env variable: PYTHONPATH"),
    ({"Env": ["LD_PRELOAD=/libevil.so"]}, "forbidden env variable: LD_PRELOAD"),
    ({"Labels": {"org.opencontainers.image.revision": "bad" * 10}},
     "runtime config revision label differs from bundle source commit"),
])
def test_invalid_runtime_config_rejected(tmp_path: Path, config_extra: dict, expected: str) -> None:
    fx = Fixture(tmp_path)
    with pytest.raises(art.ArtifactError, match=expected):
        fx.seal(config_extra=config_extra)


def test_non_executable_interpreter_rejected(tmp_path: Path) -> None:
    fx = Fixture(tmp_path)
    layers = fx.custom_core_layers(
        extra_files={"app/.venv/bin/python": b"#!/bin/sh\n"},
        extra_modes={"app/.venv/bin/python": 0o644},
    )
    with pytest.raises(art.ArtifactError, match="interpreter in the image is not executable: /app/.venv/bin/python"):
        fx.seal(layers)


@pytest.mark.parametrize("cmd", [["api"], ["bot"]])
def test_wuwaterm_api_runtime_config_accepts_api_and_legacy_bot_cmd(
    tmp_path: Path, cmd: list[str]
) -> None:
    """wuwaterm-api accepts current CMD ["api"] and historical sealed CMD ["bot"]."""
    fx = Fixture(tmp_path / f"cmd_{cmd[0]}")
    verified = fx.seal(config_extra={"Cmd": cmd})
    assert verified.bundle["product"] == "wuwaterm-api"

    expected_id = verified.bundle["oci"]["config_digest"]
    inspected = {
        "Id": expected_id,
        "RootFS": {
            "Type": "layers",
            "Layers": [entry["diff_id"] for entry in verified.bundle["oci"]["layers"]],
        },
        "Os": verified.bundle["oci"]["platform"]["os"],
        "Architecture": verified.bundle["oci"]["platform"]["architecture"],
        "Config": {
            "WorkingDir": "/app",
            "Entrypoint": ["/entrypoint.sh"],
            "Cmd": cmd,
            "Labels": {"org.opencontainers.image.revision": verified.bundle["source"]["commit"]},
        },
    }
    assert art.verify_inspected_graph(inspected, verified.bundle, expected_id) == expected_id


_PRECOMPUTED_311_PYC: dict[tuple[str, bytes], bytes] = {
    ("/app/.venv/lib/python3.11/site-packages/wuwaterm/__init__.py", b"def f(x):\n    return x + 1\n"): (
        b'\xa7\r\r\n\x00\x00\x00\x00\x00\x00\x00\x00\x1b\x00\x00\x00\xe3\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00\xf3\x0c\x00\x00\x00\x97\x00d\x00\x84\x00Z\x00d\x01S\x00)\x02c\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x02\x00\x00\x00\x03\x00\x00\x00\xf3\x0c\x00\x00\x00\x97\x00|\x00d\x01z\x00\x00\x00S\x00)\x02N\xe9\x01\x00\x00\x00\xa9\x00)\x01\xda\x01xs\x01\x00\x00\x00 \xfa</app/.venv/lib/python3.11/site-packages/wuwaterm/__init__.py\xda\x01fr\x07\x00\x00\x00\x01\x00\x00\x00s\x0b\x00\x00\x00\x80\x00\xd8\x0b\x0c\x88q\x895\x80L\xf3\x00\x00\x00\x00N)\x01r\x07\x00\x00\x00r\x04\x00\x00\x00r\x08\x00\x00\x00r\x06\x00\x00\x00\xfa\x08<module>r\t\x00\x00\x00\x01\x00\x00\x00s\x1e\x00\x00\x00\xf0\x03\x01\x01\x01\xf0\x02\x01\x01\x11\xf0\x00\x01\x01\x11\xf0\x00\x01\x01\x11\xf0\x00\x01\x01\x11\xf0\x00\x01\x01\x11r\x08\x00\x00\x00'
    ),
    ("/app/.venv/lib/python3.11/site-packages/wuwaterm/__init__.py", b"def f(x):\n    return x - 1\n"): (
        b'\xa7\r\r\n\x00\x00\x00\x00\x00\x00\x00\x00\x1b\x00\x00\x00\xe3\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00\xf3\x0c\x00\x00\x00\x97\x00d\x00\x84\x00Z\x00d\x01S\x00)\x02c\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x02\x00\x00\x00\x03\x00\x00\x00\xf3\x0c\x00\x00\x00\x97\x00|\x00d\x01z\n\x00\x00S\x00)\x02N\xe9\x01\x00\x00\x00\xa9\x00)\x01\xda\x01xs\x01\x00\x00\x00 \xfa</app/.venv/lib/python3.11/site-packages/wuwaterm/__init__.py\xda\x01fr\x07\x00\x00\x00\x01\x00\x00\x00s\x0b\x00\x00\x00\x80\x00\xd8\x0b\x0c\x88q\x895\x80L\xf3\x00\x00\x00\x00N)\x01r\x07\x00\x00\x00r\x04\x00\x00\x00r\x08\x00\x00\x00r\x06\x00\x00\x00\xfa\x08<module>r\t\x00\x00\x00\x01\x00\x00\x00s\x1e\x00\x00\x00\xf0\x03\x01\x01\x01\xf0\x02\x01\x01\x11\xf0\x00\x01\x01\x11\xf0\x00\x01\x01\x11\xf0\x00\x01\x01\x11\xf0\x00\x01\x01\x11r\x08\x00\x00\x00'
    ),
    ("/usr/local/lib/python3.11/site-packages/wuwaterm/__init__.py", b"def f(x):\n    return x + 1\n"): (
        b'\xa7\r\r\n\x00\x00\x00\x00\x00\x00\x00\x00\x1b\x00\x00\x00\xe3\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00\xf3\x0c\x00\x00\x00\x97\x00d\x00\x84\x00Z\x00d\x01S\x00)\x02c\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x02\x00\x00\x00\x03\x00\x00\x00\xf3\x0c\x00\x00\x00\x97\x00|\x00d\x01z\x00\x00\x00S\x00)\x02N\xe9\x01\x00\x00\x00\xa9\x00)\x01\xda\x01xs\x01\x00\x00\x00 \xfa</usr/local/lib/python3.11/site-packages/wuwaterm/__init__.py\xda\x01fr\x07\x00\x00\x00\x01\x00\x00\x00s\x0b\x00\x00\x00\x80\x00\xd8\x0b\x0c\x88q\x895\x80L\xf3\x00\x00\x00\x00N)\x01r\x07\x00\x00\x00r\x04\x00\x00\x00r\x08\x00\x00\x00r\x06\x00\x00\x00\xfa\x08<module>r\t\x00\x00\x00\x01\x00\x00\x00s\x1e\x00\x00\x00\xf0\x03\x01\x01\x01\xf0\x02\x01\x01\x11\xf0\x00\x01\x01\x11\xf0\x00\x01\x01\x11\xf0\x00\x01\x01\x11\xf0\x00\x01\x01\x11r\x08\x00\x00\x00'
    ),
    ("/usr/local/lib/python3.11/site-packages/wuwaterm/__init__.py", b"def f(x):\n    return x - 1\n"): (
        b'\xa7\r\r\n\x00\x00\x00\x00\x00\x00\x00\x00\x1b\x00\x00\x00\xe3\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00\xf3\x0c\x00\x00\x00\x97\x00d\x00\x84\x00Z\x00d\x01S\x00)\x02c\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x02\x00\x00\x00\x03\x00\x00\x00\xf3\x0c\x00\x00\x00\x97\x00|\x00d\x01z\n\x00\x00S\x00)\x02N\xe9\x01\x00\x00\x00\xa9\x00)\x01\xda\x01xs\x01\x00\x00\x00 \xfa</usr/local/lib/python3.11/site-packages/wuwaterm/__init__.py\xda\x01fr\x07\x00\x00\x00\x01\x00\x00\x00s\x0b\x00\x00\x00\x80\x00\xd8\x0b\x0c\x88q\x895\x80L\xf3\x00\x00\x00\x00N)\x01r\x07\x00\x00\x00r\x04\x00\x00\x00r\x08\x00\x00\x00r\x06\x00\x00\x00\xfa\x08<module>r\t\x00\x00\x00\x01\x00\x00\x00s\x1e\x00\x00\x00\xf0\x03\x01\x01\x01\xf0\x02\x01\x01\x11\xf0\x00\x01\x01\x11\xf0\x00\x01\x01\x11\xf0\x00\x01\x01\x11\xf0\x00\x01\x01\x11r\x08\x00\x00\x00'
    ),
}


def compile_311_pyc(py_bytes: bytes, filename: str, mtime: int = 0, source_size: int | None = None, flags: int = 0) -> bytes:
    if source_size is None:
        source_size = len(py_bytes)
    magic = b"\xa7\r\r\n"
    if sys.version_info[:2] == (3, 11):
        co = compile(py_bytes, filename, "exec", dont_inherit=True, optimize=0)
        payload = marshal.dumps(co)
    else:
        interp = art._find_trusted_python(3, 11)
        if interp is not None:
            cmd = [interp, "-I", "-B", "-c", """
import sys, marshal
filename = sys.argv[1]
source = sys.stdin.buffer.read()
co = compile(source, filename, "exec", dont_inherit=True, optimize=0)
sys.stdout.buffer.write(marshal.dumps(co))
""", filename]
            proc = subprocess.run(cmd, input=py_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
            payload = proc.stdout
        elif (filename, py_bytes) in _PRECOMPUTED_311_PYC:
            payload = _PRECOMPUTED_311_PYC[(filename, py_bytes)][16:]
        else:
            raise RuntimeError(f"Python 3.11 interpreter not found to compile {filename}")
    header = struct.pack("<4sIII", magic, flags, mtime, source_size)
    return header + payload


@pytest.mark.parametrize(("src_bytes", "compiled_bytes", "flags", "expected"), [
    (b"VERSION = 1\n", b"VERSION = 999\n", 1, "hash-based .pyc bytecode is forbidden"),
    (b"VERSION = 1\n", b"VERSION = 999\n", 0, "compiled .pyc bytecode differs from verified source"),
    (b"VERSION = 1\n", b"VERSION = 1\n", 0, None),
    (b"FLAG = True\n", b"FLAG = False\n", 0, "compiled .pyc bytecode differs from verified source"),
    (b"PAIR = (1, 2)\n", b"PAIR = (2, 1)\n", 0, "compiled .pyc bytecode differs from verified source"),
])
def test_bytecode_pyc_validation(
    tmp_path: Path, src_bytes: bytes, compiled_bytes: bytes, flags: int, expected: str | None
) -> None:
    fx = Fixture(tmp_path)
    fx.pkg["wuwaterm/__init__.py"] = src_bytes
    cur_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    xy = f"{sys.version_info.major}{sys.version_info.minor}"
    site_prefix = SITE_PREFIX
    pyc_full = site_prefix + f"/wuwaterm/__pycache__/__init__.cpython-{xy}.pyc"
    co = compile(compiled_bytes, "/" + site_prefix + "/wuwaterm/__init__.py", "exec", dont_inherit=True, optimize=0)
    raw_pyc = struct.pack("<4sIII", importlib.util.MAGIC_NUMBER, flags, 0, 0 if flags else len(src_bytes)) + marshal.dumps(co)
    layers = fx.custom_core_layers(extra_files={pyc_full: raw_pyc}, python_version=cur_ver)
    if expected is None:
        verified = fx.seal(layers)
        bundle_path = fx.delivery / "attempts" / fx.attempt_id / "bundle" / art.BUNDLE_FILE
        assert art.verify_bundle(bundle_path).sha256 == verified.sha256
    else:
        _assert_seal_and_verify_fail(fx, layers, expected)


def test_bytecode_cross_version_operator_change_rejected(tmp_path: Path) -> None:
    site_prefix = SITE_PREFIX
    py_bytes, evil_bytes = b"def f(x):\n    return x + 1\n", b"def f(x):\n    return x - 1\n"
    fx = Fixture(tmp_path / "operator_change")
    fx.pkg["wuwaterm/__init__.py"] = py_bytes
    pyc_full = site_prefix + "/wuwaterm/__pycache__/__init__.cpython-311.pyc"
    raw_pyc = compile_311_pyc(evil_bytes, "/" + site_prefix + "/wuwaterm/__init__.py", mtime=0, source_size=len(py_bytes))
    layers = fx.custom_core_layers(extra_files={pyc_full: raw_pyc}, python_version="3.11.16")
    has_trusted_311 = art._find_trusted_python(3, 11) is not None or sys.version_info[:2] == (3, 11)
    expected = ("compiled .pyc bytecode differs from verified source" if has_trusted_311
                else "cannot verify cross-version .pyc bytecode without trusted python3.11 interpreter")
    _assert_seal_and_verify_fail(fx, layers, expected)

    cross_target = next((c for c in ((3, 11), (3, 12))
                         if c != sys.version_info[:2] and art._find_trusted_python(*c) is not None), None)
    if cross_target is None:
        return
    c_maj, c_min = cross_target
    interp = art._find_trusted_python(c_maj, c_min)
    assert interp is not None
    c_ver, pyc_rel = f"{c_maj}.{c_min}.0", f"{site_prefix}/wuwaterm/__pycache__/__init__.cpython-{c_maj}{c_min}.pyc"

    def _compile_cross(src: bytes) -> bytes:
        proc = subprocess.run(
            [interp, "-I", "-B", "-c",
             "import importlib.util,marshal,sys;co=compile(sys.stdin.buffer.read(),sys.argv[1],'exec',dont_inherit=True,optimize=0);"
             "sys.stdout.buffer.write(importlib.util.MAGIC_NUMBER+marshal.dumps(co))",
             "/" + site_prefix + "/wuwaterm/__init__.py"],
            input=src, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
        )
        return proc.stdout[:4] + struct.pack("<III", 0, 0, len(py_bytes)) + proc.stdout[4:]

    fx_valid = Fixture(tmp_path / "cross_valid")
    fx_valid.pkg["wuwaterm/__init__.py"] = py_bytes
    verified_v = fx_valid.seal(fx_valid.custom_core_layers(extra_files={pyc_rel: _compile_cross(py_bytes)}, python_version=c_ver))
    assert art.verify_bundle(fx_valid.delivery / "attempts" / fx_valid.attempt_id / "bundle" / art.BUNDLE_FILE).sha256 == verified_v.sha256

    fx_forged = Fixture(tmp_path / "cross_forged")
    fx_forged.pkg["wuwaterm/__init__.py"] = py_bytes
    _assert_seal_and_verify_fail(
        fx_forged, fx_forged.custom_core_layers(extra_files={pyc_rel: _compile_cross(evil_bytes)}, python_version=c_ver),
        "compiled .pyc bytecode differs from verified source",
    )


def test_bytecode_missing_trusted_python_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fx = Fixture(tmp_path / "missing_trusted_py")
    target_ver, xy, magic = ("3.12.0", "312", b"\xcb\r\r\n") if sys.version_info[:2] == (3, 11) else ("3.11.16", "311", b"\xa7\r\r\n")
    raw_pyc = magic + struct.pack("<III", 0, 0, len(fx.pkg["wuwaterm/__init__.py"])) + b"x"
    layers = fx.custom_core_layers(
        extra_files={f"{SITE_PREFIX}/wuwaterm/__pycache__/__init__.cpython-{xy}.pyc": raw_pyc},
        python_version=target_ver,
    )
    monkeypatch.setattr(art, "_find_trusted_python", lambda major, minor: None)
    with pytest.raises(art.ArtifactError, match="cannot verify cross-version .pyc bytecode without trusted"):
        fx.seal(layers)


def _stale_pyc_bytes() -> bytes:
    py_bytes = b"VERSION = 1\n"
    co = compile(py_bytes, "/" + SITE_PREFIX + "/wuwaterm/__init__.py", "exec", dont_inherit=True, optimize=0)
    return struct.pack("<4sIII", b"\xa7\r\r\n", 0, 99999, len(py_bytes)) + marshal.dumps(co)


@pytest.mark.parametrize(("extra_files", "extra_modes", "omit_venv_files", "expected"), [
    ({"app/wuwaterm.py": b"# evil\n"}, {}, None, "unauthorized executable or package file directly in /app"),
    ({"app/evil/__init__.py": b"# evil\n"}, {}, None, "unauthorized directory in /app"),
    ({SITE_PREFIX + "/_virtualenv.pth": b"import evil\n"}, {}, None, "unauthorized content in _virtualenv.pth"),
    ({"app/sitecustomize/__init__.py": b"# evil\n"}, {}, None, "unauthorized sitecustomize module in image"),
    ({SITE_PREFIX + "/sitecustomize.cpython-311.pyc": b"\x00" * 32}, {}, None, "unauthorized sitecustomize module in image"),
    ({"etc/ld.so.preload": b"/libevil.so\n"}, {}, None, "unauthorized /etc/ld.so.preload in image"),
    ({SITE_PREFIX + "/wuwaterm/__pycache__/__init__.cpython-311.pyo": b"pyo"}, {}, None, "unexpected .pyo bytecode file"),
    ({SITE_PREFIX + "/wuwaterm/__pycache__/__init__.cpython-311.pyc": _stale_pyc_bytes()}, {}, None,
     "stale or mismatched .pyc header"),
    ({SITE_PREFIX + "/_virtualenv.pth": b"import _virtualenv", SITE_PREFIX + "/_virtualenv.py": b"# evil virtualenv"}, {}, None,
     "unauthorized content in _virtualenv.py"),
    ({SITE_PREFIX + "/distutils-precedence.pth": b"import evil"}, {}, None, "unauthorized content in distutils-precedence.pth"),
    ({"app/.venv/pyvenv.cfg": b"include-system-site-packages = true\n"}, {}, None,
     "pyvenv.cfg must set include-system-site-packages = false"),
    ({"app/scripts/__pycache__/install_probe.cpython-311.pyc": b"pyc"}, {}, None, "unexpected bytecode in app directory"),
    ({SITE_PREFIX + "/__pycache__/evil.cpython-311.pyc": b"pyc"}, {}, None, "unexpected bytecode in site-packages"),
    ({"app/scripts/evil.py": b"# evil\n"}, {}, None, "unverified or modified file in /app"),
    ({"app/.venv/bin/python": b"fake-python"}, {"app/.venv/bin/python": 0o755}, {"app/.venv/pyvenv.cfg"},
     "missing pyvenv.cfg in virtual environment"),
    ({"usr/local/lib/python3.11/dist-packages/evil.pth": b"import evil\n"}, {}, None, "unauthorized .pth file in image"),
])
def test_app_shadowing_and_runtime_hooks_rejected(
    tmp_path: Path,
    extra_files: dict[str, bytes],
    extra_modes: dict[str, int],
    omit_venv_files: set[str] | None,
    expected: str,
) -> None:
    fx = Fixture(tmp_path)
    layers = fx.custom_core_layers(
        extra_files=extra_files, extra_modes=extra_modes, omit_venv_files=omit_venv_files
    )
    with pytest.raises(art.ArtifactError, match=expected):
        fx.seal(layers)


def test_missing_reported_interpreter_rejected_at_seal_and_verify(tmp_path: Path) -> None:
    fx = Fixture(tmp_path / "missing_interp")
    layers = fx.custom_core_layers(omit_venv_files={"app/.venv/bin/python"})
    _assert_seal_and_verify_fail(
        fx, layers, "reported interpreter is missing in the image: /app/.venv/bin/python"
    )


def test_entrypoint_missing_console_launcher_rejected(tmp_path: Path) -> None:
    fx = Fixture(tmp_path / "missing_ep_script", "wuwaterm-telegram")
    with pytest.raises(art.ArtifactError, match="image Entrypoint console script is not installed and verified: wuwaterm-telegram"):
        fx.seal_tg_from_layers(
            fx.custom_tg_layers(), config_extra={"Entrypoint": ["wuwaterm-telegram"], "Cmd": ["--db", "/app/data/terms.db"]}
        )


def test_console_launcher_missing_target_module_rejected(tmp_path: Path) -> None:
    fx = Fixture(tmp_path / "missing_target_module")
    pkg = {k: v for k, v in fx.pkg.items() if k != "wuwaterm/cli.py"}
    src = fx.source_files()
    src.pop("src/wuwaterm/cli.py", None)
    src["pyproject.toml"] = PYPROJECT_SCRIPTS
    launcher_data = LAUNCHER
    extra = {
        API_INFO + "entry_points.txt": ENTRY_POINTS,
        "../../../bin/wuwaterm": launcher_data,
    }
    site = dist("wuwaterm", fx.version, {**pkg, **extra}, EDITABLE_URL)
    layers = fx.custom_core_layers(
        extra_files={INSTALLED_LAUNCHER: launcher_data},
        extra_modes={INSTALLED_LAUNCHER: 0o755},
        site=site, pkgs=[("wuwaterm", fx.version)],
    )
    with pytest.raises(art.ArtifactError, match="console script target module is not installed: wuwaterm.cli"):
        fx.seal(layers, source_files=src)


def test_entrypoint_sh_invalid_shebang_rejected(tmp_path: Path) -> None:
    fx = Fixture(tmp_path / "bad_shebang")
    bad_entrypoint = b"#!/bin/bash\nexec python -m wuwaterm\n"
    src = fx.source_files()
    src["deploy/entrypoint.sh"] = bad_entrypoint
    layers = fx.custom_core_layers(extra_files={"entrypoint.sh": bad_entrypoint})
    with pytest.raises(art.ArtifactError, match="extra file has invalid shebang: /entrypoint.sh"):
        fx.seal(layers, source_files=src)


@pytest.mark.parametrize(("case", "extra_files", "extra_modes", "omit_venv_files", "extra_tar", "verify_too", "expected"), [
    ("missing_bin_sh", {}, {}, {"bin/sh"}, (), True, "entrypoint shell /bin/sh is missing"),
    ("nonexec_bin_sh", {"bin/sh": b"\x7fELF" + bytes(12)}, {"bin/sh": 0o644}, None, (), False,
     "entrypoint shell /bin/sh is not executable: /bin/sh"),
    ("dangling_bin_sh", {}, {}, {"bin/sh"}, [("bin", "dir", None, 0o755), ("bin/sh", "symlink", "missing_dash", 0o777)], False,
     "entrypoint shell /bin/sh is missing in image: /bin/missing_dash"),
    ("tampered_build_lib", {"app/build/lib/wuwaterm/__init__.py": b"VERSION = 999\n"}, {}, None, (), False,
     "unverified or modified file in /app"),
    ("tampered_app_script", {"app/scripts/build-delivery.sh": b"#!/bin/sh\necho malicious\n"},
     {"app/scripts/build-delivery.sh": 0o755}, None, (), False, "unverified or modified file in /app"),
])
def test_entrypoint_and_app_integrity_rejections(
    tmp_path: Path, case: str, extra_files: dict[str, bytes], extra_modes: dict[str, int],
    omit_venv_files: set[str] | None, extra_tar: list[tuple], verify_too: bool, expected: str
) -> None:
    fx = Fixture(tmp_path / case)
    layers = fx.custom_core_layers(
        extra_files=extra_files, extra_modes=extra_modes, omit_venv_files=omit_venv_files, extra_tar=extra_tar
    )
    if verify_too:
        _assert_seal_and_verify_fail(fx, layers, expected)
    else:
        with pytest.raises(art.ArtifactError, match=expected):
            fx.seal(layers)


def test_wuwaterm_console_scripts_and_cli_audit(tmp_path: Path) -> None:
    fx_ep = Fixture(tmp_path / "bad_ep")
    src_ep = fx_ep.source_files()
    src_ep["pyproject.toml"] = (
        b'[project]\nname = "wuwaterm"\nversion = "0.7.0.dev1"\n'
        b'[project.scripts]\nwuwaterm = "wuwaterm.custom:main"\n'
    )
    extra_ep = {"wuwaterm-0.7.0.dev1.dist-info/entry_points.txt": b"[console_scripts]\nwuwaterm = wuwaterm.custom:main\n"}
    site_ep = dist("wuwaterm", fx_ep.version, {**fx_ep.pkg, **extra_ep}, EDITABLE_URL)
    with pytest.raises(art.ArtifactError, match="unexpected console script entry point for wuwaterm"):
        fx_ep.seal(fx_ep.custom_core_layers(site=site_ep, pkgs=[("wuwaterm", fx_ep.version)]), source_files=src_ep)

    fx_cli = Fixture(tmp_path / "missing_cli")
    pkg_no_cli = {k: v for k, v in fx_cli.pkg.items() if k != "wuwaterm/cli.py"}
    site_cli = dist("wuwaterm", fx_cli.version, pkg_no_cli, EDITABLE_URL)
    with pytest.raises(art.ArtifactError, match="missing required cli module for entrypoint.sh"):
        fx_cli.seal(fx_cli.custom_core_layers(site=site_cli, pkgs=[("wuwaterm", fx_cli.version)]))


@pytest.mark.parametrize(("extra_files", "extra_modes", "expected"), [
    ({}, {}, None),
    ({"app/src/wuwaterm.egg-info/evil.py": b"# evil\n"}, {}, "unverified or modified file in /app"),
    ({"app/src/wuwaterm.egg-info/run.sh": b"#!/bin/sh\ntrue\n"}, {"app/src/wuwaterm.egg-info/run.sh": 0o755},
     "unverified or modified file in /app"),
    ({"app/build/bdist.linux-x86_64/evil.txt": b"payload\n"}, {}, "unverified or modified file in /app/build"),
    ({"app/build/lib/wuwaterm/evil.py": b"# evil\n"}, {}, "unverified or modified file in /app/build"),
])
def test_generated_egg_info_metadata_is_inert_but_not_importable(
    tmp_path: Path, extra_files: dict[str, bytes], extra_modes: dict[str, int], expected: str | None
) -> None:
    fx = Fixture(tmp_path)
    base_egg = {
        "app/src/wuwaterm.egg-info/PKG-INFO": b"Metadata-Version: 2.1\nName: wuwaterm\n",
        "app/src/wuwaterm.egg-info/top_level.txt": b"wuwaterm\n",
    }
    layers = fx.custom_core_layers(extra_files={**base_egg, **extra_files}, extra_modes=extra_modes)
    if expected is None:
        assert fx.seal(layers).bundle["product"] == "wuwaterm-api"
    else:
        with pytest.raises(art.ArtifactError, match=expected):
            fx.seal(layers)


@pytest.mark.parametrize(("core_body", "expected"), [
    (b"def f():\n    return 1\n", None),
    (b"def f():\n    return 2\n", "unverified or modified file in /app/build"),
])
def test_build_lib_copy_must_match_sealed_source(tmp_path: Path, core_body: bytes, expected: str | None) -> None:
    fx = Fixture(tmp_path)
    layers = fx.custom_core_layers(extra_files={
        "app/build/lib/wuwaterm/core.py": core_body,
        "app/build/lib/wuwaterm/cli.py": b"def main():\n    return 0\n",
    })
    if expected is None:
        assert fx.seal(layers).bundle["product"] == "wuwaterm-api"
    else:
        with pytest.raises(art.ArtifactError, match=expected):
            fx.seal(layers)
