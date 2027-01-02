"""Pure XCTest catalog, execution, and xcresult helpers shared by iOS gates."""

from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

from ios.scripts.show_home_fixture import show_home_env
from ios.scripts.trust_question_fixture import trust_trial_env
from ios.scripts.voice_route_probe_fixture import voice_route_probe_env

SCHEMES = {"AvibeTests": "Avibe", "AvibeSheetFixtureTests": "AvibeSheetFixture"}
MASTER_INTEROP = "AvibeTests/DirectIrohInteropTests"


@contextmanager
def fixture_env(required, env, temp):
    with show_home_env(required, env, temp) as home_env:
        with voice_route_probe_env(required, home_env, temp) as probe_env:
            with sharing_fixture_env(required, probe_env, temp) as child_env:
                with trust_trial_env(required, child_env, temp) as trial_env:
                    yield trial_env


@contextmanager
def sharing_fixture_env(required, env, temp):
    child_env = dict(env)
    if any(s.startswith("AvibeTests/NativeScreenCaptureTests/") for s in required):
        child_env["TEST_RUNNER_AVIBE_NATIVE_CAPTURES"] = "1"
    if not any(s.startswith("AvibeTests/ShowShareForegroundTests/") for s in required):
        yield child_env
        return
    # The repository fixture owns two disposable loopback listeners. Wait for its
    # own readiness record, not a fixed port or a process-wide environment value.
    with tempfile.TemporaryDirectory(dir=temp) as directory:
        report = Path(directory) / "ready.json"
        proc = subprocess.Popen(["node", "ios/scripts/show_share_foreground.mjs", "--report-file", str(report)])
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    ready = json.loads(report.read_text())
                except (FileNotFoundError, json.JSONDecodeError):
                    time.sleep(0.1)
                    continue
                if ready.get("pid") != proc.pid or not re.fullmatch(
                    r"http://127\.0\.0\.1:[1-9]\d{0,4}", ready.get("url", "")
                ):
                    raise ValueError("Invalid Show foreground fixture readiness")
                child_env["TEST_RUNNER_AVIBE_I1_FOREGROUND_ORIGIN"] = ready["url"]
                break
            else:
                raise RuntimeError("Show foreground fixture did not become ready")
            yield child_env
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def enumeration(report, target):
    if report.get("errors") != [] or len(report.get("values", [])) != 1:
        raise ValueError("Invalid XCTest enumeration")
    (config,) = report["values"]

    def ids(key):
        result = set()
        for row in config[key]:
            identifier = row["identifier"].removesuffix("()")
            if identifier.split("/")[0] != target or len(identifier.split("/")) != 3:
                raise ValueError(f"Unexpected {target} test identity: {identifier}")
            if identifier in result:
                raise ValueError(f"Duplicate enumerated XCTest: {identifier}")
            result.add(identifier)
        return result

    enabled, disabled = ids("enabledTests"), ids("disabledTests")
    if not enabled or enabled & disabled:
        raise ValueError(f"Missing or ambiguous enumeration for {target}")
    return enabled, disabled


# Only diagnostics from this enumeration process (or its own errors array),
# never test identifiers, earlier build output or later execution failures.
ENUM_HOST_DEATH = re.compile(
    r"Mach error -308 - \(ipc/mig\) server died|"
    r"\b(?:test runner(?: process)?|test host(?: process)?) (?:crashed|died|exited unexpectedly)\b|"
    r"\blost connection to (?:the )?test (?:runner|host)\b",
    re.I,
)


# Match explicit fatal records, not words like "Finished with error" in the
# launch report above. Apply the same cause policy to these and catalog.errors.
ENUM_FATAL_LINE = re.compile(r"^\s*(?:xcodebuild:\s*)?(?:fatal\s+)?error:\s*(.*)$", re.I)


