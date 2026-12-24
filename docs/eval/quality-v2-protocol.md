# Quality-v2 three-arm evaluation protocol

> Harness retired: `scripts/eval_quality_v2.py` was removed after commit `2012e15a`; the commands below can only be run from that commit.

This document is the protocol for `scripts/eval_quality_v2.py`, the harness
that decides whether a WuwaTerm change actually improves translation quality.
It compares three arms on the same model, the same databases and the same
source documents:

| Arm | What it is |
| --- | --- |
| `direct` | One strong Direct prompt: natural target language, exact numbers/multipliers/times/negations, original formatting, translation only. No dictionary, no KB, no anchor, no memory, no repair. A long text is segmented on the same boundaries as Core; each request labels the preceding source window as read-only context and the current paragraph as the only text to translate, and the answers are reassembled with the original separators. |
| `prod` | The locked production build (`v0.28.0 @ a8588cc5`) run in an isolated checkout/subprocess with the production defaults: `en_zh_soft_all=True`, `post_verify_repair=True`, `thinking=disabled` in both directions. |
| `candidate` | The commit under test, in this checkout, with every switch identical to `prod` except the variable under test. |

The production arm is what makes a result actionable: a candidate that beats
`direct` but loses to `prod` is not an improvement. Every arm sees the same
`terms.db` and `knowledge.db` (both checked by SHA-256), the same segmentation
boundaries, and its own fresh context and cache. Arms are executed in a
per-document seeded order so a slow or failing arm cannot systematically take
the warm-cache slot.

## Corpus layers

`build-corpus` freezes three layers and labels every sample with its overlap
against the dictionary and KB surfaces (`none`/`low`/`medium`/`high`):

1. **`unseen_real`** -- de-identified real channel posts (links, mentions,
   e-mail addresses and long numeric identifiers replaced), excluding anything
   that overlaps the frozen `eval-vs-direct-v1` fixture, plus ten
   ordinary-word negative controls (`echo`, `encore`, `core`, `forte`, `intro`,
   `outro`, `tuner`, `resonance`, `variation`, `liberation`) in everyday
   contexts with a forbidden game-sense term.
2. **`official_bilingual`** -- aligned official `en` / `zh-Hans` textmap pairs,
   sampled round-robin across announcement/rules, skill/echo/weapon numbers and
   negation, and story/dialogue classes. About 70% `en->zh`, 30% `zh->en`.
   Includes single-segment samples and multi-paragraph long manuscripts
   (1,500--4,000 scalars) built from consecutive entries.
3. **`user_memory_closed_loop`** -- ten probes carrying
   `user_glossary_references`, confirmed `memory_references`, or
   `entity_profiles` (with a non-official rendering, pronoun and form of
   address, injected through `TranslationContext.document_anchor`), including
   glossary-versus-official conflicts. They are reported separately from the
   blank baseline: they answer "does memory change the result as the owner
   asked", not "is the default good".

Real corpora and run artifacts stay in a local scratch directory. Nothing in
this document refers to a private path; pass sources explicitly:

```bash
$PY scripts/eval_quality_v2.py build-corpus \
  --channel-posts "$TELEGRAM_DATA/channel-quality/posts.jsonl" \
  --channel-db-dir "$TELEGRAM_DATA/channel-quality" \
  --textmaps "$WUTHERINGDATA/Textmaps" \
  --old-fixture tests/fixtures/eval-vs-direct-v1.json \
  --out-dir "$EVAL_SCRATCH/corpus"
```

