# WuwaTerm Web

The public WuwaTerm workbench: official-term lookup, term-locked translation,
review of existing translations, and resumable local manuscripts. The browser
uses a same-origin proxy; authoritative terminology and translation logic remain
in the [Python backend](https://github.com/My-Denia/WuwaTerm).

Public beta: <https://wuwaterm.denia-official.chatgpt.site>. This is a shared,
best-effort pool with no SLA or per-visitor fairness guarantee.

The same workbench can also run privately on your own host with a configured
Core API and an authenticated HTTPS reverse proxy. See the
[self-hosting guide](docs/self-hosting.md) for the standalone and Docker paths.

For local use, `npm run build:local` emits a standalone static tree in
`dist-local/`. Serve it at the root of a compatible local Core and open the
one-time launch link printed by Core. Core sets an HttpOnly session and redirects
to `/`. The workbench uses same-origin `/v1` routes without a Web proxy or shared
pool. Initialize the pinned dictionary on first use. Model settings last until
Core exits. Save the manuscript JSON and export confirmed translation
memory separately before closing the tab. The static build does not package Core.

For a bilingual import, open **Review pairs** to compare paragraphs.
Confirm the order once if it matches. Otherwise select passages on each
side and choose **Pair as one**. **Unlink** preserves the text.
**Queue for translation** marks work for later. **Skip selection** keeps
the passage out of the queue. These choices survive a save and reopen in
clients that read [v8 state version 3](contracts/manuscript-v8/SPEC.md).
The workbench opens v1–v7 files for migration and saves only v8. Keep
the original file if you need to open it with an older client.

The workbench cannot confirm the download reached disk. By default no manuscript
data is written to browser storage, so refreshing or closing discards the page;
link departures ask first when work cannot be restored from the imported
manuscript, and Back, Forward and reload use the browser's own warning.
Cancelling leaves the current manuscript, decisions and reports in place. You can opt in to **Auto-save draft in this browser** (off by default) in
manuscript mode to keep the same manuscript payload (including
character profiles and adopted translations in the manuscript, never standalone
My terms or Translation memory) in this browser's IndexedDB only; it saves about
1 second after pausing and every 5 seconds while typing continuously, is never
uploaded, and turning the switch off clears all stored drafts immediately
(“Clear local draft” deletes this tab's draft and unrecovered drafts without
deleting other open tabs' drafts; clearing the manuscript deletes this tab's
draft). A draft larger than 44 MiB leaves the previous copy intact. If browser
storage is full, free space and choose **Retry saving draft**.
Once the current manuscript is saved locally, leaving no longer prompts
for that manuscript, though an abrupt close or crash can still lose up to about
5 seconds of recent edits and browser storage can still be cleared by private
mode or site data cleanup. See the
[privacy boundary](docs/privacy-and-llm.md) and [product guide](docs/sites.md).

[Web 1.1.16](https://github.com/My-Denia/WuwaTerm/releases/tag/web-v1.1.16)
uses the [Rust WASM kernel](../crates/README.md#personal-translation-memory)
for translation memory. Public and static local workbenches keep confirmed
entries in page memory. Export `wuwaterm-tm-v1` JSON to keep them across
reloads. The [self-hosted Node service](docs/self-hosting.md) stores entries
in `tm.sqlite3` beside the quota database and uses the same kernel for
validation and export. Keep `public/wasm/` with the matching bundle.

**Send personal references** is off by default. When the backend supports
`user-memory-context-v1` and translation context, you can enable it to send
matching My terms entries and notes and up to three similar confirmed translations
per segment to the connected backend and model. This site remembers the choice
in browser local storage. Turning it off takes effect on the next request.
Document anchors follow the manuscript context setting independently.

In manuscript mode the bar below the editors shows file and local draft
status together. When highlights are present, open the four-colour key in
the toolbar for their meanings. Both editors share 50 undo steps across
text edits, review decisions and file replacements. Replacing a file keeps
its Rust journal while earlier edits remain reachable. The latest protected
checkpoint can still restore the previous file after those steps expire.
Leaving the workspace releases the sessions.

## Development and verification

Verification runs on CI. Push a branch and open a pull request (a draft is
enough): `Web CI` starts on every pull request and on pushes to `main`, and a
push to another branch alone starts nothing. Its `web` job runs, with Node 24
and npm 11.21.3:

```sh
npm ci --no-audit
npm test
npm run typecheck
npm run lint
npm run build
npm run verify:no-client-secret
npm run test:built
npx playwright install chromium
WUWATERM_BROWSER_BUILT=1 npm run test:browser
```

and then the self-host bundle build and the `/private` standalone smoke. To
reproduce a failed run of those two CI steps, the build needs the path prefix
and the smoke needs a state directory:

```sh
NEXT_PUBLIC_WUWATERM_BASE_PATH=/private npm run build:selfhost
TASK_STATE_ROOT="$(mktemp -d)" node tests/helpers/private-standalone-smoke.mjs /private
```

To reproduce one failing test, run its file, for example
`node --test tests/dictionary-labels.test.mjs`; put
`--test-name-pattern='<name>'` before the file to run only the tests whose name
matches that regular expression. The commands above are the reference for
reproducing a red CI job.

The `Web dependency audit` workflow runs `npm audit --json` for Dependabot pull
requests, the weekly schedule and manual runs (a manual `Web CI` run calls the
same workflow), where any advisory in the whole tree is red. Only a Dependabot
pull request that touches a Web dependency input gets that whole-tree run: the
workflow is path-filtered to the dependency files. Ordinary dependency pull
requests and `main` pushes gate the production tree (`npm audit --omit=dev
--json`) on critical and high advisories and print the whole tree. Both commands
can also be run locally when updating dependencies.
`npm run dev` starts local development. Tests use synthetic upstream responses
and local D1 storage;
they do not consume production quota. Details and limits of the evidence are in
[tests/README.md](tests/README.md).

## Backend compatibility and delivery

[contracts/backend-ref.txt](contracts/backend-ref.txt) pins the producer checked
by CI. The contract job checks real Python `/v1/meta` responses through this
repository's BFF and compares dictionary label keys and desktop Chinese labels.
[Web CI](../.github/workflows/web.yml) runs it for
[changes that affect the contract](../.github/scripts/web-classify-ci-changes.mjs).
To reproduce it from `web/` on Linux, use Node 24, `jq` and a fresh Python 3.12
environment. The Windows checkout pins its own Core wheels. If its Core
commit differs from the Web pin, the Web backend also needs Rust and Cargo
to build its native Python extension. This step is separate from the
prebuilt browser WASM module.

```sh
git clone https://github.com/My-Denia/WuwaTerm.git /path/to/backend
git -C /path/to/backend checkout --detach "$(cat contracts/backend-ref.txt)"
git clone https://github.com/My-Denia/WuwaTerm-Windows.git /path/to/windows
git -C /path/to/windows checkout --detach "$(cat contracts/windows-ref.txt)"
work=$(mktemp -d)
(cd /path/to/windows && python scripts/core_lock.py download --platform manylinux --dest "$work/wheels")
backend=$(cat contracts/backend-ref.txt)
if [ "$(jq -r .source_commit /path/to/windows/core-lock.json)" = "$backend" ]; then
  python -m pip install --no-deps "$work"/wheels/wuwaterm_text_kernel-*.whl
else
  python -m venv "$work/windows"
  export WUWATERM_WINDOWS_PYTHON="$work/windows/bin/python"
  "$WUWATERM_WINDOWS_PYTHON" -m pip install --no-deps "$work"/wheels/*.whl
  python -m pip install maturin==1.16.0
  WUWATERM_KERNEL_SOURCE_COMMIT="$backend" maturin build --locked --release \
    --manifest-path /path/to/backend/crates/wuwaterm-text-kernel-py/Cargo.toml \
    --interpreter python --out "$work/native"
  python -m pip install --no-deps "$work"/native/*.whl
fi
python -m pip install -e '/path/to/backend[dev]'
WUWATERM_BACKEND_ROOT=/path/to/backend WUWATERM_WINDOWS_ROOT=/path/to/windows npm run test:contract
cd /path/to/backend
WUWATERM_WEB_ROOT=/path/to/web python -m pytest -m cross_component tests/test_meta_site_contract.py
```

`test:contract` requires each folder to be a repository root. The Windows folder
must have the commit named in `contracts/windows-ref.txt` checked out, with its
sources unmodified. The backend folder must have an unmodified `src/`; CI uses
the commit in `contracts/backend-ref.txt`, and the test does not compare the
backend commit with that file, so a Core candidate commit also works.

The backend checkout needs its documented Python development dependencies. The
contract job also starts that checkout's own `POST /v1/reviews` on a loopback
socket and sends `dense-128`/`reason-v1` requests through this repository's BFF,
including one body above 32 KiB, so it needs an interpreter that can import the
backend; the suite takes the checkout's `.venv` or `python3`, and
`WUWATERM_CORE_PYTHON` names another one.
The BFF keeps the response fields it reads and drops the rest, so an added `/v1`
response field needs no Web change. Removing, renaming or retyping a field the
Web reads, or adding an enum value it validates, still needs coordinated
consumer and producer PRs.
See [cross-repository delivery](docs/cross-repository-delivery.md).

Work remains coordinated through the existing WuwaTerm Project and its
[unified GitHub entry](https://github.com/users/My-Denia/projects/1). Do not
create a parallel authoritative backlog. The Core repository owns authoritative
translation, terminology review, HTTP API, dictionary construction/validation
and common deployment/recovery tools. [Telegram](https://github.com/My-Denia/WuwaTerm-Telegram)
and [Windows](https://github.com/My-Denia/WuwaTerm-Windows) own their product
source and delivery, reusing the pinned Core package and protected HTTP API
respectively. Public and self-hosted Web use this same workbench; Sites is its
hosting target. Repository and release status is recorded separately from
production adoption.

## Releasing the Web workbench

Web releases are prepared in this workspace with the **Web release** workflow
in the WuwaTerm Core repository (`.github/workflows/web-release.yml`). A
read-only candidate run builds the root and prefix self-host bundles plus the
static workbench from a full Web CI run of the dispatch commit, and a publish
run promotes that verified candidate to an existing `web-v*` tag without
rebuilding. An Actions artifact is not a release, and the version in
`package.json` is only prepared by a version bump.

See the Core repository's [Web product releases](../docs/web-release.md) for
the candidate and publish inputs, the release assets and their verification,
and the [self-hosting guide](docs/self-hosting.md) for bundle contents and
startup. See [current releases and Sites deployment](../docs/products.md).

`My-Denia/WuwaTerm-Web` keeps its history, the 0.17.0-era release links and its
two-workflow emergency release process documented in that repository.

## Source and hosting

This repository starts from the tracked `site/` tree at backend commit
`3c51ca340f0e5c1dc0c0cf4e32ff6703af9ba841`; earlier history remains in git
history. Extraction adapts the test paths and adds repository
CI and documentation. It does not establish a new production deployment.

The existing `.openai/hosting.json` resource binding is preserved. Publishing,
credential changes and production migrations are separate operations. Never
commit credentials, generated dictionaries, upstream game data or production logs.

Source code is MIT licensed. Game data and terminology are not redistributed.