def enumerate_tests(common, target, temp):
    for attempt in (1, 2):
        with tempfile.TemporaryDirectory(dir=temp) as directory:
            catalog = Path(directory) / "catalog.json"
            cmd = [
                *common,
                "test-without-building",
                "-enumerate-tests",
                "-test-enumeration-style",
                "flat",
                "-test-enumeration-format",
                "json",
                "-test-enumeration-output-path",
                str(catalog),
            ]
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
            print(proc.stdout, end="", flush=True)
            # A catalog with entries must stand on its own. Never turn an
            # identity/schema/configuration failure into an infrastructure retry.
            report = json.loads(catalog.read_text()) if catalog.is_file() else None
            errors = report.get("errors") if isinstance(report, dict) else None
            if errors:
                print(
                    f"{target} enumeration attempt {attempt}: catalog errors: {json.dumps(errors)[:1200]}", flush=True
                )
            if catalog.is_file() and not (isinstance(report, dict) and isinstance(errors, list)):
                raise ValueError(f"{target} enumeration attempt {attempt}: malformed catalog")
            values = report.get("values", []) if report is not None else []
            if values != []:
                result = enumeration(report, target)
                proc.check_returncode()
                return result

            # No catalog, or explicitly no values: only known discovery errors
            # are compatible with a host crash. A separate error vetoes recovery.
            diagnostic = proc.stdout
            fatal_messages = [match[1] for line in proc.stdout.splitlines() if (match := ENUM_FATAL_LINE.match(line))]
            for error in [*(errors or []), *fatal_messages]:
                if not isinstance(error, str) or not (
                    ENUM_HOST_DEATH.fullmatch(error.strip().rstrip(".")) or error == "Unable to enumerate"
                ):
                    raise ValueError(
                        f"{target} enumeration attempt {attempt}: independent or unknown fatal diagnostic: {str(error)[:300]}"
                    )
                diagnostic += "\n" + error
            signature = ENUM_HOST_DEATH.search(diagnostic)
            if attempt == 2 or not signature:
                proc.check_returncode()
                raise ValueError(f"{target} enumeration attempt {attempt}: no valid catalog")
            note = f'{target}: enumeration host failure ({signature[0]}); retrying enumeration once before tests.'
            print(note, flush=True)
            with (temp / 'native-enumeration-retry.txt').open('a') as evidence:
                print(note, file=evidence)


def verify_assigned(outcomes, assigned, required, stalled):
    """Classify terminal receipts for a shard, or for both shards of a target.

    A zero-exit driver may report an incidental skip or expected failure. The
    exit-65 stall policy admits only Passed/Skipped beside nominated failures;
    required (including isolated retries) must pass unless awaiting recovery.
    None of these non-passing outcomes is positive evidence.
    """
    if outcomes.keys() != assigned or not (required | stalled) <= assigned:
        raise ValueError('Result and assigned methods differ')
    for method, result in outcomes.items():
        if method in stalled:
            allowed = ('Failed',)
        elif method in required:
            allowed = ('Passed',)
        elif stalled:
            allowed = ('Passed', 'Skipped')
        else:
            allowed = ('Passed', 'Skipped', 'Expected Failure')
        if result not in allowed:
            raise ValueError(f'{method}: {result!r} not allowed; expected {allowed}')


def verify(report, target, required, *, stalled=frozenset(), isolated=False, assigned=None):
    """Target, test identity and outcome must all come from the same result bundle."""
    cases = defaultdict(list)

    def visit(node, bundle=None):
        kind = node["nodeType"]
        if kind in ("Unit test bundle", "UI test bundle"):
            bundle = node["name"]
        if kind == "Test Case" and (isolated or stalled or assigned is not None) and bundle != target:
            raise ValueError(f"Unexpected XCTest bundle: {bundle}")
        if kind == "Test Case" and bundle == target:
            identifier = node["nodeIdentifier"].removesuffix("()")
            cases[f"{target}/{identifier}"].append(node.get("result"))
        for child in node.get("children", []):
            visit(child, bundle)

    for node in report["testNodes"]:
        visit(node)
    if assigned is not None or isolated:
        if any(len(results) != 1 for results in cases.values()):
            raise ValueError('Duplicate XCTest receipt')
        outcomes = {method: results[0] for method, results in cases.items()}
        verify_assigned(outcomes, required if isolated else assigned, required, stalled)
        return outcomes
    # The unsharded selector still relies on xcodebuild's overall exit status
    # and checks its named contracts. It has no exact assignment inventory.
    if stalled:
        # A log can nominate a retry, never excuse an absent receipt or a
        # second failure. Broad selections can include unrelated opt-in skips.
        other = {s for s, outcomes in cases.items() if outcomes not in (["Passed"], ["Skipped"])}
        if other != stalled or any(cases[s] != ["Failed"] for s in stalled):
            raise ValueError(f"xcresult failures do not match the simulator stall: {sorted(other)}")
    elif not any("Passed" in results for results in cases.values()):
        raise ValueError(f"No passing {target} cases in xcresult")
    missing = sorted(s for s in required - stalled if cases.get(s) != ["Passed"])
    if missing:
        raise ValueError(f"Missing, skipped, duplicate or failed required XCTest: {missing}")
    return {method: results[0] for method, results in cases.items() if len(results) == 1}


