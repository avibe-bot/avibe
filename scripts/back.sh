#!/bin/bash
set -euo pipefail

# Generalized headless macOS arm64 rollback / switch script:
#   back.sh [--check] <FROM> <TO>
#
# Reads release metadata and pinned DMG SHA-256s from a sibling `back.env`
# file (or AVIBE_BACK_ENV). Lives on the internal disk, runs from /, reads
# nothing from the project disk, verifies pinned DMG SHA-256 + Apple codesign
# (TeamIdentifier from TEAM_ID), stages and sets aside prev-PID/Avibe.app in
# CACHE_DIR (never deleted), swaps BEFORE stopping the running app so macOS
# App Management responsibility holds, falls back to launching the staged
# signed app from CACHE_DIR if rename is refused, bounds every blocking step
# with a timeout, self-detaches via double-fork + setsid, and is safe to run
# twice.
#
# Example back.env (placed beside back.sh):
#   TEAM_ID=68B2SQ6YK3
#   V1_LABEL=rc30
#   V1_TAG=gh-v3.2.15rc30
#   V1_DMG=Avibe_3.2.15-rc.30_aarch64-apple-darwin.dmg
#   V1_SHA256=828a630dbb8e1d62e67927714af2bb71158b7469633b132734909ee70e12a3a0
#   V2_LABEL=rc31
#   V2_TAG=gh-v3.2.15rc31
#   V2_DMG=Avibe_3.2.15-rc.31_aarch64-apple-darwin.dmg
#   V2_SHA256=<64-hex-sha256>
# Optional per-entry overrides: V1_PKG_VER, V1_DESKTOP_VER, V2_PKG_VER, V2_DESKTOP_VER.

