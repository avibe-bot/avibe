from __future__ import annotations

import asyncio
import errno
import logging
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from core import process_isolation, watch_worker
from core.process_isolation import (
    KILL_SIGNAL,
    PROCESS_IDENTITY_ENV,
    PersistedProcessIdentity,
    ProcessIdentity,
    capture_spawned_process_identity,
    fingerprint_process_marker,
    inspect_process_identity,
    isolated_subprocess_kwargs,
    new_process_identity_marker,
    process_group_exists,
    process_group_identity_status,
    process_identity_matches,
    process_identity_recycled,
    process_identity_subprocess_env,
    probe_process_liveness,
    processes_carrying_marker,
    reap_marked_processes,
    reap_orphaned_process_tree,
    signal_process_tree,
    terminate_process_group_by_pgid,
    terminate_process_tree_by_pid,
)

TEST_MARKER = "test-worker-marker"
TEST_FINGERPRINT = fingerprint_process_marker(TEST_MARKER)


def _live_identity(
    *,
    pid: int = 12345,
    create_time: float = 123.0,
    worker_fingerprint: str | None = TEST_FINGERPRINT,
) -> ProcessIdentity:
    return ProcessIdentity(
        pid=pid,
        create_time=create_time,
        worker_fingerprint=worker_fingerprint,
    )


def _persisted_identity(
    *,
    pid: int = 12345,
    create_time: float = 123.0,
    worker_fingerprint: str = TEST_FINGERPRINT,
) -> PersistedProcessIdentity:
    return PersistedProcessIdentity(
        pid=pid,
        create_time=create_time,
        worker_fingerprint=worker_fingerprint,
    )


def test_isolated_subprocess_kwargs_start_new_session_on_posix() -> None:
    if os.name == "nt":
        assert "creationflags" in isolated_subprocess_kwargs()
    else:
        assert isolated_subprocess_kwargs() == {"start_new_session": True}


@pytest.mark.skipif(os.name != "nt", reason="Windows console allocation")
def test_background_console_program_opens_no_console_window() -> None:
    """The desktop starts the service with no console, so a console child would open its own window."""
    probe = "import ctypes; print(ctypes.windll.kernel32.GetConsoleWindow())"
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
        **isolated_subprocess_kwargs(console=False),
    )
    assert result.stdout.strip() == "0"


@pytest.mark.parametrize("marker", ["AVIBE_DESKTOP_SHELL", "AVIBE_DESKTOP_MANAGED_RUNTIME"])
@pytest.mark.parametrize("value", [None, "", "0", "false", "off", "1", "true", "yes", "on", " TRUE "])
@pytest.mark.parametrize("console", [True, False])
def test_windows_console_policy_preserves_cli_default_and_hides_desktop_children(
    monkeypatch: pytest.MonkeyPatch, marker: str, value: str | None, console: bool
) -> None:
    desktop_env = {}
    if value is not None:
        desktop_env[marker] = value
    # Replace only this module's os reference: changing os.name globally can
    # make pathlib and pytest select Windows implementations on a POSIX host.
    monkeypatch.setattr(process_isolation, "os", SimpleNamespace(name="nt", environ=desktop_env))
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)

    kwargs = isolated_subprocess_kwargs() if console else isolated_subprocess_kwargs(console=False)

    flags = kwargs["creationflags"]
    assert flags & subprocess.CREATE_NEW_PROCESS_GROUP
    desktop_managed = value is not None and value.strip().lower() in {"1", "true", "yes", "on"}
    assert bool(flags & subprocess.CREATE_NO_WINDOW) == (desktop_managed or not console)


def test_process_identity_reads_inherited_worker_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    process = SimpleNamespace(
        create_time=lambda: 123.0,
        environ=lambda: {PROCESS_IDENTITY_ENV: TEST_MARKER},
    )
    monkeypatch.setattr("core.process_isolation.psutil.Process", lambda _pid: process)

    identity = inspect_process_identity(12345)

    assert identity == _live_identity()


@pytest.mark.parametrize("birth, marker, expected", [
    ("boot:7", TEST_FINGERPRINT, "alive"),
    ("boot:8", TEST_FINGERPRINT, "gone"),
    ("boot:7", None, "unknown"),
    ("boot:7", fingerprint_process_marker("other"), "unknown"),
    (None, TEST_FINGERPRINT, "unknown"),
])
def test_writer_requires_both_stable_birth_and_launch_marker(monkeypatch, birth, marker, expected):
    # Mere pid occupancy (the ACP vacancy check) cannot decide whether a
    # surviving writer still owns this conversation or the pid was reused.
    from vibe import runtime

    process = SimpleNamespace(status=lambda: psutil.STATUS_RUNNING)
    live = _live_identity(create_time=124.0, worker_fingerprint=marker)
    monkeypatch.setattr(process_isolation, "_open_process_identity", lambda pid: (process, live))
    monkeypatch.setattr(runtime, "process_start_token", lambda pid: birth)
    payload = dict(process_isolation.serialize_process_identity(_persisted_identity()), birth="boot:7")
    assert process_isolation.writer_state(payload) == expected
    assert process_isolation.writer_state(dict(payload, birth=None)) == "unknown"


