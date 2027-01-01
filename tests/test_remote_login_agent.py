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
    monkeypatch.setattr(binding_notice, "deliver_now", lambda: seen.posted.append(binding_notice._due()))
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
    assert _instance() == "inst_A" and halves.peer.decisions == ["owner-id"] and [how["open_browser"] for how in service.starts] == [False]
    # Nobody at this computer was asked, so its owner is told, with the account that is bound.
    assert [(debt["host"], debt["email"]) for debt in service.posted] == [("fixture.avibe.bot", OWNER)]

    assert _command(monkeypatch, "login", "--wait") == 0
    assert "open https://fixture.avibe.bot" in capsys.readouterr().out


def test_what_waits_says_that_it_is_bound_although_the_tunnel_is_not_connected(halves, service, monkeypatch, capsys):
    monkeypatch.setattr(remote_access, "connector_connects", lambda **_how: False)
    assert _command(monkeypatch, "login", "--account", OWNER) == 0 and halves.finish() == 0
    capsys.readouterr()

    assert _command(monkeypatch, "login", "--wait") == 1
    said = capsys.readouterr()
    assert _instance() == "inst_A" and "Ready." not in said.out
    assert said.err.strip() == remote_rebind.TEXT["tunnel_not_connected"] and said.err.startswith("This computer is bound, but")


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


@pytest.mark.parametrize("name", ["AVIBE_SESSION_ID", "AVIBE_RUN_ID", "AVIBE_CALLER_SOURCE", "authority", "started by one"])
def test_inside_avibe_there_is_no_such_road(claim_peer, monkeypatch, capsys, name):
    if name == "authority":
        monkeypatch.setattr(cli, "_cli_invocation_authority", lambda: object())
    elif name == "started by one":  # It has taken off what its surroundings say; the processes above it have not changed.
        monkeypatch.setattr("vibe.local_caller.an_agent_runs_this", lambda: True)
    else:
        monkeypatch.setenv(name, "x1")
    monkeypatch.setattr(agent, "_spawn", lambda _wanted: pytest.fail("a link was asked for"))

    monkeypatch.setattr(agent, "end_waiting", lambda: pytest.fail("a link was withdrawn"))
    monkeypatch.setattr(remote_access, "stop", lambda: {"ok": True, "stopped": False})

    assert agent.start(OWNER) == 1 and agent.carry() == 1 and agent.wait() == 1 and agent.cancel() == 1
    assert cli.cmd_remote_stop(SimpleNamespace(json=False)) == 0  # The tunnel stops; the link is not its business.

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
        agent._write(state="waiting", id="x", account=wanted, url=LINK, expires_at=claim_peer.expiry, **agent._me())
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
    if how == "rebind":
        terminal.answers = ["n"]
        return cli.cmd_remote_rebind(SimpleNamespace())
    if how == "pair":
        monkeypatch.setattr(remote_access, "pair_for_cli", lambda *_a, **_k: {"ok": False, "error": "invalid_pairing_key"})
        return cli.cmd_remote_pair(SimpleNamespace(pairing_key="key_X"))
    terminal.answers = ["n"]
    return remote_login.run()


@pytest.mark.parametrize("how", ["cancel", "stop", "reset", "rebind", "pair", "person"])
def test_a_person_at_this_computer_wins_over_a_waiting_link(halves, terminal, service, monkeypatch, capsys, how):
    assert agent.start(OWNER) == 0
    alive = [True]
    monkeypatch.setattr(agent, "_lives", lambda saved: bool(saved) and alive[0])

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
    monkeypatch.setattr(agent.time, "sleep", lambda _seconds: None)

    assert agent.end_waiting(seconds=0) is False
    monkeypatch.setattr(agent, "end_waiting", lambda: False)
    assert agent.cancel() == 1

    said = capsys.readouterr()
    assert "may still be bound" in said.err and "Nothing was bound" not in said.out + said.err


