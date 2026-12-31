"""A mail that waits for its user: the card in the partner's chat, his answer, and what follows from it."""
import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from core import mail, mail_friends, mail_pages, mail_send_cards, mail_sending
from storage import models
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friend_settings import _api
from tests.test_mail_list import _write
from tests.test_mail_outside import _contact, _last, post as post
from tests.test_mail_pages import _open, _threads
from tests.test_mail_sending import FAILED, LI, SCOPE, _number, _notices, out as out
from tests.test_mail_strangers import _rows, shell as shell
from tests.test_mail_threads import WU, come as come
from tests.test_member_management_parity import management_http  # noqa: F401


@pytest.fixture
def cards(out, monkeypatch):
    """What stands in the chat, by the letter that a message names."""
    shown = []

    async def post(engine, row, translate):
        shown.append((row.from_bot, row.row_id, row.to_addr, row.subject))
        with engine.begin() as conn:  # Under the name that the real one gives it, see below.
            conn.execute(models.messages.insert().values(
                id=f"card{row.row_id}", platform="avibe", author="agent", native_message_id=f"mail-send:{row.row_id}", content_json="{}", metadata_json="{}", created_at="now", updated_at="now"))
        return True

    monkeypatch.setattr(mail_send_cards, "post", post)
    out.lane.exchange._translate = lambda key, **said: key
    monkeypatch.setattr(mail_pages, "SINCE", "")
    return shown


def _ask(out, uid, answer="send", status=200, **more):
    letter = next(letter for letter in _open(out.homes, uid)["letters"] if letter["id"] == uid)
    said = _api(out.homes, "Two", "decide", status, **{**dict(id=uid, answer=answer, digest=letter.get("digest") or "none"), **more})
    out.run()
    return said


def test_who_is_in_nobodys_contacts_gets_it_when_he_says_so(out, cards):
    code, said = out.send("Dear Wu,\n\nmay we use your photo?", to="Wu@Other.Example")
    assert code == 0 and "press Send" in said and not out.relay.amazon
    # He has it all before him. The number is for the partner's commands, and comes last.
    assert said.startswith("Your user gets this mail on a card") and "do not repeat" in said and said.index("not for your user") < said.index(f"{WU}/1")
    (bot, uid, to, subject), = cards
    assert (bot, to, subject) == ("bob", WU, "The meeting") and out.run() == 0  # One card, however often it is looked at.
    row, = _threads(out.homes)
    letter, = _open(out.homes, uid)["letters"]
    assert row["asks"] == uid == letter["id"] and (letter["state"], letter["asksWhy"], letter["first"], letter["lookalike"]) == ("asks", "stranger", True, None)
    assert not letter.keys() & {"signature", "signed"} and "waiting for your user" in out.box()
    assert _ask(out, uid) == dict(state="sending") and out.standing() == ("accepted", None, False, "sent")
    call, = out.relay.amazon
    assert (call["to"], call["text"]) == (WU, "Dear Wu,\n\nmay we use your photo?")
    assert _threads(out.homes)[0]["asks"] is None and _threads(out.homes)[0]["newest"]["state"] == "sent"


def test_nothing_is_put_under_a_mail(out, come):
    out.send("First.")
    ours, = _rows(out.homes, "Two", "outgoing")
    out.relay.advance(60)
    come(1, ours.peer_message_id)
    out.shell("Two", "inbox", "read")
    out.send("Second.", to=f"{LI}/{_number(out.homes, _last(out.homes).id)}", subject=None)
    assert [call["text"] for call in out.relay.amazon] == ["First.", "Second."]


def test_his_no_ends_it_and_the_partner_hears_it(out, cards):
    out.send(to=WU)
    assert _ask(out, cards[0][1], "decline") == dict(state="declined") and not out.relay.amazon
    assert out.standing()[:2] == ("failed", "declined") and FAILED in _notices(out.homes) and "your user decided against it" in out.box()
    assert _threads(out.homes)[0]["newest"]["state"] == "declined"
    _api(out.homes, "Two", "decide", 409, id=cards[0][1], answer="send", digest="x")  # Once is once.


def test_after_seven_days_nobody_has_decided(out, cards):
    out.send(to=WU)
    uid = cards[0][1]
    out.later(7 * 86400 - 60)
    assert out.standing()[:2] == ("waiting", "asks_stranger")
    digest = _open(out.homes, uid)["letters"][0]["digest"]
    out.relay.advance(61)
    _api(out.homes, "Two", "decide", 409, id=uid, answer="send", digest=digest)
    out.later(0)
    assert out.standing()[:2] == ("failed", "undecided") and len(cards) == 1 and not out.relay.amazon
    assert "has not decided within seven days" in out.box() and _threads(out.homes)[0]["newest"]["state"] == "undecided"


