"""A device with a road of its own, at the sign-in: by another way its cookies are nobody's, and what it has stays as it is.

As in test_device_road.py nothing here gives a device a road; the tests write the column.
"""

import time

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from storage import device_guard, device_registry, known_devices
from storage.db import get_cached_sqlite_engine
from storage.models import remote_device_sessions, remote_known_devices
from tests.test_device_guard import ORIGIN, his, install, is_in, stands  # noqa: F401 - fixtures
from tests.test_device_road import OTHER, ROAD, by, comes, cookie_of, entry, everything, keep
from tests.test_known_devices import DAY, new_browser, rows, sign_in
from tests.ui_server_test_helpers import csrf_headers
from vibe import remote_access, ui_server

DEVICE = ui_server.REMOTE_OAUTH_DEVICE_COOKIE_NAME
HOST = "alex.avibe.bot"


def number_of(browser):
    return browser._client.cookies.get(DEVICE)


def copy_of(phone, *, session=True, number=True):
    """Somebody who holds what the phone's cookies say, and comes with a client of his own."""
    other = new_browser()
    if number:
        other.set_cookie(DEVICE, number_of(phone), domain=HOST)
    if session:
        other.set_cookie(remote_access.SESSION_COOKIE_NAME, cookie_of(phone), domain=HOST)
    return other


def signs_in(monkeypatch, config, browser, peer, **more):
    patch = by(monkeypatch, peer)
    try:
        return sign_in(monkeypatch, config, browser, **more)
    finally:
        patch.__exit__(None, None, None)


def kept():
    """The phone's own entry and session, whatever else was written meanwhile."""
    row, = (each for each in rows(remote_known_devices) if each["road"])
    return row, [each for each in rows(remote_device_sessions) if each["session_id"] == row["session_id"]]


@pytest.mark.parametrize("peer", [None, OTHER])
@pytest.mark.parametrize("session, number", [(True, True), (False, True), (True, False)])
def test_by_another_way_its_cookies_make_a_new_device_and_touch_nothing_of_it(install, monkeypatch, his, peer, session, number):  # noqa: F811
    keep()
    before, brought = kept(), number_of(his)
    comer = copy_of(his, session=session, number=number)
    sent = signs_in(monkeypatch, install, comer, peer, holding=cookie_of(his) if session else None)
    assert sent.headers["Location"].startswith("/new-device/wait?next=")
    assert kept() == before
    waits, = (each for each in rows(remote_known_devices) if each["standing"] == "waiting")
    assert waits["road"] is None and waits["session_id"] is None and waits["browser"] != before[0]["browser"]
    # It waits under a number of its own, and holds no session.
    assert number_of(comer) and number_of(comer) != brought
    assert not comer._client.cookies.get(remote_access.SESSION_COOKIE_NAME) and not is_in(comer)
    assert stands(comer)["state"] == "waiting"
    # The phone is where it was.
    assert comes(monkeypatch, his, ROAD).status_code == 200 and kept() == before


def test_on_its_road_it_signs_in_as_itself(install, monkeypatch, his):  # noqa: F811
    keep()
    before = entry()
    # With the session it holds, and with the number alone after the session ran out.
    for holding in (cookie_of(his), None):
        sent = signs_in(monkeypatch, install, his, ROAD, holding=holding)
        assert sent.headers["Location"] == "/inbox"
        now = entry()
        assert (now["key"], now["road"], now["browser"], now["standing"]) == (before["key"], ROAD, before["browser"], "known")
        assert now["session_id"] != before["session_id"] and len(rows(remote_known_devices)) == 1
        assert comes(monkeypatch, his, ROAD).status_code == 200
        before = now


