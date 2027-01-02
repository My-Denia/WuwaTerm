# ADR 0028: On-demand localized term candidates (`localized-terms-candidates-v1`)

- Status: Accepted (lookup and HTTP contract)
- Date: 2026-12-14
- Extends: [ADR 0027](0027-localized-official-term-surfaces.md)
- Related: [ADR 0004](0004-sqlite-terminology-data.md),
  [ADR 0006](0006-dictionary-first-before-llm.md)

## Problem

ADR 0027 gave the dictionary official Japanese and Korean surfaces and one
lookup rule: normalized equality only. That is the right default for an
authoritative term answer, but it is a poor search box. A player who types
`音` or `음파` and remembers only part of a name gets nothing, even though the
surface is in the database, and a client has no way to ask for a wider net
without inventing its own fuzzy matching over a dictionary it does not hold.

Widening the answer must not widen the contract. Existing Web and Windows
clients validate the localized response with a strict key set
(`{query, source_lang, matches, request_id}` and
`{zh, en, ja, ko, category}` per match), so the exact answer may not gain a
single key - not even `match_kind: null`. The terms database schema is also
frozen at version 3 by ADR 0027: no new table, column or index may be needed
to answer a candidate query.

## Decision

This ADR extends exactly one ADR 0027 boundary - the "matching is exact only"
rule in its Decision 4 and Consequences - to an opt-in candidate mode. Every
other ADR 0027 decision stands unchanged: schema 3 and the
`term_localizations` side table, the two independent revisions, the explicit
`zh | en | ja | ko` source language, the 1..5 answer ceiling, and the rule
that Japanese/Korean surfaces never enter a term lock, a prompt or a review
constraint.

1. **The default answer does not move.** `GET /v1/terms/localized` gains one
   optional query parameter, `match: "exact" | "candidates"`, defaulting to
   `exact`. With `exact` (or with the parameter omitted) the response is the
   original `LocalizedTermsResponseBody` byte for byte, and
   `LocalizedTermMatchBody` keeps its five properties. Only
   `match=candidates` returns `LocalizedTermCandidatesResponseBody`, whose
   matches are `LocalizedTermCandidateMatchBody` with a required
   `match_kind: "exact" | "prefix" | "contains"`.
2. **Three deterministic tiers, strongest first.** The query is normalized
   exactly as before (NFKC, whitespace removal, casefold); kana folding,
   romanization, edit distance and cross-language guessing stay out.
   - `exact`: the existing normalized equality query.
   - `prefix`: only when the deduplicated exact answer is shorter than
     `limit`. A B-tree range (`normalized >= q AND normalized < successor(q)`)
     on the same index, excluding rows equal to `q`. The successor is the last
     Unicode scalar incremented with the suffix dropped; a prefix ending in
     U+10FFFF has no successor and uses an open-ended range, and the UTF-16
     surrogate range U+D800..U+DFFF is skipped because no stored UTF-8 surface
     can start with one. `LIKE` is never used, so `%` and `_` in a query stay
     literal.
   - `contains`: only when the answer is still short and the normalized query
     has at least two scalars. A single-language covering-index scan with
     `instr(normalized, q) > 1`, which is exactly the non-prefix occurrences:
     position 1 means the surface starts with the query (equality included) and
     those rows belonged to the stronger tiers already, so the index scan never
     re-reports them.
3. **Order is part of the answer.** Across tiers: exact, prefix, contains.
   Inside a non-exact tier: shorter normalized source surface first, then the
   stable dictionary order ADR 0027 already uses (`priority`, Chinese
   length, category, source file, source id, row id).
4. **Bounds count meanings, never raw rows.** One normalized surface repeats
   across many source rows (53 measured), so no SQL `LIMIT 5` is used. Each
   tier streams in batches, the four surfaces of a batch are read in one
   query, and a meaning is emitted once with its strongest tier until `limit`
   distinct meanings exist. A wide prefix is therefore never pulled into
   Python whole.
5. **A second, data-gated capability.** `localized-terms-candidates-v1` is
   advertised next to `localized-terms-v1`, under the same gate: a schema-2
   database or an unreadable/empty localization table exposes neither and
   answers `503 localized_terms_unavailable`.

## Consequences

- No schema upgrade, no builder change, no revision change. The candidate
  path opens `terms.db` strictly read-only (`?mode=ro`) like exact lookup and
  never performs read-write hot-journal recovery; recovering a crashed writer's
  rollback journal stays the writer's or operator's responsibility, and
  `terms_db_revision` / `localized_terms_revision` are untouched.
- Old clients keep the strict exact contract; a client opts into the wider
  answer by sending `match=candidates` and validating `match_kind`.
- Prefix and contains answers are lexical, not semantic: a query matches a
  stored surface, and the tier only says how. Japanese and Korean still never
  influence translation, locking or review.
- The contains tier costs one scan of the selected language's index; it is
  skipped for a one-scalar query, and the 1..5 ceiling bounds what is returned,
  not what is scanned.

## Evidence

- `src/wuwaterm/lookup.py` - `lookup_localized_candidates`,
  `_iter_localized_queries`, `_prefix_upper_bound`, `_query_localized`.
- `src/wuwaterm/models.py` - `LocalizedTermCandidate`, `LocalizedMatchKind`.
- `src/wuwaterm/application.py` - `CAPABILITY_LOCALIZED_TERMS_CANDIDATES`,
  `lookup_localized_term_candidates`.
- `src/wuwaterm_api/routes/dictionary.py`,
  `src/wuwaterm_api/schemas.py` (`LocalizedTermCandidateMatchBody`,
  `LocalizedTermCandidatesResponseBody`), `docs/api/openapi.json`.
- `tests/test_localized_terms.py` - tier order in all four languages,
  literal `%`/`_`, the U+10FFFF prefix bound, meaning-level deduplication,
  `null` surfaces, the one-scalar contains skip, exact key-set regression,
  `400` for an unknown mode, and the schema-2 `503` with both capabilities
  withdrawn.

## Amendment (2026-12-20): Native `zh-Hant` matching under `source_lang = "zh"`

With native `zh-Hant` surfaces stored in schema 3's `term_localizations`
side table (see the ADR 0027 amendment), `source_lang = "zh"` checks
canonical `terms.zh_norm` first and then `term_localizations` (`lang = 'zh-Hant'`)
within each tier (`exact`, `prefix`, `contains`). Traditional Chinese queries
therefore resolve to the authoritative simplified/English entry without
changing `LOCALIZED_SOURCE_LANGS`, `match_kind`, or the strict response key
sets of `localized-terms-v1` / `localized-terms-candidates-v1`.
