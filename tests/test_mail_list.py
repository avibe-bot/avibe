"""「邮件」: one list over everything the owner may open, and nothing else."""
import json
import random
from datetime import timedelta

import pytest
from sqlalchemy import event, select

from config.v2_config import V2Config
from core import mail, mail_list, mail_names, mail_people, mail_quiet
from storage import models
from storage.db import get_cached_sqlite_engine
from tests.mail_relay_double import stopped
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friend_settings import _api
from tests.test_mail_friends import _next
from tests.test_mail_outside import _contact, post as post
from tests.test_mail_owner_reads import _answer
from tests.test_mail_quiet import _letter, _start
from tests.test_mail_strangers import _open, _pull, _send
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import ui_server

SCOPE = dict(backend_origin="https://backend.test", local_instance_id="Two")
c, refs, work = models.mail_letters.c, models.mail_peer_refs, models.mail_friend_work


def _write(homes, *statements):
    with homes.use("Two").engine.begin() as conn:
        for statement in statements:
            conn.execute(statement)


def _all(homes, **query):
    rows = []
    while True:
        page = _api(homes, "Two", "letters", **query)
        assert len(page["letters"]) <= mail_list.PAGE
        rows += page["letters"]
        if not page["next"]:
            return rows
        query["before"] = page["next"]


def _mixed(homes, post):
    """Friends both ways, two partners, a known person, strangers, junk."""
    _start(homes)
    _contact(homes, "li@acme.example")
    for bot in ("bob", "carol", "bob"):
        _letter(homes, bot)
        homes.relay.advance(1)
    _answer(homes, "first line\n\n  second   line " + "x" * 400)
    homes.relay.advance(1)
    for address in ("li@acme.example", "someone@else.example", "junk@else.example"):
        post(**{"from": address, "from_name": "Claimed"})
        homes.relay.advance(1)
    with homes.use("Two").engine.begin() as conn:
        uid = conn.scalar(select(c.id).where(c.from_addr == "junk@else.example"))
        conn.execute(models.mail_letters.update().where(c.id == uid).values(quiet="junk"))


def _opened(homes, uid, box, card, bot):
    from vibe.authorization import instance_owner_context
    from vibe.mail_friends import request_friends

    engine = homes.use("Two").engine
    action, data = (("read", dict(id=card, bot=bot, at=uid)) if box == "letters" else
                    ("stranger" if box == "strangers" else "letter", dict(id=uid)))
    value, code = request_friends(lambda: engine, instance_owner_context(), action, data)
    return value if code == 200 and value.get("available", True) else None


def _check(homes):
    """Every row opens, by what stands in it. Whatever can be opened has its row."""
    shown = {row["id"]: row for box in ("all", "junk") for row in _all(homes, box=box)}
    for row in shown.values():
        letter = _opened(homes, row["id"], row["box"], row["who"]["id"] or row["id"], row["partner"]["bot"])
        assert letter and letter["id"] == row["id"] and letter["at"] == row["at"] and letter["subject"] == row["title"], row
        if row["box"] == "letters":
            assert all(letter[key] == row[key] for key in ("mine", "state")) and letter["friend"]["address"] == row["who"]["address"]
        else:
            assert letter["reason"] == row["reason"] and letter["address"] == row["who"]["address"]
    assert {i for i, row in shown.items() if row["box"] == "strangers"} == {row["id"] for row in _all(homes, box="strangers")}
    with homes.use("Two").engine.connect() as conn:
        letters = conn.execute(select(c.id, c.route, c.to_bot, c.from_bot)).all()
        cards = [*conn.scalars(select(models.mail_friends.c.entry_id)), *conn.scalars(select(work.c.id).where(work.c.kind == "outside"))]
    for row in letters:
        bot = row.to_bot if row.route == "incoming" else row.from_bot
        opens = any(_opened(homes, row.id, box, None, None) for box in ("strangers", "junk")) or bot and any(
            _opened(homes, row.id, "letters", card, bot) for card in (*cards, row.id) if card)
        assert bool(opens) == (row.id in shown), row
    return shown


