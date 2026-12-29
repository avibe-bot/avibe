"""PERMISSIONS-013: Contacts are one way. Whoever stands there need not have added us: then the very same letter goes on as a stranger's, and is one letter."""
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import timedelta
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from core import mail, mail_friends as grants, mail_key_notices
from core.mail import Address
from core.mail_exchange import Outcome, State
from core.mail_friend_exchange import FriendExchange
from core.mail_friends import Friends
from storage import models
from tests.test_mail_exchange import homes  # noqa: F401
from tests.test_mail_friend_settings import _api
from tests.test_mail_friends import _request, older_asks
from tests.test_mail_strangers import _open, _rows, _wakes

WORK, OUT = models.mail_friend_work.c, models.mail_outbox.c


@pytest.fixture(autouse=True)
def since_ever(monkeypatch):
    """The clock of these homes stands before the day from which on a letter can be new to him."""
    monkeypatch.setattr("core.mail_pages.SINCE", "")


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
        homes.relay.receipts.clear()  # And that it was taken is not heard either.
    _api(homes, "Two", "remove", id=_api(homes, "Two")["friends"][0]["id"])
    _goes(homes, "Two", "One", "Two", "One", "Two", well=False)
    assert [body for body, _ in _came(homes)] == ["once"]  # Never twice, never lost.
    assert homes.relay.calls["strangers/send"] == 1  # The second try has gone the other way.
    if not pulled:
        assert _came(homes) == [("once", "avibe")] and _wakes(homes, "Two") == []  # He took us out before he fetched it.


@pytest.mark.parametrize("status, error", [(409, "mailbox_full"), (409, "key_changed"), (429, "rate_limited"), (503, "later")])
def test_only_the_plain_word_that_nobody_there_has_us_changes_the_way(homes, status, error):  # noqa: F811
    _one_adds(homes)
    homes.relay.override["send"] = status, dict(error=error)
    _writes(homes, "once")
    _goes(homes, "One", rounds=2, well=False)
    with homes.services["One"].engine.connect() as conn:
        assert conn.scalar(select(OUT.stranger)) is None and not homes.relay.calls["strangers/send"]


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


@pytest.mark.parametrize("tried", [False, True])
def test_the_request_of_an_older_avibe_does_not_end_what_waits_for_it(homes, tried):  # noqa: F811
    """It brings its own number, and takes no letter with another. What was written before gets that one."""
    _one_adds(homes)
    if tried:  # It may have arrived, so it stays the letter that it was.
        homes.relay.losses["send"] = "before"
        _writes(homes, "waits")
    else:
        homes.store("One").queue("ses_alice", homes.relay.keys["Two"], "bob", "", "waits")
    request = older_asks(homes, "Two", sender="bob", to="alice")
    book = Friends(homes.store("One"))
    homes.relay.losses["send"] = "before"  # First it only hears of the request.
    _goes(homes, "One", well=False)
    with book.store.engine.connect() as conn:
        row = conn.execute(select(models.mail_outbox)).one()
    assert _request(book) == row.request == request and row.state == "waiting"
    _goes(homes, rounds=3, well=False)
    assert _fate(homes) == {"waits": "taken"} and [body for body, _ in _came(homes)] == ["waits"]


@pytest.mark.parametrize("asks", [dict(sender="carol", to="alice"), dict(sender="bob", to="nobody-here"), dict(sender="carol", to="nobody-here")])
@pytest.mark.parametrize("before", [False, True])
def test_a_contact_gets_his_letters_with_the_number_that_his_older_avibe_waits_for(homes, asks, before):  # noqa: F811
    """As whom it asked, and whom, is all the same to it: until it has a letter with its number it refuses each one."""
    _open(homes)
    if before:
        _api(homes, "One", "add", address="bob@two")
    request = older_asks(homes, "Two", **asks)
    _goes(homes, "One")
    if not before:
        _api(homes, "One", "add", address="bob@two")
    book = Friends(homes.store("One"))
    assert _request(book) == request and not _pending(book, "yes")  # The yes to another address goes out only when he adds that one.
    _api(homes, "One", "remove", id=_api(homes, "One")["friends"][0]["id"])
    _api(homes, "One", "add", address="bob@two")
    assert _request(book) == request
    with book.store.engine.connect() as conn:
        assert grants.number(conn, book.scope, homes.relay.keys["Two"], homes.relay.now + grants.LIFETIME) != request  # It has given up by then.


