import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const ciPath = fileURLToPath(new URL('../../.github/workflows/web.yml', import.meta.url));
const ciSource = readFileSync(ciPath, 'utf8');

function parseJobs(source) {
  const lines = source.split(/\r?\n/);
  const jobsIndex = lines.findIndex(line => line === 'jobs:');
  assert.notEqual(jobsIndex, -1, 'ci.yml must define top-level jobs:');
  const jobs = {};
  let currentName = null;
  let currentLines = [];
  for (let i = jobsIndex + 1; i < lines.length; i++) {
    const line = lines[i];
    if (/^[a-zA-Z0-9_-]+:/.test(line)) break;
    const match = /^  ([a-zA-Z0-9_-]+):\s*$/.exec(line);
    if (match) {
      if (currentName) jobs[currentName] = currentLines.join('\n');
      currentName = match[1];
      currentLines = [];
    } else if (currentName) {
      currentLines.push(line);
    }
  }
  if (currentName) jobs[currentName] = currentLines.join('\n');
  return jobs;
}

test('Web CI browser shards match --shard denominator and produce unique artifact names', () => {
  const jobs = parseJobs(ciSource);
  assert.ok(jobs.browser, 'browser job must exist');
  const matrixMatch = /^\s+shard:\s*\[([^\]]+)\]/m.exec(jobs.browser);
  assert.ok(matrixMatch, 'browser job must define matrix.shard');
  const shards = matrixMatch[1].split(',').map(part => Number(part.trim()));
  assert.deepEqual(shards, shards.map((_, i) => i + 1), 'shards must be 1..N without gaps');

  const shardCmdMatch = /npx playwright test --shard=\$\{\{\s*matrix\.shard\s*\}\}\/(\d+)/.exec(jobs.browser);
  assert.ok(shardCmdMatch, 'browser job must invoke playwright test with matrix.shard/total');
  assert.equal(Number(shardCmdMatch[1]), shards.length, 'playwright --shard total must match matrix.shard count');

  assert.match(
    jobs.browser,
    /name:\s*browser-results-shard-\$\{\{\s*matrix\.shard\s*\}\}/,
    'browser artifact upload must use a shard-unique name',
  );
});

test('Web CI aggregator job web gates all parallel web sub-jobs', () => {
  const jobs = parseJobs(ciSource);
  assert.ok(jobs.web, 'aggregator web job must exist');
  assert.match(jobs.web, /^\s+if:\s*\$\{\{\s*!cancelled\(\)\s*\}\}/m);

  const expectedSubJobs = Object.keys(jobs).filter(name => !['web', 'audit'].includes(name));
  assert.ok(expectedSubJobs.length > 0, 'expected at least one web sub-job');

  const needsMatch = /^\s+needs:\s*\[([^\]]+)\]/m.exec(jobs.web);
  assert.ok(needsMatch, 'web job must declare needs: [...]');
  const needs = needsMatch[1].split(',').map(part => part.trim());
  assert.deepEqual(needs.sort(), [...expectedSubJobs].sort());

  for (const subJob of expectedSubJobs) {
    assert.match(
      jobs.web,
      new RegExp(`\\$\\{\\{\\s*needs\\.${subJob}\\.result\\s*\\}\\}`),
      `web gate must inspect needs.${subJob}.result`,
    );
  }
});

test('Web CI builds the public artifact once and shares it with checks and browser shards', () => {
  const jobs = parseJobs(ciSource);
  assert.ok(jobs['build-public'], 'build-public job must exist');
  const publicBuilds = ciSource.match(/^\s+- run: npm run build$/gm) ?? [];
  assert.equal(publicBuilds.length, 1, 'the public build must run exactly once across the workflow');

  const uploadMatch = /uses: actions\/upload-artifact[^\n]*\n[^\n]*\n\s+name:\s*(\S+)/.exec(jobs['build-public']);
  assert.ok(uploadMatch, 'build-public must upload the public artifact');
  const artifactName = uploadMatch[1];
  for (const consumer of ['checks', 'browser']) {
    assert.ok(jobs[consumer], `${consumer} job must exist`);
    assert.match(jobs[consumer], new RegExp(`name:\\s*${artifactName}`), `${consumer} must download the shared public artifact`);
    assert.doesNotMatch(jobs[consumer], /npm run build(?::|\s|$)/, `${consumer} must not rebuild the public artifact`);
  }
  assert.doesNotMatch(jobs.checks, /build:selfhost/, 'checks must not run the self-host build');
  assert.ok(jobs.selfhost, 'selfhost job must exist');
  assert.match(jobs.selfhost, /npm run build:selfhost/, 'selfhost job must run the self-host build');
});

