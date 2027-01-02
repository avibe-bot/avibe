"""A device that signs in for the first time: recorded at home, told once, and ended by the link in its mail."""

import json
import threading
import time

import httpx
import pytest
from sqlalchemy import select

from storage import known_devices
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from core.mobile_health_contract import ChannelRegistryUnavailable
from storage.models import (device_activity_events, remote_device_push_links, remote_device_sessions, remote_known_devices, remote_new_device_mails,
                            state_meta)
from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX
from tests.test_instance_device_registry import ORIGIN, client, install, listing, login, report, sign_out  # noqa: F401 - install is a fixture
from tests.test_remote_access_vibe_cloud import _session_claims
from tests.ui_server_test_helpers import csrf_headers
from vibe import new_device_notices, remote_access, ui_server

DAY = 86400
TUNNEL = {"CF-Connecting-IP": "203.0.113.24", "CF-IPCountry": "CN", "CF-Ray": "1"}
SAFARI = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 26_1 like Mac OS X) AppleWebKit/605.1.15 Version/26.1 Mobile Safari/604.1"}


@pytest.fixture(autouse=True)
def fresh(install):  # noqa: F811
    install.remote_access.vibe_cloud.instance_secret = "device-secret"
    install.save()
    with ui_server._auth_ratelimit_lock:
        ui_server._auth_ratelimit.clear()
    ui_server._remembered_sessions.clear()


def lapse(browser):
    """The sign-in ran out: the browser drops its session cookie and keeps the one it is known by."""
    browser.set_cookie(remote_access.SESSION_COOKIE_NAME, "", domain="alex.avibe.bot")


def sign_in(monkeypatch, config, browser, subject="owner", *, headers=TUNNEL, role="owner", holding=None, carry="", status=302, claims=None):
    """The whole way through /auth/login and /auth/callback; only avibe.bot's answer is made up.

    ``holding``: a session this browser got in another tab meanwhile, and proves at the callback."""
    lapse(browser)
    start = httpx.URL(browser.get("/auth/login?next=/inbox" + carry, base_url=ORIGIN).headers["Location"])
    monkeypatch.setattr(remote_access, "exchange_oauth_code", lambda *_a, **_k: {
        "claims": {"email": f"{subject}@test.invalid", "sub": subject, "nonce": start.params["nonce"], **(claims or {})},
        "session_claims": _session_claims(config, role=role)})
    if holding:
        browser.set_cookie(remote_access.SESSION_COOKIE_NAME, holding, domain="alex.avibe.bot")
    answer = browser.get(f"/auth/callback?code=ok&state={start.params['state']}", base_url=ORIGIN, headers={**SAFARI, **headers})
    assert answer.status_code == status, answer.status_code
    return answer


def rows(table):
    with get_cached_sqlite_engine().connect() as conn:
        return [dict(row) for row in conn.execute(select(table)).mappings()]


def kinds():
    return [row["kind"] for row in rows(device_activity_events)]


def new_browser():
    return ui_server.app.test_client()


def ask(browser, path, token):
    answer = browser.post(path, base_url=ORIGIN, headers=csrf_headers(browser, ORIGIN), json={"token": token})
    assert answer.status_code == 200, answer.get_data(as_text=True)
    return answer.get_json()


def owed():
    row, = rows(remote_new_device_mails)
    return row


def test_a_first_sign_in_is_recorded_and_told_once(install, monkeypatch):
    browser = new_browser()
    sign_in(monkeypatch, install, browser)
    device, = rows(remote_known_devices)
    assert (device["display_name"], device["ip"], device["country"], device["via"]) == ("Safari · iOS", "203.0.113.24", "CN", "tunnel")
    first = owed()
    assert first["token"] not in json.dumps(device), "home keeps only the hash of the link once the mail is out"
    shown = next(row for row in listing(browser)["mine"] if row["current"])
    assert shown["first_seen"] == {"at": device["first_at"], "ip": "203.0.113.24", "country": "CN", "via": "tunnel"}
    sign_in(monkeypatch, install, browser)
    assert len(rows(remote_known_devices)) == 1 and owed()["id"] == first["id"]
    assert kinds() == ["firstSignedIn", "signedIn"]
    sign_in(monkeypatch, install, new_browser())
    assert len(rows(remote_new_device_mails)) == 2, "a private window is a device of its own"
    sign_in(monkeypatch, install, browser, "member", role="member")
    assert len(rows(remote_new_device_mails)) == 3, "one browser is a device of its own for each account"


