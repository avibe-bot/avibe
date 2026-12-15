import { defineBackground } from 'wxt/utils/define-background';
import { fixtureOrigin } from '../config';
import { FixtureController } from '../lib/controller';

export default defineBackground(() => {
  if (fixtureOrigin) new FixtureController(fixtureOrigin).start();
});
