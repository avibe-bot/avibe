#!/usr/bin/env bash
set -euo pipefail
[[ $GITHUB_ACTIONS == true && $RUNNER_OS == Linux && $GITHUB_REF == refs/heads/ci/published-pages ]]
probe=$(mktemp -d "$RUNNER_TEMP/pages.XXXXXX")
repo=$PWD
cp .github/published/drive.py "$probe/"
cd "$probe"
for rc in 27 29; do
  wheel="avibe_os-3.2.15rc$rc-py3-none-any.whl"
  curl --fail --silent --show-error --location --retry 2 -o "$wheel" "https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.15rc$rc/$wheel"
done
sha256sum -c - <<'DIGESTS'
d90dab4f816eea1eaa9257ac9cb383d2099746d5c418d23d50c9cea6fad7fa3d  avibe_os-3.2.15rc27-py3-none-any.whl
c255f1cd44ee7eb0f1cdbb30c1c98371f4b17a6c8c379d76ba7906b84f915305  avibe_os-3.2.15rc29-py3-none-any.whl
DIGESTS
python -m venv env
env/bin/python -m pip install --quiet --disable-pip-version-check avibe_os-3.2.15rc27-*.whl
mkdir home state work tmp bundles
python drive.py prepare "$repo"
bash "$repo/scripts/ci_loopback_only.sh" /usr/bin/env -i HOME="$probe/home" PATH="$probe/env/bin:$(dirname "$(command -v node)"):/usr/bin:/bin" \
  LANG=C.UTF-8 SHELL=/bin/bash AVIBE_HOME="$probe/state" TMPDIR="$probe/tmp" \
  XDG_CONFIG_HOME="$probe/home/.config" XDG_DATA_HOME="$probe/home/.local/share" \
  XDG_STATE_HOME="$probe/home/.local/state" XDG_CACHE_HOME="$probe/home/.cache" \
  GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0 VIBE_STARTUP_DEPENDENCY_RECONCILE=0 \
  VIBE_INSTALL_SKIP_ASKILL=1 VIBE_ASKILL_AUTO_UPDATE=0 VIBE_SHOW_RUNTIME_OFFLINE=1 \
  VIBE_TMUX_OFFLINE=1 VIBE_GIT_OFFLINE=1 VIBE_RIPGREP_OFFLINE=1 VIBE_VOICE_CODEC_OFFLINE=1 \
  VIBE_CLOUDFLARED_OFFLINE=1 VIBE_MODEL_HUB_ENGINE_OFFLINE=1 VIBE_MODEL_HUB_ENABLED=1 \
  PLAYWRIGHT_BROWSERS_PATH="$HOME/.cache/ms-playwright" \
  "$probe/env/bin/python" -uB "$probe/drive.py" check "$repo" 2> "$probe/measure.log"
