"""Record-based stops never signal a different execution. Only test-owned children run here."""
import io
import json
import os
import signal
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from config import paths
from tests.fake_pid_helpers import fake_pid
from vibe import restart_supervisor, runtime
from tests.fixtures.ready_child import READY_SLEEP, SLEEPER_ARGS, ready_child


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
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


@pytest.mark.parametrize("role", ["service", "ui"])
@pytest.mark.parametrize("legacy", [True, False])
def test_foreign_pid_survives_restart_stop(home, monkeypatch, role, legacy):
    path = paths.get_runtime_pid_path() if role == "service" else paths.get_runtime_ui_pid_path()
    with ready_child(SLEEPER_ARGS, home) as foreign:
        if legacy:
            path.write_text(str(foreign.pid), encoding="utf-8")
        else:
            # Simulate the kernel recycling this number since publication.
            with monkeypatch.context() as m:
                m.setattr(runtime, "process_start_token", lambda pid: "previous boot:previous start")
                runtime._write_runtime_pid(path, foreign.pid)
        reads = []
        if role == "ui":
            if legacy:
                # Observe the decision's actual input, not a second read after the stop.
                real_cmdline = runtime.psutil.Process.cmdline

                def observe(process):
                    if process.pid != foreign.pid:
                        return real_cmdline(process)
                    try:
                        args = real_cmdline(process)
                    except (runtime.psutil.Error, OSError) as exc:
                        reads.append(type(exc).__name__)
                        raise
                    reads.append("readable-mismatch" if args and args[1:] == SLEEPER_ARGS
                                 else "unexpected-argv" if args else "empty")
                    return args

                monkeypatch.setattr(runtime.psutil.Process, "cmdline", observe)
            restart_supervisor._stop_ui_for_restart(frozenset())
        else:
            # Selection saw the former owner; its observation is not signal authority.
            monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda: foreign.pid)
            restart_supervisor._stop_service_for_restart(frozenset())
        diagnostic = f"recorded pid={foreign.pid}, stop cmdline={reads or 'not read'}"
        assert foreign.poll() is None, diagnostic
        if role == "service" and legacy and sys.platform == "linux":
            assert path.read_text() == str(foreign.pid)  # Unconfirmed live service, not a known dead generation.
        else:
            assert not path.exists(), diagnostic
        if legacy and role == "ui":
            assert reads == ["readable-mismatch"], diagnostic


