"""The first-open rounds measurement (`ios-first-open-rounds.yml`).

Contracts guarded here, all with public values only:

* the DEBUG-only bind-delay hook (`AvibeDirectBindDelayMs`) occurs in the App's sources only inside
  `#if DEBUG` regions, and the round test's delay sits between the 2 s first-load wait and the 5 s
  foreground watchdog;
* `ios/scripts/first_open_rounds.py` is the one place the rounds' public output is made: its round,
  shape and summary lines keep a closed form whatever the log, record or crash-report names hold;
* the rounds step writes records the script reads (driven here with stub `xcrun`/`xcodebuild`);
* the workflow is dispatch-only from master, its secrets reach the rounds step only, nothing is
  uploaded, and the Release build is checked for the hook.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ios/scripts/first_open_rounds.py"
WORKFLOW = ROOT / ".github/workflows/ios-first-open-rounds.yml"
APP_SOURCES = ROOT / "ios/Avibe"
ROUND_TEST = ROOT / "ios/AvibeRealGateUITests/FirstOpenRoundUITests.swift"
DIRECT_PATH = ROOT / "ios/Avibe/DirectPathController.swift"
PBXPROJ = ROOT / "ios/Avibe.xcodeproj/project.pbxproj"
HOOK = "AvibeDirectBindDelayMs"

SPEC = importlib.util.spec_from_file_location("first_open_rounds", SCRIPT)
assert SPEC and SPEC.loader
rounds = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rounds)

ROUND_LINE = re.compile(
    r"\[rounds\] round=[0-9]{1,2} arm=(delay|plain) landed=(workbench|signin|other|none) "
    r"late_route=(true|false|unknown) ms=([0-9]{1,9}|none) "
    r"(networking_crash_new=[0-9]{1,3} legacy_new=[0-9]{1,3} crash_offsets=(none|-?[0-9]{1,6}(;-?[0-9]{1,6}){0,9})"
    r"|networking_crash_new=unknown legacy_new=unknown crash_offsets=unknown) "
    r"fresh=(true|false|none) test=(passed|failed) stage=(none|config|sign-in|open-instance|other) "
    r"start=[0-9]{9,11} end=[0-9]{9,11}"
)
SHAPE_LINE = re.compile(
    r"\[rounds\] shape (round=[0-9]{1,2} arm=(delay|plain) (keyword_lines=[0-9]{1,3} template_matches=[0-9]{1,3}"
    r"|unified log unavailable)"
    r"|round=[0-9]{1,2} line=[0-9] signature=[AN0-9 .:;()+-]{0,200}"
    r"|job (keyword_lines=[0-9]{1,3} template_matches=[0-9]{1,3}|unified log unavailable))"
)
SUMMARY_LINE = re.compile(
    r"\[rounds\] arm=(delay|plain) n=[0-9]{1,2} signin=[0-9]{1,2} workbench=[0-9]{1,2} other=[0-9]{1,2} "
    r"late_route=[0-9]{1,2} networking_crash=[0-9]{1,2} no_result=[0-9]{1,2}"
)
OTHER_LINES = re.compile(
    r"\[rounds\] (crash_outside_rounds=([0-9]{1,4}|unknown)|unmatched record lines=[0-9]{1,3}"
    r"|no rounds recorded|report unavailable)"
)

LATE = (
    "2026-12-05 08:00:{s:02d}.123 Df Avibe[4321:1f2e] [bot.avibe.ios:DirectPath] "
    "Direct path: the first bind was confirmed after the first load, {ms} ms after it started"
)
POISON_LOG = [
    "2026-12-05 08:00:03.000 Df Avibe[4321:1f2e] [bot.avibe.ios:DirectPath] cookie avibe_session=abc123 first bind was confirmed",
    "2026-12-05 08:00:03.100 Df Avibe[4321:1f2e] [bot.avibe.ios:Web] GET https://health-demo-app.avibe.bot/oauth/authorize?token=s3cr3t",
    "2026-12-05 08:00:03.200 Df Avibe[4321:1f2e] [bot.avibe.ios:Auth] first bind was confirmed for owner@example.com",
    "2026-12-05 08:00:03.300 Df Avibe[4321:1f2e] [bot.avibe.ios:Auth] first bind was confirmed /Users/runner/Library/x",
    "2026-12-05 08:00:03.400 Df Avibe[4321:1f2e] [bot.avibe.ios:Net] first bind was confirmed 0x00007ff8a1b2c3d4 Bearer eyJhbGciOi",
    "first bind was confirmed \x1b[31m\r\x00 \u0430vibe_session=\uff11\uff12 \u202e",
]
POISON_TOKENS = (
    "avibe_session", "abc123", "s3cr3t", "token", "oauth", "owner", "example", "/Users", "runner",
    "0x00007ff8", "Bearer", "eyJ", "health-demo-app", "avibe.bot", "https", "cookie", "@", "/", "\x1b", "\x00",
)


# --- The hook is DEBUG-only -------------------------------------------------------------------


def outside_debug_lines(text: str, needle: str) -> list[int]:
    """Line numbers where `needle` occurs outside every `#if DEBUG` branch.

    A frame is pushed for every `#if`; it counts as DEBUG only while it is the branch of an exact
    `#if DEBUG` (an `#elseif` or `#else` leaves it). A line is inside DEBUG when any open frame is.
    """
    frames: list[bool] = []
    bad: list[int] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line.startswith("#if"):
            frames.append(line == "#if DEBUG")
            continue
        if line.startswith("#elseif") or line == "#else":
            if not frames:
                raise AssertionError(f"line {number}: {line} without #if")
            frames[-1] = False
            continue
        if line == "#endif":
            if not frames:
                raise AssertionError(f"line {number}: #endif without #if")
            frames.pop()
            continue
        if needle in raw and not any(frames):
            bad.append(number)
    if frames:
        raise AssertionError("unterminated #if")
    return bad


def test_the_scanner_is_strict():
    assert outside_debug_lines("#if DEBUG\nX\n#endif\n", "X") == []
    assert outside_debug_lines("X\n", "X") == [1]
    assert outside_debug_lines("#if DEBUG\n#else\nX\n#endif\n", "X") == [3]
    assert outside_debug_lines("#if DEBUG\n#elseif os(iOS)\nX\n#endif\n", "X") == [3]
    assert outside_debug_lines("#if !DEBUG\nX\n#endif\n", "X") == [2]
    assert outside_debug_lines("#if DEBUG && false\nX\n#endif\n", "X") == [2]
    assert outside_debug_lines("#if os(iOS)\nX\n#endif\n", "X") == [2]
    assert outside_debug_lines("#if DEBUG\n#if os(iOS)\nX\n#endif\n#endif\n", "X") == []
    assert outside_debug_lines("#if os(iOS)\n#if DEBUG\n#endif\nX\n#endif\n", "X") == [4]
    with pytest.raises(AssertionError):
        outside_debug_lines("#if DEBUG\nX\n", "X")


def test_the_bind_delay_hook_is_only_inside_debug_regions():
    carriers = []
    for path in sorted(APP_SOURCES.rglob("*.swift")):
        text = path.read_text(encoding="utf-8")
        if HOOK in text:
            carriers.append(path)
        assert outside_debug_lines(text, HOOK) == [], path.relative_to(ROOT)
    # The hook is there (the measurement needs it), read once, in the direct path's first bind.
    assert carriers == [DIRECT_PATH]
    assert DIRECT_PATH.read_text(encoding="utf-8").count(f'UserDefaults.standard.integer(forKey: "{HOOK}")') == 1


def test_the_delay_arm_lands_between_the_first_load_wait_and_the_watchdog():
    source = DIRECT_PATH.read_text(encoding="utf-8")
    wait = float(re.search(r"static let standard = DirectPathTiming\(listenerWaitSeconds: ([0-9.]+),", source).group(1))
    watchdog = float(re.search(r"foregroundSeconds: TimeInterval = ([0-9.]+),", source).group(1))
    test = ROUND_TEST.read_text(encoding="utf-8")
    delay_ms = int(re.search(r"static let bindDelayMilliseconds = ([0-9]+)", test).group(1))
    # Past the wait by at least a second, and at least a second short of the watchdog, which
    # would fail the bind instead of letting its route come late.
    assert wait * 1000 + 1000 <= delay_ms <= watchdog * 1000 - 1000
    assert '["-AvibeDirectBindDelayMs", String(Self.bindDelayMilliseconds)]' in test
    assert test.count('"-AvibeDirectBindDelayMs"') == 1 and 'if arm == "delay" {' in test


def test_the_round_test_is_in_the_gate_ui_test_target_only():
    project = PBXPROJ.read_text(encoding="utf-8")
    sources = project.split("/* Begin PBXSourcesBuildPhase section */", 1)[1].split(
        "/* End PBXSourcesBuildPhase section */", 1
    )[0]
    gate_sources = sources.split("/* Real Gate UI Tests Sources */ = {", 1)[1].split("};", 1)[0]
    assert "FirstOpenRoundUITests.swift in Sources" in gate_sources
    assert sources.count("FirstOpenRoundUITests.swift in Sources") == 1


# --- The script -------------------------------------------------------------------------------


def test_round_order_alternates_and_is_bounded():
    assert rounds.round_order(1) == [(1, "delay"), (1, "plain")]
    assert rounds.round_order(3) == [(1, "delay"), (1, "plain"), (2, "delay"), (2, "plain"), (3, "delay"), (3, "plain")]
    assert len(rounds.round_order(12)) == 24
    for bad in (0, 13, -1, True, "3", 2.0):
        with pytest.raises(ValueError):
            rounds.round_order(bad)


@pytest.mark.parametrize("value", ["0", "13", "99", "1x", "", "-1", "\uff11", "1 2", "01;rm"])
def test_plan_refuses_out_of_range_rounds(value, capsys):
    assert rounds.main(["plan", "--rounds", value]) == 2
    output = capsys.readouterr().out
    assert output == "[rounds] rounds must be an integer 1..12\n"


def test_plan_prints_only_the_order(capsys):
    assert rounds.main(["plan", "--rounds", "2"]) == 0
    assert capsys.readouterr().out.splitlines() == ["1 delay", "1 plain", "2 delay", "2 plain"]


def test_signature_keeps_only_structure():
    line = LATE.format(s=1, ms=3512)
    assert rounds.signature(line) == (
        "N4-N2-N2 N2:N2:N2.N3 A2 A5N4:N1A1N1A1 A3.A5.A3:A10 "
        "A6 A4: A3 A5 A4 A3 A9 A5 A3 A5 A4 N4 A2 A5 A2 A7"
    )
    for poisoned in POISON_LOG:
        shape = rounds.signature(poisoned)
        assert re.fullmatch(r"[AN0-9 .:;()+-]*", shape), shape
        for token in POISON_TOKENS:
            assert token not in shape, (token, shape)
    # Letters and digits of other scripts are dropped, not counted as runs.
    assert rounds.signature("\u0430\u0431 \uff11\uff12 \u0661") == "  "
    assert len(rounds.signature("a." * 1000)) == rounds.SIGNATURE_LIMIT


def test_records_are_matched_whole():
    good = "1 1 delay signin true none 1800000000 1800000100 1"
    hostile = [
        "1 1 delay signin true none 1800000000 1800000100 1 owner@example.com",
        "2 1 plain https://x.avibe.bot true none 1800000000 1800000100 1",
        "3 13 plain other true none 1800000000 1800000100 1",
        "25 1 plain other true none 1800000000 1800000100 1",
        "4 1 plain other true none 1800000100 1800000000 1",
        "5 1 plain other true sign-in;rm 1800000000 1800000100 0",
        "6 1 plain \uff57orkbench true none 1800000000 1800000100 1",
        "avibe_session=abc",
    ]
    records, bad = rounds.parse_records("\n".join([good, *hostile, ""]))
    assert [(r.seq, r.k, r.arm, r.landed, r.ok) for r in records] == [(1, 1, "delay", "signin", True)]
    assert bad == len(hostile)


def _write(path: Path, text: str, mtime: int) -> None:
    path.write_text(text, encoding="utf-8")
    os.utime(path, (mtime, mtime))


def _fixture(tmp_path: Path) -> tuple[Path, Path, int]:
    crash_dir = tmp_path / "DiagnosticReports"
    names_dir = tmp_path / "names"
    crash_dir.mkdir()
    names_dir.mkdir()
    start = 1_800_000_000
    old = "com.apple.WebKit.Networking-2026-12-05-070000.ips"
    modern = "com.apple.WebKit.Networking-2026-12-05-080030.ips"
    legacy = "com.apple.WebKit.Networking_2026-12-05-080040_runner-owner@example.com.crash"
    stray = "WebKit.Networking-2026-12-05-090000.ips"
    _write(crash_dir / old, "x", start - 600)
    _write(crash_dir / modern, "Path: /Users/runner/secret avibe_session=abc", start + 30)
    _write(crash_dir / legacy, "x", start + 40)
    _write(crash_dir / stray, "x", start + 1000)
    (names_dir / "before-1.txt").write_text(f"{crash_dir / old}\n", encoding="utf-8")
    (names_dir / "after-1.txt").write_text(f"{crash_dir / old}\n{crash_dir / modern}\n{crash_dir / legacy}\n", encoding="utf-8")
    (names_dir / "before-2.txt").write_text((names_dir / "after-1.txt").read_text(encoding="utf-8"), encoding="utf-8")
    (names_dir / "after-2.txt").write_text((names_dir / "after-1.txt").read_text(encoding="utf-8"), encoding="utf-8")
    (names_dir / "records.txt").write_text(
        "\n".join([
            f"1 1 delay signin true none {start} {start + 150} 1",
            f"2 1 plain workbench true none {start + 160} {start + 300} 1",
            f"3 2 delay none none sign-in {start + 310} {start + 400} 0",
            "4 2 plain https://leak owner@example.com",
        ]) + "\n",
        encoding="utf-8",
    )
    return crash_dir, names_dir, start


def test_new_reports_count_modern_and_other_names_apart(tmp_path):
    crash_dir, names_dir, start = _fixture(tmp_path)
    first = rounds.new_reports(names_dir, 1, crash_dir, start)
    assert (first.modern, first.legacy, first.offsets) == (1, 1, [30, 40])
    second = rounds.new_reports(names_dir, 2, crash_dir, start + 160)
    assert (second.modern, second.legacy, second.offsets) == (0, 0, [])
    assert rounds.new_reports(names_dir, 3, crash_dir, start) is None


def _fake_log(start: int) -> callable:
    def run(command: list[str]) -> str:
        assert command[:4] == ["xcrun", "simctl", "spawn", "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"]
        assert command[-2:] == ["--predicate", 'subsystem == "bot.avibe.ios"']
        if "--last" in command:
            return "\n".join([LATE.format(s=1, ms=3512), *POISON_LOG, LATE.format(s=9, ms=3499)])
        window_start = command[command.index("--start") + 1]
        if window_start == rounds._local(start - 2):
            return "\n".join([*POISON_LOG, LATE.format(s=1, ms=3512)])
        if window_start == rounds._local(start + 160 - 2):
            return "\n".join(POISON_LOG[1:2])
        raise subprocess.CalledProcessError(1, command, "secret avibe_session=abc")
    return run


def test_the_report_prints_closed_lines_only(tmp_path, capsys):
    crash_dir, names_dir, start = _fixture(tmp_path)
    records, bad = rounds.parse_records((names_dir / "records.txt").read_text(encoding="utf-8"))
    rounds.report(records, bad, "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", crash_dir, names_dir, start - 100, start + 2000,
                  run=_fake_log(start))
    lines = capsys.readouterr().out.splitlines()
    for line in lines:
        assert any(p.fullmatch(line) for p in (ROUND_LINE, SHAPE_LINE, SUMMARY_LINE, OTHER_LINES)), line
        assert len(line) <= len(rounds.PREFIX) + rounds.LINE_LIMIT
        for token in POISON_TOKENS:
            assert token not in line, (token, line)
        assert "Networking" not in line and ".ips" not in line and ".crash" not in line
    assert lines[0] == (
        f"[rounds] round=1 arm=delay landed=signin late_route=true ms=3512 networking_crash_new=1 legacy_new=1 "
        f"crash_offsets=30;40 fresh=true test=passed stage=none start={start} end={start + 150}"
    )
    assert lines[1] == "[rounds] shape round=1 arm=delay keyword_lines=6 template_matches=1"
    # The first delay round's keyword lines, as structure only: five poisoned lines and the template.
    signatures = [line for line in lines if " signature=" in line]
    assert len(signatures) == rounds.MAX_SIGNATURES
    assert lines[len(signatures) + 2].startswith("[rounds] round=1 arm=plain landed=workbench late_route=false ms=none "
                                                 "networking_crash_new=0 legacy_new=0 crash_offsets=none")
    assert "[rounds] shape round=2 arm=delay unified log unavailable" in lines
    assert any(line.startswith("[rounds] round=2 arm=delay landed=none late_route=unknown ms=none "
                               "networking_crash_new=unknown") and "test=failed stage=sign-in" in line for line in lines)
    assert "[rounds] shape job keyword_lines=7 template_matches=2" in lines
    assert ("[rounds] arm=delay n=1 signin=1 workbench=0 other=0 late_route=1 networking_crash=1 no_result=1") in lines
    assert ("[rounds] arm=plain n=1 signin=0 workbench=1 other=0 late_route=0 networking_crash=0 no_result=0") in lines
    # The old report predates the job; the stray one is after every round's window.
    assert "[rounds] crash_outside_rounds=1" in lines
    assert "[rounds] unmatched record lines=1" in lines


def test_a_wedged_unified_log_is_asked_once(tmp_path, capsys):
    crash_dir, names_dir, start = _fixture(tmp_path)
    records, bad = rounds.parse_records((names_dir / "records.txt").read_text(encoding="utf-8"))
    calls = []

    def hang(command: list[str]) -> str:
        calls.append(command)
        raise subprocess.TimeoutExpired(command, 90, output="avibe_session=abc")

    rounds.report(records, bad, "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", crash_dir, names_dir, start - 100, start + 2000,
                  run=hang)
    lines = capsys.readouterr().out.splitlines()
    assert len(calls) == 1
    assert [line for line in lines if "unified log unavailable" in line] == [
        "[rounds] shape round=1 arm=delay unified log unavailable",
        "[rounds] shape round=1 arm=plain unified log unavailable",
        "[rounds] shape round=2 arm=delay unified log unavailable",
        "[rounds] shape job unified log unavailable",
    ]
    assert "avibe_session" not in "\n".join(lines)


def test_the_report_command_never_fails_and_prints_no_exception(tmp_path):
    empty = tmp_path / "bin"
    empty.mkdir()
    env = {"PATH": str(empty), "HOME": str(tmp_path), "SIMULATOR_ID": "not-a-udid",
           "CRASH_REPORT_DIR": str(tmp_path / "missing"), "JOB_START_EPOCH": "soon"}
    for records in (tmp_path / "missing.txt", tmp_path):
        done = subprocess.run([sys.executable, str(SCRIPT), "report", "--records", str(records), "--names", str(tmp_path)],
                              env=env, capture_output=True, text=True)
        assert done.returncode == 0 and done.stderr == ""
        for line in done.stdout.splitlines():
            assert any(p.fullmatch(line) for p in (ROUND_LINE, SHAPE_LINE, SUMMARY_LINE, OTHER_LINES)), line


# --- The rounds step writes what the script reads ------------------------------------------------


def _steps() -> list[dict]:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    assert list(jobs) == ["rounds"]
    return jobs["rounds"]["steps"]


def _step(name_part: str) -> dict:
    return next(s for s in _steps() if name_part in s.get("name", ""))


def _executable(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def test_the_rounds_step_records_what_the_report_reads(tmp_path):
    temp = tmp_path / "runner-temp"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    for d in (temp, home / "Library/Logs/DiagnosticReports", bin_dir):
        d.mkdir(parents=True)
    (temp / "first-open-rounds-plan.txt").write_text("1 delay\n1 plain\n2 delay\n2 plain\n", encoding="utf-8")
    _executable(bin_dir / "xcrun", "exit 0\n")
    # A stub test run: round 1 delay lands on sign-in, 1 plain on the workbench, 2 delay fails at
    # sign-in (no line); it also echoes a credential-like line that must never reach a record.
    _executable(bin_dir / "xcodebuild", r'''
cat > /dev/null
echo "Type 'owner@example.com' into TextField"
case "$TEST_RUNNER_ROUND_INDEX $TEST_RUNNER_ROUND_ARM" in
  "1 delay") echo "2026-12-05 08:00:00.000 [rounds] round=1 arm=delay landed=signin fresh=true";;
  "1 plain") echo "[rounds] round=1 arm=plain landed=workbench fresh=true";;
  "2 delay") echo "error: -[AvibeRealGateUITests.FirstOpenRoundUITests testOneRound] : failed - Stage 2 (sign-in): password sign-in rejected by avibe.bot (rate_limited)"; exit 65;;
  *) echo "[rounds] round=9 arm=plain landed=workbench fresh=true";;
esac
''')
    run = _step("Run the rounds")["run"].replace("/usr/bin/xcodebuild", "xcodebuild").replace("sleep 5", ":")
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home), "RUNNER_TEMP": str(temp),
        "SIMULATOR_ID": "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
        "TEST_RUNNER_GATE_EMAIL": "owner@example.com", "TEST_RUNNER_GATE_PASSWORD": "pw",
    }
    done = subprocess.run(["bash", "-c", run], env=env, capture_output=True, text=True, cwd=tmp_path)
    assert done.returncode == 1
    assert "owner@example.com" not in done.stdout + done.stderr
    assert done.stdout.splitlines() == [
        "::error::Two rounds in a row could not measure; the remaining rounds were not run.",
        "::error::2 round(s) could not measure (see the report step).",
    ]
    text = (temp / "first-open-rounds/records.txt").read_text(encoding="utf-8")
    assert "owner" not in text and "avibe.bot" not in text
    records, bad = rounds.parse_records(text)
    assert bad == 0
    assert [(r.seq, r.k, r.arm, r.landed, r.fresh, r.stage, r.ok) for r in records] == [
        (1, 1, "delay", "signin", "true", "none", True),
        (2, 1, "plain", "workbench", "true", "none", True),
        (3, 2, "delay", "none", "none", "sign-in", False),
        # A line naming another round is not this round's.
        (4, 2, "plain", "none", "none", "none", False),
    ]
    for seq in range(1, 5):
        assert (temp / f"first-open-rounds/before-{seq}.txt").is_file()
        assert (temp / f"first-open-rounds/after-{seq}.txt").is_file()
    assert not (temp / "raw-round.log").exists() and not (temp / "FirstOpenRound.xcresult").exists()


def test_the_round_test_prints_the_line_the_step_reads():
    test = ROUND_TEST.read_text(encoding="utf-8")
    assert 'print("[rounds] round=\\(roundIndex) arm=\\(arm) landed=\\(landed.rawValue) fresh=\\(fresh)")' in test
    assert re.findall(r"^\s+case (\w+)$", test, re.M) == ["workbench", "signin", "other"]
    run = _step("Run the rounds")["run"]
    assert '"\\[rounds\\] round=$k arm=$arm landed=(workbench|signin|other) fresh=(true|false)$"' in run
    assert "-only-testing:AvibeRealGateUITests/FirstOpenRoundUITests/testOneRound" in run


# --- The workflow -------------------------------------------------------------------------------


def test_the_workflow_is_dispatch_only_from_master_with_closed_inputs():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    assert list(triggers) == ["workflow_dispatch"]
    assert set(triggers["workflow_dispatch"]["inputs"]) == {"source_sha", "instance_url", "rounds"}
    assert triggers["workflow_dispatch"]["inputs"]["rounds"]["default"] == "10"
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["rounds"]
    assert job["environment"] == "ios-real-pairing" and job["runs-on"] == "xcode-27"
    verify = _step("Verify master dispatch")["run"]
    for guard in (
        '[ "$GITHUB_REF" = "refs/heads/master" ]',
        '[[ "$SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]]',
        '[ "$(git rev-parse HEAD)" = "$SOURCE_SHA" ]',
        'git merge-base --is-ancestor "$SOURCE_SHA" origin/master',
        'not 1 <= int(raw_rounds) <= 12',
    ):
        assert guard in verify
    # The inputs reach the shell only through env, never interpolated into a script.
    for step in job["steps"]:
        assert "${{ inputs." not in step.get("run", ""), step.get("name")


def test_secrets_reach_only_the_rounds_step_and_nothing_is_uploaded():
    steps = _steps()
    with_secrets = [s["name"] for s in steps if "secrets." in yaml.safe_dump(s) or "AVIBE_CI_PAIRING" in yaml.safe_dump(s)]
    assert with_secrets == ["Run the rounds"]
    step = _step("Run the rounds")
    assert set(step["env"]) == {"TEST_RUNNER_GATE_EMAIL", "TEST_RUNNER_GATE_PASSWORD", "TEST_RUNNER_GATE_INSTANCE_URL"}
    run = step["run"]
    # No repository script, no printing of the test log, no `set -x`.
    assert "ios/scripts/" not in run and "python" not in run and "set -x" not in run
    assert not re.search(r"\bcat\b|\btee\b", run)
    assert "test-without-building" in run and "build-for-testing" not in run
    assert 'rm -rf "$xcresult" "$raw_log"' in run and "trap cleanup EXIT INT TERM" in run
    for s in steps:
        assert "upload-artifact" not in s.get("uses", ""), s.get("name")
        assert "xcresulttool" not in s.get("run", "")
    uses = {s["uses"].split("@", 1)[0] for s in steps if "uses" in s}
    assert uses == {"actions/checkout", "actions/setup-node"}
    # The CI account does not stay signed in on the host.
    cleanup = steps[-1]
    assert cleanup["if"] == "${{ always() }}"
    assert 'xcrun simctl uninstall "$SIMULATOR_ID" bot.avibe.ios' in cleanup["run"]
    assert 'xcrun simctl keychain "$SIMULATOR_ID" reset' in cleanup["run"]
    assert _steps()[1]["with"]["persist-credentials"] is False


def test_the_report_runs_the_shared_script_from_the_workflow_revision():
    plan = _step("plan the rounds")["run"]
    assert 'git show "$GITHUB_SHA:ios/scripts/first_open_rounds.py"' in plan
    assert 'git show "$GITHUB_SHA:ios/scripts/host_evidence.py"' in plan
    report = _step("Report the rounds")
    assert report["if"] == "${{ always() && !cancelled() && steps.rounds.outcome != 'skipped' }}"
    assert report["continue-on-error"] is True and 0 < report["timeout-minutes"] <= 15
    assert "env" not in report
    assert '"$ROUNDS_TOOLS/first_open_rounds.py" report' in report["run"]
    assert '|| echo "[rounds] report unavailable"' in report["run"]
    names = [s.get("name", "") for s in _steps()]
    assert names.index("Run the rounds") < names.index("Report the rounds (closed alphabet)")


def test_the_release_build_is_checked_for_the_hook():
    debug = _step("Build the Debug App")["run"]
    assert "-configuration Debug" in debug and "echo \"[rounds] debug build carries the hook=true\"" in debug
    step = _step("Build the Release App")
    run = step["run"]
    # Built and checked before any secret is loaded, unconditionally: a hook in Release stops the run.
    names = [s.get("name", "") for s in _steps()]
    assert names.index(step["name"]) < names.index("Run the rounds")
    assert "if" not in step and "continue-on-error" not in step
    for part in ("-scheme Avibe \\", "-configuration Release", "CODE_SIGNING_ALLOWED=NO",
                 "Release-iphonesimulator/Avibe.app", 'strings -a "$app/Avibe" > "$RUNNER_TEMP/release-strings.txt"',
                 'grep -F -q "AvibeDirectBindDelayMs" "$RUNNER_TEMP/release-strings.txt" || binary=$?',
                 'grep -r -a -F -l "AvibeDirectBindDelayMs" "$app" > /dev/null || bundle=$?',
                 'if [ "$binary" = 1 ] && [ "$bundle" = 1 ]; then',
                 'echo "[rounds] release build excludes the hook=true"',
                 'echo "[rounds] release build excludes the hook=false"'):
        assert part in run, part
    assert "|| true" not in run.split("[ -f \"$app/Avibe\" ]", 1)[1]
    assert "secrets." not in yaml.safe_dump(step)
    # The rounds run the Debug build only.
    assert "-configuration Debug" in _step("Run the rounds")["run"]
    assert "Release" not in _step("Run the rounds")["run"]
