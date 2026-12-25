"""Record and replay every model request Core sends for a long document.

Two groups share this module:

* ``web/tests/contracts/document-translation-baseline.test.mjs`` drives the
  real workbench controller and same-origin proxy against a Core served here
  (``python tests/_document_baseline.py <backend-root>``, handshake on fd 3);
* ``tests/test_document_translation_baseline.py`` drives Core's own long-text
  path (``allow_long_text``, JSON and SSE) by importing it.

Each scenario gets a fresh Core application with a cold cache. The upstream
model is a loopback fake that answers by call index: from the frozen responses
when replaying, or derived from the request's source text when recording.
Nothing here reaches the network or a model.

See ``tests/fixtures/document-translation-baseline/README.md``.
"""

from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import math
import os
import re
import secrets
import shutil
import signal
import sys
import tempfile
import threading
import time
from collections import Counter
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

FIXTURES = (
    Path(__file__).resolve().parent / "fixtures" / "document-translation-baseline"
)
# The Core default (4096) is below one legacy segment (4500), so a default
# deployment never splits a long JSON request; the legacy group needs splits.
LONG_TEXT_INPUT_LIMIT = 16_384
MAX_BODY_BYTES = 262_144
RATE_CEILING = 100_000
# Lines longer than this that repeat between calls are stored once.
BLOCK_MIN = 80
# Text longer than this that is verbatim input is stored as offsets, with the
# first characters repeated so a diff stays readable.
SLICE_MIN = 40
HEAD_CHARS = 24

EN_FILLER = (
    "harbor",
    "tide",
    "lamp",
    "slowly",
    "watch",
    "carried",
    "quiet",
    "north",
    "copper",
    "ledger",
    "rain",
    "voice",
    "ferry",
    "stone",
    "kept",
    "evening",
    "signal",
    "rope",
    "answered",
    "window",
)
# None of these completes a dictionary surface with a neighbour.
ZH_FILLER = "港潮灯缓守携静北铜账雨渡石留夕号绳应窗风"
PUNCT_TO_EN = {
    "。": ".",
    "！": "!",
    "？": "?",
    "，": ",",
    "、": ",",
    "；": ";",
    "：": ":",
    "）": ")",
    "」": "”",
    "』": "”",
    "》": '"',
}
OPENERS_TO_EN = {"（": "(", "「": "“", "『": "“", "《": '"'}
PUNCT_TO_ZH = {
    ".": "。",
    "!": "！",
    "?": "？",
    ",": "，",
    ";": "；",
    ":": "：",
    "(": "（",
    ")": "）",
    "“": "「",
    "”": "」",
}
HEADING = re.compile(r"^( {0,3}#{1,6} +)(.*)$")


def load_lexicon() -> dict[str, Any]:
    return json.loads((FIXTURES / "lexicon.json").read_text(encoding="utf-8"))


def load_text(spec: Any) -> str:
    """A scenario's text: literal, listed paragraphs or a file under texts/."""
    if isinstance(spec, str):
        return spec
    if "paragraphs" in spec:
        text = "\n\n".join(spec["paragraphs"])
    else:
        path = FIXTURES / "texts" / spec["file"]
        text = path.read_text(encoding="utf-8").removesuffix("\n")
    return "\n\n".join(text.split("\n\n")[spec.get("from", 0) : spec.get("head")])


def scrubbed_names(environ: Any) -> list[str]:
    """Inherited settings that would change what Core sends or where."""
    proxies = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
    return [
        name
        for name in environ
        if name.startswith(("WUWATERM_", "OPENAI_")) or name.lower() in proxies
    ]


