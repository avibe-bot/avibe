"""Local mail contracts against real Bot rows, SQLite transactions and the migration chain."""

import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest
from alembic import command
from sqlalchemy import event

from config.v2_config import V2Config, VibeCloudRemoteAccessConfig
from core import mail
from core.mail import Address, MailError, MailStore, instance_label, mailbox_enabled
from storage import migrations
from storage.agent_session_rows import try_reserve_write_lock
from storage.db import create_sqlite_engine
from storage.models import (
    agent_sessions, agents, mail_friend_work, mail_letters, mail_names, mail_outbox, metadata, runtime_records, scopes,
    state_meta,
)
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query

NOW = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)


def _seed(conn):
    conn.execute(state_meta.insert().values(key="letters.preview", value_json="true", updated_at="t"))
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


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(mail, "_now", lambda: NOW)
    engine = create_sqlite_engine(tmp_path / "mail.db")
    try:
        metadata.create_all(engine, tables=[state_meta, agents, scopes, agent_sessions, mail_letters, mail_outbox,
                                            mail_friend_work, runtime_records])
        with engine.begin() as conn:
            _seed(conn)
        yield MailStore(engine, V2Config.default())
    finally:
        engine.dispose()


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
    root = store.create("ses_alice", "bob", "hi", "hello")
    assert root.from_addr == "alice@work-app.avibe.email"
    assert root.to_addr == "bob@work-app.avibe.email"
    assert root.message_id == root.thread_id == root.id + "@work-app.avibe.email"
    assert re.fullmatch(r"[0-7][0-9A-HJKMNP-TV-Z]{25}", root.id)
    assert root.in_reply_to is None and root.hops == 0
    assert root.date == root.created_at == NOW.isoformat()
    assert root.content_type == "text/plain; charset=utf-8" and root.headers_json == "{}"
    assert (root.route, root.verified) == ("local", "instance")
    assert store.create("ses_alice", "bob@local.avibe.email", "", "").to_addr == "bob@local.avibe.email"
    with pytest.raises(MailError, match="bare_avibe"):
        store.create("ses_alice", "work-app.avibe.email", "", "")
    cloud.public_url = "https://new-app.example.org"
    assert root in store.list_for("bob")
    with pytest.raises(MailError, match="not_this_instance"):
        store.create("ses_alice", root.to_addr, "", "")
    for url in ("https://[broken", "https://127.0.0.1:8080", "https://[::1]"):
        cloud.public_url = url
        assert instance_label(store.config) == "local"


def test_explicit_local_addresses_resolve_open_names_but_handles_and_replies_do_not(store):
    from core import mail_names as names
    from core.handlers.mail import _resolve_send_target

    store.config.remote_access.vibe_cloud = VibeCloudRemoteAccessConfig(
        enabled=True, public_url="https://here-app.example.org", instance_id="example", instance_secret="fixture",
    )
    with store.engine.begin() as conn:
        # Bob's writing name is desk. The separate name bob belongs to Carol.
        conn.execute(mail_names.update().filter_by(bot="bob").values(name="desk"))
        conn.execute(mail_names.update().filter_by(bot="dave").values(name="day"))
        for name in ("bob", "7--desk"):
            names.edit(conn, "add", {"bot": "carol", "name": name})

    def deliver(to, session="ses_alice"):
        target, remote = _resolve_send_target(to, "here")
        assert remote is None
        return store.create(session, target, "", "")

    for addr in ("bob@here", "BOB@LOCAL.AVIBE.EMAIL", "7--desk@here.avibe.email", "7--desk@local"):
        envelope = deliver(addr)
        assert envelope.to_bot == "carol" and envelope.to_addr.partition("@")[0] == "carol"
    assert store.unread_count("carol") == 4 and not store.unread_count("bob")
    assert deliver("bob").to_bot == "bob"
    with pytest.raises(MailError, match="unknown_bot"):
        deliver("7--desk")
    with pytest.raises(MailError, match="self_address"):
        deliver("bob@here", "ses_carol")
    parent = deliver("alice", "ses_bob")
    assert store.create("ses_alice", parent.from_bot, "", "", reply_to=parent.id).to_bot == "bob"
    with store.engine.begin() as conn:
        names.edit(conn, "close", {"bot": "carol"})
    for addr in ("bob@here", "bob@local", "7--desk@local"):
        with pytest.raises(MailError, match="unknown_bot"):
            deliver(addr)
    assert deliver("bob").to_bot == "bob"
    assert deliver("dave@here").to_bot == "dave"


