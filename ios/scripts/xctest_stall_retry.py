#!/usr/bin/env python3
"""Decide whether a failed XCTest run failed only through the simulator's stalls.

On GitHub's hosted xcode-27 runner the iOS 27.2 simulator stalls WebKit's own
processes now and then: a WebContent or GPU process takes 30-40 s to launch, or
WebKit reports it unresponsive and kills it, or the whole simulator says nothing
for two minutes. A test whose wait runs through such a stall fails at its own
bound, and the same test on the same head passes on the next run.

``rerun``: given the log of one ``xcodebuild test`` run, this writes the
``-only-testing:`` arguments that run every failed test once more to ``--out``,
one per line, and exits 0, only when the run completed, no test process
crashed or was restarted, at most ``--max-tests`` tests failed, and every
failed test either (a) failed first on a wait that ran out after a simulator
stall in its own lines (slow WebKit process launch, unresponsive WebKit
process, slow App bootstrap, or >= 120 s of OSLog silence before the failure
or across the unstamped first error line before fixture teardown), or (b) is a
``DirectPathAppTests`` test whose first failure is an assertion or wait after
both a WebContent stall and an auth-document readiness deadline failure in its
own earlier lines. Anything else exits 1 with the reason: that failure stands.

RC isolated stall-retry (``rc_stalled_failures``):
  - At most 1 failed test in a completed ``test-without-building`` run, with
    a recognized bootstrap/wait timeout as its first failure (never an
    assertion, never an auth-document assertion rescue).
  - For ``GPU`` and ``WebContent`` process launch stalls (whether printed
    before or after the first failure line), attribution requires exact
    same-clock structured XCTest event timestamps from the same run's
    ``.xcresult`` bundle:
      * ``test_start`` from ``xcresult:ActivityLogUnitTestSection.startTime``
        (XCTest's structured ``Test Case ... started`` timestamp, never the
        first OSLog line or GitHub Actions console arrival time);
      * ``first_failure_time`` from
        ``xcresult:ActionTestSummary.failureSummaries[0].timestamp`` (verified
        against the failing test's first error message);
      * ``launch_end = printed_time`` from the OSLog line timestamp on the
        same host/simulator UTC wall clock;
      * ``launch_start = launch_end - duration``;
      * Exact 4-condition conjunction (zero millisecond tolerance; neither
        ``launch_start <= test_start`` nor ``launch_start > test_start`` is
        required):
          1. ``duration >= 20.0 s``
          2. ``launch_end > test_start``
          3. ``launch_start <= first_failure_time``
          4. ``launch_end <= first_failure_time + 60.0 s``
      * Same host ``Process[PID]`` observed in the failing test before its
        first error (and matching ``host_process`` from ``xcresult`` when
        present), same run/attempt, and missing/ambiguous timestamps or host
        attribution always fail closed (never guessed).

Each stalled test is written as a ``::warning::`` annotation, followed by the
log lines that matched, and as a line of the job summary, so a test that
passes only on its second run still shows on the run with its evidence. The
matched lines also go to ``--evidence``, which the workflow uploads as the
``ios-simulator-stall`` artifact.

``count``: how many workflow runs reran an ios-shell test after a stall, per
week, from those artifacts (``gh`` signed in). A second attempt of a run
replaces the first one's artifact, so each run counts once; the evidence names
its attempt.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
from typing import Any, Callable
import zipfile

# A process WebKit launched for the App took this long to come up. The stalls
# behind failed tests took 28-41 s (or 130-152 s on heavy stalls); a passing
# test can also see one, so a stall alone proves nothing. In RC mode, GPU and
# WebContent launches qualify only when all 4 exact inequalities hold against
# structured xcresult event timestamps (test_start and first_failure_time) on
# the same UTC wall clock with zero millisecond tolerance, on the same host
# Process[PID], and only when the first failure is a wait/bootstrap timeout.
LAUNCH_STALL_SECONDS = 20.0
LAUNCH_STALL_SECONDS_DEC = Decimal("20")
POST_FAILURE_LAUNCH_WINDOW_SECONDS = 60.0
POST_FAILURE_LAUNCH_WINDOW_SECONDS_DEC = Decimal("60")
_STRUCTURED_LAUNCH_PROCESSES = frozenset({"GPU", "WebContent"})
XCRESULT_TIMING_SCHEMA_VERSION = 1
XCRESULT_CLOCK_NAME = "utc_wall_clock"
XCRESULT_TEST_START_SOURCE = "xcresult:ActivityLogUnitTestSection.startTime"
XCRESULT_FIRST_FAILURE_SOURCE = "xcresult:ActionTestSummary.failureSummaries[0].timestamp"
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
# The test fixture's App took this long to settle its account bootstrap; the
# stalled ones behind failed tests took 120-126 s.
BOOTSTRAP_STALL_SECONDS = 60.0
# The whole test process emitted no OSLog line for at least this long.
SILENCE_STALL_SECONDS = 120.0
# The hidden auth document's readiness deadline is 120 s. When WebContent
# stalls during any DirectPathAppTests test, that deadline fires and leaves
# the App in the wrong account/route state, so the first failure can be an
# assertion rather than a wait timeout.
AUTH_DOCUMENT_STALL_MS = 100_000
_AUTH_DOCUMENT_STALL_CLASS = "DirectPathAppTests"
_AUTH_DOCUMENT_FAILED = re.compile(
    r"\[auth-transport\] auth document failed: .+ after (?P<ms>\d+) ms\b"
)
_ASSERTION_FAILURE = re.compile(
    r": error: -\[[^\]]+\] : (?:XCTAssert\w* failed\b|XCTUnwrap failed\b|failed(?: - |$))"
)
_FIXTURE_PREFIX = "[iOS fixture] "

_CASE = re.compile(
    r"Test Case '-\[(?P<target>\w+)\.(?P<cls>\w+) (?P<method>\w+)\]' "
    r"(?P<event>started|passed|failed|skipped)"
    r"(?: \((?P<duration>\d+(?:\.\d+)?) seconds\))?"
)
_LAUNCH = re.compile(
    r"\b(?P<process>WebContent|GPU|Networking) process \(0x[0-9a-f]+\) "
    r"took (?P<seconds>\d+(?:\.\d+)?) seconds to launch"
)
_UNRESPONSIVE = re.compile(r"\b(?P<process>\w+)ProcessProxy::didBecomeUnresponsive\b")
_BOOTSTRAP = re.compile(
    r"\[iOS fixture\] stage=bootstrap settled, elapsed=(?P<seconds>\d+(?:\.\d+)?) seconds"
)
# A test's own failure line, and the failures that are a wait running out:
# XCTest's expectation timeout, the tests' `eventually`, and the App
# fixture's bootstrap wait. Any other first failure (an assertion, a thrown
# error) stands whatever the log shows around it.
_ERROR = ": error: -["
_ERROR_OF = re.compile(r": error: -\[(?P<target>\w+)\.(?P<cls>\w+) (?P<method>\w+)\]")
_ERROR_WITH_MESSAGE = re.compile(
    r": error: -\[(?P<target>\w+)\.(?P<cls>\w+) (?P<method>\w+)\] : (?P<message>.*)$"
)
_WAIT_RAN_OUT = re.compile(
    r"Asynchronous wait failed: Exceeded timeout|The condition did not become true within"
)
# The fixture's failure also reports a bootstrap that settled quickly on the
# wrong state; only one that took the stall's time is a wait that ran out.
_FIXTURE_WAIT = re.compile(
    r"The signed-in fixture (?:did not bootstrap|settled on another state): "
    r"stage=bootstrap settled, elapsed=(?P<seconds>\d+(?:\.\d+)?) seconds"
)
_RUN_ENDED = "Test Suite 'All tests' failed"
# PRs use test-without-building. Only XCTest's outer suite record followed by
# xcodebuild's own verdict completes a selected run. Raw tee output has no
# prefix; downloaded Actions logs prefix each line with an RFC3339 timestamp.
_ACTIONS_STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ")
_SELECTED_END = re.compile(r"Test Suite 'Selected tests' failed at \d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+\.")
_EXECUTE_FAILED = "** TEST EXECUTE FAILED **"
_DRIVER_ERROR = re.compile(r"^\s*(?:xcodebuild:\s*)?(?:fatal\s+)?error:", re.I)
_FILE_ERROR = re.compile(r":\d+(?::\d+)?:\s*(?:fatal\s+)?error:", re.I)
_OSLOG_STAMP = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+[+-]\d{4}"
# Anchor to the start of the unprefixed log line and require a following space,
# so concurrent OSLog writes spliced mid-offset (e.g. "+002026-...") or dates
# embedded in log bodies cannot fabricate a timezone jump.
_OSLOG_LINE_STAMP = re.compile(rf"^(?P<stamp>{_OSLOG_STAMP}) ")
_OSLOG_LINE_HEADER = re.compile(rf"^(?P<stamp>{_OSLOG_STAMP}) (?P<host>[^\s\[\]]+\[\d+):\d+\] ")
# Bind each WebKit launch record strictly to its OWN immediately preceding OSLog
# header so a spliced earlier record on the same line can never spoof launch_end
# or host Process[PID].
_OSLOG_LAUNCH_RECORD = re.compile(
    rf"(?P<stamp>{_OSLOG_STAMP}) (?P<host>[^\s\[\]]+\[\d+):\d+\] \[Process\] "
    r"(?P<process>WebContent|GPU|Networking) process \(0x[0-9a-f]+\) "
    r"took (?P<seconds>\d+(?:\.\d+)?) seconds to launch"
)
_HOST_TITLE_RE = re.compile(r"^(?P<proc>[^\s()]+) \((?P<pid>\d+)\)$")
_HOST_PROCESS_RE = re.compile(r"^[^\s\[\]]+\[\d+\]$")
# WebKit's ProcessAssertion::acquireSync diagnostic in the iOS simulator ends
# with ", error: (null)". Concurrent OSLog writes from the same host process
# can splice a timestamped system record right before "error: (null)", leaving
# that exact continuation on the next line where _DRIVER_ERROR would otherwise
# misclassify it as an independent xcodebuild error.
_SPLIT_PROCESS_ASSERTION = re.compile(
    rf"^{_OSLOG_STAMP} (?P<host>[^\s\[\]]+\[\d+):\d+\] \[ProcessSuspension\] "
    r"0x[0-9a-f]+ - ProcessAssertion::acquireSync "
    r"Failed to acquire RBS assertion '[A-Za-z0-9 _-]+' "
    r"for process with PID=\d+,(?P<space> ?)"
    rf"{_OSLOG_STAMP} (?P=host):\d+\] "
    r"(?:\[(?P<category>[A-Za-z0-9._-]+)\] )?(?P<body>[^\[\]\s].*)$"
)
ARTIFACT = "ios-simulator-stall"
_RESTARTED = "Restarting after unexpected exit, crash, or test timeout"


def parse_timestamp_utc(raw: str) -> datetime | None:
    """Parse a timezone-aware ISO-8601 / OSLog / xcresult timestamp into UTC."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%d %H:%M:%S.%f%z",
        "%Y-%m-%d %H:%M:%S%z",
    ):
        try:
            dt = datetime.strptime(text, fmt)
            if dt.tzinfo is not None:
                return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def format_timestamp_utc(dt: datetime) -> str:
    """Format a UTC datetime with exact microsecond precision."""
    utc = dt.astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.%f+0000")


