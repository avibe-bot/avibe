"""The owner's passkey as third way in. Every signature is a real one; what a page of somebody else could try is tried."""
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
from tests.helpers.passkey import Passkey, raw, text
from tests.test_device_guard import HERE, answer, his as his, is_in, knock, put_guard, sign_in, stands
from tests.test_instance_device_registry import ORIGIN, install as install, listing
from tests.test_known_devices import DAY, fresh as fresh, kinds, new_browser, owed, rows, run_notices
from tests.ui_server_test_helpers import csrf_headers
from vibe import new_device_notices, remote_access
from vibe.device_metadata import self_description

NAME = "alex.avibe.bot"
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def short_name(monkeypatch):
    """The Avibe of the shared fixtures is called alex.avibe.bot; which names there are is asked on its own below."""
    monkeypatch.setattr(passkeys, "_ADDRESS", re.compile(r"https://(alex\.avibe\.bot)"))


@pytest.fixture
def db(install, his, short_name):  # noqa: F811
    """One write at a time, as home does it."""
    class Home:
        binding = remote_access.device_binding(install)

        def __call__(self, what, **how):
            with get_cached_sqlite_engine().begin() as conn:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                return what(conn, **{"binding": self.binding, "now": int(time.time()), **how})

        def make(self, key, **how):
            ask = self(passkeys.ask, about=passkeys.MAKE, name=NAME, browser=None)
            return self(self.keep, credential=key.made(passkeys.signs(passkeys.MAKE, NAME, raw(ask.bytes)), raw(ask.user), **how), made_on="Safari · macOS")

        @staticmethod
        def keep(conn, **how):
            return passkeys.make(conn, **{"subject": "owner", "epoch": "e", **how})[0]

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
    assert db.prove(db.waits()[1], answer) == ("again", None) and db.prove("nobody", answer) == ("none", None)
    assert db(db.keep, credential=answer, made_on=None) == "late"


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
    assert db.prove(rows(known)[0]["browser"], answer) == ("stray", None), "also where his browser is in and asks for nothing"
    assert db.prove(browser, answer) == ("no", None) and stands(stranger)["state"] == "refused", "and he cannot use it himself"