@pytest.mark.parametrize("label", ["local", "one-2", "3"])
def test_address_roundtrip(label):
    address = Address("test-bot", label)
    assert str(address) == f"test-bot@{label}.avibe.email"
    assert Address.parse(str(address), label) == Address.parse("test-bot", label) == address


@pytest.mark.parametrize("text,code", [
    ("BOB", "unknown_bot"), ("bob-", "unknown_bot"), ("@local.avibe.email", "unknown_bot"),
    ("bob@example.org", "not_this_instance"), ("bob@Other.avibe.email", "not_this_instance"),
    ("bob@not_here.avibe.email", "not_this_instance"), ("other.avibe.email", "bare_avibe"),
    ("bob@local.avibe.email\n", "not_this_instance"), ("bob@local.avibe.email.extra", "not_this_instance"),
])
def test_refuse_malformed_and_remote_addresses(text, code):
    with pytest.raises(MailError, match=code):
        Address.parse(text)


def test_only_open_names_enable_mail_but_old_reads_survive_close(store, monkeypatch):
    letter = store.create("ses_alice", "bob", "", "body")
    with store.engine.begin() as conn:
        conn.execute(state_meta.insert().values(key="experimental.mailbox", value_json='{"enabled":true}', updated_at="t"))
        conn.execute(mail_names.update().filter_by(bot="alice").values(closed_at="now"))
        assert mailbox_enabled(conn)
    with pytest.raises(MailError, match="no_own_mailbox"):
        store.create("ses_alice", "bob", "", "")
    with store.engine.begin() as conn:
        conn.execute(mail_names.update().values(closed_at="now"))
        assert not mailbox_enabled(conn)
    with pytest.raises(MailError, match="no_own_mailbox"):
        store.create("ses_alice", "bob", "", "")
    assert store.list_for("bob")[0].id == letter.id
    assert store.read("bob", [letter.id], "ses_bob")[0].body == "body"
    assert store.list_for("alice", sent=True)[0].id == letter.id
    assert store.caller("", owner=True, history=True) == ""
    assert store.log()[0].id == letter.id
    _at(monkeypatch, days=2)
    assert store.purge(1) == 1
    with store.engine.begin() as conn:
        conn.execute(state_meta.delete().filter_by(key="letters.preview"))
    sql = []
    event.listen(store.engine, "before_cursor_execute", lambda c, cur, stmt, *rest: sql.append(stmt))
    for call in (lambda: store.create("", "bob", "", ""), store.log, lambda: store.purge(1),
                 lambda: store.unread_count("bob"), lambda: store.inherited_hops("ses_bob")):
        with pytest.raises(MailError, match="mailbox_disabled"):
            call()
    assert sql and all("mail_letters" not in stmt for stmt in sql)


def test_only_active_bot_sessions_send_and_only_enabled_vibey_bots_receive(store):
    for sender in ("", "sesordinary", "ses_missing", "ses_disabled", "ses_other"):
        with pytest.raises(MailError, match="not_a_bot"):
            store.create(sender, "bob", "", "")
    for target in ("missing", "other", "disabled", "memory", "ops"):
        with pytest.raises(MailError, match="unknown_bot"):
            store.create("ses_alice", target, "", "")
    with pytest.raises(MailError, match="self_address"):
        store.create("ses_main", "main", "", "")
    assert not store.log()


