# ADR 0030: One Core engine for document translation

- Status: Accepted (amended 2026-12-25 for whole-document streaming batches and
  the retirement of the `legacy_long` compatibility path, and 2026-12-26 for
  units that no longer depend on how much text is left)
- Date: 2026-12-24

## Problem

The Web workbench and Core can cut the same source at different places and
carry different names into the next prompt. A different cut changes which
paragraph counts as previous context. A client that rebuilds a name list
after a pause can also change the prompt halfway through the same run.
Sharing a boundary algorithm alone cannot keep these decisions consistent.

## Decision

Core owns the translation loop for Web, Windows and Telegram. A client
chooses the source ranges to translate. Core divides those ranges into
`segmentation-v1` units (~1,800 scalars), derives the title, heading path
and previous paragraph, and selects and ranks earlier renderings for each
request.

Contiguous pending newline-separated plain units
(no `hard_cut`, no protected `structures` inside the unit) are grouped into
balanced streaming batches up to 5,000 scalars in both directions, bounded by
`max_units`. For plain documents with `document_memory=True` spanning
5,001–50,000 scalars, Core scans the full document once to pin one
document-level `<reference>` prefix across Batch 1..N (best-effort provider
prefix cache reuse) and projects each unit's `prompt-references-v1` receipt
from that single scan's matched source spans; shorter or single-batch runs
scan once per batch. As the single upstream stream emits
lines, Core validates alignment incrementally (`StreamingGroupSplitter`),
holds unanchored groups until a locally-unique post-boundary anchor or
normal EOF confirms zero line shift, and emits the existing `unit` / `draft`
/ `segment` events per ~1,800-scalar group. Equal line counts can conceal a
swap between non-adjacent groups. If a line loses a marker unique to its
group and gains one unique to another, reject that assignment. Markers
include ordered list labels, placeholders and distinct numeric tokens.
Shared markers and absent numbers alone cannot establish a swap. A
normal finish cannot establish semantic completeness.

Alignment failure closes the upstream stream immediately, preserves every committed group,
falls back to a single-group call for the misaligned group, and resumes
batching from the next group. Internal placeholder multiset mismatches are
likewise rejected before commit as misalignment. Content defects (missing
paragraphs, a lost ordinary placeholder, or broken inline tags) without line
shift are repaired for that group alone through the same post-processor as
single-unit translation while the stream continues. When `llm_max_concurrency >= 2`, long
streaming batches share a sub-pool of `max(1, llm_max_concurrency - 1)`
slots so at least one LLM slot stays available for short requests and
per-group repairs.

On resume, the client resubmits the current manuscript with the same
direction and scope, completed spans and the context permitted by the
user's memory settings. Core reconstructs context in source order without
rerunning retrieval or the model for completed units. Completion changes
which units to skip, never where to cut, so the length of the whole text
sets the unit limit, not the length of the scope: a text of at most 2,000
scalars is one unit, and any longer text is cut at 1,800. A client sending
only the remaining scope can supply the original completed ranges adjoining
its start. Core segments them together and checks every boundary against
the history before reusing the cuts. This keeps the last fragment of a
long sentence separate from the next paragraph even after a hard cut or
a split for protected structures. With a gap or a different cut, the
explicit selection stands. Core keeps no document session between requests.
With `max_units=1` (and unchanged inputs and resources), resuming after any
unit produces byte-identical subsequent model messages; multi-unit runs resume
from the first uncommitted unit without re-sending committed groups.

A client continuing an interrupted document may send `Prefer: resume`.
This optional HTTP preference has no effect on admission, quota, the
requested scope or the model budget. A client requesting a new translation
omits it. Use the existing bounded cache only when the full document fits
one batch, history contains its contiguous machine prefix and the cached
prefix matches every received translation. Look up the original batch
with its original context, prompts, examples and resources before treating
the prefix as new history. On a miss, send only pending text under the
usual continuation rules. Never put a partial response into the cache or
forward the browser's receipt. Older servers ignore the preference.

