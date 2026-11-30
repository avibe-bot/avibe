#!/bin/bash
# Check 3: #4496 steps.
# Phase A (--phase unreachable, default):
#   1. Stop the guest instance -> relaunch Desktop -> falls back to this computer
#      while last_committed.kind stays remote (and no panic).
#   2. Start the guest instance -> relaunch Desktop -> remote instance reopens
#      by itself ("desktop direct: a session started").
# Phase B (--phase local-relaunch, run after Agent clicks "This computer" from the list):
#   Verifies last_committed.kind is local, relaunches, and confirms it stays local.
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/desktop_gate/lib.sh
. "${SCRIPT_DIR}/lib.sh"

PHASE="unreachable"
while [ $# -gt 0 ]; do
  case "$1" in
    --phase)
      if [ $# -lt 2 ] || [ -z "${2:-}" ]; then
        printf 'Missing value for %s\n' "$1" >&2
        exit 2
      fi
      PHASE="$2"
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
  gate_emit_result "4496_setup" "false" "\"workdir_error\"" "\"writable_workdir\"" "could not create workdir"
  gate_print_summary "check_4496_unreachable"
  exit 1
}

if [ ! -d "${AVIBE_GATE_APP_BUNDLE}" ]; then
  gate_emit_result "4496_app_bundle" "false" "\"missing\"" "\"present\"" "app bundle not found"
  gate_print_summary "check_4496_unreachable"
  exit 1
fi

INSTANCE_STOPPED=0
restore_instance_cleanup() {
  if [ "${INSTANCE_STOPPED}" -eq 1 ]; then
    gate_vibe_cmd start --no-open-browser >/dev/null 2>&1 || true
    gate_wait_instance_reachable "${AVIBE_GATE_INSTANCE_TIMEOUT_SEC}" >/dev/null 2>&1 || true
    INSTANCE_STOPPED=0
  fi
}
trap restore_instance_cleanup EXIT INT TERM

if [ "${PHASE}" = "local-relaunch" ]; then
  kind_before="$(gate_record_field "last_committed_kind")"
  before_pass="false"
  if [ "${kind_before}" = "local" ]; then
    before_pass="true"
  fi
  gate_emit_result \
    "4496_local_list_click_record" \
    "${before_pass}" \
    "\"${kind_before}\"" \
    "\"local\"" \
    "last_committed.kind after Agent clicked 'This computer' in the instance list"

  if [ "${before_pass}" = "true" ]; then
    quit_rc=0
    gate_quit_keep_runtime "${AVIBE_GATE_QUIT_TIMEOUT_SEC}" || quit_rc=$?
    if [ "${quit_rc}" -eq 2 ]; then
      gate_emit_result "4496_local_relaunch_quit" "false" "\"accessibility_unavailable\"" "\"osascript_quit_keep_runtime\"" "accessibility permission missing; Quit (Keep Runtime) stays with the Agent"
    elif [ "${quit_rc}" -ne 0 ]; then
      gate_emit_result "4496_local_relaunch_quit" "false" "\"timeout\"" "\"app_exited\"" "app did not exit within ${AVIBE_GATE_QUIT_TIMEOUT_SEC}s"
    elif gate_launch_and_capture "4496-local-relaunch" "${AVIBE_GATE_LAUNCH_TIMEOUT_SEC}"; then
      panic_count="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field panic_count)"
      started_count="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field direct_session_started_count)"
      kind_after="$(gate_record_field "last_committed_kind")"
      app_alive="false"
      if gate_app_is_running; then
        app_alive="true"
      fi

      stay_pass="false"
      if [ "${kind_after}" = "local" ] && [ "${started_count}" = "0" ] && [ "${panic_count}" = "0" ] && [ "${app_alive}" = "true" ]; then
        stay_pass="true"
      fi
      gate_emit_result \
        "4496_local_relaunch_stays_local" \
        "${stay_pass}" \
        "{\"last_committed_kind\":\"${kind_after}\",\"direct_session_started_count\":${started_count},\"panic_count\":${panic_count},\"app_alive\":${app_alive}}" \
        "{\"last_committed_kind\":\"local\",\"direct_session_started_count\":0,\"panic_count\":0,\"app_alive\":true}" \
        "relaunch after selecting 'This computer' stays local without starting a remote direct session"
    else
      gate_emit_result "4496_local_relaunch_open" "false" "\"open_failed\"" "\"launched\"" "open command failed"
    fi
  fi

  gate_print_summary "check_4496_unreachable(local-relaunch)"
  gate_exit_code
  exit $?
fi

if [ "${PHASE}" != "unreachable" ]; then
  gate_emit_result "4496_invalid_phase" "false" "\"${PHASE}\"" "\"unreachable|local-relaunch\"" "unknown --phase argument"
  gate_print_summary "check_4496_unreachable"
  exit 1
fi

initial_kind="$(gate_record_field "last_committed_kind")"
if [ "${initial_kind}" != "remote" ]; then
  gate_emit_result "4496_precondition_remote" "false" "\"${initial_kind}\"" "\"remote\"" "instance-client.json must remember a remote instance before #4496 check"
  gate_print_summary "check_4496_unreachable"
  exit 1
fi

# Step 1: Stop guest instance and wait until unreachable.
if ! gate_vibe_cmd stop >/dev/null 2>&1; then
  gate_emit_result "4496_instance_stop_cmd" "false" "\"stop_failed\"" "\"stopped\"" "vibe stop command failed (check AVIBE_GATE_INSTANCE_ENV and AVIBE_GATE_VIBE_BIN)"
  gate_print_summary "check_4496_unreachable"
  exit 1