def test_a_clock_that_is_set_while_the_link_waits_does_not_hide_it(pairing_host):
    from tests.test_process_start_token import _clock_adjusted

    agent._write(state="waiting", id="x", account=OWNER, url=LINK, expires_at="2999-01-01T00:00:00Z", **agent._me())
    with _clock_adjusted():
        assert agent.waiting()["id"] == "x" and agent.end_waiting(seconds=0) is False and agent._read()["state"] == "withdrawn"


@pytest.mark.parametrize("state", ["asking", "waiting", "withdrawn", "starting"])
def test_without_a_start_token_a_link_is_believed_only_as_long_as_one_can_take(pairing_host, monkeypatch, state):
    """No token now and none then are not the same process: another program may have the number, and `stop` waited for it."""
    monkeypatch.setattr(runtime, "process_start_token", lambda _pid: None)
    agent._write(state=state, id="x", account=OWNER, url=LINK, expires_at="2999-01-01T00:00:00Z", **agent._me())
    assert agent.end_waiting(seconds=0) is False

    later = agent.time.time() + agent._AT_MOST
    monkeypatch.setattr(agent.time, "time", lambda: later + 1)
    assert agent.waiting() is None and agent.end_waiting(seconds=0) is None


@pytest.mark.parametrize("left", ["nothing", "another program with its number", "no birth"])
@pytest.mark.parametrize("state", ["waiting", "withdrawn", "starting"])
def test_a_link_whose_process_died_is_said_to_be_lost(claim_peer, monkeypatch, capsys, left, state):
    me = agent._me()
    holder = {"nothing": {**me, "pid": 4242424}, "another program with its number": {**me, "born": me["born"] + "-another"},
              "no birth": {"pid": me["pid"]}}[left]
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == os.getpid())
    monkeypatch.setattr(agent.time, "sleep", lambda _seconds: pytest.fail("it waits for a stranger"))
    agent._write(state=state, id="x", account=OWNER, url=LINK, expires_at=claim_peer.expiry, **holder)

    assert agent.waiting() is None and agent.end_waiting() is None
    assert agent.wait() == 1 and "is gone" in capsys.readouterr().err


@pytest.mark.parametrize("how", ["withdrawn", "gone", "another"])
def test_a_link_that_is_still_being_asked_for_can_be_withdrawn(claim_peer, monkeypatch, service, how):
    """`vibe remote stop` while avibe.bot has not answered the first request yet. Whoever withdrew it may be gone by then."""
    told, asked = [], claim_peer.request

    def request(method, path, body, headers):
        asked(method, path, body, headers)
        if path == "/api/v1/claims":
            assert agent._read()["state"] == "asking" and agent.waiting() is None
            if how == "withdrawn":
                assert agent.end_waiting(seconds=0) is False
            elif how == "gone":
                agent._path().unlink()
            else:
                agent._write(**{**agent._read(), "id": "another"})

    monkeypatch.setattr(claim_peer, "request", request)

    assert agent._carry(OWNER, told.append, tick=0.01) == 1

    assert claim_peer.decisions == ["decline"] and not _instance() and not any("url" in line for line in told)
    assert agent._read().get("state") == {"withdrawn": "ended", "gone": None, "another": "asking"}[how]


def test_a_withdrawal_in_the_instant_the_link_is_written_stands(claim_peer, monkeypatch, service):
    """Both write at once, and the one that withdrew dies after its one word: that word is never written over."""
    write, person = agent._write, []

    def slow(**facts):
        if facts.get("state") == "waiting" and not person:
            person.append(threading.Thread(target=agent.end_waiting, kwargs={"seconds": 0}))
            person[0].start()
            person[0].join(0.3)
        write(**facts)

    monkeypatch.setattr(agent, "_write", slow)

    assert agent._carry(OWNER, lambda _line: person[0].join(10), tick=60) == 1

    assert claim_peer.decisions == ["decline"] and not _instance() and agent._read()["state"] == "ended"


