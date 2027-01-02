#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "usage: $0 <repo-root> <output-directory>" >&2
  exit 2
fi

REPO_ROOT=$(cd "$1" && pwd)
OUTPUT_DIR=$(cd "$2" && pwd)
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1091
source "$SCRIPT_DIR/versions.env"

UPSTREAM_VERSION="${IROH_FFI_TAG#v}"
AAR_VERSION="${UPSTREAM_VERSION}-${IROH_ANDROID_REVISION}"
AAR_NAME="iroh-android-${AAR_VERSION}.aar"
AAR_PATH="$OUTPUT_DIR/$AAR_NAME"
[[ -f "$AAR_PATH" ]] || { echo "qualified AAR does not exist: $AAR_PATH" >&2; exit 1; }
[[ -d "$REPO_ROOT/ui/node_modules" ]] || { echo "run npm ci --prefix ui before test-android-runtime.sh" >&2; exit 1; }

AAR_SHA256=$(sha256sum "$AAR_PATH" | awk '{print $1}')

# Per-invocation isolated workspace and Android home set before any Gradle or AVD work.
WORK_ROOT=$(mktemp -d "${RUNNER_TEMP:-/tmp}/iroh-android-runtime-XXXXXX")
export ANDROID_USER_HOME="$WORK_ROOT/android-home"
export ANDROID_AVD_HOME="$ANDROID_USER_HOME/avd"
mkdir -p "$ANDROID_AVD_HOME"

EMULATOR_PID=""
ADB_SERVER_PID=""
EMULATOR_OWNED=0
ADB_BIN="$ANDROID_HOME/platform-tools/adb"
adb_cmd=()

cleanup() {
  set +e
  if [[ "$EMULATOR_OWNED" -eq 1 && -n "$EMULATOR_PID" && -n "$ADB_SERVER_PID" ]]; then
    if kill -0 "$EMULATOR_PID" 2>/dev/null && kill -0 "$ADB_SERVER_PID" 2>/dev/null; then
      "${adb_cmd[@]}" emu kill >/dev/null 2>&1 || true
    fi
  fi
  if [[ -n "$EMULATOR_PID" ]]; then
    kill "$EMULATOR_PID" >/dev/null 2>&1 || true
    wait "$EMULATOR_PID" >/dev/null 2>&1 || true
  fi
  if [[ -n "$ADB_SERVER_PID" ]]; then
    kill "$ADB_SERVER_PID" >/dev/null 2>&1 || true
    wait "$ADB_SERVER_PID" >/dev/null 2>&1 || true
  fi
  rm -rf "$WORK_ROOT"
}
trap cleanup EXIT

stage_workspace() {
  local dest=$1
  mkdir -p "$dest/ios" "$dest/packaging" "$dest/ui"
  python3 - "$REPO_ROOT" "$dest" <<'PY'
from pathlib import Path
import shutil
import sys

repo = Path(sys.argv[1])
dest = Path(sys.argv[2])

shutil.copytree(
    repo / "android",
    dest / "android",
    ignore=shutil.ignore_patterns(".gradle", "build", "local.properties"),
)
shutil.copytree(repo / "ios" / "scripts", dest / "ios" / "scripts")
shutil.copytree(repo / "packaging" / "iroh-apple", dest / "packaging" / "iroh-apple")
shutil.copytree(repo / "scripts", dest / "scripts")
shutil.copytree(repo / "vibe", dest / "vibe")
shutil.copytree(repo / "assets", dest / "assets")
if (repo / "Dockerfile").is_file():
    shutil.copy2(repo / "Dockerfile", dest / "Dockerfile")
shutil.copytree(
    repo / "ui",
    dest / "ui",
    dirs_exist_ok=True,
    ignore=shutil.ignore_patterns("node_modules", "dist", "*.tsbuildinfo"),
)
(dest / "ui" / "node_modules").symlink_to(repo / "ui" / "node_modules")
PY

  # Add post-bind and post-stream hold windows ONLY in this temporary copy so
  # android/ in the repository stays untouched while tcpdump captures both
  # initial bind and a complete direct CONNECT + bidirectional stream cycle.
  python3 - "$dest/android/app/src/irohProbe/java/bot/avibe/android/IrohProbe.kt" <<'PY'
from pathlib import Path
import sys

probe = Path(sys.argv[1])
text = probe.read_text(encoding="utf-8")

bind_anchor = """            endpoint.use {
                check(it.id().use { id -> id.toString() } == expected)
                runBlocking { withTimeout(2_000) { it.shutdown() } }
            }"""
bind_replacement = """            endpoint.use {
                check(it.id().use { id -> id.toString() } == expected)
                runBlocking { kotlinx.coroutines.delay(10_000) }
                runBlocking { withTimeout(2_000) { it.shutdown() } }
            }"""
if text.count(bind_anchor) != 1:
    raise SystemExit(f"expected 1 bind anchor in IrohProbe.kt, found {text.count(bind_anchor)}")
text = text.replace(bind_anchor, bind_replacement, 1)

roundtrip_anchor = """                accepted.await()
            } finally {
                launch.close()
            }
            withTimeout(2_000) { it.shutdown() }"""
roundtrip_replacement = """                accepted.await()
                kotlinx.coroutines.delay(5_000)
            } finally {
                launch.close()
            }
            withTimeout(2_000) { it.shutdown() }"""
if text.count(roundtrip_anchor) != 1:
    raise SystemExit(f"expected 1 directRoundTrip anchor in IrohProbe.kt, found {text.count(roundtrip_anchor)}")
text = text.replace(roundtrip_anchor, roundtrip_replacement, 1)

probe.write_text(text, encoding="utf-8")
PY
}

