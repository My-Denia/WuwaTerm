"""Read a sealed OCI image archive into an effective container filesystem.

This is the leaf of the artifact tooling: it imports nothing from the
repository, so ``component_artifact``, the Docker socket client and the tests
all reach the same failure type and the same byte-level validators.

Everything here is pure parsing of files the build already sealed: no daemon
call, no subprocess and no trust in the build-time probe report. ``RootFS``
rebuilds the effective image filesystem from the layer tars (honouring
whiteouts) and keeps the bytes of only the paths the verifier hashes.
"""
from __future__ import annotations

import dataclasses
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import posixpath
import re
import stat
import tarfile
from typing import Any, BinaryIO, Callable


# --------------------------------------------------------------------------
# artifact failure, and the byte-level validators every artifact module shares
# --------------------------------------------------------------------------

class ArtifactError(RuntimeError):
    """A bundle, acquisition or artifact record cannot be accepted."""


def _fail(message: str) -> None:
    raise ArtifactError(message)


_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_CHUNK = 1024 * 1024
_MAX_JSON = 16 * 1024 * 1024
_MAX_CAPTURE = 16 * 1024 * 1024


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail("duplicate JSON key")
        result[key] = value
    return result


def _parse_json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=lambda _: _fail("non-finite JSON number"))
    except (UnicodeError, ValueError) as exc:
        raise ArtifactError("invalid JSON") from exc


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _digest(value: Any, what: str) -> str:
    if type(value) is not str or not _DIGEST.fullmatch(value):
        _fail("invalid " + what)
    return value


