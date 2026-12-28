"""Who is at the other end of a loopback connection, asked of real processes."""
import http.server
import os
import subprocess
import sys
import threading
import time

import psutil
import pytest

from vibe import local_caller as callers
from vibe.local_caller import CallerGone

posix = pytest.mark.skipif(os.name != "posix", reason="sessions of a terminal")
ASK = "import time, urllib.request as r; time.sleep({wait}); r.urlopen('http://127.0.0.1:{port}/', timeout=20).read()"


@pytest.fixture
def door(monkeypatch):
    """A page's server that looks at whoever calls. ``ours``: the numbers of Avibe's own processes."""
    seen, came = [], threading.Event()

    class Door(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                seen.append(callers.local_caller(self.client_address[1], self.server.server_address[1]))
            except Exception as exc:  # Said in the test, not in this thread.
                seen.append(exc)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            came.set()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Door)
    server.ours = {os.getpid()}
    monkeypatch.setattr(callers, "_roots", lambda: server.ours)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def one():
        assert came.wait(30)
        came.clear()
        return seen.pop()

    server.one, server.port = one, server.server_address[1]
    yield server
    server.shutdown()
    server.server_close()


def _env(**more):
    return {**{k: v for k, v in os.environ.items() if not k.startswith("AVIBE_")}, **more}


def _ask(door, wait=0):
    return [sys.executable, "-c", ASK.format(wait=wait, port=door.port)]


def _cut_loose(door, *, env, own_session=True):
    """Its parent is gone when it calls. ``own_session``: not even the terminal session of whoever started it is left."""
    code = f"import subprocess; subprocess.Popen({_ask(door, 1)!r}, start_new_session={own_session})"
    subprocess.run([sys.executable, "-c", code], env=env, check=True, start_new_session=True)


def test_whatever_avibe_started_is_an_agent(door):
    subprocess.run(_ask(door), env=_env(), check=True)
    caller = door.one()
    assert caller.agent == "started by Avibe" and caller.session is None and "python" in caller.name.lower()


@posix
def test_through_shells_of_its_own_too(door, tmp_path):
    script = tmp_path / "ask.sh"
    script.write_text(f'"{sys.executable}" -c "{ASK.format(wait=0, port=door.port)}"\ntrue\n')
    subprocess.run(["/bin/sh", "-c", f"/bin/sh {script}; true"], env=_env(), check=True)
    assert door.one().agent == "started by Avibe"


def test_one_that_carries_a_session_is_an_agent_wherever_it_comes_from(door):
    door.ours = {2 ** 22 + 1}  # Nobody's parent.
    subprocess.run(_ask(door), env=_env(AVIBE_SESSION_ID="ses_try"), check=True)
    caller = door.one()
    assert (caller.agent, caller.session) == ("carries a Session", "ses_try")


@posix
def test_cut_loose_it_is_known_by_what_it_carries(door):
    _cut_loose(door, env=_env(AVIBE_SESSION_ID="ses_try"))
    assert door.one()[1:] == ("carries a Session", "ses_try")


@posix
def test_the_shell_that_started_it_gives_it_away(door):
    """Nothing in its environment, no parent. But the leader of its terminal session still runs, and Avibe started that one."""
    code = f"import subprocess, time; subprocess.run([{sys.executable!r}, '-c', {f'import subprocess; subprocess.Popen({_ask(door, 1)!r})'!r}]); time.sleep(4)"
    leader = subprocess.Popen([sys.executable, "-c", code], env=_env(), start_new_session=True)
    try:
        assert door.one().agent == "in the shell of one"
    finally:
        leader.kill()
        leader.wait()


@posix
def test_the_known_limit_and_a_person(door):
    """No parents, no mark, no session: so looks a browser that the user opened himself, and so looks an Agent that hides."""
    _cut_loose(door, env=_env())
    caller = door.one()
    assert caller.agent is None and caller.session is None and caller.name


def test_nobody_there_is_nobody(door):
    with pytest.raises(CallerGone):
        callers.local_caller(1, door.port)


def test_a_process_that_ends_while_it_is_looked_at_is_nobody(door, monkeypatch):
    monkeypatch.setattr(callers, "_at_the_other_end", lambda *args: 2 ** 22 + 5)
    monkeypatch.setattr(callers.psutil, "Process", lambda pid: (_ for _ in ()).throw(psutil.NoSuchProcess(pid)))
    with pytest.raises(CallerGone):
        callers.local_caller(1, door.port)


def test_a_program_of_another_user_is_none_of_ours(monkeypatch):
    monkeypatch.setattr(callers, "_at_the_other_end", lambda *args: None)
    assert callers.local_caller(1, 2).agent is None


def test_the_service_and_the_pages_are_the_roots(tmp_path, monkeypatch):
    path = tmp_path / "vibe.pid"
    monkeypatch.setattr(callers.paths, "get_runtime_pid_path", lambda: path)
    assert callers._roots() == {os.getpid()}
    path.write_text("4711\n")
    assert callers._roots() == {os.getpid(), 4711}
    path.write_text("half")
    assert callers._roots() == {os.getpid()}


def test_it_is_quick(door):
    began = time.monotonic()
    subprocess.run(_ask(door), env=_env(), check=True)
    door.one()
    assert time.monotonic() - began < 10
