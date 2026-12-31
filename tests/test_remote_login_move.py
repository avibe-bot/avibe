"""An Avibe moves to the computer that logs in, and back to the one it left."""
import json
import socket
from types import SimpleNamespace

import pytest

from config.v2_config import V2Config
from tests.test_pairing_recovery import _response, pairing_host as pairing_host
from tests.test_personal_claims import claim_peer as claim_peer
from tests.test_remote_login_agent import halves as halves, service as service
from tests.test_remote_login_cli import terminal as terminal
from vibe import binding_health, cli, desktop_local_instance as local, remote_access, remote_login, remote_login_agent as agent


def _moves(peer, computer="MacBook Pro"):
    facts = {"replaces": {"computer": computer}}
    seen = {"status": "granted", "account": peer.account, "hostname": peer.hostname, **facts}
    key = {"status": "redeemed", "account": peer.account, **facts,
           "instance": {"id": "inst_A", "hostname": peer.hostname, "slug": "fixture-app", "public_url": "https://" + peer.hostname},
           "pairing": {"pairing_key": "vrp_moves", "expires_at": peer.expiry, "plain": True}}
    peer.outcomes += [(200, seen, None), (200, key, None)]


def _bound():
    return V2Config.load().remote_access.vibe_cloud.instance_id


@pytest.fixture
def left(claim_peer, terminal, monkeypatch):
    """The computer that the Avibe was moved away from: bound here, refused by avibe.bot."""
    monkeypatch.setattr(remote_access, "_json_request", lambda *_a, **_k: _response())
    monkeypatch.setattr(remote_access, "stop", lambda *_a: {"ok": True})
    monkeypatch.setattr(remote_access, "_stop_direct_lifecycle_before_pairing_discard", lambda _: None)
    assert remote_access.pair("vrp_before", "https://avibe.bot")["ok"]
    first = local.ensure_installation_id()
    binding_health._set(V2Config.load(), rejected=True)
    assert remote_login.state() == "binding_rejected"
    return SimpleNamespace(peer=claim_peer, terminal=terminal, installation=first)


def test_the_question_names_the_computer_it_leaves(claim_peer, terminal, capsys):
    _moves(claim_peer)
    terminal.answers = ["n"]

    assert cli.cmd_remote_login(SimpleNamespace()) == 1

    said = capsys.readouterr().out
    assert "This address opens MacBook Pro now." in said and "Once this computer is bound, MacBook Pro\ncan no longer" in said and not _bound()


@pytest.mark.parametrize("computer", ["", "x" * 121, "a\nThis Avibe is new", None, 7])
def test_a_name_that_cannot_be_shown_does_not_hide_the_other_computer(claim_peer, terminal, capsys, computer):
    _moves(claim_peer, computer)
    terminal.answers = ["n"]

    assert cli.cmd_remote_login(SimpleNamespace()) == 1 and "This address opens another computer now." in capsys.readouterr().out


@pytest.mark.parametrize("twin", [False, True])
def test_an_agent_reads_from_where_it_came(claim_peer, halves, monkeypatch, capsys, twin):
    monkeypatch.setattr(remote_access, "_json_request", lambda *_a, **_k: _response())
    _moves(claim_peer, socket.gethostname() if twin else "MacBook Pro")
    assert agent.start("actual@fixture.test") == 0 and halves.finish() == 0
    capsys.readouterr()

    assert agent.wait() == 0 and ("this one has the same name" if twin else "Its address opened MacBook Pro before.") in capsys.readouterr().out


def test_an_agent_at_a_refused_binding_sends_its_user_to_the_command_that_mends_it(left, capsys):
    calls = len(left.peer.calls)

    assert agent.start("actual@fixture.test") == 1

    said = capsys.readouterr().out
    assert said.index("he has to do this himself") < said.index("  vibe remote login\n") and "vibe remote rebind" not in said[said.index("avibe.bot refuses the binding that is left"):]
    assert len(left.peer.calls) == calls and _bound() == "inst_A" and not agent._read()


