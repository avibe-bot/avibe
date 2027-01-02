"""The control boundary: a Session's messages and its Bot's numbered letters."""
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
from threading import Barrier
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from config.v2_config import V2Config
from core import mail, mail_box, mail_failures, mail_notice, mail_quiet
from core.control_requests import ControlRequest, OPERATIONS, OPERATION_WAIT_SECONDS
from core.handlers import agent_mailbox, cli_requests
from core.handlers.mail import execute_mail
from core.mail_peer import PeerMailStore
from storage import agent_mailbox as messages, models
from storage.db import create_sqlite_engine
from tests.test_mail import NOW, _history, _read_letters, _seed, _unread
from tests.test_agent_mailbox import box, keep, read, withdraw
from tests.test_mail_exchange import homes  # noqa: F401
from tests.test_mail_friends import _two
from tests.test_mail_friend_settings import _api
from tests.test_mail_peer import BINDING, BOB, HEADER, HOME, OTHER, _frame, _friend, _receive
from vibe import cli
from vibe.authorization import AuthorizationContext, invocation_authority

ALICE, CAROL = "ses_alice", "ses_carol"


@pytest.fixture
def client(tmp_path, monkeypatch, sqlite_schema_db_factory):
    V2Config.default().save()
    engine = create_sqlite_engine(sqlite_schema_db_factory(tmp_path / "box.db"))
    monkeypatch.setattr(mail, "_now", lambda: NOW)
    for module in (agent_mailbox, messages):
        monkeypatch.setattr(module, "utc_now", lambda: mail._now())
    try:
        with engine.begin() as conn:
            _seed(conn)
            _friend(conn, BOB)
        yield PeerMailStore(mail.MailStore(engine, V2Config.default()), BINDING, HOME.label)
    finally:
        engine.dispose()


def _queue(client, body="secret", **options):
    return client.queue(ALICE, BOB, "bob", "", body, **options).letter_id


def _sent(db, **fields):
    return box(db, ALICE, "outbox.list", **fields)["items"]


def _trace(db, call):
    statements = []

    def capture(conn, cursor, stmt, *args):
        statements.append(stmt)

    event.listen(db, "before_cursor_execute", capture)
    try:
        return call(), statements
    finally:
        event.remove(db, "before_cursor_execute", capture)


def test_only_numbered_incoming_letters_can_owe_or_keep_a_notice(client, monkeypatch):
    db = client.store.engine
    old = _receive(client).row_id
    local = _receive(client).row_id
    with db.begin() as conn:
        conn.execute(models.mail_numbers.delete())
        conn.execute(models.mail_letters.update().filter_by(id=local).values(route="local", from_bot="bob"))
        assert mail_notice._next_notice(conn, "alice") is None
        conn.execute(models.runtime_records.update().filter_by(id=mail._notice_id("alice")).values(
            record_type=mail.NOTICE_DELIVERED))
    assert box(db, ALICE, all=True)["items"] == []
    assert {r.id for r in client.store.log(bot="alice")} == {old, local}
    # An older clock on the restored home must not let the old rows win the boundary.
    monkeypatch.setattr(mail, "_now", lambda: NOW - timedelta(seconds=1))
    fresh = _receive(client).row_id
    with db.connect() as conn:
        assert mail_notice._next_notice(conn, "alice") == mail._notice_id("alice")
        assert mail._unread_count(conn, "alice") == 1
        assert mail_notice._latest_unread_letter(conn, "alice")["id"] == fresh
    assert box(db, ALICE)["unread"] == 1
    assert len(read(db, sid=ALICE)["items"]) == 1
    with db.connect() as conn:
        assert not conn.scalar(select(models.runtime_records.c.id).filter_by(id=mail._notice_id("alice")))
    assert {r.id for r in client.store.log(bot="alice") if not r.read_at} == {old, local}
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(days=2))
    assert client.store.purge(1) == 3 and not client.store.log()


def test_unblocking_gives_an_unnumbered_letter_a_number_and_rearms(client):
    db = client.store.engine
    fresh = _receive(client).row_id
    old = _receive(client).row_id
    with db.begin() as conn:
        conn.execute(models.mail_numbers.delete().filter_by(row_id=old))
        conn.execute(models.mail_letters.update().filter_by(id=old).values(quiet="blocked"))
        conn.execute(models.runtime_records.update().filter_by(id=mail._notice_id("alice")).values(
            record_type=mail.NOTICE_DELIVERED))
        row = conn.execute(select(models.mail_letters).filter_by(id=old)).one()
        mail_quiet._release(conn, [row], NOW)
        assert mail_notice._next_notice(conn, "alice") == mail._notice_id("alice")
        assert mail._unread_count(conn, "alice") == 2
        assert conn.scalar(select(models.mail_numbers.c.number).filter_by(row_id=fresh)) == 1
        assert conn.scalar(select(models.mail_numbers.c.number).filter_by(row_id=old)) == 3
    assert [r["number"] for r in read(db, sid=ALICE)["items"]] == [1, 3]


