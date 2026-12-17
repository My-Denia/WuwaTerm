# Quality-v2 three-arm evaluation protocol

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
overlap bands, the source SHA-256, a SHA-256 of the full normalized sample
input (split, direction, layer, glossary, memory and profile fields included),
and one whole-corpus manifest SHA-256. The build fails closed if a Dev/Holdout shingle
leak, a family overlap or an old fixture overlap is found. `run` verifies the
full-input digest, so editing a direction or a memory reference cannot pass as
the same corpus.

### Dev / Holdout

The split is by family component, not by sample: families that share an exact
source or are near-duplicates (at least 40 shared 12-scalar shingles, or half
of the smaller text) are unioned first, then roughly one third of components
per layer go to **Dev** (diagnosis and ablations) and two thirds to
**Holdout** (sealed final acceptance). A component gets exactly one split even
when it spans layers, so a memory probe that reuses an official source cannot
sit on the other side of the split from it. A layer with a single component is
reported in `integrity.layers_without_dev_or_holdout` rather than silently
splitting a family.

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
  --out-dir "$EVAL_SCRATCH/run" \
  --terms-db "$TERMS_DB" --knowledge-db "$KNOWLEDGE_DB" \
  --terms-sha256 "$TERMS_SHA" --knowledge-sha256 "$KB_SHA" \
  --prod-src "$PROD_CHECKOUT" --prod-python "$PY" \
  --max-requests 800
```

`--dry-run` uses a local echo transport and needs no credentials. Credentials
come from `WUWATERM_OPENAI_*` or from the Pi provider registry
(`$HOME/.pi/agent/models.json` for the endpoint, `auth.json` for the key); they
are read into memory only. Every result writer refuses to serialize the key or
a key-shaped string.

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

## Blind judging and pre-registered aggregation

`export-blind` maps the three arms onto anonymous `A/B/C` per document with a
seeded shuffle and writes a separate reversible key. Packets contain only the
source, the layer/direction, the blind ID and each candidate's final `output`.
First answers, segment evidence and call metadata stay in private runs.
Assess drafts separately from final-output judging.
Judges receive packets with `--corpus` attached so the source is
visible.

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
  --out "$EVAL_SCRATCH/blind/packets.jsonl" --key-out "$EVAL_SCRATCH/blind/key.json"
$PY scripts/eval_quality_v2.py aggregate --key "$EVAL_SCRATCH/blind/key.json" \
  --judges "$EVAL_SCRATCH/blind/judges.jsonl" --runs "$EVAL_SCRATCH/run/runs.jsonl" \
  --corpus "$EVAL_SCRATCH/corpus/corpus.jsonl" --out "$EVAL_SCRATCH/blind/aggregate.json"
```

## Limitations

- The memory probes are synthetic probes built on top of official bilingual
  sources; they test context handling, not a real owner glossary file.
- The Direct arm is one prompt. It is a strong baseline, not a proof that no
  prompt could do better.
- Judge quality is outside the harness. The aggregation is only as good as the
  two judges and the arbitration, which is why the raw verdicts stay separate
  from the merged score.
- `thinking=disabled` is pinned for all arms. A run that wants another budget
  must change the explicit policy, not the environment quietly.
