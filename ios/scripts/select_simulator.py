#!/usr/bin/env python3
"""Select the pinned iOS simulator UDID deterministically from ``simctl --json`` output."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys


PINNED_RUNTIME = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"
REHEARSAL_MODELS = {"iphone-18-pro-max": "iPhone 18 Pro Max", "iphone-17e": "iPhone 17e", "ipad-a16": "iPad (A16)"}
UUID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")


def select_rehearsal_simulator(token: str, inventory: Path, types: Path) -> str:
    """Mirror the Send probe's exact runtime/name/type inventory selection."""
    name = REHEARSAL_MODELS[token]
    type_rows = json.loads(types.read_bytes())["devicetypes"]
    identifiers = {row["identifier"] for row in type_rows if isinstance(row, dict) and row.get("name") == name}
    devices = json.loads(inventory.read_bytes())["devices"][PINNED_RUNTIME]
    candidates = sorted(
        row["udid"] for row in devices if isinstance(row, dict) and row.get("name") == name
        and row.get("isAvailable") is True and row.get("deviceTypeIdentifier") in identifiers
        and isinstance(row.get("udid"), str)
    )
    if not candidates or not UUID.fullmatch(candidates[0]):
        raise ValueError
    return candidates[0]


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
    if len(args) == 4 and args[0] == "rehearsal":
        try:
            device = select_rehearsal_simulator(args[1], Path(args[2]), Path(args[3]))
        except (KeyError, OSError, TypeError, ValueError):
            return 1
        print(device)
        return 0
    if len(args) != 1:
        raise SystemExit("Usage: select_simulator.py <simctl-devices-json>")
    runtime = os.environ.get("IOS_SIMULATOR_RUNTIME", "com.apple.CoreSimulator.SimRuntime.iOS-27-2")
    device = os.environ.get("IOS_SIMULATOR_DEVICE", "iPhone 18 Pro")
    print(select_simulator(Path(args[0]), runtime=runtime, device=device))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