def test_every_row_opens_and_whatever_opens_has_a_row(homes, post):  # noqa: F811
    _mixed(homes, post)
    assert len(_check(homes)) == 7
    draw, table, friend = random.Random(7), models.mail_letters, models.mail_friends
    with homes.use("Two").engine.connect() as conn:
        ids = list(conn.scalars(select(c.id)))
    for _ in range(40):
        uid = draw.choice(ids)
        _write(homes, *draw.choice([
            [table.update().where(c.id == uid).values(quiet=draw.choice([None, None, "blocked", "junk"]))],
            [table.update().where(c.id == uid).values(stranger=draw.choice([None, None, "avibe", "outside"]))],
            [friend.update().values(state=draw.choice(["friend", "stopped", "asked", "ended"]))],
            [friend.update().values(blocked_at=draw.choice([None, None, "2026-12-26T00:00:00+00:00"]))],
            [refs.update().where(refs.c.row_id == uid).values(backend_origin=draw.choice([SCOPE["backend_origin"]] * 3 + ["https://other.test"]))],
            [work.delete().where(work.c.kind == "blocked"), work.insert().values(id="shut", **SCOPE, kind="blocked", slot=draw.choice(
                ["li@acme.example", "nobody@else.example"]), payload_json='{"address": "li", "label": "acme.example"}',
                created_at="2026-12-26T00:00:00+00:00")],
        ]))
        _check(homes)


def test_what_a_partner_writes_with_an_avibe_that_is_no_friend_stands_in_the_list_and_opens(homes):  # noqa: F811
    """What it told an outsider, and the answer that then woke it."""
    _open(homes)
    for body in ("a question", "and another one"):
        assert _send(homes, body, "Two", to="alice").outcome == "accepted"
    _pull(homes, "One")
    for n, body in enumerate(("the answer", "to another partner")):
        _send(homes, body, "One", to=("bob", "carol")[n])
    _pull(homes, "Two")
    rows = _all(homes)
    assert {(row["first"], row["mine"], row["box"], row["state"], row["reason"]) for row in rows} == {
        ("a question", True, "letters", "left", None), ("and another one", True, "letters", "left", None),
        ("the answer", False, "letters", None, None), ("to another partner", False, "strangers", None, "avibe")}
    assert all(row["who"]["address"] == "alice@one" and row["who"]["name"] is None and row["who"]["id"] is None and row["who"]["kind"] == "stranger" for row in rows)
    assert len(_all(homes, bot="bob")) == 3 and [row["first"] for row in _all(homes, bot="carol")] == ["to another partner"]
    answer = next(row for row in rows if row["first"] == "the answer")
    opened = _opened(homes, answer["id"], "letters", answer["id"], "bob")
    assert opened["stranger"] and opened["friend"] == dict(address="alice@one", name=None) and opened["more"] == 2
    older = _opened(homes, opened["older"], "letters", opened["older"], "bob")
    assert older["mine"] and older["state"] == "left" and older["stranger"]
    assert _opened(homes, answer["id"], "letters", answer["id"], "carol") is None  # Not this partner's.
    # Blocked, it goes from here as a friend's letters do, both ways. After that it stands there again.
    _api(homes, "Two", "block", id=next(row["id"] for row in rows if row["box"] == "strangers"))
    assert _all(homes) == [] and _opened(homes, answer["id"], "letters", answer["id"], "bob") is None and _check(homes)
    _api(homes, "Two", "unblock", id=_api(homes, "Two")["blocked"][0]["id"])
    assert {row["first"] for row in _all(homes)} >= {"a question", "and another one", "the answer"} and _check(homes)
    homes.relay.advance(40 * 86400)
    assert next(row for row in _all(homes) if row["mine"])["state"] == "left"  # Nothing ever comes back, so no day makes it a failure.
    _check(homes)
    # Without our switch for strangers there is no trace of it.
    _write(homes, models.state_meta.update().filter_by(key="letters.strangers").values(value_json="false"))
    assert _all(homes) == [] and _opened(homes, answer["id"], "letters", answer["id"], "bob") is None


