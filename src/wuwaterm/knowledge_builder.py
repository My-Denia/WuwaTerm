"""Build the companion versioned entity knowledge base (``knowledge.db``).

Reads WutheringData BinData configs and MultiText tables, filters deterministic
dirty/placeholder strings, cleans rich-text markup, extracts official
``<te href=TermId>`` anchors and foreign-key relations, and writes an atomic
SQLite companion database bound to ``terms_db_revision``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .cancellation import CANCEL_CHECK_BATCH, observe_cancellation
from .cjk_span import is_ordinary_cjk_word
from .constants import (
    ARIKATSU_MULTITEXT_SOURCE_FILE,
    FLOW_STATE_SOURCE,
    TEXTMAP_REDIRECT_DIRS,
    SourceProfile,
    get_source_profile,
)
from .corpus_builder import (
    OfficialTexts,
    ParallelText,
    compute_parallel_revision,
    extract_parallel_texts,
    write_parallel_corpus,
)
from .data_source import SourceProvenance, inspect_data_source
from .dialogue_corpus import write_dialogue_corpus
from .domain_knowledge import (
    ENTITY_TYPE_POLICIES,
    entity_policy,
    HOMOGRAPH_ENGLISH_WORDS,
    TrustTier,
    is_homograph_risk_surface,
    is_single_cjk_char,
    is_single_latin_word,
    latin_content_words,
)
from .english_plural import plural_forms
from .knowledge_archive import (
    ArchiveExtractionResult,
    EntityCard,
    extract_knowledge_archive,
    has_role_profile,
    parse_te_href_attr,
    render_compact_card,
)
from .knowledge_archive import is_dirty_text as is_archive_placeholder
from .knowledge_db import (
    KB_BUILDER_VERSION,
    KB_PARALLEL_CORPUS_ABSENT,
    KB_PARALLEL_CORPUS_INCLUDED,
    KB_PARALLEL_CORPUS_METADATA_KEY,
    KB_SCHEMA_VERSION,
    KB_SCRIPT_HANS,
    KB_SCRIPT_HANT,
    KB_SCRIPT_LATN,
    compute_kb_feature_fingerprint,
    compute_terms_db_revision,
    initialize_knowledge_db,
    read_packaged_curated_aliases_bytes,
    read_community_expressions,
)
from .knowledge_mining import MiningResult, mine_aligned_corpus
from .normalize import CJK_RE, LATIN_RE, TAG_RE, normalize_text


class KnowledgeBuildError(RuntimeError):
    """Raised when ``knowledge.db`` extraction or persistence fails."""


_SPACE_RE = re.compile(r"\s+")
_TE_ANCHOR_RE = re.compile(
    r"""<te\b((?:[^"'>]|"[^"]*"|'[^']*')*)>(.*?)</te>""",
    re.IGNORECASE | re.DOTALL,
)
# Official exploration-tool names live in the already-loaded bilingual
# TextMaps under same-key ``ExploreTools_<digits>_Name`` entries. They are
# imported into the companion KB only (never terms.db / hard locks) after the
# structural filters in extract_knowledge_records step 16.
_EXPLORE_TOOLS_KEY_RE = re.compile(r"^ExploreTools_(0|[1-9]\d*)_Name$")
_WORD_TBA_RE = re.compile(r"\b(?:tba|tbd)\b", re.IGNORECASE)
_MAX_GLOSS_SCALARS = 240
_CJK_ONLY_RE = re.compile(r"^[\u3400-\u9fff]+$")
_ASCII_ALNUM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9'-]*$")
_DERIVED_WEAPON_FORBIDDEN_CHARS: frozenset[str] = frozenset("的之")
# The archive/mining pass aligns these three MultiText files 1:1. A source that
# carries fewer languages (a legacy layout, or a small synthetic fixture) keeps
# building: the structured tables are then written empty instead of failing.
_ARCHIVE_TEXTMAP_LANGUAGES = ("zh-Hans", "zh-Hant", "en")
# Archive card prefixes that already own a differently-named builder entity.
_ARCHIVE_ENTITY_PREFIX_MAP = {"role": "resonator"}

# Ordinary English single words that collide with curated player slang or short
# weapon/echo/sonata names; any alias matching this set is automatically forced
# to carry the ``_ctx`` domain-context suffix at build time.
_ORDINARY_ENGLISH_ALIAS_WORDS: frozenset[str] = HOMOGRAPH_ENGLISH_WORDS | frozenset(
    {
        "abyss", "aug", "calc", "calculator", "cam", "cart", "carte", "chafe",
        "concerto", "cosmic", "defier", "dirge", "eclipse", "elegy", "erosion",
        "fallacy", "firmament", "frazzle", "frosty", "harvest", "heron", "hymn",
        "lioness", "mech", "moonlit", "mort", "razor", "rider", "rime", "roc",
        "sentry", "sirens", "static", "stellar", "string", "valor", "veil",
        "verdant", "verity", "wildfire", "woodland",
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
    index_english: bool = True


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
    dialogue_occurrences: int = 0
    parallel_rows: int = 0
    parallel_source_files: int = 0
    parallel_redirects_excluded: int = 0
    archive_cards: int = 0
    zh_hant_aliases: int = 0
    dossiers: int = 0
    surface_prior_rows: int = 0
    sense_rows: int = 0
    phrase_rows: int = 0


@dataclass(frozen=True)
class ArchiveMiningBundle:
    """The optional archive cards and mined tables for one knowledge build."""

    archive: ArchiveExtractionResult | None = None
    mining: MiningResult | None = None
    status: str = "skipped_missing_textmaps"


def clean_kb_text(raw: str | None) -> str:
    """Reject the same placeholders as the archive after stripping rich text."""
    if not raw or not isinstance(raw, str):
        return ""
    text = _SPACE_RE.sub(" ", TAG_RE.sub("", raw).replace("\\n", " ")).strip()
    if is_archive_placeholder(text) or "敬请期待" in text or "测试文本" in text or _WORD_TBA_RE.search(text):
        return ""
    return text


def is_dirty_text(raw: str | None) -> bool:
    return not clean_kb_text(raw)


def extract_te_anchors(raw: str | None) -> list[tuple[str, str]]:
    """Extract ``(term_id, cleaned_anchor_surface)`` pairs from ``<te href=...>`` tags.

    Rejects non-numeric or truncated ``href`` values (such as ``href="12a"``)
    and ``href="0"``.
    """
    if not raw or "<te" not in raw.casefold() or is_dirty_text(raw):
        return []
    anchors: list[tuple[str, str]] = []
    for match in _TE_ANCHOR_RE.finditer(raw):
        term_id = parse_te_href_attr(match.group(1))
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
    needs_ctx = bool(requires_domain_context) or (
        bool(stripped)
        and (
            is_single_cjk_char(stripped)
            or is_ordinary_cjk_word(stripped)
            or is_homograph_risk_surface(stripped)
            or (
                _ASCII_ALNUM_RE.fullmatch(stripped) is not None
                and LATIN_RE.search(stripped) is not None
                and len(norm) <= 3
            )
            or (
                is_single_latin_word(stripped)
                and stripped.casefold() in _ORDINARY_ENGLISH_ALIAS_WORDS
            )
        )
    )
    return f"{kind}_ctx" if needs_ctx and not kind.endswith("_ctx") else kind


def load_curated_aliases(
    path: str | Path | None = None,
) -> tuple[CuratedAliasEntry, ...]:
    """Load and validate packaged (or explicit) ``curated_aliases.json`` entries."""
    if path is not None:
        raw_text = Path(path).read_text(encoding="utf-8")
    else:
        raw_bytes = read_packaged_curated_aliases_bytes()
        if raw_bytes is None:
            return ()
        raw_text = raw_bytes.decode("utf-8")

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


@dataclass(frozen=True)
class RawTextMaps:
    """The official Chinese and English ``MultiText`` records, text unmodified."""

    zh: OfficialTexts
    en: OfficialTexts
    # The files read, relative to the data directory.
    sources: tuple[str, ...]


_MASK_ONLY_RE = re.compile(r"[\s*]*")


def _load_raw_textmaps(data_dir: Path) -> RawTextMaps:
    arikatsu_zh = data_dir / "Textmaps" / "zh-Hans" / "multi_text" / "MultiText.json"
    arikatsu_en = data_dir / "Textmaps" / "en" / "multi_text" / "MultiText.json"
    if arikatsu_zh.is_file() and arikatsu_en.is_file():
        sides: list[OfficialTexts] = []
        sources = [
            path.relative_to(data_dir).as_posix() for path in (arikatsu_zh, arikatsu_en)
        ]
        for lang_dir, path in (("zh-Hans", arikatsu_zh), ("en", arikatsu_en)):
            texts, redirects = _parse_arikatsu_raw(path)
            resolved, tables_read = _resolve_redirects(data_dir, lang_dir, redirects)
            sides.append(OfficialTexts(texts, frozenset(redirects), resolved))
            sources.extend(tables_read)
        return RawTextMaps(sides[0], sides[1], tuple(sources))

    legacy_zh = data_dir / "TextMap" / "zh-Hans" / "MultiText.json"
    legacy_en = data_dir / "TextMap" / "en" / "MultiText.json"
    if legacy_zh.is_file() and legacy_en.is_file():
        zh_obj = _load_json(legacy_zh)
        en_obj = _load_json(legacy_en)
        if not isinstance(zh_obj, dict) or not isinstance(en_obj, dict):
            raise KnowledgeBuildError("legacy MultiText.json must be JSON objects")
        return RawTextMaps(
            OfficialTexts(_text_records(zh_obj), frozenset(), {}),
            OfficialTexts(_text_records(en_obj), frozenset(), {}),
            tuple(p.relative_to(data_dir).as_posix() for p in (legacy_zh, legacy_en)),
        )

    raise KnowledgeBuildError(f"missing MultiText files under {data_dir}")


def _require_bin_root(root: Path) -> Path:
    bin_root = root / "BinData"
    if not bin_root.is_dir():
        raise KnowledgeBuildError(f"missing BinData directory: {bin_root}")
    return bin_root


def _parse_arikatsu_raw(path: Path) -> tuple[dict[str, str], dict[str, Any]]:
    """Return ``(texts, redirects)``; ``redirects`` maps a key to its nonzero ``RedirectDbIndex``."""
    raw = _load_json(path)
    if not isinstance(raw, list):
        raise KnowledgeBuildError(f"expected JSON array in {path}")
    texts: dict[str, str] = {}
    redirects: dict[str, Any] = {}
    for row in raw:
        if not isinstance(row, dict):
            continue
        record = _text_record(row.get("Id"), row.get("Content"))
        if record is not None:
            key, content = record
            texts[key] = content
            redirect = row.get("RedirectDbIndex")
            if redirect not in (None, 0):
                redirects[key] = redirect
    return texts, redirects


def _text_record(key: object, content: object) -> tuple[str, str] | None:
    """Return ``(key, text)`` for a usable record: a non-blank string key and a string text, never ``str(None)``."""
    if isinstance(key, str) and key.strip() and isinstance(content, str):
        return key, content
    return None


def _text_records(obj: dict[Any, Any]) -> dict[str, str]:
    records = (_text_record(k, v) for k, v in obj.items())
    return dict(record for record in records if record is not None)


def _resolve_redirects(
    data_dir: Path, lang_dir: str, redirects: dict[str, Any]
) -> tuple[dict[str, str], list[str]]:
    """Read the official text of redirected keys; return ``(resolved, tables_read)``.

    A key resolves only through the table its own ``RedirectDbIndex`` names,
    from the same key in the same language. A missing table or key, a blank or
    mask-only (``*``) text and an unknown index leave the key unresolved. No
    table is opened when no key redirects to it.
    """
    resolved: dict[str, str] = {}
    tables_read: list[str] = []
    for index, table_dir in TEXTMAP_REDIRECT_DIRS.items():
        keys = [key for key, redirect in redirects.items() if redirect == index]
        table_path = data_dir / "Textmaps" / lang_dir / table_dir / "MultiText.json"
        if not keys or not table_path.is_file():
            continue
        table_texts, _ = _parse_arikatsu_raw(table_path)
        tables_read.append(table_path.relative_to(data_dir).as_posix())
        for key in keys:
            text = table_texts.get(key)
            if text is not None and _MASK_ONLY_RE.fullmatch(text) is None:
                resolved[key] = text
    return resolved, tables_read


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


@dataclass(frozen=True)
class _FkSpec:
    relation_type: str
    dst_prefix: str
    field: str
    evidence_fmt: str
    is_list: bool = False


@dataclass(frozen=True)
class _TableSpec:
    rel_path: str
    entity_type: str
    id_field: str = "Id"
    name_field: str = "Name"
    name_fallback_fmt: str = ""
    contexts: tuple[tuple[str, str, str], ...] = ()
    fks: tuple[_FkSpec, ...] = ()
    fallback_zh_field: str = ""


_SIMPLE_TABLE_SPECS: tuple[_TableSpec, ...] = (
    _TableSpec(
        "element_info/elementinfo.json", "element",
        contexts=(("element_desc", "Describe", ""),),
    ),
    _TableSpec(
        "influence/influence.json", "influence",
        name_field="Title", name_fallback_fmt="Influence_{sid}_Title",
        contexts=(("influence_intro", "Introduction", "Influence_{sid}_Introduction"),),
    ),
    _TableSpec(
        "influence/country.json", "country",
        name_field="Title", name_fallback_fmt="Country_{sid}_Title",
        contexts=(("country_desc", "Desc", "Country_{sid}_Desc"),),
        fks=(_FkSpec("contains_influence", "influence", "Influences", "country:{sid}:influence", True),),
    ),
    _TableSpec(
        "area/area.json", "area", id_field="AreaId", name_field="Title",
        fks=(
            _FkSpec("in_country", "country", "CountryId", "area:{sid}:country"),
            _FkSpec("child_of_area", "area", "Father", "area:{sid}:father"),
        ),
    ),
    _TableSpec(
        "role/roletag.json", "role_tag", name_field="TagName",
        contexts=(("role_tag_desc", "TagDesc", ""),),
    ),
    _TableSpec(
        "resonate_chain/resonantchain.json", "resonant_chain", name_field="NodeName",
        contexts=(("chain_effect", "AttributesDescription", ""),),
        fks=(_FkSpec("chain_of", "resonator", "GroupId", "chain:{sid}:role"),),
    ),
    _TableSpec(
        "monster_Info/monsterinfo.json", "monster",
        contexts=(("monster_desc", "DiscoveredDes", ""), ("monster_undiscovered", "UndiscoveredDes", "")),
        fks=(
            _FkSpec("has_element", "element", "ElementIdArray", "monster:{sid}:element", True),
            _FkSpec("inhabits_area", "area", "PerchId", "monster:{sid}:area", True),
        ),
    ),
)

_TERM_SPEC = _TableSpec(
    "Term/termconfig.json", "term",
    name_field="", name_fallback_fmt="Term{sid}_Title",
    contexts=(("term_desc", "", "Term{sid}_Desc"),),
    fallback_zh_field="Term",
)
_ROLE_SPEC = _TableSpec(
    "role/roleinfo.json", "resonator",
    contexts=(("introduction", "Introduction", ""),),
    fks=(
        _FkSpec("has_element", "element", "ElementId", "role:{sid}:element"),
        _FkSpec("has_role_tag", "role_tag", "Tag", "role:{sid}:tag", True),
        _FkSpec("belongs_to_influence", "influence", "PartyId", "role:{sid}:party"),
        _FkSpec("uses_weapon", "weapon", "InitWeaponItemId", "role:{sid}:weapon"),
    ),
)
_SKILL_SPEC = _TableSpec(
    "skill/skill.json", "skill", name_field="SkillName",
    contexts=(("skill_describe", "SkillDescribe", ""), ("skill_resume", "SkillResume", "")),
    fks=(_FkSpec("skill_of", "resonator", "SkillGroupId", "skill:{sid}:role"),),
)
_WEAPON_SPEC = _TableSpec(
    "weapon/weaponconf.json", "weapon", id_field="ItemId", name_field="WeaponName",
    contexts=(("weapon_desc", "Desc", ""), ("weapon_bg", "BgDescription", "")),
)
_SONATA_SPEC = _TableSpec(
    "phantom/phantomfetter.json", "sonata_fetter",
    contexts=(("fetter_effect", "EffectDescription", ""), ("fetter_simple", "SimplyEffectDesc", "")),
)


def extract_knowledge_records(
    data_dir: str | Path,
    *,
    curated_aliases: Iterable[CuratedAliasEntry] | None = None,
    stats_out: dict[str, int] | None = None,
    textmaps: RawTextMaps | None = None,
    check_cancelled: Callable[[], None] | None = None,
) -> tuple[
    list[EntitySpec],
    list[AliasSpec],
    list[ContextSpec],
    list[RelationSpec],
]:
    """Extract entities, aliases, bilingual contexts and FK relations from WutheringData.

    ``textmaps`` lets a caller that also needs the raw texts (the parallel
    corpus) load the large ``MultiText`` files once; it is read from
    ``data_dir`` when omitted.
    """
    root = Path(data_dir)
    bin_root = _require_bin_root(root)

    if textmaps is None:
        textmaps = _load_raw_textmaps(root)
    zh_raw_map, en_raw_map = textmaps.zh.texts, textmaps.en.texts
    observe_cancellation(check_cancelled)

    entities: dict[str, EntitySpec] = {}
    aliases: list[AliasSpec] = []
    contexts: list[ContextSpec] = []
    relations: list[RelationSpec] = []
    anchor_sources: list[tuple[str | None, str, str, str, str]] = []
    extracted_weapons: list[tuple[str, str]] = []
    extracted_sonatas: list[tuple[str, str]] = []

    def add_entity(spec: EntitySpec) -> None:
        prev = entities.get(spec.entity_id)
        if prev is None or (not prev.context_gloss and spec.context_gloss):
            entities[spec.entity_id] = spec

    def add_context_and_anchors(
        *, entity_id: str, context_kind: str, source_file: str, text_key: Any
    ) -> str:
        zh_clean, en_clean, zh_raw, en_raw = _clean_pair(text_key, zh_raw_map, en_raw_map)
        if not isinstance(text_key, str) or (not zh_clean and not en_clean):
            return ""
        contexts.append(
            ContextSpec(entity_id, context_kind, source_file, text_key, zh_clean, en_clean)
        )
        anchor_sources.append((entity_id, source_file, text_key, zh_raw, en_raw))
        return _format_gloss(zh_clean, en_clean)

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
            EntitySpec(entity_id, entity_type, source_file, source_id, zh, en, trust_tier, gloss)
        )
        return zh, en

    def extract_table(
        spec: _TableSpec,
    ) -> Iterator[tuple[str, str, dict[str, Any], tuple[str, str]]]:
        source_file = f"BinData/{spec.rel_path}"
        for row_index, (sid, row) in enumerate(
            _iter_valid_rows(bin_root / spec.rel_path, spec.id_field), 1
        ):
            if row_index % CANCEL_CHECK_BATCH == 0:
                observe_cancellation(check_cancelled)
            entity_id = f"{spec.entity_type}:{sid}"
            name_key = (row.get(spec.name_field) if spec.name_field else None) or (
                spec.name_fallback_fmt.format(sid=sid) if spec.name_fallback_fmt else None
            )
            # Non-player rows still name an actor and may be the target of a skill FK.
            label_only = spec is _ROLE_SPEC and not has_role_profile(row)
            ctx_specs = tuple(
                (
                    ctx_kind,
                    (row.get(ctx_field) if ctx_field else None)
                    or (ctx_fmt.format(sid=sid) if ctx_fmt else None),
                )
                for ctx_kind, ctx_field, ctx_fmt in spec.contexts
                if not label_only
            )
            pair = add_bilingual_entity(
                entity_id=entity_id,
                entity_type=spec.entity_type,
                source_file=source_file,
                source_id=sid,
                name_key=name_key,
                context_specs=ctx_specs,
                fallback_zh=row.get(spec.fallback_zh_field) if spec.fallback_zh_field else None,
                trust_tier="official_derived" if label_only else "official_authoritative",
            )
            if pair is None or label_only:
                continue
            for fk in spec.fks:
                raw_val = row.get(fk.field)
                targets = raw_val if fk.is_list and isinstance(raw_val, list) else ([] if fk.is_list else [raw_val])
                ev_prefix = fk.evidence_fmt.format(sid=sid)
                for target in targets:
                    tid = _valid_id_str(target)
                    if tid is not None and f"{fk.dst_prefix}:{tid}" != entity_id:
                        relations.append(
                            RelationSpec(
                                entity_id,
                                fk.relation_type,
                                f"{fk.dst_prefix}:{tid}",
                                source_file,
                                f"{ev_prefix}:{tid}",
                            )
                        )
            yield entity_id, sid, row, pair

    # 1–6, 8, 12. Simple declarative tables. A term's own ``Term`` field is an
    # editor label ("同行" for the displayed "同排"), so it is never an alias.
    for table_spec in (_TERM_SPEC, *_SIMPLE_TABLE_SPECS):
        for _ in extract_table(table_spec):
            pass

    # 7. roleinfo.json
    for entity_id, _sid, row, pair in extract_table(_ROLE_SPEC):
        nick_zh, nick_en, _, _ = _clean_pair(row.get("NickName"), zh_raw_map, en_raw_map)
        for surface, canonical in ((nick_zh, pair[0]), (nick_en, pair[1])):
            if surface and surface != canonical:
                aliases.append(AliasSpec(entity_id, surface, _detect_lang(surface), "nickname", "official_authoritative"))

    # 9. skill.json & skilldescription.json
    skill_level_group_to_entity: dict[str, str] = {}
    for entity_id, _sid, row, _pair in extract_table(_SKILL_SPEC):
        if (slg := _valid_id_str(row.get("SkillLevelGroupId"))) is not None:
            skill_level_group_to_entity.setdefault(slg, entity_id)

    for _sid, row in _iter_valid_rows(bin_root / "skill" / "skilldescription.json", "Id"):
        slg = _valid_id_str(row.get("SkillLevelGroupId"))
        if (owner_entity := skill_level_group_to_entity.get(slg) if slg else None) is None:
            continue
        for ctx_kind, field in (("skill_attribute", "AttributeName"), ("skill_attribute_desc", "Description")):
            add_context_and_anchors(
                entity_id=owner_entity,
                context_kind=ctx_kind,
                source_file="BinData/skill/skilldescription.json",
                text_key=row.get(field),
            )

    # 10. weaponconf.json & weaponreson.json
    reson_id_to_weapons: dict[str, list[str]] = defaultdict(list)
    for entity_id, _sid, row, weapon_pair in extract_table(_WEAPON_SPEC):
        extracted_weapons.append((entity_id, weapon_pair[0]))
        if (reson_id := _valid_id_str(row.get("ResonId"))) is not None and entity_id not in reson_id_to_weapons[reson_id]:
            reson_id_to_weapons[reson_id].append(entity_id)

    for _sid, row in _iter_valid_rows(bin_root / "weapon" / "weaponreson.json", "Id"):
        if (reson_id := _valid_id_str(row.get("ResonId"))) is None:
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
                        entity_id,
                        "passive_of",
                        weapon_entity,
                        "BinData/weapon/weaponreson.json",
                        f"weapon_reson:{reson_id}:weapon:{weapon_entity}",
                    )
                )

    # 11. phantomfetter.json, phantomfettergroup.json & phantomskill.json
    for entity_id, _sid, _row, sonata_pair in extract_table(_SONATA_SPEC):
        extracted_sonatas.append((entity_id, sonata_pair[0]))

    for sid, row in _iter_valid_rows(bin_root / "phantom" / "phantomfettergroup.json", "Id"):
        if not isinstance((raw_fetter_map := row.get("FetterMap")), list):
            continue
        by_pieces = {
            entry.get("Key"): fid
            for entry in raw_fetter_map
            if isinstance(entry, dict) and (fid := _valid_id_str(entry.get("Value"))) is not None
        }
        id2, id5 = by_pieces.get(2), by_pieces.get(5)
        if id2 is not None and id5 is not None and id2 != id5:
            relations.append(
                RelationSpec(
                    f"sonata_fetter:{id2}",
                    "same_sonata_group",
                    f"sonata_fetter:{id5}",
                    "BinData/phantom/phantomfettergroup.json",
                    f"fetter_group:{sid}:{id2}:{id5}",
                )
            )

    for sid, row in _iter_valid_rows(bin_root / "phantom" / "phantomskill.json", "PhantomSkillId"):
        entity_id = f"echo_skill:{sid}"
        desc_zh, desc_en, _, _ = _clean_pair(row.get("SimplyDescription"), zh_raw_map, en_raw_map)
        if not desc_zh or not desc_en:
            desc_zh, desc_en, _, _ = _clean_pair(row.get("DescriptionEx"), zh_raw_map, en_raw_map)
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
                entity_id, "echo_skill", "BinData/phantom/phantomskill.json",
                sid, desc_zh[:80], desc_en[:120], "official_derived", gloss,
            )
        )

    # 13. Process official <te href=TermId> anchors across contexts + standalone MultiText
    def add_te_anchors(
        lang_code: str,
        raw_text: str,
        *,
        src_entity_id: str | None = None,
        source_file: str = "",
        text_key: str = "",
    ) -> None:
        for term_id, surface in extract_te_anchors(raw_text):
            target_id = f"term:{term_id}"
            if target_id not in entities:
                continue
            if src_entity_id is not None and src_entity_id != target_id:
                relations.append(
                    RelationSpec(
                        src_entity_id, "mentions_term", target_id, source_file, f"{text_key}:{term_id}"
                    )
                )

            # A link still establishes a mention even if its display text
            # is a template or a narrative reference rather than a name.
            if "{" in surface or "}" in surface:
                continue
            if lang_code == "en":
                if surface == surface.lower():
                    continue
                name = entities[target_id].en
                words = latin_content_words(name)
                initials = "".join(word[0] for word in words)
                acronym = len(initials) > 1 and surface.casefold() == initials
                if (
                    surface.casefold() != name.casefold()
                    and not acronym
                    and set(words).isdisjoint(latin_content_words(surface))
                ):
                    aliases.append(
                        AliasSpec(target_id, surface, lang_code, "te_anchor_ctx", "official_derived")
                    )
                    continue
            aliases.append(AliasSpec(target_id, surface, lang_code, "te_anchor"))

    observe_cancellation(check_cancelled)
    seen_context_keys: set[str] = set()
    for src_entity_id, source_file, text_key, zh_raw, en_raw in anchor_sources:
        seen_context_keys.add(text_key)
        for lang_code, raw_text in (("zh", zh_raw), ("en", en_raw)):
            add_te_anchors(
                lang_code, raw_text, src_entity_id=src_entity_id,
                source_file=source_file, text_key=text_key,
            )

    for lang_code, raw_map in (("zh", zh_raw_map), ("en", en_raw_map)):
        # Only anchor-bearing entries contribute. Keep their deterministic
        # key order without sorting the entire translation catalogue.
        keys = (
            key for key, raw in raw_map.items()
            if key not in seen_context_keys and "<te" in raw.casefold()
        )
        for text_key in sorted(keys):
            add_te_anchors(lang_code, raw_map[text_key])

    # 14. Deterministic structural abbreviations (official_derived, lock_eligible = 0)
    # Two and five piece records share one name. Count distinct names,
    # not rows, before treating a generated prefix as unambiguous.
    sonata_prefixes = Counter(zh[:2] for zh in {name for _, name in extracted_sonatas})
    for sonata_eid, sonata_zh in extracted_sonatas:
        if len(sonata_zh) >= 4 and _CJK_ONLY_RE.fullmatch(sonata_zh):
            short_surface = f"{sonata_zh[:2]}套"
            if sonata_prefixes[sonata_zh[:2]] == 1 and not is_ordinary_cjk_word(short_surface):
                aliases.append(
                    AliasSpec(sonata_eid, short_surface, "zh", "derived_sonata_short", "official_derived")
                )

    four_char_weapons = [
        (eid, zh) for eid, zh in extracted_weapons if len(zh) == 4 and _CJK_ONLY_RE.fullmatch(zh)
    ]
    weapon_prefix_counts = Counter(zh[:2] for _eid, zh in four_char_weapons)
    for weapon_eid, weapon_zh in four_char_weapons:
        prefix2 = weapon_zh[:2]
        if (
            weapon_prefix_counts[prefix2] == 1
            and not is_ordinary_cjk_word(prefix2)
            and not any(ch in _DERIVED_WEAPON_FORBIDDEN_CHARS for ch in prefix2)
        ):
            aliases.append(
                AliasSpec(weapon_eid, prefix2, "zh", "derived_short_ctx", "official_derived")
            )

    # White/green stats and current/max values can share a display pair.
    # Prefer the lowest source ID so aliases keep a stable target.
    property_path = "BinData/property/propertyindex.json"
    properties: dict[tuple[str, str], EntitySpec] = {}
    for sid, row in _iter_valid_rows(root / property_path, "Id"):
        if not (sid.isascii() and sid.isdigit()) or not int(sid):
            continue
        zh, en, _, _ = _clean_pair(row.get("Name"), zh_raw_map, en_raw_map)
        if not zh or not en:
            continue
        pair = normalize_text(zh), normalize_text(en)
        if not pair[0] or not pair[1]:
            continue
        if pair not in properties or int(sid) < int(properties[pair].source_id):
            properties[pair] = EntitySpec(
                f"property:{sid}", "property", property_path, sid, zh, en
            )
    for prop in properties.values():
        add_entity(prop)

    # This bonus is a phrase in a bilingual combat tip, not a PropertyIndex row.
    tip = "InstanceDungeon_308060_MonsterTips"
    zh_bonus, en_bonus = "全属性伤害提升", "All-Attribute DMG Bonus"
    if zh_bonus in zh_raw_map.get(tip, "") and en_bonus in en_raw_map.get(tip, ""):
        add_entity(EntitySpec(
            "property:all_attribute_bonus", "property", ARIKATSU_MULTITEXT_SOURCE_FILE,
            tip, zh_bonus, en_bonus, "official_derived",
        ))

    # 15. Curated community aliases (community_curated, lock_eligible = 0, auto _ctx guard)
    curated_entries = tuple(curated_aliases) if curated_aliases is not None else load_curated_aliases()
    added_curated_count = 0
    skipped_curated_count = 0
    for curated in curated_entries:
        target_spec = entities.get(curated.entity_id)
        cleaned_surface = clean_kb_text(curated.alias_surface) if target_spec is not None else ""
        surf_norm = normalize_text(cleaned_surface) if cleaned_surface else ""
        if (
            target_spec is None
            or not entity_policy(target_spec.entity_type, target_spec.trust_tier).profile_eligible
            or not surf_norm
            or surf_norm in {normalize_text(target_spec.zh), normalize_text(target_spec.en)}
        ):
            skipped_curated_count += 1
            continue
        effective_kind = enforce_alias_domain_context_kind(
            cleaned_surface, curated.alias_kind, requires_domain_context=curated.requires_domain_context
        )
        aliases.append(
            AliasSpec(curated.entity_id, cleaned_surface, curated.lang, effective_kind, "community_curated")
        )
        added_curated_count += 1

    if stats_out is not None:
        stats_out["curated_aliases"] = added_curated_count
        stats_out["skipped_curated_aliases"] = skipped_curated_count

    entity_list = sorted(entities.values(), key=lambda e: e.entity_id)
    valid_ids = set(entities)
    # Upstream RoleInfo NickName fields can point at another role's text
    # (a copy error in the source data). A derived nickname that is exactly
    # another entity's canonical name would hang that name on the wrong
    # entity. Apply the same rule to generated shorts, never curated aliases.
    canonical_owners: dict[str, set[str]] = {}
    for spec in entities.values():
        for canonical in (spec.zh, spec.en):
            norm = normalize_text(canonical)
            if norm:
                canonical_owners.setdefault(norm, set()).add(spec.entity_id)
    guarded_aliases: list[AliasSpec] = []
    skipped_nickname_collisions = 0
    for alias in aliases:
        if alias.alias_kind in {"nickname", "derived_sonata_short", "derived_short_ctx"}:
            owners = canonical_owners.get(normalize_text(alias.alias_surface), set())
            if owners - {alias.entity_id}:
                if alias.alias_kind == "nickname":
                    skipped_nickname_collisions += 1
                continue
        guarded_aliases.append(alias)
    if stats_out is not None and skipped_nickname_collisions:
        stats_out["skipped_nickname_collisions"] = skipped_nickname_collisions

    # 16. Official exploration-tool name candidates (soft evidence only,
    # never terms.db). This runs after every original entity and alias and
    # after the nickname guard above, so a tool name can never displace an
    # original nickname. It reuses the bilingual maps loaded at the top and
    # never re-reads the TextMaps. Only complete same-key pairs whose key is
    # a canonical numeric id that reconstructs the full original key are
    # candidates; identical normalized pairs keep the smallest id, and any
    # pair involved in a tool-internal bidirectional mismatch is discarded
    # wholesale (no first-by-number wins). Final admission against the
    # terms surfaces and the surfaces already occupied by original
    # entities, aliases, and derived stems happens in
    # create_knowledge_database. No aliases, contexts, or relations are
    # derived from these names.
    tool_pairs: dict[tuple[str, str], tuple[int, str, str]] = {}
    for text_key in zh_raw_map:
        match = _EXPLORE_TOOLS_KEY_RE.fullmatch(text_key)
        if match is None:
            continue
        tool_id = int(match.group(1))
        if f"ExploreTools_{tool_id}_Name" != text_key:
            continue
        zh_clean, en_clean, _zh_raw, _en_raw = _clean_pair(
            text_key, zh_raw_map, en_raw_map
        )
        if not zh_clean or not en_clean:
            continue
        zh_norm = normalize_text(zh_clean)
        en_norm = normalize_text(en_clean)
        if not zh_norm or not en_norm:
            continue
        pair_key = (zh_norm, en_norm)
        previous = tool_pairs.get(pair_key)
        if previous is None or tool_id < previous[0]:
            tool_pairs[pair_key] = (tool_id, zh_clean, en_clean)
    tool_zh_to_en: dict[str, set[str]] = defaultdict(set)
    tool_en_to_zh: dict[str, set[str]] = defaultdict(set)
    for zh_norm, en_norm in tool_pairs:
        tool_zh_to_en[zh_norm].add(en_norm)
        tool_en_to_zh[en_norm].add(zh_norm)
    for (zh_norm, en_norm), (tool_id, zh_clean, en_clean) in sorted(
        tool_pairs.items(), key=lambda item: item[1][0]
    ):
        if len(tool_zh_to_en[zh_norm]) > 1 or len(tool_en_to_zh[en_norm]) > 1:
            continue
        entity_id = f"exploration_tool:{tool_id}"
        if entity_id in entities:
            continue
        add_entity(
            EntitySpec(
                entity_id,
                "exploration_tool",
                ARIKATSU_MULTITEXT_SOURCE_FILE,
                str(tool_id),
                zh_clean,
                en_clean,
                "official_authoritative",
                "",
            )
        )
    # Packaged player vocabulary has no official entity to alias. Keep it
    # separate from the official name and nickname derivations above.
    if properties:
        for key, zh, en, *options in json.loads(read_community_expressions()):
            direction = options[0] if options else "both"
            if len(options) > 1 or direction not in ("both", "zh_to_en"):
                raise KnowledgeBuildError(f"invalid community expression direction for {key}")
            add_entity(EntitySpec(
                f"community:{key}", "community_expression", "community_expressions.json",
                key, zh, en, "community_curated", index_english=direction == "both",
            ))
    entity_list = sorted(entities.values(), key=lambda e: e.entity_id)
    return (
        entity_list,
        [a for a in guarded_aliases if a.entity_id in valid_ids],
        [c for c in contexts if c.entity_id in valid_ids],
        [r for r in relations if r.src_entity_id in valid_ids and r.dst_entity_id in valid_ids],
    )


