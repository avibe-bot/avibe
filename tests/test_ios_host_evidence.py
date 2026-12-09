"""The closed-alphabet host evidence printed after a failed iOS real-instance run.

`ios/scripts/host_evidence.py` is the one place the public-log filter lives; the gate and the Health
recording workflows only call it, from a step that runs when their test step failed.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import yaml


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ios/scripts/host_evidence.py"
GATE_WORKFLOW = ROOT / ".github/workflows/ios-real-instance-gate.yml"
RECORDING_WORKFLOW = ROOT / ".github/workflows/ios-health-recording.yml"

SPEC = importlib.util.spec_from_file_location("host_evidence", SCRIPT)
assert SPEC and SPEC.loader
host_evidence = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(host_evidence)

LATE = (
    "2026-12-05 08:00:01.123 Df Avibe[4321:1f2e] [bot.avibe.ios:DirectPath] "
    "Direct path: the first bind was confirmed after the first load, {ms} ms after it started"
)
BYPASS = (
    "2026-12-05 08:00:02.000 Df Avibe[4321:1f2e] [bot.avibe.ios:DirectPath] "
    "Direct path: a host the listener could not carry loads by WebKit's own path"
)
POISON = [
    "2026-12-05 08:00:03.000 Df Avibe[4321:1f2e] [bot.avibe.ios:DirectPath] cookie avibe_session=abc123 set for the host",
    "2026-12-05 08:00:03.100 Df Avibe[4321:1f2e] [bot.avibe.ios:Web] GET https://health-demo-app.avibe.bot/oauth/authorize?token=s3cr3t&code=zzz",
    "2026-12-05 08:00:03.200 Df Avibe[4321:1f2e] [bot.avibe.ios:Auth] signed in as owner@example.com",
    "2026-12-05 08:00:03.300 Df Avibe[4321:1f2e] [bot.avibe.ios:Auth] opened /Users/runner/Library/Developer/CoreSimulator/Devices/x",
    "2026-12-05 08:00:03.400 Df Avibe[4321:1f2e] [bot.avibe.ios:Net] fault address 0x00007ff8a1b2c3d4 deadbeefcafebabe1234",
    "2026-12-05 08:00:03.500 Df Avibe[4321:1f2e] [bot.avibe.ios:Net] Authorization: Bearer eyJhbGciOi.abc.def",
    "2026-12-05 08:00:03.600 Df Avibe[4321:1f2e] [bot.avibe.ios:DirectPath] Direct path: listener failure: secret reason health-demo-app.avibe.bot; step late, code 5",
    # A template's text with anything appended or prepended is not the template.
    LATE.format(ms=7) + " avibe_session=abc",
    LATE.format(ms=8).replace("Direct path:", "Direct path: owner@example.com Direct path:"),
    # The right text from another subsystem, and the right text with no prefix at all.
    LATE.format(ms=9).replace("bot.avibe.ios", "com.apple.WebKit"),
    "Direct path: the first bind was confirmed after the first load, 10 ms after it started",
    "not a log line avibe_session=abc",
]
POISON_TOKENS = (
    "avibe_session", "abc123", "s3cr3t", "token", "oauth", "owner@", "example.com", "/Users", "runner",
    "0x00007ff8", "deadbeef", "Authorization", "Bearer", "eyJ", "health-demo-app", "avibe.bot", "secret",
)


def test_only_allowlisted_templates_reach_the_output_and_only_as_names_and_integers():
    log = "\n".join([POISON[0], LATE.format(ms=123), POISON[1], BYPASS, *POISON[2:], LATE.format(ms=45)])
    lines = host_evidence.template_lines(log)
    assert lines == ["direct late_route ms=123", "direct host_bypassed", "direct late_route ms=45"]
    joined = "\n".join(lines)
    for token in POISON_TOKENS:
        assert token not in joined, token
    for line in lines:
        assert re.fullmatch(r"direct (late_route ms=\d{1,9}|host_bypassed)", line), line


def test_an_unknown_line_prints_nothing_and_poison_alone_prints_nothing():
    assert host_evidence.template_lines("") == []
    assert host_evidence.template_lines("\n".join(POISON)) == []
    # A message that only resembles a template, an overlong integer, a missing integer.
    near = [
        LATE.format(ms=1234567890),
        LATE.format(ms="x"),
        LATE.format(ms=""),
        LATE.format(ms=5).replace("first load", "second load"),
    ]
    assert host_evidence.template_lines("\n".join(near)) == []


AWAITING_SOURCE = ROOT / "ios/Avibe/AwaitingUserDiagnostics.swift"
AWAITING = (
    "2026-12-05 08:00:04.000 Df Avibe[4321:1f2e] [bot.avibe.ios:RuntimeOpen] "
    "Runtime open: awaiting the user: store_current={store} b_has_avibe_session={session} "
    "b_has_sb_auth={sb} route_writes_during_open={writes} late_route={late}"
)


def _awaiting(store="true", session="false", sb="true", writes="2", late="false") -> str:
    return AWAITING.format(store=store, session=session, sb=sb, writes=writes, late=late)


def test_the_apps_awaiting_line_is_the_one_the_template_reads():
    """The App's line, its five interpolations filled with every closed value, is matched whole."""
    source = AWAITING_SOURCE.read_text(encoding="utf-8")
    # The message's string literals from its fixed opening words to the end of the concatenation,
    # whatever the names around them.
    text = re.search(r'"Runtime open: awaiting the user: (?:[^"\\]|\\.)*"(?:\s*\+\s*"(?:[^"\\]|\\.)*")*', source)
    assert text, "the awaiting line's text is not in the App's source"
    literal = "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', text.group(0)))
    holes = re.findall(r"\\\([^)]*\)", literal)
    assert len(holes) == 5, literal
    pattern = host_evidence.TEMPLATES["runtime awaiting_user"]
    for values in (("true", "true", "true", "0", "true"), ("false", "false", "false", "123456", "false")):
        message = literal
        for hole, value in zip(holes, values):
            message = message.replace(hole, value, 1)
        assert pattern.fullmatch(message), message
    assert 'subsystem: "bot.avibe.ios"' in source


