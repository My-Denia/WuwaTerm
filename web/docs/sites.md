# WuwaTerm anonymous public beta Site

The current public entry is
<https://wuwaterm.denia-official.chatgpt.site>. It is anonymously reachable,
requires no WuwaTerm account, and offers Chinese-English official-term lookup,
bidirectional term-locked sentence translation, and a review workbench that
checks an existing translation against the dictionary and saves resumable local
manuscript files, all through one shared public beta pool. It is a best-effort
hobby service: one visitor can exhaust the pool, requests can be busy or fail,
and there is no SLA.

## Evidence boundaries

- **Repository fact:** This repository is a separately built Hosted / Cloudflare Worker
  BFF. The browser calls only same-origin `/api/pool`, `/api/terms`,
  `/api/documents/translations`, `/api/reviews`, `/api/capabilities`, `/api/semantic-reviews`,
  `/api/structure-checks` and the on-demand `/api/meta`; the server-side proxy holds the device credential and
  calls the published `/v1` contract. There is no visitor account system in
  this application code.
- **Hosted platform control:** the hosting platform owns deployment versions,
  resources and any platform-level access control. Those values are not encoded
  by the application tree. Anonymous reachability does not prove a particular
  ACL value or immutable deployed-version identity.
- **VPS fact:** the supported production topology keeps dictionary lookup,
  ranking, direction detection, term locking and model calls on the authoritative
  VPS API. The Site contains no second translation pipeline. A documentation
  check or public response is not a fresh attestation of a particular VPS
  process, container or commit.
- **Current production observation (2026-09-06):** cookie-free requests reached
  the public pages and same-origin API; exact lookup and one tested sentence in
  each direction succeeded, while another admitted translation first returned a
  busy response and later succeeded after the suggested wait. This establishes
  the tested behavior, not universal model accuracy or future availability.
- **Current production observation (2026-09-13):** fresh, cookie-free browser
  sessions showed the review workbench on the public page. Exact lookups,
  Chinese-to-English sentence translations and one review check succeeded; the
  first lookup attempt returned an upstream timeout and later attempts
  succeeded. The same limits apply: this is tested behavior, not an availability
  promise.

`/api/capabilities` reports which optional features the service lists
(`ambiguous-mention-v1`, `semantic-review-v1`, `structure-check-v1`,
`document-translation-v1`); any other name is dropped. The probe is not charged to
the shared pool and its result is cached for a few minutes. An old service that
answers 404 is treated as listing nothing. `/api/semantic-reviews` sends one
paired segment to the service's model only when the service lists
`semantic-review-v1`. It is counted as one translation, and a valid result is
charged the characters of the longer side, so it shares the translation switch and
daily allowance. Checking the same segment again is charged again. When
the service does not list it, the Site answers 503 `semantic_review_unavailable`
without charging anything. The public Site's Core does not list
`semantic-review-v1` (the feature is experimental and off by default), so on the
public Site this path is idle.

`/api/structure-checks` forwards a Layer 1 deterministic structure check (Core
`POST /v1/structure-checks`, `structure-check-v1`, Core ADR 0022) only when the
service lists `structure-check-v1`; otherwise it answers 503
`structure_check_unavailable` and charges nothing. Each call is charged as one review.
The request is 1 to 64 paired segments of at most 2,000 characters per side and
20,000 in all, at most 64 KiB; the answer, which can be larger than the 64 KiB every
other endpoint allows, is read up to 256 KiB and validated against the request (spans,
rule ids, segment ids and layout counts). No model is called and nothing is stored.

Optional `/api/meta` is not requested when the page loads. In 「详情」,
「查看词典版本」 asks once for the dictionary the running service reports: database schema
version, source commit, game version, resource version, changelist, term count,
and the request id. Closing and reopening that panel reuses the read.
「我的翻译记忆」 asks for the same read the first time it is opened, so its
freshness marks and confirmations compare against the running service's game
version and dictionary.
「重新读取」asks again. Each ask spends one shared meta admission (60 per UTC
day). If the service meta body has no game, resource, or changelist fields,
those three are null and the page says they were not provided. A failed read
says the current version cannot be confirmed. The page does not substitute the
repository pin, a candidate database, or a deployment claim. The browser
response does not include the device token, backend URL, `llm_configured`, or
service configuration. The Telegram bot, Windows client and API contract are
separate surfaces and are unchanged by public Site access.

## One document workspace

The home page holds one document: a source, its translation, the target language
and one undo and redo history (50 steps each). Quick translation and manuscript
translation (稿件翻译) are two layouts of that document, not two tools. Quick mode
shows the term lookup beside the two editors and translates the whole source in
one request of up to 2,000 characters, with the direction detected automatically
unless the user picks one; on an empty page the other lookup cards wait behind
「更多查询」. When either side passes 2,000 characters, a manuscript file is
imported, or the user opens manuscript translation, the page switches to it in
place: the texts, the history, the caret and an IME composition stay, and nothing
asks to hand the text over. It never switches back on its own, and quick mode is
unavailable while the document is past the limit.

A lookup groups rows with identical displayed translations into one card and
lists their categories together. The count refers to cards. Different spellings
in any displayed language keep separate cards.

