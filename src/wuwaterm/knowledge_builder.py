"""Build the companion versioned entity knowledge base (``knowledge.db``).

Reads WutheringData BinData configs and MultiText tables, filters deterministic
dirty/placeholder strings, cleans rich-text markup, extracts official
``<te href=TermId>`` anchors and foreign-key relations, and writes an atomic
SQLite companion database bound to ``terms_db_revision``.
"""

from __future__ import annotations

import importlib.resources
import json
import os
import re
import sqlite3
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .cjk_span import is_ordinary_cjk_word
from .constants import SourceProfile, get_source_profile
from .data_source import SourceProvenance, inspect_data_source
from .domain_knowledge import (
    HOMOGRAPH_ENGLISH_WORDS,
    TrustTier,
    is_homograph_risk_surface,
    is_single_cjk_char,
    is_single_latin_word,
)
from .knowledge_db import (
    KB_SCHEMA_VERSION,
    compute_terms_db_revision,
    initialize_knowledge_db,
)
from .normalize import CJK_RE, LATIN_RE, TAG_RE, normalize_text


class KnowledgeBuildError(RuntimeError):
    """Raised when ``knowledge.db`` extraction or persistence fails."""


_SPACE_RE = re.compile(r"\s+")
_TE_ANCHOR_RE = re.compile(
    r"""<te\b((?:[^"'>]|"[^"]*"|'[^']*')*)>(.*?)</te>""",
    re.IGNORECASE | re.DOTALL,
)


