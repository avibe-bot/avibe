"""An address can have belonged to another Avibe before. What that one gave a browser as its number is never entered here."""

import time

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from config.v2_config import VibeCloudRemoteAccessConfig
from storage import device_registry, known_devices
from storage.db import get_cached_sqlite_engine
from storage.models import remote_known_devices
from tests.test_device_guard import answer, his, is_in, knock, sign_in, stands, waiting  # noqa: F401 - his is a fixture
from tests.test_instance_device_registry import ORIGIN, install, login, report  # noqa: F401 - install is a fixture
from tests.test_known_devices import DESKTOP, SAFARI, TUNNEL, fresh, lapse, new_browser, rows  # noqa: F401 - fresh runs for each
from tests.test_remote_access_vibe_cloud import _session_claims
from tests.ui_server_test_helpers import csrf_headers
from vibe import remote_access, ui_server

FORMER = "the-number-a-former-avibe-gave-it"
NAME = ui_server.REMOTE_OAUTH_DEVICE_COOKIE_NAME


def bring(browser, number=FORMER):
    browser.set_cookie(NAME, number, domain="alex.avibe.bot")
    return browser


def number(browser):
    return browser._client.cookies.get(NAME, domain="alex.avibe.bot")


def entered(browser):
    """The entry of the number this browser has now."""
    return [row for row in rows(remote_known_devices) if row["browser"] == known_devices.browser_hash(number(browser))]


def nobody_is(number):
    return known_devices.browser_hash(number) not in {row["browser"] for row in rows(remote_known_devices)}


def start(browser, **more):
    return httpx.URL(browser.get("/auth/login?next=/inbox", base_url=ORIGIN, headers={**SAFARI, **TUNNEL, **more}).headers["Location"]).params


def come_back(monkeypatch, config, browser, began, *, who="owner", **more):
    role = "owner" if who == "owner" else "member"
    monkeypatch.setattr(remote_access, "exchange_oauth_code", lambda *_a, **_k: {
        "claims": {"email": f"{who}@test.invalid", "sub": who, "nonce": began["nonce"]},
        "session_claims": {**_session_claims(config, role=role), "vibe_instance_access_source": "owner" if who == "owner" else "email"}})
    return browser.get(f"/auth/callback?code=ok&state={began['state']}", base_url=ORIGIN, headers={**SAFARI, **TUNNEL, **more})


def signs_in(monkeypatch, config, browser, *, who="owner", **more):
    """Both legs with the same headers, as every browser and the Desktop app send them."""
    lapse(browser)
    return come_back(monkeypatch, config, browser, start(browser, **more), who=who, **more).headers["Location"]


def older(monkeypatch):
    """As a version before the marks gave its numbers."""
    monkeypatch.setattr(ui_server, "_new_device_id", lambda _cloud, number=None: number or ui_server.secrets.token_urlsafe(24))
    monkeypatch.setattr(ui_server, "_own_device_id", lambda *_a: ui_server._oauth_device_id())


def test_a_former_avibes_number_is_replaced_before_the_sign_in_begins(install, monkeypatch):  # noqa: F811
    browser = bring(new_browser())
    began = start(browser)
    given = number(browser)
    assert given != FORMER
    assert come_back(monkeypatch, install, browser, began).headers["Location"] == "/inbox"
    device, = entered(browser)
    assert number(browser) == given and device["recorded"] == 1 and nobody_is(FORMER)
    # And from now on it is known by it.
    sign_in(monkeypatch, install, browser)
    assert number(browser) == given and len(rows(remote_known_devices)) == 1


@pytest.mark.parametrize("agent", [{}, DESKTOP], ids=["a browser", "calls itself the Desktop app"])
def test_such_a_number_is_known_as_nobodys(install, monkeypatch, his, agent):  # noqa: F811
    """Whoever brings it, before the owner's own browser or after it."""
    assert signs_in(monkeypatch, install, bring(new_browser()), **agent).startswith("/new-device/wait")
    browser = bring(new_browser())
    assert signs_in(monkeypatch, install, browser).startswith("/new-device/wait")
    asked, = entered(browser)
    assert number(browser) != FORMER and answer(his, asked["key"], True).get_json() == {"state": "yes"}
    assert signs_in(monkeypatch, install, browser) == "/inbox" and is_in(browser)
    assert signs_in(monkeypatch, install, bring(new_browser()), **agent).startswith("/new-device/wait")


