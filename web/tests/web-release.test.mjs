// Behavior tests for the web-v* release assembly. They build synthetic
// self-host candidates with tar, so nothing here runs the Next build.

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';

const REPO = 'My-Denia/WuwaTerm';
process.env.GITHUB_REPOSITORY = REPO;
const { assemble, stage, verify } = await import('../scripts/web-release.mjs');
const { isPrerelease } = await import('../scripts/publish-selfhost-release.mjs');

const SOURCE = 'a'.repeat(40);
const TREE = 'b'.repeat(40);
const VERSION = '0.18.0';
const PRODUCT = `v${VERSION}`;
const RELEASE = `web-v${VERSION}`;
const UTC = '2026-12-16T00:00:00Z';
const CI = { workflow: 'Web CI', run_id: '301', url: `https://github.com/${REPO}/actions/runs/301` };
const WORKBENCH = {
  format: 'wuwaterm-workbench-v1',
  version: VERSION,
  api_version: 'v1',
  local_control_version: 'local-v1',
};

const digest = value => createHash('sha256').update(value).digest('hex');

function candidate(staging, variant, basePath, { ci = CI, source = SOURCE, version = VERSION } = {}) {
  const directory = join(staging, variant);
  const bundle = join(directory, 'bundle');
  mkdirSync(bundle, { recursive: true });
  writeFileSync(join(bundle, 'server.js'), `// ${variant}\n`);
  const info = {
    format: 'wuwaterm-web-selfhost-v1', tag: `v${version}`, tag_status: 'proposed', version,
    source_sha: source, source_base_sha: null, source_tree: TREE,
    source_export_excludes: ['.openai'], build_node: 'v24.22.2', platform: 'linux-x64',
    base_path: basePath, ci,
  };
  writeFileSync(join(bundle, 'BUILD-INFO.json'), JSON.stringify(info));
  const suffix = basePath ? `prefix-${digest(basePath).slice(0, 12)}` : 'root';
  const archiveName = `wuwaterm-web-v${version}-linux-x64-${suffix}.tar.gz`;
  execFileSync('tar', ['-czf', join(directory, archiveName), '-C', directory, 'bundle']);
  const archiveBytes = readFileSync(join(directory, archiveName));
  const manifestBytes = Buffer.from(`${JSON.stringify({ ...info, archive: { name: archiveName, sha256: digest(archiveBytes) } })}\n`);
  writeFileSync(join(directory, 'manifest.json'), manifestBytes);
  writeFileSync(join(directory, 'SHA256SUMS'),
    `${digest(archiveBytes)}  ${archiveName}\n${digest(manifestBytes)}  manifest.json\n`);
}

function workbenchTree(workbench, document = WORKBENCH) {
  mkdirSync(join(workbench, 'wasm'), { recursive: true });
  writeFileSync(join(workbench, 'index.html'), '<html></html>\n');
  writeFileSync(join(workbench, 'workbench.json'), `${JSON.stringify(document, null, 2)}\n`);
  writeFileSync(join(workbench, 'wasm', 'wuwaterm_text_kernel_wasm.wasm'), Buffer.from([0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00]));
}

