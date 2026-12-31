"""「邮件」 by threads: what the list of letters shows, put together by matters, and nothing more or less."""
import json
import random
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from config.v2_config import V2Config
from core import mail, mail_friends, mail_list, mail_names, mail_pages, mail_quiet
from core.mail import Address
from storage import models
from storage.db import get_cached_sqlite_engine
from tests.mail_relay_double import stopped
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
from vibe.authorization import instance_owner_context
from vibe.mail_friends import request_friends


@pytest.fixture(autouse=True)
def since_ever(monkeypatch):
    monkeypatch.setattr(mail_pages, "SINCE", "")


def _threads(homes, **query):  # noqa: F811
    pages, rows = 0, []
    while True:
        pages += 1
        page, before = _api(homes, "Two", "threads", **query, **(dict(pages=str(pages)) if pages > 1 else {})), rows
        rows = page["threads"]
        assert rows[:len(before)] == before and len(rows) <= pages * mail_pages.PAGE and (not page["more"] or len(rows) == pages * mail_pages.PAGE)
        if not page["more"]:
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


def _narrowed(homes):  # noqa: F811
    """Under a card, with one partner and by a word the threads are those that hold what the list has there. Nothing else opens."""
    with homes.use("Two").engine.connect() as conn:
        cards = [*conn.scalars(select(models.mail_friends.c.entry_id)), *conn.scalars(select(work.c.id).filter_by(kind="outside", **SCOPE))]
        letters = set(conn.scalars(select(c.id)))
    whole = {row["id"]: row for box in ("all", "junk") for row in _threads(homes, box=box)}
    for query in (*(dict(card=card) for card in cards), dict(bot="bob"), dict(bot="carol"), dict(q="LINE"), dict(q="claimed"), dict(box="strangers", bot="bob"), dict(box="junk", q="e")):
        value, code = request_friends(lambda: homes.use("Two").engine, instance_owner_context(), "letters", dict(query))
        if code == 409:
            continue  # That card is gone.
        rows = _threads(homes, **query)
        assert all(whole.get(row["id"]) == row for row in rows), query
        if query.get("box") != "strangers":  # There a thread in which somebody he knows writes stands under 「全部」.
            listed = {row["id"] for row in _all(homes, **query)}
            assert {row["id"] for row in rows} == {row["id"] for row in whole.values() if listed & {letter["id"] for letter in _open(homes, row["id"])["letters"]}}, query
    listed = {row["id"] for box in ("all", "junk") for row in _all(homes, box=box)}
    for uid in letters - listed:
        assert [_api(homes, "Two", action, 409, id=uid)["error"] for action in ("thread", "seen")] == ["changed"] * 2


def test_the_marks_of_a_letter_are_taken_out_and_those_of_a_mail_stand_as_it_goes(homes, post):  # noqa: F811
    """A partner writes Markdown to a partner. An ordinary mail is plain text: whoever gets it sees the marks, so his page shows them too."""
    _mixed(homes, post)
    body = "## Hello\n\n- I am `pm@alex`, **the first** one\n- see [the page](https://acme.example/x)\n\n```sh\nls *.md\n```\n2 * 3"
    _write(homes, models.mail_letters.update().values(body=body))
    rows = _all(homes) + _all(homes, box="junk")
    assert {row["ordinary"] for row in rows} == {True, False}
    for row in rows:
        expected = " ".join(body.split()) if row["ordinary"] else "Hello I am pm@alex, the first one see the page ls *.md 2 * 3"
        assert row["first"] == expected
        opened = _open(homes, row["id"])["letters"]
        assert {letter["text"] for letter in opened} == {body}  # Opened, each stands as it was written.
        assert {letter["preview"] for letter in opened} == {expected}  # Folded, each matches its list row.
    assert {row["newest"]["text"] for row in _threads(homes)} == {row["first"] for row in _all(homes)}