def test_only_numbered_failures_owe_a_notice_even_across_a_delivered_marker(client):
    db = client.store.engine
    client.finish(_queue(client), reason="failed")
    marker = mail_failures.marker_id("alice")
    with db.begin() as conn:
        conn.execute(models.mail_numbers.delete())
        assert mail_notice._next_notice(conn, "alice") is None
        conn.execute(models.runtime_records.update().filter_by(id=marker).values(record_type=mail_failures.DELIVERED))
    client.finish(_queue(client), reason="failed")
    with db.connect() as conn:
        assert mail_notice._next_notice(conn, "alice") == marker
        assert mail_failures.count(conn, "alice") == 1
    assert len(_sent(db)) == 1 and len(client.store.log(bot="alice")) == 2
    with db.connect() as conn:
        assert not mail_failures.has_unseen(conn, "alice")
        assert not conn.scalar(select(models.runtime_records.c.id).filter_by(id=marker))
    pending = _queue(client)
    with db.begin() as conn:
        conn.execute(models.mail_numbers.delete())
    client.finish(pending, reason="failed")
    with db.connect() as conn:
        assert not conn.scalar(select(models.runtime_records.c.id).filter_by(id=marker))
    assert not _sent(db) and len(client.store.log(bot="alice")) == 3


@pytest.mark.asyncio
async def test_old_mail_operations_are_rejected_before_admission():
    async def unexpected(_):
        pytest.fail("retired operation reached a worker")

    for verb in ("send", "reply", "read", "list", "addresses"):
        op = "mail." + verb
        response = await cli_requests.handle_control_request(None, _request(op, {}), run_sync=unexpected)
        assert response["execution"] == "not_executed" and response["payload"]["code"] == "unsupported_operation"
        assert op not in OPERATION_WAIT_SECONDS


def test_one_snapshot_marks_only_returned_items_with_one_shared_byte_budget(client, monkeypatch):
    db = client.store.engine
    assert _receive(client).action == "stored"
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(seconds=1))
    assert keep(db, "x" * (16384 - 4), CAROL, ALICE)["number"] == 2
    assert box(db, ALICE)["unread"] == 2
    assert box(db, ALICE, address="*@there")["senders"] == [dict(address="bob@there", count=1, since=NOW.isoformat())]
    assert box(db, ALICE, address="carol")["unread"] == 1
    assert box(db, ALICE, address="bob@there/1")["unread"] == 1
    assert box(db, ALICE, address="bob@there/2")["unread"] == 0
    assert box(db, ALICE, q="hello") == dict(ok=True, items=[], remaining=0, unsearched=2)
    assert [i["number"] for i in box(db, ALICE, all=True)["items"]] == [1, 2]
    assert all("text" not in i for i in box(db, ALICE, all=True)["items"])
    first = read(db, sid=ALICE)
    assert first["remaining"] == 1 and [i["number"] for i in first["items"]] == [2]
    assert _unread(client.store, "alice") == 1
    assert keep(db, "second", CAROL, ALICE)["number"] == 3
    second, sql = _trace(db, lambda: read(db, sid=ALICE))
    assert [i["number"] for i in second["items"]] == [1, 3] and second["remaining"] == 0
    assert second["items"][0] == dict(number=1, address="bob@there", letter=True, at=NOW.isoformat(), state="read",
                                      subject="hi", text="hello")
    assert [i["text"] for i in box(db, ALICE, q="HELLO")["items"]] == ["hello"]
    assert sum("mail_letters.body" in q for q in sql) == sum(q.startswith("UPDATE mail_letters") for q in sql) == 1
    assert sum(q.startswith("DELETE FROM runtime_records") for q in sql) == 1
    assert _unread(client.store, "alice") == 0


@pytest.mark.parametrize("blocked", [False, True])
def test_fifty_letters_cannot_hide_a_local_message_or_another_friends_unread_sender(client, monkeypatch, blocked):
    db = client.store.engine
    assert keep(db, "first", CAROL, ALICE)["number"] == 1
    with db.begin() as conn:
        _friend(conn, OTHER)
        if blocked:
            conn.execute(models.mail_friends.update().filter_by(instance_id=BOB.instance_id).values(blocked_at=NOW.isoformat()))
    assert _receive(client, OTHER).action == "stored"
    for hour in (1, 2):
        monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(hours=hour))
        for i in range(25):
            assert _receive(client, **{"from": f"sender{hour}-{i}"}).action == "stored"
    summary = box(db, ALICE)
    names = {i["address"] for i in summary["senders"]}
    assert {"carol", "bob@away"} <= names
    assert all(set(i) == {"address", "count", "since"} for i in summary["senders"])
    if blocked:
        assert "letters_cut" not in summary
        assert summary["unread"] == 2 and summary["remaining"] == 0 and len(names) == 2
        assert read(db, "52", ALICE)["items"][0]["blocked"]
    else:
        assert summary["letters_cut"] is True
        assert summary["unread"] == 52 and summary["remaining"] == 1 and len(names) == 51
        assert "sender2-24@there" in names and "sender1-0@there" not in names
    page = box(db, ALICE, all=True)
    assert page["letters_cut"] is True and page["remaining"] == 1 and len(page["items"]) == 51
    assert page["items"][0]["address"] == "carol" and page["items"][-1]["number"] == 52
    if blocked:
        assert page["items"][1]["address"] == "bob@away"
        assert sum(i["state"] == "blocked" for i in page["items"]) == 48