echo '==> stage isolated control and qualified Android workspaces'
CONTROL_WS="$WORK_ROOT/control"
QUALIFIED_WS="$WORK_ROOT/qualified"
stage_workspace "$CONTROL_WS"
stage_workspace "$QUALIFIED_WS"

LOCAL_IVY="$WORK_ROOT/local-ivy"
IVY_RELEASE_DIR="$LOCAL_IVY/iroh-android-v${AAR_VERSION}"
mkdir -p "$IVY_RELEASE_DIR"
cp "$AAR_PATH" "$IVY_RELEASE_DIR/$AAR_NAME"

# Wire the temporary qualified copy to consume our rebuilt AAR by exact SHA-256
# via a scoped Ivy repository while keeping published Kotlin classes from Maven Central.
python3 - "$QUALIFIED_WS/android" "$LOCAL_IVY" "$AAR_VERSION" "$AAR_NAME" "$AAR_SHA256" <<'PY'
from pathlib import Path
import re
import sys

android_dir = Path(sys.argv[1])
local_ivy = Path(sys.argv[2]).resolve()
aar_version = sys.argv[3]
aar_name = sys.argv[4]
aar_sha256 = sys.argv[5]

settings = android_dir / "settings.gradle.kts"
settings_text = settings.read_text(encoding="utf-8")
repo_anchor = """    repositories {
        google()
        mavenCentral()
    }"""
repo_replacement = f"""    repositories {{
        google()
        mavenCentral()
        ivy {{
            url = uri("{local_ivy.as_uri()}")
            patternLayout {{
                artifact("iroh-android-v[revision]/[artifact]-[revision].[ext]")
            }}
            metadataSources {{
                artifact()
            }}
            content {{
                includeGroup("bot.avibe.iroh")
            }}
        }}
    }}"""
if settings_text.count(repo_anchor) != 1:
    raise SystemExit("unexpected dependencyResolutionManagement block in settings.gradle.kts")
settings.write_text(settings_text.replace(repo_anchor, repo_replacement, 1), encoding="utf-8")

build_gradle = android_dir / "app" / "build.gradle.kts"
build_text = build_gradle.read_text(encoding="utf-8")
dep_anchor = '    implementation("computer.iroh:iroh-android:1.2.0")'
dep_replacement = f"""    implementation("bot.avibe.iroh:iroh-android:{aar_version}@aar")
    implementation("computer.iroh:iroh:1.2.0") {{
        exclude(group = "net.java.dev.jna", module = "jna")
    }}
    implementation("net.java.dev.jna:jna:5.15.0@aar")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0")"""
if build_text.count(dep_anchor) != 1:
    raise SystemExit("unexpected iroh-android dependency line in app/build.gradle.kts")
