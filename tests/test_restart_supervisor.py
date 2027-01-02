from __future__ import annotations

import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import httpx
import pytest

from config import paths
from core.control_ipc import ControlIpcClientEndpoint, PosixUnixSocketHost
from vibe import internal_client
from vibe import restart_supervisor
from vibe import runtime
from vibe.macos_session_diagnostics import CommandResult, MacOSSessionProbe
from vibe.restart_supervisor import _fetch_packaged_engine  # before conftest replaces it

pytestmark = pytest.mark.reap_processes


def _fake_start_runtime(calls, service_pid: int = 222, ui_pid: int = 333):
    calls.append("start_runtime")
    runtime.write_status("running", f"pid={service_pid}", service_pid, ui_pid)
    return restart_supervisor.StartedRuntime(service_pid, ui_pid)


def _fake_stop_runtime(calls, *, ui_stopped=True, ui_pid=None, service_stopped=True):
    calls.append("stop_runtime")
    return (
        ui_stopped,
        {"stop_remote_access_seconds": 0.01, "stop_remote_access_skipped": True},
        0.02,
        ui_pid,
        service_stopped,
        0.03,
    )


def test_schedule_restart_spawns_supervisor_and_records_status(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    paths.get_runtime_pid_path().write_text("12345", encoding="utf-8")
    calls = {}
    events: list[str] = []

    class Lock:
        def __enter__(self):
            events.append("lock-enter")

        def __exit__(self, *_args):
            events.append("lock-exit")

    monkeypatch.setattr(restart_supervisor, "get_running_vibe_path", lambda vibe_path=None: "/bin/vibe")
    monkeypatch.setattr(restart_supervisor, "get_restart_environment", lambda vibe_path=None: {"PATH": "/bin"})
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)
    monkeypatch.setattr(restart_supervisor, "isolated_subprocess_kwargs", lambda: {"creationflags": 0x200})
    monkeypatch.setattr(restart_supervisor, "atomic_upgrade_lock", Lock)

    def fake_popen(command, **kwargs):
        events.append("spawn")
        calls["command"] = command
        calls["kwargs"] = kwargs

        class Proc:
            pid = 45678

        return Proc()

    monkeypatch.setattr(restart_supervisor.subprocess, "Popen", fake_popen)

    result = restart_supervisor.schedule_restart(delay_seconds=60, vibe_path="/bin/vibe", trigger="agent")

    assert result["state"] == "scheduled"
    assert result["supervisor_pid"] == 45678
    assert result["old_pid"] == 12345
    assert calls["command"][:2] == ["/bin/vibe", "__restart-supervisor"]
    assert calls["command"][calls["command"].index("--delay-seconds") + 1] == "60"
    assert "--prepare-show-runtime" not in calls["command"]
    assert calls["kwargs"]["creationflags"] == 0x200
    assert "start_new_session" not in calls["kwargs"]
    assert calls["kwargs"]["env"] == {"PATH": "/bin"}
    assert runtime.read_json(runtime.get_restart_status_path())["job_id"] == result["job_id"]
    assert events == ["lock-enter", "spawn", "lock-exit"]


def test_schedule_restart_can_use_candidate_python_without_launcher_lock(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    python = tmp_path / 'generation' / 'Scripts' / 'python.exe'
    base = tmp_path / '基础 Python' / 'python.exe'
    for path in (python, base):
        path.parent.mkdir(parents=True)
        path.touch()
    (python.parent.parent / 'pyvenv.cfg').write_text(f'home = {base.parent}\n', encoding='utf-8')
    monkeypatch.setattr(runtime, 'sys', SimpleNamespace(platform='win32', executable='other'))
    monkeypatch.setattr(restart_supervisor, 'isolated_subprocess_kwargs', lambda: {'creationflags': 0x200})
    calls = {}

    monkeypatch.setattr(restart_supervisor, "get_restart_environment", lambda vibe_path=None: {"PATH": "/bin"})
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)

    def fake_popen(command, **kwargs):
        calls["command"] = command
        calls["kwargs"] = kwargs

        class Proc:
            pid = 45679

        return Proc()

    monkeypatch.setattr(restart_supervisor.subprocess, "Popen", fake_popen)

    result = restart_supervisor.schedule_restart(
        vibe_path=str(tmp_path / "stable" / "vibe.exe"),
        python_executable=str(python),
        trigger="upgrade",
    )

    assert result["state"] == "scheduled"
    assert calls['kwargs']['executable'] == str(base)
    assert calls['kwargs']['creationflags'] == 0x200
    assert calls['kwargs']['env']['__PYVENV_LAUNCHER__'] == str(python)
    assert calls["command"][:4] == [
        str(python),
        "-c",
        "from vibe._fast_cli import main; main()",
        "__restart-supervisor",
    ]


def test_candidate_supervisor_drops_source_pythonpath(monkeypatch, tmp_path):
    monkeypatch.setenv("PYTHONPATH", "/source/checkout")
    monkeypatch.setenv("PYTHONHOME", "/source/python")
    monkeypatch.setattr(restart_supervisor, "get_restart_environment", lambda vibe_path=None: None)
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)
    calls = {}

    def fake_popen(command, **kwargs):
        calls["kwargs"] = kwargs

        class Proc:
            pid = 45680

        return Proc()

    monkeypatch.setattr(restart_supervisor.subprocess, "Popen", fake_popen)
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()

    restart_supervisor.schedule_restart(
        vibe_path=str(tmp_path / "stable" / "vibe.exe"),
        python_executable=str(tmp_path / "generation" / "python.exe"),
        trigger="upgrade",
    )

    assert "PYTHONPATH" not in calls["kwargs"]["env"]
    assert "PYTHONHOME" not in calls["kwargs"]["env"]


def test_schedule_restart_can_prepare_show_runtime_after_restart(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    calls = {}

    monkeypatch.setattr(restart_supervisor, "get_running_vibe_path", lambda vibe_path=None: "/bin/vibe")
    monkeypatch.setattr(restart_supervisor, "get_restart_environment", lambda vibe_path=None: None)
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)

    def fake_popen(command, **kwargs):
        calls["command"] = command

        class Proc:
            pid = 45678

        return Proc()

    monkeypatch.setattr(restart_supervisor.subprocess, "Popen", fake_popen)

    restart_supervisor.schedule_restart(delay_seconds=2, vibe_path="/bin/vibe", trigger="upgrade", prepare_show_runtime=True)

    assert "--prepare-show-runtime" in calls["command"]