def test_another_account_makes_no_number_known_for_the_owner(install, monkeypatch, his):  # noqa: F811
    """Somebody he let in comes as the Desktop app, and then names himself otherwise."""
    guest = bring(new_browser())
    assert signs_in(monkeypatch, install, guest, who="guest", **DESKTOP).startswith("/new-device/wait")
    answer(his, entered(guest)[0]["key"], True)
    assert signs_in(monkeypatch, install, guest, who="guest", **DESKTOP) == "/inbox" and number(guest) == FORMER
    assert report(guest, "installation-1", kind="home_screen_app").status_code == 200
    assert entered(guest)[0]["kind"] == "home_screen_app"
    browser = bring(new_browser())
    assert signs_in(monkeypatch, install, browser).startswith("/new-device/wait")
    assert number(browser) != FORMER and [row["subject"] for row in entered(browser)] == ["owner"]
    assert {row["subject"] for row in rows(remote_known_devices) if row["browser"] == known_devices.browser_hash(FORMER)} == {"guest"}


def test_what_an_entry_calls_itself_later_makes_no_number_known(install, monkeypatch):  # noqa: F811
    """The same account: in as the Desktop app, named otherwise, and out by itself. What is left of it vouches for no browser."""
    app = bring(new_browser())
    assert signs_in(monkeypatch, install, app, **DESKTOP) == "/inbox" and report(app, "installation-1", kind="home_screen_app").status_code == 200
    assert app.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(app, ORIGIN), json={}).status_code == 200
    left, = entered(app)
    assert (number(app), left["kind"], left["standing"]) == (FORMER, "home_screen_app", "seen")
    browser = bring(new_browser())
    assert signs_in(monkeypatch, install, browser) == "/inbox" and number(browser) != FORMER
    assert len(entered(browser)) == 1 and len(rows(remote_known_devices)) == 2


def test_the_number_chosen_at_the_start_is_the_one_entered(install, monkeypatch):  # noqa: F811
    browser = new_browser()
    began = start(browser)
    bring(browser)
    # It is not the one this sign-in began with: nothing is entered, and it begins once more, by itself.
    assert come_back(monkeypatch, install, browser, began).headers["Location"].startswith("/inbox?")
    once_more = start(browser)
    given = number(browser)
    assert come_back(monkeypatch, install, browser, once_more).headers["Location"] == "/inbox" and len(rows(remote_known_devices)) == 1
    assert number(browser) == given != FORMER and len(entered(browser)) == 1 and nobody_is(FORMER)


def test_a_browser_that_keeps_no_number_gets_in_at_the_second_try(install, monkeypatch):  # noqa: F811
    browser = new_browser()
    for path, goes in (("/inbox", "/inbox?"), (f"/inbox%3F{ui_server.REMOTE_OAUTH_RETRY_PARAM}=1", "/inbox")):
        began = httpx.URL(browser.get(f"/auth/login?next={path}", base_url=ORIGIN).headers["Location"]).params
        browser.set_cookie(NAME, "", domain="alex.avibe.bot")
        answered = come_back(monkeypatch, install, browser, began).headers["Location"]
        assert answered.startswith(goes)
    assert len(rows(remote_known_devices)) == 1


@pytest.mark.parametrize("brought", [None, FORMER])
def test_two_starts_at_once_end_in_one_device(install, monkeypatch, brought):  # noqa: F811
    """Two tabs of one browser: both asks go out before either answer came."""
    browser, other = new_browser(), new_browser()
    for each in (browser, other) if brought else ():
        bring(each, brought)
    first, second = start(browser), start(other)
    # The browser keeps what the later answer brought.
    for name in (NAME, ui_server.REMOTE_OAUTH_COOKIE_NAME):
        browser.set_cookie(name, other._client.cookies.get(name, domain="alex.avibe.bot"), domain="alex.avibe.bot")
    kept = number(browser)
    again = come_back(monkeypatch, install, browser, first).headers["Location"]
    assert again.startswith("/inbox?"), "the earlier tab begins once more, by itself"
    once_more = start(browser)
    assert number(browser) == kept
    for began in (second, once_more):
        assert come_back(monkeypatch, install, browser, began).headers["Location"] == "/inbox"
    device, = rows(remote_known_devices)
    assert number(browser) == kept and device["browser"] == known_devices.browser_hash(kept)