@pytest.mark.parametrize("what,ended", [("nobody's key", True), ("too late", True), ("another address", False), ("other bytes", False)])
def test_a_stray_answer_that_is_not_quite_his_names_nobody(install, monkeypatch, db, what, ended):  # noqa: F811
    key = Passkey()
    db.make(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    asked = db.ask(about, browser)
    answer = signed(Passkey() if what == "nobody's key" else key, b"x" * 32 if what == "other bytes" else asked, name="evil.avibe.bot" if what == "another address" else NAME)
    assert db.prove("another", answer, now=int(time.time()) + 130 * (what == "too late")) == ("stray", None)
    assert db.standing(about) == ("refused" if ended else "waiting")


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


def test_the_same_answer_once_more_is_no_other_wrong_one(install, monkeypatch, db):  # noqa: F811
    key = Passkey()
    db.make(key)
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
    db.make(key)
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
    key = Passkey(aaguid="00000000-0000-0000-0000-000000000000", count=4)
    db.make(key)
    real = signed(key, b"x" * 32)
    for invented in (made_up(), signed(Passkey(), b"x" * 32), {**real, "response": {**real["response"], "signature": text(b"s")}}):
        assert db.prove("nobody", invented) == ("none", None)
    # His own touch for a question that was replaced meanwhile is a sign, also of a key that counts.
    knock(install, monkeypatch)
    about, browser = db.waits()
    led = signed(key, db.ask(about, browser))
    db.ask(about, browser)
    assert db.prove("nobody", led) == ("stray", None) and db.standing(about) == "waiting"


def test_who_changes_nothing_takes_no_writers_place(install, monkeypatch, his, here):  # noqa: F811
    from vibe import ui_server

    make_here(here(), Passkey())
    told = []
    monkeypatch.setattr(ui_server, "_tell_devices_waiting", lambda: told.append(1))
    writer = sqlite3.connect(get_cached_sqlite_engine().url.database, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        assert post(new_browser(), "/auth/new-device/passkey", {"answer": made_up()}).get_json() == {"state": "none"}
        assert post(new_browser(), "/auth/new-device/passkey/ask").get_json() == {"state": "none"} and not told
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_five_wrong_ones_end_this_way_for_this_request(install, monkeypatch, db):  # noqa: F811
    key = Passkey()
    db.make(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    said = [db.prove(browser, signed(Passkey(), db.ask(about, browser)))[0] for _ in range(5)]
    assert said == ["again"] * 4 + ["spent"]
    assert db.prove(browser, signed(key, db.ask(about, browser))) == ("spent", None) and db.standing(about) == "waiting"
    # Asking again later, or for another key, forgets none of them.
    db(passkeys.ask, about=passkeys.MAKE, name=NAME, browser=None, now=int(time.time()) + 99999)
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
    first = next(each for each in db(lambda conn, binding, now: passkeys.listed(conn, binding)) if raw(each["credential_id"]) == keys[0].id)
    assert db(passkeys.remove, key=first["key"], actor="host", actor_subject=None)
    assert not db(passkeys.remove, key=first["key"], actor="host", actor_subject=None) and db.make(keys[1]) == "wrong", "it has it already"
    ask = db(passkeys.ask, about=passkeys.MAKE, name=NAME, browser=None)
    late = keys[5].made(passkeys.signs(passkeys.MAKE, NAME, raw(ask.bytes)), raw(ask.user))
    assert db(db.keep, credential=late, made_on=None, now=int(time.time()) + 130) == "late" == db(db.keep, credential=late, made_on=None)


def test_they_go_with_the_pairing(install, monkeypatch, db):  # noqa: F811
    from storage import device_registry

    db.make(Passkey())
    device_registry.retire_binding(db.binding, now=int(time.time()))
    with get_cached_sqlite_engine().connect() as conn:
        assert not conn.execute(select(asks)).all() and not passkeys.listed(conn, db.binding)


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


def test_what_a_real_browser_brings_back_from_the_page_is_good(install, monkeypatch, db):  # noqa: F811
    """Chromium's own answers, taken from the page once: made there, and touched."""
    kept = json.loads((FIXTURES / "confirm_page_answers.json").read_text())
    drawn = {32: [raw(kept["make"]["bytes"]), raw(kept["prove"]["bytes"])], 16: [raw(kept["user"])]}
    with monkeypatch.context() as patch:
        patch.setattr(passkeys, "secrets", SimpleNamespace(token_bytes=lambda count: drawn[count].pop(0), token_hex=lambda count: "a" * 2 * count))
        db(passkeys.ask, about=passkeys.MAKE, name=kept["at"], browser=None)
        assert db(db.keep, credential=kept["make"]["answer"], made_on=None) == "made"
    knock(install, monkeypatch)
    about, browser = db.waits()
    monkeypatch.setattr(passkeys, "secrets", SimpleNamespace(token_bytes=lambda count: drawn[count].pop(0)))
    db.ask(about, browser, name=kept["at"])
    assert db.prove(browser, kept["prove"]["answer"]) == ("yes", None)


def test_the_same_answer_twice_at_once_counts_once(install, monkeypatch, db):  # noqa: F811
    key = Passkey()
    db.make(key)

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
def test_a_key_is_worth_nothing_for_the_next_owner(install, monkeypatch, his, here, how):  # noqa: F811
    from storage import device_registry

    person, binding = here(), remote_access.device_binding(install)
    assert make_here(person, Passkey())[0]["state"] == "made"
    names(monkeypatch, "other")
    if how == "off and on again":
        assert put_guard(person, False, base=HERE).status_code == put_guard(person, True, base=HERE).status_code == 200
    else:
        device_registry.retire_binding("a pairing of before", now=int(time.time()))
        knock(install, monkeypatch, "other")
        asked, = person.get("/api/devices/waiting", base_url=HERE).get_json()["waiting"]
        assert answer(person, asked["id"], True, base=HERE).get_json() == {"state": "yes"}
    with get_cached_sqlite_engine().connect() as conn:
        assert device_guard.owner_of(conn) == "other" and not passkeys.listed(conn, binding)
    assert "passkey" not in stands(knock(install, monkeypatch, "other"))


def test_a_key_of_somebody_else_counts_for_nobody(install, monkeypatch, db):  # noqa: F811
    """Also where one were left: it neither offers the way nor opens it, nor names who was refused."""
    key = Passkey()
    db.make(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    asked = db.ask(about, browser)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_device_passkeys.update().values(subject="other"))
    assert db(lambda conn, binding, now: passkeys.way(conn, device_guard.by_key(conn, binding, about))) is None
    assert db.prove("nobody", signed(key, asked)) == ("stray", None)


def test_nobody_new_is_made_the_owner_by_it(install, monkeypatch, db):  # noqa: F811
    assert new_browser() and db.make(Passkey()) == "made"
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


def make_here(person, key):
    given = handed(post(person, "/api/devices/passkeys/ask", base=HERE).get_json()["go"])
    assert (given["do"], given["at"], given["port"]) == ("make", NAME, "5123")
    answer = key.made(passkeys.signs("make", NAME, raw(given["n"])), raw(given["user"]))
    return post(person, "/api/devices/passkeys", {"answer": answer}, base=HERE).get_json(), given


def test_who_opened_it_as_localhost_comes_back_to_the_same_computer(install, monkeypatch, his, here):  # noqa: F811
    """The page leads back to 127.0.0.1, another origin than the one he pressed at: nothing of the browser is asked of him there."""
    key, local = Passkey(), "http://localhost:5123"
    given = handed(post(here(), "/api/devices/passkeys/ask", base=local).get_json()["go"])
    assert given["port"] == "5123"
    answer = key.made(passkeys.signs("make", NAME, raw(given["n"])), raw(given["user"]))
    made = post(here(), "/api/devices/passkeys", {"answer": answer}, base=HERE).get_json()
    assert post(here(), "/api/devices/passkeys", {"answer": answer}, base=HERE).get_json() == made, "the same answer once more"
    assert here().get("/api/devices/passkeys", base_url=local).get_json()["keys"][0]["id"] == made["id"] and made["state"] == "made"


def test_from_the_waiting_page_to_the_inbox(install, monkeypatch, his, here):  # noqa: F811
    person, key = here(), Passkey()
    laptop = knock(install, monkeypatch)
    assert "passkey" not in stands(laptop), "without a key the page does not speak of one"
    assert make_here(person, key)[0]["state"] == "made"
    read = his.get("/api/devices/passkeys", base_url=ORIGIN).get_json()
    assert (read["offered"], read["here"], read["full"], len(read["keys"])) == (True, False, False, 1) and "credential_id" not in str(read)
    assert stands(laptop)["passkey"] == "ask"
    given = handed(post(laptop, "/auth/new-device/passkey/ask").get_json()["go"])
    assert set(given) == {"do", "at", "n"} and (given["do"], given["at"]) == ("prove", NAME)
    answer = key.touched(passkeys.signs("prove", NAME, raw(given["n"])))
    said = post(laptop, "/auth/new-device/passkey", {"answer": answer})
    assert said.get_json() == {"state": "yes"} and said.headers["Cache-Control"] == "no-store" and not is_in(laptop)
    assert sign_in(monkeypatch, install, laptop).headers["Location"] == "/inbox" and is_in(laptop)
    shown = next(row for row in listing(his)["mine"] if row.get("first_seen", {}).get("yes", {}).get("by") == "passkey")
    assert shown["kind"] and kinds().count("letIn") == 1


def test_the_lured_owner_reads_whom_he_nearly_let_in_once(install, monkeypatch, his, here):  # noqa: F811
    key = Passkey()
    make_here(here(), key)
    stranger, owner = knock(install, monkeypatch), new_browser()
    owner.get("/auth/login?next=/", base_url=ORIGIN)  # He has a cookie of his own here, and waits for nothing.
    answer = {"answer": key.touched(passkeys.signs("prove", NAME, raw(handed(post(stranger, "/auth/new-device/passkey/ask").get_json()["go"])["n"])))}
    said = post(owner, "/auth/new-device/passkey", answer).get_json()
    assert said["state"] == "stray" and set(said["device"]) == {"name", "kind", "account", "at", "country", "via"}
    assert said["device"]["name"] == "Safari · iOS" and "203.0.113" not in str(said), "in our words, and without the address it came from"
    assert post(owner, "/auth/new-device/passkey", answer).get_json() == {"state": "stray"} == post(new_browser(), "/auth/new-device/passkey", answer).get_json()
    assert stands(stranger)["state"] == "refused" and post(stranger, "/auth/new-device/passkey", answer).get_json() == {"state": "no"}


def test_a_key_is_made_and_kept_by_the_person_at_this_computer(install, monkeypatch, his, here):  # noqa: F811
    knock(install, monkeypatch, "member", role="member", source="email")
    agent = here(agent=True)
    for path in ("/api/devices/passkeys/ask", "/api/devices/passkeys"):
        assert post(agent, path, {"answer": {}}, base=HERE).status_code == 403
        assert post(his, path, {"answer": {}}).status_code == 403, "not from afar, by the owner neither"
    person = here()
    _, given = make_here(person, Passkey())
    assert "have" not in given and "have" in handed(post(person, "/api/devices/passkeys/ask", base=HERE).get_json()["go"]), "its keeper is told what it has"
    key, = his.get("/api/devices/passkeys", base_url=ORIGIN).get_json()["keys"]
    assert (key["keeper"], key["used_at"]) == ("apple_passwords", None)
    assert post(here(agent=True), f"/api/devices/passkeys/{key['id']}", base=HERE, method="delete").status_code == 403
    here()
    assert post(his, f"/api/devices/passkeys/{key['id']}", method="delete").get_json() == {"state": "gone"}
    assert post(his, f"/api/devices/passkeys/{key['id']}", method="delete").get_json() == {"state": "none"}


def test_the_name_of_who_was_refused_is_short_text(install, monkeypatch, his, here):  # noqa: F811
    for name in ("a\u202eb", "x\x00", "a\nb", "\u200b"):
        with pytest.raises(ValueError):
            self_description({"kind": "desktop_app", "display_name": name, "installation_id": "i", "aliases": [], "app_version": "1", "system_version": "1"})
    key = Passkey()
    make_here(here(), key)
    stranger = knock(install, monkeypatch)
    given = handed(post(stranger, "/auth/new-device/passkey/ask").get_json()["go"])
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(known.update().where(known.c.standing == "waiting").values(display_name="<a href=//evil.example>" + "x" * 90))
    answer = key.touched(passkeys.signs("prove", NAME, raw(given["n"])))
    said = post(new_browser(), "/auth/new-device/passkey", {"answer": answer})
    assert said.headers["Content-Type"].startswith("application/json") and len(said.get_json()["device"]["name"]) == 40


def test_a_new_key_is_told_at_once_and_its_mail_is_not_lost(install, monkeypatch, his, here):  # noqa: F811
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(mails.delete())
    calls, rung = run_notices(monkeypatch, None, (400, None), (429, "7200"), (204, None))
    make_here(here(), Passkey())
    row = owed()
    for age in (0, 0, 20 * DAY, 0):
        with get_cached_sqlite_engine().begin() as conn:
            conn.execute(mails.update().values(next_at=0, created_at=int(time.time()) - age))
        new_device_notices.run_once(lambda: install)
    assert not rows(mails) and len(rung) == 1 and rung[0][0] in ("A passkey was added", "新增了一把通行密钥")
    (suffix, body), *more = calls
    assert suffix == "/new-device" and len(more) == 3 and all(each == calls[0] for each in more)
    assert set(body) == {"id", "kind", "locale", "device", "at", "utc_offset_minutes"} and (body["id"], body["kind"]) == (row["id"], "passkey")
    made = {"keeper": "apple_passwords", "made_on": "Safari · macOS"}
    names = [new_device_notices._keeper({**made, **more}, language) for more, language in
             (({}, "zh"), ({}, "en"), ({"keeper": "1password"}, "zh"), ({"keeper": None}, "en"), ({"keeper": None, "made_on": None}, "zh"))]
    assert names == ["苹果「密码」", "Apple Passwords", "1Password", "Safari · macOS", "通行密钥"]


def test_a_key_that_is_gone_again_is_told_no_more_and_stands_in_the_activity(install, monkeypatch, his, here):  # noqa: F811
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(mails.delete())
    calls, rung = run_notices(monkeypatch)
    make_here(here(), Passkey())
    key, = his.get("/api/devices/passkeys", base_url=ORIGIN).get_json()["keys"]
    post(his, f"/api/devices/passkeys/{key['id']}", method="delete")
    new_device_notices.run_once(lambda: install)
    assert not rows(mails) and not calls and not rung
    gone, made = his.get("/api/devices/activity?limit=2", base_url=ORIGIN).get_json()["items"]
    assert [(each["kind"], each["name"]) for each in (made, gone)] == [("passkeyMade", "apple_passwords"), ("passkeyRemoved", "apple_passwords")]
    mine = next(row["id"] for row in listing(his)["mine"] if row["current"])
    assert gone["actor_device_id"] == mine and "actor_device_id" not in made


def test_no_key_without_its_owner_or_without_the_word_of_it(install, monkeypatch, his, here):  # noqa: F811
    person = here()
    read = person.get("/api/devices/passkeys", base_url=HERE).get_json()
    assert (read["offered"], read["makes"]) == (True, True)
    with monkeypatch.context() as patch:
        patch.setattr("vibe.account_session_revoke.pairing_epoch", lambda _config: None)
        assert post(person, "/api/devices/passkeys", {"answer": {"id": "x"}}, base=HERE).status_code == 503
    make_here(person, Passkey())
    assert put_guard(person, False, base=HERE).status_code == 200
    read = person.get("/api/devices/passkeys", base_url=HERE).get_json()
    assert (read["offered"], read["makes"], len(read["keys"])) == (True, False, 1), "off, what there is can still be taken away"
    assert post(person, "/api/devices/passkeys/ask", base=HERE).status_code == 409


def test_nobody_else_reads_or_takes_them(install, monkeypatch, his, here):  # noqa: F811
    make_here(here(), Passkey())
    member = new_browser()
    member_waits = sign_in(monkeypatch, install, member, "member", role="member", source="email")
    row = next(each for each in his.get("/api/devices/waiting", base_url=ORIGIN).get_json()["waiting"])
    assert member_waits.headers["Location"].startswith("/new-device/wait") and post(his, f"/api/devices/waiting/{row['id']}", {"yes": True}).status_code == 200
    sign_in(monkeypatch, install, member, "member", role="member", source="email")
    key = his.get("/api/devices/passkeys", base_url=ORIGIN).get_json()["keys"][0]["id"]
    assert member.get("/api/devices/passkeys", base_url=ORIGIN).status_code == 403
    assert post(member, f"/api/devices/passkeys/{key}", method="delete").status_code == 403
    assert new_browser().get("/api/devices/passkeys", base_url=ORIGIN).status_code == 401


def test_not_for_an_organization_nor_under_a_domain_of_its_own(install, monkeypatch, his, here):  # noqa: F811
    person = here()
    install.remote_access.vibe_cloud.instance_kind = "organization"
    install.save()
    assert post(person, "/api/devices/passkeys/ask", base=HERE).status_code == 409
    assert person.get("/api/devices/passkeys", base_url=HERE).get_json()["offered"] is False
    install.remote_access.vibe_cloud.instance_kind = "personal"
    install.remote_access.vibe_cloud.public_url = "https://ai.firm.example"
    install.save()
    assert post(person, "/api/devices/passkeys/ask", base=HERE).status_code == 409
    assert person.get("/api/devices/passkeys", base_url=HERE).get_json()["offered"] is False


def test_without_the_switch_and_without_a_key_nothing_is_offered(install, monkeypatch, here):  # noqa: F811
    phone = new_browser()
    sign_in(monkeypatch, install, phone)
    assert phone.get("/api/devices/passkeys", base_url=ORIGIN).get_json() == {"keys": [], "offered": False, "makes": False, "here": False, "full": False}


@pytest.mark.parametrize("body", [{}, {"answer": None}, {"answer": "x"}, {"answer": {}, "more": 1}, {"answer": {"x": "y" * 20000}}])
def test_what_is_no_answer_is_refused(install, monkeypatch, his, short_name, body):  # noqa: F811
    assert post(knock(install, monkeypatch), "/auth/new-device/passkey", body or {"nothing": 1}).status_code == 400
