"""Letters between Avibes that are no friends, from the sending command to the stored letter."""
import base64
from dataclasses import replace
from types import SimpleNamespace

import pytest

from core import mail
from core.mail import Address, MailError
from core.mail_exchange import Outcome, State
from core.mail_content import build_content, parse_content
from storage import models
from tests.mail_relay_double import uid
from tests.test_mail_exchange import homes  # noqa: F401
from vibe import mail_custody as custody


def _open(homes, *names):
    """Our own rollout, on both sides unless named."""
    for name in names or homes.services:
        with homes.services[name].engine.begin() as conn:
            conn.execute(models.state_meta.insert().values(key="letters.strangers", value_json="true", updated_at="now"))
    for name in homes.services:
        assert homes.tick(name) == State.READY


def _send(homes, body="hello", name="One", to="bob", **kwargs):
    session, label = ("ses_alice", "two") if name == "One" else ("ses_bob", "one")
    return homes.use(name).send(session, Address(to, label), "subject", body, **kwargs)


def _rows(homes, name, route="incoming"):
    c = models.mail_letters.c
    with homes.services[name].engine.connect() as conn:
        return conn.execute(models.mail_letters.select().where(c.route == route).order_by(c.date, c.id)).all()


def _wakes(homes, name):
    with homes.services[name].engine.connect() as conn:
        c = models.runtime_records.c
        return [r.record_key for r in conn.execute(models.runtime_records.select().where(c.record_type == mail.NOTICE_WAITING))]


def _pull(homes, name="Two"):
    homes.relay.advance(300)
    assert homes.tick(name) == State.READY


def _peer(homes, name):
    return homes.relay.keys[name]


def test_a_stranger_writes_nobody_is_woken_and_an_answer_wakes(homes):  # noqa: F811
    _open(homes)
    sent = _send(homes)
    assert sent.outcome == Outcome.ACCEPTED and homes.relay.strangers and not homes.relay.rows
    _pull(homes)
    letter, = _rows(homes, "Two")
    assert (letter.stranger, letter.quiet, letter.body, letter.from_addr, letter.to_bot) == (
        "avibe", None, "hello", "alice@one.avibe.email", "bob")
    assert not homes.relay.strangers and not homes.relay.receipts and not homes.relay.notes and _wakes(homes, "Two") == []
    # Its Avibe never hears more than that it was left.
    homes.relay.advance(30 * 86400)
    homes.tick("One")
    assert homes.outcome("One", sent.letter_id) == "accepted"
    with homes.services["Two"].engine.begin() as conn:
        conn.execute(models.mail_letters.update().values(read_at="now"))
    answer = _send(homes, "thanks", "Two", "alice", reply_to=letter.id)
    assert answer.outcome == Outcome.ACCEPTED
    _pull(homes, "One")
    reply, = _rows(homes, "One")
    mine, = _rows(homes, "One", "outgoing")
    assert (reply.stranger, reply.body, reply.thread_id, reply.in_reply_to) == (None, "thanks", mine.thread_id, mine.message_id)
    assert _wakes(homes, "One") == ["alice"]  # It wrote to that one before.


def test_without_our_switch_nothing_goes_or_comes(homes):  # noqa: F811
    for name in homes.services:
        homes.tick(name)
    with pytest.raises(MailError, match="not_a_friend"):
        _send(homes)
    assert not any(key.startswith("strangers/") for key in homes.relay.calls)
    # One side alone: the other one is an Avibe that takes none.
    _open(homes, "One")
    assert _send(homes).outcome == Outcome.NO_MAILBOX
    assert homes.relay.calls["strangers/pull"] == homes.relay.calls["strangers/send"] == 1


def test_an_older_relay_stops_only_the_strangers(homes):  # noqa: F811
    homes.start()
    homes.relay.older = True
    _open(homes)
    assert homes.send().outcome == Outcome.ACCEPTED
    _pull(homes)
    assert [r.stranger for r in _rows(homes, "Two")] == [None]
    before = homes.relay.calls["strangers/pull"]
    _pull(homes)
    homes.relay.older = False
    homes.relay.advance(3600)
    homes.tick("Two")
    assert homes.relay.calls["strangers/pull"] > before


def _pair():
    from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
    from tests.mail_relay_double import key_id

    x, a = (custody.encode_field(kind.generate().public_key().public_bytes_raw())
            for kind in (x25519.X25519PrivateKey, ed25519.Ed25519PrivateKey))
    return dict(seal_key=x, sign_key=a, key_id=key_id(x, a))


def _forge(homes, **changes):
    """As a relay or a changed client could: other facts under a valid seal."""
    row, = homes.relay.strangers.values()
    key, letter_id, result = homes.pipes.letters[row.row["sealed"]]
    homes.pipes.letters[row.row["sealed"]] = key, letter_id, dict(result, **changes)


