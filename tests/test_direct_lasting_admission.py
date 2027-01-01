"""Lasting admission of an App's transport key (docs/plans/remote-direct-rendezvous.md, section 4a).

The instance keeps an iPhone App's key admitted by itself, for as long as the
session that named it counts and not a moment longer. Admission stays what it
was: the transport's door, never a login.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from sqlalchemy import select

from storage.db import get_cached_sqlite_engine
from storage.models import remote_device_sessions
from tests.test_direct_lifecycle import _config as _lifecycle_config, _owner, _permission, _wait, reports  # noqa: F401
from tests.test_instance_device_registry import ORIGIN, client, install, listing, login, sign_out  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import direct_lifecycle, direct_path_use, direct_rendezvous, remote_access, ui_compat, ui_server
from vibe.direct_rendezvous import PUBLIC_TRIAL, DirectEndpoint, DirectRendezvous

HOME = "a" * 64
PHONE = "c" * 64
OTHER = "d" * 64
ADDRESSES = ("192.168.1.20:51234",)
PATH = "/api/direct/rendezvous"
SESSION = ("binding-1", "sid-1")
IDENTITY = {"sub": "sub-1", "browser_session_id": "sid-1", "_device_binding": "binding-1"}


class _Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def _rendezvous(**endpoint):
    clock = _Clock()
    rendezvous = DirectRendezvous(clock)
    rendezvous.publish(DirectEndpoint(HOME, ADDRESSES, **endpoint))
    notices: list[tuple[str, int]] = []
    rendezvous.set_admission_listener(lambda key, ttl, epoch: notices.append((key, ttl)))
    return rendezvous, clock, notices


def _ask(rendezvous, key=PHONE, *, session=SESSION, kind="iphone_app", lasting=True, owner=True, subject="sub-1"):
    identity = {**IDENTITY, "browser_session_id": session[1], "_device_binding": session[0]} if lasting else None
    return rendezvous.offer(
        instance_id="inst_1", hostname="alex-app.avibe.bot", subject=subject, client_endpoint_id=key,
        is_owner=owner, session=session, session_kind=kind, lasting=identity,
    )


def _lasting_keys(rendezvous):
    return [key for key, _, _ in rendezvous.lasting_sessions()]


def _verdict(rendezvous, counts, owner=True, key=PHONE):
    """What the round's worker hands back for ``key``, about exactly what it was asked."""
    asked = next(asked for found, asked, _ in rendezvous.lasting_sessions() if found == key)
    return {key: (asked, counts, owner)}


def _proven(rendezvous, key=PHONE, session=SESSION, **ask):
    _ask(rendezvous, key, session=session, **ask)
    rendezvous.carried(key, session)
    return rendezvous


# --- what makes a key last ----------------------------------------------------


def test_a_key_lasts_only_after_it_carried_its_own_session():
    rendezvous, _, _ = _rendezvous()
    first = _ask(rendezvous)
    # Asking is not enough: the answer says nothing, and nothing is renewed.
    assert first["status"] == "ready" and "lasting" not in first["client"]
    assert _lasting_keys(rendezvous) == []
    # Somebody else's connection, or another session on this one, proves nothing.
    rendezvous.carried(OTHER, SESSION)
    rendezvous.carried(PHONE, ("binding-1", "sid-2"))
    assert _lasting_keys(rendezvous) == [] and "lasting" not in _ask(rendezvous)["client"]
    # The key's own connection carried a request of the session that named it.
    rendezvous.carried(PHONE, SESSION)
    assert _lasting_keys(rendezvous) == [PHONE]
    assert _ask(rendezvous)["client"]["lasting"] is True


@pytest.mark.parametrize("kind", ["desktop_app", "browser", "home_screen_app", None])
def test_only_the_iphone_app_is_given_one(kind):
    rendezvous, _, _ = _rendezvous()
    _ask(rendezvous, kind=kind)
    rendezvous.carried(PHONE, SESSION)
    assert _lasting_keys(rendezvous) == [] and "lasting" not in _ask(rendezvous, kind=kind)["client"]


