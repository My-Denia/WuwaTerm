# Manuscript format v6 (`wuwaterm-manuscript-v6`)

Status: contract for WuwaTerm-Web and WuwaTerm-Windows. Both parsers and both writers
implement this file. It changes [`../manuscript-v5/SPEC.md`](../manuscript-v5/SPEC.md)
only where this file says so, and v5 in turn changes
[`../manuscript-v4/SPEC.md`](../manuscript-v4/SPEC.md). `cases.json` in this directory is
the shared fixture index. Regenerate the fixtures with
`node scripts/build-manuscript-v6-fixtures.mjs --write`; without `--write`, the script
only checks that the committed bytes are current. `schema.json` is the Draft 2020-12
schema of a v6 file alone. `npm run generate:contracts` cuts it from
`contracts/schemas/manuscript.schema.json` together with the TypeScript and Python
types, and `npm run check:contracts` fails when any of them drifts.

A v5 file cannot hold two things the workbench knows and loses on save: the structured
localization skeleton a manuscript was imported from (SRT, CSV/TSV or key-value JSON),
and the paragraphs a person edited or confirmed, which automatic propagation must never
overwrite in a later session. v6 holds exactly those two.

A manuscript that needs neither keeps its lower format, so older clients keep opening
it: a v6 file is written only when at least one of the two fields is non-empty.

## What changes

| | v5 | v6 |
|---|---|---|
| Top-level keys | 14 | the same 14, then `format_envelope` (15) and `paragraph_protection` (16) |
| `format` | `wuwaterm-manuscript-v5` | `wuwaterm-manuscript-v6` |

Everything else is exactly v5: the limits (44 MiB, 128 findings, choices and
resolutions per list, 512 items, depth 16, 32 fields), the record, result, choice and
history entry shapes, canonical bytes (minified UTF-8 JSON, no trailing newline), and
the runtime rules of v3 "Runtime: reopening and re-checking".

## Format envelope

`format_envelope` is `null` or an object with exactly six keys:

```json
{
  "kind": "csv",
  "raw": "id,zh,en\r\n1,今汐,Jinhsi\r\n",
  "columns": { "source": 1, "target": 2 },
  "raw_sha256": "<64 lowercase hex>",
  "slot_count": 2,
  "source_slots_sha256": "<64 lowercase hex>"
}
```

- `kind` is `srt`, `csv`, `tsv` or `json`: the structured format the manuscript was
  imported from.
- `raw` is the exact original file text, decoded as strict UTF-8: a leading BOM,
  mixed line endings, the last line, original JSON escapes, untouched table columns and
  numbers are all kept verbatim. It is at most `1,048,576` UTF-8 bytes (the structured
  import cap), and it may not hold NUL, a lone surrogate, or one of the C0 controls the
  structured import rejects (`0x01`–`0x08`, `0x0B`, `0x0C`, `0x0E`–`0x1F`); tab, line
  feed, carriage return and a leading BOM are allowed. The JSON Schema's `maxLength` is
  a coarse scalar bound: readers enforce the UTF-8 byte cap.
- `columns` is `null` for `srt` and `json`. For `csv` and `tsv` it is
  `{ "source": <non-negative safe integer>, "target": null | <non-negative safe integer> }`,
  where `target` differs from `source` and `null` means the target column is appended.
  It is the final column choice: reopening never guesses columns again.
- `raw_sha256` is the lowercase hex SHA-256 of the UTF-8 bytes of `raw`.
- `slot_count` is the number of source slots the raw text yields, `1` to `512`.
- `source_slots_sha256` is the lowercase hex SHA-256 of the UTF-8 bytes of the slot
  cores joined by U+0000 in order (`slot_0 + "\u0000" + slot_1 + …`). A valid slot never
  contains U+0000, so the separator is unambiguous.

The envelope stores no parsed tree (`SrtCue[]`, `CsvRow[]`, `JsonLeaf[]`), no local file
path and no runtime offset: a reader re-parses `raw` with `kind` and `columns`. The
`raw` text never enters a translation prompt, telemetry, a review report or an
automatic upload; it is user data kept in the user's own file.

## Paragraph protection

`paragraph_protection` is an array of at most `512` entries, in strictly ascending
`target_index` order (so no index repeats), each with exactly five keys:

```json
{
  "target_index": 0,
  "target_hash": "<64 lowercase hex>",
  "origin": "manual",
  "source_hash": "<64 lowercase hex> | null",
  "direction": "zh-en | en-zh | null"
}
```

- `target_index` is the 0-based index of a non-empty target paragraph.
- `target_hash` is the lowercase hex SHA-256 of that paragraph's core text (UTF-8).
- `origin` is `manual` or `confirmed`: a person edited the paragraph, or a translation
  was confirmed into memory.
- `source_hash` and `direction` may be `null` for `manual`. A `confirmed` entry
  requires both: the SHA-256 of its source paragraph core, and the language pair,
  written `source-target` from the app's Direction (which names the target language),
  so `zh-en` for Direction `en` and `en-zh` for Direction `zh`. A `manual` entry that has
  them says that the paragraph was confirmed and then changed in part.

Protection restricts automatic propagation only. It never writes a translation-memory
record, never makes a review report trusted, and never bypasses review: a segment
confirmed by the existing memory path is still counted there, by that path.

## Reading

A reader follows v5 "Reading", with these differences:

1. Step 2: a `format` of `"wuwaterm-manuscript-v6"` continues with step 3 under the v6
   rules; the size cap is 44 MiB (`46,137,344` bytes).
2. Step 3: the top level has exactly the 16 keys (otherwise
   `workfile_unsupported_format`), and `review_features` keeps its v5 rules.