`corpus_manifest.json` records per-layer counts, directions, text classes,
overlap bands, script (`zh-Hans`/`zh-Hant`/`en`), the eight additive strata
labels (`zh_long_article`, `en_guide`, `lore_commentary`,
`mechanics_analysis`, `zh_hant_native`, `community_slang`,
`structured_markup`, `dialogue_narration_mix`), the five source-path classes
(`exact_lookup`, `verbatim_reuse`, `near_tm`, `domain_knowledge`,
`unseen_generation`) overall and by layer/split, the source SHA-256, a SHA-256
of the full normalized sample input (split, direction, layer, glossary,
memory and profile fields included), one whole-corpus manifest SHA-256 and
one SHA-256 pin per split (`dev` and `holdout`). The build fails closed if a
Dev/Holdout shingle leak, a family/split-group or exact-source overlap, or an
old fixture overlap is found. `run` re-verifies the manifest schema, every
sample's source and full-input digest, both split pins and cross-split
entity/shingle leaks, and exits non-zero fail-closed on any mismatch. Pass
`--manifest-sha256`, `--dev-sha256` and `--holdout-sha256` to pin the frozen
digests outside the manifest file; an explicit pin that disagrees is an error.
Editing a direction, split, memory reference or derived metadata cannot pass as
the same corpus.

The full human-edit burden rubric, annotation schema, two-judge kappa gate and
Holdout sealing procedure are in [burden-rubric.md](burden-rubric.md).

### Dev / Holdout

The split is by family component, not by sample: families that share an exact
source or are near-duplicates (at least 40 shared 12-scalar shingles, or half
of the smaller text) are unioned first, then roughly one third of components
per layer go to **Dev** (diagnosis and ablations) and two thirds to
**Holdout** (sealed final acceptance). A component gets exactly one split even
when it spans layers, so a memory probe that reuses an official source cannot
sit on the other side of the split from it. A layer with a single component is
reported in `integrity.layers_without_dev_or_holdout` rather than silently
splitting a family. Exact source reuse, shared family/split-group identities
and near-duplicate shingles across splits are all counted and fail closed at
both build and run time.

The frozen Holdout acceptance slice is 24 documents and at least 40,000
non-empty source scalars, sealed once after the candidate freezes and the
rubric kappa gate passes on Dev/calibration. The steps and the ledger fields to
record are in [burden-rubric.md](burden-rubric.md).

### Local database facts

The harness reads databases only. It works with both the current production
pair (`terms.db` schema **3**, `knowledge.db` builder **2** / schema **1**) and
older local pairs (for example `terms.db` schema **2**). The manifest records
the actual schema versions, sizes and SHA-256 of whatever pair was passed, and
`run` requires those hashes to be pinned, so a run can never silently use a
different build.

## Worst-case request budget

Before the first request, `run` computes for every document and every arm:

```
Core-like arm (prod, candidate):
    segments x (1 + max_corrective_calls_per_segment) x (1 + max_retries)
Direct arm:
    direct_calls x (1 + max_retries)
```

`segments` is the number of non-empty segmentation-v1 segments of the source.
`direct_calls` is one for a text within the Direct input limit, and one per
segment (each with the same 400-scalar source `before` window Core uses) for a
longer text. The sum over all documents and arms is compared with
`--max-requests`; if it does not fit, the command writes
`budget_precheck.json` and exits **without sending any request**. There is no
partial run whose early documents happen to fit. During the run the transport
also enforces the per-document bound, so a retry or corrective call can never
silently exceed the precomputed pair.

The exact bound needs the native segmentation kernel. A live run refuses to
start without it; a dry run falls back to a conservative estimate and labels
`segmentation` accordingly.

`run` also refuses to start when the `terms.db` or `knowledge.db` SHA-256 is
unpinned: pass `--terms-sha256`/`--knowledge-sha256`, or let the corpus
manifest supply them (it records the pair it was built from). An explicit value
that disagrees with the manifest is an error, never a silent override. Both
arms import from their own `<checkout>/src` as `sys.path[0]`, and the harness
verifies the resolved `wuwaterm.__file__` belongs to that tree before any
request; `--dry-run` is forwarded to the isolated worker, which uses the echo
transport and never constructs a real HTTP transport.

## Running

