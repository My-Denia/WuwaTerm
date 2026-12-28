# Cross-repository delivery

The Web workspace in this repository owns the browser, same-origin BFF,
Node dependencies and hosting build. Core owns matching, document semantics
and the API. Windows and Telegram ship independently.

## Contract checks

The Web CI pins the backend using `contracts/backend-ref.txt`; the backend CI
pins a Web commit independently. A passing pair proves compatibility for those
two commits, not arbitrary future releases. Update pins in reviewed PRs and
record the producer and consumer SHAs. Do not replace a SHA with a moving branch.

Web CI verifies the Windows checkout, its Core lock, and the published
wheel digests. When both clients pin that Core commit, the same verified
native wheel serves both contract suites. If the pins diverge, Windows runs
with its own released pair of wheels and Web builds its binding from the
separately pinned source. Both paths check the embedded commit. A broken
download fails the check, so rebuilding from source cannot mask it.

The current pinned SHAs and their change history live in [contracts/backend-ref.txt](../contracts/backend-ref.txt) and [contracts/windows-ref.txt](../contracts/windows-ref.txt).

The Web and Windows manuscript contract test exchanges manuscripts in every format in both
directions: the Unicode v1 case, every valid `contracts/manuscript-v2/`,
`contracts/manuscript-v3/` and `contracts/manuscript-v4/` fixture, is read alike by both and
written back to its canonical bytes, every invalid fixture is rejected by both with its
code, the explicit-alignments fixture gets the same alignment input digests, and a long
manuscript with choices, a target-only edit and progress, built by each client's own
runtime, gives the same v3 bytes and is kept unchanged by the other. Every
`contracts/manuscript-v5/` case is handled alike too: the same parse and canonical bytes
for a valid file, including those written back in a lower format, and the same code for an
invalid one. Long manuscripts built by each client's own runtime give the same v5 bytes
with all three v5 additions, with gap-tolerant records alone and with a recorded review
feature alone; the same steps without them give the same v3 or v4 bytes. In each of those
cases each client keeps the other's file unchanged and derives
the same reuse state for every record. The v4 and v5 cases carry no transitional
expectation: the pinned consumer reads, writes and rejects the same files as the Web, in
both directions. The v4 schema rejects v5 content (`tests/manuscript-v5.test.mjs`).

`contracts/manuscript-v6/` is the container contract that persists a structured
localization skeleton and the paragraphs a person edited or confirmed, and still writes a
lower format when neither is present. `contracts/manuscript-v7/` adds session entity
profiles as its 17th top-level key under the same minimal-version rule.
`contracts/manuscript-v8/` adds `translation_state`, what is translated and who changed it,
as its 18th key; a save always writes v8, whatever the file holds, and only the separate
compatible copy writes a lower format. All are authored here with their shared fixtures,
and the Windows client pinned in `contracts/windows-ref.txt` reads, writes and rejects
them alike, so the parity statements above cover v1 to v8.

The structure-check and ambiguous-mention contracts also run against the live Core: a
review sent with `ambiguous-mention-v1` returns the unsettled name last and unjudged, an
`official_pair` resolution of it is judged by Core and a `not_a_term` one keeps its
candidates, and a `/api/structure-checks` batch built by the workbench passes the real
parser and BFF and is validated against the request.

The dense review contract runs against a live Core checkout, not a recorded body: the
contract suite starts that checkout's own application object on a loopback socket and sends a
`/api/reviews` request through the real parser and BFF, once with
`X-WuwaTerm-Review-Features: dense-128,reason-v1` and once without it, including a body
above 32 KiB. Web CI passes `contracts/backend-ref.txt` as that checkout and Core CI's
`API to Web contract` job passes the Core pull request's own commit, so the same suite proves
the pinned pair and a candidate Core before it merges. Both features are a consumer-side
opt-in: the BFF forwards the header only when the browser sent it, and the BFF's validator
accepts the 32-finding answer, so the Web works against a Core with them and against one
without.

The meta contract sends actual Python API response bodies through the real BFF.
The label contract compares the Python category/reason keys and existing Windows
Chinese labels with Web projections. Web-only unit and browser tests do not need
a backend checkout. Missing contract inputs fail the explicit contract command.

The BFF forwards only the response keys it reads and drops the rest, so an added
response key is compatible. Web releases up to 0.19.0 reject unapproved keys, so
release a newer Web before an API that adds one reaches them. Removing or
retyping a key, or adding an enum value the Web validates, can still break an
older consumer: keep the public allowlist and decide the order for each schema
change. For matcher/report capabilities required by a new consumer,
release a backward-compatible API first, then the Web. Roll back in reverse order
only while the paired versions remain compatible. Do not assume these two cases
have the same deployment order.

Keep the `/v1` API path, report `rule_version`, dictionary `schema_version`,
opt-in `matcher_revision` hash and the `wuwaterm-manuscript-v1`, `-v2`, `-v3`,
`-v4` and `-v5` formats distinct.
The matcher hash is requested with `X-WuwaTerm-Matcher-Basis: 1`; it is not
a report field named `matcher_basis`. Their actual validators and fixtures are the
contracts. A document-mode import (v1 choices and history, v2 semantic data) is not
fresh certification against the live DB. A v3 segment result is reused only when
its content hashes, request inputs and all six basis values equal the current ones,
where the current basis comes from a live review-v2 request
([contract](../contracts/manuscript-v3/SPEC.md)).

Web 0.2.0 and Windows 0.4.2 reject v3 files; Web 0.3.1 and Windows 0.5.1 reject v4
files; Web 0.4.5 and Windows 0.6.6 reject v5 files. Cross-client v3, v4 and v5
interchange is verified against the Windows client pinned in `contracts/windows-ref.txt`.

## Deployment receipt

Reuse the existing Site source-blob receipt and backend deployment manifest.
For an authorized release, record the combination in one receipt:

- Web repository full SHA, build/hosting version and source-blob mapping.
- API repository full application SHA and actual container image identity.
- Dictionary SHA256 and its upstream provenance.
- API/report schema, matcher basis and manuscript format observed in the pair.
- Exact contract-test pair, acceptance evidence and rollback pair.

Dictionary `source_commit` describes upstream game data, not the API application.
Updating a service image does not prove that the host updater script changed.
A commit or green CI does not prove that the deployed product adopted it.

Repository extraction identifies imported source, not a new hosting release.
No deployment or production mutation is part of this
repository migration. Credentials stay on the hosting platform and VPS.