@pytest.mark.parametrize("headers,expected", [
    ({}, (None, None, None)),
    ({"CF-Connecting-IP": "203.0.113.24", "CF-IPCountry": "XX"}, ("203.0.113.24", None, "tunnel")),
    ({"CF-Connecting-IP": "2001:db8::1", "CF-IPCountry": "T1"}, ("2001:db8::1", None, "tunnel")),
    ({"CF-Connecting-IP": "<b>evil</b>", "CF-IPCountry": "CN"}, (None, None, None)),
])
def test_nothing_is_guessed_about_the_origin(install, monkeypatch, headers, expected):
    sign_in(monkeypatch, install, new_browser(), headers=headers)
    device, = rows(remote_known_devices)
    assert (device["ip"], device["country"], device["via"]) == expected


def test_an_expired_sign_in_stays_known_and_a_long_absence_does_not(install, monkeypatch):
    browser = new_browser()
    sign_in(monkeypatch, install, browser)
    device, = rows(remote_known_devices)
    for away, comings in ((399 * DAY, 1), (400 * DAY, 2)):
        with get_cached_sqlite_engine().begin() as conn:
            conn.execute(remote_device_sessions.delete())
            conn.execute(remote_known_devices.update().values(last_seen=int(time.time()) - away))
        sign_in(monkeypatch, install, browser)
        assert kinds().count("firstSignedIn") == comings
    assert rows(remote_known_devices)[0]["key"] != device["key"]


def test_a_device_from_before_is_taken_over_without_a_word(install, monkeypatch):
    # As an older version left it: a live session, and nothing remembered about its device.
    old = ui_server.app.test_client()
    old.set_cookie(remote_access.SESSION_COOKIE_NAME, login(install, "owner", "owner"), domain="alex.avibe.bot")
    assert not rows(remote_known_devices)
    answer = old.get("/api/devices", base_url=ORIGIN)
    assert answer.status_code == 200 and ui_server.REMOTE_OAUTH_DEVICE_COOKIE_NAME in answer.headers.get("set-cookie", "")
    device, = rows(remote_known_devices)
    assert device["recorded"] == 0 and "first_seen" not in next(r for r in answer.get_json()["mine"] if r["current"])
    sign_in(monkeypatch, install, old)
    assert len(rows(remote_known_devices)) == 1 and not rows(remote_new_device_mails)
    assert "firstSignedIn" not in kinds()


def test_an_old_device_that_signs_in_again_before_anything_else_is_not_new(install, monkeypatch):
    # The callback itself is the first request that carries the old session.
    sign_in(monkeypatch, install, new_browser(), holding=login(install, "owner", "owner"))
    assert not rows(remote_new_device_mails) and rows(remote_known_devices)[0]["recorded"] == 0


def test_signed_out_by_himself_it_was_here_signed_out_by_the_owner_it_is_new(install, monkeypatch):
    owner, other = new_browser(), new_browser()
    sign_in(monkeypatch, install, owner)
    sign_in(monkeypatch, install, other)
    assert other.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(other, ORIGIN), json={}).status_code == 200
    sign_in(monkeypatch, install, other)
    assert kinds().count("firstSignedIn") == 2
    target = next(row["id"] for row in listing(owner)["mine"] if not row["current"] and row["kind"] != "host")
    assert sign_out(owner, target + "/sign-out").status_code == 200
    assert len(rows(remote_new_device_mails)) == 1, "nobody is told that a device can open this Avibe when it no longer can"
    sign_in(monkeypatch, install, other)
    assert kinds().count("firstSignedIn") == 3


def test_the_link_ends_exactly_that_device_and_only_when_pressed(install, monkeypatch):
    stranger, bystander, reader = new_browser(), new_browser(), new_browser()
    sign_in(monkeypatch, install, bystander)
    sign_in(monkeypatch, install, stranger)
    tokens = {row["device_key"]: row["token"] for row in rows(remote_new_device_mails)}
    current = next(row["id"] for row in listing(stranger)["mine"] if row["current"])
    key = next(row["key"] for row in rows(remote_known_devices) if row["device_id"] == current)
    for _ in range(3):  # Mail scanners open links.
        looked = ask(reader, "/auth/new-device", tokens[key])
        assert looked["state"] == "ask" and looked["device"]["account"] == "owner@test.invalid"
    assert listing(stranger)
    assert ask(reader, "/auth/new-device/end", tokens[key])["state"] == "done"
    assert stranger.get("/api/devices", base_url=ORIGIN).status_code in (401, 403)
    assert listing(bystander)
    assert ask(reader, "/auth/new-device/end", tokens[key])["state"] == "used"
    ended = next(row for row in rows(device_activity_events) if row["kind"] == "signedOut")
    assert ended["actor_id"] == "link" and json.loads(ended["detail"])["name"] == "Safari · iOS"
    # It comes again: a new device, a new link; the old one stays spent.
    sign_in(monkeypatch, install, stranger)
    assert kinds().count("firstSignedIn") == 3
    assert ask(reader, "/auth/new-device/end", tokens[key]) == {"state": "gone", "device": None}
    assert listing(stranger)