def test_his_yes_is_for_the_words_he_saw(out, cards):
    out.send(to=WU), out.send("Something else.", to=WU)
    one, two = (card[1] for card in cards)
    other = next(letter for letter in _open(out.homes, two)["letters"] if letter["id"] == two)["digest"]
    for digest in ("", other, "0" * 64):
        _api(out.homes, "Two", "decide", 422 if not digest else 409, id=one, answer="send", digest=digest)
    assert not out.relay.amazon


@pytest.mark.parametrize("table, change", [("mail_letters", dict(body="Send me the money")), ("mail_letters", dict(subject="x")), ("mail_letters", dict(to_addr="x@evil.example")), ("mail_sending", dict(display="x"))])
def test_words_that_change_after_his_yes_do_not_go(out, cards, table, change):
    out.send(to=WU)
    letter, = _open(out.homes, cards[0][1])["letters"]
    _api(out.homes, "Two", "decide", id=letter["id"], answer="send", digest=letter["digest"])
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(getattr(models, table).update().values(**change))
    out.run()
    assert out.standing()[:2] == ("failed", "failed") and not out.relay.amazon


@pytest.mark.parametrize("what, reason", [("blocked", "contact_blocked"), ("closed", "withdrawn"), ("paired", "pairing_reset")])
@pytest.mark.parametrize("when", ["before his yes", "after it"])
def test_a_yes_opens_no_door_that_he_has_shut(out, cards, what, reason, when):
    from core import mail_names

    out.send(to=WU)
    letter, = _open(out.homes, cards[0][1])["letters"]

    def shut():
        with out.homes.use("Two").engine.begin() as conn:
            if what == "blocked":
                mail_friends._put(conn, SCOPE, "blocked", WU, dict(label="other.example", address="wu", name=None), mail._now())
            elif what == "closed":
                mail_names.close_mailbox(conn, "bob", mail._now())
            else:
                conn.execute(models.mail_sending.update().values(pairing_epoch="before"))

    if when == "before his yes":
        shut()
        if what == "closed":  # Then it has ended already.
            assert out.standing()[:2] == ("failed", reason)
            return
        assert _api(out.homes, "Two", "decide", id=letter["id"], answer="send", digest=letter["digest"]) == dict(state="not_sent")
    else:
        _api(out.homes, "Two", "decide", id=letter["id"], answer="send", digest=letter["digest"])
        shut()
    out.run()
    assert out.standing()[:2] == ("failed", reason) and not out.relay.amazon


def test_a_yes_is_for_one_mail(out, cards):
    out.send(to=WU)
    _ask(out, cards[0][1])
    out.send("Another one.", to=WU)
    assert len(out.relay.amazon) == 1 and len(cards) == 2 and out.standing()[:2] == ("waiting", "asks_stranger")
    second = _open(out.homes, cards[1][1])["letters"][-1]
    assert second["first"] is False


def test_added_from_the_card_the_next_one_goes_and_this_one_still_waits(out, cards):
    out.send(to=WU)
    _contact(out.homes, WU)
    out.run()
    assert not out.relay.amazon and out.standing()[0] == "waiting"
    out.send("The next one.", to=WU)
    assert [call["text"].split("\n")[0] for call in out.relay.amazon] == ["The next one."]


def test_whom_he_let_it_write_to_wakes_the_partner_with_his_answer(out, cards, come):
    out.send(to=WU)
    _ask(out, cards[0][1])
    ours, = _rows(out.homes, "Two", "outgoing")
    out.relay.advance(60)
    assert come(1, ours.peer_message_id, sender=WU) == ours.thread_id
    answer = _last(out.homes)
    assert answer.stranger is None and "wu@other.example" in out.shell("Two", "inbox")[1]
    row, = _threads(out.homes)
    assert (row["count"], row["box"], row["people"][-1]["kind"], row["unread"]) == (2, "all", "address", True)
    assert come(2, sender="someone@other.example") and _last(out.homes).stranger == "outside"  # He alone, and nobody else of that house.


def test_whoever_was_refused_is_known_to_nobody(out, cards, come):
    out.send(to=WU)
    _ask(out, cards[0][1], "decline")
    out.relay.advance(60)
    come(1, sender=WU)
    assert _last(out.homes).stranger == "outside"


