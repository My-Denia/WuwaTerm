import { createHash } from 'node:crypto';
import { mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { sites } from '@openai/sites-vite-plugin';
import vinext from 'vinext';
import { defineConfig, type Plugin } from 'vite';
import hostingConfig from './.openai/hosting.json' with { type: 'json' };

const SITE_CREATOR_PLACEHOLDER_DATABASE_ID =
  '00000000-0000-4000-8000-000000000000';

const { d1, r2 } = hostingConfig;

// macOS Seatbelt blocks FSEvents, so Codex previews need polling for HMR.
const isCodexSeatbeltSandbox = process.env.CODEX_SANDBOX === 'seatbelt';

const localBindingConfig = {
  main: 'vinext/server/app-router-entry',
  compatibility_flags: ['nodejs_compat'],
  d1_databases: d1
    ? [
        {
          binding: d1,
          database_name: 'site-creator-d1',
          database_id: SITE_CREATOR_PLACEHOLDER_DATABASE_ID,
        },
      ]
    : [],
  r2_buckets: r2
    ? [
        {
          binding: r2,
          bucket_name: 'site-creator-r2',
        },
      ]
    : [],
};

// A released page must still be able to load its exact editor after a switch.
// Use Vite's client outputs, including worker entries and extracted CSS. No
// module graph or source paths need to be published with the deployment.
const wasmFile = 'wasm/wuwaterm_text_kernel_wasm.wasm';
const digest = (path: string | URL) => createHash('sha256').update(readFileSync(path)).digest('hex');

export default defineConfig(async ({ command }) => {
  const kernel = `_next/static/wasm/${digest(new URL('./public/' + wasmFile, import.meta.url))}.wasm`;
  // Keep Wrangler and Miniflare state project-local. These are non-secret tool
  // settings; application environment belongs in ignored `.env*` files.
  process.env.WRANGLER_WRITE_LOGS ??= 'false';
  process.env.WRANGLER_LOG_PATH ??= '.wrangler/logs';
  process.env.MINIFLARE_REGISTRY_PATH ??= '.wrangler/registry';

  // Wrangler snapshots its log path while the Cloudflare plugin is imported.
  const { cloudflare } = await import('@cloudflare/vite-plugin');

  return {
    define: command === 'build' ? { __WUWATERM_SITE_KERNEL__: JSON.stringify('/' + kernel) } : {},
    server: isCodexSeatbeltSandbox
      ? { watch: { useFsEvents: false, usePolling: true } }
      : undefined,
    plugins: [
      vinext(),
      sites(),
      {
        name: 'wuwaterm-site-assets',
        apply: 'build',
        enforce: 'post',
        writeBundle({ dir }, bundle) {
          if (this.environment.name !== 'client' || !dir) return;
          const destination = join(dir, kernel);
          mkdirSync(dirname(destination), { recursive: true });
          renameSync(join(dir, wasmFile), destination);
          const assets = Object.keys(bundle).filter(name => name.startsWith('_next/static/'));
          const sums = [...assets, kernel].sort().map(name => `${digest(join(dir, name))}  client/${name}\n`);
          writeFileSync(join(dir, '..', 'site-assets.sha256'), sums.join(''));
        },
      } satisfies Plugin,
      cloudflare({
        viteEnvironment: { name: 'rsc', childEnvironments: ['ssr'] },
        config: localBindingConfig,
      }),
    ],
  };
});