def test_a_page_cannot_make_a_key_of_its_choosing_last_nor_take_the_phones():
    rendezvous, clock, notices = _rendezvous()
    _proven(rendezvous)
    # Page content holds the phone's session and names a stranger's key. The
    # stranger can connect, and carries no signed session.
    assert "lasting" not in _ask(rendezvous, OTHER)["client"]
    assert _lasting_keys(rendezvous) == [PHONE]
    # The stranger had today's 300 seconds and no more; the phone's key is untouched.
    clock.now += 301
    assert not rendezvous.is_admitted(OTHER) and _lasting_keys(rendezvous) == [PHONE]
    renewed = rendezvous.renew_lasting(_verdict(rendezvous, True))
    assert renewed == (1, 0, 0) and rendezvous.is_admitted(PHONE) and not rendezvous.is_admitted(OTHER)
    assert (OTHER, 300) in notices and notices[-1] == (PHONE, 300)


def test_an_unproven_request_ends_with_its_300_seconds():
    rendezvous, clock, _ = _rendezvous()
    _ask(rendezvous)
    clock.now += 301
    assert _lasting_keys(rendezvous) == []
    # Too late: there is no admission left for the proof to stand on.
    rendezvous.carried(PHONE, SESSION)
    assert _lasting_keys(rendezvous) == [] and not rendezvous.is_admitted(PHONE)


# --- the renewal --------------------------------------------------------------


def test_a_yes_renews_a_no_ends_and_cannot_tell_renews_nothing():
    rendezvous, clock, notices = _rendezvous()
    _proven(rendezvous)
    clock.now += 200
    del notices[:]
    assert rendezvous.renew_lasting(_verdict(rendezvous, True)) == (1, 0, 0)
    assert notices == [(PHONE, 300)]
    clock.now += 200  # past the first 300 seconds
    assert rendezvous.is_admitted(PHONE)
    # Cannot tell: nothing is renewed, the admission runs out by itself, and it is counted.
    assert rendezvous.renew_lasting(_verdict(rendezvous, None, False)) == (0, 0, 1)
    clock.now += 200
    assert not rendezvous.is_admitted(PHONE) and _lasting_keys(rendezvous) == [PHONE]
    # A later round that can tell admits again.
    assert rendezvous.renew_lasting(_verdict(rendezvous, True)) == (1, 0, 0) and rendezvous.is_admitted(PHONE)
    # A no ends it at once and closes its connections.
    del notices[:]
    assert rendezvous.renew_lasting(_verdict(rendezvous, False, False)) == (0, 1, 0)
    assert notices == [(PHONE, 0)] and not rendezvous.is_admitted(PHONE) and _lasting_keys(rendezvous) == []
    assert "lasting" not in _ask(rendezvous)["client"]


def test_a_verdict_for_another_session_or_endpoint_changes_nothing():
    rendezvous, _, notices = _rendezvous()
    _proven(rendezvous)
    del notices[:]
    now = _verdict(rendezvous, False, False)
    (asked, _, _), = now.values()
    assert rendezvous.renew_lasting({PHONE: ((("binding-1", "sid-old"), asked[1]), False, False)}) == (0, 0, 0)
    assert rendezvous.renew_lasting({OTHER: (asked, True, True)}) == (0, 0, 0)
    assert rendezvous.renew_lasting(now, publisher=object()) == (0, 0, 0)
    assert rendezvous.is_admitted(PHONE) and notices == [] and _lasting_keys(rendezvous) == [PHONE]


def test_a_no_about_an_identity_the_session_has_since_renewed_ends_nothing():
    """Codex on 3e6865c9: a slow round finds the old cookie run out after the App showed a new one."""
    rendezvous, _, notices = _rendezvous()
    _proven(rendezvous)
    stale = _verdict(rendezvous, False, False)
    _ask(rendezvous)  # the App asks again: the same session, a renewed identity
    del notices[:]
    assert rendezvous.renew_lasting(stale) == (0, 0, 0)
    assert rendezvous.is_admitted(PHONE) and notices == [] and _lasting_keys(rendezvous) == [PHONE]
    # The next round asks about the identity that stands now, and its verdict counts.
    assert rendezvous.renew_lasting(_verdict(rendezvous, False, False)) == (0, 1, 0)
    assert not rendezvous.is_admitted(PHONE)


