"""A known device that has a road of its own: its session counts only where the request came by that transport key.

Nothing here gives a device a road; the tests write the column. While no entry has one, everything is as before.
"""

import asyncio
import json
import sqlite3
import time

from alembic import command
import pytest
from sqlalchemy import select

from storage import device_guard, known_devices, migrations
from storage import remote_access_authorization_service as auth
from storage.db import get_cached_sqlite_engine
from storage.models import device_activity_events, remote_device_sessions, remote_known_devices
from tests.test_device_guard import ORIGIN, his, install, is_in, put_guard, sign_in  # noqa: F401 - fixtures
from tests.test_known_devices import new_browser, rows
from vibe import direct_lifecycle, direct_rendezvous, remote_access, ui_compat, ui_server
from vibe.direct_ingress import transport_key
from vibe.show_live_authority import InstanceStreamFence, ShowAccessEnded

ROAD, OTHER = "a1" * 32, "b2" * 32


def by(monkeypatch, peer):
    """The next requests came by the direct ingress, which names this peer itself; None: by the public name."""
    patch = monkeypatch.context()
    context = patch.__enter__()
    if peer is not None:
        context.setattr(ui_compat.CompatRequest, "direct_ingress", property(lambda self: {"peer": peer}))
    return patch


def comes(monkeypatch, browser, peer):
    patch = by(monkeypatch, peer)
    try:
        return browser.get("/api/devices", base_url=ORIGIN)
    finally:
        patch.__exit__(None, None, None)


def entry():
    row, = (each for each in rows(remote_known_devices) if each["session_id"])
    return row


def keep(road=ROAD):
    """What a later change does when the device says so on its own road."""
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.update().where(remote_known_devices.c.key == entry()["key"]).values(road=road))


def everything():
    return rows(remote_known_devices), rows(remote_device_sessions), rows(device_activity_events)


def cookie_of(browser):
    return browser._client.cookies.get(remote_access.SESSION_COOKIE_NAME)


def test_without_a_road_every_way_counts(install, monkeypatch, his):  # noqa: F811
    assert entry()["road"] is None
    assert [comes(monkeypatch, his, peer).status_code for peer in (None, ROAD, OTHER)] == [200, 200, 200]


def test_with_a_road_the_session_counts_only_there_and_a_no_writes_nothing(install, monkeypatch, his):  # noqa: F811
    keep()
    before, cookie = everything(), cookie_of(his)
    for peer in (None, OTHER, "unknown", ""):
        refused = comes(monkeypatch, his, peer)
        assert (refused.status_code, refused.get_json()) == (401, {"ok": False, "error": "remote_access_login_required"}), peer
        assert not refused.headers.getlist("Set-Cookie")
    assert everything() == before and cookie_of(his) == cookie
    assert comes(monkeypatch, his, ROAD).status_code == 200


def test_the_switch_off_asks_for_no_road(install, monkeypatch, his):  # noqa: F811
    keep()
    patch = by(monkeypatch, ROAD)
    try:
        assert put_guard(his, False).status_code == 200
    finally:
        patch.__exit__(None, None, None)
    assert [comes(monkeypatch, his, peer).status_code for peer in (None, OTHER, ROAD)] == [200, 200, 200]
    assert entry()["road"] == ROAD


@pytest.mark.parametrize("standing, own, road, counts", [
    ("known", None, None, True), ("known", None, ROAD, True),
    ("known", ROAD, ROAD, True), ("known", ROAD, None, False), ("known", ROAD, OTHER, False),
    ("waiting", None, None, False), ("waiting", ROAD, ROAD, False), ("seen", ROAD, ROAD, False), ("gone", None, ROAD, False),
    # Only the very key: what is written otherwise than the ingress says it fits no request.
    ("known", "", None, False), ("known", ROAD.upper(), ROAD, False), ("known", ROAD, ROAD.upper(), False),
])
def test_one_entry_says_both_the_standing_and_the_road(install, monkeypatch, his, standing, own, road, counts):  # noqa: F811
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.update().where(remote_known_devices.c.key == entry()["key"]).values(standing=standing, road=own))
    sid = entry()["session_id"]
    with get_cached_sqlite_engine().connect() as conn:
        assert device_guard.holds(conn, sid, road) is counts
        assert device_guard.holds(conn, "another", road) is False