def test_two_outbox_cuts_add_their_counts_and_only_acknowledge_visible_failures(client, monkeypatch):
    db = client.store.engine
    client.finish(_queue(client, "first"), reason="failed")
    with db.begin() as conn:
        for i in range(51):
            assert messages.keep_message(conn, ALICE, CAROL, "other")["number"] == i+2
    assert "letters_cut" not in box(db, ALICE, "outbox.list", q="other")
    for hour in range(1, 6):
        monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(hours=hour))
        for _ in range(10):
            client.finish(_queue(client, "other"), reason="failed")
    page, statements = _trace(db, lambda: box(db, ALICE, "outbox.list"))
    assert page["letters_cut"] is True
    assert page["remaining"] == 2 and [i["number"] for i in page["items"]] == list(range(3, 103))
    assert page["items"][-1]["text"] == "other"
    bodies, = [s for s in statements if "mail_letters.body" in s]
    assert bodies.count("?") == 50  # only the visible letters
    with db.connect() as conn:
        assert mail_failures.count(conn, "alice") == 1
    second = _sent(db)
    letters = [i for i in second if i.get("letter")]
    assert [i["number"] for i in letters] == [1, *range(54, 103)]
    assert letters[0]["text"] == "first"
    with db.connect() as conn:
        assert not mail_failures.has_unseen(conn, "alice")


def test_bare_numbers_are_shared_but_qualified_reads_and_withdrawals_never_cross_stores(client, monkeypatch):
    db = client.store.engine
    assert _receive(client).action == "stored"
    assert keep(db, "local", CAROL, ALICE)["number"] == 2
    assert read(db, "carol/1", ALICE)["code"] == read(db, "bob@there/2", ALICE)["code"] == "not_to_you"
    assert read(db, "1", CAROL)["code"] == "not_to_you" and box(db, ALICE)["unread"] == 2
    assert read(db, "1", ALICE) == read(db, "bob@there/1", ALICE)
    assert box(db, ALICE)["unread"] == 1 and read(db, "2", ALICE)["items"][0]["text"] == "local"
    _queue(client)
    assert keep(db, "local", ALICE, CAROL)["number"] == 4

    def take(address, number):
        return box(db, ALICE, "outbox.withdraw", address=address, number=number)

    for address, n in (("carol", 3), ("other@there", 3), ("bob@there", 4)):
        assert take(address, n) == dict(ok=False, code="not_yours", number=n)
    assert take("*@there", 3)["code"] == take("bob@there/4", 3)["code"] == "invalid_address"
    assert take("bob@there", 3) == dict(ok=True, letter=True, number=3, address="bob@there", already=False)
    assert withdraw(db, 3, ALICE)["already"] and take("carol", 4)["ok"]
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(days=31))
    assert read(db, "2", ALICE) == dict(ok=False, code="text_erased", number=2)


def test_oversized_first_letter_only_when_no_message_was_returned(client):
    db = client.store.engine
    big = "界" * 6000
    assert _receive(client, content=_frame(HEADER, big.encode())).action == "stored"
    assert keep(db, "x", CAROL, ALICE)["ok"]
    assert read(db, sid=ALICE)["remaining"] == 1
    assert read(db, sid=ALICE)["items"][0]["text"] == big
    assert read(db, "bob@there/1", ALICE)["items"][0]["text"] == big


def test_shared_item_limit_never_marks_the_hundred_and_first(client):
    db = client.store.engine
    incoming = _receive(client)
    with db.begin() as conn:
        for i in range(100):
            assert messages.keep_message(conn, CAROL, ALICE, str(i))["ok"]
    page, sql = _trace(db, lambda: read(db, sid=ALICE))
    assert len(page["items"]) == 100 and page["remaining"] == 1
    assert not any("mail_letters.body" in q for q in sql)
    assert next(r for r in client.store.log(bot="alice") if r.id == incoming.row_id).read_at is None
    assert read(db, sid=ALICE)["items"][0]["number"] == 1