def _archive_textmaps_available(root: Path) -> bool:
    """Whether the three archive/mining MultiText files are present."""
    return all(
        (root / "Textmaps" / lang / "multi_text" / "MultiText.json").is_file()
        for lang in _ARCHIVE_TEXTMAP_LANGUAGES
    )


def extract_archive_and_mining(
    data_dir: str | Path,
    *,
    check_cancelled: Callable[[], None] | None = None,
) -> ArchiveMiningBundle:
    """Extract archive dossiers and mine the aligned corpus for one KB build.

    The archive and mining passes need the three aligned MultiText files. A
    source without them (legacy layout, small fixture) keeps the build valid:
    the structured tables are written empty instead of failing. An archive
    with no cards skips mining too, so a partial fixture cannot produce
    half-populated structured tables.
    """
    root = Path(data_dir)
    if not _archive_textmaps_available(root):
        return ArchiveMiningBundle()
    observe_cancellation(check_cancelled)
    try:
        archive = extract_knowledge_archive(root)
    except FileNotFoundError as exc:
        raise KnowledgeBuildError(str(exc)) from exc
    observe_cancellation(check_cancelled)
    if not archive.cards:
        return ArchiveMiningBundle(archive=archive, status="skipped_no_cards")
    mining = mine_aligned_corpus(root, archive.cards, archive.cv_names)
    observe_cancellation(check_cancelled)
    return ArchiveMiningBundle(archive=archive, mining=mining, status="included")


