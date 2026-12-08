#!/usr/bin/env python3
"""Report one closed Send probe record per expected simulator, then enforce the gate."""

from __future__ import annotations

import re
import sys
from pathlib import Path

DEVICES = ("iphone-17e", "iphone-18-pro-max", "ipad-a16")
SIMULATOR_STAGES = (
    "simulator_target", "simulator_erase", "simulator_boot", "simulator_boot_timeout",
)
CONVERSATION_STAGES = ("main_bot_tab", "conversation_marker")
PAGE_DIAG_STAGES = ("conversation_marker", "composer")
BAR_KINDS = (
    "back", "switch-bot", "actions", "attach", "voice", "send",
    "main-bot", "new", "inbox", "workbench", "projects", "capabilities", "apps", "settings", "account",
)
BAR_KIND_ORDER = {kind: idx for idx, kind in enumerate(BAR_KINDS)}
STAGES = (
    "setup", "unavailable", *SIMULATOR_STAGES, "timeout", "test", "invalid", "config", "geometry",
    "sign-in", "open-instance", *CONVERSATION_STAGES, "composer", "keyboard", "send", "confirmation",
)
PRE_GEOMETRY_STAGES = frozenset({
    "setup", "unavailable", *SIMULATOR_STAGES, "timeout", "test", "invalid", "config", "geometry",
})
PREFIX = "[send-probe] "
BOOL = "true|false"
MAYBE = BOOL + "|unknown"
BAR_KIND_EXPR = "|".join(BAR_KINDS)
BAR_KINDS_EXPR = rf"none|(?:{BAR_KIND_EXPR})(?:,(?:{BAR_KIND_EXPR})){{0,8}}"
RECORD = re.compile(
    re.escape(PREFIX) + rf"device=(?P<device>{'|'.join(DEVICES)}) "
    rf"keyboard=(?P<keyboard>{BOOL}) send_found=(?P<found>{BOOL}) "
    rf"send_enabled=(?P<enabled>{BOOL}) send_hittable=(?P<hittable>{BOOL}) "
    rf"intersects_keyboard=(?P<intersects>{MAYBE}) inside_viewport=(?P<inside>{MAYBE}) "
    rf"tap=(?P<tap>hittable|coordinate|none) sent=(?P<sent>{MAYBE}) "
    r"screen_w=(?P<screen_w>0|[1-9][0-9]{0,3}) screen_h=(?P<screen_h>0|[1-9][0-9]{0,3})"
    rf"(?: conversation_marker=(?P<conversation_marker>{BOOL}))? "
    r"verdict=(?P<verdict>reachable|covered|not_found|blocked)"
    rf"(?: stage=(?P<stage>{'|'.join(STAGES)}))?"
    r"(?: main_bot_buttons=(?P<main_bot_buttons>[0-9]) bar_buttons=(?P<bar_buttons>0|[1-9][0-9]?))?"
    rf"(?: bar_kinds=(?P<bar_kinds>{BAR_KINDS_EXPR}) "
    rf"composer_exists=(?P<composer_exists>{BOOL}) keyboard_up=(?P<keyboard_up>{BOOL}))?",
    re.ASCII,
)


def blocked(device: str, stage: str) -> str:
    return (
        f"{PREFIX}device={device} keyboard=false send_found=false send_enabled=false send_hittable=false "
        f"intersects_keyboard=unknown inside_viewport=unknown tap=none sent=unknown "
        f"screen_w=0 screen_h=0 verdict=blocked stage={stage}"
    )


def validate(line: str, device: str) -> re.Match[str] | None:
    record = RECORD.fullmatch(line)
    if not record or record["device"] != device:
        return None
    verdict, tap, sent = (record[key] for key in ("verdict", "tap", "sent"))
    found, enabled, hittable, keyboard = (record[key] == "true" for key in ("found", "enabled", "hittable", "keyboard"))
    stage = record["stage"]
    if (verdict == "blocked") != bool(stage):
        return None
    if stage == "conversation_marker" and record["conversation_marker"] == "true":
        return None
    has_conversation_counts = record["main_bot_buttons"] is not None
    has_page_diag = record["bar_kinds"] is not None
    if has_conversation_counts and stage not in CONVERSATION_STAGES:
        return None
    if has_page_diag and stage not in PAGE_DIAG_STAGES:
        return None
    if stage == "conversation_marker" and has_conversation_counts != has_page_diag:
        return None
    if has_page_diag:
        bar_kinds = record["bar_kinds"]
        if bar_kinds != "none":
            tokens = bar_kinds.split(",")
            order = [BAR_KIND_ORDER[token] for token in tokens]
            if order != sorted(order) or len(order) != len(set(order)):
                return None
        if has_conversation_counts and int(record["bar_buttons"]) == 0 and bar_kinds != "none":
            return None
    width, height = int(record["screen_w"]), int(record["screen_h"])
    if (width, height) == (0, 0):
        if verdict != "blocked" or stage not in PRE_GEOMETRY_STAGES:
            return None
    elif not 0 < width < height <= 4096:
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


def validate_stream(device: str) -> int:
    try:
        line = sys.stdin.buffer.read(513).decode("ascii").removesuffix("\n")
    except (OSError, UnicodeError):
        return 1
    return 0 if validate(line, device) is not None else 1


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--validate":
        raise SystemExit(validate_stream(sys.argv[2]))
    raise SystemExit(report(Path(sys.argv[1])))