resolve_abs_path() {
  local p="$1"
  case "$p" in
    /*) printf '%s' "$p" ;;
    *) printf '%s/%s' "$(pwd)" "$p" ;;
  esac
}

resolve_default_avibe_home() {
  if [ -n "${AVIBE_HOME:-}" ]; then
    resolve_abs_path "$AVIBE_HOME"
    return 0
  fi
  if [ -e "${HOME}/.avibe" ] || [ ! -e "${HOME}/.vibe_remote" ]; then
    printf '%s' "${HOME}/.avibe"
  else
    printf '%s' "${HOME}/.vibe_remote"
  fi
}

resolve_port() {
  if [ -n "${AVIBE_PORT:-}" ]; then
    printf '%s' "$AVIBE_PORT"
    return 0
  fi
  local cfg="${AVIBE_HOME_DIR}/config/config.json"
  local configured=""
  if [ -f "$cfg" ]; then
    configured="$(/usr/bin/perl -0777 -ne 'if (/"ui"\s*:\s*\{[^{}]*"setup_port"\s*:\s*([0-9]+)/s) { print $1 }' "$cfg" 2>/dev/null || true)"
  fi
  if [[ "$configured" =~ ^[0-9]+$ ]] && [ "$configured" -ge 1 ] && [ "$configured" -le 65535 ]; then
    printf '%s' "$configured"
  else
    printf '5123'
  fi
}

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPT_PATH="${SCRIPT_DIR}/$(basename "$0")"
BACK_ENV_FILE="$(resolve_abs_path "${AVIBE_BACK_ENV:-${SCRIPT_DIR}/back.env}")"
CACHE_DIR="$(resolve_abs_path "${AVIBE_CACHE_DIR:-${SCRIPT_DIR}}")"
LOG_FILE="${CACHE_DIR}/back.log"
LOCK_DIR="${CACHE_DIR}/back.lock"
APP_DEST="$(resolve_abs_path "${AVIBE_APP_DEST:-/Applications/Avibe.app}")"
DEFAULT_AVIBE_HOME="$(AVIBE_HOME="" resolve_default_avibe_home)"
AVIBE_HOME_DIR="$(resolve_default_avibe_home)"
PORT="$(resolve_port)"
TREES_DIR="${HOME}/Library/Application Support/bot.avibe.desktop/runtime/trees.noindex"
export AVIBE_BACK_ENV="$BACK_ENV_FILE"
export AVIBE_CACHE_DIR="$CACHE_DIR"
export AVIBE_APP_DEST="$APP_DEST"
export AVIBE_HOME="$AVIBE_HOME_DIR"
export AVIBE_PORT="$PORT"

CHECK_ONLY=0
WORKER=0
INVOKER_PPID="${PPID:-0}"
POSITIONAL=()

while [ "$#" -gt 0 ]; do
  case "$1" in
    --check) CHECK_ONLY=1 ;;
    --worker) WORKER=1 ;;
    --invoker-ppid)
      shift
      INVOKER_PPID="${1:-0}"
      ;;
    -h|--help)
      echo "Usage: $0 [--check] <FROM> <TO>" >&2
      exit 0
      ;;
    --)
      shift
      while [ "$#" -gt 0 ]; do
        POSITIONAL+=("$1")
        shift
      done
      break
      ;;
    -*)
      echo "Unknown flag: $1" >&2
      echo "Usage: $0 [--check] <FROM> <TO>" >&2
      exit 2
      ;;
    *)
      POSITIONAL+=("$1")
      ;;
  esac
  shift
done

if [ "${#POSITIONAL[@]}" -ne 2 ]; then
  echo "Usage: $0 [--check] <FROM> <TO>" >&2
  exit 2
fi

FROM_ARG="${POSITIONAL[0]}"
TO_ARG="${POSITIONAL[1]}"

# Strictly parse back.env without source/eval so untrusted characters can never execute.
TEAM_ID=""
V1_LABEL=""
V1_TAG=""
V1_PKG_VER=""
V1_DESKTOP_VER=""
V1_DMG=""
V1_SHA256=""
V2_LABEL=""
V2_TAG=""
V2_PKG_VER=""
V2_DESKTOP_VER=""
V2_DMG=""
V2_SHA256=""

load_back_env() {
  local env_file="$1"
  if [ ! -f "$env_file" ]; then
    echo "back.env not found: ${env_file}" >&2
    exit 2
  fi
  local lineno=0 line key val
  while IFS= read -r line || [ -n "$line" ]; do
    lineno=$((lineno + 1))
    line="${line%$'\r'}"
    case "$line" in
      ''|'#'*) continue ;;
    esac
    if [[ ! "$line" =~ ^([A-Z0-9_]+)=([A-Za-z0-9._-]+)$ ]]; then
      echo "Invalid line ${lineno} in ${env_file}" >&2
      exit 2
    fi
    key="${BASH_REMATCH[1]}"
    val="${BASH_REMATCH[2]}"
    case "$key" in
      TEAM_ID) TEAM_ID="$val" ;;
      V1_LABEL) V1_LABEL="$val" ;;
      V1_TAG) V1_TAG="$val" ;;
      V1_PKG_VER) V1_PKG_VER="$val" ;;
      V1_DESKTOP_VER) V1_DESKTOP_VER="$val" ;;
      V1_DMG) V1_DMG="$val" ;;
      V1_SHA256) V1_SHA256="$val" ;;
      V2_LABEL) V2_LABEL="$val" ;;
      V2_TAG) V2_TAG="$val" ;;
      V2_PKG_VER) V2_PKG_VER="$val" ;;
      V2_DESKTOP_VER) V2_DESKTOP_VER="$val" ;;
      V2_DMG) V2_DMG="$val" ;;
      V2_SHA256) V2_SHA256="$val" ;;
      *)
        echo "Unknown key '${key}' on line ${lineno} of ${env_file}" >&2
        exit 2
        ;;
    esac
  done < "$env_file"
}

derive_pkg_ver() {
  local tag="$1"
  local v="${tag#gh-v}"
  v="${v#v}"
  printf '%s' "$v"
}

derive_desktop_ver() {
  local pkg="$1"
  if [[ "$pkg" =~ ^([0-9]+\.[0-9]+\.[0-9]+)rc([0-9]+)$ ]]; then
    printf '%s-rc.%s' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}"
  else
    printf '%s' "$pkg"
  fi
}

validate_sha256() {
  local label="$1" sha="$2"
  if [[ ! "$sha" =~ ^[0-9a-f]{64}$ ]]; then
    echo "Invalid SHA-256 for ${label} in ${BACK_ENV_FILE}" >&2
    exit 2
  fi
}

load_back_env "$BACK_ENV_FILE"

[ -n "$TEAM_ID" ] || { echo "Missing TEAM_ID in ${BACK_ENV_FILE}" >&2; exit 2; }
for req in V1_LABEL V1_TAG V1_DMG V1_SHA256 V2_LABEL V2_TAG V2_DMG V2_SHA256; do
  if [ -z "${!req}" ]; then
    echo "Missing ${req} in ${BACK_ENV_FILE}" >&2
    exit 2
  fi
done
validate_sha256 "$V1_LABEL" "$V1_SHA256"
validate_sha256 "$V2_LABEL" "$V2_SHA256"

[ -n "$V1_PKG_VER" ] || V1_PKG_VER="$(derive_pkg_ver "$V1_TAG")"
[ -n "$V1_DESKTOP_VER" ] || V1_DESKTOP_VER="$(derive_desktop_ver "$V1_PKG_VER")"
[ -n "$V2_PKG_VER" ] || V2_PKG_VER="$(derive_pkg_ver "$V2_TAG")"
[ -n "$V2_DESKTOP_VER" ] || V2_DESKTOP_VER="$(derive_desktop_ver "$V2_PKG_VER")"

resolve_slot() {
  local token="$1"
  if [ "$token" = "$V1_LABEL" ] || [ "$token" = "$V1_PKG_VER" ] || [ "$token" = "$V1_DESKTOP_VER" ] || [ "$token" = "$V1_TAG" ]; then
    printf 'V1'
    return 0
  fi
  if [ "$token" = "$V2_LABEL" ] || [ "$token" = "$V2_PKG_VER" ] || [ "$token" = "$V2_DESKTOP_VER" ] || [ "$token" = "$V2_TAG" ]; then
    printf 'V2'
    return 0
  fi
  return 1
}

FROM_SLOT="$(resolve_slot "$FROM_ARG" || true)"
TO_SLOT="$(resolve_slot "$TO_ARG" || true)"
if [ -z "$FROM_SLOT" ]; then
  echo "Unknown FROM version '${FROM_ARG}' (expected ${V1_LABEL} or ${V2_LABEL} from ${BACK_ENV_FILE})" >&2
  exit 2
fi
if [ -z "$TO_SLOT" ]; then
  echo "Unknown TO version '${TO_ARG}' (expected ${V1_LABEL} or ${V2_LABEL} from ${BACK_ENV_FILE})" >&2
  exit 2
fi
if [ "$FROM_SLOT" = "$TO_SLOT" ]; then
  echo "FROM and TO resolve to the same release (${FROM_ARG} -> ${TO_ARG})" >&2
  exit 2
fi

if [ "$TO_SLOT" = "V1" ]; then
  TO_LABEL="$V1_LABEL"
  RELEASE_TAG="$V1_TAG"
  DESKTOP_VER="$V1_DESKTOP_VER"
  PKG_VER="$V1_PKG_VER"
  DMG_NAME="$V1_DMG"
  DMG_SHA256="$V1_SHA256"
  FROM_LABEL="$V2_LABEL"
  FROM_PKG_VER="$V2_PKG_VER"
else
  TO_LABEL="$V2_LABEL"
  RELEASE_TAG="$V2_TAG"
  DESKTOP_VER="$V2_DESKTOP_VER"
  PKG_VER="$V2_PKG_VER"
  DMG_NAME="$V2_DMG"
  DMG_SHA256="$V2_SHA256"
  FROM_LABEL="$V1_LABEL"
  FROM_PKG_VER="$V1_PKG_VER"
fi

EXPECTED_TEAM="$TEAM_ID"
DONE_LABEL="BACK ON ${TO_LABEL}"
DMG_URL="https://github.com/avibe-bot/avibe/releases/download/${RELEASE_TAG}/${DMG_NAME}"
DMG_CACHE="${CACHE_DIR}/${DMG_NAME}"

cd /

run_with_timeout() {
  local secs="$1"
  shift
  /usr/bin/perl -e '
    my $t = shift @ARGV;
    my $pid = fork();
    die "fork: $!" unless defined $pid;
    if ($pid == 0) {
      exec @ARGV;
      exit 127;
    }
    $SIG{ALRM} = sub {
      kill "KILL", $pid;
      waitpid($pid, 0);
      exit 124;
    };
    alarm $t;
    waitpid($pid, 0);
    alarm 0;
    exit(($? & 127) ? (128 + ($? & 127)) : ($? >> 8));
  ' "$secs" "$@"
}

verify_dmg_sha256() {
  local path="$1"
  local actual
  if [ -x /usr/bin/shasum ]; then
    actual="$(/usr/bin/shasum -a 256 "$path" | awk '{print $1}')"
  else
    actual="$(sha256sum "$path" | awk '{print $1}')"
  fi
  [ "$actual" = "$DMG_SHA256" ]
}

verify_app_signature() {
  local app_path="$1"
  run_with_timeout 90 /usr/bin/codesign --verify --deep --strict "$app_path" >/dev/null 2>&1 || return 1
  local team
  team="$(run_with_timeout 90 /usr/bin/codesign -dvv "$app_path" 2>&1 | awk -F= '/^TeamIdentifier=/{print $2; exit}')"
  [ "$team" = "$EXPECTED_TEAM" ] || return 1
  local ver
  ver="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "${app_path}/Contents/Info.plist" 2>/dev/null || true)"
  [ "$ver" = "$DESKTOP_VER" ] || return 1
}

if [ "$CHECK_ONLY" -eq 1 ]; then
  to_tree="$(find "${TREES_DIR}/${PKG_VER}" -maxdepth 4 -path '*/python/bin/python3' 2>/dev/null | head -n 1 || true)"
  trees_present="$(ls -1 "$TREES_DIR" 2>/dev/null | tr '\n' ' ' || echo 'none')"
  app_ver="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "${APP_DEST}/Contents/Info.plist" 2>/dev/null || echo 'missing')"
  running_ver="$(/usr/bin/curl -fsS --max-time 2 "http://127.0.0.1:${PORT}/api/version" 2>/dev/null | /usr/bin/perl -ne 'print $1 if /"current"\s*:\s*"([^"]+)"/' || echo 'unreachable')"
  db_rev="$(/usr/bin/sqlite3 -readonly "${AVIBE_HOME_DIR}/state/vibe.sqlite" 'SELECT version_num FROM alembic_version LIMIT 1;' 2>/dev/null || echo 'unavailable')"
  echo "env_file=${BACK_ENV_FILE}"
  echo "direction=${FROM_LABEL}(${FROM_PKG_VER}) -> ${TO_LABEL}(${PKG_VER})"
  echo "target_tree=${to_tree:-absent} (trees_present=${trees_present})"
  echo "installed_app_version=${app_ver} (${APP_DEST})"
  echo "running_version=${running_ver} (port=${PORT})"
  echo "db_revision=${db_rev}"
  echo "target=${RELEASE_TAG} (${PKG_VER}, desktop=${DESKTOP_VER}) expected_sha256=${DMG_SHA256}"
  echo "command=${SCRIPT_PATH} ${FROM_LABEL} ${TO_LABEL}"
  if [ ! -f "$DMG_CACHE" ]; then
    echo "dmg_check=MISSING (${DMG_CACHE}; would download ${DMG_URL})"
    exit 1
  fi
  verify_dmg_sha256 "$DMG_CACHE" || { echo "dmg_check=SHA256_MISMATCH (${DMG_CACHE})" >&2; exit 1; }
  mkdir -p "$CACHE_DIR"
  chk_mnt="$(mktemp -d "${CACHE_DIR}/chk.XXXXXX")"
  trap 'if [ -n "${chk_mnt:-}" ]; then run_with_timeout 60 /usr/bin/hdiutil detach -force "$chk_mnt" >/dev/null 2>&1 || true; rm -rf "$chk_mnt"; fi' EXIT
  run_with_timeout 60 /usr/bin/hdiutil attach -nobrowse -readonly -mountpoint "$chk_mnt" "$DMG_CACHE" >/dev/null || { echo "dmg_check=MOUNT_FAILED" >&2; exit 1; }
  verify_app_signature "${chk_mnt}/Avibe.app" || { echo "dmg_check=SIGNATURE_OR_VERSION_FAILED" >&2; exit 1; }
  run_with_timeout 60 /usr/bin/hdiutil detach -force "$chk_mnt" >/dev/null 2>&1 || true
  rm -rf "$chk_mnt"
  chk_mnt=""
  echo "dmg_check=OK (${DMG_CACHE}, sha256 verified, codesign strict + Team ${EXPECTED_TEAM}, version ${DESKTOP_VER})"
  exit 0
fi

mkdir -p "$CACHE_DIR"

if [ "$WORKER" -eq 0 ]; then
  WORKER_ARGS=("$SCRIPT_PATH" "--worker" "--invoker-ppid" "${PPID:-0}" "$FROM_ARG" "$TO_ARG")
  /usr/bin/perl -MPOSIX -e '
    my ($log, @cmd) = @ARGV;
    my $pid = fork();
    die "fork1: $!" unless defined $pid;
    exit 0 if $pid > 0;
    POSIX::setsid() or die "setsid: $!";
    my $pid2 = fork();
    die "fork2: $!" unless defined $pid2;
    exit 0 if $pid2 > 0;
    chdir "/" or die "chdir: $!";
    open STDIN, "<", "/dev/null";
    open STDOUT, ">>", $log;
    open STDERR, ">&STDOUT";
    exec @cmd or die "exec: $!";
  ' "$LOG_FILE" "${WORKER_ARGS[@]}"
  echo "back started (${FROM_LABEL} -> ${TO_LABEL}); log: ${LOG_FILE}"
  exit 0
fi

# --- Detached worker body ---
log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$*"
}

