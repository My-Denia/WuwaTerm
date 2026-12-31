import { fileURLToPath } from 'node:url';

// Raw ESModule worker library modules loaded directly by Miniflare tests and checked for zero
// runtime `.ts` imports by tests/type-boundaries.test.mjs. Keep one shared list so new BFF
// wire modules cannot be missed in Miniflare test harnesses.
export const WORKER_LIB_MODULES = Object.freeze([
  'lib/wuwaterm-proxy.js',
  'lib/hosted-core.js',
  'lib/wire-text.js',
  'lib/wire-pick.js',
  'lib/shared-pool.js',
  'lib/sha256.js',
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

export const RUNTIME_WORKER_MODULE_PATHS = Object.freeze([
  'tests/helpers/runtime-worker.mjs',
  'tests/helpers/synthetic-upstream.mjs',
  ...WORKER_LIB_MODULES,
]);

export function runtimeWorkerModules() {
  return RUNTIME_WORKER_MODULE_PATHS.map(path => ({
    type: 'ESModule',
    path: fileURLToPath(new URL('../../' + path, import.meta.url)),
  }));
}
