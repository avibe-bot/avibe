"""「邮件」 by threads: what the list of letters shows, put together by matters, and nothing more or less."""
import random

import pytest
from sqlalchemy import event, select

from config.v2_config import V2Config
from core import mail, mail_list, mail_names, mail_pages, mail_quiet
from core.mail import Address
from storage import models
from tests.test_mail import _read_letters
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friend_settings import _api
from tests.test_mail_list import SCOPE, _all, _mixed, _write, c, refs, work
from tests.test_mail_outside import _contact, _last, post as post
from tests.test_mail_quiet import _letter, _start
from tests.test_mail_sending import LI, out as out
from tests.test_mail_strangers import _rows, shell as shell
from tests.test_mail_threads import WU, come as come
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import ui_server


def _threads(homes, **query):  # noqa: F811
    rows, before = [], None
    while True:
        page = _api(homes, "Two", "threads", **query, **(dict(before=before) if before else {}))
        assert len(page["threads"]) <= mail_pages.PAGE
        rows += page["threads"]
        if not (before := page["more"]):
            assert len({row["id"] for row in rows}) == len(rows), "One stands there twice"
            return rows


def _open(homes, uid, **query):  # noqa: F811
    return _api(homes, "Two", "thread", id=uid, **query)


def _check(homes):  # noqa: F811
    """Every letter of the list stands in one thread, in the box where the list has it, and an open thread has no other letters."""
    seen = {}
    for box in ("all", "junk"):
        listed = {row["id"]: row for row in _all(homes, box=box)}
        for row in _threads(homes, box=box):
            thread = _open(homes, row["id"])
            assert {key: thread[key] for key in row} == row
            ids = [letter["id"] for letter in thread["letters"]]
            assert len(ids) == row["count"] and thread["earlier"] is None and not seen.keys() & set(ids)
            assert [letter["at"] for letter in thread["letters"]] == sorted(letter["at"] for letter in thread["letters"])
            assert ids[-1] == row["newest"]["id"] and ids[0] == row["id"] and (row["box"] == "junk") == (box == "junk")
            for letter in thread["letters"]:
                there = listed[letter["id"]]
                assert (letter["mine"], letter["who"]["address"]) == (there["mine"], there["who"]["address"]) and there["first"] in " ".join(letter["text"].split())
                assert letter["who"] in row["people"] or letter["who"]["address"].lower() in [who["address"].lower() for who in row["people"]]
                seen[letter["id"]] = row
        assert listed.keys() == {uid for uid, row in seen.items() if (row["box"] == "junk") == (box == "junk")}
    assert {row["id"] for row in _threads(homes, box="strangers")} == {row["id"] for row in seen.values() if row["box"] == "strangers"}
    return seen


def test_whatever_the_list_has_stands_in_one_thread(homes, post, monkeypatch):  # noqa: F811
    _mixed(homes, post)
    assert len(_check(homes)) == 7
    monkeypatch.setattr(mail_pages, "PAGE", 2)
    draw, table, friend = random.Random(11), models.mail_letters, models.mail_friends
    with homes.use("Two").engine.connect() as conn:
        ids = list(conn.scalars(select(c.id)))
        threads = list(conn.scalars(select(c.thread_id)))
    for _ in range(40):
        uid = draw.choice(ids)
        _write(homes, *draw.choice([
            [table.update().where(c.id == uid).values(thread_id=draw.choice(threads))],
            [table.update().where(c.id == uid).values(quiet=draw.choice([None, None, "blocked", "junk"]))],
            [table.update().where(c.id == uid).values(stranger=draw.choice([None, None, "avibe", "outside"]))],
            [friend.update().values(state=draw.choice(["friend", "stopped", "asked", "ended"]))],
            [friend.update().values(blocked_at=draw.choice([None, None, "2026-12-26T00:00:00+00:00"]))],
            [refs.update().where(refs.c.row_id == uid).values(backend_origin=draw.choice([SCOPE["backend_origin"]] * 3 + ["https://other.test"]))],
        ]))
        _check(homes)


