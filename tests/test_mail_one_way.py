"""PERMISSIONS-013: Contacts are one way. Whoever stands there need not have added us: then the very same letter goes on as a stranger's, and is one letter."""
from contextlib import contextmanager
from dataclasses import asdict
import json
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from core import mail, mail_friends as grants, mail_key_notices
from core.mail import Address
from core.mail_exchange import Outcome, State
from core.mail_friends import Friends
from storage import models
from tests.test_mail_exchange import homes  # noqa: F401
from tests.test_mail_friend_settings import _api
from tests.test_mail_strangers import _open, _rows, _wakes

WORK, OUT = models.mail_friend_work.c, models.mail_outbox.c


class Cut(BaseException):
    """The power is gone. Nothing in between can catch it and go on."""


@contextmanager
def _cut(engine, at):
    """Before the write with that number, or before the commit that follows it. Yields how many there were."""
    seen = [0]

    def count(*args):
        if not isinstance(args[2] if len(args) > 2 else None, str) or args[2].lstrip().split(" ")[0] in ("INSERT", "UPDATE", "DELETE"):
            seen[0] += 1
            if seen[0] == at:
                raise Cut

    event.listen(engine, "before_cursor_execute", count)
    event.listen(engine, "commit", count)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", count)
        event.remove(engine, "commit", count)


def _one_adds(homes, address="bob@two"):  # noqa: F811
    _open(homes)
    entry = _api(homes, "One", "add", address=address)
    _goes(homes, "One")
    return entry


def _writes(homes, body, to="bob"):  # noqa: F811
    homes.relay.advance(1)
    return homes.use("One").send("ses_alice", Address(to, "two"), "subject", body)


def _goes(homes, *names, rounds=1, well=True):  # noqa: F811
    for _ in range(rounds):
        for name in names or ("One", "Two"):
            homes.relay.advance(1000)
            state = homes.tick(name)
            assert not well or state == State.READY


def _came(homes):  # noqa: F811
    return [(row.body, row.stranger) for row in _rows(homes, "Two")]


def _fate(homes):  # noqa: F811
    with homes.services["One"].engine.connect() as conn:
        return dict(conn.execute(select(models.mail_letters.c.body, OUT.state).join(models.mail_outbox, OUT.row_id == models.mail_letters.c.id)).all())


def test_a_letter_to_one_who_has_not_added_us_arrives_as_a_strangers_and_the_next_is_quick_once_he_has(homes):  # noqa: F811
    _one_adds(homes)
    first = _writes(homes, "first")
    assert first.outcome == Outcome.ACCEPTED and homes.relay.calls["send"] == homes.relay.calls["strangers/send"] == 1
    _goes(homes, rounds=2)
    assert _came(homes) == [("first", "avibe")] and _wakes(homes, "Two") == []
    said = _api(homes, "One", "thread", id=first.row_id)["letters"][-1]
    assert said["delivery"]["state"] == "left"  # That it came is told to nobody.
    # Over there he takes them in as well. Nothing is sent for that, and the next letter begins with the friends' way as each one does.
    _api(homes, "Two", "add", address="alice@one")
    _goes(homes, "Two")
    assert _wakes(homes, "Two") == ["bob"] and _came(homes) == [("first", None)]
    _writes(homes, "second")
    _goes(homes, rounds=2)
    assert _came(homes) == [("first", None), ("second", None)] and _fate(homes)["second"] == "taken" and homes.relay.calls["strangers/send"] == 1


def test_whoever_was_never_added_still_asks_first(homes):  # noqa: F811
    _one_adds(homes)
    assert _writes(homes, "to somebody else there", "carol").outcome == Outcome.ASKS
    _goes(homes)
    assert _came(homes) == []


@pytest.mark.parametrize("action, loss", [("send", "before"), ("send", "after"), ("strangers/send", "before"), ("strangers/send", "after"), ("strangers/lookup", "before")])
def test_a_lost_answer_on_either_way_makes_no_second_letter(homes, action, loss):  # noqa: F811
    _one_adds(homes)
    homes.relay.losses[action] = loss
    _writes(homes, "once")
    _goes(homes, rounds=5, well=False)
    assert _came(homes) == [("once", "avibe")] and _fate(homes) == {"once": "accepted"}


def test_what_waits_at_avibe_bot_at_the_update_is_not_refused(homes):  # noqa: F811
    """He had asked with an older version, over there somebody has said yes and written, and the first round of this version finds both."""
    _one_adds(homes)
    _api(homes, "Two", "add", address="alice@one")
    _goes(homes, "Two")
    with homes.services["One"].engine.begin() as conn:
        conn.execute(models.mail_friends.update().values(state="asked"))
    assert homes.use("Two").send("ses_bob", Address("alice", "one"), "", "early").outcome == Outcome.ACCEPTED
    _goes(homes, "One")
    assert [(row.body, row.stranger) for row in _rows(homes, "One")] == [("early", None)] and _wakes(homes, "One") == ["alice"]


def test_a_request_that_nobody_can_read_holds_up_nothing(homes):  # noqa: F811
    book = _left_by_an_older_version(homes)
    with book.store.engine.begin() as conn:
        grants._put(conn, book.scope, "incoming", "Broken", {"bot": "bob", "from": "desk"}, homes.relay.now, due=homes.relay.now + grants.LIFETIME)
    book.expire()
    assert len(_came(homes)) == 2 and len(_pending(book)) == 2


