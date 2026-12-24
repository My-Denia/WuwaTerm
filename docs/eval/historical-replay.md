# Historical isolation replay

> Harness retired: `scripts/eval_historical_replay.py` and `.github/workflows/historical-replay.yml` were removed after the evidence run concluded (recover from commit `2012e15a`). Recorded results and methodology remain below.

`scripts/eval_historical_replay.py` (manual workflow `historical-replay.yml`)
rebuilds the dictionary and knowledge base from one **historical** WutheringData
pin while the **current** engine runs, with the Core-curated inputs of a
historical Core commit installed in isolation. It exists to answer one question
with evidence instead of memory:

> Given the inputs a past Core release actually used, does today's engine still
> produce a coherent, correctly paired dictionary and knowledge base - and what
> would that historical dictionary have planned for text it had never seen?

## Inputs

All inputs are public; nothing is read from production.

| Input | Default | Meaning |
| --- | --- | --- |
| `--historical-core-commit` | `e5ff365b` | A commit of this repository. Only three of its inputs are replayed. |
| `--data-dir` | required | A WutheringData checkout at that commit's `arikatsu` pin (`9218d612` for the default). `--fetch-data` clones it when absent. |
| `--probe-data-commit` | `a96f6c6e` | A later WutheringData commit. Only its en/zh-Hans MultiText entries for the probe keys are read. |
| `--probe-keys` | `FavorStory_151205_Content,FavorWord_151216_Content` | TextMap keys that must be **absent** at the historical pin and present at the probe commit. |

The default historical Core commit is the v0.18.0-era tree (three commits
after the `v0.18.0` tag) whose `arikatsu` profile pins 3.7.0 (`9218d612`,
resource 3.7.8, changelist 8975829). The default probe commit is the 3.8.0 data
revision (`a96f6c6e`).

On that default historical pin only, the replay also runs the two old narrative
keys `POI_JINKU_14_4` and `POI_JINKU_28_16` as known-person controls in a
separate `old_controls` report section (and a separate job-log block). Each
control reports every word-bounded character name separately, with delivery
computed independently per `(English, old target)` pair and never reused across
targets. Template placeholders and shared ordinary-word stopwords are excluded;
name families outside `RoleInfo`/`FavorRoleInfo` count only with answer
evidence. There is no aggregate "verified" flag, so a hit for one person cannot
make another person look successful. A control with no bounded character name
fails. Other historical pins skip these fixed 3.7 keys rather than forcing them
to exist.

## What is isolated

Installed in process before the builder modules are imported; `src/` is never
modified:

- the `arikatsu` source profile: pinned commit and expected game/resource/
  changelist versions;
- `CORE_TERM_KEYS` (the same dict object is cleared and refilled, so modules
  that already bound it see the historical values);
- `curated_aliases.json`, through the builder's packaged-resource reader.

Nothing else is replayed. The engine code, term extraction rules, knowledge
builder and verifiers are the current tree's. This is an input replay, not a
checkout of the old release, and its counts are not expected to equal the old
release's database counts.

Deliberately excluded, and asserted or documented rather than assumed:

- **current aliases** - reads through the packaged-resource reader are
  recorded only during the build window (the self-check is cleared first),
  must be non-empty and must all hash to the historical file; the applied plus
  skipped curated entries equal the historical entry count;
- **translation cache** - no cache object is constructed; plan probing is an
  offline planning call;
- **document anchors / established renderings** - the probe passes no document
  context, so `plan.context` is `None` and no established rendering can enter.

## What is verified

The replay's `terms.db` is checked with `scripts/verify_db.py` (schema,
metadata against the replayed profile, categories, free-text exclusions,
localized surfaces with the coverage check enabled) and `knowledge.db` with
`scripts/verify_knowledge_db.py` (structure, constraints, foreign keys, lexical
indexes, builder fingerprint). On top of that the report records:

- terms schema version, source commit, game version, term count and terms
  revision;
- knowledge builder version, source commit, entity/alias/context/relation
  counts and `terms_db_revision`;
- pairing: `knowledge.db.source_commit == terms.db.source_commit` and
  `knowledge.db.terms_db_revision == compute_terms_db_revision(terms.db)`.