def _dt_to_epoch_decimal(dt: datetime) -> Decimal:
    delta = dt.astimezone(timezone.utc) - _EPOCH_UTC
    total_us = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    return Decimal(total_us) / Decimal(1_000_000)


def _epoch_decimal_to_iso(epoch_sec: Decimal) -> str:
    total_us = int((epoch_sec * Decimal(1_000_000)).to_integral_value())
    dt = _EPOCH_UTC + timedelta(microseconds=total_us)
    return format_timestamp_utc(dt)


@dataclass(frozen=True)
class CaseEventTiming:
    """Structured same-clock XCTest event timing extracted from ``.xcresult``."""

    method: str
    test_start: datetime
    first_failure_time: datetime
    first_failure_message: str
    test_start_raw: str
    first_failure_time_raw: str
    test_start_source: str = XCRESULT_TEST_START_SOURCE
    first_failure_source: str = XCRESULT_FIRST_FAILURE_SOURCE
    clock: str = XCRESULT_CLOCK_NAME
    host_process: str | None = None
    duration_seconds: float | None = None
    summary_ref_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "clock": self.clock,
            "test_start": self.test_start_raw,
            "test_start_source": self.test_start_source,
            "first_failure_time": self.first_failure_time_raw,
            "first_failure_source": self.first_failure_source,
            "first_failure_message": self.first_failure_message,
        }
        if self.host_process is not None:
            payload["host_process"] = self.host_process
        if self.duration_seconds is not None:
            payload["duration_seconds"] = self.duration_seconds
        if self.summary_ref_id is not None:
            payload["summary_ref_id"] = self.summary_ref_id
        return payload

    @classmethod
    def from_dict(cls, method: str, raw: dict[str, Any]) -> CaseEventTiming | None:
        if not isinstance(raw, dict):
            return None
        clock = raw.get("clock")
        start_raw = raw.get("test_start")
        start_source = raw.get("test_start_source")
        fail_raw = raw.get("first_failure_time")
        fail_source = raw.get("first_failure_source")
        fail_msg = raw.get("first_failure_message")
        if (
            clock != XCRESULT_CLOCK_NAME
            or start_source != XCRESULT_TEST_START_SOURCE
            or fail_source != XCRESULT_FIRST_FAILURE_SOURCE
            or not isinstance(start_raw, str)
            or not isinstance(fail_raw, str)
            or not isinstance(fail_msg, str)
            or not fail_msg.strip()
        ):
            return None
        test_start = parse_timestamp_utc(start_raw)
        first_failure_time = parse_timestamp_utc(fail_raw)
        if test_start is None or first_failure_time is None or first_failure_time < test_start:
            return None
        host_process = raw.get("host_process")
        if host_process is not None:
            if not isinstance(host_process, str) or not _HOST_PROCESS_RE.fullmatch(host_process):
                return None
        duration_seconds = raw.get("duration_seconds")
        if duration_seconds is not None:
            if not isinstance(duration_seconds, (int, float)) or isinstance(duration_seconds, bool) or duration_seconds < 0:
                return None
            duration_seconds = float(duration_seconds)
        summary_ref_id = raw.get("summary_ref_id")
        if summary_ref_id is not None and (not isinstance(summary_ref_id, str) or not summary_ref_id.strip()):
            return None
        return cls(
            method=method,
            test_start=test_start,
            first_failure_time=first_failure_time,
            first_failure_message=fail_msg,
            test_start_raw=start_raw,
            first_failure_time_raw=fail_raw,
            test_start_source=start_source,
            first_failure_source=fail_source,
            clock=clock,
            host_process=host_process,
            duration_seconds=duration_seconds,
            summary_ref_id=summary_ref_id,
        )


