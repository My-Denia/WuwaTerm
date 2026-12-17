"""Read whole aligned examples from the optional parallel TextMap corpus."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from itertools import zip_longest

from .cjk_span import SINGLE_CHAR_ORDINARY_WORD, classify_single_character_mention
from .dialogue_corpus import dialogue_contexts
from .domain_knowledge import is_homograph_risk_surface, is_single_cjk_char
from .knowledge_probes import extract_fts_probes, quote_fts5_phrase
from .models import TermEntry
from .normalize import TAG_RE, normalize_text, strip_markup
from .parallel_example import (
    ParallelExample as ParallelExample,
    numbers_match,
    render_parallel_example as render_parallel_example,
)
from .semantic_review_contract import MAX_CONTEXT_SCALARS

_MAX_POSTINGS = 24
_MAX_ROWS = 4 * _MAX_POSTINGS


def _units(text: str) -> set[str]:
    """Compare English words and overlapping Chinese bigrams, ignoring punctuation."""
    units = set(re.findall(r"[a-z0-9]+", text.casefold()))
    for run in re.findall(r"[\u3400-\u9fff]+", text):
        units.update(run[i:i + 2] for i in range(max(1, len(run) - 1)))
    return units


_Span = tuple[int, int]
_BOUNDARY = re.compile(r"[。！？!?;；\r\n]|\.(?=\s)")


def _probes(text: str) -> dict[str, set[_Span]]:
    # Sample across the full input, including both ends. Round-robin keeps
    # one dense clause from consuming the SQL budget before later clauses.
    width = 192
    count = min(6, (len(text) + width - 1) // width)
    groups = []
    positions: dict[str, set[_Span]] = {}
    for i in range(count):
        start = i * (len(text) - width) // max(1, count - 1)
        window = text[start:start + width]
        # Avoid accepting half of a Latin word cut by a window boundary.
        local = []
        for phrase, spans in extract_fts_probes(window):
            if len(phrase) > 48 or not any(c.isalpha() for c in phrase):
                continue
            if _BOUNDARY.search(phrase[:-1]):
                continue
            valid = [
                (start + lo, start + hi) for lo, hi in spans
                if not (start and lo == 0 and text[start - 1].isascii()
                        and text[start - 1].isalnum())
                and not (start + hi < len(text) and hi == width
                         and text[start + hi].isascii() and text[start + hi].isalnum())
            ]
            if valid:
                positions.setdefault(phrase, set()).update(valid)
                local.append((valid[0][0], phrase))
        probes = sorted(local, key=lambda pair: pair[0])
        budget = 12 // count
        if len(probes) > budget:
            indexes = [j * (len(probes) - 1) // (budget - 1) for j in range(budget)]
            probes = [probes[j] for j in indexes] + probes
        groups.append(probes)
    selected: dict[str, set[_Span]] = {}
    for batch in zip_longest(*groups):
        for probe in batch:
            if probe is not None:
                phrase = probe[1]
                selected[phrase] = positions[phrase]
                if len(selected) == 12:
                    return selected
    return selected


def _local_hits(
    text: str, probes: dict[str, set[_Span]], fragments: list[str],
) -> Iterator[tuple[str, str, set[str], bool]]:
    """Group actual source occurrences before counting independent support."""
    # Keep the longest actual matched phrase per block. The union of
    # overlapping probes need not occur verbatim in the candidate.
    blocks: list[tuple[int, int, str]] = []
    for lo, hi in sorted(span for p in fragments for span in probes[p]):
        phrase = text[lo:hi]
        if blocks:
            start, stop, best = blocks[-1]
            if lo <= stop or (lo - stop <= 100 and not text[stop:lo].strip(" \t")):
                blocks[-1] = (start, max(stop, hi), max(best, phrase, key=len))
                continue
        blocks.append((lo, hi, phrase))

    for i, (lo, hi, fragment) in enumerate(blocks):
        before = _BOUNDARY.split(text[max(0, lo - 100):lo])[-1]
        after = _BOUNDARY.split(text[hi:hi + 100], maxsplit=1)[0]
        end = hi + len(after)
        local = before + text[lo:hi] + after
        # A repeated phrase or a shorter copy of it adds no independent evidence.
        anchor = _units(text[lo:hi])
        coverage = anchor.copy()
        independent = False
        for j in range(i + 1, len(blocks)):
            left, right, _ = blocks[j]
            if right > end:
                break
            other = _units(text[left:right])
            if anchor - other and other - anchor:
                independent = True
            coverage.update(other)
        yield local, fragment, coverage, independent


def _surface_pattern(phrase: str) -> str:
    left = r"(?<![a-z0-9])" if phrase[0].isascii() and phrase[0].isalnum() else ""
    right = r"(?![a-z0-9])" if phrase[-1].isascii() and phrase[-1].isalnum() else ""
    return left + re.escape(phrase) + right


def _matches(phrase: str, side: str) -> bool:
    return re.search(_surface_pattern(phrase), side, re.I) is not None


_Pair = tuple[str, str]


def _dialogue_preferences(
    conn: sqlite3.Connection,
    lines: list[str],
    before_source: str,
    to_chinese: bool,
    origins: dict[_Pair, set[str]],
) -> dict[str, _Pair]:
    """Only distinguish competing translations of the same complete source line."""
    if len(origins) < 2 or (len(lines) < 2 and not before_source):
        return {}
    positions: dict[str, list[int]] = {}
    for index, line in enumerate(lines):
        positions.setdefault(line, []).append(index)
    groups: dict[str, list[_Pair]] = {}
    for pair in origins:
        source = pair[1] if to_chinese else pair[0]
        if len(positions.get(source, ())) == 1:
            groups.setdefault(source, []).append(pair)
    keys = {
        key: pair for pairs in groups.values() if len(pairs) > 1
        for pair in pairs for key in origins[pair]
    }
    # Never decide from a prefix of a heavily reused key's occurrences.
    cap = 4 * _MAX_ROWS
    if not keys or len(keys) > cap:
        return {}
    # A full-sized tail may start mid-line. Only a visible line break
    # establishes the beginning of its last nonblank line in that case.
    tail = before_source.rstrip().splitlines()
    previous_line = (
        tail[-1].strip() if tail and (len(tail) > 1 or len(before_source) < MAX_CONTEXT_SCALARS)
        else ""
    )
    support: dict[str, set[_Pair]] = {}
    for count, (key, context) in enumerate(dialogue_contexts(conn, keys, limit=cap + 1)):
        if count == cap:
            return {}
        pair = keys[key]
        source = pair[1] if to_chinese else pair[0]
        pos = positions[source][0]
        previous = lines[pos - 1] if pos else previous_line
        following = lines[pos + 1] if pos + 1 < len(lines) else ""
        for neighbor, linked in (
            (previous, context.previous or context.prompt),
            (following, context.following or context.jump),
        ):
            if (
                linked and neighbor == (linked.en if to_chinese else linked.zh)
                and render_parallel_example(ParallelExample(*linked, "exact"))
                and len(_units(neighbor) - _units(source)) >= 2
            ):
                support.setdefault(source, set()).add(pair)
    return {src: next(iter(pairs)) for src, pairs in support.items() if len(pairs) == 1}


def retrieve_parallel_examples(
    conn: sqlite3.Connection,
    text: str,
    *,
    to_chinese: bool,
    entity_ids: Sequence[str] = (),
    before_source: str = "",
    limit: int = 2,
) -> tuple[ParallelExample, ...]:
    """Only exact matches reuse a full source. Other pairs are context for the caller."""
    text = text.strip()
    if not text or limit <= 0 or "\x00" in text:
        return ()
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_schema WHERE name IN "
        "('parallel_text','parallel_fts','kb_contexts','dialogue_occurrence')"
    )}
    if "parallel_text" not in tables:
        return ()

    source = "en" if to_chinese else "zh"
    rows = conn.execute(
        f"SELECT text_key, zh, en FROM parallel_text WHERE {source} = ? ORDER BY id LIMIT ?",
        (text, _MAX_ROWS + 1),
    )
    exact: list[ParallelExample] = []
    seen: set[tuple[str, str]] = set()
    dialogue = "dialogue_occurrence" in tables
    admitted: dict[_Pair, set[str]] = {}
    for index, (key, zh, en) in enumerate(rows):
        if index == _MAX_ROWS:
            admitted.clear()
            break
        if (zh, en) in admitted and render_parallel_example(ParallelExample(key, zh, en, "exact")):
            admitted[zh, en].add(key)
            continue
        if not zh or not en or (zh, en) in seen:
            continue
        seen.add((zh, en))
        item = ParallelExample(key, zh, en, "exact")
        if render_parallel_example(item):
            exact.append(item)
            if dialogue and before_source:
                admitted[zh, en] = {key}
            elif len(exact) == limit:
                return tuple(exact)
    if exact:
        preferred = _dialogue_preferences(conn, [text], before_source, to_chinese, admitted)
        if text in preferred:
            exact.sort(key=lambda item: (item.zh, item.en) != preferred[text])
        return tuple(exact[:limit])

    if "parallel_fts" not in tables:
        return ()

    # Never rank an arbitrary prefix of a saturated phrase's postings.
    probes = _probes(text)
    hits: dict[tuple[str, str], list[str]] = {}
    origins: dict[_Pair, list[tuple[int, str]]] = {}
    for phrase in probes:
        rows = conn.execute(
            "SELECT id, text_key, zh, en FROM parallel_text WHERE id IN ("
            "SELECT rowid FROM parallel_fts WHERE parallel_fts MATCH ? LIMIT ?) ORDER BY id",
            (quote_fts5_phrase(phrase), _MAX_ROWS + 1),
        )
        unique: dict[_Pair, list[tuple[int, str]]] = {}
        for n, (row_id, key, zh, en) in enumerate(rows):
            if n == _MAX_ROWS or len(unique) > _MAX_POSTINGS:
                break
            if zh and en and max(len(zh), len(en)) <= 600 and (zh, en) not in seen:
                unique.setdefault((zh, en), []).append((row_id, key))
        else:
            if len(unique) <= _MAX_POSTINGS:
                for pair, origin in unique.items():
                    hits.setdefault(pair, []).append(phrase)
                    origins.setdefault(pair, origin)
    if not hits:
        return ()

    # Entity linkage reinforces local evidence, never admits a row by itself.
    linked: set[str] = set()
    if "kb_contexts" in tables:
        for entity_id in dict.fromkeys(entity_ids[:8]):
            linked.update(row[0] for row in conn.execute(
                "SELECT text_key FROM kb_contexts WHERE entity_id = ? "
                "ORDER BY context_kind, text_key LIMIT 8", (entity_id,),
            ))

    candidates = []
    for (zh, en), phrases in hits.items():
        row_id, key = origins[zh, en][0]
        source_text = en if to_chinese else zh
        src = _units(source_text)
        fragments = [p for p in phrases if _matches(p, zh) or _matches(p, en)]
        for local, fragment, coverage, independent in _local_hits(text, probes, fragments):
            terms = _units(local)
            common = terms & src
            similarity = 2 * len(common) / max(1, len(terms) + len(src))
            focused = local.strip().casefold() == fragment.casefold() or any(
                a + fragment + b in local for a, b in (("“", "”"), ('"', '"'), ("「", "」"))
            )
            comparable = len(common) >= 2 and similarity >= 0.7 and 3 * len(common) >= 2 * len(src)
            term_query = focused and fragment.isascii() and fragment.isalpha() and len(_units(en)) <= 4
            if not (key in linked or independent or comparable or term_query):
                continue
            if not numbers_match(local, source_text):
                continue
            kind = "near" if comparable else "related"
            item = ParallelExample(key, zh, en, kind, fragment)
            if not render_parallel_example(item):
                continue
            weight = (1 + similarity + (key in linked)) / (1 + (len(zh) + len(en)) / 240)
            candidates.append((weight, -row_id, coverage, src, item))

            if dialogue and (zh, en) not in admitted:
                admitted[zh, en] = {
                    alt for _, alt in origins[zh, en]
                    if alt == key or render_parallel_example(ParallelExample(alt, zh, en, kind, fragment))
                }

    preferred = {}
    if len(admitted) > 1:
        # Choose boundaries once. A dialogue line can contain several sentences,
        # and a failed or ambiguous lookup must never trigger another split.
        lines = text.splitlines()
        if len(lines) == 1:
            lines = re.split(r"(?<=[。！？!?])|(?<=\.)\s+", text)
        lines = [line.strip() for line in lines if line.strip()]
        preferred = _dialogue_preferences(conn, lines, before_source, to_chinese, admitted)
    result: list[ParallelExample] = []
    covered: set[str] = set()
    while candidates and len(result) < limit:
        _, _, support, chosen, item = max(
            candidates, key=lambda c: (len(c[2] - covered) * c[0], c[1])
        )
        if not support - covered:
            break
        # Preserve the winning line, coverage and diversity budget. Swap only
        # for an admitted translation supported by the very same local hit.
        winner = preferred.get(item.en if to_chinese else item.zh)
        if winner:
            for _, _, evidence, _, other in candidates:
                if (other.zh, other.en) == winner and evidence == support:
                    item = other
                    break
        result.append(item)
        covered.update(support)
        candidates = [
            c for c in candidates
            if c[2] - covered and len(chosen & c[3]) < 0.8 * len(chosen | c[3])
        ]
    return tuple(result)


def _skill_passage(
    conn: sqlite3.Connection, skill_id: str, possible_owners: set[str] | None,
    fragment: str, keys: set[str] | None, local_text: str,
) -> ParallelExample | None:
    owners = conn.execute(
        "SELECT s.zh, s.en, o.entity_id, o.zh, o.en FROM kb_entities s "
        "JOIN kb_relations r ON r.src_entity_id=s.entity_id AND r.relation_type='skill_of' "
        "JOIN kb_entities o ON o.entity_id=r.dst_entity_id "
        "WHERE s.entity_id=? AND s.entity_type='skill' AND o.entity_type='resonator' "
        "AND o.trust_tier='official_authoritative' LIMIT 2", (skill_id,),
    ).fetchall()
    if len(owners) != 1:
        return None
    zh, en, owner, role_zh, role_en = owners[0]
    if possible_owners is not None and owner not in possible_owners:
        return None
    rows = conn.execute(
        "SELECT c.context_kind, p.text_key, p.zh, p.en FROM kb_contexts c "
        "JOIN parallel_text p ON p.text_key=c.text_key WHERE c.entity_id=? "
        "AND c.context_kind IN ('skill_resume','skill_describe') "
        "ORDER BY c.context_kind DESC, p.text_key LIMIT 3", (skill_id,),
    ).fetchall()
    if len({row[0] for row in rows}) != len(rows):
        return None
    for kind, key, raw_zh, raw_en in rows:
        if keys is not None and key not in keys:
            continue
        # The shared stripper removes all angle-bracketed content. Decline
        # unknown markup first so comparisons and templates cannot disappear.
        if any(
            tag not in ("</color>", "</size>", "</te>")
            and not tag.startswith(("<color=", "<size=", "<te href="))
            for raw in (raw_zh, raw_en) for tag in TAG_RE.findall(raw)
        ):
            continue
        item = ParallelExample(
            key, strip_markup(raw_zh), strip_markup(raw_en),
            kind, fragment, (zh, en), (role_zh, role_en),
        )
        if (
            render_parallel_example(item)
            and numbers_match(local_text, item.zh)
            and numbers_match(local_text, item.en)
        ):
            return item
    return None


@dataclass(frozen=True)
class RoleNames:
    pattern: re.Pattern[str]
    identities: dict[str, set[str]]

    def mentions(
        self, sentence: str, skill_span: _Span | None,
    ) -> Iterator[tuple[_Span, set[str]]]:
        # Keep independent occurrences, including a second use of the same
        # spelling outside the skill title. Ambiguous names can still conflict.
        for match in self.pattern.finditer(sentence):
            start, end = match.span()
            if skill_span and skill_span[0] <= start and end <= skill_span[1]:
                continue
            if (
                is_single_cjk_char(match.group())
                and classify_single_character_mention(sentence, start, end) == SINGLE_CHAR_ORDINARY_WORD
            ):
                continue
            yield (start, end), self.identities.get(match.group().casefold(), set())


def load_role_names(
    conn: sqlite3.Connection, entries: Sequence[TermEntry],
) -> tuple[RoleNames, RoleNames]:
    names: tuple[dict[str, set[str]], dict[str, set[str]]] = ({}, {})
    for entity, zh, en, tier in conn.execute(
        "SELECT entity_id, zh, en, trust_tier FROM kb_entities WHERE entity_type='resonator'"
    ):
        for index, surface in enumerate((zh, en)):
            if surface:
                ids = names[index].setdefault(surface.casefold(), set())
                if tier == "official_authoritative":
                    ids.add(entity)
    # Occupation names can lack a RoleInfo foreign key. They still occupy a
    # role span but cannot establish a playable ID by spelling alone.
    for entry in entries:
        if entry.category == "resonator" or (
            entry.category == "core_term" and entry.source_id.startswith("OccupationConfig_")
            and entry.source_id.endswith("_Name")
        ):
            for index, surface in enumerate((entry.zh, entry.en)):
                if surface:
                    names[index].setdefault(surface.casefold(), set())

    def compile_names(mapping: dict[str, set[str]]) -> RoleNames:
        patterns = [_surface_pattern(name) for name in sorted(mapping, key=len, reverse=True)]
        return RoleNames(re.compile("|".join(patterns) or r"(?!)", re.I), mapping)

    return compile_names(names[0]), compile_names(names[1])


def _skill_anchors(
    conn: sqlite3.Connection, pairs: Sequence[_Pair], to_chinese: bool,
) -> list[tuple[str, str, str]]:
    column = "en_norm" if to_chinese else "zh_norm"
    meanings: dict[str, set[_Pair]] = {}
    for pair in pairs:
        meanings.setdefault(normalize_text(pair[1 if to_chinese else 0]), set()).add(pair)
    # Bound each indexed lookup without dropping the end of a long segment.
    grouped: dict[str, list[tuple[str, str, str, str]]] = {}
    names = tuple(meanings)
    for offset in range(0, len(names), 128):
        batch = names[offset:offset + 128]
        marks = ",".join("?" for _ in batch)
        for norm, kind, entity, zh, en in conn.execute(
            f"SELECT {column}, entity_type, entity_id, zh, en "
            f"FROM kb_entities WHERE {column} IN ({marks})", batch,
        ):
            grouped.setdefault(norm, []).append((kind, entity, zh, en))
    anchors = []
    for norm, rows in grouped.items():
        if len(rows) != 1:
            continue
        kind, entity, zh, en = rows[0]
        surface = en if to_chinese else zh
        if (
            kind in ("skill", "term") and meanings[norm] == {(zh, en)}
            and 2 <= len(surface) <= 48 and not is_homograph_risk_surface(surface)
        ):
            anchors.append((kind, entity, surface))
    return anchors


# Keep collisions across all visible descriptions, independent of FTS.
SkillDescriptions = dict[tuple[bool, str], tuple[str, str, tuple[str, ...]] | None]


def load_skill_descriptions(conn: sqlite3.Connection) -> SkillDescriptions:
    """Index visible sources once, entering contexts through the skill type index."""
    descriptions: SkillDescriptions = {}
    for skill, owner, key, zh, en in conn.execute(
        "SELECT s.entity_id, r.dst_entity_id, c.text_key, p.zh, p.en "
        "FROM kb_entities s CROSS JOIN kb_contexts c CROSS JOIN parallel_text p "
        "LEFT JOIN kb_relations r ON r.src_entity_id=s.entity_id AND r.relation_type='skill_of' "
        "WHERE s.entity_type='skill' AND c.entity_id=s.entity_id AND p.text_key=c.text_key "
        "AND c.context_kind IN ('skill_resume','skill_describe')"
    ):
        for reverse, raw in ((False, zh), (True, en)):
            visible = strip_markup(raw)
            parts = re.split(r"(?<=[。！？!?])|(?<=\.)\s+|[\r\n]+", visible)
            fragments = {part.strip() for part in parts if part.strip().endswith((".", "!", "?", "。", "！", "？"))}
            fragments.add(visible)
            for fragment in fragments:
                if not fragment or len(fragment) > 600:
                    continue
                index = (reverse, fragment)
                if index not in descriptions:
                    descriptions[index] = (skill, owner, (key,)) if owner else None
                    continue
                previous = descriptions[index]
                if previous is None or previous[:2] != (skill, owner):
                    descriptions[index] = None
                elif key not in previous[2]:
                    descriptions[index] = (skill, owner, (*previous[2], key))
    return descriptions


def retrieve_skill_effect(
    conn: sqlite3.Connection, text: str, pairs: Sequence[_Pair], *, to_chinese: bool,
    roles: RoleNames, descriptions: SkillDescriptions, examples: Sequence[ParallelExample],
) -> ParallelExample | None:
    """Resolve complete descriptions before considering canonical name anchors."""
    text = text.strip()
    index = (to_chinese, text)
    description = descriptions.get(index)
    if description is None and (index in descriptions or not pairs):
        return None
    if description:
        skill, owner_id, origin_keys = description
        if len(_units(text)) < (4 if to_chinese else 6):
            return None
        # A teammate mentioned by the official effect is not an ownership claim.
        existing = {row.text_key for row in examples}.intersection(origin_keys)
        return _skill_passage(conn, skill, {owner_id}, text, existing or set(origin_keys), text)

    if len(examples) >= 2:
        return None
    anchors = _skill_anchors(conn, pairs, to_chinese)
    if not anchors:
        return None
    for sentence in _BOUNDARY.split(text):
        local: dict[str, list[tuple[str, re.Match[str]]]] = {}
        for kind, entity, surface in anchors:
            if surface in sentence and (match := re.search(_surface_pattern(surface), sentence)):
                local.setdefault(kind, []).append((entity, match))
        skills = local.get("skill", [])
        candidates = skills or local.get("term", [])
        if len(candidates) != 1:
            continue
        entity, match = candidates[0]
        fragment = match.group()
        if text.count(fragment) != 1:
            continue
        start, end = match.span()
        before = re.split(r"，|,(?!\d)", sentence[:start])[-1]
        after = re.split(r"，|,(?!\d)", sentence[end:], maxsplit=1)[0]
        if len(before) > 100 or len(after) > 100:
            continue
        left, right = start - len(before), end + len(after)
        local_text = sentence[left:right]

        # Repeated mentions constrain one identity. An unresolved name or
        # disjoint identities anywhere in the sentence prevent attribution.
        owners: set[str] | None = None
        local_role = False
        for (lo, hi), identities in roles.mentions(sentence, (start, end) if skills else None):
            owners = identities if owners is None else owners & identities
            if (
                not skills and left <= lo and hi <= right and (hi <= start or lo >= end)
                and not is_homograph_risk_surface(sentence[lo:hi])
            ):
                local_role = True
        if owners is not None and not owners:
            continue
        keys = None
        if skills:
            skill = entity
            # A lone short action is insufficient to identify a named skill.
            if (to_chinese and len(fragment.split()) < 2) or (
                not to_chinese and len(fragment) < 4
            ):
                continue
        else:
            if not local_role or not owners or len(owners) > _MAX_ROWS:
                continue
            term = entity
            # Resolve uniqueness before checking corpus availability. Only
            # the very context carrying the official term anchor can qualify.
            marks = ",".join("?" for _ in owners)
            links = conn.execute(
                "SELECT r.src_entity_id, m.evidence_key FROM kb_relations r "
                "JOIN kb_relations m ON m.src_entity_id=r.src_entity_id "
                f"WHERE r.dst_entity_id IN ({marks}) AND r.relation_type='skill_of' "
                "AND m.relation_type='mentions_term' AND m.dst_entity_id=? LIMIT 9",
                (*owners, term),
            ).fetchall()
            if len(links) > 8 or len({row[0] for row in links}) != 1:
                continue
            skill = links[0][0]
            keys = {key.rsplit(":", 1)[0] for _, key in links}
        item = _skill_passage(conn, skill, owners, fragment, keys, local_text)
        if item:
            return item
    return None
