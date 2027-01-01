# Web workspace

`web/` is the source for future Web development. `My-Denia/WuwaTerm-Web`
keeps its full history, the 0.17.0-era release links and an emergency release
path. The [current release](products.md) sets the installer default and Web
contract pin. This document records the import and local integration changes.

## Import record

| Field | Value |
| --- | --- |
| Source repository | https://github.com/My-Denia/WuwaTerm-Web |
| Source branch | `main` |
| Imported commit | `0c7e5a17948cb3da31ff1c4437e718fb7d74b258` |
| Imported tree | `25efd2b81226f4b575a9e54465d1ade1b0a4bd2a` |
| First snapshot | `ac4b453ce4e15e51d2c5e3efa03b769ec2aae38c` (tree `8868a2c0833e5bbf61d6dc94b8e4409b674005e1`) |
| Path mapping | Web repository root -> `web/`; every other path is unchanged |
| License | MIT (`web/LICENSE`); third-party licenses stay in `web/licenses/` |

The tree was read from the source repository's Git objects with
`git archive`, never from its working tree, and the staged subtree was compared
to the source tree by tree id, which binds every path, mode and blob. Later
increments were applied as separate snapshot commits from the same object
store: `ac4b453..11837bf` (one source commit), `11837bf..bb79ab3` (one source
commit, two files) and `bb79ab3..0c7e5a1` (one source commit, two files).

The old repository keeps its full history, pull requests, tags and release
assets. This import does not make its commits ancestors of this repository, so
no local commit should claim to be those commits; the source shas above are the
provenance.

## Development

Work on Web in `web/`. `My-Denia/WuwaTerm-Web` is kept for its history,
0.17.0-era links and emergency releases, not for new development; an emergency
change made there is synced here by source commit, not by copying a working
tree. The import record above is the provenance of the tree already here.

`web/AGENTS.md` is imported upstream text. This repository's `AGENTS.md` and
`CONTRIBUTING.md` govern work here.

## Local integration deltas

These files differ from the imported upstream tree on purpose; an emergency
sync from the old repository would have to re-apply them:

- `web/.github/` is removed. The effective Web workflows, the composite Node
  action, the change classifier and the Playwright installer now live in the
  root `.github/` (`web.yml`,
  `web-dependency-audit.yml`, `actions/setup-node-env`,
  `scripts/web-browser-shards.mjs`,
  `scripts/web-classify-ci-changes.mjs`,
  `scripts/install-playwright-chromium.sh`), because GitHub only runs
  workflows from the repository root. The CodeQL advanced configuration is not
  among them: the repository's CodeQL default setup already analyzes the
  JavaScript/TypeScript, Actions, Python and Rust trees, and an advanced
  configuration cannot upload alongside it. The old repository keeps its
  self-host release workflows for its releases and emergency path; this
  repository has its own `web-v*` line (see [Web product releases](web-release.md)).
- `web/scripts/package-selfhost-release.mjs` records the CI URL of
  `GITHUB_REPOSITORY` (falling back to `My-Denia/WuwaTerm-Web`), and
  `web/scripts/publish-selfhost-release.mjs` keeps only the shared candidate,
  prerelease, GitHub request and existing-release helpers used by
  `web/scripts/web-release.mjs`; its old two-workflow promotion CLI is retired
  here because the `web-v*` line replaced it (the old repository keeps its own
  copy for its releases). `web/scripts/web-release.mjs` and
  `web/tests/web-release.test.mjs` are this repository's additions for the
  `web-v*` release assembly.
- `web/tests/ci-workflow.test.mjs` reads the root workflow and classifier
  paths, and asserts the monorepo routing (a Core-only change runs no Web job).
- Web jobs run with `working-directory: web`; the composite action caches on
  `web/package-lock.json`; artifacts upload and download under `web/`.
- Core CI's `API to Web contract` runs the same-commit `web/` contract only when
  the checked-out source carries `web/package.json`, so a `workflow_dispatch` of
  a historical commit without the workspace keeps the original contract. That
  run reads the Web workspace's own `web/contracts/windows-ref.txt`; it reuses
  the released Windows checkout and interpreter when the two pins agree, and
  checks out (and, when the Windows-pinned Core commit differs, builds an
  interpreter for) the same-commit pin when they do not.
- Until the same fixes land in `My-Denia/WuwaTerm-Web`,
  `web/tests/helpers/core-knowledge-server.py`,
  `web/tests/helpers/core-review-server.py`,
  `web/tests/contracts/knowledge-bff-live-core.test.mjs`,
  `web/tests/contracts/review-bff-live-core.test.mjs` and
  `web/tests/feasibility.test.mjs` carry the fd-3 handshake and canary-list
  adjustments that keep the repository's CodeQL default setup clean. The two
  helpers write the token-bearing handshake to the inherited fd 3 pipe instead
  of stdout, and the two contract tests read it from `child.stdio[3]`;
  `feasibility.test.mjs` asserts canary absence from one frozen
  `CANARY_VALUES` list instead of four inline substring checks, with every
  checked value kept.

## CI routing

The Web workflow classifies repository-root paths. A path under `web/` is a
Web change, a path outside it is another component's change and runs no Web
job, and an unknown path inside `web/` or an unreadable diff runs everything.
Core CI does the mirror: non-documentation `web/**` changes and the Web CI
files at the repository root select no Core job because the Web workflow runs
Web build, checks, self-host, browser and contract validation itself, while Web
documentation (Markdown outside `web/contracts/`, `LICENSE`, `licenses/`) keeps
only Core's cheap docs gate. Any change outside `web/` (Core, `contracts/`,
pins) still runs Core CI's `API to Web contract` against both the released Web
pin and the same-commit `web/` workspace. A push to `main` keeps the full Core
set unless every changed path is one of those Web paths. The release receipt
still binds only a full Core run.

## Release boundary

`contracts/web-ref.txt` remains the released Web pin, and Core releases,
Docker images and the `validated source` receipt are unchanged. The Web
workspace has its own non-latest release line here: a read-only candidate run
builds and accepts one release set, and a publish run promotes it to an
existing `web-v*` tag without rebuilding (`.github/workflows/web-release.yml`;
see [Web product releases](web-release.md)). The source switch does not move
the release host for the 0.17.0-era line: `My-Denia/WuwaTerm-Web` still serves
those links and emergency releases, no `web-v*` release is "latest", and
nothing here changes or stops its releases. Check the [product table](products.md)
for the current installer default.
