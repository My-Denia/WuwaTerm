# Human-edit burden rubric (quality-v2)

> Harness retired: `scripts/eval_quality_v2.py` was removed after commit `2012e15a` (commands below can only be run from that commit); the scoring rubric itself still applies.

This rubric defines how a reviewer turns a delivered WuwaTerm translation into
problem-level annotations for `scripts/eval_quality_v2.py`. It answers a
different question from the win/tie/loss preference aggregate in
[quality-v2-protocol.md](quality-v2-protocol.md): how much substantive human
checking and editing does a genuinely unseen article still need? The unit is a
document, with equal weight per document and a paired bootstrap over the same
documents across arms.

## Annotation unit and schema

One JSONL row is either a document-level record with a `problems` list (use an
empty list for a deliverable document that has no problems) or a single flat
problem row. Every record carries `doc_id`, `arm` (`direct` / `prod` /
`candidate`) and `judge_id`. Optional `layer`, `direction`, `split`, `strata`
and `source_chars` are cross-checked when supplied. The non-whitespace source
scalar count (or `runs.jsonl` / `corpus.jsonl`) is the density denominator.

```json
{"schema": "eval-quality-v2-burden-annotation-v1",
 "judge_id": "j1", "doc_id": "unseen-real-0001", "arm": "candidate",
 "problems": [
   {"severity": "must_fix",
    "root_cause_class": "official_name",
    "root_cause_id": "jinhsi-rendered-jinxi",
    "occurrence_count": 3,
    "needs_lookup": true,
    "minimal_edit_chars": 4,
    "comparison_outcome": "broken_regression"}
 ]}
```

Required problem fields:

| Field | Meaning |
| --- | --- |
| `severity` | `must_fix`, `polish` or `resolved`. `resolved` is only valid with `comparison_outcome: improved`. |
| `root_cause_class` | One of the six classes below. |
| `root_cause_id` | Stable slug for one independent root cause within `doc_id`/`arm`/`judge`. Repeated occurrences of the same cause share this id; a different wording or class is a different id. |
| `occurrence_count` | Raw number of occurrences of this root cause in the delivered output. Defaults to 1 when omitted; must be an integer >= 1. |
| `needs_lookup` | Boolean: whether a reviewer must consult official game evidence (terms database, knowledge base, official text) to decide or correct this item. |
| `minimal_edit_chars` | Minimum character-level edit distance (Unicode scalars) to the smallest acceptable fix. |
| `comparison_outcome` | One of `improved`, `broken_regression`, `unchanged`, `new_error`. |

`minimal_edit_chars` is an edit-distance proxy only. It is **not** a measure of
work time, labour cost, or human latency; the aggregate reports it separately
and never multiplies it by token or call rates.

If the same `root_cause_id` is recorded more than once inside one
`doc_id`/`arm`/`judge`, the aggregator merges the entries: `occurrence_count`
and `minimal_edit_chars` sum, while `severity`, `root_cause_class`,
`needs_lookup`, `comparison_outcome` and any explicit `divergence_category`
must agree. A conflict fails closed rather than picking a value.

`resolved` records a baseline defect that the annotated output has completely
fixed. It is tied to `comparison_outcome: improved`; the validator rejects any
`resolved` entry with another outcome. Resolved entries are excluded from the
remaining `must_fix`/`polish` totals, the remaining must-fix lookup count and
the deliverability penalties (`zero_must`, `deliverable`), while they count in
`improved`, net gain, the destruction denominator and (when `needs_lookup` is
true) the lookup-improved count. A document whose only entries are resolved is
deliverable.

## `must_fix`, `polish` and `resolved`

Judge the delivered output as a reader who needs it to be correct, not as a
copy editor who prefers different wording.

Use **`must_fix`** when any of these is true:

- an official name, item, place, character, mechanic or community term is
  rendered with a wrong or misleading form, or omitted;
- a number, multiplier, percentage, duration, version, stack/level shorthand or
  negation is wrong, missing, added, or attached to the wrong thing;
- a semantic or mechanical claim is wrong (skill effect, trigger, cost,
  cooldown, rotation, stat, rarity, event rule);
