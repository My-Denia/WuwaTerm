#!/usr/bin/env python3
"""Offline probe for four advanced retrieval paradigms over WuwaTerm knowledge.

The probe answers two separate questions:

* Does a paradigm find the right entity for a query (demand-recognition
  recall: Recall@1/@3/@5/@10, MRR, nDCG@10)?
* Once an entity is found, does it supply usable knowledge under a bounded
  prompt budget (name/semantic/relation coverage and precision)?

It reads either a production ``knowledge.db`` (read-only) or W1-2 Entity Card
JSONL (``wuwaterm.entity_card.v1`` and the compact/standard card shape), and
compares four independently selectable paradigms:

P1  entity anchoring + field-aware BM25 (SQLite FTS5) + 2-hop relation graph
P2  adaptive/agentic demand recognition (heuristic or optional LLM JSON
    extractor) with explicit ``ambiguous``/``abstain`` states
P3  sparse BM25 + quantized MRL-256 int8 dense index + MaxSim late-interaction
    rerank (deterministic hash/char-ngram encoder; optional precomputed vectors)
P4  calibrated fusion of P1/P2/P3 with ``surface_prior`` noise gating

Performance is measured in-process: RSS delta from ``/proc/self/status`` after
loading the index, per-query P50/P95 latency, and index bytes on disk.  A
Go/No-Go table applies the VPS production resource gates: RSS delta <= 120 MiB
and query P95 <= 80 ms.  Those gates are necessary, not sufficient: the Dev
net must-fix benefit gate belongs to the W1-4 evaluation and is not computed
here.
"""

from __future__ import annotations

import argparse
import array
import gc
import hashlib
import json
import math
import os
import re
import sqlite3
import statistics
import struct
import sys
import tempfile
import time
import unicodedata
import urllib.request
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Protocol, Sequence

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_VERSION = "wuwaterm-retrieval-probe-v1"

DEFAULT_DENSE_DIM = 256
DEFAULT_TOKEN_DIM = 64
DEFAULT_TOP_K = 10
DEFAULT_SUPPLY_ENTITIES = 5
DEFAULT_MAX_SUPPLY_CHARS = 1400
DEFAULT_MAX_FIELD_CHARS = 320
DEFAULT_MIN_SURFACE_PRIOR = 0.35
VPS_RSS_DELTA_LIMIT_MIB = 120.0
VPS_QUERY_P95_LIMIT_MS = 80.0

_FTS_MAGIC = b"WUFTS1"
_DENSE_MAGIC = b"WUDN1\0\0\0"
_TOKEN_MAGIC = b"WUTK1\0\0\0"
_INT8_DECODE = tuple(i if i < 128 else i - 256 for i in range(256))

_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_TOKEN_RE = re.compile(r"[\u3400-\u9fff]+|[a-z0-9]+(?:'[a-z0-9]+)?")
_QUOTED_RE = re.compile(r"[「『\"“']([^」』\"”']{1,48})[」』\"”']")
_LATIN_SURFACE_RE = re.compile(r"^[a-z0-9][a-z0-9 '._-]*$")

# Small generic fallback used only when wuwaterm itself is not importable.
_FALLBACK_ORDINARY_LATIN = frozenset(
    {
        "bank", "core", "echo", "encore", "focus", "foyer", "forte", "intro",
        "liberation", "order", "outro", "play", "remove", "resonance",
        "resolution", "resonator", "rover", "star", "tuner", "variation",
    }
)


def _load_ordinary_latin_words() -> frozenset[str]:
    try:
        src = str(ROOT / "src")
        if src not in sys.path:
            sys.path.insert(0, src)
        from wuwaterm.domain_knowledge import HOMOGRAPH_ENGLISH_WORDS

        return frozenset(HOMOGRAPH_ENGLISH_WORDS)
    except Exception:
        return _FALLBACK_ORDINARY_LATIN


ORDINARY_LATIN_WORDS = _load_ordinary_latin_words()


class ProbeError(RuntimeError):
    """Configuration or input error that must stop the probe."""


# ---------------------------------------------------------------------------
# Text normalization, tokenization and quantized vectors
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    value = unicodedata.normalize("NFKC", str(text)).casefold().strip()
    return re.sub(r"\s+", " ", value)


def tokenize_terms(text: str) -> list[str]:
    """Deterministic BM25 tokens: CJK bigrams (or a single char) and Latin words."""
    norm = normalize_text(text)
    tokens: list[str] = []
    for chunk in _TOKEN_RE.findall(norm):
        if _CJK_RUN_RE.fullmatch(chunk):
            if len(chunk) == 1:
                tokens.append(chunk)
            else:
                tokens.extend(chunk[i : i + 2] for i in range(len(chunk) - 1))
        else:
            if len(chunk) >= 2:
                tokens.append(chunk)
    return tokens


def embedding_features(text: str) -> Counter[str]:
    """Features for the lightweight deterministic dense baseline."""
    norm = normalize_text(text)
    counts: Counter[str] = Counter()
    for chunk in _TOKEN_RE.findall(norm):
        if _CJK_RUN_RE.fullmatch(chunk):
            if len(chunk) == 1:
                counts[f"c1:{chunk}"] += 1
            else:
                for i in range(len(chunk) - 1):
                    counts[f"c2:{chunk[i:i + 2]}"] += 1
                for char in chunk:
                    counts[f"c1:{char}"] += 1
        else:
            counts[f"w:{chunk}"] += 1
            if len(chunk) >= 4:
                for i in range(len(chunk) - 2):
                    counts[f"g3:{chunk[i:i + 3]}"] += 1
            if len(chunk) >= 3:
                counts[f"p4:{chunk[:4]}"] += 1
    return counts


def quantize_vector(values: Sequence[float]) -> tuple[list[int], float]:
    """Symmetric int8 quantization of a vector; returns (int8 values, scale)."""
    max_abs = max((abs(float(v)) for v in values), default=0.0)
    if max_abs <= 0.0:
        return [0] * len(values), 1.0
    scale = max_abs / 127.0
    quantized = [
        max(-127, min(127, int(round(float(value) / scale)))) for value in values
    ]
    return quantized, scale


def int8_dot(left: Sequence[int], right: Sequence[int]) -> int:
    return sum(int(a) * int(b) for a, b in zip(left, right))


def dequantized_cosine(
    left: Sequence[int], left_scale: float, right: Sequence[int], right_scale: float
) -> float:
    return int8_dot(left, right) * left_scale * right_scale


def maxsim_score(
    query_tokens: Sequence[tuple[Sequence[int], float]],
    doc_tokens: Sequence[tuple[Sequence[int], float]],
) -> float:
    """ColBERT-style MaxSim: sum over query token vectors of the best doc match."""
    if not query_tokens or not doc_tokens:
        return 0.0
    total = 0.0
    for q_vec, q_scale in query_tokens:
        best = max(
            dequantized_cosine(q_vec, q_scale, d_vec, d_scale)
            for d_vec, d_scale in doc_tokens
        )
        total += best
    return total / len(query_tokens)


