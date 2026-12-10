#!/usr/bin/env bash
set -euo pipefail
root=$1 w=$2 released=$3
scratch="$root/scratch-engine-sync"
wheel="$w/avibe_os-3.2.8-py3-none-any.whl"
python3 -m pip install --disable-pip-version-check --only-binary=:all: --no-deps uv==0.13.7
python3 "$root/scripts/model_hub_engine_qualification.py" prepare-harness --source "$released" --wheel "$wheel" --output "$w/harness"
uv venv "$w/venv" --python 3.12
uv pip install --python "$w/venv/bin/python" "$wheel" --group "$released/pyproject.toml:dev" > "$w/dependency-install.log" 2>&1
for name in test_sync_grouping_ordinary.py test_sync_grouping_oauth.py sync_grouping_tls_peer.py test_independent_binary.py test_independent_joined.py; do
  cp "$scratch/$name" "$w/harness/tests/e2e/$name"
done
cp "$scratch/independent_exec_identity.py" "$w/harness/"
cd "$w/harness"
failed=0
for side in base rc; do
  d="$w/$side"
  mkdir -p "$d"/{rows,home,xdg,identities}
  code=0
  env -i PATH="$PATH" HOME="$d/home" XDG_CONFIG_HOME="$d/xdg" XDG_CACHE_HOME="$d/xdg/cache" XDG_DATA_HOME="$d/xdg/data" \
     PYTHONDONTWRITEBYTECODE=1 MATRIX_ROWS="$d/rows" REGRESSION_SIDE="$side" REGRESSION_NOTES="$d/notes.json" \
     REGRESSION_IDENTITY="$d/identities" REGRESSION_BIN_SHA="$(<"$d/binary-sha")" \
     VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH="$d/local.json" \
     bash "$root/scripts/ci_loopback_only.sh" "$w/venv/bin/python" -m pytest -p no:cacheprovider -p independent_exec_identity \
     -m e2e_model_hub -k 'not test_oauth_ordinary_turn[anthropic] and not test_oauth_ordinary_turn[openai]' \
     --tb=short --show-capture=no --basetemp="$d/pytest-tmp" --junitxml="$d/status.xml" \
     tests/e2e/test_sync_grouping_ordinary.py tests/e2e/test_sync_grouping_oauth.py tests/e2e/test_independent_binary.py tests/e2e/test_independent_joined.py \
     > "$d/private.log" 2>&1 || code=$?
  python3 "$scratch/ordinary-evidence.py" "$d/status.xml" "$d/rows" "$w/evidence/$side-ordinary.json" "$code"
  if [[ -f "$d/notes.json" ]]; then cp "$d/notes.json" "$w/evidence/$side-neutral-notes.json"; fi
  printf '{"verified_starts":%s,"pytest_exit":%s}\n' "$(find "$d/identities" -maxdepth 1 -type f | wc -l)" "$code" > "$w/evidence/$side-runtime.json"
  if [[ ! -f "$d/status.xml" ]] || ! compgen -G "$d/identities/*" > /dev/null || [[ "$code" != 0 ]]; then failed=1; fi
done
python3 "$scratch/ordinary-evidence.py" compare "$w/base/rows" "$w/rc/rows" "$w/evidence/pair-redacted.json" || test -s "$w/evidence/pair-redacted.json"
exit "$failed"
