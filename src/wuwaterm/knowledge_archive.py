"""Offline extraction of structured official archive and encyclopedia cards.

Pure builder-layer module: not imported by translation runtime modules.
Reads WutheringData BinData tables and aligns ``zh-Hans`` / ``zh-Hant`` / ``en``
MultiText entries 1:1 by exact TextMap key (no script-conversion libraries).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from typing import Any

from .constants import INSPECT_MAX_SUMMARY_SCALARS, KNOWLEDGE_ARCHIVE_TABLE_PATHS, TEXTMAP_REDIRECT_DIRS
from .normalize import TAG_RE

ENTITY_CARD_SCHEMA_VERSION = "wuwaterm.entity_card.v1"
DEFAULT_LANGUAGES: tuple[str, ...] = ("zh-Hans", "zh-Hant", "en")

_SPACE_RE = re.compile(r"[ \t\f\v]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")
_TE_ANCHOR_RE = re.compile(
    r"""<te\b((?:[^"'>]|"[^"]*"|'[^']*')*)>(.*?)</te>""",
    re.IGNORECASE | re.DOTALL,
)
_WORD_PLACEHOLDER_RE = re.compile(r"\b(?:tba|tbd|todo)\b", re.IGNORECASE)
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
        "{keeporigin}",
    }
)
_DIRTY_SUBSTRINGS = (
    "dnt/",
    "prefabtextitem_empty",
    "请联系官方客服",
    "請聯絡官方客服",
    "請聯系官方客服",
    "請聯繫官方客服",
    "please contact customer service",
    "please contact our customer service",
    "test1-",
)
_MAX_SEMANTIC_CHARS = 1200
_MASK_ONLY_RE = re.compile(r"[\s*]+")
_SEX_PRONOUN_MAP: dict[str, tuple[str, str]] = {
    "女": ("she/her", "Female"),
    "female": ("she/her", "Female"),
    "男": ("he/him", "Male"),
    "male": ("he/him", "Male"),
}
_READ_CHUNK_BYTES = 262_144


