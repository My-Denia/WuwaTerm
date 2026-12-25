# Manuscript format v8 (`wuwaterm-manuscript-v8`)

Status: contract for WuwaTerm-Web and WuwaTerm-Windows. Both parsers and both writers
implement this file. It changes [`../manuscript-v7/SPEC.md`](../manuscript-v7/SPEC.md)
only where this file says so. `cases.json` in this directory is the shared fixture
index. Regenerate the fixtures with
`node scripts/build-manuscript-v8-fixtures.mjs --write`; without `--write`, the script
only checks that the committed bytes are current. `schema.json` is the Draft 2020-12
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

An object with exactly these keys, written in this order. Every length and offset
counts Unicode scalars.

| Key | Type | Meaning |
|---|---|---|
| `version` | `1` or `2` | Writers write `2` (an owner's `baseline` is non-null only when a model is known to have written it). Readers accept `1` and `2` |
| `flags` | `0`–`7` | `1`: the paragraphs do not say for certain what belongs to what. `2`: they were paired line by line when the text was opened. `4`: the pairing was read from the paragraphs and no translate press has said which of it is taken as done |
| `source`, `target` | `[length, attr, …]` | Runs over the whole text of that side |
| `attrs` | `[[bits, owner, …], …]` | Bit `1`: original, bit `2`: mixed; the owners keep their order; entry 0 is `[0]` |
| `owners` | `unit` or `[unit, source, target, baseline]` | The short form when the three texts would be written as the unit's three |
| `units` | `[source, target, baseline, human, source lines, target lines, refs]` | `human` is 0 or 1; `refs` is `[[kind, source, target], …]` |
| `removed_source`, `removed_target` | `[[text, runs], …]` | Lines cut from a side, with who owned them. Always `[]` in a file |

A text field is a string, `[offset, length]` into the text of the same side (a baseline
quotes the translation), or `null`.

### Writing rules

Both clients produce the same bytes by these rules.

1. A run starts at a visible character whose attribute differs; whitespace stays with
   the run before it; whitespace that opens the text has attribute 0. Whitespace here
   is the text kernel's set only (the edge blanks of v7 without U+001C–U+001F, U+0085
   and U+FEFF). Where a blank piece of the ownership module holds one of those, only
   the kernel blanks that open it join the previous run; the rest starts a run of
   attribute 0.
2. Owner numbers follow first appearance over the source runs, the target runs,
   `removed_source` and `removed_target`; unit numbers follow the owners; attribute
   numbers follow first appearance.
3. A text is quoted whenever it can be: take the first owned piece of that owner (for
   a unit, the earliest over its owners) on that side, step back over the blanks that
   open the text (the ownership module's blanks, not the kernel's), and write
   `[offset, length]` if the text stands there. An empty or unknown text cannot be
   quoted.
4. Before encoding a file, the writer recovers on the source and then on the
   translation the lines that planning would recognise again.
5. JSON is minified; non-ASCII is not escaped.

### What a file leaves out

A manuscript is sent to other people, so it holds no source or translation text that
is not in the document:

- `removed_source` and `removed_target` are `[]`, and owners, units and attributes that
  only they referred to are not written.
- A unit's or owner's source or translation that cannot be quoted is `null`, unless all
  its non-blank characters (kernel blanks) are exactly those that follow at that place
  in the document — then it is written as the string. A source is also written as the
  string when its words are unchanged (its lines moved, split, or had other lines put
  between them). A unit's source is written this way only while all its owners stand
  and none is changed.
- A baseline (the machine's translation before a person changed it) that cannot be
  quoted is written as a string only while its pair is whole: for an owner, when it
  still appears in both the source and the target runs; for a unit, when enough of its
  owners do (as many as its lines when both sides have the same number of lines, else
  one). Otherwise it is `null`.

So a file keeps the machine wording of a translation the user changed, and no other
deleted or replaced text.

The Windows client also keeps a crash draft of this structure, with the removed lines
and every text as a string. It is not a manuscript file, and a writer never puts that
form into one.

### Reading

The whole state is set aside when it has a key the table does not list, the version is
unknown, the run lengths do not add up to the text, a length is 0, a run list has an odd
count, an attribute, owner or unit number is out of range, a quoted range leaves the
text, or a value has the wrong type or size. The manuscript then opens as a v7 file
would, and the client says the translation progress could not be read. A state never
stops a manuscript from opening.

A `null` source reads as empty text, which equals no line. A `null` baseline means none.
In `version: 1` (written before clients separated unknown-origin pairs from model drafts),
a reader keeps each unit's `baseline` and progress as above, but sets every owner's
`baseline` to `null` so nothing from a version 1 state is treated as a replaceable model
draft. A `null` translation of a unit that is not `human` and has a baseline reads as the
baseline (for an owner, stripped with the ownership module's blanks); any other `null`
translation reads as empty. Each run is given to the ownership module's splitter, and
only the visible pieces carry owners and bits.

The layout is shared with `wuwaterm_client/document/state.py` in WuwaTerm-Windows. Its
`contracts/translation-state.json` holds the shared scenarios with their exact bytes;
this repository keeps a copy at `tests/fixtures/translation-state.json`.

## Writing

Saving a manuscript writes v8. There is no lower format to choose, whatever the file
holds.

A copy for an older client is a separate action. It is written without
`translation_state`, by the v7 "Writing" rules (the lowest format that holds it), and
the client says it loses the translation progress and the marks of hand edits. Since
`alignments` are then all the copy says about what is translated, a copy whose
alignments would call waiting text translated writes `alignments` as `null`.

`paragraph_protection` still holds at most 512 entries. Of more, the writer leaves out as
many as it must, `manual` ones first, then `confirmed` ones, each in the order of the
list. Where an entry left out protects a line whose words are still a machine's, the
owners of that line are written with a `null` baseline, so that the state shows the line
as a person's.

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
or sets it aside (`ignored`); `canonical` is what a writer produces from the parsed
file. All text is synthetic or public game terms.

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