"No drift" here means the rebuilt pair is internally consistent and carries the
historical provenance - not that it equals a historical production database
hash, which this repository does not have.

## Probe scoring

For each probe key, the English source is planned through the real
`SentenceTranslator.plan_translation` path with the replayed dictionary and
knowledge base. **Every plan is frozen before the Chinese answer is read**, and
the answer is used only for scoring. No model is called.

Each frozen plan also carries what the real prompt builder would deliver: for
every reference occurrence, whether it is actually presented (`locked_term` /
`dictionary_reference`) or `missing`, and separately what the evidence ledger
decided at its exact position (decision and obligation, summarised as a position
strength). Ledger rows are matched to a reference only by true dictionary
channel, canonical `(English, Chinese)` pair and exact span, so archive/KB
entries at the same span (such as a dossier fact beside Zani) cannot mix in;
an unpresented row is graded `not_presented` with no obligation. Locks are
verified against an actual rendered `locked_term` and the ledger's required
position instead of being hardcoded, then merged with references into the same
classification and outcome counts without duplicate or dropped rows. The final
KB render distinguishes soft selected candidates from archive background facts;
KB counts are inventory only. Nothing is inferred from a mention id or from the
reference reason alone. Plan references are then compared on the scoring side
with an independent later-version name table: the official bilingual
`RoleInfo_/Speaker_/FavorRoleInfo_<n>_Name` rows from the later MultiText. The
English and Chinese values come from the same TextMap id, so a pair is bilingual
co-occurrence, not a guess from one side. The English surface must appear
word-bounded in the source text, and Chinese presence is a longest-name match in
the answer, never a bare substring - `莉莉` inside `莉莉贝` does not count. Each
reference gets one of:

- `old_name_correct` (旧名正确供给) - it was presented, the later table still
  gives the old Chinese name for that English key and the answer uses it;
- `old_candidate_wrong` (旧候选误供) - it was presented, the later table gives a
  different Chinese name for the same English key and the answer uses that one;
- `no_candidate` (无候选) - a later name is bounded in the source and used in
  the answer, but no presented reference covered that English key. Only
  character-name tables (`RoleInfo`, `FavorRoleInfo`) count here; Speaker rows
  that are roles, titles or pronouns are reported as unjudged, not as misses;
- `not_presented` (未实际呈现) - the plan carried the reference, but the prompt
  builder did not present it;
- `undecidable` (无法判断) - no bounded source mention, no later-table
  identity, or the answer uses several identities at once.

`same_name_identities` collects same-name old candidates independently of
`plan.references`, from the old dictionary, the independent name table, a
word-bounded source mention and the answer choosing a different later target.
It reports per-position presentation and obligation status. Old KB entity and
relation counts are inventory only: the assessment is always
`not_verified_here`, because a same-name row or any relation count does not
prove that this occurrence is that person. Old translations are aligned by the
canonical `(English, Chinese)` dictionary pair, not by the English key alone,
so one English surface with several old translations cannot count all of them
as one hit. Rendered known names (`old_name_correct`) and missing role-table
names (`no_candidate`) stay visible in the log/details (for example
`Lucilla`), and old controls report each bounded character separately. The
report keeps names and counts only, never source or answer text. Small synthetic
self-checks run before the replay and cover archive/KB exclusion, unpresented
no-obligation, per-target old controls, lock verification and duplicate merge.

Before scoring, `english_context` counts distinct historical English texts
for each exact, word-bounded, capitalized plan surface at its source span.
All input keys and copies of input texts are excluded. Case folding and
whitespace collapsing deduplicate texts. Each text counts once per cue.
The log separates global prompt presentation, the span ledger and the
document-level answer outcome. Only the first 50 merged rows are detailed.

- `surface_docs` measures spelling coverage, including unrelated senses.
- `has_prefix` and `prefix_docs` show whether a capitalized word (optionally
  ending in a period) immediately precedes the mention and how many texts
  repeat that combination. Ordinary words can match as well as titles.
- `neighbor_docs` counts each different capitalized plan surface within
  100 characters of the mention edge in both texts. An empty map means
  no such neighbor in the input. Zero means no historical pair was found.

These are descriptive cues only. Even a repeated title or place cannot
establish a particular old target. Missing overlap also occurs for known
people. Identity stays undecidable, with no filtering or change to the
plan. The answer may agree somewhere else in the document.

