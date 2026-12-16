// Stage a public Sites deployment without dropping the previous version's
// hashed JavaScript chunks.
//
// Sites serves one immutable deployment at a time. A tab, a back/forward entry
// or a refresh already in flight can still hold the previous HTML after a
// switch and then ask for the previous chunks by their content-hashed names.
// When those URLs 404 the old page fails to load, and reloading it by hand
// discards page state, so an unsaved manuscript is at risk. Before deploying a
// new `public-build-dist` artifact this script adds the previous artifact's
// unique hashed JS chunks to it.
//
// It is deliberately narrow:
//   * only regular files directly in client/_next/static/chunks whose name is
//     an eight-character content hash plus .js are considered; server output,
//     manifests, maps, CSS, workers, directories and symlinks are never copied,
//   * an existing path is never overwritten (COPYFILE_EXCL): equal bytes are
//     left alone, different bytes abort before anything is written,
//   * it resolves the two reference shapes the public artifact uses: entries
//     of both entry manifests (client-root relative) and relative JavaScript
//     imports inside every previous chunk. Other reference shapes are not
//     claimed.
//
// When the previous CI artifact has expired, pass a retained copy of its
// client tree (client/_next/static/chunks plus the entry manifest) instead.
// Keep one generation only: after a deployment, replace the retained copy with
// the new artifact's client tree; never feed a retained set forward twice.
//
// Do not reuse the previous artifact when that version was withdrawn for a
// security reason (a vulnerable or malicious chunk, a leaked secret). Deploy
// the new artifact alone, or remove the affected files first.
//
// Usage:
//   node web/scripts/stage-sites-dist.mjs \
//     --current /tmp/sites-48/public-build-dist \
//     --previous /tmp/sites-47/public-build-dist
//   node web/scripts/stage-sites-dist.mjs ... --dry-run

import { createHash } from 'node:crypto';
import { constants, copyFileSync, lstatSync, readFileSync, readdirSync, realpathSync } from 'node:fs';
import { join, posix, resolve } from 'node:path';
import { parseArgs } from 'node:util';

const CHUNK_DIRECTORY = 'client/_next/static/chunks';
const ENTRY_MANIFEST = 'client/vinext-client-entry-manifest.json';
// Next emits one eight-character content hash per chunk, e.g. CRHdVyMT.js.
// A name outside that shape is not a hashed chunk and is never carried over.
const HASHED_CHUNK = /^[A-Za-z0-9_-]{8}\.js$/u;
const CHUNK_IMPORT = /\.{1,2}\/[A-Za-z0-9_.-]+\.js/gu;

class StageError extends Error {}
const fail = message => { throw new StageError(message); };
const digest = bytes => createHash('sha256').update(bytes).digest('hex');

function requireRoot(directory, label) {
  const root = resolve(directory);
  const stats = lstatSync(root, { throwIfNoEntry: false });
  if (!stats) fail(`${label}: ${root} does not exist`);
  if (stats.isSymbolicLink() || !stats.isDirectory()) fail(`${label}: ${root} is not a real directory`);
  return root;
}

function requireRealDirectory(root, relative, label) {
  let path = root;
  for (const segment of relative.split('/').filter(segment => segment !== '.')) {
    path = join(path, segment);
    const stats = lstatSync(path, { throwIfNoEntry: false });
    if (!stats) fail(`${label}: ${relative} is missing (pass an extracted public-build-dist artifact)`);
    if (stats.isSymbolicLink() || !stats.isDirectory()) fail(`${label}: ${relative} is not a real directory`);
  }
  return path;
}

function currentChunkNames(root, label) {
  return new Set(readdirSync(requireRealDirectory(root, CHUNK_DIRECTORY, label)));
}

