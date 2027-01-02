"""`vibe remote login` and `rebind` ask a person. Real processes at a real terminal; nothing but their descent differs."""
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import psutil
import pytest

from config import paths
from core.caller_context import AVIBE_CALLER_SOURCE_ENV, AVIBE_RUN_ID_ENV, AVIBE_SESSION_ID_ENV
from vibe import local_caller, runtime

pytestmark = pytest.mark.asks_who_runs_it

REPO = Path(__file__).resolve().parents[1]
MARKS = (AVIBE_SESSION_ID_ENV, AVIBE_RUN_ID_ENV, AVIBE_CALLER_SOURCE_ENV)
ASK = """
import os, sys, time
sys.path.insert(0, sys.argv[1])
if sys.argv[3] == "alone":  # A login of his own: nobody of ours is above it.
    if os.fork():
        os._exit(0)
    os.setsid()
    above = os.getppid()
    while above == os.getppid() and above != 1:
        time.sleep(0.01)
    if len(sys.argv) > 4:  # A number that a former service had is whoever's now, here of what stands above him.
        with open(sys.argv[4], "w") as out:
            out.write(str(os.getppid()))
from vibe.remote_rebind import _interactive
answer = _interactive()
with open(sys.argv[2] + ".part", "w") as out:
    out.write(str(answer))
os.rename(sys.argv[2] + ".part", sys.argv[2])
"""


def asked(tmp_path, *how):
    """What the commands hold for true at a terminal of this process's own, without any mark in the environment."""
    import pty

    answer, (ours, its) = tmp_path / "answer", pty.openpty()
    env = {name: value for name, value in os.environ.items() if name not in MARKS}
    try:
        done = subprocess.run([sys.executable, "-c", ASK, str(REPO), str(answer), *map(str, how or ("child",))], env=env, stdin=its, stdout=its,
                              stderr=subprocess.PIPE, start_new_session=True, timeout=60)
        deadline = time.monotonic() + 30
        while not answer.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert answer.exists(), done.stderr.decode(errors="replace")
        return answer.read_text() == "True"
    finally:
        os.close(ours)
        os.close(its)


