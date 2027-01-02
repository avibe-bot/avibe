"""The Chrome extension behind the switch for new devices: linked with what avibe.bot signs, it has no sign-in of ours to be asked at."""
import base64
import hashlib
import json
import secrets
import time
from dataclasses import replace
from uuid import uuid4

import pytest

from core import device_channel_release
from core.handlers import browser_account_channel as channel, device_discovery, device_schedule, devices
from core.handlers.browser_channel import AccountGrant
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry, device_guard, known_devices
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import device_activity_events, remote_known_devices as known, remote_new_device_mails as mails
from tests.test_browser_channel_identity import _activate_snapshot_hold, _connect_http, _encoded, _link, _NoiseClient
from tests.test_browser_channel_identity import account_socket as account_socket, link_assertion as link_assertion, paired_config as paired_config
from tests.test_browser_channel_identity import synthetic_custody as synthetic_custody
from tests.test_known_devices import rows
from vibe import browser_channel_identity as identity, remote_access
from vibe.authorization import AuthorizationContext, instance_owner_context

DAY = 86400


def encoded(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


@pytest.fixture
def world(link_assertion, monkeypatch):  # noqa: F811
    registration, claims, make_token = link_assertion
    cloud = registration.config.remote_access.vibe_cloud
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    monkeypatch.setattr(devices, "live_owner", lambda _: {"id": cloud.instance_id, "owner_subject": "owner"})
    ensure_sqlite_state()

    def said(_config, method, suffix, body, *, timeout):
        if (method, suffix) == ("PUT", "browser-channel-key"):
            return {"binding_id": claims["binding_id"], "key_version": claims["key_version"]}
        return {**body, "instance_kind": cloud.instance_kind, "vibe_instance_id": cloud.instance_id, "email": "linked@example.test",
                "vibe_instance_role": "member", "vibe_instance_access_source": "email", "vibe_authorization_revision": 4}

    monkeypatch.setattr(remote_access, "_device_json_request", said)
    registration = identity.register_browser_identity(generation=device_channel_release.browser_account_loaded_generation())

    class World:
        binding = remote_access.device_binding(registration.config)
        asked = 0  # How often the pages were told.

        def link(self):
            """A Chrome that avibe.bot vouches for. Returns its credential's digest."""
            digest = encoded(hashlib.sha256(uuid4().bytes).digest())
            channel.install_browser_link(registration, make_token({**claims, "credential_digest": digest, "jti": str(uuid4())}), claims["challenge"], digest, decision=None)
            return digest

        def comes(self, digest):
            try:
                return channel.authenticate_browser_link(registration, digest, decision=None)
            except MobileError as error:
                self.asked += error.code == "new_device_asks"
                return error.code.replace("asks", "waits")

        def live(self, came):
            """What a connected extension is asked with every operation."""
            grant = AccountGrant(registration.binding_id, registration.key_version, registration.receipt_id, came.account_session_id, came.authority,
                                 came.checked_at, registration.key_fingerprint)
            admission = replace(came.admission, account=grant)
            with get_cached_sqlite_engine().connect() as conn:
                channel.require_admission_current(conn, scope=admission.scope, generation=True, admission=admission)

        def do(self, what, **how):
            with get_cached_sqlite_engine().begin() as conn:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                return what(conn, **{"binding": self.binding, "now": int(time.time()), "actor": "host", "actor_subject": None, **how})

        def turn(self, on=True):
            return self.do(device_guard.turn_on, owner="owner") if on else self.do(device_guard.turn_off)

        def answer(self, yes, at=-1):
            return self.do(device_guard.answer, key=rows(known)[at]["key"], yes=yes, by="host", device=None)

        def usable(self):
            with get_cached_sqlite_engine().connect() as conn:
                return sum(row["link_state"] == "usable" for row in registry.read_links(conn, registry.links.c.credential_hash.is_not(None), int(time.time())))

        def listed(self):
            from storage import device_registry

            return [each["id"] for each in device_registry.list_devices(self.binding, None, owner=True, caller=None, now=int(time.time())) if each["kind"] == "browser_extension"]

    return World()


def kinds():
    return [each["kind"] for each in rows(device_activity_events)]


def test_with_the_switch_off_its_first_coming_is_told_once(world):
    chrome = world.link()
    assert not rows(known), "linked, it has not been here yet"
    first = world.comes(chrome)
    row, owed = rows(known)[0], rows(mails)[0]
    assert (row["kind"], row["standing"], row["email"], row["device_id"]) == ("browser_extension", "seen", "linked@example.test", first.admission.link.device_id)
    assert row["display_name"] == "Browser extension", "what card, notice, mail and command call it"
    assert (owed["kind"], owed["device_key"], owed["epoch"]) == ("signed_in", row["key"], first.admission.owner.pairing_epoch) and kinds() == ["firstSignedIn"]
    assert world.comes(chrome) == first and len(rows(known)) == len(rows(mails)) == 1


def test_with_the_switch_on_it_waits_and_comes_in_after_a_yes(world):
    world.turn()
    chrome = world.link()
    assert world.comes(chrome) == world.comes(chrome) == "new_device_waits" and world.asked == 1
    row, = rows(known)
    assert row["standing"] == "waiting" and len(rows(mails)) == 1 and kinds() == ["guardOn", "asked"] and not world.listed()
    assert world.answer(True) == "yes"
    came = world.comes(chrome)
    world.live(came)
    row, = rows(known)
    assert (row["standing"], row["waits_until"], row["device_id"]) == ("known", None, came.admission.link.device_id) and world.listed() == [row["device_id"]]
    # Another Chrome of the same account is another device, and what one of them got is not the other's.
    other = world.link()
    assert world.comes(other) == "new_device_waits" and world.comes(chrome) == came
    # A yes that nobody used within the hour is none.
    world.answer(True)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(known.update().where(known.c.waits_until.is_not(None)).values(waits_until=int(time.time()) - 1))
    assert world.comes(other) == "new_device_waits" and rows(known)[-1]["standing"] == "waiting"


@pytest.mark.parametrize("how", ["a no", "nobody answered for a day"])
def test_refused_or_never_answered_it_is_over_and_does_not_ask_by_itself(world, how):
    world.turn()
    chrome = world.link()
    world.comes(chrome)
    if how == "a no":
        assert world.answer(False) == "no"
    else:
        with get_cached_sqlite_engine().begin() as conn:
            conn.execute(known.update().values(waits_until=int(time.time()) - 1))
    if how != "a no":
        assert world.comes(chrome) == "invalid_link"
    assert world.comes(chrome) == "credential_retired"
    assert kinds().count("asked") == 1 and not world.listed()
    assert world.comes(world.link()) == "new_device_waits", "linked again by a person it may ask again"


def test_a_no_after_the_yes_ends_what_is_running(world):
    world.turn()
    chrome = world.link()
    world.comes(chrome)
    world.answer(True)
    came = world.comes(chrome)
    world.live(came)
    assert world.answer(False) == "no"
    with pytest.raises(channel.BrowserLinkRevoked):
        world.live(came)
    assert not world.listed() and world.comes(chrome) == "credential_retired"


def test_turning_it_on_confirms_who_has_been_in_and_nobody_else(world):
    chrome, never_came = world.link(), world.link()
    came = world.comes(chrome)
    assert world.turn() == 1
    row, = rows(known)
    assert (row["standing"], row["yes_by"]) == ("known", "guardOn") and world.listed() == [row["device_id"]]
    world.live(came)
    assert world.comes(chrome) == came and world.comes(never_came) == world.comes(world.link()) == "new_device_waits"


@pytest.mark.parametrize("how", ["it still waits", "its day is over", "a no", "a late no", "the mail's link", "the mail's link after a yes"])
def test_the_switch_going_off_and_on_lets_nobody_in(world, how):
    """What ends a request ends the link in the same write, not when the extension happens to come again."""
    world.turn()
    chrome = world.link()
    world.comes(chrome)
    if how == "its day is over":
        with get_cached_sqlite_engine().begin() as conn:
            conn.execute(known.update().values(waits_until=int(time.time()) - 1))
    elif how != "it still waits":
        if how in ("a late no", "the mail's link after a yes"):
            world.answer(True)
        if how == "a late no":
            world.comes(chrome)
        if "no" in how.split():
            assert world.answer(False) == "no"
        else:
            token = secrets.token_urlsafe(32)
            with get_cached_sqlite_engine().begin() as conn:
                conn.execute(known.update().values(link_hash=known_devices.link_hash(token)))
                assert known_devices.use_link(conn, world.binding, token, int(time.time()))[0] == "ask"
        assert world.usable() == 0, "at once"
    world.turn(False)
    assert world.usable() == 0 and world.comes(chrome) == "credential_retired"
    assert world.turn() == 0 and world.comes(chrome) == "credential_retired" and not world.listed()


@pytest.mark.parametrize("which", ["all the others", "this one", "the mail's link"])
def test_what_ends_it_tells_the_activity_and_takes_its_card_along(world, which):
    from storage import device_registry

    come_in = world.link()
    first = world.comes(come_in)
    world.turn()
    waits = world.link()
    world.comes(waits)
    row = rows(known)[0]
    if which == "the mail's link":
        token = secrets.token_urlsafe(32)
        with get_cached_sqlite_engine().begin() as conn:
            conn.execute(known.update().where(known.c.key == row["key"]).values(link_hash=known_devices.link_hash(token)))
            known_devices.use_link(conn, world.binding, token, int(time.time()))
    else:
        device_registry.sign_out(world.binding, None, owner=True, caller=None, device_id=row["device_id"] if which == "this one" else None,
                                 now=int(time.time()), lifetime=1000)
    told = [(each["kind"], each["device_id"], each["actor_id"], json.loads(each["detail"])["name"]) for each in rows(device_activity_events) if each["kind"] in ("signedOut", "keptOut")]
    assert told[0] == ("signedOut", first.admission.link.device_id, "link" if which == "the mail's link" else "host", "Browser extension")
    assert world.comes(come_in) == "credential_retired"
    with get_cached_sqlite_engine().connect() as conn:
        cards = len(device_guard.waiting(conn, world.binding, None, int(time.time())))
    if which == "all the others":
        assert [each[0] for each in told] == ["signedOut", "keptOut"] and not cards and world.comes(waits) == "credential_retired"
    else:
        assert len(told) == cards == 1 and world.comes(waits) == "new_device_waits"


def test_a_yes_that_nobody_used_is_none_after_off_and_on_either(world):
    world.turn()
    chrome = world.link()
    world.comes(chrome)
    world.answer(True)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(known.update().values(waits_until=int(time.time()) - 1))
    world.turn(False)
    assert world.turn() == 0 and world.comes(chrome) == "new_device_waits"


@pytest.mark.parametrize("on", [True, False])
def test_a_request_nobody_answered_is_over_also_after_its_row_was_cleared_away(world, on):
    world.turn()
    chrome = world.link()
    world.comes(chrome)
    later = int(time.time()) + 8 * DAY
    with get_cached_sqlite_engine().begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        known_devices.prune(conn, later)
    assert not rows(known) and world.usable() == 0
    world.turn(on)
    assert world.comes(chrome) == "credential_retired"


def test_where_too_many_wait_the_next_link_ends_too(world, monkeypatch):
    monkeypatch.setattr(device_guard, "MAX_WAITING", 1)
    world.turn()
    first, second = world.link(), world.link()
    assert world.comes(first) == "new_device_waits" and world.comes(second) == "invalid_link"
    assert world.comes(first) == "new_device_waits" and world.usable() == 1


def test_its_links_name_is_no_browsers_cookie(world):
    """Whoever learns the name of a confirmed link has nothing: a cookie of that name is another device."""
    world.turn()
    chrome = world.link()
    world.comes(chrome)
    world.answer(True)
    epoch = world.comes(chrome).admission.link.link_epoch
    with get_cached_sqlite_engine().connect() as conn:
        asked = dict(binding=world.binding, subject="linked-account", replaces=None, now=int(time.time()), road=None)
        assert not device_guard.admits(conn, browser=known_devices.browser_hash(epoch), **asked)
        assert device_guard.link_admits(conn, binding=world.binding, subject="linked-account", link_epoch=epoch, now=int(time.time()))
        assert not device_guard.link_admits(conn, binding=world.binding, subject="somebody else", link_epoch=epoch, now=int(time.time()))


def test_who_comes_again_and_again_stays_known(world):
    world.turn()
    chrome = world.link()
    world.comes(chrome)
    world.answer(True)
    world.comes(chrome)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(known.update().values(last_seen=int(time.time()) - 399 * DAY))
        conn.execute(registry.links.update().values(last_seen=int(time.time()) - 5))
    assert world.comes(chrome).admission and rows(known)[0]["last_seen"] >= time.time() - 60


def test_signed_out_from_the_list_it_is_new_when_it_is_linked_again(world):
    from storage import device_registry

    world.turn()
    chrome = world.link()
    world.comes(chrome)
    world.answer(True)
    came = world.comes(chrome)
    device_registry.sign_out(world.binding, None, owner=True, caller=None, device_id=came.admission.link.device_id, now=int(time.time()), lifetime=1000)
    assert rows(known)[0]["standing"] == "gone" and world.comes(chrome) == "credential_retired"
    with pytest.raises(MobileError):
        world.live(came)
    assert world.comes(world.link()) == "new_device_waits"


def test_over_the_wire_it_reads_that_it_waits_and_the_open_pages_hear_of_it(account_socket, monkeypatch):  # noqa: F811
    from vibe import new_device_notices, ui_server

    state, told, credential = account_socket, [], _encoded(bytes(range(32)))
    monkeypatch.setattr(ui_server, "_tell_devices_waiting", lambda: told.append("pages"))
    monkeypatch.setattr(new_device_notices, "notify_committed", lambda: told.append("notice"))
    binding = remote_access.device_binding(ui_server._load_remote_access_config())

    def comes(link=False):
        with _connect_http(state) as stream:
            client = _NoiseClient(stream, state.key)
            if link:
                _link(client, state, credential)
            client.send({"type": "authenticate", "credential": credential})
            return client.receive()

    with get_cached_sqlite_engine().begin() as conn:
        device_guard.turn_on(conn, binding=binding, owner="owner", actor="host", actor_subject=None, now=int(time.time()))
    assert comes(link=True) == comes() == {"type": "error", "code": "new_device_waits"} and told == ["pages", "notice"], "once"
    with get_cached_sqlite_engine().begin() as conn:
        assert device_guard.answer(conn, binding=binding, key=rows(known)[0]["key"], yes=True, by="host", device=None, now=int(time.time()), actor="host", actor_subject=None) == "yes"
    assert comes() == {"type": "ready"} and told == ["pages", "notice"]


def _browsers_shown(monkeypatch, authority):
    """What `vibe device list` names beside this computer."""
    monkeypatch.setattr(device_discovery, "_host", lambda: {"id": "host"})
    return [each for each in devices.list_devices(device_schedule.Invocation(None, authority))["devices"] if each["id"] != "host"]


def test_an_agent_finds_the_browser_its_caller_may_ask(world, monkeypatch):
    """Without its ID nobody can ask for a tab, and only this list says it."""
    monkeypatch.setattr(device_discovery, "configured_browser_account_channel", lambda: True)
    instance, binding, pairing = devices._scope(devices.V2Config.load())
    mine = AuthorizationContext(instance_role="member", subject="linked-account", instance_id=instance, is_remote=True)
    world.turn()
    chrome = world.link()
    assert world.comes(chrome) == "new_device_waits" and not _browsers_shown(monkeypatch, mine), "one that waits cannot be asked"
    world.answer(True)
    device = world.comes(chrome).admission.link.device_id
    row = {"id": device, "kind": "browser", "name": "Browser extension", "linked": True, "reach": "live", "capabilities": {"tab": "ready"}}
    assert _browsers_shown(monkeypatch, mine) == [row]
    # A member's browser is nobody else's to ask, the owner's included: the request would be refused.
    assert not _browsers_shown(monkeypatch, replace(mine, subject="somebody-else")) and not _browsers_shown(monkeypatch, instance_owner_context())
    with get_cached_sqlite_engine().begin() as conn:
        assert device_schedule._local_links(conn, instance, binding, pairing, int(time.time())) == [], "it is no phone"
        conn.execute(registry.links.update().values(last_seen=int(time.time()) - 130))
    assert _browsers_shown(monkeypatch, mine) == [{**row, "reach": "none"}], "Chrome is closed"
    monkeypatch.setattr(device_discovery, "configured_browser_account_channel", lambda: False)
    assert not _browsers_shown(monkeypatch, mine)


def test_a_browser_that_stays_connected_stays_live_in_the_list(account_socket, monkeypatch):  # noqa: F811
    """The list runs in a process of its own. Without the account check leaving a trace, a connected Chrome was gone from it after two minutes."""
    state = account_socket
    monkeypatch.setattr(device_discovery, "configured_browser_account_channel", lambda: True)
    mine = AuthorizationContext(instance_role="member", subject="linked-account", instance_id=devices._scope(devices.V2Config.load())[0], is_remote=True)

    def reach_after_the_next_check():
        with get_cached_sqlite_engine().begin() as conn:
            conn.execute(registry.links.update().values(last_seen=int(time.time()) - 130))
        assert [each["reach"] for each in _browsers_shown(monkeypatch, mine)] == ["none"]
        state.client.portal.call(state.service._run_account_refresh, connection, connection.admission.account)
        return [each["reach"] for each in _browsers_shown(monkeypatch, mine)]

    with _connect_http(state) as stream:
        _activate_snapshot_hold(state, _NoiseClient(stream, state.key))
        connection, = state.service._by_device.values()
        assert reach_after_the_next_check() == ["live"]
        # avibe.bot gives no answer: a request would be refused now, so the list does not promise one.
        state.outcome = (503, "authorization_unavailable")
        assert reach_after_the_next_check() == ["none"] and connection.authority_paused
        state.outcome = None
        assert reach_after_the_next_check() == ["live"]


@pytest.mark.parametrize("paired_config", ["personal", "organization"], indirect=True)
def test_an_agent_on_this_computer_finds_the_owners_browser(world, monkeypatch):
    """On an organization's Avibe a request from the computer itself is refused, so nothing is offered there."""
    instance = devices._scope(devices.V2Config.load())[0]
    monkeypatch.setattr(devices, "live_owner", lambda _: {"id": instance, "owner_subject": "linked-account"})
    monkeypatch.setattr(device_discovery, "configured_browser_account_channel", lambda: True)
    device = world.comes(world.link()).admission.link.device_id
    personal = devices.V2Config.load().remote_access.vibe_cloud.instance_kind == "personal"
    assert [each["id"] for each in _browsers_shown(monkeypatch, instance_owner_context())] == [device] * personal
