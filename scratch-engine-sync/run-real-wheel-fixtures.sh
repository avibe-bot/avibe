#!/usr/bin/env bash
set -euo pipefail
root=$1
work=$2
released=$3
side=$4
wheel="$work/avibe_os-3.2.8-py3-none-any.whl"
mkdir -p "$work/$side"/{rows,home,xdg} "$work/evidence"
if [[ ! -s "$work/venv/bin/pytest" ]]; then
  python3 -m pip install --disable-pip-version-check --only-binary=:all: --no-deps uv==0.13.7
  python3 "$root/scripts/model_hub_engine_qualification.py" prepare-harness --source "$released" --wheel "$wheel" --output "$work/harness"
  uv venv "$work/venv" --python 3.12
  uv pip install --python "$work/venv/bin/python" "$wheel" --group "$released/pyproject.toml:dev"
  uv pip freeze --python "$work/venv/bin/python" > "$work/dependencies.txt"
  for name in test_sync_grouping_ordinary.py test_sync_grouping_oauth.py sync_grouping_tls_peer.py; do
    cp "$root/scratch-engine-sync/$name" "$work/harness/tests/e2e/$name"
  done
fi
cd "$work/harness"
status=0
env -i PATH="$PATH" HOME="$work/$side/home" XDG_CONFIG_HOME="$work/$side/xdg" \
  PYTHONDONTWRITEBYTECODE=1 MATRIX_ROWS="$work/$side/rows" MATRIX_CLAUDE_STACK="${MATRIX_CLAUDE_STACK:-0}" \
  VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH="$work/$side/local.json" \
  bash "$root/scripts/ci_loopback_only.sh" "$work/venv/bin/python" -m pytest -p no:cacheprovider \
  -m e2e_model_hub --tb=short --show-capture=no --basetemp="$work/$side/pytest-tmp" \
  --junitxml="$work/$side/status.xml" tests/e2e/test_sync_grouping_ordinary.py tests/e2e/test_sync_grouping_oauth.py \
  > "$work/$side/private.log" 2>&1 || status=$?
python3 "$root/scratch-engine-sync/ordinary-evidence.py" "$work/$side/status.xml" "$work/$side/rows" \
  "$work/evidence/$side-ordinary.json" "$status"
exit "$status"