def verify_launch_window(
    *,
    process: str,
    duration_str: str,
    launch_end: datetime,
    test_start: datetime,
    first_failure_time: datetime,
) -> tuple[bool, str, str, Decimal]:
    """Evaluate the exact 4-condition conjunction (zero millisecond tolerance).

    Let ``launch_end = printed_time`` (OSLog UTC timestamp) and
    ``launch_start = launch_end - duration``:
      1. ``process in {"GPU", "WebContent"}`` and ``duration >= 20.0 s``
      2. ``launch_end > test_start``
      3. ``launch_start <= first_failure_time``
      4. ``launch_end <= first_failure_time + 60.0 s``

    Neither ``launch_start <= test_start`` nor ``launch_start > test_start``
    is required: a launch that started before ``test_start`` and ended after
    ``test_start`` qualifies iff all four conditions hold.
    """
    if process not in _STRUCTURED_LAUNCH_PROCESSES:
        return False, "", "", Decimal("0")
    try:
        duration_dec = Decimal(duration_str)
    except InvalidOperation:
        return False, "", "", Decimal("0")
    if duration_dec.is_nan() or duration_dec.is_infinite() or duration_dec < LAUNCH_STALL_SECONDS_DEC:
        return False, "", "", Decimal("0")
    launch_end_dec = _dt_to_epoch_decimal(launch_end)
    launch_start_dec = launch_end_dec - duration_dec
    test_start_dec = _dt_to_epoch_decimal(test_start)
    first_failure_dec = _dt_to_epoch_decimal(first_failure_time)
    delay_dec = launch_end_dec - first_failure_dec
    ok = (
        duration_dec >= LAUNCH_STALL_SECONDS_DEC
        and launch_end_dec > test_start_dec
        and launch_start_dec <= first_failure_dec
        and launch_end_dec <= first_failure_dec + POST_FAILURE_LAUNCH_WINDOW_SECONDS_DEC
    )
    return (
        ok,
        _epoch_decimal_to_iso(launch_start_dec),
        format_timestamp_utc(launch_end),
        delay_dec,
    )


def _decompress_cas_blob(data: bytes) -> bytes:
    if data[:4] == b"\x28\xb5\x2f\xfd":
        try:
            from compression import zstd  # type: ignore[import-not-found]
            return zstd.decompress(data)
        except ImportError:
            pass
        zstd_bin = shutil.which("zstd")
        if not zstd_bin:
            raise RuntimeError("zstd decompression unavailable for xcresult CAS blob")
        return subprocess.check_output([zstd_bin, "-dc"], input=data)
    return data


class _XCResultCASParser:
    """Strict recursive-descent parser for Apple XCResult3 fileBacked2 CAS objects."""

    def __init__(self, data: bytes, *, strict: bool = False, known_types: frozenset[str] | None = None) -> None:
        self.data = data
        self.strict = strict
        self.known_types = known_types
        self.pos = 0
        self.n = len(data)

    def _read_len_str(self) -> str:
        colon = self.data.index(b":", self.pos)
        digits = self.data[self.pos:colon]
        if self.strict and (not digits.isdigit() or len(digits) > 9):
            raise ValueError("Invalid CAS length")
        length = int(digits)
        if length < 0 or colon + 1 + length > self.n:
            raise ValueError(f"Invalid CAS length {length} at {self.pos}")
        start = colon + 1
        end = start + length
        self.pos = end
        return self.data[start:end].decode("utf-8", errors="strict" if self.strict else "replace")

    def _parse_type_desc(self) -> dict[str, Any]:
        if self.pos >= self.n or self.data[self.pos:self.pos + 1] != b"[":
            raise ValueError(f"Expected '[' in CAS type descriptor at {self.pos}")
        self.pos += 1
        desc: dict[str, Any] = {}
        while self.pos < self.n and self.data[self.pos:self.pos + 1] != b"]":
            if self.data[self.pos:self.pos + 1] != b"K":
                raise ValueError(f"Expected 'K' in CAS type descriptor at {self.pos}")
            self.pos += 1
            key = self._read_len_str()
            if self.strict and key in desc:
                raise ValueError("Duplicate CAS descriptor field")
            val_ch = self.data[self.pos:self.pos + 1]
            if val_ch == b"V":
                self.pos += 1
                desc[key] = self._read_len_str()
            elif val_ch == b"[":
                desc[key] = self._parse_type_desc()
            else:
                raise ValueError(f"Unexpected CAS type descriptor token {val_ch!r} at {self.pos}")
        if self.pos >= self.n or self.data[self.pos:self.pos + 1] != b"]":
            raise ValueError("Unterminated CAS type descriptor")
        self.pos += 1
        if self.strict and (set(desc) - {"_n", "_s"} or not isinstance(desc.get("_n"), str)
                            or ("_s" in desc and not isinstance(desc["_s"], dict))):
            raise ValueError("Invalid CAS type descriptor")
        self._check_type(desc.get("_n"))
        return desc

    def _check_type(self, name: Any) -> None:
        if self.strict and (not isinstance(name, str) or not name
                            or (self.known_types is not None and name not in self.known_types)):
            raise ValueError("Unknown CAS type")

    def parse(self) -> Any:
        if self.pos >= self.n or self.data[self.pos:self.pos + 1] != b"[":
            raise ValueError(f"Expected '[' at {self.pos}")
        self.pos += 1
        tag = self.data[self.pos:self.pos + 1]
        self.pos += 1
        if tag == b"T":
            type_desc = self._parse_type_desc()
            type_name = type_desc.get("_n")
        elif tag == b"S":
            type_name = self._read_len_str()
        else:
            raise ValueError(f"Unexpected CAS tag {tag!r} at {self.pos}")
        self._check_type(type_name)
        if type_name == "Array":
            items: list[Any] = []
            while self.pos < self.n and self.data[self.pos:self.pos + 1] != b"]":
                items.append(self.parse())
            if self.pos >= self.n or self.data[self.pos:self.pos + 1] != b"]":
                raise ValueError("Unterminated CAS Array")
            self.pos += 1
            return items
        obj: dict[str, Any] = {"_type": type_name}
        while self.pos < self.n and self.data[self.pos:self.pos + 1] != b"]":
            if self.data[self.pos:self.pos + 1] != b"K":
                raise ValueError(f"Expected 'K' at {self.pos}")
            self.pos += 1
            key = self._read_len_str()
            if self.strict and key in obj:
                raise ValueError("Duplicate CAS object field")
            val_ch = self.data[self.pos:self.pos + 1]
            if val_ch == b"V":
                self.pos += 1
                obj[key] = self._read_len_str()
            elif val_ch == b"[":
                obj[key] = self.parse()
            else:
                raise ValueError(f"Unexpected CAS value token {val_ch!r} at {self.pos}")
        if self.pos >= self.n or self.data[self.pos:self.pos + 1] != b"]":
            raise ValueError("Unterminated CAS object")
        self.pos += 1
        return obj