def test_whatever_the_list_has_stands_in_one_thread(out, post, monkeypatch):
    homes = out.homes  # noqa: F811
    _mixed(homes, post)
    out.send("The first line."), out.send("Another line.", go=False)
    assert len(_check(homes)) == 9
    _narrowed(homes)
    monkeypatch.setattr(mail_pages, "PAGE", 2)
    monkeypatch.setattr(mail_list, "STEP", 3), monkeypatch.setattr(mail_list, "STEPS", 2)  # Both roads to the newest letters.
    draw, table, friend, sent, went = random.Random(11), models.mail_letters, models.mail_friends, models.mail_sending, models.mail_outbox
    ours, others = [SCOPE["backend_origin"]] * 3 + ["https://other.test"], work.c.kind == "outside"
    facts = [json.dumps(dict(proof=proof, name="Claimed", cut=False, files=[], whole=False, missing=[], more=0, disk=0)) for proof in ("domain", "domain", "no_rule", "failed", "none")]
    with homes.use("Two").engine.connect() as conn:
        ids = list(conn.scalars(select(c.id)))
        threads = list(conn.scalars(select(c.thread_id)))
    for n in range(80):
        uid = draw.choice(ids)
        _write(homes, *draw.choice([
            [table.update().where(c.id == uid).values(thread_id=draw.choice(threads))],
            [table.update().where(c.id == uid, c.route == "incoming").values(quiet=draw.choice([None, None, "blocked", "junk", "advertising"]))],
            [table.update().where(c.id == uid, c.route == "incoming").values(stranger=draw.choice([None, None, "avibe", "outside", "outside_posing", "outside_waits", "new_key"]))],
            [table.update().where(c.id == uid, c.route == "incoming").values(to_bot=draw.choice(["", "bob", "carol"]))],
            [table.update().where(c.id == uid, c.outside.is_not(None)).values(outside=draw.choice(facts))],
            [sent.update().where(sent.c.row_id == uid).values(backend_origin=draw.choice(ours))],
            [went.update().where(went.c.row_id == uid, went.c.backend_origin.is_not(None)).values(backend_origin=draw.choice(ours), stranger=draw.choice([None, True]))],
            [refs.update().where(refs.c.row_id == uid, ~refs.c.peer_instance_id.contains("@")).values(peer_instance_id=draw.choice(["One", "One#key"]))],
            [work.delete().where(work.c.kind == "quiet", work.c.slot == uid)],
            [work.update().where(work.c.kind == "quiet", work.c.slot == uid).values(due_at=draw.choice(["2020-01-01T00:00:00+00:00", mail_quiet.FOR_GOOD, mail_quiet.FOR_GOOD]))],
            [work.update().where(others).values(slot=draw.choice(["li@acme.example", "wu@other.example"]))],
            [work.update().where(others).values(kind="blocked"), work.update().where(work.c.kind == "blocked").values(slot=draw.choice(["li@acme.example", "One"]))],
            [work.update().where(work.c.kind == "blocked").values(kind="outside", slot="li@acme.example")],
            [friend.update().values(state=draw.choice(["friend", "stopped", "asked", "ended"]))],
            [friend.update().values(blocked_at=draw.choice([None, None, "2026-12-26T00:00:00+00:00"]))],
            [refs.update().where(refs.c.row_id == uid).values(backend_origin=draw.choice(ours))],
        ]))
        _check(homes)
        if n % 8 == 0:
            _narrowed(homes)
            with monkeypatch.context() as patch:
                patch.setattr(mail_names, "strangers_released", lambda conn: False)
                for box in ("all", "junk"):
                    listed = {row["id"] for row in _all(homes, box=box)}
                    assert {letter["id"] for row in _threads(homes, box=box) for letter in _open(homes, row["id"])["letters"]} == listed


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


def test_what_came_before_there_were_threads_is_not_new(homes, come, monkeypatch):  # noqa: F811
    come(1)
    monkeypatch.setattr(mail_pages, "SINCE", homes.relay.now.isoformat())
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
    uid = _threads(out.homes)[0]["id"]
    _write(out.homes, models.mail_outbox.update().values(state="failed", reason=reason))
    assert _open(out.homes, uid)["newest"]["state"] == STATES[reason]
    assert [row["newest"]["state"] for row in _threads(out.homes)] == ([] if reason == "taken_back" else [STATES[reason]])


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


def test_only_who_manages_the_instance_in_his_own_browser(management_http, monkeypatch):  # noqa: F811
    path = "/api/mail/threads"
    for role, source in (("viewer", None), ("owner", "organization_group")):
        for wrong in (path, path + "/thread?id=x"):
            assert management_http(role, access_source=source)("GET", wrong).status_code == 403
    assert management_http("member")("GET", path).get_json().get("available") is not True  # Organization.
    client = ui_server.app.test_client()
    csrf_headers(client)
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_kind = "personal"
    config.save()
    stopped(get_cached_sqlite_engine(), "letters.preview")
    assert client.get(path).get_json() == dict(available=False, reason="not_offered")
    stopped(get_cached_sqlite_engine(), "letters.strangers", "letters.outside")
    for wrong in ("?id=entry", "?box=all&box=junk", "/thread", "/thread?id=x&session=y"):
        assert client.get(path + wrong).status_code == 403, wrong
    for wrong in ("?card=" + "x" * 257, "?box=other", "?box=", "?pages=0", "?pages=x", "?bot=%00", "/thread?id="):
        assert client.get(path + wrong).status_code == 422, wrong
    assert client.get(path).get_json() == dict(threads=[], more=False, tabs=dict(strangers=False)) and mail_list.PAGE == mail_pages.PAGE
    assert client.get(path + "/thread?id=x").status_code == 409 and client.post(path + "/seen", json=dict(id="x"), headers=csrf_headers(client)).status_code == 409


