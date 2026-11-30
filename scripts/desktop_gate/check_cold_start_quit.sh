#!/bin/bash
# Check 6: Cold-start quit-relaunch (#4515).
# Launches Desktop, quits at about 1, 2, and 4 s after launch (configurable via
# AVIBE_GATE_COLD_QUIT_DELAYS), relaunches, and verifies last_committed.kind
# stays remote and the remote instance reopens with zero panics.
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/desktop_gate/lib.sh
. "${SCRIPT_DIR}/lib.sh"

DELAYS="${AVIBE_GATE_COLD_QUIT_DELAYS}"
while [ $# -gt 0 ]; do
  case "$1" in
    --delays)
      if [ $# -lt 2 ] || [ -z "${2:-}" ]; then
        printf 'Missing value for %s\n' "$1" >&2
        exit 2
      fi
      DELAYS="$2"
      shift 2
      ;;
    *)
      printf 'Unknown argument: %s\n' "$1" >&2
      exit 2
      ;;
  esac
done

gate_require_guest_confirm || exit 1
gate_reset_counters
gate_ensure_workdir || {
  gate_emit_result "cold_start_setup" "false" "\"workdir_error\"" "\"writable_workdir\"" "could not create workdir"
  gate_print_summary "check_cold_start_quit"
  exit 1
}

if [ ! -d "${AVIBE_GATE_APP_BUNDLE}" ]; then
  gate_emit_result "cold_start_app_bundle" "false" "\"missing\"" "\"present\"" "app bundle not found"
  gate_print_summary "check_cold_start_quit"
  exit 1
fi

initial_kind="$(gate_record_field "last_committed_kind")"
if [ "${initial_kind}" != "remote" ]; then
  gate_emit_result "cold_start_precondition_remote" "false" "\"${initial_kind}\"" "\"remote\"" "instance-client.json must remember a remote instance before cold-start quit test"
  gate_print_summary "check_cold_start_quit"
  exit 1
fi

for delay in ${DELAYS}; do
  # Start from a stopped app.
  pre_quit_rc=0
  gate_quit_keep_runtime "${AVIBE_GATE_QUIT_TIMEOUT_SEC}" || pre_quit_rc=$?
  if [ "${pre_quit_rc}" -eq 2 ]; then
    gate_emit_result "cold_quit_${delay}s_prepare" "false" "\"accessibility_unavailable\"" "\"osascript_quit_keep_runtime\"" "accessibility permission missing; Quit (Keep Runtime) stays with the Agent"
    break
  elif [ "${pre_quit_rc}" -ne 0 ]; then
    gate_emit_result "cold_quit_${delay}s_prepare" "false" "\"timeout\"" "\"app_exited\"" "app did not exit before cold-start trial (${delay}s)"
    break
  fi

  kind_before="$(gate_record_field "last_committed_kind")"
  early_err="${AVIBE_GATE_WORK_DIR}/cold-early-${delay}s.err"
  early_out="${AVIBE_GATE_WORK_DIR}/cold-early-${delay}s.out"
  rm -f "${early_err}" "${early_out}"
  : > "${early_err}"
  : > "${early_out}"

  t0="$(gate_now_epoch)"
  if ! open --stderr "${early_err}" --stdout "${early_out}" "${AVIBE_GATE_APP_BUNDLE}"; then
    gate_emit_result "cold_quit_${delay}s_launch" "false" "\"open_failed\"" "\"launched\"" "open failed on cold-start trial (${delay}s)"
    break
  fi

  # Sleep remaining time to target delay after open started.
  "${AVIBE_GATE_PYTHON}" - "${t0}" "${delay}" <<'PY'
import sys
import time
t0 = float(sys.argv[1])
target = float(sys.argv[2])
remaining = target - (time.time() - t0)
if remaining > 0:
    time.sleep(remaining)