class _TeHrefParser(HTMLParser):
    """Extract the first ``href`` attribute from a ``<te ...>`` start tag."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.href: str | None = None

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        if tag.casefold() == "te" and self.href is None:
            for name, value in attrs:
                if name.casefold() == "href" and value is not None:
                    self.href = value.strip()
                    break


def parse_te_href_attr(attrs_text: str) -> str | None:
    parser = _TeHrefParser()
    parser.feed(f"<te{attrs_text}>")
    parser.close()
    return parser.href


def extract_term_refs(raw_text: str) -> list[str]:
    """Return distinct ``<te href=TermId>`` targets in first-seen order."""
    if "<te" not in raw_text.casefold():
        return []
    seen: set[str] = set()
    ordered: list[str] = []
    for match in _TE_ANCHOR_RE.finditer(raw_text):
        href = parse_te_href_attr(match.group(1))
        if href and href.isdigit() and href not in seen:
            seen.add(href)
            ordered.append(href)
    return ordered


def clean_archive_text(value: str) -> str:
    """Clean markup while preserving paragraph breaks and inner anchor text."""
    if not value:
        return ""
    text = value.replace("\r\n", "\n").replace("\r", "\n").replace("\\n", "\n")
    text = _TE_ANCHOR_RE.sub(lambda m: m.group(2), text)
    text = TAG_RE.sub("", text)
    lines = [_SPACE_RE.sub(" ", line).strip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = _MULTI_NL_RE.sub("\n\n", text)
    return text.strip()


def is_dirty_text(value: str) -> bool:
    """Return True for empty or deterministic placeholder strings."""
    stripped = value.strip()
    if not stripped:
        return True
    folded = stripped.casefold()
    if folded in _DIRTY_EXACT_FOLDED:
        return True
    if any(token in folded for token in _DIRTY_SUBSTRINGS):
        return True
    if _WORD_PLACEHOLDER_RE.fullmatch(stripped):
        return True
    if "*" in stripped and _MASK_ONLY_RE.fullmatch(stripped) is not None:
        return True
    return False


def _truncate_text(value: str, limit: int = _MAX_SEMANTIC_CHARS) -> str:
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def _multitext_path(root: Path, lang: str) -> Path:
    return root / "Textmaps" / lang / "multi_text" / "MultiText.json"


def _skip_ws(buf: str, pos: int) -> int:
    n = len(buf)
    while pos < n and buf[pos] in " \t\r\n":
        pos += 1
    return pos


def _is_mask_only(value: str) -> bool:
    return "*" in value and _MASK_ONLY_RE.fullmatch(value) is not None


def _load_redirect_table(source_path: Path, redirect_index: int) -> dict[str, str]:
    table_dir = TEXTMAP_REDIRECT_DIRS.get(redirect_index)
    if table_dir is None:
        return {}
    redirect_path = source_path.parent.parent / table_dir / "MultiText.json"
    if not redirect_path.is_file():
        return {}
    resolved: dict[str, str] = {}
    for key, content in iter_multitext(redirect_path):
        if content and not _is_mask_only(content):
            resolved[key] = content
    return resolved


def iter_multitext(path: Path) -> Iterator[tuple[str, str]]:
    """Stream ``(id, content)`` pairs from a MultiText JSON file in O(1) RAM.

    Supports both the shipped array format (``[{"Id": ..., "Content": ...}]``)
    and a flat object map (``{"id": "content"}``), whether pretty-printed or
    compact. Lazily resolves nonzero ``RedirectDbIndex`` rows from sibling
    redirect tables in the same language and skips unresolved or mask-only
    (``*``) rows.
    """
    decoder = json.JSONDecoder()
    buf = ""
    pos = 0
    eof = False
    mode: str | None = None  # "array" | "object"
    redirect_tables: dict[int, dict[str, str]] = {}

    with path.open("r", encoding="utf-8") as fh:
        while True:
            if not eof and len(buf) - pos < 65_536:
                chunk = fh.read(_READ_CHUNK_BYTES)
                if chunk:
                    buf = buf[pos:] + chunk
                    pos = 0
                else:
                    eof = True

            pos = _skip_ws(buf, pos)
            if mode is None:
                if pos >= len(buf):
                    return
                opener = buf[pos]
                if opener == "[":
                    mode = "array"
                    pos += 1
                    continue
                if opener == "{":
                    mode = "object"
                    pos += 1
                    continue
                raise ValueError(f"Unsupported MultiText JSON root in {path}")

            while True:
                if not eof and len(buf) - pos < 65_536:
                    chunk = fh.read(_READ_CHUNK_BYTES)
                    if chunk:
                        buf = buf[pos:] + chunk
                        pos = 0
                    else:
                        eof = True

                pos = _skip_ws(buf, pos)
                if pos >= len(buf):
                    if eof:
                        return
                    break

                ch = buf[pos]
                if (mode == "array" and ch == "]") or (mode == "object" and ch == "}"):
                    return
                if ch == ",":
                    pos += 1
                    continue

                entry_start = pos
                try:
                    if mode == "array":
                        item, next_pos = decoder.raw_decode(buf, pos)
                        pos = next_pos
                        if isinstance(item, dict):
                            key = item.get("Id")
                            content = item.get("Content", "")
                            redirect = item.get("RedirectDbIndex", 0)
                            if not (isinstance(key, str) and isinstance(content, str)):
                                continue
                            if redirect not in (None, 0):
                                if (
                                    isinstance(redirect, bool)
                                    or not isinstance(redirect, int)
                                    or redirect not in TEXTMAP_REDIRECT_DIRS
                                ):
                                    continue
                                table = redirect_tables.get(redirect)
                                if table is None:
                                    table = _load_redirect_table(path, redirect)
                                    redirect_tables[redirect] = table
                                resolved = table.get(key)
                                if resolved is None or _is_mask_only(resolved):
                                    continue
                                yield key, resolved
                            elif _is_mask_only(content):
                                continue
                            else:
                                yield key, content
                    else:
                        key, next_pos = decoder.raw_decode(buf, pos)
                        after_key = _skip_ws(buf, next_pos)
                        if after_key >= len(buf):
                            if eof:
                                raise ValueError(f"Truncated JSON object in {path}")
                            raise json.JSONDecodeError("Need more input after key", buf, after_key)
                        if buf[after_key] != ":":
                            raise ValueError(f"Expected ':' after key in {path}")
                        val_start = _skip_ws(buf, after_key + 1)
                        if val_start >= len(buf):
                            if eof:
                                raise ValueError(f"Truncated JSON object in {path}")
                            raise json.JSONDecodeError("Need more input before value", buf, val_start)
                        val, next_pos = decoder.raw_decode(buf, val_start)
                        pos = next_pos
                        if isinstance(key, str) and isinstance(val, str) and not _is_mask_only(val):
                            yield key, val
                except json.JSONDecodeError:
                    if eof:
                        raise
                    chunk = fh.read(_READ_CHUNK_BYTES)
                    if chunk:
                        buf = buf[entry_start:] + chunk
                        pos = 0
                    else:
                        eof = True


def iter_aligned_multitext(
    wutheringdata_root: Path,
    languages: Sequence[str] = DEFAULT_LANGUAGES,
) -> Iterator[tuple[str, dict[str, str]]]:
    """Stream 1:1 key-aligned MultiText entries across ``languages``.

    When all files share identical key ordering (the case for shipped
    WutheringData MultiText), the pending buffer stays empty (O(1) memory).
    If keys diverge in order, entries wait only until paired or EOF.
    """
    iters = {lang: iter_multitext(_multitext_path(wutheringdata_root, lang)) for lang in languages}
    exhausted: set[str] = set()
    pending: dict[str, dict[str, str]] = {}
    lang_count = len(languages)

    while len(exhausted) < lang_count:
        progressed = False
        for lang in languages:
            if lang in exhausted:
                continue
            try:
                key, content = next(iters[lang])
            except StopIteration:
                exhausted.add(lang)
                continue
            progressed = True
            bucket = pending.get(key)
            if bucket is None:
                bucket = {lang: content}
                pending[key] = bucket
            else:
                bucket[lang] = content
            if len(bucket) == lang_count:
                del pending[key]
                yield key, bucket
        if not progressed:
            break

    for key in sorted(pending):
        yield key, pending[key]


@dataclass(slots=True)
class EntityCard:
    """Three-layer structured official entity knowledge card."""

    card_id: str
    entity_type: str
    field_role: str
    source_table: str
    source_id: int | str
    names: dict[str, str]
    aliases: list[dict[str, str]] = field(default_factory=list)
    semantics: list[dict[str, str]] = field(default_factory=list)
    relations: list[dict[str, str]] = field(default_factory=list)
    textmap_keys: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": ENTITY_CARD_SCHEMA_VERSION,
            "card_id": self.card_id,
            "entity_type": self.entity_type,
            "field_role": self.field_role,
            "source_table": self.source_table,
            "source_id": self.source_id,
            "names": self.names,
            "aliases": self.aliases,
            "semantics": self.semantics,
            "relations": self.relations,
            "textmap_keys": self.textmap_keys,
            "metadata": self.metadata,
        }


@dataclass(slots=True)
class ZhHantStats:
    """Exact 1:1 MultiText alignment and zh-Hans/zh-Hant divergence stats."""

    aligned_keys_all: int = 0
    zh_hant_present_keys: int = 0
    zh_hant_diff_keys: int = 0
    missing_zh_hant_keys: int = 0
    core_entities_total: int = 0
    core_entities_diff: int = 0
    by_entity_type: dict[str, dict[str, int | float]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "aligned_keys_all": self.aligned_keys_all,
            "zh_hant_present_keys": self.zh_hant_present_keys,
            "zh_hant_diff_keys": self.zh_hant_diff_keys,
            "zh_hant_diff_ratio_all": (
                round(self.zh_hant_diff_keys / self.zh_hant_present_keys, 6)
                if self.zh_hant_present_keys
                else 0.0
            ),
            "missing_zh_hant_keys": self.missing_zh_hant_keys,
            "core_entities_total": self.core_entities_total,
            "core_entities_diff": self.core_entities_diff,
            "core_entities_diff_ratio": (
                round(self.core_entities_diff / self.core_entities_total, 6)
                if self.core_entities_total
                else 0.0
            ),
            "by_entity_type": self.by_entity_type,
        }


@dataclass(slots=True)
class ArchiveExtractionResult:
    """Output bundle from ``extract_knowledge_archive``."""

    cards: list[EntityCard]
    cv_names: list[dict[str, str]]
    zh_hant_aliases: list[dict[str, str]]
    zh_hant_stats: ZhHantStats
    table_counts: dict[str, int]
    source_meta: dict[str, str]


def _load_json_rows(path: Path) -> list[dict[str, Any]] | None:
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if isinstance(data, dict):
        return [row for row in data.values() if isinstance(row, dict)]
    return []


def _read_source_meta(root: Path) -> dict[str, str]:
    readme = root / "README.md"
    if not readme.is_file():
        return {}
    meta: dict[str, str] = {}
    for line in readme.read_text(encoding="utf-8").splitlines():
        if ":" not in line:
            continue
        cleaned = line.lstrip("> ").replace("</br>", "").strip()
        k, v = cleaned.split(":", 1)
        if k.strip() and v.strip():
            meta[k.strip()] = v.strip()
    return meta


def _collect_table_keys(
    rows: Iterable[Mapping[str, Any]],
    fields: Sequence[str],
    out: set[str],
) -> None:
    for row in rows:
        for fname in fields:
            val = row.get(fname)
            if isinstance(val, str) and val:
                out.add(val)


def _lookup_triple(
    texts: Mapping[str, Mapping[str, str]],
    key: str | None,
    *,
    clean: bool = True,
) -> tuple[dict[str, str], list[str]]:
    if not key:
        return {}, []
    raw_entry = texts.get(key)
    if not raw_entry:
        return {}, []
    term_refs = extract_term_refs(raw_entry.get("zh-Hans", ""))
    result: dict[str, str] = {}
    for lang in DEFAULT_LANGUAGES:
        raw_val = raw_entry.get(lang, "")
        val = clean_archive_text(raw_val) if clean else raw_val.strip()
        if not is_dirty_text(val):
            result[lang] = val
    return result, term_refs


def _add_semantic(
    card: EntityCard,
    field_role: str,
    source_key: str,
    triple: Mapping[str, str],
    *,
    max_chars: int | None = _MAX_SEMANTIC_CHARS,
) -> None:
    zh = triple.get("zh-Hans", "")
    en = triple.get("en", "")
    if not zh and not en:
        return
    entry: dict[str, str] = {
        "field_role": field_role,
        "source_key": source_key,
    }
    for lang in DEFAULT_LANGUAGES:
        val = triple.get(lang, "")
        if val:
            entry[lang] = val if max_chars is None else _truncate_text(val, max_chars)
    card.semantics.append(entry)


def _add_unique_relation(
    card: EntityCard,
    rel_type: str,
    target: str,
    *,
    label_zh: str = "",
    label_en: str = "",
) -> None:
    for existing in card.relations:
        if existing["type"] == rel_type and existing["target"] == target:
            return
    rel: dict[str, str] = {"type": rel_type, "target": target}
    if label_zh:
        rel["label_zh"] = label_zh
    if label_en:
        rel["label_en"] = label_en
    card.relations.append(rel)


def _add_unique_alias(
    card: EntityCard,
    lang: str,
    text: str,
    field_role: str,
) -> None:
    if not text:
        return
    for existing in card.aliases:
        if (
            existing["lang"] == lang
            and existing["text"] == text
            and existing["field_role"] == field_role
        ):
            return
    card.aliases.append({"lang": lang, "text": text, "field_role": field_role})


def _parse_plot_tidtips(row: Mapping[str, Any]) -> list[str]:
    raw_data = row.get("Data")
    entries: list[Any]
    if isinstance(raw_data, str) and raw_data.strip():
        try:
            parsed = json.loads(raw_data)
        except json.JSONDecodeError:
            return []
        entries = parsed if isinstance(parsed, list) else []
    elif isinstance(raw_data, list):
        entries = raw_data
    else:
        return []
    seen: set[str] = set()
    ordered: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        tid = entry.get("TidTip")
        if isinstance(tid, str) and tid and tid not in seen:
            seen.add(tid)
            ordered.append(tid)
    return ordered


def has_role_profile(row: Mapping[str, Any]) -> bool:
    """Combat actors reuse other roles' profile fields. Older exports lack RoleType."""
    return row.get("RoleType") in (None, 1)


