#!/bin/bash
# Orchestrator for the automated fixed Desktop release gate checks inside the
# macOS guest.
#
# Default checks (no mid-run manual clicks required):
#   relaunch, record_absent, 4496_unreachable, direct_toggle,
#   link_recovery, cold_start_quit, account_signed_in
#
# Optional post-Agent verifiers (run via --only or --include after the Agent
# performs the corresponding UI click):
#   4496_local_relaunch, account_signed_out, self_update
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/desktop_gate/lib.sh
. "${SCRIPT_DIR}/lib.sh"

DEFAULT_CHECKS="relaunch record_absent 4496_unreachable direct_toggle link_recovery cold_start_quit account_signed_in"
ALL_CHECKS="${DEFAULT_CHECKS} 4496_local_relaunch account_signed_out self_update"

ONLY_CSV=""
SKIP_CSV=""
INCLUDE_CSV=""
LIST_ONLY=0

usage() {
  cat <<'EOF'
Usage: run_all.sh [--list] [--only <csv>] [--skip <csv>] [--include <csv>]

Default suite:
  relaunch, record_absent, 4496_unreachable, direct_toggle,
  link_recovery, cold_start_quit, account_signed_in

Post-Agent verifiers (use --only or --include):
  4496_local_relaunch, account_signed_out, self_update
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --list)
      LIST_ONLY=1
      shift
      ;;
    --only)
      if [ $# -lt 2 ] || [ -z "${2:-}" ]; then
        printf 'Missing value for %s\n' "$1" >&2
        usage >&2
        exit 2
      fi
      ONLY_CSV="$2"
      shift 2
      ;;
    --skip)
      if [ $# -lt 2 ] || [ -z "${2:-}" ]; then
        printf 'Missing value for %s\n' "$1" >&2
        usage >&2
        exit 2
      fi
      SKIP_CSV="$2"
      shift 2
      ;;
    --include)
      if [ $# -lt 2 ] || [ -z "${2:-}" ]; then
        printf 'Missing value for %s\n' "$1" >&2
        usage >&2
        exit 2
      fi
      INCLUDE_CSV="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      printf 'Unknown argument: %s\n' "$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [ "${LIST_ONLY}" -eq 1 ]; then
  for name in ${ALL_CHECKS}; do
    printf '%s\n' "${name}"
  done
  exit 0
fi

gate_require_guest_confirm || exit 1

csv_contains() {
  local csv="$1"
  local needle="$2"
  case ",${csv}," in
    *",${needle},"*) return 0 ;;
    *) return 1 ;;
  esac
}

is_known_check() {
  local needle="$1"
  local item
  for item in ${ALL_CHECKS}; do
    if [ "${item}" = "${needle}" ]; then
      return 0
    fi
  done
  return 1
}

run_one_check() {
  local name="$1"
  case "${name}" in
    relaunch)
      bash "${SCRIPT_DIR}/check_relaunch.sh"
      ;;
    record_absent)
      bash "${SCRIPT_DIR}/check_record_absent.sh"
      ;;
    4496_unreachable)
      bash "${SCRIPT_DIR}/check_4496_unreachable.sh" --phase unreachable
      ;;
    4496_local_relaunch)
      bash "${SCRIPT_DIR}/check_4496_unreachable.sh" --phase local-relaunch
      ;;
    direct_toggle)
      bash "${SCRIPT_DIR}/check_direct_toggle.sh"
      ;;
    link_recovery)
      bash "${SCRIPT_DIR}/check_link_recovery.sh"
      ;;
    cold_start_quit)
      bash "${SCRIPT_DIR}/check_cold_start_quit.sh"
      ;;
    account_signed_in)
      bash "${SCRIPT_DIR}/check_account_record.sh" --expect signed-in
      ;;
    account_signed_out)
      bash "${SCRIPT_DIR}/check_account_record.sh" --expect signed-out
      ;;
    self_update)
      bash "${SCRIPT_DIR}/check_self_update.sh"
      ;;
    *)
      printf 'Unknown check: %s\n' "${name}" >&2
      return 2
      ;;
  esac
}

SELECTED=""
if [ -n "${ONLY_CSV}" ]; then
  OLD_IFS="${IFS}"
  IFS=","
  for item in ${ONLY_CSV}; do
    IFS="${OLD_IFS}"
    if [ -n "${item}" ]; then
      if ! is_known_check "${item}"; then
        printf 'Unknown check in --only: %s\n' "${item}" >&2
        exit 2
      fi
      SELECTED="${SELECTED} ${item}"
    fi
    IFS=","
  done
  IFS="${OLD_IFS}"
else
  SELECTED="${DEFAULT_CHECKS}"
  if [ -n "${INCLUDE_CSV}" ]; then
    OLD_IFS="${IFS}"
    IFS=","
    for item in ${INCLUDE_CSV}; do
      IFS="${OLD_IFS}"
      if [ -n "${item}" ]; then
        if ! is_known_check "${item}"; then
          printf 'Unknown check in --include: %s\n' "${item}" >&2
          exit 2
        fi
        case " ${SELECTED} " in
          *" ${item} "*) ;;
          *) SELECTED="${SELECTED} ${item}" ;;
        esac
      fi
      IFS=","
    done
    IFS="${OLD_IFS}"
  fi
fi

TOTAL_SCRIPTS=0
PASSED_SCRIPTS=0
FAILED_SCRIPTS=0
FAILED_SCRIPT_NAMES=""

for name in ${SELECTED}; do
  if [ -n "${SKIP_CSV}" ] && csv_contains "${SKIP_CSV}" "${name}"; then
    continue
  fi
  TOTAL_SCRIPTS=$((TOTAL_SCRIPTS + 1))
  rc=0
  run_one_check "${name}" || rc=$?
  if [ "${rc}" -eq 0 ]; then
    PASSED_SCRIPTS=$((PASSED_SCRIPTS + 1))
  else
    FAILED_SCRIPTS=$((FAILED_SCRIPTS + 1))
    if [ -z "${FAILED_SCRIPT_NAMES}" ]; then
      FAILED_SCRIPT_NAMES="${name}"
    else
      FAILED_SCRIPT_NAMES="${FAILED_SCRIPT_NAMES}, ${name}"
    fi
  fi
done

if [ "${TOTAL_SCRIPTS}" -eq 0 ]; then
  printf 'SUMMARY run_all: 0/0 scripts ran (FAIL)\n'
  exit 1
elif [ "${FAILED_SCRIPTS}" -eq 0 ]; then
  printf 'SUMMARY run_all: %d/%d scripts passed\n' "${PASSED_SCRIPTS}" "${TOTAL_SCRIPTS}"
  exit 0
else
  printf 'SUMMARY run_all: %d/%d scripts passed (%d failed: %s)\n' \
    "${PASSED_SCRIPTS}" "${TOTAL_SCRIPTS}" "${FAILED_SCRIPTS}" "${FAILED_SCRIPT_NAMES}"
  exit 1
fi
