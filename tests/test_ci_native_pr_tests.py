"""Verify routing against a compiled catalog and receipts from the result tree."""

import errno
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

import pytest

from ios.scripts import xctest_support as xctest_support
from scripts import ci_native_pr_tests as native
from scripts.ci_native_pr_tests import (
    CONTRACTS,
    Owners,
    changed_sources,
    declared_classes,
    enumerate_tests,
    enumeration,
    execute_tests,
    fixture_env,
    selection,
    verify,
    verify_membership,
)

TARGET = "AvibeTests"
COMMON = "AvibeTests/CommonTests/testAlways"
PHONE = "AvibeTests/PhoneTests/testOnPhone"
OPTIONAL = "AvibeTests/DirectIrohInteropTests/testNeedsSidecar"
ALL = CONTRACTS | {COMMON, PHONE, OPTIONAL}


def repo(tmp, files):
    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=case", "-c", "user.email=test@example.invalid", *args],
            cwd=tmp,
            check=True,
            capture_output=True,
        )

    git("init")
    for path, text in files.items():
        file = tmp / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    git("add", ".")
    git("commit", "--allow-empty", "-m", "base")


def tree(statuses, bundle=TARGET):
    return {
        "testNodes": [
            {
                "nodeType": "Test Plan",
                "children": [
                    {
                        "nodeType": "Unit test bundle",
                        "name": bundle,
                        "children": [
                            {"nodeType": "Test Case", "nodeIdentifier": s.split("/", 1)[1] + "()", "result": status}
                            for s, status in statuses.items()
                        ],
                    }
                ],
            }
        ]
    }


@pytest.fixture
def swift_parser():
    # The hosted native job installs and checks both imports before running this
    # suite. Linux unit shards do not install native CI-only parser bindings.
    pytest.importorskip("tree_sitter")
    pytest.importorskip("tree_sitter_swift")


def test_conditional_second_class_selected_and_verified(tmp_path, swift_parser):
    path = "ios/AvibeTests/UnrelatedFilename.swift"
    repo(tmp_path, {path: "class CommonTests: XCTestCase {}"})
    (tmp_path / path).write_text(
        "class CommonTests: XCTestCase {}\n#if os(iOS)\nclass PhoneTests: XCTestCase {}\n#endif\nclass FakeClock: NSObject {}"
    )
    sources = changed_sources([path], tmp_path, "HEAD")
    selectors, required = selection(TARGET, sources[TARGET], ALL, set())
    assert set(selectors) == CONTRACTS | {"AvibeTests/CommonTests", "AvibeTests/PhoneTests"}
    assert required == CONTRACTS | {COMMON, PHONE}
    for absent in required:
        with pytest.raises(ValueError):
            verify(tree(dict.fromkeys(required - {absent}, "Passed")), TARGET, required)


def test_deletion_and_rename_read_old_extension_but_not_vanished_class(tmp_path, swift_parser):
    old, new = "ios/AvibeTests/Before.swift", "ios/AvibeTests/After.swift"
    repo(tmp_path, {old: "extension CommonTests {}\nclass RemovedTests: XCTestCase {}"})
    (tmp_path / old).unlink()
    deleted = changed_sources([old], tmp_path, "HEAD")
    assert selection(TARGET, deleted[TARGET], ALL, set())[1] == CONTRACTS | {COMMON}
    (tmp_path / new).write_text("class PhoneTests: XCTestCase {}")
    renamed = changed_sources([old, new], tmp_path, "HEAD")
    assert selection(TARGET, renamed[TARGET], ALL, set())[1] == CONTRACTS | {COMMON, PHONE}
    assert selection(TARGET, [(Owners({"RemovedTests"}), False, tmp_path / "Gone.swift")], ALL, set())[1] == CONTRACTS


def test_app_only_and_helpers_and_other_scheme(tmp_path):
    assert not changed_sources(["ios/Avibe/App.swift"], tmp_path, "HEAD")
    assert selection(TARGET, [], ALL, set()) == (sorted(CONTRACTS), CONTRACTS)
    assert (
        selection(
            TARGET,
            [(Owners({"NativeBadgeTests", "FakeAppBadgeCenter", "NSObject"}), True, tmp_path / "Badge.swift")],
            ALL,
            set(),
        )[0].count(TARGET)
        == 0
    )
    assert selection(TARGET, [(Owners({"FakeClock"}), True, tmp_path / "Support.swift")], ALL, set()) == (
        [TARGET],
        CONTRACTS,
    )
    fix = "AvibeSheetFixtureTests/HoldTouchUITests/testTouch"
    assert selection(
        "AvibeSheetFixtureTests", [(Owners({"HoldTouchUITests"}), True, tmp_path / "Sheet.swift")], {fix}, set()
    ) == (["AvibeSheetFixtureTests/HoldTouchUITests"], {fix})


def test_real_shared_helper_and_protocol_reference(swift_parser):
    root = Path(__file__).resolve().parents[1] / "ios/AvibeTests"
    available = ALL | {f"{TARGET}/DirectPathAppTests/testPath", f"{TARGET}/DirectIrohInteropProtocolTests/testProtocol"}
    helper = root / "WebKitReadiness.swift"
    protocol = root / "DirectIrohInteropProtocolTests.swift"
    owners = declared_classes(helper.read_bytes())
    assert "DirectPathAppTests" not in owners.classes | owners.extensions
    assert selection(TARGET, [(owners, True, helper)], available, set()) == ([TARGET], CONTRACTS)
    owners = declared_classes(protocol.read_bytes())
    assert "DirectIrohInteropTests" not in owners.classes | owners.extensions
    assert selection(TARGET, [(owners, True, protocol)], available, set())[1] == CONTRACTS | {
        f"{TARGET}/DirectIrohInteropProtocolTests/testProtocol"
    }
    assert declared_classes(
        b'// class Bogus {}\nlet text = #"extension Bogus {}"#\nextension Mod.PhoneTests {}'
    ) == Owners(extensions={"Mod.PhoneTests"})


