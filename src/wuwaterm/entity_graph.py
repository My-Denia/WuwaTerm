"""Lightweight read-only 1-hop entity relation graph for soft disambiguation.

Loads ``kb_relations`` and active participating nodes/aliases from
``knowledge.db`` into compact interned CSR (Compressed Sparse Row) arrays so
resident memory stays under the 3 MiB hard budget (about 2.1 MiB tracemalloc on
full WutheringData scale). This module sits in ``DOMAIN_CORE`` (not
``PURE_MATCHING``) because it can open ``knowledge.db`` read-only via SQLite.

Invariants:
- Strictly read-only; never mutates ``knowledge.db`` or ``terms.db``.
- Never produces mandatory term locks (every boosted candidate keeps
  ``lock_eligible=False``).
- Only boosts an existing candidate when a high-confidence anchor entity in the
  source text (or explicit document anchor) has a 1-hop relation to that
  candidate; ordinary everyday sentences (e.g. ``香椿炒蛋`` or lowercase
  ``encore``/``echo``/``tuner``) trigger 0 boosts and never seed graph anchors.
"""

from __future__ import annotations

import math
import sqlite3
from array import array
from collections.abc import Collection, Iterable
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from .cjk_span import SINGLE_CHAR_ORDINARY_WORD, classify_single_character_mention
from .domain_knowledge import (
    DomainKnowledgeCandidate,
    ORDINARY_ENGLISH_OVERLAP_WORDS,
    TrustTier,
    build_normalized_index,
    extract_weapon_subtype_cues,
    find_normalized_spans,
    has_query_domain_context,
    infer_weapon_subtype,
    is_homograph_risk_surface,
    is_rejected_lowercase_single_latin_candidate,
    is_single_cjk_char,
    is_single_latin_word,
)
from .normalize import normalize_text


EdgeDirection = Literal["out", "in"]

DEFAULT_GRAPH_BOOST_PER_ANCHOR = 0.012
DEFAULT_MAX_GRAPH_BOOST = 0.036
DEFAULT_NEIGHBOR_SCORE_FACTOR = 0.78
DEFAULT_NEIGHBOR_MAX_PER_ANCHOR = 2
DEFAULT_NEIGHBOR_MAX_TOTAL = 4
_MAX_GLOSS_SCALARS = 180
_MAX_ANCHOR_LABELS_IN_GLOSS = 2
_DIRECT_ANCHOR_CHANNELS = frozenset({"lexical_alias", "short_ngram"})

# Strict functional / low-fanout edge whitelist for controlled 1-hop
# ``graph_neighbor`` candidate generation:
# (anchor_entity_type, relation_type, direction, neighbor_entity_type) -> priority.
# Explicitly excludes high-fanout edges such as ``has_element``, ``has_role_tag``,
# ``mentions_term``, ``inhabits_area``, and reverse ``child_of_area``.
_NEIGHBOR_GENERATION_RULES: dict[tuple[str, str, EdgeDirection, str], int] = {
    ("skill", "skill_of", "out", "resonator"): 0,
    ("resonant_chain", "chain_of", "out", "resonator"): 0,
    ("weapon_passive", "passive_of", "out", "weapon"): 0,
    ("weapon", "passive_of", "in", "weapon_passive"): 0,
    ("area", "child_of_area", "out", "area"): 0,
    ("area", "in_country", "out", "country"): 1,
    ("sonata_fetter", "same_sonata_group", "out", "sonata_fetter"): 0,
    ("sonata_fetter", "same_sonata_group", "in", "sonata_fetter"): 0,
}


@dataclass(frozen=True, slots=True)
class RelationEdge:
    """One directed 1-hop incidence edge from a node to its neighbor."""

    neighbor_id: str
    relation_type: str
    direction: EdgeDirection


@dataclass(frozen=True, slots=True)
class EntityNode:
    """Compact metadata for one entity participating in ``kb_relations``."""

    entity_id: str
    entity_type: str
    zh: str
    en: str
    trust_tier: TrustTier


@dataclass(frozen=True, slots=True)
class GraphBoostOutcome:
    """Result and diagnostics of one 1-hop disambiguation pass."""

    candidates: tuple[DomainKnowledgeCandidate, ...]
    anchor_entity_ids: frozenset[str]
    boosted_entity_ids: frozenset[str]
    triggered_count: int


_TRUST_TIER_VOCAB: tuple[TrustTier, ...] = (
    "official_authoritative",
    "official_derived",
    "community_curated",
)
_TRUST_TIER_TO_CODE: dict[str, int] = {
    tier: code for code, tier in enumerate(_TRUST_TIER_VOCAB)
}


def _as_trust_tier(value: str) -> TrustTier:
    if value == "official_authoritative":
        return "official_authoritative"
    if value == "official_derived":
        return "official_derived"
    if value == "community_curated":
        return "community_curated"
    return "official_derived"