class FakeTranslator:
    """A deterministic stand-in translation that keeps lines, names and digits."""

    def __init__(self, lexicon: dict[str, Any]) -> None:
        self.zh_en = {zh: en for _category, zh, en in lexicon["dictionary"]}
        self.zh_en.update(dict(lexicon["story"]))

    def translate(
        self, text: str, to_chinese: bool, overrides: dict[str, str] | None = None
    ) -> str:
        vocab = (
            {en: zh for zh, en in self.zh_en.items()} if to_chinese else dict(self.zh_en)
        )
        vocab.update(overrides or {})
        names = "|".join(map(re.escape, sorted(vocab, key=len, reverse=True)))
        if to_chinese:
            names = rf"(?<![A-Za-z])(?:{names})(?![A-Za-z])"
        token = re.compile(
            rf"__WUWA_TERM_[A-Za-z0-9_]+__|(?:{names})|<[^<>]*>|\{{[^{{}}]*\}}|\d+|[A-Za-z][A-Za-z'’-]*|\s+|."
        )
        line_of = self._chinese_line if to_chinese else self._english_line
        lines = []
        for line in text.split("\n"):
            heading = HEADING.match(line)
            prefix, body = heading.groups() if heading else ("", line)
            lines.append(prefix + line_of(token.findall(body), vocab))
        return "\n".join(lines)

    @staticmethod
    def _filler(seed: str, pool: Any) -> Any:
        return pool[int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16) % len(pool)]

    def _chinese_line(self, tokens: list[str], vocab: dict[str, str]) -> str:
        out = []
        for position, item in enumerate(tokens):
            if item.startswith("__WUWA_TERM_"):
                out.append(item)
            elif item in vocab:
                out.append(vocab[item])
            elif item.isspace():
                continue
            elif item[0].isascii() and item[0].isalpha():
                out.extend(
                    self._filler(f"{item}:{position}:{half}", ZH_FILLER)
                    for half in range(2)
                )
            else:
                out.append(PUNCT_TO_ZH.get(item, item))
        return "".join(out)

    def _english_line(self, tokens: list[str], vocab: dict[str, str]) -> str:
        out = ""
        capital, glued = True, False
        run = ""

        def add(word: str, *, attach: bool = False, opener: bool = False) -> None:
            nonlocal out, glued
            if out and not attach and not glued:
                out += " "
            out += word
            glued = opener

        def flush() -> None:
            nonlocal run, capital
            for index in range(math.ceil(len(run) / 3)):
                word = self._filler(f"{run}:{index}", EN_FILLER)
                add(word.capitalize() if capital else word)
                capital = False
            run = ""

        for item in tokens:
            if item not in vocab and len(item) == 1 and "一" <= item <= "鿿":
                run += item
                continue
            flush()
            if item.startswith("__WUWA_TERM_"):
                add(item)
                capital = False
            elif item in vocab:
                add(vocab[item])
                capital = False
            elif item.isspace():
                continue
            elif item in OPENERS_TO_EN:
                add(OPENERS_TO_EN[item], opener=True)
            elif item in PUNCT_TO_EN:
                add(PUNCT_TO_EN[item], attach=True)
                capital = capital or item in "。！？："
            elif item.startswith("</"):
                add(item, attach=True)
            elif item.startswith("<"):
                add(item, opener=True)
            elif item.isalnum() or item.startswith("{"):
                add(item)
                capital = False
            else:
                add(item, attach=True)
        flush()
        return out


def apply_defect(text: str, kind: str) -> str:
    if kind == "drop_placeholder":
        return re.sub(r"\{\w+\}", "", text, count=1)
    if kind == "join_paragraphs" and "\n\n" in text:
        return text.replace("\n\n", "", 1)
    if kind == "drop_close_tag":
        return re.sub(r"</[^<>]+>", "", text, count=1)
    raise ValueError(f"defect {kind!r} does not apply")


class Upstream:
    """The fake model: one answer per call index, and a log of every request."""

    def __init__(self, translator: FakeTranslator) -> None:
        self.translator = translator
        self.lock = threading.Lock()
        self.begin()

    def begin(
        self,
        *,
        responses: list[str] | None = None,
        defects: list[dict[str, str]] | None = None,
        overrides: list[dict[str, Any]] | None = None,
    ) -> None:
        with self.lock:
            self.responses = responses
            self.defects = [dict(item) for item in defects or ()]
            self.overrides = list(overrides or ())
            self.calls: list[dict[str, Any]] = []
            self.sent: list[str] = []

    def answer(self, payload: dict[str, Any]) -> str | None:
        with self.lock:
            index = len(self.calls)
            self.calls.append(payload)
            if self.responses is not None:
                content = self.responses[index] if index < len(self.responses) else None
            else:
                content = self._generate(payload["messages"])
            if content is not None:
                self.sent.append(content)
            return content

    def _generate(self, messages: list[dict[str, str]]) -> str:
        system, user = messages[0]["content"], messages[-1]["content"]
        han = sum("一" <= char <= "鿿" for char in user)
        latin = sum(char.isascii() and char.isalpha() for char in user)
        to_chinese = latin > han
        is_repair = "\nDraft: " in system
        # Translate per paragraph so whole-document batch requests apply
        # per-segment overrides and inline defects only to the paragraph
        # carrying the marker, while join_paragraphs still spans paragraphs.
        translated_paragraphs: list[str] = []
        for para in user.split("\n\n"):
            overrides: dict[str, str] = {}
            for item in self.overrides:
                if item["match"] in para:
                    overrides.update(item["vocab"])
            piece = self.translator.translate(para, to_chinese, overrides)
            if not is_repair:
                for defect in self.defects:
                    if (
                        defect["kind"] != "join_paragraphs"
                        and not defect.get("used")
                        and defect["match"] in para
                    ):
                        piece = apply_defect(piece, defect["kind"])
                        defect["used"] = "yes"
            translated_paragraphs.append(piece)
        content = "\n\n".join(translated_paragraphs)
        if not is_repair:
            for defect in self.defects:
                if (
                    defect["kind"] == "join_paragraphs"
                    and not defect.get("used")
                    and defect["match"] in user
                ):
                    content = apply_defect(content, defect["kind"])
                    defect["used"] = "yes"
        return content


