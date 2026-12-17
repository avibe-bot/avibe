import { fileURLToPath } from 'node:url';
import tailwindcss from '@tailwindcss/postcss';
import { defineConfig } from 'wxt';

const fixtureOrigin = process.env.AVIBE_POPUP_FIXTURE_ORIGIN ?? null;
if (fixtureOrigin && !/^http:\/\/127\.0\.0\.1:[0-9]+$/.test(fixtureOrigin)) {
  throw new Error('The popup fixture must use a local loopback origin');
}

const accountOrigin = process.env.AVIBE_LINK_FIXTURE_ACCOUNT_ORIGIN;
const pageOrigin = process.env.AVIBE_LINK_FIXTURE_PAGE_ORIGIN;
const manifestRoot = process.env.AVIBE_LINK_FIXTURE_MANIFEST_ROOT;
if ((accountOrigin || manifestRoot || pageOrigin) && (fixtureOrigin || !accountOrigin ||
    !/^https:\/\/127\.0\.0\.1:[0-9]+$/.test(accountOrigin) || !manifestRoot || !/^[\w-]{43}$/.test(manifestRoot) || !pageOrigin || !/^https:\/\/page\.fixture\.test:[0-9]+$/.test(pageOrigin))) {
  throw new Error('The encrypted fixture requires a loopback HTTPS account origin and fixture signing root');
}
const encryptedFixture = accountOrigin && manifestRoot && pageOrigin ? {
  origin: accountOrigin, root: manifestRoot, pageOrigin, clientId: 'avibe-browser-fixture', keyId: 'avibe-browser-fixture',
} : null;

export default defineConfig({
  modules: ['@wxt-dev/module-react'],
  browser: 'chrome',
  hooks: {
    'config:resolved': (wxt) => { wxt.config.alias['@'] = fileURLToPath(new URL('../ui/src/', import.meta.url)); },
  },
  manifestVersion: 3,
  outDir: encryptedFixture ? '.output/encrypted-fixture' : fixtureOrigin ? '.output/fixture' : '.output',
  manifest: {
    name: 'Avibe',
    description: 'Hand over Chrome tabs to your Avibe Agents.',
    minimum_chrome_version: '120',
    incognito: 'not_allowed',
    content_security_policy: { extension_pages: encryptedFixture
      ? "script-src 'self' 'wasm-unsafe-eval'; object-src 'self'; connect-src 'self' http://127.0.0.1:* https://127.0.0.1:* https://instance.fixture.test:*"
      : "script-src 'self'; object-src 'self'; connect-src 'none'" },
    ...(encryptedFixture && {
      permissions: ['identity', 'storage', 'tabs', 'tabGroups', 'offscreen', 'scripting', 'alarms'],
      host_permissions: ['https://127.0.0.1/*', 'https://page.fixture.test/*'],
    }),
    ...(fixtureOrigin && { permissions: ['storage', 'tabs', 'tabGroups'] }),
  },
  vite: () => ({
    define: { __AVIBE_POPUP_FIXTURE_ORIGIN__: JSON.stringify(fixtureOrigin), __AVIBE_ENCRYPTED_FIXTURE__: JSON.stringify(encryptedFixture) },
    resolve: { dedupe: ['react', 'react-dom'] },
    css: { postcss: { plugins: [tailwindcss()] } },
  }),
});
