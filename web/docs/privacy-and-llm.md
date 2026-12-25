# Public Web privacy boundary

Backend processing and operator configuration remain documented in the
[backend privacy guide](https://github.com/My-Denia/WuwaTerm/blob/main/docs/privacy-and-llm.md).

## Anonymous Public Beta Site

The no-account public beta is
<https://wuwaterm.denia-official.chatgpt.site>. Its browser sends terms and
sentences only to same-origin `/api/*`; the Hosted server-side proxy forwards
them to the authoritative VPS `/v1` API with a credential that never enters the
browser. Dictionary-first processing and term locking remain backend behavior,
not a second implementation in the Site.

Semantic review is experimental and off by default (not enabled on the public
Site). Where a self-hosted service turns it on, it sends both the source segment and its translation, plus the
optional previous-segment context and human precedents you chose, to the
service's model. The Site does not store or log them. Translation may likewise
send optional context when the service supports it.

**Send personal references** is off by default. On services supporting
translation context and `user-memory-context-v1`, opting in allows each
translation request to send up to 16 matching personal terms with their notes
and up to three similar confirmed translation pairs to the connected backend
and model. The browser stores only the opt-in flag for this feature in
`localStorage`. Turning it off removes that flag and stops sharing on the next
request, including during a long translation. Document anchors and text already
inserted into the manuscript remain subject to the usual document controls.

The WuwaTerm application does not create visitor profiles or history and does
not read, parse, store or infer visitor IP addresses. Its shared-pool row stores
aggregate time windows, admitted request counts and translation input-character
totals — not input, output, request IDs, browser identifiers or per-person
allowances. So that a part translated again after a lost connection is not
charged twice, the Web server keeps the SHA-256 digest of the last 512 charged
parts and how often each may still be sent without a charge, in process memory
only: never the text, never in the database, cleared on restart. Results remain in the current page by default, and refreshing or closing clears
them. **Auto-save draft in this browser** is off by default; only after you turn
it on does the browser store the opt-in flag and keep manuscripts edited in
manuscript mode as the same `.wuwaterm` payload as “Save manuscript” (including
character profiles and adopted translations in the manuscript, never standalone
My terms or Translation memory) in IndexedDB on this device only — never
uploaded and never sent in requests — so you can restore them with one click
after reloading or reopening. Turning the switch off immediately clears all
stored drafts and the preference; clicking “Clear local draft” deletes this
tab's draft and unrecovered drafts without deleting drafts open in other tabs;
clearing the manuscript deletes this tab's draft; clearing site data removes
everything. The review workbench asks before link navigation when
work cannot be restored from the imported manuscript (or has not yet been written
to the browser draft, or when unexported My terms / Translation memory remain).
Cross-page links load full documents, so Back, Forward and reload request the
browser's own warning when unsaved work remains; cancelling keeps the current
work. The site cannot confirm a manuscript download reached disk, and browser
storage can still be cleared by private mode or site cleanup, so keep a
downloaded manuscript file for long-term work.

That application boundary is not a promise that every infrastructure layer has
zero logs or retention. Hosting, network transport and the configured model
provider may process technical data for operation, security or fault diagnosis.
Do not submit personal information, passwords, tokens or other sensitive text.
The shared beta is first-come, has no per-visitor fairness guarantee and no SLA;
see [Public Beta Site](sites.md) and the live
[privacy notice](https://wuwaterm.denia-official.chatgpt.site/privacy).
