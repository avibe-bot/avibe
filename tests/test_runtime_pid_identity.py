"""Record-based stops never signal a different execution. Only test-owned children run here."""
import os
import signal
import subprocess
import sys
from contextlib import contextmanager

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
