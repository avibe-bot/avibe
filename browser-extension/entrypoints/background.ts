import { defineBackground } from 'wxt/utils/define-background';
import { browserRelease, encryptedFixture, fixtureOrigin } from '../config';
import { isManagedInstanceOrigin } from '../lib/manifest-trust';
import { LinkController } from '../lib/link-controller';
import { FixtureController } from '../lib/controller';

export default defineBackground(() => {
  if (browserRelease) {
    const { account, instanceDomain } = browserRelease;
    new LinkController(account, {
      allowsInstanceOrigin: (origin) => isManagedInstanceOrigin(origin, instanceDomain),
      localOnly: true,
    }).start();
  } else if (encryptedFixture) new LinkController(encryptedFixture, {
    allowsInstanceOrigin: (origin) => new URL(origin).hostname === 'instance.fixture.test',
    localOnly: false, pageOrigin: encryptedFixture.pageOrigin,
  }).start();
  else if (fixtureOrigin) new FixtureController(fixtureOrigin).start();
});
