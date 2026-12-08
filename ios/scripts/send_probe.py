#!/usr/bin/env python3
"""Report one closed Send probe record per expected simulator, then enforce the gate."""

from __future__ import annotations

import re
import sys
from pathlib import Path

DEVICES = ("iphone-17e", "iphone-18-pro-max", "ipad-a16")
STAGES = (
    "setup", "unavailable", "simulator", "timeout", "test", "invalid", "config",
    "sign-in", "open-instance", "conversation", "composer", "keyboard", "send", "confirmation",
)
PREFIX = "[send-probe] "
BOOL = "true|false"
MAYBE = BOOL + "|unknown"
RECORD = re.compile(
    re.escape(PREFIX) + rf"device=(?P<device>{'|'.join(DEVICES)}) "
    rf"keyboard=(?P<keyboard>{BOOL}) send_found=(?P<found>{BOOL}) "
    rf"send_enabled=(?P<enabled>{BOOL}) send_hittable=(?P<hittable>{BOOL}) "
    rf"intersects_keyboard=(?P<intersects>{MAYBE}) inside_viewport=(?P<inside>{MAYBE}) "
    rf"tap=(?P<tap>hittable|coordinate|none) sent=(?P<sent>{MAYBE}) "
    r"verdict=(?P<verdict>reachable|covered|not_found|blocked)"
    rf"(?: stage=(?P<stage>{'|'.join(STAGES)}))?",
    re.ASCII,
)


def blocked(device: str, stage: str) -> str:
    return (
        f"{PREFIX}device={device} keyboard=false send_found=false send_enabled=false send_hittable=false "
        f"intersects_keyboard=unknown inside_viewport=unknown tap=none sent=unknown verdict=blocked stage={stage}"
    )


def validate(line: str, device: str) -> re.Match[str] | None:
    record = RECORD.fullmatch(line)
    if not record or record["device"] != device:
        return None
    verdict, tap, sent = (record[key] for key in ("verdict", "tap", "sent"))
    found, enabled, hittable, keyboard = (record[key] == "true" for key in ("found", "enabled", "hittable", "keyboard"))
    if (verdict == "blocked") != bool(record["stage"]):
        return None
    if not found and (enabled or hittable or record["inside"] != "unknown" or record["intersects"] != "unknown"):
        return None
    if tap == "none" and sent != "unknown":
        return None
    if tap != "none" and not (found and enabled and keyboard):
        return None
    if tap == "hittable" and not hittable:
        return None
    if tap == "coordinate" and (hittable or record["intersects"] != "false" or record["inside"] != "true"):
        return None
    if verdict == "reachable" and (tap != "hittable" or sent != "true"):
        return None
    if verdict == "covered" and (not (keyboard and found and enabled) or hittable):
        return None
    if verdict == "not_found" and (not keyboard or found):
        return None
    return record


def report(directory: Path) -> int:
    all_reachable = True
    for device in DEVICES:
        try:
            with (directory / f"{device}.record").open("rb") as source:
                # Only one ASCII line, at most 512 bytes. Keep CR, extra LF, etc. invalid.
                line = source.read(513).decode("ascii").removesuffix("\n")
            record = validate(line, device)
            output = line if record else blocked(device, "invalid")
        except FileNotFoundError:
            record, output = None, blocked(device, "setup")
        except (OSError, UnicodeError):
            record, output = None, blocked(device, "invalid")
        print(output)
        all_reachable &= record is not None and record["verdict"] == "reachable"
    print(f"{PREFIX}all_reachable={str(all_reachable).lower()}", flush=True)
    return 0 if all_reachable else 1


if __name__ == "__main__":
    raise SystemExit(report(Path(sys.argv[1])))
