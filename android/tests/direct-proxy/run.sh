#!/usr/bin/env bash
set -euo pipefail

: "${ANDROID_HOME:?Set ANDROID_HOME to the Android SDK}"
: "${ANDROID_USER_HOME:?Use a disposable emulator with an isolated Android user home}"
: "${ANDROID_ADB_SERVER_PORT:?Set the dedicated adb server port for this emulator}"
: "${ANDROID_SERIAL:?Set the disposable emulator serial}"
[[ "$ANDROID_SERIAL" =~ ^emulator-[0-9]+$ && "$ANDROID_ADB_SERVER_PORT" =~ ^[0-9]+$ && "$ANDROID_ADB_SERVER_PORT" != 5037 ]]
export ADB_SERVER_SOCKET="tcp:127.0.0.1:$ANDROID_ADB_SERVER_PORT"
adb=("$ANDROID_HOME/platform-tools/adb" -P "$ANDROID_ADB_SERVER_PORT" -s "$ANDROID_SERIAL")
[[ "$("${adb[@]}" shell getprop ro.kernel.qemu)" == 1 ]]
[[ "$("${adb[@]}" shell getprop sys.boot_completed)" == 1 ]]

here="$(cd "$(dirname "$0")" && pwd)"
android="$(cd "$here/../.." && pwd)"
scratch="$(mktemp -d)"
package=bot.avibe.android.proxyprobe
server_pid=''
installed=0
reverse_tls=0
reverse_proxy=0
proxy_changed=0
cleanup() {
    set +e
    if [[ "$proxy_changed" == 1 ]]; then
        "${adb[@]}" shell settings put global http_proxy :0
        if [[ "$old_proxy" == null ]]; then "${adb[@]}" shell settings delete global http_proxy; fi
    fi
    if [[ "$installed" == 1 ]]; then "${adb[@]}" uninstall "$package"; fi
    if [[ "$reverse_tls" == 1 ]]; then "${adb[@]}" reverse --remove tcp:48793; fi
    if [[ "$reverse_proxy" == 1 ]]; then "${adb[@]}" reverse --remove tcp:48794; fi
    if [[ -n "$server_pid" ]]; then
        kill "$server_pid" 2>/dev/null || true
        wait "$server_pid" 2>/dev/null || true
    fi
    rm -rf "$scratch"
}
trap cleanup EXIT

# Refuse to change an already configured proxy or replace another probe's mappings.
old_proxy="$("${adb[@]}" shell settings get global http_proxy)"
[[ "$old_proxy" == null || "$old_proxy" == :0 ]]
mappings="$("${adb[@]}" reverse --list)"
if [[ "$mappings" == *tcp:48793* || "$mappings" == *tcp:48794* ]]; then exit 1; fi
[[ -z "$("${adb[@]}" shell pm path "$package")" ]]

export AVIBE_PROXY_PROBE_RES="$scratch/res"
mkdir -p "$AVIBE_PROXY_PROBE_RES/raw"
ca="$AVIBE_PROXY_PROBE_RES/raw/lane_probe_ca.pem"
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj '/CN=Avibe Disposable Proxy Probe CA' \
    -keyout "$scratch/ca.key" -out "$ca" 2> "$scratch/openssl.log"
openssl req -new -newkey rsa:2048 -nodes -subj '/CN=instance.example' \
    -keyout "$scratch/host.key" -out "$scratch/host.csr" 2>> "$scratch/openssl.log"
cat > "$scratch/host.ext" <<'CERT'
subjectAltName=DNS:instance.example,DNS:localhost
extendedKeyUsage=serverAuth
CERT
openssl x509 -req -in "$scratch/host.csr" -CA "$ca" -CAkey "$scratch/ca.key" \
    -CAserial "$scratch/ca.srl" -CAcreateserial -days 2 -extfile "$scratch/host.ext" \
    -out "$scratch/host.pem" 2>> "$scratch/openssl.log"

"$android/gradlew" --project-dir "$android" --no-daemon --init-script "$here/build.init.gradle" :app:assembleProxyProbe "$@"
node "$here/upstreams.mjs" "$scratch/host.key" "$scratch/host.pem" > "$scratch/upstreams.log" 2>&1 &
server_pid=$!
for ((attempt = 0; attempt < 10; attempt++)); do
    if grep -qx READY "$scratch/upstreams.log"; then break; fi
    kill -0 "$server_pid"
    sleep 1
done
grep -qx READY "$scratch/upstreams.log"

"${adb[@]}" reverse --no-rebind tcp:48793 tcp:48793
reverse_tls=1
"${adb[@]}" reverse --no-rebind tcp:48794 tcp:48794
reverse_proxy=1
"${adb[@]}" install "$android/app/build/outputs/apk/proxyProbe/app-proxyProbe.apk"
installed=1

run_probe() {
    local expected="$1" pid logs
    shift
    "${adb[@]}" shell am start -W -n "$package/bot.avibe.android.LaneProxyProbe" "$@"
    pid="$("${adb[@]}" shell pidof -s "$package")"
    for ((attempt = 0; attempt < 25; attempt++)); do
        logs="$("${adb[@]}" logcat --pid="$pid" -d -s LaneProxyProbe:I)"
        if [[ "$logs" == *"$expected"* ]]; then break; fi
        if [[ "$logs" == *ERROR* ]]; then break; fi
        sleep 1
    done
    printf '%s\n' "$logs"
    [[ "$logs" == *"$expected"* && "$logs" != *ERROR* ]]
}
run_probe 'PASS clear'
grep -Fx 'GET instance.example /boot instance.example' "$scratch/upstreams.log"
grep -Fx 'Upgrade instance.example /ws instance.example' "$scratch/upstreams.log"
"${adb[@]}" shell am force-stop "$package"
"${adb[@]}" shell settings put global http_proxy 127.0.0.1:48794
proxy_changed=1
run_probe 'PASS system proxy' --ez explicit_proxy true
grep -F 'System proxy: CONNECT instance.example:443' "$scratch/upstreams.log"