@pytest.mark.parametrize("standing", ["gone", "seen"])
def test_on_its_road_a_device_that_was_signed_out_waits_as_any_other(install, monkeypatch, his, standing):  # noqa: F811
    keep()
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.update().where(remote_known_devices.c.key == kept()[0]["key"]).values(standing=standing, session_id=None))
        conn.execute(remote_device_sessions.delete())
    sent = signs_in(monkeypatch, install, his, ROAD)
    assert sent.headers["Location"].startswith("/new-device/wait?next=")
    row, = rows(remote_known_devices)
    assert (row["standing"], row["road"], row["session_id"]) == ("waiting", None, None)


def test_who_waits_with_its_number_reads_nothing_about_it_and_ends_nothing(install, monkeypatch, his):  # noqa: F811
    keep()
    # As after a change of address: for an hour its entry is one that a device which gives up would take along.
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.update().where(remote_known_devices.c.key == kept()[0]["key"]).values(waits_until=int(time.time()) + 3600))
    before = everything()
    comer = copy_of(his, session=False)
    for peer in (None, OTHER):
        patch = by(monkeypatch, peer)
        try:
            assert stands(comer)["state"] == "none"
            for path in ("/auth/new-device/leave", "/auth/new-device/passkey/ask"):
                said = comer.post(path, base_url=ORIGIN, headers=csrf_headers(comer, ORIGIN), json={} if "ask" in path else None)
                assert said.status_code == 200 and said.get_json()["state"] == "none", path
        finally:
            patch.__exit__(None, None, None)
        # And under the write lock, for a request that looked before the entry had its road.
        with get_cached_sqlite_engine().begin() as conn:
            device_guard.leave(conn, kept()[0]["binding"], kept()[0]["browser"], peer)
    assert everything() == before
    with get_cached_sqlite_engine().begin() as conn:
        device_guard.leave(conn, before[0][0]["binding"], before[0][0]["browser"], ROAD)
    assert not rows(remote_known_devices)  # On its road it is the device itself that gives up.


def test_its_number_shown_at_the_return_of_a_sign_in_that_began_without_it(install, monkeypatch, his):  # noqa: F811
    """A comer begins as a new device and shows the phone's number only when avibe.bot sends it back."""
    import httpx

    from tests.test_known_devices import SAFARI, TUNNEL, _session_claims

    keep()
    before = everything()
    comer = new_browser()
    start = httpx.URL(comer.get("/auth/login?next=/inbox", base_url=ORIGIN).headers["Location"])
    monkeypatch.setattr(remote_access, "exchange_oauth_code", lambda *_a, **_k: {
        "claims": {"email": "owner@test.invalid", "sub": "owner", "nonce": start.params["nonce"]},
        "session_claims": _session_claims(install, role="owner")})
    comer.set_cookie(DEVICE, number_of(his), domain=HOST)
    comer.set_cookie(remote_access.SESSION_COOKIE_NAME, cookie_of(his), domain=HOST)
    back = comer.get(f"/auth/callback?code=ok&state={start.params['state']}", base_url=ORIGIN, headers={**SAFARI, **TUNNEL})
    assert back.status_code in (302, 400) and back.headers.get("Location", "") != "/inbox"
    assert kept() == (before[0][0], [each for each in before[1] if each["session_id"] == before[0][0]["session_id"]])
    assert not is_in(comer) and comes(monkeypatch, his, ROAD).status_code == 200


def test_a_store_that_does_not_answer_at_the_return_is_an_answer_page_and_enters_nothing(install, monkeypatch, his):  # noqa: F811
    import httpx

    from tests.test_known_devices import SAFARI, TUNNEL, _session_claims

    before = everything()
    comer = new_browser()
    start = httpx.URL(comer.get("/auth/login?next=/inbox", base_url=ORIGIN).headers["Location"])
    monkeypatch.setattr(remote_access, "exchange_oauth_code", lambda *_a, **_k: {
        "claims": {"email": "owner@test.invalid", "sub": "owner", "nonce": start.params["nonce"]},
        "session_claims": _session_claims(install, role="owner")})

    def silent(*_a, **_k):
        raise OperationalError("select", {}, Exception("database is locked"))

    with monkeypatch.context() as patch:
        patch.setattr(device_guard, "counts_on", silent)
        back = comer.get(f"/auth/callback?code=ok&state={start.params['state']}", base_url=ORIGIN, headers={**SAFARI, **TUNNEL})
    assert back.status_code < 500 and back.headers.get("Location", "") != "/inbox"
    assert everything() == before