def test_the_argv_the_job_builds_is_the_argv_the_entry_point_accepts(monkeypatch, tmp_path):
    """The detached restart command round-trips through the real CLI parser."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    spawned = {}

    monkeypatch.setattr(restart_supervisor, "get_running_vibe_path", lambda vibe_path=None: "/bin/vibe")
    monkeypatch.setattr(restart_supervisor, "get_restart_environment", lambda vibe_path=None: None)
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)
    monkeypatch.setattr(
        restart_supervisor.subprocess,
        "Popen",
        lambda command, **kwargs: spawned.setdefault("command", command) and SimpleNamespace(pid=45678),
    )

    restart_supervisor.schedule_restart(
        delay_seconds=0,
        vibe_path="/bin/vibe",
        trigger="upgrade",
        scope="service",
        prepare_show_runtime=True,
    )
    assert not any(argument.startswith("--rollback") for argument in spawned["command"])

    from vibe import cli

    ran = {}
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: None)
    monkeypatch.setattr(restart_supervisor, "_run_restart_job", lambda **kwargs: ran.update(kwargs) or 0)
    monkeypatch.setattr(sys, "argv", list(spawned["command"]))

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 0
    assert ran == {
        "job_id": ran["job_id"],
        "delay_seconds": 0.0,
        "vibe_path": "/bin/vibe",
        "trigger": "upgrade",
        "scope": "service",
        "prepare_show_runtime": True,
    }


@pytest.mark.parametrize("memory_version", [[], ["--rollback-memory-version", "3.0.14"]])
def test_entry_point_ignores_retired_scheduler_argv(monkeypatch, tmp_path, memory_version, capsys):
    """Retain the IPC shape accepted by released v3.1.0, not its old behavior."""
    from vibe import cli

    ran = {}
    old_python = tmp_path / "old-python"
    old_main = tmp_path / "old-main.py"
    old_python.write_bytes(b"must not execute or modify")
    old_main.write_bytes(b"must not execute or modify")
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: None)
    monkeypatch.setattr(restart_supervisor, "_run_restart_job", lambda **kwargs: ran.update(kwargs) or 0)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "vibe", "__restart-supervisor", "--job-id", "legacy-upgrade",
            "--trigger", "upgrade", "--rollback-to", "3.0.14",
            "--rollback-package", "avibe-os", "--rollback-memory-package",
            *memory_version, "--rollback-python", str(old_python),
            "--rollback-main", str(old_main),
        ],
    )
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 0
    assert ran == {
        "job_id": "legacy-upgrade", "delay_seconds": 0.0, "vibe_path": None,
        "trigger": "upgrade", "scope": "all", "prepare_show_runtime": False,
    }
    assert old_python.read_bytes() == old_main.read_bytes() == b"must not execute or modify"
    with pytest.raises(SystemExit) as help_exit:
        restart_supervisor.main(["--help"])
    assert help_exit.value.code == 0
    assert "rollback" not in capsys.readouterr().out


@pytest.mark.parametrize('failure_site', ['Popen', 'base_lookup'])
def test_schedule_restart_marks_status_failed_when_spawn_fails(monkeypatch, tmp_path, failure_site):
    # The "scheduled" status is seeded before spawning; if the spawn fails, no
    # child will overwrite it, so schedule_restart must mark it failed (otherwise
    # `vibe status` shows a permanently pending restart that never ran).
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()

    monkeypatch.setattr(restart_supervisor, "get_running_vibe_path", lambda vibe_path=None: "/bin/vibe")
    monkeypatch.setattr(restart_supervisor, "get_restart_environment", lambda vibe_path=None: None)
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)

    def boom(*args, **kwargs):
        raise OSError("no such executable")

    if failure_site == 'Popen':
        monkeypatch.setattr(restart_supervisor.subprocess, 'Popen', boom)
    else:
        monkeypatch.setattr(runtime, '_owned_python_options', boom)

    with pytest.raises(OSError):
        restart_supervisor.schedule_restart(delay_seconds=0, vibe_path="/bin/vibe", trigger="agent")

    status = runtime.read_json(runtime.get_restart_status_path())
    assert status["ok"] is False
    assert status["state"] == "failed"
    assert "failed to spawn" in status["error"]


@pytest.mark.parametrize(
    "outcome",
    [
        {"ok": False, "state": "failed", "error": "boom"},
        {"ok": None, "state": "scheduled", "error": None},
        {"ok": True, "state": "succeeded", "error": None},
    ],
    ids=["failed", "in-flight", "succeeded"],
)
def test_a_recorded_outcome_reports_the_job_and_nothing_about_liveness(monkeypatch, tmp_path, outcome):
    """The record says what the job did. It makes no claim about the machine.

    A fence, not a repair. An earlier revision of this fix had the writer stamp
    what was alive at write time, and every later reader of that stamp was a way
    to get a present-tense question wrong from a past-tense answer; doctor now
    measures liveness when it reports, so the record must stay a statement about
    the job alone. The liveness probes are stubbed to raise rather than to answer,
    so a writer that starts consulting them fails here instead of in review --
    and it names the second cost of consulting them, since a probe can fail on
    its own (an unopenable lock file is enough) and a diagnostic detail is never
    worth losing the restart result over, least of all on the spawn-error path
    where losing it also strands the `ok: null` marker that makes status report a
    restart still in flight.
    """

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()

    def fail_probe(*_args, **_kwargs):
        raise OSError("service.lock cannot be opened")

    monkeypatch.setattr(runtime, "resolve_service_owner_pid", fail_probe)
    monkeypatch.setattr(runtime, "extra_service_process_pids", fail_probe)

    restart_supervisor._write_status({"job_id": "job-1", **outcome})

    status = runtime.read_json(runtime.get_restart_status_path())
    assert status["ok"] is outcome["ok"]
    assert status["state"] == outcome["state"]
    assert "service_alive" not in status


@pytest.mark.parametrize("scope,ready", [("full", True), ("service", True), ("full", False)])
def test_restart_job_stops_and_starts_service(monkeypatch, tmp_path, scope, ready):
    from vibe import install_generations

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    paths.get_runtime_pid_path().write_text("111", encoding="utf-8")
    calls = []

    clock = 0.0

    def join():
        nonlocal clock
        clock += 0.25

    def start(**kwargs):
        nonlocal clock
        clock += 0.125
        return _fake_start_runtime(calls)

    fake_time = SimpleNamespace(**vars(time))
    fake_time.monotonic = lambda: clock
    monkeypatch.setattr(restart_supervisor, "time", fake_time)
    monkeypatch.setattr(restart_supervisor, "_start_runtime_environment_prewarm", lambda: SimpleNamespace(join=join))
    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", start)
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_instance_started", lambda pid: pid == 222)
    def wait_for_ready(*args, on_progress, **kwargs):
        on_progress("Database migration in progress; waiting for service readiness.")
        progress = runtime.read_json(runtime.get_restart_status_path())
        assert progress["state"] == "running"
        assert "migration in progress" in progress["detail"]
        assert "migration in progress" in runtime.read_status()["detail"]
        return 222 if ready else None

    monkeypatch.setattr(runtime, "wait_for_service_ready", wait_for_ready)
    collected = []

    def collect(launcher):
        assert runtime.read_json(runtime.get_restart_status_path())["state"] == "succeeded"
        collected.append(launcher)

    monkeypatch.setattr(install_generations, "collect_install_generations", collect)
    rc = restart_supervisor._run_restart_job(
        job_id="jobabc", delay_seconds=0, vibe_path="/bin/vibe", trigger="test", scope=scope,
    )
    if not ready:
        assert rc != 0
        assert collected == []
        return

    assert rc == 0
    assert collected == (["/bin/vibe"] if scope == "full" else [])
    assert calls == ["stop_runtime", "start_runtime"]
    status = runtime.read_json(runtime.get_restart_status_path())
    assert status["ok"] is True
    assert status["state"] == "succeeded"
    assert "detail" not in status
    assert "migration in progress" in Path(status["log_path"]).read_text()
    assert status["old_pid"] == 111
    assert status["new_pid"] == 222
    # The job records its own pid + start time so a watcher can validate the
    # restart is live and not a reused pid.
    assert status["supervisor_pid"] == os.getpid()
    assert status["supervisor_start_token"] == runtime.process_start_token(os.getpid())
    assert status["stage_durations"]["stop_remote_access_seconds"] == 0.01
    assert status["stage_durations"]["stop_remote_access_skipped"] is True
    assert "stop_ui_total_seconds" in status["stage_durations"]
    assert "stop_service_seconds" in status["stage_durations"]
    assert "stop_runtime_seconds" in status["stage_durations"]
    assert "wait_service_lock_release_seconds" in status["stage_durations"]
    assert status["stage_durations"]["login_path_join_seconds"] == 0.25
    assert status["stage_durations"]["start_runtime_seconds"] == 0.125
    assert status["stage_durations"]["restart_total_seconds"] == 0.375


@pytest.mark.skipif(os.name == "nt", reason="POSIX graceful stop and SIGKILL escalation")
@pytest.mark.parametrize("trigger", ["cli", "upgrade"])
@pytest.mark.parametrize("frozen_ui", [False, True], ids=["slow-stop-30s", "escalated-stop"])
def test_restart_releases_recorded_ui_listener_before_replacement(monkeypatch, trigger, frozen_ui):
    from contextlib import ExitStack

    from core.services import settings
    from vibe import install_generations

    paths.ensure_data_dirs()
    recorded_ui = paths.get_runtime_ui_pid_path()
    old_ui_pid, new_ui_pid, new_service_pid = 111, 222, 333
    recorded_ui.write_text(str(old_ui_pid), encoding="ascii")
    signals = []
    clock = 0.0

    def advance(seconds):
        nonlocal clock
        clock += seconds

    monkeypatch.setattr(runtime, "time", SimpleNamespace(
        monotonic=lambda: clock, sleep=advance, time=time.time, gmtime=time.gmtime, strftime=time.strftime,
    ))
    monkeypatch.setattr(runtime, "write_shutdown_intent", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime, "get_process_command", lambda pid: "old Web UI")
    monkeypatch.setattr(runtime, "stop_service", lambda **kwargs: True)
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **kwargs: (True, None))
    monkeypatch.setattr(runtime, "wait_for_service_ready", lambda pid, **kwargs: pid)
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: pid == new_service_pid)
    monkeypatch.setattr(runtime, "claim_ready_service", lambda *args, **kwargs: None)
    monkeypatch.setattr(install_generations, "collect_install_generations", lambda _: None)

    def start_service(*, start_info, **kwargs):
        return start_info.capture(new_service_pid, reused=False)

    monkeypatch.setattr(runtime, "start_service", start_service)

    with ExitStack() as sockets:
        predecessor = sockets.enter_context(socket.socket())
        predecessor.bind(("127.0.0.1", 0))
        predecessor.listen()
        port = predecessor.getsockname()[1]
        config = SimpleNamespace(
            ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=port),
            has_configured_platform_credentials=lambda: True,
        )
        monkeypatch.setattr(settings, "load_config", lambda **kwargs: config)
        monkeypatch.setattr(runtime, "pid_alive", lambda pid: (
            predecessor.fileno() != -1 if pid == old_ui_pid else pid in (new_service_pid, new_ui_pid)
        ))

        def send_signal(sig):
            signals.append(sig)
            if sig == signal.SIGTERM and frozen_ui:
                return  # Keep the actual socket occupied until escalation.
            if sig == signal.SIGTERM:
                advance(30)  # Slow scheduling before the stop can observe the exit.
            predecessor.close()

        def stop_target(pid, role, record):
            assert (pid, role, record.pid) == (old_ui_pid, "ui", old_ui_pid)
            return SimpleNamespace(send_signal=send_signal)

        def spawn_ui(argv, pid_path, *logs, start_info, **kwargs):
            assert not recorded_ui.exists()  # Stop reported the old generation gone.
            replacement = sockets.enter_context(socket.socket())
            replacement.bind((argv[3], int(argv[4])))  # Real bind fails if the stop was not joined.
            replacement.listen()
            pid_path.write_text(str(new_ui_pid), encoding="ascii")
            return start_info.capture(new_ui_pid, reused=False)

        monkeypatch.setattr(runtime, "_runtime_stop_target", stop_target)
        monkeypatch.setattr(runtime, "spawn_background", spawn_ui)

        result = restart_supervisor._run_restart_job(
            job_id="slow-ui", delay_seconds=0, vibe_path=None, trigger=trigger,
        )
        assert result == 0, runtime.read_json(runtime.get_restart_status_path())

    assert signals == ([signal.SIGTERM, signal.SIGKILL] if frozen_ui else [signal.SIGTERM])
    assert clock >= (5 if frozen_ui else 30)
    assert runtime.read_json(runtime.get_restart_status_path())["state"] == "succeeded"
    assert runtime.read_status()["ui_pid"] == new_ui_pid


@pytest.fixture
def desktop_restart(tmp_path, monkeypatch):
    import psutil

    home = tmp_path / "home"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    paths.ensure_data_dirs()
    root = tmp_path / "runtime" / "tree"
    name = "vibe.cmd" if os.name == "nt" else "vibe"
    old = home / "runtime" / "install-generations" / "old" / "uv" / "tools" / "avibe-os" / "bin" / "vibe"
    stable = tmp_path / "custom bin" / name
    bundled = root / "bin" / name
    for executable in (stable, old, bundled):
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.touch(mode=0o755)
    if os.name == "nt":
        stable.write_bytes(b"@echo off\r\nrem AVIBE_DESKTOP_TRAMPOLINE_V1\r\n")
        original = stable.with_suffix(".exe")
    else:
        stable.write_bytes(b"#!/bin/sh\n# AVIBE_DESKTOP_TRAMPOLINE_V1\n")
        original = stable
    (tmp_path / "desktop-migration.json").write_text(json.dumps({
        "schema_version": 1, "homes": {str(home.resolve()): {"original_launcher": str(original)}},
    }), encoding="utf-8")
    service = {
        "AVIBE_DESKTOP_MANAGED_RUNTIME": "1", "AVIBE_DESKTOP_RUNTIME_ID": "a" * 64,
        "AVIBE_DESKTOP_RUNTIME_ROOT": str(root), "AVIBE_DESKTOP_BACKENDS_ROOT": str(tmp_path / "backends"),
    }
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", os.getpid)
    monkeypatch.setattr(psutil.Process, "environ", lambda self: service)
    monkeypatch.setattr(sys, "argv", [str(old), "restart"])
    monkeypatch.delenv("VIBE_CURRENT_EXECUTABLE", raising=False)
    return service, stable, bundled, old


@pytest.mark.parametrize("case", ["delayed", "agent", "script", "gone", "unknown"])
def test_cli_restart_checks_the_selected_launcher_before_scheduling(desktop_restart, case, monkeypatch, capsys):
    from vibe import cli

    service, stable, _, old = desktop_restart
    selected = old
    if case == "agent":
        selected = stable
        monkeypatch.setenv("VIBE_CURRENT_EXECUTABLE", str(stable))
    elif case == "script":
        service.clear()
    elif case == "gone":
        service["AVIBE_DESKTOP_APP_BUNDLE_DIR"] = str(stable.parent / "removed.app")
    elif case == "unknown":
        def unreadable(self):
            raise PermissionError

        monkeypatch.setattr(runtime.psutil.Process, "environ", unreadable)
    scheduled = []
    monkeypatch.setattr(restart_supervisor, "schedule_restart", lambda **kw: scheduled.append(kw) or {"job_id": "j"})
    delay = 30 if case == "delayed" else 0
    rc = cli._cmd_restart_with_delay(delay)
    if case == "delayed":
        assert scheduled == []
        assert rc == 3
        assert "Nothing was restarted." in capsys.readouterr().err
    else:
        assert rc == 0
        assert scheduled == [{"trigger": "cli", "delay_seconds": delay, "vibe_path": str(selected)}]


@pytest.mark.parametrize("reinstalled", [False, True])
def test_the_named_command_is_not_refused_itself(desktop_restart, reinstalled, monkeypatch, capsys):
    from vibe import cli

    _, stable, bundled, _ = desktop_restart
    if reinstalled:
        stable.write_bytes(b"#!/bin/sh\n# a script installation put back by install.sh\n")
    scheduled = []
    monkeypatch.setattr(restart_supervisor, "schedule_restart", lambda **kw: scheduled.append(kw) or {"job_id": "j"})
    monkeypatch.setenv("PATH", str(stable.parent))
    assert cli.cmd_restart() == 3
    assert not scheduled
    retry = bundled if reinstalled else stable
    assert str(retry) in capsys.readouterr().err.split("Use ")[1].split(" restart.")[0]

    # Both wrappers run the bundle's python -m vibe, but only the trampoline prepends bin to PATH.
    monkeypatch.delenv("VIBE_CURRENT_EXECUTABLE", raising=False)
    monkeypatch.setattr(sys, "argv", ["__main__.py", "restart"])
    monkeypatch.setattr(sys, "executable", str(bundled.parent.parent / "python" / "bin" / "python3"))
    if not reinstalled:
        monkeypatch.setenv("PATH", str(bundled.parent), prepend=os.pathsep)
    assert cli.cmd_restart() == 0
    assert [job["vibe_path"] for job in scheduled] == [str(bundled)]


def test_windows_restart_path_needs_no_shell_specific_syntax_for_plain_paths(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    plain = r"C:\Users\Alice\.local\bin\vibe.cmd"
    assert restart_supervisor._restart_command_path(plain) == plain
    assert restart_supervisor._restart_command_path(r"C:\A B\vibe.cmd") == r"& 'C:\A B\vibe.cmd'"


def test_cli_restart_rechecks_the_interpreter_after_desktop_takeover(desktop_restart, monkeypatch):
    service, stable, _, old = desktop_restart
    desktop = service.copy()
    service.clear()
    monkeypatch.setattr(restart_supervisor.time, "sleep", lambda delay: service.update(desktop))
    monkeypatch.setattr(sys, "executable", str(old.parent / "python"))
    monkeypatch.setattr(restart_supervisor, "_start_runtime_environment_prewarm", lambda: None)
    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda **kw: pytest.fail("stopped after takeover"))
    # The stable path now belongs to Desktop, but this job was already running from the old install.
    rc = restart_supervisor._run_restart_job(job_id="switch", delay_seconds=30, vibe_path=str(stable), trigger="cli")
    assert rc == 3
    status = runtime.read_json(runtime.get_restart_status_path())
    assert status["state"] == "failed" and str(stable) in status["error"]


_DESKTOP_IDENTITY = (
    "AVIBE_DESKTOP_RUNTIME_ID",
    "AVIBE_DESKTOP_MANAGED_RUNTIME",
    "AVIBE_DESKTOP_SHELL",
    "AVIBE_DESKTOP_RUNTIME_ROOT",
    "AVIBE_DESKTOP_BACKENDS_ROOT",
    "AVIBE_DESKTOP_NPM_CLI",
)


@pytest.mark.parametrize(
    ("replaced", "caller", "executable", "successor"),
    [
        # A terminal `vibe restart` of the bundle's own `vibe`.
        ("tagged", "untagged", "bundle", "tagged"),
        # The restart runs other code, which is not that Runtime.
        ("tagged", "untagged", "other", "untagged"),
        # The Runtime being replaced decides, not the caller.
        ("untagged", "tagged", "bundle", "untagged"),
        # With no Runtime process left to read, the caller's identity stands.
        (None, "tagged", "bundle", "tagged"),
        # The service pid now names an unrelated process; the UI still runs.
        ("tagged-ui", "untagged", "bundle", "tagged"),
    ],
)
def test_a_restart_relaunches_the_replaced_runtime_s_desktop_identity(
    monkeypatch, tmp_path, replaced, caller, executable, successor
):
    import subprocess
    from unittest import mock

    from vibe import install_generations

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    paths.ensure_data_dirs()
    bundle = tmp_path / "bundle"
    launch = {
        "AVIBE_DESKTOP_RUNTIME_ID": "a" * 64,
        "AVIBE_DESKTOP_MANAGED_RUNTIME": "1",
        "AVIBE_DESKTOP_SHELL": "1",
        "AVIBE_DESKTOP_RUNTIME_ROOT": str(bundle),
        "AVIBE_DESKTOP_BACKENDS_ROOT": str(tmp_path / "backends"),
        "AVIBE_DESKTOP_NPM_CLI": str(bundle / "tools" / "npm" / "bin" / "npm-cli.js"),
        "VIBE_SHOW_RUNTIME_NODE_BIN": str(bundle / "tools" / "bin" / "node"),
        "PATH": os.pathsep.join([str(bundle / "bin"), str(bundle / "tools" / "bin"), "/usr/bin", "/bin"]),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    terminal = {"PATH": "/usr/local/bin:/usr/bin:/bin", "PYTHONPATH": str(tmp_path / "caller-site")}
    processes = []
    # The fake successor service, 222, and the service lock's owner.
    alive, owners = {222}, {222}

    from tests.fixtures.device_test_helpers import reap_child, register_owned_process

    def spawn(env, *argv):
        runtime_env = {key: value for key, value in os.environ.items() if not key.startswith(("PYTHON", "AVIBE_DESKTOP"))}
        runtime_env.update(env)
        posix = os.name != "nt"
        process = subprocess.Popen(
            [sys.executable, "-c", "import os; os.write(1, b'R'); os.read(0, 1)", *argv],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=runtime_env,
            start_new_session=posix,
        )
        register_owned_process(process, founded_group=posix)
        processes.append(process)
        # A pid alone doesn't mean the fixture interpreter has started. The
        # child signals from its own code and stays alive until stdin closes.
        with process.stdout as ready:
            assert ready.read(1) == b"R", "fixture child exited before signaling readiness"
        alive.add(process.pid)
        return process.pid

    try:
        if replaced in ("tagged", "untagged"):
            service = spawn(launch if replaced == "tagged" else terminal)
            owners.add(service)
            paths.get_runtime_pid_path().write_text(str(service), encoding="utf-8")
        elif replaced == "tagged-ui":
            paths.get_runtime_pid_path().write_text(str(spawn(terminal)), encoding="utf-8")
            ui = spawn(launch, "vibe.ui_server", "run_ui_server")
            paths.get_runtime_ui_pid_path().write_text(str(ui), encoding="utf-8")
            # Record the actual identity reads, not a second sample after the
            # fact. Keep only the key count, never the child's environment.
            ui_probe = {"command": "not read", "environ_keys": "not read"}
            get_command = runtime.get_process_command
            get_environ = restart_supervisor.psutil.Process.environ

            def observed_command(pid):
                command = get_command(pid)
                if pid == ui:
                    ui_probe["command"] = command
                return command

            def observed_environ(process):
                try:
                    environment = get_environ(process)
                except (restart_supervisor.psutil.Error, OSError) as exc:
                    if process.pid == ui:
                        ui_probe["environ_keys"] = type(exc).__name__
                    raise
                if process.pid == ui:
                    ui_probe["environ_keys"] = len(environment)
                return environment

            replace_env = restart_supervisor._replaced_runtime_environ

            def observed_identity_source():
                # Other parts of the job can inspect the same pid later. Only
                # these reads decided which identity the successor inherited.
                with monkeypatch.context() as reads:
                    reads.setattr(runtime, "get_process_command", observed_command)
                    reads.setattr(restart_supervisor.psutil.Process, "environ", observed_environ)
                    return replace_env()

            monkeypatch.setattr(restart_supervisor, "_replaced_runtime_environ", observed_identity_source)
        python = bundle / "python" / "bin" / "python3" if executable == "bundle" else tmp_path / "other" / "python3"
        monkeypatch.setattr(sys, "executable", str(python))
        calls = []
        relaunched = {}

        def start(start_ui=True, **_kwargs):
            relaunched.update(os.environ)
            return _fake_start_runtime(calls)

        monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls))
        monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", start)
        monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
        monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid in alive)
        monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: pid == 222)
        # Holding the service lock is what makes a live pid the service.
        monkeypatch.setattr(runtime, "service_lock_held_by", lambda pid: pid in owners)
        monkeypatch.setattr(runtime, "wait_for_service_ready", lambda *args, **kwargs: 222)
        monkeypatch.setattr(install_generations, "collect_install_generations", lambda launcher: None)
        with mock.patch.dict(os.environ):
            for key in (*_DESKTOP_IDENTITY, "PYTHONDONTWRITEBYTECODE", "PYTHONPATH"):
                os.environ.pop(key, None)
            os.environ.update(launch if caller == "tagged" else terminal)
            rc = restart_supervisor._run_restart_job(job_id="jobidentity", delay_seconds=0, vibe_path=None, trigger="test")
    finally:
        for process in processes:
            reap_child(process, close_stdin=True, grace=0.0, kill_wait=5.0)

    assert rc == 0
    assert calls == ["stop_runtime", "start_runtime"]
    if successor == "tagged":
        for key, value in launch.items():
            if replaced == "tagged-ui" and relaunched.get(key) != value:
                print(f"recorded UI pid={ui}: command={ui_probe['command']!r}, environ_keys={ui_probe['environ_keys']}")
            assert relaunched.get(key) == value, key
        # The terminal's interpreter settings would put other code on the path.
        assert "PYTHONPATH" not in relaunched
    else:
        assert not set(_DESKTOP_IDENTITY) & set(relaunched)


def test_restart_job_uses_lock_holder_when_pidfile_is_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    calls = []

    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda: 111)
    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", lambda start_ui=True, **_kwargs: _fake_start_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_instance_started", lambda pid: pid == 222)

    rc = restart_supervisor._run_restart_job(job_id="joblockowner", delay_seconds=0, vibe_path="/bin/vibe", trigger="test")

    assert rc == 0
    status = runtime.read_json(runtime.get_restart_status_path())
    assert status["old_pid"] == 111
    assert status["new_pid"] == 222


def test_restart_job_prepares_show_runtime_after_service_start(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    paths.get_runtime_pid_path().write_text("111", encoding="utf-8")
    calls = []

    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", lambda start_ui=True, **_kwargs: _fake_start_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "get_restart_command", lambda vibe_path=None: ["/bin/vibe"])
    monkeypatch.setattr(restart_supervisor, "get_restart_environment", lambda vibe_path=None: None)

    def fake_run(command, **kwargs):
        calls.append(("run", command, kwargs.get("env", {}).get("VIBE_RUNTIME_PREPARE_AUTOMATIC")))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(restart_supervisor.subprocess, "run", fake_run)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_instance_started", lambda pid: pid == 222)

    rc = restart_supervisor._run_restart_job(
        job_id="jobruntime",
        delay_seconds=0,
        vibe_path="/bin/vibe",
        trigger="upgrade",
        prepare_show_runtime=True,
    )

    assert rc == 0
    assert calls == [
        "stop_runtime",
        "start_runtime",
        ("run", ["/bin/vibe", "runtime", "prepare", "--strict"], "1"),
    ]
    assert runtime.read_json(runtime.get_restart_status_path())["state"] == "succeeded"


@pytest.mark.parametrize("trigger,expected", [
    ("upgrade", ["fetch", "stop_runtime", "start_runtime"]),
    ("cli", ["stop_runtime", "start_runtime"]),
])
def test_an_update_fetches_its_engine_while_the_old_version_still_answers(monkeypatch, tmp_path, trigger, expected):
    from vibe.model_hub_runtime import installer

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    calls = []

    def fetch(limit_seconds, log):
        calls.append("fetch")
        raise OSError("disk full")  # Whatever goes wrong with it, the restart goes on.

    monkeypatch.setattr(installer, "fetch_packaged_engine", fetch)
    monkeypatch.setattr(restart_supervisor, "_fetch_packaged_engine", _fetch_packaged_engine)
    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", lambda start_ui=True, **_kwargs: _fake_start_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_instance_started", lambda pid: pid == 222)

    assert restart_supervisor._run_restart_job(job_id="jobengine", delay_seconds=0, vibe_path="/bin/vibe", trigger=trigger) == 0
    assert calls == expected


def test_restart_job_schedules_pending_followup_after_success(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    paths.get_runtime_pid_path().write_text("111", encoding="utf-8")
    calls = []
    scheduled: list[dict] = []

    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", lambda start_ui=True, **_kwargs: _fake_start_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_instance_started", lambda pid: pid == 222)

    original_schedule_restart = restart_supervisor.schedule_restart

    def _schedule_restart(**kwargs):
        scheduled.append(kwargs)
        return {"job_id": "followup"}

    restart_supervisor.mark_pending_restart(
        trigger="web-ui-config-pending",
        scope="service",
        reason="restart_in_progress",
        restart_job_id="jobpending",
    )
    monkeypatch.setattr(restart_supervisor, "schedule_restart", _schedule_restart)

    try:
        rc = restart_supervisor._run_restart_job(
            job_id="jobpending",
            delay_seconds=0,
            vibe_path="/bin/vibe",
            trigger="web-ui",
            scope="service",
        )
    finally:
        monkeypatch.setattr(restart_supervisor, "schedule_restart", original_schedule_restart)

    assert rc == 0
    assert scheduled == [
        {
            "delay_seconds": 0.0,
            "vibe_path": "/bin/vibe",
            "trigger": "web-ui-config-pending",
            "scope": "service",
        }
    ]
    assert runtime.read_json(restart_supervisor._pending_restart_path()) is None


def test_restart_job_aborts_when_stop_fails(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    paths.get_runtime_pid_path().write_text("111", encoding="utf-8")
    calls = []

    monkeypatch.setattr(
        restart_supervisor,
        "_stop_runtime_for_restart",
        lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls, service_stopped=False),
    )
    monkeypatch.setattr(restart_supervisor, "_remaining_service_pids_after_stop", lambda **kwargs: [111])
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    monkeypatch.setattr(restart_supervisor.subprocess, "run", lambda *args, **kwargs: calls.append("run"))

    rc = restart_supervisor._run_restart_job(job_id="jobdef", delay_seconds=0, vibe_path="/bin/vibe", trigger="test")

    assert rc == 2
    assert calls == ["stop_runtime"]
    status = runtime.read_json(runtime.get_restart_status_path())
    assert status["ok"] is False
    assert status["state"] == "failed"
    assert "remaining service pid(s): 111" in status["error"]
    assert status["remaining_service_pids"] == [111]


def test_restart_job_continues_when_old_pid_already_exited(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    paths.get_runtime_pid_path().write_text("111", encoding="utf-8")
    calls = []

    monkeypatch.setattr(
        restart_supervisor,
        "_stop_runtime_for_restart",
        lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls, service_stopped=False),
    )
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", lambda start_ui=True, **_kwargs: _fake_start_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    monkeypatch.setattr(restart_supervisor, "_remaining_service_pids_after_stop", lambda **kwargs: [])
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_instance_started", lambda pid: pid == 222)

    rc = restart_supervisor._run_restart_job(job_id="joboldgone", delay_seconds=0, vibe_path="/bin/vibe", trigger="test")

    assert rc == 0
    assert calls == ["stop_runtime", "start_runtime"]
    assert runtime.read_json(runtime.get_restart_status_path())["state"] == "succeeded"


def test_restart_job_does_not_start_while_an_abandoned_installer_tree_survives(monkeypatch, tmp_path):
    from vibe import desktop_backends

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    calls = []

    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", lambda start_ui=True, **_kwargs: _fake_start_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    monkeypatch.setattr(desktop_backends, "reap_abandoned_desktop_backend_installs", lambda: False)

    rc = restart_supervisor._run_restart_job(job_id="jobinstall", delay_seconds=0, vibe_path="/bin/vibe", trigger="test")

    assert rc == 2
    assert calls == ["stop_runtime"]
    status = runtime.read_json(runtime.get_restart_status_path())
    assert status["state"] == "failed"
    assert "desktop backend installer processes did not stop" in status["error"]


def test_restart_job_aborts_when_extra_service_survives_stop(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    calls = []

    monkeypatch.setattr(
        restart_supervisor,
        "_stop_runtime_for_restart",
        lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls, service_stopped=False),
    )
    monkeypatch.setattr(restart_supervisor, "_remaining_service_pids_after_stop", lambda **kwargs: [333])
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", lambda start_ui=True, **_kwargs: _fake_start_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)

    rc = restart_supervisor._run_restart_job(
        job_id="jobextra",
        delay_seconds=0,
        vibe_path="/bin/vibe",
        trigger="test",
    )

    assert rc == 2
    assert calls == ["stop_runtime"]
    status = runtime.read_json(runtime.get_restart_status_path())
    assert status["ok"] is False
    assert status["state"] == "failed"
    assert status["remaining_service_pids"] == [333]
    assert "remaining service pid(s): 333" in status["error"]


def test_restart_job_adopts_slow_starting_service_pid(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    paths.get_runtime_pid_path().write_text("111", encoding="utf-8")
    calls = []

    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    def slow_start_runtime(start_ui=True, **_kwargs):
        calls.append("start_runtime")
        runtime.write_status("starting", "service process is still starting", 222, 333)
        try:
            paths.get_runtime_pid_path().unlink()
        except FileNotFoundError:
            pass
        return restart_supervisor.StartedRuntime(222, 333)

    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", slow_start_runtime)
    # Both halves of the generation this start launched are alive: the status
    # carries a UI pid only for a UI that is still there, so a stub that answered
    # for the service alone would be describing a different machine.
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid in {222, 333})
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: False)
    monkeypatch.setattr(runtime, "wait_for_service_ready", lambda pid, timeout, **kwargs: 222 if pid == 222 else None)

    rc = restart_supervisor._run_restart_job(job_id="jobslow", delay_seconds=0, vibe_path="/bin/vibe", trigger="test")

    assert rc == 0
    status = runtime.read_json(runtime.get_restart_status_path())
    assert status["ok"] is True
    assert status["state"] == "succeeded"
    assert status["new_pid"] == 222
    service_status = runtime.read_status()
    assert service_status["state"] == "running"
    assert service_status["service_pid"] == 222
    assert service_status["ui_pid"] == 333


def test_restart_job_marks_start_runtime_failed(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    paths.get_runtime_pid_path().write_text("111", encoding="utf-8")

    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda stop_ui=True, **_kwargs: _fake_stop_runtime([]))
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    monkeypatch.setattr(
        restart_supervisor,
        "_start_runtime_processes",
        lambda start_ui=True, **_kwargs: (_ for _ in ()).throw(RuntimeError("service refused to start")),
    )

    rc = restart_supervisor._run_restart_job(job_id="jobtimeout", delay_seconds=0, vibe_path="/bin/vibe", trigger="test")

    assert rc == 1
    status = runtime.read_json(runtime.get_restart_status_path())
    assert status["ok"] is False
    assert status["state"] == "failed"
    assert "start runtime failed: service refused to start" in status["error"]
    assert "restart_total_seconds" in status["stage_durations"]


def test_restart_job_waits_for_service_lock_release_before_start(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    paths.get_runtime_pid_path().write_text("111", encoding="utf-8")
    calls = []

    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", lambda start_ui=True, **_kwargs: _fake_start_runtime(calls))

    # The first probe checks that unconfirmed handoff still names the old
    # service; the next two model its lock still held and then released.
    lock_checks = iter([(False, 111), (False, 111), (True, None)])

    def service_instance_lock_available(**kwargs):
        calls.append("lock_available")
        return next(lock_checks)

    monkeypatch.setattr(runtime, "service_instance_lock_available", service_instance_lock_available)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_instance_started", lambda pid: pid == 222)
    monkeypatch.setattr(restart_supervisor.time, "sleep", lambda _seconds: None)

    rc = restart_supervisor._run_restart_job(job_id="joblock", delay_seconds=0, vibe_path="/bin/vibe", trigger="test")

    assert rc == 0
    assert calls == ["lock_available", "stop_runtime", "lock_available", "lock_available", "start_runtime"]
    assert runtime.read_json(runtime.get_restart_status_path())["state"] == "succeeded"


def test_restart_job_fails_when_service_lock_does_not_release(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    paths.get_runtime_pid_path().write_text("111", encoding="utf-8")
    calls = []

    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: False)
    monkeypatch.setattr(
        restart_supervisor,
        "_start_runtime_processes",
        lambda start_ui=True, **_kwargs: (_ for _ in ()).throw(AssertionError("start should wait for lock release")),
    )
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: False)

    rc = restart_supervisor._run_restart_job(job_id="joblockfail", delay_seconds=0, vibe_path="/bin/vibe", trigger="test")

    assert rc == 2
    assert calls == ["stop_runtime"]
    status = runtime.read_json(runtime.get_restart_status_path())
    assert status["state"] == "failed"
    assert "service lock did not release" in status["error"]


def test_start_runtime_processes_starts_service_and_ui(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    calls = []
    config = SimpleNamespace(
        ui=SimpleNamespace(setup_port=5123),
        has_configured_platform_credentials=lambda: True,
    )

    from core.services import settings as settings_service

    def fake_ensure_data_dirs():
        calls.append("ensure_data_dirs")
        paths.get_runtime_dir().mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(paths, "ensure_data_dirs", fake_ensure_data_dirs)
    monkeypatch.setattr(settings_service, "load_config", lambda default_factory=None: calls.append("load_config") or config)
    monkeypatch.setattr(
        runtime,
        "start_service",
        lambda wait_for_ready=True, initial_ready_timeout=5.0, **kwargs: calls.append(
            ("start_service", wait_for_ready, initial_ready_timeout, kwargs)
        )
        or 222,
    )
    monkeypatch.setattr(runtime, "effective_ui_bind_host", lambda cfg: calls.append(("bind_host", cfg)) or "0.0.0.0")
    monkeypatch.setattr(
        runtime,
        "start_ui",
        lambda host, port, wait_for_ready=True, **kwargs: calls.append(
            ("start_ui", host, port, wait_for_ready, kwargs)
        )
        or 333,
    )
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 222)

    started = restart_supervisor._start_runtime_processes()

    assert started.service_pid == 222
    assert started.ui_pid == 333
    assert calls[:2] == ["ensure_data_dirs", "load_config"]
    assert calls[2][:3] == ("start_service", False, 0)
    assert calls[3] == ("bind_host", config)
    assert calls[4][:4] == ("start_ui", "0.0.0.0", 5123, False)
    assert calls[2][3]["launcher"] is None  # This job's own program.
    assert calls[4][4]["launcher"] is None

    status = runtime.read_status()
    # "starting", not "running", and the stubbed lock says the pid is recorded.
    # This helper spawns; it does not observe. Its callers wait for the service's
    # own report and promote the status themselves, so a claim of "running" from
    # here is a claim about a process that has not migrated the database yet.
    assert status["state"] == "starting"
    assert status["service_pid"] == 222
    assert status["ui_pid"] == 333


def test_stop_runtime_for_restart_stops_ui_and_service(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    calls = []
    ui_entered = threading.Event()
    service_entered = threading.Event()

    def stop_ui(timings=None, *, stop_remote_access=True, **_kwargs):
        assert stop_remote_access is False
        calls.append("stop_ui")
        ui_entered.set()
        assert service_entered.wait(timeout=1.0)
        if timings is not None:
            timings["stop_remote_access_seconds"] = 0.01
        return True

    monkeypatch.setattr(runtime, "stop_ui", stop_ui)

    def stop_service(**_kwargs):
        calls.append("stop_service")
        service_entered.set()
        assert ui_entered.wait(timeout=1.0)
        return True

    monkeypatch.setattr(runtime, "stop_service", stop_service)

    ui_stopped, timings, stop_ui_seconds, ui_pid, service_stopped, stop_service_seconds = (
        restart_supervisor._stop_runtime_for_restart()
    )

    assert ui_stopped is True
    assert service_stopped is True
    assert timings["stop_remote_access_seconds"] == 0.01
    assert stop_ui_seconds >= 0
    assert stop_service_seconds >= 0
    assert ui_pid is None
    assert sorted(calls) == ["stop_service", "stop_ui"]


def test_service_only_restart_marks_shutdown_to_preserve_ui(monkeypatch):
    captured = {}

    def stop_service(**kwargs):
        captured.update(kwargs)
        return True

    monkeypatch.setattr(runtime, "stop_service", stop_service)

    assert restart_supervisor._stop_runtime_for_restart(
        stop_ui=False,
        runtime_ids=frozenset({"runtime-a"}),
    )[4] is True
    assert captured == {
        "runtime_ids": frozenset({"runtime-a"}),
        "shutdown_reason": "service_restart",
        "on_signaled": None,
    }


def test_schedule_restart_service_scope_adds_flag(monkeypatch, tmp_path):
    """A service-only restart passes ``--scope service`` to the supervisor job;
    the default ``all`` scope adds no flag (back-compat for CLI/upgrade)."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()

    commands: list[list[str]] = []
    monkeypatch.setattr(restart_supervisor, "get_running_vibe_path", lambda vibe_path=None: "/bin/vibe")
    monkeypatch.setattr(restart_supervisor, "get_restart_environment", lambda vibe_path=None: {"PATH": "/bin"})
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)

    def fake_popen(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(pid=4242)

    monkeypatch.setattr(restart_supervisor.subprocess, "Popen", fake_popen)

    restart_supervisor.schedule_restart(delay_seconds=0, vibe_path="/bin/vibe", trigger="web-ui", scope="service")
    assert "--scope" in commands[-1] and commands[-1][commands[-1].index("--scope") + 1] == "service"

    restart_supervisor.schedule_restart(delay_seconds=0, vibe_path="/bin/vibe", trigger="web-ui")
    assert "--scope" not in commands[-1]


@pytest.mark.parametrize("trigger, online_grace", [("web-ui", 30.0), ("upgrade", 0.0)])
def test_restart_job_service_scope_keeps_ui(monkeypatch, tmp_path, trigger, online_grace):
    """MESSAGE-DELIVERY-359: the grace is online; the stop-to-ready interval is unchanged."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    paths.get_runtime_pid_path().write_text("111", encoding="utf-8")
    calls = []
    captured: dict[str, bool] = {}
    elapsed, online = 0.0, True
    boundaries = []

    def drain(operation, token, *, expected_pid):
        nonlocal elapsed
        assert operation == "prepare" and token == "jobsvc" and expected_pid == 111 and online
        elapsed += 30.0
        return True

    def stub_stop(stop_ui=True, **_kwargs):
        nonlocal elapsed, online
        captured["stop_ui"] = stop_ui
        assert online
        boundaries.append(elapsed)  # Last old-service observation.
        online = False
        elapsed += 0.5
        return _fake_stop_runtime(calls)

    def stub_start(start_ui=True, **_kwargs):
        nonlocal elapsed, online
        captured["start_ui"] = start_ui
        assert not online
        elapsed += 0.75
        online = True
        boundaries.append(elapsed)  # First successor observation.
        return _fake_start_runtime(calls)

    monkeypatch.setattr(restart_supervisor, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: elapsed}))
    monkeypatch.setattr(internal_client, "managed_restart_drain_sync", drain)
    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", stub_stop)
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", stub_start)
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_instance_started", lambda pid: pid == 222)

    rc = restart_supervisor._run_restart_job(
        job_id="jobsvc", delay_seconds=0, vibe_path="/bin/vibe", trigger=trigger, scope="service"
    )

    assert rc == 0
    assert boundaries == [online_grace, online_grace + 1.25]
    # The UI was deliberately left running on both the stop and start sides.
    assert captured == {"stop_ui": False, "start_ui": False}
    status = runtime.read_json(runtime.get_restart_status_path())
    assert status["ok"] is True
    assert status["scope"] == "service"


@pytest.mark.skipif(os.name != "posix", reason="Unix socket crash residue")
@pytest.mark.parametrize("owner, stop_fails", [
    ("dead", False), ("listener_gone", False), ("listener_unread", False), ("listener_unread", True),
    ("replacement", False),
])
def test_restart_job_without_confirmed_handoff(monkeypatch, tmp_path, owner, stop_fails):
    """MESSAGE-DELIVERY-359: a dead or hung controller cannot prevent ordinary restart."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    calls = []
    ipc_calls = []
    transport_errors = []

    def stop(**kwargs):
        result = _fake_stop_runtime(calls)
        if stop_fails:
            raise RuntimeError("could not stop test service")
        return result

    class ShortReadTimeout(httpx.HTTPTransport):
        def handle_request(self, request):
            request.extensions["timeout"]["read"] = 0.1
            try:
                return super().handle_request(request)
            except (httpx.ConnectError, httpx.ReadTimeout) as exc:
                transport_errors.append(type(exc))
                raise

    drain = internal_client.managed_restart_drain_sync

    def observed_drain(operation, *args, **kwargs):
        result = drain(operation, *args, **kwargs)
        ipc_calls.append((operation, result))
        return result

    monkeypatch.setattr(internal_client, "_sync_transport", lambda endpoint: ShortReadTimeout(uds=str(endpoint.socket_path)))
    monkeypatch.setattr(internal_client, "managed_restart_drain_sync", observed_drain)
    monkeypatch.setattr(restart_supervisor, "_start_runtime_environment_prewarm", lambda: None)
    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", stop)
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", lambda **kwargs: _fake_start_runtime(calls))
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_instance_started", lambda pid: pid == 222)
    if owner == "replacement":
        monkeypatch.setattr(runtime, "service_instance_lock_available", lambda: (False, os.getpid()))
    # macOS has a short AF_UNIX path limit. Keep this socket in a test-owned
    # directory separate from pytest's longer AVIBE_HOME path.
    with tempfile.TemporaryDirectory() as root:
        host = PosixUnixSocketHost(Path(root) / "s")
        monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(host.socket_path))
        bound = host.bind()
        try:
            host.publish(bound)
            if owner != "listener_unread":
                bound.listener.close()
            with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as process:
                try:
                    paths.get_runtime_pid_path().write_text(str(process.pid), encoding="utf-8")
                    if owner == "dead":
                        process.kill()
                        process.wait(timeout=5)
                    # Both endpoint records survive; the real IPC client gets
                    # either a refused connection or a listening socket that
                    # nobody accepts or reads.
                    assert internal_client.resolve_control_endpoint().descriptor is not None
                    rc = restart_supervisor._run_restart_job(
                        job_id="job-unreachable", delay_seconds=0, vibe_path="/bin/vibe",
                        trigger="web-ui", scope="service",
                    )
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)
        finally:
            bound.listener.close()

    status = runtime.read_json(runtime.get_restart_status_path())
    if owner == "replacement":
        assert rc == 3
        assert calls == []
        assert status["error"] == "service owner changed before ordinary restart"
        assert ipc_calls == [("prepare", False), ("abort", False)]
    elif not stop_fails:
        assert rc == 0
        assert calls == ["stop_runtime", "start_runtime"]
        assert status["new_pid"] == 222
        assert ipc_calls == [("prepare", False)]
    else:
        assert rc == 2
        assert calls == ["stop_runtime"]
        assert status["error"] == "stop runtime failed: could not stop test service"
        assert ipc_calls == [("prepare", False), ("abort", False)]
    expected_error = httpx.ReadTimeout if owner == "listener_unread" else httpx.ConnectError
    assert transport_errors == [expected_error] * len(ipc_calls)
    assert "not confirmed" in Path(status["log_path"]).read_text(encoding="utf-8")