`<te href=...>` anchors in the later answer are classified against the
historical dictionary by id first, then surface. The numeric id comes only from
an official `Term<n>_Title` row; numeric ids on other rows (speakers, items)
are a negative control and never resolve an anchor:

- `known_correct` - the historical dictionary has this id with this name;
- `later_mapping` - the id is historical but the later answer uses another
  name for it (a later-version remap);
- `same_name_conflict` - the id is unknown, but the name exists historically
  under another id (same name, different referent);
- `pure_new_name` - neither the id nor the name exists historically.

The id wins when both signals exist, so a later rename is not reported as a
new name. `load_dictionary_index` is itself guarded by a synthetic minimal
collision fixture that runs it for real: a non-Term numeric id must stay
unresolved, and a colliding id must keep only the `Term<n>_Title` row. The
scoring-control self-check runs similar tiny counterexamples before any probe,
and the report records its result.

## Reading the numbers

The report measures **reference agreement and dictionary coverage**. It is not
a translation-quality measurement: no model was called, there is no output
translation to judge, and a `confirmed` reference only means the later official
answer happens to use the same name. Do not present the counts as accuracy or as
an improvement/regression over any model.

Limits worth keeping in mind:

- one probe commit, two default new keys and two default old controls - a spot
  check, not a corpus;
- only names present in the later bilingual name table are classified;
  other new names are not claimed;
- the same-name classification is a heuristic over historical name variants and
  anchor ids, not proof that the later answer is wrong; old KB identity is
  never confirmed here, only reported as inventory counts;
- old controls are a default-pin positive control, not a translation-quality
  score, and are skipped on other historical pins;
- the historical inputs are only the three listed above, so a difference caused
  by engine changes is not attributable to the historical release.

## Running it

Remote (the manual workflow; no secret, no artifact, no production change):

1. Dispatch **Historical replay** with the inputs (defaults are the recorded
   values above).
2. It checks out this repository with full history and no persisted
   credentials, installs the locked CI dependencies (the same
   `uv sync --locked` as CI), and installs the pinned native text-kernel wheel
   after checking it against the release's official `SHA256SUMS` (the locked
   sync does not install it because it is a separate distribution built from
   `crates/`). It then clones the historical WutheringData pin into the runner
   temp directory, fetches the probe commit, builds and verifies both
   databases, and prints the isolation receipt, verification counts and probe
   classes.
3. Read the job log. The JSON report is written under the runner temp directory
   and is intentionally not uploaded.

The workflow installs from source with the same locked CI resolution rather
than pulling a container image. For the record, the
`ghcr.io/my-denia/wuwaterm-builder:v0.32.0` manifest was checked anonymously on
2026-12-21 and is publicly pullable with digest
`sha256:d8d110703fbb9c33d84878ad9c7abad2627464c8b97a07034b1bb12cfbbb045c`; an
operator using that image would miss the numeric scale fix in #648. The
workflow does not depend on it.

Local:

```bash
# Input extraction and isolation only: no data checkout, no build.
python scripts/eval_historical_replay.py --check-inputs

# Full replay against an existing historical checkout.
python scripts/eval_historical_replay.py \
  --data-dir data/wutheringdata \
  --work-dir /tmp/historical-replay
```

The full run builds both databases, which this repository's local rules leave
to remote CI (see `CONTRIBUTING.md`). `--check-inputs` is the local static check.

## Risks and rollback

- The workflow pins the PyO3 `0.4.3` wheel from `v0.32.2` to include the
  numeric scale fix in #648. When the kernel changes, update the release tag
  and wheel filename together to match the source in `crates/`.
- The historical pin must remain available in the public WutheringData
  repository; a rewritten upstream history fails the checkout validation loudly.
- Current engine changes can legitimately change extraction counts; the gate is
  schema, provenance and pairing, not a count copied from an old release.
- Probe keys must stay absent at the historical pin. If upstream later adds
  them there, the one-way guard refuses the probe instead of pretending it is
  new text.
- The job is read-only: it writes only to the runner temp directory, changes no
  production state and publishes nothing. Rollback is deleting this patch
  (the script, workflow and document); no data, deployment or database needs to
  be restored.