@pytest.mark.parametrize("case", ["ok", "reused", "unreadable", "marker", "foreign", "still_owned", "no_parent_birth"])
@pytest.mark.parametrize("platform", ["linux", "linux-no-pidfd", "darwin", "win32"])
def test_orphan_signal_checks_after_pinning_pid(monkeypatch, case, platform):
    # A liveness read before opening a pidfd can't authorize the subsequent
    # signal. A replacement can even have inherited our launch marker.
    from dataclasses import replace
    from vibe import runtime

    events = []
    payload = dict(process_isolation.serialize_process_identity(_persisted_identity()),
                   birth="boot:7", parent_pid=56789, parent_birth="boot:1")
    process = SimpleNamespace(status=lambda: psutil.STATUS_RUNNING, ppid=lambda: 1)

    def token(pid):
        if pid == 56789:
            return {"still_owned": "boot:1", "no_parent_birth": None}.get(case, "boot:91")
        assert pid == 12345
        events.append("birth")
        return {"reused": "boot:8", "unreadable": None}.get(case, "boot:7")

    live = replace(_live_identity(), other_home=case == "foreign",
                   worker_fingerprint=None if case == "marker" else TEST_FINGERPRINT)
    monkeypatch.setattr(runtime, "process_start_token", token)
    monkeypatch.setattr(process_isolation, "_open_process_identity", lambda pid: (process, live))
    monkeypatch.setattr(process_isolation, "probe_process_liveness", lambda pid: "alive")
    import ctypes

    def send(handle, sig):
        events.append(("signal", handle, sig))
        return True

    def pin(pid):
        events.append(("open", pid))
        return 81

    def close(handle):
        events.append(("close", handle))

    kernel = SimpleNamespace(OpenProcess=lambda flags, inherit, pid: pin(pid), TerminateProcess=send,
                             WaitForSingleObject=lambda *args: 0, CloseHandle=close)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: kernel, raising=False)
    monkeypatch.setattr(process_isolation, "sys", SimpleNamespace(platform=platform.split("-")[0]))
    ops = SimpleNamespace(close=close, getpid=lambda: 45678, kill=send)
    signals = SimpleNamespace()
    if platform == "linux":
        ops.pidfd_open, signals.pidfd_send_signal = pin, send
    monkeypatch.setattr(process_isolation, "os", ops)
    monkeypatch.setattr(process_isolation, "signal", signals)
    assert process_isolation.signal_orphan(payload, signal.SIGTERM) is (case == "ok")
    pinned = platform in ("linux", "win32")
    if pinned:
        assert events.pop(0) == ("open", 12345) and events.pop() == ("close", 81)
    if case == "ok":
        assert events == ["birth", ("signal", 81 if pinned else 12345,
                                    1 if platform == "win32" else signal.SIGTERM)]
    else:
        assert not any(event[0] == "signal" for event in events)