// The previous chunks are read once and kept in memory: the plan, the
// reference check and the digest report all reuse the same bytes.
function readChunks(root, label) {
  const directory = requireRealDirectory(root, CHUNK_DIRECTORY, label);
  const chunks = new Map();
  for (const entry of readdirSync(directory, { withFileTypes: true })) {
    const relative = `${CHUNK_DIRECTORY}/${entry.name}`;
    if (entry.isSymbolicLink()) fail(`${label}: ${relative} is a symlink`);
    if (!entry.isFile()) fail(`${label}: ${relative} is not a regular file`);
    if (!HASHED_CHUNK.test(entry.name)) fail(`${label}: ${relative} is not a content-hashed JavaScript chunk`);
    chunks.set(entry.name, readFileSync(join(directory, entry.name)));
  }
  if (chunks.size === 0) fail(`${label}: the artifact has no hashed JavaScript chunks`);
  return chunks;
}

function readEntryManifest(root, label) {
  requireRealDirectory(root, 'client', label);
  const path = join(root, ENTRY_MANIFEST);
  const stats = lstatSync(path, { throwIfNoEntry: false });
  if (!stats || stats.isSymbolicLink() || !stats.isFile()) {
    fail(`${label}: ${ENTRY_MANIFEST} is missing or not a regular file`);
  }
  const bytes = readFileSync(path);
  let document;
  try {
    document = JSON.parse(bytes.toString('utf8'));
  } catch (error) {
    fail(`${label}: ${ENTRY_MANIFEST} is not valid JSON (${error.message})`);
  }
  const references = new Set();
  const visit = value => {
    if (typeof value === 'string') {
      if (value.startsWith('_next/static/')) references.add(value);
    } else if (Array.isArray(value)) {
      value.forEach(visit);
    } else if (value && typeof value === 'object') {
      Object.values(value).forEach(visit);
    }
  };
  visit(document);
  if (references.size === 0) fail(`${label}: ${ENTRY_MANIFEST} names no static assets`);
  return { bytes, references };
}

function plan(currentRoot, currentNames, previousChunks) {
  const additions = [];
  const retained = [];
  for (const [name, sourceBytes] of previousChunks) {
    if (!currentNames.has(name)) {
      additions.push({ name, sourceBytes });
      continue;
    }
    const target = join(currentRoot, CHUNK_DIRECTORY, name);
    const stats = lstatSync(target, { throwIfNoEntry: false });
    if (!stats || stats.isSymbolicLink() || !stats.isFile()) {
      fail(`current: ${CHUNK_DIRECTORY}/${name} exists and is not a regular file`);
    }
    const targetBytes = readFileSync(target);
    if (!targetBytes.equals(sourceBytes)) {
      fail(`chunk ${name} exists in both artifacts with different content `
        + `(previous ${digest(sourceBytes)}, current ${digest(targetBytes)}); refusing to mix generations`);
    }
    retained.push(name);
  }
  return { additions, retained };
}

// A manifest reference is client-root relative; a chunk import is relative to
// the importing chunk. Both are normalized inside the artifact, never outside.
function resolveReference(root, reference, from, source) {
  if (reference.includes('\\') || reference.startsWith('/')) {
    fail(`${source}: unsafe static reference ${reference}`);
  }
  const relative = posix.normalize(posix.join(from, reference));
  if (relative === '..' || relative.startsWith('../') || relative === '.') {
    fail(`${source}: static reference ${reference} escapes the artifact`);
  }
  return { relative, path: join(root, ...relative.split('/')) };
}

function collectReferences(previousChunks, previousEntry, currentEntry) {
  const references = [];
  const add = (source, from, values) => {
    for (const reference of values) references.push({ source, from, reference });
  };
  add('previous entry', 'client', previousEntry.references);
  add('current entry', 'client', currentEntry.references);
  for (const [name, bytes] of previousChunks) {
    add(`previous chunk ${name}`, CHUNK_DIRECTORY, [...bytes.toString('utf8').matchAll(CHUNK_IMPORT)].map(m => m[0]));
  }
  return references;
}