build_gradle.write_text(build_text.replace(dep_anchor, dep_replacement, 1), encoding="utf-8")

meta = android_dir / "gradle" / "verification-metadata.xml"
meta_text = meta.read_text(encoding="utf-8")
upstream_pattern = re.compile(
    r'\s*<component group="computer\.iroh" name="iroh-android" version="1\.2\.0">.*?</component>',
    re.DOTALL,
)
meta_text, removed = upstream_pattern.subn("", meta_text)
if removed != 1:
    raise SystemExit(f"expected 1 computer.iroh:iroh-android entry in verification-metadata.xml, found {removed}")

avibe_component = f"""      <component group="bot.avibe.iroh" name="iroh-android" version="{aar_version}">
         <artifact name="{aar_name}">
            <sha256 value="{aar_sha256}" origin="Avibe iroh-android-v{aar_version}"/>
         </artifact>
      </component>
"""
if "<components>\n" not in meta_text:
    raise SystemExit("unexpected <components> element in verification-metadata.xml")
meta_text = meta_text.replace("<components>\n", "<components>\n" + avibe_component, 1)
meta.write_text(meta_text, encoding="utf-8")
PY

GRADLE_HOME_CONTROL="$WORK_ROOT/gradle-home-control"
GRADLE_HOME_QUALIFIED="$WORK_ROOT/gradle-home-qualified"
mkdir -p "$GRADLE_HOME_CONTROL" "$GRADLE_HOME_QUALIFIED"

echo '==> build control irohProbe APK (published computer.iroh:iroh-android:1.2.0)'
GRADLE_USER_HOME="$GRADLE_HOME_CONTROL" \
  "$CONTROL_WS/android/gradlew" \
  --project-dir "$CONTROL_WS/android" \
  --project-cache-dir "$WORK_ROOT/cache-control" \
  --no-daemon \
  --dependency-verification strict \
  :app:assembleIrohProbe

CONTROL_APK="$CONTROL_WS/android/app/build/outputs/apk/irohProbe/app-irohProbe.apk"
[[ -f "$CONTROL_APK" ]] || { echo "missing control APK: $CONTROL_APK" >&2; exit 1; }

echo '==> verify strict Gradle resolution and build qualified irohProbe APK (our rebuilt AAR)'
{
  echo "=== positive strict verification: irohProbeRuntimeClasspath + releaseRuntimeClasspath ==="
  GRADLE_USER_HOME="$GRADLE_HOME_QUALIFIED" \
    "$QUALIFIED_WS/android/gradlew" \
    --project-dir "$QUALIFIED_WS/android" \
    --project-cache-dir "$WORK_ROOT/cache-qualified" \
    --no-daemon \
    --dependency-verification strict \
    -I "$QUALIFIED_WS/android/tests/resolve_dependency_verification.init.gradle" \
    -PverificationConfiguration=irohProbeRuntimeClasspath \
    resolveDependencyVerificationArtifacts

  GRADLE_USER_HOME="$GRADLE_HOME_QUALIFIED" \
    "$QUALIFIED_WS/android/gradlew" \
    --project-dir "$QUALIFIED_WS/android" \
    --project-cache-dir "$WORK_ROOT/cache-qualified" \
    --no-daemon \
    --dependency-verification strict \
    -I "$QUALIFIED_WS/android/tests/resolve_dependency_verification.init.gradle" \
    -PverificationConfiguration=releaseRuntimeClasspath \
    resolveDependencyVerificationArtifacts

  GRADLE_USER_HOME="$GRADLE_HOME_QUALIFIED" \
    "$QUALIFIED_WS/android/gradlew" \
    --project-dir "$QUALIFIED_WS/android" \
    --project-cache-dir "$WORK_ROOT/cache-qualified" \
    --no-daemon \
    --dependency-verification strict \
    :app:assembleIrohProbe
} | tee "$OUTPUT_DIR/gradle-verification.log"

QUALIFIED_APK="$QUALIFIED_WS/android/app/build/outputs/apk/irohProbe/app-irohProbe.apk"
[[ -f "$QUALIFIED_APK" ]] || { echo "missing qualified APK: $QUALIFIED_APK" >&2; exit 1; }

