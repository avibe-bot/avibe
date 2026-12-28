"""「我的实例」: his other Avibes stand in Contacts by themselves. Both machines run here, against the double of avibe.bot."""
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from core import mail_names, mail_own, mail_own_exchange
from core.mail import Address
from core.mail_exchange import Outcome, State
from storage import models
from tests.test_mail import _read_letters
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friend_settings import _api

F, W, L = models.mail_friends, models.mail_friend_work, models.mail_letters


@pytest.fixture
def his(homes, monkeypatch):  # noqa: F811
    """One and Two are his. Where he has remote access on is written in ``open``."""
    homes.relay.owned = {"One": "he", "Two": "he"}
    homes.open = {"One", "Two"}
    homes.at = None
    use = homes.use

    def using(name):
        homes.at = name
        return use(name)

    homes.use = using
    monkeypatch.setattr(mail_own_exchange, "connector_requested", lambda: homes.at in homes.open)

    def rounds(count=1, *names, seconds=310):
        for _ in range(count):
            homes.relay.advance(seconds)
            for name in names or ("One", "Two"):
                assert homes.tick(name) == State.READY, name
    homes.rounds = rounds
    return homes


def _group(homes, name):  # noqa: F811
    page = _api(homes, name)
    assert not page["friends"]
    return page["own"], page["own_asks"]


def _kinds(homes, name):  # noqa: F811
    with homes.use(name).engine.connect() as conn:
        return {(row.kind, row.slot.split(":")[0]) for row in conn.execute(select(W.c.kind, W.c.slot).where(W.c.kind.like("own_%")))}


def _notices(homes, name):  # noqa: F811
    with homes.use(name).engine.connect() as conn:
        return [json.loads(raw).get("text") for raw in conn.scalars(select(W.c.payload_json).filter_by(kind="key_notice"))]


def _write(homes, sender, session, to, avibe, body="hello"):  # noqa: F811
    result = homes.use(sender).send(session, Address(to, avibe), "subject", body)
    homes.rounds(2, seconds=10)
    return result


def test_with_remote_access_on_they_join_by_themselves_and_know_each_others_partners(his):
    his.rounds(3)
    for name, other, names in (("One", "two", {"bob"}), ("Two", "one", {"alice"})):
        (entry,), asks = _group(his, name)
        assert (entry["avibe"], entry["state"], asks) == (other, "friend", []) and names <= {each["name"] for each in entry["names"]}
        assert _notices(his, name) == ["mail.notice.ownJoined"]
    # Like friends from then on: a letter wakes, an answer comes back, and he sees both on the card.
    assert _write(his, "One", "ses_alice", "bob", "two").outcome == Outcome.ACCEPTED
    letter, = _read_letters(his.store("Two").store, "bob")
    assert (letter.body, letter.from_addr, letter.stranger) == ("hello", "alice@one.avibe.email", None)
    assert _group(his, "Two")[0][0]["last"]
    calls = his.relay.calls["send"]
    his.rounds(3)
    assert his.relay.calls["send"] == calls  # The names are told once, not with every round.


def test_a_change_of_the_mailboxes_is_told(his):
    his.rounds(3)
    with his.use("Two").engine.begin() as conn:
        mail_names.edit(conn, "close", dict(bot="carol"))
    before = {each["name"] for each in _group(his, "One")[0][0]["names"]}
    his.rounds(2)
    assert before - {each["name"] for each in _group(his, "One")[0][0]["names"]} == {"carol"}


def test_with_remote_access_off_he_is_asked_once_and_until_then_it_is_a_stranger(his):
    his.open = {"One"}
    his.rounds(3)
    group, (ask,) = _group(his, "Two")
    assert group == [] and (ask["avibe"], ask["said_by"], ask["new_key"]) == ("one", None, False)
    assert _api(his, "Two", "count") == {"waiting": 1} and _notices(his, "Two") == ["mail.notice.ownAsk"]
    # One took it in. Its letter finds no door, and nobody is woken.
    his.use("One").send("ses_alice", Address("bob", "two"), "subject", "hello")
    his.rounds(2)
    assert not _read_letters(his.store("Two").store, "bob") and len(_group(his, "Two")[1]) == 1
    _api(his, "Two", "own", id=ask["id"], answer="mine")
    assert _api(his, "Two", "count") == {"waiting": 0}
    his.rounds(2, seconds=10)  # At once, not with the next question to avibe.bot.
    group, asks = _group(his, "Two")
    assert [entry["avibe"] for entry in group] == ["one"] and asks == [] and _notices(his, "Two") == []
    his.rounds(3)
    assert _write(his, "One", "ses_alice", "bob", "two", "again").outcome == Outcome.ACCEPTED