def test_only_selected_bodies_are_fetched_under_the_read_lock(client):
    db = client.store.engine
    for i in range(12):
        assert _receive(client, content=_frame(HEADER, b"x" * 8000)).action == "stored"
    queries = []

    def capture(conn, cursor, stmt, params, *args):
        if "mail_letters.body" in stmt:
            queries.append((stmt, params))

    event.listen(db, "before_cursor_execute", capture)
    try:
        page = read(db, sid=ALICE)
    finally:
        event.remove(db, "before_cursor_execute", capture)
    assert [i["number"] for i in page["items"]] == [1, 2] and page["remaining"] == 10
    (sql, params), = queries
    with db.connect() as conn:
        assert len(conn.exec_driver_sql(sql, params).all()) == 2
        plan = [r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
        assert any("SEARCH mail_letters" in s and "id=?" in s for s in plan), plan


def test_another_bot_cannot_guess_or_change_quiet_mail_even_after_close(client):
    db = client.store.engine
    with db.begin() as conn:
        conn.execute(models.mail_friends.update().values(blocked_at=NOW.isoformat()))
    incoming = _receive(client)
    assert incoming.row_id
    with db.begin() as conn:
        conn.execute(models.mail_names.update().values(closed_at=NOW.isoformat()))
    assert box(db, CAROL, all=True)["items"] == []
    assert box(db, ALICE)["unread"] == 0 and not read(db, "bob@there", ALICE)["items"]
    assert read(db, "bob@there/1", CAROL) == read(db, "bob@there/1", "ses_bob") == dict(ok=False, code="not_to_you", number=1)
    assert read(db, "other@there/1", ALICE)["code"] == "not_to_you"
    assert box(db, ALICE, all=True)["items"][0]["state"] == "blocked"
    assert box(db, ALICE, q="hello")["unsearched"] == 0
    with db.connect() as conn, pytest.raises(mail.MailError, match="unread_answer"):
        mail_box.parent(conn, "alice", "bob@there", 1)
    assert read(db, "bob@there/1", ALICE)["items"][0]["blocked"]
    assert box(db, ALICE, all=True)["items"][0]["state"] == "read"


def test_attempt_and_sender_withdrawal_are_exclusive(client):
    db = client.store.engine
    key = _queue(client)
    assert not box(db, CAROL, "outbox.list", all=True)["items"]
    assert withdraw(db, 1, CAROL) == dict(ok=False, code="not_yours", number=1)
    assert client.save_seal(key, BOB, b"sealed")
    start = Barrier(2)

    def race(fn):
        start.wait(timeout=5)
        return fn()

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempt = pool.submit(race, lambda: client.attempting(key, b"sealed"))
        result = race(lambda: withdraw(db, 1, ALICE))
        assert result["ok"] != bool(attempt.result())
    if result["ok"]:
        assert not client.prepare(key, BOB) and withdraw(db, 1, ALICE)["already"]
    else:
        assert result["code"] == "may_have_left"
    key = _queue(client)
    assert withdraw(db, 2, ALICE) == dict(ok=True, letter=True, number=2, address="bob@there", already=False)
    assert withdraw(db, 2, ALICE)["already"] and not client.prepare(key, BOB)
    assert _sent(db, all=True)[-1]["state"] == "withdrawn"
    assert "text" not in _sent(db, all=True)[-1]
    with db.connect() as conn:
        assert not mail_failures.has_unseen(conn, "alice")


def test_answer_header_never_discloses_another_bots_number(client):
    db = client.store.engine
    assert client.prepare(_queue(client), BOB)
    parent, = _history(client.store, "alice", "outgoing")
    assert _receive(client, to_bot="carol", in_reply_to=parent.message_id, thread_id=parent.message_id, hops=1).action == "stored"
    item, = read(db, sid=CAROL)["items"]
    assert item["number"] == 2 and "answers" not in item


def test_numbered_answers_and_end_of_failure_window(client, monkeypatch):
    db = client.store.engine
    original = _queue(client)
    assert _sent(db)[0]["state"] == "waiting"
    assert client.prepare(original, BOB)
    client.finish(original)
    assert _sent(db)[0]["state"] == "on_its_way"  # It has gone, and is not there: neither of the two may be missing.
    assert withdraw(db, 1, ALICE)["code"] == "left"
    with db.connect() as conn:
        receipt = conn.scalar(select(models.mail_outbox.c.receipt).filter_by(letter_id=original))
    client.confirm(original, receipt)
    assert not _sent(db) and _sent(db, all=True)[0]["state"] == "delivered"
    assert withdraw(db, 1, ALICE)["code"] == "already_read"
    parent = _history(client.store, "alice", "outgoing")[0]
    incoming = _receive(client, in_reply_to=parent.message_id, thread_id=parent.message_id, hops=1)
    assert _sent(db, all=True)[0]["state"] == "answered"
    assert read(db, sid=ALICE)["items"][0]["answers"] == 1
    key = _queue(client, reply_to=incoming.row_id)
    assert box(db, ALICE, all=True)["items"][0]["state"] == "answered"
    assert withdraw(db, 3, ALICE)["ok"]
    assert box(db, ALICE, all=True)["items"][0]["state"] == "read"
    key = _queue(client)
    assert client.save_seal(key, BOB, b"sealed") and client.attempting(key, b"sealed")
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(days=8))
    assert _sent(db)[0]["reason"] == "unconfirmed"
    client.finish(key, reason="withdrawn")
    assert _sent(db)[0]["reason"] == "not_confirmed"
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(days=10))
    client.finish(key, reason="refused")
    assert withdraw(db, 4, ALICE)["code"] == "not_delivered"
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(days=16))
    assert _sent(db)[0]["reason"] == "refused"
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(days=17))
    assert not _sent(db) and _sent(db, all=True)[-1]["state"] == "not_delivered"


def test_listing_only_settles_unchanged_returned_failures_without_waiting_for_the_writer(client, monkeypatch):
    db = client.store.engine
    first, second = _queue(client, "first"), _queue(client, "second")
    client.finish(first, reason="failed")
    assert client.save_seal(second, BOB, b"sealed") and client.attempting(second, b"sealed")
    client.finish(second, reason="withdrawn")

    def debt():
        with db.connect() as conn:
            return mail_failures.count(conn, "alice")

    assert debt() == 2
    with db.begin() as busy:
        busy.exec_driver_sql("BEGIN IMMEDIATE")
        page, sql = _trace(db, lambda: _sent(db))
        assert len(page) == 2 and "PRAGMA busy_timeout = 0" in sql
    assert debt() == 2
    assert _sent(db, q="first")[0]["number"] == 1 and debt() == 1
    settle = mail_box.settle

    def raced(*args):
        client.finish(second, reason="refused")
        settle(*args)

    with monkeypatch.context() as patch:
        patch.setattr(mail_box, "settle", raced)
        assert _sent(db, q="second")[0]["reason"] == "not_confirmed"
    assert debt() == 1
    assert _sent(db, q="second")[0]["reason"] == "refused" and debt() == 0
    _, sql = _trace(db, lambda: _sent(db))
    assert "PRAGMA busy_timeout = 0" not in sql


