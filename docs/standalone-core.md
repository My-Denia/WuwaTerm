# Standalone Core

WuwaTerm publishes two independent things you can run yourself. Pick by what
you need:

| You want | Download |
| --- | --- |
| One program that builds a dictionary, looks up terms, or runs Core for a desktop client | `wuwaterm-core-<version>-windows-x64.zip` or `wuwaterm-core-<version>-linux-x64.tar.gz` |
| The whole server on a host: HTTP API, Web workbench, Telegram bridge, Docker Compose, upgrades | `wuwaterm-selfhost-<version>.tar.gz`; start at [Self-Hosting](self-hosting.md) |

The Core bundle is a frozen program (`wuwaterm-core`, or `wuwaterm-core.exe` on
Windows). It carries no game data and no dictionary: you supply both. The
selfhost package is an installer input set for the server, not a dictionary
either.

## Download and verify

Take the archive for your platform and `SHA256SUMS` from the release page.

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

To run the HTTP service (loopback `127.0.0.1:8788`, reading `data/terms.db` by
default):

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
server deployment.

## Data licence

The MIT license covers this project's source code only. Wuthering Waves game
data and in-game terminology belong to Kuro Games; the dictionary is built on
your machine from the public pinned source, as described in
[Data Refresh](data-refresh.md).