def test_a_matter_is_one_row_with_the_letters_of_both(out, come):
    out.send("First of all.", subject="The offer")
    ours, = _rows(out.homes, "Two", "outgoing")
    out.relay.advance(60)
    come(1, ours.peer_message_id)
    come(2, subject="Something else")
    other, row = _threads(out.homes)
    assert (row["subject"], row["count"], row["box"], row["partner"]["bot"], row["newest"]["mine"]) == ("The offer", 2, "all", "bob", False)
    assert [(who["kind"], who["name"], who["address"], who["proven"]) for who in row["people"]] == [("person", "Lee", "Li@acme.example", True)]
    assert other["subject"] == "Something else" and other["count"] == 1
    letters = _open(out.homes, _last(out.homes).id)["letters"]
    assert len(letters) == 1
    first, answer = _open(out.homes, row["id"])["letters"]
    assert (first["mine"], first["text"], first["state"]) == (True, "First of all.", "sent") and "state" not in answer and not answer["mine"]
    _check(out.homes)


def test_somebody_else_in_it_stands_beside_him(homes, come):  # noqa: F811
    _contact(homes, LI), _contact(homes, WU)
    come(1), come(2, "<1@m.example>", sender=WU), come(3, "<2@m.example>")
    row, = _threads(homes)
    assert [who["address"] for who in row["people"]] == [LI, WU] and row["count"] == 3
    assert [letter["who"]["address"] for letter in _open(homes, row["id"])["letters"]] == [LI, WU, LI]


def test_what_he_has_not_seen_is_new_until_he_opens_it(homes, come):  # noqa: F811
    come(1)
    first = _last(homes).id
    assert [row["unread"] for row in _threads(homes)] == [True]
    assert _api(homes, "Two", "seen", id=first) == dict(ok=True) and [row["unread"] for row in _threads(homes)] == [False]
    come(2, "<1@m.example>")
    assert _threads(homes)[0]["unread"] and _api(homes, "Two", "seen", id=first) and _threads(homes)[0]["unread"]  # Seen up to the first alone.
    _api(homes, "Two", "seen", id=_last(homes).id), _api(homes, "Two", "seen", id=first)
    assert not _threads(homes)[0]["unread"]  # It never goes back.
    with homes.use("Two").engine.connect() as conn:
        assert set(conn.scalars(select(c.read_at))) == {None}  # What the partner has read is another matter.


def test_what_came_before_there_were_threads_is_not_new(homes, come):  # noqa: F811
    come(1)
    _write(homes, models.state_meta.insert().values(key=mail_pages.SINCE, value_json=f'"{homes.relay.now.isoformat()}"', updated_at="t"))
    assert not _threads(homes)[0]["unread"]
    come(2, "<1@m.example>")
    assert _threads(homes)[0]["unread"]


def test_our_own_letter_is_never_new_to_him(out):
    out.send()
    assert [row["unread"] for row in _threads(out.homes)] == [False]


def test_a_strangers_thread_says_its_day_until_our_partner_writes_in_it(out, come):
    come(1, sender=WU)
    row, = _threads(out.homes, box="strangers")
    assert (row["box"], row["reason"], row["deleteOn"][:10]) == ("strangers", "outside", (out.relay.now + mail_quiet.KEEP).date().isoformat()) and _open(out.homes, row["id"])["blockable"]
    _contact(out.homes, WU)
    out.shell("Two", "inbox", "read")
    with out.homes.use("Two").engine.connect() as conn:
        number = conn.scalar(select(models.mail_numbers.c.number).filter_by(row_id=row["id"]))
    assert out.send(to=f"{WU}/{number}", subject=None)[0] == 0
    _write(out.homes, work.delete().where(work.c.kind == "outside", work.c.slot == WU))
    row, = _threads(out.homes, box="strangers")
    assert (row["count"], row["deleteOn"], row["newest"]["mine"], row["newest"]["state"]) == (2, None, True, "sent")
    assert row["id"] in {there["id"] for there in _threads(out.homes)}


def test_an_avibe_gets_into_no_thread_by_naming_it(homes, come, post):  # noqa: F811
    _start(homes)
    come(1)
    thread = _last(homes).thread_id
    _letter(homes)
    friends = _last(homes).id
    _write(homes, models.mail_letters.update().where(c.id == friends).values(thread_id=thread))
    assert len(_threads(homes)) == 2 and {len(_open(homes, row["id"])["letters"]) for row in _threads(homes)} == {1}