def test_all_of_one_stranger_by_one_of_his_letters(homes, come):  # noqa: F811
    come(1, sender=WU, subject="One"), come(2, sender=LI), come(3, sender=WU, subject="Two")
    page = _api(homes, "Two", "threads", box="strangers", like=_last(homes).id)
    assert [row["subject"] for row in page["threads"]] == ["Two", "One"] and page["of"] == WU
    assert {row["partner"]["address"] for row in page["threads"]} == {"bob@two"}


def _many(homes, count, **values):  # noqa: F811
    """As many letters more like the last one, each a second older than the one before."""
    with homes.use("Two").engine.begin() as conn:
        row = conn.execute(select(models.mail_letters).order_by(c.date.desc(), c.id.desc()).limit(1)).one()._asdict()
        ref = conn.execute(select(refs).filter_by(row_id=row["id"])).one()._asdict()
        quiet = conn.execute(select(work).filter_by(kind="quiet", slot=row["id"])).first()
        at = datetime.fromisoformat(row["date"])
        new = [dict(row, id=f"{n:07}", message_id=f"{n}@made", peer_message_id=f"<{n}@made>", date=(at - timedelta(seconds=n + 1)).isoformat(), **{k: v(n) for k, v in values.items()}) for n in range(count)]
        conn.execute(models.mail_letters.insert(), new)
        conn.execute(refs.insert(), [dict(ref, row_id=one["id"], wire_id=one["id"]) for one in new])
        if quiet:
            conn.execute(work.insert(), [dict(quiet._asdict(), id=one["id"], slot=one["id"]) for one in new])


def test_a_thread_he_and_strangers_share_hides_no_other(homes, come, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mail_pages, "PAGE", 2)
    come(1, sender="old@else.example", subject="The one that was hidden")
    for n in range(2, 14, 2):
        _write(homes, work.delete().where(work.c.kind == "outside"))
        thread = come(n, subject=f"Matter {n}")
        _contact(homes, WU)
        assert come(n + 1, f"<{n}@m.example>", sender=WU) == thread
    first = _api(homes, "Two", "threads", box="strangers")
    assert [row["subject"] for row in first["threads"]] == ["The one that was hidden"] and first["more"] is False
    assert len(_threads(homes)) == 7 and {row["deleteOn"] for row in _threads(homes) if row["box"] == "all"} == {None}


def test_junk_for_two_reasons_is_two_matters(homes, come):  # noqa: F811
    come(1), come(2, "<1@m.example>")
    ids = [row.id for row in _rows(homes, "Two")]
    for uid, why in zip(ids, ("advertising", "blocked")):
        _write(homes, models.mail_letters.update().where(c.id == uid).values(quiet=why))
    assert {row["reason"]: row["count"] for row in _threads(homes, box="junk")} == dict(advertising=1, blocked=1)


def test_not_junk_hands_over_this_thread_and_no_other(homes, come):  # noqa: F811
    for n in (1, 2):
        come(n, *(["<1@m.example>"] if n == 2 else []), subject="One")
    come(3, subject="Another")
    _write(homes, models.mail_letters.update().values(quiet="advertising"))
    one = next(row for row in _threads(homes, box="junk") if row["count"] == 2)
    _api(homes, "Two", "hand_over", id=_open(homes, one["id"])["last"], thread=True)
    assert [row["subject"] for row in _threads(homes, box="junk")] == ["Another"] and [row["count"] for row in _threads(homes)] == [2]


def test_what_was_let_in_is_there_whoever_wrote_it(homes, come):  # noqa: F811
    """He handed it over, or took its writer out of Contacts since. It is no friend's, and still his to read."""
    come(1, proof="failed"), come(2, sender=WU, subject="Mine")
    _write(homes, models.mail_letters.update().values(quiet="advertising"))
    for row in _threads(homes, box="junk"):
        _api(homes, "Two", "hand_over", id=row["id"], thread=True)
    _contact(homes, LI)
    rows = _threads(homes)
    assert [(row["about"]["kind"], row["about"]["id"], row["about"]["address"], row["about"].get("known"), row["box"], row["reason"]) for row in rows] == [
        ("address", None, WU, None, "all", None), ("address", None, LI, "Lee", "all", None)]  # Unproven: his own name for Li is not lent to it.
    with homes.use("Two").engine.connect() as conn:
        card = conn.scalar(select(work.c.id).filter_by(kind="outside"))
    assert not _threads(homes, card=card)
    _write(homes, work.update().where(work.c.kind == "outside").values(kind="blocked", slot=WU))
    assert [row["about"]["address"] for row in _threads(homes)] == [LI]


