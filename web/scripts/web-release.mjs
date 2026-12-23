// Assemble, verify and publish one Web product release (web-v*).
//
// The release reuses the Web CI outputs: the static workbench artifact of a
// successful Web CI run and the root/prefix self-host packages. The installer
// reads archive.name, base_path and tag from manifest-{root,prefix}.json; ci is
// provenance it does not read, but a release without it is refused.
//
// This script builds nothing. `assemble` binds the preflight source to the two
// candidates and writes the release set, `verify` re-checks a set, and
// `stage`/`finalize` reuse the publication helpers of publish-selfhost-release.mjs
// so a draft is only extended and a published release is only read. The
// workbench archive is packed deterministically and re-read from the real tar
// before it is recorded: its members, its workbench.json and the recorded
// digest and size all have to agree.
//
// Usage:
//   node web/scripts/web-release.mjs assemble --staging DIR --workbench DIR \
//     --output DIR --release-tag web-v0.18.0 --prefix /private \
//     --source SHA --tree SHA --version 0.18.0 --ci-run-id 301 \
//     --repo My-Denia/WuwaTerm --built-utc 2026-12-16T00:00:00Z
//   node web/scripts/web-release.mjs verify --release DIR --release-tag web-v0.18.0 \
//     --repo My-Denia/WuwaTerm
//   node web/scripts/web-release.mjs stage --release-dir DIR --tag web-v0.18.0 \
//     --source SHA --repo My-Denia/WuwaTerm
//   node web/scripts/web-release.mjs finalize --release-dir DIR --tag web-v0.18.0 \
//     --repo My-Denia/WuwaTerm

