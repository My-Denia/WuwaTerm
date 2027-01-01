# ADR 0029: Evidence ledger and structured domain knowledge

- Status: Accepted (engine, data contracts and HTTP behavior); the opt-in
  document brief was retired on 2026-12-23
  ([ADR 0026 revision](0026-long-document-ledger-anchor.md))
- Date: 2026-12-21
- Translation admission superseded by [ADR 0031](0031-unified-lexicon-and-conditional-glossary-translation.md).
  The knowledge tables and query contracts remain in force.
- Amended by [ADR 0030](0030-document-translation-engine.md), which replaced
  decision 4 (the compatibility path is removed).
- Revised 2026-12-25: corrective calls only restore missing content. The
  term-driven repair, the evidence ledger whose obligations it read, and the
  `check_tag_binding` part of decision 5 were retired; see
  [Revision 2026-12-25](#revision-2026-12-25).
- Extends: [ADR 0025](0025-knowledge-evidence-and-prompt-references.md),
  [ADR 0026](0026-long-document-ledger-anchor.md),
  [ADR 0027](0027-localized-official-term-surfaces.md),
  [ADR 0028](0028-localized-term-candidates.md)
- Related: [ADR 0004](0004-sqlite-terminology-data.md),
  [ADR 0006](0006-dictionary-first-before-llm.md),
  [ADR 0017](0017-contextual-term-references.md),
  [ADR 0019](0019-document-context-and-human-precedents.md),
  [ADR 0022](0022-deterministic-structure-checks.md)

## Problem

The 2026-12-18 evaluation of the translation pipeline found five problems
that were coupled, not independent:

1. **Long text was split by the wrong ruler.** The application path segmented
   at 1,800 scalars, the cross-repository `segmentation-v1` unit. A 10k–50k
   manuscript became 7–35 segments, each paying the full system prompt and
   rebuilding its term context. The only cross-segment memory was a rendering
   ledger that also carried unconfirmed model guesses, so one wrong first
   guess could pollute every later segment, and a post-verify repair judged
   one segment with no idea what the document had already settled.
2. **The default artifact carried what the default path never reads.** The
   parallel TextMap corpus made the default `knowledge.db` 291 MB, even
   though the G4 default path queries entity knowledge and skips parallel
   retrieval. Every build paid for tables that most deployments did not use.
3. **Official background was a flat surface.** Entity knowledge was a name
   and a gloss. Nothing recorded that a character is addressed as `she`, that
   a surface has competing senses in different field roles, or which official
   card a hit came from, so discourse, gender and capability were inferred
   from the name alone.
4. **Traditional Chinese missed.** Terms and aliases were stored under
   simplified surfaces only, so a Traditional Chinese document failed to
   match official terms that differed only by script.
5. **The same mention was decided in four places.** Prompt admission,
   reference export, revision tracking and post-verify each re-derived which
   terms mattered. A KB line trimmed for budget could still leave a prompt
   reference or a post-verify obligation behind, and a revision could be
   recorded for evidence that was never rendered.

## Decision

1. **One immutable evidence assembly per request.**
   `evidence.EvidenceLedger` is the single record of one request's mentions,
   each graded `required`, `preferred`, `optional` or `none`. Post-verify
   reads only `required`, conditional review wording only `preferred`, and
   soft dictionary/KB evidence stays `optional`. The ledger validates itself:
   duplicate mention ids are rejected, and every mention surface must equal
   the source slice at its span, so a ledger cannot describe text the request
   did not send. `translation_plan.assemble_request_evidence` builds it and
   the final knowledge block together exactly once, and
   `CompactDomainKnowledgeRender` is the immutable result: `selected_candidates`,
   `lines`, `body`, `block` and `references` describe the exact same rendered
   entries, plus read-only background facts for already locked entities.
   Its dynamic lines stay within 15% of the source's estimated mixed-script
   tokens, with a 120-character floor for a short source, a 400-character
   ceiling up to 1,500 source scalars that scales smoothly to 800 beyond, and
   the token ratio as the hard limit *(historical decision: superseded by the
   200/800-character ceiling in PR #751, which was removed on 2026-12-26;
   `docs/architecture.md` states the current bounds)*.

   *Revised 2026-12-25:* official descriptions and `senses:` hints no longer
   render. A description only appeared on a contested surface, where game
   prose usually means the ordinary word. In the 12 development articles,
   prepared as 14 whole-document requests, all 5 descriptions explained the
   wrong sense (`印象` "impression" came with a skill resource, internal
   markup included), and all 6 `senses:` hints only repeated the target in
   lowercase next to internal role names. `/v1/knowledge/query` still returns
   descriptions and `/v1/knowledge/inspect` still reads `kb_senses`. Bring them
   back only with a selector that is right for at least half of the surfaces it
   annotates.

   Prompt bytes,
   `prompt_references.items`, the call's `knowledge_revision` and post-verify all
   consume that one render, so a line dropped for budget cannot leave a
   reference, a revision or a term obligation behind.

2. **`knowledge.db` v6 adds the official archive and mined tables.**
   `KB_BUILDER_VERSION` is `6`. `kb_dossiers` stores one row per official
   card (names in three scripts, pronoun, relations, a bounded summary),
   `kb_senses` stores competing translations per surface and field role with
   multi-translation/multi-role flags, `kb_phrases` stores verified official
   compound phrases with support, Dice and PMI, and `kb_surface_prior` stores
   how often a surface was contextually linked to an entity. The native
   `official_zh_hant` alias kind maps a Traditional Chinese spelling onto the
   same entity. `kb_surface_prior` is a negative-sample gate, not a score:
   a CV name is a *hard* shield only when no stronger evidence exists for the
   surface, a core official field family or a heavily linked surface always
   wins, and an ordinary non-core word with a low prior is only soft-shielded.
   The parallel corpus becomes opt-in: `build-kb` writes `parallel_text`,
   `parallel_fts` and `dialogue_occurrence` only with `--with-corpus`,
   `kb_metadata.parallel_corpus` records the artifact shape, and readers,
   verifiers and runtime admission accept both shapes. With the corpus left
   out, the default build measured 86% less build time and a 94.5% smaller
   artifact.

   *Revised 2026-12-25:* `kb_phrases` no longer comes from cutting sentences
   into n-grams and keeping the pieces that co-occur; 73 of 100 sampled rows
   were cut in the wrong place (`放变奏技` for `Intro`). A phrase now has to be
   delimited by the official text itself, in the same way on both sides: a
   whole short line, a colour or link tag, brackets or quotes. The running
   text then has to confirm the pair (at least five rows, Dice 0.60, and the
   English capitalised inside a sentence, which button captions are not). The
   qualifying first part of a compound name (`恒谐` of `恒谐·偏移`) is added
   when two names share it and it reaches Dice 0.80; the generic second part
   (`偏移`, `技能`) is not. A
   term the official text never delimits alone, such as `伤害加成`, is
   therefore absent, and so is `谐度` = `Tune`: standing alone, `谐度` is
   officially `Tunability`. Splitting off every first part that several names
   share would also recover `星炬` = `Startorch` and `深空` = `Spacetrek`, but
   about 10 of the 38 names it adds are cut in the middle (`第二章第` =
   `Chapter II Act`). Prompt admission checks a phrase against the whole request
   before the 8-candidate limit applies, not after.

   Translation no longer puts bilingual examples into prompts. The opt-in
   `WUWATERM_TRANSLATION_PARALLEL_EXAMPLES` stayed off pending acceptance on
   unseen articles; the trial did not show less editing work, so its
   retrieval (`corpus_retrieval`, `parallel_example`) and switch are removed.
   The corpus itself stays: the builder writes it, `/v1/knowledge/inspect`
   answers official bilingual lines from it, and
   `scripts/verify_knowledge_db.py` checks it.

3. **Native `zh-Hant` terms join locking without a second answer.**
   Schema 3's `term_localizations` side table is keyed `(term_id, lang)`, one
   row per term and language, and now also accepts `zh-Hant`. `lookup.py`
   resolves the canonical `zh_norm`/`en_norm` index first and the native
   Traditional index only when that misses, so simplified Chinese stays the
   preferred answer. `LockableSnapshot` resolves each Traditional surface to
   its owner's official `(zh, en)` pair, so `en -> zh` still emits the
   simplified Chinese form. A shared surface arrives as several owners
   ordered exactly like the exact index, and exclusion policy is inherited
   from the simplified owner unless an exact row already owns the surface:
   one ordinary-word alias cannot withdraw an established lock, and one
   Traditional surface cannot silently change another sense's policy.

4. **Long documents get one wider execution window and honest cross-segment
   state.** The application path now segments at
   `DEFAULT_TRANSLATION_SEGMENT_LIMIT = 4500` scalars (environment override
   `WUWATERM_TRANSLATION_SEGMENT_LIMIT`, validated to 400..12000), while
   `segmentation.SEGMENT_LIMIT = 1800` stays the cross-repository
   `segmentation-v1` wire contract. Automatic renderings no longer propagate
   across segments: only `official` and `user` entries cross, through the
   confirmed-only `DocLedger`.
   (This window and `DocLedger` were later removed with the old long-text
   path; [ADR 0030](0030-document-translation-engine.md) holds the current
   policy.)

5. **Layer-1 structure checks feed the repair decision.** `check_tag_binding`
   verifies that an objective anchor (a number, percentage, Latin/code token
   or caller-supplied official entity mapping) stays inside its source inline
   tag when the matching tag pair survives in the target, while allowing legal
   bilingual reordering. It remains separate from `check_segment_structure`,
   so `structure-check-v1` wire contracts are unchanged. Post-verify now
   includes it with the ledger's entity pairs, and compares damage before and
   after the retry by exact rule *and token occurrence*: a retry that fixes one
   lost tag while losing another no longer looks equal. A one-paragraph source
   with several lines also folds interior blank lines deterministically before
   regrouping, with no extra model call, because such a source has no blank
   line to restore; every non-empty line, including lock placeholders, stays
   verbatim.

### Explicit retentions

The owner's rule is to retire an old path only when its replacement is
verified, not because a newer one exists. These stay:

- **`term_preparation._lullaby_reads_as_song`.** A lowercase `lullaby` in a
  singing or humming sentence (`singing a lullaby`, `the lullaby her mother
  used to sing`) is ordinary English, not the official `安魂` / `Lullaby` row.
  Only that one pair, exact spelling and local grammar of one occurrence is
  withheld, inside a fixed 64-scalar window clamped to the occurrence's own
  paragraph; every other meaning keeps its reference. The structured archive
  adds evidence; it does not answer this ordinary-language question.
- **`domain_knowledge.is_homograph_risk_surface`.** Single CJK characters,
  ordinary two/three-character words and English homographs still require
  domain context before they may lock or be promoted in a prompt. The v6
  surface prior can *suppress* a candidate; it cannot replace the positive
  context requirement, and deleting the gate would let `心`, `Echo` or `Star`
  lock as names in ordinary prose.
- **Bigram short n-grams and the FTS trigram channel.** `kb_short_ngrams`
  (2-character stems and 1-character surfaces) and `kb_fts_trigram` (3+
  scalars, substrings included) are the shared partial-recall channels for
  every entity, not only archive rows. The v6 dossier/sense/phrase tables are
  late supplements ranked above a gloss; they do not reproduce partial
  matching, and retiring the channels would lose recall the structured tables
  never had.

  *Measured 2026-12-26, translation only* (62 public drafts and 665 of their
  paragraphs, 4.0 database). Partial and graph hits never reach a translation
  prompt; only exact names do. Their scores still decide which exact names fit
  the budget, so skipping the full-text and graph queries changes 5 drafts and 2
  paragraphs: the correct `Basic Attack DMG` = `普攻伤害` is lost, a wrong
  `Flight` = `翱翔` is added, and the rest is the order of names or a repeated
  line. It saves about 4 ms per paragraph. Skipping the short n-grams as well
  loses exact two-character names in drafts that use up the 4,096 alias probes.
  That combined ablation did not isolate graph expansion.

  A [graph-only replay](https://github.com/My-Denia/WuwaTerm/actions/runs/52112687089)
  changed none of 850 final requests across simulated player queries, Echo
  skill descriptions and short dialogue samples. For [related entity pairs](https://github.com/My-Denia/WuwaTerm/actions/runs/52112213093)
  it changed one of 600 requests. These are message comparisons, not quality
  judgments. Translation retains full-text and short n-gram retrieval but
  skips graph expansion. Interactive lookup still exposes related entities.
- **`ContextBefore`.** The bounded previous-segment pair (at most
  `MAX_CONTEXT_SCALARS` per side) travels in the `/v1/translations`
  request context (`context.before`) and as read-only background in semantic
  review, where it is never reviewed. It is part of the published HTTP
  contract that clients already use; nothing in this wave replaces it, so it
  stays until a replacement is designed and adopted.

## Consequences and migration

- **`knowledge.db` must be rebuilt for v6.** `KB_BUILDER_VERSION = 6` and the
  identity fingerprint are part of the artifact identity, so this is not a
  runtime-only change: a deployment that wants the structured tables, the
  `official_zh_hant` aliases or the corpus-free default must rebuild with
  `wuwaterm-builder build-kb --atomic` (add `--with-corpus` only if knowledge
  inspection should answer bilingual lines) and deploy that artifact. The reader still opens a v5
  artifact: the structured tables are optional and older entity evidence keeps
  serving. Runtime-only admission requires the current identity and the
  complete table set, so rebuild in a coordinated full deployment before
  using `--runtime-only` again.
  *Revised 2026-12-25:* the fingerprint hashes the builder version, the
  schema version, the packaged curated-alias digest and now
  `KB_CONTENT_VERSION`, which is raised when a build writes different rows
  from the same official data. `KB_BUILDER_VERSION` stays 6 for such a change:
  the Windows client updates Core in place only between equal builder versions.
- **`terms.db` stays schema 3.** The `zh-Hant` rows are optional rows in an
  existing side table; a schema-2 database is still readable for
  Chinese/English work, and the localized capability is the only part that
  needs schema 3. No new table, column or index is required.
- **The `/v1` HTTP contract is unchanged.** `/v1/translations` keeps its
  request and response shapes: the 4,500 window is internal segmentation.
  `/v1/terms/localized` keeps its strict
  exact key sets; `zh-Hant` only widens matching under `source_lang = "zh"`.
  `/v1/reviews` keeps `context_before`.
- **The evaluation harness keeps its prod pin comparable.**
  `_legacy_g4_options` inspects the translator signature and passes the
  retired G4 switches explicitly only when the pinned production checkout
  still defaults them to `False`; the current build no longer accepts those
  arguments and receives nothing. `eval_quality_v2` therefore compares the same
  policy on both arms without keeping a rollback switch in the product.
- **Cost and size move in the intended direction.** The default KB artifact
  is 94.5% smaller and 86% faster to build; the 4,500 window measured 16/16
  single-shot translations on the Dev-16 run (46,902 scalars), with calls
  down 34 to 16 and repeated system-prompt tokens down 6,442 to 3,020, and no
  hard cuts. The 2,000-character long-text split gate and the public API
  limits are unchanged.

## Revision 2026-12-25

An offline replay of 2,370 recorded first drafts and their 13 corrective
answers, 6 more corrective answers from a separate knowledge-card run, and 14
days of production logs showed what the post-translation repairs actually did.

- **Term-driven repair.** Production logged no term-driven retry. Every
  reference a request can carry is graded `preferred` or `optional`. Locked
  names, which only `zh->en` requests carry, are graded `required`
  but do not need the repair: the placeholder restore puts them back and every
  retry repeats the locks. None of the recorded retries was term-driven. The
  repair, its position analysis and the guards that protected
  drafts from its retries were removed. One of those guards had also rejected a
  retry that restored two lost paragraphs.
- **Gender switches.** `{Male=his;Female=her}` holds translatable text. Asking
  for the source token back wrote the English values into the Chinese
  translation in 6 of those 13 answers, 5 of them over a correct Chinese
  switch. A changed switch, like a placeholder the source does not have, no
  longer starts a repair.
- **`check_tag_binding`.** It fired on one segment, in three of the
  knowledge-card answers. The misplaced tag it found was real, and no retry
  fixed it. The paired-tag delivery check is unchanged and still rejects lost,
  mismatched or re-parented pairs.
- **Evidence ledger.** With the term-driven repair gone, nothing read
  `EvidenceLedger`, its mentions or their grades, so `evidence.py` and the code
  that filled the ledger were removed. The requests built from 469 recorded
  source texts are byte for byte the same without it.
- **What stays.** One corrective call for missing paragraphs, a lost ordinary
  placeholder, broken tags or markup without words; the lock placeholder retry;
  and rejection of an answer whose paired tags are still broken. Both retries
  repeat the whole first request, so a restored passage keeps its official
  names and personal terms.

Of decision 1, the single admission pass and the single
`CompactDomainKnowledgeRender` stay, now built by
`translation_plan.assemble_domain_knowledge`. Everything it says about the
ledger, obligations and post-verify is history.

## Evidence

- `src/wuwaterm/translation_plan.py` - `assemble_domain_knowledge`,
  `CompactDomainKnowledgeRender`, `build_translation_prompt` single render.
- `src/wuwaterm/domain_knowledge.py` - mixed-script token estimate, 15%
  ratio, 400/800 character cap *(historical: removed;
  see `docs/architecture.md` for the current bounds)*, homograph gate.
- `src/wuwaterm/knowledge_db.py` - `KB_BUILDER_VERSION`,
  `KB_CONTENT_VERSION`, structured schema, `decide_surface_shield`,
  `kb_builder_identity_mismatches`,
  `normalize_kb_script`.
- `src/wuwaterm/knowledge_builder.py` - archive/mined rows,
  `official_zh_hant` aliases, `--with-corpus` shape and metadata.
- `src/wuwaterm/knowledge_mining.py` - surface prior targets and CV shield
  rows.
- `src/wuwaterm/knowledge_runtime.py` - structured reads, negative shield,
  phrase admission.
- `src/wuwaterm/lookup.py` - `zh_hant_exact_index`, `build_lockable_snapshot`,
  exclusion inheritance.
- `src/wuwaterm/structural_checks.py` - `paired_tag_integrity`,
  `same_tag_repair_body`.
- `src/wuwaterm/sentence.py` - `_repair_is_better`, `_structure_damage`,
  `_collapse_blank_lines`.
- `src/wuwaterm/doc_ledger.py` - confirmed-only `DocLedger` and its bounded
  anchor projection.
- `src/wuwaterm/application.py` - `DEFAULT_TRANSLATION_SEGMENT_LIMIT`,
  confirmed renderings into the segment ledger.
- `tests/test_knowledge_base.py`, `tests/test_v6_kb_translation_wiring.py`,
  `tests/test_localized_terms.py`, `tests/test_doc_ledger.py`,
  `tests/test_document_anchor.py`, `tests/test_structural_checks.py`,
  `tests/test_post_verify_repair.py`, `tests/test_application.py`,
  `tests/test_eval_quality_v2.py`.
