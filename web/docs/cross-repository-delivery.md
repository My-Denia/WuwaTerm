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

The [manuscript contract test](../tests/contracts/windows-manuscript.test.mjs)
checks both readers against historical v1–v7 files, rejected inputs and v8
snapshots. Both clients save [v8](../contracts/manuscript-v8/SPEC.md) only.
Independent migrations can assign different document IDs. Once a file has state v3,
each client must preserve the other's IDs and canonical bytes. Runtime cases
also compare segment decisions, progress, feature-dependent reuse, structured
format envelopes, paragraph protection and character profiles.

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
opt-in `matcher_revision` hash and the manuscript format distinct.
The matcher hash is requested with `X-WuwaTerm-Matcher-Basis: 1`; it is not
a report field named `matcher_basis`. Their actual validators and fixtures are the
contracts. A document-mode import (v1 choices and history, v2 semantic data) is not
fresh certification against the live DB. A v3 segment result is reused only when
its content hashes, request inputs and all six basis values equal the current ones,
where the current basis comes from a live review-v2 request
([contract](../contracts/manuscript-v3/SPEC.md)).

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