def test_the_awaiting_line_prints_only_its_closed_fields():
    assert host_evidence.template_lines(_awaiting()) == [
        "runtime awaiting_user store_current=true b_has_avibe_session=false b_has_sb_auth=true "
        "route_writes_during_open=2 late_route=false"
    ]
    poisoned = [
        # Another subsystem, no prefix, trailing or leading text, a cookie value, a URL, an email.
        _awaiting().replace("bot.avibe.ios", "com.apple.WebKit"),
        _awaiting().split("] ", 2)[2],
        _awaiting() + " avibe_session=abc123",
        _awaiting().replace("Runtime open:", "owner@example.com Runtime open:"),
        _awaiting(session="abc123"),
        _awaiting(session="avibe_session=abc123"),
        _awaiting(sb="https://health-demo-app.avibe.bot/?token=s3cr3t"),
        _awaiting(store="owner@example.com"),
        # Outside the closed values: other spellings of a boolean, an overlong or non-ASCII count.
        _awaiting(store="TRUE"),
        _awaiting(late="1"),
        _awaiting(writes="1234567"),
        _awaiting(writes="-1"),
        _awaiting(writes="\uff12"),
        _awaiting(session="tru\u0435"),
        _awaiting().replace("awaiting the user", "awaiting the\u00a0user"),
    ]
    for line in poisoned:
        assert host_evidence.template_lines(line) == [], line


def test_output_is_bounded():
    lines = host_evidence.template_lines("\n".join(LATE.format(ms=n) for n in range(100)))
    assert len(lines) == host_evidence.MAX_LOG_LINES


def test_runtime_version_uses_a_closed_charset_and_length():
    runtimes = json.dumps(
        {
            "runtimes": [
                {"identifier": "other", "name": "tvOS 99", "version": "99", "buildversion": "X"},
                {
                    "identifier": host_evidence.RUNTIME_IDENTIFIER,
                    "name": "iOS 27.2 /Users/runner;owner@example.com",
                    "version": "27.2",
                    "buildversion": "24C101\n" + "A" * 200,
                },
            ]
        }
    )
    version = host_evidence.runtime_version(runtimes)
    assert version is not None
    assert re.fullmatch(r"[A-Za-z0-9_. ()-]{1,60}", version), version
    assert "@" not in version and "/" not in version and ";" not in version
    plain = host_evidence.runtime_version(
        json.dumps(
            {"runtimes": [{"identifier": host_evidence.RUNTIME_IDENTIFIER, "name": "iOS 27.2", "version": "27.2", "buildversion": "24C101"}]}
        )
    )
    assert plain == "iOS 27.2 (27.2 24C101)"
    assert host_evidence.runtime_version(json.dumps({"runtimes": []})) is None


