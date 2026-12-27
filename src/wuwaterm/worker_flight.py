"""Transient exact-fill rendezvous for Linux workers in one trust domain."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import socket
import struct
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import TYPE_CHECKING

from .prompt_references import (
    PromptReferenceCall,
    PromptReferenceItem,
    PromptReferencesSnapshot,
)

if TYPE_CHECKING:
    from .translation_cache import TranslationCache, TranslationCacheEntry

_LIMIT = 2**20


def _local(peer: socket.socket) -> bool:
    creds = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    return struct.unpack("iII", creds)[1] == os.geteuid()


def _import(cache: TranslationCache, key: str, data: bytes) -> bool:
    row = json.loads(data)
    refs = row["prompt_references"]
    if refs is not None:
        refs = PromptReferencesSnapshot(
            calls=tuple(PromptReferenceCall(**c) for c in refs["calls"]),
            items=tuple(
                PromptReferenceItem(**{**i, "call_indexes": tuple(i["call_indexes"])})
                for i in refs["items"]
            ),
            knowledge_revisions=tuple(refs["knowledge_revisions"]),
            truncated=refs["truncated"],
        )
    return cache.put(
        key,
        text=row["text"],
        translated_segments=tuple(row["translated_segments"]),
        to_chinese=row["to_chinese"],
        dictionary_miss=row["dictionary_miss"],
        protected_used=row["protected_used"],
        prompt_references=refs,
    )


async def _receive(address: bytes) -> bytes:
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_UNIX) as peer:
        peer.setblocking(False)
        await loop.sock_connect(peer, address)
        if not _local(peer):
            raise PermissionError
        data = bytearray()
        while len(data) <= _LIMIT:
            chunk = await loop.sock_recv(peer, 65536)
            if not chunk:
                return bytes(data)
            data.extend(chunk)
        return b""


async def _publish(listener: socket.socket, entry: TranslationCacheEntry) -> None:
    payload = b""
    for _ in range(64):
        try:
            peer, _ = listener.accept()
        except BlockingIOError:
            break
        with peer:
            peer.setblocking(False)
            try:
                if not _local(peer):
                    continue
                if not payload:
                    payload = json.dumps(asdict(entry), ensure_ascii=False).encode()
                    if len(payload) > _LIMIT:
                        return
                await asyncio.get_running_loop().sock_sendall(peer, payload)
            except OSError:
                continue


@asynccontextmanager
async def worker_fill(cache: TranslationCache, key: str) -> AsyncIterator[None]:
    group = os.getenv("WUWATERM_WORKER_GROUP", "").strip()
    if not group or sys.platform != "linux" or cache.peek_fill(key) is not None:
        yield
        return
    address = (
        b"\0wuwaterm-"
        + hashlib.sha256(f"{os.geteuid()}:{group}:{key}".encode()).hexdigest().encode()
    )
    for _ in range(3):
        try:
            listener = socket.socket(socket.AF_UNIX)
        except OSError:
            break
        with listener:
            listener.setblocking(False)
            try:
                listener.bind(address)
                listener.listen(64)
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:
                    break
                try:
                    data = await asyncio.wait_for(_receive(address), 180)
                    if data and _import(cache, key, data):
                        break
                except (ConnectionError, FileNotFoundError):
                    pass
                except (OSError, ValueError, TypeError, KeyError):
                    break
                await asyncio.sleep(0.01)
                continue
            yield
            entry = cache.peek_fill(key)
            if entry is not None:
                try:
                    await asyncio.wait_for(_publish(listener, entry), 1)
                except (OSError, TimeoutError):
                    pass
            return
    yield
