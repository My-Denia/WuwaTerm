# Manuscript format v8 (`wuwaterm-manuscript-v8`)

Status: contract for WuwaTerm-Web and WuwaTerm-Windows. Both parsers and both writers
implement this file. It changes [`../manuscript-v7/SPEC.md`](../manuscript-v7/SPEC.md)
only where this file says so. `cases.json` in this directory is the shared fixture
index. Keep published examples unchanged to exercise older readers' inputs.
`schema.json` is the Draft 2020-12
schema of a v8 file alone, cut from `contracts/schemas/manuscript.schema.json` by
`npm run generate:contracts`.

A client knows which text of a manuscript is translated, by whom, and which of it a
person changed. Up to v7 a file kept none of that directly: it was guessed again from
the paragraphs or from `alignments`, which hold at most 64 rows of 2,000 scalars a
side. Reopening could then translate text again, or leave text untranslated without
saying so. v8 keeps that knowledge as it stands, in `translation_state`.

## What changes

| | v7 | v8 |
|---|---|---|
| Top-level keys | 17 | the same 17, then `translation_state` (18) |
| `format` | `wuwaterm-manuscript-v7` | `wuwaterm-manuscript-v8` |

Everything else is exactly v7: the 44 MiB cap (`46,137,344` bytes), the limits, the
record, result, choice, history, envelope, protection and profile shapes, canonical
bytes (minified UTF-8 JSON, no trailing newline), and the runtime rules. A client may
use a non-inferred `translation_state` (flag `4` clear) to pair review segments while
keeping the v5 `segmentation-v1` / `segmentation-v1-gaps` labels on segment records;
clients that pair differently still match reopened records by hash as in v3/v5. Where
`alignments` leave text out, such a client also sends the pairs the state holds there,
and the record's `alignment_input` is the digest of the list it sent.

A v8 file always has all 18 keys: `format_envelope` may be `null`, and
`paragraph_protection` and `entity_profiles` may be `[]`. `alignments` keeps its v1
meaning and limits.

The container limits on item counts, depth and field counts do not apply inside
`translation_state`, which has its own reader. The forbidden-field and duplicate-key
rules cover the whole text, that object included.

## `translation_state`

### State version 3

The shared text kernel reads state versions 1, 2 and 3. New saves use version 3. Historical containers can still carry older
metadata. All spans are half-open Unicode scalar offsets.
The state is written in the following order.

| Key | Meaning |
|---|---|
| `version` | `3` |
| `document` | 128-bit id as 32 hexadecimal digits, retained through saves and recovery |
| `digest` | Lowercase SHA-256 of both UTF-8 texts in source then target order, each preceded by its byte count as an unsigned 64-bit little-endian integer |
| `flags` | `0` or `4` for an unconfirmed import |
| `units` | Source-ordered occurrences, each with `s`, nullable `t` and `record` |
| `orphans` | Target spans left by removed source occurrences |

A source span must contain visible text and every visible source character
belongs to exactly one unit. Target spans may be reordered. A target character
can occur in at most one unit or orphan. Unpaired target text remains visible.

An occurrence's `record.id` is an open-session id (32 hexadecimal digits),
a dash, and a hexadecimal counter. Counters advance across undo branches.
Opening an existing file creates a fresh namespace for future insertions
while retaining its document and occurrence ids. Requests, cut buffers,
editor coordinates and approval handles are local to a session.

| `record.origin` | Meaning |
|---|---|
| `machine` | A checked model result |
| `hand` | A person supplied or revised this translation |
| `memory` | A reused translation |
| `imported` | A recorded or explicitly accepted pair of unspecified authorship |
| `pending` | Source without a partner |
| `ready` | Explicitly requested for translation |
| `doubt` | Awaits an alignment decision |
| `omitted` | Deliberately excluded from translation |

Only the first four origins carry a target. The presence of `before` marks
a changed source. An exported file uses the empty string for this marker and
drops stale references. A local recovery draft can keep the original source
so an edit back to it restores the pair. `draft` can hold the model wording
under a hand edit. `refs` lists evidence objects with kind, source and target.
A model result or explicitly paired selection is one occurrence even when
it contains several paragraphs. Matching paragraph counts alone do not
establish independent units.