- a relation or referent is wrong: the wrong subject/object, swapped roles,
  wrong speaker, wrong entity identity, ambiguous reference that changes who
  did what;
- an attribution or source reference is wrong or lost (who said/announced it,
  which version/event/banner, which character or faction);
- the translation is unfaithful: material meaning is omitted, invented, or
  shifted in a way a player would act on;
- a structure tag, placeholder, variable, markup, list/line boundary or
  non-text token is broken, dropped, duplicated, or moved so that content is
  lost or text runs together incorrectly.

Use **`polish`** only when meaning, facts, names and structure are already
right and the remaining issue is edit-quality:

- word order, punctuation, spacing, capitalization, or sentence rhythm that
  reads awkwardly but keeps the meaning;
- stylistic stiffness, register, repeated connective words, or literal-but-
  understandable phrasing;
- an optional consistency preference that does not change a fact or a game
  mechanic.

When an item is genuinely ambiguous, prefer `must_fix` if a reader could take
away a wrong official name, number, mechanic, identity or attribution;
otherwise use `polish`. Do not inflate either bucket to change a delivery rate.

## Six independent root-cause classes

Every problem has exactly one primary class. Split a record into multiple root
causes only when they are independently fixable; do not split one typo across
occurrences.

| Class | Scope |
| --- | --- |
| `official_name` | Official character, item, location, enemy, skill, weapon, faction or event names; official terminology, accepted community-term forms and their misleading/wrong variants. |
| `semantic_mechanics` | Gameplay meaning: damage, scaling, stats, cooldowns, stacks, timing, resource rules, skill behavior, conditional triggers, version/event rules. |
| `relation_identity` | Which entity is which, entity consistency across a document, subject/object roles, speaker/actor identity, relationships between entities. |
| `attribution_reference` | Who said, posted, announced or authored something; which version/banner/event/segment a claim belongs to; cross-sentence references and source attribution. |
| `faithfulness` | Omissions, additions, meaning shifts and paraphrase that changes what the source states, independent of a specific official-name error. |
| `structure_tag` | Markup, inline tags, placeholders (`{0}`, `__VAR__`), line breaks, list structure, dialogue line boundaries and other formatting that must survive verbatim. |

## `needs_lookup` boundary

`needs_lookup: true` means that deciding whether the item is wrong, and what
the accepted fix is, requires checking official game evidence beyond the
source text and the delivered translation: an official name/target pair, an
official entity/glossary entry, an official mechanic or version fact.

Set it to `false` when the reviewer can decide from the source and translation
alone: a missing sentence, a duplicated number, a broken placeholder, a wrong
subject that the source unambiguously identifies, or a polish/readability
preference. A wrong official name is normally `needs_lookup: true` unless the
packet's own accepted evidence already settles the render; the exported
official-fact card supplies the same evidence to every judge, so it reduces the
effort to check but still counts as an official-fact dependency. Do not mark
`needs_lookup: true` merely because the item is a `must_fix`.

The aggregate reports:

- total remaining `must_fix` root causes with `needs_lookup: true` and their
  density per 1,000 non-empty source scalars;
- over all `needs_lookup: true` entries (including resolved improved entries,
  no longer restricted to remaining `must_fix`), the
  `improved` / `broken_regression` / `unchanged` / `new_error` counts and the
  net lookup-burden change (`improved - broken_regression`).

## `comparison_outcome`

Compare the problem on the annotated arm with the same document in the `prod`
baseline:

- `improved`: the root cause is better than in the baseline (the baseline had a
  defect here and this output fixes it or reduces it to a milder residual). Use
  `severity: resolved` only when the baseline defect is fully fixed; keep a
  milder residual as `must_fix`/`polish`.
- `broken_regression`: the baseline handled this correctly and this output
  broke it;
- `unchanged`: the same defect exists in both outputs;
- `new_error`: a defect that is not present in the baseline and is not simply
  the reversal of a baseline fix.

