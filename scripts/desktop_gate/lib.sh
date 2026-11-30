#!/bin/bash
# Shared helpers for macOS guest Desktop release gate scripts.
# Compatible with macOS system /bin/bash (GNU bash 3.2): no associative arrays,
# no mapfile/readarray, no bash 4+ case-modification expansions.
# Requires `set -u` in callers; performs explicit error handling on every step.

GATE_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GATE_PARSER="${GATE_LIB_DIR}/gate_parse.py"

# --- Configurable environment defaults (no operational specifics) ---
: "${AVIBE_GATE_GUEST_CONFIRM:=}"
: "${AVIBE_GATE_PYTHON:=python3}"
: "${AVIBE_GATE_APP_BUNDLE:=/Applications/Avibe.app}"
: "${AVIBE_GATE_RECORD_PATH:=${HOME}/Library/Application Support/bot.avibe.desktop/instance-client.json}"
: "${AVIBE_GATE_WORK_DIR:=/tmp/avibe-desktop-gate}"
: "${AVIBE_GATE_INSTANCE_ENV:=}"
: "${AVIBE_GATE_VIBE_BIN:=vibe}"
: "${AVIBE_GATE_INSTANCE_UI_LOG:=${HOME}/.avibe/logs/vibe_ui.log}"
: "${AVIBE_GATE_REMOTE_HEALTH_URL:=}"
: "${AVIBE_GATE_LOCAL_HEALTH_URL:=}"
: "${AVIBE_GATE_DESKTOP_STDERR:=}"
: "${AVIBE_GATE_NET_BLOCK_CMD:=}"
: "${AVIBE_GATE_NET_LIFT_CMD:=}"
: "${AVIBE_GATE_USE_PFCTL:=0}"
: "${AVIBE_GATE_PF_ANCHOR:=com.apple/avibe-desktop-gate}"
: "${AVIBE_GATE_QUIT_MODE:=osascript}"

: "${AVIBE_GATE_LAUNCH_TIMEOUT_SEC:=15}"
: "${AVIBE_GATE_DIRECT_START_MAX_SEC:=10}"
: "${AVIBE_GATE_QUIT_TIMEOUT_SEC:=45}"
: "${AVIBE_GATE_INSTANCE_TIMEOUT_SEC:=120}"
: "${AVIBE_GATE_DIRECT_TOGGLE_TIMEOUT_SEC:=30}"
: "${AVIBE_GATE_BLOCK_DURATION_SEC:=20}"
: "${AVIBE_GATE_RECOVERY_TIMEOUT_SEC:=60}"
: "${AVIBE_GATE_RELAUNCH_ROUNDS:=3}"
: "${AVIBE_GATE_COLD_QUIT_DELAYS:=1 2 4}"
: "${AVIBE_GATE_LINK_RECOVERY_ROUNDS:=1}"
: "${AVIBE_GATE_EXPECTED_VERSION:=}"
: "${AVIBE_GATE_EXPECTED_TEAM_ID:=}"

# --- Result tracking (bash 3.2 indexed variables only) ---
GATE_TOTAL_CHECKS=0
GATE_PASSED_CHECKS=0
GATE_FAILED_CHECKS=0
GATE_FAILED_NAMES=""
GATE_LAST_ERR_RAW=""
GATE_LAST_ERR_TS=""
GATE_LAST_LAUNCH_T0=""

gate_require_guest_confirm() {
  if [ "${AVIBE_GATE_GUEST_CONFIRM:-}" != "1" ]; then
    printf 'Refusing to run: Desktop gate scripts are for the isolated macOS guest only (set AVIBE_GATE_GUEST_CONFIRM=1 in the guest).\n' >&2
    return 1
  fi
  return 0
}

gate_reset_counters() {
  GATE_TOTAL_CHECKS=0
  GATE_PASSED_CHECKS=0
  GATE_FAILED_CHECKS=0
  GATE_FAILED_NAMES=""
}

gate_ensure_workdir() {
  mkdir -p "${AVIBE_GATE_WORK_DIR}" || return 1
}

gate_now_epoch() {
  "${AVIBE_GATE_PYTHON}" -c 'import time; print(f"{time.time():.3f}")'
}

gate_deadline_epoch() {
  local timeout_sec="$1"
  "${AVIBE_GATE_PYTHON}" -c 'import sys, time; print(f"{time.time() + float(sys.argv[1]):.3f}")' "${timeout_sec}"
}