def test_ambiguous_parse_requires_full_receipts_even_on_deletion(tmp_path, swift_parser):
    name = "ios/AvibeTests/Old.swift"
    repo(tmp_path, {name: "class {"})
    (tmp_path / name).unlink()
    src = changed_sources([name], tmp_path, "HEAD")
    assert selection(TARGET, src[TARGET], ALL, set()) == ([TARGET], ALL - {OPTIONAL})


@pytest.mark.parametrize("owners", [{"DirectIrohInteropTests"}, {"DirectIrohInteropTests", "PhoneTests"}])
def test_named_master_only_exception_does_not_waive_other_receipts(owners):
    selected, required = selection(TARGET, [(Owners(owners), True, Path("Mixed.swift"))], ALL, set())
    assert not any("DirectIrohInteropTests" in s for s in [*selected, *required])
    assert required == (CONTRACTS | {PHONE} if "PhoneTests" in owners else CONTRACTS)


def test_unknown_ownership_cannot_hide_disabled_method(swift_parser):
    source = Path(__file__).resolve().parents[1] / "ios/AvibeTests/MobileOnboardingTests.swift"
    method = f"{TARGET}/MobileOnboardingTests/testBundledPageLoadsItsReactApplicationThroughTheAppScheme"
    # Use the production parser; the rule holds even if a newer grammar can
    # establish the class directly later.
    try:
        owners = declared_classes(source.read_bytes())
    except ValueError:
        owners = None
    with pytest.raises(ValueError, match="unavailable"):
        selection(TARGET, [(owners, True, source)], ALL, {method})


@pytest.mark.parametrize("old_only", [False, True])
def test_unresolved_extension_cannot_hide_behind_known_class(tmp_path, swift_parser, old_only):
    path = "ios/AvibeTests/Suites.swift"
    name = tmp_path / path
    mixed = (
        "class CommonTests: XCTestCase {}\n"
        "typealias Alternate = PhoneTests\n"
        "extension Alternate { func testViaAlias() {} }"
    )
    repo(tmp_path, {path: mixed if old_only else "class CommonTests: XCTestCase {}"})
    name.write_text("class CommonTests: XCTestCase {}" if old_only else mixed)
    sources = changed_sources([path], tmp_path, "HEAD")[TARGET]
    method = f"{TARGET}/PhoneTests/testViaAlias"
    catalog = ALL | {method}
    selectors, required = selection(TARGET, sources, catalog - {OPTIONAL}, {OPTIONAL})
    assert selectors == [TARGET] and required == catalog - {OPTIONAL}
    with pytest.raises(ValueError, match="testViaAlias"):
        verify(tree(dict.fromkeys(required - {method}, "Passed")), TARGET, required)
    with pytest.raises(ValueError, match="unavailable"):
        selection(TARGET, sources, catalog - {method}, {method})


@pytest.mark.parametrize(
    "mode,calls,passes",
    [
        ("success", 1, True),
        ("mach", 2, True),
        ("runner-exit", 2, True),
        ("twice", 2, False),
        ("missing-second", 2, False),
        ("ordinary", 1, False),
        ("unrelated-mach", 1, False),
        ("bad-identity", 1, False),
        ("nonzero", 1, False),
        ("wrong-bundle-with-mach", 1, False),
        ("scheme-with-mach", 1, False),
        ("mixed-errors", 1, False),
        ("scheme-second", 2, False),
        ("fatal-no-catalog", 1, False),
        ("fatal-generic-catalog", 1, False),
        ("fatal-pure-host", 2, True),
    ],
)
def test_enumeration_retry_is_bounded_and_not_a_test_receipt(tmp_path, monkeypatch, capsys, mode, calls, passes):
    catalog = {"errors": [], "values": [{"enabledTests": [{"identifier": PHONE + "()"}], "disabledTests": []}]}
    mach = "IDELaunchReport: Launching AvibeTests Finished with error: Mach error -308 - (ipc/mig) server died"
    seen = []

    def run(cmd, **kwargs):
        assert cmd[:-1] == [
            "xcodebuild",
            "test-without-building",
            "-enumerate-tests",
            "-test-enumeration-style",
            "flat",
            "-test-enumeration-format",
            "json",
            "-test-enumeration-output-path",
        ]
        path = Path(cmd[-1])
        assert path not in seen and not path.exists()
        seen.append(path)
        rc, output, data = 0, "", catalog
        if mode == "twice" or (len(seen) == 1 and mode in ("mach", "missing-second", "scheme-second")):
            data, output = {"errors": ["Unable to enumerate"], "values": []}, mach
        elif mode == "runner-exit" and len(seen) == 1:
            data, rc = {"errors": ["Test runner exited unexpectedly"], "values": []}, 65
        elif mode == "missing-second":
            data = None
        elif mode in ("ordinary", "unrelated-mach"):
            data, output = {"errors": ["scheme not found"]}, ("Mach error -305" if mode == "unrelated-mach" else "")
        elif mode == "bad-identity":
            data = {
                "errors": [],
                "values": [{"enabledTests": [{"identifier": "lost connection to test runner"}], "disabledTests": []}],
            }
        elif mode == "wrong-bundle-with-mach":
            data, output = (
                {
                    "errors": [],
                    "values": [{"enabledTests": [{"identifier": "OtherTests/Phone/testX()"}], "disabledTests": []}],
                },
                mach,
            )
        elif mode in ("scheme-with-mach", "scheme-second", "mixed-errors"):
            reasons = ["Scheme does not support the test action"]
            if mode == "mixed-errors":
                reasons.insert(0, "Test host crashed")
            data, output = {"errors": reasons, "values": []}, ("" if mode == "scheme-second" else mach)
        elif mode.startswith("fatal-") and len(seen) == 1:
            data = {"errors": ["Unable to enumerate"], "values": []} if mode == "fatal-generic-catalog" else None
            rc = 65
            cause = (
                "Test runner exited unexpectedly"
                if mode == "fatal-pure-host"
                else "Scheme Avibe is not currently configured for the test action."
            )
            output = mach + "\nxcodebuild: error: " + cause
        elif mode == "nonzero":
            rc = 65
        if data is not None:
            path.write_text(json.dumps(data))
        return subprocess.CompletedProcess(cmd, rc, output)

    monkeypatch.setattr(subprocess, "run", run)
    if passes:
        assert enumerate_tests(["xcodebuild"], TARGET, tmp_path) == ({PHONE}, set())
    else:
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            enumerate_tests(["xcodebuild"], TARGET, tmp_path)
    assert len(seen) == calls
    if mode in ("scheme-with-mach", "scheme-second", "mixed-errors"):
        log = capsys.readouterr().out
        assert f"{TARGET} enumeration attempt {calls}: catalog errors:" in log
        assert "Scheme does not support the test action" in log
    assert (tmp_path / "native-enumeration-retry.txt").exists() == (calls == 2)


