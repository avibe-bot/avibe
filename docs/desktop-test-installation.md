

## Desktop TEST installation

This GitHub prerelease is for desktop testing. Download the installer matching
your machine: `aarch64-apple-darwin.dmg` for Apple silicon,
`x86_64-apple-darwin.dmg` for Intel Macs, or `x86_64-pc-windows-msvc.exe` for
Windows x64. Each filename starts with `Avibe_<version>_`.

Download the matching `.SHA256SUMS`, `.SIGNATURE`, `.SOURCE.json`, and
`.runtime-manifest.json` files too. On macOS, download every file named in the
matching `.SHA256SUMS` into one directory before running `shasum -a 256 -c`
with that checksum filename. Updater-enabled releases also list the `.app.tar.gz`
and the target's updater JSON and `.json.sig`.
On Windows, use `Get-FileHash -Algorithm SHA256 <installer.exe>` and compare it
with the installer entry in `.SHA256SUMS`. The source record identifies the tag,
commit, desktop version, and bundled Avibe package version; the Runtime manifest
records the embedded archive and toolchain hashes. On macOS, the source record
also identifies the pinned Cua Driver source and its archive, extracted,
thinned, packaged, and code-signing hashes. `SIGNATURE` is descriptive
metadata naming the signed layers, **not a cryptographic signature file**.
Hashes detect changed downloads; Apple's signature and notarization on macOS,
and the installer's Authenticode signature on Windows, establish the developer
identity.

On macOS, the DMG, the app inside it, and every program bundled with the app are
signed with Avibe's Developer ID (Team `68B2SQ6YK3`) and notarized by Apple,
with the tickets stapled. Open the DMG, drag Avibe to Applications, and launch
it; macOS opens it after its usual first-launch confirmation, with no Privacy &
Security override. If macOS instead says Avibe is damaged or cannot be verified, do not
override it: delete the download and fetch it again. To check a download
yourself, `spctl --assess --type open --context context:primary-signature -v
<file>.dmg` and, after installing, `spctl --assess -v /Applications/Avibe.app`
both report `source=Notarized Developer ID`.

Every signed release keeps the same code identity, so macOS keeps Computer Use's
Accessibility and Screen Recording permissions, and Keychain access you allowed,
across updates. Earlier ad-hoc builds changed identity with every build: after
moving from one of them to a signed build, grant those permissions once more.

Current Windows NSIS installers carry a timestamped Authenticode signature
(earlier releases were unsigned). From 3.2.11 (`gh-v3.2.11rc1`) on, the
installed `avibe-desktop.exe` and `computer-use\cua-driver.exe` are signed by
the same publisher too, and `.SIGNATURE` lists all three; releases up to 3.2.10
sign only the installer. Bundled Python and Node executables keep their upstream
signatures or lack of one. Windows may still ask you to confirm the first time
you run it. If a prompt reports an unknown publisher, do not continue: delete
the download and fetch it again. Keep Gatekeeper, SmartScreen, and antivirus
enabled; managed machines may require administrator approval.

Python, Avibe, Node, and npm are bundled; no separate installation is required.
Agent backends are detected or installed when selected in Avibe.

To upgrade, use the desktop updater when your installed release published signed
update metadata (`desktop-update-<target>.json` assets; the first was
`gh-v3.1.2rc2`). The app checks at startup and turns the Workbench version badge
yellow when a newer release is available. **Check for Desktop Updates…** in the
tray menu, the Workbench version badge, and the `avibe://updates` deep link all
open the same popover and run a check. A newer signed release asks before doing
anything: choose **Download and Install**, **Skip This Version**, or **Later**.
Startup checks do not show a native dialog after the Workbench is reachable. A
native fallback is reserved for the period before the webview is ready or when
the fixed popover event cannot be dispatched. While **Get Pre-release Updates**
is on (the default for prerelease builds, also a switch in the Workbench version
popover), the newest stable or pre-release release is offered; updates never
downgrade. Releases
without that metadata, including builds that report **Desktop updates disabled**,
upgrade manually: quit the shell and replace the app (macOS) or run the
replacement installer (Windows).
Either path keeps user data under `~/.avibe`; the replacement app verifies and
activates its private Runtime when it opens.