def _int(value: Any, what: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        _fail("invalid " + what)
    return value


# --------------------------------------------------------------------------
# safe file reading
# --------------------------------------------------------------------------

def _read_regular(path: Path, limit: int) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise ArtifactError("cannot open " + path.name) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            _fail(path.name + " is not a bounded regular file")
        chunks, total = [], 0
        while chunk := os.read(fd, _CHUNK):
            total += len(chunk)
            if total > limit:
                _fail(path.name + " exceeds its size limit")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _hash_file(path: Path) -> tuple[str, int]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise ArtifactError("cannot open " + path.name) from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            _fail(path.name + " is not a regular file")
        digest, size = hashlib.sha256(), 0
        while chunk := os.read(fd, _CHUNK):
            digest.update(chunk)
            size += len(chunk)
        return digest.hexdigest(), size
    finally:
        os.close(fd)


def _member_name(raw: str) -> str:
    name = raw[2:] if raw.startswith("./") else raw
    name = name.rstrip("/")
    if not name or name.startswith("/") or "\\" in name or "\x00" in name:
        _fail("unsafe archive member name")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        _fail("unsafe archive member name")
    return name


class _HashingReader(io.RawIOBase):
    def __init__(self, stream: BinaryIO, limit: int | None = None) -> None:
        self._stream, self._limit = stream, limit
        self.digest, self.size = hashlib.sha256(), 0

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        want = len(buffer)
        if self._limit is not None:
            want = min(want, self._limit - self.size)
            if want <= 0:
                return 0
        data = self._stream.read(want)
        buffer[:len(data)] = data
        self.digest.update(data)
        self.size += len(data)
        return len(data)

    def drain(self) -> None:
        while self.read(_CHUNK):
            pass


# --------------------------------------------------------------------------
# paths the in-image install probe writes; the capture predicate selects them
# --------------------------------------------------------------------------

REPORT_PATH = "/usr/local/share/wuwaterm/install-probe.json"
PROGRAM_PATH = "/app/scripts/install_probe.py"


# --------------------------------------------------------------------------
# filesystem reconstruction
# --------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Node:
    kind: str            # "file" | "dir" | "symlink" | "other"
    mode: int
    size: int
    sha256: str | None
    link: str | None
    layer: int
    mtime: int = 0


class RootFS:
    """Effective image filesystem metadata reconstructed from layer tars."""

    def __init__(self, capture: Callable[[str], bool]) -> None:
        self.nodes: dict[str, Node] = {}
        self.content: dict[str, bytes] = {}
        self.layer_entries: list[list[tuple[str, str]]] = []
        self._capture = capture

    def _drop(self, path: str, *, keep_self: bool = False) -> None:
        prefix = path + "/"
        for key in [k for k in self.nodes if k.startswith(prefix)]:
            del self.nodes[key]
            self.content.pop(key, None)
        if not keep_self:
            self.nodes.pop(path, None)
            self.content.pop(path, None)

    def apply_layer(self, index: int, stream: BinaryIO) -> None:
        additions: list[tuple[str, Node, bytes | None, str | None]] = []
        whiteouts: list[str] = []
        opaque: list[str] = []
        listing: list[tuple[str, str]] = []
        seen: set[str] = set()
        try:
            with tarfile.open(fileobj=stream, mode="r|") as layer:
                for member in layer:
                    if member.name in (".", "./"):
                        # Root directory metadata only; it cannot hide or change a probed path.
                        if not member.isdir():
                            _fail("layer root entry is not a directory")
                        continue
                    name = _member_name(member.name)
                    if name in seen:
                        _fail("duplicate layer entry")
                    seen.add(name)
                    base = posixpath.basename(name)
                    parent = posixpath.dirname(name)
                    if base == ".wh..wh..opq":
                        opaque.append(parent)
                        listing.append((name, "opaque"))
                        continue
                    if base.startswith(".wh..wh."):
                        _fail("unsupported whiteout entry")
                    if base.startswith(".wh."):
                        whiteouts.append(posixpath.join(parent, base[4:]) if parent else base[4:])
                        listing.append((name, "whiteout"))
                        continue
                    mode = member.mode & 0o7777
                    mtime = int(member.mtime)
                    if member.isreg():
                        data = layer.extractfile(member)
                        if data is None:
                            _fail("layer file unavailable")
                        digest, size, kept = hashlib.sha256(), 0, []
                        keep = self._capture(name) and member.size <= _MAX_CAPTURE
                        while chunk := data.read(_CHUNK):
                            digest.update(chunk)
                            size += len(chunk)
                            if keep:
                                kept.append(chunk)
                        if size != member.size:
                            _fail("layer file truncated")
                        node = Node("file", mode, size, digest.hexdigest(), None, index, mtime)
                        additions.append((name, node, b"".join(kept) if keep else None, None))
                        listing.append((name, "file"))
                    elif member.isdir():
                        additions.append((name, Node("dir", mode, 0, None, None, index, mtime), None, None))
                        listing.append((name, "dir"))
                    elif member.issym():
                        additions.append((name, Node("symlink", mode, 0, None, member.linkname, index, mtime), None, None))
                        listing.append((name, "symlink"))
                    elif member.islnk():
                        additions.append((name, Node("file", mode, 0, None, None, index, mtime), None,
                                          _member_name(member.linkname)))
                        listing.append((name, "hardlink"))
                    else:
                        additions.append((name, Node("other", mode, 0, None, None, index, mtime), None, None))
                        listing.append((name, "other"))
        except tarfile.TarError as exc:
            raise ArtifactError("invalid layer tar") from exc
        # Whiteouts act on the lower layers only; additions of this layer win.
        for path in opaque:
            self._drop(path, keep_self=True)
        for path in whiteouts:
            self._drop(path)
        for name, node, data, hardlink in additions:
            parent = posixpath.dirname(name)
            while parent:
                existing = self.nodes.get(parent)
                if existing is not None and existing.kind != "dir":
                    _fail("layer entry is placed below a non-directory")
                parent = posixpath.dirname(parent)
            previous = self.nodes.get(name)
            if previous is not None and (previous.kind == "dir") != (node.kind == "dir"):
                self._drop(name)
            if hardlink is not None:
                target = self.nodes.get(hardlink)
                if target is None or target.kind != "file":
                    _fail("hard link target is not a regular file")
                node = dataclasses.replace(target, mode=node.mode, layer=index)
                data = self.content.get(hardlink)
            self.nodes[name] = node
            if data is not None:
                self.content[name] = data
            else:
                self.content.pop(name, None)
        self.layer_entries.append(listing)

    def resolve(self, path: str) -> str:
        """Resolve directory symlinks in the parents; the last component is not followed."""
        parts = [p for p in path.strip("/").split("/") if p]
        resolved: list[str] = []
        hops = 0
        while parts:
            part = parts.pop(0)
            if part == ".":
                continue
            if part == "..":
                if resolved:
                    resolved.pop()
                continue
            candidate = "/".join(resolved + [part])
            node = self.nodes.get(candidate)
            if parts and node is not None and node.kind == "symlink":
                hops += 1
                if hops > 40:
                    _fail("symlink loop in image filesystem")
                link = node.link or ""
                if link.startswith("/"):
                    resolved = []
                parts = [p for p in link.split("/") if p] + parts
                continue
            resolved.append(part)
        return "/".join(resolved)

    def regular(self, path: str) -> tuple[str, Node]:
        name = self.resolve(path)
        node = self.nodes.get(name)
        if node is None or node.kind != "file":
            _fail("image path is not a regular file: " + path)
        return name, node

    def read(self, path: str) -> bytes:
        name, node = self.regular(path)
        data = self.content.get(name)
        if data is None or _sha(data) != node.sha256:
            _fail("image file content was not captured: " + path)
        return data


def _capture(name: str) -> bool:
    return (name.endswith((".dist-info/RECORD", ".dist-info/METADATA",
                           ".dist-info/direct_url.json", ".dist-info/entry_points.txt",
                           ".py", ".pyc", ".pyo", ".pth", "/pyvenv.cfg", "pyvenv.cfg"))
            or "/bin/" in ("/" + name)
            or name == "entrypoint.sh"
            or name in (REPORT_PATH.lstrip("/"), PROGRAM_PATH.lstrip("/")))


# --------------------------------------------------------------------------
# OCI archive parsing
# --------------------------------------------------------------------------

_INDEX_MEDIA = "application/vnd.oci.image.index.v1+json"
# `docker image save` writes an OCI index whose single manifest blob may be
# either the OCI or the Docker v2 schema, depending on the daemon's store and
# on who built the image. Both name the same content; the config media type
# follows the manifest it belongs to. WuwaTerm-Telegram's build_delivery.py
# accepts the same four values, so a bundle either product seals verifies here.
_MANIFEST_MEDIA_TYPES = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}
_CONFIG_MEDIA_TYPES = {
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
}
# An index descriptor may carry the daemon's creation time and the config
# digest it minted for the image. The config digest is cross-checked against
# the manifest, so it can be accepted; a name annotation stays refused.
_INDEX_ANNOTATIONS = {"org.opencontainers.image.created", "config.digest"}
# Content-addressable layer media types: gzip and plain tar, each in the OCI
# and the Docker v2 spelling.
_LAYER_GZIP = {"application/vnd.oci.image.layer.v1.tar+gzip", "application/vnd.docker.image.rootfs.diff.tar.gzip"}
_LAYER_TAR = {"application/vnd.oci.image.layer.v1.tar", "application/vnd.docker.image.rootfs.diff.tar"}
_NAME_ANNOTATIONS = ("org.opencontainers.image.ref.name", "io.containerd.image.name")


