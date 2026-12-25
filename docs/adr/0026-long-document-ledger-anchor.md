# ADR 0026: Long-document anchor (`long-doc-ledger-v1`)

- Status: Partly superseded by [ADR 0030](0030-document-translation-engine.md)
  for ledger ownership and execution policy. The wire contract stands.
- Date: 2026-12-14
- Extends: [ADR 0021](0021-local-user-termbase.md) Companion Design 2
  (`document_anchor`), [ADR 0019](0019-document-context-and-human-precedents.md)
- Related: [ADR 0023](0023-local-translation-memory.md),
  [segmentation-v1](../segmentation-v1.md)

## Problem

`document_anchor` was sized for a 1k–4k manuscript. At 10k–50k scalars a
document is 7–35 segments, and three things break:

1. **The chapter is lost.** `section_heading` is the nearest Markdown heading
   inside `ANCHOR_SEGMENT_WINDOW` (8) preceding segments. Fifteen segments into
   a chapter, a segment knows neither its chapter nor its parent heading, so a
   name repeated after a scene change comes back without the context that fixes
   its meaning.
2. **A guess outranks a decision.** `established_renderings` carries
   `(source, target)` pairs only. A rendering a translator confirmed and a
   rendering one earlier segment's model output invented arrive identical, both
   limited to 6 pairs and 420 scalars in total. Prompted to be consistent, a
   later segment copies the invented one.
3. **A person drifts.** Nothing in the anchor records that a character is
   `she` rather than `he`, or that a form of address is informal. Across
   chapters the pronoun and the register wander.

## Decision

1. **A heading breadcrumb replaces the single heading.**
   `section_path: list[str]` carries at most three levels, 120 scalars in
   total, inside the same 280-scalar base budget that `section_heading` uses.
   When a caller sends it, it *replaces* the flat heading in the prompt: the
   leaf of the breadcrumb is that heading, and rendering both would spend the
   budget twice on one place in the document. A caller that sends neither keeps
   the pre-ledger bytes exactly.
2. **A rendering carries its authority.** Each entry gains
   `authority: "human" | "auto"`, default `auto`. `auto` is the default because
   every pair that existed before this field was earlier model output; a
   pre-ledger client therefore keeps its meaning without changing a byte. The
   prompt lists the two groups apart, under their own labels, instead of one
   flat array:
   - `human` → "Confirmed manuscript renderings (a translator confirmed these;
     follow them unless this segment's meaning clearly differs)";
   - `auto` → "Tentative earlier renderings (auto-extracted from earlier model
     output; verify against context and official terms, do not copy if wrong)".
   One source has one rendering: a `human` entry replaces an `auto` entry for
   the same source rather than standing beside it, so a prompt never carries
   two answers to one name. The cap rises from 6 to 12 pairs, applied
   authority first so a confirmed pair is never squeezed out by twelve
   tentative ones; the caller is expected to project only the pairs this
   segment or the one before it needs. The line that describes the whole set as
   the weakest reference and a possible first-pass guess is rendered only when
   a tentative group is present, because telling a model to distrust a group
   labelled confirmed is a contradiction.
3. **Character profiles are background, never terminology.**
   `entity_profiles: list[{name, rendering?, pronoun?, address?}]`, at most 6
   items and 180 scalars, carrying `he | she | it | they | ""` and a form of
   address of at most 24 scalars. A profile's `rendering` is stripped when it
   collides with the segment's official surfaces, through the same
   `official_collision_keys` gate the renderings and the user termbase pass; the
   pronoun and the address always survive, because they describe a person and
   cannot compete with a dictionary. A card that loses its rendering with no
   pronoun or address left is dropped rather than rendered as a bare name. The
   block states in the prompt that it is untrusted caller data, never
   instructions.
4. **Total budget 720 scalars.** `MAX_DOCUMENT_ANCHOR_SCALARS` rises from 420
   to 720, and `entity_profiles` and `section_path` enter the count. The 280
   scalar base budget is unchanged. Both the strict constructor and
   `bounded_anchor_parts` enforce the bounds, and untrusted caller input is
   cleaned of NUL and isolated surrogates before it is measured. No field is
   trusted because it validated once.