@pytest.mark.parametrize("trouble", [agent.MigrationLockTimeout("held"), PermissionError("unreadable")])
def test_a_record_that_nobody_can_change_is_a_link_that_has_not_ended(pairing_host, monkeypatch, capsys, trouble):
    """`vibe remote stop` goes on and says so. It never fails over the link."""
    def refuse(*_a, **_k):
        raise trouble

    agent._write(state="waiting", id="x", account=OWNER, url=LINK, expires_at="2999-01-01T00:00:00Z", **agent._me())
    monkeypatch.setattr(agent, "MigrationFileLock", refuse)

    assert agent.end_waiting(seconds=0) is False
    end_waiting = agent.end_waiting
    monkeypatch.setattr(agent, "end_waiting", lambda: end_waiting(seconds=0))
    assert agent.still_runs() is True and "has not ended" in capsys.readouterr().err


@pytest.mark.parametrize("how", ["stop in that instant", "no lock to be had"])
def test_what_is_bound_says_so_and_starts_avibe_whatever_happens_to_the_record(claim_peer, monkeypatch, service, how):
    """`vibe remote stop` writes "withdrawn" while the waiting half goes on from bound to starting."""
    write, me, person, seen = agent._write, agent._me, [], []

    def slow(**facts):
        if facts.get("state") == "withdrawn":
            agent.time.sleep(0.4)  # It has read "waiting", and writes its word only now.
        write(**facts)

    def bound_now():
        if _instance() and how == "stop in that instant" and not person:
            person.append(threading.Thread(target=agent.end_waiting, kwargs={"seconds": 0}))
            person[0].start()
            agent.time.sleep(0.15)
        return me()

    monkeypatch.setattr(agent, "_me", bound_now)

    def start(**_how):
        [one.join(10) for one in person]
        seen.append(agent._read()["state"])
        return True

    monkeypatch.setattr(agent, "_write", slow)
    monkeypatch.setattr(remote_login, "start_avibe", start)
    if how == "no lock to be had":
        real = agent._record
        monkeypatch.setattr(agent, "_record", lambda: (_ for _ in ()).throw(agent.MigrationLockTimeout("held")) if agent._read().get("state") == "waiting" and _instance() else real())

    assert agent._carry(OWNER, lambda _line: None, tick=60) == 0

    assert seen == ["starting"] and agent._read()["state"] == "bound" and _instance() == "inst_A"


def test_a_link_withdrawn_before_the_acceptance_never_binds(claim_peer, monkeypatch, service):
    """The person cancels while the answer of avibe.bot is under way, and before the watcher looks."""
    told = []
    real = personal_claims.ClaimsClient.observe

    def observe(self, ticket):
        grant = real(self, ticket)
        agent._write(**{**agent._read(), "state": "withdrawn"})
        return grant

    monkeypatch.setattr(personal_claims.ClaimsClient, "observe", observe)

    assert agent._carry(OWNER, told.append, tick=60) == 1
    assert claim_peer.decisions == ["decline"] and not _instance() and binding_notice._owed() is None and not service.starts


def test_a_withdrawn_link_lets_go_although_avibe_bot_does_not_answer(claim_peer, monkeypatch):
    asked = []

    def silent(self, ticket):
        asked.append("decline")
        raise personal_claims.ClaimError("control_plane_unreachable", 5)

    def pending(self, ticket):
        agent._write(**{**agent._read(), "state": "withdrawn"})
        raise personal_claims.ClaimError("control_plane_unreachable", 5)

    monkeypatch.setattr(personal_claims.ClaimsClient, "decline", silent)
    monkeypatch.setattr(personal_claims.ClaimsClient, "observe", pending)
    monkeypatch.setattr(personal_claims._Flow, "_wait", lambda self, _delay, **_how: self.cancel() if asked == [] and self.ticket and agent._read().get("state") == "withdrawn" else None)

    assert agent._carry(OWNER, lambda _line: None, tick=60) == 1 and asked == ["decline"]


@pytest.mark.parametrize("command", ["cmd_remote_pair", "cmd_remote_rebind", "cmd_remote_reset"])
def test_nothing_goes_on_beside_a_link_that_has_not_ended(bound_terminal, monkeypatch, capsys, command):
    from vibe import remote_rebind

    monkeypatch.setattr(agent, "end_waiting", lambda: False)
    monkeypatch.setattr(remote_access, "pair_for_cli", lambda *_a, **_k: pytest.fail("it went on beside the link"))
    for goes_on in ("run", "run_reset"):
        monkeypatch.setattr(remote_rebind, goes_on, lambda: pytest.fail("it went on beside the link"))

    assert getattr(cli, command)(SimpleNamespace(pairing_key="vrp_x", json=False)) == 1
    assert "vibe remote login --wait" in capsys.readouterr().err