@pytest.mark.parametrize("platform", ["darwin", "win32"])
@pytest.mark.parametrize("case", ["foreign", "denied", "denied-with-extra", "stamped", "extra", "ui", "same", "dead"])
def test_stop_requires_this_home_even_when_the_entry_matches(tmp_path, monkeypatch, platform, case, caplog, capsys):
    # A and B run the very same checkout. C's free lock and stale record
    # must not authorize a stop of B, even if its birth token also matches.
    current = tmp_path / "C"
    monkeypatch.setenv("AVIBE_HOME", str(current))
    paths.get_runtime_dir().mkdir(parents=True, exist_ok=True)
    a, b = fake_pid(), fake_pid(1)
    argv = ["python", str(runtime.get_service_main_path())]
    if case == "ui":
        argv = runtime.ui_server_argv("python", "127.0.0.1", 5123)
    homes = {a: tmp_path / "A", b: current if case == "same" else tmp_path / "B"}
    if case == "denied-with-extra":
        homes[a] = current  # A verified local extra must not hide an unresolved reservation.

    def environment(pid):
        if pid == b and case.startswith("denied"):
            raise runtime.psutil.AccessDenied(pid)
        return {"AVIBE_HOME": str(homes[pid])}

    def process(pid):
        if pid == b and case == "dead":
            raise runtime.psutil.NoSuchProcess(pid)
        return SimpleNamespace(pid=pid, info={"pid": pid, "cmdline": argv}, environ=lambda: environment(pid),
                               cmdline=lambda: argv, cwd=lambda: str(tmp_path), is_running=lambda: True)

    signals = []
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(runtime.psutil, "Process", process)
    visible = [process(a)] if case == "dead" else [process(a), process(b)]
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda **_: visible)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == a or (pid == b and case != "dead"))
    monkeypatch.setattr(runtime, "process_start_token", lambda pid: f"birth-{pid}")
    monkeypatch.setattr(runtime, "stop_pid", lambda pid, **kw: signals.append(pid) or True)
    path = paths.get_runtime_ui_pid_path() if case == "ui" else paths.get_runtime_pid_path()
    if case in {"stamped", "ui"}:
        runtime._write_runtime_pid(path, b)
    elif case == "extra":
        # The scan observed an earlier execution. Recheck the process selected for signalling.
        monkeypatch.setattr(runtime, "extra_service_process_pids", lambda **_: [b])
    else:
        path.write_text(str(b))
    from vibe import cli

    owner = runtime.resolve_service_owner_pid()
    if case in {"foreign", "denied", "stamped"}:
        assert cli._pid_file_points_to_live_process(path) is (case == "denied")
    if case == "ui":
        stopped = runtime.stop_ui(stop_remote_access=False)
    else:
        stopped, _ = restart_supervisor._stop_service_for_restart(frozenset())
    assert signals == {"same": [b], "denied-with-extra": [a]}.get(case, [])
    assert owner == (b if case == "same" else None)
    assert stopped is (case in {"same", "ui"})
    assert path.exists() is case.startswith("denied")
    if case in {"foreign", "denied", "stamped"}:
        assert restart_supervisor._remaining_service_pids_after_stop() == ([b] if case == "denied" else [])
    if case == "denied":
        from vibe import desktop_backends, ui_server

        assert "home_unproved" in caplog.text
        assert ui_server._stop_runtime_process_or_error(path, "service") == (False, "service did not stop")
        monkeypatch.setattr(runtime, "stop_ui", lambda **_: False)
        monkeypatch.setattr(runtime, "desktop_service_lock_presence", lambda **_: None)
        monkeypatch.setattr(desktop_backends, "reap_abandoned_desktop_backend_installs", lambda: True)
        monkeypatch.setattr(cli, "_stop_opencode_server", lambda *_: False)
        assert cli._execute_home_stop(provenance=frozenset(), refuse_desktop_managed=False, check_provenance=False) == 2
        assert (
            f"ERROR: Process {b} is recorded in this home's pid file but could not be shown to belong to this Avibe home, so it was left running."
            in capsys.readouterr().err
        )
        assert signals == []


@pytest.mark.skipif(os.name == "nt", reason="Windows normalizes case separately")
def test_home_alias_follows_the_volumes_case_policy(tmp_path, monkeypatch):
    actual, alias = tmp_path / "Home", tmp_path / "home"
    actual.mkdir()
    try:
        alias.mkdir()
        same = False
    except FileExistsError:
        same = True
    monkeypatch.setenv("AVIBE_HOME", str(actual))
    proc = SimpleNamespace(environ=lambda: {"AVIBE_HOME": str(alias)})
    assert runtime._process_home_matches_current(proc) is same


@pytest.mark.skipif(os.name == "nt", reason="test child holds a POSIX flock")
def test_conflicting_home_does_not_forget_a_live_lock_owner(home, monkeypatch, caplog):
    # A home renamed while its service runs can disagree with the original
    # environment. That doesn't make the live holder a stale pidfile.
    script = (
        "import fcntl, json, os\n"
        "lock = open('runtime/service.lock', 'w')\n"
        "fcntl.flock(lock, fcntl.LOCK_EX)\n"
        "json.dump({'pid': os.getpid()}, lock)\n"
        "lock.flush()\n"
    )
    path = paths.get_runtime_pid_path()
    with ready_child(["-c", script + READY_SLEEP], home) as child:
        runtime._record_service_pid_reservation(child.pid)
        assert runtime.service_lock_held_by(child.pid)
        monkeypatch.setattr(runtime, "_process_home_matches_current", lambda *a, **kw: False)
        monkeypatch.setattr(runtime, "stop_pid", lambda *a, **kw: pytest.fail("conflicting proofs must refuse"))
        assert not runtime.stop_service()
        assert path.read_text() == str(child.pid) and child.poll() is None
        assert "home_unproved" in caplog.text