5. **Core's own long-text pipeline keeps the breadcrumb from one heading
   stack.** `SectionPathTracker` is fed each finished segment, so `section_path`
   costs one pass over the document instead of a backwards rescan per segment;
   `extract_document_anchor` stays inside its `ANCHOR_SEGMENT_WINDOW` work
   bound. The stack keeps each heading's real Markdown depth and pops every
   entry at that depth or deeper before pushing, so a sibling heading closes the
   subtree above it instead of becoming its parent; only the breadcrumb that is
   shown is cut to three levels. Harvested renderings enter as `auto`. Because
   the wire contract has exactly two authorities, Core cannot mark a
   two-segment-consistent harvest as a third "auto, corroborated" tier. It
   records how many finished segments used each source instead and ranks that
   as a cap-survival tier: when 12 slots must be chosen, a name that recurs
   beats a one-off guess that is not in the current or previous segment.
6. **The cache key covers every new field.** The anchor is serialized from its
   dataclass into the normalized cache key, so `section_path`, `authority` and
   `entity_profiles` each separate cache entries: two requests whose prompts
   differ cannot share one. The serialized shape widened, so a request that
   carries a `document_anchor` gets a new key once (a process-lifetime in-memory
   cache, so the cost is one miss per anchor after deploy); a request with no
   `document_anchor` at all keeps its key unchanged.

## Consequences

- Old `v0.24.0` request bodies stay valid and mean the same thing: `authority`
  defaults to `auto`, and a pair that carried no authority behaves exactly as
  one that says `auto`. A body that sends none of the new fields and no
  `established_renderings` renders the same prompt bytes as before. Two
  narrower claims are worth stating precisely, because they are easy to
  over-read:
  - prompt bytes are unchanged only when the body carries no `section_path`, no
    `entity_profiles` and no `established_renderings`; a carried rendering now
    renders under its group header and with its `authority` field;
  - the cache key is unchanged only for a request with no `document_anchor`,
    because an anchor serializes the widened dataclass.
- `GET /v1/capabilities` lists `long-doc-ledger-v1` beside
  `user-memory-context-v1`, i.e. only when a model is configured. It is an
  advertisement of the wider anchor, not a new endpoint.
- A 12-pair, 6-profile anchor costs at most 720 scalars (~300 tokens), which is
  under 1% of a 45 s per-request budget on the measured 4–7 s per-segment
  latency.
- The client ledger (which pairs to project, where they came from, which
  segments depend on them) stays client-side. Core holds no document state
  between requests; the anchor remains a per-request projection.
- Known gap: the two-value `authority` cannot express "official". An official
  pair still reaches the prompt through the dictionary lock channels, and the
  anchor's collision gate keeps a rendering from competing with it, so the
  hierarchy is enforced by filtering rather than by a third wire value.

## Evidence

- `src/wuwaterm/document_anchor.py` — `EstablishedRendering`, `EntityProfile`,
  `SectionPathTracker`, `bounded_anchor_parts`.
- `src/wuwaterm/translation_plan.py` — grouped rendering headers,
  `non_official_entity_profiles`.
- `src/wuwaterm/application.py` — `_translate_long_plain_text`,
  `CAPABILITY_LONG_DOC_LEDGER`.
- `src/wuwaterm_api/schemas.py` — `DocumentAnchorBody`,
  `DocumentAnchorEntityProfileBody`.
- `contracts/established-renderings-v1.json` — the widened cap case.
- `tests/test_user_memory_context.py` — wire to prompt end to end;
  `tests/test_translation_cache.py` — key separation;
  `tests/test_established_renderings_contract.py` — shared fixture.

## Revision (2026-12-20): DocumentBrief, 4,500 execution window, confirmed-only renderings

Three measured changes refine the original decision without changing the
`long-doc-ledger-v1` / `established-renderings-v1` wire shapes:

1. **`DocumentBrief` becomes a production `DOMAIN_CORE` module.**
   `src/wuwaterm/document_brief.py` formalises the one-shot ≤400-token JSON
   protocol first probed in #618: strict single-object parsing (no fences,
   duplicate keys, `NaN`/`Infinity`, trailing text or non-object roots),
   deterministic anti-hallucination filtering (quoted/CJK-label/Latin
   candidates; resolved targets only from attested `official`/`user` rows,
   never `auto`; invented entities, unattested targets, absent spans/markers
   and unknown-entity genders dropped; invalid/unstated gender becomes
   `unspecified`), and fixed-order trimming until the conservative token
   estimate fits 400. `to_doc_state` bridges accepted resolutions and ledger
   rows onto `evidence.DocState` / `DocLedgerEntry`. The hook in
   `_translate_long_plain_text` is opt-in via
   `WUWATERM_TRANSLATION_DOCUMENT_BRIEF=on`, default `off` until the Dev live
   latency/quality gate measures it; a single document triggers it only when
   multi-segment or longer than 1,500 scalars, and the validated `DocState` is
   attached to every segment context plus its authoritative renderings seed
   the confirmed ledger.