```bash
$PY scripts/eval_quality_v2.py run \
  --corpus "$EVAL_SCRATCH/corpus/corpus.jsonl" \
  --manifest "$EVAL_SCRATCH/corpus/corpus_manifest.json" \
  --manifest-sha256 "$MANIFEST_SHA" \
  --dev-sha256 "$DEV_SHA" --holdout-sha256 "$HOLDOUT_SHA" \
  --out-dir "$EVAL_SCRATCH/run" \
  --terms-db "$TERMS_DB" --knowledge-db "$KNOWLEDGE_DB" \
  --terms-sha256 "$TERMS_SHA" --knowledge-sha256 "$KB_SHA" \
  --prod-src "$PROD_CHECKOUT" --prod-python "$PY" \
  --max-requests 800
```

The manifest and split pins are recorded in the manifest itself and re-derived
from its entries by `run`; the command-line pins above additionally bind the
run to the frozen hashes held outside the file and fail on any disagreement.
An old v1 manifest or a manifest without split pins is refused fail-closed;
rebuild the corpus with this version of the script.

`--dry-run` uses a local echo transport and needs no credentials. Credentials
come from `WUWATERM_OPENAI_*` or from the Pi provider registry
(`$HOME/.pi/agent/models.json` for the endpoint, `auth.json` for the key); they
are read into memory only. Every result writer refuses to serialize the key or
a key-shaped string.

`--timeout` is the per-request model timeout for every arm. Core arms pass it
to `SentenceTranslator` as `llm_timeout_seconds` and `run` reads the effective
value back after construction, so a core arm cannot silently keep the 45 s
constructor default; the outer `wait_for` guard is the document budget for
core arms and the per-call guard for Direct. Both Core arms also receive
the document limit through `OperationExecutionBudget.timeout_seconds`.
The isolated production worker uses the correction policy from its own
checkout. The candidate counts queue time against the correction window
and preserves the policy's existing headroom. If only terminology guidance
or layout findings remain, a local correction timeout keeps the draft.
It does not complete a document with outstanding segments.
`run_summary.json` records the
configured request and document budgets per arm, and each record carries the
actual `request_timeout_seconds` and `document_timeout_seconds` (`null` for
Direct, which has no whole-document guard).

A record's `timeout` is true for an external `wait_for` timeout, a Direct
client/model timeout (`httpx.TimeoutException` or an `LLMTranslationError` with
reason `timeout`), and a core outcome whose safe `llm_failure.reason` is
`timeout`. The original `error_code` and failure semantics are preserved: a
core timeout that surfaces as `llm_unavailable` stays `llm_unavailable` with
`failed=true` and `timeout=true`, while an ordinary `llm_unavailable` with a
non-timeout reason stays `timeout=false`.

Each record keeps `base_url`, `requested_model`, `response_models`,
`final_output` (the delivered document), the
effective policy switches, LLM call count, prompt/completion tokens, end-to-end
latency, and failure/timeout state. Failures stay in the denominator.

`segments` follows actual translation order within each arm. Each entry pairs
`first_response_raw` (possibly containing unrestored placeholders) with the
translator's `segment_output` before document assembly. An empty answer stays
`""`. A missing or unattributable answer is `null`. A dictionary-only document
may bypass the translator entirely. A failed run can have partial evidence.
`corrective_requested` records whether a later logical round was sent for
that segment. Both directions disable thinking, excluding the auto-only
timeout fallback. A corrective request does not establish acceptance.
HTTP retries share the same logical round. Calls refer to zero-based
`segment_index` or `null` when unknown.

For compatibility, `first_pass_output` carries the raw answer for a single
segment with a delivered result. It is otherwise `null`. Older records without
`segments` retain their original value, which may cover only one fragment.
Judge publishability only on `final_output`, never on assembled raw answers.

## Objective checks (`score-objective`)

Zero-LLM checks over a run, reported per arm, per layer and per direction:

- number/multiplier/percentage/time/version retention and duplicated numeric
  qualifiers (a number repeated more often than in the source);
- Chinese/English negation-polarity asymmetry (heuristic cue counts; a warning,
  not a verdict);