def test_native_capture_env_is_scoped(tmp_path):
    env = {"KEEP": "yes"}
    with fixture_env(set(), env, tmp_path) as got:
        assert got == env
    with fixture_env({f"{TARGET}/NativeScreenCaptureTests/testCaptureNativeScreens"}, env, tmp_path) as got:
        assert got == {**env, "TEST_RUNNER_AVIBE_NATIVE_CAPTURES": "1"}
    assert env == {"KEEP": "yes"}


@pytest.mark.parametrize("valid", [True, False])
def test_show_fixture_requires_own_readiness_and_cleans_up(tmp_path, monkeypatch, valid):
    class Child:
        pid = 1234
        closed = False

        def poll(self):
            return None

        def terminate(self):
            self.closed = True

        def wait(self, timeout):
            assert self.closed

    child = Child()

    def spawn(args):
        assert args[:3] == ["node", "ios/scripts/show_share_foreground.mjs", "--report-file"]
        Path(args[-1]).write_text(json.dumps({"pid": child.pid if valid else -1, "url": "http://127.0.0.1:8765"}))
        return child

    monkeypatch.setattr(subprocess, "Popen", spawn)
    with pytest.raises(ValueError, match="after readiness" if valid else "Invalid Show"):
        with fixture_env({f"{TARGET}/ShowShareForegroundTests/testShow"}, {}, tmp_path) as env:
            assert env["TEST_RUNNER_AVIBE_I1_FOREGROUND_ORIGIN"] == "http://127.0.0.1:8765"
            raise ValueError("after readiness")
    assert child.closed and not list(tmp_path.iterdir())


def test_unregistered_file_is_not_a_helper_only_green(tmp_path):
    swift = tmp_path / "New.swift"
    sources = [(Owners({"PhoneTests"}), True, swift)]
    with pytest.raises(ValueError, match="compiler file list"):
        verify_membership(TARGET, sources, tmp_path)
    listing = (
        tmp_path
        / "Build/Intermediates.noindex/Avibe.build/Debug-iphonesimulator/AvibeTests.build/Objects-normal/arm64/AvibeTests.SwiftFileList"
    )
    listing.parent.mkdir(parents=True)
    listing.write_text(str(swift) + "\n")
    verify_membership(TARGET, sources, tmp_path)


@pytest.mark.skipif(os.name != 'posix', reason='Exercise the POSIX nonblocking runner pipe')
@pytest.mark.parametrize('code', [0, 65])
def test_full_undrained_console_does_not_delay_log_or_exit(tmp_path, code):
    path = tmp_path / 'execution.log'
    producer = ("import sys; sys.stdout.buffer.write(b'A' * 131072); sys.stdout.flush(); "
                f"sys.stderr.buffer.write(b'Testing started\\n'); sys.exit({code})")
    driver = ("from scripts.ci_native_pr_tests import run_logged; from pathlib import Path; import os, sys; "
              "sys.exit(run_logged([sys.executable, '-c', sys.argv[2]], os.environ, Path(sys.argv[1])).returncode)")
    reader, writer = os.pipe()
    try:
        os.set_blocking(writer, False)
        # Keep the read end open but never drain it, even after the child exits.
        with pytest.raises(BlockingIOError):
            while True:
                os.write(writer, b'x' * 4096)
        with pytest.raises(BlockingIOError):
            while True:
                os.write(writer, b'x')
        run = subprocess.run([sys.executable, '-c', driver, str(path), producer],
                             cwd=Path(__file__).resolve().parents[1], stdout=writer,
                             stderr=subprocess.PIPE, timeout=10)
        assert run.returncode == code, run.stderr
        assert path.read_bytes() == b'A' * 131072 + b'Testing started\n'
    finally:
        os.close(writer)
        os.close(reader)


def test_native_log_save_failure_is_not_a_test_pass(tmp_path, monkeypatch):
    def no_space(fd):
        raise OSError(errno.ENOSPC, 'disk full')
    monkeypatch.setattr(native.os, 'fsync', no_space)
    with pytest.raises(OSError, match='disk full'):
        native.run_logged([sys.executable, '-c', 'print("passed")'], os.environ, tmp_path / 'execution.log')


def _read_lines_until(stream, predicate, timeout_s: float = 10.0) -> list[str]:
    """Read lines incrementally from a live pipe until predicate(lines) holds or timeout."""
    fd = stream.fileno()
    buf = bytearray()
    lines: list[str] = []
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate(lines):
            return lines
        remaining = max(0.0, deadline - time.monotonic())
        ready, _, _ = select.select([fd], [], [], min(remaining, 0.1))
        if not ready:
            continue
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        buf.extend(chunk)
        while (nl := buf.find(b'\n')) != -1:
            lines.append(bytes(buf[:nl]).decode('utf-8', errors='replace'))
            del buf[: nl + 1]
    if buf:
        lines.append(bytes(buf).decode('utf-8', errors='replace'))
    return lines