When Core sends drafts, the translation box shows the draft of the current
segment until its checked translation arrives. Drafts stay out of saved files,
exports, checks, undo history and translation memory. Core 0.37.0 and earlier
send only completed segments. A retranslation keeps the existing translation until the
first replacement segment arrives. While a manuscript retranslation is
paused or stopped, **Restore previous translation** returns to the previous
text; after it finishes, use **Undo edit**. A translation falls back to the
non-streaming route only when the streaming attempt did not spend an admission.

The review panel of manuscript translation starts closed. The button under the
translation opens it and shows how many items are waiting; a manuscript that
arrives with results or choices opens it. The toolbar keeps **Inspect
selection**; the layout, display, dictionary lookup, My terms, translation memory
and concordance tools are under **More**. Exports are under **Export** below the
manuscript.

In manuscript translation, select text and choose **Look up selection** under
**More** to query the official dictionary. With four-language lookup enabled, check the detected language
and choose a Chinese–English pair to edit. Japanese and Korean queries stay in
lookup. Prefix and substring suggestions are labelled separately from exact hits.

**Save and preview manuscript** saves the personal entry before showing local
consistency changes. Review the checked passages and skipped reasons, then apply
the selection. Known official terms must be corrected through official findings.
Undo restores the manuscript and its alignments while keeping the saved entry.
Only the separate review action sends changed review units for another check.

One status line shows the pool snapshot, the dictionary once a report or a
requested provenance has named it, and, once there is text, whether the
manuscript is saved. The 「详情」 drawer holds the shared-pool explanation,
every allowance, the dictionary provenance and the product notes. A page load
reads `/api/pool` and `/api/capabilities` once each; the pool is read again only
after a request that spends it or an explicit refresh. Pool and capability responses stay in page memory.

## Resumable bilingual manuscripts

The review workbench saves a user-initiated JSON file in the lowest manuscript
format that holds the work: `wuwaterm-manuscript-v1`, `wuwaterm-manuscript-v2`
once it holds semantic decisions or history, `wuwaterm-manuscript-v3` once it
holds long-manuscript segment state (below), `wuwaterm-manuscript-v4` once a
list is over 32 items or a finding carries a `reason` (below), or
`wuwaterm-manuscript-v5` once it records results made with a review feature or
gap-tolerant segment records (below). It reads all five.
It contains source, target, direction, up to 32 occurrence-specific decisions (128
in v4 and v5), their dictionary/rule/candidate basis, explicit scalar correspondences and
the last two reports. Import is local and bounded to 1 MiB (44 MiB for v3, v4 and
v5); it never sends a request.
Undoing an import restores the prior manuscript and its historical reports; it still requires an explicit fresh check.
There are no accounts, cloud manuscripts or automatic uploads. By default,
manuscripts stay in the current page and the user downloads and later imports a
file to resume. Clearing site data removes the personal reference preference and temporary retry identifiers (no manuscript text, valid for the UTC day). Enabling
**Auto-save draft in this browser** also stores the preference and manuscript
drafts in IndexedDB. Drafts are saved after one second idle and every five seconds
while typing, can be restored after reload and are never uploaded. They exclude
standalone My terms and Translation memory. Turning off the switch clears all
stored drafts immediately. The page can show whether current work still
matches the latest manuscript download, the file imported in this visit, or a
browser-local draft, but it cannot confirm that download reached disk. Link
departures ask first only when the current work matches neither the imported
manuscript nor the latest browser draft. Cross-page links use full
document navigation so browser Back, Forward and reload request the browser's
own warning when unsaved work remains. Cancelling retains the manuscript,
decisions and reports. An abrupt close or crash can still discard the page (or
up to about 5 seconds of recent edits even with browser-local drafts enabled).

**My terms.** A collapsible panel in the workspace (in manuscript review,
the **Terms** tab of the review panel) holds a personal term
list in the format `wuwaterm-termbase-v1`
([contract](../contracts/termbase-v1/SPEC.md)): import and export are explicit file
actions, entries are added, edited and deleted in page memory, and a reload empties
the list. Editing and importing the list send no requests. The list is never
part of a `.wuwaterm` manuscript. Matches do not lock terms or affect review.

**Send personal references** is off by default. With translation context and
`user-memory-context-v1` available, enabling it lets the connected backend and
model receive matching personal terms and notes and up to three similar
confirmed translation pairs per segment. Its opt-in flag is stored in local
storage without any user text. You can turn it off during a translation to stop
sharing from the next segment. [Privacy details](privacy-and-llm.md).

The 2,000-character review request limit does not restrict manuscript storage:
long translations can be saved and reopened intact within the file size cap
(1 MiB for v1 and v2, 44 MiB for v3, v4 and v5).
A manuscript with either side over 2,000 scalars is in long mode: it is paired
into segments with `segmentation-v1` (Core's rules and fixtures; at most 1,800
scalars per side) and checked one segment at a time. The user's term choices are
kept per segment (see "Long manuscripts in v3"). Both replacement
actions refuse edits that would exceed the review limit without changing the
draft.

### Long manuscripts in v3

