"""Separate Python interpreters should perform only one cacheable fill."""

import asyncio
import multiprocessing
import os
import sys
import uuid

import pytest

from wuwaterm.prompt_references import PromptReferencesSnapshot
from wuwaterm.translation_cache import TranslationCache
from wuwaterm.worker_flight import worker_fill


def _worker(ready, result):
    async def request():
        cache = TranslationCache()
        ready.wait(timeout=20)
        async with worker_fill(cache, "same-key"):
            if cache.get("same-key") is None:
                await asyncio.sleep(0.5)
                cache.put(
                    "same-key",
                    text=str(os.getpid()),
                    to_chinese=False,
                    prompt_references=PromptReferencesSnapshot(),
                )
            entry = cache.get("same-key")
            assert (
                entry is not None
                and entry.prompt_references == PromptReferencesSnapshot()
            )
            result.put(entry.text)

    asyncio.run(request())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux abstract sockets")
def test_shared_fill_across_workers(monkeypatch):
    monkeypatch.setenv("WUWATERM_WORKER_GROUP", uuid.uuid4().hex)
    ctx = multiprocessing.get_context("spawn")
    ready, result = ctx.Barrier(3), ctx.Queue()
    workers = [ctx.Process(target=_worker, args=(ready, result)) for _ in range(3)]
    try:
        for worker in workers:
            worker.start()
        assert len({result.get(timeout=30) for _ in workers}) == 1
        for worker in workers:
            worker.join(timeout=10)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()
        result.close()
