"""Letter contracts against real Bot rows, SQLite transactions and the migration chain."""

import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest
from alembic import command
from sqlalchemy import event, select

from config.v2_config import V2Config, VibeCloudRemoteAccessConfig
from core import mail, mail_box
from core.mail import MailError, MailStore, instance_label, mailbox_enabled
from storage import migrations, models
from storage.agent_session_rows import try_reserve_write_lock
from storage.db import create_sqlite_engine
from storage.models import (
    agent_sessions, agents, mail_names, mail_numbers, metadata, runtime_records, scopes,
    state_meta,
)
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query

NOW = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)


def _seed(conn):
    # Strangers and ordinary mail are stopped here, and a test that is about them lets them in: what is said of friends holds without them too.
    conn.execute(state_meta.insert(), [dict(key="letters." + key, value_json=value, updated_at="t") for key, value in (
        ("preview", "true"), ("strangers", "false"), ("outside", "false"))])
    mail_names.create(conn, checkfirst=True)
    conn.execute(mail_names.insert(), [dict(name=bot, bot=bot, note="", writes_from=True, removed=False,
                                           since=NOW.isoformat(), generation=bot)
                                      for bot in ("alice", "bob", "carol", "dave", "main")])
    for bot in ("alice", "bob", "carol", "dave", "main", "disabled", "other", "memory", "ops"):
        main = bot == "main"
        record = {"bot": {"handle": bot}}
        if main:
            record["builtin_bot"] = "main"
        conn.execute(agents.insert().values(
            id=bot, name=bot, normalized_name=bot, backend="codex" if bot == "other" else "vibey",
            enabled=bot != "disabled", source="builtin" if main else "user", metadata_json=json.dumps(record),
            created_at="t", updated_at="t",
        ))
        conn.execute(agent_sessions.insert().values(
            id="ses_" + bot, agent_id=bot, agent_backend="vibey", agent_variant="default", session_anchor=bot,
            native_session_id=bot, status="active", metadata_json=json.dumps({"kind": "main" if main else "bot"}),
            created_at="t", updated_at="t",
        ))


def _unread(store, bot):
    with store._connection(history=True) as conn:
        return mail._unread_count(conn, bot)


def _history(store, bot, route="incoming"):
    return [row for row in store.log(bot=bot) if row.route == route]


def _read_letters(store, bot, uid=None):
    """Use the actual numbered read in small store fixtures; inspect private fields via owner history."""
    sid = "ses_" + bot
    with store._connection(write=True, history=True) as conn:
        assert mail._sender(conn, sid) == bot
        number = conn.scalar(select(mail_numbers.c.number).filter_by(row_id=uid)) if uid else None
        if uid:
            assert number is not None
        page = mail_box.add_read(conn, bot, dict(items=[], remaining=0, ok=True), address=None,
                                 number=number, now=mail._now(), budget=16384, sid=sid)
        if not page["ok"]:
            raise LookupError(page["code"])
        ids = dict(conn.execute(select(mail_numbers.c.number, mail_numbers.c.row_id)).all())
    rows = {row.id: row for row in store.log(bot=bot, full=True, limit=len(ids))}
    return [rows[ids[item["number"]]] for item in page["items"]]


@pytest.fixture
def store(tmp_path, monkeypatch):
    from tests.test_mail_peer import BOB, _friend

    monkeypatch.setattr(mail, "_now", lambda: NOW)
    engine = create_sqlite_engine(tmp_path / "mail.db")
    try:
        tables = [t for t in metadata.tables.values() if t.name.startswith("mail_")]
        metadata.create_all(engine, tables=[state_meta, agents, scopes, agent_sessions, models.agent_messages, runtime_records, *tables])
        with engine.begin() as conn:
            _seed(conn)
            _friend(conn, BOB)
        yield MailStore(engine, V2Config.default())
    finally:
        engine.dispose()


def _queue(store, recipient="bob", subject="", body="body", sender="ses_alice"):
    from tests.test_mail_peer import BINDING, BOB, PeerMailStore

    client = PeerMailStore(store, BINDING, instance_label(store.config))
    return client.queue(sender, BOB, recipient, subject, body).envelope


def _at(monkeypatch, **delta):
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(**delta))