A long manuscript saves as v3 ([specification](../contracts/manuscript-v3/SPEC.md)).
Per segment, the file holds a compact term result, the inputs and basis it was
computed under, and the user's term choices in that segment; it also holds a
history of choices whose segment no longer exists, the finished segments and the
current position. v3 files are minified JSON of up to 44 MiB. A manuscript without
segment state or choice history still saves as v1 or v2, byte for byte as before,
when that fits in 1 MiB.

Opening a v3 file sends no request. A saved segment result is reused only when
the content hashes of the segment's source and target, the request inputs
(direction and alignment input) and the basis (rule version, dictionary schema
version, revision, source commit and term count, and matcher revision) all equal
the current ones. The current basis comes from one live review-v2 request with
`X-WuwaTerm-Matcher-Basis: 1`, which is the first request of the term run the
user starts after opening. Until it answers, saved results show as saved, not as
checked against the current service, and no choices are sent. An unchanged
manuscript with an unchanged basis costs that one request. Edited segments and
segments whose basis changed are checked again, also from the run button; a
finished mark survives a basis change. Document mode keeps the earlier rule: v1
choices and history and v2 semantic data are history until a fresh check.

A result JSON or Markdown export is not a resumable manuscript and not a backup.
Web 0.2.0 and Windows 0.4.2 reject v3 files with an explicit error.

### Dense reviews in v4

v1 to v3 cap every list of findings, choices and resolutions at 32. A client can ask
for more with the request header `X-WuwaTerm-Review-Features`: `dense-128` raises
the findings of one answer and the resolutions of one request to 128, and
`reason-v1` lets a `not_evaluated` finding say why (`not_a_term`, `ordinary_word`,
`no_target_region`, `found_outside_region`, `ambiguous_repeat`). The workbench
sends both on every review-v2 request, and only there. The BFF forwards the
header only when the client sent it (an unknown or repeated token, or a token on a
review-v1 request, is `site_invalid_request`), accepts up to 64 KiB for
`/api/reviews` and `/api/structure-checks` (32 KiB elsewhere, except the document
route below) and keeps 32
findings, 32 resolutions and seven keys for a client that did not ask. A service
that does not know the features answers in the old shape, which is still read.

A manuscript that holds more than that, or a reason, is written as
`wuwaterm-manuscript-v4` ([specification](../contracts/manuscript-v4/SPEC.md)); one
that does not keeps v1, v2 or v3. Web 0.3.1 and Windows 0.5.1 reject v4 files with
an explicit error and keep the manuscript they already have open.

### Layered review and v5

The manuscript review pane has three layers. Layer 1, deterministic structure checks,
runs when the user starts it (`/api/structure-checks`, above): empty translations,
numbers, placeholders and tags, and paragraph and line layout, segment by segment.
Its findings are shown for the texts they were made for and dropped when a segment
changes; they are never written to a manuscript file, an export or browser storage.
Layer 2 is the experimental semantic review: high- and medium-confidence findings are
listed, low-confidence ones are folded at the end, and an unhandled issue that a
Layer 1 finding of its segment already describes (a missing number, placeholder or
translation) is not raised again; the list says how many it left out. Layer 3 is a
reserved place for style suggestions: off by default, it sends nothing.

When the service lists `ambiguous-mention-v1`, every review-v2 request also asks for it
(`X-WuwaTerm-Review-Features: dense-128,reason-v1,ambiguous-mention-v1`; the BFF
refuses it without `reason-v1`, as Core does, and accepts an `ambiguous_mention`
finding only on a request that asked for it). Core then reports a one-character
resonator name it could not settle as `not_evaluated` with the reason
`ambiguous_mention`. The workbench lists these after the judged findings, folded, and
does not count them as conflicts or problems; the user adopts a candidate pair (the
next check judges it) or ignores it as an ordinary word.

A manuscript whose results were made with that feature saves as
`wuwaterm-manuscript-v5` ([specification](../contracts/manuscript-v5/SPEC.md)), which
records the feature in `review_features`, so a result is reused only under the same
features. v5 also holds gap-tolerant segment records: when explicit alignments leave
text outside every span (an edit invalidated one alignment of many), the aligned
segments keep their results and only the gap becomes a segment that needs a manual
split, instead of the whole manuscript. Web 0.4.5 and Windows 0.6.6 reject v5 files
with an explicit error and keep the manuscript they already have open. The Windows
client pinned in `contracts/windows-ref.txt` reads and writes v5.

### Term groups

In long mode the term list groups every segment's findings by term: how many
places, which segments, the translation actually used at each place (for example
`Camellya ×2`, no hit ×1) and a status (inconsistent or in conflict, to do, not
evaluated, confirmed). A place from a saved result that this session has not yet
checked against the live dictionary and matcher basis is to do and says so, so a
reopened manuscript's groups never read confirmed, and stay out of that filter,
until the live basis makes their segments current. Each place shows its context
and can adopt an official pair, be marked not a term, be confirmed again, have
only that place replaced with a candidate, or, when the translation has no hit
there, open an editor for that one segment's translation; each is one undo step.
Segments that could not be paired automatically are counted in a banner above the
segment list, with a jump to the first one that needs a manual split.