def test_one_that_he_let_through_stands_there_too_and_a_later_friend_keeps_his_own_card(homes):  # noqa: F811
    _open(homes)
    _send(homes, "let me in")
    _pull(homes)
    row, = _all(homes)
    assert row["box"] == "strangers"
    _write(homes, models.mail_letters.update().values(stranger=None), work.delete().where(work.c.kind == "quiet"))  # As a yes to this one letter leaves it.
    row, = _all(homes)
    assert (row["box"], row["who"]["kind"]) == ("letters", "stranger") and _check(homes)
    assert _send(homes, "an answer", "Two", to="alice").outcome == "accepted"
    with homes.use("Two").engine.begin() as conn:
        from tests.test_mail_exchange import _friend
        from core.mail_pins import Binding
        _friend(conn, homes.relay.keys["One"], Binding("https://backend.test", "Two"))
        conn.execute(models.mail_friends.update().values(entry_id="entry", nickname="Desk"))
    # Made a friend by hand here, so that the letters of before stay what they were: under its address, not under his name for it.
    assert all(row["who"]["name"] is None and row["who"]["id"] is None for row in _all(homes)) and _all(homes, card="entry") == []
    _check(homes)


def test_a_row_says_who_which_way_and_the_first_words(homes, post):  # noqa: F811
    _mixed(homes, post)
    rows = _all(homes)
    assert [row["at"] for row in rows] == sorted((row["at"] for row in rows), reverse=True) and len(rows) == 6
    stranger, known, mine = rows[:3]
    assert (stranger["box"], stranger["who"]["kind"], stranger["who"]["id"], stranger["who"]["name"], stranger["who"]["address"]) == (
        "strangers", "address", None, "Claimed", "someone@else.example")
    assert (known["box"], known["who"]["kind"], known["who"]["name"]) == ("letters", "person", "Lee") and known["who"]["id"]
    assert (mine["mine"], mine["state"], mine["who"]["address"], mine["who"]["kind"], mine["who"]["id"], mine["partner"]["bot"]) == (
        True, "accepted", "alice@one", "friend", "entry", "bob")
    assert mine["first"].startswith("first line second line xxx") and len(mine["first"]) == 140
    assert rows[-1]["who"]["name"] == "Desk" and rows[-1]["title"] == "subject" and rows[-1]["state"] is None and not rows[-1]["read"]
    junk, = _all(homes, box="junk")
    assert (junk["box"], junk["reason"], junk["who"]["address"]) == ("junk", "junk", "junk@else.example")


def test_whoever_only_uses_the_address_of_somebody_known_does_not_get_his_name(homes, post):  # noqa: F811
    _start(homes)
    _contact(homes, "li@acme.example")
    for proof, name in (("failed", None), ("no_rule", "Lee")):
        post(**{"from": "li@acme.example", "from_name": "Lee", "proof": proof})
        homes.relay.advance(1)
        row = _all(homes)[0]
        assert (row["who"]["name"], row["who"]["address"], row["reason"]) == (name, "li@acme.example", None if name else "outside_posing")
        assert row["who"].get("known") == (None if name else "Lee")


def test_narrowed_to_a_card_a_partner_or_both(homes, post):  # noqa: F811
    _mixed(homes, post)
    person = next(row["who"]["id"] for row in _all(homes) if row["who"]["kind"] == "person")
    assert [row["mine"] for row in _all(homes, card="entry")] == [True, False, False, False]
    assert [row["who"]["address"] for row in _all(homes, card=person)] == ["li@acme.example"]
    assert {row["partner"]["bot"] for row in _all(homes, bot="carol")} == {"carol"}
    assert len(_all(homes, card="entry", bot="bob")) == 3 and _all(homes, card=person, bot="carol") == []
    assert _all(homes, box="junk", card="entry") == [] and _all(homes, box="strangers", bot="carol") == []
    assert _api(homes, "Two", "letters", 409, card="nobody") == {"error": "changed"}
    with homes.use("Two").engine.begin() as conn:  # A blocked person's letters are on no page until the block ends, as on his card.
        mail_people.block(conn, SCOPE, "li@acme.example", "Lee", mail._now())
    assert not [row for row in _all(homes) if row["who"]["kind"] == "person"] and _all(homes, card=person) == []
    _api(homes, "Two", "block", id="entry")  # From now on its letters are junk, under the same card.
    _letter(homes)
    assert _all(homes, card="entry") == []
    row, = _all(homes, box="junk", card="entry")
    assert (row["reason"], row["who"]["kind"], row["who"]["id"], row["who"]["name"]) == ("blocked", "friend", "entry", "Desk")


