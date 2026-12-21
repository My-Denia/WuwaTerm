"""Local managed runtime shared by the standalone Core and its desktop client.

``--local-managed`` is the mode in which one desktop application owns this
process: it launches Core on a loopback port, hands it a session token on
standard input, and drives it through ``/v1/local/*``. This module owns that
mode's process-local state:

* :class:`LocalDeviceStore` - the synthetic single device the session token
  authenticates as. It is duck-typed against the real credential store, so the
  existing route guards work unchanged, and it holds no file: local managed
  mode never creates ``devices.db``.
* :class:`LocalRuntime` - the active dictionary/knowledge/translator generation,
  the live LLM configuration, hot swapping with in-flight request tracking,
  and the background data update.
* the middleware that counts in-flight requests so a swap can wait for them.

Nothing here is mounted in a normal or VPS deployment: ``create_app`` only
registers the local control router when ``local_managed`` is true, and a
normal deployment keeps its ``devices.db`` authentication exactly as before.

Never logged from here: the session token, the LLM API key, or the contents of
``llm_config``.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anyio

from wuwaterm.application import (
    KnowledgeRuntime,
    LlmRuntimeConfig,
    ProviderProfile,
    SentenceTranslator,
    TermService,
    build_knowledge_runtime,
    build_term_service,
    build_translator,
    probe_database,
)
from wuwaterm.local_data import (
    ActiveRevision,
    LocalDataBusyError,
    LocalDataError,
    LocalDataLayout,
    MIN_READABLE_TERMS_SCHEMA,
    MaterializedRevision,
    TERMS_SCHEMA_VERSION,
    UpdateCancelled,
    describe_source_failure,
    import_terms_database,
    pinned_source_commit,
    provider_profile_for_preset,
    source_failure_reason,
    terms_database_is_current_build,
    update_revision,
)

from .auth import SCOPE_META, SCOPE_TRANSLATE, Device
from .errors import ERROR_INTERNAL, error_body

LOGGER = logging.getLogger("wuwaterm_api")

# The version of the control surface itself, independent of the ``/v1`` API
# version: a client negotiates both, and a change to the local routes must not
# silently look like a change to the public contract.
LOCAL_CONTROL_VERSION = "local-v1"

LOCAL_DEVICE_ID = "local"
LOCAL_TOKEN_PREFIX = "wtd1.local."
LOCAL_CONTROL_RATE_LIMIT_PER_MINUTE = 120
# A desktop batch translation is one owner on one machine, not a shared
# service; the VPS default of 30 requests a minute would throttle it. An
# explicit environment value still wins.
LOCAL_MANAGED_RATE_LIMIT_PER_MINUTE = 10000

_SESSION_TOKEN_RE = re.compile(r"[0-9a-f]{64}")
_LOCAL_CONTROL_PREFIX = "/v1/local"


class LocalAuthError(ValueError):
    """The stdin bootstrap did not carry a usable session token or config."""


class LocalRuntimeError(RuntimeError):
    """The managed runtime cannot complete an operation right now."""


class LocalRuntimeBusyError(LocalRuntimeError):
    """A hot swap could not drain in-flight requests inside its bound."""


def validate_session_token(token: object) -> str:
    """Return the token if it is exactly 64 lowercase hex characters.

    The message never contains the input: a malformed bootstrap is usually a
    truncated paste or a token from the wrong place, and echoing it would put
    credential material into a terminal or a log.
    """
    if not isinstance(token, str) or _SESSION_TOKEN_RE.fullmatch(token) is None:
        raise LocalAuthError(
            "invalid local session token; expected 64 lowercase hex characters"
        )
    return token


def local_bearer_token(session_token: str) -> str:
    return f"{LOCAL_TOKEN_PREFIX}{session_token}"


def empty_llm_config() -> LlmRuntimeConfig:
    """The "no model configured" value, explicit rather than an env fallback.

    A managed runtime must answer from what its owner sent it, not from
    whatever ``WUWATERM_OPENAI_*`` happens to be in the process environment.
    """
    return LlmRuntimeConfig(base_url="", api_key="", model="")


@dataclass(frozen=True)
class LlmConfigState:
    """One immutable LLM configuration snapshot plus its declared preset."""

    config: LlmRuntimeConfig
    provider_preset: str | None = None

    @property
    def configured(self) -> bool:
        return self.config.is_configured()

    def public(self) -> dict[str, Any]:
        """The non-secret projection returned to the client."""
        return {
            "base_url": self.config.normalized_base_url(),
            "model": self.config.normalized_model(),
            "api_key_configured": bool(self.config.normalized_api_key()),
            "provider_preset": self.provider_preset,
            "timeout_seconds": self.config.timeout_seconds,
            "configured": self.configured,
        }


def _presentable_secret(value: str) -> bool:
    """Whether a key can survive an HTTP header value (visible ASCII)."""
    return all("!" <= char <= "~" for char in value)


def _string_field(mapping: Mapping[str, Any], name: str, current: str) -> str:
    if name not in mapping or mapping[name] is None:
        return current
    value = mapping[name]
    if not isinstance(value, str):
        raise LocalAuthError(f"{name} must be a string")
    return value.strip()


def merge_llm_config(
    state: LlmConfigState, mapping: Mapping[str, Any]
) -> LlmConfigState:
    """Apply one client mapping onto ``state`` without ever logging a value.

    ``api_key`` and ``provider_preset`` follow the same rule: omitted or
    ``null`` keeps the current value, while an explicit empty string clears it.
    """
    if not isinstance(mapping, Mapping):
        raise LocalAuthError("llm_config must be an object")
    base_url = _string_field(mapping, "base_url", state.config.base_url)
    model = _string_field(mapping, "model", state.config.model)
    api_key = state.config.api_key
    if "api_key" in mapping and mapping["api_key"] is not None:
        raw_key = mapping["api_key"]
        if not isinstance(raw_key, str):
            raise LocalAuthError("api_key must be a string")
        api_key = raw_key
        if api_key and not _presentable_secret(api_key):
            raise LocalAuthError("api_key must be printable ASCII without spaces")
    timeout = state.config.timeout_seconds
    if "timeout_seconds" in mapping and mapping["timeout_seconds"] is not None:
        raw_timeout = mapping["timeout_seconds"]
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            raise LocalAuthError("timeout_seconds must be a number")
        timeout = float(raw_timeout)
        if not 0.1 <= timeout <= 300.0:
            raise LocalAuthError("timeout_seconds must be between 0.1 and 300")
    preset = state.provider_preset
    if "provider_preset" in mapping and mapping["provider_preset"] is not None:
        raw_preset = mapping["provider_preset"]
        if not isinstance(raw_preset, str):
            raise LocalAuthError("provider_preset must be a string")
        preset = raw_preset.strip() or None
    if base_url and not base_url.lower().startswith(("http://", "https://")):
        raise LocalAuthError("base_url must be an http(s) URL")
    if any(char.isspace() for char in base_url):
        raise LocalAuthError("base_url must not contain whitespace")
    return LlmConfigState(
        config=replace(
            state.config,
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout_seconds=timeout,
        ),
        provider_preset=preset,
    )


@dataclass(frozen=True)
class SessionBootstrap:
    """The one line a desktop parent writes to Core's stdin at startup."""

    session_token: str
    llm: LlmConfigState


