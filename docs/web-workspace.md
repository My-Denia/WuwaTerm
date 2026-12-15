# Web workspace

The Web workbench source is developed in this repository under `web/`. Its
releases, tags and historical assets still live in the old repository, and this
document records where the imported tree came from and what the integration
changed locally.

## Import record

| Field | Value |
| --- | --- |
| Source repository | https://github.com/My-Denia/WuwaTerm-Web |
| Source branch | `main` |
| Imported commit | `11837bf3eaf4ba91b043bfd30ebfe679971e63ac` |
| Imported tree | `cc5999ca0daf8c64a14877c71e0dea46d6bcf63b` |
| First snapshot | `ac4b453ce4e15e51d2c5e3efa03b769ec2aae38c` (tree `8868a2c0833e5bbf61d6dc94b8e4409b674005e1`) |
| Path mapping | Web repository root -> `web/`; every other path is unchanged |
| License | MIT (`web/LICENSE`); third-party licenses stay in `web/licenses/` |

The tree was read from the source repository's Git objects with
`git archive`, never from its working tree, and the staged subtree was compared
to the source tree by tree id, which binds every path, mode and blob. A later
increment (`ac4b453..11837bf`, one source commit) was applied as a separate
snapshot commit from the same object store.

The old repository keeps its full history, pull requests, tags and release
assets. This import does not make its commits ancestors of this repository, so
no local commit should claim to be those commits; the source shas above are the
provenance.

## Development and sync

Until the release switch, `My-Denia/WuwaTerm-Web` remains the only source
writer: work continues there and is synced here by source commit, not by
copying a working tree. Do not edit `web/` in place while a change is still in
flight in the old repository, or the next sync will overwrite it. After the
switch, `web/` is the only source and the old repository is history.

`web/AGENTS.md` is imported upstream text. This repository's `AGENTS.md` and
`CONTRIBUTING.md` govern work here.

## Local integration deltas

These files differ from the upstream tree on purpose; a sync has to re-apply
them:

- `web/.github/` is removed. The effective Web workflows, the composite Node
  action, the change classifier and the Playwright installer now live in the
  root `.github/` (`web.yml`, `web-codeql.yml`,
  `web-dependency-audit.yml`, `actions/setup-node-env`,
  `scripts/web-classify-ci-changes.mjs`,
  `scripts/install-playwright-chromium.sh`), because GitHub only runs
  workflows from the repository root. The self-host release workflows stay in
  the old repository until the release slice moves them.
- `web/tests/ci-workflow.test.mjs` reads the root workflow and classifier
  paths, and asserts the monorepo routing (a Core-only change runs no Web job).
- Web jobs run with `working-directory: web`; the composite action caches on
  `web/package-lock.json`; artifacts upload and download under `web/`.

## CI routing

The Web workflow classifies repository-root paths. A path under `web/` is a
Web change, a path outside it is another component's change and runs no Web
job, and an unknown path inside `web/` or an unreadable diff runs everything.
Core CI does the mirror: `web/**` selects the Web contract only, and a push to
`main` keeps the full Core set unless every changed path is in `web/`. The
release receipt still binds only a full Core run.

## Release boundary

`contracts/web-ref.txt` remains the released Web pin, and Core releases,
Docker images and the `validated source` receipt are unchanged. The Web
release chain (`web-v*` tags, Sites publication, self-host packages) stays in
the old repository until a later slice moves it; see
https://github.com/My-Denia/WuwaTerm-Web for the current release assets.