import { execFileSync, spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, readdirSync, writeFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import { checkCandidate, existingRelease, existingReleaseById, isPrerelease, request } from './publish-selfhost-release.mjs';

const FORMAT = 'wuwaterm-web-release-v1';
const SHA256 = /^[0-9a-f]{64}$/u;
const SHA40 = /^[0-9a-f]{40}$/u;
const VERSION = /^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$/u;
const UTC = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/u;
const PREFIX = /^(?:\/[A-Za-z0-9_-]+)+$/u;
const REPOSITORY = /^[^/]+\/[^/]+$/u;
const POSITIVE = /^[1-9]\d*$/u;

// The local workbench's build stamp. The values are the single published Core
// local-control protocol; a second protocol widens them here and in
// src/wuwaterm/core_cli.py together, never silently in one artifact.
const WORKBENCH_API_VERSION = 'v1';
const WORKBENCH_LOCAL_CONTROL_VERSION = 'local-v1';
// The archive reader is shared with Core: the same file validates a workbench
// archive here (as the producer) and in the standalone Core (as the consumer).
const WORKBENCH_ARCHIVE = fileURLToPath(new URL('../../src/wuwaterm/workbench_archive.py', import.meta.url));

const digest = bytes => createHash('sha256').update(bytes).digest('hex');
const check = (condition, message) => { if (!condition) throw new Error(message); };
const read = path => readFileSync(path);

function buildInfo(archiveBytes) {
  return execFileSync('tar', ['-xzOf', '-', 'bundle/BUILD-INFO.json'], { input: archiveBytes, maxBuffer: 8 * 1024 * 1024 });
}

function parseSums(bytes) {
  const entries = {};
  for (const line of bytes.toString('utf8').split('\n').filter(Boolean)) {
    const parts = line.split(/\s+/u);
    check(parts.length === 2 && SHA256.test(parts[0]) && !(parts[1] in entries), `bad checksum line: ${line}`);
    entries[parts[1]] = parts[0];
  }
  return entries;
}

function fileSet(directory, excluded = []) {
  return readdirSync(directory, { withFileTypes: true })
    .filter(entry => entry.isFile() && !excluded.includes(entry.name))
    .map(entry => entry.name)
    .sort();
}

function releaseAssets(directory) {
  return fileSet(directory).map(name => ({ name, bytes: read(join(directory, name)) }));
}

function inspectWorkbench(bytes, version) {
  // spawnSync keeps the spawn error itself, and only stderr or the exit status
  // is reported; -I isolates the interpreter from the caller's environment.
  // The reader is a file in this repository, not inline source, so a failure
  // message can never be mistaken for the archive's own complaint.
  const result = spawnSync('python3', ['-I', WORKBENCH_ARCHIVE,
    '--api-version', WORKBENCH_API_VERSION,
    '--local-control-version', WORKBENCH_LOCAL_CONTROL_VERSION,
    '--expected-version', version], { input: bytes, maxBuffer: 8 * 1024 * 1024 });
  if (result.error && result.status === null && result.signal === null) throw result.error;
  if (result.status !== 0) {
    const stderr = result.stderr?.toString('utf8').trim();
    throw new Error(stderr || `the workbench archive check exited ${result.status ?? result.signal}`);
  }
  if (result.error) throw result.error;
  return JSON.parse(result.stdout.toString('utf8'));
}

// Recursively list the regular files of the Web CI workbench artifact. Any
// other entry (a directory is recursed, a link is not accepted) never reaches
// the archive.
function workbenchMembers(directory, prefix = '') {
  const members = [];
  for (const entry of readdirSync(join(directory, prefix), { withFileTypes: true })) {
    const name = prefix ? `${prefix}/${entry.name}` : entry.name;
    if (entry.isDirectory()) members.push(...workbenchMembers(directory, name));
    else if (entry.isFile()) members.push(name);
    else throw new Error(`the Web CI workbench artifact has a non-regular file: ${name}`);
  }
  return members.sort();
}

// Fixed order and metadata keep the archive reproducible; the explicit file
// list keeps directory entries out, so every member is a regular file.
function packWorkbench(directory, archive) {
  const members = workbenchMembers(directory);
  check(members.length > 0, 'the Web CI workbench artifact is empty');
  execFileSync('tar', ['--sort=name', '--mtime=@0', '--owner=0', '--group=0', '--numeric-owner',
    '-C', directory, '--null', '--files-from=-', '-czf', archive], { input: `${members.join('\0')}\0` });
}

function releaseDescription(document) {
  const notes = new URL(`../releases/${document.version}.md`, import.meta.url);
  if (existsSync(notes)) return readFileSync(notes, 'utf8').trim();

  // Published releases without versioned notes must still verify byte for byte.
  return `WuwaTerm Web ${document.product_tag} (${document.release_tag})\n\n`
    + `Self-host root and ${document.selfhost.prefix.base_path} bundles plus the static workbench from Web CI run ${document.ci.run_id}. `
    + 'This release is not marked latest; Core releases keep that marker.\n\n'
    + `Source: ${document.source_commit}\nPlatform: ${document.platform}, built with Node ${document.build_node}\n\n`
    + 'Verify all assets with sha256sum -c SHA256SUMS, or one variant with sha256sum -c SHA256SUMS-root / SHA256SUMS-prefix. '
    + 'The installer reads archive.name, base_path and tag from manifest-root.json / manifest-prefix.json; ci is provenance only.\n\n'
    + 'This release deploys nothing and leaves the existing Sites/D1 delivery unchanged.\n';
}

// The candidate artifact names its manifest manifest.json. checkCandidate
// validates those bytes and returns the published manifest-{variant}.json
// assets, so the caller never renames or re-sums anything itself.
function candidate(directory, expected) {
  const manifestBytes = read(join(directory, 'manifest.json'));
  const manifest = JSON.parse(manifestBytes.toString('utf8'));
  const archiveName = manifest.archive?.name;
  check(typeof archiveName === 'string' && archiveName.length > 0, `${directory}: no archive name`);
  const archivePath = join(directory, archiveName);
  check(existsSync(archivePath), `${directory}: ${archiveName} is missing`);
  const archiveBytes = read(archivePath);
  return checkCandidate({
    manifestBytes,
    sumsBytes: read(join(directory, 'SHA256SUMS')),
    archiveBytes,
    buildInfoBytes: buildInfo(archiveBytes),
  }, expected);
}

export function assemble({ staging, workbench, output, releaseTag, prefix, source, tree, version, ciRunId, repo, builtUtc }) {
  check(UTC.test(builtUtc), 'built-utc is not an ISO UTC timestamp');
  check(PREFIX.test(prefix), 'the prefix is not a base path');
  check(SHA40.test(source) && SHA40.test(tree), 'the source identity is incomplete');
  check(VERSION.test(version), 'the version is malformed');
  check(POSITIVE.test(String(ciRunId)), 'the CI run id is not numeric');
  check(REPOSITORY.test(repo), 'the repository is not owner/name');
  check(releaseTag === `web-v${version}`, `release tag ${releaseTag} is not web-v${version}`);
  check(!existsSync(output) || readdirSync(output).length === 0, `${output}: output is not empty`);

  for (const variant of ['root', 'prefix']) {
    const manifest = JSON.parse(read(join(staging, variant, 'manifest.json')));
    check(manifest.source_sha === source && manifest.source_tree === tree && manifest.version === version,
      `${variant}: the bundle source is not the preflight source`);
    check(String(manifest.ci?.run_id) === String(ciRunId), `${variant}: the bundle CI receipt is not the preflight run`);
  }
  const root = candidate(join(staging, 'root'), { prefix: '', tag: `v${version}`, version, source, tree, repo });
  const prefixed = candidate(join(staging, 'prefix'), { prefix, tag: `v${version}`, version, source, tree, repo });

  mkdirSync(output, { recursive: true });
  const workbenchName = `wuwaterm-web-workbench-v${version}.tar.gz`;
  packWorkbench(workbench, join(output, workbenchName));
  const workbenchBytes = read(join(output, workbenchName));
  const stamp = inspectWorkbench(workbenchBytes, version);
  for (const asset of [...root.assets, ...prefixed.assets]) writeFileSync(join(output, asset.name), asset.bytes);

  const rootManifest = JSON.parse(read(join(output, 'manifest-root.json')));
  const prefixManifest = JSON.parse(read(join(output, 'manifest-prefix.json')));
  const document = {
    format: FORMAT,
    release_tag: releaseTag,
    product_tag: `v${version}`,
    version,
    source_commit: source,
    source_tree: tree,
    built_utc: builtUtc,
    platform: rootManifest.platform,
    build_node: rootManifest.build_node,
    ci: rootManifest.ci,
    workbench: {
      archive: workbenchName,
      sha256: digest(workbenchBytes),
      size: workbenchBytes.length,
      format: stamp.format,
      version: stamp.version,
      api_version: stamp.api_version,
      local_control_version: stamp.local_control_version,
    },
    selfhost: {
      root: { manifest: 'manifest-root.json', archive: rootManifest.archive.name, sha256: rootManifest.archive.sha256, base_path: '' },
      prefix: { manifest: 'manifest-prefix.json', archive: prefixManifest.archive.name, sha256: prefixManifest.archive.sha256, base_path: prefix },
    },
  };
  writeFileSync(join(output, 'web-release-manifest.json'), `${JSON.stringify(document, null, 2)}\n`);
  writeFileSync(join(output, 'SHA256SUMS'), fileSet(output, ['SHA256SUMS'])
    .map(name => `${digest(read(join(output, name)))}  ${name}\n`).join(''));
  return verify({ release: output, releaseTag, repo });
}

export function verify({ release, releaseTag, repo }) {
  check(REPOSITORY.test(repo), 'the repository is not owner/name');
  const document = JSON.parse(read(join(release, 'web-release-manifest.json')));
  check(document.format === FORMAT, 'unexpected release manifest format');
  check(document.release_tag === releaseTag, 'the release manifest names another tag');
  const { version, product_tag: productTag, source_commit: source, source_tree: tree } = document;
  check(VERSION.test(version || '') && productTag === `v${version}` && releaseTag === `web-v${version}`,
    'the release identity is inconsistent');
  check(SHA40.test(source || '') && SHA40.test(tree || ''), 'the source identity is incomplete');
  check(document.platform === 'linux-x64', 'unexpected platform');
  check(/^v24\./u.test(document.build_node || ''), 'the release was not built with Node 24');
  check(UTC.test(document.built_utc || ''), 'built-utc is not an ISO UTC timestamp');
  check(document.ci?.workflow === 'Web CI' && POSITIVE.test(String(document.ci.run_id)), 'the release records no Web CI receipt');
  check(document.ci.url === `https://github.com/${repo}/actions/runs/${document.ci.run_id}`,
    'the Web CI receipt does not name this repository and run');
  check(document.workbench?.archive === `wuwaterm-web-workbench-v${version}.tar.gz`,
    'the workbench archive is not the fixed version name');
  check(SHA256.test(document.workbench?.sha256 || ''), 'the workbench digest is malformed');
  check(Number.isSafeInteger(document.workbench?.size) && document.workbench.size > 0,
    'the workbench size is malformed');

  const root = document.selfhost?.root || {};
  const prefix = document.selfhost?.prefix || {};
  check(root.manifest === 'manifest-root.json' && prefix.manifest === 'manifest-prefix.json',
    'the self-host manifests are not named for publication');
  check(root.base_path === '' && PREFIX.test(prefix.base_path || ''), 'the self-host base paths are invalid');
  const expected = [
    'SHA256SUMS', 'SHA256SUMS-root', 'SHA256SUMS-prefix',
    'manifest-root.json', 'manifest-prefix.json', 'web-release-manifest.json',
    document.workbench?.archive, root.archive, prefix.archive,
  ].sort();
  check(JSON.stringify(fileSet(release)) === JSON.stringify(expected), 'the release file set is not the expected nine files');
  const sums = parseSums(read(join(release, 'SHA256SUMS')));
  const names = fileSet(release, ['SHA256SUMS']);
  check(JSON.stringify(names) === JSON.stringify(Object.keys(sums).sort()), 'the release file set differs from SHA256SUMS');
  // Read every asset once. The digests below, each variant record and its
  // embedded BUILD-INFO all reuse these bytes instead of reopening archives.
  const bytes = new Map(names.map(name => [name, read(join(release, name))]));
  const digests = new Map(names.map(name => [name, digest(bytes.get(name))]));
  for (const name of names) check(digests.get(name) === sums[name], `${name}: digest differs`);

  for (const [variant, record] of [['root', root], ['prefix', prefix]]) {
    check(digests.get(record.archive) === record.sha256, `${variant}: the archive digest differs from the release manifest`);
    check(sums[record.archive] === record.sha256, `${variant}: the archive digest differs from SHA256SUMS`);
    const result = checkCandidate({
      manifestBytes: bytes.get(record.manifest),
      sumsBytes: bytes.get(`SHA256SUMS-${variant}`),
      archiveBytes: bytes.get(record.archive),
      buildInfoBytes: buildInfo(bytes.get(record.archive)),
    }, { prefix: record.base_path, tag: productTag, version, source, tree, repo, manifestName: record.manifest });
    check(result.ciRun === String(document.ci.run_id), `${variant}: the manifest CI receipt differs from the release`);
  }
  check(digests.get(document.workbench.archive) === document.workbench.sha256, 'the workbench archive digest differs');
  const workbenchBytes = bytes.get(document.workbench.archive);
  check(workbenchBytes.length === document.workbench.size, 'the workbench archive size differs');
  const stamp = inspectWorkbench(workbenchBytes, version);
  for (const field of ['format', 'version', 'api_version', 'local_control_version']) {
    check(document.workbench[field] === stamp[field],
      `the workbench ${field} differs from workbench.json`);
  }
  return document;
}

export async function stage({ releaseDir, tag, source, repo }) {
  check(process.env.GITHUB_REPOSITORY === repo, 'GITHUB_REPOSITORY differs from the requested repository');
  const document = verify({ release: releaseDir, releaseTag: tag, repo });
  check(document.source_commit === source, 'the candidate source is not the requested source');
  const name = `WuwaTerm Web ${document.product_tag}`;
  const body = releaseDescription(document);
  const assets = releaseAssets(releaseDir);
  let existing = await existingRelease(tag, name, body, assets);
  let createdId = null;
  if (!existing) {
    const created = await request(`https://api.github.com/repos/${repo}/releases`, {
      method: 'POST',
      body: { tag_name: tag, name, body, draft: true, prerelease: isPrerelease(tag) },
    });
    // The release list can lag a just-created draft and return nothing for
    // the tag, so creation is verified from this response and read back by
    // its id below. The POST is never retried: a lagging list must not be
    // read as a failed creation or create a second draft.
    check(Number.isSafeInteger(created?.id) && created.id > 0
      && created.tag_name === tag && created.name === name && created.body === body
      && created.prerelease === isPrerelease(tag) && created.draft === true,
      'the created draft release did not verify');
    createdId = created.id;
    existing = await existingReleaseById(createdId, tag, name, body, assets);
  }
  if (existing.release.draft) {
    for (const asset of existing.missing) {
      const uploaded = await request(
        `https://uploads.github.com/repos/${repo}/releases/${existing.release.id}/assets?name=${encodeURIComponent(asset.name)}`,
        { method: 'POST', body: asset.bytes },
      );
      check(uploaded?.name === asset.name, `the upload of ${asset.name} did not verify`);
    }
    // A draft this call created is read back by id again; resuming one that
    // predates this call keeps the tag-list read-back.
    existing = createdId === null
      ? await existingRelease(tag, name, body, assets)
      : await existingReleaseById(createdId, tag, name, body, assets);
    check(existing !== null && existing.release.draft && existing.missing.length === 0,
      'the draft does not hold every asset after upload');
  } else {
    check(existing.missing.length === 0, 'the published release is missing assets');
    console.log(`web-release: ${tag} is already published with every asset`);
  }
  console.log(`web-release: staged ${tag} (release ${existing.release.id}, draft ${existing.release.draft})`);
  return existing.release;
}

export async function finalize({ releaseDir, tag, repo }) {
  check(process.env.GITHUB_REPOSITORY === repo, 'GITHUB_REPOSITORY differs from the requested repository');
  const document = verify({ release: releaseDir, releaseTag: tag, repo });
  const name = `WuwaTerm Web ${document.product_tag}`;
  const body = releaseDescription(document);
  const assets = releaseAssets(releaseDir);
  let existing = await existingRelease(tag, name, body, assets);
  check(existing !== null, 'no release exists for the tag');
  check(existing.missing.length === 0, 'the release is missing assets');
  if (existing.release.draft) {
    // One write: publish, keep it out of "latest", and keep the prerelease
    // flag the tag implies.
    await request(`https://api.github.com/repos/${repo}/releases/${existing.release.id}`, {
      method: 'PATCH',
      body: { draft: false, make_latest: 'false', prerelease: isPrerelease(tag) },
    });
  }
  existing = await existingRelease(tag, name, body, assets);
  check(existing !== null && !existing.release.draft && existing.missing.length === 0,
    'the published release did not verify');
  const latest = await request(`https://api.github.com/repos/${repo}/releases/latest`, { optional: true });
  check(!latest || latest.tag_name !== tag, 'the Web release became the repository latest release');
  console.log(`web-release: ${tag} is published and not latest`);
  return existing.release;
}

async function main(argv) {
  const { values, positionals } = parseArgs({
    args: argv,
    allowPositionals: true,
    options: {
      staging: { type: 'string' }, workbench: { type: 'string' }, output: { type: 'string' },
      'release-tag': { type: 'string' }, prefix: { type: 'string' }, source: { type: 'string' },
      tree: { type: 'string' }, version: { type: 'string' }, 'ci-run-id': { type: 'string' },
      repo: { type: 'string' }, 'built-utc': { type: 'string' }, release: { type: 'string' },
      'release-dir': { type: 'string' }, tag: { type: 'string' },
    },
  });
  const [command] = positionals;
  if (command === 'assemble') {
    assemble({
      staging: values.staging, workbench: values.workbench, output: values.output,
      releaseTag: values['release-tag'], prefix: values.prefix, source: values.source,
      tree: values.tree, version: values.version, ciRunId: values['ci-run-id'],
      repo: values.repo, builtUtc: values['built-utc'],
    });
  } else if (command === 'verify') {
    verify({ release: values.release, releaseTag: values['release-tag'], repo: values.repo });
  } else if (command === 'stage') {
    await stage({ releaseDir: values['release-dir'], tag: values.tag, source: values.source, repo: values.repo });
  } else if (command === 'finalize') {
    await finalize({ releaseDir: values['release-dir'], tag: values.tag, repo: values.repo });
  } else {
    throw new Error('usage: web-release.mjs assemble|verify|stage|finalize ...');
  }
  console.log(`web-release: ${command} ok`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  main(process.argv.slice(2)).catch(error => {
    console.error(error.message);
    process.exitCode = 1;
  });
}
