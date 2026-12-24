from __future__ import annotations

import asyncio
import atexit
import contextlib
import inspect
import json
import logging
import os
import shutil
import tempfile
from functools import wraps
from pathlib import Path
from typing import Any, Iterable, Iterator

import httpx
import pytest

from wuwaterm.builder import iter_records
from wuwaterm.constants import get_source_profile
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import connect, create_database, initialize, insert_records
from wuwaterm.knowledge_builder import (
    AliasSpec,
    EntitySpec,
    RelationSpec,
    create_knowledge_database,
)
from wuwaterm.knowledge_db import compute_terms_db_revision
from wuwaterm_api import auth as auth_module
from wuwaterm_api.settings import ApiSettings


# What production ships for the credential KDF, read before this session lowers
# it. Every test that issues or presents a device would otherwise pay the
# production work factor, which is deliberately tens of milliseconds per
# derivation (~22 ms measured, and the floor of every authenticated `/v1`
# route); the suite needs the salted-hash SHAPE, not the grinding cost. The
# strength itself stays asserted in tests/test_api.py against this constant, so
# lowering it here cannot silently lower what production does.
PRODUCTION_SCRYPT_N = auth_module.SCRYPT_N
TEST_SCRYPT_N = 1 << 10


@pytest.fixture(scope="session", autouse=True)
def _cheap_credential_derivation() -> Iterator[None]:
    """Derive verifiers with a cheap work factor for the whole session.

    Session scope and not `monkeypatch`: the parameter is constant for the run,
    and re-patching a module global in front of three thousand tests would add
    fixture work to buy nothing. The module reads `SCRYPT_N` at call time, so
    replacing the attribute is enough.
    """
    previous = auth_module.SCRYPT_N
    auth_module.SCRYPT_N = TEST_SCRYPT_N
    try:
        yield
    finally:
        auth_module.SCRYPT_N = previous


