# Manuscript format v7 (`wuwaterm-manuscript-v7`)

Status: contract for WuwaTerm-Web and WuwaTerm-Windows. Both parsers and both writers
implement this file. It changes [`../manuscript-v6/SPEC.md`](../manuscript-v6/SPEC.md)
only where this file says so, and v6 in turn changes
[`../manuscript-v5/SPEC.md`](../manuscript-v5/SPEC.md). `cases.json` in this directory is
the shared fixture index. Regenerate the fixtures with
`node scripts/build-manuscript-v7-fixtures.mjs --write`; without `--write`, the script
only checks that the committed bytes are current. `schema.json` is the Draft 2020-12
schema of a v7 file alone. `npm run generate:contracts` cuts it from
`contracts/schemas/manuscript.schema.json` together with the TypeScript and Python
types, and `npm run check:contracts` fails when any of them drifts.

A v6 file cannot hold the character profiles a session uses to keep names, renderings,
pronouns and forms of address consistent (`long-doc-ledger-v1`, Core ADR 0026). They
were session state only, so reopening a manuscript lost them. v7 adds them to the
container.

A manuscript without profiles keeps its lower format, so older clients keep opening
it: a v7 file is written only when `entity_profiles` is non-empty.

## What changes

| | v6 | v7 |
|---|---|---|
| Top-level keys | 16 | the same 16, then `entity_profiles` (17) |
| `format` | `wuwaterm-manuscript-v6` | `wuwaterm-manuscript-v7` |

Everything else is exactly v6: the 44 MiB cap, the limits (128 findings, choices and
resolutions per list, 512 items, depth 16, 32 fields), the record, result, choice,
history, envelope and protection shapes, canonical bytes (minified UTF-8 JSON, no
trailing newline), and the runtime rules of v3 "Runtime: reopening and re-checking" and
v6 "Runtime: reopening".

## Entity profiles

`entity_profiles` is an array of 0 to 6 objects. Each object has exactly four keys, in
this order, and every value is a string:

```json
{ "name": "今汐", "rendering": "Jinhsi", "pronoun": "she", "address": "" }
```

- `name`: the character's name. It is non-empty and at most `60` Unicode scalars.
- `rendering`: how the name was rendered in the target language, at most `60` scalars.
  `""` means not stated.
- `pronoun`: `""` (not stated), `he`, `she`, `it` or `they`.
- `address`: the form of address, at most `24` scalars. `""` means not stated.

The four values of all profiles together hold at most `180` Unicode scalars. Every
length is counted as `Array.from(value).length` (Unicode scalar values, so an astral
character counts once), in every client and in Core.

Every value is already **trimmed**: it equals itself with the edge blanks below
removed. `""` is trimmed; a name of only blanks is empty after trimming and is
rejected. Stored values are kept verbatim otherwise (inner blanks are not collapsed
for storage). A value may not hold U+0000 or a lone surrogate.

The writer normalizes: a caller trims before it hands a profile to the writer. The
reader rejects an untrimmed value instead of silently changing user text.

`""` is the file's way of saying "not stated". When a profile is sent to Core, the
upper layer omits the empty optional fields (Core `EntityProfile.as_prompt_dict()`);
the file keeps all four keys so the shape is one shape.

### Edge blanks

The edge blanks are exactly these code points, enumerated so that no runtime's
Unicode table decides the contract:

| Range | Characters |
|---|---|
| U+0009–U+000D | tab, line feed, line tabulation, form feed, carriage return |
| U+001C–U+001F | file, group, record and unit separators |
| U+0020 | space |
| U+0085 | next line |
| U+00A0 | no-break space |
| U+1680 | ogham space mark |
| U+2000–U+200A | en quad to hair space |
| U+2028, U+2029 | line and paragraph separators |
| U+202F, U+205F | narrow no-break space, medium mathematical space |
| U+3000 | ideographic space |
| U+FEFF | zero width no-break space |

This is the set the workbench already trims with (`UNICODE_EDGE_TRIM_RE` in
`lib/document-anchor.ts`: JS `\s`, U+001C–U+001F and U+0085).

## Name identity

Two profiles may not name the same character. "The same" is decided by one frozen
**name key**, computed identically by every manuscript reader and writer:

