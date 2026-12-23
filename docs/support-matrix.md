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
release process. The independent [v0.25.1 release](https://github.com/My-Denia/WuwaTerm-Windows/releases/tag/v0.25.1) is unsigned.
It bundles Core 0.37.0. Remote mode requires Core 0.32.0 or newer.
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
| Tree | [`web/`](../web) in this repository (released through its `web-v*` line from 0.18.0 and through [WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web) for 0.17.x and earlier) — Next.js / vinext on Cloudflare Workers, package `sites-project` 0.21.0 (latest self-host release `web-v0.21.0`) |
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

Each Core tag records the Telegram and Web releases its installer names, in
`contracts/products.json`; `deploy/setup.sh` installs the recorded release of
the checkout it runs from. The tag-by-tag record that used to sit in the
README lives here:

A clone of the Core v0.9.0 tag prints the install steps of Telegram v0.2.10
and a clone of the v0.9.1 tag those of Telegram v0.3.0 (which pins Core
v0.9.0), the release each tag records. The `v0.32.0`–`v0.32.2` tags record Telegram v0.15.0 (pinning Core v0.31.2 with pure HTTP Core mode). The `v0.34.0` tag records Telegram v0.17.0. `main` records Telegram v0.18.0 (Core v0.33.0, HTTP mode). The `v0.32.6` and `v0.33.0` tags record Telegram v0.16.1 (pinning Core v0.32.5 with pure HTTP Core mode, runtime range `>=0.32.2,<1.0`); the `v0.32.3`–`v0.32.5` tags record Telegram v0.16.0 (pinning Core v0.32.2 with pure HTTP Core mode); the `v0.29.0`–`v0.31.2` tags record Telegram v0.14.0 (pinning Core v0.28.0 with pure HTTP Core mode); the `v0.25.0`–`v0.28.0` tags record Telegram v0.13.0 (pinning Core v0.24.0 with pure HTTP Core mode); the `v0.24.0` tag records Telegram v0.12.0; the `v0.23.1` and `v0.23.0` tags record Telegram v0.11.0; the `v0.21.0` and `v0.22.0` tags record Telegram v0.10.0
(pinning Core v0.20.0 with pure HTTP Core mode), the `v0.20.0`, `v0.19.0` and `v0.18.0` tags record Telegram v0.8.0
(pinning Core v0.16.0 with pure HTTP Core mode), the `v0.17.0` tag records
Telegram v0.7.0 (pinning Core v0.16.0 and adding pure HTTP Core mode), the
`v0.16.0` tag records Telegram v0.6.1, and the `v0.15.0`, `v0.14.1` and
`v0.14.0` tags record Telegram v0.6.0 (both Telegram v0.6.1 and v0.6.0 pin Core
v0.13.0); the `v0.13.0` tag records Telegram v0.5.0 (pinning Core v0.12.0); the
historical `v0.10.2`, `v0.10.3`, `v0.11.0` and `v0.12.0` tags record Telegram
v0.4.1 (pinning Core v0.10.1), while the `v0.10.1` tag was
frozen before v0.4.1 shipped and still records v0.4.0 (pinning Core v0.10.0).
A checkout of those earlier tags can either run from `main` or pass the newer
release explicitly:

```bash
WUWATERM_TELEGRAM_VERSION=v0.18.0 ./deploy/setup.sh --with-telegram
```

The v0.10.0 tag predates both and still names v0.3.1, which is what the v0.9.2
tag records as well and pins Core v0.9.1.

The variable always names a published tag, never `latest`.

The Web option also defaults to the release the checkout records: a clone of
the Core v0.9.0 tag installs Web v0.2.0, which rejects manuscript v3 files, and
the v0.9.1, v0.9.2 and v0.10.0 tags record Web v0.3.1. `main` records Web `web-v0.21.0`. The `v0.36.0` and `v0.37.0` tags use Web `web-v0.20.0`. The `v0.34.0` and `v0.35.0` tags use Web `web-v0.19.0`. The `v0.32.5` through `v0.33.0` tags record Web `web-v0.18.6`, the `v0.32.3` and `v0.32.4` tags record Web `web-v0.18.5`, the `v0.32.2` tag records Web `web-v0.18.4`, the `v0.31.1`, `v0.31.2`, `v0.32.0` and `v0.32.1` tags record Web `web-v0.18.3`, the `v0.31.0` tag records Web `web-v0.18.2`, the `v0.29.0`, `v0.29.1` and `v0.30.0` tags record Web v0.17.0, the `v0.28.0` tag records Web v0.15.0, the `v0.25.0`–`v0.27.0` tags record Web v0.13.0, the `v0.24.0` tag records Web v0.11.0, the `v0.23.1` tag and the `v0.23.0` tag record Web v0.11.0, the `v0.21.0` and `v0.22.0` tags record Web v0.10.0, the `v0.20.0` tag records Web v0.9.2, the `v0.19.0` and
`v0.18.0` tags record Web v0.9.1, the `v0.17.0` tag records Web v0.8.0, the v0.16.0 tag records Web v0.6.0, the v0.15.0 tag records Web v0.5.1, the v0.14.1 tag records Web v0.5.0,
the v0.14.0 tag records Web v0.4.5, the v0.13.0 tag records Web v0.4.4, the
v0.10.3, v0.11.0 and v0.12.0 tags record Web v0.4.3, and the v0.10.1 and
v0.10.2 tags record Web v0.4.1, so a checkout of any earlier tag
passes the release it lacks explicitly:

```bash
WUWATERM_WEB_VERSION=web-v0.21.0 ./deploy/setup.sh --with-web --web-origin https://wuwaterm.example
```

The [self-hosting guide](self-hosting.md) explains what each step does and
lists the explicit commands: Docker Compose on Linux (or Python 3.11+ from
source), about 2 GB of disk for the upstream data, and your own Telegram bot
token and OpenAI-compatible endpoint if you want those features. The Web
option installs the published
[WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web/releases) package this
checkout records; 0.18.0 and later are `web-v*` releases in this repository
instead, so the installer routes by version. The recorded defaults are
`web-v0.21.0` on `main`, `web-v0.20.0` in the v0.36.0 and v0.37.0 tags, `web-v0.19.0` in the v0.34.0 and v0.35.0 tags, `web-v0.18.6` in the v0.32.5 through v0.33.0 tags, `web-v0.18.5` in the v0.32.3 and v0.32.4 tags, `web-v0.18.4` in the v0.32.2 tag, `web-v0.18.3` in the v0.31.1, v0.31.2, v0.32.0 and v0.32.1 tags, `web-v0.18.2` in the v0.31.0 tag, v0.17.0 in the v0.29.0, v0.29.1 and v0.30.0 tags, v0.15.0 in the v0.28.0 tag, v0.13.0 in the v0.25.0–v0.27.0 tags, v0.11.0 in the v0.24.0, v0.23.1 and v0.23.0 tags, v0.10.0 in the v0.21.0 and v0.22.0 tags, v0.9.2 in the v0.20.0 tag, v0.9.1 in the v0.19.0 and v0.18.0 tags, v0.8.0 in the v0.17.0 tag, v0.6.0 in the v0.16.0 tag, v0.5.1 in the v0.15.0 tag, v0.5.0 in the
v0.14.1 tag, v0.4.5 in the v0.14.0 tag, v0.4.4 in the v0.13.0 tag, v0.4.3 in the
v0.10.3, v0.11.0 and v0.12.0 tags, v0.4.1 on the v0.10.1 and v0.10.2 tags, v0.3.1 in the v0.10.0, v0.9.1 and
v0.9.2 tags, v0.2.0 on the v0.9.0 tag. It verifies the package against the release checksums,
and needs the HTTPS origin your proxy serves (`--web-origin`).
