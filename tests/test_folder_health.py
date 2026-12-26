"""A caller deadline is not a worker lifetime. Exercise real shutdown and late completion."""

import asyncio
import contextvars
import subprocess
import sys
import threading

import pytest

from core.folder_health import FolderTimeout, folder_silence, on_folder_change, read_folder, read_folder_sync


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