def test_a_no_asked_before_the_endpoint_was_replaced_ends_nothing_on_the_new_one():
    """Codex on c0c3948c: the round's worker outlives the endpoint it asked about."""
    rendezvous, _, notices = _rendezvous()
    _proven(rendezvous)
    stale = _verdict(rendezvous, False, False)
    # Withdrawn and published again with another key; the same phone and session prove themselves anew.
    rendezvous.publish(None, reason="stopped")
    rendezvous.publish(DirectEndpoint("b" * 64, ADDRESSES))
    rendezvous.set_admission_listener(lambda key, ttl, epoch: notices.append((key, ttl)))
    _proven(rendezvous)
    del notices[:]
    assert rendezvous.renew_lasting(stale) == (0, 0, 0)
    assert rendezvous.is_admitted(PHONE) and notices == [] and _lasting_keys(rendezvous) == [PHONE]


def test_a_key_that_loses_its_place_to_the_admission_limit_is_not_brought_back_round_after_round():
    """Codex on 3e6865c9: nine lasting keys of one person against eight admissions closed a connection each round."""
    rendezvous, _, notices = _rendezvous()
    per_subject = direct_rendezvous._MAX_ADMISSIONS_PER_SUBJECT
    keys = [f"{index:064x}" for index in range(1, per_subject + 2)]
    for index, key in enumerate(keys):
        _proven(rendezvous, key, session=("binding-1", f"sid-p{index}"))  # one person, nine phones
    # The ninth took the first one's admission, and with it its place among the lasting keys.
    assert _lasting_keys(rendezvous) == keys[1:] and not rendezvous.is_admitted(keys[0])
    for _ in range(3):
        del notices[:]
        verdicts = {key: (asked, True, True) for key, asked, _ in rendezvous.lasting_sessions()}
        assert rendezvous.renew_lasting(verdicts) == (per_subject, 0, 0)
        assert [ttl for _, ttl in notices] == [300] * per_subject  # nobody is closed
        assert _lasting_keys(rendezvous) == keys[1:] and all(rendezvous.is_admitted(key) for key in keys[1:])


def test_under_the_relay_policy_only_the_owner_stays():
    rendezvous, _, _ = _rendezvous(relay_origin=next(iter(direct_rendezvous.PUBLIC_TRIAL_RELAYS)), relay_policy=PUBLIC_TRIAL)
    _proven(rendezvous)
    # Still signed in, and no longer the Owner.
    assert rendezvous.renew_lasting(_verdict(rendezvous, True, False)) == (0, 1, 0)
    assert not rendezvous.is_admitted(PHONE) and _lasting_keys(rendezvous) == []


def test_after_a_sleep_the_first_round_admits_again_before_any_phone_calls():
    rendezvous, clock, notices = _rendezvous()
    _proven(rendezvous)
    clock.now += 8 * 3600
    assert not rendezvous.is_admitted(PHONE)
    del notices[:]
    assert rendezvous.renew_lasting(_verdict(rendezvous, True)) == (1, 0, 0)
    assert rendezvous.is_admitted(PHONE) and notices == [(PHONE, 300)]


# --- when it ends ---------------------------------------------------------------


def test_a_signed_out_session_loses_its_keys_at_once():
    rendezvous, _, notices = _rendezvous()
    _proven(rendezvous)
    _ask(rendezvous, OTHER, session=("binding-1", "sid-2"), lasting=False, kind="browser")
    del notices[:]
    assert rendezvous.end_session("sid-1") == 1
    assert notices == [(PHONE, 0)] and not rendezvous.is_admitted(PHONE) and _lasting_keys(rendezvous) == []
    assert rendezvous.is_admitted(OTHER)
    # An ordinary 300-second admission ends with its session too.
    assert rendezvous.end_session("sid-2") == 1 and not rendezvous.is_admitted(OTHER)


