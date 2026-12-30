"""`vibe remote login --account`: an Agent outside Avibe, a link that waits by itself, and one named account.

The claim, its journal and the publication are the real ones; avibe.bot is the contract peer from
``test_personal_claims``. The waiting half runs here in this process instead of one of its own.
"""
import json
import os
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from config import paths
from config.v2_config import V2Config
from core import binding_notice
from tests.test_pairing_recovery import pairing_host as pairing_host
from tests.test_personal_claims import claim_peer as claim_peer
from tests.test_remote_rebind_cli import bound_terminal as bound_terminal, terminal as terminal
from vibe import cli, personal_claims, remote_access, remote_login, remote_login_agent as agent, remote_rebind, runtime

OWNER = "actual@fixture.test"
LINK = "https://avibe.bot/connect/ABCD234567"
DELIVER_NOW = binding_notice.deliver_now


@pytest.fixture(autouse=True)
def service(monkeypatch):
    seen = SimpleNamespace(running=False, starts=[], code=0, tunnel=True, posted=[])
    read_state = remote_rebind.read_state

    def start(**how):
        seen.starts.append(how)
        seen.running = seen.code == 0
        return seen.code

    monkeypatch.setattr(cli, "_generation_downgrade_blocks", lambda _command: False)
    monkeypatch.setattr(cli, "_start_from_cli", start)
    monkeypatch.setattr(runtime, "verified_service_running", lambda: seen.running)
    monkeypatch.setattr(runtime, "ui_pid_file_points_to_running_ui", lambda: seen.running)
    monkeypatch.setattr(remote_rebind, "read_state", lambda: (read_state()[0], seen.tunnel, read_state()[2]))
    monkeypatch.setattr(binding_notice, "deliver_now", lambda: seen.posted.append(binding_notice._owed()))
    return seen


@pytest.fixture
def halves(claim_peer, monkeypatch):
    """`start` with its waiting half in this process: `finish` lets it go on after the link was shown."""
    seen = SimpleNamespace(peer=claim_peer, go=threading.Event(), codes=[], threads=[])

    def spawn(wanted):
        first, ready = [], threading.Event()

        def announce(line):
            first.append(line)
            ready.set()
            if "url" in line:
                assert seen.go.wait(10)

        def run():
            seen.codes.append(agent._carry(wanted, announce, tick=0.01))

        seen.threads.append(threading.Thread(target=run))
        seen.threads[-1].start()
        assert ready.wait(10)
        return first[0]

    def finish():
        seen.go.set()
        for thread in seen.threads:
            thread.join(10)
            assert not thread.is_alive()
        return seen.codes[-1]

    seen.finish = finish
    monkeypatch.setattr(agent, "_spawn", spawn)
    yield seen
    finish() if seen.threads else None


def _instance():
    return V2Config.load().remote_access.vibe_cloud.instance_id


def _command(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["vibe", "remote", *argv])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    return stopped.value.code


@pytest.mark.parametrize("named", [OWNER, "Actual@Fixture.TEST", "owner-id"])
def test_the_link_comes_at_once_and_the_named_account_binds_without_a_question(halves, service, monkeypatch, capsys, named):
    assert _command(monkeypatch, "login", "--account", named) == 0

    shown = capsys.readouterr().out
    assert LINK in shown and named in shown and "vibe remote login --wait" in shown and not _instance()
    assert json.loads(agent._path().read_text())["state"] == "waiting" and agent._path().stat().st_mode & 0o077 == 0
    assert _command(monkeypatch, "status", "--json") == 0
    assert json.loads(capsys.readouterr().out)["login"]["state"] == "waiting"

    assert halves.finish() == 0
    assert _instance() == "inst_A" and halves.peer.decisions == ["owner-id"] and service.starts == [{"open_browser": False}]
    # Nobody at this computer was asked, so its owner is told, with the account that is bound.
    assert [(debt["host"], debt["email"]) for debt in service.posted] == [("fixture.avibe.bot", OWNER)]

    assert _command(monkeypatch, "login", "--wait") == 0
    assert "open https://fixture.avibe.bot" in capsys.readouterr().out


