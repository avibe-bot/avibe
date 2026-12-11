#!/usr/bin/env bash
set -euo pipefail
w=$1 repo=$2
mkdir -p "$w/base" "$w/rc" "$w/evidence"
asset=CLIProxyAPI_8.1.20_linux_amd64.tar.gz
manifest=model-hub-engine-manifest.json
measured=334fbfcb589cfc3fa90ca88e404e52b043e11331cd9dc61da3f746a32cfeb6a4
gh api "repos/$repo/actions/artifacts/16477596637" | jq -e --arg digest "sha256:$measured" \
  '.expired == false and .digest == $digest and .workflow_run.id == 48691773404 and .workflow_run.head_sha == "fb2d92d7694cdb9327f60ff814e70cb418702686"' >/dev/null
gh api "repos/$repo/actions/artifacts/16477596637/zip" > "$w/candidate.zip"
printf '%s  %s\n' "$measured" "$w/candidate.zip" | sha256sum -c -
unzip -p "$w/candidate.zip" "$manifest" > "$w/rc/$manifest"
unzip -p "$w/candidate.zip" "$asset" > "$w/rc/$asset"
gh release download model-hub-engine-v8.1.20-2 -R "$repo" -p "$manifest" -p "$asset" -D "$w/base"
gh release download v3.2.8 -R "$repo" -p avibe_os-3.2.8-py3-none-any.whl -D "$w"
printf '%s  %s\n' 71f37919f62ad76d4355ce6f226d288811a278a0b83250a9b7f9e0f3cb199d66 "$w/avibe_os-3.2.8-py3-none-any.whl" | sha256sum -c -
for side in base rc; do
  if [[ $side == rc ]]; then
    md=5548a38cfe1eeafe2b8e29c1383c2f3cb6f2915f83e2694343391312e7eb6a86
    ad=0ddc89310b5dd34cb0974bc5b391b8e290ca9ed266b871e106ace1da424d82b2
    elf=a3431fe1c62200dc77ab34a9f3958b6a390fbb2f1ee17995821690794ad9dd57
    size=52141837
    source=4713d20e
  else
    md=14fcc8588b0b1e8575b2320a6beb5c3bb92e3a262b3fa09c056817b56266b16d
    ad=2435ff96cd12c8d7f802dda15fc57540d88d736f1efb4d5e08b9548f0a6fa847
    elf=e8251b9e3005a24612a4f60893a2d0b3f4d1d4baa66a7437ce4300f43f48db33
    size=52090282
    source=9412b98edeba382f6fcd38203dc72104e3c9f5ad
  fi
  d="$w/$side"
  m="$d/$manifest"
  printf '%s  %s\n' "$md" "$m" "$ad" "$d/$asset" | sha256sum -c -
  test "$(stat -c %s "$d/$asset")" = "$size"
  jq -e --arg source "$source" --arg ad "$ad" --arg elf "$elf" --arg asset "$asset" --argjson size "$size" '
    (.source_sha|startswith($source)) and
    ([.assets[]|select(.platform=="linux-amd64" and .sha256==$ad and .binary_sha256==$elf and
      .size_bytes==$size and .bin_path=="cli-proxy-api" and (.url|endswith("/"+$asset)))]|length==1)
  ' "$m" >/dev/null
  test "$(tar -xOzf "$d/$asset" cli-proxy-api | sha256sum | cut -d' ' -f1)" = "$elf"
  printf '%s\n' "$elf" > "$d/binary-sha"
  jq --arg url "file://$d/$asset" '(.assets[] | select(.platform=="linux-amd64") | .url) = $url' "$m" > "$d/local.json"
  jq --arg side "$side" --arg digest "$md" '{side:$side,source_sha,manifest_sha256:$digest,asset:(.assets[]|select(.platform=="linux-amd64"))}' "$m" > "$w/evidence/$side-input.json"
done
