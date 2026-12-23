# Support Matrix

What is actually tested, on what, and what "supported" means for a project of
this size. Every row here is a measured fact about this repository rather than
an intention.

## Server

| | |
| --- | --- |
| Declared range | `requires-python >=3.11`, no upper bound (`pyproject.toml`) |
| Tested in CI | Python **3.11, 3.12, 3.13 and 3.14**, on `ubuntu-latest`, through the `pytest (py3.x)` matrix. `main` pushes and release dispatches execute every version; a pull request runs 3.11 and 3.14 to shorten feedback, and the intermediate versions stay supported and are covered by the main push that follows a merge. |
| Entry point the matrix runs | `python scripts/validate.py` — one file, split across the matrix (`--only pytest --suite fast --parallel`) and `uv locked runtime behavior (py3.11)` (`--suite deploy --parallel=worksteal`), so together they make the same claim. It is not the whole pull request: the lock-drift check, the packaging build and audit, the Docker boundary job and the Web and Windows contract jobs run separately ([Validation](validation.md)) |
| Container image | `python:3.11-slim` (`deploy/Dockerfile`). The image pins the low end of the range; the matrix covers the rest. |
| Published images from v0.4.0 onward | `ghcr.io/my-denia/wuwaterm` (runtime) and `ghcr.io/my-denia/wuwaterm-builder` (builder), tagged `vX.Y.Z`, `X.Y` and `sha-<7>`. They save the local image build and nothing else — the generic path still needs a source checkout at the release tag. Verify that the pull succeeds before planning around it; if it is denied, build from source. |
| Supported development platform | **Linux.** The suite is green there. |

### The server test suite on a Windows host is not supported

This is a platform limitation, not a preference, and it is worth naming
precisely so nobody spends an afternoon on it:

- **Directory `fsync`.** `scripts/deployment_manifest.py` makes a manifest
  replacement durable by opening the containing *directory* with `os.open` and
  syncing it. Windows does not allow a directory to be opened that way, so the
  call raises before the test body runs. That accounts for about 29 errors in
  `tests/test_deploy_scripts.py`, all through the same fixture.
- **Invalid handle when tests spawn subprocesses.** Tests that shell out to
  `git` or `python` fail nondeterministically with
  `OSError: [WinError 6] The handle is invalid`, depending on how the parent
  shell's standard handles are arranged. The same tests pass when run another
  way in the same checkout, which is what makes it a host property rather than
  a repository defect.

Neither is guarded by a platform skip today, so a Windows contributor running
`python -m pytest` sees red on a tree that CI reports green. The server suite
runs on Linux in CI; to reproduce one failing test from a Windows machine, a
WSL checkout is enough.

## Desktop client and API compatibility

[WuwaTerm-Windows](https://github.com/My-Denia/WuwaTerm-Windows) owns the desktop source, builds, support and
release process. See the [current Windows package](products.md) for its
bundled Core version and the minimum remote API version.
The app checks for Core updates only. Desktop upgrades use the portable ZIP.
Core CI tests the current `/v1` API and a real nonempty review report against
the pinned Windows consumer, without importing Qt or the client transport.
The `api_version` in `/v1/meta` identifies the protocol; `service_version`
identifies the Core release. The desktop warns about an unsupported API version
on a status refresh rather than refusing the response. The API snapshot is [OpenAPI](api/openapi.json).
Windows and Web product CI own full manuscript file interoperability.

The legacy in-process Python Web UI (`/wuwaterm-web`) has been retired from Core
(roll back to `v0.16.0` if needed); both self-hosted private Web and the
anonymous public beta are now served by the Web workbench in [`web/`](../web),
released through this repository's `web-v*` line from 0.18.0 (and through [WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web) for 0.17.x and earlier).
See [Public Beta Site](sites.md).

## Public beta Site

| | |
| --- | --- |
| Tree | [`web/`](../web) · Next.js / vinext on Cloudflare Workers · [current release](products.md) |
| Tested in CI | Web CI job `web` in this repository on `ubuntu-latest` with Node 24: `npm ci`, the full and production-only npm audits, `npm test`, typecheck, lint, production build, `verify:no-client-secret`, the built-artifact suite (`test:built`), a Playwright Chromium install, and the browser suite against the emitted bundle (`WUWATERM_BROWSER_BUILT=1 npm run test:browser`) |
| Public service status | Best-effort anonymous beta at <https://wuwaterm.denia-official.chatgpt.site>; no account and no SLA, fixed-availability promise or per-visitor fairness guarantee |
| Not in `scripts/validate.py` | by design; the server matrix does not install Node |
| Visitor authentication | **none in application code.** Crawler `noindex` is not an ACL |
| Legacy `/wuwaterm-web` | Retired from Core (available through `v0.16.0`); use the Web workbench in `web/` (0.17.x and earlier released through `WuwaTerm-Web`; 0.18.0 and later through this repository's `web-v*` line) |

## Telegram

The legacy inline Telegram bot and `wuwaterm[telegram]` extra have been retired
from Core (available through `v0.16.0`). Telegram bot support lives in the
standalone [WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram)
product (`python-telegram-bot`, long polling — see
[ADR 0003](adr/0003-long-polling-not-webhook.md)).

## Game data

- Upstream: `https://github.com/Arikatsu/WutheringWaves_Data`
- Pinned commit: `fb2fb23e26d5b6ccbae1c5a871e5262ce4704344`
- Pinned version: `GameVer 4.0.0 / ResVer 4.0.8 / Changelist 9981458`

The pin is enforced, not documented: the refresh checks the remote, the commit
and the upstream version-provenance file and stops rather than building from
anything else. The database itself is built locally and is never distributed.
Details, including the licence boundary, are in
[Data Refresh](data-refresh.md#data-source).

## What "supported" means here

This is a personal hobby project maintained on a best-effort basis. "Supported"
on this page means one thing only: **there is a test, running in CI, that would
go red if it broke.** It does not mean a response time, a maintenance window, or
a commitment to keep anything working for anyone in particular. There is no
service-level guarantee and no guarantee of a reply to an issue or a pull
request.

Issues are welcome anyway, and a good one is much more likely to get an answer
than a vague one. Where to send what — a question, a bug, a security report, a
change — is in [SUPPORT.md](../SUPPORT.md).

## Historical tag compatibility

Check the Core tag's `contracts/products.json` and `deploy/setup.sh` for
its installer defaults. For explicit versions and the Web repository split,
see [installing from a release tag](self-hosting.md#get-the-source-at-a-release-tag).
The [product table](products.md) lists current downloads and rollback points.