- ordinary-word false locks: a forbidden game-sense term in a negative control;
- cross-segment entity consistency: a source entity rendered with two
  different dictionary variants in the same output;
- glossary adherence and official-reference use for memory probes;
- calls, tokens, latency p50/p95 and failure rate.

The objective score is a screen, not the final judge. It cannot decide natural
style, and its number/negation regexes are deliberately simple.

## Problem-level human-edit burden (`score-burden`)

`score-burden` consumes JSONL problem-level annotations (one document/arm row
or flat problem rows) and reports the core question: how much substantive
human checking and editing a genuinely unseen article still needs. Each
problem records `severity` (`must_fix`/`polish`/`resolved`; `resolved` is only
valid with `comparison_outcome: improved`), `root_cause_class` (one of
`official_name`, `semantic_mechanics`, `relation_identity`,
`attribution_reference`, `faithfulness`, `structure_tag`), `root_cause_id`,
`occurrence_count`, `needs_lookup`, `minimal_edit_chars` and
`comparison_outcome` (`improved`, `broken_regression`, `unchanged`,
`new_error`). Duplicate root ids inside one judge/document/arm collapse to one
independent root cause while preserving the summed raw occurrence count; a
conflicting classification fails closed. `resolved` entries are excluded from
remaining `must_fix`/`polish` totals and deliverability penalties while counting
in `improved`, net gain, destruction denominator and lookup-improved burden.
The full rule anchors, class definitions, `needs_lookup` boundary and schema
example live in [burden-rubric.md](burden-rubric.md).

The report computes per arm, document-equal weight, paired 10,000-resample
bootstrap 95% CI: document deliverable rates (zero `must_fix`, at most one
`polish`, combined); `must_fix` density per 1,000 non-empty source scalars by
independent root cause and by raw occurrence; net gain
(`improved - broken_regression`) and destruction rate (`broken /
improved`) both ways; `must_fix` lookup burden counts, density, outcome split
and net change; minimal edit characters (labelled as edit distance, not work
time); and tokens, LLM calls, latency p50/p95, failure, timeout and abstention
rates from the run records. Tables cover overall, layer, direction, split and
each stratum label. `minimal_edit_chars` is never converted into work time.

```bash
$PY scripts/eval_quality_v2.py score-burden \
  --annotations "$EVAL_SCRATCH/blind/burden.jsonl" \
  --runs "$EVAL_SCRATCH/run/runs.jsonl" \
  --corpus "$EVAL_SCRATCH/corpus/corpus.jsonl" \
  --out "$EVAL_SCRATCH/blind/burden.json"
```

When annotations are available, pass `--annotations` (and optionally
`--judge-id`) to `aggregate`; the aggregate output carries the same burden
report under `burden` alongside the preference tables.

## Blind judging and pre-registered aggregation

`export-blind` maps the three arms onto anonymous `A/B/C` per document with a
seeded shuffle and writes a separate reversible key. Packets contain only the
source, the layer/direction, the blind ID and each candidate's final `output`.
First answers, segment evidence and call metadata stay in private runs.
Assess drafts separately from final-output judging.
Judges receive packets with `--corpus` attached so the source is
visible. When `--terms-db`, `--knowledge-db` or `--fact-cards` is given (which
requires `--corpus`), every packet also carries an objective `official_facts`
card extracted from the source text and read-only reference data, independent
of every arm's output; the key records its SHA-256 per packet. The card is
bounded to 64 deterministic facts ordered by type priority (`entity` > `term`
> `alias`, other cards after) and descending surface length, and gives all
blind judges the same official evidence condition.

Judge records (JSONL):

```json
{"blind_id": "blind-0001", "judge_id": "j1", "judge_kind": "model",
 "verdicts": {"A:B": "A", "A:C": "tie", "B:C": "C"}}
```

Arbitration records, kept apart by arbiter kind:

```json
{"blind_id": "blind-0001", "pair": "A:B", "arbiter_kind": "human",
 "arbiter_id": "owner", "verdict": "A"}
```

