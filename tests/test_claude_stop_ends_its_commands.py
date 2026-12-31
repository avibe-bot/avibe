"""A Claude CLI that had to be killed leaves none of its commands running."""

import asyncio
import logging
import os
import signal
import sys
import types

import psutil
import pytest

from core.handlers.session_handler import SessionHandler
from core.services import running_agents
from modules.agents import claude_process_reaper as reaper

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="SIGSTOP is POSIX only")

# Stands in for the CLI: it starts one command in a session of its own, as Claude Code does, and
# ends it when it is asked to leave. A frozen one is not able to. Each command names the test's
# folder: so the test finds it, and may signal it, after its CLI has gone.
CLI = """
import os, signal, subprocess, sys, time
kind, folder, code = sys.argv[1:]
SLEEP = "import time; time.sleep(60)"
env = dict(os.environ)
command = [sys.executable, "-c", SLEEP, folder]
if kind == "helper":
    del env["AVIBE_SESSION_ID"]
if kind in ("nested", "helper"):
    command = [sys.executable, "-c", "import subprocess, sys; subprocess.run([sys.executable, '-c', '" + SLEEP + "', sys.argv[1]])", folder]
elif kind == "refuses":
    command = [sys.executable, "-c", "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); " + SLEEP, folder]
elif kind == "goes on":
    command = ["/bin/sh", "-c", 'sleep 0.6; "$1" -c "' + SLEEP + '" "$2"; true', "sh", sys.executable, folder]
tool = subprocess.Popen(command, stdout=subprocess.DEVNULL, start_new_session=True, env=env)
def leave(*_):
    if kind == "ends":
        tool.kill()
    sys.exit(int(code))
signal.signal(signal.SIGTERM, leave)
time.sleep(0.3)
print("ready", flush=True)
time.sleep(60)
"""


async def _cli(tmp_path, kind="ends", code=143):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", CLI, kind, str(tmp_path), str(code), stdout=asyncio.subprocess.PIPE,
        env={**os.environ, "AVIBE_SESSION_ID": "ses-claude"},
    )
    assert await process.stdout.readline() == b"ready\n"
    return process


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


def _close(process, reason="user_stop"):
    return SessionHandler._disconnect_client(object(), _client(process), "s:/w", reason=reason)


def _commands(tmp_path, process):
    found = []
    for command in psutil.process_iter(["pid", "cmdline", "status"]):
        if command.info["status"] != psutil.STATUS_ZOMBIE and str(tmp_path) in (command.info["cmdline"] or []):
            if command.pid != process.pid:
                found.append(command)
    return found


def _scene(tmp_path, run, kind="ends", code=143):
    async def scene():
        process = await _cli(tmp_path, kind, code)
        try:
            assert _commands(tmp_path, process)
            await run(process)
        finally:
            for left in (process, *_commands(tmp_path, process)):
                try:
                    left.kill()
                except (ProcessLookupError, psutil.NoSuchProcess):
                    pass
            await process.wait()

    asyncio.run(scene())


@pytest.mark.parametrize("kind", ["ends", "nested", "refuses", "goes on"])
def test_the_commands_of_a_frozen_cli_end_with_it(tmp_path, monkeypatch, kind):
    async def run(process):
        process.send_signal(signal.SIGSTOP)
        await _close(process)
        assert process.returncode == -signal.SIGKILL
        await asyncio.sleep(0.2)
        assert _commands(tmp_path, process) == []

    _scene(tmp_path, run, kind)


def test_the_commands_of_a_cli_that_crashes_on_its_way_out_end_too(tmp_path):
    async def run(process):
        await _close(process)
        assert process.returncode == 1
        await asyncio.sleep(0.2)
        assert _commands(tmp_path, process) == []

    _scene(tmp_path, run, "keeps", code=1)


@pytest.mark.parametrize("code", [0, 143])
def test_a_cli_that_left_by_itself_has_settled_its_commands(tmp_path, code):
    async def run(process):
        await _close(process)
        assert process.returncode == code
        await asyncio.sleep(0.2)
        assert len(_commands(tmp_path, process)) == 1

    _scene(tmp_path, run, "keeps", code=code)


def test_avibes_own_job_under_a_command_stays_with_all_it_runs(tmp_path):
    # An Agent that updates Avibe: the helper that restarts it still stands under the shell.
    async def run(process):
        process.send_signal(signal.SIGSTOP)
        await _close(process)
        assert process.returncode == -signal.SIGKILL
        await asyncio.sleep(0.2)
        assert len(_commands(tmp_path, process)) == 2

    _scene(tmp_path, run, "helper")