def started_by(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    runtime._write_runtime_pid(path, os.getpid())


@pytest.mark.skipif(os.name == "nt", reason="a terminal of its own is a POSIX one here")
def test_an_agent_that_opens_a_terminal_is_no_person(tmp_path):
    started_by(paths.get_runtime_pid_path())
    assert not asked(tmp_path)


@pytest.mark.skipif(os.name == "nt", reason="a terminal of its own is a POSIX one here")
@pytest.mark.parametrize("service_above", [False, True])
def test_the_terminal_of_the_pages_is_a_persons(tmp_path, monkeypatch, service_above):
    """Also where the service has started the pages, and whoever has started Avibe."""
    started_by(paths.get_runtime_ui_pid_path())
    if service_above:
        monkeypatch.setattr(runtime, "process_start_token", lambda _pid: "whenever")
        runtime._write_runtime_pid(paths.get_runtime_pid_path(), os.getppid())
    assert asked(tmp_path)


@pytest.mark.skipif(os.name == "nt", reason="a terminal of its own is a POSIX one here")
def test_a_login_of_his_own_is_a_persons(tmp_path):
    """His shell, or somebody's on a server, a partner that came there by ssh included: nothing of this Avibe is above it."""
    started_by(paths.get_runtime_pid_path())
    assert asked(tmp_path, "alone")


@pytest.mark.skipif(os.name == "nt", reason="a terminal of its own is a POSIX one here")
def test_the_number_of_a_former_service_turns_nobody_away(tmp_path):
    """The computer was started again and Avibe is not running, just when he binds it: the number is that of his own login now."""
    started_by(paths.get_runtime_pid_path())
    assert asked(tmp_path, "alone", paths.get_runtime_pid_path())


@pytest.mark.parametrize("above,agent", [
    ((("sh", 7), ("service", 1)), True), ((("sh", 7), ("pages", 2)), False), ((("pages", 2), ("service", 1)), False),
    ((("marked", 8), ("pages", 2)), True), ((("sh", 7), ("marked", 8)), True), ((("sh", 7),), False)])
def test_the_first_of_ours_on_the_way_up_decides(monkeypatch, above, agent):
    for path, pid in ((paths.get_runtime_pid_path(), 1), (paths.get_runtime_ui_pid_path(), 2)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(pid))
    monkeypatch.setattr(runtime, "recorded_pid_matches", lambda _path, _pid: True)
    line = [SimpleNamespace(pid=pid, name=name) for name, pid in above]
    monkeypatch.setattr(local_caller, "_session", lambda each: "ses1" if each.name == "marked" else None)
    monkeypatch.setattr(local_caller.os, "getsid", lambda _pid: os.getpid(), raising=False)
    monkeypatch.setattr(local_caller.psutil, "Process", lambda *_: SimpleNamespace(pid=os.getpid(), parents=lambda: line))
    assert local_caller.an_agent_runs_this() is agent


@pytest.mark.skipif(os.name == "nt", reason="no terminal sessions there")
def test_cut_loose_from_its_parents_it_is_known_by_its_terminal(monkeypatch):
    started_by(paths.get_runtime_pid_path())
    leader = SimpleNamespace(pid=77, parents=lambda: [SimpleNamespace(pid=os.getpid())])
    monkeypatch.setattr(runtime, "recorded_pid_matches", lambda _path, _pid: True)
    monkeypatch.setattr(local_caller, "_session", lambda _each: None)
    monkeypatch.setattr(local_caller.os, "getsid", lambda _pid: 77)
    monkeypatch.setattr(local_caller.psutil, "Process", lambda pid=None: leader if pid else SimpleNamespace(pid=5, parents=lambda: []))
    assert local_caller.an_agent_runs_this()


def test_only_the_process_that_was_recorded_is_the_service(monkeypatch):
    started_by(paths.get_runtime_pid_path())
    token = runtime.process_start_token(os.getpid())
    monkeypatch.setattr(local_caller, "_session", lambda _each: None)
    monkeypatch.setattr(local_caller.os, "getsid", lambda _pid: os.getpid(), raising=False)
    line = [SimpleNamespace(pid=os.getpid())]
    monkeypatch.setattr(local_caller.psutil, "Process", lambda *_: SimpleNamespace(pid=os.getpid(), parents=lambda: line))
    for now, agent in ((token, True), ("another start", False), (None, False)):
        monkeypatch.setattr(runtime, "process_start_token", lambda _pid, now=now: now)
        assert local_caller.an_agent_runs_this() is agent


def test_what_cannot_be_read_is_no_agent(monkeypatch):
    def gone(*_):
        raise psutil.NoSuchProcess(1)

    monkeypatch.setattr(local_caller.psutil, "Process", gone)
    assert not local_caller.an_agent_runs_this()


@pytest.mark.parametrize('path_for, token, login_agent, restricted', [
    (paths.get_runtime_pid_path, 'same', True, True),
    (paths.get_runtime_ui_pid_path, 'same', False, True),
    (paths.get_runtime_pid_path, 'different', False, False),
    (paths.get_runtime_ui_pid_path, 'different', False, False),
    (paths.get_runtime_pid_path, 'numeric_only', False, False),
    (paths.get_runtime_ui_pid_path, 'numeric_only', False, False),
    (paths.get_runtime_pid_path, 'unknown', False, None),
    (paths.get_runtime_ui_pid_path, 'unknown', False, None),
])
def test_terminal_commands_share_one_identity_and_keep_their_own_policy(
        monkeypatch, path_for, token, login_agent, restricted):
    """A reused number is not a service. Unreadable live starts are not missing records."""
    path = path_for()
    pid = 412
    monkeypatch.setattr(runtime, 'process_start_token', lambda _pid: 'same')
    if token == 'numeric_only':
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(pid))
    else:
        runtime._write_runtime_pid(path, pid)
    monkeypatch.setattr(runtime, 'process_start_token', lambda _pid: None if token == 'unknown' else token)
    monkeypatch.setattr(local_caller.os, 'getsid', lambda _: os.getpid(), raising=False)
    parent = SimpleNamespace(pid=pid, environ=lambda: {}, name=lambda: 'sh')
    monkeypatch.setattr(local_caller.psutil, 'Process', lambda *_: SimpleNamespace(pid=os.getpid(), parents=lambda: [parent]))
    monkeypatch.setattr(local_caller, '_session', lambda _: None)
    assert local_caller.an_agent_runs_this() is login_agent
    if restricted is None:
        with pytest.raises(local_caller.CallerGone):
            local_caller.agent_at_terminal()
    else:
        assert local_caller.agent_at_terminal() is restricted


