#!/bin/bash
set -e

cleanup() {
    python -c "
from vibe import runtime
runtime.stop_service()
runtime.stop_ui()
runtime.write_status('stopped', 'container shutdown')
"
}

trap cleanup EXIT INT TERM

start_ui_process() {
    local runtime_dir="$1"
    local ui_stdout="$runtime_dir/ui_stdout.log"
    local ui_stderr="$runtime_dir/ui_stderr.log"

    echo "Starting UI server on 0.0.0.0:${VIBE_UI_PORT:-5123}..." >&2
    (
        exec python -c "
from vibe.ui_server import run_ui_server
run_ui_server('0.0.0.0', ${VIBE_UI_PORT:-5123})
" > >(python -m vibe.log_sink "$ui_stdout") 2> >(python -m vibe.log_sink "$ui_stderr")
    ) >/dev/null 2>&1 &

    UI_PID=$!
    echo "$UI_PID" > "$runtime_dir/vibe-ui.pid"
}

resolve_runtime_dir() {
    python -c "
from config.paths import get_runtime_dir
print(get_runtime_dir())
"
}

write_runtime_status() {
    local state="$1"
    local detail="$2"
    local service_pid="${3:-None}"
    local ui_pid="${4:-None}"

    python -c "
from vibe import runtime
runtime.write_status('${state}', '${detail}', ${service_pid}, ${ui_pid})
"
}

read_runtime_service_pid() {
    local runtime_dir="$1"
    local pid_file="$runtime_dir/vibe.pid"

    if [ ! -f "$pid_file" ]; then
        return 1
    fi

    local runtime_pid
    runtime_pid="$(tr -d '[:space:]' < "$pid_file")"
    if [[ ! "$runtime_pid" =~ ^[0-9]+$ ]]; then
        return 1
    fi

    echo "$runtime_pid"
}

read_runtime_state() {
    local runtime_dir="$1"
    local status_file="$runtime_dir/status.json"

    if [ ! -f "$status_file" ]; then
        return 1
    fi

    python - "$status_file" <<'PY'
import json
import sys
from pathlib import Path

status_path = Path(sys.argv[1])
try:
    payload = json.loads(status_path.read_text(encoding="utf-8"))
except Exception:
    sys.exit(1)

state = payload.get("state")
if isinstance(state, str):
    print(state)
PY
}

wait_for_replacement_service_pid() {
    local runtime_dir="$1"
    local previous_pid="$2"
    local attempts=50

    while [ "$attempts" -gt 0 ]; do
        local runtime_pid=""
        runtime_pid="$(read_runtime_service_pid "$runtime_dir" 2>/dev/null || true)"
        if [ -n "$runtime_pid" ] && [ "$runtime_pid" != "$previous_pid" ] && kill -0 "$runtime_pid" 2>/dev/null; then
            echo "$runtime_pid"
            return 0
        fi
        sleep 0.1
        attempts=$((attempts - 1))
    done

    return 1
}

is_intentional_service_stop_state() {
    case "$1" in
        stopped|stopping|restarting|starting)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

# Adopt a service process other than the one being tracked: the process that replaced it. The same line and the
# same status whichever the supervisor notices first, the old one's death or the replacement's pid file.
adopt_service_pid() {
    local pid="$1"
    local ui_pid="$2"

    echo "Detected replacement service PID ${pid}, continuing supervisor loop." >&2 || true
    # Best effort, as it was while this ran in a command substitution (which errexit does not enter): a status
    # that cannot be written must not stop a container whose replacement service is alive.
    write_runtime_status "running" "service restarted in container" "$pid" "$ui_pid" || true
    SERVICE_PID="$pid"
}

# Keeps SERVICE_PID naming the live service, and leaves the container with the service's own exit code when it
# has died with nothing to replace it. Called in the supervisor's own shell, not in a command substitution: only
# the shell that started the service can ask for its exit status, and a subshell knows it only if this shell
# had already collected it before the subshell was forked, which made the code depend on a moment.
ensure_service_pid() {
    local runtime_dir="$1"
    local ui_pid="$2"
    local service_pid="${SERVICE_PID:-}"

    local current_runtime_pid=""
    current_runtime_pid="$(read_runtime_service_pid "$runtime_dir" 2>/dev/null || true)"
    if [ -n "$current_runtime_pid" ] && [ "$current_runtime_pid" != "$service_pid" ] && kill -0 "$current_runtime_pid" 2>/dev/null; then
        adopt_service_pid "$current_runtime_pid" "$ui_pid"
        return 0
    fi

    if kill -0 "$service_pid" 2>/dev/null; then
        return 0
    fi

    local replacement_pid=""
    replacement_pid="$(wait_for_replacement_service_pid "$runtime_dir" "$service_pid" 2>/dev/null || true)"
    if [ -n "$replacement_pid" ]; then
        adopt_service_pid "$replacement_pid" "$ui_pid"
        return 0
    fi

    local runtime_state=""
    runtime_state="$(read_runtime_state "$runtime_dir" 2>/dev/null || true)"
    if is_intentional_service_stop_state "$runtime_state"; then
        SERVICE_PID=""
        return 0
    fi

    local service_exit_code=1
    local wait_status=0
    if wait "$service_pid" 2>/dev/null; then
        wait_status=0
    else
        wait_status=$?
    fi
    if [ "$wait_status" -ne 127 ]; then
        service_exit_code="$wait_status"
    fi
    echo "Service exited unexpectedly (code: ${service_exit_code}), stopping container..." >&2 || true
    # Best effort: the container leaves with the service's own exit code, not with the status writer's.
    write_runtime_status "stopped" "service exited unexpectedly" "$service_pid" "$ui_pid" || true
    exit "$service_exit_code"
}

