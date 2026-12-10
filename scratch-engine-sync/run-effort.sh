#!/usr/bin/env bash
set -euo pipefail
root=$1 w=$2 released=$3 mode=$4
scratch="$root/scratch-engine-sync"
out="$w/evidence"
early="$w/first-evidence"
mkdir -p "$out" "$early"
if [[ "$mode" == prepare ]]; then
  wheel="$w/avibe_os-3.2.8-py3-none-any.whl"
  python3 -m pip install --disable-pip-version-check --only-binary=:all: --no-deps uv==0.13.7
  python3 "$root/scripts/model_hub_engine_qualification.py" prepare-harness --source "$released" --wheel "$wheel" --output "$w/harness"
  uv venv "$w/venv" --python 3.12
  uv pip install --python "$w/venv/bin/python" "$wheel" --group "$released/pyproject.toml:dev" > "$w/dependency-install.log" 2>&1
  cp "$scratch/test_effort_routes.py" "$w/harness/tests/e2e/"
  cp "$scratch/independent_exec_identity.py" "$w/harness/"
  exit 0
fi

run() {
  local side=$1 phase=$2 d="$w/effort-$1-$2" input="$w/$1" code=0 starts
  local stem="$out/$1-$2" n=1
  if [[ "$phase" == matrix ]]; then
    if [[ "$side" == rc ]]; then n=20; else n=21; fi
  fi
  mkdir -p "$d"/{home,xdg,identities}
  : > "$stem.jsonl"
  env -i PATH="$PATH" HOME="$d/home" XDG_CONFIG_HOME="$d/xdg" XDG_CACHE_HOME="$d/xdg/cache" XDG_DATA_HOME="$d/xdg/data" \
    PYTHONDONTWRITEBYTECODE=1 REGRESSION_SIDE="$side" EFFORT_RESULTS="$stem.jsonl" \
    REGRESSION_IDENTITY="$d/identities" REGRESSION_BIN_SHA="$(<"$input/binary-sha")" \
    VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH="$input/local.json" \
    bash "$root/scripts/ci_loopback_only.sh" "$w/venv/bin/python" -m pytest -p no:cacheprovider -p independent_exec_identity \
    -m e2e_model_hub --tb=short --show-capture=no --basetemp="$d/pytest-tmp" \
    "tests/e2e/test_effort_routes.py::test_effort_routes_exact_binary[$phase]" > "$d/private.log" 2>&1 || code=$?
  starts=$(find "$d/identities" -maxdepth 1 -type f | wc -l | tr -d '[:space:]')
  jq -n --arg side "$side" --arg phase "$phase" --arg sha "$(<"$input/binary-sha")" \
    --argjson verified "$starts" --argjson code "$code" --argjson expected "$n" \
    '{side:$side,phase:$phase,binary_sha256:$sha,verified_starts:$verified,pytest_exit:$code,expected_rows:$expected}' > "$stem-runtime.json"
  if [[ "$phase" == first ]]; then
    cp "$out/rc-input.json" "$stem.jsonl" "$stem-runtime.json" "$early/"
  fi
  [[ "$code" == 0 && "$starts" == 1 ]] || return 1
  jq -es --arg side "$side" --argjson n "$n" '
    ([.[] | select(.type == "readiness")] | length == 1) and
    ([.[] | select(.type == "inference")] | length == $n) and
    all(.[] | select(.type == "inference");
      (.attempt_count > 0 and (.unexpected_calls | length == 0)) and
      ($side == "base" or .result == "as_expected"))
  ' "$stem.jsonl" >/dev/null
}

cd "$w/harness"
case "$mode" in
  first) run rc first ;;
  rest)
    failed=0
    run rc matrix || failed=1
    run rc missing || failed=1
    run base matrix || failed=1
    run base missing || failed=1
    exit "$failed"
    ;;
  *) exit 2 ;;
esac