@pytest.mark.parametrize("label, road", [
    (ROAD, ROAD), (ROAD.upper(), None), ("unknown", None), ("", None), (None, None), (ROAD[:-1], None), (ROAD + "a", None),
    ("192.0.2.5", None), (7, None),
])
def test_the_road_is_the_ingress_label_of_the_stream_and_only_a_key(label, road):
    assert transport_key({"peer": label}) == road
    assert (road is not None) == direct_rendezvous.is_endpoint_id(label)  # One form, written in two modules.
    socket = type("Socket", (), {"scope": {ui_server.DIRECT_INGRESS_SCOPE_KEY: {"peer": label}}})()
    assert ui_server._websocket_road(socket) == road
    assert transport_key(None) is None and transport_key({}) is None and transport_key("peer") is None
    assert ui_server._websocket_road(type("Socket", (), {"scope": {}})()) is None


def test_two_entries_never_lend_each_other_what_one_lacks(install, monkeypatch, his):  # noqa: F811
    """A confirmed entry on another road and a waiting one on this road do not add up."""
    mine = entry()
    keep()
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.insert().values({
            **mine, "key": "f" * 32, "browser": "another", "standing": "waiting", "road": OTHER, "link_hash": None}))
    with get_cached_sqlite_engine().connect() as conn:
        assert device_guard.holds(conn, mine["session_id"], ROAD) and not device_guard.holds(conn, mine["session_id"], OTHER)


def test_a_stream_asks_for_the_road_of_its_own_connection_every_time(install, monkeypatch, his):  # noqa: F811
    keep()
    cookie = cookie_of(his)
    fence = InstanceStreamFence.admit(cookie, "alex.avibe.bot", road=ROAD)
    assert fence.identity[remote_access.SESSION_ROAD_KEY] == ROAD
    asyncio.run(fence.check())  # Later, with no request anywhere near: the road stayed with the stream.
    for road in (None, OTHER):
        with pytest.raises(ShowAccessEnded) as ended:
            InstanceStreamFence.admit(cookie, "alex.avibe.bot", road=road)
        assert ended.value.state == "invalid_identity"
    # A stream that was open before the device had a road ends at its next look.
    keep(None)
    early = InstanceStreamFence.admit(cookie, "alex.avibe.bot")
    asyncio.run(early.check())
    keep()
    with pytest.raises(ShowAccessEnded):
        asyncio.run(early.check())
    asyncio.run(fence.check())


def test_what_is_kept_for_later_keeps_the_road(install, monkeypatch, his):  # noqa: F811
    """A queued Turn keeps a part of the identity in the database and asks again with no request in hand."""
    keep()
    config = install
    identity = remote_access.parse_session_identity(config, cookie_of(his), road=ROAD)
    assert identity is not None and remote_access.parse_session_identity(config, cookie_of(his)) is None
    kept = {key: identity[key] for key in ("sub", "browser_session_id", "_device_binding", "auth_time", "exp", "iat",
                                           remote_access.SESSION_ROAD_KEY)}
    principal = {**kept, "instance_id": identity["instance_id"], "email": identity["email"]}
    now = int(time.time())
    with get_cached_sqlite_engine().connect() as conn:
        assert auth.live_authority_rows(conn, principal, now)[0] is False
        assert auth.live_authority_rows(conn, {**principal, remote_access.SESSION_ROAD_KEY: OTHER}, now)[0] is True
        principal.pop(remote_access.SESSION_ROAD_KEY)
        assert auth.live_authority_rows(conn, principal, now)[0] is True
    assert remote_access.session_identity_is_current(identity)
    assert not remote_access.session_identity_is_current({**identity, remote_access.SESSION_ROAD_KEY: OTHER})


