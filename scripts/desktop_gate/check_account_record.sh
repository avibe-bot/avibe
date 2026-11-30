#!/bin/bash
# Check 7: Sign-in and sign-out read-only record verification.
# Strictly read-only on instance-client.json; never prints raw account_id,
# profile_id, or credentials. Email-code entry and sign-out clicks stay with
# the Agent.
# Usage:
#   check_account_record.sh --expect signed-in [--expect-kind remote|local] [--record <path>]
#   check_account_record.sh --expect signed-out [--record <path>]
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/desktop_gate/lib.sh
. "${SCRIPT_DIR}/lib.sh"

EXPECT_MODE=""
EXPECT_KIND=""
RECORD_PATH="${AVIBE_GATE_RECORD_PATH}"

while [ $# -gt 0 ]; do
  case "$1" in
    --expect)
      if [ $# -lt 2 ] || [ -z "${2:-}" ]; then
        printf 'Missing value for %s\n' "$1" >&2
        exit 2
      fi
      EXPECT_MODE="$2"
      shift 2
      ;;
    --expect-kind)
      if [ $# -lt 2 ] || [ -z "${2:-}" ]; then
        printf 'Missing value for %s\n' "$1" >&2
        exit 2
      fi
      EXPECT_KIND="$2"
      shift 2
      ;;
    --record)
      if [ $# -lt 2 ] || [ -z "${2:-}" ]; then
        printf 'Missing value for %s\n' "$1" >&2
        exit 2
      fi
      RECORD_PATH="$2"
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

if [ "${EXPECT_MODE}" != "signed-in" ] && [ "${EXPECT_MODE}" != "signed-out" ]; then
  gate_emit_result "account_record_args" "false" "\"${EXPECT_MODE}\"" "\"signed-in|signed-out\"" "pass --expect signed-in or --expect signed-out"
  gate_print_summary "check_account_record"
  exit 1
fi

exists="$(gate_record_field "exists" "${RECORD_PATH}")"
valid="$(gate_record_field "valid" "${RECORD_PATH}")"
schema_ver="$(gate_record_field "schema_version" "${RECORD_PATH}")"
kind="$(gate_record_field "last_committed_kind" "${RECORD_PATH}")"
key_present="$(gate_record_field "account_id_key_present" "${RECORD_PATH}")"
account_state="$(gate_record_field "account_id_state" "${RECORD_PATH}")"
signed_in="$(gate_record_field "signed_in" "${RECORD_PATH}")"
signed_out="$(gate_record_field "signed_out" "${RECORD_PATH}")"

valid_pass="false"
if [ "${exists}" = "true" ] && [ "${valid}" = "true" ] && [ "${schema_ver}" = "1" ]; then
  valid_pass="true"
fi
gate_emit_result \
  "account_record_valid" \
  "${valid_pass}" \
  "{\"exists\":${exists},\"valid\":${valid},\"schema_version\":${schema_ver}}" \
  "{\"exists\":true,\"valid\":true,\"schema_version\":1}" \
  "read-only schema validation of instance-client.json"

if [ "${EXPECT_MODE}" = "signed-out" ]; then
  acct_pass="false"
  if [ "${key_present}" = "true" ] && [ "${account_state}" = "null" ] && [ "${signed_out}" = "true" ]; then
    acct_pass="true"
  fi
  gate_emit_result \
    "account_signed_out_account_id_null" \
    "${acct_pass}" \
    "{\"account_id_key_present\":${key_present},\"account_id_state\":\"${account_state}\"}" \
    "{\"account_id_key_present\":true,\"account_id_state\":\"null\"}" \
    "after sign-out, account_id value in instance-client.json must be JSON null"

  kind_pass="false"
  if [ "${kind}" = "local" ]; then
    kind_pass="true"
  fi
  gate_emit_result \
    "account_signed_out_kind_local" \
    "${kind_pass}" \
    "\"${kind}\"" \
    "\"local\"" \
    "after sign-out, last_committed.kind must be local"
else
  acct_pass="false"
  if [ "${key_present}" = "true" ] && [ "${account_state}" = "present" ] && [ "${signed_in}" = "true" ]; then
    acct_pass="true"
  fi
  gate_emit_result \
    "account_signed_in_account_id_present" \
    "${acct_pass}" \
    "{\"account_id_key_present\":${key_present},\"account_id_state\":\"${account_state}\"}" \
    "{\"account_id_key_present\":true,\"account_id_state\":\"present\"}" \
    "after sign-in, account_id in instance-client.json is a non-empty string (value redacted)"

  if [ -n "${EXPECT_KIND}" ]; then
    kind_pass="false"
    if [ "${kind}" = "${EXPECT_KIND}" ]; then
      kind_pass="true"
    fi
    gate_emit_result \
      "account_signed_in_kind" \
      "${kind_pass}" \
      "\"${kind}\"" \
      "\"${EXPECT_KIND}\"" \
      "last_committed.kind matches requested signed-in expectation"
  else
    kind_pass="false"
    if [ "${kind}" = "remote" ] || [ "${kind}" = "local" ]; then
      kind_pass="true"
    fi
    gate_emit_result \
      "account_signed_in_kind" \
      "${kind_pass}" \
      "\"${kind}\"" \
      "\"remote|local\"" \
      "last_committed.kind is a valid target after sign-in"
  fi
fi

gate_print_summary "check_account_record(${EXPECT_MODE})"
gate_exit_code
