"""Environment-driven settings for the HTTP adapter.

Every knob is read once at startup. Serve-only values are parsed leniently
here because every operator subcommand constructs these settings; the serve
path validates their retained raw forms strictly before producing any side
effect. Invalid values are reported without echoing the raw value (it may
contain a secret).
"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import MISSING, dataclass, field, fields
from pathlib import Path
from typing import Any, TypeVar


class ApiConfigError(ValueError):
    """Raised when the environment cannot produce a usable configuration."""


def validate_loopback_bind(value: str) -> str:
    """Return ``value`` if it is a numeric loopback address, else raise.

    This API is a single-owner surface that must never listen where a remote
    host can reach it. The bind is therefore required to be a numeric loopback
    literal (``127.0.0.1``, any ``127.0.0.0/8`` address, or ``::1``). Refused:

    * ``0.0.0.0`` and ``::`` — every interface, the exact exposure hazard;
    * any routable address — a public or LAN interface;
    * any hostname, including ``localhost`` — it is not numeric and could
      resolve, now or later by DNS the operator does not control, to a
      non-loopback interface. Only an address that is loopback by inspection,
      never by resolution, is accepted.

    The offending value is not echoed: settings never reflect a raw environment
    value back, and the fix is the same regardless of what was set. The returned
    value is the NORMALIZED literal (``str(address)``) so the accepted value is
    the one that actually binds: brackets are URL syntax, not host syntax, and
    ``uvicorn.run(host="[::1]")`` raises at bind time, so ``[::1]`` is returned
    as ``::1`` and surrounding whitespace is dropped.
    """
    candidate = (value or "").strip()
    host = (
        candidate[1:-1]
        if candidate.startswith("[") and candidate.endswith("]")
        else candidate
    )
    if "%" in host:
        # A zone id is accepted by ipaddress (``::1%does-not-exist`` parses AND
        # reports is_loopback), but the scope is not validated here and
        # getaddrinfo fails on a nonexistent one — which would escape as a raw
        # socket error instead of this module's ApiConfigError -> exit 2. The
        # loopback interface needs no scope, so refuse the whole class rather
        # than try to resolve it.
        raise ApiConfigError(
            "the API bind must be a plain numeric loopback address without a "
            "zone id, such as 127.0.0.1 or ::1"
        )
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise ApiConfigError(
            "the API bind must be a numeric loopback address such as "
            "127.0.0.1 or ::1"
        ) from None
    if not address.is_loopback:
        raise ApiConfigError(
            "the API bind must be a loopback address such as 127.0.0.1 or ::1; "
            "binding any other interface would expose this single-owner surface"
        )
    return str(address)


LOG_LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")


def validate_log_level(value: str) -> str:
    """Return the normalized level name, else raise ApiConfigError.

    Only the five standard names are accepted. ``uvicorn``'s own ``--log-level``
    additionally understands ``trace``, which is not a level the standard
    library can be configured with, so accepting it here would mean a value
    that starts the server and then fails when the first record is emitted.

    Like every other setting in this module the offending value is not echoed;
    the fix is the same whatever was set, and an environment value can carry
    material that does not belong in a startup error.
    """
    candidate = (value or "").strip().upper()
    if candidate not in LOG_LEVELS:
        raise ApiConfigError(
            "the API log level must be one of " + ", ".join(LOG_LEVELS)
        )
    return candidate


MIN_PORT = 1
MAX_PORT = 65535


def validate_managed_port(value: int) -> int:
    """Return ``value`` for a managed bind, which may ask for port 0.

    A desktop parent launches Core on an ephemeral loopback port and reads the
    actual number from the readiness handshake, so 0 is meaningful here where
    the ordinary ``serve`` path deliberately refuses it.
    """
    if not 0 <= value <= MAX_PORT:
        raise ApiConfigError(f"the API port must be between 0 and {MAX_PORT}")
    return value


def validate_port(value: int) -> int:
    """Return ``value`` if it is a usable TCP port, else raise ApiConfigError.

    ``WUWATERM_API_PORT`` is range-checked on the serve path; the ``--port``
    override used to skip that check entirely and go straight to uvicorn, so
    ``--port 999999`` and ``--port -1`` reached the socket layer and escaped as
    a raw error instead of a config error, and ``--port 0`` was silently
    discarded by an ``or`` that treats it as "unset". The override now goes
    through the same range, so every route into the port setting agrees and
    0 is REFUSED explicitly rather than ignored: an operator who asks for an
    ephemeral port is asking for an address the client cannot be configured
    for, and answering "no" is better than answering 8788.
    """
    if not MIN_PORT <= value <= MAX_PORT:
        raise ApiConfigError(
            f"the API port must be between {MIN_PORT} and {MAX_PORT}"
        )
    return value


DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 8788
DEFAULT_LOG_LEVEL = "INFO"
# Off by default: a prometheus scraper is a local monitoring decision, and an
# endpoint that is only ever reachable from loopback is still an endpoint the
# operator did not ask for.
DEFAULT_METRICS_ENABLED = False
DEFAULT_DB_PATH = "data/terms.db"
# A sibling of the bot's state directory, never a child of it: the bot
# mounts the whole of state/ read-write.
DEFAULT_STATE_DIR = "state-api"
DEVICE_DB_FILENAME = "devices.db"

# Deliberately smaller than the bot's: the API is a single-owner surface and a
# lower ceiling keeps the documented worst-case LLM concurrency small.
DEFAULT_LLM_MAX_CONCURRENCY = 2
DEFAULT_LLM_MAX_TRANSIENT_RETRIES = 2
MIN_LLM_MAX_TRANSIENT_RETRIES = 0
MAX_LLM_MAX_TRANSIENT_RETRIES = 3
DEFAULT_LLM_CALLS_PER_MINUTE = 30
DEFAULT_LLM_TIMEOUT_SECONDS = 45.0
DEFAULT_RATE_LIMIT_PER_MINUTE = 30
# Authentication probes have their own per-verified-device budget. Browser
# page and asset loads must not consume the business request allowance.
DEFAULT_AUTH_STATUS_RATE_LIMIT_PER_MINUTE = 120
DEFAULT_MAX_BODY_BYTES = 64 * 1024
DEFAULT_REQUEST_TIMEOUT_SECONDS = 90.0
DEFAULT_TRANSLATION_CACHE_MAX_ENTRIES = 256
MIN_TRANSLATION_CACHE_MAX_ENTRIES = 0
MAX_TRANSLATION_CACHE_MAX_ENTRIES = 2048
DEFAULT_TRANSLATION_CACHE_TTL_SECONDS = 1800
MIN_TRANSLATION_CACHE_TTL_SECONDS = 1
MAX_TRANSLATION_CACHE_TTL_SECONDS = 86400
# Verifying a presented credential costs a deliberate ~16 MiB scrypt
# derivation, and it happens BEFORE any per-device limit can apply. Bound how
# many of those can run at once so an unauthenticated caller cannot turn the
# credential check itself into the load.
DEFAULT_AUTH_MAX_CONCURRENCY = 2


_TRUE_WORDS = frozenset({"1", "true", "yes", "on"})
_FALSE_WORDS = frozenset({"0", "false", "no", "off"})

RETIRED_WEB_ERROR_MESSAGE = (
    "WUWATERM_API_WEB_ENABLED is no longer supported: the legacy in-process "
    "Python Web UI has been retired from WuwaTerm Core; deploy the standalone "
    "My-Denia/WuwaTerm-Web product instead (or roll back to v0.16.0)"
)


def parse_bool(raw: str, default: bool) -> bool:
    """Parse a boolean setting, treating anything unrecognised as the default."""
    value = (raw or "").strip().lower()
    if value in _TRUE_WORDS:
        return True
    if value in _FALSE_WORDS:
        return False
    return default


def validate_metrics_enabled_setting(raw: str) -> None:
    """Fail closed on serve if the metrics switch holds an unknown word.

    ``from_env`` parses this leniently for the same reason it parses every other
    serve-only value leniently: it runs for ``device revoke`` too, and a typo in
    an observability knob must never block credential revocation. The strict
    parse runs in ``create_app``, the one constructor every serving path goes
    through: anything that is not one of the recognised words is refused there
    instead of silently rendering as "off", because an operator who wrote
    ``enabled`` would otherwise get a 404 on every scrape and go looking for a
    network fault. An empty value means "not configured" and stays off. The raw
    value is never echoed.
    """
    candidate = (raw or "").strip().lower()
    if not candidate or candidate in _TRUE_WORDS or candidate in _FALSE_WORDS:
        return
    raise ApiConfigError(
        "WUWATERM_API_METRICS_ENABLED must be one of "
        + ", ".join(sorted(_TRUE_WORDS | _FALSE_WORDS))
        + " (or empty to keep /metrics disabled)"
    )


def validate_retired_web_setting(raw: str) -> None:
    """Fail closed on serve if a legacy env file asks to enable in-process Web.

    Existing `.env` templates explicitly carried ``WUWATERM_API_WEB_ENABLED=0``
    (or blank/unset), so falsey and empty values are silently ignored to keep
    in-place upgrades smooth. Any truthy or unrecognised non-empty value fails
    closed without echoing the raw value so an operator never gets silent
    degradation into an API without the web UI they expected.
    """
    value = (raw or "").strip()
    if not value or value.lower() in _FALSE_WORDS:
        return
    raise ApiConfigError(RETIRED_WEB_ERROR_MESSAGE)


_Number = TypeVar("_Number", int, float)


def _numeric(default: _Number, minimum: _Number, maximum: _Number) -> _Number:
    return field(default=default, metadata={"bounds": (minimum, maximum)})


@dataclass(frozen=True)
class _NumericSetting:
    attribute: str
    default: int | float
    minimum: int | float
    maximum: int | float

    @property
    def env(self) -> str:
        return "WUWATERM_API_" + self.attribute.upper()

    def parse(self, raw: str) -> int | float:
        if not raw:
            return self.default
        convert = type(self.default)
        try:
            value = convert(raw)
        except ValueError:
            expected = "an integer" if convert is int else "a number"
            raise ApiConfigError(f"{self.env} must be {expected}") from None
        if not self.minimum <= value <= self.maximum:
            raise ApiConfigError(
                f"{self.env} must be between {self.minimum} and {self.maximum}"
            )
        return value


def _env_path(name: str, default: str) -> Path:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return Path(default)
    return Path(raw.strip())


@dataclass(frozen=True)
class _ServeNumericRaw:
    """Raw numeric environment forms retained for strict serve validation."""

    port: str = ""
    llm_timeout_seconds: str = ""
    llm_max_concurrency: str = ""
    llm_max_transient_retries: str = ""
    llm_calls_per_minute: str = ""
    rate_limit_per_minute: str = ""
    max_body_bytes: str = ""
    request_timeout_seconds: str = ""
    auth_max_concurrency: str = ""
    translation_cache_max_entries: str = ""
    translation_cache_ttl_seconds: str = ""


@dataclass(frozen=True)
class ApiSettings:
    db_path: Path
    device_db_path: Path
    knowledge_db_path: Path | None = None
    # False when an operator named the store explicitly. Only the default
    # layout can have inherited the pre-move path, so only the default layout
    # is checked for one.
    device_db_is_default: bool = True
    bind: str = DEFAULT_BIND
    port: int = _numeric(DEFAULT_PORT, MIN_PORT, MAX_PORT)
    llm_timeout_seconds: float = _numeric(DEFAULT_LLM_TIMEOUT_SECONDS, 0.1, 300.0)
    llm_max_concurrency: int = _numeric(DEFAULT_LLM_MAX_CONCURRENCY, 1, 64)
    llm_max_transient_retries: int = _numeric(
        DEFAULT_LLM_MAX_TRANSIENT_RETRIES,
        MIN_LLM_MAX_TRANSIENT_RETRIES,
        MAX_LLM_MAX_TRANSIENT_RETRIES,
    )
    llm_calls_per_minute: int = _numeric(DEFAULT_LLM_CALLS_PER_MINUTE, 1, 10000)
    rate_limit_per_minute: int = _numeric(DEFAULT_RATE_LIMIT_PER_MINUTE, 1, 10000)
    max_body_bytes: int = _numeric(DEFAULT_MAX_BODY_BYTES, 64, 1024 * 1024)
    request_timeout_seconds: float = _numeric(
        DEFAULT_REQUEST_TIMEOUT_SECONDS,
        1.0,
        600.0,
    )
    auth_max_concurrency: int = _numeric(DEFAULT_AUTH_MAX_CONCURRENCY, 1, 64)
    translation_cache_max_entries: int = _numeric(
        DEFAULT_TRANSLATION_CACHE_MAX_ENTRIES,
        MIN_TRANSLATION_CACHE_MAX_ENTRIES,
        MAX_TRANSLATION_CACHE_MAX_ENTRIES,
    )
    translation_cache_ttl_seconds: int = _numeric(
        DEFAULT_TRANSLATION_CACHE_TTL_SECONDS,
        MIN_TRANSLATION_CACHE_TTL_SECONDS,
        MAX_TRANSLATION_CACHE_TTL_SECONDS,
    )
    # Every operator command constructs ApiSettings, so these serve-only raw
    # values cannot be validated until `_serve`. Keep them immutable and out of
    # repr/equality: raw environment input must not leak or change value
    # semantics merely because validation was deferred.
    _serve_numeric_raw: _ServeNumericRaw = field(
        default_factory=_ServeNumericRaw, repr=False, compare=False
    )
    log_level: str = DEFAULT_LOG_LEVEL
    # Whether GET /metrics answers at all. Parsed leniently in from_env and
    # validated strictly on the serve path (see
    # validate_metrics_enabled_setting), so a typo cannot block `device revoke`.
    metrics_enabled: bool = DEFAULT_METRICS_ENABLED
    # Retained raw so serve/create_app can fail closed on a word neither the
    # true nor the false vocabulary recognises, without blocking operator
    # commands such as `device revoke`.
    metrics_enabled_raw: str = field(default="", repr=False, compare=False)
    # Retained raw so serve/create_app can fail closed if an old .env still
    # tries to turn on the retired in-process Python Web UI, without blocking
    # operator commands such as `device revoke`.
    retired_web_enabled_raw: str = field(default="", repr=False, compare=False)

    @classmethod
    def from_env(cls) -> "ApiSettings":
        state_dir = _env_path("WUWATERM_API_STATE_DIR", DEFAULT_STATE_DIR)
        device_db = os.getenv("WUWATERM_API_DEVICE_DB_PATH")
        terms_db_path = _env_path("WUWATERM_DB_PATH", DEFAULT_DB_PATH)
        knowledge_db = os.getenv("WUWATERM_API_KNOWLEDGE_DB_PATH")
        # The companion knowledge database is on by default: an unset
        # variable resolves to a `knowledge.db` beside `terms.db`, so a
        # Compose deployment reads `/app/data/knowledge.db` and a source
        # deployment reads the sibling of its dictionary. An explicitly
        # empty value, or off/none/disabled in any case, keeps the old
        # dictionary-only choice some existing `.env` files already made.
        # A missing or revision-mismatched file still degrades safely in
        # KnowledgeRuntime; naming the default path never blocks startup.
        if knowledge_db is None:
            knowledge_db_path: Path | None = terms_db_path.with_name(
                "knowledge.db"
            )
        elif knowledge_db.strip().lower() in ("", "off", "none", "disabled"):
            knowledge_db_path = None
        else:
            knowledge_db_path = Path(knowledge_db.strip())
        numeric_raw: dict[str, str] = {}
        numeric: dict[str, Any] = {}
        for spec in _NUMERIC_SETTINGS:
            raw = os.getenv(spec.env, "").strip()
            numeric_raw[spec.attribute] = raw
            try:
                numeric[spec.attribute] = spec.parse(raw)
            except ApiConfigError:
                # Operator commands must still work with invalid serve settings.
                # Omit the argument so the dataclass supplies its default.
                continue
        return cls(
            db_path=terms_db_path,
            device_db_path=(
                Path(device_db.strip())
                if device_db and device_db.strip()
                else state_dir / DEVICE_DB_FILENAME
            ),
            knowledge_db_path=knowledge_db_path,
            device_db_is_default=not (device_db and device_db.strip()),
            # Deliberately NOT validated here. from_env() is called by EVERY
            # subcommand, including `device revoke` — gating credential
            # revocation on serve-time network configuration would mean a
            # mistyped bind blocks the one operation that must always work. The
            # loopback guard is applied on the serve path, where a socket is
            # actually bound; see validate_loopback_bind and cli._serve.
            bind=(os.getenv("WUWATERM_API_BIND") or DEFAULT_BIND).strip()
            or DEFAULT_BIND,
            **numeric,
            _serve_numeric_raw=_ServeNumericRaw(**numeric_raw),
            # Carried raw for the same reason as `bind`, and validated in the
            # same place: from_env() runs for EVERY subcommand, so a typo in a
            # serve-time knob must not be able to block `device revoke`. See
            # validate_log_level and cli._serve.
            log_level=(
                os.getenv("WUWATERM_API_LOG_LEVEL") or DEFAULT_LOG_LEVEL
            ).strip()
            or DEFAULT_LOG_LEVEL,
            retired_web_enabled_raw=(
                os.getenv("WUWATERM_API_WEB_ENABLED") or ""
            ).strip(),
            metrics_enabled=parse_bool(
                os.getenv("WUWATERM_API_METRICS_ENABLED") or "",
                DEFAULT_METRICS_ENABLED,
            ),
            metrics_enabled_raw=(
                os.getenv("WUWATERM_API_METRICS_ENABLED") or ""
            ).strip(),
        )


# Keep the original error priority: integers first, then timeouts in field order.
_NUMERIC_SETTINGS = sorted(
    (
        _NumericSetting(item.name, item.default, *item.metadata["bounds"])
        for item in fields(ApiSettings)
        if "bounds" in item.metadata and item.default is not MISSING
    ),
    key=lambda spec: isinstance(spec.default, float),
)


def validate_serve_numeric_settings(settings: ApiSettings) -> None:
    """Strictly validate raw numeric settings on the only path that serves."""
    for spec in _NUMERIC_SETTINGS:
        spec.parse(getattr(settings._serve_numeric_raw, spec.attribute))
