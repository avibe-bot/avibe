#!/usr/bin/env python3
"""Select the pinned iOS simulator UDID deterministically from ``simctl --json`` output."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time


UUID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
REHEARSAL_MODELS = {"iphone-17e": "iPhone 17e", "ipad-a16": "iPad (A16)"}


def select_simulator(inventory_path: Path, *, runtime: str, device: str, types_path: Path | None = None) -> str:
    data = json.loads(inventory_path.read_text(encoding="utf-8"))
    # Match the Send probe's pinned runtime, name, availability, and device type.
    identifiers = None if types_path is None else {
        kind["identifier"] for kind in json.loads(types_path.read_text(encoding="utf-8"))["devicetypes"]
        if kind["name"] == device
    }
    candidates = sorted(
        item["udid"]
        for item in data.get("devices", {}).get(runtime, [])
        if item.get("name") == device and item.get("isAvailable") is True and isinstance(item.get("udid"), str)
        and (identifiers is None or item.get("deviceTypeIdentifier") in identifiers)
    )
    if not candidates or (identifiers is not None and not UUID.fullmatch(candidates[0])):
        raise SystemExit(f"No available {device} simulator for {runtime}")
    return candidates[0]


class SimulatorCommands:
    def __init__(self):
        self.interrupted = False

    def interrupt(self, _signum, _frame):
        # Do not raise in Popen: it must return the new PID even if interrupted.
        self.interrupted = True

    def simctl(self, timeout: int, *args: str) -> bool:
        if self.interrupted:
            return False
        try:
            child = subprocess.Popen(["/usr/bin/xcrun", "simctl", *args], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            return False
        deadline = time.monotonic() + timeout
        try:
            while not self.interrupted:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    return child.wait(timeout=min(0.1, remaining)) == 0 and not self.interrupted
                except subprocess.TimeoutExpired:
                    continue
            return False
        finally:
            if child.returncode is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()

    def settle(self, seconds: int) -> None:
        deadline = time.monotonic() + seconds
        while not self.interrupted and (remaining := deadline - time.monotonic()) > 0:
            time.sleep(min(0.1, remaining))

    def run(self, action: str, udid: str) -> int:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, self.interrupt)
        timeout = 8 if action == "cleanup-quick" else 30
        self.simctl(timeout, "shutdown", udid)
        erased = self.simctl(timeout, "erase", udid)
        if not erased and not self.interrupted:
            # CoreSimulator can still be shutting down after the command returns.
            self.settle(5)
            self.simctl(timeout, "shutdown", udid)
            erased = self.simctl(timeout, "erase", udid)
        if self.interrupted:
            return 1
        if not erased:
            print("[rehearsal] simulator=erase_failed")
            return 1
        if action == "prepare" and not self.simctl(150, "bootstatus", udid, "-b"):
            if not self.interrupted:
                print("[rehearsal] simulator=boot_failed")
            return 1
        return int(self.interrupted)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 4 and args[0] == "rehearsal":
        token, inventory, types = args[1:]
        if token not in REHEARSAL_MODELS:
            return 1
        print(select_simulator(Path(inventory), types_path=Path(types),
                               runtime="com.apple.CoreSimulator.SimRuntime.iOS-27-2", device=REHEARSAL_MODELS[token]))
        return 0
    if len(args) == 2 and args[0] in {"prepare", "cleanup", "cleanup-quick"}:
        action, udid = args
        if not UUID.fullmatch(udid):
            return 1
        return SimulatorCommands().run(action, udid)
    if len(args) != 1:
        raise SystemExit("Usage: select_simulator.py <simctl-devices-json>")
    runtime = os.environ.get("IOS_SIMULATOR_RUNTIME", "com.apple.CoreSimulator.SimRuntime.iOS-27-2")
    device = os.environ.get("IOS_SIMULATOR_DEVICE", "iPhone 18 Pro")
    print(select_simulator(Path(args[0]), runtime=runtime, device=device))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