def parse_xcresult_cas_object(data: bytes, *, known_types: frozenset[str] | None = None) -> Any:
    """Read one complete structured CAS object without accepting replacement text or trailing bytes."""
    parser = _XCResultCASParser(data, strict=True, known_types=known_types)
    node = parser.parse()
    if parser.pos != parser.n:
        raise ValueError("Trailing CAS data")
    return node


def parse_xcresult_cas_refs(data: bytes) -> tuple[str, ...]:
    """Read the observed fileBacked2 refs encodings and their ordered 0~ IDs."""
    # Counts up to 127 occupy one byte. The pinned format also uses a
    # one-byte length prefix (0x81) followed by the full unsigned count byte.
    # Reject other prefixes rather than guessing future/larger encodings.
    if data and data[0] < 0x80:
        start, count = 1, data[0]
    elif len(data) >= 2 and data[0] == 0x81 and data[1] >= 0x80:
        start, count = 2, data[1]
    else:
        raise ValueError("Invalid CAS refs count")
    if len(data) != start + count * 66:
        raise ValueError("Invalid CAS refs length")
    refs = []
    for offset in range(start, len(data), 66):
        if data[offset:offset + 2] != b"\x41\x00":
            raise ValueError("Unknown CAS ref encoding")
        refs.append("0~" + base64.urlsafe_b64encode(data[offset + 2:offset + 66]).decode("ascii"))
    return tuple(refs)


def _cas_val(node: Any) -> Any:
    if isinstance(node, dict) and "_v" in node:
        return node["_v"]
    return node


def _extract_xcresult_timings_from_reader(
    read_rel: Callable[[str], bytes],
    target: str,
) -> dict[str, Any]:
    info = plistlib.loads(read_rel("Info.plist"))
    root_id = info["rootId"]["hash"]
    version_dict = info.get("version") or {}
    fmt_version = f"{version_dict.get('major', '?')}.{version_dict.get('minor', '?')}"

    def load_ref(ref_id: str) -> Any:
        raw = read_rel(f"Data/data.{ref_id}")
        return _XCResultCASParser(_decompress_cas_blob(raw)).parse()

    root = load_ref(root_id)
    if not isinstance(root, dict) or root.get("_type") != "ActionsInvocationRecord":
        raise ValueError("xcresult root is not an ActionsInvocationRecord")
    actions = root.get("actions")
    if not isinstance(actions, list) or len(actions) != 1:
        raise ValueError(f"Expected exactly 1 xcresult action, got {len(actions) if isinstance(actions, list) else type(actions).__name__}")
    action_result = actions[0].get("actionResult")
    if not isinstance(action_result, dict):
        raise ValueError("xcresult action missing actionResult")
    log_ref_id = _cas_val((action_result.get("logRef") or {}).get("id"))
    tests_ref_id = _cas_val((action_result.get("testsRef") or {}).get("id"))
    if not isinstance(log_ref_id, str) or not isinstance(tests_ref_id, str):
        raise ValueError("xcresult action missing logRef or testsRef")

    log_tree = load_ref(log_ref_id)
    starts: dict[str, tuple[str, str | None]] = {}
    duplicate_starts: set[str] = set()

    def walk_log(node: Any, bundle: str | None = None, host_proc: str | None = None) -> None:
        if not isinstance(node, dict):
            return
        title = _cas_val(node.get("title"))
        suite_name = _cas_val(node.get("suiteName"))
        if isinstance(title, str) and title.startswith("Test target "):
            bundle = title.removeprefix("Test target ").strip()
        elif isinstance(suite_name, str) and suite_name.endswith(".xctest"):
            bundle = suite_name.removesuffix(".xctest")
        if isinstance(title, str):
            host_match = _HOST_TITLE_RE.fullmatch(title.strip())
            if host_match:
                host_proc = f"{host_match['proc']}[{host_match['pid']}]"
        if node.get("_type") == "ActivityLogUnitTestSection":
            test_name = _cas_val(node.get("testName"))
            start_time = _cas_val(node.get("startTime"))
            if (
                bundle == target
                and isinstance(suite_name, str)
                and suite_name
                and isinstance(test_name, str)
                and test_name
            ):
                full_id = f"{bundle}/{suite_name}/{test_name.removesuffix('()')}"
                if full_id in starts:
                    duplicate_starts.add(full_id)
                elif isinstance(start_time, str) and parse_timestamp_utc(start_time) is not None:
                    starts[full_id] = (start_time, host_proc)
        for sub in node.get("subsections", []):
            walk_log(sub, bundle, host_proc)

    walk_log(log_tree)

    tests_tree = load_ref(tests_ref_id)
    failed_cases: dict[str, dict[str, Any]] = {}
    duplicate_failures: set[str] = set()

    for plan_summary in tests_tree.get("summaries", []):
        if not isinstance(plan_summary, dict):
            continue
        for testable in plan_summary.get("testableSummaries", []):
            if not isinstance(testable, dict):
                continue
            target_name = _cas_val(testable.get("targetName")) or _cas_val(testable.get("name"))
            if target_name != target:
                continue

            def walk_tests(node: Any) -> None:
                if not isinstance(node, dict):
                    return
                if node.get("_type") == "ActionTestMetadata":
                    ident = _cas_val(node.get("identifier"))
                    status = _cas_val(node.get("testStatus"))
                    if status == "Failure" and isinstance(ident, str) and "/" in ident:
                        full_id = f"{target}/{ident.removesuffix('()')}"
                        if full_id in failed_cases or full_id in duplicate_failures:
                            duplicate_failures.add(full_id)
                            failed_cases.pop(full_id, None)
                            return
                        if full_id in duplicate_starts or full_id not in starts:
                            return
                        summary_ref = _cas_val((node.get("summaryRef") or {}).get("id"))
                        if not isinstance(summary_ref, str):
                            return
                        summary = load_ref(summary_ref)
                        if not isinstance(summary, dict):
                            return
                        fsums = summary.get("failureSummaries")
                        if not isinstance(fsums, list) or not fsums:
                            return
                        parsed_ts: list[datetime] = []
                        for fs in fsums:
                            ts_str = _cas_val(fs.get("timestamp")) if isinstance(fs, dict) else None
                            ts_dt = parse_timestamp_utc(ts_str) if isinstance(ts_str, str) else None
                            if ts_dt is None:
                                return
                            parsed_ts.append(ts_dt)
                        if parsed_ts[0] != min(parsed_ts):
                            return
                        first_fs = fsums[0]
                        first_ts_raw = _cas_val(first_fs.get("timestamp"))
                        first_msg = _cas_val(first_fs.get("message"))
                        if not isinstance(first_ts_raw, str) or not isinstance(first_msg, str) or not first_msg.strip():
                            return
                        start_raw, host_proc = starts[full_id]
                        start_dt = parse_timestamp_utc(start_raw)
                        if start_dt is None or parsed_ts[0] < start_dt:
                            return
                        dur_raw = _cas_val(summary.get("duration"))
                        entry: dict[str, Any] = {
                            "clock": XCRESULT_CLOCK_NAME,
                            "test_start": start_raw,
                            "test_start_source": XCRESULT_TEST_START_SOURCE,
                            "first_failure_time": first_ts_raw,
                            "first_failure_source": XCRESULT_FIRST_FAILURE_SOURCE,
                            "first_failure_message": first_msg,
                            "summary_ref_id": summary_ref,
                        }
                        if host_proc is not None:
                            entry["host_process"] = host_proc
                        if dur_raw is not None:
                            try:
                                entry["duration_seconds"] = float(dur_raw)
                            except (TypeError, ValueError):
                                pass
                        failed_cases[full_id] = entry
                for sub in node.get("subtests", []):
                    walk_tests(sub)

            for group in testable.get("tests", []):
                walk_tests(group)

    return {
        "schema_version": XCRESULT_TIMING_SCHEMA_VERSION,
        "clock": XCRESULT_CLOCK_NAME,
        "target": target,
        "xcresult_format_version": fmt_version,
        "root_id": root_id,
        "log_ref_id": log_ref_id,
        "tests_ref_id": tests_ref_id,
        "failed_cases": failed_cases,
    }


