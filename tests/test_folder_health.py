"""A caller deadline is not a worker lifetime. Exercise real shutdown and late completion."""

import asyncio
import contextvars
import subprocess
import sys
import threading
import time

import pytest

from core.daemon_pool import DaemonPool
from core.folder_health import FolderTimeout, folder_silence, on_folder_change, read_folder, read_folder_sync


async def test_bounded_pool_queue_is_not_silence_and_cancel_frees_reserved_directory(tmp_path):
    pool = DaemonPool(1, thread_name_prefix='bounded')
    release = threading.Event()
    pool.submit(lambda: release.wait(5))
    calls = []
    try:
        async def read(name):
            await read_folder(tmp_path, lambda: calls.append(name), timeout=.1, pool=pool)

        first = asyncio.create_task(read('withdrawn'))
        second = asyncio.create_task(read('kept'))
        await asyncio.sleep(.2)
        assert not first.done() and not second.done() and folder_silence(tmp_path) is None
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        await asyncio.wait_for(second, 2)
        assert calls == ['kept']
    finally:
        release.set()
        pool.shutdown()


async def test_only_one_abandoned_read_across_threads_and_loops(tmp_path):
    release = threading.Event()
    late = asyncio.Event()
    loop = asyncio.get_running_loop()
    origin = contextvars.ContextVar("origin")
    origin.set("owner")
    calls, changes = [], []

    def park():
        calls.append((origin.get(), threading.current_thread().daemon))
        release.wait(10)
        return "file"

    def discard(value):
        assert value == "file"
        loop.call_soon_threadsafe(late.set)

    on_folder_change(lambda root, state: changes.append(state.reason if state else None))
    try:
        with pytest.raises(FolderTimeout) as error:
            await read_folder(tmp_path, park, timeout=0.1, abandon=discard)
        assert error.value.started and folder_silence(tmp_path).reason == "hang"
        with pytest.raises(FolderTimeout) as refused:
            await asyncio.to_thread(read_folder_sync, tmp_path, park)
        assert not refused.value.started
        results = await asyncio.wait_for(asyncio.gather(*(
            read_folder(tmp_path, park) for _ in range(100)
        ), return_exceptions=True), 1)
        assert all(isinstance(r, FolderTimeout) and not r.started for r in results)
        assert calls == [("owner", True)]
        release.set()
        await asyncio.wait_for(late.wait(), 1)
        assert await read_folder(tmp_path, origin.get) == "owner"
        assert changes == ["hang", None]
    finally:
        release.set()
        on_folder_change(None)


async def test_healthy_queue_and_cancelled_reader_do_not_mark_a_folder_silent(tmp_path):
    started = asyncio.Event()
    loop = asyncio.get_running_loop()

    def work():
        loop.call_soon_threadsafe(started.set)
        time.sleep(0.4)

    holder = asyncio.create_task(read_folder(tmp_path, work))
    await started.wait()
    waiter = asyncio.create_task(read_folder(tmp_path, lambda: "waiting"))
    await asyncio.sleep(0.05)
    holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await holder
    assert await asyncio.gather(waiter, read_folder(tmp_path, lambda: "new")) == ["waiting", "new"]

    def short(i):
        time.sleep(0.003)
        return i

    # Together these exceed the limit even on an idle machine. No single
    # operation comes close to its own limit.
    results = await asyncio.gather(*(read_folder(tmp_path, lambda i=i: short(i), timeout=0.5) for i in range(200)))
    assert results == list(range(200)) and folder_silence(tmp_path) is None


def test_interpreter_exits_with_folder_still_blocked(tmp_path):
    code = """
import asyncio, sys, threading
from core.folder_health import read_folder, FolderTimeout
blocked = threading.Event()
try:
    asyncio.run(read_folder(sys.argv[1], blocked.wait, timeout=0.05))
except FolderTimeout as exc:
    assert exc.started
else:
    raise AssertionError('did not time out')
"""
    subprocess.run([sys.executable, "-c", code, str(tmp_path)], timeout=5, check=True)


