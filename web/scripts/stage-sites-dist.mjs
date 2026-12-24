// Stage a public Sites deployment without dropping the previous version's
// hashed JavaScript chunks and workers.
//
// Sites serves one immutable deployment at a time. A tab, a back/forward entry
// or a refresh already in flight can still hold the previous HTML after a
// switch and then ask for the previous chunks or workers by their
// content-hashed names. When those URLs 404 the old page fails to load, and
// reloading it by hand discards page state, so an unsaved manuscript is at
// risk. Before deploying a new `public-build-dist` artifact this script adds
// the previous artifact's reachable hashed JS chunks and workers to it.
//
// The public Web is a Vite/vinext build. Starting at the previous version's
// client/vinext-client-entry-manifest.json, it walks quoted relative ESM
// specifiers (static, re-export and dynamic import) and `new URL(...,
// import.meta.url)` static asset references, keeping the hashed chunks under
// client/_next/static/chunks and hashed workers under
// client/_next/static/workers that the walk reaches. An asset the previous
// page cannot reach is not carried, and a visited set stops cycles (the real
// client graph has one).
//
// It is deliberately narrow:
//   * dependencies must stay under client/_next/static; anything else is
//     refused, as are symlinks and a same-named asset with different bytes,
//   * only regular, content-hashed .js chunks and workers are copied, and they
//     are written with the bytes already read from the previous artifact (flag
//     `wx`, so an existing path is never overwritten),
//   * non-JavaScript specifiers (./package.json, ./x.jsx, ./x.js.map) are not
//     dependencies and are ignored.
//
// When the previous CI artifact has expired, pass a retained copy of its
// client tree (client/_next/static plus the entry manifest) instead. Keep one
// generation only: the walk starts from that manifest, so an older generation
// already merged into the retained tree is not followed, but replace the
// retained copy after each deployment rather than growing it.
//
// Do not reuse the previous artifact when that version was withdrawn for a
// security reason (a vulnerable or malicious chunk, a leaked secret). Deploy
// the new artifact alone, or remove the affected files first.
//
// Usage:
//   node web/scripts/stage-sites-dist.mjs \
//     --current /tmp/sites-49/public-build-dist \
//     --previous /tmp/sites-48/public-build-dist
//   node web/scripts/stage-sites-dist.mjs ... --dry-run