def test_crash_report_names_are_names_and_mtimes_only(tmp_path):
    reports = tmp_path / "DiagnosticReports"
    reports.mkdir()
    now = 1_800_000_000
    modern = reports / "com.apple.WebKit.Networking-2026-12-05-120000.ips"
    modern_n = reports / "WebKit.Networking-2026-12-05-120001-2.ips"
    # Names that carry a host name or other text: an older `.crash` name, hostile names, other extensions,
    # Unicode digits, a longer suffix. None may be printed, whatever their words.
    hostile = [
        "com.apple.WebKit.Networking_2026-12-05-120000_runner-mac-mini-771.crash",
        "com.apple.WebKit.Networking-2026-12-05-120000_runner owner@example.com;rm.ips",
        "com.apple.WebKit.Networking-2026-12-05-120000.crash",
        "com.apple.WebKit.Networking-2026-12-05-120000.ips.bak",
        "com.apple.WebKit.Networking-\u0662\u0660\u0662\u0666-12-05-120000.ips",
        "com.apple.WebKit.Networking-2026-12-05-120000-1234567.ips",
        "com.apple.WebKit.Networking-old.ips",
        "com.apple.WebKit.Networking-" + "x" * 200 + ".ips",
        "x.com.apple.WebKit.Networking-2026-12-05-120000.ips",
    ]
    for path in (modern, modern_n):
        path.write_text("Process: com.apple.WebKit.Networking\nPath: /Users/runner/secret\n", encoding="utf-8")
        os.utime(path, (now - 30, now - 30))
    for name in hostile:
        path = reports / name
        path.write_text("x", encoding="utf-8")
        os.utime(path, (now - 30, now - 30))
    stale = reports / "com.apple.WebKit.Networking-2026-12-04-010101.ips"
    stale.write_text("old", encoding="utf-8")
    os.utime(stale, (now - 10_000, now - 10_000))
    unrelated = reports / "Avibe-2026.ips"
    unrelated.write_text("not networking", encoding="utf-8")
    os.utime(unrelated, (now - 30, now - 30))

    found, other = host_evidence.crash_names(reports, now, 600)
    assert sorted(name for name, _ in found) == sorted([modern.name, modern_n.name])
    assert all(modified == now - 30 for _, modified in found)
    assert other == len(hostile)
    joined = "\n".join(name for name, _ in found)
    # Words from the hostile names, and from a host name, are not in what would be printed.
    for token in ("runner", "owner", "example", "mac-mini", "771", "rm", "old", "Avibe", "secret", "bak", "x"):
        assert token not in joined.replace("WebKit.Networking", "").replace("com.apple.", ""), token
    assert host_evidence.crash_names(tmp_path / "missing", now, 600) == ([], 0)