def _has_non_ordinary_single_cjk_occurrence(text: str, char: str) -> bool:
    if not text or not is_single_cjk_char(char):
        return False
    index = build_normalized_index(text)
    for start, end in find_normalized_spans(index, char):
        if (
            end - start == 1
            and classify_single_character_mention(text, start, end)
            != SINGLE_CHAR_ORDINARY_WORD
        ):
            return True
    return False


def _normalized_anchor_surface(surface: str) -> str | None:
    """Return normalized surface if safe as a standalone anchor, else ``None``."""
    stripped = surface.strip()
    if not stripped or is_single_cjk_char(stripped):
        return None
    if is_single_latin_word(stripped) and stripped.islower():
        return None
    norm = normalize_text(stripped)
    return norm if len(norm) >= 2 else None


def _is_high_confidence_anchor_surface(surface: str) -> bool:
    """Reject single-char CJK and lowercase single Latin words as standalone anchors."""
    return _normalized_anchor_surface(surface) is not None


def _is_high_confidence_candidate_anchor(
    text: str, candidate: DomainKnowledgeCandidate
) -> bool:
    """Return True only when ``candidate`` is safe to self-seed as a 1-hop anchor."""
    if candidate.retrieval_channel not in _DIRECT_ANCHOR_CHANNELS:
        return False
    if candidate.trust_tier != "official_authoritative":
        return False
    if not _is_high_confidence_anchor_surface(candidate.source_surface):
        return False
    if is_rejected_lowercase_single_latin_candidate(
        text, candidate, uncovered_spans=candidate.matched_source_spans
    ):
        return False
    surf = candidate.source_surface.strip()
    if is_single_latin_word(surf) and surf.casefold() in ORDINARY_ENGLISH_OVERLAP_WORDS:
        # Even for capitalized overlap words (e.g. "Encore", "Echo"), require an
        # explicit uppercase matched span in ``text`` before seeding the graph.
        spans = candidate.matched_source_spans
        if not spans:
            spans = find_normalized_spans(build_normalized_index(text), surf)
        if not any(
            0 <= s < e <= len(text) and any(ch.isupper() for ch in text[s:e])
            for s, e in spans
        ):
            return False
    return True


def _append_relation_gloss(existing_gloss: str, anchor_labels: tuple[str, ...]) -> str:
    if not anchor_labels:
        return existing_gloss
    note = f"[1-hop: {', '.join(anchor_labels[:_MAX_ANCHOR_LABELS_IN_GLOSS])}]"
    if note in existing_gloss:
        return existing_gloss
    combined = f"{existing_gloss} {note}".strip() if existing_gloss else note
    if len(combined) <= _MAX_GLOSS_SCALARS:
        return combined
    if len(note) >= _MAX_GLOSS_SCALARS:
        return note[:_MAX_GLOSS_SCALARS].rstrip()
    prefix_budget = _MAX_GLOSS_SCALARS - len(note) - 1
    if prefix_budget <= 0:
        return note
    return f"{existing_gloss[:prefix_budget].rstrip()} {note}"


