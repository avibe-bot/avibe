"""The passkey of the owner's avibe.bot account as third way in. Every signature is a real one; what a page of somebody else could try is tried."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qsl

import pytest
from sqlalchemy import select

from storage import device_guard, device_passkeys as passkeys
from storage.db import get_cached_sqlite_engine
from storage.models import remote_device_passkey_asks as asks, remote_device_passkeys, remote_known_devices as known, remote_new_device_mails as mails
from tests.helpers.passkey import Account, Passkey, raw, text
from tests.test_device_guard import HERE, answer, his as his, is_in, knock, put_guard, sign_in, sign_out, stands, turn
from tests.test_instance_device_registry import ORIGIN, install as install, listing
from tests.test_known_devices import ask as open_link, fresh as fresh, kinds, new_browser, rows
from tests.ui_server_test_helpers import csrf_headers
from vibe import remote_access
from vibe.device_metadata import self_description

NAME = "alex.avibe.bot"
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def short_name(monkeypatch):
    """The Avibe of the shared fixtures is called alex.avibe.bot; which names there are is asked on its own below."""
    monkeypatch.setattr(passkeys, "_ADDRESS", re.compile(r"https://(alex\.avibe\.bot)"))


@pytest.fixture
def account(monkeypatch):
    """The owner's account at avibe.bot."""
    his, ask = Account(), remote_access._device_json_request
    monkeypatch.setattr(remote_access, "_device_json_request",
                        lambda config, method, suffix, *a, **k: his.answer() if suffix == "owner-passkeys" else ask(config, method, suffix, *a, **k))
    return his


@pytest.fixture
def db(install, his, short_name, account):  # noqa: F811
    """One write at a time, as home does it."""
    class Home:
        binding = remote_access.device_binding(install)

        def __call__(self, what, **how):
            with get_cached_sqlite_engine().begin() as conn:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                return what(conn, **{"binding": self.binding, "now": int(time.time()), **how})

        @property
        def theirs(self):
            return passkeys.told(account.answer(), "owner")

        def counts(self, key, **how):
            """His passkey at avibe.bot, touched by him in the settings."""
            account.add(key)
            return self.touch(key.touched(passkeys.signs(passkeys.COUNT, NAME, self.ask(passkeys.COUNT, "his")), **how))

        def touch(self, answer, browser="his", **how):
            return self(passkeys.count, subject="owner", browser=browser, credential=answer, **{"theirs": self.theirs, **how})

        def listed(self, subject="owner"):
            return self(lambda conn, binding, now: passkeys.listed(conn, binding, subject))

        def waits(self, at=-1):
            """The request that came last, and by which cookie."""
            row = [each for each in rows(known) if each["standing"] == "waiting"][at]
            return row["key"], row["browser"]

        def ask(self, about, browser, name=NAME, **how):
            return raw(self(passkeys.ask, about=about, name=name, browser=browser, **how))

        def prove(self, browser, answer, **how):
            return self(passkeys.prove, browser=browser, credential=answer, **{"theirs": self.theirs, **how})

        def standing(self, key):
            return next(each["standing"] for each in rows(known) if each["key"] == key)

    return Home()


def signed(key, asked, name=NAME, word=passkeys.PROVE, **how):
    return key.touched(passkeys.signs(word, name, asked), **how)


def test_a_touch_lets_his_new_device_in(install, monkeypatch, db):  # noqa: F811
    key = Passkey()
    assert db.counts(key) == "counts"
    held, = db.listed()
    assert (held["name"], held["used_at"]) == ("1Password", None)
    phone = knock(install, monkeypatch)
    about, browser = db.waits()
    assert db.prove(browser, signed(key, db.ask(about, browser))) == ("yes", None)
    assert not is_in(phone), "a yes is no session: it signs in once more"
    assert sign_in(monkeypatch, install, phone).headers["Location"] == "/inbox" and is_in(phone)
    row = next(each for each in rows(known) if each["key"] == about)
    assert row["yes_by"] == "passkey" and db.listed()[0]["used_at"]


def test_the_way_is_there_for_his_own_account_and_only_with_a_key(install, monkeypatch, db):  # noqa: F811
    def way(about):
        return db(lambda conn, binding, now: passkeys.way(conn, device_guard.by_key(conn, binding, about)))

    knock(install, monkeypatch)
    mine = db.waits()[0]
    assert way(mine) is None
    db.counts(Passkey())
    assert way(mine) == "ask"
    knock(install, monkeypatch, "member", role="member", source="email")
    member, browser = next((each["key"], each["browser"]) for each in rows(known) if each["subject"] == "member")
    assert way(member) is None


@pytest.mark.parametrize("what", ["another Avibe's address", "the word of the settings", "other bytes", "avibe.bot itself", "another Avibe's page", "framed",
                                  "nobody verified", "another name", "a key of nobody", "signature"])