3. Before the parsed value can hide a duplicate, a v6 text from disk is scanned for
   repeated object keys; a repeated key is `workfile_invalid_content`. The scan is a
   bounded token pass over the text, not a `JSON.parse` reviver. A key that
   `JSON.parse` decodes to a dangerous name (`__proto__`, `constructor`, `prototype`)
   stays `workfile_forbidden_field`.
4. Then `format_envelope` is checked as above (a wrong shape is
   `workfile_invalid_content`) and `paragraph_protection` as above (a wrong entry is
   `workfile_invalid_content`, more than 512 entries `workfile_too_many_entries`).
5. The container checks the shape of the two digests only (64 lowercase hex). It
   computes no content hash and re-parses nothing: the runtime below does that, so a
   damaged digest never costs the user the bilingual manuscript.

## Writing

A writer emits the **lowest** format that holds the payload, and is never allowed to
drop the v6 fields to fit:

1. When `format_envelope` is not null or `paragraph_protection` is not empty, it writes
   v6: the v5 bytes under the v6 label with `format_envelope` and
   `paragraph_protection` appended last.
2. Otherwise it writes exactly what v5 "Writing" says, so an ordinary manuscript's
   bytes do not change and every v1-v5 fixture keeps its canonical form.
3. Both fields are rebuilt from a whitelist on write, in the key order above, so no
   runtime field reaches the file.

The 44 MiB cap includes JSON escaping. A payload over it fails with
`workfile_too_large` and keeps the previous file and the unsaved state; the writer
never truncates the envelope or the protection list, and it still trims only
`semantic_history` (oldest first) as v3 does.

## Runtime: reopening

The container is not the whole check. A client that opens a v6 file does this, in
order, committing state only once at the end:

1. If `format_envelope` is not null, verify `raw_sha256` equals the SHA-256 of `raw`,
   re-parse `raw` with `kind` and `columns`, and verify `slot_count` and
   `source_slots_sha256` against that parse.
   - On any mismatch the client **rejects the skeleton** with a clear warning, but
     still opens the manuscript's own `source` and `target`: the user's translation is
     never lost to a damaged skeleton.
   - When the skeleton is intact but the manuscript source was edited since import, the
     skeleton is kept and the existing export alignment check fails closed when the
     user exports.
2. If `paragraph_protection` is not empty, hash the current non-empty target paragraph
   cores and restore the entries, in this order:
   - an entry whose index holds its hash is restored as is;
   - an entry whose hash is found at exactly one index is moved there, even from an
     index past the current paragraph count (the text moved);
   - an entry whose hash is nowhere keeps protecting its original index, but drops to
     `origin: "manual"` with null `source_hash` and `direction`: the text is no longer
     the confirmed one, so it must not still claim to be;
   - an entry that resolves nowhere and is past the current paragraph count is dropped.
3. The protection list only restricts automatic propagation. It does not forge a
   memory record or a trusted report.
4. A client keeps no list while the user edits. It asks who wrote each line of the
   translation, and works the list out when it saves (the shared cases are `lines` in
   `tests/fixtures/document-ownership.json`):
   - in a document with a format envelope, a machine's translation or an approved line,
     each line a person wrote or changed is protected; in one that is all the person's
     own none is, so an ordinary manuscript keeps its lower format;
   - a line taken as it stood, when the file was opened or before the machine first
     wrote, is protected if an entry names it, as long as it reads the same; once it is
     changed the rule above holds;
   - replacing a term in many places at once leaves each line's protection as it was;
   - whole-document machine translation leaves no protected line.

A new, cleared or replaced manuscript clears both the envelope and the protection
list. Column changes and protection changes make the manuscript dirty, and are carried
by undo and redo like any other document state.

## Compatibility

- **New clients** read v1 to v6 and write by the rule above.
- **Older clients** (Web 0.4.5 and earlier, Windows 0.6.6 and earlier) read a v6 file as
  unsupported and keep the manuscript that is already open: `workfile_too_large` over
  1 MiB, otherwise `workfile_unsupported_format`.
- **v5 contract.** `contracts/manuscript-v5/` does not change. Its case
  `invalid-v5-format-v6.json` is still rejected by both readers.
- **Windows** consumes this contract at the Web commit recorded in
  `contracts/windows-ref.txt`.

## Error codes

v6 adds no code. A malformed v6 field is `workfile_invalid_content`, an over-limit
array is `workfile_too_many_entries`, a wrong key set or label is
`workfile_unsupported_format`, and an over-44-MiB file is `workfile_too_large`. The
full list is v3 "Error codes".

## Fixtures

`cases.json` lists every case. All text is synthetic or public game terms.

- `valid-v6-srt-bom-crlf.json`: SRT with a leading BOM and CRLF lines, kept verbatim in
  `raw`.
- `valid-v6-csv-columns.json`: CSV with source column 1 and target column 2.
- `valid-v6-json-bigint.json`: JSON with a 64-bit integer the raw text keeps exactly.
- `valid-v6-protected.json`: a skeleton and both protection origins.
- `valid-v6-fits-v5.json`: empty v6 fields; its canonical form is
  `valid-v5-fits-v6.json`, the v5 file a writer produces.
- `tampered-v6-raw-sha256.json`, `tampered-v6-source-slots.json`: structurally valid,
  but the digest does not match its content. A client opens the manuscript and rejects
  only the skeleton.
- `invalid-v6-unknown-field.json`, `invalid-v6-protection-order.json`,
  `invalid-v6-columns-same.json`, `invalid-v6-srt-columns.json`,
  `invalid-v6-confirmed-missing-source.json`, `invalid-v6-raw-too-large.json`,
  `invalid-v6-format-v5.json`: each rejected with the code in `cases.json`.
