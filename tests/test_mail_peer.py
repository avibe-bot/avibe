"""Peer mail against the real mailbox, Bot catalog and SQLite writer transaction."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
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
from tests.test_mail import NOW, _at, _history, _read_letters, _seed, _unread

HOME = Peer("home", "here", "x0", "a0", "k0")
BOB = Peer("one", "there", "x1", "a1", "k1")
OTHER = Peer("two", "away", "x2", "a2", "k2")
ROTATED = replace(BOB, seal_key="x3", sign_key="a3", key_id="k3")
ORIGIN = "https://example.test"
BINDING = Binding(ORIGIN, HOME.instance_id)
PRIVATE = [models.mail_changes, models.mail_pins, models.mail_addresses, models.mail_retired_keys, models.mail_peer_refs,
           models.mail_outbox, models.mail_held, models.mail_open_limits, models.mail_decisions, models.mail_known, models.mail_sending]
REQUEST = "1d5894ab-1524-454c-a47f-43ec7c3bf431"
HEADER = dict(v=2, type="letter", **{"from": "bob", "to": "alice"}, from_avibe="there",
              request=REQUEST, receipt="A" * 43, letter=None, head=None, subject="hi", date="2050-01-01T00:00:00Z", hops=0,
              message_id="peer-1", in_reply_to=None, thread_id=None, content_type="text/plain; charset=utf-8", headers={})


def _friend(conn, peer, binding=BINDING, state="friend"):
    from sqlalchemy.dialects.sqlite import insert

    conn.execute(insert(models.mail_friends).values(**asdict(binding), **asdict(peer), request=REQUEST, state=state)
                 .on_conflict_do_update(set_={**asdict(peer), "state": state}))


def _owner(client):
    return MailOwner(client.store, client.binding, client.local_label, authority=instance_owner_context(), session_id="")


def _frame(header, body=b"hello"):
    data = header if isinstance(header, bytes) else json.dumps(header).encode()
    return len(data).to_bytes(4, "big") + data + body


def _opened(peer=BOB, letter_id=None, recipient=HOME):
    return Opened(recipient.key_id, letter_id or str(uuid4()), 1, peer.instance_id, *peer.keys())


def _from_friend(client, peer=BOB, **options):
    """Set up an authorized friend for a local storage test."""
    with client.store.engine.begin() as conn:
        _friend(conn, peer, client.binding)
    return _receive(client, peer, **options)


def _legacy_hold(client, peer, *, opened=None, sealed=b"opaque", dropped=False):
    """Seed the pre-upgrade sealed row and its decision. New arrivals never create holds."""
    from core import mail_holds, mail_pins

    opened = opened or _opened(peer)
    scope = asdict(client.binding)
    with client.store.engine.begin() as conn:
        _friend(conn, peer, client.binding)
        mail_pins.remember_local(conn, client.binding, client.local_label)
        change = mail_pins.snapshot(conn, client.binding, peer)
        if not mail_pins.blocked(conn, client.binding, peer.instance_id):
            mail_pins.ask(conn, change)
        key = dict(**scope, sender_id=peer.instance_id, recipient_key_id=opened.recipient_key_id,
                   letter_id=opened.letter_id)
        now = mail._now()
        if dropped:
            changes = models.mail_changes
            conn.execute(changes.update().filter_by(**scope, instance_id=peer.instance_id).values(overflow=changes.c.overflow + 1))
        else:
            aging = mail_pins.blocked(conn, client.binding, peer.instance_id)
            conn.execute(models.mail_held.insert().values(
                **key, sealed=sealed, change_json=change.encode(), arrived_at=now.isoformat(),
                state="aging" if aging else "pending", expires_at=(now + mail_holds.RETENTION).isoformat() if aging else None,
            ))
        conn.execute(models.mail_decisions.insert().values(
            **key, kind=1, sender_key_id=peer.key_id, action="dropped" if dropped else "held", charged_at=now.isoformat(),
        ))
    return _receive(client, peer, opened=opened)


def _receive(client, peer=BOB, *, opened=None, content=None, relay_row_id="row", **changes):
    if "to_bot" in changes:
        changes["to"] = changes.pop("to_bot")
    return client.receive(opened or _opened(peer), _frame(HEADER | changes) if content is None else content,
                          relay_row_id=relay_row_id)


@pytest.fixture
def clients(tmp_path, monkeypatch):
    monkeypatch.setattr(mail, "_now", lambda: NOW)
    engines = []

    def create(peer):
        engine = create_sqlite_engine(tmp_path / (peer.instance_id + ".sqlite"))
        engines.append(engine)
        models.metadata.create_all(engine, tables=[models.state_meta, models.agents, models.scopes, models.agent_sessions,
                                                   models.mail_letters, models.runtime_records, models.mail_friends,
                                                   models.agent_messages, models.mail_numbers, models.mail_friend_work, *PRIVATE])
        with engine.begin() as conn:
            _seed(conn)
            for other in (HOME, BOB, OTHER):
                if other != peer:
                    _friend(conn, other, Binding(ORIGIN, peer.instance_id))
        return PeerMailStore(MailStore(engine, V2Config.default()), Binding(ORIGIN, peer.instance_id), peer.label)

    try:
        yield create
    finally:
        for engine in engines:
            engine.dispose()


@pytest.fixture
def client(clients):
    return clients(HOME)


def test_restored_pre_attempt_sender_retries_same_identity_after_an_answer(clients):
    first, second = clients(HOME), clients(BOB)
    sent = first.queue("ses_alice", BOB, "bob", "", "original")
    data = first.prepare(sent.letter_id, BOB)
    # The sender has only the pre-attempt snapshot. The recipient already read the letter.
    received = _receive(second, HOME, opened=_opened(HOME, sent.letter_id, BOB), content=data)
    _read_letters(second.store, "bob", received.row_id)
    reply = second.queue("ses_bob", HOME, "alice", "", "answer", reply_to=received.row_id)
    assert _receive(first, opened=_opened(BOB, reply.letter_id), content=second.prepare(reply.letter_id, HOME)).row_id
    assert first.pending() == [(sent.letter_id, BOB, False)]
    again = first.prepare(sent.letter_id, BOB)
    assert again == data
    replay = _receive(second, HOME, opened=_opened(HOME, sent.letter_id, BOB), content=again)
    assert not replay.arrival and replay.receipt == received.receipt
    assert [r.id for r in _history(second.store, "bob")] == [received.row_id]


def test_round_trip_preserves_wire_references_but_each_side_owns_its_local_ids(clients):
    first, second = clients(HOME), clients(BOB)
    sent = first.queue("ses_alice", BOB, "bob", "界" * 200, "🙂" * 8192)
    assert sent.state == "waiting" and UUID(sent.letter_id).version == 4
    assert sent.letter_id not in (sent.envelope.id, sent.envelope.message_id)
    assert first.pending() == [(sent.letter_id, BOB, False)]
    data = first.prepare(sent.letter_id, BOB)
    assert data == first.prepare(sent.letter_id, BOB)
    first.finish(sent.letter_id)
    assert not first.pending() and first.prepare(sent.letter_id, BOB) is None
    received = _receive(second, HOME, opened=_opened(HOME, sent.letter_id, BOB), content=data)
    letter, = _read_letters(second.store, "bob", received.row_id)
    assert letter.body == "🙂" * 8192 and letter.size_bytes == 32768 and letter.subject == "界" * 200
    assert letter.thread_id == letter.message_id != sent.envelope.message_id
    assert letter.from_addr == "alice@here.avibe.email" and letter.to_addr == "bob@there.avibe.email"
    reply = second.queue("ses_bob", HOME, "alice", "Re", "yes", reply_to=letter.id)
    data = second.prepare(reply.letter_id, HOME)
    header = json.loads(data[4:4 + int.from_bytes(data[:4], "big")])
    assert "number" not in header and "answers" not in header
    assert header["in_reply_to"] == header["thread_id"] == sent.envelope.message_id
    assert header["hops"] == 1 and header["message_id"] == reply.envelope.message_id
    second.finish(reply.letter_id)
    answer = _receive(first, opened=_opened(BOB, reply.letter_id), content=data)
    row, = _history(first.store, "alice")
    assert row.id == answer.row_id
    assert row.thread_id == row.in_reply_to == sent.envelope.message_id
    assert row.message_id not in (sent.envelope.message_id, reply.envelope.message_id)
    _read_letters(first.store, "alice", row.id)
    followup = first.queue("ses_alice", BOB, "bob", "Re", "ok", reply_to=row.id)
    data = first.prepare(followup.letter_id, BOB)
    _receive(second, HOME, opened=_opened(HOME, followup.letter_id, BOB), content=data)
    last = next(r for r in _history(second.store, "bob") if r.id != letter.id)
    assert last.in_reply_to == reply.envelope.message_id and last.thread_id == letter.message_id


def test_local_and_remote_namesakes_are_disjoint_for_both_ends_and_notices(client):
    store = client.store
    incoming = _receive(client)
    outgoing = client.queue("ses_alice", BOB, "bob", "remote", "private").envelope
    assert not store.log(bot="bob") and not _unread(store, "bob")
    assert [r.id for r in _history(store, "alice", "outgoing")] == [outgoing.id]
    assert {r.id for r in store.log(bot="alice")} == {incoming.row_id, outgoing.id}
    with store.engine.connect() as conn:
        assert mail_notice._latest_unread_letter(conn, "bob") is None
        assert mail_notice._latest_unread_letter(conn, "alice")["id"] == incoming.row_id
    with pytest.raises(LookupError):
        _read_letters(store, "bob", incoming.row_id)
    with pytest.raises(LookupError):
        client.queue("ses_bob", BOB, "alice", "", "answer", reply_to=outgoing.id)
    same = _receive(client, to_bot="bob")
    sent = client.queue("ses_bob", BOB, "bob", "", "letter")
    assert [r.id for r in _read_letters(store, "bob")] == [same.row_id]
    assert [r.id for r in _history(store, "bob", "outgoing")] == [sent.envelope.id]
    assert sorted(r.id for r in store.log(bot="bob")) == sorted([same.row_id, sent.envelope.id])


def test_foreign_references_claimed_time_and_hops_cannot_escape_correspondence(client, monkeypatch):
    store = client.store
    # A historical local row has no peer reference or local number.
    with store.engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO mail_letters(id,message_id,thread_id,from_addr,to_addr,from_bot,to_bot,subject,date,hops,"
                             "size_bytes,content_type,body,headers_json,route,verified,created_at) VALUES "
                             "('old','old@local','old@local','bob','alice','bob','alice','',?,0,3,'text/plain','old','{}','local','local',?)",
                             (NOW.isoformat(), NOW.isoformat()))
    local, = store.log()
    _at(monkeypatch, seconds=1)
    prior = _receive(client, OTHER, message_id="other", date="1999-01-01T00:00:00+00:00")
    _at(monkeypatch, seconds=2)
    stranger = _receive(client, message_id=local.message_id, in_reply_to=local.message_id, thread_id="other", hops=6)
    top, middle, last = store.log(bot="alice")
    assert [top.id, middle.id, last.id] == [stranger.row_id, prior.row_id, local.id]
    assert top.in_reply_to is None and top.thread_id == top.message_id != local.message_id
    assert len({top.thread_id, middle.thread_id, last.thread_id}) == 3
    with store.engine.connect() as conn:
        row = conn.execute(select(models.mail_letters).filter_by(id=top.id)).one()
        assert row.claimed_date == HEADER["date"] and row.peer_message_id == local.message_id
        assert row.peer_instance_id == BOB.instance_id and row.date == row.created_at == mail._now().isoformat()
    with pytest.raises(MailError, match="reply_address") as exc:
        client.preflight("ses_alice", mail.Address("bob", BOB.label), "", "answer", reply_to=local.id)
    assert exc.value.details == {"to": "bob@there.avibe.email"}
    with pytest.raises(LookupError):
        client.preflight("ses_carol", mail.Address("bob", BOB.label), "", "answer", reply_to=local.id)
    for parent in (local.id, prior.row_id):
        with pytest.raises(LookupError):
            client.queue("ses_alice", BOB, "bob", "", "letter", reply_to=parent)
    _read_letters(store, "alice", top.id)
    assert client.queue("ses_alice", OTHER, "bob", "", "letter").envelope.hops == 0
    assert client.queue("ses_alice", BOB, "bob", "", "letter").envelope.hops == 0
    with pytest.raises(MailError, match="hop_limit"):
        client.queue("ses_alice", BOB, "bob", "", "letter", reply_to=top.id)
    _at(monkeypatch, days=1, seconds=1)
    assert store.purge(1) == 1 and _history(store, "alice") == [replace(top, read_at=top.date, read_by_session="ses_alice"), middle]
    _at(monkeypatch, days=2)
    assert store.purge(1) == 2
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
    assert _receive(client, ROTATED, opened=changed) == Decision("refused", "unreadable")
    assert _receive(client, opened=bad, content=b"?") == Decision("refused", "unreadable")
    with client.store.engine.connect() as conn:
        assert set(conn.scalars(select(models.mail_numbers.c.row_id))) == {a.row_id, other.row_id}
        last = max(conn.scalars(select(models.mail_numbers.c.number)))
    _at(monkeypatch, days=2)
    assert client.store.purge(1) == 2
    restart = PeerMailStore(client.store, BINDING, HOME.label)
    assert _receive(restart, opened=opened) == a
    assert _receive(restart, ROTATED, opened=changed) == Decision("refused", "unreadable")
    assert _receive(restart, opened=bad) == Decision("refused", "unreadable")
    assert not restart.store.log(full=True)
    with client.store.engine.connect() as conn:
        assert not conn.execute(select(models.mail_numbers)).first()
    fresh = restart.queue("ses_alice", BOB, "bob", "", "new")
    with client.store.engine.connect() as conn:
        number, row_id, end = conn.execute(select(models.mail_numbers)).one()
        assert number > last and row_id == fresh.envelope.id and end is None


def test_failed_decision_write_rolls_back_pin_letter_notice_and_hold(client):
    def interrupt(conn, cursor, stmt, *args):
        if stmt.startswith("INSERT INTO mail_decisions"):
            raise RuntimeError("interrupted")

    engine = client.store.engine
    for peer in (BOB, ROTATED):
        event.listen(engine, "before_cursor_execute", interrupt)
        try:
            with pytest.raises(RuntimeError, match="interrupted"):
                _from_friend(client, peer)
        finally:
            event.remove(engine, "before_cursor_execute", interrupt)
        with engine.connect() as conn:
            assert not conn.execute(select(models.mail_held)).first()
            if peer == BOB:
                assert conn.exec_driver_sql("SELECT seq FROM sqlite_sequence WHERE name='agent_messages'").scalar() is None
                for table in (models.mail_pins, models.mail_addresses, models.mail_letters, models.mail_numbers, models.runtime_records):
                    assert not conn.execute(select(table)).first()
        if peer == BOB:
            assert _receive(client).action == "stored"


def test_outbox_failure_and_sender_notice_are_one_commit(client):
    engine = client.store.engine
    key = client.queue("ses_alice", BOB, "bob", "", "letter").letter_id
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


def test_note_flushes_without_loading_the_envelope_and_releases_the_pool(client, monkeypatch):
    from types import SimpleNamespace

    key = client.queue("ses_alice", BOB, "bob", "", "letter").letter_id
    assert client.save_seal(key, BOB, b"sealed") and client.attempting(key, b"sealed")
    monkeypatch.setattr(mail, "sys", SimpleNamespace(platform="darwin"))
    sql = []
    event.listen(client.store.engine, "before_cursor_execute", lambda c, cur, stmt, *args: sql.append(stmt))
    client.finish(key, reason="refused")
    write = next(i for i, stmt in enumerate(sql) if stmt.startswith("UPDATE mail_outbox"))
    assert "PRAGMA fullfsync=ON" in sql[:write] and "PRAGMA fullfsync=OFF" in sql[write:]
    assert not any("mail_outbox.sealed" in stmt for stmt in sql if stmt.startswith("SELECT"))


def test_interrupted_flush_restore_evicts_the_connection(client, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(mail, "sys", SimpleNamespace(platform="darwin"))
    engine = client.store.engine

    def interrupt(stmt):
        if stmt == "PRAGMA fullfsync=OFF":
            raise GeneratorExit
        return execute(stmt)

    evicted = []
    event.listen(engine, "invalidate", lambda *args: evicted.append(True))
    with pytest.raises(GeneratorExit), mail.transaction(engine, durable=True) as conn:
        # Interrupt before SQLAlchemy takes responsibility for the statement.
        execute = conn.exec_driver_sql
        monkeypatch.setattr(conn, "exec_driver_sql", interrupt)
    assert evicted


def test_receipt_belongs_to_sender_even_without_original_pairing(client):
    queued = client.queue("ses_alice", BOB, "bob", "", "letter")
    for binding in (Binding("", ""), replace(BINDING, local_instance_id="another")):
        other = PeerMailStore(client.store, binding, "local")
        assert other.status(queued.letter_id) is None
        assert other.receipt(queued.letter_id, session_id="ses_alice") == (queued.envelope.outgoing, queued.envelope.to_addr)
        assert other.receipt(queued.letter_id, session_id="ses_bob") == (None, None)


def test_dispatch_checks_generation_and_undo_restores_the_previous_poll_window(client, monkeypatch):
    key = client.queue("ses_alice", BOB, "bob", "", "letter").letter_id
    assert client.save_seal(key, BOB, b"sealed")
    assert client.attempting(key, b"other") is None
    assert client.attempting(key, b"sealed", waiting_since="old") is None
    assert client.last_note_source() is None and client.status(key).attempted_at is None
    client.attempting(key, b"sealed")
    _at(monkeypatch, minutes=20)
    retry = client.attempting(key, b"sealed")
    assert client.last_note_source() == NOW + timedelta(minutes=20)
    client.declined(key, retry)
    assert client.status(key).attempted_at == NOW.isoformat() and client.last_note_source() == NOW
    client.finish(key)
    assert client.status(key).attempted_at is None
    assert client.attempting(key, b"sealed") is None
    assert client.last_note_source() == NOW + timedelta(minutes=20)


def test_open_budget_outbox_and_arrival_queries_seek_their_private_indexes(client):
    statements = []
    event.listen(client.store.engine, "before_cursor_execute", lambda c, cur, sql, params, *a: statements.append((sql, params)))
    client.reserve_open("row")
    _receive(client, thread_id="unseen")
    client.queue("ses_alice", BOB, "bob", "", "letter")
    client.pending()
    client.expire_waiting()
    client.expire_acceptances()
    client.ready_holds()
    client.last_note_source()
    assert not any("mail_outbox.sealed" in sql for sql, _ in statements if sql.startswith("SELECT"))
    plans = []
    with client.store.engine.connect() as conn:
        for sql, params in statements.copy():
            if sql.startswith("SELECT") and any(t.name in sql for t in PRIVATE):
                plans.extend(r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params))
    for name in ("ix_mail_decisions_sender", "ix_mail_decisions_letter", "ix_mail_open_limits_expiry", "ix_mail_outbox_state",
                 "ix_mail_peer_refs_wire", "ix_mail_held_ready", "ix_mail_outbox_accepted"):
        assert any(name in step for step in plans), plans
    assert not any("SCAN mail_" in step or "TEMP B-TREE" in step for step in plans), plans


def test_invalid_content_or_recipient_never_even_reads_pins(client, monkeypatch):
    monkeypatch.setattr(mail_peer, "PEER_HOURLY", 100)
    sql = []
    event.listen(client.store.engine, "before_cursor_execute", lambda c, cur, stmt, *args: sql.append(stmt))
    for field, values in {
        "v": [True, 2.0, 1, "2"], "to": [False, "Bad"], "from": [[], "bob-", "Bad"],
        "request": [1, "x", REQUEST.upper()], "receipt": [None, "a" * 43], "type": ["other", []],
        "head": [False, {}], "letter": [REQUEST], "from_avibe": [False, "Bad"],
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
        assert _receive(client, to_bot=bot) == Decision("refused", "refused")
    for facts in (dict(sender_id="wrong"), dict(sender_seal_key="wrong"), dict(sender_sign_key="wrong"),
                  dict(sender_key_id="wrong"), dict(kind=2, sender_id="smtp.avibe.email", sender_seal_key=None)):
        reason = "refused" if facts.get("sender_id") == "wrong" else "unreadable"
        assert _receive(client, opened=replace(_opened(), **facts), content=b"?") == Decision("refused", reason)
    unknown = client.receive(_opened(), b"?", relay_row_id="row")
    assert unknown == Decision("refused", "unreadable")
    assert not any(name in stmt for name in ("mail_pins", "mail_addresses", "mail_retired_keys") for stmt in sql)
    assert not client.store.log()
    assert _receive(client, content=_frame(data.ljust(16380), b"x" * 32768)).action == "stored"


def test_forged_identity_neither_spends_nor_probes_the_real_senders_budget(client, monkeypatch):
    monkeypatch.setattr(mail_peer, "PEER_HOURLY", 2)

    def forged():
        return _receive(client, BOB, opened=replace(_opened(OTHER), sender_id=BOB.instance_id))

    for _ in range(2):
        assert forged() == Decision("refused", "unreadable")
    assert _receive(client).action == "stored"
    assert _receive(client, to_bot="missing") == Decision("refused", "refused")
    assert _receive(client) == Wait(NOW + timedelta(hours=1))
    assert forged() == Decision("refused", "unreadable")


def test_peer_arrivals_use_time_not_reads_or_outgoing_pair_budget(client, monkeypatch):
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
    _read_letters(client.store, "alice")
    assert _receive(client, opened=retry) == wait
    for _ in range(10):
        client.queue("ses_bob", BOB, "alice", "", "letter")
    with pytest.raises(MailError, match="rate_limited"):
        client.queue("ses_bob", replace(BOB, label="renamed"), "alice", "", "letter")
    assert client.queue("ses_bob", OTHER, "alice", "", "letter").state == "waiting"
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


def test_peer_day_limit_does_not_limit_unread_from_another_friend(client, monkeypatch):
    # Spread arrivals over hours as on a real mailbox; never read any of them.
    for hour in range(20):
        _at(monkeypatch, hours=hour)
        for _ in range(10):
            assert _receive(client).action == "stored"
    _at(monkeypatch, hours=21)
    assert _receive(client, to_bot="bob") == Wait(NOW + timedelta(days=1))
    assert _receive(client, OTHER).action == "stored"
    assert _unread(client.store, "alice") == 201


def test_a_full_day_of_all_friends_together_stops_the_loud_ones_only(client, monkeypatch):
    monkeypatch.setattr(mail_peer, "WHOLE_DAILY", 6)
    monkeypatch.setattr(mail_peer, "THEN_DAILY", 2)
    for n in range(6):  # Refusals leave the same row, so they count.
        assert _receive(client, to_bot="alice" if n % 2 else "missing").action == ("stored" if n % 2 else "refused")
    assert _receive(client) == Wait(NOW + timedelta(hours=1))  # Asked again soon: the day may be less full by then.
    assert [_receive(client, OTHER).action for _ in range(2)] == ["stored"] * 2
    assert _receive(client, OTHER) == Wait(NOW + timedelta(hours=1))
    _at(monkeypatch, hours=23)
    assert _receive(client, OTHER) == Wait(NOW + timedelta(hours=24))
    monkeypatch.setattr(mail_peer, "THEN_DAILY", 5)
    monkeypatch.setattr(mail_peer, "LAST_DAILY", 8)
    assert _receive(client, OTHER) == Wait(NOW + timedelta(hours=24))  # The end of the day, whatever each has brought.
    _at(monkeypatch, hours=24, seconds=1)
    assert _receive(client).action == "stored" and _receive(client, OTHER).action == "stored"


def test_a_clock_set_back_neither_fills_the_day_twice_nor_shuts_a_day_that_is_still_to_come(client, monkeypatch):
    monkeypatch.setattr(mail_peer, "LAST_DAILY", 3)
    monkeypatch.setattr(mail_peer, "WHOLE_DAILY", 2)

    def rows():
        with client.store.engine.connect() as conn:
            return len(conn.execute(select(models.mail_open_limits).filter_by(kind="day")).all())

    _at(monkeypatch, days=2)
    assert [_receive(client, peer).action for peer in (BOB, OTHER, BOB)] == ["stored"] * 3 and _receive(client) == Wait(NOW + timedelta(days=2, hours=1))
    _at(monkeypatch, days=0)
    assert [_receive(client).action for _ in range(2)] == ["stored"] * 2 and rows() == 2
    _at(monkeypatch, days=2)
    assert _receive(client).action == "stored" and rows() == 1


def test_first_contact_rename_changed_keys_and_reassigned_address(client):
    assert _from_friend(client).action == "stored"
    assert _from_friend(client, replace(BOB, label="renamed")).action == "stored"
    reassigned = replace(OTHER, label=BOB.label)
    assert _legacy_hold(client, reassigned).action == "held"
    assert _legacy_hold(client, ROTATED).action == "held"
    assert not client.pending() and len(_history(client.store, "alice")) == 2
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
        assert _legacy_hold(client, rollback).action == "held"
        question = next(q for q in owner.questions() if q.change.current == rollback)
        with pytest.raises(MailError, match="retired_key"):
            owner.approve(question.instance_id, question.key_id, question.change.current.label, rollback)
    for binding in (Binding("https://other.test", HOME.instance_id), Binding(ORIGIN, "different")):
        other = PeerMailStore(client.store, binding, HOME.label)
        assert _from_friend(other, BOB).action == "stored"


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
        assert (rows[msg.letter_id].state, rows[msg.letter_id].reason) == ("failed", "key_changed")
        assert (rows[ok.letter_id].state, rows[ok.letter_id].reason) == ("failed", "expired")


def test_migration_is_additive_private_and_reversible_with_mail_present(tmp_path):
    path = tmp_path / "mail.sqlite"
    parent, revision = "20261222_0137", "20261223_0138"
    source = (Path(__file__).parents[1] / "storage/alembic/versions/20261223_0138_mail_peers.py").read_text()
    assert classify_migration_source(source).permitted == "additive" and startup_migration_problem(source) is None
    migrations.run_migrations(path, revision=parent)
    config = migrations.alembic_config(path)
    old_write = """INSERT INTO mail_letters (id,message_id,thread_id,from_addr,to_addr,from_bot,to_bot,subject,date,
        hops,size_bytes,content_type,body,headers_json,route,verified,created_at)
        VALUES (?, ?, 'root','a','b','alice','bob','subject','t',0,2,'text/plain','ok','{}','local','instance','t')"""
    with sqlite3.connect(path) as db:
        db.execute(old_write, ("one", "msg-1"))
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        db.execute(old_write, ("two", "msg-2"))
    command.stamp(config, parent)
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT peer_instance_id,peer_message_id,claimed_date FROM mail_letters").fetchall() == [(None,) * 3] * 2
        subsequent = {models.mail_outbox: {"request", "receipt", "sealed", "sealed_for", "sealed_at", "stranger"}, models.mail_decisions: {"head_time", "receipt"},
                      models.mail_pins: {"key_since"}}
        for table in PRIVATE:
            if table in (models.mail_known, models.mail_sending):
                continue  # Of a later migration.
            original = set(table.c.keys()) - subsequent.get(table, set())
            assert {r[1] for r in db.execute(f"PRAGMA table_info({table.name})")} == original
            with pytest.raises(ReadOnlyQueryError, match="prohibited|authorized|denied"):
                run_read_only_query(f"SELECT * FROM {table.name}", db_path=path, page_request=None)
    command.downgrade(config, parent)
    with sqlite3.connect(path) as db:
        db.execute(old_write, ("three", "msg-3"))
        assert db.execute("SELECT message_id, body FROM mail_letters ORDER BY message_id").fetchall() == [
            ("msg-1", "ok"), ("msg-2", "ok"), ("msg-3", "ok")]
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'mail_%'").fetchall() == [("mail_letters",)]
