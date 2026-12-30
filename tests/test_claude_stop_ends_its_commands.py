"""A person's Stop also ends the shell command of a Claude CLI that had to be killed."""

import asyncio
import logging
import signal
import sys
import types

import psutil
import pytest

from core.handlers.session_handler import SessionHandler
from modules.agents.claude_process_reaper import end_tools_of_killed_claude

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="SIGSTOP is POSIX only")

# Stands in for the CLI: it starts one command in a session of its own, as Claude Code does, and
# ends it when it is asked to leave. A frozen one is not able to.
CLI = """
import signal, subprocess, sys, time
tool = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", sys.argv[2]],
                        stdout=subprocess.DEVNULL, start_new_session=True)
def leave(*_):
    if sys.argv[1] == "ends":
        tool.kill()
    sys.exit(143)
signal.signal(signal.SIGTERM, leave)
print(tool.pid, flush=True)
time.sleep(120)
"""


async def _cli(tmp_path, kind="ends"):  # Naming the folder makes the command this test's own after its CLI is gone.
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", CLI, kind, str(tmp_path), stdout=asyncio.subprocess.PIPE
    )
    return process, psutil.Process(int(await process.stdout.readline()))


# The direct kill by End is tested in test_claude_forced_stop.py; here it is the SDK that closes the CLI.
def _client(process):
    async def disconnect():  # What the SDK does: ask, wait, kill.
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 1.0)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()

    return types.SimpleNamespace(_transport=types.SimpleNamespace(_process=process), disconnect=disconnect)


async def _gone(tool):
    for _ in range(100):
        if not tool.is_running() or tool.status() == psutil.STATUS_ZOMBIE:
            return True
        await asyncio.sleep(0.05)
    return False


async def _clean(process, tool):
    for end in (process.kill, tool.kill):
        try:
            end()
        except (ProcessLookupError, psutil.NoSuchProcess):
            pass
    await process.wait()


@pytest.mark.parametrize("reason", ["user_stop", "running_agent_end"])
def test_the_command_of_a_frozen_cli_ends_with_a_persons_stop(tmp_path, reason):
    async def scene():
        process, tool = await _cli(tmp_path)
        try:
            process.send_signal(signal.SIGSTOP)
            await SessionHandler._disconnect_client(object(), _client(process), "s:/w", reason=reason)
            assert process.returncode == -signal.SIGKILL
            assert await _gone(tool)
        finally:
            await _clean(process, tool)

    asyncio.run(scene())


@pytest.mark.parametrize(
    ("kind", "freeze", "reason"),
    [("keeps", False, "user_stop"), ("ends", True, "service_shutdown")],
    ids=["left by itself and kept it", "closed by no person"],
)
def test_a_command_is_left_alone(tmp_path, kind, freeze, reason):
    async def scene():
        process, tool = await _cli(tmp_path, kind)
        try:
            if freeze:
                process.send_signal(signal.SIGSTOP)
            await SessionHandler._disconnect_client(object(), _client(process), "s:/w", reason=reason)
            assert process.returncode is not None
            await asyncio.sleep(0.3)
            assert tool.is_running() and tool.status() != psutil.STATUS_ZOMBIE
        finally:
            await _clean(process, tool)

    asyncio.run(scene())


def test_a_process_list_that_cannot_be_read_does_not_keep_the_cli(tmp_path, monkeypatch):
    async def scene():
        process, tool = await _cli(tmp_path)
        monkeypatch.setattr(psutil.Process, "children", lambda *_, **__: 1 / 0)
        try:
            await SessionHandler._disconnect_client(object(), _client(process), "s:/w", reason="user_stop")
            assert process.returncode == 143
        finally:
            await _clean(process, tool)

    asyncio.run(scene())


def test_a_reused_pid_is_never_signalled(tmp_path):
    async def scene():
        process, tool = await _cli(tmp_path)
        try:
            stale = psutil.Process(tool.pid)
            stale._create_time = stale.create_time() - 100
            stale._ident = (stale.pid, stale._create_time)
            await end_tools_of_killed_claude(
                types.SimpleNamespace(pid=1, returncode=-9), [stale], logger=logging.getLogger(__name__), terminate_timeout=0.2
            )
            assert tool.is_running() and tool.status() != psutil.STATUS_ZOMBIE
        finally:
            await _clean(process, tool)

    asyncio.run(scene())