def test_the_road_is_never_read_from_a_cookie_nor_written_into_one(install, monkeypatch, his):  # noqa: F811
    config = install
    identity = remote_access.parse_session_identity(config, cookie_of(his), road=ROAD, allow_revoked=True)
    renewed = remote_access.renew_session_cookie(config, identity)
    assert remote_access.SESSION_ROAD_KEY not in (remote_access.parse_session_identity(config, renewed, allow_revoked=True) or {})
    assert ROAD not in renewed and remote_access.SESSION_ROAD_KEY not in renewed
    patch = by(monkeypatch, ROAD)
    try:
        said = his.get("/api/session", base_url=ORIGIN)
    finally:
        patch.__exit__(None, None, None)
    assert said.status_code == 200 and said.get_json()["authenticated"] is True and ROAD not in json.dumps(said.get_json())
    keep()
    for peer in (None, OTHER):
        patch = by(monkeypatch, peer)
        try:
            said = his.get("/api/session", base_url=ORIGIN)
            token = his.get("/api/cloud/token", base_url=ORIGIN)
        finally:
            patch.__exit__(None, None, None)
        assert said.get_json()["authenticated"] is False and token.status_code == 401
        assert not said.headers.getlist("Set-Cookie") and not token.headers.getlist("Set-Cookie")


def test_a_transport_keys_admission_asks_its_session_for_that_key(install, monkeypatch, his):  # noqa: F811
    config = install
    # As the rendezvous keeps it: from whichever request named the key, perhaps one by the public name.
    identity = remote_access.parse_session_identity(config, cookie_of(his))
    asked = (("binding", identity["browser_session_id"]), 1)
    check = lambda key: direct_lifecycle._check_lasting(config, [(key, asked, dict(identity))])[key]  # noqa: E731
    assert check(ROAD)[1] is True and check(OTHER)[1] is True
    keep()
    assert check(ROAD)[1] is True
    assert check(OTHER)[1] is False


def test_the_session_a_sign_in_replaces_is_proved_on_its_road_only(install, monkeypatch, his):  # noqa: F811
    config = install
    keep()
    same = lambda road: remote_access.same_browser_session(config, cookie_of(his), "owner", road=road)  # noqa: E731
    assert same(ROAD) is not None and same(None) is None and same(OTHER) is None


def test_a_pass_to_another_cookie_sees_a_device_signed_in_on_its_own_road(install, monkeypatch, his):  # noqa: F811
    """The look at the entry that stands where a pass would move another: it is signed in, though by no road of this request."""
    keep()
    second = new_browser()
    sign_in(monkeypatch, install, second, holding=None, status=302)  # It waits: the switch is on.
    mine = entry()
    waits, = (each for each in rows(remote_known_devices) if not each["session_id"])
    now = int(time.time())
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.update().where(remote_known_devices.c.key == waits["key"]).values(standing="known", waits_until=None))
        assert known_devices.move(conn, binding=waits["binding"], key=waits["key"], from_browser=waits["browser"],
                                  to_browser=mine["browser"], now=now, road=ROAD) is False
    assert entry() == mine


@pytest.mark.no_sqlite_template
def test_an_older_version_writes_before_and_after_and_the_road_stays(tmp_path):
    path = tmp_path / "state.sqlite"
    parent, revision = "20270102_0171", "20270103_0172"
    migrations.run_migrations(path, revision=parent)
    script = migrations._script_directory(migrations.alembic_config(path))
    epoch = migrations.declared_compatibility_epoch(script, {parent})
    assert migrations.is_proven_additive_successor({parent}, {revision}, epoch, script=script)
    old = ("INSERT INTO remote_known_devices(key, binding, subject, email, browser, session_id, device_id, kind, standing, recorded, "
           "first_at, last_seen) VALUES (?, 'b', 'owner', 'owner@test.invalid', ?, ?, 'device', 'browser', 'known', 1, 1, 1)")
    with sqlite3.connect(path) as conn:
        conn.execute(old, ("one", "browser-one", "session-one"))
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT road FROM remote_known_devices").fetchall() == [(None,)]
        conn.execute("UPDATE remote_known_devices SET road = ? WHERE key = 'one'", (ROAD,))
        conn.execute(old, ("two", "browser-two", "session-two"))
        conn.execute("UPDATE remote_known_devices SET session_id = 'session-new', last_seen = 2 WHERE key = 'one'")
    command.downgrade(migrations.alembic_config(path), parent)
    with sqlite3.connect(path) as conn:
        conn.execute(old, ("three", "browser-three", "session-three"))
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT key, road FROM remote_known_devices ORDER BY key").fetchall() == [
            ("one", ROAD), ("three", None), ("two", None)]
