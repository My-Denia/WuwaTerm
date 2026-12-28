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
and model. Turning it off removes its `localStorage` flag and stops sharing on
the next request, including during a long translation. Document anchors and text
already inserted into the manuscript remain subject to the usual document controls.

The WuwaTerm application does not create visitor profiles or history and does
not read, parse, store or infer visitor IP addresses. Its shared-pool row stores
aggregate time windows, admitted request counts and translation input-character
totals — not input, output, request IDs, browser identifiers or per-person
allowances. So that a part translated again after a lost connection is not
charged twice, the row also holds a truncated SHA-256 digest of each part charged
that day and how often it may still be sent without a charge. The digest covers
the text and a random number the page gave the translation; neither is stored, and
the digests are cleared by the first request of the next UTC day. Clearing site data removes three kinds of saved information.

1. **Send personal references** opt-in flag (`localStorage`, off by default, contains no user text).
2. **Unfinished deliveries** use `sessionStorage` and `localStorage`. Each entry has a random run number and a manuscript ID or digest. Only the random number goes to the site as a retry identifier. Source and translation text are never stored here. An entry expires with the UTC day and is removed in this tab and shared storage when its result arrives.
3. **Auto-save draft in this browser** (off by default): only after you turn it on does the browser store the opt-in flag in `localStorage` and keep manuscripts edited in manuscript mode as the same `.wuwaterm` payload as “Save manuscript” (including character profiles and adopted translations in the manuscript, never standalone My terms or Translation memory) in IndexedDB on this device only — never uploaded and never sent in requests — saving about 1 second after you pause and every 5 seconds while typing continuously, so you can restore them with one click after reloading or reopening. Replaced manuscripts remain as recoverable drafts until you delete them. Turning the switch off immediately clears all stored drafts and the preference; clicking “Clear local draft” deletes this tab's draft and unrecovered drafts without deleting drafts open in other tabs; clearing the manuscript deletes this tab's draft.

Results remain in the current page by default, and refreshing or closing clears
them. The review workbench asks before link navigation only when the current work
matches neither the imported manuscript nor the latest browser draft (or when a
request is in flight or unexported My terms / Translation memory remain).
Cross-page links load full documents, so Back, Forward and reload request the
browser's own warning when unsaved work remains; cancelling keeps the current
work. The site cannot confirm a manuscript download reached disk, an abrupt
close or crash can still lose up to about 5 seconds of recent edits even with
browser-local drafts enabled, and browser storage can still be cleared by
private mode or site cleanup, so keep a downloaded manuscript file for long-term work.

That application boundary is not a promise that every infrastructure layer has
zero logs or retention. Hosting, network transport and the configured model
provider may process technical data for operation, security or fault diagnosis.
Do not submit personal information, passwords, tokens or other sensitive text.
The shared beta is first-come, has no per-visitor fairness guarantee and no SLA;
see [Public Beta Site](sites.md) and the live
[privacy notice](https://wuwaterm.denia-official.chatgpt.site/privacy).
