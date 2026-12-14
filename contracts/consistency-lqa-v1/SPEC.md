# Document anchors and consistency review v1

Kernel 0.3.0 exposes three stateless UTF-8 JSON operations. Python takes
and returns strings. The JS wrapper takes and returns objects.

| PyO3 | WebAssembly | JS |
| --- | --- | --- |
| `anchor_extract_v1_json` | `wasm_anchor_extract_v1` | `anchorExtract` |
| `lqa_scan_v1_json` | `wasm_lqa_scan_v1` | `lqaScan` |
| `lqa_plan_v1_json` | `wasm_lqa_plan_v1` | `lqaPlan` |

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
More than 512 segments, 2,000 entries in either pair list per segment or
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

The scan limits are 512 segments, 2,000 personal and 2,000 official entries,
512 UTF-8 bytes per matching surface, 64 KiB combined text per segment,
65,536 raw term hits and 4,096 observations plus applicable term/segment
pairs. Exceeding a limit or passing an incomplete snapshot sets
`truncated: true`. Partial results are for inspection only.

## Planning and application

Pass {snapshot, source, replacement, segment_indices}. The planner reruns
the scan and visits distinct selected indices in ascending order. Invalid
indices yield `invalid_index`. More than 512 selections, an empty source,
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
The planner separately caps raw surface matches at 65,536 across all
selected segments, including matches rejected by word boundaries. Exceeding
that budget discards earlier patches and marks every selection truncated.
Truncation disables every patch. Overlapping occurrences count separately.

Before applying, revalidate the document revision, direction, term identity
and contents, official snapshot, protection, structural slot, full target
and slice. Convert to UTF-16 only at the editor boundary. Apply accepted
changes as one undo step and leave history alone when none apply.