@pytest.mark.parametrize("change", ["withdrawn", "new key", "relay policy"])
def test_it_ends_with_the_instances_endpoint_key(change):
    rendezvous, _, _ = _rendezvous()
    _proven(rendezvous)
    asked_before = _verdict(rendezvous, True)
    if change == "withdrawn":
        rendezvous.publish(None, reason="stopped")
        rendezvous.publish(DirectEndpoint(HOME, ADDRESSES))
    elif change == "new key":
        rendezvous.publish(DirectEndpoint("b" * 64, ADDRESSES))
    else:
        rendezvous.publish(DirectEndpoint(HOME, ADDRESSES, relay_policy=PUBLIC_TRIAL))
    assert _lasting_keys(rendezvous) == [] and not rendezvous.is_admitted(PHONE)
    assert rendezvous.renew_lasting(asked_before) == (0, 0, 0) and not rendezvous.is_admitted(PHONE)


def test_one_key_for_each_session_and_a_fixed_number_for_the_instance():
    rendezvous, _, _ = _rendezvous()
    _proven(rendezvous)
    # The same session proves another key: the old one is given up.
    _proven(rendezvous, OTHER)
    assert _lasting_keys(rendezvous) == [OTHER]
    # The oldest goes first.
    keys = [f"{index:064x}" for index in range(1, direct_rendezvous._MAX_LASTING + 1)]
    for index, key in enumerate(keys):
        _proven(rendezvous, key, session=("binding-1", f"sid-n{index}"), subject=f"sub-n{index}")
    assert _lasting_keys(rendezvous) == keys


def test_requests_never_take_a_place_from_a_key_that_proved_itself():
    """Security reader, finding 2: asking is free for any signed-in session, so it must cost nobody."""
    rendezvous, clock, _ = _rendezvous()
    _proven(rendezvous)
    # Far more sessions than there are places ask, name keys of their choosing, and prove nothing.
    for index in range(3 * direct_rendezvous._MAX_LASTING):
        _ask(rendezvous, f"{index + 1:064x}", session=("binding-1", f"sid-a{index}"), subject=f"sub-a{index}")
    assert _lasting_keys(rendezvous) == [PHONE] and _ask(rendezvous)["client"]["lasting"] is True
    assert len(rendezvous._asked) <= direct_rendezvous._MAX_LASTING
    # Nor does the phone's own session, naming another key from a page.
    _ask(rendezvous, OTHER)
    assert _lasting_keys(rendezvous) == [PHONE]
    # A request whose 300 seconds are over gives its place up before any live one has to.
    clock.now += 301
    _ask(rendezvous, "e" * 64, session=("binding-1", "sid-late"), subject="sub-late")
    assert list(rendezvous._asked) == ["e" * 64]


def test_the_limit_drops_the_key_unused_longest():
    rendezvous, _, _ = _rendezvous()
    keys = [f"{index:064x}" for index in range(1, direct_rendezvous._MAX_LASTING + 1)]
    for index, key in enumerate(keys):
        _proven(rendezvous, key, session=("binding-1", f"sid-n{index}"), subject=f"sub-n{index}")
    # The first one comes back (its App asks at every visit); then one more phone proves itself.
    _ask(rendezvous, keys[0], session=("binding-1", "sid-n0"), subject="sub-n0")
    _proven(rendezvous, PHONE)
    assert _lasting_keys(rendezvous) == keys[2:] + [keys[0], PHONE]