def read_session_bootstrap(stream) -> SessionBootstrap:
    """Parse the startup line: a JSON object, or a bare 64-hex token.

    The bare form is the older contract and stays accepted. Everything else is
    refused with a fixed message that never repeats what was read.
    """
    line = stream.readline()
    text = (line or "").strip()
    if not text:
        raise LocalAuthError("missing local session bootstrap on stdin")
    llm = LlmConfigState(empty_llm_config())
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except ValueError:
            raise LocalAuthError("invalid local session bootstrap JSON") from None
        if not isinstance(payload, dict):
            raise LocalAuthError("local session bootstrap must be a JSON object")
        token = validate_session_token(payload.get("session_token"))
        raw_llm = payload.get("llm_config")
        if raw_llm is not None:
            if not isinstance(raw_llm, Mapping):
                raise LocalAuthError("llm_config must be an object")
            llm = merge_llm_config(llm, raw_llm)
        if "provider_preset" in payload and "provider_preset" not in (
            raw_llm if isinstance(raw_llm, Mapping) else {}
        ):
            llm = merge_llm_config(llm, {"provider_preset": payload["provider_preset"]})
    else:
        token = validate_session_token(text)
    return SessionBootstrap(session_token=token, llm=llm)


class LocalDeviceStore:
    """The synthetic device a managed session authenticates as.

    Duck-typed against :class:`wuwaterm_api.auth.DeviceStore` for exactly the
    methods the request path calls (``authenticate``, ``record_use``,
    ``is_active``, ``_connect_readonly``). One device, no database file, and
    the token comparison is constant time.
    """

    def __init__(self, session_token: str) -> None:
        self._session_token = validate_session_token(session_token)
        self._token = local_bearer_token(self._session_token)
        self._device = Device(
            device_id=LOCAL_DEVICE_ID,
            device_name="Local managed Core",
            scopes=(SCOPE_META, SCOPE_TRANSLATE),
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            revoked_at=None,
            last_used_at=None,
        )

    @property
    def token(self) -> str:
        """The bearer token this store accepts. Held, never printed."""
        return self._token

    def authenticate(self, token: str) -> Device | None:
        candidate = (token or "").strip()
        if hmac.compare_digest(candidate, self._token):
            return self._device
        return None

    def record_use(self, device_id: str, *, now: str | None = None) -> int:
        return 1 if device_id == LOCAL_DEVICE_ID else 0

    def is_active(self, device_id: str) -> bool:
        return device_id == LOCAL_DEVICE_ID

    def _connect_readonly(self) -> sqlite3.Connection:
        """An empty in-memory store shaped for ``probe_device_store``.

        The readiness probe asks one question of the credential store; in
        managed mode that answer is always "readable", and nothing on disk is
        opened to give it.
        """
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE devices (device_id TEXT PRIMARY KEY, revoked_at TEXT)"
        )
        return conn


