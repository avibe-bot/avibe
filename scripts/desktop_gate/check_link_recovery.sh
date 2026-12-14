#!/bin/bash
# Check 5: Link recovery (#4551).
# Blocks all private-network paths on the guest for AVIBE_GATE_BLOCK_DURATION_SEC
# (default 20 s) using the runner's pfctl anchor mechanism (or custom block/lift
# commands), lifts the block, records recovery time back to the initial selected
# direct path (ipv4/ipv6) for client=desktop, and verifies native Desktop process
# and stderr stability.
# Note: WebView document no-reload and composer draft preservation stay with the
# Agent (view.reload() does not restart the native process or emit an
# unconditional log line).
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/desktop_gate/lib.sh
. "${SCRIPT_DIR}/lib.sh"

ROUNDS="${AVIBE_GATE_LINK_RECOVERY_ROUNDS}"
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
  gate_emit_result "link_recovery_setup" "false" "\"workdir_error\"" "\"writable_workdir\"" "could not create workdir"
  gate_print_summary "check_link_recovery"
  exit 1
}

DESKTOP_STDERR="${AVIBE_GATE_DESKTOP_STDERR}"
if [ -z "${DESKTOP_STDERR}" ] && [ -f "${AVIBE_GATE_WORK_DIR}/latest_desktop_stderr.path" ]; then
  DESKTOP_STDERR="$(cat "${AVIBE_GATE_WORK_DIR}/latest_desktop_stderr.path")"
fi

BLOCKED=0
lift_cleanup() {
  if [ "${BLOCKED}" -eq 1 ]; then
    gate_lift_private_paths >/dev/null 2>&1 || true
    BLOCKED=0
  fi
}
trap lift_cleanup EXIT INT TERM

if [ ! -f "${AVIBE_GATE_INSTANCE_UI_LOG}" ]; then
  gate_emit_result "link_recovery_ui_log" "false" "\"missing\"" "\"present\"" "instance vibe_ui.log not found at AVIBE_GATE_INSTANCE_UI_LOG"
  gate_print_summary "check_link_recovery"
  exit 1
fi

if [ -z "${AVIBE_GATE_NET_BLOCK_CMD}" ] && [ "${AVIBE_GATE_USE_PFCTL}" != "1" ]; then
  gate_emit_result "link_recovery_block_config" "false" "\"unconfigured\"" "\"AVIBE_GATE_NET_BLOCK_CMD or AVIBE_GATE_USE_PFCTL=1\"" "configure AVIBE_GATE_NET_BLOCK_CMD + AVIBE_GATE_NET_LIFT_CMD or AVIBE_GATE_USE_PFCTL=1"
  gate_print_summary "check_link_recovery"
  exit 1
fi

if [ -n "${AVIBE_GATE_NET_BLOCK_CMD}" ] && [ -z "${AVIBE_GATE_NET_LIFT_CMD}" ]; then
  gate_emit_result "link_recovery_lift_config" "false" "\"missing_lift_cmd\"" "\"AVIBE_GATE_NET_LIFT_CMD\"" "AVIBE_GATE_NET_LIFT_CMD must be set whenever AVIBE_GATE_NET_BLOCK_CMD is set"
  gate_print_summary "check_link_recovery"
  exit 1
fi

if [ -z "${AVIBE_GATE_NET_BLOCK_CMD}" ] && [ -n "${AVIBE_GATE_NET_LIFT_CMD}" ]; then
  gate_emit_result "link_recovery_block_config" "false" "\"missing_block_cmd\"" "\"AVIBE_GATE_NET_BLOCK_CMD\"" "set AVIBE_GATE_NET_BLOCK_CMD and AVIBE_GATE_NET_LIFT_CMD together"
  gate_print_summary "check_link_recovery"
  exit 1
fi