def test_failed_upgrade_restart_reports_terminal_failure_without_package_rollback(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    paths.get_runtime_pid_path().write_text("111", encoding="utf-8")
    package_commands = []
    calls = []

    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", lambda start_ui=True, **_kwargs: _fake_start_runtime(calls))
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: pid == 222)
    monkeypatch.setattr(runtime, "wait_for_service_ready", lambda pid, timeout, **kwargs: None)
    monkeypatch.setattr(
        restart_supervisor.subprocess,
        "run",
        lambda command, **kwargs: package_commands.append(command),
    )

    rc = restart_supervisor._run_restart_job(
        job_id="job-upgrade-failed",
        delay_seconds=0,
        vibe_path="/bin/vibe",
        trigger="upgrade",
    )

    assert rc == 3
    assert calls == ["stop_runtime", "start_runtime"]
    assert package_commands == []
    status = runtime.read_json(runtime.get_restart_status_path())
    assert status["ok"] is False
    assert status["state"] == "failed"
    assert status["error"] == "service pid 222 did not finish starting"
    assert not any("rollback" in key for key in status)


def test_terminal_restart_failure_does_not_block_a_subsequent_attempt(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    restart_supervisor._write_status(
        {
            "ok": False,
            "job_id": "failed-attempt",
            "state": "failed",
            "trigger": "upgrade",
            "error": "new release failed readiness",
        }
    )
    spawned = []

    monkeypatch.setattr(restart_supervisor, "get_running_vibe_path", lambda vibe_path=None: "/bin/vibe")
    monkeypatch.setattr(restart_supervisor, "get_restart_environment", lambda vibe_path=None: {"PATH": "/bin"})
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)
    monkeypatch.setattr(
        restart_supervisor.subprocess,
        "Popen",
        lambda command, **kwargs: spawned.append(command) or SimpleNamespace(pid=45678),
    )

    admitted = restart_supervisor.schedule_restart(
        delay_seconds=0,
        vibe_path="/bin/vibe",
        trigger="upgrade",
    )

    assert admitted["job_id"] != "failed-attempt"
    assert spawned
    status = runtime.read_json(runtime.get_restart_status_path())
    assert status["job_id"] == admitted["job_id"]
    assert status["state"] == "scheduled"
    assert status["error"] is None


