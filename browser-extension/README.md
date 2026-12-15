# Avibe Chrome popup fixture

This unpacked Manifest V3 project exercises the browser extension popup in
[#4862](https://github.com/avibe-bot/avibe/issues/4862). The popup follows the
frames in `ui/design/frames/browser-extension` and imports the web UI's
components and theme directly.

The test supplies an account, instance directory, identity outcomes, and requests
from extension session storage. It uses native Chromium tabs and tab groups for
handover and take-back. The extension fixture has a network-denying content
security policy. Only an explicit fixture build enables its popup and tab group
permissions, and those interactions accept tabs on the test's exact loopback
origin. The production connection acceptance is tracked separately from this UI
fixture.

From the repository root, with the Playwright Chromium version already installed:

```sh
npm ci --prefix ui
npm ci --prefix browser-extension
npm test --prefix browser-extension
npm run test:e2e --prefix browser-extension
```

The browser test builds and loads the fixture into a temporary Chromium profile
and deletes the profile when the test ends. It captures six popup states in
`browser-extension/test-results/`. Set `AVIBE_BROWSER_HEADED=1` to see the same
run in a visible Chromium window. `npm run build --prefix browser-extension`
validates the build with the fixture disabled.

The Chromium test uses native group APIs to move a group between windows,
move tabs in and out, close the last tab, and disband a group. It also stops the
extension worker and checks what the next popup shows. Manual tab-strip drag
and a full Chrome restart are outside this automated run.