class HashCharNgramEncoder:
    """Deterministic lightweight encoder; no model files and no network."""

    name = "hash_char_ngram_v1"

    def __init__(self, dim: int) -> None:
        if dim <= 0:
            raise ProbeError("dense dimension must be positive")
        self.dim = int(dim)

    def _vector_from_features(self, counts: Counter[str]) -> list[float]:
        vector = [0.0] * self.dim
        for feature, count in counts.items():
            digest = zlib.crc32(feature.encode("utf-8")) & 0xFFFFFFFF
            index = digest % self.dim
            sign = 1.0 if ((digest // self.dim) & 1) == 0 else -1.0
            vector[index] += sign * (1.0 + math.log(count))
        norm = math.sqrt(sum(v * v for v in vector))
        if norm <= 0.0:
            return vector
        return [v / norm for v in vector]

    def encode(self, text: str) -> tuple[list[int], float]:
        return quantize_vector(self._vector_from_features(embedding_features(text)))

    def encode_token(self, token: str) -> tuple[list[int], float]:
        # A token vector carries its own character shape so partial CJK/word
        # overlaps still score in MaxSim.
        counts: Counter[str] = Counter({f"tok:{token}": 1})
        if _CJK_RUN_RE.fullmatch(token):
            for char in token:
                counts[f"c1:{char}"] += 1
            for i in range(len(token) - 1):
                counts[f"c2:{token[i:i + 2]}"] += 1
        else:
            for i in range(len(token) - 2):
                counts[f"g3:{token[i:i + 3]}"] += 1
        return quantize_vector(self._vector_from_features(counts))


def _query_token_units(text: str, limit: int) -> list[str]:
    units: list[str] = []
    for token in tokenize_terms(text):
        if token not in units:
            units.append(token)
        if len(units) >= limit:
            break
    return units


def _card_token_units(card: "EntityCard", limit: int) -> list[str]:
    units: list[str] = []
    for name in [card.zh_hans, card.zh_hant, card.en]:
        for token in tokenize_terms(name):
            if token not in units:
                units.append(token)
            if len(units) >= limit:
                return units
    summary = card.semantic_summary
    if not summary and card.fields:
        summary = card.fields[0].text
    for token in tokenize_terms(summary):
        if token not in units:
            units.append(token)
        if len(units) >= limit:
            break
    return units


# ---------------------------------------------------------------------------
# Card model and adapters (knowledge.db / Entity Card JSONL)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldEntry:
    field_key: str
    field_role: str
    text: str
    layer: str = "L2"


@dataclass(frozen=True)
class AliasSurface:
    surface: str
    norm: str
    prior: float
    kind: str
    lang: str = "other"
    is_official: bool = False
    ordinary: bool = False


@dataclass(frozen=True)
class Relation:
    src_id: str
    relation_type: str
    dst_id: str
    label_zh: str = ""
    label_en: str = ""


@dataclass
class EntityCard:
    entity_id: str
    entity_type: str
    zh_hans: str
    zh_hant: str
    en: str
    fields: list[FieldEntry] = field(default_factory=list)
    aliases: list[AliasSurface] = field(default_factory=list)
    semantic_summary: str = ""
    field_role: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def display_name(self) -> str:
        parts = [p for p in (self.zh_hans, self.zh_hant, self.en) if p]
        unique: list[str] = []
        for part in parts:
            if part not in unique:
                unique.append(part)
        return " / ".join(unique) if unique else self.entity_id


@dataclass
class KnowledgeSource:
    cards: list[EntityCard]
    relations: list[Relation]
    metadata: dict[str, Any]


def derive_surface_prior(surface: str, *, is_official: bool, kind: str = "") -> float:
    norm = normalize_text(surface)
    if not norm:
        return 0.0
    base = 1.0 if is_official else 0.8
    if kind in {"voice_actor", "cv_name", "cv"}:
        base = 0.0
    elif kind in {"nickname", "role_nickname"}:
        base = 0.85
    elif kind in {"community_curated", "community_abbrev", "community_slang"}:
        base = 0.75
    elif kind in {"derived_short", "derived_short_ctx", "term_config_name"}:
        base = 0.65
    if _CJK_RUN_RE.fullmatch(norm) and len(norm) == 1:
        return min(base, 0.25) if is_official else base * 0.4
    if len(norm) == 1:
        return min(base, 0.2)
    if " " not in norm and re.fullmatch(r"[a-z0-9]+", norm):
        if norm in ORDINARY_LATIN_WORDS:
            return min(base, 0.25)
        if len(norm) <= 2:
            return min(base, 0.35)
        if norm.islower() and len(norm) <= 5:
            return min(base, 0.55)
    return base


def _as_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (int, float)):
        return [str(value)]
    if isinstance(value, Sequence):
        result: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                result.append(item)
        return result
    return []


def _read_mined_priors(path: Path) -> tuple[dict[str, float], dict[tuple[str, str], float]]:
    surface_priors: dict[str, float] = {}
    card_priors: dict[tuple[str, str], float] = {}
    sqlite_uri = f"file:{path}?mode=ro"
    try:
        with sqlite3.connect(sqlite_uri, uri=True) as con:
            rows = con.execute(
                "SELECT surface_zh, source_card_id, prior FROM surface_prior"
            ).fetchall()
    except sqlite3.Error as exc:
        raise ProbeError(f"cannot read surface_prior from mined knowledge db: {exc}") from exc
    for surface, card_id, prior in rows:
        key = normalize_text(str(surface))
        if not key:
            continue
        value = max(0.0, min(1.0, float(prior)))
        # The mined table can carry one surface for several entity types; the
        # per-card row wins when it exists, otherwise keep the strongest prior.
        surface_priors[key] = max(surface_priors.get(key, 0.0), value)
        if card_id:
            card_priors[(key, str(card_id))] = value
    return surface_priors, card_priors


def _ordinary_cjk_surfaces(surfaces: set[str]) -> set[str]:
    """Intersect candidate surfaces with the pinned ordinary CJK word slice.

    The file is read once and only intersecting words are kept, so loading it
    does not retain the 66k-word lexicon in memory.
    """
    if not surfaces:
        return set()
    path = ROOT / "src" / "wuwaterm" / "cjk_words.txt"
    if not path.is_file():
        return set()
    found: set[str] = set()
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                word = line.strip()
                if word and word in surfaces:
                    found.add(word)
    except OSError:
        return set()
    return found


def annotate_ordinary_surfaces(cards: Sequence[EntityCard]) -> None:
    surfaces = {alias.norm for card in cards for alias in card.aliases}
    ordinary_cjk = _ordinary_cjk_surfaces(surfaces)
    for card in cards:
        updated: list[AliasSurface] = []
        for alias in card.aliases:
            is_ordinary = (
                alias.norm in ordinary_cjk
                or alias.norm in ORDINARY_LATIN_WORDS
                or alias.kind in {"voice_actor", "cv_name", "cv"}
            )
            updated.append(replace(alias, ordinary=is_ordinary) if alias.ordinary != is_ordinary else alias)
        card.aliases = updated


def _surface_priors_from_mapping(mapping: Any) -> dict[str, float]:
    result: dict[str, float] = {}
    if isinstance(mapping, dict):
        for surface, prior in mapping.items():
            if isinstance(prior, (int, float)):
                result[normalize_text(str(surface))] = max(0.0, min(1.0, float(prior)))
            elif isinstance(prior, dict) and isinstance(prior.get("prior"), (int, float)):
                result[normalize_text(str(surface))] = max(0.0, min(1.0, float(prior["prior"])))
    elif isinstance(mapping, list):
        for item in mapping:
            if not isinstance(item, dict):
                continue
            surface = item.get("surface") or item.get("text")
            prior = item.get("prior", item.get("score"))
            if surface and isinstance(prior, (int, float)):
                result[normalize_text(str(surface))] = max(0.0, min(1.0, float(prior)))
    return result


def card_from_dict(
    payload: dict[str, Any],
    *,
    line_no: int = 0,
    external_priors: dict[str, float] | None = None,
    external_card_priors: dict[tuple[str, str], float] | None = None,
    extra_aliases: dict[str, list[dict[str, Any]]] | None = None,
) -> tuple[EntityCard, list[Relation]]:
    """Adapt both the W1-2 ``wuwaterm.entity_card.v1`` shape and the compact
    standard card shape (``entity_id``, ``zh_hans``, ``zh_hant``, ``en``,
    ``field_role``, ``senses``, ``semantic_summary``, ``relations``,
    ``surface_prior``)."""
    if not isinstance(payload, dict):
        raise ProbeError(f"entity card line {line_no}: expected a JSON object")
    entity_id = str(payload.get("entity_id") or payload.get("card_id") or "").strip()
    if not entity_id:
        raise ProbeError(f"entity card line {line_no}: missing entity_id/card_id")
    entity_type = str(payload.get("entity_type") or "unknown")

    names = payload.get("names")
    if isinstance(names, dict):
        zh_hans = str(names.get("zh-Hans") or names.get("zh_hans") or "")
        zh_hant = str(names.get("zh-Hant") or names.get("zh_hant") or "")
        en = str(names.get("en") or names.get("en-US") or "")
    else:
        zh_hans = ""
        zh_hant = ""
        en = ""
    zh_hans = str(payload.get("zh_hans") or zh_hans or "")
    zh_hant = str(payload.get("zh_hant") or zh_hant or "")
    en = str(payload.get("en") or en or "")
    if not zh_hans and isinstance(payload.get("zh"), str):
        zh_hans = str(payload["zh"])
    if not en and isinstance(payload.get("name_en"), str):
        en = str(payload["name_en"])

    raw_role = payload.get("field_role")
    role_map: dict[str, str] = {}
    if isinstance(raw_role, dict):
        role_map = {str(k): str(v) for k, v in raw_role.items()}
        top_role = entity_type
    else:
        top_role = str(raw_role or entity_type)

    fields: list[FieldEntry] = []
    semantic_summary = ""
    summary_value = payload.get("semantic_summary")
    if isinstance(summary_value, str):
        semantic_summary = summary_value.strip()
    elif isinstance(summary_value, dict):
        semantic_summary = str(
            summary_value.get("text")
            or summary_value.get("summary")
            or summary_value.get("en")
            or summary_value.get("zh")
            or ""
        ).strip()

    # W1-2 semantics list.
    semantics = payload.get("semantics")
    if isinstance(semantics, list):
        for index, item in enumerate(semantics):
            if isinstance(item, str):
                role = role_map.get(str(index), "semantic")
                text = item.strip()
                field_key = f"semantics:{index}"
            elif isinstance(item, dict):
                role = str(item.get("field_role") or role_map.get(str(index), "") or "semantic")
                zh = str(item.get("zh-Hans") or item.get("zh_hans") or item.get("zh") or "")
                hant = str(item.get("zh-Hant") or item.get("zh_hant") or "")
                en_text = str(item.get("en") or "")
                pieces = [p.strip() for p in (zh, en_text) if p and p.strip()]
                if not pieces and hant:
                    pieces = [hant.strip()]
                text = " | ".join(pieces)
                field_key = str(item.get("source_key") or item.get("field_key") or f"semantics:{index}")
            else:
                continue
            if text:
                layer = "L2"
                fields.append(FieldEntry(field_key=field_key, field_role=role, text=text, layer=layer))
    elif isinstance(payload.get("semantics"), str):
        semantic_summary = semantic_summary or str(payload["semantics"])

    if semantic_summary:
        fields.insert(
            0,
            FieldEntry(
                field_key="semantic_summary",
                field_role="semantic_summary",
                text=semantic_summary,
                layer="L2",
            ),
        )

    senses = payload.get("senses")
    if isinstance(senses, list):
        for index, sense in enumerate(senses):
            if isinstance(sense, str):
                text = sense.strip()
                role = "sense"
            elif isinstance(sense, dict):
                text = str(
                    sense.get("text")
                    or sense.get("gloss")
                    or sense.get("definition")
                    or sense.get("summary")
                    or sense.get("zh")
                    or sense.get("en")
                    or ""
                ).strip()
                role = str(sense.get("field_role") or sense.get("role") or sense.get("sense_type") or "sense")
            else:
                continue
            if text:
                fields.append(FieldEntry(f"sense:{index}", role, text, "L2"))

    explicit_fields = payload.get("fields")
    if isinstance(explicit_fields, list):
        for index, item in enumerate(explicit_fields):
            if isinstance(item, str):
                fields.append(FieldEntry(f"field:{index}", role_map.get(str(index), top_role), item.strip(), "L2"))
            elif isinstance(item, dict):
                role = str(item.get("field_role") or item.get("role") or role_map.get(str(item.get("field")), top_role))
                text = str(item.get("text") or item.get("value") or item.get("content") or "").strip()
                if text:
                    fields.append(
                        FieldEntry(
                            str(item.get("field_key") or item.get("field") or f"field:{index}"),
                            role,
                            text,
                            str(item.get("layer") or "L2"),
                        )
                    )

    explicit_priors = _surface_priors_from_mapping(payload.get("surface_prior"))
    merged_priors: dict[str, float] = {}
    if external_priors:
        merged_priors.update(external_priors)
    merged_priors.update(explicit_priors)
    metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    if isinstance(metadata.get("prior"), (int, float)):
        metadata_prior = max(0.0, min(1.0, float(metadata["prior"])))
    else:
        metadata_prior = None

    def prior_for(surface: str, *, is_official: bool, kind: str) -> float:
        key = normalize_text(surface)
        if key in explicit_priors:
            return explicit_priors[key]
        if metadata_prior is not None and is_official:
            return metadata_prior
        if external_card_priors and (key, entity_id) in external_card_priors:
            return external_card_priors[(key, entity_id)]
        if key in merged_priors:
            return merged_priors[key]
        return derive_surface_prior(surface, is_official=is_official, kind=kind)

    aliases: list[AliasSurface] = []
    for surface, lang in ((zh_hans, "zh"), (zh_hant, "zh-Hant"), (en, "en")):
        if not surface or not surface.strip():
            continue
        norm = normalize_text(surface)
        if not norm or any(a.norm == norm for a in aliases):
            continue
        aliases.append(
            AliasSurface(
                surface=surface.strip(),
                norm=norm,
                prior=prior_for(surface, is_official=True, kind=top_role),
                kind="official_name",
                lang=lang,
                is_official=True,
            )
        )

    raw_aliases = payload.get("aliases")
    if isinstance(raw_aliases, list):
        for item in raw_aliases:
            if isinstance(item, str):
                surface, lang, kind, explicit = item, "other", "alias", None
            elif isinstance(item, dict):
                surface = str(item.get("text") or item.get("surface") or item.get("alias") or "")
                lang = str(item.get("lang") or item.get("language") or "other")
                kind = str(item.get("field_role") or item.get("kind") or item.get("alias_kind") or "alias")
                explicit = item.get("prior")
                if isinstance(explicit, (int, float)):
                    merged_priors[normalize_text(surface)] = max(0.0, min(1.0, float(explicit)))
            else:
                continue
            if not surface or not surface.strip():
                continue
            norm = normalize_text(surface)
            if not norm:
                continue
            if any(a.norm == norm and a.kind == kind for a in aliases):
                continue
            prior = prior_for(surface, is_official=False, kind=kind)
            aliases.append(
                AliasSurface(
                    surface=surface.strip(),
                    norm=norm,
                    prior=prior,
                    kind=kind,
                    lang=lang,
                    is_official=False,
                )
            )
    if extra_aliases:
        for item in extra_aliases.get(entity_id, []):
            surface = str(item.get("text") or item.get("surface") or "")
            if not surface.strip():
                continue
            norm = normalize_text(surface)
            if any(a.norm == norm for a in aliases):
                continue
            kind = str(item.get("field_role") or "hant_alias")
            prior = prior_for(surface, is_official=False, kind=kind)
            aliases.append(
                AliasSurface(surface.strip(), norm, prior, kind, str(item.get("lang") or "zh-Hant"), False)
            )

    relations: list[Relation] = []
    raw_relations = payload.get("relations")
    if isinstance(raw_relations, list):
        for item in raw_relations:
            if isinstance(item, str) and ":" in item:
                relation_type, _, target = item.partition(":")
                label_zh = label_en = ""
            elif isinstance(item, dict):
                relation_type = str(
                    item.get("type") or item.get("relation_type") or item.get("relation") or ""
                )
                target = str(
                    item.get("target")
                    or item.get("target_entity_id")
                    or item.get("dst_entity_id")
                    or item.get("dst")
                    or ""
                )
                label_zh = str(item.get("label_zh") or item.get("target_zh") or "")
                label_en = str(item.get("label_en") or item.get("target_en") or "")
            else:
                continue
            if not relation_type or not target:
                continue
            relations.append(Relation(entity_id, relation_type, target, label_zh, label_en))

    card = EntityCard(
        entity_id=entity_id,
        entity_type=entity_type,
        zh_hans=zh_hans or zh_hant,
        zh_hant=zh_hant or zh_hans,
        en=en,
        fields=fields,
        aliases=aliases,
        semantic_summary=semantic_summary,
        field_role=top_role,
        metadata=metadata,
    )
    return card, relations


def load_cards_from_jsonl(
    path: Path,
    *,
    mined_knowledge: Path | None = None,
    hant_aliases: Path | None = None,
) -> KnowledgeSource:
    priors: dict[str, float] = {}
    card_priors: dict[tuple[str, str], float] = {}
    if mined_knowledge is not None:
        priors, card_priors = _read_mined_priors(mined_knowledge)
    extra_aliases: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if hant_aliases is not None and hant_aliases.is_file():
        with hant_aliases.open("r", encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ProbeError(f"{hant_aliases}:{line_no}: invalid JSON: {exc}") from exc
                card_id = str(item.get("card_id") or item.get("entity_id") or "")
                if card_id:
                    extra_aliases[card_id].append(item)
    cards: list[EntityCard] = []
    relations: list[Relation] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ProbeError(f"{path}:{line_no}: invalid JSON: {exc}") from exc
            card, card_relations = card_from_dict(
                payload,
                line_no=line_no,
                external_priors=priors,
                external_card_priors=card_priors,
                extra_aliases=extra_aliases,
            )
            cards.append(card)
            relations.extend(card_relations)
    if not cards:
        raise ProbeError(f"entity card file {path} is empty")
    annotate_ordinary_surfaces(cards)
    return KnowledgeSource(
        cards=cards,
        relations=relations,
        metadata={
            "source_kind": "entity_cards_jsonl",
            "cards": len(cards),
            "relations": len(relations),
            "mined_knowledge": mined_knowledge.name if mined_knowledge else None,
            "surface_priors": len(priors),
        },
    )


def load_cards_from_knowledge_db(path: Path) -> KnowledgeSource:
    uri = f"file:{path}?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise ProbeError(f"cannot open knowledge db {path}: {exc}") from exc
    with con:
        entities = con.execute(
            "SELECT entity_id, entity_type, zh, en, context_gloss, trust_tier "
            "FROM kb_entities ORDER BY entity_id"
        ).fetchall()
        aliases_rows = con.execute(
            "SELECT entity_id, alias_surface, lang, alias_kind, trust_tier FROM kb_aliases"
        ).fetchall()
        context_rows = con.execute(
            "SELECT entity_id, context_kind, text_key, zh_text, en_text FROM kb_contexts "
            "ORDER BY entity_id, context_kind, id"
        ).fetchall()
        relation_rows = con.execute(
            "SELECT src_entity_id, relation_type, dst_entity_id FROM kb_relations "
            "ORDER BY src_entity_id, relation_type, dst_entity_id"
        ).fetchall()
    con.close()

    aliases_by_entity: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
    for entity_id, surface, lang, alias_kind, trust_tier in aliases_rows:
        aliases_by_entity[str(entity_id)].append(
            (str(surface), str(lang), str(alias_kind), str(trust_tier))
        )
    contexts_by_entity: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
    for entity_id, context_kind, text_key, zh_text, en_text in context_rows:
        contexts_by_entity[str(entity_id)].append(
            (str(context_kind), str(text_key), str(zh_text), str(en_text))
        )

    cards: list[EntityCard] = []
    for entity_id, entity_type, zh, en, gloss, trust_tier in entities:
        zh_text = str(zh or "")
        en_text = str(en or "")
        aliases: list[AliasSurface] = []
        for surface, lang in ((zh_text, "zh"), (en_text, "en")):
            if not surface.strip():
                continue
            norm = normalize_text(surface)
            if not norm or any(a.norm == norm for a in aliases):
                continue
            base_prior = 1.0 if trust_tier == "official_authoritative" else 0.85
            prior = min(base_prior, derive_surface_prior(surface, is_official=True, kind="official_name"))
            if trust_tier != "official_authoritative" and prior > 0.35:
                prior = 0.55
            aliases.append(AliasSurface(surface.strip(), norm, prior, "official_name", lang, True))
        for surface, lang, alias_kind, _tier in aliases_by_entity.get(str(entity_id), []):
            if not surface.strip():
                continue
            norm = normalize_text(surface)
            if not norm or any(a.norm == norm and a.kind == alias_kind for a in aliases):
                continue
            kind_label = alias_kind
            if alias_kind.startswith("community"):
                kind_label = "community_curated"
            elif alias_kind.startswith("derived"):
                kind_label = "derived_short"
            prior = derive_surface_prior(surface, is_official=False, kind=kind_label)
            aliases.append(AliasSurface(surface.strip(), norm, prior, alias_kind, lang, False))
        fields: list[FieldEntry] = []
        for context_kind, text_key, zh_ctx, en_ctx in contexts_by_entity.get(str(entity_id), []):
            pieces = [p.strip() for p in (zh_ctx, en_ctx) if p and p.strip()]
            text = " | ".join(pieces)
            if text:
                fields.append(FieldEntry(f"ctx:{context_kind}:{text_key}", context_kind, text, "L2"))
        summary = str(gloss or "").strip()
        if summary:
            fields.insert(0, FieldEntry("semantic_summary", "semantic_summary", summary, "L2"))
        cards.append(
            EntityCard(
                entity_id=str(entity_id),
                entity_type=str(entity_type),
                zh_hans=zh_text,
                zh_hant=zh_text,
                en=en_text,
                fields=fields,
                aliases=aliases,
                semantic_summary=summary,
                field_role=str(entity_type),
                metadata={"trust_tier": str(trust_tier)},
            )
        )

    relations = [
        Relation(str(src), str(rtype), str(dst), "", "")
        for src, rtype, dst in relation_rows
    ]
    annotate_ordinary_surfaces(cards)
    return KnowledgeSource(
        cards=cards,
        relations=relations,
        metadata={
            "source_kind": "knowledge_db",
            "cards": len(cards),
            "aliases": len(aliases_rows),
            "contexts": len(context_rows),
            "relations": len(relations),
        },
    )


# ---------------------------------------------------------------------------
# Index building and retrieval engine
# ---------------------------------------------------------------------------


RELATION_WEIGHTS = {
    "mentions_term": 0.35,
    "references_term": 0.35,
    "has_role_tag": 0.45,
    "voiced_by": 0.1,
    "pronoun_from_sex": 0.1,
    "variant_of": 0.7,
    "skill_of": 0.95,
    "has_combat_skill": 0.95,
    "has_resonance_ability": 0.9,
    "ability_of": 0.95,
    "chain_of": 0.95,
    "passive_of": 0.95,
    "child_of_area": 0.9,
    "in_country": 0.9,
    "belongs_to_country": 0.9,
    "belongs_to_faction": 0.85,
    "belongs_to_influence": 0.85,
    "contains_influence": 0.85,
    "uses_weapon": 0.9,
    "has_element": 0.9,
    "same_sonata_group": 0.85,
    "has_echo": 0.8,
    "has_lore_item": 0.7,
    "lore_of": 0.7,
    "has_outfit": 0.6,
    "outfit_of": 0.6,
}


def relation_weight(relation_type: str) -> float:
    return RELATION_WEIGHTS.get(relation_type, 0.6)


def _card_fingerprint(source: KnowledgeSource) -> str:
    digest = hashlib.sha256()
    for card in source.cards:
        digest.update(card.entity_id.encode("utf-8"))
        digest.update(b"\0")
        digest.update(card.entity_type.encode("utf-8"))
        digest.update(b"\0")
        digest.update(card.zh_hans.encode("utf-8"))
        digest.update(b"\0")
        digest.update(card.zh_hant.encode("utf-8"))
        digest.update(b"\0")
        digest.update(card.en.encode("utf-8"))
        digest.update(b"\0")
        for alias in card.aliases:
            digest.update(f"{alias.norm}:{alias.prior:.4f}:{alias.kind}".encode("utf-8"))
            digest.update(b"\x01")
        for entry in card.fields:
            digest.update(f"{entry.field_role}:{entry.layer}:".encode("utf-8"))
            digest.update(entry.text.encode("utf-8"))
            digest.update(b"\x02")
        digest.update(b"\n")
    for rel in sorted(
        (r.src_id, r.relation_type, r.dst_id, r.label_zh, r.label_en)
        for r in source.relations
    ):
        digest.update("\t".join(rel).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _file_sha256(path: Path | None) -> str | None:
    if path is None:
        return None
    if not path.is_file():
        raise ProbeError(f"precomputed vectors file not found: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class IndexConfig:
    dense_dim: int = DEFAULT_DENSE_DIM
    token_dim: int = DEFAULT_TOKEN_DIM
    max_doc_tokens: int = 6
    max_query_tokens: int = 8
    vectors_path: Path | None = None
    query_vectors_path: Path | None = None


class RetrievalIndex:
    """On-disk index wrapper: FTS5 BM25 + int8 dense + int8 token vectors."""

    def __init__(self, source: KnowledgeSource, index_dir: Path, config: IndexConfig):
        self.source = source
        self.cards = source.cards
        self.index_dir = index_dir
        self.config = config
        self.by_id = {card.entity_id: idx for idx, card in enumerate(self.cards)}
        self.card_by_id = {card.entity_id: card for card in self.cards}
        self.fingerprint = _card_fingerprint(source)
        self.fts_path = index_dir / "fts5.sqlite"
        self.dense_path = index_dir / "dense_int8.bin"
        self.token_path = index_dir / "token_int8.bin"
        self.manifest_path = index_dir / "manifest.json"
        self.encoder = HashCharNgramEncoder(config.dense_dim)
        self.token_encoder = HashCharNgramEncoder(config.token_dim)
        self.encoder_name = self.encoder.name
        self.token_encoder_name = self.token_encoder.name
        self.vectors_sha256 = _file_sha256(config.vectors_path)
        self.vector_source = (
            "precomputed_jsonl" if config.vectors_path is not None else self.encoder_name
        )
        self._fts_con: sqlite3.Connection | None = None
        self._surface_by_first: dict[str, list[AliasSurface]] = defaultdict(list)
        self._surfaces: dict[str, list[tuple[int, AliasSurface]]] = defaultdict(list)
        self._adjacency: dict[str, list[tuple[str, str, float]]] = defaultdict(list)
        self._dense_vectors: list[bytes] = []
        self._dense_scales: array.array[float] = array.array("f")
        self._dense_postings_docs: list[array.array[int]] = []
        self._dense_postings_vals: list[array.array[int]] = []
        self._token_blobs: list[bytes] = []
        self._token_counts: array.array[int] = array.array("H")
        self._token_scales: array.array[float] = array.array("f")
        self._token_offsets: array.array[int] = array.array("I")
        self._query_vectors: dict[str, tuple[list[int], float, list[tuple[list[int], float]]]] = {}
        self._dense_loaded = False
        self._build_surfaces()
        self._build_adjacency()
        self._load_or_build()

    # -- construction helpers ------------------------------------------------

    def _build_surfaces(self) -> None:
        for idx, card in enumerate(self.cards):
            for alias in card.aliases:
                if not alias.norm:
                    continue
                self._surface_by_first[alias.norm[0]].append(alias)
                self._surfaces[alias.norm].append((idx, alias))

    def _build_adjacency(self) -> None:
        for rel in self.source.relations:
            if rel.src_id not in self.by_id or rel.dst_id not in self.by_id:
                continue
            weight = relation_weight(rel.relation_type)
            self._adjacency[rel.src_id].append((rel.dst_id, rel.relation_type, weight))
            self._adjacency[rel.dst_id].append((rel.src_id, rel.relation_type, weight))

    def _manifest_payload(self) -> dict[str, Any]:
        return {
            "schema": "wuwaterm-retrieval-index-v1",
            "fingerprint": self.fingerprint,
            "cards": len(self.cards),
            "dense_dim": self.config.dense_dim,
            "token_dim": self.config.token_dim,
            "max_doc_tokens": self.config.max_doc_tokens,
            "encoder": self.encoder_name,
            "token_encoder": self.token_encoder_name,
            "vector_source": self.vector_source,
            "vectors_sha256": self.vectors_sha256,
            "vectors_file": self.config.vectors_path.name if self.config.vectors_path else None,
            "fts_ready": self.fts_path.is_file(),
            "dense_ready": self.dense_path.is_file(),
            "token_ready": self.token_path.is_file(),
        }

    def _load_or_build(self) -> None:
        self.index_dir.mkdir(parents=True, exist_ok=True)
        manifest_ok = False
        if self.manifest_path.is_file():
            try:
                manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                manifest = {}
            manifest_ok = (
                isinstance(manifest, dict)
                and manifest.get("fingerprint") == self.fingerprint
                and manifest.get("dense_dim") == self.config.dense_dim
                and manifest.get("token_dim") == self.config.token_dim
                and manifest.get("max_doc_tokens") == self.config.max_doc_tokens
                and manifest.get("encoder") == self.encoder_name
                and manifest.get("token_encoder") == self.token_encoder_name
                and manifest.get("vector_source") == self.vector_source
                and manifest.get("vectors_sha256") == self.vectors_sha256
                and manifest.get("fts_ready") is True
                and manifest.get("dense_ready") is True
                and manifest.get("token_ready") is True
            )
        if not manifest_ok:
            self._build_fts()
            self._build_dense_and_tokens()
            self.manifest_path.write_text(
                json.dumps(self._manifest_payload(), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
    def ensure_dense_loaded(self) -> None:
        if self._dense_loaded:
            return
        self._load_dense_and_tokens()
        self._load_query_vectors()
        self._dense_loaded = True

    def _build_fts(self) -> None:
        if self.fts_path.exists():
            self.fts_path.unlink()
        con = sqlite3.connect(self.fts_path)
        try:
            con.execute(
                "CREATE VIRTUAL TABLE cards_fts USING fts5("
                "entity_id UNINDEXED, names, semantic, fields, relations, "
                "tokenize='unicode61')"
            )
            relation_labels: dict[str, list[str]] = defaultdict(list)
            for rel in self.source.relations:
                target = self.card_by_id.get(rel.dst_id)
                label = rel.label_zh or (target.zh_hans if target else rel.dst_id)
                relation_labels[rel.src_id].append(f"{rel.relation_type} {label}".strip())
            rows: list[tuple[str, str, str, str, str]] = []
            for card in self.cards:
                name_text = " ".join(
                    [card.zh_hans, card.zh_hant, card.en, *(a.surface for a in card.aliases)]
                )
                field_text = " ".join(f"{entry.field_role} {entry.text}" for entry in card.fields)
                relation_text = " ".join(relation_labels.get(card.entity_id, ()))
                rows.append(
                    (
                        card.entity_id,
                        " ".join(tokenize_terms(name_text)),
                        " ".join(tokenize_terms(card.semantic_summary)),
                        " ".join(tokenize_terms(field_text)),
                        " ".join(tokenize_terms(relation_text)),
                    )
                )
            con.executemany(
                "INSERT INTO cards_fts(entity_id, names, semantic, fields, relations) "
                "VALUES (?,?,?,?,?)",
                rows,
            )
            con.commit()
        finally:
            con.close()

    def _load_external_dense_vectors(self) -> dict[str, tuple[list[int], float]] | None:
        path = self.config.vectors_path
        if path is None:
            return None
        if not path.is_file():
            raise ProbeError(f"precomputed vectors file not found: {path}")
        loaded: dict[str, tuple[list[int], float]] = {}
        with path.open("r", encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ProbeError(f"{path}:{line_no}: invalid JSON: {exc}") from exc
                entity_id = str(item.get("entity_id") or item.get("card_id") or "")
                raw = item.get("vector")
                if not entity_id or not isinstance(raw, list) or len(raw) != self.config.dense_dim:
                    raise ProbeError(
                        f"{path}:{line_no}: vector must have {self.config.dense_dim} components"
                    )
                if all(isinstance(v, int) for v in raw):
                    vector = [max(-127, min(127, int(v))) for v in raw]
                    scale = float(item.get("scale") or 1.0)
                else:
                    vector, scale = quantize_vector([float(v) for v in raw])
                loaded[entity_id] = (vector, scale)
        return loaded

    def _load_external_token_vectors(self) -> dict[str, list[tuple[list[int], float]]] | None:
        path = self.config.vectors_path
        if path is None or not path.is_file():
            return None
        loaded: dict[str, list[tuple[list[int], float]]] = {}
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                item = json.loads(line)
                entity_id = str(item.get("entity_id") or item.get("card_id") or "")
                raw = item.get("tokens")
                if not entity_id or not isinstance(raw, list):
                    continue
                tokens: list[tuple[list[int], float]] = []
                for token in raw:
                    if not isinstance(token, dict):
                        continue
                    vector = token.get("vector")
                    if not isinstance(vector, list) or len(vector) != self.config.token_dim:
                        continue
                    if all(isinstance(v, int) for v in vector):
                        tokens.append(
                            (
                                [max(-127, min(127, int(v))) for v in vector],
                                float(token.get("scale") or 1.0),
                            )
                        )
                    else:
                        tokens.append(quantize_vector([float(v) for v in vector]))
                if tokens:
                    loaded[entity_id] = tokens
        return loaded

    def _build_dense_and_tokens(self) -> None:
        external_dense = self._load_external_dense_vectors()
        external_tokens = self._load_external_token_vectors()
        dense_vectors: list[tuple[str, list[int], float]] = []
        token_rows: list[tuple[list[tuple[list[int], float]]]] = []
        for card in self.cards:
            if external_dense is not None and card.entity_id in external_dense:
                vector, scale = external_dense[card.entity_id]
            else:
                text = " ".join(
                    [card.zh_hans, card.zh_hant, card.en, card.semantic_summary]
                    + [entry.text for entry in card.fields[:4]]
                )
                vector, scale = self.encoder.encode(text)
            dense_vectors.append((card.entity_id, vector, scale))
            if external_tokens is not None and card.entity_id in external_tokens:
                token_rows.append((external_tokens[card.entity_id],))
            else:
                units = _card_token_units(card, self.config.max_doc_tokens)
                token_vectors = [self.token_encoder.encode_token(unit) for unit in units]
                token_rows.append((token_vectors,))

        with self.dense_path.open("wb") as handle:
            handle.write(_DENSE_MAGIC)
            handle.write(struct.pack("<HHI", self.config.dense_dim, 0, len(dense_vectors)))
            for entity_id, vector, scale in dense_vectors:
                encoded = entity_id.encode("utf-8")
                handle.write(struct.pack("<H", len(encoded)))
                handle.write(encoded)
                handle.write(struct.pack("<f", scale))
                handle.write(struct.pack(f"<{self.config.dense_dim}b", *vector))

        with self.token_path.open("wb") as handle:
            handle.write(_TOKEN_MAGIC)
            handle.write(struct.pack("<HHI", self.config.token_dim, 0, len(token_rows)))
            for (token_vectors,) in token_rows:
                handle.write(struct.pack("<H", len(token_vectors)))
                for vector, scale in token_vectors:
                    handle.write(struct.pack("<f", scale))
                    handle.write(struct.pack(f"<{self.config.token_dim}b", *vector))

    def _load_dense_and_tokens(self) -> None:
        self._dense_vectors = []
        self._dense_scales = array.array("f")
        postings_docs = [array.array("I") for _ in range(self.config.dense_dim)]
        postings_vals = [array.array("b") for _ in range(self.config.dense_dim)]
        with self.dense_path.open("rb") as handle:
            magic = handle.read(len(_DENSE_MAGIC))
            if magic != _DENSE_MAGIC:
                raise ProbeError(f"corrupt dense index magic at {self.dense_path}")
            dim, _reserved, count = struct.unpack("<HHI", handle.read(8))
            if dim != self.config.dense_dim or count != len(self.cards):
                raise ProbeError("dense index shape does not match the card source")
            for _ in range(count):
                (id_len,) = struct.unpack("<H", handle.read(2))
                handle.read(id_len)
                (scale,) = struct.unpack("<f", handle.read(4))
                blob = handle.read(dim)
                self._dense_vectors.append(blob)
                self._dense_scales.append(scale)
                doc_idx = len(self._dense_vectors) - 1
                for dim_idx, raw in enumerate(blob):
                    if raw:
                        value = raw if raw < 128 else raw - 256
                        postings_docs[dim_idx].append(doc_idx)
                        postings_vals[dim_idx].append(value)
        self._dense_postings_docs = postings_docs
        self._dense_postings_vals = postings_vals

        self._token_blobs = []
        self._token_counts = array.array("H")
        self._token_scales = array.array("f")
        self._token_offsets = array.array("I")
        with self.token_path.open("rb") as handle:
            magic = handle.read(len(_TOKEN_MAGIC))
            if magic != _TOKEN_MAGIC:
                raise ProbeError(f"corrupt token index magic at {self.token_path}")
            dim, _reserved, count = struct.unpack("<HHI", handle.read(8))
            if dim != self.config.token_dim or count != len(self.cards):
                raise ProbeError("token index shape does not match the card source")
            offset = 0
            for _ in range(count):
                (token_count,) = struct.unpack("<H", handle.read(2))
                self._token_counts.append(token_count)
                self._token_offsets.append(offset)
                blob_parts = bytearray()
                for _token in range(token_count):
                    (scale,) = struct.unpack("<f", handle.read(4))
                    self._token_scales.append(scale)
                    blob_parts.extend(handle.read(dim))
                self._token_blobs.append(bytes(blob_parts))
                offset += token_count

    def _load_query_vectors(self) -> None:
        path = self.config.query_vectors_path
        if path is None:
            return
        if not path.is_file():
            raise ProbeError(f"query vectors file not found: {path}")
        with path.open("r", encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                item = json.loads(line)
                case_id = str(item.get("case_id") or item.get("id") or "")
                raw = item.get("vector")
                if not case_id or not isinstance(raw, list) or len(raw) != self.config.dense_dim:
                    raise ProbeError(
                        f"{path}:{line_no}: query vector needs case_id and {self.config.dense_dim} values"
                    )
                if all(isinstance(v, int) for v in raw):
                    vector = [max(-127, min(127, int(v))) for v in raw]
                    scale = float(item.get("scale") or 1.0)
                else:
                    vector, scale = quantize_vector([float(v) for v in raw])
                tokens: list[tuple[list[int], float]] = []
                raw_tokens = item.get("tokens")
                if isinstance(raw_tokens, list):
                    for token in raw_tokens:
                        if not isinstance(token, dict):
                            continue
                        token_vector = token.get("vector")
                        if not isinstance(token_vector, list) or len(token_vector) != self.config.token_dim:
                            continue
                        if all(isinstance(v, int) for v in token_vector):
                            tokens.append(
                                (
                                    [max(-127, min(127, int(v))) for v in token_vector],
                                    float(token.get("scale") or 1.0),
                                )
                            )
                        else:
                            tokens.append(quantize_vector([float(v) for v in token_vector]))
                self._query_vectors[case_id] = (vector, scale, tokens)

    # -- index artifacts -----------------------------------------------------

    @property
    def fts_connection(self) -> sqlite3.Connection:
        if self._fts_con is None:
            self._fts_con = sqlite3.connect(f"file:{self.fts_path}?mode=ro", uri=True)
        return self._fts_con

    def close(self) -> None:
        if self._fts_con is not None:
            self._fts_con.close()
            self._fts_con = None

    def artifact_sizes(self, include_dense: bool) -> dict[str, int]:
        sizes = {"fts5": self.fts_path.stat().st_size if self.fts_path.is_file() else 0}
        if include_dense:
            sizes["dense"] = self.dense_path.stat().st_size if self.dense_path.is_file() else 0
            sizes["tokens"] = self.token_path.stat().st_size if self.token_path.is_file() else 0
        return sizes

    # -- query primitives ----------------------------------------------------

    def sparse_query(self, text: str, *, limit: int = 80) -> dict[int, float]:
        tokens = list(dict.fromkeys(tokenize_terms(text)))[:64]
        if not tokens:
            return {}
        match_expr = " OR ".join(f'"{token}"' for token in tokens)
        sql = (
            "SELECT entity_id, bm25(cards_fts, 8.0, 3.0, 1.5, 1.0) AS score "
            "FROM cards_fts WHERE cards_fts MATCH ? "
            "ORDER BY score LIMIT ?"
        )
        try:
            rows = self.fts_connection.execute(sql, (match_expr, limit)).fetchall()
        except sqlite3.Error:
            return {}
        scores: dict[int, float] = {}
        for entity_id, raw in rows:
            idx = self.by_id.get(str(entity_id))
            if idx is None:
                continue
            score = -float(raw)
            if score > 0:
                scores[idx] = score
        return scores

    def anchor_matches(
        self, query: str, *, min_prior: float = 0.0
    ) -> list[tuple[int, AliasSurface]]:
        """Find entity surfaces in the normalized query with boundary checks."""
        norm = normalize_text(query)
        if not norm:
            return []
        results: list[tuple[int, AliasSurface]] = []
        seen: set[tuple[int, str]] = set()
        for start, char in enumerate(norm):
            for alias in self._surface_by_first.get(char, ()):
                if alias.prior < min_prior:
                    continue
                surface = alias.norm
                if not norm.startswith(surface, start):
                    continue
                end = start + len(surface)
                if _LATIN_SURFACE_RE.match(surface) and any(c.isalpha() for c in surface):
                    before = norm[start - 1] if start > 0 else ""
                    after = norm[end] if end < len(norm) else ""
                    if before and (before.isalnum() or before == "_"):
                        continue
                    if after and (after.isalnum() or after == "_"):
                        continue
                key = (start, alias.norm)
                if key in seen:
                    continue
                seen.add(key)
                for idx, entry in self._surfaces.get(alias.norm, ()):
                    if entry.prior >= min_prior:
                        results.append((idx, entry))
        return results

    def query_anchor_scores(self, query: str) -> tuple[dict[int, float], dict[int, list[str]]]:
        scores: dict[int, float] = {}
        surfaces: dict[int, list[str]] = defaultdict(list)
        for idx, alias in self.anchor_matches(query):
            kind_weight = 1.0 if alias.is_official else 0.85
            scores[idx] = scores.get(idx, 0.0) + alias.prior * kind_weight
            if alias.surface not in surfaces[idx]:
                surfaces[idx].append(alias.surface)
        return scores, surfaces

    def gated_anchor_matches(
        self,
        query: str,
        *,
        min_prior: float,
        domain_context: bool,
    ) -> list[tuple[int, AliasSurface]]:
        """Anchors passing both the prior floor and the ordinary-word gate.

        Ordinary words (single CJK characters, the pinned ordinary CJK word
        slice, common English words and voice-actor fragments) require at
        least one domain cue in the query before they can anchor retrieval.
        """
        matches: list[tuple[int, AliasSurface]] = []
        for idx, alias in self.anchor_matches(query, min_prior=min_prior):
            if alias.ordinary and not domain_context:
                continue
            matches.append((idx, alias))
        return matches

    def graph_expansion(
        self,
        query: str,
        anchor_scores: dict[int, float],
        *,
        max_hops: int = 2,
        max_anchors: int = 5,
        decay: float = 0.55,
        max_neighbors_per_node: int = 16,
    ) -> tuple[dict[int, float], dict[int, list[str]]]:
        if not anchor_scores:
            return {}, {}
        top_anchors = sorted(anchor_scores.items(), key=lambda kv: kv[1], reverse=True)[:max_anchors]
        max_anchor_score = max((v for _, v in top_anchors), default=1.0) or 1.0
        graph_scores: dict[int, float] = {}
        paths: dict[int, list[str]] = defaultdict(list)
        for seed_idx, seed_raw in top_anchors:
            seed_id = self.cards[seed_idx].entity_id
            frontier: list[tuple[str, float, str]] = [
                (seed_id, min(1.0, seed_raw / max_anchor_score), self.cards[seed_idx].display_name())
            ]
            visited = {seed_id: 1.0}
            for hop in range(1, max_hops + 1):
                next_frontier: list[tuple[str, float, str]] = []
                for node_id, weight, path in frontier:
                    neighbors = sorted(
                        self._adjacency.get(node_id, ()),
                        key=lambda item: item[2],
                        reverse=True,
                    )[:max_neighbors_per_node]
                    for neighbor_id, relation_type, edge_weight in neighbors:
                        if neighbor_id in visited and visited[neighbor_id] >= weight * decay * edge_weight:
                            continue
                        new_weight = weight * decay * edge_weight
                        if new_weight <= 0.01:
                            continue
                        visited[neighbor_id] = max(visited.get(neighbor_id, 0.0), new_weight)
                        neighbor_idx = self.by_id.get(neighbor_id)
                        if neighbor_idx is not None:
                            graph_scores[neighbor_idx] = max(
                                graph_scores.get(neighbor_idx, 0.0), new_weight
                            )
                            neighbor_name = self.cards[neighbor_idx].display_name()
                            path_text = f"{path} -[{relation_type}]-> {neighbor_name}"
                            if path_text not in paths[neighbor_idx]:
                                paths[neighbor_idx].append(path_text)
                        if hop < max_hops:
                            next_frontier.append((neighbor_id, new_weight, path_text if neighbor_idx is not None else path))
                frontier = next_frontier[: max(1, max_neighbors_per_node * max_anchors)]
        return graph_scores, paths

    def dense_search(
        self, query: str, *, case_id: str | None = None
    ) -> tuple[dict[int, float], list[tuple[list[int], float]]]:
        self.ensure_dense_loaded()
        if case_id and case_id in self._query_vectors:
            q_vec, q_scale, q_tokens = self._query_vectors[case_id]
        else:
            q_vec, q_scale = self.encoder.encode(query)
            q_tokens = [
                self.token_encoder.encode_token(unit)
                for unit in _query_token_units(query, self.config.max_query_tokens)
            ]
        n_cards = len(self.cards)
        accum = [0] * n_cards
        for dim_idx, q_raw in enumerate(q_vec):
            if not q_raw:
                continue
            docs = self._dense_postings_docs[dim_idx]
            vals = self._dense_postings_vals[dim_idx]
            for doc_idx, doc_val in zip(docs, vals):
                accum[doc_idx] += q_raw * doc_val
        scores: dict[int, float] = {}
        for doc_idx, dot in enumerate(accum):
            if not dot:
                continue
            score = dot * q_scale * self._dense_scales[doc_idx]
            if score > 0.0:
                scores[doc_idx] = score
        return scores, q_tokens

    def late_interaction_scores(
        self,
        candidate_idxs: Iterable[int],
        query_tokens: Sequence[tuple[list[int], float]],
    ) -> dict[int, float]:
        self.ensure_dense_loaded()
        if not query_tokens:
            return {}
        scores: dict[int, float] = {}
        for idx in candidate_idxs:
            if idx < 0 or idx >= len(self._token_blobs):
                continue
            token_count = self._token_counts[idx]
            if token_count <= 0:
                continue
            offset = self._token_offsets[idx]
            blob = self._token_blobs[idx]
            dim = self.config.token_dim
            doc_tokens: list[tuple[list[int], float]] = []
            for t in range(token_count):
                start = t * dim
                if start + dim > len(blob):
                    break
                raw = blob[start : start + dim]
                vector = [_INT8_DECODE[b] for b in raw]
                token_scales_index = offset + t
                if token_scales_index >= len(self._token_scales):
                    break
                doc_tokens.append((vector, self._token_scales[token_scales_index]))
            scores[idx] = maxsim_score(query_tokens, doc_tokens)
        return scores


# ---------------------------------------------------------------------------
# Demand recognition (P2)
# ---------------------------------------------------------------------------


TYPE_CUES_ZH: dict[str, tuple[str, ...]] = {
    "resonator": ("共鸣者", "角色", "声痕", "漂泊者", "令尹", "执花", "将军", "岁主", "主C", "副C"),
    "skill": ("技能", "共鸣技能", "共鸣解放", "变奏技能", "延奏技能", "共鸣回路", "普攻", "重击"),
    "combat_skill": ("技能", "共鸣技能", "共鸣解放", "变奏技能", "延奏技能", "共鸣回路", "普攻", "重击"),
    "weapon": ("武器", "长刃", "迅刀", "佩枪", "臂铠", "音感仪", "专武"),
    "echo_skill": ("声骸技能", "声骸"),
    "echo": ("声骸技能", "声骸"),
    "sonata_fetter": ("声骸套", "套装", "合鸣", "二件套", "五件套", "二件", "五件"),
    "area": ("区域", "地点", "地图", "上层", "下层", "广场", "街道", "港口", "山顶"),
    "geography": ("区域", "地点", "地图", "上层", "下层", "广场", "街道", "港口"),
    "country": ("国家", "国度", "城邦"),
    "influence": ("组织", "阵营", "势力", "机构"),
    "monster": ("敌人", "怪物", "残象", "首领", "Boss"),
    "resonant_chain": ("共鸣链", "链"),
    "weapon_passive": ("武器被动", "被动"),
    "term": ("术语", "词条", "名词"),
    "element": ("属性", "衍射", "湮灭", "热熔", "冷凝", "导电", "气动"),
    "role_tag": ("定位", "标签", "职责"),
}

TYPE_CUES_EN: dict[str, tuple[str, ...]] = {
    "resonator": ("resonator", "rover", "sentinel"),
    "skill": ("resonance skill", "resonance liberation", "forte", "basic attack"),
    "combat_skill": ("resonance skill", "resonance liberation", "forte"),
    "weapon": ("broadblade", "rectifier", "gauntlets", "pistols", "signature weapon"),
    "echo_skill": ("echo skill",),
    "echo": ("echo skill",),
    "sonata_fetter": ("sonata", "sonata effect", "5-piece", "2-piece"),
    "area": ("wuthering waves map",),
    "geography": ("wuthering waves map",),
    "country": (),
    "influence": (),
    "monster": ("tacet discord",),
    "resonant_chain": ("resonance chain", "chain node"),
    "weapon_passive": ("weapon passive",),
    "term": (),
    "element": ("spectro", "havoc", "fusion", "glacio", "electro", "aero"),
    "role_tag": (),
}


def infer_type_hints(query: str) -> list[str]:
    norm = normalize_text(query)
    hints: list[str] = []
    for entity_type, cues in TYPE_CUES_ZH.items():
        if any(cue.casefold() in norm for cue in cues):
            hints.append(entity_type)
    for entity_type, cues in TYPE_CUES_EN.items():
        if any(re.search(rf"(?<![a-z0-9]){re.escape(cues_word)}(?![a-z0-9])", norm) for cues_word in cues):
            if entity_type not in hints:
                hints.append(entity_type)
    return hints


@dataclass(frozen=True)
class DemandItem:
    surface: str | None
    entity_type_hints: tuple[str, ...]
    semantic_question: str
    confidence: float
    source: str = "heuristic"
    matched_entity_ids: tuple[str, ...] = ()


@dataclass
class DemandAnalysis:
    items: list[DemandItem]
    entity_type_hints: list[str]
    extractor: str
    would_call_llm: bool = False
    llm_calls: int = 0


class DemandExtractor(Protocol):
    name: str

    def extract(self, query: str, index: RetrievalIndex) -> DemandAnalysis: ...


class HeuristicDemandExtractor:
    name = "heuristic"

    def __init__(self, *, min_surface_prior: float = DEFAULT_MIN_SURFACE_PRIOR):
        self.min_surface_prior = min_surface_prior

    def extract(self, query: str, index: RetrievalIndex) -> DemandAnalysis:
        type_hints = infer_type_hints(query)
        domain_context = bool(type_hints)
        items: list[DemandItem] = []
        seen_surfaces: set[str] = set()
        matches = index.gated_anchor_matches(
            query, min_prior=self.min_surface_prior, domain_context=domain_context
        )
        grouped: dict[str, list[tuple[int, AliasSurface]]] = defaultdict(list)
        for idx, alias in matches:
            grouped[alias.norm].append((idx, alias))
        for surface_norm, entries in sorted(grouped.items(), key=lambda kv: -len(kv[0])):
            surface = entries[0][1].surface
            entities = sorted({index.cards[idx].entity_id for idx, _ in entries})
            confidence = max(alias.prior for _, alias in entries)
            items.append(
                DemandItem(
                    surface=surface,
                    entity_type_hints=tuple(type_hints),
                    semantic_question=query,
                    confidence=confidence,
                    source="surface",
                    matched_entity_ids=tuple(entities),
                )
            )
            seen_surfaces.add(surface_norm)
        for match in _QUOTED_RE.finditer(query):
            candidate = match.group(1).strip()
            if not candidate:
                continue
            norm = normalize_text(candidate)
            if norm in seen_surfaces:
                continue
            items.append(
                DemandItem(
                    surface=candidate,
                    entity_type_hints=tuple(type_hints),
                    semantic_question=query,
                    confidence=0.55,
                    source="quoted",
                )
            )
            seen_surfaces.add(norm)
        if type_hints:
            items.append(
                DemandItem(
                    surface=None,
                    entity_type_hints=tuple(type_hints),
                    semantic_question=query,
                    confidence=0.5 if items else 0.4,
                    source="cue",
                )
            )
        elif not items:
            # No surface, quote or domain cue: keep a very weak semantic
            # demand so P2 can still find strong field evidence, but score
            # gating will usually abstain on out-of-domain text.
            items.append(
                DemandItem(
                    surface=None,
                    entity_type_hints=(),
                    semantic_question=query,
                    confidence=0.1,
                    source="semantic",
                )
            )
        return DemandAnalysis(items=items, entity_type_hints=type_hints, extractor=self.name)


LLM_DEMAND_SYSTEM_PROMPT = (
    "You extract domain-knowledge demands for Wuthering Waves translation. "
    "Return only a JSON object with key 'demands': a list of objects with "
    "'surface' (string or null), 'entity_type_hints' (list of strings), "
    "'semantic_question' (string) and 'confidence' (0..1). Identify only "
    "expressions that need official game knowledge; never answer the question."
)


def build_llm_demand_messages(query: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": LLM_DEMAND_SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps({"query": query}, ensure_ascii=False)},
    ]


class LlmDemandExtractor:
    """Optional JSON demand extractor; fail-closed and never runs on --dry-run."""

    name = "llm"

    def __init__(
        self,
        *,
        heuristic: HeuristicDemandExtractor,
        base_url: str | None,
        model: str | None,
        api_key: str | None,
        dry_run: bool,
        max_calls: int,
        timeout_seconds: float = 20.0,
    ):
        self.heuristic = heuristic
        self.base_url = (base_url or "").rstrip("/")
        self.model = model or ""
        self.api_key = api_key or ""
        self.dry_run = dry_run
        self.max_calls = max_calls
        self.timeout_seconds = timeout_seconds
        self.calls = 0

    def extract(self, query: str, index: RetrievalIndex) -> DemandAnalysis:
        if self.dry_run:
            analysis = self.heuristic.extract(query, index)
            return DemandAnalysis(
                items=analysis.items,
                entity_type_hints=analysis.entity_type_hints,
                extractor="llm_dry_run_fallback_heuristic",
                would_call_llm=True,
                llm_calls=0,
            )
        if not self.base_url or not self.model:
            raise ProbeError(
                "--demand-extractor llm requires --llm-base-url and --llm-model (or use --dry-run)"
            )
        if self.max_calls <= 0 or self.calls >= self.max_calls:
            raise ProbeError("LLM demand extractor call budget exhausted or not set")
        payload = {
            "model": self.model,
            "temperature": 0,
            "messages": build_llm_demand_messages(query),
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        self.calls += 1
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                body = json.loads(response.read().decode("utf-8"))
            content = body["choices"][0]["message"]["content"]
            parsed = json.loads(content)
        except Exception:
            fallback = self.heuristic.extract(query, index)
            return DemandAnalysis(
                items=fallback.items,
                entity_type_hints=fallback.entity_type_hints,
                extractor="llm_fallback_heuristic",
                llm_calls=1,
            )
        items: list[DemandItem] = []
        for entry in parsed.get("demands") or []:
            if not isinstance(entry, dict):
                continue
            surface = entry.get("surface")
            hints = entry.get("entity_type_hints") or []
            semantic_question = str(entry.get("semantic_question") or query)
            try:
                confidence = max(0.0, min(1.0, float(entry.get("confidence", 0.5))))
            except (TypeError, ValueError):
                confidence = 0.5
            items.append(
                DemandItem(
                    surface=str(surface) if surface else None,
                    entity_type_hints=tuple(str(h) for h in hints if isinstance(h, str)),
                    semantic_question=semantic_question,
                    confidence=confidence,
                    source="llm",
                )
            )
        merged_hints = list(dict.fromkeys([*infer_type_hints(query), *(h for item in items for h in item.entity_type_hints)]))
        return DemandAnalysis(
            items=items,
            entity_type_hints=merged_hints,
            extractor="llm",
            llm_calls=1,
        )


# ---------------------------------------------------------------------------
# Retrieval paradigms and supply assembly
# ---------------------------------------------------------------------------


@dataclass
class RetrievalResult:
    entity_ids: list[str]
    scores: list[float]
    supply: list[dict[str, Any]]
    status: str = "resolved"
    matched_surfaces: list[str] = field(default_factory=list)
    gated_surfaces: list[str] = field(default_factory=list)
    diagnostics: dict[str, Any] = field(default_factory=dict)


def _normalize_map(scores: dict[int, float]) -> dict[int, float]:
    if not scores:
        return {}
    maximum = max(scores.values())
    if maximum <= 0:
        return {}
    return {idx: max(0.0, value) / maximum for idx, value in scores.items()}


def _field_overlap(query_tokens: set[str], text: str) -> float:
    if not query_tokens:
        return 0.0
    field_tokens = set(tokenize_terms(text))
    if not field_tokens:
        return 0.0
    overlap = len(query_tokens & field_tokens)
    if overlap == 0:
        return 0.0
    return overlap / math.sqrt(len(field_tokens))


def _preferred_roles(type_hints: Sequence[str]) -> set[str]:
    roles: set[str] = set()
    mapping = {
        "resonator": {"role_bio", "introduction", "role_tag_desc", "semantic_summary"},
        "skill": {"skill_attribute", "skill_describe", "skill_resume", "combat_skill", "role_bio"},
        "combat_skill": {"skill_attribute", "skill_describe", "skill_resume", "semantic_summary"},
        "weapon": {"weapon_desc", "weapon_bg", "semantic_summary"},
        "echo_skill": {"echo_skill_desc", "echo_skill_simple", "semantic_summary"},
        "sonata_fetter": {"fetter_effect", "fetter_simple", "semantic_summary"},
        "area": {"introduction", "country_desc", "semantic_summary"},
        "geography": {"introduction", "country_desc", "semantic_summary"},
        "term": {"term_desc", "glossary_desc", "semantic_summary"},
        "monster": {"monster_desc", "monster_undiscovered", "semantic_summary"},
        "resonant_chain": {"chain_effect", "semantic_summary"},
    }
    for hint in type_hints:
        roles.update(mapping.get(hint, ()))
    return roles


def build_supply(
    index: RetrievalIndex,
    query: str,
    ranked: Sequence[tuple[int, float]],
    *,
    relation_paths: dict[int, list[str]] | None = None,
    type_hints: Sequence[str] = (),
    max_entities: int = DEFAULT_SUPPLY_ENTITIES,
    max_supply_chars: int = DEFAULT_MAX_SUPPLY_CHARS,
    max_field_chars: int = DEFAULT_MAX_FIELD_CHARS,
    max_fields_per_entity: int = 2,
) -> list[dict[str, Any]]:
    query_tokens = set(tokenize_terms(query))
    preferred = _preferred_roles(type_hints)
    budget = max_supply_chars
    supply: list[dict[str, Any]] = []
    relation_paths = relation_paths or {}

    def add_item(entity_id: str, field_role: str, layer: str, text: str) -> bool:
        nonlocal budget
        text = " ".join(text.split())
        if not text:
            return False
        if budget <= 0:
            return False
        if len(text) > budget:
            text = text[: max(0, budget - 1)].rstrip() + "…"
        if len(text) > max_field_chars and field_role not in {"identity"}:
            text = text[: max(0, max_field_chars - 1)].rstrip() + "…"
        if len(text) > budget:
            text = text[:budget]
        if len(text) < 12 and field_role != "identity":
            return False
        supply.append(
            {
                "entity_id": entity_id,
                "field_role": field_role,
                "layer": layer,
                "text": text,
            }
        )
        budget -= len(text) + 24  # separator/header allowance
        return True

    for idx, _score in ranked[:max_entities]:
        card = index.cards[idx]
        add_item(card.entity_id, "identity", "L1", f"{card.entity_id} | {card.entity_type} | {card.display_name()}")
        if budget <= 0:
            break
        scored_fields: list[tuple[float, int, FieldEntry]] = []
        for order, entry in enumerate(card.fields):
            role_bonus = 1.2 if entry.field_role in preferred else 0.0
            score = _field_overlap(query_tokens, entry.text) + role_bonus
            scored_fields.append((score, -order, entry))
        scored_fields.sort(key=lambda item: (item[0], item[1]), reverse=True)
        chosen = 0
        for score, _order, entry in scored_fields:
            if chosen >= max_fields_per_entity:
                break
            if add_item(card.entity_id, entry.field_role, entry.layer, entry.text):
                chosen += 1
        paths = relation_paths.get(idx, [])
        if paths and budget > 0:
            add_item(card.entity_id, "relation", "L3", " ; ".join(paths[:2]))
        if budget <= 0:
            break
    return supply


class RetrievalEngine:
    def __init__(
        self,
        index: RetrievalIndex,
        *,
        top_k: int = DEFAULT_TOP_K,
        min_surface_prior: float = DEFAULT_MIN_SURFACE_PRIOR,
        supply_entities: int = DEFAULT_SUPPLY_ENTITIES,
        max_supply_chars: int = DEFAULT_MAX_SUPPLY_CHARS,
        max_field_chars: int = DEFAULT_MAX_FIELD_CHARS,
        late_interaction: bool = True,
        sparse_candidates: int = 80,
        late_interaction_candidates: int = 20,
        p1_weight: float = 0.50,
        p2_weight: float = 0.15,
        p3_weight: float = 0.35,
        demand_extractor: DemandExtractor | None = None,
    ):
        self.index = index
        self.top_k = top_k
        self.min_surface_prior = min_surface_prior
        self.supply_entities = supply_entities
        self.max_supply_chars = max_supply_chars
        self.max_field_chars = max_field_chars
        self.late_interaction = late_interaction
        self.sparse_candidates = sparse_candidates
        self.late_interaction_candidates = late_interaction_candidates
        self.p1_weight = p1_weight
        self.p2_weight = p2_weight
        self.p3_weight = p3_weight
        self.demand_extractor = demand_extractor or HeuristicDemandExtractor(
            min_surface_prior=min_surface_prior
        )

    # -- shared query state --------------------------------------------------

    def _sparse_normalized(self, query: str) -> dict[int, float]:
        return _normalize_map(self.index.sparse_query(query, limit=self.sparse_candidates))

    def _p1_components(
        self, query: str
    ) -> tuple[dict[int, float], dict[int, float], dict[int, float], dict[int, list[str]]]:
        anchor_scores, _anchor_surfaces = self.index.query_anchor_scores(query)
        sparse_scores = self._sparse_normalized(query)
        graph_scores, graph_paths = self.index.graph_expansion(query, anchor_scores)
        return (
            _normalize_map(anchor_scores),
            sparse_scores,
            _normalize_map(graph_scores),
            graph_paths,
        )

    def _p1_range(self, query: str) -> tuple[dict[int, float], dict[int, list[str]], list[str], list[str]]:
        anchor_norm, sparse_norm, graph_norm, graph_paths = self._p1_components(query)
        combined: dict[int, float] = {}
        for idx in set(anchor_norm) | set(sparse_norm) | set(graph_norm):
            combined[idx] = (
                0.45 * anchor_norm.get(idx, 0.0)
                + 0.25 * sparse_norm.get(idx, 0.0)
                + 0.30 * graph_norm.get(idx, 0.0)
            )
        matched_surfaces: list[str] = []
        gated_surfaces: list[str] = []
        for _idx, alias in self.index.anchor_matches(query):
            label = alias.norm
            if alias.prior >= self.min_surface_prior:
                if label not in matched_surfaces:
                    matched_surfaces.append(label)
            elif label not in gated_surfaces:
                gated_surfaces.append(label)
        return combined, graph_paths, matched_surfaces, gated_surfaces

    # -- paradigm methods ----------------------------------------------------

    def retrieve_p1(self, query: str) -> RetrievalResult:
        combined, graph_paths, matched_surfaces, gated_surfaces = self._p1_range(query)
        ranked = sorted(combined.items(), key=lambda kv: kv[1], reverse=True)[: self.top_k]
        entity_ids = [self.index.cards[idx].entity_id for idx, _ in ranked]
        supply = build_supply(
            self.index,
            query,
            ranked,
            relation_paths=graph_paths,
            max_entities=self.supply_entities,
            max_supply_chars=self.max_supply_chars,
            max_field_chars=self.max_field_chars,
        )
        status = "resolved" if ranked else "abstain"
        return RetrievalResult(
            entity_ids=entity_ids,
            scores=[round(score, 6) for _, score in ranked],
            supply=supply,
            status=status,
            matched_surfaces=matched_surfaces,
            gated_surfaces=gated_surfaces,
            diagnostics={"paradigm": "p1"},
        )

    def _p2_raw(
        self, query: str, *, analysis: DemandAnalysis | None = None
    ) -> tuple[dict[int, float], DemandAnalysis, dict[int, float], dict[int, float]]:
        analysis = analysis or self.demand_extractor.extract(query, self.index)
        sparse_norm = self._sparse_normalized(query)
        domain_context = bool(analysis.entity_type_hints)
        filtered_anchors: dict[int, float] = {}
        for idx, alias in self.index.gated_anchor_matches(
            query, min_prior=self.min_surface_prior, domain_context=domain_context
        ):
            filtered_anchors[idx] = filtered_anchors.get(idx, 0.0) + alias.prior
        anchor_norm = _normalize_map(filtered_anchors)
        type_hints = set(analysis.entity_type_hints)
        combined: dict[int, float] = {}
        pool = set(sparse_norm) | set(anchor_norm)
        for idx in pool:
            card = self.index.cards[idx]
            sparse_score = sparse_norm.get(idx, 0.0)
            anchor_score = anchor_norm.get(idx, 0.0)
            type_bonus = 0.15 if card.entity_type in type_hints else 0.0
            combined[idx] = 0.60 * sparse_score + 0.40 * anchor_score + type_bonus
        # Normalize against the strongest possible satisfied combination.
        if combined:
            top_raw = max(combined.values())
            if top_raw > 0:
                combined = {idx: min(1.0, value / top_raw) for idx, value in combined.items()}
        return combined, analysis, sparse_norm, anchor_norm

    def retrieve_p2(self, query: str) -> RetrievalResult:
        combined, analysis, _sparse, _anchor = self._p2_raw(query)
        ranked_all = sorted(combined.items(), key=lambda kv: kv[1], reverse=True)
        # Demand evidence gate: a weak semantic-only demand with no surface and
        # no domain type cue must abstain rather than invent a match.
        demand_strength = max((item.confidence for item in analysis.items), default=0.0)
        has_surface_demand = any(item.surface for item in analysis.items)
        if not ranked_all:
            status = "abstain"
            ranked: list[tuple[int, float]] = []
        elif not has_surface_demand and not analysis.entity_type_hints and demand_strength < 0.3:
            status = "abstain"
            ranked = []
        else:
            top_score = ranked_all[0][1]
            second_score = ranked_all[1][1] if len(ranked_all) > 1 else 0.0
            # A low top score without a verified surface or domain hint is
            # weak evidence; keep it ambiguous rather than resolving it.
            ambiguous = False
            if has_surface_demand and second_score >= 0.90 * top_score and len(ranked_all) > 1:
                top_idx = ranked_all[0][0]
                second_idx = ranked_all[1][0]
                top_card = self.index.cards[top_idx]
                second_card = self.index.cards[second_idx]
                if top_card.entity_type == second_card.entity_type:
                    ambiguous = True
            if top_score < 0.35:
                status = "abstain"
                ranked = []
            elif ambiguous:
                status = "ambiguous"
                ranked = ranked_all[: self.top_k]
            else:
                status = "resolved"
                ranked = ranked_all[: self.top_k]
        entity_ids = [self.index.cards[idx].entity_id for idx, _ in ranked]
        supply = (
            build_supply(
                self.index,
                query,
                ranked,
                type_hints=analysis.entity_type_hints,
                max_entities=self.supply_entities,
                max_supply_chars=self.max_supply_chars,
                max_field_chars=self.max_field_chars,
            )
            if ranked
            else []
        )
        return RetrievalResult(
            entity_ids=entity_ids,
            scores=[round(score, 6) for _, score in ranked],
            supply=supply,
            status=status,
            matched_surfaces=[
                item.surface for item in analysis.items if item.surface
            ],
            diagnostics={
                "paradigm": "p2",
                "extractor": analysis.extractor,
                "demand_count": len(analysis.items),
                "would_call_llm": analysis.would_call_llm,
                "llm_calls": analysis.llm_calls,
            },
        )

    def _p3_scores(
        self, query: str, *, case_id: str | None = None
    ) -> tuple[dict[int, float], dict[int, float], dict[int, float], dict[int, float]]:
        sparse_norm = self._sparse_normalized(query)
        dense_scores, query_tokens = self.index.dense_search(query, case_id=case_id)
        dense_norm = _normalize_map(dense_scores)
        candidate_idxs = set(sparse_norm) | set(dense_norm)
        # Include anchored names even when dense/BM25 scores are low.
        anchor_scores, _ = self.index.query_anchor_scores(query)
        anchor_norm = _normalize_map(anchor_scores)
        candidate_idxs |= set(anchor_norm)
        li_norm: dict[int, float] = {}
        if self.late_interaction and query_tokens:
            top_for_li = sorted(
                candidate_idxs,
                key=lambda idx: (
                    sparse_norm.get(idx, 0.0) * 0.5
                    + dense_norm.get(idx, 0.0) * 0.5
                    + anchor_norm.get(idx, 0.0) * 0.25
                ),
                reverse=True,
            )[: self.late_interaction_candidates]
            li_scores = self.index.late_interaction_scores(top_for_li, query_tokens)
            li_norm = _normalize_map(li_scores)
        combined: dict[int, float] = {}
        pool = set(sparse_norm) | set(dense_norm) | set(anchor_norm)
        for idx in pool:
            sparse_part = 0.70 * sparse_norm.get(idx, 0.0) + 0.30 * anchor_norm.get(idx, 0.0)
            dense_part = dense_norm.get(idx, 0.0)
            if self.late_interaction and li_norm:
                combined[idx] = 0.45 * sparse_part + 0.30 * dense_part + 0.25 * li_norm.get(idx, 0.0)
            else:
                combined[idx] = 0.58 * sparse_part + 0.42 * dense_part
        return combined, sparse_norm, dense_norm, li_norm

    def retrieve_p3(self, query: str, *, case_id: str | None = None) -> RetrievalResult:
        combined, sparse_norm, dense_norm, li_norm = self._p3_scores(query, case_id=case_id)
        ranked = sorted(combined.items(), key=lambda kv: kv[1], reverse=True)[: self.top_k]
        entity_ids = [self.index.cards[idx].entity_id for idx, _ in ranked]
        supply = build_supply(
            self.index,
            query,
            ranked,
            max_entities=self.supply_entities,
            max_supply_chars=self.max_supply_chars,
            max_field_chars=self.max_field_chars,
        )
        return RetrievalResult(
            entity_ids=entity_ids,
            scores=[round(score, 6) for _, score in ranked],
            supply=supply,
            status="resolved" if ranked else "abstain",
            diagnostics={
                "paradigm": "p3",
                "encoder": self.index.encoder.name,
                "late_interaction": self.late_interaction,
                "dense_dim": self.index.config.dense_dim,
                "token_dim": self.index.config.token_dim,
                "sparse_candidates": len(sparse_norm),
                "dense_candidates": len(dense_norm),
                "li_candidates": len(li_norm),
            },
        )

    def retrieve_p4(self, query: str, *, case_id: str | None = None) -> RetrievalResult:
        _p1_scores, _p1_paths, matched_surfaces, gated_surfaces = self._p1_range(query)
        p2_raw, analysis, _sparse2, _anchor2 = self._p2_raw(query)
        p3_scores, _sparse3, _dense3, _li3 = self._p3_scores(query, case_id=case_id)
        sparse_norm = self._sparse_normalized(query)
        domain_context = bool(analysis.entity_type_hints)
        demand_strength = max((item.confidence for item in analysis.items), default=0.0)
        has_surface_demand = any(item.surface for item in analysis.items)

        gated_matches = self.index.gated_anchor_matches(
            query, min_prior=self.min_surface_prior, domain_context=domain_context
        )
        gated_anchors_raw: dict[int, float] = {}
        for idx, alias in gated_matches:
            kind_weight = 1.0 if alias.is_official else 0.85
            gated_anchors_raw[idx] = gated_anchors_raw.get(idx, 0.0) + alias.prior * kind_weight
        anchor_norm = _normalize_map(gated_anchors_raw)
        graph_raw, graph_paths = self.index.graph_expansion(query, gated_anchors_raw)
        graph_norm = _normalize_map(graph_raw)
        high_prior_anchors = set(gated_anchors_raw)
        graph_candidates = set(graph_norm)

        # Noise gate: only high-prior/context-supported anchors, graph
        # neighbours expanded from them, and demand-supported candidates pass.
        allowed = set(high_prior_anchors) | graph_candidates
        p2_allowed = set()
        if analysis.items and (has_surface_demand or domain_context) and demand_strength >= 0.35:
            p2_allowed = {
                idx
                for idx, _ in sorted(p2_raw.items(), key=lambda kv: kv[1], reverse=True)[: self.top_k]
            }
            allowed |= p2_allowed

        all_anchor_idxs = {idx for idx, _alias in self.index.anchor_matches(query)}
        low_prior_only = {
            idx
            for idx in all_anchor_idxs
            if idx not in high_prior_anchors
            and idx not in graph_candidates
            and idx not in p2_allowed
        }
        allowed -= low_prior_only

        if not allowed:
            return RetrievalResult(
                entity_ids=[],
                scores=[],
                supply=[],
                status="abstain",
                matched_surfaces=matched_surfaces,
                gated_surfaces=gated_surfaces,
                diagnostics={
                    "paradigm": "p4",
                    "gate": "surface_prior",
                    "allowed_entities": 0,
                    "gated_low_prior_only": len(low_prior_only),
                },
            )

        combined: dict[int, float] = {}
        for idx in allowed:
            p1_score = (
                0.45 * anchor_norm.get(idx, 0.0)
                + 0.25 * sparse_norm.get(idx, 0.0)
                + 0.30 * graph_norm.get(idx, 0.0)
            )
            p2_score = p2_raw.get(idx, 0.0) ** 2
            p3_score = p3_scores.get(idx, 0.0) ** 2
            combined[idx] = (
                self.p1_weight * p1_score
                + self.p2_weight * p2_score
                + self.p3_weight * p3_score
            )
        ranked = sorted(combined.items(), key=lambda kv: kv[1], reverse=True)[: self.top_k]
        if not ranked or ranked[0][1] < 0.12:
            status = "abstain"
            ranked = []
        else:
            status = "resolved"
        entity_ids = [self.index.cards[idx].entity_id for idx, _ in ranked]
        supply = (
            build_supply(
                self.index,
                query,
                ranked,
                relation_paths=graph_paths,
                type_hints=analysis.entity_type_hints,
                max_entities=self.supply_entities,
                max_supply_chars=self.max_supply_chars,
                max_field_chars=self.max_field_chars,
            )
            if ranked
            else []
        )
        return RetrievalResult(
            entity_ids=entity_ids,
            scores=[round(score, 6) for _, score in ranked],
            supply=supply,
            status=status,
            matched_surfaces=matched_surfaces,
            gated_surfaces=gated_surfaces,
            diagnostics={
                "paradigm": "p4",
                "gate": "surface_prior",
                "allowed_entities": len(allowed),
                "low_prior_only": len(low_prior_only),
                "demand_extractor": analysis.extractor,
                "would_call_llm": analysis.would_call_llm,
                "llm_calls": analysis.llm_calls,
            },
        )

    def retrieve(self, paradigm: str, query: str, *, case_id: str | None = None) -> RetrievalResult:
        if paradigm == "p1":
            return self.retrieve_p1(query)
        if paradigm == "p2":
            return self.retrieve_p2(query)
        if paradigm == "p3":
            return self.retrieve_p3(query, case_id=case_id)
        if paradigm == "p4":
            return self.retrieve_p4(query, case_id=case_id)
        raise ProbeError(f"unknown paradigm {paradigm!r}")


# ---------------------------------------------------------------------------
# Evaluation metrics, memory and VPS gates
# ---------------------------------------------------------------------------


def load_cases(path: Path) -> tuple[str, list[dict[str, Any]]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        dataset = str(raw.get("dataset") or path.stem)
        cases = raw.get("cases") or raw.get("samples") or []
    elif isinstance(raw, list):
        dataset = path.stem
        cases = raw
    else:
        raise ProbeError(f"unsupported cases file shape: {path}")
    if not isinstance(cases, list):
        raise ProbeError(f"cases file {path} does not contain a case list")
    normalized: list[dict[str, Any]] = []
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise ProbeError(f"case[{index}] is not an object")
        query = str(case.get("query") or case.get("source") or "").strip()
        if not query:
            raise ProbeError(f"case[{index}] lacks query/source text")
        normalized.append(
            {
                "id": str(case.get("id") or f"case-{index}"),
                "category": str(case.get("category") or "uncategorized"),
                "query": query,
                "answerable": bool(case.get("answerable", bool(case.get("expected_entity_ids")))),
                "expected_entity_ids": [str(x) for x in case.get("expected_entity_ids") or []],
                "relevance": {
                    str(k): float(v) for k, v in (case.get("relevance") or {}).items()
                },
                "forbidden_entity_ids": [str(x) for x in case.get("forbidden_entity_ids") or []],
                "direction": str(case.get("direction") or ""),
            }
        )
    if not normalized:
        raise ProbeError(f"cases file {path} contains no cases")
    return dataset, normalized


def build_name_alias_map(source: KnowledgeSource) -> dict[str, set[str]]:
    name_map: dict[str, set[str]] = defaultdict(set)
    for card in source.cards:
        for alias in card.aliases:
            if alias.norm:
                name_map[alias.norm].add(card.entity_id)
    return name_map


def map_expected_ids(
    cases: Sequence[dict[str, Any]],
    source: KnowledgeSource,
    legacy_kb_path: Path,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Map legacy knowledge.db fixture IDs to card IDs by exact official name."""
    card_name_map = build_name_alias_map(source)
    try:
        con = sqlite3.connect(f"file:{legacy_kb_path}?mode=ro", uri=True)
        with con:
            legacy_names = {
                str(entity_id): (str(zh or ""), str(en or ""))
                for entity_id, zh, en in con.execute(
                    "SELECT entity_id, zh, en FROM kb_entities"
                )
            }
        con.close()
    except sqlite3.Error as exc:
        raise ProbeError(f"cannot read legacy KB for ID mapping: {exc}") from exc

    def map_ids(ids: Sequence[str]) -> tuple[set[str], set[str], dict[str, set[str]]]:
        mapped: set[str] = set()
        unmapped: set[str] = set()
        per_id: dict[str, set[str]] = {}
        for entity_id in ids:
            names = legacy_names.get(entity_id)
            targets: set[str] = set()
            if names:
                zh, en = names
                for surface in (zh, en):
                    norm = normalize_text(surface)
                    if norm:
                        targets |= card_name_map.get(norm, set())
            per_id[entity_id] = targets
            if targets:
                mapped |= targets
            else:
                unmapped.add(entity_id)
        return mapped, unmapped, per_id

    mapped_cases: list[dict[str, Any]] = []
    total_expected_refs = mapped_expected_refs = 0
    total_forbidden_refs = mapped_forbidden_refs = 0
    for case in cases:
        expected_mapped, expected_unmapped, expected_per_id = map_ids(case["expected_entity_ids"])
        forbidden_mapped, forbidden_unmapped, _forbidden_per_id = map_ids(case["forbidden_entity_ids"])
        total_expected_refs += len(case["expected_entity_ids"])
        mapped_expected_refs += len(case["expected_entity_ids"]) - len(expected_unmapped)
        total_forbidden_refs += len(case["forbidden_entity_ids"])
        mapped_forbidden_refs += len(case["forbidden_entity_ids"]) - len(forbidden_unmapped)
        relevance: dict[str, float] = {}
        for original_id, value in case["relevance"].items():
            for mapped_id in expected_per_id.get(original_id, set()):
                if mapped_id in expected_mapped:
                    relevance[mapped_id] = max(relevance.get(mapped_id, 0.0), float(value))
        for mapped_id in expected_mapped:
            relevance.setdefault(mapped_id, 1.0)
        evaluation_excluded = bool(case["answerable"] and not expected_mapped)
        mapped_cases.append(
            {
                **case,
                "expected_entity_ids": sorted(expected_mapped),
                "forbidden_entity_ids": sorted(forbidden_mapped),
                "relevance": relevance,
                "answerable": bool(case["answerable"] and expected_mapped),
                "evaluation_excluded": evaluation_excluded,
                "unmapped_expected_entity_ids": sorted(expected_unmapped),
                "unmapped_forbidden_entity_ids": sorted(forbidden_unmapped),
            }
        )
    mapping_meta = {
        "expected_refs_total": total_expected_refs,
        "expected_refs_mapped": mapped_expected_refs,
        "expected_refs_unmapped": total_expected_refs - mapped_expected_refs,
        "forbidden_refs_total": total_forbidden_refs,
        "forbidden_refs_mapped": mapped_forbidden_refs,
        "forbidden_refs_unmapped": total_forbidden_refs - mapped_forbidden_refs,
        "answerable_cases_excluded_unmapped": sum(
            1 for case in mapped_cases if case["evaluation_excluded"]
        ),
    }
    return mapped_cases, mapping_meta


def _recall_at(ranked: Sequence[str], expected: set[str], k: int) -> float:
    if not expected:
        return 0.0
    seen = ranked[:k]
    hits = len({eid for eid in seen if eid in expected})
    return hits / len(expected)


def _mrr_at(ranked: Sequence[str], expected: set[str], k: int = 10) -> float:
    if not expected:
        return 0.0
    for position, entity_id in enumerate(ranked[:k], 1):
        if entity_id in expected:
            return 1.0 / position
    return 0.0


def _ndcg_at(ranked: Sequence[str], expected: set[str], relevance: dict[str, float], k: int = 10) -> float:
    if not expected:
        return 0.0
    dcg = 0.0
    for position, entity_id in enumerate(ranked[:k], 1):
        if entity_id in expected:
            rel = relevance.get(entity_id, 1.0)
            dcg += (2**rel - 1) / math.log2(position + 1)
    ideal = sorted((relevance.get(eid, 1.0) for eid in expected), reverse=True)[:k]
    idcg = sum((2**rel - 1) / math.log2(position + 1) for position, rel in enumerate(ideal, 1))
    return dcg / idcg if idcg > 0 else 0.0


def evaluate_results(
    cases: Sequence[dict[str, Any]],
    results: Sequence[RetrievalResult],
) -> dict[str, Any]:
    answerable_rows: list[dict[str, Any]] = []
    unanswerable_rows: list[dict[str, Any]] = []
    forbidden_rows: list[dict[str, Any]] = []
    status_counts = Counter()
    supply_chars: list[int] = []
    supply_items_count: list[int] = []
    supply_expected_total = 0
    supply_name_hits = 0
    supply_knowledge_hits = 0
    supply_evidence_total = 0
    supply_evidence_expected = 0
    supply_forbidden_cases = 0
    excluded_cases = 0
    for case, result in zip(cases, results):
        if case.get("evaluation_excluded"):
            excluded_cases += 1
            continue
        expected = set(case["expected_entity_ids"])
        forbidden = set(case["forbidden_entity_ids"])
        ranked = result.entity_ids
        status_counts[result.status] += 1
        chars = sum(len(item["text"]) for item in result.supply)
        supply_chars.append(chars)
        supply_items_count.append(len(result.supply))
        if forbidden:
            forbidden_rows.append(
                {
                    "id": case["id"],
                    "hit_at_5": bool(forbidden & set(ranked[:5])),
                    "hit_at_10": bool(forbidden & set(ranked[:10])),
                    "supply_hit": any(item["entity_id"] in forbidden for item in result.supply),
                }
            )
            if any(item["entity_id"] in forbidden for item in result.supply):
                supply_forbidden_cases += 1
        if case["answerable"]:
            answerable_rows.append(
                {
                    "id": case["id"],
                    "category": case["category"],
                    "recall@1": _recall_at(ranked, expected, 1),
                    "recall@3": _recall_at(ranked, expected, 3),
                    "recall@5": _recall_at(ranked, expected, 5),
                    "recall@10": _recall_at(ranked, expected, 10),
                    "mrr": _mrr_at(ranked, expected, 10),
                    "ndcg@10": _ndcg_at(ranked, expected, case["relevance"], 10),
                    "any_hit@5": bool(expected & set(ranked[:5])),
                }
            )
            supply_by_entity: dict[str, set[str]] = defaultdict(set)
            for item in result.supply:
                supply_by_entity[item["entity_id"]].add(item["layer"])
                if item["field_role"] != "identity":
                    supply_evidence_total += 1
                    if item["entity_id"] in expected:
                        supply_evidence_expected += 1
                else:
                    supply_evidence_total += 1
                    if item["entity_id"] in expected:
                        supply_evidence_expected += 1
            for entity_id in expected:
                supply_expected_total += 1
                layers = supply_by_entity.get(entity_id, set())
                if "L1" in layers:
                    supply_name_hits += 1
                if layers & {"L2", "L3"}:
                    supply_knowledge_hits += 1
        else:
            if not forbidden:
                unanswerable_rows.append(
                    {
                        "id": case["id"],
                        "nonempty": bool(ranked),
                    }
                )
    def mean(values: Sequence[float]) -> float:
        return round(statistics.mean(values), 6) if values else 0.0

    def percentile(values: Sequence[float], fraction: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        if len(ordered) == 1:
            return round(ordered[0], 3)
        position = (len(ordered) - 1) * fraction
        lower = int(math.floor(position))
        upper = int(math.ceil(position))
        if lower == upper:
            return round(ordered[lower], 3)
        return round(ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower), 3)

    metrics = {
        "excluded_cases": excluded_cases,
        "answerable_cases": len(answerable_rows),
        "unanswerable_cases": len(unanswerable_rows),
        "forbidden_cases": len(forbidden_rows),
        "recall@1": mean([row["recall@1"] for row in answerable_rows]),
        "recall@3": mean([row["recall@3"] for row in answerable_rows]),
        "recall@5": mean([row["recall@5"] for row in answerable_rows]),
        "recall@10": mean([row["recall@10"] for row in answerable_rows]),
        "mrr": mean([row["mrr"] for row in answerable_rows]),
        "ndcg@10": mean([row["ndcg@10"] for row in answerable_rows]),
        "answerable_any_hit@5": mean([1.0 if row["any_hit@5"] else 0.0 for row in answerable_rows]),
        "unanswerable_nonempty_rate": mean([1.0 if row["nonempty"] else 0.0 for row in unanswerable_rows]),
        "forbidden_hit_rate@5": mean([1.0 if row["hit_at_5"] else 0.0 for row in forbidden_rows]),
        "forbidden_hit_rate@10": mean([1.0 if row["hit_at_10"] else 0.0 for row in forbidden_rows]),
        "forbidden_supply_rate": mean([1.0 if row["supply_hit"] else 0.0 for row in forbidden_rows]),
        "supply_name_coverage": round(
            supply_name_hits / supply_expected_total if supply_expected_total else 0.0, 6
        ),
        "supply_knowledge_coverage": round(
            supply_knowledge_hits / supply_expected_total if supply_expected_total else 0.0, 6
        ),
        "supply_item_precision": round(
            supply_evidence_expected / supply_evidence_total if supply_evidence_total else 0.0, 6
        ),
        "supply_chars_p50": percentile(supply_chars, 0.50),
        "supply_chars_p95": percentile(supply_chars, 0.95),
        "status_counts": dict(sorted(status_counts.items())),
        "by_category": {},
    }
    for category in sorted({row["category"] for row in answerable_rows}):
        rows = [row for row in answerable_rows if row["category"] == category]
        metrics["by_category"][category] = {
            "cases": len(rows),
            "recall@1": mean([row["recall@1"] for row in rows]),
            "recall@3": mean([row["recall@3"] for row in rows]),
            "recall@5": mean([row["recall@5"] for row in rows]),
            "mrr": mean([row["mrr"] for row in rows]),
            "ndcg@10": mean([row["ndcg@10"] for row in rows]),
        }
    return metrics


def read_proc_memory() -> dict[str, float]:
    rss_kib = hwm_kib = None
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    rss_kib = float(line.split()[1])
                elif line.startswith("VmHWM:"):
                    hwm_kib = float(line.split()[1])
    except OSError:
        pass
    if rss_kib is None:
        import resource

        rss_kib = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        hwm_kib = rss_kib
    return {
        "rss_mib": (rss_kib or 0.0) / 1024.0,
        "hwm_mib": (hwm_kib or rss_kib or 0.0) / 1024.0,
    }


def evaluate_vps_gate(
    *,
    rss_delta_mib: float,
    latency_p95_ms: float,
    index_disk_bytes: int,
    latency_samples: int = 0,
    resource_group: str | None = None,
    rss_limit_mib: float = VPS_RSS_DELTA_LIMIT_MIB,
    p95_limit_ms: float = VPS_QUERY_P95_LIMIT_MS,
) -> dict[str, Any]:
    valid_samples = isinstance(latency_samples, int) and latency_samples > 0
    finite_values = (
        math.isfinite(rss_delta_mib)
        and math.isfinite(latency_p95_ms)
        and rss_delta_mib >= 0
        and latency_p95_ms >= 0
        and index_disk_bytes >= 0
    )
    rss_ok = bool(valid_samples and finite_values and rss_delta_mib <= rss_limit_mib)
    latency_ok = bool(valid_samples and finite_values and latency_p95_ms <= p95_limit_ms)
    verdict = "Go" if (rss_ok and latency_ok) else "No-Go"
    return {
        "rss_limit_mib": rss_limit_mib,
        "p95_limit_ms": p95_limit_ms,
        "rss_delta_mib": round(rss_delta_mib, 3),
        "latency_p95_ms": round(latency_p95_ms, 3),
        "latency_samples": max(0, int(latency_samples)),
        "sample_gate": "pass" if valid_samples else "fail",
        "index_disk_mib": round(index_disk_bytes / (1024 * 1024), 3),
        "resource_group": resource_group,
        "rss_gate": "pass" if rss_ok else "fail",
        "latency_gate": "pass" if latency_ok else "fail",
        "resource_verdict": verdict,
        "production_default_gate": (
            "resource_go; dev_net_must_fix_benefit_pending_w1_4"
            if verdict == "Go"
            else "resource_no_go"
        ),
        "sample_error": None if valid_samples else "no_latency_samples",
    }


def percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    position = (len(ordered) - 1) * fraction
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return round(ordered[lower], 3)
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower), 3)


# ---------------------------------------------------------------------------
# Reporting and CLI
# ---------------------------------------------------------------------------


def _print_summary(report: dict[str, Any]) -> None:
    print(f"dataset: {report['dataset']}  cases={report['cases']}  source={report['source']['kind']}")
    if report.get("id_mapping"):
        mapping = report["id_mapping"]
        print(
            "id mapping: expected {mapped}/{total} mapped, forbidden {fmapped}/{ftotal} mapped".format(
                mapped=mapping["expected_refs_mapped"],
                total=mapping["expected_refs_total"],
                fmapped=mapping["forbidden_refs_mapped"],
                ftotal=mapping["forbidden_refs_total"],
            )
        )
    header = (
        f"{'paradigm':<8} {'group':<10} {'R@1':>7} {'R@3':>7} {'R@5':>7} {'MRR':>7} {'nDCG@10':>8} "
        f"{'knowledge':>9} {'prec':>6} {'unans':>6} {'forb@5':>7} {'RSSΔMiB':>8} {'p95ms':>7} {'diskMiB':>8} {'gate':>10}"
    )
    print(header)
    print("-" * len(header))
    for item in report["paradigms"]:
        metrics = item["metrics"]
        gate = item["vps_gate"]
        group = "fts" if item["performance"].get("resource_group") == "p1_p2_fts_only" else "fts+dense"
        print(
            f"{item['name']:<8} {group:<10} {metrics['recall@1']*100:6.2f}% {metrics['recall@3']*100:6.2f}% "
            f"{metrics['recall@5']*100:6.2f}% {metrics['mrr']*100:6.2f}% {metrics['ndcg@10']*100:7.2f}% "
            f"{metrics['supply_knowledge_coverage']*100:8.2f}% {metrics['supply_item_precision']*100:5.1f}% "
            f"{metrics['unanswerable_nonempty_rate']*100:5.1f}% {metrics['forbidden_hit_rate@5']*100:6.1f}% "
            f"{gate['rss_delta_mib']:8.2f} {gate['latency_p95_ms']:7.2f} {gate['index_disk_mib']:8.2f} "
            f"{gate['resource_verdict']:>10}"
        )
    print()
    print("VPS resource gates: RSS delta <= 120 MiB, query p95 <= 80 ms (Go/No-Go table above).")
    print("Dev net must-fix benefit gate is W1-4; resource Go alone does not make a production default.")


def run_probe(args: argparse.Namespace) -> dict[str, Any]:
    if args.iterations <= 0:
        raise ProbeError("--iterations must be positive; refusing to report a gate with zero latency samples")
    dataset, cases = load_cases(Path(args.cases))
    baseline_mem = read_proc_memory()
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if args.index_dir:
        index_dir = Path(args.index_dir)
    else:
        temp_dir = tempfile.TemporaryDirectory(prefix="wuwa-retrieval-probe-")
        index_dir = Path(temp_dir.name)
    try:
        start_load = time.perf_counter()
        if args.cards:
            source = load_cards_from_jsonl(
                Path(args.cards),
                mined_knowledge=Path(args.mined_knowledge) if args.mined_knowledge else None,
                hant_aliases=Path(args.hant_aliases) if args.hant_aliases else None,
            )
        elif args.knowledge_db:
            source = load_cards_from_knowledge_db(Path(args.knowledge_db))
        else:
            raise ProbeError("one of --knowledge-db or --cards is required")
        config = IndexConfig(
            dense_dim=args.dense_dim,
            token_dim=args.token_dim,
            max_doc_tokens=args.max_doc_tokens,
            max_query_tokens=args.max_query_tokens,
            vectors_path=Path(args.vectors) if args.vectors else None,
            query_vectors_path=Path(args.query_vectors) if args.query_vectors else None,
        )
        index = RetrievalIndex(source, index_dir, config)
        planned_paradigms = ["p1", "p2", "p3", "p4"] if args.paradigm == "all" else [args.paradigm]
        load_ms_sparse = (time.perf_counter() - start_load) * 1000.0
        gc.collect()
        sparse_mem = read_proc_memory()
        sparse_perf = {
            "load_ms": round(load_ms_sparse, 2),
            "baseline_rss_mib": round(baseline_mem["rss_mib"], 3),
            "loaded_rss_mib": round(sparse_mem["rss_mib"], 3),
            "rss_delta_mib": round(max(0.0, sparse_mem["rss_mib"] - baseline_mem["rss_mib"]), 3),
            "vmhwm_delta_mib": round(max(0.0, sparse_mem["hwm_mib"] - baseline_mem["rss_mib"]), 3),
            "resource_group": "p1_p2_fts_only",
            "dense_index_loaded": False,
        }

        if args.build_index:
            report = {
                "schema": SCHEMA_VERSION,
                "dataset": dataset,
                "cases": len(cases),
                "source": {"kind": source.metadata.get("source_kind"), **source.metadata},
                "build_only": True,
                "index_dir_used": bool(args.index_dir),
                "load_ms": round(load_ms_sparse, 2),
                "index_artifacts": {
                    "bytes": index.artifact_sizes(True),
                    "total_disk_mib": round(sum(index.artifact_sizes(True).values()) / (1024 * 1024), 3),
                },
                "performance": {
                    "baseline_rss_mib": round(baseline_mem["rss_mib"], 3),
                    "sparse_only": sparse_perf,
                    "with_dense_int8": None,
                },
            }
            index.close()
            return report

        if args.map_expected_from_kb and source.metadata.get("source_kind") != "knowledge_db":
            cases, id_mapping = map_expected_ids(cases, source, Path(args.map_expected_from_kb))
        else:
            id_mapping = None

        extractor: DemandExtractor
        if args.demand_extractor == "llm":
            api_key = os.environ.get(args.llm_api_key_env, "")
            extractor = LlmDemandExtractor(
                heuristic=HeuristicDemandExtractor(min_surface_prior=args.min_surface_prior),
                base_url=args.llm_base_url,
                model=args.llm_model,
                api_key=api_key,
                dry_run=args.dry_run,
                max_calls=args.llm_max_calls,
            )
        else:
            extractor = HeuristicDemandExtractor(min_surface_prior=args.min_surface_prior)

        engine = RetrievalEngine(
            index,
            top_k=args.top_k,
            min_surface_prior=args.min_surface_prior,
            supply_entities=args.supply_entities,
            max_supply_chars=args.max_supply_chars,
            max_field_chars=args.max_field_chars,
            late_interaction=args.late_interaction,
            sparse_candidates=args.sparse_candidates,
            late_interaction_candidates=args.late_interaction_candidates,
            p1_weight=args.p1_weight,
            p2_weight=args.p2_weight,
            p3_weight=args.p3_weight,
            demand_extractor=extractor,
        )
        dense_perf: dict[str, Any] | None = None
        dense_measured = False

        def ensure_dense_measured() -> dict[str, Any]:
            nonlocal dense_perf, dense_measured
            if dense_measured and dense_perf is not None:
                return dense_perf
            dense_load_started = time.perf_counter()
            index.ensure_dense_loaded()
            dense_load_ms = (time.perf_counter() - dense_load_started) * 1000.0
            # Dense group load time is sparse load + dense load only; it must
            # not include P1/P2 warmup or query time when --paradigm all runs.
            load_ms_dense = load_ms_sparse + dense_load_ms
            gc.collect()
            dense_mem = read_proc_memory()
            dense_perf = {
                "load_ms": round(load_ms_dense, 2),
                "baseline_rss_mib": round(baseline_mem["rss_mib"], 3),
                "loaded_rss_mib": round(dense_mem["rss_mib"], 3),
                "rss_delta_mib": round(max(0.0, dense_mem["rss_mib"] - baseline_mem["rss_mib"]), 3),
                "vmhwm_delta_mib": round(max(0.0, dense_mem["hwm_mib"] - baseline_mem["rss_mib"]), 3),
                "resource_group": "p3_p4_with_dense_int8",
                "dense_index_loaded": True,
            }
            dense_measured = True
            return dense_perf

        paradigms = planned_paradigms
        paradigm_reports: list[dict[str, Any]] = []
        for paradigm in paradigms:
            if paradigm in {"p3", "p4"}:
                perf_mem = ensure_dense_measured()
                include_dense_for_sizes = True
                resource_group = "p3_p4_with_dense_int8"
            else:
                perf_mem = sparse_perf
                include_dense_for_sizes = False
                resource_group = "p1_p2_fts_only"
            # One untimed pass gives deterministic rankings and warms caches.
            results = [
                engine.retrieve(paradigm, case["query"], case_id=case["id"])
                for case in cases
            ]
            latencies: list[float] = []
            for _ in range(args.iterations):
                for case in cases:
                    started = time.perf_counter()
                    engine.retrieve(paradigm, case["query"], case_id=case["id"])
                    latencies.append((time.perf_counter() - started) * 1000.0)
            if not latencies:
                raise ProbeError(f"paradigm {paradigm} collected no latency samples")
            metrics = evaluate_results(cases, results)
            sizes = index.artifact_sizes(include_dense_for_sizes)
            disk_bytes = sum(sizes.values())
            p50 = percentile(latencies, 0.50)
            p95 = percentile(latencies, 0.95)
            vps_gate = evaluate_vps_gate(
                rss_delta_mib=float(perf_mem["rss_delta_mib"]),
                latency_p95_ms=p95,
                index_disk_bytes=disk_bytes,
                latency_samples=len(latencies),
                resource_group=resource_group,
            )
            item = {
                "name": paradigm,
                "metrics": metrics,
                "performance": {
                    "latency_samples": len(latencies),
                    "latency_p50_ms": p50,
                    "latency_p95_ms": p95,
                    "latency_max_ms": round(max(latencies), 3),
                    "load_ms": perf_mem["load_ms"],
                    "baseline_rss_mib": perf_mem["baseline_rss_mib"],
                    "loaded_rss_mib": perf_mem["loaded_rss_mib"],
                    "rss_delta_mib": perf_mem["rss_delta_mib"],
                    "vmhwm_delta_mib": perf_mem["vmhwm_delta_mib"],
                    "resource_group": resource_group,
                    "dense_index_loaded": include_dense_for_sizes,
                    "index_disk_bytes": disk_bytes,
                    "index_artifacts": sizes,
                },
                "vps_gate": vps_gate,
            }
            if args.include_cases:
                item["cases"] = [
                    {
                        "id": case["id"],
                        "category": case["category"],
                        "answerable": case["answerable"],
                        "expected": case["expected_entity_ids"],
                        "forbidden": case["forbidden_entity_ids"],
                        "result": {
                            "entity_ids": result.entity_ids,
                            "scores": result.scores,
                            "status": result.status,
                            "matched_surfaces": result.matched_surfaces,
                            "gated_surfaces": result.gated_surfaces,
                            "supply_entity_ids": sorted({s["entity_id"] for s in result.supply}),
                            "supply_chars": sum(len(s["text"]) for s in result.supply),
                            "diagnostics": result.diagnostics,
                        },
                    }
                    for case, result in zip(cases, results)
                ]
            paradigm_reports.append(item)

        report = {
            "schema": SCHEMA_VERSION,
            "dataset": dataset,
            "cases": len(cases),
            "source": {"kind": source.metadata.get("source_kind"), **source.metadata},
            "config": {
                "paradigm": args.paradigm,
                "top_k": args.top_k,
                "min_surface_prior": args.min_surface_prior,
                "dense_dim": args.dense_dim,
                "token_dim": args.token_dim,
                "late_interaction": args.late_interaction,
                "demand_extractor": args.demand_extractor,
                "dry_run": args.dry_run,
                "iterations": args.iterations,
                "supply_entities": args.supply_entities,
                "max_supply_chars": args.max_supply_chars,
                "p1_weight": args.p1_weight,
                "p2_weight": args.p2_weight,
                "p3_weight": args.p3_weight,
            },
            "id_mapping": id_mapping,
            "performance": {
                "baseline_rss_mib": round(baseline_mem["rss_mib"], 3),
                "sparse_only": sparse_perf,
                "with_dense_int8": dense_perf,
            },
            "paradigms": paradigm_reports,
        }
        index.close()
        return report
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="probe_retrieval_paradigms.py",
        description=(
            "Offline four-paradigm retrieval probe over knowledge.db or W1-2 "
            "Entity Card JSONL, with RSS/latency measurement and VPS gates."
        ),
    )
    parser.add_argument("--cases", required=True, help="rag-player-queries v1/v2 JSON or case list")
    parser.add_argument("--knowledge-db", help="read-only knowledge.db source")
    parser.add_argument("--cards", help="Entity Card JSONL source (wuwaterm.entity_card.v1 or compact)")
    parser.add_argument("--mined-knowledge", help="optional W1-2 mined_knowledge.sqlite for surface priors")
    parser.add_argument("--hant-aliases", help="optional W1-2 zh_hant_aliases.jsonl card aliases")
    parser.add_argument(
        "--map-expected-from-kb",
        help="map legacy fixture IDs to card IDs by exact name using this knowledge.db (card runs only)",
    )
    parser.add_argument("--paradigm", choices=["p1", "p2", "p3", "p4", "all"], default="all")
    parser.add_argument("--index-dir", help="persistent index directory (reused when fingerprint matches)")
    parser.add_argument("--build-index", action="store_true", help="build/reuse index and exit without retrieval")
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    parser.add_argument("--supply-entities", type=int, default=DEFAULT_SUPPLY_ENTITIES)
    parser.add_argument("--max-supply-chars", type=int, default=DEFAULT_MAX_SUPPLY_CHARS)
    parser.add_argument("--max-field-chars", type=int, default=DEFAULT_MAX_FIELD_CHARS)
    parser.add_argument("--min-surface-prior", type=float, default=DEFAULT_MIN_SURFACE_PRIOR)
    parser.add_argument("--iterations", type=int, default=3, help="timed passes over all cases")
    parser.add_argument("--late-interaction", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--sparse-candidates", type=int, default=80)
    parser.add_argument("--late-interaction-candidates", type=int, default=20)
    parser.add_argument("--dense-dim", type=int, default=DEFAULT_DENSE_DIM)
    parser.add_argument("--token-dim", type=int, default=DEFAULT_TOKEN_DIM)
    parser.add_argument("--max-doc-tokens", type=int, default=6)
    parser.add_argument("--max-query-tokens", type=int, default=8)
    parser.add_argument("--vectors", help="optional precomputed entity vectors JSONL")
    parser.add_argument("--query-vectors", help="optional precomputed query vectors JSONL")
    parser.add_argument("--demand-extractor", choices=["heuristic", "llm"], default="heuristic")
    parser.add_argument("--dry-run", action="store_true", help="never call an LLM demand extractor")
    parser.add_argument("--llm-base-url", help="OpenAI-compatible endpoint for optional LLM demand extractor")
    parser.add_argument("--llm-model", help="model id for optional LLM demand extractor")
    parser.add_argument("--llm-api-key-env", default="WUWATERM_PROBE_LLM_API_KEY")
    parser.add_argument("--llm-max-calls", type=int, default=0)
    parser.add_argument("--p1-weight", type=float, default=0.50)
    parser.add_argument("--p2-weight", type=float, default=0.15)
    parser.add_argument("--p3-weight", type=float, default=0.35)
    parser.add_argument("--include-cases", action="store_true", help="include per-case results in JSON")
    parser.add_argument("--json-out", help="write full JSON report")
    parser.add_argument("--md-out", help="write Markdown summary table")
    return parser


def _render_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# Retrieval probe: {report['dataset']}",
        "",
        f"- Source: `{report['source'].get('source_kind')}` ({report['cases']} cases)",
    ]
    if report.get("id_mapping"):
        mapping = report["id_mapping"]
        lines.append(
            f"- Expected-ID mapping: {mapping['expected_refs_mapped']}/{mapping['expected_refs_total']} "
            f"mapped, forbidden {mapping['forbidden_refs_mapped']}/{mapping['forbidden_refs_total']} mapped"
        )
    lines += [
        "",
        "| Paradigm | Resource group | R@1 | R@3 | R@5 | MRR | nDCG@10 | Knowledge supply | Supply precision | Unanswerable nonempty | Forbidden@5 | RSS Δ (MiB) | P95 (ms) | Index disk (MiB) | VPS resource gate |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for item in report["paradigms"]:
        m = item["metrics"]
        g = item["vps_gate"]
        group = "fts" if item["performance"].get("resource_group") == "p1_p2_fts_only" else "fts+dense"
        lines.append(
            f"| `{item['name']}` | {group} | {m['recall@1']*100:.2f}% | {m['recall@3']*100:.2f}% | "
            f"{m['recall@5']*100:.2f}% | {m['mrr']*100:.2f}% | {m['ndcg@10']*100:.2f}% | "
            f"{m['supply_knowledge_coverage']*100:.2f}% | {m['supply_item_precision']*100:.2f}% | "
            f"{m['unanswerable_nonempty_rate']*100:.2f}% | {m['forbidden_hit_rate@5']*100:.2f}% | "
            f"{g['rss_delta_mib']:.2f} | {g['latency_p95_ms']:.2f} | {g['index_disk_mib']:.2f} | "
            f"**{g['resource_verdict']}** |"
        )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = run_probe(args)
    except ProbeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json_out:
        path = Path(args.json_out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.md_out:
        path = Path(args.md_out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_render_markdown(report), encoding="utf-8")
    if report.get("build_only"):
        print(
            f"index built/reused: {report['source'].get('kind')} cards={report['source'].get('cards')} "
            f"disk={report['index_artifacts']['total_disk_mib']} MiB load={report['load_ms']}ms"
        )
    else:
        _print_summary(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