fail() {
  log "ERROR: $*"
  printf 'FAILED %s\n' "$*"
  exit 1
}

LOCK_OWNED=0

acquire_lock() {
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    echo "$$" > "${LOCK_DIR}/pid"
    LOCK_OWNED=1
    return 0
  fi
  local holder
  holder="$(cat "${LOCK_DIR}/pid" 2>/dev/null || true)"
  if [ -n "$holder" ] && kill -0 "$holder" 2>/dev/null; then
    log "Another back worker (pid=${holder}) is running; waiting..."
    local i=0
    while kill -0 "$holder" 2>/dev/null && [ "$i" -lt 180 ]; do
      sleep 1
      i=$((i + 1))
    done
    if kill -0 "$holder" 2>/dev/null; then
      fail "lock_held_by_active_worker_pid_${holder}"
    fi
  fi
  rm -rf "$LOCK_DIR"
  mkdir "$LOCK_DIR" || fail "could_not_acquire_lock"
  echo "$$" > "${LOCK_DIR}/pid"
  LOCK_OWNED=1
}

cleanup() {
  if [ "$LOCK_OWNED" -eq 1 ] && [ "$(cat "${LOCK_DIR}/pid" 2>/dev/null || true)" = "$$" ]; then
    rm -rf "$LOCK_DIR"
  fi
  if [ -n "${MOUNT_POINT:-}" ] && [ -d "${MOUNT_POINT}" ]; then
    run_with_timeout 60 /usr/bin/hdiutil detach -force "$MOUNT_POINT" >/dev/null 2>&1 || true
    rmdir "$MOUNT_POINT" 2>/dev/null || true
  fi
  if [ -n "${STAGE_DIR:-}" ] && [ -d "${STAGE_DIR}" ]; then
    rm -rf "$STAGE_DIR"
  fi
}
trap cleanup EXIT