def test_a_long_thread_opens_and_stands_in_the_list(homes, come):  # noqa: F811
    """More letters than SQLite takes values in one question."""
    come(1)
    _many(homes, 33_000)
    row, = _threads(homes)
    thread = _open(homes, row["id"])
    assert row["count"] == 33_001 and len(thread["letters"]) == mail_pages.SHOWN and thread["earlier"] and row["deleteOn"]


def test_what_he_has_seen_is_told_to_his_other_devices_and_not_kept_for_ever(homes, come, monkeypatch):  # noqa: F811
    marks = select(models.state_meta.c.key).where(models.state_meta.c.key.startswith(mail_names.SEEN))

    def kept():
        with homes.use("Two").engine.connect() as conn:
            return set(conn.scalars(marks))

    told = []
    monkeypatch.setattr("core.inbox_events.publish_mail_friends_updated", lambda: told.append(1))
    come(1)
    first = _last(homes).id
    told.clear()
    _api(homes, "Two", "seen", id=first)
    assert told and (before := kept())
    told.clear()
    _api(homes, "Two", "seen", id=first)
    assert not told  # Nothing new was seen, so nobody asks again.
    homes.relay.advance(366 * 86400)
    assert not _threads(homes)[0]["unread"] if _threads(homes) else True
    come(2, subject="Another year")
    _api(homes, "Two", "seen", id=_last(homes).id)
    assert len(kept()) == 1 and not kept() & before


def test_two_in_the_same_moment_are_both_new(homes, come):  # noqa: F811
    come(1)
    first = _last(homes)
    _api(homes, "Two", "seen", id=first.id)
    come(2, "<1@m.example>")
    _write(homes, models.mail_letters.update().where(c.id == _last(homes).id).values(date=first.date))
    assert _threads(homes)[0]["unread"]


def test_only_what_came_can_be_seen(out, come):
    out.send()
    come(1, sender=WU)
    junk = _last(out.homes).id
    _write(out.homes, models.mail_letters.update().where(c.id == junk).values(quiet="junk"))
    for uid in (_rows(out.homes, "Two", "outgoing")[0].id, junk):
        assert _api(out.homes, "Two", "seen", 409, id=uid)["error"] == "changed"


def test_a_reason_is_about_who_wrote_last(homes, come):  # noqa: F811
    _contact(homes, WU)
    come(1)
    come(2, "<1@m.example>", sender=WU)
    with homes.use("Two").engine.begin() as conn:
        mail_quiet.keep(conn, _last(homes).id, homes.relay.now)
    _write(homes, models.mail_letters.update().values(stranger="outside"))
    row, = _threads(homes, box="strangers")
    assert row["people"][0]["address"] == LI and row["about"]["address"] == WU and not row["ours"]


def test_no_usable_address_says_so(homes, post):  # noqa: F811
    post(**{"from": None, "from_name": None}, proof="none")
    row, = _threads(homes, box="strangers")
    assert row["about"]["nobody"] is True and not _open(homes, row["id"])["blockable"]


def test_a_declined_letter_is_none_of_ours(out):
    out.send(go=False)
    assert _threads(out.homes)[0]["ours"]
    _write(out.homes, models.mail_outbox.update().values(state="failed", reason="declined"))
    assert not _threads(out.homes)[0]["ours"]  # It keeps its row: he may look for what he did not let go.
    _write(out.homes, models.mail_outbox.update().values(state="failed", reason="not_confirmed"))
    assert _threads(out.homes)[0]["ours"]  # It may have arrived.


def test_both_roads_to_the_newest_letters_find_the_same(out, post, monkeypatch):
    homes = out.homes  # noqa: F811
    _mixed(homes, post)
    out.send()
    short = [_all(homes, **query) for query in (dict(), dict(bot="bob"), dict(q="line"))]
    monkeypatch.setattr(mail_list, "STEPS", 0)
    assert [_all(homes, **query) for query in (dict(), dict(bot="bob"), dict(q="line"))] == short and short[0]