@pytest.mark.parametrize("runs", [True, False])
def test_an_agent_reads_it_also_when_the_waiting_half_died_while_it_started_avibe(claim_peer, halves, service, monkeypatch, capsys, runs):
    monkeypatch.setattr(remote_access, "_json_request", lambda *_a, **_k: _response())
    _moves(claim_peer)
    assert agent.start("actual@fixture.test") == 0 and halves.finish() == 0
    agent._write(**{**{k: v for k, v in agent._read().items() if k != "started"}, "state": "starting", "pid": 4242424, "born": "gone"})
    service.running = runs
    capsys.readouterr()

    assert agent.wait() == (0 if runs else 1)

    said = capsys.readouterr()
    assert "Its address opened MacBook Pro before." in said.out and ("Ready." in said.out) is runs and ("not running yet" in said.err) is not runs


def test_an_agent_that_cancels_too_late_reads_what_has_moved(claim_peer, halves, service, monkeypatch, capsys):
    monkeypatch.setattr(remote_access, "_json_request", lambda *_a, **_k: _response())
    _moves(claim_peer)
    assert agent.start("actual@fixture.test") == 0
    monkeypatch.setattr(agent, "end_waiting", lambda: halves.finish() == 0)
    capsys.readouterr()

    assert agent.cancel() == 1

    said = capsys.readouterr()
    assert "Its address opened MacBook Pro before." in said.out and "Too late to cancel" in said.err


def test_the_way_back_is_the_same_command(left, service, capsys):
    _moves(left.peer, "ubuntu-server")
    left.terminal.answers = ["yes", "y"]

    assert cli.cmd_remote_login(SimpleNamespace()) == 0

    said = capsys.readouterr().out
    assert "avibe.bot refuses this computer's binding" in said and "signed out" in said and "opens ubuntu-server now" in said
    assert "can no longer be bound" not in said and "Everyone you gave access" not in said  # Not true of an Avibe that comes back.
    assert _bound() == "inst_A" and remote_login.state() == "bound"
    # avibe.bot sees a computer it does not know: nothing about the Avibe it had is told to whoever signs in next.
    assert left.peer.calls[0][1]["installation_id"] != left.installation and left.peer.calls[0][1]["mode"] == "login"


@pytest.mark.parametrize("answer", ["", "y", "no", EOFError()])
def test_nothing_is_cleared_without_a_whole_yes(left, service, answer, capsys):
    before = V2Config.load().remote_access.vibe_cloud
    left.terminal.answers = [answer]

    assert cli.cmd_remote_login(SimpleNamespace()) == 1

    assert "Nothing changed" in capsys.readouterr().out and not left.peer.calls and not service.starts
    assert V2Config.load().remote_access.vibe_cloud == before and local._installation_id() == left.installation


def test_an_agent_cannot_clear_it(left, monkeypatch, capsys):
    monkeypatch.setattr(agent, "_spawn", lambda _wanted: pytest.fail("a link was asked for"))

    assert agent.start("actual@fixture.test") == 1

    said = capsys.readouterr()
    assert "he has to do this himself" in said.out + said.err and _bound() == "inst_A" and not left.terminal.prompts


def test_cleared_and_then_no_leaves_an_unbound_computer_that_can_log_in(left, service, capsys):
    _moves(left.peer, "ubuntu-server")
    left.terminal.answers = ["yes", "n"]
    assert cli.cmd_remote_login(SimpleNamespace()) == 1 and not _bound() and remote_login.state() == "unpaired"

    _moves(left.peer, "ubuntu-server")
    left.terminal.answers = ["y"]
    assert cli.cmd_remote_login(SimpleNamespace()) == 0 and _bound() == "inst_A"
    assert json.loads(remote_access.paths.get_config_path().read_text())
