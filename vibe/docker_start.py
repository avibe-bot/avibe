"""The container entry script's two device-storage start decisions, the same ones ``vibe start`` takes.

A home whose Health file exists but holds no phone and no Health day is moved only when the service
starts before the page server (vibe/cli.py ``start``). The container's entry script starts both itself,
so it asks here, before it starts the service, whether a move is pending, and then waits for the service
to finish preparing before it starts the page server. Nothing else about its supervision changes.

``python -m vibe.docker_start decide`` prints ``1`` when the page server must wait for the service, else ``0``.
``python -m vibe.docker_start wait PID`` exits 0 once the service has finished starting, else 1.
"""

from __future__ import annotations

import sys


def ui_after_service() -> bool:
    """Decided before the service is spawned: it may hold the registry writer as soon as it is up."""
    from vibe import device_cutover_handoff

    return device_cutover_handoff.pending_file_move_before_ui()


def wait_for_service(service_pid: int) -> bool:
    from vibe import device_cutover_handoff

    try:
        device_cutover_handoff.service_ready_before_ui(service_pid)
    except device_cutover_handoff.DeviceNotReady:
        return False
    return True


def main(argv: list[str]) -> int:
    if argv == ["decide"]:
        print(1 if ui_after_service() else 0)
        return 0
    if len(argv) == 2 and argv[0] == "wait" and argv[1].isdigit():
        return 0 if wait_for_service(int(argv[1])) else 1
    print("usage: python -m vibe.docker_start decide | wait PID", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
