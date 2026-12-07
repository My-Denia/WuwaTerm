# Deployment

> **Scope: this is the author's own production runbook.** It describes one
> specific installation — a transactional updater with rollback, an immutable
> per-commit deployment manifest and pointer, one particular reverse proxy
> configuration, and the readback procedure that proves the promotion took.
> Every path, port and command below is that deployment's, not a general
> recommendation.
>
> **If you are not the author, start with [self-hosting.md](self-hosting.md).**
> A fresh install can use `./deploy/setup.sh` there; the same script adopts the
> installed topology into this updater's metadata when a standalone
> `docker-compose` binary and its `.sha256` receipt exist
> ([Component Runtime](component-runtime.md#1-adopt-existing-services)).
> Running your own copy — Docker Compose or plain Python, whichever TLS
> terminator you already have, and how to upgrade, back up, restore and
> troubleshoot it — is that document's subject, and none of it requires the
> machinery described here. This page is kept for the operator of this one
> server and as a worked example of what a transactional promotion looks like.

## VPS Docker Compose

The VPS target uses Docker Compose because the current system Python there is
older than the project target. The code lives in release checkouts (see
[Release layout](#release-layout)); each is a clean Git checkout with an
`origin` remote, and the updater fetches and requires `HEAD == origin/main`, so
an exported source copy without `.git` is intentionally not deployable. The
updater's own host-side tools still need
Python 3.11 or newer: `deploy/vps-update.sh` runs them, recovery included,
under `WUWATERM_DEPLOY_PYTHON` when that is set, otherwise under the first of
`python3`, `python3.13`, `python3.12` and `python3.11` on `PATH` that is new
enough, and refuses with a clear message when there is none. Create
`/opt/wuwaterm/.env` from `.env.example` or `deploy/env.example`, and set it to
mode `600`. These two template files are intentionally identical and tested
for drift.

### Release layout

```text
/opt/wuwaterm/
  releases/rN        one checkout per release; N counts up and is never reused
  current            symlink to releases/rN, the release that last passed its health check
  data/              terms.db, deployment-backups/, candidates/
  state/ state-api/  legacy or standalone Telegram bot state; API device store
  .env  .deployments/  .deploy_commit
```

Everything that changes at runtime lives next to `releases/`, never inside a
release, so a release can be deleted whole. Compose reads its bind sources and
`.env` from `${WUWATERM_STATE_ROOT:-..}`: the updater exports
`WUWATERM_STATE_ROOT=/opt/wuwaterm`, and a manual `docker compose` command run
from `/opt/wuwaterm/current` must export it too (the commands below do).
Without it every Compose command fails: it looks for `.env` inside the release.
A release run without `/opt/wuwaterm/.env` beside `releases/`
refuses before it writes anything.

`sh /opt/wuwaterm/current/deploy/vps-update.sh` deploys what `origin/main` is
now. When the release it runs from is not at that commit, the updater clones
it into `releases/rN+1` (N is the highest existing number; the clone is
independent, so releases never depend on each other), records the commit in
`.release-commit`, and continues from the new release's own copy of the
updater, holding the same deployment lock. The `current` link is switched, by a
rename, only after the health check passed and the pointer and manifest were
read back: a failed update leaves `current` on the release that is serving.
Each release also records the release it replaced in `.release-previous`.
Only then does the updater prune: it keeps `current` and that previous release
and removes every other `rN` and its own unfinished `.incoming-rN` clones. It
never removes a directory that holds real `data`, `state`, `state-api`, `.env`
or `.deployments`, and it does not touch images. A failed update keeps the
release it built, because an unresolved transaction journal binds a fingerprint
of the updater's files and can only be recovered by byte-identical copies, which
that release always has:
`sh /opt/wuwaterm/releases/rN/deploy/vps-update.sh --recover-full` (a rollback
that fails prints the exact command; otherwise the `release: created rN` line
of the run names the release). The command is self-contained: it runs the tools
of the release it names, so it works unchanged in a fresh shell, and
`WUWATERM_DEPLOY_ROOT` stays available for naming a checkout explicitly. The
next update that passes removes the release.

A host that still runs the old in-place checkout (`/opt/wuwaterm/current` as a
directory holding its own `data/`, `.env` and `.deployments/`) moves with
`deploy/migrate-layout.sh`:

```bash
sh deploy/migrate-layout.sh --dry-run /opt/wuwaterm   # prints every step and its undo, writes nothing
sh deploy/migrate-layout.sh /opt/wuwaterm
```

It refuses unless the deployment lock is free, no runtime or full
transaction journal is open, the checkout is clean and has this layout's
scripts, and git ignores nothing in it but caches (anything else would be
deleted with the release). It then renames the checkout to `releases/r1`,
renames the shared state and `.env*` files up to `/opt/wuwaterm`, and creates
`current`. Only renames inside one filesystem happen; nothing is copied and no
container is touched. Until the containers are recreated, links inside
`releases/r1` keep their old mount paths resolving (the first update that
passes removes them), and `telegram/data` is repointed at
`/opt/wuwaterm/data` (a link through `current` in any other form makes it
refuse). Running it again changes nothing, and an interrupted run resumes: the
two temporary links it builds beside `current` and `telegram/data` are renamed
into place rather than followed, so a run that stopped between building one and
renaming it reuses it instead of creating a link inside the release or data
directory it already points at. The first update afterwards must be a full one
(it recreates the API container, a pause of a few seconds): `--runtime-only` refuses
while a container still mounts the old paths. Source-capsule recovery with
`scripts/legacy_recovery.py` expects a checkout that holds its own state, so it
does not apply to a release.

`wuwaterm-api` reads that `.env` file through Compose `env_file`; the
builder has no `env_file` at all, and `.env` is ignored and excluded from the
image build context. What reaches the API container is narrowed by its own
`environment:` block: `wuwaterm-api` blanks `TELEGRAM_BOT_TOKEN`,
`TELEGRAM_TEST_CHAT_ID`, `OWNER_USER_ID`, `WUWATERM_REDACTION_SECRET`, and
`WUWATERM_API_DEVICE_DB_PATH` (four legacy Telegram/redaction keys plus the
device-DB path override so one-off containers cannot diverge from
`/app/state-api`). It receives the model credentials (`WUWATERM_OPENAI_API_KEY` and
the other `WUWATERM_OPENAI_*` settings). Standalone Telegram bots live in
[My-Denia/WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram) with
their own container and environment isolation.

The Compose file has two image roles across two services:

- `wuwaterm-api` builds the `runtime` target and runs `command: ["api"]` (the
  image default). It mounts `data/` at `/app/data` read-only and its own
  `state-api/` at `/app/state-api` writable, keeping the credential store as a
  sibling of any legacy or standalone Telegram `state/` directory rather than a
  child. It also blanks legacy bot credentials from `.env` as defense in depth.
  It binds loopback only, and that bind is fixed in the Compose file rather than
  read from `.env`: with host networking, an environment knob would turn a public
  exposure into a one-line edit. It also sets `mem_reservation: 96m` and
  `oom_score_adj: -500`. The reservation is a soft container-level request
  (cgroup v2 `memory.low`), not a cap; it only protects the working set during
  host-wide reclaim when every non-root ancestor cgroup, such as `system.slice`,
  also sets `MemoryLow`. The OOM score makes the OOM killer pick the API only
  after ordinary processes. Both live in the Compose file because the updater
  recreates from that file alone. A container adopted by a release that records
  these fields has both recorded, and updates keep and replay them from the
  recorded recipe. A deployment adopted earlier has a record without them; see
  [API resource settings on an adopted deployment](#api-resource-settings-on-an-adopted-deployment).
- `wuwaterm-builder` builds the `builder` target (under `profiles: ["builder"]`).
  It has the data-build toolchain, mounts `data/` writable, and runs
  `refresh-data`, `build-db`, `verify-db`, `build-kb`, and `verify-kb`.

The runtime image accepts `api` and `device`, refuses `bot` (retired after
`v0.16.0`) and data-builder commands (exit 64), and ships without the
data-build toolchain.

This Compose file does not know about `state-web/`. A Web workbench added by
`deploy/setup.sh --with-web` runs as its own container with its own state under
`state-web/`: `web.env` (origin, URL prefix, `X-WuwaTerm-Edge` secret),
`device.token` (its Core device credential), `web.port`, and the admission pool
at `state-web/data/pool.sqlite3`. Those four paths are part of the host's
persistent state and have to travel with `.env`, `state/` and `state-api/` when
a deployment moves; the backup, restore and cross-host steps are in
[Backup And Restore](self-hosting.md#backup-and-restore).

Prepare and verify a candidate without changing the serving database:

```bash
cd /opt/wuwaterm/current
export WUWATERM_STATE_ROOT=/opt/wuwaterm
docker compose -f deploy/docker-compose.yml run --rm wuwaterm-builder refresh-data
docker compose -f deploy/docker-compose.yml run --rm -e WUWATERM_DB_PATH=/app/data/terms.candidate.db wuwaterm-builder build-db --atomic
docker compose -f deploy/docker-compose.yml run --rm -e WUWATERM_DB_PATH=/app/data/terms.candidate.db wuwaterm-builder verify-db
# Optional companion knowledge.db bound to the same terms.candidate.db revision:
docker compose -f deploy/docker-compose.yml run --rm \
  -e WUWATERM_DB_PATH=/app/data/terms.candidate.db \
  -e WUWATERM_KNOWLEDGE_DB_PATH=/app/data/knowledge.candidate.db \
  wuwaterm-builder build-kb --atomic
docker compose -f deploy/docker-compose.yml run --rm \
  -e WUWATERM_DB_PATH=/app/data/terms.candidate.db \
  -e WUWATERM_KNOWLEDGE_DB_PATH=/app/data/knowledge.candidate.db \
  wuwaterm-builder verify-kb
```

Do not move this candidate over `data/terms.db` manually. The transactional
updater is the production promotion boundary.

The Compose stack runs `wuwaterm-api` (`command: ["api"]`) with
`restart: unless-stopped`. The legacy inline `wuwaterm` (`wuwaterm-bot`)
Compose service has been retired from Core (use standalone `WuwaTerm-Telegram`,
or roll back to `v0.16.0` if the legacy inline bot is still needed). Start the
service explicitly with:

```bash
cd /opt/wuwaterm/current
export WUWATERM_STATE_ROOT=/opt/wuwaterm
docker compose -f deploy/docker-compose.yml up -d wuwaterm-api
```

## API Resource Settings On An Adopted Deployment

A component deployment adopted before the recipe carried the API memory
reservation and OOM score has neither recorded. Once the live container has
them, verification and update preparation refuse it with
`observed container recipe differs` (a recreated container is also not the
recorded one). `refresh-runtime-options` records the two values from the live
container. `adopt` still refuses an already adopted deployment.

There are two ways to give the container the settings:

- `docker update --memory-reservation 96m <container>` changes the running
  container in place. It can set only the memory reservation.
- Recreating `wuwaterm-api` through Compose applies both, and restarts the API.
  Use the recorded Compose project name and the deployed image, pinned as in the
  `--force-recreate` command under [HTTP Adapter Service](#http-adapter-service).

Then name that container, by its full ID, from a clean checkout at the
deployment root running a release that has the command:

```sh
deploy/product-update.sh --root "$PWD" refresh-runtime-options \
  --container-id "$(docker inspect --format '{{.Id}}' wuwaterm-api)" \
  --compose-executable /path/to/docker-compose
```

`--expected-sha <full-commit>` rejects an unexpected operations commit. The
command runs only when all of this holds:

- the deployment is adopted and has no unfinished transaction, and its last
  transaction verifies in every respect other than the recorded API;
- the named container is the only container of the recorded API project and
  service. A rollback container that an earlier update has not yet retired
  counts as a second one. If an update reported `"retirement": "pending"`, retire
  it before changing the API container, with `recover --transaction-id <id>` of
  that committed update: once the live container has the new settings, that
  recovery no longer verifies;
- its image, command, entrypoint, mounts, network, ports, restart policy, user,
  working directory, every other runtime option, name and running state match
  the record, and its environment equals what the recorded env file references
  and overrides render to;
- the recorded container keeps its transaction ownership label; a replacement
  container carries none;
- the only difference is that `memory_reservation`, `oom_score_adj` or both are
  present on the container and absent from the record. A recorded value is never
  changed or removed, and a replacement container that adds neither is not
  rebound;
- the Telegram component, if installed, keeps its recorded container binding,
  recipe and environment; its running state is re-read, as an update does. It
  cannot carry either setting through this command.

A refusal leaves the recorded manifest, journal and pointers as they were; a
field difference is reported by name, without values. On success the command
publishes a new metadata-only transaction (action `refresh-runtime-options`):
a new recipe snapshot, product manifest and journal, with the previous journal
archived under `.deployments/component-runtime-history/`. Earlier manifests and
snapshots are not rewritten. It moves `.deploy_current` to the new deployment
and `.deploy_commit` to the checkout that ran it. No container is created,
started, stopped or removed, and no readiness is claimed. Later updates keep and
replay the recorded values. Running it again prints `"status": "unchanged"` and
publishes nothing.

The journal action is new. After a refresh, an operations checkout older than
the release that added it cannot read the journal and refuses component
operations with `component runtime journal is unknown`.

If publication fails, the previous pointers are restored. The container still
differs from the previous record, so run the refresh again after fixing the
cause. If the command was interrupted, run `recover --transaction-id <id>`
with the ID that `inspect` reports, then run the refresh again.

### Companion `knowledge.db` dual-DB atomic updates on `product-update.sh full-update`

When an adopted host runs `deploy/product-update.sh --root <root> full-update --candidate-db <candidate>`,
preparation inspects the installed `wuwaterm-api` container's live environment
(`WUWATERM_API_KNOWLEDGE_DB_PATH`) before writing any transaction journal or stopping containers,
and resolves the 6-row matrix below:

| Host `WUWATERM_API_KNOWLEDGE_DB_PATH` | `--candidate-kb <path>` | Existing `knowledge.db` | Result |
| --- | --- | --- | --- |
| Unset / empty (single-DB) | Omitted | N/A | Single-DB update: emits **schema-3 manifest** and **schema-5 full journal** |
| Unset / empty (single-DB) | Provided | N/A | Refused (owned candidates discarded) |
| Set (dual-DB) | Provided | Present | `swap`: backs up old `knowledge.db`, stages and atomically swaps both DBs, emits **schema-4 manifest** and **schema-6 full journal** |
| Set (dual-DB) | Provided | Absent | `install`: stages and atomically installs `knowledge.db` (no backup), emits **schema-4 manifest** and **schema-6 full journal** |
| Set (dual-DB) | Omitted | Present and matches candidate `terms.db` | `keep`: verifies `knowledge.db` against candidate `terms.db` without replacing it, emits **schema-4 manifest** and **schema-6 full journal** |
| Set (dual-DB) | Omitted | Missing or mismatched | Refused unless `--allow-knowledge-degrade` is passed; with `--allow-knowledge-degrade`, warns on stderr, leaves the old file untouched, and emits `degrade` (**schema-4 manifest** with `knowledge_database: null` and **schema-6 full journal**) |

Key invariants:

- `--candidate-kb` and `--allow-knowledge-degrade` are mutually exclusive and refused if passed together.
- Any candidate or live `knowledge.db` with symlinks or SQLite sidecar files (`-wal`, `-shm`, `-journal`) is refused. Candidate `knowledge.db` files are verified with `scripts/verify_knowledge_db.py --terms-db <candidate-terms> --require-source-commit` and checked for exact `terms_db_revision` and `source_commit` agreement with the candidate `terms.db`.
- Free space is checked per filesystem (backup directory and live directories) before stopping readers.
- **Atomic switch & rollback order**: forward promotion switches `knowledge.db` first and `terms.db` second (`old/old -> old/new -> new/new`); rollback restores `terms.db` first and `knowledge.db` second (`new/new -> old/new -> old/old`). Observing `(new terms, old knowledge)` marks the transaction `unresolved`. In `install` mode, rollback removes the installed `knowledge.db` only when its live inode/content strictly matches the transaction's recorded installation; foreign files are never deleted.
- After restarting or activating the API container, verification inspects the running container directly to confirm `terms.db` and `knowledge.db` match the expected device, inode, SHA-256, schema version, `terms_db_revision`, and `source_commit` (including single-file bind mounts), or absence after an `install` rollback.
- **Subsequent runtime updates & refreshes**: a host on a schema-4 manifest uses **schema-6 runtime journals** for `update` and `refresh-runtime-options`, preserving both the schema-4 manifest version and `knowledge_database` binding, verifying KB stat and mount, and running the container-side KB probe (`device`, `inode`, `sha256`, schema, `terms_db_revision`, `source_commit`) on activation and rollback. A degraded host (`knowledge_database: null`) requires `WUWATERM_API_KNOWLEDGE_DB_PATH` to be unset/empty or the configured target path to remain free of any KB file or sidecar on disk and inside the container; unexpected KB files at the degraded path are refused so runtime updates never silently re-enable KB.

## HTTP Adapter Service

`wuwaterm-api` serves the versioned HTTP surface documented by
`docs/api/openapi.json`. It opens **no listener of its own that anything
outside the host can reach**: it binds `WUWATERM_API_BIND` (default
`127.0.0.1`) on `WUWATERM_API_PORT` (default `8788`). The service runs with
host networking, so a `ports:` list would have no effect at all and none is
present: what keeps this off the host's public interfaces is the bind address,
hard-coded in `deploy/docker-compose.yml` rather than interpolated from an
environment file.
One other line in that same file can override it — `command:` is passed
through to the server, which accepts `--host` — so both live where they can
only be changed in review.

A desktop client reaches the service at **the configured secure endpoint**:
one stable base address, served over TLS by the reverse proxy that already
fronts the operator's existing sites on this host, routed to the loopback port
above. That selection, its threat model and its rollback are recorded in
[ADR 0012](adr/0012-client-transport-selection.md); the route itself is the
[Publishing the API](#publishing-the-api) section below.

Anything beyond that one route — a second route, an open port, a new name, a
firewall change — is still an owner decision and not a deployment step.

Inventing one here (a forwarded port, an open port, a new route) is exactly the decision this project stopped making by default.

Two properties hold whatever the network arrangement is, and neither is a
consequence of it:

- **The API contract does not encode the network path.** The base address is
  pure client configuration; moving the service from one endpoint to another
  changes no request, response or contract byte.
- **Every `/v1` operation is authenticated at the application layer.**
  Reaching the endpoint is never sufficient: the device credential below is
  required on every `/v1` call, so being on the right network is not an
  authorization. The two probes `GET /healthz` and `GET /readyz` are
  deliberately unauthenticated (they answer `ok`/`ready` and expose nothing
  else), as is `GET /openapi.json`; those three ARE reachable through the
  published route, which is a property of the route and not something the
  application enforces.

The port a running container was actually given is an operations fact, so
read it back from that container rather than assuming the default:

```bash
cd /opt/wuwaterm/current
export WUWATERM_STATE_ROOT=/opt/wuwaterm
docker compose -f deploy/docker-compose.yml exec -T wuwaterm-api printenv WUWATERM_API_PORT
```

**Correct the port before publishing anything.** If an existing `.env` sets
`WUWATERM_API_PORT` explicitly it wins over both the Compose default and the
application's, so a changed default does not reach that host on its own — and
the route below would then be pointed at whatever else holds the old port.
Update or remove the line:

```bash
WUWATERM_API_PORT=8788
```

A normal `deploy/vps-update.sh` run recreates every surface it found running
from the current Compose file, so on a host whose `.env` does NOT pin the port
there is nothing to do here. The manual recreate below is only for a host that
pinned the old one, because an `.env` edit does not reach a container that is
already running.

**Recreate it on the image it is already on.** The updater creates the serving
containers with an immutable `WUWATERM_RUNTIME_IMAGE=wuwaterm-runtime:<source
commit>` and `--no-build`; a bare `compose up -d` would instead resolve the
Compose default `wuwaterm-runtime:local` and, because the service carries a
`build:` block, BUILD one — an unvalidated image, labelled `unknown`, that
breaks the manifest's image binding and splits the two surfaces apart. Take the
reference from the running container (the deployment manifest's `image_ref` is
the other source for it) and forbid building:

```bash
cd /opt/wuwaterm/current
export WUWATERM_STATE_ROOT=/opt/wuwaterm
pinned=""
image="$(docker inspect --format '{{.Config.Image}}' wuwaterm-api 2>/dev/null)"
running_id="$(docker inspect --format '{{.Image}}' wuwaterm-api 2>/dev/null)"
tag_id="$(docker image inspect --format '{{.Id}}' "$image" 2>/dev/null)"
[ -n "$tag_id" ] && [ "$tag_id" = "$running_id" ] && pinned="$image"
echo "${pinned:?no usable pin: no wuwaterm-api container, or its reference no longer names the image it runs}"
WUWATERM_RUNTIME_IMAGE="${pinned:?nothing pinned}" docker compose -f deploy/docker-compose.yml up -d --no-build --force-recreate wuwaterm-api &&
  docker compose -f deploy/docker-compose.yml exec -T wuwaterm-api printenv WUWATERM_API_PORT
```

**That block refuses rather than warns, and both refusals matter.** A container
records the reference it was created with (`.Config.Image`) and, separately, the
image it is actually running (`.Image`, an id — which is what this page's
Traceability Readback compares and what the deployment manifest binds). A tag is
mutable, and the updater rebuilds and retags `wuwaterm-runtime:<commit>` before
its rollback trap exists, so a same-commit rerun that aborts in between leaves
the tag pointing at a fresh, unvalidated image while this container still runs
the old one. Nothing here is left to the operator to notice: `pinned` is set
only when the reference resolves AND still names the running id, and every
command that uses it is written so that an unset `pinned` stops it rather than
falling through. `pinned` is emptied on the first line so a value from an
earlier successful run in the same shell cannot stand in for one this run
failed to establish, and `[ -n "$tag_id" ]` is there because two empty strings
compare equal — without it the check would pass on a host with no container at
all, which is the one case it most needs to catch. The `&&` on the recreate is
the same idea for the readback: a port read from a container that was never
recreated is not the port this subsection just set.

There is exactly ONE refusal, and its message names both situations it can
mean, because the block cannot tell an operator which. The lookups run inside
command substitutions, where a failure ends the substitution and not the
sequence, so no earlier line can be the thing that stops the block — their
errors are silenced for that reason, leaving one message rather than a docker
error followed by a claim that contradicts it. A stopped container is not a
failure at all: `docker inspect` answers for it, and pinning off it is
correct.

What `printenv` prints is the port the route below must name. The block also
echoes the reference it is about to use, and the Traceability Readback at the
end of this page requires BOTH running containers to match the manifest — this
step is the one that could break that.

Shell access to the host stays what it has always been: the operator's
administration channel, used for the deployment and credential commands on
this page. It is not a path for the desktop client and is never required for
using it.

### Container Health And Log Rotation

The Compose file declares two things for `wuwaterm-api` that the image must not
carry, and it declares them there rather than in `deploy/Dockerfile` on purpose.

The probe is a **liveness** check, not readiness:

```yaml
healthcheck:
  test: [CMD-SHELL, python -c "… open('http://127.0.0.1:' + <port> + '/healthz') …"]
  interval: 30s
  timeout: 5s
  retries: 3
  start_period: 15s
```

It asks `GET /healthz`, never `GET /readyz`. `readyz` reads the terminology
database, so a `terms.db` rotation that leaves the dictionary unreadable for a
few seconds would mark the container unhealthy and turn an ordinary update into
what looks like a broken service. Readiness is the deploy gate and is asked once
by the updater; health is a standing question and is asked by the daemon. The
probe uses the image's own interpreter and the port the container was actually
given (`WUWATERM_API_PORT`), so neither default is restated in the Compose file,
and it opens the connection through an explicitly empty proxy handler: this
service inherits the operator's `.env`, and a host that sets `HTTP_PROXY` would
otherwise send a loopback probe through the proxy and fail it.

`deploy/Dockerfile` must not gain a `HEALTHCHECK` line. The image-configuration
gate in `scripts/component_artifact.py` refuses an image whose config declares a
`Healthcheck`, and an image-level probe would also apply to the builder and to
every `device` one-shot container that legitimately exits immediately. The
probe therefore belongs to the service, which is the only thing with a port.

Logging is bounded rotation:

```yaml
logging:
  driver: json-file
  options:
    max-size: "10m"
    max-file: "3"
```

Without a cap the daemon keeps this service's records — including one completion
record per request — until the host disk or Docker's own budget runs out, and
the first thing to break on a full disk is the credential store write. About
30 MB is kept.

Neither setting is in the replayable component recipe, because neither changes
anything the process answers and recording them would invalidate every
deployment record written before they existed. Two consequences worth knowing:

- The component tools observe them instead of refusing them: a container with
the declared health check and rotation is accepted, and anything that would not
be a bounded probe (a disabled check, a non-argv test, junk timings) or that
does not rotate is still refused. `refresh-runtime-options` is **not** needed for
these two settings — that command exists for the memory reservation and the OOM
score, which *are* recorded.
- A container that a component transaction recreates from the recorded recipe
carries them forward from the container it replaces, exactly as it carries its
labels. A container created by Compose carries them from this file. Neither path
drops the rotation silently.

### Publishing the API

The endpoint is a **path route on an HTTPS site the host already serves**, not
a new site and not a new listener. Applying it is an owner-gated step, separate
from deploying the service, and it is the only host change the client's
transport needs.

Preconditions, all of which are properties to CHECK on the host rather than
things to create:

- the reverse proxy is already terminating TLS for at least one site on this
  host, and that name already resolves here;
- its certificates are installed from files rather than obtained
  automatically, so adding a route triggers no certificate or account
  activity;
- the site block being extended already routes by path prefix, so the addition
  is purely additive rather than a restructuring of a live route;
- the API is running and answering on loopback (the readback below).

With those true, the route is one block added to the existing site. In Caddy
syntax, inside the site block that already serves the chosen name:

```caddyfile
handle_path /wuwaterm-api/* {
    # The port from the readback above, not the default assumed here.
    reverse_proxy 127.0.0.1:8788
}
```

`handle_path` strips the matched prefix, so the client's base address is
`https://<the-existing-site>/wuwaterm-api` and the service still sees
`/v1/...`: the client's HTTP library merges a relative route onto a base that
carries a path, so `/v1/translations` is sent as
`/wuwaterm-api/v1/translations` (pinned by
[the Windows transport test](https://github.com/My-Denia/WuwaTerm-Windows/blob/cda93f01bf7803efe66ca695701cae678b320ef1/tests/test_api.py)).

The trailing `/*` is deliberate. `/wuwaterm-api*` would also match a sibling
path that merely starts with the same characters — `/wuwaterm-api-docs`, say —
and strip the prefix out of it, which is the one thing "purely additive" must
not mean. The bare `/wuwaterm-api` with nothing after it stops matching, and
nothing requests it.

With another proxy, the equivalent is a path-prefix route that strips the
prefix and passes the request to the same loopback address; nothing about the
route may bind or publish the API itself.

Back up the configuration before editing it, and apply the change with the
proxy's own reload rather than a restart, so the sites already being served are
not interrupted:

```bash
sudo cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.bak.$(date -u +%Y%m%dT%H%M%SZ)
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

**Rollback is deleting that block and reloading again** (or restoring the
backup file). Nothing else is affected: the API keeps running exactly as it did
before, still bound to loopback, and the API container is untouched. Because the
service never binds a public interface, removing the route removes the
exposure — there is no second place it could still be reachable from.

**Readback belongs on the client machine.** A request made on the host proves
the service is up; it does not prove the route works, and it is not evidence of
anything about the path being tested. From the owner's own machine, request
`https://<the-existing-site>/wuwaterm-api/v1/meta` **without** a credential: it
must come back as the API's own `401` envelope. That single answer carries
three facts — the route reaches this service, the prefix is being stripped
(`/v1/meta` was matched by the application, not by the site), and reaching the
endpoint is not an authorization. Ask for a path under the prefix rather than
the base address itself: the base is what the client is configured with, and on
its own it matches no route. Then start the desktop client against that base
address and translate something.

### Device Credentials

There is no registration endpoint. Credentials are issued by the operator on
the host and shown exactly once.

**Run them on the image the service is already on.** These are one-shot
containers of the same Compose service, and `docker compose run` resolves the
image the same way `compose up` does: from `WUWATERM_RUNTIME_IMAGE`, falling
back to the Compose default `wuwaterm-runtime:local`. The updater never uses
that default — it creates the serving containers from an immutable
`wuwaterm-runtime:<source commit>` — so on a host that still carries an older
`wuwaterm-runtime:local` tag from before, an unpinned `run` starts a container
from a *different and stale* image while the deployed one keeps serving. The
property to hold, and the one to check a variant of these commands against, is:
**the one-shot container must be the deployed image, not whatever the default
tag resolves to.** Getting it wrong does not announce itself as the wrong
image: the runtime entrypoint accepts only the commands its own build knows, so
an image older than a subcommand refuses that subcommand, and the refusal reads
like a broken runbook. Resolve the reference exactly as the recreate above does
— the same resolution, the same refusals — and carry it on each command:

```bash
cd /opt/wuwaterm/current
export WUWATERM_STATE_ROOT=/opt/wuwaterm
pinned=""
image="$(docker inspect --format '{{.Config.Image}}' wuwaterm-api 2>/dev/null)"
running_id="$(docker inspect --format '{{.Image}}' wuwaterm-api 2>/dev/null)"
tag_id="$(docker image inspect --format '{{.Id}}' "$image" 2>/dev/null)"
[ -n "$tag_id" ] && [ "$tag_id" = "$running_id" ] && pinned="$image"
echo "${pinned:?no usable pin: no wuwaterm-api container, or its reference no longer names the image it runs}"
WUWATERM_RUNTIME_IMAGE="${pinned:?nothing pinned}" docker compose -f deploy/docker-compose.yml run --rm wuwaterm-api device issue --name "owner laptop"
WUWATERM_RUNTIME_IMAGE="${pinned:?nothing pinned}" docker compose -f deploy/docker-compose.yml run --rm wuwaterm-api device list
WUWATERM_RUNTIME_IMAGE="${pinned:?nothing pinned}" docker compose -f deploy/docker-compose.yml run --rm wuwaterm-api device revoke --device-id <id>
```

**The pin travels on the command, and refuses rather than warns.** A bare
`export` would report its own success and not the command inside it, so a failed
lookup would leave the variable EMPTY — and Compose's `:-` default treats empty
exactly like unset, which is `wuwaterm-runtime:local`: the failure this section
exists to prevent, reached by following this section. `${pinned:?…}` cannot do
that. A shell where the resolution did not succeed has no usable `pinned` — it
is emptied on the block's first line, so a value left over from an earlier
successful run cannot stand in for one this run failed to establish — and every
one of these commands therefore stops on its own, including in a session where
the block above was never run, and including the stdin form below.

The `echo` is there to say what you are about to run on, not to be validated by
its shape. `wuwaterm-runtime:<commit>` is the usual answer;
`wuwaterm-runtime:rollback-<deployment id>` is the right one on a host that is
currently rolled back, and even `wuwaterm-runtime:local` is right on a host
whose API container really was created from that tag. What makes the reference
trustworthy is the id comparison two lines above it, which has already run by
the time anything is printed — an operator checking the format instead would
reject a correct pin after a rollback.

A resolved reference also happens to keep the one-shot container from being
BUILT — the service carries a `build:` block, and a reference resolving to no
local image is what sends Compose to build an unvalidated one — but that is a
consequence of the pin holding, not a second guard.

What the check establishes is point-in-time: the reference named the deployed
image when it was checked, and Compose resolves that reference again on every
command below. A deployment that retags the same commit **while** a credential
session is open would move it underneath. That is not something a command in
this block can close — it is a reason not to issue credentials during a
deployment, and the reason the Traceability Readback at the end of this page,
which compares image ids rather than names, is what says what actually ran.

`device issue` reads the secret from standard input; the service never prints
credential material. Generate it where it will be stored, then register it:

```bash
WUWATERM_RUNTIME_IMAGE="${pinned:?nothing pinned}" docker compose -f deploy/docker-compose.yml run --rm -T wuwaterm-api   device issue --name "owner laptop" < /path/to/secret
```

The token is `wtd1.<device_id>.<that secret>`. Only a salted scrypt verifier is
stored, in `state-api/devices.db` (created 0600, in a 0700 directory, together
with its write-ahead log). Revoking keeps the row and stamps `revoked_at`, so a
withdrawal stays auditable. Break-glass: deleting `state-api/devices.db`
revokes every device at once, and the next start recreates an empty store.

`state-api/` must exist and be writable by the container user before the first
start; create it on the host rather than letting Docker create it root-owned:

```bash
mkdir -p state-api && chmod 700 state-api
```

### Reading The Request Log

The service writes to its **standard error** — the stream the standard
library's default handler uses. The
container runtime collects both streams, so `docker compose logs` shows them; a
collector that captures only stdout will not:

```bash
cd /opt/wuwaterm/current
export WUWATERM_STATE_ROOT=/opt/wuwaterm
docker compose -f deploy/docker-compose.yml logs --since 30m wuwaterm-api
```

At `INFO`, the default, every HTTP request produces exactly one **completion
record**, one line, always the same fields, recognisable by the words `request
complete`:

```
2026-01-01 00:00:00,000 INFO wuwaterm_api request complete request_id=<32 hex> method=POST route=/v1/translations status=200 duration_ms=41.2 device=id:<8 hex>
```

That guarantee is about the completion record and nothing else. At `INFO` the
service also writes the diagnostic lines it has always written — an
authentication refusal, a rate-limit refusal, and for a translation this one:

```
2026-01-01 00:00:00,000 INFO wuwaterm_api translation device=id:<8 hex> kind=exact direction=en request_id=<32 hex>
```

`kind` is the pipeline stage that answered: `exact` or `fuzzy` from the
dictionary, `llm` from the model branch, `error` when the pipeline failed,
`noop` when there was nothing to do. **Read it as the outcome, not as a
billing record.** `exact`, `fuzzy` and `noop` do mean no model was called.
The other two prove nothing in either direction: on a host with no model
configured the pipeline still labels its local fallback `llm` (and this
surface then refuses the request as unavailable rather than pretending), and
`error` can follow a provider call that was made, and charged, before it
failed. What model spend actually is lives with the provider, not here.

When a failed model outcome carries internal diagnostics, the HTTP adapter also
writes a bounded warning tied to the same server-generated request ID:

```text
WARNING wuwaterm_api llm translation diagnostic request_id=<server-id> reason=invalid_response detail=missing_placeholder expected_count=1 actual_count=0
```

Join this line to the completion record by `request_id`. `detail` distinguishes
`truncated_output`, `empty_output`, `non_text_output`, `missing_placeholder`,
and `duplicate_placeholder`; `unspecified` covers errors without a finer
diagnostic. `truncated_output` means the provider itself said it stopped at a
length or token cap (`finish_reason` `length`, or `max_tokens` on a gateway
that echoes Anthropic's vocabulary), so the content it sent is a prefix, not a
finished answer; that answer is refused instead of returned. The count fields
describe only the **first** failing known placeholder check, not total missing
terms. They are `-` when unavailable. Unknown categories and malformed counts
are replaced with safe defaults, never stringified.

These fields are internal logs only. They do not contain source text, translated
text, placeholder tokens, credentials, request headers or provider addresses,
and they do not appear in the HTTP response or OpenAPI schema. The existing
`reason` and public error-code mappings remain distinct: a non-text provider
response envelope remains `invalid_api_response`, while a custom translator's
non-text output remains `invalid_response`. A declared truncation is a content
failure like blank output, not a transport or quota failure, so it keeps
`invalid_response` and the `llm_unavailable` (503) code, and the HTML paths'
existing one-plain-retry rule applies to it no differently. No new fallback or
retry is added.
Failure to write this extra diagnostic cannot replace the request's original
error. A diagnostic identifies a failed check, not model reliability or billing.
Reading the diagnostic attribute is inside the same guard as writing the log.
Business classification uses the original reason's plain string value, not the
diagnostic record: string subclasses retain their meaning without calling custom
hash/equality/string methods, while non-string or unreadable reasons become the
existing `llm_unavailable` error.

A request can therefore produce several lines in total, and a collector must
select on `request complete` rather than assume every line has that record's
fields. Every
request produces the completion record, including the unauthenticated
`/healthz` and `/readyz` probes, so a monitor polling those is visible in the
volume. Raising the level above `INFO` drops all of them — that is the trade
that setting is for, and correlation goes with them.

### Where The Time Went

`duration_ms` answers "how long", not "waiting for what". For a request that
reached the model, the completion record carries one trailing group of fields
that splits the same interval into the three waits with different owners —
this process' model concurrency slot, the provider's response, and everything
else here:

```text
... duration_ms=4180.7 device=id:<8 hex> slot_wait_ms=3920.4 llm_post_ms=241.8 llm_calls=1 direction=en->zh
```

| Field | Meaning |
|---|---|
| `slot_wait_ms` | milliseconds spent waiting for a **model concurrency slot** in this process |
| `llm_post_ms` | milliseconds inside the **chat-completion POST**, retries included |
| `llm_calls` | POST attempts started |
| `direction` | the pair: `zh->en`, `en->zh`, or `-` when it was not settled yet |

The group is all-or-nothing and absent from a record for a request that never
reached the model, which is what keeps the shape of every ordinary record as it
was. A large `slot_wait_ms` with a small `llm_post_ms` is a queue in this
process and points at `WUWATERM_API_LLM_MAX_CONCURRENCY`; the reverse is the
provider being slow and costs this process nothing to wait for.

`direction` here is the whole pair. The separate `translation ... direction=`
line is a different field with a different vocabulary — there it is the target
language alone (`en` or `zh`) — so read them as two spellings of one fact, not
as two measurements: `zh->en` on the record and `direction=en` on the
translation line say the same thing.

When a request is refused at the time budget, the `request timed out` record
carries the same split plus the stage it died in, and there `elapsed_ms` is the
whole request:

```text
WARNING wuwaterm_api request timed out route=/v1/translations request_id=<32 hex> elapsed_ms=90041.7 stage=llm_post slot_wait_ms=14.2 llm_post_ms=89980.9 llm_calls=1 direction=en->zh
```

`stage` is what the request was doing: `llm_slot_wait` (queued for a slot),
`llm_slot_held` (has the slot, before the POST), `llm_post` (waiting for the
provider), `prepare_terms` (dictionary work), `postprocess`, `done`, or `init`.
`slot_wait_ms` and `llm_post_ms` include the part of a wait still in progress,
so a request that died IN the provider wait reports it rather than zero. Read
this line before concluding anything about upstream latency or about a rate
limit: `llm_slot_wait` at the budget means requests are queuing behind this
process' own concurrency limit, not that the provider slowed down.
Every value is a number this process measured or a token from that fixed
vocabulary; none of them can carry submitted or translated text, and the
completion record is the only place these fields appear apart from this
timeout warning.

`request_id` is minted by the service and reaches the caller two ways, neither
of which covers quite everything:

| Response | In the JSON body | In `X-Request-Id` |
|---|---|---|
| a `/v1` answer an endpoint returned normally | yes | yes |
| a handled failure's envelope (`400`, `401`, `403`, `404`, `405`, `413`, `422`, `429`, `503`, `504`) | yes | yes |
| an **unhandled** failure's envelope (`500`) | yes | **no** — assembled after the middleware that attaches the header has unwound |
| `/healthz`, `/readyz` | **no** — those bodies are `status` and nothing else | yes |
| `/metrics` | **no** — that body is exposition text | yes |
| `/openapi.json` | **no** — that body is the schema | yes |
| an automatic trailing-slash `307` | **no** — that response has no body at all | yes |

The rows are exclusive: an unhandled `500` is the third row and not the first
two, even though it came from a `/v1` endpoint and carries an error envelope.

So for the calls an operator correlates, the body is enough; for a probe, a
schema read or a redirect, read the header. Either way the id a client reports
is what finds the request:

```bash
docker compose -f deploy/docker-compose.yml logs --since 24h wuwaterm-api | grep <request id>
```

`device` is the redacted principal — the same helper the chat adapter uses for
its identifiers — and it is `-` when no credential was verified. It is stable
for a given device, so requests can be attributed to one machine without the
log ever holding the device id itself.

What a record deliberately does not contain, of the things **this service
holds**: no credential, no identifier of an authenticated device other than the
redacted `device` field, no submitted or translated text, and no query string.

The unmatched-target case is the one place a caller's own bytes reach a record,
and the guarantee there is about their **form**, not their content: no target
reaches a record able to carry a terminal escape sequence, forge a field, or run
past the line — inert either because it needed no escaping or because it was
escaped. A caller may put anything in a URL, including strings that look like
this service's own identifiers, and recording those discloses nothing: the
reader of the line learns only what the writer of the request already had. What
the guarantee above covers is what the service knows and the caller does not —
the credential it verified, the principal behind it, the text it translated. (A
device id is in any case the non-secret half of a token; `device revoke` takes
one on the command line and `device list` prints them.)
A target that could itself be a credential — a client or proxy that puts a token
in the URL instead of the `Authorization` header — is replaced entirely by the
literal `credential-shaped`, with no digest of it either: the digest would be
unkeyed here (this container blanks `WUWATERM_REDACTION_SECRET`, which was
the legacy bot's key) and a leaked line would then be a cheap way to test guesses at the secret.

`method` is likewise recorded by membership, not content: the standard verb when
it is one, `other` when it is not. This service publishes `GET` and `POST` (plus
the `HEAD` the framework pairs with `GET` on `/openapi.json`) and refuses every
other verb, so the exact spelling of a refused one tells an operator nothing,
and the field cannot be used to write caller-chosen text into the log.

`route` has three cases, in this order:

1. the request matched a route → its **route template**. An unsupported method
   on a known route counts as matched: the framework picks the route and then
   refuses the method, so a `405` is named by its template like any other.
2. it matched nothing and could be a credential → the literal
   `credential-shaped`, as above.
3. it matched nothing else → what arrived, rendered inert and bounded, because
   that value is chosen by an unauthenticated caller and an operator reads it
   in a terminal. A target that needs no escaping is recorded as it stands. An
   automatic trailing-slash `307` lands here, not in case 1, and so does
   `/openapi.json` — whose rendering happens to be identical to its template.

For the same reason the server's own access log stays off: it prints raw
targets.

Two properties a collector's parser can rely on. Every field is **one
whitespace-delimited token** — an escaped target has its spaces and its `=`
escaped precisely so it cannot become two — so splitting on whitespace and then
on the first `=` is a complete parse **of everything after `request complete`**.
(What precedes it is the timestamp, level and logger name from the log format,
plus those two literal words; none of them are fields.) And a trailing `~` on
the `route` value always means it was shortened — either the target itself or
its rendering hit a bound: `~` is outside the character set a plain value may
use, and an escaped one always ends in its closing quote.

One value in the `status` field is not a status this service ever sends: `499`
means the caller went away, or the work was cancelled at shutdown, before there
was a response. Nothing reached the client, so there is no envelope to correlate
with. A `ClientDisconnect` traceback may follow it — that is the hang-up itself,
not a fault to chase.

**A desktop client's Cancel button does not normally produce one.** What the
service can observe is a connection that goes away *while it is still reading
the request*; a translation body is a short piece of text, delivered long
before anyone can press a button, so there is nothing left to interrupt. The
cancel ends the client's wait and closes the client's own connection, and on
this deployment that hang-up did not reach the service: the request ran to
completion and was recorded with its ordinary status and its full duration —
and, where the request needed the model, the model call included, whose cost is
spent whether or not anyone is still waiting for the answer. (A dictionary hit
returns before the model stage and costs nothing either way; a `kind=` of
`exact`, `fuzzy` or `noop` on the translation line rules the model out, with
the caveats above about the two values that do not rule it in.) Measured here: a
translation cancelled in the client 0.4 s after it started was recorded
`status=200 duration_ms=5183.6`, indistinguishable from one whose answer was
read. Treat `499` as what it says — a caller that went away mid-read, or a
shutdown — and not as a count of cancellations. (A cancel that lands before the
service has the whole request sends nothing it can act on, so that case leaves
no record here, or a `499`, rather than a misleading completion.)

Two consequences for reading these records. A cancelled request is not a
distinct state in the log: what is recorded is what the SERVICE did, not what a
user waited for, so log volume and model spend both count requests nobody read.
And such a request has no id the user can quote — the client never reads the
response the id arrives in — so finding it means bracketing it in time on its
route rather than searching for an id.

On a request that failed unexpectedly, the completion record appears **before**
the traceback rather than after it: the exception passes through the recording
middleware on its way to the handler that renders the `500`. The two are tied
together by the same `request_id`.

`WUWATERM_API_LOG_LEVEL` sets how much is written; `INFO` is the default and is
the level these records are emitted at. `WARNING` keeps the failures and drops
the per-request records. Like the chat adapter's own `WUWATERM_LOG_LEVEL` it is
applied as the process level, so it governs third-party loggers too — except the
HTTP client library, which is held at `WARNING` **or at this level, whichever is
stricter**, because at `INFO` it reports the model endpoint this service was
configured with. (The chat adapter pins that one flat at `WARNING`; here a
quieter setting stays quiet.) It is separate from `wuwaterm-api serve
--log-level`, which is the web server's own startup and socket logging and is
not passed by the Compose `command:` at all.

### The /metrics Endpoint

`GET /metrics` answers Prometheus text format 0.0.4 for a **local** scraper. It
is off unless `WUWATERM_API_METRICS_ENABLED` is set, and there is no third-party
client library behind it: the body is rendered from numbers this process already
counts.

```bash
# On the host, with the service running and the switch on:
curl -sS "http://127.0.0.1:$WUWATERM_API_PORT/metrics"
```

Three properties are the whole design.

**Off is indistinguishable from absent.** With the switch off the route answers
the same `404` and the same envelope as a path that was never routed, so a
scanner learns nothing about the host from a refusal. `WUWATERM_API_METRICS_ENABLED`
takes `1`/`true`/`yes`/`on` or `0`/`false`/`no`/`off`, case-insensitive; an empty
value means "not configured" and stays off, and any other word refuses to serve
rather than silently omitting the endpoint, so a typo cannot leave you
scraping a `404` and blaming the network.

**The address and the absence of a forwarding header are the entire
authorization.** A scrape cannot present a device credential, so there is none
to present: the endpoint answers only a loopback peer (`127.0.0.0/8`, `::1`, or
the IPv4-mapped form) that carries none of `X-Forwarded-For`,
`X-Forwarded-Proto`, `X-Forwarded-Host`, `Forwarded`, `X-Real-IP` or
`X-WuwaTerm-Edge`, matched case-insensitively and refused on presence alone
(an empty value counts). A forwarding header is exactly what the reverse proxy
in [Publishing the API](#publishing-the-api) adds — the minimal nginx example in
[self-hosting](self-hosting.md#publish-it-over-https) sets only
`Host` and `X-Forwarded-Proto`, which is why the scheme and host variants are
refused as well — and that check is what keeps a published route from turning
into a published counter feed. Everything else — a routable peer, a hostname
that merely resolves to loopback, no peer address at all — is `403`, and with
the switch off the path is not registered at all, so every method gets the same
routing `404`. Turning the endpoint on does **not** publish it: a scraper
outside the host still cannot reach it through that route.

**The contract does not move.** The route is excluded from the OpenAPI document,
so `docs/api/openapi.json` is byte-identical with the switch on and off, and the
advertised surfaces stay the `/v1` ones. Nothing in the body is caller-supplied:
every value is a counter this process kept or a boolean it measured, and there is
no path that copies a request, a translation, an id or a credential into it.

What it reports, all low-cardinality — one series per family, and the only label
is a two-valued cache result:

| Family | Type | Source |
|---|---|---|
| `wuwaterm_up`, `wuwaterm_ready` | gauge | the process, and the same database probe `readyz` reads |
| `wuwaterm_requests_total` and the `…_succeeded`, `…_client_error`, `…_server_error`, `…_timed_out`, `…_client_gone` counters | counter | the recording middleware's per-request records, the same ones behind the completion log |
| `wuwaterm_llm_requests_*`, `wuwaterm_llm_calls_total` | counter | requests that reached the model, and the POST attempts they cost |
| `wuwaterm_llm_transient_retry_attempts_total`, `…_succeeded_total` | counter | the bounded transient retry |
| `wuwaterm_translation_cache_lookups_total{result=…}` | counter | the bounded translation cache, labelled `hit` or `miss` |
| `wuwaterm_translation_cache_evictions_total`, `…_entries`, `…_bytes` | counter, gauge | the bounded translation cache |

Rates are deliberately absent: a rate exported as a gauge is the rate over the
process lifetime rather than over the scrape interval, and a scraper computes it
from two samples either way. The per-request latency summaries are absent too —
they describe a bounded window of the last requests, so they are not cumulative
and cannot be added up across processes. The thinking-mode breakdown is absent
because one of its values is a fingerprint whose value space is open, and this
endpoint keeps a fixed number of series forever.

Every scrape is a request, so it appears in `wuwaterm_requests_total` and in the
completion log like any other. Keep the interval modest (30 s matches the
container's own health interval); nothing in the body is expensive to produce,
and only readiness touches the term service, through its already-loaded row
count rather than a query against the file.

### Cost Topology

The API's budgets are per process and are NOT shared with any standalone
`WuwaTerm-Telegram` or other external process:

| Process | Model concurrency | Model calls per minute |
|---|---|---|
| `wuwaterm-api` | `WUWATERM_API_LLM_MAX_CONCURRENCY` (default 2) | `WUWATERM_API_LLM_CALLS_PER_MINUTE` (default 30) |
| Standalone `WuwaTerm-Telegram` (if deployed separately) | configured in its own container (`WUWATERM_LLM_MAX_CONCURRENCY`) | independent per-process limits in that product |

When standalone `WuwaTerm-Telegram` runs alongside `wuwaterm-api` against the
same upstream model account, the worst case for the host is the SUM of the
processes, never one shared ceiling. Nothing in `wuwaterm-api` coordinates with
an external process; if a single global budget is ever needed, that is a new
mechanism, not a configuration change.

## Runtime-only updates

Use the runtime-only transaction when the application changes but the existing
terminology database already matches the reviewed source's schema and data pin:

```bash
sh deploy/vps-update.sh --runtime-only
```

Run this from `/opt/wuwaterm/current` after reviewing and merging the change.
The updater requires the release it deploys to be clean and at freshly fetched
`origin/main`, and builds that release first when `current` is behind (see
[Release layout](#release-layout)).
It builds and moves `wuwaterm-api` to one immutable image, so the existing
manifest's single source/image identity describes the Core API service. It does
not build, stop, recreate, or start the legacy inline `wuwaterm-bot` container:
if `wuwaterm-bot` is running, preflight refuses (`legacy_bot_running`) and
directs the operator to migrate to standalone `WuwaTerm-Telegram`; if a stopped
`wuwaterm-bot` container is still present, the updater leaves it untouched on
its old image, prints a manual `docker rm wuwaterm-bot` cleanup hint, and
continues upgrading `wuwaterm-api`. It does not change Telegram configuration
or send a Telegram test message.

Admission requires an existing, consistent pointer, an immutable manifest, a
running `wuwaterm-api`, and a read-only `/app/data` mount. A host where
`wuwaterm-api` is not running is refused (`service_not_running`), because there
is no active Core surface to restore if the transaction fails. Admission
rejects missing or mismatched state, an unsupported database, symlinked
database paths, and SQLite journal sidecars.
Database validation uses immutable read-only SQLite access, schema/provenance
and integrity checks, and file identity plus SHA-256 comparisons. The same
database must remain unchanged through activation and recovery.

### Companion `knowledge.db` binding on runtime-only updates

Runtime-only updates separate whether a companion `knowledge.db` is **bound in
deployment metadata** from whether `wuwaterm-api` is **actively loading it** in
the container:

| `.env` `WUWATERM_API_KNOWLEDGE_DB_PATH` | Previous manifest `knowledge_database` | New manifest binds KB | Container read-only KB probe |
|---|---|---|---|
| Set to a path under `/app/data/...` or `data/...` | Absent, or same path | Yes (configured path) | Yes (`active: true`) |
| Set to a path under `/app/data/...` or `data/...` | Present with different path | Yes (configured path; path change logged) | Yes (`active: true`) |
| Unset | Present (e.g. auto-managed by an earlier full update) | Yes (recorded path) | No (`active: false`, API does not load KB) |
| Unset | Absent (even if a stray `data/knowledge.db` exists on disk) | No | No |
| Explicitly empty (`WUWATERM_API_KNOWLEDGE_DB_PATH=`) | Present or absent | No | No |

When a companion `knowledge.db` is bound:

- Before stopping `wuwaterm-api`, host-side admission verifies the file under
  `data/` using immutable read-only SQLite access (`sqlite_master` required KB
  table set, `kb_schema_version`, and `terms_db_revision` matching `terms.db`),
  compares `stat` before and after hashing, and rejects missing files, symlinks
  (`knowledge_database_symlink`), and `-wal`/`-shm`/`-journal` sidecars. Host
  SQLite does not run `PRAGMA integrity_check` on `knowledge.db` (so hosts whose
  system SQLite lacks the FTS5 `trigram` tokenizer do not falsely reject
  auto-managed bindings); full FTS5 `PRAGMA integrity_check` and
  `KnowledgeBaseReader` open run inside `wuwaterm-api` when `active: true`.
- The runtime transaction journal keeps `schema_version: 1` and adds an optional
  `knowledge_db` object (`path`, `sha256`, `stat`, `terms_db_revision`,
  `active`). Single-database hosts omit `knowledge_db` and keep the exact
  single-DB journal and manifest key sets.
- Both `terms.db` and the bound `knowledge.db` must remain byte- and
  stat-identical through build, stop, start, health checks, manifest/pointer
  publication, rollback, and `--recover-runtime`.
- Before stopping `wuwaterm-api`, and again after every container start or
  verification exit (forward start, immediate rollback, committed recovery, and
  uncommitted `--recover-runtime`, via `docker inspect` of `Config.Env`), the
  updater verifies that `WUWATERM_API_KNOWLEDGE_DB_PATH` still matches the
  journal's `active` flag and KB path. Mid-transaction `.env` drift fails closed
  with `knowledge_database_env_mismatch` — never publishing an unbound manifest
  and never certifying rollback or `old-verified` while a recreated container
  carries a mismatched KB environment (the transaction stays `unresolved` and
  quiesced until `.env` is restored and `--recover-runtime` is rerun).
- After starting the new container, the health check executes a read-only probe
  inside `wuwaterm-api` only when `active: true`, verifying container env path,
  file SHA-256, `PRAGMA integrity_check`, schema, `terms_db_revision`, and
  `KnowledgeBaseReader` open. On rollback or recovery, host-side `knowledge.db`
  identity is always re-verified, while the container KB probe runs only when
  the previous manifest also bound a `knowledge_database` section and
  `active: true` (older images may predate KB support).
- On a same-commit rerun, a historical manifest without `knowledge_database` is
  accepted without rewriting the immutable file (with a log note when KB is
  configured). If a same-commit manifest carries `knowledge_database` and the
  live file or `.env` binding no longer matches it, the updater refuses with
  `knowledge_database_drift` without touching running services.

This mode never runs the builder, refreshes source data, creates a candidate
database, promotes a database, migrates legacy state, or creates a new database
backup. It retains old image identities and the old pointer for recovery.
The new manifest records the unchanged database's actual hash and provenance
(and unchanged `knowledge_database` hash and `terms_db_revision` when bound);
its backup field explicitly denotes that no new database backup was created.
An already deployed identical commit is verified without rebuilding or replacing
its immutable image binding.
An existing local tag without an immutable manifest is rebuilt from the clean
reviewed checkout; a revision label alone is not proof of source provenance.

Full and runtime-only updates share one deployment lock. Runtime-only progress
is recorded durably before operations that may partially succeed. Success
requires `wuwaterm-api` to be running on the new image and pass its checks, and
the manifest and pointer to pass readback. An ordinary failure restores the
previous `wuwaterm-api` image and pointer. A recovery failure is reported as
unresolved; it is never described as a successful rollback.
Ordinary failures before the first service-stop attempt leave `wuwaterm-api`
running only after its database, pointer, manifest and runtime binding are
reverified unchanged. Partial stop failures still require rollback. A completed
rollback journal cannot be replayed over a later full deployment.

The current legacy updater and its Python write helpers refuse a component
deployment pointer or component transaction journal, including a completed,
malformed, or symlinked record. They also refuse an interrupted or unknown
component build attempt. Inspect component metadata without changing it with
`python3 scripts/component_runtime.py --root /path/to/deployment inspect`.
Component adoption, updates, builds and recovery are not yet enabled. Do not
delete a record or run an older raw updater to bypass this boundary.

Manifest CLI write commands require the same inherited FD 9 and confine their
write paths to the physical deployment root: the directory above `releases/`.
Its `verify` and
`verify-pointer` commands are lock-free and read-only; `verify` refuses a
SQLite database with journal sidecars rather than creating or changing them.

When an orchestration wrapper prepares the source, it must acquire that same
root's `.deployments/.deployment.lock` **before** admission, fetch or fast-forward,
and retain it through the updater's exit. Pass the locked open-file description
as FD 9 to each source-mutating child and the updater. The supported shell entry
validates an inherited FD 9 against the canonical root, regular-file type and
device/inode, preserves it without reopening, and still performs nonblocking
`flock`. Foreign or replaced descriptors are refused. With no inherited FD 9,
the updater opens and acquires its own lock as usual. Do not release the wrapper's
lock between source preparation and activation, or use a flag to skip locking.

After an interrupted runtime-only transaction, use the explicit recovery entry:

```bash
sh /opt/wuwaterm/releases/rN/deploy/vps-update.sh --recover-runtime
```

Recovery validates the saved transaction, trusted local tool/Compose binding,
old manifest and images, and unchanged database. It can handle stopped or
partially switched containers; it does not require network access or the latest
remote `main`. Keep the trusted release checkout that wrote the journal, and
the recovery images, intact; run recovery from that release, by that absolute
path. The path is what selects the release: the two recovery modes run from the
checkout their script was invoked from, not from `current`, which deliberately
stays on the release that is serving (see [Release layout](#release-layout)).
Normal deployment refuses an unresolved transaction until recovery succeeds;
that refusal is the Full/Runtime admission gate, not a statement about the
read-only `deploy/setup.sh --status` query, which reports what it can observe.
Uncatchable termination or host power loss is not an atomic Docker operation:
the durable record makes the unfinished transition explicit and recoverable.
A transaction that had already committed only needs its release link settled,
and recovery completes that from the recorded binding.

Recovery never restores or rewrites `terms.db`. If another process changed it,
or the journal/image binding cannot be trusted, stop and resolve that condition
before serving. Do not delete the journal, rewrite a manifest, or manually tag
another image merely to make a precondition pass.

### Retaining historical recovery source

If a later source tree removes these legacy tools, retain a source capsule for
each historical commit that may have an unfinished transaction. A core Python
wheel does not contain the deployment scripts. From a trusted local Git
repository containing the exact commit, create a capsule in a new directory:

```bash
python3 -I scripts/package_recovery_source.py --repository /path/to/repository \
  --source-commit <full-commit-sha> --output /path/to/new-capsule
```

The archive covers the complete tracked tree; the Git bundle contains the
selected commit and its reachable history. The manifest records the tree,
file blobs and modes, SHA-256 digests, supported recovery kinds and their
original tool fingerprints. An older runtime-only source can legitimately lack
the later full-recovery tool; its full fingerprint is absent. The packager
refuses protected deployment files in the tree or reachable history,
symlinks and unsupported Git tree entries. It does not read `.env`, deployment
state, ignored files, reflogs or unrelated refs. Preserve the capsule in trusted
storage: its manifest is an integrity record, not authority to recover an
arbitrary transaction. The trusted journal supplies the commit and tool hash.

Keep copies of `scripts/legacy_recovery.py`, `scripts/deployment_admission.py`
and `scripts/package_recovery_source.py` together outside the checkout before
retiring them from that tree. For an existing runtime schema 1 or full schema 2
journal, run the copied dispatcher with the real deployment root and the
matching capsule. Without `--recover` it performs read-only preflight:

```bash
python3 -I /path/to/tools/legacy_recovery.py --root /path/to/deployment \
  --capsule /path/to/capsule --kind runtime
```

Use `--kind full` for a full-data journal. After reviewing the preflight,
repeat the command with `--recover` to acquire the existing shared lock,
preserve the current clean source under `.deployments/legacy-source-return-*`,
restore the exact journal commit in this same checkout, and invoke its original
shell recovery entry. The selected journal kind must be supported by that exact
source and match its recorded fingerprint. The shared lock remains held by Git
while it writes the backup, imports objects or checks out source, even if the
dispatcher is killed. The dispatcher leaves the checkout detached at that
commit. The original recovery still decides whether the observed images,
database, pointers and other state permit recovery; the capsule does not waive
any of its checks. A dirty source tree, an overwrite of an untracked or ignored
file, an unsupported journal, or a mismatch refuses the operation.

The dispatcher checks for component metadata before taking the lock, again
under the lock and after the historical checkout. Older source retains its
original four-file tool fingerprint; source carrying the paired v2 marker
also fingerprints `deployment_admission.py`. Existing journals and capsules
are never rewritten to change their original fingerprint.

The return directory contains a bundle and `return.json` identifying the
previous commit and branch. Keep it until the source transition is settled.
Before returning to that source, verify the backup against the separately
recorded previous commit:

```bash
python3 -I /path/to/tools/package_recovery_source.py --verify \
  --source-commit <previous-full-commit-sha> --output /path/to/return-directory
```

Any subsequent source switch must hold the same deployment lock, preserve the
clean checkout and use a non-forced checkout in the same deployment root.
This manual recovery tool does not integrate or deploy a new topology.

This path activates reviewed runtime code; it does not prove a translation
provider is reliable or establish the cause of an earlier LLM failure.

## State Migration

Older deployments stored `chat_settings.json` and `channel_replies.json` in
`data/` beside `terms.db`. The current runtime keeps `terms.db` read-only under
`data/` and writes runtime state under `state/`.

A host's state is therefore spread over `.env`, `state/`, `state-api/` and —
only where `deploy/setup.sh --with-web` installed a workbench — `state-web/`.
`state-web/data/pool.sqlite3` is a SQLite database written by the Web process,
so it needs the same stop-or-online-backup treatment as `state-api/devices.db`.
The backup, restore and cross-host migration procedure that covers all four is
in [Backup And Restore](self-hosting.md#backup-and-restore).

For a normal live upgrade, run `deploy/vps-update.sh` from the current release:

```bash
sh /opt/wuwaterm/current/deploy/vps-update.sh
```

`WUWATERM_DEPLOY_ROOT` names the release to run from and defaults to
`/opt/wuwaterm/current`; `--recover-full` and `--recover-runtime` default to
the checkout the invoked script belongs to instead, because the release that
wrote the journal is not necessarily `current`. Before any stop the updater:

1. fetches `origin/main`, builds the next release when `current` is behind it
   (see [Release layout](#release-layout)), requires that release to be clean
   at `HEAD == origin/main`, and records the full source commit;
2. rebuilds the mutable local builder image from that exact clean checkout,
   then proves the builder container has none of the runtime secret variables;
3. refreshes source data, builds a unique candidate, and runs the strong DB
   verifier against that candidate; when `.env` sets
   `WUWATERM_API_KNOWLEDGE_DB_PATH` (under `/app/data/...` or `data/...`) or
   the key is unset in `.env` and `data/knowledge.db` already exists, it also
   builds and verifies a companion `data/candidates/knowledge.<id>.db` bound to
   that exact `data/candidates/terms.<id>.db` revision via
   `wuwaterm-builder build-kb --atomic` and `verify-kb` before stopping any
   container (explicitly setting `WUWATERM_API_KNOWLEDGE_DB_PATH=` in `.env`
   leaves companion management off even if a file remains on disk). Before
   building any candidate or taking backups, `scripts/full_update.py resolve-kb`
   also checks whether the previous manifest carries a `knowledge_database`
   section: if so, the file at its recorded path must still exist without
   symlinks/sidecars and match the recorded SHA-256 and `terms_db_revision`
   (even if `.env` explicitly disables KB), and `.env` must not point to a
   different KB path. Any mismatch fails immediately with
   `knowledge_database_drift` on stderr (keeping stdout empty) before creating
   candidates, backups, a full journal, or registering the rollback trap.
   `scripts/full_update.py prepare` repeats this consistency check after
   candidate builds and backups to catch mid-build KB drift: if `prepare`
   refuses, `wuwaterm-api` is never stopped or restarted and no full journal is
   written, while the candidate and backup files created earlier in that run are
   retained on disk (and the shell `EXIT` trap runs `rollback-clear`, which is a
   no-op without a journal). To recover from intentional in-place KB rebuild or
   path/disable changes before running a full update, either restore the
   `knowledge.db` matching the previous manifest, or deploy a **new commit**
   with `--runtime-only` first (binding the current `knowledge.db` or, with
   `WUWATERM_API_KNOWLEDGE_DB_PATH=`, publishing a manifest without
   `knowledge_database`) before running a full update on a subsequent commit;
4. builds an immutable `wuwaterm-runtime:<source-commit>` image and verifies its
   `org.opencontainers.image.revision` label.

It then snapshots the old database (and old companion `knowledge.db` when
active) and commit pointer, tags the old image for
rollback, stops the runtime, promotes the candidate (both `terms.db` and
companion `knowledge.db` together when active), validates/migrates state,
starts the exact validated image, verifies `/readyz` (and live `knowledge.db`
hash and `terms_db_revision` match against `terms.db` when active). Only after
readiness, companion verification, and running
image-ID checks pass does it create and read back
`.deployments/<source-commit>.json`, then atomically publish `.deploy_commit`;
`current` is switched and old releases are pruned after that.
The manifest contains source commit, image ref/ID/digest/revision, DB SHA-256,
DB source profile/commit/game/resource/changelist, deployment UTC, backup
path, and (when a companion knowledge base is active) an optional
`knowledge_database` block recording its `path`, `sha256`,
`terms_db_revision`, and `backup_path` under the same `schema_version`. It is
mode read-only and never overwritten with different content.
Re-running the same source commit is accepted only when its image and database
binding is byte-for-byte identical; a different rebuild must use a new source
commit instead of deleting or rewriting the historical manifest.

Any post-promotion state/start/smoke/manifest/pointer failure restores the old
DB (and old companion `knowledge.db`, or removes a newly promoted one when none
existed before), recreates the runtime from the tagged old image, and restores
or removes the commit pointer. Rollback image tags and manifests are retained.

`data/deployment-backups` keeps the newest five snapshots. A snapshot is the
files of one full deployment, all named by its deployment id
`<YYYYmmddTHHMMSSZ>-<pid>`: `terms.<id>.<sha256>.db` (the database it
replaced), `knowledge.<id>.<sha256>.db` (the companion knowledge database it
replaced, when active), `db-diff.<id>.json` and `<id>.deploy_commit` (the
pointer it replaced). After a full deployment has committed,
`deploy/backup-retention.sh` removes the files of every older snapshot, one
`backup retention: removed <path>` line each, and always keeps the snapshot
that deployment just wrote. Newest means the later time in the id, then the
larger pid as a number; file mtimes are never read. Only recognized snapshot
name forms (`terms.*.db`, `knowledge.*.db`, `devices.*.db`, `db-diff.*.json`,
`*.deploy_commit`) are ever removed: any other file, a symlink or a directory in
the target directory is left alone. A failed or rolled-back deployment prunes
nothing (its own snapshot stays until a later success pushes it out), and a
prune that fails warns without failing the deployment.

`state-api/backups` (`0700` directory, `0600` files, isolated from
`data/deployment-backups` and `/app/data`) stores independent SQLite WAL hot
backups of `state-api/devices.db` (`devices.<id>.<sha256>.db`) taken before
service switch in both full and `--runtime-only` deployments, and pruned to the
newest five snapshots by `deploy/backup-retention.sh` after commit. These
snapshots are audit/disaster-recovery copies only and are never restored during
deployment rollback. `--runtime-only` still writes no snapshot and prunes
nothing in `data/deployment-backups`.

Rolling back to the previous release needs the database as it was before the
deployment that made the current release. That is the snapshot that deployment
wrote, and its manifest `.deployments/<source-commit>.json` names it in
`backup_path`. When companion `knowledge.db` is enabled, restore
`knowledge_database.backup_path` alongside `backup_path` in the same stop
window (or remove a newly created `knowledge.db` when
`knowledge_database.backup_path` is `"none"`) so a manual rollback never leaves
a new `knowledge.db` paired with an old `terms.db`. It was the newest snapshot
when it was written, and only a later successful deployment prunes, which is
also the one that replaces the current release, so the snapshot a rollback
needs is always kept. The `backup_path` of an older manifest can name a
snapshot that has since been removed; nothing reads it for recovery.

### Interrupted full updates

A full update mutates the database, the surfaces it starts and the pointer,
so the updater durably records the transaction BEFORE the first
serving-binding mutation. The record at `.deployments/.full-transaction.json`
(schema-versioned, mode 0600, written atomically with fsync) binds:

- the old and new database SHA-256 preimages, the backup path, and the
  backup hash recorded in its filename;
- when companion `knowledge.db` is active, an optional `knowledge_db` block
  recording its host-relative path, old and new SHA-256 preimages, backup path
  (or `"none"` when none existed before), candidate path
  (`data/candidates/knowledge.<id>.db`), and bound `terms_db_revision`;
- the old commit pointer and its immutable manifest;
- each serving surface's observed image id, reference and running state,
  plus the per-surface rollback tags created for this transaction;
- the target image ref/id/digest/revision after the image was verified;
- a fingerprint over the deployment shell, compose file, manifest helper and
  recovery module, so a journal written by different tool code is not
  actionable by this code.

An ordinary failure still rolls back in-process through the EXIT trap. An
uncatchable termination (SIGKILL, host power loss) inside the window leaves
that durable record behind; the phase marker alone is never proof of the
outcome. While ANY full-transaction record exists — in any shape, including
one whose marker says `committed` — every deployment mode refuses admission:

```bash
sh deploy/vps-update.sh            # refused: a transaction journal requires recovery
sh deploy/vps-update.sh --runtime-only   # refused likewise
```

Recovery runs from the release that wrote the journal, which is not
necessarily `current`. Invoke that release's own script by its absolute path:
the path is the binding, so the command needs no environment and works in a
fresh shell. The explicit recovery entry classifies the host by what is
actually observed — pointer, live database hash (plus companion `knowledge.db`
hash and `terms_db_revision` when the journal carries `knowledge_db`),
manifest, and both
containers' image ids/references/running states — never by the journal's phase
marker alone:

```bash
sh /opt/wuwaterm/releases/rN/deploy/vps-update.sh --recover-full
```

- Observed NEW binding complete (pointer, database, optional companion
  `knowledge.db` hash and `terms_db_revision` when recorded in `knowledge_db`,
  manifest, and every
  surface in the state this transaction recorded for it: a running one on the
  target image id and reference, a stopped one still stopped and carrying that
  binding, an absent one still absent): the transaction is confirmed and the
  record is cleared. No container is stopped and nothing is restored. A host
  that retired the in-Core bot therefore confirms the release it published
  instead of keeping a journal that only a manual recovery could clear.
- Observed OLD binding: the recorded previous binding is restored — known
  surfaces are quiesced and verified stopped first, the recorded backup is
  re-hashed before any copy and re-verified after promotion (restoring both
  `terms.db` and companion `knowledge.db` together when `knowledge_db` is
  present, or removing a newly promoted `knowledge.db` when its recorded
  `old_sha256` was null), only surfaces
  that were recorded running come back, each on its own recorded image,
  and the old binding is verified from observation before the record is
  cleared.
- Same-source identical-binding redeploys can have equal old/new pointers.
  A complete observed new binding is confirmed without restarting services;
  a known incomplete binding can return to the recorded old state only through
  the same full admissibility preflight. Pointer equality alone never decides
  that recovery succeeded. Unobservable/unsafe states still refuse.
- Anything else — unknown pointer, unknown live database or companion
  `knowledge.db`, a distinct new pointer with
  old or missing services, missing or modified backup (for either database),
  unconfined recorded
  paths, schema/type drift, tool fingerprint mismatch — is reported
  unresolved, changes nothing further, and KEEPS the record, so recovery is
  reentrant. A missing live database is restored from the recorded verified
  backup; a first deploy (no recorded old binding) restores the recorded
  absence and starts nothing.

Recovery also settles the release link, because a committed transaction and
`current` are one binding. The normal path switches `current` after the
transaction committed, so a kill between those two steps leaves a host whose
pointer, database and surfaces already run the new deployment while `current`
still names the release that was serving. The recovery tool therefore reports
which side this run actually settled — `old-verified`, `new-verified`, or
`no-journal` when the full entry found no record — on one line of stdout, and
only after it verified a binding and finished the record; the human log of the
same run goes to stderr. That line is what the entry settles from, with its own
reads of the pointer and of every release checkout. An exit status never
selects a release: a recovery that exits 0 says nothing about which commit the
link should name.

A link that is already the source of the settled commit — that release's
marker and its HEAD are the commit, from a clean tree — needs no move and is
left alone, and saying so needs no published binding: a rollback may
legitimately restore surfaces that carried different old images, which the
single-image prover cannot re-express. Moving needs the published binding
re-proven from observation (pointer, the manifest that must match it, the live
database hash, every present surface), the proven commit being the settled one,
and this checkout being its source. Only a `new-verified` or `no-journal`
settlement moves: an `old-verified` restore puts back the binding the host
already had, which authorizes nothing about the candidate — a retry of the
deployed commit records that commit as both sides — so a link that does not
name the restored commit stays where it was and the refusal names the entry
that settles it from the published binding. A commit this release does not
carry while another release does refuses and names that release, never
`--recover-runtime`, which a second run cannot settle. A pointer naming a
commit no release's source carries — a host migrated from the in-place
checkout records its own HEAD as the release's commit — is reported as the
binding that was restored with nothing to switch to. Every read the settlement
needs that fails — the record, the pointer, a release's marker, its HEAD or its
`git status` — refuses instead of counting as "nothing deployed", "no carrier"
or "clean". Repeating the command after it succeeded changes nothing, and that
no-op says only what it verified: no transaction is pending and the link needs
no adjustment.

Before any of that, recovery establishes an admissibility preflight that
mutates nothing: every journal-referenced path (backup, old manifest) is
confined and consistent with the recorded preimage; every observed surface
must be one of this transaction's known identities — the recorded old
binding, the per-surface rollback binding, or the target binding, in any
running state, with absence only when the daemon positively proves it; and
every recorded rollback reference must resolve to the exact per-surface old
image id recorded for it, re-resolved immediately before use; drift observed
at either check blocks execution. The check and the Docker operation are not
atomic with manual changes outside the deployment lock. An inspection that cannot positively
prove absence (daemon, transport, permission, or malformed output) makes
the host unobservable: recovery refuses, the database does not move, and
the record is kept. The shell's EXIT rollback restores the database through
the same verified restoration as explicit recovery (`restore-db`): the
backup and the copied bytes are hashed BEFORE the live file can be
replaced, so a backup modified after preparation leaves the known live
database untouched.

The EXIT-trap rollback drops the record only through the same observed
old-binding verification, so a rollback that cannot prove its outcome keeps
the record instead of certifying it. Stopped and absent are distinct object
states: explicit recovery recreates a recorded stopped service on its verified
old image without starting it, or removes only a known stopped replacement when
no old object existed (without force or volume removal). Final verification
checks presence, image, reference and running state; an unresolved object keeps
the journal even after an ordinary EXIT rollback. The old manifest is verified
with its own recorded image ID, not an arbitrary first service when images differ.
Recovery never rewrites an unknown database, never starts a surface that was not
recorded running, and never deletes an unconfined journal-referenced file.
Keep the recorded backup,
the old manifests and the rollback image tags until recovery has completed.

Like the runtime-only record, this machinery is exercised against isolated
fake-docker harnesses with real durable file operations and a real
process-group SIGKILL at the promotion window; it is not a claim about real
host power-loss behaviour.

For a historical (`v0.16.0` and earlier) state-only migration of the retired
inline `wuwaterm-bot` using an existing `terms.db`, that pre-retirement release
performed a validated, atomic one-time migration during startup (Core no longer
ships the `wuwaterm` service; roll back to `v0.16.0` if migrating a pre-`state/`
inline bot before moving those files into standalone `WuwaTerm-Telegram`):

```bash
# Historical v0.16.0 procedure only (Core main no longer defines service wuwaterm):
cd /opt/wuwaterm/current
export WUWATERM_STATE_ROOT=/opt/wuwaterm
docker compose -f deploy/docker-compose.yml stop wuwaterm
mkdir -p "$WUWATERM_STATE_ROOT/state"
docker compose -f deploy/docker-compose.yml up -d --build wuwaterm
```

Do not manually copy these files while the old bot is running. Do not delete or
pre-create `state/*.json`: an existing target is deliberately never overwritten.

On that historical `v0.16.0` path, if the existing `.env` explicitly set either
state file path to the old data directory, those lines were removed or updated to:

```bash
WUWATERM_SETTINGS_PATH=state/chat_settings.json
WUWATERM_CHANNEL_REPLY_INDEX_PATH=state/channel_replies.json
```

In `v0.16.0` and earlier, the legacy `wuwaterm` Compose service also overrode
these paths to `/app/state/...` so an old `.env` could not make the read-only
runtime write under `/app/data`. That startup path performed the one-time copy
when `WUWATERM_STATE_DIR` was set, the new file was missing, and the legacy
DB-adjacent file existed, without overwriting an existing file in `state/`.

## Deployment Smoke (Historical Inline Bot / Standalone Telegram)

`scripts/deploy_smoke.py` is a Telegram Bot API reachability check (`getMe`,
and one diagnostic message when `TELEGRAM_TEST_CHAT_ID` is set, without
printing the token or chat id). Because the inline Telegram bot has been
retired from Core after `v0.16.0`, Core API deployments verify `/readyz`
instead; see [Validation](validation.md) for live smoke caveats.

## Traceability Readback

After a deployment, read the pointer and its immutable manifest together:

```bash
cd /opt/wuwaterm
export WUWATERM_STATE_ROOT=/opt/wuwaterm
cat .deploy_commit
python3 -m json.tool ".deployments/$(cat .deploy_commit).json"
docker inspect --format '{{.Image}}' wuwaterm-api
sha256sum data/terms.db
# When companion knowledge.db is enabled:
# sha256sum data/knowledge.db
docker compose -f current/deploy/docker-compose.yml exec -T wuwaterm-api \
  python -c "import os, urllib.request; port = os.environ.get('WUWATERM_API_PORT', '8788'); print(urllib.request.urlopen('http://127.0.0.1:' + port + '/readyz', timeout=10).status)"
```

The pointer must equal the intended source SHA exactly; the running
`wuwaterm-api` image ID and the DB hash (plus `knowledge_database` hash and
`terms_db_revision` when bound) must match the manifest, and the health
check must print `200`. These are runtime evidence only when read
from the actual VPS after deployment. Local tests and failure injection are
offline/deployment validation, not proof that production changed.