# The modules that drive the deployment and release shell tooling as a
# subprocess: `deploy/vps-update.sh`, `deploy/release-layout.sh`,
# `deploy/backup-retention.sh`, `deploy/setup.sh`, `scripts/full_update.py` and
# the scripts they call, behind the fake daemon in `tests/_deploy_harness.py`.
# Each test in them pays a real interpreter and shell start plus a script run,
# which made them the slow tail of a serial suite. They are marked by MODULE
# here rather than by a decorator in each file: the subject is the module's, and
# a new test in one of them is the same claim without anyone remembering to
# repeat it.
DEPLOY_SUBPROCESS_MODULES = frozenset(
    {
        "test_backup_retention",
        "test_deploy_scripts",
        "test_deployment_admission",
        "test_full_deploy_finalization",
        "test_full_deploy_object_state",
        "test_full_deploy_recovery",
        "test_full_deploy_shared_pointer",
        "test_full_update",
        "test_release_layout",
        "test_release_recovery",
        "test_release_workflow",
        "test_runtime_only_deploy",
        "test_setup_script",
    }
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if item.path.stem in DEPLOY_SUBPROCESS_MODULES:
            item.add_marker(pytest.mark.deploy_subprocess)


def _fd9_is_open() -> bool:
    try:
        os.fstat(9)
    except OSError:
        return False
    return True


def _park_fd9() -> int | None:
    """Close descriptor 9 for a marked call, returning what restores it.

    The mutating artifact entry points refuse to run while file descriptor 9 is
    open: that number is the deployment lock in ``scripts/build-delivery.sh``,
    and a tool that inherits it can wait forever behind a deploy it does not
    own. Tests that exercise those entry points therefore have to run in the
    state the build script establishes with ``exec 9>&-``, which is what the
    ``closed_fd9`` marker asks for.

    The parking belongs to the call phase, not to a fixture. pytest suspends,
    resumes and reads back its fd capture at the setup, call and teardown
    boundaries, so a fixture would hold the number closed across a capture
    resume. On a machine that inherits no descriptor 9 - the ordinary local
    case, and the one ``scripts/validate.py`` produces with ``close_fds`` -
    pytest's own capture temporary file is allocated on that very number, and
    closing it makes the next capture restore raise EBADF for every test in the
    session. Around the call the number is free exactly where the entry points
    run, and it is handed back before pytest touches the file again.
    """
    if not _fd9_is_open():
        return None
    saved = os.dup(9)
    os.close(9)
    return saved


@pytest.hookimpl(wrapper=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function):
    if pyfuncitem.get_closest_marker("closed_fd9") is None:
        return (yield)
    saved = _park_fd9()
    try:
        return (yield)
    finally:
        if saved is not None:
            if _fd9_is_open():
                # The call opened a descriptor of its own on the number. pytest
                # needs the number itself back to read its capture, so the
                # call's descriptor goes first.
                os.close(9)
            os.dup2(saved, 9)
            os.close(saved)


@pytest.fixture()
def sample_data_dir(tmp_path: Path) -> Path:
    return _build_sample_data(tmp_path / "wutheringdata")

def _build_sample_data(root: Path) -> Path:
    """Write the fixture WutheringData tree under `root` and return it."""
    (root / "ConfigDB").mkdir(parents=True)
    (root / "TextMap" / "zh-Hans").mkdir(parents=True)
    (root / "TextMap" / "en").mkdir(parents=True)

    configs = {
        "RoleInfo.json": [
            {"Id": 1304, "Name": "RoleInfo_1304_Name"},
            {"Id": 1505, "Name": "RoleInfo_1505_Name"},
            {"Id": 1102, "Name": "RoleInfo_1102_Name"},
            {"Id": 1106, "Name": "RoleInfo_1106_Name"},
            {"Id": 1207, "Name": "RoleInfo_1207_Name"},
            {"Id": 1607, "Name": "RoleInfo_1607_Name"},
            {"Id": 1608, "Name": "RoleInfo_1608_Name"},
        ],
        "WeaponConf.json": [{"ItemId": 2101, "WeaponName": "WeaponConf_2101_WeaponName"}],
        "PhantomItem.json": [{"ItemId": 6001, "MonsterName": "MonsterInfo_6001_Name"}],
        "ItemInfo.json": [
            {"Id": 1, "Name": "ItemInfo_1_Name"},
            {"Id": 2, "Name": "ItemInfo_2_Name"},
        ],
        "Skill.json": [
            {"Id": 1001, "SkillName": "Skill_1001_SkillName"},
            {"Id": 1002, "SkillName": "Skill_1002_SkillName"},
        ],
        "PhantomFetterGroup.json": [{"Id": 1, "FetterGroupName": "PhantomFetter_1_Name"}],
        "Area.json": [{"AreaId": 2, "Title": "Area_2_Title"}],
    }
    for name, rows in configs.items():
        (root / "ConfigDB" / name).write_text(
            json.dumps(rows, ensure_ascii=False),
            encoding="utf-8",
        )

    zh = {
        "LoadingTipsText_1005_Title": "共鸣者",
        "Term850082_Title": "声骸",
        "OccupationConfig_漂泊者_Name": "漂泊者",
        "RoleInfo_1304_Name": "今汐",
        "RoleInfo_1505_Name": "守岸人",
        "RoleInfo_1102_Name": "安可",
        "RoleInfo_1106_Name": "卡卡罗",
        "RoleInfo_1207_Name": "椿",
        "RoleInfo_1607_Name": "卡提希娅",
        "RoleInfo_1608_Name": "洛瑟菈",
        "WeaponConf_2101_WeaponName": "纹秋",
        "MonsterInfo_6001_Name": "先锋幼岩",
        "ItemInfo_1_Name": "联觉经验",
        "ItemInfo_2_Name": "巧手烹调",
        "Skill_1001_SkillName": "风羽为刃",
        "Skill_1002_SkillName": "巧手烹调",
        "PhantomFetter_1_Name": "凝夜白霜",
        "Area_2_Title": "云陵谷",
    }
    en = {
        "LoadingTipsText_1005_Title": "Resonator",
        "Term850082_Title": "Echo",
        "OccupationConfig_漂泊者_Name": "Rover",
        "RoleInfo_1304_Name": "Jinhsi",
        "RoleInfo_1505_Name": "Shorekeeper",
        "RoleInfo_1102_Name": "Encore",
        "RoleInfo_1106_Name": "Calcharo",
        "RoleInfo_1207_Name": "Camellya",
        "RoleInfo_1607_Name": "Cartethyia",
        "RoleInfo_1608_Name": "Lucilla",
        "WeaponConf_2101_WeaponName": "Autumntrace",
        "MonsterInfo_6001_Name": "Vanguard Junrock",
        "ItemInfo_1_Name": "Union EXP",
        "ItemInfo_2_Name": "Life Skill",
        "Skill_1001_SkillName": "Feather as Blade",
        "Skill_1002_SkillName": "Skillful Cooking",
        "PhantomFetter_1_Name": "Freezing Frost",
        "Area_2_Title": "Gorges of Spirits",
    }
    for lang, mapping in (("zh-Hans", zh), ("en", en)):
        (root / "TextMap" / lang / "MultiText.json").write_text(
            json.dumps(mapping, ensure_ascii=False),
            encoding="utf-8",
        )
    return root


@pytest.fixture()
def sample_db(tmp_path: Path, sample_data_dir: Path) -> Path:
    """A private copy of the fixture dictionary, so a test may write to it.

    Both parameters are positional on purpose. The pinned Web checkout's
    contract helper calls this function directly - `sample_db.__wrapped__(
    workdir, data_dir)` in `tests/helpers/core-review-server.py` of
    WuwaTerm-Web - so the two-argument shape is a contract with a consumer this
    repository does not build or pin per commit. A third fixture parameter here
    would break that job, which is why the shared build below is a process-level
    cache rather than a `scope="session"` fixture.
    """
    db_path = tmp_path / "terms.db"
    shutil.copy2(_sample_db_template(sample_data_dir), db_path)
    return db_path


def _build_terms_database(db_path: Path, data_dir: Path) -> Path:
    profile = get_source_profile("dimbreath_legacy")
    create_database(
        db_path,
        iter_records(data_dir, profile.name),
        source_profile=profile,
        source_provenance=SourceProvenance(
            profile=profile.name,
            repo_url=profile.repo_url,
            commit=profile.pinned_commit,
            game_version="fixture-unavailable",
            resource_version="fixture-unavailable",
            changelist="fixture-unavailable",
        ),
    )
    return db_path


# Built the first time a test or a consumer asks for the fixture dictionary, in
# a directory of its own because a test's `tmp_path` is destroyed after it and
# the next test has to copy from something that outlives it. The content is
# constant - the same records from the same fixture JSON - so building it per
# test repeated the same database build in every module that wanted a corpus,
# and `-n auto` builds it once per worker instead.
_SAMPLE_DB_TEMPLATE: Path | None = None


def _sample_db_template(data_dir: Path) -> Path:
    global _SAMPLE_DB_TEMPLATE
    if _SAMPLE_DB_TEMPLATE is None:
        root = Path(tempfile.mkdtemp(prefix="wuwaterm-sample-db-"))
        atexit.register(shutil.rmtree, root, ignore_errors=True)
        _SAMPLE_DB_TEMPLATE = _build_terms_database(root / "terms.db", data_dir)
    return _SAMPLE_DB_TEMPLATE


def _filter_supported_kwargs(callable_obj: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Keep only keyword arguments accepted by narrow legacy test stubs."""
    params = inspect.signature(callable_obj).parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {name: value for name, value in kwargs.items() if name in params}


def _wrap_llm_caller(fn: Any) -> Any:
    @wraps(fn)
    async def _async_shim(*args: Any, **kwargs: Any) -> Any:
        result = fn(*args, **_filter_supported_kwargs(fn, kwargs))
        if inspect.isawaitable(result):
            return await result
        return result

    return _async_shim


@pytest.fixture(autouse=True)
def _adapt_legacy_llm_monkeypatches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow tests patching _call_llm_async with narrower signatures."""
    import wuwaterm.sentence as sentence_mod

    orig_setattr = monkeypatch.setattr

    def wrapped_setattr(
        target: Any,
        name: Any,
        value: Any = ...,
        raising: bool = True,
    ) -> None:
        is_string_form = isinstance(target, str) and value is ...
        if is_string_form:
            target_path = target
            attr_value = name
            is_target = target_path == "wuwaterm.sentence._call_llm_async"
        else:
            attr_value = value
            is_target = target is sentence_mod and name == "_call_llm_async"

        if is_target and callable(attr_value):
            attr_value = _wrap_llm_caller(attr_value)

        if is_string_form:
            orig_setattr(target, attr_value, raising=raising)
        else:
            orig_setattr(target, name, attr_value, raising=raising)

    orig_setattr(monkeypatch, "setattr", wrapped_setattr)


# --------------------------------------------------------------------------
# Shared product builders
#
# Several modules carried their own `_create_terms_db` / `_create_kb_db` pair,
# two more a private log recorder, and every `/v1` comparison its own copy of
# "build the app, issue a device, send a request". The copies drifted only in
# their fixture data, never in the part that has to agree with `src/`, so that
# part lives here: a module keeps its own record list and calls the builder.
#
# These are plain functions rather than fixtures because a module-level helper
# is not a test function and cannot take a fixture. Import them with
# `from tests.conftest import ...`.
# --------------------------------------------------------------------------

DEFAULT_SOURCE_COMMIT = "commit-v1"

# G4 makes every official en->zh term a soft reference. Mechanics tests that
# still need a hard lock pin it through the narrowing experiment with a
# category no fixture uses, so the whole fixture stays locked.
HARD_LOCK_CATEGORIES = ("__hard_lock_fixture__",)
DEFAULT_SOURCE_GAME_VERSION = "2.4"
DEFAULT_SOURCE_CHANGELIST = "100001"
DEFAULT_SOURCE_PROFILE = "arikatsu"
FIXTURE_REPO_URL = "https://example.invalid/wutheringdata"


def provenance(
    commit: str = DEFAULT_SOURCE_COMMIT,
    game_version: str = DEFAULT_SOURCE_GAME_VERSION,
    *,
    changelist: str = DEFAULT_SOURCE_CHANGELIST,
) -> SourceProvenance:
    """The provenance row a fixture database records and `/v1/meta` reads back."""
    return SourceProvenance(
        profile=DEFAULT_SOURCE_PROFILE,
        repo_url=FIXTURE_REPO_URL,
        commit=commit,
        game_version=game_version,
        resource_version=f"{game_version}.0",
        changelist=changelist,
    )


def make_terms_db(
    db_path: str | Path,
    *,
    records: Iterable[Any] = (),
    commit: str = DEFAULT_SOURCE_COMMIT,
    game_version: str = DEFAULT_SOURCE_GAME_VERSION,
    changelist: str = DEFAULT_SOURCE_CHANGELIST,
) -> str:
    """Write a `terms.db` holding `records` and return its revision.

    The metadata rows are a fixed set on purpose: `/v1/meta`, `/v1/dictionary`
    and the knowledge runtime all read them, so a hand-built database that
    carries only some of them would fail somewhere else than the test intended.
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(connect(path)) as conn:
        initialize(conn)
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (
                ("schema_version", "2"),
                ("source_profile", DEFAULT_SOURCE_PROFILE),
                ("source_commit", commit),
                ("source_game_version", game_version),
                ("source_resource_version", f"{game_version}.0"),
                ("source_changelist", changelist),
            ),
        )
        insert_records(conn, list(records))
        conn.commit()
    return compute_terms_db_revision(path)


def make_knowledge_db(
    kb_path: str | Path,
    *,
    terms_db_revision: str,
    entities: Iterable[EntitySpec],
    aliases: Iterable[AliasSpec] = (),
    relations: Iterable[RelationSpec] = (),
    commit: str = DEFAULT_SOURCE_COMMIT,
    game_version: str = DEFAULT_SOURCE_GAME_VERSION,
    changelist: str = DEFAULT_SOURCE_CHANGELIST,
    include_parallel_corpus: bool = False,
) -> None:
    """Write a `knowledge.db` bound to `terms_db_revision`.

    The provenance has to match the terms database it points at: the runtime
    treats a mismatch as "this companion file is not the one this dictionary
    produced" and withdraws the capability, which is a behaviour some tests
    exercise deliberately and the rest must not trip over by accident.
    """
    create_knowledge_database(
        Path(kb_path),
        entities=list(entities),
        aliases=list(aliases),
        contexts=[],
        relations=list(relations),
        terms_db_revision=terms_db_revision,
        include_parallel_corpus=include_parallel_corpus,
        source_provenance=provenance(
            commit=commit,
            game_version=game_version,
            changelist=changelist,
        ),
    )


def run(coro: Any) -> Any:
    """Drive one coroutine to completion against the in-process ASGI app.

    There is no server thread and no socket in these tests, so a coroutine has
    no other owner that could run it.
    """
    return asyncio.run(coro)


async def call(app: Any, method: str, url: str, *, raise_app_exceptions: bool = True, **kwargs: Any) -> httpx.Response:
    """Send one request to `app` without a socket."""
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://api.test"
    ) as client:
        return await client.request(method, url, **kwargs)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _request_headers(
    token: str | None, headers: dict[str, str] | list[tuple[str, str]] | None
) -> Any:
    """Bearer plus whatever headers the negotiation needs.

    A list of pairs is passed through as a list, never folded into a dict: a
    repeated header line is a different request from one line with the last
    value, and more than one test pins that difference.
    """
    if token is None:
        return headers
    authorization = bearer(token)["Authorization"]
    if headers is None:
        return {"Authorization": authorization}
    if isinstance(headers, dict):
        return {**headers, "Authorization": authorization}
    return [*headers, ("Authorization", authorization)]


def request(
    app: Any,
    method: str,
    path: str,
    payload: Any = None,
    *,
    token: str | None = None,
    headers: dict[str, str] | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """Send one request as `token`, with any extra header the negotiation needs.

    The async `call` above is the primitive; this is the one-liner the tests use,
    so a `/v1` exchange costs one statement instead of a five-line
    transport/client/await stanza.
    """
    return run(
        call(
            app,
            method,
            path,
            json=payload,
            headers=_request_headers(token, headers),
            **kwargs,
        )
    )


def get(app: Any, path: str, **kwargs: Any) -> httpx.Response:
    """GET `path` as `token`, with any extra header the negotiation needs."""
    return request(app, "GET", path, **kwargs)


def post(app: Any, path: str, payload: Any = None, **kwargs: Any) -> httpx.Response:
    """POST `payload` to `path` as `token`."""
    return request(app, "POST", path, payload, **kwargs)


def build_settings(tmp_path: Path, db_path: Path, **overrides: Any) -> ApiSettings:
    """Settings a test actually serves with, not the production defaults.

    Limits stay small on purpose: a 2 KiB body cap and two model slots put the
    refusals within reach of a unit test, and every test that needs different
    numbers says so through `overrides`.
    """
    defaults: dict[str, Any] = dict(
        db_path=db_path,
        device_db_path=Path(tmp_path) / "api-state" / "devices.db",
        rate_limit_per_minute=100,
        llm_calls_per_minute=100,
        llm_max_concurrency=2,
        max_body_bytes=2048,
        request_timeout_seconds=30.0,
    )
    defaults.update(overrides)
    return ApiSettings(**defaults)


class RecordingHandler(logging.Handler):
    """Captures what an installed handler would emit, formatting included.

    `Handler.format` appends the exception text when a record carries
    `exc_info`, so scanning `getMessage()` alone would let a traceback reach a
    deployed stream while the assertions about the interpolated message stayed
    green.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    @property
    def messages(self) -> list[str]:
        return [self.format(record) for record in self.records]


@contextlib.contextmanager
def captured_records(
    *,
    level: int = logging.INFO,
    quiet_noisy_loggers: bool = False,
    handler_factory: Any = None,
):
    """Attach a handler to the ROOT logger for the duration of a block.

    Root, not the package namespace: the serve path installs a root handler, so
    the deployed output carries records from the shared application layer and
    from every library in the process. A privacy claim about "the log" is a claim
    about that whole surface.

    Deliberately not `caplog`: the point is what an installed handler sees, and
    pytest's own capture level is global state other tests can move.
    """
    if quiet_noisy_loggers:
        from wuwaterm_api.cli import NOISY_LOGGERS

        noisy = list(NOISY_LOGGERS)
    else:
        noisy = []
    logger = logging.getLogger()
    handler = RecordingHandler() if handler_factory is None else handler_factory()
    previous_level = logger.level
    previous_noisy = {name: logging.getLogger(name).level for name in noisy}
    logger.addHandler(handler)
    logger.setLevel(level)
    for name in noisy:
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        for name, previous in previous_noisy.items():
            logging.getLogger(name).setLevel(previous)


@pytest.fixture
def required_dictionary(monkeypatch):
    """Exercise required-term retries independently of default soft admission."""
    from wuwaterm import translation_plan

    original = translation_plan.reference_obligation
    monkeypatch.setattr(
        translation_plan, "reference_obligation",
        lambda reason: "required" if original(reason) == "preferred" else original(reason),
    )


@pytest.fixture
def served_configs(monkeypatch):
    """Capture CLI listener configuration without opening a socket."""
    configs = []

    def run(server):
        configs.append(server.config)
        server.started = True

    monkeypatch.setattr("uvicorn.Server.run", run)
    return configs
