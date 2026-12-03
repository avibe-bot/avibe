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
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# A process WebKit launched for the App took this long to come up. The stalls
# behind failed tests took 28-41 s; a passing test can also see one, so a
# stall alone proves nothing: it counts only before the test's first failure
# (or, for GPU/WebContent launches, logged within POST_FAILURE_LAUNCH_WINDOW_SECONDS
# after the first failure when derived start time and host Process[PID] prove
# the launch was already in flight during this failing test's pre-failure window),
# and only when that failure is a wait that ran out.
LAUNCH_STALL_SECONDS = 20.0
POST_FAILURE_LAUNCH_WINDOW_SECONDS = 60.0
_POST_FAILURE_LAUNCH_PROCESSES = frozenset({"GPU", "WebContent"})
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


@dataclass(frozen=True)
class LaunchEvidence:
    process: str
    seconds: float
    timing: str  # "before_error" | "after_error"
    line: str
    delay_after_failure_s: float | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "process": self.process,
            "seconds": round(self.seconds, 3),
            "timing": self.timing,
            "line": self.line,
        }
        if self.delay_after_failure_s is not None:
            payload["delay_after_failure_s"] = round(self.delay_after_failure_s, 3)
        return payload


@dataclass(frozen=True)
class _LateLaunchCandidate:
    line_index: int
    line: str
    stamp: datetime
    host: str
    process: str
    seconds: float


@dataclass
class _Case:
    target: str
    cls: str
    method: str
    stalls: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    launch_evidence: list[LaunchEvidence] = field(default_factory=list)
    first_error: str | None = None
    first_error_line_index: int | None = None
    has_webcontent_stall: bool = False
    auth_document_stalls: list[str] = field(default_factory=list)
    auth_document_evidence: list[str] = field(default_factory=list)
    last_oslog_at: datetime | None = None
    last_oslog_line: str | None = None
    first_oslog_at: datetime | None = None
    last_in_case_oslog_at: datetime | None = None
    prev_case_last_oslog_at: datetime | None = None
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


def _record_silence(case: _Case, gap: float, prev_line: str | None, curr_line: str) -> None:
    stall = f"the test's process was silent for {int(gap)} s"
    if stall not in case.stalls:
        case.stalls.append(stall)
    if prev_line and prev_line not in case.evidence:
        case.evidence.append(prev_line)
    if curr_line not in case.evidence:
        case.evidence.append(curr_line)


def _stall(line: str) -> str | None:
    launch = _LAUNCH.search(line)
    if launch and float(launch["seconds"]) >= LAUNCH_STALL_SECONDS:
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


def _attribute_post_failure_launches(
    failed: list[_Case], candidates: list[_LateLaunchCandidate]
) -> None:
    """Attach late-printed GPU/WebContent launch stalls when causally proven.

    A launch line logged up to ``POST_FAILURE_LAUNCH_WINDOW_SECONDS`` after the
    first failure qualifies only when:
    - the test's first failure is a recognized bootstrap/wait timeout (never an
      assertion);
    - the launch is ``GPU`` or ``WebContent`` with duration >= 20.0 s;
    - the launch line carries a valid OSLog timestamp and matches the exact host
      ``Process[PID]`` observed in the failing test before its first error;
    - the derived launch start (``launch_end - duration``) falls within the
      failing test's pre-failure causal window: strictly after the previous
      test's last OSLog (if any), at or after ``last_in_case_oslog - duration``
      (guaranteed <= actual test start), and at or before
      ``last_pre_error_oslog_at`` (cannot have started after failure/end);
    - the log timestamp is within ``<= 60.0 s`` after ``last_pre_error_oslog_at``
      and not before ``first_oslog_at``;
    - each launch line is attributed to at most one failed test.
    """
    used_lines: set[int] = set()
    for case in failed:
        if not _wait_ran_out(case.first_error):
            continue
        if (
            case.first_error_line_index is None
            or case.first_oslog_at is None
            or case.last_oslog_at is None
            or case.last_in_case_oslog_at is None
            or case.duration_seconds is None
            or not case.pre_error_hosts
        ):
            continue
        start_floor = case.last_in_case_oslog_at - timedelta(seconds=case.duration_seconds)
        for cand in candidates:
            if cand.line_index <= case.first_error_line_index or cand.line_index in used_lines:
                continue
            if cand.host not in case.pre_error_hosts:
                continue
            if cand.stamp < case.first_oslog_at:
                continue
            delay_s = (cand.stamp - case.last_oslog_at).total_seconds()
            if delay_s > POST_FAILURE_LAUNCH_WINDOW_SECONDS:
                continue
            derived_start = cand.stamp - timedelta(seconds=cand.seconds)
            if case.prev_case_last_oslog_at is not None and derived_start <= case.prev_case_last_oslog_at:
                continue
            if derived_start < start_floor:
                continue
            if derived_start > case.last_oslog_at:
                continue
            used_lines.add(cand.line_index)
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
                    timing="after_error",
                    line=cand.line,
                    delay_after_failure_s=max(0.0, delay_s),
                )
            )


