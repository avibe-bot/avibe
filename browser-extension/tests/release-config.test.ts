import { generateKeyPairSync } from 'node:crypto';
import { describe, expect, it } from 'vitest';
import { browserTab } from '../lib/browser-group';
import { isManagedInstanceOrigin } from '../lib/manifest-trust';
import { manifestRootsForBuild } from '../scripts/manifest-roots';
import { releaseConfigForBuild } from '../scripts/release-config';

const { publicKey } = generateKeyPairSync('rsa', { modulusLength: 2048 });
const chromePublicKey = publicKey.export({ type: 'spki', format: 'der' }).toString('base64');
const first = Buffer.alloc(32, 1).toString('base64url');
const second = Buffer.alloc(32, 2).toString('base64url');
const inputs = Object.fromEntries(['PRODUCTION', 'STAGING'].flatMap((mode) => Object.entries({
  CHROME_PUBLIC_KEY: chromePublicKey,
  OAUTH_CLIENT_ID: `browser-${mode.toLowerCase()}`,
  MANIFEST_ACTIVE_KID: 'active',
  MANIFEST_ACTIVE_PUBLIC_KEY: first,
  MANIFEST_STANDBY_KID: 'standby',
  MANIFEST_STANDBY_PUBLIC_KEY: second,
}).map(([key, value]) => [`AVIBE_${mode}_${key}`, value])));

describe('browser release trust and permissions', () => {
  it('keeps the production account endpoint fixed when testing staging locally', () => {
    const env = { ...inputs, AVIBE_STAGING_ACCOUNT_ORIGIN: 'https://127.0.0.1:45123' };
    expect(releaseConfigForBuild(env, 'production')).toMatchObject({
      account: { origin: 'https://avibe.bot', clientId: 'browser-production' }, instanceDomain: 'avibe.bot',
      key: chromePublicKey, roots: { active: first, standby: second },
    });
    expect(releaseConfigForBuild(env, 'staging')).toMatchObject({
      account: { origin: 'https://127.0.0.1:45123', clientId: 'browser-staging' }, instanceDomain: 'avibe.tech',
    });
    expect(releaseConfigForBuild(inputs, 'staging').account.origin).toBe('https://dev.avibe.tech');
    expect(() => releaseConfigForBuild({ ...inputs, AVIBE_STAGING_ACCOUNT_ORIGIN: 'https://avibe.bot' }, 'staging'))
      .toThrow('staging service or HTTPS loopback');
  });

  it('does not substitute staging values for missing production public material', () => {
    expect(() => releaseConfigForBuild({ ...inputs, AVIBE_PRODUCTION_MANIFEST_STANDBY_PUBLIC_KEY: '' }, 'production'))
      .toThrow('AVIBE_PRODUCTION_MANIFEST_STANDBY_PUBLIC_KEY');
    expect(() => releaseConfigForBuild({ ...inputs, AVIBE_PRODUCTION_CHROME_PUBLIC_KEY: first }, 'production'))
      .toThrow('AVIBE_PRODUCTION_CHROME_PUBLIC_KEY');
    expect(() => releaseConfigForBuild({ ...inputs, AVIBE_PRODUCTION_OAUTH_CLIENT_ID: '' }, 'production'))
      .toThrow('AVIBE_PRODUCTION_OAUTH_CLIENT_ID');
  });

  it('packages both checked-in production anchors as unpadded raw Ed25519 public keys', async () => {
    const roots = manifestRootsForBuild({}, 'production');
    expect(Object.keys(roots)).toEqual(['prod-20261218-active', 'prod-20261218-standby']);
    for (const value of Object.values(roots)) {
      const bytes = Buffer.from(value, 'base64url');
      expect(bytes.length).toBe(32);
      expect(bytes.toString('base64url')).toBe(value);
      await expect(crypto.subtle.importKey('raw', bytes, 'Ed25519', false, ['verify']))
        .resolves.toHaveProperty('type', 'public');
    }
    expect(() => manifestRootsForBuild({ AVIBE_PRODUCTION_MANIFEST_ACTIVE_KID: 'override' }, 'production'))
      .toThrow('AVIBE_PRODUCTION_MANIFEST_ACTIVE_PUBLIC_KEY');
  });

  it('lets the first store draft assign the Chrome ID without weakening the production build', () => {
    const env = { AVIBE_PRODUCTION_OAUTH_CLIENT_ID: 'planned-store-client' };
    const draft = releaseConfigForBuild(env, 'store-draft');
    expect(draft.key).toBeUndefined();
    expect(draft.account.origin).toBe('https://avibe.bot');
    expect(draft.roots).toEqual(manifestRootsForBuild({}, 'production'));
    expect(() => releaseConfigForBuild(env, 'production')).toThrow('AVIBE_PRODUCTION_CHROME_PUBLIC_KEY');
    expect(() => releaseConfigForBuild(inputs, 'store-draft')).toThrow('once you have the store public key');
  });

  it('allows only canonical managed origins in the selected release environment', () => {
    expect(isManagedInstanceOrigin('https://my-mac-app.avibe.bot', 'avibe.bot')).toBe(true);
    expect(isManagedInstanceOrigin('https://my-mac-app.avibe.tech', 'avibe.tech')).toBe(true);
    for (const origin of [
      'https://my-mac-app.avibe.tech', 'https://my-mac-app.avibe.bot:443', 'https://my-mac-app.avibe.bot:444',
      'https://fake.my-mac-app.avibe.bot', 'https://my-mac-app.avibe.bot.evil.test', 'https://my-mac-app.avibe.bot/',
      'https://user@my-mac-app.avibe.bot', 'http://my-mac-app.avibe.bot', 'https://instance.fixture.test',
    ]) expect(isManagedInstanceOrigin(origin, 'avibe.bot')).toBe(false);
  });

  it('only offers eligible metadata and keeps the account host outside handover', () => {
    const tab = { id: 12 } as chrome.tabs.Tab;
    expect(browserTab({ ...tab, url: 'https://example.test/read' }, undefined, 'avibe.bot'))
      .toEqual({ id: 12, url: 'https://example.test/read', title: 'example.test' });
    expect(browserTab(tab, undefined, 'avibe.bot')).toBeUndefined();
    expect(browserTab({ ...tab, url: 'https://avibe.bot:444/account' }, undefined, 'avibe.bot')).toBeUndefined();
    expect(browserTab({ ...tab, url: 'chrome://extensions/' }, undefined, 'avibe.bot')).toBeUndefined();
    expect(browserTab({ ...tab, url: 'https://chromewebstore.google.com/detail/avibe' }, undefined, 'avibe.bot')).toBeUndefined();
    expect(browserTab({ ...tab, url: 'https://chrome.google.com/webstore/category/extensions' }, undefined, 'avibe.bot')).toBeUndefined();
  });
});
