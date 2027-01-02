# ADR 0031: Unified lexicon and conditional glossary translation

- Status: Accepted (A1+ clean architecture, refining E1-prod)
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
   official terms without a hard truncation cap, using data-driven filtering
   rather than hand-maintained stopword lists: skip `*_ctx` noise aliases
   (keeping `derived_sonata_short`, non-`_ctx` curated aliases, and
   `community_expression` entities from `knowledge.db`), filter conflicting
   `speaker` / `mentioned_npc` variants against canonical non-speaker maps
   (preserving standalone `Montelli -> 莫塔里`), apply `NameBoundary` and
   ASCII word-boundary checks, exclude ordinary-word/lowercase collisions
   (while preserving official core terms such as `Echo` and `Shield`), and
   gate single-character CJK names via `classify_single_character_mention`.
   See [reference selection](../translation-reference-admission.md).
2. Keep the directional system prompts purely static (~265 tokens each,
   aligned to 128-token provider cache blocks) with zero hardcoded game patch
   rules. Place dynamic `<reference>` (`<context_notes>`, `<wuwa_glossary>`,
   and on-demand 1-line `Forte` disambiguation) first in the user message,
   followed by `<user_glossary>`, `<document_context>`, `<memory_references>`,
   `<previous_context_readonly>`, conditional `<tag_rules>` (so batch-local
   inline tags never mutate the system message across batches), and
   delimiter-escaped `<source>`.
3. Emit compact domain context cards (`Pronouns` and `term:*`-validated
   `kb_atomic_facts`) strictly for resonators matched by the boundary-checked
   lexicon scanner when a Wuthering Waves anchor is present.
4. Split long documents (>5,000 chars) into balanced medium-window streaming
   batches (`WHOLE_DOC_BATCH_CHAR_LIMIT = 5_000`). For plain documents with
   `document_memory=True` in the 5,001–50,000 scalar range, scan the full
   document once to derive one pinned document-level `<reference>` prefix,
   project per-unit `prompt-references-v1` receipts from that single scan's
   matched spans, and include the pinned prefix digest (and KB revision) in
   both `plain` and `batch` `TranslationCache` keys and single-flight locks.
   Provider prefix cache reuse on Batch 2+ is best-effort and applies only
   within that pinned-prefix boundary.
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

### 2027-01-02 (Track 1 Exp 1–3 prototype evaluation, 78 independent bilingual texts)

The offline Track 1 prototype (`A1+` vs `HEAD`) was evaluated across 78
independent unfamiliar bilingual texts (Exp 3 head-to-head on 30 texts across
chat, mid-length, and long documents):

- Prototype required edits: **−48.4%** vs `HEAD` (20 wins / 7 ties / 3 losses)
- Prototype objective official 4.0 term fidelity: **99.55%**
- Prototype player chat official-name errors: **0 / 12**
- Prototype median TTFT: **−59.5%** (1387.2 ms → 561.5 ms)
- Prototype long-document Batch 2+ prefix cache hit rate: **49.11%** on
  multi-batch medium-window runs (`HEAD` used 11,000-char single batches for
  those samples and did not emit Batch 2+ calls).

Production Core implementation replaces the prototype's hand-written stopword
and slang lists with data-driven `terms.db`/`knowledge.db` filtering, unifies
single-scan span projection for per-unit receipts, and keys `TranslationCache`
by the pinned prefix digest; production verification is carried by unit/CI
tests and zero-call 4.0 dual-DB regression checks rather than re-claiming the
prototype's live-model scores as direct post-refactor measurements.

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
