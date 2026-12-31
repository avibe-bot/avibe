"""A spawn either hands its caller a child the caller owns, or leaves no child.

Each test starts a real, long-sleeping child and makes one step between
``Popen`` and the handover fail. Before the rule, every one of them left that
child running with nothing recording it: no pid file, no ``start_info``, so no
rollback could find it. The assertion is on the process itself -- killed and
reaped -- not on a mock having been called.
"""

from __future__ import annotations

import errno
import io
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import process_isolation
from core.watch_protocol import LAST_DELIVERY_ENV, WATCH_ID_ENV
from tests.fake_pid_helpers import fake_pid
from vibe import runtime

MARKER = "avibe-spawn-ownership-probe"


@pytest.mark.parametrize('foreign', [False, True])
@pytest.mark.parametrize('name', ['python.exe', 'pythonw.exe'])
def test_owned_venv_python_uses_real_image_and_keeps_selected_generation(monkeypatch, tmp_path, foreign, name):
    python = tmp_path / 'venv' / 'Scripts' / name
    python.parent.mkdir(parents=True)
    python.touch()
    base = tmp_path / '基础 Python' / name
    base.parent.mkdir()
    base.touch()
    (python.parent.parent / 'pyvenv.cfg').write_text(f'home = {base.parent}\n', encoding='utf-8')
    monkeypatch.setattr(runtime, 'sys', SimpleNamespace(platform='win32', executable=str(tmp_path / 'other' if foreign else python), _base_executable=str(base)))
    env = {'AVIBE_HOME': 'isolated'}
    argv = [str(python), '-c', 'pass']
    assert runtime._owned_python_options(argv, env) == {'executable': str(base), 'env': {**env, '__PYVENV_LAUNCHER__': str(python)}}
    assert argv[0] == str(python) and env == {'AVIBE_HOME': 'isolated'}
    assert runtime._owned_python_options([str(base), '-c', 'pass'], env) == {'env': env}
    base.unlink()
    with pytest.raises(OSError):
        runtime._owned_python_options(argv, env)
    base.mkdir()
    with pytest.raises(OSError):
        runtime._owned_python_options(argv, env)


@pytest.mark.parametrize('failure', ['unreadable', 'relative-home', 'duplicate-home', 'missing-python', 'directory'])
def test_only_the_running_venv_can_keep_its_launcher_when_base_lookup_fails(tmp_path, monkeypatch, caplog, failure):
    """An optional second-hop lookup cannot make a working installation stop launching children."""
    python = tmp_path / 'venv' / 'Scripts' / 'python.exe'
    python.parent.mkdir(parents=True)
    python.touch()
    config = python.parent.parent / 'pyvenv.cfg'
    home = tmp_path / 'base'
    home.mkdir()
    if failure == 'unreadable':
        config.write_bytes(b'home = \xff\n')
    elif failure == 'relative-home':
        config.write_text('home = relative\n', encoding='utf-8')
    elif failure == 'duplicate-home':
        (home / python.name).touch()
        config.write_text(f'home = {home}\n' * 2, encoding='utf-8')
    else:
        config.write_text(f'home = {home}\n', encoding='utf-8')
        if failure == 'directory':
            (home / python.name).mkdir()
    selected = SimpleNamespace(platform='win32', executable=str(python), _base_executable=str(python),
                               prefix=str(config.parent), base_prefix=str(home))
    monkeypatch.setattr(runtime, 'sys', selected)
    argv, env = [str(python), '-IB', '-c', 'pass'], {'AVIBE_HOME': 'isolated'}
    assert runtime._owned_python_options(argv, env) == {'env': {'AVIBE_HOME': 'isolated'}}
    assert [r.levelname for r in caplog.records if r.name == runtime.__name__] == ['WARNING']

    selected.executable = str(tmp_path / 'other' / 'python.exe')
    with pytest.raises(OSError):
        runtime._owned_python_options(argv, env)