def format_record(
    calls: list[dict[str, Any]], responses: list[str], inputs: dict[str, str]
) -> dict[str, Any]:
    """Requests and answers as diffable lines, without dropping a byte."""

    def locate(line: str) -> dict[str, Any] | None:
        if len(line) <= SLICE_MIN:
            return None
        for name in sorted(inputs):
            start = inputs[name].find(line)
            if start >= 0:
                return {"$in": name, "at": [start, start + len(line)]}
        return None

    texts = [message["content"] for call in calls for message in call["messages"]]
    texts += responses
    counts = Counter(
        line for text in texts for line in text.split("\n") if len(line) > BLOCK_MIN
    )
    blocks: dict[str, str] = {}

    def encode(text: str) -> list[Any]:
        # A whole message that is verbatim input text is one reference.
        whole = locate(text)
        if whole is not None:
            return [{**whole, "head": text[:HEAD_CHARS]}]
        encoded: list[Any] = []
        for line in text.split("\n"):
            reference = locate(line)
            if reference is not None:
                encoded.append(reference)
            elif counts[line] > 1 or line.startswith("§"):
                key = "§" + hashlib.sha256(line.encode("utf-8")).hexdigest()[:10]
                blocks[key] = line
                encoded.append(key)
            else:
                encoded.append(line)
        return encoded

    formatted = [
        {
            "params": {key: value for key, value in call.items() if key != "messages"},
            "messages": [
                {**message, "content": encode(message["content"])}
                for message in call["messages"]
            ],
        }
        for call in calls
    ]
    answers = [encode(text) for text in responses]
    return {"blocks": blocks, "calls": formatted, "responses": answers}


def decode_lines(record: dict[str, Any], lines: list[Any], inputs: dict[str, str]) -> str:
    """The exact text one encoded content or response stands for."""
    decoded = []
    for line in lines:
        if isinstance(line, dict):
            start, end = line["at"]
            decoded.append(inputs[line["$in"]][start:end])
        elif line.startswith("§"):
            decoded.append(record["blocks"][line])
        else:
            decoded.append(line)
    return "\n".join(decoded)


def build_databases(workdir: Path, lexicon: dict[str, Any]) -> tuple[Path, Path]:
    """A synthetic dictionary and its revision-matched knowledge database."""
    from wuwaterm.data_source import SourceProvenance
    from wuwaterm.db import connect, initialize, insert_records
    from wuwaterm.knowledge_builder import (
        ContextSpec,
        EntitySpec,
        create_knowledge_database,
    )
    from wuwaterm.knowledge_db import compute_terms_db_revision
    from wuwaterm.models import TermRecord

    terms_db = workdir / "terms.db"
    knowledge_db = workdir / "knowledge.db"
    with closing(connect(terms_db)) as conn:
        initialize(conn)
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (
                ("schema_version", "2"),
                ("source_profile", "arikatsu"),
                ("source_commit", "synthetic-baseline"),
                ("source_game_version", "3.7.0"),
                ("source_resource_version", "3.7.0"),
                ("source_changelist", "1"),
            ),
        )
        insert_records(
            conn,
            [
                TermRecord(category, "fixture", str(number), f"Key_{number}", zh, en)
                for number, (category, zh, en) in enumerate(lexicon["dictionary"], 1)
            ],
        )
        conn.commit()
    create_knowledge_database(
        knowledge_db,
        entities=[
            EntitySpec(
                item["id"],
                item["type"],
                "fixture.json",
                item["id"],
                item["zh"],
                item["en"],
                "official_authoritative",
                item["summary"],
            )
            for item in lexicon["knowledge"]
        ],
        aliases=[],
        contexts=[
            ContextSpec(
                item["id"],
                "lore",
                "fixture.json",
                item["id"],
                item["context_zh"],
                item["context_en"],
            )
            for item in lexicon["knowledge"]
        ],
        relations=[],
        terms_db_revision=compute_terms_db_revision(terms_db),
        source_provenance=SourceProvenance(
            profile="arikatsu",
            repo_url="https://example.invalid/wutheringdata",
            commit="synthetic-baseline",
            game_version="3.7.0",
            resource_version="3.7.0",
            changelist="1",
        ),
    )
    return terms_db, knowledge_db


