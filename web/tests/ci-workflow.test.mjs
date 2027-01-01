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

test('Web CI browser shards match LPT shard count, cover every spec once and produce unique artifact names', async () => {
  const jobs = parseJobs(ciSource);
  assert.ok(jobs.browser, 'browser job must exist');
  const matrixMatch = /^\s+shard:\s*\[([^\]]+)\]/m.exec(jobs.browser);
  assert.ok(matrixMatch, 'browser job must define matrix.shard');
  const shards = matrixMatch[1].split(',').map(part => Number(part.trim()));
  assert.deepEqual(shards, shards.map((_, i) => i + 1), 'shards must be 1..N without gaps');

  const shardCmdMatch = /web-browser-shards\.mjs"\s+\$\{\{\s*matrix\.shard\s*\}\}\s+(\d+)/.exec(jobs.browser);
  assert.ok(shardCmdMatch, 'browser job must invoke web-browser-shards.mjs with matrix.shard and total');
  assert.equal(Number(shardCmdMatch[1]), shards.length, 'web-browser-shards.mjs total must match matrix.shard count');
  assert.match(jobs.browser, /npx playwright test "\$\{specs\[@\]\}"/, 'browser job must pass sharded specs to playwright test');

  const shardScript = fileURLToPath(new URL('../../.github/scripts/web-browser-shards.mjs', import.meta.url));
  const { discoverBrowserSpecs, partitionBrowserSpecs } = await import('../../.github/scripts/web-browser-shards.mjs');
  const allSpecs = discoverBrowserSpecs().map(name => `tests/browser/${name}`);
  assert.ok(allSpecs.length > 0, 'expected browser specs');
  const partitioned = partitionBrowserSpecs(discoverBrowserSpecs(), shards.length);
  assert.equal(partitioned.length, shards.length);
  const cliAssigned = [];
  for (const shard of shards) {
    const out = spawnSync(process.execPath, [shardScript, String(shard), String(shards.length)], { encoding: 'utf8' });
    assert.equal(out.status, 0, out.stderr);
    const listed = out.stdout.split(/\r?\n/).filter(Boolean);
    assert.deepEqual(listed, partitioned[shard - 1], `CLI shard ${shard} must match partitionBrowserSpecs`);
    assert.ok(listed.length > 0, `shard ${shard} must not be empty`);
    cliAssigned.push(...listed);
  }
  assert.equal(new Set(cliAssigned).size, cliAssigned.length, 'no browser spec may run twice across shards');
  assert.deepEqual([...cliAssigned].sort(), [...allSpecs].sort(), 'shards must partition every browser spec exactly once');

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

test('Web CI path classifier routes docs, app, contract, self-host and unknown changes fail-wide', () => {
  const classifierPath = fileURLToPath(new URL('../../.github/scripts/web-classify-ci-changes.mjs', import.meta.url));
  const run = (input, ...args) => {
    const result = spawnSync(process.execPath, [classifierPath, ...args], { input, encoding: 'utf8' });
    assert.equal(result.status, 0, result.stderr);
    return Object.fromEntries(result.stdout.split(/\r?\n/).filter(Boolean).map(line => {
      const [name, value] = line.split('=');
      return [name, value === 'true'];
    }));
  };
  const classify = paths => run(paths.map(p => `M\0${p}\0`).join(''), '--name-status');
  const unit = 'web/tests/workbench-v7.test.mjs';
  assert.deepEqual(run(`A\0${unit}\0M\0web/tests/ci-workflow.test.mjs\0`, '--name-status'), {
    public: true, checks: true, browser: false, selfhost: false, contract: false,
  });
  assert.deepEqual(classify([unit, 'web/tests/node-runtime.test.mjs']), {
    public: true, checks: true, browser: false, selfhost: true, contract: true,
  });
  for (const other of [
    'web/tests/browser/work.spec.mjs', 'web/tests/contracts/api.test.mjs', 'web/tests/helpers/mock.mjs',
    'web/tests/fixtures/data.json', 'web/tests/unknown.mjs', 'web/README.md', 'src/wuwaterm/app.py',
  ]) {
    assert.equal(classify([unit, other]).browser, true, other);
  }
  const all = run('', '--all');
  for (const diff of [`D\0${unit}\0`, `D\0${unit}\0A\0web/tests/new.test.mjs\0`,
    `R100\0${unit}\0web/tests/new.test.mjs\0`, `M\0${unit}`]) {
    assert.deepEqual(run(diff, '--name-status'), all);
  }
  assert.equal(run(unit).browser, true, 'paths alone cannot rule out a deletion');
  assert.equal(classify(['web/tests/private-auth.test.mjs', 'web/README.md']).browser, true);
  assert.equal(run('D\0src/wuwaterm/core.py\0', '--name-status').public, false);
  assert.deepEqual(run('', '--name-status', 'missing-diff'), all);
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
  assert.deepEqual(classify(['.github/scripts/web-browser-shards.mjs']), {
    public: true, checks: true, browser: true, selfhost: true, contract: true,
  });
  // The workbench archive reader is shared with the Web release script.
  assert.deepEqual(classify(['src/wuwaterm/workbench_archive.py']), {
    public: true, checks: true, browser: true, selfhost: true, contract: true,
  });
});