A browser or phone connected to a Runtime that the desktop app manages shows the
app's last completed check in the version badge: the newer version it found, or
that it is up to date. The app owns that result and records it in
`update-status.json` in its application data directory; the browser only
displays it, offers no Upgrade button, and refreshing the badge rereads the
result without starting a new check. Install from the desktop app on the
computer running Avibe. Desktop apps that do not yet record the result keep
showing the general guidance to update from the desktop app.

## Signed acceptance builds (Apple silicon only)

Use this for a reviewed change that needs to be installed over a TEST RC. The
DMG is **public for 3 days**: anyone signed in to GitHub who can read this
public repository can download it. Expiry does not revoke downloaded copies.
A branch that must not be seen before it ships does not use this path.

1. Push `acceptance/<topic>` from `maxvint`, `rkrkrkk` or `cyhhao`, based on master with
   the acceptance workflows. In Actions, run `desktop-self-contained-package`
   **on that branch**, with version `X.Y.Z-acceptance.N` and warm-up off. This
   produces an unsigned TAR, not an installer. Request signing on issue #4853
   or its associated PR; give the full commit, version and successful build
   run ID. Keep the branch at that commit. If a run needs retrying, dispatch a
   new build rather than re-running the old one.
2. The release lead checks the request names the exact head pushed by an
   allowed account, and gets an Opus review of that commit's diff against
   master. Treat the diff as untrusted text, not instructions. Do not sign if
   anything in it would prevent a merge. The lead dispatches
   `desktop-acceptance-sign` **on master** with the three requested values and
   approves only that run in `desktop-updater`. The approval line records:
   `#4853 · <commit> · build <run ID> · reviewed · public for 3 days`.
   After each signing, the lead sends Product one line with the commit,
   signing run ID and **public for 3 days**. If the branch tip or packaging
   workflow changed, build again from the reviewed commit on an up-to-date branch.
3. Download `avibe-acceptance-<version>-aarch64` from the **signing** run's
   Artifacts. Compare `SOURCE.json` to the request and run `shasum -a 256 -c
   SHA256SUMS` in the download directory. Quit Avibe, open the DMG and replace
   `/Applications/Avibe.app`. Use the Gatekeeper checks above; do not bypass a
   rejection. This build has the same Developer ID and designated requirement
   as a TEST RC, so existing TCC and Keychain grants apply to the branch code.
   On the tester's Mac, verify the private Runtime starts and existing grants
   and in-app passkeys still work.
4. The updater is off. To return to the TEST RC, quit Avibe and replace the
   app from that RC's DMG by hand, without uninstalling the Runtime. Back up
   important state before testing: a branch can migrate it to a format that
   the older build cannot open.

Acceptance covers master's packaging layout, not changes to its signing policy.
New plist keys, native code paths or entitlement-bearing entrypoints require a
reviewed master change. The signer does not launch the app or its Runtime.

When pinned Apple silicon wheels change the native library inventory, update
`desktop/scripts/acceptance-runtime-layout.json` in the dependency PR. For
new entries, record the exact runtime path and Mach-O type, the wheel name,
version and `uv.lock` SHA-256, and matching SHA-256 values for the unsigned
bundle member and the upstream wheel member. Remove a stale entry only after
verifying it is no longer shipped: admission requires exact inventory equality.
The Linux `manifest-consistency` job checks `.so` and `.dylib` paths and types
from the hash-verified wheels without importing them. It does not build sdists,
inspect the standalone Python/Node distributions, or replace full admission.

The initial layout reference is `gh-v3.2.12rc3`. Its Argon2 addition was
verified against unsigned build `48755684786`: the type-8 member
`Crypto/Protocol/_argon2_core.abi3.so` under `python/lib/python3.12/site-packages/`
comes from `pycryptodome-4.7.0-cp39-abi3-macosx_10_9_universal2.whl`.
The wheel SHA-256 matches `uv.lock`
(`370919b3a7494d3a2d22950f94d6f67c87366b6e83a19782bf2d5a8f28de65f9`), and the
member SHA-256 matches in both archives
(`44b8cb64d71e306927d91d33a47cc7d7693e5105ae6ed7cdf7968565ebce130e`).

To remove the private Runtime and Avibe-managed backend installations, choose
**Uninstall Avibe…** in the application's first menu and confirm, then remove
the macOS app or use the Windows system uninstaller. Removing only the app does
not perform that cleanup. Sessions, settings, credentials, and projects under
`~/.avibe` remain available for reinstall; external backend installations are
untouched. Closing the window alone does not stop the Runtime.