@pytest.mark.skipif(os.name != 'posix', reason='Exercise POSIX pipe live streaming and partial-log flush')
@pytest.mark.parametrize('code', [0, 65])
def test_run_logged_streams_safe_live_progress_and_flushes_partial_log_before_child_exits(tmp_path, code):
    log_path = tmp_path / 'AvibeTests.log'
    release_file = tmp_path / 'release.flag'
    producer = """
import pathlib, sys, time
release = pathlib.Path(sys.argv[1])
exit_code = int(sys.argv[2])
out = sys.stdout.buffer
out.write(b"Testing started\\n")
out.write(b"Test Suite 'Selected tests' started at 2026-12-28 04:28:41.883.\\n")
out.write(b"::error::must-not-interpret\\n")
out.write(b"##[add-mask]secret-token-value\\n")
out.write(b"password=supersecret-raw-byte-\\xff\\n")
out.write(b"Test Case '-[AvibeTests.DirectPathAppTests ")
out.flush()
time.sleep(0.05)
out.write(b"testStuckCase]' started.\\n")
out.flush()
deadline = time.monotonic() + 20.0
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.02)
out.write(b"Test Case '-[AvibeTests.DirectPathAppTests testStuckCase]' passed (1.234 seconds).\\n")
out.write(b"** TEST EXECUTE SUCCEEDED **\\n")
out.flush()
sys.exit(exit_code)
"""
    driver = (
        "from ios.scripts.xctest_support import run_logged; "
        "from pathlib import Path; import os, sys; "
        "res = run_logged([sys.executable, '-c', sys.argv[2], sys.argv[3], sys.argv[4]], os.environ, Path(sys.argv[1])); "
        "sys.exit(res.returncode)"
    )
    proc = subprocess.Popen(
        [sys.executable, '-c', driver, str(log_path), producer, str(release_file), str(code)],
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert proc.stdout is not None
        live_lines = _read_lines_until(
            proc.stdout,
            lambda seen: any(
                "Test Case '-[AvibeTests.DirectPathAppTests testStuckCase]' started." in line
                for line in seen
            ),
        )
        # Producer is STILL running (blocked on release_file), yet live safe progress and partial log are visible.
        assert proc.poll() is None, 'Producer exited before pre-exit visibility was checked'
        assert '[xctest] Testing started' in live_lines
        assert "[xctest] Test Suite 'Selected tests' started at 2026-12-28 04:28:41.883." in live_lines
        assert "[xctest] Test Case '-[AvibeTests.DirectPathAppTests testStuckCase]' started." in live_lines
        live_text = '\n'.join(live_lines)
        assert '::error::' not in live_text
        assert '##[add-mask]' not in live_text
        assert 'secret-token-value' not in live_text
        assert 'supersecret' not in live_text

        partial_bytes = log_path.read_bytes()
        assert b"Test Case '-[AvibeTests.DirectPathAppTests testStuckCase]' started.\n" in partial_bytes
        assert b"password=supersecret-raw-byte-\xff\n" in partial_bytes

        release_file.write_text('go', encoding='utf-8')
        remaining_out, err = proc.communicate(timeout=10)
        assert proc.returncode == code, err.decode('utf-8', errors='replace')
        final_bytes = log_path.read_bytes()
        expected = (
            b"Testing started\n"
            b"Test Suite 'Selected tests' started at 2026-12-28 04:28:41.883.\n"
            b"::error::must-not-interpret\n"
            b"##[add-mask]secret-token-value\n"
            b"password=supersecret-raw-byte-\xff\n"
            b"Test Case '-[AvibeTests.DirectPathAppTests testStuckCase]' started.\n"
            b"Test Case '-[AvibeTests.DirectPathAppTests testStuckCase]' passed (1.234 seconds).\n"
            b"** TEST EXECUTE SUCCEEDED **\n"
        )
        assert final_bytes == expected
        assert b"[xctest] Test Case '-[AvibeTests.DirectPathAppTests testStuckCase]' passed (1.234 seconds)." in remaining_out
    finally:
        release_file.write_text('go', encoding='utf-8')
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                stream.close()


@pytest.mark.skipif(os.name != 'posix', reason='Exercise POSIX signal cancellation and hard-kill partial logs')
@pytest.mark.parametrize('cancel_mode', ['sigterm_cooperative', 'sigterm_stubborn', 'sigint', 'sigkill'])
def test_run_logged_preserves_partial_log_on_graceful_cancel_and_hard_kill(tmp_path, cancel_mode):
    log_path = tmp_path / 'AvibeTests.log'
    pid_file = tmp_path / 'child.pid'
    producer = """
import os, pathlib, signal, sys, time
mode = sys.argv[1]
pid_file = pathlib.Path(sys.argv[2])
pid_file.write_text(str(os.getpid()), encoding='utf-8')
if mode == 'sigterm_cooperative':
    def on_term(_sig, _frame):
        sys.stdout.buffer.write(b"Test Case '-[AvibeTests.HangTests testStuck]' failed (0.500 seconds).\\n")
        sys.stdout.buffer.flush()
        sys.exit(65)
    signal.signal(signal.SIGTERM, on_term)
elif mode == 'sigterm_stubborn':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
sys.stdout.buffer.write(b"Testing started\\n")
sys.stdout.buffer.write(b"Test Case '-[AvibeTests.HangTests testStuck]' started.\\n")
sys.stdout.buffer.flush()
time.sleep(30)
"""
    driver = (
        "from ios.scripts.xctest_support import run_logged; "
        "from pathlib import Path; import os, sys; "
        "run_logged([sys.executable, '-c', sys.argv[2], sys.argv[3], sys.argv[4]], os.environ, Path(sys.argv[1]))"
    )
    proc = subprocess.Popen(
        [sys.executable, '-c', driver, str(log_path), producer, cancel_mode, str(pid_file)],
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    child_pid: int | None = None
    try:
        assert proc.stdout is not None
        live_lines = _read_lines_until(
            proc.stdout,
            lambda seen: any("Test Case '-[AvibeTests.HangTests testStuck]' started." in line for line in seen),
        )
        assert "[xctest] Test Case '-[AvibeTests.HangTests testStuck]' started." in live_lines
        assert proc.poll() is None
        child_pid = int(pid_file.read_text(encoding='utf-8').strip())

        if cancel_mode.startswith('sigterm'):
            proc.send_signal(signal.SIGTERM)
        elif cancel_mode == 'sigint':
            proc.send_signal(signal.SIGINT)
        else:
            proc.send_signal(signal.SIGKILL)

        out_tail, _ = proc.communicate(timeout=10)
        assert proc.returncode != 0
        if cancel_mode.startswith('sigterm'):
            assert proc.returncode == -signal.SIGTERM
            assert b'[xctest] interrupted before exit; partial log preserved' in out_tail
        elif cancel_mode == 'sigkill':
            assert proc.returncode == -signal.SIGKILL

        saved = log_path.read_bytes()
        assert b"Testing started\n" in saved
        assert b"Test Case '-[AvibeTests.HangTests testStuck]' started.\n" in saved
        if cancel_mode == 'sigterm_cooperative':
            assert b"Test Case '-[AvibeTests.HangTests testStuck]' failed (0.500 seconds).\n" in saved

        if cancel_mode != 'sigkill':
            # Graceful cancel must terminate and reap the child rather than leaving an orphan.
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                pytest.fail(f'Child pid {child_pid} still alive after {cancel_mode}')
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if child_pid is not None:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                stream.close()


@pytest.mark.skipif(os.name != 'posix', reason='Exercise POSIX closed and full console pipe isolation')
@pytest.mark.parametrize('console_mode', ['closed', 'full'])
@pytest.mark.parametrize('code', [0, 65, 1])
def test_run_logged_bounded_with_closed_and_full_console_and_exact_status(tmp_path, console_mode, code):
    path = tmp_path / 'execution.log'
    producer = (
        "import sys; "
        "sys.stdout.buffer.write(b\"Testing started\\nTest Case '-[AvibeTests.FooTests testBar]' started.\\n\" + b'Z' * 65536 + b'\\n'); "
        "sys.stdout.buffer.flush(); "
        f"sys.exit({code})"
    )
    driver = (
        "from ios.scripts.xctest_support import run_logged; from pathlib import Path; import os, sys; "
        "sys.exit(run_logged([sys.executable, '-c', sys.argv[2]], os.environ, Path(sys.argv[1])).returncode)"
    )
    reader, writer = os.pipe()
    try:
        if console_mode == 'closed':
            os.close(reader)
            reader = -1
        else:
            os.set_blocking(writer, False)
            with pytest.raises(BlockingIOError):
                while True:
                    os.write(writer, b'x' * 4096)
            with pytest.raises(BlockingIOError):
                while True:
                    os.write(writer, b'x')
            os.set_blocking(writer, True)

        started = time.monotonic()
        run = subprocess.run(
            [sys.executable, '-c', driver, str(path), producer],
            cwd=Path(__file__).resolve().parents[1],
            stdout=writer,
            stderr=subprocess.PIPE,
            timeout=10,
        )
        elapsed = time.monotonic() - started
        assert run.returncode == code, run.stderr
        assert elapsed < 8.0
        assert os.get_blocking(writer) is True
        expected = b"Testing started\nTest Case '-[AvibeTests.FooTests testBar]' started.\n" + b'Z' * 65536 + b'\n'
        assert path.read_bytes() == expected
    finally:
        os.close(writer)
        if reader >= 0:
            os.close(reader)


def test_format_live_xctest_progress_allowlist_and_sanitization(capsys):
    assert xctest_support.format_live_xctest_progress('Testing started') == '[xctest] Testing started'
    assert (
        xctest_support.format_live_xctest_progress(
            "Test Suite 'Selected tests' started at 2026-12-28 04:28:41.883."
        )
        == "[xctest] Test Suite 'Selected tests' started at 2026-12-28 04:28:41.883."
    )
    assert (
        xctest_support.format_live_xctest_progress(
            "Test Case '-[AvibeTests.DirectPathAppTests testFoo]' started."
        )
        == "[xctest] Test Case '-[AvibeTests.DirectPathAppTests testFoo]' started."
    )
    assert (
        xctest_support.format_live_xctest_progress(
            "Test Case '-[AvibeTests.DirectPathAppTests testFoo]' failed (125.730 seconds)."
        )
        == "[xctest] Test Case '-[AvibeTests.DirectPathAppTests testFoo]' failed (125.730 seconds)."
    )
    assert (
        xctest_support.format_live_xctest_progress(
            "Test case 'AvibeTests.DirectPathAppTests.testFoo()' passed on 'iPhone 18 Pro' (0.125 seconds)."
        )
        == "[xctest] Test Case 'AvibeTests.DirectPathAppTests.testFoo()' passed (0.125 seconds)."
    )
    assert (
        xctest_support.format_live_xctest_progress(
            'Restarting after unexpected exit, crash, or test timeout in AvibeTests.FooTests/testBar(); ::error::smuggled'
        )
        == '[xctest] Restarting after unexpected exit, crash, or test timeout in AvibeTests.FooTests/testBar()'
    )
    assert (
        xctest_support.format_live_xctest_progress('** TEST EXECUTE FAILED **')
        == '[xctest] ** TEST EXECUTE FAILED **'
    )

    # Arbitrary output, secrets, and workflow-command injection attempts are rejected.
    for rejected in (
        '::error::injected command',
        '##[add-mask]secret',
        "Test Case '-[AvibeTests.Foo testBar]' started. ::error::bad",
        "Test Suite '::error::bad' started at 2026-12-28 04:28:41.883.",
        'Restarting after unexpected exit, crash, or test timeout in ::error::evil',
        '2026-12-28 04:28:41.000+0000 Avibe[123:456] token=secret-value',
    ):
        assert xctest_support.format_live_xctest_progress(rejected) is None, rejected

    # Direct emit_live_progress neutralizes nested workflow-command delimiters, control chars, and bounds length <= 512B.
    capsys.readouterr()
    xctest_support.emit_live_progress(':::error::: ###[cmd]\x1b[31m\r\n' + 'x' * 700)
    emitted = capsys.readouterr().out
    assert emitted.endswith('\n')
    assert len(emitted.encode('ascii')) <= 512
    assert '::' not in emitted
    assert '##[' not in emitted
    assert '\x1b' not in emitted
    assert '\r' not in emitted


@pytest.mark.parametrize("mode, calls", [
    ("green", 1), ("stall", 2), ("normal assertion", 1), ("budget exhausted", 1),
    ("driver error", 1), ("unattributed file error", 1), ("suite mention", 1), ("early suite end", 1),
    ("truncated driver", 1), ("extra failure", 1), ("missing contract", 1), ("rerun skipped", 2),
    ("before method", 1), ("after method", 1), ("after suite", 1), ("after driver", 1),
    ("other running method", 1), ("wrong target assertion", 1), ("same method follow-on", 2),
    ("wrong bundle", 2), ("rerun red", 2), ("extra rerun case", 2),
])
def test_selected_execution_recovers_only_the_stalled_method(tmp_path, monkeypatch, capfd, mode, calls):
    case = "-[AvibeTests.PhoneTests testOnPhone]"
    log = f"""Test Case '{case}' started.
WebContent process (0x114121d80) took 30.805767 seconds to launch
T.swift:1: error: {case} : Asynchronous wait failed: Exceeded timeout
Test Case '{case}' failed (61 seconds).
Test Suite 'Selected tests' failed at 2026-11-27 15:50:19.310.
** TEST EXECUTE FAILED **
"""
    end = "Test Suite 'Selected tests' failed at 2026-11-27 15:50:19.310."
    follow_on = f"Fixture.swift:23: error: {case} : XCTAssertTrue failed"
    terminal = f"Test Case '{case}' failed (61 seconds)."
    if mode == "before method":
        log = follow_on + "\n" + log
    elif mode == "after method":
        log = log.replace(end, follow_on + "\n" + end)
    elif mode == "after suite":
        log = log.replace(end, end + "\n" + follow_on)
    elif mode == "after driver":
        log += follow_on + "\n"
    elif mode == "other running method":
        other = "-[AvibeTests.CommonTests testAlways]"
        log = log.replace(end, f"Test Case '{other}' started.\n{follow_on}\nTest Case '{other}' passed.\n{end}")
    elif mode in ("wrong target assertion", "same method follow-on"):
        if mode == "wrong target assertion":
            follow_on = follow_on.replace("AvibeTests.", "UnrelatedTests.")
        log = log.replace(terminal, follow_on + "\n" + terminal)
    if mode == "driver error":
        log += "xcodebuild: error: Failed to collect test diagnostics: the test host disconnected.\n"
    elif mode == "unattributed file error":
        log += "Fixture.swift:27: error: Could not finalize the test session.\n"
    elif mode == "suite mention":
        log = log.replace(end, f"App: waiting for {end} no result yet")
    elif mode == "early suite end":
        log = end + "\n" + log.replace(end, "")
    elif mode == "truncated driver":
        log = log.replace("** TEST EXECUTE FAILED **", "")
    if mode == "normal assertion":
        log = log.replace("Asynchronous wait failed: Exceeded timeout", "XCTAssertEqual failed")
    seen = []
    env = {"FIXTURE": "same"}
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))

    def first(cmd, env, path):
        assert env == {"FIXTURE": "same"} and cmd[-1] == "test-without-building"
        seen.append([s for s in cmd if s.startswith("-only-testing:")])
        path.write_bytes(log.encode())
        return subprocess.CompletedProcess(cmd, 0 if mode == "green" else 65)

    def run(cmd, *, env, check):
        assert env == {"FIXTURE": "same"} and cmd[-1] == "test-without-building"
        seen.append([s for s in cmd if s.startswith("-only-testing:")])
        assert check
        if mode == "rerun red":
            raise subprocess.CalledProcessError(65, cmd)

    def receipt(cmd):
        if cmd[-1] == str(tmp_path / f"{TARGET}.xcresult"):
            outcomes = {PHONE: "Passed" if mode == "green" else "Failed", COMMON: "Passed"}
            if mode == "extra failure":
                outcomes[OPTIONAL] = "Failed"
            if mode == "missing contract":
                del outcomes[COMMON]
            return json.dumps(tree(outcomes))
        assert cmd[-1] == str(tmp_path / f"{TARGET}Rerun1.xcresult")
        outcomes = {PHONE: "Skipped" if mode == "rerun skipped" else "Passed"}
        if mode == "extra rerun case":
            outcomes[COMMON] = "Passed"
        return json.dumps(tree(outcomes, "OtherTests" if mode == "wrong bundle" else TARGET))

    monkeypatch.setattr(native, "run_logged", first)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "check_output", receipt)
    args = (["xcodebuild"], TARGET, [TARGET], {COMMON, PHONE}, [], env, tmp_path, 0 if mode == "budget exhausted" else 3)
    if mode in ("green", "stall", "same method follow-on"):
        assert execute_tests(*args) == calls - 1
    else:
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            execute_tests(*args)
    assert seen == [["-only-testing:" + TARGET], ["-only-testing:" + PHONE]][:calls]
    assert (tmp_path / "ios-simulator-stall.txt").exists() == (calls == 2)
    assert ("::warning title=Simulator stall::" in capfd.readouterr().out) == (calls == 2)