def test_the_script_prints_only_matching_names_and_a_count_of_the_others(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    now = time.time()
    matching = reports / "com.apple.WebKit.Networking-2026-12-05-120000.ips"
    legacy = reports / "com.apple.WebKit.Networking_2026-12-05-120000_runner-mac-mini-771.crash"
    for path in (matching, legacy):
        path.write_text("x", encoding="utf-8")
        os.utime(path, (now - 5, now - 5))
    done = _run_script(tmp_path, SIMULATOR_ID="", CRASH_REPORT_DIR=str(reports), EVIDENCE_WINDOW_SECONDS="600")
    assert done.returncode == 0 and done.stderr == ""
    lines = done.stdout.splitlines()
    assert f"[host-evidence] networking crash report name={matching.name} mtime={int(now - 5)}" in lines
    assert "[host-evidence] networking crash reports other names=1" in lines
    # A printed mtime is an epoch number: its digits change with the clock and can spell "771" by chance.
    # The hostile words must be absent from everything that is not that number.
    outside_mtime = re.sub(r"\bmtime=\d+", "mtime=", done.stdout)
    assert outside_mtime != done.stdout
    for word in ("runner", "mac-mini", "771", ".crash"):
        assert word not in outside_mtime
    # Only unmatched names: the count, and no "none" claim.
    matching.unlink()
    only_other = _run_script(tmp_path, SIMULATOR_ID="", CRASH_REPORT_DIR=str(reports), EVIDENCE_WINDOW_SECONDS="600")
    assert "[host-evidence] networking crash reports other names=1" in only_other.stdout.splitlines()
    assert "[host-evidence] networking crash reports: none" not in only_other.stdout.splitlines()


def test_log_lines_with_control_characters_and_lookalikes_print_nothing_extra():
    base = LATE.format(ms=5)
    cases = {
        "carriage return": base + "\r",
        "trailing spaces": base + "   ",
    }
    for lines in (host_evidence.template_lines(text) for text in cases.values()):
        # Trailing CR or spaces are whitespace around the same whole message: the template is printed.
        assert lines == ["direct late_route ms=5"]
    must_not_match = {
        "ansi escape": base.replace("first load", "first \x1b[31mload"),
        "ansi after": base + "\x1b[0m",
        "unicode digits": LATE.format(ms="\u0661\u0662\u0663"),
        "fullwidth digits": LATE.format(ms="\uff11\uff12"),
        "non-breaking space": base.replace("ms after", "ms\u00a0after"),
        "cyrillic lookalike": base.replace("Direct path", "D\u0456rect path"),
        "zero width": base.replace("bind", "bi\u200bnd"),
        "nul": base + "\x00",
        "newline injection": base + "\nDirect path: injected avibe_session=abc",
    }
    for name, text in must_not_match.items():
        lines = host_evidence.template_lines(text)
        assert lines == [] or lines == ["direct late_route ms=5"], (name, lines)
        assert all(re.fullmatch(r"direct (late_route ms=[0-9]{1,9}|host_bypassed)", line) for line in lines), name
        assert "avibe_session" not in "".join(lines), name
    # The digits of an integer are ASCII only: other scripts' digits are not a template.
    assert host_evidence.template_lines(LATE.format(ms="\u0661\u0662\u0663")) == []
    assert host_evidence.template_lines(LATE.format(ms="\uff11\uff12")) == []


def _run_script(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    empty = tmp_path / "empty-bin"
    empty.mkdir(exist_ok=True)
    # No `xcrun` on PATH, so the simulator log and runtime listing cannot be read.
    base = {"PATH": str(empty), "HOME": str(tmp_path)}
    return subprocess.run([sys.executable, str(SCRIPT)], env={**base, **env}, capture_output=True, text=True)


def test_unavailable_log_or_runtime_prints_fixed_lines_and_never_fails(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    done = _run_script(tmp_path, SIMULATOR_ID="not-a-udid", CRASH_REPORT_DIR=str(reports), EVIDENCE_WINDOW_SECONDS="600")
    assert done.returncode == 0
    assert done.stderr == ""
    assert done.stdout.splitlines() == [
        "[host-evidence] simulator runtime: unavailable",
        "[host-evidence] unified log: unavailable",
        "[host-evidence] networking crash reports: none",
    ]
    # A bad window value does not fail it either, and nothing but the fixed lines is printed.
    again = _run_script(tmp_path, SIMULATOR_ID="", CRASH_REPORT_DIR=str(reports), EVIDENCE_WINDOW_SECONDS="soon")
    assert again.returncode == 0 and again.stderr == ""
    assert all(line.startswith("[host-evidence] ") for line in again.stdout.splitlines())


def _steps(path: Path) -> list[dict]:
    jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
    assert len(jobs) == 1
    return next(iter(jobs.values()))["steps"]


def test_both_workflows_run_the_shared_script_only_after_a_failed_test_step():
    for path, test_step_ids in (
        (GATE_WORKFLOW, ("run-gate",)),
        (RECORDING_WORKFLOW, ("phase-a", "recorded-flow")),
    ):
        steps = _steps(path)
        ids = {step.get("id"): index for index, step in enumerate(steps) if step.get("id")}
        index = next(i for i, step in enumerate(steps) if "ios/scripts/host_evidence.py" in step.get("run", ""))
        step = steps[index]
        for test_id in test_step_ids:
            assert test_id in ids and ids[test_id] < index
            assert f"steps.{test_id}.outcome == 'failure'" in step["if"]
        assert "always()" in step["if"] and "!cancelled()" in step["if"]
        # No secret, no upload, no artifact; it runs the repository script by path and nothing else.
        serialized = yaml.safe_dump(step)
        assert "secrets." not in serialized and "AVIBE_CI_PAIRING" not in serialized
        assert "uses" not in step and "upload-artifact" not in serialized
        assert "EVIDENCE_WINDOW_SECONDS" in step["run"]
        # The script comes from the workflow's own revision, so an older source_sha still gets it,
        # and a missing copy prints one fixed line instead of failing the step.
        assert 'git show "$GITHUB_SHA:ios/scripts/host_evidence.py"' in step["run"]
        assert "[host-evidence] script unavailable" in step["run"]
        assert "set -x" not in step["run"]


def test_the_unified_log_query_covers_the_whole_job_window():
    # Whole minutes from the same window the crash-report names use, so a failure after 20 minutes
    # still reaches the startup lines; bounded to 1 minute .. 24 hours.
    assert host_evidence.log_last_argument(1320) == "22m"
    assert host_evidence.log_last_argument(1321) == "23m"
    assert host_evidence.log_last_argument(0) == "1m"
    assert host_evidence.log_last_argument(10**9) == "1440m"
    assert re.fullmatch(r"\d{1,4}m", host_evidence.log_last_argument(3600))
