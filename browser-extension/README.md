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
run in a visible Chromium window.

The Chromium test uses native group APIs to move a group between windows,
move tabs in and out, close the last tab, and disband a group. It also stops the
extension worker and checks what the next popup shows. Manual tab-strip drag
and a full Chrome restart are outside this automated run.

The encrypted integration uses a separate build. It runs the production instance
HTTPS route, Noise responder, and browser-channel IPC against an isolated
extension. The account service, trust root, page, and active Turn are supplied
by the test. The normal extension build has no instance transport enabled.

For `npm run build --prefix browser-extension`, supply the two production
manifest roots as `AVIBE_PRODUCTION_MANIFEST_{ACTIVE,STANDBY}_KID` and
`AVIBE_PRODUCTION_MANIFEST_{ACTIVE,STANDBY}_PUBLIC_KEY`. Each value for
`PUBLIC_KEY` is one raw 32-byte Ed25519 public key in unpadded base64url.
The build fails if either pair is missing or the IDs or public keys are
duplicated. The resulting package contains `manifest-roots.json`.

For a staging package, run `npm run build:staging --prefix browser-extension`
with `AVIBE_STAGING_MANIFEST_{ACTIVE,STANDBY}_KID` and
`AVIBE_STAGING_MANIFEST_{ACTIVE,STANDBY}_PUBLIC_KEY` from staging's separate
signers. The encrypted fixture uses its own trust root and ID and has a
separate output directory. Ship a package containing the next root before
switching the account service to that `kid`.

The extension build uses Rust with `wasm32-unknown-unknown` and `wasm-bindgen`
CLI 0.2.126. Use the repository's locked Python development environment and
install both npm dependency sets above. On macOS, set
`AVIBE_LINK_FIXTURE_DIALOG_CHECK` to an executable that prints `0` when no
system authorization dialog is present. The fixture verifies both Chromium
keychain isolation flags in the live process before navigation and closes the
browser if the dialog check fails.

```sh
cargo test --locked --manifest-path browser-extension/noise/Cargo.toml
python -m pytest -q -s browser-extension/tests/instance-link-fixture.py
```

Set `AVIBE_LINK_FIXTURE_EVIDENCE` to an output directory for the request trace
and popup image. Set `AVIBE_LINK_FIXTURE_TEST_SNAPSHOT=1` on a local integration
checkout containing the instance snapshot changes. The snapshot test calls
`agent` IPC for an active test Turn. It verifies visible text, masks synthetic
password, card and CVV markers, exercises `user_turn`, and checks that a returned
hold stays unavailable across reconnection.

The loopback fixture advertises a signed local candidate and verifies that
Chromium connects over HTTP with Noise before opening the HTTPS route. Closing
the loopback listener ends its active hold. Chromium then reconnects to the
fixture HTTPS endpoint and needs a new explicit handover. The test checks
exact Origin and credential rejection on both listeners.

For the separate tunnel check, point the fixture account manifest at an
isolated TLS tunnel origin and register the unpacked extension's exact origin
on the temporary instance. With the popup and DevTools closed, verify that
GET response headers arrive before the first POST, that each downstream frame
arrives as the instance sends it, and that heartbeat traffic keeps the stream
usable past the edge's configured idle period. Repeat with a silent transport
and verify detachment and fresh authentication. At the first HTTP receiver,
check every request for the approved Origin and the absence of Cookie,
Authorization and query strings while the synthetic cookies are seeded.