@pytest.mark.parametrize("named", [
    "other@fixture.test", "actual@fixture.tes", "xactual@fixture.test", "actual@fixture.test.example", "someone-else",
    "act\u212aal@fixture.test", "owner-i", "OWNER-ID"])
def test_any_other_account_is_refused_and_never_named(halves, service, monkeypatch, capsys, caplog, named):
    assert agent.start(named) == 0
    assert halves.finish() == 1
    assert halves.peer.decisions == ["decline"] and not _instance() and not service.starts and not service.posted

    assert agent.wait() == 1

    captured = capsys.readouterr()
    assert "is not the one you named" in captured.err and "Ask the user" in captured.err
    everywhere = (captured.out + captured.err + caplog.text + agent._path().read_text()).replace(named, "")
    assert OWNER not in everywhere and "owner-id" not in everywhere


def test_kelvin_is_not_a_k_and_only_the_whole_address_counts():
    grant = SimpleNamespace(email="k@fixture.test", subject="owner-id")
    assert personal_claims._names("K@FIXTURE.test", grant)
    assert not personal_claims._names("\u212a@fixture.test", grant) and not personal_claims._names("k@fixture.test ", grant)


@pytest.mark.parametrize("named", ["", " ", "a b", "@", "a@b", "a@b@c.d", "Name <a@b.example>", "x" * 201, "a@b.example\nc", "a\u202eb"])
def test_what_is_not_an_account_starts_nothing(claim_peer, monkeypatch, capsys, named):
    monkeypatch.setattr(agent, "_spawn", lambda _wanted: pytest.fail("a link was asked for"))

    assert agent.start(named) == 1 and "Ask the user for it" in capsys.readouterr().err and not claim_peer.calls


@pytest.mark.parametrize("name", ["AVIBE_SESSION_ID", "AVIBE_RUN_ID", "AVIBE_CALLER_SOURCE", "authority"])
def test_inside_avibe_there_is_no_such_road(claim_peer, monkeypatch, capsys, name):
    if name == "authority":
        monkeypatch.setattr(cli, "_cli_invocation_authority", lambda: object())
    else:
        monkeypatch.setenv(name, "x1")
    monkeypatch.setattr(agent, "_spawn", lambda _wanted: pytest.fail("a link was asked for"))

    assert agent.start(OWNER) == 1 and agent.carry(OWNER) == 1

    said = capsys.readouterr().err
    assert "turn on remote access" in said and "--account" not in said and not claim_peer.calls and not agent._read()


def test_a_bound_computer_is_left_as_it_is(bound_terminal, monkeypatch, capsys):
    monkeypatch.setattr(agent, "_spawn", lambda _wanted: pytest.fail("a link was asked for"))

    assert agent.start("other@fixture.test") == 0
    said = capsys.readouterr().out
    assert "was not\ncompared" in said and "Tell the user" in said and "https://fixture.avibe.bot" in said
    assert _instance() == "inst_A" and not bound_terminal.peer.calls


def test_a_second_call_shows_the_same_link_and_another_account_does_not_replace_it(halves, monkeypatch, capsys):
    assert agent.start(OWNER) == 0
    first, _ = capsys.readouterr(), monkeypatch.setattr(agent, "_spawn", lambda _wanted: pytest.fail("a second link was asked for"))

    assert agent.start(OWNER) == 0 and capsys.readouterr().out == first.out
    assert agent.start("other@fixture.test") == 1 and "--cancel" in capsys.readouterr().err


def test_two_starts_at_once_show_one_link(claim_peer, monkeypatch, capsys):
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == os.getpid())

    def beaten(wanted):
        agent._write(state="waiting", id="x", account=wanted, url=LINK, expires_at=claim_peer.expiry, pid=os.getpid())
        return {"state": "ended", "code": "claim_in_progress"}

    monkeypatch.setattr(agent, "_spawn", beaten)

    assert agent.start(OWNER) == 0 and LINK in capsys.readouterr().out


def _withdrawn_by(how, terminal, monkeypatch):
    if how == "cancel":
        return agent.cancel()
    if how == "stop":
        monkeypatch.setattr(remote_access, "stop", lambda: {"ok": True, "stopped": False})
        return cli.cmd_remote_stop(SimpleNamespace(json=False))
    if how == "reset":
        terminal.answers = [""]
        return cli.cmd_remote_reset(SimpleNamespace())
    terminal.answers = ["n"]
    return remote_login.run()