@pytest.mark.parametrize("as_json", [False, True])
def test_a_stop_that_the_link_may_undo_is_not_called_done(claim_peer, monkeypatch, capsys, as_json):
    stopped = []
    monkeypatch.setattr(agent, "end_waiting", lambda: False)
    monkeypatch.setattr(remote_access, "stop", lambda: stopped.append(1) or {"ok": True, "stopped": True})

    assert cli.cmd_remote_stop(SimpleNamespace(json=as_json)) == 1 and stopped == [1]
    said = capsys.readouterr()
    assert "vibe remote stop" in said.err and "Remote access" not in said.out and "failed" not in said.err
    assert not as_json or json.loads(said.out)["error"] == "sign_in_link_waiting"


def test_a_person_is_not_led_into_a_second_link_while_the_first_still_runs(terminal, monkeypatch, capsys):
    monkeypatch.setattr(agent, "end_waiting", lambda: False)
    monkeypatch.setattr(personal_claims, "run_link", lambda **_: pytest.fail("a second link was asked for"))

    assert remote_login.run() == 1 and "may still be bound" in capsys.readouterr().err


def test_the_link_stands_on_disk_before_it_is_told(claim_peer, service):
    """So whoever starts again after its starter died is shown the same one."""
    def announce(line):
        assert agent.waiting()["url"] == line["url"]

    assert agent._carry(OWNER, announce, tick=60) == 0 and _instance() == "inst_A"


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
        ticket=None, run=lambda: {"state": "error", "code": "rate_limited", "retry_after_seconds": 42}))
    ends = []

    assert agent._carry(OWNER, ends.append, tick=0.01) == 1 and agent._say_end(ends[0], OWNER) == 1
    assert "In 42 seconds" in capsys.readouterr().err


@pytest.mark.parametrize("state", ["pairing_recovery_required", "damaged", "resetting"])
def test_nothing_was_bound_is_said_only_where_it_is_true(claim_peer, monkeypatch, capsys, state):
    agent._write(state="starting", id="x", **{**agent._me(), "born": "another"})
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
        return real([sys.executable, "-c", "import json, sys; print(json.dumps({'url': sys.stdin.readline()}))"], **options)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr("vibe.launcher_path.get_running_vibe_path", lambda: "/opt/vibe")

    # Other users of a server read the arguments of a process that waits for fifteen minutes: no address in them.
    assert agent._spawn(OWNER) == {"url": OWNER + "\n"}
    assert seen["command"] == ["/opt/vibe", "remote", "login", "--carry"] and seen["options"]["stderr"] == subprocess.DEVNULL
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


def _bind(claim_id="claim-1", *, email=OWNER, host="fixture.avibe.bot"):
    """A binding made by a claim, with its debt, as the acceptance and the publication leave them."""
    from storage.importer import ensure_sqlite_state

    ensure_sqlite_state()
    binding_notice.owe(claim_id=claim_id, host=host, email=email)
    assert remote_access.pair("key_A", "https://backend.test")["ok"]
    cloud = V2Config.load().remote_access.vibe_cloud
    personal_claims.record_bound(claim_id, remote_access._pairing_identity_from_cloud(cloud))


def _post(language="zh"):
    import asyncio

    from vibe.i18n import t

    return asyncio.run(binding_notice.deliver(lambda key, **values: t(key, language, **values)))


def _said():
    from sqlalchemy import select
    from storage.db import get_cached_sqlite_engine
    from storage.models import messages

    with get_cached_sqlite_engine().connect() as conn:
        rows = conn.execute(select(messages.c.content_text, messages.c.native_message_id, messages.c.content_json)).all()
    return [row for row in rows if (row[1] or "").startswith("binding:")]


def _main_chat():
    from core.bots import BotService

    with BotService() as bots:
        bots.ensure_main_bot()


