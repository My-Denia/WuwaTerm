# ADR 0031: Unified lexicon and conditional glossary translation

- Status: Accepted (R1b zero-hard-drop tiered references + 10k whole-doc, refining A1+ / E1-prod)
- Date: 2027-01-02 (initial E1-prod: 2027-01-01)
- Supersedes the translation admission rules in
  [ADR 0017](0017-contextual-term-references.md) and
  [ADR 0029](0029-evidence-ledger-and-structured-domain-knowledge.md).
- Retains [ADR 0025](0025-knowledge-evidence-and-prompt-references.md)
  and the [Core document engine](0030-document-translation-engine.md).

## Problem

An official spelling answers one question. Whether a particular occurrence
names that game concept is a separate question. The old pipeline tried to
answer both before translation. Eight Python modules and three coupled
modules accounted for 13,530 effective lines in the audit, including shared
code. They inferred domain, case, sense and occurrence scope. The model then
received bare pairs with 1,600–3,500 characters of instructions.

Both kinds of error mattered. A Tokyo motion-capture studio became the
in-game “Photo Studio”, and another game's Main Quests became 潮汐任务.
Conversely, filtering prose without an explicit game anchor could hide
Encore, Cloudy and Cosmos. A sentence can even use Encore as a name and
encore as an ordinary noun.

On game data 4.0, evaluating E1-prod against independent bilingual texts
exposed further data and caching defects:

- `UnifiedLexiconScanner` stripped `【...】` only on the target side, dropping
  `zh->en` matches for bracketed `core_term` mechanics such as `【静质量能】`
  (`Rest Mass Energy`) and `【相对动能】` (`Relative Momentum`).
- `knowledge_builder` aligned `roleskillfighttrick` descriptions with regex
  fallbacks before checking official `term:*` entities, mispairing
  `静质量能(Relative Momentum)`.
- Unfiltered `*_ctx` aliases, conflicting `speaker` spelling variants
  (`轻云 -> Qingyun`, `Cartethyia` typos, `Elaine -> 伊莱`,
  `The Montelli Family -> 伊费尔家族`), lowercase English collisions, and
  unclassified single-character `心 -> Hsin` matches polluted prompts.
- Appending variable `<wuwa_glossary>` blocks to the system message prevented
  long-document Batch 2+ prefix cache hits, while single 11,000-char batches
  degraded TTFT and cross-paragraph consistency.

## Decision

1. Build a single `UnifiedLexiconScanner` for each validated dictionary and
   companion revision pair, or for the dictionary alone. Strip `【...】`
   bidirectionally on surfaces, targets, and canonical names. Index eligible
   official terms without a hard truncation cap, retiring negative-ROI
   runtime hard-drops (`lower_en`, `_SPEAKER_RIGHT_PARTICLES`, `official_phrase`
   capital-only drop) in favor of data-driven two-tier confidence routing
   (`<high_confidence_terms>` vs `<ambiguous_candidates>`): keep only mechanical
   guards (`_is_latin_word_char`, 1–2 letter non-uppercase ASCII exclusion,
   build-time conflicting `speaker` cleanup, and `ordinary_word` single-char
   CJK filtering), while demoting all-lowercase `en->zh` hits (keeping
   lowercase display), sentence-start `HOMOGRAPH_ENGLISH_WORDS`,
   low-exclusivity categories, `free_text_exclusions`, `lowercase_english_pairs`
   (spelled lowercase on `zh->en`), ordinary CJK words/homographs,
   `NameBoundary` cuts, `ambiguous_mention` single-char hits, and
   `community_*_ctx` shorthand into `<ambiguous_candidates>`. See
   [reference selection](../translation-reference-admission.md).
2. Keep the directional system prompts purely static (aligned to 128-token
   provider cache blocks) with zero hardcoded game patch rules. Place dynamic
   `<reference>` (`<high_confidence_terms>` + `<ambiguous_candidates>`, with a
   0-anchor context signal on line 1 of `<ambiguous_candidates>` whenever
   `<high_confidence_terms>` is empty) first in the user message, followed by
   `<user_glossary>`, `<document_context>`, `<memory_references>`,
   `<previous_context_readonly>`, conditional `<tag_rules>`, and `<source>`.
   Reversibly protect reserved prompt envelope tags inside `<source>` using
   `ProtectedText` placeholders and restore them on output.
3. Attach data-driven official entity attributes directly to matched glossary
   entries instead of runtime `<context_notes>` cards—official resonator
   pronouns from `kb_dossiers` on `zh->en`, bidirectional pronoun/title/address
   notes parsed from `favor_address`, and provenance-backed entries from
   packaged `curated_translation_notes.json` gated on their required official
   dictionary pair—without hardcoding per-term overrides in `term_matching.py`.
   Conservatively demote any surface that appears both unambiguously and
   ambiguously across spans into `<ambiguous_candidates>` in shared
   document/batch prefixes so a later high-confidence mention never upgrades an
   earlier ambiguous span.
4. Batch contiguous plain units up to 10,000 scalars in a single streaming
   whole-document call (`WHOLE_DOC_BATCH_CHAR_LIMIT = 10_000`), avoiding
   artificial 5,000-char mid-document splits while keeping pinned-prefix
   multi-batch streaming for `10,001–50,000` scalar plain documents with
   `document_memory=True` (no Stage 0 summary).
5. Retire superseded paths in the same change: hardcoded prompt patch rules,
   `SPEAKER_PREFIX_RE` line rewriting, online empty `LockedSentence`
   wrapping/scanning, unused `without_cut_names` / `select_spans_batch` /
   `select_projected_spans_batch`, and eager `lockable_snapshot` calls on the
   online path.