1. Remove every leading and trailing edge blank.
2. Replace every maximal run of edge blanks that remains with one U+0020.
3. Replace each U+0041–U+005A (A–Z) with U+0061–U+007A (a–z). Every other code point
   is unchanged.

The key never has a leading or trailing blank. Test vectors:

| Name | Key |
|---|---|
| `Alice` | `alice` |
| ` alice  smith ` (not a storable name: see trimming) | `alice smith` |
| `ALICE　SMITH` (U+3000 between the words) | `alice smith` |
| `Straße` | `straße` |
| `STRASSE` | `strasse` |
| `Ａlice` (fullwidth A) | `Ａlice` |
| `Σ` (Greek capital sigma) | `Σ` |
| `声骸` | `声骸` |

Why this rule and not Unicode case folding:

- JavaScript has no `casefold`. Its `toLowerCase`/`toUpperCase` are not Python's
  `casefold`: `Straße` stays `straße` in JS while Python folds it to `strasse`, and
  Cherokee, `İ` and the Greek final sigma differ as well.
- Even simple lowercase differs between the two runtimes on code points assigned after
  their Unicode versions diverge. Measured on this machine (Node 24 versus Python
  3.11) 27 code points differ, all newly assigned.
- NFKC would add the same version skew: each runtime normalizes with its own Unicode
  tables.

The rule above uses only an explicitly enumerated blank set and an ASCII case mapping,
so both ends compute it byte for byte with no extra table or dependency. Non-ASCII case
pairs are deliberately distinct names (`Straße` and `STRASSE` are two entries); both
ends agree on that, which is what makes a file's verdict portable.

A file with two profiles of the same key is rejected (see Error codes). A producer
deduplicates before writing.

### The file key and the anchor projection key

The key above is the **file identity key**. It decides whether a saved file is valid and
whether two saved cards are the same name. The translation anchor
(`document_anchor.entity_profiles`, projected by `lib/document-anchor.ts` and bounded by
Core `_bounded_profiles`) has a separate **projection key**: Web uses `toLowerCase()` and
Core uses `casefold()`, so the two runtimes can disagree on non-ASCII case pairs. For
`Straße` and `STRASSE`, Core's projection keeps the first entry and drops the second,
while Web's keeps both. That projection is a prompt bound, not a file rule.

The two keys are deliberately different, and the projection never writes back:

- Import restores `entity_profiles` from the file unchanged. A client must not replace
  the saved list with the anchor's projected or deduplicated list.
- When the projection collides, keep the first entry in list order for the prompt
  payload and leave every original card in the file and the session list untouched.
- Only a person editing the profile cards changes the saved list.

## Reading

A reader follows v6 "Reading", with these differences:

1. Step 2: a `format` of `"wuwaterm-manuscript-v7"` continues with step 3 under the v7
   rules; the size cap is 44 MiB (`46,137,344` bytes).
2. Step 3: the top level has exactly the 17 keys (otherwise
   `workfile_unsupported_format`).
3. The duplicate-key scan and the dangerous-name check of v6 step 3 cover a text that
   names the v7 label too. A label or key spelled with a JSON `\u` escape is covered as
   well: any `\u` in the text triggers the same bounded scan, and a dangerous key wins
   over a duplicate seen earlier in the text.
4. Then `format_envelope` and `paragraph_protection` are checked as in v6, and
   `entity_profiles` as above: a malformed entry, a duplicate name key or a total over
   180 scalars is `workfile_invalid_content`; more than 6 entries is
   `workfile_too_many_entries`.
5. The container checks no hash and re-parses nothing, exactly as v6 does.

A v6 file is read exactly as v6 says: `entity_profiles` is a v7 key, and a v6 file that carries
it is `workfile_unsupported_format` (17 keys where 16 are allowed).

## Writing

A writer emits the **lowest** format that holds the payload, and is never allowed to
drop a v7 field to fit:

1. When `entity_profiles` is non-empty, it writes v7: the v6 bytes under the v7 label
   with `entity_profiles` appended last. A v7 file always has all 17 keys, even when
   `format_envelope` is `null` and `paragraph_protection` is `[]`.
