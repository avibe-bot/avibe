"""A letter to an Avibe that is no friend waits for its user. The one promise: nothing reaches avibe.bot without his yes to that very text."""
import json
import random
from dataclasses import asdict, replace

import pytest
from sqlalchemy import select

from core import mail, mail_asks, mail_exchange, mail_friends, mail_names
from core.mail import Address, MailError
from core.mail_exchange import Outcome, State
from core.mail_peer import PeerMailStore
from storage import models
from tests.mail_relay_double import stopped
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friend_settings import _api
from tests.test_mail_peer import _owner
from tests.test_mail_strangers import _open, _pair, _pull, _rows, _send, _wakes, _yes, shell as shell

outbox, work = models.mail_outbox, models.mail_friend_work


def _states(homes, name="One"):
    with homes.services[name].engine.connect() as conn:
        return [tuple(row) for row in conn.execute(select(outbox.c.state, outbox.c.reason).order_by(outbox.c.queued_at, outbox.c.row_id))]


def _questions(homes, name="One"):
    with homes.services[name].engine.connect() as conn:
        return conn.scalars(select(work.c.slot).filter_by(kind=mail_asks.KIND)).all()


def _card(homes, uid, name="One"):
    return next(each for each in _api(homes, name, "thread", id=uid, alone="1")["letters"] if each["id"] == uid)


def _known(homes, name="One"):
    with homes.services[name].engine.connect() as conn:
        return conn.scalars(select(models.mail_known.c.who)).all()


def _rounds(homes, name="One", n=3):
    for _ in range(n):
        homes.relay.advance(400)
        homes.tick(name)


def test_it_waits_and_goes_with_his_yes_and_an_answer_then_wakes(homes):
    _open(homes)
    sent = _send(homes, "What does a crate cost?\nWe need ten.", asked=False)
    assert sent.outcome == Outcome.ASKS and sent.row_id
    _rounds(homes)
    assert not homes.relay.strangers and not homes.relay.calls["strangers/send"] and _states(homes) == [("asks", "asks_stranger")] and _known(homes) == []
    card = _card(homes, sent.row_id)
    assert card["text"] == "What does a crate cost?\nWe need ten." and card["who"]["address"] == "bob@two" and card["first"] and card["asksWhy"] == "stranger"
    assert _yes(homes, "One", sent.row_id) == "sending"
    assert homes.services["One"].friends_dirty()  # The exchange is woken, and does not wait for its next round.
    homes.tick("One")
    assert len(homes.relay.strangers) == 1 and _states(homes) == [("accepted", None)] and _questions(homes) == [] and _known(homes) == ["bob@Two"]
    assert not homes.services["One"].friends_dirty() and "state" not in _card(homes, sent.row_id)
    _pull(homes)
    letter, = _rows(homes, "Two")
    homes.use("Two")
    with homes.services["Two"].engine.begin() as conn:
        conn.execute(models.mail_letters.update().filter_by(id=letter.id).values(read_at="t"))
    answer = _send(homes, "Forty.", "Two", "alice", reply_to=letter.id, asked=False)
    assert answer.outcome == Outcome.ASKS and not _card(homes, answer.row_id, "Two")["first"]  # Every answer too. They have written before.
    assert _yes(homes, "Two", answer.row_id) == "sending"
    homes.tick("Two")
    _pull(homes, "One")
    assert _wakes(homes, "One")


def test_a_friend_is_written_to_as_ever(homes):
    homes.start()
    assert homes.send().outcome == Outcome.ACCEPTED and _questions(homes) == []


@pytest.mark.parametrize("answer, left", [("decline", "declined"), ("send", "sending")])
def test_his_answer_counts_once_and_for_what_he_saw(homes, answer, left):
    _open(homes)
    uid = _send(homes, asked=False).row_id
    digest = _card(homes, uid)["digest"]
    for wrong in ("0" * 64, digest.upper()):
        assert _api(homes, "One", "decide", 409, id=uid, digest=wrong, answer="send")["error"] == "changed"
    assert _states(homes) == [("asks", "asks_stranger")]
    assert _api(homes, "One", "decide", id=uid, digest=digest, answer=answer)["state"] == left
    assert _api(homes, "One", "decide", 409, id=uid, digest=digest, answer="send")["error"] == "changed"
    _rounds(homes)
    assert len(homes.relay.strangers) == (answer == "send") and (answer == "send" or _card(homes, uid)["state"] == "declined")