_DESKTOP_ASID = 105819
_SSH_ASID = 106269
_HEALTH = {"ok": True, "service": "vibe-remote-internal", "version": 1}
_HEALTHY = {**_HEALTH, "macos_login_session_state": "healthy"}
_ASKED_HEALTH = ("GET /internal/health",)
_ASKED_TO_RESTART = (*_ASKED_HEALTH, "POST /internal/restart")
_SERVICE_JOB = {"ok": None, "job_id": "seeded-by-service", "state": "scheduled", "supervisor_pid": 999}


def _select_generation(home: Path, launcher: Path, generation: str) -> Path:
    """Leave a stable launcher on one generation of ``home``'s managed install, as a copying activation does."""

    export = home / "runtime" / "install-generations" / generation / "bin" / launcher.name
    export.parent.mkdir(parents=True, exist_ok=True)
    export.write_text(f"#!/bin/sh\n# {generation}\n", encoding="utf-8")
    export.chmod(0o755)
    launcher.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(export, launcher)
    (launcher.parent / f".{launcher.name}.avibe-generation").write_text(str(export.parents[1]), encoding="utf-8")
    return launcher


class _RestartCase(NamedTuple):
    """One caller of ``schedule_restart``, the service it finds, and where the job is seeded."""

    system: str = "Darwin"
    desktop_managed: bool = False
    caller_asid: int | None = _SSH_ASID
    gui_asid: int | None = _DESKTOP_ASID
    # The caller's install: a launcher of the managed generations, the
    # interpreter of the generation an upgrade just activated, or a launcher
    # outside them.
    install: str = "launcher"
    # What ``GET /internal/health`` answers; ``None`` when no service is reachable.
    health: dict | None = _HEALTHY
    # The status ``POST /internal/restart`` answers with, or the failure it raises.
    restart: int | Exception = 200
    handed_over: bool = False
    warned: bool = False
    asked: tuple[str, ...] = ()
    probed: bool = True


