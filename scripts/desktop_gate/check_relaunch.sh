#!/bin/bash
# Check 1: Relaunch after Quit (Keep Runtime), 3 times (configurable).
# Verifies: remote instance reopens, no panic in stderr, last_committed.kind
# stays remote before and after, and "desktop direct: a session started"
# appears within AVIBE_GATE_DIRECT_START_MAX_SEC (default 10 s).
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/desktop_gate/lib.sh
. "${SCRIPT_DIR}/lib.sh"

ROUNDS="${AVIBE_GATE_RELAUNCH_ROUNDS}"
while [ $# -gt 0 ]; do
  case "$1" in
    --rounds)
      if [ $# -lt 2 ] || [ -z "${2:-}" ]; then
        printf 'Missing value for %s\n' "$1" >&2
        exit 2
      fi
      ROUNDS="$2"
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
  gate_emit_result "relaunch_setup" "false" "\"workdir_error\"" "\"writable_workdir\"" "could not create workdir"
  gate_print_summary "check_relaunch"
  exit 1
}

if [ ! -d "${AVIBE_GATE_APP_BUNDLE}" ]; then
  gate_emit_result "relaunch_app_bundle" "false" "\"missing\"" "\"present\"" "app bundle not found"
  gate_print_summary "check_relaunch"
  exit 1
fi

initial_kind="$(gate_record_field "last_committed_kind")"
if [ "${initial_kind}" != "remote" ]; then
  gate_emit_result "relaunch_precondition_remote" "false" "\"${initial_kind}\"" "\"remote\"" "instance-client.json must remember a remote instance before relaunch test"
  gate_print_summary "check_relaunch"
  exit 1
fi

round=1
while [ "${round}" -le "${ROUNDS}" ]; do
  quit_rc=0
  gate_quit_keep_runtime "${AVIBE_GATE_QUIT_TIMEOUT_SEC}" || quit_rc=$?
  if [ "${quit_rc}" -eq 2 ]; then
    gate_emit_result "relaunch_r${round}_quit_keep_runtime" "false" "\"accessibility_unavailable\"" "\"osascript_quit_keep_runtime\"" "accessibility permission missing or manual mode; Quit (Keep Runtime) dialog stays with the Agent"
    break
  elif [ "${quit_rc}" -ne 0 ]; then
    gate_emit_result "relaunch_r${round}_quit_keep_runtime" "false" "\"timeout\"" "\"app_exited\"" "app did not exit within ${AVIBE_GATE_QUIT_TIMEOUT_SEC}s after Quit (Keep Runtime)"
    break
  fi

  kind_before="$(gate_record_field "last_committed_kind")"

  if ! gate_launch_and_capture "relaunch-r${round}" "${AVIBE_GATE_LAUNCH_TIMEOUT_SEC}"; then
    gate_emit_result "relaunch_r${round}_launch" "false" "\"open_failed\"" "\"launched\"" "open command failed"
    break
  fi

  printf '%s\n' "${GATE_LAST_ERR_RAW}" > "${AVIBE_GATE_WORK_DIR}/latest_desktop_stderr.path"

  panic_count="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field panic_count)"
  started_count="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field direct_session_started_count)"
  started_sec="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field first_direct_session_started_sec)"
  restore_errors="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field restore_errors)"
  kind_after="$(gate_record_field "last_committed_kind")"

  app_alive="false"
  if gate_app_is_running; then
    app_alive="true"
  fi

  # 1. Record kind remote before and after.
  kind_pass="false"
  if [ "${kind_before}" = "remote" ] && [ "${kind_after}" = "remote" ]; then
    kind_pass="true"
  fi
  gate_emit_result \
    "relaunch_r${round}_record_kind" \
    "${kind_pass}" \
    "{\"before\":\"${kind_before}\",\"after\":\"${kind_after}\"}" \
    "{\"before\":\"remote\",\"after\":\"remote\"}" \
    "instance-client.json last_committed.kind before and after relaunch round ${round}"

  # 2. No panic in stderr and app alive.
  no_panic_pass="false"
  if [ "${panic_count}" = "0" ] && [ "${app_alive}" = "true" ]; then
    no_panic_pass="true"
  fi
  gate_emit_result \
    "relaunch_r${round}_no_panic_alive" \
    "${no_panic_pass}" \
    "{\"panic_count\":${panic_count},\"app_alive\":${app_alive}}" \
    "{\"panic_count\":0,\"app_alive\":true}" \
    "Desktop stderr panic count and live process check for round ${round}"

  # 3. Remote instance reopened: "desktop direct: a session started" within 10 s and no restore error.
  started_pass="false"
  if [ "${started_count}" -ge 1 ] && [ "${started_sec}" != "null" ] && [ -z "${restore_errors}" ]; then
    if gate_float_le "${started_sec}" "${AVIBE_GATE_DIRECT_START_MAX_SEC}"; then
      started_pass="true"
    fi
  fi
  started_sec_json="${started_sec:-null}"
  if [ -z "${started_sec_json}" ]; then
    started_sec_json="null"
  fi
  gate_emit_result \
    "relaunch_r${round}_remote_session_started" \
    "${started_pass}" \
    "{\"started_count\":${started_count},\"first_started_sec\":${started_sec_json},\"restore_errors\":\"${restore_errors}\"}" \
    "{\"started_count_min\":1,\"max_sec\":${AVIBE_GATE_DIRECT_START_MAX_SEC},\"restore_errors\":\"\"}" \
    "timestamped stderr check for 'desktop direct: a session started' within ${AVIBE_GATE_DIRECT_START_MAX_SEC}s"

  round=$((round + 1))
done

gate_print_summary "check_relaunch"
gate_exit_code
