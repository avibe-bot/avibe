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
from vibe import authorization, cli, desktop_local_instance as local, personal_claims, remote_access, remote_login, remote_rebind, system_secrets as system


@pytest.fixture
def bound(damaged, monkeypatch):
    damaged.back()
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
    assert said.index("already configured") < said.index("only wanted to look, press Enter") < said.index("Account: actual@fixture.test") < said.index("Ready.")
    assert "choose a name" not in said and "not bound" not in said
    # It may be this very computer that avibe.bot names, whatever name it keeps for it: no alarm, and no new owner.
    assert "lists the computer at this address as MacBook Pro. If that is a different" in said and "opens MacBook Pro now" not in said
    assert "becomes the owner" not in said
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


def test_somebody_below_the_owner_hears_where_it_stands_and_is_asked_nothing(bound, terminal, monkeypatch, capsys):
    def refuse(_role, minimum):
        assert minimum == "owner"
        raise authorization.InstanceAuthorizationError(minimum)

    monkeypatch.setattr(authorization, "require_instance_role", refuse)
    monkeypatch.setattr(personal_claims, "run_link", lambda **_: pytest.fail("a link was asked for"))

    assert _login() == 0

    assert "already configured" in capsys.readouterr().out and not terminal.prompts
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


@pytest.mark.parametrize("command", ["login", None])
def test_a_lost_answer_is_not_called_unbound_and_the_next_link_takes_its_place(bound, terminal, capsys, command):
    good = bound.answer.body
    _grants(bound.peer)
    bound.answer.body = remote_access.requests.ConnectionError("lost")
    terminal.answers = ["y", "y"]
    assert _login() == 1
    said = capsys.readouterr().out
    assert remote_rebind.TEXT["held_reply_lost"] in said and "is not bound" not in said and _cloud().instance_id == "inst_A"
    assert remote_rebind.read_state()[0] == "pairing_recovery_required" and remote_login.state() == "held_unanswered"

    # An Agent does not go on with it: he hears who can.
    before = len(bound.peer.calls)
    assert cli.cmd_remote_login(SimpleNamespace(remote_command="login", account="actual@fixture.test")) == 1
    assert "by hand in a terminal on this computer" in capsys.readouterr().out and len(bound.peer.calls) == before

    # A no here leaves the earlier one open, and says so.
    _grants(bound.peer)
    del bound.peer.outcomes[1]
    terminal.answers = ["n"]
    assert _login(command) == 1
    said = capsys.readouterr().out
    assert remote_rebind.TEXT["held_unfinished"] in said and remote_rebind.TEXT["held_unchanged"] not in said

    _grants(bound.peer)
    bound.answer.body = good
    terminal.answers = ["y"]  # He wanted it before: only the account and the address are asked.
    assert _login(command) == 0 and _cloud().instance_id == "inst_A" and not remote_access._pending_pairing_path().exists()
    assert remote_login.TEXT["held_unanswered"] in capsys.readouterr().out and remote_login.state() == "bound"


@pytest.mark.parametrize("answer,says", [
    ((422, {"error": "invalid_request"}, None), "sign_in_unavailable"), ((409, {"error": "binding_unavailable"}, None), "refused_unexplained")])
def test_a_refusal_after_his_yes_says_that_he_is_still_bound(bound, terminal, capsys, answer, says):
    if says == "sign_in_unavailable":
        bound.peer.refused_modes = ("page", "login")
    else:
        bound.peer.outcomes += [answer]
    terminal.answers = ["y"]

    assert _login() == 1

    said = capsys.readouterr().out
    assert remote_rebind.TEXT[says] in said
    assert (remote_rebind.TEXT["held_unchanged"] in said) is (says != "sign_in_unavailable")  # That one says it itself.
    _unchanged(bound)


def test_a_vault_that_is_locked_meanwhile_is_not_taken_for_a_lost_answer(bound, monkeypatch):
    monkeypatch.setattr(personal_claims, "resolve_remote_access", lambda _config: (None, SimpleNamespace(state="needs_mac_approval", error="x")))
    with pytest.raises(personal_claims.ClaimError) as refused:
        personal_claims.SameAvibeSource.load()
    assert refused.value.code == "local_binding_changed" and not bound.peer.calls


