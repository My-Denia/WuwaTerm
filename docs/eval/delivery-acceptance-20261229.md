# Delivery checks for Core 1.0.17 and 1.0.18

29 December 2026 • [Core 1.0.17](https://github.com/My-Denia/WuwaTerm/releases/tag/v1.0.17) • [local Web 1.1.12](https://github.com/My-Denia/WuwaTerm/releases/tag/web-v1.1.12) • [Windows 1.1.8](https://github.com/My-Denia/WuwaTerm-Windows/releases/tag/v1.1.8)

Use this record when deciding whether to update or roll back a component.
A completed request, a populated translation unit and a complete translation
are three different checks.

## What survives an upgrade

The [release build](https://github.com/My-Denia/WuwaTerm/actions/runs/52561065482)
and all ten public files matched byte for byte. The shared libraries in both
archives matched the respective 0.4.24 wheels. The
[image promotion](https://github.com/My-Denia/WuwaTerm/actions/runs/52562583263)
published the recorded runtime and builder digests. All 40 previously checked
patch tags retained their digests.

- **Windows** — The [Windows run](https://github.com/My-Denia/WuwaTerm-Windows/actions/runs/52562617905)
  first ran the published GUI's self-check. The corresponding Python client
  then started the actual Windows programs in the portable layout. A truncated
  download left 1.0.16 runnable. A complete download, trial, restart, return
  to the bundled version and reselection preserved an imported test dictionary
  and an edited workfile. The editor kept 0.4.23 throughout. The bundled
  workbench changed from 1.1.10 to 1.1.12 with Core.
- **Game data** — The Linux bundles opened the same Global 4.0.0 / 4.0.8
  revision offline through 1.0.16 → 1.0.17 → restart → 1.0.16. An explicit
  update with that already current data left both SQLite files and the active
  generation unchanged. Older builders may still require a rebuild.
- **Local Web** — The 1.0.16 executable installed 1.1.12 alongside 1.1.11.
  Starting 1.0.17 with the same selection served the installed copy. Removing
  or shortening each of the five generated scripts and styles in turn, or
  removing the stamp, entry page or WASM file, triggered fallback in all 13
  cases. We checked the status command, running service and bytes served for
  the HTML, five assets and WASM. Restoring the files recovered the selection.
  Size checks cannot detect a same-length change. See [recovery instructions](../standalone-core.md#update-the-web-workbench).

The [Chromium check](https://github.com/My-Denia/WuwaTerm/actions/runs/52564672537)
started the published Linux binary with empty storage and with a small test
dictionary. Both 390 × 844 and 1366 × 860 showed the setup action. In the
configured case we saved and cleared dummy model settings, paired two
paragraphs, confirmed the second in translation memory, switched to manuscript
mode, downloaded the draft and imported it in a second tab. Both texts and
the document identity survived. The browser made no off-origin requests.

## What a replay can establish

We played previously captured outputs through the released Linux executable
and the tagged Web and Windows client code. The two long documents also went
from Web to Qt and back using v8 files after an interruption, while under
review and after repair. Four returned snapshots per document were read
again. The retained text, decision, undo, redo and recheck after editing
survived. Provider replies were replayed at a local HTTP endpoint.

| Observed failure | Result and remaining check |
| --- | --- |
| 1,371 untranslated Han characters on lines 35–76 | Four units populated. Unit 2 still required inspection. |
| More than 1,000 characters repeated from the preceding unit | Unit 3 flagged. The highlighted 109-character match is an anchor. Inspect the surrounding paragraph before replacing anything. |
| Two lines skipped in a direct translation with a normal stop | No automatic detection of the 158-character gap. Pairing the surrounding passages let the editor request only the missing range. |
| HTTP 200, a diagnostic in the content field, an error model and a normal stop | Both recorded failures produced an error, no inserted text and no additional character debit. A deliberate retry with a valid answer was written once. |

A recheck of 20 earlier deliveries (63,704 source characters, 38 requests,
46 units) preserved the non-whitespace source after resolving 37 locked
references. The captured replies and corresponding manuscript text also
matched after whitespace normalization. We could reuse 34 matching requests
covering 17 complete documents with the release. Three documents had changed
instructions, so the earlier outputs cannot score their new prompts.

### Calls, quota and billing

An earlier free Flash gateway run made eight model requests for eleven
submissions. The gateway reported 3,736 input and 195 output tokens. All
eight request bodies reproduced on this release. We replayed the original
text with the same interruption points and compared the site ledger.

| Action | Observed effect |
| --- | --- |
| Restore the same lost reply with the service still running | No second provider call or character debit. |
| Translate again deliberately | A new call and a new debit. |
| Recover after losing the running service's cache | Another inference was needed. The retained same-day receipt prevented a second character debit. |
| Two overlapping tabs for the same saved draft | One provider request and one character debit. |
| Stop before a finish reason | No delivered characters. Explicit resume made a new request. |
| Lose only the final stream sentinel after a valid stop | The completed answer remained available. |

Failure injection into the published Python transport covered 21 streaming
and non-streaming cases. A 502, 504, dropped connection, short body or
incomplete generation did not cause an automatic repeat. Explicit 429 and
503 refusals with a retry hint allowed a second attempt. Attempt limits
still apply to failures. Separate processes do not share the running cache.
Neither a local debit nor a prefix-cache hit establishes an upstream charge
or guarantees exactly-once provider execution.

## Windows editing

The [paired Windows run](https://github.com/My-Denia/WuwaTerm-Windows/actions/runs/52560716455)
used the same runner, Qt 6.12.1 offscreen, fresh processes, rotated order,
each release's verified wheels and a 1280 × 810 workbench. The timed loop
includes the cursor move, keystroke and event processing. We checked texts,
history, undo and redo outside the loop. A third arm retained strong Python
references on 1.1.8 to isolate the effect of retaining both full strings.

| Median per run | 1.1.7 | 1.1.8 | 1.1.8 with retained strings |
| --- | ---: | ---: | ---: |
| 3,200 units, 50 jumps and edits, 12 rounds | 293.4 ms | 273.6 ms | 282.6 ms |
| 3,200 units, 50 consecutive keys, 12 rounds | 75.2 ms | 69.0 ms | 69.3 ms |
| 1,200 longer units, working set growth after 50 jumps and edits, 4 rounds | 48.0 MB | 5.5 MB | 50.8 MB |

The current release won 11 of 12 jump rounds and all 12 consecutive rounds.
Against retained strings the new history cost about 0.4 ms per undo and redo
on the jump workload. Both were faster than 1.1.7. Linux offscreen timings
varied widely. The earlier 6.9% slowdown did not reproduce consistently.
A separate 960-edit run on each OS checked all 50 retained undo and redo
steps and five disk reads. The Windows bursts finished before the periodic
save timer fired, so those Windows writes were explicitly flushed. Linux
also observed seven automatic timer firings. These checks do not measure
hardware input methods, physical display latency or human editing time.

## Follow-up for [Core 1.0.18](https://github.com/My-Denia/WuwaTerm/releases/tag/v1.0.18)

The new wheel fixes one kind of unnecessary retry on the first request
to an endpoint. When the provider names a problem with message content,
removing `thinking` cannot fix that message. A local HTTP server received
two POSTs with 1.0.17 and one with 1.0.18 in all four combinations of
400 / 422 and streaming / non-streaming. Neither version accepted the error
as a translation. Eight controls retained the previous behavior, including
one compatibility retry for an unnamed error. Request counts alone do not
measure provider charges.

- All ten published files matched the [build](https://github.com/My-Denia/WuwaTerm/actions/runs/52574404134).
  The [promoted images](https://github.com/My-Denia/WuwaTerm/actions/runs/52576156257)
  matched the manifest. All 42 earlier patch tags checked kept their digests.
- The 20 recorded texts, 11 submissions, 21 injected failures and 13 cases
  of missing or truncated Web resources gave the same results as 1.0.17.
  Replaying responses locally did not require fresh provider calls.
- The [Windows run](https://github.com/My-Denia/WuwaTerm-Windows/actions/runs/52576249989)
  checked the 1.1.8 archive and used its matching client to launch the
  released executables. After the first upgrade to 1.0.17, truncating the
  1.0.18 download left 1.0.17 active. Completing the update, restarting,
  switching back and forth offline and restoring the bundled Core preserved
  the test dictionary and edited workfile. The editor stayed on 0.4.23.
- On Linux, interrupting the update from a 3.8.0 dataset built by 0.33.0
  left 13,083 terms and 3,146 entities available in 1.0.17. Restoring
  connectivity and updating the same directory gave 13,990 terms and
  5,050 entities on 4.0.0. Both database files matched the current build.
  With current data, 1.0.17 → 1.0.18 → restart → 1.0.17 required no download.

## Maintenance boundary

Preserve official names, relevant evidence and users' corrections. Escalate
reproducible loss, wrong association, repeated billing and missing source
context. A correct input can still yield an incorrect interpretation.
Use local review or retranslation for that case. Do not infer manual time
savings from judge counts. The [earlier Flash holdout](unseen-v3-holdout-20261221.md)
and [knowledge comparison](knowledge-on-fresh-texts-20261228.md) used earlier
releases and different samples. This release replay supplies no new estimate
of model quality or paid costs.