@pytest.mark.parametrize("lease", ["owner", "recycled", "free", "lost-owner"])
def test_stop_rechecks_home_when_the_environment_is_unavailable(home, monkeypatch, lease):
    # Also exercise selection races: this stop selected the owner before
    # the lock was released, or the PID was inherited by another service.
    pid = fake_pid()
    path = paths.get_runtime_pid_path()
    path.write_text(str(pid))
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda: pid)
    monkeypatch.setattr(runtime, "pid_alive", lambda _: True)
    monkeypatch.setattr(runtime, "process_start_token", lambda _: "now")
    monkeypatch.setattr(runtime.psutil, "Process", lambda _: SimpleNamespace(
        cmdline=lambda: ["python", str(runtime.get_service_main_path())], cwd=lambda: str(home),
        environ=lambda: {}, is_running=lambda: True,
    ))
    signals = []
    monkeypatch.setattr(runtime, "stop_pid", lambda target, **_: signals.append(target) or True)
    with runtime.get_service_lock_path().open("w+") as lock:
        if lease != "free":
            assert runtime._take_lock_file(lock)
        json.dump({"pid": pid + (lease == "lost-owner"), "start_token": "then" if lease == "recycled" else "now"}, lock)
        lock.flush()
        assert runtime.stop_service() is (lease == "owner")
    assert signals == ([pid] if lease == "owner" else [])
    assert path.exists() is (lease != "owner")


@pytest.mark.parametrize("unreadable", ["empty", "denied"])
def test_legacy_ui_stop_keeps_unverifiable_live_record(home, monkeypatch, unreadable):
    path = paths.get_runtime_ui_pid_path()
    with ready_child(SLEEPER_ARGS, home) as foreign:
        path.write_text(str(foreign.pid), encoding="utf-8")
        real_cmdline = runtime.psutil.Process.cmdline
        reads = []

        def cannot_verify(process):
            if process.pid != foreign.pid:
                return real_cmdline(process)
            reads.append(process.pid)
            if unreadable == "empty":
                return []
            raise runtime.psutil.AccessDenied(process.pid)

        monkeypatch.setattr(runtime.psutil.Process, "cmdline", cannot_verify)
        stopped, *_ = restart_supervisor._stop_ui_for_restart(frozenset())
        assert not stopped and reads == [foreign.pid]
        assert foreign.poll() is None
        assert path.read_text() == str(foreign.pid)


