#!/bin/bash
# wheel.sh new|rc45|old: the wheel into $RUNNER_TEMP/$1, checked by its sum.
# new: avibe-bot/avibe#6972 at fd5ba882ef11, the test merge of its own CI (run 52588396199): f4cfb9509084 = master d2816e678d59 + head fd5ba882ef11
# old: 3.2.15rc44 (a541a6220752), which has nothing of #6972
set -euo pipefail
[ -x "$RUNNER_TEMP/$1/bin/vibe" ] && { echo "$1 is there"; exit 0; }
case $1 in
  new) RUN=52588396199 NAME=vibe-wheel-linux SUM=e5f45d750d4269870e392ccb792a20dde2fee73025d22b6599380bb4e8d88ac4 LIKE='avibe_os-*.whl' ;;
  rc45) RUN=52649963894 NAME=dry-run-release-dist-1 SUM=9851a70485a304f4d45d00de303b70362fee2305dffeb2b467519f74ba76f5eb LIKE='avibe_os-3.2.15rc45-*.whl' ;;  # the frozen commit ddc9345162fd
  rc46) RUN=52670769884 NAME=dry-run-release-dist-1 SUM=2d7fc941b1639afd911bd280e4878dc66b1b6c20341851e249fada2577e86b07 LIKE='avibe_os-3.2.15rc46-*.whl' ;;  # the frozen commit ed6773f771eb
  rc47) RUN=52676404658 NAME=dry-run-release-dist-1 SUM=714f440d6631054d8acab06009837e1cc5d8ed93c0d5e12ab6961b1360e1a432 LIKE='avibe_os-3.2.15rc47-*.whl' ;;  # the frozen commit d5f682d68bec
  rc48) RUN=52687545122 NAME=dry-run-release-dist-1 SUM=d4a15b3743d8f0c8e7d698e7cbc0b71e1e19ad306a083980a3af2e25ac32f348 LIKE='avibe_os-3.2.15rc48-*.whl' ;;  # the frozen commit e299565a8adf
  rc49) RUN=52703598798 NAME=dry-run-release-dist-1 SUM=56e80341d063560c50722203434d925ae649d10b76bdaf8b06e4d6d7ee63c5aa LIKE='avibe_os-3.2.15rc49-*.whl' ;;  # the frozen commit be5adc4c142d
  rc50) RUN=52709702470 NAME=dry-run-release-dist-1 SUM=05266419ae235871fc466d2e3c0a42699855fa2ca10f1c2736c5b284183f329f LIKE='avibe_os-3.2.15rc50-*.whl' ;;  # the frozen commit 45d88075
  v331) RUN=52740654720 NAME=dry-run-release-dist-1 SUM=c734eb5103d432f5824cb6321b9e27309133a723bffe6e24c7a75e9e647b3f9e LIKE='avibe_os-3.3.0rc1-*.whl' ;;  # the frozen commit 880a8cf0
  v332) RUN=52763866657 NAME=dry-run-release-dist-1 SUM=fa744b2ce335a13b1944be23f48f3adf00f538e8df6103f41ea6003756c8c15e LIKE='avibe_os-3.3.0rc2-*.whl' ;;  # the frozen commit 053b6e50
  v335) RUN=52787073701 NAME=dry-run-release-dist-1 SUM=c4c30fe181d7a2859984e65ca297cd4e6efb878ca5a9531722894b7029c1159a LIKE='avibe_os-3.3.0rc5-*.whl' ;;  # the frozen commit 94e7a9a7
  v336) RUN=52802870951 NAME=dry-run-release-dist-1 SUM=8cef5683991eb5eb852d4a60d84906dffb278bf4d96794ad94e9e01105c67e9e LIKE='avibe_os-3.3.0rc6-*.whl' ;;  # the frozen commit 833f613f
  v337) TAG=gh-v3.3.0rc7 SUM=c26de92e66f2f351e25de6d527c95ef090331ba61c24c31577bc5fd905e48ea6 LIKE='avibe_os-3.3.0rc7-*.whl' ;;  # 00304e6a, from the release page
  v338) RUN=52882033524 NAME=dry-run-release-dist-1 SUM=680b7fbfded54ed503f7bc22142056d59b4c73a2daabf6929c1fba78301193d3 LIKE='avibe_os-3.3.0rc8-*.whl' ;;  # the frozen commit 7c87c0a2
  old) RUN=52597668648 NAME=dry-run-release-dist-1 SUM=6e3a00716c6dd497ec58ff74ecbfbeca31fb6cb1769125ed2c80e6801b1c1eda LIKE='avibe_os-3.2.15rc44-*.whl' ;;
  src-*) C=${1#src-}; git init -q "$1" && git -C "$1" fetch -q --depth 1 https://github.com/avibe-bot/avibe.git $C && git -C "$1" checkout -q FETCH_HEAD  # a rehearsal before there is a wheel: the commit itself, without its pages
    "$0" v337; cp -r "$RUNNER_TEMP/v337" "$RUNNER_TEMP/$1"; grep -rlI "$RUNNER_TEMP/v337" "$RUNNER_TEMP/$1/bin" "$RUNNER_TEMP/$1/pyvenv.cfg" | xargs sed -i "s#$RUNNER_TEMP/v337#$RUNNER_TEMP/$1#g"
    P=$(ls -d "$RUNNER_TEMP/$1"/lib/python3*/site-packages); for d in core vibe config modules storage; do [ -d "$P/$d" ] && cp -r "$1/$d/." "$P/$d/"; done; find "$P" -name __pycache__ -prune -exec rm -rf {} +
    echo "$1: rc7 wheel with the files of the commit over it, $("$RUNNER_TEMP/$1/bin/vibe" --version 2>&1 | head -1)"; exit 0 ;;
esac
if [ -n "${TAG:-}" ]; then gh release download "$TAG" --repo "$GITHUB_REPOSITORY" --pattern "$LIKE" --dir "$1-all"; else gh run download $RUN --repo "$GITHUB_REPOSITORY" --name $NAME --dir "$1-all"; fi
mkdir "$1-wheel" && find "$1-all" -name "$LIKE" -exec cp {} "$1-wheel/" \;
echo "$SUM  $(ls "$1"-wheel/*.whl)" | sha256sum -c -
uv venv -q --python 3.12 "$RUNNER_TEMP/$1"
uv pip install -q --python "$RUNNER_TEMP/$1/bin/python" "$1"-wheel/*.whl
echo "$1: $("$RUNNER_TEMP/$1/bin/vibe" --version)"
if [ "${MEND:-}" = 1 ]; then      # the one character of avibe-bot/avibe#7048, for a rehearsal on a wheel without it
  F=$(find "$RUNNER_TEMP/$1" -path "*core/closing_slip.py"); [ "$(grep -c "= :turn AND session_id = :sid AND author" "$F")" = 1 ]; sed -i "s/= :turn AND session_id = :sid AND author/= :turn AND +session_id = :sid AND author/" "$F"; echo "MENDED: $(grep -c "+session_id = :sid AND author" "$F")"
fi