def test_an_older_versions_number_stays_where_it_is_written_down(install, monkeypatch, his):  # noqa: F811
    """Confirmed, waiting, and with a fresh yes: nobody is asked about a second time because of the update."""
    with monkeypatch.context() as before:
        older(before)
        waits, confirmed = knock(install, before), knock(install, before)
        for row in entered(confirmed):
            answer(his, row["key"], True)
    numbers = number(waits), number(confirmed)
    assert "." not in "".join(numbers)
    assert sign_in(monkeypatch, install, waits).headers["Location"].startswith("/new-device/wait")
    assert len(entered(waits)) == 1 and stands(waits)["state"] == "waiting" and len(waiting(his)) == 1
    assert sign_in(monkeypatch, install, confirmed).headers["Location"] == "/inbox" and is_in(confirmed)
    assert (number(waits), number(confirmed)) == numbers
    # Another account in the same browser takes nobody's place.
    assert signs_in(monkeypatch, install, confirmed, who="guest").startswith("/new-device/wait")
    assert signs_in(monkeypatch, install, confirmed) == "/inbox" and number(confirmed) == numbers[1]


@pytest.mark.parametrize("list_first", [False, True], ids=["no number without a mark yet", "the list is written"])
def test_who_was_known_stays_known_when_another_key_signs(install, monkeypatch, his, list_first):  # noqa: F811
    """A week after an update the keys are sealed: another one signs from then on, the devices stay filed under the old one."""
    if list_first:
        signs_in(monkeypatch, install, bring(new_browser()), **DESKTOP)
    browser = new_browser()
    signs_in(monkeypatch, install, browser)
    answer(his, entered(browser)[0]["key"], True)
    assert signs_in(monkeypatch, install, browser) == "/inbox"
    had = number(browser)
    monkeypatch.setattr(VibeCloudRemoteAccessConfig, "_session_signing", ("another-key-from-here-on", int(time.time()) + 90 * 86400))
    assert ui_server.resolve_remote_access(install)[0].signing_secret == "another-key-from-here-on"
    assert signs_in(monkeypatch, install, browser) == "/inbox" and number(browser) == had


@pytest.mark.parametrize("written_down", [True, False])
def test_a_sign_in_that_an_older_version_began(install, monkeypatch, written_down):  # noqa: F811
    browser = bring(new_browser())
    cookie = ui_server._make_oauth_cookie
    with monkeypatch.context() as before:
        older(before)
        before.setattr(ui_server, "_make_oauth_cookie", lambda secret, said: cookie(secret, {k: v for k, v in said.items() if k != "device"}))
        if written_down:
            sign_in(before, install, browser)
            lapse(browser)
        began = start(browser)
    assert number(browser) == FORMER
    assert come_back(monkeypatch, install, browser, began).headers["Location"] == "/inbox"
    assert len(entered(browser)) == 1 and (number(browser) == FORMER) is written_down and nobody_is(FORMER) is not written_down


def silent(*_a):
    raise OperationalError("select", {}, Exception("locked"))


def test_a_store_that_does_not_answer_has_not_said_no(install, monkeypatch):  # noqa: F811
    with monkeypatch.context() as before:
        older(before)
        browser = new_browser()
        sign_in(before, install, browser)
    lapse(browser)
    had = number(browser)
    for each, known in ((browser, True), (bring(new_browser()), False)):
        with monkeypatch.context() as busy:
            busy.setattr(known_devices, "before_marks", silent)
            began = start(each)
            # At the return nothing is entered on a guess: he reads that it did not go through, and tries again.
            assert come_back(busy, install, each, began).status_code >= 400 and len(rows(remote_known_devices)) == 1
        assert signs_in(monkeypatch, install, each) == "/inbox" and len(entered(each)) == 1
        assert (number(each) == had) is known
        with get_cached_sqlite_engine().begin() as conn:
            conn.execute(remote_known_devices.delete().where(remote_known_devices.c.browser != known_devices.browser_hash(had)))
    assert nobody_is(FORMER)


