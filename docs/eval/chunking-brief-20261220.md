# DocumentBrief and four-window chunking probe (2026-12-20)

Status: offline probe complete; live latency and the quality gate are not run.
They need the W1-4 Dev gold set and an authorized live budget, and nothing on
this page pretends otherwise.

Scripts:

- [`scripts/probe_document_brief.py`](../../scripts/probe_document_brief.py)
- [`scripts/probe_chunking.py`](../../scripts/probe_chunking.py)
- [`tests/test_probe_document_brief_and_chunking.py`](../../tests/test_probe_document_brief_and_chunking.py)

No `src/` file changes in this slice. Both scripts are read-only consumers of
`segmentation-v1`, `document_anchor` and `translation_plan`.

## 1. The problem this measures

A long manuscript is cut by `segmentation-v1` at 1,800 scalars
([segmentation-v1](../segmentation-v1.md)). Each segment is a separate model
call. Today the only cross-segment memory is:

1. the previous segment's last 400 scalars of source and translation
   (`application._tail`, `CONTEXT_BEFORE_SCALARS = 400`), and
2. renderings harvested from earlier model output and fed back as
   `RENDERING_AUTHORITY_AUTO` (`application.py`, `translation_plan.py`).

A name guessed once in segment 1 keeps travelling through the document even
after a later segment shows it was wrong; ADR 0019 decision 4 already says Core
must not build consistency memory from automatic matches. The 400-scalar tail
also carries the previous segment's unresolved pronouns into the next one
without saying who they refer to.

## 2. `DocumentBrief` protocol

One compact JSON object per document, produced once and read by every segment:

```json
{
  "schema": "document-brief-v1",
  "genre": "game_notice",
  "register": "formal",
  "topic": "3.7 maintenance notice",
  "entity_resolutions": [
    {"source": "心", "target": "Hsin", "status": "resolved"}
  ],
  "knowledge_needs": ["共鸣技能"],
  "speaker_narration_map": {"研究员42号": "narration", "散华": "speaker"},
  "pronoun_and_gender_constraints": {"散华": "she", "今汐": "unspecified"},
  "semantic_guardrails": [
    "共鸣能力 is a Resonator ability, not a combat skill",
    "an appearance description is not a form change"
  ]
}
```

- **Trigger**: multi-segment or longer than 1,500 scalars. A short single-segment
  post returns before any request, so it pays nothing. This is pinned by a test
  that injects a client which fails if it is touched.
- **Budget**: 400 tokens, enforced by the probe's conservative estimator. The
  validator trims the least load-bearing members in a fixed order (extra
  guardrails, knowledge needs, speaker notes, gender constraints, entity
  resolutions) and records `truncated` rather than silently exceeding it.
- **Caps**: 12 entity resolutions, 8 knowledge needs, 8 speaker notes, 8 gender
  constraints, 6 guardrails; topic 80 scalars, guardrail 100.
- **Strict parsing**: exactly one JSON object. Markdown fences, duplicate keys,
  `NaN`/`Infinity`, a non-object top level and trailing prose are rejected. An
  unknown key is ignored so a newer model field does not lose the whole brief.

### 2.1 Deterministic anti-hallucination filter

The candidate set is extracted from the document itself, with no model output
in the loop:

- quoted / book-title spans (`《》「」『』“”`),
- Latin name tokens that are not function words,
- line-opening CJK labels (`散华：`),
- glossary/ledger sources that occur verbatim in the document.

Each candidate carries `allowed_targets`: targets attested by the supplied
glossary/ledger, plus identity for a Latin surface. Validation then drops,
with a counted reason, every row that claims more than the input supports:

| model row | outcome | reason |
|---|---|---|
| source not in the candidate set | dropped | `unknown_entity` |
| `resolved` target not in that candidate's known targets | dropped | `unattested_target` |
| `none`/`uncertain` that still carries a target | target removed | `target_on_unresolved` |
| same source twice | second dropped | `duplicate_entity` |
| knowledge span not verbatim in the document | dropped | `span_not_in_document` |
| speaker marker not verbatim in the document | dropped | `marker_not_in_document` |
| gender for an unknown entity | dropped | `unknown_entity` |
| gender not in `she/he/it/they/unspecified` | set to `unspecified` | `not_in_enum` |
| invalid enum, wrong type, over cap | defaulted or dropped | `not_in_enum` / `over_cap` |

An entity with no known target can only be `none` or `uncertain`: the brief may
say "I do not know", never invent an English name. A gender the document does
not state stays `unspecified`.

## 3. `DocLedger` authority policies

| mode | tail | official/user | auto | post-check |
|---|---|---|---|---|
| `legacy_tail` | 400 scalars | authoritative | authoritative | official, user, auto |
| `auto_off` | none | authoritative | suppressed (counted) | official, user |
| `auto_advisory` | none | authoritative | hint only | official, user; auto warns |

- `official` = dictionary pair, `user` = human-confirmed decision (ADR 0019
  precedent, accepted/adjusted rendering), `auto` = earlier model output.
- An official/user row always replaces an earlier auto row for the same source,
  in every mode.
- `auto_advisory` rows are rendered in the prompt's tentative group and can
  raise a warning, but never enter the authoritative ledger or a hard
  post-check.
- `auto_off` still harvests the pairs (so the suppression is measurable); it
  just never lets them cross a boundary.