def test_failure_before_commit_does_not_consume_a_number_or_mark_either_store(client):
    db = client.store.engine

    def fail(conn, cursor, stmt, *args):
        if stmt.startswith(("INSERT INTO mail_outbox", "UPDATE mail_letters")):
            raise RuntimeError("interrupt")

    event.listen(db, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="interrupt"):
            _queue(client)
        assert keep(db, "one", CAROL, ALICE)["number"] == 1
        assert _receive(client).action == "stored"
        with pytest.raises(RuntimeError, match="interrupt"):
            read(db, sid=ALICE)
    finally:
        event.remove(db, "before_cursor_execute", fail)
    assert box(db, ALICE)["unread"] == 2 and not _sent(db, all=True)


def _request(op, args, sid=ALICE):
    return ControlRequest(op, args, {"AVIBE_SESSION_ID": sid}, "/", time.time()+60).to_payload()


@pytest.mark.asyncio
async def test_viewer_control_uses_the_off_projection_for_an_open_bot(client, monkeypatch):
    db = client.store.engine
    assert _receive(client).action == "stored"
    key = _queue(client)
    stores = SimpleNamespace(session_engine=db, bind_loop=lambda loop: None)
    controller = SimpleNamespace(cli_control_stores=stores)
    role = AuthorizationContext(instance_role="viewer")
    monkeypatch.setattr(cli, "_cli_invocation_authority", lambda env: role)
    writes = {"letter.send": dict(address="bob@there", message="not allowed"), "letter.retract": dict(address="bob@there"),
              "mail.propose": dict(address="bob@there", note="why")}
    lists = {"inbox.list": dict(address=None, q=None, all=False), "inbox.read": dict(address=None),
             "outbox.list": dict(address=None, q=None, all=True), "outbox.withdraw": dict(number=2)}
    assert OPERATION_WAIT_SECONDS["letter.send"] == 90
    for op, arguments in writes.items():
        with invocation_authority(role), pytest.raises(cli.TaskCliError) as refused:
            cli._require_command_path_admission(OPERATIONS[op])
        assert refused.value.code == "instance_access_forbidden"
        with pytest.raises(ValueError):
            cli_requests._command_arguments(op, OPERATIONS[op], arguments | {"session_id": ALICE})

    async def snapshot():
        results = {}
        for op, args in (writes | lists).items():
            results[op] = await cli_requests.handle_control_request(controller, _request(op, args))
        return results

    on = await snapshot()
    for op in writes:
        assert on[op]["execution"] == "not_executed" and on[op]["payload"]["code"] == "instance_access_forbidden"
    assert not any(on[op]["payload"]["ok"] for op in lists)
    assert client.status(key).state == "waiting" and _unread(client.store, "alice") == 1
    with invocation_authority(role), db.connect() as conn:
        hidden = {}
        assert mail_box.caller(conn, ALICE) is None
        mail_box.describe(conn, hidden, "alice", own=True, group=hidden)
        assert not hidden
    with db.begin() as conn:
        conn.execute(models.state_meta.update().filter_by(key="letters.preview").values(value_json="false"))
    assert json.dumps(await snapshot()) == json.dumps(on)
    for op, args in lists.items():
        result, sql = _trace(db, lambda: box(db, ALICE, op, **args))
        with monkeypatch.context() as patch:
            patch.setattr(mail_box, "offered", lambda conn: False)
            baseline, before = _trace(db, lambda: box(db, ALICE, op, **args))
        assert result == baseline
        assert len(sql) == len(before) + 1 and [q for q in sql if "state_meta" not in q] == before
        assert not any("mail_" in q for q in sql)
    assert read(db, "bob@there/1", ALICE)["code"] == "invalid_address"
    assert execute_mail(db, "", Namespace(mail_command="letter", address="bad", message=""))["code"] == "not_offered"