@pytest.mark.parametrize("part", ["body", "subject", "from_addr", "to_addr", "from_bot", "to_bot"])
def test_whatever_he_saw_is_in_what_he_said_yes_to(homes, part):
    _open(homes)
    uid = _send(homes, asked=False).row_id
    digest = _card(homes, uid)["digest"]
    with homes.services["One"].engine.begin() as conn:
        conn.execute(models.mail_letters.update().filter_by(id=uid).values(**{part: "another@one.avibe.email"}))
    assert _api(homes, "One", "decide", 409, id=uid, digest=digest, answer="send")["error"] == "changed"


@pytest.mark.parametrize("key", ["instance_id", "label", "seal_key", "sign_key", "key_id"])
def test_and_for_whom_it_was_down_to_the_keys(homes, key):
    _open(homes)
    uid = _send(homes, asked=False).row_id
    digest = _card(homes, uid)["digest"]
    with homes.services["One"].engine.begin() as conn:
        peer = json.loads(conn.scalar(select(outbox.c.peer_json)))
        conn.execute(outbox.update().values(peer_json=json.dumps(peer | {key: "x"})))
    assert _api(homes, "One", "decide", 409, id=uid, digest=digest, answer="send")["error"] == "changed"


def test_five_wait_at_a_time_and_seven_days(homes):
    _open(homes)
    for n in range(5):
        assert _send(homes, f"letter {n}", asked=False).outcome == Outcome.ASKS
    with pytest.raises(MailError) as full:
        _send(homes, "one more", asked=False)
    assert (full.value.code, full.value.details) == ("too_many_waiting", {"limit": 5})
    engine, scope = homes.services["One"].engine, asdict(homes.store("One").binding)
    with engine.connect() as conn:
        first, *_ = cards = mail_asks.carding(conn, scope, mail._now())
    assert len(cards) == 5 and first.subject == "letter 0" and first.to_addr == "bob@two" and first.from_bot == "alice"
    store = mail.MailStore(engine)
    for card in cards:
        mail_asks.carded(store, card.row_id, scope=scope)
        mail_asks.undecided(store, card.row_id, scope=scope)  # Not before its time.
    with engine.connect() as conn:
        assert mail_asks.carding(conn, scope, mail._now()) == [] and len(_questions(homes)) == 5
    homes.relay.advance(7 * 86400)
    digest = _card(homes, first.row_id)["digest"]
    assert _api(homes, "One", "decide", 409, id=first.row_id, digest=digest, answer="send")["error"] == "changed"  # Too late, also before the lane has said so.
    with engine.connect() as conn:
        assert len(over := mail_asks.carding(conn, scope, mail._now())) == 5
    for card in over:
        assert card.until <= mail._now().isoformat()
        mail_asks.undecided(store, card.row_id, scope=scope)
    assert _states(homes) == [("failed", "undecided")] * 5 and _questions(homes) == [] and _card(homes, first.row_id)["state"] == "undecided"
    assert _send(homes, "again", asked=False).outcome == Outcome.ASKS


def test_a_late_yes_still_has_its_whole_day_to_leave(homes):
    _open(homes)
    uid = _send(homes, asked=False).row_id
    homes.relay.advance(6 * 86400)
    homes.relay.override["strangers/send"] = 503, {"error": "unavailable"}
    assert _yes(homes, "One", uid) == "sending"
    homes.tick("One")
    homes.relay.override.clear()
    _rounds(homes)
    assert len(homes.relay.strangers) == 1


def _shut(homes, what):
    engine = homes.services["One"].engine
    if what == "off":
        stopped(engine, "letters.strangers")
    elif what == "mailbox closed":
        homes.switch_off("One")
    with engine.begin() as conn:
        if what == "blocked":
            conn.execute(models.mail_changes.insert().values(**asdict(homes.store("One").binding), instance_id="Two", state="blocked", key_id="k", change_json="{}", overflow=0))
        elif what == "blocked by him":
            mail_friends._put(conn, asdict(homes.store("One").binding), "blocked", "Two", dict(label="two", address="bob", name=None), mail._now())
        elif what == "the partner is off":
            conn.execute(models.agents.update().values(enabled=0))