class EntityGraph:
    """Read-only in-memory 1-hop relation graph backed by compact CSR arrays."""

    __slots__ = (
        "_entity_ids",
        "_id_to_idx",
        "_node_type_vocab",
        "_node_type_idx",
        "_node_zh",
        "_node_en",
        "_node_tier_idx",
        "_rel_types",
        "_adj_offsets",
        "_adj_neighbors",
        "_adj_rel_idx",
        "_adj_dir_out",
        "_surface_to_idx",
        "_edge_count",
    )

    def __init__(
        self,
        *,
        entity_ids: tuple[str, ...],
        id_to_idx: dict[str, int],
        node_type_vocab: tuple[str, ...],
        node_type_idx: array,
        node_zh: tuple[str, ...],
        node_en: tuple[str, ...],
        node_tier_idx: bytearray,
        rel_types: tuple[str, ...],
        adj_offsets: array,
        adj_neighbors: array,
        adj_rel_idx: array,
        adj_dir_out: bytearray,
        surface_to_idx: dict[str, int | tuple[int, ...]],
        edge_count: int,
    ) -> None:
        self._entity_ids = entity_ids
        self._id_to_idx = id_to_idx
        self._node_type_vocab = node_type_vocab
        self._node_type_idx = node_type_idx
        self._node_zh = node_zh
        self._node_en = node_en
        self._node_tier_idx = node_tier_idx
        self._rel_types = rel_types
        self._adj_offsets = adj_offsets
        self._adj_neighbors = adj_neighbors
        self._adj_rel_idx = adj_rel_idx
        self._adj_dir_out = adj_dir_out
        self._surface_to_idx = surface_to_idx
        self._edge_count = edge_count

    @classmethod
    def empty(cls) -> EntityGraph:
        return cls(
            entity_ids=(),
            id_to_idx={},
            node_type_vocab=(),
            node_type_idx=array("H"),
            node_zh=(),
            node_en=(),
            node_tier_idx=bytearray(),
            rel_types=(),
            adj_offsets=array("I", [0]),
            adj_neighbors=array("I"),
            adj_rel_idx=array("H"),
            adj_dir_out=bytearray(),
            surface_to_idx={},
            edge_count=0,
        )

    @classmethod
    def from_edges(
        cls,
        *,
        nodes: Iterable[EntityNode],
        edges: Iterable[tuple[str, str, str]],
        aliases: Iterable[tuple[str, str]] = (),
    ) -> EntityGraph:
        """Build an immutable CSR ``EntityGraph`` from in-memory nodes, edges, and aliases.

        ``edges`` yields ``(src_entity_id, relation_type, dst_entity_id)``.
        ``aliases`` yields ``(entity_id, surface)``.
        Only entities participating in at least one valid edge are retained so
        the resident footprint stays compact.
        """
        raw_nodes: dict[str, EntityNode] = {node.entity_id: node for node in nodes}
        if not raw_nodes:
            return cls.empty()

        # Assign compact temporary integer IDs to active nodes and relation types
        # without polluting global sys.intern or allocating per-edge 3-tuples.
        tmp_id_to_idx: dict[str, int] = {}
        tmp_ids: list[str] = []
        rel_to_tmp: dict[str, int] = {}
        tmp_rels: list[str] = []
        seen_directed: set[int] = set()
        edge_src = array("I")
        edge_dst = array("I")
        edge_rel = array("H")

        for raw_src, raw_rel, raw_dst in edges:
            if raw_src == raw_dst:
                continue
            src_node = raw_nodes.get(raw_src)
            if src_node is None:
                continue
            dst_node = raw_nodes.get(raw_dst)
            if dst_node is None:
                continue

            src_id = src_node.entity_id
            dst_id = dst_node.entity_id
            s_tmp = tmp_id_to_idx.get(src_id)
            if s_tmp is None:
                s_tmp = len(tmp_ids)
                tmp_id_to_idx[src_id] = s_tmp
                tmp_ids.append(src_id)
            d_tmp = tmp_id_to_idx.get(dst_id)
            if d_tmp is None:
                d_tmp = len(tmp_ids)
                tmp_id_to_idx[dst_id] = d_tmp
                tmp_ids.append(dst_id)
            r_tmp = rel_to_tmp.get(raw_rel)
            if r_tmp is None:
                r_tmp = len(tmp_rels)
                rel_to_tmp[raw_rel] = r_tmp
                tmp_rels.append(raw_rel)

            packed_edge = (s_tmp << 38) | (d_tmp << 16) | r_tmp
            if packed_edge in seen_directed:
                continue
            seen_directed.add(packed_edge)
            edge_src.append(s_tmp)
            edge_dst.append(d_tmp)
            edge_rel.append(r_tmp)

        edge_count = len(edge_src)
        if edge_count == 0:
            return cls.empty()

        del tmp_id_to_idx, rel_to_tmp, seen_directed

        entity_ids = tuple(sorted(tmp_ids))
        id_to_idx = {eid: idx for idx, eid in enumerate(entity_ids)}
        tmp_to_sorted_id = array("I", (id_to_idx[eid] for eid in tmp_ids))
        del tmp_ids

        rel_types = tuple(sorted(tmp_rels))
        rel_to_idx = {rel: idx for idx, rel in enumerate(rel_types)}
        tmp_to_sorted_rel = array("H", (rel_to_idx[rel] for rel in tmp_rels))
        del tmp_rels, rel_to_idx

        type_to_code: dict[str, int] = {}
        type_vocab: list[str] = []
        node_type_idx = array("H")
        node_zh_list: list[str] = []
        node_en_list: list[str] = []
        node_tier_idx = bytearray()
        for eid in entity_ids:
            node = raw_nodes[eid]
            etype = node.entity_type
            t_code = type_to_code.get(etype)
            if t_code is None:
                t_code = len(type_vocab)
                type_to_code[etype] = t_code
                type_vocab.append(etype)
            node_type_idx.append(t_code)
            node_zh_list.append(node.zh)
            node_en_list.append(node.en)
            node_tier_idx.append(_TRUST_TIER_TO_CODE.get(node.trust_tier, 1))
        node_type_vocab = tuple(type_vocab)
        node_zh = tuple(node_zh_list)
        node_en = tuple(node_en_list)
        del raw_nodes, type_to_code, type_vocab, node_zh_list, node_en_list

        # Build sorted per-node incidence lists packed as ints:
        # (neighbor_idx << 17) | (rel_idx << 1) | is_out
        # so sorting matches (neighbor_id, relation_type, direction) without
        # allocating per-edge Python tuples.
        inc: list[list[int]] = [[] for _ in range(len(entity_ids))]
        for pos in range(edge_count):
            s_idx = tmp_to_sorted_id[edge_src[pos]]
            d_idx = tmp_to_sorted_id[edge_dst[pos]]
            r_idx = tmp_to_sorted_rel[edge_rel[pos]]
            inc[s_idx].append((d_idx << 17) | (r_idx << 1) | 1)
            inc[d_idx].append((s_idx << 17) | (r_idx << 1) | 0)
        del edge_src, edge_dst, edge_rel, tmp_to_sorted_id, tmp_to_sorted_rel

        adj_offsets = array("I", [0])
        adj_neighbors = array("I")
        adj_rel_idx = array("H")
        adj_dir_out = bytearray()
        for items in inc:
            items.sort()
            for packed in items:
                adj_neighbors.append(packed >> 17)
                adj_rel_idx.append((packed >> 1) & 0xFFFF)
                adj_dir_out.append(packed & 1)
            adj_offsets.append(len(adj_neighbors))
        del inc

        # Compact surface -> entity index map (reusing int objects from id_to_idx).
        surface_to_idx: dict[str, int | tuple[int, ...]] = {}

        def _index_surface(idx: int, surface: str) -> None:
            norm = _normalized_anchor_surface(surface)
            if norm is None:
                return
            existing = surface_to_idx.get(norm)
            if existing is None:
                surface_to_idx[norm] = idx
            elif type(existing) is int:
                if existing != idx:
                    surface_to_idx[norm] = (
                        (existing, idx) if existing < idx else (idx, existing)
                    )
            else:
                assert isinstance(existing, tuple)
                if idx not in existing:
                    surface_to_idx[norm] = tuple(sorted((*existing, idx)))

        for idx, zh_surface, en_surface in zip(
            id_to_idx.values(), node_zh, node_en
        ):
            _index_surface(idx, zh_surface)
            _index_surface(idx, en_surface)
        for raw_eid, surface in aliases:
            idx_opt = id_to_idx.get(raw_eid)
            if idx_opt is not None:
                _index_surface(idx_opt, surface)

        return cls(
            entity_ids=entity_ids,
            id_to_idx=id_to_idx,
            node_type_vocab=node_type_vocab,
            node_type_idx=node_type_idx,
            node_zh=node_zh,
            node_en=node_en,
            node_tier_idx=node_tier_idx,
            rel_types=rel_types,
            adj_offsets=adj_offsets,
            adj_neighbors=adj_neighbors,
            adj_rel_idx=adj_rel_idx,
            adj_dir_out=adj_dir_out,
            surface_to_idx=surface_to_idx,
            edge_count=edge_count,
        )

    @classmethod
    def from_connection(cls, conn: sqlite3.Connection) -> EntityGraph:
        """Load the 1-hop relation graph from an open ``knowledge.db`` connection."""
        edge_rows = conn.execute(
            "SELECT DISTINCT src_entity_id, relation_type, dst_entity_id "
            "FROM kb_relations"
        ).fetchall()
        if not edge_rows:
            return cls.empty()

        edges: list[tuple[str, str, str]] = []
        active_ids: set[str] = set()
        for row in edge_rows:
            src = str(row[0])
            rel = str(row[1])
            dst = str(row[2])
            if src and dst and src != dst:
                edges.append((src, rel, dst))
                active_ids.add(src)
                active_ids.add(dst)

        if not active_ids:
            return cls.empty()

        ordered_ids = sorted(active_ids)
        nodes: list[EntityNode] = []
        aliases: list[tuple[str, str]] = []
        chunk_size = 400
        for start in range(0, len(ordered_ids), chunk_size):
            chunk = ordered_ids[start : start + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            entity_rows = conn.execute(
                f"SELECT entity_id, entity_type, zh, en, trust_tier "
                f"FROM kb_entities WHERE entity_id IN ({placeholders})",
                chunk,
            ).fetchall()
            for row in entity_rows:
                nodes.append(
                    EntityNode(
                        entity_id=str(row[0]),
                        entity_type=str(row[1]),
                        zh=str(row[2]),
                        en=str(row[3]),
                        trust_tier=_as_trust_tier(str(row[4])),
                    )
                )
            alias_rows = conn.execute(
                f"SELECT entity_id, alias_surface "
                f"FROM kb_aliases WHERE lock_eligible = 0 "
                f"AND trust_tier != 'community_curated' "
                f"AND alias_kind NOT LIKE '%\\_ctx' ESCAPE '\\' "
                f"AND entity_id IN ({placeholders})",
                chunk,
            ).fetchall()
            for row in alias_rows:
                aliases.append((str(row[0]), str(row[1])))

        return cls.from_edges(nodes=nodes, edges=edges, aliases=aliases)

    @classmethod
    def from_knowledge_db(cls, db_path: str | Path) -> EntityGraph:
        """Open ``knowledge.db`` strictly read-only and load its 1-hop graph."""
        path = Path(db_path)
        if not path.is_file():
            raise FileNotFoundError(f"knowledge database does not exist: {path}")
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        with closing(conn):
            conn.execute("PRAGMA query_only = ON;")
            return cls.from_connection(conn)

    def _node_at(self, idx: int) -> EntityNode:
        return EntityNode(
            entity_id=self._entity_ids[idx],
            entity_type=self._node_type_vocab[self._node_type_idx[idx]],
            zh=self._node_zh[idx],
            en=self._node_en[idx],
            trust_tier=_TRUST_TIER_VOCAB[self._node_tier_idx[idx]],
        )

    @property
    def node_count(self) -> int:
        return len(self._entity_ids)

    @property
    def edge_count(self) -> int:
        return self._edge_count

    def node(self, entity_id: str) -> EntityNode | None:
        idx = self._id_to_idx.get(entity_id)
        return None if idx is None else self._node_at(idx)

    def node_degree(self, entity_id: str) -> int:
        """Return O(1) total CSR incidence degree for ``entity_id``."""
        idx = self._id_to_idx.get(entity_id)
        if idx is None:
            return 0
        return int(self._adj_offsets[idx + 1] - self._adj_offsets[idx])

    def one_hop_edges(self, entity_id: str) -> tuple[RelationEdge, ...]:
        idx = self._id_to_idx.get(entity_id)
        if idx is None:
            return ()
        start = self._adj_offsets[idx]
        end = self._adj_offsets[idx + 1]
        return tuple(
            RelationEdge(
                neighbor_id=self._entity_ids[self._adj_neighbors[pos]],
                relation_type=self._rel_types[self._adj_rel_idx[pos]],
                direction="out" if self._adj_dir_out[pos] else "in",
            )
            for pos in range(start, end)
        )

    def one_hop_neighbors(
        self, entity_id: str
    ) -> tuple[tuple[EntityNode, RelationEdge], ...]:
        """Return deterministic ``(neighbor_node, edge)`` pairs 1 hop away."""
        idx = self._id_to_idx.get(entity_id)
        if idx is None:
            return ()
        start = self._adj_offsets[idx]
        end = self._adj_offsets[idx + 1]
        return tuple(
            (
                self._node_at(self._adj_neighbors[pos]),
                RelationEdge(
                    neighbor_id=self._entity_ids[self._adj_neighbors[pos]],
                    relation_type=self._rel_types[self._adj_rel_idx[pos]],
                    direction="out" if self._adj_dir_out[pos] else "in",
                ),
            )
            for pos in range(start, end)
        )

    def resolve_anchor_entity_ids(
        self,
        *,
        anchor_surfaces: Collection[str] = (),
        anchor_entity_ids: Collection[str] = (),
    ) -> frozenset[str]:
        """Resolve high-confidence anchor entity IDs participating in the graph.

        Single-character CJK surfaces and all-lowercase single Latin words are
        ignored as standalone anchors so everyday prose cannot seed 1-hop boosts.
        """
        if not self._entity_ids:
            return frozenset()
        resolved: set[str] = set()
        for eid in anchor_entity_ids:
            if eid in self._id_to_idx:
                resolved.add(eid)
        for surface in anchor_surfaces:
            norm = _normalized_anchor_surface(surface)
            if norm is None:
                continue
            mapped = self._surface_to_idx.get(norm)
            if mapped is None:
                continue
            if type(mapped) is int:
                resolved.add(self._entity_ids[mapped])
            else:
                assert isinstance(mapped, tuple)
                for idx in mapped:
                    resolved.add(self._entity_ids[idx])
        return frozenset(resolved)

    def connecting_anchors(
        self,
        candidate_entity_id: str,
        anchor_entity_ids: Collection[str],
    ) -> tuple[tuple[EntityNode, RelationEdge], ...]:
        """Return 1-hop edges connecting ``candidate_entity_id`` to ``anchor_entity_ids``."""
        if not anchor_entity_ids:
            return ()
        idx = self._id_to_idx.get(candidate_entity_id)
        if idx is None:
            return ()
        anchor_indices = {
            a_idx
            for eid in anchor_entity_ids
            if (a_idx := self._id_to_idx.get(eid)) is not None and a_idx != idx
        }
        if not anchor_indices:
            return ()
        start = self._adj_offsets[idx]
        end = self._adj_offsets[idx + 1]
        matched: list[tuple[EntityNode, RelationEdge]] = []
        seen_anchors: set[int] = set()
        for pos in range(start, end):
            nb_idx = self._adj_neighbors[pos]
            if nb_idx in anchor_indices and nb_idx not in seen_anchors:
                seen_anchors.add(nb_idx)
                matched.append(
                    (
                        self._node_at(nb_idx),
                        RelationEdge(
                            neighbor_id=self._entity_ids[nb_idx],
                            relation_type=self._rel_types[self._adj_rel_idx[pos]],
                            direction="out" if self._adj_dir_out[pos] else "in",
                        ),
                    )
                )
        return tuple(matched)

    def boost_candidates(
        self,
        text: str,
        candidates: Iterable[DomainKnowledgeCandidate],
        *,
        anchor_surfaces: Collection[str] = (),
        anchor_entity_ids: Collection[str] = (),
        boost_per_anchor: float = DEFAULT_GRAPH_BOOST_PER_ANCHOR,
        max_boost: float = DEFAULT_MAX_GRAPH_BOOST,
    ) -> GraphBoostOutcome:
        """Moderately boost candidates that have a 1-hop link to a high-confidence anchor.

        Guarantees:
        - Everyday sentences with no anchored entities trigger 0 boosts.
        - Ordinary-word single-character CJK occurrences (e.g. ``香椿炒蛋``) and
          lowercase ordinary single Latin words (e.g. ``encore``/``echo``/``tuner``)
          never seed graph anchors and are never boosted.
        - Every returned candidate retains ``lock_eligible=False``.
        """
        candidate_list = tuple(candidates)
        if (
            not text
            or not candidate_list
            or not self._entity_ids
            or boost_per_anchor <= 0.0
            or max_boost <= 0.0
        ):
            return GraphBoostOutcome(
                candidates=candidate_list,
                anchor_entity_ids=frozenset(),
                boosted_entity_ids=frozenset(),
                triggered_count=0,
            )

        derived_anchor_ids: set[str] = set(anchor_entity_ids)
        for candidate in candidate_list:
            if candidate.entity_id in self._id_to_idx and _is_high_confidence_candidate_anchor(
                text, candidate
            ):
                derived_anchor_ids.add(candidate.entity_id)

        resolved_anchors = self.resolve_anchor_entity_ids(
            anchor_surfaces=anchor_surfaces,
            anchor_entity_ids=derived_anchor_ids,
        )
        if not resolved_anchors:
            return GraphBoostOutcome(
                candidates=candidate_list,
                anchor_entity_ids=frozenset(),
                boosted_entity_ids=frozenset(),
                triggered_count=0,
            )

        boosted: list[DomainKnowledgeCandidate] = []
        boosted_ids: set[str] = set()
        triggered_count = 0

        for candidate in candidate_list:
            if candidate.lock_eligible is not False:
                continue
            if is_single_cjk_char(
                candidate.source_surface
            ) and not _has_non_ordinary_single_cjk_occurrence(
                text, candidate.source_surface
            ):
                boosted.append(candidate)
                continue
            if is_rejected_lowercase_single_latin_candidate(
                text, candidate, uncovered_spans=candidate.matched_source_spans
            ):
                boosted.append(candidate)
                continue

            links = self.connecting_anchors(candidate.entity_id, resolved_anchors)
            if not links:
                boosted.append(candidate)
                continue

            cand_deg = self.node_degree(candidate.entity_id)
            boost = 0.0
            for node, _edge in links:
                anchor_deg = self.node_degree(node.entity_id)
                eff_deg = max(anchor_deg, cand_deg)
                boost += float(boost_per_anchor) / math.log2(2 + max(0, eff_deg - 4))
            boost = min(boost, float(max_boost))
            anchor_labels = tuple(
                node.zh or node.en for node, _edge in links if (node.zh or node.en)
            )
            enriched_gloss = _append_relation_gloss(
                candidate.context_gloss, anchor_labels
            )
            boosted.append(
                replace(
                    candidate,
                    score=float(candidate.score) + boost,
                    context_gloss=enriched_gloss,
                    lock_eligible=False,
                )
            )
            boosted_ids.add(candidate.entity_id)
            triggered_count += 1

        return GraphBoostOutcome(
            candidates=tuple(boosted),
            anchor_entity_ids=resolved_anchors,
            boosted_entity_ids=frozenset(boosted_ids),
            triggered_count=triggered_count,
        )

    def _neighbor_source_surface(
        self,
        neighbor: EntityNode,
        anchor: DomainKnowledgeCandidate,
    ) -> str:
        """Pick a non-homograph surface label for a generated 1-hop neighbor."""
        if (
            neighbor.zh
            and not is_single_cjk_char(neighbor.zh)
            and not is_single_latin_word(neighbor.zh)
        ):
            return neighbor.zh
        if (
            neighbor.en
            and not is_single_cjk_char(neighbor.zh)
            and not is_single_latin_word(neighbor.en)
        ):
            return neighbor.en
        if anchor.source_surface and not is_single_cjk_char(anchor.source_surface):
            return anchor.source_surface
        return neighbor.zh or neighbor.en or neighbor.entity_id

    def generate_neighbor_candidates(
        self,
        text: str,
        candidates: Iterable[DomainKnowledgeCandidate],
        *,
        has_domain_context: bool | None = None,
        locked_surfaces: Collection[str] = (),
        reference_surfaces: Collection[str] = (),
        weapon_subtypes: Collection[str] | None = None,
        max_per_anchor: int = DEFAULT_NEIGHBOR_MAX_PER_ANCHOR,
        max_total: int = DEFAULT_NEIGHBOR_MAX_TOTAL,
        score_factor: float = DEFAULT_NEIGHBOR_SCORE_FACTOR,
    ) -> tuple[DomainKnowledgeCandidate, ...]:
        """Generate bounded 1-hop ``graph_neighbor`` candidates from Tier A anchors.

        Guarantees:
        - Seeds ONLY from high-confidence, domain-context-vetted Tier A exact
          ``official_authoritative`` anchors (0 triggers on everyday sentences).
        - Traverses strictly whitelisted functional / low-fanout directed edges
          (``skill_of``, ``chain_of``, ``passive_of``, upward ``child_of_area``,
          ``in_country`` with at-most-1 unique-parent fallback, and
          ``same_sonata_group``).
        - Every generated candidate carries ``retrieval_channel="graph_neighbor"``,
          ``evidence_tier="graph_neighbor"``, ``lock_eligible=False``,
          ``matched_source_spans=()``, ``graph_anchor_count >= 1``, and a score
          strictly below its seeding anchor.
        """
        candidate_list = tuple(candidates)
        if (
            not text
            or not candidate_list
            or not self._entity_ids
            or max_per_anchor <= 0
            or max_total <= 0
            or score_factor <= 0.0
        ):
            return ()

        domain_ctx = (
            bool(has_domain_context)
            if has_domain_context is not None
            else has_query_domain_context(
                text,
                candidate_list,
                locked_surfaces=locked_surfaces,
                reference_surfaces=reference_surfaces,
            )
        )

        active_weapon_subtypes = (
            frozenset(weapon_subtypes)
            if weapon_subtypes is not None
            else extract_weapon_subtype_cues(text)
        )
        # Only exact/graph_neighbor candidates suppress 1-hop generation; weak
        # partial_surface/gloss hits must not block functional 1-hop recovery
        # (e.g. prose_translation drops lowercase partial_surface hits).
        existing_direct_entity_ids = {
            cand.entity_id
            for cand in candidate_list
            if cand.evidence_tier in ("exact_surface", "exact_alias", "graph_neighbor")
        }
        ordered_candidates = sorted(
            candidate_list,
            key=lambda item: (
                -float(item.score),
                item.entity_id,
                item.source_surface,
            ),
        )

        seeding_anchors: list[DomainKnowledgeCandidate] = []
        seen_anchor_ids: set[str] = set()
        for cand in ordered_candidates:
            if cand.entity_id in seen_anchor_ids:
                continue
            if cand.lock_eligible is not False:
                continue
            if cand.evidence_tier not in ("exact_surface", "exact_alias"):
                continue
            if cand.trust_tier != "official_authoritative":
                continue
            if cand.entity_id not in self._id_to_idx:
                continue
            if not _is_high_confidence_candidate_anchor(text, cand):
                continue
            if (
                cand.requires_domain_context
                or is_homograph_risk_surface(cand.source_surface)
            ) and not domain_ctx:
                continue
            seen_anchor_ids.add(cand.entity_id)
            seeding_anchors.append(cand)

        if not seeding_anchors:
            return ()

        # Ensure inferred 1-hop neighbors never outrank directly matched exact
        # entities already present in the query.
        direct_exact_scores = [
            float(cand.score)
            for cand in candidate_list
            if cand.evidence_tier in ("exact_surface", "exact_alias")
            and not (
                (cand.requires_domain_context or is_homograph_risk_surface(cand.source_surface))
                and not domain_ctx
            )
        ]
        direct_score_ceiling = (
            min(direct_exact_scores) * 0.92 if direct_exact_scores else None
        )

        # neighbor_id -> [best_score, neighbor_node, anchor_ids, anchor_labels, primary_anchor]
        aggregated: dict[
            str,
            tuple[float, EntityNode, list[str], list[str], DomainKnowledgeCandidate],
        ] = {}

        for anchor in seeding_anchors:
            a_idx = self._id_to_idx[anchor.entity_id]
            a_type = self._node_type_vocab[self._node_type_idx[a_idx]]
            start = self._adj_offsets[a_idx]
            end = self._adj_offsets[a_idx + 1]

            best_prio_by_nb: dict[int, int] = {}
            has_direct_in_country = False
            parent_area_indices: list[int] = []

            for pos in range(start, end):
                nb_idx = self._adj_neighbors[pos]
                rel_type = self._rel_types[self._adj_rel_idx[pos]]
                direction: EdgeDirection = "out" if self._adj_dir_out[pos] else "in"
                nb_type = self._node_type_vocab[self._node_type_idx[nb_idx]]

                if a_type == "area" and direction == "out":
                    if rel_type == "in_country" and nb_type == "country":
                        has_direct_in_country = True
                    elif rel_type == "child_of_area" and nb_type == "area":
                        if nb_idx not in parent_area_indices:
                            parent_area_indices.append(nb_idx)

                prio = _NEIGHBOR_GENERATION_RULES.get(
                    (a_type, rel_type, direction, nb_type)
                )
                if prio is None:
                    continue
                nb_id = self._entity_ids[nb_idx]
                if nb_id == anchor.entity_id or nb_id in existing_direct_entity_ids:
                    continue
                if (
                    active_weapon_subtypes
                    and a_type == "weapon_passive"
                    and nb_type == "weapon"
                ):
                    nb_subtype = infer_weapon_subtype(
                        nb_id, self._node_zh[nb_idx], self._node_en[nb_idx]
                    )
                    if (
                        nb_subtype is not None
                        and nb_subtype not in active_weapon_subtypes
                    ):
                        continue
                prev_prio = best_prio_by_nb.get(nb_idx)
                if prev_prio is None or prio < prev_prio:
                    best_prio_by_nb[nb_idx] = prio

            # Fallback: if an area has no direct in_country edge, follow at most
            # 1 step via its unique child_of_area parent's outgoing in_country edge.
            if (
                a_type == "area"
                and not has_direct_in_country
                and len(parent_area_indices) == 1
            ):
                p_idx = parent_area_indices[0]
                p_start = self._adj_offsets[p_idx]
                p_end = self._adj_offsets[p_idx + 1]
                for p_pos in range(p_start, p_end):
                    if not self._adj_dir_out[p_pos]:
                        continue
                    if self._rel_types[self._adj_rel_idx[p_pos]] != "in_country":
                        continue
                    c_idx = self._adj_neighbors[p_pos]
                    if self._node_type_vocab[self._node_type_idx[c_idx]] != "country":
                        continue
                    c_id = self._entity_ids[c_idx]
                    if c_id == anchor.entity_id or c_id in existing_direct_entity_ids:
                        continue
                    prev_prio = best_prio_by_nb.get(c_idx)
                    if prev_prio is None or 1 < prev_prio:
                        best_prio_by_nb[c_idx] = 1

            selected_nb = sorted(
                best_prio_by_nb.items(),
                key=lambda item: (item[1], self._entity_ids[item[0]]),
            )[:max_per_anchor]

            anchor_label = anchor.zh or anchor.en or anchor.source_surface
            cand_score = float(anchor.score) * float(score_factor)
            if direct_score_ceiling is not None:
                cand_score = min(cand_score, direct_score_ceiling)
            for nb_idx, _prio in selected_nb:
                nb_id = self._entity_ids[nb_idx]
                existing = aggregated.get(nb_id)
                if existing is None:
                    nb_node = self._node_at(nb_idx)
                    aggregated[nb_id] = (
                        cand_score,
                        nb_node,
                        [anchor.entity_id],
                        [anchor_label] if anchor_label else [],
                        anchor,
                    )
                else:
                    prev_score, nb_node, a_ids, a_labels, primary_anchor = existing
                    if anchor.entity_id not in a_ids:
                        a_ids.append(anchor.entity_id)
                    if anchor_label and anchor_label not in a_labels:
                        a_labels.append(anchor_label)
                    if cand_score > prev_score:
                        aggregated[nb_id] = (
                            cand_score,
                            nb_node,
                            a_ids,
                            a_labels,
                            anchor,
                        )

        if not aggregated:
            return ()

        ordered_neighbors = sorted(
            aggregated.values(),
            key=lambda item: (-item[0], item[1].entity_id),
        )[:max_total]

        generated: list[DomainKnowledgeCandidate] = []
        for best_score, nb_node, a_ids, a_labels, primary_anchor in ordered_neighbors:
            source_surface = self._neighbor_source_surface(nb_node, primary_anchor)
            gloss = _append_relation_gloss("", tuple(a_labels))
            generated.append(
                DomainKnowledgeCandidate(
                    entity_id=nb_node.entity_id,
                    source_surface=source_surface,
                    zh=nb_node.zh,
                    en=nb_node.en,
                    entity_type=nb_node.entity_type,
                    trust_tier=nb_node.trust_tier,
                    retrieval_channel="graph_neighbor",
                    score=best_score,
                    context_gloss=gloss,
                    lock_eligible=False,
                    matched_source_spans=(),
                    evidence_tier="graph_neighbor",
                    surface_coverage=0.0,
                    matched_char_len=0,
                    matched_probe_count=0,
                    graph_anchor_count=max(1, len(a_ids)),
                    requires_domain_context=False,
                )
            )
        return tuple(generated)