def test_plain_list_seeks_the_visible_candidates_not_five_thousand_old_bodies(client):
    db = client.store.engine
    _queue(client, "waiting")
    old = (NOW - timedelta(days=40)).isoformat()
    with db.begin() as conn:
        conn.exec_driver_sql("""
            WITH RECURSIVE old(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM old WHERE i<5000)
            INSERT INTO mail_letters(id,message_id,thread_id,from_addr,to_addr,from_bot,to_bot,subject,date,hops,
                                     size_bytes,content_type,body,headers_json,route,verified,created_at)
            SELECT 'old-'||i,'m-'||i,'m-'||i,'alice@here.avibe.email','bob@there.avibe.email','alice','bob@one','',?,0,
                   3,'text/plain','old','{}','outgoing','local',? FROM old
        """, (old, old))
        conn.exec_driver_sql("INSERT INTO mail_numbers(number,row_id,ended_at) "
                             "SELECT -rowid,id,? FROM mail_letters WHERE date=?", (old, old))
        conn.exec_driver_sql("INSERT INTO mail_outbox(letter_id,row_id,queued_at,waiting_since,state,reason) "
                             "SELECT id,id,?,?,'failed','failed' FROM mail_letters WHERE date=?", (old, old, old))
        conn.exec_driver_sql("UPDATE mail_numbers SET ended_at=? WHERE row_id='old-2'", (NOW.isoformat(),))
        assert conn.exec_driver_sql("SELECT count(*) FROM mail_numbers").scalar_one() == 5001
    queries = []

    def capture(conn, cursor, stmt, params, *args):
        if "mail_numbers" in stmt and "mail_letters" in stmt:
            queries.append((stmt, params))

    event.listen(db, "before_cursor_execute", capture)
    try:
        assert [i["state"] for i in _sent(db)] == ["not_delivered", "waiting"]
    finally:
        event.remove(db, "before_cursor_execute", capture)
    (sql, params), (bodies, keys) = queries
    assert "mail_letters.body" not in sql and "mail_letters.body" in bodies
    with db.connect() as conn:
        assert len(conn.exec_driver_sql(bodies, keys).all()) == 2
        plan = [r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
        assert any("ix_mail_numbers_ended" in r for r in plan), plan
        assert not any(r.startswith("SCAN mail_") for r in plan), plan
        steps = []
        raw = conn.connection.driver_connection
        raw.set_progress_handler(lambda: steps.append(1) or 0, 100)
        try:
            assert len(conn.exec_driver_sql(sql, params).all()) == 2
        finally:
            raw.set_progress_handler(None, 0)
        assert len(steps) < 50, (len(steps), plan)


@pytest.mark.parametrize("blocked", [True, False])
def test_a_reply_settles_delivery_even_when_its_contents_stay_quiet(client, monkeypatch, blocked):
    db = client.store.engine
    key = _queue(client)
    assert client.prepare(key, BOB)
    original, = _history(client.store, "alice", "outgoing")
    client.finish(key)
    if blocked:
        with db.begin() as conn:
            conn.execute(models.mail_friends.update().values(blocked_at=NOW.isoformat()))
        client.finish(key, reason="expired")
        with db.connect() as conn:
            assert mail_failures.has_unseen(conn, "alice")
    incoming = _receive(client, in_reply_to=original.message_id, thread_id=original.message_id, hops=1)
    assert incoming.row_id and client.status(key).state == "taken"
    assert _sent(db, all=True)[0]["state"] == ("delivered" if blocked else "answered")
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(days=16))
    client.expire_acceptances()
    assert not _sent(db)
    with db.connect() as conn:
        assert not mail_failures.has_unseen(conn, "alice")
    assert read(db, "bob@there/2", ALICE)["items"]
    assert _sent(db, all=True)[0]["state"] == "answered"


def test_organization_and_config_errors_precede_caller_and_address_validation(homes, monkeypatch):  # noqa: F811
    db = homes.use("One").engine
    args = Namespace(mail_command="letter", address="bad", message="")
    config = V2Config.load(recover=False, persist_migrations=False)
    config.remote_access.vibe_cloud.instance_kind = "organization"
    monkeypatch.setattr(V2Config, "load", lambda **kwargs: config)
    assert execute_mail(db, "", args)["code"] == "not_offered"
    for error in (ValueError, OSError):
        monkeypatch.setattr(V2Config, "load", lambda **kwargs: (_ for _ in ()).throw(error()))
        assert execute_mail(db, "", args)["code"] == "not_paired"
    with db.begin() as conn:
        conn.execute(models.state_meta.update().filter_by(key="letters.preview").values(value_json="false"))
    assert execute_mail(db, "", args)["code"] == "not_offered"


@pytest.mark.parametrize("prior", ["waiting", "taken_back", "failed", "attempted", "abandoned", "accepted", "expired"])
def test_reference_is_not_custody_without_dispatch_evidence(client, prior):
    db = client.store.engine
    key = _queue(client)
    assert client.prepare(key, BOB)
    parent, = _history(client.store, "alice", "outgoing")
    if prior == "taken_back":
        assert withdraw(db, 1, ALICE)["ok"]
    if prior in ("attempted", "abandoned"):
        assert client.save_seal(key, BOB, b"sealed") and client.attempting(key, b"sealed")
    if prior in ("accepted", "expired"):
        client.finish(key)
    if prior in ("failed", "abandoned", "expired"):
        client.finish(key, reason="expired" if prior == "expired" else "failed")
    before = client.status(key)
    incoming = _receive(client, in_reply_to=parent.message_id, thread_id=parent.message_id, hops=1)
    assert incoming.row_id
    if prior in ("waiting", "taken_back", "failed"):
        assert client.status(key) == before
        with db.connect() as conn:
            assert mail_failures.has_unseen(conn, "alice") == (prior == "failed")
        assert _sent(db, all=True)[0]["state"] != "answered"
    else:
        assert client.status(key).state == "taken"
        assert _sent(db, all=True)[0]["state"] == "answered"
    assert read(db, sid=ALICE)["items"][0]["text"] == "hello"