echo '==> verify offline wrong-checksum refusal under strict dependency verification'
NEGATIVE_WS="$WORK_ROOT/qualified-negative"
cp -a "$QUALIFIED_WS/android" "$NEGATIVE_WS"
python3 - "$NEGATIVE_WS/gradle/verification-metadata.xml" "$AAR_NAME" <<'PY'
from pathlib import Path
import re
import sys

meta = Path(sys.argv[1])
aar_name = sys.argv[2]
text = meta.read_text(encoding="utf-8")
pattern = re.compile(
    rf'(<artifact name="{re.escape(aar_name)}">\s*<sha256 value=")([0-9a-f]{{64}})(")',
    re.DOTALL,
)
match = pattern.search(text)
if match is None:
    raise SystemExit(f"{aar_name} checksum not found in verification-metadata.xml")
corrupted = text[:match.start(2)] + ("0" * 64) + text[match.end(2):]
meta.write_text(corrupted, encoding="utf-8")
PY

set +e
NEGATIVE_OUT=$(
  GRADLE_USER_HOME="$GRADLE_HOME_QUALIFIED" \
    "$NEGATIVE_WS/gradlew" \
    --project-dir "$NEGATIVE_WS" \
    --project-cache-dir "$WORK_ROOT/cache-negative" \
    --no-daemon \
    --offline \
    --dependency-verification strict \
    -I "$NEGATIVE_WS/tests/resolve_dependency_verification.init.gradle" \
    -PverificationConfiguration=irohProbeRuntimeClasspath \
    resolveDependencyVerificationArtifacts 2>&1
)
NEGATIVE_RC=$?
set -e

{
  echo "=== negative offline wrong-checksum verification (rc=$NEGATIVE_RC) ==="
  printf '%s\n' "$NEGATIVE_OUT"
} | tee -a "$OUTPUT_DIR/gradle-verification.log"

if [[ "$NEGATIVE_RC" -eq 0 ]]; then
  echo "ERROR: strict offline verification accepted a corrupted $AAR_NAME checksum" >&2
  exit 1
fi
grep -Fq "Dependency verification failed" <<<"$NEGATIVE_OUT" || {
  echo "ERROR: negative verification output missing 'Dependency verification failed'" >&2
  exit 1
}
grep -Fq "$AAR_NAME" <<<"$NEGATIVE_OUT" || {
  echo "ERROR: negative verification output did not name $AAR_NAME" >&2
  exit 1
}

echo '==> verify native library matrices and ELF properties inside both APKs'
python3 "$SCRIPT_DIR/check_elf.py" \
  --apk "$CONTROL_APK" \
  --expected-api 21 \
  > "$WORK_ROOT/control-apk-elf.json"

python3 "$SCRIPT_DIR/check_elf.py" \
  --apk "$QUALIFIED_APK" \
  --expected-api "$ANDROID_MIN_SDK" \
  --expected-aar "$AAR_PATH" \
  --classes-jar-sha256 "$UPSTREAM_CLASSES_JAR_SHA256" \
  --reject-apk "$CONTROL_APK" \
  > "$WORK_ROOT/qualified-apk-elf.json"

echo '==> boot isolated owned Android emulator and capture full direct connection with tcpdump'
export PATH="$ANDROID_HOME/platform-tools:$ANDROID_HOME/emulator:$PATH"

