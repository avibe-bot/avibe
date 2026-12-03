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
    # The trusted 4-shard ios-gate workflow runs zero per-shard retries; isolated
    # single-method retry runs only via gate-stall-adjudicate -> gate-stall-retry
    # after all 4 shards complete. Optional PR stays zero-retry, and lint.yml runs
    # no iOS simulator jobs at all.
    ios_gate = yaml.safe_load((ROOT / ".github/workflows/ios-gate.yml").read_text(encoding="utf-8"))
    assert set(ios_gate["jobs"]) == {
        "prepare",
        "gate-build",
        "gate-shard",
        "gate-stall-adjudicate",
        "gate-stall-retry",
        "ios-gate-verdict",
    }
    assert "xctest_stall_retry" not in yaml.safe_dump(ios_gate["jobs"]["gate-shard"])
    opt_pr = yaml.safe_load((ROOT / ".github/workflows/ios-optional-pr.yml").read_text(encoding="utf-8"))
    assert set(opt_pr["jobs"]) == {"prepare", "gate-build", "gate-shard", "ios-optional-pr-verdict"}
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
# RC Option A: real hosted log fixtures, post-failure <=60 s GPU/WebContent
# launch window, strict causal attribution, and RC all-or-nothing negatives.
# ---------------------------------------------------------------------------

from xctest_stall_retry import rc_stalled_failures  # noqa: E402


