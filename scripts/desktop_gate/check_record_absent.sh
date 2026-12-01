#!/bin/bash
# Check 2: Record absent.
# With the app quit and instance-client.json moved aside, launching opens this
# computer, does not crash/panic, and writes last_committed.kind = local.
# Always restores the original record afterwards.
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/desktop_gate/lib.sh
. "${SCRIPT_DIR}/lib.sh"

gate_require_guest_confirm || exit 1
gate_reset_counters
gate_ensure_workdir || {
  gate_emit_result "record_absent_setup" "false" "\"workdir_error\"" "\"writable_workdir\"" "could not create workdir"
  gate_print_summary "check_record_absent"
  exit 1
}

BACKUP_FILE="${AVIBE_GATE_WORK_DIR}/instance-client.json.backup.$$"
HAD_ORIGINAL=0
ORIGINAL_KIND="missing"
RESTORED=0

restore_record_cleanup() {
  if [ "${RESTORED}" -eq 1 ]; then
    return 0
  fi
  if [ "${HAD_ORIGINAL}" -eq 1 ] && [ -f "${BACKUP_FILE}" ]; then
    # Quit the app cleanly if Accessibility allows so it does not race the restore.
    gate_quit_keep_runtime "${AVIBE_GATE_QUIT_TIMEOUT_SEC}" >/dev/null 2>&1 || true
    mkdir -p "$(dirname "${AVIBE_GATE_RECORD_PATH}")" 2>/dev/null || true
    mv -f "${BACKUP_FILE}" "${AVIBE_GATE_RECORD_PATH}" 2>/dev/null || cp -f "${BACKUP_FILE}" "${AVIBE_GATE_RECORD_PATH}" 2>/dev/null || true
    RESTORED=1
  fi
}
trap restore_record_cleanup EXIT INT TERM

if [ ! -d "${AVIBE_GATE_APP_BUNDLE}" ]; then
  gate_emit_result "record_absent_app_bundle" "false" "\"missing\"" "\"present\"" "app bundle not found"
  gate_print_summary "check_record_absent"
  exit 1
fi

quit_rc=0
gate_quit_keep_runtime "${AVIBE_GATE_QUIT_TIMEOUT_SEC}" || quit_rc=$?
if [ "${quit_rc}" -eq 2 ]; then
  gate_emit_result "record_absent_quit_before" "false" "\"accessibility_unavailable\"" "\"osascript_quit_keep_runtime\"" "accessibility permission missing or manual mode; Quit (Keep Runtime) stays with the Agent"
  gate_print_summary "check_record_absent"
  exit 1
elif [ "${quit_rc}" -ne 0 ]; then
  gate_emit_result "record_absent_quit_before" "false" "\"timeout\"" "\"app_exited\"" "app did not exit before moving record aside"
  gate_print_summary "check_record_absent"
  exit 1
fi

if [ -f "${AVIBE_GATE_RECORD_PATH}" ]; then
  HAD_ORIGINAL=1
  ORIGINAL_KIND="$(gate_record_field "last_committed_kind")"
  if ! mv "${AVIBE_GATE_RECORD_PATH}" "${BACKUP_FILE}"; then
    gate_emit_result "record_absent_move_aside" "false" "\"move_failed\"" "\"record_absent\"" "failed to move instance-client.json aside"
    gate_print_summary "check_record_absent"
    exit 1
  fi
fi

if [ -f "${AVIBE_GATE_RECORD_PATH}" ]; then
  gate_emit_result "record_absent_precondition" "false" "\"still_present\"" "\"absent\"" "record file still exists after move"
  gate_print_summary "check_record_absent"
  exit 1
fi

if ! gate_launch_and_capture "record-absent" "${AVIBE_GATE_LAUNCH_TIMEOUT_SEC}"; then
  gate_emit_result "record_absent_launch" "false" "\"open_failed\"" "\"launched\"" "open command failed"
  gate_print_summary "check_record_absent"
  exit 1
fi

panic_count="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field panic_count)"
started_count="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-stderr "${GATE_LAST_ERR_TS}" --field direct_session_started_count)"
kind_after="$(gate_record_field "last_committed_kind")"

app_alive="false"
if gate_app_is_running; then
  app_alive="true"
fi

no_crash_pass="false"
if [ "${panic_count}" = "0" ] && [ "${app_alive}" = "true" ]; then
  no_crash_pass="true"
fi
gate_emit_result \
  "record_absent_no_crash" \
  "${no_crash_pass}" \
  "{\"panic_count\":${panic_count},\"app_alive\":${app_alive}}" \
  "{\"panic_count\":0,\"app_alive\":true}" \
  "launch with instance-client.json absent must stay alive with zero panics"

opens_local_pass="false"
if [ "${kind_after}" = "local" ] && [ "${started_count}" = "0" ]; then
  opens_local_pass="true"
fi
gate_emit_result \
  "record_absent_opens_local" \
  "${opens_local_pass}" \
  "{\"last_committed_kind\":\"${kind_after}\",\"direct_session_started_count\":${started_count}}" \
  "{\"last_committed_kind\":\"local\",\"direct_session_started_count\":0}" \
  "launch with record absent opens this computer and writes last_committed.kind=local"

# Explicitly quit and restore the original record, then verify restoration.
restore_quit_rc=0
gate_quit_keep_runtime "${AVIBE_GATE_QUIT_TIMEOUT_SEC}" || restore_quit_rc=$?
if [ "${HAD_ORIGINAL}" -eq 1 ]; then
  if [ "${restore_quit_rc}" -eq 0 ] && mv -f "${BACKUP_FILE}" "${AVIBE_GATE_RECORD_PATH}"; then
    RESTORED=1
    restored_kind="$(gate_record_field "last_committed_kind")"
    restore_pass="false"
    if [ "${restored_kind}" = "${ORIGINAL_KIND}" ]; then
      restore_pass="true"
    fi
    gate_emit_result \
      "record_absent_restored" \
      "${restore_pass}" \
      "{\"restored_kind\":\"${restored_kind}\"}" \
      "{\"restored_kind\":\"${ORIGINAL_KIND}\"}" \
      "original instance-client.json restored after record-absent launch"
  else
    gate_emit_result \
      "record_absent_restored" \
      "false" \
      "{\"quit_rc\":${restore_quit_rc}}" \
      "{\"restored_kind\":\"${ORIGINAL_KIND}\"}" \
      "could not cleanly quit and restore original instance-client.json"
  fi
else
  RESTORED=1
  gate_emit_result \
    "record_absent_restored" \
    "true" \
    "{\"had_original\":false}" \
    "{\"had_original\":false}" \
    "no original record existed prior to check"
fi

gate_print_summary "check_record_absent"
gate_exit_code