gate_float_le() {
  # Returns 0 if $1 <= $2 (numeric floats), 1 otherwise.
  local lhs="${1:-}"
  local rhs="${2:-}"
  "${AVIBE_GATE_PYTHON}" - "$lhs" "$rhs" <<'PY'
import sys
try:
    a = float(sys.argv[1])
    b = float(sys.argv[2])
except ValueError:
    raise SystemExit(1)
raise SystemExit(0 if a <= b else 1)
PY
}

gate_float_sub() {
  # Prints max(0.0, $1 - $2) rounded to 2 decimal places.
  local a="${1:-0}"
  local b="${2:-0}"
  "${AVIBE_GATE_PYTHON}" - "$a" "$b" <<'PY'
import sys
try:
    diff = float(sys.argv[1]) - float(sys.argv[2])
except ValueError:
    diff = 0.0
if diff < 0.0:
    diff = 0.0
print(f"{diff:.2f}")
PY
}

gate_emit_result() {
  # Usage: gate_emit_result <check> <true|false> <observed_json_or_str> <expected_json_or_str> <evidence>
  local check_name="$1"
  local passed="$2"
  local observed="$3"
  local expected="$4"
  local evidence="$5"

  GATE_TOTAL_CHECKS=$((GATE_TOTAL_CHECKS + 1))
  if [ "${passed}" = "true" ]; then
    GATE_PASSED_CHECKS=$((GATE_PASSED_CHECKS + 1))
  else
    GATE_FAILED_CHECKS=$((GATE_FAILED_CHECKS + 1))
    if [ -z "${GATE_FAILED_NAMES}" ]; then
      GATE_FAILED_NAMES="${check_name}"
    else
      GATE_FAILED_NAMES="${GATE_FAILED_NAMES}, ${check_name}"
    fi
  fi

  "${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" emit \
    --check "${check_name}" \
    --pass "${passed}" \
    --observed "${observed}" \
    --expected "${expected}" \
    --evidence "${evidence}"
}

gate_print_summary() {
  # Usage: gate_print_summary <script_label>
  local label="${1:-desktop_gate}"
  if [ "${GATE_FAILED_CHECKS}" -eq 0 ] && [ "${GATE_TOTAL_CHECKS}" -gt 0 ]; then
    printf 'SUMMARY %s: %d/%d passed\n' "${label}" "${GATE_PASSED_CHECKS}" "${GATE_TOTAL_CHECKS}"
  elif [ "${GATE_TOTAL_CHECKS}" -eq 0 ]; then
    printf 'SUMMARY %s: 0/0 checks ran (FAIL)\n' "${label}"
  else
    printf 'SUMMARY %s: %d/%d passed (%d failed: %s)\n' \
      "${label}" "${GATE_PASSED_CHECKS}" "${GATE_TOTAL_CHECKS}" "${GATE_FAILED_CHECKS}" "${GATE_FAILED_NAMES}"
  fi
}

gate_exit_code() {
  if [ "${GATE_TOTAL_CHECKS}" -gt 0 ] && [ "${GATE_FAILED_CHECKS}" -eq 0 ]; then
    return 0
  fi
  return 1
}

# --- Record helpers ---

gate_record_field() {
  local field="$1"
  local record_path="${2:-${AVIBE_GATE_RECORD_PATH}}"
  "${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-record "${record_path}" --field "${field}"
}

gate_record_json() {
  local record_path="${1:-${AVIBE_GATE_RECORD_PATH}}"
  "${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-record "${record_path}"
}

# --- App binary & PID inspection (exact bundle path only; never pattern-kills) ---

gate_app_executable() {
  printf '%s/Contents/MacOS/avibe-desktop' "${AVIBE_GATE_APP_BUNDLE}"
}

gate_app_pids() {
  # Prints newline-separated PIDs whose executable path matches AVIBE_GATE_APP_BUNDLE
  # exactly, preserving spaces in bundle paths.
  local exe_path
  exe_path="$(gate_app_executable)"
  ps -eo pid=,args= 2>/dev/null | "${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" match-pids "${exe_path}"
}

gate_app_primary_pid() {
  gate_app_pids | head -n 1
}

gate_app_is_running() {
  local pid
  pid="$(gate_app_primary_pid)"
  [ -n "${pid}" ]
}

gate_wait_app_exit() {
  local timeout_sec="${1:-${AVIBE_GATE_QUIT_TIMEOUT_SEC}}"
  local deadline
  deadline="$(gate_deadline_epoch "${timeout_sec}")"
  while true; do
    if ! gate_app_is_running; then
      return 0
    fi
    if ! gate_float_le "$(gate_now_epoch)" "${deadline}"; then
      return 1
    fi
    sleep 0.5
  done
}