acquire_lock
invoker_cmd="$(/bin/ps -p "$INVOKER_PPID" -o command= 2>/dev/null || true)"
log "Worker started (pid=$$, invoker_ppid=${INVOKER_PPID}, invoker_cmd=${invoker_cmd}, from=${FROM_LABEL}, to=${TO_LABEL}, target=${RELEASE_TAG}, app=${APP_DEST}, port=${PORT}, home=${HOME})"

# 1. Use local pre-staged DMG; download only if missing. Always verify pinned SHA-256.
if [ ! -f "$DMG_CACHE" ]; then
  log "Local DMG absent; downloading ${DMG_URL} -> ${DMG_CACHE}"
  tmp_dmg="${DMG_CACHE}.tmp.$$"
  /usr/bin/curl -fsSL --retry 3 --max-time 300 -o "$tmp_dmg" "$DMG_URL" || fail "download_dmg_failed"
  mv "$tmp_dmg" "$DMG_CACHE"
else
  log "Using pre-staged local DMG ${DMG_CACHE}"
fi
verify_dmg_sha256 "$DMG_CACHE" || fail "dmg_sha256_mismatch"
log "Verified DMG sha256=${DMG_SHA256}"

# 2. Stage and verify inside $CACHE_DIR (same Data volume as /Applications; no quarantine).
STAGE_DIR="$(mktemp -d "${CACHE_DIR}/stage.XXXXXX")"
MOUNT_POINT="${CACHE_DIR}/mnt.$$"
mkdir -p "$MOUNT_POINT"
run_with_timeout 60 /usr/bin/hdiutil attach -nobrowse -readonly -mountpoint "$MOUNT_POINT" "$DMG_CACHE" >/dev/null || fail "hdiutil_attach_failed"
[ -d "${MOUNT_POINT}/Avibe.app" ] || fail "dmg_missing_avibe_app"
STAGED_APP="${STAGE_DIR}/Avibe.app"
/usr/bin/ditto "${MOUNT_POINT}/Avibe.app" "$STAGED_APP" || fail "ditto_failed"
run_with_timeout 60 /usr/bin/hdiutil detach -force "$MOUNT_POINT" >/dev/null 2>&1 || true
rmdir "$MOUNT_POINT" 2>/dev/null || true
MOUNT_POINT=""
/usr/bin/xattr -dr com.apple.quarantine "$STAGED_APP" >/dev/null 2>&1 || true
verify_app_signature "$STAGED_APP" || fail "codesign_or_team_verify_failed"
log "Verified signed ${STAGED_APP} (${DESKTOP_VER}, Team ${EXPECTED_TEAM})"