def extract_xcresult_case_timings(xcresult_path: Path, target: str) -> dict[str, Any]:
    """Extract structured UTC start and first-failure timestamps from an ``.xcresult`` bundle."""
    if xcresult_path.is_dir():
        def read_rel(rel: str) -> bytes:
            return (xcresult_path / rel).read_bytes()
        return _extract_xcresult_timings_from_reader(read_rel, target)
    if xcresult_path.is_file() and zipfile.is_zipfile(xcresult_path):
        with zipfile.ZipFile(xcresult_path) as zf:
            info_members = [name for name in zf.namelist() if name.endswith("/Info.plist") or name == "Info.plist"]
            if len(info_members) != 1:
                raise ValueError(f"Expected 1 Info.plist inside {xcresult_path}, got {info_members!r}")
            prefix = info_members[0].removesuffix("Info.plist")

            def read_rel(rel: str) -> bytes:
                return zf.read(prefix + rel)

            return _extract_xcresult_timings_from_reader(read_rel, target)
    raise ValueError(f"xcresult path does not exist or is unsupported: {xcresult_path}")


def parse_timing_payload(
    payload: dict[str, Any],
    *,
    expected_target: str | None = None,
) -> dict[str, CaseEventTiming]:
    """Strictly parse a ``{target}-timing.json`` payload; invalid entries are rejected."""
    if not isinstance(payload, dict):
        return {}
    if payload.get("schema_version") != XCRESULT_TIMING_SCHEMA_VERSION:
        return {}
    if payload.get("clock") != XCRESULT_CLOCK_NAME:
        return {}
    target = payload.get("target")
    if expected_target is not None and target != expected_target:
        return {}
    raw_cases = payload.get("failed_cases")
    if not isinstance(raw_cases, dict):
        return {}
    parsed: dict[str, CaseEventTiming] = {}
    for method, raw in raw_cases.items():
        if not isinstance(method, str):
            continue
        if expected_target is not None and not method.startswith(f"{expected_target}/"):
            continue
        timing = CaseEventTiming.from_dict(method, raw)
        if timing is not None:
            parsed[method] = timing
    return parsed


@dataclass(frozen=True)
class LaunchEvidence:
    process: str
    seconds: float
    timing: str  # "before_error" | "after_error"
    line: str
    host: str | None = None
    launch_start: str | None = None
    launch_end: str | None = None
    delay_after_failure_s: float | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "process": self.process,
            "seconds": round(self.seconds, 6),
            "timing": self.timing,
            "line": self.line,
        }
        if self.host is not None:
            payload["host"] = self.host
        if self.launch_start is not None:
            payload["launch_start"] = self.launch_start
        if self.launch_end is not None:
            payload["launch_end"] = self.launch_end
        if self.delay_after_failure_s is not None:
            payload["delay_after_failure_s"] = round(self.delay_after_failure_s, 6)
        return payload


@dataclass(frozen=True)
class _LaunchCandidate:
    line_index: int
    line: str
    stamp: datetime
    host: str
    process: str
    seconds_str: str
    seconds: float


@dataclass
class _Case:
    target: str
    cls: str
    method: str
    start_line_index: int = -1
    stalls: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    launch_evidence: list[LaunchEvidence] = field(default_factory=list)
    event_timing: CaseEventTiming | None = None
    first_error: str | None = None
    first_error_line_index: int | None = None
    has_webcontent_stall: bool = False
    auth_document_stalls: list[str] = field(default_factory=list)
    auth_document_evidence: list[str] = field(default_factory=list)
    last_oslog_at: datetime | None = None
    last_oslog_line: str | None = None
    pre_error_hosts: set[str] = field(default_factory=set)
    duration_seconds: float | None = None
    awaiting_post_error_oslog: bool = False

    @property
    def name(self) -> str:
        return f"{self.cls}.{self.method}"

    @property
    def full_id(self) -> str:
        return f"{self.target}/{self.cls}/{self.method}"

    @property
    def only_testing(self) -> str:
        return f"-only-testing:{self.target}/{self.cls}/{self.method}"


def _oslog_stamp(raw: str) -> datetime | None:
    match = _OSLOG_LINE_STAMP.match(raw)
    if match is None:
        return None
    try:
        return datetime.strptime(match["stamp"], "%Y-%m-%d %H:%M:%S.%f%z")
    except ValueError:
        return None


def _oslog_header(raw: str) -> tuple[datetime | None, str | None]:
    match = _OSLOG_LINE_HEADER.match(raw)
    if match is None:
        return None, None
    try:
        stamp = datetime.strptime(match["stamp"], "%Y-%m-%d %H:%M:%S.%f%z")
    except ValueError:
        return None, None
    return stamp, f"{match['host']}]"