## Evidence

### 2027-01-01 (B → E1-prod, 46 texts)

The initial blinded comparison used 46 texts on each model (`6fb6455e` → E1-prod):

| Model | Required edits | Official names | Severe errors | Texts needing no edits | System tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| Flash | 70 → 55 | 56 → 37 | 23 → 21 | 24 → 31 | −24.8% |
| Astra | 20 → 14 | 16 → 11 | 6 → 4 | 33 → 38 | −33.3% |

### 2027-01-02 (Track 1 Exp 1–4 causal ablation, dual-family blind review)

- **Exp 1–3 prototype evaluation (78 independent bilingual texts; Exp 3 head-to-head on 30 texts)**:
  prototype required edits −48.4% vs `HEAD` (20W/7T/3L), official 4.0 term
  fidelity 99.55%, player chat official-name errors 0/12, median TTFT −59.5%.
- **Exp 4 six-arm single-variable causal ablation (dual-family blind review by
  Astra high + Neon high, N=144, Cohen's κ = 0.828, total required edits
  r = 0.904, official names r = 0.975)**:
  - Adding `<context_notes>` cards + 1-line `Forte` rule (`B3_PlusCards`)
    triggered three anti-intervention regressions: character-name collapse on
    `露希尔`, real-world concert trap misapplications, and pulling `Forte`
    wrongly to `技能` (non-name errors on traps jumped 3→7 / 2→6 across both
    judges).
  - Retaining only data-driven boundary/lexicon cleanup (`B2_BoundaryComm`)
    plus 5,000-char balanced medium-window batching (`B4_MidBatch5k`) produced
    zero anti-intervention (`Neon` 9W/15T/0L, `Astra` 10W/13T/1L), TTFT
    −54.5%, and 43.35% Batch 2+ provider prefix cache hit rate.

Production Core implements the Exp 5 winning R1b + 10k whole-doc design:
zero-hard-drop two-tier confidence references (`<high_confidence_terms>` +
`<ambiguous_candidates>` + 0-anchor signal), `community_*_ctx` shorthand and
expanded `community_expressions.json` jargon recovery, per-entry data-driven
official attributes (`kb_dossiers` resonator pronouns on `zh->en`, bidirectional
`favor_address` notes, and packaged `curated_translation_notes.json` overlays),
single-pass 10k whole-document streaming,
single-scan span projection for per-unit receipts, reversible `ProtectedText`
delimiter protection, and projection-scoped pinned-prefix keys in
`TranslationCache`.

### 2027-01-02 (Track 1 Exp 5 dual-blind evaluation, N=228 arm-doc records)

Dual-family blind review (Pearson r = 0.972 on total must-fix edits,
Spearman ρ = 0.909, Cohen's κ = 0.646 on zero-edit agreement):

- **Core 26 docs**: `A2_Prod_main_1148` mean 0.94 MF/1k (25.0% zero-edit) →
  `A4_R1b_TieredRef` **0.52 MF/1k** (**−44.7%**, 42.3% zero-edit).
- **All 36 docs (incl. 10 adversarial)**: 1.33 → **0.79 MF/1k** (**−40.6%**,
  23.6% → 38.9% zero-edit).
- **Q2 `en->zh` lowercase player chat (6 docs)**: `A2_Prod_main_1148` regressed
  to 16.30 MF/1k (0% zero-edit) due to `lower_en` hard filtering; `R1b`
  restored **1.85 MF/1k** (**−88.7%**, 75.0% zero-edit).
- **Short chat 12 docs + `community_*_ctx` (`A5d_R2_ShortChat`)**: 12.98 →
  **2.33 MF/1k** (75.0% zero-edit).
- **Long 8 docs (`A5c_R2_WholeDoc` 10k single-pass)**: 0.36 → **0.30 MF/1k**,
  61.5% cache hit rate, `rover_tamen_total` 47 → 12 (4 on long docs),
  `forte_bad_hits` 12 → 0, `meta_ta_hits` 0/9 → 7/9; Stage 0 brief variants
  (`A5a`/`A5b`) regressed to 1.28–1.36 MF/1k and were rejected.

## Consequences and migration

- The `/v1` wire contracts stay intact. The opt-in `prompt-references-v1`
  receipt describes what each call received. It cannot establish what the
  model used. [ADR 0025 Part 1](0025-knowledge-evidence-and-prompt-references.md)
  still governs `POST /v1/knowledge/query`, including ranking, provenance,
  matched spans, abstention and the 48 KiB response budget. Translation
  no longer issues that evidence query to assemble a glossary.
- Exact dictionary answers, offline substitution (`lock_terms`), lookup and
  review retain their own matching policies. Keep `offline_spellings` for
  lookup and `HOMOGRAPH_ENGLISH_WORDS` for ordinary-word filtering in
  knowledge construction and retrieval.
- HTML and `ProtectedText` structure, placeholder order and batch alignment
  remain mandatory. A soft term choice cannot relax structural checks.
- [#1116](https://github.com/My-Denia/WuwaTerm/pull/1116) introduced the
  scanner and conditional references. [#1117](https://github.com/My-Denia/WuwaTerm/pull/1117)
  separated query selection and retired the old gates.
  [#1119](https://github.com/My-Denia/WuwaTerm/pull/1119) removed translation-only
  retrieval and duplicate batch scanning. The `A1+` architecture replaces
  E1-prod prompt placement, 4.0 denoising, domain cards, and long-document
  medium-window prefix caching.