@pytest.mark.parametrize('case', [
    'redirector', 'not-parent', 'different-port', 'different-image', 'reused', 'unreadable', 'unknown-image',
])
def test_ui_worker_can_take_over_only_its_own_windows_redirector(tmp_path, monkeypatch, case):
    """A released updater records the waiting venv launcher, not the UI worker.

    A second direct UI must not displace that record. Ordinary spawn tests
    bypass the redirector, so never exercise this two-PID handoff.
    """
    launcher = tmp_path / 'venv' / 'Scripts' / 'python.exe'
    base = tmp_path / 'base' / 'python.exe'
    for image in (launcher, base):
        image.parent.mkdir(parents=True)
        image.touch()
    (launcher.parent.parent / 'pyvenv.cfg').write_text(f'home = {base.parent}\n', encoding='utf-8')
    monkeypatch.setattr(runtime.paths, 'get_runtime_dir', lambda: tmp_path)
    monkeypatch.setattr(runtime, 'sys', SimpleNamespace(platform='win32', executable=str(launcher)))
    command = runtime.ui_server_argv(str(launcher), '127.0.0.1', 5123)
    worker_command = [str(base), *command[1:]]
    if case == 'different-port':
        worker_command[-1] = '5124'
    parent = SimpleNamespace(
        pid=fake_pid(), cmdline=lambda: command, create_time=lambda: 1.0,
        _proc=SimpleNamespace(exe=lambda: str(base if case == 'different-image' else launcher)),
    )
    worker = SimpleNamespace(
        pid=os.getpid(), cmdline=lambda: worker_command, create_time=lambda: 3.0,
        _proc=SimpleNamespace(exe=lambda: str(base)), parent=lambda: None if case == 'not-parent' else parent,
    )
    monkeypatch.setattr(runtime.psutil, 'Process', lambda pid=None: parent if pid == parent.pid else worker)
    monkeypatch.setattr(runtime, 'pid_alive', lambda pid: pid == parent.pid)
    path = runtime.paths.get_runtime_ui_pid_path()
    runtime._write_runtime_pid(path, parent.pid)
    if case == 'reused':
        parent.create_time = lambda: 2.0
    def denied():
        raise runtime.psutil.AccessDenied(parent.pid)

    if case == 'unreadable':
        parent.cmdline = denied
        # Windows has no ps fallback. Never ask the POSIX test host about the simulated parent.
        monkeypatch.setattr(runtime, '_get_process_command_from_ps', lambda pid: None)
    if case == 'unknown-image':
        parent._proc.exe = denied
    if case == 'redirector':
        runtime.register_ui_start()
        assert runtime.recorded_ui_matches(worker.pid)
    else:
        with pytest.raises(RuntimeError, match='refusing duplicate startup'):
            runtime.register_ui_start()
        assert runtime._RuntimePidRecord.read(path).start_token == '1.0'
        assert path.read_text() == str(parent.pid)