@dataclasses.dataclass
class OciImage:
    archive_sha256: str
    archive_size: int
    index_digest: str
    manifest_digest: str
    config_digest: str
    config: dict[str, Any]
    layers: list[dict[str, Any]]
    platform: dict[str, Any]
    rootfs: RootFS

    def facts(self) -> dict[str, Any]:
        return {"archive_sha256": self.archive_sha256, "archive_size": self.archive_size,
                "index_digest": self.index_digest, "manifest_digest": self.manifest_digest,
                "config_digest": self.config_digest, "layers": [dict(x) for x in self.layers],
                "platform": dict(self.platform)}


def read_oci_archive(path: Path) -> OciImage:
    archive_sha, archive_size = _hash_file(path)
    try:
        with tarfile.open(path, mode="r:") as archive:
            entries: dict[str, tarfile.TarInfo] = {}
            for member in archive:
                name = _member_name(member.name)
                if name in entries:
                    _fail("duplicate OCI archive entry")
                if member.isdir():
                    if name not in ("blobs", "blobs/sha256"):
                        _fail("unexpected OCI archive directory")
                elif not member.isfile():
                    _fail("unsafe OCI archive entry")
                elif name not in ("oci-layout", "index.json", "manifest.json") and not (
                        name.startswith("blobs/sha256/") and _HEX64.fullmatch(name[13:])):
                    _fail("unexpected OCI archive entry")
                entries[name] = member

            def read(name: str, limit: int = _MAX_JSON) -> bytes:
                member = entries.get(name)
                if member is None or not member.isfile() or member.size > limit:
                    _fail("OCI entry missing or oversized: " + name)
                handle = archive.extractfile(member)
                if handle is None:
                    _fail("OCI entry unavailable")
                data = handle.read(limit + 1)
                if len(data) != member.size:
                    _fail("OCI entry truncated")
                return data

            referenced: set[str] = {"oci-layout", "index.json", "blobs", "blobs/sha256"}

            def blob(descriptor: Any, media: set[str], *, data: bool = True) -> tuple[str, int, bytes | None]:
                if type(descriptor) is not dict or set(descriptor) - {"mediaType", "digest", "size", "annotations"}:
                    _fail("invalid OCI descriptor")
                if descriptor.get("mediaType") not in media:
                    _fail("unsupported OCI media type: " + str(descriptor.get("mediaType")))
                digest = _digest(descriptor.get("digest"), "OCI digest")
                size = _int(descriptor.get("size"), "OCI size")
                if "annotations" in descriptor:
                    _fail("annotated OCI blob descriptor")
                name = "blobs/sha256/" + digest[7:]
                member = entries.get(name)
                if member is None or member.size != size:
                    _fail("OCI blob missing or size differs")
                referenced.add(name)
                if not data:
                    return digest, size, None
                raw = read(name)
                if "sha256:" + _sha(raw) != digest:
                    _fail("OCI blob digest differs")
                return digest, size, raw

            if _parse_json(read("oci-layout", 1024)) != {"imageLayoutVersion": "1.0.0"}:
                _fail("unsupported OCI layout")
            index_raw = read("index.json")
            index = _parse_json(index_raw)
            if type(index) is not dict or set(index) - {"schemaVersion", "mediaType", "manifests", "annotations"}:
                _fail("invalid OCI index")
            if index.get("annotations"):
                _fail("annotated OCI index")
            if index.get("schemaVersion") != 2 or index.get("mediaType") != _INDEX_MEDIA \
                    or type(index.get("manifests")) is not list or len(index["manifests"]) != 1:
                _fail("OCI index must reference exactly one image")
            descriptor = index["manifests"][0]
            if type(descriptor) is not dict or set(descriptor) - {"mediaType", "digest", "size", "annotations", "platform"}:
                _fail("invalid OCI index descriptor")
            annotations = descriptor.get("annotations", {})
            if type(annotations) is not dict:
                _fail("invalid OCI annotations")
            for key in _NAME_ANNOTATIONS:
                if key in annotations:
                    _fail("OCI archive carries an image name annotation (" + key + ")")
            if set(annotations) - _INDEX_ANNOTATIONS \
                    or any(type(v) is not str for v in annotations.values()):
                _fail("unexpected OCI index annotation")
            config_annotation = annotations.get("config.digest")
            if config_annotation is not None:
                _digest(config_annotation, "OCI config digest annotation")
            descriptor_media = descriptor.get("mediaType")
            plain = {k: descriptor.get(k) for k in ("mediaType", "digest", "size")}
            manifest_digest, _, manifest_raw = blob(plain, _MANIFEST_MEDIA_TYPES)
            image = _parse_json(manifest_raw or b"")
            if type(image) is not dict or set(image) != {"schemaVersion", "mediaType", "config", "layers"} \
                    or image["schemaVersion"] != 2 or image["mediaType"] not in _MANIFEST_MEDIA_TYPES:
                _fail("invalid OCI manifest, subject or annotations")
            # The index descriptor and the manifest it points at describe one
            # image. A descriptor that names a different schema than the blob
            # it addresses is not that image.
            if image["mediaType"] != descriptor_media:
                _fail("OCI manifest media type differs from index descriptor")
            config_digest, _, config_raw = blob(image["config"], _CONFIG_MEDIA_TYPES)
            if config_annotation is not None and config_annotation != config_digest:
                _fail("OCI config digest annotation differs")
            config = _parse_json(config_raw or b"")
            if type(config) is not dict or type(config.get("rootfs")) is not dict \
                    or config["rootfs"].get("type") != "layers" or type(config["rootfs"].get("diff_ids")) is not list:
                _fail("invalid OCI config")
            platform = {"os": config.get("os"), "architecture": config.get("architecture"),
                        "variant": config.get("variant")}
            if type(platform["os"]) is not str or type(platform["architecture"]) is not str \
                    or platform["variant"] is not None and type(platform["variant"]) is not str:
                _fail("invalid OCI config platform")
            descriptor_platform = descriptor.get("platform")
            if descriptor_platform is not None and (
                    descriptor_platform.get("os") != platform["os"]
                    or descriptor_platform.get("architecture") != platform["architecture"]):
                _fail("OCI index platform differs from config")
            runtime_config = config.get("config") or {}
            if type(runtime_config) is not dict or runtime_config.get("Volumes"):
                _fail("OCI image declares volumes")
            layers_desc = image["layers"]
            diff_ids = config["rootfs"]["diff_ids"]
            if type(layers_desc) is not list or not layers_desc or len(layers_desc) != len(diff_ids):
                _fail("OCI layer count differs from config diff IDs")

            if "manifest.json" in entries:
                referenced.add("manifest.json")
                docker = _parse_json(read("manifest.json"))
                if type(docker) is not list or len(docker) != 1 or type(docker[0]) is not dict \
                        or set(docker[0]) - {"Config", "RepoTags", "Layers"}:
                    _fail("invalid docker archive manifest")
                tags = docker[0].get("RepoTags")
                if tags not in (None, []):
                    _fail("OCI archive carries RepoTags")
                if docker[0].get("Config") != "blobs/sha256/" + config_digest[7:] \
                        or docker[0].get("Layers") != ["blobs/sha256/" + d.get("digest", "")[7:]
                                                       for d in layers_desc if type(d) is dict]:
                    _fail("docker archive manifest differs from the OCI manifest")

            rootfs = RootFS(_capture)
            layers = []
            for number, (layer_desc, diff_id) in enumerate(zip(layers_desc, diff_ids, strict=True)):
                digest, size, _ = blob(layer_desc, _LAYER_GZIP | _LAYER_TAR, data=False)
                _digest(diff_id, "layer diff ID")
                member = entries["blobs/sha256/" + digest[7:]]
                handle = archive.extractfile(member)
                if handle is None:
                    _fail("OCI layer unavailable")
                compressed = _HashingReader(handle, size)
                if layer_desc["mediaType"] in _LAYER_GZIP:
                    inner: Any = gzip.GzipFile(fileobj=io.BufferedReader(compressed, _CHUNK), mode="rb")
                else:
                    inner = io.BufferedReader(compressed, _CHUNK)
                plain_reader = _HashingReader(inner)
                try:
                    rootfs.apply_layer(number, io.BufferedReader(plain_reader, _CHUNK))
                    plain_reader.drain()
                    compressed.drain()
                except (OSError, EOFError, gzip.BadGzipFile) as exc:
                    raise ArtifactError("invalid compressed layer") from exc
                if compressed.size != size or "sha256:" + compressed.digest.hexdigest() != digest:
                    _fail("OCI layer digest differs")
                if "sha256:" + plain_reader.digest.hexdigest() != diff_id:
                    _fail("OCI layer diff ID differs")
                layers.append({"digest": digest, "size": size, "diff_id": diff_id,
                               "media_type": layer_desc["mediaType"]})
            if set(entries) != referenced:
                _fail("unreferenced OCI archive content")
            return OciImage(archive_sha, archive_size, "sha256:" + _sha(index_raw), manifest_digest,
                            config_digest, config, layers, platform, rootfs)
    except ArtifactError:
        raise
    except (OSError, EOFError, tarfile.TarError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ArtifactError("invalid OCI archive") from exc