Net gain is `improved - broken_regression` and the destruction rate is
`broken_regression / improved` (null when `improved` is zero). `new_error` and
`unchanged` are always reported separately; they are never hidden inside the
net-gain number.

## Aggregate report

`score-burden` (and `aggregate --annotations`) computes, per arm, with
document-equal weight and a 10,000-resample paired bootstrap 95% CI:

- whole-document deliverable rates: zero remaining `must_fix` share (resolved
  entries excluded), at most one `polish` share, and the combined deliverable
  share (zero remaining `must_fix` and at most one `polish`);
- `must_fix` density per 1,000 non-empty source scalars, once by independent
  root cause and once by raw occurrence count;
- net gain and destruction rate by root cause and by occurrence count;
- lookup burden counts, density, outcome split and net change;
- minimal edit characters, explicitly labelled as edit distance and not work
  time;
- total tokens, total LLM calls, tokens/calls per document, latency p50/p95,
  failure rate, timeout rate and abstention rate (failed without a timeout),
  taken from `runs.jsonl`;
- breakdown tables for overall, layer, direction, split and each of the eight
  strata labels (`zh_long_article`, `en_guide`, `lore_commentary`,
  `mechanics_analysis`, `zh_hant_native`, `community_slang`,
  `structured_markup`, `dialogue_narration_mix`).

```bash
$PY scripts/eval_quality_v2.py score-burden \
  --annotations "$EVAL_SCRATCH/blind/burden.jsonl" \
  --runs "$EVAL_SCRATCH/run/runs.jsonl" \
  --corpus "$EVAL_SCRATCH/corpus/corpus.jsonl" \
  --out "$EVAL_SCRATCH/blind/burden.json"
```

`aggregate --annotations FILE [--judge-id ID]` adds the same report under the
`burden` key of the aggregate output.

## Two-judge agreement and the kappa gate

Two independent judges annotate the same calibration set (Dev packets, or a
dedicated calibration slice; never Holdout) without seeing each other's rows.
`score-agreement` (alias `reconcile-judges`) computes the main Cohen's kappa on
the fixed closed grid `(doc_id, arm, root_cause_class)`: each document/arm
contributes all six root-cause classes, and each judge labels every cell with
the highest residual severity (`must_fix` > `polish` > `absent`). A `resolved`
entry is not a residual defect, so it labels its class `absent`; a class that
has both a resolved entry and a residual entry uses the highest residual
severity. The closed grid always includes true negatives `(absent, absent)` and
covers root-cause classes, so a high but not identical agreement (for example
about 90%) is not collapsed by open-union prevalence algebra.

Alongside kappa the report gives the paired agreement rate, root-cause
matching (`root_cause_id` match rate and F1 with matched/only-A/only-B counts)
and the matched-unit `(severity, root_cause_class)` agreement rate plus
matched-only severity kappa for diagnosis.

Admission gate: **kappa must be >= 0.6** (`--min-kappa`, default 0.6). When
kappa is below the gate, the command writes the report and exits non-zero (3)
with a message to calibrate the rubric before release. If all annotated
documents have no problem units (`units == 0`), the command fails closed:
`cohen_kappa` is `null`, `gate.passed` is false and the exit code is 3. Do not
open Holdout while the gate is red.

Every disagreement unit must be reconciled into one of four categories:

| Category | Meaning |
| --- | --- |
| `counting_unit_or_dedupe` | Same issue grouped differently: different `root_cause_id` for the same root-cause class among the other judge's *unmatched* roots (matched roots are filtered out first), or a different `occurrence_count` for a shared root cause. |
| `severity_threshold` | Both saw the issue but one called it `must_fix` and the other `polish`, or one omitted an item the other judged `polish`. |
| `official_fact_check_difference` | One judge checked official facts (official name/attribution class, `needs_lookup: true`) or reached a different official-fact outcome (`comparison_outcome`). |
| `true_disagreement` | The issue's existence, class or judgement genuinely differs after the first three explanations are excluded; a shared `root_cause_id` with different `root_cause_class` is here. |

