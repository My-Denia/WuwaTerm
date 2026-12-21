"""Deterministic, offline accuracy regression gates for term mapping, pinyin matching, and knowledge admission."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests._product_test_helpers import enable_llm_env
from wuwaterm.application import (
    KIND_EXACT,
    KIND_FUZZY,
    KIND_LLM,
    TranslationJob,
    build_term_service,
    build_translator,
    fuzzy_dictionary_answer,
    translate_request_async,
)
from wuwaterm.data_source import SourceProvenance
from wuwaterm.db import connect, initialize, insert_records
from wuwaterm.domain_knowledge import (
    DomainKnowledgeCandidate,
    evaluate_knowledge_admission,
    prepare_prompt_domain_knowledge_candidates,
)
from wuwaterm.knowledge_builder import (
    AliasSpec,
    EntitySpec,
    RelationSpec,
    create_knowledge_database,
    enforce_alias_domain_context_kind,
    load_curated_aliases,
)
from wuwaterm.knowledge_db import KnowledgeBaseReader, compute_terms_db_revision
from wuwaterm.lookup import TermService
from wuwaterm.models import TermRecord

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

# Standard TermRecord categories accepted by initialize/insert_records.
_STANDARD_TERM_CATEGORIES = frozenset(
    {
        "core_term",
        "resonator",
        "weapon",
        "echo",
        "skill",
        "sonata_fetter",
        "location",
        "item",
        "speaker",
    }
)

# Explicit per-case exclusions for rag-player-queries-v1.json (120) and -v2.json (200).
# Every excluded case is genuinely model-dependent offline and is accounted for here so
# len(asserted) + len(excluded) == 320; nothing is silently weakened or dropped.
_RAG_QUERY_EXCLUSIONS: dict[tuple[str, str], str] = {
    # All 20 v1 indirect_description cases describe entities via lore/kit riddles without
    # naming the target surface or alias; resolving them requires semantic/LLM inference.
    **{
        ("v1", f"id-{idx:02d}"): "indirect_description riddle without entity surface/alias (model-dependent)"
        for idx in range(1, 21)
    },
    # All 25 v2 indirect_description cases describe entities via lore/kit riddles without
    # naming the target surface or alias; resolving them requires semantic/LLM inference.
    **{
        ("v2", f"id-{idx:02d}"): "indirect_description riddle without entity surface/alias (model-dependent)"
        for idx in range(1, 26)
    },
    # Three nickname_slang cases whose offline lexical cues cannot bridge the gap without an LLM:
    ("v1", "ns-20"): "Carte/Fleur are _ctx-gated aliases and sentence has no offline WuWa domain cue",
    ("v2", "ns-14"): "Moonlit is _ctx-gated and bare 'Outro' alone lacks offline domain context",
    ("v2", "ns-16"): "'此间两件套' splits derived alias '此间套' with '两件套' inserted inside",
    # Four ambiguous_shorthand_disambiguation cases requiring unpinned surface/semantic cues:
    ("v2", "amb-02"): "'雾隐阁下层' omits middot in '雾隐阁·下层', colliding with sibling 门厅",
    ("v2", "amb-11"): "'气动形态的漂泊者' does not name '漂泊者·气动' and other entities fill top-K",
    ("v2", "amb-22"): "resolving 'Fleurdelys was the old name ... not the boss' requires gloss + negation",
    ("v2", "amb-25"): "English spelled-out 'five-piece' is not parsed as a 5pc disambiguation cue",
    # One homograph case whose surface ('战队') is an un-gated official term without homograph rule:
    ("v2", "hw-06"): "'战队' (term:850155) is not in is_homograph_risk_surface; esports context is model-dependent",
    # One hard_negative_unanswerable case whose query hits role_tag:3 via gloss-only FTS5
    # ('energy regeneration' inside Concerto Efficiency gloss) in standalone reader.query();
    # #429 drops gloss-only hits in the prose path (domain_knowledge.py:1043-1045).
    ("v2", "hn-21"): "gloss-only hit on role_tag:3 ('Energy Regen') in standalone reader.query(); prose path drops it (#429)",
}

# Cases where standalone reader.query() retrieves the expected entity via a tier that
# #429 intentionally rejects in the prose translation path (prepare_prompt_domain_knowledge_candidates).
_PROSE_PATH_TIGHTENED_EXPECTATIONS: dict[tuple[str, str], tuple[str, ...]] = {
    # v2:ns-17 admitted partial_surface ('Celestial' single cap word) only; 'Celestial' is not in curated_aliases.json:2238-2263, so #429 drops sonata_fetter:10 in prose (domain_knowledge.py:1007-1013).
    ("v2", "ns-17"): ("element:5",),
    # v2:ns-18 admitted partial_surface ('Lingering' single cap word) + gloss hits only; 'Lingering' is not in curated_aliases.json:2841-2890, so #429 drops all in prose (domain_knowledge.py:1007-1013, 1043-1045).
    ("v2", "ns-18"): (),
    # v2:amb-16 admitted partial_surface ('Voyager sword': 1 cap word 'Voyager' + lowercase 'sword') only; #429 drops weapon:21020043 in prose (domain_knowledge.py:1007-1013).
    ("v2", "amb-16"): (),
    # v2:amb-20 admitted partial_surface ('Moonlit' single cap word; _ctx exact_alias lacks cue) only; #429 drops sonata_fetter:16 in prose (domain_knowledge.py:1007-1013).
    ("v2", "amb-20"): (),
    # v1:er-16 admitted partial_surface/graph_neighbor evidence only; the
    # translation-prompt gate now keeps exact surface/alias evidence, so no
    # candidate reaches the prompt while standalone retrieval still ranks them.
    ("v1", "er-16"): (),
    # v1:ns-18 relies only on the cross-game role marker 'sub-DPS' to authorize
    # _ctx-gated aliases (Heron, Bell Turtle); the prompt-local gate excludes
    # cross-game Latin markers while standalone retrieval keeps them.
    ("v1", "ns-18"): (),
    # v2:amb-10 keeps only exact evidence after the exact-only prompt gate
    # (element:5, role_tag:28); the expected resonator:1501 came from a
    # non-exact tier that standalone retrieval still ranks.
    ("v2", "amb-10"): ("element:5", "role_tag:28"),
    # v2:amb-12 keeps only exact weapon_passive evidence after the exact-only
    # prompt gate; the expected weapon:21010043 came from a non-exact tier.
    ("v2", "amb-12"): ("weapon_reson:21010043", "weapon_reson:21020043"),
    # v2:amb-21 keeps only exact weapon_passive evidence after the exact-only
    # prompt gate; the expected weapon:21010043 came from a non-exact tier.
    ("v2", "amb-21"): ("weapon_reson:21010043",),
    # v2:er-01 keeps only exact evidence after the exact-only prompt gate.
    ("v2", "er-01"): ("element:5", "skill:1002002"),
    # v2:er-02 keeps only exact evidence after the exact-only prompt gate.
    ("v2", "er-02"): ("element:2", "skill:1002102"),
    # v2:er-03 keeps only exact evidence after the exact-only prompt gate.
    ("v2", "er-03"): ("weapon_reson:21040014", "skill:1001303"),
    # Remaining entity_relation cases whose expected entity came from a
    # non-exact tier: the exact-only prompt gate keeps only exact
    # surface/alias evidence, while standalone retrieval still ranks it.
    ("v2", "er-04"): ('element:4', 'skill:1003502'),
    ("v2", "er-05"): ('element:5', 'skill:1003307'),
    ("v2", "er-06"): ('element:4', 'resonant_chain:211'),
    ("v2", "er-07"): ('element:3', 'resonant_chain:81'),
    ("v2", "er-08"): ('element:2', 'resonant_chain:175'),
    ("v2", "er-09"): ('weapon_reson:21030016',),
    ("v2", "er-10"): ('weapon_reson:21020026',),
    ("v2", "er-13"): ('skill:1002001',),
    ("v2", "er-14"): ('skill:1002101',),
    ("v2", "er-15"): ('skill:1002502',),
    ("v2", "er-16"): ('skill:1003305',),
    ("v2", "er-17"): ('resonant_chain:73',),
    ("v2", "er-18"): ('resonant_chain:80',),
    ("v2", "er-19"): ('resonant_chain:177',),
    ("v2", "er-20"): ('weapon_reson:21020016',),
    ("v2", "er-21"): ('weapon_reson:21010056',),
    ("v2", "er-22"): ('weapon_reson:21030056',),
}

# Disambiguation cases upgraded to strict zero-forbidden + positive-recall across
# standalone, prompt-admission, and prose_translation=True paths.
_STRICT_ZERO_FORBIDDEN_AMB_CASES: frozenset[tuple[str, str]] = frozenset(
    {
        ("v2", "amb-12"),
        ("v2", "amb-15"),
        ("v2", "amb-21"),
    }
)

# Five entity_relation negative-choice queries ('Is X in A or B?') literally quote the wrong
# option B verbatim in forbidden_entity_ids; retrieving the true answer A is deterministic
# offline, while ruling out the quoted distractor B from syntax is model-dependent.
_FORBIDDEN_CHOICE_EXCLUSIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("v1", "er-06"),
        ("v1", "er-18"),
        ("v2", "er-12"),
        ("v2", "er-23"),
        ("v2", "er-25"),
    }
)


# Ten relevance-3 entities inside multi-entity cases that are genuinely unreachable
# by offline lexical matching (alternate-gender Rover duplicate 1605 when 1604 hits,
# single-char CJK '角' on monster:340000090, or un-aliased weapon shorthands);
# the primary hit on the remaining entity in those cases is still asserted.
_SECONDARY_REL3_EXCLUSIONS: dict[tuple[str, str], frozenset[str]] = {
    ("v1", "ns-10"): frozenset({"resonator:1605"}),
    ("v1", "ns-14"): frozenset({"resonator:1605"}),
    ("v1", "ns-19"): frozenset({"area:14"}),
    ("v1", "cs-02"): frozenset({"monster:340000090"}),
    ("v1", "er-16"): frozenset({"resonator:1404"}),
    ("v2", "ns-08"): frozenset({"sonata_fetter:155"}),
    ("v2", "ns-21"): frozenset({"weapon:21010026"}),
    ("v2", "ns-23"): frozenset({"weapon:21040056"}),
    ("v2", "ns-24"): frozenset({"weapon:21010094"}),
    ("v2", "ns-25"): frozenset({"weapon:21020016"}),
}


@dataclass
class _RagGateContext:
    terms_db: Path
    kb_db: Path
    terms_rev: str
    records: list[TermRecord]


def _load_json(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def rag_gate_env(tmp_path_factory: pytest.TempPathFactory) -> _RagGateContext:
    root = tmp_path_factory.mktemp("rag_accuracy_gate")
    corpus = _load_json("rag-player-queries-corpus.json")

    entities = [
        EntitySpec(
            entity_id=str(row["entity_id"]),
            entity_type=str(row["entity_type"]),
            source_file="fixture.json",
            source_id=str(row["source_id"]),
            zh=str(row["zh"]),
            en=str(row["en"]),
            trust_tier=str(row["trust_tier"]),
            context_gloss=str(row["context_gloss"]),
        )
        for row in corpus["entities"]
    ]
    entity_ids = {e.entity_id for e in entities}

    aliases = [
        AliasSpec(
            entity_id=str(row["entity_id"]),
            alias_surface=str(row["alias_surface"]),
            lang=str(row["lang"]),
            alias_kind=str(row["alias_kind"]),
            trust_tier=str(row["trust_tier"]),
        )
        for row in corpus["aliases"]
    ]
    for curated in load_curated_aliases():
        if curated.entity_id in entity_ids:
            aliases.append(
                AliasSpec(
                    entity_id=curated.entity_id,
                    alias_surface=curated.alias_surface,
                    lang=curated.lang,
                    alias_kind=enforce_alias_domain_context_kind(
                        curated.alias_surface, curated.alias_kind
                    ),
                    trust_tier="community_curated",
                )
            )

    relations = [
        RelationSpec(
            src_entity_id=str(row["src_entity_id"]),
            relation_type=str(row["relation_type"]),
            dst_entity_id=str(row["dst_entity_id"]),
            source_file="fixture.json",
            evidence_key=str(row["evidence_key"]),
        )
        for row in corpus["relations"]
    ]

    records = [
        TermRecord(
            category=(
                e.entity_type if e.entity_type in _STANDARD_TERM_CATEGORIES else "item"
            ),
            source_file="fixture.json",
            source_id=e.source_id or e.entity_id,
            text_key=e.entity_id,
            zh=e.zh,
            en=e.en,
        )
        for e in entities
        if e.zh and e.en
    ]

    terms_db = root / "terms.db"
    with connect(terms_db) as conn:
        initialize(conn)
        insert_records(conn, records)

    terms_rev = compute_terms_db_revision(terms_db)
    kb_db = root / "knowledge.db"
    provenance = SourceProvenance(
        profile="arikatsu",
        repo_url="https://example.invalid/wutheringdata.git",
        commit=str(corpus["source_commit"]),
        game_version="3.7.0",
        resource_version="3.7.8",
        changelist="8975829",
    )
    create_knowledge_database(
        kb_db,
        entities=entities,
        aliases=aliases,
        contexts=(),
        relations=relations,
        terms_db_revision=terms_rev,
        source_provenance=provenance,
        terms_db_path=terms_db,
    )
    return _RagGateContext(
        terms_db=terms_db,
        kb_db=kb_db,
        terms_rev=terms_rev,
        records=records,
    )


def test_rag_player_queries_dictionary_exact_lookup_gate(
    rag_gate_env: _RagGateContext,
) -> None:
    """Every unambiguous official term in the v1/v2 corpus resolves exactly both ways."""
    zh_counts: dict[str, int] = {}
    en_counts: dict[str, int] = {}
    for rec in rag_gate_env.records:
        zh_counts[rec.zh.casefold()] = zh_counts.get(rec.zh.casefold(), 0) + 1
        en_counts[rec.en.casefold()] = en_counts.get(rec.en.casefold(), 0) + 1

    service = TermService(rag_gate_env.terms_db)
    try:
        checked_zh = 0
        checked_en = 0
        for rec in rag_gate_env.records:
            if zh_counts[rec.zh.casefold()] == 1:
                checked_zh += 1
                res = service.lookup(rec.zh)
                assert res.exact is True and res.best is not None, (
                    f"[term-mapping] exact zh->en lookup missed for {rec.text_key} ({rec.zh!r}): {res}"
                )
                assert res.best.entry.en == rec.en, (
                    f"[term-mapping] zh->en mismatch for {rec.text_key} ({rec.zh!r}): "
                    f"expected {rec.en!r}, got {res.best.entry.en!r}"
                )
            if en_counts[rec.en.casefold()] == 1:
                checked_en += 1
                res = service.lookup(rec.en)
                assert res.exact is True and res.best is not None, (
                    f"[term-mapping] exact en->zh lookup missed for {rec.text_key} ({rec.en!r}): {res}"
                )
                assert res.best.entry.zh == rec.zh, (
                    f"[term-mapping] en->zh mismatch for {rec.text_key} ({rec.en!r}): "
                    f"expected {rec.zh!r}, got {res.best.entry.zh!r}"
                )
        assert checked_zh >= 250 and checked_en >= 250
    finally:
        service.close()


def test_rag_player_queries_offline_accuracy_gate(
    rag_gate_env: _RagGateContext,
) -> None:
    """Assert deterministic offline outcomes across all 320 cases in rag-player-queries-v1/v2."""
    v1_cases = _load_json("rag-player-queries-v1.json")["cases"]
    v2_cases = _load_json("rag-player-queries-v2.json")["cases"]
    assert len(v1_cases) == 120 and len(v2_cases) == 200

    all_cases: list[tuple[str, dict[str, Any]]] = [
        *[("v1", case) for case in v1_cases],
        *[("v2", case) for case in v2_cases],
    ]
    asserted_count = 0
    excluded_count = 0

    with KnowledgeBaseReader(
        rag_gate_env.kb_db, expected_terms_db_revision=rag_gate_env.terms_rev
    ) as reader:
        for dataset_tag, case in all_cases:
            case_id = str(case["id"])
            category = str(case["category"])
            query = str(case["query"])
            key = (dataset_tag, case_id)

            if key in _RAG_QUERY_EXCLUSIONS:
                excluded_count += 1
                continue

            asserted_count += 1
            raw_cands = reader.query(query, max_candidates=10)
            prompt_cands = prepare_prompt_domain_knowledge_candidates(query, raw_cands)
            ranked_ids = [c.entity_id for c in raw_cands]
            ranked_set = set(ranked_ids)
            prompt_ids = [c.entity_id for c in prompt_cands]
            prompt_set = set(prompt_ids)
            expected_ids = [str(eid) for eid in case["expected_entity_ids"]]
            forbidden_ids = [str(eid) for eid in case.get("forbidden_entity_ids", [])]

            if case["answerable"]:
                assert set(expected_ids) & ranked_set, (
                    f"[term-mapping/knowledge-admission] {dataset_tag}:{case_id} ({category}) "
                    f"missed all expected entities {expected_ids}; got {ranked_ids} for {query!r}"
                )
                if key in _PROSE_PATH_TIGHTENED_EXPECTATIONS:
                    expected_prose_ids = list(_PROSE_PATH_TIGHTENED_EXPECTATIONS[key])
                    assert prompt_ids == expected_prose_ids, (
                        f"[knowledge-admission] {dataset_tag}:{case_id} ({category}) expected tightened "
                        f"prose admission {expected_prose_ids}; got {prompt_ids}"
                    )
                else:
                    assert set(expected_ids) & prompt_set, (
                        f"[knowledge-admission] {dataset_tag}:{case_id} ({category}) dropped all "
                        f"expected entities {expected_ids} at prompt admission; got {prompt_ids}"
                    )
                # Under expanded scalar budget, every deterministic relevance-3 entity
                # (e.g. a curated nickname alongside an official weapon) must resolve.
                rel3_required = {
                    str(eid)
                    for eid, score in case.get("relevance", {}).items()
                    if score == 3
                } - _SECONDARY_REL3_EXCLUSIONS.get(key, frozenset())
                if rel3_required:
                    wide_ids = {
                        c.entity_id
                        for c in reader.query(query, max_candidates=10, max_scalars=2000)
                    }
                    missing_rel3 = sorted(rel3_required - wide_ids)
                    assert not missing_rel3, (
                        f"[term-mapping/knowledge-admission] {dataset_tag}:{case_id} ({category}) "
                        f"missed primary relevance-3 entities {missing_rel3}; got {sorted(wide_ids)} "
                        f"for {query!r}"
                    )
                if key in _STRICT_ZERO_FORBIDDEN_AMB_CASES:
                    prose_cands = reader.query(
                        query, max_candidates=10, prose_translation=True
                    )
                    prose_set = {c.entity_id for c in prose_cands}
                    for stage_name, stage_set in (
                        ("standalone", ranked_set),
                        ("prompt", prompt_set),
                        ("prose_translation=True", prose_set),
                    ):
                        # The prompt stage honours the exact-only admission
                        # record above; retrieval stages keep the full set.
                        stage_expected = (
                            set(_PROSE_PATH_TIGHTENED_EXPECTATIONS[key])
                            if stage_name == "prompt"
                            and key in _PROSE_PATH_TIGHTENED_EXPECTATIONS
                            else set(expected_ids)
                        )
                        missing_exp = sorted(stage_expected - stage_set)
                        assert not missing_exp, (
                            f"[knowledge-admission] {dataset_tag}:{case_id} ({stage_name}) "
                            f"missed expected entities {missing_exp}; got {sorted(stage_set)} for {query!r}"
                        )
                        leaked_forb = sorted(set(forbidden_ids) & stage_set)
                        assert not leaked_forb, (
                            f"[knowledge-admission] {dataset_tag}:{case_id} ({stage_name}) "
                            f"injected forbidden entities {leaked_forb}; got {sorted(stage_set)} for {query!r}"
                        )
                elif category == "ambiguous_shorthand_disambiguation" and forbidden_ids:
                    exp_positions = [
                        ranked_ids.index(eid) for eid in expected_ids if eid in ranked_set
                    ]
                    best_exp_idx = min(exp_positions)
                    for forb_id in forbidden_ids:
                        if forb_id in ranked_set:
                            forb_idx = ranked_ids.index(forb_id)
                            assert best_exp_idx < forb_idx, (
                                f"[knowledge-admission] {dataset_tag}:{case_id} ({category}) "
                                f"ranked forbidden sibling {forb_id}@{forb_idx} ahead of expected "
                                f"{expected_ids}@{best_exp_idx}: {ranked_ids}"
                            )
                elif forbidden_ids and key not in _FORBIDDEN_CHOICE_EXCLUSIONS:
                    leaked = sorted(set(forbidden_ids) & prompt_set)
                    assert not leaked, (
                        f"[knowledge-admission] {dataset_tag}:{case_id} ({category}) "
                        f"admitted forbidden entities {leaked} for {query!r}"
                    )
            else:
                assert not ranked_ids, (
                    f"[knowledge-admission] {dataset_tag}:{case_id} ({category}) false hit "
                    f"on unanswerable/homograph query {query!r}: {ranked_ids}"
                )
                assert not prompt_ids, (
                    f"[knowledge-admission] {dataset_tag}:{case_id} ({category}) false prompt "
                    f"injection on unanswerable/homograph query {query!r}: {prompt_ids}"
                )
                leaked = sorted(set(forbidden_ids) & (ranked_set | prompt_set))
                assert not leaked, (
                    f"[knowledge-admission] {dataset_tag}:{case_id} ({category}) matched "
                    f"forbidden homograph entities {leaked} for {query!r}"
                )

        # Short non-prefixed variant of amb-15 ("Square in Startorch Academy"):
        # exact_surface + graph_anchor_count>=1 on area:36170 must dominate and
        # suppress unanchored partial_surface sibling area:1692 on the same span.
        short_square_ids = {
            c.entity_id
            for c in reader.query("Square in Startorch Academy", max_candidates=10)
        }
        assert "area:36170" in short_square_ids
        assert "area:1692" not in short_square_ids

    assert excluded_count == len(_RAG_QUERY_EXCLUSIONS)
    assert asserted_count + excluded_count == 320


def test_pinyin_anti_hijack_regression_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pin PR #427: common English words cannot hijack via pinyin while valid pinyin & EN terms hold."""
    fixture = _load_json("pinyin-anti-hijack-cases.json")
    db_path = tmp_path / "pinyin_anti_hijack.db"

    records = [
        TermRecord(
            category=str(row["category"]),
            source_file="fixture.json",
            source_id=str(row["source_id"]),
            text_key=f"hijack_{row['source_id']}",
            zh=str(row["zh"]),
            en=str(row["en"]),
        )
        for row in fixture["terms"]
    ]
    legacy = fixture["legacy_ascii_pinyin_row"]

    with connect(db_path) as conn:
        initialize(conn)
        insert_records(conn, records)
        conn.execute(
            "INSERT INTO terms(category, source_file, source_id, text_key, zh, en, zh_norm, en_norm, pinyin, pinyin_abbrev, priority) "
            "VALUES (?, 'Legacy.json', ?, 'legacy_sigma', ?, ?, ?, ?, ?, ?, 8)",
            (
                str(legacy["category"]),
                str(legacy["source_id"]),
                str(legacy["zh"]),
                str(legacy["en"]),
                str(legacy["zh"]).casefold(),
                str(legacy["en"]).casefold(),
                str(legacy["stale_pinyin"]),
                str(legacy["stale_pinyin_abbrev"]),
            ),
        )
        conn.commit()

    pinyin_reasons = {"pinyin", "pinyin-abbrev", "pinyin-prefix", "pinyin-substring"}
    service = build_term_service(db_path)
    translator = build_translator(db_path)
    llm_calls: list[str] = []

    enable_llm_env(monkeypatch)

    async def fake_llm(
        locked_text: str,
        locks: Any,
        html_mode: bool = False,
        to_chinese: bool = False,
        timeout_seconds: float = 30.0,
        transport: Any = None,
        references: Any = (),
    ) -> str:
        llm_calls.append(locked_text)
        return f"llm:{locked_text}"

    monkeypatch.setattr("wuwaterm.sentence._call_llm_async", fake_llm)

    try:
        # 1. Lookup and fuzzy-answer boundary for all blocked common English words.
        for word in fixture["blocked_common_words"]:
            res = service.lookup(word, limit=5)
            assert res.exact is False, (
                f"[pinyin-matching] common word {word!r} (pinyin-anti-hijack-cases.json) "
                f"unexpectedly matched as exact: {res.best}"
            )
            for cand in res.candidates:
                assert cand.reason not in pinyin_reasons, (
                    f"[pinyin-matching] common word {word!r} (pinyin-anti-hijack-cases.json) "
                    f"hijacked via {cand.reason!r} to {cand.entry.zh!r}"
                )
            answered = fuzzy_dictionary_answer(service, word, to_chinese=True)
            assert answered is None, (
                f"[pinyin-matching] fuzzy_dictionary_answer({word!r}) hijacked to {answered!r}"
            )

        # 2. Application-layer translation path for the high-risk hijacked words.
        for word in ("yes", "hand", "want", "data", "at"):
            outcome = asyncio.run(
                translate_request_async(service, translator, TranslationJob(text=word))
            )
            assert outcome.kind == KIND_LLM and outcome.text == f"llm:{word}", (
                f"[pinyin-matching] translate({word!r}) hijacked to {outcome!r} instead of KIND_LLM"
            )
        assert len(llm_calls) == 5

        # 3. Positive controls: valid full pinyin and 5+ char valid pinyin prefixes.
        llm_calls.clear()
        for item in fixture["expected_pinyin"]:
            query = str(item["query"])
            expected_zh = str(item["zh"])
            expected_reason = str(item["reason"])
            res = service.lookup(query)
            assert res.best is not None, (
                f"[pinyin-matching] valid pinyin query {query!r} returned no match"
            )
            assert (res.best.entry.zh, res.best.reason) == (expected_zh, expected_reason), (
                f"[pinyin-matching] valid pinyin query {query!r} expected "
                f"({expected_zh!r}, {expected_reason!r}), got ({res.best.entry.zh!r}, {res.best.reason!r})"
            )
            outcome = asyncio.run(
                translate_request_async(service, translator, TranslationJob(text=query))
            )
            assert (outcome.kind, outcome.text) == (KIND_FUZZY, expected_zh), (
                f"[pinyin-matching] translate({query!r}) expected (KIND_FUZZY, {expected_zh!r}), "
                f"got ({outcome.kind!r}, {outcome.text!r})"
            )

        # 4. Positive controls: real English game terms still resolve exactly.
        for item in fixture["expected_exact_en"]:
            query = str(item["query"])
            expected_zh = str(item["zh"])
            res = service.lookup(query)
            assert res.exact is True and res.best is not None, (
                f"[term-mapping] exact English term {query!r} missed exact lookup"
            )
            assert res.best.entry.zh == expected_zh, (
                f"[term-mapping] exact English term {query!r} expected {expected_zh!r}, "
                f"got {res.best.entry.zh!r}"
            )
            outcome = asyncio.run(
                translate_request_async(service, translator, TranslationJob(text=query))
            )
            assert (outcome.kind, outcome.text) == (KIND_EXACT, expected_zh), (
                f"[term-mapping] translate({query!r}) expected (KIND_EXACT, {expected_zh!r}), "
                f"got ({outcome.kind!r}, {outcome.text!r})"
            )
        assert not llm_calls
    finally:
        translator.close_knowledge_reader()
        service.close()