@pytest.mark.parametrize("change", ["gateway", "nobody", "other key", "content", "a friend's letter"])
def test_what_does_not_hold_leaves_no_trace(homes, change):  # noqa: F811
    _open(homes)
    _send(homes)
    if change == "gateway":
        pair = _pair()
        _forge(homes, kind=2, sender_id="smtp.avibe.email", sender_seal_key=None, sender_sign_key=pair["sign_key"], sender_key_id=pair["key_id"])
    elif change == "nobody":
        _forge(homes, sender_id="Nobody")
    elif change == "other key":
        homes.relay.keys["One"] = replace(_peer(homes, "One"), **_pair())
    elif change == "content":
        _forge(homes, content=custody.encode_field(b"nothing we know"))
    else:
        row, = homes.relay.strangers.values()
        _, _, result = homes.pipes.letters[row.row["sealed"]]
        value = parse_content(base64.urlsafe_b64decode(result["content"] + "=="), letter_id=row.row["letter_id"])
        _forge(homes, content=custody.encode_field(build_content(replace(value, type="letter", receipt=custody.encode_field(b"1" * 32)))))
    _pull(homes)
    assert _rows(homes, "Two") == [] and not homes.relay.strangers and homes.relay.notes == {}


def test_a_locked_keychain_decides_nothing_and_friends_go_first(homes):  # noqa: F811
    homes.start()
    _open(homes)
    with homes.services["One"].engine.begin() as conn:
        conn.execute(models.mail_friends.delete())
    _send(homes, "from a stranger")
    homes.pipes.locked = True
    homes.relay.advance(300)
    homes.tick("Two")
    assert len(homes.relay.strangers) == 1 and _rows(homes, "Two") == []
    homes.pipes.locked = False
    homes.relay.advance(3600)
    homes.tick("Two")
    # It knows that pair as a friend: told like one, still without a receipt.
    assert [(r.stranger, r.body) for r in _rows(homes, "Two")] == [(None, "from a stranger")]
    assert _wakes(homes, "Two") == ["bob"] and not homes.relay.receipts


def test_a_changed_key_of_a_friend_never_comes_in_as_a_stranger(homes):  # noqa: F811
    homes.start()
    _open(homes)
    with homes.services["One"].engine.begin() as conn:
        conn.execute(models.mail_friends.delete())
    with homes.services["Two"].engine.begin() as conn:
        conn.execute(models.mail_friends.update().values(key_id=custody.encode_field(b"1" * 32)))
    _send(homes)
    _pull(homes)
    assert _rows(homes, "Two") == [] and not homes.relay.strangers
    assert homes.relay.calls["strangers/lookup"] == 0


def test_blocked_and_misaddressed_letters_are_kept_silently(homes):  # noqa: F811
    homes.start()
    _open(homes)
    for name in homes.services:
        with homes.services[name].engine.begin() as conn:
            if name == "One":
                conn.execute(models.mail_friends.delete())
            else:
                conn.execute(models.mail_friends.update().values(blocked_at="now"))
    _send(homes, "blocked")
    _pull(homes)
    _send(homes, "wrong name", to="nobody-here")
    _pull(homes)
    assert [(r.quiet, r.to_bot, r.to_addr) for r in _rows(homes, "Two")] == [
        ("blocked", "bob", "bob@two.avibe.email"), ("no_name", "", "nobody-here@two.avibe.email")]
    assert _wakes(homes, "Two") == []


def test_another_key_after_writing_is_a_stranger_who_says_so(homes):  # noqa: F811
    _open(homes)
    _send(homes, "question")
    _pull(homes)
    with homes.services["One"].engine.begin() as conn:
        conn.execute(models.mail_known.update().values(key_id=custody.encode_field(b"1" * 32)))
    assert _send(homes, "answer", "Two", "alice").outcome == Outcome.ACCEPTED
    _pull(homes, "One")
    assert [(r.stranger, r.body) for r in _rows(homes, "One")] == [("new_key", "answer")]


def test_a_copy_and_a_lost_answer_make_one_letter(homes):  # noqa: F811
    _open(homes)
    homes.relay.losses["strangers/send"] = "after"
    sent = _send(homes)
    assert sent.outcome == Outcome.WAITING
    homes.relay.advance(3600)
    homes.tick("One")
    assert homes.outcome("One", sent.letter_id) == "accepted" and len(homes.relay.strangers) == 1
    row, = homes.relay.strangers.values()
    homes.relay.losses["strangers/ack"] = "before"
    homes.relay.advance(300)
    homes.tick("Two")
    assert len(homes.relay.strangers) == 1
    copy = uid()
    homes.relay.strangers[copy] = SimpleNamespace(**{**vars(row), "row": dict(row.row, id=copy)})
    homes.relay.advance(3600)
    homes.tick("Two")
    _pull(homes)
    assert len(_rows(homes, "Two")) == 1 and not homes.relay.strangers


def test_many_letters_do_not_hold_the_lane(homes, monkeypatch):  # noqa: F811
    monkeypatch.setattr("core.mail_stranger_exchange.AT_ONCE", 3)
    _open(homes)
    for n in range(5):
        assert _send(homes, f"letter {n}").outcome == Outcome.ACCEPTED
    _pull(homes)
    assert len(_rows(homes, "Two")) == 3 and len(homes.relay.strangers) == 2
    homes.tick("Two")
    assert sorted(r.body for r in _rows(homes, "Two")) == sorted(f"letter {n}" for n in range(5))
    assert not homes.relay.strangers
