#!/bin/bash
# Container evidence for the entry script's supervision, in a REAL container with the real page server. Only the
# service is a stand-in, a tiny script mounted over /app/main.py (the entry script runs `python main.py`).
#
#  (a) a service that dies within its first second: the container must leave with the service's own exit code (42).
#  (b) a service that is replaced (it names a new process in the runtime folder's vibe.pid and goes): the container
#      must keep running and its runtime status must name the replacement.
#
# Each case runs twice against this branch's entry script and must pass. The same cases run three times against
# the BASE branch's entry script as controls: they are a race on the old script (the exit code depended on a moment;
# the replacement was adopted silently when its pid file was seen first), so a control is reported, not required.
#
# Usage: scripts/docker_supervisor_evidence.sh      Env: BASE_REF (default origin/master), IMAGE, RUNS, CONTROL_RUNS
set -euo pipefail

IMAGE="${IMAGE:-avibe-supervisor}"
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

cat > "$WORK/main_dies.py" <<'PY'
import sys

sys.exit(42)
PY

cat > "$WORK/main_replaced.py" <<'PY'
import os
import subprocess
import sys
from pathlib import Path

child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3600)"], start_new_session=True)
runtime = Path(os.environ["AVIBE_HOME"]) / "runtime"
runtime.mkdir(parents=True, exist_ok=True)
(runtime / "vibe.pid").write_text(str(child.pid), encoding="utf-8")
sys.exit(0)
PY

# The runtime status the container wrote, as "<state> <service_pid> <detail>".
status_of() {
    docker exec "$1" python -c 'import json; d = json.load(open("/data/avibe/runtime/status.json")); print(d.get("state"), d.get("service_pid"), d.get("detail"))' 2>/dev/null || echo "none"
}

run_container() {
    local image="$1" name="$2" main="$3"
    docker rm -f "$name" >/dev/null 2>&1 || true
    mkdir -p "$WORK/$name-home"
    docker run -d --name "$name" -v "$WORK/$main:/app/main.py:ro" -v "$WORK/$name-home:/data/avibe" "$image" full >/dev/null
}

# (a) the exit code is the service's own.
case_dies() {
    local image="$1" name="$2"
    run_container "$image" "$name" main_dies.py
    local code
    code="$(timeout 180 docker wait "$name" || echo timeout)"
    echo "$name: container exited with $code (the service exits 42)"
    docker logs "$name" 2>&1 | grep -E "Service exited|Starting" | tail -5 || true
    docker rm -f "$name" >/dev/null 2>&1 || true
    [ "$code" = "42" ]
}

# (b) the container keeps running and its status names the replacement.
case_replaced() {
    local image="$1" name="$2" seconds="$3"
    run_container "$image" "$name" main_replaced.py
    local waited=0 named=0 status="none" replacement=""
    while [ "$waited" -lt "$seconds" ]; do
        replacement="$(docker exec "$name" cat /data/avibe/runtime/vibe.pid 2>/dev/null || true)"
        status="$(status_of "$name")"
        if [ -n "$replacement" ] && [ "$status" = "running $replacement service restarted in container" ]; then
            named=1
            break
        fi
        sleep 2
        waited=$((waited + 2))
    done
    local running
    running="$(docker inspect -f '{{.State.Running}}' "$name")"
    echo "$name: replacement=$replacement status='$status' container running=$running"
    docker logs "$name" 2>&1 | grep -E "Detected replacement|Service exited" | tail -5 || true
    docker rm -f "$name" >/dev/null 2>&1 || true
    [ "$named" = "1" ] && [ "$running" = "true" ]
}

failed=0
for run in $(seq 1 "$RUNS"); do
    case_dies "$IMAGE" "avibe-supervisor-dies-$run" || { echo "dies run $run FAILED" >&2; failed=1; }
    case_replaced "$IMAGE" "avibe-supervisor-replaced-$run" 120 || { echo "replaced run $run FAILED" >&2; failed=1; }
done

for run in $(seq 1 "$CONTROL_RUNS"); do
    case_dies "$CONTROL_IMAGE" "avibe-supervisor-control-dies-$run" \
        && echo "control dies $run: the base script also gave 42 (the race was not lost this time)" \
        || echo "control dies $run: the base script did NOT give the service's code"
    case_replaced "$CONTROL_IMAGE" "avibe-supervisor-control-replaced-$run" 30 \
        && echo "control replaced $run: the base script also named the replacement" \
        || echo "control replaced $run: the base script did NOT name the replacement"
done

exit "$failed"