@pytest.mark.parametrize("to", ["alice", "nobody-here"])
def test_nobody_else_can_put_his_number_in_its_place(homes, to):  # noqa: F811
    """Whoever signs with keys of his own can write any sender into a request. avibe.bot's directory says whose they are."""
    _open(homes)
    request = older_asks(homes, "Two", sender="bob", to="alice")
    _goes(homes, "One")
    book, true = Friends(homes.store("One")), homes.relay.keys["Two"]
    with pytest.MonkeyPatch.context() as liar:
        other = replace(true, seal_key="s-liar", sign_key="a-liar", key_id="k-liar")
        facts = SimpleNamespace(kind=1, sender_id="Two", letter_id="made-up", sender_seal_key=other.seal_key, sender_sign_key=other.sign_key, sender_key_id=other.key_id, recipient_key_id="k")
        value = SimpleNamespace(type="request", request="made-up", from_name="bob", from_avibe="two", to_name=to, subject="", body="x")
        liar.setattr("core.mail_friend_exchange.parse_content", lambda *args, **kwargs: value)
        said = []
        turn = SimpleNamespace(binding=book.binding, commit=lambda do, *args: said.append(do.__name__))
        exchange = SimpleNamespace(turn=turn, store=book, relay=SimpleNamespace(lookup=lambda instance_id: true))
        FriendExchange.receive(exchange, facts, b"", None)
        assert not said
        exchange.relay.lookup = lambda instance_id: other  # Had the directory named that pair, it would be heard.
        FriendExchange.receive(exchange, facts, b"", None)
        assert said == ["receive" if to == "alice" else "passed_over"]
    _api(homes, "One", "add", address="bob@two")
    assert _request(book) == request


def test_the_number_counts_for_the_pair_that_asked_alone(homes):  # noqa: F811
    _open(homes)
    request = older_asks(homes, "Two", sender="bob", to="alice")
    _goes(homes, "One")
    book, peer = Friends(homes.store("One")), homes.relay.keys["Two"]
    with book.store.engine.connect() as conn:
        assert grants.number(conn, book.scope, peer, mail._now()) == request != grants.number(conn, book.scope, replace(peer, key_id="another"), mail._now())


def test_a_letter_on_the_other_road_ends_when_he_takes_that_address_out(homes):  # noqa: F811
    """It was to go at once because he stood in Contacts. Somebody else of that Avibe stays there."""
    for action, reason in (("remove", "withdrawn"), ("block", "contact_blocked")):
        if action == "remove":
            _one_adds(homes)
            _api(homes, "One", "add", address="carol@two")
        else:
            _api(homes, "One", "add", address="bob@two")
        homes.relay.losses["strangers/send"] = "before"
        body = "before he said " + action
        _writes(homes, body)
        untried = homes.store("One").queue("ses_alice", homes.relay.keys["Two"], "bob", "", "not tried yet").letter_id
        assert _fate(homes)[body] == "waiting"
        _api(homes, "One", action, id=next(each["id"] for each in _api(homes, "One")["friends"] if each["address"] == "bob@two"))
        _goes(homes, rounds=3)
        with homes.services["One"].engine.connect() as conn:
            ended = {row.letter_id == untried: (row.state, row.reason) for row in conn.execute(select(models.mail_outbox).order_by(OUT.queued_at))}
        # One that was tried could have arrived, and is not said to be gone for sure. It is not tried again.
        assert ended == {True: ("failed", reason), False: ("failed", "not_confirmed")} and not _came(homes)


def test_it_says_that_they_have_not_added_us_only_where_that_was_heard(homes):  # noqa: F811
    from tests.test_mail_strangers import _send

    _open(homes)
    stranger = _send(homes, "with his yes")
    _api(homes, "One", "add", address="carol@two")
    contact = _writes(homes, "to a contact", "carol")
    for each, reason in ((stranger, None), (contact, "not_added")):
        said = _api(homes, "One", "thread", id=each.row_id)["letters"][-1]["delivery"]
        assert (said["state"], said["reason"]) == ("left", reason)
    _api(homes, "One", "add", address="bob@two")  # He was none when it was written, and nobody had asked.
    said = lambda: _api(homes, "One", "thread", id=stranger.row_id)["letters"][-1]["delivery"]
    assert (said()["state"], said()["reason"]) == ("left", None)
    with homes.services["One"].engine.begin() as conn:
        conn.execute(models.mail_known.update().values(who="Two"))  # As his yes was written down until 12-29.
    assert (said()["state"], said()["reason"]) == ("left", None)


