import { readdirSync, readFileSync } from 'node:fs';
import { join, relative } from 'node:path';
import { expect, it } from 'vitest';

import { DEVICES_PATH, SETUP_REMOTE_ACCESS_PATH } from '../components/devices/paths';

// Every page that asks the App for its claim dialog, and where it stands. The shell opens the dialog
// only for the pages it lists itself; for any other page the button does nothing, without a word.
const PAGES: Record<string, string> = {
  'components/devices/DevicesPage.tsx': DEVICES_PATH,
  'components/onboarding/SetupRemoteAccess.tsx': SETUP_REMOTE_ACCESS_PATH,
};

it('the shell lists every page that asks it for the claim dialog', () => {
  const src = join(__dirname, '..');
  const asking = (readdirSync(src, { recursive: true }) as string[])
    .filter((file) => /\.tsx?$/.test(file) && !/\.test\.tsx?$/.test(file)
      && /\b(useDesktopClaimRequest|presentDesktopClaim)\(/.test(readFileSync(join(src, file), 'utf8')))
    .map((file) => relative(src, join(src, file)).replaceAll('\\', '/'))
    .filter((file) => !file.startsWith('desktop/')); // where the request itself is written
  expect(asking.sort()).toEqual(Object.keys(PAGES).sort());

  const shell = readFileSync(join(src, '../../desktop/src-tauri/src/instance_client.rs'), 'utf8');
  const listed = /const CLAIM_ROUTES: [^=]*= \[([^\]]*)\]/.exec(shell)?.[1].match(/"[^"]+"/g)?.map((route) => route.slice(1, -1));
  for (const path of Object.values(PAGES)) expect(listed).toContain(path);
  // And these pages really stand there.
  const routes = readFileSync(join(src, 'App.tsx'), 'utf8');
  expect(routes).toContain(`<Route path="${SETUP_REMOTE_ACCESS_PATH}" element={<SetupRemoteAccess />} />`);
  expect(routes).toContain(`<Route path="${DEVICES_PATH.replace('/settings/', '')}" element={<DevicesPage />} />`);
});