def test_narrowed_to_whoever_wrote_one_letter(homes, post):  # noqa: F811
    """A stranger has no card. What his letters count as the same address, and as the same key, stands in this list."""
    _mixed(homes, post)
    for address in ("Someone@else.example", "someone+shop@else.example", "other@else.example"):
        post(**{"from": address})
        homes.relay.advance(1)
    boxes = {box: _all(homes, box=box) for box in ("strangers", "junk")}
    for box, rows in boxes.items():
        for row in rows:
            letter = _opened(homes, row["id"], box, None, None)
            same = _all(homes, box=box, like=row["id"])
            assert row in same and [r for r in rows if r in same] == same
            assert len(same) - 1 == letter["more"]
    someone = next(r["id"] for r in boxes["strangers"] if r["who"]["address"] == "someone@else.example")
    assert [r["who"]["address"] for r in _all(homes, box="strangers", like=someone)] == ["someone+shop@else.example", "Someone@else.example", "someone@else.example"]
    assert _all(homes, box="strangers", like=someone, bot="nobody") == []
    assert _api(homes, "Two", "letters", box="strangers", like=someone)["of"] == "someone@else.example" and "of" not in _api(homes, "Two", "letters")
    for box, uid in (("all", someone), ("strangers", "nothing"), ("junk", "")):
        assert _api(homes, "Two", "letters", 409 if uid else 422, box=box, like=uid)["error"]
    # The letter it is narrowed by leaves the box: the others of the same address stay, and it still says whose they are.
    _contact(homes, "other@else.example")
    _api(homes, "Two", "block", id=someone)
    assert _api(homes, "Two", "letters", box="strangers", like=someone) == dict(letters=[], next=None, of="someone@else.example")
    assert len(_all(homes, box="junk", like=someone)) == 3
    _write(homes, refs.delete().where(refs.c.row_id == someone))
    assert _api(homes, "Two", "letters", 409, box="junk", like=someone) == dict(error="changed")
    assert _api(homes, "Two", "letters", 422, box="strangers", like=someone, card="x") == dict(error="invalid_request")


def test_a_blocked_strange_avibe_has_a_card_and_its_junk(homes):  # noqa: F811
    _open(homes)
    _send(homes)
    _pull(homes)
    row, = _all(homes, box="strangers")
    assert (row["who"]["kind"], row["who"]["id"], row["who"]["address"], row["reason"]) == ("stranger", None, "alice@one", "avibe")
    _api(homes, "Two", "block", id=row["id"])
    card = _api(homes, "Two")["blocked"][0]["id"]
    junk, = _all(homes, box="junk", card=card)
    assert (junk["id"], junk["who"]["id"], junk["reason"]) == (row["id"], card, "blocked") and _all(homes, card=card) == _all(homes) == []


@pytest.mark.parametrize("state", ["ended", "asked"])
def test_the_card_of_somebody_who_is_no_friend_is_gone_and_lends_no_name(homes, state):  # noqa: F811
    _start(homes)
    _letter(homes)
    friend, table = models.mail_friends, models.mail_letters
    _write(homes, friend.update().values(state=state), table.update().values(quiet="no_name"),
           work.insert().values(id="kept", backend_origin="", local_instance_id="", kind="quiet", slot=select(c.id).scalar_subquery(),
                                created_at="2026", due_at="2999", payload_json="{}"))
    for box in ("all", "junk"):
        assert _api(homes, "Two", "letters", 409, card="entry", box=box) == {"error": "changed"}
    row, = _all(homes, box="junk")
    assert (row["who"]["kind"], row["who"]["id"], row["who"]["name"], row["who"]["address"]) == ("stranger", None, None, "alice@one")