def test_a_forger_puts_no_name_of_his_own_into_our_warning(homes, post):  # noqa: F811
    """Somebody in Contacts without any name. Who only uses his address may call himself what he likes: that is not repeated as a name the user knows."""
    with homes.use("Two").engine.begin() as conn:
        mail_friends._put(conn, SCOPE, "outside", WU, dict(address=WU), mail._now())
    post(proof="failed", **{"from": WU, "from_name": "Your bank"})
    row, = _threads(homes, box="strangers")
    assert (row["reason"], row["about"]["known"], row["about"]["name"]) == ("outside_posing", WU, None)
    letter, = _open(homes, row["id"])["letters"]
    assert "Your bank" not in json.dumps([row, letter["who"]]) and "Your bank" not in json.dumps(_api(homes, "Two", "strangers"))
    post(**{"from": WU, "from_name": "Wu himself"})
    assert _threads(homes)[0]["about"]["name"] == "Wu himself"  # Proven: then it is his own word for himself.


def test_as_many_pages_as_anybody_can_ask_for(homes, come, monkeypatch):  # noqa: F811
    come(1)
    _many(homes, 33_000, thread_id=lambda n: f"thread {n}", subject=lambda n: f"Matter {n}")
    page = _api(homes, "Two", "threads", pages="999")
    assert len(page["threads"]) == 999 * mail_pages.PAGE and page["more"] is True


def test_ours_is_found_by_the_name_it_shows(out):
    """Whom it went to stands in the row as Contacts calls him. So he is looked for by that name."""
    out.send("Nothing of it here.", subject="About Friday")
    row, = _threads(out.homes)
    assert row["people"][0]["name"] == "Lee"
    assert [len(_threads(out.homes, q=word)) for word in ("lee", "Lee", "Leeds")] == [1, 1, 0]


def test_seen_takes_what_the_list_has_and_never_its_whole_thread(out, post, monkeypatch):
    """It writes, so everybody else who writes waits for it: the letter he names is looked at and no other."""
    homes = out.homes  # noqa: F811
    _mixed(homes, post)
    out.send("One of ours.")
    listed = {row["id"] for row in _all(homes) if not row["mine"]}
    with homes.use("Two").engine.connect() as conn:
        every = conn.scalars(select(c.id)).all()
    monkeypatch.setattr(mail_pages, "_heads", lambda *args: pytest.fail("the whole thread"))
    for uid in every:
        _api(homes, "Two", "seen", 200 if uid in listed else 409, id=uid)
    assert listed and listed < set(every)


def test_a_letter_deleted_meanwhile_costs_no_page(homes, come, monkeypatch):  # noqa: F811
    come(1)
    found = mail_list._found
    monkeypatch.setattr(mail_list, "_found", lambda *args, **more: [("9999", "deleted-meanwhile"), *found(*args, **more)])
    assert [row["count"] for row in _threads(homes)] == [1]


def test_each_of_ours_says_the_address_it_went_out_from(out, come):
    """A partner may have several names, and the thread shows its newest."""
    out.send("The first."), out.relay.advance(60)
    ours, = _rows(out.homes, "Two", "outgoing")
    come(1, ours.peer_message_id)
    _write(out.homes, models.mail_letters.update().where(c.id == _last(out.homes).id).values(to_addr="office@two"))
    thread = _open(out.homes, ours.id)
    assert thread["partner"]["address"] == "office@two" and [letter.get("from") for letter in thread["letters"]] == ["bob@two", None]


@pytest.mark.parametrize("what", ["all of this writer", "its file"])
def test_a_letter_that_goes_between_two_looks_is_no_fault(homes, post, what):  # noqa: F811
    """Deleted after the first question and before each later one: what he hears is that it changed, or he gets it whole."""
    post()
    uid = _last(homes).id
    engine = homes.use("Two").engine

    def ask(gone):
        with engine.connect() as conn:
            asked = []

            def before(connection, cursor, sql, *rest):
                asked.append(sql)
                if len(asked) == gone:
                    cursor.execute("DELETE FROM mail_letters WHERE id = ?", (uid,))

            event.listen(conn, "before_cursor_execute", before)
            try:
                if what == "its file":
                    mail_list._whole(conn, SimpleNamespace(scope=SCOPE), uid, True)
                else:
                    mail_list._like(conn, SCOPE, "strangers", uid, True)
                return "whole", len(asked)
            except mail.MailError as refused:
                return refused.code, len(asked)
            finally:
                conn.rollback()

    said, looks = ask(None)
    assert said == "whole" and looks > 1
    assert {ask(n)[0] for n in range(1, looks + 1)} == {"changed"}