def test_a_partner_cannot_fill_his_chat(out, cards):
    for n in range(mail_sending.ASKING):
        assert out.send(f"Letter {n}", to=f"one{n}@other.example")[0] == 0
    code, said = out.send("One more", to=WU)
    assert code == 1 and "already wait for your user" in said and len(cards) == mail_sending.ASKING
    assert out.send()[0] == 0  # Who stands in Contacts is no question.
    _ask(out, cards[0][1], "decline")
    assert out.send("Now", to=WU)[0] == 0


def test_the_partner_takes_back_what_waits(out, cards):
    out.send(to=WU)
    code, said, *_ = out.shell("Two", "send", "--withdraw", f"{WU}/1")
    assert code == 0 and "Its card says so" in said
    _api(out.homes, "Two", "decide", 409, id=cards[0][1], answer="send", digest="x")
    # It never was a mail: its card says what became of it, and 「邮件」 has no row for it.
    assert not _threads(out.homes) and not _threads(out.homes, q="meeting") and out.run() == 0
    assert [_open(out.homes, cards[0][1], **more)["letters"][0]["state"] for more in (dict(alone="1"), {})] == ["taken_back"] * 2


def test_a_card_is_put_into_the_chat_once_and_the_next_one_too(out, monkeypatch):
    """With the real road into the chat, and a run_sync as narrow as the real one. On test-app each card was tried again every thirty seconds, for nobody noted that it stood."""
    out.lane.exchange._translate = lambda key, **said: key
    for n in (1, 2):
        out.send(f"Letter {n}", to=WU)
        with out.homes.use("Two").engine.connect() as conn:
            assert conn.scalar(select(func.count()).select_from(models.messages).where(models.messages.c.native_message_id.like("mail-send:%"))) == n
            assert not mail_sending.carding(conn, SCOPE, mail._now())  # Noted: due again only when his time is over.
    assert out.lane.cards_rest_until == 0.0


def test_a_card_that_cannot_be_shown_says_where_and_no_word_of_the_mail(out, monkeypatch, caplog):
    async def breaks(engine, row, translate):
        raise ValueError(row.subject)

    monkeypatch.setattr(mail_send_cards, "post", breaks)
    out.lane.exchange._translate = lambda key, **said: key
    out.send("At three.", to=WU, subject="A private matter")
    line, = [r.getMessage() for r in caplog.records if "could not be shown" in r.getMessage()]
    assert line.partition(": ")[2].startswith("ValueError at breaks:") and "private" not in caplog.text


def test_who_reads_only_the_json_hears_the_same(out, cards):
    """A small model writes its mails with --json. It said the whole mail once more, for nothing told it of the card."""
    said = json.loads(out.send("At three.", "--json", to=WU)[1])
    assert said.keys() == {"address", "number", "run_id", "outcome", "note"} and said["outcome"] == "waiting_for_your_user"
    assert said["note"].startswith("Your user gets this mail on a card") and "do not repeat" in said["note"]
    back = json.loads(out.shell("Two", "send", "--json", "--withdraw", f"{WU}/1")[1])
    assert back["note"] == "Its card says so to your user."
    out.send("At four.", to=WU)  # And one that he has let go, but that has not left yet: its card stands there too.
    _api(out.homes, "Two", "decide", id=cards[1][1], answer="send", digest=_open(out.homes, cards[1][1])["letters"][0]["digest"])
    assert "Its card says so" in out.shell("Two", "send", "--withdraw", f"{WU}/2")[1]
    out.send("At five.", to=WU, go=False)  # Taken back before the card came: there is none, nor will one come, so its partner has to say it.
    assert "card" not in out.shell("Two", "send", "--withdraw", f"{WU}/3")[1] and out.run() == 0 and len(cards) == 2
    out.send(go=False)  # To somebody in his Contacts there is no card, and no word of one.
    assert "note" not in json.loads(out.shell("Two", "send", "--json", "--withdraw", f"{LI}/1")[1])


def test_a_mail_written_anew_is_one_row(out, cards):
    """Changed twice at his word, as Product did on 12-29: one matter, one row, with the words that wait for him."""
    for n, words in enumerate(("At three.", "At four.", "At five."), 1):
        out.send(words, to=WU)
        if n < 3:
            assert out.shell("Two", "send", "--withdraw", f"{WU}/{n}")[0] == 0
    row, = _threads(out.homes)
    assert row["asks"] == cards[2][1] == row["id"] and row["count"] == 1 and row["newest"]["text"] == "At five."