def test_an_answer_that_is_not_the_one_is_none(install, monkeypatch, db, what):  # noqa: F811
    key = Passkey()
    db.counts(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    asked = db.ask(about, browser)
    good = passkeys.signs(passkeys.PROVE, NAME, asked)
    if what == "another name":
        key.name = "sandbox.avibe.bot"
    answer = {
        "another Avibe's address": lambda: signed(key, asked, name="evil.avibe.bot"),
        "the word of the settings": lambda: signed(key, asked, word=passkeys.COUNT),
        "other bytes": lambda: signed(key, b"x" * 32),
        "avibe.bot itself": lambda: key.touched(good, origin="https://avibe.bot"),
        "another Avibe's page": lambda: key.touched(good, origin="https://evil-app.avibe.bot"),
        "framed": lambda: key.touched(good, crossOrigin=True, topOrigin="https://alex.avibe.bot"),
        "nobody verified": lambda: key.touched(good, flags=0x01),
        "another name": lambda: key.touched(good),
        "a key of nobody": lambda: Passkey().touched(good),
        "signature": lambda: {**(sent := key.touched(good)), "response": {**sent["response"], "signature": sent["response"]["signature"][:-6] + "AAAAAA"}},
    }[what]()
    assert db.prove(browser, answer) == ("again", None) and db.standing(about) == "waiting"


@pytest.mark.parametrize("answer", [None, {}, [], {"response": None}, {"response": {"clientDataJSON": "%%"}}, {"response": {"clientDataJSON": "e30"}}, "x"])
def test_whatever_is_sent_is_an_answer_and_no_error(install, monkeypatch, db, answer):  # noqa: F811
    db.counts(Passkey())
    knock(install, monkeypatch)
    assert db.prove(db.waits()[1], answer) == ("again", None) and db.prove("nobody", answer) == ("none", None)
    assert db.touch(answer) == "late"


def test_who_lures_him_gets_nothing_and_is_ended(install, monkeypatch, db):  # noqa: F811
    """A stranger waits here and sends the owner to the page with the true address: the answer comes back in the owner's browser."""
    key = Passkey()
    db.counts(key)
    stranger = knock(install, monkeypatch)
    about, browser = db.waits()
    answer = signed(key, db.ask(about, browser))
    said, row = db.prove("the owner's browser", answer)
    assert said == "stray" and row["key"] == about and db.standing(about) == "refused"
    assert db.prove("the owner's browser", answer) == ("stray", None), "the facts are given once"
    assert db.prove(rows(known)[0]["browser"], answer) == ("stray", None), "also where his browser is in and asks for nothing"
    assert db.prove(browser, answer) == ("no", None) and stands(stranger)["state"] == "refused", "and he cannot use it himself"


@pytest.mark.parametrize("what,ended", [("nobody's key", True), ("too late", True), ("another address", False), ("other bytes", False)])
def test_a_stray_answer_that_is_not_quite_his_names_nobody(install, monkeypatch, db, what, ended):  # noqa: F811
    key = Passkey()
    db.counts(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    asked = db.ask(about, browser)
    answer = signed(Passkey() if what == "nobody's key" else key, b"x" * 32 if what == "other bytes" else asked, name="evil.avibe.bot" if what == "another address" else NAME)
    assert db.prove("another", answer, now=int(time.time()) + 130 * (what == "too late")) == ("stray", None)
    assert db.standing(about) == ("refused" if ended else "waiting")


def test_once_for_two_minutes_and_only_the_last_question(install, monkeypatch, db):  # noqa: F811
    key, now = Passkey(), int(time.time())
    db.counts(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    old = db.ask(about, browser)
    asked = db.ask(about, browser)
    assert db.prove(browser, signed(key, old)) == ("again", None)
    asked = db.ask(about, browser)
    answer = signed(key, asked)
    assert db.prove(browser, answer, now=now + 121 + 5) == ("late", None) and db.standing(about) == "waiting"
    assert db.prove(browser, answer) == ("again", None), "spent, also where it was late"
    answer = signed(key, db.ask(about, browser))
    assert db.prove(browser, answer) == ("yes", None) == db.prove(browser, answer), "the same page once more is told the same"


def test_a_no_wins_and_what_became_of_the_request_is_said(install, monkeypatch, db):  # noqa: F811
    key = Passkey()
    db.counts(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    answer = signed(key, db.ask(about, browser))
    db(device_guard.answer, key=about, yes=False, by="device", device="Phone", actor="x", actor_subject="owner")
    assert db.prove(browser, answer) == ("no", None) and db.standing(about) == "refused"


def test_the_same_answer_once_more_is_no_other_wrong_one(install, monkeypatch, db):  # noqa: F811
    key = Passkey()
    db.counts(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    late = signed(key, db.ask(about, browser))
    assert db.prove(browser, late, now=int(time.time()) + 130) == ("late", None)
    assert [db.prove(browser, late)[0] for _ in range(7)] == ["again"] * 7
    assert db.prove(browser, signed(key, db.ask(about, browser))) == ("yes", None)
    assert db.prove(browser, late) == ("yes", None), "let in and not come in yet: what became of it"


def test_an_answer_whose_word_was_lost_is_told_the_same(install, monkeypatch, db):  # noqa: F811
    """Also where the browser it came back to waits for something of its own, or is in by now."""
    key = Passkey()
    db.counts(key)
    knock(install, monkeypatch)
    theirs, _ = db.waits()
    asked = db.ask(theirs, _)
    owner = knock(install, monkeypatch)
    about, browser = next((each["key"], each["browser"]) for each in rows(known) if each["standing"] == "waiting" and each["key"] != theirs)
    lured = signed(key, asked)
    assert db.prove(browser, lured)[0] == "stray"
    assert db.prove(browser, lured) == ("stray", None) and db.standing(about) == "waiting", "his own request is another matter"
    mine = signed(key, db.ask(about, browser))
    assert db.prove(browser, mine) == ("yes", None)
    assert sign_in(monkeypatch, install, owner).headers["Location"] == "/inbox"
    assert db.prove(browser, mine) == ("yes", None), "a second tab of it that comes late is no stranger"
    assert db.prove(browser, lured) == ("stray", None)


def made_up():
    said = {"clientDataJSON": text(json.dumps({"challenge": text(b"x" * 32)}).encode()), "authenticatorData": text(b"a"), "signature": text(b"s")}
    return {"rawId": text(b"k" * 20), "type": "public-key", "response": said}


def test_a_made_up_answer_warns_nobody(install, monkeypatch, db):  # noqa: F811
    assert db.prove("nobody", signed(Passkey(), b"x" * 32)) == ("none", None), "no key at all"
    key = Passkey(count=4)
    db.counts(key)
    real = signed(key, b"x" * 32)
    for invented in (made_up(), signed(Passkey(), b"x" * 32), {**real, "response": {**real["response"], "signature": text(b"s")}}):
        assert db.prove("nobody", invented) == ("none", None)
    # His own touch for a question that was replaced meanwhile is a sign, also of a key that counts.
    knock(install, monkeypatch)
    about, browser = db.waits()
    led = signed(key, db.ask(about, browser))
    db.ask(about, browser)
    assert db.prove("nobody", led) == ("stray", None) and db.standing(about) == "waiting"


def test_who_changes_nothing_takes_no_writers_place(install, monkeypatch, his, here, account):  # noqa: F811
    from vibe import ui_server

    touch_here(here(), account.add(Passkey()))
    told, before = [], account.asked
    monkeypatch.setattr(ui_server, "_tell_devices_waiting", lambda: told.append(1))
    writer = sqlite3.connect(get_cached_sqlite_engine().url.database, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        assert post(new_browser(), "/auth/new-device/passkey", {"answer": made_up()}).get_json() == {"state": "none"}
        assert post(new_browser(), "/auth/new-device/passkey/ask").get_json() == {"state": "none"} and not told
        assert account.asked == before, "nor does it make this Avibe ask avibe.bot"
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_five_wrong_ones_end_this_way_for_this_request(install, monkeypatch, db):  # noqa: F811
    key = Passkey()
    db.counts(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    said = [db.prove(browser, signed(Passkey(), db.ask(about, browser)))[0] for _ in range(5)]
    assert said == ["again"] * 4 + ["spent"]
    assert db.prove(browser, signed(key, db.ask(about, browser))) == ("spent", None) and db.standing(about) == "waiting"
    # Asking again later, or in the settings, forgets none of them.
    db(passkeys.ask, about=passkeys.COUNT, name=NAME, browser="his", now=int(time.time()) + 99999)
    assert next(each["wrong"] for each in rows(asks) if each["about"] == about) >= 5


def test_a_counter_that_goes_back_is_a_copy(install, monkeypatch, db):  # noqa: F811
    key = Passkey(count=7)
    db.counts(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    key.count = 3
    assert db.prove(browser, signed(key, db.ask(about, browser))) == ("again", None)
    key.count = 9
    assert db.prove(browser, signed(key, db.ask(about, browser))) == ("yes", None)


def test_it_counts_from_his_first_touch_here(db, account):
    """What avibe.bot says lets nobody in, neither a passkey it lists nor one it puts in the place of another."""
    key, other = Passkey(), Passkey()
    asked = lambda: passkeys.signs(passkeys.COUNT, NAME, db.ask(passkeys.COUNT, "his"))  # noqa: E731
    account.add(other)
    assert db.touch(key.touched(asked())) == "wrong", "not of his account"
    account.add(key, name=" 1Pass\u202eword\n ")
    for how in ({"crossOrigin": True}, {"origin": "https://avibe.bot"}, {"origin": "https://alex.avibe.bot"}, {"flags": 0x01}):
        assert db.touch(key.touched(asked(), **how)) == "wrong" and not db.listed()
    answer = key.touched(asked())
    assert db.touch(answer, browser="another of his") == "late" and not db.listed(), "who asked brings the answer"
    assert db.touch(answer) == "counts" == db.touch(answer), "and the same once more, where the word of it was lost"
    held, = db.listed()
    assert raw(held["credential_id"]) == key.id and held["name"] == "1Pass word"
    late = key.touched(asked())
    assert db.touch(late, now=int(time.time()) + 130) == "late" and len(db.listed()) == 1
    assert db.touch(key.touched(passkeys.signs(passkeys.PROVE, NAME, db.ask(passkeys.COUNT, "his")))) == "late", "the word of the waiting page"


def test_what_was_written_down_of_a_passkey_is_never_replaced(install, monkeypatch, db, account):  # noqa: F811
    key, theirs = Passkey(), Passkey()
    db.counts(key)
    theirs.id = key.id
    account.add(theirs, name="Mine, honestly")
    knock(install, monkeypatch)
    about, browser = db.waits()
    assert db.prove(browser, signed(theirs, db.ask(about, browser))) == ("again", None) and db.standing(about) == "waiting"
    assert db.touch(theirs.touched(passkeys.signs(passkeys.COUNT, NAME, db.ask(passkeys.COUNT, "his")))) == "wrong"
    assert db.prove(browser, signed(key, db.ask(about, browser))) == ("yes", None) and db.listed()[0]["name"] == "Mine, honestly"


@pytest.mark.parametrize("how", ["added later", "taken away", "no answer", "another owner"])
def test_avibe_bot_can_take_one_away_and_never_add_one(install, monkeypatch, db, account, how):  # noqa: F811
    key = Passkey()
    db.counts(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    asked = db.ask(about, browser)
    if how == "added later":
        key = account.add(Passkey())
    elif how == "taken away":
        account.held.clear()
    theirs = None if how == "no answer" else passkeys.told({**account.answer(), "owner_subject": "other" if how == "another owner" else "owner"}, "owner")
    assert db.prove(browser, signed(key, asked), theirs=theirs)[0] == {"taken away": "spent", "added later": "again"}.get(how, "late")
    assert db.standing(about) == "waiting" and len(db.listed()) == (how != "taken away")


def test_what_avibe_bot_says_is_read_with_care():
    key = Passkey()
    good = {"credential_id": text(key.id), "public_key": text(key.public), "name": "x" * 99, "created_at": "2026"}
    broken = [None, 7, {}, {**good, "credential_id": ""}, {**good, "public_key": text(b"nothing")}, {**good, "public_key": None}]
    found = passkeys.told({"owner_subject": "owner", "passkeys": [*broken, good]}, "owner")
    assert len(found) == 1 and next(iter(found.values())).name == "x" * 60
    for answer in (None, [], {"passkeys": [good]}, {"owner_subject": "owner"}, {"owner_subject": "owner", "passkeys": {}}, {"owner_subject": "other", "passkeys": [good]}):
        assert passkeys.told(answer, "owner") is None
    assert passkeys.told({"owner_subject": None, "passkeys": [good]}, None) is None


def test_they_go_with_the_pairing(install, monkeypatch, db):  # noqa: F811
    from storage import device_registry

    db.counts(Passkey())
    device_registry.retire_binding(db.binding, now=int(time.time()))
    with get_cached_sqlite_engine().connect() as conn:
        assert not conn.execute(select(asks)).all() and not passkeys.listed(conn, db.binding, "owner")


@pytest.mark.parametrize("url,name", [("https://alex-app.avibe.bot", "alex-app.avibe.bot"), ("https://Alex-app.avibe.bot/", "alex-app.avibe.bot"), ("https://ai.firm.example", None),
                                      ("https://a.b-app.avibe.bot", None), ("http://alex-app.avibe.bot", None), ("https://alex-app.avibe.bot.evil.example", None),
                                      ("https://alex-app.avibe.bot:444", None), ("https://avibe.bot", None), ("", None), (None, None), ("https://x@alex-app.avibe.bot", None),
                                      ("https://sandbox.avibe.bot", None), ("https://dl.avibe.bot", None), ("https://app.avibe.bot", None), ("https://-app.avibe.bot", None)])
def test_only_an_avibes_own_name_is_signed(url, name):
    assert passkeys.address(url) == name


def test_what_the_page_signs_is_what_home_expects():
    """The same samples lie in the tests of avibe-bot/confirm-page."""
    for each in json.loads((FIXTURES / "confirm_page_signs.json").read_text()):
        assert passkeys.signs(each["word"], each["name"], raw(each["bytes"])).hex() == each["signs"]


def test_what_a_real_browser_brings_back_from_the_page_is_good(install, monkeypatch, db, account):  # noqa: F811
    """Chromium's own answers, taken from the page once: a passkey made at avibe.bot, touched there in the settings and by a new device."""
    kept = json.loads((FIXTURES / "confirm_page_answers.json").read_text())
    account.held["his"] = kept["passkey"]
    for what, about, browser in (("count", passkeys.COUNT, "his"), ("prove", None, None)):
        if what == "prove":
            knock(install, monkeypatch)
            about, browser = db.waits()
        with monkeypatch.context() as patch:
            patch.setattr(passkeys, "secrets", SimpleNamespace(token_bytes=lambda count, what=what: raw(kept[what]["bytes"])))
            db.ask(about, browser, name=kept["at"])
        said = db.touch(kept[what]["answer"]) if what == "count" else db.prove(browser, kept[what]["answer"])
        assert said == ("counts" if what == "count" else ("yes", None))


def test_the_same_answer_twice_at_once_counts_once(install, monkeypatch, db):  # noqa: F811
    key = Passkey()
    db.counts(key)

    def twice(who):
        about, browser = db.waits()
        answer, start = signed(key, db.ask(about, browser)), threading.Barrier(2)
        with ThreadPoolExecutor(2) as both:
            return list(both.map(lambda one: (start.wait(), db.prove(one, answer))[1], [who or browser] * 2))

    knock(install, monkeypatch)
    assert [state for state, _ in twice(None)] == ["yes", "yes"] and kinds().count("letIn") == 1, "the second reads what became of it"
    knock(install, monkeypatch)
    said = twice("nobody")
    assert [state for state, _ in said] == ["stray", "stray"] and sum(row is not None for _, row in said) == 1, "the facts are said once"


def names(monkeypatch, subject):
    """Whom avibe.bot calls the owner from now on."""
    from core.handlers import mobile_health

    monkeypatch.setattr(mobile_health, "remembered_owner", lambda _config: ({"owner_subject": subject, "owner": ""}, 0))


@pytest.mark.parametrize("how", ["an older pairing cleared away late", "off and on again"])
def test_a_key_is_worth_nothing_for_the_next_owner(install, monkeypatch, his, here, account, how):  # noqa: F811
    from storage import device_registry

    person, binding = here(), remote_access.device_binding(install)
    assert touch_here(person, account.add(Passkey()))[0] == {"state": "counts"}
    names(monkeypatch, "other")
    if how == "off and on again":
        assert put_guard(person, False, base=HERE).status_code == put_guard(person, True, base=HERE).status_code == 200
    else:
        device_registry.retire_binding("a pairing of before", now=int(time.time()))
        knock(install, monkeypatch, "other")
        asked, = person.get("/api/devices/waiting", base_url=HERE).get_json()["waiting"]
        assert answer(person, asked["id"], True, base=HERE).get_json() == {"state": "yes"}
    with get_cached_sqlite_engine().connect() as conn:
        assert device_guard.owner_of(conn) == "other" and not passkeys.listed(conn, binding, "owner") and not passkeys.listed(conn, binding, "other")
    assert "passkey" not in stands(knock(install, monkeypatch, "other"))


def test_a_key_of_somebody_else_counts_for_nobody(install, monkeypatch, db):  # noqa: F811
    """Also where one were left: it neither offers the way nor opens it, nor names who was refused."""
    key = Passkey()
    db.counts(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    asked = db.ask(about, browser)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_device_passkeys.update().values(subject="other"))
    assert db(lambda conn, binding, now: passkeys.way(conn, device_guard.by_key(conn, binding, about))) is None
    assert db.prove("nobody", signed(key, asked)) == ("stray", None)


def test_nobody_new_is_made_the_owner_by_it(install, monkeypatch, db):  # noqa: F811
    assert new_browser() and db.counts(Passkey()) == "counts"
    with get_cached_sqlite_engine().connect() as conn:
        assert device_guard.owner_of(conn) == "owner"


# ── Through the pages' own requests ──────────────────────────────────────────────────────────────────


def post(browser, path, body=None, base=ORIGIN, method="post"):
    return getattr(browser, method)(path, base_url=base, headers=csrf_headers(browser, base), json=body or {})


def handed(url):
    """What the page is given, and that nobody else is."""
    page, _, behind = url.partition("#")
    assert page == "https://confirm.avibe.bot/"
    return dict(parse_qsl(behind, strict_parsing=True))


@pytest.fixture
def here(install, monkeypatch, short_name):  # noqa: F811
    """The person at the computer, and an Agent there."""
    from vibe.local_caller import Caller

    def sits(agent=False):
        monkeypatch.setattr("vibe.local_caller.local_caller", lambda *_a, **_k: Caller("curl", "carries a Session", "ses1") if agent else Caller("Safari"))
        return new_browser()

    return sits


def touch_here(person, key, base=HERE, **how):
    """The owner touches it in the settings: at this computer, or where he is in."""
    given = handed(post(person, "/api/devices/passkeys/ask", base=base).get_json()["go"])
    assert (given["do"], given["at"], given.get("port")) == ("count", NAME, "5123" if base != ORIGIN else None)
    answer = {"answer": key.touched(passkeys.signs("count", NAME, raw(given["n"])), **how)}
    return post(person, "/api/devices/passkeys", answer, base=HERE if base != ORIGIN else base).get_json(), answer


def read(browser, base=ORIGIN):
    return browser.get("/api/devices/passkeys", base_url=base).get_json()


def test_who_opened_it_as_localhost_comes_back_to_the_same_computer(install, monkeypatch, his, here, account):  # noqa: F811
    """The page leads back to 127.0.0.1, another origin than the one he pressed at: nothing of the browser is asked of him there."""
    said, answer = touch_here(here(), account.add(Passkey()), base="http://localhost:5123")
    assert said == {"state": "counts"} == post(here(), "/api/devices/passkeys", answer, base=HERE).get_json(), "the same answer once more"
    assert read(here(), "http://localhost:5123")["names"] == ["1Password"]


def test_from_the_settings_to_the_waiting_page_to_the_inbox(install, monkeypatch, his, account, short_name):  # noqa: F811
    key, laptop = Passkey(), knock(install, monkeypatch)
    assert read(his) == {"state": "none", "names": []}
    account.add(key)
    assert read(his) == {"state": "there", "names": []} and "passkey" not in stands(laptop), "that the account has one lets nobody in"
    assert touch_here(his, key, base=ORIGIN)[0] == {"state": "counts"}
    assert read(his) == {"state": "counts", "names": ["1Password"]}
    assert stands(laptop)["passkey"] == "ask"
    given = handed(post(laptop, "/auth/new-device/passkey/ask").get_json()["go"])
    assert set(given) == {"do", "at", "n"} and (given["do"], given["at"]) == ("prove", NAME), "a stranger reads neither how many there are nor which"
    said = post(laptop, "/auth/new-device/passkey", {"answer": key.touched(passkeys.signs("prove", NAME, raw(given["n"])))})
    assert said.get_json() == {"state": "yes"} and said.headers["Cache-Control"] == "no-store" and not is_in(laptop)
    assert sign_in(monkeypatch, install, laptop).headers["Location"] == "/inbox" and is_in(laptop)
    assert any(row.get("first_seen", {}).get("yes", {}).get("by") == "passkey" for row in listing(his)["mine"])
    assert kinds().count("letIn") == 1 and kinds().count("passkeyCounts") == 1


def test_the_touch_is_his_and_only_with_the_switch_on(install, monkeypatch, his, here, account):  # noqa: F811
    """With the switch off whoever signs in as him could prepare a passkey of his own."""
    key = account.add(Passkey())
    agent = here(agent=True)
    for path in ("/api/devices/passkeys/ask", "/api/devices/passkeys"):
        assert post(agent, path, {"answer": {}}, base=HERE).status_code == 403
    here()
    member = new_browser()
    sign_in(monkeypatch, install, member, "member", role="member", source="email")
    row, = his.get("/api/devices/waiting", base_url=ORIGIN).get_json()["waiting"]
    answer(his, row["id"], True)
    sign_in(monkeypatch, install, member, "member", role="member", source="email")
    assert member.get("/api/devices/passkeys", base_url=ORIGIN).status_code == post(member, "/api/devices/passkeys/ask").status_code == 403
    assert new_browser().get("/api/devices/passkeys", base_url=ORIGIN).status_code == 401
    asked, before = handed(post(his, "/api/devices/passkeys/ask").get_json()["go"]), account.asked
    turn(his, False)
    good = {"answer": key.touched(passkeys.signs("count", NAME, raw(asked["n"])))}
    assert post(his, "/api/devices/passkeys", good).status_code == post(his, "/api/devices/passkeys/ask").status_code == 409
    assert read(his) == {"state": "off"} and account.asked == before
    turn(his)
    assert post(here(), "/api/devices/passkeys", good, base=HERE).get_json() == {"state": "late"}, "asked at his phone, brought at the computer"
    assert post(his, "/api/devices/passkeys", good).get_json() == {"state": "counts"}


def test_the_press_that_turns_it_on_asks_once(install, monkeypatch, here, account, short_name):  # noqa: F811
    phone = new_browser()
    sign_in(monkeypatch, install, phone)
    assert "touch" not in turn(phone, touch=True), "no passkey, no question"
    key = account.add(Passkey())
    turn(phone, False)
    account.down = True
    assert "touch" not in turn(phone, touch=True) and read(phone) == {"state": "unread"}, "it goes on without avibe.bot"
    account.down = False
    turn(phone, False)
    assert "touch" not in turn(phone), "a page that cannot ask does not use it up"
    turn(phone, False)
    assert turn(phone, touch=True)["touch"] is True
    turn(phone, False)
    assert "touch" not in turn(phone, touch=True) and read(phone)["state"] == "there", "skipped: the row offers it, nobody asks again"
    touch_here(phone, key, base=ORIGIN)
    turn(phone, False)
    assert "touch" not in turn(phone, touch=True) and read(phone)["state"] == "counts", "off and on forgets none that counts"
    assert put_guard(phone, True, touch="yes").status_code == put_guard(phone, True, more=True).status_code == 400


def test_nobody_in_from_afar_reads_no_offer_and_uses_none_up(install, monkeypatch, his, here, account):  # noqa: F811
    """The page draws no lines after the switch then. The row has the button, and the next press asks."""
    account.add(Passkey())
    turn(his, False)
    sign_out(his, "sign-out-others")
    assert his.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(his, ORIGIN), json={}).status_code == 200
    assert put_guard(here(), True, base=HERE, touch=True).get_json() == {"guard": {"on": True, "can_change": True}, "known": 0}
    put_guard(here(), False, base=HERE)
    sign_in(monkeypatch, install, his)
    assert turn(his, touch=True)["touch"] is True


@pytest.mark.parametrize("how", ["from the list", "all others", "by a late no", "by the mail's link"])
def test_a_device_of_his_that_is_signed_out_takes_the_passkey_along(install, monkeypatch, his, account, short_name, how):  # noqa: F811
    """It is synced: the same one may lie on the phone he lost, and whoever has that phone and its code would be back in at once."""
    key, phone = account.add(Passkey()), knock(install, monkeypatch)
    row, = his.get("/api/devices/waiting", base_url=ORIGIN).get_json()["waiting"]
    link, = [each["token"] for each in rows(mails) if each["device_key"] == row["id"]]
    answer(his, row["id"], True)
    sign_in(monkeypatch, install, phone)
    touch_here(his, key, base=ORIGIN)
    lost = next(each for each in listing(his)["mine"] if each["kind"] != "host" and not each["current"])["id"]
    if how == "from the list":
        sign_out(his, lost + "/sign-out")
    elif how == "all others":
        sign_out(his, "sign-out-others")
    elif how == "by a late no":
        assert answer(his, row["id"], False).get_json() == {"state": "no"}
    else:
        assert open_link(new_browser(), "/auth/new-device/end", link)["state"] == "done"
    assert not is_in(phone) and is_in(his)
    assert read(his) == {"state": "there", "names": [], "stopped": "Safari · iOS", "counted": True}
    assert "passkey" not in stands(knock(install, monkeypatch)), "nobody is offered this way"
    sign_out(his, lost + "/sign-out")
    assert touch_here(his, key, base=ORIGIN)[0] == {"state": "counts"} and "stopped" not in read(his)
    sign_out(his, lost + "/sign-out")
    assert read(his)["state"] == "counts", "an entry that is gone already takes nothing"


@pytest.mark.parametrize("how", ["by a late no", "by the mail's link"])
def test_so_does_one_that_was_let_in_and_has_not_come_yet(install, monkeypatch, his, account, short_name, how):  # noqa: F811
    key, phone = account.add(Passkey()), knock(install, monkeypatch)
    row, = his.get("/api/devices/waiting", base_url=ORIGIN).get_json()["waiting"]
    link, = [each["token"] for each in rows(mails) if each["device_key"] == row["id"]]
    touch_here(his, key, base=ORIGIN)
    answer(his, row["id"], True)
    if how == "by a late no":
        assert answer(his, row["id"], False).get_json() == {"state": "no"}
    else:
        assert open_link(new_browser(), "/auth/new-device/end", link)["state"] == "done"
    assert read(his) == {"state": "there", "names": [], "stopped": "Safari · iOS", "counted": True} and not is_in(phone)


def test_a_late_no_takes_the_passkey_along_in_its_own_write(install, monkeypatch, db):  # noqa: F811
    """The sign-out comes after it: by then the device may have signed out by itself, and that takes nothing."""
    db.counts(Passkey())
    phone = knock(install, monkeypatch)
    no = dict(key=db.waits()[0], by="device", device=None, actor="device", actor_subject="owner")
    assert db(device_guard.answer, yes=True, **no) == "yes"
    sign_in(monkeypatch, install, phone)
    assert is_in(phone) and db(device_guard.answer, yes=False, **no) == "end" and not db.listed()


def test_a_device_signed_out_before_any_counted_is_named_as_well(install, monkeypatch, his, account, short_name):  # noqa: F811
    """He signs the lost phone out first and turns this way on later: the same passkey may lie on it. A member's device is no matter of his."""
    key, lost, member = account.add(Passkey()), knock(install, monkeypatch), new_browser()
    sign_in(monkeypatch, install, member, "member", role="member", source="email")
    for row in his.get("/api/devices/waiting", base_url=ORIGIN).get_json()["waiting"]:
        answer(his, row["id"], True)
    sign_in(monkeypatch, install, lost)
    sign_in(monkeypatch, install, member, "member", role="member", source="email")
    turn(his, False)
    sign_out(his, next(each for each in listing(his)["mine"] if each["kind"] != "host" and not each["current"])["id"] + "/sign-out")
    sign_out(his, next(each for each in listing(his)["others"] if each["kind"] != "host")["id"] + "/sign-out")
    assert "touch" not in turn(his, touch=True), "the row asks, with that sentence"
    assert read(his) == {"state": "there", "names": [], "stopped": "Safari · iOS", "counted": False}
    touch_here(his, key, base=ORIGIN)
    assert read(his) == {"state": "counts", "names": ["1Password"]}


def test_a_no_to_one_that_only_waits_takes_nothing(install, monkeypatch, his, account, short_name):  # noqa: F811
    """Whoever has his mailbox can knock as often as he likes: that must not take the third way from him."""
    touch_here(his, account.add(Passkey()), base=ORIGIN)
    knock(install, monkeypatch)
    row, = his.get("/api/devices/waiting", base_url=ORIGIN).get_json()["waiting"]
    assert answer(his, row["id"], False).get_json() == {"state": "no"} and read(his)["state"] == "counts"


@pytest.mark.parametrize("when", ["while avibe.bot is asked", "before the answer"])
def test_a_touch_asked_for_before_a_sign_out_is_too_late_after_it(install, monkeypatch, his, account, short_name, when):  # noqa: F811
    """Whoever holds the lost phone asks there just before it is signed out; or he himself asked at his desk, and signs the phone out."""
    key, phone = account.add(Passkey()), knock(install, monkeypatch)
    row, = his.get("/api/devices/waiting", base_url=ORIGIN).get_json()["waiting"]
    answer(his, row["id"], True)
    sign_in(monkeypatch, install, phone)
    lost = next(each for each in listing(his)["mine"] if each["kind"] != "host" and not each["current"])["id"]
    asks_it = phone if when == "while avibe.bot is asked" else his
    asked = handed(post(asks_it, "/api/devices/passkeys/ask").get_json()["go"])
    good, says = {"answer": key.touched(passkeys.signs("count", NAME, raw(asked["n"])))}, account.answer
    if asks_it is phone:
        def slowly():
            account.answer = says
            assert sign_out(his, lost + "/sign-out").status_code == 200
            return says()

        account.answer = slowly
        assert post(phone, "/api/devices/passkeys", good).status_code == 403
    else:
        sign_out(his, lost + "/sign-out")
        assert post(his, "/api/devices/passkeys", good).get_json() == {"state": "late"}
    assert read(his)["state"] == "there" and not rows(remote_device_passkeys)


def test_his_own_sign_out_and_somebody_elses_device_take_nothing(install, monkeypatch, his, account, short_name):  # noqa: F811
    key = account.add(Passkey())
    touch_here(his, key, base=ORIGIN)
    member, laptop = new_browser(), knock(install, monkeypatch)
    sign_in(monkeypatch, install, member, "member", role="member", source="email")
    for row in his.get("/api/devices/waiting", base_url=ORIGIN).get_json()["waiting"]:
        answer(his, row["id"], True)
    sign_in(monkeypatch, install, member, "member", role="member", source="email")
    sign_in(monkeypatch, install, laptop)
    theirs = next(each for each in listing(his)["others"] if each["kind"] != "host")["id"]
    assert sign_out(his, theirs + "/sign-out").status_code == 200 and not is_in(member)
    assert laptop.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(laptop, ORIGIN), json={}).status_code == 200
    assert read(his)["state"] == "counts"


def test_the_lured_owner_reads_whom_he_nearly_let_in_once(install, monkeypatch, his, here, account):  # noqa: F811
    key = Passkey()
    touch_here(here(), account.add(key))
    stranger, owner = knock(install, monkeypatch), new_browser()
    owner.get("/auth/login?next=/", base_url=ORIGIN)  # He has a cookie of his own here, and waits for nothing.
    answer = {"answer": key.touched(passkeys.signs("prove", NAME, raw(handed(post(stranger, "/auth/new-device/passkey/ask").get_json()["go"])["n"])))}
    said = post(owner, "/auth/new-device/passkey", answer).get_json()
    assert said["state"] == "stray" and set(said["device"]) == {"name", "kind", "account", "at", "country", "via"}
    assert said["device"]["name"] == "Safari · iOS" and "203.0.113" not in str(said), "in our words, and without the address it came from"
    assert post(owner, "/auth/new-device/passkey", answer).get_json() == {"state": "stray"} == post(new_browser(), "/auth/new-device/passkey", answer).get_json()
    assert stands(stranger)["state"] == "refused" and post(stranger, "/auth/new-device/passkey", answer).get_json() == {"state": "no"}


def test_the_name_of_who_was_refused_is_short_text(install, monkeypatch, his, here, account):  # noqa: F811
    for name in ("a\u202eb", "x\x00", "a\nb", "\u200b"):
        with pytest.raises(ValueError):
            self_description({"kind": "desktop_app", "display_name": name, "installation_id": "i", "aliases": [], "app_version": "1", "system_version": "1"})
    key = Passkey()
    touch_here(here(), account.add(key))
    stranger = knock(install, monkeypatch)
    given = handed(post(stranger, "/auth/new-device/passkey/ask").get_json()["go"])
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(known.update().where(known.c.standing == "waiting").values(display_name="<a href=//evil.example>" + "x" * 90))
    answer = key.touched(passkeys.signs("prove", NAME, raw(given["n"])))
    said = post(new_browser(), "/auth/new-device/passkey", {"answer": answer})
    assert said.headers["Content-Type"].startswith("application/json") and len(said.get_json()["device"]["name"]) == 40


def test_not_for_an_organization_nor_under_a_domain_of_its_own(install, monkeypatch, his, here, account):  # noqa: F811
    person = here()
    install.remote_access.vibe_cloud.instance_kind = "organization"
    install.save()
    assert post(person, "/api/devices/passkeys/ask", base=HERE).status_code == 409
    assert read(person, HERE) == {"state": "off"} and not account.asked
    install.remote_access.vibe_cloud.instance_kind = "personal"
    install.remote_access.vibe_cloud.public_url = "https://ai.firm.example"
    install.save()
    assert post(person, "/api/devices/passkeys/ask", base=HERE).status_code == 409
    assert read(person, HERE) == {"state": "off"} and not account.asked


@pytest.mark.parametrize("body", [{}, {"answer": None}, {"answer": "x"}, {"answer": {}, "more": 1}, {"answer": {"x": "y" * 20000}}])
def test_what_is_no_answer_is_refused(install, monkeypatch, his, short_name, body):  # noqa: F811
    assert post(knock(install, monkeypatch), "/auth/new-device/passkey", body or {"nothing": 1}).status_code == 400
