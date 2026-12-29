# Document anchors and consistency review v1

Kernel 0.4.0 exposes three stateless UTF-8 JSON operations. Python takes
and returns strings. The JS wrapper takes and returns objects.

| PyO3 | WebAssembly | JS |
| --- | --- | --- |
| `anchor_extract_v1_json` | `wasm_anchor_extract_v1` | `anchorExtract` |
| `lqa_scan_v1_json` | `wasm_lqa_scan_v1` | `lqaScan` |
| `lqa_plan_v1_json` | `wasm_lqa_plan_v1` | `lqaPlan` |

A cached session (WASM, `wasm_lqa_open` / `wasm_lqa_scan_handle` /
`wasm_lqa_plan_handle` / `wasm_lqa_free`, JS `openLqaSession`) reuses one
parsed snapshot and one analysis instead of re-sending and re-analysing it.
PyO3 `Manuscript.consistency(rules_json)` opens the same analysis directly on
trusted links. Rules contain `direction`, `terms` and `official_pairs`. The
8 MiB budget counts the rules and raw UTF-8 pair text. As on the client,
NULs are omitted from analysis. Check against the original before applying.
`scan()` includes positions and `plan(selection_json)` uses the same dense
positions. Read `review[position]` for its manuscript link or
`review.position(unit_index)` for the inverse (None for untrusted units).
The native handle follows the lifetime of the review object.
The stateless operations above remain the contract of record.

Responses are `{"ok":true,"data":...}` or `{"ok":false,"error":{"code":"..."}}`.
Malformed JSON, unknown fields and invalid enum values yield
`invalid_request`. The encoded request limit is 8 MiB (`request_limit`).
Errors never echo input text. All indices are zero-based.
[Golden requests and responses](cases.json) are shared by Rust, Node and Python.

## document-anchor-extract-v1

Pass `segments` with `source_text`, `target_text` and optional
`official_pairs` and `already_established` arrays of [source, target].
Each segment is independent. The response contains one item per segment
in input order. `headings` lists Markdown [depth, title] in reading order.
To update a breadcrumb, pop levels at or below the new heading in the
tree (depth greater than or equal to its depth), then append it.

`renderings` takes verified official pairs first, then aligned speakers,
unique book or strict proper-name quotes, bilingual brackets and short
titles. Unequal line counts leave only verified official pairs. The first
rendering per source wins and established sources are excluded. Each side
is clipped to 60 scalars. `bounded` retains the prefix fitting 12 pairs and
720 combined scalars before other ledger fields. The host owns authority,
remaining budget and history. See [established renderings](../established-renderings-v1.json).
More than 32,768 segments, 2,000 entries in either pair list per segment or
64 KiB of combined segment text yields `anchor_limit`.

## consistency-lqa-v1 scan

Pass a snapshot with target language `direction` (`en` or `zh`), ordered
`segments` of {source, target, protected?, ignored?}, optional `terms` of
{direction, source, target, kind}, optional directional `official_pairs`
and optional `truncated`. Flags default to false and lists to empty.
Ignored segments contribute nothing. Protected segments remain visible.

The response repeats direction. `variants[source_key][target_key]` records
the first display target, observation count and first_segment. Multiple
target keys flag inconsistent renderings. Source keys lowercase and collapse
whitespace. Target keys additionally turn Unicode punctuation and symbols
into spaces, retaining the original key if that would erase it. Numbers,
including Ⅰ, Ⅱ, ① and ❷, stay distinct. Only official collision keys use
NFKC before source normalization. `collisions` lists personal term indices
blocked by a known official source. An empty list says nothing about
official terms outside this session.

With `include_positions: true`, each variant of a conflicting source has
`positions` entries of the form
`[segment, sourceStart, sourceEnd, targetStart, targetEnd]`. Each half-open
range counts Unicode scalars in that segment's original field. These are
the actual matches, including repeated observations in the same segment.
An earlier mention of the same word may be unrelated. Use these positions
to navigate. They do not grant permission to edit. The planner still skips
an ambiguous destination. The default report is unchanged.

The scan request accepts an optional `include_anchor_renderings` flag
(default `false`). When false the response is byte-identical to the plain
report. When true the response adds `anchor_renderings`: `renderings` lists
the observed [source, target] display pairs, in document order and deduplicated
by normalized source and target key, for every source key that has more than
one target variant; `bounded` keeps the prefix fitting 12 pairs and 720
combined scalars (the anchor ledger budget); `truncated` reports whether the
512-pair cap dropped any. The list is derived from the same bounded analysis,
so it never exceeds the scan's own observation budget.