@pytest.mark.parametrize('launcher_as_base', [False, True])
def test_background_spawn_and_all_its_helpers_are_windowless_without_desktop_markers(monkeypatch, tmp_path, launcher_as_base):
    """The owning spawn boundary applies its policy to the entire child tree."""
    monkeypatch.setattr(process_isolation, "os", SimpleNamespace(name="nt", environ={}))
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(runtime.paths, "get_runtime_dir", lambda: tmp_path / "runtime")
    monkeypatch.setattr(runtime, "get_working_dir", lambda: tmp_path)
    python = tmp_path / 'tool' / 'Scripts' / 'python.exe'
    base = tmp_path / 'machine' / 'python.exe'
    for path in (python, base):
        path.parent.mkdir(parents=True)
        path.touch()
    (python.parent.parent / 'pyvenv.cfg').write_text(f'home = {base.parent}\n', encoding='utf-8')
    # A service launched directly with the venv's argv[0] can report the redirector
    # as its own base. Both log sinks and the next worker still need direct handles.
    monkeypatch.setattr(runtime, 'sys', SimpleNamespace(
        platform='win32', executable=str(python), _base_executable=str(python if launcher_as_base else base),
        prefix=str(python.parent.parent), base_prefix=str(base.parent),
    ))
    spawned = []

    def popen(args, **kwargs):
        child = SimpleNamespace(stdin=io.BytesIO())
        spawned.append((child, args, kwargs))
        return child

    monkeypatch.setattr(runtime.subprocess, "Popen", popen)
    (tmp_path / "Temp").mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "install"))
    child = runtime._spawn_owned_process([str(python), '-m', 'fixture'], "stdout.log", "stderr.log", None)

    assert len(spawned) == 3, 'two log sinks and the owned worker'
    assert child is spawned[-1][0]
    for _, argv, kwargs in spawned:
        assert kwargs["env"]["TMPDIR"] == str(tmp_path / "Temp")
        assert argv[0] == kwargs['env']['__PYVENV_LAUNCHER__'] == str(python)
        assert kwargs['executable'] == str(base)
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
        assert kwargs["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP


class _Spawned(list):
    """The probe children, plus the log sinks started for them."""

    def __init__(self) -> None:
        super().__init__()
        self.sinks: list[subprocess.Popen] = []


@pytest.fixture
def spawned(monkeypatch, tmp_path: Path):
    """Every real child started with the probe marker, still inspectable afterwards.

    The spy is a real ``Popen`` subclass, so the log sinks and the child are
    started exactly as in production; it only keeps a handle the code under test
    would otherwise have dropped with its exception.
    """

    monkeypatch.setattr(runtime.paths, "get_runtime_dir", lambda: tmp_path / "runtime")
    children = _Spawned()
    real_popen = subprocess.Popen

    class SpyPopen(real_popen):
        def __init__(self, args, *rest, **kwargs):
            super().__init__(args, *rest, **kwargs)
            if any(MARKER in str(argument) for argument in args):
                children.append(self)
            elif "vibe.log_sink" in args:
                children.sinks.append(self)

    monkeypatch.setattr(runtime.subprocess, "Popen", SpyPopen)
    yield children
    for child in [*children, *children.sinks]:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def _sleeper() -> list[str]:
    return [sys.executable, "-c", "import time; time.sleep(60)", MARKER]


def _assert_killed_and_reaped(children: list[subprocess.Popen]) -> None:
    assert len(children) == 1, f"expected exactly one probe child, got {children}"
    child = children[0]
    assert child.returncode is not None, f"pid={child.pid} was left running after its spawn failed"
    assert not runtime.pid_alive(child.pid)


def _assert_log_sinks_released(spawned: _Spawned) -> None:
    """Every parent-side handle was closed, so each sink saw end-of-file and exited."""

    assert len(spawned.sinks) == 2, f"expected the two log sinks, got {spawned.sinks}"
    for sink in spawned.sinks:
        assert sink.wait(timeout=10) is not None


def test_a_child_whose_pid_record_cannot_be_written_does_not_survive(spawned, tmp_path: Path) -> None:
    # A real write failure: where the record's directory should be is a file.
    (tmp_path / "not-a-directory").write_text("", encoding="utf-8")
    pid_path = tmp_path / "not-a-directory" / "vibe-ui.pid"

    with pytest.raises(OSError):
        runtime.spawn_background(_sleeper(), pid_path, "ui_stdout.log", "ui_stderr.log")

    _assert_killed_and_reaped(spawned)
    assert not pid_path.exists()
    _assert_log_sinks_released(spawned)


class _HandleThatFailsToClose:
    """A parent-side handle whose close releases the descriptor, then raises.

    That is what a buffered file does when its final flush fails: the
    descriptor is gone, the error still propagates. ``Popen`` only needs
    ``fileno()`` from it.
    """

    def __init__(self, real) -> None:
        self._real = real

    def fileno(self) -> int:
        return self._real.fileno()

    def close(self) -> None:
        already_closed = self._real.closed
        self._real.close()
        if not already_closed:
            raise OSError(errno.EIO, "injected: closing the parent's spawn handle failed")


@pytest.mark.parametrize("failing_handle", ["stdin", "stdout_sink", "stderr_sink"])
def test_a_child_whose_parent_handles_cannot_be_closed_does_not_survive(
    spawned, monkeypatch, tmp_path: Path, failing_handle: str
) -> None:
    real_sinks = runtime._spawn_runtime_log_sinks  # noqa: SLF001

    def sinks_with_one_failing_close(stdout_path, stderr_path):
        stdout_sink, stderr_sink = real_sinks(stdout_path, stderr_path)
        target = {"stdout_sink": stdout_sink, "stderr_sink": stderr_sink}.get(failing_handle)
        if target is not None:
            target.stdin = _HandleThatFailsToClose(target.stdin)
        return stdout_sink, stderr_sink

    monkeypatch.setattr(runtime, "_spawn_runtime_log_sinks", sinks_with_one_failing_close)
    if failing_handle == "stdin":
        real_open = open

        def open_with_failing_devnull(file, *rest, **kwargs):
            handle = real_open(file, *rest, **kwargs)
            return _HandleThatFailsToClose(handle) if file == runtime.os.devnull else handle

        monkeypatch.setattr(runtime, "open", open_with_failing_devnull, raising=False)
    pid_path = tmp_path / "vibe-ui.pid"

    with pytest.raises(OSError) as raised:
        runtime.spawn_background(_sleeper(), pid_path, "ui_stdout.log", "ui_stderr.log")

    assert raised.value.errno == errno.EIO
    _assert_killed_and_reaped(spawned)
    # The handles close before the record, so a failed close never names a
    # process that was then killed.
    assert not pid_path.exists()
    _assert_log_sinks_released(spawned)


def test_a_service_whose_reservation_cannot_be_written_does_not_survive(
    spawned, monkeypatch, tmp_path: Path
) -> None:
    launcher = _marked_service(tmp_path, monkeypatch)

    def disk_full(pid: int) -> None:
        raise OSError(errno.ENOSPC, "injected: no space left for the service reservation")

    monkeypatch.setattr(runtime, "_record_service_pid_reservation", disk_full)
    start_info = runtime.ProcessStartInfo()

    with pytest.raises(OSError) as raised:
        runtime.start_service(wait_for_ready=False, start_info=start_info, launcher=launcher)

    assert raised.value.errno == errno.ENOSPC
    _assert_killed_and_reaped(spawned)
    # Nothing is recorded as created, and nothing is left for a reaper thread.
    assert start_info.pid is None
    assert spawned[0].pid not in runtime._SERVICE_START_PROCESSES  # noqa: SLF001


class _InterruptedCapture(runtime.ProcessStartInfo):
    """A signal that lands after the child's record is written, before its capture.

    It notes what the record said at that moment, so a test can show the
    intrusion came where it was aimed rather than earlier.
    """

    def __init__(self, record: Path) -> None:
        super().__init__()
        self.record = record
        self.record_at_intrusion: str | None = None

    def capture(self, pid: int, *, reused: bool) -> int:
        self.record_at_intrusion = self.record.read_text(encoding="utf-8")
        raise KeyboardInterrupt


def _marked_interpreter(tmp_path: Path) -> Path:
    """A stand-in UI interpreter that only sleeps, named so the spy can see it."""

    interpreter = tmp_path / f"{MARKER}-python"
    interpreter.write_text("#!/bin/sh\nexec sleep 60\n", encoding="utf-8")
    interpreter.chmod(0o755)
    return interpreter


def test_a_ui_interrupted_between_its_record_and_its_capture_does_not_survive(spawned, tmp_path: Path) -> None:
    launcher = runtime.ServiceLauncher(python=str(_marked_interpreter(tmp_path)), main="unused")
    pid_path = runtime.paths.get_runtime_ui_pid_path()
    start_info = _InterruptedCapture(pid_path)

    with pytest.raises(KeyboardInterrupt):
        runtime.start_ui("127.0.0.1", 5123, wait_for_ready=False, start_info=start_info, launcher=launcher)

    _assert_killed_and_reaped(spawned)
    assert start_info.record_at_intrusion == str(spawned[0].pid)
    # The record goes with the child, and nothing was captured as created.
    assert not pid_path.exists()
    assert start_info.pid is None
    _assert_log_sinks_released(spawned)


def _marked_service(tmp_path: Path, monkeypatch) -> runtime.ServiceLauncher:
    # The service launch has no free argument slot, so the entry point's own
    # name is what marks it.
    script = tmp_path / f"{MARKER}.py"
    script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    # The real service a developer has running must not be seen as the holder.
    monkeypatch.setattr(runtime, "extra_service_process_pids", lambda **kwargs: [])
    monkeypatch.setattr(runtime, "maybe_systemd_scope_prefix", lambda: [])
    return runtime.ServiceLauncher(python=sys.executable, main=str(script))


@pytest.mark.skipif(os.name != 'posix', reason='POSIX restart barrier')
def test_aborting_parked_service_reaps_the_child_and_releases_both_sinks(spawned, tmp_path, monkeypatch):
    # Ordinary spawn rollback does not exercise the longer lifetime between
    # spawning a parked child and abandoning it after a failed stop.
    launcher = _marked_service(tmp_path, monkeypatch)
    monkeypatch.setattr(runtime, 'current_service_launcher', lambda: launcher)
    monkeypatch.setattr(runtime, 'systemd_scope_possible', lambda: False)
    parked = runtime.ServicePrewarm()
    try:
        parked.start()
        assert parked.pid == spawned[0].pid
        parent_fds = parked.go, parked.ack
        assert not any(os.get_inheritable(fd) for fd in parent_fds)
    finally:
        parked.abort()
    for fd in parent_fds:
        with pytest.raises(OSError) as closed:
            os.fstat(fd)
        assert closed.value.errno == errno.EBADF
    _assert_killed_and_reaped(spawned)
    _assert_log_sinks_released(spawned)


def test_a_service_interrupted_between_its_reservation_and_its_capture_does_not_survive(
    spawned, monkeypatch, tmp_path: Path
) -> None:
    launcher = _marked_service(tmp_path, monkeypatch)
    reservation = runtime.paths.get_runtime_pid_path()
    start_info = _InterruptedCapture(reservation)

    with pytest.raises(KeyboardInterrupt):
        runtime.start_service(wait_for_ready=False, start_info=start_info, launcher=launcher)

    _assert_killed_and_reaped(spawned)
    assert start_info.record_at_intrusion == str(spawned[0].pid)
    assert not reservation.exists()
    assert start_info.pid is None
    assert spawned[0].pid not in runtime._SERVICE_START_PROCESSES  # noqa: SLF001
    _assert_log_sinks_released(spawned)


def test_a_child_that_could_not_be_confirmed_dead_keeps_its_record(spawned, monkeypatch, tmp_path: Path) -> None:
    # A kill that did not take leaves a live child; withdrawing its record too
    # would leave it running with nothing that names it.
    monkeypatch.setattr(runtime, "discard_spawned_child", lambda process: None)
    launcher = runtime.ServiceLauncher(python=str(_marked_interpreter(tmp_path)), main="unused")
    pid_path = runtime.paths.get_runtime_ui_pid_path()

    with pytest.raises(KeyboardInterrupt):
        runtime.start_ui(
            "127.0.0.1", 5123, wait_for_ready=False, start_info=_InterruptedCapture(pid_path), launcher=launcher
        )

    assert len(spawned) == 1
    assert spawned[0].poll() is None
    assert pid_path.read_text(encoding="utf-8") == str(spawned[0].pid)


@pytest.mark.parametrize("marker", [None, "AVIBE_SESSION_ID", WATCH_ID_ENV, "RUNNER_TEMP"])
def test_resident_temp_keeps_owner_directory_but_not_session_scratch(monkeypatch, tmp_path, marker):
    root = tmp_path / "system"
    nested = root / "installer"
    nested.mkdir(parents=True)
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(runtime, "_POSIX_TEMP_ROOT", root)
    keep = {"AVIBE_HOME": "isolated", "PATH": "tools", "HTTPS_PROXY": "proxy"}
    caller = {**keep, "TMPDIR": str(tmp_path), "TMP": str(nested), "TEMP": str(tmp_path / "missing")}
    if marker:
        caller[marker] = str(tmp_path)
    if marker == "RUNNER_TEMP":
        keep[marker] = caller[marker]
    original = caller.copy()
    assert runtime.independent_process_env(caller) == {
        **keep, "TMPDIR": str(root if marker else tmp_path), "TMP": str(root), "TEMP": str(root),
    }
    assert caller == original


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX user directory permissions")
@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_log_sink_drops_session_scratch(monkeypatch, tmp_path, platform):
    from core import avault_verification

    root = tmp_path / "system"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform=platform, executable=sys.executable))
    monkeypatch.setattr(avault_verification, "sys", runtime.sys)
    monkeypatch.setattr(runtime, "_POSIX_TEMP_ROOT", root)
    monkeypatch.setattr(runtime.os, "confstr", lambda key: str(root) if key == 65537 else None)
    monkeypatch.setenv("AVIBE_SESSION_ID", "session")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(runtime, "get_working_dir", lambda: tmp_path)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: kwargs["env"])
    assert runtime._spawn_runtime_log_sink(tmp_path / "log")["TMPDIR"] == str(root)


