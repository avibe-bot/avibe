#!/usr/bin/env python3
"""Print the closed-alphabet verdict for ``ios-real-instance-gate.yml``.

Used by an always-run step after ``Run RealInstanceGateUITests``. Everything printed is built
exclusively from fixed constants so instance names, hosts, IDs, emails, URLs, paths, or free text
can never reach the public workflow log or step summary:

* ``[gate] verdict=all_stages_passed legs=all``
* ``[gate] verdict=stages_01_03_passed legs=through_open_instance``
* ``[gate] verdict=failed stage=<01|02|03|04_05|unknown> legs=<all|through_open_instance|unknown>``
* ``[gate] note=device-channel legs not exercised`` (always appended when ``legs=through_open_instance``)

A ``through_open_instance`` run is never reported as a full gate pass and fails closed if the
sanitized test log does not prove stages 01-03 passed without running the 04-05 foreground loop.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import sys

VALID_LEGS = ("all", "through_open_instance")
VALID_STAGES = ("01", "02", "03", "04_05", "unknown")

PARTIAL_PASS_MARKER = "[real-gate] legs=through_open_instance stages_01_03_passed=true"
FULL_PASS_MARKER = "[real-gate] legs=all all_stages_passed=true"
FOREGROUND_ACTIVITY = "04-05-foreground-gate-loop"
NOT_EXERCISED_LINE = "[gate] note=device-channel legs not exercised"

_EXPLICIT_STAGE_RE = re.compile(r"Stage (0|1|2|3|4/5|4|5) \([^)\r\n]{1,40}\):")
_EXPLICIT_STAGE_MAP = {
    "0": "unknown",
    "1": "01",
    "2": "02",
    "3": "03",
    "4": "04_05",
    "5": "04_05",
    "4/5": "04_05",
}

_ACTIVITY_STAGE_RE = re.compile(
    r"(01-health-seed|02-sign-in|03-open-instance|04-05-foreground-gate-loop"
    r"|\[real-gate\] (?:linkedBeforeReactivation|reactivated|linkedAfterReactivation|coldRelaunched)=)"
)
_ACTIVITY_STAGE_MAP = {
    "01-health-seed": "01",
    "02-sign-in": "02",
    "03-open-instance": "03",
    "04-05-foreground-gate-loop": "04_05",
}


def normalize_legs(raw_legs: str | None) -> str:
    value = (raw_legs or "").strip()
    return value if value in VALID_LEGS else "unknown"


def detect_failed_stage(log_text: str | None) -> str:
    """Infer the failed stage from sanitized XCTest output using closed stage tokens only."""
    if not log_text:
        return "unknown"

    explicit_matches = list(_EXPLICIT_STAGE_RE.finditer(log_text))
    if explicit_matches:
        return _EXPLICIT_STAGE_MAP.get(explicit_matches[-1].group(1), "unknown")

    activity_matches = list(_ACTIVITY_STAGE_RE.finditer(log_text))
    if activity_matches:
        token = activity_matches[-1].group(1)
        if token.startswith("[real-gate] "):
            return "04_05"
        return _ACTIVITY_STAGE_MAP.get(token, "unknown")

    return "unknown"


def format_verdict(outcome: str | None, legs: str | None, log_text: str | None) -> tuple[list[str], int]:
    """Return ``(closed_alphabet_lines, exit_code)`` for one gate run."""
    closed_legs = normalize_legs(legs)
    norm_outcome = (outcome or "").strip().lower()
    text = log_text or ""

    if norm_outcome == "success":
        if closed_legs == "through_open_instance":
            has_partial_pass = PARTIAL_PASS_MARKER in text
            ran_foreground = (FOREGROUND_ACTIVITY in text) or (FULL_PASS_MARKER in text)
            if has_partial_pass and not ran_foreground:
                return (
                    [
                        "[gate] verdict=stages_01_03_passed legs=through_open_instance",
                        NOT_EXERCISED_LINE,
                    ],
                    0,
                )
            stage = detect_failed_stage(text)
            return (
                [
                    f"[gate] verdict=failed stage={stage} legs=through_open_instance",
                    NOT_EXERCISED_LINE,
                ],
                1,
            )

        if closed_legs == "all":
            saw_partial = ("legs=through_open_instance" in text) or ("stages_01_03_passed" in text)
            if text.strip() and not saw_partial:
                return (["[gate] verdict=all_stages_passed legs=all"], 0)
            return (["[gate] verdict=failed stage=unknown legs=all"], 1)

        return (["[gate] verdict=failed stage=unknown legs=unknown"], 1)

    stage = detect_failed_stage(text) if norm_outcome == "failure" else "unknown"
    lines = [f"[gate] verdict=failed stage={stage} legs={closed_legs}"]
    if closed_legs == "through_open_instance":
        lines.append(NOT_EXERCISED_LINE)
    return (lines, 0)


def _read_optional_log(log_path: str | None) -> str | None:
    if not log_path:
        return None
    path = Path(log_path)
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return None


def _append_summary(summary_path: str | None, lines: list[str]) -> None:
    if not summary_path:
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as handle:
            for line in lines:
                handle.write(f"{line}\n")
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    try:
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--outcome", default=os.environ.get("GATE_OUTCOME", ""))
        parser.add_argument("--legs", default=os.environ.get("GATE_LEGS", ""))
        parser.add_argument("--log", default=os.environ.get("GATE_LOG_PATH", ""))
        parser.add_argument("--summary-file", default=os.environ.get("GITHUB_STEP_SUMMARY", ""))
        args, _ = parser.parse_known_args(argv)

        log_text = _read_optional_log(args.log)
        lines, exit_code = format_verdict(args.outcome, args.legs, log_text)
        for line in lines:
            print(line)
        _append_summary(args.summary_file, lines)
        return exit_code
    except Exception:
        print("[gate] verdict=failed stage=unknown legs=unknown")
        if os.environ.get("GATE_LEGS", "").strip() == "through_open_instance":
            print(NOT_EXERCISED_LINE)
        return 1 if os.environ.get("GATE_OUTCOME", "").strip().lower() == "success" else 0


if __name__ == "__main__":
    sys.exit(main())
