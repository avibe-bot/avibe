"""The owner's passkey as third way in. Every signature is a real one; what a page of somebody else could try is tried."""
import time

import pytest
from sqlalchemy import select

from storage import device_guard, device_passkeys as passkeys
from storage.db import get_cached_sqlite_engine
from storage.models import remote_device_passkey_asks as asks, remote_known_devices as known
from tests.helpers.passkey import Passkey, raw
from tests.test_device_guard import his as his, is_in, knock, sign_in, stands
from tests.test_instance_device_registry import install as install
from tests.test_known_devices import fresh as fresh, new_browser, rows
from vibe import remote_access

NAME = "alex.avibe.bot"


@pytest.fixture
def db(install, his):  # noqa: F811
    """One write at a time, as home does it."""
    class Home:
        binding = remote_access.device_binding(install)

        def __call__(self, what, **how):
            with get_cached_sqlite_engine().begin() as conn:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                return what(conn, **{"binding": self.binding, "now": int(time.time()), **how})

        def make(self, key, **how):
            ask = self(passkeys.ask, about=passkeys.MAKE, name=NAME, browser=None)
            return self(passkeys.make, credential=key.made(passkeys.signs(passkeys.MAKE, NAME, raw(ask.bytes)), raw(ask.user), **how), made_on="Safari · macOS")

        def waits(self, at=-1):
            """The request that came last, and by which cookie."""
            row = [each for each in rows(known) if each["standing"] == "waiting"][at]
            return row["key"], row["browser"]

        def ask(self, about, browser, name=NAME, **how):
            return raw(self(passkeys.ask, about=about, name=name, browser=browser, **how).bytes)

        def prove(self, browser, answer, **how):
            return self(passkeys.prove, browser=browser, credential=answer, **how)

        def standing(self, key):
            return next(each["standing"] for each in rows(known) if each["key"] == key)

    return Home()


def signed(key, asked, name=NAME, word=passkeys.PROVE, **how):
    return key.touched(passkeys.signs(word, name, asked), **how)


def test_a_touch_lets_his_new_device_in(install, monkeypatch, db):  # noqa: F811
    key = Passkey()
    assert db.make(key) == "made"
    held, = db(lambda conn, binding, now: passkeys.listed(conn, binding))
    assert (held["keeper"], held["made_on"], held["used_at"]) == ("apple_passwords", "Safari · macOS", None)
    phone = knock(install, monkeypatch)
    about, browser = db.waits()
    assert db.prove(browser, signed(key, db.ask(about, browser))) == ("yes", None)
    assert not is_in(phone), "a yes is no session: it signs in once more"
    assert sign_in(monkeypatch, install, phone).headers["Location"] == "/inbox" and is_in(phone)
    row = next(each for each in rows(known) if each["key"] == about)
    assert row["yes_by"] == "passkey" and db(lambda conn, binding, now: passkeys.listed(conn, binding))[0]["used_at"]


def test_the_way_is_there_for_his_own_account_and_only_with_a_key(install, monkeypatch, db):  # noqa: F811
    def way(about):
        return db(lambda conn, binding, now: passkeys.way(conn, device_guard.by_key(conn, binding, about)))

    knock(install, monkeypatch)
    mine = db.waits()[0]
    assert way(mine) is None
    db.make(Passkey())
    assert way(mine) == "ask"
    knock(install, monkeypatch, "member", role="member", source="email")
    member, browser = next((each["key"], each["browser"]) for each in rows(known) if each["subject"] == "member")
    assert way(member) is None


@pytest.mark.parametrize("what", ["another Avibe's address", "the word for making", "other bytes", "another page", "framed", "nobody verified",
                                  "another name", "a key of nobody", "another handle", "signature"])
