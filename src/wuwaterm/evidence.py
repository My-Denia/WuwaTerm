"""Unified evidence-ledger data types and bidirectional source coordinate views.

Single source of truth for canonical Unicode scalar spans, sense candidates,
evidence mentions, document-level state, and downstream projections (prompt
rendering, ADR 0025 ``prompt_references``, and post-verify checks).

Layer: ``DOMAIN_CORE`` (standard library + :mod:`wuwaterm.normalize` only).
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import math
from types import MappingProxyType
from typing import Literal, get_args

from .normalize import layout_text, match_view

CoordinateSpace = Literal["source", "lf", "match"]
ObligationLevel = Literal["required", "preferred", "optional", "none"]
DecisionKind = Literal["linked", "ambiguous", "ordinary", "rejected"]
DecidedBy = Literal[
    "exact_official",
    "prior_local",
    "document_brief",
    "user_glossary",
    "negative_shield",
    "position_evidence",
]
ScriptKind = Literal["zh-Hans", "zh-Hant", "en", "other"]
DocAuthority = Literal["official", "user", "auto_unconfirmed"]
FieldRole = Literal[
    "resonator",
    "role_nickname",
    "resonance_ability",
    "combat_state",
    "combat_skill",
    "glossary_term",
    "country",
    "faction",
    "cv_name",
    "favor_story",
    "favor_goods",
    "lore_item",
    "outfit",
    "outfit_subtitle",
    "loading_tip",
    "geography",
    "echo",
    "monster",
    "animal",
    "handbook_item",
    "item_name",
    "handbook_noun",
    "info_display",
    "player_title",
    "plot_handbook",
    "other",
]

_VALID_OBLIGATIONS: frozenset[str] = frozenset(get_args(ObligationLevel))
_VALID_DECISIONS: frozenset[str] = frozenset(get_args(DecisionKind))
_VALID_DECIDED_BY: frozenset[str] = frozenset(get_args(DecidedBy))
_VALID_SCRIPTS: frozenset[str] = frozenset(get_args(ScriptKind))
_VALID_DOC_AUTHORITIES: frozenset[str] = frozenset(get_args(DocAuthority))
_AUTHORITATIVE_DOC_AUTHORITIES: frozenset[str] = frozenset({"official", "user"})
_VALID_COORDINATE_SPACES: frozenset[str] = frozenset(get_args(CoordinateSpace))
_VALID_FIELD_ROLES: frozenset[str] = frozenset(get_args(FieldRole))


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_non_empty_span(
    start: int,
    end: int,
    length: int,
    *,
    label: str = "span",
) -> tuple[int, int]:
    if not (_is_int(start) and _is_int(end)):
        raise TypeError(f"{label} bounds must be ints")
    if start < 0 or start >= end:
        raise ValueError(f"{label} must satisfy 0 <= start < end, got ({start}, {end})")
    if end > length:
        raise ValueError(f"{label} end {end} exceeds text length {length}")
    return start, end


def _find_crlf_starts(source: str) -> tuple[int, ...]:
    starts: list[int] = []
    pos = source.find("\r\n")
    while pos != -1:
        starts.append(pos)
        pos = source.find("\r\n", pos + 2)
    return tuple(starts)


def _freeze_str_map(mapping: Mapping[str, str]) -> Mapping[str, str]:
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True, slots=True)
class CanonicalSourceView:
    """Single coordinate view linking raw source, LF layout, and ``match_view``.

    All offsets are Unicode scalar indices. Downstream :attr:`EvidenceMention.span`
    values are always in raw ``source`` coordinates.
    """

    source: str
    cuts: frozenset[int] = frozenset()
    normalize: bool = True
    lf: str = field(init=False)
    match_text: str = field(init=False)
    _match_to_source: Mapping[int, int] = field(init=False, repr=False, compare=False)
    _source_to_match: Mapping[int, int] = field(init=False, repr=False, compare=False)
    _crlf_starts: tuple[int, ...] = field(init=False, repr=False, compare=False)
    _crlf_lf_ends: tuple[int, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.source, str):
            raise TypeError("source must be str")
        cuts_frozen = frozenset(self.cuts)
        object.__setattr__(self, "cuts", cuts_frozen)
        lf = layout_text(self.source)
        raw_match, match_to_source, source_to_match = match_view(
            self.source,
            cuts=set(cuts_frozen) if cuts_frozen else None,
            normalize=self.normalize,
        )
        crlf_starts = _find_crlf_starts(self.source)
        crlf_lf_ends = tuple(start - idx + 1 for idx, start in enumerate(crlf_starts))
        object.__setattr__(self, "lf", lf)
        object.__setattr__(self, "match_text", raw_match)
        object.__setattr__(self, "_match_to_source", MappingProxyType(match_to_source))
        object.__setattr__(self, "_source_to_match", MappingProxyType(source_to_match))
        object.__setattr__(self, "_crlf_starts", crlf_starts)
        object.__setattr__(self, "_crlf_lf_ends", crlf_lf_ends)

    @classmethod
    def from_source(
        cls,
        source: str,
        *,
        cuts: Iterable[int] | None = None,
        normalize: bool = True,
    ) -> CanonicalSourceView:
        return cls(
            source=source,
            cuts=frozenset(cuts) if cuts is not None else frozenset(),
            normalize=normalize,
        )

    def _space_length(self, space: CoordinateSpace) -> int:
        if space == "source":
            return len(self.source)
        if space == "lf":
            return len(self.lf)
        if space == "match":
            return len(self.match_text)
        raise ValueError(
            f"Unsupported coordinate space {space!r}; expected one of {sorted(_VALID_COORDINATE_SPACES)}"
        )

    def _lf_offset_to_source(self, offset: int) -> int:
        if not self._crlf_lf_ends:
            return offset
        return offset + bisect_right(self._crlf_lf_ends, offset)

    def _source_offset_to_lf(self, offset: int) -> int:
        if not self._crlf_starts:
            return offset
        shift = bisect_left(self._crlf_starts, offset)
        if shift > 0 and self._crlf_starts[shift - 1] + 1 == offset:
            raise ValueError(
                f"source offset {offset} falls inside a CRLF pair and has no LF boundary"
            )
        return offset - shift

    def to_source_span(
        self,
        start: int,
        end: int,
        *,
        space: CoordinateSpace = "match",
    ) -> tuple[int, int]:
        """Map a span from ``space`` (default ``"match"``) into raw source offsets."""
        _validate_non_empty_span(start, end, self._space_length(space), label=f"{space} span")
        if space == "source":
            return start, end
        if space == "lf":
            return self._lf_offset_to_source(start), self._lf_offset_to_source(end)
        if not self._match_to_source:
            return start, end
        if start not in self._match_to_source or end not in self._match_to_source:
            raise ValueError(
                f"match span ({start}, {end}) does not align to raw source boundaries"
            )
        return self._match_to_source[start], self._match_to_source[end]

    def to_lf_span(
        self,
        start: int,
        end: int,
        *,
        space: CoordinateSpace = "source",
    ) -> tuple[int, int]:
        """Map a span from ``space`` (default ``"source"``) into LF view offsets."""
        if space == "lf":
            return _validate_non_empty_span(start, end, len(self.lf), label="lf span")
        src_start, src_end = self.to_source_span(start, end, space=space)
        return self._source_offset_to_lf(src_start), self._source_offset_to_lf(src_end)

    def to_match_span(
        self,
        start: int,
        end: int,
        *,
        space: CoordinateSpace = "source",
    ) -> tuple[int, int]:
        """Map a span from ``space`` (default ``"source"``) into ``match_view`` offsets."""
        if space == "match":
            return _validate_non_empty_span(start, end, len(self.match_text), label="match span")
        src_start, src_end = self.to_source_span(start, end, space=space)
        if not self._source_to_match:
            return src_start, src_end
        if src_start not in self._source_to_match or src_end not in self._source_to_match:
            raise ValueError(
                f"source span ({src_start}, {src_end}) does not align to match_view boundaries"
            )
        return self._source_to_match[src_start], self._source_to_match[src_end]

    def slice_source(self, span: tuple[int, int]) -> str:
        """Return the exact raw source substring for a source-space ``(start, end)`` span."""
        start, end = _validate_non_empty_span(span[0], span[1], len(self.source), label="source span")
        return self.source[start:end]


@dataclass(frozen=True, slots=True)
class SenseCandidate:
    """One disambiguation candidate sense anchored to an official entity or term."""

    entity_id: str
    entity_type: str
    field_role: FieldRole
    zh_hans: str
    zh_hant: str
    en: str
    prior: float | None = None
    provenance_keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.field_role not in _VALID_FIELD_ROLES:
            raise ValueError(f"Unsupported field_role {self.field_role!r}")
        if self.prior is not None:
            if isinstance(self.prior, bool) or not isinstance(self.prior, (int, float)):
                raise TypeError("prior must be float | None")
            if not math.isfinite(self.prior):
                raise ValueError(f"prior must be finite, got {self.prior!r}")
        object.__setattr__(self, "provenance_keys", tuple(self.provenance_keys))


@dataclass(frozen=True, slots=True)
class EntityCardRef:
    """Lightweight read-only summary of a ``wuwaterm.entity_card.v1`` archive card."""

    card_id: str
    entity_id: str
    entity_type: str
    field_role: FieldRole
    names: Mapping[str, str]
    semantic_summary: str | None = None
    pronoun: str | None = None
    relations: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if self.field_role not in _VALID_FIELD_ROLES:
            raise ValueError(f"Unsupported field_role {self.field_role!r}")
        object.__setattr__(self, "names", _freeze_str_map(self.names))
        object.__setattr__(
            self,
            "relations",
            tuple((str(rel_type), str(target)) for rel_type, target in self.relations),
        )


@dataclass(frozen=True, slots=True)
class EvidenceMention:
    """One resolved or abstained mention anchored in raw source Unicode offsets."""

    mention_id: str
    span: tuple[int, int]
    surface: str
    script: ScriptKind
    candidates: tuple[SenseCandidate, ...]
    linked_sense: SenseCandidate | None
    decision: DecisionKind
    decided_by: DecidedBy
    obligation: ObligationLevel
    semantic_note: str | None = None
    card_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.span, tuple) or len(self.span) != 2:
            raise ValueError(f"span must be a 2-tuple, got {self.span!r}")
        start, end = self.span
        if not (_is_int(start) and _is_int(end)):
            raise TypeError("span bounds must be ints")
        if start < 0 or start >= end:
            raise ValueError(f"span must satisfy 0 <= start < end, got {self.span!r}")
        if self.script not in _VALID_SCRIPTS:
            raise ValueError(f"Unsupported script {self.script!r}")
        if self.decision not in _VALID_DECISIONS:
            raise ValueError(f"Unsupported decision {self.decision!r}")
        if self.decided_by not in _VALID_DECIDED_BY:
            raise ValueError(f"Unsupported decided_by {self.decided_by!r}")
        if self.obligation not in _VALID_OBLIGATIONS:
            raise ValueError(f"Unsupported obligation {self.obligation!r}")
        candidates_tuple = tuple(self.candidates)
        if self.decision == "linked":
            if self.linked_sense is None:
                raise ValueError("decision='linked' requires a non-null linked_sense")
            if self.linked_sense not in candidates_tuple:
                raise ValueError(
                    "decision='linked' requires linked_sense to belong to candidates"
                )
        elif self.linked_sense is not None:
            raise ValueError(
                f"decision={self.decision!r} requires linked_sense=None"
            )
        if self.decision in ("ordinary", "rejected") and self.obligation != "none":
            raise ValueError(
                f"decision={self.decision!r} requires obligation='none', got {self.obligation!r}"
            )
        if self.decision == "ambiguous" and self.obligation == "required":
            raise ValueError("decision='ambiguous' cannot have obligation='required'")
        object.__setattr__(self, "candidates", candidates_tuple)
        object.__setattr__(self, "card_refs", tuple(self.card_refs))


@dataclass(frozen=True, slots=True)
class DocLedgerEntry:
    """One document-level rendering record with explicit authority grading."""

    source_surface: str
    target_rendering: str
    authority: DocAuthority
    entity_id: str | None = None
    field_role: FieldRole | None = None

    def __post_init__(self) -> None:
        if self.authority not in _VALID_DOC_AUTHORITIES:
            raise ValueError(f"Unsupported authority {self.authority!r}")
        if self.field_role is not None and self.field_role not in _VALID_FIELD_ROLES:
            raise ValueError(f"Unsupported field_role {self.field_role!r}")


@dataclass(frozen=True, slots=True)
class DocState:
    """Read-only document-level framing and graded rendering ledger."""

    genre: str = ""
    register: str = ""
    topic: str = ""
    speakers_narration_map: Mapping[str, str] = field(default_factory=dict)
    renderings: tuple[DocLedgerEntry, ...] = ()
    unresolved: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "speakers_narration_map",
            _freeze_str_map(self.speakers_narration_map),
        )
        object.__setattr__(self, "renderings", tuple(self.renderings))
        object.__setattr__(self, "unresolved", tuple(self.unresolved))

    def authoritative_renderings(self) -> tuple[DocLedgerEntry, ...]:
        """Return only ``official`` and ``user`` entries; never ``auto_unconfirmed``."""
        return tuple(
            entry
            for entry in self.renderings
            if entry.authority in _AUTHORITATIVE_DOC_AUTHORITIES
        )


@dataclass(frozen=True, slots=True)
class EvidencePromptReference:
    """Single-source entry shared by prompt rendering and ADR 0025 ``prompt_references``."""

    mention_id: str
    source: str
    zh_hans: str
    zh_hant: str
    en: str
    decision: DecisionKind
    decided_by: DecidedBy
    obligation: ObligationLevel
    entity_id: str | None = None
    entity_type: str | None = None
    field_role: FieldRole | None = None
    semantic_note: str | None = None
    card_refs: tuple[str, ...] = ()
    provenance_keys: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EvidenceLedger:
    """Single source of truth for one translation request or document."""

    source_view: CanonicalSourceView
    mentions: tuple[EvidenceMention, ...] = ()
    cards: tuple[EntityCardRef, ...] = ()
    doc_state: DocState | None = None

    def __post_init__(self) -> None:
        mentions_tuple = tuple(self.mentions)
        cards_tuple = tuple(self.cards)
        card_ids: set[str] = set()
        for card in cards_tuple:
            if card.card_id in card_ids:
                raise ValueError(f"Duplicate card_id {card.card_id!r} in EvidenceLedger")
            card_ids.add(card.card_id)
        seen_mention_ids: set[str] = set()
        for mention in mentions_tuple:
            if mention.mention_id in seen_mention_ids:
                raise ValueError(
                    f"Duplicate mention_id {mention.mention_id!r} in EvidenceLedger"
                )
            seen_mention_ids.add(mention.mention_id)
            sliced = self.source_view.slice_source(mention.span)
            if mention.surface != sliced:
                raise ValueError(
                    f"mention {mention.mention_id!r} surface {mention.surface!r} does not "
                    f"match source slice {sliced!r} at {mention.span!r}"
                )
            for card_ref in mention.card_refs:
                if card_ref not in card_ids:
                    raise ValueError(
                        f"mention {mention.mention_id!r} references missing card_id {card_ref!r}"
                    )
        object.__setattr__(self, "mentions", mentions_tuple)
        object.__setattr__(self, "cards", cards_tuple)

    def prompt_mentions(self) -> tuple[EvidenceMention, ...]:
        """Mentions eligible for prompt injection (excludes ``obligation == 'none'``)."""
        return tuple(m for m in self.mentions if m.obligation != "none")

    def required_post_verify_mentions(self) -> tuple[EvidenceMention, ...]:
        """Mentions eligible to trigger hard post-verify defects (``'required'`` only)."""
        return tuple(m for m in self.mentions if m.obligation == "required")

    def preferred_review_mentions(self) -> tuple[EvidenceMention, ...]:
        """Mentions eligible for conditional review wording only (``'preferred'`` only)."""
        return tuple(m for m in self.mentions if m.obligation == "preferred")

    def prompt_reference_entries(self) -> tuple[EvidencePromptReference, ...]:
        """1:1 projection of :meth:`prompt_mentions` for prompt rendering and ADR 0025."""
        entries: list[EvidencePromptReference] = []
        for mention in self.prompt_mentions():
            sense = mention.linked_sense
            if sense is not None:
                zh_hans = sense.zh_hans
                zh_hant = sense.zh_hant
                en = sense.en
                entity_id: str | None = sense.entity_id
                entity_type: str | None = sense.entity_type
                field_role: FieldRole | None = sense.field_role
                provenance_keys = sense.provenance_keys
            else:
                zh_hans = ""
                zh_hant = ""
                en = ""
                entity_id = None
                entity_type = None
                field_role = None
                provenance_keys = tuple(
                    dict.fromkeys(
                        key
                        for candidate in mention.candidates
                        for key in candidate.provenance_keys
                    )
                )
            entries.append(
                EvidencePromptReference(
                    mention_id=mention.mention_id,
                    source=mention.surface,
                    zh_hans=zh_hans,
                    zh_hant=zh_hant,
                    en=en,
                    decision=mention.decision,
                    decided_by=mention.decided_by,
                    obligation=mention.obligation,
                    entity_id=entity_id,
                    entity_type=entity_type,
                    field_role=field_role,
                    semantic_note=mention.semantic_note,
                    card_refs=mention.card_refs,
                    provenance_keys=provenance_keys,
                )
            )
        return tuple(entries)
