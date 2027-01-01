"""`vibe remote login` at a terminal: the claim's link, one question, and Avibe running afterwards.

The backend functions are the real ones; avibe.bot is the contract peer from ``test_personal_claims``.
"""
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from config import paths
from config.v2_config import V2Config
from tests.test_pairing_recovery import address_answers, pairing_host as pairing_host
from tests.test_personal_claims import claim_peer as claim_peer
from tests.test_remote_rebind_cli import _Terminal, bound_terminal as bound_terminal, terminal as terminal
from vibe import authorization, cli, desktop_local_instance as local, personal_claims, remote_access, remote_login, remote_rebind, runtime


@pytest.fixture(autouse=True)
def service(monkeypatch):
    seen = SimpleNamespace(running=False, starts=0, code=0, tunnel=True, older=False)
    read_state = remote_rebind.read_state

    def start(**how):
        seen.starts += 1
        seen.how = how
        if isinstance(seen.code, type):
            raise seen.code("the port is taken") if seen.code is not KeyboardInterrupt else KeyboardInterrupt()
        seen.running = seen.code == 0 or seen.running
        return 0 if seen.code == "still starting" else seen.code

    monkeypatch.setattr(cli, "_generation_downgrade_blocks", lambda _command: seen.older)
    monkeypatch.setattr(runtime, "verified_service_running", lambda: seen.running in (True, "service"))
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
    # The address of this computer's own page is for whoever sits before it.
    assert service.how == {"show_local_address": cli._has_screen()}
    # What he reads last is what he does next, and nothing speaks of a name he never had.
    assert out.rstrip().endswith("open https://fixture.avibe.bot\nand sign in as actual@fixture.test.") and "another name" not in out
    assert len(terminal.prompts) == 1 and terminal.peer.decisions == ["owner-id"] and service.starts == 1
    assert _binding()[0] == "inst_A" and "pairing key" not in out.lower() and terminal.peer.key not in out


def test_a_server_where_avibe_never_ran_has_no_settings_yet(terminal, service, capsys):
    """Installed a minute ago: the page for servers says to sign in before the first start."""
    paths.get_config_path().unlink()
    terminal.answers = ["y"]

    assert remote_login.run() == 0

    out = capsys.readouterr().out
    assert "Bound." in out and _binding()[0] == "inst_A" and service.starts == 1


@pytest.mark.parametrize("answer", ["", "n", "yes please", EOFError, KeyboardInterrupt])
def test_whoever_opened_the_link_gets_nothing_without_the_yes_here(terminal, service, capsys, answer):
    terminal.answers = [answer]

    assert remote_login.run() == 1

    out = capsys.readouterr().out
    assert terminal.peer.decisions == ["decline"] and not _binding()[0] and not service.starts
    assert "nothing was bound" in out and out.rstrip().endswith("vibe remote login")


@pytest.mark.parametrize("argv", [("remote", "login"), ("remote",)])
def test_a_bound_computer_is_left_exactly_as_it_is(bound_terminal, service, monkeypatch, capsys, argv):
    before, bound_terminal.answers = _binding(), [""]
    monkeypatch.setattr(personal_claims, "run_link", lambda **_: pytest.fail("a bind request was started"))

    assert _command(monkeypatch, *argv) == 0

    out = capsys.readouterr().out
    assert "already configured" in out and "vibe remote rebind" in out and "vibe remote pair" not in out
    # Only who typed `login` is asked whether he wants to sign in again: see test_remote_login_bound.
    assert _binding() == before and len(bound_terminal.prompts) == (argv[-1] == "login") and not service.starts


@pytest.mark.parametrize("state", [
    "pairing_recovery_required", "resetting", "reset_repair_required", "damaged", "vault_locked", "config_unreadable"])
def test_any_other_state_is_only_said(terminal, service, monkeypatch, capsys, state):
    from vibe import binding_recovery, binding_reset

    monkeypatch.setattr(remote_rebind, "read_state", lambda: (state, False, None))
    for module, name in ((personal_claims, "run_link"), (binding_recovery, "resume_interactively"), (binding_reset, "reset_interactively"),
                         (binding_reset, "unbind_interactively"), (remote_access, "pair_for_cli")):
        monkeypatch.setattr(module, name, lambda *_a, **_k: pytest.fail("this command acted"))

    assert remote_login.run() == 1

    out = capsys.readouterr().out
    assert "changed nothing" in out and out.rstrip().endswith("vibe remote rebind")
    assert not terminal.prompts and not terminal.peer.calls and not service.starts


