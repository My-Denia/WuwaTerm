"""``wuwaterm-termbase-v1`` prompt references: the part of the format Core owns.

The format itself (ADR 0021 §2) is parsed and validated by the clients that
read and write the user's local file. Core never reads that file: it receives
already-parsed entries as :class:`UserGlossaryReference` objects and does the
only thing a translation service may do with them -- match bounded entries
against one submitted segment and hand them to the model as non-binding
preference references. It never locks a term, never writes ``terms.db``, never
touches ``/v1/reviews`` and never reaches ``term_preparation`` admission.

Three properties are decisions, not accidents:

* **A reference, never a lock.** Nothing here produces a ``__WUWA_TERM_...__``
  placeholder or a ``TermReference``. ``origin`` stays ``"user_glossary"`` so a
  reader can tell a user preference from an official pair.
* **Official data wins.** ``select_prompt_references`` drops any entry whose
  source collides with an official surface the segment already carries, so an
  exact ``terms.db`` hit, an official lock and an official reference always take
  precedence (ADR 0017, ADR 0021 §3.2).
* **Bounded at the prompt, not at the parser.** A caller object is not trusted
  to obey the format's caps: every field is re-checked against the same
  constants here before it can reach a prompt line, and error-free selection
  never echoes entry content.

Pure: standard library only, no storage, no matcher, no transport.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from .english_plural import plural_forms

MAX_TERMBASE_ID_SCALARS = 64
MAX_TERMBASE_SOURCE_SCALARS = 120
MAX_TERMBASE_TARGET_SCALARS = 160
MAX_TERMBASE_NOTE_SCALARS = 160
# Hard per-request cap on matched entries. A caller may ask for fewer; it can
# never ask for more, because the number of prompt lines is the exposure.
MAX_USER_GLOSSARY_REFERENCES = 16
TermbaseDirection = Literal["en", "zh"]
TERMBASE_DIRECTIONS: tuple[TermbaseDirection, ...] = ("en", "zh")
TermbaseKind = Literal["community_term", "preferred_term", "do_not_translate"]
TERMBASE_KINDS: tuple[TermbaseKind, ...] = (
    "community_term",
    "preferred_term",
    "do_not_translate",
)
USER_GLOSSARY_ORIGIN = "user_glossary"
_WHITESPACE_RUN_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class UserGlossaryReference:
    """A matched termbase entry on its way into one request's context.

    ``origin`` is the ADR 0021 label for this layer. It is a plain label: the
    value never becomes a ``TermReference`` and never reaches admission.
    """

    id: str
    source: str
    target: str
    direction: TermbaseDirection
    kind: TermbaseKind
    note: str = ""

    @property
    def origin(self) -> str:
        return USER_GLOSSARY_ORIGIN

    def as_prompt_dict(self) -> dict[str, str]:
        return {
            "source": self.source,
            "target": self.target,
            "kind": self.kind,
            "note": self.note,
        }


def _scalar_count(text: str) -> int:
    return len(text)


def _has_isolated_surrogate(text: str) -> bool:
    return any("\ud800" <= char <= "\udfff" for char in text)


def _has_control_nul(text: str) -> bool:
    return "\x00" in text


def _contains_non_whitespace(text: str) -> bool:
    return any(not char.isspace() for char in text)


def _collision_key(surface: str) -> str:
    """The identity two surfaces are compared by, for precedence and de-duplication.

    Whitespace is not part of a surface: without the normalization, a termbase
    entry written ``" 今汐 "`` or ``"Forte  Circuit"`` would not collide with
    the official ``今汐`` / ``Forte Circuit`` and would slip past the
    official-precedence gate.
    """
    return _WHITESPACE_RUN_RE.sub(" ", surface).strip().casefold()


class OfficialCollisionKeys(frozenset):
    """Normalized official collision keys plus those that stay exact-only.

    Name-category surfaces (``resonator`` / ``speaker``) never inflect for
    plural, so official ``Eri`` must not claim ``Eris`` and official ``Mars``
    must not claim ``Mar``. Callers that pass a plain ``frozenset`` still work.
    """

    exact_only: frozenset[str]

    def __new__(
        cls,
        items: Iterable[str] = (),
        *,
        exact_only: frozenset[str] = frozenset(),
    ) -> OfficialCollisionKeys:
        self = frozenset.__new__(cls, items)
        self.exact_only = exact_only
        return self


def _collision_variants(surface: str, *, allow_plural: bool = True) -> tuple[str, ...]:
    """Every spelling ``surface`` claims for official precedence.

    A bounded English plural is the same term (see :mod:`english_plural`), so
    official ``Resonator`` also claims ``Resonators`` and an official
    ``Resonators`` still claims ``Resonator``. Name-category surfaces pass
    ``allow_plural=False`` so ``Eri`` never claims ``Eris``. The plural is
    derived from the normalized key, not the raw surface, so surrounding or
    repeated whitespace cannot hide it. Chinese surfaces have no plural rule
    and stay exact.
    """
    key = _collision_key(surface)
    if not key:
        return ()
    if not allow_plural:
        return (key,)
    variants = [key]
    for form in plural_forms(key):
        if form not in variants:
            variants.append(form)
    return tuple(variants)


def official_collision_keys(
    surfaces: Iterable[str],
    *,
    exact_only: Iterable[str] = (),
) -> OfficialCollisionKeys:
    """The normalized identities a set of official surfaces claims.

    One definition for every prompt gate that must let an official pair win:
    the user termbase below and the document-anchor renderings rendered by
    :mod:`wuwaterm.translation_plan`. Empty surfaces claim nothing.
    """
    non_plural = {
        key
        for surface in (*exact_only, *getattr(surfaces, "non_plural", ()))
        if (key := _collision_key(surface))
    }
    keys: set[str] = set()
    for surface in surfaces:
        key = _collision_key(surface)
        if not key:
            continue
        keys.update(_collision_variants(surface, allow_plural=key not in non_plural))
    return OfficialCollisionKeys(keys, exact_only=frozenset(non_plural & keys))


def collides_with_official(surface: str, official_keys: frozenset[str]) -> bool:
    """Whether ``surface`` names one of the official surfaces in ``official_keys``."""
    key = _collision_key(surface)
    if not key:
        return False
    if key in official_keys:
        return True
    exact_only = getattr(official_keys, "exact_only", frozenset())
    return any(
        form in official_keys and form not in exact_only
        for form in plural_forms(key)
    )


def select_prompt_references(
    references: Sequence[UserGlossaryReference],
    *,
    direction: TermbaseDirection,
    official_surfaces: Iterable[str] = (),
    limit: int = MAX_USER_GLOSSARY_REFERENCES,
) -> tuple[UserGlossaryReference, ...]:
    """The references one request may render: same direction, no official collision.

    This is the last gate before a prompt. ``official_surfaces`` are the segment's
    own official dictionary surfaces (locks and references), so an entry that
    names the same surface loses to the official pair no matter how it was
    supplied. Entries also pass through the per-request count cap here, because a
    caller object is not required to obey it.
    """
    if direction not in TERMBASE_DIRECTIONS:
        raise ValueError(f"unknown termbase direction {direction!r}")
    if limit < 1:
        return ()
    effective_limit = min(int(limit), MAX_USER_GLOSSARY_REFERENCES)
    official = official_collision_keys(official_surfaces)
    selected: list[UserGlossaryReference] = []
    seen_sources: set[str] = set()
    for reference in references:
        if not isinstance(reference, UserGlossaryReference):
            continue
        if reference.direction != direction:
            continue
        source_key = _collision_key(reference.source)
        if collides_with_official(reference.source, official) or source_key in seen_sources:
            continue
        if not reference_within_bounds(reference):
            continue
        seen_sources.add(source_key)
        selected.append(reference)
        if len(selected) >= effective_limit:
            break
    return tuple(selected)


def reference_within_bounds(reference: UserGlossaryReference) -> bool:
    """Whether every rendered field is still inside the format's bounds."""
    if reference.kind not in TERMBASE_KINDS:
        return False
    for value, minimum, maximum in (
        (reference.id, 1, MAX_TERMBASE_ID_SCALARS),
        (reference.source, 1, MAX_TERMBASE_SOURCE_SCALARS),
        (reference.target, 1, MAX_TERMBASE_TARGET_SCALARS),
        (reference.note, 0, MAX_TERMBASE_NOTE_SCALARS),
    ):
        if not isinstance(value, str):
            return False
        if not minimum <= _scalar_count(value) <= maximum:
            return False
        if _has_isolated_surrogate(value) or _has_control_nul(value):
            return False
    return _contains_non_whitespace(reference.source) and _contains_non_whitespace(
        reference.target
    )