def test_paired_label_uses_only_final_suffix_and_letters_keep_their_written_addresses(store):
    cloud = VibeCloudRemoteAccessConfig(
        public_url="https://work-app-app.example.org:443/ui", instance_id="example", instance_secret="fixture",
    )
    store.config.remote_access.vibe_cloud = cloud
    assert instance_label(store.config) == "local"
    cloud.enabled = True
    assert instance_label(store.config) == "work-app"
    root = _queue(store, "bob", "hi", "hello")
    assert root.from_addr == "alice@work-app.avibe.email"
    assert root.to_addr == "bob@there.avibe.email"
    assert root.message_id == root.thread_id == root.id + "@work-app.avibe.email"
    assert re.fullmatch(r"[0-7][0-9A-HJKMNP-TV-Z]{25}", root.id)
    assert root.in_reply_to is None and root.hops == 0
    assert root.date == root.created_at == NOW.isoformat()
    assert root.content_type == "text/plain; charset=utf-8" and root.headers_json == "{}"
    assert root.route == "outgoing"
    cloud.public_url = "https://new-app.example.org"
    assert store.log(bot="alice")[0].from_addr == root.from_addr
    for url in ("https://[broken", "https://127.0.0.1:8080", "https://[::1]"):
        cloud.public_url = url
        assert instance_label(store.config) == "local"


def test_only_open_names_enable_mail_but_old_reads_survive_close(store, monkeypatch):
    from tests.test_mail_peer import BINDING, HOME, PeerMailStore, _receive

    letter = _receive(PeerMailStore(store, BINDING, HOME.label))
    with store.engine.begin() as conn:
        conn.execute(state_meta.insert().values(key="experimental.mailbox", value_json='{"enabled":true}', updated_at="t"))
        conn.execute(mail_names.update().filter_by(bot="alice").values(closed_at="now"))
        assert mailbox_enabled(conn)
    with pytest.raises(MailError, match="no_own_mailbox"):
        store.require_writer("ses_alice")
    with store.engine.begin() as conn:
        conn.execute(mail_names.update().values(closed_at="now"))
        assert not mailbox_enabled(conn)
    with pytest.raises(MailError, match="no_own_mailbox"):
        store.require_writer("ses_alice")
    assert _read_letters(store, "alice", letter.row_id)[0].body == "hello"
    assert store.caller("", owner=True, history=True) == ""
    assert store.log()[0].id == letter.row_id
    _at(monkeypatch, days=2)
    assert store.purge(1) == 1
    with store.engine.begin() as conn:
        conn.execute(state_meta.update().filter_by(key="letters.preview").values(value_json="false"))
    sql = []
    event.listen(store.engine, "before_cursor_execute", lambda c, cur, stmt, *rest: sql.append(stmt))
    for call in (lambda: store.require_writer(""), store.log, lambda: store.purge(1)):
        with pytest.raises(MailError, match="mailbox_disabled"):
            call()
    assert sql and all("mail_letters" not in stmt for stmt in sql)


def test_only_active_bot_sessions_send(store):
    for sender in ("", "sesordinary", "ses_missing", "ses_disabled", "ses_other"):
        with pytest.raises(MailError, match="not_a_bot"):
            _queue(store, sender=sender)
    assert not store.log()


def test_size_is_utf8_bytes_but_subject_is_single_line_characters(store):
    body, subject = "🙂" * 8192, "界" * 200
    assert _queue(store, "bob", subject, body).size_bytes == 32768
    for control in (*range(32), 127, 0x85, 0x2028, 0x2029):
        with pytest.raises(MailError, match="too_large"):
            _queue(store, "bob", "a" + chr(control) + "b")
    for title, text in [(subject, body + "x"), (subject + "x", "text")]:
        with pytest.raises(MailError, match="too_large"):
            _queue(store, "bob", title, text)
    assert len(store.log()) == 1


def test_sender_hour_and_day_are_rolling_across_restarts(store, monkeypatch):
    for hour in range(7):
        _at(monkeypatch, hours=hour)
        for i in range(30 if hour < 6 else 20):
            _queue(store, ("bob", "carol", "dave", "erin")[i % 4])  # No one of them so many that his own day is full.
        restarted = MailStore(store.engine, store.config)
        with pytest.raises(MailError, match="rate_limited") as exc:
            _queue(restarted, "main")
        assert exc.value.retry_after == (3600 if hour < 6 else 18 * 3600)
    _at(monkeypatch, days=1)
    assert _queue(store, "main")


def test_pair_limit_survives_restart_and_rounds_retry_up(store, monkeypatch):
    for _ in range(10):
        _queue(store)
    _at(monkeypatch, hours=1, microseconds=-1)
    with pytest.raises(MailError, match="rate_limited") as exc:
        _queue(MailStore(store.engine, store.config))
    assert exc.value.retry_after == 1
    assert _queue(store, "carol")
    _at(monkeypatch, hours=1)
    assert _queue(store)