def test_an_old_session_never_waits_for_the_store(install, monkeypatch):
    browser = new_browser()
    browser.set_cookie(remote_access.SESSION_COOKIE_NAME, login(install, "owner", "owner"), domain="alex.avibe.bot")
    with get_cached_sqlite_engine().connect() as other:
        other.exec_driver_sql("BEGIN IMMEDIATE")
        began = time.monotonic()
        assert browser.get("/api/devices", base_url=ORIGIN).status_code == 200
        assert time.monotonic() - began < 2 and not rows(remote_known_devices)
    assert browser.get("/api/devices", base_url=ORIGIN).status_code == 200 and len(rows(remote_known_devices)) == 1


@pytest.mark.parametrize("path", ["one", "others"])
def test_what_is_signed_out_after_its_sign_in_ran_out_is_forgotten_too(install, monkeypatch, path):
    """The list still shows a device that only gets notifications. Another account's, and the one that asks, stay known."""
    owner, phone, guest = new_browser(), new_browser(), new_browser()
    sign_in(monkeypatch, install, owner)
    sign_in(monkeypatch, install, guest, "member", role="editor")
    sign_in(monkeypatch, install, phone)
    assert phone.post("/api/web-push/subscriptions", base_url=ORIGIN, headers=csrf_headers(phone, ORIGIN), json={
        "subscription": {"endpoint": "https://example.invalid/phone", "keys": {"auth": "a", "p256dh": "p"}}, "device_id": "phone"}).status_code == 200
    with get_cached_sqlite_engine().begin() as conn:
        held = conn.scalar(select(remote_device_push_links.c.device_id))
        conn.execute(remote_device_sessions.delete().where(remote_device_sessions.c.device_id == held))
    entry, = [row for row in listing(owner)["mine"] if row["push_only"]]
    assert sign_out(owner, entry["id"] + "/sign-out" if path == "one" else "sign-out-others").status_code == 200
    assert sorted(row["standing"] for row in rows(remote_known_devices)) == ["gone", "seen", "seen"]
    for browser, subject, role in ((owner, "owner", "owner"), (guest, "member", "editor")):
        sign_in(monkeypatch, install, browser, subject, role=role)
    assert kinds().count("firstSignedIn") == 3
    sign_in(monkeypatch, install, phone)
    assert kinds().count("firstSignedIn") == 4


def test_the_link_ends_a_device_that_the_list_files_under_another_id_by_now(install, monkeypatch):
    app = new_browser()
    sign_in(monkeypatch, install, app)
    assert report(app, "installation-1").status_code == 200  # As an app does right after its sign-in; push does the same.
    token = owed()["token"]
    assert ask(new_browser(), "/auth/new-device", token)["device"]["name"] == "Work device"
    assert ask(new_browser(), "/auth/new-device/end", token)["state"] == "done"
    assert app.get("/api/devices", base_url=ORIGIN).status_code in (401, 403) and not rows(remote_device_sessions)


DESKTOP = {"User-Agent": "AvibeDesktop/3.2.14"}


def desktop_run(monkeypatch, install, installation):
    """One run of a Desktop app that keeps nothing of its sign-in, up to the page that says which computer this is."""
    app = new_browser()
    sign_in(monkeypatch, install, app, headers={**TUNNEL, **DESKTOP})
    assert report(app, installation, kind="desktop_app", display_name="Work Mac", app_version="3.2.14", system_version="macOS 26").status_code == 200
    return app


def test_a_desktop_app_that_forgets_its_cookie_is_told_about_once(install, monkeypatch):
    first = desktop_run(monkeypatch, install, "installation-1")
    told, written = owed(), rows(remote_known_devices)[0]
    assert told["next_at"] == told["created_at"], "whoever calls himself a Desktop app gains no time where none was here"
    again = desktop_run(monkeypatch, install, "installation-1")
    device, = rows(remote_known_devices)
    assert owed()["id"] == told["id"] and owed()["device_key"] == device["key"]
    assert (device["first_at"], device["link_hash"]) == (written["first_at"], written["link_hash"])
    assert kinds().count("firstSignedIn") == 1 and kinds().count("signedIn") == 1
    # Another computer is another device, and so is this one once it was signed out.
    desktop_run(monkeypatch, install, "installation-2")
    assert sorted(row["next_at"] - row["created_at"] for row in rows(remote_new_device_mails)) == [0, 25], "time to say which computer it is"
    assert len(rows(remote_new_device_mails)) == 2 and kinds().count("firstSignedIn") == 2
    assert ask(new_browser(), "/auth/new-device/end", told["token"])["state"] == "done"
    for each in (first, again):
        assert each.get("/api/devices", base_url=ORIGIN).status_code in (401, 403)
    desktop_run(monkeypatch, install, "installation-1")
    assert kinds().count("firstSignedIn") == 3


