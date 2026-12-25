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
  the live LLM configuration, hot swapping, and the background data update.
* middleware that pins a generation for ordinary requests. Document
  translations acquire a generation for each pending unit.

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
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
    local_update_diagnostic,
    pinned_source_commit,
    provider_profile_for_preset,
    source_failure_reason,
    source_manifest_is_current,
    terms_database_is_current_build,
    update_revision,
)

from .auth import SCOPE_META, SCOPE_TRANSLATE, Device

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


@dataclass(frozen=True, eq=False)
class CoreGeneration:
    """One immutable set of open resources a swap replaces as a unit.

    ``number`` and ``llm`` belong to the same value as the dictionary handle:
    a reader takes one snapshot and cannot see a new generation number beside
    an old model configuration (or an old revision beside a new number). Two
    generations are never equal: holds are counted per generation.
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
    # False when the revision's HTTP download record (.wuwaterm-source.json)
    # lacks files required by the current manifest; True when complete or when
    # no HTTP download record exists (imports, offline/cleaned sources).
    source_manifest_current: bool
    source_game_version: str | None
    pinned_commit: str | None
    number: int
    llm: LlmConfigState

    @property
    def llm_config(self) -> LlmRuntimeConfig:
        return self.llm.config


def _close_quietly(resource: Any) -> None:
    closer = getattr(resource, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:  # noqa: BLE001 - closing never replaces a result
            pass


def _close_database(resource: Any) -> None:
    """Close a database owner without making the event loop wait for it.

    Closing takes the lock a lookup holds while it loads, and the worker thread
    of a cancelled request can still be inside one.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _close_quietly(resource)
    else:
        loop.run_in_executor(None, _close_quietly, resource)