@pytest.mark.parametrize("peer", [None, OTHER])
def test_a_sign_out_by_another_way_ends_nothing_of_it(install, monkeypatch, his, peer):  # noqa: F811
    keep()
    before = everything()
    comer = copy_of(his)
    patch = by(monkeypatch, peer)
    try:
        for body in ({}, {"account": True}, {"account": True, "goes_on": True, "device_id": "any", "endpoint": "https://push.test/x"}):
            out = comer.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(comer, ORIGIN), json=body)
            assert out.status_code == 200 and out.get_json() == {"ok": True}
            comer.set_cookie(remote_access.SESSION_COOKIE_NAME, cookie_of(his), domain=HOST)
    finally:
        patch.__exit__(None, None, None)
    assert everything() == before and comes(monkeypatch, his, ROAD).status_code == 200
    assert any(remote_access.SESSION_COOKIE_NAME in each for each in out.headers.getlist("Set-Cookie"))  # The comer's copy goes.
    # The write itself asks, under its lock: whoever calls it with this session from another way ends nothing.
    identity = remote_access.parse_session_identity(install, cookie_of(his), allow_revoked=True, road=peer)
    assert remote_access.revoke_browser_session_with_cleanup(identity, logout=True, account=True) == (True, False)
    assert everything() == before and comes(monkeypatch, his, ROAD).status_code == 200


def test_its_own_sign_out_on_its_road_ends_it(install, monkeypatch, his):  # noqa: F811
    keep()
    patch = by(monkeypatch, ROAD)
    try:
        out = his.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(his, ORIGIN), json={})
    finally:
        patch.__exit__(None, None, None)
    assert out.status_code == 200 and out.get_json()["ok"] is True
    row, = rows(remote_known_devices)
    assert (row["standing"], row["session_id"], row["road"]) == ("seen", None, ROAD)


def test_with_the_switch_off_a_sign_out_counts_from_anywhere(install, monkeypatch, his):  # noqa: F811
    keep()
    with get_cached_sqlite_engine().begin() as conn:
        device_guard.turn_off(conn, binding=entry()["binding"], now=int(time.time()), actor="host", actor_subject=None)
    out = his.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(his, ORIGIN), json={})
    assert out.status_code == 200 and entry_or_none() is None


def test_with_the_switch_off_its_number_is_its_number_by_any_way(install, monkeypatch, his):  # noqa: F811
    keep()
    with get_cached_sqlite_engine().begin() as conn:
        device_guard.turn_off(conn, binding=entry()["binding"], now=int(time.time()), actor="host", actor_subject=None)
    before = entry()
    sent = signs_in(monkeypatch, install, his, None)  # By the public name, its session run out: the same device, and no second entry.
    assert sent.headers["Location"] == "/inbox"
    now = entry()
    assert (now["key"], now["browser"], now["road"]) == (before["key"], before["browser"], ROAD) and len(rows(remote_known_devices)) == 1
    with get_cached_sqlite_engine().begin() as conn:
        assert device_guard.counts_on(conn, now["browser"], None) and not device_guard.on_another_road(conn, now["session_id"], None)
        assert known_devices.move(conn, binding=now["binding"], key=now["key"], from_browser=now["browser"], to_browser="elsewhere",
                                  now=int(time.time()), road=None) is True


def entry_or_none():
    return next((each for each in rows(remote_known_devices) if each["session_id"]), None)


# ── The same under the write lock, for a request that looked before the entry had its road ──────────────────────────


def asked(install, **more):  # noqa: F811
    row = kept()[0]
    return dict(binding=row["binding"], subject=row["subject"], now=int(time.time()), **more)