def _archive_card_names(card: EntityCard) -> tuple[str, str] | None:
    """Return the card's bilingual display names, or ``None`` when incomplete."""
    zh_name = (card.names.get("zh-Hans") or card.names.get("zh-Hant") or "").strip()
    en_name = (card.names.get("en") or "").strip()
    if not zh_name or not en_name:
        return None
    return zh_name, en_name


def _resolve_archive_card_entity_id(
    card: EntityCard, entity_by_id: dict[str, EntitySpec]
) -> str:
    """Resolve a card onto an existing entity id, preferring the current one."""
    if card.card_id in entity_by_id:
        return card.card_id
    prefix, _, source_id = card.card_id.partition(":")
    mapped = f"{_ARCHIVE_ENTITY_PREFIX_MAP.get(prefix, prefix)}:{source_id}"
    return mapped if mapped in entity_by_id else card.card_id


def _archive_surface_script(
    surface: str,
    source_card_id: str,
    card_by_id: dict[str, EntityCard],
    cv_by_id: dict[str, dict[str, str]],
) -> str:
    """Name the native script a mined surface was written in.

    A surface that is a card's traditional-only spelling is ``Hant``; its
    simplified spelling is ``Hans``; a non-CJK surface, such as a CV's Latin
    name, is ``Latn``. A shared simplified/traditional spelling stays ``Hans``
    because the text is identical in both scripts.
    """
    if not CJK_RE.search(surface):
        return KB_SCRIPT_LATN
    card = card_by_id.get(source_card_id)
    if card is not None:
        if surface == card.names.get("zh-Hant") and surface != card.names.get("zh-Hans"):
            return KB_SCRIPT_HANT
        if surface == card.names.get("zh-Hans"):
            return KB_SCRIPT_HANS
    cv = cv_by_id.get(source_card_id)
    if cv is not None:
        if surface == cv.get("zh-Hant") and surface != cv.get("zh-Hans"):
            return KB_SCRIPT_HANT
        if surface == cv.get("zh-Hans"):
            return KB_SCRIPT_HANS
    return KB_SCRIPT_HANS if CJK_RE.search(surface) else KB_SCRIPT_LATN