def _build_needed_keys(tables: Mapping[str, list[dict[str, Any]]]) -> tuple[set[str], dict[int, list[str]]]:
    needed: set[str] = set()
    _collect_table_keys(
        tables.get("roleinfo", ()),
        ("Name", "NickName"),
        needed,
    )
    _collect_table_keys(
        tables.get("favorroleinfo", ()),
        (
            "Birthday",
            "Sex",
            "Country",
            "Influence",
            "Info",
            "TalentName",
            "TalentDoc",
            "TalentCertification",
            "CVNameCn",
            "CVNameJp",
            "CVNameKo",
            "CVNameEn",
        ),
        needed,
    )
    _collect_table_keys(tables["favorword"], ("Content",), needed)
    _collect_table_keys(tables["skillinput"], ("Description",), needed)
    _collect_table_keys(tables["skillbranch"], ("Name", "Desc"), needed)
    _collect_table_keys(tables["questtreenode"], ("Name", "Summary"), needed)
    _collect_table_keys(tables["questreviewnode"], ("Title", "Brief", "Desc"), needed)
    _collect_table_keys(tables.get("favorstory", ()), ("Title", "Content"), needed)
    _collect_table_keys(tables.get("favorgoods", ()), ("Title", "Content"), needed)
    _collect_table_keys(
        tables.get("roleskin", ()),
        ("Name", "TitleName", "SubDecName", "BgDescription"),
        needed,
    )
    _collect_table_keys(tables.get("loadingtipstext", ()), ("Title", "TipsText"), needed)
    _collect_table_keys(
        tables.get("geographyhandbook", ()),
        ("Name", "TypeDescrtption", "Descrtption"),
        needed,
    )
    _collect_table_keys(
        tables.get("monsterinfo", ()),
        ("Name", "DiscoveredDes"),
        needed,
    )
    _collect_table_keys(
        tables.get("phantomhandbook", ()),
        ("Name", "TypeDescrtption", "Intensity", "Place", "Descrtption1", "Descrtption2"),
        needed,
    )
    _collect_table_keys(
        tables.get("animalhandbook", ()),
        ("Name", "TypeDescrtption", "Place", "Descrtption"),
        needed,
    )
    _collect_table_keys(tables.get("itemhandbook", ()), ("Title",), needed)
    _collect_table_keys(
        tables.get("iteminfo", ()),
        ("Name", "BgDescription"),
        needed,
    )
    _collect_table_keys(tables.get("chiphandbook", ()), ("VoiceDescrtption",), needed)
    _collect_table_keys(tables.get("infodisplay", ()), ("Title", "Text"), needed)
    _collect_table_keys(
        tables.get("playertitle", ()),
        ("TitleName", "Description", "HonorDescription"),
        needed,
    )
    _collect_table_keys(tables.get("country", ()), ("Title", "Desc"), needed)
    _collect_table_keys(
        tables.get("skill", ()),
        ("SkillName", "SkillResume", "SkillDescribe"),
        needed,
    )
    for row in tables.get("termconfig", ()):
        tid = row.get("Id")
        if tid is not None:
            needed.add(f"Term{tid}_Title")
            needed.add(f"Term{tid}_Desc")

    plot_tidtips: dict[int, list[str]] = {}
    for row in tables.get("plothandbook", ()):
        qid = row.get("QuestId")
        if isinstance(qid, int):
            tips = _parse_plot_tidtips(row)
            plot_tidtips[qid] = tips
            needed.update(tips)

    return needed, plot_tidtips