def test_size_is_utf8_bytes_but_subject_is_single_line_characters(store):
    body, subject = "🙂" * 8192, "界" * 200
    assert store.create("ses_alice", "bob", subject, body).size_bytes == 32768
    for control in (*range(32), 127, 0x85, 0x2028, 0x2029):
        with pytest.raises(MailError, match="too_large"):
            store.create("ses_alice", "bob", "a" + chr(control) + "b", "")
    for title, text in [(subject, body + "x"), (subject + "x", "")]:
        with pytest.raises(MailError, match="too_large"):
            store.create("ses_alice", "bob", title, text)
    assert store.unread_count("bob") == 1


def test_reply_depth_and_recent_reads_are_both_hop_floors(store, monkeypatch):
    root = parent = store.create("ses_alice", "bob", "", "")
    for hop in range(1, 7):
        reply = store.create("ses_" + parent.to_bot, parent.from_bot, "", "", reply_to=parent.id)
        assert (reply.hops, reply.thread_id, reply.in_reply_to) == (hop, root.message_id, parent.message_id)
        parent = reply
    assert store.inherited_hops("ses_bob") == 0
    store.read_unread("bob", 5, "ses_bob")
    store = MailStore(store.engine, store.config)
    assert store.inherited_hops("ses_bob") == 7
    assert store.inherited_hops("ses_alice") == 0
    _at(monkeypatch, minutes=30, microseconds=-1)
    for target, reply_to in (("alice", parent.id), ("alice", None), ("alice", root.id), ("carol", root.id)):
        with pytest.raises(MailError, match="hop_limit"):
            store.create("ses_bob", target, "", "", reply_to=reply_to)
    _at(monkeypatch, minutes=30)
    assert store.create("ses_bob", "alice", "", "").hops == 0
    store.read("bob", [root.id], "ses_bob")
    fresh = store.create("ses_bob", "carol", "", "")
    assert fresh.hops == 1 and fresh.thread_id == fresh.message_id and fresh.in_reply_to is None


def test_old_parent_cannot_reset_a_recent_read_even_across_recipients(store, monkeypatch):
    root = store.create("ses_alice", "bob", "", "")
    _at(monkeypatch, days=1)
    reply = store.create("ses_bob", "alice", "", "", reply_to=root.id)
    recent = store.create("ses_alice", "bob", "", "", reply_to=reply.id)
    store.read("bob", [recent.id], "ses_bob")
    for target in ("alice", "carol"):
        sent = store.create("ses_bob", target, "", "", reply_to=root.id)
        assert sent.hops == 3 and sent.in_reply_to == root.message_id


def test_scoped_reads_order_marking_and_envelope_only_views(store, monkeypatch):
    inbox = []
    for n in range(6):
        _at(monkeypatch, seconds=n)
        inbox.append(store.create("ses_alice", "bob", str(n), "body"))
    other = store.create("ses_alice", "carol", "elsewhere", "private")
    with pytest.raises(MailError, match="not_a_bot"):
        store.read_unread("bob", 1, "ses_carol")
    with pytest.raises(LookupError):
        store.read("bob", [inbox[0].id, other.id], "ses_bob")
    with pytest.raises(LookupError):
        store.create("ses_bob", "alice", "", "", reply_to=other.id)
    assert store.list_for("bob", letter_id=inbox[0].id) == inbox[:1]
    assert not store.list_for("bob", letter_id=other.id)
    assert store.list_for("bob") == inbox[::-1]
    assert store.unread_count("bob") == 6
    batch = store.read_unread("bob", 99, "ses_bob")
    assert [r.subject for r in batch] == list("01234")
    assert all(r.body == "body" and r.read_by_session == "ses_bob" and r.read_at == mail._now().isoformat() for r in batch)
    assert store.list_for("bob", unread=True) == inbox[-1:]
    assert store.unread_count("bob") == 1
    _at(monkeypatch, seconds=6)
    sent = store.create("ses_bob", "alice", "out", "full")
    assert store.list_for("bob", sent=True) == [sent]
    log = store.log(bot="bob")
    assert len(log) == 7 and log[0] == sent and log[-1].read_by_session == "ses_bob"
    assert all(not hasattr(row, "body") for row in log)
    assert store.log(full=True, limit=1)[0].body == "full"
    _at(monkeypatch, days=1, seconds=1)
    assert store.purge(1) == 1
    assert store.log()[-1].id == inbox[1].id
    with pytest.raises(ValueError):
        store.purge(-1)


