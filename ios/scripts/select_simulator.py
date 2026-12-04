#!/usr/bin/env python3
"""Select the pinned iOS simulator UDID deterministically from ``simctl --json`` output."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys


def select_simulator(inventory_path: Path, *, runtime: str, device: str) -> str:
    data = json.loads(inventory_path.read_text(encoding="utf-8"))
    candidates = sorted(
        item["udid"]
        for item in data.get("devices", {}).get(runtime, [])
        if item.get("name") == device and item.get("isAvailable") is True and isinstance(item.get("udid"), str)
    )
    if not candidates:
        raise SystemExit(f"No available {device} simulator for {runtime}")
    return candidates[0]


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        raise SystemExit("Usage: select_simulator.py <simctl-devices-json>")
    runtime = os.environ.get("IOS_SIMULATOR_RUNTIME", "com.apple.CoreSimulator.SimRuntime.iOS-27-2")
    device = os.environ.get("IOS_SIMULATOR_DEVICE", "iPhone 18 Pro")
    print(select_simulator(Path(args[0]), runtime=runtime, device=device))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
