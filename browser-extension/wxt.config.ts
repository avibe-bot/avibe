import { fileURLToPath } from 'node:url';
import tailwindcss from '@tailwindcss/postcss';
import { defineConfig } from 'wxt';

const fixtureOrigin = process.env.AVIBE_POPUP_FIXTURE_ORIGIN ?? null;
if (fixtureOrigin && !/^http:\/\/127\.0\.0\.1:[0-9]+$/.test(fixtureOrigin)) {
  throw new Error('The popup fixture must use a local loopback origin');
}

export default defineConfig({
  modules: ['@wxt-dev/module-react'],
  browser: 'chrome',
  hooks: {
    'config:resolved': (wxt) => { wxt.config.alias['@'] = fileURLToPath(new URL('../ui/src/', import.meta.url)); },
  },
  manifestVersion: 3,
  outDir: fixtureOrigin ? '.output/fixture' : '.output',
  manifest: {
    name: 'Avibe',
    description: 'Hand over Chrome tabs to your Avibe Agents.',
    minimum_chrome_version: '120',
    incognito: 'not_allowed',
    content_security_policy: { extension_pages: "script-src 'self'; object-src 'self'; connect-src 'none'" },
    ...(fixtureOrigin && { permissions: ['storage', 'tabs', 'tabGroups'] }),
  },
  vite: () => ({
    define: { __AVIBE_POPUP_FIXTURE_ORIGIN__: JSON.stringify(fixtureOrigin) },
    resolve: { dedupe: ['react', 'react-dom'] },
    css: { postcss: { plugins: [tailwindcss()] } },
  }),
});
