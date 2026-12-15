// Shared helpers for the Web release line.
//
// web-release.mjs assembles and publishes web-v* releases with these
// candidate, prerelease, GitHub request and existing-release checks. The old
// two-workflow promotion CLI is retired here: My-Denia/WuwaTerm-Web keeps its
// own copy for its releases, and this source has only the web-v* line.
import { createHash } from 'node:crypto';
import { isDeepStrictEqual } from 'node:util';

const LEGACY_REPO = 'My-Denia/WuwaTerm-Web';
const repo = process.env.GITHUB_REPOSITORY || LEGACY_REPO;
const apiRoot = `https://api.github.com/repos/${repo}`;
const digest = bytes => createHash('sha256').update(bytes).digest('hex');
const check = (condition, message) => { if (!condition) throw new Error(message); };
const positive = value => /^[1-9][0-9]*$/u.test(value || '');

// `web-v0.18.0` carries a hyphen in its prefix, so only the version part
// decides whether a tag is a prerelease. Works for `v*` and `web-v*`.
export function isPrerelease(tag) {
  return tag.replace(/^(?:web-)?v/u, '').includes('-');
}

export function checkCandidate({ manifestBytes, sumsBytes, archiveBytes, buildInfoBytes }, expected) {
  const manifest = JSON.parse(manifestBytes.toString('utf8'));
  const buildInfo = JSON.parse(buildInfoBytes.toString('utf8'));
  const { archive, ...info } = manifest;
  const expectedRepo = expected.repo || LEGACY_REPO;
  // The input sums name the candidate's own file (manifest.json); the output
  // assets always rename it for publication (manifest-{variant}.json).
  const inputManifestName = expected.manifestName || 'manifest.json';
  const suffix = expected.prefix ? `prefix-${digest(expected.prefix).slice(0, 12)}` : 'root';
  const archiveName = `wuwaterm-web-${expected.tag}-linux-x64-${suffix}.tar.gz`;
  check(isDeepStrictEqual(info, buildInfo), 'Manifest and BUILD-INFO differ');
  check(info.format === 'wuwaterm-web-selfhost-v1' && info.tag === expected.tag
    && info.tag_status === 'proposed' && info.version === expected.version
    && info.source_sha === expected.source && info.source_base_sha === null
    && info.source_tree === expected.tree && info.platform === 'linux-x64'
    && /^v24\./u.test(info.build_node || '') && info.base_path === expected.prefix
    && info.ci?.workflow === 'Web CI' && positive(info.ci.run_id)
    && info.ci.url === `https://github.com/${expectedRepo}/actions/runs/${info.ci.run_id}`,
  'Candidate metadata does not match the requested source, tag or prefix');
  check(archive?.name === archiveName && archive.sha256 === digest(archiveBytes),
    'Candidate archive name or digest does not match its manifest');
  const sums = `${archive.sha256}  ${archiveName}\n${digest(manifestBytes)}  ${inputManifestName}\n`;
  check(sumsBytes.toString('utf8') === sums, 'Candidate SHA256SUMS does not match the archive and manifest');
  const variant = expected.prefix ? 'prefix' : 'root';
  const outputManifestName = `manifest-${variant}.json`;
  const releaseSums = `${archive.sha256}  ${archiveName}\n${digest(manifestBytes)}  ${outputManifestName}\n`;
  return {
    ciRun: info.ci.run_id,
    assets: [
      { name: archiveName, bytes: archiveBytes },
      { name: outputManifestName, bytes: manifestBytes },
      { name: `SHA256SUMS-${variant}`, bytes: Buffer.from(releaseSums) },
    ],
  };
}

// Existing draft assets may be a matching subset; a published release must be complete.
// The caller downloads each existing asset before passing its bytes here.
export function missingAssets(expected, existing, draft) {
  const byName = new Map(expected.map(asset => [asset.name, asset]));
  check(byName.size === expected.length, 'Expected asset names are not unique');
  const seen = new Set();
  for (const asset of existing) {
    const wanted = byName.get(asset.name);
    check(wanted && !seen.has(asset.name) && asset.state === 'uploaded'
      && digest(asset.bytes) === digest(wanted.bytes), `Conflicting release asset: ${asset.name}`);
    seen.add(asset.name);
  }
  const missing = expected.filter(asset => !seen.has(asset.name));
  check(draft || missing.length === 0, 'Published release has missing assets');
  return missing;
}

export async function request(url, { method = 'GET', body, accept = 'application/vnd.github+json', binary = false, optional = false } = {}) {
  const response = await fetch(url, {
    method,
    headers: {
      Accept: accept, Authorization: `Bearer ${process.env.GH_TOKEN}`,
      'X-GitHub-Api-Version': '2022-11-28',
      ...(body && !Buffer.isBuffer(body) ? { 'Content-Type': 'application/json' } : {}),
      ...(Buffer.isBuffer(body) ? { 'Content-Type': 'application/octet-stream' } : {}),
    },
    body: body && !Buffer.isBuffer(body) ? JSON.stringify(body) : body,
  });
  if (optional && response.status === 404) return null;
  check(response.ok, `GitHub request failed: ${method} ${new URL(url).pathname} (${response.status})`);
  if (binary) return Buffer.from(await response.arrayBuffer());
  return response.json();
}

export async function pages(path) {
  const result = [];
  for (let page = 1; ; page += 1) {
    const entries = await request(`${apiRoot}${path}${path.includes('?') ? '&' : '?'}per_page=100&page=${page}`);
    check(Array.isArray(entries), 'Expected a paginated GitHub array');
    result.push(...entries);
    if (entries.length < 100) return result;
  }
}

// The metadata and asset checks every read-back path shares, whether the
// release was found by listing the tag or addressed by the id its creation
// response returned.
async function releaseWithAssets(release, tag, name, body, assets) {
  check(release.name === name && release.body === body && release.prerelease === isPrerelease(tag),
    'Existing release metadata conflicts with these candidates');
  const remoteAssets = await pages(`/releases/${release.id}/assets`);
  const downloaded = [];
  for (const asset of remoteAssets) {
    check(assets.some(expected => expected.name === asset.name), `Unexpected release asset: ${asset.name}`);
    downloaded.push({ ...asset, bytes: await request(`${apiRoot}/releases/assets/${asset.id}`, { accept: 'application/octet-stream', binary: true }) });
  }
  return { release, missing: missingAssets(assets, downloaded, release.draft) };
}

export async function existingRelease(tag, name, body, assets) {
  const releases = (await pages('/releases')).filter(release => release.tag_name === tag);
  check(releases.length <= 1, 'More than one release uses this tag');
  if (!releases.length) return null;
  return releaseWithAssets(releases[0], tag, name, body, assets);
}

// Read one release by id instead of by tag list. A list read right after a
// draft is created can lag the creation and return no release for the tag;
// the id from the creation response does not depend on that list.
export async function existingReleaseById(id, tag, name, body, assets) {
  const release = await request(`${apiRoot}/releases/${id}`);
  check(release?.id === id && release?.tag_name === tag, 'Existing release does not match this id and tag');
  return releaseWithAssets(release, tag, name, body, assets);
}
