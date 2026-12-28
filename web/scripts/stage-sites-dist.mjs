// A tab may still need the previous stylesheet, chunks, workers or editor.
// Stage exactly one build's immutable assets. Vite lists what it actually
// emitted in site-assets.sha256, outside the served tree. Carried files
// never enter the next build's list. See docs/sites.md for deployment.
import { createHash } from 'node:crypto';
import { lstatSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { parseArgs } from 'node:util';

const INDEX = 'site-assets.sha256';
const ASSET = /^client\/_next\/static\/(?:chunks\/[\w-]{8}\.js|workers\/[\w.-]+-[\w-]{8}\.js|css\/[\w-]{8}\.css|wasm\/([a-f0-9]{64})\.wasm)$/u;
const digest = bytes => createHash('sha256').update(bytes).digest('hex');
const stat = path => lstatSync(path, { throwIfNoEntry: false });

function root(path) {
  const dir = resolve(path);
  if (!stat(dir)?.isDirectory()) throw Error('Expected an extracted public-build-dist directory');
  return realpathSync(dir);
}

// Check every component before reading or creating anything. The allowlist
// excludes absolute, dot, backslash and parent paths; lstat excludes symlinks.
function read(root, name) {
  let dir = root;
  for (const part of dirname(name).split('/')) {
    dir = join(dir, part);
    const entry = stat(dir);
    if (!entry) return null;
    if (!entry.isDirectory()) throw Error('Not a real directory: ' + dir);
  }
  const file = join(root, name);
  const entry = stat(file);
  if (!entry) return null;
  if (!entry.isFile()) throw Error('Not a regular file: ' + file);
  return readFileSync(file);
}

function assets(root) {
  const index = read(root, INDEX);
  if (!index) throw Error('Missing ' + INDEX + ' in ' + root);
  const files = new Map();
  for (const row of index.toString('utf8').trimEnd().split('\n')) {
    const [, sha, name] = /^([a-f0-9]{64})  (.+)$/u.exec(row) ?? [];
    const match = ASSET.exec(name);
    if (!match || (match[1] && match[1] !== sha) || files.has(name)) throw Error('Invalid asset entry: ' + row);
    const bytes = read(root, name);
    if (!bytes || digest(bytes) !== sha) throw Error('Missing or changed asset: ' + name);
    files.set(name, bytes);
  }
  return files;
}

function main() {
  const { values } = parseArgs({
    options: { current: { type: 'string' }, previous: { type: 'string' }, 'dry-run': { type: 'boolean' } },
  });
  if (!values.current || !values.previous) throw Error('Usage: --current DIR --previous DIR [--dry-run]');
  const current = root(values.current);
  const previous = root(values.previous);
  if (current === previous) throw Error('Use two different build directories');
  const present = assets(current);
  const previousFiles = assets(previous);
  const additions = new Map();
  let size = 0;
  for (const [name, bytes] of previousFiles) {
    const existing = present.get(name) ?? read(current, name);
    if (existing) {
      if (!existing.equals(bytes)) throw Error(name + ' exists in both artifacts with different content');
      continue;
    }
    additions.set(name, bytes);
    size += bytes.length;
  }
  for (const [name, bytes] of additions) {
    console.log('  ' + (values['dry-run'] ? 'would add ' : 'add ') + name + ' ' + bytes.length + ' bytes sha256 ' + digest(bytes));
    if (values['dry-run']) continue;
    const file = join(current, name);
    mkdirSync(dirname(file), { recursive: true });
    writeFileSync(file, bytes, { flag: 'wx' });
    if (!readFileSync(file).equals(bytes)) throw Error('Incomplete write: ' + name);
  }
  console.log('stage-sites-dist: ' + additions.size + ' asset(s), ' + size + ' bytes '
    + (values['dry-run'] ? 'to add' : 'added') + '; ' + (previousFiles.size - additions.size)
    + ' reachable previous asset(s) unchanged');
}

try {
  main();
} catch (error) {
  console.error('stage-sites-dist: ' + error.message);
  process.exitCode = 1;
}