def test_pages_meet_without_a_gap_also_when_the_last_letter_shown_is_gone(homes, monkeypatch):  # noqa: F811
    _start(homes)
    for _ in range(7):  # The clock stands still for two of them, so the number decides.
        _letter(homes)
        homes.relay.advance(_ % 3)
    whole = [row["id"] for row in _all(homes)]
    monkeypatch.setattr(mail_list, "PAGE", 3)
    assert [row["id"] for row in _all(homes)] == whole and len(whole) == 7
    first = _api(homes, "Two", "letters")
    _write(homes, models.mail_letters.delete().where(c.id == first["letters"][-1]["id"]))
    assert [row["id"] for row in _all(homes, before=first["next"])] == whole[3:]
    monkeypatch.setattr(mail_list, "PAGE", 7)
    assert _api(homes, "Two", "letters")["next"] is None


def test_every_word_is_looked_for_where_the_row_and_the_letter_say_it(homes, post):  # noqa: F811
    _mixed(homes, post)
    whole = {row["id"]: row for row in _all(homes)}

    def found(q, **narrowed):
        rows = _all(homes, q=q, **narrowed)
        assert box_free or all(row["id"] in whole for row in rows)
        return {(row["who"]["address"], row["mine"]) for row in rows}

    box_free = False
    alice, li, someone = "alice@one", "li@acme.example", "someone@else.example"
    assert found("desk") == {(alice, False), (alice, True)}  # What he calls a friend, in either case.
    assert found("ALICE@one") == found("Desk") and found("carol") == {(alice, False)}
    assert found("second line") == {(alice, True)} and found("line nothere") == set()
    assert found("Lee") == {(li, False)} and found("Claimed") == {(someone, False)} and found("claimed someone") == {(someone, False)}
    assert found("%") == found("_") == set() and found("  ") == found("e")
    assert found("desk", card="entry", bot="bob") == {(alice, False), (alice, True)} and found("else", box="strangers") == {(someone, False)}
    box_free = True
    assert found("junk", box="junk") == {("junk@else.example", False)} and found("desk", box="junk") == set()


def _found_by_eye(row, letter, words):
    """What somebody finds who reads every row and every letter."""
    # The page has its own word for the main partner while nobody has named it.
    partner = "Vibey \u6b6a\u6bd4" if row["partner"] == dict(bot="main", name="main") else row["partner"]["name"] or ""
    said = [row["title"], letter["text"], row["who"]["address"], row["who"]["name"] or "", partner, *(file["name"] for file in letter.get("files") or ())]
    return all(any(word.lower() in text.lower() for text in said) for word in words)


