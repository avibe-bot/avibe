# Avibe for Android

The app starts with the same bundled sign-in and instance picker as the iPhone
app. Sign in with an email code or password. Complete a required authenticator
or recovery code, then choose an available instance from your account. The last
selection reopens once a cold launch confirms that account and instance again.
Tap the Workbench instance name to switch instances, or the account avatar to
manage the account or sign out. This works with both Android bridge modes.
Older Workbench versions can still use the shell's account entry.

The bundled account page gets `window.avibeMobile`. The selected instance gets
`window.avibeNative` when Android System WebView supports the bridge. A
separate Android WebView profile keeps each account's control plane and runtime
cookies together and retires them at sign-out. Back closes Web overlays and
checks local same-origin history before returning to the account instance list.

The Android bridge keeps `localNotifications: 1` for compatibility with
released Workbench instances and advertises `localNotificationSettings: 1`
for notification settings owned by this App installation. The Workbench reads
`localNotifications.status()`, asks for `POST_NOTIFICATIONS` through
`localNotifications.enable()`, posts a device-local test through
`localNotifications.test()`, and persists the local opt-out through
`localNotifications.disable()`. The App owns the test notification text; the
page cannot supply notification content. These methods are also available on
the compatibility bridge.

On phones with Google Play services the release app also supports encrypted
background notifications. On Android 13 or later, a prior grant in response to
this app's permission request counts as consent while the app switch is on.
An inherited permission alone does not. On Android 12 or earlier the user can
opt in from Settings or a dismissible, one-time Home card. No extra dialog is
shown. The card offers only enable and dismiss. Turning off notifications or
retiring the account stops push and queues remote cleanup, which deletes both
the FCM token and its Firebase installation ID. A prior yes belongs
to this phone. After signing in again, the app registers anew only if both the
local switch and the system permission are still on. A refusal stays off.
The app binds through the current account profile and uses the
same Web Push relay endpoint as iOS. A confirmed instance subscription replaces
local unread alerts. An authenticated first delivery also confirms enrollment on
older instances. Only the test notification can appear in the foreground.
The Android `push: 2` bridge requests a pending tap when a listener mounts and
acknowledges it after delivery. This works with older Workbench pages. A tap
can retry for three minutes, but choosing another instance cancels navigation.
The notification itself remains available for another press until read or dismissed.
Without Google services or a working relay, notifications remain local and stop
when the system closes the app. The local test stays local.

Only the release variant includes the public `google-services.json` for
`bot.avibe.android`. The app reads it explicitly after consent. Firebase's
startup provider, automatic token registration and notification delegation are
disabled. The app accepts only encrypted data messages; it does not include
Analytics. Debug and fixture packages never use that Firebase project.

### Offline push exercise

Build from the repo root. Use a fresh, disposable API 35 emulator with no
active network, an isolated ADB server, and no other forwards or reverse
mappings. Set `ANDROID_SERIAL` to its emulator serial, `ANDROID_ADB_SERVER_PORT`
to its dedicated port (not 5037), and put the SDK's `adb` on `PATH`.

```sh
npm --prefix ui ci
npm --prefix ui run build
(cd android && ./gradlew --dependency-verification strict -I tests/push/init.gradle :app:assemblePushProbe)
node android/tests/mobile-account-fixture.mjs --workbench --compat-chat --local-notifications --push
```

With the fixture running, use the project's Python environment to run
`python android/tests/push/exercise.py`. It installs only the probe, then
uninstalls it and removes its port mappings. Restart the server for each run.
To exercise migration, set `PUSH_PROBE_PERMISSION=previous` for the Python
command. This seeds the disposable probe with a prior permission answer and
enabled local switch. The default exercise grants only the system permission.
The probe uses a synthetic token, a loopback relay and a real WebView, Android
Keystore, notification tray and tap. It injects data at the receiver boundary;
it does not contact Firebase or simulate Google cloud delivery. On AOSP, the
probe also simulates service availability. The ordinary fixture exercises the
no-Google fallback. A Google Play image checks real service availability, and
a separate physical-device test is needed for actual FCM delivery.

