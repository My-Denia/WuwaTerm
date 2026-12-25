# ADR 0024: Diagnose-then-repair layered review with targeted second-pass verification

- Status: **Accepted for Stages 1, 2, 4 and 5 (Layer 1 under ADR 0022, the
  candidate reader and the deterministic endpoints `targeted-review-v1` /
  `targeted-repair-v1`, which Web and Windows call). Stage 3, the model step, was
  retired on 2026-12-26; see [Revision 2026-12-26](#revision-2026-12-26)**
- Date: 2026-11-26
- Related: `MY-490`, `MY-228`, `MY-504`,
  [ADR 0018](0018-semantic-review.md),
  [ADR 0019](0019-document-context-and-human-precedents.md),
  [ADR 0020](0020-held-out-usability-evaluation.md),
  [ADR 0021](0021-local-user-termbase.md),
  [ADR 0022](0022-deterministic-structure-checks.md),
  [ADR 0023](0023-local-translation-memory.md),
  [Number attribution candidates](../eval/structure-attribution-candidates.md)

## Problem

`MY-228` measured what whole-segment semantic review costs and returns on
official pairs: medium/high false positives went 39 → 31 per direction (zh→en)
and 32 → 26 (en→zh) when the prompt and thinking effort were already tuned,
against a gate of ≤ 8.6 per direction. Two runs of tuning moved the number by
the same amount as one rerun's noise, so more tuning was not the answer, and the
owner accepted semantic review as experimental and off by default (ADR 0018).
Critical-error recall met its gates; the noise did not.

Meanwhile Layer 1 (ADR 0022) answers the mechanical questions for free and
misses exactly one class: which number belongs to which stat. On the committed
number fixture it finds 0 of 6 attribution swaps, because pairing by position
would raise a false alarm on every reordered sentence.

So the choice is not "review everything with a model, or nothing". A model is
needed only where a deterministic reader can point at something specific, and
what the model is asked for should be diagnosis, not a rewrite.

## Decision

Review becomes five stages, each answering a narrower question than the one
before it. A response the client shows is still assembled from the existing
`semantic-review-v1` finding categories; this ADR adds no category and no rule
id.

### Stage 1 — L1 deterministic checks

`POST /v1/structure-checks` (ADR 0022) runs with no model, no storage and no
network: numbers present, placeholders and markup intact, paragraphs and lines
not merged or dropped, target not left untranslated. Its findings are
reproducible and are shown as they are today.

### Stage 2 — risk candidates

Deterministic readers that produce *candidates*, not findings: "look here",
not a claim that something is wrong. `attribution_candidates` is the first
of them: it reads the stat slots both sides write and the values each side puts
on them, and only when both sides name the same two or more slots with the same
set of values does it report that a slot's value disagrees
([measurement](../eval/structure-attribution-candidates.md)).

Candidate properties, all enforced in code:

- **No claim.** A candidate has no rule id, no span and no verdict. It cannot
  appear in a structure-check response or in a response body at all.
- **Bounded.** Both sides are capped at 2,000 scalars (`MAX_SIDE_SCALARS`).
- **Pure.** No model, no storage, no network
  (`src/wuwaterm/attribution_candidates.py`).

### Stage 3 — targeted L2 verification

*Retired on 2026-12-26 ([revision](#revision-2026-12-26)); the design is kept as
the record.*

One model call, and only for a segment that has at least one candidate. The
prompt carries the candidate as read-only evidence with fixed wording
(`ATTRIBUTION_HINT_WORDING` in `src/wuwaterm/semantic_review.py`), which says
it is program-computed surface evidence, that a restructured sentence can raise
it while the translation is right, and that reporting nothing is correct when
the attribution reads correctly. Diagnose first, report second: the model is
never asked to fix anything at this stage.

A segment with no candidate produces no call from this stage. That is the
saving: the model sees the percentages that were probably swapped, not every
segment of every document.

### Stage 4 — bounded minimal repair proposal

When the model does report a `quantity_change`, the repair is the smallest edit
that resolves the quoted span: `target_span` plus `replacement`, at most 200
scalars of span and 240 of replacement (`semantic-review-v1`'s existing
suggestion contract), with `term_effect` computed by rerunning `review-v2` on
the applied copy. The client previews it and can undo it; nothing is applied
server-side, and the proposal never rewrites a whole segment.

### Stage 5 — human confirmation and incremental recheck

A human accepts, edits or rejects the proposal. Accepting a segment is a
confirmation and feeds ADR 0023's memory; the recheck after a repair runs only
on the touched segment, not on the document. Rejections are
recorded as precedents (ADR 0019) rather than re-proposed on the next pass.

### Stages 2, 4 and 5 as served today

Stages 2, 4 and 5 are two deterministic endpoints. Both call no model, store
nothing and apply nothing server-side, and a client turns them on from
`GET /v1/capabilities` alone. Neither adds a field, a category or a rule id to
`/v1/reviews`, `/v1/structure-checks` or `/v1/semantic-reviews`.

`POST /v1/reviews/targets` (`targeted-review-v1`) takes 1 to 64 paired segments
with one direction and answers with the segments worth a second look, most
urgent first. Per segment it reads Layer 1 once
(`structural_checks.check_segment_structure`), review-v2 once under one shared
dictionary snapshot, and the deterministic Layer 2 triggers once
(`semantic_review.evaluate_targeted_triggers`, which calls the attribution
reader itself). A segment with none of those signals is not returned.

Reasons, most urgent first — the order a target lists them in, and the basis of
its `priority` (`1 + the position of the first reason`):

| Reason | From | Meaning |
| --- | --- | --- |
| `structure` | Layer 1 | At least one ADR 0022 rule fires; the rule ids stay on `/v1/structure-checks` |
| `numeric_attribution` | attribution reader | Both sides name the same stat slots and one slot's value disagrees |
| `negation_polarity` | Layer 2 trigger | The two sides disagree on how many negations the segment carries |
| `term_ambiguity` | review-v2 | A term the dictionary cannot settle on its own: review-v2's `needs_review` verdict |
| `extreme_length_ratio` | Layer 2 trigger | One side is far longer than the other across two or more clauses |

review-v2's `confirmed_conflict` is deliberately not a reason: it is reached
only through a resolution the caller supplies, and these endpoints accept no
resolutions, so it could never fire. For the same reason `term_ambiguity` here
is exactly `needs_review`: the `ambiguous_mention` reason belongs to the
`ambiguous-mention-v1` opt-in of `POST /v1/reviews`, which these endpoints do
not request. A caller that wants those judgements still calls
`POST /v1/reviews` with its resolutions and its review features.

`POST /v1/reviews/repair-preview` (`targeted-repair-v1`) takes one segment and
one edit — `target_span` plus `replacement` — and answers with what applying it
would change. The span must describe the submitted target exactly
(`0 <= start <= end <= len(target)` and `target[start:end] == text`) and be at
most 200 scalars with a replacement of at most 240; a span that does not match
answers `invalid_request` (422) rather than editing the wrong characters, and an
exceeded limit answers `input_too_long` (422). The answer carries the repaired
target, the revisions before and after it, `term_effect` from rerunning
`review-v2` on the applied copy, the Layer 1 rules the edit resolves and
introduces, whether an attribution candidate is now gone, and `safe_to_apply`,
true only when the edit introduces no Layer 1 rule and removes no verified
official match. That single-segment pass is the incremental recheck: neighbouring
segments and document-level state stay with the client.

### Full semantic review stays available

The whole-segment path (`POST /v1/semantic-reviews`, ADR 0018) is unchanged and
stays experimental and off by default. The layered path is an addition for
operators who turn it on; it never replaces, hides, or alters that endpoint.

## Invariants

1. **No candidate reaches a prompt.** *(Revised 2026-12-26.)* `build_messages`
   carries no hint and no category restriction. Until then the hint was gated
   by a setting that was off by default.
2. **No wire change on the shipped endpoints.** No request field, no response
   field, no new category and no new rule id on `/v1/reviews`,
   `/v1/structure-checks` or `/v1/semantic-reviews`. Stages 2, 4 and 5 live on
   their own endpoints: the published OpenAPI document gains two paths, their
   schemas and two capability names, and no existing object changes shape. A
   confirmed attribution problem is still reported as the existing
   `quantity_change`.
3. **Layer 1 keeps its answer.** The structure-check endpoint gains no
   attribution rule; a client that only calls it sees exactly what it sees
   today.
4. **A candidate is never a finding.** Nothing in the pipeline turns a
   candidate into a finding.

## Implemented today

| Piece | Where | State |
| --- | --- | --- |
| Candidate reader | `src/wuwaterm/attribution_candidates.py` | Implemented, pure, typed, bounded |
| Benchmark | `scripts/eval_structure_checks.py attribution` *(retired; see [docs/eval/README.md](../eval/README.md) and git tag `v0.19.0`)*, `tests/fixtures/structure-attribution.json` | 21/21 swap recall, 0/33 negative-bucket candidates, slowest adversarial input 2.35 ms |
| Official corpus | 27,385 zh-Hans/en pairs of `data/9218d61`, both directions | 54,770 runs, 2 candidates (one pair), 0.0037% |
| Prompt hint and trigger gating (Stage 3) | — | Retired 2026-12-26 |
| Tests | `tests/test_attribution_candidates.py` | The reader's candidates, natural pairs and size limit |
| Target selection | `select_review_targets` in `src/wuwaterm/application.py`, `POST /v1/reviews/targets` (`targeted-review-v1`) | Implemented, deterministic, 0 model calls |
| Repair preview and incremental recheck | `preview_targeted_repair` in `src/wuwaterm/application.py`, `POST /v1/reviews/repair-preview` (`targeted-repair-v1`) | Implemented, deterministic, 0 model calls, nothing applied server-side |
| Tests for both endpoints | `tests/test_targeted_review_api.py` | Wire key sets, 422 refusals, `term_effect`, `structure_delta`, `attribution_cleared`, `safe_to_apply` |

## Pre-registered acceptance metrics

*Stage 3 was retired before any run; the table is the record of its gates.*

Fixed before any run, measured per direction on frozen sets, each compared with
the same model doing today's full review on the same segments. No live run has
been made: the numbers below are the gates a run must meet, not results.

| # | Metric | Definition | Gate |
| --- | --- | --- | --- |
| 1 | Critical-error recall | Share of injected critical errors (numbers, negation, placeholder, term sense) the layered path reports, on the frozen injection set | ≥ the full-review baseline on the same set; a drop fails the design |
| 2 | Precision on official pairs | Medium/high findings on official translations per direction, on the `MY-228` official sample | > full review, and inside the `MY-228` gate of ≤ 8.6 per direction |
| 3 | Repair-introduced error rate | Share of accepted proposals that a blind second reviewer marks as a new error (wrong value, broken markup, changed term) | ≤ 2% of accepted proposals |
| 4 | Issues per 1,000 characters | Reported issues divided by submitted characters on the same corpus | < full review, with metric 1 held |
| 5 | Human edit time per 1,000 characters | Wall-clock time for one editor to clear a fixed sample, with and without the hint | ≤ full review's time on the same sample |
| 6 | Latency and model calls per 1,000 characters | Calls issued and p50/p95 latency per 1,000 characters | Fewer calls than full review; per-call latency inside the existing `semantic-review-v1` timeout |

The five gates recorded in the
[attribution measurement](../eval/structure-attribution-candidates.md#gates-before-any-rollout)
— real-model attribution, no new alarm on natural pairs, no finding outside
`quantity_change`, bounded cost, silence when off — stay as the stage-specific
version of metrics 1, 2, 4, 6 and the invariants above. A metric that is not
measured is reported as unmeasured, not as passed.

## Non-goals

- **Not a new finding category.** Attribution problems stay `quantity_change`;
  a new category would break clients that validate the published key sets.
- **Not a rewrite engine.** Stage 4 proposes a bounded replacement of a quoted
  span; it never regenerates a segment or a document.
- **Not "review everything with the strongest model".** The point of the
  layered path is that a segment with no candidate needs no call.
- **Not a replacement for Layer 1 or for full review.** Both stay, unchanged
  and independently switchable.
- **Not automatic.** No proposal is applied, saved, or memorized without a
  human confirming it.

## Consequences

- The model's job shrinks from "read everything and judge" to "given these two
  percentages and the stat names they sit on, is one on the wrong stat". That is
  the shape `MY-228`'s noise came from the absence of.
- The prompt, the response and the cost of a default request do not change,
  which is what lets the layered path be developed and measured while semantic
  review stays off.
- A wrong candidate costs one model call and one human look, not a wrong fix:
  the hint says it may be a false alarm, and the repair still needs a human.
- The gates above were the acceptance test for the retired Stage 3. A new model
  step needs its own decision and must meet them first.

## Revision 2026-12-26

Stage 3 existed as two settings of the semantic review:
`WUWATERM_SEMANTIC_REVIEW_ATTRIBUTION_HINTS` put the attribution candidate into
the prompt, and `WUWATERM_SEMANTIC_REVIEW_TARGETED_TRIGGERS` skipped the model
for a segment without a signal, restricted the categories it could report and
dropped `term_sense` issues on verified names. Both are removed, with the code
only they used.

- **No evidence that they help.** The acceptance metrics above were never run,
  so nothing shows fewer false positives. Both settings were off by default and
  the project's own server does not set them.
- **One signal they relied on is weak.** Over 3,798 pairs of public drafts the
  negation count fired on 1,023 (27%). Of 44 of those read by hand (long ones
  up to 420 characters), none was a reversed meaning. As a gate it would have
  sent a quarter of all segments to the model, most of them to look only for
  negation changes.
- **What stays.** `POST /v1/semantic-reviews` sends the same messages as with
  both settings off. `targeted-review-v1` still lists the segments worth a second
  look with the same five reasons, and `targeted-repair-v1` still previews an
  edit. The reader now answers yes or no; the slots and values it listed were
  only for the prompt.
- **To bring a model step back,** measure it against metrics 1, 2 and 6 first.
