# ADR 0025: Knowledge query evidence and prompt references

- Status: Accepted (Part 1 query evidence in K1; Part 2 prompt references in K2)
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
2. **Translation prompt references (implemented in K2).** Opt-in reporting of
   the exact locks, dictionary references, and soft knowledge references
   rendered into model prompts via `include_prompt_references: true`
   (`prompt-references-v1`).

## Part 1: Knowledge Query Evidence (`POST /v1/knowledge/query`)

The machine-readable schema is published in `docs/api/openapi.json`. This
section records the invariants the schema alone cannot enforce.

### Additive response contract

- Existing top-level keys (`request_id`, `knowledge_revision`, `mode_used`,
  `hits`) and existing per-hit keys (`entity_id`, `source_surface`, `zh`, `en`,
  `entity_type`, `trust_tier`, `retrieval_channel`, `score`, `context_gloss`,
  `lock_eligible`) keep their names, ordering, and values.
- Top-level `abstained: bool` (default `false`) and
  `decision_reason: "matched" | "no_candidates" | "below_evidence_threshold" | "homograph_suppressed"`
  (default `"matched"`) report the outcome of the unified cross-query
  evidence admission & abstention gate (`evaluate_knowledge_admission` in
  `src/wuwaterm/domain_knowledge.py`, shared by both `/v1/knowledge/query` and
  translation prompt preparation).
  - When no raw candidates survive category filtering, the gate returns
    `hits: []`, `abstained: true`, `decision_reason: "no_candidates"`.
  - When every raw candidate is suppressed by the homograph / ordinary-word
    gate without game domain context or a 1-hop graph anchor, the gate returns
    `hits: []`, `abstained: true`, `decision_reason: "homograph_suppressed"`.
  - When remaining candidates fall below per-tier evidence thresholds
    (`partial_surface` length/coverage/word-boundary or `gloss` multi-feature
    length/BM25 floors), the gate returns `hits: []`, `abstained: true`,
    `decision_reason: "below_evidence_threshold"`.
  - When one or more candidates pass, `abstained` is `false` and
    `decision_reason` is `"matched"`.
  - Translation prompt preparation shares the same gate: an abstained query
    injects zero companion KB candidates, keeping prompt bytes identical to
    no-KB translation.
- Top-level `source_provenance` reports `source_profile`, `source_commit`,
  `source_game_version`, `source_resource_version`, `source_changelist`, and
  `terms_db_revision` read directly from `kb_metadata`.
- Each hit adds:
  - `source_file` and `source_id` from `kb_entities`.
  - `match_reason`: `{primary_channel, channels, evidence_kind, matched_spans, graph_boosted, anchor_entity_ids}`.
    - `primary_channel` equals `retrieval_channel`; `channels` lists every
      contributing same-tier retrieval channel with `primary_channel` first.
    - `evidence_kind` remains `Literal["surface", "gloss"]` for backward
      compatibility with Web and Windows consumers: `"surface"` for direct
      Tier 0 matches (alias, short-ngram, FTS5 `{surface zh en}`) and `"gloss"`
      for Tier 1 `context_gloss`-only FTS5 matches.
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
  (`KnowledgeRuntime.query_candidates_with_revision`) continues calling `reader.query()` and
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

## Part 2: Prompt References (`POST /v1/translations`, `prompt-references-v1`)

The machine-readable schema is published in `docs/api/openapi.json`. This
section records the behavioral invariants that the schema alone cannot enforce.

### Opt-in request & capability contract

- `POST /v1/translations` accepts top-level `include_prompt_references: bool = false`.
  It is deliberately placed at the top level of `TranslationRequestBody` (never
  inside `TranslationContextBody`, which uses `extra="forbid"`) so older Core
  servers safely ignore it.
- `GET /v1/capabilities` advertises `prompt-references-v1` regardless of whether
  a companion `knowledge.db` is mounted or an LLM is configured (no-model stages
  such as `exact`, `fuzzy`, `noop`, and `dictionary_fallback` validly return
  empty `prompt_references` arrays when opted in).
- When `include_prompt_references` is omitted or `false`, no collector is
  created, prompts and transport options are unchanged, `RequestIdentity`,
  `OperationIdentity`, and `FINGERPRINT_VERSION` are byte-for-byte unchanged,
  plain-text responses keep their exact 5 keys, and protected responses keep
  their exact existing keys.

### Response contract and non-claims

When `include_prompt_references` is `true`, the response includes:

- `calls[]`: `{index, attempt_kind, outcome, knowledge_revision}`
  - `attempt_kind` is `"initial" | "timeout_fallback" | "paragraph_repair"`.
    Since 2026-12-23 Core no longer sends a timeout fallback request, so
    `"timeout_fallback"` stays in the enum without being produced.
    A bounded lock-placeholder repair retry (after `LockedSentence.restore`
    rejects a missing or duplicated `__WUWA_TERM_...__` token, judged by the
    same fail-closed restore) reports `"paragraph_repair"` on the frozen `/v1`
    wire contract while internal `request_trace` / `RuntimeMetrics` keep their
    own `placeholder_repair` counter.
  - `outcome` is `"response_received"` (the transport returned content; this
    does **not** claim post-validation passed or that the output was adopted) or
    `"failed"` (transport raised an exception, timed out, or was cancelled,
    preserving the original exception).
  - `knowledge_revision` is the 64-hex SHA-256 revision of the companion
    database whose retrieved term candidates or parallel passages appeared
    in that call's prompt. It is `null` when neither appeared. The reader
    session supplies the revision alongside the evidence. The server never
    re-queries `KnowledgeRuntime.status()` at response time.
  - An initial call with only a parallel passage can have a non-null
    `knowledge_revision` and empty `items`. The passage contributes to
    `knowledge_revisions` through the call. The v1 response exposes neither
    passage text nor its TextMap key. The model receives the bilingual
    example and match context without the key.
