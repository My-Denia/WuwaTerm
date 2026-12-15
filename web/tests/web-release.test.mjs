// Behavior tests for the web-v* release assembly. They build synthetic
// self-host candidates with tar, so nothing here runs the Next build.

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';

const REPO = 'My-Denia/WuwaTerm';
process.env.GITHUB_REPOSITORY = REPO;
const { assemble, verify } = await import('../scripts/web-release.mjs');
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

function candidate(staging, variant, basePath, { ci = CI, source = SOURCE } = {}) {
  const directory = join(staging, variant);
  const bundle = join(directory, 'bundle');
  mkdirSync(bundle, { recursive: true });
  writeFileSync(join(bundle, 'server.js'), `// ${variant}\n`);
  const info = {
    format: 'wuwaterm-web-selfhost-v1', tag: PRODUCT, tag_status: 'proposed', version: VERSION,
    source_sha: source, source_base_sha: null, source_tree: TREE,
    source_export_excludes: ['.openai'], build_node: 'v24.22.2', platform: 'linux-x64',
    base_path: basePath, ci,
  };
  writeFileSync(join(bundle, 'BUILD-INFO.json'), JSON.stringify(info));
  const suffix = basePath ? `prefix-${digest(basePath).slice(0, 12)}` : 'root';
  const archiveName = `wuwaterm-web-${PRODUCT}-linux-x64-${suffix}.tar.gz`;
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
  writeFileSync(join(workbench, 'wasm', 'wuwaterm_text_kernel_wasm.wasm'), 'wasm\n');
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
  workbenchTree(workbench);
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

test('verify refuses a workbench archive with a directory, a link, a duplicate or an escape', t => {
  const cases = [
    ['directory', ['index.html', 'workbench.json', 'wasm'], /not a regular file: wasm/],
    ['duplicate', ['./index.html', 'index.html'], /duplicate member path: index.html/],
    ['escape', ['--transform=s,^,a/../,', 'index.html'], /path traversal in member/],
    ['link', ['link'], /not a regular file: link/],
  ];
  for (const [name, args, expected] of cases) {
    const space = workspace(t);
    assemble(options(space));
    if (name === 'link') symlinkSync('index.html', join(space.workbench, 'link'));
    const archive = join(space.root, `${name}.tar.gz`);
    execFileSync('tar', ['-czf', archive, '-C', space.workbench, ...args]);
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