def session_of(browser):
    return browser._client.cookies.get(remote_access.SESSION_COOKIE_NAME, domain="alex.avibe.bot")


def shown_with(session, known_by):
    """A request with this session and the private cookie of another browser."""
    mixed = new_browser()
    for name, value in ((remote_access.SESSION_COOKIE_NAME, session), (ui_server.REMOTE_OAUTH_DEVICE_COOKIE_NAME, known_by)):
        mixed.set_cookie(name, value, domain="alex.avibe.bot")
    return mixed.get("/api/devices", base_url=ORIGIN).status_code


def test_an_installation_somebody_made_up_hides_no_sign_in(install, monkeypatch):
    first, second = new_browser(), new_browser()
    sign_in(monkeypatch, install, first, headers={**TUNNEL, **DESKTOP})
    assert report(first, "made-up", kind="iphone_app").status_code == 200
    sign_in(monkeypatch, install, second, headers={**TUNNEL, **DESKTOP})
    assert report(second, "made-up", kind="desktop_app").status_code == 200
    assert sign_out(second, "sign-out-others").status_code == 200
    device, = [row for row in rows(remote_known_devices) if row["standing"] == "seen"]
    assert owed()["device_key"] == device["key"] and device["recorded"] == 1, "whoever stays in is told about"


@pytest.mark.parametrize("way", ["mixed cookies", "a run of the Desktop app"])
def test_no_session_goes_on_without_its_device(install, monkeypatch, way):
    if way == "mixed cookies":
        one, two = new_browser(), new_browser()
        sign_in(monkeypatch, install, one)
        sign_in(monkeypatch, install, two)
        left = session_of(two)
        sign_in(monkeypatch, install, two, holding=session_of(one))
    else:
        left = session_of(desktop_run(monkeypatch, install, "installation-1"))
        desktop_run(monkeypatch, install, "installation-1")
    before = {row["key"] for row in rows(remote_known_devices)}
    ui_server._remembered_sessions.clear()
    assert shown_with(left, "a-browser-nobody-saw") in (401, 403)
    assert {row["key"] for row in rows(remote_known_devices)} == before
    held = {row["session_id"] for row in rows(remote_known_devices)}
    assert {row["session_id"] for row in rows(remote_device_sessions)} <= held


def test_a_session_of_this_version_never_makes_another_browser_known(install, monkeypatch):
    """Even one that lost its device: only a session from before devices were remembered is taken over."""
    browser = new_browser()
    sign_in(monkeypatch, install, browser)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.delete())
    assert shown_with(session_of(browser), "a-browser-nobody-saw") == 200 and not rows(remote_known_devices)


def test_a_desktop_app_that_was_here_before_the_update_is_told_about_never(install, monkeypatch):
    desktop_run(monkeypatch, install, "installation-1")
    with get_cached_sqlite_engine().begin() as conn:  # As an older version leaves it: a session, and nothing remembered.
        for table in (remote_known_devices, remote_new_device_mails, device_activity_events):
            conn.execute(table.delete())
    desktop_run(monkeypatch, install, "installation-1")
    device, = rows(remote_known_devices)
    assert not rows(remote_new_device_mails) and kinds() == ["signedIn"] and (device["standing"], device["recorded"]) == ("seen", 0)


def copy_of(browser):
    """What somebody keeps who saved this browser's session before it went on."""
    kept = new_browser()
    kept.set_cookie(remote_access.SESSION_COOKIE_NAME, browser._client.cookies.get(remote_access.SESSION_COOKIE_NAME, domain="alex.avibe.bot"),
                    domain="alex.avibe.bot")
    return kept


def test_one_browser_holds_one_session_so_the_link_leaves_none_behind(install, monkeypatch):
    stranger = new_browser()
    sign_in(monkeypatch, install, stranger)
    kept = copy_of(stranger)
    assert listing(kept)
    sign_in(monkeypatch, install, stranger)  # Its session cookie dropped, the one it is known by kept.
    assert len(rows(remote_device_sessions)) == 1 and kept.get("/api/devices", base_url=ORIGIN).status_code in (401, 403)
    assert ask(new_browser(), "/auth/new-device/end", owed()["token"])["state"] == "done"
    for each in (kept, stranger):
        assert each.get("/api/devices", base_url=ORIGIN).status_code in (401, 403)
    device, = rows(remote_known_devices)
    assert device["standing"] == "gone"


