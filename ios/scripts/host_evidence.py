#!/usr/bin/env python3
"""Print closed-alphabet host evidence to the public log after a failed iOS real-instance run.

Used by an always-run step of ``ios-real-instance-gate.yml`` and ``ios-health-recording.yml`` that
runs only when the test step failed. Everything printed is prefixed ``[host-evidence] `` and is built
from a fixed vocabulary:

* the simulator runtime's product name and version (charset ``[A-Za-z0-9_. ()-]``, 60 characters);
* App unified-log lines, ONLY through an allowlist of exact message templates (``TEMPLATES``): a line
  is kept when, after the timestamp/process prefix is stripped, its whole message equals one template
  with integer, ``true``/``false`` or closed-word (``WORDS``) placeholders. Only the template name and
  the captured values are printed, never the line itself;
* the NAMES and modification times of the host's WebKit Networking crash reports in the job window:
  only a name that matches the modern ``[com.apple.]WebKit.Networking-YYYY-MM-DD-HHMMSS[-N].ips`` whole
  (ASCII digits) is printed; any other name (an older ``.crash`` name can carry the host name) is only
  counted as ``other names=<n>``. No contents.

The script never fails its job and never prints an exception text: any error prints an
``unavailable`` line. Nothing is uploaded.

Environment: ``SIMULATOR_ID`` (the workflow's simulator), ``EVIDENCE_WINDOW_SECONDS`` (crash-report
window), ``CRASH_REPORT_DIR`` (tests only).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

PREFIX = "[host-evidence] "
APP_SUBSYSTEM = "bot.avibe.ios"
RUNTIME_IDENTIFIER = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"

VERSION_UNSAFE = re.compile(r"[^A-Za-z0-9_. ()-]")
VERSION_LIMIT = 60
MAX_LOG_LINES = 20
MAX_CRASH_NAMES = 5

# The exact messages of the App's `Logger` calls that carry only fixed text, integers and booleans.
# name -> (regex that must match the WHOLE message, App source it comes from)
#   direct late_route:    DirectPathController.swift `addLateRoute`, notice
#                         "Direct path: the first bind was confirmed after the first load, <ms> ms after it started"
#   direct host_bypassed: DirectPathController.swift `bypassListener`, notice
#                         "Direct path: a host the listener could not carry loads by WebKit's own path"
#   direct debug_open:    DirectPathController.swift `prepareRoute`, notice, DEBUG builds only
#                         "Direct path: debug open route_before_first_load=<0|1> webkit_mode=<0|1>"
#   runtime awaiting_user: AwaitingUserDiagnostics.swift `AwaitingUserLine.text`, notice, when an open
#                         switches to awaiting the user (cookie presence read by name and domain only)
#                         "Runtime open: awaiting the user: store_current=<bool> b_has_avibe_session=<bool>
#                          b_has_sb_auth=<bool> route_writes_during_open=<n> late_route=<bool>"
#   cookie probe:         AwaitingUserDiagnostics.swift `CookieExperiment.probe`, notice, DEBUG builds only
#                         "Cookie probe: point=<signin|tap|before_first_load> b_has_avibe_session=<0|1>
#                          b_has_sb_auth=<0|1> cp_cookies=<0..99>"
#   cookie flush_done / flush_missed: `CookieExperiment.flush`, notice, DEBUG builds only
#                         "Cookie flush: point=<point> done ms=<n>", "Cookie flush: point=<point> <timeout|unavailable>"
#   session probe:        `CookieExperiment.sessionProbe`, notice, DEBUG builds only
#                         "Session probe: status=<200|401|other> ms=<n>"
# Not added (their text can carry free text): `Direct path: listener failure: <reason>; ...`, the
# `Direct connection:` and `Direct relays closed` lines, and every other logger call.
TEMPLATES: dict[str, re.Pattern[str]] = {
    "direct late_route": re.compile(
        r"Direct path: the first bind was confirmed after the first load, (?P<ms>[0-9]{1,9}) ms after it started"
    ),
    "direct host_bypassed": re.compile(
        r"Direct path: a host the listener could not carry loads by WebKit.s own path"
    ),
    "direct debug_open": re.compile(
        r"Direct path: debug open route_before_first_load=(?P<route_before_first_load>[01]) "
        r"webkit_mode=(?P<webkit_mode>[01])"
    ),
    "runtime awaiting_user": re.compile(
        r"Runtime open: awaiting the user: store_current=(?P<store_current>true|false) "
        r"b_has_avibe_session=(?P<b_has_avibe_session>true|false) b_has_sb_auth=(?P<b_has_sb_auth>true|false) "
        r"route_writes_during_open=(?P<route_writes_during_open>[0-9]{1,6}) late_route=(?P<late_route>true|false)"
    ),
    "cookie probe": re.compile(
        r"Cookie probe: point=(?P<point>signin|tap|before_first_load) b_has_avibe_session=(?P<b_has_avibe_session>[01]) "
        r"b_has_sb_auth=(?P<b_has_sb_auth>[01]) cp_cookies=(?P<cp_cookies>[0-9]{1,2})"
    ),
    "cookie flush_done": re.compile(
        r"Cookie flush: point=(?P<point>signin|tap|before_first_load) done ms=(?P<ms>[0-9]{1,6})"
    ),
    "cookie flush_missed": re.compile(
        r"Cookie flush: point=(?P<point>signin|tap|before_first_load) (?P<outcome>timeout|unavailable)"
    ),
    "session probe": re.compile(r"Session probe: status=(?P<status>200|401|other) ms=(?P<ms>[0-9]{1,6})"),
}
BOOLEANS = ("true", "false")
# The words a template's closed alternatives may capture; every other value is an integer.
WORDS = ("signin", "tap", "before_first_load", "timeout", "unavailable", "other")

# `log show --style compact`: "<date> <time>[<zone>] <type> <process>[<pid>:<tid>] [<subsystem>:<category>] <message>".
# The subsystem group is required and must be the App's: a line from anything else prints nothing.
LINE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]+(?:[+-][0-9]{4})? +\S+ +[^\[\]\s]+\[[0-9]+:[0-9a-fA-F]+\] "
    r"\[(?P<subsystem>[A-Za-z0-9_.-]+):[A-Za-z0-9_.-]+\] (?P<message>.*)$"
)


def out(line: str) -> None:
    print(PREFIX + line, flush=True)


def clean_version(value: object) -> str:
    return VERSION_UNSAFE.sub("", str(value))[:VERSION_LIMIT]


def runtime_version(runtimes_json: str, identifier: str = RUNTIME_IDENTIFIER) -> str | None:
    """`<name> (<version> <build>)` of the pinned runtime from `simctl list runtimes --json`, cleaned."""
    for runtime in json.loads(runtimes_json).get("runtimes", []):
        if runtime.get("identifier") == identifier:
            name = clean_version(runtime.get("name", ""))
            detail = clean_version(f"{runtime.get('version', '')} {runtime.get('buildversion', '')}".strip())
            return clean_version(f"{name} ({detail})")
    return None


def template_lines(log_text: str, limit: int | None = MAX_LOG_LINES) -> list[str]:
    """The allowlisted App log lines as `<template name> [<field>=<n|true|false> ...]`; nothing else is
    ever returned. At most `limit` lines (`None`: every one, for a caller that only reads and counts
    them and prints its own bounded summary)."""
    kept: list[str] = []
    for raw in log_text.splitlines():
        match = LINE.match(raw)
        if not match or match.group("subsystem") != APP_SUBSYSTEM:
            continue
        message = match.group("message").rstrip()
        for name, pattern in TEMPLATES.items():
            found = pattern.fullmatch(message)
            if found:
                values = {key: value if value in BOOLEANS or value in WORDS else int(value)
                          for key, value in found.groupdict().items()}
                kept.append(" ".join([name] + [f"{key}={value}" for key, value in values.items()]))
                break
        if limit is not None and len(kept) >= limit:
            break
    return kept


# Only the modern report name `[com.apple.]WebKit.Networking-YYYY-MM-DD-HHMMSS[-N].ips` is ever printed,
# matched whole with ASCII digits; any other name (an older `.crash` name that carries the host name, a
# hostile name, another extension) is only counted, never printed.
CRASH_NAME = re.compile(r"(?:com\.apple\.)?WebKit\.Networking-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{6}(?:-[0-9]{1,6})?\.ips")


def crash_names(directory: Path, now: float, window_seconds: int) -> tuple[list[tuple[str, int]], int]:
    """(matching (name, mtime) newest first, count of other Networking files) inside the window."""
    found: list[tuple[int, str]] = []
    other = 0
    if directory.is_dir():
        for path in directory.glob("*WebKit.Networking*"):
            try:
                modified = path.stat().st_mtime
            except OSError:
                continue
            if now - modified > window_seconds:
                continue
            if CRASH_NAME.fullmatch(path.name):
                found.append((int(modified), path.name))
            else:
                other += 1
    found.sort(reverse=True)
    return [(name, modified) for modified, name in found[:MAX_CRASH_NAMES]], min(other, 999)


def log_last_argument(window_seconds: int) -> str:
    """`--last` value covering the whole job window: whole minutes, at least 1 and at most 24 hours."""
    minutes = -(-max(window_seconds, 0) // 60)
    return f"{min(max(minutes, 1), 1440)}m"


def _run(command: list[str]) -> str:
    done = subprocess.run(command, capture_output=True, text=True, timeout=90, check=True)
    return done.stdout


def main() -> int:
    try:
        window = int(os.environ.get("EVIDENCE_WINDOW_SECONDS", "")) if os.environ.get("EVIDENCE_WINDOW_SECONDS") else 3600
    except ValueError:
        window = 3600
    simulator = os.environ.get("SIMULATOR_ID", "")

    try:
        version = runtime_version(_run(["xcrun", "simctl", "list", "runtimes", "--json"]))
        out(f"simulator runtime {version}" if version else "simulator runtime: unavailable")
    except Exception:  # noqa: BLE001 - never print an exception text
        out("simulator runtime: unavailable")

    try:
        if not re.fullmatch(r"[0-9A-Fa-f-]{36}", simulator):
            raise ValueError
        log = _run(
            [
                "xcrun", "simctl", "spawn", simulator, "log", "show", "--last", log_last_argument(window), "--style", "compact",
                "--predicate", f'subsystem == "{APP_SUBSYSTEM}"',
            ]
        )
        lines = template_lines(log)
        if lines:
            for line in lines:
                out(line)
        else:
            out("unified log: no allowlisted line")
    except Exception:  # noqa: BLE001 - never print an exception text
        out("unified log: unavailable")

    try:
        root = Path(os.environ.get("CRASH_REPORT_DIR") or Path.home() / "Library/Logs/DiagnosticReports")
        names, other = crash_names(root, time.time(), window)
        for name, modified in names:
            out(f"networking crash report name={name} mtime={modified}")
        if other:
            out(f"networking crash reports other names={other}")
        if not names and not other:
            out("networking crash reports: none")
    except Exception:  # noqa: BLE001 - never print an exception text
        out("networking crash reports: unavailable")
    return 0


if __name__ == "__main__":
    sys.exit(main())