def _strip_actions_stamps(lines: list[str]) -> list[str]:
    import re as _re
    return [_re.sub(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ", "", line) for line in lines]


@pytest.mark.parametrize("raw_mode", [False, True], ids=["actions-stamped", "raw-unprefixed"])
def test_rc_classifier_matches_real_hosted_47046112625_gpu_0752_fixture(raw_mode: bool) -> None:
    """Real job 144077992905 (07:52): 130.7s GPU launch + 140s expectation wait timeout."""
    raw = (ROOT / "tests" / "fixtures" / "ios_xctest_rc_stall_47046112625_gpu_0752.txt").read_text(encoding="utf-8").splitlines()
    if raw_mode:
        raw = _strip_actions_stamps(raw)
    lines = [*raw, *SELECTED_END]
    failed, reason = rc_stalled_failures(lines)
    assert reason is None
    assert [c.full_id for c in failed] == [
        "AvibeTests/DirectPathAppTests/testAccountReopenedDuringRefreshPushCleanupBootstrapsSignedOut"
    ]
    assert "GPU process took 130.7 s to launch" in failed[0].stalls
    assert any(le.process == "GPU" and pytest.approx(le.seconds, abs=0.01) == 130.716 and le.timing == "before_error" for le in failed[0].launch_evidence)


@pytest.mark.parametrize("raw_mode", [False, True], ids=["actions-stamped", "raw-unprefixed"])
@pytest.mark.parametrize("drop_bootstrap_line", [False, True], ids=["full-real-log", "late-launch-only-without-bootstrap-line"])
def test_rc_classifier_matches_real_hosted_47046112625_webcontent_0759_fixture(
    raw_mode: bool, drop_bootstrap_line: bool
) -> None:
    """Real job 144077992905 (07:59): 152.2s WebContent launch printed ~32s AFTER failure."""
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
    failed, reason = rc_stalled_failures(lines)
    assert reason is None
    assert [c.full_id for c in failed] == [
        "AvibeTests/DirectPathAppTests/testADropUnderDirectOnlyReopensTheInstanceOnceAndKeepsTheChoice"
    ]
    assert "WebContent process took 152.2 s to launch" in failed[0].stalls
    late = [le for le in failed[0].launch_evidence if le.timing == "after_error"]
    assert len(late) == 1
    assert late[0].process == "WebContent"
    assert pytest.approx(late[0].seconds, abs=0.01) == 152.237
    assert late[0].delay_after_failure_s is not None and 30.0 <= late[0].delay_after_failure_s <= 35.0
    assert "took 152.237295 seconds to launch" in late[0].line


@pytest.mark.parametrize("raw_mode", [False, True], ids=["actions-stamped", "raw-unprefixed"])
def test_rc_classifier_matches_real_hosted_47030117969_held_gate_0435_fixture(raw_mode: bool) -> None:
    """Real job 143995464759 (held-gate 04:35): 38.1s WebContent launch printed ~0.2s AFTER failure."""
    raw = (ROOT / "tests" / "fixtures" / "ios_xctest_rc_stall_47030117969_held_gate_0435.txt").read_text(encoding="utf-8").splitlines()
    if raw_mode:
        raw = _strip_actions_stamps(raw)
    lines = [
        *raw,
        "Test Case '-[AvibeTests.DirectPathAppTests testAnEarlierVersionsFaultNoteIsRemovedUnreadAndOnlyWithATransport]' passed (5.321 seconds).",
        *SELECTED_END,
    ]
    failed, reason = rc_stalled_failures(lines)
    assert reason is None
    assert [c.full_id for c in failed] == [
        "AvibeTests/DirectPathAppTests/testAnAutomaticLoadThatMeetsAHeldGateIsMadeOnceWhenTheGateOpens"
    ]
    assert failed[0].stalls == ["WebContent process took 38.1 s to launch"]
    assert len(failed[0].launch_evidence) == 1
    assert failed[0].launch_evidence[0].process == "WebContent"
    assert failed[0].launch_evidence[0].timing == "after_error"
    assert pytest.approx(failed[0].launch_evidence[0].seconds, abs=0.01) == 38.135
    assert "took 38.135499 seconds to launch" in failed[0].launch_evidence[0].line


def _late_launch_log(
    *,
    process: str = "WebContent",
    launch_seconds: str = "20.000000",
    launch_stamp: str = "2026-12-03 10:01:00.000000+0000",
    launch_host: str = "Avibe[500:10]",
    message: str = WAIT,
    prev_oslog: str | None = "2026-12-03 09:59:59.000000+0000 Avibe[500:10] [Process] prev",
    first_oslog: str | None = "2026-12-03 10:00:00.000000+0000 Avibe[500:10] [Process] start",
    pre_error_oslog: str | None = "2026-12-03 10:00:40.000000+0000 Avibe[500:10] [Process] wait",
    duration: str = "40.500",
) -> list[str]:
    lines: list[str] = []
    if prev_oslog is not None:
        lines.extend([
            STARTED.format(cls="DirectPathAppTests", method="testPrev"),
            prev_oslog,
            PASSED.format(cls="DirectPathAppTests", method="testPrev"),
        ])
    lines.append(STARTED.format(cls="DirectPathAppTests", method="testTarget"))
    if first_oslog is not None:
        lines.append(first_oslog)
    if pre_error_oslog is not None:
        lines.append(pre_error_oslog)
    lines.append(ERROR.format(cls="DirectPathAppTests", method="testTarget", message=message))
    lines.append(f"Test Case '-[AvibeTests.DirectPathAppTests testTarget]' failed ({duration} seconds).")
    lines.append(STARTED.format(cls="DirectPathAppTests", method="testAfter"))
    lines.append(
        f"{launch_stamp} {launch_host} [Process] {process} process (0x1160fc0c0) "
        f"took {launch_seconds} seconds to launch"
    )
    lines.append(PASSED.format(cls="DirectPathAppTests", method="testAfter"))
    lines.extend(SELECTED_END)
    return lines


@pytest.mark.parametrize(
    ("kwargs", "accepted"),
    [
        # Exact 20.0s duration and 20.0s after failure (derived start 10:00:40 == last_pre_error_oslog_at).
        pytest.param({"launch_seconds": "20.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"}, True, id="exact-20s-threshold-accepted"),
        # 19.999s below 20s launch threshold.
        pytest.param({"launch_seconds": "19.999000", "launch_stamp": "2026-12-03 10:00:59.999000+0000"}, False, id="below-20s-threshold-rejected"),
        # Exact 60.0s post-failure delay (10:01:40 - 10:00:40 == 60.0s, launch 80s -> start 10:00:20).
        pytest.param({"process": "GPU", "launch_seconds": "80.000000", "launch_stamp": "2026-12-03 10:01:40.000000+0000"}, True, id="exact-60s-delay-gpu-accepted"),
        # 60.001s post-failure delay -> rejected.
        pytest.param({"process": "GPU", "launch_seconds": "80.001000", "launch_stamp": "2026-12-03 10:01:40.001000+0000"}, False, id="over-60s-delay-rejected"),
        # Networking process after failure -> rejected (only GPU/WebContent allowed).
        pytest.param({"process": "Networking", "launch_seconds": "30.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"}, False, id="networking-post-failure-rejected"),
        # Real assertion + slow launch -> rejected in RC mode.
        pytest.param({"message": ASSERTION, "launch_seconds": "45.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"}, False, id="real-assertion-with-slow-launch-rejected"),
        # Launch started AFTER test failed/ended (start = 10:01:10 - 25 = 10:00:45 > 10:00:40) -> rejected.
        pytest.param({"launch_seconds": "25.000000", "launch_stamp": "2026-12-03 10:01:10.000000+0000"}, False, id="launch-started-after-end-rejected"),
        # Launch started during PREVIOUS test (start = 10:00:55 - 60 = 09:59:55 <= prev 09:59:59) -> rejected.
        pytest.param({"launch_seconds": "60.000000", "launch_stamp": "2026-12-03 10:00:55.000000+0000"}, False, id="launch-belonged-to-previous-test-rejected"),
        # Different host PID -> rejected.
        pytest.param({"launch_host": "Avibe[999:10]", "launch_seconds": "35.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"}, False, id="different-host-pid-rejected"),
        # Different host process name -> rejected.
        pytest.param({"launch_host": "OtherApp[500:10]", "launch_seconds": "35.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"}, False, id="different-host-name-rejected"),
        # Missing pre-error OSLog timestamps (no causal host binding) -> rejected.
        pytest.param({"first_oslog": None, "pre_error_oslog": None, "launch_seconds": "35.000000", "launch_stamp": "2026-12-03 10:01:00.000000+0000"}, False, id="missing-host-oslog-rejected"),
    ],
)
def test_rc_post_failure_launch_boundaries_and_negatives(kwargs: dict[str, object], accepted: bool) -> None:
    lines = _late_launch_log(**kwargs)  # type: ignore[arg-type]
    failed, reason = rc_stalled_failures(lines)
    if accepted:
        assert reason is None
        assert [c.name for c in failed] == ["DirectPathAppTests.testTarget"]
    else:
        assert failed == []
        assert reason is not None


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