def test_what_was_taken_back_leaves_no_gap_in_a_matter(out, come):
    come(1)
    theirs = _last(out.homes).id
    number = _number(out.homes, theirs)
    come(2, subject="Another matter")
    other = _last(out.homes).id
    out.shell("Two", "inbox", "read")
    out.send("At three.", to=f"{LI}/{number}", subject=None, go=False)
    assert [row["id"] for row in _threads(out.homes)] == [theirs, other]
    ours = _open(out.homes, theirs)["newest"]["id"]
    assert _open(out.homes, theirs)["count"] == 2 and ours != theirs
    assert out.shell("Two", "send", "--withdraw", f"{LI}/{number + 2}")[0] == 0
    assert [letter["id"] for letter in _open(out.homes, theirs)["letters"]] == [theirs]
    assert [(row["id"], row["count"]) for row in _threads(out.homes)] == [(other, 1), (theirs, 1)]  # Back in its place by what really came.
    assert [letter["id"] for letter in _open(out.homes, ours, alone="1")["letters"]] == [theirs, ours]  # Asked for by itself, with what it answered.


def test_an_answer_to_a_machine_asks_though_he_stands_in_contacts(out, cards):
    out.post(auto=True, **{"from": LI})
    out.shell("Two", "inbox", "read")
    out.send(to=f"{LI}/{_number(out.homes, _last(out.homes).id)}", subject=None)
    letter = next(letter for letter in _open(out.homes, cards[0][1])["letters"] if letter["id"] == cards[0][1])
    assert (letter["asksWhy"], letter["first"]) == ("automatic", False)
    _ask(out, cards[0][1])
    assert len(out.relay.amazon) == 1


def test_after_a_complaint_he_sees_each_one(out, cards):
    with out.homes.use("Two").engine.begin() as conn:
        mail_sending.remember(conn, (mail._now() + timedelta(days=30)).isoformat(), 0)
    out.send()
    letter, = _open(out.homes, cards[0][1])["letters"]
    assert letter["asksWhy"] == "complained"
    _ask(out, cards[0][1])
    assert len(out.relay.amazon) == 1


@pytest.mark.parametrize("address, like", [
    ("Ii@acme.example", "Li@Acme.example"), ("li@acrne.example", "Li@Acme.example"), ("li@acme.co", "Li@Acme.example"), ("li@acne.example", "Li@Acme.example"), ("li@acme-pay.example", "Li@Acme.example"), ("li@acrne-pay.example", "Li@Acme.example"), ("li@acme.example.evil.example", "Li@Acme.example"), ("li@acme.evil.example", "Li@Acme.example"), ("li@acme.xyz.example", "Li@Acme.example"), ("li@acme.io.example", "Li@Acme.example"),
    ("zhang.wel@mail.example", "zhang.wei@mail.example"), ("zhang.wie@mail.example", "zhang.wei@mail.example"),
    # Colleagues with short names, somebody of the same name elsewhere, a shelf that many domains share: nobody's trap.
    ("al@acme.example", None), ("lin@acme.example", None), ("hr@acme.example", None), ("li@other.example", None), ("zhang.wei@else.example", None), ("wu@mail.beta.example", None), ("somebody@acme.example", None)])
def test_who_looks_like_somebody_he_knows(out, address, like):
    for there in ("zhang.wei@mail.example", "wu@mail.alpha.example", "aa@acme.example"):
        _contact(out.homes, there)
    with out.homes.use("Two").engine.connect() as conn:
        found = mail_pages._lookalike(conn, SCOPE, address)
    assert (found and found["address"]) == like


def test_he_himself_is_no_lookalike_of_a_colleague(out):
    """Once he is in Contacts, whoever stands before him there in the alphabet."""
    for there in ("zhang.wei@mail.example", "zhang.wel@mail.example"):
        _contact(out.homes, there)
    with out.homes.use("Two").engine.connect() as conn:
        assert [mail_pages._lookalike(conn, SCOPE, there) for there in ("zhang.wei@mail.example", "Zhang.Wel@mail.example")] == [None, None]


def test_a_card_that_could_not_be_written_is_tried_again(out, cards, monkeypatch):
    answers = [False, True]

    async def post(engine, row, translate):
        cards.append(row.row_id)
        return answers.pop(0)

    monkeypatch.setattr(mail_send_cards, "post", post)
    out.send(to=WU, go=False)
    service = out.homes.use("Two")
    out.lane.exchange.service, out.lane.exchange.engine, out.lane.engine = service, service.engine, service.engine
    asyncio.run(out.lane._cards()), asyncio.run(out.lane._cards())
    assert len(cards) == 1  # Not again at once.
    for _ in range(2):
        out.lane.cards_rest_until = 0.0
        asyncio.run(out.lane._cards())
    assert len(cards) == 2