@pytest.mark.parametrize("what", ["off", "mailbox closed", "the partner is off", "blocked", "blocked by him"])
def test_what_forbids_it_by_now_forbids_it_after_his_yes_too(homes, what):
    _open(homes)
    uid = _send(homes, asked=False).row_id
    card = _card(homes, uid)
    _shut(homes, what)
    engine, scope = homes.services["One"].engine, asdict(homes.store("One").binding)
    epoch = homes.services["One"]._scope[0].pairing_epoch
    with engine.begin() as conn:
        try:
            said = mail_asks.decide(conn, scope, epoch, uid, card["digest"], True, label="one")
        except MailError as exc:
            said = exc.code
    assert said in (None, "not_sent")
    _rounds(homes)
    assert not homes.relay.strangers and _states(homes)[0][0] == "failed" or what == "off" and not homes.relay.strangers


@pytest.mark.parametrize("by_now", ["here", "on both sides"])
def test_who_becomes_a_contact_meanwhile_gets_it_all_the_same(homes, by_now):
    """He reads a stranger's letter, adds him, and then presses Send on the answer: nobody means that it shall not go."""
    _open(homes)
    uid = _send(homes, asked=False).row_id
    if by_now == "here":
        _api(homes, "One", "add", address="bob@two", confirmed=True)
    else:
        homes.make_friends()
    assert _card(homes, uid)["who"]["kind"] == "friend"
    assert _yes(homes, "One", uid) == "sending"
    homes.tick("One")
    _pull(homes)
    assert [row.body for row in _rows(homes, "Two")] == ["hello"] and _states(homes)[0][0] in ("accepted", "taken")


def test_whom_he_blocks_is_not_written_to_and_what_waits_ends(homes, shell):
    _open(homes)
    _send(homes, asked=False)
    engine, scope = homes.services["One"].engine, asdict(homes.store("One").binding)
    epoch = homes.services["One"]._scope[0].pairing_epoch
    with engine.begin() as conn:
        assert not mail_asks.lost(conn, scope, epoch)
        mail_friends._put(conn, scope, "blocked", "Two", dict(label="two", address="bob", name=None), mail._now())
        assert mail_asks.lost(conn, scope, epoch)
        mail_asks.orphans(conn, scope, epoch)
    assert _states(homes) == [("failed", "contact_blocked")] and _questions(homes) == []
    assert shell("One", "send", "bob@two", text="x") == (1, "Not sent: your user has blocked bob@two.\n")  # That address: of the rest of its Avibe it says nothing.


@pytest.mark.parametrize("blocks", [False, True])
def test_whom_he_blocks_after_his_yes_gets_nothing_either(homes, blocks):
    """It could not leave when he pressed. His no is newer."""
    _open(homes)
    uid = _send(homes, asked=False).row_id
    homes.relay.override["strangers/send"] = 503, {"error": "unavailable"}
    assert _yes(homes, "One", uid) == "sending"
    homes.tick("One")
    if blocks:
        _block(homes)
    homes.relay.override.clear()
    _rounds(homes)
    assert len(homes.relay.strangers) == (not blocks) and _states(homes)[0][0] == ("failed" if blocks else "accepted")


def _block(homes):
    with homes.services["One"].engine.begin() as conn:
        mail_friends._put(conn, asdict(homes.store("One").binding), "blocked", "Two", dict(label="two", address="bob", name=None), mail._now())


def test_a_letter_to_a_friend_does_not_depend_on_where_a_card_would_stand(homes, shell, monkeypatch):
    from core.handlers import mail as handler

    def breaks(*args):
        raise RuntimeError("nobody has asked for it")

    homes.start()
    monkeypatch.setattr(handler, "_topic", breaks)
    code, said = shell("One", "send", "bob@two", text="hello")
    assert code == 0 and said.startswith("Sent as bob@two/1")


def test_the_sixth_is_refused_with_the_reason(homes, shell):
    _open(homes)
    for n in range(5):
        assert shell("One", "send", "bob@two", text=f"letter {n}")[0] == 0
    code, said = shell("One", "send", "bob@two", text="one more")
    assert code == 1 and "5 letters and mails of yours already wait for your user to press Send" in said


def test_what_the_partner_took_back_stands_nowhere_but_on_its_card(homes, shell):
    _open(homes)
    uid = _send(homes, asked=False).row_id
    assert shell("One", "send", "--withdraw", "bob@two/1")[0] == 0
    assert _card(homes, uid)["state"] == "taken_back" and _api(homes, "One", "threads")["threads"] == []