def test_an_answer_that_is_not_the_one_is_none(install, monkeypatch, db, what):  # noqa: F811
    key = Passkey()
    db.make(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    asked = db.ask(about, browser)
    good = passkeys.signs(passkeys.PROVE, NAME, asked)
    if what == "another name":
        key.name = "sandbox.avibe.bot"
    answer = {
        "another Avibe's address": lambda: signed(key, asked, name="evil.avibe.bot"),
        "the word for making": lambda: signed(key, asked, word=passkeys.MAKE),
        "other bytes": lambda: signed(key, b"x" * 32),
        "another page": lambda: key.touched(good, origin="https://evil.avibe.bot"),
        "framed": lambda: key.touched(good, crossOrigin=True, topOrigin="https://alex.avibe.bot"),
        "nobody verified": lambda: key.touched(good, flags=0x01),
        "another name": lambda: key.touched(good),
        "a key of nobody": lambda: Passkey().touched(good, user=key.user),
        "another handle": lambda: key.touched(good, user=b"somebody"),
        "signature": lambda: {**(sent := key.touched(good)), "response": {**sent["response"], "signature": sent["response"]["signature"][:-6] + "AAAAAA"}},
    }[what]()
    assert db.prove(browser, answer) == ("again", None) and db.standing(about) == "waiting"


@pytest.mark.parametrize("answer", [None, {}, [], {"response": None}, {"response": {"clientDataJSON": "%%"}}, {"response": {"clientDataJSON": "e30"}}, "x"])
def test_whatever_is_sent_is_an_answer_and_no_error(install, monkeypatch, db, answer):  # noqa: F811
    db.make(Passkey())
    knock(install, monkeypatch)
    assert db.prove(db.waits()[1], answer) == ("again", None) and db.prove("nobody", answer) == ("stray", None)
    assert db(passkeys.make, credential=answer, made_on=None) == "late"


def test_who_lures_him_gets_nothing_and_is_ended(install, monkeypatch, db):  # noqa: F811
    """A stranger waits here and sends the owner to the page with the true address: the answer comes back in the owner's browser."""
    key = Passkey()
    db.make(key)
    stranger = knock(install, monkeypatch)
    about, browser = db.waits()
    answer = signed(key, db.ask(about, browser))
    said, row = db.prove("the owner's browser", answer)
    assert said == "stray" and row["key"] == about and db.standing(about) == "refused"
    assert db.prove("the owner's browser", answer) == ("stray", None), "the facts are given once"
    assert db.prove(browser, answer) == ("no", None) and stands(stranger)["state"] == "refused", "and he cannot use it himself"


def test_a_stray_answer_by_nobodys_key_names_nobody(install, monkeypatch, db):  # noqa: F811
    db.make(Passkey())
    knock(install, monkeypatch)
    about, browser = db.waits()
    assert db.prove("another", signed(Passkey(), db.ask(about, browser))) == ("stray", None) and db.standing(about) == "refused"


def test_once_for_two_minutes_and_only_the_last_question(install, monkeypatch, db):  # noqa: F811
    key, now = Passkey(), int(time.time())
    db.make(key)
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
    db.make(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    answer = signed(key, db.ask(about, browser))
    db(device_guard.answer, key=about, yes=False, by="device", device="Phone", actor="x", actor_subject="owner")
    assert db.prove(browser, answer) == ("no", None) and db.standing(about) == "refused"


def test_five_wrong_ones_end_this_way_for_this_request(install, monkeypatch, db):  # noqa: F811
    key = Passkey()
    db.make(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    said = [db.prove(browser, signed(Passkey(), db.ask(about, browser)))[0] for _ in range(5)]
    assert said == ["again"] * 4 + ["spent"]
    assert db.prove(browser, signed(key, db.ask(about, browser))) == ("spent", None) and db.standing(about) == "waiting"
    # Asking again later, or for another key, forgets none of them.
    db(passkeys.ask, about=passkeys.MAKE, name=NAME, browser=None, now=int(time.time()) + 999)
    assert next(each["wrong"] for each in rows(asks) if each["about"] == about) >= 5


def test_a_counter_that_goes_back_is_a_copy(install, monkeypatch, db):  # noqa: F811
    key = Passkey(aaguid="00000000-0000-0000-0000-000000000000", count=7)
    db.make(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    key.count = 3
    assert db.prove(browser, signed(key, db.ask(about, browser))) == ("again", None)
    key.count = 9
    assert db.prove(browser, signed(key, db.ask(about, browser))) == ("yes", None)


def test_making_one(db):
    keys = [Passkey() for _ in range(6)]
    assert db.make(keys[0], crossOrigin=True) == "wrong" and db.make(keys[0], origin="https://alex.avibe.bot") == "wrong"
    assert db.make(keys[0], flags=0x41) == "wrong", "nobody was verified"
    assert [db.make(key) for key in keys] == ["made"] * 5 + ["full"]
    first = db(lambda conn, binding, now: passkeys.listed(conn, binding))[0]
    assert db(lambda conn, binding, now: passkeys.remove(conn, binding=binding, key=first["key"]))
    assert not db(lambda conn, binding, now: passkeys.remove(conn, binding=binding, key=first["key"])) and db.make(keys[1]) == "wrong", "it has it already"
    ask = db(passkeys.ask, about=passkeys.MAKE, name=NAME, browser=None)
    late = keys[5].made(passkeys.signs(passkeys.MAKE, NAME, raw(ask.bytes)), raw(ask.user))
    assert db(passkeys.make, credential=late, made_on=None, now=int(time.time()) + 130) == "late" == db(passkeys.make, credential=late, made_on=None)


def test_they_go_with_the_pairing(install, monkeypatch, db):  # noqa: F811
    from storage import device_registry

    db.make(Passkey())
    device_registry.retire_binding(db.binding, now=int(time.time()))
    with get_cached_sqlite_engine().connect() as conn:
        assert not conn.execute(select(asks)).all() and not passkeys.listed(conn, db.binding)


@pytest.mark.parametrize("url,name", [("https://alex.avibe.bot", "alex.avibe.bot"), ("https://Alex.avibe.bot/", "alex.avibe.bot"), ("https://ai.firm.example", None),
                                      ("https://a.b.avibe.bot", None), ("http://alex.avibe.bot", None), ("https://alex.avibe.bot.evil.example", None),
                                      ("https://alex.avibe.bot:444", None), ("https://avibe.bot", None), ("", None), (None, None), ("https://x@alex.avibe.bot", None)])
def test_only_an_avibes_own_name_is_signed(url, name):
    assert passkeys.address(url) == name


def test_nobody_new_is_made_the_owner_by_it(install, monkeypatch, db):  # noqa: F811
    assert new_browser() and db.make(Passkey()) == "made"
    with get_cached_sqlite_engine().connect() as conn:
        assert device_guard.owner_of(conn) == "owner"
