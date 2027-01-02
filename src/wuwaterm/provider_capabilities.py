"""Built-in provider profiles and reasoning effort wire mapping.

Each provider profile declares how a configured reasoning mode maps onto
top-level chat-completion JSON fields without runtime probing or custom DSLs:

* ``deepseek`` / ``openai_compatible_deepseek``: DeepSeek ``thinking`` plus
  ``reasoning_effort`` (``disabled`` -> ``{"thinking": {"type": "disabled"}}``,
  ``low`` -> ``low``, ``medium``/``high`` -> ``high``, ``omit`` -> no fields).
* ``openai`` / ``openai_reasoning``: OpenAI ``reasoning_effort`` (``low``,
  ``medium``, ``high``; ``disabled`` and ``omit`` send no reasoning fields).
* ``omit_all``: never sends reasoning fields.
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Container
from dataclasses import dataclass
from typing import Any, Literal

LOGGER = logging.getLogger(__name__)

ConcreteThinkingMode = Literal["disabled", "low", "medium", "high", "omit"]
ThinkingProtocol = Literal[
    "deepseek_thinking_and_reasoning_effort",
    "openai_reasoning_effort",
    "omit_all",
]

PROVIDER_PROFILE_ENV = "WUWATERM_PROVIDER_PROFILE"
CONCRETE_THINKING_MODES: tuple[ConcreteThinkingMode, ...] = (
    "disabled", "low", "medium", "high", "omit",
)
_CONCRETE_BY_VALUE: dict[str, ConcreteThinkingMode] = {
    mode: mode for mode in CONCRETE_THINKING_MODES
}
_THINKING_PROTOCOLS = frozenset(
    {"deepseek_thinking_and_reasoning_effort", "openai_reasoning_effort", "omit_all"}
)
_KNOWN_WIRE_EFFORTS = frozenset({"disabled", "none", "off", "low", "medium", "high", "omit"})


def parse_concrete_thinking_mode(raw: str) -> ConcreteThinkingMode | None:
    """Parse a configured thinking mode string, or return ``None`` if unknown."""
    return _CONCRETE_BY_VALUE.get(raw.strip())


def _redact_token(value: str | None, allowed: Container[str]) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        return "custom"
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned in allowed:
        return cleaned
    digest = hashlib.sha256(cleaned.encode("utf-8", errors="surrogatepass")).hexdigest()[:8]
    return f"custom:{digest}"


def redact_effective_effort(value: str | None) -> str | None:
    """Return a bounded, non-sensitive effort token for logs and telemetry."""
    return _redact_token(value, _KNOWN_WIRE_EFFORTS)


def redact_provider_profile_name(name: str | None) -> str | None:
    """Return a bounded, non-sensitive profile identifier for logs and telemetry."""
    return _redact_token(name, BUILTIN_PROVIDER_PROFILES)


@dataclass(frozen=True)
class EffortResolution:
    """Result of mapping a requested thinking mode onto provider wire fields."""

    requested_effort: ConcreteThinkingMode
    effective_effort: str | None
    provider_profile: str
    extra_body: dict[str, Any]


@dataclass(frozen=True)
class ProviderProfile:
    """Wire protocol for sending reasoning controls to an OpenAI-compatible gateway."""

    name: str = "openai_compatible_deepseek"
    thinking_protocol: ThinkingProtocol = "deepseek_thinking_and_reasoning_effort"

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("provider profile name must be a non-empty string")
        try:
            self.name.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            raise ValueError("provider profile name must be valid UTF-8") from exc
        if self.thinking_protocol not in _THINKING_PROTOCOLS:
            raise ValueError(f"unknown thinking_protocol {self.thinking_protocol!r}")

    def resolve_effort(self, mode: ConcreteThinkingMode) -> EffortResolution:
        """Resolve ``mode`` into provider wire fields and queryable metadata."""
        if mode not in _CONCRETE_BY_VALUE:
            raise ValueError(f"unknown concrete thinking mode {mode!r}")
        if self.thinking_protocol == "omit_all" or mode == "omit":
            return EffortResolution(mode, None, self.name, {})
        if self.thinking_protocol == "deepseek_thinking_and_reasoning_effort":
            if mode == "disabled":
                return EffortResolution(
                    mode, "disabled", self.name, {"thinking": {"type": "disabled"}}
                )
            mapped = "low" if mode == "low" else "high"
            return EffortResolution(
                mode,
                mapped,
                self.name,
                {"thinking": {"type": "enabled"}, "reasoning_effort": mapped},
            )
        if mode == "disabled":
            return EffortResolution(mode, None, self.name, {})
        return EffortResolution(mode, mode, self.name, {"reasoning_effort": mode})

    def reasoning_extra_body(self, mode: ConcreteThinkingMode) -> dict[str, Any]:
        """Map a concrete thinking mode onto provider-specific JSON fields."""
        return self.resolve_effort(mode).extra_body

    def to_identity_dict(self) -> dict[str, Any]:
        """Stable identity dictionary for the translation cache key."""
        return {"name": self.name, "thinking_protocol": self.thinking_protocol}


DEFAULT_PROVIDER_PROFILE = ProviderProfile()
DEEPSEEK_PROVIDER_PROFILE = DEFAULT_PROVIDER_PROFILE
OPENAI_REASONING_PROVIDER_PROFILE = ProviderProfile(
    name="openai_reasoning", thinking_protocol="openai_reasoning_effort"
)
OMIT_ALL_PROVIDER_PROFILE = ProviderProfile(
    name="omit_all", thinking_protocol="omit_all"
)

BUILTIN_PROVIDER_PROFILES: dict[str, ProviderProfile] = {
    "openai_compatible_deepseek": DEEPSEEK_PROVIDER_PROFILE,
    "deepseek": DEEPSEEK_PROVIDER_PROFILE,
    "openai_reasoning": OPENAI_REASONING_PROVIDER_PROFILE,
    "openai": OPENAI_REASONING_PROVIDER_PROFILE,
    "omit_all": OMIT_ALL_PROVIDER_PROFILE,
}


def resolve_provider_profile_from_env(
    *, logger: logging.Logger | None = None
) -> ProviderProfile:
    """Resolve the active built-in ``ProviderProfile`` from ``WUWATERM_PROVIDER_PROFILE``."""
    raw_name = os.getenv(PROVIDER_PROFILE_ENV, "").strip()
    if not raw_name:
        return DEFAULT_PROVIDER_PROFILE
    if (profile := BUILTIN_PROVIDER_PROFILES.get(raw_name)) is not None:
        return profile
    (LOGGER if logger is None else logger).warning(
        "unknown %s; using %s", PROVIDER_PROFILE_ENV, DEFAULT_PROVIDER_PROFILE.name
    )
    return DEFAULT_PROVIDER_PROFILE