def stalled_failures(
    lines: list[str],
    max_tests: int,
    *,
    selected: bool = False,
    allow_auth_document_assertion: bool = True,
) -> tuple[list[_Case], str | None]:
    """Return the failed tests and ``None``, or ``[]`` and why they stand."""
    current: _Case | None = None
    failed: list[_Case] = []
    erred: set[str] = set()
    ended = False
    driver_ended = False
    prev_raw: str | None = None
    last_overall_oslog_at: datetime | None = None
    late_launch_candidates: list[_LateLaunchCandidate] = []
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
                    prev_case_last_oslog_at=last_overall_oslog_at,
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
        if header_stamp is not None:
            if last_overall_oslog_at is None or header_stamp > last_overall_oslog_at:
                last_overall_oslog_at = header_stamp
            if not ended and header_host is not None:
                late_launch = _LAUNCH.search(raw)
                if (
                    late_launch
                    and late_launch["process"] in _POST_FAILURE_LAUNCH_PROCESSES
                    and float(late_launch["seconds"]) >= LAUNCH_STALL_SECONDS
                ):
                    late_launch_candidates.append(
                        _LateLaunchCandidate(
                            line_index=line_index,
                            line=line.strip(),
                            stamp=header_stamp,
                            host=header_host,
                            process=late_launch["process"],
                            seconds=float(late_launch["seconds"]),
                        )
                    )

        if current is not None and current.first_error is None:
            if _ERROR in line:
                current.first_error = line.strip()
                current.first_error_line_index = line_index
                current.awaiting_post_error_oslog = (
                    current.last_oslog_at is not None and _wait_ran_out(current.first_error)
                )
                continue
            stamp = _oslog_stamp(raw)
            if stamp is not None:
                if current.last_oslog_at is not None:
                    gap = (stamp - current.last_oslog_at).total_seconds()
                    if gap >= SILENCE_STALL_SECONDS:
                        _record_silence(current, gap, current.last_oslog_line, line.strip())
                if current.first_oslog_at is None or stamp < current.first_oslog_at:
                    current.first_oslog_at = stamp
                if current.last_oslog_at is None or stamp > current.last_oslog_at:
                    current.last_oslog_at = stamp
                    current.last_oslog_line = line.strip()
                if current.last_in_case_oslog_at is None or stamp > current.last_in_case_oslog_at:
                    current.last_in_case_oslog_at = stamp
                if header_host is not None:
                    current.pre_error_hosts.add(header_host)
            stall = _stall(line)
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
                        )
                    )
                if _is_webcontent_stall(line):
                    current.has_webcontent_stall = True
            auth_stall = _auth_document_stall(line)
            if auth_stall:
                current.auth_document_evidence.append(line.strip())
                if auth_stall not in current.auth_document_stalls:
                    current.auth_document_stalls.append(auth_stall)
        elif current is not None:
            stamp = _oslog_stamp(raw)
            if stamp is not None and (current.last_in_case_oslog_at is None or stamp > current.last_in_case_oslog_at):
                current.last_in_case_oslog_at = stamp
            if current.awaiting_post_error_oslog:
                # XCTest's error line carries no OSLog timestamp, so when the whole
                # process freezes during a wait, the first post-freeze OSLog stamp
                # often arrives right after the error line. Check only that first
                # stamp before fixture teardown or another error.
                if _ERROR in line or _FIXTURE_PREFIX in raw:
                    current.awaiting_post_error_oslog = False
                    continue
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
    _attribute_post_failure_launches(failed, late_launch_candidates)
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


def rc_stalled_failures(lines: list[str]) -> tuple[list[_Case], str | None]:
    """Strict RC gate stall classifier: at most 1 failed test, wait/bootstrap timeout only."""
    return stalled_failures(
        lines,
        max_tests=1,
        selected=True,
        allow_auth_document_assertion=False,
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