def test_the_server_can_end_lasting_admission_alone():
    rendezvous, _, notices = _rendezvous()
    _proven(rendezvous)
    _ask(rendezvous, OTHER, session=("binding-1", "sid-2"), subject="sub-2")
    del notices[:]
    rendezvous.allow_lasting(False, publisher=object())  # not this lifecycle's
    assert _lasting_keys(rendezvous) == [PHONE]
    rendezvous.allow_lasting(False)
    assert _lasting_keys(rendezvous) == [] and rendezvous._asked == {} and notices == [(PHONE, 0)]
    # Ordinary admission goes on: asking still admits for 300 seconds, and nothing lasts.
    answer = _ask(rendezvous)
    rendezvous.carried(PHONE, SESSION)
    assert answer["status"] == "ready" and rendezvous.is_admitted(PHONE)
    assert _lasting_keys(rendezvous) == [] and "lasting" not in _ask(rendezvous)["client"]
    rendezvous.allow_lasting(True)
    _proven(rendezvous)
    assert _lasting_keys(rendezvous) == [PHONE]


def test_named_again_by_another_session_the_key_is_no_longer_lasting():
    rendezvous, _, _ = _rendezvous()
    _proven(rendezvous)
    _ask(rendezvous, session=("binding-1", "sid-2"), lasting=False, kind="browser", subject="sub-2")
    assert _lasting_keys(rendezvous) == []
    # By its own session, without the word, it stays what it is.
    _proven(rendezvous)
    _ask(rendezvous, lasting=False)
    assert _lasting_keys(rendezvous) == [PHONE]


# --- through the instance's own door -------------------------------------------


@pytest.fixture
def home(install, monkeypatch):
    rendezvous = DirectRendezvous()
    monkeypatch.setattr(direct_rendezvous, "rendezvous", rendezvous)
    rendezvous.publish(DirectEndpoint(HOME, ADDRESSES))
    notices: list[tuple[str, int]] = []
    rendezvous.set_admission_listener(lambda key, ttl, epoch: notices.append((key, ttl)))
    return install, rendezvous, notices


def _rendezvous_request(browser, key=PHONE, **extra):
    return browser.post(PATH, base_url=ORIGIN, headers=csrf_headers(browser, ORIGIN),
                        json={"version": 1, "client_endpoint_id": key, **extra})


def _through_the_direct_ingress(monkeypatch, peer):
    patch = monkeypatch.context()
    context = patch.__enter__()
    context.setattr(ui_compat.CompatRequest, "direct_ingress", property(lambda self: {"peer": peer}))
    return patch


def _phone(config, rendezvous, monkeypatch, subject="owner", role="owner", key=PHONE):
    cookie = login(config, subject, role, installation="phone-" + key[:4])
    browser = client(cookie)
    assert "lasting" not in _rendezvous_request(browser, key, lasting=True).get_json()["client"]
    patch = _through_the_direct_ingress(monkeypatch, key)
    try:
        assert browser.get("/api/devices", base_url=ORIGIN).status_code == 200
    finally:
        patch.__exit__(None, None, None)
    return cookie, browser


def test_the_app_is_told_once_its_key_carried_a_signed_request(home, monkeypatch, caplog):
    config, rendezvous, _ = home
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    cookie = login(config, "owner", "owner", installation="phone")
    browser = client(cookie)
    # Through the tunnel, any number of times: asked for, not yet given.
    for _ in range(2):
        answer = _rendezvous_request(browser, lasting=True).get_json()
        assert answer["status"] == "ready" and "lasting" not in answer["client"]
    # A request without a session through the key's connection proves nothing.
    patch = _through_the_direct_ingress(monkeypatch, PHONE)
    try:
        assert ui_server.app.test_client().get("/api/devices", base_url=ORIGIN).status_code == 401
        assert _lasting_keys(rendezvous) == []
        assert browser.get("/api/devices", base_url=ORIGIN).status_code == 200
    finally:
        patch.__exit__(None, None, None)
    assert _lasting_keys(rendezvous) == [PHONE]
    # The log says that one was given: a count and no key.
    given = [r.getMessage() for r in caplog.records if "lasting admissions given" in r.getMessage()]
    assert given == ["direct lasting admissions given=1 total=1"] and PHONE not in " ".join(given)
    assert _rendezvous_request(browser, lasting=True).get_json()["client"]["lasting"] is True
    # An App of before sends no word and gets none.
    assert "lasting" not in _rendezvous_request(client(login(config, "owner", "owner", installation="old")), OTHER).get_json()["client"]