class CoreServer:
    """One real Core application on a loopback port."""

    def __init__(self, workdir: Path, terms_db: Path, knowledge_db: Path) -> None:
        import uvicorn

        from wuwaterm_api.app import create_app
        from wuwaterm_api.auth import (
            SCOPE_META,
            SCOPE_TRANSLATE,
            TOKEN_SCHEME,
            DeviceStore,
        )
        from wuwaterm_api.settings import ApiSettings

        settings = ApiSettings(
            db_path=terms_db,
            device_db_path=workdir / f"devices-{secrets.token_hex(4)}.db",
            knowledge_db_path=knowledge_db,
            llm_calls_per_minute=RATE_CEILING,
            rate_limit_per_minute=RATE_CEILING,
            max_body_bytes=MAX_BODY_BYTES,
            long_text_input_limit=LONG_TEXT_INPUT_LIMIT,
        )
        store = DeviceStore(settings.device_db_path)
        store.initialize()
        material = secrets.token_urlsafe(32)
        device = store.issue(
            "document baseline", [SCOPE_META, SCOPE_TRANSLATE], secret=material
        )
        self.token = f"{TOKEN_SCHEME}.{device.device_id}.{material}"
        self.server = uvicorn.Server(
            uvicorn.Config(
                create_app(settings, device_store=store),
                host="127.0.0.1",
                port=0,
                log_level="warning",
                access_log=False,
                lifespan="on",
            )
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 60
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("the baseline Core server did not start")
            time.sleep(0.01)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    def close(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=30)


class BaselineStack:
    """The synthetic databases, the fake model and the current Core server."""

    def __init__(self) -> None:
        self.workdir = Path(tempfile.mkdtemp(prefix="wuwaterm-document-baseline-"))
        lexicon = load_lexicon()
        self.terms_db, self.knowledge_db = build_databases(self.workdir, lexicon)
        self.upstream = Upstream(FakeTranslator(lexicon))
        self.core: CoreServer | None = None
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def environment(self) -> dict[str, str]:
        return {
            "WUWATERM_OPENAI_BASE_URL": f"{self.url}/v1",
            "WUWATERM_OPENAI_API_KEY": "synthetic-baseline-key",
            "WUWATERM_OPENAI_MODEL": "synthetic-baseline-model",
        }

    def start(self, **scenario: Any) -> CoreServer:
        """A cold Core for one scenario; call with the environment applied."""
        self.stop()
        self.upstream.begin(**scenario)
        self.core = CoreServer(self.workdir, self.terms_db, self.knowledge_db)
        return self.core

    def record(self, inputs: dict[str, str]) -> dict[str, Any]:
        self.stop()
        return format_record(self.upstream.calls, self.upstream.sent, inputs)

    def stop(self) -> None:
        if self.core is not None:
            self.core.close()
            self.core = None

    def close(self) -> None:
        self.stop()
        self.http.shutdown()
        self.http.server_close()
        shutil.rmtree(self.workdir, ignore_errors=True)


def _completion(content: str, stream: bool) -> tuple[str, bytes]:
    if not stream:
        body = {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
        return "application/json", json.dumps(body).encode("utf-8")
    events = [
        {"choices": [{"delta": {"content": content}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    ]
    text = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return "text/event-stream", (text + "data: [DONE]\n\n").encode("utf-8")


def _handler(stack: BaselineStack) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _reply(self, status: int, content_type: str, data: bytes) -> None:
            self.send_response(status)
            self.send_header("content-type", content_type)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _json(self, status: int, body: Any) -> None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self._reply(status, "application/json", data)

        def do_POST(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            try:
                if self.path == "/v1/chat/completions":
                    content = stack.upstream.answer(body)
                    if content is None:
                        self._json(500, {"error": "no response for this call"})
                    else:
                        self._reply(200, *_completion(content, bool(body.get("stream"))))
                elif self.path == "/__control/start":
                    core = stack.start(**body)
                    self._json(200, {"base_url": core.base_url, "token": core.token})
                elif self.path == "/__control/record":
                    self._json(200, stack.record(body["inputs"]))
                else:
                    self._json(404, {"error": "unknown path"})
            except Exception as error:  # surfaced to the driving test
                self._json(500, {"error": f"{type(error).__name__}: {error}"})

    return Handler


def _load_checkout_package(name: str, source_root: Path) -> None:
    spec = importlib.machinery.PathFinder.find_spec(name, [str(source_root)])
    if spec is None or spec.loader is None:
        raise RuntimeError(f"{source_root} does not contain the {name} package")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: _document_baseline.py <backend-root>", file=sys.stderr)
        return 2
    source_root = Path(sys.argv[1]).resolve() / "src"
    sys.path.insert(0, str(source_root))
    for name in ("wuwaterm", "wuwaterm_api"):
        _load_checkout_package(name, source_root)
    for name in scrubbed_names(os.environ):
        del os.environ[name]
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    stack = BaselineStack()
    try:
        os.environ.update(stack.environment())
        data = (json.dumps({"control_url": stack.url}) + "\n").encode("utf-8")
        while data:
            data = data[os.write(3, data) :]
        stopped.wait()
    finally:
        stack.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
