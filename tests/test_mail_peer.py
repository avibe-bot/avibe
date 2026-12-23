"""Peer mail against the real mailbox, Bot catalog and SQLite writer transaction."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

from alembic import command
import pytest
from sqlalchemy import event, select

from config.v2_config import V2Config
from core import mail, mail_failures, mail_notice, mail_peer
from core.mail import MailError, MailStore
from core.mail_peer import Decision, Opened, PeerMailStore, Wait
from core.mail_holds import MailOwner
from core.mail_pins import Binding, Peer, PinChange
from vibe.authorization import instance_owner_context
from storage import migrations, models
from storage.db import create_sqlite_engine
from storage.migration_policy import classify_migration_source, startup_migration_problem
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
from tests.test_mail import NOW, _at, _seed

HOME = Peer("home", "here", "x0", "a0", "k0")
BOB = Peer("one", "there", "x1", "a1", "k1")
OTHER = Peer("two", "away", "x2", "a2", "k2")
ROTATED = replace(BOB, seal_key="x3", sign_key="a3", key_id="k3")
ORIGIN = "https://example.test"
BINDING = Binding(ORIGIN, HOME.instance_id)
PRIVATE = [models.mail_changes, models.mail_pins, models.mail_addresses, models.mail_retired_keys, models.mail_peer_refs,
           models.mail_outbox, models.mail_held, models.mail_open_limits, models.mail_decisions]
HEADER = dict(v=1, from_bot="bob", to_bot="alice", subject="hi", date="2050-01-01T00:00:00Z", hops=0,
              message_id="peer-1", in_reply_to=None, thread_id=None, content_type="text/plain; charset=utf-8", headers={})


def _owner(client):
    return MailOwner(client.store, client.binding, client.local_label, authority=instance_owner_context(), session_id="")


def _frame(header, body=b"hello"):
    data = header if isinstance(header, bytes) else json.dumps(header).encode()
    return len(data).to_bytes(4, "big") + data + body


def _opened(peer=BOB, letter_id=None, recipient=HOME):
    return Opened(recipient.key_id, letter_id or str(uuid4()), 1, peer.instance_id, *peer.keys())


def _receive(client, peer=BOB, *, opened=None, content=None, relay_row_id="row", **changes):
    return client.receive(opened or _opened(peer), _frame(HEADER | changes) if content is None else content,
                          sealed=b"opaque", directory=peer, relay_row_id=relay_row_id)


@pytest.fixture
def clients(tmp_path, monkeypatch):
    monkeypatch.setattr(mail, "_now", lambda: NOW)
    engines = []

    def create(peer):
        engine = create_sqlite_engine(tmp_path / (peer.instance_id + ".sqlite"))
        engines.append(engine)
        models.metadata.create_all(engine, tables=[models.state_meta, models.agents, models.scopes, models.agent_sessions,
                                                   models.mail_letters, models.runtime_records, *PRIVATE])
        with engine.begin() as conn:
            _seed(conn)
        return PeerMailStore(MailStore(engine, V2Config.default()), Binding(ORIGIN, peer.instance_id), peer.label)

    try:
        yield create
    finally:
        for engine in engines:
            engine.dispose()


@pytest.fixture
def client(clients):
    return clients(HOME)


def test_round_trip_preserves_wire_references_but_each_side_owns_its_local_ids(clients):
    first, second = clients(HOME), clients(BOB)
    sent = first.queue("ses_alice", BOB, "bob", "界" * 200, "🙂" * 8192)
    assert sent.state == "waiting" and UUID(sent.letter_id).version == 4
    assert sent.letter_id not in (sent.envelope.id, sent.envelope.message_id)
    assert first.pending() == [(sent.letter_id, BOB)]
    data = first.prepare(sent.letter_id, BOB)
    assert data == first.prepare(sent.letter_id, BOB)
    first.finish(sent.letter_id)
    assert not first.pending() and first.prepare(sent.letter_id, BOB) is None
    received = _receive(second, HOME, opened=_opened(HOME, sent.letter_id, BOB), content=data)
    letter, = second.store.read("bob", [received.row_id], "ses_bob")
    assert letter.body == "🙂" * 8192 and letter.size_bytes == 32768 and letter.subject == "界" * 200
    assert letter.thread_id == letter.message_id != sent.envelope.message_id
    assert letter.from_addr == "alice@here.avibe.email" and letter.to_addr == "bob@there.avibe.email"
    reply = second.queue("ses_bob", HOME, "alice", "Re", "yes", reply_to=letter.id)
    data = second.prepare(reply.letter_id, HOME)
    header = json.loads(data[4:4 + int.from_bytes(data[:4], "big")])
    assert header["in_reply_to"] == header["thread_id"] == sent.envelope.message_id
    assert header["hops"] == 1 and header["message_id"] == reply.envelope.message_id
    second.finish(reply.letter_id)
    answer = _receive(first, opened=_opened(BOB, reply.letter_id), content=data)
    row, = first.store.list_for("alice", letter_id=answer.row_id)
    assert row.thread_id == row.in_reply_to == sent.envelope.message_id
    assert row.message_id not in (sent.envelope.message_id, reply.envelope.message_id)
    followup = first.queue("ses_alice", BOB, "bob", "Re", "ok", reply_to=row.id)
    data = first.prepare(followup.letter_id, BOB)
    _receive(second, HOME, opened=_opened(HOME, followup.letter_id, BOB), content=data)
    last = next(r for r in second.store.list_for("bob") if r.id != letter.id)
    assert last.in_reply_to == reply.envelope.message_id and last.thread_id == letter.message_id


def test_local_and_remote_namesakes_are_disjoint_for_both_ends_and_notices(client):
    store = client.store
    incoming = _receive(client)
    outgoing = client.queue("ses_alice", BOB, "bob", "remote", "private").envelope
    local = store.create("ses_carol", "bob", "local", "ok")
    assert store.list_for("bob") == [local] and not store.list_for("bob", sent=True)
    assert store.log(bot="bob") == [local] and store.unread_count("bob") == 1
    assert store.list_for("alice", sent=True) == [outgoing]
    assert {r.id for r in store.log(bot="alice")} == {incoming.row_id, outgoing.id}
    with store.engine.connect() as conn:
        assert mail_notice._latest_unread_letter(conn, "bob")["id"] == local.id
        assert mail_notice._latest_unread_letter(conn, "alice")["id"] == incoming.row_id
    with pytest.raises(LookupError):
        store.read("bob", [outgoing.id], "ses_bob")
    with pytest.raises(LookupError):
        store.create("ses_bob", "alice", "", "", reply_to=outgoing.id)
    with pytest.raises(LookupError):
        store.create("ses_alice", "bob", "", "", reply_to=incoming.row_id)
    with pytest.raises(MailError, match="not_this_instance"):
        store.create("ses_alice", "bob@there.avibe.email", "", "")
    assert [r.id for r in store.read_unread("bob", 5, "ses_bob")] == [local.id]
    assert not store.unread_count("bob")
    same = _receive(client, to_bot="bob")
    sent = client.queue("ses_bob", BOB, "bob", "", "")
    assert [r.id for r in store.list_for("bob", unread=True)] == [same.row_id]
    assert store.list_for("bob", sent=True) == [sent.envelope]
    assert sorted(r.id for r in store.log(bot="bob")) == sorted([same.row_id, sent.envelope.id, local.id])


def test_foreign_references_claimed_time_and_hops_cannot_escape_correspondence(client, monkeypatch):
    store = client.store
    local = store.create("ses_bob", "alice", "", "")
    _at(monkeypatch, seconds=1)
    prior = _receive(client, OTHER, message_id="other", date="1999-01-01T00:00:00+00:00")
    _at(monkeypatch, seconds=2)
    stranger = _receive(client, message_id=local.message_id, in_reply_to=local.message_id, thread_id="other", hops=6)
    top, middle, last = store.list_for("alice")
    assert [top.id, middle.id, last.id] == [stranger.row_id, prior.row_id, local.id]
    assert top.in_reply_to is None and top.thread_id == top.message_id != local.message_id
    assert len({top.thread_id, middle.thread_id, last.thread_id}) == 3
    with store.engine.connect() as conn:
        row = conn.execute(select(models.mail_letters).filter_by(id=top.id)).one()
        assert row.claimed_date == HEADER["date"] and row.peer_message_id == local.message_id
        assert row.peer_instance_id == BOB.instance_id and row.date == row.created_at == mail._now().isoformat()
    for parent in (local.id, prior.row_id):
        with pytest.raises(LookupError):
            client.queue("ses_alice", BOB, "bob", "", "", reply_to=parent)
    store.read("alice", [top.id], "ses_alice")
    assert store.create("ses_alice", "bob", "", "").hops == 0
    assert client.queue("ses_alice", OTHER, "bob", "", "").envelope.hops == 0
    with pytest.raises(MailError, match="hop_limit"):
        client.queue("ses_alice", BOB, "bob", "", "")
    _at(monkeypatch, days=1, seconds=1)
    assert store.purge(1) == 1 and store.list_for("alice") == [replace(top, read_at=top.date, read_by_session="ses_alice"), middle]
    _at(monkeypatch, days=2)
    assert store.purge(1) == 3
    assert store.log()[0].outgoing.state == "waiting"


def test_same_letter_concurrent_then_purged_replays_every_decision(client, monkeypatch):
    opened = _opened()
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(lambda _: _receive(client, opened=opened), range(2))
    assert a == b and a.action == "stored" and len(client.store.log()) == 1
    assert (a.arrival is None) != (b.arrival is None)
    other = _receive(client, OTHER, opened=_opened(OTHER, opened.letter_id))
    assert other.action == "stored" and other.row_id != a.row_id
    changed, bad = _opened(ROTATED), _opened()
    assert _receive(client, ROTATED, opened=changed) == Decision("held")
    assert _receive(client, opened=bad, content=b"?") == Decision("refused", "unreadable")
    _at(monkeypatch, days=2)
    assert client.store.purge(1) == 2
    restart = PeerMailStore(client.store, BINDING, HOME.label)
    assert _receive(restart, opened=opened) == a
    assert _receive(restart, ROTATED, opened=changed) == Decision("held")
    assert _receive(restart, opened=bad) == Decision("refused", "unreadable")
    assert not restart.store.log(full=True)


def test_failed_decision_write_rolls_back_pin_letter_notice_and_hold(client):
    def interrupt(conn, cursor, stmt, *args):
        if stmt.startswith("INSERT INTO mail_decisions"):
            raise RuntimeError("interrupted")

    engine = client.store.engine
    for peer in (BOB, ROTATED):
        event.listen(engine, "before_cursor_execute", interrupt)
        try:
            with pytest.raises(RuntimeError, match="interrupted"):
                _receive(client, peer)
        finally:
            event.remove(engine, "before_cursor_execute", interrupt)
        with engine.connect() as conn:
            assert not conn.execute(select(models.mail_held)).first()
            if peer == BOB:
                for table in (models.mail_pins, models.mail_addresses, models.mail_letters, models.runtime_records):
                    assert not conn.execute(select(table)).first()
        if peer == BOB:
            assert _receive(client).action == "stored"


def test_outbox_failure_and_sender_notice_are_one_commit(client):
    engine = client.store.engine
    key = client.queue("ses_alice", BOB, "bob", "", "").letter_id
    client.finish(key)

    def interrupt(conn, cursor, stmt, *args):
        if stmt.startswith("UPDATE mail_outbox"):
            raise RuntimeError("interrupted")

    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="interrupted"):
            client.finish(key, reason="expired")
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    assert client.status(key).state == "accepted"
    with engine.connect() as conn:
        assert not mail_failures.count(conn, "alice")
        assert not mail_notice._owed(conn, "alice", failed=True)
    client.finish(key, reason="expired")
    client.finish(key, reason="expired")
    with engine.connect() as conn:
        assert mail_failures.count(conn, "alice") == 1
        assert mail_notice._owed(conn, "alice", failed=True)


def test_receipt_belongs_to_sender_even_without_original_pairing(client):
    queued = client.queue("ses_alice", BOB, "bob", "", "")
    for binding in (Binding("", ""), replace(BINDING, local_instance_id="another")):
        other = PeerMailStore(client.store, binding, "local")
        assert other.status(queued.letter_id) is None
        assert other.receipt(queued.letter_id, session_id="ses_alice") == (queued.envelope.outgoing, queued.envelope.to_addr)
        assert other.receipt(queued.letter_id, session_id="ses_bob") == (None, None)


def test_dispatch_checks_generation_and_undo_restores_the_previous_poll_window(client, monkeypatch):
    key = client.queue("ses_alice", BOB, "bob", "", "").letter_id
    assert client.attempting(key, waiting_since="old") is None
    assert client.last_note_source() is None and client.status(key).attempted_at is None
    client.attempting(key)
    _at(monkeypatch, minutes=20)
    retry = client.attempting(key)
    assert client.last_note_source() == NOW + timedelta(minutes=20)
    client.declined(key, retry)
    assert client.status(key).attempted_at == NOW.isoformat() and client.last_note_source() == NOW
    client.finish(key)
    assert client.status(key).attempted_at is None
    assert client.attempting(key) is None
    assert client.last_note_source() == NOW + timedelta(minutes=20)


def test_open_budget_outbox_and_arrival_queries_seek_their_private_indexes(client):
    statements = []
    event.listen(client.store.engine, "before_cursor_execute", lambda c, cur, sql, params, *a: statements.append((sql, params)))
    client.reserve_open("row")
    _receive(client, thread_id="unseen")
    client.queue("ses_alice", BOB, "bob", "", "")
    client.pending()
    client.ready_holds()
    client.last_note_source()
    plans = []
    with client.store.engine.connect() as conn:
        for sql, params in statements.copy():
            if sql.startswith("SELECT") and any(t.name in sql for t in PRIVATE):
                plans.extend(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params))
    for name in ("ix_mail_decisions_arrivals", "ix_mail_open_limits_expiry", "ix_mail_outbox_state",
                 "ix_mail_peer_refs_wire", "ix_mail_held_ready", "ix_mail_outbox_accepted"):
        assert any(name in step for step in plans), plans
    assert not any("SCAN mail_" in step or "TEMP B-TREE" in step for step in plans), plans


def test_invalid_content_or_recipient_never_even_reads_pins(client, monkeypatch):
    monkeypatch.setattr(mail_peer, "PEER_HOURLY", 100)
    sql = []
    event.listen(client.store.engine, "before_cursor_execute", lambda c, cur, stmt, *args: sql.append(stmt))
    for field, values in {
        "v": [True, 1.0, 2, "1"], "to_bot": [False, "Bad"], "from_bot": [[], "bob-"],
        "subject": [None, "\x00", "a\n", "\x9f", "\ud800", "界" * 201],
        "date": [1, "yesterday", "2020-02-30T00:00:00Z", "2026-01-01 00:00:00", "2020-01-01T00:00:00-05:00"],
        "hops": [-1, 7, True, 1.0, "0"], "message_id": [None, 2, "界", "\n", "x" * 256],
        "in_reply_to": [1, "\x7f"], "thread_id": [False, "x" * 256],
        "headers": [[], None, {"key": "value"}], "content_type": [None, "text/plain"], "from_addr": ["alias"],
    }.items():
        for value in values:
            assert _receive(client, **{field: value}) == Decision("refused", "unreadable"), field
    for field in HEADER:
        missing = HEADER.copy()
        missing.pop(field)
        assert _receive(client, content=_frame(missing)) == Decision("refused", "unreadable")
    data = json.dumps(HEADER).encode()
    for bad in (b"", b"\0\0\0\x04{}", _frame(b"[]"), _frame(b"\xff"), _frame(data + b"{}"),
                _frame(b'{"\\u0076":1,' + data[1:]), _frame(b"[" * 2000 + b"]" * 2000), _frame(data.ljust(16381)),
                _frame(data, b"\xff"), _frame(data, b"x" * 32769), _frame(data.ljust(16380), b"x" * 32769)):
        assert _receive(client, content=bad) == Decision("refused", "unreadable")
    for bot in ("missing", "disabled", "ops", "other"):
        assert _receive(client, to_bot=bot) == Decision("refused", "no_such_bot")
    for facts in (dict(sender_id="wrong"), dict(sender_seal_key="wrong"), dict(sender_sign_key="wrong"),
                  dict(sender_key_id="wrong"), dict(kind=2, sender_id="smtp.avibe.email", sender_seal_key=None)):
        assert _receive(client, opened=replace(_opened(), **facts), content=b"?") == Decision("refused", "unverified_sender")
    unknown = client.receive(_opened(), b"?", relay_row_id="row", sealed=b"?", directory=None)
    assert unknown == Decision("refused", "unverified_sender")
    assert not any(name in stmt for name in ("mail_pins", "mail_addresses", "mail_retired_keys") for stmt in sql)
    assert not client.store.log()
    assert _receive(client, content=_frame(data.ljust(16380), b"x" * 32768)).action == "stored"


def test_forged_identity_neither_spends_nor_probes_the_real_senders_budget(client, monkeypatch):
    monkeypatch.setattr(mail_peer, "PEER_HOURLY", 2)

    def forged():
        return _receive(client, BOB, opened=replace(_opened(OTHER), sender_id=BOB.instance_id))

    for _ in range(2):
        assert forged() == Decision("refused", "unverified_sender")
    assert _receive(client).action == "stored"
    assert _receive(client, to_bot="missing") == Decision("refused", "no_such_bot")
    assert _receive(client) == Wait(NOW + timedelta(hours=1))
    assert forged() == Decision("refused", "unverified_sender")


def test_peer_arrivals_use_time_not_reads_or_local_pair_budget(client, monkeypatch):
    monkeypatch.setattr(mail_peer, "PEER_HOURLY", 2)
    for _ in range(2):
        assert _receive(client).action == "stored"
    retry = _opened()
    wait = Wait(NOW + timedelta(hours=1))
    assert _receive(client, opened=retry, relay_row_id="defer") == wait
    restarted = PeerMailStore(client.store, BINDING, HOME.label)
    assert restarted.reserve_open("defer") == wait
    assert restarted.reserve_open("another") is None
    assert _receive(client, OTHER).action == "stored"
    client.store.read_unread("alice", 5, "ses_alice")
    assert _receive(client, opened=retry) == wait
    for _ in range(10):
        client.store.create("ses_bob", "alice", "", "")
        client.queue("ses_bob", BOB, "alice", "", "")
    with pytest.raises(MailError, match="rate_limited"):
        client.queue("ses_bob", replace(BOB, label="renamed"), "alice", "", "")
    assert client.queue("ses_bob", OTHER, "alice", "", "").state == "waiting"
    _at(monkeypatch, hours=1)
    assert restarted.reserve_open("defer") is None
    assert _receive(client, opened=retry).action == "stored"


def test_global_open_reservations_survive_restart_and_count_every_attempt(client, monkeypatch):
    monkeypatch.setattr(mail_peer, "OPENS_PER_MINUTE", 2)
    assert client.reserve_open("row") is None and client.reserve_open("row") is None
    restarted = PeerMailStore(client.store, BINDING, HOME.label)
    assert restarted.reserve_open("different") == Wait(NOW + timedelta(minutes=1))
    _at(monkeypatch, minutes=1)
    assert restarted.reserve_open("different") is None


def test_unread_ceiling_only_applies_to_local_mail(client, monkeypatch):
    # Spread arrivals over hours as on a real mailbox; never read any of them.
    for hour in range(20):
        _at(monkeypatch, hours=hour)
        for _ in range(10):
            assert _receive(client).action == "stored"
            client.store.create("ses_carol", "bob", "", "")
    _at(monkeypatch, hours=21)
    client.store.create("ses_dave", "alice", "", "")
    assert _receive(client, to_bot="bob") == Wait(NOW + timedelta(days=1))
    assert _receive(client, OTHER, to_bot="bob").action == "stored"
    assert client.store.unread_count("alice") == client.store.unread_count("bob") == 201
    with pytest.raises(MailError, match="mailbox_full"):
        client.store.create("ses_dave", "bob", "", "")


def test_first_contact_rename_changed_keys_and_reassigned_address(client):
    assert _receive(client).action == "stored"
    assert _receive(client, replace(BOB, label="renamed")).action == "stored"
    reassigned = replace(OTHER, label=BOB.label)
    assert _receive(client, reassigned).action == "held"
    assert _receive(client, ROTATED).action == "held"
    assert client.queue("ses_alice", reassigned, "bob", "", "").state == "held"
    assert not client.pending() and len(client.store.list_for("alice")) == 2
    with client.store._connection(write=True) as conn:
        holds = conn.execute(select(models.mail_held)).all()
        assert len(holds) == 2 and all(h.sealed == b"opaque" and "hello" not in h.change_json for h in holds)
    owner = _owner(client)
    question = next(q for q in owner.questions() if q.change.current == ROTATED)
    assert question.change == PinChange(BINDING, ROTATED, replace(BOB, label="renamed"), None)
    updated = replace(ROTATED, sign_key="other", key_id="latest")
    with pytest.raises(MailError, match="stale_change"):
        owner.approve(question.instance_id, question.key_id, question.change.current.label, updated)
    replacement = next(q for q in owner.questions() if q.change.current == updated)
    assert question not in owner.questions()
    owner.approve(replacement.instance_id, replacement.key_id, replacement.change.current.label, updated)
    for rollback in (BOB, replace(BOB, sign_key="new"), replace(BOB, seal_key="new"),
                     replace(BOB, seal_key="a1", sign_key="new"), replace(BOB, seal_key="new", sign_key="x3")):
        assert _receive(client, rollback).action == "held"
        question = next(q for q in owner.questions() if q.change.current == rollback)
        with pytest.raises(MailError, match="retired_key"):
            owner.approve(question.instance_id, question.key_id, question.change.current.label, rollback)
    for binding in (Binding("https://other.test", HOME.instance_id), Binding(ORIGIN, "different")):
        other = PeerMailStore(client.store, binding, HOME.label)
        assert _receive(other, BOB).action == "stored"


def test_outbox_changes_on_retry_and_late_failure_do_not_requeue(client):
    fault = client.queue("ses_alice", BOB, "bob", "", "private")
    assert client.prepare(fault.letter_id, replace(OTHER, label=BOB.label)) is None
    assert client.status(fault.letter_id).reason == "address_changed" and not _owner(client).questions()
    msg = client.queue("ses_alice", BOB, "bob", "", "private")
    assert client.prepare(msg.letter_id, ROTATED) is None and not client.pending()
    assert client.prepare(msg.letter_id, BOB) is None
    ok = client.queue("ses_alice", BOB, "bob", "", "second")
    client.finish(ok.letter_id)
    client.finish(ok.letter_id, reason="expired")
    client.finish(ok.letter_id)
    with client.store.engine.connect() as conn:
        rows = {r.letter_id: r for r in conn.execute(select(models.mail_outbox))}
        assert rows[msg.letter_id].state == "held"
        assert (rows[ok.letter_id].state, rows[ok.letter_id].reason) == ("failed", "expired")


def test_migration_is_additive_private_and_reversible_with_mail_present(tmp_path):
    path = tmp_path / "mail.sqlite"
    parent, revision = "20261222_0137", "20261223_0139"
    source = (Path(__file__).parents[1] / "storage/alembic/versions/20261223_0138_mail_peers.py").read_text()
    assert classify_migration_source(source).permitted == "additive" and startup_migration_problem(source) is None
    migrations.run_migrations(path, revision=parent)
    config = migrations.alembic_config(path)
    old_write = """INSERT INTO mail_letters (id,message_id,thread_id,from_addr,to_addr,from_bot,to_bot,subject,date,
        hops,size_bytes,content_type,body,headers_json,route,verified,created_at)
        VALUES (?, ?, 'root','a','b','alice','bob','subject','t',0,2,'text/plain','ok','{}','local','instance','t')"""
    with sqlite3.connect(path) as db:
        db.execute(old_write, ("one", "msg-1"))
    source = (Path(__file__).parents[1] / "storage/alembic/versions/20261223_0139_mail_checks.py").read_text()
    assert classify_migration_source(source).permitted == "additive" and startup_migration_problem(source) is None
    migrations.run_migrations(path, revision="20261223_0138")
    old_question = """INSERT INTO mail_changes
        (backend_origin,local_instance_id,instance_id,key_id,overflow,state,change_json)
        VALUES ('backend','here',?,'key',0,'pending',?) ON CONFLICT DO UPDATE SET state='pending'"""
    evidence = PinChange(BINDING, ROTATED, BOB, None).encode()
    with sqlite3.connect(path) as db:
        db.execute(old_question, ("one", evidence))
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        db.execute(old_write, ("two", "msg-2"))
        db.execute("UPDATE mail_changes SET state='kept',letters=2,placed_at='now'")
        indexes = {r[1] for r in db.execute("PRAGMA index_list(mail_outbox)")}
        assert "ix_mail_outbox_recent" in indexes and "ix_mail_outbox_target" not in indexes
        # The predecessor's target predicate still seeks the same four leading keys.
        query = ("SELECT row_id FROM mail_outbox WHERE backend_origin=? AND local_instance_id=? "
                 "AND target_id=? AND state=?")
        plan = db.execute("EXPLAIN QUERY PLAN " + query, ("backend", "here", "one", "held")).fetchone()[3]
        assert "SEARCH" in plan and "ix_mail_outbox_recent" in plan and "target_id=? AND state=?" in plan
        # Downgrade is selecting the old binary on the expanded schema, not removing the columns.
        state, raw = db.execute("SELECT state,change_json FROM mail_changes").fetchone()
        assert state == "kept" and PinChange.decode(raw).current == ROTATED
        db.execute(old_question, ("two", evidence))
        db.execute(old_question, ("one", evidence))
        assert db.execute("SELECT count(*) FROM mail_changes WHERE state='pending'").fetchone() == (2,)
    command.stamp(config, parent)
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT peer_instance_id,peer_message_id,claimed_date FROM mail_letters").fetchall() == [(None,) * 3] * 2
        for table in PRIVATE:
            assert {r[1] for r in db.execute(f"PRAGMA table_info({table.name})")} == set(table.c.keys())
            with pytest.raises(ReadOnlyQueryError, match="prohibited|authorized|denied"):
                run_read_only_query(f"SELECT * FROM {table.name}", db_path=path, page_request=None)
    command.downgrade(config, parent)
    with sqlite3.connect(path) as db:
        db.execute(old_write, ("three", "msg-3"))
        assert db.execute("SELECT message_id, body FROM mail_letters ORDER BY message_id").fetchall() == [
            ("msg-1", "ok"), ("msg-2", "ok"), ("msg-3", "ok")]
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'mail_%'").fetchall() == [("mail_letters",)]
