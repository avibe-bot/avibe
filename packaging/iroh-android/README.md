# iroh Android binary qualification gate

This directory owns the build recipe, runtime qualification gate, and
owner-triggered publication contract for Avibe's Android `libiroh_ffi.so`
AAR (`iroh-android-1.2.0-1.aar`). It mirrors `packaging/iroh-apple/`.

## Pin and feature policy

The gate checks out `n0-computer/iroh-ffi` tag `v1.2.0` at commit
`66a8d619a4d791d458d582f312df6e0ab42bc541` with its unmodified `Cargo.lock`
(resolving `iroh` and `iroh-relay` `1.4.1`, and `noq` `1.4.0`).

Before building, `Cargo.toml` is patched so `iroh` uses:

```toml
iroh = { version = "1.0.0", default-features = false, features = ["metrics", "tls-ring"] }
```

This matches `packaging/iroh-apple/`: `portmapper` is dropped so binding an
endpoint never probes the local network for a router via SSDP (UDP 1900) or
NAT-PMP/PCP (UDP 5351), and multicast/mDNS/local-network discovery stays out of
the resolved graph. Because published `irpc-iroh` (pulled by `iroh-services`)
requests `iroh`'s default features, the build script vendors the locked
dependencies, appends the vendor config to `.cargo/config.toml` (preserving
upstream's 16 KB page-size linker flags), and patches only `irpc-iroh`'s `iroh`
edge to `default-features = false`. Every Cargo command uses `--locked`.

The Kotlin API stays the published upstream one:

- `computer.iroh:iroh:1.2.0` JAR (UniFFI Kotlin bindings) comes directly from
  Maven Central.
- `classes.jar` (`computer.iroh.IrohAndroid`) is copied byte-for-byte from the
  SHA-256-verified published `computer.iroh:iroh-android:1.2.0` AAR.
- Only the four native libraries (`jni/<abi>/libiroh_ffi.so`) are built anew,
  and `AndroidManifest.xml` sets `android:minSdkVersion="26"` to match the App.

## What the gate proves

On hosted GitHub Actions `ubuntu-24.04` runners:

1. Verifies the exact upstream `iroh-ffi` commit and published upstream AAR
   SHA-256, applies the feature patch, and asserts the resolved feature graphs
   for all four Android targets (`aarch64-linux-android`,
   `armv7-linux-androideabi`, `i686-linux-android`, `x86_64-linux-android`)
   contain `metrics` and `tls-ring` and exclude `portmapper`,
   `fast-apple-datapath`, and multicast/mDNS/local-network discovery.
2. Cross-builds `libiroh_ffi.so` for all four Android ABIs (`arm64-v8a`,
   `armeabi-v7a`, `x86`, `x86_64`) with pinned Rust (`1.91.0`) and pinned
   Android NDK (`27.2.12479018`) targeting Android API 26.
3. Verifies every built `.so` and the assembled AAR with `check_elf.py` and
   `llvm-readelf -lW`: correct ELF class and machine, 16 KB `PT_LOAD`
   alignment (`0x4000`) and offset/vaddr congruence modulo 16 KB on every
   loadable segment, `.note.android.ident` API level `26`, exported callable
   default-visibility `STT_FUNC`
   `Java_computer_iroh_IrohAndroid_installAndroidContext` JNI symbol, exact
   `classes.jar` SHA-256, and `minSdkVersion="26"`.
4. Builds two isolated `app-irohProbe.apk` binaries in temporary copies of
   `android/` (leaving `android/` in the repository untouched):
   - **Control**: published `computer.iroh:iroh-android:1.2.0` from Maven Central.
   - **Qualified**: our rebuilt `iroh-android-1.2.0-1.aar` via a scoped Gradle
     `ivy` repository (`metadataSources { artifact() }`) alongside published
     `computer.iroh:iroh:1.2.0`, `net.java.dev.jna:jna:5.15.0@aar`, and
     `org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0`.
5. Proves Gradle `--dependency-verification strict` (with `verify-metadata=true`)
   passes for both `irohProbeRuntimeClasspath` and `releaseRuntimeClasspath`,
   and fails closed offline when `iroh-android-1.2.0-1.aar`'s SHA-256 is
   corrupted.
6. Verifies the qualified APK's four `lib/<abi>/libiroh_ffi.so` binaries match
   the built AAR's NDK build and API 26, remain 16 KB aligned, and differ from
   the control APK's binaries.
7. Boots an isolated, per-run owned `system-images;android-34;google_apis;x86_64`
   emulator (dedicated foreground ADB server, unique AVD token verified before
   any mutation, per-run `mktemp` workspace) on KVM and captures network
   traffic with a tracked-PID `tcpdump` bracketed by start/end loopback markers
   across the full `IrohProbe` run (published Kotlin classes calling
   `IrohAndroid.installAndroidContext`, `Endpoint.bind`, post-bind hold, full
   direct `CONNECT` + bidirectional stream round trip, post-stream hold, and
   blocked-read close) for both APKs:
   - Control APK must pass instrumentation, keep `tcpdump` alive across both
     bracketing markers, and emit at least one packet to UDP port 1900 or 5351.
   - Qualified APK must pass instrumentation (proving published Kotlin classes
     match our rebuilt `libiroh_ffi.so`), keep `tcpdump` alive across both
     bracketing markers, record non-zero UDP traffic, and emit zero packets to
     port 1900 or 5351.
8. Collects target-resolved redistribution notices into
   `iroh-android-support.zip` using `scripts/cargo_notices.py` with the merged
   `packaging/iroh-apple/license-sources.json` +
   `android/licenses/iroh-rust-policy-overlay.json` policy and pinned Rust
   distribution notices.

## Publication and consumer pin

`release.json` starts in `pending` state with `"sha256": null`; consumers must
reject pending pins.

A manual `workflow_dispatch` on `master` in `avibe-bot/avibe` may supply
`release_tag=iroh-android-v1.2.0-1` and an optional `source_sha` (full lowercase
40-character SHA of a proven `master` ancestor commit; empty defaults to
`GITHUB_SHA`, mirroring `.github/workflows/android-release.yml`). `dry_run`
defaults to `true`.

- **Qualification and backstop checks:** Any tagged dispatch (`release_tag != ""`)
  or source-pinned dispatch (`source_sha != ""`) requires an exact-SHA passing
  full master `lint.yml` + `ios-gate.yml` backstop
  (`scripts/ci_release_backstop.py --source-sha`) for the resolved `source_sha`.
  When `source_sha` is supplied, the workflow also requires build/notice/release
  inputs to match `master` head and runs the Android App/UI runtime proof from
  that commit.
- **Tag collision and workflow equality checks:** Refusing any existing tag or
  release (including drafts) runs when `release_tag` is explicitly supplied
  (both tagged dry runs and publication preflight), not on untagged
  qualification runs. Requiring `.github/workflows` to match `master` head
  applies specifically to tagged publication (`release_tag != ""` and
  `dry_run == false`), where `GITHUB_TOKEN` creates the tag and release.

Only an explicit tagged `dry_run=false` dispatch on `master` enters `publish`.
After `release.py preflight`, `publish_release.py` performs create-only
publication via the GitHub REST API: it rejects any unexpected file in `dist/`,
verifies `source_sha` ancestry against `GITHUB_SHA` when they differ,
atomically reserves `refs/tags/<tag>` at the resolved `source_sha` (defaulting
to `GITHUB_SHA`, failing closed on HTTP 422 conflict), creates a fresh draft
release, uploads only the exact verified manifest asset set plus
`iroh-android-release.json`, rechecks ref immutability, release uniqueness,
draft status, and the live draft's exact asset IDs, states, sizes, and SHA-256
digests against upload receipts before finalizing only that release ID with
`make_latest: "false"` and `<!-- avibe:update-notification=none -->`. Owner
approval is required before running `publish`. After publication, download and
independently hash every asset before promoting `release.json` to `published`
and switching `android/` to consume the AAR.