These are conflict-review aids, not a replacement for
`document-anchor-extract-v1`: the anchor harvest prefers verified official
pairs, keeps only the first rendering per source and clips each side to 60
scalars, while the scan pairs come from the observed segments and keep every
conflicting target of a source. Consumers choose by use; a client that only
needs conflict alternatives can read them here instead of re-sending the
draft to `anchorExtract`.

`drifts` maps term indices (decimal object keys) to ascending segment
indices. Only matching directions participate. Empty required surfaces
and duplicate active source keys yield `invalid_term` and `duplicate_term`.
The longest overlapping source wins, then input order. Surface matching
ignores ASCII case. Latin letters, digits, underscore, hyphen and straight
or curly apostrophe extend English words. Han text permits substrings.

- `prefer` requires the target. `avoid` flags its presence.
- `do_not_translate` requires the source itself in the translation with
  the same boundaries. The target field can contain a note or a former
  translation. Accepting that field as evidence hid real drift. For example,
  Rose translated as 玫瑰 fails even if the note says 玫瑰. The reverse
  direction follows the same rule.

The scan limits are 32,768 segments, 2,000 personal and 2,000 official entries,
512 UTF-8 bytes per matching surface, 64 KiB combined text per segment,
4,194,304 raw term hits and 65,536 observations plus applicable term/segment
pairs. Exceeding a limit or passing an incomplete snapshot sets
`truncated: true`. Partial results are for inspection only.

## Planning and application

Pass {snapshot, source, replacement, segment_indices}. An index array is
explicit, even when empty. The alternative string `"matching"` limits
selection to segments containing the trimmed literal source, with the
scanner's ASCII case folding and word boundaries. This filter applies
before classifying protected, ignored and conflicting rows. Missing or
unknown scopes are rejected. The stateless planner reruns the scan and
visits distinct selected indices in ascending order. Invalid
indices yield `invalid_index`. More than 32,768 selections, an empty source,
a source or replacement over 512 bytes or a replacement containing CR,
LF or NUL yields `invalid_selection`. A live prefer or DNT rule controls
the replacement. Avoid rules never supply a replacement. Otherwise choose
a displayed variant from a current conflict.

Each patch includes segment_index, expected_target, expected_slice,
replacement and a half-open Unicode scalar [start, end) within that target.
Only a unique observation in that segment can identify the old rendering.
Other segments cannot supply it. The planner never writes the draft.
`skipped` records segment_index and one reason from `truncated`, `ignored`,
`protected`, `official_collision`, `empty_replacement`, `stale_selection`,
`not_applicable`, `not_found`, `ambiguous`, `overlap` or `already_matches`.
The planner separately caps raw surface matches at 4,194,304 across all
selected segments, including matches rejected by word boundaries. Exceeding
that budget discards earlier patches and marks every selection truncated.
Truncation disables every patch. Overlapping occurrences count separately.

Before applying, revalidate the document revision, direction, term identity
and contents, official snapshot, protection, structural slot, full target
and slice. Convert to UTF-16 only at the editor boundary. Apply accepted
changes as one undo step and leave history alone when none apply.

The plan request also accepts `omit_expected_target` (default `false`). When
true each patch omits `expected_target`; the client already holds the document
and must revalidate the full target from its own copy.

## Cached session (WASM)

`wasm_lqa_open(snapshot) -> handle` parses the same strict snapshot as the
scan and runs the analysis once; it returns a 1-based handle, or `0` with an
error envelope. `wasm_lqa_scan_handle(handle, {include_anchor_renderings?, include_positions?})`
and `wasm_lqa_plan_handle(handle, {source, replacement, segment_indices,
omit_expected_target?})` answer with the same envelopes as the stateless
operations, and `wasm_lqa_free(handle)` releases the slot. Sessions share a
16-slot table: a freed slot is reused, and opening a 17th live session fails
with a "handle table is full" message instead of growing WASM memory.
`wasm_lqa_plan_handle` never re-parses the snapshot or re-runs `analyze`, and
`wasm_lqa_scan_handle` returns the analysis already computed at open. Handles
are opaque non-zero integers that carry a per-slot generation: after `free`,
the old value is rejected for every operation, even when its slot is reused.
The JS wrapper exposes this as `kernel.openLqaSession(snapshot)` returning an
`LqaSessionHandle` with `scan`, `plan` and `free`. Since the version string and
capability list are unchanged, clients detect the cached exports by name
(`wasm_lqa_open`, `wasm_lqa_scan_handle`, `wasm_lqa_plan_handle`,
`wasm_lqa_free`).