- `--tail-scalars` overrides the per-mode default so a run can isolate the tail
  from the authority policy.

## 4. Offline measurements

Corpus: the local real-manuscript set (8 documents, 13,578 characters; 4
documents trigger a brief). It is local scratch data, never committed. The
system prompt floor is measured on the production prompt builder with an empty
context: **187 tokens** per call (English target).

### 4.1 Four windows

| window | calls | max core | paragraphs kept | 1,800-boundary retention | repeated prompt tokens | saved vs 1,800 |
|---|---|---|---|---|---|---|
| 1,800 | 12 | 1,800 | 0.992 | 1.000 | 2,244 | 0 |
| 3,000 | 9 | 2,986 | 1.000 | 0.625 | 1,683 | 561 |
| 4,500 | 8 | 4,120 | 1.000 | 0.625 | 1,496 | 748 |
| 6,000 | 8 | 4,120 | 1.000 | 0.625 | 1,496 | 748 |

Read: this corpus is small (largest document 4,121 characters), so 4,500 and
6,000 already saturate at one call per document and save the same 748 tokens.
Paragraph integrity improves with the window; exact 1,800-boundary retention
drops because wider windows merge the old segments, which is the expected
trade, not a loss of paragraph structure. The table does not by itself justify a
window change: on larger documents the call saving keeps growing while the
context-coherence cost is what the Dev-set quality gate has to measure.

### 4.2 Ledger replay

Reference translations exist for the A-group documents. A pair is replayed only
when both sides produce the same number of segments at that window, because a
misaligned replay would compare unrelated pieces. Result: **9 aligned runs, 11
skipped**. All aligned runs happen to be single-segment, so this table only
proves the isolation counts:

| mode | runs | authoritative | advisory | suppressed auto | hard violations | advisory warnings |
|---|---|---|---|---|---|---|
| `legacy_tail` | 9 | 4 | 0 | 0 | 0 | 0 |
| `auto_off` | 9 | 0 | 0 | 4 | 0 | 0 |
| `auto_advisory` | 9 | 0 | 4 | 0 | 0 | 0 |

The harvester is deliberately conservative (speaker labels, quoted spans,
bilingual brackets, short titles), so a prose corpus yields few pairs. The
multi-segment pollution case is instead pinned deterministically by the
scripted replay in the dry run and the test:

| mode | authoritative | hard violations | advisory warnings | tail chars |
|---|---|---|---|---|
| `legacy_tail` | 1 (`散华 → Shanhua`, wrong) | 1 | 0 | 88 |
| `auto_off` | 0 | 0 | 0 | 0 |
| `auto_advisory` | 0 | 0 | 1 (the same pair, hint only) | 0 |

The second segment's correct `Sanhua` is a hard violation under the legacy
policy precisely because the first segment's wrong guess became authority.

### 4.3 Brief prompt budget

| document | chars | brief? | candidates | prompt tokens (`auto_off`) |
|---|---|---|---|---|
| A1 | 2,012 | yes | 5 | 2,376 |
| A2 | 1,355 | no | 2 | 1,707 |
| A3 | 4,121 | yes | 89 | 4,476 |
| A4 | 418 | no | 5 | 777 |
| A5 | 467 | no | 5 | 828 |
| B1 | 2,672 | yes | 27 | 3,029 |
| B2 | 1,509 | yes | 6 | 1,909 |
| B3 | 1,024 | no | 1 | 1,380 |

Every prompt is far below the 14,000-token probe budget; the largest one is the
notice with 89 Latin tokens. Token counts are the probe's conservative
estimate (one token per non-ASCII scalar, one per four ASCII scalars), not a
tokenizer and not a bill.

## 5. Not measured yet

- **Live latency**: `--live` translates every segment of each selected window
  with a 45 s timeout, reports P50/P95/max and applies the pre-registered gate
  (timeouts = 0, p95 ≤ 45 s, calls not increased). It refuses to run without a
  configured endpoint and pre-computes the worst-case request count before the
  first call. No live call was made in this slice.
- **Quality gate**: "required attribution / reference / consistency fixes down
  30 %" needs the W1-4 Dev gold set. The probe reports the gate as `undecided`
  until a labelled `required_fix_drop` is supplied; it never reports a pass
  without it.
- **Multi-segment ledger A/B on real pairs**: needs aligned document pairs
  (the corpus pairs segment differently at every window). The synthetic and
  scripted replays cover the policy logic; the real A/B belongs to the Dev set.

## 6. Reproduce

```bash
# offline, no credentials
python scripts/probe_document_brief.py --corpus <manuscript-corpus-dir>
python scripts/probe_chunking.py --corpus <manuscript-corpus-dir>

# one targeted test file
python -m pytest tests/test_probe_document_brief_and_chunking.py

# live latency (authorized budget only; refuses without configuration)
python scripts/probe_chunking.py --corpus <dev-corpus-dir> --live --max-requests 40
```

`<manuscript-corpus-dir>` is local scratch data (`*/zh.txt`, optional
`en.txt`); it is not part of this repository.

## 7. Limitations

- The corpus is small and prose-heavy; 4,500 and 6,000 saturate it.
- The reference translations are official localizations, not gold translations
  of a model, so the ledger replay measures consistency pressure, not quality.
- The prompt-token estimate is conservative but not a tokenizer.
- `paragraph keep` says no segment boundary cuts a paragraph; it does not say
  the wider segment's translation is better.