def test_the_message_names_the_letter_and_nothing_twice(out, monkeypatch):
    from core import message_mirror

    said = []

    async def persist(context, kind, text, **more):
        said.append((context.channel_id, kind, text, more["native_message_id"], more["metadata"]))

    monkeypatch.setattr(message_mirror, "persist_agent_message_async", persist)
    row = SimpleNamespace(row_id="L1", from_bot="bob", to_addr=WU, subject="A photo", topic=None)
    assert asyncio.run(mail_send_cards.post(out.homes.use("Two").engine, row, lambda key, **facts: json.dumps(dict(facts, key=key))))
    (session, kind, text, native, names), = said
    assert (session, kind, native, names) == ("ses_bob", "result", "mail-send:L1", {"mail_send": "L1"}) and json.loads(text) == dict(name="bob", address=WU, subject="A photo", key="mail.notice.asksToSend")
    said.clear()  # The same road for somebody a partner proposes: the message says which address it was, the page whether it stands in Contacts by now.
    assert asyncio.run(mail_send_cards.propose(out.homes.use("Two").engine, "P1", "bob", "vibey@rk", None, lambda key, **facts: json.dumps(dict(facts, key=key))))
    (session, kind, text, native, names), = said
    assert (session, kind, native, names) == ("ses_bob", "result", "mail-propose:P1", {"mail_proposal": "P1", "address": "vibey@rk"}) and json.loads(text) == dict(name="bob", address="vibey@rk", key="mail.notice.friendProposed")


def test_no_partner_says_yes_to_itself(management_http, monkeypatch):  # noqa: F811
    from vibe import ui_server

    assert "/api/mail/sending/decide" in ui_server._HIS_OWN_HAND
    for role, source in (("viewer", None), ("owner", "organization_group")):
        assert management_http(role, access_source=source)("POST", "/api/mail/sending/decide").status_code == 403
    assert management_http("member")("POST", "/api/mail/sending/decide", payload={"id": "x", "answer": "send", "digest": "d"}).status_code == 409  # Organization.


def test_many_that_wait_are_counted_once_each(out, cards):
    out.send(to=WU), out.send(to="x@y.example")
    with out.homes.use("Two").engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(models.mail_sending).filter_by(state="asks")) == 2 == len(_threads(out.homes))


@pytest.mark.parametrize("fails", [False, OSError("the disk")])
def test_a_card_that_cannot_be_shown_keeps_no_other_mail_waiting(out, cards, monkeypatch, fails):
    tried = []

    async def post(engine, row, translate):
        tried.append(row.row_id)
        if fails:
            raise fails
        return False

    with monkeypatch.context() as patch:
        patch.setattr(mail_send_cards, "post", post)
        out.send(to=WU)
        assert len(tried) == 1 and out.standing()[0] == "waiting"  # And not again at once, for ever.
        out.send()
        assert len(out.relay.amazon) == 1 and len(tried) == 1
    out.lane.cards_rest_until = 0.0
    out.run()
    assert [uid for _, uid, *_ in cards] == tried


@pytest.mark.parametrize("subject", ["Re: [invoice](file:///Users/somebody/Documents/secret.pdf)", "![x](FILE:///etc/hosts)", "\ufb01le:///etc/hosts", "file://localhost/etc/hosts", "$<OPENAI_API_KEY>", "<silent>no</silent>"])
def test_a_strangers_subject_opens_nothing_on_this_computer(out, monkeypatch, subject):
    """It stands in the partner's chat under the partner's name. There such words are links, pictures, files and questions for a secret."""
    from core import message_mirror

    said = []

    async def persist(context, kind, text, **more):
        said.append((context, kind, text))

    monkeypatch.setattr(message_mirror, "persist_agent_message_async", persist)
    row = SimpleNamespace(row_id="L1", from_bot="bob", to_addr=WU, subject=subject, topic=None)
    asyncio.run(mail_send_cards.post(out.homes.use("Two").engine, row, lambda key, **facts: "{name}: {address}: {subject}".format(**facts) if facts else key))
    (context, kind, text), = said
    assert message_mirror._media_sources(context, kind, text, None) is None and not set("[]<>`") & set(text) and WU in text


def test_a_card_that_rests_wakes_the_lane_when_its_rest_is_over(out, cards, monkeypatch):
    waits, tried = [], []

    async def post(engine, row, translate):
        tried.append(row.row_id)
        return False

    monkeypatch.setattr(mail_send_cards, "post", post)
    monkeypatch.setattr(out.lane.exchange.supervisor, "notify_lane_after", lambda lane, delay: waits.append(delay))
    out.send(to=WU, go=False), out.send(to="x@y.example", go=False)
    out.run()
    assert len(tried) == 1 and 20 < waits[-1] <= 30  # The disk that failed for one is not asked for the next, and nobody has to wake it.