# The guest instance logs the family and scope, never the IP. A public peer
# sharing one of its prefixes can also have scope=local.
builtin_block_covers_path() (
  set -o pipefail
  [ "${initial_scope}" = "local" ] || return 1
  [ "${AVIBE_GATE_INSTANCE_UI_LOG}" = "${HOME}/.avibe/logs/vibe_ui.log" ] || return 1
  if [ -L "${HOME}/.avibe" ] || [ -L "${HOME}/.avibe/logs" ] || [ -L "${AVIBE_GATE_INSTANCE_UI_LOG}" ]; then
    return 1
  fi
  ifconfig -a 2>/dev/null | "${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" check-pf-prefixes "${initial_selected}"
)

stderr_line_count() {
  if [ -n "${DESKTOP_STDERR}" ] && [ -f "${DESKTOP_STDERR}" ]; then
    wc -l < "${DESKTOP_STDERR}" | tr -d ' '
  else
    printf '0'
  fi
}

round=1
while [ "${round}" -le "${ROUNDS}" ]; do
  # Wait until a direct path (ipv4 or ipv6) is currently selected.
  pre_deadline="$(gate_deadline_epoch "${AVIBE_GATE_RECOVERY_TIMEOUT_SEC}")"
  initial_selected="null"
  initial_scope="null"
  while true; do
    total_lines="$(gate_ui_log_line_count)"
    from_line=0
    if [ "${total_lines}" -gt 200 ]; then
      from_line=$((total_lines - 200))
    fi
    path_info="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-ui-log "${AVIBE_GATE_INSTANCE_UI_LOG}" --from-line "${from_line}" --client desktop --field latest_path)"
    read -r sel scope <<< "${path_info}"
    if [ "${sel}" = "ipv4" ] || [ "${sel}" = "ipv6" ]; then
      initial_selected="${sel}"
      initial_scope="${scope}"
      break
    fi
    if ! gate_float_le "$(gate_now_epoch)" "${pre_deadline}"; then
      break
    fi
    sleep 2
  done

  if [ "${initial_selected}" != "ipv4" ] && [ "${initial_selected}" != "ipv6" ]; then
    gate_emit_result \
      "link_recovery_r${round}_initial_path" \
      "false" \
      "\"${initial_selected}\"" \
      "\"ipv4|ipv6\"" \
      "direct link did not reach ipv4/ipv6 before blocking private paths"
    break
  fi

  if [ -z "${AVIBE_GATE_NET_BLOCK_CMD}" ] && ! builtin_block_covers_path; then
    gate_emit_result \
      "link_recovery_r${round}_initial_scope" \
      "false" \
      "{\"selected\":\"${initial_selected}\",\"scope\":\"${initial_scope}\"}" \
      "{\"selected\":\"ipv4|ipv6\",\"scope\":\"local\",\"private_prefixes_only\":true}" \
      "custom block commands required: set AVIBE_GATE_NET_BLOCK_CMD and AVIBE_GATE_NET_LIFT_CMD; built-in rules require the guest's default log, local scope and only covered prefixes for the selected family"
    break
  fi

  pid_before="$(gate_app_primary_pid)"
  err_mark="$(stderr_line_count)"
  log_mark="$(gate_ui_log_line_count)"
  block_epoch="$(gate_now_epoch)"

  if ! gate_block_private_paths; then
    gate_emit_result "link_recovery_r${round}_block" "false" "\"block_failed\"" "\"blocked\"" "failed to activate private-network block"
    break
  fi
  BLOCKED=1

  sleep "${AVIBE_GATE_BLOCK_DURATION_SEC}"

  lift_rc=0
  gate_lift_private_paths || lift_rc=$?
  lift_epoch="$(gate_now_epoch)"

  if [ "${lift_rc}" -ne 0 ]; then
    # Keep BLOCKED=1 so the EXIT trap retries lifting the private-network block.
    gate_emit_result "link_recovery_r${round}_lift" "false" "{\"lift_rc\":${lift_rc}}" "{\"lift_rc\":0}" "failed to lift private-network block; cleanup trap will retry"
    break
  fi
  BLOCKED=0

  rec_deadline="$(gate_deadline_epoch "${AVIBE_GATE_RECOVERY_TIMEOUT_SEC}")"
  recovered="false"
  disruption_seen="false"
  recovery_log_sec="null"
  recovery_wall_sec="null"
  while true; do
    disruption_seen="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-ui-log "${AVIBE_GATE_INSTANCE_UI_LOG}" \
      --from-line "${log_mark}" \
      --since-epoch "${block_epoch}" \
      --client desktop \
      --field disruption_seen)"
    log_sec="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-ui-log "${AVIBE_GATE_INSTANCE_UI_LOG}" \
      --from-line "${log_mark}" \
      --since-epoch "${block_epoch}" \
      --lift-epoch "${lift_epoch}" \
      --target-selected "${initial_selected}" \
      --client desktop \
      --require-disruption \
      --field first_target_elapsed_sec)"
    if [ "${disruption_seen}" = "true" ] && [ "${log_sec}" != "null" ]; then
      recovered="true"
      recovery_log_sec="${log_sec}"
      recovery_wall_sec="$(gate_float_sub "$(gate_now_epoch)" "${lift_epoch}")"
      break
    fi
    if ! gate_float_le "$(gate_now_epoch)" "${rec_deadline}"; then
      recovery_wall_sec="$(gate_float_sub "$(gate_now_epoch)" "${lift_epoch}")"
      break
    fi
    sleep 1
  done

  gate_emit_result \
    "link_recovery_r${round}_path_restored" \
    "${recovered}" \
    "{\"selected\":\"${initial_selected}\",\"scope\":\"${initial_scope}\",\"disruption_seen\":${disruption_seen},\"recovered\":${recovered},\"recovery_log_sec\":${recovery_log_sec},\"recovery_wall_sec\":${recovery_wall_sec},\"block_sec\":${AVIBE_GATE_BLOCK_DURATION_SEC}}" \
    "{\"selected\":\"${initial_selected}\",\"disruption_seen\":true,\"recovered\":true,\"max_sec\":${AVIBE_GATE_RECOVERY_TIMEOUT_SEC}}" \
    "private-network block for ${AVIBE_GATE_BLOCK_DURATION_SEC}s disrupts client=desktop path, then lift restores ${initial_selected}"

  # Verify native Desktop process continuity and captured stderr health.
  # WebView document no-reload (and composer draft preservation) cannot be
  # proved from PID/stderr alone and stays with the Agent.
  pid_after="$(gate_app_primary_pid)"
  pid_stable="false"
  if [ -n "${pid_before}" ] && [ "${pid_after}" = "${pid_before}" ]; then
    pid_stable="true"
  fi

  err_panics="0"
  err_reloads="0"
  err_ended="0"
  err_checked="false"
  if [ -n "${DESKTOP_STDERR}" ] && [ -f "${DESKTOP_STDERR}" ]; then
    err_checked="true"
    err_slice="${AVIBE_GATE_WORK_DIR}/link_recovery_r${round}_stderr.$$.log"
    tail -n +"$((err_mark + 1))" "${DESKTOP_STDERR}" > "${err_slice}" 2>/dev/null || : > "${err_slice}"
    err_panics="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${err_slice}" --field panic_count)"
    err_reloads="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${err_slice}" --field reload_signal_count)"
    err_ended="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${err_slice}" --field direct_session_ended_count)"
    rm -f "${err_slice}"
  fi

  process_stable_pass="false"
  if [ "${pid_stable}" = "true" ] && [ "${err_checked}" = "true" ] && [ "${err_panics}" = "0" ] && [ "${err_reloads}" = "0" ] && [ "${err_ended}" = "0" ]; then
    process_stable_pass="true"
  fi
  gate_emit_result \
    "link_recovery_r${round}_native_process_stable" \
    "${process_stable_pass}" \
    "{\"pid_stable\":${pid_stable},\"stderr_checked\":${err_checked},\"panic_count\":${err_panics},\"reload_signals\":${err_reloads},\"session_ended\":${err_ended}}" \
    "{\"pid_stable\":true,\"stderr_checked\":true,\"panic_count\":0,\"reload_signals\":0,\"session_ended\":0}" \
    "native Desktop PID continuity and captured stderr health during link recovery (WebView document no-reload and composer draft check stay with Agent)"

  round=$((round + 1))
done

gate_print_summary "check_link_recovery"
gate_exit_code
