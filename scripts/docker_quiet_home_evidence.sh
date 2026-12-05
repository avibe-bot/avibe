#!/bin/bash
# Container evidence for the entry script's start order. A home of the quiet kind (see
# scripts/docker_quiet_home_seed.py) is started in a real container, from two fresh copies of the same seed,
# each a first start: it must read device_channel 1 on /api/version with no restart of anything.
# As a control, the same seed is started three times with the BASE branch's entry script copied into the
# image: the failure being fixed is a race (the page server comes up before the service has moved the home),
# so the control reads 0 when the race is lost and is reported, not required.
#
# Usage: scripts/docker_quiet_home_evidence.sh SEED_AVIBE_HOME   (the seed script prints that path)
# Env: BASE_REF (default origin/master) names the branch whose scripts/docker-entrypoint.sh is the control.
set -euo pipefail

SEED="$1"
IMAGE="${IMAGE:-avibe-quiet-home}"
CONTROL_IMAGE="$IMAGE-control"
RUNS="${RUNS:-2}"
CONTROL_RUNS="${CONTROL_RUNS:-3}"
BASE_REF="${BASE_REF:-origin/master}"
WORK="$(mktemp -d)"

docker build -t "$IMAGE" .

git show "$BASE_REF:scripts/docker-entrypoint.sh" > "$WORK/control-entrypoint.sh"
cat > "$WORK/Dockerfile" <<EOF
FROM $IMAGE
COPY control-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh
EOF
docker build -t "$CONTROL_IMAGE" "$WORK"

# One call from inside the container (the page server serves non-loopback callers only when they sign in):
# prints the HTTP status, then the body.
probe() {
    docker exec -i "$1" python - <<'PY' 2>/dev/null || true
import urllib.error, urllib.request
try:
    reply = urllib.request.urlopen("http://127.0.0.1:5123/api/version", timeout=3)
    code, body = reply.status, reply.read().decode()
except urllib.error.HTTPError as error:
    code, body = error.code, error.read().decode()
except Exception as error:
    code, body = 0, repr(error)
print(code, body)
PY
}

channel_of() {
    python3 -c 'import json,sys; print(json.loads(sys.argv[1].split(" ", 1)[1]).get("device_channel", "none"))' "$1" 2>/dev/null || echo none
}

# Starts one container from a fresh copy of the seed and waits up to $3 seconds for device_channel 1.
# Sets LAST_ANSWER (status and body), LAST_CHANNEL, and leaves the container stopped, its home in $home.
start_home() {
    local image="$1" name="$2" seconds="$3"
    home="$WORK/$name"
    cp -a "$SEED" "$home"
    docker rm -f "$name" >/dev/null 2>&1 || true
    docker run -d --name "$name" -v "$home:/data/avibe" "$image" full >/dev/null
    LAST_ANSWER=""
    LAST_CHANNEL=none
    local waited=0
    while [ "$waited" -lt "$seconds" ]; do
        LAST_ANSWER="$(probe "$name")"
        LAST_CHANNEL="$(channel_of "$LAST_ANSWER")"
        [ "$LAST_CHANNEL" = "1" ] && break
        sleep 2
        waited=$((waited + 2))
    done
    docker stop -t 10 "$name" >/dev/null 2>&1 || true
}

diagnostics() {
    local name="$1"
    echo "-- $name: container log (device and start lines)"
    docker logs "$name" 2>&1 | grep -iE "device|handoff|cutover|migrat|Starting|Waiting" | tail -30 || true
    echo "-- $name: runtime/ui_stderr.log"
    tail -20 "$home/runtime/ui_stderr.log" 2>/dev/null || echo "(none)"
    echo "-- $name: runtime/device-handoff.json"
    cat "$home/runtime/device-handoff.json" 2>/dev/null || echo "(none)"
    echo
    echo "-- $name: cut receipt (state/vibe.sqlite, state_meta device.storage.cut.v1)"
    python3 - "$home/state/vibe.sqlite" <<'PY' || true
import sqlite3, sys
try:
    db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
    row = db.execute("SELECT value_json FROM state_meta WHERE key = 'device.storage.cut.v1'").fetchone()
    print(row[0] if row else "(no receipt)")
except Exception as error:
    print("(unreadable:", error, ")")
PY
    docker rm -f "$name" >/dev/null 2>&1 || true
}

failed=0
for run in $(seq 1 "$RUNS"); do
    name="avibe-quiet-home-$run"
    start_home "$IMAGE" "$name" 240
    echo "==== run $run (fresh copy of the seed, first start): last /api/version -> $LAST_ANSWER"
    diagnostics "$name"
    case "$LAST_ANSWER" in
        "200 "*) ;;
        *) failed=1 ;;
    esac
    if [ "$LAST_CHANNEL" != "1" ]; then
        failed=1
        echo "run $run FAILED: device_channel read $LAST_CHANNEL, not 1" >&2
    else
        echo "run $run: HTTP 200, device_channel 1 at the first start"
    fi
done

for run in $(seq 1 "$CONTROL_RUNS"); do
    name="avibe-quiet-home-control-$run"
    start_home "$CONTROL_IMAGE" "$name" 90
    echo "==== control $run (the base branch's entry script, same seed): last /api/version -> $LAST_ANSWER"
    diagnostics "$name"
    if [ "$LAST_CHANNEL" = "1" ]; then
        echo "control $run: device_channel 1 (the race was not lost this time)"
    else
        echo "control $run: device_channel $LAST_CHANNEL (the race was lost, as the old script allows)"
    fi
done

exit "$failed"