pid_owned_by_avibe_home() {
  local pid="$1"
  local env_line
  env_line="$(/bin/ps eww -p "$pid" -o command= 2>/dev/null || true)"
  [ -n "$env_line" ] || return 1
  case " ${env_line} " in
    *" AVIBE_HOME=${AVIBE_HOME_DIR} "*) return 0 ;;
    *" AVIBE_HOME="*) return 1 ;;
  esac
  if [ "$AVIBE_HOME_DIR" = "$DEFAULT_AVIBE_HOME" ]; then
    case " ${env_line} " in
      *" HOME=${HOME} "*) return 0 ;;
    esac
  fi
  return 1
}

# What `open` starts inherits this environment (man open). Pressed from an Agent's shell that is the Agent's: its
# Session, the old Runtime's ids and an explicit AVIBE_HOME. So the app and the stop get what the Dock would give.
login_user="$(/usr/bin/id -un)"
login_shell="$(/usr/bin/dscl . -read "/Users/${login_user}" UserShell 2>/dev/null | awk '{print $2}' || true)"
CLEAN_ENV=(/usr/bin/env -i "HOME=${HOME}" "USER=${login_user}" "LOGNAME=${login_user}" "SHELL=${login_shell:-/bin/zsh}"
  "PATH=/usr/bin:/bin:/usr/sbin:/sbin" "TMPDIR=$(/usr/bin/getconf DARWIN_USER_TEMP_DIR)")
