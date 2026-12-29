# Android instance proxy probe

The probe uses a disposable emulator with both AndroidX WebKit proxy features.
It tests ordinary certificate verification with `https://instance.example`,
same-origin cookies, SSE, WSS, another origin, and clearing the proxy. A second
launch verifies that the route stays out of the way when Android has an HTTP
proxy configured. Both upstream servers and the Android ADB server listen on
the local host. The probe generates a fresh test CA and leaf each run. Only the
opt-in probe APK includes the Activity and test CA, and only
`instance.example` and `localhost` trust that CA.

Run `npm --prefix ui ci` from the repository root if the UI dependencies are
missing. Use a disposable API 35 emulator, an isolated Android user home and
ADB server, and free ports 48793 and 48794. For example, on Apple Silicon with
the Android 35 ARM64 default image installed, run the following in Bash from
the repository root. Choose different emulator and ADB ports if needed.

```sh
export ANDROID_HOME="$HOME/Library/Android/sdk"
export ANDROID_USER_HOME="$(mktemp -d)"
export ANDROID_AVD_HOME="$ANDROID_USER_HOME/avd"
export ANDROID_ADB_SERVER_PORT=5049 ANDROID_SERIAL=emulator-5588
export ADB_SERVER_SOCKET="tcp:127.0.0.1:$ANDROID_ADB_SERVER_PORT"
mkdir -p "$ANDROID_AVD_HOME"
"$ANDROID_HOME/cmdline-tools/latest/bin/avdmanager" create avd --name avibe_proxy_probe \
  --package 'system-images;android-35;default;arm64-v8a' --device pixel_6 </dev/null

"$ANDROID_HOME/platform-tools/adb" -P "$ANDROID_ADB_SERVER_PORT" server nodaemon &
probe_adb_pid=$!
"$ANDROID_HOME/emulator/emulator" -avd avibe_proxy_probe -port "${ANDROID_SERIAL#emulator-}" \
  -no-snapshot -no-window -no-audio -gpu swiftshader_indirect &
probe_emulator_pid=$!
trap 'kill "$probe_emulator_pid" "$probe_adb_pid" 2>/dev/null || true' EXIT
```

Wait until the emulator has booted, then run `android/tests/direct-proxy/run.sh`
in the same shell. Expect `PASS clear` and `PASS system proxy`. The runner
removes its app and reverse mappings, resets the emulator's test proxy, and
deletes the temporary certificate and key files. Close the shell to stop the
emulator and its ADB server, then remove the disposable Android user home.