def test_an_answer_that_says_lasting_names_its_sign_in_in_the_same_answer(home, monkeypatch):
    config, rendezvous, _ = home
    cookie = login(config, "owner", "owner", installation="phone")
    browser = client(cookie)
    first = _rendezvous_request(browser, lasting=True).get_json()["client"]
    assert "lasting" not in first and len(first["sign_in"]) == 32
    patch = _through_the_direct_ingress(monkeypatch, PHONE)
    try:
        assert browser.get("/api/devices", base_url=ORIGIN).status_code == 200
    finally:
        patch.__exit__(None, None, None)
    # What a client remembers an endpoint under comes with the word that lets it remember.
    answer = _rendezvous_request(browser, lasting=True).get_json()["client"]
    assert answer["lasting"] is True and answer["sign_in"] == first["sign_in"]
    # Another sign-in of the same person that names the key: its own tag, and no lasting.
    other = _rendezvous_request(client(login(config, "owner", "owner", installation="second")), lasting=True).get_json()["client"]
    assert "lasting" not in other and len(other["sign_in"]) == 32 and other["sign_in"] != answer["sign_in"]


def test_the_renewals_check_is_the_requests_check_and_only_looks(home, monkeypatch):
    config, rendezvous, _ = home
    cookie, browser = _phone(config, rendezvous, monkeypatch)
    [(key, asked, identity)] = rendezvous.lasting_sessions()
    session = asked[0]
    assert key == PHONE and session[1] == remote_access.parse_session_identity(config, cookie)["browser_session_id"]
    engine = get_cached_sqlite_engine()

    def row():
        with engine.connect() as conn:
            return tuple(conn.execute(select(remote_device_sessions).where(
                remote_device_sessions.c.session_id == session[1])).one())

    before = row()
    asked = []
    monkeypatch.setattr(remote_access, "_refresh_authorization_context", lambda *a, **k: asked.append("refresh"))
    monkeypatch.setattr(remote_access, "_schedule_authorization_refresh", lambda *a, **k: asked.append("schedule"))
    monkeypatch.setattr(remote_access, "_device_json_request", lambda *a, **k: asked.append("backend"))
    monkeypatch.setattr(direct_path_use.counts, "note", lambda *a, **k: asked.append("activity"))
    # An hour later, so that anything that "touches" the session would show.
    later = time.time() + 3600
    monkeypatch.setattr(time, "time", lambda: later)
    assert remote_access.session_counts_without_asking(config, identity) == (True, True)
    assert direct_lifecycle._check_lasting(config, [(key, asked, identity)]) == {PHONE: (asked, True, True)}
    assert row() == before and asked == []
    # No device shows a path because of it: only a live connection does.
    assert rendezvous.session_paths(session[0]) == {}


def test_signing_the_phone_out_in_devices_closes_its_door_at_once(home, monkeypatch):
    config, rendezvous, notices = home
    cookie, browser = _phone(config, rendezvous, monkeypatch)
    [(_, _, identity)] = rendezvous.lasting_sessions()
    assert rendezvous.is_admitted(PHONE)
    other = client(login(config, "owner", "owner", installation="laptop"))
    target = next(row["id"] for row in listing(other)["mine"] if row["id"] != "host" and not row["current"])
    del notices[:]
    assert sign_out(other, target + "/sign-out").status_code == 200
    # The transport's door: closed by the sign-out itself, before any renewal round.
    assert notices == [(PHONE, 0)] and not rendezvous.is_admitted(PHONE) and rendezvous.lasting_sessions() == []
    # The session check: the next request is refused, and a round that looks says no.
    assert browser.get("/api/devices", base_url=ORIGIN).status_code == 401
    assert remote_access.session_counts_without_asking(config, identity) == (False, False)
    # The phone's key alone opens nothing again.
    assert _rendezvous_request(browser, lasting=True).status_code == 401 and not rendezvous.is_admitted(PHONE)


