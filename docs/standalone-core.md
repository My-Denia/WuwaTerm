# Standalone Core

WuwaTerm publishes two independent things you can run yourself. Pick by what
you need:

| You want | Download |
| --- | --- |
| One program that builds a dictionary, looks up terms, runs Core for a desktop client, or hosts the local browser workbench | `wuwaterm-core-<version>-windows-x64.zip` or `wuwaterm-core-<version>-linux-x64.tar.gz` |
| The whole server on a host: HTTP API, Web workbench, Telegram bridge, Docker Compose, upgrades | `wuwaterm-selfhost-<version>.tar.gz`; start at [Self-Hosting](self-hosting.md) |

The Core bundle is a frozen program (`wuwaterm-core`, or `wuwaterm-core.exe` on
Windows). It carries no game data and no dictionary: you supply both. The
selfhost package is an installer input set for the server, not a dictionary
either.

## Download and verify

Download the archive for your platform and `SHA256SUMS` from
[Releases](https://github.com/My-Denia/WuwaTerm/releases). Replace
`<version>` with the release number without the leading `v`.

Linux:

```bash
sha256sum -c SHA256SUMS --ignore-missing
tar -xzf wuwaterm-core-<version>-linux-x64.tar.gz
./wuwaterm-core/wuwaterm-core version
```

Windows (PowerShell):

```powershell
# the digest in SHA256SUMS must equal the downloaded file's hash
Select-String wuwaterm-core-<version>-windows-x64.zip .\SHA256SUMS
Get-FileHash .\wuwaterm-core-<version>-windows-x64.zip -Algorithm SHA256
Expand-Archive .\wuwaterm-core-<version>-windows-x64.zip -DestinationPath .
.\wuwaterm-core\wuwaterm-core.exe version
```

In the remaining examples, PowerShell users can run
`.\wuwaterm-core\wuwaterm-core.exe` in place of `./wuwaterm-core/wuwaterm-core`.
Enter multiline Bash commands on one line without the trailing backslashes.

The archive's `core-manifest.json` records the version, source commit,
platform, entrypoint and the API/data contract of that build. `self-check`
verifies the native kernel, TLS, bundled resources and app assembly offline.

## Prepare data

The pinned public game data is not redistributed here. Fetch it once (this step
needs `git` on `PATH`), then build the dictionary:

```bash
./wuwaterm-core/wuwaterm-core refresh-data --dest ./wutheringdata
./wuwaterm-core/wuwaterm-core build-db --data-dir ./wutheringdata --db ./data/terms.db --atomic
# optional companion knowledge base
./wuwaterm-core/wuwaterm-core build-kb --data-dir ./wutheringdata \
  --db ./data/knowledge.db --terms-db ./data/terms.db --atomic
```

If you already have a `terms.db` (built on another machine, for example), skip
the build and point the commands below at it.

## Use

```bash
./wuwaterm-core/wuwaterm-core lookup 今汐 --db ./data/terms.db
./wuwaterm-core/wuwaterm-core counts --db ./data/terms.db
```

An exact dictionary hit returns the official string without a model. Free-text
translation (`sentence`) calls an OpenAI-compatible endpoint when one is
configured; see [Privacy and LLM](privacy-and-llm.md).

## HTTP service

For a new multi-device installation, follow [Self-Hosting](self-hosting.md)
to issue a device token with `wuwaterm-api device issue`. The standalone
executable has no `device` command. Starting it with an empty device store
allows health probes, but requests for dictionary and translation services
return HTTP 401 until a registered device supplies its token.

If you already have a provisioned device store, run the following from the
directory containing `state-api/devices.db` and `data/terms.db`. The default
address is `127.0.0.1:8788`.

```bash
./wuwaterm-core/wuwaterm-core serve
```

The full settings list is in [Self-Hosting](self-hosting.md).

## Local workbench

The same executable can host the browser workbench for one person on one
machine. From the unpacked directory, run it with no arguments (or name the
command):

```bash
./wuwaterm-core/wuwaterm-core
# the same as
./wuwaterm-core/wuwaterm-core workbench
```

It serves the static WuwaTerm-Web build at the root and the `/v1` API beside
it, on loopback only, and prints a one-time launch link, the reusable root
address, the port and how to stop it once it is listening:

```
Workbench: http://127.0.0.1:8788/_workbench/launch/<one-time-code>
Root:      http://127.0.0.1:8788/
Port:      8788
Press Ctrl+C to stop the workbench.
```

Open the launch link once: it sets a same-origin `HttpOnly` session cookie and
redirects to the workbench. The code is single use, and the session lives only
in that process, so stopping the workbench ends it. After the first open, the
browser can go back to the root address as long as it keeps the cookie; a
browser without one is told to restart the workbench for a new link.

The page is the official WuwaTerm-Web static build, served as-is and never
copied into Core; no Node is needed. `--web-dir` points at a build for local
integration (by default `web/` beside a frozen executable, or `./web`). The
workbench binds loopback only. `--port` chooses a port (`0` asks the operating
system); the default port moves to a free one when it is taken and says so,
while a port you asked for fails instead of moving. `--open-browser` opens the
link for you. `--data-dir` holds the revisions and defaults to the user's data
directory, not the working directory: `%LOCALAPPDATA%\WuwaTerm\core-data` on
Windows and `${XDG_DATA_HOME:-~/.local/share}/wuwaterm/core-data` elsewhere, so
starting the bundle from another folder or a read-only one still finds the
same dictionary. An empty dictionary is a valid first run: the page starts,
the status reports `unready`, and a data update fills it.

The browser session may read the data status and may update, cancel or
configure the model. Everything else in `/v1` keeps its normal contract. The
page cannot shut the process down, import an arbitrary path, choose a download
source or pass a cleanup list; those stay operator operations of the managed
runtime below.

## Web workbench updates

The static Web build is versioned separately from Core. A Core bundle ships
one build beside its executable, and you can install published builds without
replacing Core or your dictionary:

```bash
./wuwaterm-core/wuwaterm-core web status
./wuwaterm-core/wuwaterm-core web check
./wuwaterm-core/wuwaterm-core web update
./wuwaterm-core/wuwaterm-core web select 0.19.0
./wuwaterm-core/wuwaterm-core web restore
```

`status` shows the built-in version, the selected version, every installed
version and which build a start would actually serve. `check` looks for a
newer release without downloading its archive, `update` installs and selects
the nearest one, `select` switches to an already installed version, and
`restore` goes back to the built-in build. `status`, `check` and `update`
accept `--json` and `--web-dir`; `--web-dir` names the built-in tree (default:
`web/` beside a frozen executable, or `./web` in a source checkout).

Installed builds and the selection live in the user's data directory, beside
Core's dictionary state and independent of both it and the executable:
`%LOCALAPPDATA%\WuwaTerm` on Windows and
`${XDG_DATA_HOME:-~/.local/share}/wuwaterm` elsewhere, holding
`web-versions/<version>/`, the atomic `web-selection.json` pointer and a
writer lock.

A start never uses the network. An explicit `--web-dir` wins and keeps its
original entry check. Otherwise the selected build is used only when it is
complete, speaks this Core's protocol, and is not older than the built-in
one; a missing or incompatible selection prints one note and falls back to
the built-in build. The workbench prints the version and source it serves
(`Web: 0.19.0 (installed)`). Nothing changes a running workbench: the
process serves the files it opened, and a selection takes effect on the next
start.

`web check` and `web update` read only the stable `web-v*` releases of
[My-Denia/WuwaTerm](https://github.com/My-Denia/WuwaTerm) and pick the
nearest version numerically above the built-in or selected one, so an update
never downgrades. An already installed compatible version is selected rather
than downloaded again. One command reads at most 3 release pages, probes at
most 8 releases, and downloads at most 320 MiB in total; one archive is at
most 128 MiB and may unpack to at most 20,000 files and 512 MiB. A GitHub
rate limit is reported as such, and every request and redirect must stay on
HTTPS GitHub or its release asset hosts.

A release is accepted only when its `web-release-manifest.json` `workbench`
record (fixed `wuwaterm-web-workbench-v<version>.tar.gz` name, `size`,
`sha256`) agrees with `SHA256SUMS` and with the downloaded bytes, and the
archive's root `workbench.json` states `format: wuwaterm-workbench-v1`, the
same `version`, `api_version: v1` and `local_control_version: local-v1` (an
optional `platform` may only be `selfhost`). The archive must hold
`index.html` and a WASM kernel, and is refused for links, escaping paths,
names that collide after case or normalization folding, or content beyond
the limits above. Old versions are kept: an update never deletes a build that
may be in use and never unpacks over an existing version directory.

The built-in build's version comes from its own `workbench.json`; a source
checkout without one reports `unknown`. An unknown built-in version cannot
refuse a selected build as a downgrade, so a valid selection is used; known
versions always start the newer one.

## Managed mode

A desktop client does not run the commands above. It starts Core as a child
process, gives it a data directory and a session token on stdin, and manages
the dictionary over `/v1/local/*`:

```bash
./wuwaterm-core/wuwaterm-core serve --local-managed --data-dir ./core-data --auth-stdin
```

Managed mode keeps revisions under `core-data/revisions/` behind one
`active.json` pointer, so an update or an imported database is published
atomically, and it binds loopback only. It is not a replacement for the
server deployment.

## Data licence

The MIT license covers this project's source code only. Wuthering Waves game
data and in-game terminology belong to Kuro Games; the dictionary is built on
your machine from the public pinned source, as described in
[Data Refresh](data-refresh.md).