class _TeStartTagParser(HTMLParser):
    """Parse ``<te ...>`` attributes strictly at HTML attribute boundaries."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.href: str | None = None

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        if tag.casefold() == "te" and self.href is None:
            for name, value in attrs:
                if name.casefold() == "href" and value is not None:
                    self.href = value
                    break


def _parse_te_href_attr(attrs_text: str) -> str | None:
    parser = _TeStartTagParser()
    parser.feed(f"<te{attrs_text}>")
    parser.close()
    return parser.href
_WORD_TBA_RE = re.compile(r"\b(?:tba|tbd)\b", re.IGNORECASE)
_DIRTY_SUBSTRINGS = (
    "dnt/",
    "存在异常，如有疑问请联系官方客服",
    "存在异常,如有疑问请联系官方客服",
    "请联系官方客服",
    "敬请期待",
    "测试文本",
    "test1-",
    "prefabtextitem_empty",
)
_DIRTY_EXACT_FOLDED = frozenset(
    {
        "tba",
        "tbd",
        "todo",
        "none",
        "null",
        "placeholder",
        "test",
        "测试",
        "暂缺",
        "待定",
    }
)
_MAX_GLOSS_SCALARS = 240
_CJK_ONLY_RE = re.compile(r"^[\u3400-\u9fff]+$")
_ASCII_ALNUM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9'-]*$")
_DERIVED_WEAPON_FORBIDDEN_CHARS: frozenset[str] = frozenset("的之")

# Ordinary English single words that collide with curated player slang or short
# weapon/echo/sonata names; any alias matching this set is automatically forced
# to carry the ``_ctx`` domain-context suffix at build time.
_ORDINARY_ENGLISH_ALIAS_WORDS: frozenset[str] = HOMOGRAPH_ENGLISH_WORDS | frozenset(
    {
        "abyss",
        "anchor",
        "anthem",
        "aria",
        "aug",
        "bell",
        "blaster",
        "brilliance",
        "calc",
        "calculator",
        "calibrator",
        "cam",
        "cart",
        "chafe",
        "ciphers",
        "clouds",
        "concerto",
        "cosmic",
        "courage",
        "crown",
        "dance",
        "defier",
        "deliverance",
        "dirge",
        "dominion",
        "dream",
        "eclipse",
        "elegy",
        "emerald",
        "erosion",
        "fallacy",
        "firmament",
        "frame",
        "frazzle",
        "frost",
        "frosty",
        "glow",
        "handle",
        "harvest",
        "herald",
        "heron",
        "hymn",
        "justice",
        "lioness",
        "lustrous",
        "mech",
        "molten",
        "moonlit",
        "mort",
        "oath",
        "pebble",
        "pledge",
        "polestar",
        "radiance",
        "razor",
        "resolve",
        "rider",
        "rime",
        "ripples",
        "roc",
        "sentence",
        "sentry",
        "sierra",
        "sigil",
        "sirens",
        "spine",
        "spring",
        "sprouts",
        "static",
        "stellar",
        "string",
        "surges",
        "symphony",
        "thorn",
        "trigger",
        "tunes",
        "turtle",
        "valor",
        "veil",
        "verdant",
        "verity",
        "void",
        "whispers",
        "wildfire",
        "woodland",
    }
)


@dataclass(frozen=True)
class CuratedAliasEntry:
    """One validated entry from ``curated_aliases.json``."""

    entity_id: str
    alias_surface: str
    lang: str
    alias_kind: str
    requires_domain_context: bool
    provenance: str
    note: str = ""


@dataclass(frozen=True)
class EntitySpec:
    entity_id: str
    entity_type: str
    source_file: str
    source_id: str
    zh: str
    en: str
    trust_tier: TrustTier = "official_authoritative"
    context_gloss: str = ""


@dataclass(frozen=True)
class AliasSpec:
    entity_id: str
    alias_surface: str
    lang: str
    alias_kind: str
    trust_tier: TrustTier = "official_authoritative"


@dataclass(frozen=True)
class ContextSpec:
    entity_id: str
    context_kind: str
    source_file: str
    text_key: str
    zh_text: str
    en_text: str


@dataclass(frozen=True)
class RelationSpec:
    src_entity_id: str
    relation_type: str
    dst_entity_id: str
    source_file: str
    evidence_key: str = ""


@dataclass(frozen=True)
class KnowledgeBuildStats:
    entities: int
    aliases: int
    contexts: int
    relations: int
    short_ngrams: int
    fts_rows: int
    curated_aliases: int = 0
    skipped_curated_aliases: int = 0
    derived_aliases: int = 0


def is_dirty_text(raw: str | None) -> bool:
    """Return True when ``raw`` is empty, placeholder, or developer-only noise."""
    if not raw or not isinstance(raw, str):
        return True
    stripped = raw.strip()
    if not stripped:
        return True
    if any(marker in stripped.casefold() for marker in _DIRTY_SUBSTRINGS):
        return True
    no_tags = _SPACE_RE.sub(" ", TAG_RE.sub("", stripped).replace("\\n", " ")).strip()
    if not no_tags or no_tags.casefold() in _DIRTY_EXACT_FOLDED:
        return True
    return _WORD_TBA_RE.search(no_tags) is not None


def clean_kb_text(raw: str | None) -> str:
    """Strip rich-text tags (``<color=...>``, ``<te ...>``) and reject dirty text."""
    if raw is None or is_dirty_text(raw):
        return ""
    cleaned = _SPACE_RE.sub(" ", TAG_RE.sub("", raw).replace("\\n", " ")).strip()
    return "" if is_dirty_text(cleaned) else cleaned


def extract_te_anchors(raw: str | None) -> list[tuple[str, str]]:
    """Extract ``(term_id, cleaned_anchor_surface)`` pairs from ``<te href=...>`` tags.

    Rejects non-numeric or truncated ``href`` values (such as ``href="12a"``)
    and ``href="0"``.
    """
    if not raw or "<te" not in raw.casefold() or is_dirty_text(raw):
        return []
    anchors: list[tuple[str, str]] = []
    for match in _TE_ANCHOR_RE.finditer(raw):
        raw_href = _parse_te_href_attr(match.group(1))
        if raw_href is None:
            continue
        term_id = raw_href.strip()
        if not term_id or not term_id.isascii() or not term_id.isdigit() or int(term_id) <= 0:
            continue
        surface = clean_kb_text(match.group(2))
        if surface:
            anchors.append((term_id, surface))
    return anchors


def _detect_lang(text: str) -> str:
    if CJK_RE.search(text):
        return "zh"
    if LATIN_RE.search(text):
        return "en"
    return "other"


def enforce_alias_domain_context_kind(
    surface: str,
    alias_kind: str,
    *,
    requires_domain_context: bool = False,
) -> str:
    """Return ``alias_kind`` with a mandatory ``_ctx`` suffix when ``surface`` is risky.

    Forces domain-context gating for:
    - entries explicitly marked ``requires_domain_context=True``
    - single-character CJK surfaces
    - ordinary Chinese words (``cjk_words.txt``) and homograph surfaces
    - short Latin/ASCII abbreviations with normalized length <= 3 (e.g. ``SK``, ``SM``, ``TD``)
    - ordinary English single words (e.g. ``Calculator``, ``Static``, ``Heron``, ``Fallacy``)
    """
    stripped = surface.strip()
    norm = normalize_text(stripped)
    kind = alias_kind.strip() or "community_alias"
    needs_ctx = bool(requires_domain_context)
    if not needs_ctx and stripped:
        if is_single_cjk_char(stripped):
            needs_ctx = True
        elif is_ordinary_cjk_word(stripped) or is_homograph_risk_surface(stripped):
            needs_ctx = True
        elif (
            _ASCII_ALNUM_RE.fullmatch(stripped) is not None
            and LATIN_RE.search(stripped) is not None
            and len(norm) <= 3
        ):
            needs_ctx = True
        elif (
            is_single_latin_word(stripped)
            and stripped.casefold() in _ORDINARY_ENGLISH_ALIAS_WORDS
        ):
            needs_ctx = True
    if needs_ctx and not kind.endswith("_ctx"):
        return f"{kind}_ctx"
    return kind


def load_curated_aliases(
    path: str | Path | None = None,
) -> tuple[CuratedAliasEntry, ...]:
    """Load and validate packaged (or explicit) ``curated_aliases.json`` entries."""
    if path is not None:
        raw_text = Path(path).read_text(encoding="utf-8")
    else:
        package = __package__ or "wuwaterm"
        resource = importlib.resources.files(package).joinpath("curated_aliases.json")
        if not resource.is_file():
            return ()
        raw_text = resource.read_text(encoding="utf-8")

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise KnowledgeBuildError(f"invalid curated_aliases.json: {exc}") from exc

    raw_entries = payload.get("entries") if isinstance(payload, dict) else payload
    if not isinstance(raw_entries, list):
        raise KnowledgeBuildError("curated_aliases.json must contain an 'entries' list")

    parsed: list[CuratedAliasEntry] = []
    for idx, item in enumerate(raw_entries):
        if not isinstance(item, dict):
            raise KnowledgeBuildError(
                f"curated_aliases.json entry[{idx}] must be an object"
            )
        entity_id = str(item.get("entity_id", "")).strip()
        alias_surface = str(item.get("alias_surface", "")).strip()
        lang = str(item.get("lang", "")).strip() or _detect_lang(alias_surface)
        alias_kind = str(item.get("alias_kind", "")).strip() or "community_alias"
        requires_ctx = bool(item.get("requires_domain_context", False))
        provenance = str(item.get("provenance", "")).strip()
        note = str(item.get("note", "")).strip()
        if not entity_id or not alias_surface:
            raise KnowledgeBuildError(
                f"curated_aliases.json entry[{idx}] requires non-empty entity_id and alias_surface"
            )
        if lang not in ("zh", "en", "other"):
            raise KnowledgeBuildError(
                f"curated_aliases.json entry[{idx}] has unsupported lang: {lang!r}"
            )
        parsed.append(
            CuratedAliasEntry(
                entity_id=entity_id,
                alias_surface=alias_surface,
                lang=lang,
                alias_kind=alias_kind,
                requires_domain_context=requires_ctx,
                provenance=provenance,
                note=note,
            )
        )
    return tuple(parsed)


def _valid_id_str(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    text = str(value).strip()
    return text if text and text != "0" else None


def _load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _iter_valid_rows(
    path: Path, id_field: str
) -> Iterator[tuple[str, dict[str, Any]]]:
    if not path.is_file():
        return
    raw = _load_json(path)
    if not isinstance(raw, list):
        raise KnowledgeBuildError(f"expected JSON array in {path}")
    for row in raw:
        if not isinstance(row, dict):
            continue
        sid = _valid_id_str(row.get(id_field))
        if sid is not None:
            yield sid, row


def _load_raw_textmaps(data_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    arikatsu_zh = data_dir / "Textmaps" / "zh-Hans" / "multi_text" / "MultiText.json"
    arikatsu_en = data_dir / "Textmaps" / "en" / "multi_text" / "MultiText.json"
    if arikatsu_zh.is_file() and arikatsu_en.is_file():
        return _parse_arikatsu_raw(arikatsu_zh), _parse_arikatsu_raw(arikatsu_en)

    legacy_zh = data_dir / "TextMap" / "zh-Hans" / "MultiText.json"
    legacy_en = data_dir / "TextMap" / "en" / "MultiText.json"
    if legacy_zh.is_file() and legacy_en.is_file():
        zh_obj = _load_json(legacy_zh)
        en_obj = _load_json(legacy_en)
        if not isinstance(zh_obj, dict) or not isinstance(en_obj, dict):
            raise KnowledgeBuildError("legacy MultiText.json must be JSON objects")
        return (
            {str(k): str(v) for k, v in zh_obj.items()},
            {str(k): str(v) for k, v in en_obj.items()},
        )

    raise KnowledgeBuildError(f"missing MultiText files under {data_dir}")


def _parse_arikatsu_raw(path: Path) -> dict[str, str]:
    raw = _load_json(path)
    if not isinstance(raw, list):
        raise KnowledgeBuildError(f"expected JSON array in {path}")
    return {
        str(row["Id"]): str(row["Content"])
        for row in raw
        if isinstance(row, dict) and "Id" in row and "Content" in row
    }


def _format_gloss(zh_text: str, en_text: str) -> str:
    combined = " | ".join(part for part in (zh_text, en_text) if part)
    return combined[:_MAX_GLOSS_SCALARS].rstrip() if len(combined) > _MAX_GLOSS_SCALARS else combined


def _clean_pair(
    text_key: Any,
    zh_raw_map: dict[str, str],
    en_raw_map: dict[str, str],
) -> tuple[str, str, str, str]:
    if not isinstance(text_key, str) or not text_key:
        return "", "", "", ""
    zh_raw = zh_raw_map.get(text_key, "")
    en_raw = en_raw_map.get(text_key, "")
    return clean_kb_text(zh_raw), clean_kb_text(en_raw), zh_raw, en_raw


def extract_knowledge_records(
    data_dir: str | Path,
    *,
    curated_aliases: Iterable[CuratedAliasEntry] | None = None,
    stats_out: dict[str, int] | None = None,
) -> tuple[
    list[EntitySpec],
    list[AliasSpec],
    list[ContextSpec],
    list[RelationSpec],
]:
    """Extract entities, aliases, bilingual contexts and FK relations from WutheringData."""
    root = Path(data_dir)
    bin_root = root / "BinData"
    if not bin_root.is_dir():
        raise KnowledgeBuildError(f"missing BinData directory: {bin_root}")

    zh_raw_map, en_raw_map = _load_raw_textmaps(root)

    entities: dict[str, EntitySpec] = {}
    aliases: list[AliasSpec] = []
    contexts: list[ContextSpec] = []
    relations: list[RelationSpec] = []
    anchor_sources: list[tuple[str | None, str, str, str, str]] = []
    playable_resonator_ids: set[str] = set()
    extracted_weapons: list[tuple[str, str]] = []
    extracted_sonatas: list[tuple[str, str]] = []

    def add_entity(spec: EntitySpec) -> None:
        prev = entities.get(spec.entity_id)
        if prev is None or (not prev.context_gloss and spec.context_gloss):
            entities[spec.entity_id] = spec

    def add_context_and_anchors(
        *,
        entity_id: str,
        context_kind: str,
        source_file: str,
        text_key: Any,
    ) -> str:
        zh_clean, en_clean, zh_raw, en_raw = _clean_pair(
            text_key, zh_raw_map, en_raw_map
        )
        if not isinstance(text_key, str) or (not zh_clean and not en_clean):
            return ""
        contexts.append(
            ContextSpec(
                entity_id=entity_id,
                context_kind=context_kind,
                source_file=source_file,
                text_key=text_key,
                zh_text=zh_clean,
                en_text=en_clean,
            )
        )
        anchor_sources.append((entity_id, source_file, text_key, zh_raw, en_raw))
        return _format_gloss(zh_clean, en_clean)

    def add_fk_relation(
        src_entity_id: str,
        relation_type: str,
        dst_prefix: str,
        raw_target: Any,
        source_file: str,
        evidence_prefix: str,
    ) -> None:
        tid = _valid_id_str(raw_target)
        if tid is not None and f"{dst_prefix}:{tid}" != src_entity_id:
            relations.append(
                RelationSpec(
                    src_entity_id=src_entity_id,
                    relation_type=relation_type,
                    dst_entity_id=f"{dst_prefix}:{tid}",
                    source_file=source_file,
                    evidence_key=f"{evidence_prefix}:{tid}",
                )
            )

    def add_fk_list(
        src_entity_id: str,
        relation_type: str,
        dst_prefix: str,
        raw_targets: Any,
        source_file: str,
        evidence_prefix: str,
    ) -> None:
        if isinstance(raw_targets, list):
            for item in raw_targets:
                add_fk_relation(
                    src_entity_id,
                    relation_type,
                    dst_prefix,
                    item,
                    source_file,
                    evidence_prefix,
                )

    def add_bilingual_entity(
        *,
        entity_id: str,
        entity_type: str,
        source_file: str,
        source_id: str,
        name_key: Any,
        context_specs: tuple[tuple[str, Any], ...] = (),
        fallback_zh: Any = None,
        trust_tier: TrustTier = "official_authoritative",
    ) -> tuple[str, str] | None:
        zh, en, _, _ = _clean_pair(name_key, zh_raw_map, en_raw_map)
        if not zh and isinstance(fallback_zh, str):
            zh = clean_kb_text(fallback_zh)
        if not zh or not en:
            return None
        gloss = ""
        for ctx_kind, ctx_key in context_specs:
            next_gloss = add_context_and_anchors(
                entity_id=entity_id,
                context_kind=ctx_kind,
                source_file=source_file,
                text_key=ctx_key,
            )
            if not gloss and next_gloss:
                gloss = next_gloss
        add_entity(
            EntitySpec(
                entity_id=entity_id,
                entity_type=entity_type,
                source_file=source_file,
                source_id=source_id,
                zh=zh,
                en=en,
                trust_tier=trust_tier,
                context_gloss=gloss,
            )
        )
        return zh, en

    # 1. termconfig.json
    for sid, row in _iter_valid_rows(bin_root / "Term" / "termconfig.json", "Id"):
        entity_id = f"term:{sid}"
        pair = add_bilingual_entity(
            entity_id=entity_id,
            entity_type="term",
            source_file="BinData/Term/termconfig.json",
            source_id=sid,
            name_key=f"Term{sid}_Title",
            context_specs=(("term_desc", f"Term{sid}_Desc"),),
            fallback_zh=row.get("Term"),
        )
        if pair is None:
            continue
        raw_term = row.get("Term")
        if isinstance(raw_term, str):
            cleaned_term = clean_kb_text(raw_term)
            if cleaned_term and cleaned_term != pair[0]:
                aliases.append(
                    AliasSpec(
                        entity_id=entity_id,
                        alias_surface=cleaned_term,
                        lang=_detect_lang(cleaned_term),
                        alias_kind="term_config_name",
                    )
                )

    # 2. elementinfo.json
    for sid, row in _iter_valid_rows(
        bin_root / "element_info" / "elementinfo.json", "Id"
    ):
        add_bilingual_entity(
            entity_id=f"element:{sid}",
            entity_type="element",
            source_file="BinData/element_info/elementinfo.json",
            source_id=sid,
            name_key=row.get("Name"),
            context_specs=(("element_desc", row.get("Describe")),),
        )

    # 3. influence.json
    for sid, row in _iter_valid_rows(bin_root / "influence" / "influence.json", "Id"):
        add_bilingual_entity(
            entity_id=f"influence:{sid}",
            entity_type="influence",
            source_file="BinData/influence/influence.json",
            source_id=sid,
            name_key=row.get("Title") or f"Influence_{sid}_Title",
            context_specs=(
                ("influence_intro", row.get("Introduction") or f"Influence_{sid}_Introduction"),
            ),
        )

    # 4. country.json
    for sid, row in _iter_valid_rows(bin_root / "influence" / "country.json", "Id"):
        entity_id = f"country:{sid}"
        if (
            add_bilingual_entity(
                entity_id=entity_id,
                entity_type="country",
                source_file="BinData/influence/country.json",
                source_id=sid,
                name_key=row.get("Title") or f"Country_{sid}_Title",
                context_specs=(("country_desc", row.get("Desc") or f"Country_{sid}_Desc"),),
            )
            is not None
        ):
            add_fk_list(
                entity_id,
                "contains_influence",
                "influence",
                row.get("Influences"),
                "BinData/influence/country.json",
                f"country:{sid}:influence",
            )

    # 5. area.json
    for sid, row in _iter_valid_rows(bin_root / "area" / "area.json", "AreaId"):
        entity_id = f"area:{sid}"
        if (
            add_bilingual_entity(
                entity_id=entity_id,
                entity_type="area",
                source_file="BinData/area/area.json",
                source_id=sid,
                name_key=row.get("Title"),
            )
            is not None
        ):
            add_fk_relation(
                entity_id,
                "in_country",
                "country",
                row.get("CountryId"),
                "BinData/area/area.json",
                f"area:{sid}:country",
            )
            add_fk_relation(
                entity_id,
                "child_of_area",
                "area",
                row.get("Father"),
                "BinData/area/area.json",
                f"area:{sid}:father",
            )

    # 6. roletag.json
    for sid, row in _iter_valid_rows(bin_root / "role" / "roletag.json", "Id"):
        add_bilingual_entity(
            entity_id=f"role_tag:{sid}",
            entity_type="role_tag",
            source_file="BinData/role/roletag.json",
            source_id=sid,
            name_key=row.get("TagName"),
            context_specs=(("role_tag_desc", row.get("TagDesc")),),
        )

    # 7. roleinfo.json
    for sid, row in _iter_valid_rows(bin_root / "role" / "roleinfo.json", "Id"):
        entity_id = f"resonator:{sid}"
        raw_role_type = row.get("RoleType")
        is_playable = raw_role_type is None or raw_role_type == 1
        role_trust_tier: TrustTier = (
            "official_authoritative" if is_playable else "official_derived"
        )
        pair = add_bilingual_entity(
            entity_id=entity_id,
            entity_type="resonator",
            source_file="BinData/role/roleinfo.json",
            source_id=sid,
            name_key=row.get("Name"),
            context_specs=(("introduction", row.get("Introduction")),),
            trust_tier=role_trust_tier,
        )
        if pair is None:
            continue
        if is_playable:
            playable_resonator_ids.add(entity_id)
        nick_zh, nick_en, _, _ = _clean_pair(
            row.get("NickName"), zh_raw_map, en_raw_map
        )
        for surface, canonical in ((nick_zh, pair[0]), (nick_en, pair[1])):
            if surface and surface != canonical:
                aliases.append(
                    AliasSpec(
                        entity_id=entity_id,
                        alias_surface=surface,
                        lang=_detect_lang(surface),
                        alias_kind="nickname",
                        trust_tier=role_trust_tier,
                    )
                )
        add_fk_relation(
            entity_id,
            "has_element",
            "element",
            row.get("ElementId"),
            "BinData/role/roleinfo.json",
            f"role:{sid}:element",
        )
        add_fk_list(
            entity_id,
            "has_role_tag",
            "role_tag",
            row.get("Tag"),
            "BinData/role/roleinfo.json",
            f"role:{sid}:tag",
        )
        add_fk_relation(
            entity_id,
            "belongs_to_influence",
            "influence",
            row.get("PartyId"),
            "BinData/role/roleinfo.json",
            f"role:{sid}:party",
        )
        add_fk_relation(
            entity_id,
            "uses_weapon",
            "weapon",
            row.get("InitWeaponItemId"),
            "BinData/role/roleinfo.json",
            f"role:{sid}:weapon",
        )

    # 8. resonantchain.json
    for sid, row in _iter_valid_rows(
        bin_root / "resonate_chain" / "resonantchain.json", "Id"
    ):
        entity_id = f"resonant_chain:{sid}"
        if (
            add_bilingual_entity(
                entity_id=entity_id,
                entity_type="resonant_chain",
                source_file="BinData/resonate_chain/resonantchain.json",
                source_id=sid,
                name_key=row.get("NodeName"),
                context_specs=(("chain_effect", row.get("AttributesDescription")),),
            )
            is not None
        ):
            add_fk_relation(
                entity_id,
                "chain_of",
                "resonator",
                row.get("GroupId"),
                "BinData/resonate_chain/resonantchain.json",
                f"chain:{sid}:role",
            )

    # 9. skill.json & skilldescription.json
    skill_level_group_to_entity: dict[str, str] = {}
    for sid, row in _iter_valid_rows(bin_root / "skill" / "skill.json", "Id"):
        entity_id = f"skill:{sid}"
        if (
            add_bilingual_entity(
                entity_id=entity_id,
                entity_type="skill",
                source_file="BinData/skill/skill.json",
                source_id=sid,
                name_key=row.get("SkillName"),
                context_specs=(
                    ("skill_describe", row.get("SkillDescribe")),
                    ("skill_resume", row.get("SkillResume")),
                ),
            )
            is None
        ):
            continue
        slg = _valid_id_str(row.get("SkillLevelGroupId"))
        if slg is not None:
            skill_level_group_to_entity.setdefault(slg, entity_id)
        add_fk_relation(
            entity_id,
            "skill_of",
            "resonator",
            row.get("SkillGroupId"),
            "BinData/skill/skill.json",
            f"skill:{sid}:role",
        )

    for _sid, row in _iter_valid_rows(
        bin_root / "skill" / "skilldescription.json", "Id"
    ):
        slg = _valid_id_str(row.get("SkillLevelGroupId"))
        owner_entity = skill_level_group_to_entity.get(slg) if slg else None
        if owner_entity is None:
            continue
        add_context_and_anchors(
            entity_id=owner_entity,
            context_kind="skill_attribute",
            source_file="BinData/skill/skilldescription.json",
            text_key=row.get("AttributeName"),
        )
        add_context_and_anchors(
            entity_id=owner_entity,
            context_kind="skill_attribute_desc",
            source_file="BinData/skill/skilldescription.json",
            text_key=row.get("Description"),
        )

    # 10. weaponconf.json & weaponreson.json
    reson_id_to_weapons: dict[str, list[str]] = defaultdict(list)
    for sid, row in _iter_valid_rows(bin_root / "weapon" / "weaponconf.json", "ItemId"):
        entity_id = f"weapon:{sid}"
        weapon_pair = add_bilingual_entity(
            entity_id=entity_id,
            entity_type="weapon",
            source_file="BinData/weapon/weaponconf.json",
            source_id=sid,
            name_key=row.get("WeaponName"),
            context_specs=(
                ("weapon_desc", row.get("Desc")),
                ("weapon_bg", row.get("BgDescription")),
            ),
        )
        if weapon_pair is None:
            continue
        extracted_weapons.append((entity_id, weapon_pair[0]))
        reson_id = _valid_id_str(row.get("ResonId"))
        if reson_id is not None and entity_id not in reson_id_to_weapons[reson_id]:
            reson_id_to_weapons[reson_id].append(entity_id)

    for _sid, row in _iter_valid_rows(bin_root / "weapon" / "weaponreson.json", "Id"):
        reson_id = _valid_id_str(row.get("ResonId"))
        if reson_id is None:
            continue
        entity_id = f"weapon_reson:{reson_id}"
        if (
            add_bilingual_entity(
                entity_id=entity_id,
                entity_type="weapon_passive",
                source_file="BinData/weapon/weaponreson.json",
                source_id=reson_id,
                name_key=row.get("Name"),
            )
            is not None
        ):
            for weapon_entity in reson_id_to_weapons.get(reson_id, ()):
                relations.append(
                    RelationSpec(
                        src_entity_id=entity_id,
                        relation_type="passive_of",
                        dst_entity_id=weapon_entity,
                        source_file="BinData/weapon/weaponreson.json",
                        evidence_key=f"weapon_reson:{reson_id}:weapon:{weapon_entity}",
                    )
                )

    # 11. phantomfetter.json, phantomfettergroup.json & phantomskill.json
    for sid, row in _iter_valid_rows(
        bin_root / "phantom" / "phantomfetter.json", "Id"
    ):
        entity_id = f"sonata_fetter:{sid}"
        sonata_pair = add_bilingual_entity(
            entity_id=entity_id,
            entity_type="sonata_fetter",
            source_file="BinData/phantom/phantomfetter.json",
            source_id=sid,
            name_key=row.get("Name"),
            context_specs=(
                ("fetter_effect", row.get("EffectDescription")),
                ("fetter_simple", row.get("SimplyEffectDesc")),
            ),
        )
        if sonata_pair is not None:
            extracted_sonatas.append((entity_id, sonata_pair[0]))

    for sid, row in _iter_valid_rows(
        bin_root / "phantom" / "phantomfettergroup.json", "Id"
    ):
        raw_fetter_map = row.get("FetterMap")
        if not isinstance(raw_fetter_map, list):
            continue
        id2: str | None = None
        id5: str | None = None
        for entry in raw_fetter_map:
            if not isinstance(entry, dict):
                continue
            piece_count = entry.get("Key")
            fetter_id = _valid_id_str(entry.get("Value"))
            if fetter_id is None:
                continue
            if piece_count == 2:
                id2 = fetter_id
            elif piece_count == 5:
                id5 = fetter_id
        if id2 is not None and id5 is not None and id2 != id5:
            relations.append(
                RelationSpec(
                    src_entity_id=f"sonata_fetter:{id2}",
                    relation_type="same_sonata_group",
                    dst_entity_id=f"sonata_fetter:{id5}",
                    source_file="BinData/phantom/phantomfettergroup.json",
                    evidence_key=f"fetter_group:{sid}:{id2}:{id5}",
                )
            )

    for sid, row in _iter_valid_rows(
        bin_root / "phantom" / "phantomskill.json", "PhantomSkillId"
    ):
        entity_id = f"echo_skill:{sid}"
        desc_zh, desc_en, _, _ = _clean_pair(
            row.get("SimplyDescription"), zh_raw_map, en_raw_map
        )
        if not desc_zh or not desc_en:
            desc_zh, desc_en, _, _ = _clean_pair(
                row.get("DescriptionEx"), zh_raw_map, en_raw_map
            )
        if not desc_zh or not desc_en:
            continue
        gloss = add_context_and_anchors(
            entity_id=entity_id,
            context_kind="echo_skill_desc",
            source_file="BinData/phantom/phantomskill.json",
            text_key=row.get("DescriptionEx"),
        ) or add_context_and_anchors(
            entity_id=entity_id,
            context_kind="echo_skill_simple",
            source_file="BinData/phantom/phantomskill.json",
            text_key=row.get("SimplyDescription"),
        )
        add_entity(
            EntitySpec(
                entity_id=entity_id,
                entity_type="echo_skill",
                source_file="BinData/phantom/phantomskill.json",
                source_id=sid,
                zh=desc_zh[:80],
                en=desc_en[:120],
                trust_tier="official_derived",
                context_gloss=gloss,
            )
        )

    # 12. monsterinfo.json
    for sid, row in _iter_valid_rows(
        bin_root / "monster_Info" / "monsterinfo.json", "Id"
    ):
        entity_id = f"monster:{sid}"
        if (
            add_bilingual_entity(
                entity_id=entity_id,
                entity_type="monster",
                source_file="BinData/monster_Info/monsterinfo.json",
                source_id=sid,
                name_key=row.get("Name"),
                context_specs=(
                    ("monster_desc", row.get("DiscoveredDes")),
                    ("monster_undiscovered", row.get("UndiscoveredDes")),
                ),
            )
            is not None
        ):
            add_fk_list(
                entity_id,
                "has_element",
                "element",
                row.get("ElementIdArray"),
                "BinData/monster_Info/monsterinfo.json",
                f"monster:{sid}:element",
            )
            add_fk_list(
                entity_id,
                "inhabits_area",
                "area",
                row.get("PerchId"),
                "BinData/monster_Info/monsterinfo.json",
                f"monster:{sid}:area",
            )

    # 13. Process official <te href=TermId> anchors across contexts + standalone MultiText
    seen_context_keys: set[str] = set()
    for src_entity_id, source_file, text_key, zh_raw, en_raw in anchor_sources:
        seen_context_keys.add(text_key)
        for lang_code, raw_text in (("zh", zh_raw), ("en", en_raw)):
            for term_id, surface in extract_te_anchors(raw_text):
                target_id = f"term:{term_id}"
                if target_id not in entities:
                    continue
                aliases.append(
                    AliasSpec(
                        entity_id=target_id,
                        alias_surface=surface,
                        lang=lang_code,
                        alias_kind="te_anchor",
                    )
                )
                if src_entity_id is not None and src_entity_id != target_id:
                    relations.append(
                        RelationSpec(
                            src_entity_id=src_entity_id,
                            relation_type="mentions_term",
                            dst_entity_id=target_id,
                            source_file=source_file,
                            evidence_key=f"{text_key}:{term_id}",
                        )
                    )

    for lang_code, raw_map in (("zh", zh_raw_map), ("en", en_raw_map)):
        for text_key in sorted(raw_map):
            if text_key in seen_context_keys:
                continue
            raw_text = raw_map[text_key]
            if "<te" not in raw_text.casefold():
                continue
            for term_id, surface in extract_te_anchors(raw_text):
                target_id = f"term:{term_id}"
                if target_id in entities:
                    aliases.append(
                        AliasSpec(
                            entity_id=target_id,
                            alias_surface=surface,
                            lang=lang_code,
                            alias_kind="te_anchor",
                        )
                    )

    # 14. Deterministic structural abbreviations (official_derived, lock_eligible = 0)
    derived_alias_count = 0
    for sonata_eid, sonata_zh in extracted_sonatas:
        if len(sonata_zh) >= 4 and _CJK_ONLY_RE.fullmatch(sonata_zh):
            short_surface = f"{sonata_zh[:2]}套"
            if short_surface != sonata_zh and not is_ordinary_cjk_word(short_surface):
                aliases.append(
                    AliasSpec(
                        entity_id=sonata_eid,
                        alias_surface=short_surface,
                        lang="zh",
                        alias_kind="derived_sonata_short",
                        trust_tier="official_derived",
                    )
                )
                derived_alias_count += 1

    all_canonical_zh = {spec.zh for spec in entities.values()}
    four_char_weapons = [
        (eid, zh)
        for eid, zh in extracted_weapons
        if len(zh) == 4 and _CJK_ONLY_RE.fullmatch(zh)
    ]
    weapon_prefix_counts = Counter(zh[:2] for _eid, zh in four_char_weapons)
    for weapon_eid, weapon_zh in four_char_weapons:
        prefix2 = weapon_zh[:2]
        if (
            weapon_prefix_counts[prefix2] == 1
            and not is_ordinary_cjk_word(prefix2)
            and prefix2 not in all_canonical_zh
            and not any(ch in _DERIVED_WEAPON_FORBIDDEN_CHARS for ch in prefix2)
        ):
            aliases.append(
                AliasSpec(
                    entity_id=weapon_eid,
                    alias_surface=prefix2,
                    lang="zh",
                    alias_kind="derived_short_ctx",
                    trust_tier="official_derived",
                )
            )
            derived_alias_count += 1

    # 15. Curated community aliases (community_curated, lock_eligible = 0, auto _ctx guard)
    curated_entries = (
        tuple(curated_aliases)
        if curated_aliases is not None
        else load_curated_aliases()
    )
    added_curated_count = 0
    skipped_curated_count = 0
    for curated in curated_entries:
        target_spec = entities.get(curated.entity_id)
        if target_spec is None:
            skipped_curated_count += 1
            continue
        if (
            curated.entity_id.startswith("resonator:")
            and curated.entity_id not in playable_resonator_ids
        ):
            skipped_curated_count += 1
            continue
        cleaned_surface = clean_kb_text(curated.alias_surface)
        if not cleaned_surface:
            skipped_curated_count += 1
            continue
        surf_norm = normalize_text(cleaned_surface)
        if not surf_norm or surf_norm in {
            normalize_text(target_spec.zh),
            normalize_text(target_spec.en),
        }:
            skipped_curated_count += 1
            continue
        effective_kind = enforce_alias_domain_context_kind(
            cleaned_surface,
            curated.alias_kind,
            requires_domain_context=curated.requires_domain_context,
        )
        aliases.append(
            AliasSpec(
                entity_id=curated.entity_id,
                alias_surface=cleaned_surface,
                lang=curated.lang,
                alias_kind=effective_kind,
                trust_tier="community_curated",
            )
        )
        added_curated_count += 1

    if stats_out is not None:
        stats_out["curated_aliases"] = added_curated_count
        stats_out["skipped_curated_aliases"] = skipped_curated_count
        stats_out["derived_aliases"] = derived_alias_count

    entity_list = sorted(entities.values(), key=lambda e: e.entity_id)
    valid_ids = set(entities)
    return (
        entity_list,
        [a for a in aliases if a.entity_id in valid_ids],
        [c for c in contexts if c.entity_id in valid_ids],
        [r for r in relations if r.src_entity_id in valid_ids and r.dst_entity_id in valid_ids],
    )


def _assert_distinct_terms_and_kb_paths(
    db_path: str | Path, terms_db_path: str | Path | None
) -> None:
    if terms_db_path is None:
        return
    if Path(db_path).resolve() == Path(terms_db_path).resolve():
        raise ValueError(
            "knowledge db_path must not point to the same file as terms_db_path"
        )


def create_knowledge_database(
    db_path: str | Path,
    *,
    entities: Iterable[EntitySpec],
    aliases: Iterable[AliasSpec],
    contexts: Iterable[ContextSpec],
    relations: Iterable[RelationSpec],
    terms_db_revision: str,
    source_provenance: SourceProvenance,
    skipped_curated_aliases: int = 0,
) -> KnowledgeBuildStats:
    """Create a deterministic ``knowledge.db`` atomically from extracted specs.

    Builds into a sibling temporary file, verifies foreign keys and SQLite
    integrity, and replaces ``db_path`` only after the new artifact succeeds.
    Any failure preserves an existing database at ``db_path`` untouched.
    """
    if not terms_db_revision or not terms_db_revision.strip():
        raise KnowledgeBuildError("terms_db_revision is required")

    entity_by_id: dict[str, EntitySpec] = {}
    for spec in sorted(entities, key=lambda item: item.entity_id):
        entity_by_id.setdefault(spec.entity_id, spec)
    if not entity_by_id:
        raise KnowledgeBuildError("no knowledge entities were extracted")

    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    os.close(fd)
    tmp_path = Path(tmp)
    try:
        conn = sqlite3.connect(tmp_path)
        try:
            conn.row_factory = sqlite3.Row
            initialize_knowledge_db(conn)
            conn.execute("PRAGMA foreign_keys = ON;")

            metadata = {
                "kb_schema_version": KB_SCHEMA_VERSION,
                "terms_db_revision": terms_db_revision.strip(),
                "source_profile": source_provenance.profile,
                "source_repo_url": source_provenance.repo_url,
                "source_commit": source_provenance.commit,
                "source_game_version": source_provenance.game_version,
                "source_resource_version": source_provenance.resource_version,
                "source_changelist": source_provenance.changelist,
            }
            conn.executemany(
                "INSERT INTO kb_metadata(key, value) VALUES (?, ?)",
                sorted(metadata.items()),
            )

            entity_rows = [
                (
                    spec.entity_id,
                    spec.entity_type,
                    spec.source_file,
                    spec.source_id,
                    spec.zh,
                    spec.en,
                    normalize_text(spec.zh),
                    normalize_text(spec.en),
                    spec.trust_tier,
                    spec.context_gloss,
                )
                for spec in entity_by_id.values()
            ]
            conn.executemany(
                """
                INSERT INTO kb_entities(
                  entity_id, entity_type, source_file, source_id, zh, en,
                  zh_norm, en_norm, trust_tier, context_gloss
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                entity_rows,
            )

            alias_rows: list[tuple[str, str, str, str, str, str, int]] = []
            seen_aliases: set[tuple[str, str, str, str]] = set()
            for alias in sorted(
                aliases,
                key=lambda a: (a.entity_id, a.alias_surface, a.lang, a.alias_kind),
            ):
                norm = normalize_text(alias.alias_surface)
                dedup_key = (
                    alias.entity_id,
                    alias.alias_surface,
                    alias.lang,
                    alias.alias_kind,
                )
                if (
                    alias.entity_id not in entity_by_id
                    or not norm
                    or dedup_key in seen_aliases
                ):
                    continue
                seen_aliases.add(dedup_key)
                alias_rows.append(
                    (
                        alias.entity_id,
                        alias.alias_surface,
                        norm,
                        alias.lang,
                        alias.alias_kind,
                        alias.trust_tier,
                        0,
                    )
                )
            conn.executemany(
                """
                INSERT INTO kb_aliases(
                  entity_id, alias_surface, alias_norm, lang, alias_kind,
                  trust_tier, lock_eligible
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                alias_rows,
            )

            context_rows: list[tuple[str, str, str, str, str, str]] = []
            seen_contexts: set[tuple[str, str, str]] = set()
            for ctx in sorted(
                contexts,
                key=lambda c: (c.entity_id, c.context_kind, c.text_key),
            ):
                ctx_key = (ctx.entity_id, ctx.context_kind, ctx.text_key)
                if ctx.entity_id not in entity_by_id or ctx_key in seen_contexts:
                    continue
                seen_contexts.add(ctx_key)
                context_rows.append(
                    (
                        ctx.entity_id,
                        ctx.context_kind,
                        ctx.source_file,
                        ctx.text_key,
                        ctx.zh_text,
                        ctx.en_text,
                    )
                )
            conn.executemany(
                """
                INSERT INTO kb_contexts(
                  entity_id, context_kind, source_file, text_key, zh_text, en_text
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                context_rows,
            )

            relation_rows: list[tuple[str, str, str, str, str]] = []
            seen_relations: set[tuple[str, str, str, str]] = set()
            for rel in sorted(
                relations,
                key=lambda r: (
                    r.src_entity_id,
                    r.relation_type,
                    r.dst_entity_id,
                    r.evidence_key,
                ),
            ):
                rel_key = (
                    rel.src_entity_id,
                    rel.relation_type,
                    rel.dst_entity_id,
                    rel.evidence_key,
                )
                if (
                    rel.src_entity_id not in entity_by_id
                    or rel.dst_entity_id not in entity_by_id
                    or rel_key in seen_relations
                ):
                    continue
                seen_relations.add(rel_key)
                relation_rows.append(
                    (
                        rel.src_entity_id,
                        rel.relation_type,
                        rel.dst_entity_id,
                        rel.source_file,
                        rel.evidence_key,
                    )
                )
            conn.executemany(
                """
                INSERT INTO kb_relations(
                  src_entity_id, relation_type, dst_entity_id, source_file, evidence_key
                ) VALUES (?, ?, ?, ?, ?)
                """,
                relation_rows,
            )

            short_rows: list[tuple[str, int, str, str, str]] = []
            seen_short: set[tuple[str, str, str]] = set()
            fts_rows: list[tuple[str, str, str, str, str]] = []
            seen_fts: set[tuple[str, str]] = set()

            def index_surface(entity: EntitySpec, surface: str, lang: str) -> None:
                norm = normalize_text(surface)
                if not norm:
                    return
                if 1 <= len(norm) <= 2:
                    skey = (norm, entity.entity_id, surface)
                    if skey not in seen_short:
                        seen_short.add(skey)
                        short_rows.append(
                            (norm, len(norm), entity.entity_id, surface, lang)
                        )
                if len(norm) >= 3 or len(surface.strip()) >= 3:
                    fkey = (entity.entity_id, surface)
                    if fkey not in seen_fts:
                        seen_fts.add(fkey)
                        fts_rows.append(
                            (
                                entity.entity_id,
                                surface,
                                entity.zh,
                                entity.en,
                                entity.context_gloss,
                            )
                        )

            for spec in entity_by_id.values():
                index_surface(spec, spec.zh, _detect_lang(spec.zh))
                index_surface(spec, spec.en, _detect_lang(spec.en))
            for entity_id, alias_surface, _norm, lang, *_ in alias_rows:
                index_surface(entity_by_id[entity_id], alias_surface, lang)

            conn.executemany(
                """
                INSERT INTO kb_short_ngrams(ngram, ngram_len, entity_id, surface, lang)
                VALUES (?, ?, ?, ?, ?)
                """,
                short_rows,
            )
            conn.executemany(
                """
                INSERT INTO kb_fts_trigram(entity_id, surface, zh, en, context_gloss)
                VALUES (?, ?, ?, ?, ?)
                """,
                fts_rows,
            )

            fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_violations:
                raise KnowledgeBuildError(
                    f"foreign key check failed with {len(fk_violations)} violation(s)"
                )
            integrity = [str(row[0]) for row in conn.execute("PRAGMA integrity_check")]
            if integrity != ["ok"]:
                raise KnowledgeBuildError(f"integrity check failed: {integrity!r}")

            conn.commit()
            conn.execute("VACUUM")
            curated_alias_rows = sum(
                1 for row in alias_rows if row[5] == "community_curated"
            )
            derived_alias_rows = sum(
                1
                for row in alias_rows
                if row[4] in ("derived_sonata_short", "derived_short_ctx")
            )
            stats = KnowledgeBuildStats(
                entities=len(entity_rows),
                aliases=len(alias_rows),
                contexts=len(context_rows),
                relations=len(relation_rows),
                short_ngrams=len(short_rows),
                fts_rows=len(fts_rows),
                curated_aliases=curated_alias_rows,
                skipped_curated_aliases=max(0, int(skipped_curated_aliases)),
                derived_aliases=derived_alias_rows,
            )
        finally:
            conn.close()
        os.replace(tmp_path, path)
        return stats
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _profile_for_data_dir(
    data_dir: Path, profile_name: str | None = None
) -> SourceProfile:
    if profile_name is not None:
        return get_source_profile(profile_name)
    if (data_dir / "Textmaps").exists():
        return get_source_profile("arikatsu")
    if (data_dir / "ConfigDB").exists():
        return get_source_profile("dimbreath_legacy")
    return get_source_profile()


_SOURCE_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


def validate_source_commit(value: object, *, label: str) -> str:
    """Validate that ``value`` is a 40-character lowercase hex Git commit SHA."""
    if not isinstance(value, str):
        raise KnowledgeBuildError(
            f"{label} source_commit must be a 40-character lowercase hex SHA, "
            f"got {type(value).__name__}"
        )
    if not _SOURCE_COMMIT_RE.fullmatch(value):
        raise KnowledgeBuildError(
            f"{label} source_commit is invalid (expected 40-character lowercase hex SHA): "
            f"{value!r}"
        )
    return value


def read_terms_db_source_commit(terms_db_path: str | Path) -> str:
    """Read ``metadata.source_commit`` strictly read-only from ``terms.db``."""
    path = Path(terms_db_path)
    if not path.is_file():
        raise KnowledgeBuildError(f"terms database does not exist: {path}")
    try:
        conn = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro",
            uri=True,
            check_same_thread=False,
        )
    except sqlite3.Error as exc:
        raise KnowledgeBuildError(f"cannot open terms database: {exc}") from exc
    try:
        with closing(conn):
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            row = conn.execute(
                "SELECT value FROM metadata WHERE key = 'source_commit'"
            ).fetchone()
    except sqlite3.Error as exc:
        raise KnowledgeBuildError(
            f"failed reading metadata.source_commit from {path}: {exc}"
        ) from exc
    if row is None:
        raise KnowledgeBuildError(
            f"terms database metadata.source_commit is missing: {path}"
        )
    return validate_source_commit(row["value"], label=f"terms database {path}")