def test_what_the_owner_signed_out_is_not_brought_back_by_an_older_version(install, monkeypatch):
    owner, other = new_browser(), new_browser()
    sign_in(monkeypatch, install, owner)
    sign_in(monkeypatch, install, other)
    target = next(row["id"] for row in listing(owner)["mine"] if not row["current"] and row["kind"] != "host")
    assert sign_out(owner, target + "/sign-out").status_code == 200
    # The older version lets it in and writes no device; then this version is back.
    other.set_cookie(remote_access.SESSION_COOKIE_NAME, login(install, "owner", "owner"), domain="alex.avibe.bot")
    assert listing(other)
    assert sorted(row["standing"] for row in rows(remote_known_devices)) == ["gone", "seen"]
    # And the other way round: signed out under the older version, which leaves only its tombstone.
    sid = next(row["session_id"] for row in rows(remote_known_devices) if row["session_id"])
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_device_sessions.delete().where(remote_device_sessions.c.session_id == sid))
        conn.execute(state_meta.insert().values(key=REVOKED_BROWSER_SESSION_KEY_PREFIX + sid, value_json=str(int(time.time()) + DAY), updated_at="0"))
    sign_in(monkeypatch, install, owner)
    assert kinds().count("firstSignedIn") == 3


@pytest.mark.parametrize("headers", [{"X-Avibe-Background-Push": "1"}, {}])
def test_an_old_device_gets_its_cookie_with_the_answer_that_takes_it_over(install, headers):
    old = new_browser()
    old.set_cookie(remote_access.SESSION_COOKIE_NAME, login(install, "owner", "owner"), domain="alex.avibe.bot")
    answer = old.get("/api/inbox", base_url=ORIGIN, headers=headers)
    assert len(rows(remote_known_devices)) == 1 and ui_server.REMOTE_OAUTH_DEVICE_COOKIE_NAME in answer.headers.get("set-cookie", "")


def test_behind_a_proxy_of_his_own_nobody_writes_his_own_origin(install, monkeypatch):
    monkeypatch.setenv(ui_server.TRUSTED_PROXY_IPS_ENV, "127.0.0.1")
    sign_in(monkeypatch, install, new_browser(), headers={**TUNNEL, "X-Forwarded-For": "198.51.100.9", "X-Forwarded-Host": "alex.avibe.bot", "X-Forwarded-Proto": "https"})
    device, = rows(remote_known_devices)
    assert (device["ip"], device["country"], device["via"]) == ("198.51.100.9", None, None)


def test_a_busy_store_spends_no_link(install, monkeypatch):
    browser = new_browser()
    sign_in(monkeypatch, install, browser)
    token = owed()["token"]
    with monkeypatch.context() as busy:
        busy.setattr("storage.device_registry.sign_out", lambda *_a, **_k: (_ for _ in ()).throw(ChannelRegistryUnavailable()))
        guest = new_browser()
        assert guest.post("/auth/new-device/end", base_url=ORIGIN, headers=csrf_headers(guest, ORIGIN), json={"token": token}).status_code == 503
    assert ask(new_browser(), "/auth/new-device/end", token)["state"] == "done"


def test_a_link_says_nothing_to_whoever_guesses_and_ends_after_seven_days(install, monkeypatch):
    browser = new_browser()
    sign_in(monkeypatch, install, browser)
    token = owed()["token"]
    for guess in ("x" * 43, "", "../" * 9, None):
        assert ask(new_browser(), "/auth/new-device", guess) == {"state": "gone", "device": None}
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.update().values(link_until=int(time.time())))
    assert ask(new_browser(), "/auth/new-device/end", token)["state"] == "expired"
    assert listing(browser)


def test_the_owner_reads_whose_device_it_was(install, monkeypatch):
    from core.handlers import mobile_health

    his, guest = new_browser(), new_browser()
    sign_in(monkeypatch, install, his)
    sign_in(monkeypatch, install, guest, "member", role="editor")
    tokens = [row["token"] for row in rows(remote_new_device_mails)]
    said = lambda: [ask(new_browser(), "/auth/new-device", token)["device"]["other"] for token in tokens]  # noqa: E731
    assert said() == [False, False], "nobody named the owner yet"
    for owner in ({"owner_subject": "owner", "owner": ""}, {"owner_subject": None, "owner": "owner@test.invalid"}):
        monkeypatch.setattr(mobile_health, "remembered_owner", lambda _config, owner=owner: (owner, 0))
        assert said() == [False, True]


def test_the_link_needs_the_page_of_this_avibe(install, monkeypatch):
    browser = new_browser()
    sign_in(monkeypatch, install, browser)
    foreign = new_browser().post("/auth/new-device/end", base_url=ORIGIN, headers={"Origin": "https://evil.example"}, json={"token": owed()["token"]})
    assert foreign.status_code == 403 and listing(browser)


