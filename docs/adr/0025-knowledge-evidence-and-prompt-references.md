# ADR 0025: Knowledge query evidence and prompt references

- Status: Accepted for query evidence (`POST /v1/knowledge/query`); prompt references section reserved for K2
- Date: 2026-12-01
- Related: `MY-18`,
  [ADR 0006](0006-dictionary-first-before-llm.md),
  [ADR 0017](0017-contextual-term-references.md),
  [ADR 0019](0019-document-context-and-human-precedents.md)

## Problem

`POST /v1/knowledge/query` (`knowledge-retrieval-v1`) returned flat candidate
records (`entity_id`, `source_surface`, `zh`, `en`, `retrieval_channel`,
`score`, `context_gloss`), which left consumers unable to answer basic
verification questions:

1. Which upstream WutheringData version, commit, and `terms.db` revision
   produced these hits?
2. Why did a hit match — which channels fired, whether it matched a surface or
   only a gloss, which exact Unicode spans of the submitted `query` matched, and
   whether 1-hop graph disambiguation boosted it via specific anchors?
3. What bilingual official context snippets and 1-hop entity relations back the
   candidate?

At the same time, adding evidence to `POST /v1/knowledge/query` must keep
translation prompts untouched, keep `lock_eligible` strictly `false`, avoid
N+1 or unbounded SQLite reads, and keep total HTTP response size safely under
downstream BFF limits (64 KiB).

## Decision

Split explainability into two additive, read-only surfaces documented in this
ADR:

1. **Knowledge query evidence (implemented in K1).** Enrich
   `POST /v1/knowledge/query` responses in place with top-level
   `source_provenance` and per-hit `source_file`, `source_id`, `match_reason`,
   `contexts`, and `relations`, without changing request parameters, capability
   names, retrieval ranking, `score`, or `knowledge.db` schema.
2. **Translation prompt references (reserved for K2).** Opt-in reporting of the
   exact locks, dictionary references, and soft knowledge references rendered
   into model prompts, added in a follow-up PR once K1 is on `main`.

## Part 1: Knowledge Query Evidence (`POST /v1/knowledge/query`)

The machine-readable schema is published in `docs/api/openapi.json`. This
section records the invariants the schema alone cannot enforce.

### Additive response contract

- Existing top-level keys (`request_id`, `knowledge_revision`, `mode_used`,
  `hits`) and existing per-hit keys (`entity_id`, `source_surface`, `zh`, `en`,
  `entity_type`, `trust_tier`, `retrieval_channel`, `score`, `context_gloss`,
  `lock_eligible`) keep their names, ordering, and values.
- Top-level `source_provenance` reports `source_profile`, `source_commit`,
  `source_game_version`, `source_resource_version`, `source_changelist`, and
  `terms_db_revision` read directly from `kb_metadata`.
- Each hit adds:
  - `source_file` and `source_id` from `kb_entities`.
  - `match_reason`: `{primary_channel, channels, evidence_kind, matched_spans, graph_boosted, anchor_entity_ids}`.
    - `primary_channel` equals `retrieval_channel`; `channels` lists every
      contributing same-tier retrieval channel with `primary_channel` first.
    - `evidence_kind` is `"surface"` for direct Tier 0 matches (alias,
      short-ngram, FTS5 `{surface zh en}`) and `"gloss"` for Tier 1
      `context_gloss`-only FTS5 matches.
    - `matched_spans` are half-open `[start, end)` Unicode scalar offsets into
      the caller's raw submitted `query`, restoring any leading whitespace
      removed by `strip()`. Strictly overlapping probe spans for the same hit
      are merged. When a hit has no direct text span evidence, `matched_spans`
      is `[]`.
    - `graph_boosted` is `true` only when the 1-hop entity graph raised that
      hit's score; `anchor_entity_ids` lists only the 1-hop anchors directly
      connected to that hit, never all anchors discovered for the query.
  - `contexts`: up to 2 bilingual snippets from `kb_contexts`, deterministically
    ordered by `(context_kind, text_key)`. `zh_text` is capped at
    160 Unicode scalars and `en_text` at 320 Unicode scalars, with
    `truncated: true` whenever either side is shortened.
  - `relations`: up to 3 1-hop edges from `kb_relations` joined with
    `kb_entities` for `related_zh` and `related_en`, deterministically ordered
    with `outgoing` (ordered by `(relation_type, related_entity_id,
    evidence_key)`) before `incoming` (ordered by deterministic row `id`).
