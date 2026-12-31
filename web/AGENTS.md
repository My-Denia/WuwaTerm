# WuwaTerm Web project rules

This workspace ships the Web workbench from `web/` in My-Denia/WuwaTerm.
Follow the [repository rules](../AGENTS.md) and use the shared WuwaTerm Linear
project. Run Web commands from `web/`. CI paths below are repository-relative.

Full validation runs on CI.

To validate a change, do not run `npm test`, `npm run typecheck`,
`npm run lint`, `npm run build`, `npm run build:selfhost`,
`node tests/helpers/private-standalone-smoke.mjs`, `npm run test:built`,
`npm run test:browser`, `npm run test:contract`, Playwright, a Docker build, or
a list of test files long enough to amount to a full run. Locally run at most
one or two tests directly related to the change:
`node --test tests/<file>.test.mjs`, narrowed to one test with
`node --test --test-name-pattern='<name>' tests/<file>.test.mjs`. Put the
option before the file: after the file it does not filter and the whole file
runs. The name is a regular expression; make it specific enough to match one
test. `npm test -- <file>` does not narrow the run, because the script already
globs `tests/*.test.mjs`. The built and browser suites run on CI only. For the
full validation push the branch and open a pull request (a draft is enough): `Web CI` runs on `pull_request` and
on pushes to `main`, and a push to another branch alone starts nothing. Wait for
the checks to finish before reporting the work done.

[Web CI](../.github/workflows/web.yml) selects jobs with the
[path classifier](../.github/scripts/web-classify-ci-changes.mjs).
The public build feeds checks and browser shards. The self-host build runs
separately to verify output isolation. The contract job tests against the
[pinned Core revision](contracts/backend-ref.txt) and records the Web, Core
and Windows revisions. The BFF must drop unknown response fields while
enforcing required fields and types. Treat manuscript, import and share files
as untrusted input and preserve their contents exactly.

Do not send test Telegram messages or use live production quota for tests.
Do not commit credentials, private endpoints, identifiable logs, generated
term databases or upstream game data. Inspect every outgoing diff.
Deleting production data, credentials and spending remain the owner's
decision. Before changing existing hosting configuration or applying a
database migration, read the exact current state and keep a rollback record.

## Review guidelines

Flag what breaks real behaviour, data or secrets, and what the change adds or
leaves behind that makes the codebase worse: code, config or tests with no
production use, a fact or piece of logic copied instead of pointing to where it
lives, and tests that no plausible wrong implementation would fail. The fix for
those is deleting, merging, moving or simplifying. Do not ask for extra tests,
process or defensive code.

- A secret, private endpoint or user text reaching the client bundle, logs or an
  outgoing request it should not.
- The same-origin proxy (BFF) breaking against the real backend: a `/v1` response
  field or dictionary label key that the filtering drops although the Web reads it,
  or passes although it does not.
- Silent loss or corruption of user work: manuscripts, imports, exports, or
  translations that ignore locked official terms or report success on a failed upstream call.
- Tests or scripts that consume live production quota or send Telegram messages.
