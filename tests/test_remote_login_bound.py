"""A computer that is bound signs in once more at its terminal: new credentials for the same Avibe, or nothing."""
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from config.v2_config import V2Config
from storage import device_registry, models
from storage.db import get_cached_sqlite_engine
from tests.test_instance_device_registry import install as install
from tests.test_pairing_recovery import _response, pairing_host as pairing_host
from tests.test_personal_claims import claim_peer as claim_peer
from tests.test_remote_login_cli import service as service, terminal as terminal
from tests.test_remote_sign_in_again import _cloud, _grants, _state, custody as custody, damaged as damaged
from vibe import cli, desktop_local_instance as local, personal_claims, remote_access, remote_login, remote_rebind, system_secrets as system


@pytest.fixture
def bound(damaged, monkeypatch):
    damaged.back()
    monkeypatch.setattr(remote_rebind, "read_state", lambda: ("bound" if _state() == "ok" and _cloud().instance_id else "unpaired", True, None))
    assert _state() == "ok" and remote_login.state() == "bound"
    return damaged


def _login(command="login"):
    return (cli.cmd_remote_login if command else cli.cmd_remote_setup)(SimpleNamespace(remote_command=command))


def _secret():
    return system.require_remote_access(V2Config.load()).instance_secret


def _unchanged(bound):
    assert _cloud().instance_id == "inst_A" and _secret() == "fixture-secret-inst_A" and not bound.answer.sent
    with get_cached_sqlite_engine().connect() as conn:
        assert not device_registry.binding_retired(conn, bound.binding)
        assert "a" * 32 in conn.scalars(select(models.remote_device_sessions.c.session_id)).all()


def test_it_gets_new_keys_for_the_same_avibe_after_two_yes(bound, terminal, capsys):
    _grants(bound.peer)
    bound.answer.body = {**_response(), "instance_secret": "fixture-secret-again"}
    terminal.answers = ["y", "y"]

    assert _login() == 0

    said = capsys.readouterr().out
    assert said.index("already configured") < said.index("new keys for the same Avibe") < said.index("Account: actual@fixture.test") < said.index("Ready.")
    assert "choose a name" not in said and "not bound" not in said
    cloud = _cloud()
    assert (cloud.instance_id, cloud.public_url, cloud.optimization_profile) == ("inst_A", "https://fixture.avibe.bot", "low_latency")
    assert _secret() == "fixture-secret-again" and local._installation_id() == bound.installation
    assert [call["pairing_key"] for call in bound.answer.sent] == ["vrp_again"]
    with get_cached_sqlite_engine().connect() as conn:
        assert conn.scalar(select(models.remote_access_authorizations.c.instance_id)) == "inst_A"  # Who can open it.
        assert "a" * 32 not in conn.scalars(select(models.remote_device_sessions.c.session_id)).all()
        assert not device_registry.binding_retired(conn, remote_access.device_binding(V2Config.load()))


@pytest.mark.parametrize("command,answers,interactive", [("login", [""], True), ("login", [], False), (None, [], True)])
def test_nothing_is_asked_of_avibe_bot_unless_he_wants_it(bound, terminal, monkeypatch, capsys, command, answers, interactive):
    """Enter, a script, and bare `vibe remote`, which is how he looks where it stands."""
    monkeypatch.setattr(remote_rebind, "_interactive", lambda: interactive)
    monkeypatch.setattr(personal_claims, "run_link", lambda **_: pytest.fail("a link was asked for"))
    terminal.answers, asked = list(answers), bool(answers)

    assert _login(command) == 0

    said = capsys.readouterr().out
    assert "already configured" in said and ("Sign in again?" in "".join(terminal.prompts)) is asked
    _unchanged(bound)


@pytest.mark.parametrize("what", ["he says no", "another Avibe"])
def test_it_stays_bound_as_it_was(bound, terminal, capsys, what):
    _grants(bound.peer, **({} if what == "he says no" else {"seen": "inst_B"}))
    del bound.peer.outcomes[1]
    terminal.answers = ["y", "n"] if what == "he says no" else ["y"]

    assert _login() == 1

    said = capsys.readouterr().out
    assert (remote_rebind.TEXT["held_unchanged"] if what == "he says no" else "not the Avibe this computer had") in said
    assert bound.peer.decisions == ["decline"] and "nothing was bound" not in said
    _unchanged(bound)


def test_a_lost_answer_is_not_called_unbound_and_the_next_link_takes_its_place(bound, terminal, capsys):
    good = bound.answer.body
    _grants(bound.peer)
    bound.answer.body = remote_access.requests.ConnectionError("lost")
    terminal.answers = ["y", "y"]
    assert _login() == 1
    said = capsys.readouterr().out
    assert remote_rebind.TEXT["held_reply_lost"] in said and "is not bound" not in said and _cloud().instance_id == "inst_A"

    _grants(bound.peer)
    bound.answer.body = good
    terminal.answers = ["y", "y"]
    assert _login() == 0 and _cloud().instance_id == "inst_A" and not remote_access._pending_pairing_path().exists()
