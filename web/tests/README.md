# Site regression tests

From this repository root, install the locked dependencies with `npm ci`.

CI runs every suite below on each pull request (`Web CI`, gated by `web` across `checks` and sharded `browser` jobs), except
the dev-server form of the browser suite noted below. To reproduce one failing
test, run `node --test tests/<file>.test.mjs`, narrowed to one test with
`node --test --test-name-pattern='<name>' tests/<file>.test.mjs`. Put the option
before the file: after the file it does not filter and the whole file runs. The
name is a regular expression; make it specific enough to match one test.
`npm test -- <file>` does not narrow the run, because the script already globs
`tests/*.test.mjs`. The commands in this file are the reference for reproducing
a red CI job.

`npm test` runs the fast proxy, manuscript and local D1 tests without requiring
a production build. The synthetic runtime Worker remains a separate fixture;
its success does not prove vinext route parsing or runtime environment bindings.

For production integration, CI runs these commands in order:

```sh
npm run build
npm run verify:no-client-secret
npm run test:built
```

`test:built` fails if the server configuration, Worker entry or client manifest
is missing. It uses Wrangler's locked `createTestHarness()` to load the generated
configuration and actual server/client artifacts. Each test starts fresh local
D1 storage and applies the committed SQL migrations. Only the synthetic
upstream origin is intercepted; other non-local network requests are rejected.
No production API, Telegram traffic or public quota is used. Wrangler tool
state is isolated under the ignored `.wrangler/` directory for the test process.

The suite checks `review-v2`, text revisions, alignment/choice forwarding, real
request parsing, error envelopes, environment bindings and quota accounting.
Unknown routes currently return the locked framework's HTML 404 without a
cache header. They are checked separately from known API errors, which return
JSON with `no-store`; the synthetic Worker's JSON `not_found` is not treated as
the production unknown-route contract. Inside the parser-rejection test the
text/plain case stays last: the handler drops that request without reading its
body, and wrangler's dispatch transport then fails the single next request, so
nothing may follow it on the same harness.

For the real browser regressions, the dev-server form starts `npm run dev` and
CI does not run it (CI runs the built form, below):

```sh
npx playwright install chromium
npm run test:browser
```

The browser suite covers the one document workspace (quick translation and
manuscript review on the same document, the in-place mode switch, request counts
and empty browser storage), document replacement and undo, findings navigation,
dictionary provenance, interface language, the Markdown export and the layered
review (structure checks, semantic issues by confidence, the reserved style layer
and folded ambiguous single characters). API calls
are intercepted with synthetic responses and review requests are counted; the
tests exercise the real client bundle in the browser. CI runs the independent
artifact suite after build and client-secret scanning. CI also runs the whole
browser suite against the emitted client bundle. To reproduce that run after
building:

```sh
WUWATERM_BROWSER_BUILT=1 npm run test:browser
```

The build server URL is allocated by the harness and captured by Playwright;
the browser API responses remain synthetic.

Each action has its own 10s limit against the 30s test budget. An action that
stops making progress therefore fails at the interaction, with its own call log,
instead of consuming whatever is left of the test clock and being reported at
the test declaration line. CI allows one retry: a deterministic failure still
fails both attempts and keeps the job red, and a test that only passes on retry
is reported as flaky. Failed and retried attempts keep their trace under
`.wrangler/browser-results`, which CI publishes as `browser-results-shard-<N>`
artifacts, so a rare stall leaves evidence instead of only a reporter message.

## Node requirement

`npm test` imports the TypeScript message catalog and Markdown renderer
directly (node-side type stripping, which needs no flag from Node 22.18.0).
The pinned `wrangler` and `miniflare` require Node >= 22.19.0, so that is the
floor. CI runs Node 24.