PY

  # Wait briefly (bounded) for the launched process to appear before sending early quit.
  pid_wait_deadline="$(gate_deadline_epoch 5)"
  while ! gate_app_is_running; do
    if ! gate_float_le "$(gate_now_epoch)" "${pid_wait_deadline}"; then
      break
    fi
    sleep 0.1
  done

  if ! gate_app_is_running; then
    gate_emit_result "cold_quit_${delay}s_early_quit" "false" "\"process_not_started\"" "\"process_running\"" "Desktop process did not appear within 5s after open"
    break
  fi

  actual_quit_sec="$(gate_float_sub "$(gate_now_epoch)" "${t0}")"
  early_quit_rc=0
  gate_quit_keep_runtime "${AVIBE_GATE_QUIT_TIMEOUT_SEC}" || early_quit_rc=$?
  if [ "${early_quit_rc}" -eq 2 ]; then
    gate_emit_result "cold_quit_${delay}s_early_quit" "false" "\"accessibility_unavailable\"" "\"osascript_quit_keep_runtime\"" "accessibility permission missing; Quit (Keep Runtime) stays with the Agent"
    break
  elif [ "${early_quit_rc}" -ne 0 ]; then
    gate_emit_result "cold_quit_${delay}s_early_quit" "false" "{\"quit_rc\":${early_quit_rc},\"actual_delay_sec\":${actual_quit_sec}}" "{\"quit_rc\":0}" "early quit at +${actual_quit_sec}s (target ${delay}s) did not complete"
    break
  fi

  early_panics="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${early_err}" --field panic_count)"
  kind_after_quit="$(gate_record_field "last_committed_kind")"

  # Relaunch cleanly and verify remote instance opens.
  if ! gate_launch_and_capture "cold-relaunch-${delay}s" "${AVIBE_GATE_LAUNCH_TIMEOUT_SEC}"; then
    gate_emit_result "cold_quit_${delay}s_relaunch" "false" "\"open_failed\"" "\"launched\"" "relaunch open failed after early quit (${delay}s)"
    break
  fi
  printf '%s\n' "${GATE_LAST_ERR_RAW}" > "${AVIBE_GATE_WORK_DIR}/latest_desktop_stderr.path"

  relaunch_panics="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field panic_count)"
  relaunch_started="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field direct_session_started_count)"
  relaunch_started_sec="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field first_direct_session_started_sec)"
  relaunch_restore_errs="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field restore_errors)"
  kind_after_relaunch="$(gate_record_field "last_committed_kind")"
  app_alive="false"
  if gate_app_is_running; then
    app_alive="true"
  fi

  record_pass="false"
  if [ "${kind_before}" = "remote" ] && [ "${kind_after_quit}" = "remote" ] && [ "${kind_after_relaunch}" = "remote" ]; then
    record_pass="true"
  fi
  gate_emit_result \
    "cold_quit_${delay}s_record_remote" \
    "${record_pass}" \
    "{\"target_delay_sec\":${delay},\"actual_quit_sec\":${actual_quit_sec},\"before\":\"${kind_before}\",\"after_quit\":\"${kind_after_quit}\",\"after_relaunch\":\"${kind_after_relaunch}\"}" \
    "{\"before\":\"remote\",\"after_quit\":\"remote\",\"after_relaunch\":\"remote\"}" \
    "last_committed.kind stays remote through early quit (~${delay}s) and relaunch"

  reopen_pass="false"
  if [ "${early_panics}" = "0" ] && [ "${relaunch_panics}" = "0" ] && [ "${app_alive}" = "true" ] && [ "${relaunch_started}" -ge 1 ] && [ -z "${relaunch_restore_errs}" ]; then
    reopen_pass="true"
  fi
  gate_emit_result \
    "cold_quit_${delay}s_remote_reopens" \
    "${reopen_pass}" \
    "{\"early_panics\":${early_panics},\"relaunch_panics\":${relaunch_panics},\"app_alive\":${app_alive},\"started_count\":${relaunch_started},\"first_started_sec\":${relaunch_started_sec},\"restore_errors\":\"${relaunch_restore_errs}\"}" \
    "{\"early_panics\":0,\"relaunch_panics\":0,\"app_alive\":true,\"started_count_min\":1,\"restore_errors\":\"\"}" \
    "relaunch after early quit (~${delay}s) opens remote instance without panic or restore error"
done

gate_print_summary "check_cold_start_quit"
gate_exit_code
