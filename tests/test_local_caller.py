"""Who is at the other end of a loopback connection, asked of real processes."""
import http.server
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import psutil
import pytest

from tests.test_mail_exchange import homes as homes
from tests.test_mail_outside import post as post
from tests.test_mail_people import _people
from tests.ui_server_test_helpers import csrf_headers
from vibe import local_caller as callers, ui_server
from vibe.local_caller import CallerGone

posix = pytest.mark.skipif(os.name != "posix", reason="sessions of a terminal")
ENDS = ("127.0.0.1", 1), ("127.0.0.1", 2)
ASK = "import time, urllib.request as r; time.sleep({wait}); r.urlopen('http://127.0.0.1:{port}/', timeout=20).read()"


@pytest.fixture
def door(monkeypatch):
    """A page's server that looks at whoever calls. ``ours``: the numbers of Avibe's own processes."""
    seen, came = [], threading.Event()

    class Door(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            psutil.pids()  # Whoever calls is a real process. What was cut loose from this test is known to its guard only from a list.
            try:
                seen.append(callers.local_caller(self.client_address, self.connection.getsockname()))
            except Exception as exc:  # Said in the test, not in this thread.
                seen.append(exc)
            came.set()  # Before the answer: he may have hung up.
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def handle(self):
            try:
                super().handle()
            except ConnectionError:
                pass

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
    monkeypatch.setattr(callers, "_is_his_ssh", lambda process: False)
    monkeypatch.setattr(callers.psutil, "Process", lambda pid: APP)
    assert callers._kept_with_ours(process, {20}) is not his


@pytest.mark.parametrize("platform, exe, responsible, mark", [
    ("darwin", APP.exe(), APP.pid, None),
    ("darwin", APP.exe(), 20, "ses_try"),  # Started by the Agent itself, not by the system.
    ("darwin", APP.exe(), None, "ses_try"),
    ("darwin", "/Applications/Other.app/Contents/MacOS/other", APP.pid, "ses_try"),
    ("darwin", None, APP.pid, "ses_try"),
    ("linux", APP.exe(), APP.pid, "ses_try"),
])
def test_our_app_that_an_agent_had_opened_is_the_users(monkeypatch, platform, exe, responsible, mark):
    def where():
        if exe is None:
            raise psutil.AccessDenied(APP.pid)
        return exe

    monkeypatch.setattr(callers.sys, "platform", platform)
    monkeypatch.setattr(callers, "_responsible", lambda pid: responsible)
    assert callers._session(SimpleNamespace(pid=APP.pid, exe=where, environ=lambda: {"AVIBE_SESSION_ID": "ses_try"})) == mark


def test_the_app_drops_every_mark_of_an_agent():
    from core.caller_context import AVIBE_SPEECH_CALL_ENV, CALLER_CONTEXT_ENV_NAMES, OPENCODE_CONTEXT_ENV

    source = (Path(__file__).parents[1] / "desktop/src-tauri/src/login_launch.rs").read_text(encoding="utf-8")
    listed = source.split("const CALLER_MARKS", 1)[1].split("= [", 1)[1].split("];", 1)[0]
    assert set(re.findall(r'"(\w+)"', listed)) == CALLER_CONTEXT_ENV_NAMES | {AVIBE_SPEECH_CALL_ENV, OPENCODE_CONTEXT_ENV}


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_his_login_by_ssh_is_the_user_though_avibe_was_started_in_it(monkeypatch, platform):
    """Seen on a hosted Mac, 2026-12-28: his sshd shows its connection there, and is kept with whatever was started through it."""
    monkeypatch.setattr(callers.sys, "platform", platform)
    monkeypatch.setattr(callers, "_responsible", lambda pid: 10)
    monkeypatch.setattr(callers, "_unit", lambda pid: "/system.slice/ssh.service")
    monkeypatch.setattr(callers, "_is_our_window", lambda *args: False)
    for ssh in (True, False):
        monkeypatch.setattr(callers, "_is_his_ssh", lambda process, ssh=ssh: ssh)
        assert callers._kept_with_ours(_Process(30, "sshd-session", "/usr/libexec/sshd-session"), {20}) is not ssh


def test_who_is_kept_with_somebody_else_is_none_of_ours(monkeypatch):
    monkeypatch.setattr(callers.sys, "platform", "darwin")
    monkeypatch.setattr(callers, "_responsible", {20: 10, 30: 30, 40: None}.get)
    monkeypatch.setattr(callers, "_is_his_ssh", lambda process: False)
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
        callers.local_caller(("127.0.0.1", 1), ("127.0.0.1", door.port))


def test_a_process_that_ends_while_it_is_looked_at_is_nobody(door, monkeypatch):
    monkeypatch.setattr(callers, "_at_the_other_end", lambda *args: 2 ** 22 + 5)
    monkeypatch.setattr(callers.psutil, "Process", lambda pid: (_ for _ in ()).throw(psutil.NoSuchProcess(pid)))
    with pytest.raises(CallerGone):
        callers.local_caller(*ENDS)


def test_a_program_of_another_user_is_none_of_ours(monkeypatch):
    monkeypatch.setattr(callers, "_at_the_other_end", lambda *args: None)
    monkeypatch.setattr(callers, "_hides", lambda *args: False)
    assert callers.local_caller(*ENDS).agent is None


def _knock(door, *, before="pass", bind=None, after="time.sleep(5)"):
    """A child that speaks only as much as it has to. ``after``: what it does once the page has its question."""
    code = (f"import ctypes, socket, time; {before}; s = socket.socket(); {f's.bind({bind!r}); ' if bind else ''}"
            f"s.connect(('127.0.0.1', {door.port})); s.sendall(b'GET / HTTP/1.0\\r\\n\\r\\n'); {after}")
    return subprocess.Popen([sys.executable, "-c", code], env=_env())


@pytest.fixture
def slow(monkeypatch):
    """The look begins when the caller has had time for his trick."""
    look = callers._at_the_other_end
    monkeypatch.setattr(callers, "_at_the_other_end", lambda *ends: time.sleep(1) or look(*ends))


def test_who_has_hung_up_is_nobody(door, slow):
    """Linux still lists the connection then, without an owner, just as it does for a program of another user."""
    child = _knock(door, after="s.close(); time.sleep(5)")
    try:
        assert isinstance(door.one(), CallerGone)
    finally:
        child.kill()
        child.wait()


@pytest.mark.parametrize("ours_first", [True, False])
def test_the_same_port_on_another_address_is_somebody_else(monkeypatch, ours_first):
    """An open page and an Agent, with one port number between them. Not by the order in which the system lists the two."""
    def Row(local, remote, pid):
        return SimpleNamespace(laddr=local, raddr=remote, pid=pid, status=psutil.CONN_ESTABLISHED)

    page, agent = Row(("::1", 50000), ("::1", 5123), 71), Row(("::ffff:127.0.0.1", 50000), ("::ffff:127.0.0.1", 5123), 72)
    others = [Row(("127.0.0.2", 50000), ("127.0.0.1", 5123), 73), Row(("127.0.0.1", 5123), ("127.0.0.1", 50000), 74), Row(("127.0.0.1", 50000), None, 75)]
    monkeypatch.setattr(callers.sys, "platform", "linux")
    monkeypatch.setattr(callers.psutil, "net_connections", lambda kind: others + ([agent, page] if ours_first else [page, agent]))
    assert callers._at_the_other_end(("127.0.0.1", 50000), ("127.0.0.1", 5123)) == 72
    assert callers._at_the_other_end(("::1", 50000, 0, 0), ("::1", 5123, 0, 0)) == 71
    with pytest.raises(CallerGone):
        callers._at_the_other_end(("127.0.0.3", 50000), ("127.0.0.1", 5123))


@pytest.mark.skipif(sys.platform != "linux", reason="another loopback address without asking for it; a program that hides")
def test_linux_looks_at_the_address_and_at_who_hides(door, monkeypatch):
    child = _knock(door, bind=("127.0.0.2", 0))
    assert door.one().agent == "started by Avibe"
    child.kill()
    child.wait()
    hide = "ctypes.CDLL(None).prctl(4, 0)"
    if os.getuid():  # Nobody hides from root.
        for ssh, agent in ((False, "hides from us"), (True, None)):
            monkeypatch.setattr(callers, "_is_his_ssh", lambda process, ssh=ssh: ssh)
            child = _knock(door, before=hide)
            assert door.one().agent == agent
            child.kill()
            child.wait()


@posix
@pytest.mark.parametrize("name, uid, parent, his", [
    ("sshd-session", 0, ("sshd-session", 0), True), ("sshd", 0, ("sshd", 0), True),
    ("sshd", 0, ("bash", 1), False), ("sshd", 0, ("sshd", 1), False), ("sshd", 1, ("sshd", 0), False), ("python3", 0, ("sshd", 0), False), ("sshd", 0, None, False)])
def test_his_own_sshd_is_the_one_that_root_has_started(monkeypatch, name, uid, parent, his):
    """``uid``: 0 is right (for him: ours; for the parent: root), 1 is somebody else."""
    def Seen(name, uid, parent=None):
        return SimpleNamespace(name=lambda: name, uids=lambda: SimpleNamespace(real=uid), parent=lambda: parent)

    monkeypatch.setattr(callers.os, "getuid", lambda: 1000, raising=False)
    above = Seen(parent[0], 0 if parent[1] == 0 else 1000) if parent else None
    assert callers._is_his_ssh(Seen(name, 1000 if uid == 0 else 1001, above)) is his


def test_windows_has_no_numbers_to_ask_for(monkeypatch):
    """Through OpenSSH there too somebody comes as `sshd.exe`, and `uids` does not exist."""
    monkeypatch.setattr(callers.os, "name", "nt")
    his = callers._is_his_ssh(SimpleNamespace(name=lambda: "sshd.exe", parent=lambda: SimpleNamespace(name=lambda: "sshd.exe")))
    monkeypatch.undo()  # Before pytest makes a path again.
    assert his is False


def test_the_service_and_the_pages_are_the_roots(tmp_path, monkeypatch):
    path = tmp_path / "vibe.pid"
    monkeypatch.setattr(callers.paths, "get_runtime_pid_path", lambda: path)
    assert callers._roots() == {os.getpid()}
    path.write_text("4711\n")
    assert callers._roots() == {os.getpid(), 4711}
    path.write_text("half")
    assert callers._roots() == {os.getpid()}


def test_a_number_that_is_somebody_elses_by_now_makes_nobody_an_agent(tmp_path, monkeypatch):
    """The service is gone, its number is still written down, and another program has it: that one starts nothing of ours."""
    from vibe import runtime

    path = tmp_path / "vibe.pid"
    monkeypatch.setattr(callers.paths, "get_runtime_pid_path", lambda: path)
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        runtime._write_runtime_pid(path, stranger.pid)
        assert callers._roots() == {os.getpid(), stranger.pid}
        real = runtime.process_start_token
        monkeypatch.setattr(runtime, "process_start_token", lambda pid: f"{real(pid)}0")
        assert callers._roots() == {os.getpid()}
        # What cannot be compared stays ours: an Agent is never let through by a doubt.
        monkeypatch.setattr(runtime, "process_start_token", lambda pid: None)
        assert callers._roots() == {os.getpid(), stranger.pid}
    finally:
        stranger.kill()
        stranger.wait()


def test_it_is_quick(door):
    began = time.monotonic()
    subprocess.run(_ask(door), env=_env(), check=True)
    door.one()
    assert time.monotonic() - began < 10


#: What a partner may ask of the page: it lets nobody write to anybody who could not before, and sends nothing.
NOT_HIS_ALONE = {"threads/seen", "letters/fetch", "friends/block", "friends/remove", "friends/find", "friends/edit", "mailboxes/close"}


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
    monkeypatch.setattr(callers, "local_caller", lambda *ends: callers.Caller("curl", "started by Avibe", "ses_bob"))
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