@pytest.mark.parametrize("road, admitted", [(ROAD, True), (None, False), (OTHER, False)])
def test_the_sign_in_admits_it_only_on_its_road(install, monkeypatch, his, road, admitted):  # noqa: F811
    keep()
    row = kept()[0]
    with get_cached_sqlite_engine().connect() as conn:
        by_number = device_guard.admits(conn, **asked(install, browser=row["browser"], replaces=None, road=road))
        by_session = device_guard.admits(conn, **asked(install, browser=None, replaces=row["session_id"], road=road))
        assert (by_number, by_session) == (admitted, admitted)
        assert device_guard.counts_on(conn, row["browser"], road) is admitted
        assert device_guard.counts_on(conn, "nobody's number", road) is True


def test_nothing_is_written_under_its_number_by_another_way(install, monkeypatch, his):  # noqa: F811
    keep()
    before, number, now = everything(), number_of(his), int(time.time())
    identity = dict(browser_session_id="sid-of-a-comer", sub="owner", email="owner@test.invalid", auth_time=now, exp=now + DAY)
    for road in (None, OTHER):
        with pytest.raises(device_registry.SessionNotRegistered):
            device_registry.record_session(
                remote_access.device_binding(install), identity, "owner", dict(kind="browser", display_name="Safari"),
                now=now, expires_at=now + DAY, fresh=True, browser=number, notify_epoch="epoch", road=road)
        with get_cached_sqlite_engine().begin() as conn:
            row = kept()[0]
            with pytest.raises(LookupError):
                device_guard.knock(conn, binding=row["binding"], identity=identity, browser=row["browser"],
                                   device=dict(kind="browser", display_name="Safari", device_id="x"),
                                   origin=known_devices.Origin(), epoch=None, now=now, road=road)
    assert everything() == before


def test_a_session_from_before_devices_were_remembered_takes_nothing_under_its_number(install, monkeypatch, his):  # noqa: F811
    keep()
    mine, now = kept()[0], int(time.time())
    with get_cached_sqlite_engine().begin() as conn:
        # Another session of the account that nothing was written down about yet.
        session = dict(conn.execute(select(remote_device_sessions).where(remote_device_sessions.c.session_id == mine["session_id"])).mappings().one())
        conn.execute(remote_device_sessions.insert().values({**session, "session_id": "sid-unwritten", "device_id": "another"}))
    before = everything()
    for road in (None, OTHER):
        with get_cached_sqlite_engine().begin() as conn:
            assert not known_devices.recorded(conn, "sid-unwritten")
            known_devices.take_over(conn, binding=mine["binding"], subject="owner", session_id="sid-unwritten",
                                    browser=mine["browser"], now=now, road=road)
    assert everything() == before


def test_the_session_a_sign_in_replaces_is_asked_again_under_the_lock(install, monkeypatch, his):  # noqa: F811
    """A comer with a confirmed device of his own, who proved the phone's session a moment before it had its road."""
    second = new_browser()
    sign_in(monkeypatch, install, second)
    waits, = (each for each in rows(remote_known_devices) if each["standing"] == "waiting")
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.update().where(remote_known_devices.c.key == waits["key"]).values(standing="known", waits_until=None))
    keep()
    before, now = kept(), int(time.time())
    identity = dict(browser_session_id="sid-of-a-comer", sub="owner", email="owner@test.invalid", auth_time=now, exp=now + DAY)
    for road in (None, OTHER):
        device_registry.record_session(
            remote_access.device_binding(install), {**identity, "browser_session_id": f"sid-{road}"}, "owner",
            dict(kind="browser", display_name="Safari"), now=now, expires_at=now + DAY, fresh=True, browser=number_of(second),
            notify_epoch="epoch", road=road, previous={"sid": before[0]["session_id"], "cap": now + DAY})
        assert kept() == before
    assert comes(monkeypatch, his, ROAD).status_code == 200