_LIVE_PROGRESS_MAX_LINE_BYTES = 4096
_LIVE_CONSOLE_MAX_BYTES = 500  # Strictly below POSIX PIPE_BUF (512) for nonblocking pipe writes.
_CANCEL_DRAIN_TIMEOUT_S = 1.5
_CANCEL_KILL_WAIT_S = 1.0
_CONTROL_CHARS_RE = re.compile(r'[\x00-\x1f\x7f-\x9f]')

_XCTEST_TESTING_STARTED_RE = re.compile(r'^\s*Testing started\s*$', re.ASCII)
_XCTEST_SUITE_RE = re.compile(
    r"^\s*Test Suite '(?P<suite>[A-Za-z0-9_. -]{1,200})' "
    r'(?P<event>started|passed|failed) '
    r'at (?P<stamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?)\.\s*$',
    re.ASCII,
)
_XCTEST_CASE_RE = re.compile(
    r"^\s*Test [Cc]ase '-\[(?P<cls>[A-Za-z0-9_]{1,128}(?:\.[A-Za-z0-9_]{1,128})?) "
    r"(?P<method>[A-Za-z0-9_]{1,512})\]' "
    r'(?P<event>started|passed|failed|skipped|expected failure)'
    r'(?: \((?P<duration>\d+(?:\.\d+)?) seconds\))?\.?\s*$',
    re.ASCII,
)
_XCTEST_SWIFT_CASE_RE = re.compile(
    r"^\s*Test [Cc]ase '(?P<ident>[A-Za-z0-9_]{1,128}(?:\.[A-Za-z0-9_]{1,128}){1,2}\(\))' "
    r'(?P<event>started|passed|failed|skipped|expected failure)'
    r"(?: on '[A-Za-z0-9_. -]{1,128}')?"
    r'(?: \((?P<duration>\d+(?:\.\d+)?) seconds\))?\.?\s*$',
    re.ASCII,
)
_XCTEST_RESTART_RE = re.compile(
    r'^\s*Restarting after unexpected exit, crash, or test timeout'
    r'(?: in (?P<subject>[A-Za-z0-9_./() -]{1,256}))?\.?(?:;.*)?\s*$',
    re.ASCII,
)
_XCTEST_BANNER_RE = re.compile(
    r'^\s*\*\* (?P<banner>TEST(?: EXECUTE)? (?:SUCCEEDED|FAILED)) \*\*\s*$',
    re.ASCII,
)


def format_live_xctest_progress(line: str) -> str | None:
    """Return a safe, closed-alphabet live progress line for an XCTest milestone, else None."""
    if _XCTEST_TESTING_STARTED_RE.fullmatch(line):
        return '[xctest] Testing started'
    if match := _XCTEST_SUITE_RE.fullmatch(line):
        return f"[xctest] Test Suite '{match['suite']}' {match['event']} at {match['stamp']}."
    if match := _XCTEST_CASE_RE.fullmatch(line):
        duration = f" ({match['duration']} seconds)" if match['duration'] else ''
        return f"[xctest] Test Case '-[{match['cls']} {match['method']}]' {match['event']}{duration}."
    if match := _XCTEST_SWIFT_CASE_RE.fullmatch(line):
        duration = f" ({match['duration']} seconds)" if match['duration'] else ''
        return f"[xctest] Test Case '{match['ident']}' {match['event']}{duration}."
    if match := _XCTEST_RESTART_RE.fullmatch(line):
        subject = f" in {match['subject']}" if match['subject'] else ''
        return f'[xctest] Restarting after unexpected exit, crash, or test timeout{subject}'
    if match := _XCTEST_BANNER_RE.fullmatch(line):
        return f"[xctest] ** {match['banner']} **"
    return None


