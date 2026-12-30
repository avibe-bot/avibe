#!/bin/bash
# renumber.sh WHEEL_DIR OUT: the CI wheel, which calls itself 3.0.99rc1, as 3.3.0; nothing else in it changes
set -euo pipefail
T=$(mktemp -d); uvx -q wheel unpack -d "$T" "$1"/*.whl; D=$(ls -d "$T"/avibe_os-*); OLD=$(basename "$D" | sed 's/avibe_os-//')
grep -rl --include=_version.py --fixed-strings "$OLD" "$D" | xargs -r sed -i "s/$OLD/3.3.0/g"
sed -i "s/^Version: $OLD\$/Version: 3.3.0/" "$D"/avibe_os-*.dist-info/METADATA; mv "$D"/avibe_os-*.dist-info "$D/avibe_os-3.3.0.dist-info"
mkdir -p "$2"; uvx -q wheel pack -d "$2" "$D"; ls -l "$2"