# --- Accessibility & Quit (Keep Runtime) via osascript (no workarounds) ---

gate_check_accessibility() {
  # Returns 0 if System Events scripting (Accessibility permission) works, 1 otherwise.
  if [ "${AVIBE_GATE_QUIT_MODE}" != "osascript" ]; then
    return 2
  fi
  if ! command -v osascript >/dev/null 2>&1; then
    return 1
  fi
  if osascript -e 'tell application "System Events" to get name of first process' >/dev/null 2>&1; then
    return 0
  fi
  return 1
}

gate_quit_keep_runtime() {
  # Gracefully quits the Desktop app using System Events (Cmd-Q / Quit menu) and
  # clicks "Keep Runtime running" (or Chinese equivalent) if the Quit dialog appears.
  # Never falls back to kill/pkill: if Accessibility is missing, returns 2 so the
  # caller reports plainly that the Quit dialog stays with the Agent.
  local timeout_sec="${1:-${AVIBE_GATE_QUIT_TIMEOUT_SEC}}"
  local pid
  pid="$(gate_app_primary_pid)"
  if [ -z "${pid}" ]; then
    return 0
  fi

  if [ "${AVIBE_GATE_QUIT_MODE}" = "manual" ]; then
    return 2
  fi
  if ! gate_check_accessibility; then
    return 2
  fi

  local deadline
  deadline="$(gate_deadline_epoch "${timeout_sec}")"
  local attempt=0
  while true; do
    if ! gate_app_is_running; then
      return 0
    fi
    pid="$(gate_app_primary_pid)"
    if [ -n "${pid}" ]; then
      # Try clicking the Keep Runtime dialog if already open; if no dialog is
      # open, send Cmd-Q on the first iteration and retry every 3 iterations
      # (handles early cold-start launches before the menu bar is ready).
      local dialog_clicked="no"
      dialog_clicked="$(osascript - "${pid}" <<'APPLESCRIPT' 2>/dev/null || printf 'no'
on run argv
  set targetPid to (item 1 of argv) as integer
  tell application "System Events"
    set matchedProcs to (every process whose unix id is targetPid)
    if (count of matchedProcs) is 0 then return "gone"
    set proc to item 1 of matchedProcs
    repeat with w in windows of proc
      repeat with labelName in {"Keep Runtime running", "保持运行时运行"}
        if exists button labelName of w then
          click button labelName of w
          return "clicked"
        end if
      end repeat
      repeat with s in sheets of w
        repeat with labelName in {"Keep Runtime running", "保持运行时运行"}
          if exists button labelName of s then
            click button labelName of s
            return "clicked"
          end if
        end repeat
      end repeat
    end repeat
  end tell
  return "no"
end run
APPLESCRIPT
)"
      if [ "${dialog_clicked}" = "no" ] && [ $((attempt % 3)) -eq 0 ]; then
        osascript - "${pid}" <<'APPLESCRIPT' >/dev/null 2>&1 || true
on run argv
  set targetPid to (item 1 of argv) as integer
  tell application "System Events"
    set matchedProcs to (every process whose unix id is targetPid)
    if (count of matchedProcs) is 0 then return
    set proc to item 1 of matchedProcs
    set frontmost of proc to true
    delay 0.2
    keystroke "q" using command down
  end tell
end run
APPLESCRIPT
      fi
    fi
    if ! gate_float_le "$(gate_now_epoch)" "${deadline}"; then
      return 1
    fi
    attempt=$((attempt + 1))
    sleep 1
  done
}

# --- Launch with timestamped stderr capture ---