// Each distinct target is checked once; `planned` names the chunks this run
// will add, so a dry run checks the same set a real run ends with.
function checkCoverage(root, references, planned) {
  const checked = new Set();
  for (const { source, from, reference } of references) {
    const { relative, path } = resolveReference(root, reference, from, source);
    if (checked.has(relative)) continue;
    if (!planned.has(relative)) {
      const stats = lstatSync(path, { throwIfNoEntry: false });
      if (!stats || stats.isSymbolicLink() || !stats.isFile()) {
        fail(`${source}: ${reference} does not resolve to a regular file in the staged artifact`);
      }
    }
    checked.add(relative);
  }
  return checked.size;
}

function main() {
  const { values } = parseArgs({
    options: {
      current: { type: 'string' },
      previous: { type: 'string' },
      'dry-run': { type: 'boolean', default: false },
    },
  });
  if (!values.current || !values.previous) {
    fail('usage: node web/scripts/stage-sites-dist.mjs --current DIR --previous DIR [--dry-run]');
  }
  const currentRoot = requireRoot(values.current, 'current');
  const previousRoot = requireRoot(values.previous, 'previous');
  if (realpathSync(currentRoot) === realpathSync(previousRoot)) fail('--current and --previous are the same directory');

  const currentNames = currentChunkNames(currentRoot, 'current');
  const previousChunks = readChunks(previousRoot, 'previous');
  const previousEntry = readEntryManifest(previousRoot, 'previous');
  const currentEntry = readEntryManifest(currentRoot, 'current');
  const { additions, retained } = plan(currentRoot, currentNames, previousChunks);

  // A retained set that was replaced by an already staged directory has the
  // new manifest but still holds older chunks; taking them would carry the
  // generation before the previous one forward again.
  if (previousEntry.bytes.equals(currentEntry.bytes) && additions.length > 0) {
    fail('previous and current share an entry manifest but previous has chunks current lacks; '
      + 'previous looks like an already-staged directory, so pass the original previous artifact');
  }

  const planned = new Set(additions.map(({ name }) => `${CHUNK_DIRECTORY}/${name}`));
  const references = collectReferences(previousChunks, previousEntry, currentEntry);
  const covered = checkCoverage(currentRoot, references, planned);
  const bytes = additions.reduce((sum, { sourceBytes }) => sum + sourceBytes.length, 0);
  for (const { name, sourceBytes } of additions) {
    console.log(`  ${values['dry-run'] ? 'would add' : 'add'} ${CHUNK_DIRECTORY}/${name} `
      + `${sourceBytes.length} bytes sha256 ${digest(sourceBytes)}`);
  }
  if (values['dry-run']) {
    console.log(`stage-sites-dist: ${additions.length} chunk(s), ${bytes} bytes to add; `
      + `${retained.length} previous chunk(s) unchanged; ${covered} distinct reference(s) covered (dry run)`);
    return;
  }

  for (const { name, sourceBytes } of additions) {
    const target = join(currentRoot, CHUNK_DIRECTORY, name);
    copyFileSync(join(previousRoot, CHUNK_DIRECTORY, name), target, constants.COPYFILE_EXCL);
    if (digest(readFileSync(target)) !== digest(sourceBytes)) fail(`copied chunk ${name} does not match its source`);
  }
  for (const relative of planned) {
    const stats = lstatSync(join(currentRoot, ...relative.split('/')));
    if (stats.isSymbolicLink() || !stats.isFile()) fail(`staged: ${relative} is not a regular file`);
  }
  console.log(`stage-sites-dist: ${additions.length} chunk(s), ${bytes} bytes added; `
    + `${retained.length} previous chunk(s) unchanged; ${covered} distinct reference(s) covered`);
}

try {
  main();
} catch (error) {
  if (!(error instanceof StageError)) throw error;
  console.error(`stage-sites-dist: ${error.message}`);
  process.exitCode = 1;
}