def test_a_member_is_not_taken_for_the_owner(home, monkeypatch):
    config, rendezvous, _ = home
    _phone(config, rendezvous, monkeypatch, subject="member", role="member")
    [(_, _, identity)] = rendezvous.lasting_sessions()
    assert remote_access.session_counts_without_asking(config, identity) == (True, False)


def test_a_session_that_ran_out_does_not_count(home, monkeypatch):
    config, rendezvous, _ = home
    _phone(config, rendezvous, monkeypatch)
    [(_, _, identity)] = rendezvous.lasting_sessions()
    deadline = remote_access._session_identity_deadline(config, identity)
    monkeypatch.setattr(time, "time", lambda: deadline + 1)
    assert remote_access.session_counts_without_asking(config, identity) == (False, False)


def test_a_check_that_cannot_tell_says_so(home, monkeypatch):
    config, rendezvous, _ = home
    _phone(config, rendezvous, monkeypatch)
    [(_, _, identity)] = rendezvous.lasting_sessions()
    # Security reader, finding 1. A request in this state asks avibe.bot and is let through on
    # the outage grace only when no answer comes; a session removed an hour ago looks the same.
    current = remote_access.resolve_current_authorization(config, identity, allow_refresh=False)
    assert current.current and current.reason is None
    asked = {}

    def on_grace(config, identity, **options):
        asked.update(options)
        return remote_access.AuthorizationResolution(
            "current", payload=current.payload, policy="organization", reason="authorization_grace",
            bounded_freshness=True,
        )

    monkeypatch.setattr(remote_access, "resolve_current_authorization", on_grace)
    assert remote_access.session_counts_without_asking(config, identity) == (None, False)
    assert asked["allow_refresh"] is False
    unavailable = remote_access.AuthorizationResolution("unavailable", reason="authorization_grace_expired")
    monkeypatch.setattr(remote_access, "resolve_current_authorization", lambda *a, **k: unavailable)
    assert remote_access.session_counts_without_asking(config, identity) == (None, False)

    def broken(*args, **kwargs):
        raise OSError("fixture")

    monkeypatch.setattr(remote_access, "resolve_current_authorization", broken)
    assert remote_access.session_counts_without_asking(config, identity) == (None, False)


# --- the lifecycle's round --------------------------------------------------------


