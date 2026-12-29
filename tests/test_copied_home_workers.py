"""A copied process record can match the live worker exactly, even across homes."""

import asyncio
import json
import logging
import os
import shutil
import sys
from contextlib import asynccontextmanager, suppress
from types import SimpleNamespace

import psutil
import pytest

from core import process_isolation as isolation
from core.command_runner import run_supervised_command
from core.scheduled_tasks import ScheduledTaskService
from core.watches import ManagedWatchService, WatchRuntimeStateStore
from tests.process_helpers import process_exited


# Only the command owner runs in this process. A hard exit must bypass the
# runner's normal cancellation cleanup, leaving a real command and its anchor.
_OWNER = """
import asyncio, json, sys
from core.command_runner import run_supervised_command
from core.process_isolation import serialize_process_identity

def record(pid, identity):
    print(json.dumps(serialize_process_identity(identity)), flush=True)

asyncio.run(run_supervised_command(
    command=[sys.executable, '-c', 'import pathlib,time; pathlib.Path("ready").touch(); time.sleep(60)'],
    cwd=sys.argv[1], timeout_seconds=0, label='orphan', env=None, on_spawn=record,
))
"""


@pytest.mark.skipif(os.name == "nt", reason="POSIX process group surviving its owner")
@pytest.mark.parametrize("leaderless", [False, True])
@pytest.mark.parametrize("lane", ["watch", "task"])
async def test_copy_after_owner_crash(tmp_path, monkeypatch, lane, leaderless):
    """SCT-032: the copy must release even a group that lost its supervisor."""
    home = tmp_path / "original"
    home.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(home))
    owner = await asyncio.create_subprocess_exec(sys.executable, "-c", _OWNER, str(tmp_path), stdout=asyncio.subprocess.PIPE)
    tree = []
    try:
        payload = json.loads(await asyncio.wait_for(owner.stdout.readline(), 15))
        identity = isolation.process_identity_from_payload(payload, payload["pid"])
        leader = psutil.Process(identity.pid)
        tree.append(leader)
        for _ in range(200):
            if (tmp_path / "ready").exists():
                break
            await asyncio.sleep(0.05)
        tree.extend(leader.children(recursive=True))
        assert (tmp_path / "ready").exists() and len(tree) >= 3  # supervisor, anchor, command
        assert all(os.getpgid(p.pid) == leader.pid for p in tree)
        owner.kill()
        await owner.wait()
        if leaderless:
            leader.kill()
            await asyncio.to_thread(leader.wait, timeout=10)
        survivors = tree[1:] if leaderless else tree
        assert not any(map(process_exited, survivors))
        async with _copied_recovery(tmp_path, monkeypatch, lane, identity, survivors=survivors):
            assert not any(map(process_exited, survivors))
        for _ in range(200):
            if all(map(process_exited, tree)):
                break
            await asyncio.sleep(0.05)
        assert all(map(process_exited, tree))
    finally:
        if owner.returncode is None:
            owner.kill()
            await owner.wait()
        for child in tree:
            with suppress(psutil.NoSuchProcess):
                if not process_exited(child):
                    child.kill()


@pytest.mark.parametrize("lane", ["watch", "task"])
async def test_copied_start_forgets_the_worker_only_its_original_home_can_reap(tmp_path, monkeypatch, lane):
    """SCT-023 and Watch recovery: the second start has a byte-for-byte copy, not a recycled pid."""
    home = tmp_path / "original"
    home.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(home))
    ready = tmp_path / "ready"
    spawned = asyncio.get_running_loop().create_future()
    worker = asyncio.create_task(run_supervised_command(
        command=[sys.executable, "-c", "import pathlib,time; pathlib.Path('ready').touch(); time.sleep(60)"],
        cwd=str(tmp_path), timeout_seconds=0, label=lane, env={"PATH": os.defpath},
        on_spawn=lambda pid, identity: spawned.set_result(identity),
    ))
    try:
        identity = await asyncio.wait_for(spawned, 10)
        assert identity is not None
        for _ in range(200):
            if ready.exists():
                break
            await asyncio.sleep(0.05)
        assert ready.exists()
        async with _copied_recovery(tmp_path, monkeypatch, lane, identity):
            assert psutil.pid_exists(identity.pid) and not worker.done()
        await asyncio.wait_for(worker, 12)
        assert not psutil.pid_exists(identity.pid)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@asynccontextmanager