def test_the_first_opening_of_the_main_chat_brings_the_notice(pairing_host, monkeypatch):
    from vibe import ui_server

    _bind()
    monkeypatch.setattr(binding_notice, "deliver_now", DELIVER_NOW)

    answer = ui_server.app.test_client().get("/api/sessions/main")

    assert answer.status_code == 200 and len(_said()) == 1 and not binding_notice._path().exists()


def test_a_busy_settings_file_does_not_hold_the_page(pairing_host, monkeypatch):
    """The debt is written before the binding, so somebody may open the page in just that minute."""
    import asyncio
    import threading
    import time

    _bind()
    _main_chat()
    free, load = threading.Event(), V2Config.load
    monkeypatch.setattr(V2Config, "load", lambda *a, **k: free.wait(20) and load(*a, **k))
    monkeypatch.setattr(binding_notice, "PATIENCE", 0.05)

    async def opened():
        began = time.monotonic()
        answer = await binding_notice.then_tell(lambda: "the page")()
        took, waiting = time.monotonic() - began, list(binding_notice._posting)
        free.set()
        await asyncio.gather(*waiting)
        return answer, took, len(waiting)

    answer, took, waiting = asyncio.run(opened())

    assert answer == "the page" and took < 5 and waiting == 1
    assert len(_said()) == 1 and not binding_notice._path().exists() and not binding_notice._posting


def test_the_notice_stands_once_in_the_main_chat(pairing_host):
    _bind()
    debt = binding_notice._path().read_text()
    assert _post() is False and binding_notice._path().read_text() == debt  # No main chat yet: still owed.

    _main_chat()
    assert _post() is True and not binding_notice._path().exists()
    binding_notice._path().write_text(debt)  # A crash between posting and settling.
    _post()

    said = _said()
    assert len(said) == 1 and OWNER in said[0][0] and "https://fixture.avibe.bot" in said[0][0] and "解除绑定" in said[0][0]
    assert _post() is False and DELIVER_NOW() is False


def test_the_notice_speaks_only_of_the_binding_its_claim_made(pairing_host):
    """Reset and bound to somebody else before anybody opened the chat: the first account is not named."""
    _bind()
    _main_chat()
    cloud = V2Config.load().remote_access.vibe_cloud
    personal_claims.record_bound("claim-2", remote_access._pairing_identity_from_cloud(cloud))

    assert _post() is False and not _said() and not binding_notice._path().exists()
    assert personal_claims.binding_from("claim-1") is False and personal_claims.binding_from("claim-2") is True


def test_a_reset_takes_both_records_with_it(bound_terminal, monkeypatch):
    binding_notice.owe(claim_id="claim-1", host="fixture.avibe.bot", email=OWNER)
    agent._write(state="bound", id="x", claim="claim-1", host="fixture.avibe.bot", email=OWNER, started=True)
    bound_terminal.answers = ["yes"]

    assert cli.cmd_remote_reset(SimpleNamespace()) == 0

    assert not _instance() and not binding_notice._path().exists() and not agent._path().exists()


def test_the_owner_is_told_also_when_the_waiting_half_died_right_after_the_acceptance(claim_peer, monkeypatch, service):
    def killed(**_):
        raise SystemExit("killed")

    monkeypatch.setattr(remote_access, "pair_personal_claim", killed)
    with pytest.raises(SystemExit):
        agent._carry(OWNER, lambda _line: None, tick=60)

    debt = binding_notice._owed()
    assert debt["email"] == OWNER and binding_notice._due() is None  # Owed, and not said before it is true.
    assert remote_access.pair("key_A", "https://backend.test")["ok"]
    cloud = V2Config.load().remote_access.vibe_cloud
    personal_claims.record_bound(debt["id"], remote_access._pairing_identity_from_cloud(cloud))
    assert binding_notice._due() == debt


def test_an_address_is_letters_in_the_chat_and_nothing_else(pairing_host, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("private")
    _bind(email=f"![x](file://{secret})@evil.example")
    _main_chat()

    assert _post() is True

    text, _, content = _said()[0]
    assert "file:" not in text and "](" not in text and "secret.txt" in text and "attachment" not in (content or "")