@pytest.mark.parametrize("seed", range(6))
def test_a_search_finds_what_the_rows_say_and_nothing_else(homes, post, seed):  # noqa: F811
    """A name that a row does not show finds nothing: not one behind his own name for somebody, nor of a writer who only uses an address."""
    draw = random.Random(seed)
    _mixed(homes, post)
    _contact(homes, "nameless@else.example")
    for address, name, proof in (("li@acme.example", "Lee", "failed"), ("li@acme.example", "Lee", "no_rule"), ("nameless@else.example", "\u00c9lodie", "domain"),
                                 ("nameless@else.example", "\u00c9lodie", "failed"), ("else@third.example", "Desk", "domain"), ("qa@team.avibe.email.example", "Desk", "domain")):
        post(**{"from": address, "from_name": name, "proof": proof})
        homes.relay.advance(1)
    with homes.use("Two").engine.begin() as conn:
        people = conn.execute(select(work).filter_by(kind=mail_people.KIND)).all()
        assert len(people) == 2
        for row in people:
            data = json.loads(row.payload_json)
            data.update(nickname=draw.choice([None, "Bob from Acme", "\u041e\u0442\u0447\u0451\u0442"]), name=draw.choice([None, data.get("name")]))
            conn.execute(work.update().filter_by(id=row.id).values(payload_json=json.dumps(data)))
        conn.execute(models.mail_friends.update().values(nickname=draw.choice(["Desk", None]), display_name=draw.choice(["Alice", "\u00dcber uns", None])))
        for uid in conn.scalars(select(c.id)).all():
            values = dict(subject=draw.choice(["subject", "\u00c9t\u00e9 50%", "avibe_mail"]))
            if draw.random() < 0.2:
                values["stranger"] = draw.choice([None, "new_key"])
            conn.execute(models.mail_letters.update().where(c.id == uid).values(**values))
            if draw.random() < 0.5:  # To a name nobody has here, and to a partner that is gone.
                conn.execute(models.mail_letters.update().where(c.id == uid, c.route == "incoming", c.quiet.is_not(None)).values(to_bot="", quiet="no_name", to_addr="nobody@two.avibe.email"))
                conn.execute(models.mail_letters.update().where(c.id == uid, c.to_bot == "carol").values(to_bot="former"))
            if draw.random() < 0.2:
                conn.execute(models.mail_letters.update().where(c.id == uid, c.to_bot == "bob").values(to_bot="main"))
            if draw.random() < 0.3:  # Written with that Avibe when it was no friend. An ordinary mail has neither.
                conn.execute(refs.update().where(refs.c.row_id == uid, refs.c.peer_instance_id == "One").values(peer_instance_id="One#k"))
                conn.execute(models.mail_outbox.update().where(models.mail_outbox.c.row_id == uid).values(stranger=True))
    rows = [row for box in ("all", "junk") for row in _all(homes, box=box)]
    # What was let in of somebody without a card opens in its thread alone.
    letters = {row["id"]: next(letter for letter in _api(homes, "Two", "thread", id=row["id"])["letters"] if letter["id"] == row["id"]) if row["box"] == "letters" and row["who"]["kind"] == "address"
               else _opened(homes, row["id"], row["box"], row["who"]["id"] or row["id"], row["partner"]["bot"]) for row in rows}
    assert all(letters.values()) and len(rows) > 8
    texts = " ".join(" ".join((row["title"], letters[row["id"]]["text"][:60], row["who"]["address"], row["who"]["name"] or "", row["partner"]["name"] or "")) for row in rows).split()
    words = {*texts, *(word.upper() for word in texts), *(word.lower() for word in texts), "email", "avibe", "Alice", "Desk", "Lee", "Claimed", "\u00fcber", "\u00c9LODIE",
             "acme", "bob", "two", "main", "vibey", "\u6b6a\u6bd4", "nobody", "former", "Bob from", "\u043e\u0442\u0447\u0451\u0442", "\u041e\u0422\u0427\u0401\u0422", "%", "_", "'", '"', "\\", "e", "x" * 200}
    queries = [[word] for word in sorted(words)] + [draw.sample(sorted(words), 2) for _ in range(20)]
    for asked in queries:
        for box in ("all", "junk"):
            got = {row["id"] for row in _all(homes, box=box, q=" ".join(asked))}
            assert got == {row["id"] for row in _all(homes, box=box) if _found_by_eye(row, letters[row["id"]], " ".join(asked).split())}, (box, asked)


def test_a_row_that_holds_no_facts_breaks_no_search(homes, post):  # noqa: F811
    _mixed(homes, post)
    for broken in ('{"files": "none", "proof": "domain"}', '{"files": ["text", 1, null, {"name": 5}], "later": [], "proof": "domain"}'):
        with homes.use("Two").engine.begin() as conn:
            conn.execute(models.mail_letters.update().where(c.from_addr == "li@acme.example").values(outside=broken))
        from core.mail_list import _found, _names_shown, _saying, _sources
        with homes.use("Two").engine.connect() as conn:
            shown = _names_shown(conn, SCOPE, {})
            assert _found(conn, SCOPE, list(_sources(SCOPE, "all", None, None, True)), None, None, None, lambda at: [_saying(at, "nothere", shown)]) == []


def test_a_letter_is_found_by_the_name_of_a_file(homes, post):  # noqa: F811
    _mixed(homes, post)
    with homes.use("Two").engine.begin() as conn:
        for address, facts in (("li@acme.example", '$.files'), ("someone@else.example", '$.later')):
            uid = conn.scalar(select(c.id).where(c.from_addr == address))
            held = json.loads(conn.scalar(select(c.outside).where(c.id == uid)))
            files = [dict(name="\u5408\u540c 2027.pdf", type="application/pdf", size=9)]
            held.update(files=files if facts == "$.files" else [], **({} if facts == "$.files" else dict(later=dict(files=[dict(files[0], n=0)], until="2099", place="x", letter="y"))))
            conn.execute(models.mail_letters.update().where(c.id == uid).values(outside=json.dumps(held)))

    def found(q):
        return {row["who"]["address"] for row in _all(homes, q=q)}

    assert found("\u5408\u540c") == found("2027.PDF") == {"li@acme.example", "someone@else.example"} and found("Lee 2027") == {"li@acme.example"}
    assert found("application/pdf") == found("size") == set()  # Only what he sees of it.