@pytest.mark.parametrize("noexec", [False, True])
def test_resident_temp_does_not_force_an_unusable_linux_root(monkeypatch, tmp_path, noexec):
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(runtime, "_POSIX_TEMP_ROOT", tmp_path)
    monkeypatch.setattr(runtime.os, "ST_NOEXEC", 8, raising=False)
    monkeypatch.setattr(runtime.os, "statvfs", lambda _: SimpleNamespace(f_flag=8 if noexec else 0), raising=False)
    monkeypatch.setattr(runtime.os, "access", lambda *_: noexec)
    env = {"RUNNER_TEMP": str(tmp_path), "TMPDIR": str(tmp_path / "install")}
    assert runtime.independent_process_env(env) == env


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX user directory permissions")
@pytest.mark.parametrize("failure", ["error", "none", "missing", "public", "denied", "absent"])
def test_bad_darwin_temp_leaves_environment_intact(monkeypatch, tmp_path, failure, caplog):
    from core import avault_verification

    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(avault_verification, "sys", runtime.sys)
    root = tmp_path / "system"
    if failure == "public":
        root.mkdir()
        root.chmod(0o755)
    elif failure == "denied":
        root.mkdir(mode=0o700)
        monkeypatch.setattr(runtime.os, "access", lambda *_: False)

    def confstr(key):
        if failure == "error":
            raise OSError
        return None if failure == "none" else str(root)

    if failure == "absent":
        monkeypatch.delattr(runtime.os, "confstr", raising=False)
    else:
        monkeypatch.setattr(runtime.os, "confstr", confstr, raising=False)
    env = {"RUNNER_TEMP": str(tmp_path), "TMPDIR": str(tmp_path)}
    assert runtime.independent_process_env(env) == env
    assert len([r for r in caplog.records if r.name == runtime.__name__]) == 1