test('Web CI manual runs reuse the Web dependency audit workflow', () => {
  const jobs = parseJobs(ciSource);
  assert.ok(jobs.audit, 'audit job must exist');
  assert.match(jobs.audit, /uses:\s*\.\/\.github\/workflows\/web-dependency-audit\.yml/);
  assert.doesNotMatch(jobs.audit, /^\s+steps:/m, 'the audit must not be duplicated inline');
  assert.doesNotMatch(jobs.audit, /npm audit --json/, 'the audit must not be duplicated inline');
  assert.doesNotMatch(ciSource, /^\s{2}schedule:/m, 'the weekly run lives in web-dependency-audit.yml');
});

test('Web dependency audit is reusable, path-scoped and gates the whole tree for Dependabot, scheduled and manual runs', () => {
  const auditPath = fileURLToPath(new URL('../../.github/workflows/web-dependency-audit.yml', import.meta.url));
  const auditSource = readFileSync(auditPath, 'utf8');
  assert.match(auditSource, /^\s{2}workflow_call:/m, 'web.yml calls it through workflow_call');
  assert.match(
    auditSource,
    /group: web-dependency-audit-\$\{\{ github\.event_name \}\}-\$\{\{ github\.ref \}\}/,
    'the concurrency group must isolate events, or a weekly run cancels a push run',
  );
  assert.match(auditSource, /- web\/\.npmrc/, '.npmrc is a resolution input');
  assert.match(auditSource, /startsWith\(github\.head_ref, 'dependabot\/'\)/, 'Dependabot pull requests keep the whole-tree verdict');
  assert.match(auditSource, /--gate-all/, 'the whole-tree verdict gates every severity');
});

test('Web CI path classifier routes docs, app, contract, self-host and unknown changes fail-wide', () => {
  const classifierPath = fileURLToPath(new URL('../../.github/scripts/web-classify-ci-changes.mjs', import.meta.url));
  const classify = (paths) => {
    const result = spawnSync(process.execPath, [classifierPath], { input: paths.join('\n') + '\n', encoding: 'utf8' });
    assert.equal(result.status, 0, result.stderr);
    return Object.fromEntries(result.stdout.split(/\r?\n/).filter(Boolean).map(line => {
      const [name, value] = line.split('=');
      return [name, value === 'true'];
    }));
  };
  assert.deepEqual(classify(['web/README.md', 'web/docs/self-hosting.md']), {
    public: false, checks: false, browser: false, selfhost: false, contract: false,
  });
  assert.deepEqual(classify(['web/app/page.tsx']), {
    public: true, checks: true, browser: true, selfhost: true, contract: false,
  });
  assert.deepEqual(classify(['web/lib/wuwaterm-proxy.js']), {
    public: true, checks: true, browser: true, selfhost: true, contract: true,
  });
  assert.deepEqual(classify([]), {
    public: true, checks: true, browser: true, selfhost: true, contract: true,
  });
  assert.deepEqual(classify(['web/contracts/backend-ref.txt']), {
    public: true, checks: true, browser: false, selfhost: false, contract: true,
  });
  assert.deepEqual(classify(['web/scripts/package-selfhost.mjs']), {
    public: true, checks: true, browser: false, selfhost: true, contract: false,
  });
  assert.deepEqual(classify(['web/some-unrecognised/path.txt']), {
    public: true, checks: true, browser: true, selfhost: true, contract: true,
  });
  // A Core change is not a Web change: the Web jobs stay off rather than
  // running the full set. Only an unknown path inside web/, or an unreadable
  // list, is fail-wide.
  assert.deepEqual(classify(['src/wuwaterm/app.py', 'contracts/web-ref.txt']), {
    public: false, checks: false, browser: false, selfhost: false, contract: false,
  });
  assert.deepEqual(classify(['.github/workflows/web.yml']), {
    public: true, checks: true, browser: true, selfhost: true, contract: true,
  });
});