def test_a_computer_bound_before_is_told_where_it_can_be_bound_as_new(terminal, monkeypatch, capsys):
    from vibe import binding_reset

    local.ensure_installation_id()
    before = local._installation_id()
    monkeypatch.setattr(personal_claims, "run_link", lambda **_: {"state": "error", "code": "paired_installation_loopback_required"})
    monkeypatch.setattr(binding_reset, "reset_interactively", lambda **_: pytest.fail("a reset was offered"))

    assert remote_login.run() == 1

    assert capsys.readouterr().out.rstrip().endswith("vibe remote rebind")
    assert not terminal.prompts and local._installation_id() == before


def test_stopped_between_the_binding_and_the_start_does_not_sound_finished(terminal, service, monkeypatch, capsys):
    def interrupted(**_):
        assert remote_access.pair("key_A", "https://backend.test")["ok"]
        raise KeyboardInterrupt

    monkeypatch.setattr(personal_claims, "run_link", interrupted)

    assert remote_login.run() == 1

    out = capsys.readouterr().out
    assert "This computer is bound" in out and "may not open" in out and "vibe start" in out and not service.starts


@pytest.mark.parametrize("name,value", [("AVIBE_SESSION_ID", "sesagent12345"), ("AVIBE_RUN_ID", "run_1"), ("AVIBE_CALLER_SOURCE", "task")])
def test_an_agent_with_a_terminal_of_its_own_gets_no_link(terminal, monkeypatch, capsys, name, value):
    monkeypatch.setenv(name, value)

    assert remote_login.run() == 1

    assert "turn on remote access" in capsys.readouterr().err and not terminal.peer.calls and not terminal.prompts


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
    assert ("--account" in captured.err) == (kind != "agent")


@pytest.mark.parametrize("code", [1, "still starting", RuntimeError, OSError, KeyboardInterrupt, "older"])
def test_binding_stands_and_nothing_is_called_ready_when_avibe_does_not_run(terminal, service, capsys, code):
    terminal.answers, service.code, service.older = ["y"], code, code == "older"

    assert remote_login.run() == 1

    captured = capsys.readouterr()
    assert _binding()[0] == "inst_A" and "Ready." not in captured.out
    assert captured.err.rstrip().endswith("vibe start") and "Avibe is not running yet" in captured.err
    assert service.starts == (0 if code == "older" else 1)


@pytest.mark.parametrize("meanwhile", ["it goes on trying", "it ends", "Ctrl+C"])
def test_the_address_is_not_called_ready_before_the_tunnel_is_connected(terminal, service, monkeypatch, capsys, meanwhile):
    def connects(within=20.0):
        if within > 1:
            service.tunnel = meanwhile != "it ends"
            if meanwhile == "Ctrl+C":
                raise KeyboardInterrupt
        return False

    monkeypatch.setattr(remote_access, "connector_connects", connects)
    terminal.answers = ["y"]

    assert remote_login.run() == 1

    captured = capsys.readouterr()
    assert _binding()[0] == "inst_A" and "Ready." not in captured.out and remote_rebind.TEXT["tunnel_wait"] in captured.out
    assert captured.err.strip() == remote_rebind.TEXT["tunnel_not_running" if meanwhile == "it ends" else "tunnel_not_connected"]


@pytest.mark.parametrize("then", [True, False, "Ctrl+C", "Ctrl+C at once"])
def test_ready_is_said_once_the_address_answers_and_its_delay_is_no_failure(terminal, service, monkeypatch, capsys, then):
    """Cloudflare shows its own error page for some seconds after it has registered the connection."""
    asked = []

    def opens(*, within=45.0):
        asked.append(within)
        if then == ("Ctrl+C" if within else "Ctrl+C at once"):
            raise KeyboardInterrupt
        return bool(within) and then

    monkeypatch.setattr(remote_access, "address_opens", opens)
    terminal.answers = ["y"]

    assert remote_login.run() == 0

    captured = capsys.readouterr()
    waits = then != "Ctrl+C at once"
    assert _binding()[0] == "inst_A" and not captured.err and asked == [0, 45.0][:1 + waits]
    assert (remote_rebind.TEXT["address_wait"] in captured.out) is waits and ("Ready." in captured.out) is (then is True)
    assert captured.out.rstrip().endswith("open https://fixture.avibe.bot\nand sign in as actual@fixture.test.")
    assert (remote_rebind.TEXT["address_soon"] in captured.out) is (then is not True)


def test_an_address_that_answers_at_once_costs_no_word(terminal, service, monkeypatch, capsys):
    monkeypatch.setattr(remote_access, "address_opens", lambda **how: how == {"within": 0} or pytest.fail("waited"))
    terminal.answers = ["y"]

    assert remote_login.run() == 0
    said = capsys.readouterr().out
    assert "Ready." in said and remote_rebind.TEXT["address_wait"] not in said