@pytest.fixture
def fixture_project(tmp_path, monkeypatch):
    # Fixed regression graph from the #4397 shape, not a policy about which
    # files must remain members in the project's next revision.
    monkeypatch.chdir(tmp_path)
    project = {'rootObject': 'root', 'objects': {
        'root': {'isa': 'PBXProject', 'targets': ['target'], 'mainGroup': 'main'},
        'target': {'isa': 'PBXNativeTarget', 'name': native.FIXTURE, 'buildPhases': ['phase']},
        'phase': {'isa': 'PBXSourcesBuildPhase', 'files': ['a', 'b']},
        'a': {'isa': 'PBXBuildFile', 'fileRef': 'bridge'}, 'b': {'isa': 'PBXBuildFile', 'fileRef': 'app'},
        'main': {'isa': 'PBXGroup', 'children': ['group'], 'sourceTree': '<group>'},
        'group': {'isa': 'PBXGroup', 'path': 'Avibe', 'children': ['bridge'], 'sourceTree': '<group>'},
        'bridge': {'isa': 'PBXFileReference', 'sourceTree': '<group>', 'path': 'NativeBridge.swift'},
        'app': {'isa': 'PBXFileReference', 'sourceTree': 'SOURCE_ROOT', 'path': 'AvibeSheetFixture/SheetFixtureApp.swift'},
    }}
    for name in ('ios/Avibe/NativeBridge.swift', 'ios/AvibeSheetFixture/SheetFixtureApp.swift'):
        path = tmp_path / name
        path.parent.mkdir(parents=True)
        path.touch()
    monkeypatch.setattr(subprocess, 'check_output', lambda *_: json.dumps(project).encode())
    return project