## Semantic review workbench

Semantic review is an experimental Core feature that is off by default. The
public Site does not enable it; a self-hosted Core can turn it on explicitly.
The track appears only when `/api/capabilities` lists `semantic-review-v1`, and
then carries an "Experimental" label. Without it the workbench shows no semantic
panel and everything else works the same: term review (per segment for long
manuscripts), translation (Core derives its context), segment progress, manual
splitting, import, export and re-review. A v2 manuscript imported there keeps its semantic decisions
and writes them back unchanged. Issues are listed in two tracks: term constraints
(literal dictionary matches, deterministic, no model) and semantic issues (model
output, labelled as possibly wrong). They can be filtered by status, category and
segment. Each issue shows both excerpts, the model's reason, the suggestion and at
most one alternative as a strike-through preview, and a fixed note when the
suggestion changes or introduces an official term form. The user accepts, adjusts
or ignores one issue at a time; the workbench then moves to the next open issue.
There is no accept-all. A withheld suggestion (`span_too_long`,
`replacement_too_long`) offers only adjust and ignore, and every accept first
checks that the complete range still reads the same. `J`/`K` move between issues
and `Enter` selects the issue in the text box. Every handling step can be undone.

Segments are sent one at a time. A run can be paused and continued; a failed
segment can be retried on its own. Only `shared_pool_busy`, which the Site returns
before admitting (and counting) a request, waits for the stated time and then
continues by itself. Every failure after admission was already counted and is never
resent automatically: an upstream rate limit stops the run at that segment until the
user continues, a timeout or server error marks the segment failed for a manual
retry, and two consecutive identical failures stop the run. A used-up daily quota
pauses the run with finished segments kept. Segment translation assembles the text
in order, so it stops at any failed segment instead of skipping it. Within the same
session it can continue from the failed segment. When Core returns a valid
translation rate limit with positive safe-integer `Retry-After` seconds, the
stopped run shows that delay and how to continue manually. After a partially translated
manuscript is reopened (either with explicit untranslated `alignments` or as an
unaligned partial prefix where translated paragraphs are fewer than source paragraphs),
batch translation can resume the remaining segments in sequence while keeping finished
translations and remapping/filling explicit `alignments`. An unaligned prefix is
offered only as a secondary "continue from paragraph N" action, because a finished
translation that lost its blank lines looks the same, and individual `untranslated` or
`ready` segments can also be translated/retranslated from the segment list with alignments
preserved and localized target edits remapped cleanly. Every run keeps
the direction it started with: a reply for another direction is not used.
Edits during a run never abort a request that is already counted; a result whose segment
text changed meanwhile is not used.

When the two sides cannot be paired (`needs_manual_split`), the segment list shows
both paragraph and sentence counts. One action turns every single line break into
a blank line on both sides, which resolves the most common cause (one side breaks
paragraphs with a single newline). A split helper lines paragraphs up by number,
marks rows whose length ratio is unlike the rest of the document, and inserts a
blank line between two sentences or merges two paragraphs with one click. When
both sides already have the same number of paragraphs, a split waits for the
matching place on the other side so the pairing is never broken half-way. Pairs
are never guessed; every step is an ordinary, undoable text edit.

Paragraphs are still paired by number when both sides have as many, but the page
also keeps which line was translated from which. When the text paired with a
paragraph is not its own translation, or not only or not all of it, confirming it
into memory, putting a memory entry in its place and translating it again all stop
and ask for the segment alignment (「分段对应」); a pair the user makes by hand
decides. A line left over from a deleted source line stops only the first two.
A paragraph with lines that still wait for a translation can take a memory
entry but cannot be confirmed.

Translation and review requests carry the previous segment (at most 400 scalars per side) as read-only
context and, by default, the manuscript's own human decisions before that
segment as occurrence-scoped precedents (Core ADR 0019); the user can turn
precedents off. A request over 32 KiB drops the furthest precedent first, then
shortens the context. Untranslated segments, and a blank translation of a long
source, can be translated segment by segment with the same context.
Semantic decisions are saved in manuscript v2 ([format](manuscript-v2.md));
exports list each issue with its handling status and keep
`sentence_meaning_evaluated: false`.

Import selection ownership follows a strict latest-selection policy: the latest chosen
file immediately supersedes any prior pending file read regardless of completion order.
If the latest file fails (oversize, unreadable, or invalid format), current manuscript work
is retained and that latest error is shown; obsolete earlier files never become a hidden
fallback. Starting an import read does not freeze editing or stop a running review. Newer
edits, choice/alignment changes, clears, undos, accepted replacements, or newly initiated checks
invalidate the pending read to preserve newer intent. If an existing check finishes while a
file is reading, an accepted import captures that newly arrived report into its acceptance-time
undo snapshot. The file picker input resets synchronously upon selection so selecting the
same file again triggers immediate processing without interference from prior completions.

Importing a text file or a manuscript file, or moving the term lookup query into
the source, replaces the document. The page asks first when the current work
cannot be restored from the manuscript imported in this visit (a matching
download still asks, because the page cannot confirm the file reached disk), and
the dialog defaults to keeping the current work. Keeping it leaves a running check
alive; confirming the replacement saves a snapshot and stops the old check. Undo
restores the prior work and historical reports, but a new explicit check is still
required. Replacement and undo do not send review requests.

