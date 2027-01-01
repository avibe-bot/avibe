"""The owner reads what a friend and a partner wrote to each other. Read only, for him alone."""
from datetime import timedelta

import pytest
from sqlalchemy import event

from config.v2_config import V2Config
from core import mail, mail_names
from core.mail import Address
from core.mail_exchange import Outcome
from storage import models
from storage.db import get_cached_sqlite_engine
from tests.mail_relay_double import stopped
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.test_mail import _read_letters, _unread
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friend_settings import _api
from tests.test_mail_friends import _next
from tests.test_mail_quiet import _letter, _start
from tests.ui_server_test_helpers import csrf_headers
from vibe import ui_server

READ = "/api/mail/friends/read"


def _answer(homes, text):
    sent = homes.use("Two").send("ses_bob", Address("alice", "one"), "", text)
    assert sent.outcome == Outcome.ACCEPTED
    return sent


def _walk(homes, **query):
    """From the newest to the oldest, as the page does it."""
    seen, at = [], {}
    while True:
        letter = _api(homes, "Two", "read", id="entry", bot="bob", **query, **at)
        seen.append(letter)
        if not letter["older"]:
            return seen
        at = dict(at=letter["older"])


def test_both_directions_in_one_line_without_touching_what_the_partner_has_read(homes):
    book = _start(homes)
    _letter(homes)
    homes.relay.advance(1)  # The clock of these tests stands still. Two letters of one moment have no order.
    _answer(homes, "an answer\nhttps://example.com")
    _next(homes, "One")
    homes.relay.advance(1)
    last = _letter(homes)
    _letter(homes, "carol")  # Another partner's letters are not in this line.
    unread = _unread(book.store, "bob")
    card, = _api(homes, "Two")["friends"]

    newest, answer, first = _walk(homes)
    assert newest["id"] == last.id and [x["more"] for x in (newest, answer, first)] == [2, 1, 0]
    assert next(w["letters"] for w in card["with"] if w["bot"] == "bob") == 3
    assert [x["mine"] for x in (newest, answer, first)] == [False, True, False]
    assert first["address"] == first["friend"]["address"] == "alice@one" and first["text"] == "private message"
    assert first["subject"] == "subject" and first["friend"]["name"] == "Desk" and first["partner"]["bot"] == "bob"
    assert first["state"] is None and not first["uncertain"]
    assert answer["address"] == "bob@two" and answer["friend"]["address"] == "alice@one"
    assert answer["text"] == "an answer\nhttps://example.com"
    assert _unread(book.store, "bob") == unread == 2


def test_the_state_of_an_own_letter_is_what_is_known_now(homes):
    _start(homes)
    sent = _answer(homes, "hello")

    def state():
        letter = _api(homes, "Two", "read", id="entry", bot="bob")
        return letter["state"], letter["reason"], letter["uncertain"]

    assert state() == ("accepted", None, False)
    _next(homes, "One")
    _next(homes, "Two")
    assert state() == ("taken", None, False)
    o = models.mail_outbox
    for values, expected in [(dict(state="waiting", attempted_at="2026-12-26T00:00:00+00:00"), ("waiting", None, True)),
                             (dict(state="failed", reason="refused"), ("failed", "refused", False))]:
        with homes.use("Two").engine.begin() as conn:
            conn.execute(o.update().where(o.c.letter_id == sent.letter_id).values(**values))
        assert state() == expected


def test_a_letter_that_avibe_bot_no_longer_keeps_is_not_waiting_there(homes):
    _start(homes)
    sent = _answer(homes, "hello")
    o = models.mail_outbox
    for age, expected in [(timedelta(days=13), ("accepted", None)), (timedelta(days=14, seconds=1), ("failed", "expired"))]:
        with homes.use("Two").engine.begin() as conn:
            conn.execute(o.update().where(o.c.letter_id == sent.letter_id).values(accepted_at=(mail._now() - age).isoformat()))
        letter = _api(homes, "Two", "read", id="entry", bot="bob")
        assert (letter["state"], letter["reason"]) == expected


