import { defineBackground } from 'wxt/utils/define-background';
import { encryptedFixture, fixtureOrigin } from '../config';
import { LinkController } from '../lib/link-controller';
import { FixtureController } from '../lib/controller';

export default defineBackground(() => {
  if (encryptedFixture) new LinkController(encryptedFixture, encryptedFixture.pageOrigin).start();
  else if (fixtureOrigin) new FixtureController(fixtureOrigin).start();
});
