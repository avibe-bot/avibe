"""「邮件」: one list over everything the owner may open, and nothing else."""
import random
from datetime import timedelta

import pytest
from sqlalchemy import event, select

from config.v2_config import V2Config
from core import mail, mail_list, mail_names, mail_people, mail_quiet
from storage import models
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
        letter = _opened(homes, row["id"], row["box"], row["who"]["id"], row["partner"]["bot"])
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
            _opened(homes, row.id, "letters", card, bot) for card in cards if card)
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
            assert len(same) - 1 - [r["id"] for r in same].index(row["id"]) == letter["more"]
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


def test_a_page_reads_its_own_letters_only(homes):  # noqa: F811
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
        assert len(_api(homes, "Two", "letters")["letters"]) == 4
        for narrowed in (dict(), dict(bot="bob"), dict(card="entry"), dict(card="entry", bot="bob"), dict(box="junk")):
            _api(homes, "Two", "letters", **narrowed)
            wide = "card" not in narrowed and "box" not in narrowed
            assert not wide or not [step for sql, plan in plans if "each" in sql for step in plan if "TEMP B-TREE" in step], plans
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert sum("mail_letters.body" in sql for sql, _ in plans) == 6
    whole = [(sql, step) for sql, plan in plans for step in plan if step == "SCAN mail_letters"]
    assert not whole, whole


def test_only_the_direct_owner_in_his_own_browser(management_http, monkeypatch):  # noqa: F811
    path = "/api/mail/letters"
    for role, source in (("viewer", None), ("member", None), ("owner", "organization_group")):
        assert management_http(role, access_source=source)("GET", path).status_code == 403
    client = ui_server.app.test_client()
    csrf_headers(client)
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_kind = "personal"
    config.save()
    assert client.get(path).get_json() == dict(available=False, reason="not_offered")
    monkeypatch.setattr(mail_names, "LETTERS_RELEASED", True)
    for wrong in ("?id=entry", "?box=all&box=junk", "?session=ses_main", "?bot=main&session_id=x"):
        assert client.get(path + wrong).status_code == 403
    assert client.request("GET", path, headers={"X-Avibe-Session-Id": "ses_main"}).status_code == 403
    for wrong in ("?card=" + "x" * 257, "?before=2026|" + "x" * 256, "?box=other", "?box=", "?card=", "?before=2026", "?before=|x", "?bot=%00"):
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
