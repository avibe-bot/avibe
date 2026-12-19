import { fileURLToPath, URL } from 'node:url';

import tailwindcss from '@tailwindcss/postcss';
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

import { bundleNotices } from './scripts/bundleNotices.mjs';

// The third-party notices of exactly what this bundle ships, for Account → Open-source licenses.
const notices = bundleNotices({
  repoRoot: fileURLToPath(new URL('..', import.meta.url)),
  uiRoot: fileURLToPath(new URL('.', import.meta.url)),
});

const mobileUiInputExclusions = {
  postcssPlugin: 'avibe-mobile-ui-input-exclusions',
  Once(root: { source?: { input?: { file?: string } }; prepend: (node: { name: string; params: string }) => void }) {
    const file = root.source?.input?.file?.replaceAll('\\', '/') ?? '';
    if (!file.endsWith('/src/index.css')) return;
    root.prepend({ name: 'source', params: 'not "../design"' });
    root.prepend({ name: 'source', params: 'not "../**/*.test.*"' });
  },
};

export default defineConfig(({ mode }) => ({
  base: './',
  publicDir: false,
  plugins: [react(), notices.vite],
  // postcss.config.js's plugin, then the recorder of what each stylesheet inlined.
  css: { postcss: { plugins: [mobileUiInputExclusions, tailwindcss(), notices.postcss] } },
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  build: {
    emptyOutDir: true,
    outDir: fileURLToPath(new URL(mode === 'android'
      ? '../android/app/build/generated/mobileOnboarding/assets/mobile'
      : '../ios/Avibe/Resources/MobileApp', import.meta.url)),
    rollupOptions: {
      input: fileURLToPath(new URL('./mobile.html', import.meta.url)),
    },
  },
}));