@pytest.mark.parametrize("kept", ["earlier pairing", "other server", "quiet"])
def test_letters_from_before_this_pairing_and_quiet_ones_are_neither_counted_nor_shown(homes, kept):
    book = _start(homes)
    old = _letter(homes)
    _answer(homes, "an old answer")
    _next(homes, "One")
    refs, o, c = models.mail_peer_refs, models.mail_outbox, models.mail_letters
    with book.store.engine.begin() as conn:
        if kept == "earlier pairing":  # What binding_reset leaves of a letter.
            conn.execute(refs.delete())
            conn.execute(o.update().values(backend_origin=None, local_instance_id=None))
        elif kept == "other server":
            for table in (refs, o):
                conn.execute(table.update().values(backend_origin="https://other.test"))
        else:
            conn.execute(c.update().values(quiet="blocked"))
    assert _api(homes, "Two")["friends"][0]["with"] == []
    for at in ({}, dict(at=old.id)):
        assert _api(homes, "Two", "read", 409, id="entry", bot="bob", **at) == {"error": "changed"}
    new = _letter(homes)
    letter = _api(homes, "Two", "read", id="entry", bot="bob")
    assert (letter["id"], letter["older"], letter["more"]) == (new.id, None, 0)
    assert [w["letters"] for w in _api(homes, "Two")["friends"][0]["with"]] == [1]


def test_only_letters_of_this_friend_and_partner_open(homes):
    book = _start(homes)
    letter = _letter(homes)
    ask = dict(id="entry", bot="bob")
    for wrong in (dict(ask, at="missing"), dict(ask, bot="carol", at=letter.id), dict(ask, bot="carol"), dict(ask, id="missing")):
        assert _api(homes, "Two", "read", 409, **wrong) == {"error": "changed"}
    # A letter between the same two partners, but with somebody else's Avibe.
    with book.store.engine.begin() as conn:
        conn.execute(models.mail_letters.update().values(peer_instance_id="Third"))
    assert _api(homes, "Two", "read", 409, **ask, at=letter.id) == {"error": "changed"}
    with book.store.engine.begin() as conn:
        conn.execute(models.mail_letters.update().values(peer_instance_id="One"))
    assert _api(homes, "Two", "read", **ask)["id"] == letter.id
    _api(homes, "Two", "block", id="entry")  # Its letters are quiet ones from now on, on their own page.
    assert _api(homes, "Two", "read", 409, **ask) == {"error": "changed"}


def test_the_read_uses_one_index_per_direction_and_loads_one_body(homes):
    _start(homes)
    for _ in range(3):
        _letter(homes)
    engine, plans = homes.use("Two").engine, []

    def capture(conn, cursor, sql, args, *rest):
        if sql.startswith("SELECT") and "mail_letters" in sql:
            plans.append((sql, [r[3] for r in cursor.connection.execute("EXPLAIN QUERY PLAN " + sql, args)]))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert _api(homes, "Two", "read", id="entry", bot="bob")["more"] == 2
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert sum("mail_letters.body" in sql for sql, _ in plans) == 1
    assert not any("SCAN mail_letters" in step or "TEMP B-TREE" in step for _, plan in plans for step in plan), plans


def test_only_who_manages_the_instance_in_his_own_browser(management_http, monkeypatch):
    query = "?id=entry&bot=main"
    for role, source in (("viewer", None), ("owner", "organization_group")):
        assert management_http(role, access_source=source)("GET", READ + query).status_code == 403
    assert management_http("member")("GET", READ + query).get_json().get("available") is not True  # Organization.
    client = ui_server.app.test_client()
    csrf_headers(client)
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_kind = "personal"
    config.save()
    stopped(get_cached_sqlite_engine(), "letters.preview")
    assert client.get(READ + query).get_json() == dict(available=False, reason="not_offered")
    stopped(get_cached_sqlite_engine())
    for wrong in ("", "?id=entry", "?bot=main", query + "&at=a&at=b", query + "&session=ses_main", query + "&id=other"):
        assert client.get(READ + wrong).status_code == 403
    assert client.request("GET", READ + query, headers={"X-Avibe-Session-Id": "ses_main"}).status_code == 403
    assert client.get("/api/mail/friends/count?bot=main").status_code == 403
    response = client.get(READ + query)
    assert response.status_code == 409 and response.headers["Cache-Control"] == "private, no-store"