@pytest.mark.parametrize(('paths', 'fixture_builds', 'fixture_runs'), [
    (['ios/Avibe/NativeBridge.swift'], 1, 0),  # Shared app source, not under the fixture directory (#4397).
    (['ios/AvibeSheetFixture/SheetFixtureApp.swift', 'ios/Moved.swift'], 1, 0),  # Deleted/renamed old side.
    (['ios/Avibe/AppModel.swift', 'ios/Other/NativeBridge.swift'], 0, 0),
    ([native.PROJECT], 1, 0),  # Removed/retargeted membership is not in the new graph.
    (['ios/Avibe/NativeBridge.swift', 'ios/AvibeSheetFixtureTests/SomeTest.swift'], 1, 1),
])
def test_native_fixture_build_vs_execution(monkeypatch, tmp_path, fixture_project, paths, fixture_builds, fixture_runs):
    for key in ('SIMULATOR_ID', 'NATIVE_PATH_RECEIPT', 'RUNNER_TEMP', 'GITHUB_STEP_SUMMARY'):
        monkeypatch.setenv(key, str(tmp_path / key))
    target = 'AvibeSheetFixtureTests'
    changes = {target: [object()]} if fixture_runs else {}
    monkeypatch.setattr(native, 'verified_merge_paths', lambda *_: ('base', paths))
    monkeypatch.setattr(native, 'changed_sources', lambda *_: changes)
    commands, enumerated, executed = [], [], []
    def run(cmd, **kwargs):
        commands.append(cmd)
        assert kwargs['check']

    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(native, 'verify_membership', lambda *_: None)
    monkeypatch.setattr(native, 'enumerate_tests', lambda _, t, __: (enumerated.append(t), set()))
    monkeypatch.setattr(native, 'selection', lambda *_: (['selected'], set()))
    monkeypatch.setattr(native, 'execute_tests', lambda _, t, *args: executed.append(t) or 0)
    native.main()
    assert [cmd[cmd.index('-scheme') + 1] for cmd in commands if cmd[-1] == 'build-for-testing'] == (
        ['Avibe'] + ['AvibeSheetFixture'] * fixture_builds
    )
    assert enumerated == executed == ['AvibeTests'] + [target] * fixture_runs