def test_sender_hour_and_day_are_rolling_across_restarts(store, monkeypatch):
    for hour in range(7):
        _at(monkeypatch, hours=hour)
        for i in range(30 if hour < 6 else 20):
            store.create("ses_alice", ("bob", "carol", "dave")[i % 3], "", "")
        restarted = MailStore(store.engine, store.config)
        with pytest.raises(MailError, match="rate_limited") as exc:
            restarted.create("ses_alice", "main", "", "")
        assert exc.value.retry_after == (3600 if hour < 6 else 18 * 3600)
    _at(monkeypatch, days=1)
    assert store.create("ses_alice", "main", "", "")


def test_pair_limit_includes_read_letters_and_rounds_retry_up(store, monkeypatch):
    for _ in range(10):
        store.create("ses_alice", "bob", "", "")
    store.read_unread("bob", 5, "ses_bob")
    _at(monkeypatch, hours=1, microseconds=-1)
    with pytest.raises(MailError, match="rate_limited") as exc:
        MailStore(store.engine, store.config).create("ses_alice", "bob", "", "")
    assert exc.value.retry_after == 1
    assert store.create("ses_alice", "carol", "", "")
    _at(monkeypatch, hours=1)
    assert store.create("ses_alice", "bob", "", "")


def test_retry_waits_for_both_sender_and_pair_windows(store, monkeypatch):
    for recipient in ("carol", "dave", "bob"):
        if recipient == "bob":
            _at(monkeypatch, minutes=20)
        for _ in range(10):
            store.create("ses_alice", recipient, "", "")
    _at(monkeypatch, minutes=50)
    with pytest.raises(MailError, match="rate_limited") as exc:
        store.create("ses_alice", "bob", "", "")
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
            store.create("ses_alice", "bob", "", "")
        finally:
            event.remove(store.engine, "before_cursor_execute", probe)
        assert probes[0] == "SELECT" and probes[-1] == "INSERT"
        assert try_reserve_write_lock(competitor)


@pytest.mark.parametrize("error", ["mailbox_full", "rate_limited"])
def test_concurrent_creates_compete_for_one_last_slot(store, monkeypatch, error):
    backlog = error == "mailbox_full"
    count = 199 if backlog else 9
    for i in range(count):
        _at(monkeypatch, hours=i // 10)
        store.create("ses_alice", "bob", "", "")
    if backlog:
        _at(monkeypatch, days=1)
    barrier = Barrier(2, timeout=5)

    def send(sender):
        client = MailStore(store.engine, store.config)
        barrier.wait()
        try:
            client.create(sender, "bob", "", "")
        except MailError as exc:
            return exc.code
        return "ok"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(send, ["ses_alice", "ses_carol" if backlog else "ses_alice"]))
    assert sorted(results) == sorted(["ok", error])
    assert store.unread_count("bob") == count + 1
    if backlog:
        store.read_unread("bob", 1, "ses_bob")
        assert store.create("ses_dave", "bob", "", "")


def test_limits_and_reads_seek_the_mail_indexes_and_never_select_bodies_for_lists(store):
    statements = []
    event.listen(store.engine, "before_cursor_execute", lambda c, cur, sql, params, *rest: statements.append((sql, params)))
    store.create("ses_alice", "bob", "", "")
    store.list_for("bob")
    store.log(bot="alice")
    queries = [(sql, args) for sql, args in statements if sql.startswith("SELECT") and "mail_letters" in sql]
    assert queries and all("mail_letters.body" not in sql for sql, _ in queries)
    store.read_unread("bob", 5, "ses_bob")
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
