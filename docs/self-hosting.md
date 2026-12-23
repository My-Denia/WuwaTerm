# Self-Hosting

This is the generic path: how a stranger runs this service on their own machine.
It makes no assumption about the operating system beyond Linux with a container
runtime, and it names no host, path or reverse proxy that belongs to anyone in
particular. If you only want the single `wuwaterm-core` program instead of a
server, read [Standalone Core](standalone-core.md) first. The owner's own
production runbook — a specific host, a specific directory, a transactional
updater — is [Deployment](deployment.md), and it is not a prerequisite for
anything below.

## What You Get, And What You Still Have To Do

You get a dictionary-first Wuthering Waves terminology service: exact
Chinese-to-English term lookup and the reverse, plus dictionary-guided sentence
translation in both directions with the official terms supplied to the model,
served by Core's versioned HTTP API (`wuwaterm-api`) and consumable by
optional standalone products ([WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web),
[WuwaTerm-Windows](https://github.com/My-Denia/WuwaTerm-Windows), and
[WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram)). An exact
dictionary hit returns the official string byte-for-byte and never calls a model.

You still have to do these things yourself, because this project cannot do them
for you:

- **Build the terminology database.** It is derived locally from a public
  upstream data repository pinned in `src/wuwaterm/constants.py`. It is never
  distributed — not in a release, not in a container image. A fresh install has
  no database until you build one.
- **Bring your own Telegram bot token**, if you also deploy the standalone
  [WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram) product.
- **Bring your own OpenAI-compatible endpoint**, if you want sentence
  translation. Exact dictionary lookups work without it; see
  [With no model configured](#with-no-model-configured) for exactly what a
  request that would have needed a model does instead.
- **Terminate TLS yourself.** The API binds a loopback address and refuses to
  bind anything else. Publishing it is your reverse proxy's job.
- **Issue your own device credentials.** There is no registration endpoint and
  no sign-up.

**How long this takes.** A first install, from the checkout to the first exact
lookup, is a few minutes, and most of that is the upstream data fetch rather
than anything this project does — roughly 1.2 GB over the network against a
handful of seconds of local work. A clean-room run of this document on a fast
link spent about a minute and a half of machine time on the whole path; the same
run took about eight minutes of wall time because the fetch failed twice and was
re-run. Budget for the link, not for the build.

## Requirements

Either path works; pick one.

| | Container path | Source path |
| --- | --- | --- |
| Host | Linux with Docker and Compose v2 | Linux or macOS with Python 3.11 or newer; on Windows, inside WSL |
| Python | supplied by the image (`python:3.11-slim`) | 3.11+ (`requires-python >=3.11`), **plus a way to create a virtual environment**: either the standard library `venv` module with pip, which on Debian and Ubuntu is the separate `python3-venv` package rather than part of `python3`, or [uv](https://docs.astral.sh/uv/), which needs neither. Both forms are written out below. |
| Disk | about 2 GB for the upstream data checkout, plus images | about 2 GB for the upstream data checkout |
| Git | needed for the source checkout | needed for the checkout and for the data refresh |

Optional, for either path:

- A **Telegram bot token** if you also deploy standalone
  [WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram). Create
  the bot with Telegram's own BotFather; this project has no part in that step.
- An **OpenAI-compatible endpoint** (base URL, API key, model name) if you want
  sentence translation.

Every command in this document is written for a POSIX shell, and the source
path assumes one: the virtual environment's interpreter is at
`.venv/bin/python`, and `chmod` decides who can read your credentials. On
Windows that path is WSL, not the Windows interpreter — which is also where the
server's own test suite is supported. See [Support Matrix](support-matrix.md)
for what is tested where.

## Get The Source At A Release Tag

Both paths need the source, because the Compose files, the entrypoints, the
data-build commands and the verification scripts all live in it.

```bash
git clone --branch vX.Y.Z --depth 1 https://github.com/My-Denia/WuwaTerm.git
cd WuwaTerm
```

The release page also carries `wuwaterm-selfhost-<version>.tar.gz`, packed by
`scripts/package_selfhost.py`: `deploy/setup.sh`, both Compose files,
`deploy/env.example`, `pyproject.toml`, `contracts/products.json`, `LICENSE` and
a `selfhost-manifest.json` recording every file's SHA-256, mode and required
commands. It is the installer's own input set: if you already have it, verify
it against `SHA256SUMS`, extract it and run `./deploy/setup.sh` from the
extracted directory. The build and verification commands later in this page
still expect a source clone at the same tag.

Replace `vX.Y.Z` with a published tag from
[Releases](https://github.com/My-Denia/WuwaTerm/releases). Deploying
from a moving branch is possible and is a worse idea than it looks: the data pin
and the schema version travel with the source, so a tag is what makes a working
install describable later.

A clone of the v0.9.0 tag prints the install steps of Telegram v0.2.10, and a
clone of the v0.9.1 tag those of Telegram v0.3.0, which pins Core v0.9.0,
because each Core release records its Telegram tag in `contracts/products.json`
and `deploy/setup.sh` takes the recorded tag. The `v0.34.0` tag records Telegram `v0.17.0`. `main` records Telegram `v0.18.0`, which pins Core `v0.33.0` (runtime range `>=0.32.2,<1.0`) and uses HTTP Core mode; the `v0.32.6` and `v0.33.0` tags record Telegram `v0.16.1` (Core `v0.32.5`), and the `v0.32.3`–`v0.32.5` tags record Telegram `v0.16.0` (pinning Core `v0.32.2` with HTTP Core mode).
The `v0.32.0`–`v0.32.2` tags record Telegram `v0.15.0` (pinning Core `v0.31.2` with HTTP Core mode).
The `v0.29.0`–`v0.31.2` tags record Telegram `v0.14.0`, which pins Core `v0.28.0`.
The `v0.25.0`–`v0.28.0` tags record Telegram `v0.13.0` (which pins Core `v0.24.0` with pure HTTP Core mode); the `v0.24.0` tag records Telegram `v0.12.0` (which pins Core `v0.23.1` with pure HTTP Core mode); the `v0.23.1` and `v0.23.0` tags record Telegram `v0.11.0` (which pins Core `v0.22.0` with pure HTTP Core mode); the `v0.21.0` and `v0.22.0` tags record Telegram `v0.10.0`
(which pins Core `v0.20.0` with pure HTTP Core mode), the `v0.20.0`, `v0.19.0`
and `v0.18.0` tags record Telegram `v0.8.0` (which pins Core `v0.16.0` with pure
HTTP Core mode),
the `v0.17.0` tag records Telegram `v0.7.0` (which pins Core `v0.16.0` and adds
pure HTTP Core mode), the `v0.16.0` tag records Telegram `v0.6.1`, and the `v0.15.0`,
`v0.14.1` and `v0.14.0` tags record Telegram `v0.6.0` (both Telegram `v0.6.1`
and `v0.6.0` pin Core `v0.13.0`). The `v0.13.0`
tag was frozen before `v0.6.0` was
published, so it records `v0.5.0` (which pins Core `v0.12.0`). The `v0.10.2`,
`v0.10.3`, `v0.11.0`, and `v0.12.0` tags were frozen before `v0.5.0` was
published, so they record `v0.4.1` (which pins Core `v0.10.1`), and the
`v0.10.1` tag records `v0.4.0` (which pins Core `v0.10.0`); a checkout of any of those frozen tags passes the newer release
explicitly:

```bash
WUWATERM_TELEGRAM_VERSION=v0.18.0 ./deploy/setup.sh --with-telegram
```

The v0.10.0 tag was frozen even earlier and still names v0.3.1, the release the
v0.9.2 tag records too, which pins Core v0.9.1.

The variable names a published tag; there is no `latest`.

The Web release also defaults to the one the checkout records: a clone of the
v0.9.0 tag installs Web v0.2.0, which rejects manuscript v3 files, and the
v0.9.1, v0.9.2 and v0.10.0 tags record Web v0.3.1. `main` records Web web-v0.19.0. The `v0.32.5` through `v0.33.0` tags record web-v0.18.6. The `v0.32.3` and `v0.32.4` tags record Web web-v0.18.5. The `v0.32.2` tag records Web web-v0.18.4.
The `v0.31.1`, `v0.31.2`, `v0.32.0` and `v0.32.1` tags record Web web-v0.18.3.
The `v0.31.0` tag records Web web-v0.18.2. The `v0.29.0`, `v0.29.1` and `v0.30.0` tags record Web v0.17.0, the `v0.28.0` tag records Web v0.15.0, the `v0.25.0`–`v0.27.0` tags record Web v0.13.0, the `v0.24.0` tag records Web v0.11.0, the `v0.23.1` tag and the `v0.23.0` tag record Web v0.11.0, the `v0.21.0` and `v0.22.0` tags record Web v0.10.0, the `v0.20.0` tag records Web v0.9.2, the `v0.19.0` and
`v0.18.0` tags record Web v0.9.1, the `v0.17.0` tag records Web v0.8.0,
the v0.16.0 tag records Web v0.6.0, the v0.15.0 tag records Web v0.5.1, the v0.14.1 tag records Web v0.5.0, the
v0.14.0 tag records Web v0.4.5, the v0.13.0 tag records Web v0.4.4, the
v0.10.3, v0.11.0 and v0.12.0 tags record
Web v0.4.3, and the v0.10.1 and
v0.10.2 tags record Web v0.4.1, which reads and writes manuscript v4, so a
checkout of any earlier tag passes the release it lacks explicitly:

```bash
WUWATERM_WEB_VERSION=web-v0.19.0 ./deploy/setup.sh --with-web --web-origin https://wuwaterm.example
```

The Web release line is split by version: up to 0.17.x it is published as
`v*` tags in `My-Denia/WuwaTerm-Web`, and from 0.18.0 it is published as
`web-v*` tags in this repository. `WUWATERM_WEB_VERSION` accepts either
spelling (`v0.18.0` and `web-v0.18.0` select the same release), and `latest`
resolves the newest stable `web-v*` release.

For the source path, create the environment with the API and builder
extras. This supports every source-path command in this guide:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -U pip
.venv/bin/python -m pip install -e ".[api,build]"
```

If the first line fails with `ensurepip is not available`, this host's Python
has no `venv` module — a stock Ubuntu or Debian install does not carry one, and
that message is what it looks like. Either install it
(`sudo apt install python3-venv`, or the version-specific package the message
names), or use uv, which supplies its own interpreter and pip and needs no
system package at all:

```bash
uv venv --seed .venv
.venv/bin/python -m pip install -e ".[api,build]"
```

Either way the environment ends up at `.venv/` and every later command in this
document works unchanged.

The base install (`pip install -e .`) provides the shared core; `api` carries
FastAPI and uvicorn; and `build` carries what the data build needs. For the API
runtime without data-build tooling, install `.[api]`. The legacy inline bot and
`wuwaterm[telegram]` extra were retired from Core after `v0.16.0` (use
standalone [WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram)
for Telegram).

## One Command: `deploy/setup.sh`

The commands below are the explicit path, and every one of them has a
counterpart in one idempotent script. Core (`wuwaterm-api` + `data/terms.db`)
is the single shared base, and you can combine any subset of client surfaces
around it. From the checkout:

```bash
./deploy/setup.sh                                                      # 1. Core API only
./deploy/setup.sh --with-web --web-origin https://wuwaterm.example     # 2. Core + Web
./deploy/setup.sh --with-windows                                       # 3. Core + Windows pairing
./deploy/setup.sh --with-telegram                                      # 4. Core + Telegram (HTTP mode)
./deploy/setup.sh --with-all --web-origin https://wuwaterm.example     # 5. Core + Web + Telegram + Windows
./deploy/setup.sh --status                                             # what is installed, its data version, health
./deploy/setup.sh --check                                              # same, exit non-zero when the API is not ready
```

What it does, in this order:

1. Creates `data/`, `state/` and `state-api/` with `state*` at mode `0700`
   (`state-web/` and `state-web/data/` when `--with-web` is given;
   `state-telegram/` and `state-telegram/state/` when `--with-telegram` is
   given), and copies `deploy/env.example` to `.env` at mode `0600` if `.env`
   is missing.
2. When stdin is a terminal and `--non-interactive` was not passed, an
   interactive wizard fills any empty model settings (`WUWATERM_OPENAI_BASE_URL`,
   `WUWATERM_OPENAI_API_KEY`, `WUWATERM_OPENAI_MODEL`): provider presets
   (DeepSeek recommended), a custom OpenAI-compatible endpoint, or
   dictionary-and-review-only mode. The API key is read with terminal echo
   off and written atomically to the mode-0600 `.env`; it is never printed
   or passed as a command-line argument. With `--non-interactive`, or when
   stdin is not a terminal, empty model settings refuse to continue exactly
   as before. `TELEGRAM_BOT_TOKEN` is required
   only when a Telegram surface is requested
   (`--with-telegram`; re-runs of `--with-telegram` reuse
   an existing `state-telegram/telegram.env`). The legacy `--with-legacy-bot`
   flag and inline `wuwaterm-bot` service have been retired from Core (roll
   back to `v0.16.0` if still needed).
3. Pulls the official GHCR images for the declared version unless
   `--build-local` is given, and builds `data/terms.db` when it is missing:
   `refresh-data` → `build-db --atomic` on a candidate → `verify-db` → promote.
   An existing `data/terms.db` is kept untouched. When `.env` sets
   `WUWATERM_API_KNOWLEDGE_DB_PATH` (under `/app/data/...` or `data/...`), or
   leaves it unset (absent or commented out, which now defaults to
   `data/knowledge.db`), `setup.sh` runs a second idempotent stage: if the target companion file
   already exists, it prepares `wuwaterm-api` once and verifies the companion
   database read-only inside the `wuwaterm-api` image
   (`scripts/verify_knowledge_db.py "/app/$kb_relpath" --terms-db /app/data/terms.db --require-source-commit`),
   checking both `terms_db_revision` and `source_commit`; if that passes, the
   existing file is kept without pulling, building, or running
   `wuwaterm-builder` (and `start_api` reuses the already-prepared API image).
   Any verification failure falls back to `wuwaterm-builder` verification
   before deciding to rebuild. Before downloading upstream data or building a
   new `knowledge.db`, `setup.sh` checks that `data/terms.db`'s
   `source_commit` matches the builder's pinned commit
   (`scripts/verify_knowledge_db.py --check-terms-source /app/data/terms.db`);
   if they differ, it stops without downloading data or modifying any existing
   `knowledge.db` and instructs updating both databases together. When
   building,
   it refreshes `data/wutheringdata` if absent, builds
   `/app/data/knowledge.candidate.db` with `build-kb --atomic`, verifies it with
   `verify-kb`, and atomically moves it into place. Stage 2 refuses to continue
   if SQLite sidecar files (`-wal`, `-shm`, `-journal`) exist beside the target
   path: when the main database exists it prompts to stop writers and checkpoint
   or recover, and when the main database is absent it lists the orphaned SQLite
   files and refuses to delete them automatically. Setting it explicitly
   empty (`WUWATERM_API_KNOWLEDGE_DB_PATH=`) or to `off`, `none` or
   `disabled` (any case) skips this stage completely, even if a leftover
   `data/knowledge.db` exists on disk, so an existing dictionary-only
   choice in an older `.env` is preserved.
4. Starts `wuwaterm-api`, waits for `/readyz`, and issues one
   `translate,meta` device token into `state-api/first-device.token` (mode
   `0600`) when the credential store is empty. No token is printed.
5. `--with-telegram` orchestrates standalone `WuwaTerm-Telegram` in HTTP mode
   against the shared Core API (**requires `>= v0.7.0`**, default `v0.18.0` in
   `contracts/products.json` on `main`, `v0.17.0` on the `v0.34.0` tag, `v0.16.1` on the `v0.32.6` and `v0.33.0` tags, `v0.16.0` on the `v0.32.3`–`v0.32.5` tags, `v0.15.0` on the `v0.32.0`–`v0.32.2` tags, `v0.14.0` on the `v0.29.0`–`v0.31.2` tags, `v0.13.0` on the `v0.25.0`–`v0.28.0` tags, `v0.12.0` on the `v0.24.0` tag, `v0.11.0` on the `v0.23.1` and `v0.23.0` tags, `v0.10.0` on the `v0.21.0` and `v0.22.0` tags, `v0.8.0` on the `v0.20.0`, `v0.19.0` and
   `v0.18.0` tags, and `v0.7.0` on the `v0.17.0` tag; older releases such as
   `v0.6.1` have no HTTP backend and fail closed unless you pass a compatible
   `--telegram-package` or deploy them with `WuwaTerm-Telegram`'s own
   `deploy/docker-compose.yml`). For `>= v0.7.0` or
   `--telegram-package`, it issues a dedicated `telegram` device token
   (`state-telegram/device.token`, mode `0600`), writes
   `state-telegram/telegram.env` (mode `0600`) with
   `WUWATERM_CORE_MODE=http`,
   `WUWATERM_CORE_API_URL=http://127.0.0.1:<api_port>`,
   `WUWATERM_CORE_API_TOKEN` and `TELEGRAM_BOT_TOKEN`, verifies the release
   `image.oci.tar` against `SHA256SUMS` (and `contracts/products.json`, or a
   local archive via `--telegram-package`), refuses to overwrite any existing
   unmanaged `wuwaterm-telegram` or Compose-managed Telegram container, starts
   `wuwaterm-telegram` labeled `org.wuwaterm.managed-by=setup.sh` with
   `--network host`, `data:/app/data:ro`, `state-telegram/state:/app/state:rw`
   and a private tmpfs, and runs
   `python -B -m wuwaterm_telegram.operations health`.
   `WUWATERM_TELEGRAM_VERSION` names another release tag. The default is the
   tag this checkout's `contracts/products.json` records (`v0.18.0` on `main`, `v0.17.0` on the `v0.34.0` tag, `v0.16.1` on the `v0.32.6` and `v0.33.0` tags, `v0.16.0` on the `v0.32.3`–`v0.32.5` tags, `v0.15.0` on the `v0.32.0`–`v0.32.2` tags, `v0.14.0` on the `v0.29.0`–`v0.31.2` tags,
   `v0.13.0` on the `v0.25.0`–`v0.28.0` tags, `v0.12.0` on the `v0.24.0` tag, `v0.11.0` on the `v0.23.1` and `v0.23.0` tags, `v0.10.0` on the `v0.21.0` and `v0.22.0` tags, `v0.8.0` on the `v0.20.0`, `v0.19.0` and `v0.18.0` tags, `v0.7.0` on the `v0.17.0` tag,
   `v0.6.1` on the `v0.16.0` tag,
   `v0.6.0` on the `v0.15.0`, `v0.14.1` and `v0.14.0` tags,
   `v0.5.0` on the `v0.13.0` tag, `v0.4.1` on the `v0.10.2`, `v0.10.3`, `v0.11.0` and `v0.12.0` tags,
   `v0.4.0` on the `v0.10.1` tag,
   `v0.3.1` on the `v0.10.0` and `v0.9.2` tags, `v0.3.0` on the `v0.9.1` tag,
   `v0.2.10` on the `v0.9.0` tag), falling back to
   the constant in the script when that file is absent. A
   tagged Core therefore installs the Telegram release it recorded rather than
   the newest one; naming the tag on the command is how a tagged install moves
   it (see [Get The Source At A Release Tag](#get-the-source-at-a-release-tag)).
6. `--with-web` writes `state-web/web.env` (mode `0600`) with the runtime
   mode, the external HTTPS origin (`--web-origin`), a dedicated
   `translate,meta` device token, a generated `WUWATERM_WEB_EDGE_SECRET`, the
   API base URL, the URL prefix and the admission database path, then starts
   the Web bundle and waits until an edge-marked page and `/api/pool` answer.
   The issued token is kept in `state-web/device.token` (mode `0600`), the
   chosen port in `state-web/web.port`, and the Web workbench's own SQLite
   state under `state-web/data/` — `pool.sqlite3` for the shared quota pool.
7. `--with-windows` issues a dedicated `windows` device token into
   `state-api/windows-device.token` (mode `0600`) and prints the pinned
   `WuwaTerm-Windows` release URL, ZIP download URL, SHA-256 checksum from
   `contracts/products.json`, and HTTPS reverse-proxy pairing instructions.
8. `--with-all` idempotently combines `--with-web`, `--with-telegram`, and
   `--with-windows`: every client receives its own device token and state
   directory (`state-api/`, `state-web/`, `state-telegram/`) while sharing the
   single `wuwaterm-api` container and `data/terms.db`.

Re-running a command is how a surface is added later: existing `.env` values,
the database, the credential store and the credentials in `state-web/web.env`
are reused; its origin/prefix entries are updated when a later run asks for a
different value, and only the missing pieces are created. The Web state a host
has to carry over lives in four places, all of them under `state-web/`:
`web.env` (origin, edge secret, prefix, API address), `device.token` (the Core
device credential the Web process presents), `web.port` (the port the last run
started on; the next run recomputes it from the package), and
`data/pool.sqlite3` (the Web workbench's own admission pool).
[Backup And Restore](#backup-and-restore) copies all four when that flag is
installed.

**The Web option installs the published WuwaTerm-Web package.**
`--with-web` reads `manifest-{root|prefix}.json` and
`SHA256SUMS-{root|prefix}` from the WuwaTerm-Web release it selects: the tag
`contracts/products.json` records, an explicit `WUWATERM_WEB_VERSION` tag, or
`latest` for the newest one. Releases up to 0.17.x are `v*` tags in
[My-Denia/WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web/releases);
0.18.0 and later are `web-v*` tags in this repository, so both spellings of a
version are accepted and routed to the repository that publishes it.
`latest` reads this repository's releases API when it actually downloads
(never for an explicit tag, `--web-package`, or a reused installation),
takes the highest stable `web-vX.Y.Z` release, and fails with a hint to pass
an explicit version or `--web-package` when the API is rate-limited or lists
none. It then checks the manifest digest, downloads the archive that
`archive.name` names,
verifies it against the sums, extracts it, and runs the bundle's
`bundle/start.mjs` with the Node image named by `WUWATERM_WEB_NODE_IMAGE`
(default `node:24-alpine`). The manifest and the bundle's `BUILD-INFO.json`
both record the path prefix the package was built for; a package built for
another prefix is refused instead of started. `--web-package` accepts an
extracted directory (with `manifest-{root|prefix}.json`, or just
`bundle/start.mjs`) or a `.tar.gz`/`.tgz` archive. An archive is unpacked and
verified beside the installed package first, so a bad archive or a bundle
built for another prefix leaves the working `state-web/package` untouched. If
the package directory swap itself fails, the previous package is moved back
automatically. Once the swap succeeds, the previous package is kept only until
the new Web container passes its readiness probe and is then deleted; if the
new container fails to start or become ready, the previous package stays on
disk under `state-web/.package-prev.*/package`, but the old container has
already been stopped or replaced — this is a kept package copy, not an
automatic rollback of the Web service. The recovery steps are in
[Upgrade WuwaTerm-Web](#upgrade-wuwaterm-web).

When `state-web/package` already holds the package for the requested prefix, a
re-run without `WUWATERM_WEB_VERSION` reuses it offline even if the checkout's
recorded default is newer. Naming a release explicitly with
`WUWATERM_WEB_VERSION=vX.Y.Z` (or `latest`) that differs from the installed
package's `BUILD-INFO.json` tag downloads, verifies and swaps that release in
through the same atomic path; a download, checksum or bundle failure exits
before the swap and leaves the installed package intact.

`--web-origin https://wuwaterm.example` is the external HTTPS origin the
reverse proxy serves, without the prefix. The Web process issues a `Secure`
session cookie and accepts unsafe requests only from that origin, so it cannot
derive one itself; the value is reused from `state-web/web.env` on later runs,
and the `WUWATERM_WEB_ORIGIN` environment variable is accepted instead. It is
not read from `.env`, which belongs to the Core services. On a re-run,
`--web-prefix` defaults to the value already stored in `state-web/web.env`, so
changing only `--web-origin` or re-running `--with-web`/`--with-all` keeps a
`/private` install prefixed; passing `--web-prefix /` or `--web-prefix ""`
explicitly returns it to the root path with a matching root package. A
different `--web-origin` or prefix atomically updates
`WUWATERM_WEB_ORIGIN`/`WUWATERM_WEB_BASE_PATH` in the existing
`state-web/web.env` (preserving its file mode and every other line, including
the edge secret, device token and Web auth credentials) after the package is
verified against the new prefix. Switching variants without
`--web-package` no longer needs the matching package to be installed already:
when the installed `state-web/package` records another `base_path`, setup
downloads the target variant's release package (the recorded tag, or
`WUWATERM_WEB_VERSION` when set) through the same manifest, checksum and staging
path and swaps it in only after the variant check passes. A fetch or checksum
failure leaves the installed package and `state-web/web.env` unchanged.
Readiness is a real authenticated request: the probe sends `X-WuwaTerm-Edge`
to `GET /` (or `/<prefix>`), expects the session cookie, then sends
`GET /api/pool`. The edge secret has to be 32–128 letters, digits,
underscores or hyphens, and the same value belongs in the proxy's
`proxy_set_header X-WuwaTerm-Edge "..."` directive.

The legacy in-process owner-private web layer has been retired from Core after
`v0.16.0` and is replaced by standalone [WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web)
via `--with-web`.

The script does not do TLS, reverse-proxy authentication, the Telegram token,
or the model key for you. Those are the inputs described in
[Configure](#configure) and [Publish It Over HTTPS](#publish-it-over-https).
The bot token belongs in the Telegram product's own `.env`, not in this one.

## The Telegram Surface Is Its Own Product

The bot is [WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram),
released from its own repository. Core previously carried a legacy inline bot
(`wuwaterm-bot`) through release `v0.16.0` (and through `v0.8.0` `--with-telegram`
started that one); it has since been retired from Core, and the released
standalone product is the supported bot.

**What the product's own install looks like.** It is a container built from
two verified wheels: its own release wheel and the Core wheel its
`core-lock.json` pins. It mounts `data/` read-only and `state/` read-write,
keeps transient poll health on a private tmpfs, and runs as the Compose service
`wuwaterm-telegram` from its own `deploy/docker-compose.yml`. It needs:

| Input | Where it comes from |
| --- | --- |
| A bot token | BotFather, in the product's `.env` as `TELEGRAM_BOT_TOKEN` |
| `OWNER_USER_ID` | The Telegram user id allowed to use it in a private chat; empty rejects everyone there |
| A schema-2 `data/terms.db` | Built by this checkout (step 3 above) and copied into the product's `data/`; the bot only reads it |
| Model settings | The same `WUWATERM_OPENAI_*` values; sentence translation needs them, exact lookup does not |

It does **not** need the HTTP API in front of it. The bot uses the Core
library from its pinned wheel, so the API and the bot are independent: one
host can run the API for the Windows client and the Web workbench while the
bot runs somewhere else, as long as each has the database.

**What `--with-telegram` does.** It orchestrates standalone
`WuwaTerm-Telegram` (`v0.7.0`+) in pure HTTP Core mode against `wuwaterm-api`
(step 5 above): it issues the bot a dedicated device token, writes
`state-telegram/telegram.env` with the Core URL and token, the bot token and
the bot's optional settings copied from this `.env`, verifies the release
image, and starts and health-checks the container. Model settings stay in
Core's `.env`, where the API process reads them; this installation's API and
Web credentials are not copied. `--status` here reports the standalone
`telegram` container.

**Deploying `WuwaTerm-Telegram` without `--with-telegram`.** The product's own
repository is authoritative at the release tag: follow its README to write the
product's `.env`, fetch the Core wheel its `core-lock.json` pins, download its
release wheel and check it against that release's `SHA256SUMS`, prepare the
Docker context with `scripts/prepare_docker_context.py`, then
`docker compose -f deploy/docker-compose.yml up --build -d`.

**The legacy inline bot has been retired from Core.** `deploy/docker-compose.yml`
no longer defines `wuwaterm` (`wuwaterm-bot`), `deploy/setup.sh --with-legacy-bot`
is rejected, `wuwaterm bot` / `entrypoint.sh bot` exits `64` with migration
guidance, and `deploy/vps-update.sh` manages `wuwaterm-api` only. Roll back to
Core tag `v0.16.0` if you still need the inline bot.

**Migrating an older installation that ran the inline bot.** Stop it first: two
pollers with one token fight over updates.

```bash
docker stop wuwaterm-bot
```

Then install standalone `WuwaTerm-Telegram` from its own repository: clone it
at the release tag, copy this installation's `data/terms.db` into its `data/`,
and follow its README for the `.env` and Compose steps.

The bot's settings and channel reply index are plain JSON at
`state/chat_settings.json` and `state/channel_replies.json` in this checkout.
Copy those two files into the product's `state/` while both processes are
stopped, to keep group permissions and channel replies.

## Configure

```bash
cp deploy/env.example .env
chmod 600 .env
```

`.env` is git-ignored and is excluded from the container build context. Edit it
before the first start. The variables are documented inline in the file; these
are the ones that decide whether each surface works at all.

**Nothing in this project reads that file for you on the source path.** Compose
loads it for `wuwaterm-api` through its own `env_file` directive, but
the command-line entry points read the process environment directly — there is
no dotenv loader anywhere in this codebase. So on the source path, export it
into the shell you start the API from, or `wuwaterm-api` will quietly run on
its defaults:

```bash
set -a
. ./.env
set +a
```

**That line evaluates the file as shell**, which is the catch: a value
containing a space, a dollar sign, a backtick, a semicolon or a quote is not
read as data, and a command substitution in it would run. So either quote every
value in single quotes, or do not load it this way. A process supervisor is the
better answer for a real installation — systemd's `EnvironmentFile=` and the
equivalents elsewhere parse the file as data rather than executing it, which is
also how Compose reads it for the container path. Either way, the variables have
to reach the process; nothing in this project puts them there.

If you also run standalone `WuwaTerm-Telegram` on the same host, keep its
credentials in its own `.env` file rather than sharing one environment file
across processes.

**For the standalone Telegram bot (`WuwaTerm-Telegram`):** these belong in the
*product's* `.env`, in its own checkout or in `state-telegram/telegram.env`
written by `--with-telegram` — not in Core's `.env`.

| variable | why it matters |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Required by standalone `WuwaTerm-Telegram` to start. |
| `OWNER_USER_ID` | Who may use standalone `WuwaTerm-Telegram` in a private chat. Empty means private chat rejects everyone, which is the fail-closed default. |
| `WUWATERM_STATE_DIR` | Where standalone `WuwaTerm-Telegram` stores `chat_settings.json` and `channel_replies.json` inside its own `state/` directory (in Core's historical `v0.16.0` inline bot, an unset variable fell back beside `terms.db`). |

**For the Core HTTP API (`wuwaterm-api`):**

| variable | why it matters |
| --- | --- |
| `WUWATERM_DB_PATH` | The terminology database the service reads. Default `data/terms.db`. |
| `WUWATERM_API_KNOWLEDGE_DB_PATH` | Companion read-only entity knowledge database bound to `terms.db`'s revision (enables `knowledge-retrieval-v1` and `POST /v1/knowledge/query`). Enabled by default: unset resolves to a `knowledge.db` beside `terms.db` (the env templates set the relative `data/knowledge.db`, which under Compose resolves from the `/app` working directory into the read-only `/app/data` mount). Set it to `off` (or leave it explicitly empty) to run dictionary-only mode. Missing or revision-mismatched files degrade safely without blocking API startup. `deploy/setup.sh` verifies an existing file or builds, verifies and promotes it against `data/terms.db`. |
| `WUWATERM_API_PORT` | The loopback port. Default `8788`. Under Compose the bind address itself is fixed in the Compose file and is deliberately not an environment knob. |
| `WUWATERM_API_STATE_DIR` | Where the device credential store (`devices.db`) lives. Default `state-api`, kept separate from any legacy or standalone Telegram `state/` directory. |
| `WUWATERM_API_RATE_LIMIT_PER_MINUTE`, `WUWATERM_API_LLM_CALLS_PER_MINUTE`, `WUWATERM_API_MAX_BODY_BYTES`, `WUWATERM_API_REQUEST_TIMEOUT_SECONDS` | Per-process admission and spending bounds (`WUWATERM_API_REQUEST_TIMEOUT_SECONDS` defaults to `90` s, leaving headroom above Core's `45` s LLM and `75` s semantic timeouts while Web BFF and Windows clients default to `100` s; see [timeout ladder](privacy-and-llm.md#llm-configuration)). They are per process and not shared with standalone `WuwaTerm-Telegram`; if both share one upstream LLM account, the worst case is the sum of the processes. |
| `WUWATERM_API_LLM_MAX_TRANSIENT_RETRIES` | How many times one model call is retried after a bounded transient failure: `502`/`503`/`504`, a `429` that is not a quota decision, or a connection or protocol drop. Range `0`–`3`, unset means `0` in the Core library and `2` in the HTTP API. A `429` that carries a quota signal is not retried; it keeps the budget notice. |
| `WUWATERM_API_TRANSLATION_CACHE_MAX_ENTRIES`, `WUWATERM_API_TRANSLATION_CACHE_TTL_SECONDS` | Bounded in-memory reuse of identical successful translations, held per process and never on disk. Entries default to `256` and range `0`–`2048` (`0` disables the cache); the TTL defaults to `1800` s and ranges `1`–`86400`. The cache also caps itself at `4 MiB` in total and `256 KiB` per entry, and a result that would exceed either cap is not cached at all. Restarting the process empties it. |
| `WUWATERM_API_METRICS_ENABLED` | Turns on the Prometheus exposition at `GET /metrics`, off by default. When on, the endpoint answers only a loopback scraper (`127.0.0.0/8` or `::1`) that carries no proxy forwarding header, and needs no device credential; the route stays out of the published contract document. Accepted values are `1`/`true`/`yes`/`on` and `0`/`false`/`no`/`off`; any other word refuses to serve rather than staying silently off. Metric vocabulary is in [deployment](deployment.md#the-metrics-endpoint). |

**For sentence translation (optional):**
`WUWATERM_OPENAI_BASE_URL`, `WUWATERM_OPENAI_API_KEY`, `WUWATERM_OPENAI_MODEL`,
plus the timeout and concurrency bounds beside them, optional provider profile
settings (`WUWATERM_PROVIDER_PROFILE` / `WUWATERM_PROVIDER_CAPABILITIES_JSON`,
defaulting to the DeepSeek OpenAI-compatible effort mapping), and
`WUWATERM_TRANSLATION_THINKING_ZH_EN`, `WUWATERM_TRANSLATION_THINKING_EN_ZH`,
and `WUWATERM_TRANSLATION_THINKING_AUTO_MAX_EFFORT` (default `disabled` in
both directions since the 2026-12-14 same-thinking evaluation; `omit` sends no
reasoning field, so the provider default applies, and any explicit `disabled`,
`minimal`, `low`, `medium`, `high`, `xhigh`, `max`, or `ultra` names a semantic
effort mode mapped by the active provider profile. `auto` is the opt-in that dynamically picks a
mode from both timeout/shape guards — sending `disabled` when lock, paragraph,
or Chinese-to-English scalar bounds are hit — and semantic complexity signals
such as ambiguous/ordinary-word-overlapping candidates, multi-segment context,
and complex syntax, scaling up to `WUWATERM_TRANSLATION_THINKING_AUTO_MAX_EFFORT`
(default `high`) within the available timeout budget). Known regression
with `disabled` into English: a character-mechanic name that contains a
one-character resonator name may be rendered with the resonator name; set
`WUWATERM_TRANSLATION_THINKING_ZH_EN=omit` to restore the previous behaviour.
See [privacy-and-llm](privacy-and-llm.md#llm-configuration).

All-soft `en->zh` term guidance and the deterministic post-verify repair are
fixed policy (the `G4` decision); their one-step rollback switches were
retired.

**Bilingual examples are off by default pending acceptance on unseen
articles.** Their corpus is also opt-in at build time: `build-kb` omits the
parallel TextMap tables unless it runs with `--with-corpus` (the builder
entrypoint forwards it: `wuwaterm-builder build-kb --atomic --with-corpus`).
To compare, build `knowledge.db` with the corpus, leave knowledge retrieval
enabled, and change only `WUWATERM_TRANSLATION_PARALLEL_EXAMPLES` from `off`
to `on` in the deployment's `.env`. Recreate `wuwaterm-api` after each change.
Compose passes the setting through the service's `env_file`. The API reads it
when constructing the translator; when it is on but the database has no
corpus, the runtime logs one warning and continues without examples. Setting
it back to `off` keeps G4 term guidance and skips example queries. See
[the evaluation procedure](architecture.md#component-map-and-dependency-direction).

An OpenAI-compatible endpoint may reject provider-specific reasoning fields.
An HTTP 400 with `error.code=unsupported_parameter` and `error.param` equal to
`thinking` or `reasoning_effort` produces a safe compatibility warning. For
translation, explicitly set `WUWATERM_TRANSLATION_THINKING_ZH_EN=omit` for
Chinese into English, or `WUWATERM_TRANSLATION_THINKING_EN_ZH=omit` for English
into Chinese, for the affected direction. Alternatively choose a provider
supporting the requested fields. `omit` sends neither field and hands control
to the provider default; it does not disable thinking. WuwaTerm fails that
request after one POST, without retrying or silently removing fields. Providers
supporting the existing `disabled` default keep receiving it. See
[provider compatibility](privacy-and-llm.md#provider-compatibility) for the
diagnostic and API behavior.

**For semantic review (experimental, off by default):**
`WUWATERM_SEMANTIC_REVIEW_ENABLED=1` turns on `POST /v1/semantic-reviews` and
lists `semantic-review-v1` in `GET /v1/capabilities`; it also needs a model.
Off, the endpoint answers `llm_unavailable` without calling a model and clients
hide the feature. Its evaluation did not meet the false-positive gate: on the
official Chinese/English pairs it flagged 31-39 medium/high issues per direction
on differences the frozen list classes as allowed localization rewrites, against
a limit of about 9 ([ADR 0018](adr/0018-semantic-review.md#experimental-and-off-by-default)).
Turn it on only if your users want model-flagged meaning differences and accept
that noise; each review takes about 10-30 s. Translation context
(`translation-context-v1`) is not affected by this switch.

`WUWATERM_SEMANTIC_REVIEW_ATTRIBUTION_HINTS` adds one optional thing to that
prompt: when both sides name the same stat slots with the same numbers and one
number sits on a different stat, the payload names the slots and the values so
the model can check the attribution instead of guessing from two percentages
([ADR 0024](adr/0024-diagnose-then-repair-targeted-review.md)). It is off unless
set to exactly `1`, `true` or `yes`; off, the prompt bytes are identical to a
server without the switch, which a test pins. It is a hint, not a finding:
nothing appears in a response body, and a pair with no candidate is prompted
exactly as before.

`WUWATERM_SEMANTIC_REVIEW_TARGETED_TRIGGERS` enables opt-in deterministic Layer 2
trigger gating (`targeted_triggers_v1`, off by default): clean pairs with zero
triggers return `complete` with no model call, triggered pairs restrict the
prompt and output to the triggered categories and filter verified non-homograph
`term_sense` false positives, and default full mode remains unchanged when off.

**Legacy in-process Python Web UI (retired):** The old `/wuwaterm-web`
in-process Python Web UI (`WUWATERM_API_WEB_*`) has been removed from Core; use
the standalone `My-Denia/WuwaTerm-Web` workbench (`./deploy/setup.sh --with-web`)
instead, or roll back to `v0.16.0`. Existing `.env` files with
`WUWATERM_API_WEB_ENABLED` unset, empty, or falsey (`0`/`false`/`no`/`off`)
continue to start `wuwaterm-api` cleanly; any truthy or unrecognised value
fails closed on `wuwaterm-api serve` with `ApiConfigError`.

## Build The Terminology Database

Three steps, always in this order: fetch the pinned upstream data, build a
candidate database, verify it. The refresh is fail-closed by design — it checks
that the checkout is the pinned commit of the pinned repository and that the
upstream version-provenance file says the version the profile expects, and it
stops rather than building from something else.

**Container path.** Create the bind-mounted directories yourself first, before
any Compose command touches them. Docker creates a missing bind source as root,
and the builder then fills a root-owned `data/` with root-owned artifacts —
after which the promotion step below, run as you, cannot rename a file in it.
Both directories are git-ignored, so a fresh clone has neither:

```bash
mkdir -p data state state-api
chmod 700 state-api
```

Then build:

```bash
docker compose -f deploy/docker-compose.yml run --rm wuwaterm-builder refresh-data
docker compose -f deploy/docker-compose.yml run --rm -e WUWATERM_DB_PATH=/app/data/terms.candidate.db wuwaterm-builder build-db --atomic
docker compose -f deploy/docker-compose.yml run --rm -e WUWATERM_DB_PATH=/app/data/terms.candidate.db wuwaterm-builder verify-db
```

When using the companion entity knowledge base (enabled by default at
`WUWATERM_API_KNOWLEDGE_DB_PATH=data/knowledge.db`), build and verify it
against the same candidate `terms.db` so both `terms_db_revision` and
`source_commit` stay matched (`build-kb` and `verify-kb --terms-db` fail closed
if `terms.db` came from a different upstream data commit):

```bash
docker compose -f deploy/docker-compose.yml run --rm \
  -e WUWATERM_DB_PATH=/app/data/terms.candidate.db \
  -e WUWATERM_KNOWLEDGE_DB_PATH=/app/data/knowledge.candidate.db \
  wuwaterm-builder build-kb --atomic
docker compose -f deploy/docker-compose.yml run --rm \
  -e WUWATERM_DB_PATH=/app/data/terms.candidate.db \
  -e WUWATERM_KNOWLEDGE_DB_PATH=/app/data/knowledge.candidate.db \
  wuwaterm-builder verify-kb
```

An already-built `data/knowledge.db` can also be verified read-only against
`data/terms.db` using the runtime `wuwaterm-api` image without pulling or
building `wuwaterm-builder`:

```bash
docker compose -f deploy/docker-compose.yml run --rm -T --no-deps --entrypoint python \
  wuwaterm-api scripts/verify_knowledge_db.py /app/data/knowledge.db --terms-db /app/data/terms.db
```

**Source path:**

```bash
.venv/bin/python -m wuwaterm.cli refresh-data --dest data/wutheringdata --profile arikatsu
.venv/bin/python -m wuwaterm.cli build-db --data-dir data/wutheringdata --db data/terms.candidate.db --profile arikatsu --atomic
.venv/bin/python scripts/verify_db.py data/terms.candidate.db --profile arikatsu --require-free-text-exclusions --require-free-text-zh-exclusions --require-localized-terms
# Companion knowledge.db (enabled by default) bound to the same terms.candidate.db revision:
.venv/bin/python -m wuwaterm.cli build-kb --data-dir data/wutheringdata --db data/knowledge.candidate.db --terms-db data/terms.candidate.db --profile arikatsu --atomic
.venv/bin/python scripts/verify_knowledge_db.py data/knowledge.candidate.db --terms-db data/terms.candidate.db
```

On either path the refresh fetches roughly a gigabyte over the network and can
fail part-way on a slow or unreliable link. Re-run the same command if it does:
an existing
checkout is resumed rather than discarded, so a retry after a transient failure
is usually much faster than the first attempt.

`verify_db.py` checks integrity, the schema, the recorded source provenance
against the profile, the required categories, representative exact hits, the
free-text lock exclusion lists the build records — the English
`free_text_lock_exclusions` and Chinese `free_text_lock_exclusions_zh` keys
(`--require-free-text-exclusions` and `--require-free-text-zh-exclusions`
make a candidate without them fail; the builder image's `verify-db` always
passes both) — and the schema-3 localized term rows: their foreign keys, the
recorded `localized_terms_revision`, and Japanese/Korean coverage of the term
table (`--require-localized-terms`, also always passed by the builder image's
`verify-db`; `--min-localized-coverage` moves the 0.99 floor). A schema-2
database without the localized side table is accepted only with
`--allow-legacy-schema`. It prints the category counts, the recorded provenance,
the number of excluded surfaces, the localized row counts and nothing else —
there is **no explicit PASS
line**, so the exit status is the verdict: zero means verified. On a first install, once it passes, put the candidate in place:

```bash
mv data/terms.candidate.db data/terms.db
# If you also built the companion knowledge base:
mv data/knowledge.candidate.db data/knowledge.db
```

On an install that is already serving, do not do that by hand while the service
is running — stop it first, or use the transactional updater described in
[Deployment](deployment.md).

## Start The Service

`./deploy/setup.sh` above performs the container steps on this page, including
the data build, readiness wait and first device credential. The rest of this
section is the explicit path, and the reference for what the script runs.

**Container path.** Start the Core API service:

```bash
docker compose -f deploy/docker-compose.yml up -d wuwaterm-api
```

`deploy/docker-compose.yml` defines `wuwaterm-api` (plus `wuwaterm-builder`
under `profiles: ["builder"]`). The legacy inline `wuwaterm` (`wuwaterm-bot`)
service has been retired from Core after `v0.16.0`; use `./deploy/setup.sh --with-telegram`
for standalone `WuwaTerm-Telegram`.

**Source path:** Core runs the HTTP API service directly:

```bash
( set -a; . ./.env; set +a
  unset TELEGRAM_BOT_TOKEN TELEGRAM_TEST_CHAT_ID OWNER_USER_ID WUWATERM_REDACTION_SECRET WUWATERM_API_DEVICE_DB_PATH
  exec .venv/bin/python -m wuwaterm_api.cli serve )
```

Standalone `WuwaTerm-Telegram` and `WuwaTerm-Web` run in their own processes
with their own environment files (Core's legacy inline `wuwaterm bot` command
is retired and exits `64`). A supervisor unit should point `wuwaterm-api` at
its own environment file or unset non-API variables as shown above.

The API binds `127.0.0.1` and port `8788` unless you say otherwise, and it
refuses to bind a non-loopback address. Check it:

```bash
curl -sS http://127.0.0.1:8788/healthz
curl -sS http://127.0.0.1:8788/readyz
```

`/healthz` answers `{"status":"ok"}` as soon as the process is up. `/readyz`
answers `{"status":"ready","components":{...}}` only while the terminology
database and the credential store are both readable — each component is one
literal (`ok` / `unavailable`, and `ok` / `degraded` / `unconfigured` for the
companion knowledge base, which is on by default but reported and never
gates). It
answers `503` with an `internal` error code when a gating dependency is not
readable, and logs which one. Neither endpoint needs a credential; every `/v1`
route does.

## Issue The First Device Credential

`./deploy/setup.sh` issues one token for you and writes it to
`state-api/first-device.token`; this section is the explicit path and the
reference for issuing more.

There is no registration endpoint. The operator issues credentials, and the
secret is read from standard input so it is never printed and never appears in
a process listing.

**You create the secret, and the store has rules for it.** It has to be at
least **32 characters** and printable ASCII with no spaces and no control
characters, because it is presented as an HTTP header value and a credential
that cannot be sent is worse than none; anything shorter is refused as too
little material. Generate it into a file that only you can read, rather than
typing it or pasting it into a shell:

```bash
( umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > /path/to/secret )
```

That gives 43 URL-safe characters. Delete the file once the token is in the
desktop client's credential store: the service keeps only a salted scrypt
verifier and cannot give the secret back to you or to anyone else.

**Container path.** A one-shot container of the API service. On a fresh
install with one runtime image this is enough; on a host that carries several
runtime image tags, pin the reference to the image the service is actually
running, because an unpinned run can start a stale image whose refusal reads
like a broken runbook — the resolution is written out in
[Deployment](deployment.md).

```bash
docker compose -f deploy/docker-compose.yml run --rm -T wuwaterm-api device issue --name "my desktop" < /path/to/secret
```

**Source path:**

```bash
.venv/bin/python -m wuwaterm_api.cli device issue --name "my desktop" < /path/to/secret
```

Both accept `--scopes translate,meta`, which is also the default: `translate`
admits `POST /v1/translations`, `POST /v1/reviews`, `POST /v1/reviews/targets`,
`POST /v1/reviews/repair-preview`, `POST /v1/semantic-reviews`
and `POST /v1/structure-checks`, `meta` admits
`GET /v1/terms`, `GET /v1/terms/localized` and `GET /v1/meta`. The command prints the device id, the name, the scopes and the
creation time — nothing secret. The token you hand to the desktop client is:

```
wtd1.<device id>.<the secret you supplied>
```

Only a salted scrypt verifier is stored, in `state-api/devices.db` — a `0600`
file in a `0700` directory, together with its write-ahead log. The other two
subcommands are `device list` and `device revoke --device-id <id>`; revoking
keeps the row and stamps a revocation time, so a withdrawal stays auditable.
Deleting `state-api/devices.db` revokes every device at once and the next start
recreates an empty store.

Where `state-api/` comes from differs by path, and only one of them asks
anything of you:

- **Container path.** It is the directory you created in
  [Build The Terminology Database](#build-the-terminology-database) — before any
  Compose command ran, so that it belongs to you and not to root. If you skipped
  that step, the directory Docker created is root-owned and mode 0700, and no
  host-side backup or restore below can read it; fix the ownership before going
  on.
- **Source path.** There is no such step and none is needed: the service creates
  `state-api/` itself at first start, mode `0700`, owned by whoever runs it.

## First Lookup, First Translation

Both `/v1` routes take the token as a bearer credential. `request_id` is a fresh
hex identifier on every response and is also returned in the `X-Request-Id`
header; the values below are illustrative.

An exact dictionary lookup — no model involved, at any setting:

```bash
curl -sS "http://127.0.0.1:8788/v1/terms?q=%E4%BB%8A%E6%B1%90" \
  -H "Authorization: Bearer wtd1.<device id>.<secret>"
```

```json
{
  "query": "今汐",
  "matches": [
    {"zh": "今汐", "en": "Jinhsi", "category": "resonator", "score": 100.0, "reason": "exact"},
    {"zh": "今汐", "en": "Jinhsi", "category": "echo", "score": 100.0, "reason": "exact"},
    {"zh": "今汐", "en": "Jinhsi", "category": "speaker", "score": 100.0, "reason": "exact"}
  ],
  "request_id": "3f7c1a9e5b2d4c8a9e0f1b2c3d4e5f60"
}
```

**Several matches for one exact term is normal, not a duplicate.** Matches are
distinct on the triple of Chinese string, English string and category, so one
query can legitimately return several. The response above is one shape of that:
this particular term exists as a resonator, an echo and a speaker, and its
English string happens to be the same in all three. It is not the only shape.
When the upstream data records more than one official English string for a term,
those come back as separate matches **inside one category** — at the 3.7 pin,
`守岸人` returns both `Shorekeeper` and `The Shorekeeper` in `resonator`. A reverse
(English) query can likewise return several Chinese strings — `Suisui` is both
`穗穗` and `穗穗（通讯中）`, both `speaker`. So read `zh`, `en` and `category`
together, and do not treat a second match as a duplicate of the first: on an
ambiguous term it is the other official answer.

When there is no exact candidate, the same endpoint returns the dictionary
service's backend-ranked fuzzy candidates (up to five) with their scores and
reasons. For example, pinyin `jinxi` can return `今汐 -> Jinhsi` with reason
`pinyin`. Clients must preserve the returned order and must not independently
rescore or deduplicate the list.

Official Japanese and Korean surfaces are looked up separately, with the
language stated explicitly:

```bash
curl -sS "http://127.0.0.1:8788/v1/terms/localized?q=%E9%9F%B3%E9%AA%B8&source_lang=ja" \
  -H "Authorization: Bearer wtd1.<device id>.<secret>"
```

```json
{
  "query": "音骸",
  "source_lang": "ja",
  "matches": [
    {"zh": "声骸", "en": "Echo", "ja": "音骸", "ko": "에코", "category": "core_term"}
  ],
  "request_id": "8b1f0c2d3e4a5678b9c0d1e2f3a4b5c6"
}
```

`source_lang` is required and is one of `zh`, `en`, `ja` or `ko`. The script of
the query never decides it: 今汐 is a valid Chinese name and a valid Japanese
one. Matching is exact after the same normalization the database uses, `limit`
(default and ceiling 5) bounds the answer, and every match carries all four
surfaces the term has, with `null` for a language the source does not localize.
Add `match=candidates` to widen the same query: exact matches come first, then
normalized prefix matches, then substring matches (only for a query of at least
two characters), each candidate naming its tier in `match_kind` and the answer
still bounded by `limit`. Without `match`, or with `match=exact`, the response
is the original exact-only body with no extra keys.
The server advertises `localized-terms-v1` (and `localized-terms-candidates-v1`
for the wider mode) in `GET /v1/capabilities` only when the served `terms.db`
(schema 3) actually carries localized surfaces; a schema-2 database keeps
serving `/v1/terms` exactly as before and answers this endpoint with
`503 localized_terms_unavailable`.

A sentence, which reaches the model only after the known terms in it have been
locked:

```bash
curl -sS http://127.0.0.1:8788/v1/translations \
  -H "Authorization: Bearer wtd1.<device id>.<secret>" \
  -H "Content-Type: application/json" \
  -d '{"text": "今汐装备了声骸", "to": "en"}'
```

```json
{
  "kind": "llm",
  "text": "Jinhsi equipped an Echo.",
  "direction": "en",
  "dictionary_miss": false,
  "request_id": "b41d9e07c3a24f15ae6d8c2b0f739e5a"
}
```

`kind` says which stage answered: `noop` (nothing translatable), `exact` (an
official dictionary hit), `fuzzy` (a trusted pinyin hit) or `llm`. `to` may be
`"en"`, `"zh"`, or omitted to auto-detect from the source text.

Every failure uses one envelope:

```json
{"error": {"code": "unauthorized", "message": "..."}, "request_id": "..."}
```

The codes are `unauthorized`, `forbidden`, `rate_limited`, `payload_too_large`,
`invalid_request`, `input_too_long`, `llm_unavailable`, `llm_budget_exhausted`,
`knowledge_unavailable`, `localized_terms_unavailable` and `internal`.

### With no model configured

Leaving `WUWATERM_OPENAI_BASE_URL` and its siblings empty is a supported way to
run this. What changes is narrow:

- An **exact dictionary hit still answers**, on every surface. That path never
  calls a model.
- A request that would have needed the model is **refused rather than
  answered**: `POST /v1/translations` returns HTTP `503` with the error code
  `llm_unavailable` and the message `no translation model is configured`. The
  pipeline could have returned the source text with official terms substituted,
  which is a reasonable fallback in a chat window but over HTTP would look like
  a successful translation, so this surface declines to pretend.

## Publish It Over HTTPS

**The requirement, not the recipe:** the API binds a loopback address and
refuses anything else, so nothing outside the host can reach it until you put a
TLS terminator in front of it. The desktop client verifies certificates and
cannot be told not to; plaintext `http://` is accepted by it only for loopback.
So the terminator must serve a valid certificate for a name you control, and it
must pass the request through to the loopback port unchanged, including the
`Authorization` header.

Any of the usual terminators does this. Below is **one minimal example**, not a
recommendation and not the only shape that works:

```nginx
location /wuwaterm-api/ {
    proxy_pass http://127.0.0.1:8788/;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

Two things to get right whatever you use:

- Decide whether the public prefix is stripped before the request reaches the
  service, and make the client's configured base address agree with that
  decision. A base address that resolves to no route answers `404`, which reads
  like a broken deployment and is not one.
- Do not publish anything the surface does not need. The service declares only
  the paths in `docs/api/openapi.json` at your checkout; a rule that forwards a
  whole host to it publishes more than that.

The owner's own installation uses one particular terminator with a path route,
and the exact block, the validation command and the rollback for it are in
[Deployment](deployment.md). Treat that as one worked example rather than as the
supported configuration.

### Reverse proxy for the Web workbench

`--with-web` serves the workbench on loopback port `3000` by default (the port
in `state-web/web.port`) and expects the reverse proxy to do two jobs:
authenticate every visitor at the proxy boundary, and replace any
client-supplied `X-WuwaTerm-Edge` header with the secret in
`state-web/web.env` (`WUWATERM_WEB_EDGE_SECRET`). The edge header is the gate
between the proxy and the Web process, not visitor authentication; use the
proxy's own authentication (basic auth, SSO or mTLS) for every path under the
prefix, and never expose port `3000` directly to the network. A request that
reaches the Web listener without the matching header answers `403`.

The routes depend on the package variant: the root package serves `/` and a
`--web-prefix /private` package serves `/private`, and the proxy must forward
that prefix unchanged (pages, API routes and static assets alike). The examples
below use a placeholder name and your own certificate; keep the edge secret in a
file readable only by the proxy administrator.

Nginx, root package:

```nginx
server {
    listen 443 ssl;
    server_name wuwaterm.example;
    # ssl_certificate / ssl_certificate_key ...

    location / {
        auth_basic "WuwaTerm Web";
        auth_basic_user_file /etc/nginx/wuwaterm-web-users;
        # Copy the edge secret from state-web/web.env; this also replaces any
        # client-supplied X-WuwaTerm-Edge header.
        proxy_set_header X-WuwaTerm-Edge "REPLACE_WITH_EDGE_SECRET_FROM_STATE_WEB_ENV";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_pass http://127.0.0.1:3000;
    }
}
```

Nginx, `/private` package (use this `location` block instead of `location /`):

```nginx
    location ~ ^/private(?:/|$) {
        auth_basic "WuwaTerm Web";
        auth_basic_user_file /etc/nginx/wuwaterm-web-users;
        proxy_set_header X-WuwaTerm-Edge "REPLACE_WITH_EDGE_SECRET_FROM_STATE_WEB_ENV";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_pass http://127.0.0.1:3000;
    }
```

Caddy, root package (generate the `basic_auth` hash with
`caddy hash-password`):

```caddy
wuwaterm.example {
    basic_auth {
        admin $2a$14$REPLACE_WITH_A_BCRYPT_HASH
    }
    reverse_proxy 127.0.0.1:3000 {
        header_up X-WuwaTerm-Edge "REPLACE_WITH_EDGE_SECRET_FROM_STATE_WEB_ENV"
    }
}
```

Caddy, `/private` package:

```caddy
wuwaterm.example {
    @web path /private /private/*
    handle @web {
        basic_auth {
            admin $2a$14$REPLACE_WITH_A_BCRYPT_HASH
        }
        reverse_proxy 127.0.0.1:3000 {
            header_up X-WuwaTerm-Edge "REPLACE_WITH_EDGE_SECRET_FROM_STATE_WEB_ENV"
        }
    }
    respond 404
}
```

In Caddy `header_up X-WuwaTerm-Edge "..."` replaces the incoming header too;
do not forward the header without authentication. The workbench's own
environment, admission limits, sessions and manuscript storage are documented
in the [Web self-hosting guide](../web/docs/self-hosting.md#reverse-proxy-example).

## Optional: Container Images From GHCR

From v0.4.0 onward there are two published images:
`ghcr.io/my-denia/wuwaterm` (runtime) and `ghcr.io/my-denia/wuwaterm-builder`
(builder). They exist to save the local image build; they do not replace the
source checkout, because the Compose files, the entrypoints, the data build and
the verification scripts are in the source.

Verify that the pull succeeds before you plan around it. If it is denied, build
from source — that is the path the rest of this document already describes, and
nothing here depends on the images.

```bash
docker pull ghcr.io/my-denia/wuwaterm:v0.4.0
docker pull ghcr.io/my-denia/wuwaterm-builder:v0.4.0
```

To use them, point `wuwaterm-api` at the pulled image instead of the
locally built one. The Compose file already reads the runtime reference from an
environment variable:

```bash
WUWATERM_RUNTIME_IMAGE=ghcr.io/my-denia/wuwaterm:v0.4.0 \
  docker compose -f deploy/docker-compose.yml up -d --no-build wuwaterm-api
```

Name `wuwaterm-api` explicitly so Compose upgrades the Core API service using
the pulled image.

**That variable has to survive the command.** Set only on that one line, it is
gone from the next one — and every later Compose command, including a restart
you run months from now, falls back to the local tag and quietly starts a
different image from the one you meant to deploy. Put it in `.env` instead, so
Compose reads it every time, and update it deliberately at each upgrade:

```bash
WUWATERM_RUNTIME_IMAGE=ghcr.io/my-denia/wuwaterm:v0.4.0
```

If you would rather not keep it there, then carry the prefix on *every* Compose
command that starts, recreates or runs a container — not only the first one.

**The builder image has its own variable.** It is
`WUWATERM_BUILDER_IMAGE`, and it defaults to the locally built
`wuwaterm-builder:local`, so nothing changes for an installation that builds
its own images. Put it in `.env` next to the other one when you want the
pulled builder instead:

```bash
WUWATERM_BUILDER_IMAGE=ghcr.io/my-denia/wuwaterm-builder:v0.4.0
```

**Or set both at once with the shipped overlay.**
`deploy/docker-compose.ghcr.yml` sets nothing but the two `image:` fields
(`wuwaterm-api` and `wuwaterm-builder`), from one variable:

```bash
WUWATERM_IMAGE_TAG=v0.4.0 docker compose \
  -f deploy/docker-compose.yml -f deploy/docker-compose.ghcr.yml \
  up -d --no-build wuwaterm-api
```

Pass the base file first; the overlay's values win. It does not remove the
base file's `build:` sections — an overlay cannot — so what keeps Compose from
building is not asking it to: `--no-build` on `up`, or simply never running
`build`. It does not repeat `profiles:` either, so the builder service stays
behind the `builder` profile and still has to be named or profiled to run:

```bash
WUWATERM_IMAGE_TAG=v0.4.0 docker compose \
  -f deploy/docker-compose.yml -f deploy/docker-compose.ghcr.yml \
  run --rm wuwaterm-builder refresh-data
```

The overlay refuses to expand an unset `WUWATERM_IMAGE_TAG` rather than
defaulting to something, because a default here would be a silently wrong
image; and the same warning as above applies to it, so put the tag in `.env`
if you do not want to carry it on every command.

## Upgrade

**Upgrading a companion database built before version 6.** A version 5
database still opens and serves the existing entity evidence read-only, but it
lacks the version 6 structured tables (dossiers, senses, phrases and surface
priors) and the native `official_zh_hant` aliases. Older artifacts keep their
own limits: a version 4 database can still supply examples without dialogue
ranking, and the runtime can still read entities from a version 3
`knowledge.db` that matches the active `terms.db` revision. Translation
continues without bilingual examples if the corpus is absent or the companion
database is disabled or unavailable. Deployment checks now require the current
`kb_builder_version` (`6`) and `kb_feature_fingerprint`, even when the schema
and terms revision match. Reusing an old database with `--runtime-only` fails
with `knowledge_database_builder_drift`; run a full update to rebuild it.

On a managed VPS, run the full update (`sh deploy/vps-update.sh` from the
current release) to rebuild and verify both databases together. For a manual
upgrade, follow the candidate build and promotion steps below. `build-kb`
indexes aligned Chinese and English TextMap lines and local ShowTalk links
from `BinData/flowState/flowstate.json` in `knowledge.db` only when it runs
with `--with-corpus`; the default build leaves them out. Keep raw game text
and generated databases out of public distributions. [Model translation](privacy-and-llm.md#dictionary-first-boundary)
may send selected examples to the configured provider only when enabled.

Move the source first, on either path:

```bash
git fetch --tags
git checkout vX.Y.Z
```

Then bring the runtime up to that source. **Container path** — name the builder
too. It sits behind a Compose profile, so a bare build skips it, and the data
commands below would then refresh and verify the new release's data with the
previous release's builder code, which is exactly what a release that moves the
pin or the schema version breaks:

```bash
docker compose -f deploy/docker-compose.yml build wuwaterm-api
docker compose -f deploy/docker-compose.yml --profile builder build wuwaterm-builder
```

**Source path** — the dependencies move with a release too, so reinstall them
into the virtual environment rather than only restarting:

```bash
.venv/bin/python -m pip install -e ".[api,build]"
```

Then rebuild and re-verify the data before restarting, because a release can
move the data pin or the schema version:

```bash
docker compose -f deploy/docker-compose.yml run --rm wuwaterm-builder refresh-data
docker compose -f deploy/docker-compose.yml run --rm -e WUWATERM_DB_PATH=/app/data/terms.candidate.db wuwaterm-builder build-db --atomic
docker compose -f deploy/docker-compose.yml run --rm -e WUWATERM_DB_PATH=/app/data/terms.candidate.db wuwaterm-builder verify-db
# If WUWATERM_API_KNOWLEDGE_DB_PATH is enabled, rebuild and verify the companion DB against the same candidate:
docker compose -f deploy/docker-compose.yml run --rm \
  -e WUWATERM_DB_PATH=/app/data/terms.candidate.db \
  -e WUWATERM_KNOWLEDGE_DB_PATH=/app/data/knowledge.candidate.db \
  wuwaterm-builder build-kb --atomic
docker compose -f deploy/docker-compose.yml run --rm \
  -e WUWATERM_DB_PATH=/app/data/terms.candidate.db \
  -e WUWATERM_KNOWLEDGE_DB_PATH=/app/data/knowledge.candidate.db \
  wuwaterm-builder verify-kb
```

On the source path the same steps are the source-path build commands from
[Build The Terminology Database](#build-the-terminology-database).

Stop the service, promote the verified candidate over `data/terms.db` (and
`data/knowledge.candidate.db` over `data/knowledge.db` in the same stop window
when using the companion knowledge base so their `terms_db_revision` stays
matched), start
again — on the source path that means starting the API process again, in
its terminal or under its supervisor — and re-check `/readyz`. Take
the backup below first: promotion is the one step in this document that
overwrites something.

An installation old enough to predate the separate `state/` and `state-api/`
directories (from historical `v0.16.0` and earlier inline-bot deployments)
needs a one-time state migration; see the historical state-migration section of
[Deployment](deployment.md).

### Upgrade WuwaTerm-Web

`./deploy/setup.sh --with-web` also upgrades the installed Web workbench. Check
out the new Core tag as above, then re-run the command with the origin and
prefix the installation already uses:

```bash
WUWATERM_WEB_VERSION=vX.Y.Z ./deploy/setup.sh --with-web \
  --web-origin https://wuwaterm.example --web-prefix /private
```

`WUWATERM_WEB_VERSION` is optional: without it, a matching installed
`state-web/package` is reused offline; with a release tag (or `latest`) that
differs from the installed package's `BUILD-INFO.json` tag, setup downloads and
verifies that release, unpacks it beside the installed package, checks the
bundle, manifest and prefix there, and only then swaps it in. The bundle tag is
always `vX.Y.Z` even when the release tag is `web-vX.Y.Z`, so the comparison is
numeric: `v0.18.0` and `web-v0.18.0` are the same release. Releases up to
0.17.x stay in `My-Denia/WuwaTerm-Web`; 0.18.0 and later come from this
repository. Changing the
prefix variant without `--web-package` downloads the matching variant package
automatically. `state-web/web.env` keeps its edge secret, device token, any Web
auth settings and other lines; only `WUWATERM_WEB_ORIGIN` and
`WUWATERM_WEB_BASE_PATH` are updated when they change.

The previous package is moved to `state-web/.package-prev.XXXXXX/package`
during the swap and deleted only after the Web container passes its readiness
probe. A failed download, checksum or bundle check exits before the swap, so
the installed package and `web.env` stay as they were. If the swap succeeds but
the new container does not become ready, setup exits non-zero, prints the kept
backup path, leaves the new package at `state-web/package` and may already
have updated `state-web/web.env`. Restore the previous package and
configuration explicitly, using the exact path printed after
`the previous Web package is kept at` rather than the newest directory (a
move keeps the original package directory's timestamp, so an older copy can
look newer):

```bash
# List the kept backups with the release and path prefix each one records.
for p in state-web/.package-prev.*/package; do
    [ -d "$p" ] || continue
    printf '%s: ' "$p"
    grep -hE '"(tag|version|base_path)"' "$p"/bundle/BUILD-INFO.json "$p"/BUILD-INFO.json 2>/dev/null | tr '\n' ' '
    echo
done

# Fill in the exact path printed after "the previous Web package is kept at"
# (or the one identified above). Single quotes keep a path with spaces intact.
backup='state-web/.package-prev.XXXXXX/package'
# The path prefix the restored package was built for: empty for root, /private
# for the prefixed build.
expected_base_path=''

(
    set -euo pipefail
    # Do not let a WUWATERM_WEB_VERSION exported by the failed upgrade force a
    # fresh download over the restored package.
    unset WUWATERM_WEB_VERSION
    if [ ! -d "$backup" ] || [ -z "$(ls -A "$backup")" ]; then
        echo "backup path is missing or empty: $backup" >&2
        exit 1
    fi
    if [ ! -f "$backup/bundle/start.mjs" ] && [ ! -f "$backup/start.mjs" ]; then
        echo "backup is not a Web package (no start.mjs): $backup" >&2
        exit 1
    fi
    info=$backup/bundle/BUILD-INFO.json
    [ -f "$info" ] || info=$backup/BUILD-INFO.json
    if [ ! -f "$info" ]; then
        echo "backup has no BUILD-INFO.json; cannot verify its path prefix: $backup" >&2
        exit 1
    fi
    if ! recorded=$(python3 -c 'import json,sys; b=json.load(open(sys.argv[1])).get("base_path"); assert isinstance(b,str); print(b)' "$info"); then
        echo "cannot read base_path from $info" >&2
        exit 1
    fi
    if [ "$recorded" != "$expected_base_path" ]; then
        echo "backup was built for base path '${recorded}', expected '${expected_base_path}'" >&2
        exit 1
    fi
    docker rm -f wuwaterm-web >/dev/null 2>&1 || true
    remaining=$(docker ps -aq --filter name=^/wuwaterm-web$)
    if [ -n "$remaining" ]; then
        echo "the wuwaterm-web container still exists; not moving packages" >&2
        exit 1
    fi
    failed="state-web/package.failed.$(date +%s)"
    mv state-web/package "$failed"
    if ! mv "$backup" state-web/package; then
        echo "could not move $backup into place; the previous package is kept at $failed" >&2
        exit 1
    fi
    # Pass the origin and prefix the previous package was built for. Without
    # WUWATERM_WEB_VERSION setup.sh reuses the restored package offline and
    # rewrites state-web/web.env back to these values; use --web-prefix / (or "")
    # for a root build and /private for a prefixed one.
    ./deploy/setup.sh --with-web \
      --web-origin https://wuwaterm.example --web-prefix "${expected_base_path:-/}"
)
```

Then confirm `./deploy/setup.sh --status` reports web health ready, and remove
the `state-web/package.failed.*` directory and the now-empty
`state-web/.package-prev.*` directory once the restored workbench is healthy. If no
`.package-prev.*` directory exists, the swap did not happen and the previous
`state-web/package` is still in place: fix the error and retry the upgrade
instead of swapping by hand.

## Backup And Restore

Six things are worth backing up, and one is not.

| what | how |
| --- | --- |
| `.env` | Copy it. It holds every credential the service is given. |
| `state/` | Historical inline-bot (`v0.16.0`) state only. Core API itself does not read or write `state/`; standalone `WuwaTerm-Telegram` installed by `--with-telegram` keeps its JSON state in `state-telegram/state/` below. |
| `state-telegram/` | The standalone `WuwaTerm-Telegram` install created by `--with-telegram`. `telegram.env` holds the Core mode/URL/token, `TELEGRAM_BOT_TOKEN` and optional bot settings; `device.token` is its Core API device credential; `state/` holds `chat_settings.json` and `channel_replies.json`. Plain files; copy them while the bot is stopped (with `sudo` if the container created them as root). |
| `state-api/` | The device credential store. **A SQLite database in write-ahead-log mode.** Stop the API first, or take an online backup through SQLite's own backup API. Copying the file while the process holds it open can silently lose the most recent commits. |
| `state-web/` | The self-hosted Web workbench, installed by `--with-web`. `web.env` holds the runtime mode, the external origin, the URL prefix and the `X-WuwaTerm-Edge` secret; `device.token` is the Core API device credential the Web process presents; `web.port` is the port it was started on. Two `0600` files in a `0700` directory, so the copy needs the privileges they were written with. Carry them over or the new host loses its edge gate and has to recreate the Web device. |
| `state-web/data/pool.sqlite3` | The Web workbench's shared quota pool — the only database under `state-web/`, also in write-ahead-log mode and written by the Web process. Same choice as the credential store: stop the Web container, or take an online backup. |
| `data/terms.db` | **Not worth backing up.** It is regenerable from the pinned upstream source with the build commands above, and rebuilding it is the only way to be sure of what is in it. |

An online backup of the credential store, without stopping anything, using
SQLite's own backup call — here through the `sqlite3` command-line shell, which
is not a dependency of this project and may need installing:

A backup of the credential store is as sensitive as the store: it carries the
same verifiers, and a copy left world-readable in a working directory undoes
the 0600 the service was careful about. Create the destination closed, and
close the file itself:

```bash
mkdir -p backup
chmod 700 backup
rm -f backup/devices.db.new
( umask 077 && sqlite3 -readonly state-api/devices.db ".backup 'backup/devices.db.new'" ) \
  && chmod 600 backup/devices.db.new \
  && mv backup/devices.db.new backup/devices.db
```

**Without the `sqlite3` shell**, the same backup call is in the Python standard
library — `sqlite3.Connection.backup` — so no package has to be installed for
it. **This is the source-path form**, and it uses the environment you built in
[Get The Source At A Release Tag](#get-the-source-at-a-release-tag) rather than
a system interpreter, because that environment is the one this document
guarantees: the uv route supplies its own interpreter and a host may have no
`python3` at all.

```bash
mkdir -p backup
chmod 700 backup
rm -f backup/devices.db.new
( umask 077 && .venv/bin/python -c "import sqlite3; src=sqlite3.connect('file:state-api/devices.db?mode=ro', uri=True); dst=sqlite3.connect('backup/devices.db.new'); src.backup(dst); dst.close(); src.close()" ) \
  && chmod 600 backup/devices.db.new \
  && mv backup/devices.db.new backup/devices.db
```

**The container path offers no interpreter of its own for this.** Its
requirements promise Docker and Compose and nothing else; the Python that runs
this service lives inside the image, and the runtime entrypoint accepts only
`api` and `device` — it refuses `bot` and arbitrary commands by design. A
one-shot container can still reach that interpreter if you override the
entrypoint and mount a destination yourself (`docker compose run --rm
--entrypoint python -v "$PWD/backup:/backup" wuwaterm-api -c ...` with the
standard-library backup call above), but that is a recipe you own, not one the
Compose file provides. The path that needs no improvising: stop the API
(`docker compose -f deploy/docker-compose.yml down`) and copy `state-api/`,
which is exactly what the table above allows. A stopped database has nothing
in flight to lose, and that is the whole reason the online form exists in the
first place.

**Both forms open the source read-only, and that is not decoration.** SQLite
CREATES a database file it is given and does not find. Aim either command at a
store that does not exist yet — before the first credential is issued — or at
the wrong state directory, and without that flag it would succeed, leaving a
valid-looking backup of an empty database and a loss you would meet during a
restore. Opened read-only, a missing source is an error at once.

**Both blocks write to a new name and rename only on success, chained with
`&&`.** That is not tidiness either. A backup that fails must leave the
PREVIOUS backup untouched and must exit non-zero, so that whatever runs this —
you, or a scheduler — cannot mistake a stale file for a fresh one. An earlier
revision of this page reported the failure with a message instead, which turned
a failed backup into an exit status of zero; a message a human might read is
not a status a machine can act on.

The Python form was **measured** both ways here, including against a live
database with an uncheckpointed write-ahead log, where the read-only open still
returns the newest commit. The `-readonly` flag on the shell form is the same
protection expressed in that program's own option; this document's clean room
did not have the `sqlite3` shell installed, so treat that half as reasoned
rather than measured, and check the exit status the first time you run it.

Both forms take the same online backup and need the same privileges. Use
whichever is available; do not substitute a plain file copy for either.

The `umask` makes the new file 0600 as it is created; the explicit `chmod`
after it is there because a shell that inherits a different umask, or a
`sqlite3` build that copies the source file's mode, would otherwise decide
that for you. The same applies to whatever you copy `state/` and `.env` into.

**On the container path that command needs the file's own privileges.** The
runtime image selects no unprivileged user, so the API process creates
`devices.db` as root and then restricts it to mode 0600 — pre-creating the
directory keeps the DIRECTORY yours, but not the database inside it. Run the
backup with the same privileges the container has — `sudo` on the host — or
give the store a matching non-root owner. Reaching for a one-shot container of
the API service instead does not work: its entrypoint accepts `api` and
`device` and refuses `bot` and anything else, on purpose. The source path, where the API
runs as you, needs none of that.

Verify a restored credential store by a business count — `device list` should
show the devices you expect — rather than by an integrity check alone: an
integrity check passes on a database that is intact but stale.

**With `--with-web` installed, the Web pool takes the same online backup.**
The source-path form, run from the checkout, writes `backup/pool.sqlite3`:

```bash
mkdir -p backup
chmod 700 backup
rm -f backup/pool.sqlite3.new
( umask 077 && .venv/bin/python -c "import sqlite3; src=sqlite3.connect('file:state-web/data/pool.sqlite3?mode=ro', uri=True); dst=sqlite3.connect('backup/pool.sqlite3.new'); src.backup(dst); dst.close(); src.close()" ) \
  && chmod 600 backup/pool.sqlite3.new \
  && mv backup/pool.sqlite3.new backup/pool.sqlite3
```

With the `sqlite3` shell instead, the same call is
`( umask 077 && sqlite3 -readonly state-web/data/pool.sqlite3 ".backup 'backup/pool.sqlite3.new'" )`
followed by the same `chmod` and `mv`. On the container path the Web process
runs as root too, so run either form with the privileges that created the
file, exactly as for `state-api/` above. Skip this block only when `--with-web`
was never installed; an empty or missing pool is then the expected state, not a
lost backup.

**Assemble one archive.** The staging directory mirrors the checkout, so the
paths below are the paths a restore needs — no untangling of a flat archive:

```bash
archive=backup/wuwaterm-state-$(date +%Y%m%d).tar.gz
(
    set -euo pipefail
    stage=
    tmp_archive=
    trap '[ -z "$stage" ] || rm -rf "$stage"; [ -z "$tmp_archive" ] || rm -f "$tmp_archive"' EXIT
    stage=$(mktemp -d backup/stage.XXXXXX)
    tmp_archive=$(mktemp backup/.wuwaterm-state.XXXXXX)
    chmod 700 "$stage"
    mkdir -p "$stage/state-api"
    chmod 700 "$stage/state-api"
    cp -p .env "$stage/.env"
    if [ -e state ]; then cp -a state "$stage/state"; fi
    [ -f backup/devices.db ]
    cp -p backup/devices.db "$stage/state-api/devices.db"
    # state-web/ existing means Web was installed: require its whole state set.
    if [ -d state-web ]; then
        mkdir -p "$stage/state-web/data"
        chmod 700 "$stage/state-web" "$stage/state-web/data"
        [ -f state-web/web.env ]
        [ -f state-web/device.token ]
        [ -f state-web/web.port ]
        [ -f backup/pool.sqlite3 ]
        cp -p state-web/web.env state-web/device.token state-web/web.port "$stage/state-web/"
        cp -p backup/pool.sqlite3 "$stage/state-web/data/pool.sqlite3"
    fi
    if [ -d state-telegram ]; then
        mkdir -p "$stage/state-telegram/state"
        chmod 700 "$stage/state-telegram" "$stage/state-telegram/state"
        [ -f state-telegram/telegram.env ]
        cp -p state-telegram/telegram.env "$stage/state-telegram/"
        [ -f state-telegram/device.token ]
        cp -p state-telegram/device.token "$stage/state-telegram/"
        if [ -d state-telegram/state ]; then
            cp -a state-telegram/state/. "$stage/state-telegram/state/"
        fi
    fi
    ( umask 077 && tar -czf "$tmp_archive" -C "$stage" . )
    tar -tzf "$tmp_archive" >/dev/null
    if [ -e "$archive" ]; then
        echo "refusing to replace existing $archive; move it aside first" >&2
        exit 1
    fi
    mv -n "$tmp_archive" "$archive"
    [ ! -e "$tmp_archive" ]
    echo "wrote $archive"
)
status=$?
if [ "$status" -ne 0 ]; then
    echo "backup failed; existing archives were left untouched" >&2
    false
fi
```

The archive is written to a unique temporary file and published as
`backup/wuwaterm-state-<date>.tar.gz` only after every component copy and the
tar integrity check succeed. It refuses to replace an archive that already
exists for the day, and a failed run exits non-zero without touching existing
archives.

The archive holds `.env`, `state/`, `state-api/devices.db`, and, when they are
installed, `state-web/web.env`, `state-web/device.token`, `state-web/web.port`,
`state-web/data/pool.sqlite3` (both databases as the consistent online backups
taken above, not as live copies), and `state-telegram/telegram.env`,
`state-telegram/device.token` and `state-telegram/state/`.

To restore, including on a different machine or VPS, stop the services and put
the state back where it was:

1. Extract the archive at the top of the new checkout, so `./.env`,
   `./state`, `./state-api`, `./state-web` and `./state-telegram` land in the
   paths the services read. Keep `.env` at `600`.
2. Restore the directory and file modes: `chmod 700 state-api` (and `state`
   when it exists). When the Web state was backed up, also
   `chmod 700 state-web state-web/data` and
   `chmod 600 state-web/web.env state-web/device.token`. When the Telegram
   state was backed up, also `chmod 700 state-telegram state-telegram/state`
   and `chmod 600 state-telegram/telegram.env state-telegram/device.token`.
3. The databases are already in place from step 1: the archive stores each
   online backup under the path its service reads, so `state-api/devices.db`
   and, when the Web state was backed up, `state-web/data/pool.sqlite3` need no
   renaming. If you copied `backup/pool.sqlite3` by hand instead, move it to
   `state-web/data/pool.sqlite3` and `chmod 600` it.
4. Rebuild `data/terms.db` from the pinned source if it is missing.
5. Start again. On the Web host, re-run `./deploy/setup.sh --with-web` with the
   same `--web-origin` and `--web-prefix`: it finds `state-web/web.env` and
   keeps the edge secret and the device token, so the existing reverse-proxy
   configuration and the device credential stay valid. A new edge secret or a
   reissued device token means changing both ends. The port is not a kept
   value: it comes from the installed package's manifest (`port`, default
   `3000`), and the installer rewrites `state-web/web.port` with the port it
   started on. Point the reverse proxy at the port `./deploy/setup.sh --status`
   reports, and re-check it when the Web package changes. On a host restored
   with `state-telegram/`, re-run `./deploy/setup.sh --with-telegram`: it finds
   `state-telegram/telegram.env` and `state-telegram/device.token`, keeps the bot
   token and Core device credential, and starts the container again; pass
   `--telegram-package <path>` when the release image cannot be downloaded
   online.

On a Core API-only install there is nothing in `state/` to restore: that
directory belonged to the retired inline bot (or lives in standalone
`WuwaTerm-Telegram`'s own checkout), and Core API never writes to it. On
the source path it will usually not exist at all; on the container path it
may exist and be **empty**. Either way, restore `.env` and `state-api/` and
skip it — an absent or empty `state/` on a Core API install is the expected
state, not a missing backup.

## Rollback

Stop what is running — `docker compose -f deploy/docker-compose.yml down` on
the container path, or stop the API process on the source path — then take
the source back and rebuild the runtime for the path you are on:

```bash
git checkout vPREVIOUS
docker compose -f deploy/docker-compose.yml build wuwaterm-api
docker compose -f deploy/docker-compose.yml --profile builder build wuwaterm-builder
```

```bash
.venv/bin/python -m pip install -e ".[api,build]"
```

*(If rolling back specifically to `v0.16.0` or earlier to restore the retired
inline `wuwaterm` bot, include `wuwaterm` in the Compose build and the
historical `telegram` extra in the source install.)*

The first block is the container path, the second the source path. The builder
is named here for the same reason as in the upgrade above: it is behind a
profile, a bare build skips it, and the database you are about to rebuild at
the previous tag's pin has to be built by that tag's builder code.

`deploy/setup.sh` uses the published GHCR images by default instead of building
locally. To roll back on that channel, pass the previous tag through the GHCR
overlay for every Compose command (or set `WUWATERM_IMAGE_TAG=vPREVIOUS` in
`.env` as described in [Optional: Container Images From GHCR](#optional-container-images-from-ghcr)):

```bash
WUWATERM_IMAGE_TAG=vPREVIOUS docker compose \
  -f deploy/docker-compose.yml -f deploy/docker-compose.ghcr.yml \
  up -d --no-build wuwaterm-api
```

The equivalent one-command form after checking out `vPREVIOUS` is
`./deploy/setup.sh --image-tag vPREVIOUS`, which pulls that release's images and
restarts the API. The builder commands in that channel also need the overlay,
for example:

```bash
WUWATERM_IMAGE_TAG=vPREVIOUS docker compose \
  -f deploy/docker-compose.yml -f deploy/docker-compose.ghcr.yml \
  --profile builder run --rm wuwaterm-builder refresh-data
```

Restore `state-api/` (plus `state/` if restoring legacy/standalone Telegram,
`state-telegram/` when `--with-telegram` is installed, and `state-web/` when the
Web workbench is installed) from the backup taken before the upgrade, rebuild
and verify the database at that tag's pin, then start and re-check `/readyz`.
When rolling back the Web package, a kept
`state-web/.package-prev.XXXXXX/package` can be restored with the steps in
[Upgrade WuwaTerm-Web](#upgrade-wuwaterm-web). Rolling the source back without
rolling the database back is the mistake to avoid: the schema version travels
with the source.

## Troubleshooting

| symptom | likely cause | what to do |
| --- | --- | --- |
| Standalone `WuwaTerm-Telegram` starts and answers nothing | `TELEGRAM_BOT_TOKEN` empty, wrong, or revoked in the Telegram product's `.env` | Check the standalone Telegram container log for the startup failure. Core's legacy `wuwaterm bot` command is retired and exits `64`. |
| Standalone `WuwaTerm-Telegram` answers in a private chat to nobody | `OWNER_USER_ID` unset in the Telegram product's `.env` | Empty means private chat rejects everyone, on purpose. Set it in standalone `WuwaTerm-Telegram`, or use the bot in a group. |
| `/readyz` returns `503` | The terminology database or the credential store is missing, unreadable, or (for the database) built for a different dictionary revision | The 503 response body carries only the generic `internal` error envelope; the API log line `readiness probe failed dictionary=… devices=…` names which component failed. Confirm `WUWATERM_DB_PATH` points at a file that exists and that the process can read, and that the device store directory (`state-api/`) is readable by the container user. |
| `verify-db` fails on a fresh build | The upstream checkout is not the pinned commit, or its version-provenance file does not say the expected version | This is fail-closed by design. Re-run `refresh-data`; if it still fails, the profile in `src/wuwaterm/constants.py` and the upstream repository have diverged and the pin has to be updated deliberately, not worked around. |
| `refresh-data` fails | Same fail-closed check, or the fetch from the upstream repository failed or was interrupted | Read the message: it names which check failed. A network failure part-way through **does** leave a partial `data/wutheringdata/` behind, and re-running the same command **resumes** that checkout instead of starting over — that is deliberate, and it is why a retry after a transient failure is usually fast. A partial directory is still never consumed as data: `build-db` re-runs the same provenance inspection and refuses a checkout that is not at the pinned commit with the expected version file. |
| `401` with `unauthorized` from `/v1` | No token, a malformed token, or a revoked device | The header is `Authorization: Bearer wtd1.<device id>.<secret>`. Run `device list` to see whether that device is still active. |
| `403` with `forbidden` from `/v1` | The device has the wrong scopes | `translate` admits `POST /v1/translations`, `POST /v1/reviews`, `POST /v1/reviews/targets`, `POST /v1/reviews/repair-preview`, `POST /v1/semantic-reviews` and `POST /v1/structure-checks`; `meta` admits `GET /v1/terms` and `GET /v1/meta`. Issue a device with both. |
| `429` with `rate_limited` | Two different bounds answer with this code. One is the per-device request limiter. The other is credential-verification admission: verification is deliberately expensive, so a bounded number of them may run at once and a request that finds every slot taken is refused **before** it is authenticated | If the completion record for that request carries no device principal, it was refused at verification admission and raising `WUWATERM_API_RATE_LIMIT_PER_MINUTE` will not help — raise `WUWATERM_API_AUTH_MAX_CONCURRENCY`, or reduce how many unauthenticated requests arrive at once. If it does name a device, it is the per-device limiter. |
| `503` with `llm_unavailable` | No model configured, or the model call failed or timed out | If you configured none, this is the documented behaviour. If you did, check the endpoint, the key and `WUWATERM_API_LLM_TIMEOUT_SECONDS`. |
| `503` with `llm_budget_exhausted` | The per-minute model call budget for `wuwaterm-api` | Raise `WUWATERM_API_LLM_CALLS_PER_MINUTE`, or wait. Budgets are per process and are not shared with standalone `WuwaTerm-Telegram` or other external processes. |
| `503` with `knowledge_unavailable` | The companion `knowledge.db` is disabled (`off` or explicitly empty), no file exists at the resolved path (an unset variable resolves beside `terms.db`), or `knowledge.db`'s `terms_db_revision` does not match the active `terms.db` | Verify the companion database with `python scripts/verify_knowledge_db.py data/knowledge.db --terms-db data/terms.db` (which checks both `terms_db_revision` and `source_commit`) and rebuild both `terms.db` and `knowledge.db` together when upstream commits diverge, or rebuild `knowledge.db` against `terms.db` when they share the same upstream commit. |
| The API will not start: bind error | `WUWATERM_API_BIND` set to something that is not a numeric loopback address | It is refused on purpose. Bind loopback and publish through a TLS terminator. |
| The API will not start: port in use | Something else holds the port | Change `WUWATERM_API_PORT`, and change the reverse proxy target with it. |
| The desktop client says the endpoint is unreachable | The base address, the certificate, or the proxy route | The client verifies certificates and that cannot be turned off. Check the base address resolves to a real route under the prefix, not to the site root. |

Server-side, every HTTP request leaves exactly one completion record carrying
the same `request_id` the caller was given, written to standard error at `INFO`.
Correlating a client report with that record is the fastest way to tell a
request that never arrived from one that arrived and failed. See
[Validation](validation.md) for what those records may and may not contain.