def test_another_key_by_the_time_it_leaves_ends_it(homes):
    _open(homes)
    uid = _send(homes, asked=False).row_id
    _yes(homes, "One", uid)
    homes.relay.keys["Two"] = replace(homes.relay.keys["Two"], **_pair())
    homes.tick("One")
    assert not homes.relay.strangers and _states(homes) == [("failed", "key_changed")]


def _older(homes, monkeypatch, *acts):
    """What a version does that knows nothing of letters that ask: rc41."""
    with monkeypatch.context() as patch:
        patch.setattr(mail, "NOT_GONE", ("waiting", "held"))
        patch.setattr(mail_asks, "orphans", lambda *args: None)
        for act in acts:
            act()


def _reset(engine):
    """As vibe/binding_reset.py does it in the version before: all that waits ends, no receipt names a pairing any more, no question is left."""
    with engine.begin() as conn:
        mail_names.close_mailbox(conn, None, mail._now())
        mail.outbox_end(conn, outbox.c.state.in_(mail.NOT_GONE), "pairing_reset")
        conn.execute(outbox.update().values(backend_origin=None, local_instance_id=None, peer_json=None, target_id=None, request=None, receipt=None))
        conn.execute(work.delete().where(work.c.kind != "quiet"))
        for table in (models.mail_known, models.mail_friends, models.mail_peer_refs):
            conn.execute(table.delete())


def test_no_older_version_sends_it_and_what_it_leaves_behind_ends(homes, monkeypatch):
    _open(homes)
    uid = _send(homes, asked=False).row_id
    engine, store = homes.services["One"].engine, homes.store("One")
    _older(homes, monkeypatch, lambda: _rounds(homes, n=5), store.expire_waiting)
    assert not homes.relay.strangers and store.pending() == [] and _states(homes) == [("asks", "asks_stranger")]
    _older(homes, monkeypatch, lambda: _reset(engine))
    assert _states(homes) == [("asks", "asks_stranger")]
    scope = asdict(store.binding)
    with engine.connect() as conn:
        assert mail_asks.lost(conn, scope, "any epoch") and mail_asks.carding(conn, scope, mail._now()) == []
    with engine.begin() as conn:
        mail_asks.orphans(conn, scope, "any epoch")
    assert _states(homes) == [("failed", "pairing_reset")] and uid not in _questions(homes)


def test_the_next_owner_neither_sends_nor_keeps_what_the_one_before_him_wrote(homes):
    _open(homes)
    _send(homes, asked=False)
    engine, scope = homes.services["One"].engine, asdict(homes.store("One").binding)
    with engine.begin() as conn:
        mail_asks.orphans(conn, scope, homes.services["One"]._scope[0].pairing_epoch)
        assert conn.scalar(select(outbox.c.state)) == "asks"  # His own stays.
        mail_asks.orphans(conn, scope, "the epoch of somebody else")
    assert _states(homes) == [("failed", "pairing_reset")] and _questions(homes) == []


@pytest.mark.parametrize("how", ["its mailbox closes", "its name closes", "another pairing", "a new key that he blocks"])
def test_whatever_ends_what_waits_ends_what_asks_too(homes, how):
    """Each of them goes by the states. One that did not know this one would leave a letter that nobody ends. The reset and a new owner
    have theirs where they are tested."""
    _open(homes)
    _send(homes, asked=False)
    store = homes.store("One")
    with store.store.engine.begin() as conn:
        if how == "its mailbox closes":
            mail_names.close_mailbox(conn, "alice", mail._now())
        elif how == "its name closes":
            mail_names.edit(conn, "add", dict(bot="alice", name="desk", writes_from=True))
            mail_names.edit(conn, "close", dict(bot="alice", name="alice"))
        elif how == "a new key that he blocks":
            conn.execute(models.mail_changes.insert().values(**asdict(store.binding), instance_id="Two", state="pending", key_id="k", change_json="{}", overflow=0))
    if how == "another pairing":
        PeerMailStore(store.store, replace(store.binding, local_instance_id="Other"), "one").remember_address("its epoch")
    elif how == "a new key that he blocks":
        _owner(store).block("Two")
    assert _states(homes)[0][0] == "failed"


