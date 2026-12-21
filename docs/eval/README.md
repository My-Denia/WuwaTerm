# Evaluation records

Dated evaluation and research records for Core. The active same-model harness is [`scripts/eval_quality_v2.py`](../../scripts/eval_quality_v2.py); older harnesses listed below have been retired while keeping their measured numbers and command lines.

## Active same-model paired evaluation

- [Quality-v2 three-arm protocol](quality-v2-protocol.md): `scripts/eval_quality_v2.py` builds a layered frozen corpus (real channel posts, official bilingual textmaps, memory probes), splits Dev/Holdout by family without leakage, precomputes the worst-case request bound before any request, and scores `direct` / `prod` / `candidate` through objective checks plus a blind, pre-registered bootstrap aggregation.
- [Same-model `deepseek-v4.1-flash` paired run (`2026-12-13`)](same-model-deepseek-v4.1-flash-20261213.md): live 48-sample comparison (`tests/fixtures/eval-vs-direct-v1.json`, Core `v0.22.0` + `3.8.0` `terms.db`/`knowledge.db`) between direct `deepseek-v4.1-flash` and WuwaTerm default under matched `temperature=0` and matched reasoning settings.
- [Same-model ablation `G1`–`G4` (`2026-12-13`)](same-model-ablation-deepseek-v4.1-flash-20261213.md): the same 48-sample dataset and model, measuring prompt compression plus exact-only knowledge injection, all-soft `en->zh` guidance, post-verify repair, and `en->zh` thinking `omit`/`low`/`disabled` against the `G0` baseline above.
- [Same-model `G4` on real channel posts and long manuscripts (`2026-12-14`)](same-model-g4-channel-and-long-20261214.md): 16 de-identified channel posts plus 14 multi-paragraph manuscripts, five arms paired by thinking setting; it adopts `G4` as the production default and withdraws the single prompt-ratio veto of the previous ablation.

## Unseen-v3 final evaluation

- [Unseen-v3 final evaluation: Dev-16 development and Holdout-24 one-shot (`2026-12-21`)](unseen-v3-holdout-20261221.md): the frozen `0.32.0` candidate (`main @ 22f74aba`) against same-model `Direct`, legacy `Prod` (`v0.31.2`) and frontier `Strong Direct` on 40 unseen Wuthering Waves articles. `Dev-16` covers development, ablation and pre-freeze verification; the sealed `Holdout-24` is one rollout with no tuning, scored through objective checks and double-blind human-edit burden from two cross-family judges. It records the frozen corpus, database and candidate hashes, the pre-registered gates, and the honest limitations (single rollout, all holdout documents under 4,500 characters, modest sample for the `Prod` comparison).

## Historical isolation replay

- [Historical isolation replay](historical-replay.md): the manual
  `historical-replay.yml` workflow and `scripts/eval_historical_replay.py`
  rebuild `terms.db` and `knowledge.db` from a historical WutheringData pin with
  a historical Core commit's source profile, `CORE_TERM_KEYS` and
  `curated_aliases.json` installed in isolation, verify the terms/knowledge
  pair, score the frozen historical plan (including actual prompt presentation)
  on text that first appeared in a later data revision, and on the default pin
  check the old narrative positive controls. It calls no model and makes no
  translation-quality claim.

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

## Retired harnesses

`scripts/eval_vs_direct.py` and `tests/test_eval_vs_direct.py` were retired in
favour of [`scripts/eval_quality_v2.py`](../../scripts/eval_quality_v2.py),
which covers the same Direct-versus-WuwaTerm comparison inside the three-arm
protocol. Its frozen 48-sample dataset,
`tests/fixtures/eval-vs-direct-v1.json`, stays as the overlap guard for
quality-v2 corpora, so the numbers recorded here remain comparable.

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
