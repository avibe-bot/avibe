import { readdirSync, readFileSync } from 'node:fs';
import { join, relative } from 'node:path';
import { expect, it } from 'vitest';

import { DEVICES_PATH, SETUP_REMOTE_ACCESS_PATH } from '../components/devices/paths';
import { DESKTOP_CLAIM_PAGES } from './claimContract';

// Every page that asks the App for its claim dialog, and where it stands.
const PAGES: Record<string, string> = {
  'components/devices/DevicesPage.tsx': DEVICES_PATH,
  'components/onboarding/SetupRemoteAccess.tsx': SETUP_REMOTE_ACCESS_PATH,
};

it('every page that asks the shell for the claim dialog is in what both agree on, and stands there', () => {
  const src = join(__dirname, '..');
  const asking = (readdirSync(src, { recursive: true }) as string[])
    .filter((file) => /\.tsx?$/.test(file) && !/\.test\.tsx?$/.test(file)
      && /\b(useDesktopClaimRequest|presentDesktopClaim)\(/.test(readFileSync(join(src, file), 'utf8')))
    .map((file) => relative(src, join(src, file)).replaceAll('\\', '/'))
    .filter((file) => !file.startsWith('desktop/')); // where the request itself is written
  expect(asking.sort()).toEqual(Object.keys(PAGES).sort());
  expect([...DESKTOP_CLAIM_PAGES].sort()).toEqual(Object.values(PAGES).sort());

  const routes = readFileSync(join(src, 'App.tsx'), 'utf8');
  expect(routes).toContain(`<Route path="${SETUP_REMOTE_ACCESS_PATH}" element={<SetupRemoteAccess />} />`);
  expect(routes).toContain(`<Route path="${DEVICES_PATH.replace('/settings/', '')}" element={<DevicesPage />} />`);
});