def test_a_pass_moves_it_only_on_its_road_and_nobody_onto_its_number(install, monkeypatch, his):  # noqa: F811
    keep()
    mine, now = kept()[0], int(time.time())
    moved = dict(binding=mine["binding"], key=mine["key"], from_browser=mine["browser"], to_browser="a-new-cookie", now=now)
    with get_cached_sqlite_engine().begin() as conn:
        assert known_devices.move(conn, **moved, road=None) is False and known_devices.move(conn, **moved, road=OTHER) is False
    assert kept()[0] == mine
    # Another device's pass never lands on its number, whether it is signed in at the moment or not.
    second = new_browser()
    sign_in(monkeypatch, install, second)
    waits, = (each for each in rows(remote_known_devices) if each["standing"] == "waiting")
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.update().where(remote_known_devices.c.key == waits["key"]).values(standing="known", waits_until=None))
        conn.execute(remote_device_sessions.delete().where(remote_device_sessions.c.session_id == mine["session_id"]))
        onto = dict(binding=waits["binding"], key=waits["key"], from_browser=waits["browser"], to_browser=mine["browser"], now=now)
        assert known_devices.move(conn, **onto, road=None) is False and known_devices.move(conn, **onto, road=OTHER) is False
        assert conn.execute(select(remote_known_devices).where(remote_known_devices.c.key == mine["key"])).mappings().one() == mine
    with get_cached_sqlite_engine().begin() as conn:
        assert known_devices.move(conn, **moved, road=ROAD) is True
    assert kept()[0]["browser"] == "a-new-cookie" and kept()[0]["road"] == ROAD


def test_an_app_that_says_which_device_it_is_takes_nothing_from_one_with_a_road(install, monkeypatch, his):  # noqa: F811
    """The Desktop app's earlier runs are carried on into its newest entry. One with a road of its own is left alone."""
    keep()
    mine, now = kept()[0], int(time.time())
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.update().where(remote_known_devices.c.key == mine["key"]).values(kind="desktop_app"))
        conn.execute(remote_known_devices.insert().values({
            **mine, "key": "e" * 32, "kind": "desktop_app", "browser": "a-later-run", "session_id": "sid-later", "road": None,
            "recorded": 1, "link_hash": None}))
        assert known_devices.continues(conn, "sid-later", now) is None  # Nothing earlier that it may take up: a new device.
        # With an earlier run of the same app that it does take up, the one with a road is still none of them.
        session = dict(conn.execute(select(remote_device_sessions).where(remote_device_sessions.c.session_id == mine["session_id"])).mappings().one())
        conn.execute(remote_device_sessions.update().where(remote_device_sessions.c.session_id == mine["session_id"]).values(kind="desktop_app"))
        for sid in ("sid-later", "sid-early"):
            conn.execute(remote_device_sessions.insert().values({**session, "session_id": sid, "kind": "desktop_app"}))
        conn.execute(remote_known_devices.insert().values({
            **mine, "key": "d" * 32, "kind": "desktop_app", "browser": "an-early-run", "session_id": "sid-early", "road": None,
            "recorded": 1, "link_hash": None}))
        ended = known_devices.continues(conn, "sid-later", now)
        assert [run["session_id"] for run in ended] == ["sid-early"]
    earlier = kept()[0]
    assert {**earlier, "kind": mine["kind"]} == mine and {each["key"] for each in rows(remote_known_devices)} == {mine["key"], "e" * 32}


def test_the_readers_of_a_cookie_say_by_which_way_it_came(install, monkeypatch, his):  # noqa: F811
    keep()
    cookie = cookie_of(his)
    for read in (remote_access.parse_session_cookie, remote_access.validate_session_cookie, remote_access.cloud_token_for_request):
        with pytest.raises(TypeError):
            read(install, cookie)
    assert remote_access.validate_session_cookie(install, cookie, road=ROAD) is True
    assert remote_access.validate_session_cookie(install, cookie, road=None) is False
    assert remote_access.parse_session_cookie(install, cookie, road=OTHER) is None