[ -z "${SSH_AUTH_SOCK:-}" ] || CLEAN_ENV+=("SSH_AUTH_SOCK=${SSH_AUTH_SOCK}")
APP_ENV=("${CLEAN_ENV[@]}")
[ "$AVIBE_HOME_DIR" = "$DEFAULT_AVIBE_HOME" ] || APP_ENV+=("AVIBE_HOME=${AVIBE_HOME_DIR}")

# The Runtime's id stands only in the environment of the running service, not in its tree.
running_py=""
running_id=""
for candidate in $(/bin/ps -axo pid=,command= | awk -v t="$TREES_DIR" 'index($0, t) && index($0, "service_main.py") {print $1}' || true); do
  pid_owned_by_avibe_home "$candidate" || continue
  running_id="$(/bin/ps eww -p "$candidate" -o command= 2>/dev/null | tr ' ' '\n' | sed -n 's/^AVIBE_DESKTOP_RUNTIME_ID=\([0-9a-f]\{64\}\)$/\1/p' | head -n 1 || true)"
  running_py="$(/bin/ps -p "$candidate" -o command= 2>/dev/null | sed -n 's#^\(.*/python/bin/python3[0-9.]*\) .*#\1#p' || true)"
  [ -z "$running_id" ] || [ ! -x "$running_py" ] || break