def run_notices(monkeypatch, *answers):
    calls, rung = [], []
    left = list(answers)
    monkeypatch.setattr("vibe.account_session_revoke.post_once", lambda _credentials, suffix, body, _read: calls.append((suffix, body)) or left.pop(0))
    monkeypatch.setattr("core.web_push_notifications.push_new_device", lambda *words: rung.append(words[:2]) or True)
    return calls, rung


def due_now():
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_new_device_mails.update().values(next_at=0))


def test_the_mail_says_what_home_wrote_down_and_is_tried_until_it_is_taken(install, monkeypatch):
    calls, rung = run_notices(monkeypatch, None, (404, None), (503, None), (429, "7200"), (204, None))
    sign_in(monkeypatch, install, new_browser())
    device, first = rows(remote_known_devices)[0], owed()
    for attempt in range(5):
        due_now()
        new_device_notices.run_once(lambda: install)
        if attempt == 3:
            assert owed()["next_at"] >= time.time() + 7000
    assert not rows(remote_new_device_mails)
    assert len(rung) == 1, "one notice, however often the mail is tried"
    clock = time.strftime("%H:%M", time.localtime(device["first_at"]))
    for country, language, line in (("CN", "zh", f"Safari · iOS，中国，{clock}"), ("US", "en", f"Safari · iOS, United States, {clock}"),
                                    (None, "zh", f"Safari · iOS，{clock}"), ("ZZ9", "en", f"Safari · iOS, {clock}")):
        new_device_notices._ring({**device, "country": country}, "signed_in", language)
        assert rung[-1][1] == line
    suffix, body = calls[0]
    assert suffix == "/new-device" and all(call == calls[0] for call in calls)
    assert set(body) == {"id", "kind", "locale", "token", "device", "account", "at", "utc_offset_minutes", "country", "ip", "seen"}
    assert (body["id"], body["token"], body["at"], body["ip"], body["country"], body["seen"]) == (
        first["id"], first["token"], device["first_at"], "203.0.113.24", "CN", "tunnel")


def test_a_refused_mail_is_not_repeated_and_an_old_one_is_let_go(install, monkeypatch):
    calls, _ = run_notices(monkeypatch, (400, None))
    sign_in(monkeypatch, install, new_browser())
    new_device_notices.run_once(lambda: install)
    assert len(calls) == 1 and not rows(remote_new_device_mails)
    sign_in(monkeypatch, install, new_browser())
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_new_device_mails.update().values(created_at=int(time.time()) - 2 * DAY - 1))
    new_device_notices.run_once(lambda: install)
    assert len(calls) == 1 and not rows(remote_new_device_mails)


def test_a_sign_in_does_not_wait_for_mail_or_notice(install, monkeypatch):
    def never(*_a, **_k):
        raise AssertionError("a sign-in asks nobody")

    monkeypatch.setattr("vibe.account_session_revoke.post_once", never)
    monkeypatch.setattr("core.web_push_notifications.push_new_device", never)
    sign_in(monkeypatch, install, new_browser())


