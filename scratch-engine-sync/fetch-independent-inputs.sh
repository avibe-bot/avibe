#!/usr/bin/env bash
set -euo pipefail
w=$1 repo=$2
mkdir -p "$w/base" "$w/rc" "$w/evidence"
fetch_artifact() {
  gh api "repos/$repo/actions/artifacts/$1/zip" > "$2"
  printf '%s  %s\n' "$3" "$2" | sha256sum -c -
}
fetch_artifact 16450736150 "$w/measured.zip" 1265b6d924b2a453d13b6eb231cbf108f5b727a1155af4d88d98604d3157ae79
fetch_artifact 16449702171 "$w/rebuilt.zip" 207424bdedf1d162ab334a92db16d505e77e0b92340fe2409fe97d6957c6cae5
unzip -p "$w/measured.zip" model-hub-engine-manifest.json > "$w/rc/model-hub-engine-manifest.json"
unzip -p "$w/rebuilt.zip" model-hub-engine-manifest.json > "$w/rebuilt-manifest.json"
cmp "$w/rc/model-hub-engine-manifest.json" "$w/rebuilt-manifest.json"
asset=CLIProxyAPI_8.1.20_linux_amd64.tar.gz
unzip -p "$w/measured.zip" "$asset" > "$w/rc/$asset"
test "$(stat -c %s "$w/rc/$asset")" = 52090282
printf '%s  %s\n' 2435ff96cd12c8d7f802dda15fc57540d88d736f1efb4d5e08b9548f0a6fa847 "$w/rc/$asset" | sha256sum -c -
printf '%s  %s\n' 14fcc8588b0b1e8575b2320a6beb5c3bb92e3a262b3fa09c056817b56266b16d "$w/rc/model-hub-engine-manifest.json" | sha256sum -c -
test "$(jq -r .source_sha "$w/rc/model-hub-engine-manifest.json")" = 9412b98edeba382f6fcd38203dc72104e3c9f5ad
gh release download model-hub-engine-v8.1.12-2 -R "$repo" -p model-hub-engine-manifest.json -p CLIProxyAPI_8.1.12_linux_amd64.tar.gz -D "$w/base"
gh release download v3.2.8 -R "$repo" -p avibe_os-3.2.8-py3-none-any.whl -D "$w"
printf '%s  %s\n' a86dbc79f277bd9a8edfe6390f7a4709c7414dea92015f28e287136a5ac31f92 "$w/base/model-hub-engine-manifest.json" \
  71f37919f62ad76d4355ce6f226d288811a278a0b83250a9b7f9e0f3cb199d66 "$w/avibe_os-3.2.8-py3-none-any.whl" | sha256sum -c -
for side in base rc; do
  m="$w/$side/model-hub-engine-manifest.json"
  file=$(jq -r '.assets[]|select(.platform=="linux-amd64")|.url|split("/")[-1]' "$m")
  archive="$w/$side/$file"
  digest=$(jq -r '.assets[]|select(.platform=="linux-amd64")|.sha256' "$m")
  bin=$(jq -r '.assets[]|select(.platform=="linux-amd64")|.binary_sha256' "$m")
  test "$(stat -c %s "$archive")" = "$(jq -r '.assets[]|select(.platform=="linux-amd64")|.size_bytes' "$m")"
  printf '%s  %s\n' "$digest" "$archive" | sha256sum -c -
  tar -xOzf "$archive" cli-proxy-api > "$w/$side/verify-bin"
  printf '%s  %s\n' "$bin" "$w/$side/verify-bin" | sha256sum -c -
  test "$side" != rc || test "$bin" = e8251b9e3005a24612a4f60893a2d0b3f4d1d4baa66a7437ce4300f43f48db33
  rm "$w/$side/verify-bin"
  printf '%s\n' "$bin" > "$w/$side/binary-sha"
  jq --arg dir "$w/$side" '(.assets[] | select(.platform == "linux-amd64") | .url) |= (split("/")[-1] | "file://"+$dir+"/"+.)' "$m" > "$w/$side/local.json"
  jq --arg side "$side" --arg m "$(sha256sum "$m" | cut -d' ' -f1)" '{side:$side, source_sha, manifest_sha256:$m, asset: (.assets[]|select(.platform=="linux-amd64")|del(.url))}' "$m" > "$w/evidence/$side-input.json"
done