On a missing or damaged state keep the file texts. Explicit alignment
records can still be read. Equal paragraph counts may be offered as a
preview. Accepting them records the pairs in one undoable transaction.
Until then they confer no completion or reuse rights.

### Legacy input

State versions 1 and 2 stored run lengths, owner indices, quotations and
line attributes. They are accepted through a single migration in the
shared kernel. A v1 owner cannot prove machine authorship. A mixed or
contested link cannot establish a translation. Incomplete, invalid or
unsupported states are set aside. The 21 published scenarios and rejected
inputs in `tests/fixtures/translation-state.json` preserve the old bytes.

## Writing

Web and Windows save only `wuwaterm-manuscript-v8`. Formats v1–v7 are
read-only migration inputs. Opening a file establishes the clean baseline
without modifying it. Keep the original for clients that cannot read v8.

Every new save includes a non-null version 3 `translation_state`. When a
file has no usable state, the kernel reconstructs it from the validated
texts, explicit links, completed reviews and paragraph protection.
The Web standalone writer derives initial IDs from the normalized input
so repeated conversions produce identical bytes. Editors use a fresh
session ID on each open. Both paths retain existing state v3 identities.

Editors write `alignments: null` and store links and confirmations on the
units. They write `paragraph_protection: []` unless an imported protection
record can apply to unpaired target text. In that case the projection keeps
up to 512 entries, prioritizing confirmations. A standalone conversion can
retain the original alignment and protection fields alongside the new state.

The 44 MiB cap includes JSON escaping. A payload over it fails with
`workfile_too_large`; the writer trims only `semantic_history` (oldest first), never
`translation_state`.

## Reading

A reader follows v7 "Reading" with these differences: a `format` of
`"wuwaterm-manuscript-v8"` is read under the v8 rules; the top level has exactly the 18
keys (otherwise `workfile_unsupported_format`); the duplicate-key scan and the
dangerous-name check cover a text that names the v8 label too.

Where a `manual` entry with a `null` `source_hash` names a paragraph of several lines and
the state shows which of them a person wrote or changed, only those are protected. With exactly 512 entries, every
line the state does not show as a machine's is protected too, named or not: the list may
have left it out. When the state cannot be read, that is every line.

v1 to v7 files are read as before. What is translated is then taken from their
alignments and paragraphs, and saving them again writes v8.

## Compatibility

- **New clients** read v1 to v8 and write by the rule above.
- **Older clients** read a v8 file as unsupported and keep the manuscript that is
  already open.
- **v7 contract.** `contracts/manuscript-v7/` does not change. Its reader rejects a v8
  file, and the v8 schema is a separate cut of the same source schema.
- **Windows** consumes this contract at the Web commit recorded in
  `contracts/windows-ref.txt`.

## Error codes

v8 adds no code. A state that does not fit is not an error. A wrong key set or label
is `workfile_unsupported_format`, a dangerous key `workfile_forbidden_field`, a
duplicate key `workfile_invalid_content`, and an over-44-MiB file
`workfile_too_large`.

## Fixtures

`cases.json` lists every case. `state` says whether a reader takes the state (`read`)
or sets it aside (`ignored`). `canonical` records the original container bytes
before state migration. All text is synthetic or public game terms.

- `valid-v8-stable-units.json` covers a stale multi-line pair, one-to-many pairing,
  intentional omission and pending work.
- `valid-v8-basic.json`: one paragraph as translated, one reworded by hand, one
  waiting.
- `valid-v8-deleted-source.json`: a deleted source paragraph leaves no text behind.
- `valid-v8-inferred.json`: flag `4`.
- `valid-v8-wide-characters.json`: astral characters, and the blanks that are not run
  whitespace.
- `valid-v8-many-units.json`: 600 units, past the container's item limit.
- `valid-v8-with-v6-v7-fields.json`: an envelope, protection, records and profiles
  beside the state.
- `valid-v8-state-unreadable.json`: runs that miss the text length.
- `valid-v8-basic.json` padded to exactly 44 MiB is accepted; one byte over is
  `workfile_too_large`.
- `invalid-v8-missing-state.json`, `invalid-v8-format-v7.json`,
  `invalid-v8-unknown-top-level.json`, `invalid-v8-forbidden-key.json`,
  `invalid-v8-duplicate-key.json` and `invalid-escaped-v8-format-duplicate.json`: each
  rejected with the code in `cases.json`.
