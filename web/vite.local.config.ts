import { fileURLToPath } from 'node:url';
import tailwindcss from '@tailwindcss/postcss';
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

const path = (name: string) => fileURLToPath(new URL(name, import.meta.url));

export default defineConfig({
  root: path('./local'),
  publicDir: path('./public'),
  build: { outDir: path('./dist-local'), emptyOutDir: true },
  plugins: [react()],
  css: { postcss: { plugins: [tailwindcss()] } },
  resolve: { alias: { './hosted-core.js': path('./local/core.js'), '@': path('.') } },
  define: {
    'process.env.NEXT_PUBLIC_WUWATERM_SELFHOST': '""',
    'process.env.NEXT_PUBLIC_WUWATERM_BASE_PATH': '""',
  },
});
