"""Contract checks for shared device test timing, R6 budget-exhaustion, reaping, and lock diagnostics."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from tests.fixtures.device_test_helpers import (
    BUDGET_EXHAUSTION_TOLERANCE_SECONDS,
    RUNNER_SCHEDULING_MARGIN_SECONDS,
    BoundaryMeasurement,
    format_private_lock_diagnostics,
    is_sqlite_locked_error,
    measure_device_boundary,
    reap_child,
    start_until_ready,
)
from vibe import device_cutover_handoff as handoff
from vibe.device_storage_state import READY, WAITING


def test_reap_child_handles_eof_sigterm_and_sigkill():
    eof_proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; print('up', flush=True); sys.stdin.readline()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert eof_proc.stdout is not None and eof_proc.stdout.readline().strip() == "up"
    assert reap_child(eof_proc, grace=2.0, kill_wait=5.0) == 0
    assert eof_proc.poll() == 0
    assert eof_proc.stdin is not None and eof_proc.stdin.closed
    assert eof_proc.stdout.closed

    stubborn = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('armed', flush=True); time.sleep(60)",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert stubborn.stdout is not None and stubborn.stdout.readline().strip() == "armed"
    code = reap_child(stubborn, close_stdin=False, grace=0.2, kill_wait=5.0)
    assert code is not None and stubborn.poll() is not None
    assert stubborn.stdin is not None and stubborn.stdin.closed
    assert stubborn.stdout.closed


def test_measure_device_boundary_separates_boundary_from_outer_and_reaps_worker(monkeypatch):
    def fake_boundary(*, previous=(), missing_main=False):
        child = handoff.subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )

        def delayed_reap():
            time.sleep(0.15)
            child.kill()
            child.wait()

        threading.Thread(target=delayed_reap, daemon=True, name="device-storage-start").start()
        return WAITING

    monkeypatch.setattr(handoff, "prepare_device_storage", fake_boundary)
    with measure_device_boundary(label="unit-check", record=False) as timing:
        time.sleep(0.05)
        result = handoff.prepare_device_storage()
        assert result == WAITING
    assert timing.state == WAITING
    assert timing.boundary_elapsed is not None
    assert timing.whole_elapsed is not None
    assert timing.whole_elapsed > timing.boundary_elapsed
    assert len(timing.worker_pids) == 1
    assert timing.reaped_after_return is True
    assert not any(t.name == "device-storage-start" and t.is_alive() for t in threading.enumerate())


def test_format_private_lock_diagnostics_identifies_holder(tmp_path: Path):
    db_path = tmp_path / "mobile.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE probe(id INTEGER PRIMARY KEY)")
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sqlite3, sys; db = sqlite3.connect(sys.argv[1], isolation_level=None); "
            "db.execute('BEGIN EXCLUSIVE'); print('locked', flush=True); sys.stdin.readline(); db.close()",
            str(db_path),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "locked"
        with pytest.raises(sqlite3.OperationalError) as exc_info:
            with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=0) as reader:
                reader.execute("PRAGMA user_version").fetchone()
        assert is_sqlite_locked_error(exc_info.value)
        diag = format_private_lock_diagnostics(db_path, worker_pids=[holder.pid])
        assert f"pid={holder.pid}" in diag
        assert str(db_path.name) in diag
    finally:
        reap_child(holder)


def test_boundary_measurement_uses_product_budget_plus_scheduling_margin(capsys):
    with measure_device_boundary() as timing:
        timing.boundary_elapsed = handoff._BUDGET + 0.4
        timing.whole_elapsed = handoff._BUDGET + 5.0
        timing.state = READY
    timing.assert_within_budget(context="overshoot-within-margin")
    assert "DEVICE_BOUNDARY_OVERSHOOT" in capsys.readouterr().out
    timing.boundary_elapsed = handoff._BUDGET + RUNNER_SCHEDULING_MARGIN_SECONDS
    with pytest.raises(AssertionError, match="device boundary took"):
        timing.assert_within_budget()
    assert timing.budget == handoff._BUDGET and os.getpid() > 0


def test_r6_start_until_ready_retries_only_budget_exhaustion(tmp_path: Path):
    calls: list[int] = []
    waited_callbacks: list[int] = []

    def run_budget_exhausted_then_ready(attempt: int):
        calls.append(attempt)
        if attempt == 1:
            return (
                "first",
                BoundaryMeasurement(
                    budget=handoff._BUDGET,
                    boundary_elapsed=handoff._BUDGET - 0.1,
                    whole_elapsed=handoff._BUDGET + 2.0,
                    state=WAITING,
                ),
            )
        return (
            "second",
            BoundaryMeasurement(
                budget=handoff._BUDGET,
                boundary_elapsed=1.2,
                whole_elapsed=2.0,
                state=READY,
            ),
        )

    result, timing = start_until_ready(
        run_budget_exhausted_then_ready,
        label="r6-exhausted",
        on_budget_exhausted=lambda _r, _t, a: waited_callbacks.append(a),
    )
    assert result == "second" and timing.state_name == "ready"
    assert calls == [1, 2] and waited_callbacks == [1]

    # Early WAITING (before budget) fails at once with zero retry.
    early_calls: list[int] = []

    def run_early_waiting(attempt: int):
        early_calls.append(attempt)
        return (
            "early",
            BoundaryMeasurement(
                budget=handoff._BUDGET,
                boundary_elapsed=handoff._BUDGET - BUDGET_EXHAUSTION_TOLERANCE_SECONDS - 1.0,
                whole_elapsed=2.0,
                state=WAITING,
            ),
        )

    with pytest.raises(AssertionError, match="not budget-exhausted"):
        start_until_ready(run_early_waiting, label="r6-early", private_path=tmp_path / "mobile.sqlite3")
    assert early_calls == [1]


def test_reap_psutil_process_accepts_zombie_grandchild():
    import psutil
    from tests.fixtures.device_test_helpers import reap_psutil_process

    class _ZombieGrandchild:
        pid = 999999

        def __init__(self) -> None:
            self.terminated = False
            self.killed = False

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.killed = True

        def is_running(self) -> bool:
            return True

        def status(self) -> str:
            return psutil.STATUS_ZOMBIE if self.terminated else psutil.STATUS_SLEEPING

        def wait(self, timeout: float | None = None):
            raise AssertionError("allow_zombie=True must not call blocking wait() on un-reapable grandchild")

    proc = _ZombieGrandchild()
    reap_psutil_process(proc, grace=0.5, kill_wait=0.5, allow_zombie=True)  # type: ignore[arg-type]
    assert proc.terminated is True and proc.killed is False


_LISTENING_GRANDCHILD_LAUNCHER = """
import json, socket, subprocess, sys, time
import psutil

