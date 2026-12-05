"""Record-based stops never signal a different execution. Only test-owned children run here."""
import os
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from config import paths
from vibe import restart_supervisor, runtime


@contextmanager
def child(argv, cwd):
    proc = subprocess.Popen([sys.executable, *argv], cwd=cwd)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path)
    paths.get_runtime_dir().mkdir(parents=True, exist_ok=True)
    # Never discover other processes, even if the machine is running Avibe.
    monkeypatch.setattr(runtime, "extra_service_process_pids", lambda **_: [])
    return tmp_path


def test_competing_reservations_do_not_lose_the_service_birth_token(home, monkeypatch):
    # Launcher reservation and service self-registration publish the same PID.
    # Make the contender publish between the first writer's stamp and companion
    # if those steps are not serialized. No kernel lookup or signal is needed.
    path = paths.get_runtime_pid_path()
    monkeypatch.setattr(runtime, "process_start_token", lambda pid: "service birth")
    first_publishing, contender_started = threading.Event(), threading.Event()
    write = runtime.write_json

    def publish(path, payload):
        if not first_publishing.is_set():
            first_publishing.set()
            assert contender_started.wait(5)
            contender_done.wait(0.3)  # With exclusion this expires; without it the contender finishes first.
        write(path, payload)

    contender_done = threading.Event()
    monkeypatch.setattr(runtime, "write_json", publish)
    with ThreadPoolExecutor(max_workers=1) as pool:
        def contend():
            assert first_publishing.wait(5)
            contender_started.set()
            runtime._record_service_pid_reservation(123)
            contender_done.set()

        contender = pool.submit(contend)
        runtime._record_service_pid_reservation(123)
        contender.result(timeout=5)
    assert runtime._RuntimePidRecord.read(path).start_token == "service birth"


def test_interrupted_publication_keeps_the_visible_record_verifiable(home, monkeypatch):
    path = paths.get_runtime_pid_path()
    monkeypatch.setattr(runtime, "process_start_token", lambda pid: f"birth-{pid}")
    runtime._record_service_pid_reservation(123)
    write = runtime.write_json

    def interrupt_after_companion(path, payload):
        write(path, payload)
        raise KeyboardInterrupt

    monkeypatch.setattr(runtime, "write_json", interrupt_after_companion)
    with pytest.raises(KeyboardInterrupt):
        runtime._record_service_pid_reservation(456)
    record = runtime._RuntimePidRecord.read(path)
    assert (record.pid, record.start_token) == (123, "birth-123")


@pytest.mark.parametrize('mode', ['windows', 'gone', 'service', 'posix', 'unknown-birth'])
def test_page_stop_only_ends_snapshotted_windows_descendants(home, monkeypatch, mode):
    # A service branch, the caller, and the console host must not be signalled.
    # Simulate PID reuse and a new arrival precisely at the parent-stop boundary.
    events = []
    births = {}
    def proc(pid, born, ppid, name='python.exe'):
        births[pid] = born
        return SimpleNamespace(pid=pid, create_time=lambda: born, ppid=lambda: ppid,
                               name=lambda: name, is_running=lambda: births.get(pid) == born,
                               children=Mock(return_value=[]))
    root = proc(10, 10, 1)
    node, cmd, recycled = proc(11, 11, 10), proc(12, 12, 11), proc(13, 13, 10)
    older, caller, console = proc(14, 9, 10), proc(15, 15, 10), proc(16, 16, 10, 'conhost.exe')
    service = proc(17, 17, 10)
    service.children.return_value = [proc(18, 18, 17)]
    root.children.side_effect = lambda: (events.append('snapshot') or [node, recycled, older, caller, console, service])
    node.children.return_value = [cmd]
    target = Mock(return_value=root, side_effect=runtime.psutil.NoSuchProcess(10) if mode == 'gone' else None)
    monkeypatch.setattr(runtime, '_runtime_stop_target', target)
    monkeypatch.setattr(runtime, 'sys', SimpleNamespace(platform='darwin' if mode == 'posix' else 'win32'))
    monkeypatch.setattr(runtime, 'os', SimpleNamespace(getpid=lambda: caller.pid))
    monkeypatch.setattr(runtime, 'service_lock_holder_pid', lambda: service.pid)
    monkeypatch.setattr(runtime, '_read_pid_file', lambda _: service.pid)
    monkeypatch.setattr(runtime, 'refuse_foreign_desktop_process', lambda *_: None)
    def stop_root(pid, *, process, **kwargs):
        assert process is root
        events.append('stop')
        births[recycled.pid] += 100
        node.children.return_value = [proc(19, 19, 11)]
        return True
    monkeypatch.setattr(runtime, 'stop_pid', stop_root)
    def end(pid, *, process, timeout):
        assert process is {node.pid: node, cmd.pid: cmd}[pid]
        events.append(pid)
        return True
    monkeypatch.setattr(runtime, '_terminate_process_windows', end)
    record = SimpleNamespace(start_token=None if mode == 'unknown-birth' else '10', forget=Mock())
    assert runtime._stop_runtime_pid(root.pid, 'service' if mode == 'service' else 'ui', record)
    expected = ['snapshot', 'stop', 11, 12] if mode == 'windows' else [] if mode == 'gone' else ['stop']
    assert events == expected
    service.children.assert_not_called()
    record.forget.assert_called_once()


