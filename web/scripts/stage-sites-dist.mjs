// Stage a public Sites deployment without dropping the hashed JavaScript
// chunks the previous version still serves.
//
// Sites serves one immutable deployment at a time. A tab, a back/forward entry
// or a refresh already in flight can still hold the previous HTML after the
// switch; it asks for the previous entry chunks under their content-hashed
// names. Once those files are gone the page cannot boot and an unsaved
// manuscript is lost. Before deploying a new `public-build-dist` artifact,
// this script adds the unique hashed JS chunks of the previous artifact to it.
//
// It is deliberately narrow:
//   * only regular files directly in client/_next/static/chunks whose name is
//     a content hash plus .js are considered; server output, manifests, maps,
//     CSS, workers, directories and symlinks are never copied,
//   * an existing path is never overwritten (COPYFILE_EXCL): equal bytes are
//     left alone, different bytes abort before anything is written,
//   * every static reference of both entry manifests and of the retained
//     chunks must resolve in the staged directory.
//
// Do not reuse the previous artifact when that version was withdrawn for a
// security reason (a vulnerable or malicious chunk, a leaked secret). Deploy
// the new artifact alone, or remove the affected files first.
//
// Usage:
//   node web/scripts/stage-sites-dist.mjs --current DIR --previous DIR [--dry-run]