done
log "Running Runtime before swap: id=${running_id:0:12} python=${running_py:-none}"

# 3. Record running Avibe Desktop PIDs BEFORE the swap (scoped to AVIBE_HOME_DIR).
app_bin="${APP_DEST}/Contents/MacOS/avibe-desktop"
cache_app_prefix="${CACHE_DIR}/staged-"
old_app_pids=""
for candidate in $(/bin/ps -axo pid=,command= | awk -v b="$app_bin" -v c="$cache_app_prefix" '(index($0, b) || (index($0, c) && index($0, "/Contents/MacOS/avibe-desktop"))) && !/WebKit/ {print $1}' || true); do
  if pid_owned_by_avibe_home "$candidate"; then
    old_app_pids="${old_app_pids} ${candidate}"
  fi
done
log "Recorded running Avibe desktop pids for ${AVIBE_HOME_DIR} before swap: ${old_app_pids:-none}"

# 4. SWAP FIRST (while running Avibe.app is still alive so macOS App Management responsibility holds).
#    Set aside old app in $CACHE_DIR/prev-PID/Avibe.app (same Data volume, NEVER deleted).
BACKUP_DIR="${CACHE_DIR}/prev-$$"
BACKUP_APP="${BACKUP_DIR}/Avibe.app"
LAUNCH_APP="$APP_DEST"
FROM_CACHE=0

swap_app_in_place() {
  if [ "${AVIBE_BACK_FORCE_RENAME_FAIL:-${AVIBE_BACK30_FORCE_RENAME_FAIL:-0}}" = "1" ]; then
    log "Simulated rename refusal via AVIBE_BACK_FORCE_RENAME_FAIL=1"
    return 1
  fi
  mkdir -p "$(dirname "$APP_DEST")" "$BACKUP_DIR" || return 1
  if [ -e "$APP_DEST" ]; then
    if ! mv "$APP_DEST" "$BACKUP_APP" 2>/dev/null; then
      rmdir "$BACKUP_DIR" 2>/dev/null || true
      return 1
    fi
    log "Moved previous app aside (kept, not deleted): ${BACKUP_APP}"
  fi
  if ! mv "$STAGED_APP" "$APP_DEST" 2>/dev/null; then
    log "Moving staged app into ${APP_DEST} failed; restoring ${BACKUP_APP}"
    [ -e "$BACKUP_APP" ] && mv "$BACKUP_APP" "$APP_DEST" 2>/dev/null || true
    return 1
  fi
  log "Installed ${DESKTOP_VER} at ${APP_DEST}"
  return 0
}

if ! swap_app_in_place; then
  KEEP_DIR="${CACHE_DIR}/staged-${TO_LABEL}-$$"
  mkdir -p "$KEEP_DIR" || fail "create_cache_launch_dir_failed"
  KEEP_APP="${KEEP_DIR}/Avibe.app"
  mv "$STAGED_APP" "$KEEP_APP" || fail "preserve_staged_app_failed"
  LAUNCH_APP="$KEEP_APP"
  FROM_CACHE=1
  log "Rename into ${APP_DEST} was refused; falling back to staged signed app in cache: ${LAUNCH_APP}"
fi