@pytest.mark.parametrize("role", ["service", "ui"])
@pytest.mark.parametrize("legacy", [True, False])
def test_foreign_pid_survives_restart_stop(home, monkeypatch, role, legacy):
    path = paths.get_runtime_pid_path() if role == "service" else paths.get_runtime_ui_pid_path()
    with child(["-c", "import time; time.sleep(60)"], home) as foreign:
        if legacy:
            path.write_text(str(foreign.pid), encoding="utf-8")
        else:
            # Simulate the kernel recycling this number since publication.
            with monkeypatch.context() as m:
                m.setattr(runtime, "process_start_token", lambda pid: "previous boot:previous start")
                runtime._write_runtime_pid(path, foreign.pid)
        if role == "ui":
            restart_supervisor._stop_ui_for_restart(frozenset())
        else:
            # Selection saw the former owner; its observation is not signal authority.
            monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda: foreign.pid)
            restart_supervisor._stop_service_for_restart(frozenset())
        assert foreign.poll() is None
        assert not path.exists()


@pytest.mark.parametrize("record_kind", ["legacy", "current", "stale"])
def test_service_stop_checks_generation_even_when_entry_matches(home, monkeypatch, record_kind):
    # The released checkout entry form, with an inert tree instead of a live service.
    for marker in ("vibe/runtime.py", "core/controller.py"):
        (home / marker).parent.mkdir(exist_ok=True)
        (home / marker).touch()
    (home / "main.py").write_text("import time; time.sleep(60)", encoding="utf-8")
    path = paths.get_runtime_pid_path()
    with child([str(home / "main.py")], home) as service:
        if record_kind == "legacy":
            path.write_text(str(service.pid), encoding="utf-8")
        elif record_kind == "stale":
            with monkeypatch.context() as m:
                m.setattr(runtime, "process_start_token", lambda pid: "former service")
                runtime._record_service_pid_reservation(service.pid)
        else:
            runtime._record_service_pid_reservation(service.pid)
        assert runtime.stop_service()
        if record_kind == "stale":
            assert service.poll() is None
        else:
            service.wait(timeout=5)
        assert not path.exists()


@pytest.mark.parametrize("docker", [True, False])
def test_legacy_ui_stop_recognizes_released_entry(home, docker):
    (home / "vibe").mkdir()
    (home / "vibe/__init__.py").touch()
    (home / "vibe/ui_server.py").write_text(
        "import time\ndef run_ui_server(host, port): time.sleep(60)\n", encoding="utf-8"
    )
    argv = ["-c", "\nfrom vibe.ui_server import run_ui_server\nrun_ui_server('0.0.0.0', 5123)\n"] if docker else (
        runtime.ui_server_argv(sys.executable, "127.0.0.1", 5123)[1:]
    )
    with child(argv, home) as ui:
        path = paths.get_runtime_ui_pid_path()
        path.write_text(str(ui.pid), encoding="utf-8")
        assert runtime.stop_ui(stop_remote_access=False)
        ui.wait(timeout=5)
        assert not path.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows terminates via a single process handle")
def test_pid_reuse_after_term_does_not_escalate(home, monkeypatch):
    with child(["-c", "import time; time.sleep(60)"], home) as proc:
        path = paths.get_runtime_ui_pid_path()
        runtime._write_runtime_pid(path, proc.pid)
        signals = []
        original_ident = runtime.psutil.Process._get_ident
        original_kill = os.kill

        def ident(process):
            if process.pid == proc.pid and signals:
                return proc.pid, -1.0  # the OS now reports a new birth time for this number
            return original_ident(process)

        def kill(pid, sig):
            if sig == 0:
                return original_kill(pid, sig)
            assert pid == proc.pid
            signals.append(sig)

        with monkeypatch.context() as m:
            m.setattr(runtime.psutil.Process, "_get_ident", ident)
            m.setattr(os, "kill", kill)
            assert runtime.stop_process(path, timeout=0, part="ui")
        assert signals == [signal.SIGTERM]
        assert proc.poll() is None
