#!/bin/bash
# Check 4: Direct on/off (#4524).
# Uses `vibe remote direct off|on|status` on the guest instance, times how long
# CLI status takes to change (disabled -> running) and how long the logs show
# the Desktop path moving to tunnel then back to direct (ipv4/ipv6).
# Always restores direct to its initial state on exit.
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/desktop_gate/lib.sh
. "${SCRIPT_DIR}/lib.sh"

gate_require_guest_confirm || exit 1
gate_reset_counters
gate_ensure_workdir || {
  gate_emit_result "direct_toggle_setup" "false" "\"workdir_error\"" "\"writable_workdir\"" "could not create workdir"
  gate_print_summary "check_direct_toggle"
  exit 1
}

DESKTOP_STDERR="${AVIBE_GATE_DESKTOP_STDERR}"
if [ -z "${DESKTOP_STDERR}" ] && [ -f "${AVIBE_GATE_WORK_DIR}/latest_desktop_stderr.path" ]; then
  DESKTOP_STDERR="$(cat "${AVIBE_GATE_WORK_DIR}/latest_desktop_stderr.path")"
fi

if [ ! -f "${AVIBE_GATE_INSTANCE_UI_LOG}" ]; then
  gate_emit_result "direct_toggle_ui_log" "false" "\"missing\"" "\"present\"" "instance vibe_ui.log not found at AVIBE_GATE_INSTANCE_UI_LOG"
  gate_print_summary "check_direct_toggle"
  exit 1
fi

read_direct_state() {
  local raw
  raw="$(gate_vibe_cmd remote direct status 2>&1 || true)"
  printf '%s\n' "${raw}" | "${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-direct-status - --field state
}

INITIAL_STATE="$(read_direct_state)"
if [ "${INITIAL_STATE}" != "running" ]; then
  gate_emit_result "direct_toggle_precondition_running" "false" "\"${INITIAL_STATE}\"" "\"running\"" "vibe remote direct status must be running before direct on/off test"
  gate_print_summary "check_direct_toggle"
  exit 1
fi

RESTORE_NEEDED=0
restore_direct_cleanup() {
  if [ "${RESTORE_NEEDED}" -eq 1 ]; then
    gate_vibe_cmd remote direct on >/dev/null 2>&1 || true
    RESTORE_NEEDED=0
  fi
}
trap restore_direct_cleanup EXIT INT TERM

poll_direct_state() {
  local want="$1"
  local t_start="$2"
  local timeout_sec="$3"
  local deadline
  deadline="$(gate_deadline_epoch "${timeout_sec}")"
  local last_state="null"
  while true; do
    last_state="$(read_direct_state)"
    if [ "${last_state}" = "${want}" ]; then
      printf '%s %s\n' "${last_state}" "$(gate_float_sub "$(gate_now_epoch)" "${t_start}")"
      return 0
    fi
    if ! gate_float_le "$(gate_now_epoch)" "${deadline}"; then
      printf '%s %s\n' "${last_state}" "$(gate_float_sub "$(gate_now_epoch)" "${t_start}")"
      return 1
    fi
    sleep 0.5
  done
}

stderr_line_count() {
  if [ -n "${DESKTOP_STDERR}" ] && [ -f "${DESKTOP_STDERR}" ]; then
    wc -l < "${DESKTOP_STDERR}" | tr -d ' '
  else
    printf '0'
  fi
}

stderr_ended_since() {
  local start_line="$1"
  if [ -n "${DESKTOP_STDERR}" ] && [ -f "${DESKTOP_STDERR}" ]; then
    local tmp="${AVIBE_GATE_WORK_DIR}/direct_stderr_slice.$$.log"
    tail -n +"$((start_line + 1))" "${DESKTOP_STDERR}" > "${tmp}" 2>/dev/null || : > "${tmp}"
    local cnt
    cnt="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${tmp}" --field direct_session_ended_count)"
    rm -f "${tmp}"
    printf '%s' "${cnt}"
  else
    printf '0'
  fi
}

# --- Phase 1: Turn direct OFF ---
mark_off_ui="$(gate_ui_log_line_count)"
mark_off_err="$(stderr_line_count)"
t0_off="$(gate_now_epoch)"
RESTORE_NEEDED=1
gate_vibe_cmd remote direct off >/dev/null 2>&1 || true

off_status_out=""
off_status_rc=0
off_status_out="$(poll_direct_state "disabled" "${t0_off}" "${AVIBE_GATE_DIRECT_TOGGLE_TIMEOUT_SEC}")" || off_status_rc=$?
off_state="$(printf '%s' "${off_status_out}" | awk '{print $1}')"
off_status_sec="$(printf '%s' "${off_status_out}" | awk '{print $2}')"

off_status_pass="false"
if [ "${off_status_rc}" -eq 0 ] && [ "${off_state}" = "disabled" ]; then
  off_status_pass="true"