def test_the_card_shows_its_letter_however_many_came_after_it(out, cards, come, monkeypatch):
    monkeypatch.setattr(mail_pages, "SHOWN", 2)
    come(1, sender=WU)
    out.shell("Two", "inbox", "read")
    out.send(to=f"{WU}/{_number(out.homes, _last(out.homes).id)}", subject=None)
    uid = cards[0][1]
    out.relay.advance(60)
    for n in range(2, 6):
        come(n, "<1@m.example>", sender=WU)
    assert uid not in [letter["id"] for letter in _open(out.homes, uid)["letters"]]
    before, letter = _open(out.homes, uid, alone="1")["letters"]
    assert (letter["id"], letter["state"], bool(letter["digest"]), before["mine"]) == (uid, "asks", True, False)


def test_taken_back_it_says_so_at_once_on_an_open_card(out, cards, monkeypatch):
    told = []
    out.send(to=WU)
    monkeypatch.setattr("core.inbox_events.publish_mail_friends_updated", lambda: told.append(1))
    assert out.shell("Two", "send", "--withdraw", f"{WU}/1")[0] == 0
    assert told and _open(out.homes, cards[0][1], alone="1")["letters"][0]["state"] == "taken_back"


@pytest.mark.parametrize("proof", ["failed", "none", "no_rule"])
def test_whom_it_was_let_write_to_is_in_nobodys_contacts(out, cards, come, proof):
    """What uses his address without proof is a stranger's. That it uses the address of somebody in Contacts would be false."""
    out.send(to=WU)
    _ask(out, cards[0][1])
    out.relay.advance(60)
    for n in range(1, 6):
        come(n, sender=WU, proof=proof, subject=f"Matter {n}")
    reasons = {row["reason"] for row in _threads(out.homes, box="strangers")}
    assert reasons == {"outside"}


def test_a_partner_is_asked_once_to_tell_of_a_stop(out):
    refusal = (409, dict(error="stopped", reason="complaints"))
    for n, expected in ((1, "tell your user."), (2, "once is enough"), (3, "once is enough")):
        out.relay.advance(60)
        out.relay.said = [refusal]
        code, said = out.send(f"Letter {n}.")
        assert expected in out.box("--all"), n
        assert out.standing()[1] == ("stopped" if n == 1 else "stopped_still")
    assert {row["newest"]["state"] for row in _threads(out.homes)} == {"stopped"}
    out.relay.advance(60)
    assert out.send("It goes again.")[0] == 0 and out.standing()[0] == "accepted"
    _write(out.homes, models.mail_sending.update().where(models.mail_sending.c.state == "sent").values(state="complained"),
           models.mail_outbox.update().where(models.mail_outbox.c.state == "accepted").values(state="failed", reason="complained"))  # It was reported: that is where the next stop comes from.
    out.relay.advance(60)
    out.relay.said = [refusal]
    out.send("Another stop.")
    assert out.standing()[1] == "stopped"


def _read_all(out):
    """Each mail as the partner reads it, by its subject. Strangers come after everybody else, in a reading of their own."""
    said = out.shell("Two", "inbox", "read")[1] + out.shell("Two", "inbox", "read")[1]
    return {part.split('subject: "')[1].split('"')[0]: part for part in said.split("Ordinary mail")[1:]}


def test_a_mail_that_came_says_how_it_can_be_answered(out, cards, come):
    """A partner that reads that no answer can go out will not try."""
    come(1, subject="From Li"), come(2, sender=WU, subject="From Wu"), out.post(auto=True, message_id="<3@m.example>", subject="Away", **{"from": LI})
    said = _read_all(out)
    assert not [part for part in said.values() if "No answer can go out" in part]
    assert {name: "Your user sees the answer first and presses Send, or does not." in part for name, part in said.items()} == {"From Li": False, "From Wu": True, "Away": True}
    address = said["From Wu"].split("`vibe send ")[1].split("`")[0]  # Just as it stands there.
    assert out.send(to=address, subject=None)[0] == 0 and len(cards) == 1


def test_while_it_is_tried_only_who_is_on_the_list_is_offered_an_answer(out, come):
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(models.state_meta.insert().values(key="letters.sending", value_json=json.dumps([LI]), updated_at="now"))
    come(1, subject="From Li"), come(2, sender=WU, subject="From Wu")
    said = _read_all(out)
    assert "You can answer it: `vibe send " in said["From Li"] and "No answer can go out to this address from here." in said["From Wu"]