The build uses Android SDK platform 36 and Build Tools 35.0.0. The wrapper
pins Gradle 8.13 for Android Gradle Plugin 8.13.2 and Kotlin Gradle Plugin
2.3.10. JDK 17 or JDK 18 can run this combination. See the
[Android Gradle Plugin release notes](https://developer.android.com/build/releases/agp-8-13-0-release-notes),
[Gradle Java compatibility table](https://docs.gradle.org/8.13/userguide/compatibility.html#java_runtime),
and [Kotlin Gradle Plugin compatibility table](https://kotlinlang.org/docs/gradle-configure-project.html).
API 26 is the development floor for the WebView renderer recovery callback.
The provisional package is `bot.avibe.android`, with `.debug` and `.fixture`
suffixes for local builds. System WebView is the only Web runtime.

Every instance is reached through the Cloudflare tunnel. The direct connection
on the same Wi-Fi is switched off (`AndroidLanDirect.ENABLED`) until the App
has its own build of Iroh without port mapping: the published Android library
asks the router to open a port to the phone. With it, the App upgrades eligible
Workbench connections to the authenticated LAN path. The visible HTTPS URL and
Android certificate validation stay unchanged, and each failed direct stream
falls back to Cloudflare. There is no transport setting or prompt. WebViews
without both proxy-override features, devices with an explicit system HTTP
proxy or PAC, and networks without a validated LAN path keep using Cloudflare.
No remote hole punching or Iroh relay is used.

The minimum supported WebView engine is Chromium 111 (decision of December 17,
2026). On Android 9 and later, engines from 99 to 110 can still open Workbench
and see a dismissible notice once per Chromium major. Selecting **Got it**
remembers the acknowledgement across app restarts and in-place app upgrades.
Clearing app data or reinstalling starts fresh. Chromium 111 and later never
show the notice. Below 99, which has no CSS cascade layers, the sign-in page
has no layout: the App asks for a WebView update instead of opening it. Keep
the existing compatibility path for missing `MULTI_PROFILE` or
`DOCUMENT_START_SCRIPT`. Engines below the floor receive no new styling
workarounds.

The Gradle build packages the shared mobile Web UI and uses Python 3 to
generate its grouped open-source notices. Install the locked npm dependencies
before building.

```sh
npm --prefix ui ci
cd android
./gradlew :app:testDebugUnitTest :app:assembleDebug :app:assembleFixture
node --test tests/native-bridge.test.mjs
```

## Isolated emulator preview

To verify generated downloads, start the local account fixture with
`--workbench --generated-downloads --oversize-export`. Sign in with the
synthetic `normal@example.test` account and open Models → Usage. The 60-day
report contains Unicode labels and exercises a multi-chunk save into Downloads.
The 30-day report deliberately exceeds the 4 MiB limit. Use the system picker
to check save and cancel, and start the fixture with `fixture_compatibility`
to exercise the late bridge as well.

`AUTH-SETUP-947` drives the bundled Android account page through sign-in,
instance discovery, and selection into the built Workbench. The loopback
server can fail discovery after a password, email code, authenticator code,
or recovery code has been accepted. The tests retry from the same form and
check that the App reads the session without resending the credentials.
Cases with missing cookies and required enrollment exercise the states
that still need user action. The built Workbench verifies the synthetic
account's session on its `/api/session` route. Ordinary Python CI skips this
opt-in scenario.

From the repository root, build the Web UI and fixture APK, then start the
loopback server with Node.js 22.18 or newer:

```sh
npm --prefix ui run build
(cd android && ./gradlew :app:assembleFixture)
node android/tests/mobile-account-fixture.mjs --workbench --fail-first-discovery
```

In another terminal, with an isolated API 35 emulator and its dedicated ADB
server running, use a fresh fixture installation:

```sh
package=bot.avibe.android.fixture
adb -s "$ANDROID_SERIAL" install -r android/app/build/outputs/apk/fixture/app-fixture.apk
adb -s "$ANDROID_SERIAL" reverse tcp:48651 tcp:48651
adb -s "$ANDROID_SERIAL" reverse tcp:48652 tcp:48652
for variant in password code mfa totp recovery lost-proof lost-code enroll normal stale; do
  adb -s "$ANDROID_SERIAL" shell pm clear "$package"
  adb -s "$ANDROID_SERIAL" shell am start -W -n "$package/bot.avibe.android.MainActivity"
  pid=$(adb -s "$ANDROID_SERIAL" shell pidof "$package")
  adb -s "$ANDROID_SERIAL" forward tcp:19235 "localabstract:webview_devtools_remote_$pid"
  AVIBE_ANDROID_ACCOUNT_SCENARIO=1 python -m pytest \
    "tests/scenarios/auth_setup/test_auth_setup_scenarios.py::test_android_onboarding_authenticates_before_opening_workbench[$variant]" || break
done
```

On completion, remove the port forward and both reverse mappings before
stopping the fixture server and emulator.

`AUTH-SETUP-949` exercises account retirement on the compatibility path.
Start the loopback server with `--workbench --compat-chat` and no discovery
faults. Use the isolated `avibe_api35_aosp_arm64` emulator on `emulator-5562`
with ADB on port 5038, no default network, and the fixture APK and both reverse
mappings from above. Put `adb` on `PATH`, then run from the repository root:

```sh
AVIBE_ANDROID_COMPAT_SCENARIO=1 python -m pytest \
  tests/scenarios/auth_setup/test_android_compat_account_scenario.py
```

The test clears the fixture package and forces the two missing WebView
capabilities observed on HONOR 50. The real restricted message listener
remains in use. After an authenticated sign-out returns 503, the scenario
checks process replacement, same-origin account isolation, and cold launch
restoration. Ordinary CI skips this test. Launch without the flag on the
same emulator to check the ordinary profile and Workbench bridge.

The direct picker below supports the separate runtime regression tests.

Run its fixture server on the development machine and keep it open during the preview.

```sh
python3 tests/fixture_server.py
```

In another terminal, from `android/`, install the fixture package and connect
its four loopback endpoints to the local server.

```sh
for port in 48651 48652 48653 48654; do
  adb -s "$ANDROID_SERIAL" reverse "tcp:$port" "tcp:$port"
done
adb -s "$ANDROID_SERIAL" install -r app/build/outputs/apk/fixture/app-fixture.apk
adb -s "$ANDROID_SERIAL" shell am start -n bot.avibe.android.fixture/bot.avibe.android.MainActivity --ez fixture_picker true
```

1. Choose **Local test instance**. The login page should show **No native bridge
   on sign-in**. Continue with the prefilled test code.
2. **Fixture chat** should show **Native bridge ready** and **Frame transport
   denied**. Open a session and press Android Back to return to chat. Press Back
   again to return to Instances.
3. Open the instance and use **Open external page**. It should open outside the
   app. Use Android Back from the browser to return to the original chat.
4. Choose **Local test instance (browser mode)** and complete the same test
   login. Chat should show **No native bridge on this page** and the native
   browser-mode banner should display the installed WebView version.

The fixture uses synthetic sign-in and chat HTML on separate loopback origins.
It exercises the Android transport and navigation with real WebView documents.
The bridge checks reuse the shared `tests/fixtures/native_bridge_v1.json`
vectors used by the Node tests. The regular debug app loads the Web UI served
by the configured instance.
When finished, remove the four mappings with `reverse --remove tcp:<port>`.

### Isolated GitHub broker acceptance

`GitHubHandoff` and `FixtureGitHubSignIn` belong to the fixture source set.
The HTTPS acceptance build wires them into an exported copy with
`tests/wire-github-fixture.py`, after applying the loopback TLS configuration.
Build only `assembleFixture` from that copy. Use the existing sign-in form and
broker routes with an isolated issuer and an independent simulated browser
cookie store. The callback is delivered by the simulator inside the app.

The ordinary app build keeps its email and password fallback. Android App Links
association and actual browser dispatch require separate device evidence. For
local route and lifecycle tests, run `./gradlew --offline :app:testFixtureUnitTest`.