def extract_oslog_launch_records(raw: str) -> list[tuple[datetime, str, str, str]]:
    """Extract ``(stamp, host, process, seconds_str)`` from each complete OSLog launch record on ``raw``.

    Each match requires the OSLog timestamp, host ``Process[PID:TID]``, and
    ``[Process]`` category immediately preceding the launch text so a spliced
    earlier OSLog record on the same line can never supply a different record's
    timestamp or host.
    """
    records: list[tuple[datetime, str, str, str]] = []
    for match in _OSLOG_LAUNCH_RECORD.finditer(raw):
        try:
            stamp = datetime.strptime(match["stamp"], "%Y-%m-%d %H:%M:%S.%f%z")
        except ValueError:
            continue
        records.append((stamp, f"{match['host']}]", match["process"], match["seconds"]))
    return records


def _record_silence(case: _Case, gap: float, prev_line: str | None, curr_line: str) -> None:
    stall = f"the test's process was silent for {int(gap)} s"
    if stall not in case.stalls:
        case.stalls.append(stall)
    if prev_line and prev_line not in case.evidence:
        case.evidence.append(prev_line)
    if curr_line not in case.evidence:
        case.evidence.append(curr_line)


def _stall(line: str, *, include_structured_launches: bool = True) -> str | None:
    launch = _LAUNCH.search(line)
    if launch and float(launch["seconds"]) >= LAUNCH_STALL_SECONDS:
        if include_structured_launches or launch["process"] not in _STRUCTURED_LAUNCH_PROCESSES:
            return f"{launch['process']} process took {float(launch['seconds']):.1f} s to launch"
    unresponsive = _UNRESPONSIVE.search(line)
    if unresponsive:
        process = "WebContent" if unresponsive["process"] == "Web" else unresponsive["process"]
        return f"WebKit's {process} process became unresponsive"
    bootstrap = _BOOTSTRAP.search(line)
    if bootstrap and float(bootstrap["seconds"]) >= BOOTSTRAP_STALL_SECONDS:
        return f"the App's bootstrap settled after {float(bootstrap['seconds']):.1f} s"
    return None


def _is_webcontent_stall(line: str) -> bool:
    launch = _LAUNCH.search(line)
    if launch and launch["process"] == "WebContent" and float(launch["seconds"]) >= LAUNCH_STALL_SECONDS:
        return True
    unresponsive = _UNRESPONSIVE.search(line)
    return bool(unresponsive) and unresponsive["process"] == "Web"


def _auth_document_stall(line: str) -> str | None:
    match = _AUTH_DOCUMENT_FAILED.search(line)
    if match and int(match["ms"]) >= AUTH_DOCUMENT_STALL_MS:
        return f"auth document failed after {int(match['ms'])} ms"
    return None


def _is_assertion_failure(error: str | None) -> bool:
    return error is not None and _ASSERTION_FAILURE.search(error) is not None


def _is_auth_document_stall_failure(case: _Case) -> bool:
    return (
        case.cls == _AUTH_DOCUMENT_STALL_CLASS
        and (_wait_ran_out(case.first_error) or _is_assertion_failure(case.first_error))
        and case.has_webcontent_stall
        and bool(case.auth_document_stalls)
    )


def _wait_ran_out(error: str | None) -> bool:
    if error is None:
        return False
    if _WAIT_RAN_OUT.search(error):
        return True
    fixture = _FIXTURE_WAIT.search(error)
    return bool(fixture) and float(fixture["seconds"]) >= BOOTSTRAP_STALL_SECONDS


def _error_matches_failure_message(first_error: str | None, failure_message: str) -> bool:
    """Confirm the structured xcresult first failure matches the log's first error line."""
    if not first_error or not failure_message.strip():
        return False
    match = _ERROR_WITH_MESSAGE.search(first_error)
    if match is None:
        return False
    log_msg = match["message"].strip()
    xc_first_line = failure_message.splitlines()[0].strip()
    return bool(log_msg) and log_msg == xc_first_line


def _is_split_process_assertion_continuation(prev: str | None, curr: str) -> bool:
    """Return True only when ``curr`` is the exact ``error: (null)`` tail of
    a ``ProcessAssertion::acquireSync`` line interrupted on ``prev`` by a
    timestamped OSLog record from the same host process.
    """
    if prev is None:
        return False
    match = _SPLIT_PROCESS_ASSERTION.fullmatch(prev)
    if match is None or _DRIVER_ERROR.match(match["body"]):
        return False
    expected = "error: (null)" if match["space"] else " error: (null)"
    return curr == expected


def is_wait_timeout_error(error: str | None) -> bool:
    """Return True only when ``error`` is a recognized bootstrap/wait timeout."""
    return _wait_ran_out(error)


def _attribute_structured_launches(
    failed: list[_Case],
    candidates: list[_LaunchCandidate],
    case_timings: dict[str, CaseEventTiming] | None,
    *,
    include_before_error: bool,
) -> None:
    """Attach GPU/WebContent launch stalls proven by exact same-clock 4-inequality checks.

    A launch qualifies only when:
    - the test's first failure is a recognized bootstrap/wait timeout (never an
      assertion);
    - structured same-clock ``CaseEventTiming`` from ``.xcresult`` is present
      for this exact test method (``test_start`` from
      ``ActivityLogUnitTestSection.startTime`` and ``first_failure_time`` from
      ``ActionTestSummary.failureSummaries[0].timestamp``) and its message
      matches the test's first error line;
    - the launch line carries a valid OSLog timestamp and matches the exact host
      ``Process[PID]`` observed in the failing test before its first error (and
      ``timing.host_process`` if recorded);
    - the launch line appeared after the failing test's ``started.`` marker;
    - all four exact inequalities hold with zero millisecond tolerance:
        1. ``duration >= 20.0 s`` (``GPU`` or ``WebContent``)
        2. ``launch_end > test_start``
        3. ``launch_start <= first_failure_time``
        4. ``launch_end <= first_failure_time + 60.0 s``
    - each launch line is attributed to at most one failed test.
    """
    if not case_timings:
        return
    used_lines: set[int] = set()
    for case in failed:
        if not _wait_ran_out(case.first_error):
            continue
        timing = case_timings.get(case.full_id)
        if timing is None:
            continue
        if not _wait_ran_out(timing.first_failure_message):
            continue
        if not _error_matches_failure_message(case.first_error, timing.first_failure_message):
            continue
        case.event_timing = timing
        if case.first_error_line_index is None or not case.pre_error_hosts:
            continue
        for cand in candidates:
            if cand.line_index in used_lines:
                continue
            if cand.line_index <= case.start_line_index:
                continue
            if not include_before_error and cand.line_index <= case.first_error_line_index:
                continue
            if cand.host not in case.pre_error_hosts:
                continue
            if timing.host_process is not None and cand.host != timing.host_process:
                continue
            ok, launch_start_iso, launch_end_iso, delay_dec = verify_launch_window(
                process=cand.process,
                duration_str=cand.seconds_str,
                launch_end=cand.stamp,
                test_start=timing.test_start,
                first_failure_time=timing.first_failure_time,
            )
            if not ok:
                continue
            used_lines.add(cand.line_index)
            launch_timing = "before_error" if delay_dec <= Decimal("0") else "after_error"
            delay_s = float(delay_dec) if delay_dec > Decimal("0") else None
            stall = f"{cand.process} process took {cand.seconds:.1f} s to launch"
            if stall not in case.stalls:
                case.stalls.append(stall)
            if cand.line not in case.evidence:
                case.evidence.append(cand.line)
            if cand.process == "WebContent":
                case.has_webcontent_stall = True
            case.launch_evidence.append(
                LaunchEvidence(
                    process=cand.process,
                    seconds=cand.seconds,
                    timing=launch_timing,
                    line=cand.line,
                    host=cand.host,
                    launch_start=launch_start_iso,
                    launch_end=launch_end_iso,
                    delay_after_failure_s=delay_s,
                )
            )