class _LiveConsoleWriter:
    """Best-effort, bounded, non-blocking live progress writer to stdout.

    Never raises, never mutates O_NONBLOCK on inherited descriptors, and never
    blocks or delays log persistence when stdout is slow, full, or closed.
    """

    def __init__(self) -> None:
        self._broken = False

    def write_line(self, line: str) -> None:
        if self._broken:
            return
        cleaned = _CONTROL_CHARS_RE.sub(' ', line)
        while '::' in cleaned:
            cleaned = cleaned.replace('::', ': :')
        while '##[' in cleaned:
            cleaned = cleaned.replace('##[', '# #[')
        ascii_line = cleaned.encode('ascii', errors='replace').decode('ascii')
        if len(ascii_line) > _LIVE_CONSOLE_MAX_BYTES:
            ascii_line = ascii_line[: _LIVE_CONSOLE_MAX_BYTES - 3] + '...'
        payload = (ascii_line + '\n').encode('ascii')

        stream = sys.stdout
        if stream is None:
            self._broken = True
            return
        try:
            fd = stream.fileno()
        except (AttributeError, OSError, ValueError):
            try:
                stream.write(ascii_line + '\n')
                stream.flush()
            except (AttributeError, OSError, ValueError):
                self._broken = True
            return

        if os.name == 'posix':
            try:
                st = os.fstat(fd)
            except OSError:
                self._broken = True
                return
            mode = st.st_mode
            if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode):
                if hasattr(select, 'poll'):
                    poller = select.poll()
                    poller.register(fd, select.POLLOUT)
                    try:
                        events = poller.poll(0)
                    except OSError:
                        self._broken = True
                        return
                    if not events:
                        return  # Pipe/socket is full: drop live line without blocking.
                    mask = events[0][1]
                    if mask & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
                        self._broken = True
                        return
                    if not (mask & select.POLLOUT):
                        return
                elif fd < 1024:
                    try:
                        _, writable, _ = select.select([], [fd], [], 0)
                    except (OSError, ValueError):
                        self._broken = True
                        return
                    if not writable:
                        return
                else:
                    return
                try:
                    os.write(fd, payload)
                except OSError:
                    self._broken = True
                return
            if stat.S_ISCHR(mode):
                if fd >= 1024:
                    return
                try:
                    _, writable, _ = select.select([], [fd], [], 0)
                except (OSError, ValueError):
                    self._broken = True
                    return
                if not writable:
                    return

        view = memoryview(payload)
        try:
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    self._broken = True
                    return
                view = view[written:]
        except OSError:
            self._broken = True


def emit_live_progress(line: str) -> None:
    """Emit one safe, bounded, non-blocking live progress line to stdout."""
    _LiveConsoleWriter().write_line(line)


class _LineProgressScanner:
    """Incremental, bounded-memory scanner for safe XCTest progress lines."""

    def __init__(self, writer: _LiveConsoleWriter) -> None:
        self._writer = writer
        self._buf = bytearray()
        self._overflow = False

    def feed(self, chunk: bytes) -> None:
        start = 0
        chunk_len = len(chunk)
        while start < chunk_len:
            nl = chunk.find(b'\n', start)
            if nl == -1:
                if not self._overflow:
                    remaining = _LIVE_PROGRESS_MAX_LINE_BYTES - len(self._buf)
                    piece = chunk[start:]
                    if len(piece) > remaining:
                        self._buf.clear()
                        self._overflow = True
                    else:
                        self._buf.extend(piece)
                return
            if self._overflow:
                self._overflow = False
            else:
                piece = chunk[start:nl]
                if len(self._buf) + len(piece) <= _LIVE_PROGRESS_MAX_LINE_BYTES:
                    self._buf.extend(piece)
                    self._emit_buffer()
                self._buf.clear()
            start = nl + 1

    def finish(self) -> None:
        if self._buf and not self._overflow:
            self._emit_buffer()
        self._buf.clear()
        self._overflow = False

    def _emit_buffer(self) -> None:
        line = self._buf.decode('utf-8', errors='replace').rstrip('\r')
        progress = format_live_xctest_progress(line)
        if progress is not None:
            self._writer.write_line(progress)


class _CancelledBySignal(BaseException):
    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f'Interrupted by signal {signum}')


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, 'short write to log file')
        view = view[written:]