import { createHash } from 'node:crypto';
import { constants, copyFileSync, lstatSync, readFileSync, readdirSync, realpathSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { parseArgs } from 'node:util';

const CHUNK_DIRECTORY = 'client/_next/static/chunks';
const ENTRY_MANIFEST = 'client/vinext-client-entry-manifest.json';
// Next emits one eight-character content hash per chunk, e.g. CRHdVyMT.js.
// A name outside that shape is not a hashed chunk and is never carried over.
const HASHED_CHUNK = /^[A-Za-z0-9_-]{8}\.js$/u;
const STATIC_REFERENCE = /_next\/static\/(?:chunks|workers|css)\/[A-Za-z0-9_.-]+/gu;

class StageError extends Error {}
const fail = message => { throw new StageError(message); };
const digest = bytes => createHash('sha256').update(bytes).digest('hex');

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

function requireRoot(directory, label) {
  const root = resolve(directory);
  const stats = lstatSync(root, { throwIfNoEntry: false });
  if (!stats) fail(`${label}: ${root} does not exist`);
  if (stats.isSymbolicLink() || !stats.isDirectory()) fail(`${label}: ${root} is not a real directory`);
  return root;
}

function chunkNames(root, label) {
  const directory = requireRealDirectory(root, CHUNK_DIRECTORY, label);
  return readdirSync(directory, { withFileTypes: true }).map(entry => {
    const relative = `${CHUNK_DIRECTORY}/${entry.name}`;
    if (entry.isSymbolicLink()) fail(`${label}: ${relative} is a symlink`);
    if (!entry.isFile()) fail(`${label}: ${relative} is not a regular file`);
    if (!HASHED_CHUNK.test(entry.name)) fail(`${label}: ${relative} is not a content-hashed JavaScript chunk`);
    return entry.name;
  }).sort();
}

function entryReferences(root, label) {
  requireRealDirectory(root, 'client', label);
  const path = join(root, ENTRY_MANIFEST);
  const stats = lstatSync(path, { throwIfNoEntry: false });
  if (!stats || stats.isSymbolicLink() || !stats.isFile()) {
    fail(`${label}: ${ENTRY_MANIFEST} is missing or not a regular file`);
  }
  let document;
  try {
    document = JSON.parse(readFileSync(path, 'utf8'));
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
  return references;
}

function chunkReferences(bytes) {
  return new Set([...bytes.toString('utf8').matchAll(STATIC_REFERENCE)].map(match => match[0]));
}

// Client-relative references are joined under client/; nothing outside that
// tree is read, and a reference that tries to leave it is refused.
function referencePath(root, reference) {
  const segments = reference.split('/');
  if (reference.includes('\\') || segments.some(segment => segment === '' || segment === '.' || segment === '..')) {
    fail(`unsafe static reference: ${reference}`);
  }
  return join(root, 'client', ...segments);
}

function checkCoverage(root, sources, planned) {
  let checked = 0;
  for (const { label, references } of sources) {
    for (const reference of [...references].sort()) {
      if (!planned.has(reference)) {
        const path = referencePath(root, reference);
        const stats = lstatSync(path, { throwIfNoEntry: false });
        if (!stats || stats.isSymbolicLink() || !stats.isFile()) {
          fail(`${label}: ${reference} would not resolve in the staged directory`);
        }
      }
      checked += 1;
    }
  }
  return checked;
}

function plan(currentRoot, previousRoot) {
  const current = chunkNames(currentRoot, 'current');
  const previous = chunkNames(previousRoot, 'previous');
  if (current.length === 0) fail('current: the artifact has no hashed JavaScript chunks');
  if (previous.length === 0) fail('previous: the artifact has no hashed JavaScript chunks');
  const additions = [];
  const retained = [];
  for (const name of previous) {
    const source = join(previousRoot, CHUNK_DIRECTORY, name);
    const target = join(currentRoot, CHUNK_DIRECTORY, name);
    const sourceBytes = readFileSync(source);
    const targetStats = lstatSync(target, { throwIfNoEntry: false });
    if (!targetStats) {
      additions.push({ name, sourceBytes });
      continue;
    }
    if (targetStats.isSymbolicLink() || !targetStats.isFile()) {
      fail(`current: ${CHUNK_DIRECTORY}/${name} exists and is not a regular file`);
    }
    const targetBytes = readFileSync(target);
    if (targetBytes.equals(sourceBytes)) {
      retained.push(name);
      continue;
    }
    fail(`chunk ${name} exists in both artifacts with different content `
      + `(previous ${digest(sourceBytes)}, current ${digest(targetBytes)}); refusing to mix generations`);
  }
  return { additions, retained };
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

  const { additions, retained } = plan(currentRoot, previousRoot);
  const planned = new Set(additions.map(({ name }) => `_next/static/chunks/${name}`));
  const sources = [
    { label: 'previous entry', references: entryReferences(previousRoot, 'previous') },
    { label: 'current entry', references: entryReferences(currentRoot, 'current') },
    ...additions.map(({ name, sourceBytes }) => ({
      label: `previous chunk ${name}`,
      references: chunkReferences(sourceBytes),
    })),
  ];
  const covered = checkCoverage(currentRoot, sources, planned);

  const bytes = additions.reduce((sum, { sourceBytes }) => sum + sourceBytes.length, 0);
  for (const { name, sourceBytes } of additions) {
    console.log(`  ${values['dry-run'] ? 'would add' : 'add'} ${CHUNK_DIRECTORY}/${name} `
      + `${sourceBytes.length} bytes sha256 ${digest(sourceBytes)}`);
  }
  if (values['dry-run']) {
    console.log(`stage-sites-dist: ${additions.length} chunk(s), ${bytes} bytes to add; `
      + `${retained.length} previous chunk(s) already present with equal content; ${covered} static reference(s) covered (dry run)`);
    return;
  }

  for (const { name, sourceBytes } of additions) {
    const target = join(currentRoot, CHUNK_DIRECTORY, name);
    copyFileSync(join(previousRoot, CHUNK_DIRECTORY, name), target, constants.COPYFILE_EXCL);
    if (digest(readFileSync(target)) !== digest(sourceBytes)) fail(`copied chunk ${name} does not match its source`);
  }
  // The planned set is now on disk; re-checking reads the real staged tree.
  const staged = checkCoverage(currentRoot, sources, new Set());
  if (staged !== covered) fail(`reference coverage changed while staging (${covered} planned, ${staged} staged)`);
  console.log(`stage-sites-dist: ${additions.length} chunk(s), ${bytes} bytes added; `
    + `${retained.length} previous chunk(s) already present with equal content; ${staged} static reference(s) covered`);
}

try {
  main();
} catch (error) {
  if (!(error instanceof StageError)) throw error;
  console.error(`stage-sites-dist: ${error.message}`);
  process.exitCode = 1;
}