When a fresh check cannot locate a target term, a visible candidate can open a
local revision dialog. The user enters an exact translation fragment, explicitly
selects one occurrence and previews its replacement before confirming. This
changes only that occurrence; adopting an official pair and requesting another
service check remain separate actions. Choices and historical reports are kept,
the report becomes stale, and explicit non-overlapping alignment ranges are remapped
in place (only ranges that the edit crosses, or that grow past the 2,000-scalar
span limit, are invalidated).

File reports are untrusted historical records, regardless of hashes or verdicts.
The first explicit check after import obtains fresh authoritative candidates.
Unchanged official choices can then be staged for a second explicit check;
an imported `not_a_term` decision always needs user confirmation. A source edit
can recover an occurrence only within an identical, unique whole source block;
changed, deleted or duplicate blocks cannot be guessed into new positions.
Direction, dictionary/rule basis or correspondence changes require confirmation.
Free-form text edits make reports stale. Explicit correspondences outside an edit
are kept or shifted and one that holds the edit is resized; only those the edit
crosses, whose source it empties, or that grow past the 2,000-scalar span limit,
are invalidated. An emptied target becomes
untranslated and keeps its source range. A direction change clears every explicit
correspondence. Undo restores them.
Partial candidate/source display does not prevent reusing a visible specific
candidate whose complete identity and fresh basis match. The next request still
validates that identity against the server's full snapshot; globally truncated
reports cannot restore choices automatically.

Users may confirm selected source/target ranges, including merged or split
sentences, or explicitly leave a source region unevaluated. Correspondences are
bounded non-overlapping scalar ranges with exact text. Without explicit ranges,
v2 uses decimal-aware sentence boundaries only when both sentence counts match.
Positional correspondence is a terminology-check scope, not proof of semantic
equivalence. Target occurrences cannot satisfy multiple source mentions.

Report comparison distinguishes new findings, positively resolved terminology
constraints, still-pending items and incomparable history. Only a fresh,
comparable positive check can resolve a prior conflict; disappearance,
global report truncation, omission and changed basis never mean resolved. Imported history
cannot establish resolution. Export includes current text and explicitly states
whether its report is current; no export certifies sentence meaning.
The findings list can be filtered by verdict, moved with previous/next, and
one finding can be the active item. Those controls are a local projection:
they do not call `/api/reviews`, and they do not change the report, choices,
manuscript, or export. Filter badges count findings of that verdict. They are
not `coverage.not_evaluated`, and the verified filter does not mean the
manuscript is current. Source and target jumps run only when the current text
still matches the report span exactly, converting Unicode scalar offsets to
the textarea's UTF-16 selection. A stale or edited manuscript keeps the
historical findings browsable and leaves an inexact jump disabled. Each
candidate can expand the `source_file` and `source_id` stored on that report.
That evidence is not the service's `/api/meta` dictionary provenance.
Each runtime report also records the decisions actually submitted. A changed
decision is incomparable, not a resolved old constraint. For a partially shown
candidate/source list, only the identical explicitly selected, visible candidate
under the same full basis can support a resolved terminology constraint;
automatic partial evidence and globally truncated reports remain incomparable.

The endpoint remains `/v1/reviews`: absent `review_version` retains the original
v1 request/response and segmentation behavior. The Site opts into `review-v2`,
which adds candidate identities and a content-derived dictionary revision from
one read snapshot. Nonempty choices require current source/rule/dictionary
context and are checked against the authoritative snapshot. The Site performs
one upstream call per admitted explicit check; save/import/edit/select/compare
and export perform none. Deploy the dual-protocol API before the v2 Site;
roll back the Site to its v1 version before reverting the API.
`review-v2` stays the request protocol. Its default response retains the old
key set and omits `matcher_revision`. Without a capability header, nonempty
three-key resolution contexts remain fresh when source, rule, and dictionary
revisions match. An explicitly supplied matcher revision must also match.

The new Site sends `X-WuwaTerm-Matcher-Basis: 1` on v2 upstream requests.
Only that exact value opts into reports carrying `matcher_revision`, a separate
identity for the ordinary-word span rule. In this mode a nonempty resolution
context must carry the current matcher revision; omission or mismatch is stale.
Other header values are invalid for v2; v1 ignores the header and omits the field.
Deploy the compatible API first, then the Site that sends this header. Roll back
that Site first, while the new API still accepts legacy three-key resolutions,
then revert the API. A historical manuscript still imports, but a kept span
whose saved basis lacks the new matcher is `basis_changed` on the new Site.

The dictionary also carries two free-text lock exclusion metadata keys,
`free_text_lock_exclusions` and `free_text_lock_exclusions_zh`, recording
corpus evidence that a surface is usually an ordinary word: it is locked
at least ten times in official text while the parallel official line
carried the official form in under one fifth of those lines. `review-v2`
consumes the same evidence for a different purpose than sentence locking,
which keeps its own behavior. An unresolved mention of such a surface
keeps its finding and every candidate but is returned `not_evaluated`
with no target span, so it consumes no target occurrence. 未评估 with
candidates means selectable, not asserted: the presence of an official
form in the target alone does not verify it. An explicit `official_pair`
resolution still runs the authoritative check — verified with the exact
target span, `confirmed_conflict`, or `not_evaluated` per the existing
rules — while `not_a_term` records user intent, not official verification.

