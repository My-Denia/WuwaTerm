# Architecture Decision Records

Decisions behind the running system and historical records of retired components.

| ID | Title | Status |
|----|-------|--------|
| [0001](0001-telegram-as-presentation-layer.md) | Telegram as presentation layer | Accepted |
| [0002](0002-modular-monolith.md) | Modular monolith | Accepted |
| [0003](0003-long-polling-not-webhook.md) | Long polling (not webhook) | Accepted |
| [0004](0004-sqlite-terminology-data.md) | SQLite terminology data | Accepted |
| [0005](0005-file-backed-single-instance-state.md) | File-backed single-instance state | Accepted |
| [0006](0006-dictionary-first-before-llm.md) | Dictionary-first before LLM | Accepted |
| [0007](0007-runtime-builder-separation.md) | Runtime / builder separation | Accepted |
| [0008](0008-candidate-verification-and-transactional-deployment.md) | Candidate verification and transactional deployment | Accepted |
| [0009](0009-http-api-adapter.md) | HTTP API as a second presentation adapter | Accepted |
| [0010](0010-device-principal-authentication.md) | Device-principal authentication | Accepted |
| [0011](0011-pc-client-stack.md) | PC client stack and transport policy | Accepted |
| [0012](0012-client-transport-selection.md) | How the desktop client reaches the service | Accepted |
| [0013](0013-client-ui-visual-and-layout.md) | 桌面客户端的视觉系统与布局选型 | Partly superseded by 0016 |
| [0014](0014-private-web-presentation-layer.md) | Private web presentation layer | Retired after `v0.16.0` |
| [0015](0015-desktop-manuscript-workflow.md) | 桌面稿件审校与保存 | Accepted; import rule partly superseded by manuscript v3 |
| [0016](0016-desktop-resonance-workbench.md) | 以双语稿件为中心的桌面工作台 | Accepted direction; implementation subject to validation |
| [0017](0017-contextual-term-references.md) | Contextual term references on the model path | Accepted; amends 0006; translation admission superseded by [ADR 0031](0031-unified-lexicon-and-conditional-glossary-translation.md) |
| [0018](0018-semantic-review.md) | Semantic review keeps model findings and dictionary constraints apart | Accepted (contract and engine); experimental and off by default |
| [0019](0019-document-context-and-human-precedents.md) | Document context and human precedents for model calls | Accepted (contract); supplements 0017; preparation note amended 2026-12-11; regroup scope amended 2026-12-11 |
| [0020](0020-held-out-usability-evaluation.md) | Held-out usability evaluation of translations | Accepted (evaluation protocol) |
| [0021](0021-local-user-termbase.md) | Local user termbase (`wuwaterm-termbase-v1`) and Core engine next-step research | Proposed (architecture and format spec; pending implementation) |
| [0022](0022-deterministic-structure-checks.md) | Deterministic structure checks are a separate review track | Accepted (contract and engine) |
| [0023](0023-local-translation-memory.md) | Local sentence translation memory (`wuwaterm-tm-v1`) and incremental re-translation | Partially implemented (Windows SQLite TM, Public Web in-memory import/export, three-state freshness, trusted reuse, incremental skip, Core `GET /v1/dictionary`, and self-hosted Web `tm.sqlite3` merged on respective `main` branches; awaiting next release) |
| [0024](0024-diagnose-then-repair-targeted-review.md) | Diagnose-then-repair layered review with targeted second-pass verification | Accepted for Stages 1, 2, 4 and 5 (Layer 1 under 0022, the candidate reader and the deterministic `targeted-review-v1` / `targeted-repair-v1` endpoints, which Web and Windows call); Stage 3, the model step, retired 2026-12-26 |
| [0025](0025-knowledge-evidence-and-prompt-references.md) | Knowledge query evidence and prompt references | Accepted (query evidence on `POST /v1/knowledge/query` and opt-in `prompt-references-v1` on `POST /v1/translations`) |
| [0026](0026-long-document-ledger-anchor.md) | Long-document anchor: heading breadcrumb, graded renderings, character profiles (`long-doc-ledger-v1`) | Partly superseded by 0030 (wire contract unchanged) |
| [0027](0027-localized-official-term-surfaces.md) | Official JA/KO term surfaces and exact cross-language lookup (`localized-terms-v1`) | Accepted (schema, builder, lookup and HTTP contract) |
| [0028](0028-localized-term-candidates.md) | On-demand localized term candidates (`localized-terms-candidates-v1`) | Accepted (lookup and HTTP contract) |
| [0029](0029-evidence-ledger-and-structured-domain-knowledge.md) | Evidence ledger and structured domain knowledge | Accepted (engine, data contracts and HTTP behavior; translation admission superseded by 0031, evidence ledger and term-driven repair retired) |
| [0030](0030-document-translation-engine.md) | One Core engine for document translation | Accepted (Core engine, document API, and Web/Windows/Telegram clients migrated; amended 2026-12-25 for whole-document streaming batches and the retired compatibility path) |
| [0031](0031-unified-lexicon-and-conditional-glossary-translation.md) | Unified lexicon and conditional glossary translation | Accepted |

Maintainer map: [Architecture](../architecture.md).