def stalled_failures(
    lines: list[str],
    max_tests: int,
    *,
    selected: bool = False,
    allow_auth_document_assertion: bool = True,
    case_timings: dict[str, CaseEventTiming] | None = None,
    require_structured_launch_timing: bool = False,
) -> tuple[list[_Case], str | None]:
    """Return the failed tests and ``None``, or ``[]`` and why they stand."""
    current: _Case | None = None
    failed: list[_Case] = []
    erred: set[str] = set()
    ended = False
    driver_ended = False
    prev_raw: str | None = None
    launch_candidates: list[_LaunchCandidate] = []
    for line_index, line in enumerate(lines):
        raw = _ACTIONS_STAMP.sub("", line)
        prev, prev_raw = prev_raw, raw
        error_of = _ERROR_OF.search(line)
        if selected:
            record = raw.strip()
            # A diagnostic belongs to the currently running method, not to a
            # name found somewhere in the finished bundle. Check even after
            # the first timeout: later in-window fallout is allowed, but a
            # late or cross-bundle assertion is an independent failure.
            if error_of and (current is None or error_of.groups() != (current.target, current.cls, current.method)):
                return [], "XCTest error outside its own method execution"
            if (
                _DRIVER_ERROR.match(record)
                and not _is_split_process_assertion_continuation(prev, raw)
            ) or (not error_of and _FILE_ERROR.search(record)):
                return [], f"independent xcodebuild error: {record}"
            if _SELECTED_END.fullmatch(record):
                if ended or not failed or current is not None:
                    return [], "unexpected selected suite completion"
                ended = True
            elif record == _EXECUTE_FAILED:
                if not ended or driver_ended:
                    return [], "unexpected xcodebuild completion"
                driver_ended = True
        if error_of:
            erred.add(f"{error_of['cls']}.{error_of['method']}")
        if _RESTARTED in line:
            return [], "a test process crashed or timed out and was restarted"
        if not selected and _RUN_ENDED in line:
            ended = True
        case = _CASE.search(line)
        if case:
            if selected and ended:
                return [], "test activity after the selected suite ended"
            if case["event"] == "started":
                # The test host's own log can split the previous test's end
                # line, so a start also ends that test. Should that test have
                # failed, its failure is never attributed, and the run stands.
                current = _Case(
                    case["target"],
                    case["cls"],
                    case["method"],
                    start_line_index=line_index,
                )
            elif case["event"] == "failed":
                name = f"{case['cls']}.{case['method']}"
                if current is None or current.name != name or (selected and current.target != case["target"]):
                    return [], f"{name} failed outside its own lines"
                if case["duration"] is not None:
                    current.duration_seconds = float(case["duration"])
                failed.append(current)
                current = None
            else:
                current = None
            continue

        header_stamp, header_host = _oslog_header(raw)
        if not ended:
            for rec_stamp, rec_host, rec_proc, rec_secs_str in extract_oslog_launch_records(raw):
                if (
                    rec_proc in _STRUCTURED_LAUNCH_PROCESSES
                    and Decimal(rec_secs_str) >= LAUNCH_STALL_SECONDS_DEC
                ):
                    launch_candidates.append(
                        _LaunchCandidate(
                            line_index=line_index,
                            line=line.strip(),
                            stamp=rec_stamp,
                            host=rec_host,
                            process=rec_proc,
                            seconds_str=rec_secs_str,
                            seconds=float(rec_secs_str),
                        )
                    )

        if current is not None and current.first_error is None:
            if _ERROR in line:
                current.first_error = line.strip()
                current.first_error_line_index = line_index
                current.awaiting_post_error_oslog = (
                    not require_structured_launch_timing
                    and current.last_oslog_at is not None
                    and _wait_ran_out(current.first_error)
                )
                continue
            stamp = _oslog_stamp(raw)
            if stamp is not None:
                if not require_structured_launch_timing and current.last_oslog_at is not None:
                    gap = (stamp - current.last_oslog_at).total_seconds()
                    if gap >= SILENCE_STALL_SECONDS:
                        _record_silence(current, gap, current.last_oslog_line, line.strip())
                if current.last_oslog_at is None or stamp > current.last_oslog_at:
                    current.last_oslog_at = stamp
                    current.last_oslog_line = line.strip()
                if header_host is not None:
                    current.pre_error_hosts.add(header_host)
            if require_structured_launch_timing:
                # In RC mode, stalls come EXCLUSIVELY from _attribute_structured_launches
                # (GPU/WebContent launches satisfying all 4 exact inequalities against
                # same-clock structured xcresult timestamps). Legacy PR signals
                # (didBecomeUnresponsive, >=120s silence, >=60s bootstrap, Networking)
                # are never admitted as RC stall evidence.
                continue
            stall = _stall(line, include_structured_launches=True)
            if stall:
                if line.strip() not in current.evidence:
                    current.evidence.append(line.strip())
                if stall not in current.stalls:
                    current.stalls.append(stall)
                launch = _LAUNCH.search(line)
                if launch and float(launch["seconds"]) >= LAUNCH_STALL_SECONDS:
                    current.launch_evidence.append(
                        LaunchEvidence(
                            process=launch["process"],
                            seconds=float(launch["seconds"]),
                            timing="before_error",
                            line=line.strip(),
                            host=header_host,
                            launch_end=format_timestamp_utc(header_stamp) if header_stamp is not None else None,
                        )
                    )
                if _is_webcontent_stall(line):
                    current.has_webcontent_stall = True
            auth_stall = _auth_document_stall(line)
            if auth_stall:
                current.auth_document_evidence.append(line.strip())
                if auth_stall not in current.auth_document_stalls:
                    current.auth_document_stalls.append(auth_stall)
        elif current is not None and current.awaiting_post_error_oslog and not require_structured_launch_timing:
            # XCTest's error line carries no OSLog timestamp, so when the whole
            # process freezes during a wait, the first post-freeze OSLog stamp
            # often arrives right after the error line. Check only that first
            # stamp before fixture teardown or another error.
            if _ERROR in line or _FIXTURE_PREFIX in raw:
                current.awaiting_post_error_oslog = False
                continue
            stamp = _oslog_stamp(raw)
            if stamp is not None:
                assert current.last_oslog_at is not None
                gap = (stamp - current.last_oslog_at).total_seconds()
                if gap >= SILENCE_STALL_SECONDS:
                    _record_silence(current, gap, current.last_oslog_line, line.strip())
                current.awaiting_post_error_oslog = False
    if not ended or (selected and not driver_ended):
        return [], "the run did not complete"
    if not failed:
        return [], "no test failed: the run failed for another reason"
    unattributed = sorted(erred - {case.name for case in failed})
    if unattributed:
        return [], "a failure without its own failed line in " + ", ".join(unattributed)
    if len(failed) > max_tests:
        return [], f"{len(failed)} tests failed, more than one stall explains"
    _attribute_structured_launches(
        failed,
        launch_candidates,
        case_timings,
        include_before_error=require_structured_launch_timing,
    )
    not_a_wait = [
        case.name
        for case in failed
        if not _wait_ran_out(case.first_error)
        and not (allow_auth_document_assertion and _is_auth_document_stall_failure(case))
    ]
    if not_a_wait:
        return [], "the first failure is not a wait that ran out in " + ", ".join(not_a_wait)
    unexplained = [case.name for case in failed if not case.stalls]
    if unexplained:
        return [], "no simulator stall before the first failure of " + ", ".join(unexplained)
    for case in failed:
        if not _wait_ran_out(case.first_error) and allow_auth_document_assertion and _is_auth_document_stall_failure(case):
            for stall in case.auth_document_stalls:
                if stall not in case.stalls:
                    case.stalls.append(stall)
            if "assertion after auth document stall" not in case.stalls:
                case.stalls.append("assertion after auth document stall")
            for line in case.auth_document_evidence:
                if line not in case.evidence:
                    case.evidence.append(line)
    return failed, None