@pytest.mark.parametrize("broken", ["{", "[]", "{}"])
def test_a_row_that_is_no_request_at_all_stops_no_round(homes, broken):  # noqa: F811
    book = _left_by_an_older_version(homes)
    with book.store.engine.begin() as conn:
        conn.execute(models.mail_friend_work.update().filter_by(kind="incoming", slot="First").values(payload_json=broken))
    book.expire()
    assert _came(homes) == [("from Second", "avibe")]
    with book.store.engine.begin() as conn:  # And where it is the only one.
        grants._put(conn, book.scope, "incoming", "Third", {}, homes.relay.now, due=homes.relay.now + grants.LIFETIME)
        conn.execute(models.mail_friend_work.update().filter_by(kind="incoming", slot="Third").values(payload_json=broken))
    book.expire()
    assert _came(homes) == [("from Second", "avibe")] and (broken != "{" or "Third" not in [row.slot for row in _pending(book)])


def test_he_adds_whom_he_had_declined_under_an_older_version(homes):  # noqa: F811
    """That one kept nothing of the request but its decision."""
    _open(homes)
    peer, kept = homes.relay.keys["Two"], dict(kind=1, sender_id="Two", recipient_key_id="k", action="discarded")
    book = Friends(homes.store("One"))
    with book.store.engine.begin() as conn:
        for number, key, days, receipt in (("asked", peer.key_id, 2, None), ("before that", peer.key_id, 20, None), ("a yes", peer.key_id, 1, "r"), ("another pair", "other", 0, None)):
            conn.execute(models.mail_decisions.insert().values(**book.scope, **kept, letter_id=number, sender_key_id=key, receipt=receipt, charged_at=(homes.relay.now - timedelta(days=days)).isoformat()))
    _api(homes, "One", "add", address="bob@two")
    assert _request(book) == "asked"
    with book.store.engine.begin() as conn:
        assert grants.number(conn, book.scope, peer, mail._now() + timedelta(days=29)) not in ("asked", "before that")


def test_what_was_sealed_with_another_number_is_sealed_again(homes):  # noqa: F811
    _one_adds(homes)
    store = homes.store("One")
    letter = store.queue("ses_alice", homes.relay.keys["Two"], "bob", "", "waits").letter_id
    assert store.save_seal(letter, homes.relay.keys["Two"], b"with the old one")
    with store.store.engine.begin() as conn:
        grants.heard(conn, Friends(store).scope, homes.relay.keys["Two"], "a new one")
        row = conn.execute(select(models.mail_outbox)).one()
    assert (row.request, row.sealed, row.sealed_for, row.sealed_at) == ("a new one", None, None, None)


def test_somebody_beside_a_contact_rings_nobody(homes):  # noqa: F811
    """His Avibe is not one that nobody here knows. On the strangers' way, for it has us not in its Contacts."""
    _open(homes)
    _api(homes, "Two", "add", address="carol@one")
    _writes_with_his_yes(homes)
    _goes(homes)
    book = Friends(homes.store("Two"))
    assert _came(homes) == [("hello", "avibe")] and mail_key_notices.owed(book.store.engine, book.binding) is None


def test_a_first_letter_to_a_name_that_nobody_has_does_not_swallow_the_ring(homes):  # noqa: F811
    from tests.test_mail_strangers import _send

    _open(homes)
    _send(homes, "to a mistyped name", to="bbo")
    _goes(homes)
    book = Friends(homes.store("Two"))
    owed = lambda: mail_key_notices.owed(book.store.engine, book.binding)
    assert [row.quiet for row in _rows(homes, "Two")] == ["no_name"] and owed() is None
    _send(homes, "and to the right one")
    _goes(homes)
    assert owed().said["text"] == "mail.notice.firstLetter"


def _writes_with_his_yes(homes):
    from tests.test_mail_strangers import _send

    return _send(homes)


def test_a_request_of_this_version_beside_an_older_one_keeps_waiting_for_its_yes(homes):  # noqa: F811
    book = _left_by_an_older_version(homes)
    book.expire()  # Both are letters now, and their rows are of this version.
    first = {body for body, _ in _came(homes)}
    now = homes.relay.now
    with book.store.engine.begin() as conn:  # One more comes from an older version, after a while there.
        peer = dict(asdict(homes.relay.keys["One"]), instance_id="Later", label="later")
        grants._put(conn, book.scope, "incoming", "Later", {"peer": peer, "from": "desk", "to": "bob", "bot": "bob", "subject": "Desk", "note": "from Later", "same_owner": False,
                                                          "request": str(uuid4())}, now, due=now + grants.LIFETIME)
    book.expire()
    bodies = sorted(body for body, _ in _came(homes))
    assert bodies == sorted([*first, "from Later"])  # Nobody's letter twice.
    assert {row.slot for row in _pending(book)} == {"First", "Second", "Later"}  # Each still waits for the yes.