def test_two_sign_ins_of_one_browser_at_the_same_moment_leave_one_device(install, monkeypatch):
    """The index does not keep it unique: whoever writes looks first, under the write lock."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from storage import device_registry

    start, now = Barrier(2), int(time.time())

    def arrives(sid):
        start.wait(5)
        return device_registry.record_session(
            remote_access.device_binding(install), dict(browser_session_id=sid, sub="owner", email="owner@test.invalid", auth_time=now, exp=now + DAY), "owner",
            dict(kind="browser", display_name="Safari"), now=now, expires_at=now + DAY, fresh=True, browser="one-browser", notify_epoch="epoch")

    with ThreadPoolExecutor(2) as two:
        list(two.map(arrives, ("sid-1", "sid-2")))
    device, = rows(remote_known_devices)
    session, = rows(remote_device_sessions)
    assert device["session_id"] == session["session_id"] and len(rows(remote_new_device_mails)) == 1


def test_no_session_without_its_device(install, monkeypatch):
    """The record is part of the sign-in: where it cannot be written, nobody gets in unseen."""
    monkeypatch.setattr(known_devices, "arrive", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("no store")))
    browser = new_browser()
    start = httpx.URL(browser.get("/auth/login", base_url=ORIGIN).headers["Location"])
    monkeypatch.setattr(remote_access, "exchange_oauth_code", lambda *_a, **_k: {
        "claims": {"email": "owner@test.invalid", "sub": "owner", "nonce": start.params["nonce"]}, "session_claims": _session_claims(install)})
    answer = browser.get(f"/auth/callback?code=ok&state={start.params['state']}", base_url=ORIGIN)
    assert answer.status_code >= 400 and not rows(remote_device_sessions)


def test_every_walk_over_the_devices_is_bounded_by_an_index(install):
    ensure_sqlite_state()
    with get_cached_sqlite_engine().connect() as conn:
        for sql in ("SELECT key FROM remote_known_devices WHERE session_id = 'x'",
                    "SELECT key FROM remote_known_devices WHERE binding='b' AND device_id='x' AND standing != 'gone'",
                    "SELECT * FROM remote_known_devices WHERE binding='b' AND subject='s' AND browser='x'",
                    "SELECT * FROM remote_known_devices WHERE link_hash='x' AND binding='b'",
                    "SELECT key FROM remote_known_devices WHERE last_seen <= 1 ORDER BY last_seen LIMIT 32",
                    "SELECT key FROM remote_known_devices WHERE standing='gone' AND last_seen <= 1 AND (link_until IS NULL OR link_until <= 1) ORDER BY last_seen LIMIT 32",
                    "SELECT min(next_at) FROM remote_new_device_mails"):
            plan = " ".join(row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql))
            assert "SEARCH" in plan and "TEMP B-TREE" not in plan, (sql, plan)
            assert "standing=" not in sql or "ix_rkd_ended" in plan, plan


def test_the_migration_runs_over_tables_that_an_early_start_already_made(tmp_path):
    from importlib import import_module

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from storage.models import metadata

    step = import_module("storage.alembic.versions.20261231_0165_known_devices")
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'early.sqlite'}")
    with engine.begin() as conn:
        for table in (remote_known_devices, remote_new_device_mails, device_activity_events):
            metadata.create_all(conn, tables=[table])
        made = {index["name"] for name in ("remote_known_devices", "remote_new_device_mails") for index in sa.inspect(conn).get_indexes(name)}
        with Operations.context(MigrationContext.configure(conn)):
            step.upgrade()
            step.downgrade()
            conn.execute(sa.text("ALTER TABLE device_activity_events ADD COLUMN detail TEXT"))
            step.upgrade()
        assert {index["name"] for name in ("remote_known_devices", "remote_new_device_mails") for index in sa.inspect(conn).get_indexes(name)} == made


@pytest.mark.parametrize("switch", ["off", "on"])
def test_signing_out_in_the_page_ends_this_browsers_sign_in_at_avibe_bot_too(install, monkeypatch, switch):
    """Who opens this browser next is not in with one press. An app that retires its own session here ends nothing but that."""
    from storage.models import remote_account_revocations as asked_to_end

    account = ["a"]
    monkeypatch.setattr("vibe.account_session_revoke.verified_reference", lambda _claims: f"asr1_{account[0] * 43}")
    browser = new_browser()

    def out(headers=None, **body):
        said = browser.post("/auth/logout", base_url=ORIGIN, headers={**csrf_headers(browser, ORIGIN), **(headers or {})}, json=body)
        assert said.status_code == 200 and browser.get("/api/devices", base_url=ORIGIN).status_code in (401, 403)

    for each in ({}, {"account": "yes"}, {"account": True, "headers": {"X-Avibe-Device-Proof": "keep"}}):
        sign_in(monkeypatch, install, browser)
        out(**each)
        assert not rows(asked_to_end)
    sign_in(monkeypatch, install, browser)
    if switch == "on":
        assert browser.put("/api/devices/guard", base_url=ORIGIN, headers=csrf_headers(browser, ORIGIN), json={"on": True}).status_code == 200
    out(account=True)
    job, = rows(asked_to_end)
    assert job["status"] == "pending" and job["reference"] == f"asr1_{'a' * 43}"
    # Until avibe.bot has heard: refused here, and nobody is asked about it.
    sign_in(monkeypatch, install, browser, status=403)
    assert not [row for row in rows(remote_known_devices) if row["standing"] == "waiting"]
    account[0] = "b"
    assert sign_in(monkeypatch, install, browser).headers["Location"].startswith("/new-device/wait" if switch == "on" else "/inbox")


@pytest.mark.parametrize(("proof", "asked"), [(None, "nothing"), ("renewed", "pending")])
def test_a_refusal_of_this_computers_old_proof_does_not_keep_the_sign_in_at_avibe_bot(install, monkeypatch, proof, asked):
    """Out here in any case. avibe.bot is asked with the proof this computer has now, whatever it said to the one before."""
    from storage.models import remote_account_pairings as gates, remote_account_revocations as asked_to_end
    from vibe import account_session_revoke

    epoch, _ = account_session_revoke.credential_scope(install)
    monkeypatch.setattr(account_session_revoke, "verified_reference", lambda _claims: f"asr1_{'a' * 43}")
    monkeypatch.setattr(account_session_revoke, "credential_scope", lambda *_, **__: (epoch, proof))
    browser = new_browser()
    sign_in(monkeypatch, install, browser)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(gates.insert().values(epoch=epoch, refused=1, blocked_until=0))
    left = browser.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(browser, ORIGIN), json={"account": True})
    assert left.get_json()["ok"] is True and browser.get("/api/devices", base_url=ORIGIN).status_code in (401, 403)
    assert ([row["status"] for row in rows(asked_to_end)] or ["nothing"]) == [asked]


GOES_BY = "https://avibe.bot/oauth/sign-out?link=x"


@pytest.mark.parametrize(("who", "asks", "status", "url", "goes"), [
    ("guest", True, 200, GOES_BY, True), ("guest", True, 200, "https://avibe.bot.example/oauth/sign-out?link=x", False), ("guest", True, 200, None, False),
    ("guest", True, 404, GOES_BY, False), ("guest", None, 200, GOES_BY, False), ("owner", True, 200, GOES_BY, False)])
def test_whose_sign_in_this_avibe_cannot_name_goes_by_avibe_bot(install, monkeypatch, who, asks, status, url, goes):
    """Signed out here at once. The browser is sent by avibe.bot only where that says so, and never anywhere else."""
    import io
    from types import SimpleNamespace

    asked = []
    monkeypatch.setattr("vibe.account_session_revoke.verified_reference", lambda _claims: f"asr1_{'a' * 43}" if who == "owner" else None)
    monkeypatch.setattr("vibe.account_session_revoke.post_once", lambda _credentials, suffix, body, read:
                        asked.append((suffix, body)) or read(SimpleNamespace(status=status, read=io.BytesIO(json.dumps({"url": url}).encode()).read)))
    browser = new_browser()
    sign_in(monkeypatch, install, browser, who, role="owner" if who == "owner" else "member")
    cookie = browser._client.cookies.get(remote_access.SESSION_COOKIE_NAME, domain="alex.avibe.bot")

    def out(c):
        return c.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(c, ORIGIN), json={"account": True, "goes_on": asks}).get_json()

    assert out(browser) == {"ok": True, **({"go": GOES_BY} if goes else {})}
    # The same cookie once more ends nobody, and so it is no reason to ask for another way out.
    assert out(client(cookie)) == {"ok": True}
    assert [each for each in asked if each[0] == "/sign-out-link"] == ([("/sign-out-link", {"host": ORIGIN.removeprefix("https://")})] if who == "guest" and asks else [])
    assert browser.get("/api/devices", base_url=ORIGIN).status_code in (401, 403)


def test_nobody_waits_for_an_avibe_bot_that_does_not_answer(monkeypatch):
    from vibe import account_session_revoke

    answer, asked = threading.Event(), []
    monkeypatch.setattr(account_session_revoke, "post_once", lambda *_: asked.append(1) or answer.wait(10))
    before = time.monotonic()
    asking = lambda: account_session_revoke.way_out(("https://avibe.bot", "inst_123", "secret"), "max-app.avibe.bot", patience=0.05)  # noqa: E731
    assert [asking() for _ in range(4)] == [None] * 4 and len(asked) == 4
    # So many lines hang at once and no more: who comes now is signed out here only, and nobody is asked.
    assert asking() is None and len(asked) == 4
    assert time.monotonic() - before < 5
    answer.set()
    deadline = time.monotonic() + 5
    while asking() is None and len(asked) == 4 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(asked) > 4, "free again once the lines have ended"


@pytest.mark.parametrize(("ended", "again"), [("accepted", False), ("refused", False), ("unconfirmed", True)])
def test_a_second_browser_with_the_same_sign_in_leaves_no_work_that_never_ends(install, monkeypatch, ended, again):
    """Once avibe.bot has ended the sign-in, the other session made with it knows nothing more to ask for."""
    from sqlalchemy import update
    from storage.models import remote_account_revocations as asked_to_end
    from vibe.account_signout_worker import _finish

    monkeypatch.setattr("vibe.account_session_revoke.verified_reference", lambda _claims: f"asr1_{'a' * 43}")
    first, second = new_browser(), new_browser()
    for browser in (first, second):
        sign_in(monkeypatch, install, browser)

    def out(browser):
        assert browser.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(browser, ORIGIN), json={"account": True}).status_code == 200
        job, = rows(asked_to_end)
        return job["status"], job["reference"], job["next_at"] is not None

    reference = f"asr1_{'a' * 43}"
    assert out(first) == ("pending", reference, True)
    with get_cached_sqlite_engine().begin() as conn:
        _finish(conn, asked_to_end.c.digest.is_not(None), ended, None, int(time.time()))
    assert out(second) == (("pending", reference, True) if again else (ended, None, False))