def _drain_child_output_bounded(output, log_fd: int, scanner: _LineProgressScanner, deadline: float) -> None:
    """Drain remaining child stdout bytes up to deadline without blocking past it."""
    if output is None or output.closed:
        return
    try:
        fd = output.fileno()
    except (AttributeError, OSError, ValueError):
        return
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if os.name == 'posix' and hasattr(select, 'poll'):
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            try:
                events = poller.poll(max(1, int(min(remaining, 0.1) * 1000)))
            except (InterruptedError, OSError):
                break
            if not events:
                continue
        else:
            try:
                readable, _, _ = select.select([fd], [], [], min(remaining, 0.1))
            except (InterruptedError, OSError, ValueError):
                break
            if not readable:
                continue
        try:
            chunk = os.read(fd, 16384)
        except (InterruptedError, OSError):
            break
        if not chunk:
            break
        try:
            _write_all(log_fd, chunk)
        except OSError:
            break
        scanner.feed(chunk)


def run_logged(command, env, log):
    """Persist the entire stream promptly and emit safe live XCTest progress.

    Reads unbuffered pipe chunks and writes each chunk directly to ``log``
    (``buffering=0``) so partial logs survive cancellation (including abrupt
    ``SIGKILL``, for bytes already flushed by the child and read before
    termination). On graceful cancellation (``SIGINT``/``SIGTERM``), terminates
    the child, drains output within a short bound, fsyncs ``log``, and
    preserves signal exit semantics. Hard kills (``SIGKILL`` or abrupt runner
    death) bypass Python cleanup, cannot recover bytes still buffered inside
    the child or unread in the pipe, cannot run ``fsync``, and may leave
    ``.xcresult`` incomplete.
    """
    console = _LiveConsoleWriter()
    scanner = _LineProgressScanner(console)
    prev_sigterm = None
    installed_sigterm = False
    cancelled_sig: int | None = None

    def _on_sigterm(signum, _frame):
        raise _CancelledBySignal(signum)

    saved = log.open('wb', buffering=0)
    log_fd = saved.fileno()
    child = None
    try:
        if (
            hasattr(signal, 'SIGTERM')
            and threading.current_thread() is threading.main_thread()
        ):
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            if prev_sigterm != signal.SIG_IGN:
                signal.signal(signal.SIGTERM, _on_sigterm)
                installed_sigterm = True

        child = subprocess.Popen(
            command,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        output = child.stdout
        assert output is not None
        while True:
            chunk = output.read(16384)
            if not chunk:
                break
            _write_all(log_fd, chunk)
            scanner.feed(chunk)
        scanner.finish()
        output.close()
        code = child.wait()
        os.fsync(log_fd)
    except BaseException as exc:
        if installed_sigterm:
            signal.signal(signal.SIGTERM, prev_sigterm)
            installed_sigterm = False
        is_cancel = isinstance(exc, (_CancelledBySignal, KeyboardInterrupt))
        if isinstance(exc, _CancelledBySignal):
            cancelled_sig = exc.signum
        if child is not None:
            output = child.stdout
            if child.poll() is None:
                try:
                    child.terminate()
                except OSError:
                    pass
            if is_cancel and output is not None and not output.closed:
                _drain_child_output_bounded(
                    output, log_fd, scanner, time.monotonic() + _CANCEL_DRAIN_TIMEOUT_S,
                )
            if child.poll() is None:
                try:
                    child.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    try:
                        child.kill()
                    except OSError:
                        pass
                    try:
                        child.wait(timeout=_CANCEL_KILL_WAIT_S)
                    except subprocess.TimeoutExpired:
                        pass
            if output is not None and not output.closed:
                output.close()
        if is_cancel:
            scanner.finish()
            console.write_line('[xctest] interrupted before exit; partial log preserved')
            try:
                os.fsync(log_fd)
            except OSError:
                pass
        saved.close()
        if cancelled_sig is not None:
            if callable(prev_sigterm):
                prev_sigterm(cancelled_sig, None)
            elif prev_sigterm == signal.SIG_DFL:
                os.kill(os.getpid(), cancelled_sig)
            raise SystemExit(128 + cancelled_sig) from None
        raise
    else:
        saved.close()
    finally:
        if installed_sigterm:
            signal.signal(signal.SIGTERM, prev_sigterm)

    # Only replay after the producer and evidence file are finished. The native
    # runner is POSIX. A slow or closed Actions console must not delay the
    # verdict indefinitely, nor be mistaken for a failed write to the log.
    if os.name == 'posix':
        with log.open('rb') as source:
            try:
                subprocess.run(['cat'], stdin=source, timeout=2, check=False)
            except subprocess.TimeoutExpired:
                pass
    return subprocess.CompletedProcess(command, code)
