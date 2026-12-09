"""ios-shell reruns a failed XCTest once only when the simulator stalled under it.

Contract: the XCTest step passes after a failure only when every failed test's
own log lines show a WebKit or simulator stall and the rerun of exactly those
tests passes. A crash, an incomplete run, a failure without a stall, or too
many failures fails the step without a rerun. The step's own shell runs here
against a stand-in ``xcodebuild``.
"""

from __future__ import annotations

from datetime import date
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ios" / "scripts"))
from xctest_stall_retry import stalled_failures, weekly_counts  # noqa: E402

STARTED = "Test Case '-[AvibeTests.{cls} {method}]' started."
FAILED = "Test Case '-[AvibeTests.{cls} {method}]' failed (131.147 seconds)."
PASSED = "Test Case '-[AvibeTests.{cls} {method}]' passed (0.010 seconds)."
APP = "2026-11-26 11:17:12.391778+0000 Avibe[26575:76503] [Process] "
SLOW_LAUNCH = APP + "WebContent process (0x1151300c0) took 30.339143 seconds to launch"
HEALTHY_LAUNCH = APP + "WebContent process (0x1151300c0) took 4.306182 seconds to launch"
UNRESPONSIVE = APP + "0x1151300c0 - [PID=41514] WebProcessProxy::didBecomeUnresponsive:"
GPU_UNRESPONSIVE = (
    APP + "0x114168200 - GPUProcessProxy::didBecomeUnresponsive: GPUProcess with PID 46747 "
    "became unresponsive, terminating it"
)
SLOW_BOOTSTRAP = "[iOS fixture] stage=bootstrap settled, elapsed=126.071802084 seconds, route=x"
HEALTHY_BOOTSTRAP = "[iOS fixture] stage=bootstrap settled, elapsed=7.781541666 seconds, route=x"
ERROR = "/Users/runner/work/avibe/avibe/ios/AvibeTests/T.swift:1: error: -[AvibeTests.{cls} {method}] : {message}"
WAIT = (
    "Asynchronous wait failed: Exceeded timeout of 60 seconds, with unfulfilled "
    'expectations: "/api/two-factor/verify in flight".'
)
EVENTUALLY = "failed - The condition did not become true within 140.0 seconds."
FIXTURE = (
    "failed - The signed-in fixture settled on another state: stage=bootstrap settled, "
    "elapsed=120.48599054099999 seconds, route=onboarding"
)
QUICK_FIXTURE = (
    "failed - The signed-in fixture settled on another state: stage=bootstrap settled, "
    "elapsed=2.1 seconds, route=onboarding"
)
ASSERTION = "XCTAssertTrue failed"
RESTARTED = "Restarting after unexpected exit, crash, or test timeout; summary will include totals"
ENDED = ["Test Suite 'All tests' failed at 2026-11-26 11:52:03.198.", "** TEST FAILED **"]


def failure(
    method: str, *lines: str, cls: str = "DirectPathAppTests", message: str = WAIT,
    after: tuple[str, ...] = (),
) -> list[str]:
    """A failed test: its lines, its first failure, then ``after``."""
    names = {"cls": cls, "method": method}
    return [
        STARTED.format(**names),
        *lines,
        ERROR.format(**names, message=message),
        *after,
        FAILED.format(**names),
    ]


def passing(method: str, *lines: str) -> list[str]:
    names = {"cls": "DirectPathAppTests", "method": method}
    return [STARTED.format(**names), *lines, PASSED.format(**names)]


RERUN = {
    "slow launch": [*failure("testA", SLOW_LAUNCH), *ENDED],
    "WebContent unresponsive": [
        *failure("testA", HEALTHY_LAUNCH, UNRESPONSIVE, message=EVENTUALLY), *ENDED,
    ],
    "GPU unresponsive": [*failure("testA", GPU_UNRESPONSIVE), *ENDED],
    "stalled bootstrap": [*failure("testA", SLOW_BOOTSTRAP, message=FIXTURE), *ENDED],
    # The host's log split a passing test's own passed line.
    "a passed line split by the host's log": [
        STARTED.format(cls="DirectPathAppTests", method="testZ"),
        "Test Case '-[AvibeTests.DirectPathAppTests tes2026-11-26 20:11:28.258037+0000 Avibe[1:2] x",
        "tZ]' passed (0.194 seconds).",
        *failure("testA", SLOW_LAUNCH),
        *ENDED,
    ],
    "two stalled tests": [
        *failure("testA", SLOW_LAUNCH),
        *passing("testB"),
        *failure("testC", UNRESPONSIVE, cls="NavigationPolicyTests", message=EVENTUALLY),
        *ENDED,
    ],
}

# Each case with the reason it stands for, so a case cannot pass by being
# turned down for some other reason.
STANDS = {
    # The stall belongs to a test that passed, not to the one that failed.
    "stall in another test": (
        [*passing("testA", SLOW_LAUNCH), *failure("testB"), *ENDED],
        "no simulator stall before the first failure of DirectPathAppTests.testB",
    ),
    "healthy launch and bootstrap": (
        [*failure("testA", HEALTHY_LAUNCH, HEALTHY_BOOTSTRAP), *ENDED],
        "no simulator stall before the first failure of DirectPathAppTests.testA",
    ),
    # The stall came after the test had already failed (master, 11-22).
    "stall after the first failure": (
        [*failure("testA", message=WAIT, after=(UNRESPONSIVE,)), *ENDED],
        "no simulator stall before the first failure of DirectPathAppTests.testA",
    ),
    # A stall does not excuse an assertion.
    "stall and a plain assertion": (
        [*failure("testA", SLOW_LAUNCH, UNRESPONSIVE, message=ASSERTION), *ENDED],
        "the first failure is not a wait that ran out in DirectPathAppTests.testA",
    ),
    # The bootstrap settled quickly on the wrong state: a state failure.
    "stall and a quick wrong bootstrap": (
        [*failure("testA", SLOW_LAUNCH, message=QUICK_FIXTURE), *ENDED],
        "the first failure is not a wait that ran out in DirectPathAppTests.testA",
    ),
    "one of two failures without a stall": (
        [*failure("testA", SLOW_LAUNCH), *failure("testB"), *ENDED],
        "no simulator stall before the first failure of DirectPathAppTests.testB",
    ),
    "crash": (
        [*failure("testA", SLOW_LAUNCH), RESTARTED, *ENDED],
        "crashed or timed out and was restarted",
    ),
    "incomplete run": (failure("testA", SLOW_LAUNCH), "the run did not complete"),
    "no failed test": (["error: build failed", *ENDED], "no test failed"),
    "four stalled tests": (
        [*[line for name in "ABCD" for line in failure(f"test{name}", SLOW_LAUNCH)], *ENDED],
        "4 tests failed",
    ),
    "failed without its started line": (
        [SLOW_LAUNCH, *failure("testA", SLOW_LAUNCH)[2:], *ENDED],
        "DirectPathAppTests.testA failed outside its own lines",
    ),
    # The test host's log split testA's own failed line: its failure cannot
    # be attributed, so nothing is rerun, not even the stalled testB.
    "a failed line split by the host's log": (
        [
            STARTED.format(cls="DirectPathAppTests", method="testA"),
            ERROR.format(cls="DirectPathAppTests", method="testA", message=ASSERTION),
            "Test Case '-[AvibeTests.DirectPathAppTests tes2026-11-26 20:11:28.258037+0000 Avibe[1:2] x",
            "tA]' failed (1.000 seconds).",
            *failure("testB", SLOW_LAUNCH),
            *ENDED,
        ],
        "a failure without its own failed line in DirectPathAppTests.testA",
    ),
}