gate_launch_and_capture() {
  # Usage: gate_launch_and_capture <label> <capture_sec>
  # Writes:
  #   <work_dir>/<label>.err      (raw stderr)
  #   <work_dir>/<label>.out      (raw stdout)
  #   <work_dir>/<label>.err.ts   (+<sec>s timestamped stderr lines)
  # Sets global GATE_LAST_ERR_TS, GATE_LAST_ERR_RAW, GATE_LAST_LAUNCH_T0.
  local label="$1"
  local capture_sec="${2:-${AVIBE_GATE_LAUNCH_TIMEOUT_SEC}}"
  gate_ensure_workdir || return 1

  local raw_err="${AVIBE_GATE_WORK_DIR}/${label}.err"
  local raw_out="${AVIBE_GATE_WORK_DIR}/${label}.out"
  local ts_err="${AVIBE_GATE_WORK_DIR}/${label}.err.ts"
  rm -f "${raw_err}" "${raw_out}" "${ts_err}"
  : > "${raw_err}"
  : > "${raw_out}"
  : > "${ts_err}"

  GATE_LAST_ERR_RAW="${raw_err}"
  GATE_LAST_ERR_TS="${ts_err}"
  GATE_LAST_LAUNCH_T0="$(gate_now_epoch)"

  if ! open --stderr "${raw_err}" --stdout "${raw_out}" "${AVIBE_GATE_APP_BUNDLE}"; then
    return 1
  fi

  local exe_path
  exe_path="$(gate_app_executable)"
  "${AVIBE_GATE_PYTHON}" - "${GATE_LAST_LAUNCH_T0}" "${raw_err}" "${ts_err}" "${exe_path}" "${capture_sec}" "${GATE_LIB_DIR}" <<'PY'
import os
import subprocess
import sys
import time

t0 = float(sys.argv[1])
raw_path = sys.argv[2]
ts_path = sys.argv[3]
exe_path = sys.argv[4]
duration = float(sys.argv[5])
lib_dir = sys.argv[6]
if lib_dir not in sys.path:
    sys.path.insert(0, lib_dir)
import gate_parse  # noqa: E402

resolved_exe = os.path.realpath(exe_path) if os.path.exists(exe_path) else None


def app_alive() -> bool:
    proc = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return False
    return bool(gate_parse.match_process_pids(proc.stdout, exe_path, resolved_exe=resolved_exe))


seen_bytes = 0
died_at = None
deadline = t0 + duration
with open(ts_path, "w", encoding="utf-8") as out_f:
    step = 0
    while time.time() < deadline:
        time.sleep(0.1)
        step += 1
        try:
            size = os.path.getsize(raw_path)
        except OSError:
            size = 0
        if size > seen_bytes:
            with open(raw_path, "rb") as in_f:
                in_f.seek(seen_bytes)
                chunk = in_f.read(size - seen_bytes)
            seen_bytes = size
            now_rel = max(0.0, time.time() - t0)
            for ln in chunk.decode("utf-8", errors="replace").splitlines():
                if ln.strip():
                    out_f.write(f"+{now_rel:.1f}s {ln}\n")
            out_f.flush()
        if step > 10:
            alive = app_alive()
            if not alive and died_at is None:
                died_at = time.time()
            elif alive:
                died_at = None
            if died_at is not None and (time.time() - died_at) >= 1.5:
                break
PY
  return 0
}

# --- Instance CLI & health helpers ---

gate_vibe_cmd() {
  # Runs the guest instance CLI with optional AVIBE_GATE_INSTANCE_ENV sourced.
  # Aborts immediately if AVIBE_GATE_INSTANCE_ENV is set but missing, unreadable,
  # or fails to source, so the command never falls through to the default home.
  if [ -n "${AVIBE_GATE_INSTANCE_ENV}" ]; then
    if [ ! -f "${AVIBE_GATE_INSTANCE_ENV}" ] || [ ! -r "${AVIBE_GATE_INSTANCE_ENV}" ]; then
      printf 'AVIBE_GATE_INSTANCE_ENV is missing or unreadable\n' >&2
      return 1
    fi
    # Run in a subshell so the instance env script cannot pollute gate shell variables.
    (
      # shellcheck disable=SC1090
      . "${AVIBE_GATE_INSTANCE_ENV}" || exit 1
      "${AVIBE_GATE_VIBE_BIN}" "$@"
    )
    return $?
  else
    "${AVIBE_GATE_VIBE_BIN}" "$@"
  fi
}

gate_http_code() {
  # Usage: gate_http_code <url> [timeout_sec]
  # Never echoes the URL.
  local url="$1"
  local timeout_sec="${2:-10}"
  curl -s -m "${timeout_sec}" -o /dev/null -w '%{http_code}' "${url}" 2>/dev/null || printf '000'
}

gate_service_status_field() {
  local field="$1"
  local raw
  raw="$(gate_vibe_cmd status 2>/dev/null || true)"
  printf '%s\n' "${raw}" | "${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-service-status - --field "${field}"
}

