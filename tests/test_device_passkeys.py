"""The owner's passkey as third way in. Every signature is a real one; what a page of somebody else could try is tried."""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import threading
import time

import pytest

from storage import device_guard, device_passkeys as passkeys, known_devices
from storage.db import get_cached_sqlite_engine
from storage.models import remote_device_passkey_asks as asks, remote_device_passkeys, remote_known_devices as known, remote_new_device_mails as mails
from storage.vault_webauthn import WebAuthnRpContext
from tests.helpers.passkey import Passkey, raw, text
from tests.test_device_guard import HERE, answer, his as his, is_in, knock, put_guard, sign_in, sign_out, stands, turn
from tests.test_instance_device_registry import ORIGIN, install as install, listing
from tests.test_known_devices import ask as open_link, fresh as fresh, kinds, new_browser, rows, run_notices
from tests.ui_server_test_helpers import csrf_headers
from vibe import new_device_notices, remote_access

NAME = ORIGIN.removeprefix("https://")
AT = WebAuthnRpContext(ORIGIN, NAME)


def new_key(**how):
    return Passkey(name=NAME, **how)


@pytest.fixture
def db(install, his):  # noqa: F811
    """One write at a time, as home does it."""
    class Home:
        binding = remote_access.device_binding(install)

        def __call__(self, what, **how):
            with get_cached_sqlite_engine().begin() as conn:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                return what(conn, **{"binding": self.binding, "now": int(time.time()), **how})

        def makes(self, key, **how):
            return self.settle(key.made(self.asks_him(passkeys.MAKE), **how))

        def asks_him(self, do, browser="his"):
            return raw(self(passkeys.ask, about=do, browser=browser))

        def settle(self, answer, browser="his", **how):
            return self(passkeys.settle, subject="owner", at=AT, browser=browser, credential=answer, **how)

        def standing(self, subject="owner", at=AT):
            return self(lambda conn, binding, now: passkeys.standing(conn, binding, subject, at))

        def waits(self, at=-1):
            """The request that came last, and by which cookie."""
            row = [each for each in rows(known) if each["standing"] == "waiting"][at]
            return row["key"], row["browser"]

        def ask(self, about, browser, **how):
            return raw(self(passkeys.ask, about=about, browser=browser, **how))

        def prove(self, browser, answer, **how):
            return self(passkeys.prove, **{"at": AT, **how}, browser=browser, credential=answer)

        def request(self, key):
            return next(each["standing"] for each in rows(known) if each["key"] == key)

    return Home()


def test_a_touch_lets_his_new_device_in(install, monkeypatch, db):  # noqa: F811
    key = new_key()
    assert db.makes(key) == "made"
    assert db.standing() == {"state": "counts", "keeper": "1password", "made_at": rows(remote_device_passkeys)[0]["made_at"]}
    phone = knock(install, monkeypatch)
    about, browser = db.waits()
    assert db.prove(browser, key.touched(db.ask(about, browser))) == "yes"
    assert not is_in(phone), "a yes is no session: it signs in once more"
    assert sign_in(monkeypatch, install, phone).headers["Location"] == "/inbox" and is_in(phone)
    row = next(each for each in rows(known) if each["key"] == about)
    assert row["yes_by"] == "passkey" and rows(remote_device_passkeys)[0]["used_at"]


def test_the_way_is_there_for_his_own_account_and_only_with_a_key(install, monkeypatch, db):  # noqa: F811
    def way(about):
        return db(lambda conn, binding, now: passkeys.way(conn, device_guard.by_key(conn, binding, about), AT))

    knock(install, monkeypatch)
    mine = db.waits()[0]
    assert way(mine) is None
    db.makes(new_key())
    assert way(mine) == "ask"
    knock(install, monkeypatch, "member", role="member", source="email")
    assert way(next(each["key"] for each in rows(known) if each["subject"] == "member")) is None


WRONG = {"avibe.bot itself": {"origin": "https://avibe.bot"}, "another Avibe's page": {"origin": "https://evil-app.avibe.bot"}, "the computer itself": {"origin": HERE},
         "the same name without TLS": {"origin": f"http://{NAME}"}, "framed": {"crossOrigin": True, "topOrigin": ORIGIN}, "nobody there": {"flags": 0x1C}, "nobody verified": {"flags": 0x19}}