def run_step(
    tmp_path: Path, log: list[str], rerun_exit: int = 0
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the stall-retry CLI and rerun flow with a stand-in xcodebuild."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    first_log = tmp_path / "first.log"
    first_log.write_text("\n".join(log) + "\n", encoding="utf-8")
    xcodebuild = bin_dir / "xcodebuild"
    # The first call is the full run, which prints the log and fails; any
    # later call is a rerun and ends with ``rerun_exit``.
    xcodebuild.write_text(
        "#!/bin/bash\n"
        f'echo "$*" >> "{calls}"\n'
        f'if [ "$(wc -l < "{calls}")" -eq 1 ]; then cat "{first_log}"; exit 65; fi\n'
        f"exit {rerun_exit}\n",
        encoding="utf-8",
    )
    xcodebuild.chmod(xcodebuild.stat().st_mode | stat.S_IEXEC)
    runner_temp = tmp_path / "temp"
    runner_temp.mkdir()
    script = (
        "set -euo pipefail\n"
        'xctest() { xcodebuild -derivedDataPath "$RUNNER_TEMP/AvibeTestDerivedData" "$@"; }\n'
        'xctest -resultBundlePath "$RUNNER_TEMP/AvibeTests.xcresult" test '
        '2>&1 | tee "$RUNNER_TEMP/AvibeTests.log" && exit 0\n'
        'python3 ios/scripts/xctest_stall_retry.py rerun "$RUNNER_TEMP/AvibeTests.log" '
        '--out "$RUNNER_TEMP/AvibeTests.rerun" --evidence "$RUNNER_TEMP/ios-simulator-stall.txt"\n'
        'rerun=()\n'
        'while IFS= read -r only; do rerun+=("$only"); done < "$RUNNER_TEMP/AvibeTests.rerun"\n'
        'xctest -resultBundlePath "$RUNNER_TEMP/AvibeTestsRerun.xcresult" '
        '"${rerun[@]}" test-without-building\n'
    )
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
        "SIMULATOR_ID": "SIM",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "GITHUB_RUN_ATTEMPT": "2",
    }
    result = subprocess.run(
        [shutil.which("bash") or "bash", "-e", "-c", script],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    return result, calls.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("case", RERUN)
def test_a_failure_the_simulator_stalled_runs_once_more_alone(tmp_path: Path, case: str) -> None:
    result, calls = run_step(tmp_path, RERUN[case])

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(calls) == 2
    assert calls[0].endswith(" test")
    rerun = calls[1].split()
    assert rerun[-1] == "test-without-building"
    failed = [line for line in RERUN[case] if "' failed (" in line]
    expected = {
        "-only-testing:AvibeTests/" + line.split("[AvibeTests.", 1)[1].split("]", 1)[0].replace(" ", "/")
        for line in failed
    }
    assert {arg for arg in rerun if arg.startswith("-only-testing:")} == expected
    assert f"{tmp_path}/temp/AvibeTestDerivedData" in calls[1]
    assert "::warning title=Simulator stall::" in result.stdout
    # The lines that matched are printed, so the rerun shows its evidence.
    stalls = [SLOW_LAUNCH, UNRESPONSIVE, GPU_UNRESPONSIVE, SLOW_BOOTSTRAP]
    printed = result.stdout.split("Matched lines of ", 1)[1]
    evidence = (tmp_path / "temp/ios-simulator-stall.txt").read_text(encoding="utf-8")
    assert evidence.startswith("run attempt: 2\n")
    for line in RERUN[case]:
        assert (f"  {line}\n" in printed) == (line in stalls)
        assert (f"  {line}\n" in evidence) == (line in stalls)
    summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
    for only in expected:
        name = only.split("/", 1)[1].replace("/", ".")
        assert f"- `{name}`: " in summary


@pytest.mark.parametrize("case", STANDS)
def test_any_other_failure_stands_without_a_rerun(tmp_path: Path, case: str) -> None:
    log, reason = STANDS[case]
    result, calls = run_step(tmp_path, log)

    assert result.returncode != 0
    assert len(calls) == 1
    assert "Not rerun:" in result.stderr
    assert reason in result.stderr
    assert not (tmp_path / "temp/ios-simulator-stall.txt").exists()
    assert not (tmp_path / "summary.md").exists()


def test_a_rerun_that_fails_again_fails_the_step(tmp_path: Path) -> None:
    result, calls = run_step(tmp_path, RERUN["slow launch"], rerun_exit=65)

    assert result.returncode != 0
    assert len(calls) == 2


def test_the_stall_evidence_is_uploaded_for_the_weekly_count() -> None:
    # The trusted 4-shard ios-gate workflow runs immediate isolated 1x retry inside
    # gate-shard and cross-attempt server-verified adjudication in ios-gate-verdict
    # (replacing #4817's separate gate-stall-adjudicate and gate-stall-retry jobs).
    # Optional PR stays zero-retry, and lint.yml runs no iOS simulator jobs at all.
    ios_gate = yaml.safe_load((ROOT / ".github/workflows/ios-gate.yml").read_text(encoding="utf-8"))
    assert set(ios_gate["jobs"]) == {
        "prepare",
        "gate-build",
        "gate-shard",
        "ios-gate-verdict",
    }
    assert "xctest_stall_retry" not in yaml.safe_dump(ios_gate["jobs"]["gate-shard"])
    opt_pr = yaml.safe_load((ROOT / ".github/workflows/ios-optional-pr.yml").read_text(encoding="utf-8"))
    assert set(opt_pr["jobs"]) == {
        "prepare",
        "gate-build",
        "gate-shard",
        "ios-optional-pr-verdict",
        "fixture-test",
        "design-frames",
    }
    assert "xctest_stall_retry" not in yaml.safe_dump(opt_pr["jobs"]["fixture-test"])
    assert "xctest_stall_retry" not in yaml.safe_dump(opt_pr["jobs"]["design-frames"])
    lint = yaml.safe_load((ROOT / ".github/workflows/lint.yml").read_text(encoding="utf-8"))
    assert "ios-shell" not in lint["jobs"]
    assert "advisory-ios" not in lint["jobs"]


def test_the_weekly_count_groups_reruns_by_iso_week() -> None:
    # Thursday 2026-11-26: this week starts Monday 11-23.
    created = [
        "2026-11-23T00:00:01Z",  # this week's first second
        "2026-11-26T19:07:51Z",
        "2026-11-22T23:59:59Z",  # last week's last second
        "2026-11-16T08:00:00Z",
        "2026-11-02T08:00:00Z",  # older than the weeks asked for
    ]
    assert weekly_counts(created, 3, date(2026, 11, 26)) == [
        (date(2026, 11, 23), 2),
        (date(2026, 11, 16), 2),
        (date(2026, 11, 9), 0),
    ]


SELECTED_END = [
    "Test Suite 'Selected tests' failed at 2026-11-30 04:43:22.451.",
    "** TEST EXECUTE FAILED **",
]
PA_PREFIX = (
    "2026-11-30 04:17:04.473422+0000 Avibe[7636:58695] [ProcessSuspension] "
    "0x1141d1080 - ProcessAssertion::acquireSync Failed to acquire RBS assertion "
    "'XPCConnectionTerminationWatchdog' for process with PID=17934,"
)
OSLOG_INSERTED = (
    "2026-11-30 04:17:04.478480+0000 Avibe[7636:28653] [cfprefsd] "
    "WebContent[17935] Couldn't open /Library/Managed Preferences/mobile/com.apple.Accessibility.plist "
    "due to No such file or directory"
)
SPLIT_PA_WITH_SPACE = f"{PA_PREFIX} {OSLOG_INSERTED}"
SPLIT_PA_NO_SPACE = f"{PA_PREFIX}{OSLOG_INSERTED}"
INTACT_PA = f"{PA_PREFIX} error: (null)"


def _selected_stalled_log(*extra: str) -> list[str]:
    return [*failure("testA", SLOW_LAUNCH), *passing("testB", *extra), *SELECTED_END]


def test_selected_split_process_assertion_fixture_preserves_stalled_candidate() -> None:
    fixture = ROOT / "tests" / "fixtures" / "ios_xctest_split_process_assertion.txt"
    lines = fixture.read_text(encoding="utf-8").splitlines()

    failed, reason = stalled_failures(lines, 3, selected=True)

    assert reason is None
    assert [(case.target, case.cls, case.method) for case in failed] == [
        ("AvibeTests", "DeviceDescriptionTests", "testTheAppDescribesItselfOnlyToTheSelectedInstance")
    ]
    assert failed[0].stalls == ["the App's bootstrap settled after 121.3 s"]
    assert "DeviceDescriptionTests.swift:94: error:" in (failed[0].first_error or "")

    # The same split continuation also passes with Actions RFC3339 line stamps.
    stamped = [f"2026-11-30T04:17:04.5000000Z {line}" for line in lines]
    failed_stamped, reason_stamped = stalled_failures(stamped, 3, selected=True)
    assert reason_stamped is None
    assert [case.only_testing for case in failed_stamped] == [
        "-only-testing:AvibeTests/DeviceDescriptionTests/testTheAppDescribesItselfOnlyToTheSelectedInstance"
    ]


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param((SPLIT_PA_WITH_SPACE, "error: (null)"), id="split-after-comma-space"),
        pytest.param((SPLIT_PA_NO_SPACE, " error: (null)"), id="split-after-comma-before-space"),
        pytest.param(
            (
                "2026-11-30T04:17:04.4780000Z " + SPLIT_PA_NO_SPACE,
                "2026-11-30T04:17:04.4790000Z  error: (null)",
            ),
            id="actions-stamped-split-before-space",
        ),
        pytest.param(
            (
                f"{PA_PREFIX} 2026-11-30 04:17:04.478480+0000 Avibe[7636:28653] "
                "fopen failed for data file: errno = 2 (No such file or directory)",
                "error: (null)",
            ),
            id="nslog-without-category-inserted",
        ),
    ],
)
def test_selected_accepts_only_exact_split_process_assertion_continuation(extra: tuple[str, ...]) -> None:
    failed, reason = stalled_failures(_selected_stalled_log(*extra), 3, selected=True)
    assert reason is None
    assert [case.name for case in failed] == ["DirectPathAppTests.testA"]