@pytest.mark.parametrize("how", ["cancel", "stop", "reset", "person"])
def test_a_person_at_this_computer_wins_over_a_waiting_link(halves, terminal, service, monkeypatch, capsys, how):
    assert agent.start(OWNER) == 0
    alive = [True]
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: alive[0] if pid == os.getpid() else False)

    def ended(_seconds):  # `end_waiting` polls the process; the waiting half ends once it is withdrawn.
        halves.finish()
        alive[0] = False

    monkeypatch.setattr(agent.time, "sleep", ended)

    _withdrawn_by(how, terminal, monkeypatch)

    # Its claim was declined at avibe.bot, nothing is bound, and nothing of it is left to find.
    assert halves.codes == [1] and halves.peer.decisions[0] == "decline" and not _instance()
    assert agent.waiting() is None and not service.starts
    capsys.readouterr()
    assert agent.wait() == 1 and "Nothing was bound" in capsys.readouterr().err


def test_a_cancel_that_did_not_reach_it_never_sounds_like_one(halves, monkeypatch, capsys):
    """The account confirmed a moment before: the waiting half finishes, whatever was asked meanwhile."""
    assert agent.start(OWNER) == 0
    capsys.readouterr()
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == os.getpid())
    monkeypatch.setattr(agent.time, "sleep", lambda _seconds: None)

    assert agent.end_waiting(seconds=0) is False
    monkeypatch.setattr(agent, "end_waiting", lambda: False)
    assert agent.cancel() == 1

    said = capsys.readouterr()
    assert "may still be bound" in said.err and "Nothing was bound" not in said.out + said.err


def test_a_link_whose_process_died_is_said_to_be_lost(claim_peer, monkeypatch, capsys):
    agent._write(state="waiting", id="x", account=OWNER, url=LINK, expires_at=claim_peer.expiry, pid=4242424)
    monkeypatch.setattr(runtime, "pid_alive", lambda _pid: False)

    assert agent.waiting() is None and agent.wait() == 1 and "is gone" in capsys.readouterr().err


@pytest.mark.parametrize("code,said", [
    ("control_plane_unreachable", "could not be reached"), ("claim_in_progress", "--cancel"),
    ("paired_installation_loopback_required", "not through a link"), ("some_new_code", "code: some_new_code"), ("<b>", "code: unknown")])
def test_no_link_says_why(claim_peer, monkeypatch, capsys, code, said):
    monkeypatch.setattr(agent, "_spawn", lambda _wanted: {"state": "ended", "code": code})

    assert agent.start(OWNER) == 1

    captured = capsys.readouterr()
    assert said in captured.err and not captured.out
    # Every way on is one that an Agent can go, or one that it is told to leave to its user.
    assert f"--account {OWNER}" in captured.err or "he has to do this himself" in captured.err


def test_how_long_to_wait_is_what_avibe_bot_said(claim_peer, monkeypatch, capsys):
    monkeypatch.setattr(personal_claims, "link_claim", lambda **_: SimpleNamespace(
        run=lambda: {"state": "error", "code": "rate_limited", "retry_after_seconds": 42}))
    ends = []

    assert agent._carry(OWNER, ends.append, tick=0.01) == 1 and agent._say_end(ends[0], OWNER) == 1
    assert "In 42 seconds" in capsys.readouterr().err


@pytest.mark.parametrize("state", ["pairing_recovery_required", "damaged", "resetting"])
def test_nothing_was_bound_is_said_only_where_it_is_true(claim_peer, monkeypatch, capsys, state):
    agent._write(state="starting", id="x", pid=4242424)
    monkeypatch.setattr(runtime, "pid_alive", lambda _pid: False)
    monkeypatch.setattr(remote_rebind, "read_state", lambda: (state, False, None))

    for command in (agent.wait, agent.cancel, lambda: agent.start(OWNER)):
        assert command() == 1
        captured = capsys.readouterr()
        assert "himself" in captured.out and "vibe remote rebind" in captured.out and "othing was bound" not in captured.out + captured.err