def extract_knowledge_archive(
    wutheringdata_root: Path,
    *,
    max_semantic_chars: int = _MAX_SEMANTIC_CHARS,
) -> ArchiveExtractionResult:
    """Extract structured three-layer entity cards and 1:1 zh-Hant alignment.

    Reads only the needed TextMap keys into memory in a single streaming pass
    across ``zh-Hans``, ``zh-Hant``, and ``en``. Fails closed when any table
    in :data:`KNOWLEDGE_ARCHIVE_TABLE_PATHS` is absent so a build never drops
    character pronouns, CV negative shields, or archive cards silently.
    """
    root = Path(wutheringdata_root)
    tables: dict[str, list[dict[str, Any]]] = {}
    missing_tables: list[str] = []
    table_counts: dict[str, int] = {}

    for name, rel_path in KNOWLEDGE_ARCHIVE_TABLE_PATHS.items():
        rows = _load_json_rows(root / rel_path)
        if rows is None:
            missing_tables.append(rel_path)
        else:
            tables[name] = rows
            table_counts[name] = len(rows)

    if missing_tables:
        missing_list = ", ".join(missing_tables)
        raise FileNotFoundError(
            f"missing required knowledge archive source table(s): {missing_list}"
        )

    needed_keys, plot_tidtips = _build_needed_keys(tables)

    zh_hant_stats = ZhHantStats()
    texts: dict[str, dict[str, str]] = {}
    for key, entry in iter_aligned_multitext(root, DEFAULT_LANGUAGES):
        zh_hans = entry.get("zh-Hans", "")
        zh_hant = entry.get("zh-Hant", "")
        en = entry.get("en", "")
        if zh_hans and en:
            zh_hant_stats.aligned_keys_all += 1
            if zh_hant:
                zh_hant_stats.zh_hant_present_keys += 1
                if zh_hant != zh_hans:
                    zh_hant_stats.zh_hant_diff_keys += 1
            else:
                zh_hant_stats.missing_zh_hant_keys += 1
        if key in needed_keys:
            texts[key] = entry

    cards: list[EntityCard] = []
    role_cards: dict[int, EntityCard] = {}
    skill_group_to_roles: dict[int, list[int]] = {}
    term_titles: dict[str, tuple[str, str]] = {}
    country_by_zh: dict[str, str] = {}
    cv_seen: dict[tuple[str, str], dict[str, str]] = {}

    # 1. Glossary Terms (from Term/termconfig.json + Term{Id}_Title/Desc)
    for row in tables["termconfig"]:
        tid = row.get("Id")
        if tid is None:
            continue
        title_key = f"Term{tid}_Title"
        desc_key = f"Term{tid}_Desc"
        title_triple, _ = _lookup_triple(texts, title_key)
        desc_triple, desc_refs = _lookup_triple(texts, desc_key)
        fallback_zh = str(row.get("Term", "")).strip()
        if "zh-Hans" not in title_triple and fallback_zh and not is_dirty_text(fallback_zh):
            title_triple["zh-Hans"] = fallback_zh
        if not title_triple.get("zh-Hans"):
            continue
        card_id = f"term:{tid}"
        card = EntityCard(
            card_id=card_id,
            entity_type="term",
            field_role="glossary_term",
            source_table="BinData/Term/termconfig.json",
            source_id=tid,
            names=title_triple,
            textmap_keys={"name": title_key, "desc": desc_key},
        )
        _add_semantic(card, "glossary_desc", desc_key, desc_triple, max_chars=max_semantic_chars)
        for ref_id in desc_refs:
            _add_unique_relation(card, "references_term", f"term:{ref_id}")
        cards.append(card)
        term_titles[str(tid)] = (title_triple.get("zh-Hans", ""), title_triple.get("en", ""))

    # 2. Countries (skipping Id 0 placeholder)
    for row in tables["country"]:
        cid = row.get("Id")
        if cid in (None, 0):
            continue
        title_key = str(row.get("Title", ""))
        desc_key = str(row.get("Desc", ""))
        title_triple, _ = _lookup_triple(texts, title_key)
        desc_triple, _ = _lookup_triple(texts, desc_key)
        if not title_triple.get("zh-Hans") and not title_triple.get("en"):
            continue
        card_id = f"country:{cid}"
        card = EntityCard(
            card_id=card_id,
            entity_type="country",
            field_role="country",
            source_table="BinData/influence/country.json",
            source_id=cid,
            names=title_triple,
            textmap_keys={"name": title_key, "desc": desc_key},
            metadata={"influences": list(row.get("Influences", ()))},
        )
        _add_semantic(card, "country_desc", desc_key, desc_triple, max_chars=max_semantic_chars)
        cards.append(card)
        if title_triple.get("zh-Hans"):
            country_by_zh[title_triple["zh-Hans"]] = card_id

    # 3. Roles (base cards from RoleInfo)
    for row in tables["roleinfo"]:
        rid = row.get("Id")
        if not isinstance(rid, int):
            continue
        name_key = str(row.get("Name", ""))
        profile = has_role_profile(row)
        parent_id = row.get("ParentId", 0)
        name_triple, _ = _lookup_triple(texts, name_key)
        if not name_triple.get("zh-Hans") and not name_triple.get("en"):
            continue
        card = EntityCard(
            card_id=f"role:{rid}",
            entity_type="resonator",
            field_role="resonator",
            source_table="BinData/role/roleinfo.json",
            source_id=rid,
            names=name_triple,
            textmap_keys={"name": name_key},
            metadata={"role_type": row.get("RoleType")},
        )
        if profile:
            nick_key = str(row.get("NickName", ""))
            card.textmap_keys["nickname"] = nick_key
            card.metadata.update(
                quality_id=row.get("QualityId"),
                element_id=row.get("ElementId"),
                weapon_type=row.get("WeaponType"),
                skill_group_id=row.get("SkillId"),
                parent_id=parent_id,
                is_trial=bool(row.get("IsTrial", False)),
            )
            nick_triple, _ = _lookup_triple(texts, nick_key)
            for lang, val in nick_triple.items():
                _add_unique_alias(card, lang, val, "role_nickname")
        else:
            card.metadata["parent_id"] = parent_id
        if isinstance(parent_id, int) and parent_id != 0:
            _add_unique_relation(card, "variant_of", f"role:{parent_id}")
        skill_group_id = row.get("SkillId")
        # Playable forms can share a group. A combat object can own its
        # own group, but a borrowed SkillId does not make it a co-owner.
        if (isinstance(skill_group_id, int) and skill_group_id > 0
                and (skill_group_id == rid or row.get("RoleType") == 1)):
            skill_group_to_roles.setdefault(skill_group_id, []).append(rid)
        role_cards[rid] = card
        cards.append(card)

    # 4. FavorRoleInfo (profile bio, country/faction, sex/pronoun, resonance ability, CVs)
    for row in tables["favorroleinfo"]:
        rid = row.get("RoleId")
        if not isinstance(rid, int):
            continue
        role_card = role_cards.get(rid)
        if role_card is None:
            role_card = EntityCard(
                card_id=f"role:{rid}",
                entity_type="resonator",
                field_role="resonator",
                source_table="BinData/favor/favorroleinfo.json",
                source_id=rid,
                names={},
            )
            role_cards[rid] = role_card
            cards.append(role_card)
        else:
            role_card.source_table = "BinData/role/roleinfo.json+BinData/favor/favorroleinfo.json"

        info_key = str(row.get("Info", ""))
        info_triple, info_refs = _lookup_triple(texts, info_key)
        _add_semantic(role_card, "role_bio", info_key, info_triple, max_chars=max_semantic_chars)
        for ref_id in info_refs:
            t_zh, t_en = term_titles.get(ref_id, ("", ""))
            _add_unique_relation(role_card, "references_term", f"term:{ref_id}", label_zh=t_zh, label_en=t_en)

        country_key = str(row.get("Country", ""))
        country_triple, _ = _lookup_triple(texts, country_key)
        if country_triple:
            _add_semantic(role_card, "country", country_key, country_triple, max_chars=200)
            c_zh = country_triple.get("zh-Hans", "")
            c_en = country_triple.get("en", "")
            target = country_by_zh.get(c_zh, f"country_name:{c_zh or c_en}")
            _add_unique_relation(role_card, "belongs_to_country", target, label_zh=c_zh, label_en=c_en)

        inf_key = str(row.get("Influence", ""))
        inf_triple, _ = _lookup_triple(texts, inf_key)
        if inf_triple:
            _add_semantic(role_card, "faction", inf_key, inf_triple, max_chars=200)
            i_zh = inf_triple.get("zh-Hans", "")
            i_en = inf_triple.get("en", "")
            _add_unique_relation(role_card, "belongs_to_faction", f"faction:{i_zh or i_en}", label_zh=i_zh, label_en=i_en)

        bday_key = str(row.get("Birthday", ""))
        bday_triple, _ = _lookup_triple(texts, bday_key)
        if bday_triple:
            _add_semantic(role_card, "birthday", bday_key, bday_triple, max_chars=100)

        sex_key = str(row.get("Sex", ""))
        sex_triple, _ = _lookup_triple(texts, sex_key)
        if sex_triple:
            _add_semantic(role_card, "sex", sex_key, sex_triple, max_chars=64)
            s_zh = sex_triple.get("zh-Hans", "")
            s_en = sex_triple.get("en", "")
            pronoun_info = _SEX_PRONOUN_MAP.get(s_zh.casefold()) or _SEX_PRONOUN_MAP.get(s_en.casefold())
            if pronoun_info is not None:
                pronoun, label_en = pronoun_info
                _add_unique_relation(
                    role_card,
                    "pronoun_from_sex",
                    f"pronoun:{pronoun}",
                    label_zh=s_zh,
                    label_en=label_en,
                )

        # Resonance ability (TalentName/Doc/Certification) as its own entity card
        talent_key = str(row.get("TalentName", ""))
        talent_triple, _ = _lookup_triple(texts, talent_key)
        doc_key = str(row.get("TalentDoc", ""))
        doc_triple, doc_refs = _lookup_triple(texts, doc_key)
        cert_key = str(row.get("TalentCertification", ""))
        cert_triple, cert_refs = _lookup_triple(texts, cert_key)
        if talent_triple.get("zh-Hans") or talent_triple.get("en"):
            talent_card = EntityCard(
                card_id=f"talent:{row.get('Id', rid)}",
                entity_type="resonance_ability",
                field_role="resonance_ability",
                source_table="BinData/favor/favorroleinfo.json",
                source_id=row.get("Id", rid),
                names=talent_triple,
                textmap_keys={
                    "name": talent_key,
                    "doc": doc_key,
                    "certification": cert_key,
                },
                metadata={"role_id": rid},
            )
            _add_semantic(talent_card, "resonance_evaluation", doc_key, doc_triple, max_chars=max_semantic_chars)
            _add_semantic(talent_card, "overclocking_report", cert_key, cert_triple, max_chars=max_semantic_chars)
            for ref_id in (*doc_refs, *cert_refs):
                t_zh, t_en = term_titles.get(ref_id, ("", ""))
                _add_unique_relation(talent_card, "references_term", f"term:{ref_id}", label_zh=t_zh, label_en=t_en)
            _add_unique_relation(
                talent_card,
                "ability_of",
                role_card.card_id,
                label_zh=role_card.names.get("zh-Hans", ""),
                label_en=role_card.names.get("en", ""),
            )
            cards.append(talent_card)
            _add_unique_relation(
                role_card,
                "has_resonance_ability",
                talent_card.card_id,
                label_zh=talent_triple.get("zh-Hans", ""),
                label_en=talent_triple.get("en", ""),
            )

        # Voice actors (CVs) recorded explicitly as cv_name negative shields
        for field_name, cv_lang in (
            ("CVNameCn", "cn"),
            ("CVNameJp", "jp"),
            ("CVNameKo", "ko"),
            ("CVNameEn", "en"),
        ):
            cv_key = str(row.get(field_name, ""))
            cv_triple, _ = _lookup_triple(texts, cv_key)
            cv_zh = cv_triple.get("zh-Hans", "")
            cv_hant = cv_triple.get("zh-Hant", "")
            cv_en = cv_triple.get("en", "")
            primary_name = cv_zh or cv_en
            if not primary_name:
                continue
            cv_target = f"cv:{cv_lang}:{primary_name}"
            _add_unique_relation(
                role_card,
                "voiced_by",
                cv_target,
                label_zh=cv_zh,
                label_en=cv_en,
            )
            dedupe_key = (cv_lang, primary_name)
            if dedupe_key not in cv_seen:
                cv_seen[dedupe_key] = {
                    "card_id": cv_target,
                    "cv_lang": cv_lang,
                    "field_role": "cv_name",
                    "zh-Hans": cv_zh,
                    "zh-Hant": cv_hant,
                    "en": cv_en,
                    "source_key": cv_key,
                    "role_id": str(rid),
                }

    cv_names = list(cv_seen.values())
    for cv in cv_names:
        names_map = {
            lang: cv[lang]
            for lang in DEFAULT_LANGUAGES
            if cv.get(lang)
        }
        cards.append(
            EntityCard(
                card_id=cv["card_id"],
                entity_type="cv",
                field_role="cv_name",
                source_table="BinData/favor/favorroleinfo.json",
                source_id=cv["source_key"],
                names=names_map,
                textmap_keys={"name": cv["source_key"]},
                metadata={"cv_lang": cv["cv_lang"], "prior": 0.0},
            )
        )

    # Tricks reference inputs directly, even for roles without a skill group.
    inputs = {r["Id"]: r.get("Description", "") for r in tables["skillinput"]}
    for row in tables["roleskillfighttrick"]:
        owner = role_cards.get(row.get("RoleId", 0))
        if owner is None:
            continue
        for input_id in row.get("SkillDesc", ()):
            key = inputs.get(input_id, "")
            triple, _ = _lookup_triple(texts, key)
            _add_semantic(owner, "combat_trick", key, triple, max_chars=max_semantic_chars)

    branches = {r["Id"]: r for r in tables["skillbranch"]}
    for row in tables["roleinfo"]:
        owner = role_cards.get(row.get("Id", 0))
        if owner is None:
            continue
        for branch_id in row.get("SkillBranchIds", ()):
            branch = branches.get(branch_id, {})
            for field_name, field_role in (("Name", "combat_branch"), ("Desc", "combat_branch_desc")):
                key = branch.get(field_name, "")
                triple, _ = _lookup_triple(texts, key)
                _add_semantic(owner, field_role, key, triple, max_chars=max_semantic_chars)

    for row in tables["favorword"]:
        owner = role_cards.get(row.get("RoleId", 0))
        if owner is None:
            continue
        for raw in texts.get(row.get("Content", ""), {}).values():
            refs = extract_term_refs(raw)
            if not refs:
                continue
            line = clean_archive_text(raw)
            if is_dirty_text(line) or re.fullmatch(
                r"[（(](?:语气词|語氣詞|Effort sound)[）)]|[.…\s]+", line, re.I
            ):
                continue
            for ref_id in refs:
                t_zh, t_en = term_titles.get(ref_id, ("", ""))
                _add_unique_relation(owner, "mentions_term", f"term:{ref_id}", label_zh=t_zh, label_en=t_en)

    # 5. Combat Skills (linked to roles via SkillGroupId == RoleInfo.SkillId)
    for row in tables["skill"]:
        sid = row.get("Id")
        if not isinstance(sid, int):
            continue
        name_key = str(row.get("SkillName", ""))
        name_triple, _ = _lookup_triple(texts, name_key)
        if not name_triple.get("zh-Hans") and not name_triple.get("en"):
            continue
        resume_key = str(row.get("SkillResume", ""))
        desc_key = str(row.get("SkillDescribe", ""))
        resume_triple, resume_refs = _lookup_triple(texts, resume_key)
        desc_triple, desc_refs = _lookup_triple(texts, desc_key)
        skill_card = EntityCard(
            card_id=f"skill:{sid}",
            entity_type="combat_skill",
            field_role="combat_skill",
            source_table="BinData/skill/skill.json",
            source_id=sid,
            names=name_triple,
            textmap_keys={"name": name_key, "resume": resume_key, "desc": desc_key},
            metadata={
                "skill_group_id": row.get("SkillGroupId"),
                "skill_type": row.get("SkillType"),
            },
        )
        _add_semantic(skill_card, "skill_resume", resume_key, resume_triple, max_chars=max_semantic_chars)
        if not resume_triple:
            _add_semantic(skill_card, "skill_desc", desc_key, desc_triple, max_chars=max_semantic_chars)
        group_id = row.get("SkillGroupId")
        if isinstance(group_id, int):
            for owner_rid in skill_group_to_roles.get(group_id, ()):
                owner = role_cards.get(owner_rid)
                if owner is not None:
                    _add_unique_relation(
                        owner,
                        "has_combat_skill",
                        skill_card.card_id,
                        label_zh=name_triple.get("zh-Hans", ""),
                        label_en=name_triple.get("en", ""),
                    )
                    _add_unique_relation(
                        skill_card,
                        "skill_of",
                        owner.card_id,
                        label_zh=owner.names.get("zh-Hans", ""),
                        label_en=owner.names.get("en", ""),
                    )
        # Keep the owner in the bounded inspect result even when the
        # description mentions many terms.
        for ref_id in (*resume_refs, *desc_refs):
            t_zh, t_en = term_titles.get(ref_id, ("", ""))
            _add_unique_relation(skill_card, "references_term", f"term:{ref_id}", label_zh=t_zh, label_en=t_en)
        cards.append(skill_card)

    # 6. FavorStory & FavorGoods -> linked via has_lore_item on owning role
    for table_name, rel_path, entity_type, field_role, prefix in (
        ("favorstory", "BinData/favor/favorstory.json", "lore_story", "favor_story", "lore_story"),
        ("favorgoods", "BinData/favor/favorgoods.json", "lore_item", "favor_goods", "lore_item"),
    ):
        for row in tables[table_name]:
            item_id = row.get("Id")
            rid = row.get("RoleId")
            if item_id is None:
                continue
            title_key = str(row.get("Title", ""))
            content_key = str(row.get("Content", ""))
            title_triple, _ = _lookup_triple(texts, title_key)
            content_triple, content_refs = _lookup_triple(texts, content_key)
            if not title_triple and not content_triple:
                continue
            card = EntityCard(
                card_id=f"{prefix}:{item_id}",
                entity_type=entity_type,
                field_role=field_role,
                source_table=rel_path,
                source_id=item_id,
                names=title_triple,
                textmap_keys={"name": title_key, "content": content_key},
                metadata={"role_id": rid, "sort": row.get("Sort")},
            )
            _add_semantic(card, f"{field_role}_content", content_key, content_triple, max_chars=max_semantic_chars)
            for ref_id in content_refs:
                t_zh, t_en = term_titles.get(ref_id, ("", ""))
                _add_unique_relation(card, "references_term", f"term:{ref_id}", label_zh=t_zh, label_en=t_en)
            if isinstance(rid, int) and rid in role_cards:
                owner = role_cards[rid]
                _add_unique_relation(
                    owner,
                    "has_lore_item",
                    card.card_id,
                    label_zh=title_triple.get("zh-Hans", ""),
                    label_en=title_triple.get("en", ""),
                )
                _add_unique_relation(
                    card,
                    "lore_of",
                    owner.card_id,
                    label_zh=owner.names.get("zh-Hans", ""),
                    label_en=owner.names.get("en", ""),
                )
            cards.append(card)

    # 7. RoleSkin
    for row in tables["roleskin"]:
        skin_id = row.get("Id")
        rid = row.get("RoleId")
        if skin_id is None:
            continue
        title_key = str(row.get("TitleName", ""))
        name_key = str(row.get("Name", ""))
        sub_key = str(row.get("SubDecName", ""))
        bg_key = str(row.get("BgDescription", ""))
        title_triple, _ = _lookup_triple(texts, title_key)
        name_triple, _ = _lookup_triple(texts, name_key)
        sub_triple, _ = _lookup_triple(texts, sub_key)
        bg_triple, bg_refs = _lookup_triple(texts, bg_key)
        primary_names = title_triple if (title_triple.get("zh-Hans") or title_triple.get("en")) else name_triple
        if not primary_names and not bg_triple:
            continue
        card = EntityCard(
            card_id=f"skin:{skin_id}",
            entity_type="outfit",
            field_role="outfit",
            source_table="BinData/role/roleskin.json",
            source_id=skin_id,
            names=primary_names,
            textmap_keys={"name": title_key or name_key, "subtitle": sub_key, "bg": bg_key},
            metadata={"role_id": rid, "quality_id": row.get("QualityId")},
        )
        for lang, val in sub_triple.items():
            _add_unique_alias(card, lang, val, "outfit_subtitle")
        _add_semantic(card, "outfit_bg", bg_key, bg_triple, max_chars=max_semantic_chars)
        for ref_id in bg_refs:
            t_zh, t_en = term_titles.get(ref_id, ("", ""))
            _add_unique_relation(card, "references_term", f"term:{ref_id}", label_zh=t_zh, label_en=t_en)
        if isinstance(rid, int) and rid in role_cards:
            owner = role_cards[rid]
            _add_unique_relation(
                owner,
                "has_outfit",
                card.card_id,
                label_zh=primary_names.get("zh-Hans", ""),
                label_en=primary_names.get("en", ""),
            )
            _add_unique_relation(
                card,
                "outfit_of",
                owner.card_id,
                label_zh=owner.names.get("zh-Hans", ""),
                label_en=owner.names.get("en", ""),
            )
        cards.append(card)

    # 8. LoadingTipsText
    for row in tables["loadingtipstext"]:
        lid = row.get("Id")
        if lid is None:
            continue
        title_key = str(row.get("Title", ""))
        tip_key = str(row.get("TipsText", ""))
        title_triple, _ = _lookup_triple(texts, title_key)
        tip_triple, tip_refs = _lookup_triple(texts, tip_key)
        if not title_triple and not tip_triple:
            continue
        card = EntityCard(
            card_id=f"loading_tip:{lid}",
            entity_type="lore_tip",
            field_role="loading_tip",
            source_table="BinData/loadingtips/loadingtipstext.json",
            source_id=lid,
            names=title_triple,
            textmap_keys={"name": title_key, "tips": tip_key},
            metadata={"level_area_id": row.get("LevelAreaId")},
        )
        _add_semantic(card, "loading_tip_text", tip_key, tip_triple, max_chars=max_semantic_chars)
        for ref_id in tip_refs:
            t_zh, t_en = term_titles.get(ref_id, ("", ""))
            _add_unique_relation(card, "references_term", f"term:{ref_id}", label_zh=t_zh, label_en=t_en)
        cards.append(card)

    # 9. Handbook tables (geography, monster, echo/phantom, animal, item)
    for row in tables["geographyhandbook"]:
        gid = row.get("Id")
        if gid is None:
            continue
        name_key = str(row.get("Name", ""))
        type_key = str(row.get("TypeDescrtption", ""))
        desc_key = str(row.get("Descrtption", ""))
        name_triple, _ = _lookup_triple(texts, name_key)
        type_triple, _ = _lookup_triple(texts, type_key)
        desc_triple, _ = _lookup_triple(texts, desc_key)
        if not name_triple and not desc_triple:
            continue
        card = EntityCard(
            card_id=f"geography:{gid}",
            entity_type="geography",
            field_role="geography",
            source_table="BinData/handbook/geographyhandbook.json",
            source_id=gid,
            names=name_triple,
            textmap_keys={"name": name_key, "type": type_key, "desc": desc_key},
            metadata={"geography_tab_type": row.get("GeographyTabType"), "type_id": row.get("Type")},
        )
        _add_semantic(card, "geography_region", type_key, type_triple, max_chars=200)
        _add_semantic(card, "geography_desc", desc_key, desc_triple, max_chars=max_semantic_chars)
        cards.append(card)

    phantom_ids: set[int] = set()
    for row in tables["phantomhandbook"]:
        pid = row.get("Id")
        if isinstance(pid, int):
            phantom_ids.add(pid)
        if pid is None:
            continue
        name_key = str(row.get("Name", ""))
        type_key = str(row.get("TypeDescrtption", ""))
        intensity_key = str(row.get("Intensity", ""))
        place_key = str(row.get("Place", ""))
        desc1_key = str(row.get("Descrtption1", ""))
        desc2_key = str(row.get("Descrtption2", ""))
        name_triple, _ = _lookup_triple(texts, name_key)
        type_triple, _ = _lookup_triple(texts, type_key)
        intensity_triple, _ = _lookup_triple(texts, intensity_key)
        place_triple, _ = _lookup_triple(texts, place_key)
        desc1_triple, _ = _lookup_triple(texts, desc1_key)
        desc2_triple, _ = _lookup_triple(texts, desc2_key)
        if not name_triple:
            continue
        card = EntityCard(
            card_id=f"echo:{pid}",
            entity_type="echo",
            field_role="echo",
            source_table="BinData/handbook/phantomhandbook.json",
            source_id=pid,
            names=name_triple,
            textmap_keys={"name": name_key, "type": type_key, "place": place_key},
        )
        _add_semantic(card, "echo_class", type_key, type_triple, max_chars=200)
        _add_semantic(card, "echo_intensity", intensity_key, intensity_triple, max_chars=120)
        _add_semantic(card, "echo_place", place_key, place_triple, max_chars=200)
        _add_semantic(card, "echo_desc_1", desc1_key, desc1_triple, max_chars=max_semantic_chars)
        _add_semantic(card, "echo_desc_2", desc2_key, desc2_triple, max_chars=max_semantic_chars)
        cards.append(card)

    # Handbook text can belong to another monster. Read the same name and
    # description as the dictionary and KB, keeping the handbook's explicit links.
    handbook = {row["Id"]: row for row in tables["monsterhandbook"] if "Id" in row}
    for row in tables["monsterinfo"]:
        mid = row.get("Id")
        if mid is None:
            continue
        book = handbook.get(mid, {})
        name_key = str(row.get("Name", ""))
        desc_key = str(row.get("DiscoveredDes", ""))
        name_triple, _ = _lookup_triple(texts, name_key)
        desc_triple, _ = _lookup_triple(texts, desc_key)
        if not name_triple:
            continue
        card = EntityCard(
            card_id=f"monster:{mid}",
            entity_type="monster",
            field_role="monster",
            source_table=KNOWLEDGE_ARCHIVE_TABLE_PATHS["monsterinfo"],
            source_id=mid,
            names=name_triple,
            textmap_keys={"name": name_key, "desc": desc_key},
            metadata={"monster_id": book.get("MonsterId"), "classification": book.get("Classification")},
        )
        _add_semantic(card, "monster_desc", desc_key, desc_triple, max_chars=max_semantic_chars)
        monster_fk = book.get("MonsterId")
        if isinstance(monster_fk, int) and monster_fk in phantom_ids:
            _add_unique_relation(card, "has_echo", f"echo:{monster_fk}")
        cards.append(card)

    for row in tables["animalhandbook"]:
        aid = row.get("Id")
        if aid is None:
            continue
        name_key = str(row.get("Name", ""))
        type_key = str(row.get("TypeDescrtption", ""))
        place_key = str(row.get("Place", ""))
        desc_key = str(row.get("Descrtption", ""))
        name_triple, _ = _lookup_triple(texts, name_key)
        type_triple, _ = _lookup_triple(texts, type_key)
        place_triple, _ = _lookup_triple(texts, place_key)
        desc_triple, _ = _lookup_triple(texts, desc_key)
        if not name_triple:
            continue
        card = EntityCard(
            card_id=f"animal:{aid}",
            entity_type="animal",
            field_role="animal",
            source_table="BinData/handbook/animalhandbook.json",
            source_id=aid,
            names=name_triple,
            textmap_keys={"name": name_key, "type": type_key, "place": place_key, "desc": desc_key},
        )
        _add_semantic(card, "animal_type", type_key, type_triple, max_chars=200)
        _add_semantic(card, "animal_place", place_key, place_triple, max_chars=200)
        _add_semantic(card, "animal_desc", desc_key, desc_triple, max_chars=max_semantic_chars)
        cards.append(card)

    item_info_by_id = {
        row["Id"]: row for row in tables["iteminfo"] if isinstance(row.get("Id"), int)
    }
    for row in tables["itemhandbook"]:
        iid = row.get("Id")
        if iid is None:
            continue
        title_key = str(row.get("Title", ""))
        title_triple, _ = _lookup_triple(texts, title_key)
        item_row = item_info_by_id.get(iid, {}) if isinstance(iid, int) else {}
        item_name_key = str(item_row.get("Name", ""))
        item_bg_key = str(item_row.get("BgDescription", ""))
        item_name_triple, _ = _lookup_triple(texts, item_name_key)
        item_bg_triple, _ = _lookup_triple(texts, item_bg_key)
        names = title_triple if title_triple else item_name_triple
        if not names:
            continue
        card = EntityCard(
            card_id=f"handbook_item:{iid}",
            entity_type="item",
            field_role="handbook_item",
            source_table="BinData/handbook/itemhandbook.json",
            source_id=iid,
            names=names,
            textmap_keys={"name": title_key or item_name_key, "bg": item_bg_key},
            metadata={"handbook_type": row.get("Type")},
        )
        if item_name_triple and item_name_triple != names:
            for lang, val in item_name_triple.items():
                _add_unique_alias(card, lang, val, "item_name")
        _add_semantic(card, "item_bg", item_bg_key, item_bg_triple, max_chars=max_semantic_chars)
        cards.append(card)

    # 10. InfoDisplay enriched with chiphandbook & nounhandbook
    chip_voice_by_id = {
        row["Id"]: str(row.get("VoiceDescrtption", ""))
        for row in tables["chiphandbook"]
        if isinstance(row.get("Id"), int)
    }
    noun_ids = {
        row["Id"] for row in tables["nounhandbook"] if isinstance(row.get("Id"), int)
    }
    for row in tables["infodisplay"]:
        iid = row.get("Id")
        if iid is None:
            continue
        title_key = str(row.get("Title", ""))
        text_key = str(row.get("Text", ""))
        title_triple, _ = _lookup_triple(texts, title_key)
        text_triple, text_refs = _lookup_triple(texts, text_key)
        if not title_triple and not text_triple:
            continue
        is_noun = isinstance(iid, int) and iid in noun_ids
        field_role = "handbook_noun" if is_noun else "info_display"
        entity_type = "lore_term" if is_noun else "lore_doc"
        card = EntityCard(
            card_id=f"infodisplay:{iid}",
            entity_type=entity_type,
            field_role=field_role,
            source_table="BinData/infodisplay/infodisplay.json",
            source_id=iid,
            names=title_triple,
            textmap_keys={"name": title_key, "text": text_key},
            metadata={"item_id": row.get("ItemId"), "type": row.get("Type"), "is_noun": is_noun},
        )
        _add_semantic(card, f"{field_role}_text", text_key, text_triple, max_chars=max_semantic_chars)
        if isinstance(iid, int) and iid in chip_voice_by_id:
            voice_key = chip_voice_by_id[iid]
            voice_triple, _ = _lookup_triple(texts, voice_key)
            _add_semantic(card, "chip_voice_desc", voice_key, voice_triple, max_chars=max_semantic_chars)
        for ref_id in text_refs:
            t_zh, t_en = term_titles.get(ref_id, ("", ""))
            _add_unique_relation(card, "references_term", f"term:{ref_id}", label_zh=t_zh, label_en=t_en)
        cards.append(card)

    # 11. PlayerTitle
    for row in tables["playertitle"]:
        tid = row.get("Id")
        if tid is None:
            continue
        name_key = str(row.get("TitleName", ""))
        desc_key = str(row.get("Description", ""))
        honor_key = str(row.get("HonorDescription", ""))
        name_triple, _ = _lookup_triple(texts, name_key)
        desc_triple, _ = _lookup_triple(texts, desc_key)
        honor_triple, _ = _lookup_triple(texts, honor_key)
        if not name_triple:
            continue
        card = EntityCard(
            card_id=f"title:{tid}",
            entity_type="player_title",
            field_role="player_title",
            source_table="BinData/PersonalTitle/playertitle.json",
            source_id=tid,
            names=name_triple,
            textmap_keys={"name": name_key, "desc": desc_key, "honor": honor_key},
            metadata={"title_type": row.get("TitleType"), "quality": row.get("TitleQuality")},
        )
        _add_semantic(card, "title_desc", desc_key, desc_triple, max_chars=max_semantic_chars)
        _add_semantic(card, "title_honor", honor_key, honor_triple, max_chars=400)
        cards.append(card)

    # A tree node can cover several quests, and multiple nodes can share
    # the same QuestArray. Only merge unambiguous nodes with handbook cards.
    tree_rows = tables["questtreenode"]
    quest_counts = Counter(q for node in tree_rows for q in node.get("QuestArray", ()))
    plot_cards: dict[int, EntityCard] = {}
    for row in tree_rows:
        node_id = row["Id"]
        quests = row.get("QuestArray", ())
        name_key = row.get("Name", "")
        names, _ = _lookup_triple(texts, name_key)
        summary_key = row.get("Summary", "")
        summary, _ = _lookup_triple(texts, summary_key)
        if not names or not summary:
            continue
        single = len(quests) == 1 and quest_counts[quests[0]] == 1
        card = EntityCard(
            card_id=f"plot_quest:{quests[0]}" if single else f"quest_tree:{node_id}",
            entity_type="plot_quest",
            field_role="quest_tree",
            source_table=KNOWLEDGE_ARCHIVE_TABLE_PATHS["questtreenode"],
            source_id=node_id,
            names=names,
            textmap_keys={"name": name_key},
            metadata={"quest_ids": quests},
        )
        _add_semantic(card, "plot_summary", summary_key, summary, max_chars=None)
        if single:
            plot_cards[quests[0]] = card
        cards.append(card)

    for row in tables["questreviewnode"]:
        node_id = row["Id"]
        title_key = row.get("Title", "")
        names, _ = _lookup_triple(texts, title_key)
        if not names:
            continue
        card = EntityCard(
            card_id=f"quest_review:{node_id}",
            entity_type="plot_quest",
            field_role="quest_review",
            source_table=KNOWLEDGE_ARCHIVE_TABLE_PATHS["questreviewnode"],
            source_id=node_id,
            names=names,
            textmap_keys={"name": title_key},
        )
        for field_name, field_role in (("Brief", "plot_brief"), ("Desc", "plot_desc")):
            key = row.get(field_name, "")
            triple, _ = _lookup_triple(texts, key)
            _add_semantic(card, field_role, key, triple, max_chars=None)
        if successor := row.get("SuccessorNodeId"):
            _add_unique_relation(card, "successor", f"quest_review:{successor}")
        cards.append(card)

    # PlotHandBook retains ordered steps after the official synopsis, or alone
    # when the tree does not identify a unique quest.
    for row in tables["plothandbook"]:
        qid = row.get("QuestId")
        if not isinstance(qid, int):
            continue
        tips = plot_tidtips.get(qid, [])
        resolved_steps: list[dict[str, str]] = []
        seen_tip_zh: set[str] = set()
        for tid in tips:
            triple, _ = _lookup_triple(texts, tid)
            zh = triple.get("zh-Hans", "")
            if not zh or zh in seen_tip_zh:
                continue
            seen_tip_zh.add(zh)
            resolved_steps.append(triple)
        if not resolved_steps:
            continue
        window = resolved_steps[:12]
        summary_triple: dict[str, str] = {}
        for lang in DEFAULT_LANGUAGES:
            if any(step.get(lang) for step in window):
                summary_triple[lang] = " | ".join(step.get(lang, "") for step in window)
        if qid in plot_cards:
            card = plot_cards[qid]
        else:
            card = EntityCard(
                card_id=f"plot_quest:{qid}",
                entity_type="plot_quest",
                field_role="plot_handbook",
                source_table=KNOWLEDGE_ARCHIVE_TABLE_PATHS["plothandbook"],
                source_id=qid,
                names=dict(resolved_steps[0]),
            )
            cards.append(card)
        card.metadata.update(tip_count_total=len(tips), tip_count_unique=len(resolved_steps))
        _add_semantic(card, "plot_steps", f"PlotHandBook:{qid}", summary_triple, max_chars=max_semantic_chars)

    # Build native 1:1 zh-Hant alias map and core entity divergence stats
    type_counts: dict[str, Counter[str]] = {}
    zh_hant_aliases: list[dict[str, str]] = []
    seen_alias_pairs: set[tuple[str, str, str]] = set()

    core_types = {
        "resonator",
        "resonance_ability",
        "combat_skill",
        "outfit",
        "term",
        "country",
        "geography",
        "monster",
        "echo",
        "animal",
        "item",
        "player_title",
        "lore_term",
    }

    for card in cards:
        zh_hans = card.names.get("zh-Hans", "")
        zh_hant = card.names.get("zh-Hant", "")
        en = card.names.get("en", "")
        if not zh_hans or not zh_hant:
            continue
        bucket = type_counts.setdefault(card.entity_type, Counter())
        bucket["total"] += 1
        is_diff = zh_hant != zh_hans
        if is_diff:
            bucket["diff"] += 1
        if card.entity_type in core_types:
            zh_hant_stats.core_entities_total += 1
            if is_diff:
                zh_hant_stats.core_entities_diff += 1
        if is_diff:
            dedupe = (zh_hant, zh_hans, card.field_role)
            if dedupe not in seen_alias_pairs:
                seen_alias_pairs.add(dedupe)
                zh_hant_aliases.append(
                    {
                        "zh-Hant": zh_hant,
                        "zh-Hans": zh_hans,
                        "en": en,
                        "entity_type": card.entity_type,
                        "field_role": card.field_role,
                        "card_id": card.card_id,
                    }
                )

    zh_hant_stats.by_entity_type = {
        etype: {
            "total": counts["total"],
            "diff": counts["diff"],
            "diff_ratio": round(counts["diff"] / counts["total"], 6) if counts["total"] else 0.0,
        }
        for etype, counts in sorted(type_counts.items())
    }

    return ArchiveExtractionResult(
        cards=cards,
        cv_names=cv_names,
        zh_hant_aliases=zh_hant_aliases,
        zh_hant_stats=zh_hant_stats,
        table_counts=table_counts,
        source_meta=_read_source_meta(root),
    )


def render_compact_card(card: EntityCard) -> str:
    """Use the inspection space for alternate names and bilingual excerpts.

    Names, types and relations already have their own fields. Share the
    remaining space between both languages rather than cutting off the second.
    """
    names = [card.names.get("zh-Hant", ""), *(a["text"] for a in card.aliases)]
    other_names = " · ".join(dict.fromkeys(
        name for name in names if name and name not in (card.names.get("zh-Hans"), card.names.get("en"))
    ))
    lines = [other_names] if other_names else []
    for entry in card.semantics[:2]:
        for lang in ("zh-Hans", "en"):
            if text := entry.get(lang, "").replace("\n", " ").strip():
                lines.append(text)
    remaining = INSPECT_MAX_SUMMARY_SCALARS - len(lines) + 1
    for i, line in enumerate(lines):
        lines[i] = _truncate_text(line, remaining // (len(lines) - i))
        remaining -= len(lines[i])
    return "\n".join(lines)