@pytest.mark.parametrize("error", [PermissionError, FileNotFoundError, InterruptedError])
async def test_a_late_refusal_is_an_answer(tmp_path, error):
    release = threading.Event()

    def refuse():
        release.wait(5)
        raise error()

    try:
        with pytest.raises(FolderTimeout):
            await read_folder(tmp_path, refuse, timeout=0.05)
        assert await read_folder(tmp_path / "child", lambda: 42) == 42
    finally:
        release.set()
    for _ in range(100):
        await asyncio.sleep(0.01)
        state = folder_silence(tmp_path)
        if not state or state.reason != "hang":
            break
    assert (state.reason if state else None) == ("eintr" if error is InterruptedError else None)


async def test_silent_area_does_not_close_the_project_or_other_disks(tmp_path, monkeypatch):
    from pathlib import Path

    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    mount = home / "project" / "mnt"
    release = threading.Event()
    calls = []

    def park():
        calls.append(1)
        release.wait(10)

    try:
        for i in range(200):
            with pytest.raises(FolderTimeout) as failure:
                await read_folder(mount / str(i) / "sub", park, timeout=0.05)
            assert failure.value.started == (i < 4)
        assert len(calls) == 4
        for i in range(5):
            with pytest.raises(FolderTimeout) as failure:
                await read_folder(home / str(i), park, timeout=0.05)
            assert failure.value.started
        for path in (home / "project" / "src", home / "other", home / ".avibe" / "bots", tmp_path / "disk"):
            assert await read_folder(path, lambda: "read") == "read"
    finally:
        release.set()
    for _ in range(100):
        if all(folder_silence(mount / str(i) / "sub") is None for i in range(4)):
            break
        await asyncio.sleep(0.01)
    assert await read_folder(mount / "7" / "sub", lambda: "read") == "read"


async def test_concurrent_silent_directories_do_not_exhaust_a_global_limit(tmp_path):
    release = threading.Event()
    try:
        errors = await asyncio.gather(*(
            read_folder(tmp_path / "disk" / str(i), lambda: release.wait(10), timeout=0.2) for i in range(64)
        ), return_exceptions=True)
        assert all(isinstance(exc, FolderTimeout) for exc in errors)
        assert await read_folder(tmp_path / "elsewhere", lambda: "read") == "read"
    finally:
        release.set()


@pytest.mark.parametrize("count", [2, 3])
async def test_skill_root_workdirs_cannot_wait_on_each_other(tmp_path, count):
    from core.folder_health import shared_root

    roots = [tmp_path / str(n) for n in range(count)]
    ready = threading.Barrier(count, timeout=2)

    def scan(other):
        ready.wait()
        with shared_root(other), shared_root(other):
            return other

    results = await asyncio.wait_for(asyncio.gather(*(
        read_folder(root, lambda n=n: scan(roots[n - 1]), timeout=0.5) for n, root in enumerate(roots)
    )), timeout=3)
    assert results == roots[-1:] + roots[:-1]


async def test_hung_shared_root_survives_a_workdir_answer_and_counts_toward_its_area(tmp_path):
    from core.folder_health import shared_root

    mount = tmp_path / "mount"
    shared = mount / "shared"
    release = threading.Event()

    def blocked():
        with shared_root(shared):
            release.wait(5)

    try:
        with pytest.raises(FolderTimeout):
            await read_folder(tmp_path / "project", blocked, timeout=0.1)
        assert await read_folder(shared, lambda: "ok") == "ok"
        assert folder_silence(shared).reason == "hang"
        for n in range(3):
            with pytest.raises(FolderTimeout):
                await read_folder(mount / str(n), lambda: release.wait(5), timeout=0.05)
        with pytest.raises(FolderTimeout) as rejected:
            await read_folder(mount / "next", lambda: None)
        assert not rejected.value.started
    finally:
        release.set()
    for _ in range(100):
        if folder_silence(shared) is None:
            break
        await asyncio.sleep(0.01)
    assert folder_silence(shared) is None
    assert await read_folder(mount / "next", lambda: "ok") == "ok"


async def test_queue_at_a_shared_skill_root_is_not_project_silence(tmp_path):
    from core.folder_health import shared_root

    def scan():
        with shared_root(tmp_path / "global"):
            time.sleep(0.03)
            return True

    assert all(await asyncio.gather(*(
        read_folder(tmp_path / str(n), scan, timeout=0.4) for n in range(24)
    )))