def rc_stalled_failures(
    lines: list[str],
    *,
    case_timings: dict[str, CaseEventTiming] | None = None,
) -> tuple[list[_Case], str | None]:
    """Strict RC gate stall classifier: at most 1 failed test, wait/bootstrap timeout only.

    GPU and WebContent process launch stalls require same-clock structured
    ``CaseEventTiming`` from the same run's ``.xcresult`` and must satisfy all
    four inequalities with zero millisecond tolerance:
      1. ``duration >= 20.0 s``
      2. ``launch_end > test_start``
      3. ``launch_start <= first_failure_time``
      4. ``launch_end <= first_failure_time + 60.0 s``
    """
    return stalled_failures(
        lines,
        max_tests=1,
        selected=True,
        allow_auth_document_assertion=False,
        case_timings=case_timings,
        require_structured_launch_timing=True,
    )


def _rerun(args: argparse.Namespace) -> int:
    lines = args.log.read_text(encoding="utf-8", errors="replace").splitlines()
    failed, reason = stalled_failures(lines, args.max_tests)
    if reason:
        print(f"Not rerun: {reason}.", file=sys.stderr)
        return 1
    record_rerun(failed, args.evidence)
    args.out.write_text("".join(f"{case.only_testing}\n" for case in failed), encoding="utf-8")
    return 0


def record_rerun(failed: list[_Case], evidence: Path) -> None:
    record = [f"run attempt: {os.environ.get('GITHUB_RUN_ATTEMPT', 'unknown')}"]
    for case in failed:
        print(
            f"::warning title=Simulator stall::{case.name} failed through a "
            f"simulator stall ({'; '.join(case.stalls)}) and runs once more."
        )
        print(f"Matched lines of {case.name}:")
        record.append(f"{case.name}: {'; '.join(case.stalls)}")
        for line in case.evidence:
            print(f"  {line}")
            record.append(f"  {line}")
    # Both PR schemes share this run's single weekly artifact.
    with evidence.open("a", encoding="utf-8") as handle:
        handle.write("\n".join(record) + "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("### Simulator stall: rerun once\n\n")
            handle.writelines(f"- `{case.name}`: {'; '.join(case.stalls)}\n" for case in failed)
            handle.write(f"\nWeekly count: `python3 ios/scripts/{Path(__file__).name} count`\n")


def weekly_counts(created: list[str], weeks: int, today: date) -> list[tuple[date, int]]:
    """Count stall artifacts per ISO week (Monday first), newest week first."""
    this_monday = today - timedelta(days=today.weekday())
    mondays = [this_monday - timedelta(weeks=n) for n in range(weeks)]
    counts = dict.fromkeys(mondays, 0)
    for stamp in created:
        day = datetime.fromisoformat(stamp.replace("Z", "+00:00")).date()
        monday = day - timedelta(days=day.weekday())
        if monday in counts:
            counts[monday] += 1
    return list(counts.items())


def _count(args: argparse.Namespace) -> int:
    listed = subprocess.run(
        [
            "gh", "api", "--paginate",
            f"repos/{args.repo}/actions/artifacts?name={ARTIFACT}&per_page=100",
            "--jq", ".artifacts[].created_at",
        ],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    print(f"Workflow runs that reran an ios-shell test after a simulator stall ({ARTIFACT} artifacts):")
    for monday, count in weekly_counts(listed, args.weeks, datetime.now(timezone.utc).date()):
        print(f"  week of {monday.isoformat()}: {count}")
    return 0


def _rc_ledger(args: argparse.Namespace) -> int:
    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from scripts import ios_rc_stall_ledger

    argv = ["--repo", args.repo, "--format", args.format, "--limit", str(args.limit)]
    if args.fail_on_flagged:
        argv.append("--fail-on-flagged")
    return ios_rc_stall_ledger.main(argv)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    rerun = commands.add_parser("rerun", help="decide on one failed run from its log")
    rerun.add_argument("log", type=Path, help="the xcodebuild test log")
    rerun.add_argument("--out", type=Path, required=True, help="where the arguments go")
    rerun.add_argument("--evidence", type=Path, required=True, help="where the matched lines go")
    rerun.add_argument("--max-tests", type=int, default=3)
    rerun.set_defaults(run=_rerun)
    count = commands.add_parser("count", help="workflow runs that reran a stalled test, per week")
    count.add_argument("--repo", default="avibe-bot/avibe")
    count.add_argument("--weeks", type=int, default=4)
    count.set_defaults(run=_count)
    ledger = commands.add_parser("rc-ledger", help="read the per-RC distinct-SHA stall-retry ledger")
    ledger.add_argument("--repo", default="avibe-bot/avibe")
    ledger.add_argument("--format", choices=("markdown", "json"), default="markdown")
    ledger.add_argument("--limit", type=int, default=30)
    ledger.add_argument("--fail-on-flagged", action="store_true")
    ledger.set_defaults(run=_rc_ledger)
    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
