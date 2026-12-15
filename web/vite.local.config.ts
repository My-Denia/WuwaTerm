import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import tailwindcss from '@tailwindcss/postcss';
import react from '@vitejs/plugin-react';
import { defineConfig, type Plugin } from 'vite';

const path = (name: string) => fileURLToPath(new URL(name, import.meta.url));

// The local workbench's build stamp. It is emitted only by this config, so the
// Next/Sites build never carries it, and the release reads it back from the
// workbench archive instead of trusting a typed version.
const WORKBENCH_FORMAT = 'wuwaterm-workbench-v1';
const WORKBENCH_API_VERSION = 'v1';
const WORKBENCH_LOCAL_CONTROL_VERSION = 'local-v1';

function workbenchManifest(): Plugin {
  // Read at config load, never a literal: the product version moves and the
  // stamp has to move with it.
  const { version } = JSON.parse(readFileSync(path('./package.json'), 'utf8')) as { version: string };
  const document = {
    format: WORKBENCH_FORMAT,
    version,
    api_version: WORKBENCH_API_VERSION,
    local_control_version: WORKBENCH_LOCAL_CONTROL_VERSION,
  };
  return {
    name: 'wuwaterm-workbench-manifest',
    apply: 'build',
    generateBundle() {
      this.emitFile({
        type: 'asset',
        fileName: 'workbench.json',
        source: `${JSON.stringify(document, null, 2)}\n`,
      });
    },
  };
}

export default defineConfig({
  root: path('./local'),
  publicDir: path('./public'),
  build: { outDir: path('./dist-local'), emptyOutDir: true },
  plugins: [react(), workbenchManifest()],
  css: { postcss: { plugins: [tailwindcss()] } },
  resolve: { alias: { './hosted-core.js': path('./local/core.js'), '@': path('.') } },
  define: {
    'process.env.NEXT_PUBLIC_WUWATERM_SELFHOST': '""',
    'process.env.NEXT_PUBLIC_WUWATERM_BASE_PATH': '""',
  },
});