def _archive_shared_surface(
    surface: str,
    source_card_id: str,
    card_by_id: dict[str, EntityCard],
    cv_by_id: dict[str, dict[str, str]],
) -> bool:
    """Whether a CJK surface is the same simplified and traditional spelling."""
    card = card_by_id.get(source_card_id)
    if card is not None:
        hans = card.names.get("zh-Hans", "")
        hant = card.names.get("zh-Hant", "")
        return bool(hans) and hans == hant == surface
    cv = cv_by_id.get(source_card_id)
    if cv is not None:
        hans = cv.get("zh-Hans", "")
        hant = cv.get("zh-Hant", "")
        return bool(hans) and hans == hant == surface
    return False


def _build_surface_prior_rows(
    archive: ArchiveExtractionResult | None,
    mining: MiningResult | None,
    archive_entity_by_card: dict[str, str],
) -> list[tuple[str, str, str, str, int, int, float]]:
    """Map mined prior rows onto the KB schema, keeping CV rows at ``prior=0``.

    A CJK surface whose simplified and traditional spellings are identical is
    written under both scripts, because a query may legitimately ask for
    either; a surface that only exists in simplified form stays ``Hans``.
    """
    if mining is None:
        return []
    card_by_id = {card.card_id: card for card in (archive.cards if archive else ())}
    cv_by_id = {row["card_id"]: row for row in (archive.cv_names if archive else ())}
    rows: dict[tuple[str, str, str, str], tuple[str, str, str, str, int, int, float]] = {}
    for row in mining.surface_prior_rows:
        surface = str(row["surface_zh"])
        source_card_id = str(row["source_card_id"])
        script = _archive_surface_script(surface, source_card_id, card_by_id, cv_by_id)
        scripts: tuple[str, ...] = (script,)
        if (
            script == KB_SCRIPT_HANS
            and CJK_RE.search(surface)
            and _archive_shared_surface(surface, source_card_id, card_by_id, cv_by_id)
        ):
            scripts = (KB_SCRIPT_HANS, KB_SCRIPT_HANT)
        for row_script in scripts:
            candidate = (
                surface,
                row_script,
                archive_entity_by_card.get(source_card_id, source_card_id),
                str(row["field_family"]),
                int(row["linked_count"]),
                int(row["total_count"]),
                float(row["prior"]),
            )
            key = (surface.casefold(), row_script, candidate[2], candidate[3])
            previous = rows.get(key)
            if previous is None or (candidate[5], candidate[4], candidate[6]) > (
                previous[5],
                previous[4],
                previous[6],
            ):
                rows[key] = candidate
    return [rows[key] for key in sorted(rows)]


