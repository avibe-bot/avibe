# Android Iroh qualification (#6793, PR 1)

The same-Wi-Fi path needs an Android binding. First establish the cost and
loadability of the official `computer.iroh:iroh-android:1.2.0` artifact.

- [x] Keep the dependency, desktop resource exclusions and probe in an
  opt-in debug build. Ordinary APKs retain their existing dependencies and
  notices. This slice adds no routing, account, network or UI behavior.
- [x] Compare the qualification APK with the same app built without Iroh.
  Check the actual archives for all four Android ABIs, native sizes and
  desktop payloads. A missing ABI or a bundled desktop library can pass
  compilation, so inspect the ZIP entries after packaging.
- [x] Run the probe on a disposable emulator. Install the application context
  and round-trip a public endpoint ID through the native binding. This catches
  loader and JNI failures that archive inspection cannot detect.

Before shipping Iroh, cover the binding (MIT or Apache-2.0), JNA (LGPL-2.1
or later or Apache-2.0), and bundled native and JVM dependencies in the
product notice review. The qualification APK is for local testing only.

## Reproduce

Use the Android build prerequisites in `android/README.md`. From `android/`,
build the three APKs together so the debug baseline and probe share the same
mobile bundle. `-PqualifyIroh=true` adds a separate debug build type for this
invocation. The release APK stays unsigned.

```sh
./gradlew -PqualifyIroh=true :app:assembleDebug :app:assembleRelease :app:assembleIrohProbe
python3 tests/iroh_apks.py
```

On a fresh emulator, set `ANDROID_SERIAL` to its exact `emulator-NNNN` serial
and use the same isolated ADB server as the emulator. The probe runs without
opening an activity or connecting to an instance.

```sh
adb -s "${ANDROID_SERIAL:?Set the emulator serial}" install app/build/outputs/apk/irohProbe/app-irohProbe.apk
adb -s "$ANDROID_SERIAL" shell am instrument -w bot.avibe.android.irohprobe/bot.avibe.android.IrohProbe
```

Require both `INSTRUMENTATION_RESULT: iroh=context and endpoint ID OK` and
`INSTRUMENTATION_CODE: -1` (Android `RESULT_OK`). The API 35 arm64 emulator
passed. The debug APK was 3,381,281 bytes and the probe was 55,238,789 bytes
(+51,857,508 bytes). These are universal APK sizes. The Honor 50 and the
other three ABIs still need runtime checks before claiming device coverage.