@pytest.mark.parametrize(
    ("lines", "expected_reason"),
    [
        pytest.param(
            _selected_stalled_log("error: (null)"),
            "independent xcodebuild error: error: (null)",
            id="standalone-error-null",
        ),
        pytest.param(
            ["error: (null)", *_selected_stalled_log()],
            "independent xcodebuild error: error: (null)",
            id="error-null-at-start-of-log",
        ),
        pytest.param(
            _selected_stalled_log(INTACT_PA, "error: (null)"),
            "independent xcodebuild error: error: (null)",
            id="intact-process-assertion-then-error-null",
        ),
        pytest.param(
            _selected_stalled_log(f"{PA_PREFIX} ", "error: (null)"),
            "independent xcodebuild error: error: (null)",
            id="truncated-process-assertion-without-inserted-record",
        ),
        pytest.param(
            _selected_stalled_log(
                f"{PA_PREFIX} [iOS fixture] stage=App views invalidated before store removal",
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="non-timestamped-insertion",
        ),
        pytest.param(
            _selected_stalled_log(
                f"{PA_PREFIX} 2026-11-30 04:17:04.478480+0000 OtherProc[9999:1] [cfprefsd] msg",
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="different-host-process-inserted",
        ),
        pytest.param(
            _selected_stalled_log(
                "2026-11-30 04:17:04.473422+0000 Avibe[7636:58695] [ProcessSuspension] "
                "0x1141d1080 - ProcessAssertion::acquireSync Failed to acquire RBS assertion 'XP"
                + OSLOG_INSERTED,
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="split-at-wrong-offset",
        ),
        pytest.param(
            _selected_stalled_log(
                "2026-11-30 04:17:04.473422+0000 Avibe[7636:58695] [ProcessSuspension] "
                "ProcessAssertion::remainingRunTimeInSeconds failed to get identifier for process with PID=0 "
                + OSLOG_INSERTED,
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="other-process-assertion-method",
        ),
        pytest.param(
            _selected_stalled_log(SPLIT_PA_NO_SPACE, "error: (null)"),
            "independent xcodebuild error: error: (null)",
            id="missing-expected-leading-space",
        ),
        pytest.param(
            _selected_stalled_log(SPLIT_PA_WITH_SPACE, " error: (null)"),
            "independent xcodebuild error: error: (null)",
            id="unexpected-extra-leading-space",
        ),
        pytest.param(
            _selected_stalled_log(SPLIT_PA_WITH_SPACE, "", "error: (null)"),
            "independent xcodebuild error: error: (null)",
            id="blank-line-before-continuation",
        ),
        pytest.param(
            _selected_stalled_log(SPLIT_PA_WITH_SPACE, OSLOG_INSERTED, "error: (null)"),
            "independent xcodebuild error: error: (null)",
            id="intervening-oslog-line-before-continuation",
        ),
        pytest.param(
            [
                *failure("testA", SLOW_LAUNCH),
                STARTED.format(cls="DirectPathAppTests", method="testB"),
                SPLIT_PA_WITH_SPACE,
                PASSED.format(cls="DirectPathAppTests", method="testB"),
                "error: (null)",
                *SELECTED_END,
            ],
            "independent xcodebuild error: error: (null)",
            id="intervening-test-case-line-before-error-null",
        ),
        pytest.param(
            _selected_stalled_log(SPLIT_PA_WITH_SPACE, "error: (null)", "error: (null)"),
            "independent xcodebuild error: error: (null)",
            id="second-error-null-after-valid-continuation",
        ),
        pytest.param(
            _selected_stalled_log(SPLIT_PA_WITH_SPACE, "error: (null) trailing"),
            "independent xcodebuild error: error: (null) trailing",
            id="trailing-text-on-continuation",
        ),
        pytest.param(
            _selected_stalled_log(SPLIT_PA_WITH_SPACE, "xcodebuild: error: (null)"),
            "independent xcodebuild error: xcodebuild: error: (null)",
            id="xcodebuild-prefixed-error-null",
        ),
        pytest.param(
            _selected_stalled_log(SPLIT_PA_WITH_SPACE, "fatal error: (null)"),
            "independent xcodebuild error: fatal error: (null)",
            id="fatal-error-null",
        ),
        pytest.param(
            _selected_stalled_log(SPLIT_PA_WITH_SPACE, "Error: (null)"),
            "independent xcodebuild error: Error: (null)",
            id="wrong-case-error-null",
        ),
        pytest.param(
            _selected_stalled_log(
                f"{PA_PREFIX} 2026-11-30 04:17:04.478480+0000 Avibe[7636:28653] error: bad",
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="inserted-record-starts-with-driver-error",
        ),
        pytest.param(
            _selected_stalled_log(
                f"{PA_PREFIX} 2026-11-30 04:17:04.478480+0000 Avibe[7636:28653] "
                "[cfprefsd] xcodebuild: error: Failed to collect test diagnostics.",
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="categorized-inserted-xcodebuild-driver-error",
        ),
        pytest.param(
            _selected_stalled_log(
                f"{PA_PREFIX} 2026-11-30 04:17:04.478480+0000 Avibe[7636:28653] "
                "[cfprefsd] fatal error: separate failure",
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="categorized-inserted-fatal-driver-error",
        ),
        pytest.param(
            _selected_stalled_log(
                f"{PA_PREFIX} 2026-11-30 04:17:04.478480+0000 Avibe[7636:28653] "
                "[cfprefsd] error: separate failure",
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="categorized-inserted-bare-driver-error",
        ),
        pytest.param(
            _selected_stalled_log(
                f"{PA_PREFIX} 2026-11-30 04:17:04.478480+0000 Avibe[7636:28653] [cfprefsd]",
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="categorized-inserted-empty-body",
        ),
        pytest.param(
            _selected_stalled_log(
                f"{PA_PREFIX} 2026-11-30 04:17:04.478480+0000 Avibe[7636:28653] [cfprefsd]   ",
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="categorized-inserted-whitespace-body",
        ),
        pytest.param(
            _selected_stalled_log(
                f"{PA_PREFIX} 2026-11-30 04:17:04.478480+0000 Avibe[7636:28653] [] WebContent[0] msg",
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="ambiguous-empty-category-prefix",
        ),
        pytest.param(
            _selected_stalled_log(
                f"{PA_PREFIX} 2026-11-30 04:17:04.478480+0000 Avibe[7636:28653] "
                "[bad category] WebContent[0] msg",
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="ambiguous-spaced-category-prefix",
        ),
        pytest.param(
            _selected_stalled_log(
                f"{PA_PREFIX} 2026-11-30 04:17:04.478480+0000 Avibe[7636:28653] "
                "[cfprefsd] [nested] xcodebuild: error: Failed to collect test diagnostics.",
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="ambiguous-nested-bracket-prefix",
        ),
        pytest.param(
            _selected_stalled_log(
                f"{PA_PREFIX} 2026-11-30 04:17:04.478480+0000 Avibe[7636:28653] "
                "[unclosed WebContent[0] msg",
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="ambiguous-unclosed-bracket-prefix",
        ),
        pytest.param(
            _selected_stalled_log(
                f"{PA_PREFIX} 2026-11-30 04:17:04.478480+0000 Avibe[7636:28653] "
                "[cfprefsd]WebContent[0] msg",
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="ambiguous-missing-space-after-category",
        ),
        pytest.param(
            _selected_stalled_log(
                f"{PA_PREFIX} 2026-11-30 04:17:04.478480+0000 Avibe[7636:28653] "
                "[cfprefsd]  WebContent[0] msg",
                "error: (null)",
            ),
            "independent xcodebuild error: error: (null)",
            id="ambiguous-double-space-after-category",
        ),
        pytest.param(
            _selected_stalled_log(
                SPLIT_PA_WITH_SPACE,
                "error: (null)",
                'error: Signing for "Avibe" requires a development team.',
            ),
            'independent xcodebuild error: error: Signing for "Avibe" requires a development team.',
            id="independent-signing-error-after-valid-continuation",
        ),
        pytest.param(
            _selected_stalled_log(
                "xcodebuild: error: Failed to collect test diagnostics.",
                SPLIT_PA_WITH_SPACE,
                "error: (null)",
            ),
            "independent xcodebuild error: xcodebuild: error: Failed to collect test diagnostics.",
            id="independent-driver-error-before-valid-continuation",
        ),
        pytest.param(
            _selected_stalled_log(
                SPLIT_PA_WITH_SPACE,
                "error: (null)",
                "App.swift:42: error: cannot find 'foo' in scope",
            ),
            "independent xcodebuild error: App.swift:42: error: cannot find 'foo' in scope",
            id="independent-build-file-error-after-valid-continuation",
        ),
        pytest.param(
            [
                *failure("testA", SLOW_LAUNCH, message=ASSERTION),
                *passing("testB", SPLIT_PA_WITH_SPACE, "error: (null)"),
                *SELECTED_END,
            ],
            "the first failure is not a wait that ran out in DirectPathAppTests.testA",
            id="valid-continuation-does-not-excuse-assertion-failure",
        ),
        pytest.param(
            [
                *failure("testA", HEALTHY_LAUNCH, message=WAIT),
                *passing("testB", SPLIT_PA_WITH_SPACE, "error: (null)"),
                *SELECTED_END,
            ],
            "no simulator stall before the first failure of DirectPathAppTests.testA",
            id="valid-continuation-does-not-excuse-missing-stall",
        ),
        pytest.param(
            [
                *[line for name in "ABCD" for line in failure(f"test{name}", SLOW_LAUNCH)],
                *passing("testE", SPLIT_PA_WITH_SPACE, "error: (null)"),
                *SELECTED_END,
            ],
            "4 tests failed, more than one stall explains",
            id="valid-continuation-keeps-three-test-cap",
        ),
    ],
)
def test_selected_conservatively_rejects_ambiguous_or_independent_errors(
    lines: list[str], expected_reason: str
) -> None:
    failed, reason = stalled_failures(lines, 3, selected=True)
    assert failed == []
    assert reason == expected_reason


AUTH_DOC_STALL_METHOD = "testTenConsecutiveSwitchesOpenWithNotificationsOnWithATransport"
AUTH_DOC_FAILED_SLOW = (
    "2026-11-30 22:24:44.986351+0000 Avibe[24319:71753] "
    "[auth-transport] auth document failed: Avibe.MobileAccountError/1 after 120026 ms"
)
AUTH_DOC_FAILED_FAST = (
    "2026-11-30 22:24:44.986351+0000 Avibe[24319:71753] "
    "[auth-transport] auth document failed: Avibe.MobileAccountError/1 after 99999 ms"
)
AUTH_DOC_ONBOARDING_ERROR = (
    'XCTAssertEqual failed: ("onboarding(Avibe.MobileOnboardingStartScreen.instances)") '
    'is not equal to ("browser(Avibe.MobileRuntimeContext(account: '
    'Avibe.MobileAccount(id: "account-1", email: "max@example.com"), '
    'instance: Avibe.MobileInstance(id: "instance-2", name: "Two", '
    'host: "instance-two.example", url: https://instance-two.example, '
    'relationship: "owner", ownerEmail: Optional("max@example.com"), available: true), '
    'generation: 0, websiteDataStoreIdentifier: 42AE5AA9-5CC5-49C9-830A-F13266A3FBB4))") '
    "- switch 8: the WebView registered while the provider update was in flight"
)


@pytest.mark.parametrize(
    ("fixture_name", "selected", "expected_ms", "expected_launch"),
    [
        pytest.param(
            "ios_xctest_auth_document_stall_master.txt",
            False,
            "120026",
            "WebContent process took 52.0 s to launch",
            id="master-full-run",
        ),
        pytest.param(
            "ios_xctest_auth_document_stall_selected.txt",
            True,
            "120025",
            "WebContent process took 28.9 s to launch",
            id="pr-selected-shard",
        ),
    ],
)
def test_auth_document_stall_fixtures_retry_with_matched_signature(
    fixture_name: str, selected: bool, expected_ms: str, expected_launch: str
) -> None:
    lines = (ROOT / "tests" / "fixtures" / fixture_name).read_text(encoding="utf-8").splitlines()

    failed, reason = stalled_failures(lines, 3, selected=selected)

    assert reason is None
    assert [case.only_testing for case in failed] == [
        f"-only-testing:AvibeTests/DirectPathAppTests/{AUTH_DOC_STALL_METHOD}"
    ]
    assert failed[0].stalls == [
        "WebKit's WebContent process became unresponsive",
        expected_launch,
        f"auth document failed after {expected_ms} ms",
        "assertion after auth document stall",
    ]
    assert any(f"auth document failed: Avibe.MobileAccountError/1 after {expected_ms} ms" in line for line in failed[0].evidence)


def test_auth_document_stall_master_fixture_reruns_once_and_logs_signature(tmp_path: Path) -> None:
    lines = (
        ROOT / "tests" / "fixtures" / "ios_xctest_auth_document_stall_master.txt"
    ).read_text(encoding="utf-8").splitlines()

    result, calls = run_step(tmp_path, lines)

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(calls) == 2
    assert calls[0].endswith(" test")
    rerun = calls[1].split()
    assert rerun[-1] == "test-without-building"
    assert {arg for arg in rerun if arg.startswith("-only-testing:")} == {
        f"-only-testing:AvibeTests/DirectPathAppTests/{AUTH_DOC_STALL_METHOD}"
    }
    assert "auth document failed after 120026 ms" in result.stdout
    assert "assertion after auth document stall" in result.stdout
    evidence = (tmp_path / "temp/ios-simulator-stall.txt").read_text(encoding="utf-8")
    assert "auth document failed after 120026 ms" in evidence
    assert "assertion after auth document stall" in evidence
    assert AUTH_DOC_FAILED_SLOW in evidence
    summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "auth document failed after 120026 ms" in summary
    assert "assertion after auth document stall" in summary


def test_auth_document_stall_rerun_failure_still_fails_step(tmp_path: Path) -> None:
    lines = (
        ROOT / "tests" / "fixtures" / "ios_xctest_auth_document_stall_master.txt"
    ).read_text(encoding="utf-8").splitlines()

    result, calls = run_step(tmp_path, lines, rerun_exit=65)

    assert result.returncode != 0
    assert len(calls) == 2


DETACH_METHOD = "testDetachReopenRequiresRealAuthenticationAcrossEveryRestartOutcome"
DETACH_LAUNCH = (
    "2026-12-01 11:24:37.767479+0000 Avibe[30146:85855] [Process] "
    "WebContent process (0x11a115d80) took 45.395261 seconds to launch"
)
DETACH_AUTH_FAILED = (
    "2026-12-01 11:25:52.457242+0000 Avibe[30146:85855] "
    "[auth-transport] auth document failed: Avibe.MobileAccountError/1 after 120023 ms"
)
DETACH_ASSERTION = 'XCTAssertEqual failed: ("nil") is not equal to ("Optional("account-2")") - durable/different'
CAUGHT_ERROR = 'failed: caught error: "InvalidTransition { phase: idle targetPhase: failed(deinit) }"'


def test_auth_document_stall_generalises_across_direct_path_app_tests(tmp_path: Path) -> None:
    lines = [
        *failure(
            DETACH_METHOD,
            DETACH_LAUNCH,
            DETACH_AUTH_FAILED,
            message=DETACH_ASSERTION,
            after=(
                f"<unknown>:0: error: -[AvibeTests.DirectPathAppTests {DETACH_METHOD}] : {CAUGHT_ERROR}",
            ),
        ),
        *ENDED,
    ]

    result, calls = run_step(tmp_path, lines)

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(calls) == 2
    rerun = calls[1].split()
    assert rerun[-1] == "test-without-building"
    assert {arg for arg in rerun if arg.startswith("-only-testing:")} == {
        f"-only-testing:AvibeTests/DirectPathAppTests/{DETACH_METHOD}"
    }
    assert "WebContent process took 45.4 s to launch" in result.stdout
    assert "auth document failed after 120023 ms" in result.stdout
    assert "assertion after auth document stall" in result.stdout
    evidence = (tmp_path / "temp/ios-simulator-stall.txt").read_text(encoding="utf-8")
    assert DETACH_LAUNCH in evidence
    assert DETACH_AUTH_FAILED in evidence


@pytest.mark.parametrize(
    ("lines", "selected", "expected_reason"),
    [
        pytest.param(
            [
                *failure(
                    DETACH_METHOD,
                    DETACH_LAUNCH,
                    message=DETACH_ASSERTION,
                ),
                *ENDED,
            ],
            False,
            f"the first failure is not a wait that ran out in DirectPathAppTests.{DETACH_METHOD}",
            id="detach-assertion-without-deadline-evidence",
        ),
        pytest.param(
            [
                *failure(
                    DETACH_METHOD,
                    DETACH_LAUNCH,
                    DETACH_AUTH_FAILED,
                    message=CAUGHT_ERROR,
                ),
                *ENDED,
            ],
            False,
            f"the first failure is not a wait that ran out in DirectPathAppTests.{DETACH_METHOD}",
            id="direct-path-caught-error-not-rescued-by-auth-document-stall",
        ),
        pytest.param(
            [
                *failure(
                    AUTH_DOC_STALL_METHOD,
                    SLOW_LAUNCH,
                    AUTH_DOC_FAILED_SLOW,
                    message=AUTH_DOC_ONBOARDING_ERROR,
                ),
                *failure("testAnotherFailure", message=ASSERTION),
                *ENDED,
            ],
            False,
            "the first failure is not a wait that ran out in DirectPathAppTests.testAnotherFailure",
            id="stall-signature-plus-another-failing-test-master",
        ),
        pytest.param(
            [
                *failure(
                    AUTH_DOC_STALL_METHOD,
                    SLOW_LAUNCH,
                    AUTH_DOC_FAILED_SLOW,
                    message=AUTH_DOC_ONBOARDING_ERROR,
                ),
                *failure("testAnotherFailure", message=ASSERTION),
                *SELECTED_END,
            ],
            True,
            "the first failure is not a wait that ran out in DirectPathAppTests.testAnotherFailure",
            id="stall-signature-plus-another-failing-test-selected",
        ),
        pytest.param(
            [
                *failure(
                    AUTH_DOC_STALL_METHOD,
                    SLOW_LAUNCH,
                    AUTH_DOC_FAILED_FAST,
                    message=AUTH_DOC_ONBOARDING_ERROR,
                ),
                *ENDED,
            ],
            False,
            f"the first failure is not a wait that ran out in DirectPathAppTests.{AUTH_DOC_STALL_METHOD}",
            id="auth-document-failed-below-100000ms",
        ),
        pytest.param(
            [
                *failure(
                    AUTH_DOC_STALL_METHOD,
                    HEALTHY_LAUNCH,
                    AUTH_DOC_FAILED_SLOW,
                    message=AUTH_DOC_ONBOARDING_ERROR,
                ),
                *ENDED,
            ],
            False,
            f"the first failure is not a wait that ran out in DirectPathAppTests.{AUTH_DOC_STALL_METHOD}",
            id="missing-webcontent-stall",
        ),
        pytest.param(
            [
                *failure(
                    AUTH_DOC_STALL_METHOD,
                    GPU_UNRESPONSIVE,
                    AUTH_DOC_FAILED_SLOW,
                    message=AUTH_DOC_ONBOARDING_ERROR,
                ),
                *ENDED,
            ],
            False,
            f"the first failure is not a wait that ran out in DirectPathAppTests.{AUTH_DOC_STALL_METHOD}",
            id="gpu-unresponsive-is-not-webcontent-stall",
        ),
        pytest.param(
            [
                *failure(
                    "testOutsideDirectPath",
                    SLOW_LAUNCH,
                    AUTH_DOC_FAILED_SLOW,
                    cls="NavigationPolicyTests",
                    message=DETACH_ASSERTION,
                ),
                *ENDED,
            ],
            False,
            "the first failure is not a wait that ran out in NavigationPolicyTests.testOutsideDirectPath",
            id="deadline-fired-outside-direct-path-app-tests",
        ),
        pytest.param(
            [
                *failure(
                    AUTH_DOC_STALL_METHOD,
                    SLOW_LAUNCH,
                    message=AUTH_DOC_ONBOARDING_ERROR,
                    after=(AUTH_DOC_FAILED_SLOW,),
                ),
                *ENDED,
            ],
            False,
            f"the first failure is not a wait that ran out in DirectPathAppTests.{AUTH_DOC_STALL_METHOD}",
            id="auth-document-failed-after-first-error",
        ),
        pytest.param(
            [
                *failure(
                    DETACH_METHOD,
                    DETACH_LAUNCH,
                    DETACH_AUTH_FAILED,
                    message=DETACH_ASSERTION,
                ),
                RESTARTED,
                *ENDED,
            ],
            False,
            "a test process crashed or timed out and was restarted",
            id="auth-document-stall-with-crash-still-stands",
        ),
    ],
)
def test_auth_document_stall_rejects_non_matching_failures(
    lines: list[str], selected: bool, expected_reason: str
) -> None:
    failed, reason = stalled_failures(lines, 3, selected=selected)
    assert failed == []
    assert reason == expected_reason


@pytest.mark.parametrize(
    ("webcontent_line", "expected_stall"),
    [
        pytest.param(
            SLOW_LAUNCH.replace("2026-11-26 11:17:12", "2026-11-30 22:23:36"),
            "WebContent process took 30.3 s to launch",
            id="slow-launch-only",
        ),
        pytest.param(
            UNRESPONSIVE.replace("2026-11-26 11:17:12", "2026-11-30 22:23:36"),
            "WebKit's WebContent process became unresponsive",
            id="unresponsive-only",
        ),
    ],
)
def test_auth_document_stall_accepts_either_webcontent_stall_signal(
    webcontent_line: str, expected_stall: str
) -> None:
    lines = [
        *failure(
            AUTH_DOC_STALL_METHOD,
            webcontent_line,
            AUTH_DOC_FAILED_SLOW,
            message=AUTH_DOC_ONBOARDING_ERROR,
        ),
        *ENDED,
    ]
    failed, reason = stalled_failures(lines, 3)
    assert reason is None
    assert [case.only_testing for case in failed] == [
        f"-only-testing:AvibeTests/DirectPathAppTests/{AUTH_DOC_STALL_METHOD}"
    ]
    assert failed[0].stalls == [
        expected_stall,
        "auth document failed after 120026 ms",
        "assertion after auth document stall",
    ]


ALARM_METHOD = "testAnAlarmSetOverOneLinkIsCancelledOverTheNext"
ALARM_WAIT = "failed - The condition did not become true within 30.0 seconds."
ALARM_STAMP_111405 = (
    "2026-12-01 11:14:05.496200+0000 Avibe[6015:24664] [Network] "
    "Unexpectedly missing certificate info"
)
ALARM_STAMP_111434 = (
    "2026-12-01 11:14:34.508554+0000 Avibe[6015:24664] [general] "
    "Failed to terminate process: Code=18"
)
ALARM_STAMP_112148 = (
    "2026-12-01 11:21:48.643295+0000 Avibe[6015:27485] [ProcessSuspension] "
    "WebContent[13406] 0x10d068100 - [sessionID=23] WebProcess::updateFreezerStatus: isFreezable=1, error=-1"
)


def test_silence_before_wait_timeout_reruns_once(tmp_path: Path) -> None:
    lines = [
        *failure(
            ALARM_METHOD,
            ALARM_STAMP_111405,
            ALARM_STAMP_112148,
            message=ALARM_WAIT,
        ),
        *ENDED,
    ]

    result, calls = run_step(tmp_path, lines)

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(calls) == 2
    rerun = calls[1].split()
    assert rerun[-1] == "test-without-building"
    assert {arg for arg in rerun if arg.startswith("-only-testing:")} == {
        f"-only-testing:AvibeTests/DirectPathAppTests/{ALARM_METHOD}"
    }
    assert "the test's process was silent for 463 s" in result.stdout
    evidence = (tmp_path / "temp/ios-simulator-stall.txt").read_text(encoding="utf-8")
    assert "the test's process was silent for 463 s" in evidence
    assert ALARM_STAMP_111405 in evidence
    assert ALARM_STAMP_112148 in evidence


@pytest.mark.parametrize("selected", [False, True], ids=["full-run", "selected-shard"])
def test_silence_straddling_unstamped_wait_error_matches_real_alarm_shape(selected: bool) -> None:
    end = SELECTED_END if selected else ENDED
    raw = [
        *failure(
            ALARM_METHOD,
            ALARM_STAMP_111405,
            ALARM_STAMP_111434,
            "[main-thread watchdog] held over 1 s in -[DirectPathAppTests testAnAlarmSetOverOneLinkIsCancelledOverTheNext]",
            message=ALARM_WAIT,
            after=(
                ALARM_STAMP_112148,
                "[iOS fixture] stage=App views invalidated before store removal",
            ),
        ),
        *end,
    ]
    # Actions timestamps are ignored when parsing OSLog stamps.
    stamped = [f"2026-12-01T11:49:04.4400000Z {line}" for line in raw]

    failed, reason = stalled_failures(stamped, 3, selected=selected)

    assert reason is None
    assert [case.only_testing for case in failed] == [
        f"-only-testing:AvibeTests/DirectPathAppTests/{ALARM_METHOD}"
    ]
    assert failed[0].stalls == ["the test's process was silent for 434 s"]
    assert any(ALARM_STAMP_111434 in line for line in failed[0].evidence)
    assert any(ALARM_STAMP_112148 in line for line in failed[0].evidence)


def test_silence_at_exact_120s_threshold_counts_as_stall() -> None:
    first = "2026-12-01 11:14:00.000000+0000 Avibe[6015:24664] [Process] start"
    second = "2026-12-01 11:16:00.000000+0000 Avibe[6015:24664] [Process] resume"
    lines = [*failure(ALARM_METHOD, first, second, message=ALARM_WAIT), *ENDED]

    failed, reason = stalled_failures(lines, 3)

    assert reason is None
    assert failed[0].stalls == ["the test's process was silent for 120 s"]


@pytest.mark.parametrize(
    ("lines", "expected_reason"),
    [
        pytest.param(
            [
                *failure(
                    ALARM_METHOD,
                    ALARM_STAMP_111405,
                    ALARM_STAMP_112148,
                    message=ASSERTION,
                ),
                *ENDED,
            ],
            f"the first failure is not a wait that ran out in DirectPathAppTests.{ALARM_METHOD}",
            id="463s-gap-with-assertion-stands",
        ),
        pytest.param(
            [
                *failure(
                    ALARM_METHOD,
                    ALARM_STAMP_111434,
                    message=ASSERTION,
                    after=(ALARM_STAMP_112148,),
                ),
                *ENDED,
            ],
            f"the first failure is not a wait that ran out in DirectPathAppTests.{ALARM_METHOD}",
            id="straddling-434s-gap-with-assertion-stands",
        ),
        pytest.param(
            [
                *failure(
                    ALARM_METHOD,
                    ALARM_STAMP_111405,
                    ALARM_STAMP_112148,
                    message=CAUGHT_ERROR,
                ),
                *ENDED,
            ],
            f"the first failure is not a wait that ran out in DirectPathAppTests.{ALARM_METHOD}",
            id="463s-gap-with-thrown-error-stands",
        ),
        pytest.param(
            [
                *failure(
                    ALARM_METHOD,
                    "2026-12-01 11:14:00.000000+0000 Avibe[6015:24664] [Process] a",
                    "2026-12-01 11:15:59.000000+0000 Avibe[6015:24664] [Process] b",
                    message=ALARM_WAIT,
                ),
                *ENDED,
            ],
            f"no simulator stall before the first failure of DirectPathAppTests.{ALARM_METHOD}",
            id="119s-gap-below-threshold-stands",
        ),
        pytest.param(
            [
                *failure(
                    ALARM_METHOD,
                    "2026-12-01 11:14:00.000000+0000 Avibe[6015:24664] [Process] a",
                    message=ALARM_WAIT,
                    after=("2026-12-01 11:15:59.900000+0000 Avibe[6015:24664] [Process] b",),
                ),
                *ENDED,
            ],
            f"no simulator stall before the first failure of DirectPathAppTests.{ALARM_METHOD}",
            id="straddling-119.9s-gap-below-threshold-stands",
        ),
        pytest.param(
            [
                *failure(
                    ALARM_METHOD,
                    ALARM_STAMP_111434,
                    message=ALARM_WAIT,
                    after=(
                        "2026-12-01 11:14:35.508554+0000 Avibe[6015:24664] [Process] immediate teardown",
                        ALARM_STAMP_112148,
                    ),
                ),
                *ENDED,
            ],
            f"no simulator stall before the first failure of DirectPathAppTests.{ALARM_METHOD}",
            id="gap-strictly-after-first-error-stands",
        ),
        pytest.param(
            [
                *failure(
                    ALARM_METHOD,
                    ALARM_STAMP_111434,
                    message=ALARM_WAIT,
                    after=(
                        "[iOS fixture] stage=App views invalidated before store removal",
                        "[iOS fixture] stage=store removal, identifier=X, removed=false, WebKit did not answer within 10.0 seconds",
                        ALARM_STAMP_112148,
                    ),
                ),
                *ENDED,
            ],
            f"no simulator stall before the first failure of DirectPathAppTests.{ALARM_METHOD}",
            id="gap-after-fixture-teardown-starts-stands",
        ),
        pytest.param(
            [
                *failure(
                    ALARM_METHOD,
                    ALARM_STAMP_111434,
                    message=ALARM_WAIT,
                    after=(
                        f"<unknown>:0: error: -[AvibeTests.DirectPathAppTests {ALARM_METHOD}] : {CAUGHT_ERROR}",
                        ALARM_STAMP_112148,
                    ),
                ),
                *ENDED,
            ],
            f"no simulator stall before the first failure of DirectPathAppTests.{ALARM_METHOD}",
            id="gap-after-second-error-stands",
        ),
        pytest.param(
            [
                *failure(
                    ALARM_METHOD,
                    "2026-12-01 11:29:51.008980+0000 Avibe[30146:198726] [] msg1",
                    "2026-12-01 11:29:51.009861+002026-12-01 11:29:51.194847+0000 Avibe[30146:85855] [API] spliced",
                    "2026-12-01 11:29:51.547698+0000 Avibe[30146:85855] [auth-transport] msg2",
                    message=ALARM_WAIT,
                ),
                *ENDED,
            ],
            f"no simulator stall before the first failure of DirectPathAppTests.{ALARM_METHOD}",
            id="spliced-oslog-timezone-does-not-fabricate-gap",
        ),
        pytest.param(
            [
                *failure(
                    ALARM_METHOD,
                    "2026-12-01 11:14:01.000000+0000 Avibe[6015:24664] [Process] later-thread",
                    "2026-12-01 11:14:00.000000+0000 Avibe[6015:24665] [Process] slightly-earlier-thread",
                    "2026-12-01 11:16:00.000000+0000 Avibe[6015:24664] [Process] 119s-after-latest",
                    message=ALARM_WAIT,
                ),
                *ENDED,
            ],
            f"no simulator stall before the first failure of DirectPathAppTests.{ALARM_METHOD}",
            id="out-of-order-oslog-stamp-does-not-fabricate-120s-gap",
        ),
        pytest.param(
            [
                *failure(
                    ALARM_METHOD,
                    ALARM_STAMP_111405,
                    ALARM_STAMP_112148,
                    message=ALARM_WAIT,
                ),
                RESTARTED,
                *ENDED,
            ],
            "a test process crashed or timed out and was restarted",
            id="silence-with-crash-still-stands",
        ),
    ],
)
def test_silence_rejects_non_qualifying_failures(lines: list[str], expected_reason: str) -> None:
    failed, reason = stalled_failures(lines, 3)
    assert failed == []
    assert reason == expected_reason


# ---------------------------------------------------------------------------
# RC Option A: real hosted log + real xcresult timing fixtures, exact
# 4-condition conjunction (zero ms tolerance), strict causal attribution,
# raw unprefixed + prefixed positive controls, and RC all-or-nothing negatives.
# ---------------------------------------------------------------------------

import json  # noqa: E402
import plistlib  # noqa: E402
import shutil as _shutil  # noqa: E402
import subprocess as _subprocess  # noqa: E402
import zipfile as _zipfile  # noqa: E402

from xctest_stall_retry import (  # noqa: E402
    CaseEventTiming,
    XCRESULT_CLOCK_NAME,
    XCRESULT_FIRST_FAILURE_SOURCE,
    XCRESULT_TEST_START_SOURCE,
    XCRESULT_TIMING_SCHEMA_VERSION,
    extract_xcresult_case_timings,
    parse_timing_payload,
    rc_stalled_failures,
)


def _strip_actions_stamps(lines: list[str]) -> list[str]:
    import re as _re
    return [_re.sub(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ", "", line) for line in lines]


def _load_real_rc_timings(incident_key: str) -> dict[str, CaseEventTiming]:
    doc = json.loads(
        (ROOT / "tests" / "fixtures" / "ios_xctest_rc_stall_real_xcresult_timings.json").read_text(encoding="utf-8")
    )
    payload = doc["incidents"][incident_key]["timing_payload"]
    return parse_timing_payload(payload, expected_target="AvibeTests")


@pytest.mark.parametrize("raw_mode", [False, True], ids=["actions-stamped", "raw-unprefixed"])
def test_rc_classifier_matches_real_hosted_47046112625_gpu_0752_fixture(raw_mode: bool) -> None:
    """Real job 144077992905 (07:52) + real xcresult 15702316985: 130.7s GPU launch + 140s timeout."""
    raw = (ROOT / "tests" / "fixtures" / "ios_xctest_rc_stall_47046112625_gpu_0752.txt").read_text(encoding="utf-8").splitlines()
    if raw_mode:
        raw = _strip_actions_stamps(raw)
    lines = [*raw, *SELECTED_END]
    timings = _load_real_rc_timings("47046112625_gpu_0752")

    failed, reason = rc_stalled_failures(lines, case_timings=timings)

    assert reason is None
    assert [c.full_id for c in failed] == [
        "AvibeTests/DirectPathAppTests/testAccountReopenedDuringRefreshPushCleanupBootstrapsSignedOut"
    ]
    assert "GPU process took 130.7 s to launch" in failed[0].stalls
    assert failed[0].event_timing is not None
    assert failed[0].event_timing.test_start_raw == "2026-12-03T07:49:43.413+0000"
    assert failed[0].event_timing.first_failure_time_raw == "2026-12-03T07:52:23.956+0000"
    assert any(
        le.process == "GPU"
        and pytest.approx(le.seconds, abs=1e-6) == 130.716002
        and le.timing == "before_error"
        and le.host == "Avibe[30434]"
        and le.launch_start == "2026-12-03T07:50:00.267099+0000"
        and le.launch_end == "2026-12-03T07:52:10.983101+0000"
        for le in failed[0].launch_evidence
    )


@pytest.mark.parametrize("raw_mode", [False, True], ids=["actions-stamped", "raw-unprefixed"])
@pytest.mark.parametrize("drop_bootstrap_line", [False, True], ids=["full-real-log", "late-launch-only-without-bootstrap-line"])
def test_rc_classifier_matches_real_hosted_47046112625_webcontent_0759_fixture(
    raw_mode: bool, drop_bootstrap_line: bool
) -> None:
    """Real job 144077992905 (07:59) + real xcresult 15702316985: 152.2s WebContent launch +32.009s after failure."""
    raw = (ROOT / "tests" / "fixtures" / "ios_xctest_rc_stall_47046112625_webcontent_0759.txt").read_text(encoding="utf-8").splitlines()
    if drop_bootstrap_line:
        raw = [line for line in raw if "[iOS fixture] stage=bootstrap settled," not in line]
    if raw_mode:
        raw = _strip_actions_stamps(raw)
    lines = [
        *raw,
        "Test Case '-[AvibeTests.DirectPathAppTests testAFailedOpenNeverLocksTheUserOutAndRetryTriesEveryWayIn]' passed (29.100 seconds).",
        *SELECTED_END,
    ]
    timings = _load_real_rc_timings("47046112625_webcontent_0759")

    failed, reason = rc_stalled_failures(lines, case_timings=timings)

    assert reason is None
    assert [c.full_id for c in failed] == [
        "AvibeTests/DirectPathAppTests/testADropUnderDirectOnlyReopensTheInstanceOnceAndKeepsTheChoice"
    ]
    assert "WebContent process took 152.2 s to launch" in failed[0].stalls
    late = [le for le in failed[0].launch_evidence if le.timing == "after_error"]
    assert len(late) == 1
    assert late[0].process == "WebContent"
    assert late[0].host == "Avibe[30434]"
    assert pytest.approx(late[0].seconds, abs=1e-6) == 152.237295
    assert late[0].launch_start == "2026-12-03T07:57:20.191284+0000"
    assert late[0].launch_end == "2026-12-03T07:59:52.428579+0000"
    assert late[0].delay_after_failure_s is not None and pytest.approx(late[0].delay_after_failure_s, abs=1e-6) == 32.008579
    assert "took 152.237295 seconds to launch" in late[0].line


@pytest.mark.parametrize("raw_mode", [False, True], ids=["actions-stamped", "raw-unprefixed"])
def test_rc_classifier_matches_real_hosted_47030117969_held_gate_0435_fixture(raw_mode: bool) -> None:
    """Real job 143995464759 (held-gate 04:35) + real xcresult 15689015396: 38.1s WebContent launch +7.807s after failure.

    Notably, real launch_start (04:34:39.435617) precedes xcresult test_start
    (04:34:39.448000) by 12.4 ms, while launch_end (04:35:17.571116) > test_start,
    launch_start <= first_failure_time (04:35:09.764000), and launch_end <=
    first_failure_time + 60s. Zero millisecond tolerance is used.
    """
    raw = (ROOT / "tests" / "fixtures" / "ios_xctest_rc_stall_47030117969_held_gate_0435.txt").read_text(encoding="utf-8").splitlines()
    if raw_mode:
        raw = _strip_actions_stamps(raw)
    lines = [
        *raw,
        "Test Case '-[AvibeTests.DirectPathAppTests testAnEarlierVersionsFaultNoteIsRemovedUnreadAndOnlyWithATransport]' passed (5.321 seconds).",
        *SELECTED_END,
    ]
    timings = _load_real_rc_timings("47030117969_held_gate_0435")

    failed, reason = rc_stalled_failures(lines, case_timings=timings)

    assert reason is None
    assert [c.full_id for c in failed] == [
        "AvibeTests/DirectPathAppTests/testAnAutomaticLoadThatMeetsAHeldGateIsMadeOnceWhenTheGateOpens"
    ]
    assert failed[0].stalls == ["WebContent process took 38.1 s to launch"]
    assert len(failed[0].launch_evidence) == 1
    le = failed[0].launch_evidence[0]
    assert le.process == "WebContent"
    assert le.timing == "after_error"
    assert le.host == "Avibe[32324]"
    assert pytest.approx(le.seconds, abs=1e-6) == 38.135499
    assert le.launch_start == "2026-12-03T04:34:39.435617+0000"
    assert le.launch_end == "2026-12-03T04:35:17.571116+0000"
    assert le.delay_after_failure_s is not None and pytest.approx(le.delay_after_failure_s, abs=1e-6) == 7.807116
    assert "took 38.135499 seconds to launch" in le.line


def test_rc_classifier_refuses_to_guess_when_structured_xcresult_timings_are_missing() -> None:
    """Missing structured xcresult event timing fails closed across ALL three real incidents; never falls back to silence/bootstrap/Actions."""
    gpu_raw = (ROOT / "tests" / "fixtures" / "ios_xctest_rc_stall_47046112625_gpu_0752.txt").read_text(encoding="utf-8").splitlines()
    failed_gpu, reason_gpu = rc_stalled_failures([*gpu_raw, *SELECTED_END], case_timings=None)
    assert failed_gpu == []
    assert reason_gpu is not None and "no simulator stall" in reason_gpu

    wc_raw = (ROOT / "tests" / "fixtures" / "ios_xctest_rc_stall_47046112625_webcontent_0759.txt").read_text(encoding="utf-8").splitlines()
    wc_lines = [
        *wc_raw,
        "Test Case '-[AvibeTests.DirectPathAppTests testAFailedOpenNeverLocksTheUserOutAndRetryTriesEveryWayIn]' passed (29.100 seconds).",
        *SELECTED_END,
    ]
    failed_wc, reason_wc = rc_stalled_failures(wc_lines, case_timings=None)
    assert failed_wc == []
    assert reason_wc is not None and "no simulator stall" in reason_wc

    held_raw = (ROOT / "tests" / "fixtures" / "ios_xctest_rc_stall_47030117969_held_gate_0435.txt").read_text(encoding="utf-8").splitlines()
    held_lines = [
        *held_raw,
        "Test Case '-[AvibeTests.DirectPathAppTests testAnEarlierVersionsFaultNoteIsRemovedUnreadAndOnlyWithATransport]' passed (5.321 seconds).",
        *SELECTED_END,
    ]
    failed_hg, reason_hg = rc_stalled_failures(held_lines, case_timings=None)
    assert failed_hg == []
    assert reason_hg is not None and "no simulator stall" in reason_hg


@pytest.mark.parametrize(
    ("signal_kind", "extra_lines", "error_msg"),
    [
        pytest.param(
            "webcontent-unresponsive-only",
            [
                "2026-12-03 10:00:05.000000+0000 Avibe[500:10] [Process] WebProcessProxy::didBecomeUnresponsive",
            ],
            WAIT,
            id="p1-webcontent-unresponsive-rejected",
        ),
        pytest.param(
            "gpu-unresponsive-only",
            [
                "2026-12-03 10:00:05.000000+0000 Avibe[500:10] [Process] GPUProcessProxy::didBecomeUnresponsive",
            ],
            WAIT,
            id="p1-gpu-unresponsive-rejected",
        ),
        pytest.param(
            "oslog-silence-120s-only",
            [
                "2026-12-03 10:00:01.000000+0000 Avibe[500:10] [Process] before-silence",
                "2026-12-03 10:02:15.000000+0000 Avibe[500:10] [Process] after-134s-silence",
            ],
            WAIT,
            id="p1-silence-120s-rejected",
        ),
        pytest.param(
            "circular-slow-bootstrap-only",
            [
                "2026-12-03 10:00:01.000000+0000 Avibe[500:10] [Process] begin",
                "2026-12-03 10:01:59.000000+0000 Avibe[500:10] [Process] still-alive",
                "[iOS fixture] stage=bootstrap settled, elapsed=120.0 seconds, route=onboarding",
            ],
            "failed - The signed-in fixture did not bootstrap: stage=bootstrap settled, elapsed=120.0 seconds, route=onboarding",
            id="p1-circular-bootstrap-rejected",
        ),
        pytest.param(
            "networking-launch-25s-before-error",
            [
                "2026-12-03 10:00:01.000000+0000 Avibe[500:10] [Process] begin",
                "2026-12-03 10:00:26.000000+0000 Avibe[500:10] [Process] Networking process (0x116198180) took 25.000000 seconds to launch",
            ],
            WAIT,
            id="p1-networking-launch-before-error-rejected",
        ),
    ],
)
def test_rc_classifier_rejects_legacy_pr_signals_even_with_valid_xcresult_timing(
    signal_kind: str, extra_lines: list[str], error_msg: str
) -> None:
    """P1: RC mode admits ONLY GPU/WebContent launches proven by the 4 inequalities; legacy PR signals are rejected."""
    lines = [
        STARTED.format(cls="DirectPathAppTests", method="testTarget"),
        *extra_lines,
        ERROR.format(cls="DirectPathAppTests", method="testTarget", message=error_msg),
        "Test Case '-[AvibeTests.DirectPathAppTests testTarget]' failed (125.000 seconds).",
        *SELECTED_END,
    ]
    timings = _timing_for_test_target(
        test_start="2026-12-03T10:00:00.000000+0000",
        first_failure_time="2026-12-03T10:02:20.000000+0000",
        first_failure_message=error_msg,
    )
    failed, reason = rc_stalled_failures(lines, case_timings=timings)
    assert failed == [], signal_kind
    assert reason is not None and "no simulator stall" in reason, signal_kind


def test_rc_classifier_spliced_oslog_line_uses_launch_records_own_header() -> None:
    """P3: on a spliced line, launch_end and host come from the OSLog header immediately before the launch text."""
    # Probe 1: earlier header is at +20s after failure (10:00:50), but the launch record's OWN header is
    # at +70s after failure (10:01:40, > 60s) -> MUST REJECT.
    spliced_late = (
        "2026-12-03 10:00:50.000000+0000 Avibe[500:11] [Proc"
        "2026-12-03 10:01:40.000000+0000 Avibe[500:10] [Process] "
        "WebContent process (0x1) took 75.000000 seconds to launch"
    )
    timings = _timing_for_test_target(
        test_start="2026-12-03T10:00:00.000000+0000",
        first_failure_time="2026-12-03T10:00:30.000000+0000",
        first_failure_message=WAIT,
    )
    lines_late = [
        STARTED.format(cls="DirectPathAppTests", method="testTarget"),
        "2026-12-03 10:00:00.100000+0000 Avibe[500:10] [Process] begin",
        ERROR.format(cls="DirectPathAppTests", method="testTarget", message=WAIT),
        "Test Case '-[AvibeTests.DirectPathAppTests testTarget]' failed (31.000 seconds).",
        STARTED.format(cls="DirectPathAppTests", method="testNext"),
        spliced_late,
        PASSED.format(cls="DirectPathAppTests", method="testNext"),
        *SELECTED_END,
    ]
    failed, reason = rc_stalled_failures(lines_late, case_timings=timings)
    assert failed == []
    assert reason is not None

    # Probe 2: earlier header has matching host Avibe[500], but launch record's OWN header has different host Avibe[999] -> REJECT.
    spliced_wrong_host = (
        "2026-12-03 10:00:50.000000+0000 Avibe[500:11] [Proc"
        "2026-12-03 10:00:55.000000+0000 Avibe[999:10] [Process] "
        "WebContent process (0x1) took 35.000000 seconds to launch"
    )
    lines_wrong_host = [line if line != spliced_late else spliced_wrong_host for line in lines_late]
    failed_wh, reason_wh = rc_stalled_failures(lines_wrong_host, case_timings=timings)
    assert failed_wh == []
    assert reason_wh is not None

    # Probe 3: spliced prefix from earlier record, launch record's OWN header IS valid (+25s, Avibe[500]) -> ACCEPTED with OWN timestamp.
    spliced_valid = (
        "2026-12-03 10:00:10.000000+0000 Avibe[999:11] [Proc"
        "2026-12-03 10:00:55.000000+0000 Avibe[500:10] [Process] "
        "WebContent process (0x1) took 35.000000 seconds to launch"
    )
    lines_valid = [line if line != spliced_late else spliced_valid for line in lines_late]
    failed_ok, reason_ok = rc_stalled_failures(lines_valid, case_timings=timings)
    assert reason_ok is None and len(failed_ok) == 1
    assert failed_ok[0].launch_evidence[0].launch_end == "2026-12-03T10:00:55.000000+0000"
    assert failed_ok[0].launch_evidence[0].host == "Avibe[500]"


def test_rc_classifier_enforces_pre_error_host_when_xcresult_omits_host_process() -> None:
    """Mutation coverage: even when xcresult timing has host_process=None, different OSLog host is rejected."""
    timings_no_host = _timing_for_test_target(host_process=None)
    lines_diff_host = _structured_launch_log(
        launch_host="Avibe[999:10]",
        launch_seconds="35.000000",
        launch_stamp="2026-12-03 10:01:00.000000+0000",
    )
    failed_bad, reason_bad = rc_stalled_failures(lines_diff_host, case_timings=timings_no_host)
    assert failed_bad == []
    assert reason_bad is not None

    lines_same_host = _structured_launch_log(
        launch_host="Avibe[500:10]",
        launch_seconds="35.000000",
        launch_stamp="2026-12-03 10:01:00.000000+0000",
    )
    failed_ok, reason_ok = rc_stalled_failures(lines_same_host, case_timings=timings_no_host)
    assert reason_ok is None and len(failed_ok) == 1


def _timing_for_test_target(
    *,
    test_start: str = "2026-12-03T10:00:00.000000+0000",
    first_failure_time: str = "2026-12-03T10:00:40.000000+0000",
    first_failure_message: str = WAIT,
    host_process: str | None = "Avibe[500]",
    clock: str = XCRESULT_CLOCK_NAME,
    test_start_source: str = XCRESULT_TEST_START_SOURCE,
    first_failure_source: str = XCRESULT_FIRST_FAILURE_SOURCE,
) -> dict[str, CaseEventTiming]:
    payload: dict[str, object] = {
        "schema_version": XCRESULT_TIMING_SCHEMA_VERSION,
        "clock": clock,
        "target": "AvibeTests",
        "failed_cases": {
            "AvibeTests/DirectPathAppTests/testTarget": {
                "clock": clock,
                "test_start": test_start,
                "test_start_source": test_start_source,
                "first_failure_time": first_failure_time,
                "first_failure_source": first_failure_source,
                "first_failure_message": first_failure_message,
                **({"host_process": host_process} if host_process is not None else {}),
            }
        },
    }
    return parse_timing_payload(payload, expected_target="AvibeTests")


def _structured_launch_log(
    *,
    process: str = "WebContent",
    launch_seconds: str = "20.000000",
    launch_stamp: str = "2026-12-03 10:01:00.000000+0000",
    launch_host: str = "Avibe[500:10]",
    launch_position: str = "after_case",  # "before_case" | "before_error" | "after_case"
    message: str = WAIT,
    pre_error_oslog: str | None = "2026-12-03 10:00:10.000000+0000 Avibe[500:10] [Process] wait",
    duration: str = "40.500",
) -> list[str]:
    launch_line = (
        f"{launch_stamp} {launch_host} [Process] {process} process (0x1160fc0c0) "
        f"took {launch_seconds} seconds to launch"
    )
    lines: list[str] = [
        STARTED.format(cls="DirectPathAppTests", method="testPrev"),
        "2026-12-03 09:59:59.000000+0000 Avibe[500:10] [Process] prev",
    ]
    if launch_position == "before_case":
        lines.append(launch_line)
    lines.append(PASSED.format(cls="DirectPathAppTests", method="testPrev"))
    lines.append(STARTED.format(cls="DirectPathAppTests", method="testTarget"))
    if pre_error_oslog is not None:
        lines.append(pre_error_oslog)
    if launch_position == "before_error":
        lines.append(launch_line)
    lines.append(ERROR.format(cls="DirectPathAppTests", method="testTarget", message=message))
    lines.append(f"Test Case '-[AvibeTests.DirectPathAppTests testTarget]' failed ({duration} seconds).")
    lines.append(STARTED.format(cls="DirectPathAppTests", method="testAfter"))
    if launch_position == "after_case":
        lines.append(launch_line)
    lines.append(PASSED.format(cls="DirectPathAppTests", method="testAfter"))
    lines.extend(SELECTED_END)
    return lines


@pytest.mark.parametrize(
    ("log_kwargs", "timing_kwargs", "accepted"),
    [
        # 1. Exact lower bound duration == 20.000000s, launch_start == first_failure_time (10:00:40),
        #    launch_end == 10:01:00 (delay 20s <= 60s).
        pytest.param(
            {"launch_seconds": "20.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"},
            {},
            True,
            id="exact-20s-and-launch-start-at-failure-accepted",
        ),
        # 2. Duration 19.999999s (1 microsecond below 20s) -> REJECTED (zero ms tolerance).
        pytest.param(
            {"launch_seconds": "19.999999", "launch_stamp": "2026-12-03 10:00:59.999999+0000"},
            {},
            False,
            id="below-20s-by-1us-rejected",
        ),
        # 3. Launch started BEFORE test_start (09:59:55) and ended AFTER test_start (10:00:20) -> ACCEPTED
        #    (no requirement that launch_start > test_start).
        pytest.param(
            {"launch_position": "before_error", "launch_seconds": "25.000000", "launch_stamp": "2026-12-03 10:00:20.000000+0000"},
            {},
            True,
            id="started-before-test-start-ended-after-test-start-accepted",
        ),
        # 4. Launch started AFTER test_start (10:00:05) and before first_failure_time -> ACCEPTED
        #    (no requirement that launch_start <= test_start).
        pytest.param(
            {"launch_seconds": "45.000000", "launch_stamp": "2026-12-03 10:00:50.000000+0000"},
            {},
            True,
            id="started-after-test-start-before-failure-accepted",
        ),
        # 5. launch_end == test_start + 0.000001s (strictly > test_start) -> ACCEPTED.
        pytest.param(
            {"launch_position": "before_error", "launch_seconds": "25.000000", "launch_stamp": "2026-12-03 10:00:00.000001+0000"},
            {},
            True,
            id="launch-end-1us-after-test-start-accepted",
        ),
        # 6. launch_end == test_start (finished at test_start, not > test_start) -> REJECTED.
        pytest.param(
            {"launch_position": "before_error", "launch_seconds": "25.000000", "launch_stamp": "2026-12-03 10:00:00.000000+0000"},
            {},
            False,
            id="launch-end-equal-to-test-start-rejected",
        ),
        # 7. launch_end < test_start (finished before test started) -> REJECTED.
        pytest.param(
            {"launch_position": "before_error", "launch_seconds": "25.000000", "launch_stamp": "2026-12-03 09:59:59.999999+0000"},
            {},
            False,
            id="launch-end-before-test-start-rejected",
        ),
        # 8. Exact +60.000000s delay after first_failure_time (10:01:40 - 10:00:40 == 60s) -> ACCEPTED.
        pytest.param(
            {"process": "GPU", "launch_seconds": "80.000000", "launch_stamp": "2026-12-03 10:01:40.000000+0000"},
            {},
            True,
            id="exact-60s-delay-gpu-accepted",
        ),
        # 9. +60.000001s delay after first_failure_time (1us over 60s) -> REJECTED (zero ms tolerance).
        pytest.param(
            {"process": "GPU", "launch_seconds": "80.000001", "launch_stamp": "2026-12-03 10:01:40.000001+0000"},
            {},
            False,
            id="over-60s-delay-by-1us-rejected",
        ),
        # 10. launch_start 1us AFTER first_failure_time (10:01:00.000001 - 20 = 10:00:40.000001 > 10:00:40) -> REJECTED.
        pytest.param(
            {"launch_seconds": "20.000000", "launch_stamp": "2026-12-03 10:01:00.000001+0000"},
            {},
            False,
            id="launch-started-1us-after-failure-rejected",
        ),
        # 11. Another test's window (next test started at 10:00:45, WebContent took 25s -> launch_start 10:00:45 > 10:00:40) -> REJECTED.
        pytest.param(
            {"launch_seconds": "25.000000", "launch_stamp": "2026-12-03 10:01:10.000000+0000"},
            {},
            False,
            id="other-test-window-after-failure-rejected",
        ),
        # 12. Launch line logged inside previous test's lines before target started -> REJECTED.
        pytest.param(
            {"launch_position": "before_case", "launch_seconds": "25.000000", "launch_stamp": "2026-12-03 10:00:05.000000+0000"},
            {},
            False,
            id="launch-printed-in-previous-test-section-rejected",
        ),
        # 13. Networking process -> REJECTED (only GPU/WebContent allowed in post-failure window).
        pytest.param(
            {"process": "Networking", "launch_seconds": "30.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"},
            {},
            False,
            id="networking-post-failure-rejected",
        ),
        # 14. Real assertion + slow launch -> REJECTED in RC mode.
        pytest.param(
            {"message": ASSERTION, "launch_seconds": "45.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"},
            {"first_failure_message": ASSERTION},
            False,
            id="real-assertion-with-slow-launch-rejected",
        ),
        # 15. Different host PID -> REJECTED.
        pytest.param(
            {"launch_host": "Avibe[999:10]", "launch_seconds": "35.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"},
            {},
            False,
            id="different-host-pid-rejected",
        ),
        # 16. Different host process name -> REJECTED.
        pytest.param(
            {"launch_host": "OtherApp[500:10]", "launch_seconds": "35.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"},
            {},
            False,
            id="different-host-name-rejected",
        ),
        # 17. xcresult host_process disagrees with OSLog host -> REJECTED.
        pytest.param(
            {"launch_seconds": "35.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"},
            {"host_process": "Avibe[777]"},
            False,
            id="xcresult-host-mismatch-rejected",
        ),
        # 18. Missing pre-error host OSLog lines -> REJECTED.
        pytest.param(
            {"pre_error_oslog": None, "launch_seconds": "35.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"},
            {},
            False,
            id="missing-host-oslog-rejected",
        ),
        # 19. Ambiguous / untrusted clock source (e.g. Actions console arrival time) -> REJECTED.
        pytest.param(
            {"launch_seconds": "35.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"},
            {"clock": "actions_console_arrival"},
            False,
            id="untrusted-clock-rejected",
        ),
        # 20. Substituted test_start source (OSLog first line instead of XCTest started) -> REJECTED.
        pytest.param(
            {"launch_seconds": "35.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"},
            {"test_start_source": "oslog:first_line"},
            False,
            id="spoofed-oslog-test-start-source-rejected",
        ),
        # 21. Naive timestamp without timezone offset -> REJECTED.
        pytest.param(
            {"launch_seconds": "35.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"},
            {"test_start": "2026-12-03T10:00:00.000000"},
            False,
            id="naive-timestamp-without-tz-rejected",
        ),
        # 22. xcresult first_failure_message does not match log's first error -> REJECTED.
        pytest.param(
            {"launch_seconds": "35.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"},
            {"first_failure_message": "Asynchronous wait failed: Exceeded timeout of 999 seconds."},
            False,
            id="first-failure-message-mismatch-rejected",
        ),
    ],
)
def test_rc_four_inequality_boundaries_and_negatives(
    log_kwargs: dict[str, object],
    timing_kwargs: dict[str, object],
    accepted: bool,
) -> None:
    lines = _structured_launch_log(**log_kwargs)  # type: ignore[arg-type]
    timings = _timing_for_test_target(**timing_kwargs)  # type: ignore[arg-type]
    failed, reason = rc_stalled_failures(lines, case_timings=timings)
    if accepted:
        assert reason is None
        assert [c.name for c in failed] == ["DirectPathAppTests.testTarget"]
        assert failed[0].launch_evidence
    else:
        assert failed == []
        assert reason is not None


def _cas_str(value: str) -> bytes:
    raw = value.encode("utf-8")
    return f"[S6:StringK2:_vV{len(raw)}:".encode("ascii") + raw + b"]"


def _cas_date(value: str) -> bytes:
    raw = value.encode("utf-8")
    return f"[S4:DateK2:_vV{len(raw)}:".encode("ascii") + raw + b"]"


def _cas_double(value: float) -> bytes:
    raw = str(value).encode("ascii")
    return f"[S6:DoubleK2:_vV{len(raw)}:".encode("ascii") + raw + b"]"


def _cas_kv(key: str, val_bytes: bytes) -> bytes:
    kb = key.encode("ascii")
    return f"K{len(kb)}:".encode("ascii") + kb + val_bytes


def _write_minimal_xcresult(bundle_dir: Path, *, compress_zstd: bool = False) -> None:
    """Create a realistic minimal fileBacked2 .xcresult bundle matching Xcode 27.2 CAS layout."""
    data_dir = bundle_dir / "Data"
    data_dir.mkdir(parents=True, exist_ok=True)
    root_id = "0~ROOTHASH"
    log_id = "0~LOGHASH"
    tests_id = "0~TESTSHASH"
    summary_id = "0~SUMMARYHASH"

    def write_blob(ref_id: str, payload: bytes) -> None:
        if compress_zstd:
            zstd_bin = _shutil.which("zstd")
            if zstd_bin:
                payload = _subprocess.check_output([zstd_bin, "-c"], input=payload)
        (data_dir / f"data.{ref_id}").write_bytes(payload)

    info = {
        "rootId": {"hash": root_id},
        "storage": {"backend": "fileBacked2", "compression": "standard"},
        "version": {"major": 3, "minor": 60},
    }
    (bundle_dir / "Info.plist").write_bytes(plistlib.dumps(info))

    root_blob = (
        b"[T[K2:_nV23:ActionsInvocationRecord]"
        + _cas_kv(
            "actions",
            b"[S5:Array[S12:ActionRecord"
            + _cas_kv(
                "actionResult",
                b"[S12:ActionResult"
                + _cas_kv("logRef", b"[S9:Reference" + _cas_kv("id", _cas_str(log_id)) + b"]")
                + _cas_kv("testsRef", b"[S9:Reference" + _cas_kv("id", _cas_str(tests_id)) + b"]")
                + b"]",
            )
            + b"]]",
        )
        + b"]"
    )
    write_blob(root_id, root_blob)

    case_section = (
        b"[S26:ActivityLogUnitTestSection"
        + _cas_kv("duration", _cas_double(38.154982))
        + _cas_kv("startTime", _cas_date("2026-12-03T04:34:39.448+0000"))
        + _cas_kv("subsections", b"[S5:Array]")
        + _cas_kv("suiteName", _cas_str("DirectPathAppTests"))
        + _cas_kv("testName", _cas_str("testAnAutomaticLoadThatMeetsAHeldGateIsMadeOnceWhenTheGateOpens()"))
        + _cas_kv("title", _cas_str("Run test case testAnAutomaticLoadThatMeetsAHeldGateIsMadeOnceWhenTheGateOpens()"))
        + b"]"
    )
    log_blob = (
        b"[S18:ActivityLogSection"
        + _cas_kv("title", _cas_str("Test Avibe"))
        + _cas_kv(
            "subsections",
            b"[S5:Array[S26:ActivityLogUnitTestSection"
            + _cas_kv("title", _cas_str("Test target AvibeTests"))
            + _cas_kv(
                "subsections",
                b"[S5:Array[S26:ActivityLogUnitTestSection"
                + _cas_kv("title", _cas_str("Avibe (32324)"))
                + _cas_kv(
                    "subsections",
                    b"[S5:Array[S26:ActivityLogUnitTestSection"
                    + _cas_kv("suiteName", _cas_str("Selected tests"))
                    + _cas_kv(
                        "subsections",
                        b"[S5:Array[S26:ActivityLogUnitTestSection"
                        + _cas_kv("suiteName", _cas_str("AvibeTests.xctest"))
                        + _cas_kv("subsections", b"[S5:Array" + case_section + b"]")
                        + b"]]",
                    )
                    + b"]]",
                )
                + b"]]",
            )
            + b"]]",
        )
        + b"]"
    )
    write_blob(log_id, log_blob)

    tests_blob = (
        b"[S26:ActionTestPlanRunSummaries"
        + _cas_kv(
            "summaries",
            b"[S5:Array[S24:ActionTestPlanRunSummary"
            + _cas_kv(
                "testableSummaries",
                b"[S5:Array[S21:ActionTestableSummary"
                + _cas_kv("targetName", _cas_str("AvibeTests"))
                + _cas_kv(
                    "tests",
                    b"[S5:Array[S22:ActionTestSummaryGroup"
                    + _cas_kv(
                        "subtests",
                        b"[S5:Array[S18:ActionTestMetadata"
                        + _cas_kv(
                            "identifier",
                            _cas_str("DirectPathAppTests/testAnAutomaticLoadThatMeetsAHeldGateIsMadeOnceWhenTheGateOpens()"),
                        )
                        + _cas_kv("summaryRef", b"[S9:Reference" + _cas_kv("id", _cas_str(summary_id)) + b"]")
                        + _cas_kv("testStatus", _cas_str("Failure"))
                        + b"]]",
                    )
                    + b"]]",
                )
                + b"]]",
            )
            + b"]]",
        )
        + b"]"
    )
    write_blob(tests_id, tests_blob)

    summary_blob = (
        b"[S17:ActionTestSummary"
        + _cas_kv("duration", _cas_double(38.154982))
        + _cas_kv(
            "failureSummaries",
            b"[S5:Array[S24:ActionTestFailureSummary"
            + _cas_kv("message", _cas_str("failed - The condition did not become true within 30.0 seconds."))
            + _cas_kv("timestamp", _cas_date("2026-12-03T04:35:09.764+0000"))
            + b"][S24:ActionTestFailureSummary"
            + _cas_kv("message", _cas_str('failed: caught error: "InvalidTransition"'))
            + _cas_kv("timestamp", _cas_date("2026-12-03T04:35:17.549+0000"))
            + b"]]",
        )
        + _cas_kv("testStatus", _cas_str("Failure"))
        + b"]"
    )
    write_blob(summary_id, summary_blob)


@pytest.mark.parametrize("as_zip", [False, True], ids=["dir", "zip"])
@pytest.mark.parametrize("compress_zstd", [False, True], ids=["raw", "zstd"])
def test_extract_xcresult_case_timings_parses_filebacked2_bundle(
    tmp_path: Path, as_zip: bool, compress_zstd: bool
) -> None:
    bundle = tmp_path / "AvibeTests.xcresult"
    _write_minimal_xcresult(bundle, compress_zstd=compress_zstd)
    target_path = bundle
    if as_zip:
        archive = tmp_path / "AvibeTests.xcresult.zip"
        with _zipfile.ZipFile(archive, "w") as zf:
            for item in sorted(bundle.rglob("*")):
                if item.is_file():
                    zf.write(item, f"AvibeTests.xcresult/{item.relative_to(bundle).as_posix()}")
        target_path = archive

    payload = extract_xcresult_case_timings(target_path, "AvibeTests")
    timings = parse_timing_payload(payload, expected_target="AvibeTests")
    method = "AvibeTests/DirectPathAppTests/testAnAutomaticLoadThatMeetsAHeldGateIsMadeOnceWhenTheGateOpens"
    assert set(timings) == {method}
    t = timings[method]
    assert t.test_start_raw == "2026-12-03T04:34:39.448+0000"
    assert t.first_failure_time_raw == "2026-12-03T04:35:09.764+0000"
    assert t.first_failure_message == "failed - The condition did not become true within 30.0 seconds."
    assert t.host_process == "Avibe[32324]"


def test_rc_rejects_direct_path_auth_document_assertion_even_with_webcontent_stall() -> None:
    """In RC mode, EVERY real assertion blocks (no auth-document assertion rescue)."""
    lines = [
        *failure(
            AUTH_DOC_STALL_METHOD,
            SLOW_LAUNCH,
            AUTH_DOC_FAILED_SLOW,
            message=AUTH_DOC_ONBOARDING_ERROR,
        ),
        *SELECTED_END,
    ]
    failed, reason = rc_stalled_failures(lines)
    assert failed == []
    assert reason == f"the first failure is not a wait that ran out in DirectPathAppTests.{AUTH_DOC_STALL_METHOD}"


def test_rc_two_failures_one_unexplained_triggers_zero_retries(tmp_path: Path) -> None:
    """Two failures (one stalled, one unexplained) produce zero retries."""
    lines = [
        *failure("testStalled", SLOW_LAUNCH),
        *failure("testUnexplained"),
        *SELECTED_END,
    ]
    failed, reason = rc_stalled_failures(lines)
    assert failed == []
    assert reason is not None and "2 tests failed" in reason

    result, calls = run_step(tmp_path, [*failure("testStalled", SLOW_LAUNCH), *failure("testUnexplained"), *ENDED])
    assert result.returncode != 0
    assert len(calls) == 1  # Zero retry calls!