grandchild_code = '''
import socket, sys, time
sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.bind(("127.0.0.1", 0))
sock.listen(5)
print(sock.getsockname()[1], flush=True)
try:
    time.sleep(120)
finally:
    sock.close()
'''
grandchild = subprocess.Popen(
    [sys.executable, "-c", grandchild_code],
    stdout=subprocess.PIPE,
    text=True,
)
port = int(grandchild.stdout.readline().strip())
print(json.dumps({
    "child_pid": psutil.Process().pid,
    "child_created": psutil.Process().create_time(),
    "grandchild_pid": grandchild.pid,
    "grandchild_created": psutil.Process(grandchild.pid).create_time(),
    "port": port,
}), flush=True)
time.sleep(120)
"""


def _pid_still_matches(pid: int, created: float) -> bool:
    import psutil

    try:
        proc = psutil.Process(pid)
        return proc.create_time() == created and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def _port_accepts_connection(port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _cleanup_leaked_pid(pid: int, created: float) -> None:
    import psutil

    try:
        proc = psutil.Process(pid)
        if proc.create_time() == created:
            proc.kill()
            proc.wait(timeout=5)
    except psutil.Error:
        pass


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group ownership")
@pytest.mark.parametrize("exc_type", [RuntimeError, KeyboardInterrupt], ids=["failure", "keyboard-interrupt"])
def test_owned_page_reaps_listening_descendant_and_frees_port(exc_type: type[BaseException]):
    import json
    from tests.fixtures.device_handoff_entry import owned_page

    info: dict[str, object] = {}
    try:
        with pytest.raises(exc_type, match="boom"):
            with owned_page(
                [sys.executable, "-c", _LISTENING_GRANDCHILD_LAUNCHER],
                stdout=subprocess.PIPE,
                text=True,
            ) as proc:
                assert proc.stdout is not None
                info = json.loads(proc.stdout.readline())
                assert _port_accepts_connection(int(info["port"]))
                raise exc_type("boom")

        assert not _pid_still_matches(int(info["child_pid"]), float(info["child_created"]))
        assert not _pid_still_matches(int(info["grandchild_pid"]), float(info["grandchild_created"]))
        assert not _port_accepts_connection(int(info["port"]))
    finally:
        if info:
            _cleanup_leaked_pid(int(info["grandchild_pid"]), float(info["grandchild_created"]))
            _cleanup_leaked_pid(int(info["child_pid"]), float(info["child_created"]))


@pytest.mark.skipif(os.name == "nt", reason="POSIX SIGTERM worker teardown")
def test_owned_page_reaps_listener_when_pytest_worker_receives_sigterm(tmp_path: Path):
    import json
    import select
    import signal

    ready_r, ready_w = os.pipe()
    worker_script = tmp_path / "test_worker_sigterm_inner.py"
    worker_script.write_text(
        "import os, subprocess, sys\n"
        "from tests.fixtures.device_handoff_entry import owned_page\n"
        f"LAUNCHER = {_LISTENING_GRANDCHILD_LAUNCHER!r}\n"
        "def test_hold_listener():\n"
        "    fd = int(os.environ['READY_FD'])\n"
        "    with owned_page([sys.executable, '-c', LAUNCHER], stdout=subprocess.PIPE, text=True) as proc:\n"
        "        line = proc.stdout.readline()\n"
        "        os.write(fd, line.encode('utf-8'))\n"
        "        os.close(fd)\n"
        "        proc.wait(timeout=60)\n",
        encoding="utf-8",
    )
    info: dict[str, object] = {}
    worker = subprocess.Popen(
        [sys.executable, "-m", "pytest", "-p", "tests.conftest", "-p", "no:cacheprovider", "-q", str(worker_script)],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "READY_FD": str(ready_w)},
        pass_fds=(ready_w,),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    os.close(ready_w)
    try:
        ready, _, _ = select.select([ready_r], [], [], 30.0)
        assert ready, f"worker never published listener info: {worker.stderr.read() if worker.stderr else ''}"
        raw = os.read(ready_r, 4096).decode("utf-8").strip()
        info = json.loads(raw)
        assert _port_accepts_connection(int(info["port"]))

        worker.send_signal(signal.SIGTERM)
        worker.wait(timeout=15)

        assert not _pid_still_matches(int(info["child_pid"]), float(info["child_created"]))
        assert not _pid_still_matches(int(info["grandchild_pid"]), float(info["grandchild_created"]))
        assert not _port_accepts_connection(int(info["port"]))
    finally:
        os.close(ready_r)
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=5)
        for stream in (worker.stdout, worker.stderr):
            if stream is not None and not stream.closed:
                stream.close()
        if info:
            _cleanup_leaked_pid(int(info["grandchild_pid"]), float(info["grandchild_created"]))
            _cleanup_leaked_pid(int(info["child_pid"]), float(info["child_created"]))


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group ownership")
def test_owned_process_group_reaps_surviving_listener_after_leader_exits():
    import json
    from tests.fixtures.device_test_helpers import owned_process_group

    leader_exits_early = _LISTENING_GRANDCHILD_LAUNCHER.removesuffix("time.sleep(120)\n")
    info: dict[str, object] = {}
    try:
        with owned_process_group(
            [sys.executable, "-c", leader_exits_early],
            stdout=subprocess.PIPE,
            text=True,
            close_stdin=False,
        ) as proc:
            assert proc.stdout is not None
            info = json.loads(proc.stdout.readline())
            assert proc.wait(timeout=10) == 0
            assert _port_accepts_connection(int(info["port"]))

        assert not _pid_still_matches(int(info["grandchild_pid"]), float(info["grandchild_created"]))
        assert not _port_accepts_connection(int(info["port"]))
    finally:
        if info:
            _cleanup_leaked_pid(int(info["grandchild_pid"]), float(info["grandchild_created"]))


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group ownership")
def test_browser_main_flow_harness_reaps_listeners_on_keyboard_interrupt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import json
    from tests.e2e.drivers.browser_main_flow_harness import BrowserMainFlowHarness

    harness = BrowserMainFlowHarness(root_dir=tmp_path / "harness")
    inst = harness.instances["a"]
    info: dict[str, object] = {}

    def fake_inst_start() -> None:
        proc = subprocess.Popen(
            [sys.executable, "-c", _LISTENING_GRANDCHILD_LAUNCHER],
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        from tests.fixtures.device_test_helpers import register_owned_process

        register_owned_process(proc, founded_group=True)
        inst._processes.append(proc)
        assert proc.stdout is not None
        info.update(json.loads(proc.stdout.readline()))
        assert _port_accepts_connection(int(info["port"]))

    monkeypatch.setattr(inst, "start", fake_inst_start)
    monkeypatch.setattr(harness, "_start_control_server", lambda: (_ for _ in ()).throw(KeyboardInterrupt("ctrl-c")))
    try:
        with pytest.raises(KeyboardInterrupt, match="ctrl-c"):
            harness.start()

        assert not _pid_still_matches(int(info["child_pid"]), float(info["child_created"]))
        assert not _pid_still_matches(int(info["grandchild_pid"]), float(info["grandchild_created"]))
        assert not _port_accepts_connection(int(info["port"]))
    finally:
        harness.stop()
        if info:
            _cleanup_leaked_pid(int(info["grandchild_pid"]), float(info["grandchild_created"]))
            _cleanup_leaked_pid(int(info["child_pid"]), float(info["child_created"]))


def _reap_probe_descendants(worker: subprocess.Popen, info: dict[str, object]) -> None:
    """Keep the worker alive so the signal guard can still verify ancestry."""
    import psutil
    from tests.fixtures.device_test_helpers import reap_psutil_process

    try:
        descendants = psutil.Process(worker.pid).children(recursive=True)
    except psutil.NoSuchProcess:
        return
    # Reap the listener before its launcher can detach it. Before readiness
    # only the live tree is available; afterwards require both identities too.
    by_pid = {p.pid: p for p in descendants}
    targets = (
        [(info["grandchild_pid"], info["grandchild_created"]), (info["child_pid"], info["child_created"])]
        if info else [(p.pid, p.create_time()) for p in reversed(descendants)]
    )
    for pid, created in targets:
        proc = by_pid.get(pid)
        if proc is None:
            continue
        try:
            if proc.create_time() == created and proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                reap_psutil_process(proc, grace=0.5, kill_wait=5, allow_zombie=True)
        except psutil.NoSuchProcess:
            pass


@contextmanager
def _worker_holding_registry_lock():
    import json
    import select

    ready_r, ready_w = os.pipe()
    probe_code = (
        "import os, subprocess, sys, time\n"
        "from tests.fixtures import device_test_helpers as h\n"
        f"LAUNCHER = {_LISTENING_GRANDCHILD_LAUNCHER!r}\n"
        "fd = int(os.environ['READY_FD'])\n"
        "with h.owned_process_group([sys.executable, '-c', LAUNCHER], stdout=subprocess.PIPE, text=True, close_stdin=False) as proc:\n"
        "    line = proc.stdout.readline()\n"
        "    with h._OWNED_GROUPS_LOCK:\n"
        "        os.write(fd, line.encode('utf-8'))\n"
        "        os.close(fd)\n"
        # A TERM delivered just before the kernel sleep can leave the Python
        # callback pending. Revisit Python without ever releasing the lock.
        "        for _ in range(30):\n"
        "            time.sleep(1)\n"
    )
    info: dict[str, object] = {}
    worker = subprocess.Popen(
        [sys.executable, "-c", probe_code],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "READY_FD": str(ready_w)},
        pass_fds=(ready_w,),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    os.close(ready_w)
    try:
        ready, _, _ = select.select([ready_r], [], [], 30.0)
        assert ready, "probe never signaled lock held"
        info = json.loads(os.read(ready_r, 4096).decode("utf-8").strip())
        assert _port_accepts_connection(int(info["port"]))
        yield worker, info
    finally:
        os.close(ready_r)
        try:
            if worker.poll() is None:
                _reap_probe_descendants(worker, info)
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=5)
            for stream in (worker.stdout, worker.stderr):
                if stream is not None:
                    stream.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX SIGTERM reentrancy")
def test_worker_sigterm_does_not_deadlock_while_registry_lock_is_held():
    import signal

    with _worker_holding_registry_lock() as (worker, info):
        worker.send_signal(signal.SIGTERM)
        code = worker.wait(timeout=10)
        assert code == -signal.SIGTERM

        assert not _pid_still_matches(int(info["child_pid"]), float(info["child_created"]))
        assert not _pid_still_matches(int(info["grandchild_pid"]), float(info["grandchild_created"]))
        assert not _port_accepts_connection(int(info["port"]))


@pytest.mark.skipif(os.name == "nt", reason="POSIX worker teardown")
def test_registry_lock_probe_timeout_reaps_listener_before_worker():
    # Force the timeout path with the real listener still alive, without a ten-second delay.
    with pytest.raises(subprocess.TimeoutExpired) as failure:
        with _worker_holding_registry_lock() as (worker, info):
            worker.wait(timeout=0)
    assert failure.value.timeout == 0 and worker.returncode is not None
    assert not _pid_still_matches(int(info["grandchild_pid"]), float(info["grandchild_created"]))
    assert not _pid_still_matches(int(info["child_pid"]), float(info["child_created"]))
    assert not _port_accepts_connection(int(info["port"]))


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group ownership")
def test_reap_child_preserves_concurrent_inventory(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    import psutil
    from tests.fixtures import device_test_helpers as helpers

    entered, release = threading.Event(), threading.Event()
    # The child has no descendants. Hold the reaper at collection, without ever
    # calling a machine-wide listing (including on the failing implementation).
    def gated_collection(proc, pgid):
        entered.set()
        assert release.wait(helpers.CHILD_READY_TIMEOUT_SECONDS)
        return []

    monkeypatch.setattr(helpers, "_collect_descendants", gated_collection)
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
        def inventory():
            return [child.pid]

        def process(pid):
            assert pid == child.pid
            return child

        monkeypatch.setattr(psutil, "pids", inventory)
        monkeypatch.setattr(psutil, "Process", process)
        with ThreadPoolExecutor(max_workers=1) as pool:
            done = pool.submit(reap_child, child)
            try:
                assert entered.wait(helpers.CHILD_READY_TIMEOUT_SECONDS)
                assert (psutil.pids, psutil.Process) == (inventory, process)
                assert psutil.Process(psutil.pids()[0]) is child
            finally:
                release.set()
                assert done.result(timeout=helpers.CHILD_READY_TIMEOUT_SECONDS) == 0


def test_early_waiting_reports_this_starts_service_line(monkeypatch):
    import logging
    import re

    subject = handoff.processes.Blocker(os.getpid(), None, "python main.py", "entry_unresolved")
    reason = handoff._WaitReason("entry_unresolved", subject, settled=True)
    monkeypatch.setattr(handoff, "_bounded_prepare", lambda *_: (WAITING, reason))
    logger = logging.getLogger(handoff.__name__)
    old_level, old_handlers = logger.level, list(logger.handlers)
    calls = []

    def run_once(attempt):
        calls.append(attempt)
        with measure_device_boundary() as timing:
            result = handoff.prepare_device_storage()
        return result, timing

    with pytest.raises(AssertionError, match="not budget-exhausted") as failure:
        start_until_ready(run_once, label="early")
    assert calls == [1]
    assert re.search(rf'^device_storage_start state=waiting elapsed_s=\d+\.\d{{3}} '
                     rf'reason=entry_unresolved pid={subject.pid} label="python main.py" settle=exhausted$',
                     str(failure.value), re.MULTILINE)
    assert (logger.level, logger.handlers) == (old_level, old_handlers)


def test_reap_child_works_when_psutil_is_monkeypatched(monkeypatch: pytest.MonkeyPatch):
    import json
    from types import SimpleNamespace
    import psutil
    from tests.fixtures.device_test_helpers import owned_process_group

    info: dict[str, object] = {}
    try:
        with owned_process_group(
            [sys.executable, "-c", _LISTENING_GRANDCHILD_LAUNCHER],
            stdout=subprocess.PIPE,
            text=True,
            close_stdin=False,
        ) as proc:
            assert proc.stdout is not None
            info = json.loads(proc.stdout.readline())
            assert _port_accepts_connection(int(info["port"]))
            monkeypatch.setattr(psutil, "Process", lambda pid=None: SimpleNamespace(pid=pid))
            monkeypatch.setattr(psutil, "pids", lambda: [os.getpid()])

        monkeypatch.undo()
        assert not _pid_still_matches(int(info["child_pid"]), float(info["child_created"]))
        assert not _pid_still_matches(int(info["grandchild_pid"]), float(info["grandchild_created"]))
        assert not _port_accepts_connection(int(info["port"]))
    finally:
        monkeypatch.undo()
        if info:
            _cleanup_leaked_pid(int(info["grandchild_pid"]), float(info["grandchild_created"]))
            _cleanup_leaked_pid(int(info["child_pid"]), float(info["child_created"]))