@pytest.mark.parametrize("what", [*WRONG, "other bytes", "another name", "a key of nobody", "signature", "somebody else's holder"])
def test_a_touch_that_is_not_the_one_lets_nobody_in(install, monkeypatch, db, what):  # noqa: F811
    key = new_key()
    db.makes(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    asked = db.ask(about, browser)
    if what == "another name":
        key.name = "avibe.bot"
    answer = {
        "other bytes": lambda: key.touched(b"x" * 32),
        "another name": lambda: key.touched(asked, origin=ORIGIN),
        "a key of nobody": lambda: new_key().touched(asked),
        "signature": lambda: {**(sent := key.touched(asked)), "response": {**sent["response"], "signature": sent["response"]["signature"][:-6] + "AAAAAA"}},
        "somebody else's holder": lambda: key.touched(asked, user=b"avibe-vault"),
    }.get(what, lambda: key.touched(asked, **WRONG.get(what, {})))()
    assert db.prove(browser, answer) == ("late" if what == "other bytes" else "again") and db.request(about) == "waiting"


@pytest.mark.parametrize("what", [*WRONG, "other bytes", "another name", "a touch and no making"])
def test_a_key_is_made_only_on_his_own_page(db, what):
    key = new_key()
    asked = db.asks_him(passkeys.MAKE)
    if what == "another name":
        key.name = "avibe.bot"
    answer = (key.touched(asked) if what == "a touch and no making" else key.made(b"x" * 32) if what == "other bytes" else
              key.made(asked, **{"origin": ORIGIN, **({"flags": WRONG[what]["flags"] | 0x40} if "flags" in WRONG.get(what, {}) else WRONG.get(what, {}))}))
    assert db.settle(answer) == ("late" if what == "other bytes" else "wrong") and db.standing() == {"state": "none"}


def test_a_question_is_good_for_what_it_was_asked_for(install, monkeypatch, db):  # noqa: F811
    """Making a key, touching it again, or letting in this one device: the answer to one is no answer to another."""
    key = new_key()
    knock(install, monkeypatch)
    about, browser = db.waits()
    assert db.settle(key.made(db.ask(about, browser)), browser=browser) == "late" and db.standing() == {"state": "none"}, "a device that waits makes none"
    db.makes(key)
    assert db.prove(browser, key.touched(db.asks_him(passkeys.TOUCH, browser))) == "late"
    knock(install, monkeypatch)
    (first, _), (second, other) = db.waits(0), db.waits(1)
    answer = key.touched(db.ask(first, browser))
    assert db.prove(other, answer) == "late" and {db.request(first), db.request(second)} == {"waiting"}, "another browser brings it"
    assert db.prove(browser, answer) == "yes" and db.request(second) == "waiting"


def nested(depth):
    return b"\x81" * depth + b"\x00"


@pytest.mark.parametrize("answer", [None, {}, [], {"response": None}, {"response": {"clientDataJSON": "%%"}}, {"response": {"clientDataJSON": "e30"}}, "x"])
def test_whatever_is_sent_is_an_answer_and_no_error(install, monkeypatch, db, answer):  # noqa: F811
    db.makes(new_key())
    knock(install, monkeypatch)
    assert db.prove(db.waits()[1], answer) == db.prove("nobody", answer) == db.settle(answer) == "late"


@pytest.mark.parametrize("object_", [b"", b"\xff", nested(9000), b"\xa1\x80\x00", b"\xa1\x68authData\x41x"])
def test_a_broken_making_makes_none(db, object_):
    nameless = new_key()
    nameless.id = b""
    assert db.settle({**nameless.made(db.asks_him(passkeys.MAKE)), "rawId": "="}) == "wrong"
    made = new_key().made(db.asks_him(passkeys.MAKE))
    made["response"]["attestationObject"] = text(object_)
    assert db.settle(made) == "wrong" and db.standing() == {"state": "none"}


def test_once_and_for_five_minutes(install, monkeypatch, db):  # noqa: F811
    key, now = new_key(), int(time.time())
    db.makes(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    answer = key.touched(db.ask(about, browser))
    assert db.prove(browser, answer, now=now + 310) == "late" and db.request(about) == "waiting"
    assert db.prove(browser, answer) == "late", "spent, also where it was late"
    answer = key.touched(db.ask(about, browser))
    assert db.prove(browser, answer) == "yes" and db.prove(browser, answer) == "late"
    made = new_key().made(db.asks_him(passkeys.MAKE))
    assert db.settle(made, now=now + 310) == db.settle(made) == "late" and db.standing()["state"] == "counts"


def test_two_open_pages_do_not_take_the_question_from_each_other(db):
    """Nor does one page, that asks anew while the browser beside it still has the one from before."""
    phone, desk, beside = db.asks_him(passkeys.MAKE, "phone"), db.asks_him(passkeys.MAKE, "desk"), db.asks_him(passkeys.MAKE, "desk")
    assert db.settle(new_key().made(phone), "desk") == "late"
    for asked, browser in ((desk, "desk"), (beside, "desk"), (phone, "phone")):
        assert db.settle(new_key().made(asked), browser) == "made"
    assert len(rows(remote_device_passkeys)) == 1, "the later one took the place of the other"


def test_who_asks_and_asks_has_few_open(install, monkeypatch, db):  # noqa: F811
    knock(install, monkeypatch)
    about, browser = db.waits()
    db.makes(key := new_key())
    first, *_, last = [db.ask(about, browser, now=int(time.time()) + each) for each in range(12)]
    assert len(rows(asks)) == passkeys.MOST_OPEN
    assert db.prove(browser, key.touched(first)) == "late" and db.prove(browser, key.touched(last)) == "yes"
    db.asks_him(passkeys.MAKE)
    db(passkeys.ask, about=passkeys.MAKE, browser="his", now=int(time.time()) + 400)
    assert len(rows(asks)) == 1, "what is over goes"


def test_a_no_wins(install, monkeypatch, db):  # noqa: F811
    key = new_key()
    db.makes(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    answer = key.touched(db.ask(about, browser))
    db(device_guard.answer, key=about, yes=False, by="device", device="Phone", actor="x", actor_subject="owner")
    assert db.prove(browser, answer) == "refused" == db.request(about)


def test_five_wrong_ones_end_this_way_for_this_request(install, monkeypatch, db):  # noqa: F811
    key = new_key()
    db.makes(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    assert [db.prove(browser, new_key().touched(db.ask(about, browser))) for _ in range(5)] == ["again"] * 4 + ["spent"]
    assert db.prove(browser, key.touched(db.ask(about, browser))) == "spent" and db.request(about) == "waiting"
    # Asking again later, or in the settings, forgets none of them.
    db(passkeys.ask, about=passkeys.MAKE, browser="his", now=int(time.time()) + 80000)
    assert sum(each["wrong"] for each in rows(asks) if each["about"] == about) == 5


def test_a_counter_that_goes_back_is_a_copy(install, monkeypatch, db):  # noqa: F811
    key = new_key(count=7)
    db.makes(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    key.count = 3
    assert db.prove(browser, key.touched(db.ask(about, browser))) == "again"
    key.count = 9
    assert db.prove(browser, key.touched(db.ask(about, browser))) == "yes"


def test_a_new_one_takes_the_place_of_the_old(install, monkeypatch, db):  # noqa: F811
    old, new = new_key(), new_key(keeper="fbfc3007-154e-4ecc-8c0b-6e020557d7bd")
    assert db.makes(old) == db.makes(new) == "made" and db.standing()["keeper"] == "apple_passwords"
    knock(install, monkeypatch)
    about, browser = db.waits()
    assert db.prove(browser, old.touched(db.ask(about, browser))) == "again"
    assert db.prove(browser, new.touched(db.ask(about, browser))) == "yes"


def test_the_same_touch_twice_at_once_counts_once(install, monkeypatch, db):  # noqa: F811
    key = new_key()
    db.makes(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    answer, start = key.touched(db.ask(about, browser)), threading.Barrier(2)
    with ThreadPoolExecutor(2) as both:
        said = list(both.map(lambda _: (start.wait(), db.prove(browser, answer))[1], range(2)))
    assert sorted(said) == ["late", "yes"] and kinds().count("letIn") == 1


def test_it_goes_with_the_pairing(install, monkeypatch, db):  # noqa: F811
    from storage import device_registry

    db.makes(new_key())
    db.asks_him(passkeys.MAKE)
    device_registry.retire_binding(db.binding, now=int(time.time()))
    assert not rows(asks) and not rows(remote_device_passkeys)


def test_a_changed_address_ends_it_for_good(install, monkeypatch, db):  # noqa: F811
    """Also where this Avibe gets the old name back: who had it meanwhile could have asked for a touch."""
    from storage import device_registry

    key = new_key()
    db.makes(key)
    asked = db.asks_him(passkeys.MAKE)
    knock(install, monkeypatch)
    about, browser = db.waits()
    assert db.standing(at=WebAuthnRpContext("https://new.avibe.bot", "new.avibe.bot")) == {"state": "moved"}, "also before the change was written here"
    device_registry.sign_out(db.binding, None, owner=True, caller=None, device_id=None, now=int(time.time()), lifetime=90 * 86400, address_change=True)
    assert db.standing() == {"state": "moved"} and db.prove(browser, key.touched(db.ask(about, browser))) == "late"
    assert db.settle(new_key().made(asked)) == "late"
    assert db.makes(new_key()) == "made" and db.standing()["state"] == "counts"


@pytest.mark.parametrize("url,name", [("https://alex-app.avibe.bot", "alex-app.avibe.bot"), ("https://Alex-app.avibe.bot/", "alex-app.avibe.bot"), ("https://ai.firm.example", "ai.firm.example"),
                                      ("http://alex-app.avibe.bot", None), ("http://localhost:5123", None), ("https://127.0.0.1", None), ("https://x@alex-app.avibe.bot", None),
                                      ("", None), (None, None), ("https://[", None)])
def test_where_a_passkey_can_be_made(url, name):
    at = passkeys.place(url)
    assert (at and at.rp_id) == name and (at is None or at.origin == f"https://{name}")


def names(monkeypatch, subject):
    """Whom avibe.bot calls the owner from now on."""
    from core.handlers import mobile_health

    monkeypatch.setattr(mobile_health, "remembered_owner", lambda _config: ({"owner_subject": subject, "owner": ""}, 0))


# ── Through the pages' own requests ──────────────────────────────────────────────────────────────────


def post(browser, path, body=None, base=ORIGIN, method="post"):
    return getattr(browser, method)(path, base_url=base, headers=csrf_headers(browser, base), json=body or {})


@pytest.fixture
def here(install, monkeypatch):  # noqa: F811
    """The person at the computer, and an Agent there."""
    from vibe.local_caller import Caller

    def sits(agent=False):
        monkeypatch.setattr("vibe.local_caller.local_caller", lambda *_a, **_k: Caller("curl", "carries a Session", "ses1") if agent else Caller("Safari"))
        return new_browser()

    return sits


@pytest.fixture(autouse=True)
def told(monkeypatch):
    """What his devices are told, and which one is left out."""
    said, rang = [], threading.Event()

    def push(title, line, tag, pending, *, but=None):
        said.append((title, line, but))
        rang.set()

    monkeypatch.setattr("core.web_push_notifications.push_new_device", push)
    said_within = lambda: (rang.wait(5), said)[1]  # noqa: E731
    said_within.so_far = said
    return said_within


def asked_by(person, do, base=ORIGIN):
    """The question, as the page gets it that will ask for the touch: this one, or at the computer the browser beside it."""
    given = post(person, "/api/devices/passkeys/ask", {"do": do}, base).get_json()
    if base == ORIGIN:
        question = given["question"]
    else:
        page, _, behind = given["go"].partition("#")
        assert page == f"{ORIGIN}/new-device/passkey"
        until, *question = behind.split(".")
        question = dict(zip(("do", "n", "id"), question))
        assert 0 < int(until) - time.time() <= passkeys.ASK_SECONDS
    assert question["do"] == do and len(raw(question.pop("id", ""))) == (0 if do == "make" else 20) and set(question) == {"do", "n"}
    return raw(question["n"])


def makes(person, key, **how):
    return post(person, "/api/devices/passkeys", {"answer": key.made(asked_by(person, "make"), **how)}).get_json()


def touches(person, key):
    return post(person, "/api/devices/passkeys", {"answer": key.touched(asked_by(person, "touch"))}).get_json()


def read(browser, base=ORIGIN):
    return browser.get("/api/devices/passkeys", base_url=base).get_json()


def proves(browser, key):
    given = post(browser, "/auth/new-device/passkey/ask").get_json()
    assert given["state"] == "ask" and set(given["question"]) == {"do", "n", "id"}
    return post(browser, "/auth/new-device/passkey", {"answer": key.touched(raw(given["question"]["n"]))})


def test_from_the_settings_to_the_waiting_page_to_the_inbox(install, monkeypatch, his, told):  # noqa: F811
    key, laptop = new_key(), knock(install, monkeypatch)
    assert read(his) == {"state": "none"} and "passkey" not in stands(laptop)
    assert makes(his, key) == {"state": "made"} and read(his)["state"] == "counts"
    assert stands(laptop)["passkey"] == "ask"
    said = proves(laptop, key)
    assert said.get_json() == {"state": "yes"} and said.headers["Cache-Control"] == "no-store" and not is_in(laptop)
    assert sign_in(monkeypatch, install, laptop).headers["Location"] == "/inbox" and is_in(laptop)
    assert any(row.get("first_seen", {}).get("yes", {}).get("by") == "passkey" for row in listing(his)["mine"])
    assert kinds().count("letIn") == 1 and kinds().count("passkeyCounts") == 1
    me = next(each["id"] for each in listing(his)["mine"] if each["current"])
    (_, line, but), = told()
    assert but == me and line.startswith("Safari · iOS"), "his other devices hear of it, and from which one"


@pytest.mark.parametrize("when", ["at once", "another one waits", "the mail is out"])
def test_he_hears_of_whom_his_passkey_let_in(install, monkeypatch, his, told, when):  # noqa: F811
    """None of his devices said this yes. What was owed about the device goes out all the same, now as a sign-in, and not put off."""
    calls, _ = run_notices(monkeypatch, *[(204, None)] * 9)

    def goes_out():
        for _ in range(4):
            new_device_notices.run_once(lambda: install)
        return [(body["kind"], known_devices.link_hash(body["token"])) for _suffix, body in calls]

    key = new_key()
    makes(his, key)
    if when == "another one waits":
        knock(install, monkeypatch)
    goes_out()
    laptop = knock(install, monkeypatch)
    its = rows(known)[-1]["link_hash"]
    if when != "at once":
        assert ((("asks", its) in goes_out()) is (when == "the mail is out")), "one notice in ten minutes about the same account"
    assert proves(laptop, key).get_json() == {"state": "yes"}
    sign_in(monkeypatch, install, laptop)
    assert is_in(laptop) and [kind for kind, link in goes_out() if link == its] == ["asks" if when == "the mail is out" else "signed_in"]
    token = next(body["token"] for _suffix, body in calls if known_devices.link_hash(body["token"]) == its)
    assert open_link(new_browser(), "/auth/new-device/end", token)["state"] == "done" and not is_in(laptop) and read(his)["state"] == "stopped"


def test_at_the_computer_the_browser_beside_it_makes_it(install, monkeypatch, his, here, told):  # noqa: F811
    """That browser is at this Avibe's own address, and nobody is signed in there."""
    person, browser, key = here(), new_browser(), new_key()
    answer = {"answer": key.made(asked_by(person, "make", HERE))}
    assert post(his, "/api/devices/passkeys", answer).get_json() == {"state": "late"}, "asked at the computer, and not by his phone"
    assert post(browser, "/auth/new-device/passkey", answer).get_json() == {"state": "made"}
    assert read(person, HERE)["state"] == read(his)["state"] == "counts"
    assert post(browser, "/auth/new-device/passkey", answer).get_json() == {"state": "late"}, "once"
    assert told()[0][2] is None
    answer = {"answer": new_key().made(asked_by(person, "make", HERE))}
    turn(his, False)
    assert post(browser, "/auth/new-device/passkey", answer).get_json() == {"state": "late"}, "none is made while the switch is off"


def test_it_is_his_and_only_with_the_switch_on(install, monkeypatch, his, here, told):  # noqa: F811
    """With the switch off whoever signs in as him could prepare a key of his own."""
    key, agent = new_key(), here(agent=True)
    for path, body, method in (("/ask", {"do": "make"}, "post"), ("", {"answer": {}}, "post"), ("", {}, "delete")):
        assert post(agent, "/api/devices/passkeys" + path, body, HERE, method).status_code == 403
    here()
    member = new_browser()
    sign_in(monkeypatch, install, member, "member", role="member", source="email")
    row, = his.get("/api/devices/waiting", base_url=ORIGIN).get_json()["waiting"]
    answer(his, row["id"], True)
    sign_in(monkeypatch, install, member, "member", role="member", source="email")
    waits = knock(install, monkeypatch)
    for who, status in ((member, 403), (waits, 401), (new_browser(), 401)):
        assert who.get("/api/devices/passkeys", base_url=ORIGIN).status_code == status
        assert post(who, "/api/devices/passkeys/ask", {"do": "make"}).status_code == post(who, "/api/devices/passkeys", method="delete").status_code == status
    asked = asked_by(his, "make")
    turn(his, False)
    good = {"answer": key.made(asked)}
    assert post(his, "/api/devices/passkeys", good).status_code == post(his, "/api/devices/passkeys/ask", {"do": "make"}).status_code == 409
    assert read(his) == {"state": "off"}
    turn(his)
    assert not rows(remote_device_passkeys) and not told.so_far
    assert post(his, "/api/devices/passkeys/ask", {"do": "touch"}).status_code == 409, "nothing was stopped"


def test_who_changes_nothing_takes_no_writers_place(install, monkeypatch, his):  # noqa: F811
    """A page of a partner at this address can send what the waiting page sends. In a browser that does not wait it gets no question."""
    from vibe import ui_server

    makes(his, new_key())
    laptop = knock(install, monkeypatch)
    for_another = new_key().touched(raw(post(laptop, "/auth/new-device/passkey/ask").get_json()["question"]["n"]))
    after_he_left = new_key().touched(raw(post(laptop, "/auth/new-device/passkey/ask").get_json()["question"]["n"]))
    post(laptop, "/auth/new-device/leave")
    woken = []
    monkeypatch.setattr(ui_server, "_tell_devices_waiting", lambda: woken.append(1))
    writer = sqlite3.connect(get_cached_sqlite_engine().url.database, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        for who in (new_browser(), his):
            assert post(who, "/auth/new-device/passkey/ask").get_json() == {"state": "none"}
            for said in (new_key().touched(b"x" * 32), for_another):
                assert post(who, "/auth/new-device/passkey", {"answer": said}).get_json() == {"state": "late"}
        assert post(laptop, "/auth/new-device/passkey", {"answer": after_he_left}).get_json() == {"state": "late"} and not woken
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_the_browser_is_told_which_key_to_ask_for(install, monkeypatch, his):  # noqa: F811
    makes(his, key := new_key())
    assert raw(post(knock(install, monkeypatch), "/auth/new-device/passkey/ask").get_json()["question"]["id"]) == key.id


def test_he_takes_it_away(install, monkeypatch, his):  # noqa: F811
    key, laptop = new_key(), knock(install, monkeypatch)
    makes(his, key)
    asked = raw(post(laptop, "/auth/new-device/passkey/ask").get_json()["question"]["n"])
    assert post(his, "/api/devices/passkeys", method="delete").get_json() == {"state": "none"}
    assert "passkey" not in stands(laptop)
    assert post(laptop, "/auth/new-device/passkey", {"answer": key.touched(asked)}).get_json() == {"state": "late"} and stands(laptop)["state"] == "waiting"


def test_off_and_on_keeps_it_and_he_reads_that_it_is_there(install, monkeypatch, his):  # noqa: F811
    makes(his, new_key())
    turn(his, False)
    turn(his)
    assert read(his)["state"] == "counts"


@pytest.mark.parametrize("how", ["from the list", "all others", "by a late no", "by the mail's link"])
@pytest.mark.parametrize("came", [True, False])
def test_a_device_of_his_that_is_signed_out_stops_it(install, monkeypatch, his, how, came):  # noqa: F811
    """It is synced: the same one may lie on the phone he lost, and whoever has that phone and its code would be back in at once."""
    key, phone = new_key(), knock(install, monkeypatch)
    row, = his.get("/api/devices/waiting", base_url=ORIGIN).get_json()["waiting"]
    link, = [each["token"] for each in rows(mails) if each["device_key"] == row["id"]]
    makes(his, key)
    answer(his, row["id"], True)
    if came:
        sign_in(monkeypatch, install, phone)
    elif how in ("from the list", "all others"):
        pytest.skip("let in and not come yet: it stands in no list")
    lost = next((each for each in listing(his)["mine"] if each["kind"] != "host" and not each["current"]), {"id": ""})["id"]
    heard = []
    monkeypatch.setattr("vibe.sse_broker.broker.publish", lambda event, _data: heard.append((event, rows(remote_device_passkeys)[0]["stopped"])))
    if how == "from the list":
        sign_out(his, lost + "/sign-out")
    elif how == "all others":
        sign_out(his, "sign-out-others")
    elif how == "by a late no":
        assert answer(his, row["id"], False).get_json() == {"state": "no"}
    else:
        assert open_link(new_browser(), "/auth/new-device/end", link)["state"] == "done"
    assert ("devices.waiting", "Safari · iOS") in heard, "a page of his that is open elsewhere asks again, and then it is stopped"
    assert not is_in(phone) and is_in(his)
    assert (stopped := read(his))["state"] == "stopped" and (stopped["stopped"], stopped["keeper"]) == ("Safari · iOS", "1password")
    assert "passkey" not in stands(knock(install, monkeypatch)), "nobody is offered this way"
    assert post(his, "/api/devices/passkeys", {"answer": new_key().touched(asked_by(his, "touch"))}).get_json() == {"state": "wrong"} and read(his) == stopped
    assert touches(his, key) == {"state": "counts"} and read(his)["state"] == "counts"
    if came:
        sign_out(his, lost + "/sign-out")
        assert read(his)["state"] == "counts", "an entry that is gone already takes nothing"


def test_it_is_stopped_in_the_write_of_the_no_itself(install, monkeypatch, db):  # noqa: F811
    """The sign-out comes after it: by then the device may have signed out by itself, and that takes nothing."""
    db.makes(new_key())
    phone = knock(install, monkeypatch)
    no = dict(key=db.waits()[0], by="device", device=None, actor="device", actor_subject="owner")
    assert db(device_guard.answer, yes=True, **no) == "yes"
    sign_in(monkeypatch, install, phone)
    assert is_in(phone) and db(device_guard.answer, yes=False, **no) == "end" and db.standing()["state"] == "stopped"


def test_a_question_asked_before_a_sign_out_is_too_late_after_it(install, monkeypatch, his):  # noqa: F811
    """Whoever holds the lost phone asks there just before it is signed out; or he himself asked at his desk, and signs the phone out."""
    key, phone = new_key(), knock(install, monkeypatch)
    row, = his.get("/api/devices/waiting", base_url=ORIGIN).get_json()["waiting"]
    answer(his, row["id"], True)
    sign_in(monkeypatch, install, phone)
    makes(his, key)
    at_the_phone, at_his_desk = new_key().made(asked_by(phone, "make")), new_key().made(asked_by(his, "make"))
    sign_out(his, next(each for each in listing(his)["mine"] if each["kind"] != "host" and not each["current"])["id"] + "/sign-out")
    assert post(phone, "/api/devices/passkeys", {"answer": at_the_phone}).status_code in (401, 403)
    assert post(his, "/api/devices/passkeys", {"answer": at_his_desk}).get_json() == {"state": "late"} and read(his)["state"] == "stopped"


def test_a_touch_signed_before_a_sign_out_lets_nobody_in_after_the_next_one(install, monkeypatch, his):  # noqa: F811
    """Whoever holds the lost phone signs for a device that waits, and keeps the answer; the owner signs the phone out and touches the key again at once."""
    key, phone = new_key(), knock(install, monkeypatch)
    row, = his.get("/api/devices/waiting", base_url=ORIGIN).get_json()["waiting"]
    answer(his, row["id"], True)
    sign_in(monkeypatch, install, phone)
    makes(his, key)
    laptop = knock(install, monkeypatch)
    kept = {"answer": key.touched(raw(post(laptop, "/auth/new-device/passkey/ask").get_json()["question"]["n"]))}
    sign_out(his, next(each for each in listing(his)["mine"] if each["kind"] != "host" and not each["current"])["id"] + "/sign-out")
    assert touches(his, key) == {"state": "counts"}
    assert post(laptop, "/auth/new-device/passkey", kept).get_json() == {"state": "late"} and stands(laptop)["state"] == "waiting"
    assert proves(laptop, key).get_json() == {"state": "yes"}


def test_what_does_not_stop_it(install, monkeypatch, his):  # noqa: F811
    """His own sign-out, somebody else's device, and a no to one that only waits: whoever has his mailbox can knock as often as he likes."""
    makes(his, new_key())
    member, laptop = new_browser(), knock(install, monkeypatch)
    sign_in(monkeypatch, install, member, "member", role="member", source="email")
    for row in his.get("/api/devices/waiting", base_url=ORIGIN).get_json()["waiting"]:
        answer(his, row["id"], True)
    sign_in(monkeypatch, install, member, "member", role="member", source="email")
    sign_in(monkeypatch, install, laptop)
    theirs = next(each for each in listing(his)["others"] if each["kind"] != "host")["id"]
    assert sign_out(his, theirs + "/sign-out").status_code == 200 and not is_in(member)
    assert laptop.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(laptop, ORIGIN), json={}).status_code == 200
    knock(install, monkeypatch)
    row, = his.get("/api/devices/waiting", base_url=ORIGIN).get_json()["waiting"]
    assert answer(his, row["id"], False).get_json() == {"state": "no"} and read(his)["state"] == "counts"


@pytest.mark.parametrize("how", ["an older pairing cleared away late", "off and on again"])
def test_a_key_is_worth_nothing_for_the_next_owner(install, monkeypatch, his, here, how):  # noqa: F811
    from storage import device_registry

    person = here()
    makes(his, new_key())
    names(monkeypatch, "other")
    if how == "off and on again":
        assert put_guard(person, False, base=HERE).status_code == put_guard(person, True, base=HERE).status_code == 200
    else:
        device_registry.retire_binding("a pairing of before", now=int(time.time()))
        knock(install, monkeypatch, "other")
        asked, = person.get("/api/devices/waiting", base_url=HERE).get_json()["waiting"]
        assert answer(person, asked["id"], True, base=HERE).get_json() == {"state": "yes"}
    with get_cached_sqlite_engine().connect() as conn:
        assert device_guard.owner_of(conn) == "other"
    assert not rows(remote_device_passkeys) and "passkey" not in stands(knock(install, monkeypatch, "other"))


def test_what_was_asked_under_one_owner_makes_no_key_for_the_next(install, monkeypatch, his, here):  # noqa: F811
    person = here()
    asked = {"answer": new_key().made(asked_by(person, "make", HERE))}
    names(monkeypatch, "other")
    assert put_guard(person, False, base=HERE).status_code == put_guard(person, True, base=HERE).status_code == 200
    with get_cached_sqlite_engine().connect() as conn:
        assert device_guard.owner_of(conn) == "other"
    assert post(new_browser(), "/auth/new-device/passkey", asked).get_json() == {"state": "late"} and not rows(remote_device_passkeys)


def test_a_key_of_somebody_else_counts_for_nobody(install, monkeypatch, db):  # noqa: F811
    """Also where one were left: it neither offers the way nor opens it."""
    key = new_key()
    db.makes(key)
    knock(install, monkeypatch)
    about, browser = db.waits()
    asked = db.ask(about, browser)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_device_passkeys.update().values(subject="other"))
    assert db.prove(browser, key.touched(asked)) == "late" and db.request(about) == "waiting"


def test_one_constant_takes_the_whole_way_out(install, monkeypatch, his, here):  # noqa: F811
    person, browser, laptop = here(), new_browser(), knock(install, monkeypatch)
    asked = {"answer": new_key().made(asked_by(person, "make", HERE))}
    makes(his, key := new_key())
    signed = {"answer": key.touched(raw(post(laptop, "/auth/new-device/passkey/ask").get_json()["question"]["n"]))}
    monkeypatch.setattr(passkeys, "SHIPS", False)
    assert read(his) == read(person, HERE) == {"state": "off"} and "passkey" not in stands(laptop)
    for who, path, body in ((browser, "", asked), (laptop, "", signed), (laptop, "/ask", {})):
        assert post(who, "/auth/new-device/passkey" + path, body).get_json() == {"state": "none"}
    assert post(his, "/api/devices/passkeys/ask", {"do": "make"}).status_code == 409 and stands(laptop)["state"] == "waiting"


def test_not_for_an_organization(install, monkeypatch, his, here):  # noqa: F811
    """Also where there was one before it became an organization's."""
    person, laptop = here(), knock(install, monkeypatch)
    makes(his, new_key())
    install.remote_access.vibe_cloud.instance_kind = "organization"
    install.save()
    assert post(person, "/api/devices/passkeys/ask", {"do": "make"}, HERE).status_code == 409 and read(person, HERE) == {"state": "off"}
    assert "passkey" not in stands(laptop) and post(laptop, "/auth/new-device/passkey/ask").get_json() == {"state": "none"}


def test_a_page_at_another_name_of_this_avibe_offers_none(install, monkeypatch, his):  # noqa: F811
    """The key has the public address for its name; a browser at another one would make one that does not count."""
    monkeypatch.setattr(remote_access, "active_hostnames", lambda _config: ("alias.firm.example",))
    makes(his, new_key())
    laptop, alias = knock(install, monkeypatch), "https://alias.firm.example"
    cookie = laptop._client.cookies.get("__Host-vibe_oauth_device")
    there = new_browser()
    there.set_cookie("__Host-vibe_oauth_device", cookie, domain="alias.firm.example")
    said = there.get("/auth/new-device/wait", base_url=alias).get_json()
    assert said["state"] == "waiting" and "passkey" not in said and stands(laptop)["passkey"] == "ask"
    assert post(there, "/auth/new-device/passkey/ask", base=alias).get_json() == {"state": "none"}


def test_no_other_address_is_lent_his_passkey(install, his):  # noqa: F811
    """A browser asks here, without any sign-in, which other addresses may use this one's passkeys."""
    for who in (new_browser(), his):
        said = who.get("/.well-known/webauthn", base_url=ORIGIN)
        assert said.status_code == 404 and "origins" not in json.dumps(said.get_json())


def test_why_the_browser_gave_none_is_in_the_log_and_nothing_a_stranger_makes_up(install, monkeypatch, his, caplog):  # noqa: F811
    from vibe import ui_server

    monkeypatch.setattr(ui_server, "_oauth_diag_log_state", {})
    laptop = knock(install, monkeypatch)
    given = post(laptop, "/auth/new-device/passkey/ask").get_json()["state"] if "passkey" in stands(laptop) else "none"
    refused = {"name": "NotAllowedError", "after": 41, "do": "make", "pressed": True}
    for broken in (refused, refused, {**refused, "after": 8000}, {"name": "Forged\nERROR", "text": "a letter to his Agents", "after": 10**12, "pressed": False, "do": "touch"}):
        assert post(new_browser(), "/auth/new-device/passkey", {"broken": broken}).get_json() == {"state": "noted"}
    first, closed, made_up = [each.getMessage().split("not given: ")[1] for each in caplog.records if "a passkey for new devices was asked for" in each.getMessage()]
    assert first.startswith("NotAllowedError after 41 ms, making it, on ")
    assert closed.startswith("NotAllowedError after 8000 ms, "), "one he closed hides none that never came"
    assert made_up.startswith("other after -1 ms, touching it, on ") and made_up.endswith(", too long after the press") and "Forged" not in made_up and "letter" not in made_up
    assert given == "none" and stands(laptop)["state"] == "waiting", "it changes nothing"


@pytest.mark.parametrize("body", [{}, {"answer": None}, {"answer": "x"}, {"answer": {}, "more": 1}, {"answer": {"x": "y" * 20000}}, {"broken": "x"}, {"broken": {}, "answer": {}}])
def test_what_is_no_answer_is_refused(install, monkeypatch, his, body):  # noqa: F811
    assert post(knock(install, monkeypatch), "/auth/new-device/passkey", body or {"nothing": 1}).status_code == 400
    assert post(his, "/api/devices/passkeys", body or {"nothing": 1}).status_code == post(his, "/api/devices/passkeys/ask", body or {"do": "else"}).status_code == 400
