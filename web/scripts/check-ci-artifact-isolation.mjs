// Falsifiable isolation checks for the two CI builds.
//
// public:   the vinext artifact in dist/ exists and no self-host output
//           (.next-selfhost/) sits next to it. Secret and base-path
//           scanning of the client bundle (including `/private`) is
//           `npm run verify:no-client-secret`, run alongside in the
//           same job before upload.
// selfhost: the Next standalone output exists under .next-selfhost/,
//           the public dist/ and vinext .next/ trees were not created,
//           no client-emitted self-host file is a source map, and none
//           carries a server-only environment name (including
//           WUWATERM_WEB_EDGE_SECRET) or a synthetic secret canary.
//           The `/private` base path is expected here and is not a
//           finding; the standalone smoke test proves it is applied.
//
// Client-secret needles are imported from verify-no-client-secret.mjs
// so both checks share one definition.
//
// Usage: node scripts/check-ci-artifact-isolation.mjs <public|selfhost> [root]
import assert from 'node:assert/strict';
import { existsSync, readdirSync, readFileSync } from 'node:fs';
import { extname, join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { requireBuiltArtifact } from './check-built-artifact.mjs';
import { serverEnvNames, syntheticCanaries } from './verify-no-client-secret.mjs';

const mode = process.argv[2];
const root = process.argv[3] ?? fileURLToPath(new URL('../', import.meta.url));

// `/private` is the configured self-host base path, so it is expected
// in this output; every other shared canary applies unchanged.
const clientCanaries = syntheticCanaries.filter((canary) => canary !== '/private');
const scanExtensions = new Set(['.html', '.js', '.css', '.json']);

function* walk(directory) {
  for (const entry of readdirSync(directory, { withFileTypes: true })) {
    const path = join(directory, entry.name);
    if (entry.isDirectory()) yield* walk(path);
    else yield path;
  }
}

function scanClientFiles(roots, needles, label) {
  let scanned = 0;
  for (const emittedRoot of roots) {
    const absolute = join(root, emittedRoot);
    if (!existsSync(absolute)) continue;
    for (const file of walk(absolute)) {
      if (!scanExtensions.has(extname(file))) continue;
      scanned += 1;
      const text = readFileSync(file, 'utf8');
      for (const needle of needles) {
        assert.equal(text.includes(needle), false, `${label}: ${relative(root, file)} exposes ${needle}`);
      }
    }
  }
  assert.ok(scanned > 0, `${label}: no scannable client artifacts`);
  return scanned;
}

if (mode === 'public') {
  requireBuiltArtifact(root);
  assert.equal(existsSync(join(root, '.next-selfhost')), false,
    'public build polluted by self-host output (.next-selfhost present)');
  console.log('check-ci-artifact-isolation public PASS (dist present, no .next-selfhost; client secrets and /private covered by verify:no-client-secret)');
} else if (mode === 'selfhost') {
  const standalone = join(root, '.next-selfhost', 'standalone');
  assert.equal(existsSync(join(standalone, 'server.js')), true,
    'self-host standalone server missing; run build:selfhost first');
  assert.equal(existsSync(join(root, 'dist')), false,
    'self-host build polluted the public dist/ output');
  assert.equal(existsSync(join(root, '.next')), false,
    'self-host build polluted the vinext .next/ output (distDir must stay .next-selfhost)');
  const staticRoot = join(standalone, '.next-selfhost', 'static');
  assert.equal(existsSync(staticRoot), true, 'self-host client static output missing');
  for (const file of walk(staticRoot)) {
    assert.notEqual(extname(file), '.map', `${relative(root, file)} is an unexpected client source map`);
  }
  const scanned = scanClientFiles(
    ['.next-selfhost/standalone/.next-selfhost/static'],
    [...serverEnvNames, ...clientCanaries],
    'selfhost isolation',
  );
  console.log(`check-ci-artifact-isolation selfhost PASS (${scanned} client artifacts scanned, no server env names, no source maps, no dist/ or .next/)`);
} else {
  console.error('usage: check-ci-artifact-isolation.mjs <public|selfhost> [root]');
  process.exitCode = 2;
}
