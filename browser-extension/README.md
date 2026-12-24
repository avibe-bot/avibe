# Avibe browser extension

The Chrome Manifest V3 extension links an Avibe account to an instance and
hands over a tab the user selects. Release builds use the account service and
signed instance directory, then open an encrypted connection to a signed
`127.0.0.1` candidate. The instance must advertise a current loopback candidate;
the tunnel status in the directory does not control local availability.
Release builds do not dial Cloudflare tunnels or other network addresses.

Clicking the toolbar action gives Chrome's `activeTab` grant for the current
tab. The extension does not request access to every site or the `tabs`
permission. The account-service host permission is for OAuth and API requests;
the account host is excluded from handover. An explicit handover and the
existing tab, group, navigation, and redaction checks still apply.

## Release builds

Use `npm run build --prefix browser-extension` for production, or
`npm run build:staging --prefix browser-extension` for staging. Production uses
`https://avibe.bot` and `*-app.avibe.bot` instance origins. Staging uses
`https://dev.avibe.tech` and `*-app.avibe.tech`; only staging accepts an
`AVIBE_STAGING_ACCOUNT_ORIGIN` override to a canonical HTTPS loopback origin
for isolated verification. Both builds use Chrome 137 or newer for Ed25519
manifest verification. Output is `.output/chrome-mv3` or
`.output/chrome-mv3-staging`, respectively.

Set the following build inputs with either `AVIBE_PRODUCTION` or
`AVIBE_STAGING` as the prefix:

| Suffix | Input |
| --- | --- |
| `_MANIFEST_{ACTIVE,STANDBY}_KID` | Two distinct key IDs from the account service operator. Required for staging; production uses the checked-in pair unless all four manifest inputs are supplied explicitly. |
| `_MANIFEST_{ACTIVE,STANDBY}_PUBLIC_KEY` | Two distinct raw 32-byte Ed25519 public keys in unpadded base64url. Same rule as the key IDs. |
| `_CHROME_PUBLIC_KEY` | Chrome Web Store listing public key (base64 SPKI DER) for the intended extension ID. The item ID alone cannot reconstruct this key. |
| `_OAUTH_CLIENT_ID` | Public identifier matching the account service's `BROWSER_EXTENSION_CLIENT_ID`. |

The build fails if any required input is missing or invalid. Supplying one
production manifest override requires providing the full pair. The checked-in
production roots come from the
[signing owner's handoff](https://github.com/avibe-bot/avibe/issues/5788#issuecomment-7832486022).
Only public keys are bundled in `manifest-roots.json`. Keep both signing
private keys with the account service operator. Ship an extension containing
the next root before switching the account service to that `kid`.

For the first Chrome Web Store draft, choose the intended
`AVIBE_PRODUCTION_OAUTH_CLIENT_ID`, then run
`npm run build:store-draft --prefix browser-extension`. Zip the contents of
`.output/chrome-mv3-store-draft` and upload it as an unpublished draft. This
build omits the Chrome public key so the Store can assign the item ID.
After the upload, retrieve the listing public key and ID from the developer
dashboard, put the public key in `AVIBE_PRODUCTION_CHROME_PUBLIC_KEY`, and
register the client for that ID. Use the regular production command for the
package to distribute.

The operator must configure the same Chrome ID in `BROWSER_EXTENSION_CHROME_ID`,
the `https://<id>.chromiumapp.org/account` OAuth callback, and the instance's
exact `chrome-extension://<id>` browser channel origin. Once the account
service is ready, the instance owner can turn on **Allow the Avibe browser
extension to connect** in **Settings → Service** and restart Avibe using the
**Restart** button in Runtime control. The setting defaults to off. For
isolated acceptance use separate staging keys, a test account and instance,
and the Chrome ID derived from the staging public key.

## Fixtures and local acceptance

The popup fixture supplies an account, instance directory, identity outcomes, and requests
from extension session storage. It uses native Chromium tabs and tab groups for
handover and take-back. The extension fixture has a network-denying content
security policy and accepts tabs on the test's exact loopback origin.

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

The encrypted integration exercises the instance transport, Noise responder,
and browser-channel IPC against an isolated extension. The test supplies the
account service, keys, page, and active Turn. The `staging` case builds the
release code path with separate synthetic keys and no fixture build settings.
It uses the persisted instance setting and verifies OAuth, a signed loopback
connection even when the directory reports
the tunnel unavailable, Chrome's toolbar grant, a page read, pause, recovery
of the same handover, and take-back. The encrypted fixture case retains its
separate permissions, trust root, and HTTPS fallback to test the tunnel path.

The extension build uses Rust with `wasm32-unknown-unknown` and `wasm-bindgen`
CLI 0.2.126. Use the repository's locked Python development environment and
install both npm dependency sets above. On macOS, set
`AVIBE_LINK_FIXTURE_DIALOG_CHECK` to an executable whose `--details` prints `[]` when no
system authorization dialog is present. The fixture verifies both Chromium
keychain isolation flags in the live process before navigation and closes the
browser if the dialog check fails.

```sh
cargo test --locked --manifest-path browser-extension/noise/Cargo.toml
python -m pytest -q -s browser-extension/tests/instance-link-fixture.py
```

Pass `-k staging` to run only release-build acceptance with the pinned Chromium.
Set `AVIBE_LINK_FIXTURE_EVIDENCE` to an output directory for the request trace
and popup image. Set `AVIBE_LINK_FIXTURE_TEST_SNAPSHOT=1` on a local integration
checkout containing the instance snapshot changes. The snapshot test calls
`agent` IPC for an active test Turn. It verifies visible text, masks synthetic
password, card and CVV markers, exercises `user_turn`, and checks that a returned
hold stays unavailable across reconnection.

The encrypted fixture advertises a signed local candidate and verifies that
Chromium connects over HTTP with Noise before opening the HTTPS route. Closing
the loopback listener pauses the handover while Chromium reconnects to the
fixture HTTPS endpoint and recovers the same hold. The test checks exact
Origin and credential rejection on both listeners.

For the separate tunnel check, point the fixture account manifest at an
isolated TLS tunnel origin and register the unpacked extension's exact origin
on the temporary instance. With the popup and DevTools closed, verify that
GET response headers arrive before the first POST, that each downstream frame
arrives as the instance sends it, and that heartbeat traffic keeps the stream
usable past the edge's configured idle period. Repeat with a silent transport
and verify detachment and fresh authentication. At the first HTTP receiver,
check every request for the approved Origin and the absence of Cookie,
Authorization and query strings while the synthetic cookies are seeded.