def _consume_task_exception(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


def _consume_future_exception(future: Any) -> None:
    if not future.cancelled():
        future.exception()


class LocalRuntime:
    """The managed process's live generation, LLM config and data update.

    A swap only replaces the current generation and never waits for a request.
    Each request holds the generation that was current when it arrived, this
    runtime holds the current one, and a generation is closed when its last
    holder lets go. A model configuration swap keeps the dictionary and
    knowledge handles, so two generations can share them: they close with the
    last generation that refers to them.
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
        # Serializes swaps, building the candidate included. A request never
        # takes it.
        self._swap_lock = threading.Lock()
        self._closed = False
        # Guards the current generation and the holds, for a few instructions
        # at a time.
        self._holds_lock = threading.Lock()
        initial_llm = LlmConfigState(
            llm_config or empty_llm_config(), provider_preset
        )
        # Monotonic process generation: bumped once per successful live swap
        # (data activation or LLM configuration), so a client can tell a
        # refreshed page from a stale one without diffing the whole status.
        self._generation = self._build_generation(
            self.layout.read_active(), initial_llm, 0
        )
        self._holds: Counter[CoreGeneration] = Counter({self._generation: 1})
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

    # -- Construction -----------------------------------------------------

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
            source_manifest_current = True
            if terms_ready:
                try:
                    kb_status = knowledge_runtime.status(term_service)
                    knowledge_ready = kb_status.available
                    knowledge_builder_current = (
                        kb_status.available and not kb_status.builder_mismatches
                    )
                except Exception:  # noqa: BLE001 - unreadable companion degrades safely
                    knowledge_ready = False
                if pointer is not None:
                    source_manifest_current = source_manifest_is_current(
                        self.layout, pointer.revision
                    )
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
            source_manifest_current=source_manifest_current,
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

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    # -- Holding and swapping generations ---------------------------------

    def acquire(self) -> CoreGeneration:
        """Hold the current generation; pair with :meth:`release`."""
        with self._holds_lock:
            self._holds[self._generation] += 1
            return self._generation

    def release(self, generation: CoreGeneration) -> None:
        """Let go of a generation; the last holder closes what only it used."""
        with self._holds_lock:
            self._holds[generation] -= 1
            if self._holds[generation]:
                return
            del self._holds[generation]
            data_in_use = any(
                other.term_service is generation.term_service for other in self._holds
            )
        if not data_in_use:
            _close_database(generation.term_service)
            _close_database(generation.knowledge_runtime)
        self._close_translator(generation.translator)

    @contextmanager
    def _swapping(self) -> Iterator[None]:
        """One swap at a time, and none once the runtime is closing.

        Nothing after this check can refuse the swap itself, so a caller may
        move ``active.json`` first and never has to move it back.
        """
        with self._swap_lock:
            if self._closed:
                raise LocalRuntimeError("the local runtime is shutting down")
            yield

    def _swap(self, generation: CoreGeneration) -> CoreGeneration:
        """Serve new requests from ``generation``, inside :meth:`_swapping`."""
        with self._holds_lock:
            previous = self._generation
            generation = replace(generation, number=previous.number + 1)
            self._generation = generation
            self._holds[generation] = 1
        self.release(previous)
        return generation

    def _close_translator(self, translator: SentenceTranslator) -> None:
        """Close a retired translator without leaving its HTTP client open."""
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
        with self._swapping():
            pointer = self.layout.read_active()
            if expected is not None and pointer != expected:
                raise LocalRuntimeError(
                    "the active revision changed before it could be adopted"
                )
            if pointer is None:
                raise LocalRuntimeError("there is no active revision to load")
            generation = self._swap(self._build_candidate(pointer))
        self._set_status(state=None)
        return generation

    def _build_candidate(self, pointer: ActiveRevision) -> CoreGeneration:
        """Open a revision for a swap, or refuse one that cannot be read."""
        candidate = self._build_generation(
            pointer, self._generation.llm, self._generation.number
        )
        if not candidate.terms_ready:
            refusal = "the prepared dictionary could not be loaded"
        elif pointer.knowledge and not candidate.knowledge_ready:
            refusal = "the prepared knowledge database could not be loaded"
        else:
            return candidate
        self._discard_generation(candidate)
        raise LocalRuntimeError(refusal)

    # -- LLM configuration ------------------------------------------------

    @property
    def llm_config(self) -> LlmRuntimeConfig:
        return self._generation.llm_config

    def update_llm_config(self, mapping: Mapping[str, Any]) -> dict[str, Any]:
        """Merge, rebuild the translator, and serve new requests with both.

        Only the translator is replaced: the dictionary and knowledge runtime
        are shared with the previous generation, and requests already running
        keep the configuration they started with. The key is kept in memory
        only.
        """
        with self._swapping():
            generation = self._generation
            merged = merge_llm_config(generation.llm, mapping)
            translator = self._make_translator(
                generation.term_service,
                generation.knowledge_runtime,
                generation.terms_db,
                merged.config,
                merged.provider_preset,
            )
            # One snapshot carries the new translator AND the model
            # configuration: a status poll cannot see the new generation
            # number beside the old ``llm``.
            self._swap(replace(generation, translator=translator, llm=merged))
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

    @staticmethod
    def _is_generation_current(
        generation: CoreGeneration, *, pinned: str
    ) -> bool:
        """Whether ``generation`` already matches the pinned source and builders."""
        return (
            generation.pinned_commit == pinned
            and generation.terms_ready
            and generation.terms_builder_current
            and generation.knowledge_ready
            and generation.knowledge_builder_current
            and generation.source_manifest_current
        )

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
            "data_current": self._is_generation_current(
                generation, pinned=pinned_source_commit()
            ),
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
                        and self._is_generation_current(
                            generation, pinned=pinned
                        )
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

    def _activate_pointer(
        self,
        pointer: ActiveRevision,
        *,
        cancel_event: threading.Event | None = None,
    ) -> set[str]:
        """Load a prepared revision, publish it, and swap the live generation.

        The candidate generation is built and probed BEFORE ``active.json``
        moves, so a dictionary (or a knowledge base the pointer claims) that
        cannot be loaded leaves both the pointer and the live generation
        untouched. Returns the revisions running requests still read, which
        the cleanup after an activation must not delete.
        """
        with self._swapping():
            candidate = self._build_candidate(pointer)
            try:
                if cancel_event is not None and cancel_event.is_set():
                    raise UpdateCancelled("update cancelled before activation")
                self.layout.write_active(
                    pointer.revision,
                    terms=pointer.terms,
                    knowledge=pointer.knowledge,
                    source_game_version=pointer.source_game_version,
                    pinned_commit=pointer.pinned_commit,
                )
            except BaseException:
                self._discard_generation(candidate)
                raise
            self._swap(candidate)
        self._set_status(state=None)
        with self._holds_lock:
            return {held.revision for held in self._holds if held.revision}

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
                    if self._is_generation_current(
                        adopted, pinned=pinned_source_commit()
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
            safe_error = self._safe_error(exc)
            reason = source_failure_reason(exc)
            self._logger.warning(
                "local data update failed error=%s",
                safe_error if reason else local_update_diagnostic(exc),
            )
            self._set_status(
                state="error",
                error=safe_error,
                # The structured classification travels beside the rendered
                # text, computed from the exception's validated fields - the
                # English rendering is never parsed back into a reason, and
                # a LocalDataError or an unknown failure simply has none.
                error_reason=reason,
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
        """Stop the update and let go of the current generation.

        The server has stopped by now, so this is the last hold and the handles
        close before this returns.
        """
        self.cancel_update()
        thread = self._update_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        self._shutdown.set()
        with self._swap_lock:
            if not self._closed:
                self._closed = True
                self.release(self._generation)


class LocalRuntimeMiddleware:
    """Pin a generation for ordinary requests, never for document streams.

    The generation is held until the response is complete and is what
    :func:`~wuwaterm_api.dependencies.core_services` answers with, so a swap in
    between can neither close it nor mix two of them in one request.

    ``/v1/local/*`` drives the runtime itself and holds nothing: an import would
    otherwise count as a reader of the revision it replaces.
    """

    def __init__(self, app, runtime: LocalRuntime) -> None:
        self.app = app
        self.runtime = runtime

    async def __call__(self, scope, receive, send) -> None:
        if (
            scope["type"] != "http"
            or scope["path"].startswith(f"{_LOCAL_CONTROL_PREFIX}/")
            or "document_device" in scope.get("state", {})
        ):
            await self.app(scope, receive, send)
            return
        generation = self.runtime.acquire()
        scope.setdefault("state", {})["core_generation"] = generation
        try:
            await self.app(scope, receive, send)
        finally:
            self.runtime.release(generation)
