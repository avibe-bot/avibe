# Avibe for Android

The Android app opens a user-approved HTTPS instance in Android System WebView.
Enter the instance origin, confirm that you trust it, and sign in through the
instance's Web flow. Touch and hold a saved instance to remove it. The selected
instance gets the `app: 1` capability of `window.avibeNative` v1 when WebView
supports both required AndroidX WebKit features. Avibe login hosts stay inside
the app and receive the ordinary Web page. A user-initiated external link opens
in the system browser. Back uses the immediate instance history entry, then
returns to Instances when there is no same-origin entry. The WebView owns
cookies. Browser mode keeps the Web sign-in and chat flow available.

The build uses Android SDK platform 36 and Build Tools 35.0.0. The wrapper
pins Gradle 8.13 for Android Gradle Plugin 8.13.2 and Kotlin Gradle Plugin
2.3.10. JDK 17 or JDK 18 can run this combination. See the
[Android Gradle Plugin release notes](https://developer.android.com/build/releases/agp-8-13-0-release-notes),
[Gradle Java compatibility table](https://docs.gradle.org/8.13/userguide/compatibility.html#java_runtime),
and [Kotlin Gradle Plugin compatibility table](https://kotlinlang.org/docs/gradle-configure-project.html).
API 26 is the development floor for the WebView renderer recovery callback.
The device matrix will establish the supported Android and WebView versions.
The provisional package is `bot.avibe.android`, with `.debug` and `.fixture`
suffixes for local builds. System WebView is the only Web runtime.

```sh
cd android
./gradlew :app:testDebugUnitTest :app:assembleDebug :app:assembleFixture
node --test tests/native-bridge.test.mjs
```

## Isolated emulator preview

Use the assigned emulator serial. Run the fixture server on the development
machine and keep it open during the preview.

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
adb -s "$ANDROID_SERIAL" shell am start -n bot.avibe.android.fixture/bot.avibe.android.MainActivity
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