@pytest.mark.real_desktop_session_probe
@pytest.mark.parametrize(
    "case",
    [
        pytest.param(_RestartCase(caller_asid=_DESKTOP_ASID), id="in-the-desktop-session"),
        pytest.param(_RestartCase(gui_asid=None), id="no-desktop-session"),
        pytest.param(_RestartCase(caller_asid=None), id="probe-inconclusive"),
        pytest.param(_RestartCase(handed_over=True, asked=_ASKED_TO_RESTART), id="outside-and-service-inside"),
        pytest.param(
            _RestartCase(install="interpreter", handed_over=True, asked=_ASKED_TO_RESTART),
            id="outside-after-activating-a-generation",
        ),
        pytest.param(_RestartCase(install="foreign", warned=True), id="outside-from-an-unmanaged-install"),
        pytest.param(_RestartCase(health=None, warned=True), id="outside-and-no-service"),
        pytest.param(
            _RestartCase(
                health={**_HEALTH, "macos_login_session_state": "stale_login_session"},
                warned=True,
                asked=_ASKED_HEALTH,
            ),
            id="outside-and-service-in-an-ended-session",
        ),
        pytest.param(_RestartCase(health=_HEALTH, warned=True, asked=_ASKED_HEALTH), id="outside-and-service-predates-the-state"),
        pytest.param(
            _RestartCase(health={**_HEALTHY, "desktop_runtime_id": "a" * 64}, warned=True, asked=_ASKED_HEALTH),
            id="outside-and-service-desktop-managed",
        ),
        pytest.param(_RestartCase(restart=404, warned=True, asked=_ASKED_TO_RESTART), id="outside-and-service-predates-the-endpoint"),
        pytest.param(_RestartCase(restart=409, warned=True, asked=_ASKED_TO_RESTART), id="outside-and-service-on-another-generation"),
        pytest.param(
            _RestartCase(restart=httpx.ReadTimeout("no answer"), warned=True, asked=_ASKED_TO_RESTART),
            id="outside-and-request-fails",
        ),
        pytest.param(_RestartCase(system="Linux", probed=False), id="not-macos"),
        pytest.param(_RestartCase(desktop_managed=True, probed=False), id="desktop-managed-runtime"),
    ],
)
def test_a_restart_from_outside_the_desktop_session_is_seeded_by_the_service_inside_it(
    monkeypatch, tmp_path, capsys, case,
):
    """The job joins the login session of whoever seeds it, so only a caller outside hands it over."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    monkeypatch.delenv("VIBE_CURRENT_EXECUTABLE", raising=False)
    monkeypatch.setattr("platform.system", lambda: case.system)
    if case.desktop_managed:
        monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    else:
        monkeypatch.delenv("AVIBE_DESKTOP_MANAGED_RUNTIME", raising=False)
    launcher = _select_generation(tmp_path, tmp_path / "bin" / "vibe", "generation-2")
    foreign = tmp_path / "venv" / "bin" / "vibe"
    foreign.parent.mkdir(parents=True)
    shutil.copy2(launcher, foreign)
    arguments = {
        "delay_seconds": 60.0,
        "vibe_path": str(foreign if case.install == "foreign" else launcher),
        "trigger": "upgrade",
        "scope": "service",
        "prepare_show_runtime": True,
        "python_executable": (
            str(tmp_path / "runtime" / "install-generations" / "generation-2" / "uv" / "tools" / "avibe-os" / "bin" / "python3")
            if case.install == "interpreter"
            else None
        ),
    }
    events: list[str] = []
    probes: list[str] = []
    handed_over: list[dict] = []

    def launchctl_print(command, _timeout):
        target = command[-1]
        probes.append(target)
        asid = case.caller_asid if target.startswith("pid/") else case.gui_asid
        if asid is None:
            return CommandResult(113, f"Could not find domain for {target}")
        session = "" if target.startswith("pid/") else "    session = Aqua\n"
        context = f"    security context = {{\n        uid = 501\n        asid = {asid}\n    }}\n"
        return CommandResult(0, f"{target} = {{\n{session}{context}}}\n")

    monkeypatch.setattr(
        "vibe.macos_session_diagnostics.MacOSSessionProbe",
        partial(
            MacOSSessionProbe,
            service_pid=4242,
            service_uid=501,
            command_runner=launchctl_print,
            console_user_reader=lambda: ("owner", None),
            service_user_reader=lambda uid: ("owner", None),
        ),
    )

    def service(request: httpx.Request) -> httpx.Response:
        events.append(f"{request.method} {request.url.path}")
        if request.url.path == "/internal/health":
            return httpx.Response(200, json=case.health)
        if isinstance(case.restart, Exception):
            raise case.restart
        if case.restart != 200:
            return httpx.Response(case.restart, json={"ok": False})
        handed_over.append(json.loads(request.content))
        return httpx.Response(200, json=_SERVICE_JOB)

    def resolve_endpoint(_socket_path):
        if case.health is None:
            raise internal_client.InternalServerUnavailable("dispatch socket missing")
        return ControlIpcClientEndpoint(transport="unix", socket_path=tmp_path / "dispatch.sock")

    monkeypatch.setattr(internal_client, "_resolve_endpoint", resolve_endpoint)
    monkeypatch.setattr("vibe.internal_client.httpx.HTTPTransport", lambda **kwargs: httpx.MockTransport(service))

    class Lock:
        def __enter__(self):
            events.append("lock-enter")

        def __exit__(self, *_args):
            events.append("lock-exit")

    monkeypatch.setattr(restart_supervisor, "atomic_upgrade_lock", Lock)
    monkeypatch.setattr(restart_supervisor, "get_restart_environment", lambda vibe_path=None: {"PATH": "/bin"})
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)
    monkeypatch.setattr(
        restart_supervisor.subprocess,
        "Popen",
        lambda command, **kwargs: events.append("spawn") or SimpleNamespace(pid=45678),
    )

    result = restart_supervisor.schedule_restart(**arguments)

    # Whoever seeds the job does so while the caller holds activation.
    seeded = () if case.handed_over else ("spawn",)
    assert events == ["lock-enter", *case.asked, *seeded, "lock-exit"]
    assert bool(probes) is case.probed
    warning = capsys.readouterr().err
    if case.handed_over:
        # The service is told when and what to restart and for which generation, and no path.
        assert handed_over == [
            {
                "delay_seconds": 60.0,
                "trigger": "upgrade",
                "scope": "service",
                "prepare_show_runtime": True,
                "generation": "generation-2",
            }
        ]
        assert result == {**_SERVICE_JOB, "handed_over": True}
        assert runtime.read_json(runtime.get_restart_status_path()) is None
    else:
        assert handed_over == []
        assert result["supervisor_pid"] == 45678
        assert "handed_over" not in result
        assert runtime.read_json(runtime.get_restart_status_path())["job_id"] == result["job_id"]
        log = Path(result["log_path"]).read_text(encoding="utf-8")
        assert log.count("outside this Mac's desktop session") == (1 if case.warned else 0)
    assert warning.count("outside this Mac's desktop session") == (1 if case.warned else 0)
    assert ("Keychain" in warning) is case.warned


def test_offline_action_allowlist_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()

    with pytest.raises(ValueError, match="unsupported offline_action"):
        restart_supervisor.schedule_restart(offline_action="rm_rf")

    with pytest.raises(ValueError, match="unsupported offline_action"):
        restart_supervisor._run_restart_job(
            job_id="job-bad-action",
            delay_seconds=0.0,
            vibe_path=None,
            trigger="storage_compact",
            scope="all",
            offline_action="arbitrary_shell",
        )

    with pytest.raises(ValueError, match="unsupported offline_action"):
        restart_supervisor.schedule_handed_over_restart(
            {
                "delay_seconds": 0.5,
                "trigger": "storage_compact",
                "scope": "all",
                "prepare_show_runtime": False,
                "generation": "gen-1",
                "offline_action": "unknown_action",
            }
        )

    with pytest.raises(ValueError, match="requires scope='all'"):
        restart_supervisor.schedule_restart(scope="service", offline_action="storage_compact")


def test_schedule_restart_wires_offline_action_arg(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    calls = {}

    class Lock:
        def __enter__(self):
            return None

        def __exit__(self, *_args):
            return None

    monkeypatch.setattr(restart_supervisor, "get_running_vibe_path", lambda vibe_path=None: "/bin/vibe")
    monkeypatch.setattr(restart_supervisor, "get_restart_environment", lambda vibe_path=None: {"PATH": "/bin"})
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)
    monkeypatch.setattr(restart_supervisor, "atomic_upgrade_lock", Lock)
    monkeypatch.setattr(restart_supervisor, "outside_desktop_session", lambda: False)

    def fake_popen(command, **kwargs):
        calls["command"] = command
        return SimpleNamespace(pid=45999)

    monkeypatch.setattr(restart_supervisor.subprocess, "Popen", fake_popen)

    result = restart_supervisor.schedule_restart(
        delay_seconds=0.5,
        vibe_path="/bin/vibe",
        trigger="storage_compact",
        scope="all",
        offline_action="storage_compact",
    )

    assert result["offline_action"] == "storage_compact"
    idx = calls["command"].index("--offline-action")
    assert calls["command"][idx + 1] == "storage_compact"
    persisted = runtime.read_json(runtime.get_restart_status_path())
    assert persisted["offline_action"] == "storage_compact"

    ran = {}
    monkeypatch.setattr(restart_supervisor, "_run_restart_job", lambda **kwargs: ran.update(kwargs) or 0)
    assert restart_supervisor.main(calls["command"][2:]) == 0
    assert ran["offline_action"] == "storage_compact"


def test_run_restart_job_storage_compact_order_and_vacuum_upgrade(monkeypatch, tmp_path):
    import contextlib
    import sqlite3
    import stat

    from storage.importer import ensure_sqlite_state

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    ensure_sqlite_state()
    db_path = paths.get_sqlite_state_path()

    # Force DB into auto_vacuum=NONE (0) to prove offline compaction upgrades it to INCREMENTAL (2).
    raw = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        raw.execute("PRAGMA auto_vacuum = NONE")
        raw.execute("VACUUM")
        assert int(raw.execute("PRAGMA auto_vacuum").fetchone()[0]) == 0
    finally:
        raw.close()

    events: list[str] = []

    def fake_stop_runtime(stop_ui=True, runtime_ids=frozenset(), *, on_signaled=None):
        assert on_signaled is None  # Offline maintenance cannot tolerate a parked service.
        assert stop_ui is True
        events.append("stop_runtime")
        return True, {}, 0.01, None, True, 0.01

    def fake_wait_lock_release():
        events.append("wait_lock_release")
        return True

    @contextlib.contextmanager
    def fake_offline_maintenance():
        events.append("offline_maintenance_enter")
        try:
            yield
        finally:
            events.append("offline_maintenance_exit")

    def fake_start_runtime(start_ui=True, **kwargs):
        events.append("start_runtime")
        runtime.write_status("running", "pid=222", 222, 333)
        return restart_supervisor.StartedRuntime(222, 333)

    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)
    monkeypatch.setattr(restart_supervisor, "desktop_caller_provenance", lambda: frozenset())
    monkeypatch.setattr(runtime, "desktop_provenance_refusal", lambda **kwargs: None)
    monkeypatch.setattr(restart_supervisor, "_carry_desktop_identity", lambda: "without a desktop identity")
    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", fake_stop_runtime)
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", fake_wait_lock_release)
    monkeypatch.setattr(runtime, "offline_maintenance", fake_offline_maintenance)
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", fake_start_runtime)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid in {222, 333})
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: True)
    monkeypatch.setattr(runtime, "wait_for_service_ready", lambda pid, **kwargs: pid)
    monkeypatch.setattr(runtime, "claim_ready_service", lambda pid, **kwargs: None)
    monkeypatch.setattr("vibe.install_generations.collect_install_generations", lambda *args, **kwargs: None)
    monkeypatch.setattr("vibe.desktop_backends.reap_abandoned_desktop_backend_installs", lambda *args: True)

    code = restart_supervisor._run_restart_job(
        job_id="job-compact-ok",
        delay_seconds=0.0,
        vibe_path=None,
        trigger="storage_compact",
        scope="all",
        offline_action="storage_compact",
    )

    assert code == 0
    assert events == [
        "stop_runtime",
        "wait_lock_release",
        "offline_maintenance_enter",
        "offline_maintenance_exit",
        "start_runtime",
    ]

    raw_after = sqlite3.connect(str(db_path))
    try:
        assert int(raw_after.execute("PRAGMA auto_vacuum").fetchone()[0]) == 2
    finally:
        raw_after.close()

    restart_status = runtime.read_json(runtime.get_restart_status_path())
    assert restart_status["state"] == "succeeded"
    assert restart_status["ok"] is True
    assert "offline_compact_seconds" in restart_status["stage_durations"]
    compact_result = restart_status["compact_result"]
    assert compact_result["ok"] is True
    assert compact_result["status"] == "succeeded"
    assert compact_result["job_id"] == "job-compact-ok"
    assert compact_result["auto_vacuum_after"] == "INCREMENTAL"
    assert isinstance(compact_result["before_bytes"], int) and compact_result["before_bytes"] > 0
    assert isinstance(compact_result["after_bytes"], int) and compact_result["after_bytes"] > 0
    assert compact_result["freed_bytes"] >= 0

    result_path = runtime.get_storage_compact_result_path()
    assert result_path.exists()
    assert stat.S_IMODE(result_path.stat().st_mode) == 0o600
    assert runtime.read_json(result_path) == compact_result


def test_run_restart_job_storage_compact_failure_still_restarts_runtime(monkeypatch, tmp_path):
    import contextlib

    from storage import sqlite_slimming
    from storage.importer import ensure_sqlite_state

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    ensure_sqlite_state()

    started_calls: list[str] = []

    @contextlib.contextmanager
    def fake_offline_maintenance():
        yield

    def failing_run_slim(*args, **kwargs):
        raise RuntimeError("simulated disk full during VACUUM")

    def fake_start_runtime(start_ui=True, **kwargs):
        started_calls.append("started")
        runtime.write_status("running", "pid=222", 222, 333)
        return restart_supervisor.StartedRuntime(222, 333)

    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)
    monkeypatch.setattr(restart_supervisor, "desktop_caller_provenance", lambda: frozenset())
    monkeypatch.setattr(runtime, "desktop_provenance_refusal", lambda **kwargs: None)
    monkeypatch.setattr(restart_supervisor, "_carry_desktop_identity", lambda: "without a desktop identity")
    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda **kwargs: (True, {}, 0.01, None, True, 0.01))
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    monkeypatch.setattr(runtime, "offline_maintenance", fake_offline_maintenance)
    monkeypatch.setattr(sqlite_slimming, "run_slim", failing_run_slim)
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", fake_start_runtime)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid in {222, 333})
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: True)
    monkeypatch.setattr(runtime, "wait_for_service_ready", lambda pid, **kwargs: pid)
    monkeypatch.setattr(runtime, "claim_ready_service", lambda pid, **kwargs: None)
    monkeypatch.setattr("vibe.install_generations.collect_install_generations", lambda *args, **kwargs: None)
    monkeypatch.setattr("vibe.desktop_backends.reap_abandoned_desktop_backend_installs", lambda *args: True)

    code = restart_supervisor._run_restart_job(
        job_id="job-compact-fail",
        delay_seconds=0.0,
        vibe_path=None,
        trigger="storage_compact",
        scope="all",
        offline_action="storage_compact",
    )

    assert code == 0
    assert started_calls == ["started"]
    restart_status = runtime.read_json(runtime.get_restart_status_path())
    assert restart_status["state"] == "succeeded"
    compact_result = restart_status["compact_result"]
    assert compact_result["ok"] is False
    assert compact_result["status"] == "failed"
    assert compact_result["job_id"] == "job-compact-fail"
    assert "simulated disk full during VACUUM" in compact_result["error"]
    assert runtime.read_json(runtime.get_storage_compact_result_path()) == compact_result


def test_run_restart_job_storage_compact_sanitizes_sqlalchemy_error(monkeypatch, tmp_path):
    import contextlib
    import sqlite3

    from sqlalchemy.exc import OperationalError

    from storage import sqlite_slimming
    from storage.importer import ensure_sqlite_state

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()
    ensure_sqlite_state()

    secret = "PRIVATE_CHAT_CONTENT_DO_NOT_LEAK_42"

    @contextlib.contextmanager
    def fake_offline_maintenance():
        yield

    def failing_run_slim(*args, **kwargs):
        raise OperationalError(
            "UPDATE messages SET content_json = ?",
            (secret,),
            sqlite3.OperationalError("database or disk is full"),
        )

    def fake_start_runtime(start_ui=True, **kwargs):
        runtime.write_status("running", "pid=222", 222, 333)
        return restart_supervisor.StartedRuntime(222, 333)

    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)
    monkeypatch.setattr(restart_supervisor, "desktop_caller_provenance", lambda: frozenset())
    monkeypatch.setattr(runtime, "desktop_provenance_refusal", lambda **kwargs: None)
    monkeypatch.setattr(restart_supervisor, "_carry_desktop_identity", lambda: "without a desktop identity")
    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda **kwargs: (True, {}, 0.01, None, True, 0.01))
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    monkeypatch.setattr(runtime, "offline_maintenance", fake_offline_maintenance)
    monkeypatch.setattr(sqlite_slimming, "run_slim", failing_run_slim)
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", fake_start_runtime)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid in {222, 333})
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: True)
    monkeypatch.setattr(runtime, "wait_for_service_ready", lambda pid, **kwargs: pid)
    monkeypatch.setattr(runtime, "claim_ready_service", lambda pid, **kwargs: None)
    monkeypatch.setattr("vibe.install_generations.collect_install_generations", lambda *args, **kwargs: None)
    monkeypatch.setattr("vibe.desktop_backends.reap_abandoned_desktop_backend_installs", lambda *args: True)

    code = restart_supervisor._run_restart_job(
        job_id="job-compact-sqla-fail",
        delay_seconds=0.0,
        vibe_path=None,
        trigger="storage_compact",
        scope="all",
        offline_action="storage_compact",
    )

    assert code == 0
    persisted = runtime.read_json(runtime.get_storage_compact_result_path())
    assert persisted["ok"] is False
    assert persisted["error"] == "OperationalError: database or disk is full"
    assert secret not in persisted["error"]
    assert "UPDATE messages" not in persisted["error"]
    assert len(persisted["error"]) <= 240
    restart_status = runtime.read_json(runtime.get_restart_status_path())
    assert secret not in json.dumps(restart_status)


def test_hand_over_to_service_never_spawns_duplicate_supervisor_for_offline_action(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    paths.ensure_data_dirs()

    class Lock:
        def __enter__(self):
            return None

        def __exit__(self, *_args):
            return None

    monkeypatch.setattr(restart_supervisor, "atomic_upgrade_lock", Lock)
    monkeypatch.setattr(restart_supervisor, "outside_desktop_session", lambda: True)
    monkeypatch.setattr(restart_supervisor, "_job_generation", lambda *args: "generation-2")
    monkeypatch.setattr(restart_supervisor, "get_running_vibe_path", lambda vibe_path=None: "/bin/vibe")
    monkeypatch.setattr(restart_supervisor, "get_restart_environment", lambda vibe_path=None: {"PATH": "/bin"})
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)

    rpc_calls: list[dict] = []
    local_spawns: list[list[str]] = []

    monkeypatch.setattr(
        restart_supervisor.subprocess,
        "Popen",
        lambda cmd, **kwargs: local_spawns.append(cmd) or SimpleNamespace(pid=45680),
    )

    # Case A: older running service does NOT advertise supported_offline_actions ->
    # skips RPC completely and spawns exactly 1 local supervisor (zero duplicates).
    monkeypatch.setattr(
        internal_client,
        "health_identity_sync",
        lambda: {"macos_login_session_state": "healthy", "desktop_runtime_id": None},
    )
    monkeypatch.setattr(
        internal_client,
        "schedule_restart_sync",
        lambda req: rpc_calls.append(req) or {"job_id": "remote-1", "state": "scheduled"},
    )

    res_a = restart_supervisor.schedule_restart(
        delay_seconds=0.5,
        trigger="storage_compact",
        scope="all",
        offline_action="storage_compact",
    )
    assert rpc_calls == []
    assert len(local_spawns) == 1
    assert "--offline-action" in local_spawns[0]
    assert res_a["offline_action"] == "storage_compact"

    # Case B: service advertises supported_offline_actions and returns 200 ->
    # NEVER falls through to spawn a second local supervisor even if payload omits echo.
    local_spawns.clear()
    monkeypatch.setattr(
        internal_client,
        "health_identity_sync",
        lambda: {
            "macos_login_session_state": "healthy",
            "desktop_runtime_id": None,
            "supported_offline_actions": ["storage_compact"],
        },
    )
    res_b = restart_supervisor.schedule_restart(
        delay_seconds=0.5,
        trigger="storage_compact",
        scope="all",
        offline_action="storage_compact",
    )
    assert len(rpc_calls) == 1
    assert rpc_calls[0]["offline_action"] == "storage_compact"
    assert local_spawns == []
    assert res_b["handed_over"] is True
    assert res_b["job_id"] == "remote-1"


def test_stop_pid_polls_at_short_interval_and_checks_alive_before_sigkill(monkeypatch):
    if os.name == "nt":
        pytest.skip("POSIX stop_pid polling test")

    sent_signals: list[int] = []
    sleeps: list[float] = []
    alive_checks = 0
    now = [100.0]

    def fake_alive(_pid: int) -> bool:
        nonlocal alive_checks
        alive_checks += 1
        # Alive on entry check (1), alive on first poll (2), exited right as deadline hits (3)
        return alive_checks <= 2

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(runtime, "pid_alive", fake_alive)
    monkeypatch.setattr(runtime, "write_shutdown_intent", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime, "get_process_command", lambda _pid: "fake-service")
    monkeypatch.setattr(runtime.os, "kill", lambda _pid, sig: sent_signals.append(sig))
    monkeypatch.setattr(runtime.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(runtime.time, "sleep", fake_sleep)

    assert runtime.stop_pid(43210, timeout=0.02) is True
    assert sent_signals == [runtime.signal.SIGTERM]
    assert sleeps == [pytest.approx(0.02)]


def test_wait_for_service_lock_release_uses_short_poll_interval(monkeypatch):
    checks = 0
    sleeps: list[float] = []
    now = [50.0]

    def fake_available():
        nonlocal checks
        checks += 1
        return (checks >= 2, None if checks >= 2 else 1234)

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(runtime, "service_instance_lock_available", fake_available)
    monkeypatch.setattr(restart_supervisor.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(restart_supervisor.time, "sleep", fake_sleep)

    assert restart_supervisor._wait_for_service_lock_release(timeout=1.0) is True
    assert sleeps == [pytest.approx(restart_supervisor._SERVICE_LOCK_RELEASE_POLL_INTERVAL_SECONDS)]


def test_restart_supervisor_prewarms_login_path_concurrently_with_stop(monkeypatch, tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX login-shell prewarm test")

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.delenv(restart_supervisor.DESKTOP_MANAGED_RUNTIME_ENV, raising=False)
    paths.ensure_data_dirs()

    # Both prewarm and stop must run concurrently; a serial flow deadlocks this barrier.
    overlap_barrier = threading.Barrier(2, timeout=3.0)
    events: list[str] = []

    def fake_runtime_env():
        events.append("prewarm_enter")
        overlap_barrier.wait()
        events.append("prewarm_done")
        return dict(os.environ)

    def fake_stop_runtime(**kwargs):
        events.append("stop_enter")
        overlap_barrier.wait()
        events.append("stop_done")
        return (True, {}, 0.01, None, True, 0.01)

    def fake_start_runtime(start_ui=True, **kwargs):
        assert "prewarm_done" in events
        events.append("start_runtime")
        runtime.write_status("running", "pid=222", 222, 333)
        return restart_supervisor.StartedRuntime(222, 333)

    monkeypatch.setattr(runtime, "runtime_environment", fake_runtime_env)
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)
    monkeypatch.setattr(restart_supervisor, "desktop_caller_provenance", lambda: frozenset())
    monkeypatch.setattr(runtime, "desktop_provenance_refusal", lambda **kwargs: None)
    monkeypatch.setattr(restart_supervisor, "_carry_desktop_identity", lambda: "without a desktop identity")
    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", fake_stop_runtime)
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", fake_start_runtime)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid in {222, 333})
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: True)
    monkeypatch.setattr(runtime, "wait_for_service_ready", lambda pid, **kwargs: pid)
    monkeypatch.setattr(runtime, "claim_ready_service", lambda pid, **kwargs: None)
    monkeypatch.setattr("vibe.install_generations.collect_install_generations", lambda *args, **kwargs: None)
    monkeypatch.setattr("vibe.desktop_backends.reap_abandoned_desktop_backend_installs", lambda *args: True)

    code = restart_supervisor._run_restart_job(
        job_id="job-prewarm-overlap",
        delay_seconds=0.0,
        vibe_path=None,
        trigger="cli",
        scope="all",
    )

    assert code == 0
    assert events.index("prewarm_done") < events.index("start_runtime")


def test_restart_supervisor_joins_prewarm_on_early_stop_failure(monkeypatch, tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX login-shell prewarm test")

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.delenv(restart_supervisor.DESKTOP_MANAGED_RUNTIME_ENV, raising=False)
    paths.ensure_data_dirs()

    prewarm_started = threading.Event()
    prewarm_finished = threading.Event()

    def slow_runtime_env():
        prewarm_started.set()
        time.sleep(0.05)
        prewarm_finished.set()
        return dict(os.environ)

    def failing_stop_runtime(**kwargs):
        prewarm_started.wait(timeout=2.0)
        raise RuntimeError("stop failed")

    monkeypatch.setattr(runtime, "runtime_environment", slow_runtime_env)
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)
    monkeypatch.setattr(restart_supervisor, "desktop_caller_provenance", lambda: frozenset())
    monkeypatch.setattr(runtime, "desktop_provenance_refusal", lambda **kwargs: None)
    monkeypatch.setattr(restart_supervisor, "_carry_desktop_identity", lambda: "without a desktop identity")
    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", failing_stop_runtime)

    code = restart_supervisor._run_restart_job(
        job_id="job-prewarm-early-fail",
        delay_seconds=0.0,
        vibe_path=None,
        trigger="cli",
        scope="all",
    )

    assert code == 2
    assert prewarm_finished.is_set()


def test_without_its_database_copy_no_other_program_is_started(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", lambda stop_ui=True, **_kwargs: _fake_stop_runtime(calls))
    monkeypatch.setattr(restart_supervisor, "_start_runtime_processes", lambda *_args, **_kwargs: calls.append("start_runtime"))
    monkeypatch.setattr(restart_supervisor, "_wait_for_service_lock_release", lambda: True)
    switch = SimpleNamespace(program="6735-aaaaaaaaaaaa", prepare=lambda log: None, stopping=lambda: None, stopped=lambda: "no database copy: disk full")

    assert restart_supervisor._run_restart_job(job_id="copy", delay_seconds=0, vibe_path="/bin/vibe", trigger="program", switch=switch) == 2

    status = runtime.read_json(runtime.get_restart_status_path())
    assert calls == ["stop_runtime"] and "no database copy" in json.dumps(status)
    assert "database_copy_seconds" in status["stage_durations"]