def _build_sense_rows(
    mining: MiningResult | None,
) -> list[tuple[str, str, str, str, int, int, int, str]]:
    """Map mined sense rows, keeping every competing translation and role."""
    if mining is None:
        return []
    rows: dict[tuple[str, str, str, str], tuple[str, str, str, str, int, int, int, str]] = {}
    for row in mining.sense_rows:
        example_keys = row.get("example_keys") or []
        candidate = (
            str(row["surface_zh"]),
            str(row["en_norm"]),
            str(row["field_role"]),
            str(row["key_family"]),
            int(row["count"]),
            int(bool(row["is_multi_translation"])),
            int(bool(row["is_multi_role"])),
            str(example_keys[0]) if example_keys else "",
        )
        key = candidate[:4]
        previous = rows.get(key)
        if previous is None or candidate[4] > previous[4]:
            rows[key] = candidate
    return [rows[key] for key in sorted(rows)]


def _build_phrase_rows(
    mining: MiningResult | None,
) -> list[tuple[str, str, int, float, float]]:
    """Map verified compound phrase rows, keeping the best support per pair."""
    if mining is None:
        return []
    rows: dict[tuple[str, str], tuple[str, str, int, float, float]] = {}
    for row in mining.phrase_rows:
        candidate = (
            str(row["phrase_zh"]),
            str(row["phrase_en"]),
            int(row["count_both"]),
            float(row["dice"]),
            float(row["pmi"]),
        )
        key = candidate[:2]
        previous = rows.get(key)
        if previous is None or candidate[2] > previous[2]:
            rows[key] = candidate
    return [rows[key] for key in sorted(rows)]