def test_not_mine_puts_it_out_for_good_with_its_letters_and_tells_who_read_one(his):
    his.rounds(3)
    _write(his, "One", "ses_alice", "bob", "two", "read")
    store = his.store("Two").store
    assert len(_read_letters(store, "bob")) == 1
    _write(his, "One", "ses_alice", "bob", "two", "unread")
    entry, = _group(his, "Two")[0]
    for action in ("remove", "block"):
        assert _api(his, "Two", action, 422, id=entry["id"]) == {"error": "invalid_request"}
    _api(his, "Two", "own", id=entry["id"], answer="not_mine")
    page = _api(his, "Two")
    assert page["own"] == page["own_asks"] == page["friends"] == [] and [(b["avibe"], b["was"], b["quiet"]) for b in page["blocked"]] == [("one", "own", 2)]
    assert not _read_letters(store, "bob")
    with his.use("Two").engine.connect() as conn:
        said = conn.scalars(select(W.c.payload_json).filter_by(kind="notice", local_instance_id="bob")).all()
    assert [json.loads(line) for line in said] == [mail_own.NOT_HIS.format(avibe="one")]
    his.rounds(4)
    assert _api(his, "Two")["own"] == _api(his, "Two")["own_asks"] == [] and not his.relay.marks["Two"]
    # A mistake: everything comes back.
    _api(his, "Two", "own", id=page["blocked"][0]["id"], answer="mine")
    his.rounds(3)
    group, asks = _group(his, "Two")
    assert [each["avibe"] for each in group] == ["one"] and asks == [] and _api(his, "Two")["blocked"] == []
    assert [letter.body for letter in _read_letters(store, "bob")] == ["unread"]


def test_one_that_is_missing_rests_and_keeps_what_waits_and_leaves_after_a_day(his):
    his.rounds(3)
    his.relay.owned["One"] = "nobody"  # As while it is paired again.
    his.rounds(1, "Two")
    assert his.use("One").send("ses_alice", Address("bob", "two"), "subject", "on its way").outcome == Outcome.ACCEPTED
    his.rounds(1, "Two")
    assert _group(his, "Two") == ([], []) and len(his.relay.marks["Two"]) == 1 and len(his.relay.rows) == 1
    assert not _read_letters(his.store("Two").store, "bob")
    his.relay.owned["One"] = "he"
    his.rounds(2)
    assert [each["avibe"] for each in _group(his, "Two")[0]] == ["one"] and _notices(his, "Two") == ["mail.notice.ownJoined"]
    assert [letter.body for letter in _read_letters(his.store("Two").store, "bob")] == ["on its way"]
    his.relay.owned["One"] = "nobody"
    his.rounds(1, "Two")
    his.rounds(1, "Two", seconds=24 * 3600)
    his.rounds(1, "Two")
    assert not his.relay.marks["Two"] and _kinds(his, "Two") == {("own_left", "One")}
    # The same key again: in without a word. Another one never by itself.
    his.relay.owned["One"] = "he"
    his.rounds(2)
    assert len(_group(his, "Two")[0]) == 1


def test_an_old_avibe_bot_and_a_failed_answer_change_nothing(his):
    his.rounds(3)
    before = _group(his, "Two")
    his.relay.override["own"] = (503, {"error": "unavailable"})
    his.relay.advance(310)
    his.tick("Two")
    assert _group(his, "Two") == before
    del his.relay.override["own"]
    his.relay.owned = None
    his.rounds(2, seconds=3700)
    assert _group(his, "Two") == before


def test_a_friend_he_added_himself_is_asked_about_and_never_changed(homes, his):  # noqa: F811
    his.relay.owned = None
    homes.start()
    his.relay.owned = {"One": "he", "Two": "he"}
    for name in ("One", "Two"):
        with his.use(name).engine.begin() as conn:
            conn.execute(F.update().values(entry_id="entry", name="somebody"))
    his.relay.advance(3700)
    his.rounds(2)
    page = _api(his, "Two")
    friend, = page["friends"]
    assert friend["maybe_own"] and page["own"] == page["own_asks"] == []
    _api(his, "Two", "own", id=friend["id"], answer="not_mine")
    his.rounds(2)
    assert "maybe_own" not in _api(his, "Two")["friends"][0]
    friend, = _api(his, "One")["friends"]
    _api(his, "One", "own", id=friend["id"], answer="mine")
    assert _api(his, "One")["friends"] == [] and [each["avibe"] for each in _api(his, "One")["own"]] == ["two"]
