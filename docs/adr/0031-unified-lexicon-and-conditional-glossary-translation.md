# ADR 0031: Unified lexicon and conditional glossary translation

- Status: Accepted (Arm E1-prod)
- Date: 2027-01-01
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

## Decision

1. Build a single `UnifiedLexiconScanner` for each validated dictionary and
   companion revision pair, or for the dictionary alone. Index the full
   eligible official vocabulary in both directions. Normalize apostrophes
   and matching forms, then select longest non-overlapping spans in each
   unit with the native matcher. A batch shares the scan results. See
   [reference selection](../translation-reference-admission.md) for the
   eligibility rules and phrase thresholds.
2. Keep the words visible in `<source>`. Group up to three translations per
   matched surface in `<wuwa_glossary>`, each with its Chinese category
   label. Ask the model to use a spelling only where the occurrence belongs
   to Wuthering Waves and fits the category. A different sense can be
   translated freely. No term substitution or corrective call enforces a
   suggestion.
3. Put the static directional instructions before variable reference
   blocks. The measured English-to-Chinese and Chinese-to-English prefixes
   were 163 and 158 tokens respectively, covering a full DeepSeek 128-token
   cache block. Preserve the tested bytes or remeasure both directions
   before changing them. Cache reuse depends on the provider and workload.

## Evidence

The blinded comparison used the same 46 texts on each model. Arm B was
the previous pipeline at `6fb6455e` (including #1105). Counts below show
B → E1-prod. The official-name column is a subset of all required edits.

| Model | Required edits | Official names | Severe errors | Texts needing no edits | System tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| Flash | 70 → 55 | 56 → 37 | 23 → 21 | 24 → 31 | −24.8% |
| Astra | 20 → 14 | 16 → 11 | 6 → 4 | 33 → 38 | −33.3% |

Both models passed all 14 control and paired cases with E1-prod. Flash
passed 11 with B. The new prompts avoided both studio and cross-game
errors above. Flash cache hits rose from 3.6% with the shorter E1-v2
prefix to 9.9% with E1-prod.

The decision favored fewer required edits on both models. Neither reached
the 40% system-token reduction target. On the 22 positive examples Flash
needed 12 non-name edits, up from 10. Astra's regressions against direct
translation stayed at four. These judgments measure this sample only.
They do not measure human editing time.

## Consequences and migration

- The `/v1` wire contracts stay intact. The opt-in `prompt-references-v1`
  receipt describes what each call received. It cannot establish what the
  model used. [ADR 0025 Part 1](0025-knowledge-evidence-and-prompt-references.md)
  still governs `POST /v1/knowledge/query`, including ranking, provenance,
  matched spans, abstention and the 48 KiB response budget. Translation
  no longer issues that evidence query to assemble a glossary.
- Exact dictionary answers, offline substitution, lookup and review retain
  their own matching policies. Keep `offline_spellings` for lookup and
  `HOMOGRAPH_ENGLISH_WORDS` for ordinary-word filtering in knowledge
  construction and retrieval.
- HTML and `ProtectedText` structure, placeholder order and batch alignment
  remain mandatory. A soft term choice cannot relax structural checks.
- [#1116](https://github.com/My-Denia/WuwaTerm/pull/1116) introduced the
  scanner and conditional references. [#1117](https://github.com/My-Denia/WuwaTerm/pull/1117)
  separated query selection and retired the old gates.
  [#1119](https://github.com/My-Denia/WuwaTerm/pull/1119) removed translation-only
  retrieval and duplicate batch scanning.
