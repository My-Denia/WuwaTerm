# ADR 0027: Official localized term surfaces (`localized-terms-v1`)

- Status: Accepted (schema, builder, lookup and HTTP contract)
- Date: 2026-12-14
- Extends: [ADR 0004](0004-sqlite-terminology-data.md),
  [ADR 0009](0009-http-api-adapter.md)
- Related: [ADR 0006](0006-dictionary-first-before-llm.md),
  [ADR 0025](0025-knowledge-evidence-and-prompt-references.md)

## Problem

`terms.db` pairs one Chinese surface with one English surface. The pinned
upstream WutheringData checkout also carries official Japanese and Korean
MultiText for the same text keys: on the 3.8.0 snapshot 99.86% of extracted
rows have a Japanese surface, 99.74% a Korean one, and 99.73% have all four.
Players and translators look terms up in those languages, and today the
service cannot answer at all.

Four constraints shape how that data may be added:

1. **Existing readers must not move.** `terms` is read whole
   (`SELECT * FROM terms`), indexed by `zh_norm`/`en_norm`, and its row shape
   is what term locking, review, the dictionary identity and the companion
   knowledge database's `terms_db_revision` are built on.
2. **Identity must stay stable.** Core's review basis, the companion
   knowledge binding and a personal translation memory are keyed to the
   Chinese/English dictionary revision, so that revision must not move when a
   localization appears, while a localization change must still be detectable.
   Client-side `.wuwaterm` segment caches are a separate matter: their basis is
   a six-tuple that also records the dictionary `schema_version`, so the
   schema-2 to schema-3 upgrade itself costs them one re-review (see the
   Consequences).
3. **The script cannot decide the language.** 今汐 is a valid Chinese name and a
   valid Japanese one, and a kanji-only query would be misread as Chinese by
   any heuristic.
4. **Memory belongs to the builder.** Each full MultiText is ~220 MiB in
   Python; four of them resident at once is a builder OOM risk, and the runtime
   must not hold the localization table in memory to answer one query.

## Decision

1. **A side table, schema 3.** `term_localizations(term_id, lang, surface,
   normalized)` with `PRIMARY KEY (term_id, lang) WITHOUT ROWID`,
   `REFERENCES terms(id) ON DELETE CASCADE`, `CHECK (lang IN ('ja','ko'))`, and
   `idx_localizations_lookup(lang, normalized)`. `terms`, its indexes and every
   reader of it are unchanged. A schema-2 database still loads and serves the
   Chinese/English dictionary; only the localized capability is withdrawn.
2. **Two revisions, not one.** `dictionary_revision` / `terms_db_revision` keep
   hashing exactly the term rows they always hashed. A separate metadata key,
   `localized_terms_revision`, hashes sorted
   `(term identity, lang, surface, normalized)` rows, keyed by the term's stable
   unique columns rather than `terms.id`, so renumbering rows does not move it
   while any content change does.
3. **Serial, filtered extraction.** After the Chinese/English records are
   complete (including derived rows), the builder collects their `text_key`
   set, then reads Japanese and Korean one at a time, keeping only matching
   keys and dropping the raw array before the next language loads. Surfaces go
   through the same `clean_source_text` (rich-text tags, `dnt/`) and
   `normalize_text` (NFKC, whitespace removal, casefold) as the Chinese/English
   sides. A key with no localized text gets no row: never an empty string,
   never a guess from a same-named row, never a machine translation.
4. **Explicit-language exact lookup.** `source_lang` is required and is one of
   `zh | en | ja | ko`; the script of the query is never used to infer it.
   Chinese/English queries read the existing normalized columns, Japanese/Korean
   queries read the new index, both bounded by the same answer ceiling as
   `GET /v1/terms` (5). Each match carries the row's full
   `{zh, en, ja, ko, category}`, with `null` for a language the source does not
   localize, ordered deterministically so homonyms are stable.
5. **`GET /v1/terms/localized` and a data-gated capability.** The endpoint keeps
   the `meta` scope and the `/v1/terms` envelope conventions. `localized-terms-v1`
   is advertised in `GET /v1/capabilities` (and the opt-in `/v1/meta` block)
   only when the mounted database has a readable, non-empty localization table;
   otherwise the endpoint answers `503 localized_terms_unavailable` instead of
   an empty result that would read as "no such term". It needs no model, so it
   is independent of the LLM configuration.

## Consequences

- Term locking, translation, review and the knowledge database are untouched:
  no Japanese or Korean surface ever enters a lock, a prompt or a review
  constraint. This is a lookup surface only.