@pytest.mark.parametrize("stage", ["open", "send"])
@pytest.mark.parametrize("error", [errno.ENOSYS, errno.EPERM, errno.ESRCH, errno.EMFILE])
@pytest.mark.parametrize("still_owned", [True, False])
def test_orphan_signal_on_linux_without_kernel_pidfd(monkeypatch, stage, error, still_owned):
    # Python can expose both functions even when a syscall is unavailable.
    # The PID may change hands after opening the fd but before falling back.
    from vibe import runtime

    events = []
    target = dict(pid=12345, parent_pid=56789, parent_birth="boot:1")

    def attempt(operation):
        events.append(operation)
        if operation == stage:
            raise OSError(error, operation)
        return 81

    def check(owner):
        assert owner == target
        events.append("verify")
        return "alive" if still_owned or stage not in events else "gone"

    monkeypatch.setattr(runtime, "process_start_token", lambda pid: "boot:91")
    monkeypatch.setattr(process_isolation, "writer_state", check)
    monkeypatch.setattr(process_isolation, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(process_isolation, "os", SimpleNamespace(
        pidfd_open=lambda pid: attempt("open"), close=lambda fd: events.append(("close", fd)),
        getpid=lambda: 45678, kill=lambda pid, sig: events.append(("kill", pid, sig))))
    monkeypatch.setattr(process_isolation, "signal", SimpleNamespace(pidfd_send_signal=lambda fd, sig: attempt("send")))
    assert process_isolation.signal_orphan(target, signal.SIGTERM) is (still_owned and error == errno.ENOSYS)
    expected = ["open"] if stage == "open" else ["open", "verify", "send", ("close", 81)]
    if error == errno.ENOSYS:
        expected.append("verify")
        if still_owned:
            expected.append(("kill", 12345, signal.SIGTERM))
    assert events == expected


def test_probe_tells_an_empty_pid_apart_from_one_it_cannot_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The three answers must stay three, because callers act oppositely on two of them.

    ``inspect_process_identity`` folds "gone" and "could not look" into ``None``,
    which is right for deciding whether to signal and wrong for deciding whether to
    DISCARD the record that names the process: only an empty pid means there is
    nothing left to keep a handle for.
    """

    assert probe_process_liveness(os.getpid()) == "alive"
    assert probe_process_liveness(0) == "gone"
    assert probe_process_liveness(-1) == "gone"

    def _raise(exc: BaseException):
        def _factory(_pid: int):
            raise exc

        return _factory

    monkeypatch.setattr(
        "core.process_isolation.psutil.Process", _raise(psutil.NoSuchProcess(12345))
    )
    assert probe_process_liveness(12345) == "gone"

    monkeypatch.setattr(
        "core.process_isolation.psutil.Process", _raise(ProcessLookupError())
    )
    assert probe_process_liveness(12345) == "gone"

    # A process that is there but unreadable: an exhausted fd table on the way into
    # ``/proc``, or a platform refusing ``create_time``.
    monkeypatch.setattr(
        "core.process_isolation.psutil.Process", _raise(OSError(24, "Too many open files"))
    )
    assert probe_process_liveness(12345) == "unknown"

    monkeypatch.setattr(
        "core.process_isolation.psutil.Process", _raise(psutil.AccessDenied(12345))
    )
    assert probe_process_liveness(12345) == "unknown"


@pytest.mark.parametrize("exit_error", [psutil.NoSuchProcess(12345), ProcessLookupError()])
def test_reap_does_not_count_exit_during_identity_read_as_termination(
    monkeypatch: pytest.MonkeyPatch, exit_error: BaseException,
) -> None:
    """Creation time can still be readable when the environment says it exited.

    In particular, Windows can retain an exited process object after Popen.wait.
    Recovery must not turn that exit into an unreadable live identity, then
    mistake the termination helper's already-gone success for a fresh reap.
    """
    reads = []

    def exited_environment():
        raise exit_error

    def open_process(pid):
        reads.append(pid)
        if len(reads) == 1:
            return SimpleNamespace(create_time=lambda: 123.0, environ=exited_environment)
        raise psutil.NoSuchProcess(pid)

    monkeypatch.setattr(process_isolation.psutil, "Process", open_process)
    monkeypatch.setattr(process_isolation, "process_group_exists", lambda *_args: False)

    assert reap_orphaned_process_tree(
        logging.getLogger(__name__), "already stopped worker", expected_identity=_persisted_identity(),
    ) == "gone"
    assert reads == [12345], "a conclusively exited leader must not enter PID termination"


def test_identity_keeps_an_unreadable_environment_distinct_from_an_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def denied_environment():
        raise psutil.AccessDenied(12345)

    process = SimpleNamespace(create_time=lambda: 123.0, environ=denied_environment)
    monkeypatch.setattr(process_isolation.psutil, "Process", lambda _pid: process)

    assert probe_process_liveness(12345) == "alive"
    assert inspect_process_identity(12345) == ProcessIdentity(
        pid=12345, create_time=123.0, worker_fingerprint=None, marker_readable=False, home_readable=False,
    )


_LEADER_THAT_LEAVES_A_CHILD = (
    "import os, subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3600)'])\n"
    "sys.stdout.write(f'{child.pid}\\n')\n"
    "sys.stdout.flush()\n"
    "time.sleep(0.5)\n"
    "os._exit(0)\n"
)


def test_reaping_an_orphan_follows_the_group_its_leader_left_behind() -> None:
    """An empty pid is not an empty tree, so it cannot be where the reap stops.

    A supervisor started with ``start_new_session`` leads the group ``pgid == pid``,
    and on POSIX that group outlives it: kill the supervisor -- an OOM kill, a fault
    in its own code -- and the backup or migration under it keeps running in a group
    nothing else names. A recovery pass that reads the free pid as proof the tree was
    reaped then drops the only record of it, and the survivor runs to completion
    unowned while the next fire starts a second one beside it.
    """

    if os.name == "nt":
        pytest.skip("process groups outliving their leader is POSIX-specific")

    marker = new_process_identity_marker()
    leader = subprocess.Popen(  # noqa: S603 - fixed argv, test-owned
        [os.path.abspath(sys.executable), "-c", _LEADER_THAT_LEAVES_A_CHILD],
        stdout=subprocess.PIPE,
        text=True,
        env=process_identity_subprocess_env(marker),
        **isolated_subprocess_kwargs(),
    )
    child_pid: int | None = None
    try:
        identity = capture_spawned_process_identity(leader.pid, marker)
        assert identity is not None
        assert leader.stdout is not None
        child_pid = int(leader.stdout.readline().strip())
        assert leader.wait(timeout=15) == 0, "the leader did not exit on its own"

        # The state under test: leader reaped, its group still occupied by the work.
        assert probe_process_liveness(leader.pid) == "gone"
        assert os.getpgid(child_pid) == leader.pid
        assert process_group_exists(leader.pid, logging.getLogger(__name__), "test group")

        outcome = reap_orphaned_process_tree(
            logging.getLogger(__name__),
            "test orphan",
            expected_identity=identity,
        )

        assert outcome == "reaped", (
            "the surviving child was left running and its identity was about to be "
            f"discarded as spent: {outcome}"
        )
        assert not psutil.pid_exists(child_pid) or _is_reaped(child_pid), (
            "the child outlived a reap that reported success"
        )
    finally:
        if child_pid is not None:
            with suppress(ProcessLookupError, PermissionError):
                os.kill(child_pid, KILL_SIGNAL)
        with suppress(Exception):
            leader.kill()
        with suppress(Exception):
            leader.wait(timeout=5)
        if leader.stdout is not None:
            leader.stdout.close()


def _is_reaped(pid: int) -> bool:
    """Whether a pid that still exists is only a zombie awaiting its parent."""
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.Error:
        return True


def test_reaping_an_orphan_keeps_a_group_it_cannot_identify() -> None:
    """A group it cannot vouch for is neither killed nor forgotten.

    Signalling a pgid whose members carry no recognizable marker is the coin flip on
    an unrelated process group that the identity check exists to refuse -- but
    "refused to signal" is not "nothing there", so the record has to survive for a
    later pass rather than being retired as spent.
    """

    if os.name == "nt":
        pytest.skip("process groups outliving their leader is POSIX-specific")

    logger = logging.getLogger(__name__)
    identity = _persisted_identity(pid=4242)
    signalled: list[int] = []

    def _never_reached(pgid, *_args, **_kwargs) -> bool:
        signalled.append(pgid)
        return True

    with pytest.MonkeyPatch.context() as patched:
        def no_leader(pid):
            raise psutil.NoSuchProcess(pid)

        patched.setattr(process_isolation, "_open_process_identity", no_leader)
        patched.setattr("core.process_isolation.process_group_exists", lambda *_a, **_k: True)
        patched.setattr(
            "core.process_isolation.process_group_identity_status",
            lambda *_a, **_k: "unknown",
        )
        patched.setattr(
            "core.process_isolation.terminate_process_group_by_pgid", _never_reached
        )

        assert reap_orphaned_process_tree(
            logger, "test orphan", expected_identity=identity
        ) == "unconfirmed"
        assert signalled == [], "an unidentifiable group was signalled anyway"

        # A group whose members all carry SOME OTHER tree's marker is ours no longer.
        patched.setattr(
            "core.process_isolation.process_group_identity_status",
            lambda *_a, **_k: "mismatch",
        )
        assert reap_orphaned_process_tree(
            logger, "test orphan", expected_identity=identity
        ) == "gone"
        assert signalled == [], "a recycled pgid was signalled"


def test_process_identity_survives_exec_transition() -> None:
    if os.name == "nt":
        pytest.skip("exec transition is POSIX-specific")

    async def _run() -> None:
        marker = new_process_identity_marker()
        process = await asyncio.create_subprocess_exec(
            os.path.abspath(sys.executable),
            str(Path(watch_worker.__file__).resolve()),
            env=process_identity_subprocess_env(marker),
            stdin=asyncio.subprocess.PIPE,
            **isolated_subprocess_kwargs(),
        )
        try:
            expected = capture_spawned_process_identity(process.pid, marker)
            assert expected is not None
            assert process.stdin is not None
            process.stdin.write(
                watch_worker.encode_watch_worker_spec(
                    command=[
                        "/usr/bin/env",
                        "-i",
                        sys.executable,
                        "-c",
                        "import time; time.sleep(30)",
                    ],
                    shell_command=None,
                )
            )
            await process.stdin.drain()
            process.stdin.close()
            await asyncio.sleep(0.1)
            live = inspect_process_identity(process.pid)
            assert live is not None
            assert process_identity_matches(expected, live)
        finally:
            signal_process_tree(process, KILL_SIGNAL, logging.getLogger(__name__), "test process")
            await process.wait()

    asyncio.run(_run())


def test_signal_process_tree_refuses_own_process_group_on_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name == "nt":
        pytest.skip("process group guard is POSIX-specific")

    sent: list[tuple[int, int]] = []
    process = SimpleNamespace(
        pid=12345,
        terminate=lambda: sent.append(("terminate", 0)),  # type: ignore[list-item]
        kill=lambda: sent.append(("kill", 0)),  # type: ignore[list-item]
    )
    monkeypatch.setattr(os, "getpgid", lambda pid: os.getpgrp())
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: sent.append((pgid, sig)))

    signal_process_tree(process, signal.SIGTERM, logging.getLogger(__name__), "test process")

    assert sent == [("terminate", 0)]


def test_terminate_process_tree_by_pid_refuses_current_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "getpid", lambda: 12345)
    monkeypatch.setattr(
        "core.process_isolation._open_process_identity",
        lambda _pid: pytest.fail("the current process must not be inspected for termination"),
    )

    assert (
        terminate_process_tree_by_pid(
            12345,
            logging.getLogger(__name__),
            "test process",
            expected_identity=_persisted_identity(),
        )
        is False
    )


@pytest.mark.parametrize("console_signal", ["unavailable", "not_attached", "leader_exited", "ignored"])
@pytest.mark.parametrize("terminate_works", [True, False])
def test_windows_recovery_reaps_verified_descendants_without_a_console(
    monkeypatch: pytest.MonkeyPatch, console_signal: str, terminate_works: bool
) -> None:
    class Process:
        def __init__(self, pid):
            self.pid = pid
            self.alive = True

        def children(self, *, recursive):
            assert recursive
            return [child]

        def send_signal(self, _signal):
            if console_signal == "not_attached":
                raise OSError("no shared console")
            if console_signal == "leader_exited":
                self.alive = False
                raise psutil.NoSuchProcess(self.pid)

        def terminate(self):
            if terminate_works:
                self.alive = False

        def kill(self):
            self.alive = False

    leader = Process(12345)
    child = Process(12346)
    monkeypatch.setattr(process_isolation, "os", SimpleNamespace(name="nt", getpid=lambda: 99999))
    monkeypatch.setattr(process_isolation, "_open_process_identity", lambda _pid: (leader, _live_identity()))
    monkeypatch.setattr(signal, "CTRL_BREAK_EVENT", None if console_signal == "unavailable" else 1, raising=False)
    monkeypatch.setattr(
        psutil, "wait_procs",
        lambda victims, *, timeout: ([p for p in victims if not p.alive], [p for p in victims if p.alive]),
    )

    assert terminate_process_tree_by_pid(
        leader.pid, logging.getLogger(__name__), "stale windowless worker",
        expected_identity=_persisted_identity(), terminate_timeout=0,
    )
    assert not leader.alive
    assert not child.alive, "a console failure or an exited leader must not leave descendants alive"


def test_windows_recovery_cannot_force_terminate_a_worker_whose_marker_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(process_isolation, "os", SimpleNamespace(name="nt", getpid=lambda: 99999))
    identities = iter([_live_identity(), _live_identity(worker_fingerprint=fingerprint_process_marker("replacement"))])
    monkeypatch.setattr(
        process_isolation, "_open_process_identity",
        lambda _pid: (SimpleNamespace(pid=12345), next(identities)),
    )
    monkeypatch.setattr(
        process_isolation, "_windows_process_tree",
        lambda _process: pytest.fail("a changed marker must stop recovery before any signaling"),
    )

    assert not terminate_process_tree_by_pid(
        12345, logging.getLogger(__name__), "changed worker", expected_identity=_persisted_identity(),
    )


def test_terminate_process_tree_by_pid_refuses_service_process_group(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name == "nt":
        pytest.skip("process group guard is POSIX-specific")

    identity = _live_identity()
    process = SimpleNamespace(pid=12345)
    monkeypatch.setattr("core.process_isolation._open_process_identity", lambda _pid: (process, identity))
    monkeypatch.setattr(os, "getpid", lambda: 99999)
    monkeypatch.setattr(os, "getpgid", lambda _pid: 12345)
    monkeypatch.setattr(os, "getpgrp", lambda: 12345)
    monkeypatch.setattr(
        os,
        "killpg",
        lambda *_args: pytest.fail("the service process group must not be signaled"),
    )

    assert (
        terminate_process_tree_by_pid(
            12345,
            logging.getLogger(__name__),
            "test process",
            expected_identity=_persisted_identity(),
        )
        is False
    )


def test_terminate_process_tree_by_pid_escalates_after_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name == "nt":
        pytest.skip("process group signalling assertion is POSIX-specific")

    identity = _live_identity()
    signals: list[int] = []
    waits = iter([False, True])
    identity_checks = 0

    def open_identity(_pid: int):
        nonlocal identity_checks
        identity_checks += 1
        return SimpleNamespace(pid=12345), identity

    monkeypatch.setattr("core.process_isolation._open_process_identity", open_identity)
    monkeypatch.setattr(os, "getpid", lambda: 99999)
    monkeypatch.setattr(os, "getpgid", lambda _pid: 12345)
    monkeypatch.setattr(os, "killpg", lambda _pgid, sig: signals.append(sig))
    monkeypatch.setattr(
        "core.process_isolation._wait_for_process_group_exit",
        lambda *_args, **_kwargs: next(waits),
    )

    assert (
        terminate_process_tree_by_pid(
            12345,
            logging.getLogger(__name__),
            "test process",
            expected_identity=_persisted_identity(),
        )
        is True
    )
    assert signals == [signal.SIGTERM, KILL_SIGNAL]
    assert identity_checks == 3


def test_terminate_process_tree_by_pid_revalidates_before_group_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name == "nt":
        pytest.skip("process group signalling assertion is POSIX-specific")

    identities = iter(
        [
            _live_identity(),
            _live_identity(worker_fingerprint=fingerprint_process_marker("replacement")),
        ]
    )
    monkeypatch.setattr(
        "core.process_isolation._open_process_identity",
        lambda _pid: (SimpleNamespace(pid=12345), next(identities)),
    )
    monkeypatch.setattr(os, "getpid", lambda: 99999)
    monkeypatch.setattr(os, "getpgid", lambda _pid: 12345)
    monkeypatch.setattr(
        os,
        "killpg",
        lambda *_args: pytest.fail("a changed supervisor must not be signaled"),
    )

    assert (
        terminate_process_tree_by_pid(
            12345,
            logging.getLogger(__name__),
            "test process",
            expected_identity=_persisted_identity(),
        )
        is False
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX group signal revalidation")
@pytest.mark.parametrize("leaderless", [False, True])
@pytest.mark.parametrize("reason", ["unreadable", "another marker", "another home", "missing marker"])
def test_unreadable_signal_check_never_borrows_earlier_proof(monkeypatch, caplog, leaderless, reason):
    expected = _persisted_identity()
    member = 54321 if leaderless else expected.pid
    reads = []
    waits = []

    def open_identity(pid):
        if pid != member:
            raise psutil.NoSuchProcess(pid)
        reads.append(pid)
        if len(reads) == 1:
            return None, _live_identity(pid=pid)
        if len(reads) == 2 or reason == "unreadable":
            return None, ProcessIdentity(pid, 456.0, None, marker_readable=False)
        marker = {"another home": TEST_FINGERPRINT, "another marker": fingerprint_process_marker("other")}.get(reason)
        return None, ProcessIdentity(pid, 123.0, marker, other_home=reason == "another home")

    monkeypatch.setattr(process_isolation, "_open_process_identity", open_identity)
    monkeypatch.setattr(psutil, "process_iter", lambda _: [SimpleNamespace(info={"pid": member})])
    monkeypatch.setattr(os, "getpgid", lambda _: expected.pid)
    monkeypatch.setattr(os, "getpgrp", lambda: 99999)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: pytest.fail("signal without proof") if sig else None)
    monkeypatch.setattr(process_isolation, "time", SimpleNamespace(sleep=waits.append, monotonic=lambda: sum(waits)))
    logger = logging.getLogger(__name__)
    if leaderless:
        assert process_group_identity_status(expected.pid, expected, logger, "test") == "match"
        terminate = terminate_process_group_by_pgid
    else:
        terminate = terminate_process_tree_by_pid
    assert not terminate(expected.pid, logger, "test", expected_identity=expected)
    assert reason in caplog.text
    assert 0 < sum(waits) <= 1
    assert len(reads) == (5 if reason == "unreadable" else 3)


@pytest.mark.skipif(os.name == "nt", reason="POSIX group signal revalidation")
def test_unreadable_sibling_cannot_spend_the_anchors_retry_budget(monkeypatch):
    # A protected command is permanently unreadable. Its anchor suffers one
    # denied look before TERM and another after the entire grace period.
    command, anchor = 54321, 54322
    members = [SimpleNamespace(info={"pid": pid}) for pid in (command, anchor)]
    monkeypatch.setattr(psutil, "process_iter", lambda _: members)
    monkeypatch.setattr(os, "getpgrp", lambda: 99999)
    monkeypatch.setattr(os, "getpgid", lambda pid: 12345)
    signals, waits, reads = [], [], []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append(sig) if sig else None)
    monkeypatch.setattr(process_isolation, "time", SimpleNamespace(sleep=waits.append, monotonic=lambda: sum(waits)))

    def open_identity(pid):
        if pid == 12345:
            raise psutil.NoSuchProcess(pid)
        reads.append(pid)
        if pid == command or reads.count(anchor) in (2, 4):
            raise psutil.AccessDenied(pid)
        return None, _live_identity(pid=pid)

    def wait_for_exit(*args, timeout):
        waits.append(timeout)
        return len(signals) == 2

    monkeypatch.setattr(process_isolation, "_open_process_identity", open_identity)
    monkeypatch.setattr(process_isolation, "_wait_for_process_group_exit", wait_for_exit)
    assert reap_orphaned_process_tree(logging.getLogger(__name__), "group", expected_identity=_persisted_identity()) == "reaped"
    assert signals == [signal.SIGTERM, KILL_SIGNAL]
    assert reads == [command, anchor] * 5
    assert sum(delay for delay in waits if delay < 1) <= 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX group signal revalidation")
def test_member_that_left_during_a_retry_no_longer_vouches_for_the_group(monkeypatch):
    member = SimpleNamespace(info={"pid": 54321})
    monkeypatch.setattr(psutil, "process_iter", lambda _: [member])
    monkeypatch.setattr(os, "getpgrp", lambda: 99999)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: pytest.fail("lost the member") if sig else None)
    reads = []

    def open_identity(pid):
        reads.append(pid)
        if len(reads) == 1:
            raise psutil.AccessDenied(pid)
        return None, _live_identity(pid=pid)

    monkeypatch.setattr(process_isolation, "_open_process_identity", open_identity)
    monkeypatch.setattr(os, "getpgid", lambda pid: 12345 if len(reads) < 2 else 23456)
    assert not terminate_process_group_by_pgid(
        12345, logging.getLogger(__name__), "stale group", expected_identity=_persisted_identity(),
    )
    assert reads == [54321, 54321]


def test_denied_home_check_is_not_a_move(tmp_path, monkeypatch):
    original = tmp_path / "original"
    original.mkdir()
    here = tmp_path / "copy"
    here.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(here))
    env = {PROCESS_IDENTITY_ENV: TEST_MARKER, process_isolation.PROCESS_HOME_ENV: str(original)}
    opened = []
    stat = os.stat

    def denied_once(path, *args, **kwargs):
        if path == str(original) and len(opened) == 1:
            raise PermissionError
        return stat(path, *args, **kwargs)

    def open_process(pid):
        opened.append(pid)
        return SimpleNamespace(create_time=lambda: 123.0, environ=lambda: env)

    monkeypatch.setattr(psutil, "Process", open_process)
    monkeypatch.setattr(os, "stat", denied_once)
    monkeypatch.setattr(process_isolation, "terminate_process_tree_by_pid", lambda *a, **kw: pytest.fail("copy"))
    assert reap_orphaned_process_tree(logging.getLogger(__name__), "copy", expected_identity=_persisted_identity()) == "foreign"
    assert opened == [12345, 12345]


@pytest.mark.parametrize(("birth", "outcome"), [(456.0, "reaped"), (123.0, "unconfirmed")])
def test_a_different_worker_in_another_home_does_not_silence_a_local_loss(monkeypatch, birth, outcome):
    expected = _persisted_identity()
    stranger = ProcessIdentity(
        pid=expected.pid, create_time=birth, worker_fingerprint=fingerprint_process_marker("other-tree"), other_home=True,
    )
    monkeypatch.setattr("core.process_isolation._open_process_identity", lambda pid: (None, stranger))
    assert reap_orphaned_process_tree(logging.getLogger(__name__), "task", expected_identity=expected) == outcome
    assert probe_process_liveness(expected.pid) == "alive"  # A bare pid says nothing about a copy.


def test_terminate_process_tree_by_pid_does_not_signal_reused_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name == "nt":
        pytest.skip("process group signalling assertion is POSIX-specific")

    expected_identity = _persisted_identity()
    # A stranger holding a recycled pid: another birth time and none of our marker.
    reused_identity = _live_identity(create_time=456.0, worker_fingerprint=None)
    monkeypatch.setattr(
        "core.process_isolation._open_process_identity",
        lambda _pid: (SimpleNamespace(pid=12345), reused_identity),
    )
    monkeypatch.setattr(os, "getpid", lambda: 99999)
    monkeypatch.setattr(
        os,
        "getpgid",
        lambda _pid: pytest.fail("a reused pid must not have its process group inspected"),
    )

    assert (
        terminate_process_tree_by_pid(
            12345,
            logging.getLogger(__name__),
            "test process",
            expected_identity=expected_identity,
        )
        is True
    )


@pytest.mark.parametrize(
    ("live_create_time", "live_fingerprint", "matches", "recycled"),
    [
        (123.0, TEST_FINGERPRINT, True, False),
        # macOS: the displayed birth time shifts while the same execution runs on.
        (123.7, TEST_FINGERPRINT, True, False),
        (456.0, None, False, True),
        (456.0, fingerprint_process_marker("other-tree"), False, True),
        # Same birth, no readable marker: neither ours nor provably someone else's.
        (123.0, None, False, False),
    ],
)
def test_process_identity_is_decided_by_marker_not_a_shifted_birth_time(
    live_create_time: float,
    live_fingerprint: str | None,
    matches: bool,
    recycled: bool,
) -> None:
    expected = _persisted_identity()
    live = _live_identity(create_time=live_create_time, worker_fingerprint=live_fingerprint)

    assert process_identity_matches(expected, live) is matches
    assert process_identity_recycled(expected, live) is recycled


@pytest.mark.parametrize(
    ("platform", "uid", "birth", "reused"),
    [
        ("posix", 0, 123.0, True),
        ("posix", 501, 456.0, False),  # POSIX clock shift
        ("posix", 501, 123.0, False),
        ("posix", None, 456.0, False),  # owner denied as well
        ("nt", None, 456.0, True),
        ("nt", None, 123.0, False),
        ("nt", None, 123.4, False),
        ("nt", None, 124.0, False),
        ("nt", None, 0.0, False),
    ],
)
def test_denied_marker_only_releases_a_proven_stranger(monkeypatch, platform, uid, birth, reused):
    """SCT-040: a system process reusing the number must not pin a schedule or Watch."""
    expected = _persisted_identity()
    logger = logging.getLogger(__name__)
    waits = []

    class Occupant:
        def __init__(self, pid):
            assert pid == expected.pid

        def create_time(self):
            return birth

        def environ(self):
            raise psutil.AccessDenied(expected.pid)

        def uids(self):
            assert platform == "posix"
            if uid is None:
                raise psutil.AccessDenied(expected.pid)
            return SimpleNamespace(real=uid)

    monkeypatch.setattr(psutil, "Process", Occupant)
    monkeypatch.setattr(process_isolation, "os", SimpleNamespace(name=platform, getuid=lambda: 501))
    monkeypatch.setattr(process_isolation, "time", SimpleNamespace(sleep=waits.append, monotonic=time.monotonic))
    monkeypatch.setattr(process_isolation, "process_group_exists", lambda *_: False)
    monkeypatch.setattr(process_isolation, "terminate_process_tree_by_pid", lambda *a, **kw: pytest.fail("signal"))
    presence = process_isolation.orphaned_process_tree_presence(logger, "task", expected_identity=expected)
    outcome = reap_orphaned_process_tree(logger, "watch", expected_identity=expected)
    assert (presence, outcome) == (("gone", "reaped") if reused else ("unknown", "unconfirmed"))
    assert bool(waits) is not reused


@pytest.mark.skipif(os.name == "nt", reason="POSIX group signal revalidation")
@pytest.mark.parametrize("case,expected_waits", [
    ("ready", 1), ("still empty", 3), ("missing marker", 0), ("later scan", 0), ("changed", 1),
])
def test_linux_empty_environment_needs_fresh_worker_proof(monkeypatch, case, expected_waits):
    """An empty exec-time read is not proof either way, even just before TERM."""
    expected = _persisted_identity(pid=os.getpid() + 1)
    reads, waits, signals = [], [], []

    def environ():
        reads.append(expected.pid)
        if case == "missing marker":
            return {"PATH": os.defpath}
        if case == "changed" and len(reads) == 3:
            return {PROCESS_IDENTITY_ENV: "replacement"}
        if case == "still empty" or len(reads) == 1:
            return {}
        return {PROCESS_IDENTITY_ENV: TEST_MARKER}

    def occupant(pid):
        assert pid == expected.pid
        return SimpleNamespace(create_time=lambda: expected.create_time, environ=environ,
                               uids=lambda: SimpleNamespace(real=os.getuid()))

    monkeypatch.setattr(psutil, "LINUX", True)
    monkeypatch.setattr(psutil, "Process", occupant)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(os, "getpgrp", lambda: 99999)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append((pgid, sig)))
    monkeypatch.setattr(process_isolation, "_wait_for_process_group_exit", lambda *args, **kwargs: True)
    monkeypatch.setattr(process_isolation, "time", SimpleNamespace(sleep=waits.append, monotonic=lambda: sum(waits)))
    outcome = reap_orphaned_process_tree(logging.getLogger(__name__), "worker", expected_identity=expected,
                                         retry_reads=case != "later scan")
    assert len(waits) == expected_waits and sum(waits) <= 1
    assert outcome == ("reaped" if case == "ready" else "unconfirmed")
    assert signals == ([(expected.pid, signal.SIGTERM)] if case == "ready" else [])


@pytest.mark.skipif(os.name == "nt", reason="POSIX recycled pid")
@pytest.mark.parametrize("retry_reads", [True, False])
@pytest.mark.parametrize("born,outcome", [(86400, "reaped"), (0, "unconfirmed")])
def test_linux_environment_erased_for_good_holds_no_recycled_pid(monkeypatch, retry_reads, born, outcome):
    """A program that writes a title over its environment reads as empty until it exits."""
    expected = _persisted_identity(pid=os.getpid() + 1)
    waits, signals = [], []
    monkeypatch.setattr(psutil, "LINUX", True)
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(
        create_time=lambda: expected.create_time + born, environ=dict, uids=lambda: SimpleNamespace(real=os.getuid())))
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append((pgid, sig)))
    monkeypatch.setattr(process_isolation, "time", SimpleNamespace(sleep=waits.append, monotonic=lambda: sum(waits)))
    assert reap_orphaned_process_tree(logging.getLogger(__name__), "worker", expected_identity=expected,
                                      retry_reads=retry_reads) == outcome
    assert len(waits) == (3 if retry_reads else 0) and not signals


def test_open_process_identity_reports_an_unreadable_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(_process):
        raise psutil.AccessDenied(os.getpid())

    monkeypatch.setattr(psutil.Process, "environ", deny)

    identity = inspect_process_identity(os.getpid())

    assert identity is not None
    assert identity.worker_fingerprint is None and identity.marker_readable is False


def test_reap_marked_processes_finds_a_tree_by_marker_alone() -> None:
    marker = new_process_identity_marker()
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        env={**os.environ, PROCESS_IDENTITY_ENV: marker},
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 5
        while (identity := inspect_process_identity(child.pid)) is None or identity.worker_fingerprint is None:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        outcome = reap_marked_processes(
            logging.getLogger(__name__),
            "test process",
            worker_fingerprint=fingerprint_process_marker(marker),
        )
        assert outcome == "reaped"
        assert child.wait(timeout=5) is not None
        assert (
            reap_marked_processes(
                logging.getLogger(__name__),
                "test process",
                worker_fingerprint=fingerprint_process_marker(marker),
            )
            == "gone"
        )
    finally:
        with suppress(ProcessLookupError):
            child.kill()
        child.wait(timeout=5)


def test_marker_scan_skips_processes_it_cannot_inspect(monkeypatch: pytest.MonkeyPatch) -> None:
    # A tree this service spawned is always inspectable; an unreadable or foreign
    # process is not ours and must not block recovery forever (non-dumpable daemons).
    own_uid = os.getuid()
    marker = new_process_identity_marker()
    ours = SimpleNamespace(
        pid=4141,
        info={"uids": SimpleNamespace(real=own_uid, effective=own_uid, saved=own_uid), "username": "me"},
        environ=lambda: {PROCESS_IDENTITY_ENV: marker},
    )
    unreadable = SimpleNamespace(
        pid=4242,
        info={"uids": SimpleNamespace(real=own_uid, effective=own_uid, saved=own_uid), "username": "me"},
        environ=lambda: (_ for _ in ()).throw(psutil.AccessDenied(4242)),
    )
    setuid = SimpleNamespace(
        pid=4343,
        info={"uids": SimpleNamespace(real=own_uid, effective=0, saved=0), "username": "me"},
        environ=lambda: pytest.fail("a setuid process cannot carry our marker"),
    )
    def process_iter(_attrs):
        return iter([setuid, unreadable, ours])

    process_iter.cache_clear = lambda: None
    monkeypatch.setattr(psutil, "process_iter", process_iter)

    assert processes_carrying_marker(fingerprint_process_marker(marker)) == [ours]
    assert (
        reap_marked_processes(
            logging.getLogger(__name__),
            "test process",
            worker_fingerprint=fingerprint_process_marker(new_process_identity_marker()),
        )
        == "gone"
    )


def test_marker_sweep_keeps_an_unverified_stamped_home(tmp_path, monkeypatch):
    """A readable marker in a copied store does not override a denied home lookup."""
    owner = tmp_path / "original"
    copy = tmp_path / "copy"
    owner.mkdir()
    copy.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(copy))
    env = {PROCESS_IDENTITY_ENV: TEST_MARKER, process_isolation.PROCESS_HOME_ENV: str(owner)}
    uid = os.getuid() if hasattr(os, "getuid") else None
    user = psutil.Process().username()
    signals = []
    worker = SimpleNamespace(
        pid=os.getpid() + 1,
        info={"uids": SimpleNamespace(real=uid, effective=uid, saved=uid), "username": user},
        environ=lambda: env,
        terminate=lambda: signals.append("terminate"),
        kill=lambda: signals.append("kill"),
    )

    def process_iter(_attrs):
        return iter([worker])

    process_iter.cache_clear = lambda: None
    monkeypatch.setattr(psutil, "process_iter", process_iter)
    monkeypatch.setattr(psutil, "wait_procs", lambda victims, timeout: (victims, []))
    stat = os.stat

    def deny(path, *args, **kwargs):
        if path == str(owner):
            raise PermissionError
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", deny)
    assert processes_carrying_marker(TEST_FINGERPRINT) == [worker]  # Hub restoration is read-only.
    outcome = reap_marked_processes(logging.getLogger(__name__), "copy", worker_fingerprint=TEST_FINGERPRINT)
    assert signals == []
    assert outcome == "unconfirmed"


def test_terminate_process_tree_by_pid_refuses_changed_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    expected_identity = _persisted_identity()
    changed_identity = _live_identity(
        worker_fingerprint=fingerprint_process_marker("other-worker-marker")
    )
    monkeypatch.setattr(
        "core.process_isolation._open_process_identity",
        lambda _pid: (SimpleNamespace(pid=12345), changed_identity),
    )
    monkeypatch.setattr(os, "getpid", lambda: 99999)
    monkeypatch.setattr(
        os,
        "getpgid",
        lambda _pid: pytest.fail("a changed worker marker must not have its process group inspected"),
    )

    assert (
        terminate_process_tree_by_pid(
            12345,
            logging.getLogger(__name__),
            "test process",
            expected_identity=expected_identity,
        )
        is False
    )


def test_terminate_process_tree_by_pid_refuses_non_leader(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name == "nt":
        pytest.skip("process group signalling assertion is POSIX-specific")

    identity = _live_identity()
    monkeypatch.setattr(
        "core.process_isolation._open_process_identity",
        lambda _pid: (SimpleNamespace(pid=12345), identity),
    )
    monkeypatch.setattr(os, "getpid", lambda: 99999)
    monkeypatch.setattr(os, "getpgid", lambda _pid: 54321)
    monkeypatch.setattr(
        os,
        "killpg",
        lambda *_args: pytest.fail("a non-leader process group must not be signaled"),
    )

    assert (
        terminate_process_tree_by_pid(
            12345,
            logging.getLogger(__name__),
            "test process",
            expected_identity=_persisted_identity(),
        )
        is False
    )


def test_terminate_process_group_by_pgid_recovers_after_leader_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name == "nt":
        pytest.skip("process group signalling assertion is POSIX-specific")

    signals: list[int] = []
    waits = iter([False, True])
    monkeypatch.setattr(os, "getpgrp", lambda: 99999)
    monkeypatch.setattr("core.process_isolation._process_group_exists", lambda *_args: True)
    monkeypatch.setattr(
        "core.process_isolation.process_group_identity_status",
        lambda *_args, **_kwargs: "match",
    )
    monkeypatch.setattr(os, "killpg", lambda _pgid, sig: signals.append(sig))
    monkeypatch.setattr(
        "core.process_isolation._wait_for_process_group_exit",
        lambda *_args, **_kwargs: next(waits),
    )

    assert (
        terminate_process_group_by_pgid(
            12345,
            logging.getLogger(__name__),
            "test process group",
            expected_identity=_persisted_identity(),
        )
        is True
    )
    assert signals == [signal.SIGTERM, KILL_SIGNAL]


def test_terminate_process_group_by_pgid_refuses_unverified_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name == "nt":
        pytest.skip("process group signalling assertion is POSIX-specific")

    monkeypatch.setattr(os, "getpgrp", lambda: 99999)
    monkeypatch.setattr("core.process_isolation._process_group_exists", lambda *_args: True)
    monkeypatch.setattr(
        "core.process_isolation.process_group_identity_status",
        lambda *_args, **_kwargs: "unknown",
    )
    monkeypatch.setattr(
        os,
        "killpg",
        lambda *_args: pytest.fail("an unverified process group must not be signaled"),
    )

    assert (
        terminate_process_group_by_pgid(
            12345,
            logging.getLogger(__name__),
            "test process group",
            expected_identity=_persisted_identity(),
        )
        is False
    )


@pytest.mark.parametrize(
    ("live_fingerprint", "expected_status"),
    [
        (TEST_FINGERPRINT, "match"),
        (fingerprint_process_marker("other-worker-marker"), "mismatch"),
    ],
)
def test_process_group_identity_status_checks_inherited_worker_marker(
    monkeypatch: pytest.MonkeyPatch,
    live_fingerprint: str,
    expected_status: str,
) -> None:
    if os.name == "nt":
        pytest.skip("process group identity is POSIX-specific")

    process = SimpleNamespace(info={"pid": 54321})
    monkeypatch.setattr(
        "core.process_isolation.psutil.process_iter",
        lambda _attrs: [process],
    )
    monkeypatch.setattr(os, "getpgid", lambda _pid: 12345)
    monkeypatch.setattr(
        "core.process_isolation.inspect_process_identity",
        lambda pid: _live_identity(
            pid=pid,
            create_time=124.0,
            worker_fingerprint=live_fingerprint,
        ),
    )

    assert (
        process_group_identity_status(
            12345,
            _persisted_identity(),
            logging.getLogger(__name__),
            "test process group",
        )
        == expected_status
    )


def test_process_group_identity_status_fails_closed_for_unverified_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name == "nt":
        pytest.skip("process group identity is POSIX-specific")

    processes = [
        SimpleNamespace(info={"pid": 54321}),
        SimpleNamespace(info={"pid": 54322}),
    ]
    monkeypatch.setattr(
        "core.process_isolation.psutil.process_iter",
        lambda _attrs: processes,
    )
    monkeypatch.setattr(os, "getpgid", lambda _pid: 12345)

    def inspect(pid: int) -> ProcessIdentity | None:
        if pid == 54321:
            return _live_identity(
                pid=pid,
                create_time=124.0,
                worker_fingerprint=fingerprint_process_marker("other-worker-marker"),
            )
        return None

    monkeypatch.setattr("core.process_isolation.inspect_process_identity", inspect)

    assert (
        process_group_identity_status(
            12345,
            _persisted_identity(),
            logging.getLogger(__name__),
            "test process group",
        )
        == "unknown"
    )


def test_asyncio_subprocess_is_spawned_outside_parent_process_group_on_posix() -> None:
    if os.name == "nt":
        pytest.skip("POSIX process-group assertion")

    async def _run() -> None:
        process = await asyncio.create_subprocess_exec(
            "python3",
            "-c",
            "import time; time.sleep(30)",
            **isolated_subprocess_kwargs(),
        )
        try:
            assert os.getpgid(process.pid) != os.getpgrp()
        finally:
            signal_process_tree(process, KILL_SIGNAL, logging.getLogger(__name__), "test process")
            await process.wait()

    asyncio.run(_run())