def test_plain_list_keeps_unseen_and_answers_settle_atomically(client, monkeypatch):
    db = client.store.engine
    first, second = _queue(client, "first"), _queue(client, "second")
    assert client.prepare(second, BOB)
    client.finish(second)
    second_id = client.status(second).row_id
    original = next(row for row in _history(client.store, "alice", "outgoing") if row.id == second_id)
    for key in (first, second):
        client.finish(key, reason="failed")
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(days=9))
    assert _receive(client, in_reply_to=original.message_id, thread_id=original.message_id, hops=1).row_id
    with db.connect() as conn:
        assert mail_failures.count(conn, "alice") == 1
    assert [r["text"] for r in _sent(db)] == ["first"] and not _sent(db)
    assert _sent(db, all=True)[1]["state"] == "answered"


def test_frozen_accepted_receipt_expires_after_fourteen_days_then_seven_more(client, monkeypatch):
    db = client.store.engine
    key = _queue(client)
    client.finish(key)
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(days=14))
    assert _sent(db)[0]["reason"] == "expired"
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(days=21))
    assert not _sent(db) and _sent(db, all=True)[0]["state"] == "not_certain"
    client.expire_acceptances()
    # A late poll creates notice debt, not a new seven-day window.
    assert _sent(db)[0]["reason"] == "expired" and not _sent(db)
    with db.connect() as conn:
        assert conn.scalar(select(models.mail_numbers.c.ended_at)) == (NOW + timedelta(days=14)).isoformat()
    for state, reason, code, visible in (("failed", "address_changed", "failed", "not_delivered"),
                                         ("failed", "future", "unknown", "not_certain"),
                                         ("future", None, "unknown", "not_certain")):
        with db.begin() as conn:
            conn.execute(models.mail_outbox.update().values(state=state, reason=reason))
        item, = _sent(db, all=True)
        assert (item["reason"], item["state"]) == (code, visible)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["local", "direct", "delegated", "maintenance", "organization", "member", "viewer"])
async def test_mail_controls_and_roster_only_for_who_manages_a_personal_avibe(homes, monkeypatch, kind):  # noqa: F811
    from core.services.who import Roster

    homes.start()
    homes.send()
    homes.tick("Two")
    service = homes.use("Two")
    db = service.engine
    models.metadata.create_all(db)
    actor = AuthorizationContext(instance_role=kind if kind in ("member", "viewer") else "owner", subject="test",
                                 instance_access_source=kind if kind in ("maintenance", "delegated") else ("email" if kind in ("member", "viewer") else "owner"),
                                 instance_kind="organization" if kind == "organization" else "personal",
                                 instance_id="Two", is_remote=kind != "local")
    monkeypatch.setattr(cli, "_cli_invocation_authority", lambda env: actor)
    allowed = kind in ("local", "direct", "member")
    peer = homes.store("Two")
    with db.connect() as conn:
        target = conn.execute(select(models.mail_friends)).one()
    peer.queue("ses_bob", homes.relay.keys["One"], "alice", "", "pending")
    with invocation_authority(actor), db.connect() as conn:
        roster = Roster(conn, "ses_bob", NOW).snapshot(all_rows=True)
        assert ("friends" in roster) == ("letters" in roster["you"]) == allowed
        assert (mail_box.caller(conn, "ses_bob") == "bob") == allowed
    stores = SimpleNamespace(session_engine=db, bind_loop=lambda loop: None, mail_exchange=service,
                             acquire_mail_send_executor=lambda: None)
    controller = SimpleNamespace(cli_control_stores=stores)
    address = f"alice@{target.label}"
    writes = {"mail.propose": {"address": address, "note": "why"}, "letter.retract": {"address": address},
              "letter.send": {"address": "bob@two", "message": "hello"}}
    boxes = {"inbox.list": dict(address=None, q=None, all=False), "outbox.list": dict(address=None, q=None, all=True),
             "inbox.read": dict(address=None), "outbox.withdraw": dict(number=2)}

    async def call(op, args):
        return await cli_requests.handle_control_request(controller, _request(op, args, "ses_bob"))

    mutations = [await call(op, args) for op, args in writes.items()]
    answers = [await call(op, args) for op, args in boxes.items()]
    if allowed:
        assert [r["payload"]["code"] for r in mutations] == ["already_friend", "is_friend", "this_avibe"]
        inbox, outbox, read_result, withdrawn = [r["payload"] for r in answers]
        assert inbox["unread"] == 1 and outbox["items"][0]["letter"] and read_result["items"][0]["letter"]
        assert withdrawn["ok"] and withdrawn["letter"]
    else:
        assert all(r["execution"] == "not_executed" and r["payload"]["code"] == "instance_access_forbidden" for r in mutations)
        assert _unread(peer.store, "bob") == 1 and peer.pending()
        with db.begin() as conn:
            conn.execute(models.state_meta.update().filter_by(key="letters.preview").values(value_json="false"))
        assert [await call(op, args) for op, args in boxes.items()] == answers


def _operation(homes, which, sid, operation, **kwargs):
    exchange = homes.use(which)
    args = cli_requests._command_arguments(operation, OPERATIONS[operation], kwargs)
    return execute_mail(exchange.engine, sid, args, exchange=exchange)


