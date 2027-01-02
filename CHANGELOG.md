# Changelog

All notable source changes for this project are tracked here. This repository
does not distribute generated game data or generated SQLite databases.

Web workbench changes are listed in [Web release notes](web/releases/).

## Unreleased

## 1.0.31 - 2027-01-03

- Bounded `FuzzyIndex.search` top-K extraction with `cap + 1` probes and
  tie-streaming `process.extract_iter`, unified top-K tracking into a single
  bounded heap without the `limit > 32` cliff, and reused
  `fuzzy_index.allow_pinyin_partial` for the 5-letter pinyin prefix gate
  (#1160).
- Isolated shared-prefix R1b trust tiers and receipts by folding ambiguity
  conservatively across mixed spans (`old.ambiguous or ref.ambiguous`) with
  NFKC + casefold English keys, and retired hardcoded per-term engine
  overrides from `term_matching.py` (#1161).
- Wired data-driven KB attributes back from `knowledge.db` and packaged
  resources: `kb_dossiers` official resonator pronouns (`zh->en`),
  bidirectional `favor_address` notes, provenance-tracked
  `curated_translation_notes.json` (`Rover` singular-person and 3-sense
  `Forte` disambiguation conditioned on existing official pairs), and
  expanded player jargon in `community_expressions.json` (#1164).
- The native text kernel (wheel 0.4.34) adds O(1) `state_rev` / `is_dirty`
  persisted-revision tracking (`state_rev()`, `mark_saved()`,
  `clear_saved()`, `is_dirty()`), breaks typing coalescing on save, keeps
  local edits inside `begin_group()` on `UndoEntry::Patch`, and exposes
  symmetric PyO3 and WASM bindings (#1162).
- Bundled Web assets in the checkout sync the #1162 O(1) dirty-tracking
  WASM kernel and close 4 Web mutant gaps (#1163). Self-host setup and
  contract pins record Windows 1.1.20 (`e08c85ba`), Web 1.1.24 (`83ae71b7`),
  and Telegram 0.22.0 (`ff7086e8`).

## 1.0.30 - 2027-01-02

- Translation now uses two-tier confidence references
  (`<high_confidence_terms>` and `<ambiguous_candidates>` with a 0-anchor
  signal), whole-document batching up to 10,000 characters, per-entry
  `Meta` pronoun, `Rover` singular-person, and three-sense `Forte` attributes,
  and recovered `community_*_ctx` shorthand (#1148, #1158).
- Core fuzzy lookup reuses pre-normalized term columns with simpler linear
  pruning, optimizes batch preparation and cache keys, and replaces
  `EntityGraph` lookups with native SQLite. `tenacity` is no longer a Core
  runtime dependency (#1142, #1144, #1146, #1147, #1149, #1155).
- The native text kernel (wheel 0.4.33) adds incremental UTF-16 coordinates,
  slices, and state digests, patches local manuscript edits while reusing
  unaffected review windows, prepares `ReviewTable` windows on rebuild to
  stop permanent repartition loops, and eliminates five `O(N)`/`O(U^2)`
  manuscript hot-path traps (#1141, #1143, #1151, #1154).
- Standalone Core bundles Web 1.1.24 (`83ae71b7`), and self-host setup
  defaults to Web 1.1.24, Windows 1.1.19, and Telegram 0.22.0.
  Telegram 0.22.0 moves to SQLite schema 4 (WAL metadata plus lazy
  `<stem>.bodies.db`). Stop Telegram and back up the full state directory
  before upgrading; legacy JSON or schema 1 states must upgrade through
  0.21.0 first, and 0.22.0 cannot roll back to 0.21.0 once migrated.

## 1.0.29 - 2027-01-02

- Glossary scanning maps normalized text back to source offsets only on
  lines with matches, preserving per-group deduplication (#1134).
- The native kernel (wheel 0.4.32) and bundled Web 1.1.23 reuse unaffected
  review windows for eligible insertions inside unpaired source paragraphs
  (#1135).
- Self-host setup defaults to Web 1.1.23, Windows 1.1.18 and Telegram 0.21.0.
  Stop Telegram and back up its state before the SQLite schema 2 upgrade.
  Rollback to 0.20.12 requires exporting the current state with `export-v1`.

## 1.0.28 - 2027-01-01

- The shared Rust kernel (native wheel 0.4.31) automatically pairs new
  translations only with verified empty slots in CSV, TSV, SRT and JSON
  imports. In free-form manuscripts, pair new paragraphs manually to keep
  unrelated text out of your personal translation memory (#1124, #1126).
- Removed unused term locks for protected text and made model requests
  report cancellation causes consistently (#1125).
- Standalone Core bundles Web 1.1.22 (`3118d5c6`), also the self-host
  installer default (#1127).

## 1.0.27 - 2027-01-01

- Sentence and document translation now offer category-labelled glossary
  choices in both directions. The model sees names in context, including
  ambiguous names and ordinary words. Exact lookups still bypass the model,
  and protected markup still has to survive translation. Each batch scans
  the glossary once. Translation no longer runs a separate knowledge search
  (#1116, #1117, #1119, #1121).
- Fuzzy dictionary search now uses RapidFuzz. Native wheel 0.4.30 shares
  Unicode 16.0 and markup handling across text operations (#1099, #1100).
- JSON imports reject duplicate keys in the same object. Clearing a quoted
  CSV or TSV translation preserves the empty quotes on export (#1101).
- Standalone Core bundles Web 1.1.21 (`67e823d0`), also the self-host
  installer default. Typing and review decisions share one undo history.
  New paragraphs can fill vacant translation slots when the surrounding
  text makes the alignment clear (#1104, #1112, #1115, #1120).
- If you install the Core wheel with `--no-deps`, install the new runtime
  dependencies `cachetools>=8.0,<9`, `rapidfuzz>=3.10,<4` and
  `tenacity>=9.0,<10` alongside the matching native wheel.

## 1.0.26 - 2027-01-01

- Native wheel 0.4.29 keeps manually cleared CSV and TSV translations
  empty on export. Reopening the file leaves those rows available for
  translation (#1090).
- Standalone Core and the installer pin Web 1.1.20 (`e1533654`). The
  workbench preserves entry boundaries even in short CSV, TSV, SRT and
  JSON files (#1088). Its updated WASM kernel includes the same export
  fix (#1092). Only one previous manuscript retains a full edit journal
  when switching files (#1091).
- Runtime and builder images reuse the same verified native wheel.
  Recovery tests now cover the full source length, including trailing
  whitespace (#1091).
- The self-host installer defaults to Telegram 0.20.12.

## 1.0.25 - 2027-01-01

- Docker Compose checks `/healthz` every 60 seconds with Bash `/dev/tcp`,
  avoiding a Python startup on each probe. The API logs HTTP 200 responses
  for `/healthz` and `/metrics` at `DEBUG` and keeps other responses at
  `INFO` (#1084).
- Each API process updates `last_used_at` in `devices.db` at most once
  per minute per device. Authentication still checks for revocation and
  a missing database on every request (#1084).
- For unchanged short queries, Core reuses the term lock scan to decide
  whether to show a dictionary miss (#1084).
- Standalone Core and the installer pin Web 1.1.19 (`7e583caf`). The
  workbench keeps the last saved draft when a manuscript exceeds 44 MiB
  and pauses polling while the local workbench tab is hidden (#1085, #1086).

## 1.0.24 - 2027-01-01

- Upgrades from 1.0.22 or 1.0.23 reuse both verified 4.0.0 databases
  without rebuilding them.
- Native wheel 0.4.28 removes the stateless manuscript bindings (#1077).
  Rust now uses one ordered manuscript for editing, history and review
  in `ManuscriptSession`, cutting 1,002 lines of production Rust (#1079).
  On generated manuscripts of 3,200–10,000 units, JSON open time fell
  28–30% and consecutive inserts at the start took 36–37% less time per
  edit. Random inserts were slower (0.0068 to 0.0154 ms at 10,000 units).
- Use `step_unit` for direct unit navigation and `begin_group`/`end_group`
  to undo a batch as one transaction. Each edit returns `step.info` and
  `step.stats` inline (#1079).
- Incremental review now handles whitespace at window boundaries,
  replacements spanning windows and splits or merges of adjacent units
  (#1080).
- Standalone Core and the installer pin Web 1.1.18 (`63c4959c`).
  The workbench uses the WASM session to undo a continuous translation
  in one step even when it spans more than 50 segments (#1081, #1082).

## 1.0.23 - 2027-01-01

- Upgrading from 1.0.22 reuses both verified 4.0.0 databases. With
  `prompt_injection=True`, retrieval skips probe extraction and batched
  FTS5 queries. This removes the last use of the cross-unit FTS cache.
  Mean retrieval time fell from 7.576 ms to 2.095 ms across 71 inputs
  (72.3%). Standalone searches still use FTS5 (#1071).
- Native wheel 0.4.27 adds `ManuscriptSession`. Edits update a
  `ChunkedOffsetIndex` and incremental `UnitStats`, refresh the `ReviewTable`
  lazily and use inverse operations for undo (#1069). Callers can read
  `info`, `overview` and `delivery_check` without a manuscript snapshot,
  apply window changes from `step.review` and fetch review keys for
  arbitrary ranges with `review_keys_for_ranges` (#1073).
- Standalone Core bundles Web 1.1.17 (`69f73106`). The installer pins
  the same release. Web uses the WASM session for incremental review
  and groups consecutive edits for undo (#1072, #1074).
- Web opens v1–v7 manuscripts for migration and saves only v8. Keep the
  original file for older clients. The two older-format export actions
  have been removed because they discarded translation progress and hand-edit markers.

## 1.0.22 - 2026-12-31

- **Upgrading from 1.0.21 requires a knowledge database rebuild.** Changes
  to `curated_aliases.json` and `community_expressions.json` change the
  builder's `kb_feature_fingerprint` (#1062). Use the 1.0.22 builder to
  rebuild `knowledge.db` for game data 4.0.0. Both `SCHEMA_VERSION` and
  `KB_SCHEMA_VERSION` are unchanged. You can reuse a verified `terms.db`.
  Before switching, run all four checks in `scripts/` on the candidate pair:
  `verify_db.py`, `verify_knowledge_db.py`, `verify_exact_hits.py` and
  `verify_seed_terms.py`.
- Only game context triggers the shorthand 守岸. 排轴 remains available
  for Chinese-to-English lookup without forcing “rotation” to translate
  as 排轴. Rejected phrases no longer hide valid matches inside them,
  and nested matches cannot corroborate their enclosing phrase (#1062).
- API environment parsing and startup validation now share the same numeric
  setting definitions (#1059).
- Native Python wheel 0.4.26 adds incremental manuscript progress tracking,
  a shared target-order index, minimal edit deltas (`delta`), `review_slice`
  and `unit_stats`. The Rust kernel also consolidates text scanners (#1061).
  Its `wuwaterm-text-kernel::tm` module now handles personal translation
  memory through PyO3 `tm_dispatch` and WASM (#1063).
- The installer and contracts pin `web-v1.1.16` (`3d4b9054`). The browser
  and self-hosted SQLite service use the same Rust WASM translation memory
  rules and default to a similarity threshold of 0.35 for few-shot examples.
  Reading invalid memory rows returns HTTP 503 on self-hosted Web (#1064).

## 1.0.21 - 2026-12-31

- **Upgrade the runtime only from 1.0.20.** The schema and builder
  fingerprint are unchanged. Keep both `terms.db` and `knowledge.db`.
- High-confidence multiword official terms in the same paragraph of an
  English announcement can corroborate each other. Matching now covers
  plural phrases and retains an unambiguous `speaker` alongside a
  `favor_address` candidate (#1054).
- Pronoun lookups read only the projected columns in `kb_dossiers`.
  Prompt assembly reuses the selected references (#1052).
- The Rust kernel uses the existing `sha2` crate for `formats::sha256` (#1051).
- Bundled Web 1.1.15 keeps revision and game version together from a single
  translation memory record, prefers asynchronous `crypto.subtle.digest`
  for checksums and inserts streamed segments incrementally when the
  translation starts blank (#1053).
- Installer defaults and contract pins now use Web 1.1.15 and Telegram 0.20.10.

## 1.0.20 - 2026-12-31

- **Rebuild `knowledge.db` for strict deployments.** The builder fingerprint
  changed. `ENTITY_TYPE_POLICIES` now defines entity rules in one place,
  community terms live in JSON, and table shape checks are shared (#1041).
- Translation admits knowledge once per request and keeps `translation_plan`
  pure. Each batch looks up and assembles context once. Usage logs now
  capture prompt cache token counts across providers (#1043).
- Seven call sites now share helpers for surrogate checks, CJK matching
  and span coverage (#1045).
- With local drafts off, the bundled Web 1.1.14 workbench skips redundant
  WASM calls and full serialization during the 700 ms save-state check
  when plain bilingual edits clearly differ from the saved text. It keeps
  64-character SHA-256 digests for comparison instead of retaining full
  baseline copies (#1046, #1047).
- Installer defaults and contract pins now use Web 1.1.14 and Telegram 0.20.9.

## 1.0.19 - 2026-12-31

- **Rebuild both the terminology and knowledge databases** to pick up the
  4.0.0 data changes (`KB_CONTENT_VERSION` 12). Six more BinData tables
  supply character, skill and quest details. The offline builder now records
  who calls whom by which name, mutually exclusive Resonance Modes, individual
  combat mechanics and NPCs mentioned in `favorword`.
- `/v1/knowledge/inspect` now looks up English phrases with a `NOCASE` index.
  FTS5 failures surface to the caller instead of being cached as empty results.
  Plot quest titles (`plot_quest`) stay available for inspection only.
- Dialogue import checks test markers at state token boundaries. Filtering
  Traditional Chinese particles and unrelated `te_anchor` aliases reduces
  false matches. Excluding combat clones restores character pronoun hints.
- Translation reserves first-stage slots for exact matches. Combat context
  gates 60 bilingual attribute pairs and community expressions. Phrase and
  case-insensitive hints require local game evidence.
- Streaming now passes SSE deltas directly to draft and group processing,
  avoiding repeated copies of the accumulated text. Static instructions
  precede request data so providers can reuse the prompt prefix.
- Updated architecture and workspace guides and archived retired studies.
  Installer defaults and contract pins now use Web 1.1.13 and Telegram 0.20.8.

## 1.0.18 - 2026-12-29

- If a provider rejects a message or another field with HTTP 400 or 422,
  Core no longer resends the same text after removing an unrelated
  `thinking` option. Compatible servers can still reject optional parameters
  and receive a corrected request. No client or game data update is needed.
- Standalone bundles retain Web 1.1.12. Python installations should use
  the accompanying 0.4.25 native wheel.

## 1.0.17 - 2026-12-29

- When starting a separately installed [local Web 1.1.12](https://github.com/My-Denia/WuwaTerm/releases/tag/web-v1.1.12)
  or a later build with the same asset list format, Core falls back to
  the bundled workbench if a script or stylesheet is missing or truncated.
  The selection stays on disk. See [recovering a local installation](docs/standalone-core.md#update-the-web-workbench).
- Standalone bundles include Web 1.1.12. Existing game data and drafts
  stay usable. Hosted sites need no change. Python installations should
  use the accompanying 0.4.24 native wheel.

## 1.0.16 - 2026-12-29

- When translating a long English line in parts, a space between sentences
  could turn into indentation on the next line or an extra space at the
  end of the translation. The fix preserves deliberate indentation, line
  breaks and trailing spaces.
- The standalone bundles include [Web 1.1.10](https://github.com/My-Denia/WuwaTerm/releases/tag/web-v1.1.10).
  After changing a source passage, open the pairing list next to progress
  to review the existing translation on the affected page. Confirm it or
  translate just that passage.
- Python users should install the accompanying 0.4.23 wheel. If your
  dictionary was already updated with 1.0.15, no further data refresh is
  needed for this release.

## 1.0.15 - 2026-12-29

- Check a monster's own name and discovery notes alongside its Echo
  links. Run **Update data** to refresh existing local knowledge bases,
  including those built from version 4.0.0. Your old data stays readable.
- When reviewing a name, avoid picking up another character's details
  through a shared translation. Select the shared spelling itself to
  check both meanings. A different apostrophe can still find a candidate
  without making that spelling official. Distinct translations appear
  before repeats from multiple sources in limited results.
- Reuse verified game files across consecutive local upgrades. Where a
  retained cache covers all required files, a normal rebuild can run
  offline. Keep the previous working dictionary for rollback even when
  a restored folder has a newer timestamp.
- The standalone bundles include [Web 1.1.9](web/releases/1.1.9.md). Select
  the text to revise on both sides to preview one change. Save personal
  terms from the original spellings on bilingual cards. Python installs
  should use the accompanying 0.4.22 wheel built from this release.

## 1.0.14 - 2026-12-29

- Leave a passage pending when the provider reports a structured error,
  even if the gateway returns HTTP 200 and ends the stream normally. The
  error text stays out of the draft and the translation. A retry may
  still cost tokens if the provider already ran the request.
- Keep combat names and skills separate from the personal names, aliases
  and biographies of unrelated Resonators. Run **Update data** after
  upgrading to apply this correction to an existing local dictionary
  and knowledge base. Existing databases remain readable.
- Native Python kernel 0.4.21 lets the desktop editor restore just the
  changed side of a manuscript from its undo history. Install the wheel
  from this release with the matching Python package. Standalone Core
  bundles include it and [Web 1.1.8](web/releases/1.1.8.md).
- While checking a skill, compare the actor on its bilingual card with
  the subject of your sentence. Alternate names and bilingual excerpts
  have room alongside each other. Updated data excludes localized
  service error messages from names, nicknames and example senses.

## 1.0.13 - 2026-12-29

- Stop automatically resending a completion after a 502, a 504, a lost
  response or an interrupted model stream. A provider may have done
  billable work even before returning visible text. Connection setup
  failures, 503 and temporary 429 responses still allow bounded retries.
  Resume from the saved manuscript to keep completed passages. New
  requests may still incur provider charges.
- The bundled and default standalone workbenches use [Web 1.1.7](web/releases/1.1.7.md).
  Inspect the references sent for a passage while editing it. The public
  workbench checks source coverage and order before settling a delivery.
  A complete response can still contain a translation error.
- The native kernel remains at 0.4.20. Install the native wheel from
  this release alongside the Python package to match the source revision.

## 1.0.12 - 2026-12-29

- Stop writing a grouped response when a line loses a marker unique to
  its passage and gains one unique to a different passage. This catches
  some swaps that preserve line counts. Recovery can require more provider
  requests for the uncommitted part. Earlier committed passages stay put.
- On a supported client's continuation, an intact machine prefix can
  recover the rest of a single completed batch from the existing cache.
  A deliberate retranslation has its own cache entry for that attempt.
  Fresh requests can incur provider costs and return the same wording.
- Native kernel 0.4.20 lets editors locate a previous closing line repeated
  in a longer machine translation. It also checks both ranks in builds
  such as 0链1专 and S0R1 together and keeps zero counts after labels.
- [Web 1.1.6](web/releases/1.1.6.md) supports checking and keeping or
  retranslating the affected passage. Existing manuscripts, HTTP clients
  and game data remain compatible.

## 1.0.11 - 2026-12-29

- Interrupted and filtered translations no longer mark the open tail of
  a document as delivered. Streaming providers must send a successful
  finish reason. A bare `[DONE]`, a refusal or a tool response cannot
  finish a translation. Earlier confirmed units remain resumable.
- An identical document batch can reuse a finished result and its own
  per-unit references after a lost reply. This uses the existing bounded
  in-memory cache, including its disable switch and expiration. A restart,
  a changed request or a missing result can still lead to a provider call.
  Site quota and provider charges remain separate.
- Native kernel 0.4.19 lets editors check and preview term changes against
  the current bilingual document without reconstructing paragraph pairs.
  Existing documents and the public HTTP contract remain compatible.

## 1.0.10 - 2026-12-29

- Resuming inside a long sentence keeps the remaining delivery units at
  their original boundaries when the adjoining history matches. This
  allows the site to recognize paid units, including the last fragment
  before a paragraph break. Manual selections keep their own limits.
- [Web 1.1.4](web/releases/1.1.4.md) accounts for a fully paid continuation
  as a resend when capacity remains that day. Provider requests and costs
  are separate. Quick translation and lookup now stay with the text.
- Use the Python kernel 0.4.18 bundled with this release. Existing API
  clients, game data and manuscript files remain compatible.

## 1.0.9 - 2026-12-29

- The shared editor flags a long machine reply that repeats the source.
  It leaves the passage and any manual choices in place. A reader can
  compare it, accept it or translate that occurrence again. The check
  never sends another request on its own.
- Restoring legacy manuscripts now reads the selected protection records
  before computing their hashes. The Python text kernel is 0.4.17.
- [Web 1.1.3](web/releases/1.1.3.md) starts corrections at the selected
  occurrence and keeps both drafts if another tab edits during recovery.
  The API, data contract and workfile format are unchanged.

## 1.0.8 - 2026-12-28

- The shared editor now reports progress without copying completed
  translations. Continuing to type in a long passage keeps its original
  wording once for comparison. An editor can confirm the order it inspected
  and move to a specific name in a passage with multiple speakers.
- Review can read just trusted pairs and active delivery identifiers.
  Repeated source and target text no longer needs the full memory table
  to locate evidence. The native Python wheel is 0.4.15.
- Bundled [Web 1.1.2](web/releases/1.1.2.md) keeps retry and new translation
  requests distinct. This changes the workbench, with no change to provider
  billing, HTTP requirements, the dictionary or the manuscript format.

## 1.0.7 - 2026-12-28

- An editor can now reserve a selected source and its translation before
  sending a retranslation. The reply follows both passages through edits
  elsewhere. Editing either occurrence or confirming the translation
  withdraws the old request, including for identical sentences.
- The native editor wheel is 0.4.10. The bundled [Web 1.1.1](web/releases/1.1.1.md)
  uses the same kernel for retranslation, memory and review. Existing
  clients can keep using the HTTP service with their own editor version.
  No manuscript or dictionary migration is required.

## 1.0.6 - 2026-12-28

- The native document kernel tracks earlier review windows across edits
  and recovery. A newly pasted copy cannot inherit another occurrence’s
  completion by text similarity. The same kernel now prepares each
  request’s exact links and checks both sides before reusing a result
  after an edit. The Python wheel is now 0.4.9.
- Memory inserts and replacements share one transaction. After a batch
  edit, checks between the changed passages remain usable, including when
  the translation is in a different order. Review navigation can use a
  paired passage to locate a missing name without choosing a replacement.
- Standalone names use the official dictionary category order even when a
  dialogue label shares the name. For example, 流放者 and Exile resolve to
  each other. In dialogue the speaker retains its own name. The dictionary
  still lists the alternatives. Inspection and termbase hints use the same
  bilingual choice, including full status names over abbreviated UI tags.
  Names with different word boundaries, such as Duke and Du Ke, keep
  their distinct official translations.

## 1.0.5 - 2026-12-28

- The shared text kernel now tracks bilingual manuscript units across
  edits, manual pairing, saves and translation requests. The native wheel
  adds the `manuscript` entry point in 0.4.8. The WebAssembly package
  exposes the same operations. Install the matching wheels together.
- Confirming long passages preserves reusable review windows. The request
  limit counts translation units even when a passage spans many sentences.
- The bundled Web workbench uses the shared manuscript to resume a draft
  and review disputed passages. Knowledge evidence follows the selected
  translation and is withdrawn when the source changes.
- No HTTP API or game data migration is required.

## 1.0.4 - 2026-12-27

- Translation requests no longer expand the knowledge graph. Explicit
  knowledge lookups retain relationships. Existing databases remain usable.
- Knowledge builds sort only the standalone text keys with term anchors.
- The bundled [Web 1.0.7](web/releases/1.0.7.md) lets you compare imported
  pairs, locate both passages and use confirmed links immediately.
- API and file formats are unchanged. Install both wheels from this release
  together, including a reinstall of the matching native wheel.

## 1.0.3 - 2026-12-27

- The knowledge builder now skips generated abbreviations that collide
  with official names or point to distinct Sonata sets. Existing databases
  stay readable. Rebuild the knowledge database to apply the change.
- Responses with prompt references preserve source and call order while
  trimming explanations without repeatedly encoding the entire response.
- The bundled [Web 1.0.4](web/releases/1.0.4.md) preserves pending edits
  when resetting alignment and restores approved origins in older files.
- API and local protocols are unchanged. Install both wheels from this
  release together when upgrading from Python distributions.

## 1.0.2 - 2026-12-27

- Preparing background facts no longer collects every occurrence of every
  locked name. Admitted references still use their exact document positions.
- The bundled workbench shares Unicode positions across editing, highlighting
  and translation. Knowledge lookup labels Echo skill excerpts separately
  from bilingual names. See the [Web notes](web/releases/1.0.2.md).
- The native API, local protocol, dictionary and knowledge schemas are
  unchanged. Wheel installs should use both wheels from this release.

## 1.0.1 - 2026-12-27

- Document translation now plans edited ranges and completed segments together
  in the native kernel. When upgrading from wheels, install **both** Core 1.0.1
  and its matching native wheel 0.4.7. The loader rejects older wheels before
  a document request can fail on the missing planner.
- Echo skill descriptions remain searchable, but no longer occupy name slots
  in translation prompts when a player uses a nickname.
- A model rendering copied from a supplied glossary preference no longer
  repeats the same pair as independent evidence for the next segment.
- Concurrent requests for the same cacheable translation can reuse the result
  within one process. Long streams also do less repeated text scanning.
- The bundled workbench tracks repeated text by write position and retains
  unfinished translations across tab reloads. See the
  [Web notes](web/releases/1.0.1.md) for public-site resend limits.

## 1.0.0 - 2026-12-26

WuwaTerm Core `1.0.0` is the first stable release of the shared terminology and
translation server. Self-hosters and standalone users get a locally built
official Wuthering Waves bilingual dictionary and companion knowledge base,
full long-document translation with resumable continuation, one shared engine
serving the Web workbench, Windows client, and standalone Telegram bot, and
support for plugging in your own OpenAI-compatible model (dictionary lookup and
terminology review work without a model). Model-generated translations still
require human review before publication. From `1.0` onward, Core enters
maintenance mode: tracking game versions and fixing issues encountered in real
use.

### Changed

- Text that lists many official names close together, usually short text, now
  gives the model more of those names, with their type labels and pronouns. A
  second length limit used to cut some of them.
- **Self-hosted custom OpenAI-compatible models:**
  - When a configured OpenAI-compatible endpoint rejects an optional request
    parameter (`thinking`, `reasoning_effort`, `temperature`, or `max_tokens`)
    with HTTP `400`/`422`, Core drops the rejected parameter (or switches
    `max_tokens` to `max_completion_tokens` when requested) and retries once
    per rejected parameter;
    named parameter rejections are remembered per
    `(endpoint, model, parameter, value)` in-process so subsequent requests work
    without changing code. Generic `400`/`422` errors without a parameter name
    drop `thinking` for that request only and are not remembered.
  - Translation and semantic-review `llm_unavailable` errors now carry an
    optional safe `detail` code (`auth_failed`, `insufficient_balance`,
    `model_not_found`, `invalid_parameters`, `timeout`, `truncated_output`,
    `upstream_error`, `invalid_response`, `connection_failed`,
    `not_configured`) without exposing secrets, full upstream URLs, or raw
    upstream error bodies. The local workbench bundled with this Core, and
    self-hosted Web from `1.0.0` onward, show the corresponding cause and what
    to check; the public site strips `detail` and keeps its generic message.
  - Updated the self-hosting setup wizard (`deploy/setup.sh`), `.env` templates,
    and documentation (`docs/self-hosting.md`, `docs/privacy-and-llm.md`) with
    timeout settings and guidance for custom and slower reasoning models.
- **Installer default (`Web web-v1.0.0`):** `./deploy/setup.sh --with-web`
  installs Web `web-v1.0.0` by default on new Web installs (existing Web
  installs still pass `WUWATERM_WEB_VERSION=web-v1.0.0` to upgrade, because
  without it setup reuses the installed Web package).
- **Bundled local Web workbench:** standalone `wuwaterm-core` archives bundle
  **Web 1.0.0** (see
  [Web 1.0.0 release notes](https://github.com/My-Denia/WuwaTerm/blob/main/web/releases/1.0.0.md)):
  a translation that visibly stands with another paragraph is no longer saved to
  memory or replaced, edited manuscripts warn when matching paragraph counts
  apply only since the last edit, opening very long manuscripts no longer
  freezes the page for about a second (already in the Core 0.43.0 archives), and
  local and self-hosted workbenches show actionable model failure guidance for
  both translation and AI review runs while the public site keeps its generic
  message.

### Game data upgrades

- `python scripts/bump_game_data.py` moves the pinned game data with one
  command: it rebuilds and verifies both databases, re-measures the
  name-boundary table and writes the pin files only when everything passes.
- The `Upstream data watch` workflow opens a `game-data` issue when upstream
  moves past the pin.
- [Data Refresh](https://github.com/My-Denia/WuwaTerm/blob/main/docs/data-refresh.md#move-the-pinned-game-data)
  is the one-page procedure.
- `name_boundary.json` is re-measured, and the measurement now keeps curated
  two-character shorthand beside names: a character name after 朔雷, or before
  玄枢 or 雷套, is matched, and 深塔 keeps doing the same. `MATCHER_REVISION`
  moves with it, so saved review results are reviewed again and cached
  translations are made anew. No database rebuild is needed.

### Removed settings

- `WUWATERM_SEMANTIC_REVIEW_ATTRIBUTION_HINTS` and
  `WUWATERM_SEMANTIC_REVIEW_TARGETED_TRIGGERS` have no effect and can be deleted
  from `.env`. Both were off by default and never measured. Semantic review
  sends the same requests as with both off, and `targeted-review-v1` answers as
  before.

### Upgrade

- Upgrading from `0.42.0` or `0.43.0` requires no database rebuild
  (`TERMS_BUILDER_VERSION = 3`, `KB_BUILDER_VERSION = 6`,
  `KB_CONTENT_VERSION = 2`, and pinned `4.0.0` game data are unchanged).
  Upgrading from `0.41.0` or earlier still requires rebuilding both `terms.db`
  and `knowledge.db` (see the
  [0.42.0 upgrade notes](https://github.com/My-Denia/WuwaTerm/releases/tag/v0.42.0)).
- When upgrading from `0.42.0` or earlier, also read the
  [0.43.0 notes](https://github.com/My-Denia/WuwaTerm/releases/tag/v0.43.0): the
  streaming translation endpoint is gone, `POST /v1/translations` accepts at
  most 2,000 characters, and some older clients are affected.
- Because the matching rules changed, saved term checks are out of date.
  **Web:** a short text with saved choices asks you to confirm them again after
  its next check; a long manuscript keeps its saved results until you check it
  again, which uses the daily check allowance. **Windows:** saved segments show
  「已保存，待确认」; click 「检查译文」. **Telegram:** nothing to do.
- Existing self-hosted Web installs: check out the `v1.0.0` tag first, then run
  `WUWATERM_WEB_VERSION=web-v1.0.0 ./deploy/setup.sh --with-web` there with the
  origin and prefix the installation already uses; the same run brings up Core
  `1.0.0` before it restarts Web. Without that variable, setup keeps the
  installed Web package. Going back to Web `0.26.0` or earlier needs two
  database columns dropped first; see the
  [Web 1.0.0 release notes](https://github.com/My-Denia/WuwaTerm/blob/main/web/releases/1.0.0.md).
- Published GHCR images (`ghcr.io/my-denia/wuwaterm` and
  `ghcr.io/my-denia/wuwaterm-builder`) carry `v1.0.0`, `1.0`, and `sha-<7>` tags
  (no floating `1` major tag).
- Rollback to `0.43.0`: check out `v0.43.0` first, then run `./deploy/setup.sh`;
  keep both databases (the previous image or tag works with the existing
  `terms.db` and `knowledge.db`).

## 0.43.0 - 2026-12-26

### Contract changes

- Long text now has one implementation, `POST /v1/documents/translations`. The
  earlier path is removed. Current releases (Web `0.26.0` / `0.27.0`, Windows
  `0.28.0` / `0.29.0`, and Telegram `0.19.1` / `0.20.0` / `0.20.1` / `0.20.2`)
  do not use it and need no change.
  - `POST /v1/translations/stream` is gone and answers HTTP `404`.
  - `POST /v1/translations` accepts at most 2,000 characters. `allow_long_text`
    and `include_drafts` are no longer part of the request; a client that still
    sends them has them ignored, and longer text gets HTTP `422 input_too_long`.
  - `GET /v1/capabilities` no longer lists `translation-stream-v1` or
    `long-text-translation-v1`, and the opt-in `limits` of `GET /v1/meta` no
    longer carry `long_text_max_chars`.
  - `WUWATERM_API_LONG_TEXT_INPUT_LIMIT` and
    `WUWATERM_TRANSLATION_SEGMENT_LIMIT` have no effect and can be deleted from
    `.env`.
  - The aliases `protected_text` and `dictionary_fallback` are removed from the
    request, and `visible_segments` from the response. Send `protected` and
    `fallback: "dictionary"`, and read `translated_segments`. Requests that
    still carry the aliases have them ignored.
  - In the Python package, `translate_request_async` loses `input_limit`,
    `on_segment`, `should_cancel`, `on_draft` and `dictionary_preparation`;
    `DocumentRequest` loses `preset`, `segment_limit`, `stream_first_window` and
    `context`; `TranslationContext` loses `register`; `DocLedger` and the
    `TranslationStream*` models are removed.

### Changes

- **Long-manuscript consistency kernel (`wuwaterm-text-kernel` wheel `0.4.6`):**
  raised the shared text kernel's consistency check and document-anchor segment
  limits from `512` to `32,768` (`details` `4,096` → `65,536`, `raw_hits`
  `65,536` → `4,194,304`) so long dialogue manuscripts no longer truncate at
  512 segments, while keeping outputs within 512 segments byte-for-byte
  identical, except inputs that previously hit the detail or raw-hit limit and
  now complete. The Python native kernel wheel advances from `0.4.5` to `0.4.6`
  for the updated binary; the shared kernel and WebAssembly version stays
  `0.4.0`.
- **Knowledge lookup prefilter:** `knowledge.db` readers now build an in-memory
  Latin word-start and CJK trigram prefilter once at open time to skip
  impossible Tier-0 SQLite FTS5 name probes without changing prompts or
  retrieval results (verified across ~1.35M probes with zero false skips and 12
  long-document cases). Measured on a local warm CPU process against a
  12,223-row knowledge database, pre-request preparation time for two
  English-to-Chinese long documents moved from `186 ms` to `89 ms` and
  `255 ms` to `147 ms` (~2.83 MB extra resident memory, ~46–52 ms reader open
  time); production latency will be measured and recorded after deployment.
- **Installer defaults (`Telegram v0.20.2`, `Windows v0.29.0`, `Web web-v0.27.0`):**
  the `v0.42.0` tag and `wuwaterm-selfhost-0.42.0.tar.gz` still defaulted to
  Telegram `v0.19.1` and Windows `v0.28.0`; Core `0.43.0` (`v0.43.0` tag and
  `wuwaterm-selfhost-0.43.0.tar.gz`) is the first release where self-hosted
  `./deploy/setup.sh` picks up Telegram `v0.20.2` and Windows `v0.29.0` by
  default, and Web `web-v0.27.0` on a new Web install. `./deploy/setup.sh
  --with-telegram` also no longer mounts `data/` into the bot container: if
  legacy bot state files (`chat_settings.json`, `channel_replies.json`, or
  `channel_queue.json`) remain in `data/` without copies in
  `state-telegram/state/`, the installer stops before building anything and
  names those files so operators can copy them (`0600`) or move them aside.
- **Bundled local Web workbench:** standalone `wuwaterm-core` archives bundle
  **Web 0.27.0** (see [Web 0.27.0 release notes](web/releases/0.27.0.md)):
  single line breaks inside blank-line-separated paragraphs stay in one
  paragraph, opt-in browser-local draft saving protects work in progress,
  manual edits stay protected across splits, joins, and reopens with no
  512-paragraph save cap, confirming a paragraph protects only that paragraph
  and re-translating over confirmed, edited, written, pasted, or memory-filled
  paragraphs prompts first (aborting single-segment retranslation if the
  manuscript changed while the dialog was open), switching translation direction
  keeps untranslated paragraphs added before the switch queued for translation,
  manuscripts with over 512 review segments can now be saved (keeping up to 512
  segment records and preserving overflow choices in choice history), and
  long-manuscript consistency checks adopt the 32,768-segment kernel with faster
  batch scans and clear truncation guidance. The workbench is built from `web/`
  at this tag: it reports Web `0.27.0` and also includes a later fix, so opening
  a very long manuscript no longer freezes the page in one long stretch. The
  `web-v0.27.0` packages do not include that fix.

### Removed

- Legacy in-process Telegram bot helpers and unused Python exports
  (`markup_translator`, `strip_telegram_wrapper_noise`, `safe_text_len`,
  `safe_error_type`, the `html_integrity` failure reason, and unreferenced
  `wuwaterm.application` exports). Telegram `0.20.0` and later connect to Core
  solely over `/v1` HTTP without embedding the Core wheel or reading local
  databases.
- The sealed delivery-bundle tools: `scripts/build-delivery.sh`,
  `scripts/component_artifact.py`, `scripts/_oci_archive.py`,
  `scripts/_docker_socket.py` and `scripts/install_probe.py`. Deployments use
  the published runtime image or a local source build, and neither read what
  these tools produced. The updater no longer inspects
  `.deployments/artifacts/attempts/`, and the runtime image no longer carries
  `/usr/local/share/wuwaterm/install-probe.json`. WuwaTerm-Telegram releases up
  to `0.19.1` build from their own pinned Core commit and are unaffected.

### Fixed

- Continuing a long translation after reopening or editing the manuscript keeps
  the segments of the first run. With 1,801 to 2,000 characters left, Core used
  to join them into one new segment, and a site quota counted text it had
  already counted. Some text can still be cut differently and counted again, for
  example a text of more than 2,000 characters edited down to 2,000 or fewer, or
  text next to a sentence longer than 1,800 characters that is cut mid-sentence.

### Upgrade

- **No database rebuild needed when upgrading from Core `0.42.0`:**
  `TERMS_BUILDER_VERSION` (`3`), `KB_BUILDER_VERSION` (`6`),
  `KB_CONTENT_VERSION` (`2`), and the pinned game data commit (`4.0.0`) are all
  unchanged. Self-hosted instances on `0.42.0` can take a runtime-only upgrade
  (`deploy/vps-update.sh --runtime-only`, or update the runtime image); back up
  configuration before upgrading so rollback returns cleanly to `0.42.0`.
  Upgrading from `0.41.0` or earlier still requires the `0.42.0` full rebuild of
  `terms.db` and `knowledge.db`.
- **Existing self-hosted Web installs:** move the installation's source to
  `v0.43.0` first (for example `git checkout v0.43.0`), then run
  `WUWATERM_WEB_VERSION=web-v0.27.0 ./deploy/setup.sh --with-web` there with the
  origin and prefix the installation already uses; the same run brings up Core
  `0.43.0` before it restarts Web. Do not run it from an older checkout: setup
  starts the Core image that matches the checkout, which would put Core back on
  that version. Without that variable, setup keeps the installed Web package.
  Going back to Web `0.26.0` or earlier needs two database columns dropped
  first; see the [Web 0.27.0 release notes](web/releases/0.27.0.md).
- **Legacy Telegram bot state in `data/`:** if you previously ran the retired
  inline bot without `WUWATERM_STATE_DIR`, move or copy (`0600`)
  `chat_settings.json`, `channel_replies.json`, and `channel_queue.json` from
  `data/` into `state-telegram/state/` before rerunning
  `./deploy/setup.sh --with-telegram`.
- **Update older clients before or together with Core:**
  - **Windows `0.26.0` and earlier:** quick translation of more than 2,000
    characters fails with a message that the text is longer than the service
    allows. `0.24.0` to `0.26.0` could translate such text until now; earlier
    versions already had this limit. Manuscripts still translate, but `0.24.0`
    to `0.26.0` lose the live preview. This also applies when the app installs
    this Core for local use. `0.27.0` and later are unaffected.
  - **Web `0.19.0` to `0.22.0`:** translation falls back from the stream to
    `POST /v1/translations`, without the live preview. For up to five minutes
    after the Core upgrade, these versions still try the stream first. `0.19.0`
    to `0.21.0` then fall back on their own, but the text counts twice against
    the site quota. `0.22.0` shows an error instead, and each attempt counts
    against the quota. Other versions are unaffected.
  - **Telegram `0.17.0` and earlier:** posts still translate, but as plain text
    without their formatting. With no model configured they report that
    translation is unavailable instead of returning a dictionary substitution.
    `0.18.0` and later are unaffected.

## 0.42.0 - 2026-12-25

- More official game terms reach translations cleanly in both directions, and
  broken phrase pairs are gone: `集谐` / `Tune Strain`, `偏谐值` /
  `Off-Tune Level`, `失谐` / `Mistune`, `变奏` / `Intro`, `爆裂模式` /
  `Annihilation Mode`, `数据坞` / `Data Bank`, `厄里斯` / `Eris`, and names of
  characters, places, and quests not listed in the dictionary. English names
  keep their official capitals, while broken pairs such as `Intro` / `放变奏技`
  and `Crit DMG` / `暴击伤害提升` are gone. Official phrases in `knowledge.db`
  now come only from names marked by the official game text itself instead of
  pieces cut out of sentences (73 broken rows out of 100 sampled in the old
  table, 0 out of 100 in the new table). On 18,163 official lines new in game
  version 4.0, a 3.8 database supplies a correct name missed by other sources
  in 669 lines, up from 431. In guides mentioning many terms, out-of-context
  terms no longer push fitting ones out of the prompt, and guides titled in
  Traditional Chinese (`鳴潮攻略`) now keep official terms in later paragraphs,
  as `鸣潮攻略` already did. Needs a rebuilt `knowledge.db`; see Upgrade.
- Chinese-to-English translations no longer over-capitalize ordinary words such
  as `士兵`, `众人`, or `雕像` mid-sentence (for example, writing "a Soldier"
  instead of "a soldier"). When official English game sentences write a word in
  lower case, prompts offer it in lower case (85 terms change on game data
  4.0); proper names and terms that official text capitalizes, uses both ways,
  or rarely quotes keep their dictionary spelling. Needs a rebuilt `terms.db`;
  see Upgrade.
- Post-translation retry now runs only to restore missing content instead of
  rewriting already-valid translations. It covers broken paired tags in both
  directions, and missing paragraphs or lost placeholders such as `%s` in
  English to Chinese:
  - English gender switches such as `{Male=his;Female=her}` are no longer
    written back into Chinese translations, and a changed switch or an extra
    placeholder no longer triggers a second model call.
  - A retry that restores missing paragraphs is delivered instead of being
    rejected by official-name checks. Term-driven repair and moved-tag checks
    were retired after replay showed they did not fix recorded translations.
  - Every retry now uses one request path that repeats the first request's
    official names, personal terms, and context so restored paragraphs or tags
    do not lose them.
  - A formatted-text answer that returns markup with no words now fails as an
    error instead of being delivered and cached as finished. A translation that
    is still short of paragraphs is delivered but not cached, so translating it
    again asks the model again.
- Checking a translation no longer flags the correct lowercase form of those
  ordinary words. Because the matching rules advanced to
  `wuwaterm-cjk-matcher-v20`, saved term checks are out of date and will be
  checked again:
  - **Web:** a short text with saved choices shows "The dictionary changed;
    confirm your choices again." after its next check. A long manuscript keeps
    its saved results until you check it again, then re-checks each segment (on
    the public site and self-hosted Web this uses the daily check allowance).
  - **Windows:** saved segments show 「已保存，待确认」. Clicking 「检查译文」
    re-checks them one by one and keeps completion marks.
  - **Telegram:** `/review` uses the new rules on the next request; nothing
    needs to be confirmed again.
- **Bundled local Web workbench:** standalone `wuwaterm-core` archives bundle
  **Web 0.26.0** (see [Web 0.26.0 release notes](web/releases/0.26.0.md)):
  editing source paragraphs after pasting a matching translation no longer
  shifts or skips later paragraphs, missing-paragraph manuscripts ask which
  paragraphs are missing instead of guessing, newly translated segments beside
  hand-aligned paragraphs pair cleanly during checks, and pausing as the
  connection drops keeps the run paused so continuing resumes cleanly.
- **Operators and Python callers:** per-request logs no longer write
  `paragraph_repair=` or `post_verify_retained=`, and metrics snapshots no
  longer include `strategy.paragraph_repair` or
  `strategy.post_verify_repair.retained` (the remaining `post_verify_repair`
  fields cover both cases). `SentenceTranslator` no longer accepts
  `en_zh_soft_reference_categories`, neither it nor `build_translator` accepts
  `en_zh_protocol`, and the unused `wuwaterm.evidence` module is removed.

### Upgrade

Web 0.25.0 and 0.26.0, Windows 0.28.0 (remote mode and in-app Core 0.42.0
install), and Telegram 0.19.1 all work with Core 0.42.0 without upgrading
clients first.

**Rebuild both `terms.db` (`TERMS_BUILDER_VERSION = 3`) and `knowledge.db`
(`KB_CONTENT_VERSION = 2`, `KB_BUILDER_VERSION = 6`) once.** Game data stays at
4.0.0. Existing 0.41.0 databases stay readable until rebuilt, so local installs
can keep looking up terms during the update.

- **Installed with `setup.sh`:** back up both databases first:

  ```bash
  mkdir -p backup && cp -p data/terms.db data/knowledge.db backup/
  ```

  If the knowledge database is disabled or stored elsewhere, adjust the second
  path.

  Then check out `v0.42.0` and run `./deploy/setup.sh` with the options you
  used before. The script checks both `data/terms.db` and `data/knowledge.db`
  against `v0.42.0`, rebuilds outdated databases into temporary candidate files
  while the running service keeps serving lookups, verifies each candidate, and
  replaces the live files atomically before restarting `wuwaterm-api` (a few
  seconds of downtime). If rebuilding `terms.db` fails, both previous databases
  stay in place. If `knowledge.db` fails afterwards, the new `terms.db` is
  already in place and the old `knowledge.db` is kept; the running service keeps
  working, and running the script again rebuilds only `knowledge.db`. An
  existing 4.0.0 checkout in `data/wutheringdata` is reused with minimal
  download; if missing, `refresh-data` fetches roughly 1 GB of official game
  data.

- **Managed server:** run `sh deploy/vps-update.sh`. It backs up both databases
  and restores them if the update fails. `deploy/vps-update.sh --runtime-only`
  refuses the old `knowledge.db`. The full update builds images on the server;
  on a low-memory host, build both databases on another machine with
  `ghcr.io/my-denia/wuwaterm-builder:v0.42.0` and copy them over.
- **Bundled Web workbench:** after updating Core, click **Update data**
  (**更新数据**) when the status line says the official dictionary has
  supplemental data.
- **Windows 0.28.0:** open **设置 → 本地词库与 Core**, click **检查更新**, then
  **安装所选版本** to install Core 0.42.0, and restart. After restarting, click
  **更新本地词库** on the top banner（「官方词库有补充内容。更新期间仍可查词。」）.
  On Windows 0.27.0, there is no banner; click **更新本地词库** manually in
  **设置 → 本地词库与 Core** after restarting.

**Going back to 0.41.0:** check out `v0.41.0` first; the `v0.42.0` `setup.sh`
cannot run 0.41.0 images. Restore the 0.41.0 runtime image together with both
pre-upgrade database backups (`terms.db` and `knowledge.db`). Web 0.25.0 and
0.26.0 can stay untouched (no Web/Core rollback order is needed between 0.42.0
and 0.41.0; still do not roll Web back to 0.24.0 while Core is 0.41.0 or
newer). Saved term checks will be checked again. On Windows, click **恢复内置**
and restart; the rebuilt databases keep working with the built-in Core. Windows
0.28.0 shows the supplemental-data banner again, which you can ignore. Updating
there rebuilds the older content, so update once more after returning to 0.42.0.

## 0.41.0 - 2026-12-25

- Long-document previews (`POST /v1/documents/translations` with
  `include_drafts: true`) no longer pause at internal group boundaries. A draft
  may now run past the current segment, so never save it; verified `segment`
  events and single-unit requests are unchanged. Web 0.25.0 still shows only
  the segment being charged.
- Translation prompts no longer attach official descriptions or `senses:` hints
  to knowledge candidates. In 12 test articles, all five attached descriptions
  explained a game meaning where the text used the ordinary word. Names, type
  tags and pronoun hints are unchanged. `/v1/knowledge/query` still returns
  descriptions and `/v1/knowledge/inspect` still returns senses.
- The knowledge base no longer treats the game's internal editor labels as
  official names. For example, `同行` ("travelling together") had been offered
  as `Same Row`. This needs a rebuilt `knowledge.db`; see Upgrade.
- Local installs (Windows and the Web workbench bundled with Core) now download
  every table the knowledge base needs. Earlier local builds lacked character
  pronouns, voice-actor filtering and many Traditional Chinese names. The update
  downloads about 2.2 MB more. Server builds already had these tables.
  `GET /v1/local/data/status` has a new `data_current` field, which is `false`
  when the local data needs this update.
- Preparing long documents is faster: 7.01 s down to 2.61 s in total for 12 long
  documents on one machine, with unchanged prompts.
- Traditional Chinese text now finds official phrases stored in Simplified
  Chinese (`電鋸型態` -> `chainsaw mode`, `飛訊` -> `飞讯`). Ordinary words such
  as `專家` and `天氣` no longer suggest one-character names (`專家` had been
  offered as `家 = Home`). Translation checks follow the same rules.
- Because the matching rules changed (`wuwaterm-cjk-matcher-v19`), saved term
  checks are out of date:
  - **Web:** a short text with saved choices shows "The dictionary changed;
    confirm your choices again." after its next check. A long manuscript keeps
    its saved results until you check it again, then re-checks each segment. On
    the public site and self-hosted Web this uses the daily check allowance.
  - **Windows:** saved segments show 「已保存，待确认」. Clicking 「检查译文」
    re-checks them one by one and keeps completion marks.
  - **Telegram:** `/review` uses the new rules from the next request. Nothing
    needs to be confirmed again.
- A retry that restores a missing paragraph is no longer rejected because the
  text also contains a word that matches an official term by chance.
- Bundled Web workbench: fewer false pairing warnings after translating a whole
  document.

### Upgrade

1. **If you self-host Web 0.24.0, update it to 0.25.0 before Core.** With Core
   updated first, Web 0.24.0 can show preview text from segments that have not
   been charged yet. Run this from your current checkout, before checking out
   `v0.41.0`:

   ```bash
   WUWATERM_WEB_VERSION=web-v0.25.0 ./deploy/setup.sh --with-web
   ```

   The origin and path prefix you already use are kept.
2. **Update Core and rebuild the knowledge base once.** The 0.40.0 database
   keeps working until then. Game data stays at 4.0.0.
   - **Installed with `setup.sh`:** back up both databases first, because the
     script replaces `knowledge.db` without keeping a copy. Then check out
     `v0.41.0` and run `./deploy/setup.sh` with the options you used before.

     ```bash
     mkdir -p backup && cp -p data/terms.db data/knowledge.db backup/
     ```

   - **Managed server:** run `sh deploy/vps-update.sh`. It backs up both
     databases and restores them if the update fails. `--runtime-only` refuses
     the old database. The full update builds images on the server; on a
     low-memory host, build both databases on another machine with
     `ghcr.io/my-denia/wuwaterm-builder:v0.41.0` and copy them over.
   - **Bundled Web workbench:** after updating Core, click **Update data**
     (**更新数据**) when the status line says the dictionary has supplemental
     data.
   - **Windows 0.27.0:** open **设置 → 本地词库与 Core**, click **检查更新**, then
     **安装所选版本** to install Core 0.41.0, and restart. Then click
     **更新本地词库** once. Windows does not prompt for this.

**Going back to 0.40.0:** restore the 0.40.0 image together with both database
backups. Web 0.25.0 can stay. Do not go back to Web 0.24.0 while Core is still
0.41.0. Saved term checks will need checking again.

## 0.40.0 - 2026-12-25

- `POST /v1/documents/translations` (`document` preset) now translates
  contiguous newline-separated natural-paragraph groups in a single streaming
  pass of up to 11,000 source characters per batch in both `zh->en` and
  `en->zh`, validating and delivering each ~1,800-character group incrementally
  instead of issuing one sequential model call per segment. Per-group
  preparation, prompt references, and post-processing/repair stay isolated to
  each unit; structural and placeholder integrity checks detect line-alignment
  drift early and fall back to single-unit translation from the first
  uncommitted group without losing already-delivered segments. Request
  preparation runs off the event loop with shielded cancellation cleanup,
  upstream streaming runs decoupled from client read speed, and at least one
  LLM concurrency slot is reserved for short requests and per-group repairs.
  Measured locally: ~11,000-character batch preparation median 373.4 ms
  (`zh->en`) and 1,112.9 ms (`en->zh`), event-loop max stall during ~10k-char
  `en->zh` preparation reduced from 965.0 ms to 16.8 ms, and short-request
  wait behind two concurrent 5-second long streams (`llm_max_concurrency=2`)
  reduced from 4.974 s to 0.001 s. Public HTTP/SSE wire contracts,
  `segmentation-v1`, databases, protected-structure single-unit behavior, and
  `max_units: 1` single-unit execution are unchanged.
- Reduced misleading references and low-value prompt noise:
  - Dictionary references whose only recorded categories are `speaker` or
    `skill`, and `en->zh` references where every occurrence in the source is
    all-lowercase English against a capitalized official entry, are demoted to
    the shared untrusted `Extra game terms (reference only):` section with
    `optional` obligation (never deleted, never counted as missing terms, never
    triggering repair, and never consuming the KB 8-candidate / 400-scalar /
    200-or-800-character budget). Multi-word lowercase English entity soft
    candidates follow the same casing check and require game context.
  - Retired auto-derived strict-fragment KB aliases (former `part of:` lines),
    heuristic `active_entities` extraction and prompt output, non-pronoun
    character dossier fields (keeping only grammatical gender/pronoun),
    automatic `Text register: dialogue` detection (explicit
    `register="dialogue"` remains supported), and an unvalidated
    negation/analogy sentence from the system prompt. Narrowed the `en->zh`
    abbreviation retention instruction to technical abbreviations only.
  - Measured offline across 12 long articles (56 segments) and 44
    out-of-sample texts on the 4.0 dictionary: 0 dictionary references lost
    while average system prompt length fell 9.1%–11.0%; in blind dual-reviewer
    live translation evaluation across 6 articles (3 runs each), weighted error
    rounds dropped 22.4%–23.8% with 0 critical errors.
- Official phrase candidates from `kb_phrases` (`dice >= 0.60`) now skip spans
  already covered by dictionary terms or canonical exact entities and rank
  ahead of entity soft candidates by `dice` then `support`, instead of
  truncating at four longest phrases and sorting behind all entities at
  `score = -1.0`. `query_phrases` indexes and deduplicates case-insensitively
  while preserving table casing and matching hyphenated English parts;
  multi-word phrase spans stay on one line while allowing inline punctuation
  (such as `Crit. DMG`), and non-homograph compound phrases relax across
  paragraphs only when the segment explicitly names the game. Compact KB prompt
  rendering now uses direct character ceilings (200 characters for sources
  `<= 120` characters, 800 characters otherwise) filled in priority order
  (anchored dossiers, KB base lines, type tags, then hints/glosses) without the
  15% token-ratio heuristic or internal `[official_phrase]` tag.
- Dictionary builds now ingest three additional official WutheringData BinData
  tables: `BinData/map/mapperiodicactivity.json` (permanent endgame modes:
  Tower of Adversity, Whimpering Wastes, Fantasies of the Thousand Gateways,
  and Endstate Matrix), `BinData/adventure_detect/secondaryguidedata.json`,
  and `BinData/function/functioncondition.json` (the latter two as
  reference-only with ordinary CJK filtering, retired/disabled row and exact
  placeholder filtering such as `Obsolete`/`Deprecated`/`TBA`/`TBD`/`TODO`, and
  game-context gating for single-word English labels including plural forms so
  non-game text stays unaffected). On the pinned 4.0.0 data, the dictionary
  grows by +62 rows (`13,926` to `13,988`; +57 distinct
  `(source_file, zh, en, category)` entries) while preserving multi-sense
  entries such as `Tower of Adversity` (`core_term` and `location`) and
  `Sonoro Sphere`. `TERMS_BUILDER_VERSION` increased from `"1"` to `"2"`.
- Stopped English singular/plural inflection (`+s`/`+es`) on personal-name
  categories (`speaker`, `resonator`), while preserving inflection on countable
  categories (`core_term`, `item`, `echo`, etc.) and exact possessives
  (`Eri's`). On the 4.0 dictionary this removes 227 single-word proper-name
  plural collisions (such as `Eri -> Eris` and `Axi -> Axis`) and 104 confirmed
  personal-name false positives across the 289,763-line official EN TextMap
  while retaining 89.5% (`13,475 / 15,057`) of countable plural hits.
  The matcher label is now `wuwaterm-cjk-matcher-v18` (`MATCHER_REVISION =
  05217de33354f67c3043bb02e61ac7aefec384cc4fe33592ce66360b0d03d25b`), so stored
  `review-v2` resolution contexts and saved manuscript review results are
  checked again.
- Document-translation engine fixes:
  - For English output (`zh->en`), inline continuation units produced when a
    single paragraph exceeds 1,800 scalars without intervening whitespace now
    carry a single leading ASCII space on `draft`, `segment.text`, and
    protected `parts[0].text` when the preceding unit does not end with
    whitespace and the continuation begins with a letter, digit, opening quote,
    or opening bracket (skipping cuts where both adjacent source characters are
    ASCII or the continuation source starts with closing punctuation or a
    straight quote), keeping stop-and-resume byte-identical without doubling
    spaces. The `legacy_long` path receives the same spacing.
  - Multiple earlier `choices` for the same surface now pick the occurrence
    nearest before the current unit regardless of request order.
  - Contiguous runs of already-translated (`done`) segments between pending
    units now replay in a single offloaded batch instead of blocking the event
    loop per segment (reducing replay event-loop stall on 1,900–5,000-paragraph
    documents from 112.8–565.7 ms to 1.2–6.3 ms).
- Removed retired, unreferenced offline evaluation, historical replay, and
  idempotent-build verification tooling (`-10,932` net lines across scripts,
  tests, and workflows; no production runtime changes).

### Contract changes

- Removed the retired `hybrid-rag-v1` capability token from
  `GET /v1/capabilities` and removed `"hybrid"` from the `mode` and
  `retrieval_mode` enums across Core, HTTP API schemas, and
  `docs/api/openapi.json`.
  - Callers sending `retrieval_mode: "hybrid"` to
    `POST /v1/documents/translations` now receive HTTP `422 invalid_request`
    before streaming starts instead of an HTTP `200` stream ending in an
    `error` event.
  - Callers sending `mode: "hybrid"` to `POST /v1/knowledge/query`, or
    `context.retrieval_mode: "hybrid"` to `POST /v1/translations` or
    `POST /v1/translations/stream`, still receive HTTP `400 invalid_request`
    (now with the standard schema validation message).
  - Callers asserting `"hybrid-rag-v1"` in `GET /v1/capabilities` or validating
    against the previous OpenAPI enum must drop it.
  - Official clients Web `0.23.0`, Windows `0.26.0`, and Telegram `0.19.1` do
    not send `"hybrid"` or read `"hybrid-rag-v1"` and are unaffected.

### Upgrade

- From 0.39.0, run a **full update** to rebuild both `terms.db`
  (`TERMS_BUILDER_VERSION = "2"`) and companion `knowledge.db` alongside the
  runtime image. A runtime-only update (`--runtime-only` /
  `scripts/runtime_update.py`) does not rebuild `terms.db` or reject
  `terms_builder_version = "1"`.
- Existing HTTP source caches lack the three newly required BinData files
  (`BinData/map/mapperiodicactivity.json`,
  `BinData/adventure_detect/secondaryguidedata.json`,
  `BinData/function/functioncondition.json`) and must re-download from the
  pinned WutheringData 4.0.0 source (`fb2fb23e26d5b6ccbae1c5a871e5262ce4704344`)
  before rebuilding.
- The data pin stays at WutheringData 4.0.0 (`GameVer 4.0.0 | ResVer 4.0.8 |
  Changelist 9981458`). `terms.db` schema stays 3, `KB_BUILDER_VERSION` stays
  6, and the text kernels are unchanged: PyO3 0.4.5, Rust and WebAssembly
  crates 0.4.0.
- To roll back to 0.39.0, restore both the 0.39.0 runtime image and the
  pre-upgrade `terms.db` and `knowledge.db` backups together (0.39.0 does not
  classify `secondaryguidedata.json` or `functioncondition.json` as
  reference-only or game-context-gated, so running 0.39.0 against a 0.40.0
  `terms.db` leaks single-word English labels such as `Gallery`, `Utilities`,
  `Guidebook`, and `Crafting` into non-game `en->zh` prompts and changes
  locking for all three newly added tables). Saved `review-v2` results are
  checked again because `MATCHER_REVISION` moves back to v17.

## 0.39.0 - 2026-12-24

- Core has a new endpoint for translating a whole document,
  `POST /v1/documents/translations`, listed as `document-translation-v1` in
  `GET /v1/capabilities`. It streams the translation segment by segment, can
  resume a run that stopped part way and can carry protected formatting. Web,
  Windows and Telegram are meant to share it later. No client uses it in this
  release, and the existing endpoints and request fields are all still there.
  See [the guide](docs/api/document-translation-v1.md).
- On the new endpoint, names you corrected earlier in the manuscript are
  passed on to later segments when the client marks the edited paragraph as
  `human`. Core recognizes a name in a few fixed forms: a speaker label, a
  title in `《》`, a quoted English name of at least two capitalized words, a
  bilingual name such as `锁暝（Suoming）` alone on its line, an English name
  followed by Chinese in brackets, a short title line, or a match for a prompt
  reference the client returned. A one-word name in ordinary quotes and other
  words changed in running text are not picked up, and apart from reference
  matches the edited paragraph needs as many lines as the original. If the
  same name was changed twice, the change nearest before the current segment
  counts. It guides the model and is not a hard lock.
- Retrying a long translation on the older `/v1/translations` endpoints after
  it failed part way now reuses the segments that were already translated. It
  has to be the same request, within the cache lifetime (30 minutes by
  default). Text containing `<` is still translated again from the start.
- Because finished segments are now cached one by one, repeating a long
  streamed request replays its `segment` events from the cache. Before, a
  fully cached repeat sent no `segment` events.
- Core now runs a single long-translation loop for the old and new endpoints.
  The old endpoints keep their segmentation, references and confirmed names.

### Upgrade

- From 0.38.0, update the runtime. Keep `terms.db`, `knowledge.db` and the
  settings.
- The data pin stays at WutheringData 4.0.0.
- The text kernels are unchanged: PyO3 0.4.5, Rust and WebAssembly crates
  0.4.0.
- To go back to 0.38.0, restore the previous runtime image. Both databases
  stay as they are.

## 0.38.0 - 2026-12-24

- `POST /v1/translations/stream` can show a segment while the model is still
  writing it. A client that sends `include_drafts: true` also receives `draft`
  events with the sentences finished so far; the checked `segment` replaces
  them. The model's answer goes through the same checks and repairs as before,
  with the same prompt and segments, and a client that does not ask receives
  the stream it always did. Protected requests, dictionary hits and cached
  translations send no drafts. In six test calls to an evaluation endpoint,
  not the production provider, on segments of 1,361 to 1,798 characters, the
  first sentence was complete after 1.9 seconds and the whole answer after 7.7
  seconds (medians).
- An answer that the model provider reports as interrupted is requested again,
  within the usual retry limit. Core used to accept the half answer as a
  finished one.
- A streamed translation that is cancelled while its client has stopped
  reading now ends its model call together with the request.
- In the local workbench and the Core built into the Windows client, updating
  the dictionary or saving model settings no longer holds up other requests.
  Before, a switch waited for every running translation, and term lookups
  waited with it. Now the switch applies at once: a running request finishes
  with the dictionary, knowledge base and model settings it started with, and
  new requests use the new ones. With a translation held for 12 seconds by a
  test model, the slowest lookup during a dictionary switch fell from 11.5
  seconds to 0.06 seconds.
- A few Chinese player spellings such as 切长离, 加守岸人 and 夏空拉响 keep the
  character's official name again. Since 0.36.0 they had been mistaken for
  part of a longer, unrecorded name. The matcher label is now
  `wuwaterm-cjk-matcher-v17` (`MATCHER_REVISION =
  9841e27d825cdf3ef075f6a31c205e963e7f8a04a3afcceb37f0937f3759d360`), so stored
  resolution contexts and saved manuscript results are reviewed again.

### Upgrade

- From Core 0.37.0, update the runtime and keep both databases. The game data
  pin remains WutheringData 4.0.0.
- The PyO3 wheel stays at `0.4.5`, and the shared Rust and WASM crates stay at
  `0.4.0`.
- Web `0.22.0` already asks for drafts. They appear once it is connected to
  Core 0.38.0.
- To return to Core 0.37.0, keep both databases. Drafts stop, and saved review
  results are checked again because the matcher revision changes back.

## 0.37.0 - 2026-12-23

- Preparing the official dictionary for the first time is faster. On Linux
  with WutheringData 4.0.0, the two scans that decide which terms to leave
  unlocked took a combined 3.0 seconds, down from 152.8 seconds (median of
  three runs, #708). These timings cover only the scans. Total setup time
  on Windows has not yet been measured with this release.
- The first translation after startup or a dictionary change spends less
  time preparing terms and uses less memory. For Chinese to English, term
  preparation fell from 678 ms to 342 ms and added 42.0 MiB of resident
  memory, down from 65.8 MiB (medians from five fresh containers with one
  CPU and the 4.0.0 dictionary, #705). The first English request builds the
  case-relaxed English index. Each review scanner loads on first use.
- Number checks raise fewer false alarms (#709). A bare `1` in Chinese
  can correspond to “a” or no numeral in English. When English has no
  number, a genuinely omitted bare `1` can also go unreported. A change
  from `1` to `3` is still flagged. `上半` and `下半` now match `Phase 1`
  and `Phase 2`, and `120 million下载` is read as 120,000,000.

### Upgrade

- From Core 0.36.0, update the runtime and keep both databases. The game
  data pin remains WutheringData 4.0.0.
- Install the matching PyO3 wheel `0.4.5` (`cp311-abi3`). The shared Rust
  and WASM crates remain at `0.4.0`. The public workbench will use the new
  WASM snapshot when the next Web release is deployed.

## 0.36.0 - 2026-12-23

- Fixed an intermittent failure when setting up the official dictionary
  for the first time on Windows.
- Translating from Chinese no longer gives a new character the official name of
  another one whose name is shorter: in `卡洛娅来了`, `卡洛 = Carlow` is not
  offered any more, because the dictionary does not know `卡洛娅`. The same hit is
  also gone from no-model output, knowledge cards and `review-v2`, and stays
  wherever the text uses `卡洛` on its own. A new name can still slip through, and
  in rare cases a complete name loses its reference. The matcher label moves to
  `wuwaterm-cjk-matcher-v16` (`MATCHER_REVISION =
  589e3e9ea02ac41bb1d262defb9a4f43e0879b4507d9be7bea9ee486442bf504`), so stored
  `review-v2` resolution contexts are re-reviewed. No database rebuild is needed.
- **Upgrading from 0.34.0 or 0.35.0:** Keep both databases and update the
  runtime. From 0.33.0 or earlier, [rebuild both databases](docs/self-hosting.md#upgrade)
  for WutheringData 4.0.0.
- Removed the opt-in bilingual examples in translation prompts; they stayed
  off pending acceptance on unseen articles and the trial did not show less
  editing work. `WUWATERM_TRANSLATION_PARALLEL_EXAMPLES` is no longer read: a
  deployment that set it to `on` stops sending official examples. With the
  default (`off`), translation requests are unchanged. The parallel corpus
  stays: `build-kb --with-corpus` still writes it and
  `POST /v1/knowledge/inspect` still answers from it. In the Python API,
  `build_translator` and `SentenceTranslator` no longer take
  `parallel_examples_enabled`. Translation cache keys change once, because
  the prompt template set lost a field; the cache is in memory only.
  `scripts/eval_quality_v2.py` drops `--parallel-examples`.
- The per-operation model-call budget now records a charge per task, so a charge
  made in one task no longer covers another task's unbudgeted call. A charge
  still covers one logical model call, including that call's own transport
  retries.

## 0.35.0 - 2026-12-23

- **Upgrading from 0.34.0:** Update the runtime only. Keep both databases.
  Default installations and HTTP clients need no changes. Upgrading from
  0.33.0 or earlier still requires rebuilding both databases together for
  WutheringData 4.0.0 (see [upgrade steps](docs/self-hosting.md#upgrade)).
- **Custom settings:** Remove `WUWATERM_TRANSLATION_DOCUMENT_BRIEF` and
  `WUWATERM_TRANSLATION_THINKING_AUTO_MAX_EFFORT`. If you set
  `WUWATERM_TRANSLATION_THINKING_EN_ZH=auto`, unset it to use the default
  (`disabled`) or choose an explicit thinking mode.
- **Python callers:** Stop passing or reading `TranslationContext.doc_state`
  and `LlmRuntimeConfig.thinking_auto_max_effort`. Both fields were removed.
- The standalone Linux and Windows bundles now use managed Python 3.12.16.
  Release checks verify the bundled OpenSSL 3.5 series (#692).
- The API starts listening before loading trusted certificates for model
  requests. Model clients share the loaded TLS context (#693).
- Removed the opt-in `DocumentBrief` pre-analysis and `DocState`.
  `WUWATERM_TRANSLATION_DOCUMENT_BRIEF` is no longer read: a deployment that
  set it to `on` loses the extra model call and the confirmed renderings the
  brief added to later segments of a long text. With the default (`off`),
  translation requests are unchanged. Long-text cache keys drop the brief
  field. The cache is in memory only (#689).
- Removed the `auto` thinking value and its no-thinking retry after a
  timeout; the 2026-12-14 decision to default both directions to `disabled`
  superseded it. A deployment that still sets
  `WUWATERM_TRANSLATION_THINKING_EN_ZH=auto` or
  `WUWATERM_TRANSLATION_THINKING_AUTO_MAX_EFFORT` starts normally, logs one
  warning per variable in each process and runs the default. Explicit modes
  behave as before. `timeout_fallback` stays in the API enum but is no
  longer produced, and its counters are gone from the strategy log line, the
  runtime metrics and `scripts/summarize_runtime_metrics.py`. The unused
  translation-side ambiguous one-character name exposure was removed with
  it; review's `ambiguous-mention-v1` is unchanged. Translation cache keys
  change only in memory (#695).
- A protected-text request with `fallback_to_plain` now logs why the protected
  attempt was rejected before it retries as plain text.

## 0.34.0 - 2026-12-23

- You can now look up and translate the official names of new characters,
  items and locations in Wuthering Waves 4.0. Some new entries match
  common names or everyday words, so you may see extra references
  in text unrelated to the game.
- **Self-hosted upgrade:** Rebuild `terms.db` and `knowledge.db` together.
  On a managed VPS, run `sh deploy/vps-update.sh` from the current release
  without `--runtime-only`. For manual installs, follow the
  [upgrade steps](docs/self-hosting.md#upgrade).
- The official game data pin moves to WutheringData 4.0.0 (`fb2fb23e`).
  Builders read `RedirectDbIndex` 2 text from `multi_text_2ndhalf`, and managed
  data installs download it.
- Dictionary builds drop dialogue rows with runtime slots, `dnt/` labels and
  development placeholders, and fold `过去的X` / `X (Past)` speaker states.
- Each `llm call` log line now also records `direction`, `completion_tokens`,
  `reasoning_tokens` (only when the provider reports it) and `output_chars`. A
  high completion-token-to-character ratio can suggest hidden reasoning; without
  reported reasoning tokens, the ratio alone cannot confirm it.
  `scripts/summarize_runtime_metrics.py` sums them by purpose and direction, and
  its per-direction request table no longer files every request under `-`.
- Removed the five concluded `scripts/probe_*.py` studies with their tests and
  documents (conclusions are kept in `docs/eval/README.md`; hybrid rerank is
  not being wired in) and code that had no production caller. Translation
  requests are unchanged.

## 0.33.0 - 2026-12-22

- Core adds `POST /v1/translations/stream`, a Server-Sent Events translation
  stream (`translation-stream-v1`), and `POST /v1/knowledge/inspect`, a
  zero-LLM contextual inspection over `terms.db` and the companion
  `knowledge.db` (`knowledge-inspect-v1`), declaring both capabilities in the
  capability list (#668). Ordinary translation and the streaming path now
  share one execution path, and a stream pre-check no longer prepares the
  dictionary twice (#679). The knowledge inspect API narrows its response to
  one explicit whitelist projection and reuses the knowledge-base row parsers
  (#677).
- The streaming path sizes its first segment from complete paragraphs
  (`plan_translation_stream_segments`) so the first translated segment arrives
  sooner, and a bounded local paragraph patch (`paragraph_patch.py`) repairs
  one missing or merged paragraph without retranslating the whole segment.
  Paragraph-patch insertions are spliced into the original draft so untouched
  paragraphs keep their indentation and consecutive blank lines. Entity,
  surface-form and context evidence are isolated in three layers
  (`entity_scope.py`) so a name from another work cannot borrow a Wuthering
  Waves dossier (#669, #671, #675).
- Streaming keeps its SSE framing intact for line-splitting clients: JSON line
  separators `U+2028`, `U+2029` and `U+0085` are escaped, a long-text cache hit
  reports the declared `start` segments as done without a fabricated
  cross-segment event, and an unexpected stream failure logs only
  `error_type` (#675).
- Core retires the near-name guess guard, which measured a net loss, and the
  low-value automatic whole-segment retranslation triggers:
  `line_count_mismatch`, `number_missing`/`number_unexpected`, a pure
  `preferred_reference` review and a `paragraph_count_mismatch` that is not a
  missing paragraph (#680). When long prose, or a document about another
  work, has no Wuthering Waves anchor, collision dictionary entries and
  knowledge-base candidates are no longer injected as context.
  `POSTPROCESS_POLICY_VERSION` advances to `+domain-scope-v3`; the
  `POST /v1/structure-checks` review contract is unchanged.
- Web `0.19.0` optimizes workbench rendering with fine-grained subscriptions,
  simplifies the interface, fixes mobile layouts and completes the
  `/api/terms/official-collisions` BFF (#670). The workbench adds streaming
  paragraph-by-paragraph translation that protects manual edits, clickable
  highlights and a four-state contextual knowledge card (#672), keeps the
  primary action on the mobile first screen for an empty draft, clamps the
  desktop verification popover to the viewport, resets the review bar scroll
  and localizes Chinese entity types (#673). The Web BFF bounds each SSE frame
  by the complete event frame and its UTF-8 byte length (#674), and the BFF and
  the browser share one SSE frame decoder and one set of knowledge inspect
  contract types, with the old Core compatibility adapter removed (#678).

### Release Preparation

- Prepare Core `0.33.0` and Web `0.19.0`. Upgrade from Core `0.32.6` with a
  runtime update: `terms.db` stays schema `3`, `knowledge.db` stays builder
  `6`, the existing `/v1` interfaces remain backward compatible, and the local
  control protocol stays `local-v1`.
- Core uses the same PyO3 `0.4.4` (`cp311-abi3`) and WASM `0.4.0` kernel
  sources as `0.32.6`. Release artifacts rebuild the native wheels and images
  at the `0.33.0` source commit.
- This release is checked by offline contract checks, unit tests and real
  browser and desktop visual verification. It makes no new claim from live
  external LLM blind testing.
- `contracts/products.json` keeps its recorded snapshot and is updated after
  the official release.

## 0.32.6 - 2026-12-22

- For English-to-Chinese post-verify review, Core no longer triggers an
  unnecessary `preferred_reference` soft review for a single non-context-scoped
  occurrence that appears strictly as an internal fragment of a quoted
  multi-word work title in the source when the Chinese draft preserves that
  title verbatim inside `《...》` in the paired paragraph with matching title
  multiplicity, provided no other confirmed official term or game-domain marker
  overlaps the title. First-pass prompt supply and the evidence ledger are
  unchanged; `required` terms, Layer-1 hard defects, multi-sense context-scoped
  terms, short (one- or two-word) titles, full or partial known official names,
  lowercase prose, Chinese quotes (`“...”`), bare copied English, occurrences
  outside the title, and misaligned or mismatched-count titles remain reviewed.
- `POSTPROCESS_POLICY_VERSION` advances from `+term-review-v3` to
  `+term-review-v4` so translation cache keys refresh after the soft-review
  change without invalidating `MATCHER_REVISION` or `review-v2`.
- This release snapshot also carries the updated self-host installer defaults
  for Telegram (`v0.16.1`, up from `v0.16.0` in the frozen `v0.32.5` tag) and
  Windows (`v0.23.2`, up from `v0.23.1`), with Web (`web-v0.18.6`) unchanged.

### Release Preparation

- Prepare Core `0.32.6`. Upgrade from Core `0.32.5` with a runtime update.
  Both databases carry over, and the `/v1` API and local control protocols
  are unchanged.
- Core uses the same PyO3 `0.4.4` (`cp311-abi3`) and WASM `0.4.0` kernel
  sources as `0.32.5`. Release artifacts rebuild the native wheels and images
  at the `0.32.6` source commit. Clients that bundle Core need a separate
  update to adopt `0.32.6`.

## 0.32.5 - 2026-12-22

- When prose-translation retrieval fills its character budget with optional
  context glosses that compact rendering omits, Core now reclaims that space
  for additional validated, unambiguous standalone official names, then keeps
  as much of the original gloss context as still fits. Short names and
  uncertain title runs can still be missed. Standalone knowledge queries and
  KB-off translation cache keys are unchanged.
- Knowledge-enabled translation cache keys now carry the
  `compact-pair-budget-v1` version marker so cached answers from earlier
  builds are not reused after the retrieval budget change.
- This release snapshot also carries the updated self-host installer default
  for Web (`web-v0.18.6`, up from `web-v0.18.5` in the frozen `v0.32.4` tag),
  with Telegram (`v0.16.0`) and Windows (`v0.23.1`) unchanged.

### Release Preparation

- Prepare Core `0.32.5`. Upgrade from Core `0.32.4` with a runtime update.
  Both databases carry over, and the `/v1` API and local control protocols
  are unchanged.
- Core uses the same PyO3 `0.4.4` (`cp311-abi3`) and WASM `0.4.0` kernel
  sources as `0.32.4`. Release artifacts rebuild the native wheels and images
  at the `0.32.5` source commit. Clients that bundle Core need a separate
  update to adopt `0.32.5`.

## 0.32.4 - 2026-12-22

- Core and Web structure checks now treat `.5 seconds` and `0.5秒` as
  equivalent and flag a translation that changes the duration to `5秒`.
- English-to-Chinese translations now need fewer unnecessary reviews when
  a generic plural such as `Bells` in “we heard Silver Bells” matches a
  dictionary hint that may not apply to the name. Core still checks known
  terms that appear on their own.

### Release Preparation

- Prepare Core `0.32.4` and Web `0.18.6`. Upgrading from Core `0.32.3`
  reuses both databases and keeps the API and local control protocols unchanged.
- Install the matching PyO3 wheel `0.4.4` with Core. The Python ABI remains
  `cp311-abi3`. Web includes the updated WASM snapshot. The shared kernel
  and WASM crates remain at `0.4.0`.

## 0.32.3 - 2026-12-21

- For a single Chinese-to-English translation, Core now rejects a tag-only
  retry that also rewrites the English prose. If the original draft still
  has broken tags, delivery can fail even when the retry fixed the tags.
  This check leaves the first translation and paragraph retries unchanged.

### Release Preparation

- Upgrade from Core `0.32.2` with a runtime update. Both databases carry
  over. The API and local control protocols are unchanged.
- Core uses the same PyO3 `0.4.3` and WASM `0.4.0` sources as `0.32.2`.
  Clients that bundle Core need to adopt `0.32.3` to get the fix.

## 0.32.2 - 2026-12-21

- Core and Web structure checks now distinguish a changed scale (for example,
  5 million versus 5) from an equivalent quantity such as 5 km and 5000 m.
  A trailing scale can apply to both ends of a range such as 550–600 million.
- Corrective translation calls now respect the remaining document time.
  A usable reflowed draft can survive a skipped layout retry, while missing
  numbers still fail validation.
- For uncertain Latin-script names, such as a character name that may be
  part of a longer name, prompts offer the official translation as an
  optional hint for that occurrence. Term retries that replace a preserved
  name there with the official translation are rejected.
- Translation prompts now check local context before including ambiguous
  knowledge-base references. A game term in another paragraph alone cannot
  justify a match. The knowledge query API is unchanged.

### Release Preparation

- Prepare Core `0.32.2` and Web `0.18.5`. Upgrading from Core `0.32.1`
  reuses both databases and keeps the API and local control protocols unchanged.
- Install the matching PyO3 wheel `0.4.3` with Core. Wheel `0.4.2` passes the
  interface checks but lacks the numeric scale fixes. The Python ABI remains
  `cp311-abi3` and the shared kernel and WASM workspace stay at `0.4.0`.
  Web includes the updated WASM snapshot.

## 0.32.1 - 2026-12-21

- Term translation and review now apply official references per occurrence
  using local sentence and clause context, and reject corrective retries that
  overwrite a preserved out-of-domain name or add an official translation for
  it. When sentence alignment is unavailable, mixed-context review stays
  conservative instead of guessing whole-target counts. The contextual,
  term-review and base prompts now ask the model to give the source text
  priority, apply references only to the matching occurrence and allow
  declining them, preserve known and user-specified names and explicit aliases,
  and avoid merging distinct names solely because they look similar or share a
  reference or wording; unknown names may be translated naturally or kept.

- Web stopped segment translations now show the wait and manual resume
  guidance when Core returns a valid translation rate limit (`429`
  `upstream_rate_limited`) with positive whole-second `Retry-After`, keeping
  completed translations. Only validated decimal seconds for
  `/v1/translations` are forwarded; HTTP dates, combined headers and numeric
  expressions are not, and an admitted rate limit never schedules an automatic
  resend. Automatic waits remain limited to pre-admission pool refusals.

- Knowledge-base prompt evidence now reserves complete, reliable official term
  pairs before optional tags, hints and glosses within the existing prompt
  budget, shows only gloss or hint text that actually rendered in prompt
  references and mention notes, and records full source occurrences for term
  mentions. Weak aliases fully covered by a longer reliable official pair are
  omitted, and mixed mentions keep only uncovered spans; this priority applies
  during prompt rendering only and does not change retrieval admission,
  runtime scalar limits or query API behavior.

- Native Traditional Chinese (`zh-Hant`) dictionary terms now match as official
  terms when touching Latin letters or digits, with the longest term winning
  over a shorter prefix. A dictionary without native `zh-Hant` rows is
  unaffected, and existing compatibility, plural, case, single-character and
  ordinary-alias boundary rules stay unchanged.

- Local data updates rebuild a pre-`zh-Hant` schema-3 dictionary once, while
  current schema-3 dictionaries with legitimate localization subsets stay
  current; local imports compare actual localized rows and metadata and switch
  to a new stored revision without overwriting an existing database. An older
  readable dictionary keeps serving until an explicit update, and new
  dictionaries record `terms_builder_version`; `terms_db_revision`, translation
  memory and the companion knowledge binding are unchanged.

- Review-v2 now recognizes native Traditional Chinese surfaces on both source
  and target sides, keeping canonical `(zh, en)` candidates and the existing
  longest-match, multi-sense and ordinary-word exclusion rules. A Traditional
  spelling shared by multiple senses does not credit either sense when the pair
  is ambiguous; review-v1 and English-target matching are unchanged.

### Release Preparation

- Bump the Core package to `0.32.1` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`, and prepare Web `0.18.4` in `web/package.json` and
  the package-lock top-level and root versions. This preparation publishes
  neither release, leaves `contracts/products.json`, `contracts/web-ref.txt`,
  installer defaults and public Site records unchanged, and claims no
  deployment.
- Upgrading from `v0.32.0` needs only a runtime update: both databases carry
  over, `terms.db` stays schema `3`, the knowledge builder stays at version
  `6`, the `/v1` contract stays `v1`, and the local control protocol stays
  `local-v1`. The shared text kernel and WebAssembly runtime stay `0.4.0`, and
  the PyO3 native wheel stays `0.4.2`; an older native wheel is still rejected
  when the extension loads.
- Windows `v0.23.0` bundles Core `v0.31.0` with knowledge builder `3` and
  cannot cross directly to a builder `6` data set. Wait for a new Windows
  package that performs the full-package migration before using the
  `v0.32.x` knowledge database.
- Review-v2 refreshes stored resolutions once for dictionaries carrying native
  `zh-Hant` rows and on later Traditional Chinese changes, while Japanese/Korean
  changes do not; review-v1 is unchanged. The translation cache policy changed,
  so cached answers from earlier builds are not reused.

## 0.32.0 - 2026-12-21

- Long documents now run in one wider 4,500-scalar execution window
  (`WUWATERM_TRANSLATION_SEGMENT_LIMIT`, validated to 400..12000), while the
  cross-repository `segmentation-v1` unit stays 1,800. Automatic renderings no
  longer propagate across segments: only `official` and `user` renderings
  cross through the document state, so one wrong first guess cannot pollute
  the rest of the document. An opt-in `DocumentBrief`
  (`WUWATERM_TRANSLATION_DOCUMENT_BRIEF=on`, default `off`) makes one document
  pass, validates a strict JSON brief, keeps only attested entity resolutions
  and seeds the confirmed ledger; it stays off until the live latency/quality
  gate measures it. See ADR 0029.

- The document brief disables thinking and keeps a 2,048-token wire budget
  while its answer is parsed and trimmed to 400 tokens, because a
  reasoning-enabled gateway that ignores `thinking: disabled` can spend the
  whole wire budget on hidden reasoning and return empty content at
  `finish_reason=length`. A one-paragraph source with several lines now folds
  interior blank lines deterministically before regrouping, with no extra
  model call and every non-empty line (including lock placeholders) kept
  verbatim.

- Official native Traditional Chinese (`zh-Hant`) term surfaces are now
  extracted into schema-3 `term_localizations` directly by TextMap key (no
  script conversion), with lazy `RedirectDbIndex=1` resolution from
  `multi_text_1sthalf/MultiText.json` and graceful fallback when
  `Textmaps/zh-Hant` is absent in synthetic fixtures. Both `zh-Hant` MultiText
  files are listed in `ARIKATSU_REQUIRED_SOURCE_FILES` so HTTP source downloads
  fetch and digest-verify them alongside `ja`/`ko`. `schema_version` stays `3`,
  `terms_db_revision` is unchanged, `REQUIRED_LOCALIZED_TERM_LANGS` stays
  `("ja", "ko")` for existing schema-3 databases (while partial `zh-Hant`
  imports fail coverage in `scripts/verify_db.py`), and the
  `localized-terms-v1` / `localized-terms-candidates-v1` wire contracts stay
  unchanged (`source_lang = "zh"` now also matches native `zh-Hant` surfaces
  after canonical `zh-Hans`, and `TermService.lookup_exact` checks a
  snapshot-scoped `zh_hant_exact_index` after `exact_index` misses). See
  ADR 0027 and ADR 0028 amendments.

- Translation locking now resolves native `zh-Hant` surfaces to their owner's
  official `(zh, en)` pair, so `en->zh` still emits the simplified Chinese form
  while a Traditional Chinese source can match the term. A shared surface
  arrives as several owners ordered exactly like the exact index, and
  exclusion policy is inherited from the simplified owner unless an exact row
  already owns the surface: one ordinary-word alias cannot withdraw an
  established lock, and one Traditional surface cannot silently change another
  sense's policy.

- Added Layer-1 semantic tag-binding validation (`check_tag_binding` /
  `TAG_BINDING_RULE_ID = "tag_binding"`) and the shadow-mode severity
  classifier (`classify_tag_integrity_failure`: `fatal_corruption` vs
  `display_only`) to `wuwaterm.structural_checks`. Both helpers stay outside
  `STRUCTURE_RULES` (`structure-check-v1`) and do not alter delivery gating
  in `sentence.py`, preserving OpenAPI, Web BFF, and WASM contracts. Added
  unit tests and the trailing 30-day tag-rejection audit at
  `docs/eval/tag-rejection-20261220.md`.

- A Latin CV (character voice) name is mined as a Latn shield surface even
  when the same CV also has a Chinese spelling, rather than only when no
  Chinese spelling exists.

- `knowledge.db` builder version 6 adds the official archive and mined
  tables: `kb_dossiers` (one row per official card with names in three
  scripts, pronoun, relations and a bounded summary), `kb_senses` (competing
  translations per surface and field role), `kb_phrases` (verified official
  compound phrases with support, Dice and PMI), `kb_surface_prior` (how often
  a surface was contextually linked to an entity) and native
  `official_zh_hant` aliases. The surface prior is a negative-sample gate, not
  a score: a CV name is hard-shielded only when no stronger evidence exists, a
  core official field family or a heavily linked surface always wins, and an
  ordinary non-core word with a low prior is only soft-shielded. The runtime
  still opens a v5 artifact; the structured tables are optional evidence.

- The official parallel TextMap corpus and ShowTalk occurrences are now
  opt-in at build time: `build-kb` skips them unless `--with-corpus` is given,
  so a default `knowledge.db` no longer pays the storage and build time the
  runtime never reads while `WUWATERM_TRANSLATION_PARALLEL_EXAMPLES` is off.
  Both shapes stay legal for the reader, the verifier and runtime-only
  deployment; `kb_metadata.parallel_corpus` records which one an artifact has,
  and enabling examples against a corpus-free database logs one warning and
  continues without them. The `build_knowledge_database_atomic` alias was
  removed (the builder was always atomic), and `build-kb --atomic` is accepted
  as a compatibility flag.

- Translation requests now share one immutable evidence assembly.
  `evidence.EvidenceLedger` records every mention of a request graded
  `required`, `preferred`, `optional` or `none`; post-verify reads only
  `required`, conditional review only `preferred`, and soft dictionary/KB
  evidence stays `optional`. `translation_plan.assemble_request_evidence`
  builds it once with the final knowledge block, and
  `CompactDomainKnowledgeRender` is the immutable result: selected
  candidates, lines, body, block and prompt references all describe the same
  rendered entries, plus read-only background facts for already locked or
  referenced official surfaces. Dynamic KB lines stay within 15% of the
  source's estimated mixed-script tokens, with a 120-character floor for a
  short source and the token ratio as the hard limit. Prompt bytes, prompt
  references, the call's knowledge revision and post-verify all consume that
  one render, so a line dropped for budget cannot leave a reference or a
  revision behind. See ADR 0029.

- Long sources scale the compact KB character cap (400 up to 1,500 source
  scalars, then up to 800) while the 15% mixed-script token budget stays the
  hard limit, and part of a long source's budget is reserved for unlocked
  official KB lines so locked-entity dossier background cannot crowd them
  out; every render artifact stays 1:1. Prompt rules now read a singular
  `they/them/their` (including `themself`) as singular and keep file and media
  identifiers intact in both directions, leaving ordinary prompt bytes
  unchanged; media identifier matching stays strictly linear. The `ToA` alias
  on `area:1301` is removed because it made `en->zh` render Tower of Adversity
  gameplay as the map area name; the Chinese gameplay aliases for `zh->en`
  stay.

- The G4 translation policy is fixed: the
  `WUWATERM_TRANSLATION_EN_ZH_SOFT_ALL` and
  `WUWATERM_TRANSLATION_POST_VERIFY_REPAIR` rollback switches and the
  `soft_all` hard-lock branch are removed. Official `en->zh` terms are always
  soft references, and the post-verify repair always judges the request's own
  term evidence instead of re-running a dictionary review; the cache-key
  policy fields for the retired switches are gone.

- The retired G4 constructor arguments (`en_zh_soft_all`,
  `post_verify_repair`) are gone from the translator and the model-ceiling
  probe, which never accepted them. The offline harness reads the pinned
  production checkout's signature instead and fills a legacy `False` default
  only for that arm. ADR 0029 records the evidence ledger, the v6 structured
  knowledge, the native `zh-Hant` surfaces, the long-document window and tag
  binding.

- Translation prompts now show longer knowledge-base names beside matching
  fragments, for example `Energy (part of: Energy Hub=能源中心)` and
  `守岸 (part of: 守岸人=The Shorekeeper)`. Exact names and aliases outside
  the name keep their direct translations. Echo skill descriptions are
  excluded from name matching. Term review still accepts any admitted
  translation at the same position. The translation cache version changed.

- Official bilingual examples are off by default pending acceptance on unseen
  articles. Set `WUWATERM_TRANSLATION_PARALLEL_EXAMPLES=on` to send up to two
  pairs per initial translation segment to the configured provider. With the
  switch off, G4 keeps its term guidance and skips example retrieval on the
  same database. The public API is unchanged. For existing companion databases,
  [run a full update](docs/self-hosting.md#upgrade) to rebuild the companion
  database with the current builder. An adjacent source line can now
  distinguish competing translations of the same dialogue. The runtime still
  reads version 4 examples and version 3 entities, and a runtime-only update
  is refused while the builder identity differs (see Release Preparation).

- Post-verify term repair now uses a conditional review when every defect is a
  missing official term and the request's own term evidence is available: the
  references are restated as guidance, so a word with its ordinary meaning
  keeps the draft's wording instead of being ordered into a game name. A retry
  that returns the draft unchanged is counted as retained -- the draft is
  delivered and the attempt is not a repair failure -- in the strategy log and
  the metrics snapshot. Mixed defect sets, the soft-all-off dictionary review
  (including its hard-lock fallback) and `zh->en` keep the original request
  and its single call; no second call and no adoption rule changed. The
  postprocess version that keys the translation cache is bumped.

- Post-verify term repair now judges `en->zh` answers against the terms the
  request itself offered the model, with their recorded positions and official
  targets, instead of a second dictionary review. Every official translation
  the request gave for one position is one requirement, so any of them
  satisfies it. Only the references and knowledge-base names the prompt can
  render count, so an identity line or an empty target is never demanded.
  Optional soft-casing and reference-only guidance is not demanded, a term
  inside an inline tag is not body prose, plural source forms are judged as
  written, and full-width spellings are normalized before the ordinary-word
  gate. On the protected path an exact official knowledge-base
  name split by an inline tag still counts. A short fragment cut out by a tag
  is not demanded when a complete name at that position is already translated,
  or when none of a longer name's translations is compatible with it. Text
  longer than 2,000 Unicode
  scalars, or carrying an isolated surrogate, used to skip term review
  entirely; the request-evidence path now checks it, while the soft-all-off
  path keeps the dictionary review and its 2,000-scalar cap. The postprocess
  version that keys the translation cache is bumped.
- Translation rejects an answer whose inline tags lost, duplicated or
  re-parented a pair the source proves valid, in both directions and on the
  reassembled long document. The segment's one corrective call may fix it;
  a final damaged answer is `invalid_response`, never a delivered success.
  A translated ordinary angle bracket no longer breaks an enclosing pair,
  and a repair cannot trade tags for numbers, native placeholders or
  confirmed official names. This describes source behavior only; no
  deployment or release is implied.
- The quality-v2 harness now scores problem-level human-edit burden with a
  pre-registered kappa gate and strict corpus pins, and adds DocumentBrief and
  four-window chunking, retrieval-paradigm and model-ceiling probes, with their
  records under `docs/eval/`. The [unseen-v3 final evaluation](docs/eval/unseen-v3-holdout-20261221.md)
  is the record behind the document-brief default. `scripts/eval_vs_direct.py`
  and its test are retired because `eval_quality_v2.py` covers the same
  Direct-versus-WuwaTerm comparison inside the three-arm protocol; the frozen
  48-sample fixture stays as the overlap guard.

- The PyO3 native wheel is `0.4.2`, which adds `paired_tag_integrity` and
  `attribute_signature`; an older wheel is rejected when the extension
  loads. The shared kernel and WebAssembly versions stay `0.4.0`.
- Post-verify term repair no longer demands a short term separately when its
  occurrence is inside a longer official name that the request already offered
  and whose Chinese is in the answer, and no longer reports a term that appears
  only inside an inline tag token as missing body prose. Independent
  occurrences, partial or truncated candidates and untranslated longer names
  keep the requirement. The postprocess version that keys the translation
  cache is bumped, so answers cached under the old check are not reused.

### Release Preparation

- Bump the package to `0.32.0` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`. `contracts/products.json` is updated by a follow-up
  snapshot PR that records this release and the products published around it;
  this preparation publishes nothing and claims no deployment.
- Server deployments with a companion database must rebuild `knowledge.db`
  in a full update. `KB_BUILDER_VERSION` is `6`, and the builder identity is
  part of the artifact identity, so `--runtime-only` is refused while builder
  versions differ. An older readable database keeps serving with a warning,
  but the structured dossiers, senses, phrases, priors and native
  `official_zh_hant` aliases need the rebuild. Add `--with-corpus` only when
  parallel examples are wanted; the official parallel corpus is opt-in now.
- Rebuilding `terms.db` (still schema `3`) enables the native `zh-Hant` term
  surfaces for translation locking and exact lookup. Existing schema-3
  databases without them keep working. The pinned game data and the public
  `/v1` contract are unchanged, and the API version stays `v1`.
- The document brief stays off by default
  (`WUWATERM_TRANSLATION_DOCUMENT_BRIEF=on` to opt in), and the 4,500-scalar
  window is internal segmentation, so the `/v1` request and response shapes
  are unchanged. Install native wheel `0.4.2` from the same Core release; an
  older wheel is rejected when the extension loads.

## 0.31.2 - 2026-12-16

- Core delivery verification now expects the `wuwaterm-core` console script
  (`wuwaterm.core_cli:main`) that the package already declares, beside
  `wuwaterm` and `wuwaterm-api`. The `v0.31.1` Core wheel was rejected with
  "unexpected console script entry point for wuwaterm" even though its
  contents were correct. A Core wheel from before `wuwaterm-core` existed
  still verifies with the older scripts, while an undeclared script name or a
  known name pointing at another module is still rejected. The image's bin
  inventory now covers `wuwaterm-core` too, so an unrecorded launcher is
  rejected like the other product scripts.
- `scripts/check_package_artifacts.py` requires the `wuwaterm-core` entry
  point in the wheel, and the `wuwaterm/core_cli.py` module in both the wheel
  and the sdist.
- This blocked the delivery handoff of WuwaTerm-Telegram #88 after its package
  step passed. The impact is limited to artifact verification: runtime, the
  `/v1` API contract, the local control protocol, the terms schema and the
  product snapshot are unchanged.

### Release Preparation

- Bump the package to `0.31.2` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`. `contracts/products.json` is updated by a
  follow-up snapshot PR that records this release and the products published
  around it.
- Upgrading from `v0.31.1` needs only a runtime update: `terms.db` stays at
  schema 3, the knowledge builder contract is unchanged, and both databases
  carry over. The API version stays `v1` and no `/v1` contract changes.

## 0.31.1 - 2026-12-16

- Telegram wrapper cleanup can keep the source text as written (#597).
  `wuwaterm.normalize.strip_telegram_wrapper_noise` takes an explicit
  `preserve_source=True` option: wrapper markers are located on a normalized
  view and only their source spans are deleted, so punctuation forms,
  spacing, indentation, paragraph blank lines, emoji and combining sequences
  survive the cleanup. Only fully mapped ranges are deleted, so a
  compatibility expansion or contraction is never truncated inside. Matching
  shares the retrieval `match_view`.
- The default is unchanged, which keeps this a compatible patch: without
  `preserve_source` the function still returns the folded NFKC view with
  unified line endings, collapsed whitespace and stripped ends. Released
  adapters (Telegram `0.14.0` and earlier) also use that view to resolve
  translation direction, so they keep working as they are.
- The preserving path is not byte-identical at its seams: horizontal
  whitespace exposed by a deletion is reduced to at most one separator, and
  a line whose real content the deletion emptied is removed. Unrelated blank
  lines, indentation and end blank lines stay, and line structure is
  recognized for every line-break kind (`\n`, `\r\n`, `\r`, U+2028 and the
  rest).

### Release Preparation

- Bump the package to `0.31.1` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`. `contracts/products.json` keeps its `v0.31.0`
  snapshot until this release and the products published around it are
  recorded in a follow-up snapshot PR.
- Telegram `0.14.0` pins Core `v0.28.0` and native kernel wheel `0.4.0`.
  Both HTTP and embedded modes use the local Core helper to clean text.
  To preserve the source, Telegram needs a separate release that enables
  `preserve_source=True` and pins this Core release and its matching
  native kernel wheel `0.4.1` in `core-lock.json`.
- Upgrading from `v0.31.0` needs only a runtime update: the terms database
  stays at schema 3, the pinned game data and the knowledge builder contract
  are unchanged, and both databases carry over. The API version stays `v1`
  and no `/v1` contract changes.
- The installer now defaults to Web `web-v0.18.3` and points to Windows
  `v0.23.0` in its download and pairing instructions (#598). The
  `v0.31.0` installer defaults to Web `web-v0.18.2` and points to Windows
  `v0.22.0`. The Telegram default stays `v0.14.0`.

## 0.31.0 - 2026-12-16

- The companion knowledge builder now also imports official same-key
  `ExploreTools_<n>_Name` bilingual names from the already-loaded TextMaps as
  soft `exploration_tool` evidence in `knowledge.db` only (never `terms.db`,
  never hard locks). Tool pairs are a late supplement: original entities,
  aliases, and derived stems are fixed first, and a pair is admitted only
  into surfaces none of them (or the bilingual terms.db surfaces, read in
  one pass) occupy, only from the real Arikatsu source with a terms.db
  supplied, and only as a complete clean pair with no tool-internal
  bidirectional mismatch. At query time tools stay outside the mixed
  recall/RRF/graph pipeline entirely: whole canonical names are matched at
  real word boundaries (including parenthesized names) into raw
  candidates — spans nested inside a longer tool name dropped before any
  budget is spent, ordinary short Chinese words embedded in continuous Han
  text abstained from — and the shared admission gate then evaluates
  established evidence first and tools last under one budget, one
  domain-context computation (tools never supply context), correct
  lowercase rejection before spending, one candidate per tool in public
  queries, and only the source-side surface on translation prompt paths.
  `KB_BUILDER_VERSION` moves to `3`, so an existing
  `knowledge.db` must be rebuilt (full update) before deployment; `terms.db`
  is unchanged.
- Plain translation now sends your submitted text to the model, and
  dictionary and knowledge guidance is matched against that text rather
  than a rewritten copy (#587). Explicit hard locks and protected
  placeholders still replace the wording they cover. An additional
  prompt filter drops unanchored ordinary Latin homographs when all
  their uncovered capitalized wordform occurrences are embedded in
  longer capitalized phrases. Existing admission rules still apply.
- Long documents whose opening is only punctuation, a formatting shell
  or a template field no longer use that opening as the document topic,
  in the Core and in the Web workbench alike (#591). A heading or first
  line that carries real words can still become the topic, and a topic
  you supply yourself is unchanged.
- A Web release draft created during publishing is now confirmed by its
  own id before its files are uploaded, even if the release list has not
  caught up with the new draft yet (#592). Creating the draft is still
  attempted only once.
- Records the published Core `v0.30.0` release and moves the Core product
  snapshot, documentation and installer instructions to it.
- Records Web `web-v0.18.2` from this repository. `web-v0.18.1` and
  `web-v0.18.0` here and `v0.17.0` in `My-Denia/WuwaTerm-Web` stay as history,
  and 0.17.x and earlier still install from the legacy repository. The recorded
  installer default and `contracts/web-ref.txt` now name `web-v0.18.2`; its
  release source carries `web/contracts/backend-ref.txt` at Core `v0.30.0` and
  `web/contracts/windows-ref.txt` at Windows `v0.22.0`. The public Site was
  switched on 2026-12-15 to Sites version 47 (Web `0.18.2`, hosted source
  `72a1bb24`, whose root tree equals `eb7a9a43:web`); version 46 remains
  available for rollback, and the D1 binding and migrations are unchanged.
- Records Windows `v0.22.0`, moves `contracts/windows-ref.txt`, the CI pin and
  the installer default to it, and keeps the earlier Windows releases as
  history.
- The Web contract checks the released Web out of its recorded repository at
  the resolved root. When that consumer is this repository, the checkout uses
  only that root as sparse-checkout instead of a second full clone.
- Prepares Web `0.18.3` in the Web package files alongside this Core
  preparation. The installer default and the recorded Web pin stay on
  `web-v0.18.2`, and the recorded public Site deployment is unchanged.

### Release Preparation

- For server deployments with a bound companion database, upgrading
  from `v0.30.0` requires a full deployment to rebuild `knowledge.db`
  with builder version `3`. The server rejects `--runtime-only` when
  the builder identity differs. The runtime can still read an
  otherwise compatible older database with a warning, but the new
  evidence requires a rebuild. The dictionary database stays at schema
  `3`, the pinned game data and the public `/v1` contract are unchanged,
  and the local control protocol remains `local-v1`. Install native
  wheel `0.4.1` or newer from the same Core release, since the shared
  text kernel and WebAssembly runtime remain at `0.4.0`. This
  preparation publishes neither release and claims no deployment.
- On a local install, an older knowledge database that this build can
  still read keeps serving after the upgrade. Running the data update
  in the local workbench rebuilds an outdated knowledge database even
  when the game version has not changed. The validated dictionary is
  reused when it has the current schema from the same pinned source,
  the local source tree is reused when the active revision holds a
  valid copy, and a knowledge database that is already current is not
  rebuilt again.

## 0.30.0 - 2026-12-15

- `wuwaterm-core workbench`, also what a bare `wuwaterm-core` starts, serves
  the static Web workbench at `/` and the `/v1` API from one loopback managed
  runtime. A single-use launch link sets a same-origin HttpOnly session
  cookie; that browser session may read the data status and update, cancel or
  configure the model, while shutdown, path import, cleanup lists and
  download sources stay on the managed bearer contract. The default port
  falls back to a free one when taken and an explicit port fails instead,
  the data directory defaults to the user's data directory, and a missing
  browser does not stop the server.
- The standalone `wuwaterm-core` archives carry the static Web workbench
  (Web `0.18.0`) under `wuwaterm-core/web/`, built once from the release
  source and consumed by both platform jobs. The archive packer and verifier
  require the page, the WASM kernel and a `workbench.json` stamp whose
  protocol matches `core-manifest.json`. The unpacked-bundle smoke starts the
  default workbench with no `--web-dir` and checks the page, the WASM kernel
  and `/v1/local/data/status`.
- The standalone Core can install, verify and select static Web workbench
  builds from the repository's `web-v*` release line. `wuwaterm-core web
  update` is the entry point for the first update from the built-in build:
  when a newer compatible release exists, it downloads, verifies and selects
  it under the user's data directory beside `core-data`. `wuwaterm-core web
  check` only reports the candidate, `web status` lists the built-in,
  selected and installed builds, `web select <version>` switches to an
  installed one and `web restore` returns to the built-in build. A start
  stays offline, validates the selected build's protocol and files, falls
  back to the built-in build, and prints which version and source it serves.
  Old versions are kept, and a running workbench is never changed in place.
- Managed data updates report a locatable download failure instead of only
  `DataSourceError: local data operation failed`: the local control surface
  renders a fixed reason (timeout, connection failure, interrupted transfer,
  HTTP status or data validation), the numeric HTTP status when there is one,
  and the pinned manifest file when the failure names one. Exception text,
  URLs and local paths are never rendered, and unknown failures keep the
  generic message.
- Adds the Web product release line: a read-only candidate run builds the
  Next root/prefix self-host bundles and reuses the static workbench artifact
  of a full Web CI run, and a publish run promotes that verified candidate to
  an existing `web-v*` tag without rebuilding, as an explicitly non-latest
  GitHub release with per-variant checksums and a release manifest. The Web
  source now lives in `web/`; `My-Denia/WuwaTerm-Web` keeps the 0.17.0-era
  links and emergency releases.
- Prepares Web `0.18.0` in `web/package.json` and the package-lock top-level
  and root versions, and retires the workspace's two-workflow release CLI in
  favor of `web/scripts/web-release.mjs`. Web `0.18.0` is published as
  `web-v0.18.0` and is what the public Sites serves (Sites `version 46`,
  built from `web/` at `ec166b8b`); the installer default and the Web
  compatibility pin remain on Web `v0.17.0`.
- Local data writes are serialized across processes: one writer session
  covers a whole update or import (flock on POSIX, msvcrt.locking on
  Windows), and a second instance reports busy instead of stealing the
  write. The candidate generation is built and probed before `active.json`
  moves, the pointer is restored if the live swap fails, a failed build
  removes only its own revision, and a same-pin `ready_terms_only` update
  can build the missing knowledge base. `/v1/local/data/status` reports a
  monotonic generation counter and the sanitized LLM status.
- Stopping a local dictionary or knowledge build now interrupts the work:
  the update checker is consulted between batches of corpus rows, between
  extraction phases and around the knowledge database write, instead of only
  between update stages, so a first build no longer keeps scanning the
  official corpus for over a minute after the request. Atomic temp-file
  cleanup, existing databases and pointer publication are unchanged.
- A case-relaxed lowercase "lullaby" in a singing or humming sentence no
  longer attaches the official 安魂/Lullaby pair: the soft-casing channel
  skips that one pair for that exact spelling when the occurrence's own
  paragraph shows a song verb beside the noun, or a kinship subject with a
  sing/hum predicate after it. The lookaround is a fixed window clamped to
  the paragraph and uses the full visible context, so rich-text segment
  boundaries do not hide the grammar.
- Records Core `v0.29.1` and `v0.29.0` with their verified release assets,
  container image digests and CI runs in the product snapshot and docs;
  production remains on `v0.29.0`.
- A source download interrupted on a single file is retried once for that
  file instead of failing the whole batch and re-downloading every file on
  the next run; HTTP, connection, proxy and validation failures are not
  retried.
- `deploy/setup.sh` routes the Web install by version: releases up to 0.17.x
  are `v*` tags in `My-Denia/WuwaTerm-Web`, and 0.18.0 or later are `web-v*`
  tags in this repository, with both spellings selecting the same release. An
  explicit tag downloads directly; `latest` reads bounded pages of this
  repository's releases API and picks the highest stable `web-vX.Y.Z` only
  when a download happens. `--web-package` and a reused installation make no
  request. The recorded default pin stays Web `v0.17.0`.

### Release Preparation

- Bump the package to `0.30.0` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`; `contracts/products.json` keeps the snapshot it
  records now (Core `v0.29.1`, Web `v0.17.0`, Windows `v0.21.0`, Telegram
  `v0.14.0`).
- Upgrading from `v0.29.1` needs only a runtime update
  (`deploy/vps-update.sh --runtime-only`, with or without
  `--prebuilt-image`): `terms.db` stays at schema 3, the knowledge builder
  stays at version 2, the pinned game data is unchanged and both databases
  carry over. The public `/v1` API contract is unchanged. The local control
  protocol remains `local-v1` with the additional status fields described
  above.
- The Core bundles and the selfhost package carry no terms database, TextMap
  files or game data; `wuwaterm-core build-db` builds one, and a Python
  source build needs `wuwaterm[build]` for `pypinyin`.

## 0.29.1 - 2026-12-15

- Managed dictionary import works on Windows: `POST /v1/local/data/import`
  answered HTTP 500 with `Errno 9 Bad file descriptor` because the temporary
  copy of the imported database was fsynced through a read-only handle. The
  source database stays read-only; the copy is written and flushed through the
  writable handle that wrote it and then atomically renamed, and an I/O failure
  still fails the import.
- `knowledge.db` stays available on Windows beside a valid `terms.db`: the
  runtime compared `st_ctime` between a path stat and an fstat of the same
  file, which Windows reports differently, so every open looked like a
  concurrent replacement and managed Core answered `terms_ready=true` with
  `knowledge_ready=false` and 503 for knowledge queries. Cross-source identity
  now compares volume, file index, size and last write time; each source's own
  before/after comparison still uses the full stat key, including `ctime`.
- The unpacked-bundle smoke now runs on the Arikatsu layout with one fixture
  character: it imports the dictionary it built through the managed control
  surface - the first-run path a desktop uses - reads the active revision
  back, builds the companion `knowledge.db` from the same fixture against
  that imported dictionary, publishes it beside it and checks that
  `/v1/knowledge/query` answers with that character. The Windows release ZIP
  therefore exercises knowledge loading and a real knowledge query, not only
  a terms-only runtime.

### Release Preparation

- Bump the package to `0.29.1` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`. `contracts/products.json` keeps the snapshot it
  records now until this release and the products published around it are
  recorded in a follow-up snapshot PR.
- Upgrading from `v0.29.0` needs only a runtime update: the terms database
  stays at schema 3, the pinned game data and the knowledge builder contract
  are unchanged, and both databases carry over. The API version stays `v1`
  and no `/v1` contract changes. The Windows desktop product is released
  separately.

## 0.29.0 - 2026-12-15

- Records the published Core `v0.28.0`, Web `v0.16.0` and Windows `v0.19.0`
  releases with their assets, SHA-256 values, container image digests and CI
  runs in `contracts/products.json` and the product docs, archives the
  displaced records, moves the Web and Windows consumer pins to Web `v0.16.0`
  (`08f96ea1`) and Windows `v0.19.0` (`d1d00f24`) with
  `contracts/ci-source-epochs.json` in step, and aligns the `deploy/setup.sh`
  installer defaults and the supported-release metadata. It also records the
  Web `v0.16.0` public Site deployment as Sites `version 44`
  (`appgdep_6b206ef7…`), superseding the `v0.15.0` deployment of `version 43`
  (#541).
- Re-running `--with-web` updates a changed Web origin or prefix instead of
  keeping the first values in `state-web/web.env`: only the changed
  `WUWATERM_WEB_ORIGIN`/`WUWATERM_WEB_BASE_PATH` lines are replaced, atomically
  and after the package prefix is verified, preserving the file mode and every
  other line (edge secret, device token, Web auth credentials). An omitted
  `--web-prefix` inherits the stored prefix, so a `/private` install is not
  silently reset to root, and a symlinked `web.env` is refused. Previous Web
  package backups are named with `mktemp -d`, so a recovery copy from a failed
  upgrade is never deleted by PID reuse (#542).
- `--with-web` downloads the matching Web release variant when the installed
  package prefix differs or `WUWATERM_WEB_VERSION` names another release,
  through the same staged archive validation and atomic swap; a fetch,
  checksum or bundle failure leaves the installed package and `web.env`
  untouched, and offline reuse remains when no version override is given and
  the variant matches. The self-hosting guide documents Nginx and Caddy
  reverse-proxy examples, Web upgrade and failed-swap recovery, GHCR rollback
  commands and Telegram state in backup/restore, and the product records move
  to Telegram `v0.14.0` with its assets, bundle metadata, production adoption,
  installer default and contract pin (#543).
- Records the published Web `v0.17.0` and Windows `v0.20.0` releases with
  their assets, SHA-256 values and CI runs in `contracts/products.json` and the
  product docs, archives the displaced records, moves the Web and Windows
  consumer pins to Web `v0.17.0` (`b8761ce9`) and Windows `v0.20.0`
  (`da9d3d57`) with `contracts/ci-source-epochs.json` in step, and aligns the
  `deploy/setup.sh` installer defaults and the supported-release metadata. It
  also records the Web `v0.17.0` public Site deployment as Sites `version 45`
  (`appgdep_6b20a9a2…`), superseding the `v0.16.0` deployment of `version 44`,
  and makes the documented Web rollback and state-backup steps fail safe: the
  rollback uses the exact backup path the installer printed after validating
  it, and the backup archives into a unique temporary file that replaces the
  dated archive only after every copy and the tar integrity check succeed
  (#544).
- Adds `scripts/eval_quality_v2.py`, an offline three-arm evaluation harness,
  and `docs/eval/quality-v2-protocol.md`. `build-corpus` freezes three layers
  (de-identified real channel posts with ordinary-word negative controls,
  official bilingual textmaps across announcement/skill/story classes, and
  user-memory closed-loop probes), labels each sample by dictionary/KB overlap
  and keeps near-duplicates in the same split according to the protocol's
  shingle thresholds.
  `run` executes the `direct`, `prod` and `candidate` arms on the same model,
  the same SHA-checked `terms.db`/`knowledge.db`, the same segmentation and
  independent contexts, precomputing a worst-case request bound and refusing
  the run before the first request when it exceeds `--max-requests`.
  `score-objective` runs zero-LLM checks, `export-blind` shuffles the arms into
  a seeded reversible A/B/C, and `aggregate` applies the pre-registered
  win/tie/loss, judge-agreement, arbitration and stratified paired-bootstrap
  rules. It changes no production translation default and is not a quality
  result (#545).
- Adds the standalone `wuwaterm-core` runtime: a `version` document (with the
  API version and terms schema), an offline `self-check`, forwarded
  build/lookup commands, and a desktop-managed mode. The desktop launches
  `wuwaterm-core serve --local-managed --data-dir <DIR> --auth-stdin`,
  supplies a session token over stdin and waits for a loopback readiness
  handshake. Core shuts down on stdin EOF and also watches the parent process
  when `--parent-pid` is supplied. Only managed mode mounts a `/v1/local/*`
  control surface (status, data
  update/cancel/import, LLM configuration and shutdown) with its own rate
  window, so a normal or VPS deployment registers no `/v1/local` path at all;
  a Core-side revision manager follows the Windows `active.json` layout with
  protected-revision cleanup and atomic pointer replacement, and the public
  API adds `official-term-collisions-v1`
  (`POST /v1/terms/official-collisions`). It also adds the PyInstaller Core
  spec and the selfhost package builder (#546).
- Ships the standalone Core as first-class release assets: PyInstaller-frozen
  `wuwaterm-core` bundles for Windows x64 (ZIP) and Linux x64 (tar.gz) plus the
  `wuwaterm-selfhost-<version>.tar.gz` installer package, and a
  backward-compatible `release-manifest.json` v2 that records the API protocol,
  the data contract, both Core bundle digests and the selfhost digest beside the
  unchanged v1 fields. `SHA256SUMS` now covers eight payloads, the draft carries
  ten assets, and the bundle jobs run in dry runs too (#547).
- On a first managed launch without a dictionary, Core advertises only
  structural checks. Dictionary requests return HTTP 503 until data is ready.
  Importing a dictionary restores the available features without a restart.
  The standalone executable lists the forwarded commands in `--help` and
  reads its source commit from the adjacent bundle manifest when no override
  is set (#549).
- Both standalone bundles include the dependency needed to build a dictionary
  offline from previously downloaded game data. Release checks now build a
  sample dictionary, look up a term and start managed Core from each extracted
  archive (#550). See the [standalone guide](https://github.com/My-Denia/WuwaTerm/blob/v0.29.0/docs/standalone-core.md)
  for download, verification and setup.

### Release Preparation

- Bump the package to `0.29.0` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`. `contracts/products.json` keeps the snapshot it
  records now (Core `v0.28.0`, Web `v0.17.0`, Windows `v0.20.0`, Telegram
  `v0.14.0`) until this release and the products published around it are
  recorded with their assets, image digests and consumer pins in a follow-up
  snapshot PR.
- Upgrading from `v0.28.0` needs only a runtime update
  (`deploy/vps-update.sh --runtime-only`, with or without
  `--prebuilt-image`): the terms database stays at schema 3, the pinned game
  data and the knowledge builder contract are unchanged, and both databases
  carry over. The `/v1` additions are additive - `official-term-collisions-v1`
  and the managed-only `/v1/local/*` surface, which a normal deployment does
  not mount - and the API version stays `v1`, so the recorded consumers Web
  `v0.17.0`, Windows `v0.20.0` and Telegram `v0.14.0` remain compatible. The
  Windows desktop product is released separately: this Core release prepares
  the Core side it can run and does not claim a Windows GUI update.
- The standalone Core bundles are the `wuwaterm-core` runtime, and
  `wuwaterm-selfhost-<version>.tar.gz` is the installer's own input set
  (`deploy/setup.sh` plus its Compose, env and pin files), not a replacement
  for a source clone for the build and verification commands. Neither carries
  a terms database, TextMap files or game data. For offline lookup, supply an
  existing terms database or build one with `wuwaterm-core build-db`.
  Desktop clients can import a prebuilt database
  through the managed API. To build a database from source with Python,
  install `wuwaterm[build]` for the required `pypinyin` dependency.

## 0.28.0 - 2026-12-15

- Records the published Core `v0.25.0`–`v0.27.0`, Web `v0.14.0`–`v0.15.0`,
  Windows `v0.17.0`–`v0.18.0` and Telegram `v0.13.0` releases with their
  assets, SHA-256 values, image digests, CI runs and production adoption in
  `contracts/products.json` and the product docs, archives the displaced
  records, moves the Web and Windows consumer pins to Web `v0.15.0`
  (`24b82fba`) and Windows `v0.18.0` (`860147fd`) with
  `contracts/ci-source-epochs.json` in step, records the terms database
  schema 3 (`localized-terms-v1`) and manuscript formats v6/v7, and aligns the
  `deploy/setup.sh` installer defaults (#535).
- `deploy/setup.sh` installs a `--web-package` archive atomically instead of
  deleting `state-web/package` before the new bundle is validated: it extracts
  into a staging directory beside the installed package, runs the bundle,
  manifest and prefix checks there, and only then swaps it in with a rename,
  restoring the previous package when the swap fails and keeping it until the
  Web process answers. A truncated archive or a bundle built for another
  prefix therefore no longer leaves the host without a working Web package, a
  `--web-package` archive kept inside the old package directory survives the
  swap, and `tests/test_setup_script.py` covers the broken, wrong-prefix and
  successful replacements. `docs/self-hosting.md` and the project rules
  describe the installed Web package and the standalone Telegram delivery side
  as they are (#536).
- The WASM text-kernel bindings gain cached handles on top of the unchanged
  stateless endpoints: a consistency-review session (`wasm_lqa_open`,
  `wasm_lqa_scan_handle`, `wasm_lqa_plan_handle`, `wasm_lqa_free`) that keeps one
  parsed snapshot and analysis, and a structured-format document
  (`wasm_formats_open`, `wasm_formats_export_handle`,
  `wasm_formats_reconfigure_csv_handle`, `wasm_formats_free`) that keeps one
  SRT/CSV/TSV/JSON parse. `lqa_scan_v1` accepts an optional
  `include_anchor_renderings` flag that returns the conflicting display
  renderings already observed by the scan, and `lqa_plan_v1` accepts
  `omit_expected_target`. Handle tables are 1-based, generation-tagged (a
  freed handle stays rejected after its slot is reused), capped at 16 live
  slots for sessions and documents, and explicitly freed. The pre-existing
  automaton table keeps its behavior except for a new 64-slot cap in place of
  unbounded growth. Kernel version stays `0.3.0`: the change is additive and
  leaves every golden output and PyO3 export identical (#537).
- `GET /v1/terms/localized` gains an optional `match=exact|candidates`
  parameter and the `localized-terms-candidates-v1` capability. The default
  stays the exact answer with its unchanged body; `candidates` adds
  normalized prefix and substring matches, ordered exact, prefix, contains
  and deduplicated by meaning, without any schema change (ADR 0028, #538).
- The shared Rust text kernel gains `subtitle-qa-v1`
  (`formats_srt_qa_v1`, JS `formatsSrtQa`) and `proofsheet-export-v1`
  (`formats_export_proofsheet_v1`, JS `formatsExportProofsheet`) on both PyO3 and
  WASM, plus the cached `wasm_formats_srt_qa_handle` /
  `wasm_formats_export_proofsheet_handle` on the existing 16-slot
  `wasm_formats_*` table. The QA pass reports timing, CPS, line-width,
  blank-line, empty-target and structure-check markup findings against an
  explicit `cjk_standard` / `latin_standard` / `cjk_strict` / `latin_strict` /
  `custom` preset; it never measures an untranslated cue against its source, and
  every limit can be overridden or switched off. The proofsheet exports the
  12-column SubRip cue sheet or the 5-column slot sheet through the shared RFC
  4180 formatter with reviewer notes, inline `qa_flags` and spreadsheet formula
  neutralization. The Rust workspace and the PyO3 wheel move to `0.4.0`, the
  five existing format endpoints keep their signatures and golden outputs, and
  `contracts/structured-formats-v1/qa_cases.json` carries the new vectors for
  Rust, Node.js and Python (#539).

### Release Preparation

- Bump the package to `0.28.0` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`. `contracts/products.json` keeps the snapshot it
  records now (Core `v0.27.0`, Web `v0.15.0`, Windows `v0.18.0`) until this
  release and the Web and Windows releases published after it are recorded
  with their assets, image digests and consumer pins in a follow-up snapshot
  PR.
- Upgrading from `v0.27.0` needs only a runtime update
  (`deploy/vps-update.sh --runtime-only`, with or without
  `--prebuilt-image`): the terms database stays at schema 3, the pinned game
  data and the knowledge builder contract are unchanged, and this release's
  work is additive — the `subtitle-qa-v1` and `proofsheet-export-v1` kernel
  endpoints, cached WASM handles, the `localized-terms-candidates-v1`
  `match=candidates` answer and the atomic Web package install — so both
  databases carry over. The Rust workspace and the PyO3 wheel move from
  `0.3.0` to `0.4.0`, so this release publishes the wasm bundle and the
  `cp311-abi3` native wheel built from kernel `0.4.0`.

## 0.27.0 - 2026-12-14

- The document anchor's established-rendering extraction delegates to the
  shared Rust `document-anchor-extract-v1` kernel instead of a second Python
  implementation, so Core and the WASM client run one copy of the rules
  (#532).
- Official Japanese and Korean term surfaces join the dictionary (`localized-terms-v1`). The terms database moves to schema 3 with a side table, `term_localizations`, so the existing `terms` row shape, its indexes and every reader of it stay unchanged; a schema-2 database still serves Chinese/English and only withholds the localized capability. `GET /v1/terms/localized?q=...&source_lang=zh|en|ja|ko[&limit=5]` answers exact cross-language matches with `{zh, en, ja, ko, category}` per match (`null` for a language the source does not localize), and the capability is advertised only when the mounted database actually carries readable localized data. The builder loads Japanese and Korean one language at a time, filtered to the text keys the Chinese/English extraction produced, and cleans rich-text markup with the same `clean_source_text`/`normalize_text` path. `terms_db_revision` is unchanged by localizations; a separate `localized_terms_revision` metadata key covers them. Core's review basis, the companion knowledge binding and personal translation memory stay valid across the schema upgrade; the `.wuwaterm` segment caches of the Web and Windows clients also key on the dictionary `schema_version`, so they re-review once. `verify_db.py` gains `--require-localized-terms` (foreign keys, revision, JA/KO coverage) and `--allow-legacy-schema`, and the runtime updater accepts both table sets (ADR 0027, #533).

### Release Preparation

- Bump the package to `0.27.0` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`. `contracts/products.json` keeps Core's recorded
  published snapshot at `v0.24.0` until the published releases and this one
  are recorded with their assets and image digests in a follow-up snapshot PR.
- The terms database moves from schema 2 to schema 3, so this release needs
  more than a runtime update to serve everything it adds. A
  `--runtime-only` update (`deploy/vps-update.sh --runtime-only`, with or
  without `--prebuilt-image`) still accepts the existing schema-2 `terms.db`
  and keeps Chinese/English working, but `localized-terms-v1` and
  `GET /v1/terms/localized` need a `terms.db` rebuilt by the `0.27.0` builder
  and a full data deployment. The knowledge builder contract and
  `knowledge.db` are unchanged, and the Rust kernel stays at `0.3.0`, so the
  published native wheel and wasm bundle are built from the same kernel.
  Client `.wuwaterm` segment caches record the dictionary `schema_version`,
  so the Web and Windows clients re-review once after the upgrade.

## 0.26.0 - 2026-12-14

- The shared Rust text kernel gains the lossless `structured-formats-v1`
  engine for SRT, CSV/TSV and key-value JSON. SubRip keeps the BOM, per-line
  mixed terminators, timing suffixes and trailing gaps, fails closed on
  translated blank lines, and reports per-cue timing, line and CPS metrics.
  The RFC 4180 reader records byte ranges and physical line numbers, keeps
  ragged rows, blank lines and untouched cell quoting verbatim, supports
  column detection and switching, and fails closed when a partial target
  alignment cannot be represented. The iterative bounded-depth JSON
  scanner splices only translatable string literals and preserves numbers,
  key order, indentation and unchanged escapes. Half-open slot validation
  and FIPS 180-4 SHA-256 digests support the `.wuwaterm` v6 envelope. PyO3
  and WASM expose the same five JSON endpoints and advertise their
  capabilities, and `contracts/structured-formats-v1/` holds the spec and
  81 golden cases (43 parse, 23 export, 5 slot-validation, 7 RFC 4180
  parse, 3 RFC 4180 format) run from Rust, Python and Node.js tests (#529).

- Document anchors and consistency review are shared across PyO3 and
  WASM: `anchor_extract_v1_json`, `lqa_scan_v1_json` and `lqa_plan_v1_json`
  (JS `anchorExtract`, `lqaScan`, `lqaPlan`) add batch anchor extraction, a
  zero-LLM directional consistency scan and read-only patch planning. The
  scan groups variants per source, reports official-source collisions and
  term drifts, and judges `do_not_translate` against the original source
  only, so a note holding a former translation cannot establish
  compliance. Planning recomputes local evidence and skips ambiguous,
  protected, overlapping, incomplete or known official conflicts, returning
  the expected target and a half-open Unicode scalar slice for client
  revalidation; it never writes the draft. The Rust workspace and the PyO3
  wheel both move to `0.3.0`, and `contracts/consistency-lqa-v1/` holds the
  shared ABI spec with 18 LQA and 3 anchor cases run in Rust, Python and
  Node.js (#530).

### Release Preparation

- Bump the package to `0.26.0` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`. `contracts/products.json` keeps Core's recorded
  published snapshot at `v0.24.0` until the published `v0.25.0` and this
  release are recorded with their assets and image digests in a follow-up
  snapshot PR.
- This is a backwards-compatible minor release: the kernel additions are
  new modules, endpoints and capabilities, and no Core application source
  changes. Upgrading from `v0.25.0` needs only a runtime update
  (`deploy/vps-update.sh --runtime-only`, with or without
  `--prebuilt-image`): the pinned game data, the knowledge builder contract
  and the database schema are unchanged, so existing `terms.db` and
  `knowledge.db` carry over. The release publishes the `wasm-bundle` and
  the `cp311-abi3` native wheel built from kernel `0.3.0`.

## 0.25.0 - 2026-12-14

- Record the published Core `v0.24.0`, Web `v0.13.0`, Telegram `v0.13.0`
  and Windows `v0.16.0` releases with their assets, SHA-256 values, image
  digests, CI runs and production adoption in `contracts/products.json` and
  the product docs, archive the displaced records, advance the Web, Telegram
  and Windows contract pins, and align the `deploy/setup.sh` defaults (#520).

- A runtime-only update refuses a `knowledge.db` whose builder identity is
  stale. The shared identity reader verifies `kb_builder_version` and
  `kb_feature_fingerprint` against the current builder contract and reports
  `knowledge_database_builder_drift` with the old and new identity plus the
  coordinated-rebuild step, instead of admitting a same-revision artifact an
  older builder produced; the idempotent path keeps that code distinct, and
  the container KB probe verifies the identity the host admitted so a
  rollback image still checks the bound artifact. `docs/privacy-and-llm.md`
  now documents `user-memory-context-v1` exactly (#521).

- Add the language-agnostic `established-renderings-v1` contract fixture, and
  extend `scripts/summarize_runtime_metrics.py` with a channel funnel
  (incoming updates, skips by reason, deliveries, delivery and LLM failures,
  peak pending) counted from logged stage/reason events. An optional
  `--channel-samples` JSONL file contributes line and valid-record counts
  only; sample text and identifiers never reach the output (#522).

- The document anchor keeps lowercase connectors inside annotated Latin
  names, so `City of Echoes（回音城）` contributes the whole name instead of
  its tail word, and strips sentence-initial function words before validating
  a strict Title Case name (#523).

- The post-verify repair now lists each Layer-1 defect with its span text and
  the kernel's exact excess (`number_unexpected: the number 「5」 appears 1 time
  more in the draft than in the source`) instead of a bare rule id, and keeps
  one entry per finding. A retry is accepted only on a strict defect decrease
  that does not increase any Layer-1 rule's count, so fixing one of two
  repeated numbers is now a measurable improvement and a worsened retry is
  still reverted. Repeated term defects of one surface are deduplicated
  (#524).

- A short English surface that is also the head of a longer official term
  keeps its own official senses in the prompt: when `Forte` stands alone beside
  `Forte Circuit = 共鸣回路`, the prompt says
  `Forte (alone)=共鸣能力 / 共鸣天赋 / 技能` and, for trusted official pairs
  only, that the longer term applies only as the full phrase. Caller text
  (knowledge candidates, glossary entries, document-anchor renderings) can
  trigger the guard but is never echoed; every prompt without the bare word
  stays byte-identical (#524).

- Long documents keep one dominant register. `detect_document_register`
  aggregates one vote per segment (with `general` abstaining) and the
  long-text path lets a segment with no strong local signal inherit it, while
  a segment with its own evidence keeps it. Adjacent segments no longer flip
  between `general` and `dialogue`/`guide`/`announcement`; a single-segment
  request is unchanged (#525).

- Established renderings can no longer outrank official terminology. A
  rendering whose source collides with the segment's official surfaces is
  stripped before the document-anchor prompt, through the same collision gate
  user termbase references pass; that gate now also folds whitespace and
  bounded English plurals (`Forte  Circuit`, `Yinlins`). Routine official
  surfaces never enter the anchor at all: they are dropped from the carried
  renderings, while context-sensitive official pairs still correct an
  earlier harvest that first-wins would have kept. The anchor wording states
  that established renderings are the manuscript's own non-official wording
  with the lowest authority. A prompt without established renderings keeps
  its bytes (#525).

- A long manuscript keeps its chapter, not just its last heading. The document
  anchor accepts `section_path`, a three-level heading breadcrumb inside the
  same 280-scalar base budget, and the long-text pipeline maintains it from one
  heading stack fed as segments finish, so a chapter name survives long after
  `ANCHOR_SEGMENT_WINDOW` has moved past it. A request that sends no breadcrumb
  renders the previous prompt bytes; a request that carries no `document_anchor`
  at all keeps its previous cache key too. See
  [ADR 0026](docs/adr/0026-long-document-ledger-anchor.md) (#526).

- Established renderings now say who stands behind them. Each pair carries an
  optional `authority` (`human` for a rendering a translator confirmed, `auto`
  for one earlier model output established, which is the default and what every
  pair sent before this field meant). The prompt lists the two groups apart:
  confirmed renderings are followed unless the meaning differs, tentative ones
  are to be verified against context and official terms. One source has one
  rendering -- a `human` entry replaces an `auto` entry instead of standing
  beside it -- and the anchor cap rises from 6 to 12 pairs. Old `v0.24.0` request
  bodies remain valid and keep their meaning: a pair with no authority is
  `auto`. A prompt that carries no renderings is byte-identical to before
  (#526).

- The anchor can carry character profiles: at most 6 entries of `name`,
  `rendering`, `pronoun` (`he`/`she`/`it`/`they`/unstated) and a form of address,
  at most 180 scalars between them, so a person keeps their pronoun and their
  register across chapters. A profile's rendering is stripped when it collides
  with the segment's official surfaces, through the same gate established
  renderings and user termbase entries pass; the pronoun and the address stay,
  and a card left with nothing but a name is dropped instead of rendered. The
  total anchor budget rises from 420 to 720 scalars, the base budget is
  unchanged, and the normalized cache key covers every new field (#526).

- `GET /v1/capabilities` lists `long-doc-ledger-v1` when a model is configured,
  beside `user-memory-context-v1`. Core cannot put a third "auto, corroborated"
  tier on the wire, so a harvest that recurs across finished segments is
  recorded as a cap-survival tier instead: when 12 slots must be chosen, a name
  that recurs beats a one-off guess that is not in this segment (#526).

- The stale-builder warning names every drifted field with its actual and
  expected value. `kb_builder_identity_mismatches` is the single comparison
  the reader and the warning share, so a changed alias digest or schema is
  reported as `kb_feature_fingerprint` drift even when `kb_builder_version`
  still matches, and an equal field is never printed as drift (#527).

### Release Preparation

- Bump the package to `0.25.0` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`. `contracts/products.json` keeps Core's recorded
  published snapshot at `v0.24.0` until this release is published and its
  assets and image digests are recorded in a follow-up snapshot PR.
- Upgrading from `v0.24.0` needs only a runtime update
  (`deploy/vps-update.sh --runtime-only`, with or without
  `--prebuilt-image`): the pinned game data, the knowledge builder contract
  (`kb_builder_version` and its feature fingerprint) and the database schema
  are unchanged, so existing `terms.db` and `knowledge.db` carry over. The
  `long-doc-ledger-v1` capability and the widened document anchor are
  additive: a `v0.24.0` request body keeps its meaning and a prompt without
  the new fields keeps its bytes.

## 0.24.0 - 2026-12-14

- Retire the `research/rust-text-kernel/` prototype (kept in Git history)
  and the `prefer_native` parameter. The shared `crates/` workspace is the
  only text kernel, `require_native_module()` fails closed without the
  compiled extension, and no caller can request a pure-Python fallback
  (#512).

- Share the lock-repair execution between paragraph and placeholder repair:
  `_execute_lock_repair` owns the cancellation check, corrective-call budget
  gate and consumption, remaining-time timeout, repair thinking mode, model
  call, non-blank check and lock restore, while each repair keeps its own
  trigger, prompt constraint, frozen `attempt_kind`, restore step and
  acceptance check. Move the knowledge-query result projection into
  `wuwaterm.knowledge_runtime.project_knowledge_query_result` (re-exported
  through `wuwaterm.application`), so the API layer validates the shared
  projection instead of owning it; `/v1/knowledge/query` responses and the
  OpenAPI schema are unchanged (#513).

- Record the published Core `v0.23.1`, Telegram `v0.12.0` and Windows
  `v0.15.0` releases with their assets, SHA-256 values, image digests, CI
  runs and production adoption in `contracts/products.json` and the product
  docs, archive the displaced records, advance the Windows and Telegram
  contract pins, and align the `deploy/setup.sh` defaults (#514).

- Add the `user-memory-context-v1` capability: `TranslationContext` accepts
  at most three bounded read-only memory references (400 scalars per side)
  that render as non-binding style examples, never enter terminology
  admission or locks, never trigger a model skip, and leave official game
  terms in strict precedence. `fetch_pinned_source_http()` accepts an
  `on_progress` callback reporting completed files, total files and
  downloaded bytes (#515).

- Retire the historical bundled-client CI compatibility layer. `ci.yml` no
  longer runs the product-owned Windows recipe or branches on a source epoch,
  `contracts/ci-source-epochs.json` keeps only the current Web and Windows
  consumer pins, and `scripts/ci_source_epoch.py` / `scripts/verify_ci_source.py`
  admit only sources carrying those pins with the retired Telegram package
  shape. The release receipt (schema 3) still binds the exact source, trusted
  control revision, config digest and every selected job. Remove the unused
  `BackendName` alias and `TermScanner.backend` property (#516).

- Adopt the `G4` translation policy as the production default after the
  2026-12-14 same-thinking evaluation on real channel posts and long
  manuscripts: `en->zh` now defaults to thinking `disabled` like `zh->en`,
  and `build_translator` enables all-soft `en->zh` term guidance plus the
  deterministic post-verify repair. `WUWATERM_TRANSLATION_EN_ZH_SOFT_ALL=off`
  and `WUWATERM_TRANSLATION_POST_VERIFY_REPAIR=off` remain one-step rollback
  switches, retired after one stable minor release with no online missed-term
  rollback. The evaluation record is
  `docs/eval/same-model-g4-channel-and-long-20261214.md`; it also withdraws
  the single prompt-ratio veto of the 2026-12-13 ablation (#517).
- The post-verify checker no longer treats a finding whose candidates are all
  `speaker` rows as a missing body term, so a speaker label can no longer
  rewrite a correct resonator name in the draft (#517).
- Protected `zh->en` translation restores one space where English words meet
  across an opaque structure (`</b>The` -> `</b> The`), without adding spaces
  before punctuation or after opening punctuation; structure bytes are still
  never interpreted (#517).

- Carry verified renderings from finished long-text segments into later
  document anchors, route prompts by a zero-call text register
  (`announcement`, `guide`, `dialogue`, `general`), tag only ambiguous
  knowledge candidates with their KB senses, and fill the 3.8.0 curated
  abbreviations. The knowledge builder also drops `RoleInfo` nicknames that
  collide with another entity's canonical name, and the document anchor
  harvests bracketed and quoted renderings only on positive proper-name
  evidence (#518).

### Release Preparation

- Bump the package to `0.24.0` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`. `contracts/products.json` keeps Core's recorded
  published snapshot at `v0.23.1` until this release is published and its
  assets and image digests are recorded in a follow-up snapshot PR.
- Upgrading from `v0.23.1` needs only a runtime update
  (`deploy/vps-update.sh --runtime-only`, with or without
  `--prebuilt-image`) for the translation logic and the new
  `user-memory-context-v1` protocol. Applying #518's five 3.8.0 character
  abbreviations and the `RoleInfo` nickname collision cleanup needs a full
  update that rebuilds `knowledge.db`; `terms.db` carries over.

## 0.23.1 - 2026-12-13

- Protected translation now restores locked terms before the paragraph
  regroup check, as the plain path does, and internal `__WUWA_TERM_...__` /
  `__WUWA_HTML_...__` placeholders count as one scalar in the line-length
  heuristic. A short line carrying a lock or markup token no longer reads
  as several lines long and refuses a blank-line regrouping that the same
  visible lines accept. `ProtectedText` structure validation is unchanged
  and still fails closed after regrouping (#508).

- `translate_protected_async` spends the segment's one corrective call on
  the same bounded lock-placeholder repair as `translate_async` (same
  segment budget, named offending tokens, guard, timeout and cancellation
  checks; the frozen `/v1` attempt-kind enum is unchanged), and an
  HTML-mode request that carries locks now says so in one mandatory-syntax
  sentence naming both token kinds. Requests without locks keep their
  previous prompt bytes (#508).

- Test trim: the repository documentation-link test scans the tree once
  instead of twice, and shipped-tree architecture assertions that
  re-ran a single `check_architecture_boundaries.py` boundary already
  covered by the script's own CI run (plus two copies of the same
  review-import scan) are deleted; the synthetic-tree tests of the
  guard's detection logic remain (#508).

- Record the published Core `v0.23.0` release and its production adoption
  in `contracts/products.json` and the product and release docs, including
  the Telegram `v0.11.0` production deployment and the public Web Sites
  deployment, and refresh the supported-release and release-checklist
  metadata (#509).

- Converge the retired `hybrid_rag_available` switch: remove the
  always-off internal switch while keeping the `hybrid-rag-v1` rejection
  unchanged, correct the same-model ablation attribution, rewrite the
  API description for independent clients, and update the ADR 0024
  client status note (#510).

### Release Preparation

- Bump the package to `0.23.1` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`. `contracts/products.json` keeps Core's
  recorded published snapshot at `v0.23.0` until this release is
  published and its assets and image digests are recorded in a follow-up
  snapshot PR.
- Upgrading from `v0.23.0` needs only a runtime update: the pinned game
  data, the term builder's term set and the database schema are
  unchanged by #508 through #510, so existing `terms.db` and
  `knowledge.db` carry over.

## 0.23.0 - 2026-12-13

- The WASM text-kernel build no longer embeds host build paths: both the
  kernel and release workflows build the `wasm32` module with
  `--remap-path-prefix` for the Cargo home, the workspace and `HOME`
  (ordered so the most specific prefix wins), then scan the built
  `.wasm` bytes and fail the job if any of those paths survive.
  The `wasm-contracts` job also uploads the verified module as an
  artifact for downstream consumers (#494).

- Delete the stale single-repo audit snapshot `docs/repo-audit.md`,
  replaced by `docs/products.md` and `contracts/products.json` after the
  multi-repo split, and remove deploy/release tests that re-asserted a
  contract already covered at another layer, restoring the unique fault
  guards the trim review found (live container KB probe, defective-KB
  matrix, stop-failure ordering, runtime lock contention, builder
  entrypoint forwarding) (#495).

- One implementation for the deterministic text paths. The duplicate
  pure-Python structure-check, segmentation, text-span, CJK-gating,
  term-matching and review-scan paths are retired (#496, #497):
  `structural_checks`, `segmentation`, `text_spans`, `cjk_span`,
  `term_matching` and `review` now delegate unconditionally to the Rust
  `wuwaterm_text_kernel` through `wuwaterm.native_kernel`, the Python
  `native_gate` and the `benchmark_rust_adoption.py` comparison script
  are deleted, and a missing extension (or `prefer_native=False`) raises
  `RuntimeError` instead of falling back to Python. The builder image
  bundles the native kernel wheel alongside the runtime image (#497).

- Align the Web deployment policy in `AGENTS.md` and the product docs with
  the shared owner rules: deploying the owner's own services, including
  the public Web site when a valid deployment channel and credentials
  exist, is default work rather than a separate approval gate; deleting
  production data, credentials, spending, force-push and history rewrite
  remain owner decisions. Correct the stale statement that production
  runs only a locally built runtime image: `v0.22.0` is deployed from the
  prebuilt GHCR runtime image, and local builds remain supported (#498).

- Runtime-only deployments can pass `--prebuilt-image` to
  `deploy/vps-update.sh`: the image is pulled when absent or cached at
  another revision, refused unless its OCI revision label and the
  native-kernel `SOURCE_COMMIT` both name the target commit, probed on
  the resolved immutable image id, and tagged as the canonical
  `wuwaterm-runtime:<commit>` ref before the unchanged activation
  transaction; without the flag the local build path is unchanged.
  Telegram bundles may now report `wuwaterm-text-kernel` as a third
  probed distribution when it is sealed as a dependency wheel, verified
  like any installed distribution, while two-package bundles verify
  exactly as before and a kernel listing without the sealed wheel still
  fails (#499).

- Add a live same-model paired evaluation on the frozen 48-sample
  dataset: direct `deepseek-v4.1-flash` translation versus the WuwaTerm
  pipeline on `v0.22.0` under matched `temperature=0` and reasoning
  settings, recorded under `docs/eval/` (#500).

- Sync the consumer records to the published Web `v0.11.0`, Windows
  `v0.14.0` and Telegram `v0.11.0` releases with exact tag commits,
  trees, asset sizes, SHA-256 values and CI runs; advance the Web and
  Windows contract pins, the CI source epochs, the Telegram pin and the
  `deploy/setup.sh` defaults, keeping the record honest that Telegram
  `v0.11.0` is published while production still runs `v0.10.0` (#501).

- Explicit LLM runtime configuration and a zero-Git source fetch. A
  frozen `LlmRuntimeConfig` (with `api_key` excluded from `repr`) can be
  injected through transport, plan, cache, sentence, semantic review and
  application without mutating environment variables, preserving the
  environment-variable fallback when omitted and unifying timeout
  precedence (per-request config, then explicit caller timeout, then
  bound config, then default). `ARIKATSU_REQUIRED_SOURCE_FILES` is the
  single-source 33-file manifest; `fetch_pinned_source_http()` downloads
  it over HTTPS only, with redirect and path-traversal validation, a
  per-file byte ceiling, streamed writes into a private staging tree,
  incremental SHA-256 feeding the `.wuwaterm-source.json` provenance, and
  refusal to overwrite Git checkouts, symlinks or unmanaged directories,
  so the builders and source inspection can build from an HTTP-fetched
  or explicit `source_commit` directory with no Git CLI (#502, #503).
  On Windows, the builder closes the target SQLite handle before
  `os.replace` (avoiding `WinError 32`) while preserving the POSIX
  exclusive-lock-through-replace invariant (#502).

- Locked-placeholder repair: an `en->zh` answer that loses or duplicates
  a `__WUWA_TERM_...__` token still fails closed in
  `LockedSentence.restore()`, but `translate_async` now spends the
  segment's one corrective call on a bounded retry naming the exact
  wrong tokens; the original `LLMTranslationError` is kept when the
  budget is gone, the guard refuses, or the retry also fails. The frozen
  `prompt-references-v1` wire enum still reports `paragraph_repair`,
  while `request_trace` and runtime metrics keep their own independent
  `placeholder_repair` counter (#504).

- Long-document anchors and dead-branch retirement:
  `extract_document_anchor` no longer counts capitalized English
  function words as entities, so ordinary prose does not rank `The`
  above real names; a multi-segment long plain text now derives an
  anchor per segment when the caller supplied none, while a
  single-segment request still injects nothing and keeps its prompt
  bytes. Core keeps only the prompt-side termbase contract
  (`UserGlossaryReference`, `select_prompt_references`, the render-time
  bounds); `parse_termbase`, `TermbaseEntry` and `TermbaseError` are
  gone because every client parses its own local file. The `zh->en`
  `auto` thinking branch and `RequestPolicy.zh_en_auto_thinking` are
  retired (`auto` now warns and falls back to `disabled`); `en->zh`
  `auto` and every explicit thinking mode remain (#504).

- Pull-request CI is routed by changed paths: documentation-only changes
  get the docs/hygiene and relative-link gate, product metadata the
  release-manifest gate, a consumer pin its contract plus the metadata
  gate, and `pyproject.toml`, `.github/`, the receipt policy and the
  public API or shared protocol modules the full consumer-contract set;
  anything unrecognised, an unreadable or empty diff, and every push or
  `workflow_dispatch` keeps the full set, and the `routed-checks`
  summary fails a pull request when a selected job did not succeed
  (#505).

- Translation prompts are smaller and conditional. One shared task
  sentence replaces the duplicated per-direction wording, the lock
  placeholder protocol is emitted only when a request actually carries
  locks, reference lines omit a category that adds nothing when a surface
  has one official target, and companion-KB entries render as
  `source=target` lines. Identity references (`Changli = Changli`) and
  scoped snippets that cut through an inline tag are no longer rendered,
  and translation prompts admit companion-KB entries only at
  `exact_surface`/`exact_alias`, keeping `partial_surface` and 1-hop
  `graph_neighbor` candidates out while `/v1/knowledge/query` keeps every
  tier. `prompt-references-v1` still carries the full ADR 0025 record
  for every rendered item (#506).
- `SentenceTranslator` gains two opt-in switches. `en_zh_soft_all`
  demotes every `en->zh` lock to a contextual reference, so official terms
  reach the model as compact text instead of opaque placeholders.
  `post_verify_repair` runs a deterministic post-check (`review-v2` plus
  Layer-1 structure checks) and at most one minimal corrective call, kept
  only when it strictly reduces the defects without adding a Layer-1
  error. The frozen `attempt_kind` wire enum is unchanged: the corrective
  call reports `paragraph_repair`, and `request_trace` keeps an
  independent `post_verify_repair` counter (#506).
- Add the G1-G4 same-model ablation record over the same frozen 48
  samples (`docs/eval/same-model-ablation-deepseek-v4.1-flash-20261213.md`)
  and the harness switches that drive it, measuring prompt compression
  with exact-only knowledge, all-soft `en->zh` guidance, post-verify
  repair and each `en->zh` thinking mode against the #500 paired
  baseline (#506).

### Release Preparation

- Upgrading from `v0.22.0` needs only a runtime update
  (`deploy/vps-update.sh --runtime-only`, with or without
  `--prebuilt-image`): the pinned game data (`arikatsu` `a96f6c6e`,
  `3.8.0` / `3.8.9` / `9436312`), the term builder's term set and the
  database schema are unchanged, so existing `terms.db` and
  `knowledge.db` carry over. The runtime and builder images install the
  native kernel wheel, which is now required with no pure-Python
  fallback; a plain source install needs the `wuwaterm-text-kernel`
  wheel built or installed alongside Core.
- Bump the package to `0.23.0` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`; the regenerated OpenAPI document differs from
  the `0.22.0` one only in `info.version`. `contracts/products.json`
  keeps Core's recorded published snapshot at `v0.22.0` until this
  release is published and its assets and image digests are recorded in
  a follow-up snapshot PR, which `scripts/check_release_manifest.py`
  allows.
- Telegram `0.11.0`'s accepted Core version range (`>=0.22.0,<1.0` in
  its `pyproject.toml`, as recorded in `contracts/products.json`)
  includes `0.23.0`; its `core-lock.json` still pins the published Core
  `0.22.0` wheel until WuwaTerm-Telegram moves its lock.

## 0.22.0 - 2026-12-13

- Review-v2 without alignments now also maps term mentions when the target's
  paragraph count differs only because the model added or dropped blank lines
  over the same non-empty lines (the pair the translation path regroups);
  regions are offsets into the submitted target. Any other paragraph-count
  mismatch still maps nothing (#468).
- The matcher label moves to `wuwaterm-cjk-matcher-v12` (`MATCHER_REVISION =
  475dd2ad239dccf54cd676ad630532911ff7870ed0852d2b2ceff2ae10c17be3`) with the
  `v11` matcher inputs, because the same review request can now give a
  different report: stored `v11` resolution contexts and saved manuscript
  segment results go stale and are re-reviewed, and translation cache keys
  change with the revision (#468).

- Remove two dead `RequestPolicy` switches, `paragraph_regroup_enabled` and
  `paragraph_repair_enabled`: no production path ever set either to false, so
  the regroup and repair paths now always run when their other conditions hold
  (repair still needs a translation context). Their entries leave the policy
  identity payload, so **identity hashes change**: `policy_sha256` and the
  in-memory translation cache keys are recomputed.
  Nothing persisted is keyed by them, so a deploy needs no migration.
  `_paragraph_pairing` also stops returning
  its guarded source ranges, which no caller read; review behaviour is
  unchanged (#470).

- Pin ten official TextMap labels in `CORE_TERM_KEYS` that the BinData
  specs do not register, so names come from the game rather than a model
  guess: the four enemy difficulty classes, 共鸣效率 / Energy Regen, 新联邦 /
  New Federation, 寒尽觉春生 / Thawborn Renewal, 梦构狐像 / Dream Fox Statue,
  衍世千瓣 / Thousandfold Petals and 回音频段 / Waveband (previously read as
  the substring 回音). Upgrading needs a full update that rebuilds `terms.db`
  and `knowledge.db`, not `--runtime-only` (#471).

- Generic speaker labels are split by use: review-v2 no longer asserts any
  label from the curated `_GENERIC_SPEAKER_LABELS` list (`视界`, `主角`,
  `公告`), while translation references withhold only its system/interface
  subset (`公告`, `终端`, `视界`) through
  `generic_speaker_system_label_sources`. A surface is withheld only when
  every dictionary record for it is a `speaker` row; a speaker name that is
  also an ordinary word (`伤痕` = Scar, `白莲` = Baizhi) keeps its reference
  and a role label keeps its soft reference. Exact whole-input lookup and
  the plain-text speaker-prefix rewrite are unchanged; the no-model path no
  longer substitutes the three system/interface labels locally, and an HTML
  label line such as `视界：` loses its hint. The matcher label moves to
  `wuwaterm-cjk-matcher-v15`
  (`MATCHER_REVISION = 0134022f03002ef1092e0650968a03ab9a779d90509dfbec80c9a5baf2da2aca`)
  with the `v12` inputs, together with the middle-dot spellings below, so
  cached translations, stored `v12` resolution contexts and saved manuscript
  results go stale (#473).

- Middle-dot spellings and a lowercase leading article no longer miss in term
  matching. The pure NFKC spelling keeps matching, and a surface that stores
  `·` also matches the same string written with `・` or halfwidth `･`, once
  for the raw surface and once for its NFKC spelling; plain translation,
  protected HTML translation and review-v2's source side all read those
  spellings, each admitted on its own. Review also accepts `the Black Shores`
  for an official `The Black Shores`. The submitted text is never rewritten
  and exclusion and ambiguity rules are unchanged (#474).

- Remove dead `OperationIdentity` / `operation_identity()` (and its `sentence`
  re-export), plus the `TranslationPlan`/`TranslationRequestSpec` fields that
  only fed it: they only served the offline evaluation scripts retired in #415
  and had no production caller; `RequestIdentity` and the translation cache key
  carry the production identity now (#475).

- Restore and enable the shared Rust text kernel after #417 retired it with
  the No-Go vector RAG stack: `crates/`, `wuwaterm.native_kernel`,
  `scripts/benchmark_rust_adoption.py` and its tests, the `Rust Text Kernel`
  workflow and its maintainer doc. Admission gates (word boundaries, plurals,
  single-character names, the pinned CJK lexicon) run in Rust through
  `wuwaterm.native_gate`; `lookup` builds the matcher from the runtime
  snapshot, so translation locking and sentence preparation use it. Review
  scans mentions with the same Rust `TermAutomaton`, resolving its payloads
  by the pattern order the scanner reports instead of keeping a second
  Python Aho-Corasick trie; its term decisions stay in Python, and the
  Python automaton remains the fallback when the extension is absent or
  disabled.
  The runtime image installs the wheel and `WUWATERM_DISABLE_NATIVE_KERNEL=1`
  turns it off; environments without a wheel keep the pure-Python fallback.
  The Rust digit predicate accepts the running Python's `str.isdigit()` delta
  instead of disabling the native path on Python 3.11 (Unicode 14.0.0), and
  the Python Aho-Corasick fallback is the shared
  `term_matching.AhoCorasickAutomaton` (#477).

- The knowledge database is on by default: an unset
  `WUWATERM_API_KNOWLEDGE_DB_PATH` resolves beside `terms.db` in the API
  settings and to `data/knowledge.db` in `deploy/setup.sh`, so a fresh
  install builds and verifies the companion database right after the
  dictionary. An explicit empty or `off`/`none`/`disabled` value keeps the
  previous dictionary-only choice of existing `.env` files, and a missing
  or revision-mismatched file keeps the existing degradation to
  dictionary-only mode (#479).
- In a terminal, `deploy/setup.sh` offers provider presets or
  dictionary-only mode when the model settings are empty, reads the API
  key with echo off and writes it atomically to the mode-0600 `.env`
  without printing it, and after `/readyz` runs an offline authenticated
  self-check with first lookup and translation examples;
  `--non-interactive` and non-terminal stdin keep the previous fail-closed
  behaviour. The historical tag compatibility record moves from
  `README.md` to `docs/support-matrix.md` (#479).

- Add an offline harness that compares direct model translation with the
  wuwaterm pipeline over a frozen dataset, enforcing reasoning parity, a
  knowledge-base guard, gzip-safe loading and a neutral dry run (#480).

- Adopt `aho-corasick`, `fst` and `memchr` in the Rust text kernel, add
  batch FFI entry points and gap pairing, and slim the kernel CI (#481).

- Remove duplicate dictionary scans from term preparation and review: the
  dictionary snapshot indexes its one-character CJK subset once, paragraph
  and delta lookups are binary searches, review memoizes qualified
  occurrences and maps alignments and sentences with bisect, and review and
  term matching share one sorted occupancy structure. Every selection key,
  boundary rule, fallback and containment decision is preserved (#482).

- Build native wheels with maturin and the WASM bundle with Cargo. Reuse
  the verified Linux wheel in image jobs to avoid recompiling the native
  extension. Every payload is covered by `SHA256SUMS` and
  `release-manifest.json`; the full Unicode parity traversal runs only on
  the 3.12 CI leg and the benchmark only on workflow dispatch (#483).

- Wire the batch `ReviewScanner` and `select_spans_batch` FFI paths into
  Core and stop `ReviewIndex` from building a second Aho-Corasick
  automaton (#484).

- Port structure check v1 to Rust with PyO3 bindings and WASM batch APIs,
  unifying the Unicode word and NFKC overrides and matching 28-digit
  Chinese decimals (#485).

- Consolidate on `scripts/benchmark_rust_adoption.py` as the single
  benchmark entry point: isolated cold-import and AC-build RSS, first-call
  and warm p50/p95 rows for segment, gated select, term preparation,
  structure check, review-v2 and the combined request, plus a pure-Python
  negative control that asserts zero native dispatch.
  `scripts/benchmark_core_perf.py` is deleted as fully superseded (#486).

- Drive the benchmark's review-v2 arm from an in-memory `ReviewSnapshot`
  with a pinned synthetic revision, so the lightweight PyO3 runner needs
  neither SQLite nor pypinyin and warm iterations measure review work
  instead of a re-hash (#487).

- Rust text kernel CI now triggers on the coupled sources
  (`structural_checks.py`, `term_preparation.py`, `application.py`), gates
  every full-plane Unicode traversal behind `WUWATERM_FULL_UNICODE_SWEEP`
  on the 3.12 leg only, and trims the release workflow tests to executed
  behaviour while keeping semantic writer-gate checks (#488).

- Split `structure_check.rs` into focused submodules and shrink the WASM
  release: an optimized `[profile.release]` (opt-level `s`, LTO, one
  codegen unit, strip), regex without unused Unicode property tables, one
  linear-time markup parser and shared cursor, boundary and rounding
  helpers (#489).

- Ship one cp311-abi3 native wheel per platform (PyO3 `abi3-py311`)
  covering Python 3.11-3.14 instead of three wheels, so release assets go
  from eight files to seven, and add a Core CI native-wheel job that the
  pytest, locked-runtime and contract jobs install and verify before
  running (#490).

- `deploy/setup.sh` no longer overwrites an operator's model endpoint or
  model when only the API key is missing, writes values containing `$` or
  `#` as single-quoted `.env` literals so Docker Compose stops interpolating
  them, and reads `.env` through one parser that strips outer quotes, an
  unquoted trailing comment and an optional `export ` prefix everywhere. The
  retired `--telegram-dir` checkout-prep mode is removed: `--with-telegram`
  orchestrates standalone WuwaTerm-Telegram, whose own repository owns its
  database copy and `.env` (#491).

### Release Preparation

- Upgrading from `v0.21.0` needs a full update that rebuilds `terms.db` and
  `knowledge.db` (`deploy/vps-update.sh` without `--runtime-only`): the term
  builder pins ten more official TextMap labels (#471), which an existing
  database does not contain, and no schema change accompanies it. Deployments
  whose databases already include #471 can use `--runtime-only`.
- Bump the package to `0.22.0` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`; the regenerated OpenAPI document differs from the
  `0.21.0` one only in `info.version`. `contracts/products.json` keeps
  Core's recorded published snapshot at `v0.21.0` until this release is
  published and its assets and image digests are recorded in a follow-up
  snapshot PR, which `scripts/check_release_manifest.py` allows.
- Telegram `0.10.0`'s accepted Core version range
  (`wuwaterm>=0.16.0,<1.0` in its `pyproject.toml`) includes `0.22.0`; its
  `core-lock.json` still pins the published Core `0.20.0` wheel until
  WuwaTerm-Telegram moves its lock.

## 0.21.0 - 2026-12-11

- Paragraph regroup now also covers plain translation without a `context`
  and the protected (HTML) path: when the model adds or drops blank lines
  but keeps every non-empty line (same non-empty line count, nested
  paragraph cuts), the answer's lines are regrouped into the source's
  paragraphs, so a source single newline the model turned into a blank
  line comes back as a single newline. The protected path regroups the
  placeholder form before structure is restored; structures are what the
  adapter supplies (Telegram: tags and entities), so text inside a
  `<pre>` block counts as ordinary lines. The source's blank lines
  between paragraphs are kept as-is (not the indentation or trailing
  spaces around them), so consecutive blank lines in a protected source
  are not collapsed. An answer whose line count differs
  is returned unchanged, and neither path gets a repair retry (no extra
  model call) (#464).
- Plain translation now sends paragraph blank lines to the model instead of
  folding them away before the request: `normalize_prose_text` keeps a single
  blank line between paragraphs (collapsing longer runs), so non-context
  zh-en and en-zh translations can retain the source paragraph structure.
  `SentenceTranslator.prepare_text_keeping_paragraphs` is removed; both
  paths prepare text the same way. `wuwaterm.normalize.strip_telegram_wrapper_noise`
  now keeps paragraph blank lines by default as well, so
  `keep_paragraphs=False` and `keep_paragraphs=True` return the same text; the
  keyword stays accepted for existing adapter calls (#461).
- Remove the dead synchronous translation path (`SentenceTranslator.translate`,
  `SentenceTranslator.translate_protected`, `SentenceTranslator._call_llm_sync`,
  and `application.translate_request`), switch `wuwaterm lookup` /
  `wuwaterm sentence` CLI fallbacks to `asyncio.run(...)` over
  `translate_async`, and advance `contracts/telegram-ref.txt` to
  `2c55657e262107b8a6134bccb82da211635555b6` (after Telegram PR #63 dropped
  its unused `translate_request` probe) (#457).
- Record Telegram `0.10.0` in `contracts/products.json` and advance
  `contracts/telegram-ref.txt` to
  `8a6432c85b5bb7dab23268a55040ae962d7eb594`: the image now defaults
  `WUWATERM_STATE_DIR=/app/state` (Core `setup.sh --with-telegram` already
  writes that value and mounts it), the accepted Core version range is defined
  only in Telegram's `pyproject.toml` (#462).
- Move the installer defaults and the Web/Windows consumer contract pins to the
  published client releases (#458, #459, #462): `deploy/setup.sh` now installs
  Telegram `v0.10.0` (was `v0.8.0`, `v0.9.0` in between) and Web `v0.10.0` (was
  `v0.9.2`) and names Windows `v0.13.0` (was `v0.11.0`, `v0.12.0` in between) in
  pairing instructions, taking each from `contracts/products.json`;
  `contracts/web-ref.txt` pins Web `v0.10.0`
  (`ba9337e998ec8a78f32ba3911f88b832665c710b`) and `contracts/windows-ref.txt`
  pins Windows `v0.13.0` (`d1e0f52825d24cd3f97c495b08d4a3e44ac27010`).

### Release Preparation

- Upgrading from `v0.20.0` needs only a runtime update
  (`deploy/vps-update.sh --runtime-only`): since `v0.20.0` the `src/` changes
  touch only the translation paths, with no builder, pinned-data or schema
  change, so both databases carry over unchanged.
- Bump the package to `0.21.0` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`; the regenerated OpenAPI document differs from
  the `0.20.0` one only in `info.version`. The minor bump carries the
  two removals above (`prepare_text_keeping_paragraphs` and the dead
  synchronous translation path): callers still on those entry points move
  to the async paths. `contracts/products.json` keeps Core's recorded
  published snapshot at `v0.20.0` until this release is published and
  its assets and image digests are recorded in a follow-up snapshot PR,
  which `scripts/check_release_manifest.py` allows.
- Telegram `0.10.0`'s accepted Core version range
  (`wuwaterm>=0.16.0,<1.0` in its `pyproject.toml`) includes `0.21.0`;
  its `core-lock.json` still pins the published Core `0.20.0` wheel until
  WuwaTerm-Telegram moves its lock.

## 0.20.0 - 2026-12-09

### Upgrade Guidance

- **Full update required from `v0.19.0`:** rebuild both databases from this
  checkout (`wuwaterm build-db` and `wuwaterm build-kb`, both `--atomic`, as
  [docs/data-refresh.md](docs/data-refresh.md) describes) and run
  `deploy/vps-update.sh` without `--runtime-only`, which keeps the old databases
  against the new code. This release changes both: the term builder imports nine
  more official BinData tables and 1,461 more rows (#438), and `knowledge.db`
  records `kb_builder_version` `2` with a `kb_feature_fingerprint` (#437) and
  indexes leading two-character CJK stems (#435). An older `knowledge.db` still
  opens — the runtime logs one sanitized warning naming the stale builder
  metadata and keeps serving it, because the companion base is optional — but it
  lacks the stems, the disambiguation fixes and the fingerprint.
- The updater the previous entry names, `deploy/product-update.sh`, is retired
  here (#416). `deploy/vps-update.sh` with its `--runtime-only`,
  `--recover-full` and `--recover-runtime` modes is the whole update surface.

### Official Term Tables

- Import nine more official WutheringData `3.8.0` BinData tables into `terms.db`
  (#438): `element_info/elementinfo.json`, `influence/country.json`,
  `influence/influence.json`, `role/roletag.json`,
  `monster_Info/monsterinfo.json`, `activity/activity.json`,
  `achievement/achievementgroup.json`, `quest_chapter/questchapter.json` and
  `QuestTree/questtreechapter.json` — 1,461 rows in total (7, 5, 4, 39, 309,
  784, 37, 264 and 12). A table whose row titles are ordinary English words
  cannot be imported whole without hard-locking them, so the six non-core tables
  are graded reference-only through `REFERENCE_ONLY_BIN_SOURCE_FILES`: context
  for the model, never a lock, and never displacing an established pair.
  `3.8.0`'s placeholder rows are filtered out (`Id` `0`, quest chapter `999`,
  `QuestTree_Chapter_Hide`), and an `influence.json` row reads its bilingual
  name from the `Influence_{id}_Title` text key because its own `Title` is
  empty.

### Dictionary Lookup And Fuzzy Matching

- Stop plain English words from being answered by pinyin fuzzy matching (#427):
  `hp`, `cd`, `st`, `lb` and their kind no longer reach a Chinese term through
  an initials row, because pinyin-initials matching now needs six letters.
- Restore the consonant-only initials style that gate removed (#432): a
  vowel-free query of three or more letters is admitted again (`gmz` → 共鸣者,
  `sh` → 声骸 at 92.0 `pinyin-abbrev`), while a two-letter vowel-free query is
  admitted only for the initial clusters `sh`, `zh` and `ch`, since every other
  consonant pair is an ordinary English abbreviation or unit. The admitted
  three-letter family keeps its known cost (`css` → 常世身), and
  `fuzzy_dictionary_answer` still refuses `pinyin-abbrev`, so the cost is a
  disappointing lookup, never a wrong translation.
- Serve an exact hit from an immutable per-snapshot surface index (#444) instead
  of a SQLite round trip that held the service lock, and stop building the
  `_ScoringRow` structure `DictionarySnapshot` carried for every row (12,026
  rows × three frozensets and three `Counter`s, 8-15 MiB resident). Freshness
  still comes from the snapshot's `PRAGMA data_version` and stat validation,
  `FuzzyIndex` answers the fuzzy path, and `src/wuwaterm/lookup.py` loses 251
  lines.
- Reuse the cached Aho-Corasick index in review-v1 (#426), and cut the work per
  call in review-v2, the snapshot cache, `FuzzyIndex` and the knowledge FTS
  batching (#413).

### Case-Relaxed English Term Recall

- `en->zh` sentence translation now hands the model the official pair for an
  official English term the sentence spells in lowercase or in the plural,
  instead of leaving it in `in_db_not_matched`. A new
  `term_matching.soft_casing_reference_index` indexes each established row's own
  English surface by case-folded spelling plus the bounded plural from
  `english_plural` (`Echo` covers `echoes`, `Waveplate` covers `waveplates`,
  `Tacet Field` covers `tacet fields`); a request looks up the word sequences
  its own text contains, so the runtime Aho-Corasick matcher is neither doubled
  nor rebuilt and the added work follows the words in the text. Every hit is a
  reference (`origin="dictionary_soft_casing"`, `reason="soft_casing"`) and
  never a placeholder, and it must pass the natural-paragraph gate the derived
  soft casing already uses: a non-derived official dictionary span, or a curated
  Wuthering Waves domain marker (`resonator`, `tacet`, `sonata`,
  `Wuthering Waves`, …) in the same paragraph. A relaxed spelling never
  qualifies its own paragraph, so `Her voice was just an echo.`, `The sound
  echoed across the valley.`, `A single star appeared above the horizon.` and
  `A quiet old man sat by the fire.` keep the prompt they carried before, while
  `Jinhsi needs more echoes.` and `Equip this echo to your resonator and spend
  waveplates.` gain the reference. Exact spellings keep their existing decision
  (an exact `Echo` may still lock), `zh->en` never consults the index, and both
  free-text exclusion keys still apply.

### Mixed-Script Translation Naturalness

- Replace the bare "Return Chinese only." ban on the `en->zh` prompt path with
  an explicit naturalness instruction (#440): natural Simplified Chinese
  register for the prose, while standard technical, platform, hardware and
  gaming shorthand (`Android`, `iOS`, `PC`, `RAM`, `FPS`, `DPS`, `CD`, `S0R1`,
  `3+1`) survives untranslated. The `zh->en` system prompt bytes, the context
  rules and the fidelity instruction are unchanged, and the new
  `en_zh_soft_reference_categories` policy field is empty (off) by default, so
  the default policy payload, `zh->en` hashes and default locks stay put.

### Knowledge Base And Prose Recall

- Drop gloss and single-word Latin `partial_surface` hits from prose
  translation (#429): a lone capitalized word no longer pulls an entity into a
  paragraph's references unless the paragraph itself supports it.
- Index the leading two characters of proper-name entities as `kb_short_ngrams`
  rows (#435), so a two-character fragment of a resonator, weapon, monster,
  area, country, sonata fetter or term name still reaches the entity it belongs
  to. Only a normalized CJK name of at least three characters produces a stem,
  and only when the leading two characters are neither an ordinary Chinese word
  nor an existing surface.
- Disambiguate weapon subtypes for one-hop neighbours and let an anchored exact
  hit win its span (#437): a `weapon_passive` no longer fans out to sibling
  weapons of a different subtype, and an unanchored `partial_surface` sibling on
  a span an anchored exact hit already won is suppressed, so the accuracy gate's
  forbidden-entity set stays empty on the `amb-12`, `amb-15` and `amb-21` cases
  across the standalone, prompt-admission and prose paths.
- Write `kb_builder_version` `2` and `kb_feature_fingerprint` into `kb_metadata`
  (#437) — a canonical SHA-256 over the schema version, the builder version and
  the packaged `curated_aliases.json` — and verify it strictly in
  `scripts/verify_knowledge_db.py`, which keeps `--allow-legacy-builder` for
  offline inspection of a pre-`2` artifact. The runtime warns once on a stale or
  drifted artifact instead of refusing it.
- Give each thread its own read-only handle on `knowledge.db` with refcounted
  teardown (#449), so concurrent `/v1/knowledge/query` and `/v1/translations`
  stop queueing on one lock and one connection, an in-flight session survives a
  reload, and a finished thread's descriptor is released.
- Split the FTS5 phrase budget fairly between the CJK and the Latin probe family
  (#449): charging every phrase in insertion order let the 3-grams of a long
  mixed-script paragraph fill the budget before a single Latin word was probed,
  so one weapon or skill name inside an 1,800-character CJK wall recalled
  nothing. Each family now keeps half the budget before the other's overflow is
  served, each FTS5 branch is ranked and truncated in SQL (one best row per
  entity, `LIMIT per_probe_limit` entities) with the entity-type filter joined
  in the same statement, and probe and span extraction moves to
  `src/wuwaterm/knowledge_probes.py`, a pure matching module that opens no file
  and imports no `sqlite3`.

### Structure Checks And Attribution

- Ignore the client's `<SapTag=…>` pluralization wrappers (#436): the
  English-only tags no longer look like an untranslated placeholder, and their
  arguments are masked before number extraction.
- Stop `SOL-3` from reading as an attached signed number (#436): only the stat
  abbreviations `ATK`, `DEF`, `HP`, `DMG`, `CRIT`, `RES` and `SPD` count as an
  attached sign, and a capitalized non-stat hyphenated code without an attached
  unit is excuse-only. `CLAUSE_END_RE` in `text_spans.py` becomes decimal- and
  thousands-safe, and `attribution_candidates.py` and `skill_references.py`
  reuse `BUILD_RE`, `CUS_TEMPLATE_RE` and `SAP_TAG_RE` instead of keeping
  copies.

### Semantic Review Determinism

- Add opt-in `targeted_triggers_v1` behind
  `WUWATERM_SEMANTIC_REVIEW_TARGETED_TRIGGERS` (off by default, #443): with it
  on, four linear-time, ReDoS-safe triggers gate the pair before any model call
  — a pair with no trigger returns `complete` and costs none — and then, after
  `_place()`, the Layer 2 output is filtered against the `allowed_categories`
  those triggers selected. `quantity_change` survives only where
  `detect_attribution_candidates` admits it, and a `term_sense` on a span
  review-v2 already verified as an unambiguous official rendering outside the
  homograph surfaces is suppressed. Default full mode is unchanged: it applies
  no post-filtering and never reads the Layer 1 numeric warnings.
  `/v1/semantic-reviews` keeps its wire schema.

### API Route Modules

- Split `src/wuwaterm_api/app.py` (2,422 lines) into the modules its content
  actually had: the endpoints move to `src/wuwaterm_api/routes/` — `system`
  (`/healthz`, `/readyz`, `/v1/auth/status`, and the operator-gated
  `GET /metrics`), `dictionary` (terms, meta, dictionary identity, capabilities
  and `knowledge/query`), `translate` (`/v1/translations`) and `review`
  (`/v1/reviews`, `/v1/reviews/targets`, `/v1/reviews/repair-preview`,
  `/v1/semantic-reviews`, `/v1/structure-checks`) — while the guards they depend
  on move to `src/wuwaterm_api/dependencies.py` and the sanitized request record
  to `src/wuwaterm_api/request_record.py`. `app.py` (849 lines) is now the app
  factory, the middleware stack, the error envelope's handlers, the OpenAPI
  client limits and the route mounting, and it imports the routers rather than
  declaring them. Every path, method, tag, scope, rate limit, error code,
  response header, log field and timeout semantic is unchanged: the regenerated
  `docs/api/openapi.json` is byte-identical and the architecture boundary guard
  stays green. `create_app`, the `wuwaterm_api.app:create_app` entry point and
  the middleware classes keep their import paths; callers that imported a wire
  model through `wuwaterm_api.app` import it from `wuwaterm_api.schemas`, which
  is where it is defined. `scripts/check_package_artifacts.py` now also requires
  the seven new files (`dependencies.py`, `request_record.py`,
  `routes/__init__.py` and the four route modules) in both artifacts.

### Targeted Review And Repair Preview

- Add two deterministic, stateless review endpoints for ADR 0024 stages 2, 4
  and 5, both listing themselves in `GET /v1/capabilities` and both calling no
  model: `POST /v1/reviews/targets` (`targeted-review-v1`) returns the 1-64
  submitted segments that need a second look, ordered by `priority`, with the
  reasons that fired (`structure`, `numeric_attribution`, `negation_polarity`,
  `term_ambiguity`, `extreme_length_ratio`) and no entry for a clean segment;
  `POST /v1/reviews/repair-preview` (`targeted-repair-v1`) applies one bounded
  edit (`target_span` of at most 200 scalars plus a replacement of at most 240)
  to one segment in memory and reports `term_effect`, the Layer 1 rules the edit
  resolves and introduces, whether a number-attribution candidate is gone and
  `safe_to_apply`, the last true only when the edit introduces no rule and
  removes no verified official match. A span that does not describe the
  submitted target is refused with `invalid_request` (422) instead of editing
  the wrong characters. Both reuse the shipped readers
  (`check_segment_structure`, review-v2 behind one `_SnapshotOnce` dictionary
  snapshot, `evaluate_targeted_triggers`, `detect_attribution_candidates`,
  `term_effect`) rather than re-deriving any of them, and neither changes
  `/v1/reviews`, `/v1/structure-checks` or `/v1/semantic-reviews`: the published
  OpenAPI document gains two paths, their schemas and the two capability names,
  and no existing path or schema changes shape.

### API Throughput

- Remember a credential this process already verified (#412) in a bounded
  256-entry LRU keyed by `(device_id, salt, token_hash,
  hmac.digest(pepper, secret))` with a per-instance pepper, so repeat
  authentication skips `scrypt` without retaining a plaintext secret or a key
  that could be replayed as one. Measured on one host: repeat `authenticate`
  22.2 ms → 0.14 ms p50, `GET /v1/meta` end to end 22.9 ms → 2.0 ms p50. The
  stored row is still read on every request and its live `revoked_at` still
  decides, so an out-of-process `device revoke` takes effect immediately; a
  rejected credential is never remembered and still pays the full derivation.

### Full-Data Update Recovery

- `full_update.py recover` (`--recover-full`) no longer strands a host on a
  record it cannot clear. When the pointer already names the target commit but
  the observed new binding is incomplete — the api surface is not serving the
  target image, for instance because it crashed after publication — recovery now
  restores the recorded previous binding it still owns, instead of reporting
  `full_recovery_unresolved` while every deployment mode keeps refusing, and
  only when the record still owns a verifiable previous binding — the old
  manifest must carry the recorded database preimage, and a surface the record
  left stopped is never stopped on its behalf. It also reads the record's
  `phase`: a target pointer before `published` is a binding this transaction
  never published and is refused instead of silently rolled back, while the old
  pointer under any phase stays recoverable because a dropped pointer and an
  interrupted restart both leave it there.
- A writer killed mid-promotion leaves SQLite `-wal`/`-shm`/`-journal` sidecars
  beside the live database. `live_file_state` now classifies the base file's
  recorded preimage instead of calling the path unknown, and recovery discards
  those sidecars before restoring, so the replayed-log corruption the old
  refusal was protecting against cannot happen — the sidecars go only once every
  managed surface is proven stopped, and never through a symlinked sidecar. A
  stop that cannot be confirmed keeps them and the database untouched, and a
  binding is not certified over a path that still has one.
- Remove `scripts/validate_state_file.py` with the migration step that was its
  only production caller, together with `tests/test_validate_state_file.py` and
  the two validator tests in `tests/test_deploy_scripts.py`. The state files
  themselves stay unsupported runtime data that hygiene and package audits keep
  rejecting.
- `prepare` discards candidate databases an interrupted earlier run built but
  never recorded, which otherwise leak a full database copy per kill, and never
  touches the candidate it validates or the hash-named backups recovery restores.
- Remove the retired inline bot's `chat_settings.json` / `channel_replies.json`
  migration step from `deploy/vps-update.sh`. Core has shipped no bot service
  since `v0.17.0` and the runtime it starts reads neither file; pre-`state/`
  hosts keep `docs/deployment.md`'s historical `v0.16.0` procedure.

### Readiness And Retry Signals

- The companion knowledge base no longer withdraws itself for the life of the
  process after one failed query. A failed artifact is held back for a cooldown
  (5 s, doubling per consecutive failure, capped at 60 s) and then retried, and
  the degraded/recovered transitions are each logged once instead of the
  previous one-way latch that only a restart could clear. A genuinely broken
  file is still not re-validated on every request.
- `GET /readyz` now reports one literal per dependency (`dictionary`,
  `devices`, `knowledge`) and answers `503` when the terminology database **or**
  the credential store is unreadable; previously it could answer `ready` while
  every authenticated request was already failing with the store unavailable.
  The optional knowledge base is reported (`ok` / `degraded` /
  `unconfigured`) without gating, and the body still carries no path, SQL or
  credential detail. `GET /metrics` keeps the dictionary probe it already
  exported.
- A `429` now says which budget refused it in `X-WuwaTerm-Rate-Limit-Cause`
  (`device-window` for the per-device sliding window, `auth-capacity` for the
  admission bound on credential verification) and carries `Retry-After` in
  seconds read from that window when one exists. No limit, message, status or
  admit/deny decision changed. The headers are additive and stay out of the
  hash-frozen `/v1/reviews` snapshot subset; `docs/architecture.md` describes
  them.

### Deployment And Release Tooling

- Retire the component B-stack transaction engine (#416):
  `deploy/product-update.sh`, `docs/component-runtime.md`,
  `scripts/product_manifest.py` and the 27 `scripts/component_*.py` modules go
  with their 22 test and fixture files. The A-stack updater
  (`deploy/vps-update.sh`, `runtime_update.py`, `full_update.py`,
  `deployment_manifest.py`, `deployment_admission.py`),
  `scripts/component_artifact.py` (which the standalone Telegram release and
  `deploy/build-delivery.sh` consume), `scripts/install_probe.py` and every
  installer path stay, and admission keeps its fail-closed checks for a retired
  marker and an unresolved completed-artifact attempt.
- Retire offline capsule recovery, `migrate-layout.sh` and the pre-`v0.18` shims
  (#423), keeping a `v0.19` runtime journal readable.
- Split `scripts/component_artifact.py` (2,949 lines) into
  `scripts/_oci_archive.py` and `scripts/_docker_socket.py` (#445) with every
  public entry point and re-export unchanged, so the OCI reader, the Engine
  socket protocol and the artifact state machine can be read and tested apart;
  every import route resolves one `ArtifactError`, and the `scripts/` import
  graph stays acyclic.
- Drill a real `SIGKILL` full update (#453): a dispatch-only `recovery_drill`
  job in `selfhost-smoke.yml` builds the runtime image, installs a release the
  way `deploy/setup.sh` does, kills the cutover at the `published` and
  `promoted` windows — no poll, no sleep, no timer, because the cutover process
  kills itself right after the step it just completed — and recovers it with
  `sh <release>/deploy/vps-update.sh --recover-full`. Each run asserts the
  previous image and a `200` from `/readyz`, the restored database hash and
  commit pointer, and no journal, candidate, staging temp or leftover container.
  It never runs on a pull request, and a dispatch at a ref that predates the
  drill skips with a notice.

### Compatibility And Dependencies

- Restore `safe_text_len` and `safe_error_type` in
  `src/wuwaterm/logging_utils.py` (#450): the pinned standalone Telegram adapter
  imports both, and the new consumer contract job (#448) caught their removal
  before a release could.
- Bump the runtime and tooling set (#384): `httpx` `0.29.0`, `anyio` `4.16.0`,
  `fastapi` `0.165.1`, `uvicorn` `0.55.0`, `PyYAML` `6.0.4` and `ruff` `0.17.6`.

### Offline Evaluation Harness Retirement

- Remove the historical offline evaluation harnesses and the tests that only
  exercised them: the H3 protocol tools (`scripts/eval_h3.py`,
  `scripts/eval_h3_corpus.py`, `scripts/eval_h3_export.py`,
  `scripts/eval_h3_tree_diff.py`), the usability, p2 translation-quality,
  semantic-review and structure-measurement harnesses
  (`scripts/eval_usability.py`, `scripts/eval_p2_translation_quality.py`,
  `scripts/eval_semantic.py`, `scripts/eval_structure_checks.py`), and
  `scripts/build_q7_eval_manifest.py` and
  `scripts/verify_paragraph_regroup.py`, together with
  `tests/test_eval_h3.py`, `tests/test_eval_h3_corpus.py`,
  `tests/test_eval_h3_tree_diff.py`, `tests/test_eval_usability.py`,
  `tests/test_eval_p2_translation_quality.py`, `tests/test_eval_semantic.py`,
  `tests/test_eval_structure_checks.py`,
  `tests/test_build_q7_eval_manifest.py` and the synthetic `h3-corpus` fixture
  directory. These were offline research tools whose studies concluded; no
  runtime module, API route or versioned contract imported them. Unchanged: the
  contract generators `scripts/build_segmentation_fixtures.py` and
  `scripts/build_semantic_review_fixtures.py`, `scripts/benchmark_core_perf.py`
  and `contracts/**`. The removed code and its documentation stay in git
  history at `v0.19.0` and earlier.
- `docs/eval/` keeps its records and gains an index that marks which harnesses
  are retired and what shipped from the retired research
  (`wuwaterm.structural_checks`, `wuwaterm.attribution_candidates`) — including
  the two frozen fixtures the accepted ADRs cite.

### Dead Code Removal

- Retire two subsystems with no production caller, following the same-PR rule
  that code, switches, configuration and files nothing calls go with the tests
  and documentation that only exist for them. The Rust text kernel (`crates/`,
  `src/wuwaterm/native_kernel.py`, `scripts/benchmark_rust_adoption.py`,
  `tests/test_native_kernel.py`, `tests/test_benchmark_rust_adoption.py`,
  `.github/workflows/rust-text-kernel.yml`, `docs/rust-text-kernel.md`) went
  because `native_kernel` was never imported from `src/` and never entered
  `deploy/Dockerfile` or the `pyproject.toml` build; the `hybrid-rag-v1`
  vector stack (`src/wuwaterm/retrieval_vector.py`,
  `scripts/build_knowledge_vectors.py`, `scripts/eval_rag_offline.py`,
  `tests/test_retrieval_vector.py`, `tests/test_eval_rag_offline.py`,
  `.github/workflows/rag-offline-bench.yml`, and the `rag-onnx` / `rag-vec`
  extras) went because MY-559 ruled the dense channel **No-Go** and `app.py`
  hardcodes `hybrid_rag_available=False`. The `hybrid-rag-v1` capability
  string, `POST /v1/knowledge/query` and every `/v1` behaviour are unchanged.
  The dated reports under `docs/benchmarks/` and `docs/eval/` keep their
  measurements and now say which files they described.
- Remove the retired `scripts/deploy_smoke.py` and the test-only hooks nothing
  in `src/` called (#441, #446): the wrappers in `llm_transport.py`,
  `provider_capabilities.py` and `logging_utils.py` go with the tests that were
  their only caller, `termbase.py` drops `match_user_glossary` — ADR 0021 now
  records that it had no production caller — and `docs/client-ui-redesign.md`
  retires with the in-process web layer it described.
- Deduplicate the source and script layers (#414, #418, #420): one cache
  replay/store pair, one retrieval-mode refusal and one protected-failure
  wrapper replace the copies both `application.py` entry points carried, one
  pipeline skeleton serves the core modules, and one updater and shell-helper
  set serves `scripts/` and `deploy/`. No public symbol or wire field changes,
  and the frozen prompt bytes and the OpenAPI document stay byte-identical.

### CI And Test Infrastructure

- Core CI gains an `API to Telegram contract` job, the third consumer contract
  next to the Web and Windows ones. `My-Denia/WuwaTerm-Telegram` imports
  `wuwaterm` in-process, so the job installs this source tree and runs that
  pinned revision's own `verify_core_compatibility()` probe plus an import of
  every one of its modules, instead of a second copy of the symbol list that
  could drift from the check the adapter runs at start-up. The checkout follows
  `contracts/telegram-ref.txt`, the adapter's Telegram client library is the one
  its own `requirements.lock` names, and the pin is not a bound receipt field:
  a source older than the pin finishes the job without the checkout and keeps
  the receipt it always produced. The job is a selected job for post-split
  sources, so `scripts/ci_source_epoch.py` and `scripts/verify_ci_source.py`
  accept a policy that selects two contract jobs while still verifying receipts
  recorded before this change.
- Core CI no longer runs the same gate five times or every test on one core. The
  static gates (hygiene, architecture, API contract, release manifest, ruff,
  mypy) and the deployment subprocess tests now share one job per workflow
  instead of one gate run per matrix leg, and the matrix legs run the rest of
  the suite with `pytest-xdist` (`-n auto --dist loadfile`). Both selections are
  new flags on the existing entry point
  (`python scripts/validate.py --parallel`, `--suite fast|deploy`) rather than a
  second command list, and the Python 3.11 leg now installs the locked
  resolution, so the `--cov` floor rides on the same dependencies the runtime
  image ships. In the suite itself, the `sample_db` fixture builds its database
  once per process and hands each test a copy
  instead of rebuilding it 989 times, and the credential KDF runs with a cheap
  work factor for the session while `tests/test_api.py` keeps asserting the
  production `SCRYPT_N` of 2**14 that was read before the suite lowered it. The
  `deploy_subprocess` marker is applied by module in `tests/conftest.py`, so the
  deployment tests cannot drift out of the selection they belong to. Two
  wall-clock assertions that measured the runner rather than the code now
  measure what they claim: the adversarial-pair linearity test compares the
  cost at full length against the same pair at half length (a quadratic rescan
  costs four times as much, a linear pass about two), and the guarded-paragraph
  budget measures CPU time instead of elapsed time on a loaded machine.
- The product and core test modules stop carrying private copies of the same
  fixture builders and request stanzas (#419-#425): the shared kit lives in
  `tests/conftest.py`, the deployment stubs in `tests/_deploy_harness.py`, and
  the ops, release and CI cases are parametrized over one harness. No test
  function is removed and no assertion is relaxed; the frozen prompt-byte and
  review snapshots stay byte-identical.

### Release Preparation

- Bump the package to `0.20.0` in `pyproject.toml`, `uv.lock` and
  `docs/api/openapi.json`; the regenerated OpenAPI document differs from the
  `0.19.0` one only in `info.version`. `contracts/products.json` keeps Core's
  recorded published snapshot at `v0.19.0` until this release is published and
  its assets and image digests are recorded in a follow-up snapshot PR, which
  `scripts/check_release_manifest.py` allows.
- `scripts/check_package_artifacts.py` and its test fixture now also require
  `wuwaterm/knowledge_probes.py` in both artifacts (#449), so a packaging change
  that drops the module fails the gate instead of shipping a wheel whose
  `knowledge_db` cannot import itself.

## 0.19.0 - 2026-12-07

### Upgrade Guidance

- **Full update required from `v0.18.0`:** upgrading from `v0.18.0` to
  `v0.19.0` requires a full update (`deploy/product-update.sh` with freshly
  built `terms.db` and `knowledge.db` candidates, rather than `--runtime-only`)
  because the pinned WutheringData source moved from `3.7.0` to `3.8.0` and both
  databases have to be rebuilt from it. A `--runtime-only` update keeps the old
  databases against the new code.

### Pinned Upstream Data

- Bump the pinned WutheringData source to `3.8.0` (`a96f6c6e`, resource
  `3.8.9`, changelist `9436312`) in `src/wuwaterm/constants.py`, and refresh the
  documented refresh checks and data guide (景燃 -> Jingran stays
  single-valued in both directions on the new candidate) (#402). A full rebuild
  of the pinned data yields `terms.db` with 12,026 entries and `knowledge.db`
  with 3,111 entities, and all 414 curated aliases in
  `src/wuwaterm/curated_aliases.json` still apply against the new revision
  (414 of 414).

### Reliability, Caching & Observability

- Retry bounded transient model failures in `src/wuwaterm/llm_transport.py`
  (#401): `502`/`503`/`504`, a `429` that is not a quota decision, and
  connection or protocol drops are retried up to
  `WUWATERM_API_LLM_MAX_TRANSIENT_RETRIES` times (default `2` in the HTTP API,
  `0` in the Core library; range `0`–`3`), each attempt inside the request
  deadline and the shared budget, while a quota `429` keeps the budget notice
  and is not retried. The shared `httpx` client now keeps connections alive for
  `60` s instead of reconnecting per call.
- Add a bounded in-memory LRU+TTL cache for repeated successful translations
  (`src/wuwaterm/translation_cache.py`, #405), configured by
  `WUWATERM_API_TRANSLATION_CACHE_MAX_ENTRIES` (default `256`, `0` disables,
  maximum `2048`) and `WUWATERM_API_TRANSLATION_CACHE_TTL_SECONDS` (default
  `1800`): never more than 4 MiB in total or 256 KiB for one entry, never
  written to disk, and dropped on process restart. A changed source text,
  dictionary revision or prompt template misses instead of serving a stale
  translation, and `/metrics` reports the hit/miss/eviction counters.
- Add `GET /metrics` (#408): a zero-dependency Prometheus 0.0.4 text body
  rendered from counters the process already keeps, off unless
  `WUWATERM_API_METRICS_ENABLED` is on. When on, it answers only a loopback
  scraper (`127.0.0.0/8`, `::1` or the IPv4-mapped form) that carries none of
  the six proxy forwarding headers (`X-Forwarded-For`, `X-Forwarded-Proto`,
  `X-Forwarded-Host`, `Forwarded`, `X-Real-IP`, `X-WuwaTerm-Edge`), and it needs
  no device credential. The route is excluded from `docs/api/openapi.json`, and
  an unrecognized switch value refuses to serve instead of silently staying
  off. `deploy/docker-compose.yml` gains a `/healthz` liveness probe and
  bounded `json-file` rotation at `10m` × `3` files.

### Deployment, Backup & Release Tooling

- Hot-backup `state-api/devices.db` before the service switch of both full and
  `--runtime-only` deployments and keep the newest five snapshots in
  `state-api/backups` (`0700` directory, `0600` files), pruned by
  `deploy/backup-retention.sh` after commit and never restored by a deployment
  rollback (#404). A host that cannot read the root-owned database falls back
  to a container-side SQLite backup.
- Recognise Docker 29's lower-case `no such object` answer for a missing
  container and image in the updater and installer, so a host whose legacy
  `wuwaterm-bot` container was already removed reports absence instead of an
  unreadable state and refuses a valid upgrade (#399). A missing image is
  matched the same way in build isolation (#409). A permission, daemon or
  connection failure still reaches the same refusal as before.
- Write `releases/rN/.release-commit` and the release git `exclude` beside their
  targets and rename them into place, refuse an existing marker that is not a
  regular file holding the checkout's `HEAD`, and complete an exclude list
  instead of trusting its first line (#400). A list whose last line had no
  newline no longer swallows the next pattern (`/data/.release-commit`).
- Split the `dual-db` Docker acceptance shard into two parallel shards (#407):
  `dual-db-lifecycle` (lifecycle and crash kb-only suites) and `dual-db-degrade`
  (install/keep/degrade), each with its own 15-minute budget, so a shard that
  ran 887.73 s against a 900 s cap stops cancelling its third suite.

### Knowledge Base, RAG Recall & Translation Explainability

- Keep one borrowed word from reaching unrelated entities in `knowledge_db.py`
  and `domain_knowledge.py` (#403). A capitalized word-start prefix hit is
  evidence only in a short typed query (`Rejuv`, `Rejuv set`) or when another
  probe of the same query hits the same candidate, and a `partial_surface` hit
  is rejected when its single matched word sits inside a longer capitalized
  phrase that carries none of the candidate's unmatched content words. An
  English segment naming `Simulacrum of the Heart` no longer pulls `Heartpour`,
  `Qin Heart`, or `Heart Realm` into the prompt, while multi-word partials,
  alias hits, and 1-hop anchored partials keep their recall (`MY-689`).

### API Package Structure & Cleanup

- Move the published wire models, their validators, the enumerated wire
  vocabularies, the OpenAPI error maps and the pure wire projection helpers into
  `src/wuwaterm_api/schemas.py` (#406), taking `app.py` from 3,770 to 2,355
  lines that stay about the HTTP surface. The new module imports only pydantic
  and the allowlisted `wuwaterm.application` names, declares no route or
  middleware, and never imports `wuwaterm_api.app`; `docs/api/openapi.json`
  stays byte-identical and the architecture boundary guard stays green.
- Subtraction audit follow-up: `scripts/check_package_artifacts.py` now requires
  `wuwaterm_api/schemas.py`, `wuwaterm_api/metrics.py` and
  `wuwaterm/curated_aliases.json` in both artifacts, so a packaging change that
  drops them fails the gate instead of shipping a wheel that cannot import its
  own modules; the `wuwaterm_api.app` re-exports of
  `KNOWLEDGE_QUERY_MAX_RESPONSE_BYTES` and
  `_knowledge_response_wire_bytes` are gone, along with `llm_transport`'s unused
  `FailureReason`/`FailureDetail` types and the `_extract_llm_content`,
  `_llm_error_from_response` and `_structured_llm_error_text` private aliases in
  `llm_transport.py` and `sentence.py`. Callers import the public names from
  `wuwaterm.llm_transport` and `wuwaterm_api.schemas` directly. Documentation
  drift is fixed alongside: the retired web views are no longer described in
  `wuwaterm_api/__init__.py`, the Chinese README matches the English one on
  `--with-telegram`, and the Core HTTP API variable table in
  `docs/self-hosting.md` documents the retry, translation-cache and `/metrics`
  switches.

## 0.18.0 - 2026-12-07

### Upgrade Guidance

- **Full update required from `v0.17.0`:** upgrading from `v0.17.0` to
  `v0.18.0` requires a full update (`deploy/product-update.sh` with freshly
  built `terms.db` and `knowledge.db` candidates, rather than `--runtime-only`)
  to rebuild `knowledge.db` with the curated aliases, structural derivations,
  and echo-set co-group graph edges introduced in `#389`.

### Knowledge Base, RAG Recall & Translation Explainability

- Enrich `POST /v1/knowledge/query` (`knowledge-retrieval-v1`) responses in
  place with top-level `source_provenance` (upstream profile, commit, game,
  resource, and changelist versions, plus `terms_db_revision`) and per-hit
  `source_file`, `source_id`, `match_reason` (channels, `evidence_kind`,
  raw-query Unicode `matched_spans`, and 1-hop graph-boost anchors), bounded
  bilingual `contexts` (up to 2 snippets), and bounded 1-hop `relations` (up to
  3 edges), while keeping ranking, `score`, and `lock_eligible: false`
  unchanged (#375, [ADR 0025](docs/adr/0025-knowledge-evidence-and-prompt-references.md)).
  Opening/reloading `knowledge.db` binds the reader and file hash atomically,
  evidence loading stays within constant index-bounded queries, responses are
  capped at 48 KiB UTF-8 JSON, and unused placeholder knowledge types are
  removed from `application.py`.
- Add opt-in `include_prompt_references: true` on `POST /v1/translations` and
  advertise `prompt-references-v1` in `GET /v1/capabilities` (`MY-18`, #380,
  [ADR 0025](docs/adr/0025-knowledge-evidence-and-prompt-references.md)). When
  opted in, responses include `prompt_references` (`calls`, deduplicated
  `items` across `locked_term`, `dictionary_reference`, and `domain_knowledge`,
  distinct `knowledge_revisions`, and `truncated`) captured from the single
  prompt builder immediately before upstream transport, bounded to 64 calls /
  128 items and 60 KiB complete plain-text responses (32 KiB
  `prompt_references` object on protected or long-text translations) without
  exposing lock placeholders, raw prompts, or scores. Requests without
  `include_prompt_references: true` remain byte-identical.
- Compact `EntityGraph` construction (`src/wuwaterm/entity_graph.py`) and
  remove global `sys.intern()` usage (`MY-620`, #386).
- Add the shared evidence-tier admission gate, FTS5 probe denoising, and
  explicit abstention contract (`abstained`, `decision_reason`: `matched`,
  `no_candidates`, `below_evidence_threshold`, `homograph_suppressed`) on
  `POST /v1/knowledge/query` (`MY-558`, #388).
- Add curated aliases (`src/wuwaterm/curated_aliases.json`), structural
  derivations, context disambiguation, echo-set co-group graph edges, and
  controlled 1-hop graph recall in `knowledge_builder.py`, `knowledge_db.py`,
  and `domain_knowledge.py` (#389), excluding curated/context aliases from
  FTS and short-ngram indexes.
- Require domain context or a 1-hop graph anchor before admitting everyday-word
  `partial_surface` hits or `gloss` hits when the query contains an everyday
  English word that matches a KB surface, and expand `HOMOGRAPH_ENGLISH_WORDS`
  in `domain_knowledge.py` (#394).
- Add gated dense cosine/peak-margin fusion (`DENSE_GATE_PROFILES` and dense
  homograph gate in `src/wuwaterm/retrieval_vector.py`), three-arm hybrid
  `--cases` evaluation, and pinned `.github/workflows/rag-offline-bench.yml`
  (`MY-559`, #390). Production keeps `hybrid-rag-v1` disabled following the
  Wave 1 three-arm No-Go decision (#393).

### Deployment, Dual-DB Lifecycle, Cleanup & Installer

- Bind and protect companion `knowledge.db` across
  `deploy/vps-update.sh --runtime-only` updates (`scripts/deployment_manifest.py`,
  `scripts/runtime_update.py`, `scripts/full_update.py`): record
  `knowledge_database` provenance in manifests, enforce container and `.env`
  consistency on forward activation, rollback, and `--recover-runtime`, and
  fail closed on drift instead of silently dropping or re-enabling
  `knowledge.db` (`MY-534`, #376).
- Enforce `terms.db` and companion `knowledge.db` upstream `source_commit`
  parity in `knowledge_builder.py` and `scripts/verify_knowledge_db.py`, and
  allow `deploy/setup.sh` to verify an existing `knowledge.db` read-only using
  the runtime `wuwaterm-api` image without pulling or building
  `wuwaterm-builder` (#377).
- Add schema-4 product manifest and schema-6 full/runtime component journal
  reader compatibility, and enforce immutable predecessor validation during
  runtime journal writes (`MY-534`, #381).
- Support atomic dual-DB (`terms.db` + companion `knowledge.db`) full updates,
  crash recovery, and schema-6 runtime protection in
  `deploy/product-update.sh` (`--candidate-kb`, `--allow-knowledge-degrade`,
  `swap` / `install` / `keep` / `degrade` transitions, container-side KB
  probes, and reverse rollback ordering), exercised by 8 real-Docker acceptance
  suites in CI (`component-full-docker`) (`MY-534`, #382).
- Remove code with no production caller after the dual-DB stage (#391): the
  superseded `component_full_db.verify_companion_knowledge_compatibility()`,
  `full_update._KB_FORBIDDEN_SUBDIRS`,
  `domain_knowledge.candidate_scalar_length()`, and
  `product_manifest.validate_manifest_v2()` along with tests that existed only
  for them; align `deploy/setup.sh` error examples with
  `$DEFAULT_WINDOWS_VERSION` / `$DEFAULT_WEB_VERSION`.
- Align CI and validation documentation (`CONTRIBUTING.md`,
  `docs/validation.md`, `AGENTS.md`, `docs/release-checklist.md`,
  `docs/support-matrix.md`, `SUPPORT.md`, `README.md`, `README.zh-CN.md`,
  #379) and close out P1 batch records (#374, #385).

### Offline Evaluation & Translation Quality Validation

- Add the frozen 120-query blind-annotated simulated player expression dataset
  (`tests/fixtures/rag-player-queries-v1.json`,
  [docs/eval/rag-player-queries-v1.md](docs/eval/rag-player-queries-v1.md)) and
  process-isolated `--cases` evaluation mode in `scripts/eval_rag_offline.py`
  (`MY-18`, #378).
- Freeze the 200-query blind-labelled simulated player query dataset v2 with
  preregistered quality and safety gates
  (`tests/fixtures/rag-player-queries-v2.json`,
  [docs/eval/rag-player-queries-v2.md](docs/eval/rag-player-queries-v2.md),
  #387).
- Record Wave 1 three-arm offline comparison (`lexical_only` vs `lexical_graph`
  vs `hybrid_lex_graph_dense` across `fake-encoder` and three ONNX encoders)
  on frozen v1 and v2 datasets in
  [docs/eval/rag-wave1-comparison.md](docs/eval/rag-wave1-comparison.md)
  (`MY-559`, #393), concluding **No-Go** for enabling `hybrid-rag-v1` in
  production.
- Add the Wave 3 full-manuscript translation-quality A/B evaluation harness
  (`scripts/eval_p2_translation_quality.py`, #392; accounting fixes in #395)
  and record the live-model validation on 6 manuscripts (448 paragraphs) in
  [docs/eval/p2-translation-quality-validation.md](https://github.com/My-Denia/WuwaTerm/blob/5e11cc45fa9ac33ca6c8f99f1c70b13d714b3169/docs/eval/p2-translation-quality-validation.md)
  (#396; cross-family blind evaluation over 260 paired segments: hit group
  `n=149` decisive win rate `65.7%`, `p = 0.0139`; negative control group
  `n=111` `46.8%`, `p = 0.77`; 0 false locks and 0 false injections across 10
  everyday control sentences).

### Consumer Releases & Release Alignment

- Bump Core package version to `0.18.0` in `pyproject.toml`, `uv.lock`, and
  `docs/api/openapi.json`, and converge consumer snapshots, contract pins,
  installer defaults, and status documentation on published consumer releases:
  - `My-Denia/WuwaTerm-Telegram`: `v0.8.0` (#54, #55, #56, #57)
  - `My-Denia/WuwaTerm-Web`: `v0.9.1` (#87–#90, #92–#97; `contracts/backend-ref.txt` moved to `5d1435a3` and `contracts/windows-ref.txt` moved to Windows `v0.11.0` `649624c1`)
  - `My-Denia/WuwaTerm-Windows`: `v0.11.0` (#72, #74–#81)
  - `contracts/products.json` keeps Core's recorded published snapshot at
    `v0.17.0` until Core `v0.18.0` is published and its real release asset and
    GHCR digests are recorded in a follow-up snapshot PR.

### Release & Deployment Records Maintenance

- **Who updates release and deployment records, and when:**
  - **PR author (or batch closeout PR):** add user-visible, API, or
    operator-visible outcomes to `CHANGELOG.md` under `## Unreleased` in the
    implementing PR or batch closeout PR, without bumping package versions or
    consumer pins.
  - **Maintainer / release-prep PR:** promote `## Unreleased` to a dated
    `## X.Y.Z - YYYY-MM-DD` section alongside `pyproject.toml`, `uv.lock`, and
    `docs/api/openapi.json` version bumps; leave `contracts/products.json` on
    the last published release until the GitHub Release is published.
  - **Maintainer / post-release & post-deployment snapshot PR:** after a GitHub
    Release is published or a production VPS deployment finishes, record real
    asset SHA-256 digests, GHCR image digests, workflow run IDs, and sanitized
    VPS readback (slot `rN`, `.deploy_commit`, image ID, DB hashes, rollback
    slot) in `contracts/products.json`, `docs/products.md`, and
    `docs/release-checklist.md`. Only advance Core's consumer pins
    (`contracts/web-ref.txt`, `contracts/windows-ref.txt`,
    `contracts/ci-source-epochs.json`) after the corresponding consumer release
    is published, recording prior pins in `historical_split_pins` first.
- **Historical VPS slots `r16` / `r17` reconciliation (sanitized
  `.deployments/*.json` facts only):**
  - On the production VPS, only slots `r18` (`.release-previous=r17`) and `r19`
    (`.release-previous=r18`) remain; `r16` and `r17` directories have been
    pruned, and `.deployments/<commit_sha>.json` files do not contain a slot
    number (`rN`) field.
  - Between `r15` (`1949f8dd`, Core `0.14.1`) and `r18` (`722344e7`, Core
    `0.16.0`), `.deployments/` holds two chronologically ordered deployment
    manifests: `8565b48b628addb6a01569cee00503f1547077c8`
    (`2026-11-27T15:25:08Z`, Core `0.16.0`, PR `#352`) and
    `96c840281fb1a102ba9b8d9118feb29f779ccdca` (`2026-11-28T05:30:19Z`, Core
    `0.16.0`, PR `#369`).
  - The exact one-to-one mapping between slot numbers `r16` / `r17` and those
    two deployment manifests is **unknown** (cannot be proven from the
    remaining `.deployments/*.json` files alone; not inferred). See also
    [docs/products.md](docs/products.md).

## 0.17.0 - 2026-11-28

### Breaking / Retired Legacy Adapters

- Retire the legacy inline Telegram bot (`src/wuwaterm/bot.py`, `channel.py`,
  `channel_reply_index.py`, `channel_reply_schema.py`, `channel_runtime.py`,
  `settings.py`, `runtime_keys.py`, `telegram_html.py`, `telegram_text.py`),
  the `SentenceTranslator` HTML compatibility bridges, the `wuwaterm[telegram]`
  extra (`python-telegram-bot`), the `services.wuwaterm` (`wuwaterm-bot`)
  Compose service, and `deploy/setup.sh --with-legacy-bot` (#365).
  Protocol-neutral `src/wuwaterm/protected_text.py` and
  `src/wuwaterm/normalize.py` remain in Core. Running `wuwaterm bot` or
  `entrypoint.sh bot` now exits `64` with migration guidance pointing to
  standalone `My-Denia/WuwaTerm-Telegram`.
- Retire the legacy in-process Python private Web UI (`src/wuwaterm_api/web/`
  and `/wuwaterm-web` mount) (#365). To prevent silent degradation on upgrade,
  `wuwaterm-api serve` and `create_app()` now fail closed with `ApiConfigError`
  when `WUWATERM_API_WEB_ENABLED` is truthy or unrecognised (while silently
  ignoring unset, empty, or falsey `0`/`false`/`no`/`off` values and never
  blocking `wuwaterm-api device` subcommands). Deploy standalone
  `My-Denia/WuwaTerm-Web` instead.
- Update `deploy/Dockerfile` (`--extra api`, `CMD ["api"]`),
  `deploy/entrypoint.sh` (default `api`), `deploy/docker-compose*.yml`,
  `deploy/env.example`, `.env.example`, `scripts/ci_source_epoch.py` (3-state
  `telegram_mode`: `bundled` / `optional` / `retired`, with
  `retired_telegram_milestone` pinned to `fcc113a3` in #369), architecture
  boundary guards, package artifact audits, dependency audit sentinels, and
  GitHub Actions workflows (#365, #369).
- Preserve read-only compatibility for historical schema 2/3 deployment
  manifests and legacy container state-migration journals (`product_manifest.py`,
  `component_state_journal.py`, `component_state_copy_v4.py`) as well as
  `deploy/setup.sh --status` detection of leftover `wuwaterm-bot` containers
  (#365).
- Update `docs/telegram-behavior.md` (resolving `MY-360` by removing the
  outdated 2,000-character independent chunking claim and redirecting to
  `My-Denia/WuwaTerm-Telegram`), `docs/web-presentation-layer.md`,
  `docs/architecture.md`, `docs/deployment.md`, `docs/self-hosting.md`,
  `docs/products.md`, `docs/support-matrix.md`, `README.md`, and
  `README.zh-CN.md` (#365).
- **Rollback:** Deployments that still require the retired inline Telegram bot
  or in-process Python Web UI should pin or roll back to Core tag `v0.16.0`.

### Core Engine & HTTP API

- Add Aho-Corasick multi-pattern term scanning, a unified
  `DictionarySnapshot` view, and SQLite WAL cache consistency for dictionary
  lookups and matching (#354).
- Add an exact-parity fuzzy candidate pruning index for dictionary lookup
  (#362).
- Extract the CJK lexicon resource into `src/wuwaterm/cjk_words.txt` and
  lazy-load `_WORDS` (`MY-79`, #353).
- Add provider capability effort mapping (`WUWATERM_PROVIDER_PROFILE` /
  `WUWATERM_PROVIDER_CAPABILITIES_JSON`), dynamic reasoning effort strategy
  (`auto` scaling up to `WUWATERM_TRANSLATION_THINKING_AUTO_MAX_EFFORT`), and
  cancellation metadata (#356).
- Add stable service contract extensions, capability negotiation, and opt-in
  translation extensions on the `/v1` HTTP API, including conditional
  long-text limits in OpenAPI `TranslationRequestBody` (#360).
- Filter lexicon noise, error placeholders, and cooking staples in the
  dictionary builder while preserving official non-CJK terms and speaker
  lookup order (#358).
- Add an optional shared Rust text kernel workspace (core, PyO3, WASM) with an
  optional Python adapter and document the product-level Rust/PyO3/WASM
  adoption study and end-to-end benchmarks (#355, #368).

### Companion Entity Knowledge Base (`knowledge.db`) & RAG

- Add the optional companion `knowledge.db` SQLite knowledge base, lexical RAG
  index, `wuwaterm build-kb` / `scripts/verify_knowledge_db.py`, and database
  isolation gate (#359).
- Wire `knowledge.db` soft recall, 1-hop entity graph traversal, pluggable
  vector retrieval, offline vector builder, and CPU ONNX benchmarks (#363,
  #364).
- Fix ONNX encoder `pad_id` auto-resolution, `last_token` pooling, `cls`
  first-valid-token selection, `bge-m3` 1024-dim default, and real-corpus CPU
  benchmarking (#366).
- Wire the companion `knowledge.db` runtime (`WUWATERM_API_KNOWLEDGE_DB_PATH`),
  protected retrieval, shared `KnowledgeRuntime` lifecycle, `POST /v1/knowledge/query`,
  `knowledge-retrieval-v1` capability advertising, and isolated
  `knowledge_unavailable` (HTTP `503`) error responses (#367, #370). When
  `WUWATERM_API_KNOWLEDGE_DB_PATH` is unset, missing, or revision-mismatched
  against `terms.db`, `wuwaterm-api` degrades safely to dictionary-only mode
  without blocking startup.

### Deployment, Installer & Dual-DB Lifecycle

- Decouple upgrade scripts from the retired inline bot and expand the
  `deploy/setup.sh` client matrix (`--with-telegram` HTTP Core orchestration
  against `wuwaterm-api`, `--with-windows` token/pairing output, and
  `--with-all` isolated per-client tokens and state directories) (#361).
- Unify `terms.db` and companion `knowledge.db` into a single consistent
  update lifecycle across `deploy/vps-update.sh`, `scripts/full_update.py`,
  `deploy/setup.sh`, and `deploy/product-update.sh full-update`, including
  preserving `WUWATERM_API_KNOWLEDGE_DB_PATH` in Compose, verifying candidate
  `knowledge.db` against `terms.db` before atomic promotion, rejecting symlinked
  `.env` / target paths when configured, and failing closed when leftover
  SQLite sidecar files (`-wal`, `-shm`, `-journal`) exist beside the target
  path (#370, #371, #372).
- Update `deploy/setup.sh` default consumer versions to Telegram `v0.7.0`
  (first release with pure HTTP Core mode `WUWATERM_CORE_MODE=http`), Web
  `v0.8.0`, and Windows `v0.10.0`, and clean up stale pre-`v0.7.0` Telegram
  HTTP-mode error messages.

### Release Manifest, Contract Pins & Records

- Add the `scripts/check_release_manifest.py` release manifest drift gate into
  `scripts/validate.py` and converge `contracts/products.json` with
  `pyproject.toml`, `docs/api/openapi.json`, client pins, and `docs/products.md`
  (#357).
- Update `contracts/products.json`, `docs/products.md`, `docs/self-hosting.md`,
  `docs/support-matrix.md`, `docs/release-checklist.md`, `README.md`, and
  `README.zh-CN.md` to record published Telegram `v0.7.0` (`56f8bbee`, pinning
  Core `v0.16.0`), Web `v0.8.0` (`c3c64e07`, self-hosted bundles only — not
  deployed to public Sites), and Windows `v0.10.0` (`866b6c4e`), and move Core
  CI client pins (`contracts/web-ref.txt`, `contracts/windows-ref.txt`, and
  `contracts/ci-source-epochs.json`) to Web `v0.8.0` and Windows `v0.10.0` while
  archiving the prior `v0.7.0` / `v0.9.0` pins in `historical_split_pins`.

### Upgrade & Compatibility

- **Legacy inline bot / Python Web UI removal:** Hosts still running the inline
  `wuwaterm-bot` container or `WUWATERM_API_WEB_ENABLED=1` must migrate to
  standalone `My-Denia/WuwaTerm-Telegram` (`>= v0.7.0` for HTTP mode via
  `./deploy/setup.sh --with-telegram`) and `My-Denia/WuwaTerm-Web` (`--with-web`)
  before upgrading, or stay on Core `v0.16.0`.
- **Dictionary rebuild recommended:** Pinned upstream game data (`9218d612`,
  `3.7.0 / 3.7.8 / 8975829`) and SQLite schema `2` are unchanged, so existing
  schema-2 `terms.db` files remain readable, but `#358` updates dictionary
  builder filtering; run a full `build-db` rebuild (or full data update) to
  pick up the cleaner lexicon.
- **Companion `knowledge.db` is opt-in:** Leave `WUWATERM_API_KNOWLEDGE_DB_PATH`
  unset or empty to stay in single-DB dictionary mode. When enabled, build and
  promote `knowledge.db` together with `terms.db` so `terms_db_revision` stays
  matched.
- `docs/api/openapi.json` updates `info.version` to `0.17.0` alongside the
  additive `/v1/knowledge/query` and translation-extension schemas.
- `contracts/products.json` keeps Core's recorded published snapshot at
  `v0.16.0` (`8565b48b`) until Core `v0.17.0` is published and its real asset
  and GHCR digests are recorded in a follow-up snapshot PR.

## 0.16.0 - 2026-11-27

### Installer

- `deploy/setup.sh` defaults the installer to Web `v0.6.0` and Telegram
  `v0.6.1` (still pinning Core `v0.13.0`), the releases
  `contracts/products.json` now records (#350).

### Contract Pins

- The Core CI client pins move to Web `v0.6.0` (`eed5d30e`) and Windows
  `v0.8.0` (`97c659e2`) (#350). Neither release moved its own cross-repository
  pins: Web `0.6.0` still names Core `v0.14.0` (`27375301`) in
  `contracts/backend-ref.txt`, and Windows `0.8.0` still names Core `v0.14.0`
  and Web `v0.5.0` (`6cd0a7c5`) in `contracts/sources.json`, so
  `contracts/products.json` `ci_pins.web_tests_core` stays on `2737530`.

### Release Records

- `contracts/products.json`, `docs/products.md` and `docs/release-checklist.md`
  record the published Core `v0.15.0`, Web `v0.6.0`, Windows `v0.8.0` and
  Telegram `v0.6.1` releases with their assets, SHA-256 values and workflow
  runs (#350). The production VPS `wuwaterm-telegram` upgrade from `v0.6.0`
  (`c4f6a81`) to `v0.6.1` (`f1fe528`, Core `0.13.0`) is recorded alongside the
  still-running `wuwaterm-api` `r15` (`v0.14.1`, `1949f8d`; Core `v0.15.0` is
  published and not yet deployed to VPS). `README.md`, `README.zh-CN.md`,
  `docs/self-hosting.md`, `docs/support-matrix.md` and `SECURITY.md` state the
  same versions.

### API

- Add read-only `GET /v1/dictionary` (`DictionaryIdentityResponseBody`, scoped
  to `SCOPE_META`) and advertise `"dictionary-identity-v1"` in
  `GET /v1/capabilities` (`MY-491`, #351). `src/wuwaterm/lookup.py` shares
  `dictionary_revision` (`"wuwaterm-review-dictionary-v1"` SHA-256) with
  `src/wuwaterm/review.py` and reads `DictionaryIdentity` (`revision`,
  `schema_version`, `source_commit`, `source_game_version`, `term_count`) from
  one SQLite snapshot via `TermService.dictionary_identity()` and
  `application.dictionary_identity()`, so clients can verify `terms_db_revision`
  without relying on `/v1/meta` tuples alone.

### Documentation

- Document `GET /v1/dictionary` and `"dictionary-identity-v1"` in
  [ADR 0023](docs/adr/0023-local-translation-memory.md) (`MY-491`, #351).
- Sync [ADR 0023](docs/adr/0023-local-translation-memory.md) status and
  boundaries: remove outdated in-progress / unmerged remediation wording now
  that Windows SQLite TM, three-state freshness, strict two-sided
  `context_exact`, incremental skip and Public Web explicit in-memory
  `wuwaterm-tm-v1` import/export are merged on `main`, clarify the Public Web
  privacy boundary (unreused imported entries stay in page memory only and
  never upload to any API; reused target text placed into the manuscript
  participates in Layer 1 structure checks and adjacent-segment translation
  context), and record that self-hosted Web SQLite TM
  (`state-web/data/tm.sqlite3`) and batch/incremental reuse are merged on
  `WuwaTerm-Web` `main` (PR #81, `129f6a3`, awaiting the next self-hosted
  release).

### Upgrade & Compatibility

- `GET /v1/dictionary` and `"dictionary-identity-v1"` are strictly additive:
  `/v1/meta` and `/v1/reviews` response shapes are unchanged, `docs/api/openapi.json`
  updates `info.version` to `0.16.0` alongside the `/v1/dictionary` schema and
  capability entry, and clients targeting older servers without
  `"dictionary-identity-v1"` continue to fall back to `/v1/meta`.
- Experimental and candidate flags remain off / `disabled` / `omit` by default.
- SQLite schema (`2`), pinned upstream game data (`9218d612`,
  `3.7.0 / 3.7.8 / 8975829`), `terms.db` contents, matcher
  `wuwaterm-cjk-matcher-v11` and thinking defaults are unchanged, so existing
  `v0.14.x` and `v0.15.0` deployments can keep their `terms.db` and upgrade
  with `deploy/vps-update.sh --runtime-only`.
- `contracts/products.json` keeps its current snapshot (Core `v0.15.0`, Web
  `v0.6.0`, Windows `v0.8.0`, Telegram `v0.6.1`) until Core `0.16.0` is
  published.

## 0.15.0 - 2026-11-27

### Installer

- `deploy/setup.sh` defaults the installer to Web `v0.5.1`, the release
  `contracts/products.json` now records (#346). The Telegram default stays
  `v0.6.0` (pinning Core `v0.13.0`).

### Contract Pins

- The Core CI client pins move to Web `v0.5.1` (`13faa392`) and Windows
  `v0.7.1` (`1ada119a`) (#346). Neither patch release moved its own
  cross-repository pins: Web `0.5.1` still names Core `v0.14.0` (`27375301`) in
  `contracts/backend-ref.txt`, and Windows `0.7.1` still names Core `v0.14.0`
  and Web `v0.5.0` in `contracts/sources.json`, so
  `contracts/products.json` `ci_pins.web_tests_core` stays on `2737530`.

### Release Records

- `contracts/products.json`, `docs/products.md` and `docs/release-checklist.md`
  record the published Core `v0.14.1`, Web `v0.5.1` and Windows `v0.7.1`
  releases with their assets, SHA-256 values and workflow runs (#346). The Core
  `r15` `--runtime-only` production deployment is recorded too: `.deploy_commit`
  `1949f8d`, an unchanged `terms.db` (`9ddee819…`), `RestartCount` 0 and the
  retained `r14` rollback point. `README.md`, `README.zh-CN.md`,
  `docs/self-hosting.md`, `docs/support-matrix.md` and `SECURITY.md` state the
  same three versions.

### Review & Terms

- Move the deterministic Layer 2 number-attribution candidate reader into
  `src/wuwaterm/attribution_candidates.py` (`attribution-candidates-v1`, MY-490 /
  MY-228, #344), with `scripts/eval_structure_checks.py` importing it instead of
  keeping a copy. The reader is pure and bounded (`MAX_SIDE_SCALARS = 2000`
  scalars per side, `MIN_SHARED_SLOTS = 2`, at most `MAX_SLOTS = 8` differing
  slots with `MAX_VALUES_PER_SLOT = 4` values each). Measured offline with no
  model call: 21 / 21 swap recall on synthetic pairs, 0 candidates on the 16
  natural-reorder and 17 clean-multi-stat cases, and 2.37 ms slowest
  adversarial input.
- Gate the semantic-review attribution hint behind
  `WUWATERM_SEMANTIC_REVIEW_ATTRIBUTION_HINTS` (default off; truthy only on `1`,
  `true` or `yes`, #344). When enabled and a pair produces a candidate,
  `build_messages` in `src/wuwaterm/semantic_review.py` attaches
  `numeric_attribution_candidates_note` (`ATTRIBUTION_HINT_WORDING`) and
  `numeric_attribution_candidates` as read-only surface evidence; when off,
  `build_messages` emits byte-identical messages (pinned by a SHA-256 test). No
  API response field, wire contract, rule id or finding category changes.
- Add [ADR 0023](docs/adr/0023-local-translation-memory.md)
  (`wuwaterm-tm-v1` local sentence translation memory format, provenance and
  staleness rules, #344) and
  [ADR 0024](docs/adr/0024-diagnose-then-repair-targeted-review.md)
  (five-stage diagnose-then-repair layered review with six pre-registered
  acceptance metrics, #344), and update ADR 0023 (`MY-491`, #347) to separate
  the Windows SQLite MVP and Web in-memory import/export baseline already merged
  in the client repositories from the updated contract for upcoming client
  releases: two-sided `context_exact` neighbour hash bounds (`prev_source_hash
  !== null || next_source_hash !== null`, 2,000-scalar neighbour cap),
  three-state freshness (`verified_fresh`, `known_stale`, `provenance_unknown`),
  and restricting automatic batch/incremental skip to `context_exact` +
  `verified_fresh` entries only.

### Translation Engine

- Add opt-in, default-off Core engine candidates from ADR 0021 (`MY-18`,
  `MY-380`, #345); no `/v1` API field is added and requests without these
  context members or flags keep byte-identical prompts and `OperationIdentity`
  payloads:
  - **C1 (`src/wuwaterm/termbase.py`)**: parse and validate `wuwaterm-termbase-v1`
    (`schema_version = 1`, up to 2,000 entries and 1 MiB / 1,048,576 bytes,
    per-field scalar bounds, RFC 3339 UTC timestamps with `\A`/`\Z` matching and
    nesting-depth guard), failing closed on unknown or duplicate keys,
    non-finite numbers, isolated surrogates, NUL bytes and prototype-pollution
    keys without echoing payload content. `match_user_glossary` matches a
    segment in first-occurrence order (capped at `MAX_USER_GLOSSARY_REFERENCES =
    16`), and `select_prompt_references` drops any entry whose `source` collides
    (via `strip().casefold()`) with `official_source_surfaces` — `reference.source`
    (the matched surface), the source-language canonical term (`reference.en` or
    `reference.zh`), non-empty `occurrence.matched_text`, and each lock's
    source-language surface — so official pairs always win. Matched entries
    render via `TranslationContext.user_glossary_references` as non-binding
    preference lines, never as `TermReference` or `__WUWA_TERM_...__`
    placeholders and never reaching admission or `/v1/reviews`.
  - **C3 (`src/wuwaterm/document_anchor.py`)**: add `DocumentAnchor` (topic,
    section heading, up to 8 entities, 280 scalars total) with clamping in
    `bounded_anchor_fields` (stripping whitespace-only topic/heading fields) and
    pure `extract_document_anchor(segments, current_index)`, which scans up to
    `ANCHOR_SEGMENT_WINDOW` (`8`) segments from the document start for `topic`
    and up to `8` preceding segments before `current_index` for
    `section_heading` and `active_entities` (at most `2 * ANCHOR_SEGMENT_WINDOW`
    = `16` segments total). Renders on `TranslationContext.document_anchor`
    only when explicitly set and enters no admission or sense-lock decision.
  - **C4 (`src/wuwaterm/translation_plan.py`, `src/wuwaterm/sentence.py`)**:
    accept `WUWATERM_TRANSLATION_THINKING_ZH_EN=auto` behind
    `RequestPolicy.zh_en_auto_thinking` (default `False`;
    `TRANSLATION_THINKING_ZH_EN_DEFAULT` stays `disabled`).
    `select_zh_en_auto_thinking` selects `disabled` at 4 or more locks, 25 or
    more paragraphs or more than 900 prepared scalars and `low` otherwise,
    sharing the single corrective call (`_retry_without_thinking` timeout fallback
    or paragraph-count repair) and recording `auto_lock_limit` and
    `auto_paragraph_limit` in `OperationIdentity` when `auto` is active.
- Fix `SentenceTranslator` paragraph-count repair in `src/wuwaterm/sentence.py`
  (`MY-380`, #347) to pass `prepared_scalars=len(locked.locked_text)` into
  `RequestPolicy.paragraph_repair_thinking_mode`, preventing long `zh->en`
  `auto` segments (> 900 scalars) from stepping up to `low` during paragraph
  repair while allowing short multi-paragraph segments (<= 900 scalars, < 4
  locks) to step up.

### Evaluation & Research

- Add H3 Protocol Revision (d) support in `scripts/eval_h3.py` and
  `docs/eval/h3-and-raw-baseline-protocol.md` (`MY-517`, #348): add
  `--expected-model MODEL` (default `deepseek-flash`, validated as a non-empty
  single-line model ID) to `run`, `preflight` and `cost-estimate`, record
  `pinned_model` inside `bindings` so the bound configuration feeds
  `--owner-approval-token` and `h3-ledger.json` digests, and enforce
  `bindings.tools_sha256` verification in `_validate_acceptance_receipt` so an
  `h3-acceptance-v1` receipt whose `scripts/eval_h3.py` (or other frozen tool)
  SHA-256 differs from the running tool is rejected fail-closed. Records owner
  authorization (2026-11-27) for the H3 same-model three-arm blind run using
  `--expected-model gemini-4-neon` while keeping the `v0.14.0` Core tree under
  test, `terms.db` and frozen corpus unchanged.

### Upgrade & Compatibility

- All experimental and candidate flags remain opt-in and **off by default**:
  `WUWATERM_SEMANTIC_REVIEW_ATTRIBUTION_HINTS` is off,
  `WUWATERM_TRANSLATION_THINKING_ZH_EN` stays `disabled` (and
  `WUWATERM_TRANSLATION_THINKING_EN_ZH` stays `omit`), and unset
  `TranslationContext.document_anchor` / `user_glossary_references` render
  nothing, so unconfigured deployments preserve byte-identical prompts,
  `OperationIdentity` payloads and `/v1/reviews` / `/v1/structure-checks`
  responses.
- The HTTP contract does not change: `docs/api/openapi.json` differs from
  `v0.14.1` only in `info.version` (`0.15.0`).
- Dictionary builder logic, SQLite schema (`2`), pinned game data (`9218d612`,
  `3.7.0 / 3.7.8 / 8975829`), `terms.db` contents and matcher
  `wuwaterm-cjk-matcher-v11` are unchanged from `v0.14.1`, so existing `v0.14.0`
  and `v0.14.1` deployments keep their `terms.db` and upgrade with
  `deploy/vps-update.sh --runtime-only`.
- `contracts/products.json` keeps its current snapshot (Core `v0.14.1`, Web
  `v0.5.1`, Windows `v0.7.1`) until Core `0.15.0`, Web `0.6.0` and Windows
  `0.8.0` are published.

## 0.14.1 - 2026-11-26

### Installer

- `deploy/setup.sh` defaults the installer to Web `v0.5.0`, the release
  `contracts/products.json` now records. The Telegram default stays `v0.6.0`
  (pinning Core `v0.13.0`).

### Contract Pins

- The Core CI client pins move to Web `v0.5.0` (`6cd0a7c5`) and Windows
  `v0.7.0` (`d87a66c3`), the releases that carry `wuwaterm-manuscript-v5`.

### Structure Checks

- Reduced false alarms and fixed boundary cases in `/v1/structure-checks`
  (`structure-check-v1`, MY-515,
  [ADR 0022](docs/adr/0022-deterministic-structure-checks.md), #341):
  `{Cus:<Kind>,…}` client template arguments are masked from number reading
  without adding `{Cus:…}` to placeholder matching; digits immediately preceded
  by an ASCII letter (`SOL3`, `T-G0NG`) and standalone uppercase ASCII Roman
  numerals 1–39 (`II`, `IV`, excluding `L`/`C`/`D`/`M` and skipping English
  pronoun `I`) act as excuse-only values while standalone `x`/`X` multiplier
  prefixes (`Kernel x2`) and attached percent/unit forms (`HP50%`) remain
  reportable; bare `N+M` followed by `x`/`X` (`5+1x`) stays arithmetic rather
  than a build marker; and trailing comparison lookahead skips markup tags
  (`and below <color=Red>50%</color>`). On the 27,385-pair 3.7.8 official
  corpus, flagged pairs dropped from 2,270 to 990 per direction (−56.4%) with
  0 / 128 fixture false alarms and 82 / 82 detections.

### Evaluation & Research

- Add the offline Core tree differential harness for H3 (#336):
  `scripts/eval_h3_tree_diff.py` runs `scripts/eval_h3.py run
  --fake-transport` over the same manifests under three deterministic
  scenarios (`default`, `timeout_fallback`, `paragraph_repair`) and compares
  prompt, payload and output SHA-256 values, thinking mode, attempt kind and
  POST counts, then probes `PreparedTerms`, `TranslationPlan` and
  `TranslationRequestSpec` in isolated subprocesses whenever a difference
  appears. Its report carries digests, counts and difference classes only,
  never corpus or translation text.
- Add the H3 corpus acceptance gate and receipt validator (#337):
  `scripts/eval_h3_corpus.py accept` runs mechanical checks C1-C10 over a
  candidate corpus and writes an `h3-acceptance-v1` receipt that holds no
  corpus text, and `verify-receipt` revalidates one fail-closed against the
  pinned defaults. `--freeze-core-commit` is required and must be a strict
  descendant of `--core-commit`; an announcement document carries a level in
  `L0`-`L2` with scored units reported by level per direction, and C4 records
  Core blob-entry and unique-blob scan counts.
- Pre-register and close H3 protocol revision (c) (#338, #339): the Core under
  test moves to `v0.14.0` (`2737530`, matcher `wuwaterm-cjk-matcher-v11`), the
  tool worktree pins to the closing pull request's merge commit, the 12-scalar
  clearance becomes mechanical (M1 declared names, M2 no CJK character, no
  `Nd` digit, no two-scalar dictionary surface and a shared fragment shorter
  than `T = 24`, M3 a listed upstream source), the announcement ladder
  `L0`-`L2` carries template pruning with `L3` left to the owner, the
  `h3-acceptance-v1` receipt and the `h3-judges-v1` roster freeze before the
  approval token, and the pilot slice is taken from `D` with a post-freeze
  leakage scan.
  `scripts/eval_h3.py` gains a USD budget cap over locked ledger prices, a
  live proxy path that requires both that budget and a per-run cost cap, and
  the corpus receipt check.
- Add the offline structure-attribution candidate signal for Layer 2 (#342):
  an `attribution` mode of `scripts/eval_structure_checks.py` names a
  language-neutral slot for each stat a sentence quantifies on each side and
  declines to pair when a clause leaves two equally close numbers or two slots
  claim one number, so a candidate needs two named slots on both sides with
  the same value multiset and at least one moved, and the hint lists the slots
  that moved. Measured without a model call: 21 of 21 swaps on 54 synthetic
  pairs with no candidate on the 33 reorder and clean multi-stat negatives, 2
  candidates in 54,770 official runs over the 27,385 pairs that hold a digit
  (0.0037%), and under 3.1 ms worst case on the adversarial 2,000-scalar
  input. It adds no API field, schema, rule id or finding category.

### Tests

- Bound two subprocess tests by progress instead of wall clock (#340): the
  real verifier test runs the deployment in a session of its own and reads
  the frozen tree, because a two-millisecond `/proc` poll could miss a
  verifier that lives a fraction of a second and lose a `SIGSTOP` aimed at an
  exited pid; its last wait ends on the verifier's own exit and the pipes are
  closed instead of awaiting `communicate()`. All 22 `deploy/vps-update.sh`
  harness runs in `tests/test_deploy_scripts.py` fail only when no external
  command is recorded for 90 seconds, which is a hang and not a slow host.
  `docs/release-checklist.md` loses a stale "Before it is `v0.13.0`" line.

### Upgrade & Compatibility

- The HTTP contract does not change: `docs/api/openapi.json` differs from
  `v0.14.0` only in `info.version`, and `structure-check-v1` keeps its rule
  ids, finding categories and fields while reporting fewer number findings
  from the boundary fixes above. The H3 tools and the attribution prototype
  are offline only: no request path calls them, and no live model call was
  made to add them.
- Dictionary builder logic, SQLite schema (`2`), pinned game data (`9218d612`,
  `3.7.0 / 3.7.8 / 8975829`), the `terms.db` contents, matcher
  `wuwaterm-cjk-matcher-v11` and the thinking defaults (`omit` / `disabled`)
  are unchanged from `v0.14.0`, so a `v0.14.0` deployment can keep its
  `terms.db` and upgrade with `deploy/vps-update.sh --runtime-only`.
- `deploy/setup.sh` defaults the installer to Web `v0.5.0`, the Core CI client
  pins name Web `v0.5.0` and Windows `v0.7.0`, and the Telegram default stays
  `v0.6.0`, as recorded above.

## 0.14.0 - 2026-11-26

### Review & Terms

- Request-local evidence for ambiguous one-character names (#323): the new pure
  module `wuwaterm.single_char_context` looks at four kinds of evidence in the
  submitted text (document topic, an entity in the same paragraph, resonator
  co-occurrence and position context) for a one-character resonator or speaker
  occurrence that the matcher classifies as `ambiguous_mention`. It qualifies
  only when two kinds hold on distinct supporting spans and at least one of
  them is an entity kind. Term preparation records the evaluation without
  adding a lock or a term reference.
  `RequestPolicy.ambiguous_mention_exposure` defaults to `off`;
  `scoped_alternative` is for offline tests and future experiments.
- `ambiguous-mention-v1` (#325): an opt-in `review-v2` feature, sent in
  `X-WuwaTerm-Review-Features` on `POST /v1/reviews` together with `reason-v1`
  (`invalid_request` without it). A one-character resonator name that the
  matcher classifies as `ambiguous_mention`, and whose evidence from the
  submitted source meets that threshold, is reported as a `not_evaluated`
  finding with reason `ambiguous_mention` and its official candidates. It is
  judged (`verified_constraint` or `confirmed_conflict`) only after the caller
  resolves it with `official_pair`. While unresolved it changes no other
  finding, is not counted as evaluated and sorts after every other finding, so
  the finding cap and the 64 KiB ceiling drop it first.
  `GET /v1/capabilities` always lists `ambiguous-mention-v1`.
- `wuwaterm-cjk-matcher-v11` (`MATCHER_REVISION =
  286d29e8f25b1ee53d0634c89bf6fb8a83ef950888c21f15d485413cb25d0664`, #325): the
  matcher functions, lexicon slice and single-character name sets are the `v10`
  ones. The label moves because the same review request can now give a
  different report.
- Because the label moves, stored `v10` resolution contexts, and manuscript-v3
  or manuscript-v4 segment results that a client saved under `v10`, become stale
  after the upgrade and are re-reviewed. The re-review spends review quota; a
  review that does not ask for `ambiguous-mention-v1` returns the `v10` report
  apart from the matcher revision value.

### Structure Checks

- `POST /v1/structure-checks` (`structure-check-v1`, MY-490,
  [ADR 0022](docs/adr/0022-deterministic-structure-checks.md), #326): Layer 1
  deterministic structure checks for 1 to 64 paired segments. Each segment is
  checked for an empty target, numbers, placeholders and markup tags, and
  paragraph and line layout. No model is called and nothing is stored. Numbers
  are compared after NFKC with thousands separators removed; Chinese numerals,
  spelled English numbers and list labels are never reported on their own.
  Each side is at most 2,000 Unicode scalars and 20,000 across the request
  (`input_too_long`, 422); at most 16 findings per segment are returned.
- The number rule also reads numeric facts (MY-504, #331): a percentage or
  multiplier against a plain number (`50%` / `50`, `1.5倍` / `1.5`), a flipped
  explicit sign (`+20%` / `−20%`), a flipped comparison (`大于 150%` / `less
  than 150%`, `至少 3 层` / `at most 3 stacks`), a changed build marker (`S0R1`
  / `S1R0`, `3+1` / `2+1`) and two different units (`20秒` / `20m`) are
  reported as `number_missing` and `number_unexpected`. A sign, unit or
  comparison written on one side only is not. Ranges keep their dash
  (`100-150`), and English month names account for the month of a date. Number
  finding spans include the sign, unit and comparison written with the number.
  `scripts/eval_structure_checks.py` measures false alarms and misses offline
  (ADR 0022).
- `GET /v1/capabilities` always lists `structure-check-v1`. Without a model it
  now answers `["ambiguous-mention-v1", "structure-check-v1"]`.
- The structure-check endpoint does not change `POST /v1/reviews` or
  `POST /v1/semantic-reviews`; the `/v1/reviews` changes in this release come
  from #325. A test pins the `/v1/reviews` schemas and response bytes to those
  recorded on `main` just before this endpoint (`6e096e1`).

### Deployment

- `deploy/docker-compose.yml` gives `wuwaterm-api` `mem_reservation: 96m` and
  `oom_score_adj: -500` (#328). The reservation is a soft request, not a cap,
  and protects the working set during host-wide reclaim only when every
  non-root ancestor cgroup also sets `MemoryLow`. Component observation and
  replay carry both values as optional recipe `runtime_options`, so recipe
  snapshots written without them still validate.
- `deploy/product-update.sh refresh-runtime-options` (MY-503, #332) records the
  two values from the live API container on a component deployment adopted
  before the recipe carried them; until then, a live container that has them is
  refused with `observed container recipe differs`. It is a metadata-only
  transaction that creates, starts, stops and removes no container. The
  preconditions are in
  [docs/deployment.md](docs/deployment.md#api-resource-settings-on-an-adopted-deployment).
  The journal action is new: after a refresh, an operations checkout older than
  this release refuses component operations with
  `component runtime journal is unknown`.

### Evaluation & Research

- Add the `paired-compare` subcommand to `scripts/eval_usability.py` (#321): it
  compares two scored arms unit by unit for each translation direction, with
  cluster bootstrap confidence intervals.
- Revise the H3 / raw-baseline protocol (#327, #333): pin the Core under test to
  `v0.13.0`, add the `en->zh` `raw_matched` thinking ablation, a pre-registered
  decision rule with a critical-error non-worsening gate and the community-term
  judging rules (`docs/eval/h3-judging-addendum.md`).
- Add the frozen H3 evaluation tools (MY-489, #333): `scripts/eval_h3.py` runs
  `raw_baseline`, `wuwaterm_prod` and `raw_matched` with a `--fake-transport`
  dry run, per-stage call caps counted before each POST, and an owner approval
  token for live runs, and offers `preflight` and `cost-estimate`;
  `scripts/eval_h3_export.py` writes `usability-arm-scores-v1` files and applies
  the decision rule. No runtime path uses these tools, and no live model call
  was made to add them.

### Tests

- Raise the budgets of the request-budget tests that could time out under CPU
  contention before reaching the stage they assert (MY-499, #330). Only test
  files changed.

### Upgrade & Compatibility

- The HTTP API changes are additive: the new `/v1/structure-checks` route and
  its schemas, `ambiguous-mention-v1` and `structure-check-v1` in the
  `GET /v1/capabilities` enum, and the `ambiguous-mention-v1` paragraph in the
  `/v1/reviews` description. A client that assumed an empty capability list
  without a model now receives two entries. Without the `ambiguous-mention-v1`
  token, `/v1/reviews` responses are as in `v0.13.0` apart from the matcher
  revision value where a response carries it.
- With `ambiguous_mention_exposure` at its `off` default, translation prompt
  bytes and the request-policy hash are unchanged by #323. `OperationIdentity`
  includes the matcher revision, so operation hashes differ from `v0.13.0`.
- Dictionary builder logic, SQLite schema (`2`), pinned game data (`9218d612`,
  `3.7.0 / 3.7.8 / 8975829`), the `terms.db` contents, the
  `WUWATERM_TRANSLATION_THINKING_EN_ZH` default (`omit`; `auto` remains opt-in)
  and the `zh->en` default (`disabled`) are unchanged from `v0.13.0`.
- Deployments already running `v0.13.0` can keep their `terms.db`; the upgrade
  needs no rebuild (`deploy/vps-update.sh --runtime-only`). An adopted component
  deployment whose API container gains the new resource settings also needs
  `refresh-runtime-options`, described above.
- `deploy/setup.sh` defaults the installer to Telegram `v0.6.0` (pinning Core
  `v0.13.0`) and Web `v0.4.5`, the releases `contracts/products.json` records
  (#329).
- Container images continue to omit game data and databases; deploying from a
  source checkout at the release commit or tag remains required alongside the
  published registry images.

## 0.13.0 - 2026-11-26

### Translation Direction & Prose Preservation

- Automatic direction (#319): when the caller passes no `forced_to_chinese`,
  the direction is now read from the normalized user text before speaker
  prefixes are rewritten to English names. Text with no CJK character still
  translates to Chinese. Text with CJK characters translates to Chinese only
  when its Latin letters outnumber its CJK characters more than four to one;
  `v0.12.0` translated to English whenever any CJK character was present. An
  English paragraph with an incidental Chinese term therefore now resolves to
  `en->zh`, and Chinese speaker dialogue keeps `zh->en`. An explicit
  `forced_to_chinese` is unaffected.
- Prose preservation (#318): Core translation keeps the user's text verbatim
  apart from Unicode NFKC, line endings and whitespace
  (`normalize_prose_text`). `SentenceTranslator.prepare_text` no longer deletes
  spoiler tags, version tags or quote bars, so `>50%`, `#spoilersafe` and
  `[Wuthering Waves 3.7]` reach the model unchanged through the HTTP API, the
  Web client and the Windows client. Wrapper cleanup moved to
  `wuwaterm.normalize.strip_telegram_wrapper_noise`, which the Telegram adapters
  in `bot.py` now call explicitly on plain text (`translate_query`,
  `translate_query_async`, `telegram_translation_reply`; the HTML path is left
  as written). `normalize_user_text` remains as an alias. The spoiler pattern now
  needs a boundary after the keyword, so `#spoilersafe`, `#spoiler-free` and
  `#剧透警告` are kept while `#spoiler- 今汐` and `#剧透：今汐` are still
  stripped. The quote-bar pattern only consumes horizontal whitespace, so a
  blank paragraph separator before a quoted line survives, and a `>` now has to
  be followed by whitespace or the end of the line to count as a quote bar, so
  a comparator such as `>50%` stays intact.
- Linked-channel plain pipeline (#322): `channel_post_handler` strips the
  wrapper markers once for every plain stage (plain-only posts, the plain
  fallback after a failed HTML attempt, and over-limit split chunks), and the
  call reservation and the chunking read that same stripped text. The HTML
  attempt keeps `html_text` as written.
- The two direction and preservation changes interact: wrapper markers left in
  a text count as Latin letters, so a short Chinese message such as
  `[Wuthering Waves 3.7] 今汐` that reaches Core unstripped now resolves to
  `en->zh`. Strip the wrapper first or pass `forced_to_chinese`.

### Terms

- `wuwaterm-cjk-matcher-v10` (`MATCHER_REVISION =
  57428b88978597d95840f56ba0080a4f8fb11d4860fe8ea5532d3c1e7c6a918a`) turns the
  single-character mention judgment into the explicit classifier
  `classify_single_character_mention`, returning `name_mention`,
  `ambiguous_mention` or `ordinary_word` (#319). Translation reference
  admission and `review-v2` still admit exactly `name_mention`, and
  `single_character_name_mention_at` stays as a compatibility predicate. The
  judgment itself did not change: every branch of the `v0.12.0` predicate
  `single_character_name_mention_at` is preserved in
  `classify_single_character_mention(...) == "name_mention"`. The classifier
  adds one guard, that the span is a CJK character, and all three callers
  (`term_matching`, `term_preparation` and `review`) already check for a CJK
  character first, so no admission decision changes. Only the revision label
  that records the basis moves.
- Because the label moves, a manuscript-v3 or manuscript-v4 segment result that
  the Web or Windows client saved under `wuwaterm-cjk-matcher-v9` becomes stale
  after the upgrade and is re-reviewed. The re-review spends review quota and
  returns the same conclusions.

### Code Layout

- Extract stdlib-only `wuwaterm.structural_checks` (#319). The paragraph
  regrouping helpers (`paragraph_line_counts`,
  `regroup_lines_into_source_paragraphs` and the merge/split guards) moved there
  from `sentence` and `translation_plan` with unchanged logic, and
  `translation_plan.paragraph_line_counts` stays importable. The module also
  adds numeric-token and placeholder-integrity check helpers that no
  translation path or HTTP endpoint calls yet;
  `check_paragraph_structure` now backs
  `regroup_lines_into_source_paragraphs` and reaches the same regroup decision
  as `v0.12.0`. It is registered with the pure-matching modules in
  `check_architecture_boundaries.py`.
- Remove the `inspect.signature` compatibility bridges (`AsyncLlmCaller`,
  `SyncLlmCaller`, `_async_llm_supports_param` and the `_DEFAULT_CALL_LLM*`
  switches) from `sentence.py`; the test-only adapter now lives in
  `tests/conftest.py` (#320). The same change aligns the README, `docs/products.md`,
  `docs/eval/q8-candidate-plan.md`, `docs/privacy-and-llm.md` (timeout ladder)
  and `docs/self-hosting.md` with `contracts/products.json`.

### Evaluation & Research

- Harden `scripts/eval_semantic.py` resume, locking and scoring (MY-229, #316).
- Add ADR 0021 (local user termbase, proposed) and the H3 / raw-baseline
  evaluation protocol (#317); both are documents.
- Add the std-only Rust text-kernel prototype and the offline Aho-Corasick study
  under `research/rust-text-kernel/` (#314); no runtime path uses them.

### Upgrade & Compatibility

- Dictionary builder logic, SQLite schema (`2`), pinned game data (`9218d612`,
  `3.7.0 / 3.7.8 / 8975829`), the `terms.db` contents, every `wuwaterm_api` route
  and the OpenAPI/HTTP contracts (aside from `info.version` `0.13.0`), the
  `WUWATERM_TRANSLATION_THINKING_EN_ZH` default (`omit`; `auto` remains opt-in)
  and the `zh->en` default (`disabled`) are unchanged from `v0.12.0`.
- Deployments already running `v0.12.0` can upgrade with
  `deploy/vps-update.sh --runtime-only`; there is no need to rebuild `terms.db`.
- A library consumer that relied on Core to delete spoiler tags, version tags or
  quote bars (the standalone Telegram product is one) must now call
  `strip_telegram_wrapper_noise` itself before it hands text to Core.
- `deploy/setup.sh` defaults the installer to Telegram `v0.5.0` and Web
  `v0.4.4` (#313, #315).
- Container images continue to omit game data and databases; deploying from a
  source checkout at the release commit or tag remains required alongside the
  published registry images.

## 0.12.0 - 2026-11-24

### Architecture & Translation Planning

- Extract `wuwaterm.translation_plan` with `TranslationPlan`, `RequestPolicy`,
  `ProviderProfile`, `TranslationRequestSpec`, and unified `RequestIdentity` /
  `OperationIdentity` models (with evaluation probe `FINGERPRINT_VERSION = 4`)
  shared between runtime translation and offline evaluation manifest/verification
  scripts (#308).
- Remove all eight legacy `src/wuwaterm` `mypy` `ignore_errors` overrides and
  expand `scripts/validate.py` `mypy` checking to cover both `src/wuwaterm` and
  `src/wuwaterm_api` (#308).
- Document the `OperationIdentity` evidence boundary: identical single-segment
  `OperationIdentity` establishes single-segment wire request, `RequestPolicy`,
  `ProviderProfile`, dictionary identity, matcher revision, postprocess version,
  and corrective prompt hash identity, and does **not** encode outer
  `OperationExecutionBudget` caps (`max_total_calls`, `max_corrective_calls`,
  `max_corrective_calls_per_segment`, `timeout_seconds`, and cooperative
  cancellation) or multi-segment/channel orchestration envelopes; it therefore
  does not by itself prove execution equivalence across different outer
  `OperationExecutionBudget` caps.

### Execution Budget, Timeout & Runtime Observability

- Enforce shared execution-budget bounds via `OperationExecutionBudget` across
  single-segment `translate_request_async` (at most 2 upstream model calls and 1
  shared corrective slot across HTML-to-plain fallback, timeout fallback, and
  paragraph repair), multi-segment long-text operations (capped to non-empty
  segments plus at most one corrective call per segment), linked-channel
  `channel_post_handler` orchestration aligned with `ChannelRuntime.reserve`,
  `semantic_review_async`, and the `llm_transport.post_chat_completion` HTTP
  choke point (#309, MY-483).
- Harden Pure ASGI `TimeoutMiddleware` with an explicit `anyio.CancelScope` and
  `_abort_if_request_deadline_expired` routing guard so an expired request
  deadline after a budget refusal reliably exits through `TimeoutMiddleware` as
  HTTP `504` (`internal` / `"request exceeded the server time budget"`, logged as
  `request timed out`) instead of mapping to `503` (#309).
- Extend bounded `RequestTrace` / `RuntimeMetrics` with fixed-vocabulary
  `llm strategy` / fallback / budget counters (`configured_thinking`,
  `initial_thinking`, `timeout_fallback`, `paragraph_regroup` /
  `paragraph_regroup_applied`, `paragraph_repair`, `html_fallback` /
  `html_fallback_attempts`, and `budget_exhausted` / `budget_exhausted_count`)
  and add the offline `scripts/summarize_runtime_metrics.py` log aggregator
  without exposing raw request or user text (#309).

### Pure Text Spans & Layering

- Extract stdlib-only `wuwaterm.text_spans` (`WHITESPACE`, `paragraph_ranges`,
  `segment_core`, `sentence_ranges`, `sentence_ranges_v2`,
  `review_sentence_ranges_v2`), decoupling `segmentation`, `translation_plan`,
  and `sentence` from `review` and SQLite and tightening Rule #11
  (`check_architecture_boundaries.py`) (#310).

### Upgrade & Compatibility

- Dictionary builder logic, SQLite schema (`2`), CJK matcher revision
  (`wuwaterm-cjk-matcher-v9`), pinned game data (`9218d612`, `3.7.0 / 3.7.8 /
  8975829`), OpenAPI/HTTP contracts (aside from `info.version` `0.12.0`),
  `WUWATERM_TRANSLATION_THINKING_EN_ZH` default (`omit`; `auto` remains opt-in),
  and `zh->en` default (`disabled`) are unchanged from `v0.11.0`.
- Deployments already running `v0.11.0` can upgrade with
  `deploy/vps-update.sh --runtime-only` without rebuilding `terms.db`.
- Container images continue to omit game data and databases; deploying from a
  source checkout at the release commit or tag remains required alongside the
  published registry images.

## 0.11.0 - 2026-11-23

### Terms

- The CJK matcher moves to `wuwaterm-cjk-matcher-v9` and admits a single-char
  CJK name only at a plausible right boundary, with `有` added to the particle
  set so a mention such as `椿有极其优秀的` is admitted while everyday `心` and
  ordinary compounds stay out. Both translation reference admission and
  review-v2 consult the same helper, and stored v8 resolution contexts go stale
  and are re-reviewed (#300).
- The pinned `3.7` data yields 8 official dictionary rows it did not have
  before: the 7 remaining multi-character `Advertising_VersionTitle_<n>` release
  titles (`30`–`36`; `37` was already curated), which runtime treats as
  contextual references on both sides and never as a forced substitution, and
  the derived item base `调谐器` / `Tuner` beside the speaker `调音师` /
  `Tuner` (#300). Because these are rows in the shipped dictionary, this release
  needs a **full `build-db` rebuild** — a runtime-only update keeps the old
  database and changes none of this.

### Translation

- Reference admission is occurrence-scoped (#300): retained pre-exclusion
  casefold collisions stay as model candidates, derived references
  (`Area_<n>_Title`, `tier-base:<id>`, soft-casing hints) are gated on
  natural-paragraph official term context, and an admitted reference carries
  fail-closed `model_start` / `model_end` coordinates so a prompt can show a
  local snippet instead of a bare offset. Plain single-meaning requests keep
  byte-identical prompts.
- On `zh->en`, a mixed single-char CJK proper name whose character also appears
  unadmitted is locked in place selectively: only the admitted spans become
  opaque placeholders, and a character a longer global term already translates
  (`心` inside `心月狐` / `Hsin the Moon Fox`) is left as a scoped reference
  instead, so the prompt never carries the same target twice. A surface that
  reaches the model as both a `(speaker)` entry and another kind of entry now
  gets one sentence telling them apart, which fixes `ordinary-en-zh` reading
  `the Tuner` as `调音师` (#300).
- `zh->en` context requests ask for numeric qualifiers and trailing ellipses to
  survive translation; no existing rule changed and the `en->zh` prompt is
  byte-identical (#300).
- `WUWATERM_TRANSLATION_THINKING_EN_ZH` gains an opt-in `auto` that resolves the
  mode per request, because Phase 1 measured both shapes in one direction: 23
  paragraphs with 2 locks answered in 20.7 s under `low`, while 30 paragraphs /
  11 locks and 10 paragraphs / 5 locks did not answer at all with thinking on
  and did answer with it off. Layer 1 sends `disabled` at 4 or more locks or 25
  or more paragraphs and `low` otherwise, both bounds on the timeout side of
  those measurements. Layer 2 is one paragraph-count repair on a context-mode
  answer whose paragraph count differs from its source. Layer 3 is one shorter
  retry with thinking off after an `auto` timeout. Layer 2 and Layer 3 share one
  budget, and every repair runs the caller's `before_llm_call` guard and fits
  inside the remaining request budget (#300).
- **The production `en->zh` default stays `omit`**, and `zh->en` stays
  `disabled` (#302). `auto` is a complete, tested opt-in: an unconfigured
  deployment keeps sending the byte-identical provider-default request it sent
  before the setting existed, and `=omit` remains the documented rollback. Only
  `auto` may pick a different mode for a repair — an explicit
  `omit`/`disabled`/`low`/`high` keeps the request it says, and the paragraph
  repair still adds its count sentence.
- A segment's corrective calls are now one budget: at most **one** corrective
  call, i.e. at most 2 model calls per segment, enforced inside
  `translate_async` (#302). Under `auto`, a `low` first attempt that timed out
  fell back to `disabled`, and if that fallback merged two paragraphs the
  paragraph repair then fired a third call carrying `low` again — the mode that
  had just overrun. The fallback now spends the segment's single corrective
  call, so the repair is skipped and the valid `disabled` translation stands; a
  segment whose first attempt needed no fallback still gets its one repair, and
  an explicit mode still shores up its own request.
- Measured effect, read exactly as measured: with `auto` **explicitly opted in**
  (`WUWATERM_TRANSLATION_THINKING_EN_ZH=auto`, `q8r1` on `c1bab1aa`, `545 ->
  568` of `569`, 23 POSTs, no re-runs, doubled-blind scoring at `95.9%` judge
  agreement and `0/71` identical-output drift), `D` `en-zh` usable went `65/101
  -> 93/101` with `0` timeouts, `D-009` went `0/30` usable to `28/30` at `3.7 s`
  (all 30 segments answered), and the paired `65/71` usable with `6` critical
  errors both held with zero regression. **None of these `en-zh` numbers was
  measured under the shipped `omit` default**, so they describe the opt-in, not
  an unconfigured deployment. The same run took `D` `zh-en` usable `126/131 ->
  128/131`, `ordinary` to `12/12`, and cut the 17-document `D` `en-zh` runtime
  from `221.4 s` to `147.7 s`. The targeted `R` check ran the `4` of `34`
  segments an earlier request diff picked (`R1-B1` with its `24 + 6` locks,
  `R1-A3#1`, `R1-A5`) and passed `4/4` with `0` placeholder rejections, `0`
  `Camellya` leaks, `0` ordinary-`心` leaks and literal cues unchanged. That diff
  predates this release's `zh->en` fidelity sentence
  (`_ZH_EN_FIDELITY_INSTRUCTION`), which every `zh->en` request carrying a
  context receives while the evaluation manifest passes a context for every
  segment, so the final source changes all `34` `R` requests. The other `30`
  segments were not re-run and their final request identity was not re-derived,
  so **full `R` non-regression under the final source is an open unknown, not a
  claim**.
- The model timeout (`45 s`), the request budget (`90 s`), `segmentation-v1`
  (`L = 1800`), the OpenAPI/HTTP contracts and the product contracts are
  unchanged, and `H2` stays `held-out used` (#300, #302).

### Documentation

- New ADR 0017 and `docs/translation-reference-admission.md` record the
  reference-admission model; `docs/eval/q7-candidate-plan.md` keeps the `q7`
  no-adopt record and `docs/eval/q8-candidate-plan.md` records `q8`/`q8r1`,
  including the Phase 3 acceptance run and the adopted configuration. The
  thinking default is documented in `docs/privacy-and-llm.md` and
  `docs/self-hosting.md` (#300, #302).

## 0.10.3 - 2026-11-21

### API

- A request now ends at its own deadline instead of only answering for it. The
  three middleware are plain ASGI wrappers, so `anyio.fail_after` wraps the
  rest of the stack in the same task and a 504 means the semaphore waiter, the
  in-flight POST and the segment loop above it have unwound; the budget is
  re-read where money is spent, so a layer that swallows the cancellation
  still starts no POST. A span that opens a stage restores the enclosing one
  when it closes, so the timeout record names the stage in force at the
  deadline, and it carries `sent_status` when the status line was already out
  and no 504 could be sent (#296, MY-476). The 45 s model call, the 90 s
  request budget, the 2 concurrency slots, the thinking policy and the 504
  envelope are unchanged.
- A translation request records where its time went (#293): `request_trace.py`
  holds one mutable object per request with the monotonic start, the stage in
  force, accumulated slot wait, POST time and POST attempts, so "request timed
  out" and "request complete" report `stage`, `slot_wait_ms`, `llm_post_ms`,
  `llm_calls` and `direction` instead of one total. Every helper is a no-op
  without an active trace, so the bot, the channel adapter and the CLI are
  unaffected.

### Terms and review

- The term reference is a domain model rather than a tuple of the pieces its
  consumers wanted (#291). `term_preparation` produces `TermReference`, and the
  application, bot, channel, review and sentence layers read it; the
  architecture check refuses an import of a private `_name` symbol from
  another module, so a layer cannot reach past a module's published surface.

### Internal boundaries

- Handoff primitives sit below deployment admission (#292): the durable
  removal lives in `component_handoff_finish`, `component_handoff` no longer
  mentions admission, and `component_full` and `component_transaction` call the
  same published `finish_handoff` instead of the pair calling each other from
  inside their functions. Deployment admission resolves each tool's module
  through one verified-root resolver instead of repeating the source check at
  twenty call sites, two of which had no proof at all. The architecture check
  walks imports inside function bodies and refuses a new mutual import pair or
  a `component_handoff -> deployment_admission` edge; the two
  builder-isolation pairs that predate the rule stay pinned.
- Matching's storage boundary is enforced, and admission's dynamic tool
  manifest is one syntactic allowlist with scope-wide producer binding and
  `import_module` alias checks (#295).

### Documentation

- `SECURITY.md`'s supported version lines and the Web package version in
  `docs/support-matrix.md` are corrected, and links that still named the old
  `wuwa-translate-bot` repository now name this one (#289).

### Client defaults

- The installer's default Web release moves to `v0.4.3` (#290 and this release
  prep), and the Core CI client pins move to Web `v0.4.3` (`ba8d01b2`) and
  Windows `v0.6.3` (`d0bd6c4b`). Telegram stays at its published `v0.4.1`,
  which pins Core `v0.10.1`. `contracts/products.json` records all three
  published releases and their assets.

## 0.10.2

### Internal boundaries

- Separate component deployment, transaction journals and shared verification
  responsibilities. Recovery continues to verify and execute the source saved
  with the transaction (#285).
- Separate terminology matching and preparation from sentence translation.
  The builder and translation share matching; translation retains database
  snapshots, model calls and restoration (#286).

## 0.10.1

### Translation

- Paragraph regrouping of a context-mode answer into the source's paragraphs now
  looks for a merge and a split over the whole segment, at any distance and in
  either order, instead of comparing the two sides' running share of the text
  against 7.5% and looking for a line that grew by half within six lines of one
  that fell by a third. Both of those bounds missed a distant pair: one line of
  shift moves the running share by `1/N`, which is 5% at 20 lines and 2.5% at
  40, and a merge in a paragraph's first line with a split in its last is 19
  lines away. A 20-line two-paragraph source was therefore regrouped as
  `[10, 10]` with source line 11 moved to the end of the first paragraph, and
  both views reported ready instead of the manual split.
- The guard reads a per-line share ratio, `(answer line / answer total) /
  (source line / source total)`, which cancels the translation's overall
  expansion and each source line's own length and does not dilute as the
  segment grows. A merge is a line carrying at least `_MERGED_LINE_SHARE = 1.4`
  lines' worth of text that also stands `_MERGED_LINE_PEER = 1.3` clear of the
  segment's median, or a line whose text matches its own source line plus a
  neighbour's, closer than half the gap its own source line leaves; a split is
  a line left with at most `_SPLIT_LINE_SHARE = 0.60` of its own text, or two
  adjacent lines that carry at most `_SPLIT_PAIR_LINE_SHARE = 0.65` each and
  `_SPLIT_PAIR_TOTAL = (0.75, 1.25)` together. The answer is refused only when
  both appear, so a 20-line answer of `[10, 10]`, a 40-line `[20, 20]` and a
  noisy pair of unequal lines keep the model's own blank lines for a manual
  split instead of moving lines across paragraphs.
- Replay and tests: 50,000 synthetic faithful answers at each of 10, 20 and 45
  lines with ±35% per-line length noise reject 0.0000, the eight parametrised
  counterexamples (20 and 40 lines, equal and 60/40 halves, 20% translation
  noise, split before merge, a merged line beside a naturally long source line)
  fail on the previous guard and pass here, and the stored D-003 31- and
  8-paragraph reproductions still regroup to the source's 45 paragraphs with
  their line sequence intact. The criteria were frozen in
  `docs/eval/paragraph-layout-criteria.md` first, and
  `scripts/verify_paragraph_regroup.py` replays them against the stored answers
  (MY-359).

### Compatibility and distribution

- The Web and Windows contract pins move to the published Web `v0.4.1`
  (`c1b9fd5c`) and Windows `v0.6.1` (`4da26ba9`), the patch releases of the
  `wuwaterm-manuscript-v4` clients this release serves: both keep a reopened
  manuscript's term groups pending until a live check confirms the saved review
  basis. `contracts/web-ref.txt`, `contracts/windows-ref.txt`, the
  `split_web_revision` / `split_windows_revision` values in
  `contracts/ci-source-epochs.json` and the matching assertions in
  `tests/test_ci_source_epoch.py` carry them together. No Core API version,
  OpenAPI shape or translation request changes with the pins.
- The installer defaults recorded inside this tag point directly at the latest
  published client releases, so an install from `v0.10.1` needs no version
  override: `contracts/products.json` and `deploy/setup.sh` name Web `v0.4.1`
  for `--with-web` and Telegram `v0.4.0` for `--with-telegram`. The `v0.10.0`
  tag predates both of them and still records Web `v0.3.1` and Telegram
  `v0.3.1`, so an install from that tag names the newer tags on the command.

## 0.10.0

### Review

- `review-v2` gives every mapped region its own claim and allocation step. When
  the occurrences a region holds cannot cover the mentions competing for them,
  it credits none of those mentions rather than whichever one a sweep reaches
  first, and an inflection never answers a competing official form. In the
  review's own sentence pairing a numbering dot (`1.`, `IV.`) no longer ends a
  sentence; an occurrence enclosed by a longer official form is not a
  standalone hit for the shorter one unless the source itself claims that
  longer term; a lowercase spelling of a capitalized official term is an
  ordinary word; and a derived name surface asserts no constraint.
  `_allocate_occurrences` searches the leave-this-mention-unassigned branch
  too, so a partial assignment is the largest one rather than the first one it
  finds. The CJK matcher input is unchanged and its basis label moves to
  `wuwaterm-cjk-matcher-v8`, because the same request now gives a different
  report: stored resolution contexts and saved manuscript segment results
  carrying `wuwaterm-cjk-matcher-v7` go stale by the existing freshness rule
  and are re-reviewed (MY-355).
- The derived name predicates `is_derived_name_entry` and
  `derived_reference_only_sources` move from `sentence` to `lookup`, so
  sentence locking and pair review read one predicate. A derived name's Chinese
  surface stays a contextual reference and never becomes a placeholder, a
  derived version title is a reference on both sides, a surface another
  dictionary row also carries keeps that row's behaviour, and the predicate
  also recognizes an uncurated `Advertising_VersionTitle_<n>` row, whose
  builder is a separate change (MY-355).
- The HTTP API's default request body ceiling
  (`WUWATERM_API_MAX_BODY_BYTES`) moves from 32 KiB to 64 KiB so dense
  `/v1/reviews` requests fit. `review-v2` callers opt into two additive features
  with `X-WuwaTerm-Review-Features`, comma separated: `dense-128` raises the
  finding page from 32 to 128 and stays bounded by that ceiling, and
  `reason-v1` adds a `reason` to each `not_evaluated` finding. The grammar is
  exact: a header that is present must name at least one known token, must not
  repeat one and must not hold an empty part, and any header on `review-v1` is
  refused, so an unknown, repeated or empty token is `invalid_request` instead
  of a caller believing it switched something on. A response that enabled a
  feature echoes the accepted set in the same header, and a request without the
  header answers the published 32-finding, seven-key document (MY-356).
- `segmentation-v1` keeps the boundary it publishes. The list-label rule the
  review needs lives in review-v2's own pairing predicate instead, so
  `segment_text` and `pair_segments` still end a sentence at a `1.`-style
  numbering dot exactly as `docs/segmentation-v1.md` pins it: a long numbered
  region splits cleanly between its sentences rather than being forced into a
  mid-word hard cut. review-v2's own sentence pairing ignores list-item
  markers, so attribution does not shift by one when a translation numbers
  items the source does not (MY-355).

### Translation

- Paragraph regrouping of a context-mode answer into the source's paragraphs
  now refuses two layouts instead of rewriting the blank lines. A layout whose
  paragraph breaks cross the source's — where one side keeps a break that the
  other drops before dropping one of its own — is left alone, because no
  grouping of the answer's lines keeps both sides' paragraphs; and an answer
  whose line shares show a merge plus a split, detected from the running share
  of the text and from a line that grew by half within six lines of one that
  fell by a third, is left alone too, because those lines no longer answer
  their own source lines. A refused answer keeps the model's own blank lines,
  because a rejected regrouping returns the answer unchanged. The criteria were
  frozen in `docs/eval/paragraph-layout-criteria.md` first, and
  `scripts/verify_paragraph_regroup.py` replays them against the stored D-003
  answers (MY-359).

### Compatibility and distribution

- The Web and Windows contract pins move to Web `v0.4.0` (`7cfbc4d5`) and
  Windows `v0.6.0` (`eaceb8bb`), the two clients of the `wuwaterm-manuscript-v4`
  format: it sends `X-WuwaTerm-Review-Features: dense-128,reason-v1` and stores
  the 128-finding page with a reason on each not-evaluated finding, which is
  what this release serves. `contracts/web-ref.txt`, `contracts/windows-ref.txt`,
  the `split_web_revision` / `split_windows_revision` values in
  `contracts/ci-source-epochs.json` and the matching assertions in
  `tests/test_ci_source_epoch.py` carry them together; no Core API version,
  OpenAPI shape or translation behaviour changes with the pin.
- Every LLM request byte, term lock and reference list is identical to 0.9.2,
  and the builder and the `terms.db` it produces are unchanged, so an install
  keeps the database it built. The review feature header and the larger body
  ceiling are additive on the wire, and the matcher basis label is the one
  stored value that changes.

## 0.9.2

### Provider Compatibility

- An OpenAI-compatible endpoint that rejects provider-specific reasoning
  fields now says so instead of failing as an ordinary HTTP error. An HTTP 400
  whose `error` object has `code: "unsupported_parameter"` and `param` exactly
  `thinking` or `reasoning_effort` gets the diagnostic detail
  `unsupported_thinking` or `unsupported_reasoning_effort`, and the server
  warning names only that parameter, the two configuration variables and the
  accepted alternative. The provider's message, the source text, secrets and
  the request URL are never copied into it, and an error whose message merely
  mentions thinking does not qualify. The failed request still makes one POST:
  WuwaTerm does not retry it, remove the field, or infer support from a model
  name, and the user-facing unavailable notice and the HTTP 503
  `llm_unavailable` envelope are unchanged.
- To keep translating against such an endpoint, set
  `WUWATERM_TRANSLATION_THINKING_ZH_EN=omit` for Chinese into English or
  `WUWATERM_TRANSLATION_THINKING_EN_ZH=omit` for English into Chinese, or use a
  provider that supports the requested field. `omit` sends neither reasoning
  field and hands control to the provider default, which is not the same as
  disabling thinking. Endpoints that accept the 0.9.1 defaults keep receiving
  them, so translation strategy, prompts and the dictionary are unchanged from
  0.9.1.

## 0.9.1

### Translation

- Long translations keep the source's paragraph breaks when the model kept
  the lines but dropped or added blank lines: on a request with a context
  (API requests that send `context`, and every segment of long text,
  including Telegram trusted messages over 2,000 characters), an answer with
  the source's non-empty line count but a different paragraph count is
  regrouped into the source's paragraphs. The lines and their order are
  unchanged; an answer whose line count differs is returned as before, with
  no extra model call. Calls without a context are unchanged (MY-231).
- Chinese-to-English translation requests now send thinking disabled by
  default, which removes the long-segment timeouts into English. Measured on
  the evaluation development set with the same requests as the `disabled`
  arm on that arm's dictionary (the 0.9.0 dictionary changes one D zh→en
  request, D-004 segment 1): 0 timeouts, p95 8.6 s, and Chinese-to-English
  usable paragraphs went from 38 to 122 of 128. Known regression: a
  character-mechanic name that contains a one-character resonator name (for
  example a 红椿蕊-type term) may be rendered with the resonator name, and the
  frozen M-Gold score is 664/675, below its 670 guard. To restore the
  previous behaviour, set `WUWATERM_TRANSLATION_THINKING_ZH_EN=omit`; an
  existing `.env` that already sets it to `omit` keeps `omit`.
  English-to-Chinese keeps `omit`. A blank or unknown value (the latter
  logs a warning) now falls back to that direction's default, which into
  English is `disabled`; in 0.9.0 both fell back to `omit`. The standalone
  Telegram bot gets this default only after its Core pin moves to a release
  that contains it, and an install whose `.env` was copied from
  WuwaTerm-Telegram's `deploy/env.example` (which sets `omit` explicitly)
  keeps `omit` until that file changes.

### Delivery And Deployment

- The self-host installer of a v0.9.1 checkout defaults to Web `v0.3.1` and
  Telegram `v0.3.0`; a v0.9.0 checkout defaulted to Web `v0.2.0`, which
  rejects manuscript v3 files, and Telegram `v0.2.10`. `deploy/setup.sh` takes
  the installed product tags from `contracts/products.json` when it can read
  it, and this release records those two tags there, so `--with-web` installs
  Web `v0.3.1`, `--with-telegram` prints the Telegram `v0.3.0` steps, and the
  `DEFAULT_WEB_VERSION` and `DEFAULT_TELEGRAM_VERSION` constants agree.
  `WUWATERM_WEB_VERSION` and `WUWATERM_TELEGRAM_VERSION` still choose another
  published tag, which is how a v0.9.0 checkout is paired with Web `v0.3.1`
  or Telegram `v0.3.0`. Telegram `v0.3.0` pins Core `v0.9.0`.

## 0.9.0

### Terms And Dictionary

- The builder imports the pinned `Area_<n>_Title` keys that no
  `area/area.json` row references as locations, so place names such as
  拉贝尔学部 / Rabelle College and the rest of the Startorch campus reach
  `terms.db` (21 rows on the pinned data; 15 carry names the dictionary
  lacked, 14 distinct pairs). English-to-Chinese locks only the exact
  "Academia Hall", not lowercase "academia hall" (#267).
- A complete four-tier item family in `item/iteminfo.json` (初级X / 中级X /
  高级X / 特级X with "Basic Y" / "Medium Y" / "Advanced Y" / "Premium Y")
  adds its base pair as a derived item row (`tier-base:<basic id>`), unless
  X or Y is already a surface of another record: 14 rows on the pinned
  data, such as 密音筒 / Sealed Tube and 能源核心 / Energy Core. "Energy
  Cores" now locks the whole material instead of leaving "Energy" and
  locking 核心 / Core. A surface another record pairs differently already
  names something else, so its base is not derived: on the pinned data
  that drops only 调谐器 / Tuner, and bare "Tuner" stays the speaker
  调音师 / Tuner contextual reference it was before, also where it means
  the item; "Basic Tuner" and the other tier names still lock. The
  free-text exclusion metadata of the pinned build is unchanged (#267).
- A Chinese surface that only these area titles and derived item bases
  carry is reference-only in Chinese free text, with or without a model (28
  surfaces on the pinned data; one an existing record also carries, such as
  泊金港, locks as before). With a model, Chinese-to-English translation
  hands it over as a contextual reference, so the everyday 教学楼
  ("teaching building") is a hint the model weighs against the sentence.
  Without a model the text keeps it as written instead of turning it into
  "Academia Hall", and a line starting "教学楼：" is not rewritten as a
  speaker name. It still owns its span, so 核心 / Core inside 能源核心 is
  no longer locked or referenced on its own. A query that is only the name,
  such as 教学楼 alone, is still a dictionary lookup and returns Academia
  Hall (#267).

### Compatibility and distribution

- The Web and Windows contract pins (`contracts/web-ref.txt`,
  `contracts/windows-ref.txt`) and the split revisions in
  `contracts/ci-source-epochs.json` move to the main commits that carry
  manuscript v3 (`wuwaterm-manuscript-v3`, resumable long-manuscript review).
  `contracts/products.json` declares v1, v2 and v3 as the manuscript formats
  the clients use, and ADR 0015 records that the v3 segment-result rule
  supersedes part of its imported-history rule. No Core API, review or
  manuscript behavior changes; the shipped Windows 0.4.2 and Web 0.2.0
  records are unchanged (#264).

### Translation

- New `WUWATERM_TRANSLATION_THINKING_ZH_EN` and
  `WUWATERM_TRANSLATION_THINKING_EN_ZH` settings for the reasoning field a
  translation request carries, one per direction (Chinese into English,
  English into Chinese). Both default to `omit`: no field is sent, the
  request is unchanged, and the provider default applies. On DeepSeek that is
  high-effort thinking, and a long segment can outlast the 45 s model
  timeout, which happens only into English. `disabled` sends
  `thinking: {"type": "disabled"}`; it was measured to remove those timeouts,
  but lowered translation quality into Chinese and into English let a
  one-character name be applied to an ordinary word, so it is not the
  default. `low` and `high` turn thinking on at that effort. The settings
  apply to plain and HTML translation on both surfaces and not to semantic
  review, which keeps `WUWATERM_SEMANTIC_REVIEW_THINKING`. A blank value is the
  default; an unknown value logs a warning naming the variable and uses
  `omit` (#266).

### Evaluation

- `docs/adr/0020-held-out-usability-evaluation.md`,
  `docs/eval/usability-judging.md` and `scripts/eval_usability.py` freeze how
  paragraph usability is measured on held-out manuscripts and score the
  judgments afterwards. The script imports nothing from Core and nothing at
  runtime calls it, so no service behavior changes (#263).

### Delivery And Deployment

- `deploy/migrate-layout.sh` can be run again after a run was cut off between
  writing `releases/r1/.release-commit` and hiding it from git. The clean
  checkout gate refused that rerun because of the untracked marker, the dry
  run included. The gate now overlooks exactly that one entry, and only when
  it is a regular file holding the checkout's HEAD; a marker with other
  content, a link, or any other untracked file is still refused and left
  untouched. The rerun then installs the git exclude and finishes (#262).

### Review

- `review-v2` no longer leaves every term unassessed when the source and the
  translation split into different numbers of sentences. A translation that
  writes a list marker like "I." where the source has "一、" made the counts
  differ, and without a sentence mapping every finding was `not_evaluated`: in
  a long manuscript most terms had no verdict. When the counts differ and the
  request carries no alignments, review now pairs paragraphs (the
  segmentation-v1 paragraph regions) if both sides have the same number of
  them. Sentences pair one to one inside a paragraph whose counts agree, and a
  paragraph whose counts still differ is judged as one region. In that region
  a term is left `not_evaluated` when the paragraph holds fewer qualified
  occurrences of its official forms than there are mentions competing for
  them, so an ambiguous repeat is never credited or blamed, a confirmed pair
  included. Mentions compete when their accepted forms, singular and plural
  variants included, can take the same target span. On every path the
  longest match now wins: an occurrence inside an occurrence of a longer form
  some mention still asserts, or of a longer form among the mention's own
  candidates ("Echo" inside "Echo Set"), no longer counts for the shorter
  form, so a missing 声骸 next to 声骸套装 is `needs_review` instead of
  verified on part of "Echo Set". A term dismissed as `not_a_term`, an
  unresolved ordinary word and another mention's unselected candidates
  reserve nothing. Apart from that,
  verdicts on pairs with equal sentence counts and on explicitly aligned pairs
  are unchanged. Every `not_evaluated` finding now carries an
  internal reason (`not_a_term`, `ordinary_word`, `no_target_region`,
  `found_outside_region`, `ambiguous_repeat`) that is not on the wire, so the
  response shape is unchanged. The matcher label moves to
  `wuwaterm-cjk-matcher-v7`, because the same input now gives a different
  report: saved manuscript-v3 segment results and stored resolution contexts
  that carry v6 go stale and are re-reviewed, and matching choices reconfirm
  automatically (#265).

## 0.8.7

### Delivery And Deployment

- Recovery runs the tools of the release that was invoked, not the ones
  `current` names. A failed update deliberately leaves `current` on the
  serving release, so the absolute `--recover-full` and `--recover-runtime`
  commands the updater prints used to run another release's tools, with a
  different journal fingerprint and a different HEAD. Both modes now run from
  the checkout their script belongs to, `WUWATERM_DEPLOY_ROOT` still names one
  explicitly, and the printed commands and `docs/deployment.md` use the
  absolute release path so they work unchanged in a fresh shell.
- A completed transaction and `current` are settled as one binding, from the
  side that run actually settled. The entry reads the one structured outcome
  line its own tool prints (`old-verified`, `new-verified`, `no-journal`)
  instead of an exit status, which cannot tell "needs no move" from "cannot be
  authenticated". Only a certified new binding, or a run that found no record,
  may move the link, and moving it still requires the served commit proven
  from the pointer, that commit's immutable manifest, the live database and
  every present surface, plus a release whose marker and clean HEAD carry it.
  An old-side restore moves nothing: it certifies nothing about the candidate,
  so a link that does not name the restored commit stays where it was and the
  refusal names the entry that settles it. A verified rollback is still a
  success, including the per-surface old images and the migrated host that the
  single-image prover cannot re-express, and a runtime recovery of a journal
  that had already committed now finishes its entry instead of failing. The
  structured line is an internal option (`--settle-result`); ordinary
  invocations keep their text output. A committed candidate whose marker was
  removed is no longer read as "no release carries it", every read the
  settlement needs refuses instead of counting as absent or clean, and
  repeating a completed recovery is a no-op that says only what it verified.
- `deploy/migrate-layout.sh` decides both temporary links (`.current.new` and
  `telegram/.data.new`) before the first step. A run that stopped between
  creating one and renaming it left a link already resolving to a directory,
  and the re-run's plain `ln -s` created `releases/r1/r1` inside the release
  checkout and `data/data` inside the shared data directory. The migration's
  own earlier link is now reused, anything else at that path is refused
  without being overwritten, removed or followed (the dry run included), and
  the link is created with GNU `ln -T` so even the create-then-rename window
  cannot follow one.
- This release's formal tag names Telegram `v0.2.10`. `deploy/setup.sh` takes
  the installed product tags from `contracts/products.json` when it can read
  it, and this release records Telegram `v0.2.10` there, so a fresh checkout
  prints its install steps and the `DEFAULT_TELEGRAM_VERSION` constant agrees.
  `docs/self-hosting.md` and `README.md` keep the explicit
  `WUWATERM_TELEGRAM_VERSION=v0.2.10` override for the published `v0.8.6` tag,
  which records `v0.2.9` and therefore prints that older release's steps.
  `contracts/products.json` keeps Core's own `release` on the published
  `v0.8.6` snapshot, and Telegram `v0.2.10` still pins Core `v0.8.6`: these
  deploy-script fixes ship with the Core tag and need no new Telegram release.

## 0.8.6

### Delivery And Deployment

- `scripts/component_build.py`, `scripts/component_build_isolation.py`, and
  `scripts/component_wheel_build.py` bound per-run build images: after a build
  is registered and verified, older `wuwaterm-component-build` and
  `wuwaterm-wheel-build` tags beyond the newest five per family are untagged
  (skipping any image still used by a container), and the real-Docker
  acceptance tests clean up their fixture containers (#252).
- `deploy/vps-update.sh`, `deploy/setup.sh`, and `scripts/runtime_update.py`
  detect the standalone Telegram container by its Compose service label
  (`com.docker.compose.service=wuwaterm-telegram`) in addition to the fixed
  container name, failing closed on `docker ps`/`docker inspect` errors.
  `runtime_update.py` also records `old_bot_present` in the journal so
  `_restore_old` and `--recover-runtime` re-create a stopped `wuwaterm-bot`
  container on rollback when it existed before the update (#253).
- `deploy/release-layout.sh`, `deploy/migrate-layout.sh`, `deploy/vps-update.sh`,
  and the deployment scripts introduce the `/opt/wuwaterm` release layout
  (`releases/rN`, `current` symlink, and shared state) (#255).
- `deploy/vps-update.sh` keeps the newest five snapshots in
  `data/deployment-backups` via `deploy/backup-retention.sh`. After a
  deployment commits, older snapshot files are removed while the snapshot
  just written and any unrelated files stay (#256).

### Terms And Dictionary

- Rebuilt 3.7 dictionary grows to 12,054 rows (+67 against 0.8.4, 0 removed)
  with 3.7 official announcement, system, and WavesLine (飞讯) terms,
  `english_plural.number_variants()` singular/plural alignment for
  zh-exclusion measurement (keeping `海蚀` lockable) and `zh -> en` review,
  and `wuwaterm-cjk-matcher-v6` (#257).

## 0.8.5

### Delivery And Deployment

- A published WuwaTerm-Telegram component bundle can be verified and acquired
  from this checkout again. `scripts/component_artifact.py` read a saved image
  archive as OCI only, but `docker image save` writes whichever schema its
  store produced: the v0.2.8 archive is an OCI index whose descriptor names a
  Docker v2 manifest and carries a `config.digest` annotation, so the verifier
  refused it as an unexpected index annotation. Both media types from either
  schema are read now, that annotation is cross-checked against the manifest's
  own config descriptor instead of being trusted or refused outright, and a
  descriptor that names a different schema than the blob it addresses is
  refused. `scripts/build-delivery.sh` passes `--provenance=false --sbom=false`
  when BuildKit is the builder, as the Telegram builder already did, so a
  locally built bundle keeps a single manifest.
- `deploy/vps-update.sh` publishes a release without resurrecting a surface
  the operator retired. The success path ran `compose up -d` for `wuwaterm`
  and `wuwaterm-api` unconditionally, which restarted the legacy in-Core bot on
  any host that had stopped it — the state this project now runs in, with the
  standalone Telegram product serving instead. Each surface now follows the
  running state the deployment found: a retired surface is re-created stopped
  (`compose create --pull never`) so its image reference still moves with the
  release, an absent one stays absent, and only the surfaces that run are
  smoke-checked, verified by `State.Running` and image id, and reported. A
  deployment that found no running surface refuses instead of guessing, and so
  does one where `wuwaterm-bot` and a standalone `wuwaterm-telegram` are both
  running — the dual-poller state that duplicates every update.
- `scripts/full_update.py` confirms a stopped or absent surface on the new
  binding after pointer publication, symmetrically with the old binding it
  already verified: the confirm step required both containers running, so a
  legitimately retired surface left the journal armed and forced
  `--recover-full`.
- `scripts/runtime_update.py --runtime-only` handles an API-only host. It
  required both containers running, which is no longer the shape of a
  maintained deployment; it now refuses the dual-poller state, updates the
  API, and leaves a stopped `wuwaterm` on the new image without starting it.

### Release And Documentation

- `deploy/setup.sh` names the current releases. The Telegram tag it printed
  (`v0.2.0`) and the Web release it downloaded (the repository's newest) were
  separate literals inside the script; both defaults now come from
  `contracts/products.json` when that file is present, and
  `WUWATERM_WEB_VERSION` accepts a release tag or `latest` under the same
  validation as `WUWATERM_TELEGRAM_VERSION`.
- `docs/products.md`, `docs/self-hosting.md`, `README.md`, `README.zh-CN.md`
  and `docs/release-checklist.md` name the published versions they recommend
  (Telegram 0.2.8, Windows 0.4.2, Web 0.2.0), and the Core `adoption_note` in
  `contracts/products.json` no longer says both that 0.8.4 runs in the legacy
  `wuwaterm-bot` and that the legacy bot is stopped.

### Evaluation Receipts

- An absolute row counts each path's own judged verdicts. When one side of a
  gold item was still pending, the row counted neither side, so an existing
  label was reported as `not_judged`: with old at 30 `correct` and new at 29
  `correct` plus one pending, the old path printed 29 `correct` /
  1 `not_judged`. Each side now counts its own labels, and the pair-level
  comparison keeps its both-sides rule unchanged.

## 0.8.4

### Terms And Dictionary

- The builder now imports the complete pinned official `Term<n>_Title`
  glossary, not only the curated `CORE_TERM_KEYS`: 651 additional exact
  Chinese/English pairs reach `terms.db` (about 11,987 rows in the production
  build). The five curated keys remain authoritative and are not duplicated.
  No API shape, prompt, evaluator, retry policy or data pin changes. The only
  OpenAPI change is the version string.

## 0.8.3

### Terms And Dictionary

- Four exact official names that the Term/Influence text tables carry but the
  BinData specs did not register are now pinned: `无音区` / `Tacet Field`,
  `索拉里斯` / `Solaris`, `瑝珑` / `Huanglong` (category `location`) and
  `残星会` / `Fractsidus`. No API shape, prompt, evaluator, retry policy or data
  pin changes. The only OpenAPI change is the version string.

## 0.8.2

### Terms And Dictionary

- `扶风转标` (`MapMark_170100_MarkTitle`) is pinned to the official
  `Gravity Calibrator` and enters lookup and sentence locking as a `location`
  term. The pair comes from the unchanged 3.7.0 TextMap; no data pin, API
  shape, evaluator, prompt, retry policy or runtime behavior changes. The only
  OpenAPI change is the version string.

## 0.8.1

### Highlights

- A provider that stops at a length cap no longer passes the surviving prefix
  off as a finished translation. The response reader checked only that the
  content was non-blank and never looked at `finish_reason`, so a cut-off
  answer came back from `/v1/translations` as HTTP 200 with `kind="llm"` and
  half a sentence. A choice that stopped on `length` (or the Anthropic-style
  `max_tokens` that some OpenAI-compatible gateways echo) is now refused as
  unusable model output: the public error code is the existing
  `llm_unavailable` (503), semantic review still answers `not_reviewed`, and
  the HTML paths keep their one-plain-retry rule.
- Evaluation receipts no longer report a met gate they cannot support. An
  undecidable verdict counted as zero errors, so official terms that were
  wrong in both the old and the new path still met `M_official_terms`, and a
  group with no samples at all met `M_reference_negation_number`. Undecidable
  verdicts now sit on the not-correct side of the comparison, a group with no
  items is `not_executed` instead of met, and every receipt carries the
  absolute correct, wrong, undecidable and not-judged counts beside the gates.
- `./deploy/setup.sh --with-telegram` no longer installs the deprecated inline
  bot from this checkout. The maintained bot is its own product
  ([WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram)), so the
  flag now prepares the join between the two installations and prints that
  product's own install steps. The inline bot stays available behind the
  explicit `--with-legacy-bot`.

### Correctness

- A provider-declared truncation is an incomplete translation, not a success
  (#223). `_extract_llm_content()` now refuses a choice whose `finish_reason`
  is `length` or `max_tokens` with `LLMTranslationError(reason="invalid_response",
  detail="truncated_output")`, which keeps the public `llm_unavailable` (503)
  code, leaves semantic review at `not_reviewed`, and applies no differently to
  the HTML paths' single plain retry. A missing field, `null`, `stop`,
  `tool_calls`, `content_filter` or a value the transport does not know keeps
  the previous behaviour, where only the content is judged. No prompt, retry
  policy, temperature or API schema changes.
- Evaluation gates describe what was measured (#222). An undecidable verdict is
  counted per path and joins the not-correct side, so it can no longer pass a
  gate as a zero-error sample; an evaluation group with no items is
  `not_executed` — neither a pass nor a failure — and is reported apart from
  both. The same accounting now covers `Mprime_same_sense`,
  `Mprime_led_astray` and the `M_precision` denominator, and a review-shaped
  gate with no completed review is not executed instead of met. The regression
  gates keep their meaning, and no threshold or minimum sample count moved.
- Each evaluation receipt carries an absolute section next to the gates: the
  denominator and the correct, wrong, undecidable and not-judged counts for
  every path, plus the state of every gate the design defines. An occurrence
  judged led astray and undecidable at the same time used to be counted in both
  buckets, which could make a row's correct count undercount its denominator;
  a judged occurrence now lands in exactly one of correct, wrong and
  undecidable, and a test asserts the four labels sum to the denominator for
  every absolute row (#224).

### Terms And Dictionary

- A single-character resonator name no longer gets a second, overlapping
  reference (#203). When a longer selected span already covers the character —
  a quoted speaker such as `「心」`, or a title that happens to contain it — the
  translator used to add a naked `心 -> Hsin` reference for the same character
  as well, so the model was told that one character was two different things in
  one place. The quoted span keeps its own reference, a separate later mention
  still gets one, and protected markup keeps its coordinate mapping.
- The brand term `飞讯摆件` is registered as a core term (`WavesLine Decor`),
  so it locks as an official name instead of passing through as free text
  (#205).
- The complete 3.7 version title `镜锁妄世，心照红尘` is registered as a core
  term with its official English (`Prism's Illusion, Heart's Illumination`),
  instead of a partial title (#207).
- Prepared text is NFKC while dictionary surfaces are stored raw, so a surface
  written with full-width punctuation — the version title above, for one —
  never occurs verbatim in the text the application actually translates. The
  runtime now also locates that pure NFKC spelling when it differs, and only
  then: every surface that already owns the spelling must restore the same
  official pair, and neither the raw surface nor the spelling may be excluded
  (#206). The builder's corpus measurement, the free-text exclusion mining,
  protected markup and every other caller keep exact matching, so exclusion
  metadata and the default selector do not move.

### Maintenance

- The CA bundle the bot and API trust for TLS was pinned below an advisory. The
  lock carried `certifi` 2026.6.17, which still ships the emSign ECC Root CA
  chain whose intermediates had compromised keys
  (GHSA-6q48-6c7w-9gw2 / PYSEC-2026-4320, critical). `certifi` is transitive
  through `httpx`, which is what opens TLS to Telegram and to the configured
  model endpoint, so the vulnerable bundle was in the runtime image, not just
  in the dev toolchain. The floor is `>=2026.10.19` — not 2026.10.18, which
  dropped every emSign root, including the ones that were never compromised —
  and the lock resolves 2026.10.23 (#216).
- `python scripts/validate.py` failed at the pytest step on a clean checkout
  unless something happened to inherit file descriptor 9 (#219). With the
  descriptor free, pytest's own capture took that number and the artifact
  fixture closed it, so setup and teardown both raised `OSError: [Errno 9] Bad
  file descriptor`. The parking now happens around the call that needs the
  descriptor closed, so the local gate runs everywhere. Production guards are
  untouched: the same entry points still refuse an inherited descriptor 9,
  and a test still opens one and asserts the refusal.
- `deploy/vps-update.sh` picks a Python 3.11+ interpreter instead of whatever
  `python3` is (#202). Debian 11 ships 3.9, and admission failed with a
  `TypeError` (`Path.stat(follow_symlinks=)`) on both the 0.7.1 and 0.8.0
  deploys. `WUWATERM_DEPLOY_PYTHON`, or the first of `python3`, `python3.13`,
  `python3.12` and `python3.11` that is 3.11+, now runs every helper, recovery
  included, and a clear message replaces the traceback when none exists.

### Delivery

- The documented first install no longer hands the operator a different
  program from the released and maintained one (#225). `--with-telegram`
  resolves the Telegram product, prints its install steps with this
  installation's database path filled in, and starts no bot;
  `--telegram-dir <checkout>` copies `data/terms.db` and writes that
  checkout's `.env` (mode `0600`, bot keys only); `--with-legacy-bot` keeps the
  old inline-bot behaviour with a deprecation warning; `--status` reports the
  product and the inline bot separately. The Compose service is unchanged on
  purpose: a profile gate would make `compose config --hash` answer "no such
  service: disabled", which is what the adoption and update paths resolve a
  service with.
- A dependency with a high or critical advisory now fails CI instead of
  shipping (#218). `uv lock --check` proves the lock matches `pyproject.toml`;
  it never reads advisories, and nothing was red while the lock still pinned a
  bundle carrying a critical one. A workflow exports what the runtime image
  actually installs (`uv export --frozen`, every extra) and runs `pip-audit`
  over it: critical and high exit non-zero, medium and low are printed with
  package, advisory ID and fix version, and severity is read from OSV because
  pip-audit does not report it. An unreadable severity blocks rather than
  passing.
- The audit refuses a report that does not cover the whole export (#221).
  pip-audit audits inside its own virtualenv, so a pin pip answers "already
  satisfied" — `pip`, `setuptools`, `wheel`, `packaging` — is silently never
  looked at. A pin selected on this platform that the report does not cover is
  now an error naming the package and version, pip-audit's own bootstrap pins
  are named in a warning on every run, and the export must still carry the
  pins every export of this lock carries, so a truncated export cannot agree
  with a truncated report. The summary also spells its advisory count
  correctly (#220).

### Developer Experience

- The validation entry gained two gates and the documentation for them: `mypy`
  over `src/wuwaterm` with eight modules on a documented baseline, and an
  opt-in `--cov` run with an 88% regression floor, both described in
  `docs/validation.md` and `CONTRIBUTING.md` (#210, #212, #214). A new test
  module pins the step list, the flags and the failure behaviour of
  `scripts/validate.py` so the gate cannot drift silently (#213). The
  semantic-evaluation harness gained opt-in direct translation baselines with
  canonical request identity and cache checks; they stay inactive unless
  enabled (#204).
- CI dropped a job-level `cache-mode` key GitHub silently ignored, and the
  comment now says what the job actually does (#209). The README, support
  matrix and product ledger describe the published Windows v0.4.0 and Telegram
  v0.2.0 releases and the pins they depend on (#215).

### Compatibility and distribution

- No request or response shape changes. The only OpenAPI change is
  `info.version`: the truncation fix reuses `llm_unavailable` (503), semantic
  review still answers `not_reviewed`, and `/v1`, `review-v1`, `review-v2` and
  `wuwaterm-manuscript-v1` are otherwise untouched.
- Term matching can now lock a span that `0.8.0` passed through as free text:
  the two new core terms and the NFKC spelling comparison. Text containing
  them can come back translated differently from `0.8.0` by design; existing
  exclusions still apply, and the default selector, the builder's corpus
  measurement and the protected-markup path are unchanged.
- The first-install entry changed meaning. `--with-telegram` starts no bot and
  prints another product's steps, so a script that relied on it starting
  `wuwaterm-bot` must pass `--with-legacy-bot`, and `--status` now reports the
  two separately.
- Source version is `0.8.1`; `uv.lock` and the OpenAPI snapshot are regenerated
  with it. `contracts/products.json` / `docs/products.md` record `0.8.1` as
  `release_prepared` against `6a3ec3a` and the published assets after
  publication; `v0.8.0` stays the recorded published release until then.
- Telegram 0.2.0 pins the published Core `v0.8.0` wheel, and this release does
  not move the Web `v0.1.1` or Windows `v0.3.0` CI pins; the CI contract jobs pass
  against them. Windows `v0.4.0` is the latest public client, not the pinned
  validation input. These fixes reach Telegram users only after its
  `core-lock.json` moves and a Telegram release follows.

## 0.8.0

### Highlights

- Long texts keep their separators. A text over the per-call limit used to be
  cut at a hard boundary and the pieces were joined with an invented `\n`, so a
  translated post could gain line breaks the author never wrote. Core now cuts
  with `segmentation-v1` on the text as submitted and copies every separator
  verbatim. The rule text is [docs/segmentation-v1.md](docs/segmentation-v1.md);
  the Web, Windows and Telegram clients port it and run the same fixtures from
  `contracts/segmentation-v1.json`. `splitter` is still accepted and ignored.
- Translations can carry document context (`translation-context-v1`).
  `POST /v1/translations` accepts an optional `context` with the previous
  segment's source and translation (`before`) and up to 12 earlier choices the
  user made in the same manuscript (`precedents`). The context is read-only
  guidance for the model: it helps with references, negation and numbers, and
  it never overrides an official term. Unknown keys are refused and the
  response shape is unchanged.
- Semantic review is available as an experimental, opt-in feature
  (`semantic-review-v1`). `POST /v1/semantic-reviews` asks the model to compare
  one Chinese and English segment and returns issues anchored to exact slices of
  the submitted text, with the review-v2 term effect attached. It is off by
  default and public deployments should leave it off: in the maintainers'
  evaluation on official Chinese/English pairs it flagged more differences than
  the accepted limit, most of them legitimate localization rewrites. Set
  `WUWATERM_SEMANTIC_REVIEW_ENABLED=1` only if your users accept that noise.
  While it is off, the endpoint answers `llm_unavailable` (503) without calling
  a model.
- `GET /v1/capabilities` lists the optional features a server offers, so a
  client can hide what is missing. `translation-context-v1` is listed whenever a
  model is configured; `semantic-review-v1` only when the switch is on as well.
  A server that predates the endpoint answers 404, which clients treat as no
  optional capabilities. It is a meta-scope call and does not spend the business
  allowance.

### Added

- `POST /v1/semantic-reviews`, `GET /v1/capabilities` and the optional
  `context` field of `POST /v1/translations`, documented in
  `docs/api/openapi.json`, with synthetic fixtures under
  `contracts/semantic-review-v1/` and `contracts/segmentation-v1.json`.
- `WUWATERM_SEMANTIC_REVIEW_ENABLED` and
  `WUWATERM_SEMANTIC_REVIEW_TIMEOUT_SECONDS` (default 75). A semantic review has
  its own 75 s timeout, independent of the 45 s translation timeout.
- One log line per model attempt (`llm call purpose=... outcome=... status=...
  elapsed_ms=...`), carrying no URL, key, model name, prompt or output, so a
  provider invoice can be reconciled against calls.
- ADR 0018 (semantic review) and ADR 0019 (document context and human
  precedents); the privacy and self-hosting guides describe what is sent to the
  model for each feature.

### Changed

- A request without `context` sends exactly the model request that 0.7.x sent;
  the translation request bodies are covered by byte-for-byte tests. Existing
  `/v1`, `review-v1`, `review-v2` and `wuwaterm-manuscript-v1` behavior and
  fields are unchanged.

### Fixed

- Long Telegram posts and API translations over the per-call limit no longer
  gain a `\n` where two pieces were joined.

### Compatibility and distribution

- The API change is additive. The Web 0.1.1 and Windows 0.3.0 clients that the
  Core CI pins keep working and simply do not see the new capabilities.
- The Telegram product pins an exact Core wheel; Telegram 0.1.1 stays on Core
  0.7.0 and is not installed together with this release.
- Source version is `0.8.0`; `uv.lock` and the OpenAPI snapshot are regenerated
  with it. `contracts/products.json` / `docs/products.md` record the published
  release with its asset digests after publication.

## 0.7.2

### Highlights

- `--with-web` starts on the first attempt on a host whose Docker refuses to
  create a mountpoint inside a read-only mount. The installer mounted the
  bundle at `/app:ro` and the Web data directory at `/app/data:rw`, and the
  extracted bundle has no `data/` directory of its own, so Docker 29.1.3 had
  to create that mountpoint inside the read-only parent and failed with
  `create mountpoint for /app/data ... read-only file system`. The Web runtime
  reads `WUWATERM_LOCAL_DB_PATH`, so the host data directory is now mounted at
  that file's directory: the default is
  `/var/lib/wuwaterm-web/pool.sqlite3`, outside `/app`, and it matches the path
  the published bundle's own self-hosting guide uses. A full cold run of
  `./deploy/setup.sh --with-web` exits 0 and reports `web health: ready`,
  including the upstream data build, the API image pull, the Web package
  download and the container start.

### Fixed

- `deploy/setup.sh` derives the Web data mount from `WUWATERM_LOCAL_DB_PATH`
  instead of assuming `/app/data/pool.sqlite3`. A `web.env` written by an
  earlier installer still names that path and keeps working, because a path
  under `/app` gets its mountpoint created inside the extracted bundle before
  the container starts. A value that is not absolute, or that names no file
  below a directory, is refused rather than mounted somewhere unintended.
  The host directory is unchanged: it stays `state-web/data/`.

### Compatibility and distribution

- `/v1`, `review-v1`, `review-v2` and `wuwaterm-manuscript-v1` are unchanged;
  nothing in this release changes a request or response shape.
- Source version is `0.7.2`; `uv.lock` and the OpenAPI snapshot are regenerated
  with it. `v0.7.1` was published from commit `c1d6843` and does not contain
  this fix, so `--with-web` from that tag meets the mountpoint failure on a
  host that refuses the nested mount. `v0.7.2` is published from the commit
  that carries it, which is what checking out the newest published tag
  installs; `contracts/products.json` / `docs/products.md` record both
  releases with their asset digests.
- The Web workbench remains a separately released product. This release ships
  the installer fix and the verification path for the published
  `manifest-{root|prefix}.json` package, not a Web package.

## 0.7.1

### Highlights

- `--with-web` installs the package WuwaTerm-Web actually publishes. The path
  was written before that project had a release, so it read `start`, `port` and
  `health_path` fields the published `manifest-{root|prefix}.json` does not
  contain, and probed an endpoint the bundle does not serve. It now reads
  `archive.name`, verifies the manifest and archive digests against
  `SHA256SUMS-{root|prefix}`, runs the bundle's `bundle/start.mjs`, refuses a
  package built for another URL prefix, and probes readiness through the edge
  gate it is actually behind (`X-WuwaTerm-Edge`, then `/api/pool`).
- `deploy/setup.sh` no longer reports a first install as adopted when adoption
  failed. A clean host has no legacy `.deploy_commit`, so
  `deploy/product-update.sh adopt` refuses — after creating `.deployments/` and
  its lock file. The installer read that directory as proof of adoption and
  said `updates: adopted`, then skipped the retry on every later run; it now
  reads the deployment pointer and the manifest it names.
- The self-hosting backup, restore and cross-host steps cover `state-web/`. A
  self-hosted Web workbench keeps its origin, edge secret, device token and
  admission pool there and records the port it started on, so a host moved
  without those lost its edge gate, its Core credential and its quota pool
  while the backup looked complete.

### Fixed

- `deploy/setup.sh` decides adoption from state, not from a directory:
  `is_adopted()` requires a `.deploy_current` deployment id, `.deploy_commit`,
  and the product manifest `.deployments/products/<id>.json` (or the runtime
  journal) that id names, both in `maybe_adopt()` and in `report_status()`.
  `--status` on a host whose adopt never completed now reports
  `updates: not adopted`, and re-running the installer retries instead of
  claiming the metadata is already there.
- `review-v2` qualifies a single-character source mention with the same test
  the translator applies before it hands the character to the model: unless an
  ordinary word covers the character, it is a term mention. `欢迎椿` and
  `快找椿` were how a model was given `椿 -> Camellya` to use, and a
  mistranslation there produced no finding at all because review reused the
  narrower sentence-locking whitelist. `香椿`, `臭椿`, `椿树`, `椿芽`, `春椿`,
  `椿木` and `椿皮` remain ordinary words on both sides, and the target-side
  rule is unchanged. The widening stops at `心` (`Hsin`), the 3.7 dictionary's
  other single-character resonator and also the everyday word for heart, mind
  or core: it keeps the narrow name-context rule, so `心很重要` and `她的心很痛`
  are neither referenced to the model nor reported. The canonical matcher label
  becomes `wuwaterm-cjk-matcher-v5` on the same lexicon slice, so stored opt-in
  resolution contexts carrying the v4 hash go stale by the existing freshness
  rule and need confirmation; legacy three-key contexts and `review-v1`
  judgments are unchanged.
- `docs/self-hosting.md` and `docs/deployment.md` name `state-web/web.env`,
  `state-web/device.token`, `state-web/web.port` and
  `state-web/data/pool.sqlite3` where they describe where state lives, back it
  up — the pool through SQLite's own online backup, like the credential store —
  and restore it, including the archive that carries a host's state to a new
  machine and the `--with-web` re-run that keeps the existing edge secret and
  device credential valid.

### Compatibility and distribution

- `/v1`, `review-v1`, `review-v2` request and response shapes and
  `wuwaterm-manuscript-v1` are unchanged. `review-v2` verdicts can differ for a
  one-character Chinese resonator name in a context the narrow lock whitelist
  used to drop: it can now be `needs_review` where it was previously not
  reported at all. `心` keeps its name-like-context requirement, so ordinary
  prose containing the character is still not reported; the same rule now
  decides whether it reaches the model as a reference, so `心很重要` no longer
  carries an `心 -> Hsin` hint. The `matcher_revision` value changes, which is
  what makes a stored resolution context stale rather than silently reused.
- Source version is `0.7.1`; `uv.lock` and the OpenAPI snapshot are regenerated
  with it. `v0.7.0` was the published Core release while this source was being
  written; `v0.7.1` was published from commit `c1d6843`, and
  `contracts/products.json` / `docs/products.md` record that release with its
  asset digests.
- The Web workbench remains a separately released product. This release ships
  the installer and verification path for its published `v0.1.0` package, not a
  Web package.

## 0.7.0

### Highlights

- Translation now uses the dictionary as a reference rather than an
  unconditional substitution. Every selected term reaches the model with its
  official translation and category, and the sentence decides: `Encore!` in
  prose stays an encore, `白芷` in a prescription is the herb, a tree `椿` stays
  a tree, and the same surface can carry both meanings in one paragraph.
  In-game mentions still use the official name.
- Chinese-to-English output takes the grammar the sentence needs. `共鸣者` can
  become `Resonators`, `声骸` `Echoes`, and an article agrees with the official
  English term instead of a hidden token. The saved P22 response no longer
  reads `that Resonator can activate`.
- `./deploy/setup.sh` is the supported first install: Core API only by default,
  `--with-telegram` or `--with-web` to add a surface later, `--status`/`--check`
  to inspect. It creates the directories and `.env` with safe modes, builds the
  dictionary only when it is missing, waits for `/readyz`, issues the first
  device token and, when a verified standalone Compose binary is present,
  adopts the topology for transactional updates.
- A pull request runs the Python test matrix at 3.11 and 3.14 only; `main`
  pushes and release dispatches keep 3.11–3.14.

### Changed

- Terms: the model path supplies contextual references instead of forced term
  placeholders, per [ADR 0017](docs/adr/0017-contextual-term-references.md).
  The placeholder design solved a real problem — a model could not paraphrase
  or invent an official term — but it also hid the word that decides the
  meaning and fixed the target word form. The exact problem a reference solves
  is recorded in the ADR: ordinary-word collisions (`Encore`, `白芷`, `秋水`,
  `散华`, `椿`), a single surface with two meanings, and English number and
  articles that a single replacement cannot express. This is a change of
  mechanism, not a reduction of the dictionary's role: whole-input lookup,
  exact hits, the no-model substitution path, HTML structural placeholders and
  `review-v2` term coverage keep their behavior.
- Terms: translating into Chinese keeps hard term placeholders for every
  category except names (`resonator`, `speaker`), so ordinary official nouns
  such as `声骸` cannot be paraphrased and the existing fail-closed
  placeholder diagnostics remain. Translating into English uses a reference
  for every selected term, because number and articles belong to the sentence.
- Terms: a one-character resonator name the narrow lock whitelist skips
  (`欢迎椿`, `院子里的椿`) is offered to the model as a reference unless an
  ordinary word covers the character (`香椿`, `臭椿`, `椿树`). This restores the
  hint that `欢迎椿` used to lose without forcing the name.
- Terms: sentence translation no longer synthesizes lowercase `encore` as a
  character lock, leaving ordinary uses to translation (the 0.6.1 behaviour).
  Exact dictionary sources, `Encore`, `ENCORE`, `安可`, whole-input lookup and
  speaker-prefix resolution retain their existing behavior; the reference
  mechanism now covers the remaining capitalized-ordinary-word ambiguity.

### Added

- `deploy/setup.sh`: one idempotent entry point for a new install and for
  adding a surface to an existing one. It prefers the official GHCR images and
  takes `--build-local` as the fallback, keeps an existing `data/terms.db`,
  never starts the bot unless `--with-telegram` is given and a token exists,
  and writes no secret to the terminal (`state-api/first-device.token` and
  `state-web/web.env` are mode `0600`). `--status` reports the installed
  components, the data version from `/v1/meta`, and readiness; `--check` exits
  non-zero when the API is not ready. See
  [Self-Hosting](docs/self-hosting.md#one-command-deploysetupsh).
- `--with-web` installs the WuwaTerm-Web workbench from a verified release
  package (`manifest-{root|prefix}.json` plus `SHA256SUMS-{root|prefix}`) or a
  local package, issues it a dedicated `translate,meta` device token, generates
  `WUWATERM_WEB_EDGE_SECRET`, and waits for `/api/readyz`. WuwaTerm-Web has no
  published release yet, so the command stops with that fact, before building
  any data, instead of reporting a false success. The package format is
  documented in the self-hosting guide.
- Adoption into `deploy/product-update.sh` metadata after the first install
  when a standalone `docker-compose` binary and its `.sha256` receipt exist, so
  later upgrades and restarts use protocol 2; `--no-adopt` skips it and the
  script says why it skipped.

### Fixed

- P22: Chinese-to-English sentences with a plural or a vowel-initial official
  term now read naturally (`Resonators`, `Echoes`, `an Echo`) instead of
  forcing a singular or an article the token could not justify. The exact
  request that produced the saved response is covered by a test, and a
  real-model probe on 2026-11-08 returned grammatical English.
- `Encore! The crowd cheered for another song.` no longer becomes `安可！...`;
  a paragraph mixing the name and the ordinary word keeps both meanings; the
  Chinese homographs `白芷` and `椿` are translated by context while
  `安可`/`Encore` in an in-game sentence keeps the official pair.
- An API-only installation can no longer fall into a bot restart loop started
  by the documented `up` command: `deploy/setup.sh` starts the bot only when
  `--with-telegram` is given, and refuses before starting it when
  `TELEGRAM_BOT_TOKEN` is empty.

### Compatibility and distribution

- `/v1`, `review-v1`, `review-v2` and `wuwaterm-manuscript-v1` are unchanged.
  `LockedSentence` keeps its two positional fields and gains an optional
  `references` tuple; `lock_terms`, `_lock_terms`, `select_term_spans`,
  `exact_lockable_sources`, `restore`, `_lock_protected_terms` and
  `_case_variant_sources` keep their signatures and deterministic behavior.
- A contextual term no longer fails with `missing_placeholder`; structural HTML
  drift and broken hard-locked placeholders still fail closed. A no-model
  deployment keeps the previous deterministic behaviour exactly.
- The Web workbench remains a separately released product. This release ships
  the install and verification path, not a Web package.

### CI

- Pull requests run the `pytest` matrix at 3.11 and 3.14; `main` pushes and
  release dispatches keep 3.11, 3.12, 3.13 and 3.14, which is what the release
  receipt binds. Intermediate versions stay supported.
- Review: `review-v2` now treats a bounded English plural as the official term
  in both directions. A Chinese mention that the English target answers in its
  correct plural verifies over the whole word (`共鸣者` → `Resonators`, `声骸` →
  `Echoes`, `S型还原素` → `Type-S Restoratives`) instead of staying
  `needs_review` with no span, and an English source that already carries the
  plural is a mention of its singular entry (`Type-S Restoratives` keeps the
  span it was read from and verifies `S型还原素`, and its finding id is that
  span's `start:end:text`, so a client that rebuilds the id from `source_span`
  can resolve it) instead of going unreported. An English surface the
  exclusion metadata records as an ordinary word is never pluralized (`Its`
  is not `It`), matching sentence locking, which drops those surfaces before
  selecting spans.
  The rule is the one sentence locking already used — at most one orthodox
  `s`/`es` suffix, exact dictionary surfaces and independent plural entries
  first, glued ASCII and CJK word boundaries still veto — now shared from
  `wuwaterm.english_plural` so the two paths cannot drift; an explicit
  alignment that covers only part of an inflected word cannot claim it, and
  that word then counts as an occurrence elsewhere. The canonical matcher label
  becomes `wuwaterm-cjk-matcher-v4` on the same lexicon slice, so stored opt-in
  resolution contexts carrying the older hash become stale by the existing
  freshness rule and need confirmation; legacy three-key contexts and
  `review-v1` judgments are unchanged.

## 0.6.1

### Backend fixes

- Review and matching: reject ordinary-word and cross-word CJK collisions,
  including the false certification of character `椿` inside `臭椿`, while
  retaining genuine character references. HTML-separated matches use full
  context. Report comparison no longer counts a false certification as resolved.
- Sentence translation: lock eligible English case and plural variants and
  remove stray ASCII spaces around restored Chinese terms. Existing ordinary-word
  exclusions remain; these rules are not general semantic disambiguation.
- Recovery: journal full-data updates and support explicit interrupted-update
  recovery. An uncertain container inspection fails closed instead of being
  treated as a stopped service. Source tests do not establish host adoption.

### Compatibility and distribution

- `/v1`, `review-v1` and `review-v2` remain the protocols. Matcher identity is
  opt-in; saved choices carrying an older matcher hash may require confirmation.
  Existing manuscripts remain importable and are not silently recertified.
- Public Web source and its build now live in
  [WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web). Pinned cross-repository
  metadata and label contracts remain in backend CI. This release does not
  redeploy the public Web or bundle its Node application.
- Backend releases contain a wheel, sdist, `SHA256SUMS` and release manifest,
  plus runtime/builder container images. Windows packaging is independent;
  existing client compatibility and its paused development status are unchanged.
- The dictionary source pin is unchanged. No generated databases or game data
  are distributed. Installing this version or updating an image does not by
  itself update the host's separate updater script or prove production adoption.

## Pre-split source history after 0.6.0

The notes below preserve the earlier source history. Web-only changes belong to
its separate repository and hosting releases; they are not backend release assets.

- Repository: move the public Web to [WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web), retaining immutable cross-repository metadata and label contracts. Python core, API, Bot, builder, VPS tools, private Web and Windows remain here. This source move does not deploy either service.

- Site: pin `next` to 16.4.3 and override `undici` 7.30.1, `zod` 4.6.6, and `fast-uri` 3.1.9 so the site feasibility audit no longer fails on the newly published advisories. No toolchain downgrade.

- Review: `review-v2` no longer certifies the resonator character `椿` inside the ordinary plant name `臭椿`. The same target-side compound supplement already excluded `香椿`; `椿加入队伍` and `与椿组队` stay recognized, and `椿树` stays excluded. This is not a general Chinese segmenter. The opt-in matcher hash changes with that supplement, so a stored context carrying the previous hash is stale by the existing freshness rule. `review-v1` and source/sentence locking are unchanged. Report comparison counts a constraint resolved only when the new check is `verified_constraint`, so this false certification is no longer a resolved comparison either.
- Deploy: a full-data update no longer treats a failed `docker inspect` of a service's running state as stopped. A transient failure is retried; proven absence (`No such object`) is still not-running. If the state stays unconfirmed, the update refuses before any service or database change and does not clear a recovery record. An explicitly stopped service still stays down on rollback.

- Site: repair asynchronous manuscript import ownership and edit preservation. The latest chosen file now supersedes prior in-flight reads immediately, an in-flight read cannot overwrite newer edits, choices or checks, and an obsolete read failure or completion cannot pollute the latest draft or its errors. Selecting the same file again is enabled by synchronous input reset upon selection.

- Site: the pinned `vite` dependency moves from 8.2.2 to 8.2.4, clearing the launch-editor advisories `GHSA-587h-7wmj-h5pm` (high), `GHSA-698v-4r3x-3vcv` (moderate) and `GHSA-r825-w8mm-5pxw` (moderate) that turned the site feasibility security check red. `npm audit` now reports no known vulnerabilities. No application code changes.

- Docs: the security policy now identifies 0.6.x as the current supported release line, removing the obsolete condition that v0.6.0 has not yet been published.

- Deploy: full-data updates now persist a transaction record before database promotion and provide `--recover-full` for interrupted updates. Recovery checks confined backups, database hashes, the deployment pointer and per-service image bindings; uncertain state retains the record instead of being certified as recovered. Outstanding full-data transactions block new updates, and ordinary failure rollback verifies database restoration and rollback image references before restarting services. These recovery guarantees are covered by isolated fault-injection tests, not a claim that production was damaged.

- Review: `review-v2` no longer certifies a one-character resonator name inside an ordinary compound (for example, Camellya → the `椿` in `香椿` or `椿树`). Target-side checks use the full text before applying manual alignment ranges, so selecting `Echo` inside `xEcho` cannot manufacture a word boundary. Arbitrary ranges and `review-v1` remain unchanged; the opt-in matcher basis advances to v3.
- Terms: HTML formatting no longer makes an English word fragment lockable or leaves a split plural suffix after restoration. Exact and plural boundaries use the full visible text; matches still stay inside their original formatting segment. CI now also runs the existing behavior suite on explicit Python 3.11 with the deployment lockfile and API dependencies, while retaining the floating compatibility matrix.

- Site: editing the term-lookup input now drops the `?q=` URL parameter the moment the edit invalidates the submitted lookup, so in-site links stop carrying the stale query and returning from `/limits` or `/privacy` can no longer discard the edit and automatically re-run the old lookup. The home product note in both languages now states the real refresh behavior — a refresh re-runs the URL-carried term lookup while translation and review results are cleared — replacing the stale claim that refreshing always cleared results.

- Site: enhance terminology lookup and review workbench user experience, workflow bridging, and responsive mobile layout. Term matches provide 1-click copy actions for Chinese, English, and bilingual pairs with 2s feedback, an insert action to populate or append into sentence translation, and a send-to-review action to initialize review. Search queries support a clear button (✕), reset stale matches on query edits without premature flashing, initialize from the `?q=...` URL parameter on mount, and preserve across navigation to `/limits` or `/privacy` via synchronized return links and leave-guard state. The review workbench adds a clear draft action resetting drafts, empty alignments, choices and reports while safely pushing previous work to the undo history stack; smoothly aligns the review viewport when receiving a draft; displays explicit source and translation semantic badges above context excerpts in findings; color-codes verdicts with distinct status badges; groups candidate action buttons; and raises interactive action buttons to >=40px touch targets with active depression feedback and zero horizontal overflow at a 390px viewport.
- Terms: when translating sentences to Chinese, restoring a Chinese term placeholder now collapses a single stray ASCII space directly adjacent to the placeholder when the neighboring character is a CJK ideograph or punctuation. Models frequently surround ASCII placeholder tokens with spaces; in Chinese output this left unnatural gaps like `且 德莉法 的` and `那个 声骸 现在` (observed in day-1 public-beta study P15/P27). English output and spaces between terms and Latin letters are unchanged.

- Terms: translating an English sentence to Chinese now also locks a dictionary term typed as a natural English plural, so `Type-S Restoratives`, `Resonators` and `Terminals` keep their official Chinese names (`S型还原素`, `共鸣者`, `终端`) the way their singulars already did. One bounded trailing inflection is admitted for exact English official surfaces only: plain `+s`, or `es` after the orthodox endings `ss`/`x`/`z`/`ch`/`sh` and consonant+`o` (`Bosses`, `Boxes`, `Echoes`); a surface already ending in bare `s` never double-inflects (`Buses` does not lock `Bus`), the suffix is consumed into the locked span so the official term replaces the whole inflected form, and glued non-word shapes still veto. Only the four translation paths that already know the target is Chinese opt in — Chinese has no plural marking, so restoring the official Chinese term is well-formed there — while Chinese-to-English, mixed-input and English-to-English matching, case-variant locking, whole-input lookup, speaker-label resolution, the builder's exclusion mining (byte-identical output) and review are unchanged; the short-query dictionary-miss hint (`dictionary_miss`) now asks the same direction-aware locking question, so a plural query that locks the official term no longer reports a miss. Real-output evidence behind the change: the day-1 public-beta study rendered the unlocked plural `Type-S Restoratives` as non-official `S型修复剂` (and the same tree name as `镇虚古树`/`祛虚古树` across runs) while its singular twin locked and restored `S型还原素` exactly; 129 lockable surfaces appear pluralized in 4,895 official English corpus sentences, led by `Resonator` (2,412) and `Terminal` (276).
- Review: `review-v2` no longer treats a mention of a surface the official text uses as an ordinary word as an asserted terminology constraint. The two free-text lock exclusion metadata keys (`free_text_lock_exclusions`, `free_text_lock_exclusions_zh`, built by #148/#149 from official-corpus alignment) now also inform review: an unresolved mention of such a surface — `It`, `Fish`, `Tea`, `Discord`, `大人`, `索拉` and 241 more on the 3.7 data — keeps its finding and every candidate but is returned `not_evaluated` with no target span, so `It is raining today.` no longer demands a check against 祂. Finding a sentence that happens to contain the official form no longer auto-verifies such a mention; an explicit `official_pair` choice still runs the authoritative check (verified with the exact span, `confirmed_conflict`, or `not_evaluated` per the existing rules), and `not_a_term` still records user intent. Mentions, candidate identities, dictionary/matcher revisions, saved choices and manuscripts are unchanged: a historical downgrade is classified incomparable, never resolved, and a report whose findings are all such mentions honestly reports zero evaluated coverage — zero findings never means the translation passed. A database without these keys keeps the previous behavior; an invalid key is ignored with one warning naming it while the other key still applies. `review-v1` is unchanged. The strict parsers for both keys moved to the shared `wuwaterm.exclusion_metadata` module, re-exported unchanged from `wuwaterm.sentence`. On the frozen 3.7 measurement (production-identical dictionary rows, 946-row official-corpus sample both directions, handcrafted controls): automatic `needs_review` findings fall 323→80 with all 243 eliminated findings on excluded surfaces, every nonexcluded control stays discovered and verified, no unconfirmed occurrence becomes verified, and 27 previously auto-verified excluded-surface findings (genuine item/weapon discussion such as Discord→异响空灵) now need one explicit choice to verify — kept, selectable and reversible.
- Terms: sentence translation no longer forces an official English name onto a Chinese dictionary surface that official text overwhelmingly uses as an ordinary word or as part of other names, such as the speaker labels `大人`, `索拉`, `少女` and `通讯` (`他已经是大人了` no longer becomes `他已经是Adult了`; `索拉里斯山脉的风景` no longer becomes `Serra里斯山脉的风景`). A full `build-db` measures every Chinese surface over the official bilingual text — a line counts as aligned when the parallel English, casefolded and with surrounding quote characters stripped, carries the surface's official English — and records in the new `free_text_lock_exclusions_zh` metadata key (121 surfaces on the 3.7 data: 92 speakers, 18 skills, 9 items, 1 weapon, 1 resonator) the surfaces locked at least 10 times whose aligned share is below one in five; free-text translation applies the union of the English and Chinese exclusion lists, each failing open per key. The official-corpus trade-off: 9,433 mislocked official-line locks are removed for 477 aligned locks lost, 0.42% of all aligned locks, dominated by generic dialogue labels; the felt losses are `岁光` (Jué) and the weapon `凌空`, and a stricter one-in-ten cut was measured and declined (it would keep `岁光` and `月相` locking while leaving about 1,042 mislocks in place). Whole-input lookup (`/tr 大人` still returns `Adult`), speaker-label resolution, the English exclusion list and review are unchanged. `verify_db.py` checks the new key and `--require-free-text-zh-exclusions` (always passed by the builder image's `verify-db`) rejects a candidate without it. Activation matches the English list: the next owner-authorized full deploy, which rebuilds the dictionary, turns this on; a database without the key keeps every surface lockable, and a runtime-only update changes nothing.
- Terms: sentence translation no longer forces an official Chinese name onto an English dictionary surface that official text uses as an ordinary word, such as the speaker labels `It`, `Do` and `Will` or the items `Fish` and `Tea` (`It is raining today.` no longer becomes `祂 is raining today.`). A full `build-db` measures every dictionary surface over the official bilingual text and records in the database the surfaces locked at least 10 times whose official Chinese line carries the official name in fewer than one in five of those lines; free-text translation on every entry point then leaves them to the model. The trade-off is deliberate: a real use of an excluded name in a sentence, including six weapon names, is also no longer protected. Whole-input lookup (`/tr It`), speaker-label resolution, longer terms containing an excluded surface and review are unchanged, and an excluded resonator name gains no lowercase or all-caps variant; Chinese surfaces were untouched by that English-side entry (the separate `free_text_lock_exclusions_zh` entry above changes them with its own key). `verify_db.py` checks the recorded list, and `--require-free-text-exclusions` (always passed by the builder image's `verify-db`) rejects a candidate without it. Activation: the next owner-authorized full deploy, which rebuilds the dictionary, turns this on; a runtime-only update keeps the current database and changes nothing, because a database without the list keeps every surface lockable.
- Terms: sentence translation now locks a resonator-category English name typed all-lowercase or all-caps, so `jinhsi joins` and `JINHSI joins` keep the official name just like `Jinhsi joins`. Only exact Unicode lowercase or uppercase forms count, glued to no Latin letter or digit; mixed casing such as `jinHsi`, plurals, other categories (speakers, items, skills, core terms), and a name whose other casing is a separate dictionary surface for a different record keep exact-case matching. A variant restores the same record as the official casing, and an exact dictionary entry always wins. The resonator category also holds some non-playable roleinfo names. Lookup, review and properly cased text are unchanged.
- Site: undoing a manuscript import restores the prior draft, choices, alignments and both historical reports, including a check that finished while the file was being read. Restored reports still require an explicit fresh check.

- Site: the pinned `next` dependency moves from 16.3.6 to 16.3.8, clearing the newly published draft-mode content-leak and SSG/ISR cache-poisoning advisories (`GHSA-3w37-wq28-93x7`, `GHSA-4jqv-mc3x-m676`) that turned the site feasibility security check red. `npm audit` now reports no known vulnerabilities; the vendored `braces` entry is only re-sorted alphabetically. No application code changes.
- Review: a Chinese substring assembled across two ordinary words no longer verifies a `review-v2` term constraint. `声骸` inside `回声骸骨` and `安可` inside `平安可贵` are not counted as the official form, cannot satisfy a repeated mention, and can no longer make a finding `not_evaluated` from outside the aligned sentence; a user-chosen official pair with no remaining valid hit falls to the existing `confirmed_conflict` outcome instead of being verified. Continuous hits such as `使用声骸`, `一声骸` and `强大声骸` stay verified, and `review-v1` judgments are unchanged. The canonical matcher label becomes `wuwaterm-cjk-matcher-v2` on the same lexicon slice, so stored opt-in resolution contexts carrying the old matcher hash become stale by the existing freshness rule; legacy three-key contexts and `rule_version` are unchanged.
- Site: review findings without a reliable translation span now offer a user-confirmed single-occurrence revision. Enter an exact fragment, select one occurrence by position and context, then preview and replace it with the chosen official form. The edit preserves existing undo, manuscript and stale-report semantics; adopting a pair and requesting a fresh check remain separate actions.
- Review: `review-v2` remains the request protocol. Default responses omit `matcher_revision` and legacy three-key resolution contexts remain fresh when source, rule, and dictionary revisions match. The new Site opts in with `X-WuwaTerm-Matcher-Basis: 1`: reports then carry a separate matcher identity and nonempty resolutions require it. Deploy API before Site; roll back Site before API. Old manuscripts still import; a saved choice without the new matcher basis requires confirmation even when its span remains. `review-v1` is unchanged.
- Terms: a multi-character Chinese term is no longer locked, and review-v2 no longer reports it, when ordinary words cross both of its edges. `安可` inside `随遇而安可以`, `祝你平安可以吗` or `平安可贵` is not a resonator mention, and `声骸` inside `回声骸骨` is not an Echo mention. Real terms whose neighbors only touch the boundary stay, including `今汐装备了声骸` and `给安可装备声骸`. A one-sided overlap also stays, including `声骸` in `香椿和声骸`. One-character resonator filtering and review-v1 spans are unchanged. A saved manuscript is not rewritten; submitting a resolution for a span this rule dropped is still rejected.
- Site: update the pinned sharp native dependency to 0.35.5 for the librsvg security fix, and correct its optional native packages' classification so production installs can load the patched library.
- Site: the review workbench shows whether the current manuscript still matches the file imported this visit or the last manuscript download handed to the browser. That download is not treated as a confirmed disk write. Translation TXT, result JSON and Markdown exports do not update it. Opening an in-site note, refreshing, or otherwise leaving asks before dropping work that the imported file cannot restore; staying keeps the manuscript on the page. A crash or a forced quit can still discard the page.
- Repository: review rules now separate severity from pull-request scope. A confirmed in-scope finding may be fast-forward pushed on that same branch. After an authorized merge, the same turn updates local main and deletes that merged feature branch locally. GitHub already deletes its remote head; the tidy deletes that remote head only when it is still there. That cleanup needs no second authorization. Merge, deploy, production changes, and deletion of any other branch still need their own authorization.
- Review: `review-v2` now ignores the same one-character dictionary collisions that sentence locking already refuses. Ordinary one-character items, echoes, and speakers such as `我`, `角`, `盐`, and `米` are not findings, and a one-character resonator is a finding only in a name-like context (`椿加入队伍`, not `香椿` or `心里`). That one-character filter did not change longer official terms. `review-v1` still reports the old spans.
- Site: lookup results, review candidates, and the Markdown review report show dictionary categories and lookup match types in the active interface language. Unknown values stay as returned. The API and the JSON exports still carry the original keys.
- Site: the home quota strip and the review entrance show shared review remaining before submit. When that remaining count is zero, the two buttons that spend a review admission are disabled.

## 0.6.0 - 2026-10-05

### Highlights

- Site: Chinese and English interface support, plus a full Markdown review-report export.
- Site: filter and navigate findings, then jump to exact source or target spans.
- Data: the Arikatsu 3.7.0 candidate contains 11,329 extracted records.

### Added

- Site: the whole interface renders in Chinese and English. A topbar toggle
  switches in place without reloading, keeps the manuscript, choices, active
  finding, expansion state and report currency, and sends no request. The
  preference persists in one `wuwaterm-lang` cookie read server-side, so the
  first paint matches the choice with no hydration mismatch; first visits
  default to Chinese and missing translations fall back to Chinese copy.
  Interface language never changes the manuscript, translation direction,
  terms or evidence. The storage scanner allows exactly that one
  content-pinned cookie write and rejects everything else.
- Site: the review workbench exports a readable Markdown snapshot of the
  full report (`wuwaterm-report.md`) beside the manuscript JSON, result JSON
  and translation TXT. It is generated locally without requests, is never
  clipped by the findings filter, and states the report's own rule version,
  dictionary revision, source commit, revisions and request id — never the
  app version. Current, stale-edited and imported-untrusted reports carry
  distinct wording; zero findings and zero coverage keep their true meaning
  and nothing certifies sentence meaning. User text is rendered as literals
  inside code spans and fences, so report structure, links and HTML cannot
  be forged.
- Site: `npm run test:built` runs the landing, review-v2 journey,
  shared-quota accounting, parser-rejection, 404, redaction and fail-closed
  checks against the real production build artifact (`dist/`) through the
  wrangler test harness with a synthetic upstream and local D1 — no real
  model calls and no beta quota. `WUWATERM_BROWSER_BUILT=1 npm run
  test:browser` serves the built bundle to the Playwright suite instead of
  the dev server, and CI runs both.
- Site: a review report with several findings can be filtered by verdict,
  stepped through with previous/next, and jumped to an exact source or target
  span. Candidate source file and id expand locally. Filtering, navigation,
  jumps, and that expansion do not send a review request or change the
  report, choices, manuscript, or export.
- Site: the public page can show the dictionary version reported by the
  service that is actually running. The panel stays unread until the visitor
  opens it, so a page view does not spend a meta admission. The site accepts
  the current `/v1/meta` body and a later body that adds game version,
  resource version, and changelist. Absent version fields and a failed read
  stay unknown; the page does not fill them from the repository pin.
- API: `GET /v1/meta` adds `source_game_version`, `source_resource_version`,
  and `source_changelist` from the open database. A database that never
  recorded those keys returns null. The route does not copy the active source
  profile.

### Fixed

- Site: imported CRLF manuscripts now locate the exact source and translation
  terms and record manually selected alignment ranges in the report's original
  coordinates. Saved manuscript and translation bytes retain their line endings.
  The English header also wraps within narrow content widths, including a
  390-pixel viewport with a classic scrollbar.
- Site: a finding displayed after a verdict filter hides the previous active
  finding now becomes the navigation selection. Returning to a broader filter
  preserves it; an empty filter retains the last selection without displaying
  a finding. Navigation remains local and does not change report exports.
- Site: replace the vulnerable `braces` resolution with a transparent,
  repository-owned 3.0.3 security patch that bounds nested pattern and direct
  AST traversal. Both build/lint dependency paths use it; the audit policy is
  unchanged. Keep the temporary fork until a verified upstream fix can replace it.
- Site: pin Next.js to 16.3.6, the patched release for
  GHSA-vcvr-r3jv-pc5j in Node.js `next/og` image generation. Refresh only
  its locked runtime packages and platform compilers; the site continues to
  use its static Open Graph image.
- Site: the locked `brace-expansion` copies move to 1.1.21 and 5.0.12, the
  patched releases for GHSA-6j4f-fj2g-mc7p, GHSA-qhr7-859c-m2p7, and
  GHSA-q2hr-2g5m-vwhr. The two copies stay on their existing major lines, and
  no direct site dependency changes.
- Site: sending a translation to review now preserves an identical manuscript,
  asks before replacing existing work, and keeps a recoverable undo snapshot.
  Cancelling a handoff leaves any running check intact; replacing a manuscript
  rejects late results from its previous check.

### Game Data

- data: pin Arikatsu 3.7.0 — the active source profile moves to Wuthering
  Waves 3.7.0 / resource 3.7.8 / changelist 8975829 at exact upstream commit
  `9218d612ad815e398e064e577e42aaf878899968` (previously 3.6.0 / 3.6.4 /
  8464573 at `6ce8d5eda49f2930da84d8846c144432142c7465`). The upstream README
  at that commit labels the checkout Global / Release; that label is the data
  repository's own status line. The candidate built from that checkout carries
  11329 extracted records, up from 10951, with 378 added terms, 0 removed and
  1 changed zh/en pair. The removed set is empty because the diff matches
  source keys: nothing present at 3.6 was dropped. The one change is an
  English spelling correction on the existing speaker row
  `Speaker_800543_Name`: `Panicked Lolo Logistics Staff` becomes
  `Panicked Lollo Logistics Staff`. Category deltas are echo +26, item +60,
  location +17, resonator +5, skill +20, sonata +3, speaker +245 and weapon +2.
  New resonator source rows are not all new names: `心 / Hsin` and
  `锁暝 / Suoming` already occurred in 3.6, `维里奈 / Verina` gains another
  source key, and the new strings are `棠宁 / Tangning` and
  `心狐·漂泊者 / Moon Fox: Rover`. Offline gates (`verify_db.py`,
  `verify_seed_terms.py`, `verify_exact_hits.py`, `verify_idempotent_build.py`)
  pass on this candidate.
- The required representative exact pair stays `景燃 -> Jingran`. It was
  re-measured on the 3.7 candidate and is still single-valued in both
  directions. `穗穗 -> Suisui` stays retired for the same reason as in 3.6.
  `棠宁 -> Tangning` is a new pair that is also single-valued both ways; it
  is the measured new-term sample, not a second required check.
- A 3.6 review manuscript does not keep its certification under this
  dictionary. The content-derived dictionary revisions differ, a saved 3.6
  resolution context is rejected as stale by `review-v2`, and the site
  manuscript reconciler marks the imported choice pending until the user
  confirms it against the fresh basis. A fresh check on the 3.7 candidate
  can accept the same sentence once its context carries the new revision.
- Generated databases and raw game data are excluded from release artifacts.
  Operators build `terms.db` locally from the pinned source.

## 0.5.0 - 2026-09-13

The public product and `main` catch up to a tagged release. WuwaTerm is an
unofficial, independent fan project: look up official Chinese and English
Wuthering Waves terms, translate a sentence with those names locked, or review
a translation you already have.

Try it: <https://wuwaterm.denia-official.chatgpt.site> (anonymous public beta,
one shared first-come pool, no SLA). Windows client:
`WuwaTerm-0.2.0-windows-x64.zip` on this release (unsigned). Self-host and
docs: [docs/self-hosting.md](docs/self-hosting.md) and
[docs/README.md](docs/README.md).

### Highlights

- **Public beta.** No-account lookup, term-locked translation, and review on
  the shared site above (#96, #98, #104, #105, #109).
- **Review workbench.** Paste a source string and an existing translation;
  dictionary-first findings, no model call (`POST /v1/reviews`; default
  `review-v1`, opt-in `review-v2`) (#110).
- **Resumable manuscripts.** Save or import a local bilingual draft and recheck
  current dictionary evidence before reusing saved choices (#111).
- **Bidirectional term locks.** English-to-Chinese placeholder instructions
  keep locked tokens for official-term restoration (#108).
- **API and deploy.** `/v1/terms` returns the backend-ranked exact-to-fuzzy
  list (the unpublished 0.4.1 package line). Transactional runtime-only deploys
  can update bot and API without rebuilding the terminology database (#97,
  #107).
- **Repository front door.** Bilingual landing READMEs and a docs index (#112).

### Also in this release

- Owner chat allowlisting is `/grant`; `/authorize` is gone (#95).
- The desktop client's CJK-literal gate covers the whole `ui/` package (#93,
  #94).
- GHCR `vX.Y.Z` and `X.Y` image tags are applied only after this GitHub
  Release is published; a discarded draft leaves only `sha-<7>` registry tags
  (#88).

## 0.4.0 - 2026-08-19

Presentation, distribution and data release. A third presentation layer — an
owner-private web interface running inside the API process and off by default —
joins the Telegram bot and the HTTP API; the game-data pin moves to Wuthering
Waves 3.6.0 / resource 3.6.4 / changelist 8464573 at upstream commit
`6ce8d5eda49f2930da84d8846c144432142c7465`; the desktop client becomes 0.2.0 and
is published as a release asset for the first time; and every release asset is
now built by a workflow from one reviewed commit rather than by hand. The
project also gains its governance entries, a generic self-hosting guide separate
from the owner's own runbook, and one command that runs every offline gate.

### Game Data

- data: pin Arikatsu 3.6.0 — the active source profile moves to Wuthering
  Waves 3.6.0 / resource 3.6.4 / changelist 8464573 at exact upstream commit
  `6ce8d5eda49f2930da84d8846c144432142c7465` (previously 3.5.0 / 3.5.5 /
  8059200 at `dae29691c04ef0f48d0810b5d244fb0b37288c60`). The candidate built
  from that checkout carries 10951 extracted records, up from 10691, with 260
  added terms, 0 removed and 6 changed zh/en pairs; the offline gates
  (`verify_db.py`, `verify_seed_terms.py`, `verify_exact_hits.py`,
  `verify_idempotent_build.py`) all pass on it and `diff_terms_db.py` reports
  no removed term.
- The required representative exact pair is now `景燃 -> Jingran`, a resonator
  that is new at 3.6 and single-valued in both directions in the built
  database. The 3.5 pair `穗穗 -> Suisui` was retired because 3.6 adds a second
  speaker row `穗穗（通讯中） -> Suisui`, which makes the reverse direction
  ambiguous and would fail the check on a correct build. The verifier's tests
  gained a case for that failure shape (a second zh row carrying the same en).
- No production data is shipped by this change: deployments pick the new pin
  up through `deploy/vps-update.sh`, which refreshes the checkout and rebuilds
  and re-verifies the candidate on the target host.

### HTTP API / Web Presentation Layer

- **New: an owner-private web presentation layer.** A mobile-first browser
  interface for dictionary lookup and sentence translation, mounted inside the
  API process as a sub-application over the same protocol-neutral pipeline the
  Telegram bot and the HTTP API already use. It is **off by default**: with
  `WUWATERM_API_WEB_ENABLED` unset there is no route, no sub-application and no
  entry in the published API document, and the process behaves exactly as it
  did before the layer existed. When enabled it requires a device credential
  held server-side (`WUWATERM_API_WEB_DEVICE_TOKEN`) and a marker the reverse
  proxy injects on every proxied request (`WUWATERM_API_WEB_EDGE_SECRET`);
  without that marker it refuses everything, so reaching the loopback port
  directly does not get past the front door. Session lifetime and the ceiling
  on live sessions are `WUWATERM_API_WEB_SESSION_TTL_SECONDS` and
  `WUWATERM_API_WEB_MAX_SESSIONS`. The surface ships no page scripts and the
  browser holds only an opaque HttpOnly session cookie. Decision and cost:
  [ADR 0014](docs/adr/0014-private-web-presentation-layer.md); operation:
  [docs/web-presentation-layer.md](https://github.com/My-Denia/WuwaTerm/blob/v0.16.0/docs/web-presentation-layer.md). The layer
  landed in an earlier pull request without an entry that introduced it; this
  is that entry, written where the surface belongs rather than backdated.
- Malformed serve-only numeric settings no longer block operator credential
  commands such as `device revoke`: `from_env()` now retains their raw forms
  while falling back safely, and `serve` validates all eight values strictly
  before logging, credential-store initialization, app construction or socket
  serving.
- `TERM_QUERY_MAX_LENGTH` is defined once in `wuwaterm_api` and imported by
  both the JSON routes and the web views (previously 200 vs a local 120).
- The web surface envelope now matches the mount path exactly or its
  children only, so a future sibling like `/wuwaterm-webhooks` is not
  rewritten as a web page.
- Restyled the owner-private web surface (markup unchanged): ink-and-gold
  palette with a sharp 3px geometry, underline tabs, gold provenance heading
  on result cards, gold focus rings, and a brand bar across the viewport top.
  All previous functional rules stand: system fonts only, zero scripts, one
  round trip, 16px inputs, `pre-wrap` results.

### Channel Adapter

- Capacity-driven channel skips (`queue_full`, `llm_budget`) now DM the bot
  owner, rate-limited to one notice per 10-minute window with the suppressed
  count folded in. Content gates stay silent by design; only degradation the
  owner could not otherwise see is reported. The notice carries counts and
  internal reason vocabulary only, never post text, and its own delivery
  failure is swallowed into the log.
- Edits now yield to new posts near LLM-budget exhaustion: an edit is
  admitted only if the remaining per-minute budget covers its calls plus a
  two-call headroom (`skipped:edit_yield`). A yielded edit delays refreshing
  an already-delivered translation; a rejected new post would mean no
  translation at all. `ChannelRuntime.budget_remaining` exposes the read-only
  reading the gate uses; admission itself still goes through `reserve`.
- Edit-token bookkeeping is now bounded: tokens share the entry TTL and are
  pruned on `begin_edit` itself, so edits skipped before any remember
  (content gates) no longer accumulate in-process forever.
- Reply-index persistence no longer runs on the event loop. Payloads are
  snapshotted on the loop thread and the write (tmp file + fsync + replace +
  directory fsync) is offloaded, single-flight, coalescing multi-chunk bursts
  into the latest snapshot. Sync callers keep the original inline semantics.
- An edit whose tracked reply still exists but rejects the in-place edit
  ("uneditable", distinct from "gone") now deletes that reply instead of
  leaving it visible but untracked — an orphan that no later edit could ever
  update again. The no-repost-on-gone policy is unchanged.
- Review follow-ups (PR #76): the capacity-notice cooldown and pending count
  are now committed only after the owner DM actually sends; a transient
  failure keeps the count and re-arms after a 60-second retry delay instead
  of silencing alerts for the whole 10-minute window. A successful notice
  clears only the skips it reported, so skips that arrive while the DM is in
  flight survive into the next notice instead of being silently zeroed.
- Edit-token registration is deferred to the moment an edit actually starts
  its first LLM call (the dictionary fast path registers just before its
  emit), so an edit rejected by any bail path — `edit_yield`, `queue_full`,
  `llm_budget`, staleness or authorization rechecks — no longer supersedes an
  admitted in-flight edit whose completed translation was then dropped as
  stale with nothing replacing it.
- The reply index gains `aflush()`, wired to the application's
  `post_shutdown` hook: an offloaded save still queued at shutdown is drained
  (and a cancelled one rewritten inline from memory), and the flush waits out
  an executor write already in flight so an older snapshot cannot replace the
  final one on disk. Replies remembered just before exit survive the restart
  instead of causing duplicate translations. The flush also runs when the
  translator close raises (independent `finally`), and the offloaded writer
  now uses a dedicated single-worker executor whose futures can be awaited
  safely — a job cancelled while still queued raises immediately instead of
  hanging the shutdown flush.
- The edit budget-yield gate is capped by the configured per-minute
  capacity: at `WUWATERM_CHANNEL_LLM_CALLS_PER_MINUTE` of 1-3 the
  required+headroom sum is unreachable even on a fresh window, which would
  have yielded every edit forever; a completely unused window now always
  admits one edit.
- A multi-chunk edit whose later tracked reply rejects edits ("uneditable")
  now deletes that reply instead of dropping it from the rebuilt index while
  leaving it visible — the same orphan the first-chunk path already handles.
  When that delete itself fails, the id stays tracked as a trailing stale
  extra rather than at the chunk position, so the next edit does not map a
  fresh chunk onto the still-uneditable reply.
- The capacity owner notice now reports per-reason counts
  (e.g. `llm_budget ×2、queue_full ×1`) instead of labelling the whole
  aggregated count with whichever reason happened to trigger the notice.
- Web stylesheet: decorative glyphs are literal Unicode again — CSS
  code-point escapes like `\25C6` in a plain Python string parse as octal
  control characters, so the heading diamonds and em-dashes rendered as
  mojibake since the restyle.

### Telegram Bot

- The dictionary stage (exact + full-table fuzzy over sqlite) now runs off
  the event loop via the pipeline's existing `offload` seam, matching what
  the HTTP adapter already did; a fuzzy lookup can no longer stall every
  concurrent handler.

### Desktop Client

- The client is **0.2.0**, the first version distributed as a release asset:
  `WuwaTerm-<version>-windows-x64.zip`, the one-folder build, listed in
  `SHA256SUMS`. It is **not code-signed** — SmartScreen will warn on first run,
  and `client/README.md` says so and shows what to do.
- Compatibility contract: client 0.2.x speaks HTTP API `v1`, served by wuwaterm
  0.3.0 or newer. The client checks it on the `/v1/meta` reply the status view
  already fetches when the owner presses 刷新 — **no new request, and none at
  startup**: an unconfigured client still sends nothing. A server reporting an
  API version this client does not support gets a warning naming both versions,
  while the service facts stay on screen and the client keeps working.

### Distribution And Release Pipeline

- New `.github/workflows/release.yml` builds every release asset from one
  reviewed commit: the wheel and the sdist (with `twine check --strict`, the
  packaging audit and a clean-environment install smoke), the Windows client
  zip (built on a Windows runner through `client/build.ps1` and started with
  `--self-check` before it is packaged), a `SHA256SUMS` covering all three, and
  a `release-manifest.json` recording the tag, both versions, the source
  commit, the build time, the image tags and digests, and the game-data pin.
  It has **no tag trigger**: publishing stays a human step, and a draft
  release still creates no tag, so a discarded draft leaves nothing behind.
- The workflow runs in two modes. `workflow_dispatch` with
  `dry_run=false` is the real one and is the only mode that logs in to the
  container registry, pushes an image, or creates the draft release; every
  other run — including the `pull_request` run that fires when this workflow,
  `deploy/**`, `client/**` or `pyproject.toml` changes — is a dry run that
  builds and checks everything and publishes nothing. Write permissions match:
  the workflow default is read-only, `packages: write` exists only on the
  image job, and `contents: write` only on the job that creates the draft.
- Release-pinned container images: `ghcr.io/my-denia/wuwaterm` (runtime) and
  `ghcr.io/my-denia/wuwaterm-builder` (builder), tagged `vX.Y.Z`, `X.Y` and
  `sha-<7>`, carrying the source, version, revision and created OCI labels.
  Both are published because the runtime image is useless without a terminology
  database, which is built by the builder image and is never distributed. The
  images save the local image build and nothing else: the generic path still
  needs a source checkout at the release tag for the Compose files, the
  entrypoints, the data build and the verification scripts. Whether an
  anonymous pull is permitted is a registry-side setting and is stated as
  something to verify, not as something this project has measured.
- New `.github/workflows/selfhost-smoke.yml` follows the container path of
  `docs/self-hosting.md` on a clean runner — build, `refresh-data`,
  `build-db --atomic`, `verify-db`, promote, start the API alone, issue a
  device credential, one exact lookup, one sentence translation against a mock
  model endpoint started in the job, and a credential-store backup and restore
  — and reports per-step timings. It runs on pull requests that touch
  `deploy/**` or that guide, and can be dispatched at any ref.
- `deploy/docker-compose.yml` reads the builder image reference from
  `WUWATERM_BUILDER_IMAGE`, defaulting to the previous fixed local tag, so a
  self-hoster can point it at a pulled image; `deploy/vps-update.sh` never sets
  it and its behaviour is unchanged. `deploy/docker-compose.ghcr.yml` is a thin
  overlay that sets only the three `image:` fields from `WUWATERM_IMAGE_TAG`.
- `docs/release-checklist.md` is rewritten around the new asset policy and the
  new flow: five assets, images on the registry, the client binary stated as
  unsigned, and a readback performed while the release is still a draft.

### Documentation And Project Governance

- Both READMEs open with an audience router — desktop user, Telegram group
  admin, self-hoster, contributor, owner operations — and now name all four
  surfaces, the owner-private web layer among them. Their two validation
  command blocks route to `python scripts/validate.py` instead of listing
  individual gates, so a contributor runs the same list CI's server matrix
  runs — that one job, on Linux, and no more. A pull request is also checked by
  the uv lock-drift job, the packaging audit, the Windows desktop-client build
  and the Docker runtime/builder boundary job, none of which this entry point
  runs; a green local run is evidence about the server gates, not a prediction
  about the pull request. The candidate-database checks stay listed separately,
  because the entry point deliberately does not run them either.
- New `docs/self-hosting.md`: the generic path for someone who is not the
  author — requirements, a source checkout at a release tag, configuration,
  the data build on both the container and the source path, starting the
  surfaces, issuing the first device credential, a first exact lookup and a
  first sentence translation over HTTP, publishing over HTTPS through any TLS
  terminator, upgrade, backup and restore, rollback, and a troubleshooting
  table. `docs/deployment.md` keeps every word it had and gains a scope banner
  saying it is the author's own production runbook, not the general path.
- New `docs/support-matrix.md`: which Python versions are tested where, why the
  server suite is not supported on a Windows host, what the desktop client
  needs, and the client-to-API compatibility contract.
- New `SECURITY.md` (private reporting through GitHub, what never to paste into
  a report, what is in and out of scope), `CONTRIBUTING.md` (setup, the one
  validation command, what each gate is for, what makes a change easy to
  accept) and `SUPPORT.md` (where to ask, and the boundary of a best-effort
  hobby project); four GitHub issue forms with a redaction acknowledgement,
  their `config.yml`, and a pull-request template. The acknowledgement covers
  host names, addresses and paths that identify a deployment as well as
  credentials and Telegram identifiers, which is what `SECURITY.md` asks a
  reporter to remove and what `SUPPORT.md` says the forms cover.
- `docs/architecture.md` describes the private web layer as the third
  presentation layer inside the API process, including how it reaches the
  pipeline (in process, not over HTTP) and what it deliberately is not; the
  ADR index lists 0013 and 0014; ADR 0014 moves from Proposed to Accepted with
  its basis written out.
- Two corrections of claims that had drifted from the code: `docs/validation.md`
  no longer says the hygiene and non-goal gates catch tokens, API keys or
  Telegram identifiers — it now says what each one actually checks and that no
  gate in this repository scans for secrets — and
  `docs/web-presentation-layer.md` no longer says the edge block has never been
  validated on the target host.
- `deploy/env.example` and `.env.example` document the five
  `WUWATERM_API_WEB_*` keys, commented out, with the note that they belong to
  the API process only. `client/README.md` gains the user path: download the
  release zip, check it against `SHA256SUMS`, unpack it anywhere, and what an
  unsigned build looks like on first run.

### Developer Experience

- `scripts/validate.py` is now the single offline validation entry point:
  hygiene, non-goals, architecture boundaries, the API contract, ruff and the
  test suite, in that order, with `--list` to print what each gate fails on and
  `--quick` to stop before the suite. CI's server matrix runs that one command
  instead of listing the gates itself, so a contributor and a pull request run
  the same list. It is standard library only, and every step runs under the
  interpreter that ran the script, so there is no second Windows form to keep in
  step. Its `--client` step is the exception and says so: no single interpreter
  runs both sides, so that step runs the client's own environment or explains
  how to create it.
- Ruff joins the dev extra, bounded to one minor, with the enabled rule set
  written out (`E4`, `E7`, `E9`, `F`) instead of left to the tool's defaults — a
  wider range would silently change what the gate enforces. The unused imports
  it reported are removed.
- The CI test matrix widens to Python **3.11, 3.12, 3.13 and 3.14** on
  `ubuntu-latest`, so no version inside the declared `requires-python >=3.11`
  floor is untested; `docs/support-matrix.md` records what runs where and what
  the Windows-host reds are.
- `.github/dependabot.yml` proposes GitHub Actions and uv updates monthly, in
  groups rather than one pull request per bump.
- The four hygiene-test defects of issue #75 are fixed and each fix is pinned by
  a test that fails when the handled branch is removed: the Git 2.51+
  `<oid> submodule` response line and the broken-pipe branch gain discriminating
  cases; the missing-response test is rebuilt on a response stream written out
  in the test, because as written it had stopped measuring the marker rule and
  started measuring which git the machine happens to have; and the
  newline-in-path test is skip-guarded on Windows, where its own fixture cannot
  run.

### Upgrading From 0.3.0

- **The terminology database must be rebuilt.** The game-data pin moves from
  3.5.0 to 3.6.0, and no release ships a database. A production host picks the
  pin up through `deploy/vps-update.sh`, which refreshes the checkout, rebuilds
  the candidate, verifies it and promotes it transactionally. A source install
  reruns `refresh-data` and `build-db --atomic` and re-verifies with
  `scripts/verify_db.py` (see [docs/data-refresh.md](docs/data-refresh.md)).
- **Nothing else has to change.** There is no state-directory migration, no
  removed setting, and no change to the Telegram or HTTP surfaces a 0.3.0
  deployment already serves. The owner-private web layer is new and **off by
  default**: with `WUWATERM_API_WEB_ENABLED` unset the process behaves exactly
  as 0.3.0 did.
- **The desktop client is 0.2.0** and is distributed as an unsigned portable zip
  on the release page. A 0.1.x client keeps working against this server; what
  0.2.x adds is the compatibility check, not a new requirement.
- **Release assets moved.** Releases now carry the wheel, the sdist, the client
  zip, `SHA256SUMS` and `release-manifest.json`, all built by
  `.github/workflows/release.yml` from one reviewed commit; container images are
  published to the registry rather than to the release page. Verify that an
  image pull works for you before relying on it; if it is denied, build from
  source ([docs/self-hosting.md](docs/self-hosting.md)).

## 0.3.0 - 2026-08-12

API-first release: the Telegram-only bot becomes a multi-adapter system. One
protocol-neutral application layer now serves two presentation adapters — the
existing Telegram bot and a new versioned HTTP API with revocable
device-principal authentication — plus a Windows desktop client that consumes
the API. Game-data pin is unchanged from 0.2.x (Wuthering Waves 3.5.0 /
resource 3.5.5 / changelist 8059200 at
`dae29691c04ef0f48d0810b5d244fb0b37288c60`).

### Maintainer Architecture

- New protocol-neutral application layer (`src/wuwaterm/application.py`) owns
  the dictionary-first translation pipeline exactly once. `bot.py` keeps the
  Telegram wording, HTML parse mode and UTF-16 splitter and delegates the
  pipeline; no intentional Telegram behaviour change.
- Boundary guard gains an `Application` layer that may not import presentation
  modules or the Telegram SDK, even under `TYPE_CHECKING`.

### HTTP Adapter (new)

- New `wuwaterm_api` package: a versioned, plain-text HTTP surface
  (`POST /v1/translations`, `GET /v1/terms`, `GET /v1/meta`, `GET /healthz`,
  `GET /readyz`) served by the same dictionary-first pipeline as the bot.
- Revocable device credentials in their own store (`state-api/devices.db`),
  registered and withdrawn by an operator through the new `wuwaterm-api device`
  commands. The operator supplies the secret on standard input and only a
  salted scrypt verifier is stored: the service never produces or prints
  credential material, so none can reach a log, a terminal recording or a
  captured command output through it.
- Stable error envelope with enumerated codes, request ids, per-device request
  limits, a streaming body-size cap, and a time budget applied to both the body
  read and the handler. Credential verification is itself bounded, so the
  deliberately expensive check cannot become the load.
- Committed contract snapshot `docs/api/openapi.json` with a drift gate
  (`scripts/check_api_contract.py`), which also re-applies the repo's product
  token bans to that JSON artifact.
- The published wheel now ships the `wuwaterm_api` package and a
  `wuwaterm-api` entry point; `scripts/check_package_artifacts.py` requires
  both, so packaging drift stays caught. The `api` extra carries FastAPI and
  uvicorn; the core dependency set is unchanged.
- API budgets are per process and separate from the bot's: its own translator
  instance, its own model concurrency cap (default 2) and its own per-minute
  call budget (default 30).
- The service now writes one structured completion record per request —
  correlation id, method, route, status, duration, and the redacted device
  principal when one authenticated — and `wuwaterm-api serve` installs the
  handler that emits it, on standard error (`WUWATERM_API_LOG_LEVEL`, default
  `INFO`). It had none: every `LOGGER` call in the adapter went nowhere in a
  deployed process, so a request id handed to a client matched nothing on the
  server. The adapter's other diagnostic lines are unchanged and are not part of
  the one-per-request guarantee. The operator subcommands and any program
  importing the application still configure no logging at all.
- Records name the matched route TEMPLATE, or an escaped, bounded target when
  nothing matched, instead of the decoded request path: that value is chosen by
  an unauthenticated caller and is read in a terminal. A target that could be a
  credential is replaced entirely. Nothing the service itself knows — the
  credential it verified, the device id behind the principal, the text it
  translated — appears in any record, which is asserted against captured
  records rather than by inspection.

### Desktop Client (new)

- New `client/` tree: a Windows desktop client for the HTTP adapter, with its
  own `pyproject.toml` outside `src/` so it is never part of the `wuwaterm`
  wheel. `scripts/check_package_artifacts.py` fails if `wuwaterm_client` ever
  appears in a built distribution.
- It calls the published contract and renders what comes back: plain-text
  translation with an automatic or forced direction and mid-flight
  cancellation, dictionary lookup, service status, and the error envelope's
  stable codes plus the transport states only a client can know (offline,
  timed out, cancelled). It contains no translation logic and no Telegram
  concept.
- One device credential, held only in the Windows Credential Manager, never
  written to a config file.
- `client/build.ps1` produces a one-folder PyInstaller build and then runs the
  artifact's own start-up self-check, so a build that cannot start fails the
  build. A `windows-latest` CI job runs the client suite, builds through the
  same script and uploads the artifact.
- A missing, unreadable, malformed or unusable `config.json` now leaves the
  client in an explicit unconfigured state instead of silently substituting a
  local development address: the main window states the configured server
  address (or that none is configured, and where to set one), and every
  request path refuses with the stable code `not_configured` before the
  credential store is read. The settings field opens empty when unconfigured
  and never invents an address (#59).
- Settings saves are atomic (temporary file, fsync, `os.replace`) with
  descriptor-safe failure cleanup, so an interrupted save cannot leave a
  truncated settings file; changing the server address cancels in-flight
  requests and clears answers derived from the previous endpoint (#59).

### Deployment

- New Compose service `wuwaterm-api` runs the same runtime image with
  `command: ["api"]`, mounts the terminology database read-only and keeps its
  own writable `state-api/`, a sibling of the bot's state directory rather than
  a child of it, so the bot's read-write state mount cannot reach the
  credential store. It binds loopback only and publishes no ports, so the
  service opens no listener anything outside the host can reach; a desktop
  client reaches it through a path route on an HTTPS site the host already
  serves, and authenticates every call with its own device credential.
- Documented operator commands read `WUWATERM_API_PORT` from the serving
  container instead of assuming the default, so a deployment that configured
  another port is not read back against a closed one.
- The runtime entry point accepts `bot`, `api` and `device` and still exits 64
  for every data-build command. CI asserts both halves.
- `deploy/vps-update.sh` now stops, restarts, smokes and reads back BOTH
  serving containers. The API smoke runs inside its own container over
  loopback, so nothing has to be exposed to run it.
- Rollback restores what was RUNNING, not what merely existed: both surfaces
  record their running state before the deployment, both go down before the
  database is rolled back, and a stop that fails aborts the restoration
  entirely rather than reverting a database underneath a container that may
  still be serving it.
- The device store refuses to start an empty store at the new
  `state-api/devices.db` while an older `state/api/devices.db` still holds the
  verifiers; that would have looked like a clean start while every registered
  device stopped authenticating.
- `scripts/check_non_goals.py` skips nested virtual environments and build
  output at any depth, so a per-component venv cannot drown the product gate in
  third-party matches.
- The API's default port is now **8788**. The previous default was already
  bound on the deployment target by an unrelated service and was the upstream
  of that host's existing routes, so the old default would have taken over a
  running service rather than adding one. The port remains a setting; nothing
  in the contract or the client depends on the number. An existing `.env` that
  sets `WUWATERM_API_PORT` explicitly still wins over both defaults, so the
  deployment guide now says to update that line and read the port back from the
  recreated container: a changed default does not reach a host that pinned the
  old one.

### Documentation

- `docs/architecture.md` rewritten for the system that now exists: two
  presentation adapters over one application layer plus a client that consumes
  the API, the component map including the adapter's import allowlist, the
  trust boundaries including the public HTTPS edge, the two separate identity
  models and the explicit statement that neither can grant the other, and a
  cost-topology section stating that the per-process budgets are never global
  and that the worst case is their sum.
- Four new decision records: [0009](docs/adr/0009-http-api-adapter.md) the HTTP
  adapter (amending the context of 0001 and 0003, whose long-polling decision
  is unchanged), [0010](docs/adr/0010-device-principal-authentication.md)
  device-principal authentication,
  [0011](docs/adr/0011-pc-client-stack.md) the PC client stack and its
  transport policy, and
  [0012](docs/adr/0012-client-transport-selection.md) the transport selection
  itself, with its trust boundary, threat model, credential lifecycle,
  endpoint configuration, verification, deployment and rollback, and the
  documented future migration path.
- `docs/deployment.md` gains the route that publishes the API, its backup,
  reload and one-block rollback, and the readback that has to happen on the
  client machine to mean anything. `docs/validation.md` gains the contract,
  client-transport and client-build gates and where each runs.

### Upgrading From 0.2.1

- Deploy only through `deploy/vps-update.sh` on a clean Git checkout where
  `HEAD == origin/main` (see `docs/deployment.md`). The updater now manages
  BOTH serving containers; rollback covers both.
- The HTTP API is a second, loopback-only container. Its credential store
  lives in a new `state-api/` directory, a sibling of the bot's `state/`.
  Devices are registered by an operator over SSH with
  `wuwaterm-api device issue` (secret supplied on standard input) and revoked
  with `wuwaterm-api device revoke`. Nothing is exposed publicly by default;
  publication happens through a reverse-proxy path route the host already
  serves (see `docs/deployment.md` and ADR 0012).
- The API's default port is 8788; a `.env` that pins `WUWATERM_API_PORT`
  wins over the default.
- The desktop client is built from source with `client/build.ps1` (or taken
  from the CI artifact); it stores its device credential only in the OS
  credential manager and starts unconfigured until a server address is set
  in Settings.
- No bot state-directory migration and no game-data pin change from 0.2.1.
  Telegram behaviour is unchanged apart from the shared application layer
  refactor, which is covered by the existing test suite.

## 0.2.1 - 2026-08-06

Maintenance release packaging post-v0.2.0 production hardening already merged
as PRs #41–#45. Game-data pin stays Wuthering Waves 3.5.0 / resource 3.5.5 /
changelist 8059200 at `dae29691c04ef0f48d0810b5d244fb0b37288c60`.

### Telegram Runtime (#41–#43)

- Channel LLM content-shape failures (`invalid_response` / `html_integrity`)
  now retry once as plain text instead of dropping the post, within the
  per-minute call budget (including correct behaviour when the budget is 1).
- Malformed API envelopes are reported as `invalid_api_response`, separate
  from content-shape `invalid_response`.
- Inline `/tr <text>` preserves Telegram rich-text entities; PTB error
  handling covers NetworkError-style update failures.
- Normalization fixes: spoiler markers and version tags no longer eat
  mid-sentence prose or mangle URLs; term-lock / fuzzy design flaws that
  produced wrong translations are repaired with regression tests.
- Delivery and observability hardening for linked-channel paths.

### Maintainer Architecture (#44–#45)

- Formal architecture map (`docs/architecture.md`) and ADRs 0001–0008.
- Fail-closed import-boundary guard (`scripts/check_architecture_boundaries.py`)
  wired into local validation and CI, with Codex P2 follow-ups for nested
  packages and TYPE_CHECKING / presentation import rules.
- No intentional runtime behaviour change in #44–#45.

### Upgrading From 0.2.0

- Deploy only through `deploy/vps-update.sh` on a clean Git checkout where
  `HEAD == origin/main` (see `docs/deployment.md`). Runtime fixes from
  #41–#43 may already be live on long-running hosts; this release still
  advances package version metadata and ships the architecture guard.
- No state-directory migration and no game-data pin change from 0.2.0.

## 0.2.0 - 2026-07-17

Production hardening release: Wuthering Waves 3.5 data pin, transactional VPS
deployment, Telegram structural safety, and default CI packaging gates.

### Upgrading From 0.1.0

- The deployment target must be a clean Git checkout with an `origin` remote
  and a `main` ref; exported non-Git source copies are intentionally not
  deployable. Live upgrades go through `deploy/vps-update.sh`; see
  `docs/deployment.md`.
- Runtime state (`chat_settings.json`, `channel_replies.json`) moved from
  `data/` to `state/`. The updater and runtime perform a validated one-time
  migration and never overwrite existing state files.
- The runtime image only runs the bot; data refresh/build/verify commands
  moved to the builder image. Rebuild the terms database with the 3.5 pin via
  the transactional updater (`docs/data-refresh.md`).

### CI And Packaging

- Added `scripts/check_package_artifacts.py`, a wheel/sdist content audit that
  fails on generated databases, game data, runtime state, environment files,
  deployment internals, secret-looking files, missing package members, and
  version-metadata drift against `pyproject.toml`.
- Extended default CI with lockfile drift checking (`uv lock --check` pinned to
  the deploy image's uv version), wheel/sdist build with strict metadata
  validation and clean-venv install/import/CLI smoke for both artifacts,
  deploy shell script syntax checks, compose config validation, and Docker
  runtime/builder boundary assertions (runtime refuses non-bot commands and
  ships without git/uv).

### Data And Deployment

- Updated the active source profile to Wuthering Waves 3.5.0 / resource 3.5.5
  / changelist 8059200 at exact upstream commit
  `dae29691c04ef0f48d0810b5d244fb0b37288c60`, with observed checkout and
  README provenance recorded in generated DB metadata.
- Added read-only strong candidate verification, including schema, integrity,
  metadata, category, and `穗穗 -> Suisui` exact-hit gates.
- Made VPS updates transactional around a separately verified candidate and
  immutable revision-labelled image, with DB/image/pointer rollback and an
  immutable deployment manifest. Builder containers no longer receive the
  runtime `.env`.

### Telegram Runtime

- Protected every Telegram HTML tag, attribute, link, custom emoji id, and
  entity with opaque structural placeholders so only visible text reaches the
  translator; structural drift now fails closed.
- Added bounded linked-channel admission, atomic multi-chunk LLM call budgets,
  post-queue freshness/authorization checks, privacy-safe outcome telemetry,
  and owner status counters.
- Hardened linked-channel reply-index schema validation and persistence
  diagnostics, including explicit reporting when directory durability is
  uncertain.
- Avoided fuzzy dictionary scans for long translation inputs while retaining
  exact and short ASCII/pinyin lookup behavior.

## 0.1.0 - 2026-07-04

Initial release preparation for the self-hosted WuWa Term Bot.

### Added

- Dictionary-first Chinese to official English and English to Chinese term
  lookup from a locally built SQLite database.
- Term-locked sentence translation through an OpenAI-compatible endpoint, with
  exact database hits returned before any LLM call.
- Telegram bot commands for private and group use, including group allowlists,
  public-mode controls, linked-channel auto-translation, rate limits, and
  privacy-safe operational logging.
- Local validation and hygiene scripts that guard against committing generated
  game data, generated databases, and unsupported runtime surfaces.

### Data Source

- Supported source profile: `arikatsu`
- Supported game data version: `GameVer 3.4.0 | ResVer 3.4.13`
- Pinned source repository: `https://github.com/Arikatsu/WutheringWaves_Data`
- Pinned source commit: `58ec43698d2b4e188cb285467ce1ae887612dd92`

### Known Limitations

- The bot is self-hosted; no public hosted service is provided by this
  repository.
- Live Telegram behavior still requires owner-provided bot credentials and
  chat configuration.
- Free-text sentence translation requires a separately configured
  OpenAI-compatible endpoint.
- Generated TextMap data and generated term databases are local artifacts and
  are not published in this source repository.