fi
INSTANCE_STOPPED=1
if ! gate_wait_instance_unreachable "${AVIBE_GATE_INSTANCE_TIMEOUT_SEC}"; then
  gate_emit_result "4496_instance_stopped" "false" "\"still_reachable\"" "\"unreachable\"" "guest instance remained reachable after vibe stop"
  gate_print_summary "check_4496_unreachable"
  exit 1
fi

quit_rc=0
gate_quit_keep_runtime "${AVIBE_GATE_QUIT_TIMEOUT_SEC}" || quit_rc=$?
if [ "${quit_rc}" -eq 2 ]; then
  gate_emit_result "4496_unreachable_quit" "false" "\"accessibility_unavailable\"" "\"osascript_quit_keep_runtime\"" "accessibility permission missing; Quit (Keep Runtime) stays with the Agent"
  gate_print_summary "check_4496_unreachable"
  exit 1
elif [ "${quit_rc}" -ne 0 ]; then
  gate_emit_result "4496_unreachable_quit" "false" "\"timeout\"" "\"app_exited\"" "app did not exit before unreachable relaunch"
  gate_print_summary "check_4496_unreachable"
  exit 1
fi

if ! gate_launch_and_capture "4496-unreachable" "${AVIBE_GATE_LAUNCH_TIMEOUT_SEC}"; then
  gate_emit_result "4496_unreachable_launch" "false" "\"open_failed\"" "\"launched\"" "open command failed during unreachable phase"
  gate_print_summary "check_4496_unreachable"
  exit 1
fi

unreach_panics="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field panic_count)"
unreach_started="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field direct_session_started_count)"
unreach_restore_errs="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field restore_errors)"
unreach_kind="$(gate_record_field "last_committed_kind")"
unreach_alive="false"
if gate_app_is_running; then
  unreach_alive="true"
fi

unreach_pass="false"
if [ "${unreach_panics}" = "0" ] && [ "${unreach_alive}" = "true" ] && [ "${unreach_started}" = "0" ] && [ "${unreach_kind}" = "remote" ] && [ -n "${unreach_restore_errs}" ]; then
  unreach_pass="true"
fi
gate_emit_result \
  "4496_unreachable_fallback_keeps_remote" \
  "${unreach_pass}" \
  "{\"last_committed_kind\":\"${unreach_kind}\",\"direct_session_started_count\":${unreach_started},\"restore_errors\":\"${unreach_restore_errs}\",\"panic_count\":${unreach_panics},\"app_alive\":${unreach_alive}}" \
  "{\"last_committed_kind\":\"remote\",\"direct_session_started_count\":0,\"restore_errors\":\"non_empty\",\"panic_count\":0,\"app_alive\":true}" \
  "unreachable instance falls back to this computer while keeping last_committed.kind=remote"

# Step 2: Start guest instance again and wait until reachable.
gate_vibe_cmd start --no-open-browser >/dev/null 2>&1 || true
if ! gate_wait_instance_reachable "${AVIBE_GATE_INSTANCE_TIMEOUT_SEC}"; then
  gate_emit_result "4496_instance_restarted" "false" "\"unreachable\"" "\"reachable\"" "guest instance did not become reachable after vibe start"
  gate_print_summary "check_4496_unreachable"
  exit 1
fi
INSTANCE_STOPPED=0

quit_rc=0
gate_quit_keep_runtime "${AVIBE_GATE_QUIT_TIMEOUT_SEC}" || quit_rc=$?
if [ "${quit_rc}" -ne 0 ]; then
  gate_emit_result "4496_recovered_quit" "false" "{\"quit_rc\":${quit_rc}}" "{\"quit_rc\":0}" "app did not quit cleanly before recovered relaunch"
  gate_print_summary "check_4496_unreachable"
  exit 1
fi

if ! gate_launch_and_capture "4496-recovered" "${AVIBE_GATE_LAUNCH_TIMEOUT_SEC}"; then
  gate_emit_result "4496_recovered_launch" "false" "\"open_failed\"" "\"launched\"" "open command failed during recovered phase"
  gate_print_summary "check_4496_unreachable"
  exit 1
fi
printf '%s\n' "${GATE_LAST_ERR_RAW}" > "${AVIBE_GATE_WORK_DIR}/latest_desktop_stderr.path"

rec_panics="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field panic_count)"
rec_started="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field direct_session_started_count)"
rec_started_sec="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field first_direct_session_started_sec)"
rec_restore_errs="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field restore_errors)"
rec_kind="$(gate_record_field "last_committed_kind")"
rec_alive="false"
if gate_app_is_running; then
  rec_alive="true"
fi

rec_pass="false"
if [ "${rec_panics}" = "0" ] && [ "${rec_alive}" = "true" ] && [ "${rec_started}" -ge 1 ] && [ "${rec_kind}" = "remote" ] && [ -z "${rec_restore_errs}" ]; then
  rec_pass="true"
fi
gate_emit_result \
  "4496_reachable_reopens_remote" \
  "${rec_pass}" \
  "{\"last_committed_kind\":\"${rec_kind}\",\"direct_session_started_count\":${rec_started},\"first_started_sec\":${rec_started_sec},\"restore_errors\":\"${rec_restore_errs}\",\"panic_count\":${rec_panics},\"app_alive\":${rec_alive}}" \
  "{\"last_committed_kind\":\"remote\",\"direct_session_started_count_min\":1,\"restore_errors\":\"\",\"panic_count\":0,\"app_alive\":true}" \
  "once instance is reachable again, relaunch reopens remote instance automatically"

gate_print_summary "check_4496_unreachable"
gate_exit_code