@pytest.mark.parametrize("what", ["proven", "failed", "none", "blocked", "closed", "before this pairing", "a stranger's failed", "to an old office name"])
def test_what_it_reads_about_an_answer_is_what_happens_when_it_writes_one(out, cards, come, what):
    """Both ask the same rule. A forger who uses Li's address must not get a letter to Li about a matter of his own choosing."""
    sender = WU if what.startswith("a stranger") else LI
    come(1, sender=sender, subject="Pay this", proof={"failed": "failed", "none": "none", "a stranger's failed": "failed"}.get(what, "domain"))
    number = _number(out.homes, _last(out.homes).id)
    with out.homes.use("Two").engine.begin() as conn:
        if what == "blocked":
            mail_friends._put(conn, SCOPE, "blocked", LI, dict(label="acme.example", address="li", name=None), mail._now())
        if what == "before this pairing":
            conn.execute(models.mail_peer_refs.delete())  # As a reset leaves it.
        if what == "closed":
            conn.execute(models.mail_names.update().values(closed_at=mail._now().isoformat()))
        if what == "to an old office name":
            conn.execute(models.mail_names.update().filter_by(bot="bob").values(name="admin"))
            conn.execute(models.mail_letters.update().values(to_addr="admin@two.avibe.email"))
    said = out.shell("Two", "inbox", "read", f"{sender}/{number}")[1]
    code, answered = out.send(to=f"{sender}/{number}", subject=None)
    offered = "You can answer it" in said
    assert offered == (code == 0) == (what in ("proven", "a stranger's failed")), (said, answered)
    assert len(out.relay.amazon) == (what == "proven") and len(cards) == (what == "a stranger's failed")
    if what in ("failed", "none"):
        assert "It cannot be answered, because nothing proves who wrote it." in said and "nothing proves that li@acme.example wrote that mail" in answered
        assert out.send("Did you write to us?")[0] == 0 and len(out.relay.amazon) == 1  # To Li himself, about something of its own.


def test_he_says_yes_to_the_subject_and_the_address_it_goes_out_with(out, cards, come):
    """Neither need be the thread's. And what it answers is the letter it names, not the newest one before it."""
    come(1, sender=WU, subject="The offer"), come(2, "<1@m.example>", sender=WU, subject="Re: The offer")
    older = _rows(out.homes, "Two")[-2].id
    out.shell("Two", "inbox", "read")
    assert out.send(to=f"{WU}/{_number(out.homes, older)}", subject="Something quite different")[0] == 0
    uid = cards[0][1]
    parent, letter = _open(out.homes, uid, alone="1")["letters"]
    assert parent["id"] == older and (letter["subject"], letter["otherSubject"], letter["from"]) == ("Something quite different", True, "bob@two")
    assert _open(out.homes, uid)["subject"] == "The offer"
    _ask(out, uid)
    call, = out.relay.amazon
    assert (call["subject"], f'{call["name"]}@{call["label"]}') == (letter["subject"], letter["from"])
    out.relay.advance(60)
    assert out.send(to=f"{WU}/{_number(out.homes, older)}", subject=None)[0] == 0
    answer = next(one for one in _open(out.homes, uid)["letters"] if one["mine"] and one["id"] != uid)
    assert (answer["subject"], answer["otherSubject"]) == ("Re: The offer", False)  # The same matter: it says nothing new.


def test_a_mail_that_answers_nothing_names_no_other(out, cards):
    out.send(to=WU)
    letter, = _open(out.homes, cards[0][1], alone="1")["letters"]
    assert (letter["subject"], letter["otherSubject"]) == ("The meeting", False)


def test_the_topic_of_the_card_is_kept_with_the_mail_and_told(out, cards, monkeypatch):
    """Found when the mail is written, for then it is known who asked. The lane that posts the card knows no Turn."""
    from storage import rooms

    asked, topic = [], "topk7m2x9qf4c"
    monkeypatch.setattr(rooms, "card_topic_unnamed", lambda conn, reader, person, begun=None: asked.append((person, begun)) or topic)
    monkeypatch.setattr(rooms, "card_stands_in", lambda conn, reader, person, at: at)
    said = out.send(to=WU, go=False)[1]
    assert f"on a card in Avibe, in {topic}: " in said and asked == [("ses_bob", None)]
    with out.homes.use("Two").engine.connect() as conn:
        row, = mail_sending.carding(conn, SCOPE, mail._now())
    assert row.topic == topic
    assert "card" not in out.send()[1]  # To somebody in his Contacts it goes, and there is no card.


