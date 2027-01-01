# Contributing

Thanks for looking. WuwaTerm is a personal, MIT-licensed hobby project with one
maintainer, so contributions are welcome but reviewed best-effort — there is no
promised turnaround. Small, focused changes are the ones that get merged.

Before you build something, read [Non-Goals](#non-goals). These product
boundaries guide what the project accepts.

- Bug reports and questions: [SUPPORT.md](SUPPORT.md).
- Vulnerabilities: [SECURITY.md](SECURITY.md) — never a public issue.
- Try the current no-account public beta:
  <https://wuwaterm.denia-official.chatgpt.site>. It is best-effort, uses one
  shared pool, and is a useful reproduction surface but not an SLA-backed test
  environment.

## What This Repository Contains

WuwaTerm Core holds the protocol-neutral application/domain layer, the versioned
HTTP API under `/v1`, the offline dictionary/knowledge-base builders, and the
packaging/deployment tooling under `deploy/`. Three products consume Core; Web
now lives in `web/` here and the other two in their own repositories:

- `web/`: standalone Web workbench and the anonymous public beta Site calling
  `/v1` over HTTP, with Web CI running from the root workflows (the legacy
  in-process `/wuwaterm-web` Python layer was retired from Core after
  `v0.16.0`; see [Public Beta Site](docs/sites.md)). The
  [WuwaTerm-Web](https://github.com/My-Denia/WuwaTerm-Web) repository keeps the
  released history, 0.17.0-era links and emergency releases,
- [WuwaTerm-Windows](https://github.com/My-Denia/WuwaTerm-Windows): Windows
  desktop client calling `/v1` over HTTP,
- [WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram): standalone
  Telegram bot calling `/v1` over HTTP (the legacy inline bot was retired from
  Core after `v0.16.0`).

Terminology comes from a pinned upstream game-data repository and is built into
a local SQLite dictionary. Wuthering Waves game data and terminology are
copyright Kuro Games; this project never redistributes them, and no generated
database or upstream text may be committed.

[Architecture](docs/architecture.md) is the map, and
[docs/adr/README.md](docs/adr/README.md) records why the shape is what it is.

## Getting The Code

```bash
git clone https://github.com/My-Denia/WuwaTerm.git
cd WuwaTerm
```

Work on a branch and open a pull request against `main`.

## Setting Up

The server needs Python 3.11 or newer. Either path works; use the first if you
have [uv](https://docs.astral.sh/uv/).

With uv:

```bash
uv venv .venv
uv sync --locked --extra dev --extra api
```

With a plain virtual environment:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev,api]"
```

**Native text kernel.** Core runtime text-kernel paths (`wuwaterm.text_spans`,
`wuwaterm.segmentation`, `wuwaterm.structural_checks`, `wuwaterm.cjk_span`,
`wuwaterm.term_matching`, and `wuwaterm.review`) require the compiled
`_wuwaterm_text_kernel` extension. Install a release `wuwaterm-text-kernel`
`cp311-abi3` wheel or build it locally with
`maturin develop --release -m crates/wuwaterm-text-kernel-py/Cargo.toml`
(see [docs/rust-text-kernel.md](docs/rust-text-kernel.md)).

`--locked` makes uv honour `uv.lock` rather than re-resolving it; CI has a job
that fails when the lock has drifted from `pyproject.toml`, so do not edit one
without the other.

**Host support.** The server test suite is green on Linux and is not supported
on a Windows host — several tests exercise POSIX-only behaviour and fail there
for platform reasons rather than code reasons. CI runs it on Linux; to
reproduce one failing test from a Windows machine, use WSL or a Linux
container. See [docs/support-matrix.md](docs/support-matrix.md) for what is
supported where.

## The One Command

```bash
python scripts/validate.py
```

That is the whole server gate, and it is the same file CI runs — the one the
matrix legs call with `--only pytest --parallel --suite fast`, and the one the
locked job calls as `--suite deploy --parallel=worksteal` so that the static
gates and the deployment tests run once per workflow instead of once per leg.
**CI is where it runs.** Push the branch and open a pull request (a draft is
enough): `CI` starts on `pull_request` and on pushes to `main`, and a push to
any other branch alone starts nothing. To reproduce one failing test, run it by
node id:

```bash
python -m pytest tests/test_validate.py::test_only_runs_just_the_named_step
```

On a pull request `CI` does not run every job: `scripts/ci_change_routing.py`
classifies the changed paths and selects the jobs they need, and anything it
cannot place selects the full set. A documentation-only change runs just the
docs/hygiene and relative-link check, a product-metadata change runs just the
release-manifest gate, a consumer pin runs that consumer's contract, and API
or shared protocol code runs all three consumer contracts. A change under
`.github/`, anything the table cannot place, and every push to `main` or
dispatch select the full set, because a workflow change can alter any job and
the release receipt binds `main` runs; the pull request summary job
`routed checks` requires every selected job to succeed and allows only
unselected jobs to be skipped.

The flags below are the script's reference, and the way to reproduce a red CI
job.

```bash
python scripts/validate.py --list        # what it would run; runs nothing
python scripts/validate.py --quick       # everything except the test suite
python scripts/validate.py --cov         # run tests with coverage and floor gate
python scripts/validate.py --parallel    # run the test suite across processes
python scripts/validate.py --only ruff   # a single step by name
```

The run stops at the first failing step, names it, and exits with that step's
status. The steps, in order:

| Step | What it is for | What a failure means |
|---|---|---|
| `hygiene` | Keeps generated databases and runtime state out of the index, and bulk upstream game text — the game-text paths are checked by SIZE, above 1 MB, so a small upstream file passes this gate and is still not welcome | A generated database, a runtime state file, or a large upstream data file would be committed |
| `architecture` | Guards import directions between layers | An import crosses a boundary the architecture forbids |
| `api-contract` | Ties the published contract to the code | The committed `docs/api/openapi.json` no longer equals the document the application generates |
| `release-manifest` | Keeps `contracts/products.json` aligned with `pyproject.toml`, `docs/api/openapi.json`, the Web and Windows pins and the current-status sections of `docs/products.md` | `contracts/products.json` drifted from one of those |
| `ruff` | Correctness linting only — rules `E4`, `E7`, `E9`, `F` | An unused import, an undefined name, a broken f-string, or similar. Formatting is not enforced, so do not send a formatting sweep |
| `typing` | Static type checking of `src/wuwaterm` and `src/wuwaterm_api` against the baseline in `pyproject.toml` | The type checker reports an error outside the baseline in `pyproject.toml` |
| `pytest` | The repository test suite | The suite is red (or under `--cov`, coverage falls below the floor) |

`--cov` appends `--cov=src --cov-report=term-missing` to `pytest` and enforces
the regression floor configured in `pyproject.toml` (`fail_under = 88`, measured
baseline 91.37% combined on 2026-11-11, #211). Because coverage requires
running the suite, `--cov` cannot be combined with `--quick`. The floor is a
claim about the selection the command runs; CI measures it on the matrix
selection, and the deployment subprocess tests — which exercise `deploy/`'s
shell tooling rather than the package — run for their own result in the locked
job.

`--parallel` hands the suite to `pytest-xdist` (`-n auto --dist loadfile`: the
file is the unit of distribution, so a module's fixtures and module-level caches
stay on one worker). `--parallel=worksteal` asks for the stealing scheduler
instead — tests handed out one at a time — and `--workers N` sets how many
processes it starts. The CI job that runs the deployment tests uses both,
because those tests spend their time waiting on the shell tooling they start
rather than on Python; one of the modules is minutes long on its own.
`--suite fast` leaves out the tests carrying the `deploy_subprocess` marker,
which `tests/conftest.py` applies to the modules that drive `deploy/`'s shell
tooling as a subprocess; `--suite deploy` is that group on its own, and the
default runs both.

[docs/validation.md](docs/validation.md) has the longer account, including the
candidate-database checks that belong to a data refresh rather than to every
commit.

`validate.py` is not the whole pull request. A green `validate.py` is necessary
and not sufficient when your change touches the lock file, the packaging
metadata, the consumer contracts, or anything under `deploy/`: those checks are
separate CI jobs, listed here. The pull request's checks are the verdict.

| Check | Where CI runs it | When |
|---|---|---|
| `python scripts/validate.py --suite deploy --parallel=worksteal` — the six static gates plus the deployment subprocess tests | `CI` job `uv locked runtime behavior (py3.11)`, on the locked resolution | every `main` push; pull requests that change source, tests, `pyproject.toml`, `uv.lock`, deployment or CI |
| `python scripts/validate.py --only pytest --suite fast --parallel`, with `--cov` on 3.11 | `CI` jobs `pytest (py3.11)` and `pytest (py3.14)`; `pytest (py3.12)` and `pytest (py3.13)` also run on `main` pushes and dispatches. The 3.11 leg installs the locked resolution, the others the floating one | every `main` push; pull requests that change source, tests, `pyproject.toml`, `uv.lock` or CI |
| `uv lock --check` | `CI` job `uv locked runtime behavior (py3.11)` | every `main` push; pull requests that change source, tests, `pyproject.toml`, `uv.lock`, deployment or CI |
| Wheel and sdist build, package audit, clean install | `CI` job `wheel/sdist build, audit, install` (`python-package.yml`) | every `main` push; pull requests that change `pyproject.toml`, `uv.lock`, `MANIFEST.in`, deployment tooling or CI |
| Docker runtime and builder boundary | `CI` job `docker runtime/builder boundary` | every `main` push; pull requests that change `deploy/**`, `pyproject.toml`, `uv.lock` or CI |
| Web contract: `tests/test_meta_site_contract.py` and the pinned Web `npm run test:contract` | `CI` job `API to Web contract` | every `main` push; pull requests that change the Web pin, the public API, shared protocol modules, `pyproject.toml` or that contract test |
| Windows contract: `tests/test_windows_contract.py` | `CI` job `API to Windows contract` | every `main` push; pull requests that change the Windows pin, the public API, shared protocol modules, `pyproject.toml` or that contract test |
| Telegram contract: `tests/test_telegram_contract.py` | `CI` job `API to Telegram contract` | every `main` push; pull requests that change the Telegram pin, the public API, shared protocol modules, `pyproject.toml` or that contract test |
| Docs hygiene and relative Markdown links | `CI` job `docs and hygiene` | pull requests that change only documentation |
| Release manifest convergence | `CI` job `product metadata contract` | pull requests that change only product metadata |
| Advisories on the locked dependency set | `Dependency audit` workflow | pull requests that change a dependency file, every `main` push, weekly |
| The container install path of [docs/self-hosting.md](docs/self-hosting.md) | `Self-host smoke` workflow | pull requests that change `deploy/**` or `docs/self-hosting.md` |
| [Rust text kernel](docs/rust-text-kernel.md#build--ci-verification) | `Rust Text Kernel` for Cargo and WASM, `CI` for the shared PyO3 wheel and parity | kernel, mirrored Python, contract or workflow changes |
| Upstream game data ahead of the pin ([procedure](docs/data-refresh.md#move-the-pinned-game-data)) | `Upstream data watch` workflow | daily and by hand; opens an issue, never a required check |
| Chosen commands on a branch: test selections, mutation checks, browser specs, performance comparisons ([example](AGENTS.md#validation)) | `Remote check` workflow | started by hand by a maintainer; never a required check |

The full Web suite runs in this repository's `Web CI` workflow.
CI publishes nothing.

## Web consumer contract

The default Python suite excludes `cross_component` tests and needs no Node.js
for the meta projection contract. CI runs these tests in the dedicated
`API to Web contract` job with Python 3.12 and Node.js 24. With the Web
revision in `contracts/web-ref.txt` checked out at `WUWATERM_WEB_ROOT` and
the Windows revision in `$WUWATERM_WEB_ROOT/contracts/windows-ref.txt`
checked out at `WUWATERM_WINDOWS_ROOT` (absolute paths), run:

```sh
WUWATERM_WEB_ROOT="$WUWATERM_WEB_ROOT" python -m pytest -m cross_component tests/test_meta_site_contract.py
WUWATERM_BACKEND_ROOT="$PWD" WUWATERM_WINDOWS_ROOT="$WUWATERM_WINDOWS_ROOT" npm --prefix "$WUWATERM_WEB_ROOT" run test:contract
```

`WUWATERM_WEB_ROOT` must contain `tests/helpers/project-live-meta.mjs` and
the BFF implementation it imports; an explicit contract run fails if Node
or the helper is missing, and the npm run fails unless
`WUWATERM_WINDOWS_ROOT` is at the commit in
`$WUWATERM_WEB_ROOT/contracts/windows-ref.txt`.
The test passes real API response bytes through the consumer; strict
field rejection remains part of the contract. The Web contract requires Node 24, Python 3.12 or newer and its
pinned Windows checkout, but no npm dependency installation. Full Web
validation belongs to the Web repository, and its pin stays immutable until
a reviewed PR changes the producer/consumer contract.

## Windows consumer contract

Windows source, tests, builds, releases and issues live in [WuwaTerm-Windows](https://github.com/My-Denia/WuwaTerm-Windows).
Core CI checks the exact revision in `contracts/windows-ref.txt` without Qt or
keyring. The Windows reader loads the native wheel pinned in its own
`core-lock.json`. Use the pinned checkout at `WUWATERM_WINDOWS_ROOT` and set
`WUWATERM_WINDOWS_PYTHON` to the absolute path of a separate Python interpreter
with that checkout’s verified Core and native wheels installed. On Linux:

```sh
WUWATERM_WINDOWS_ROOT="$WUWATERM_WINDOWS_ROOT" WUWATERM_WINDOWS_PYTHON="$WUWATERM_WINDOWS_PYTHON" \
  python -m pytest -m cross_component tests/test_windows_contract.py
```

The test reads the consumer's API versions and sends a synthetic review through
the current Core HTTP app to the Windows manuscript validator. Web and Windows
CI own the full manuscript file interoperability checks.

## Telegram consumer contract

The standalone Telegram adapter talks to Core over `/v1` only. Its source, tests
and releases live in
[WuwaTerm-Telegram](https://github.com/My-Denia/WuwaTerm-Telegram), and its own
tests run against a released Core. Core CI drives the pinned revision's HTTP
client against the routes in this source tree, with the model faked, so a request
field Core stops reading or a response field it renames fails before release.
With that revision checked out at `WUWATERM_TELEGRAM_ROOT` (the WuwaTerm-Telegram
checkout directory), reproduce CI in a separate disposable venv, not the
development venv: a `uv venv` without `--seed` has no pip, so the installs
below go through `uv pip install`. Delete the venv when done. With a plain
`python3 -m venv` venv, its interpreter's `python -m pip` takes the place of the
two `uv pip install` lines. The venv also needs the native text kernel
described above:

```sh
uv venv --python 3.11 ../wuwaterm-telegram-contract-venv
uv pip install --python ../wuwaterm-telegram-contract-venv/bin/python -e ".[dev]"
uv pip install --python ../wuwaterm-telegram-contract-venv/bin/python --no-deps -e "$WUWATERM_TELEGRAM_ROOT"
WUWATERM_TELEGRAM_ROOT="$WUWATERM_TELEGRAM_ROOT" ../wuwaterm-telegram-contract-venv/bin/python -m pytest -m cross_component tests/test_telegram_contract.py
```

CI pins that checkout using `contracts/telegram-ref.txt`, which every admitted
source must carry. The adapter pin is not one of the receipt's bound fields; the
receipt binds the Web and Windows consumer revisions and the selected job set.

## What Makes A Pull Request Easy To Accept

- **One concern.** A small change that does one thing is reviewed in one pass. A
  large change that does four is reviewed in four, if at all.
- **Evidence for the change.** Use existing or new tests for changed behaviour,
  or explain the build, manual check or other validation used. Prose-only
  changes do not require new tests.
- **Behaviour, not wiring** ([issue #66](https://github.com/My-Denia/WuwaTerm/issues/66)).
  When you add an assertion that a signal is connected, a callback was injected
  or a dependency was passed in, add a second assertion that actually triggers
  that slot or callback at least once, with its external dependencies (dialogs,
  network, keyring) replaced by stand-ins, and asserts the observable outcome.
  A wiring assertion stays green when the slot itself raises on its first line.
  Two things make such a test red for reasons that are not the code's fault, so
  write it around them: assert focus as `page.focusWidget() is widget` rather
  than `widget.hasFocus()`, because the offscreen platform the suites run on
  never activates a window; and build the case on a **configured** window,
  because a disabled widget correctly refuses focus.
- **A changelog entry for user-visible changes.** Under `## Unreleased` in
  [CHANGELOG.md](CHANGELOG.md), say what changed and why.
- **README parity.** `README.md` (English, the front page) and
  `README.zh-CN.md` (Chinese) are kept aligned: if you touch one, touch the
  other, and keep the same sections, facts and images in both. The READMEs are
  a short introduction; detail belongs in the guides listed in
  [docs/README.md](docs/README.md), not in the front page.
- **Documentation updated when behaviour changed.** A document that promises
  something the code does not do is a defect here.
- **No secrets and no generated data.** Never commit a generated SQLite
  database, upstream TextMap or game data, runtime state (`state/`,
  `state-api/`, `chat_settings.json`, `channel_replies.json`), or a `.env` file.
  The `hygiene` gate catches most of this; it is not a reason to stop looking.
- **Validation recorded in the pull request.** For server changes the `CI` run
  on the pull request head is the validation; link it. Name any individual
  test you ran on its own, and describe suitable checks for other changes.
- Signed commits are welcome. The maintainer signs; you are not required to.

## Non-Goals

Four product decisions are settled. Please do not send a change that adds any
of them without discussing the decision first:

1. **No callback-URL registration for Telegram.** The bot uses long polling; see
   the decision records in [docs/adr/README.md](docs/adr/README.md).
2. **No inline-query surface.** The bot answers commands and one channel
   listener, not inline queries.
3. **No synonym layer over the dictionary.** Lookups resolve against official
   terminology, and adding a second, unofficial naming layer defeats the point
   of the project.
4. **No free-text listener beyond the single linked-channel one.** Exactly one
   listener exists — automatic forwards from the linked channel.

If you believe one of these decisions should change, open an issue and discuss
it before writing code.

## How Review Works

Pull requests are reviewed by automated reviewers and by the maintainer:

- A Claude workflow (`claude.yml`) runs when a comment, review or issue
  mentions `@claude`, alongside repository-level review bots.
- CodeQL default setup scans the repository, weekly and on pull requests.
- The maintainer reads it when they can. This is a spare-time project; a quiet
  week is not a rejection, and a nudge on the pull request after a while is
  fine.

Automated review is advisory. A bot comment that is wrong should be answered,
not silently obeyed — say why in the thread.

Severity and scope are different questions. A true comment can still sit
outside this pull request. [AGENTS.md](AGENTS.md) says what the current pull
request must fix, what is a follow-up, and when a confirmed in-scope fix may
be pushed on the same branch. External contributors open pull requests
without merge or deployment privileges. For the maintainer's own repository
and hosts, service deployment -- Core, and the public Web (Sites) when a valid
deployment channel and credentials exist -- follows the owner's default
workflow in [AGENTS.md](AGENTS.md) and the pre-deploy / post-deploy verification
checks in [docs/deployment.md](docs/deployment.md) (deployment is not a PR
merge condition); deleting production data, credentials, spending, force-push,
and history rewrite remain owner-only.

## Reporting Instead Of Fixing

Reporting is a contribution. The issue forms ask for the fields that make a
report actionable — version, surface, environment, steps, expected versus
actual, and logs with the secrets removed:
<https://github.com/My-Denia/WuwaTerm/issues/new/choose>

## Code Of Conduct

This project has no code of conduct as of v0.4.0. It is a single-maintainer,
best-effort hobby project whose community surface is this file plus
[SUPPORT.md](SUPPORT.md), [SECURITY.md](SECURITY.md), the issue forms and the
pull request template; with no community yet and one person to act on a
report, a conduct document here would be a promise rather than a policy. The
decision is meant to be revisited the moment there is outside contribution or
community activity to govern, and at that point the standard
[Contributor Covenant](https://www.contributor-covenant.org/) is what would be
adopted rather than something written here from scratch.

## Licence

By contributing you agree that your contribution is licensed under this
project's [MIT licence](LICENSE).
