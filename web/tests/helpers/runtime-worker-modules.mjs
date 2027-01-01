import { buildSync } from 'esbuild';
import { fileURLToPath } from 'node:url';

const WEB_ROOT = fileURLToPath(new URL('../../', import.meta.url));

// Raw ESModule worker library modules loaded directly by Miniflare tests and checked for zero
// runtime `.ts` imports by tests/type-boundaries.test.mjs. Keep one shared list so new BFF
// wire modules cannot be missed in Miniflare test harnesses.
export const WORKER_LIB_MODULES = Object.freeze([
  'lib/wuwaterm-proxy.js',
  'lib/hosted-core.js',
  'lib/wire-text.js',
  'lib/wire-schema.js',
  'lib/shared-pool.js',
  'lib/manuscript.js',
  'lib/editor-kernel.js',
  'lib/wasm/index.mjs',
  'lib/text-offsets.js',
  'lib/direction.js',
  'lib/review-report.js',
  'lib/semantic-review.js',
  'lib/structure-check.js',
  'lib/targeted-review.js',
  'lib/knowledge-query.js',
  'lib/knowledge-inspect.js',
  'lib/sse-frame.js',
  'lib/document-wire.js',
  'lib/localized-terms.js',
  'lib/official-collisions.js',
]);

// Bare npm specifiers imported by WORKER_LIB_MODULES, bundled once for raw ESModule Miniflare harnesses.
const WORKER_NPM_SPECIFIERS = Object.freeze([
  'zod/v4-mini',
  '@noble/hashes/sha2.js',
  '@noble/hashes/utils.js',
]);

let cachedNpmModules = null;

function bundledNpmModules() {
  if (cachedNpmModules) return cachedNpmModules;
  cachedNpmModules = WORKER_NPM_SPECIFIERS.map((specifier) => {
    const out = buildSync({
      stdin: { contents: `export * from ${JSON.stringify(specifier)};`, resolveDir: WEB_ROOT },
      bundle: true,
      format: 'esm',
      write: false,
    });
    return {
      type: 'ESModule',
      path: fileURLToPath(new URL('../../lib/' + specifier, import.meta.url)),
      contents: out.outputFiles[0].text,
    };
  });
  return cachedNpmModules;
}

export const RUNTIME_WORKER_MODULE_PATHS = Object.freeze([
  'tests/helpers/runtime-worker.mjs',
  'tests/helpers/synthetic-upstream.mjs',
  ...WORKER_LIB_MODULES,
]);

export function workerLibModules() {
  return [
    ...WORKER_LIB_MODULES.map((path) => ({
      type: 'ESModule',
      path: fileURLToPath(new URL('../../' + path, import.meta.url)),
    })),
    ...bundledNpmModules(),
  ];
}

export function runtimeWorkerModules() {
  return [
    ...RUNTIME_WORKER_MODULE_PATHS.map((path) => ({
      type: 'ESModule',
      path: fileURLToPath(new URL('../../' + path, import.meta.url)),
    })),
    ...bundledNpmModules(),
  ];
}
