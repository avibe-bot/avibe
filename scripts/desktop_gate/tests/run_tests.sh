#!/bin/bash
# Local pure test runner for scripts/desktop_gate/.
# Runs bash -n (macOS bash 3.2 compatible), python3 -m py_compile, optional
# shellcheck if installed, and fixture-based unit tests. Never touches a VM,
# GUI, keychain, or clipboard.
set -u

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GATE_DIR="$(cd "${TEST_DIR}/.." && pwd)"
PYTHON_BIN="${AVIBE_GATE_PYTHON:-python3}"

status=0

for sh_file in "${GATE_DIR}"/*.sh "${TEST_DIR}"/*.sh; do
  if [ -f "${sh_file}" ]; then
    if ! bash -n "${sh_file}"; then
      printf 'FAIL bash -n: %s\n' "${sh_file}" >&2
      status=1
    fi
  fi
done

if command -v shellcheck >/dev/null 2>&1; then
  if ! shellcheck -s bash "${GATE_DIR}"/*.sh "${TEST_DIR}"/*.sh; then
    status=1
  fi
fi

if ! "${PYTHON_BIN}" -m py_compile "${GATE_DIR}/gate_parse.py" "${TEST_DIR}/test_gate_parse.py"; then
  status=1
fi

if ! "${PYTHON_BIN}" -m unittest discover -s "${TEST_DIR}" -p "test_*.py" -v; then
  status=1
fi

exit "${status}"