async def _copied_recovery(tmp_path, monkeypatch, lane, identity, *, survivors=()):
    home = tmp_path / "original"
    if lane == "watch":
        WatchRuntimeStateStore().write({"watches": {"old": {
            "running": True, "pid": identity.pid, "process_identity": isolation.serialize_process_identity(identity),
        }}})
    else:
        original = ScheduledTaskService(SimpleNamespace())
        task = original.store.add_task(session_key="", prompt="", schedule_type="cron", cron="0 * * * *",
                                       timezone_name="UTC", shell_command="sleep 60", cwd=str(tmp_path))
        runs = original.request_store
        request = runs.claim(runs.enqueue_task_run(task.id, source_kind="scheduler", task=task).id)
        assert runs.mark_execution_started(request.id)
        original._require_command_worker_record(request.id, identity)

    async def restart(*, denied=False):
        if lane == "watch":
            service = ManagedWatchService(SimpleNamespace())
            if denied:
                assert await asyncio.to_thread(service._reap_stale_workers)
                assert service._recovery_blocked_watch_ids == {"old"}
                return service
            service.start()
            try:
                await service._startup_task
                assert not service._recovery_blocked_watch_ids
                assert not service.runtime_store.load_for_recovery()["watches"]
            finally:
                await service.stop()
        else:
            service = ScheduledTaskService(SimpleNamespace())
            await asyncio.to_thread(service.recover_processing_requests)
            if denied:
                worker, = service.request_store.list_running_command_workers()
                assert worker["identity"]["reap_attempts"] == 1  # SCT-029: one start, not one per read
                return service
            assert not service.request_store.list_running_command_workers()
            return service.request_store.get_run(request.id)

    copied = shutil.copytree(home, tmp_path / "copy")
    with monkeypatch.context() as m:
        m.setenv("AVIBE_HOME", str(copied))
        result = await restart()
        if lane == "task":
            assert result["metadata"].get("interrupt_reason") == "restarted", result
            assert "owed_failure_notice" not in result["metadata"]
            assert runs.list_running_command_workers()
        yield
    # Deny the actual worker lookup, not the process table or signal. With a
    # dead leader the anchor is the proof; the command can be unmarked.
    environ = psutil.Process.environ
    denied_pids = {p.pid for p in survivors}
    if survivors:
        with monkeypatch.context() as m:
            def deny(process):
                if process.pid in denied_pids:
                    raise psutil.AccessDenied(process.pid)
                return environ(process)

            m.setattr(psutil.Process, "environ", deny)
            blocked = await restart(denied=True)
            assert not any(map(process_exited, survivors))
        if lane == "watch":
            assert await asyncio.to_thread(blocked._recheck_recovery_blocked_watches)
            assert not blocked._recovery_blocked_watch_ids and not blocked._unreaped_runtime_entries
            return
    # Count only the worker or anchor, never an unmarked command. Member
    # enumeration order is platform dependent.
    denied_pids.add(identity.pid)
    reads = 0

    def fail_once(process):
        nonlocal reads
        env = environ(process)
        if process.pid in denied_pids and isolation.PROCESS_IDENTITY_ENV in env:
            reads += 1
            if reads == 2:
                raise psutil.AccessDenied(process.pid)
        return env

    with monkeypatch.context() as m:
        m.setattr(psutil.Process, "environ", fail_once)
        result = await restart()
        assert reads >= 3
    if lane == "task":
        assert result["metadata"].get("owed_failure_notice")


@pytest.mark.parametrize("location", ["moved", "alias", "legacy"])
async def test_local_recovery_still_ends_its_worker(tmp_path, monkeypatch, location):
    home = tmp_path / "original"
    home.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(home))
    marker = isolation.new_process_identity_marker()
    env = isolation.process_identity_subprocess_env(marker)
    if location == "legacy":
        env = {"PATH": os.defpath, isolation.PROCESS_IDENTITY_ENV: marker}
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import time; time.sleep(60)", env=env, **isolation.isolated_subprocess_kwargs()
    )
    try:
        identity = isolation.capture_spawned_process_identity(child.pid, marker)
        new = tmp_path / "new"
        if location == "moved":
            home.rename(new)
        elif location == "alias":
            new.symlink_to(home, target_is_directory=True)
        else:
            shutil.copytree(home, new)
        monkeypatch.setenv("AVIBE_HOME", str(new))
        outcome = await asyncio.to_thread(
            isolation.reap_orphaned_process_tree, logging.getLogger(__name__), "local worker", expected_identity=identity
        )
        assert outcome == "reaped"
        await asyncio.wait_for(child.wait(), 5)
    finally:
        if child.returncode is None:
            child.kill()
        await child.wait()