Explicit overrides can be supplied with a reconciliation JSONL
(`doc_id`, `arm`, `root_cause_id`, `category`). If both judges set different
explicit `divergence_category` values on the same matched root, the command
fails closed with an error instead of silently choosing one. Otherwise the
command infers the category with the order above and writes every row in
`divergence.rows`; the `divergence.by_category` counts and
`counts.difference_b_minus_a` form the reconciliation table for a two-judge
count difference (for example 8 versus 12 `must_fix` entries). Only
`true_disagreement` requires a rubric rule change; the other three categories
usually call for clarifying the counting unit, threshold or official-fact
evidence.

```bash
$PY scripts/eval_quality_v2.py score-agreement \
  --annotations "$EVAL_SCRATCH/blind/burden.jsonl" \
  --out "$EVAL_SCRATCH/blind/agreement.json"
```

## Official-fact cards for blind review

`export-blind` can attach one objective `official_facts` card to every packet
when given `--terms-db`, `--knowledge-db` and/or `--fact-cards` (it then
requires `--corpus`). The card is extracted from the source text only, never
from an arm's output, so the three anonymous candidates see identical evidence:

- `terms.db` rows whose `zh` or `en` surface occurs in the source (`kind:
  "term"`, `zh`, `en`, `category`);
- `knowledge.db` entities (`kind: "entity"`) and aliases (`kind: "alias"`)
  whose surface occurs in the source, read through a read-only SQLite URI;
- card JSONL rows whose `surface`/`source`/`zh`/`en`/`term`/`name` occurs in
  the source.

Facts are canonical-JSON deduplicated, deterministic and bounded to 64 entries
per packet, ordered by type priority (`entity` > `term` > `alias`, other card
rows after) and then descending surface length, so long-document aliases cannot
crowd out entities or terms. The key records each packet's
`official_facts_sha256` for audit.
Cards do not replace independent judging and are not tuned per arm.

## Holdout sealing: 24 documents, at least 40,000 source scalars

Holdout is a one-time acceptance set, not a development set:

1. Before the first arm request, build the corpus with the metadata labels and
   check the sealed Holdout slice: at least **24 documents** and at least
   **40,000 non-empty source scalars** (`source_non_empty_scalars`, not bytes
   or tokens). If short, add sources and rebuild before any run; never pad by
   moving Dev samples into Holdout.
2. Record the manifest `manifest_sha256`, both `split_sha256` values (`dev`
   and `holdout`), and the `terms.db`/`knowledge.db` SHA-256 in the evaluation
   ledger. Pass them to `run` as `--manifest-sha256`, `--dev-sha256`,
   `--holdout-sha256`, `--terms-sha256`, `--knowledge-sha256`.
3. Freeze the corpus and keep Holdout unopened during diagnosis, ablations and
   rubric tuning. `run` verifies the manifest, source hashes, per-split pins
   and cross-split entity/shingle leaks and exits non-zero fail-closed on any
   mismatch, so a modified split cannot silently run.
4. The sealed Holdout is evaluated once, after the rubric kappa gate passes on
   Dev/calibration and the candidate is frozen. Report the single pass with the
   full arm comparison and the burden report. Do not inspect per-document
   Holdout outputs to iterate on the candidate; if the seal is opened early or
   the corpus changes, record that fact and create a fresh Holdout before the
   next acceptance run.

## Stratification metadata

The corpus manifest records, per sample and in aggregate:

- `strata` (additive facets): `zh_long_article`, `en_guide`, `lore_commentary`,
  `mechanics_analysis`, `zh_hant_native`, `community_slang`,
  `structured_markup`, `dialogue_narration_mix`;
- `script`: `zh-Hans`, `zh-Hant` or `en` (marker-based heuristic, used only
  for stratification, never to route a translation request);
- `source_path`: one of `exact_lookup` (dictionary surface hit), `verbatim_reuse`
  (memory probe reusing a source verbatim), `near_tm` (near-duplicate source
  text), `domain_knowledge` (knowledge-base surface hit) or
  `unseen_generation` (truly unseen). Priority is reuse, exact lookup, near TM,
  domain knowledge, then unseen generation; counts are reported overall, by
  layer and by split.