def test_the_cli_is_closed_when_its_commands_cannot_be_read(tmp_path, monkeypatch):
    async def run(process):
        monkeypatch.setattr(reaper, "_commands_under", lambda _roots: 1 / 0)
        await _close(process)
        assert process.returncode == 143

    _scene(tmp_path, run)


def test_the_cli_is_closed_when_the_look_hangs(tmp_path, monkeypatch):
    async def run(process):
        monkeypatch.setattr(reaper, "CLAUDE_COMMANDS_READ_SECONDS", 0.1)
        monkeypatch.setattr(reaper, "_commands_under", lambda _roots: reaper.time.sleep(1.5) or [])
        await asyncio.wait_for(_close(process), 1.2)
        assert process.returncode == 143

    _scene(tmp_path, run)


def test_the_cli_is_closed_when_the_stop_is_cancelled_during_the_look(tmp_path, monkeypatch):
    async def run(process):
        monkeypatch.setattr(reaper, "_commands_under", lambda _roots: reaper.time.sleep(0.5) or [])
        closing = asyncio.create_task(_close(process))
        await asyncio.sleep(0.1)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert process.returncode == 143

    _scene(tmp_path, run)


def test_a_reused_pid_is_never_signalled(tmp_path):
    async def run(process):
        (command,) = _commands(tmp_path, process)
        stale = psutil.Process(command.pid)
        stale._create_time = stale.create_time() - 100
        stale._ident = (stale.pid, stale._create_time)
        killed = types.SimpleNamespace(pid=1, returncode=-9)
        await reaper.end_commands_of_killed_claude(
            killed, [stale], logger=logging.getLogger(__name__), terminate_timeout=0.2
        )
        await asyncio.sleep(0.2)
        assert reaper._still_running(psutil.Process(command.pid))
        command.kill()

    _scene(tmp_path, run)


def test_a_number_that_is_no_longer_our_cli_names_nothing(tmp_path):
    async def scene():
        # Somebody else's child, with a command of its own under it.
        shell = await asyncio.create_subprocess_exec(
            "/bin/sh", "-c", '"$@"; true', "sh", sys.executable, "-c", CLI, "ends", str(tmp_path), "143",
            stdout=asyncio.subprocess.PIPE, env={**os.environ, "AVIBE_SESSION_ID": "ses-claude"},
        )
        try:
            assert await shell.stdout.readline() == b"ready\n"
            (other,) = psutil.Process(shell.pid).children()
            assert other.children()
            assert await reaper.claude_commands(types.SimpleNamespace(pid=other.pid, returncode=None)) == []
        finally:
            for left in _commands(tmp_path, shell):
                left.kill()
            await shell.wait()

    asyncio.run(scene())


class Fake:
    def __init__(self, pid, ppid, born, env="ses-claude"):
        self.pid, self.info, self.born, self.env, self.signals = pid, {"ppid": ppid}, born, env, []
        self.gone = False

    def create_time(self):
        if self.born is None:
            raise psutil.NoSuchProcess(self.pid)
        return self.born

    def environ(self):
        if self.env is None:
            raise psutil.AccessDenied(self.pid)
        return {"AVIBE_SESSION_ID": self.env} if self.env else {"HOME": "/h"}

    is_running = lambda self: not self.gone and "KILL" not in self.signals
    status = lambda self: "running"
    terminate = lambda self: self.signals.append("TERM")
    kill = lambda self: self.signals.append("KILL")


def _list(monkeypatch, *processes):
    monkeypatch.setattr(reaper.psutil, "process_iter", lambda _attrs: list(processes))


def test_a_process_older_than_its_parent_is_somebody_elses(monkeypatch):
    # Windows keeps the number of a parent that has gone, and gives it out again.
    cli, shell, stranger = Fake(10, 1, 1.0), Fake(20, 10, 5.0), Fake(30, 20, 3.0)
    strangers_child, own = Fake(40, 30, 6.0), Fake(50, 20, 7.0)
    _list(monkeypatch, cli, shell, stranger, strangers_child, own)
    assert reaper._commands_under([cli]) == [shell, own]


def test_a_parent_that_went_during_the_look_vouches_for_no_child(monkeypatch):
    # Its number went to a process of another chat, whose child is younger than the old parent.
    shell, others_child = Fake(20, 10, 2.0), Fake(30, 20, 9.0, env="ses-other")

    def look(_attrs):
        shell.gone = True
        return [others_child]

    monkeypatch.setattr(reaper.psutil, "process_iter", look)
    assert reaper._commands_under([shell]) == []


