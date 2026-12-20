#!/usr/bin/env python3
"""Offline probe for structured archive extraction and streaming corpus mining."""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import random
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from wuwaterm.knowledge_archive import (  # noqa: E402
    ENTITY_CARD_SCHEMA_VERSION,
    extract_knowledge_archive,
    render_compact_card,
    write_entity_cards_jsonl,
    write_jsonl,
)
from wuwaterm.knowledge_mining import (  # noqa: E402
    MINING_SCHEMA_VERSION,
    classify_key_family,
    mine_aligned_corpus,
    write_mining_sqlite,
)


def _dir_sizes(paths: list[Path]) -> dict[str, int]:
    sizes = {p.name: p.stat().st_size for p in paths if p.is_file()}
    sizes["total_bytes"] = sum(sizes.values())
    return sizes


def _build_audit_samples(
    sense_rows: list[dict[str, Any]],
    prior_rows: list[dict[str, Any]],
    *,
    sample_size: int,
    seed: int,
) -> dict[str, Any]:
    rng = random.Random(seed)

    # 1. Multi-translation surface sense-label audit (50 random surfaces)
    by_surface: dict[str, list[dict[str, Any]]] = {}
    for row in sense_rows:
        if row.get("is_multi_translation"):
            by_surface.setdefault(row["surface_zh"], []).append(row)
    multi_surfaces = sorted(by_surface)
    picked_multi = (
        rng.sample(multi_surfaces, min(sample_size, len(multi_surfaces)))
        if multi_surfaces
        else []
    )
    multi_samples: list[dict[str, Any]] = []
    label_checks_total = 0
    label_checks_consistent = 0
    for surface in picked_multi:
        entries = by_surface[surface]
        all_consistent = True
        for entry in entries:
            ex_keys = entry.get("example_keys", [])
            for ex_key in ex_keys:
                kf, fr = classify_key_family(ex_key)
                label_checks_total += 1
                if kf == entry["key_family"] and fr == entry["field_role"]:
                    label_checks_consistent += 1
                else:
                    all_consistent = False
        multi_samples.append(
            {
                "surface_zh": surface,
                "senses_count": len(entries),
                "label_consistent": all_consistent,
                "senses": [
                    {
                        "en": e["en_display"],
                        "key_family": e["key_family"],
                        "field_role": e["field_role"],
                        "count": e["count"],
                        "share": e["share"],
                        "example_keys": e["example_keys"],
                    }
                    for e in entries[:5]
                ],
            }
        )

    # 2. Low-prior surface audit (50 random non-CV entries with total >= 5 and prior <= 0.25)
    low_prior_pool = [
        row
        for row in prior_rows
        if row["field_family"] != "cv_name"
        and row["total_count"] >= 5
        and row["prior"] <= 0.25
    ]
    low_prior_pool.sort(key=lambda r: (r["surface_zh"], r["official_en"], r["field_family"]))
    picked_low = (
        rng.sample(low_prior_pool, min(sample_size, len(low_prior_pool)))
        if low_prior_pool
        else []
    )
    low_samples = [
        {
            "surface_zh": row["surface_zh"],
            "official_en": row["official_en"],
            "field_family": row["field_family"],
            "entity_type": row["entity_type"],
            "total_count": row["total_count"],
            "linked_count": row["linked_count"],
            "prior": row["prior"],
        }
        for row in picked_low
    ]

    return {
        "seed": seed,
        "multi_translation_pool": len(multi_surfaces),
        "multi_translation_sampled": len(multi_samples),
        "key_family_label_checks": label_checks_total,
        "key_family_label_consistent": label_checks_consistent,
        "key_family_roundtrip_consistent": (
            round(label_checks_consistent / label_checks_total, 6)
            if label_checks_total
            else 0.0
        ),
        "multi_translation_samples": multi_samples,
        "low_prior_pool": len(low_prior_pool),
        "low_prior_sampled": len(low_samples),
        "low_prior_samples": low_samples,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract official archive entity cards and mine aligned MultiText."
    )
    parser.add_argument(
        "--data-root",
        type=Path,
        default=ROOT / "data" / "wutheringdata",
        help="Read-only path to WutheringData checkout.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path.home() / ".local" / "share" / "wuwaterm-eval" / "w1-2-artifacts",
        help="Directory to write generated JSONL/SQLite/JSON artifacts.",
    )
    parser.add_argument("--seed", type=int, default=20261220)
    parser.add_argument("--sample-size", type=int, default=50)
    parser.add_argument("--min-phrase-cooccur", type=int, default=2)
    parser.add_argument("--min-phrase-dice", type=float, default=0.30)
    parser.add_argument("--min-phrase-pmi", type=float, default=4.0)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    data_root = args.data_root.resolve()
    out_dir = args.output_dir.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.perf_counter()
    archive = extract_knowledge_archive(data_root)
    t_archive = time.perf_counter() - t0

    t1 = time.perf_counter()
    mining = mine_aligned_corpus(
        data_root,
        archive.cards,
        archive.cv_names,
        min_phrase_cooccur=args.min_phrase_cooccur,
        min_phrase_dice=args.min_phrase_dice,
        min_phrase_pmi=args.min_phrase_pmi,
    )
    t_mining = time.perf_counter() - t1

    cards_path = out_dir / "entity_cards.jsonl"
    hant_path = out_dir / "zh_hant_aliases.jsonl"
    sqlite_path = out_dir / "mined_knowledge.sqlite"
    audit_path = out_dir / "audit_samples.json"
    summary_path = out_dir / "summary.json"

    cards_written = write_entity_cards_jsonl(archive.cards, cards_path)
    hant_written = write_jsonl(archive.zh_hant_aliases, hant_path)
    write_mining_sqlite(mining, sqlite_path)

    audit = _build_audit_samples(
        mining.sense_rows,
        mining.surface_prior_rows,
        sample_size=args.sample_size,
        seed=args.seed,
    )
    audit_path.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")

    # Render representative compact 3-layer cards and verify <=12 lines, <=600 chars
    rendered_samples: list[dict[str, Any]] = []
    seen_types: set[str] = set()
    for card in archive.cards:
        if card.entity_type in ("resonator", "resonance_ability", "combat_skill", "outfit", "echo", "geography"):
            if card.entity_type in seen_types:
                continue
            seen_types.add(card.entity_type)
            rendered = render_compact_card(card, max_lines=12, max_chars=600)
            lines_count = len(rendered.splitlines())
            rendered_samples.append(
                {
                    "card_id": card.card_id,
                    "entity_type": card.entity_type,
                    "lines": lines_count,
                    "chars": len(rendered),
                    "within_budget": lines_count <= 12 and len(rendered) <= 600,
                    "text": rendered,
                }
            )

    # Generic collision & coverage checks (zero hardcoded entity lists)
    roles_by_zh: dict[str, set[str]] = {}
    for card in archive.cards:
        zh = card.names.get("zh-Hans", "")
        if zh:
            roles_by_zh.setdefault(zh, set()).add(card.field_role)
    multi_role_cards = sorted(zh for zh, rs in roles_by_zh.items() if len(rs) >= 2)
    entity_type_counts = Counter(card.entity_type for card in archive.cards)
    relation_type_counts = Counter(
        rel["type"] for card in archive.cards for rel in card.relations
    )
    cv_zero_prior = all(
        row["prior"] == 0.0
        for row in mining.surface_prior_rows
        if row["field_family"] == "cv_name"
    )
    sizes = _dir_sizes([cards_path, hant_path, sqlite_path, audit_path])

    summary: dict[str, Any] = {
        "entity_card_schema_version": ENTITY_CARD_SCHEMA_VERSION,
        "mining_schema_version": MINING_SCHEMA_VERSION,
        "source_meta": archive.source_meta,
        "elapsed_seconds": {
            "archive": round(t_archive, 3),
            "mining": round(t_mining, 3),
            "total": round(time.perf_counter() - t0, 3),
        },
        "table_counts": archive.table_counts,
        "missing_tables": archive.missing_tables,
        "cards_written": cards_written,
        "entity_type_counts": dict(sorted(entity_type_counts.items())),
        "relation_type_counts": dict(sorted(relation_type_counts.items())),
        "cv_names_count": len(archive.cv_names),
        "cv_all_zero_prior": cv_zero_prior,
        "zh_hant_aliases_written": hant_written,
        "zh_hant_stats": archive.zh_hant_stats.to_dict(),
        "mining_stats": mining.stats,
        "multi_role_name_collisions": len(multi_role_cards),
        "sample_multi_role_names": multi_role_cards[:15],
        "top_verified_phrases": mining.phrase_rows[:20],
        "artifact_sizes_bytes": sizes,
        "audit_overview": {
            "multi_translation_pool": audit["multi_translation_pool"],
            "multi_translation_sampled": audit["multi_translation_sampled"],
            "key_family_label_checks": audit["key_family_label_checks"],
            "key_family_label_consistent": audit["key_family_label_consistent"],
            "key_family_roundtrip_consistent": audit["key_family_roundtrip_consistent"],
            "low_prior_pool": audit["low_prior_pool"],
            "low_prior_sampled": audit["low_prior_sampled"],
        },
        "rendered_card_samples": rendered_samples,
    }
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps(
        {
            "source_meta": summary["source_meta"],
            "elapsed_seconds": summary["elapsed_seconds"],
            "cards_written": cards_written,
            "zh_hant_aliases_written": hant_written,
            "zh_hant_stats": {
                k: v for k, v in summary["zh_hant_stats"].items() if k != "by_entity_type"
            },
            "mining_stats": summary["mining_stats"],
            "cv_all_zero_prior": cv_zero_prior,
            "multi_role_name_collisions": len(multi_role_cards),
            "artifact_sizes_bytes": sizes,
            "audit_overview": summary["audit_overview"],
            "compact_cards_all_within_budget": all(s["within_budget"] for s in rendered_samples),
        },
        ensure_ascii=False,
        indent=2,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