def test_retry_waits_for_both_sender_and_pair_windows(store, monkeypatch):
    for recipient in ("carol", "dave", "bob"):
        if recipient == "bob":
            _at(monkeypatch, minutes=20)
        for _ in range(10):
            _queue(store, recipient)
    _at(monkeypatch, minutes=50)
    with pytest.raises(MailError, match="rate_limited") as exc:
        _queue(store)
    # Sender slots reopen in 10 minutes, but bob's first slot takes 30.
    assert exc.value.retry_after == 1800


def test_creator_owns_writer_slot_from_first_limit_read_through_insert(store):
    # Probe synchronously from a second connection. A thread race alone can
    # accidentally serialize even when neither writer reserved the slot.
    probes = []
    with store.engine.connect() as competitor:
        @event.listens_for(store.engine, "before_cursor_execute")
        def probe(conn, cursor, sql, *args):
            if "mail_letters" in sql and sql.startswith(("SELECT", "INSERT")):
                assert not try_reserve_write_lock(competitor)
                probes.append(sql.split()[0])

        try:
            _queue(store)
        finally:
            event.remove(store.engine, "before_cursor_execute", probe)
        assert probes[0] == "SELECT" and probes[-1] == "INSERT"
        assert try_reserve_write_lock(competitor)


def test_concurrent_queues_compete_for_one_last_slot(store):
    for _ in range(9):
        _queue(store)
    barrier = Barrier(2, timeout=5)

    def send(sender):
        client = MailStore(store.engine, store.config)
        barrier.wait()
        try:
            _queue(client, sender=sender)
        except MailError as exc:
            return exc.code
        return "ok"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(send, ["ses_alice"] * 2))
    assert sorted(results) == ["ok", "rate_limited"]
    assert len(store.log()) == 10


def test_limits_and_notices_seek_the_mail_indexes_and_never_select_bodies_for_lists(store):
    statements = []
    event.listen(store.engine, "before_cursor_execute", lambda c, cur, sql, params, *rest: statements.append((sql, params)))
    _queue(store)
    _unread(store, "bob")
    store.log(bot="alice")
    queries = [(sql, args) for sql, args in statements if sql.startswith("SELECT") and "mail_letters" in sql]
    assert queries and all("mail_letters.body" not in sql for sql, _ in queries)
    with store.engine.connect() as conn:
        for sql, args in statements.copy():
            if sql.startswith("SELECT") and "mail_letters" in sql:
                plan = [r[3] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args)]
                assert any("SEARCH mail_letters" in step for step in plan), plan
                assert not any("SCAN " in step or "TEMP B-TREE" in step for step in plan), plan


def test_additive_upgrade_replay_and_downgrade_preserve_parent(tmp_path):
    path = tmp_path / "mail.sqlite"
    parent, revision = "20261221_0131", "20261221_0133"
    migrations.run_migrations(path, revision=parent)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO state_meta VALUES ('mail_test', '{}', 'before')")
    migrations.run_migrations(path, revision=revision)
    engine = create_sqlite_engine(path)
    try:
        with engine.begin() as conn:
            assert not mailbox_enabled(conn)
            _seed(conn)
        # Exercise the historical writer's shape, not a current mapper that
        # requires later additive columns even for an empty SELECT.
        with engine.begin() as conn:
            assert not conn.exec_driver_sql("SELECT id FROM mail_letters").first()
            conn.exec_driver_sql("INSERT INTO mail_letters VALUES ('id','original',NULL,'original','alice','bob',"
                                 "'alice','bob','test','now',0,7,'text/plain','private','{}','local','local',NULL,NULL,'now')")
        with pytest.raises(ReadOnlyQueryError, match="prohibited|authorized|denied"):
            run_read_only_query("SELECT body FROM mail_letters", page_request=None, db_path=path)
    finally:
        engine.dispose()
    command.stamp(migrations.alembic_config(path), parent)
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT message_id FROM mail_letters").fetchone() == ("original",)
        with pytest.raises(sqlite3.IntegrityError, match="mail_letters.message_id"):
            db.execute("INSERT INTO mail_letters SELECT 'another-id', message_id, in_reply_to, thread_id, "
                       "from_addr, to_addr, from_bot, to_bot, subject, date, hops, size_bytes, content_type, "
                       "body, headers_json, route, verified, read_at, read_by_session, created_at FROM mail_letters")
    command.downgrade(migrations.alembic_config(path), parent)
    with sqlite3.connect(path) as db:
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='mail_letters'").fetchone()
        assert db.execute("SELECT updated_at FROM state_meta WHERE key='mail_test'").fetchone() == ("before",)
