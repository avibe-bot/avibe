#!/usr/bin/env bash
set -euo pipefail
root=$1 w=$2 released=$3
s="$root/scratch-engine-sync"
[[ $(id -u) != 0 ]]
wheel="$w/avibe_os-3.2.8-py3-none-any.whl"
python3 -m venv "$w/bootstrap"
"$w/bootstrap/bin/python" -m pip install --disable-pip-version-check --only-binary=:all: --no-deps uv==0.13.7
python3 "$root/scripts/model_hub_engine_qualification.py" prepare-harness --source "$released" --wheel "$wheel" --output "$w/harness"
uv="$w/bootstrap/bin/uv"
"$uv" venv "$w/venv" --python "$(command -v python3)"
"$uv" pip install --python "$w/venv/bin/python" "$wheel" --group "$released/pyproject.toml:dev" > "$w/dependency-install.log" 2>&1
for name in test_sync_grouping_ordinary.py test_sync_grouping_oauth.py sync_grouping_tls_peer.py test_independent_binary.py test_independent_joined.py test_effort_routes.py; do
  cp "$s/$name" "$w/harness/tests/e2e/"
done
cp "$s/independent_exec_identity.py" "$s/independent_wire.py" "$w/harness/"
cd "$w/harness"
failed=0
for side in base rc; do
  d="$w/$side"
  mkdir -p "$d"/{rows,home,xdg,identities}
  code=0
  env -i PATH="$PATH" HOME="$d/home" XDG_CONFIG_HOME="$d/xdg" XDG_CACHE_HOME="$d/xdg/cache" XDG_DATA_HOME="$d/xdg/data" \
     PYTHONDONTWRITEBYTECODE=1 MATRIX_ROWS="$d/rows" REGRESSION_SIDE="$side" REGRESSION_NOTES="$w/evidence/$side-neutral-notes.json" \
     REGRESSION_IDENTITY="$d/identities" REGRESSION_BIN_SHA="$(<"$d/binary-sha")" \
     EFFORT_FULL_MATRIX=1 PICKER_BOTH_GROUPED=1 EFFORT_RESULTS="$w/evidence/$side-effort.jsonl" \
     VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH="$d/local.json" \
     "$w/venv/bin/python" "$s/rootless-loopback.py" "$w/evidence/$side-isolation.json" "$w/venv/bin/python" \
     -m pytest -p no:cacheprovider -p independent_exec_identity -m e2e_model_hub \
     -k 'not (test_oauth_ordinary_turn[anthropic] or test_oauth_ordinary_turn[openai] or test_effort_routes_exact_binary[first])' \
     --tb=short --show-capture=no --basetemp="$d/pytest-tmp" --junitxml="$d/status.xml" \
     tests/e2e/test_sync_grouping_ordinary.py tests/e2e/test_sync_grouping_oauth.py tests/e2e/test_independent_binary.py \
     tests/e2e/test_independent_joined.py tests/e2e/test_effort_routes.py > "$d/private.log" 2>&1 || code=$?
  if [[ ! -s "$w/evidence/$side-isolation.json" ]]; then
    # No engine/fixture ran; report only the final launcher failure, not arbitrary private output.
    grep -E '^(RuntimeError|PermissionError|OSError):' "$d/private.log" | tail -n 1 || true
  fi
  starts=$(find "$d/identities" -maxdepth 1 -type f | wc -l | tr -d '[:space:]')
  jq -n --arg side "$side" --arg sha "$(<"$d/binary-sha")" --argjson code "$code" --argjson starts "$starts" \
    '{side:$side,binary_sha256:$sha,pytest_exit:$code,verified_starts:$starts}' > "$w/evidence/$side-runtime.json"
  python3 "$s/ordinary-evidence.py" "$d/status.xml" "$d/rows" "$w/evidence/$side-ordinary.json" "$code"
  [[ "$code" == 0 && "$starts" == 30 ]] || failed=1
done
python3 "$s/compare-effort-pair-v3.py" "$w"
exit "$failed"