def test_a_number_nobody_could_look_up_proves_no_browser(install, monkeypatch):  # noqa: F811
    """The state cookie is gone, as in the home-screen app of an iPhone, and the handshake this Avibe kept is asked instead."""
    for quiet in (False, True):
        browser = bring(new_browser())
        with monkeypatch.context() as busy:
            if quiet:
                busy.setattr(known_devices, "before_marks", silent)
            began = start(browser)
        browser.set_cookie(ui_server.REMOTE_OAUTH_COOKIE_NAME, "", domain="alex.avibe.bot")
        assert come_back(monkeypatch, install, browser, began).headers["Location"].startswith("/inbox?" if quiet else "/inbox")
        assert is_in(browser) is not quiet


def test_the_new_number_is_not_overwritten_in_the_answer_that_brings_it(install, monkeypatch):  # noqa: F811
    """The same answer takes an old session over and renews it."""
    browser = bring(new_browser())
    browser.set_cookie(remote_access.SESSION_COOKIE_NAME, login(install, "owner", "owner"), domain="alex.avibe.bot")
    monkeypatch.setattr(ui_server, "_own_device_id", lambda _config, told=[""]: told.pop() if told else FORMER)  # noqa: B006
    monkeypatch.setattr(remote_access, "session_needs_renewal", lambda *_a, **_k: True, raising=False)
    answered = browser.get("/api/devices", base_url=ORIGIN)
    assert answered.status_code == 200 and number(browser) != FORMER and len(entered(browser)) == 1


def test_a_session_from_before_is_taken_over_under_a_number_of_this_avibes(install, monkeypatch):  # noqa: F811
    browser = bring(new_browser())
    browser.set_cookie(remote_access.SESSION_COOKIE_NAME, login(install, "owner", "owner"), domain="alex.avibe.bot")
    assert is_in(browser)
    device, = entered(browser)
    assert number(browser) != FORMER and device["recorded"] == 0 and nobody_is(FORMER)
    sign_in(monkeypatch, install, browser)
    assert len(rows(remote_known_devices)) == 1


def test_a_desktop_apps_entry_from_before_the_marks_vouches_for_no_browser(install, monkeypatch):  # noqa: F811
    with monkeypatch.context() as before:
        older(before)
        assert signs_in(before, install, bring(new_browser()), **DESKTOP) == "/inbox"
    browser = bring(new_browser())
    assert signs_in(monkeypatch, install, browser) == "/inbox" and number(browser) != FORMER


def test_a_desktop_app_keeps_the_number_it_makes_for_each_avibe(install, monkeypatch):  # noqa: F811
    for _ in range(2):
        app = bring(new_browser(), "what-the-app-made-for-this-avibe")
        come_back(monkeypatch, install, app, start(app, **DESKTOP), **DESKTOP)
        device, = entered(app)
        assert number(app) == "what-the-app-made-for-this-avibe" and device["kind"] == "desktop_app"


def test_a_pass_to_a_new_address_goes_to_a_number_of_this_avibes(install, monkeypatch, his):  # noqa: F811
    """The new name was another Avibe's before, and this browser still has what that one gave it."""
    sid = next(row["session_id"] for row in rows(remote_known_devices) if row["session_id"])
    carried = ui_server._device_pass_now(ui_server._device_of_session(sid))
    device_registry.sign_out(remote_access.device_binding(install), None, owner=True, caller=None, device_id=None, now=int(time.time()),
                             lifetime=90 * 86400, address_change=True)
    there = bring(new_browser())
    assert sign_in(monkeypatch, install, there, carry="&carry=" + carried).headers["Location"] == "/inbox" and is_in(there)
    assert len(entered(there)) == 1 and nobody_is(FORMER)