def build_knowledge_database(
    data_dir: str | Path,
    db_path: str | Path,
    *,
    terms_db_path: str | Path | None = None,
    terms_db_revision: str | None = None,
    profile_name: str | None = None,
    source_provenance: SourceProvenance | None = None,
) -> KnowledgeBuildStats:
    """Build ``knowledge.db`` atomically from a WutheringData directory."""
    _assert_distinct_terms_and_kb_paths(db_path, terms_db_path)
    root = Path(data_dir)
    terms_source_commit: str | None = None
    if terms_db_path is not None:
        terms_source_commit = read_terms_db_source_commit(terms_db_path)
    if terms_db_revision is None:
        if terms_db_path is None:
            raise KnowledgeBuildError(
                "either terms_db_path or terms_db_revision is required"
            )
        resolved_revision = compute_terms_db_revision(terms_db_path)
    else:
        resolved_revision = terms_db_revision

    provenance = (
        source_provenance
        if source_provenance is not None
        else inspect_data_source(root, _profile_for_data_dir(root, profile_name).name)
    )
    if terms_source_commit is not None:
        data_commit = validate_source_commit(
            provenance.commit, label="knowledge build data source"
        )
        if terms_source_commit != data_commit:
            raise KnowledgeBuildError(
                "terms.db source_commit does not match knowledge build data source: "
                f"terms.db={terms_source_commit[:12]}, "
                f"data_source={data_commit[:12]}"
            )
    extract_stats: dict[str, int] = {}
    entities, aliases, contexts, relations = extract_knowledge_records(
        root, stats_out=extract_stats
    )
    return create_knowledge_database(
        db_path,
        entities=entities,
        aliases=aliases,
        contexts=contexts,
        relations=relations,
        terms_db_revision=resolved_revision,
        source_provenance=provenance,
        skipped_curated_aliases=extract_stats.get("skipped_curated_aliases", 0),
    )


def build_knowledge_database_atomic(
    data_dir: str | Path,
    db_path: str | Path,
    *,
    terms_db_path: str | Path | None = None,
    terms_db_revision: str | None = None,
    profile_name: str | None = None,
    source_provenance: SourceProvenance | None = None,
) -> KnowledgeBuildStats:
    """Atomic compatibility alias for :func:`build_knowledge_database`."""
    return build_knowledge_database(
        data_dir,
        db_path,
        terms_db_path=terms_db_path,
        terms_db_revision=terms_db_revision,
        profile_name=profile_name,
        source_provenance=source_provenance,
    )
