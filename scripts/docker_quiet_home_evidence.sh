#!/bin/bash
# Container evidence for the entry script's start order: a home of the quiet kind (see
# scripts/docker_quiet_home_seed.py) is started in a real container, twice, and must read
# device_channel 1 on /api/version without any restart. The failure it guards was a race at every start.
#
# Usage: scripts/docker_quiet_home_evidence.sh SEED_AVIBE_HOME   (the seed script prints that path)
set -euo pipefail

SEED="$1"
IMAGE="${IMAGE:-avibe-quiet-home}"
RUNS="${RUNS:-2}"
WORK="$(mktemp -d)"

docker build -t "$IMAGE" .

for run in $(seq 1 "$RUNS"); do
    home="$WORK/run$run"
    cp -a "$SEED" "$home"
    name="avibe-quiet-home-$run"
    docker rm -f "$name" >/dev/null 2>&1 || true
    docker run -d --name "$name" -v "$home:/data/avibe" "$IMAGE" full >/dev/null
    first_start="$(docker inspect -f '{{.State.StartedAt}}' "$name")"
    ready=0
    answer=""
    for _ in $(seq 1 120); do
        # From inside the container: the page server answers non-loopback callers only when they sign in.
        answer="$(docker exec "$name" python -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:5123/api/version", timeout=3).read().decode())' 2>/dev/null || true)"
        if [ -n "$answer" ] && python3 -c 'import json,sys; sys.exit(0 if json.loads(sys.argv[1]).get("device_channel") == 1 else 1)' "$answer" 2>/dev/null; then
            ready=1
            break
        fi
        sleep 2
    done
    restarts="$(docker inspect -f '{{.RestartCount}}' "$name")"
    last_start="$(docker inspect -f '{{.State.StartedAt}}' "$name")"
    echo "---- run $run: ready=$ready restarts=$restarts last /api/version: $answer"
    docker logs "$name" 2>&1 | grep -iE "device|handoff|cutover|storage|migrat|Starting|Waiting" | tail -40
    docker rm -f "$name" >/dev/null
    if [ "$ready" != "1" ] || [ "$restarts" != "0" ] || [ "$first_start" != "$last_start" ]; then
        echo "run $run FAILED: device_channel did not read 1 on its own at the first start" >&2
        exit 1
    fi
    echo "run $run: device_channel 1 at the first start, no restart"
done