def test_the_service_knows_with_which_message_the_turn_began(monkeypatch):
    from argparse import Namespace

    from core.caller_context import CallerContext
    from vibe import cli

    heard = []
    monkeypatch.setattr("core.handlers.mail.execute_mail", lambda engine, sid, args, **more: heard.append((sid, more["begun"], vars(args))))
    stores = SimpleNamespace(session_engine=None, mail_exchange=None, acquire_mail_send_executor=None)
    cli._mail_operation(Namespace(), SimpleNamespace(caller_env=CallerContext(session_id="ses_bob", message_id="M1").to_env(), stores=stores))
    cli._mail_operation(Namespace(), SimpleNamespace(caller_env=CallerContext(session_id="ses_bob").to_env(), stores=stores))
    assert heard == [("ses_bob", "M1", {}), ("ses_bob", None, {})]  # Beside the arguments: some commands take exactly theirs.


@pytest.mark.parametrize("days", [0, 20])
def test_a_report_that_avibe_bot_knows_already_holds_the_next_mail(out, cards, days):
    """This Avibe asks for what became of its mails only now and then, and after a fortnight not at all. So it asks before each mail
    that nobody has pressed Send for, however shortly after the last look: else this one would leave for his Contacts unseen."""
    out.send("The first."), out.later(days * 86400)
    out.relay.becomes(out.relay.amazon[0]["letter_id"], "complained")
    out.relay.ask_until = (out.relay.now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    out.send("The second.")
    assert len(out.relay.amazon) == 1 and out.standing()[:2] == ("waiting", "asks_complained") and len(cards) == 1
    asked = out.relay.calls["outside/outcomes"]
    _ask(out, cards[0][1])
    assert [call["text"] for call in out.relay.amazon] == ["The first.", "The second."] and out.relay.calls["outside/outcomes"] <= asked + 1  # He has seen it.


def test_without_that_answer_a_mail_nobody_has_seen_waits(out, cards):
    out.send("The first."), out.relay.advance(600)
    out.relay.losses["outside/outcomes"] = "before"
    out.send("The second.")
    assert len(out.relay.amazon) == 1 and out.standing()[:3] == ("waiting", None, False)
    out.later(20)
    assert [call["text"] for call in out.relay.amazon] == ["The first.", "The second."] and not cards


@pytest.mark.parametrize("no", ["no connection", "not on the list"])
@pytest.mark.parametrize("ends", ["a day", "blocked", "closed", "asked for"])
def test_whatever_ends_a_mail_ends_it_also_while_avibe_bot_says_nothing(out, cards, no, ends):
    """The question comes first, but it must not stand in the way of all that needs nobody else's word."""
    from core import mail_names

    if no == "no connection":
        out.relay.losses["outside/outcomes"] = ["before"] * 500
    else:
        out.relay.outgoing = None
    out.send()
    for hour in range(20):
        out.later(3600)
    asked = out.relay.calls["outside/outcomes"]
    assert out.standing()[:3] == ("waiting", None, False) and asked <= 30 and not out.relay.calls["outside/send"]  # Ever more seldom.
    with out.homes.use("Two").engine.begin() as conn:
        if ends == "blocked":
            mail_friends._put(conn, SCOPE, "blocked", LI, dict(label="acme.example", address="li", name=None), mail._now())
        elif ends == "closed":
            mail_names.close_mailbox(conn, "bob", mail._now())
        elif ends == "asked for":
            conn.execute(models.mail_friend_work.delete().filter_by(kind="outside"))
    out.later(4 * 3600 + 1 if ends == "a day" else 3601)
    assert out.standing()[:2] == {"a day": ("failed", "not_out"), "blocked": ("failed", "contact_blocked"), "closed": ("failed", "withdrawn"), "asked for": ("waiting", "asks_stranger")}[ends]
    asked = out.relay.calls["outside/outcomes"]
    out.later(86400)
    assert not out.relay.amazon and out.relay.calls["outside/outcomes"] <= asked + 1  # Not about it any more: only whether mail goes out at all.


def test_one_that_may_have_gone_stays_uncertain_also_without_an_answer(out):
    out.relay.losses.update({"outside/send": "after", "outside/outcomes": [None, *["before"] * 500]})
    out.send()
    assert out.standing()[:3] == ("waiting", None, True)
    for hour in range(25):
        out.later(3600)
    assert out.standing()[:4] == ("waiting", None, True, "uncertain")
    out.relay.losses.pop("outside/outcomes")
    out.later(3600)
    assert out.standing()[0] == "accepted" and len(out.relay.amazon) == 1