- Adding localizations to a dictionary leaves `terms_db_revision` identical.
  Core's `POST /v1/reviews` `resolution_context`, the companion `knowledge.db`
  binding and the Web/Windows personal translation memory (bound only to
  `terms_db_revision`) all stay valid across the upgrade, and a client that
  needs to know whether localized data changed reads
  `localized_terms_revision`.
- The `.wuwaterm` v3-v5 segment review cache in the Web and Windows clients is
  the one thing that does expire: its basis six-tuple includes the dictionary
  `schema_version`, so moving from `"2"` to `"3"` invalidates it once and the
  segments are reviewed again. Nothing is lost or rejected - a manuscript is
  not dropped, only its cached segment results are re-run. Once the database is
  schema 3, later Japanese/Korean table changes move neither `schema_version`
  nor `dictionary.revision`, so they no longer invalidate those caches.
- Matching is exact only. There is no fuzzy, pinyin or romanized Japanese/Korean
  path, and no cross-language substring matching; a normalized surface either
  equals the stored one or it does not.
- 18 rows stay unlocalized by design (15 derived `tier-base:` item rows and 3
  fixed announcement pairs with no upstream MultiText key). They answer with
  `null` surfaces.
- A schema-2 deployment keeps working after a runtime-only update; it just
  does not advertise `localized-terms-v1` until a schema-3 `terms.db` is
  promoted.
- `runtime_update` accepts both table sets, so it can validate and keep serving
  either database version.

## Evidence

- `src/wuwaterm/db.py` — `SCHEMA_VERSION`, `SCHEMA`,
  `compute_localized_terms_revision`, `insert_records`.
- `src/wuwaterm/builder.py` — `load_arikatsu_localization_texts`,
  `attach_arikatsu_localizations`.
- `src/wuwaterm/lookup.py` — `TermService.lookup_localized`,
  `localized_terms_available`, `LocalizedTermsUnavailableError`.
- `src/wuwaterm/application.py` — `CAPABILITY_LOCALIZED_TERMS`,
  `lookup_localized_terms`.
- `src/wuwaterm_api/routes/dictionary.py`,
  `src/wuwaterm_api/schemas.py` (`LocalizedTermsResponseBody`).
- `scripts/verify_db.py` (`--require-localized-terms`,
  `--allow-legacy-schema`), `docs/api/openapi.json`.
- `tests/test_localized_terms.py` — builder to HTTP end to end;
  `tests/test_db.py` — verifier contract.

## Amendment (2026-12-20): Optional native `zh-Hant` surfaces in schema 3

Without changing `schema_version = "3"`, `localized-terms-v1`, or the
`terms_db_revision` / `localized_terms_revision` algorithms, `term_localizations`
now also allows `lang = 'zh-Hant'` (`LOCALIZED_TERM_LANGS = ("ja", "ko", "zh-Hant")`,
`CHECK (lang IN ('ja', 'ko', 'zh-Hant'))`). The builder reads
`Textmaps/zh-Hant/multi_text/MultiText.json` serially by exact TextMap key (no
script-conversion library), lazily resolving `RedirectDbIndex=1` from
`multi_text_1sthalf/MultiText.json` and skipping mask-only placeholders. Both
`Textmaps/zh-Hant/multi_text/MultiText.json` and
`Textmaps/zh-Hant/multi_text_1sthalf/MultiText.json` are included in
`ARIKATSU_REQUIRED_SOURCE_FILES` so HTTP source downloads fetch and digest-check
them like `ja`/`ko` and the `multi_text_1sthalf` redirect tables. When a
synthetic fixture lacks `Textmaps/zh-Hant`, extraction skips it without error;
`REQUIRED_LOCALIZED_TERM_LANGS` stays `("ja", "ko")` so pre-existing schema-3
databases still pass `verify_db.py --require-localized-terms`, while partial
`zh-Hant` imports fail the coverage floor when any `zh-Hant` row exists. On the
3.8.0 snapshot, 13,047 / 13,083 terms (99.72%) receive a native `zh-Hant`
surface, 9,906 (75.93%) differ from `zh-Hans`, and the vacuumed database grows
by 0.94 MiB. Exact dictionary lookup (`TermService.lookup_exact` / `lookup` /
`term_text`) checks a snapshot-scoped `zh_hant_exact_index` only after the
canonical `zh_norm`/`en_norm` index misses; localized lookup keeps the strict
`zh | en | ja | ko` wire contract unchanged and matches `zh-Hant` under
`source_lang = "zh"` after canonical `zh-Hans` rows.

## Amendment (2026-12-21): Review-side `zh-Hant` attribution and Hant-only bases

Review-v2 reuses the same native attribution as translation locking instead of
introducing a second notion of which term a Traditional surface belongs to.
`ReviewSnapshot` carries the `lang = 'zh-Hant'` rows read in the same SQLite
transaction as the entries, so one request can never mix dictionary revisions.