def test_junk_never_stands_among_other_letters(homes, come):  # noqa: F811
    come(1), come(2, "<1@m.example>")
    junk = _last(homes).id
    _write(homes, models.mail_letters.update().where(c.id == junk).values(quiet="junk"))
    row, = _threads(homes)
    assert row["count"] == 1 and junk != row["id"] and [r["id"] for r in _threads(homes, box="junk")] == [junk]
    assert [letter["id"] for letter in _open(homes, junk)["letters"]] == [junk] and not _threads(homes, box="junk")[0]["unread"]


def test_pages_have_each_once_also_when_a_long_one_lies_across_them(homes, come, monkeypatch):  # noqa: F811
    _contact(homes, LI)
    monkeypatch.setattr(mail_pages, "PAGE", 3)
    for n in range(1, 41):
        come(n, *(["<1@m.example>"] if n % 4 else []), subject=f"Matter {n if n % 4 == 0 else 1}")
    rows = _threads(homes)
    assert len(rows) == 11 and rows[1]["count"] == 30 and [row["newest"]["at"] for row in rows] == sorted((row["newest"]["at"] for row in rows), reverse=True)
    monkeypatch.setattr(mail_pages, "SHOWN", 8)
    thread, ids = _open(homes, rows[1]["id"]), []
    while thread:
        ids[:0] = [letter["id"] for letter in thread["letters"]]
        thread = thread["earlier"] and _open(homes, rows[1]["id"], before=thread["earlier"])
    assert len(ids) == len(set(ids)) == 30 and ids == sorted(ids)


def test_search_finds_the_thread_by_any_of_its_letters(homes, come, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mail_pages, "PAGE", 2)
    for n in range(1, 7):
        come(n, subject=f"Matter {n % 3}")
        _write(homes, models.mail_letters.update().where(c.id == _last(homes).id).values(body="with a needle" if n in (1, 2) else "nothing"))
    rows = _threads(homes, q="NEEDLE")
    assert {row["subject"] for row in rows} == {"Matter 1", "Matter 2"} and [row["count"] for row in rows] == [2, 2]
    assert not _threads(homes, q="needles")


def test_under_a_card_stands_what_went_both_ways(out, come):
    _contact(out.homes, WU)
    out.send(), out.send(to=WU), come(1, sender=WU)
    with out.homes.use("Two").engine.connect() as conn:
        cards = dict(conn.execute(select(work.c.slot, work.c.id).filter_by(kind="outside")).all())
    assert [sum(row["count"] for row in _threads(out.homes, card=cards[who])) for who in (LI, WU)] == [1, 2]
    assert len(_threads(out.homes, bot="bob")) == 3 and not _threads(out.homes, bot="carol")


STATES = {"day_full": "day_full", "stopped": "stopped", "no_such_address": "no_such_address", "complained": "complained", "taken_back": "taken_back", "not_confirmed": "uncertain",
          "unknown": "uncertain", "not_out": "not_sent", "contact_blocked": "not_sent", "failed": "not_sent", "a word of tomorrow": "not_sent"}


@pytest.mark.parametrize("reason", STATES)
def test_how_far_ours_is(out, reason):
    out.send(go=False)
    assert _threads(out.homes)[0]["newest"]["state"] == "sending"
    _write(out.homes, models.mail_outbox.update().values(state="failed", reason=reason))
    assert _threads(out.homes)[0]["newest"]["state"] == STATES[reason]


def test_what_he_wrote_to_somebody_he_has_blocked_goes_with_the_block(out):
    from core import mail_friends

    out.send()
    with out.homes.use("Two").engine.begin() as conn:
        mail_friends._put(conn, SCOPE, "blocked", LI, dict(label="acme.example", address="li", name=None), mail._now())
    assert not _threads(out.homes)


def test_the_files_of_ours_open_too(out, tmp_path):
    (tmp_path / "报价.pdf").write_bytes(b"%PDF made up")
    out.send("Here it is.", "--file", str(tmp_path / "报价.pdf"))
    row, = _threads(out.homes)
    file, = _open(out.homes, row["id"])["letters"][0]["files"]
    assert row["files"] and (file["name"], file["size"]) == ("报价.pdf", 12)
    with open(_api(out.homes, "Two", "file", id=file["id"])["path"], "rb") as there:
        assert there.read() == b"%PDF made up"