# Ensure runtime directories exist and seed the shared first-run config if missing
python -c "
from vibe import runtime
runtime.ensure_dirs()
runtime.ensure_config()
"

MODE="${1:-ui}"

case "$MODE" in
    ui)
        # Start only the UI server (foreground) - for API E2E testing
        echo "Starting UI server on 0.0.0.0:${VIBE_UI_PORT:-5123}..."
        exec python -c "
from vibe.ui_server import run_ui_server
run_ui_server('0.0.0.0', ${VIBE_UI_PORT:-5123})
"
        ;;
    full)
        # Start service + UI server under a lightweight supervisor loop
        RUNTIME_DIR="$(resolve_runtime_dir)"
        mkdir -p "$RUNTIME_DIR"
        # Decide before the service starts, as `vibe start` does: a home whose device storage has a move pending
        # is moved only when the service is ready before the UI server starts (vibe/docker_start.py). A failed
        # decision falls back to the old order; its error is kept beside the runtime files.
        UI_AFTER_SERVICE="$(python -m vibe.docker_start decide 2>>"$RUNTIME_DIR/docker-start.log" || echo 0)"
        echo "Starting service..."
        python main.py &
        SERVICE_PID=$!

        # Write PID for runtime tracking
        echo "$SERVICE_PID" > "$RUNTIME_DIR/vibe.pid"

        if [ "$UI_AFTER_SERVICE" = "1" ]; then
            echo "Waiting for the service to finish its device storage handoff before starting the UI server..." >&2
            # In the background, so that a stop signal is handled at once (the `wait` builtin returns on one).
            python -m vibe.docker_start wait "$SERVICE_PID" &
            WAITER=$!
            if wait "$WAITER"; then
                :
            else
                WAIT_STATUS=$?
                if [ "$WAIT_STATUS" -gt 128 ]; then
                    exit "$WAIT_STATUS"
                fi
                if ! kill -0 "$SERVICE_PID" 2>/dev/null; then
                    echo "Service stopped before it completed its device storage handoff, stopping container..." >&2
                    write_runtime_status "stopped" "service stopped during its device storage handoff" "$SERVICE_PID" "None"
                    exit 1
                fi
                # Slow, not dead: the UI server's admission lease already orders it behind a cut in progress.
                echo "Service has not finished its device storage handoff yet; starting the UI server anyway." >&2
            fi
        fi

        start_ui_process "$RUNTIME_DIR"

        write_runtime_status "running" "started" "$SERVICE_PID" "$UI_PID"

        while true; do
            CURRENT_UI_PID=""
            if [ -f "$RUNTIME_DIR/vibe-ui.pid" ]; then
                CURRENT_UI_PID="$(cat "$RUNTIME_DIR/vibe-ui.pid")"
            fi

            ensure_service_pid "$RUNTIME_DIR" "${CURRENT_UI_PID:-$UI_PID}"

            if [ -z "$CURRENT_UI_PID" ]; then
                start_ui_process "$RUNTIME_DIR"
                CURRENT_STATE="$(read_runtime_state "$RUNTIME_DIR" 2>/dev/null || true)"
                if [ -z "$CURRENT_STATE" ]; then
                    if [ -n "${SERVICE_PID:-}" ]; then
                        CURRENT_STATE="running"
                    else
                        CURRENT_STATE="stopped"
                    fi
                fi
                write_runtime_status "$CURRENT_STATE" "ui restarted" "${SERVICE_PID:-None}" "$UI_PID"
            elif ! kill -0 "$CURRENT_UI_PID" 2>/dev/null; then
                UI_EXIT_CODE=0
                wait "$CURRENT_UI_PID" 2>/dev/null || UI_EXIT_CODE=$?
                echo "UI server exited unexpectedly (code: ${UI_EXIT_CODE:-unknown}), restarting..."
                start_ui_process "$RUNTIME_DIR"
                CURRENT_STATE="$(read_runtime_state "$RUNTIME_DIR" 2>/dev/null || true)"
                if [ -z "$CURRENT_STATE" ]; then
                    if [ -n "${SERVICE_PID:-}" ]; then
                        CURRENT_STATE="running"
                    else
                        CURRENT_STATE="stopped"
                    fi
                fi
                write_runtime_status "$CURRENT_STATE" "ui restarted after crash" "${SERVICE_PID:-None}" "$UI_PID"
            fi

            sleep 1
        done
        ;;
    cli)
        # Run a vibe CLI command (e.g., docker run ... cli doctor)
        shift
        exec vibe "$@"
        ;;
    exec)
        # Run arbitrary command (for debugging)
        shift
        exec "$@"
        ;;
    *)
        echo "Usage: docker-entrypoint.sh {ui|full|cli|exec}"
        echo "  ui   - Start UI server only (default)"
        echo "  full - Start service + UI server"
        echo "  cli  - Run vibe CLI command"
        echo "  exec - Run arbitrary command"
        exit 1
        ;;
esac