def test_a_letter_that_has_left_avibe_bot_is_not_waiting_there(homes):  # noqa: F811
    _start(homes)
    _answer(homes, "hello")
    _write(homes, models.mail_outbox.update().values(accepted_at=(mail._now() - timedelta(days=14, seconds=1)).isoformat()))
    row, = _all(homes)
    assert (row["state"], row["reason"], row["uncertain"]) == ("failed", "expired", False)


def test_without_strangers_mail_the_rest_is_there(homes):  # noqa: F811
    _start(homes)
    _letter(homes)
    assert len(_all(homes)) == 1 and _all(homes, box="junk") == []
    assert _api(homes, "Two", "letters", box="strangers") == dict(available=False, reason="not_offered")
    _open(homes)
    assert _all(homes, box="strangers") == []


def test_a_page_reads_its_own_letters_only(homes, monkeypatch):  # noqa: F811
    _start(homes)
    for _ in range(4):
        _letter(homes)
        homes.relay.advance(1)
    engine, plans = homes.use("Two").engine, []

    def capture(conn, cursor, sql, args, *rest):
        if sql.startswith("SELECT") and "mail_letters" in sql:
            plans.append((sql, [r[3] for r in cursor.connection.execute("EXPLAIN QUERY PLAN " + sql, args)]))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        # As long as nearly all there is may be read, a few steps from the newest one on are the short way: one question.
        assert len(_api(homes, "Two", "letters")["letters"]) == 4
        (sql, plan), = [(sql, plan) for sql, plan in plans if " AS each" in sql.replace('"', "")]
        assert plan[0] == "SCAN each USING COVERING INDEX ix_mail_letters_date" and " LIMIT " in sql and not [step for step in plan[1:] if step.startswith("SCAN") or "TEMP" in step], plan
        plans.clear()
        monkeypatch.setattr(mail_list, "STEPS", 0)
        assert len(_api(homes, "Two", "letters")["letters"]) == 4
        for narrowed in (dict(), dict(bot="bob"), dict(card="entry"), dict(card="entry", bot="bob"), dict(box="junk")):
            _api(homes, "Two", "letters", **narrowed)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert sum("mail_letters.body" in sql for sql, _ in plans) == 6
    # One correspondent at a time, by date: what an earlier pairing or a removed friend left behind is not even looked at.
    walked = [plan for sql, plan in plans if " AS each" in sql.replace('"', "")]
    assert len(walked) == 5 and all(plan[0].startswith("SEARCH each USING COVERING INDEX ix_mail_letters_peer (peer_instance_id=?") for plan in walked), walked
    rows = [plan for sql, plan in plans if "mail_letters.body" in sql]
    assert all(any(step.startswith("SEARCH mail_letters USING INDEX sqlite_autoindex_mail_letters_1 (id=?)") for step in plan) for plan in rows), rows
    lasts = [step for sql, plan in plans if "json_each" in sql and "mail_letters.body" not in sql for step in plan if "mail_letters" in step]
    assert len(lasts) == 3 and all(step.startswith("SEARCH mail_letters USING COVERING INDEX ix_mail_letters_peer (peer_instance_id=?") for step in lasts), lasts
    wrong = [(sql, step) for sql, plan in plans for step in plan
             if step.startswith(("SCAN mail_letters", "SCAN each")) or plan in walked and "TEMP B-TREE" in step]
    assert not wrong, wrong