A report whose findings are all such mentions reaches
`coverage.evaluated = 0`, and the exports then show the zero-coverage
line. That is honest: nothing was evaluated, and zero findings or zero
evaluation never means the translation passed. In report comparison, a
finding downgraded from `needs_review` or `verified_constraint` to
`not_evaluated` is classified incomparable, never resolved. A database
without these keys behaves as if no surface were excluded from automatic
assessment; an invalid key is ignored with one warning naming that key
only, while the other key still applies.

This is an automatic-assessment policy change and nothing else:
`rule_version` stays `review-v2`, and the exclusion metadata is not part
of the content-derived term-row dictionary revision. The request
protocol, candidate identity, matcher-basis behavior and the deployment
ordering above are unchanged by it.

## Interface language and report exports

The interface is bilingual (Chinese and English). The choice is a single
`wuwaterm-lang` preference cookie (`zh`/`en`, one year, no other value),
read server-side so the first paint matches the saved choice; first visits
default to Chinese and any missing translation falls back to Chinese copy.
Switching languages re-renders copy only: it never rewrites the manuscript,
user input, terms, proper nouns, source evidence or the translation
direction, keeps the active finding, expansions and report currency, and
sends no translation, review or meta request. Browser tests check that the
language choice is the only cookie and that by default (with opt-in switches
off) workbench state is not written to browser storage; the client-secret scan
also enforces a source-file allowlist for browser storage access alongside
checking emitted artifacts.

Downloads remain local: the manuscript JSON (`wuwaterm-manuscript-v1`, `-v2`, `-v3`, `-v4` or `-v5`,
the lowest that holds the work), the result JSON (`wuwaterm-result-v2`), the translation TXT, and a readable
Markdown snapshot of the full report (`wuwaterm-report.md`). The Markdown is
generated from the current workbench state without requests and without
state changes; it lists every finding unfiltered with spans, excerpts,
official candidate pairs and their source records, the report's own rule
version, dictionary revision, source commit, revisions and request id (never
the application version), coverage including zero-coverage semantics,
truncation flags, submitted decisions, kept local choices with honest
status, and the previous-report comparison. Current, stale-edited and
imported-untrusted reports are worded differently and never merged; zero
findings does not mean the translation passed, and no export certifies
sentence meaning. User text in the Markdown is literal (code spans and
fences that grow past any backtick run), so report structure, links and
HTML cannot be forged by manuscript content.

## Shared pool contract

There is no per-visitor, per-IP or personal fair-use allowance. A single caller
can exhaust the entire pool. D1 stores one singleton row of aggregate counters:
second/minute/day window numbers and admitted request/input counts. It never
stores or derives visitor identifiers or IPs, and never stores hashes, input,
output, request IDs, accounts or history. No cleanup scheduler is required: the
row is overwritten as active windows advance; inactive old aggregate windows can
remain until another admission. This is not a time-based deletion promise.

| Boundary | Public beta ceiling |
| --- | --- |
| All upstream routes combined | 6 admissions / fixed UTC minute; 1 / UTC second |
| Translation | 1 admission / fixed UTC minute |
| Terms | 240 admissions / UTC day |
| Translation | 30 admissions and 12,000 raw Unicode characters / UTC day |
| Optional meta | 60 admissions / UTC day |
| Review | 60 admissions / UTC day; does not increment translation or character counters |
| Inputs | query <=200 trimmed Unicode characters; a translation request carries the whole manuscript, at most 200,000 characters, and is charged for each part it gets back; review source and target each <=2,000 raw characters; streamed body <=32,768 bytes (65,536 for reviews and structure checks, 4 MiB for document translation) |

Terms, translations and reviews have independent daily counters. Disabling translation,
exhausting its count or character pool, or VPS model unavailability does not
disable terms or reviews. An available snapshot includes `reviews` in the same
shape as `terms`; it is a shared snapshot, not a personal reserve; a response
that omits the key is not a complete quota snapshot. Terms can still be busy under the total short window, its own
daily cap or infrastructure failure.

One atomic conditional SQLite UPSERT checks and increments all applicable
counters. No read-then-write race or partial multi-counter admission.
Database clock determines the windows. Admission precedes exactly one BFF
fetch. There is no automatic retry, and the request count is never given back.
Missing/invalid settings, missing D1, a failed admission query and acquisition
exceeding 1s fail closed, with no upstream call. Rejected requests do not count
as admitted requests.

Translation characters are charged with the result, so nothing is ever refunded:

- Admission only checks that the day has room for the first unit (at most 2,000
  characters, or what is still untranslated).
- `/api/documents/translations` charges a unit once, when its translation is
  finished and before it is forwarded. Announcements and drafts are free, so a
  pause, a closed page, a lost connection, an upstream error or a reclaimed Worker
  before that point costs no characters.