def test_windows_resident_temp_is_case_insensitive_and_requires_a_local_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="win32"))
    env = {"RUNNER_TEMP": str(tmp_path), "LocalAppData": str(tmp_path)}
    assert runtime.independent_process_env(env) == env
    for local in (None, "relative", str(tmp_path), r"\\server\share"):
        caller = {"RUNNER_TEMP": str(tmp_path), "Temp": str(tmp_path)}
        if local:
            caller["LocalAppData"] = local
        assert runtime.independent_process_env(caller) == caller
    root = tmp_path / "Temp"
    root.mkdir()
    caller = {**env, "Temp": str(tmp_path)}
    assert runtime.independent_process_env(caller) == {**env, "Temp": str(root)}
    reparse = SimpleNamespace(st_mode=root.stat().st_mode, st_file_attributes=0x400)
    original_lstat = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda p: reparse if p == root else original_lstat(p))
    assert runtime.independent_process_env(caller) == caller


def test_a_process_avibe_owns_is_not_told_it_is_the_watch_that_started_it():
    """A restart issued from inside a waiter left every Agent shell holding that Watch's id.

    The service inherited it and handed it on, so a waiter script run by hand
    refused to seed its state: it took itself for a managed Watch.
    """
    waiter_environment = {
        WATCH_ID_ENV: "wat_1", LAST_DELIVERY_ENV: "3", "AVIBE_HOME": "/home/avibe",
        process_isolation.PROCESS_HOME_ENV: "/caller", process_isolation.PROCESS_IDENTITY_ENV: "parent",
    }

    assert runtime.independent_process_env(waiter_environment) == {"AVIBE_HOME": "/home/avibe"}