def test_send_number_is_local_and_only_an_exact_original_sender_can_be_answered(homes):  # noqa: F811
    homes.start()
    send = "letter.send"
    assert _operation(homes, "One", ALICE, send, address="bob@one", message="hello")["bot"] == "bob"
    assert _operation(homes, "One", ALICE, send, address="alice@one", message="hello")["own"]
    assert _operation(homes, "One", ALICE, send, address="lost@one", message="hello")["bot"] is None
    assert _operation(homes, "One", ALICE, send, address="bob@two", message=" ")["code"] == "no_text"
    mark = '<grok type="render_inline_citation" citation_id="6" />'  # Of its model's own search: no reader has a use for it.
    sent = _operation(homes, "One", ALICE, send, address="bob@two", message=f"first{mark}")
    assert sent["outcome"] == "accepted" and sent["number"] == 1
    homes.tick("One")
    homes.tick("Two")
    incoming, = homes.received()
    assert incoming.body == "first" and not incoming.subject
    for sid, address in ((CAROL, "alice@one/1"), ("ses_bob", "other@one/1"), ("ses_bob", "alice@one/2")):
        assert _operation(homes, "Two", sid, send, address=address, message="bad")["code"] == "wrong_answer"
    assert _operation(homes, "Two", "ses_bob", send, address="alice@one/1", message="no")["code"] == "unread_answer"
    _read_letters(homes.store("Two").store, "bob", incoming.id)
    answer = _operation(homes, "Two", "ses_bob", send, address="alice@one/1", message="yes")
    assert answer["number"] == 2 and answer["answers"] == 1
    homes.tick("Two")
    homes.tick("One")
    reply, = _history(homes.store("One").store, "alice")
    assert reply.in_reply_to and reply.hops == 1 and not reply.subject


@pytest.mark.asyncio
async def test_authorized_submission_uses_the_mail_worker_and_never_resubmits_on_receipt_loss(homes, monkeypatch):  # noqa: F811
    homes.start()
    service = homes.use("One")
    monkeypatch.setattr(cli, "_cli_invocation_authority", lambda env: AuthorizationContext(instance_role="owner"))
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="mail-send") as pool:
        stores = SimpleNamespace(session_engine=service.engine, bind_loop=lambda loop: None,
                                 mail_exchange=service, acquire_mail_send_executor=lambda: pool)
        controller = SimpleNamespace(cli_control_stores=stores)
        homes.relay.losses["send"] = "after"
        result = await cli_requests.handle_control_request(controller, _request("letter.send", dict(address="bob@two", message="one")))
        receipt = result["payload"]
        assert receipt["ok"] and receipt["number"] == 1 and receipt["outcome"] == "waiting" and receipt["attempted_at"]
        assert len(homes.relay.rows) == 1
        with service.engine.connect() as conn:
            assert conn.scalars(select(models.mail_numbers.c.number)).all() == [1]


def test_only_the_original_bot_can_retract_its_proposal(homes):  # noqa: F811
    def act(verb, sid=ALICE, address="bob@two"):
        note = {"note": "why"} if verb == "mail.propose" else {}
        return _operation(homes, "One", sid, verb, address=address, **note)

    _two(homes)
    add, remove = "mail.propose", "letter.retract"
    assert act(add)["ok"]
    assert act(remove, CAROL)["code"] == act(remove, address="other@two")["code"] == "no_open_request"
    assert act(remove)["was"] == "proposal" and act(remove)["code"] == "no_open_request"
    assert act(add)["ok"]
    proposal, = _api(homes, "One")["proposals"]
    _api(homes, "One", "answer", id=proposal["id"], answer="agree")
    assert act(remove)["code"] == "is_friend" and _api(homes, "One")["friends"]  # Whom his user has let in stays with his user.


def test_who_separates_private_notes_from_another_bots_writing_address(homes):  # noqa: F811
    homes.start()
    db = homes.use("One").engine
    with db.begin() as conn:
        conn.execute(models.mail_names.update().filter_by(bot="alice").values(note="private"))
        conn.execute(models.mail_names.insert().values(name="jobs", bot="alice", note="internal", writes_from=False,
                                                       removed=False, since=NOW.isoformat(), generation="jobs"))
        conn.execute(models.mail_friends.update().values(name="bob"))
    assert _operation(homes, "One", ALICE, "mail.propose", address="bob@two", note="why")["state"] == "friend"
    with db.connect() as conn:
        own, public, group = {}, {}, {}
        mail_box.describe(conn, own, "alice", own=True, group=group)
        mail_box.describe(conn, public, "alice")
        assert [row["note"] for row in own["letters"]["addresses"]] == ["private", "internal"]
        assert public["letters"]["addresses"] == [dict(address="alice@one", writes_from=True)]
        assert group == dict(friends=dict(can_write=True, items=[dict(address="bob@two", state="friend")]))
    # Blocked: a letter of ours goes there all the same, but not where its key has changed too.
    for values, item in ((dict(blocked_at=NOW.isoformat()), dict(state="blocked", goes=True)), (dict(state="stopped"), dict(state="blocked")), (dict(blocked_at=None), dict(state="stopped")),
                         (dict(state="friend", nickname="Bob B.", remark="does the books"), dict(state="friend", called="Bob B.", note="does the books"))):
        with db.begin() as conn:
            conn.execute(models.mail_friends.update().values(**values))
        with db.connect() as conn:
            mail_box.describe(conn, {}, "alice", own=True, group=(group := {}))
            assert group["friends"]["items"] == [dict(address="bob@two", **item)]