@dataclass(frozen=True)
class CoreGeneration:
    """One immutable set of open resources a swap replaces as a unit.

    ``number`` and ``llm`` belong to the same value as the dictionary handle:
    a reader takes one snapshot and cannot see a new generation number beside
    an old model configuration (or an old revision beside a new number).
    """

    revision: str | None
    terms_db: Path
    knowledge_db: Path | None
    term_service: TermService
    knowledge_runtime: KnowledgeRuntime
    translator: SentenceTranslator
    terms_ready: bool
    # True only when the dictionary is readable AND matches the current
    # terms build shape. An older readable schema or an old schema-3
    # dictionary without native zh-Hant stays readable (``terms_ready``) but
    # is not current, so a plain update rebuilds it instead of reporting it
    # up to date. Computed once per generation, never per request.
    terms_builder_current: bool
    knowledge_ready: bool
    # True only when the knowledge base is readable and was built by the
    # current builder contract. A drifted artifact stays readable
    # (``knowledge_ready``) but is not current.
    knowledge_builder_current: bool
    source_game_version: str | None
    pinned_commit: str | None
    number: int
    llm: LlmConfigState


def _close_quietly(resource: Any) -> None:
    closer = getattr(resource, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:  # noqa: BLE001 - closing never replaces a result
            pass


def _consume_task_exception(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


def _consume_future_exception(future: Any) -> None:
    if not future.cancelled():
        future.exception()


class LocalRuntime:
    """The managed process's live generation, LLM config and data update.

    Hot swapping is coordinated by a condition variable. A request acquires a
    slot before it runs and releases it afterwards; a swap marks itself pending,
    refuses new slots until it is done, and waits for the in-flight count to
    reach zero before closing the old handles. A request that arrives during
    the wait is delayed, not served by a half-closed generation, and the wait is
    bounded by twice the request timeout.
    """

    def __init__(
        self,
        data_dir: str | Path,
        settings,
        *,
        llm_config: LlmRuntimeConfig | None = None,
        provider_preset: str | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.layout = LocalDataLayout(self.data_dir)
        self.settings = settings
        self._logger = logger or LOGGER
        self._cond = threading.Condition()
        self._swap_lock = threading.Lock()
        self._swapping = False
        self._in_flight = 0
        self._closed = False
        self._llm_update_lock = threading.Lock()
        initial_llm = LlmConfigState(
            llm_config or empty_llm_config(), provider_preset
        )
        # Monotonic process generation: bumped once per successful live swap
        # (data activation or LLM configuration), so a client can tell a
        # refreshed page from a stale one without diffing the whole status.
        self._generation = self._build_generation(
            self.layout.read_active(), initial_llm, 0
        )
        self._app: Any | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._shutdown = threading.Event()
        self._update_lock = threading.Lock()
        self._update_thread: threading.Thread | None = None
        self._cancel_event = threading.Event()
        self._status_lock = threading.Lock()
        self._state: str | None = None
        self._error: str | None = None
        # The validated SOURCE_FAILURE_REASONS member behind ``_error``, or
        # None. Kept beside the rendered text - never derived from it - and
        # only ever together with it: a retry, a cancellation and a success
        # each clear both.
        self._error_reason: str | None = None
        self._progress: dict[str, Any] | None = None

    # -- Construction and attachment --------------------------------------

    def _build_generation(
        self,
        pointer: ActiveRevision | None,
        llm: LlmConfigState,
        number: int,
    ) -> CoreGeneration:
        if pointer is not None:
            terms_db = self.layout.terms_db_path(pointer.revision)
            knowledge_db = (
                self.layout.knowledge_db_path(pointer.revision)
                if pointer.knowledge
                else None
            )
            revision = pointer.revision
            game_version = pointer.source_game_version
            pinned_commit = pointer.pinned_commit
        else:
            # Never created: the reader stats first and opens read-only, so a
            # first-run process can serve /healthz and the local control surface
            # while /readyz honestly stays 503.
            terms_db = self.layout.unready_terms_path
            knowledge_db = None
            revision = None
            game_version = None
            pinned_commit = None
        term_service = build_term_service(terms_db)
        knowledge_runtime = build_knowledge_runtime(knowledge_db, logger=self._logger)
        try:
            terms_ready = probe_database(term_service)
            terms_builder_current = False
            if terms_ready and pointer is not None:
                terms_builder_current = terms_database_is_current_build(
                    terms_db, metadata=term_service.metadata()
                )
            knowledge_ready = False
            # A drifted builder identity does not withdraw the artifact:
            # the old knowledge base stays readable and keeps serving. It
            # is only not current, so an explicit update rebuilds it
            # instead of reporting the cached readiness as up to date.
            knowledge_builder_current = False
            if terms_ready:
                try:
                    kb_status = knowledge_runtime.status(term_service)
                    knowledge_ready = kb_status.available
                    knowledge_builder_current = (
                        kb_status.available and not kb_status.builder_mismatches
                    )
                except Exception:  # noqa: BLE001 - unreadable companion degrades safely
                    knowledge_ready = False
            translator = self._make_translator(
                term_service,
                knowledge_runtime,
                terms_db,
                llm.config,
                llm.provider_preset,
            )
        except BaseException:
            # A half-built generation is never published; close what was
            # opened here instead of leaking handles on a failed activation.
            _close_quietly(term_service)
            _close_quietly(knowledge_runtime)
            raise
        return CoreGeneration(
            revision=revision,
            terms_db=terms_db,
            knowledge_db=knowledge_db,
            term_service=term_service,
            knowledge_runtime=knowledge_runtime,
            translator=translator,
            terms_ready=terms_ready,
            terms_builder_current=terms_builder_current,
            knowledge_ready=knowledge_ready,
            knowledge_builder_current=knowledge_builder_current,
            source_game_version=game_version,
            pinned_commit=pinned_commit,
            number=number,
            llm=llm,
        )

    def _make_translator(
        self,
        term_service: TermService,
        knowledge_runtime: KnowledgeRuntime,
        terms_db: Path,
        llm_config: LlmRuntimeConfig,
        provider_preset: str | None,
    ) -> SentenceTranslator:
        profile: ProviderProfile | None = provider_profile_for_preset(
            provider_preset
        )
        return build_translator(
            terms_db,
            service=term_service,
            timeout=(
                llm_config.timeout_seconds
                if llm_config.timeout_seconds is not None
                else self.settings.llm_timeout_seconds
            ),
            max_concurrency=self.settings.llm_max_concurrency,
            max_transient_retries=self.settings.llm_max_transient_retries,
            en_zh_protocol=True,
            provider_profile=profile,
            knowledge_runtime=knowledge_runtime,
            llm_config=llm_config,
        )

    def attach(self, app: Any) -> None:
        """Point the application's mutable state at this runtime."""
        self._app = app
        app.state.local_runtime = self
        self._publish(self._generation)

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def _publish(self, generation: CoreGeneration) -> None:
        if self._app is None:
            return
        self._app.state.term_service = generation.term_service
        self._app.state.knowledge_runtime = generation.knowledge_runtime
        self._app.state.translator = generation.translator

    # -- In-flight tracking and swapping ----------------------------------

    def _acquire(self, acquired: list[bool]) -> None:
        bound = max(1.0, 2.0 * float(self.settings.request_timeout_seconds))
        deadline = time.monotonic() + bound
        with self._cond:
            while self._swapping:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LocalRuntimeBusyError(
                        "the local runtime is switching data and did not settle"
                    )
                self._cond.wait(remaining)
            self._in_flight += 1
            acquired[0] = True

    def release(self) -> None:
        with self._cond:
            if self._in_flight > 0:
                self._in_flight -= 1
            if self._in_flight == 0:
                self._cond.notify_all()

    def _swap_generation_locked(
        self,
        generation: CoreGeneration,
        *,
        close_terms: bool,
        close_knowledge: bool,
        close_translator: bool,
    ) -> CoreGeneration:
        """Swap while the caller already holds ``_swap_lock``.

        Holding the lock across the caller's read of the current generation,
        the swap and its own state update is what keeps a concurrent reload
        from interleaving a different generation between them.
        """
        if self._closed:
            raise LocalRuntimeError("the local runtime is shutting down")
        bound = max(1.0, 2.0 * float(self.settings.request_timeout_seconds))
        deadline = time.monotonic() + bound
        with self._cond:
            self._swapping = True
            try:
                while self._in_flight:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise LocalRuntimeBusyError(
                            "in-flight requests did not drain before the"
                            " local runtime switch deadline"
                        )
                    self._cond.wait(remaining)
                previous = self._generation
                generation = replace(generation, number=previous.number + 1)
                self._generation = generation
                self._publish(generation)
            finally:
                self._swapping = False
                self._cond.notify_all()
        if close_terms:
            _close_quietly(previous.term_service)
        if close_knowledge:
            _close_quietly(previous.knowledge_runtime)
        if close_translator:
            self._close_translator(previous.translator)
        return generation

    def _close_translator(self, translator: SentenceTranslator) -> None:
        """Close a retired translator without leaving its HTTP client open."""
        close_reader = getattr(translator, "close_knowledge_reader", None)
        if callable(close_reader):
            try:
                close_reader()
            except Exception:  # noqa: BLE001
                pass
        aclose = getattr(translator, "aclose", None)
        if not callable(aclose):
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        loop = running or self._loop
        if loop is not None and loop.is_running():
            if running is not None:
                task = running.create_task(aclose())
                task.add_done_callback(_consume_task_exception)
            else:
                future = asyncio.run_coroutine_threadsafe(aclose(), loop)
                future.add_done_callback(_consume_future_exception)
            return
        try:
            asyncio.run(aclose())
        except Exception:  # noqa: BLE001 - a retired client must not fail a swap
            pass

    # -- The live generation ---------------------------------------------

    @property
    def generation(self) -> CoreGeneration:
        return self._generation

    @property
    def term_service(self) -> TermService:
        return self._generation.term_service

    @property
    def knowledge_runtime(self) -> KnowledgeRuntime:
        return self._generation.knowledge_runtime

    @property
    def translator(self) -> SentenceTranslator:
        return self._generation.translator

    def reload_from_disk(
        self, *, expected: ActiveRevision | None = None
    ) -> CoreGeneration:
        """Re-read ``active.json`` and hot swap to the revision it names.

        The candidate is probed before the swap, so a revision that cannot be
        loaded leaves the live generation serving. ``expected`` ties the
        caller's decision to the read: if another instance published a
        different pointer in between, this reload refuses instead of adopting
        a revision the caller never judged.
        """
        with self._swap_lock:
            pointer = self.layout.read_active()
            if expected is not None and pointer != expected:
                raise LocalRuntimeError(
                    "the active revision changed before it could be adopted"
                )
            if pointer is None:
                raise LocalRuntimeError("there is no active revision to load")
            candidate = self._build_generation(
                pointer, self._generation.llm, self._generation.number
            )
            try:
                if not candidate.terms_ready:
                    raise LocalRuntimeError(
                        "the active dictionary could not be loaded"
                    )
                if pointer.knowledge and not candidate.knowledge_ready:
                    raise LocalRuntimeError(
                        "the active knowledge database could not be loaded"
                    )
                generation = self._swap_generation_locked(
                    candidate,
                    close_terms=True,
                    close_knowledge=True,
                    close_translator=True,
                )
            except BaseException:
                self._discard_generation(candidate)
                raise
        self._set_status(state=None)
        return generation

    # -- LLM configuration ------------------------------------------------

    @property
    def llm_config(self) -> LlmRuntimeConfig:
        return self._generation.llm.config

    @property
    def provider_preset(self) -> str | None:
        return self._generation.llm.provider_preset

    def llm_status(self) -> dict[str, Any]:
        return self._generation.llm.public()

    def update_llm_config(self, mapping: Mapping[str, Any]) -> dict[str, Any]:
        """Merge, rebuild the translator, and swap it behind a drain barrier.

        Only the translator is replaced: the dictionary and knowledge runtime
        are untouched, so a configuration change never closes a database a
        translation is reading. The key is kept in memory only.
        """
        with self._llm_update_lock:
            with self._swap_lock:
                generation = self._generation
                merged = merge_llm_config(generation.llm, mapping)
                translator = self._make_translator(
                    generation.term_service,
                    generation.knowledge_runtime,
                    generation.terms_db,
                    merged.config,
                    merged.provider_preset,
                )
                try:
                    # One snapshot carries the new translator AND the model
                    # configuration: a status poll cannot see the new
                    # generation number beside the old ``llm``.
                    self._swap_generation_locked(
                        replace(generation, translator=translator, llm=merged),
                        close_terms=False,
                        close_knowledge=False,
                        close_translator=True,
                    )
                except BaseException:
                    self._close_translator(translator)
                    raise
            return merged.public()

    # -- Data status, update and import -----------------------------------

    def _set_status(
        self,
        *,
        state: str | None,
        error: str | None = None,
        error_reason: str | None = None,
        progress: dict[str, Any] | None = None,
    ) -> None:
        with self._status_lock:
            self._state = state
            self._error = error
            self._error_reason = error_reason
            self._progress = progress

    def is_updating(self) -> bool:
        thread = self._update_thread
        return thread is not None and thread.is_alive()

    def status(self, *, include_error_reason: bool = False) -> dict[str, Any]:
        # One immutable snapshot: the generation number, the LLM projection
        # and the revision fields always describe the same swap.
        # ``include_error_reason`` is the browser workbench's opt-in: the
        # managed surface keeps its exact document, so the reason rides
        # along only when the caller asks for the browser projection.
        generation = self._generation
        llm = generation.llm.public()
        with self._status_lock:
            state = self._state
            error = self._error
            error_reason = self._error_reason
            progress = dict(self._progress) if self._progress is not None else None
        updating = self.is_updating()
        if state is None:
            if generation.revision is None or not generation.terms_ready:
                state = "unready"
            elif generation.knowledge_ready:
                state = "ready"
            else:
                state = "ready_terms_only"
        payload: dict[str, Any] = {
            "state": state,
            "revision": generation.revision,
            "terms_ready": generation.terms_ready,
            "knowledge_ready": generation.knowledge_ready,
            "source_game_version": generation.source_game_version,
            "pinned_commit": generation.pinned_commit,
            "generation": generation.number,
            "llm": llm,
            "error": error,
            "updating": updating,
            "progress": progress,
            "terms_schema_version": TERMS_SCHEMA_VERSION,
            "min_readable_terms_schema": MIN_READABLE_TERMS_SCHEMA,
        }
        if include_error_reason:
            payload["error_reason"] = error_reason
        return payload

    def request_update(
        self,
        *,
        force: bool = False,
        base_url_prefix: str | None = None,
        protected_revisions: Iterable[str] | None = None,
    ) -> bool:
        """Start a background update. ``False`` when one is already running."""
        with self._update_lock:
            if self.is_updating():
                return False
            adopt: ActiveRevision | None = None
            if not force:
                pointer = self.layout.read_active()
                pinned = pinned_source_commit()
                generation = self._generation
                if pointer is not None and pointer.pinned_commit == pinned:
                    if (
                        generation.revision == pointer.revision
                        and generation.terms_ready
                        and generation.terms_builder_current
                        and generation.knowledge_ready
                        and generation.knowledge_builder_current
                    ):
                        # Already complete on the pinned source with the
                        # current terms and knowledge builders: report ready
                        # instead of downloading the same tree again. A
                        # terms-only generation falls through: the knowledge
                        # base is still missing and update_revision reuses the
                        # validated dictionary instead of rebuilding it. A
                        # readable dictionary or knowledge base from an older
                        # builder falls through as well: it keeps serving
                        # until the rebuild publishes, but a plain update must
                        # not report it as current.
                        self._set_status(state="ready", error=None, progress=None)
                        return True
                    if (
                        pointer.terms
                        and pointer.knowledge
                        and (
                            generation.revision != pointer.revision
                            or not generation.knowledge_ready
                        )
                    ):
                        # Another instance already published a complete
                        # revision for this pinned source (or completed the
                        # knowledge base of this one). Adopt what is on disk
                        # instead of rebuilding over it - and never mix this
                        # process's readiness for another revision into that
                        # judgement.
                        adopt = pointer
            self._cancel_event = threading.Event()
            thread = threading.Thread(
                target=self._run_update,
                kwargs={
                    "base_url_prefix": base_url_prefix,
                    "protected_revisions": protected_revisions,
                    "cancel_event": self._cancel_event,
                    "force": force,
                    "adopt": adopt,
                },
                name="wuwaterm-local-update",
                daemon=True,
            )
            self._update_thread = thread
            if adopt is not None:
                # Neither a download nor a build is known to be needed yet:
                # the live generation keeps its computed state until the
                # adoption probe resolves.
                self._set_status(state=None, error=None, progress=None)
            else:
                self._set_status(
                    state="downloading",
                    error=None,
                    progress={"stage": "downloading"},
                )
            thread.start()
            return True

    def _on_update_progress(self, stage: str, fields: Mapping[str, Any]) -> None:
        self._set_status(
            state=stage,
            error=None,
            progress={"stage": stage, **dict(fields)},
        )

    @staticmethod
    def _safe_error(exc: BaseException) -> str:
        if isinstance(exc, LocalDataError):
            text = str(exc).strip()
        else:
            # A download failure's own message may quote a URL, an upstream
            # response or a local path. Render only the classification
            # data_source validated; everything unrecognized stays generic.
            text = describe_source_failure(exc) or (
                f"{type(exc).__name__}: local data operation failed"
            )
        return text[:300]

    def _discard_generation(self, generation: CoreGeneration) -> None:
        """Close a candidate generation that never became live."""
        _close_quietly(generation.term_service)
        _close_quietly(generation.knowledge_runtime)
        self._close_translator(generation.translator)

    def _restore_active_pointer(self, previous: ActiveRevision | None) -> None:
        """Put back the pointer a failed activation had replaced."""
        try:
            if previous is None:
                self.layout.active_path.unlink(missing_ok=True)
            else:
                self.layout.write_active(
                    previous.revision,
                    terms=previous.terms,
                    knowledge=previous.knowledge,
                    source_game_version=previous.source_game_version,
                    pinned_commit=previous.pinned_commit,
                )
        except Exception:  # noqa: BLE001 - rollback must not hide the original failure
            self._logger.warning("local active pointer rollback failed")

    def _activate_pointer(
        self,
        pointer: ActiveRevision,
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Load a prepared revision, publish it, and swap the live generation.

        The candidate generation is built and probed BEFORE ``active.json``
        moves, so a dictionary (or a knowledge base the pointer claims) that
        cannot be loaded leaves both the pointer and the live generation
        untouched. Once the pointer is written, a failed drain restores it:
        activation either fully happens or not at all.
        """
        with self._swap_lock:
            candidate = self._build_generation(
                pointer, self._generation.llm, self._generation.number
            )
            try:
                if not candidate.terms_ready:
                    raise LocalRuntimeError(
                        "the prepared dictionary could not be loaded"
                    )
                if pointer.knowledge and not candidate.knowledge_ready:
                    raise LocalRuntimeError(
                        "the prepared knowledge database could not be loaded"
                    )
                if cancel_event is not None and cancel_event.is_set():
                    raise UpdateCancelled("update cancelled before activation")
                if self._closed:
                    # Writing the pointer and rolling it back during shutdown
                    # is churn; the runtime cannot activate anything closed.
                    raise LocalRuntimeError("the local runtime is shutting down")
                previous = self.layout.read_active()
                self.layout.write_active(
                    pointer.revision,
                    terms=pointer.terms,
                    knowledge=pointer.knowledge,
                    source_game_version=pointer.source_game_version,
                    pinned_commit=pointer.pinned_commit,
                )
                try:
                    self._swap_generation_locked(
                        candidate,
                        close_terms=True,
                        close_knowledge=True,
                        close_translator=True,
                    )
                except BaseException:
                    self._restore_active_pointer(previous)
                    raise
            except BaseException:
                self._discard_generation(candidate)
                raise
        self._set_status(state=None)

    def _run_update(
        self,
        *,
        base_url_prefix: str | None,
        protected_revisions: Iterable[str] | None,
        cancel_event: threading.Event,
        force: bool = False,
        adopt: ActiveRevision | None = None,
    ) -> None:
        try:
            if adopt is not None:
                if cancel_event.is_set():
                    raise UpdateCancelled("update cancelled")
                try:
                    adopted = self.reload_from_disk(expected=adopt)
                except Exception as exc:  # noqa: BLE001 - fall back to a rebuild
                    self._logger.info(
                        "adopting the published revision failed error=%s",
                        type(exc).__name__,
                    )
                else:
                    if (
                        adopted.terms_builder_current
                        and adopted.knowledge_builder_current
                    ):
                        return
                    # The adopted revision is readable but was built by an
                    # older terms or knowledge builder. Adoption must not
                    # report it as up to date: fall through to the rebuild
                    # below, which reuses its validated source and, when it is
                    # still current, its dictionary.
                    self._logger.info(
                        "adopted revision uses a stale builder; rebuilding it"
                    )
            update_revision(
                self.layout,
                base_url_prefix=base_url_prefix,
                protected_revisions=protected_revisions,
                cancel_event=cancel_event,
                on_progress=self._on_update_progress,
                force=force,
                activate=lambda pointer: self._activate_pointer(
                    pointer, cancel_event=cancel_event
                ),
            )
        except UpdateCancelled:
            self._set_status(state="cancelled", error=None, progress=None)
            return
        except Exception as exc:  # noqa: BLE001 - reported through the status document
            if cancel_event.is_set():
                # The downloader wraps an exception raised by the progress
                # callback, so a cancellation can arrive as a DataSourceError.
                self._set_status(state="cancelled", error=None, progress=None)
                return
            # One classification for both sinks: a retry replaces the status,
            # so the reason must already be in the log, and neither sink ever
            # receives the exception's own message.
            safe_error = self._safe_error(exc)
            self._logger.warning(
                "local data update failed error=%s", safe_error
            )
            self._set_status(
                state="error",
                error=safe_error,
                # The structured classification travels beside the rendered
                # text, computed from the exception's validated fields - the
                # English rendering is never parsed back into a reason, and
                # a LocalDataError or an unknown failure simply has none.
                error_reason=source_failure_reason(exc),
                progress=None,
            )

    def cancel_update(self) -> bool:
        if not self.is_updating():
            return False
        self._cancel_event.set()
        return True

    def import_terms(
        self, path: str, *, protected_revisions: Iterable[str] | None = None
    ) -> MaterializedRevision:
        """Validate, copy and activate one external terms database."""
        if self.is_updating():
            raise LocalDataBusyError("a local data update is in progress")
        return import_terms_database(
            self.layout,
            path,
            protected_revisions=protected_revisions,
            activate=self._activate_pointer,
        )

    # -- Lifecycle --------------------------------------------------------

    def request_shutdown(self) -> None:
        self.cancel_update()
        self._shutdown.set()

    def shutdown_requested(self) -> bool:
        return self._shutdown.is_set()

    def close(self) -> None:
        """Stop the update and close the generation this runtime owns."""
        self._closed = True
        self.cancel_update()
        thread = self._update_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        self._shutdown.set()
        with self._swap_lock:
            generation = self._generation
            _close_quietly(generation.term_service)
            _close_quietly(generation.knowledge_runtime)
            self._close_translator(generation.translator)


class LocalRuntimeMiddleware:
    """Count in-flight requests so a hot swap can drain before closing.

    Requests to ``/v1/local/*`` are deliberately not counted: the control
    request that asks for an import or a configuration swap would otherwise
    wait for itself to finish.
    """

    def __init__(self, app, runtime: LocalRuntime) -> None:
        self.app = app
        self.runtime = runtime

    async def __call__(self, scope, receive, send) -> None:
        path = str(scope.get("path", ""))
        if scope["type"] != "http" or path == _LOCAL_CONTROL_PREFIX or path.startswith(
            f"{_LOCAL_CONTROL_PREFIX}/"
        ):
            await self.app(scope, receive, send)
            return
        acquired = [False]
        try:
            await anyio.to_thread.run_sync(self.runtime._acquire, acquired)
        except LocalRuntimeBusyError:
            if acquired[0]:
                self.runtime.release()
            await _send_runtime_busy(send, scope)
            return
        except BaseException:
            if acquired[0]:
                self.runtime.release()
            raise
        try:
            await self.app(scope, receive, send)
        finally:
            self.runtime.release()


def effective_llm_config(app) -> LlmRuntimeConfig | None:
    """The live managed LLM config, or ``None`` outside managed mode.

    ``None`` keeps the pre-existing environment-driven behaviour of a normal
    deployment; a managed runtime always returns an explicit value (possibly
    the empty "not configured" one), so a hot update is visible immediately to
    every route that asks about model availability.
    """
    runtime = getattr(app.state, "local_runtime", None)
    if runtime is None:
        return None
    return runtime.llm_config


async def _send_runtime_busy(send, scope) -> None:
    """Answer 503 in the standard envelope when a swap cannot admit a request.

    This layer sits outside the routing app's exception handlers, so it cannot
    raise: it writes the same document the handlers would have written.
    """
    request_id = ""
    state = scope.get("state")
    if isinstance(state, dict):
        request_id = str(state.get("request_id") or "")
    body = json.dumps(
        error_body(
            ERROR_INTERNAL,
            "the local runtime is switching data and did not settle",
            request_id,
        )
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 503,
            "headers": [
                (b"content-type", b"application/json"),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
