# Release Checklist

Use this checklist to publish a GitHub release. From v0.4.0 onward the assets
are **built by a workflow, not by hand**: `.github/workflows/release.yml` builds
the backend artifacts from one reviewed commit, and the human steps are deciding which
commit, reading the draft back, and publishing it.

Do not attach generated SQLite databases, TextMap files, or bulk game data to a
release. That boundary has not moved.

## Release Metadata

- Prospective release version: derive `v<project.version>` from
  `pyproject.toml` at the reviewed release commit; never copy the latest
  published tag. The latest published Core release is `v0.37.0`. Its GitHub
  Release page and `## 0.37.0` in `CHANGELOG.md` carry the notes and upgrade
  steps. The dated snapshot in `contracts/products.json` records Core
  `v0.37.0` and `v0.36.0`. From `v0.34.0` through `v0.36.0`, update the
  runtime and keep both databases. Core `v0.37.0` ships PyO3 wheel `0.4.5`.
  Check the release notes for retired settings and Python fields.
  Moving from `v0.33.0` or earlier to WutheringData 4.0.0 requires rebuilding
  both databases. Use the [full upgrade](self-hosting.md#upgrade).
  For `v0.33.0`, upgrade from `v0.32.6` by updating the runtime. Both databases
  carry over. Core adds `translation-stream-v1` and `knowledge-inspect-v1`
  and rebuilds native wheel `0.4.4` at `87446af8`. For `v0.32.6`, upgrade from `v0.32.5` with a runtime update: Core `v0.32.6`
  skips unnecessary `en->zh` `preferred_reference` soft reviews for a single
  non-context-scoped fragment inside a quoted multi-word work title preserved
  verbatim inside `《...》` in the paired paragraph with matching multiplicity
  and no overlapping confirmed official term or game-domain marker (`#664`),
  advances `POSTPROCESS_POLICY_VERSION` to `+term-review-v4`, and rebuilds
  PyO3 wheel `0.4.4` (`cp311-abi3`) and WASM `0.4.0` from the same kernel
  sources as `v0.32.5` at the `v0.32.6` source commit (`6e056ba8`); both
  databases carry over and `/v1` and `local-v1` are unchanged. The preceding
  `v0.32.5` release upgraded from `v0.32.4` with a runtime update: Core
  `v0.32.5` reclaims unused optional gloss character budget in compact
  prose-translation retrieval for additional validated standalone official
  names (`#660`), adds the `compact-pair-budget-v1` cache key marker for
  knowledge-enabled translations, and rebuilds PyO3 wheel `0.4.4`
  (`cp311-abi3`) and WASM `0.4.0` from the same kernel sources as `v0.32.4` at
  the `v0.32.5` source commit (`bfb32a75`); both databases carry over and
  `/v1` and `local-v1` are unchanged. The preceding `v0.32.4` release upgraded from `v0.32.3` or `v0.32.2` with a runtime update and
  PyO3 wheel `0.4.4` for the leading-decimal structure-check fix (`v0.32.4`
  also avoids unnecessary `en->zh` reviews for embedded generic plurals, and
  `v0.32.3` preserves English prose during single-message tag-only retries
  with PyO3 `0.4.3`). Both databases carry over. The preceding `v0.32.2`
  release updated numeric scale checks with PyO3 wheel `0.4.3`, bounded
  corrective calls by the remaining document time, and scoped ambiguous name
  and knowledge references by local context. The `v0.32.0` release adds the wider 4,500-scalar
  long-document window, the opt-in default-off `DocumentBrief`, native
  Traditional Chinese (`zh-Hant`) term surfaces for lookup,
  the shared evidence ledger, the G4 policy cleanup and knowledge-builder
  version 6; upgrading from `v0.31.2` requires a full deployment to rebuild
  `knowledge.db` at builder 6 while `terms.db` stays schema 3, and the server
  refuses `--runtime-only` when the builder identity differs. Native `zh-Hant`
  attribution on both sides of `review-v2` arrived in `v0.32.1` (#641). Upgrading from
  `v0.32.0` to `v0.32.1` needs only a runtime update: both databases carry
  over, `terms.db` stays schema 3, the knowledge builder stays version 6,
  the `/v1` contract stays `v1`, the local control protocol stays `local-v1`,
  the shared text kernel and WebAssembly runtime stay `0.4.0`, and the PyO3
  native wheel stays `0.4.2`. Windows `v0.23.0` bundles Core `v0.31.0` with
  knowledge builder 3 and cannot cross directly to a builder 6 data set;
  install the full Windows `v0.25.1` package and update local data
  before using the `v0.32.x` knowledge database. The preceding `v0.31.2` release fixes Core delivery verification
  for the standalone `wuwaterm-core` launcher. Upgrading from `v0.31.1`
  requires only a runtime update. Both databases carry over. See `## 0.31.2`
  in `CHANGELOG.md` for the release notes. The preceding `v0.31.1` release
  adds opt-in source preservation during Telegram wrapper cleanup (#597); the
  `v0.31.0` release adds the
  exploration-tool knowledge evidence, moves `KB_BUILDER_VERSION` to 3 (so a
  full deployment rebuilds `knowledge.db` while `terms.db` stays schema 3),
  keeps the submitted source text in plain translation, and fixes
  document-topic and Web release-draft handling; upgrading from `v0.30.0`
  needs a full deployment with a rebuilt knowledge database. Before it is
  `v0.30.0`, which ships the
  standalone Core workbench, carries the Web 0.18.0 static workbench in each
  Core archive, installs and selects Web workbench builds from the `web-v*`
  line, serializes local data writes across processes, and routes Web installs
  across the legacy and `web-v*` lines; upgrading from `v0.29.1` needs only a
  runtime update. Before it is `v0.29.1`, which fixes
  managed dictionary import and `knowledge.db` availability on Windows and
  extends the unpacked-bundle smoke to a real knowledge query, and keeps
  `terms.db` at schema 3; upgrading from `v0.29.0` needs only a runtime
  update. Before it is `v0.29.0`, which ships the
  standalone Core bundles and the selfhost package with a manifest v2, adds
  the offline quality-v2 harness and the managed-only `/v1/local/*` control
  surface, updates `--with-web` variant selection and `web.env` handling, and
  keeps `terms.db` at schema 3; upgrading from `v0.28.0` needs only a runtime
  update. Before it is `v0.28.0`, which records
  the Core/Web/Windows/Telegram snapshot and pins, installs `--web-package`
  archives atomically, adds cached WASM kernel handles, adds
  `GET /v1/terms/localized?match=candidates` with
  `localized-terms-candidates-v1`, and ships `subtitle-qa-v1` and
  `proofsheet-export-v1` with the Rust workspace and PyO3 wheel at `0.4.0`;
  upgrading from `v0.27.0` needs only a runtime update while `terms.db` stays
  schema 3 and `knowledge.db` carries over. Before it is `v0.27.0`, which adds
  official Japanese/Korean term surfaces and moves `terms.db` to schema 3,
  delegates established-rendering extraction to the shared Rust kernel, and
  needs a full data deployment for `localized-terms-v1` while a runtime-only
  update still serves Chinese/English. Before it is `v0.26.0`, which adds the
  lossless structured-formats engine and shared anchor/LQA kernel endpoints;
  upgrading from `v0.25.0` needs only a runtime update. Before it is `v0.25.0`,
  which records the four-product snapshot and advances the pins, refuses a
  stale `knowledge.db` builder identity, and extends anchors, metrics and
  post-verify repair; upgrading from `v0.24.0` needs only a runtime update.
  Before it is `v0.24.0`, which retires the prototype kernel directory and `prefer_native`, shares
  lock-repair execution and the knowledge result projection, adds
  `user-memory-context-v1` and a download-progress callback, retires the
  bundled-client CI layer, adopts the G4 translation policy by default, and
  carries established renderings across segments with register routing, KB
  sense tags and the 3.8.0 alias fill-in (#512–#519); upgrading from
  `v0.23.1` needs only a runtime update for the translation logic and the
  new protocol, while applying #518's aliases and nickname cleanup needs a
  full update that rebuilds `knowledge.db` (`terms.db` carries over). Its
  predecessor is `v0.23.1`, which restores locked terms before the protected
  regroup check, spends the protected segment's one corrective call on the
  bounded lock-placeholder repair, records the v0.23.0 production adoption,
  and converges the retired hybrid switch (#508–#511); upgrading from
  `v0.23.0` needs only a runtime update. Before it is `v0.23.0`, which makes the Rust text
  kernel the single implementation of the deterministic text paths with no
  pure-Python fallback, supports `--prebuilt-image` runtime updates, spends
  one corrective call on bounded lock-placeholder repair, routes
  pull-request CI by changed paths, and ships smaller conditional
  translation prompts (#494–#507); upgrading from `v0.22.0` needs only a
  runtime update. Before it is `v0.22.0`, which maps review-v2 term mentions across
  blank-line-only paragraph differences, pins ten official TextMap labels,
  restores the shared Rust text kernel, enables the knowledge database by
  default and ships one abi3 native wheel per platform (#468, #470, #471,
  #473–#491); upgrading from `v0.21.0` needs a full update unless both
  databases already carry #471. Its predecessor is
  `v0.21.0`, which extends paragraph regrouping to plain
  translation without a context and to the protected (HTML) path, keeps
  paragraph blank lines in plain translation, removes the dead synchronous
  translation path, records Telegram `0.10.0`, moves the installer defaults
  and the Web/Windows consumer contract pins to the published client releases,
  and prepares Core `0.21.0` (#464, #461, #457, #462, #458, #459, #466);
  upgrading from `v0.20.0` needs only a runtime update. Its predecessor is
  `v0.20.0`, which imports nine more
  official WutheringData `3.8.0` BinData tables into `terms.db`
  (`+1,461` rows after filtering `3.8.0` placeholder rows, grading six non-core
  tables reference-only; upgrading from `v0.19.0` requires a full update to
  rebuild both `terms.db` and `knowledge.db`, #438), gates pinyin fuzzy
  matching while restoring consonant-only abbreviations (#427, #432), serves
  exact hits from a per-snapshot surface index and drops `_ScoringRow` while
  moving the Web contract pin to `v0.9.2` (#444), adds `en->zh` case-relaxed
  English term recall via `soft_casing_reference_index` (#454) and mixed-script
  naturalness prompting (#440), drops gloss and single-word Latin
  `partial_surface` hits in prose translation (#429), indexes leading
  two-character CJK stems in `kb_short_ngrams` (#435), disambiguates weapon
  subtypes and writes `kb_builder_version` `2` with `kb_feature_fingerprint`
  (#437), gives each thread its own read-only `knowledge.db` handle and splits
  the CJK/Latin FTS5 budget in `wuwaterm/knowledge_probes.py` (#449), adds
  deterministic `POST /v1/reviews/targets` (`targeted-review-v1`) and
  `POST /v1/reviews/repair-preview` (`targeted-repair-v1`) (#447) plus opt-in
  `targeted_triggers_v1` (#443), ignores `<SapTag=…>` wrappers and fixes
  `SOL-3` structure checks (#436), splits `src/wuwaterm_api/app.py` into route
  modules (#452), caches verified credentials in a 256-entry LRU (#412),
  hardens full-update `SIGKILL` recovery (#442, #453), retires
  `deploy/product-update.sh`, offline evaluation harnesses, the unused Rust
  kernel, the No-Go vector RAG stack and `deploy_smoke` (#415, #416, #417,
  #423, #441, #446), and prepares Core `0.20.0` alongside
  `knowledge_probes.py` artifact checks (#455). Its predecessor is `v0.19.0`,
  which bumps
  the pinned WutheringData source to `3.8.0` (`a96f6c6e`, resource `3.8.9`,
  changelist `9436312`; upgrading from `v0.18.0` requires a full update to
  rebuild both `terms.db` and `knowledge.db`, #402), adds bounded transient
  LLM retries (`WUWATERM_API_LLM_MAX_TRANSIENT_RETRIES`) and `60` s `httpx`
  keep-alive tuning (#401), adds the bounded in-memory LRU+TTL translation
  cache (#405), adds loopback-only `GET /metrics`, Compose `/healthz`, and
  bounded container log rotation (#408), hot-backups `state-api/devices.db`
  with isolated 5-snapshot retention (#404), stops single-word
  `partial_surface` hits from borrowing longer unrelated capitalized phrases
  (#403, `MY-689`), aligns Docker 29 missing-object handling, atomic release
  marker/exclude writes, and split dual-DB CI shards (#399, #400, #407, #409),
  moves wire models into `wuwaterm_api.schemas` while keeping
  `docs/api/openapi.json` identical outside `info.version`, and prepares Core
  `0.19.0` with tightened packaging checks and doc sync (#406, #410). Its
  predecessor is `v0.18.0`, which enriches
  `POST /v1/knowledge/query` with source provenance, match reasons, bounded
  contexts/relations, and the shared evidence-tier admission gate with
  explicit `abstained`/`decision_reason` contract and everyday-word homograph
  gates (#375, #388, #394), adds opt-in `prompt_references` reporting on
  `POST /v1/translations` (`prompt-references-v1`, #380), supports atomic
  dual-DB (`terms.db` + `knowledge.db`) full updates, recovery, schema-4
  manifests, and schema-6 journals (#376, #377, #381, #382), compacts
  `EntityGraph` construction (#386), adds curated aliases, structural
  derivations, context disambiguation, echo-set co-group edges, and controlled
  1-hop graph recall (#389; upgrading from `v0.17.0` requires a full update to
  rebuild `knowledge.db`), adds dense gating and Wave 1 three-arm evaluation
  keeping `hybrid-rag-v1` disabled in production (`No-Go`, #390, #393), adds
  frozen v1/v2 query datasets and Wave 3 live-model full-manuscript validation
  (#378, #387, #392, #395, #396), removes dead code and aligns CI/validation
  docs (#374, #379, #385, #391), and converges consumer pins and defaults on
  Telegram `v0.8.0`, Web `v0.9.1`, and Windows `v0.11.0` (#397). Its predecessor
  is `v0.17.0`, which retires
  the legacy inline Telegram bot (`wuwaterm-bot`, `wuwaterm[telegram]`,
  `--with-legacy-bot`) and in-process Python Web UI (`/wuwaterm-web`, failing
  closed on truthy `WUWATERM_API_WEB_ENABLED`; roll back to `v0.16.0` if still
  needed) (#365, #369), adds Aho-Corasick scanning, unified
  `DictionarySnapshot`, WAL cache consistency, exact-parity fuzzy pruning,
  provider capability effort mapping, lexicon noise filtering, stable `/v1`
  service contract extensions, and the optional shared Rust text kernel
  workspace (#353, #354, #355, #356, #358, #360, #362, #368), wires the
  optional companion `knowledge.db` SQLite knowledge base, shared
  `KnowledgeRuntime`, and `POST /v1/knowledge/query` (`knowledge-retrieval-v1`)
  (#359, #363, #364, #366, #367, #370), unifies the `terms.db` and
  `knowledge.db` dual-DB update lifecycle and expands `deploy/setup.sh`
  (`--with-telegram` HTTP mode, `--with-windows`, `--with-all`) (#361, #370,
  #371, #372), and adds the release manifest drift gate while converging
  consumer pins and defaults to Telegram `v0.7.0`, Web `v0.8.0` and Windows
  `v0.10.0` (#357, #373). Its predecessor is `v0.16.0`, which adds
  read-only `GET /v1/dictionary` (`DictionaryIdentityResponseBody`, scoped to
  `SCOPE_META`) and advertises `"dictionary-identity-v1"` in
  `GET /v1/capabilities` (#351, MY-491), records the `v0.15.0` / `v0.6.0` /
  `v0.8.0` / `v0.6.1` product snapshot (#350), and updates ADR 0023,
  `CHANGELOG.md` and `docs/api/openapi.json` (`info.version` `0.16.0`, #352).
  Experimental and candidate flags remain off by default, and schema `2`, pinned
  data `9218d612`, `terms.db` contents, matcher `wuwaterm-cjk-matcher-v11` and
  thinking defaults (`omit` / `disabled`) are unchanged from `v0.15.0`, so
  `v0.14.x` and `v0.15.0` deployments keep their `terms.db` and upgrade with
  `--runtime-only`. Its predecessor is `v0.15.0`, which adds
  opt-in, default-off Layer 2 attribution candidates (`attribution-candidates-v1`,
  `WUWATERM_SEMANTIC_REVIEW_ATTRIBUTION_HINTS`, #344), ADR 0023 / ADR 0024 and
  ADR 0023 TM contract clarification (#344, #347), opt-in default-off Core
  engine candidates C1 (`wuwaterm-termbase-v1`), C3 (`DocumentAnchor`) and C4
  (`WUWATERM_TRANSLATION_THINKING_ZH_EN=auto`) with `prepared_scalars` passed
  to paragraph repair (#345, #347), H3 Protocol Revision (d) `--expected-model`
  binding and receipt tool-hash verification (#348), and the `v0.14.1` / `v0.5.1`
  / `v0.7.1` product sync (#346). All experimental and candidate flags remain
  off by default; `docs/api/openapi.json` differs from `v0.14.1` only in
  `info.version` (`0.15.0`); and schema `2`, pinned data `9218d612`, `terms.db`
  contents, matcher `wuwaterm-cjk-matcher-v11` and thinking defaults (`omit` /
  `disabled`) are unchanged from `v0.14.1`, so `v0.14.x` deployments keep their
  `terms.db` and upgrade with `--runtime-only`. Its predecessor is `v0.14.1`, a
  patch release on top of `v0.14.0`: `POST /v1/structure-checks` reports fewer number
  findings after the template-argument masking, Roman-numeral, multiplier and
  markup boundary fixes (#341, MY-515) without moving a rule id, a finding
  category or a response field; the offline H3 corpus gate, tree-differential
  harness, protocol revision (c) work and structure-attribution prototype add no
  request path and made no live model call (#336, #337, #338, #339, #342); two
  subprocess tests are bounded by progress instead of wall clock (#340); and the
  installer defaults to Web `v0.5.0` with the Core CI client pins moved to Web
  `v0.5.0` and Windows `v0.7.0` (#335). `docs/api/openapi.json` differs from
  `v0.14.0` only in `info.version`; schema `2`, pinned data `9218d612`, matcher
  `wuwaterm-cjk-matcher-v11` and thinking defaults (`omit` / `disabled`) are
  unchanged from `v0.14.0`, so `v0.14.0` deployments keep their `terms.db` and
  upgrade with `--runtime-only`. Before it is `v0.14.0`, a
  review-evidence, structure-check and deployment release on top of `v0.13.0`:
  the opt-in `review-v2` feature `ambiguous-mention-v1` reports an unsettled
  one-character resonator name that the submitted text supports as a
  `not_evaluated` finding, and the matcher label moves to
  `wuwaterm-cjk-matcher-v11` without changing matcher inputs, so stored `v10`
  resolution contexts and manuscript-v3/v4 segment results are re-reviewed
  (#323, #325); `POST /v1/structure-checks` (`structure-check-v1`) runs
  deterministic checks without a model, and `GET /v1/capabilities` always lists
  both new capabilities (#326, #331); `wuwaterm-api` gets `mem_reservation: 96m`
  and `oom_score_adj: -500`, and an already adopted component deployment records
  them with `deploy/product-update.sh refresh-runtime-options` (#328, #332). The
  HTTP changes are additive; schema `2`, pinned data `9218d612` and thinking
  defaults (`omit` / `disabled`) are unchanged from `v0.13.0`, so `v0.13.0`
  deployments can keep their `terms.db` and upgrade with `--runtime-only`.
  Its predecessor is `v0.13.0`, a
  translation-direction, prose-preservation and terms release on top of
  `v0.12.0`: with no `forced_to_chinese` the direction is read from the
  normalized user text and CJK text translates to Chinese only when its Latin
  letters outnumber its CJK characters more than four to one (#319); Core keeps
  the user's text verbatim apart from NFKC, line endings and whitespace, so
  `SentenceTranslator.prepare_text` no longer deletes spoiler tags, version tags
  or quote bars, `wuwaterm.normalize.strip_telegram_wrapper_noise` carries the
  wrapper cleanup the Telegram adapters now call, and `channel_post_handler`
  strips the markers once for every plain stage (#318, #322);
  `wuwaterm-cjk-matcher-v10` adds `classify_single_character_mention` without
  changing which mentions are admitted, so manuscript-v3/v4 results saved under
  `wuwaterm-cjk-matcher-v9` are re-reviewed once; stdlib-only
  `wuwaterm.structural_checks` is extracted and the `inspect.signature`
  compatibility bridges leave `sentence.py` (#319, #320). Dictionary builder
  logic, schema `2`, pinned data `9218d612`, OpenAPI shape (except
  `info.version` `0.13.0`) and thinking defaults (`omit` / `disabled`) are
  unchanged from `v0.12.0`, so `v0.12.0` deployments can upgrade with
  `--runtime-only`. Before it is `v0.12.0`, a runtime
  architecture, execution-budget, timeout-hardening and observability release
  on top of `v0.11.0`: `wuwaterm.translation_plan` extracts `TranslationPlan`,
  `RequestPolicy`, `ProviderProfile`, `TranslationRequestSpec`, `RequestIdentity`
  and `OperationIdentity` shared with offline evaluation (`FINGERPRINT_VERSION =
  4`), removes all eight legacy `src/wuwaterm` `mypy` `ignore_errors` overrides
  and extends `scripts/validate.py` `mypy` checking to `src/wuwaterm_api`
  (#308); `OperationIdentity` docs clarify that outer `OperationExecutionBudget`
  caps and multi-segment/channel envelopes are outside single-segment
  `OperationIdentity` (#311); `OperationExecutionBudget` caps upstream calls
  across single-segment translation, long split texts, channel orchestration,
  `semantic_review_async` and `llm_transport` (MY-483, #309); `TimeoutMiddleware`
  adds an explicit `anyio.CancelScope` and `_abort_if_request_deadline_expired`
  guard returning HTTP `504` (`internal`); bounded `RequestTrace`/`RuntimeMetrics`
  and `scripts/summarize_runtime_metrics.py` record and summarize strategy metrics
  without free text (#309); and stdlib-only `wuwaterm.text_spans` decouples
  `segmentation`/`translation_plan`/`sentence` from `review` and SQLite under a
  tightened Rule #11 (#310). Dictionary builder logic, schema `2`, matcher
  `wuwaterm-cjk-matcher-v9`, pinned data `9218d612`, OpenAPI shape (except
  `info.version` `0.12.0`) and thinking defaults (`omit` / `disabled`) are
  unchanged from `v0.11.0`, so `v0.11.0` deployments can upgrade with
  `--runtime-only`. Before it is `v0.11.0`, a dictionary
  and translation release on top of `v0.10.3`: the CJK matcher moves to
  `wuwaterm-cjk-matcher-v9`, which admits a single-character name only at a
  plausible right boundary and counts `有` as a particle, and the pinned `3.7`
  data yields eight dictionary rows it did not have before (the seven remaining
  `Advertising_VersionTitle_30`–`36` titles and the item base `调谐器` / `Tuner`
  beside the speaker `调音师` / `Tuner`), so this release needs a full `build-db`
  rebuild and a runtime-only update changes none of it (#300). Reference
  admission is occurrence-scoped, `zh->en` locks a mixed single-character name
  selectively and disambiguates a surface that arrives as both a `(speaker)`
  and another kind of entry, and `WUWATERM_TRANSLATION_THINKING_EN_ZH` gains an
  opt-in `auto` that resolves the mode per request — `disabled` at 4 or more
  locks or 25 or more paragraphs and `low` otherwise — with one
  paragraph-count repair and one timeout fallback sharing a single corrective
  call (#300, #302). The measured `D` `en->zh` usable `65/101 -> 93/101`,
  `D-009` `0/30 -> 28/30` and `ordinary` `12/12` were taken with `auto`
  explicitly opted in; the production `en->zh` default stays `omit` and
  `zh->en` stays `disabled`, so an unconfigured deployment sends the
  byte-identical provider-default request it sent before the setting existed.
  Before it is `v0.10.3`, which delivers
  documentation corrections (#289), moves the self-host installer default Web
  release to `v0.4.3` and updates the client contract pins to Web `v0.4.3` and
  Windows `v0.6.3` (#290, #297), introduces structured `TermReference` and
  `TermOccurrence` domain models with Rule #9 forbidding private cross-module
  imports (#291), places `component_handoff_finish` below `deployment_admission`
  with Rule #10 Tarjan SCC cycle enforcement (#292), adds per-request API stage
  tracing with `slot_wait_ms`, `llm_post_ms` and 504 stage attribution (#293),
  enforces Rule #11 matching storage boundaries and Rule #12
  `deployment_admission` dynamic tool manifest validation (#295), and unifies
  the Pure ASGI request deadline and cancellation lifecycle (#296, MY-476).
  Before it is `v0.10.2`, which separates component deployment, transaction
  recovery and verification (#285), and terminology matching and preparation
  from sentence translation (#286), with the data and client contract pins
  unchanged. Before it is `v0.10.1`, a
  translation release on top of `v0.10.0`: paragraph regrouping of a context-mode answer now
  reads a per-line share ratio over the whole segment instead of the 7.5%
  running-share bound and the six-line window, so a merge and a split at any
  distance and in either order are refused, and a distant merge-plus-split
  answer is left for a manual split instead of shifting its lines across
  paragraphs. The Web and Windows contract pins move to Web `v0.4.1` and Windows
  `v0.6.1`, and the self-host installer's recorded defaults named Web `v0.4.1`
  and Telegram `v0.4.0`; `main` names Telegram `v0.4.1` too, because that
  release, built on this Core, was published after the tag. Before it is
  `v0.10.0`, a review and translation release on top of `v0.9.2`: `review-v2`
  gives every mapped region its own claim and allocation step, answers a
  numbering dot only in its own sentence pairing, keeps an inflection from
  answering a competing official form, refuses a shorter form enclosed by a
  longer official form the source does not claim, treats a lowercase spelling of
  a capitalized official term as an ordinary word and asserts no constraint from
  a derived name surface, with the matcher basis label moving to
  `wuwaterm-cjk-matcher-v8`;
  `POST /v1/reviews` accepts a 64 KiB body and `review-v2` callers may send
  `X-WuwaTerm-Review-Features: dense-128,reason-v1`; and regrouping a
  context-mode answer refuses a crossing paragraph break and a merge-plus-split
  line layout. The previous release, `v0.9.2`, is a maintenance release on top of
  `v0.9.1`: an HTTP 400 whose `error` object carries
  `code: "unsupported_parameter"` and `param` equal to `thinking` or
  `reasoning_effort` now reports `unsupported_thinking` or
  `unsupported_reasoning_effort` in server diagnostics and logs a fixed warning
  naming the affected direction's `omit` setting, so an operator on an endpoint
  that rejects those fields can send
  `WUWATERM_TRANSLATION_THINKING_ZH_EN=omit` or
  `WUWATERM_TRANSLATION_THINKING_EN_ZH=omit` and use the provider default. The
  failed request is still one POST, with no retry and no automatic field
  removal, and the provider's own message is not copied into the diagnostic.
  Translation strategy, prompts and the dictionary are unchanged from `v0.9.1`.
  Before it is `v0.9.1`, a patch release on top of `v0.9.0`: long
  translations keep the source's paragraph layout when the model kept the
  lines, Chinese-to-English translation requests send thinking disabled by
  default (`WUWATERM_TRANSLATION_THINKING_ZH_EN=omit` restores the previous
  request), and the self-host installer's default Web release moves to
  `v0.3.1`. Before it is `v0.9.0`, a review, dictionary and
  translation-settings release on top of `v0.8.7`: `review-v2` judges terms
  paragraph by paragraph when the sentence counts differ and the matcher label
  moves to `wuwaterm-cjk-matcher-v7`, the dictionary adds the orphan area
  titles and four-tier item base names (reference-only in Chinese text),
  translation takes a per-direction thinking setting that defaults to the old
  request, the layout migration can be rerun after a cut-off, the Web and
  Windows contract pins move to manuscript v3, and the held-out usability
  evaluation protocol (ADR 0020, scripts only) lands. Before it is `v0.8.7`, a
  deployment-recovery maintenance release on top of `v0.8.6`: recovery runs
  the release that was invoked rather than `current`, a transaction that had
  committed and the release link are settled from the side that run verified,
  the layout migration's temporary links are reentrant, and the tag names
  Telegram `v0.2.10`. Before that is `v0.8.6`, a delivery and dictionary
  release on top of `v0.8.5`: it bounds per-run build images, detects the
  standalone Telegram container by Compose label, records `old_bot_present`
  for stopped-bot rollback, adopts the `/opt/wuwaterm` `releases/rN` layout,
  retains the newest five deployment backups, and expands the 3.7 dictionary
  to 12,054 rows with singular/plural alignment and
  `wuwaterm-cjk-matcher-v6`. Before that are `v0.8.5`, `v0.8.4`, `v0.8.3`,
  `v0.8.2`, `v0.8.1`, `v0.8.0`, `v0.7.2`, `v0.7.1` and `v0.7.0`. Set
  `NEXT_VERSION` to the derived tag explicitly before any release command
  below.
- After publication, update the standalone Core download links in `README.md`
  and `README.zh-CN.md`. Update the latest release and supported lines in
  `SECURITY.md`, and check client requirements against their release notes.
- `contracts/products.json` is a dated snapshot of releases that exist, not a
  target-version file. Core `0.37.0` and its published asset hashes are recorded
  there. For a future release, update `products.core.release` only after it is
  published, using its actual asset names and SHA-256 values; do not invent an
  asset name or SHA-256 for a release that does not exist yet. Leave the
  `products.telegram` entry on its published release.
  `products.telegram` records the published Telegram `v0.18.0`, because the
  installer takes its default Telegram release from that entry.
  `products.web` records the published Web `web-v0.21.0`, because the installer
  takes its default Web release from that entry; `products.windows` records the
  published Windows `v0.25.1`.
- The Telegram release a checkout of this tag prints comes from
  `products.telegram.release.tag` in `contracts/products.json`, falling back to
  `DEFAULT_TELEGRAM_VERSION` in `deploy/setup.sh` only when that file cannot be
  read. Before publishing, verify that recorded tag, that constant and
  `docs/self-hosting.md` name the same published release. The `v0.34.0` tag installs Telegram `v0.17.0`. On `main`, Telegram `v0.18.0` embeds Core
  `v0.33.0`. The `v0.32.6` and `v0.33.0` tags use `v0.16.1`
  (embedded Core `v0.32.5` and native wheel `0.4.4`, runtime range
  `>=0.32.2,<1.0`, installer defaults to HTTP mode); the `v0.32.3`–`v0.32.5`
  tags use `v0.16.0` (embedded Core `v0.32.2`, installer defaults to HTTP
  mode). The `v0.32.0`–`v0.32.2` tags record and use `v0.15.0` (pinning Core `v0.31.2` with pure HTTP Core mode); the `v0.29.0`–`v0.31.2` tags record and use `v0.14.0` (pinning Core `v0.28.0` with pure HTTP Core
  mode); the `v0.25.0`–`v0.28.0` tags record and use `v0.13.0` (pinning Core `v0.24.0` with pure HTTP Core mode); the `v0.24.0` tag records and uses `v0.12.0` (pinning Core `v0.23.1` with pure HTTP Core mode); the `v0.23.1` and `v0.23.0` tags record and use `v0.11.0` (pinning Core `v0.22.0` with pure HTTP Core mode); the `v0.21.0` and `v0.22.0` tags record and use `v0.10.0` (pinning Core `v0.20.0` with pure
  HTTP Core mode), the
  `v0.20.0`, `v0.19.0` and `v0.18.0` tags record and use `v0.8.0` (pinning Core `v0.16.0` with pure HTTP
  Core mode), the `v0.17.0` tag records and uses `v0.7.0` (pinning Core
  `v0.16.0` and adding pure HTTP Core mode), the `v0.16.0` tag records and
  prints `v0.6.1`, while the
  `v0.15.0`, `v0.14.1` and `v0.14.0` tags record and print `v0.6.0` (both
  Telegram `v0.6.1` and `v0.6.0` pin Core `v0.13.0`), while the `v0.13.0` tag
  records `v0.5.0` (pinning Core `v0.12.0`) and the `v0.10.2`,
  `v0.10.3`, `v0.11.0` and `v0.12.0` tags record `v0.4.1` (pinning Core
  `v0.10.1`). A Core tag can only record a
  client release that already exists, so the `v0.13.0` tag, frozen before
  Telegram `v0.6.0` was published, keeps `v0.5.0` in its `products.json` and
  `setup.sh`, the `v0.10.2`–`v0.12.0` tags, frozen before `v0.5.0` was
  published, keep `v0.4.1`, and the `v0.10.1` tag keeps `v0.4.0` (which pins Core
  `v0.10.0`). An install from those frozen tags
  therefore names the newer release (`WUWATERM_TELEGRAM_VERSION=v0.18.0`) or runs
  from `main`. The `v0.10.0` tag, frozen before Telegram `v0.4.0` was published,
  keeps `v0.3.1`; that is what the `v0.9.2` tag records too, which pins Core
  `v0.9.1`. Clones of `v0.9.1` and `v0.9.0` record `v0.3.0` (pinning Core
  `v0.9.0`) and `v0.2.10`, and a clone of `v0.8.6` records `v0.2.9`. The tag
  always names a published release; there is no `latest`.
- The Web release works the same way: `products.web.release.tag`,
  `DEFAULT_WEB_VERSION` in `deploy/setup.sh` and the `Web vX 发布页` link in
  the top section of `docs/products.md` name one published release, and
  `test_release_defaults_match_the_recorded_snapshot_and_the_guide` fails when
  they differ. `main` installs Web `web-v0.21.0`. The `v0.36.0` and `v0.37.0` tags use Web `web-v0.20.0`. The `v0.34.0` and `v0.35.0` tags use Web `web-v0.19.0`. The `v0.32.5` through `v0.33.0` tags record and install Web `web-v0.18.6`. The `v0.32.3` and `v0.32.4` tags record and install Web `web-v0.18.5`; the `v0.32.2` tag installs `web-v0.18.4`; the `v0.31.1`, `v0.31.2`, `v0.32.0` and `v0.32.1` tags record and install Web `web-v0.18.3`; the `v0.31.0` tag records and installs Web `web-v0.18.2`; the `v0.29.0`, `v0.29.1` and `v0.30.0` tags record and install Web `v0.17.0`; the `v0.28.0` tag records and installs Web `v0.15.0`; the `v0.25.0`–`v0.27.0` tags record and install Web `v0.13.0`; the `v0.24.0` tag records and installs Web `v0.11.0`; the `v0.23.1` tag and the `v0.23.0` tag record and install Web `v0.11.0`; the `v0.21.0` and `v0.22.0` tags record and install Web `v0.10.0`, the `v0.20.0` tag records and installs Web `v0.9.2`, the `v0.19.0` and `v0.18.0` tags
  record and install Web `v0.9.1`,
  the `v0.17.0` tag records and installs Web `v0.8.0`, the
  `v0.16.0` tag records and installs Web `v0.6.0`, the `v0.15.0` tag
  records and installs Web `v0.5.1`, the `v0.14.1` tag records
  and installs Web `v0.5.0`, the `v0.14.0` tag records and installs Web `v0.4.5`,
  the `v0.13.0` tag records and
  installs Web `v0.4.4`, and the `v0.10.3`, `v0.11.0` and `v0.12.0` tags record
  and install Web `v0.4.3`; the `v0.10.1` and
  `v0.10.2` tags' frozen snapshots record and install `v0.4.1`,
  so those tag checkouts need no Web override; the `v0.10.0` tag's frozen
  snapshot records `v0.3.1`, so an install from that tag passes
  `WUWATERM_WEB_VERSION=web-v0.21.0` or runs from `main`. A clone of `v0.9.0`
  records Web `v0.2.0`, which rejects manuscript v3 files, and needs
  `WUWATERM_WEB_VERSION=v0.3.1` to pair the tagged Core with a manuscript-v3
  Web. `docs/self-hosting.md` and `README.md` say the same.
- Windows product: [v0.25.1](https://github.com/My-Denia/WuwaTerm-Windows/releases/tag/v0.25.1), released independently.
- Supported source profile: `arikatsu`
- Supported game data version:
  `GameVer 4.0.0 | ResVer 4.0.8 | Changelist 9981458`
- Pinned source repository:
  `https://github.com/Arikatsu/WutheringWaves_Data`
- Pinned source commit:
  `fb2fb23e26d5b6ccbae1c5a871e5262ce4704344`
- Fallback source profile: `dimbreath_legacy`
- Fallback pinned commit:
  `e9234ffe094b2d944d16b222d31102e8ab32d954`

These values are not typed into the release notes by hand. The workflow reads
them out of `src/wuwaterm/constants.py` at build time and writes them into the
notes and into `release-manifest.json`, so a stale pin in this file cannot
become a wrong claim in a published release. Keep them in step anyway — this is
the page a reader checks first.

## What A Release Carries

Releases up to and including v0.3.0 carried only the wheel, the sdist and
`SHA256SUMS`: no client binary and no container image. Versions v0.4.0 through v0.6.0 also bundled the client. Future backend releases
use the independent workflows described here.

**Eight backend payloads and two records, and no others:**

| asset | built by | audited by |
| --- | --- | --- |
| `wuwaterm-<version>-py3-none-any.whl` | `python -m build` on `ubuntu-latest` | `twine check --strict`, `scripts/check_package_artifacts.py`, clean-venv install + import + CLI smoke |
| `wuwaterm-<version>.tar.gz` | the same build | the same three |
| `wuwaterm_text_kernel-<kernel-version>-cp311-abi3-*_x86_64.whl` | maturin via the Dockerfile `kernel-wheel` stage on `ubuntu-latest` | install + import on the runner under Python 3.11 and 3.12, embedded `SOURCE_COMMIT` assertion, sha256 sidecar verified before staging |
| `wuwaterm_text_kernel-<kernel-version>-cp311-abi3-win_amd64.whl` | maturin on `windows-latest` | the same three, on Windows |
| `wuwaterm-text-kernel-wasm-<version>.tar.gz` | `cargo build --target wasm32-unknown-unknown --release` on `ubuntu-latest`, packed with `index.mjs`, `index.d.mts` and `manifest.json` | `node crates/wuwaterm-text-kernel-wasm/js/test_contracts.mjs`, sha256 sidecar verified before staging |
| `wuwaterm-core-<version>-windows-x64.zip` | PyInstaller (`packaging/wuwaterm-core.spec`, `--onedir`) on `windows-latest` with uv-managed Python 3.12.16 (OpenSSL 3.5.x) around the release's pure-Python and Windows abi3 wheels with the `api` and `build` extras, no Rust rebuild, plus the Web local workbench build from the release source under `web/` | the packed ZIP extracted into a clean directory and run from there: `wuwaterm-core.exe self-check` and `version --json` (version, source commit, API version, terms schema) must agree with the bundle's `core-manifest.json`, then `scripts/core_bundle_smoke.py` builds a one-character Arikatsu fixture dictionary offline, looks that term up, imports it through the managed control surface, reads the active revision back, builds the companion knowledge database from the same fixture and checks that `/v1/knowledge/query` answers with that character; the same unpacked package then runs the default workbench from `web/` beside the executable with no `--web-dir`, serves the page and its WASM kernel, answers `/v1/local/data/status`, and exits 0; sha256 sidecar verified before staging |
| `wuwaterm-core-<version>-linux-x64.tar.gz` | the same spec and Web build on `ubuntu-22.04` (glibc 2.35, runner binutils, and uv-managed Python 3.12.16 with OpenSSL 3.5.x and a shared `libpython3.12.so`), around the release's pure-Python and Linux abi3 wheels with the `api` and `build` extras | the packed archive extracted and run from `ubuntu:22.04` (glibc 2.35) and `debian:12-slim` (glibc 2.36) with only the bundle mounted, then `scripts/core_bundle_smoke.py` on the `ubuntu-22.04` runner builds a one-character Arikatsu fixture dictionary offline, looks that term up, imports it through the managed control surface, reads the active revision back, builds the companion knowledge database from the same fixture and checks that `/v1/knowledge/query` answers with that character; the same unpacked package then runs the default workbench from `web/` beside the executable with no `--web-dir`, serves the page and its WASM kernel, answers `/v1/local/data/status`, and exits 0; sha256 sidecar verified before staging |
| `wuwaterm-selfhost-<version>.tar.gz` | `scripts/package_selfhost.py` on `ubuntu-latest` | re-read with `scripts/package_selfhost.py --verify` (member set, sha256, mode and required commands); sha256 sidecar verified before staging |
| `SHA256SUMS` | the workflow, over the eight payload files above | verified by re-download while the release is still a draft |
| `release-manifest.json` | the workflow | checked with `scripts/check_release_manifest.py --manifest` against the workflow contract while the release is still a draft |

`release-manifest.json` records the tag, the server version, the source commit, the build time, whether the run was a dry run, the
image names, tags and digests, the payload asset names with their sha256 sums (including the `native_wheels` list and the `wasm_bundle` name), and the game-data pin. It is what makes a
downloaded asset traceable to a commit without trusting the release page.

Since the `manifest_version: 2` schema it also records `api_protocol`
(HTTP API version, supported client range, local-control version),
`data_contract` (terms schema, minimum readable schema, knowledge builder
version and the data pin repeated from `data`), `core_bundles` (per platform
the filename, sha256, size and entrypoint of each Core bundle) and `selfhost`
(the installer package's filename, sha256, size, manifest name, entrypoint and
required host commands). Every v1 field is unchanged in name and type, so a
v1 reader still finds what it expects and ignores the additions.

**Two container images, on the registry rather than on the release page:**
`ghcr.io/my-denia/wuwaterm` (runtime) and `ghcr.io/my-denia/wuwaterm-builder`
(builder). The draft-time push writes only `sha-<7>`. After a maintainer
publishes the GitHub draft, `promote-images` retags the exact digests recorded
in that release's `release-manifest.json` as `vX.Y.Z` and `X.Y`. The full
version tag is immutable; the `X.Y` registry tag advances to a newer patch only after
its current OCI version label and immutable tag agree. Missing or conflicting
version evidence, registry read failures and rollback attempts stop promotion.
Both images are checked before any tag changes. Published-release workflow runs
have unique groups; their promotion jobs share one group with `queue: max` and
`cancel-in-progress: false`. This retains up to 100 pending jobs; further jobs
are canceled when that queue is full. GitHub queues by when jobs start waiting,
not release publication or version order. An older patch arriving after a newer
promotion can therefore fail the rollback preflight without writing any tags.
See the [Actions concurrency contract](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency).
A rerun skips tags already at the recorded digest.
Final reads also refuse an externally changed immutable tag or a newer minor
version. Inspection and retagging have no compare-and-swap guarantee, and the
registry has no transaction across tags: a race or write failure can still leave a
partial promotion, which a rerun completes after the failure is resolved. A discarded
draft therefore cannot leave release-looking registry tags. Both images are
published because the runtime image is useless without a terminology database,
and that database is built by the builder image and is never distributed. The
images save the local image build and nothing more: the generic path still
needs a source checkout at the release tag for the Compose files, the
entrypoints, the data build and the verification scripts. Say that in the
notes; do not let "images are published" be read as "no checkout needed".

## Independent Windows client release

[WuwaTerm-Windows](https://github.com/My-Denia/WuwaTerm-Windows) owns its own build and release workflow.
The [v0.4.0 release](https://github.com/My-Denia/WuwaTerm-Windows/releases/tag/v0.4.0) is unsigned; see its repository for
current release instructions and SmartScreen guidance. Existing Core bundled
release assets remain available unchanged.

## Validation

The gates run on CI. The candidate is
the reviewed `origin/main` commit whose `CI` run completed successfully (see
[The Flow](#the-flow), steps 1 and 4): read that run's job list.

`python scripts/validate.py` is hygiene, architecture boundaries, the API
contract, the release manifest, ruff, typing and the test suite, in that order,
and it is the same entry point CI's server matrix runs. It is not the whole
pull request: the lock-drift check, the packaging audit, Web and Windows
contract checks, and the Docker boundary job are separate CI jobs. Confirm on a
successful `main` push run, or a `ci.yml` dispatch on `main`, for that exact
commit; a pull request run does not qualify.

For 0.8.4 specifically, also confirm:

- `docs/api/openapi.json` matches the generated document at version `0.8.4`
  (`python scripts/check_api_contract.py`), and `uv.lock` carries the same
  version. No request or response shape moves in this release: the version
  string is the only OpenAPI change.
- The rebuilt database carries all 655 `Term<n>_Title` pairs, including a
  non-curated pair such as `Term260001_Title` / `镇抚司` / `Internal Security
  Agency`; exact lookup uses it.
- A model response that stopped at a length cap is refused instead of returned
  as a finished translation. `finish_reason` `length` or `max_tokens` answers
  `llm_unavailable` (503) through the existing unusable-output reason, semantic
  review still answers `not_reviewed`, and `stop`, `tool_calls`,
  `content_filter`, a missing field and `null` keep their previous behaviour.
- The evaluation harness reports no met gate it cannot support: an undecidable
  verdict joins the not-correct side of the comparison, a group with no items
  is `not_executed`, every receipt carries the absolute correct, wrong,
  undecidable and not-judged counts per path, and a led-astray occurrence
  occupies exactly one bucket.
- `pyproject.toml` keeps the `certifi>=2026.10.19` floor, and the
  dependency-audit workflow fails on high and critical advisories and refuses a
  report that does not cover every pin selected on this platform.
- `python scripts/validate.py` runs the test suite when no file descriptor 9 is
  inherited, and still refuses a mutating entry point that inherits one.
- Term matching can differ from `0.8.0` by design for text carrying the three
  new core terms or a surface whose prepared spelling is NFKC; check a sample
  translation before quoting one in the release notes.
- Release notes carry no evaluation internals, corpus text or private paths.

The 0.8.0 capability checks still apply to this release:

- With no `context`, a translation request body is byte-for-byte what 0.7.x
  sent (the golden tests in `tests/test_llm_transport.py` and the sentence
  suites).
- `WUWATERM_SEMANTIC_REVIEW_ENABLED` is unset by default in `deploy/env.example`
  and `.env.example`; with it unset, `GET /v1/capabilities` does not list
  `semantic-review-v1` and `POST /v1/semantic-reviews` answers
  `llm_unavailable` (503) without a model call. The release notes say the
  feature is experimental and that public deployments keep it off.
- Long texts are cut by `segmentation-v1` and keep their separators; the old
  hard cut no longer inserts a `\n`.
- The Core CI's `API to Web contract`, `API to Windows contract` and
  `API to Telegram contract` jobs pass against the pins
  (`contracts/web-ref.txt`, `contracts/windows-ref.txt`,
  `contracts/telegram-ref.txt`) this release carries. `0.10.3`, `0.11.0`,
  `0.12.0`, `0.13.0` and `0.14.0` pin Web `v0.4.3`
  (`ba8d01b26e7dd7d0ca3c1e28a61a847d5dc5a131`) and Windows `v0.6.3`
  (`d0bd6c4b2b4c6e55315dc1b804d379c02aebb854`), the two consumers of the
  `wuwaterm-manuscript-v4` format, which sends
  `X-WuwaTerm-Review-Features: dense-128,reason-v1` and stores the 128-finding
  page with its reasons. The `web_revision` / `windows_revision`
  values in `contracts/ci-source-epochs.json` carry the same revisions,
  because `scripts/ci_source_epoch.py resolve` compares the source's pin blob
  to that config and fails the release preflight when the two disagree. A pin
  move updates `contracts/web-ref.txt`, `contracts/windows-ref.txt`,
  `contracts/ci-source-epochs.json`, and `contracts/products.json` together in
  one commit. `main` after `v0.10.2` moved them to
  Web `v0.4.2` (`262d715527eeb7c64ee9c6d922b3c34d7722813b`) and Windows `v0.6.2`
  (`f60e14618b60eacf9841c4b1aca5d3e427fa37a0`), and `0.10.3` moved them to the
  two revisions above, together with the installer's default Web release. The
  `v0.14.1` tag pins Web `v0.5.0`
  (`6cd0a7c5c65243c3d2cd741dc567690fa941f460`) and Windows `v0.7.0`
  (`d87a66c37b1d4809774774c45bc5731f6ebb66d2`), the first pair of consumers of
  `wuwaterm-manuscript-v5`, and the `v0.15.0` tag pins Web `v0.5.1`
  (`13faa392cd6f4826d2115ae8ad04117a95577ffe`) and Windows `v0.7.1`
  (`1ada119a0ff9284359fff2740f887140f6324545`), the `v0.16.0` tag pins Web
  `v0.6.0` (`eed5d30e26c6446dbff49aa63905ec3ba2db9677`) and Windows `v0.8.0`
  (`97c659e22b97f05b9a817c0740ca19d4add63441`), commits `77eb78eb`..`02c731e8`
  pinned Web `v0.7.0` (`df0a4d0ca578f35c5cdbecf6ec9672bdbf74f5a0`) and Windows
  `v0.9.0` (`e6835f38dfcc0ac217bc0cc8c608ad6570668428`), the `v0.17.0` tag
  through `5d1435a3` pinned Web `v0.8.0` (`c3c64e07d67c64adedaa551e53e1b0e31a898e0e`)
  and Windows `v0.10.0` (`866b6c4efc0730e19b70a2d35bbc4ecd8612af47`), and the
  `v0.19.0` (`df6b81b1d6a91de957f24f222f469ca7ca0c3c6c`) and `v0.18.0`
  (`83a7e1df8e8ce79c8986df366dbfaf8a8de8b378`) tags pin Web
  `v0.9.1` (`0f220b3fcc64eabfecd97b1b42272213abfae3e7`)
  and Windows `v0.11.0` (`649624c1d11fcb8a02570fc85a66bcb3b5f7f0c2`), the
  `v0.20.0` (`696efffd5fcf7e6a68bb92246e38311e02faf867`) tag pins
  Web `v0.9.2` (`43293e58898f60687ad5b416cc492423960c70a3`) and Windows
  `v0.11.0` (`649624c1d11fcb8a02570fc85a66bcb3b5f7f0c2`), and the
  `v0.21.0` (`aef81b41d9a4a7cedfd597f9eaa2c508619898c5`) and `v0.22.0`
  (`ce6c97d2a0bfc1a0ab38373970025e939c6c6778`) tags pin
  Web `v0.10.0` (`ba9337e998ec8a78f32ba3911f88b832665c710b`) and Windows
  `v0.13.0` (`d1e0f52825d24cd3f97c495b08d4a3e44ac27010`), and the
  `v0.23.0` (`42c113a4a90bc3582a7a8d428fd315bf776b25e5`) and `v0.23.1`
  (`8f320d5a9dc5102175bb268a2b454a4431e54d02`) tags pinned
  Web `v0.11.0` (`65ecf3b505105e435beefe5ee75701f06aa16e23`) and Windows
  `v0.14.0` (`ed14004bdf353cba75f8311310e06ecc8c3805c8`), the `v0.24.0` tag
  (`f48597a0a96a96c578f169b853d1f7806d42bc6a`) pinned Web `v0.11.0`
  (`65ecf3b505105e435beefe5ee75701f06aa16e23`, with `contracts/web-ref.txt`
  on Web main `2164dc57be1e6c117bd6a8ef19f91f1a4a811241`) and Windows
  `v0.15.0` (`6d92b8cc58456d6eb63610f1eb263e3a7b3d281e`), the `v0.25.0`–`v0.27.0`
  tags pinned Web `v0.13.0` (`d261dea5c1389927377dfbaccb06c71441e9da7a`) and
  Windows `v0.16.0` (`b2cfc636ecbd0395398405750e8c2773c5136539`), the `v0.28.0`
  tag pinned Web `v0.15.0` (`24b82fbaff769d6c11eb529a1344c7b6da97fed6`) and
  Windows `v0.18.0` (`860147fd3459282908045e0cfcf9d066e6dd1c02`), the `v0.29.0` and `v0.29.1` tags pinned Web
  `v0.17.0` (`b8761ce9f732f4a29f73972a642c30e845c2847d`) and Windows
  `v0.20.0` (`da9d3d570d8819a7d71e6b69e5a4d340d0a0a85c`), the `v0.30.0`
  tag pinned Web `v0.17.0` (`b8761ce9f732f4a29f73972a642c30e845c2847d`) and
  Windows `v0.21.0` (`0a48f30f0bc3123808b3d7596ef588ebf24dbcc3`), the `v0.31.0`
  tag pinned Web `web-v0.18.2` (`eb7a9a4301f77cd9d251f5afc7ba56299195432d`) and
  Windows `v0.22.0` (`8342e532843a3f510671ad5e11cbd0e588cdaf44`), the
  `v0.31.1`, `v0.31.2`, `v0.32.0` and `v0.32.1` tags pin Web `web-v0.18.3`
  (`3b108cf54a92b8d8c459b71ea917b70ca5918cc1`) and Windows `v0.23.0`
  (`8589da7f57c2aa4064eb1657592330484e4f5532`), `v0.32.2` pins Web
  `web-v0.18.4` (`50507999b4a3f3382669850341903092da461a06`) and Windows
  `v0.23.0` (`8589da7f57c2aa4064eb1657592330484e4f5532`), `v0.32.3` and
  `v0.32.4` pin Web `web-v0.18.5` (`2b0ebca3a2029d83577cc52067f2fa9036e2ba51`)
  and Windows `v0.23.1` (`118906cc1ffb94e41d47634695764d61ed4447f2`), and
  `v0.32.5` pins Web `web-v0.18.6` (`52e6842167b5df5b1e775129318b1d7e7757fac7`)
  and Windows `v0.23.1` (`118906cc1ffb94e41d47634695764d61ed4447f2`). The `v0.32.6` and `v0.33.0` tags pin Web `web-v0.18.6`,
  Windows `v0.23.2` and Telegram `v0.16.1`. On
  `main`, Web is `web-v0.21.0` (`150433f8a5e893469905166094d4dce529874fd6`)
  and Windows is `v0.25.1` (`8ec08b1948bc1ccf28d86104581f9c429040d69f`); the `v0.14.0`
  tag pins Web `v0.4.3` (`ba8d01b26e7dd7d0ca3c1e28a61a847d5dc5a131`) and Windows
  `v0.6.3` (`d0bd6c4b2b4c6e55315dc1b804d379c02aebb854`). `ci_pins` in
  `contracts/products.json` names the same Web and Windows revisions as
  `contracts/web-ref.txt` and `contracts/windows-ref.txt` on `main`.
- Telegram `0.18.0` requires the Core HTTP API for lookup and translation.
  A missing `WUWATERM_CORE_API_URL` or `WUWATERM_CORE_MODE=local` stops the
  bot before polling. The bot does not open a dictionary. Its pinned Core
  wheel handles text processing and segmentation in the bot. Updating the
  HTTP service leaves that wheel unchanged until Telegram updates
  `core-lock.json` and releases again.
  Telegram `0.18.0` and `0.17.0` pin the published Core `v0.33.0` wheel and
  Linux native wheel `0.4.4` (runtime range remains `>=0.32.2,<1.0`; `0.16.1` pinned Core `v0.32.5`; `0.16.0`
  pinned Core `v0.32.2`; `0.15.0` pinned Core `v0.31.2`; `0.14.0` pinned Core `v0.28.0`; `0.13.0` pinned Core `v0.24.0`; `0.12.0` pinned Core `v0.23.1`; `0.11.0`
  pinned Core `v0.22.0`; `0.10.0` and `0.9.0` pinned Core `v0.20.0`; `0.8.0`
  and `0.7.0` pinned Core `v0.16.0`).

The installer and Web checks from 0.7.x still apply to this release:

- `./deploy/setup.sh --with-web` starts the Web workbench on Docker 29.1.3
  with the default `WUWATERM_LOCAL_DB_PATH=/var/lib/wuwaterm-web/pool.sqlite3`:
  the host `state-web/data/` is mounted at `/var/lib/wuwaterm-web`, not below
  the read-only `/app`, so the daemon creates no mountpoint inside the bundle.
- A `state-web/web.env` that still names `/app/data/pool.sqlite3` keeps
  working, and a relative `WUWATERM_LOCAL_DB_PATH` is refused before any
  container starts.
- `v0.7.1` is not offered as the `--with-web` tag in the release notes or
  `docs/self-hosting.md`; it was published from `c1d6843`, which predates the
  mount fix, and `contracts/products.json` / `docs/products.md` no longer
  attribute that fix to it.
- On a clean host with a verified standalone Compose binary, `deploy/setup.sh`
  reports `updates: not adopted` when `adopt` refuses, and retries on the next
  run instead of claiming the metadata is already there. `--status` reads the
  same pointer. This is what a first install now says, so check the wording
  before quoting it in the release notes.
- `--with-web` against the published WuwaTerm-Web `v0.1.0` assets installs the
  `archive.name` archive, runs `bundle/start.mjs` and passes the edge-gated
  readiness probe. The installer tests cover this with fixtures; a real host
  still has to be checked once per release.
- `review-v2` reports a one-character Chinese resonator name in a context the
  translation step referenced (`欢迎椿`, `快找椿`) and still ignores an ordinary
  word covering it (`香椿`, `臭椿`, `椿树`, `椿芽`). A `心` mention still needs a
  name-like context, so `心很重要` is neither referenced nor reported. An
  `en -> zh` source mention is spelled exactly as sentence locking spells it (one
  trailing `s`/`es`), while a `zh -> en` target may also answer with the singular
  of a plural dictionary entry (`海蚀` -> `Waveworn Phenomenon`) except for
  resonator and speaker names, which take the plural only. Without alignments,
  a pair whose sentence counts differ but whose paragraph counts match is still
  judged paragraph by paragraph instead of being left unassessed. The canonical
  matcher label is `wuwaterm-cjk-matcher-v16` with the v12 matcher functions
  and lexicon slice, so resolution contexts carrying an older hash, `v12`
  included, are stale by design, not by accident.
- `docs/self-hosting.md`'s backup and restore steps still match what
  `./deploy/setup.sh --with-web` writes under `state-web/`.
- `docs/api/openapi.json` matches the generated document after the version and
  description changes (`python scripts/check_api_contract.py`).
- The Web workbench is still a separate product with its own release. This
  repository carries the installer and verification path for `--with-web`,
  which installs the published `manifest-{root|prefix}.json` and
  `SHA256SUMS-{root|prefix}` package; the Core release notes link that package
  instead of shipping it.
- The Telegram bot is a separate product too, and the first-install entry must
  say so: `./deploy/setup.sh --with-telegram` installs the standalone
  WuwaTerm-Telegram product as a container against Core's HTTP API and starts
  no bot from this checkout, and `--status` reports the product and the
  deprecated inline bot separately. Release notes must not tell a new
  installer to run `--with-telegram` expecting `wuwaterm-bot`.

For a locally built release candidate database, also run:

```bash
python scripts/verify_db.py data/terms.candidate.db --profile arikatsu --require-free-text-exclusions --require-free-text-zh-exclusions --require-localized-terms
python scripts/verify_seed_terms.py data/terms.candidate.db
python scripts/verify_exact_hits.py data/terms.candidate.db --sample-size 500
python scripts/verify_idempotent_build.py --data-dir data/wutheringdata --out-dir goal-runs/wuwaterm-v2-translator --profile arikatsu
```

The packaging gates (`python -m build`, `twine check --strict`,
`scripts/check_package_artifacts.py`) still exist and still have to pass, but
CI and the release workflow call the same package workflow; the release run
builds and checks the exact assets it uploads.

Release only after all required Core CI jobs and configured review workflows
pass for the exact commit. Windows releases follow their own repository gates.

## Privacy And LLM Notes

- Exact database hits are dictionary-first and do not call the LLM.
- Free-text sentence translation can call an OpenAI-compatible endpoint only
  when the maintainer configures one.
- Telegram bot tokens, OpenAI-compatible API keys, device credentials, owner
  IDs, chat IDs, `.env` files, runtime settings, deployment logs, and host
  names, addresses or paths that identify a deployment must not appear in
  release notes, release assets, commits, or screenshots.
- Operational logs must keep chat, user, and message identifiers redacted.

## Distribution Boundary

- Do not publish generated `terms.db` files as release assets.
- Do not publish generated TextMap data or bulk Wuthering Waves game data.
- Do not copy upstream game data into this repository.
- The published container images carry the application, not data: the runtime
  image has no terminology database in it and the builder image has no game
  data in it. Whoever runs them builds the database themselves.
- State that the MIT license covers this project's source code only, not
  Wuthering Waves game data or in-game terminology.

## The Flow

1. **Pick the commit.** Fetch and fast-forward `main`, and record the exact
   reviewed `origin/main` commit that passed CI and review. That SHA is the
   release target and is what goes into `target_commit`.
2. **Dry run first.** Dispatch the release workflow with `dry_run=true`. A dry
   run builds every asset and both images, without a registry login, image push,
   or release. Read its `release-assets` artifact before the real run. A run
   dispatched on `main` accepts only a target already on `main`, dry runs
   included. To dry-run a candidate commit, dispatch from its branch with
   `--ref`; its exact control and target must still satisfy the source contract
   rules (the current consumer pins and retired Telegram package layout). Dry
   runs require a
   stable `X.Y.Z` version, skip the receipt gate, and do not prove receipt
   verification.
3. **Record the registry baseline** using the block below before dispatch.
4. **The real run** creates a **draft**. It is the only mode that logs in to
   the registry, pushes images, or touches releases, and the two jobs that can
   do so are unreachable from any other trigger. The push runs only after the
   wheel, the sdist and both image builds have already
   succeeded, so a release tag is never pushed for a commit whose package or
   images had failed:

   ```bash
   NEXT_VERSION=vX.Y.Z
   reviewed_main_commit=<reviewed-main-commit-sha>
   gh workflow run release.yml --ref main \
     -f target_commit="$reviewed_main_commit" -f dry_run=false
   gh run list --repo My-Denia/WuwaTerm --workflow=release.yml \
     --event workflow_dispatch --limit 5 --json databaseId,headSha,createdAt,status
   # Select the run from this dispatch by time and source; do not assume latest.
   release_run_id=<matching-run-id>
   gh run view "$release_run_id" --repo My-Denia/WuwaTerm --json status,conclusion,jobs
   ```

   Before any write, the workflow verifies a schema 3 CI receipt for the exact
   source, trusted main control revision and all common and contract jobs. The
   complete run and selected jobs must succeed. Old receipts and failed,
   skipped or incomplete selected jobs do not qualify. If a source has
   no qualifying receipt, redispatch the current CI on main for that exact
   source, wait for the entire run to complete successfully, then separately
   verify that attempt before passing its run ID to the release:

   ```bash
   gh workflow run ci.yml --ref main -f target_commit="$reviewed_main_commit"
   # Select the matching dispatch; do not assume latest. Wait for completed/success.
   gh run list --repo My-Denia/WuwaTerm --workflow=ci.yml --event workflow_dispatch
   validation_run_id=<matching-completed-successful-ci-run-id>
   gh run view "$validation_run_id" --repo My-Denia/WuwaTerm --json status,conclusion,jobs
   GH_REPO=My-Denia/WuwaTerm python scripts/verify_ci_source.py verify \
     "$reviewed_main_commit" --run-id "$validation_run_id"
   gh workflow run release.yml --ref main -f target_commit="$reviewed_main_commit" \
     -f dry_run=false -f validation_run_id="$validation_run_id"
   ```

   Use a current main checkout for the separate verification. Every attempt
   needs its own receipt; re-running failed jobs alone cannot supply one.

   The workflow also refuses a present tag, malformed version, or source that
   is not an ancestor of `origin/main`.
5. **Read the draft back** ([Draft Readback](#draft-readback)). Everything that can be checked is
   checked while the release is still a draft, because a draft can be deleted
   and a published release cannot.
6. **Publish** by hand. The workflow never publishes.
7. **Read the published release back** and only then report it as released.

A draft has no tag. GitHub creates `refs/tags/<tag>` at the moment of
publication, not at draft creation, which is why deleting a draft leaves
nothing behind and why the tag-absence check is meaningful right up to the
publish command. The only registry tags a discarded draft can leave are
`sha-<7>` (unconfusable with `vX.Y.Z` / `X.Y`). If `promote-images` fails
after publication, re-run that job on the same workflow run; do not create
another draft.

## Registry Baseline Before Dispatch

Run these blocks in one Bash session after choosing the reviewed source. Keep
`verify_dir` and the `probe` function for the draft and published readbacks.
A patch release may already have a minor tag: capture its digest before dispatch
and require that digest to remain unchanged until publication. The new full-version
tag must be absent. This example stops on denied/failed lookups; use the existing
authenticated inspection route to establish equivalent evidence, never infer absence.

```bash
NEXT_VERSION=vX.Y.Z
reviewed_main_commit=<reviewed-main-commit-sha>
set -euo pipefail
verify_dir="$(mktemp -d)"
major_minor="${NEXT_VERSION#v}"; major_minor="${major_minor%.*}"

probe() {
  local repository="$1" ref="$2" token code digest headers
  headers="$verify_dir/headers-${repository##*/}-$ref"
  token="$(curl --fail -sS "https://ghcr.io/token?scope=repository:$repository:pull" | jq -er .token)" || return 1
  code="$(curl -sS -D "$headers" -o "$verify_dir/manifest-${repository##*/}-$ref.json" -w '%{http_code}' \
    -H "Authorization: Bearer $token" \
    -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json' \
    "https://ghcr.io/v2/$repository/manifests/$ref")" || return 1
  digest="$(awk 'tolower($1) == "docker-content-digest:" {gsub("\r", "", $2); print $2}' "$headers")"
  if [ "$code" = 404 ]; then digest=-; fi
  printf '%s %s\n' "$code" "${digest:--}"
}

: > "$verify_dir/minor-before.tsv"
for repository in my-denia/wuwaterm my-denia/wuwaterm-builder; do
  observed="$(probe "$repository" "$major_minor")"
  [[ "$observed" =~ ^(200\ sha256:[a-f0-9]{64}|404\ -)$ ]]
  printf '%s\t%s\n' "$repository" "$observed" >> "$verify_dir/minor-before.tsv"
done
```

## Draft Readback

Run all of it. A single failure stops the publication.

```bash
NEXT_VERSION=vX.Y.Z
reviewed_main_commit=<reviewed-main-commit-sha>
set -euo pipefail

# 1. Exactly the ten authorized assets, and no more.
test "$(gh release view "$NEXT_VERSION" --json assets --jq '.assets | length')" -eq 10
gh release view "$NEXT_VERSION" --json assets --jq '.assets[].name' | sort

# 2. The bytes on the release page are the bytes the checksums describe.
: "${verify_dir:?Run the registry baseline before dispatch}"
gh release download "$NEXT_VERSION" --dir "$verify_dir"
(cd "$verify_dir" && sha256sum -c SHA256SUMS)

# 3. The manifest describes the commit that was reviewed, and a real run.
test "$(jq -r .source_commit "$verify_dir/release-manifest.json")" = "$reviewed_main_commit"
test "$(jq -r .tag "$verify_dir/release-manifest.json")" = "$NEXT_VERSION"
test "$(jq -r .dry_run "$verify_dir/release-manifest.json")" = "false"
test "$(jq -r .images.runtime.digest "$verify_dir/release-manifest.json")" != "null"
test "$(jq -r .images.builder.digest "$verify_dir/release-manifest.json")" != "null"

# 4. The tag must STILL be absent. GitHub ignores target_commitish once a tag
#    exists, so a tag created by anyone between the dispatch and this moment
#    would silently retarget the release.
tag_lookup_status=0
git ls-remote --exit-code --tags origin "refs/tags/$NEXT_VERSION" >/dev/null || tag_lookup_status=$?
test "$tag_lookup_status" -eq 2
```

A `git ls-remote --exit-code` status of 2 means no matching ref was found,
which is the expected pass state before publication. A status of 0 means the
tag exists — stop. Any other status is a lookup ERROR, not an absence, and is
also a stop: the check must fail closed when it cannot answer.

**Then compare the registry to the pre-dispatch baseline**, without writing tags.
A new full-version tag must not exist. An existing minor tag must still have its
old digest; a missing minor tag must still be absent. The draft sha images must
match the downloaded manifest.

```bash
# Draft registry guard: preserve the pre-dispatch minor baseline.
set -euo pipefail
: "${NEXT_VERSION:?Set the candidate tag}"
: "${reviewed_main_commit:?Set the reviewed full SHA}"
: "${verify_dir:?Use the baseline/readback directory}"
short="${reviewed_main_commit:0:7}"
major_minor="${NEXT_VERSION#v}"; major_minor="${major_minor%.*}"
for repository in my-denia/wuwaterm my-denia/wuwaterm-builder; do
  expected_digest="$(jq -er --arg name "ghcr.io/$repository" '.images[] | select(.name == $name) | .digest' "$verify_dir/release-manifest.json")"
  [[ "$expected_digest" =~ ^sha256:[a-f0-9]{64}$ ]]
  test "$(probe "$repository" "sha-$short")" = "200 $expected_digest"
  test "$(probe "$repository" "$NEXT_VERSION")" = '404 -'
  before="$(awk -F '\t' -v repo="$repository" '$1 == repo {print $2}' "$verify_dir/minor-before.tsv")"
  [[ "$before" =~ ^(200\ sha256:[a-f0-9]{64}|404\ -)$ ]]
  test "$(probe "$repository" "$major_minor")" = "$before"
done
```

Record and independently review the draft itself, not only its manifest. Keep the
raw response and its SHA256 with the artifact audit. The release API URL identifies
the same release object for the final read, even if its tag or target is later edited.

```bash
release_api="$(gh release view "$NEXT_VERSION" --repo My-Denia/WuwaTerm --json apiUrl --jq .apiUrl)"
gh api "$release_api" > "$verify_dir/audited-release.json"
sha256sum "$verify_dir/audited-release.json"
```

After publication, the new full and minor tags must match the release manifest's
digests. Existing immutable release tags, including `v0.6.0`, must retain their
recorded digests. Historical `v0.4.0` / `0.4` must also remain unchanged. Use
an authenticated `docker buildx imagetools inspect` or package-version readback
when anonymous access is denied; do not change package visibility implicitly.

## Publish

The Python checks use isolated mode (`-I`) so `PYTHONOPTIMIZE` or local module
settings cannot disable or replace their validation. A stable release must have
`prerelease=false` before and after publication.

**Repeat the tag check here, in the same block as the publish command.** The
one in the draft readback above finished before the registry probes, and those
take minutes. GitHub ignores `target_commitish` once the tag exists, so a tag
created by anyone in that gap would silently retarget the release at publish
time — and the check is only worth anything if nothing can happen between it
and the command it guards:

```bash
# Publication guard: bind the audited draft, source, body and assets.
set -euo pipefail
: "${NEXT_VERSION:?Set the candidate tag}"
: "${reviewed_main_commit:?Set the reviewed full SHA}"
: "${verify_dir:?Use the independently reviewed readback directory}"
: "${audited_snapshot_sha256:?Set the snapshot hash accepted by the artifact audit}"
release_api="$(python3 -I - "$verify_dir/audited-release.json" "$audited_snapshot_sha256" <<'PY'
import hashlib, json, re, sys
from pathlib import Path
raw = Path(sys.argv[1]).read_bytes()
assert hashlib.sha256(raw).hexdigest() == sys.argv[2], 'audited snapshot changed'
url = json.loads(raw)['url']
assert re.fullmatch(r'https://api.github.com/repos/My-Denia/WuwaTerm/releases/[0-9]+', url), 'wrong release repository/object'
print(url)
PY
)"
gh api "$release_api" > "$verify_dir/current-release.json"
python3 -I - "$verify_dir/audited-release.json" "$verify_dir/current-release.json" "$NEXT_VERSION" "$reviewed_main_commit" <<'PY'
import json, re, sys
from pathlib import Path
old, current = [json.loads(Path(path).read_text()) for path in sys.argv[1:3]]
tag, source = sys.argv[3:5]
assert re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', tag)
assert re.fullmatch(r'[0-9a-f]{40}', source)
def fingerprint(doc):
    assert doc['tag_name'] == tag and doc['draft'] is True, 'not the expected draft'
    assert doc['prerelease'] is False, 'not a stable release draft'
    assert doc['target_commitish'] == source, 'draft target changed'
    assert isinstance(doc['id'], int) and doc['id'] > 0
    assert isinstance(doc['body'], str) and doc['body'].strip()
    assets = doc['assets']
    assert len(assets) == 10, 'wrong asset count'
    version = tag[1:]
    names = {a['name'] for a in assets}
    expected = {
        f'wuwaterm-{version}-py3-none-any.whl', f'wuwaterm-{version}.tar.gz',
        f'wuwaterm-text-kernel-wasm-{version}.tar.gz',
        f'wuwaterm-core-{version}-windows-x64.zip',
        f'wuwaterm-core-{version}-linux-x64.tar.gz',
        f'wuwaterm-selfhost-{version}.tar.gz',
        'SHA256SUMS', 'release-manifest.json'}
    native = {n for n in names if re.fullmatch(
        r'wuwaterm_text_kernel-[0-9]+\.[0-9]+\.[0-9]+-cp311-abi3-[A-Za-z0-9_]+\.whl', n)}
    assert expected <= names, 'missing expected asset names'
    assert len(native) == 2, 'wrong native wheel count'
    assert any(n.endswith('-win_amd64.whl') for n in native), 'no windows native wheel'
    assert names == expected | native, 'wrong asset names'
    for asset in assets:
        assert asset['state'] == 'uploaded' and asset['size'] > 0
        assert re.fullmatch(r'sha256:[0-9a-f]{64}', asset['digest']), 'missing asset digest'
    return (doc['id'], doc['name'], doc['body'], sorted(
        (a['id'], a['name'], a['size'], a['digest']) for a in assets))
assert fingerprint(old) == fingerprint(current), 'audited release body/assets changed'
PY

tag_lookup_status=0
git ls-remote --exit-code --tags https://github.com/My-Denia/WuwaTerm.git "refs/tags/$NEXT_VERSION" >/dev/null || tag_lookup_status=$?
test "$tag_lookup_status" -eq 2

gh release edit "$NEXT_VERSION" --repo My-Denia/WuwaTerm --draft=false --prerelease=false --latest --target "$reviewed_main_commit"
```

That explicit command publishes the GitHub draft. The sha-tagged images may
already be visible before it. These reads and publication are not a transaction
against an independent concurrent publisher; stop on observed drift and verify
the published result. A published tag/release cannot be taken back quietly.

## Post-Publish Readback

```bash
# Published release state: stable, public and bound to the reviewed source.
set -euo pipefail
: "${NEXT_VERSION:?Set the published tag}"
: "${reviewed_main_commit:?Set the reviewed full SHA}"
: "${verify_dir:?Use the reviewed readback directory}"
gh release view "$NEXT_VERSION" --repo My-Denia/WuwaTerm --json tagName,targetCommitish,isDraft,isPrerelease,url,assets > "$verify_dir/published-release.json"
python3 -I - "$verify_dir/published-release.json" "$NEXT_VERSION" "$reviewed_main_commit" <<'PY'
import json, sys
from pathlib import Path
release = json.loads(Path(sys.argv[1]).read_text())
assert release['isDraft'] is False and release['isPrerelease'] is False, 'release is not public and stable'
assert release['tagName'] == sys.argv[2] and release['targetCommitish'] == sys.argv[3], 'published release source differs'
PY
tag_ref="$(git ls-remote --exit-code --tags https://github.com/My-Denia/WuwaTerm.git "refs/tags/$NEXT_VERSION" "refs/tags/$NEXT_VERSION^{}")" || {
  echo "tag lookup failed or tag missing; stop"
  exit 1
}
tag_sha="$(
  printf '%s\n' "$tag_ref" | awk -v tag="refs/tags/$NEXT_VERSION" '
    $2 == tag "^{}" { print $1; found = 1; exit }
    $2 == tag { fallback = $1 }
    END {
      if (!found && fallback != "") print fallback
      else if (!found) exit 1
    }
  '
)" || {
  echo "tag ref parse failed; stop"
  exit 1
}
test "$tag_sha" = "$reviewed_main_commit"
```

The awk block exists because an annotated tag has to be compared against its
peeled commit ref `refs/tags/$NEXT_VERSION^{}` while a lightweight tag is
compared against the tag ref itself; this repository's tags have been
lightweight, and the block does not depend on that staying true.

Re-download into a fresh directory so the draft assets and audited snapshot
remain intact. Verify the published checksums and compare all ten downloaded
files to the digests accepted in the draft audit. Verifying the draft is not
verifying the release.

```bash
# Published artifact readback: fresh bytes, preserved draft evidence.
set -euo pipefail
: "${verify_dir:?Use the reviewed draft directory}"
: "${NEXT_VERSION:?Set the published tag}"
: "${reviewed_main_commit:?Set the reviewed full SHA}"
published_dir="$(mktemp -d "$verify_dir/published.XXXXXX")"
gh release download "$NEXT_VERSION" --repo My-Denia/WuwaTerm --dir "$published_dir"
(cd "$published_dir" && sha256sum -c SHA256SUMS)
python3 -I - "$verify_dir/audited-release.json" "$published_dir" "$NEXT_VERSION" "$reviewed_main_commit" <<'PY'
import hashlib, json, sys
from pathlib import Path
snapshot = json.loads(Path(sys.argv[1]).read_text())
root = Path(sys.argv[2])
assets = snapshot['assets']
assert len(assets) == 10
assert {p.name for p in root.iterdir()} == {a['name'] for a in assets}
for asset in assets:
    actual = 'sha256:' + hashlib.sha256((root / asset['name']).read_bytes()).hexdigest()
    assert actual == asset['digest'], 'published bytes differ from audited draft'
manifest = json.loads((root / 'release-manifest.json').read_text())
assert manifest['tag'] == sys.argv[3] and manifest['source_commit'] == sys.argv[4]
assert manifest['dry_run'] is False
PY
```

## When Something Is Wrong

- **Before publication:** delete the draft. It has no tag, so nothing else has
  to be undone, and the workflow can be dispatched again for the same version.
- **After publication: do not delete the release and do not delete the tag.**
  A published release and its tag are things other people may already have
  consumed, and deleting either is a maintainer decision made deliberately and
  in the open, never a cleanup step. A defect found after publication ships as
  the next patch release. If a published release genuinely has to be withdrawn,
  that is a decision to take explicitly, not a command to run from a checklist.

## Branch Cleanup

Delete a squash-merged source branch only if it is an ancestor of `main` or
`git cherry main <branch>` prints no `+` lines:

```bash
git merge-base --is-ancestor <branch> main
git cherry main <branch>
```

If the ancestry check fails and `git cherry` prints `+` lines, leave the branch
in place. Report the branch name and tip SHA, and record the restore commands
so the branch can be recreated if it is ever dropped:

```bash
git branch <branch> <tip-sha>
git push origin <tip-sha>:refs/heads/<branch>
```

When merging a release documentation pull request, pass the expected head SHA
to the merge operation. If the wrong documentation change is merged, do not
rewrite `main`; open a revert pull request for the squash merge commit.

## Release Note Template

The workflow generates the notes: the `## <next-version>` section of
`CHANGELOG.md` first, then the six blocks below, with the pin values read from
`src/wuwaterm/constants.py`, the asset names read from the files it is about to
upload, and the image digests read from the build. This is the shape it
produces, and the shape to check before publishing.

The six `###` headings here and the six the workflow writes are pinned to each
other by `tests/test_release_workflow.py`, so this template cannot quietly stop
describing what is published. The prose under each heading is not pinned —
that would make every wording change a two-file edit for no gain — so read the
generated notes before publishing rather than assuming this page.

```markdown
## <next-version>

### Supported Game Data

- Source profile: arikatsu
- Source repository: https://github.com/Arikatsu/WutheringWaves_Data
- Pinned source commit: fb2fb23e26d5b6ccbae1c5a871e5262ce4704344
- GameVer: 4.0.0
- ResVer: 4.0.8
- Changelist: 9981458

### Validation

- `python scripts/validate.py` (hygiene, architecture, API contract,
  ruff, typing, test suite) on the CI matrix
- `python scripts/verify_db.py data/terms.candidate.db --profile arikatsu --require-free-text-exclusions --require-free-text-zh-exclusions --require-localized-terms`
- Packaging: build, `twine check --strict`,
  `scripts/check_package_artifacts.py`, and a clean-environment
  install/import/CLI smoke of the exact wheel and sdist attached here

### Privacy And LLM

Exact database hits do not call the LLM. Free-text sentence translation can call
an OpenAI-compatible endpoint only when the operator configures one. Do not
include tokens, API keys, chat IDs, owner IDs, `.env` files, runtime settings,
deployment logs, or host names, addresses and paths that identify a deployment
in release materials.

### Assets

This backend release attaches ten files from the exact release commit:
a wheel, an sdist, two maturin abi3 native wheels (Linux and Windows,
cp311-abi3 covering Python 3.11-3.14), the wasm text-kernel bundle, the
standalone Core bundles for Windows x64 (`wuwaterm-core.exe`, ZIP) and
Linux x64 (`wuwaterm-core`, tar.gz) - each carrying the Web workbench
under `web/` - the selfhost installer package
(`wuwaterm-selfhost-<version>.tar.gz`), `SHA256SUMS` covering those eight
payloads, and `release-manifest.json` recording the source commit, version,
API and data contracts, Core bundle and selfhost digests, image digests and
game-data pin. Verify downloads with
`sha256sum -c SHA256SUMS`. Windows packages are released separately.

Container images built from the same commit, with their digests:
`ghcr.io/my-denia/wuwaterm` (runtime, which serves the Core HTTP API)
and `ghcr.io/my-denia/wuwaterm-builder` (which fetches the pinned
upstream data and builds and verifies the terminology database). The runtime
image needs a locally built `terms.db` and the builder image is what builds it,
which is why both are published. They save the local image build and do not
replace the source checkout at this tag. Verify that the pull works for you
before relying on it; if it is denied, build from source.

### Distribution Boundary

This release distributes source code, a Python package and container images. It does not distribute generated SQLite
databases, generated TextMap files, or Wuthering Waves game data.

### Known Limitations

- WuwaTerm is an unofficial, independent fan project. It is not affiliated
  with, authorized by, or endorsed by Kuro Games.
- Release artifacts remain self-hosting inputs. The separate anonymous public
  beta is at https://wuwaterm.denia-official.chatgpt.site; it uses one shared,
  first-come pool and has no SLA or per-visitor fairness guarantee.
- Live Telegram operation belongs to the standalone `WuwaTerm-Telegram`
  product and requires maintainer-provided credentials and chat configuration.
- Free-text sentence translation requires an external OpenAI-compatible
  endpoint.
- The HTTP API serves operator-registered devices; there is no public
  registration.
```
