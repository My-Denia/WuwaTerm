import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { test } from 'node:test';
import { checkCandidate, missingAssets } from '../scripts/publish-selfhost-release.mjs';

const hash = value => createHash('sha256').update(value).digest('hex');
const source = 'a'.repeat(40);
const tree = 'b'.repeat(40);
const repo = 'My-Denia/WuwaTerm-Web';

function candidate(prefix = '') {
  const tag = 'v0.1.0';
  const archiveBytes = Buffer.from('archive bytes');
  const suffix = prefix ? `prefix-${hash(prefix).slice(0, 12)}` : 'root';
  const archiveName = `wuwaterm-web-${tag}-linux-x64-${suffix}.tar.gz`;
  const info = { format: 'wuwaterm-web-selfhost-v1', tag, tag_status: 'proposed', version: '0.1.0',
    source_sha: source, source_base_sha: null, source_tree: tree, platform: 'linux-x64',
    build_node: 'v24.22.1', base_path: prefix,
    ci: { workflow: 'Web CI', run_id: '301', url: `https://github.com/${repo}/actions/runs/301` } };
  const buildInfoBytes = Buffer.from(JSON.stringify(info));
  const manifestBytes = Buffer.from(JSON.stringify({ ...info, archive: { name: archiveName, sha256: hash(archiveBytes) } }));
  const sumsBytes = Buffer.from(`${hash(archiveBytes)}  ${archiveName}\n${hash(manifestBytes)}  manifest.json\n`);
  return { files: { manifestBytes, sumsBytes, archiveBytes, buildInfoBytes },
    expected: { prefix, tag, version: '0.1.0', source, tree }, archiveName };
}

test('root and prefix candidates retain the archive and manifest bytes with variant checksums', () => {
  for (const prefix of ['', '/private']) {
    const { files, expected, archiveName } = candidate(prefix);
    const result = checkCandidate(files, expected);
    const variant = prefix ? 'prefix' : 'root';
    assert.equal(result.ciRun, '301');
    assert.deepEqual(result.assets.map(asset => asset.name), [archiveName, `manifest-${variant}.json`, `SHA256SUMS-${variant}`]);
    assert.deepEqual(result.assets[0].bytes, files.archiveBytes);
    assert.deepEqual(result.assets[1].bytes, files.manifestBytes);
    assert.equal(result.assets[2].bytes.toString(), `${hash(files.archiveBytes)}  ${archiveName}\n${hash(files.manifestBytes)}  manifest-${variant}.json\n`);
  }
});

test('candidate checks reject a changed archive, checksum, embedded metadata or prefix', () => {
  const { files, expected } = candidate('/private');
  assert.throws(() => checkCandidate({ ...files, archiveBytes: Buffer.from('changed') }, expected), /digest/);
  assert.throws(() => checkCandidate({ ...files, sumsBytes: Buffer.from('wrong') }, expected), /SHA256SUMS/);
  assert.throws(() => checkCandidate({ ...files, buildInfoBytes: Buffer.from('{}') }, expected), /BUILD-INFO/);
  assert.throws(() => checkCandidate(files, { ...expected, prefix: '/other' }), /metadata/);
  assert.throws(() => checkCandidate(files, { ...expected, tree: 'e'.repeat(40) }), /metadata/);
});

test('draft resumption adds only absent assets and refuses conflicting or incomplete published assets', () => {
  const expected = [
    { name: 'a.tar.gz', bytes: Buffer.from('archive') },
    { name: 'manifest-root.json', bytes: Buffer.from('manifest') },
  ];
  const uploaded = { ...expected[0], state: 'uploaded' };
  assert.deepEqual(missingAssets(expected, [uploaded], true), [expected[1]]);
  assert.deepEqual(missingAssets(expected, expected.map(asset => ({ ...asset, state: 'uploaded' })), false), []);
  assert.throws(() => missingAssets(expected, [uploaded], false), /missing/);
  assert.throws(() => missingAssets(expected, [{ ...uploaded, bytes: Buffer.from('different') }], true), /Conflicting/);
  assert.throws(() => missingAssets(expected, [uploaded, uploaded], true), /Conflicting/);
  assert.throws(() => missingAssets(expected, [{ name: 'extra', bytes: Buffer.alloc(0), state: 'uploaded' }], true), /Conflicting/);
});
