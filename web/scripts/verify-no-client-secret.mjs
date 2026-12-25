import assert from 'node:assert/strict';
import { existsSync, readFileSync, readdirSync } from 'node:fs';
import { extname, join, relative, resolve, sep } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

// Shared with scripts/check-ci-artifact-isolation.mjs so the server-only
// names and synthetic canaries have a single definition. Importing this
// module does not run the scan; only direct execution does.
export const serverEnvNames = [
  'WUWATERM_API_BASE_URL',
  'WUWATERM_API_ALLOWED_HOST',
  'WUWATERM_SITE_DEVICE_TOKEN',
  'WUWATERM_WEB_EDGE_SECRET',
];
export const syntheticCanaries = [
  'SYNTHETIC_DEVICE_SENTINEL_74A1C9',
  'SYNTHETIC_PRODUCT_TOKEN_61E8',
  'not-a-real-service.invalid',
  'api.wuwaterm-test.net',
  '/wuwaterm-api/',
  '/private',
];
const canaries = syntheticCanaries;

const root = fileURLToPath(new URL('..', import.meta.url));
const scanExtensions = new Set(['.html', '.js', '.css', '.map', '.json']);
const sourceExtensions = new Set(['.ts', '.tsx', '.js', '.jsx', '.mjs']);
const browserStoragePattern = /\b(?:localStorage|sessionStorage|indexedDB)\b/u;
export const browserStorageAllowedFiles = new Set([
  'lib/local-draft.ts',
  'lib/translation-number.ts',
  'lib/workbench-controller.ts',
]);
const requiredBuildArtifacts = [
  'dist/server/index.js',
  'dist/client/vinext-client-entry-manifest.json',
];

function* walk(directory, skipServer = true) {
  for (const entry of readdirSync(directory, { withFileTypes: true })) {
    const path = join(directory, entry.name);
    if (entry.isDirectory()) yield* walk(path, skipServer);
    else if (!skipServer || !path.split(sep).includes('server')) yield path;
  }
}

function checkBrowserStorageAllowlist() {
  for (const dir of ['app', 'lib', 'local'].filter((d) => existsSync(join(root, d)))) {
    for (const file of walk(join(root, dir), false)) {
      const rel = relative(root, file).split(sep).join('/');
      if (!sourceExtensions.has(extname(file)) || browserStorageAllowedFiles.has(rel)) continue;
      const match = browserStoragePattern.exec(readFileSync(file, 'utf8').replace(/\/\*[\s\S]*?\*\/|\/\/.*$/gm, ''));
      assert.equal(match, null, `${rel} uses browser storage (${match?.[0]}) outside browserStorageAllowedFiles`);
    }
  }
}

function main() {
  checkBrowserStorageAllowlist();
  const local = process.argv.includes('--local');
  for (const artifact of local
    ? ['dist-local/index.html', 'dist-local/workbench.json', 'dist-local/wasm/wuwaterm_text_kernel_wasm.wasm']
    : requiredBuildArtifacts) {
    assert.equal(existsSync(join(root, artifact)), true, `missing ${artifact}; run the production build first`);
  }

  const emittedRoots = local ? ['dist-local'] : ['dist/client', 'dist/assets'].filter((path) => existsSync(join(root, path)));
  let scannedFiles = 0;
  for (const emittedRoot of emittedRoots) {
    const absolute = join(root, emittedRoot);
    for (const file of walk(absolute)) {
      if (!scanExtensions.has(extname(file))) continue;
      scannedFiles += 1;
      const text = readFileSync(file, 'utf8');
      for (const needle of [...serverEnvNames, ...canaries, 'Authorization', 'Bearer ']) {
        assert.equal(text.includes(needle), false, `${relative(root, file)} exposes ${needle}`);
      }
    }
  }
  assert.ok(scannedFiles > 0, 'production build emitted no scannable client artifacts');

  const rootHtml = join(root, local ? 'dist-local/index.html' : 'dist/index.html');
  if (existsSync(rootHtml)) {
    const text = readFileSync(rootHtml, 'utf8');
    for (const needle of [...serverEnvNames, ...canaries]) assert.equal(text.includes(needle), false);
  }

  for (const emittedRoot of emittedRoots) {
    const absolute = join(root, emittedRoot);
    for (const file of walk(absolute)) {
      assert.notEqual(extname(file), '.map', `${relative(root, file)} is an unexpected client source map`);
    }
  }

  console.log(`verify:no-client-secret PASS (${scannedFiles} client artifacts scanned)`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  main();
}