async def test_the_round_runs_every_two_minutes_on_the_clock_that_counts_sleep(reports, monkeypatch):  # noqa: F811
    elapsed = [1000.0]
    monkeypatch.setattr(direct_lifecycle, "suspend_elapsed", lambda: elapsed[0])
    monkeypatch.setattr(direct_rendezvous, "suspend_elapsed", lambda: elapsed[0])
    monkeypatch.setattr(direct_lifecycle, "TICK_SECONDS", 0.005)
    rounds: list[list] = []
    verdict = [True]

    def check(config, sessions):
        rounds.append([key for key, _, _ in sessions])
        return {key: (session, verdict[0], True) for key, session, _ in sessions}

    monkeypatch.setattr(direct_lifecycle, "_check_lasting", check)
    clock = _Clock()
    rendezvous = DirectRendezvous(clock)
    config = _lifecycle_config()

    class Sidecar:
        def __init__(self, calls, ingress, owned):
            self.owned, self.running, self.endpoint_id = owned, False, None
            self.status_reason = None

        @property
        def status(self):
            from types import SimpleNamespace
            return SimpleNamespace(running=self.running, endpoint_id=self.endpoint_id, reason=None, connections=0, refusals=0)

        async def start(self):
            self.running, self.endpoint_id = True, HOME
            self.owned.publish(DirectEndpoint(HOME, ADDRESSES), reason="running")

        async def stop(self):
            self.running, self.endpoint_id = False, None
            self.owned.publish(None, reason="stopped")

    async with _owner(config, reports, supervisor_type=Sidecar, rendezvous=rendezvous) as (owner, _, _, _):
        await _permission(owner, config)
        await _wait(lambda: owner.status().state == "running")
        # Nothing lasting: no worker is started.
        await asyncio.sleep(0.03)
        assert rounds == []
        _proven(rendezvous)
        elapsed[0] += direct_rendezvous.LASTING_RENEW_SECONDS
        await _wait(lambda: len(rounds) == 1)
        await asyncio.sleep(0.03)
        assert rounds == [[PHONE]]  # once, not every tick
        # A sleep the endpoint outlives (how long that may be is the lifecycle's rule): the
        # admission ran out meanwhile, and the first round after waking admits again.
        clock.now += 600
        elapsed[0] += 600
        assert not rendezvous.is_admitted(PHONE)
        await _wait(lambda: len(rounds) == 2 and rendezvous.is_admitted(PHONE))
        # The session ended meanwhile: the next round closes the door.
        verdict[0] = False
        elapsed[0] += direct_rendezvous.LASTING_RENEW_SECONDS
        await _wait(lambda: len(rounds) == 3 and not rendezvous.is_admitted(PHONE))
        assert rendezvous.lasting_sessions(publisher=owner._publisher) == []
        # The server's word, in the answer every permission comes with.
        clock.now, verdict[0] = clock.now + 1, True
        _proven(rendezvous)
        assert [key for key, _, _ in rendezvous.lasting_sessions(publisher=owner._publisher)] == [PHONE]
        await _permission(owner, config, direct_lasting_allowed=False)
        assert rendezvous.lasting_sessions(publisher=owner._publisher) == [] and not rendezvous.is_admitted(PHONE)
        await _permission(owner, config, direct_lasting_allowed="false")  # only the JSON false turns it off
        _proven(rendezvous)
        assert [key for key, _, _ in rendezvous.lasting_sessions(publisher=owner._publisher)] == [PHONE]


# --- admission is not a login -----------------------------------------------------


def test_a_lasting_key_without_a_session_gets_the_tunnels_refusal_route_by_route(home, monkeypatch):
    """What the key is worth alone: the door every stranger reaches through the public name."""
    import re

    config, rendezvous, _ = home
    _phone(config, rendezvous, monkeypatch)
    assert rendezvous.is_admitted(PHONE) and _lasting_keys(rendezvous) == [PHONE]
    endpoints = sorted({
        (method, re.sub(r"\{[^}]+\}", "example", route.path))
        for route in ui_server.app.routes
        if getattr(route, "path", "").startswith("/api/")
        for method in (getattr(route, "methods", None) or ())
        if method not in {"HEAD", "OPTIONS"}
    })
    assert len(endpoints) > 300

    def answers():
        stranger = ui_server.app.test_client()
        seen = {}
        for method, path in endpoints:
            response = stranger.request(method, path, base_url=ORIGIN, environ_base={"REMOTE_ADDR": "203.0.113.10"},
                                        **({} if method == "GET" else {"json": {}}))
            body = response.get_json() if response.is_json else None
            seen[(method, path)] = (response.status_code, body.get("error") if isinstance(body, dict) else None)
        return seen

    through_the_tunnel = answers()
    patch = _through_the_direct_ingress(monkeypatch, PHONE)
    try:
        through_the_key = answers()
    finally:
        patch.__exit__(None, None, None)
    # One route answers the direct ingress differently, on purpose, and with less: the public
    # name's word on the endpoint key is never given there (``direct_confirm``), where an instance
    # would confirm itself to the very connection that was dialled. Through the tunnel it answers
    # the question's own way: here, that this one was no question. Every other route: the same.
    confirm = ("GET", "/api/direct/confirm")
    assert through_the_key.pop(confirm) == (404, "not_found")
    assert through_the_tunnel.pop(confirm) == (400, "invalid_request")
    assert through_the_key == through_the_tunnel
    refused = [status for status, _ in through_the_key.values() if status in (401, 403)]
    assert len(refused) > 0.9 * len(endpoints)
    # And it carried no session, so nothing about the admission changed.
    assert _lasting_keys(rendezvous) == [PHONE]