@pytest.mark.parametrize("seed", range(12))
def test_an_opponent_who_does_whatever_he_likes(homes, monkeypatch, seed):
    """At random: letters, a yes and a no, a yes to other words, taking back, closing, a reset, another owner, days that pass, a start,
    and each of them now and then in the version before. Whatever arrives at the other side is what he has said yes to, word for word."""
    dice, yes, said = random.Random(seed), set(), []
    _open(homes)
    models.metadata.create_all(homes.services["One"].engine, tables=[models.messages])  # Taking back asks whether its card stands in the chat.

    def write():
        n = len(said)
        said.append(f"letter {n}")
        try:
            _send(homes, said[-1], asked=False)
        except MailError:
            pass

    def standing():
        with homes.services["One"].engine.connect() as conn:
            asks = conn.scalars(select(outbox.c.row_id).filter_by(state="asks")).all()
        return [row for row in _rows(homes, "One", "outgoing") if row.id in asks and row.id in _questions(homes)]

    def press(answer):
        if letters := standing():
            row = dice.choice(letters)
            wrong = dice.random() < .3
            digest = "0" * 64 if wrong else _card(homes, row.id)["digest"]
            engine = homes.use("One").engine
            from vibe.authorization import instance_owner_context
            from vibe.mail_friends import request_friends

            value, _ = request_friends(lambda: engine, instance_owner_context(), "decide", dict(id=row.id, digest=digest, answer=answer))
            if answer == "send" and value.get("state") == "sending":
                assert not wrong
                yes.add(row.body)

    def take_back():
        from core import mail_box

        if letters := standing():
            row = dice.choice(letters)
            with homes.services["One"].engine.begin() as conn:
                number = conn.scalar(select(models.mail_numbers.c.number).filter_by(row_id=row.id))
                mail_box.withdraw(conn, "alice", number)

    def block_and_let_go():
        """What waited or was on its way ends with it, whatever he had said."""
        _block(homes)
        homes.tick("One")
        with homes.services["One"].engine.begin() as conn:
            mail_asks.orphans(conn, asdict(homes.store("One").binding), homes.services["One"]._scope[0].pairing_epoch)
            conn.execute(work.delete().filter_by(kind="blocked"))

    def close_and_open():
        with homes.services["One"].engine.begin() as conn:
            mail_names.close_mailbox(conn, "alice", mail._now())
            conn.execute(models.mail_names.update().filter_by(bot="alice").values(closed_at=None))

    def start():
        homes.tick("One", restart=True)

    def reset():
        _reset(homes.services["One"].engine)
        with homes.services["One"].engine.begin() as conn:
            conn.execute(models.mail_names.update().filter_by(bot="alice").values(closed_at=None))
        start()

    def another_owner():
        """Whatever still asked is of the one before him, and no yes of his is for it."""
        with homes.services["One"].engine.begin() as conn:
            mail_asks.orphans(conn, asdict(homes.store("One").binding), "of another owner")
        assert standing() == [] or "asks" not in mail.NOT_GONE  # The version before does not know them, and leaves them lying.

    acts = [write, write, write, lambda: press("send"), lambda: press("send"), lambda: press("decline"), take_back, close_and_open, block_and_let_go, start, reset, another_owner,
            lambda: homes.relay.advance(dice.choice((60, 4000, 90_000, 400_000))), lambda: homes.tick("One"), lambda: homes.tick("Two")]
    for _ in range(60):
        act = dice.choice(acts)
        if dice.random() < .2:
            _older(homes, monkeypatch, act)
        else:
            act()
    homes.relay.advance(400)
    for name in ("One", "Two"):
        homes.tick(name)
    came = [row.body for row in _rows(homes, "Two")]
    assert set(came) <= yes and len(came) == len(set(came)) and len(homes.relay.strangers) + len(came) <= len(yes)
    assert homes.services["One"].state in (State.READY, State.OFF)


def test_the_command_and_the_page_tell_the_same(homes):
    _open(homes)
    sent = _send(homes, asked=False)
    assert mail_exchange._outcome(homes.store("One"), "ses_alice", sent.letter_id).outcome == Outcome.ASKS  # Never `unknown`: it would be written once more.
    row = next(each for each in _api(homes, "One", "threads")["threads"] if each["newest"]["id"] == sent.row_id)
    assert row["asks"] == sent.row_id and row["newest"]["state"] == "asks"
    assert homes.use("One").send("ses_alice", Address("bob", "two"), "", "another").outcome == Outcome.ASKS