import { createHash } from 'node:crypto';
import { lstatSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from 'node:fs';
import { join, posix, resolve } from 'node:path';
import { parseArgs } from 'node:util';

const CLIENT = 'client';
const STATIC_ROOT = 'client/_next/static';
const CHUNK_DIRECTORY = 'client/_next/static/chunks';
const WORKER_DIRECTORY = 'client/_next/static/workers';
const ENTRY_MANIFEST = 'client/vinext-client-entry-manifest.json';
// Vite/vinext emits one eight-character content hash per chunk, e.g. CRHdVyMT.js.
const HASHED_CHUNK = /^[A-Za-z0-9_-]{8}\.js$/u;
// Workers keep a name prefix before the eight-character content hash,
// e.g. 523632f6-C8l7NQf2.js.
const HASHED_WORKER = /^[A-Za-z0-9_.-]+-[A-Za-z0-9_-]{8}\.js$/u;
const JAVASCRIPT = /\.m?js$/u;
// Quoted relative specifiers of real ESM syntax only: `from './x.js'`,
// `import './x.js'` and `import('./x.js')`.
const ESM_IMPORTS = [
  /\b(?:import|export)\b[^"'`;]*?\bfrom\s*["'`](\.{1,2}\/[^"'`]+)["'`]/gu,
  /\bimport\s*["'`](\.{1,2}\/[^"'`]+)["'`]/gu,
  /\bimport\s*\(\s*["'`](\.{1,2}\/[^"'`]+)["'`]\s*\)/gu,
];
const NEW_URL = /\bnew\s+URL\s*\(\s*["'`]([^"'`]+)["'`]\s*,\s*(?:["'`]{2}\s*\+\s*)?import\.meta\.url\s*\)/gu;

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
  for (const segment of relative.split('/')) {
    path = join(path, segment);
    const stats = lstatSync(path, { throwIfNoEntry: false });
    if (!stats) fail(`${label}: ${relative} is missing (pass an extracted public-build-dist artifact)`);
    if (stats.isSymbolicLink() || !stats.isDirectory()) fail(`${label}: ${relative} is not a real directory`);
  }
  return path;
}

function readEntryManifest(root, label) {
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

// A manifest entry is client-root relative, an absolute URL path is client
// rooted too, and a module specifier is relative to the importing chunk. All of
// them are normalized inside client/_next/static and nowhere else.
function resolveInsideStatic(root, from, reference, source) {
  if (reference.includes('\\') || reference.includes('\0')) fail(`${source}: unsafe reference ${reference}`);
  const supported = reference.startsWith('/') || reference.startsWith('_next/static/')
    || reference.startsWith('./') || reference.startsWith('../');
  if (!supported) fail(`${source}: unsupported module specifier ${reference}`);
  const base = reference.startsWith('/') || reference.startsWith('_next/static/') ? CLIENT : from;
  const clean = reference.startsWith('/') ? reference.slice(1) : reference;
  const relative = posix.normalize(posix.join(base, clean));
  if (relative === '..' || relative.startsWith('../') || relative === '.') {
    fail(`${source}: ${reference} escapes the artifact`);
  }
  if (!relative.startsWith(`${STATIC_ROOT}/`)) {
    fail(`${source}: ${reference} resolves outside ${STATIC_ROOT}`);
  }
  return { relative, path: join(root, ...relative.split('/')) };
}

function moduleReferences(bytes) {
  const text = bytes.toString('utf8');
  const imports = new Set();
  for (const pattern of ESM_IMPORTS) {
    for (const match of text.matchAll(pattern)) imports.add(match[1]);
  }
  const urls = new Set([...text.matchAll(NEW_URL)].map(match => match[1]));
  return { imports, urls };
}

function assetKind(relative) {
  if (!JAVASCRIPT.test(relative)) return null;
  if (posix.dirname(relative) === CHUNK_DIRECTORY) return 'chunk';
  if (posix.dirname(relative) === WORKER_DIRECTORY) return 'worker';
  return null;
}

// Walk the previous entry manifest once. `assets` holds every reachable hashed
// chunk or worker (the only files that may be carried); `references` holds
// every path the walk or the manifests named, for the coverage check.
function walkPrevious(root, entryReferences) {
  const assets = new Map();
  const references = [];
  const visited = new Set();
  const queue = [];
  for (const reference of entryReferences) {
    references.push({ from: CLIENT, reference, source: 'previous entry' });
    queue.push({ from: CLIENT, reference, source: 'previous entry' });
  }
  while (queue.length > 0) {
    const { from, reference, source } = queue.pop();
    const { relative, path } = resolveInsideStatic(root, from, reference, source);
    if (visited.has(relative)) continue;
    visited.add(relative);
    const stats = lstatSync(path, { throwIfNoEntry: false });
    if (!stats) fail(`${source}: ${relative} is missing from the previous artifact`);
    if (stats.isSymbolicLink()) fail(`${source}: ${relative} is a symlink`);
    if (!stats.isFile()) fail(`${source}: ${relative} is not a regular file`);
    const kind = assetKind(relative);
    if (!kind) continue;
    const bytes = readFileSync(path);
    assets.set(relative, { kind, bytes });
    const { imports, urls } = moduleReferences(bytes);
    const directory = posix.dirname(relative);
    const label = `previous ${kind} ${posix.basename(relative)}`;
    for (const imported of imports) {
      if (!JAVASCRIPT.test(imported)) continue;
      references.push({ from: directory, reference: imported, source: label });
      queue.push({ from: directory, reference: imported, source: label });
    }
    for (const url of urls) {
      // An absolute runtime route (for example /__vite_rsc_findSourceMapURL)
      // is not a packaged asset; only static paths and relative ones are.
      if (url.startsWith('/') && !url.startsWith('/_next/static/')) continue;
      const urlSource = `${label} new URL`;
      references.push({ from: directory, reference: url, source: urlSource });
      queue.push({ from: directory, reference: url, source: urlSource });
    }
  }
  return { assets, references };
}

function plan(currentRoot, assets) {
  const additions = [];
  const retained = [];
  for (const [relative, { kind, bytes: sourceBytes }] of assets) {
    const pattern = kind === 'worker' ? HASHED_WORKER : HASHED_CHUNK;
    if (!pattern.test(posix.basename(relative))) {
      fail(`previous: ${relative} is reachable but not a content-hashed JavaScript ${kind}`);
    }
    if (kind === 'worker') {
      const workerDirectory = join(currentRoot, ...WORKER_DIRECTORY.split('/'));
      const dirStats = lstatSync(workerDirectory, { throwIfNoEntry: false });
      if (dirStats && (dirStats.isSymbolicLink() || !dirStats.isDirectory())) {
        fail(`current: ${WORKER_DIRECTORY} is not a real directory`);
      }
    }
    const target = join(currentRoot, ...relative.split('/'));
    const stats = lstatSync(target, { throwIfNoEntry: false });
    if (!stats) {
      additions.push({ relative, kind, sourceBytes });
      continue;
    }
    if (stats.isSymbolicLink() || !stats.isFile()) fail(`current: ${relative} is not a regular file`);
    const targetBytes = readFileSync(target);
    if (!targetBytes.equals(sourceBytes)) {
      fail(`${kind} ${relative} exists in both artifacts with different content `
        + `(previous ${digest(sourceBytes)}, current ${digest(targetBytes)}); refusing to mix generations`);
    }
    retained.push(relative);
  }
  return { additions, retained };
}

// Every named path is checked once. `planned` names the chunks this run will
// add, so a dry run checks the same set a real run ends with.
function checkCoverage(root, references, planned) {
  const checked = new Set();
  for (const { from, reference, source } of references) {
    const { relative, path } = resolveInsideStatic(root, from, reference, source);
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
  requireRealDirectory(currentRoot, CHUNK_DIRECTORY, 'current');
  requireRealDirectory(previousRoot, CHUNK_DIRECTORY, 'previous');

  const currentEntry = readEntryManifest(currentRoot, 'current');
  const previousEntry = readEntryManifest(previousRoot, 'previous');
  const { assets, references } = walkPrevious(previousRoot, previousEntry);
  const { additions, retained } = plan(currentRoot, assets);
  const planned = new Set(additions.map(({ relative }) => relative));
  for (const reference of currentEntry) references.push({ from: CLIENT, reference, source: 'current entry' });
  const covered = checkCoverage(currentRoot, references, planned);
  const bytes = additions.reduce((sum, { sourceBytes }) => sum + sourceBytes.length, 0);
  for (const { relative, sourceBytes } of additions) {
    console.log(`  ${values['dry-run'] ? 'would add' : 'add'} ${relative} ${sourceBytes.length} bytes sha256 ${digest(sourceBytes)}`);
  }
  if (values['dry-run']) {
    console.log(`stage-sites-dist: ${additions.length} asset(s), ${bytes} bytes to add; `
      + `${retained.length} reachable previous asset(s) unchanged; ${covered} distinct reference(s) covered (dry run)`);
    return;
  }

  if (additions.some(({ kind }) => kind === 'worker')) {
    mkdirSync(join(currentRoot, ...WORKER_DIRECTORY.split('/')), { recursive: true });
  }
  for (const { relative, kind, sourceBytes } of additions) {
    const target = join(currentRoot, ...relative.split('/'));
    writeFileSync(target, sourceBytes, { flag: 'wx' });
    if (digest(readFileSync(target)) !== digest(sourceBytes)) fail(`written ${kind} ${relative} does not match its source`);
  }
  for (const relative of planned) {
    const stats = lstatSync(join(currentRoot, ...relative.split('/')));
    if (stats.isSymbolicLink() || !stats.isFile()) fail(`staged: ${relative} is not a regular file`);
  }
  console.log(`stage-sites-dist: ${additions.length} asset(s), ${bytes} bytes added; `
    + `${retained.length} reachable previous asset(s) unchanged; ${covered} distinct reference(s) covered`);
}

try {
  main();
} catch (error) {
  if (!(error instanceof StageError)) throw error;
  console.error(`stage-sites-dist: ${error.message}`);
  process.exitCode = 1;
}
