import { fileURLToPath } from 'node:url';
import tailwindcss from '@tailwindcss/postcss';
import { defineConfig } from 'wxt';
import { manifestRootsAsset } from './lib/manifest-trust';
import { releaseConfigForBuild } from './scripts/release-config';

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
  origin: accountOrigin, roots: { 'avibe-browser-fixture': manifestRoot }, pageOrigin, clientId: 'avibe-browser-fixture',
} : null;
let release: ReturnType<typeof releaseConfigForBuild> | undefined;
const icons = {
  16: 'icons/avibe-16.png',
  32: 'icons/avibe-32.png',
  48: 'icons/avibe-48.png',
  128: 'icons/avibe-128.png',
};

export default defineConfig({
  modules: ['@wxt-dev/module-react'],
  browser: 'chrome',
  hooks: {
    'config:resolved': (wxt) => { wxt.config.alias['@'] = fileURLToPath(new URL('../ui/src/', import.meta.url)); },
    'build:before': (wxt) => {
      if (fixtureOrigin || encryptedFixture) {
        if (wxt.config.mode === 'staging' || wxt.config.mode === 'store-draft') {
          throw new Error('Browser release modes do not accept fixture settings');
        }
        return;
      }
      release = releaseConfigForBuild(process.env, wxt.config.mode);
      const { origin } = release.account;
      Object.assign(wxt.config.manifest, {
        ...(release.key && { key: release.key }),
        minimum_chrome_version: '137',
        permissions: ['identity', 'storage', 'tabGroups', 'offscreen', 'scripting', 'alarms', 'activeTab'],
        host_permissions: [`https://${new URL(origin).hostname}/*`],
        content_security_policy: {
          // Chrome CSP cannot express private IPv4 ranges. The worker builds
          // HTTP destinations only from a verified private address and port.
          extension_pages: `script-src 'self' 'wasm-unsafe-eval'; object-src 'self'; connect-src 'self' ${origin} http:`,
        },
      });
    },
    'build:publicAssets': (_wxt, files) => {
      if (release) files.push({ relativeDest: manifestRootsAsset, contents: JSON.stringify(release.roots) });
    },
  },
  manifestVersion: 3,
  outDir: encryptedFixture ? '.output/encrypted-fixture' : fixtureOrigin ? '.output/fixture' : '.output',
  manifest: {
    name: 'Avibe',
    description: 'Let your AI agent read a Chrome tab you choose, and take it back any time.',
    icons,
    action: { default_icon: icons },
    minimum_chrome_version: '120',
    incognito: 'not_allowed',
    content_security_policy: { extension_pages: encryptedFixture
      ? "script-src 'self' 'wasm-unsafe-eval'; object-src 'self'; connect-src 'self' http://127.0.0.1:* https://127.0.0.1:* https://instance.fixture.test:*"
      : `script-src 'self'; object-src 'self'; connect-src ${fixtureOrigin ? "'none'" : "'self'"}` },
    ...(encryptedFixture && {
      permissions: ['identity', 'storage', 'tabs', 'tabGroups', 'offscreen', 'scripting', 'alarms'],
      host_permissions: ['https://127.0.0.1/*', 'https://page.fixture.test/*'],
    }),
    ...(fixtureOrigin && { permissions: ['storage', 'tabs', 'tabGroups'] }),
  },
  vite: () => ({
    define: {
      __AVIBE_POPUP_FIXTURE_ORIGIN__: JSON.stringify(fixtureOrigin),
      __AVIBE_ENCRYPTED_FIXTURE__: JSON.stringify(encryptedFixture),
      __AVIBE_BROWSER_RELEASE__: JSON.stringify(release ? { account: release.account, instanceDomain: release.instanceDomain } : null),
    },
    resolve: { dedupe: ['react', 'react-dom'] },
    css: { postcss: { plugins: [tailwindcss()] } },
  }),
});
