"""`vibe remote login` at a terminal: the claim's link, one question, and Avibe running afterwards.

The backend functions are the real ones; avibe.bot is the contract peer from ``test_personal_claims``.
"""
import sys
from types import SimpleNamespace

import pytest

from config.v2_config import V2Config
from tests.test_pairing_recovery import pairing_host as pairing_host
from tests.test_personal_claims import claim_peer as claim_peer
from tests.test_remote_rebind_cli import _Terminal, bound_terminal as bound_terminal, terminal as terminal
from vibe import authorization, cli, desktop_local_instance as local, personal_claims, remote_access, remote_login, remote_rebind, runtime


@pytest.fixture(autouse=True)
def service(monkeypatch):
    seen = SimpleNamespace(running=False, starts=0, code=0, tunnel=True)
    read_state = remote_rebind.read_state

    def start():
        seen.starts += 1
        return seen.code

    monkeypatch.setattr(runtime, "service_process_running", lambda: seen.running in (True, "service"))
    monkeypatch.setattr(runtime, "ui_pid_file_points_to_running_ui", lambda: seen.running in (True, "ui"))
    monkeypatch.setattr(cli, "_start_from_cli", start)
    monkeypatch.setattr(remote_rebind, "read_state", lambda: (read_state()[0], seen.tunnel, read_state()[2]))
    return seen


def _binding():
    cloud = V2Config.load().remote_access.vibe_cloud
    return cloud.instance_id, cloud.instance_secret, cloud.session_secret, cloud.public_url


def _command(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["vibe", *argv])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    return stopped.value.code


@pytest.mark.parametrize("argv", [("remote", "login"), ("remote",)])
def test_one_link_one_yes_and_avibe_runs(terminal, service, monkeypatch, capsys, argv):
    """A fresh server: no key is asked for or shown anywhere."""
    terminal.answers = ["y"]

    assert _command(monkeypatch, *argv) == 0

    out = capsys.readouterr().out
    link, account = out.index("https://avibe.bot/connect/ABCD234567"), out.index("Account: actual@fixture.test")
    assert link < account < out.index("[y/N]") < out.index("Binding this computer") < out.index("Bound.") < out.index("Starting Avibe") < out.index("Ready.")
    # What he reads last is what he does next, and nothing speaks of a name he never had.
    assert out.rstrip().endswith("open https://fixture.avibe.bot\nand sign in as actual@fixture.test.") and "another name" not in out
    assert len(terminal.prompts) == 1 and terminal.peer.decisions == ["owner-id"] and service.starts == 1
    assert _binding()[0] == "inst_A" and "pairing key" not in out.lower() and terminal.peer.key not in out


@pytest.mark.parametrize("answer", ["", "n", "yes please", EOFError, KeyboardInterrupt])
def test_whoever_opened_the_link_gets_nothing_without_the_yes_here(terminal, service, capsys, answer):
    terminal.answers = [answer]

    assert remote_login.run() == 1

    out = capsys.readouterr().out
    assert terminal.peer.decisions == ["decline"] and not _binding()[0] and not service.starts
    assert "nothing was bound" in out and out.rstrip().endswith("vibe remote login")


@pytest.mark.parametrize("argv", [("remote", "login"), ("remote",)])
def test_a_bound_computer_is_left_exactly_as_it_is(bound_terminal, service, monkeypatch, capsys, argv):
    before = _binding()
    monkeypatch.setattr(personal_claims, "run_link", lambda **_: pytest.fail("a bind request was started"))

    assert _command(monkeypatch, *argv) == 0

    out = capsys.readouterr().out
    assert "already configured" in out and "vibe remote rebind" in out and "vibe remote pair" not in out
    assert _binding() == before and not bound_terminal.prompts and not service.starts


@pytest.mark.parametrize("state", ["binding_rejected", "pairing_recovery_required", "resetting", "reset_repair_required", "damaged"])
def test_every_other_state_is_answered_where_rebind_answers_it(terminal, monkeypatch, state):
    asked = []
    monkeypatch.setattr(remote_rebind, "read_state", lambda: (state, False, None))
    monkeypatch.setattr(remote_rebind, "_from_state", lambda _ctx, *seen: asked.append(seen) or 7)
    monkeypatch.setattr(personal_claims, "run_link", lambda **_: pytest.fail("a bind request was started"))

    assert remote_login.run() == 7 and asked == [(state, False, None)]


@pytest.mark.parametrize("kind", ["stdin", "stdout", "agent"])
def test_refuses_outside_a_terminal_before_any_request(terminal, monkeypatch, capsys, kind):
    if kind == "agent":
        monkeypatch.setattr(cli, "_cli_invocation_authority", lambda: object())
    else:
        monkeypatch.setattr(remote_rebind, "sys", _Terminal(**{kind: False}))

    assert remote_login.run() == 1

    captured = capsys.readouterr()
    assert not terminal.peer.calls and not terminal.prompts and not captured.out
    assert "Nothing changed." in captured.err and captured.err.rstrip().endswith("vibe remote login")


def test_binding_stands_when_avibe_does_not_start(terminal, service, capsys):
    terminal.answers, service.code = ["y"], 1

    assert remote_login.run() == 1

    captured = capsys.readouterr()
    assert _binding()[0] == "inst_A" and "is bound, but Avibe did not start" in captured.err and "vibe start" in captured.err


@pytest.mark.parametrize("enabled", [True, False])
def test_the_address_is_not_called_ready_without_a_tunnel(terminal, service, monkeypatch, capsys, enabled):
    monkeypatch.setattr(remote_rebind, "_remote_access_disabled", lambda: not enabled)
    terminal.answers, service.tunnel = ["y"], False

    assert remote_login.run() == (1 if enabled else 0)

    captured = capsys.readouterr()
    assert _binding()[0] == "inst_A" and service.starts == 1 and "Ready." not in captured.out
    assert ("so the address does not open" in captured.err) if enabled else ("disabled in this computer's settings" in captured.out)


@pytest.mark.parametrize("running,starts", [(True, 0), ("service", 1), ("ui", 1), (False, 1)])
def test_avibe_is_started_unless_both_halves_run(terminal, service, running, starts):
    terminal.answers, service.running = ["y"], running

    assert remote_login.run() == 0 and service.starts == starts


def test_pair_without_a_key_names_the_new_way_and_changes_nothing(terminal, monkeypatch, capsys):
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: "")

    assert cli.cmd_remote_pair(SimpleNamespace(pairing_key=None)) == 1

    assert "vibe remote login" in capsys.readouterr().err and not _binding()[0] and not terminal.peer.calls


def test_only_the_owner_reaches_it():
    assert cli._CLI_COMMAND_FLOORS[("remote", "login")] == "owner"
    commands = [command for _requests, commands in authorization.OWNER_ONLY.values() for command in commands]
    assert ("remote", "login") in commands