- A unit that no longer fits the day is stopped when Core announces it; this only
  reads the counters. Several streams can run into the limit together; none is sent
  beyond it.
- The page gives each translation a random number, sends it as
  `X-WuwaTerm-Translation-Run` and keeps it in both tab and browser storage until everything has
  arrived. The statement that charges a unit also leaves a receipt in the same row:
  a key made from the SHA-256 of the number and of number, direction, occurrence
  and text, with three free sends. Equal source units count separately. Their
  occurrence index counts completed copies and then copies in this response.
  The first keeps its previous key. Changing how many copies are complete or
  changing segmentation can change which receipt a later copy uses. The same unit under the same number takes one of those instead of
  a new charge, on any Worker instance and after a restart. Other text, another number
  or a request without one is charged.
- A single passage translated from the pairing or review panel has its own
  number. Other occurrences in the request supply context. They do not change
  its receipt. Tab and browser storage match an interrupted passage by the
  native digest of its document, units, source, target and relative links,
  plus direction. Moving it through other edits or saving and reopening the
  manuscript can retain that number. No text or receipt is added to the file
  for recovery. Successful delivery removes the number, so asking again is
  fresh work. Blocked browser storage limits this to the current page.
- What was charged can still be fetched when the day is used up. A translation with a
  receipt the page does not have the text for is admitted without room for more
  characters, and beyond the 30 requests as well. The 30 daily resend requests
  for the whole site (`resends_used`) can send only paid units. An exact
  receipt for the entire pending range uses this allowance from the start,
  preserving the normal daily request count. The last unit of a longer
  delivery also records a digest of the run number, requested direction,
  source, scope and completed ranges. An identical request can then resend
  the batch in one stream. The digest is written in the same statement as
  the last charge. It grants no extra sends. Every unit still needs its own
  unspent receipt, even when a different request used some of them earlier.
  A partially settled or changed request may contain new work and still uses
  an ordinary slot when available. All attempts count against the short
  windows. A resend can call Core again. The site receipt gives no guarantee
  about a model provider's usage or bill.
- Receipts end with the UTC day. After three resends the unit is refused instead of
  starting a new charge. The row can hold the entire public daily character allowance
  as one-character units. At the storage cap a new keyed charge is refused until rollover.
- Ordinary continuation follows the document ID saved by both editors and
  the chosen direction. Each interrupted request gets its own storage key.
  A reload consults the tab before the browser. Opening another file, clearing
  the editor or importing text as a new manuscript does not take the old
  receipt, even if the words are identical. An explicit replacement also
  checks both original texts, so it cannot spend a continuation receipt.
- On a fresh page with no file or target, pasting the same unsaved source
  can recover an outstanding translation. Its local check combines the random
  number and exact source. The check is not sent to the site. A new file
  or an explicit clear starts independent work. Recovery cannot identify a
  lost draft across browsers or after site data is cleared.
- A caller that leaves before a unit is finished has seen at most the draft of that
  one unit. Closing the stream stops the model call in progress, which reads at most
  11,000 characters of source. On the public Site the 12,000 characters charged in
  one UTC day are therefore sent at most four times, 48,000 in all, and at most
  60,000 more are shown as unfinished drafts (30 requests; the 30 extra ones can
  only show text already charged for).
- A charge that fails or times out withholds the translation and ends the stream
  with a retryable error. If the write landed late, its receipt is in the row and the
  next try is free; otherwise the next try charges it once.

An admission that answers "no" has already proved the database is live, so the
read that only classifies that refusal cannot turn it into unavailability: when
that read itself fails, the refusal is `429 shared_pool_busy` with a one-second
retry, never `503 shared_pool_unavailable`.

Public beta ceilings reserve headroom against the upstream
device contract, including adjacent fixed-window bursts and dispatch delay.
The extra second gate reduces bursts. Network delay and other users of the
same credential can still produce upstream 429; upstream admission remains
authoritative. The values shown by the live Site are a changing snapshot, not
demonstrated sustainable throughput or an availability promise.

The pool limits admitted upstream work and translation input. It does not
guarantee a currency bill, fairness, availability, DDoS resistance, or bounded
inbound Worker/D1 requests. A <=2,000-character client request uses the existing single model
attempt path, when dictionary-first processing requires it.

## Runtime configuration

Existing secret values stay server-only in the Sites environment. Never put
them in hosting metadata, browser code, source control, evidence or URLs.

| Variable | Contract |
| --- | --- |
| `WUWATERM_API_BASE_URL` | Existing pinned HTTPS mount; unchanged |
| `WUWATERM_API_ALLOWED_HOST` | Existing exact lower-case hostname; unchanged |
| `WUWATERM_SITE_DEVICE_TOKEN` | Existing dedicated device; unchanged |
| `WUWATERM_SHARED_POOL_ENABLED` | Must explicitly equal `true`; otherwise all upstream requests fail closed |
| `WUWATERM_TRANSLATION_ENABLED` | `true` enables the current public translation surface; `false` pauses translations while preserving the independent lookup pool |
| `WUWATERM_PUBLIC_ORIGIN` | Exact approved HTTPS Sites origin with no trailing slash, credentials, path, port or query; enables canonical/OG/robots/sitemap metadata |