def test_a_command_that_goes_during_the_look_hides_no_other(monkeypatch):
    cli, gone, other = Fake(10, 1, 1.0), Fake(20, 10, None), Fake(30, 10, 2.0)
    _list(monkeypatch, cli, gone, other)
    assert reaper._commands_under([cli]) == [other]


def test_a_command_whose_environment_cannot_be_read_is_left_alone(monkeypatch):
    cli, unread, under_it = Fake(10, 1, 1.0), Fake(20, 10, 2.0, env=None), Fake(30, 20, 3.0)
    _list(monkeypatch, cli, unread, under_it)
    assert reaper._commands_under([cli]) == []


def test_a_helper_caught_while_it_starts_stays_with_what_it_runs(monkeypatch):
    # At the first look it still had the shell's environment; now it is Avibe's, and runs another chat's Claude.
    shell, helper, worker = Fake(20, 10, 2.0), Fake(30, 20, 3.0, env=""), Fake(40, 30, 4.0, env="ses-other")
    _list(monkeypatch, shell, helper, worker)
    asyncio.run(reaper.end_commands_of_killed_claude(
        types.SimpleNamespace(pid=10, returncode=-9), [shell, helper, worker],
        logger=logging.getLogger(__name__), terminate_timeout=0.1,
    ))
    assert (shell.signals, helper.signals, worker.signals) == (["TERM", "KILL"], [], [])


def test_nothing_is_signalled_once_nobody_waits(monkeypatch):
    command = Fake(20, 10, 2.0)
    monkeypatch.setattr(reaper, "CLAUDE_COMMANDS_READ_SECONDS", 0.1)
    monkeypatch.setattr(reaper.psutil, "process_iter", lambda _attrs: reaper.time.sleep(0.5) or [])

    async def scene():
        await reaper.end_commands_of_killed_claude(
            types.SimpleNamespace(pid=10, returncode=-9), [command],
            logger=logging.getLogger(__name__), terminate_timeout=0.1,
        )
        await asyncio.sleep(1.5)

    asyncio.run(scene())
    assert command.signals == []


@pytest.mark.parametrize(("frozen", "left"), [(True, 0), (False, 1)], ids=["killed", "left by itself"])
def test_end_decides_on_the_commands_by_how_the_cli_left(tmp_path, monkeypatch, frozen, left):
    async def run(process):
        client = _client(process)
        controller = types.SimpleNamespace(session_turns=None, session_handler=types.SimpleNamespace(
            claude_sessions={"b:/w": client},
            _mark_claude_teardown_intentional=lambda _key, c, stopped: setattr(c, "_vibe_intentional_teardown", True),
        ))

        async def refused(*_args, **_kwargs):
            return {"ok": False, "error": "stop_failed"}

        monkeypatch.setattr(running_agents, "_stop_active_agent", refused)
        if frozen:
            process.send_signal(signal.SIGSTOP)
        await running_agents._end_active_agent(
            controller, backend="claude", session_id=None, clicked_session_id=None,
            composite_key="b:/w", base_session_id="b", base="b", owner_unknown=False,
        )
        await asyncio.sleep(0.2)
        assert len(_commands(tmp_path, process)) == left

    _scene(tmp_path, run, "keeps")


def test_end_does_not_signal_the_number_of_a_cli_that_has_gone(monkeypatch):
    process = types.SimpleNamespace(pid=os.getppid(), returncode=None)
    client = types.SimpleNamespace(_transport=types.SimpleNamespace(_process=process))
    controller = types.SimpleNamespace(
        session_handler=types.SimpleNamespace(claude_sessions={"b:/w": client}), session_turns=None
    )

    async def stop_and_close(*_args, **_kwargs):
        process.returncode = 0
        controller.session_handler.claude_sessions.clear()
        return {"ok": True, "action": "stopped"}

    signalled = []
    monkeypatch.setattr(running_agents, "_stop_active_agent", stop_and_close)
    monkeypatch.setattr(
        "modules.agents.claude_process_reaper._signal_pid", lambda pid, sig, logger: signalled.append(pid)
    )
    result = asyncio.run(running_agents._end_active_agent(
        controller, backend="claude", session_id=None, clicked_session_id=None,
        composite_key="b:/w", base_session_id="b", base="b", owner_unknown=False,
    ))
    assert result["ok"] and result["process_killed"]
    assert signalled == []