function workspace(t, options = {}) {
  const root = mkdtempSync(join(tmpdir(), 'web-release-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const staging = join(root, 'staging');
  mkdirSync(staging, { recursive: true });
  candidate(staging, 'root', '', options);
  candidate(staging, 'prefix', '/private', options);
  const workbench = join(root, 'workbench');
  mkdirSync(workbench);
  workbenchTree(workbench, { ...WORKBENCH, version: options.version ?? VERSION });
  return { root, staging, workbench, output: join(root, 'release') };
}

function options(space, overrides = {}) {
  return {
    ...space, releaseTag: RELEASE, prefix: '/private', source: SOURCE, tree: TREE,
    version: VERSION, ciRunId: '301', repo: REPO, builtUtc: UTC, ...overrides,
  };
}

test('assemble binds the preflight source to both Next variants and the Web CI workbench', t => {
  const space = workspace(t);
  const document = assemble(options(space));
  assert.equal(document.release_tag, RELEASE);
  assert.equal(document.product_tag, PRODUCT);
  assert.equal(document.source_commit, SOURCE);
  assert.equal(document.ci.run_id, '301');
  assert.equal(document.selfhost.root.base_path, '');
  assert.equal(document.selfhost.prefix.base_path, '/private');
  assert.equal(document.workbench.format, 'wuwaterm-workbench-v1');
  assert.equal(document.workbench.version, VERSION);
  assert.equal(document.workbench.api_version, 'v1');
  assert.equal(document.workbench.local_control_version, 'local-v1');
  assert.equal(document.workbench.size, readFileSync(join(space.output, document.workbench.archive)).length);
  assert.equal(verify({ release: space.output, releaseTag: RELEASE, repo: REPO }).version, VERSION);
});

test('assemble refuses a source, a CI receipt or a prefix the candidate does not carry', t => {
  const space = workspace(t);
  assert.throws(() => assemble(options(space, { source: 'c'.repeat(40) })), /bundle source is not the preflight source/);
  assert.throws(() => assemble(options(space, { ciRunId: '302' })), /bundle CI receipt is not the preflight run/);
  assert.throws(() => assemble(options(space, { prefix: '/other' })), /Candidate metadata does not match/);
});

test('assemble refuses a bundle without a Web CI receipt', t => {
  const space = workspace(t, { ci: null });
  assert.throws(() => assemble(options(space)), /bundle CI receipt is not the preflight run/);
});

test('verify refuses another repository, an extra file and changed bytes', t => {
  const space = workspace(t);
  const document = assemble(options(space));
  assert.throws(() => verify({ release: space.output, releaseTag: RELEASE, repo: 'Other/Repository' }), /Web CI receipt does not name this repository and run/);
  writeFileSync(join(space.output, 'extra.txt'), 'extra\n');
  assert.throws(() => verify({ release: space.output, releaseTag: RELEASE, repo: REPO }), /expected nine files/);
  rmSync(join(space.output, 'extra.txt'));
  writeFileSync(join(space.output, document.workbench.archive), 'changed');
  assert.throws(() => verify({ release: space.output, releaseTag: RELEASE, repo: REPO }), /digest differs/);
});

test('a hyphen in the web-v prefix does not make a stable release a prerelease', () => {
  for (const stable of ['v0.17.0', 'web-v0.18.0']) assert.equal(isPrerelease(stable), false, stable);
  for (const prerelease of ['v0.18.0-rc.1', 'web-v0.18.0-rc.1']) assert.equal(isPrerelease(prerelease), true, prerelease);
});

test('assemble refuses a workbench stamp that is not the release protocol', t => {
  for (const [field, value] of [
    ['format', 'wuwaterm-workbench-v2'],
    ['version', '0.17.0'],
    ['api_version', 'v2'],
    ['local_control_version', 'local-v2'],
  ]) {
    const space = workspace(t);
    workbenchTree(space.workbench, { ...WORKBENCH, [field]: value });
    assert.throws(() => assemble(options(space)), /workbench/, `${field}=${value}`);
  }
});

test('assemble refuses a workbench without its required files', t => {
  const space = workspace(t);
  rmSync(join(space.workbench, 'wasm', 'wuwaterm_text_kernel_wasm.wasm'));
  assert.throws(() => assemble(options(space)), /has no wasm\/wuwaterm_text_kernel_wasm\.wasm/);
});

// Replace the recorded workbench archive with another tar and keep the
// release self-consistent (manifest digest/size and both SHA256SUMS lines), so
// verify has to reject the archive itself rather than a stale checksum.
function replaceWorkbench(space, archive) {
  const manifestPath = join(space.output, 'web-release-manifest.json');
  const document = JSON.parse(readFileSync(manifestPath, 'utf8'));
  const bytes = readFileSync(archive);
  writeFileSync(join(space.output, document.workbench.archive), bytes);
  document.workbench.sha256 = digest(bytes);
  document.workbench.size = bytes.length;
  writeFileSync(manifestPath, `${JSON.stringify(document, null, 2)}\n`);
  const sums = readFileSync(join(space.output, 'SHA256SUMS'), 'utf8').split('\n').filter(Boolean)
    .filter(line => !line.endsWith(`  ${document.workbench.archive}`) && !line.endsWith('  web-release-manifest.json'));
  sums.push(`${digest(bytes)}  ${document.workbench.archive}`);
  sums.push(`${digest(readFileSync(manifestPath))}  web-release-manifest.json`);
  writeFileSync(join(space.output, 'SHA256SUMS'), `${sums.join('\n')}\n`);
}

function prefixPair(space, file) {
  mkdirSync(join(space.root, 'other', 'a'), { recursive: true });
  writeFileSync(join(space.workbench, file), 'x');
  writeFileSync(join(space.root, 'other', 'a', 'b'), 'y');
}

// One tar of the workbench tree with a deliberate member defect. `prepare`
// creates the source entries the tar arguments name.
const malformed = [
  { name: 'directory', args: ['index.html', 'workbench.json', 'wasm'], expected: /not a regular file: wasm/ },
  { name: 'duplicate', args: ['./index.html', 'index.html'], expected: /duplicate member path: index\.html/ },
  // The member name is concrete, so neither the Python source nor the command
  // line can satisfy this assertion: it has to come from the checker's stderr.
  { name: 'escape', args: ['--transform=s,^,a/../,', 'index.html'], expected: /path traversal in member: a\/\.\.\/index\.html/ },
  {
    name: 'link',
    prepare: space => symlinkSync('index.html', join(space.workbench, 'link')),
    args: ['link'], expected: /not a regular file: link/,
  },
  {
    name: 'device',
    prepare: space => writeFileSync(join(space.workbench, 'CON'), 'x'),
    args: ['CON'], expected: /device name in member path/,
  },
  {
    name: 'control',
    prepare: space => writeFileSync(join(space.workbench, 'a\tb'), 'x'),
    args: ['a\tb'], expected: /control character in member path/,
  },
  {
    name: 'reserved',
    prepare: space => writeFileSync(join(space.workbench, 'ab:c'), 'x'),
    args: ['ab:c'], expected: /reserved character in member path/,
  },
  {
    name: 'trailing-dot',
    prepare: space => writeFileSync(join(space.workbench, 'a.'), 'x'),
    args: ['a.'], expected: /trailing dot or space in member path/,
  },
  // A file and a directory of the same name cannot both be unpacked: each
  // order, and the Windows case folding, is refused.
  {
    name: 'prefix-after-file',
    prepare: space => prefixPair(space, 'a'),
    args: space => ['a', '-C', join(space.root, 'other'), 'a/b'],
    expected: /directory prefix/,
  },
  {
    name: 'prefix-before-file',
    prepare: space => prefixPair(space, 'a'),
    args: space => ['-C', join(space.root, 'other'), 'a/b', '-C', space.workbench, 'a'],
    expected: /directory prefix/,
  },
  {
    name: 'prefix-casefold',
    prepare: space => prefixPair(space, 'A'),
    args: space => ['A', '-C', join(space.root, 'other'), 'a/b'],
    expected: /directory prefix/,
  },
  {
    name: 'sparse',
    prepare: space => execFileSync('truncate', ['-s', '1M', join(space.workbench, 'sparse.bin')]),
    args: ['--sparse', 'sparse.bin'], expected: /sparse member/,
  },
];

test('verify refuses a workbench archive with unsafe members', t => {
  for (const { name, args, expected, prepare } of malformed) {
    const space = workspace(t);
    assemble(options(space));
    prepare?.(space);
    const archive = join(space.root, `${name}.tar.gz`);
    const members = typeof args === 'function' ? args(space) : args;
    execFileSync('tar', ['-czf', archive, '-C', space.workbench, ...members]);
    replaceWorkbench(space, archive);
    assert.throws(() => verify({ release: space.output, releaseTag: RELEASE, repo: REPO }), expected, name);
  }
});

test('verify refuses a workbench size or stamp that differs from the archive', t => {
  for (const [field, value, expected] of [
    ['size', 1, /workbench archive size differs/],
    ['api_version', 'v2', /workbench api_version differs from workbench\.json/],
  ]) {
    const space = workspace(t);
    assemble(options(space));
    const manifestPath = join(space.output, 'web-release-manifest.json');
    const document = JSON.parse(readFileSync(manifestPath, 'utf8'));
    document.workbench[field] = value;
    writeFileSync(manifestPath, `${JSON.stringify(document, null, 2)}\n`);
    const sums = readFileSync(join(space.output, 'SHA256SUMS'), 'utf8').split('\n').filter(Boolean)
      .filter(line => !line.endsWith('  web-release-manifest.json'));
    sums.push(`${digest(readFileSync(manifestPath))}  web-release-manifest.json`);
    writeFileSync(join(space.output, 'SHA256SUMS'), `${sums.join('\n')}\n`);
    assert.throws(() => verify({ release: space.output, releaseTag: RELEASE, repo: REPO }), expected, field);
  }
});

// A no-network stand-in for the GitHub release endpoints stage uses. The
// release list can lag behind creation: lagFirstListAfterCreate hides the
// new draft from the first list read after the POST, as happened in run
// 49624061826 attempt 1, where the draft existed but the list returned []
// and stage reported that it was not created.
const ORIGINAL_FETCH = globalThis.fetch;

function mockGitHub(t, { lagFirstListAfterCreate = false, createdOverrides = {} } = {}) {
  const state = { posts: 0, uploads: [], release: null, assets: [], listsAfterCreate: 0 };
  const json = (value, status = 200) => ({
    ok: status >= 200 && status < 300, status,
    json: async () => value, arrayBuffer: async () => new ArrayBuffer(0),
  });
  const binary = bytes => {
    const copy = Uint8Array.from(bytes);
    return { ok: true, status: 200, json: async () => ({}), arrayBuffer: async () => copy.buffer };
  };
  t.after(() => { globalThis.fetch = ORIGINAL_FETCH; });
  globalThis.fetch = async (input, init = {}) => {
    const url = new URL(input);
    const path = url.pathname;
    const method = init.method || 'GET';
    if (method === 'POST' && path === `/repos/${REPO}/releases`) {
      state.posts += 1;
      const body = JSON.parse(init.body);
      state.release = {
        id: 4242, tag_name: body.tag_name, name: body.name, body: body.body,
        draft: body.draft, prerelease: body.prerelease, ...createdOverrides,
      };
      return json(state.release, 201);
    }
    if (method === 'POST' && /\/releases\/\d+\/assets$/u.test(path)) {
      const asset = {
        id: 9000 + state.uploads.length + 1, name: url.searchParams.get('name'),
        state: 'uploaded', bytes: Buffer.from(init.body),
      };
      state.assets.push(asset);
      state.uploads.push({ url: String(input), name: asset.name });
      return json({ id: asset.id, name: asset.name, state: asset.state }, 201);
    }
    if (method === 'GET' && path === `/repos/${REPO}/releases`) {
      if (state.release && lagFirstListAfterCreate) {
        state.listsAfterCreate += 1;
        if (state.listsAfterCreate === 1) return json([]);
      }
      return json(state.release ? [state.release] : []);
    }
    const download = path.match(/\/releases\/assets\/(\d+)$/u);
    if (method === 'GET' && download) {
      const asset = state.assets.find(stored => stored.id === Number(download[1]));
      return asset ? binary(asset.bytes) : json({ message: 'Not Found' }, 404);
    }
    if (method === 'GET' && /\/releases\/\d+\/assets$/u.test(path)) {
      return json(state.assets.map(asset => ({ id: asset.id, name: asset.name, state: asset.state })));
    }
    const single = path.match(/\/releases\/(\d+)$/u);
    if (method === 'GET' && single) {
      return state.release && state.release.id === Number(single[1])
        ? json(state.release) : json({ message: 'Not Found' }, 404);
    }
    throw new Error(`unexpected mock fetch: ${method} ${path}`);
  };
  return state;
}

test('stage uses the versioned Web release notes for 0.20.0', async t => {
  const version = '0.20.0';
  const tag = `web-v${version}`;
  const space = workspace(t, { version });
  assemble(options(space, { version, releaseTag: tag }));
  mockGitHub(t);
  const release = await stage({ releaseDir: space.output, tag, source: SOURCE, repo: REPO });
  const notes = new URL(`../releases/${version}.md`, import.meta.url);
  assert.equal(release.body, readFileSync(notes, 'utf8').trim());
});

test('stage uses the created draft id when the release list lags behind creation and refuses a wrong created target', async t => {
  const space = workspace(t);
  assemble(options(space));

  // The draft POST succeeds but the first list read after it is still empty.
  // Stage must verify and fill that draft by the POST response id, with
  // exactly one create POST, instead of reporting a failed creation.
  const lagging = mockGitHub(t, { lagFirstListAfterCreate: true });
  const release = await stage({ releaseDir: space.output, tag: RELEASE, source: SOURCE, repo: REPO });
  assert.equal(release.id, 4242);
  assert.equal(release.draft, true);
  assert.ok(release.body.startsWith(`WuwaTerm Web ${PRODUCT} (${RELEASE})\n\nSelf-host root`));
  assert.equal(lagging.posts, 1);
  assert.equal(lagging.listsAfterCreate, 0);
  assert.deepEqual(
    lagging.assets.map(asset => asset.name).sort(),
    readdirSync(space.output).sort(),
  );
  assert.ok(lagging.uploads.every(upload => upload.url.includes('/releases/4242/assets?name=')));

  // A create response naming a published release, or another tag, is not
  // the draft stage asked for: nothing may be uploaded to it.
  for (const createdOverrides of [{ draft: false }, { tag_name: 'web-v0.17.0' }]) {
    const wrong = mockGitHub(t, { createdOverrides });
    await assert.rejects(
      stage({ releaseDir: space.output, tag: RELEASE, source: SOURCE, repo: REPO }),
      /created draft release did not verify/,
    );
    assert.equal(wrong.posts, 1);
    assert.equal(wrong.uploads.length, 0);
  }
});

test('stage-sites-dist carries reachable previous chunks and hashed workers, skips identical ones, and refuses differing workers', t => {
  const root = mkdtempSync(join(tmpdir(), 'stage-sites-dist-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const script = new URL('../scripts/stage-sites-dist.mjs', import.meta.url).pathname;
  const previous = join(root, 'previous');
  const current = join(root, 'current');
  for (const dir of [previous, current]) {
    mkdirSync(join(dir, 'client/_next/static/chunks'), { recursive: true });
    mkdirSync(join(dir, 'client/_next/static/workers'), { recursive: true });
  }
  writeFileSync(join(previous, 'client/vinext-client-entry-manifest.json'), JSON.stringify({ entry: '_next/static/chunks/AAAAAAAA.js' }));
  writeFileSync(
    join(previous, 'client/_next/static/chunks/AAAAAAAA.js'),
    'const w1 = new URL("/_next/static/workers/523632f6-C8l7NQf2.js", ""+import.meta.url);\n'
      + 'const w2 = new URL("/_next/static/workers/b62af764-SAMEHASH.js", import.meta.url);\n',
  );
  writeFileSync(join(previous, 'client/_next/static/workers/523632f6-C8l7NQf2.js'), 'self.postMessage("old");\n');
  writeFileSync(join(previous, 'client/_next/static/workers/b62af764-SAMEHASH.js'), 'self.postMessage("shared");\n');
  writeFileSync(join(previous, 'client/_next/static/workers/deadbeef-UNUSED01.js'), 'self.postMessage("unused");\n');

  writeFileSync(join(current, 'client/vinext-client-entry-manifest.json'), JSON.stringify({ entry: '_next/static/chunks/BBBBBBBB.js' }));
  writeFileSync(join(current, 'client/_next/static/chunks/BBBBBBBB.js'), 'export const v = 2;\n');
  writeFileSync(join(current, 'client/_next/static/workers/b62af764-SAMEHASH.js'), 'self.postMessage("shared");\n');

  const first = execFileSync(process.execPath, [script, '--current', current, '--previous', previous], { encoding: 'utf8' });
  assert.match(first, /2 asset\(s\).*added; 1 reachable previous asset\(s\) unchanged/);
  assert.equal(readFileSync(join(current, 'client/_next/static/chunks/AAAAAAAA.js'), 'utf8').includes('523632f6-C8l7NQf2.js'), true);
  assert.equal(readFileSync(join(current, 'client/_next/static/workers/523632f6-C8l7NQf2.js'), 'utf8'), 'self.postMessage("old");\n');
  assert.equal(readdirSync(join(current, 'client/_next/static/workers')).sort().join(','), '523632f6-C8l7NQf2.js,b62af764-SAMEHASH.js');

  const rerun = execFileSync(process.execPath, [script, '--current', current, '--previous', previous], { encoding: 'utf8' });
  assert.match(rerun, /0 asset\(s\), 0 bytes added; 3 reachable previous asset\(s\) unchanged/);

  writeFileSync(join(current, 'client/_next/static/workers/b62af764-SAMEHASH.js'), 'self.postMessage("tampered");\n');
  assert.throws(
    () => execFileSync(process.execPath, [script, '--current', current, '--previous', previous], { stdio: 'pipe' }),
    /exists in both artifacts with different content/,
  );
});