def test_fixture_members_resolve_under_ios_and_route_without_pr_simulator(monkeypatch):
    """Static Linux+Darwin check: AvibeSheetFixture sources stay under ios/ and route to Linux floor, not ios-shell.

    The legacy ``ios-app`` PR simulator proof was intentionally retired in #4788
    (covered by ``tests/test_ci_scope.py::test_ios_paths_use_linux_floor_and_manifest_guard_without_pr_simulator``
    and ``tests/test_ci_pipeline.py::test_ios_gate_builds_the_mobile_bundle_before_building_app_schemes``).
    Non-iOS proof boundaries in ``scripts/ci_targeted_paths.py`` remain intact.
    """
    from scripts.ci_docs_only import Scope, narrative_path
    from scripts.ci_fast_pr import LINUX, selected
    from scripts.ci_targeted_paths import BOUNDARIES, matched_proofs

    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.chdir(repo_root)
    project = native.parse_openstep_plist((repo_root / native.PROJECT).read_text(encoding='utf-8'))
    members = native.fixture_members(project)
    assert members, 'AvibeSheetFixture must declare explicit Compile Sources'
    if sys.platform == 'darwin':
        assert native.read_fixture_members() == members

    assert 'ios-app' not in BOUNDARIES
    expected_non_ios_boundaries = {
        'engine-wire', 'engine-publication', 'admission', 'manifest-guard',
        'vault-policy', 'vault-window-macos', 'sign-context', 'sign-macos', 'sign-windows',
        'updater-ui', 'updater-native', 'upgrade-runtime', 'install-posix', 'install-windows',
        'migration',
    }
    assert expected_non_ios_boundaries <= set(BOUNDARIES)
    for boundary in expected_non_ios_boundaries:
        assert BOUNDARIES[boundary], boundary

    for path in sorted(members):
        assert path.startswith('ios/'), f'Unexpected fixture source outside ios/: {path}'
        assert not narrative_path(path), path
        assert 'ios-app' not in matched_proofs(path), path
        sc = Scope(
            docs_only=False,
            routable=True,
            browser='skip',
            platform='skip',
            windows_control_ipc='skip',
            reason='fixture member check',
            browser_reason='',
            platform_reason='',
            paths=(path,),
            verified_paths=(path,),
        )
        _, jobs = selected(sc)
        assert 'unit-test-shards' in jobs and jobs <= LINUX, (path, jobs)
        assert 'ios-shell' not in jobs, (path, jobs)


def test_unreadable_fixture_project_builds_instead_of_skipping(monkeypatch):
    monkeypatch.setattr(subprocess, 'check_output', lambda *_: b'{}')
    assert native.needs_fixture_build(['ios/Avibe/AppModel.swift'])


