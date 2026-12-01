#!/bin/bash
# Check 8: Self-update post-panel-click verification (read-only).
# Verifies bundle version, codesign --strict, quarantine xattr absent, and
# TeamIdentifier present (not ad-hoc / not set). The "Update this app" panel
# click stays with the Agent.
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/desktop_gate/lib.sh
. "${SCRIPT_DIR}/lib.sh"

APP_BUNDLE="${AVIBE_GATE_APP_BUNDLE}"
EXPECTED_VERSION="${AVIBE_GATE_EXPECTED_VERSION}"
EXPECTED_TEAM_ID="${AVIBE_GATE_EXPECTED_TEAM_ID}"

while [ $# -gt 0 ]; do
  case "$1" in
    --app)
      if [ $# -lt 2 ] || [ -z "${2:-}" ]; then
        printf 'Missing value for %s\n' "$1" >&2
        exit 2
      fi
      APP_BUNDLE="$2"
      shift 2
      ;;
    --expected-version)
      if [ $# -lt 2 ] || [ -z "${2:-}" ]; then
        printf 'Missing value for %s\n' "$1" >&2
        exit 2
      fi
      EXPECTED_VERSION="$2"
      shift 2
      ;;
    --expected-team-id)
      if [ $# -lt 2 ] || [ -z "${2:-}" ]; then
        printf 'Missing value for %s\n' "$1" >&2
        exit 2
      fi
      EXPECTED_TEAM_ID="$2"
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

PLIST_PATH="${APP_BUNDLE}/Contents/Info.plist"
if [ ! -f "${PLIST_PATH}" ]; then
  gate_emit_result "self_update_bundle_present" "false" "\"missing\"" "\"present\"" "Info.plist not found in target app bundle"
  gate_print_summary "check_self_update"
  exit 1
fi

# 1. Bundle version (CFBundleShortVersionString)
bundle_version="$("${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-plist "${PLIST_PATH}" --field version)"
ver_pass="false"
ver_expected="non_empty_version"
if [ -n "${EXPECTED_VERSION}" ]; then
  ver_expected="${EXPECTED_VERSION}"
  if [ "${bundle_version}" = "${EXPECTED_VERSION}" ]; then
    ver_pass="true"
  fi
else
  if [ "${bundle_version}" != "null" ] && [ -n "${bundle_version}" ]; then
    ver_pass="true"
  fi
fi
gate_emit_result \
  "self_update_bundle_version" \
  "${ver_pass}" \
  "\"${bundle_version}\"" \
  "\"${ver_expected}\"" \
  "CFBundleShortVersionString read from Contents/Info.plist"

# 2. codesign -v --strict
if ! command -v codesign >/dev/null 2>&1; then
  gate_emit_result "self_update_codesign_strict" "false" "\"codesign_missing\"" "{\"exit_code\":0}" "codesign binary not available on this host"
  gate_emit_result "self_update_quarantine_absent" "false" "\"skipped_non_macos\"" "{\"quarantine_count\":0}" "macOS xattr/codesign checks require macOS guest"
  gate_emit_result "self_update_team_identifier" "false" "\"codesign_missing\"" "\"present\"" "codesign binary not available on this host"
  gate_print_summary "check_self_update"
  gate_exit_code
  exit $?
fi

cs_rc=0
cs_out="$(codesign -v --strict "${APP_BUNDLE}" 2>&1)" || cs_rc=$?
cs_pass="false"
if [ "${cs_rc}" -eq 0 ]; then
  cs_pass="true"
fi
cs_brief="$(printf '%s' "${cs_out}" | head -n 1 | cut -c1-120)"
gate_emit_result \
  "self_update_codesign_strict" \
  "${cs_pass}" \
  "{\"exit_code\":${cs_rc}}" \
  "{\"exit_code\":0}" \
  "codesign -v --strict result: ${cs_brief:-ok}"

# 3. Quarantine extended attribute absent
xattr_out="$(xattr -r -l "${APP_BUNDLE}" 2>/dev/null || true)"
q_count="$(printf '%s\n' "${xattr_out}" | "${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-xattr - --field quarantine_count)"
q_absent="$(printf '%s\n' "${xattr_out}" | "${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-xattr - --field quarantine_absent)"
gate_emit_result \
  "self_update_quarantine_absent" \
  "${q_absent}" \
  "{\"quarantine_count\":${q_count}}" \
  "{\"quarantine_count\":0}" \
  "xattr -r -l com.apple.quarantine check on app bundle"

# 4. TeamIdentifier present (and matches AVIBE_GATE_EXPECTED_TEAM_ID if set)
dvv_out="$(codesign -dvv "${APP_BUNDLE}" 2>&1 || true)"
if [ -n "${EXPECTED_TEAM_ID}" ]; then
  team_present="$(printf '%s\n' "${dvv_out}" | "${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-codesign - --expected-team-id "${EXPECTED_TEAM_ID}" --field team_identifier_present)"
  team_state="$(printf '%s\n' "${dvv_out}" | "${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-codesign - --expected-team-id "${EXPECTED_TEAM_ID}" --field team_identifier_state)"
  team_pass="false"
  if [ "${team_present}" = "true" ] && [ "${team_state}" = "matches_expected" ]; then
    team_pass="true"
  fi
  team_expected="\"matches_expected\""
else
  team_present="$(printf '%s\n' "${dvv_out}" | "${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-codesign - --field team_identifier_present)"
  team_state="$(printf '%s\n' "${dvv_out}" | "${AVIBE_GATE_PYTHON}" "${GATE_PARSER}" parse-codesign - --field team_identifier_state)"
  team_pass="false"
  if [ "${team_present}" = "true" ] && [ "${team_state}" = "present" ]; then
    team_pass="true"
  fi
  team_expected="\"present\""
fi
gate_emit_result \
  "self_update_team_identifier" \
  "${team_pass}" \
  "\"${team_state}\"" \
  "${team_expected}" \
  "codesign -dvv TeamIdentifier check (value not printed)"

gate_print_summary "check_self_update"
gate_exit_code