When a user explicitly requests a replacement, the client may instead
send `Prefer: retranslate=<32 lowercase hexadecimal digits>`. Mint a new
random identifier per action and keep it for retries. The site sends a
digest of the replacement ticket. The identifier separates cache fills
for that replacement only. A retry with a matching machine prefix may
recover the rest of that attempt under the same rules as `resume`.
The identifier never enters a prompt, bypasses a quota
check or changes a dictionary answer. Cache expiry, a different provider
or context, and a lost process can still require a new model call. The
model can return identical wording. Older servers may replay the original.

Clients must not cut translation units, loop over them or cache per-unit
prompt projections. They retain editing and review boundaries, alignment,
undo, local translation memory reuse, profile editing and delivery splits.
They apply only validated results to unchanged target spans. Even when a
client requests one unit at a time, Core chooses the next unit.

## Relationship to earlier decisions

- [ADR 0026](0026-long-document-ledger-anchor.md) decision 2 and the
  client-ledger consequence assigned projection to the caller. For document
  translation Core now computes that projection from manuscript evidence.
  The existing anchor wire format, authority labels, budgets, profile
  safeguards and cache isolation still apply.
- The policy below replaces a single harvesting policy (decision 5) and
  supersedes the 2026-12-20 revision's items 2 and 3, also recorded in
  [ADR 0029](0029-evidence-ledger-and-structured-domain-knowledge.md)
  decision 4. DocumentBrief remains retired.

| Segmentation and batching | Earlier renderings | Genre |
|---|---|---|
| 1,800-scalar units (`segmentation-v1`); contiguous pending plain units stream in balanced batches up to 5,000 scalars (bounded by `max_units`). Plain documents of 5,001–50,000 scalars with `document_memory=True` pin one document-level `<reference>` prefix across batches. A text of at most 2,000 scalars translates whole. | Machine suggestions remain tentative, separate from human confirmations (empty on a fresh single-batch run; carried across `max_units=1`, resume, >5,000-scalar batches, and fallback) | Per batch / unit |

## Rollout

The iterator in
[`document_translation.py`](../../src/wuwaterm/document_translation.py) first
shipped without an HTTP route and also served `allow_long_text` JSON and SSE
requests through a `legacy_long` preset: 4,500-scalar segments, confirmed
renderings only, and a genre inherited from the whole document.

The [document API](../api/document-translation-v1.md) exposes plain and
protected translation together. Each pending call (batch or single unit)
holds one generation of the dictionary, knowledge base and model. Acquiring
it after the call's opening `unit` event lets a settings change affect the
next call while protecting in-flight work. Call and time reservations apply
before starting a new upstream call or single-group fallback, not between
groups streaming out of an active batch. Fixed-generation callers can use
the same iterator through the library.

The client retains private formatting. It sends only visible text, insertion
points and hints. Core validates placeholders and returns pieces indexed
by the original visible strings. Groups too large to fit at one offset
remain on the client because a zero-length unit cannot be resumed by range.
Consecutive completed spans form a history block while both sides fit
1,800 scalars. Replay and live translation apply this same rule.

The document API and protected structures shipped first, and released Web
(`web-v0.24.0`), Windows (`v0.27.0`) and Telegram (`v0.19.1`) clients have
all migrated off client translation loops onto
`POST /v1/documents/translations`. The migration parity baseline fixtures
and replay harness used during the switch are retired; engine and stream
invariants live in [`tests/test_document_translation.py`](../../tests/test_document_translation.py),
[`tests/test_document_stream.py`](../../tests/test_document_stream.py) and
[`tests/test_whole_document_stream.py`](../../tests/test_whole_document_stream.py).

Released clients no longer send `allow_long_text`, so `legacy_long`, its
confirmed-only `DocLedger` and `POST /v1/translations/stream` were removed. The
earlier plan was to route the flag through `document`. That would keep a second
long-text entry for no released caller, one that cannot resume and has to finish
the whole text within the short endpoint's deadline. The flag is ignored
instead, and text over 2,000 characters gets `422 input_too_long`.
