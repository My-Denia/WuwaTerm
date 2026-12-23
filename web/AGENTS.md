# WuwaTerm Web project rules

This is the public Web workbench repository. Python core, HTTP API, dictionary
builder, and common deployment/recovery tools belong to My-Denia/WuwaTerm; the
Telegram bot belongs to My-Denia/WuwaTerm-Telegram; and the Windows desktop
client belongs to My-Denia/WuwaTerm-Windows.
Keep the existing Linear WuwaTerm Project as the shared task authority.

Use conventional work-based branches and prefer signed commits. Changes go through
pull requests, current-head CI and review, then squash merge. Do not push normal
changes directly to main, force-push, or add AI co-author trailers. Resolve only
confirmed in-scope findings; record pre-existing or unrelated findings separately.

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

The `Web CI` workflow gates `web` across the routed jobs (`changes`,
`build-public`, `checks`, `selfhost`, sharded `browser`, `contract`),
with Node 24 and npm 11.21.3. Routing, by changed path with fail-wide
defaults, is in `.github/scripts/classify-ci-changes.mjs`: docs-only
pull requests run none of the build jobs; app (`app/**`), `lib/**`,
`public/**` and test changes run the single public build plus `checks`
and `browser`, and also `selfhost` because both builds compile that
surface (pure `contracts/**`, `tests/contracts/**`, `tests/built/**`
and `tests/browser/**` changes skip `selfhost`); `lib/**` including
`lib/runtime/**`, `tests/helpers/**` and `tests/fixtures/**` also run
`contract` because the cross-repository contract job imports and executes
them, as do contract data, API/BFF
and dependency changes. Pushes to `main`
and manual runs always take the full set. `build-public` runs
`npm run build` once, verifies the client bundle, checks public/self-host
output isolation (`scripts/check-ci-artifact-isolation.mjs`) and uploads
`dist/`; `checks` and every `browser` shard download that artifact
instead of rebuilding. `selfhost` runs in a clean job with no public
artifact: `build:selfhost`, the isolation check,
`node tests/helpers/private-standalone-smoke.mjs /private`, then the
root `typecheck` regression gate. `browser` runs `WUWATERM_BROWSER_BUILT=1`
`npx playwright test --shard=i/3` against the downloaded artifact.
Registry advisory checks (`npm audit --json`) run in the scheduled, manual, and
Dependabot `audit` CI job; the `Dependency audit` workflow gates the production
tree on pull requests that change a dependency file.
The `contract` job also installs the pinned backend and runs real API-to-BFF and
label checks. The BFF forwards only the response fields it reads: drop unknown
fields without failing, keep required fields and types strict, and record both
repository SHAs. Manuscript, import and share files are untrusted input and stay
exact.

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
