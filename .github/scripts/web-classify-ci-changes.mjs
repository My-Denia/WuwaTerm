// Classify a pull request's changed paths into Web CI jobs.
//
// The Web workspace is web/ inside the Core repository, so this classifier
// reads repository-root relative paths. A path under web/ is classified by
// the Web rules below; a path outside it belongs to Core or the root tooling
// and enables no Web job; a change to the Web workflow itself enables every
// Web job.
//
// Prints `name=true|false` lines for $GITHUB_OUTPUT. Routing is fail-wide for
// the Web workspace: a web/ path that matches no known category enables every
// job, and an empty or unreadable file list does too. Docs-only changes enable
// nothing.
//
// Usage:
//   node web-classify-ci-changes.mjs --all
//   node web-classify-ci-changes.mjs --files <path-with-one-path-per-line>
//   node web-classify-ci-changes.mjs < paths.txt
import { readFileSync } from 'node:fs';

const ALL = { public: true, checks: true, browser: true, selfhost: true, contract: true };
const flags = { public: false, checks: false, browser: false, selfhost: false, contract: false };

function enable(names) {
  for (const name of names) flags[name] = true;
}

const ROOT_CONFIG = /^(?:package\.json|package-lock\.json|\.npmrc|tsconfig[^/]*\.json|eslint\.config\.[^/]+|vite\.config\.[^/]+|next\.config\.[^/]+|playwright\.config\.[^/]+|drizzle\.config\.[^/]+)$/;

function classify(path) {
  const p = path.replace(/^\.\//, '');
  // Cross-repository contract data and its tests. Checked before the
  // Markdown rule so contract SPEC.md files stay contract changes.
  if (p.startsWith('contracts/') || p.startsWith('tests/contracts/')) {
    enable(['contract', 'checks']);
  } else if (p.endsWith('.md') || p === 'LICENSE' || p.startsWith('licenses/')) {
    // Documentation only: no build, browser, self-host or contract job.
  } else if (/^scripts\/(?:package-selfhost|start-selfhost|publish-selfhost).*\.mjs$/.test(p)) {
    enable(['selfhost', 'checks']);
  } else if (p === 'Dockerfile' || p === '.dockerignore') {
    enable(['selfhost']);
  } else if (
    p.startsWith('.github/') || p.startsWith('scripts/') || p.startsWith('vendor/') ||
    p.startsWith('drizzle/') || p.startsWith('migration/') || ROOT_CONFIG.test(p)
  ) {
    enable(Object.keys(ALL));
  } else if (p === 'proxy.ts' || /^middleware\./.test(p)) {
    // The same-origin proxy runs in both builds and fronts the BFF.
    enable(Object.keys(ALL));
  } else if (p.startsWith('lib/generated/') || p.startsWith('app/api/')) {
    // Shared contract types and BFF routes. Both ship in the self-host
    // build too, so the standalone smoke must cover them.
    enable(['public', 'checks', 'browser', 'selfhost', 'contract']);
  } else if (p.startsWith('lib/runtime/')) {
    // The Node runtime is self-host only, but the contract job imports
    // and executes parts of lib/ directly.
    enable(['selfhost', 'checks', 'contract']);
  } else if (p === 'instrumentation.ts') {
    enable(['public', 'checks', 'selfhost']);
  } else if (
    p === 'tests/helpers/private-standalone-smoke.mjs' ||
    p === 'tests/selfhost-publication.test.mjs' ||
    p === 'tests/node-runtime.test.mjs' ||
    p === 'tests/private-auth.test.mjs'
  ) {
    enable(['selfhost', 'checks', 'contract']);
  } else if (p.startsWith('tests/built/')) {
    enable(['public', 'checks']);
  } else if (p.startsWith('tests/browser/')) {
    enable(['public', 'checks', 'browser']);
  } else if (p.startsWith('tests/helpers/') || p.startsWith('tests/fixtures/')) {
    // Shared test support: the contract job executes fixtures and
    // helpers against the pinned backend and Windows trees.
    enable(['public', 'checks', 'browser', 'contract']);
  } else if (p.startsWith('tests/legacy/')) {
    enable(['public', 'checks', 'contract']);
  } else if (p.startsWith('tests/')) {
    enable(['public', 'checks', 'browser']);
  } else if (p.startsWith('lib/')) {
    // lib/ is imported by the app, the BFF, the contract tests and the
    // self-host runtime alike.
    enable(['public', 'checks', 'browser', 'selfhost', 'contract']);
  } else if (p.startsWith('app/') || p.startsWith('public/')) {
    // Shipped in both builds; the self-host webpack build and smoke
    // cover this surface.
    enable(['public', 'checks', 'browser', 'selfhost']);
  } else {
    // Unknown path inside the Web workspace: run everything rather than
    // guessing it is inert.
    enable(Object.keys(ALL));
  }
}

const WEB_PREFIX = 'web/';
// Root files that belong to Web CI rather than to Core. A change to any of
// them can change every Web job, so it routes like an unknown web/ path.
const WEB_CI_FILES = new Set([
  '.github/actions/setup-node-env/action.yml',
  '.github/scripts/install-playwright-chromium.sh',
  '.github/scripts/web-classify-ci-changes.mjs',
  '.github/workflows/web.yml',
  '.github/workflows/web-dependency-audit.yml',
  '.github/workflows/web-release.yml',
  // Shared with the Web release script, which runs it before recording a
  // workbench archive; a change here can change every Web job's verdict.
  'src/wuwaterm/workbench_archive.py',
]);

function classifyRepositoryPath(path) {
  const p = path.replace(/^\.\//, '');
  if (p.startsWith(WEB_PREFIX)) {
    classify(p.slice(WEB_PREFIX.length));
  } else if (WEB_CI_FILES.has(p)) {
    enable(Object.keys(ALL));
  }
  // Anything else is a Core or root-tooling change. It neither enables a Web
  // job nor counts as an unknown Web path.
}

const args = process.argv.slice(2);
let files;
if (args[0] === '--all') {
  enable(Object.keys(ALL));
  files = [];
} else {
  const text = args[0] === '--files' ? readFileSync(args[1], 'utf8') : readFileSync(0, 'utf8');
  files = text.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  if (files.length === 0) enable(Object.keys(ALL));
  for (const file of files) classifyRepositoryPath(file);
}

// Invariants the workflow relies on: contract changes also run the
// unit/built checks, and `checks`/`browser` consume the public artifact.
if (flags.contract) flags.checks = true;
if (flags.checks || flags.browser) flags.public = true;

for (const name of ['public', 'checks', 'browser', 'selfhost', 'contract']) {
  console.log(`${name}=${flags[name]}`);
}
console.error(
  `web-classify-ci-changes: files=${files.length} public=${flags.public} checks=${flags.checks} ` +
  `browser=${flags.browser} selfhost=${flags.selfhost} contract=${flags.contract}`,
);
