"""Speak the Docker Engine API over the daemon's Unix socket.

Acquisition makes exactly three calls: ``GET /info``, one nameless
``POST /images/load?quiet=1`` and ``GET /images/<id>/json``. Nothing here
starts a container, uses BuildKit or shells out to the CLI. Callers inject any
object with the same three methods in tests, so the wire protocol lives only
here; the failure type is the artifact one, so an unavailable or lying daemon
fails the same way a bad bundle does.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import stat
import sys
from typing import Any

# `from scripts import _docker_socket` and a directly run sibling script must
# resolve one `_oci_archive`, so the shared primitives are always imported as
# the top-level module beside this file and never copied under a second name.
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from _oci_archive import ArtifactError, _CHUNK, _digest, _fail  # noqa: E402

SOCKET = "/run/docker.sock"
_MAX_RESPONSE = 8 * 1024 * 1024


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


class DockerClient:
    """The three daemon calls acquisition needs: info, nameless load, inspect."""

    def __init__(self, socket_path: str = SOCKET, timeout: float = 900) -> None:
        self.socket_path, self.timeout = socket_path, timeout

    def _connection(self) -> _UnixHTTPConnection:
        try:
            if not stat.S_ISSOCK(os.stat(self.socket_path).st_mode):
                _fail("Docker endpoint is not a Unix socket")
        except OSError as exc:
            raise ArtifactError("Docker endpoint is unavailable") from exc
        return _UnixHTTPConnection(self.socket_path, self.timeout)

    def _json(self, method: str, path: str, allowed: tuple[int, ...] = (200,)) -> Any:
        connection = self._connection()
        try:
            connection.request(method, path)
            response = connection.getresponse()
            raw = response.read(_MAX_RESPONSE + 1)
            if response.status not in allowed or len(raw) > _MAX_RESPONSE:
                _fail("Docker request failed: " + method + " " + path.split("?")[0])
            return None if response.status == 404 else json.loads(raw)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise ArtifactError("Docker request failed") from exc
        finally:
            connection.close()

    def info(self) -> dict[str, Any]:
        value = self._json("GET", "/info")
        if type(value) is not dict:
            _fail("invalid Docker info")
        return value

    def inspect_image(self, image_id: str) -> dict[str, Any] | None:
        _digest(image_id, "image ID")
        value = self._json("GET", "/images/" + image_id + "/json", (200, 404))
        if value is not None and type(value) is not dict:
            _fail("invalid image inspect")
        return value

    def load(self, archive: Path, expected_sha256: str, expected_size: int) -> None:
        connection = self._connection()
        fd = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            if os.fstat(fd).st_size != expected_size:
                _fail("sealed archive size changed")
            digest = hashlib.sha256()
            connection.putrequest("POST", "/images/load?quiet=1")
            connection.putheader("Content-Type", "application/x-tar")
            connection.putheader("Content-Length", str(expected_size))
            connection.endheaders()
            sent = 0
            while chunk := os.read(fd, _CHUNK):
                digest.update(chunk)
                sent += len(chunk)
                connection.send(chunk)
            response = connection.getresponse()
            raw = response.read(_MAX_RESPONSE + 1)
            if sent != expected_size or digest.hexdigest() != expected_sha256:
                _fail("sealed archive bytes changed while loading")
            if response.status != 200 or len(raw) > _MAX_RESPONSE:
                _fail("Docker image load failed")
            for line in raw.decode("utf-8", "replace").splitlines():
                if line.strip():
                    message = json.loads(line)
                    if type(message) is dict and (message.get("error") or message.get("errorDetail")):
                        _fail("Docker image load reported an error")
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise ArtifactError("Docker image load failed") from exc
        finally:
            os.close(fd)
            connection.close()