def test_unreadable_parent_and_a_short_chain_are_different(monkeypatch):
    def unreadable():
        raise psutil.AccessDenied(33)

    monkeypatch.setattr(local_caller.os, 'getsid', lambda _: os.getpid(), raising=False)
    monkeypatch.setattr(local_caller, '_session', lambda _: None)
    for parents in (lambda: [], unreadable):
        monkeypatch.setattr(local_caller.psutil, 'Process', lambda *_: SimpleNamespace(pid=os.getpid(), parents=parents, ppid=lambda: 0))
        assert not local_caller.an_agent_runs_this()
        if parents is unreadable:
            with pytest.raises(local_caller.CallerGone):
                local_caller.agent_at_terminal()
        else:
            assert not local_caller.agent_at_terminal()


def test_a_record_that_is_being_written_is_no_agent(monkeypatch):
    from storage.lock import MigrationLockTimeout

    def busy(*_args, **_kwargs):
        raise MigrationLockTimeout("busy")

    started_by(paths.get_runtime_pid_path())
    monkeypatch.setattr(runtime, "recorded_pid_matches", busy)
    monkeypatch.setattr(local_caller.psutil, "Process", lambda *_: SimpleNamespace(pid=5, parents=lambda: [SimpleNamespace(pid=os.getpid())]))
    assert not local_caller.an_agent_runs_this()


@pytest.mark.parametrize('ours', [False, True])
@pytest.mark.parametrize('source', ['command', 'shell', 'server', 'socket', 'leader'])
def test_persistent_terminal_without_the_original_parent(monkeypatch, ours, source):
    from core.terminal_service import _tmux_socket_name

    if source not in ('command', 'shell') and os.name != 'posix':
        pytest.skip('POSIX terminal server')
    socket = _tmux_socket_name() if ours else 'default'
    address = f'/tmp/a,b/tmux-7/{socket}'
    value = f'{address},128,0'
    monkeypatch.delenv('TMUX', raising=False)
    if source == 'command':
        monkeypatch.setenv('TMUX', value)

    def hidden():
        raise psutil.AccessDenied(128)

    def connections(*, kind):
        assert kind == 'unix'
        return [SimpleNamespace(laddr=address, raddr='')]

    server = SimpleNamespace(pid=128, name=lambda: 'tmux: server', environ=hidden,
                             uids=lambda: SimpleNamespace(real=os.getuid()),
                             cmdline=lambda: ['tmux', '-L', socket] if source == 'server' else ['tmux: server'],
                             net_connections=connections if source in ('socket', 'leader') else lambda **_: [])
    shell = SimpleNamespace(pid=129, name=lambda: 'sh', parents=lambda: [server], status=lambda: psutil.STATUS_SLEEPING,
                            environ=lambda: {'TMUX': value} if source == 'shell' else {})
    current = SimpleNamespace(pid=os.getpid(), ppid=lambda: 0, parents=lambda: [] if source in ('command', 'leader') else [shell, server])
    monkeypatch.setattr(local_caller, '_session', lambda _: None)
    monkeypatch.setattr(local_caller.os, 'getsid', lambda _: shell.pid if source == 'leader' else os.getpid(), raising=False)
    monkeypatch.setattr(local_caller.psutil, 'Process', lambda pid=None: shell if pid == shell.pid else current)
    assert local_caller.an_agent_runs_this() is False
    assert local_caller.agent_at_terminal() is ours


@pytest.mark.parametrize('error', ['not-a-number', '0', 'denied', 'absent'])
def test_terminal_distinguishes_a_missing_pid_from_an_unreadable_one(monkeypatch, error):
    path = paths.get_runtime_pid_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if error == 'denied':
        path.mkdir()  # An existing path which cannot be opened as a file, even as root.
    elif error != 'absent':
        path.write_text(error)
    monkeypatch.delenv('TMUX', raising=False)
    monkeypatch.setattr(local_caller, '_session', lambda _: None)
    monkeypatch.setattr(local_caller.os, 'getsid', lambda _: os.getpid(), raising=False)
    monkeypatch.setattr(local_caller.psutil, 'Process', lambda: SimpleNamespace(pid=os.getpid(), ppid=lambda: 0, parents=lambda: []))
    assert not local_caller.an_agent_runs_this()
    if error == 'absent':
        assert not local_caller.agent_at_terminal()
    else:
        with pytest.raises(local_caller.CallerGone):
            local_caller.agent_at_terminal()


@pytest.mark.parametrize('contents', ['not-a-number', '-1', 'denied'])
def test_terminal_record_cannot_be_verified_if_reading_it_fails_under_lock(monkeypatch, contents):
    path = paths.get_runtime_ui_pid_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if contents == 'denied':
        path.mkdir()
    else:
        path.write_text(contents)
    assert not runtime.recorded_pid_matches(path, 128)
    with pytest.raises(OSError):
        runtime.recorded_pid_matches(path, 128, require_readable=True)