- `score` is explicitly documented as a deterministic ranking score for ordering
  only, not a confidence or probability value.
- `lock_eligible` is always `false`.

### Snapshot atomicity and query-path isolation

- `KnowledgeRuntime.query_domain_knowledge` reads `knowledge_revision`,
  `source_provenance`, hits, contexts, and relations inside a single
  `KnowledgeRuntime` lock acquisition and on a single open `KnowledgeBaseReader`.
  When opening or reloading `knowledge.db`, `KnowledgeRuntime` records
  `os.stat` before opening `KnowledgeBaseReader` and validating
  `terms_db_revision` (skipping full-file hashing on mismatch), hashes on a
  single file descriptor only after validation succeeds, and re-verifies
  `os.stat` after hashing (retrying a bounded number of times on concurrent
  swap) so `knowledge_revision` and the opened reader never diverge across
  inodes.
- Contexts and relations are loaded with two index-bounded `UNION ALL` SQL
  queries so each entity seeks `(entity_id, context_kind, text_key)` or the
  per-direction relation index and stops after `LIMIT` rows without scanning
  large per-entity partitions; SQL statement count stays constant (`<= 2`) and
  SQLite VM steps stay O(1) as per-entity evidence grows.
- `DomainKnowledgeCandidate` is unchanged. Translation prompt retrieval
  (`KnowledgeRuntime.query_candidates`) continues calling `reader.query()` and
  never reads `kb_contexts` or `kb_relations`; prompt bytes are unchanged.
- Unused placeholder definitions (`KnowledgeQuery`, `KnowledgeHit`,
  `KnowledgeQueryOutcome`, `KnowledgeRetriever`) are removed from
  `src/wuwaterm/application.py`.

### 48 KiB wire-size budget

- When the full serialized response fits within 48 KiB (`49,152` UTF-8 bytes),
  all legacy hit fields (`entity_id`, `source_surface`, `zh`, `en`,
  `entity_type`, `context_gloss`) are preserved verbatim without pre-truncation,
  and only the per-context scalar limits (160 zh / 320 en) apply.
- When a serialized response exceeds 48 KiB, trimming runs progressively from
  the lowest-ranked hit upward:
  1. Remove `relations` one by one.
  2. Remove `contexts` one by one.
  3. Shorten `context_gloss` (down to empty string if necessary).
  4. Only if an adversarial payload still exceeds 48 KiB with empty relations,
     contexts, and glosses, cap oversized newly added dynamic fields first and
     legacy dynamic fields as a last resort so the wire size never exceeds
     48 KiB.
- Hits are never deleted, and hit ordering and `score` remain unchanged.

## Part 2: Prompt References (Reserved for K2)

*Reserved for Core PR K2 (`feat/prompt-references`, `prompt-references-v1`):*
this section will document the opt-in `include_prompt_references` request flag
and the `prompt_references` response payload recording rendered locks,
dictionary references, and soft knowledge references per upstream model call.

## Evidence

- Batched evidence queries and query-specific hit types:
  `src/wuwaterm/knowledge_db.py`, `src/wuwaterm/knowledge_runtime.py`
- Application facade cleanup and HTTP bounded response shaping:
  `src/wuwaterm/application.py`, `src/wuwaterm_api/app.py`
- Machine-readable contract: `docs/api/openapi.json`
- Verification tests: `tests/test_rag_runtime_closure.py`, `tests/test_api.py`