# 5. STOP AFTERWARDS: SIGTERM recorded old app pids, stop vibe service (40s timeout), SIGKILL lingering tree procs.
if [ -n "${old_app_pids// /}" ]; then
  log "Sending SIGTERM to old desktop pids: ${old_app_pids}"
  kill -TERM $old_app_pids 2>/dev/null || true
  for _ in $(seq 1 30); do
    alive=""
    for p in $old_app_pids; do
      if kill -0 "$p" 2>/dev/null; then
        alive="${alive} ${p}"
      fi
    done
    [ -z "${alive// /}" ] && break
    sleep 0.5
  done
  alive=""
  for p in $old_app_pids; do
    if kill -0 "$p" 2>/dev/null; then
      alive="${alive} ${p}"
    fi
  done
  if [ -n "${alive// /}" ]; then
    log "Force-killing lingering old desktop pids: ${alive}"
    kill -KILL $alive 2>/dev/null || true
    sleep 1
  fi
fi

if [ -n "$running_id" ] && [ -x "$running_py" ]; then
  log "Stopping Runtime ${running_id:0:12} via vibe stop --expect-runtime-id (40s timeout)"
  stop_rc=0
  run_with_timeout 40 "${CLEAN_ENV[@]}" AVIBE_HOME="$AVIBE_HOME_DIR" AVIBE_DESKTOP_MANAGED_RUNTIME=1 AVIBE_DESKTOP_RUNTIME_ID="$running_id" "$running_py" -I -B -m vibe stop --expect-runtime-id "$running_id" >/dev/null 2>&1 || stop_rc=$?
  log "vibe stop ended with ${stop_rc}"
else
  log "No running Desktop Runtime to stop in order"
fi
sleep 1

lingering_runtime=""
for candidate in $(/bin/ps -axo pid=,command= | awk -v t="$TREES_DIR" 'index($0, t) && (index($0, "service_main.py") || index($0, "vibe.ui_server") || index($0, "main.py")) {print $1}' || true); do
  if pid_owned_by_avibe_home "$candidate"; then
    lingering_runtime="${lingering_runtime} ${candidate}"
  fi
done
if [ -n "${lingering_runtime// /}" ]; then
  log "Force-killing lingering runtime service/UI pids for ${AVIBE_HOME_DIR}: ${lingering_runtime}"
  kill -KILL $lingering_runtime 2>/dev/null || true
  sleep 1
fi

# 6. Launch new app in background without stealing focus (safe when screen is locked).
if ! "${APP_ENV[@]}" /usr/bin/open -g -n "$LAUNCH_APP"; then
  if [ "$FROM_CACHE" -eq 0 ] && [ -e "$BACKUP_APP" ]; then
    log "open -g -n failed; restoring previous app from ${BACKUP_APP}"
    rm -rf "$APP_DEST"
    mv "$BACKUP_APP" "$APP_DEST" 2>/dev/null || true
  fi
  fail "open_app_failed"
fi
log "Launched ${LAUNCH_APP} via open -g -n (from_cache=${FROM_CACHE})"

# 7. Wait up to 180s for /ready == 200 (ready:true) and /api/version == PKG_VER.
t_wait=0
while [ "$t_wait" -lt 180 ]; do
  ready_json="$(/usr/bin/curl -fsS --max-time 2 "http://127.0.0.1:${PORT}/ready" 2>/dev/null || true)"
  if printf '%s' "$ready_json" | grep -q '"ready"[[:space:]]*:[[:space:]]*true'; then
    ver_json="$(/usr/bin/curl -fsS --max-time 2 "http://127.0.0.1:${PORT}/api/version" 2>/dev/null || true)"
    cur_ver="$(printf '%s' "$ver_json" | /usr/bin/perl -ne 'print $1 if /"current"\s*:\s*"([^"]+)"/')"
    if [ "$cur_ver" = "$PKG_VER" ]; then
      log "/ready=true and version=${cur_ver} after ${t_wait}s"
      if [ "$FROM_CACHE" -eq 1 ]; then
        printf '%s (from cache) %s\n' "$DONE_LABEL" "$(date '+%Y-%m-%dT%H:%M:%S%z')"
      else
        printf '%s %s\n' "$DONE_LABEL" "$(date '+%Y-%m-%dT%H:%M:%S%z')"
      fi
      exit 0
    fi
  fi
  sleep 1
  t_wait=$((t_wait + 1))
done

fail "timeout_waiting_for_${PKG_VER}_ready"