`.openai/hosting.json` declares logical `DB` only; no real database ID or
secret. `db/schema.ts`, `drizzle.config.ts` and generated `drizzle/` migrations
own schema changes. Runtime never creates/alters tables. Sites owns production
resources and applies migrations. A failed deployment can leave migrations
applied: inspect the applied boundary before retrying and never edit applied
migration history. `0002` and `0003` add the columns `receipts` and `resends_used`
to `shared_pool`; apply them before the code that uses them, which otherwise answers
every request with `shared_pool_unavailable`. The previous code runs on the new
table, so going back needs no change to the database.

The current public origin publishes canonical, robots and sitemap metadata. The
origin never derives from request or forwarded hosts. All API responses remain
no-store/noindex and public UI errors use fixed copy.

## Validation and operations

`Web CI` runs the verification listed in
[README.md](../README.md#development-and-verification) on every pull request. The
core of that list, from the repository root:

~~~sh
npm ci
npm test
npm run typecheck
npm run lint
npm run build
npm run verify:no-client-secret
~~~

Tests include proxy failure/secret contracts, real SQLite boundary fixtures and
a genuine local Cloudflare D1/Worker concurrency test using a synthetic upstream.
They do not prove a current Hosted deployment, physical VPS binding, model
reliability or public uptime. Browser acceptance and live probes are separate
evidence and must be labelled with their observation time.

### Deploying a new version without dropping the previous chunks

Sites serves one immutable deployment at a time, and the client chunks carry
content hashes in their file names. A tab, a back/forward entry or a refresh
already in flight can still hold the previous HTML after a switch and ask for
the previous chunks. When those URLs 404 the old page fails to load; reloading
it by hand discards page state, so an unsaved manuscript is at risk. Stage the
new `public-build-dist` artifact with the previous artifact's unique hashed
JavaScript chunks before deploying:

1. Download the `public-build-dist` artifact of the Web CI run for the commit
   being deployed, and the one for the version the live Site was built from
   (the deployment record names it). Check each zip against the digest GitHub
   reports for that artifact.
2. Extract both into empty directories, for example `/tmp/sites-48` and
   `/tmp/sites-47`.
3. From the repository root, stage the deployment directory:

   ~~~sh
   node web/scripts/stage-sites-dist.mjs --current /tmp/sites-48 --previous /tmp/sites-47 --dry-run
   node web/scripts/stage-sites-dist.mjs --current /tmp/sites-48 --previous /tmp/sites-47
   ~~~

   The public Web is a Vite/vinext build. Starting at the previous
   `vinext-client-entry-manifest.json`, the script follows quoted relative ESM
   specifiers (static, re-export and dynamic `import()`) and `new URL(...,
   import.meta.url)` static asset references with a visited set, and copies
   only the reachable `client/_next/static/chunks/<hash>.js` chunks and
   `client/_next/static/workers/<name>-<hash>.js` workers the new artifact
   lacks. An asset the previous entry graph cannot reach is left behind. It
   writes the bytes it already read with flag `wx`, so an existing path is
   never overwritten; a same-named chunk or worker with identical bytes is
   skipped, while one with different content, a symlink, a missing dependency
   or a path outside `client/_next/static` aborts before anything is written.
   Non-JavaScript specifiers (`./package.json`, `./x.jsx`, `./x.js.map`) are
   ignored. Run it again after a successful merge: it is idempotent and still
   walks the previous graph.
4. Deploy the staged directory through the existing Sites procedure, keeping
   the previous version for rollback, and read back that the retained chunk
   URLs answer 200.

CI keeps the artifact for seven days. Before it expires, retain that version's
original client tree (at least `client/_next/static/` and the entry manifest)
with the deployment record. When the artifact is gone, pass the retained
directory as `--previous`; the script reads only the entry manifest and what it
reaches from there. After the deployment, replace the retained tree with the
new version's original client tree. Keep one generation: the walk starts at
the entry manifest, so an older generation already merged into the retained
tree is not carried forward, but rotating instead of growing keeps the input
honest and small.

The retained chunks are immutable, so they only cost storage. This staging
step changes nothing in the Web CI build, the self-host packages or D1. If the
previous version was withdrawn for a security reason (a vulnerable or
malicious chunk, a leaked secret), do not reuse its assets: deploy the new
artifact alone, or remove the affected files first.

Any later change to the public slug, platform access control, D1/environment,
saved version, translation switch or deployment still requires reading the
exact current object and retaining rollback/readback evidence; credentials,
deleting production data and spending remain the owner's decision. Turning off
translation preserves the independent lookup pool; never clear live counters
as a recovery shortcut.

Historical owner-only, M0, runner-blocked and private-acceptance records remain
historical evidence. The current public beta does not rewrite them into success
or prove steps that those runs left unresolved. See the original
[shared-only design](https://github.com/My-Denia/WuwaTerm/blob/3c51ca340f0e5c1dc0c0cf4e32ff6703af9ba841/docs/superpowers/specs/2026-09-02-wuwaterm-shared-beta.md).