2. Otherwise it writes exactly what v6 "Writing" says, so a manuscript without
   profiles keeps its v6, v5 or lower bytes: every existing v1–v6 fixture keeps its
   canonical form byte for byte. `entity_profiles` may be absent or `[]` to take this
   path; any other non-array value is rejected, never dropped.
3. Every field is rebuilt from a whitelist on write, in the key order above, so no
   runtime field reaches the file.

The 44 MiB cap includes JSON escaping. A payload over it fails with
`workfile_too_large` and keeps the previous file and the unsaved state; the writer
never truncates `entity_profiles`, the envelope or the protection list, and it still
trims only `semantic_history` (oldest first) as v3 does.

## Runtime

`entity_profiles` is session state, not tied to a paragraph: it has no paragraph
index or hash and nothing to remap when the text changes. A client that opens a v7
file restores it as the session's profiles, and sends it to Core only when Core
advertises `long-doc-ledger-v1`, within the anchor's own budget. A new, cleared or
replaced manuscript clears it, like the envelope and the protection list. Everything
else is v6 "Runtime".

## Compatibility

- **New clients** read v1 to v7 and write by the rule above.
- **Older clients** read a v7 file as unsupported and keep the manuscript that is
  already open: `workfile_too_large` over 1 MiB, otherwise
  `workfile_unsupported_format` (a dangerous key is `workfile_forbidden_field`, as in every
  old reader). `cases.json` records the Web 0.4.5 code of each case
  as `legacy_error`, and the v7 test asserts it against
  `tests/legacy/web-0.4.5/manuscript.js`, a frozen copy of that reader (tag `v0.4.5`).
- **v6 contract.** `contracts/manuscript-v6/` does not change. Its reader rejects a
  v7 file, and the v7 schema is a separate cut of the same source schema.
- **Windows** consumes this contract at the Web commit recorded in
  `contracts/windows-ref.txt`.

## Error codes

v7 adds no code. A malformed `entity_profiles` entry, a duplicate name key or an over-budget
total is `workfile_invalid_content`, more than 6 entries is `workfile_too_many_entries`,
a wrong key set or label is `workfile_unsupported_format`, and an over-44-MiB file is
`workfile_too_large`. The full list is v3 "Error codes".

## Fixtures

`cases.json` lists every case, its limits and the name-key vectors above. All text is
synthetic or public game terms.

- `valid-v7-one-profile.json`, `valid-v7-six-profiles.json`: one profile, and the
  maximum six (each with distinct name keys).
- `valid-v7-name-key-vectors.json`: `Straße` and `STRASSE` together, allowed because
  their keys differ.
- `valid-v7-fits-v6.json`: `entity_profiles` empty with a v6 envelope; its canonical
  form is `valid-v6-fits-v7.json`, the v6 file a writer produces.
- `valid-v7-fits-v5.json`: `entity_profiles` empty and no v6 fields; its canonical form
  is `valid-v5-fits-v7.json`, the v5 file a writer produces.
- `valid-v7-padded-to-44mib.json` (indexed with `pad_to_bytes`): the same file padded
  with spaces to exactly 44 MiB, accepted.
- `invalid-v7-seven-profiles.json`, `invalid-v7-budget-181.json`,
  `invalid-v7-pronoun.json`, `invalid-v7-empty-name.json`,
  `invalid-v7-blank-name.json`, `invalid-v7-untrimmed-name.json`,
  `invalid-v7-duplicate-name.json`, `invalid-v7-missing-key.json`,
  `invalid-v7-unknown-key.json`, `invalid-v7-name-61.json`,
  `invalid-v7-rendering-61.json`, `invalid-v7-address-25.json`,
  `invalid-v7-nul.json`, `invalid-v7-lone-surrogate.json`,
  `invalid-v7-format-v6.json` (the v6 label with 17 keys),
  `invalid-v7-unknown-top-level.json` (an 18th key) and
  `invalid-escaped-v7-format-duplicate.json` (a `\u0037`-escaped v7 label before a real v5
  one): each rejected with the code in `cases.json`.
- `invalid-v7-padded-to-44mib-plus-one.json` (indexed with `pad_to_bytes`): one byte
  over the cap, `workfile_too_large`.
