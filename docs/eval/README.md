# Evaluation records

Dated evaluation and research records for Core. The harnesses listed under
[Retired harnesses](#retired-harnesses) have been removed from the repository;
their documents keep the measured numbers and command lines, except the
concluded probe studies, which are reduced to the summaries below.

## Product delivery

[Core 1.0.17 release checks](delivery-acceptance-20261229.md) cover upgrade
and recovery, missing or repeated passages, site quota and Windows editing.

## Same-model paired evaluation records

- [Extra knowledge on ten fresh texts (2026-12-28)](knowledge-on-fresh-texts-20261228.md) isolates the additional database and distinguishes reference errors from prose and operational outcomes.
- [Self-hosted pairs on 12 fresh texts (2026-12-28)](self-hosted-pairs-20261228.md) covers two models, content failures despite completed requests, and the limits of one AI reader's findings.
- [Quality-v2 three-arm protocol](quality-v2-protocol.md): protocol for the retired `scripts/eval_quality_v2.py` three-arm harness (layered frozen corpus, family-level Dev/Holdout split, precomputed request bound, objective checks and blind bootstrap aggregation).
- [Same-model `deepseek-v4.1-flash` paired run (`2026-12-13`)](same-model-deepseek-v4.1-flash-20261213.md): live 48-sample comparison (`tests/fixtures/eval-vs-direct-v1.json`, Core `v0.22.0` + `3.8.0` `terms.db`/`knowledge.db`) between direct `deepseek-v4.1-flash` and WuwaTerm default under matched `temperature=0` and matched reasoning settings.
- [Same-model ablation `G1`–`G4` (`2026-12-13`)](same-model-ablation-deepseek-v4.1-flash-20261213.md): the same 48-sample dataset and model, measuring prompt compression plus exact-only knowledge injection, all-soft `en->zh` guidance, post-verify repair, and `en->zh` thinking `omit`/`low`/`disabled` against the `G0` baseline above.
- [Same-model `G4` on real channel posts and long manuscripts (`2026-12-14`)](same-model-g4-channel-and-long-20261214.md): 16 de-identified channel posts plus 14 multi-paragraph manuscripts, five arms paired by thinking setting; it adopts `G4` as the production default and withdraws the single prompt-ratio veto of the previous ablation.

## Unseen-v3 final evaluation

- [Unseen-v3 final evaluation: Dev-16 development and Holdout-24 one-shot (`2026-12-21`)](unseen-v3-holdout-20261221.md): the frozen `0.32.0` candidate (`main @ 22f74aba`) against same-model `Direct`, legacy `Prod` (`v0.31.2`) and frontier `Strong Direct` on 40 unseen Wuthering Waves articles. `Dev-16` covers development, ablation and pre-freeze verification; the sealed `Holdout-24` is one rollout with no tuning, scored through objective checks and double-blind human-edit burden from two cross-family judges. It records the frozen corpus, database and candidate hashes, the pre-registered gates, and the honest limitations (single rollout, all holdout documents under 4,500 characters, modest sample for the `Prod` comparison).

## Historical isolation replay

- [Historical isolation replay](historical-replay.md): record of the retired manual
  `historical-replay.yml` workflow and `scripts/eval_historical_replay.py`
  harness that rebuilt `terms.db` and `knowledge.db` from a historical
  WutheringData pin with a historical Core commit's source profile,
  `CORE_TERM_KEYS` and `curated_aliases.json` installed in isolation, verified
  the terms/knowledge pair, scored the frozen historical plan on later data,
  and checked the old narrative positive controls. It called no model and made
  no translation-quality claim.

## RAG player-query baselines

- [RAG player queries v1](rag-player-queries-v1.md) and
  [v2](rag-player-queries-v2.md), with the
  [wave-1 comparison](rag-wave1-comparison.md): the `lexical_only` versus
  `lexical_graph` baselines behind the frozen query sets in
  `tests/fixtures/rag-player-queries-v1.json` and
  `tests/fixtures/rag-player-queries-v2.json`.

The harness that produced them, `scripts/eval_rag_offline.py`, together with
`scripts/build_knowledge_vectors.py`, `src/wuwaterm/retrieval_vector.py` and
`.github/workflows/rag-offline-bench.yml`, was retired after MY-559 ruled the
dense `hybrid-rag-v1` channel **No-Go**. Production still serves those routes
from `lexical_graph`; only the evaluation tooling is gone.

## Concluded probe studies (`2026-12-20`)

The studies behind the five `scripts/probe_*.py` scripts are concluded. The
scripts, their tests and their four documents were removed; recover them from
git history at commit `0639a778`.

- **Retrieval paradigms (hybrid rerank).** An offline prototype whose dense
  channel was a hashed n-gram encoder, not an embedding model. On the v2 query
  set its fused and gated paradigm (P4) scored R@3 73.47%, nDCG@10 66.46% and
  MRR 68.96%, against 75.87%, 65.06% and 66.25% for the production
  `lexical_graph` baseline, with 6% no-answer false hits for both. It stayed
  within the resource limits (RSS +22.48 MiB, P95 26.58 ms), but no translation
  must-fix gain was measured. Hybrid rerank is not being wired into production.
- **Model ceiling.** The script's arms and decision rule were written but it
  never sent a model request. The strong-model comparison that was actually run
  is the `Strong Direct` arm of the
  [unseen-v3 Holdout-24](unseen-v3-holdout-20261221.md).
- **Chunking and document brief.** Offline only. Wider windows save calls: on an
  8-document corpus, 4,500 characters cut 12 calls to 8 and 748 repeated prompt
  tokens compared with 1,800. Latency and quality were not measured by the
  probe. The measured `DocumentBrief` result (0 of 4 briefs accepted) is in the
  [unseen-v3 report](unseen-v3-holdout-20261221.md); the brief was removed on
  2026-12-23.
- **Knowledge supply.** One-pass archive extraction and mining over the 3.8.0
  data produced 4,007 entity cards in 14.81 s with 428.7 MiB peak RSS and
  13.00 MiB of artifacts. The extraction and mining modules remain in the
  knowledge builder; `EntityCard` in `wuwaterm.knowledge_archive` defines the
  `wuwaterm.entity_card.v1` shape.

## Retired harnesses

The following evaluation harnesses were retired after their studies concluded
or were superseded by the sealed evaluation workflow; recover them from git
history at commit `2012e15a`:

- `scripts/eval_quality_v2.py`, `tests/test_eval_quality_v2.py`, and
  `tests/fixtures/eval-vs-direct-v1.json` (which earlier replaced
  `scripts/eval_vs_direct.py` and `tests/test_eval_vs_direct.py`)
- `scripts/eval_historical_replay.py`, `tests/test_eval_historical_replay.py`,
  and `.github/workflows/historical-replay.yml` (manual evidence replay whose
  recorded results remain in [historical-replay.md](historical-replay.md))

The H3 protocol, paired usability judging, p2 translation-quality validation,
q7/q8 candidate planning, paragraph-layout replay, structure numeric-fact and
number-attribution measurement, and the semantic-review scoring harness were
offline research tools. Their scripts and tests were removed once the studies
they supported concluded:

- `scripts/eval_h3.py`, `scripts/eval_h3_corpus.py`,
  `scripts/eval_h3_export.py`, `scripts/eval_h3_tree_diff.py`
- `scripts/eval_usability.py`, `scripts/eval_p2_translation_quality.py`,
  `scripts/eval_semantic.py`, `scripts/eval_structure_checks.py`
- `scripts/build_q7_eval_manifest.py`,
  `scripts/verify_paragraph_regroup.py`

The documents in this directory keep their measured numbers and the command
lines used to produce them. Those commands no longer run; the scripts remain in
git history at tag `v0.19.0` and earlier.

What shipped from that research is still in Core: `wuwaterm.structural_checks`,
`wuwaterm.attribution_candidates`, `wuwaterm.semantic_review` and the frozen
fixtures the accepted ADRs cite — `tests/fixtures/structure-numeric-facts.json`
for [ADR 0022](../adr/0022-deterministic-structure-checks.md) and
`tests/fixtures/structure-attribution.json` for
[ADR 0024](../adr/0024-diagnose-then-repair-targeted-review.md). No active
cross-repository contract lives in this directory; the versioned contracts are
in `contracts/` and generated by
`scripts/build_segmentation_fixtures.py` and
`scripts/build_semantic_review_fixtures.py`.