def _dossier_row(card: EntityCard, entity_id: str) -> tuple[str, str, str, str, str, str, str, str, str, str, str]:
    """Project one archive card onto ``kb_dossiers`` columns."""
    pronoun = ""
    for rel in card.relations:
        if str(rel.get("type", "")) == "pronoun_from_sex":
            target = str(rel.get("target", ""))
            pronoun = target.split(":", 1)[1] if ":" in target else target
            break
    return (
        card.card_id,
        entity_id,
        card.entity_type,
        card.field_role,
        card.names.get("zh-Hans", ""),
        card.names.get("zh-Hant", ""),
        card.names.get("en", ""),
        pronoun,
        json.dumps(card.relations, ensure_ascii=False, separators=(",", ":")),
        render_compact_card(card),
        json.dumps(card.to_dict(), ensure_ascii=False, separators=(",", ":")),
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


def derive_cjk_leading_stem_ngrams(
    entities: Iterable[tuple[str, str, str]],
    *,
    existing_surfaces: Collection[str] = (),
) -> list[tuple[str, int, str, str, str]]:
    """Derive leading 2-char CJK stem rows ``(ngram, ngram_len, entity_id, surface, lang)``.

    Only entities in noun-like proper-name categories whose normalized CJK
    name is at least 3 characters produce a stem, and only when the leading
    2 characters are neither an ordinary Chinese word nor already present
    in ``existing_surfaces``.
    """
    blocked = frozenset(existing_surfaces)
    rows: list[tuple[str, int, str, str, str]] = []
    for entity_id, entity_type, zh in entities:
        if not entity_policy(entity_type).index_cjk_stem:
            continue
        zh_norm = normalize_text(zh)
        if len(zh_norm) < 3 or _CJK_ONLY_RE.fullmatch(zh_norm) is None:
            continue
        stem = zh_norm[:2]
        if is_ordinary_cjk_word(stem) or stem in blocked:
            continue
        rows.append((stem, 2, entity_id, stem, "zh"))
    return rows


@dataclass(frozen=True)
class _CompiledAtomicFact:
    category: str
    text: str
    anchors: tuple[tuple[str, str], ...]
    keywords: tuple[str, ...]
    priority: int
    source: str


def _strip_corner_brackets(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("【") and stripped.endswith("】") and len(stripped) > 2:
        return stripped[1:-1].strip()
    return stripped


def _compile_atomic_facts(
    root: Path,
    maps: RawTextMaps,
    *,
    entities: Sequence[EntitySpec] = (),
) -> tuple[list[EntitySpec], list[_CompiledAtomicFact]]:
    """Join official rows by id. Never infer a relationship from a noun in prose."""
    def pair(key: object) -> tuple[str, str]:
        zh, en, _, _ = _clean_pair(key, maps.zh.texts, maps.en.texts)
        return zh, en

    def label(names: tuple[str, str]) -> str:
        return f"{names[0]}({names[1]})"

    # Authoritative official term pairs (term:* entities) take priority over
    # heuristic regex alignment in roleskillfighttrick descriptions.
    term_zh_to_en: dict[str, list[str]] = defaultdict(list)
    term_en_to_zh: dict[str, set[str]] = defaultdict(set)
    for spec in entities:
        if spec.entity_type != "term" and not spec.entity_id.startswith("term:"):
            continue
        szh = _strip_corner_brackets(spec.zh)
        sen = _strip_corner_brackets(spec.en)
        if szh and sen:
            if sen not in term_zh_to_en[szh]:
                term_zh_to_en[szh].append(sen)
            term_en_to_zh[sen.casefold()].add(szh)

    def _compatible_with_official_term(cand_zh: str, cand_en: str) -> bool:
        expected_ens = term_zh_to_en.get(cand_zh)
        if expected_ens:
            cand_en_cf = cand_en.casefold()
            allowed_en = {
                form.casefold()
                for official_en in expected_ens
                for form in (official_en, *plural_forms(official_en))
            }
            if cand_en_cf not in allowed_en:
                return False
        expected_zhs = term_en_to_zh.get(cand_en.casefold())
        if expected_zhs and cand_zh not in expected_zhs:
            return False
        return True

    roles = {}
    facts: list[_CompiledAtomicFact] = []
    branches = dict(_iter_valid_rows(root / "skill/skillbranch.json", "Id"))
    for rid, role in _iter_valid_rows(root / "role/roleinfo.json", "Id"):
        name = pair(role.get("Name"))
        if (
            not all(name) or role.get("IsTrial") or role.get("RoleType", 1) != 1
            or not rid.isdecimal() or int(rid) >= 9000
        ):
            continue
        roles[rid] = name
        ids = [str(i) for i in role.get("SkillBranchIds") or ()]
        if len(ids) != 2 or len(set(ids)) != 2 or not all(i in branches for i in ids):
            continue
        modes = [pair(branches[i].get("Name")) for i in ids]
        modes = [(z.removeprefix("共鸣模态·"), e.removeprefix("Resonance Mode - ")) for z, e in modes]
        if all(all(m) for m in modes) and all(a != b for a, b in zip(*modes)):
            facts.append(_CompiledAtomicFact(
                "combat_branch", f"{label(name)}双模态互斥：" + " / ".join(map(label, modes)),
                (name,), ("共鸣模态", "Resonance Mode", *(s for m in modes for s in m)),
                10, "skillbranch:" + ",".join(ids),
            ))

    inputs = dict(_iter_valid_rows(root / "skillTree/skillinput.json", "Id"))
    for tid, trick in _iter_valid_rows(root / "skillTree/roleskillfighttrick.json", "Id"):
        role_name = roles.get(str(trick.get("RoleId")))
        if not role_name:
            continue
        terms: dict[tuple[str, str], str] = {}
        for sid in trick.get("SkillDesc") or ():
            key = inputs.get(str(sid), {}).get("Description")
            zh, en, raw_zh, raw_en = _clean_pair(key, maps.zh.texts, maps.en.texts)
            left_ordered = list(dict.fromkeys(re.findall(r"【([一-鿿]{2,10})】", zh)))
            # 1. Prefer exact official term:* entity pairings verified on both sides.
            matched_official = False
            for cand_zh in left_ordered:
                for official_en in term_zh_to_en.get(cand_zh, ()):
                    if re.search(rf"\b{re.escape(official_en)}\b", en, re.IGNORECASE):
                        term = (cand_zh, official_en)
                        if len(f"{label(role_name)}战斗机制：" + " / ".join(map(label, (*terms, term)))) <= 75:
                            terms[term] = str(sid)
                        matched_official = True
                        break
            if matched_official:
                continue
            # 2. Heuristic alignment only when no official term:* pair matched,
            #    cross-checked so regex capture can never contradict term:* entities.
            left = set(left_ordered)
            right = set(re.findall(r"\[([A-Z][A-Za-z' -]{1,32})\]", en))
            if not right and left:
                highlights = r"<color=Highlight>([^<>]+)</color>"
                marked = re.findall(highlights, raw_zh)
                translated = re.findall(highlights, raw_en)
                if len(marked) == len(translated) == 1 and marked[0].strip("【】") in left:
                    right = {translated[0].strip("[]")}
            if not right and "回复【" in zh:
                right = set(re.findall(r"\brecovers? ([A-Z][a-z]+(?: [A-Z][a-z]+)*)[.,]", en))
            if len(left) == len(right) == 1 and all(
                re.fullmatch(r"[A-Z][A-Za-z' -]{1,32}", word) for word in right
            ):
                term = left.pop(), right.pop()
                if _compatible_with_official_term(*term):
                    if len(f"{label(role_name)}战斗机制：" + " / ".join(map(label, (*terms, term)))) <= 75:
                        terms[term] = str(sid)
        if terms:
            facts.append(_CompiledAtomicFact(
                "combat_mechanic", f"{label(role_name)}战斗机制：" + " / ".join(map(label, terms)),
                (role_name,), tuple(s for term in terms for s in term), 9,
                f"roleskillfighttrick:{tid}/skillinput:" + ",".join(terms.values()),
            ))

    mentions: dict[tuple[str, str], EntitySpec] = {}
    for wid, word in _iter_valid_rows(root / "favor/favorword.json", "Id"):
        speaker = roles.get(str(word.get("RoleId")))
        zh, en = pair(word.get("Title"))
        z = re.fullmatch(r"关于([一-鿿]{2,8})(?:·其[一二三四五六七八九十]+)?", zh)
        e = re.fullmatch(r"About ([A-Z][a-z]+)(?: (?:- )?(?:I+|IV|V|[0-9]+))?", en)
        if not speaker or not z or not e or z[1] in {"自己", "父亲", "母亲", "师父", "漂泊者"}:
            continue
        target = z[1], e[1]
        if target == speaker:
            continue
        mentions.setdefault(target, EntitySpec(
            f"mentioned_npc:{wid}", "mentioned_npc", "BinData/favor/favorword.json", wid, *target
        ))
        cz, ce = pair(word.get("Content"))
        source = f"favorword:{wid}"
        for title, english in (("教授", "Professor"), ("校长", "President"),
                               ("女士", "Miss"), ("小姐", "Miss"), ("小姐", "Lady"), ("先生", "Mr.")):
            address = f"{english} {target[1]}"
            if target[0] + title not in cz or not re.search(rf"\b{re.escape(address)}\b", ce):
                continue
            if title in ("教授", "校长"):
                hint = f"{label(target)}职称:{title}({english})"
                anchors: tuple[tuple[str, str], ...] = (target,)
            else:
                hint = f"{label(speaker)}称{label(target)}为「{target[0]}{title}」({address})"
                anchors = (target, speaker)
            facts.append(_CompiledAtomicFact(
                # A generic honorific cannot identify which speaker used it.
                "favor_address", hint, anchors, (title, english) if len(anchors) == 1 else (),
                9 if len(anchors) == 1 else 8, source,
            ))
        if re.search("叫[她他]警探", cz) and re.search(r'call (?:her|him) ["“]?Detective\b', ce):
            facts.append(_CompiledAtomicFact(
                "favor_address", f"{label(speaker)}称{label(target)}为「警探」(Detective)",
                (target, speaker), ("警探", "Detective"), 10, source,
            ))
        if cz.startswith("祂") and re.match(
            rf"{target[1]}\b.*?\bitself\b", ce.split(".")[0], re.I
        ):
            facts.append(_CompiledAtomicFact(
                "favor_address", f"{label(target)}在{speaker[0]}语音中代词为「祂」(it)",
                (target, speaker), ("祂",), 11, source,
            ))
    return list(mentions.values()), [fact for fact in facts if len(fact.text) <= 75]


def create_knowledge_database(
    db_path: str | Path,
    *,
    entities: Iterable[EntitySpec],
    mentions: Sequence[EntitySpec] = (),
    atomic_facts: Sequence[_CompiledAtomicFact] = (),
    aliases: Iterable[AliasSpec],
    contexts: Iterable[ContextSpec],
    relations: Iterable[RelationSpec],
    terms_db_revision: str,
    source_provenance: SourceProvenance,
    skipped_curated_aliases: int = 0,
    terms_db_path: str | Path | None = None,
    include_parallel_corpus: bool = False,
    parallel_texts: Sequence[ParallelText] = (),
    parallel_sources: Sequence[str] = (),
    flow_path: Path | None = None,
    archive: ArchiveExtractionResult | None = None,
    mining: MiningResult | None = None,
    check_cancelled: Callable[[], None] | None = None,
) -> KnowledgeBuildStats:
    """Create a deterministic ``knowledge.db`` atomically from extracted specs.

    Builds into a sibling temporary file, verifies foreign keys and SQLite
    integrity, and replaces ``db_path`` only after the new artifact succeeds.
    Any failure preserves an existing database at ``db_path`` untouched.

    ``include_parallel_corpus`` is the explicit opt-in for the official
    parallel corpus and its dialogue occurrences. It is off by default because
    translation does not read it; ``POST /v1/knowledge/inspect`` does,
    whenever the built artifact carries it. ``parallel_texts`` (see
    :func:`wuwaterm.corpus_builder.extract_parallel_texts`) and
    ``parallel_sources`` name the rows and the files they were read from, and
    ``flow_path`` supplies the ShowTalk records; all three require the opt-in.

    ``archive`` and ``mining`` are the optional structured knowledge inputs
    from :func:`wuwaterm.knowledge_archive.extract_knowledge_archive` and
    :func:`wuwaterm.knowledge_mining.mine_aligned_corpus`. When absent, the
    structured tables are created empty, which keeps small fixtures and
    corpus-free sources valid.
    """
    if not terms_db_revision or not terms_db_revision.strip():
        raise KnowledgeBuildError("terms_db_revision is required")
    if not include_parallel_corpus and (
        parallel_texts or parallel_sources or flow_path is not None
    ):
        raise KnowledgeBuildError(
            "parallel corpus inputs require include_parallel_corpus=True"
        )
    if include_parallel_corpus and parallel_texts and not parallel_sources:
        raise KnowledgeBuildError("parallel_texts require parallel_sources")
    observe_cancellation(check_cancelled)

    entity_by_id: dict[str, EntitySpec] = {}
    for spec in sorted(entities, key=lambda item: item.entity_id):
        entity_by_id.setdefault(spec.entity_id, spec)

    # Exploration tools are a late supplement over already-determined
    # evidence. Original entities, their valid aliases, and the stems
    # derived from them are fixed first; a tool pair is admitted afterwards
    # only into surfaces none of those occupy, only from the real Arikatsu
    # source, and only when an actual terms.db was supplied (a revision-only
    # build has no dictionary surfaces to defer to, so it adds no tools).
    # The archive merge below already respects this split, and the tool
    # admission later reuses resolved_terms_surfaces: no second terms read.
    original_entity_by_id = {
        entity_id: spec
        for entity_id, spec in entity_by_id.items()
        if not entity_policy(spec.entity_type).late_supplement
    }
    if not original_entity_by_id:
        raise KnowledgeBuildError("no knowledge entities were extracted")
    tool_specs = [
        spec for spec in entity_by_id.values() if entity_policy(spec.entity_type).late_supplement
    ]

    # Merge the structured archive cards into the existing entity set. Existing
    # entities always win: a card that resolves onto one (``term:850001`` or a
    # role card onto its playable ``resonator``) only enriches it through its
    # dossier and zh-Hant alias. A card whose official name is already owned by
    # one entity is attached to that owner instead of creating a second entity
    # with the same name (dozens of loading tips share one title); its dossier
    # stays addressable by its own card id. CV cards stay out entirely: they are
    # negative shields, never entities.
    archive_cards: tuple[EntityCard, ...] = tuple(
        sorted(
            (
                card
                for card in (archive.cards if archive is not None else ())
                if entity_policy(card.entity_type).index_mode != "shield"
            ),
            key=lambda card: card.card_id,
        )
    )
    canonical_owners: dict[str, set[str]] = {}
    for spec in original_entity_by_id.values():
        for canonical in (spec.zh, spec.en):
            if norm := normalize_text(canonical):
                canonical_owners.setdefault(norm, set()).add(spec.entity_id)
    archive_entity_by_card: dict[str, str] = {}
    archive_dossier_entity_by_card: dict[str, str] = {}
    for card in archive_cards:
        # Plot titles are inspectable story metadata, not translation terms.
        if entity_policy(card.entity_type).index_mode == "archive":
            continue
        target = _resolve_archive_card_entity_id(card, entity_by_id)
        if target in entity_by_id:
            archive_entity_by_card[card.card_id] = target
            archive_dossier_entity_by_card[card.card_id] = target
            continue
        names = _archive_card_names(card)
        if names is None:
            continue
        zh_name, en_name = names
        zh_norm = normalize_text(zh_name)
        en_norm = normalize_text(en_name)
        owners = canonical_owners.get(zh_norm) or canonical_owners.get(en_norm) or set()
        if owners:
            if len(owners) == 1:
                archive_entity_by_card[card.card_id] = next(iter(owners))
            continue
        entity_by_id[target] = EntitySpec(
            entity_id=target,
            entity_type=card.entity_type,
            source_file=card.source_table,
            source_id=str(card.source_id),
            zh=zh_name,
            en=en_name,
            trust_tier="official_authoritative",
        )
        original_entity_by_id[target] = entity_by_id[target]
        for norm in (zh_norm, en_norm):
            if norm:
                canonical_owners.setdefault(norm, set()).add(target)
        archive_entity_by_card[card.card_id] = target
        archive_dossier_entity_by_card[card.card_id] = target

    if not entity_by_id:
        raise KnowledgeBuildError("no knowledge entities were extracted")

    if terms_db_path is not None:
        resolved_terms_surfaces, resolved_terms_bilingual_surfaces = (
            read_terms_db_surfaces_bilingual(terms_db_path)
        )
    else:
        resolved_terms_surfaces = frozenset()
        resolved_terms_bilingual_surfaces = frozenset()

    alias_specs = list(aliases)
    if archive is not None:
        for card in archive_cards:
            alias_target = archive_entity_by_card.get(card.card_id)
            hant_surface = (card.names.get("zh-Hant") or "").strip()
            hans_surface = (card.names.get("zh-Hans") or "").strip()
            if (
                alias_target is None
                or alias_target not in entity_by_id
                or not hant_surface
                or hant_surface == hans_surface
            ):
                continue
            target_spec = entity_by_id[alias_target]
            hant_norm = normalize_text(hant_surface)
            if not hant_norm or hant_norm in {
                normalize_text(target_spec.zh),
                normalize_text(target_spec.en),
            }:
                continue
            alias_specs.append(
                AliasSpec(alias_target, hant_surface, "zh", "official_zh_hant")
            )
    existing_surfaces: set[str] = set(resolved_terms_surfaces)
    for spec in original_entity_by_id.values():
        if not entity_policy(spec.entity_type).blocks_stem:
            continue
        if norm := normalize_text(spec.zh):
            existing_surfaces.add(norm)
        if norm := normalize_text(spec.en):
            existing_surfaces.add(norm)
    for alias in alias_specs:
        if alias.entity_id in original_entity_by_id and (
            norm := normalize_text(alias.alias_surface)
        ):
            existing_surfaces.add(norm)
    stem_rows = derive_cjk_leading_stem_ngrams(
        (
            (spec.entity_id, spec.entity_type, spec.zh)
            for spec in original_entity_by_id.values()
        ),
        existing_surfaces=existing_surfaces,
    )
    occupied_surfaces = (
        existing_surfaces
        | resolved_terms_bilingual_surfaces
        | {row[0] for row in stem_rows}
    )
    admitted_tools: list[EntitySpec] = []
    if terms_db_path is not None and source_provenance.profile == "arikatsu":
        seen_tool_pairs: set[tuple[str, str]] = set()
        for spec in sorted(tool_specs, key=lambda item: item.entity_id):
            pair = (normalize_text(spec.zh), normalize_text(spec.en))
            if not pair[0] or not pair[1] or pair in seen_tool_pairs:
                continue
            seen_tool_pairs.add(pair)
            if pair[0] in occupied_surfaces or pair[1] in occupied_surfaces:
                continue
            admitted_tools.append(spec)
    entity_by_id = {
        **original_entity_by_id,
        **{spec.entity_id: spec for spec in admitted_tools},
    }

    for tool in admitted_tools:
        occupied_surfaces.update(map(normalize_text, (tool.zh, tool.en)))
    counts = Counter(normalize_text(s) for npc in mentions for s in (npc.zh, npc.en))
    for npc in mentions:
        if all(counts[key] == 1 and key not in occupied_surfaces
               for key in map(normalize_text, (npc.zh, npc.en))):
            entity_by_id[npc.entity_id] = npc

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
            initialize_knowledge_db(
                conn, include_parallel_corpus=include_parallel_corpus
            )
            conn.execute("PRAGMA foreign_keys = ON;")

            for fact in atomic_facts:
                keys = [[s.casefold() for s in pair] for pair in fact.anchors]
                keywords = sorted({s.casefold() for s in fact.keywords})
                fid = hashlib.sha256(fact.text.encode()).hexdigest()
                conn.execute(
                    "INSERT INTO kb_atomic_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(fact_id) DO NOTHING",
                    (fid, fact.category, fact.text, json.dumps(keys), json.dumps(keywords),
                     fact.priority, fact.source, *fact.anchors[0]),
                )
                conn.executemany(
                    "INSERT OR IGNORE INTO kb_atomic_anchors VALUES (?, ?)",
                    [(key, fid) for group in keys for key in group],
                )

            metadata = {
                "kb_schema_version": KB_SCHEMA_VERSION,
                "kb_builder_version": KB_BUILDER_VERSION,
                "kb_feature_fingerprint": compute_kb_feature_fingerprint(),
                "terms_db_revision": terms_db_revision.strip(),
                "source_profile": source_provenance.profile,
                "source_repo_url": source_provenance.repo_url,
                "source_commit": source_provenance.commit,
                "source_game_version": source_provenance.game_version,
                "source_resource_version": source_provenance.resource_version,
                "source_changelist": source_provenance.changelist,
            }
            if include_parallel_corpus:
                metadata.update(
                    {
                        KB_PARALLEL_CORPUS_METADATA_KEY: KB_PARALLEL_CORPUS_INCLUDED,
                        "parallel_sources": json.dumps(list(parallel_sources)),
                    }
                )
            else:
                metadata[KB_PARALLEL_CORPUS_METADATA_KEY] = KB_PARALLEL_CORPUS_ABSENT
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
                    # Exact-only community terms can keep English as a target
                    # without making it a source lookup key.
                    normalize_text(spec.en) if spec.index_english else "",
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
            observe_cancellation(check_cancelled)

            alias_rows: list[tuple[str, str, str, str, str, str, int]] = []
            seen_aliases: set[tuple[str, str, str, str]] = set()
            for a in sorted(alias_specs, key=lambda x: (x.entity_id, x.alias_surface, x.lang, x.alias_kind)):
                dedup_key = (a.entity_id, a.alias_surface, a.lang, a.alias_kind)
                if a.entity_id in entity_by_id and (norm := normalize_text(a.alias_surface)) and dedup_key not in seen_aliases:
                    seen_aliases.add(dedup_key)
                    alias_rows.append((a.entity_id, a.alias_surface, norm, a.lang, a.alias_kind, a.trust_tier, 0))
            conn.executemany(
                "INSERT INTO kb_aliases(entity_id, alias_surface, alias_norm, lang, alias_kind, trust_tier, lock_eligible) VALUES (?, ?, ?, ?, ?, ?, ?)",
                alias_rows,
            )

            context_rows: list[tuple[str, str, str, str, str, str]] = []
            seen_contexts: set[tuple[str, str, str]] = set()
            for c in sorted(contexts, key=lambda x: (x.entity_id, x.context_kind, x.text_key)):
                ctx_key = (c.entity_id, c.context_kind, c.text_key)
                if c.entity_id in entity_by_id and ctx_key not in seen_contexts:
                    seen_contexts.add(ctx_key)
                    context_rows.append((c.entity_id, c.context_kind, c.source_file, c.text_key, c.zh_text, c.en_text))
            conn.executemany(
                "INSERT INTO kb_contexts(entity_id, context_kind, source_file, text_key, zh_text, en_text) VALUES (?, ?, ?, ?, ?, ?)",
                context_rows,
            )

            relation_rows: list[tuple[str, str, str, str, str]] = []
            seen_relations: set[tuple[str, str, str, str]] = set()
            for r in sorted(relations, key=lambda x: (x.src_entity_id, x.relation_type, x.dst_entity_id, x.evidence_key)):
                rel_key = (r.src_entity_id, r.relation_type, r.dst_entity_id, r.evidence_key)
                if r.src_entity_id in entity_by_id and r.dst_entity_id in entity_by_id and rel_key not in seen_relations:
                    seen_relations.add(rel_key)
                    relation_rows.append((r.src_entity_id, r.relation_type, r.dst_entity_id, r.source_file, r.evidence_key))
            conn.executemany(
                "INSERT INTO kb_relations(src_entity_id, relation_type, dst_entity_id, source_file, evidence_key) VALUES (?, ?, ?, ?, ?)",
                relation_rows,
            )

            dossier_rows = [
                _dossier_row(
                    card,
                    archive_dossier_entity_by_card.get(card.card_id, card.card_id),
                )
                for card in archive_cards
            ]
            conn.executemany(
                """
                INSERT INTO kb_dossiers(
                  card_id, entity_id, entity_type, field_role, name_zh, name_hant,
                  name_en, pronoun, relations_json, summary, card_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                dossier_rows,
            )
            surface_prior_rows = _build_surface_prior_rows(
                archive, mining, archive_entity_by_card
            )
            conn.executemany(
                """
                INSERT INTO kb_surface_prior(
                  surface, script, entity_id, field_family, linked_count,
                  total_count, prior
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                surface_prior_rows,
            )
            sense_rows = _build_sense_rows(mining)
            conn.executemany(
                """
                INSERT INTO kb_senses(
                  surface_zh, en_norm, field_role, key_family, occurrence_count,
                  is_multi_translation, is_multi_role, example_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                sense_rows,
            )
            phrase_rows = _build_phrase_rows(mining)
            conn.executemany(
                """
                INSERT INTO kb_phrases(phrase_zh, phrase_en, support, dice, pmi)
                VALUES (?, ?, ?, ?, ?)
                """,
                phrase_rows,
            )
            observe_cancellation(check_cancelled)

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
                # Tools and combat vocabulary reuse only the canonical exact index (kb_entities
                # zh_norm/en_norm): no short-ngram or FTS rows, so they get
                # no partial recall and cannot crowd bounded probe budgets.
                if entity_policy(spec.entity_type).index_mode != "full":
                    continue
                index_surface(spec, spec.zh, _detect_lang(spec.zh))
                index_surface(spec, spec.en, _detect_lang(spec.en))
            for entity_id, alias_surface, _norm, lang, alias_kind, trust_tier, _lock in alias_rows:
                # Never index community_curated or domain-gated (*_ctx) aliases into
                # kb_short_ngrams / kb_fts_trigram because those index tables do not
                # carry alias_kind or trust_tier metadata; exact alias lookup in
                # kb_aliases preserves both constraints.
                if entity_policy(entity_by_id[entity_id].entity_type).index_mode != "full":
                    continue
                if trust_tier == "community_curated" or alias_kind.endswith("_ctx"):
                    continue
                index_surface(entity_by_id[entity_id], alias_surface, lang)

            # Stems were derived above from original evidence only, before
            # any tool surface could occupy or block them.
            for ngram, ngram_len, entity_id, surface, lang in stem_rows:
                skey = (ngram, entity_id, surface)
                if skey not in seen_short:
                    seen_short.add(skey)
                    short_rows.append((ngram, ngram_len, entity_id, surface, lang))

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
            observe_cancellation(check_cancelled)

            parallel_row_count = 0
            occurrence_count = 0
            if include_parallel_corpus:
                try:
                    parallel_row_count = write_parallel_corpus(
                        conn, parallel_texts, check_cancelled=check_cancelled
                    )
                    states: list[dict[str, Any]] = []
                    revision_inputs = list(parallel_sources)
                    if flow_path is not None:
                        raw_flow = flow_path.read_bytes()
                        revision_inputs.append(hashlib.sha256(raw_flow).hexdigest())
                        states = json.loads(raw_flow)
                        del raw_flow
                        if not isinstance(states, list):
                            raise KnowledgeBuildError(f"expected JSON array in {flow_path}")

                    conn.execute(
                        "INSERT INTO kb_metadata(key, value) VALUES ('parallel_revision', ?)",
                        (compute_parallel_revision(parallel_texts, revision_inputs),),
                    )
                    occurrence_count = write_dialogue_corpus(
                        conn, states, check_cancelled=check_cancelled
                    )
                    del states
                except (sqlite3.DatabaseError, json.JSONDecodeError) as exc:
                    raise KnowledgeBuildError(
                        f"parallel corpus build failed: {exc}"
                    ) from exc

            fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_violations:
                raise KnowledgeBuildError(
                    f"foreign key check failed with {len(fk_violations)} violation(s)"
                )
            integrity = [str(row[0]) for row in conn.execute("PRAGMA integrity_check")]
            if integrity != ["ok"]:
                raise KnowledgeBuildError(f"integrity check failed: {integrity!r}")

            conn.commit()
            observe_cancellation(check_cancelled)
            conn.execute("VACUUM")
            observe_cancellation(check_cancelled)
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
                dialogue_occurrences=occurrence_count,
                parallel_rows=parallel_row_count,
                parallel_source_files=len(parallel_sources),
                archive_cards=len(archive_cards),
                zh_hant_aliases=sum(
                    1 for row in alias_rows if row[4] == "official_zh_hant"
                ),
                dossiers=len(dossier_rows),
                surface_prior_rows=len(surface_prior_rows),
                sense_rows=len(sense_rows),
                phrase_rows=len(phrase_rows),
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


def _open_terms_db_read_only(terms_db_path: str | Path) -> sqlite3.Connection:
    """Open ``terms.db`` strictly read-only with ``query_only`` enabled."""
    path = Path(terms_db_path)
    if not path.is_file():
        raise KnowledgeBuildError(f"terms database does not exist: {path}")
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro",
            uri=True,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        return conn
    except sqlite3.Error as exc:
        if conn is not None:
            conn.close()
        raise KnowledgeBuildError(f"cannot open terms database: {exc}") from exc


def read_terms_db_surfaces_bilingual(
    terms_db_path: str | Path,
) -> tuple[frozenset[str], frozenset[str]]:
    """Read terms surfaces in one read-only pass.

    Returns ``(zh_surfaces, bilingual_surfaces)``: the normalized Chinese
    set the stem derivation has always used, and the union with the
    normalized English set that exploration-tool admission defers to.
    """
    path = Path(terms_db_path)
    conn = _open_terms_db_read_only(path)
    try:
        with closing(conn):
            zh_surfaces: set[str] = set()
            bilingual_surfaces: set[str] = set()
            for row in conn.execute("SELECT zh, zh_norm, en, en_norm FROM terms"):
                for raw in (row["zh"], row["zh_norm"]):
                    if raw and (norm := normalize_text(str(raw))):
                        zh_surfaces.add(norm)
                        bilingual_surfaces.add(norm)
                for raw in (row["en"], row["en_norm"]):
                    if raw and (norm := normalize_text(str(raw))):
                        bilingual_surfaces.add(norm)
            return frozenset(zh_surfaces), frozenset(bilingual_surfaces)
    except sqlite3.Error as exc:
        raise KnowledgeBuildError(
            f"failed reading surfaces from {path}: {exc}"
        ) from exc


def read_terms_db_source_commit(terms_db_path: str | Path) -> str:
    """Read ``metadata.source_commit`` strictly read-only from ``terms.db``."""
    path = Path(terms_db_path)
    conn = _open_terms_db_read_only(path)
    try:
        with closing(conn):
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
    source_commit: str | None = None,
    include_parallel_corpus: bool = False,
    check_cancelled: Callable[[], None] | None = None,
) -> KnowledgeBuildStats:
    """Build ``knowledge.db`` atomically from a WutheringData directory.

    ``include_parallel_corpus`` opts into the official bilingual TextMap
    corpus and ShowTalk occurrences; the default build skips reading the full
    MultiText pairs for it and writing the large ``parallel_*`` tables.
    """
    observe_cancellation(check_cancelled)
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

    inspect_kwargs: dict[str, Any] = (
        {"source_commit": source_commit} if source_commit is not None else {}
    )
    provenance = (
        source_provenance
        if source_provenance is not None
        else inspect_data_source(
            root, _profile_for_data_dir(root, profile_name).name, **inspect_kwargs
        )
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
    _require_bin_root(root)
    textmaps = _load_raw_textmaps(root)
    entities, aliases, contexts, relations = extract_knowledge_records(
        root,
        stats_out=extract_stats,
        textmaps=textmaps,
        check_cancelled=check_cancelled,
    )
    parallel_texts: list[ParallelText] = []
    redirects_in_corpus = 0
    redirects_excluded = 0
    sources: tuple[str, ...] = ()
    flow_path: Path | None = None
    if include_parallel_corpus:
        parallel_texts = extract_parallel_texts(textmaps.zh, textmaps.en)
        redirected = textmaps.zh.redirected | textmaps.en.redirected
        redirects_in_corpus = sum(
            1 for row in parallel_texts if row.text_key in redirected
        )
        redirects_excluded = len(redirected) - redirects_in_corpus
        observe_cancellation(check_cancelled)
        flow = root / FLOW_STATE_SOURCE
        flow_path = flow if flow.is_file() else None
        sources = textmaps.sources + ((FLOW_STATE_SOURCE,) if flow_path else ())
    # Release the two large in-memory TextMaps before the archive and mining
    # passes, which stream the same files from disk themselves.
    mentions, atomic_facts = _compile_atomic_facts(
        root / "BinData", textmaps, entities=entities
    )
    del textmaps
    archive_mining = extract_archive_and_mining(root, check_cancelled=check_cancelled)
    produced = {spec.entity_type for spec in entities} | {spec.entity_type for spec in mentions}
    if archive_mining.archive:
        produced.update(card.entity_type for card in archive_mining.archive.cards)
    if unknown := produced - ENTITY_TYPE_POLICIES.keys():
        raise KnowledgeBuildError(f"missing entity type policies: {sorted(unknown)}")
    stats = create_knowledge_database(
        db_path,
        entities=entities,
        aliases=aliases,
        contexts=contexts,
        relations=relations,
        terms_db_revision=resolved_revision,
        source_provenance=provenance,
        skipped_curated_aliases=extract_stats.get("skipped_curated_aliases", 0),
        terms_db_path=terms_db_path,
        include_parallel_corpus=include_parallel_corpus,
        parallel_texts=parallel_texts,
        parallel_sources=sources,
        flow_path=flow_path,
        mentions=mentions,
        atomic_facts=atomic_facts,
        archive=archive_mining.archive,
        mining=archive_mining.mining,
        check_cancelled=check_cancelled,
    )
    return replace(stats, parallel_redirects_excluded=redirects_excluded)