def test_many_correspondents_make_one_order_and_a_page_asks_few_of_them(homes, monkeypatch):  # noqa: F811
    _start(homes)
    _letter(homes)
    engine, draw, asked = homes.use("Two").engine, random.Random(3), []
    with engine.begin() as conn:
        a_friend, a_letter, a_ref = (dict(conn.execute(select(t)).mappings().first()) for t in (models.mail_friends, models.mail_letters, refs))
        conn.execute(refs.delete())
        conn.execute(models.mail_letters.delete())
        friends, rows, seals = [], [], []
        for f in range(60):
            peer = f"peer-{f}"
            friends.append(a_friend | dict(instance_id=peer, entry_id=f"e-{f}", label=peer, request=str(f), state="ended" if f % 10 == 9 else "friend"))
            for n in range(draw.randint(0, 6)):
                uid = f"{draw.randrange(10 ** 9):09}-{f}-{n}"
                # Many of them at the very same moment.
                date = f"2026-12-{draw.randint(1, 9):02}T00:00:00.000000+00:00"
                rows.append(a_letter | dict(id=uid, message_id=uid, thread_id=uid, peer_message_id=uid, peer_instance_id=peer, date=date))
                seals.append(a_ref | dict(row_id=uid, wire_id=uid, peer_instance_id=peer))
        for table, values in ((models.mail_friends, friends), (models.mail_letters, rows), (refs, seals)):
            conn.execute(table.insert(), values)
    want = [r["id"] for r in sorted(rows, key=lambda r: (r["date"], r["id"]), reverse=True) if int(r["peer_instance_id"][5:]) % 10 != 9]
    for size in (1, 4, 30, 400):
        monkeypatch.setattr(mail_list, "PAGE", size)
        assert [row["id"] for row in _all(homes)] == want
    monkeypatch.setattr(mail_list, "STEPS", 0)
    assert [row["id"] for row in _all(homes)] == want
    # Each at a moment of its own: only those who fill the page are asked, and the one that shows where it ends.
    with engine.begin() as conn:
        for n, uid in enumerate(want):
            conn.execute(models.mail_letters.update().where(c.id == uid).values(date=f"2026-11-01T00:00:00.{n:06}+00:00"))
    monkeypatch.setattr(mail_list, "PAGE", 4)
    event.listen(engine, "before_cursor_execute", lambda conn, cursor, sql, *rest: asked.append(sql) if " AS each" in sql.replace('"', "") else None)
    assert len(_api(homes, "Two", "letters")["letters"]) == 4 and 2 <= len(asked) <= 5
    # A partner who has little: those who only ever wrote with another one are not asked, however many they are.
    asked.clear()
    with engine.begin() as conn:
        conn.execute(models.mail_letters.update().where(c.id.in_((want[0], want[-1]))).values(to_bot="carol"))
    assert [row["id"] for row in _all(homes, bot="carol")] == [want[-1], want[0]] and len(asked) == 2


def test_only_who_manages_the_instance_in_his_own_browser(management_http, monkeypatch):  # noqa: F811
    path = "/api/mail/letters"
    for role, source in (("viewer", None), ("owner", "organization_group")):
        assert management_http(role, access_source=source)("GET", path).status_code == 403
    assert management_http("member")("GET", path).get_json().get("available") is not True  # Organization.
    client = ui_server.app.test_client()
    csrf_headers(client)
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_kind = "personal"
    config.save()
    stopped(get_cached_sqlite_engine(), "letters.preview")
    assert client.get(path).get_json() == dict(available=False, reason="not_offered")
    stopped(get_cached_sqlite_engine(), "letters.strangers", "letters.outside")
    for wrong in ("?id=entry", "?box=all&box=junk", "?session=ses_main", "?bot=main&session_id=x"):
        assert client.get(path + wrong).status_code == 403
    assert client.request("GET", path, headers={"X-Avibe-Session-Id": "ses_main"}).status_code == 403
    for wrong in ("?card=" + "x" * 257, "?q=" + "x" * 257, "?before=2026|" + "x" * 256, "?box=other", "?box=", "?card=", "?before=2026", "?before=|x", "?bot=%00"):
        assert client.get(path + wrong).status_code == 422, wrong
    response = client.get(path)
    assert response.get_json() == dict(letters=[], next=None) and response.headers["Cache-Control"] == "private, no-store"


def test_the_list_moves_nobodys_read_state(homes):  # noqa: F811
    _start(homes)
    _letter(homes)
    _all(homes)
    with homes.use("Two").engine.connect() as conn:
        assert list(conn.scalars(select(c.read_at))) == [None] and mail_quiet.KEEP
    _next(homes, "One")