def test_a_computer_unbound_while_he_is_asked_gets_no_link(bound, terminal, monkeypatch, capsys):
    monkeypatch.setattr(remote_login, "_own", lambda: None)
    monkeypatch.setattr(personal_claims, "run_link", lambda **_: pytest.fail("a link was asked for"))
    terminal.answers = ["y"]
    assert _login() == 1 and remote_rebind.TEXT["binding_changed"] in capsys.readouterr().out


@pytest.mark.parametrize("kind,state", [("personal", "bound"), ("organization", "bound"), ("organization", "binding_rejected")])
def test_rebind_leads_an_organization_here_and_not_to_a_page_that_is_refused(bound, monkeypatch, capsys, kind, state):
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_kind = kind
    config.save()

    for offer in ("_offer_reset", "_offer_unbind"):
        monkeypatch.setattr(remote_rebind, offer, lambda *_a, **_k: "declined")
    remote_rebind._from_state(remote_rebind._context(), state, True, None)

    said = capsys.readouterr().out
    assert ("vibe remote login" in said, "go to Devices" in said) == (kind == "organization", kind == "personal")
    # What avibe.bot refuses may be deleted by now: nothing is promised of it.
    assert ("The address, who can open it, the\n   workspace and the chats stay" in said) is (kind == "organization" and state == "bound")


@pytest.mark.parametrize("told", [True, False])
def test_with_the_switch_for_new_devices_on_everybody_is_new_and_the_computer_lets_in_the_first(bound, terminal, monkeypatch, told):
    """New credentials are a new pairing: its devices are forgotten and the owner is not pinned any more, but the switch
    stays on. Nobody is shut out: the person at the computer lets him in. Whom avibe.bot names then, if it can be asked,
    is the owner again and answers for the next device from his own; else only the computer does."""
    from core.handlers import mobile_health
    from core.mobile_health_contract import MobileError
    from storage import device_guard
    from tests import test_device_guard as guard, test_known_devices as devices
    from vibe.local_caller import Caller

    at, claims = "https://fixture.avibe.bot", guard._session_claims
    for module in (devices, guard):
        monkeypatch.setattr(module, "ORIGIN", at)
    for asks in (guard.put_guard, guard.waiting, guard.answer):
        monkeypatch.setattr(asks, "__defaults__", (at,))
    monkeypatch.setattr(devices, "lapse", lambda browser: browser.set_cookie(remote_access.SESSION_COOKIE_NAME, "", domain="fixture.avibe.bot"))
    monkeypatch.setattr(guard, "_session_claims", lambda config, role="owner": {**claims(config, role=role), "vibe_instance_authorization_revision": 1})
    monkeypatch.setattr("vibe.local_caller.local_caller", lambda *_a, **_k: Caller("Safari"))

    def stands():
        with get_cached_sqlite_engine().connect() as conn:
            return device_guard.is_on(conn), device_guard.owner_of(conn)

    def comes(browser):
        return guard.sign_in(monkeypatch, V2Config.load(), browser).headers["Location"]

    phone, person = devices.new_browser(), devices.new_browser()
    assert comes(phone) == "/inbox"
    guard.turn(phone)
    assert stands() == (True, "owner")

    _grants(bound.peer)
    bound.answer.body = {**_response(), "instance_secret": "fixture-secret-again"}
    terminal.answers = ["y", "y"]
    assert _login() == 0
    system.invalidate_remote_access_cache()
    assert stands() == (True, None) and comes(phone).startswith("/new-device/wait")

    def remembered(_config):
        if not told:
            raise MobileError("cloud_unavailable", 503)
        return {"id": "inst_A", "owner_subject": "owner", "owner": "owner@test.invalid"}, 0

    monkeypatch.setattr(mobile_health, "remembered_owner", remembered)
    asked, = guard.waiting(person, guard.HERE)
    assert guard.answer(person, asked["id"], True, guard.HERE).get_json() == {"state": "yes"}
    assert comes(phone) == "/inbox" and stands() == (True, "owner" if told else None)
    assert phone.get("/api/devices/waiting", base_url=at).get_json()["guard"] == {"on": True, "can_change": told}
    # His next device asks him, in either case: it is of his own account.
    comes(devices.new_browser())
    mine, = guard.waiting(phone)
    assert guard.answer(phone, mine["id"], True).get_json() == {"state": "yes"}