@pytest.mark.skipif(os.name == "nt", reason="models Linux procfs and pidfd signals")
@pytest.mark.parametrize("evidence,refusal", [
    ("holder", None), ("package-entry", None), ("other-home", "holder_mismatch"),
    ("different-holder", "holder_mismatch"), ("reused", "generation_mismatch"),
    ("unavailable", "listing_unavailable"), ("readable-foreign", "holder_mismatch"),
    ("stale-pidfile", "holder_mismatch"), ("maintenance", "role_unproved"),
    ("symlink", "unsafe_lock_path"), ("hardlink", "unsafe_lock_path"),
    ("ancestor-proc", "namespace_mismatch"), ("different-device", "holder_mismatch"),
    ("generation-changed", "generation_mismatch"), ("signal-denied", "signal_unavailable"),
    ("docker-entry", None), ("restricted-relative", "role_unproved"), ("fd-mismatch", "descriptor_mismatch"),
    ("recorded-extra", None), ("free-foreign", "home_unproved"), ("desktop-takeover", "desktop_managed"),
])
def test_restricted_legacy_stop_requires_this_homes_live_service(home, monkeypatch, caplog, evidence, refusal):
    # Model the Linux kernel boundary, not the stop decision. A real 3.2.10
    # home has a decimal pidfile AND a separate service.lock birth token.
    from pathlib import Path

    pid = fake_pid()
    path = paths.get_runtime_pid_path()
    recorded = pid + 1 if evidence == "stale-pidfile" else pid
    path.write_text(str(recorded))
    lock = runtime.get_service_lock_path()
    lock.write_text(json.dumps({"pid": pid, "start_token": "boot:11"}))
    other = home / "other.lock"
    other.touch()
    if evidence in {"symlink", "hardlink"}:
        lock.replace(other)
        if evidence == "symlink":
            lock.symlink_to(other)
        else:
            os.link(other, lock)
    st = (other if evidence in {"other-home", "readable-foreign", "stale-pidfile"} else lock).stat()
    major = os.major(st.st_dev) + (evidence == "different-device")
    inode = f"{major:02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"
    holder = pid + 1 if evidence == "different-holder" else pid
    kernel_row = f"1: FLOCK ADVISORY WRITE {holder} {inode} 0 EOF\n"
    original_open = Path.open
    fd_dir = home / "fd"
    fd_dir.mkdir()
    (fd_dir / "3").symlink_to(other if evidence == "fd-mismatch" else lock)
    scandir = os.scandir

    def scan(path):
        if str(path) == f"/proc/{pid}/fd":
            if evidence in {"fd-mismatch", "package-entry"}:
                return scandir(fd_dir)
            raise PermissionError
        return scandir(path)

    def open_path(path, *args, **kwargs):
        if str(path) == "/proc/self/status":
            ns = f"{os.getpid()}\t{os.getpid()}" if evidence == "ancestor-proc" else str(os.getpid())
            return io.BytesIO(f"NSpid:\t{ns}\n".encode())
        if str(path) == "/proc/locks":
            if evidence == "unavailable":
                raise PermissionError
            return io.StringIO(kernel_row)
        return original_open(path, *args, **kwargs)

    def denied():
        raise runtime.psutil.AccessDenied(pid)

    signals = []
    # Model contention as well as /proc/locks: a free lock exercises the
    # separate environment proof, not the restricted holder path below.
    held = lock.open("r")
    if evidence != "free-foreign":
        assert runtime._take_lock_file(held)
    read_fd, write_fd = os.pipe()
    try:
        monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform="linux"))
        monkeypatch.setattr(os, "scandir", scan)
        monkeypatch.setattr(Path, "open", open_path)
        monkeypatch.setattr(os, "pidfd_open", lambda target: os.dup(read_fd) if target == pid else pytest.fail(), raising=False)

        def send(fd, sig):
            if evidence == "signal-denied":
                raise PermissionError
            signals.append((os.fstat(fd), sig))

        monkeypatch.setattr(signal, "pidfd_send_signal", send, raising=False)
        monkeypatch.setattr(os, "kill", lambda *_: pytest.fail("numeric PID must not receive a signal"))
        monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda: pid)
        if evidence == "ancestor-proc":
            # Owner and an independently selected, unstamped extra. Namespace
            # mismatch must refuse BOTH, not just the first candidate.
            monkeypatch.setattr(runtime, "extra_service_process_pids", lambda **_: [pid + 2])
        elif evidence == "recorded-extra":
            monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda: None)
            monkeypatch.setattr(runtime, "extra_service_process_pids", lambda **_: [pid])
        monkeypatch.setattr(runtime, "pid_alive", lambda target: target in {pid, pid + 2} and not signals)
        monkeypatch.setattr(runtime, "get_process_command", lambda _: None)
        tokens = iter(["boot:11", "boot:12"])
        monkeypatch.setattr(runtime, "process_start_token", lambda _: next(tokens) if evidence == "generation-changed"
                            else "boot:12" if evidence == "reused" else "boot:11")
        argv = ["python", "-m", "vibe.service_main"]
        if evidence == "maintenance":
            argv = ["python", "-m", "vibe.cli", "maintenance"]
        elif evidence == "package-entry":
            entry = home / "vibe/service_main.py"
            entry.parent.mkdir()
            entry.touch()
            (entry.parent / "runtime.py").touch()
            argv = ["python", "-IB", str(entry), "service-argument"]
        elif evidence in {"docker-entry", "restricted-relative"}:
            for marker in ("main.py", "core/controller.py", "vibe/runtime.py"):
                (home / marker).parent.mkdir(exist_ok=True)
                (home / marker).touch()
            argv = ["python", "main.py"]
        cwd_readable = evidence in {"readable-foreign", "stale-pidfile", "docker-entry", "recorded-extra"}
        monkeypatch.setattr(runtime.psutil, "Process", lambda target: SimpleNamespace(
            cmdline=lambda: argv,
            cwd=(lambda: str(home)) if target != pid or cwd_readable else denied,
            environ=lambda: {"AVIBE_HOME": str(other if evidence == "free-foreign" else home)},
            is_running=lambda: True, send_signal=lambda sig: signals.append((None, sig)),
        ))
        if evidence == "desktop-takeover":
            managed = iter([False, True])
            monkeypatch.setattr(runtime, "_process_is_desktop_managed", lambda *a, **kw: next(managed))
            with pytest.raises(runtime.DesktopManagedStopRefused):
                runtime.stop_service(refuse_desktop_managed=True)
            assert signals == [] and path.read_text() == str(recorded)
        elif refusal is None:
            assert runtime.stop_service()
            assert signals == [(None if evidence == "recorded-extra" else os.fstat(read_fd), signal.SIGTERM)]
            assert not path.exists()
        else:
            assert not runtime.stop_service()
            assert signals == []
            assert path.read_text() == str(recorded)
            assert refusal in caplog.text
    finally:
        held.close()
        os.close(read_fd)
        os.close(write_fd)


