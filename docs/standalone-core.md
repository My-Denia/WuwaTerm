# Standalone Core

WuwaTerm publishes two independent things you can run yourself. Pick by what
you need:

| You want | Download |
| --- | --- |
| The local browser page, the CLI, or Core for a desktop client, on one machine | `wuwaterm-core-<version>-windows-x64.zip` or `wuwaterm-core-<version>-linux-x64.tar.gz` |
| The whole server on a host: HTTP API, Web workbench, Telegram bridge, Docker Compose, upgrades | `wuwaterm-selfhost-<version>.tar.gz`; start at [Self-Hosting](self-hosting.md) |

The Core bundle is a frozen program (`wuwaterm-core`, or `wuwaterm-core.exe` on
Windows). It carries no game data and no dictionary: you supply both. From the
release that ships this page it also carries the official WuwaTerm-Web static
build under `web/`; in **v0.29.1 and earlier** the bundle is the program only,
so the browser page there needs `--web-dir` with a WuwaTerm-Web build. The same
executable is the CLI, the HTTP service, the desktop-managed runtime and the
local workbench, so one download covers all four. The selfhost package is an
installer input set for the server, not a dictionary either.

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

In the examples below, PowerShell users can run
`.\wuwaterm-core\wuwaterm-core.exe` in place of `./wuwaterm-core/wuwaterm-core`.
Enter multiline Bash commands on one line without the trailing backslashes.

The archive's `core-manifest.json` records the version, source commit,
platform, entrypoint and the API/data contract of that build. `self-check`
verifies the native kernel, TLS, bundled resources and app assembly offline.

## Start the local workbench

Unpack the archive, enter the directory it made, and run the executable with no
arguments:

Linux:

```bash
tar -xzf wuwaterm-core-<version>-linux-x64.tar.gz
cd wuwaterm-core
./wuwaterm-core
```

Windows (PowerShell):

```powershell
Expand-Archive .\wuwaterm-core-<version>-windows-x64.zip -DestinationPath .
cd .\wuwaterm-core
.\wuwaterm-core.exe
```

The terminal prints a one-time launch link, the reusable root address, the port
and how to stop it:

```
Workbench: http://127.0.0.1:8788/_workbench/launch/<one-time-code>
Root:      http://127.0.0.1:8788/
Port:      8788
Press Ctrl+C to stop the workbench.
```

Open the launch link (Ctrl+Click in most terminals). It sets a same-origin
`HttpOnly` session cookie and redirects to the page; the code is single use,
and stopping the workbench ends the session. After that first open, the root
address works while the browser keeps the cookie. A browser without the cookie
is told to restart the workbench for a new link.

On the page:

- **First run: initialize the dictionary.** The data directory starts empty, so
  the page reports the dictionary as unready and offers to initialize it. That
  downloads the pinned public game data and builds the dictionary; it needs
  network access. Once it finishes, lookups, reviews and the rest of the page
  work.
- **Model settings.** The local Core panel on the page configures the
  OpenAI-compatible endpoint, the model name and the key for free-text
  translation. Exact dictionary hits never call the model, so the page is
  useful before a model is configured.

The dictionary lives in the user's data directory, not the unpacked folder:
`%LOCALAPPDATA%\WuwaTerm\core-data` on Windows and
`${XDG_DATA_HOME:-~/.local/share}/wuwaterm/core-data` elsewhere. Pass
`--data-dir <dir>` to keep it somewhere else, for example on a larger disk.

The workbench binds loopback only. `--port` chooses a port (`0` asks the
operating system); the default port moves to a free one when it is taken and
says so, while a port you asked for fails instead of moving. `--open-browser`
opens the link for you. Stop it with Ctrl+C.

The browser session may read the data status and may update, cancel or
configure the model. Everything else in `/v1` keeps its normal contract. The
page cannot shut the process down, import an arbitrary path, choose a download
source or pass a cleanup list; those stay operator operations of the managed
runtime below.

## Use it as a CLI

The same executable is the command line, and these commands never start the
Web page.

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
server deployment, and it never starts the Web page or a browser.

## Data licence

The MIT license covers this project's source code only. Wuthering Waves game
data and in-game terminology belong to Kuro Games; the dictionary is built on
your machine from the public pinned source, as described in
[Data Refresh](data-refresh.md).