def test_prose_knowledge_admission_regression_gate(tmp_path: Path) -> None:
    """Pin prose knowledge admission (#429): reject gloss-only & single-capitalized partial hits while keeping real prose/short queries."""
    entities = (
        EntitySpec("sonata_fetter:14", "sonata_fetter", "fixture.json", "14", "隐世回光", "Rejuvenating Glow", "official_authoritative"),
        # Matches real 3.8 DB behavior (tests/test_knowledge_base.py:2175): bare 'Rejuv' matches
        # Rejuvinate via partial_surface while curated alias Rejuv->sonata_fetter:14 is _ctx-gated.
        EntitySpec("weapon_reson:21040023", "weapon_passive", "fixture.json", "21040023", "愈合", "Rejuvinate", "official_authoritative"),
        EntitySpec("term:850003", "term", "fixture.json", "850003", "无音区", "Tacet Field", "official_authoritative"),
        EntitySpec("area:1301", "area", "fixture.json", "1301", "逆境深塔", "Tower of Adversity", "official_authoritative"),
        EntitySpec("term:waking_moon", "term", "fixture.json", "wm1", "朝月会", "Waking Moon Festival", "official_authoritative"),
        EntitySpec("area:simulacrum_mz", "area", "fixture.json", "mz1", "梦枢天罗", "Simulacrum Nexus of Mengzhou", "official_authoritative"),
        EntitySpec("monster:skywatch", "monster", "fixture.json", "sw1", "幻象·巡天枪兵", "Phantom: Skywatch Lancer", "official_authoritative"),
        EntitySpec("monster:smolder", "monster", "fixture.json", "sm1", "幻象·炽烬", "Phantom: Smolder", "official_authoritative"),
        EntitySpec("term:gloss_noise", "term", "fixture.json", "gn1", "共鸣干扰", "Resonance Interference", "official_authoritative", "Announcement prose referencing festival lanterns and combat."),
        EntitySpec("term:single_cap", "term", "fixture.json", "sc1", "天罗试炼", "Mengzhou Trial", "official_authoritative"),
    )
    aliases = (
        AliasSpec("sonata_fetter:14", "Rejuv", "en", "community_abbrev_ctx", "community_curated"),
        AliasSpec("sonata_fetter:14", "Rejuvenating", "en", "derived_short_ctx", "official_derived"),
        AliasSpec("term:850003", "Tacet", "en", "derived_short_ctx", "official_derived"),
        AliasSpec("area:1301", "深塔", "zh", "community_slang_ctx", "community_curated"),
    )
    terms_db = tmp_path / "terms.db"
    with connect(terms_db) as conn:
        initialize(conn)
        insert_records(
            conn,
            [TermRecord("core_term", "fixture.json", "echo", "echo", "声骸", "Echo")],
        )
    rev = compute_terms_db_revision(terms_db)
    kb_db = tmp_path / "knowledge.db"
    create_knowledge_database(
        kb_db,
        entities=entities,
        aliases=aliases,
        contexts=(),
        relations=(),
        terms_db_revision=rev,
        source_provenance=SourceProvenance(
            profile="arikatsu",
            repo_url="https://example.invalid/wutheringdata.git",
            commit="9218d612ad815e398e064e577e42aaf878899968",
            game_version="3.7.0",
            resource_version="3.7.8",
            changelist="8975829",
        ),
        terms_db_path=terms_db,
    )

    prose_text = (
        "During the Waking Moon Festival, Resonators explore the Simulacrum Nexus of Mengzhou "
        "to challenge Phantom: Skywatch Lancer and Phantom: Smolder."
    )
    gloss_only = DomainKnowledgeCandidate(
        entity_id="term:gloss_noise",
        source_surface="Resonance Interference",
        zh="共鸣干扰",
        en="Resonance Interference",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="fts5_trigram",
        score=0.02,
        context_gloss="Announcement prose referencing festival lanterns and combat.",
        matched_source_spans=((11, 32),),
        evidence_tier="gloss",
        raw_bm25=-8.5,
        matched_char_len=16,
        matched_probe_count=2,
    )
    single_cap_partial = DomainKnowledgeCandidate(
        entity_id="term:single_cap",
        source_surface="Mengzhou Trial",
        zh="天罗试炼",
        en="Mengzhou Trial",
        entity_type="term",
        trust_tier="official_authoritative",
        retrieval_channel="fts5_trigram",
        score=0.02,
        matched_source_spans=((74, 82),),
        evidence_tier="partial_surface",
        surface_coverage=0.55,
        matched_char_len=8,
        matched_probe_count=1,
    )
    adm = evaluate_knowledge_admission(
        prose_text,
        [gloss_only, single_cap_partial],
        prose_translation=True,
    )
    assert adm.candidates == () and adm.abstained is True, (
        f"[knowledge-admission] evaluate_knowledge_admission(prose_translation=True) must reject "
        f"gloss-only and single-capitalized partial_surface candidates, got {adm}"
    )
    rejected = prepare_prompt_domain_knowledge_candidates(
        prose_text,
        [gloss_only, single_cap_partial],
    )
    assert rejected == (), (
        f"[knowledge-admission] prose path must reject gloss-only and single-capitalized-word "
        f"partial_surface candidates, got {rejected}"
    )

    with KnowledgeBaseReader(kb_db, expected_terms_db_revision=rev) as reader:
        # End-to-end prose reader check: single-capitalized-word partial_surface ('Mengzhou')
        # must not admit in prose_translation=True.
        single_cap_prose = reader.query(
            "A Mengzhou challenge awaits Resonators today.",
            prose_translation=True,
        )
        assert single_cap_prose == (), (
            f"[knowledge-admission] prose reader admitted single-capitalized partial_surface: {single_cap_prose}"
        )

        prose_hits = {
            (c.entity_id, c.zh)
            for c in reader.query(prose_text, prose_translation=True)
        }
        for eid, expected_zh in (
            ("term:waking_moon", "朝月会"),
            ("area:simulacrum_mz", "梦枢天罗"),
            ("monster:skywatch", "幻象·巡天枪兵"),
            ("monster:smolder", "幻象·炽烬"),
        ):
            assert (eid, expected_zh) in prose_hits, (
                f"[knowledge-admission] real prose hit ({eid}, {expected_zh!r}) was dropped; got {prose_hits}"
            )

        # Short queries keep identical results under both prose_translation=False and True.
        # Note: Rejuv->sonata_fetter:14 is curated_aliases.json:2598-2605 community_abbrev_ctx
        # (requires_domain_context=True), so bare 'Rejuv' hits weapon_reson:21040023 only.
        for short_query, expected_ids in (
            ("Rejuv", {"weapon_reson:21040023"}),
            ("Rejuvenating", {"sonata_fetter:14"}),
            ("Tacet", {"term:850003"}),
            ("深塔", {"area:1301"}),
        ):
            base_ids = {c.entity_id for c in reader.query(short_query, prose_translation=False)}
            prose_ids = {c.entity_id for c in reader.query(short_query, prose_translation=True)}
            assert base_ids == expected_ids, (
                f"[knowledge-admission] short query {short_query!r} baseline changed: "
                f"expected {expected_ids}, got {base_ids}"
            )
            assert prose_ids == base_ids, (
                f"[knowledge-admission] short query {short_query!r} diverged under prose_translation=True: "
                f"expected {base_ids}, got {prose_ids}"
            )

        # Confirm curated_aliases.json:2598-2605: 'Rejuv' admits sonata_fetter:14 when non-homograph domain context is supplied.
        ctx_ids = {
            c.entity_id
            for c in reader.query("Rejuv", locked_surfaces=("Shorekeeper",), prose_translation=True)
        }
        assert "sonata_fetter:14" in ctx_ids, (
            f"[knowledge-admission] domain-context query ('Rejuv' + locked 'Shorekeeper') lost sonata_fetter:14; got {ctx_ids}"
        )
