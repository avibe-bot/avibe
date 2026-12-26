#!/usr/bin/env bash
set -euo pipefail
[[ $GITHUB_ACTIONS == true && $RUNNER_OS == Linux && $GITHUB_REF == refs/heads/ci/command-upgrade ]]
root=$(mktemp -d "$RUNNER_TEMP/row.XXXXXX")
cp .github/continuity/*.py "$root/"
loop=$PWD/scripts/ci_loopback_only.sh
cd "$root"
for n in 27 28; do
  wheel="avibe_os-3.2.15rc$n-py3-none-any.whl"
  curl --fail --silent --show-error --location --retry 2 -o "$wheel" "https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.15rc$n/$wheel"
done
sha256sum *.whl
sha256sum -c - <<'SHAS'
d90dab4f816eea1eaa9257ac9cb383d2099746d5c418d23d50c9cea6fad7fa3d  avibe_os-3.2.15rc27-py3-none-any.whl
cef2bfe8a775a9d77a35f5f516e9c56b676bae10adf084e6bf02476635dc0efd  avibe_os-3.2.15rc28-py3-none-any.whl
SHAS
python -m venv env
env/bin/python -m pip install --disable-pip-version-check --quiet avibe_os-3.2.15rc27-*.whl
# Only the synthetic model routing belongs to the fixture. The two console scripts,
# supervisors, service entry points, command hosts and storage come from the wheels.
site=$(env/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
test ! -e "$site/sitecustomize.py"
cp model_route.py "$site/sitecustomize.py"
mkdir home state work tmp
bash "$loop" /usr/bin/env -i HOME="$root/home" PATH="$root/env/bin:/usr/bin:/bin" \
  LANG=C.UTF-8 SHELL=/bin/bash AVIBE_HOME="$root/state" TMPDIR="$root/tmp" \
  XDG_CONFIG_HOME="$root/home/.config" XDG_DATA_HOME="$root/home/.local/share" \
  XDG_STATE_HOME="$root/home/.local/state" XDG_CACHE_HOME="$root/home/.cache" \
  GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0 VIBE_STARTUP_DEPENDENCY_RECONCILE=0 \
  VIBE_INSTALL_SKIP_ASKILL=1 VIBE_ASKILL_AUTO_UPDATE=0 VIBE_SHOW_RUNTIME_OFFLINE=1 \
  VIBE_TMUX_OFFLINE=1 VIBE_GIT_OFFLINE=1 VIBE_RIPGREP_OFFLINE=1 VIBE_VOICE_CODEC_OFFLINE=1 \
  VIBE_CLOUDFLARED_OFFLINE=1 VIBE_MODEL_HUB_ENGINE_OFFLINE=1 VIBE_MODEL_HUB_ENABLED=1 \
  VIBE_INTERNAL_DISPATCH_SOCKET="$root/dispatch.sock" ROW_ROOT="$root" \
  "$root/env/bin/python" -uB "$root/drive.py" "$1"