read -r EMU_PORT ADB_PORT AVD_NAME < <(python3 - <<'PY'
import secrets
import socket

def can_bind(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()

emu_port = None
for candidate in range(5560, 5680, 2):
    if can_bind(candidate) and can_bind(candidate + 1):
        emu_port = candidate
        break
if emu_port is None:
    raise SystemExit("could not allocate an unused emulator port pair")

adb_port = None
for candidate in range(5040, 5140):
    if candidate != 5037 and can_bind(candidate):
        adb_port = candidate
        break
if adb_port is None:
    raise SystemExit("could not allocate an unused ADB server port")

token = secrets.token_hex(6)
print(emu_port, adb_port, f"iroh_gate_{token}")
PY
)

export ANDROID_ADB_SERVER_PORT="$ADB_PORT"
export ADB_SERVER_SOCKET="tcp:127.0.0.1:$ADB_PORT"
export ADB_MDNS_AUTO_CONNECT=0
export ANDROID_SERIAL="emulator-${EMU_PORT}"
adb_cmd=("$ADB_BIN" -P "$ADB_PORT" -s "$ANDROID_SERIAL")

# Launch a dedicated foreground ADB server owned by this script. If another
# process took ADB_PORT in the meantime, this child exits immediately.
"$ADB_BIN" -P "$ADB_PORT" nodaemon server >"$WORK_ROOT/adb-server.log" 2>&1 &
ADB_SERVER_PID=$!

adb_ready=0
for _ in $(seq 1 20); do
  kill -0 "$ADB_SERVER_PID" 2>/dev/null || {
    echo "dedicated ADB server failed to start on port $ADB_PORT" >&2
    cat "$WORK_ROOT/adb-server.log" >&2 || true
    exit 1
  }
  if python3 - "$ADB_PORT" <<'PY'
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.settimeout(0.5)
try:
    s.connect(("127.0.0.1", int(sys.argv[1])))
    sys.exit(0)
except OSError:
    sys.exit(1)
finally:
    s.close()
PY
  then
    adb_ready=1
    break
  fi
  sleep 0.5
done
[[ "$adb_ready" -eq 1 ]] || { echo "dedicated ADB server did not become ready on port $ADB_PORT" >&2; exit 1; }

echo no | "$ANDROID_HOME/cmdline-tools/latest/bin/avdmanager" create avd \
  --force --name "$AVD_NAME" --package "$ANDROID_EMULATOR_IMAGE" --device pixel_6

emulator -avd "$AVD_NAME" -port "$EMU_PORT" -memory 4096 -no-window -no-audio -no-boot-anim -no-snapshot \
  -gpu swiftshader_indirect > "$WORK_ROOT/emulator.log" 2>&1 &
EMULATOR_PID=$!

assert_owned_emulator() {
  kill -0 "$ADB_SERVER_PID" 2>/dev/null || { echo "owned ADB server exited unexpectedly" >&2; exit 1; }
  kill -0 "$EMULATOR_PID" 2>/dev/null || {
    echo "owned emulator process exited unexpectedly" >&2
    tail -n 80 "$WORK_ROOT/emulator.log" >&2 || true
    exit 1
  }
  local reported_avd qemu_prop
  reported_avd=$( ("${adb_cmd[@]}" emu avd name 2>/dev/null || true) | tr -d '\r' | sed -n '1p')
  [[ "$reported_avd" = "$AVD_NAME" ]] || {
    echo "serial $ANDROID_SERIAL reports AVD '$reported_avd', expected owned '$AVD_NAME'" >&2
    exit 1
  }
  qemu_prop=$( ("${adb_cmd[@]}" shell getprop ro.kernel.qemu 2>/dev/null || true) | tr -d '\r')
  [[ "$qemu_prop" = "1" ]] || {
    echo "serial $ANDROID_SERIAL is not a QEMU emulator" >&2
    exit 1
  }
}

booted=0
for _ in $(seq 1 150); do
  kill -0 "$ADB_SERVER_PID" 2>/dev/null || { echo "owned ADB server died during boot" >&2; exit 1; }
  kill -0 "$EMULATOR_PID" 2>/dev/null || {
    echo "owned emulator exited during boot" >&2
    tail -n 80 "$WORK_ROOT/emulator.log" >&2 || true
    exit 1
  }
  reported_avd=$( ("${adb_cmd[@]}" emu avd name 2>/dev/null || true) | tr -d '\r' | sed -n '1p')
  if [[ "$reported_avd" = "$AVD_NAME" ]]; then
    boot_prop=$( ("${adb_cmd[@]}" shell getprop sys.boot_completed 2>/dev/null || true) | tr -d '\r')
    if [[ "$boot_prop" = "1" ]]; then
      booted=1
      break
    fi
  fi
  sleep 2
done
[[ "$booted" -eq 1 ]] || { echo "emulator failed to boot" >&2; tail -n 80 "$WORK_ROOT/emulator.log" >&2; exit 1; }

assert_owned_emulator
EMULATOR_OWNED=1
sleep 15

assert_owned_emulator
"${adb_cmd[@]}" root
sleep 4
timeout 60 "${adb_cmd[@]}" wait-for-device
assert_owned_emulator
"${adb_cmd[@]}" shell which tcpdump
"${adb_cmd[@]}" shell ip route

EXPECTED_RESULT='iroh=context, endpoint bind, CONNECT, stream/connection close and read-after-close OK'

run_capture() {
  local label=$1
  local apk=$2
  local pcap="$WORK_ROOT/${label}.pcap"
  local inst_log="$WORK_ROOT/${label}-instrument.log"
  local cap_log="$OUTPUT_DIR/${label}-capture.log"
  local remote_pcap="/data/local/tmp/${label}.pcap"
  local remote_err="/data/local/tmp/${label}.tcpdump.err"

  assert_owned_emulator
  "${adb_cmd[@]}" uninstall bot.avibe.android.irohprobe >/dev/null 2>&1 || true
  local installed=0
  for _ in $(seq 1 12); do
    assert_owned_emulator
    if "${adb_cmd[@]}" install -r "$apk"; then
      installed=1
      break
    fi
    sleep 10
  done
  [[ "$installed" -eq 1 ]] || { echo "failed to install $label APK" >&2; exit 1; }

  # Launch tcpdump and capture its exact remote PID. Verify it stays alive and
  # writes the pcap global header (>= 24 bytes) before issuing start marker.
  local remote_pid
  remote_pid=$("${adb_cmd[@]}" shell "rm -f '$remote_pcap' '$remote_err'; tcpdump -U -i any -n -w '$remote_pcap' </dev/null >/dev/null 2>'$remote_err' & echo \$!" | tr -d '\r\n')
  [[ "$remote_pid" =~ ^[0-9]+$ ]] || { echo "failed to capture remote tcpdump PID for $label: '$remote_pid'" >&2; exit 1; }

  local tcpdump_ready=0
  for _ in $(seq 1 20); do
    "${adb_cmd[@]}" shell "kill -0 $remote_pid" >/dev/null 2>&1 || {
      echo "ERROR: remote tcpdump (pid $remote_pid) exited before capture became ready" >&2
      "${adb_cmd[@]}" shell "cat '$remote_err' 2>/dev/null || true" >&2
      exit 1
    }
    local pcap_bytes
    pcap_bytes=$("${adb_cmd[@]}" shell "stat -c %s '$remote_pcap' 2>/dev/null || echo 0" | tr -d '\r\n')
    if [[ "$pcap_bytes" =~ ^[0-9]+$ && "$pcap_bytes" -ge 24 ]]; then
      tcpdump_ready=1
      break
    fi
    sleep 0.5
  done
  [[ "$tcpdump_ready" -eq 1 ]] || {
    echo "ERROR: remote tcpdump did not initialize $remote_pcap" >&2
    "${adb_cmd[@]}" shell "cat '$remote_err' 2>/dev/null || true" >&2
    exit 1
  }

  # Bracketing start marker: 73-byte ICMP echo payload on loopback (IP total length 101).
  "${adb_cmd[@]}" shell "ping -c 1 -s 73 127.0.0.1 >/dev/null"
  sleep 1

  "${adb_cmd[@]}" shell am instrument -w bot.avibe.android.irohprobe/bot.avibe.android.IrohProbe \
    | tr -d '\r' | tee "$inst_log"

  sleep 2
  # Prove our exact tcpdump process survived across the entire probe.
  "${adb_cmd[@]}" shell "kill -0 $remote_pid" >/dev/null 2>&1 || {
    echo "ERROR: remote tcpdump (pid $remote_pid) died before instrumentation completed" >&2
    "${adb_cmd[@]}" shell "cat '$remote_err' 2>/dev/null || true" >&2
    exit 1
  }

  # Bracketing end marker: 97-byte ICMP echo payload on loopback (IP total length 125).
  "${adb_cmd[@]}" shell "ping -c 1 -s 97 127.0.0.1 >/dev/null"
  sleep 1

  "${adb_cmd[@]}" shell "kill -0 $remote_pid" >/dev/null 2>&1 || {
    echo "ERROR: remote tcpdump (pid $remote_pid) died before stop signal" >&2
    exit 1
  }
  "${adb_cmd[@]}" shell "kill -INT $remote_pid"

  local tcpdump_stopped=0
  for _ in $(seq 1 15); do
    local stop_state
    stop_state=$("${adb_cmd[@]}" shell "if kill -0 $remote_pid 2>/dev/null; then echo alive; else echo stopped; fi" | tr -d '\r\n')
    if [[ "$stop_state" = "stopped" ]]; then
      tcpdump_stopped=1
      break
    fi
    [[ "$stop_state" = "alive" ]] || {
      echo "ERROR: unexpected remote tcpdump stop-check output for pid $remote_pid: '$stop_state'" >&2
      exit 1
    }
    sleep 1
  done
  [[ "$tcpdump_stopped" -eq 1 ]] || {
    echo "ERROR: remote tcpdump (pid $remote_pid) did not exit after SIGINT" >&2
    exit 1
  }

  "${adb_cmd[@]}" pull "$remote_pcap" "$pcap"

  grep -Fq "INSTRUMENTATION_RESULT: $EXPECTED_RESULT" "$inst_log" || {
    echo "ERROR: $label IrohProbe did not report expected success result" >&2
    exit 1
  }
  grep -Fq "INSTRUMENTATION_CODE: -1" "$inst_log" || {
    echo "ERROR: $label IrohProbe did not exit with RESULT_OK (-1)" >&2
    exit 1
  }

  # Parse pcap without swallowing tcpdump errors or triggering SIGPIPE; any
  # truncated/corrupt pcap fails closed.
  python3 - "$label" "$pcap" "$inst_log" "$cap_log" "$WORK_ROOT/${label}-counts.txt" <<'PY'
from collections import Counter
from pathlib import Path
import re
import subprocess
import sys

label, pcap, inst_log, cap_log, counts_path = sys.argv[1:6]

def run_tcpdump(expr: str) -> list[str]:
    proc = subprocess.run(
        ["tcpdump", "-n", "-r", pcap, expr],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(f"tcpdump failed reading {pcap} ({expr}): {proc.stderr.strip()}")
    return [line for line in proc.stdout.splitlines() if line.strip()]

icmp_lines = run_tcpdump("icmp and host 127.0.0.1")
start_markers = sum(
    1 for line in icmp_lines
    if "ICMP echo request" in line and re.search(r"\blength 81\b", line)
)
end_markers = sum(
    1 for line in icmp_lines
    if "ICMP echo request" in line and re.search(r"\blength 105\b", line)
)
if start_markers < 1 or end_markers < 1:
    raise SystemExit(
        f"ERROR: {label} capture missing bracketing markers (start={start_markers} end={end_markers}); "
        f"sample icmp={icmp_lines[:5]}"
    )

udp_lines = run_tcpdump("udp")
pm_lines = run_tcpdump("port 1900 or port 5351")
total_udp = len(udp_lines)
pm_packets = len(pm_lines)

dest_counts = Counter()
for line in udp_lines:
    parts = line.split()
    for idx, tok in enumerate(parts):
        if tok == ">" and idx + 1 < len(parts):
            dest_counts[parts[idx + 1]] += 1
            break

out_lines = [
    f"=== {label}: instrumentation ===",
    Path(inst_log).read_text(encoding="utf-8").rstrip("\n"),
    f"=== {label}: packet summary ===",
    "tcpdump_survived=true",
    f"capture_start_markers={start_markers}",
    f"capture_end_markers={end_markers}",
    f"total_udp_packets={total_udp}",
    f"portmapper_packets={pm_packets}",
    f"=== {label}: packets on port 1900 or 5351 ===",
    *pm_lines[:40],
    f"=== {label}: top UDP destinations ===",
    *(f"{count:7d} {dest}" for dest, count in dest_counts.most_common(20)),
]
text = "\n".join(out_lines) + "\n"
Path(cap_log).write_text(text, encoding="utf-8")
sys.stdout.write(text)
Path(counts_path).write_text(f"{total_udp} {pm_packets} {start_markers} {end_markers}\n", encoding="utf-8")
PY
}

run_capture control "$CONTROL_APK"
run_capture qualified "$QUALIFIED_APK"

read -r CONTROL_UDP CONTROL_PM CONTROL_START CONTROL_END < "$WORK_ROOT/control-counts.txt"
read -r QUALIFIED_UDP QUALIFIED_PM QUALIFIED_START QUALIFIED_END < "$WORK_ROOT/qualified-counts.txt"

if [[ "$CONTROL_UDP" -le 0 ]]; then
  echo "ERROR: control capture recorded 0 UDP packets" >&2
  exit 1
fi
if [[ "$CONTROL_PM" -lt 1 ]]; then
  echo "ERROR: positive control failed — published 1.2.0 sent 0 packets to port 1900 or 5351" >&2
  exit 1
fi
if [[ "$QUALIFIED_UDP" -le 0 ]]; then
  echo "ERROR: qualified capture recorded 0 UDP packets (vacuous capture)" >&2
  exit 1
fi
if [[ "$QUALIFIED_PM" -ne 0 ]]; then
  echo "ERROR: qualified library sent $QUALIFIED_PM packet(s) to port 1900 or 5351" >&2
  exit 1
fi

{
  echo "Android runtime qualification PASSED"
  echo "emulator_image=$ANDROID_EMULATOR_IMAGE"
  echo "control: total_udp_packets=$CONTROL_UDP portmapper_packets=$CONTROL_PM capture_start_markers=$CONTROL_START capture_end_markers=$CONTROL_END tcpdump_survived=true"
  echo "qualified: total_udp_packets=$QUALIFIED_UDP portmapper_packets=$QUALIFIED_PM capture_start_markers=$QUALIFIED_START capture_end_markers=$QUALIFIED_END tcpdump_survived=true"
  echo "gradle_strict_verification=passed"
  echo "gradle_negative_refusal=passed"
  echo "apk_elf_verified=true"
} | tee "$OUTPUT_DIR/android-runtime-test.log"

python3 - "$OUTPUT_DIR" "$ANDROID_EMULATOR_IMAGE" "$ANDROID_EMULATOR_API" "$ANDROID_MIN_SDK" \
  "$CONTROL_UDP" "$CONTROL_PM" "$CONTROL_START" "$CONTROL_END" \
  "$QUALIFIED_UDP" "$QUALIFIED_PM" "$QUALIFIED_START" "$QUALIFIED_END" \
  "$AAR_NAME" "$AAR_SHA256" "$WORK_ROOT/qualified-apk-elf.json" <<'PY'
import json
from pathlib import Path
import sys

out = Path(sys.argv[1])
apk_elf = json.loads(Path(sys.argv[15]).read_text(encoding="utf-8"))
report = {
    "schema_version": 1,
    "emulator_image": sys.argv[2],
    "emulator_api": int(sys.argv[3]),
    "android_min_sdk": int(sys.argv[4]),
    "aar_name": sys.argv[13],
    "aar_sha256": sys.argv[14],
    "gradle_strict_verification": True,
    "gradle_negative_refusal": True,
    "apk_elf_verified": True,
    "apk_libraries": apk_elf["libraries"],
    "control": {
        "coordinate": "computer.iroh:iroh-android:1.2.0",
        "instrumentation_passed": True,
        "tcpdump_survived": True,
        "capture_start_markers": int(sys.argv[7]),
        "capture_end_markers": int(sys.argv[8]),
        "total_udp_packets": int(sys.argv[5]),
        "portmapper_packets": int(sys.argv[6]),
    },
    "qualified": {
        "coordinate": f"bot.avibe.iroh:iroh-android:{sys.argv[13].removeprefix('iroh-android-').removesuffix('.aar')}",
        "kotlin_api_coordinate": "computer.iroh:iroh:1.2.0",
        "instrumentation_passed": True,
        "direct_connection_exercised": True,
        "tcpdump_survived": True,
        "capture_start_markers": int(sys.argv[11]),
        "capture_end_markers": int(sys.argv[12]),
        "total_udp_packets": int(sys.argv[9]),
        "portmapper_packets": int(sys.argv[10]),
    },
}
(out / "android-runtime-test.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
PY