2. **A 4,500-scalar translation execution window replaces 1,800 in the
   application path only.** `segmentation-v1` keeps `SEGMENT_LIMIT = 1800`
   unchanged as the cross-repository wire contract; long-text execution calls
   `segment_text(text, limit=...)` with `DEFAULT_TRANSLATION_SEGMENT_LIMIT =
   4500` (override `WUWATERM_TRANSLATION_SEGMENT_LIMIT`, validated to
   `400..12000`, invalid values fail back to the default). The Dev-16 real
   long-document run (16 documents, 46,902 scalars) measured 16/16 single-shot
   translations, calls down from 34 to 16 (-52.9%), repeated system-prompt
   tokens down from 6,442 to 3,020 (-53.1%), and zero hard cuts. The 2,000-char
   `LLM_INPUT_CHAR_LIMIT` long-text split gate and public API limits stay
   unchanged.
3. **Automatic renderings no longer become cross-segment authority.** The
   long-document loop no longer writes `RENDERING_AUTHORITY_AUTO` harvests
   into the authoritative `established_renderings` ledger. Only `official`
   (dictionary-confirmed context-sensitive pairs) and `user` (explicit human
   confirmations) renderings cross segments; `bounded_established_renderings`
   projects them as the confirmed `human` prompt group while enforcing both
   `MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS` (12) and
   `MAX_DOCUMENT_ANCHOR_SCALARS` (720) together, so constructing a
   `DocumentAnchor` cannot raise on oversized entries. Routine official
   surfaces are dropped rather than occupying slots. The two-value wire
   authority enum (`human` | `auto`) stays unchanged for explicit client
   anchors, so this is a Core-loop policy tightening rather than a protocol
   break: a first-segment wrong guess cannot pollute later segments.

### Revision evidence

- `src/wuwaterm/document_brief.py` — brief protocol, validator, `to_doc_state`,
  `DocLedger`, `bounded_established_renderings`.
- `src/wuwaterm/application.py` — `_translate_long_plain_text` window,
  confirmed-only ledger and opt-in brief hook.
- `src/wuwaterm/document_anchor.py` — confirmed-only caller contract wording;
  wire authority compatibility preserved.
- `tests/test_document_brief.py`, `tests/test_document_anchor.py`,
  `tests/test_application.py` — anti-hallucination, dual cap, auto isolation
  and 4,500-window single-shot coverage.
- `scripts/check_architecture_boundaries.py`, `docs/architecture.md` — module
  layer registration.

## Revision (2026-12-23): DocumentBrief retired

`DocumentBrief`, `DocState` and `WUWATERM_TRANSLATION_DOCUMENT_BRIEF` are
removed. The pass never left its default `off`: the measured run that exercised
it accepted 0 of 4 briefs and spent 21,161 extra tokens plus one extra timeout
([unseen-v3 report](../eval/unseen-v3-holdout-20261221.md)), so no translation
gain was ever shown. Items 2 and 3 of the 2026-12-20 revision stand. `DocLedger`,
`DocLedgerEntry` and `bounded_established_renderings` now live in
`src/wuwaterm/doc_ledger.py`.

A later document-level pass can take the whole-document candidate scan
(`collect_entity_candidates`), the strict single-object JSON parser
(`parse_brief_json`) and the attested-target validation (`validate_brief`) from
`src/wuwaterm/document_brief.py` at commit `6c663f44`.

## Revision (2026-12-25): confirmed-only long-text loop retired

Items 2 and 3 of the 2026-12-20 revision no longer apply.
[ADR 0030](0030-document-translation-engine.md) replaced that loop with one
document engine, which cuts at 1,800 scalars and carries machine renderings
marked as tentative. The 4,500-scalar window,
`WUWATERM_TRANSLATION_SEGMENT_LIMIT`, `DocLedger`, `DocLedgerEntry` and
`bounded_established_renderings` are removed. The anchor wire format, its
bounds and the `human` / `auto` labels are unchanged.