@pytest.mark.parametrize("answers,within,opens,asked", [
    ([200], 0, True, 1), ([530], 0, False, 1), ([530, OSError("no way there"), 302, 200], 20, True, 4)])
def test_the_address_is_asked_from_outside_until_it_answers(bound_terminal, monkeypatch, answers, within, opens, asked):
    calls = address_answers(monkeypatch, *answers)
    assert remote_access.address_opens(within=within) is opens
    assert calls == ["https://fixture.avibe.bot/health"] * asked


@pytest.mark.parametrize("within", [0, 0.3])
def test_a_question_that_gets_stuck_holds_nobody_up(bound_terminal, monkeypatch, within):
    """The system looks a name up without regard to the time limit of the request."""
    stuck = threading.Event()
    calls = address_answers(monkeypatch, lambda: stuck.wait(30) and 200)
    monkeypatch.setattr(remote_access, "_ADDRESS_QUESTION_SECONDS", 0.2)
    began = time.monotonic()
    try:
        assert remote_access.address_opens(within=within) is False and time.monotonic() - began < 10
    finally:
        stuck.set()
    assert len(calls) == 1


def test_nobody_goes_on_asking_when_the_wait_is_over(bound_terminal, monkeypatch):
    calls = address_answers(monkeypatch, 530)
    monkeypatch.setattr(remote_access, "_ADDRESS_QUESTION_SECONDS", 0.2)
    assert remote_access.address_opens(within=0.2) is False
    time.sleep(0.1)
    asked = len(calls)
    time.sleep(0.2)
    assert len(calls) == asked > 1


@pytest.mark.parametrize("avibe,connected,said", [
    ("running", True, "bound_sign_in"), ("running", False, "tunnel_not_connected"), ("not_running", True, "avibe_not_running"),
    ("not_answering", True, "avibe_not_answering")])
def test_rebind_names_other_devices_only_once_the_address_opens(terminal, monkeypatch, capsys, avibe, connected, said):
    read_state = remote_rebind.read_state
    monkeypatch.setattr(remote_access, "avibe_state", lambda **_how: avibe)
    monkeypatch.setattr(remote_rebind, "read_state", lambda: (read_state()[0], True, read_state()[2]))
    monkeypatch.setattr(remote_access, "connector_connects", lambda **_how: connected)
    terminal.answers = ["y"]

    assert remote_rebind._link(remote_rebind._context(), after_reset=False) == 0

    out = capsys.readouterr().out
    assert _binding()[0] == "inst_A"
    assert [key for key in ("bound_sign_in", "tunnel_not_connected", "avibe_not_running", "avibe_not_answering") if remote_rebind.TEXT[key] in out] == [said]


@pytest.mark.parametrize("tunnel", [True, False])
@pytest.mark.parametrize("requested", [True, False])
def test_the_one_command_that_opens_the_address_is_named_first(monkeypatch, tunnel, requested):
    """`vibe start` brings up a tunnel that was asked for, and none that was switched off."""
    monkeypatch.setattr(remote_access, "avibe_state", lambda **_how: "not_running")
    monkeypatch.setattr(remote_access, "connector_requested", lambda: requested)
    monkeypatch.setattr(remote_rebind, "read_state", lambda: ("bound", tunnel, None))

    assert remote_rebind.what_keeps_it_closed() == ("avibe_not_running" if tunnel or requested else "tunnel_not_running")


@pytest.mark.parametrize("then,said", [("running", None), ("not_running", "avibe_not_running"), (KeyboardInterrupt, "avibe_not_answering")])
def test_an_avibe_that_is_starting_is_waited_for_and_ctrl_c_ends_the_wait(monkeypatch, capsys, then, said):
    def state(*, within):
        if not within:
            return "not_answering"
        if then is KeyboardInterrupt:
            raise KeyboardInterrupt
        return then

    monkeypatch.setattr(remote_access, "avibe_state", state)
    monkeypatch.setattr(remote_access, "connector_connects", lambda **_how: True)
    monkeypatch.setattr(remote_rebind, "read_state", lambda: ("bound", True, None))

    assert remote_rebind.what_keeps_it_closed() == said
    assert remote_rebind.TEXT["tunnel_wait"] in capsys.readouterr().out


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


def test_an_avibe_bot_that_does_not_know_the_word_still_binds(terminal, service, capsys):
    terminal.peer.refused_modes = ("page", "login")
    terminal.answers = ["y"]

    assert remote_login.run() == 0

    assert [sent["mode"] for path, sent in terminal.peer.calls if path == "/api/v1/claims"] == ["login", "link"]
    assert _binding()[0] == "inst_A" and "Ready." in capsys.readouterr().out