- `items[]`: deduplicated across calls with sorted unique `call_indexes[]`:
  - `kind`: `"locked_term" | "dictionary_reference" | "domain_knowledge" | "user_glossary" | "memory_reference"`.
  - `source`, `zh`, `en`, plus `category` (for `dictionary_reference`),
    `entity_id`, `entity_type`, `trust_tier`, `retrieval_channel`, and rendered
    `gloss` (for `domain_knowledge`). Glossary entries use `category` for the
    kind, `entity_id` for the entry ID and `gloss` for the optional note.
    Memory entries use `category` for the match kind. Inapplicable fields
    are `null`.
- `knowledge_revisions[]`: distinct non-null KB revisions observed across
  retained `calls`, in first-seen order.
- `truncated`: `true` when any call, item, or gloss was trimmed (or omitted on
  oversized ordinary translation) to stay within bounds.
- Excluded by contract: random lock placeholders (`__WUWA_TERM_...__`), raw
  prompt text, source snippets (`ONLY at:` / `NOT at:`), retrieval `score`, and
  `used_for_result`.

### Single-source assembly, capture point, and isolation

- `build_translation_prompt()` in `src/wuwaterm/translation_plan.py` assembles
  locks, global dictionary references, rendered scoped references, and
  secondary-gated `prepare_prompt_domain_knowledge_candidates` survivors (with
  final gloss truncation and merged context+plan candidates) into one
  structured result shared by `build_translation_prompt().messages` and the collector.
  The collector never re-infers prompt contents.
- Calls are registered in `src/wuwaterm/sentence.py` (`_call_llm_async_with_client`)
  only after request construction succeeds and immediately before calling
  `llm_transport.post_chat_completion()`. Requests rejected before transport
  (e.g., `before_llm_call` guards, budget exhaustion, invalid reference ranges)
  record zero calls.
- Each opted-in request binds a fresh `PromptReferenceCollector` in a
  `contextvars.ContextVar` (`collect_prompt_references()`) and unconditionally
  resets it in `finally`, preventing cross-request leakage under concurrency.
- Collectors never log, never write to disk, and never write into
  `request_trace`. `wuwaterm_api` accesses prompt-reference entrypoints solely
  through `wuwaterm.application`.

### Wire-size and count bounds

- Hard count ceilings: at most `64` calls (`PROMPT_REFERENCES_MAX_CALLS`) and
  `128` items (`PROMPT_REFERENCES_MAX_ITEMS`).
- Byte ceilings are measured and closed-loop verified against the final compact
  serialized UTF-8 JSON (accounting for multi-byte Unicode such as 4-byte emoji
  and JSON string escaping):
  - Ordinary plain-text translation (`allow_long_text=false`, non-protected):
    complete HTTP JSON response `<= 60 KiB` (`61,440` UTF-8 bytes).
  - Protected and long-text (`allow_long_text=true`) translations: attached
    `prompt_references` JSON object `<= 32 KiB` (`32,768` UTF-8 bytes).
- Whenever count ceilings or byte budgets are exceeded, trimming proceeds in
  this exact deterministic order and sets `truncated: true`, without ever
  truncating translation `text` or segments:
  1. Cap `calls` at `max_calls` (keeping earliest calls, pruning orphaned
     `call_indexes`, and dropping items with no surviving call index), then cap
     `items` at `max_items` (dropping lowest-priority items first).
  2. On ordinary plain-text translation, if the base response with empty
     truncated `prompt_references` already exceeds `61,440` UTF-8 bytes, return
     empty `calls`, `items`, and `knowledge_revisions` with `truncated: true`.
  3. Shorten `gloss` on `domain_knowledge` items from last to first.
  4. Drop `items` one by one in fixed priority order (last to first within each
     kind): `domain_knowledge`, then `dictionary_reference`, then `locked_term`.
  5. Drop `calls` from last to first (recomputing `knowledge_revisions`).
  6. Closed-loop verify the final serialized UTF-8 JSON satisfies the active
     byte ceiling (falling back to empty truncated arrays if still over budget).

## Evidence

- Batched evidence queries and query-specific hit types (K1):
  `src/wuwaterm/knowledge_db.py`, `src/wuwaterm/knowledge_runtime.py`
- Per-request prompt reference collector, single-source prompt assembly, and
  lock-consistent KB revision propagation (K2):
  `src/wuwaterm/prompt_references.py`, `src/wuwaterm/translation_plan.py`,
  `src/wuwaterm/sentence.py`, `src/wuwaterm/knowledge_runtime.py`
- Application facade, architecture boundary registration, and HTTP bounded
  response shaping:
  `src/wuwaterm/application.py`, `src/wuwaterm_api/app.py`,
  `scripts/check_architecture_boundaries.py`
- Machine-readable contract: `docs/api/openapi.json`
- Verification tests: `tests/test_prompt_references.py`,
  `tests/test_translation_plan.py`, `tests/test_rag_runtime_closure.py`,
  `tests/test_parallel_translation.py`, `tests/test_api.py`

## Amendment (2026-12-23) · Official rendering evidence

The translation path filters candidate pairs after structured enrichment,
including official phrases, before the final prompt budget. The query
endpoint continues to expose official entity spellings. Prompt references
describe the rows actually supplied. The surface evidence and CV shield
still contribute to retrieval, independently of this prompt-only filter.