- Review-v2 admits Hant surfaces on both sides. On a Chinese target
  (`direction = "zh"`), a Hant spelling is an occurrence of its canonical
  `(zh, en)` candidate only when every owner of that surface shares that one
  pair; a surface shared by two senses credits neither, even when both write
  the same simplified Chinese form, and an explicit `official_pair` selection
  is restricted to the selected pair. On the source side, a Hant surface joins
  the review scanner as an alias of its owners only when no exact row already
  owns it, so its candidates stay the canonical `(zh, en)` pairs and its span
  is the submitted position. One automaton still makes the longest match win,
  and a shared source surface keeps every owner selectable. Only a Hant-only
  alias inherits per-owner exclusions: automatic assertion withholds an owner
  excluded as an ordinary word while an explicit choice may still select it,
  and an exact surface keeps the original surface-level rule. A shared alias
  is excluded only when every owner is covered by the union of the fixed
  metadata exclusions and a user's not-a-term choice. Hant surfaces also join
  the target surface lookup. Japanese/Korean surfaces stay out. review-v1 keeps
  its frozen simplified/English scanner and target reading, and has no
  matcher basis.
- Review-v2's `matcher_revision` is exactly `MATCHER_REVISION` when the
  snapshot has no Hant rows, and otherwise a SHA-256 over the lexicon revision
  plus the Hant-only attribution revision. The attribution revision hashes
  sorted `(stable term identity, surface)` rows, never `terms.id`, so
  renumbering does not move it. A `zh-Hant` change expires stored resolution
  contexts; Japanese/Korean changes do not. The `dictionary_revision`,
  `terms_db_revision` and `localized_terms_revision` algorithms, and the
  companion `knowledge.db` / personal translation memory bindings, are
  unchanged.
- The translation cache key (`SentenceTranslator.dictionary_identity_digest`)
  appends the same Hant-only digest when it exists. A side-table-only change
  that skipped a metadata refresh therefore cannot reuse a cached translation,
  while Hant-free databases hash exactly the payload they always did.

## Amendment (2026-12-24): Translation folds the text instead of listing spellings

Until now translation matched the stored `zh-Hant` surfaces as sources of their
own, so a traditional manuscript had to spell a name exactly as the official
text does. Players also write another variant (`維裡奈` for `維里奈`, `西昇` for
`西升`) or mix the scripts (`潜謀`), and every such name was missed.

Translation now folds the text once and searches it for the simplified name.
`name_boundary.json` already carried a one-for-one character map read off the
official parallel text; it is applied to the search copy only, which has the
same length, so spans still point at the submitted text. A stored surface is no
longer a source when it has one official name and the simplified surface it
folds to has that name only. Every other surface still is one, matched as
written:

- another wording (`迷霧` for `米丝蒂`), which no character map can reach;
- one of several names of the simplified surface: `巧手烹調` is `Skillful Cooking`,
  while `巧手烹调` is also `Life Skill`;
- a surface with several official names (`父親`, `母親`): offered to a model,
  never locked. Folding alone would have locked it as whichever row is preferred.

Where two names of one length overlap, one the text spells out goes before one
that only folding finds, so `小九離開` keeps `小九` (Jiu) and is not cut into `九离`
(Jiuli). The other side of that rule: `歲主角` reads as `主角`, as it did before
this change, although the simplified `岁主角` reads as `岁主`.

A character that simplified lexicon words use too (`著`, `乾`) is not folded in a
search, and a two-character name that only speakers carry accepts only its
official spellings; without that, `競賽裡` contained the speaker `赛里`.

The alternative was a source row for every possible spelling. A name of three
characters with two variants each needs eight rows, the list still misses what
nobody thought of, and the matcher would grow with it.

Measured with the 4.0 databases:

- All official traditional text: 375 references gained and 333 withdrawn. Three
  of the gained ones are wrong (`遞歸` twice, `小小奇蹟`), each a word the
  simplified text misreads in the same way. Lines whose references differ from
  those of their simplified line fell from 1,363 to 975.
- The same text without a model: 311 locks gained, the same three wrong, and 329
  withdrawn. The simplified line locks 310 of the gained ones too, and one of the
  withdrawn (`錄音` in `錄音機`).
- All official simplified text: the 179,544 references are the same.
- Thirteen traditional player manuscripts: eight mentions gained in two of them,
  all right, none lost.
- Time and memory stay as they were: 10,000 characters take 25 to 28 ms from the
  text to the knowledge query (before: 19 to 31), and a warmed process holds
  86.4 MB (before: 88.2).

Exact lookup, `localized-terms-v1`, its candidates and Review-v2 still compare
the stored surfaces; the database and its revisions do not change.