def test_only_required_identities_must_pass_from_the_right_bundle():
    statuses = dict.fromkeys(ALL, "Passed")
    statuses[OPTIONAL] = "Skipped"
    verify(tree(statuses), TARGET, CONTRACTS)
    with pytest.raises(ValueError):
        verify(tree(statuses), TARGET, CONTRACTS | {OPTIONAL})
    with pytest.raises(ValueError):
        verify(tree(statuses, "UnrelatedTests"), TARGET, CONTRACTS)
    forged = tree(dict.fromkeys(CONTRACTS, "Passed"))
    forged["testNodes"][0]["children"].append({"nodeType": "Failure Message", "name": PHONE, "result": "Passed"})
    with pytest.raises(ValueError):
        verify(forged, TARGET, CONTRACTS | {PHONE})


def test_disabled_touched_method_is_not_passing_evidence(tmp_path):
    config = {
        "enabledTests": [{"identifier": s + "()"} for s in ALL - {PHONE}],
        "disabledTests": [{"identifier": PHONE + "()"}],
    }
    enabled, disabled = enumeration({"errors": [], "values": [config]}, TARGET)
    with pytest.raises(ValueError, match="unavailable"):
        selection(TARGET, [(Owners({"PhoneTests"}), True, tmp_path / "Phone.swift")], enabled, disabled)
    with pytest.raises(ValueError):
        enumeration({"errors": ["failed"], "values": [config]}, TARGET)


def test_wire_fixture_change_selects_and_requires_only_its_three_classes(tmp_path):
    wire_classes = {
        "AvibeTests/DeviceChannelWireContractTests",
        "AvibeTests/DeviceLinkTests",
        "AvibeTests/DeviceRequestPushTests",
    }
    wire_members = {
        "AvibeTests/DeviceChannelWireContractTests/testEveryFixtureHasAnExpectation",
        "AvibeTests/DeviceChannelWireContractTests/testTheRedeemReplyIsAnOpaqueStringEpochOnTheRedeemRoute",
        "AvibeTests/DeviceLinkTests/testTheRecordedRedeemReplyInstallsTheLinkWithItsOpaqueEpoch",
        "AvibeTests/DeviceLinkTests/testDefiniteRefusalsMapToReasonsAndDropTheCandidate",
        "AvibeTests/DeviceRequestPushTests/testTheProducersOwnPayloadsRender",
    }
    catalog = ALL | wire_members
    fixture_path = "tests/fixtures/device_channel_wire/redeem.json"

    assert not changed_sources([fixture_path], tmp_path, "HEAD")
    selectors, required = selection(TARGET, [], catalog, set(), [fixture_path])
    assert selectors == sorted(CONTRACTS | wire_classes)
    assert TARGET not in selectors
    assert required == CONTRACTS | wire_members
    for absent in wire_members:
        with pytest.raises(ValueError):
            verify(tree(dict.fromkeys(required - {absent}, "Passed")), TARGET, required)

    # Other target is unchanged by AvibeTests resource fixtures.
    fix = "AvibeSheetFixtureTests/HoldTouchUITests/testTouch"
    assert selection("AvibeSheetFixtureTests", [], {fix}, set(), [fixture_path]) == ([], set())

    # PRs not touching the fixture folder stay unchanged.
    for unrelated in (
        (),
        ("ios/Avibe/App.swift",),
        ("tests/fixtures/device_channel_wire_extra/redeem.json",),
        ("tests/fixtures/device_channel_wire.json",),
    ):
        assert selection(TARGET, [], catalog, set(), unrelated) == (sorted(CONTRACTS), CONTRACTS)

    # Every required wire-contract class must enumerate at least one enabled member.
    for cls in sorted(wire_classes):
        without_class = {m for m in catalog if not m.startswith(cls + "/")}
        with pytest.raises(ValueError, match="unavailable"):
            selection(TARGET, [], without_class, set(), [fixture_path])
    disabled_member = "AvibeTests/DeviceLinkTests/testDefiniteRefusalsMapToReasonsAndDropTheCandidate"
    with pytest.raises(ValueError, match="unavailable"):
        selection(TARGET, [], catalog - {disabled_member}, {disabled_member}, [fixture_path])


def test_main_forwards_verified_paths_for_wire_fixture_only_pr(monkeypatch, tmp_path, fixture_project):
    for key in ("SIMULATOR_ID", "NATIVE_PATH_RECEIPT", "RUNNER_TEMP", "GITHUB_STEP_SUMMARY"):
        monkeypatch.setenv(key, str(tmp_path / key))
    wire_classes = {
        "AvibeTests/DeviceChannelWireContractTests",
        "AvibeTests/DeviceLinkTests",
        "AvibeTests/DeviceRequestPushTests",
    }
    wire_members = {
        "AvibeTests/DeviceChannelWireContractTests/testEveryFixtureHasAnExpectation",
        "AvibeTests/DeviceLinkTests/testTheRecordedRedeemReplyInstallsTheLinkWithItsOpaqueEpoch",
        "AvibeTests/DeviceRequestPushTests/testTheProducersOwnPayloadsRender",
    }
    catalog = ALL | wire_members
    builds, runs = [], []

    def run(cmd, **kwargs):
        builds.append(cmd)
        assert kwargs["check"]

    monkeypatch.setattr(native, "verified_merge_paths", lambda *_: ("base", ("tests/fixtures/device_channel_wire/redeem.json",)))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(native, "enumerate_tests", lambda *_: (catalog, set()))
    monkeypatch.setattr(
        native,
        "execute_tests",
        lambda _common, target, selectors, required, *_args: runs.append((target, selectors, required)) or 0,
    )
    native.main()

    assert [cmd[cmd.index("-scheme") + 1] for cmd in builds if cmd[-1] == "build-for-testing"] == ["Avibe"]
    assert runs == [(TARGET, sorted(CONTRACTS | wire_classes), CONTRACTS | wire_members)]
