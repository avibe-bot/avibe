"""The closed-alphabet summary of a WebKit Networking crash report printed after a failed iOS run.

`ios/scripts/helper_crash_report.py` is the one reader and filter (shared with the Health seed helper's
crash summary); the gate and the Health recording workflows call it from a step that runs when their test
step failed. Pure Python: the script's own functions and the script itself run on synthetic reports.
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
SCRIPT = ROOT / "ios/scripts/helper_crash_report.py"
GATE_WORKFLOW = ROOT / ".github/workflows/ios-real-instance-gate.yml"
RECORDING_WORKFLOW = ROOT / ".github/workflows/ios-health-recording.yml"

SPEC = importlib.util.spec_from_file_location("helper_crash_report", SCRIPT)
assert SPEC and SPEC.loader
crash = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(crash)

NETWORKING = "com.apple.WebKit.Networking"
NAME = "com.apple.WebKit.Networking-2026-12-05-120000.ips"
LINE_CHARSET = re.compile(r"^\[networking-crash\] [A-Za-z0-9_.:+<>$ -]{1,160}$")

POISON = (
    "/Users/runner/Library/Developer/secret-name/x",
    "C:\\Users\\runner\\secret-name",
    "health-demo-app.avibe.bot",
    "owner@example.com",
    "avibe_session=abc",
    "https://health-demo-app.avibe.bot/oauth?token=s3cr3t",
    "deadbeefcafebabe1234",
    "0x00007ff8a1b2c3d4",
    "10.20.30.40",
    "\x1b[31mred\x1b[0m",
    "line\rbreak\x00nul",
    "\u0430vibe\u0455ession \uff21\uff22\uff23 \u0661\u0662\u0663",
)
POISON_TOKENS = (
    "/", "\\", "secret-name", "runner", "health-demo", "avibe.bot", "owner", "example", "avibe_session", "session=",
    "abc", "token", "s3cr3t", "deadbeef", "cafebabe", "00007ff8", "10.20", "30.40", "\x1b", "\r", "\x00", "=", "@",
)


def report(*, proc=NETWORKING, threads=None, images=None, faulting=1, **extra) -> str:
    images = images if images is not None else [
        {"name": NETWORKING, "path": "/System/Library/x"},
        {"name": "libsystem_kernel.dylib", "path": "/usr/lib/system/x"},
        {"name": "AvibeDirectPath", "path": "/Users/runner/App"},
    ]
    threads = threads if threads is not None else [
        {"frames": [{"imageIndex": 0, "symbol": "WebKit::NetworkSession::start", "imageOffset": 4096}]},
        {
            "triggered": True,
            "frames": [
                {"imageIndex": 1, "symbol": f"mach_msg_trap{i}", "imageOffset": 8192} for i in range(20)
            ],
        },
    ]
    body = {
        "procName": proc,
        "procPath": "/Users/runner/secret-name/Networking",
        "exception": {"type": "EXC_BAD_ACCESS", "signal": "SIGSEGV", "codes": "0x1, 0x00007ff8a1b2c3d4"},
        "termination": {"namespace": "SIGNAL", "indicator": "Segmentation fault: 11", "reasons": ["/Users/runner/x"]},
        "faultingThread": faulting,
        "usedImages": images,
        "threads": threads,
        **extra,
    }
    return json.dumps({"app_name": "Networking", "slice_uuid": "11111111-2222-3333-4444-555555555555"}) + "\n" + json.dumps(body)


def lines_of(text: str, proc: str = NETWORKING) -> list[str]:
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "x.ips"
        path.write_text(text, encoding="utf-8")
        return crash.summarize(crash.parse_body(path.read_text(encoding="utf-8")), proc)


def run_script(directory: Path, process: str | None = NETWORKING, window: str = "600"):
    command = [sys.executable, str(SCRIPT)] + ([process] if process is not None else [])
    env = {"CRASH_REPORT_DIR": str(directory), "EVIDENCE_WINDOW_SECONDS": window, "PATH": "/usr/bin:/bin"}
    done = subprocess.run(command, env=env, capture_output=True, text=True, check=True)
    assert done.stderr == ""
    return done.stdout.splitlines()


def write(directory: Path, name: str, text: str, age: float = 5) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8")
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def test_a_modern_networking_report_prints_only_the_closed_fields(tmp_path):
    write(tmp_path, NAME, report())
    lines = run_script(tmp_path)
    assert lines and all(LINE_CHARSET.match(line) for line in lines), lines
    assert lines[:4] == [
        "[networking-crash] process com.apple.WebKit.Networking",
        "[networking-crash] exception type: EXC_BAD_ACCESS signal: SIGSEGV",
        "[networking-crash] exception codes: 0x1  0x-",
        "[networking-crash] termination namespace: SIGNAL indicator: Segmentation fault: 11",
    ]
    assert "[networking-crash] threads: 2" in lines
    assert "[networking-crash] proxy_in_any_thread: false" in lines
    assert "[networking-crash] avibe_in_any_thread: false" in lines
    frames = [line for line in lines if line.startswith("[networking-crash] frame ")]
    assert len(frames) == crash.MAX_FRAMES == 12
    assert frames[0] == "[networking-crash] frame 0 libsystem_kernel.dylib+mach_msg_trap0"
    joined = "\n".join(lines)
    for forbidden in ("/", "secret-name", "runner", "4096", "8192", "00007ff8", "11111111", "Users"):
        assert forbidden not in joined, forbidden
    assert len(lines) <= crash.MAX_LINES


def test_proxy_and_avibe_are_found_in_any_thread_not_only_the_faulting_one():
    images = [{"name": "WebKit"}, {"name": "AvibeDirectPath"}]
    other_thread = {"frames": [{"imageIndex": 0, "symbol": "WebKit::NetworkSession::setProxyConfigurations"}]}
    faulting = {"triggered": True, "frames": [{"imageIndex": 0, "symbol": "abort"}]}
    lines = lines_of(report(threads=[other_thread, faulting], images=images, faulting=1))
    assert "proxy_in_any_thread: true" in lines and "avibe_in_any_thread: false" in lines
    assert lines[-1] == "frame 0 WebKit+abort"

    avibe_thread = {"frames": [{"imageIndex": 1, "symbol": "connect"}]}
    lines = lines_of(report(threads=[faulting, avibe_thread], images=images, faulting=0))
    assert "proxy_in_any_thread: false" in lines and "avibe_in_any_thread: true" in lines
    lower = {"frames": [{"imageIndex": 0, "symbol": "nw_proxy_config_copy"}]}
    assert "proxy_in_any_thread: true" in lines_of(report(threads=[lower, faulting], images=images, faulting=1))

    # Only the first 12 frames of a thread count, and a lookalike image name is not Avibe.
    deep = {"frames": [{"imageIndex": 0, "symbol": "x"}] * 12 + [{"imageIndex": 1, "symbol": "proxyLate"}]}
    assert "proxy_in_any_thread: false" in lines_of(report(threads=[deep, faulting], images=images, faulting=1))
    lookalike = [{"name": "\u0391vibeDirectPath"}]
    other = {"frames": [{"imageIndex": 0, "symbol": "x"}]}
    assert "avibe_in_any_thread: false" in lines_of(report(threads=[other, faulting], images=lookalike, faulting=1))


def test_the_faulting_thread_falls_back_to_the_triggered_one():
    lines = lines_of(report(faulting="x"))
    assert [line for line in lines if line.startswith("frame ")][0] == "frame 0 libsystem_kernel.dylib+mach_msg_trap0"
    assert not [line for line in lines_of(report(faulting=9, threads=[{"frames": []}])) if line.startswith("frame ")]


def test_poisoned_frames_symbols_and_image_names_never_reach_the_output(tmp_path):
    frames = [{"imageIndex": i % len(POISON), "symbol": f"fn {poison}"} for i, poison in enumerate(POISON)]
    frames += [{"imageIndex": 0, "symbol": poison} for poison in POISON]
    images = [{"name": f"img {poison}", "path": poison} for poison in POISON]
    exception = {"type": POISON[4], "signal": POISON[2], "codes": ", ".join(POISON)}
    termination = {"namespace": POISON[3], "indicator": POISON[5]}
    text = report(
        threads=[{"triggered": True, "frames": frames}], images=images, faulting=0,
        exception=exception, termination=termination,
    )
    write(tmp_path, NAME, text)
    lines = run_script(tmp_path)
    assert lines and all(LINE_CHARSET.match(line) for line in lines), lines
    assert len(lines) <= crash.MAX_LINES
    joined = "\n".join(lines)
    for token in POISON_TOKENS:
        assert token not in joined, token
    assert not re.search(r"(?i)0x[0-9a-f]{5,}", joined) and not re.search(r"(?i)[0-9a-f]{8,}", joined.replace("0x-", ""))
    # Even a field of only a path or a host name is replaced whole, not stripped to a stub.
    assert crash.clean("/Users/runner/x") == "-" and crash.clean("health-demo-app.avibe.bot") == "-"
    assert crash.clean("avibe_session=abc") == "-" and crash.clean("owner@example.com") == "-"
    # Ordinary symbols survive.
    assert crash.clean("WebKit::NetworkSession::start(int)") == "WebKit::NetworkSession::startint"
    assert crash.clean("libsystem_kernel.dylib") == "libsystem_kernel.dylib"
    assert crash.clean("com.apple.WebKit.Networking") == "com.apple.WebKit.Networking"
    assert crash.clean("x" * 1000) == "x" * 160


def test_an_identity_split_by_a_stripped_character_is_still_dropped():
    for value in (
        "api.example.c#om", "api.example.c\u200bom", "10.0.0#.1", "user@#example.c#om",
        "fe80::1ce:c01d:bee2:15a", "2001:db8:85a3::8a2e:370:7334", "::1", "fdab::abcd", "fdab:abcd::", "dead::beef", "::1:2:3:4:5:6:7", "1:2:3:4:5:6:7::",
    ):
        assert crash.clean(value) == "-", value
    # A C++ scope is not an address.
    assert crash.clean("WebKit::NetworkSession::start") == "WebKit::NetworkSession::start"
    assert crash.clean("std::__1::basic_string") == "std::__1::basic_string"


def test_a_long_field_is_dropped_before_any_regex_runs():
    started = time.monotonic()
    assert crash.clean("a." * 500000) == "-" and crash.clean("a" * 2000) == "-"
    assert crash.clean("z" * crash.MAX_FIELD) == "z" * 160
    assert time.monotonic() - started < 2


def test_a_huge_number_is_not_parsed_and_a_symlink_or_fifo_is_never_opened(tmp_path):
    started = time.monotonic()
    write(tmp_path / "n", NAME, '{"procName": "%s", "exception": {"codes": %s}}' % (NETWORKING, "9" * 3000000))
    lines = run_script(tmp_path / "n")
    assert lines[0] == "[networking-crash] process com.apple.WebKit.Networking" and time.monotonic() - started < 10
    links = tmp_path / "links"
    links.mkdir()
    (links / NAME).symlink_to("/dev/zero")
    os.mkfifo(links / "WebKit.Networking-2026-12-05-120001.ips")
    assert run_script(links) == ["[networking-crash] none"]
    big = tmp_path / "big"
    write(big, NAME, " " * (crash.MAX_REPORT_BYTES + 1))
    assert run_script(big) == ["[networking-crash] unreadable"]


def test_the_top_level_fallback_prints_the_process_prefix(monkeypatch, capsys):
    def boom(argv):
        raise RuntimeError("secret text /Users/runner avibe_session=abc")

    monkeypatch.setattr(crash, "main", boom)
    assert crash.run(["x", NETWORKING]) == 0
    assert crash.run(["x", "AvibeHealthSeedHelper"]) == 0
    assert crash.run(["x"]) == 0
    assert crash.run(["x", "SomethingElse"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "[networking-crash] unreadable", "[crash-report] unreadable", "[crash-report] unreadable", "[crash-report] unreadable",
    ]


def test_hex_split_by_a_stripped_character_is_still_masked():
    assert crash.clean("dead\u200bbeefcafe1234") == "dead0x-"
    assert crash.clean("0x\u200b1234567890") == "0x0x-"


def test_caps_hold_for_a_huge_thread_count_and_a_long_output(tmp_path):
    threads = [{"frames": [{"imageIndex": 0, "symbol": "s"}]} for _ in range(120000)]
    threads.append({"triggered": True, "frames": [{"imageIndex": 0, "symbol": "t" * 5000}] * 500})
    write(tmp_path, NAME, report(threads=threads, faulting=len(threads) - 1))
    lines = run_script(tmp_path)
    assert "[networking-crash] threads: 9999" in lines
    assert len(lines) <= crash.MAX_LINES
    assert all(LINE_CHARSET.match(line) for line in lines)
    assert len([line for line in lines if " frame " in line]) == 12


def test_process_names_use_an_exact_allowlist(tmp_path):
    assert set(crash.PROCESSES) == {
        "AvibeHealthSeedHelper", "com.apple.WebKit.Networking", "AvibeRealGateUITests-Runner", "Avibe", "xctest", "testmanagerd",
    }
    assert lines_of(report(proc="SomethingElse")) == ["other process"]
    assert lines_of(report(proc="AvibeHealthSeedHelper")) == ["other process"]
    assert lines_of(report(proc="com.apple.WebKit.Networking.extra")) == ["other process"]
    write(tmp_path, NAME, report(proc="SomethingElse"))
    assert run_script(tmp_path) == ["[networking-crash] other process"]
    # An argument outside the allowlist reads nothing at all.
    write(tmp_path, "AvibeHealthSeedHelper-2026-12-05-120000.ips", report(proc="AvibeHealthSeedHelper"))
    assert run_script(tmp_path, process="SomethingElse") == ["[crash-report] process not allowed"]
    assert run_script(tmp_path, process="../../etc/passwd") == ["[crash-report] process not allowed"]
    assert run_script(tmp_path, process="com.apple.WebKit.*") == ["[crash-report] process not allowed"]


def test_a_report_that_is_not_json_or_not_an_object_is_unreadable_without_text(tmp_path):
    for index, text in enumerate(("not json at all /Users/runner/secret avibe_session=abc", "{", "[1, 2]\n[3]", "\x00\x01", "")):
        directory = tmp_path / str(index)
        write(directory, NAME, text)
        lines = run_script(directory)
        assert lines in (["[networking-crash] unreadable"], ["[networking-crash] other process"]), lines
    deep = tmp_path / "deep"
    write(deep, NAME, "[" * 100000)
    assert run_script(deep) == ["[networking-crash] unreadable"]
    weird = tmp_path / "weird"
    write(weird, NAME, json.dumps({"procName": NETWORKING, "threads": "x", "usedImages": 3, "exception": [1], "termination": "t"}))
    lines = run_script(weird)
    assert lines[0] == "[networking-crash] process com.apple.WebKit.Networking"
    assert all(LINE_CHARSET.match(line) for line in lines)
    odd = tmp_path / "odd"
    write(odd, NAME, report(threads=[1, None, {"frames": [5, None, {"imageIndex": True, "symbol": None}]}], faulting=True))
    assert all(LINE_CHARSET.match(line) for line in run_script(odd))


def test_only_the_modern_name_in_the_window_is_read_and_the_newest_wins(tmp_path):
    poison = report(proc=NETWORKING, exception={"type": "EXC_LEGACY_READ", "signal": "SIGLEGACY", "codes": "0x1"})
    # Legacy and other shapes are never read, even when their content is a valid Networking report.
    for name in (
        "com.apple.WebKit.Networking_2026-12-05-120000_host.crash",
        "com.apple.WebKit.Networking-2026-12-05-120000.crash",
        "WebKit.Networking-2026-12-05-1200.ips",
        "com.apple.WebKit.Networking-2026-12-05-120000-evil name.ips",
        "com.apple.WebKit.Networking-\u0661\u0662\u0663\u0664-12-05-120000.ips",
        "xcom.apple.WebKit.Networking-2026-12-05-120000.ips",
        "WebKit.Networking-2026-12-05-120000.ips.bak",
    ):
        write(tmp_path, name, poison)
    assert run_script(tmp_path) == ["[networking-crash] none"]

    # A modern name outside the window is not read either.
    write(tmp_path, "WebKit.Networking-2026-12-05-110000.ips", poison, age=100000)
    assert run_script(tmp_path) == ["[networking-crash] none"]

    old = report(exception={"type": "EXC_OLD", "signal": "SIGOLD", "codes": "0x1"})
    new = report(exception={"type": "EXC_NEW", "signal": "SIGNEW", "codes": "0x1"})
    write(tmp_path, "WebKit.Networking-2026-12-05-115000.ips", old, age=300)
    write(tmp_path, NAME, new, age=20)
    write(tmp_path, "WebKit.Networking-2026-12-05-115500-2.ips", old, age=100)
    joined = "\n".join(run_script(tmp_path))
    assert "EXC_NEW" in joined and "EXC_OLD" not in joined and "EXC_LEGACY_READ" not in joined


def test_report_selection_follows_the_shared_host_evidence_filter(tmp_path):
    sys.path.insert(0, str(ROOT / "ios/scripts"))
    try:
        import host_evidence
    finally:
        sys.path.pop(0)
    write(tmp_path, NAME, report())
    write(tmp_path, "other-shape.ips", report())
    now = time.time()
    # With the real filter, the modern name is selected and the other shape is not.
    assert [path.name for path in crash.report_names(tmp_path, NETWORKING, now, 600)] == [NAME]
    # The reader takes whatever the shared filter accepts: swap it and the selection follows.
    original = host_evidence.CRASH_NAME
    host_evidence.CRASH_NAME = re.compile(r"other-shape\.ips")
    try:
        write(tmp_path, "x-WebKit.Networking-other-shape.ips", report())
        names = [path.name for path in crash.report_names(tmp_path, NETWORKING, now, 600)]
        assert names == []
        host_evidence.CRASH_NAME = re.compile(r"x-WebKit\.Networking-other-shape\.ips")
        assert [path.name for path in crash.report_names(tmp_path, NETWORKING, now, 600)] == ["x-WebKit.Networking-other-shape.ips"]
    finally:
        host_evidence.CRASH_NAME = original


def test_the_helper_mode_is_unchanged_and_never_reads_a_networking_report(tmp_path):
    write(tmp_path, NAME, report())
    assert run_script(tmp_path, process=None) == ["[crash-report] none"]
    assert run_script(tmp_path, process="AvibeHealthSeedHelper") == ["[crash-report] none"]
    write(tmp_path, "AvibeHealthSeedHelper-2026-12-05-120000.ips", report(proc="AvibeHealthSeedHelper"))
    lines = run_script(tmp_path, process=None)
    assert lines[0] == "[crash-report] process AvibeHealthSeedHelper"
    assert not any("threads:" in line or "proxy_in_any_thread" in line for line in lines)


def _steps(path: Path) -> list[dict]:
    jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
    assert len(jobs) == 1
    return next(iter(jobs.values()))["steps"]


WORKFLOWS = (
    (GATE_WORKFLOW, ("run-gate",), {"GATE_SECONDS": "300"}),
    (RECORDING_WORKFLOW, ("phase-a", "recorded-flow"), {"JOB_START_EPOCH": str(int(time.time()) - 300)}),
)


def _networking_step(path: Path) -> dict:
    return next(step for step in _steps(path) if "WebKit Networking crash report" in step.get("name", ""))


def test_both_workflows_have_the_same_condition_and_no_secret_or_upload():
    for path, test_step_ids, _ in WORKFLOWS:
        steps = _steps(path)
        ids = {step.get("id"): index for index, step in enumerate(steps) if step.get("id")}
        host = next(step for step in steps if step.get("name") == "Print closed-alphabet host evidence after a failed run")
        step = _networking_step(path)
        # The same `if:` as the host-evidence step, after every test step it watches.
        assert step["if"] == host["if"]
        assert "always()" in step["if"] and "!cancelled()" in step["if"]
        for test_id in test_step_ids:
            assert ids[test_id] < steps.index(step)
            assert f"steps.{test_id}.outcome == 'failure'" in step["if"]
        serialized = yaml.safe_dump(step)
        assert "secrets." not in serialized and "AVIBE_CI_PAIRING" not in serialized and "env" not in step
        assert "uses" not in step and "upload-artifact" not in serialized


def _run_step(tmp_path: Path, path: Path, extra_env: dict, git_mode: str):
    """Run the workflow step's shell with a stub `git` and the stub script `git show` hands out.

    git_mode: "real" serves the repository's two scripts, "missing" fails, "broken" serves a script that
    raises with a text that must never reach the log.
    """
    script = _networking_step(path)["run"].replace("/usr/bin/python3", sys.executable)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    calls = tmp_path / "git-calls.txt"
    git = bin_dir / "git"
    git.write_text(
        "#!/bin/bash\n"
        'echo "$@" >> "$GIT_CALLS"\n'
        'case "$GIT_MODE" in\n'
        '  missing) exit 128 ;;\n'
        '  broken) case "$2" in *helper_crash_report.py) echo "raise RuntimeError(\'secret /Users/runner avibe_session=abc\')" ;; *) echo "" ;; esac ;;\n'
        '  real) git_path="${2#*:}"; cat "$REPO_ROOT/$git_path" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    git.chmod(0o755)
    reports = tmp_path / "reports"
    write(reports, NAME, report())
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir(parents=True)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin", "GITHUB_SHA": "a" * 40, "RUNNER_TEMP": str(runner_temp),
        "GIT_CALLS": str(calls), "GIT_MODE": git_mode, "REPO_ROOT": str(ROOT), "CRASH_REPORT_DIR": str(reports),
        **extra_env,
    }
    done = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
    return done, calls.read_text(encoding="utf-8") if calls.exists() else ""


def test_both_workflow_steps_run_the_workflows_own_revision_with_the_networking_process(tmp_path):
    for number, (path, _, extra_env) in enumerate(WORKFLOWS):
        done, calls = _run_step(tmp_path / str(number), path, extra_env, "real")
        assert done.returncode == 0 and done.stderr == ""
        lines = done.stdout.splitlines()
        assert lines[0] == "[networking-crash] process com.apple.WebKit.Networking", lines
        assert all(LINE_CHARSET.match(line) for line in lines)
        # Both scripts were read from the workflow's own revision, nothing else from git.
        sha = "a" * 40
        assert sorted(calls.split("\n")[:-1]) == sorted(
            [f"show {sha}:ios/scripts/helper_crash_report.py", f"show {sha}:ios/scripts/host_evidence.py"]
        )


def test_both_workflow_steps_print_fixed_lines_and_succeed_when_a_script_is_missing_or_broken(tmp_path):
    for number, (path, _, extra_env) in enumerate(WORKFLOWS):
        missing, _ = _run_step(tmp_path / f"m{number}", path, extra_env, "missing")
        assert missing.returncode == 0 and missing.stdout.splitlines() == ["[networking-crash] script unavailable"]
        broken, _ = _run_step(tmp_path / f"b{number}", path, extra_env, "broken")
        assert broken.returncode == 0 and broken.stdout.splitlines() == ["[networking-crash] unreadable"]
        assert broken.stderr == "" and "secret" not in broken.stdout


def test_both_workflow_steps_pass_a_job_window_to_the_script(tmp_path):
    # The window the script gets covers the job (gate: its time budget plus slack; recording: since job start).
    for number, (path, _, extra_env) in enumerate(WORKFLOWS):
        old = tmp_path / str(number)
        done, _ = _run_step(old, path, extra_env, "real")
        assert done.stdout.splitlines()[0].endswith("com.apple.WebKit.Networking")
        # A report older than the window is not read: age the file beyond it and run again.
        reports = old / "reports"
        stamp = time.time() - 100000
        os.utime(reports / NAME, (stamp, stamp))
        script = _networking_step(path)["run"].replace("/usr/bin/python3", sys.executable)
        env = {
            "PATH": f"{old / 'bin'}:/usr/bin:/bin", "GITHUB_SHA": "a" * 40, "RUNNER_TEMP": str(old / "runner-temp"),
            "GIT_CALLS": str(old / "calls2.txt"), "GIT_MODE": "real", "REPO_ROOT": str(ROOT), "CRASH_REPORT_DIR": str(reports),
            **extra_env,
        }
        again = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
        assert again.stdout.splitlines() == ["[networking-crash] none"]


def test_the_prefix_is_inside_the_public_charsets():
    for process, prefix in crash.PROCESSES.items():
        tag, label = prefix.split(" ", 1)
        assert re.fullmatch(r"\[[a-z-]+\]", tag)
        assert not label or label == f"process={process} "
    assert crash.PROCESSES[NETWORKING] == "[networking-crash] "