@pytest.mark.parametrize("record_kind", ["legacy", "current", "stale", "foreign"])
def test_service_stop_checks_generation_even_when_entry_matches(home, monkeypatch, record_kind):
    # The released checkout entry form, with an inert tree instead of a live service.
    for marker in ("vibe/runtime.py", "core/controller.py"):
        (home / marker).parent.mkdir(exist_ok=True)
        (home / marker).touch()
    (home / "main.py").write_text(READY_SLEEP, encoding="utf-8")
    path = paths.get_runtime_pid_path()
    if record_kind == "foreign":
        monkeypatch.setenv("AVIBE_HOME", str(home / "elsewhere"))
    with ready_child([str(home / "main.py")], home) as service:
        if record_kind in {"legacy", "foreign"}:
            path.write_text(str(service.pid), encoding="utf-8")
        elif record_kind == "stale":
            with monkeypatch.context() as m:
                m.setattr(runtime, "process_start_token", lambda pid: "former service")
                runtime._record_service_pid_reservation(service.pid)
        else:
            runtime._record_service_pid_reservation(service.pid)
        if record_kind == "foreign":
            # Even a genuine-looking checkout entry has no authority over this home.
            assert not runtime.stop_service()
            assert service.poll() is None
            assert not path.exists()
            return
        assert runtime.stop_service()
        if record_kind == "stale":
            assert service.poll() is None
        else:
            service.wait(timeout=5)
        assert not path.exists()


@pytest.mark.parametrize("docker", [True, False])
def test_legacy_ui_stop_recognizes_released_entry(home, docker, monkeypatch):
    # Default-home UIs inherit neither AVIBE_HOME nor the service-only markers.
    monkeypatch.delenv("AVIBE_HOME")
    monkeypatch.delenv(runtime.SHUTDOWN_INTENT_ENV, raising=False)
    monkeypatch.delenv("VIBE_DISABLE_STDOUT_LOGGING", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: home / ".avibe")
    paths.get_runtime_dir().mkdir(parents=True, exist_ok=True)
    (home / "vibe").mkdir()
    (home / "vibe/__init__.py").touch()
    (home / "vibe/ui_server.py").write_text(
        f"def run_ui_server(host, port):\n    {READY_SLEEP}\n", encoding="utf-8"
    )
    argv = ["-c", "\nfrom vibe.ui_server import run_ui_server\nrun_ui_server('0.0.0.0', 5123)\n"] if docker else (
        runtime.ui_server_argv(sys.executable, "127.0.0.1", 5123)[1:]
    )
    with ready_child(argv, home) as ui:
        path = paths.get_runtime_ui_pid_path()
        path.write_text(str(ui.pid), encoding="utf-8")
        assert runtime.stop_ui(stop_remote_access=False)
        ui.wait(timeout=5)
        assert not path.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows terminates via a single process handle")
def test_pid_reuse_after_term_does_not_escalate(home, monkeypatch):
    with ready_child(SLEEPER_ARGS, home) as proc:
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