def test_bound_but_avibe_did_not_start_is_said_and_the_notice_stays_owed(halves, service, capsys):
    service.code = 1
    assert agent.start(OWNER) == 0 and halves.finish() == 1
    capsys.readouterr()

    assert agent.wait() == 1 and "Avibe is not running yet" in capsys.readouterr().err
    assert _instance() == "inst_A" and binding_notice._owed()["email"] == OWNER and not service.posted


def test_the_waiting_half_is_a_process_of_its_own(pairing_host, monkeypatch):
    seen = {}
    real = subprocess.Popen

    def popen(command, **options):
        seen.update(command=command, options=options)
        return real([sys.executable, "-c", f"print('{json.dumps({'url': LINK})}')"], **options)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr("vibe.launcher_path.get_running_vibe_path", lambda: "/opt/vibe")

    assert agent._spawn(OWNER) == {"url": LINK}
    assert seen["command"] == ["/opt/vibe", "remote", "login", "--account", OWNER, "--carry"]
    assert seen["options"]["stdin"] == subprocess.DEVNULL and seen["options"]["stderr"] == subprocess.DEVNULL
    # An Agent's tool that ends its command ends the whole group: this one must not be in it.
    assert seen["options"].get("start_new_session") or seen["options"].get("creationflags")


@pytest.mark.parametrize("home", ["fresh", "relative"])
def test_the_waiting_half_finds_the_same_home(tmp_path, monkeypatch, home):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AVIBE_HOME", "relative-avibe" if home == "relative" else str(tmp_path / "relative-avibe"))
    told = tmp_path / "told.json"
    real = subprocess.Popen
    monkeypatch.setattr("vibe.launcher_path.get_running_vibe_path", lambda: "/opt/vibe")
    code = (f"import json, os; open({str(told)!r}, 'w').write(json.dumps([os.getcwd(), os.environ['AVIBE_HOME']])); "
            f"print(json.dumps({{'url': {LINK!r}}}))")
    monkeypatch.setattr(subprocess, "Popen", lambda _command, **options: real([sys.executable, "-c", code], **options))
    assert not paths.get_state_dir().exists()

    assert agent._spawn(OWNER) == {"url": LINK}

    cwd, handed = json.loads(told.read_text())
    assert os.path.samefile(cwd, paths.get_state_dir()) and os.path.isabs(handed)
    assert os.path.samefile(handed, tmp_path / "relative-avibe")


def test_the_first_opening_of_the_main_chat_brings_the_notice(pairing_host, monkeypatch):
    from storage.importer import ensure_sqlite_state
    from vibe import ui_server

    ensure_sqlite_state()
    binding_notice.owe(host="fixture.avibe.bot", email=OWNER)
    monkeypatch.setattr(binding_notice, "deliver_now", DELIVER_NOW)

    answer = ui_server.app.test_client().get("/api/sessions/main")

    assert answer.status_code == 200 and not binding_notice._path().exists()


def test_the_notice_stands_once_in_the_main_chat(pairing_host, monkeypatch):
    import asyncio

    from sqlalchemy import select
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import messages
    from vibe.i18n import t

    ensure_sqlite_state()
    binding_notice.owe(host="fixture.avibe.bot", email=OWNER)
    debt = binding_notice._path().read_text()
    post = lambda: asyncio.run(binding_notice.deliver(lambda key, **values: t(key, "zh", **values)))
    with monkeypatch.context() as early:
        early.setattr(binding_notice, "_room", lambda: None)
        assert post() is False and binding_notice._path().read_text() == debt  # No main partner yet: still owed.

    from core.bots import BotService

    with BotService() as bots:
        bots.ensure_main_bot()
    assert post() is True and not binding_notice._path().exists()
    binding_notice._path().write_text(debt)  # A crash between posting and settling.
    post()

    with get_cached_sqlite_engine().connect() as conn:
        said = [row for row in conn.execute(select(messages.c.content_text, messages.c.native_message_id)) if (row[1] or "").startswith("binding:")]
    assert len(said) == 1 and OWNER in said[0][0] and "fixture.avibe.bot" in said[0][0] and "解除绑定" in said[0][0]
    assert post() is False and DELIVER_NOW() is False