gate_wait_instance_unreachable() {
  local timeout_sec="${1:-${AVIBE_GATE_INSTANCE_TIMEOUT_SEC}}"
  local deadline
  deadline="$(gate_deadline_epoch "${timeout_sec}")"
  while true; do
    local remote_down="true"
    local local_down="true"
    if [ -n "${AVIBE_GATE_REMOTE_HEALTH_URL}" ]; then
      local rc
      rc="$(gate_http_code "${AVIBE_GATE_REMOTE_HEALTH_URL}" 10)"
      if [ "${rc}" = "200" ]; then
        remote_down="false"
      fi
    fi
    if [ -n "${AVIBE_GATE_LOCAL_HEALTH_URL}" ]; then
      local lc
      lc="$(gate_http_code "${AVIBE_GATE_LOCAL_HEALTH_URL}" 5)"
      if [ "${lc}" = "200" ]; then
        local_down="false"
      fi
    fi
    if [ -z "${AVIBE_GATE_REMOTE_HEALTH_URL}" ] && [ -z "${AVIBE_GATE_LOCAL_HEALTH_URL}" ]; then
      local stopped
      stopped="$(gate_service_status_field "stopped")"
      if [ "${stopped}" = "true" ]; then
        return 0
      fi
      remote_down="false"
    fi
    if [ "${remote_down}" = "true" ] && [ "${local_down}" = "true" ]; then
      return 0
    fi
    if ! gate_float_le "$(gate_now_epoch)" "${deadline}"; then
      return 1
    fi
    sleep 2
  done
}

gate_wait_instance_reachable() {
  local timeout_sec="${1:-${AVIBE_GATE_INSTANCE_TIMEOUT_SEC}}"
  local deadline
  deadline="$(gate_deadline_epoch "${timeout_sec}")"
  while true; do
    local ok="true"
    if [ -n "${AVIBE_GATE_REMOTE_HEALTH_URL}" ]; then
      local rc
      rc="$(gate_http_code "${AVIBE_GATE_REMOTE_HEALTH_URL}" 10)"
      if [ "${rc}" != "200" ]; then
        ok="false"
      fi
    fi
    if [ -n "${AVIBE_GATE_LOCAL_HEALTH_URL}" ]; then
      local lc
      lc="$(gate_http_code "${AVIBE_GATE_LOCAL_HEALTH_URL}" 5)"
      if [ "${lc}" != "200" ]; then
        ok="false"
      fi
    fi
    if [ -z "${AVIBE_GATE_REMOTE_HEALTH_URL}" ] && [ -z "${AVIBE_GATE_LOCAL_HEALTH_URL}" ]; then
      local reachable
      reachable="$(gate_service_status_field "reachable")"
      if [ "${reachable}" != "true" ]; then
        ok="false"
      fi
    fi
    if [ "${ok}" = "true" ]; then
      return 0
    fi
    if ! gate_float_le "$(gate_now_epoch)" "${deadline}"; then
      return 1
    fi
    sleep 3
  done
}

gate_ui_log_line_count() {
  if [ -f "${AVIBE_GATE_INSTANCE_UI_LOG}" ]; then
    wc -l < "${AVIBE_GATE_INSTANCE_UI_LOG}" | tr -d ' '
  else
    printf '0'
  fi
}

# --- Private-network block / lift helpers for link recovery ---

gate_block_private_paths() {
  if [ -n "${AVIBE_GATE_NET_BLOCK_CMD}" ]; then
    bash -c "${AVIBE_GATE_NET_BLOCK_CMD}" >/dev/null
    return $?
  fi
  if [ "${AVIBE_GATE_USE_PFCTL}" = "1" ]; then
    # Same macOS pfctl anchor mechanism used on the guest (excluding SSH port 22).
    sudo -n pfctl -E >/dev/null 2>&1 || true
    sudo -n pfctl -a "${AVIBE_GATE_PF_ANCHOR}" -f - >/dev/null <<'PF'
pass quick on lo0 all
pass quick proto tcp from any to any port 22
pass quick proto tcp from any port 22 to any
block drop quick inet from any to { 10.0.0.0/8, 100.64.0.0/10, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16 }
block drop quick inet6 from any to { fc00::/7, fe80::/10 }
PF
    return $?
  fi
  return 2
}

gate_lift_private_paths() {
  if [ -n "${AVIBE_GATE_NET_LIFT_CMD}" ]; then
    bash -c "${AVIBE_GATE_NET_LIFT_CMD}" >/dev/null
    return $?
  fi
  if [ "${AVIBE_GATE_USE_PFCTL}" = "1" ]; then
    sudo -n pfctl -a "${AVIBE_GATE_PF_ANCHOR}" -F all >/dev/null 2>&1
    return $?
  fi
  return 2
}
