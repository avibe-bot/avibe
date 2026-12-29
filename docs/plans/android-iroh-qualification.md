# Android Iroh packaging and runtime evidence (#6793)

The same-Wi-Fi path ships the official
`computer.iroh:iroh-android:1.2.0` binding in every Android application
variant. Cloudflare remains the authenticated rendezvous and automatic
per-stream fallback; Iroh carries only validated LAN traffic.

- [x] Package only the four supported Android ABIs: `armeabi-v7a`,
  `arm64-v8a`, `x86`, and `x86_64`. Exclude desktop Iroh resources from every
  variant.
- [x] Build debug, unsigned release, and `irohProbe` normally, under strict
  Gradle dependency verification. No qualification property or opt-in build
  is required.
- [x] Generate the in-app Android notice inventory from the exact resolved
  runtime graph. The shipping graph has exactly 17 Maven coordinates, plus the
  libffi 3.4.4 native code bundled by JNA 5.15.0. The Iroh native inventory
  contains 340 Android-target Cargo crates, the Rust 1.99.1 standard library,
  260 unique notice texts, and 10 MPL-2.0 source offers. Canonical license
  texts retain the seven standard-class crates' declared author lists.
- [x] Prove verification fails closed by corrupting the checked-in SHA-256 for
  `iroh-android-1.2.0.aar` in an isolated project and requiring offline
  `releaseRuntimeClasspath` resolution to reject that artifact.
- [x] Run the probe on a disposable API 35 arm64 emulator. It installs the
  Android context, binds two endpoints, validates the exact peer ID, opens the
  production CONNECT transport, preserves prefetched TLS bytes after the HTTP
  200 response, and proves that closing a stream cancels a blocked native read.

The original four-ABI qualification measured 55,193,447 bytes for the unsigned
release APK, 57,779,196 bytes for debug and 57,779,260 bytes for the probe.
The native payloads measured for each ABI were:

| ABI | `libiroh_ffi.so` | `libjnidispatch.so` |
| --- | ---: | ---: |
| `armeabi-v7a` | 8,936,756 bytes | 122,372 bytes |
| `arm64-v8a` | 12,831,624 bytes | 168,280 bytes |
| `x86` | 14,261,880 bytes | 120,256 bytes |
| `x86_64` | 14,389,448 bytes | 118,688 bytes |

The earlier packaging qualification measured a 51,857,508-byte universal APK
increase from adding Iroh to the same mobile assets. The direct-download
release APK now includes only `arm64-v8a` and `armeabi-v7a`. This excludes
x86 Chromebooks. The release App Bundle and the debug, fixture and probe APKs
retain all four ABIs.

## Reproduce

Use the Android build prerequisites in `android/README.md`. From `android/`,
build and inspect the four APKs and release bundle under strict dependency
verification. The release APK stays unsigned.

```sh
./gradlew --dependency-verification strict \
  :app:assembleDebug :app:assembleFixture :app:assembleIrohProbe \
  :app:assembleRelease :app:bundleRelease
python3 tests/iroh_apks.py
python3 tests/dependency_verification.py
```

On a fresh emulator, set `ANDROID_SERIAL` to its exact `emulator-NNNN` serial
and use the same isolated ADB server as the emulator. The probe is fully local:
it does not open an activity or connect to a user instance.

```sh
adb -s "${ANDROID_SERIAL:?Set the emulator serial}" install app/build/outputs/apk/irohProbe/app-irohProbe.apk
adb -s "$ANDROID_SERIAL" shell am instrument -w bot.avibe.android.irohprobe/bot.avibe.android.IrohProbe
```

Require
`INSTRUMENTATION_RESULT: iroh=context, endpoint bind, CONNECT stream and blocked-read cancellation OK`
and `INSTRUMENTATION_CODE: -1` (Android `RESULT_OK`).

The API 35 arm64 emulator passed. Runtime validation on the Honor 50 and on
the other three ABIs remains pending before claiming that device coverage.
