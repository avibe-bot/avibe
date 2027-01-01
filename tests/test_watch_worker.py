from __future__ import annotations

from contextlib import suppress
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from core import command_runner, watch_worker
from core.process_isolation import (
    PROCESS_IDENTITY_ENV,
    PersistedProcessIdentity,
    capture_spawned_process_identity,
    fingerprint_process_marker,
    new_process_identity_marker,
    orphaned_process_tree_presence,
    process_group_identity_status,
    process_identity_subprocess_env,
)


def _supervisor_command() -> list[str]:
    return [os.path.abspath(sys.executable), command_runner.supervisor_path()]


def _supervisor_isolation_kwargs() -> dict[str, object]:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _atomic_write_pid_snippet(path: Path) -> str:
    tmp = path.with_suffix(f"{path.suffix}.tmp")
    return (
        f"tmp = Path({str(tmp)!r}); "
        f"tmp.write_text(str(os.getpid()), encoding='utf-8'); "
        f"os.replace(tmp, {str(path)!r}); "
    )


def _wait_for_pid_file(path: Path, *, timeout: float = 5.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return int(text)
        except (FileNotFoundError, ValueError):
            pass
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for valid pid in {path}")


@pytest.mark.skipif(os.name != "nt" or os.getenv("GITHUB_ACTIONS") != "true", reason="hosted Windows only")
def test_windows_system_birth_is_available_when_its_environment_is_denied(capsys):
    """SCT-040: exercise real Windows protection, not just a simulated AccessDenied."""
    # Prefer an ordinary PID over the reserved System PID. Only observe;
    # never give a live system process to the reaper.
    system = next(
        (p for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "csrss.exe"),
        psutil.Process(4),
    )
    with pytest.raises(psutil.AccessDenied):
        system.environ()
    birth = system.create_time()
    assert birth > 0
    for offset, verdict in [(0, "unknown"), (60, "gone")]:
        expected = PersistedProcessIdentity(
            pid=system.pid, create_time=birth + offset, worker_fingerprint=fingerprint_process_marker("old-worker"),
        )
        assert orphaned_process_tree_presence(
            logging.getLogger(__name__), "reused worker", expected_identity=expected,
        ) == verdict
    with capsys.disabled():
        print(f"SCT-040 Windows {system.name()}: environment denied, creation time readable; same=unknown, reused=gone")


def test_live_supervisor_with_unreadable_marker_is_not_gone(monkeypatch):
    """SCT-040: Windows has no surviving POSIX group to correct a false exit."""
    marker = new_process_identity_marker()
    # Keep the real supervisor waiting for its spec, before any command starts.
    with subprocess.Popen(
        _supervisor_command(), stdin=subprocess.PIPE, env=process_identity_subprocess_env(marker),
        **_supervisor_isolation_kwargs(),
    ) as worker:
        try:
            expected = capture_spawned_process_identity(worker.pid, marker)
            assert expected is not None
            denied = []
            environ = psutil.Process.environ

            def deny(process):
                if process.pid == worker.pid:
                    denied.append(process.pid)
                    raise psutil.AccessDenied(process.pid)
                return environ(process)

            with monkeypatch.context() as m:
                m.setattr(psutil.Process, "environ", deny)
                presence = orphaned_process_tree_presence(
                    logging.getLogger(__name__), "command worker", expected_identity=expected,
                )
            assert denied and worker.poll() is None
            assert presence == "unknown"
        finally:
            if worker.poll() is None:
                worker.kill()
            worker.wait(timeout=10)


def test_watch_worker_hides_supervisor_identity_and_preserves_empty_arguments() -> None:
    marker = "supervisor-only-marker"
    env = process_identity_subprocess_env(marker)
    spec = watch_worker.encode_watch_worker_spec(
        command=[
            sys.executable,
            "-c",
            (
                "import os,sys; "
                "assert 'AVIBE_PROCESS_HOME' not in os.environ; "
                "print(os.environ.get('AVIBE_PROCESS_IDENTITY', 'missing')); "
                "print(repr(sys.argv[1])); "
                "print('worker-stderr', file=sys.stderr)"
            ),
            "",
        ],
        shell_command=None,
    )

    result = subprocess.run(
        _supervisor_command(),
        input=spec,
        capture_output=True,
        env=env,
        timeout=10,
        check=False,
        **_supervisor_isolation_kwargs(),
    )

    assert result.returncode == 0
    assert result.stdout.decode().splitlines() == ["missing", "''"]
    assert result.stderr.decode().strip() == "worker-stderr"
    assert marker not in result.stdout.decode()
    assert marker not in result.stderr.decode()


def test_watch_worker_rejects_invalid_specification() -> None:
    result = subprocess.run(
        _supervisor_command(),
        input=b'{"version":1,"command":[],"shell_command":null}',
        capture_output=True,
        timeout=10,
        check=False,
        **_supervisor_isolation_kwargs(),
    )

    assert result.returncode == 1
    assert watch_worker.decode_watch_worker_error(result.stderr.decode()) == (
        "invalidCommand",
        None,
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX surrogateescape contract")
@pytest.mark.parametrize("use_shell", [False, True])
def test_posix_watch_worker_preserves_non_utf8_arguments(use_shell: bool) -> None:
    value = os.fsdecode(b"watch-\xff")
    if use_shell:
        import shlex

        command = []
        shell_command = (
            f"{shlex.quote(sys.executable)} -c "
            f"{shlex.quote('import os,sys; print(os.fsencode(sys.argv[1]).hex())')} "
            f"{shlex.quote(value)}"
        )
    else:
        command = [
            sys.executable,
            "-c",
            "import os,sys; print(os.fsencode(sys.argv[1]).hex())",
            value,
        ]
        shell_command = None

    result = subprocess.run(
        _supervisor_command(),
        input=watch_worker.encode_watch_worker_spec(
            command=command,
            shell_command=shell_command,
        ),
        capture_output=True,
        timeout=10,
        check=False,
        **_supervisor_isolation_kwargs(),
    )

    assert result.returncode == 0
    assert result.stdout.decode().strip() == b"watch-\xff".hex()


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal exit contract")
def test_posix_watch_worker_preserves_waiter_signal_exit() -> None:
    result = subprocess.run(
        _supervisor_command(),
        input=watch_worker.encode_watch_worker_spec(
            command=[
                sys.executable,
                "-c",
                "import os,signal; os.kill(os.getpid(), signal.SIGTERM)",
            ],
            shell_command=None,
        ),
        capture_output=True,
        timeout=10,
        check=False,
        **_supervisor_isolation_kwargs(),
    )

    assert result.returncode == -signal.SIGTERM


@pytest.mark.skipif(os.name == "nt", reason="POSIX process group contract")
def test_posix_watch_worker_survives_term_until_waiter_exits(tmp_path: Path) -> None:
    waiter_pid_path = tmp_path / "waiter.pid"
    process = subprocess.Popen(
        _supervisor_command(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **_supervisor_isolation_kwargs(),
    )
    assert process.stdin is not None
    process.stdin.write(
        watch_worker.encode_watch_worker_spec(
            command=[
                sys.executable,
                "-c",
                (
                    "import os,signal,time; from pathlib import Path; "
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                    + _atomic_write_pid_snippet(waiter_pid_path)
                    + "time.sleep(30)"
                ),
            ],
            shell_command=None,
        )
    )
    process.stdin.close()

    try:
        waiter_pid = _wait_for_pid_file(waiter_pid_path)
        os.killpg(process.pid, signal.SIGTERM)
        time.sleep(0.2)
        assert process.poll() is None
        assert psutil.pid_exists(waiter_pid)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=10)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process group contract")
def test_group_drain_needs_only_pids_and_rechecks_after_a_failed_listing(monkeypatch) -> None:
    leader = os.getpid()
    group = os.getpgrp()
    anchor, vanished, unrelated, child = range(leader + 1, leader + 5)
    snapshots = iter([None, [leader, anchor, vanished, unrelated, child], [leader, anchor, unrelated]])

    def pids():
        snapshot = next(snapshots)
        if snapshot is None:
            raise OSError("listing unavailable")
        return snapshot

    def pgid(pid):
        assert pid not in (leader, anchor)
        if pid == vanished:
            raise ProcessLookupError
        return group if pid == child else group + 1

    monkeypatch.setattr(psutil, "pids", pids)
    monkeypatch.setattr(psutil, "process_iter", lambda *_: pytest.fail("hydrated unrelated processes"))
    monkeypatch.setattr(os, "getpgid", pgid)
    assert watch_worker._posix_process_group_has_other_members(anchor)  # cannot prove exit
    assert watch_worker._posix_process_group_has_other_members(anchor)  # child still in group
    assert not watch_worker._posix_process_group_has_other_members(anchor)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process group contract")
def test_posix_watch_worker_waits_for_descendant_after_command_root_exits() -> None:
    child_script = (
        "import subprocess,sys; "
        "child=subprocess.Popen("
        "[sys.executable,'-c','import time; time.sleep(30)'],"
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL"
        "); "
        "print(child.pid, flush=True)"
    )
    process = subprocess.Popen(
        _supervisor_command(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **_supervisor_isolation_kwargs(),
    )
    assert process.stdin is not None
    assert process.stdout is not None
    process.stdin.write(
        watch_worker.encode_watch_worker_spec(
            command=[sys.executable, "-c", child_script],
            shell_command=None,
        )
    )
    process.stdin.close()
    descendant_pid = int(process.stdout.readline().decode().strip())

    try:
        time.sleep(0.2)
        assert process.poll() is None
        assert psutil.pid_exists(descendant_pid)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=10)
        if psutil.pid_exists(descendant_pid):
            with suppress(psutil.NoSuchProcess):
                psutil.Process(descendant_pid).kill()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process group identity contract")
def test_posix_watch_worker_leaves_identity_anchor_if_supervisor_is_killed(
    tmp_path: Path, monkeypatch,
) -> None:
    marker = "surviving-anchor-marker"
    home = tmp_path / "home-a"
    home.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(home))
    env = process_identity_subprocess_env(marker)
    waiter_pid_path = tmp_path / "waiter.pid"
    process = subprocess.Popen(
        _supervisor_command(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        **_supervisor_isolation_kwargs(),
    )
    assert process.stdin is not None
    process.stdin.write(
        watch_worker.encode_watch_worker_spec(
            command=[
                sys.executable,
                "-c",
                (
                    "import os,signal,time; from pathlib import Path; "
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                    + _atomic_write_pid_snippet(waiter_pid_path)
                    + "time.sleep(30)"
                ),
            ],
            shell_command=None,
        )
    )
    process.stdin.close()

    try:
        waiter_pid = _wait_for_pid_file(waiter_pid_path)
        identity = psutil.Process(process.pid)
        expected = PersistedProcessIdentity(
            pid=process.pid,
            create_time=identity.create_time(),
            worker_fingerprint=fingerprint_process_marker(marker),
        )
        os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=10)

        assert psutil.pid_exists(waiter_pid)
        with monkeypatch.context() as m:
            m.setenv("AVIBE_HOME", str(shutil.copytree(home, tmp_path / "home-b")))
            assert process_group_identity_status(process.pid, expected, logging.getLogger(__name__), "copy") == "foreign"
        assert (
            process_group_identity_status(
                process.pid,
                expected,
                logging.getLogger(__name__),
                "test watch",
            )
            == "match"
        )
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if process.poll() is None:
            process.wait(timeout=10)


@pytest.mark.skipif(os.name == "nt", reason="POSIX identity anchor")
@pytest.mark.parametrize("use_fallback", [False, True])
def test_posix_identity_anchor_writes_no_bytecode_into_its_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_fallback: bool,
) -> None:
    # A desktop Runtime verifies its installed tree byte for byte, so one .pyc
    # written by a helper makes the next launch repair it. The anchor's
    # environment is replaced by the marker alone, so it cannot inherit the
    # caller's PYTHONDONTWRITEBYTECODE. Verify both the native sleep anchor and
    # the isolated Python fallback expose the marker while writing zero bytecode
    # into a scratch runtime tree.
    tree = tmp_path / "runtime"
    tree.mkdir()
    script = tree / "watch_worker.py"
    shutil.copyfile(watch_worker.__file__, script)
    imported = tree / "imported"
    (tree / "psutil.py").write_text(
        f"from pathlib import Path\nPath({str(imported)!r}).write_text('imported')\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(watch_worker, "__file__", str(script))
    monkeypatch.setenv(PROCESS_IDENTITY_ENV, "bytecode-free-anchor")
    if use_fallback:
        monkeypatch.setattr(watch_worker, "_find_posix_sleep_binary", lambda: None)

    anchor = watch_worker._start_posix_identity_anchor()
    try:
        assert anchor is not None
        deadline = time.monotonic() + 10
        marker_seen = False
        while time.monotonic() < deadline:
            assert anchor.poll() is None
            with suppress(psutil.Error, OSError):
                if psutil.Process(anchor.pid).environ().get(PROCESS_IDENTITY_ENV) == "bytecode-free-anchor":
                    marker_seen = True
                    break
            time.sleep(0.05)
        assert marker_seen
        assert not imported.exists()
        assert not (tree / "__pycache__").exists()
    finally:
        watch_worker._stop_posix_identity_anchor(anchor)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object contract")
def test_windows_watch_worker_job_tracks_descendant_after_command_root_exits() -> None:
    child_script = (
        "import subprocess,sys; "
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
        "print(child.pid, flush=True)"
    )
    process = subprocess.Popen(
        _supervisor_command(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **_supervisor_isolation_kwargs(),
    )
    assert process.stdin is not None
    assert process.stdout is not None
    process.stdin.write(
        watch_worker.encode_watch_worker_spec(
            command=[sys.executable, "-c", child_script],
            shell_command=None,
        )
    )
    process.stdin.close()
    descendant_pid = int(process.stdout.readline().decode().strip())

    try:
        assert process.poll() is None
        process.terminate()
        process.wait(timeout=10)
        deadline = time.monotonic() + 10
        while psutil.pid_exists(descendant_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not psutil.pid_exists(descendant_pid)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        if psutil.pid_exists(descendant_pid):
            psutil.Process(descendant_pid).kill()


@pytest.mark.skipif(os.name != "nt", reason="Windows exit code contract")
@pytest.mark.parametrize("entrypoint", ["runner copy", "installed file"])
def test_windows_watch_worker_preserves_full_exit_code(entrypoint: str) -> None:
    # A runner released before the copies starts the installed file itself while an upgrade waits for its
    # restart, without the helper the copy carries beside it.
    command = (
        _supervisor_command()
        if entrypoint == "runner copy"
        else [os.path.abspath(sys.executable), str(Path(watch_worker.__file__).resolve())]
    )
    result = subprocess.run(
        command,
        input=watch_worker.encode_watch_worker_spec(
            command=[sys.executable, "-c", "import os; os._exit(513)"],
            shell_command=None,
        ),
        capture_output=True,
        timeout=10,
        check=False,
        **_supervisor_isolation_kwargs(),
    )

    assert result.returncode == 513