def test_letters_between_avibes_keep_what_their_page_told(homes):  # noqa: F811
    _start(homes)
    _letter(homes)
    came, = _read_letters(homes.store("Two").store, "bob")
    homes.relay.advance(5)
    homes.use("Two").send("ses_bob", Address("alice", "one"), "", "the answer", reply_to=came.id)
    row, = _threads(homes)
    asked, answer = _open(homes, row["id"])["letters"]
    assert (asked["mine"], answer["mine"]) == (False, True) and answer["delivery"].keys() == {"state", "reason", "uncertain"} and row["people"][0]["kind"] == "friend"


def test_a_page_costs_the_same_however_long_the_threads_are(homes, come):  # noqa: F811
    _contact(homes, LI)
    engine, asked = homes.use("Two").engine, []
    for n in range(1, 6):
        come(n, subject=f"Matter {n}")
    event.listen(engine, "before_cursor_execute", lambda conn, cur, sql, params, *rest: asked.append(sql))
    _threads(homes)
    few = len(asked)
    for n in range(6, 40):
        come(n, f"<{n % 5 + 1}@m.example>")
    asked.clear()
    assert len(_threads(homes)) == 5 and len(asked) <= few + 4
    assert all("body" not in sql or "substr" in sql for sql in asked if "mail_letters" in sql and sql.startswith("SELECT"))


def test_what_is_gone_says_so(homes, come):  # noqa: F811
    come(1)
    for action, data in (("thread", dict(id="nobody")), ("seen", dict(id="nobody"))):
        with pytest.raises(AssertionError):
            _api(homes, "Two", action, **data)


def test_only_the_direct_owner_in_his_own_browser(management_http, monkeypatch):  # noqa: F811
    path = "/api/mail/threads"
    for role, source in (("viewer", None), ("member", None), ("owner", "organization_group")):
        for wrong in (path, path + "/thread?id=x"):
            assert management_http(role, access_source=source)("GET", wrong).status_code == 403
    client = ui_server.app.test_client()
    csrf_headers(client)
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_kind = "personal"
    config.save()
    assert client.get(path).get_json() == dict(available=False, reason="not_offered")
    monkeypatch.setattr(mail_names, "LETTERS_RELEASED", True)
    for wrong in ("?id=entry", "?box=all&box=junk", "/thread", "/thread?id=x&session=y"):
        assert client.get(path + wrong).status_code == 403, wrong
    for wrong in ("?card=" + "x" * 257, "?box=other", "?box=", "?before=2026", "?bot=%00", "/thread?id="):
        assert client.get(path + wrong).status_code == 422, wrong
    assert client.get(path).get_json() == dict(threads=[], more=None, tabs=dict(strangers=False)) and mail_list.PAGE == mail_pages.PAGE
    assert client.get(path + "/thread?id=x").status_code == 409 and client.post(path + "/seen", json=dict(id="x"), headers=csrf_headers(client)).status_code == 409


def test_the_table_is_what_the_migration_makes_and_it_marks_the_day(tmp_path):
    import json

    from storage import migrations
    from storage.db import create_sqlite_engine

    migrations.run_migrations(tmp_path / "a.sqlite")
    with create_sqlite_engine(tmp_path / "a.sqlite").connect() as conn:
        assert conn.exec_driver_sql("SELECT name FROM pragma_table_info('mail_seen')").scalars().all() == [column.name for column in models.mail_seen.columns]
        assert json.loads(conn.scalar(select(models.state_meta.c.value_json).filter_by(key=mail_pages.SINCE))) > "2026-12-28"


def test_all_of_one_stranger_by_one_of_his_letters(homes, come):  # noqa: F811
    come(1, sender=WU, subject="One"), come(2, sender=LI), come(3, sender=WU, subject="Two")
    page = _api(homes, "Two", "threads", box="strangers", like=_last(homes).id)
    assert [row["subject"] for row in page["threads"]] == ["Two", "One"] and page["of"] == WU
    assert {row["partner"]["address"] for row in page["threads"]} == {"bob@two"}
