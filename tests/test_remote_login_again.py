"""A computer whose saved binding is damaged, at its terminal: the same Avibe comes back by signing in."""
import socket
from types import SimpleNamespace

import pytest

from tests.test_instance_device_registry import install as install
from tests.test_device_health_consent import phones as phones
from tests.test_pairing_recovery import pairing_host as pairing_host
from tests.test_personal_claims import claim_peer as claim_peer
from tests.test_remote_login_cli import service as service, terminal as terminal
from tests.test_remote_sign_in_again import _cloud, _grants, _state, _untouched, custody as custody, damaged as damaged
from vibe import cli, desktop_local_instance as local, remote_access, remote_login, remote_rebind


def _login():
    return cli.cmd_remote_login(SimpleNamespace())


def test_the_same_avibe_comes_back_after_one_yes(damaged, terminal, capsys):
    assert remote_login.state() == "needs_reentry"
    _grants(damaged.peer)
    terminal.answers = ["y"]

    assert _login() == 0

    said = capsys.readouterr().out
    assert "damaged or missing. If its Avibe still exists" in said and "can open it, the workspace" in said and "Account: actual@fixture.test" in said
    # Nothing of a new computer: neither the introduction to a first binding, nor a reset.
    assert "choose a name" not in said and "Type yes" not in said
    assert said.index("come back here") < said.index("Account:") < said.index("Ready.") < said.index("connect Health once more")
    assert _state() == "ok" and _cloud().instance_id == "inst_A" and local._installation_id() == damaged.installation
    assert damaged.peer.calls[0][1]["mode"] == "login" and remote_login.state() == "bound"
    assert "https://avibe.bot/connect/ABCD234567?avibe=inst_A\n" in said and "inst_A" not in str(damaged.peer.calls[0])


@pytest.mark.parametrize("instance,written", [("inst_eikkvq9q6WQbZ8H1", "inst_eikkvq9q6WQbZ8H1"), ("inst_a&b=c#d/e f", "inst_a%26b%3Dc%23d%2Fe%20f")])
def test_the_link_leads_to_one_avibe_as_the_page_reads_it(instance, written):
    """avibe.bot takes ``inst_`` with 8 to 64 letters, digits, "_" and "-" (lib/claims/user-code.ts) and overlooks the rest."""
    from vibe.personal_claims import link_to

    assert link_to("https://avibe.bot/connect/ABCD234567", instance) == "https://avibe.bot/connect/ABCD234567?avibe=" + written


def test_a_damaged_binding_writes_no_traceback_into_the_terminal(damaged, terminal, capfd, caplog):
    """What the command says itself is enough. A logger without a handler writes warnings to the terminal."""
    from vibe import instance_address

    _grants(damaged.peer)
    terminal.answers = ["y"]
    with caplog.at_level("INFO", logger=instance_address.logger.name):
        assert instance_address.current_binding() is None and _login() == 0
    lines = [each for each in caplog.records if each.name == instance_address.logger.name]
    assert lines and all(each.levelname == "INFO" and not each.exc_info for each in lines) and "Traceback" not in "".join(capfd.readouterr())


def test_a_real_fault_of_the_same_settings_is_still_logged(damaged, monkeypatch, caplog):
    from vibe import instance_address

    with caplog.at_level("INFO", logger=instance_address.logger.name):
        assert instance_address.current_binding() is None
        monkeypatch.setattr(instance_address, "_binding_from_config", lambda _config: 1 / 0)
        assert instance_address.current_binding() is None and instance_address.current_binding() is None
    assert [each.levelname for each in caplog.records if each.name == instance_address.logger.name] == ["INFO", "WARNING"]


@pytest.mark.parametrize("computer,said_so", [(None, "If that is a different\ncomputer, it can no longer be opened remotely"), ("Mac mini", "avibe.bot lists the computer at this address as Mac mini.")])
def test_the_computer_that_has_it_now_is_named_before_the_question(damaged, terminal, capsys, computer, said_so):
    """Also one with the name of this computer: servers and cloned machines share theirs."""
    _grants(damaged.peer)
    for _, facts, _ in damaged.peer.outcomes:
        facts["replaces"] = {"computer": computer or socket.gethostname()}
    terminal.answers = ["n"]

    assert _login() == 1

    said = capsys.readouterr().out
    assert said.index(said_so) < said.index("[y/N]") and (computer or socket.gethostname()) in said and "Not bound" in said
    _untouched(damaged)


def test_another_avibe_changes_nothing_and_asks_nothing(damaged, terminal, capsys):
    _grants(damaged.peer, seen="inst_B", issued="inst_B")
    terminal.answers = []

    assert _login() == 1 and "not the Avibe this computer had, so nothing on this\ncomputer changed" in capsys.readouterr().out
    _untouched(damaged)


def test_an_agent_is_told_who_can_do_it(damaged, terminal, capsys):
    from vibe import remote_login_agent as agent

    assert agent.start("actual@fixture.test") == 1

    said = capsys.readouterr()
    assert "can sign in again and keep everything" in said.out + said.err and not damaged.peer.calls
    _untouched(damaged)


def test_rebind_points_to_it_and_still_offers_a_new_computer(damaged, terminal, monkeypatch, capsys):
    offered = []
    monkeypatch.setattr(remote_rebind, "_offer_reset", lambda _ctx, *, intro, **_how: offered.append(intro) or "declined")

    remote_rebind.run()

    assert "press Enter at the question below, then run\n  vibe remote login" in offered[0] and "then bound as a new one" in offered[0]
    assert "Binding: the saved binding on this computer is damaged or missing" in capsys.readouterr().out


def test_the_wrong_account_is_told_so_and_may_try_again(damaged, terminal, capsys):
    damaged.peer.start_fields = {"ordinary_decision_readback": True}
    damaged.peer.outcomes.append((409, {"error": "binding_unavailable", "reason": "other_account", "confirming_account_email": "else@fixture.test"}, None))

    assert _login() == 1

    said = capsys.readouterr().out
    assert "is not under else@fixture.test. Nothing changed." in said and "ssh" not in said.lower()
    _untouched(damaged)


def test_the_status_says_what_to_run(damaged, terminal, capsys):
    cli.cmd_remote_status(SimpleNamespace(json=False))
    assert "Binding: damaged or missing. Sign in again: vibe remote login" in capsys.readouterr().out


def test_whoever_cannot_sign_in_there_starts_as_a_new_computer(damaged, terminal, monkeypatch):
    monkeypatch.setattr(remote_access, "stop", lambda *_a: {"ok": True})
    monkeypatch.setattr(remote_access, "_stop_direct_lifecycle_before_pairing_discard", lambda _: None)
    monkeypatch.setattr(remote_rebind, "_link", lambda *_a, **_k: 0)
    terminal.answers = ["yes"]

    assert remote_rebind.run() == 0
    assert remote_login.state() == "unpaired" and not _cloud().instance_id


def test_an_avibe_bot_that_does_not_know_the_word_changes_nothing(damaged, terminal, capsys):
    damaged.peer.refused_modes = ("page", "login")

    assert _login() == 1

    assert [body["mode"] for _, body in damaged.peer.calls] == ["login"] and "https://avibe.bot/connect/" not in capsys.readouterr().out
    _untouched(damaged)