The pre-registered rules, applied by `aggregate`:

- win `+1`, tie `0`, loss `-1`;
- an arm that failed scores `-1` against a succeeded arm;
- **two failed arms are a `0` tie**, and each arm's failure is also counted in
  its failure rate;
- two agreeing judges are accepted;
- one win plus one tie is `±0.5`;
- one win plus one loss is `needs_arbitration`; a human arbiter is preferred
  over a model arbiter and **human and model arbitration are tallied
  separately**; an unresolved pair contributes `0` and is counted;
- each document has equal weight; the mean is reported with a 10,000-resample
  paired bootstrap 95% CI over documents, with separate tables for
  `unseen_real`, `official_bilingual`, `user_memory_closed_loop`, `en_to_zh`
  and `zh_to_en`;
- major-error density is per 1,000 non-whitespace source scalars, never per
  token or per byte.

```bash
$PY scripts/eval_quality_v2.py export-blind --runs "$EVAL_SCRATCH/run/runs.jsonl" \
  --corpus "$EVAL_SCRATCH/corpus/corpus.jsonl" --seed 20261214 \
  --terms-db "$TERMS_DB" --knowledge-db "$KNOWLEDGE_DB" \
  --out "$EVAL_SCRATCH/blind/packets.jsonl" --key-out "$EVAL_SCRATCH/blind/key.json"
$PY scripts/eval_quality_v2.py aggregate --key "$EVAL_SCRATCH/blind/key.json" \
  --judges "$EVAL_SCRATCH/blind/judges.jsonl" --runs "$EVAL_SCRATCH/run/runs.jsonl" \
  --corpus "$EVAL_SCRATCH/corpus/corpus.jsonl" \
  --annotations "$EVAL_SCRATCH/blind/burden.jsonl" \
  --out "$EVAL_SCRATCH/blind/aggregate.json"
```

## Two-judge agreement and reconciliation (`score-agreement`)

Before release, two independent judges annotate the same Dev/calibration
items. `score-agreement` (alias `reconcile-judges`) computes the main Cohen's
kappa on the fixed closed grid `(doc_id, arm, root_cause_class)` (all six
classes per document/arm) using the highest residual severity
(`must_fix`/`polish`/`absent`; `resolved` is not residual and labels absent),
so `(absent, absent)` true negatives are always included. It also reports the
paired agreement rate, `root_cause_id` match rate/F1, matched-unit
`(severity, root_cause_class)` agreement rate and matched-only severity kappa.
A kappa below `--min-kappa` (default **0.6**) writes the report and exits
non-zero (3) with a message to calibrate the rubric before release; a
calibration set with no problem units (`units == 0`) also fails closed with
`cohen_kappa: null`, `gate.passed: false` and exit code 3.
The report reconciles every disagreement into four categories:
`counting_unit_or_dedupe`, `severity_threshold`,
`official_fact_check_difference` and `true_disagreement`, including a count
difference table between the two judges and an optional explicit
reconciliation JSONL override. Conflicting explicit `divergence_category`
values on one matched root fail closed. See [burden-rubric.md](burden-rubric.md).

```bash
$PY scripts/eval_quality_v2.py score-agreement \
  --annotations "$EVAL_SCRATCH/blind/burden.jsonl" \
  --out "$EVAL_SCRATCH/blind/agreement.json"
```

## Limitations

- The memory probes are synthetic probes built on top of official bilingual
  sources; they test context handling, not a real owner glossary file.
- The Direct arm is one prompt. It is a strong baseline, not a proof that no
  prompt could do better.
- Judge quality is gated by the two-judge root-cause kappa check and the four
  divergence buckets, but the gate is only as good as the calibration set;
  the raw verdicts and annotations stay separate from the merged score.
- The burden rubric's `minimal_edit_chars` is a character edit-distance proxy,
  not a measurement of human work time or labour cost.
- `thinking=disabled` is pinned for all arms. A run that wants another budget
  must change the explicit policy, not the environment quietly.
