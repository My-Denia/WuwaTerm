# translatebot Project Rules

Project-scoped addendum to the owner's shared rules; angle-bracket paths are
placeholders resolved from local Git configuration and host bindings. Under the
owner's shared rules (`principles.md` §3 and `owner-preferences.md` §9),
deploying the owner's own services is part of the default workflow: Core
services to the owner's hosts, and the public Web (Sites) when a valid
deployment channel and credentials exist. This project addendum does not add a
separate approval gate on top of those shared rules, and deployment is not a
merge condition for PRs. Deleting production data, credentials, spending,
force-push, and history rewrite remain governed by the owner's shared rules.
A fast-forward push on the same PR branch that only fixes a confirmed
in-scope review finding is already authorized; that never covers force-push,
history rewrite, or a wider scope. Any VPS deployment must still
satisfy all pre-deploy and post-deploy verification checks in
[VPS Deployments](#vps-deployments).

## Code Review Rules

Severity and scope are separate questions.

Severity asks how bad a finding is if it is true. Scope asks whether
this pull request has to fix it now. A severity label does not decide
scope. A finding can be real and important and still be a follow-up.

Treat a finding as a blocker for the current pull request only when one
of these is true:

- this pull request introduced the defect
- this pull request caused a regression
- a behavior this pull request states does not hold
- this pull request caused a correctness, security, data-integrity, or
  destructive-risk problem
- the fix is required by the contract this pull request already states

When a problem was not introduced here and does not break that contract,
record it as a follow-up. That includes a pre-existing defect, an
adjacent problem that already existed, theoretical hardening, a deeper
architecture invariant, a new capability, a broader refactor, unrelated
cleanup, polish, and work justified only by already being nearby.

If the same pull request keeps producing many findings of one kind that
are inside the current scope, stop the one-by-one patch treadmill. Say
that the implementation, plan, abstraction, or verification may be
failing as a whole, and ask for one systematic audit of that concern
before more patches. That is not permission to add unrelated scope.

A wrong comment, or a comment outside this pull request's scope, is not
an instruction to change the pull request. Answer it in the thread.

## Development Host

- The only local checkout is this WSL tree, `<LOCAL_CHECKOUT>`, on the Linux
  filesystem. Do not develop via `/mnt/c/...` and do not open a second Windows
  checkout.
- Windows desktop source, build and release live in [WuwaTerm-Windows](https://github.com/My-Denia/WuwaTerm-Windows).
- The server test suite is unsupported on a native Windows host (directory
  `fsync` and subprocess handle failures). The server needs
  Python >= 3.11; this checkout's `.venv` is POSIX (`bin/`).

## Validation

Full validation runs on CI.

- Do not run `python scripts/validate.py` (hygiene, architecture, API contract,
  release manifest, ruff, mypy and the whole pytest suite), a bare
  `python -m pytest`, a list of test files long enough to amount to a full run,
  or a Docker or wheel build made to validate a change. The same goes for
  `cargo test`, the Cargo, WASM and PyO3 builds, the differential run and the
  Python-vs-Rust benchmark: the `Rust Text Kernel` workflow runs them (see its
  path filters for what triggers it), not this machine.
  Building an image for a deploy is deploy work, not validation, and is
  unchanged.
- Locally run at most one or two tests directly related to the change, by node
  id: `.venv/bin/python -m pytest tests/test_validate.py::test_only_runs_just_the_named_step`.
  `pyproject.toml` deselects `cross_component` tests by default; one of those
  also needs `-m cross_component` and the pinned checkout from
  [CONTRIBUTING.md](CONTRIBUTING.md), so leave it to CI.
- Everything heavier (a longer test selection, a mutation check, browser specs,
  a main-versus-branch performance comparison) runs on GitHub through the manual
  `Remote check` workflow, one runner per command:

  ```bash
  gh workflow run remote-check.yml --ref <pushed-branch> -f setup=python \
    -f 'commands=["python -m pytest tests/test_segmentation.py", "sed -i s/OLD/NEW/ src/wuwaterm/segmentation.py && git diff && python -m pytest tests/test_segmentation.py"]'
  ```

  `--ref` takes a branch or tag name, not a SHA. The run uses the workflow file
  and code of that branch, so an older branch has to merge `main` first. `setup`
  is `python`, `web` or `browser`; none of them builds `web/`. Commands start at
  the repository root with full history, so one command can measure two versions
  on the same machine (`git worktree add ../main origin/main`, or any commit).
  That second tree needs its own `npm ci` in `web/`; a Python script there needs
  `PYTHONPATH=src` and still loads the native kernel built from the branch.
  `gh run view <run-id>` marks each command passed or failed;
  `gh run view <run-id> --log`, or `--job <job-id> --log` for one command, prints
  the output and the exit code. Commands and logs are public: use only repository
  content and public data, never a local corpus, log or translation.
- A docs-only change needs no local run. Push the branch and open a pull
  request (a draft is enough): `CI` starts on `pull_request` and on pushes to
  `main`, so a push to another branch alone starts nothing. Wait for the PR
  checks to reach a terminal state before reporting the work done.
- What each CI job runs, and the other workflows, is in
  [CONTRIBUTING.md](CONTRIBUTING.md#the-one-command).

## Product Decisions

- Core owns long-document translation. Web, Windows and Telegram must use
  the shared Core engine. Do not split text into model requests, run a
  translation loop or derive per-unit context and renderings in clients.
  Clients may resume with the current manuscript, segment for editing and
  review, and split output for delivery. Web, Windows and Telegram have
  migrated to the document API; do not reintroduce client-side translation
  loops. See [ADR 0030](docs/adr/0030-document-translation-engine.md).
- Choose language and module boundaries by measured bottlenecks or
  Core/Web/Windows duplication—not by "already Python" or "already Rust"
  alone. Neither assume nor rule out a full rewrite; remove the superseded
  path in the same change, or record who still depends on it and when it goes.
- Do not optimize without a fresh production baseline and pre-frozen success
  criteria. If WuwaTerm is not the bottleneck, close with no-change instead of
  shipping low-value diffs.
- Keep bot and API as separate processes. Do not add microservices,
  Kubernetes, Redis, Kafka, or PostgreSQL. Do not redo the v0.4.0 open-source
  productization campaign. Keep pinned game data up to date with verified
  upstream WutheringData releases after validating DB integrity and curated
  alias compatibility.
- Do not send test messages to Telegram chats, groups, or channels; Core API/Web
  probes and natural telemetry are allowed (Telegram `getMe` and bot smoke
  belong to standalone `My-Denia/WuwaTerm-Telegram`).
- Do not assume a large Telegram channel fails translation because of rate
  limits; inspect silent skip, capacity, and budget-exhaustion paths (channel
  LLM admission can skip posts on `llm_budget` / `queue_full`). The standalone
  `My-Denia/WuwaTerm-Telegram` owns the delivery side: capacity and transient
  failures go to its bounded recovery queue, and unknown deliveries stay
  owner-visible through `/status` instead of being silently dropped.
- Until the 1.0 delivery, Web (`web/`), Windows, Telegram, and Core UI/UX
  optimization is an active parallel workstream alongside translation quality,
  domain semantics, and long-document performance.
- In all UI/UX work, prioritize low-friction defaults, content-driven
  contextual interaction, progressive long-document usability that preserves
  user edits across updates, a clear distinction between official knowledge,
  retrieval candidates, model guesses, and user confirmations,
  platform-native strengths, and subtraction of redundant controls and
  internal technical noise. Do not add speculative UI infrastructure: no
  custom UI compiler, model-generated JSX/HTML runtime, separate UI DSL, or
  extra LLM calls solely for UI generation.
- WuwaTerm's own scope is Wuthering Waves knowledge (official bilingual data,
  names, aliases, version changes, player jargon), the editing and review
  experience, and keeping up with game versions. General language understanding
  belongs to model vendors. Do not add rules, prompt text, extra model calls or
  post-corrections to make up for a weak model; first try a stronger or newer
  model with a short list of official terms. Do not stack guard rules or
  exception patches around an architectural limit; fix or replace the design.
- Before starting or extending a translation-mechanism experiment, write down
  how often the error occurs in real text, what a user loses if it stays, and
  the most latency, tokens and upkeep a fix may cost. Before writing production
  code, schemas, flags or cross-client contracts for an uncertain
  translation-quality idea, or building on an unproven translation mechanism,
  falsify it outside the repo: zero-call checks on real data first, then 10–30
  real-model calls against same-model direct translation and the current
  default; offline scores and synthetic cases cannot substitute (security,
  data-integrity and ordinary bug fixes, and contract tests, do not need this).
  Classify a failure first: a run spoiled by its own data, setup or
  implementation may be fixed and repeated once; one valid falsification ends
  the line unless new evidence appears. A fix for a rare translation error must
  not make every translation slower or longer; prefer keeping the original
  name, a local hint or an easy user confirmation.
- The goal is to be as correct as practical and to make the remaining errors
  easy to correct. Judge on unfamiliar text by must-fix errors per 1,000
  characters, severe errors and errors that block publication; the zero-edit
  rate is one measure among them. Model reviews and edit distance are partial
  evidence, and human editing time is known only when it was measured. Never
  lower the bar, drop hard samples or hide errors to show progress.
- Keep models replaceable: put model-specific prompts, limits and parameters in
  configuration. Every knowledge source needs a traceable origin; one that
  reaches translation requests also needs measured translation value. Prefer
  mature open-source components, and retire local rules that no longer create
  user value.
- After the 1.0 delivery the project is in maintenance. These need no further
  request: following game versions; re-checking translation when a notably
  better model ships; fixing what real users, real translation failures or real
  corrections show; keeping dependencies, security, platform support and
  service reliability current; red CI; and major defects, including data loss,
  a privacy leak, wrong charging, silent message loss or a severe regression.
  Other research, refactors, optimizations and features wait for a real need,
  and ideas from audits or reviews go to the backlog. A finding that blocks an
  open pull request is still fixed there.
- CI and tests should catch real defects, not grow for volume. When CI is
  already red, fix it immediately.
- After an authorized review-fix commit is on the PR, resolve the GitHub review
  threads that change actually fixed. Do not resolve skipped, frozen, or
  still-disputed threads. Do not @ bots.
- Do not commit generated term DBs, upstream TextMaps, secrets, raw tokens,
  real Telegram identifiers, or unsanitized production logs. Swap/zram is only
  an OOM cushion, not a way to hide resident-memory problems.
- This repo squash-merges with `(#NN)`. Do not force-push main or use admin
  bypass. Codex PR review is auto-triggered; do not comment `@codex review`.
- Keep one-off research scripts out of `scripts/`, `tests/`, and CI gates.

## Project Facts

- GitHub repo `My-Denia/WuwaTerm`. WuwaTerm is a dictionary-first official
  Wuthering Waves term service: the Core repo provides the protocol-neutral
  application layer, versioned `/v1` HTTP API, dictionary/knowledge-base
  builders, and deployment tooling. The Web workbench source is `web/` here;
  `My-Denia/WuwaTerm-Web` keeps its released history and emergency releases.
  Independent consumers `My-Denia/WuwaTerm-Windows` (Windows desktop) and
  `My-Denia/WuwaTerm-Telegram` (Telegram bot) are maintained separately and
  consume Core. The legacy inline Telegram bot and in-process Python Web UI are
  retired (last available in historical `v0.16.0`).
- On 2026-11-01, the public Web was first delivered from
  `My-Denia/WuwaTerm-Web`; this repository no longer tracks `site/`. The Web
  source is now `web/` here, and the old repository keeps the 0.17.0-era links
  and emergency releases. `contracts/web-ref.txt` now pins
  released Web in this repository for metadata and label contract CI, and the
  installer is switched. The public Sites delivery now uses this repository's
  released `web/` source and the Web CI public build on the original Sites
  project and D1 binding; the version and deployment adoption are recorded in
  [docs/products.md](docs/products.md). Windows packaging lives in
  WuwaTerm-Windows, independent of backend `release.yml`.
- The long-running Core service is `wuwaterm-api` (`wuwaterm-bot` is retired and
  replaced by standalone `My-Denia/WuwaTerm-Telegram`); the builder is
  on-demand. Production can run either the prebuilt GHCR runtime image or a
  locally built one, so check the live release and deploy state before acting.

## Git Branches

- Use conventional branch prefixes (`fix/`, `feat/`, `chore/`, `docs/`) named
  after the work, e.g. `fix/translation-limit-2000`. Do not create branches
  named after the agent or tool, including `codex/*`. Project rules override
  generic publish skills that suggest `codex/*` branches or `[codex]` titles.

## Workspace cleanup when finishing

When local agents finish work, they clean up the workspace: archive reusable content first, then delete merged or obsolete local branches and worktrees. A branch is obsolete when it is an ancestor of `origin/main`, `git cherry origin/main <branch>` prints only `-` lines, or its pull request is closed. Disk space is shared by several projects, so leftovers fill it up. (Owner ruling, 2026-10-15: 「删分支是项目设置，规则有没有不重要，本地agent整理工作区删分支工作树归档可复用内容很重要，因为我的储存就这么点…不是只有一个项目在占用资源」)

## Main, PRs, and Merge Semantics

- This is a public repository: change `main` through PRs.
- Do not confuse patch equivalence with commit reachability. A GitHub squash
  merge puts equivalent content on `main` but does not make the feature branch
  commits ancestors of `main`. If asked whether work is "merged to main",
  report both when they differ.
- Signed commits are preferred. Do not point the signing key at a Windows path
  via `/mnt/c`: DrvFs shows mode 0777 and `ssh-keygen -Y sign` refuses it.
- When merging by API/connector, pass the expected head SHA so a moved PR head
  cannot be merged accidentally.

## PR Review

- Do not claim a reviewer approved unless there is a returned bot comment,
  review, or successful review workflow for the current head SHA. If a trigger
  comment (e.g. `@claude review`) gets no response, report that absence instead
  of waiting indefinitely.

## VPS Deployments

- Use the saved `<SAVED_VPS_PROFILE_SKILL>` workflow/helper for this server.
  Before deploying to `<REMOTE_DEPLOY_ROOT>`, verify the source commit, current
  `origin/main`, and whether the commit is already on `main`. Deployable code
  should be on `origin/main` before the task is complete; state any exception.
- Preserve the remote `.env` and `data/` during deploys. Never print secret
  values.
- After writing `.deploy_commit`, read it back with `cat .deploy_commit` and
  compare it to the intended SHA exactly; helper quoting mistakes can produce a
  marker that only looks close.
- Core API readiness smoke verifies HTTP `200` on `/readyz` inside
  `wuwaterm-api` (`http://127.0.0.1:${WUWATERM_API_PORT:-8788}/readyz`).
  `scripts/deploy_smoke.py` and the inline `wuwaterm-bot` service are retired
  from Core; standalone Telegram bot smoke lives in
  `My-Denia/WuwaTerm-Telegram`.
- After deploy, verify at minimum: container status, restart count, recent
  sanitized error-log scan, DB hash(es), `.env` mode, `.deploy_commit`, and
  absence of leftover staging/archive/run containers. Keep the remote backup
  path and deployed commit SHA in the closeout.

## Privacy and Secret Checks

- Inspect the outgoing diff before commit, push, PR, or deploy. If a secret or
  private identifier appears, remove it before committing; if it was already
  pushed, report the exact commit/ref and assume rotation or history repair may
  be required.
- Do not commit or expose real Telegram bot tokens, API keys, `.env` contents,
  owner/user ids, private chat ids, credentials, local credential paths,
  passwords, cookies, or full private endpoint URLs. Use placeholders in docs
  and tests.
- Treat numeric Telegram chat ids, user ids, hostnames, IPs, local Windows/WSL
  user paths, and deployment logs as sensitive unless they are already
  intentionally public in this repository.