fi
gate_emit_result \
  "direct_off_status" \
  "${off_status_pass}" \
  "{\"state\":\"${off_state}\",\"elapsed_sec\":${off_status_sec}}" \
  "{\"state\":\"disabled\",\"max_sec\":${AVIBE_GATE_DIRECT_TOGGLE_TIMEOUT_SEC}}" \
  "vibe remote direct off -> vibe remote direct status state transition"

# Poll logs for Desktop moving to tunnel (vibe_ui.log close/refused/path=none or Desktop stderr session ended).
deadline_off="$(gate_deadline_epoch "${AVIBE_GATE_DIRECT_TOGGLE_TIMEOUT_SEC}")"
tunnel_seen="false"
tunnel_source="none"
tunnel_sec="null"
while true; do
  ui_tunnel="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-ui-log "${AVIBE_GATE_INSTANCE_UI_LOG}" --from-line "${mark_off_ui}" --since-epoch "${t0_off}" --client desktop --field tunnel_fallback_seen)"
  if [ "${ui_tunnel}" = "true" ]; then
    tunnel_seen="true"
    tunnel_source="vibe_ui_log"
    tunnel_sec="$(gate_float_sub "$(gate_now_epoch)" "${t0_off}")"
    break
  fi
  err_ended="$(stderr_ended_since "${mark_off_err}")"
  if [ "${err_ended:-0}" -ge 1 ]; then
    tunnel_seen="true"
    tunnel_source="desktop_stderr"
    tunnel_sec="$(gate_float_sub "$(gate_now_epoch)" "${t0_off}")"
    break
  fi
  if ! gate_float_le "$(gate_now_epoch)" "${deadline_off}"; then
    tunnel_sec="$(gate_float_sub "$(gate_now_epoch)" "${t0_off}")"
    break
  fi
  sleep 1
done

gate_emit_result \
  "direct_off_path_tunnel" \
  "${tunnel_seen}" \
  "{\"tunnel_seen\":${tunnel_seen},\"source\":\"${tunnel_source}\",\"elapsed_sec\":${tunnel_sec}}" \
  "{\"tunnel_seen\":true,\"max_sec\":${AVIBE_GATE_DIRECT_TOGGLE_TIMEOUT_SEC}}" \
  "log signal confirming Desktop path fell back to tunnel after direct off"

# --- Phase 2: Turn direct ON ---
mark_on_ui="$(gate_ui_log_line_count)"
t0_on="$(gate_now_epoch)"
gate_vibe_cmd remote direct on >/dev/null 2>&1 || true

on_status_out=""
on_status_rc=0
on_status_out="$(poll_direct_state "running" "${t0_on}" "${AVIBE_GATE_DIRECT_TOGGLE_TIMEOUT_SEC}")" || on_status_rc=$?
on_state="$(printf '%s' "${on_status_out}" | awk '{print $1}')"
on_status_sec="$(printf '%s' "${on_status_out}" | awk '{print $2}')"

on_status_pass="false"
if [ "${on_status_rc}" -eq 0 ] && [ "${on_state}" = "running" ]; then
  on_status_pass="true"
  if [ "${INITIAL_STATE}" != "disabled" ]; then
    RESTORE_NEEDED=0
  fi
fi
gate_emit_result \
  "direct_on_status" \
  "${on_status_pass}" \
  "{\"state\":\"${on_state}\",\"elapsed_sec\":${on_status_sec}}" \
  "{\"state\":\"running\",\"max_sec\":${AVIBE_GATE_DIRECT_TOGGLE_TIMEOUT_SEC}}" \
  "vibe remote direct on -> vibe remote direct status state transition"

# Poll vibe_ui.log for direct path selection (ipv4 or ipv6) after direct on.
deadline_on="$(gate_deadline_epoch "${AVIBE_GATE_DIRECT_TOGGLE_TIMEOUT_SEC}")"
direct_seen="false"
direct_selected="null"
direct_sec="null"
while true; do
  sel="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-ui-log "${AVIBE_GATE_INSTANCE_UI_LOG}" --from-line "${mark_on_ui}" --since-epoch "${t0_on}" --client desktop --field latest_direct_selected)"
  if [ "${sel}" = "ipv4" ] || [ "${sel}" = "ipv6" ]; then
    direct_seen="true"
    direct_selected="${sel}"
    direct_sec="$(gate_float_sub "$(gate_now_epoch)" "${t0_on}")"
    break
  fi
  if ! gate_float_le "$(gate_now_epoch)" "${deadline_on}"; then
    direct_sec="$(gate_float_sub "$(gate_now_epoch)" "${t0_on}")"
    break
  fi
  sleep 1
done

gate_emit_result \
  "direct_on_path_direct" \
  "${direct_seen}" \
  "{\"direct_seen\":${direct_seen},\"selected\":\"${direct_selected}\",\"elapsed_sec\":${direct_sec}}" \
  "{\"direct_seen\":true,\"selected\":\"ipv4|ipv6\",\"max_sec\":${AVIBE_GATE_DIRECT_TOGGLE_TIMEOUT_SEC}}" \
  "vibe_ui.log confirming Desktop path returned to direct (ipv4/ipv6) after direct on"

gate_print_summary "check_direct_toggle"
gate_exit_code
