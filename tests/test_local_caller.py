"""Who is at the other end of a loopback connection, asked of real processes."""
import http.server
import os
import subprocess
import sys
import threading
import time

import psutil
import pytest

from tests.test_mail_exchange import homes as homes
from tests.test_mail_outside import post as post
from tests.test_mail_people import _people
from tests.ui_server_test_helpers import csrf_headers
from vibe import local_caller as callers, ui_server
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
    caller = door.one()  # No word on the Session: these tests may be run by one themselves.
    assert caller.agent == "started by Avibe" and "python" in caller.name.lower()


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


@pytest.mark.skipif(sys.platform != "darwin", reason="whom macOS holds responsible")
def test_macos_still_knows_with_whom_it_belongs(door):
    """No parents, no mark in its environment, a terminal session of its own: one line in a shell is enough for that."""
    _cut_loose(door, env=_env())
    assert door.one()[1:] == ("kept with Avibe by the system", None)


class _Process:
    def __init__(self, pid, name, exe):
        self.pid, self._name, self._exe = pid, name, exe

    def name(self):
        return self._name

    def exe(self):
        return self._exe


APP = _Process(10, "avibe-desktop", "/Applications/Avibe.app/Contents/MacOS/avibe-desktop")
WEB = "/System/Library/Frameworks/WebKit.framework/Versions/A/XPCServices/com.apple.WebKit.Networking.xpc/Contents/MacOS/com.apple.WebKit.Networking"


@pytest.mark.parametrize("process, his", [
    (APP, True),
    (_Process(11, "com.apple.WebKit.Networking", WEB), True),
    (_Process(12, "com.apple.WebKit.Networking", "/System/Volumes/Preboot/Cryptexes/OS" + WEB), True),  # Where macOS 26 has it.
    (_Process(13, "com.apple.WebKit.Networking", "/tmp" + WEB), False),
    (_Process(14, "curl", "/usr/bin/curl"), False),
    (_Process(15, "avibe-desktop", "/tmp/avibe-desktop"), False),
])
def test_the_window_of_our_own_app_is_the_user(monkeypatch, process, his):
    """Everything here is kept with Avibe by the system, since the App has started the service. Seen on a real Mac, 2026-12-28."""
    monkeypatch.setattr(callers.sys, "platform", "darwin")
    monkeypatch.setattr(callers, "_responsible", lambda pid: APP.pid)
    monkeypatch.setattr(callers.psutil, "Process", lambda pid: APP)
    assert callers._kept_with_ours(process, {20}) is not his


def test_who_is_kept_with_somebody_else_is_none_of_ours(monkeypatch):
    monkeypatch.setattr(callers.sys, "platform", "darwin")
    monkeypatch.setattr(callers, "_responsible", {20: 10, 30: 30, 40: None}.get)
    assert not callers._kept_with_ours(_Process(30, "Google Chrome Helper", "/x"), {20}) and not callers._kept_with_ours(_Process(40, "x", "/x"), {20})


@pytest.mark.parametrize("text, unit", [
    ("0::/system.slice/avibe.service\n", "/system.slice/avibe.service"),
    ("0::/user.slice/user-1000.slice/user@1000.service/app.slice/avibe.service\n", "/user.slice/user-1000.slice/user@1000.service/app.slice/avibe.service"),
    ("0::/user.slice/user-1000.slice/session-3.scope\n", None),  # Opened from the same terminal, his browser stands here too.
    ("0::/user.slice/user-1000.slice/user@1000.service\n", None),
    ("0::/\n", None), ("", None), ("12:cpu:/x.service\n", None),
])
def test_only_a_service_of_systemd_tells_with_whom_a_program_belongs(monkeypatch, text, unit):
    monkeypatch.setattr(callers.Path, "read_text", lambda self, **kwargs: text)
    assert callers._unit(1) == unit


@posix
def test_the_known_limit_and_a_person(door, monkeypatch):
    """Nothing at all is left: so looks a browser that the user opened himself, and so looks a program that an Agent had the system start."""
    monkeypatch.setattr(callers, "_kept_with_ours", lambda *args: False)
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


#: What a partner may ask of the page: it lets nobody write to anybody who could not before, and sends nothing.
NOT_HIS_ALONE = {"letters/fetch", "quiet/hand_over", "friends/block", "friends/withdraw", "friends/remove", "friends/find", "friends/edit", "mailboxes/close"}


def test_every_act_of_the_mail_pages_is_one_or_the_other():
    """Whoever adds one has to say which: may an Agent do it in its user's name?"""
    acts = {route.path.removeprefix("/api/mail/") for route in ui_server.app.routes
            if getattr(route, "path", "").startswith("/api/mail/") and "POST" in (route.methods or ())}
    his = {path.removeprefix("/api/mail/") for path in ui_server._HIS_OWN_HAND}
    assert acts == his | NOT_HIS_ALONE and not his & NOT_HIS_ALONE


@pytest.fixture
def pages(homes, post, monkeypatch):  # noqa: F811
    engine = homes.use("Two").engine
    monkeypatch.setattr(ui_server, "_projects_engine", lambda *args, **kwargs: engine)
    client = ui_server.app.test_client()
    headers = csrf_headers(client)

    def add(address, **more):
        return client.request("POST", "/api/mail/friends/add", headers={**headers, **more}, json={"address": address})

    return add


def test_only_the_user_puts_somebody_into_his_contacts(homes, pages, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr(callers, "local_caller", lambda port, own: callers.Caller("curl", "started by Avibe", "ses_bob"))
    with caplog.at_level("INFO"):
        answer = pages("evil@acme.example")
    assert answer.status_code == 403 and _people(homes) == []
    assert any("friends/add refused" in line and "curl" in line and "ses_bob" in line for line in caplog.messages)

    def gone(*args):
        raise CallerGone

    monkeypatch.setattr(callers, "local_caller", gone)
    assert pages("evil@acme.example").status_code == 503 and _people(homes) == []
    caplog.clear()
    monkeypatch.setattr(callers, "local_caller", lambda *args: callers.Caller("Safari"))
    with caplog.at_level("INFO"):
        answer = pages("li@acme.example")
    assert answer.status_code == 200 and [each["address"] for each in _people(homes)] == ["li@acme.example"]
    line, = [line for line in caplog.messages if line.startswith("Mail: /api/mail/friends/add")]
    assert "Safari" in line and answer.get_json()["id"] in line and "li@acme" not in line  # By which road, and which entry. Not who.