@pytest.mark.parametrize("pulled", [True, False])
def test_the_answer_of_the_first_way_is_lost_and_then_he_takes_us_out(homes, pulled):  # noqa: F811
    """The gate deputy, 12-29. It had arrived the quick way, and the second try goes the other."""
    _one_adds(homes)
    _api(homes, "Two", "add", address="alice@one")
    _goes(homes, "Two")
    homes.relay.losses["send"] = "after"
    _writes(homes, "once")
    if pulled:
        _goes(homes, "Two")
    _api(homes, "Two", "remove", id=_api(homes, "Two")["friends"][0]["id"])
    _goes(homes, "Two", "One", "Two", "One", "Two", well=False)
    assert [body for body, _ in _came(homes)] == ["once"]  # Never twice, never lost.
    if not pulled:
        assert _came(homes) == [("once", "avibe")] and _wakes(homes, "Two") == []  # He took us out before he fetched it.


@pytest.mark.parametrize("at", range(1, 25))
def test_cut_anywhere_on_the_way_it_is_one_letter(homes, at):  # noqa: F811
    _one_adds(homes)
    engine = homes.use("One").engine
    with _cut(engine, at) as seen:
        try:
            _writes(homes, "once")
        except Cut:
            pass
    assert seen[0] < 25, "there are more writes than this looks at"
    _goes(homes, rounds=4, well=False)
    written = len(_rows(homes, "One", "outgoing"))
    assert _came(homes) == [("once", "avibe")] * written and set(_fate(homes).values()) <= {"accepted"}


def _left_by_an_older_version(homes):  # noqa: F811
    """One request of his that waits, one that had no answer, and two of others."""
    _open(homes)
    book, now = Friends(homes.store("Two")), homes.relay.now
    with book.store.engine.begin() as conn:
        for name, state in (("Asked", "asked"), ("Silent", "no_answer")):
            peer = dict(asdict(homes.relay.keys["One"]), instance_id=name, label=name.lower())
            conn.execute(models.mail_friends.insert().values(**book.scope, **peer, entry_id=name, request=str(uuid4()), state=state, since=now.isoformat(), added_by=None, name="desk"))
        for name in ("First", "Second"):
            peer, request = dict(asdict(homes.relay.keys["One"]), instance_id=name, label=name.lower()), str(uuid4())
            grants._put(conn, book.scope, "incoming", name, {"peer": peer, "from": "desk", "to": "bob", "bot": "bob", "subject": "Desk", "note": f"from {name}", "same_owner": False,
                                                            "request": request}, now, due=now + grants.LIFETIME)
        grants._put(conn, book.scope, "request", "Asked", {"request": "x"}, now, due=now)
        grants._put(conn, book.scope, "proposal", "harbor", dict(bot="bob", address="qa@harbor", reason="", session="ses_bob"), now, due=now + grants.LIFETIME)
    return book


@pytest.mark.parametrize("at", [None, *range(1, 40)])
def test_what_an_older_version_left_is_turned_over_whole_and_rings_once(homes, at):  # noqa: F811
    book = _left_by_an_older_version(homes)
    with _cut(book.store.engine, at) as seen:
        try:
            book.expire()
        except Cut:
            assert _came(homes) == []  # All of it or nothing.
    assert seen[0] < 40, "there are more writes than this looks at"
    for _ in range(2):  # A second time finds nothing.
        book.expire()
    assert sorted(each["address"] for each in _api(homes, "Two")["friends"]) == ["desk@asked", "desk@silent"]
    assert sorted(_came(homes)) == [("from First", "avibe"), ("from Second", "avibe")]
    row = mail_key_notices.owed(book.store.engine, book.binding)
    assert (row.said["text"], row.said["count"]) == ("mail.notice.firstLetterMany", 2)
    mail_key_notices._paid(book.store.engine, row)
    assert mail_key_notices.owed(book.store.engine, book.binding) is None
    assert [each["address"] for each in _api(homes, "Two")["proposals"]] == ["qa@harbor"]  # It waits for his nod as before.
    with book.store.engine.connect() as conn:
        assert not conn.scalars(select(WORK.id).filter_by(kind="request")).all() and book.current().dirty  # Both get their mark at avibe.bot.


def test_what_is_asked_after_a_while_on_the_older_version_is_turned_over_too(homes):  # noqa: F811
    """It goes by what stands there, not by a mark that it was done (the gate deputy, 12-29)."""
    book = _left_by_an_older_version(homes)
    book.expire()
    with book.store.engine.begin() as conn:
        conn.execute(models.mail_friends.update().filter_by(instance_id="Silent").values(state="asked"))
    book.expire()
    with book.store.engine.connect() as conn:
        assert set(conn.scalars(select(models.mail_friends.c.state))) == {"friend"}


def test_the_yes_to_an_older_avibe_goes_out_when_he_takes_that_very_address_in(homes):  # noqa: F811
    book = _left_by_an_older_version(homes)
    book.expire()
    peer = grants.Peer(**json.loads(next(row for row in _pending(book) if row.slot == "First").payload_json)["peer"])
    book.add(peer, "somebody-else")
    assert not _pending(book, "yes")
    with book.store.engine.begin() as conn:
        grants.also(conn, book.scope, grants._friend(conn, book.scope, "First"), "desk", mail._now())
    assert [json.loads(row.payload_json)["to"] for row in _pending(book, "yes")] == ["desk"]


def _pending(book, kind="incoming"):
    with book.store.engine.connect() as conn:
        return conn.execute(select(models.mail_friend_work).filter_by(kind=kind)).all()
