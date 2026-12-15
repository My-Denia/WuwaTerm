"""Serve the pinned Core HTTP API with companion knowledge.db and a fake LLM for Web WB contract tests.

Starts Core's real FastAPI application on a loopback port using:
- a real synthetic terms.db + revision-matched companion knowledge.db (with contexts & relations),
- an in-process fake OpenAI-compatible httpx.MockTransport (zero live LLM calls, zero cost),
- a real DeviceStore token with meta + translate scopes.

Writes one JSON handshake line to the inherited control pipe (fd 3) once
listening; the caller reads it there because the payload carries the device
token and stdout/stderr are captured as logs:
    {"base_url": "http://127.0.0.1:PORT/", "token": "wtd1...", "knowledge_db_path": "...", "knowledge_revision": "...", "terms_db_revision": "..."}

Tests can unlink ``knowledge_db_path`` mid-run to exercise real post-cache KB degradation
(503 ``knowledge_unavailable``) against Core's live KnowledgeRuntime.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path

import httpx

BODY_BYTES = 65_536
# The handshake carries the device token, so it goes to the private pipe the
# caller passes as fd 3, never to stdout or stderr, which CI captures as logs.
HANDSHAKE_FD = 3


def write_handshake(payload: dict[str, object]) -> None:
    """Write the one-line handshake to the inherited control pipe."""
    data = (json.dumps(payload) + "\n").encode("utf-8")
    while data:
        data = data[os.write(HANDSHAKE_FD, data):]


def load_checkout_package(name: str, source_root: Path) -> None:
    spec = importlib.machinery.PathFinder.find_spec(name, [str(source_root)])
    if spec is None or spec.loader is None:
        raise RuntimeError(f"{source_root} does not contain the {name} package")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)


def verify_provenance(root: Path, names: tuple[str, ...]) -> None:
    for name in names:
        origin = Path(getattr(sys.modules.get(name), "__file__", "") or "").resolve()
        if not origin.is_relative_to(root):
            raise RuntimeError(f"{name} was imported from {origin or 'nowhere'}, not from {root}")


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: core-knowledge-server.py <backend-root>", file=sys.stderr)
        return 2
    root = Path(sys.argv[1]).resolve()
    if not (root / "src" / "wuwaterm_api").is_dir():
        print(f"{root} is not a WuwaTerm Core checkout", file=sys.stderr)
        return 2
    sys.path.insert(0, str(root))
    sys.path.insert(0, str(root / "src"))
    load_checkout_package("wuwaterm", root / "src")
    load_checkout_package("wuwaterm_api", root / "src")
    verify_provenance(root, ("wuwaterm", "wuwaterm_api"))

    # Configure fake LLM env vars so Core advertises LLM availability without any real network call.
    os.environ["WUWATERM_OPENAI_BASE_URL"] = "http://127.0.0.1:4000/v1"
    os.environ["WUWATERM_OPENAI_API_KEY"] = "synthetic-contract-key"
    os.environ["WUWATERM_OPENAI_MODEL"] = "synthetic-contract-model"

    from tests.test_api import build_settings, issue_device
    from wuwaterm.data_source import SourceProvenance
    from wuwaterm.db import connect, initialize, insert_records
    from wuwaterm.knowledge_builder import (
        AliasSpec,
        ContextSpec,
        EntitySpec,
        RelationSpec,
        create_knowledge_database,
    )
    from wuwaterm.knowledge_db import compute_terms_db_revision
    from wuwaterm.knowledge_runtime import KnowledgeRuntime
    from wuwaterm.models import TermRecord
    from wuwaterm.sentence import SentenceTranslator
    from wuwaterm_api.app import create_app
    from wuwaterm_api.auth import SCOPE_META, SCOPE_TRANSLATE, DeviceStore

    workdir = Path(tempfile.mkdtemp(prefix="wuwaterm-core-knowledge-"))
    terms_db = workdir / "terms.db"
    kb_db = workdir / "knowledge.db"

    records = [
        TermRecord("resonator", "fixture", "101", "Role_101", "今汐", "Jinhsi"),
        TermRecord("echo", "fixture", "102", "Echo_102", "声骸", "Echo"),
        TermRecord("location", "fixture", "103", "Area_103", "黑海岸", "Black Shores"),
    ]
    with closing(connect(terms_db)) as conn:
        initialize(conn)
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (
                ("schema_version", "2"),
                ("source_profile", "arikatsu"),
                ("source_commit", "commit-wb-live"),
                ("source_game_version", "3.7.0"),
                ("source_resource_version", "3.7.8"),
                ("source_changelist", "8975829"),
            ),
        )
        insert_records(conn, records)
        conn.commit()
    terms_rev = compute_terms_db_revision(terms_db)

    provenance = SourceProvenance(
        profile="arikatsu",
        repo_url="https://example.invalid/wutheringdata",
        commit="commit-wb-live",
        game_version="3.7.0",
        resource_version="3.7.8",
        changelist="8975829",
    )
    entities = [
        EntitySpec(
            "faction:midnight_rangers",
            "faction",
            "BinData/faction.json",
            "2",
            "夜归",
            "Midnight Rangers",
            "official_authoritative",
            "Huanglong military defense corps.",
        ),
        EntitySpec(
            "element:glacio",
            "element",
            "BinData/element.json",
            "1",
            "冷凝",
            "Glacio",
            "official_authoritative",
            "Ice-aligned Resonator damage attribute.",
        ),
        EntitySpec(
            "region:huanglong",
            "region",
            "BinData/region.json",
            "10",
            "瑝珑",
            "Huanglong",
            "official_authoritative",
            "Eastern civilization of Solaris-3.",
        ),
    ]
    aliases = [
        AliasSpec("faction:midnight_rangers", "夜归军", "zh", "short_alias", "official_derived"),
    ]
    contexts = [
        ContextSpec(
            "faction:midnight_rangers",
            "lore",
            "BinData/faction.json",
            "Faction_2_Desc",
            "驻守瑝珑边境的军队。",
            "Military defense corps stationed at the Huanglong border.",
        ),
    ]
    relations = [
        RelationSpec(
            "faction:midnight_rangers",
            "located_in",
            "region:huanglong",
            "BinData/faction.json",
            "Faction_2_Region",
        ),
    ]
    create_knowledge_database(
        kb_db,
        entities=entities,
        aliases=aliases,
        contexts=contexts,
        relations=relations,
        terms_db_revision=terms_rev,
        source_provenance=provenance,
    )

    def fake_llm_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        user_msg = payload["messages"][-1]["content"]
        # Echo back the user text preserving any lock placeholder tokens cleanly.
        return httpx.Response(200, json={"choices": [{"message": {"content": user_msg}}]})

    settings = build_settings(
        workdir,
        terms_db,
        knowledge_db_path=kb_db,
        max_body_bytes=BODY_BYTES,
    )
    store = DeviceStore(settings.device_db_path)
    store.initialize()
    kb_runtime = KnowledgeRuntime(kb_db)
    translator = SentenceTranslator(
        terms_db,
        en_zh_protocol=True,
        llm_transport=httpx.MockTransport(fake_llm_handler),
        knowledge_runtime=kb_runtime,
    )
    app = create_app(
        settings,
        device_store=store,
        translator=translator,
        knowledge_runtime=kb_runtime,
    )
    _device, token = issue_device(
        store,
        "web knowledge contract",
        [SCOPE_META, SCOPE_TRANSLATE],
    )

    import uvicorn

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            log_level="warning",
            access_log=False,
            lifespan="on",
        )
    )
    thread = threading.Thread(target=server.run, name="core-knowledge", daemon=True)
    thread.start()
    deadline = time.monotonic() + 60
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            print("the Core knowledge server did not start", file=sys.stderr)
            return 1
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    kb_status = app.state.knowledge_runtime.status(app.state.term_service)
    write_handshake(
        {
            "base_url": f"http://127.0.0.1:{port}/",
            "token": token,
            "knowledge_db_path": str(kb_db),
            "knowledge_revision": kb_status.knowledge_revision,
            "terms_db_revision": terms_rev,
        }
    )

    def stop(*_unused):
        server.should_exit = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        thread.join()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
