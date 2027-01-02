"""Two real stores and identities, deterministic lost answers at the HTTP boundary."""

import asyncio
import atexit
from contextlib import closing
import http.client
import inspect
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from config.v2_config import V2Config
from core import mail, mail_exchange, mail_exchange_work, mail_failures, mail_names, mail_peer, mail_relay
from core.mail import Address, MailStore
from core.mail_exchange import MailExchange, Outcome, State
from core.mail_exchange_work import ExchangeWork
from core.mail_peer import PeerMailStore
from core.mail_pins import Binding
from core.mail_relay import Failure, Receipt, Relay, RelayError
from core.runtime_work import RuntimeWorkLane, RuntimeWorkSupervisor
from storage import models
from storage.db import get_cached_sqlite_engine
from tests.test_mail import _history, _read_letters, _seed
from tests.mail_relay_double import Connection, Pipes, RelayDouble, key_id, uid
from tests.test_mail_peer import _friend, _legacy_hold, _opened, _owner
from vibe import mail_custody as custody, mail_identity as identity

_MAIL_TEMPLATE_LOCK = threading.Lock()
_MAIL_TEMPLATE_DIR: Path | None = None
_MAIL_TEMPLATE_DB: Path | None = None
# Capture the process-level temp dir at import time, before Homes.use() redirects
# TMP/TEMP into a per-test tmp_path that pytest deletes on pass under CI.
_PROCESS_TMPDIR = tempfile.gettempdir()


def _mail_template_db() -> Path:
    """Build one checkpointed, seeded mail DB per pytest process using models.metadata.

    Using ``models.metadata.create_all`` (rather than copying an Alembic-migrated
    schema template) keeps subsequent ``models.metadata.create_all(engine)`` calls
    in downstream mail tests (e.g. ``test_mail_box``, ``test_mail_strangers``,
    ``test_letters_cli``) idempotent without colliding on Alembic-only index names.
    """
    global _MAIL_TEMPLATE_DIR, _MAIL_TEMPLATE_DB
    if _MAIL_TEMPLATE_DB is not None and _MAIL_TEMPLATE_DB.is_file():
        return _MAIL_TEMPLATE_DB
    with _MAIL_TEMPLATE_LOCK:
        if _MAIL_TEMPLATE_DB is not None and _MAIL_TEMPLATE_DB.is_file():
            return _MAIL_TEMPLATE_DB
        tpl_dir = Path(tempfile.mkdtemp(prefix="avibe-mail-tpl-", dir=_PROCESS_TMPDIR))
        atexit.register(shutil.rmtree, tpl_dir, True)
        tpl_db = tpl_dir / "vibe.sqlite"
        from storage.db import create_sqlite_engine

        tpl_engine = create_sqlite_engine(tpl_db)
        try:
            models.metadata.create_all(tpl_engine)
            with tpl_engine.begin() as conn:
                _seed(conn)
        finally:
            tpl_engine.dispose()
        with closing(sqlite3.connect(tpl_db)) as raw:
            raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        _MAIL_TEMPLATE_DIR = tpl_dir
        _MAIL_TEMPLATE_DB = tpl_db
        return tpl_db


class Homes:
    def __init__(self, root, monkeypatch, *, binary=None):
        self.root = root
        self.patch = monkeypatch
        self.relay = RelayDouble(monkeypatch)
        self.pipes = Pipes()
        monkeypatch.setattr(mail_exchange, "_RECEIPT_WAIT", 0)  # Real seconds, only where a test is about them.
        if binary:
            from core import avault_verification as verifier
            from vibe import api
            monkeypatch.setattr(verifier, "_os_staging_fallback_candidates", lambda: [])
            monkeypatch.setattr(api, "_avault_store_args", lambda: ["--store", "file"])
        else:
            monkeypatch.setattr(custody, "_call", self.pipes)
        monkeypatch.setattr(mail, "_now", lambda: self.relay.now)
        monkeypatch.setattr("core.handlers.mobile_health.live_owner", lambda config: {"owner_subject": "owner"})
        self.elapsed = 0
        monkeypatch.setattr(mail_exchange, "suspend_elapsed", lambda: self.elapsed)
        self.services = {}
        for name in ("One", "Two"):
            self.use(name)
            config = V2Config.default()
            cloud = config.remote_access.vibe_cloud
            cloud.enabled, cloud.instance_id = True, name
            cloud.instance_secret = self.relay.devices[name] = uid()
            cloud.session_secret = uid()
            cloud.backend_url, cloud.public_url = "https://backend.test", f"https://{name.lower()}-app.example.test"
            if binary:
                config.agents.avault.cli_path = str(binary)
            config.save()
            from config import paths as _paths

            db_path = _paths.get_sqlite_state_path()
            db_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(_mail_template_db(), db_path)
            os.chmod(db_path, 0o600)
            engine = get_cached_sqlite_engine()
            self._full_schema = True
            self.services[name] = MailExchange(engine)

    def use(self, name):
        home = self.root / name
        home.mkdir(exist_ok=True)
        for key in ("HOME", "AVIBE_HOME", "USERPROFILE", "TMP", "TEMP"):
            self.patch.setenv(key, str(home))
        self.patch.setenv("AVAULT_HOME", str(home / "vault"))
        self.patch.setenv("AVAULT_STORE", "file")
        assert identity.mail_key_path() == home / "state/mail-key.json"
        return self.services.get(name)

    def tick(self, name, *, restart=False):
        service = self.use(name)
        if restart:
            service = self.services[name] = MailExchange(service.engine)
        self.elapsed += 5  # Each explicit exchange turn is a separate poll window.
        service.tick(wake=True)
        return service.state

    def start(self):
        for name in self.services:
            assert self.tick(name) == State.READY
        self.make_friends()

    def make_friends(self):
        from core.mail_friends import Friends

        for name, peer in (("One", "Two"), ("Two", "One")):
            mark = self.relay.keys[peer]
            self.relay.marks[name] = {(peer, mark.key_id)}
            state = self.relay.friends_state[name] = uid().replace("-", "")
            binding = Binding("https://backend.test", name)
            local = MailStore(self.services[name].engine)
            with local.engine.begin() as conn:
                _friend(conn, mark, binding)
            book = Friends(PeerMailStore(local, binding, name.lower()))
            assert book.synchronized(book.current(), state)

    def send(self, bot="bob"):
        return self.use("One").send("ses_alice", Address(bot, "two"), "subject", "private message")

    def store(self, name):
        return PeerMailStore(MailStore(self.use(name).engine), Binding("https://backend.test", name), name.lower())

    def outcome(self, name, letter_id):
        receipt = self.store(name).status(letter_id)
        return receipt.reason or receipt.state

    def received(self):
        return [letter for letter in MailStore(self.use("Two").engine).log(bot="bob", full=True) if letter.route == "incoming"]

    def switch_off(self, name):
        with self.services[name].engine.begin() as conn:
            conn.execute(models.mail_names.update().values(closed_at="now"))


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """Whatever arrives in any test, by whatever road: no letter is kept sealed today. Another key stops a friend, and his letters wait
    at avibe.bot. Whoever brings back one that lies here sealed owes with it a bound for the whole Avibe and a way to be rid of it."""
    made, sealed = Homes(tmp_path, monkeypatch), []

    def watch(conn, cursor, statement, *_):
        # The one hand that may: a test that lays down what an older version left behind.
        if re.match(r"INSERT\b.*\bmail_held\b", statement, re.I | re.S) and not any(frame.function == "_legacy_hold" for frame in inspect.stack(0)):
            sealed.append(statement)

    for service in made.services.values():
        event.listen(service.engine, "before_cursor_execute", watch)
    yield made
    assert not sealed


def _round_trip(homes):
    homes.start()
    sent = homes.send()
    assert sent.outcome == Outcome.ACCEPTED
    assert homes.tick("One") == State.READY
    assert homes.outcome("One", sent.letter_id) == Outcome.ACCEPTED
    assert homes.tick("Two") == State.READY
    incoming, = homes.received()
    assert incoming.body == "private message" and incoming.from_addr == "alice@one.avibe.email"
    _read_letters(homes.store("Two").store, "bob", incoming.id)
    answer = homes.use("Two").send("ses_bob", Address("alice", "one"), "Re", "acknowledged", reply_to=incoming.id)
    assert answer.outcome == Outcome.ACCEPTED
    assert homes.tick("Two") == homes.tick("One") == State.READY
    store = MailStore(homes.use("One").engine)
    original, = _history(store, "alice", "outgoing")
    reply, = _read_letters(store, "alice")
    assert reply.body == "acknowledged" and reply.in_reply_to == original.message_id
    assert original.outgoing.state == "taken"
    assert not homes.relay.rows and not homes.relay.notes


def test_two_way(homes):
    _round_trip(homes)
    assert homes.pipes.calls["seal"] == 3  # One trial before first pin. Receipt already pinned the reply target.


def test_reply_follows_author_not_reallocated_name(homes, monkeypatch):
    homes.start()
    original = homes.send()
    homes.tick("Two")
    parent, = homes.received()
    _read_letters(homes.store("Two").store, "bob", parent.id)
    service = homes.use("Two")
    server = homes.relay
    author = server.keys["One"]
    server.keys["One"] = replace(author, label="new-name")
    server.keys["Stranger"] = replace(server.keys["Two"], instance_id="Stranger", label="one")
    server.registered["Stranger"] = server.devices["Stranger"] = uid()
    selectors = []
    dispatch = server.dispatch

    def observe(caller, action, body):
        if action == "lookup":
            selectors.append(body)
        return dispatch(caller, action, body)

    monkeypatch.setattr(server, "dispatch", observe)
    with pytest.raises(mail.MailError, match="not_found"):
        service.send("ses_carol", None, "Re", "not mine", reply_to=parent.id)
    assert not selectors
    reply = service.send("ses_bob", None, "Re", "private answer", reply_to=parent.id)
    assert reply.outcome == Outcome.ACCEPTED and reply.to_addr == "alice@new-name.avibe.email"
    assert selectors == [{"instance_id": "One"}, {"instance_id": "One"}]
    assert [r.to for r in server.rows.values()] == ["One"]
    with pytest.raises(mail.MailError, match="reply_address") as exc:
        service.send("ses_bob", Address("alice", "other"), "Re", "wrong address", reply_to=parent.id)
    assert exc.value.details == {"to": "alice@other.avibe.email"}
    sent_again = service.send("ses_bob", Address("alice", "one"), "Hello", "another letter")
    assert sent_again.outcome == Outcome.ACCEPTED and sent_again.to_addr == reply.to_addr
    assert selectors == [{"instance_id": "One"}] * 4
    assert [r.to for r in server.rows.values()] == ["One", "One"]
    homes.use("One")
    config = V2Config.load()
    config.remote_access.vibe_cloud.public_url = "https://new-name-app.example.test"
    config.save()
    assert homes.tick("One") == State.READY
    store = MailStore(homes.use("One").engine)
    sent, = _history(store, "alice", "outgoing")
    assert sent.id == original.row_id
    received = {row.body: row for row in _read_letters(store, "alice")}
    assert set(received) == {"private answer", "another letter"}
    assert received["private answer"].in_reply_to == sent.message_id
    assert received["another letter"].in_reply_to is None
    assert not server.rows


def test_reply_missing_author_then_changed_key(homes):
    homes.start()
    homes.send()
    homes.tick("Two")
    parent, = homes.received()
    _read_letters(homes.store("Two").store, "bob", parent.id)
    service = homes.use("Two")
    server = homes.relay
    del server.registered["One"]
    missing = service.send("ses_bob", None, "Re", "text", reply_to=parent.id)
    assert missing.outcome == Outcome.NO_MAILBOX and missing.to_addr == parent.from_addr
    homes.use("One")
    identity.install_candidate(identity.create_candidate())
    del server.keys["One"]
    assert homes.tick("One", restart=True) == State.READY
    homes.use("Two")
    changed = service.send("ses_bob", None, "Re", "text", reply_to=parent.id)
    assert changed.outcome == Outcome.KEY_CHANGED and changed.to_addr == parent.from_addr and not server.rows
    assert changed.letter_id is changed.row_id is None
    store = homes.store("Two")
    assert not _owner(store).questions() and not _history(store.store, "bob", "outgoing")


def test_reply_from_pin_uses_instance_even_when_label_was_reassigned(homes, monkeypatch):
    homes.start()
    homes.send()
    homes.tick("Two")
    parent, = homes.received()
    _read_letters(homes.store("Two").store, "bob", parent.id)
    service = homes.use("Two")
    server = homes.relay
    server.keys["One"] = replace(server.keys["One"], label="elsewhere")
    homes.make_friends()  # current local friend name, not a directory alias
    sent = service.send("ses_bob", Address("alice", "elsewhere"), "new", "new address")
    assert sent.outcome == Outcome.ACCEPTED
    monkeypatch.setattr(mail_exchange, "_SUBMIT_WAIT", 0)
    reply = service.send("ses_bob", None, "Re", "text", reply_to=parent.id)
    assert reply.outcome == Outcome.WAITING and reply.to_addr == "alice@elsewhere.avibe.email"
    homes.tick("Two")
    assert homes.outcome("Two", reply.letter_id) == Outcome.ACCEPTED
    assert [row.to for row in server.rows.values()] == ["One", "One"]
    # The pin survives a reassignment, but the owner's address map wins.
    table = models.mail_addresses
    with service.engine.begin() as conn:
        conn.execute(table.update().filter_by(label="elsewhere").values(instance_id="Third"))
    assert service.send("ses_bob", None, "Re", "again", reply_to=parent.id).outcome == Outcome.UNAVAILABLE
    assert not _owner(homes.store("Two")).questions()


def test_verified_interop(tmp_path, monkeypatch):
    path = os.environ.get("AVIBE_TEST_MAIL_AVAULT")
    if not path:
        pytest.skip("Requires the verified avault mail interop binary")
    binary = tmp_path / Path(path).name
    shutil.copy2(Path(path).resolve(strict=True), binary)
    _round_trip(Homes(tmp_path, monkeypatch, binary=binary))


@pytest.mark.parametrize("side", ["before", "after"])
def test_lost_answers_and_restarts(homes, side):
    server = homes.relay
    server.losses.update(get=side, put=side)
    assert homes.tick("One") == State.RETRY
    assert homes.tick("One", restart=True) == State.RETRY
    candidate = identity.read_snapshot().candidate
    assert candidate and homes.tick("One", restart=True) == State.READY
    assert identity.read_snapshot().current == candidate and homes.pipes.calls["provision"] == 1
    assert homes.tick("Two") == State.READY
    homes.make_friends()
    server.losses["send"] = side
    good, refused = homes.send(), homes.send("absent")
    assert good.letter_id and refused.letter_id and good.outcome == Outcome.WAITING
    server.losses["lookup"] = side
    assert homes.tick("One", restart=True) == State.RETRY
    assert homes.tick("One", restart=True) == State.READY
    assert {r.row["letter_id"] for r in server.rows.values()} == {good.letter_id, refused.letter_id}
    copies = [sealed for sealed, (_, key, _) in homes.pipes.letters.items() if key == good.letter_id]
    assert len(copies) == 1  # A lost reply and a restart must reuse the original envelope.
    assert all(r.row["sealed"] == copies[0] for r in server.rows.values() if r.row["letter_id"] == good.letter_id)
    server.losses.update(pull=side, ack=side, refuse=side)
    for _ in range(4):
        server.advance(600)
        homes.tick("Two", restart=True)
    assert not server.rows and len(homes.received()) == 1
    assert server.notes and {n[1]["letter_id"] for n in server.notes.values()} == {refused.letter_id}
    assert server.calls["ack"] >= 1
    server.losses.update(notes=side, kept=side)
    for _ in range(3):
        homes.tick("One", restart=True)
    assert homes.outcome("One", good.letter_id) == Outcome.TAKEN
    assert homes.outcome("One", refused.letter_id) == Outcome.REFUSED
    assert not server.notes and not server.receipts
    homes.switch_off("One")
    server.losses["delete"] = side
    assert homes.tick("One") == State.RETRY
    assert homes.tick("One", restart=True) == State.OFF
    assert not server.live("One") and not server.losses
    before = server.calls.copy()
    homes.tick("One", restart=True)
    assert server.calls == before


def test_envelope_and_departure_committed_before_send_and_cleared_on_acceptance(homes, monkeypatch):
    from sqlalchemy import select

    homes.start()
    table = models.mail_outbox
    engine = homes.use("One").engine
    recorded = []
    original = Connection.request

    def observe(conn, method, path, data, headers):
        if path.endswith("/send"):
            body = json.loads(data)
            with engine.connect() as db:
                row = db.execute(select(table).filter_by(letter_id=body["letter_id"])).one()
                recorded.append((row.attempted_at, row.sealed_at, row.sealed_for, row.sealed, body))
        return original(conn, method, path, data, headers)

    monkeypatch.setattr(Connection, "request", observe)
    sent = homes.send()
    assert sent.outcome == Outcome.ACCEPTED
    (attempted, at, key, sealed, body), = recorded
    assert attempted and at and key == body["recipient_key_id"] and custody.encode_field(sealed) == body["sealed"]
    with engine.connect() as db:
        row = db.execute(select(table).filter_by(letter_id=sent.letter_id)).one()
        assert row.sealed is row.sealed_for is row.sealed_at is None


def test_unusable_slot_defers_but_friend_delivery_needs_no_directory(homes):
    homes.start()
    homes.send()
    homes.tick("One")
    server = homes.relay
    pulls = server.calls["pull"]
    homes.pipes.locked = True
    assert homes.tick("Two") == State.KEYCHAIN
    homes.pipes.locked = False
    server.advance(310)
    server.override["pull"] = (503, {"error": "unavailable"})
    assert homes.tick("Two") == State.RETRY and server.calls["pull"] == pulls + 1
    del server.override["pull"]
    server.advance()
    server.override["lookup"] = (503, {"error": "unavailable"})
    assert homes.tick("Two", restart=True) == State.READY
    assert homes.received() and not server.calls["refuse"] and server.calls["ack"]
    del server.override["lookup"]
    server.advance(61)  # Still inside the first lease. Do not await re-delivery.
    assert homes.tick("Two") == State.READY and len(homes.received()) == 1
    assert not server.rows


def test_locked_after_pull_resumes_sealed_in_memory_and_acks_late(homes):
    homes.start()
    homes.send()
    server = homes.relay
    server.after["pull"] = lambda: setattr(homes.pipes, "locked", True)
    assert homes.tick("Two") == State.KEYCHAIN and not server.calls["refuse"]
    row, = server.rows.values()
    token = row.row["lease_token"]
    server.advance(301)
    homes.pipes.locked = False
    assert homes.tick("Two") == State.READY and len(homes.received()) == 1
    assert row.row["lease_token"] == token and not server.rows


def test_unmatched_restore_never_replaces_or_refuses(homes):
    homes.start()
    homes.send()
    homes.tick("One")
    homes.use("Two")
    original = identity.mail_key_path().read_bytes()
    identity.mail_key_path().unlink()
    pulls = homes.relay.calls["pull"]
    assert homes.tick("Two") == State.OWNER
    identity.install_candidate(identity.create_candidate())  # Restored a different, working pair for this same name.
    assert homes.tick("Two", restart=True) == State.OWNER
    assert homes.relay.calls["pull"] == pulls and not homes.pipes.calls["open"]
    identity.mail_key_path().write_bytes(original)
    assert homes.tick("Two", restart=True) == State.READY
    assert len(homes.received()) == 1 and not homes.relay.calls["refuse"]


def test_preview_pause_restart_preserves_both_directions_and_withdrawal(homes):
    from sqlalchemy import select

    homes.start()
    assert homes.send().outcome == Outcome.ACCEPTED
    other = homes.use("Two")
    homes.relay.losses["send"] = "before"
    pending = other.send("ses_bob", Address("alice", "one"), "", "outbound")
    assert pending.outcome == Outcome.WAITING
    gate = models.state_meta
    with other.engine.begin() as conn:
        conn.execute(gate.update().filter_by(key="letters.preview").values(value_json="false"))
    calls, helper = homes.relay.calls.copy(), homes.pipes.calls.copy()
    homes.relay.advance(300)
    assert homes.tick("Two", restart=True) == State.OFF
    work = ExchangeWork(other.engine, None)
    assert work.scan(limit=1, occupied=set(), cursor=None) == ([], False)
    assert work.service is None and homes.relay.live("Two")
    assert homes.relay.calls == calls and homes.pipes.calls == helper
    with other.engine.begin() as conn:
        assert not mail.mailbox_enabled(conn)
        assert conn.scalar(select(models.mail_names.c.name).filter_by(bot="bob", closed_at=None))
        assert conn.scalar(select(models.mail_outbox.c.state).filter_by(letter_id=pending.letter_id)) == "waiting"
        assert not conn.scalar(select(models.mail_letters.c.id).filter_by(route="incoming"))
        conn.execute(gate.update().filter_by(key="letters.preview").values(value_json="true"))
    assert homes.tick("Two", restart=True) == State.READY
    assert len(homes.received()) == 1 and homes.outcome("Two", pending.letter_id) == Outcome.ACCEPTED
    assert homes.tick("One") == State.READY
    assert _read_letters(MailStore(homes.use("One").engine), "alice")[0].body == "outbound"


def test_pause_at_last_guard_does_not_send_or_withdraw(homes, monkeypatch):
    homes.start()
    engine = homes.use("One").engine
    relay = homes.relay
    seal = identity.seal_letter

    def pause_after_sealing(*args, **kwargs):
        sealed = seal(*args, **kwargs)
        if kwargs["content"] != b"\0":
            with engine.begin() as conn:
                conn.execute(models.state_meta.update().filter_by(key="letters.preview").values(value_json="false"))
        return sealed

    monkeypatch.setattr(identity, "seal_letter", pause_after_sealing)
    pending = homes.send()
    assert pending.outcome == Outcome.WAITING and not relay.calls["send"]
    homes.switch_off("One")
    calls = relay.calls.copy()
    assert homes.tick("One", restart=True) == State.OFF
    assert relay.calls == calls and relay.live("One")
    with engine.begin() as conn:
        conn.execute(models.state_meta.update().filter_by(key="letters.preview").values(value_json="true"))
    assert homes.tick("One", restart=True) == State.OFF
    assert relay.calls["delete"] == 1 and not relay.live("One")


def test_no_preview_no_worker_or_key(homes):
    from sqlalchemy import select

    engine = homes.use("One").engine
    with engine.begin() as conn:
        conn.execute(models.state_meta.update().filter_by(key="letters.preview").values(value_json="false"))
    assert ExchangeWork(engine, None).scan(limit=1, occupied=set(), cursor=None) == ([], False)
    assert homes.tick("One") == State.OFF
    assert not identity.mail_key_path().exists() and not homes.pipes.calls and not homes.relay.calls
    assert not (mail_exchange.get_state_dir() / "mail-exchange.lock").exists()
    with engine.connect() as conn:
        assert not conn.scalar(select(models.state_meta.c.key).where(models.state_meta.c.key == "mail.exchange"))


def test_off_scan_is_read_only_without_a_config_or_a_key(homes, monkeypatch):
    from sqlalchemy import event

    engine = homes.use("One").engine
    with engine.begin() as conn:
        conn.execute(models.mail_names.delete())  # fresh instance fixture
        conn.execute(models.state_meta.insert().values(key="experimental.mailbox", value_json='{"enabled":true}', updated_at="t"))
    work = ExchangeWork(engine, None)
    statements = []

    def collect(_, cursor, sql, params, *args):
        statements.append((sql, params))

    def unexpected(*args, **kwargs):
        pytest.fail("read config while off")

    monkeypatch.setattr(V2Config, "read_network", unexpected)
    event.listen(engine, "before_cursor_execute", collect)
    try:
        assert work.scan(limit=1, occupied=set(), cursor=None) == ([], False)
    finally:
        event.remove(engine, "before_cursor_execute", collect)
    assert len(statements) == 3 and all(sql.startswith("SELECT") for sql, _ in statements)
    with engine.connect() as conn:
        sql, args = statements[1]
        plan = list(conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args))
        assert any("SEARCH mail_names USING COVERING INDEX ix_mail_names_open" in row[3] for row in plan)
    assert not identity.mail_key_path().exists() and not homes.pipes.calls and not homes.relay.calls
    assert work.service is None


def test_registration_uses_a_confirmed_label_and_full_sync_pool(homes, monkeypatch):
    from core.mail_exchange_work import registration_known

    engine = homes.use("One").engine
    config = V2Config.load()
    events = []
    monkeypatch.setattr(mail_exchange, "publish_mailboxes_updated", lambda: events.append("registered"))
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA synchronous").scalar_one() == 2
        assert not registration_known(conn, config, "one")
    assert homes.tick("One") == State.READY
    assert homes.tick("One", restart=True) == State.READY
    assert events == ["registered"]
    with engine.connect() as conn:
        assert registration_known(conn, config, "one")
        assert not registration_known(conn, config, "two")
        config.remote_access.vibe_cloud.instance_id = "Another"
        assert not registration_known(conn, config, "one")


def test_off_unpaired_and_missing_relay_are_helper_free(homes):
    server = homes.relay
    homes.switch_off("One")
    one = homes.use("One")
    assert ExchangeWork(one.engine, None).scan(limit=1, occupied=set(), cursor=None) == ([], False)
    assert homes.tick("One") == State.OFF
    homes.use("Two")
    config = V2Config.load()
    config.remote_access.vibe_cloud.enabled = False
    config.save()
    assert homes.tick("Two") == State.UNPAIRED
    assert not homes.pipes.calls and not server.calls
    config.remote_access.vibe_cloud.enabled = True
    config.save()
    server.override["get"] = 404, b"not deployed"
    assert homes.tick("Two") == State.ABSENT
    server.advance(3599)
    assert homes.tick("Two", restart=True) == State.ABSENT
    assert server.calls == {"get": 1} and not homes.pipes.calls
    server.advance(1)
    assert homes.tick("Two") == State.ABSENT and server.calls == {"get": 2}


def test_a3_malformed_inner_fields_are_not_ambiguous_leases(homes):
    homes.start()
    server = homes.relay
    key = server.keys["Two"].key_id
    sender = dict(instance_id="One", key_id=server.keys["One"].key_id)
    state = server.friends_state["Two"]
    server.override["pull"] = 200, (f'{{"friends_state":"{state}","letters":[{{"request":false,"sender":{json.dumps(sender)},'
        f'"id":"{uid()}","key_id":"{key}","lease_token":"{uid()}",'
        f'"sealed":"x","sealed":"y","letter_id":"{uid()}"}}],"poll_after_seconds":30}}').encode()
    homes.tick("Two")
    assert homes.pipes.calls["open"] == server.calls["refuse"] == 1
    base = dict(id=uid(), lease_token=uid(), key_id=key, sealed="x", letter_id=uid(), request=False, sender=sender)
    for rows in ([base, base], [dict(base, key_id=server.keys["One"].key_id)], [dict(base, lease_token=None)],
                 [dict(base, request=True)], [dict(base, same_owner=False)], [dict(base, sender={})]):
        server.override["pull"] = 200, dict(letters=rows, friends_state=state, poll_after_seconds=30)
        assert homes.tick("Two", restart=True) == State.RETRY
    assert homes.pipes.calls["open"] == server.calls["refuse"] == 1 and not server.calls["ack"]


def test_both_news_batches_can_be_returned_and_collected_together(homes):
    homes.start()
    server = homes.relay
    relay = Relay(("https://backend.test", "One", server.devices["One"]), lambda: None)
    for _ in range(64):
        key = uid()
        server.notes[key] = "One", dict(id=key, letter_id=uid(), reason="key_replaced")
        key = uid()
        item = dict(id=key, letter_id=uid(), receipt=custody.encode_field(bytes(32)))
        server.receipts[key] = "One", item, server.now + timedelta(days=21)
    news = relay.notes([])
    assert len(news) == 128 and {n.id for n in news} == server.notes.keys() | server.receipts.keys()
    assert not relay.notes([n.id for n in news])
    assert not server.receipts and not server.notes


def test_reject_crossed_and_unbounded_answers(homes):
    homes.start()
    server = homes.relay
    relay = Relay(("https://backend.test", "One", server.devices["One"]), lambda: None)
    key = server.keys["One"].key_id
    receipts = [Receipt(uid(), uid(), None), Receipt(uid(), uid(), None)]
    server.override["ack"] = 200, dict(results=[dict(id=r.id, status=200) for r in reversed(receipts)])
    with pytest.raises(RelayError, match="malformed"):
        relay.settle(key, receipts)
    for status, answer in [(200, b" " * 1_572_865), (302, {}), (200, b'{"letters":[],"letters":[],"poll_after_seconds":30}'),
                           (200, {"letters": [], "poll_after_seconds": True})]:
        server.override["pull"] = status, answer
        with pytest.raises(RelayError, match="malformed"):
            relay.pull(key)
    server.override["lookup"] = 200, asdict(server.keys["One"])
    with pytest.raises(RelayError, match="malformed"):
        relay.lookup(label="two")
    server.override["send"] = 429, {"error": "rate_limited"}
    with pytest.raises(RelayError) as failure:
        relay.send(key, server.keys["Two"], uid(), "x")
    assert failure.value.code == Failure.LIMIT and failure.value.retry_after == 73


def test_update_overlap_owns_both_registration_and_disposition(homes):
    # A separate interpreter must miss the cross-process try-lock before it
    # could provision another candidate, or answer a shared lease a second time.
    code = """
import sys
from storage.db import get_cached_sqlite_engine
from core.mail_exchange import MailExchange
from vibe import remote_access
remote_access._normalize_pairing_backend_url = lambda _: sys.exit(3)
assert MailExchange(get_cached_sqlite_engine()).tick() == 2
"""
    attempts = []

    def overlap():
        child = subprocess.run([sys.executable, "-c", code], timeout=25, check=True)
        attempts.append(child.returncode)

    homes.relay.after.update(get=overlap, ack=overlap)
    homes.start()
    homes.send()
    homes.tick("Two")
    homes.tick("Two", restart=True)
    assert attempts == [0, 0] and homes.pipes.calls["provision"] == 2
    assert homes.relay.calls["ack"] == 1 and len(homes.received()) == 1


def test_boundaries_recheck_pairing_and_switch_before_release(homes, monkeypatch):
    homes.start()
    homes.send()
    server = homes.relay

    def repair():
        config = V2Config.load()
        config.remote_access.vibe_cloud.instance_secret = server.devices["Two"] = uid()
        config.save()

    prior = server.keys["Two"]
    real_open = identity.open_letter

    def opened(*args, **kwargs):
        result = real_open(*args, **kwargs)
        monkeypatch.setattr(identity, "open_letter", real_open)
        repair()
        return result

    monkeypatch.setattr(identity, "open_letter", opened)
    assert homes.tick("Two") == State.UNPAIRED
    assert not homes.received() and not server.calls["ack"] and not server.calls["refuse"]
    server.advance(121)
    assert homes.tick("Two") == State.READY
    assert server.live("Two") and server.keys["Two"] == prior and len(homes.received()) == 1
    assert homes.pipes.calls["provision"] == 2
    homes.send()
    server.after["pull"] = lambda: homes.switch_off("Two")
    opens = homes.pipes.calls["open"]
    homes.tick("Two")
    assert homes.pipes.calls["open"] == opens and len(server.rows) == 1
    assert homes.tick("Two") == State.OFF and not server.live("Two")


def test_off_settles_pending_batch_before_withdrawal(homes):
    homes.start()
    homes.send()
    homes.send("absent")
    server = homes.relay
    server.losses["ack"] = "before"
    assert homes.tick("Two") == State.RETRY and len(server.rows) == 1
    assert server.calls["refuse"] == 1  # The failed ACK did not hold up refusal.
    homes.switch_off("Two")
    assert homes.tick("Two") == State.OFF
    assert not server.rows and not server.live("Two") and len(server.notes) == 1
    assert server.calls["ack"] == 2 and server.calls["refuse"] == server.calls["delete"] == 1


@pytest.mark.parametrize("status,code,expected", [
    (409, "rebind_required", State.REBIND), (401, "invalid_device_secret", State.AUTH),
    (503, "unavailable", State.RETRY), (404, "not_found", State.ABSENT),
])
def test_unavailable_before_registration_does_not_queue_a_letter(homes, status, code, expected):
    server = homes.relay
    server.override["get"] = status, {"error": code}
    assert homes.tick("One") == expected
    assert homes.send().outcome == Outcome.UNAVAILABLE
    assert server.calls == {"get": 1} and not homes.pipes.calls
    assert not MailStore(homes.use("One").engine).log()


@pytest.mark.parametrize("answer, why", [
    ((409, {"error": "rebind_required"}), "pair_again"), ((401, {"error": "invalid_device_secret"}), "pair_again"),
    ((503, {"error": "unavailable"}), "later"), (None, "allow"),
])
def test_a_mailbox_that_is_not_registered_after_a_minute_says_why(homes, monkeypatch, answer, why):
    """rk opened one, or thought so, and nobody could tell him which. The page has it from here: tests/test_mail_names.py."""
    engine = homes.use("One").engine

    def told():
        with engine.connect() as conn:
            return mail_names.waits(conn)

    if answer:
        homes.relay.override["get"] = answer
    homes.pipes.locked = not answer
    homes.tick("One")
    assert told() is None  # Most are registered within seconds.
    homes.relay.advance(61)
    assert told() == why
    heard = []
    monkeypatch.setattr(mail_exchange, "publish_mailboxes_updated", lambda: heard.append(told()))
    homes.relay.advance(3700)
    homes.tick("One"), homes.tick("One")
    assert heard == [why]  # A card that stands open asks for nothing by itself. Once is enough.
    homes.tick("One", restart=True)
    assert told() == why  # Since when is not forgotten with the service.
    homes.relay.override["get"], homes.pipes.locked = (503, {"error": "unavailable"}), False
    homes.relay.advance(3700)
    homes.tick("One")
    assert told() == "later"  # Another reason, and still since then.
    del homes.relay.override["get"]
    homes.relay.advance(3700)
    assert homes.tick("One") == State.READY and told() is None and mail_names.waiting(engine) == (None, None)
    homes.relay.override["pull"] = 503, {"error": "unavailable"}
    homes.relay.advance(400), homes.tick("One")
    pulls = homes.relay.calls["pull"]
    assert told() is None  # Registered, and what comes then may be over in a moment.
    homes.tick("One")
    assert homes.relay.calls["pull"] == pulls  # A round in between that does not try again, and it takes nothing back.
    homes.relay.advance(61)
    assert told() == "later"
    del homes.relay.override["pull"]
    homes.relay.advance(400)
    assert homes.tick("One") == State.READY and told() is None and mail_names.waiting(engine) == (None, None)


def test_that_the_reason_cannot_be_written_stops_no_letter(homes, monkeypatch):
    monkeypatch.setattr(mail_names, "waiting", lambda engine: 1 / 0)
    assert homes.tick("One") == State.READY


def test_existing_slot_and_empty_directory_are_not_permission_to_rotate(homes):
    homes.start()
    server = homes.relay
    original = server.keys["Two"]
    del server.keys["Two"], server.registered["Two"]
    assert homes.tick("Two", restart=True) == State.READY and server.keys["Two"] == original
    del server.keys["Two"], server.registered["Two"]
    server.override["put"] = 409, {"error": "new_key_required"}
    assert homes.tick("Two", restart=True) == State.OWNER
    puts = server.calls["put"]
    server.advance(3600)
    assert homes.tick("Two", restart=True) == State.OWNER and server.calls["put"] == puts
    assert homes.pipes.calls["provision"] == 2 and not identity.read_snapshot().candidate


def test_send_failure_certainty_is_exhaustive():
    certain = {Failure.INVALID, Failure.UNAUTHORIZED, Failure.FORBIDDEN, Failure.ABSENT, Failure.NO_MAILBOX,
               Failure.METHOD, Failure.REBIND, Failure.STATE, Failure.FRIENDS, Failure.REPLACE, Failure.KEY, Failure.FULL,
               Failure.NOTES, Failure.FILES_FULL, Failure.FILES_MISSING, Failure.MEDIA, Failure.LIMIT, Failure.GONE}  # The last one answers only who fetches a piece.
    uncertain = {Failure.UNAVAILABLE, Failure.NETWORK, Failure.PROTOCOL}
    assert certain | uncertain == set(Failure)
    assert all(not code.uncertain_after_write for code in certain)
    assert all(code.uncertain_after_write for code in uncertain)


@pytest.mark.parametrize("failure", ["dial", "deadline", "limit", "key_changed", "broken", "unavailable"])
def test_attempt_means_relay_may_have_the_letter(homes, monkeypatch, failure):
    homes.start()
    server = homes.relay
    seal = identity.seal_letter

    def after_seal(*args, **kwargs):
        result = seal(*args, **kwargs)
        if kwargs["content"] != b"\0":
            if failure == "deadline":
                server.advance(86400)
            elif failure == "dial":
                def offline(self):
                    raise OSError
                monkeypatch.setattr(Connection, "connect", offline)
            elif failure == "limit":
                homes.services["One"].limits["send"] = server.now.timestamp() + 60
        return result

    monkeypatch.setattr(identity, "seal_letter", after_seal)
    if failure in ("key_changed", "unavailable", "broken"):
        server.override["send"] = {"key_changed": 409, "unavailable": 503, "broken": 200}[failure], {"error": failure}
    sent = homes.send()
    store = homes.store("One")
    assert sent.outcome == Outcome.WAITING
    if failure == "deadline":
        assert store.status(sent.letter_id).waiting_since == server.now.isoformat()
    assert server.calls["send"] == int(failure in ("key_changed", "unavailable", "broken"))
    possible = failure in ("broken", "unavailable")
    assert bool(sent.attempted_at) == possible
    assert sent.attempted_at == store.status(sent.letter_id).attempted_at
    assert bool(store.last_note_source()) == possible


@pytest.mark.parametrize("reply", [False, True])
def test_waiting_command_result_carries_the_same_uncertainty_as_the_receipt(homes, reply):
    from core.handlers.mail import _send_numbered

    homes.start()
    if reply:
        homes.send()
        homes.tick("Two")
        parent, = homes.received()
        _read_letters(homes.store("Two").store, "bob", parent.id)
        name, session, target, previous = "Two", "ses_bob", Address("alice", "one"), parent.id
    else:
        name, session, target, previous = "One", "ses_alice", Address("bob", "two"), None
    homes.relay.losses["send"] = "after"
    store = homes.store(name).store
    answer = _send_numbered(homes.use(name), store, session, target, "body", previous, 1 if reply else None)
    assert answer["outcome"] == "waiting" and answer["attempted_at"] == homes.relay.now.isoformat()
    letter, = _history(store, session.removeprefix("ses_"), "outgoing")
    assert letter.outgoing.attempted_at == answer["attempted_at"]
    from sqlalchemy import select
    with store.engine.connect() as conn:
        assert conn.scalar(select(mail.mail_numbers.c.number).filter_by(row_id=letter.id)) == answer["number"]


def test_refusal_after_rate_limit_is_definitive(homes):
    homes.start()
    server = homes.relay
    server.override["send"] = 429, {"error": "rate_limited"}
    sent = homes.send()
    assert sent.outcome == Outcome.WAITING
    server.advance(74)
    server.override["send"] = 409, {"error": "mailbox_full"}
    homes.tick("One")
    assert homes.outcome("One", sent.letter_id) == Outcome.MAILBOX_FULL


def test_outbox_stops_at_first_network_failure(homes):
    homes.start()
    server = homes.relay
    server.override["send"] = 429, {"error": "rate_limited"}
    pending = [homes.send() for _ in range(3)]
    assert all(sent.outcome == Outcome.WAITING for sent in pending)
    server.advance(74)
    server.losses["lookup"] = "before"
    before = server.calls["lookup"]
    homes.tick("One")
    assert server.calls["lookup"] == before + 1
    assert not server.rows


def test_certain_refusal_renews_only_the_envelope_until_the_original_day_fourteen(homes):
    homes.start()
    server = homes.relay
    server.override["send"] = 429, {"error": "rate_limited"}
    pending = homes.send()
    assert pending.outcome == Outcome.WAITING and pending.letter_id
    server.advance(72)
    homes.tick("One")
    assert server.calls["send"] == 1 and server.calls["pull"] == 3
    server.advance(1)
    homes.tick("One")
    assert server.calls["send"] == 2
    server.advance(86400)
    server.override["get"] = 503, {"error": "unavailable"}
    homes.tick("One", restart=True)
    status = homes.store("One").status(pending.letter_id)
    assert status.state == "waiting" and not status.attempted_at and status.waiting_since == server.now.isoformat()
    assert server.calls["send"] == 2
    assert sum(key == pending.letter_id for _, key, _ in homes.pipes.letters.values()) == 1
    del server.override["get"]
    homes.tick("One", restart=True)
    assert server.calls["send"] == 3
    assert sum(key == pending.letter_id for _, key, _ in homes.pipes.letters.values()) == 2
    server.advance(13 * 86400 - 74)
    homes.tick("One", restart=True)
    assert homes.outcome("One", pending.letter_id) == Outcome.WAITING
    server.advance(1)
    homes.tick("One", restart=True)
    assert homes.outcome("One", pending.letter_id) == Outcome.GIVEN_UP
    assert server.calls["send"] == 4


def test_state_notes_and_key_change_relookup(homes):
    homes.start()
    server = homes.relay
    server.registered["One"] = "earlier"
    assert homes.send().outcome == Outcome.WAITING and not server.live("One")
    assert server.calls["send"] == 1
    homes.tick("One")
    assert server.live("One") and server.calls["send"] == 2 and server.calls["put"] == 3
    for _ in range(500):
        key = uid()
        server.notes[key] = ("One", dict(id=key, letter_id=uid(), reason="expired"))
    assert homes.send().outcome == Outcome.WAITING and len(server.notes) == 500
    assert not server.calls["kept"]
    homes.tick("One")
    assert not server.notes and server.calls["kept"] == 8
    homes.use("Two")
    candidate = identity.create_candidate()
    rotated = candidate.candidate
    server.after["lookup"] = lambda: server.keys.update(Two=type(server.keys["Two"])(
        "Two", "two", rotated.seal_key, rotated.sign_key, rotated.key_id))
    calls = server.calls["send"]
    changed = homes.send()
    assert changed.outcome == Outcome.KEY_CHANGED and server.calls["send"] == calls
    assert changed.row_id and homes.outcome("One", changed.letter_id) == "key_changed"
    assert len(server.rows) == 2


def test_legacy_failure_notes_do_not_stop_collection_of_current_notes(homes):
    homes.start()
    expected = {}
    for outcome in (Outcome.NO_SUCH_BOT, Outcome.UNVERIFIED_SENDER, Outcome.REFUSED):
        sent = homes.send()
        expected[sent.letter_id] = outcome
        row_id = next(key for key, row in homes.relay.rows.items() if row.row["letter_id"] == sent.letter_id)
        homes.relay.note(row_id, outcome.value)
    homes.tick("One")
    assert not homes.relay.notes
    assert {key: homes.outcome("One", key) for key in expected} == expected


def test_no_sender_lookup_on_pull_and_first_note_wins(homes):
    homes.start()
    server = homes.relay
    sent = homes.send()
    homes.send()
    lookups = server.calls["lookup"]
    homes.tick("Two")
    assert len(homes.received()) == 2 and server.calls["lookup"] == lookups
    homes.send()
    homes.tick("Two")
    assert server.calls["lookup"] == lookups + 2
    # Discard this letter's positive evidence to test the order of negative notes alone.
    server.receipts = {k: v for k, v in server.receipts.items() if v[1]["letter_id"] != sent.letter_id}
    for reason in ("unreadable", "key_replaced"):
        key = uid()
        server.notes[key] = ("One", dict(id=key, letter_id=sent.letter_id, reason=reason))
    homes.tick("One")
    assert not server.notes and homes.outcome("One", sent.letter_id) == Outcome.UNREADABLE


@pytest.mark.parametrize("code,outcome", [("no_mailbox", Outcome.NO_MAILBOX), ("mailbox_full", Outcome.MAILBOX_FULL)])
def test_terminal_send_reasons(homes, code, outcome):
    homes.start()
    homes.relay.override["send"] = (404 if code == "no_mailbox" else 409), {"error": code}
    result = homes.send()
    assert result.outcome == outcome and result.letter_id
    with homes.use("One").engine.connect() as conn:
        assert mail_failures.count(conn, "alice") == 0  # The send result already told this Bot.
    homes.tick("One")
    assert homes.relay.calls["send"] == 1 and not homes.relay.rows


def test_submission_returns_receipt_that_arrived_before_send_finished(homes):
    from sqlalchemy import select

    homes.start()
    store = homes.store("One")

    def arrived():
        # The sender has committed possible departure, but not relay acceptance.
        with store.store.engine.connect() as conn:
            row = conn.execute(select(models.mail_outbox)).one()
        assert row.attempted_at and row.state == "waiting"
        store.confirm(row.letter_id, row.receipt)

    homes.relay.after["send"] = arrived
    sent = homes.send()
    assert sent.outcome == Outcome.TAKEN and sent.attempted_at is None
    assert homes.outcome("One", sent.letter_id) == Outcome.TAKEN


@pytest.mark.parametrize("there", [True, False])
def test_submission_gives_a_friend_that_is_there_a_moment_to_confirm(homes, monkeypatch, there):
    monkeypatch.setattr(mail_exchange, "_RECEIPT_WAIT", 5)
    monkeypatch.setattr(mail_exchange, "connector_requested", lambda: True)
    homes.start()
    service, waits = homes.use("One"), []

    def pause(seconds):
        # The round that fetches the receipt must be able to run meanwhile.
        assert not service.submitting.is_set()
        waits.append(seconds)
        if there and len(waits) == 2:
            homes.tick("Two")
            homes.tick("One")
        return len(waits) == 4  # The service stops: answer with what is known.

    monkeypatch.setattr(service.stop, "wait", pause)
    sent = homes.send()
    assert (sent.outcome, len(waits)) == ((Outcome.TAKEN, 2) if there else (Outcome.ACCEPTED, 4))
    assert homes.relay.calls["send"] == 1 and len(homes.received()) == there


@pytest.mark.parametrize("why", ["no ring", "unreadable setting", "others wait", "no time left"])
def test_submission_answers_at_once_when_it_cannot_wait_for_the_receipt(homes, monkeypatch, why):
    monkeypatch.setattr(mail_exchange, "_RECEIPT_WAIT", 5)
    monkeypatch.setattr(mail_exchange, "connector_requested", lambda: why != "no ring")
    homes.start()
    service = homes.use("One")
    monkeypatch.setattr(service.stop, "wait", lambda seconds: pytest.fail("waited"))
    if why == "unreadable setting":
        def refused():
            raise PermissionError
        monkeypatch.setattr(mail_exchange, "connector_requested", refused)
    if why == "others wait":
        assert service._receipt_waits.acquire(blocking=False) and service._receipt_waits.acquire(blocking=False)
    if why == "no time left":
        receipt = service._receipt
        monkeypatch.setattr(service, "_receipt", lambda store, sid, sent, end: receipt(store, sid, sent, 0))
    sent = homes.send()
    assert sent.letter_id and sent.outcome == Outcome.ACCEPTED


@pytest.mark.parametrize("reset, expected", [(False, "withdrawn"), (True, "not_confirmed")])
def test_command_reads_ended_submission_after_losing_admission(homes, monkeypatch, reset, expected):
    from core import mail_names
    from core.handlers.mail import _send_numbered

    homes.start()
    service = homes.use("One")
    with service.engine.begin() as conn:
        conn.execute(models.mail_names.delete().where(models.mail_names.c.bot != "alice"))
    dispatch = homes.relay.dispatch
    homes.relay.override["send"] = 409, {"error": "state_changed"}

    def close(caller, action, body):
        answer = dispatch(caller, action, body)
        if action == "send":
            with service.engine.begin() as conn:
                if reset:
                    mail_names.close_mailbox(conn, None, mail._now())
                    table = models.mail_outbox
                    mail.outbox_end(conn, table.c.state == "waiting", "pairing_reset")
                    conn.execute(table.update().values(backend_origin=None, local_instance_id=None, target_id=None))
                    conn.execute(models.mail_open_limits.delete())
                else:
                    mail_names.edit(conn, "close", {"bot": "alice"})
        return answer

    monkeypatch.setattr(homes.relay, "dispatch", close)
    result = _send_numbered(service, MailStore(service.engine), "ses_alice", Address("bob", "two"), "body", None, None)
    assert result["ok"] is reset and result["outcome" if reset else "code"] == expected
    assert result["number"] == 1 and homes.relay.calls["send"] == 1 and not homes.relay.rows


@pytest.mark.parametrize("change, status, error", [("stop", 429, "rate_limited"), ("off", 429, "rate_limited"),
                                                   ("stop", 404, "not_found")])
def test_refusal_rolls_back_reservation_even_after_admission_closes(homes, monkeypatch, change, status, error):
    homes.start()
    server = homes.relay
    server.override["send"] = status, {"error": error}
    dispatch = server.dispatch

    def close_after_reply(caller, action, body):
        answer = dispatch(caller, action, body)
        if action == "send":
            if change == "stop":
                homes.services["One"].stop.set()
            else:
                homes.switch_off("One")
        return answer

    monkeypatch.setattr(server, "dispatch", close_after_reply)
    sent = homes.send()
    assert sent.outcome == Outcome.WAITING and sent.letter_id and server.calls["send"] == 1
    assert sent.attempted_at is None
    with homes.services["One"].engine.connect() as conn:
        box, limits = models.mail_outbox, models.mail_open_limits
        row = conn.execute(box.select().filter_by(letter_id=sent.letter_id)).one()
        assert row.attempted_at is None
        assert not conn.execute(limits.select().filter_by(kind="note", entry_id=sent.letter_id)).first()


def test_retry_by_identity_not_reallocated_name(homes):
    homes.start()
    server = homes.relay
    server.losses["send"] = "before"
    sent = homes.send()
    assert sent.outcome == Outcome.WAITING
    server.keys["Two"] = replace(server.keys["Two"], label="renamed")
    server.advance()
    assert homes.tick("One") == State.READY
    assert homes.outcome("One", sent.letter_id) == Outcome.ACCEPTED
    row, = server.rows.values()
    assert row.to == "Two" and row.row["letter_id"] == sent.letter_id


def _hold_after_rotation(homes):
    homes.start()
    homes.send()
    homes.tick("Two")
    homes.use("One")
    identity.install_candidate(identity.create_candidate())
    del homes.relay.keys["One"], homes.relay.registered["One"]
    assert homes.tick("One", restart=True) == State.READY
    homes.make_friends()  # The relay now routes only to the authorized sender pair.
    assert homes.send().outcome == Outcome.ACCEPTED
    store = homes.store("Two")
    row, = homes.relay.rows.values()
    peer = homes.relay.keys["One"]
    opened = _opened(peer, row.row["letter_id"], homes.relay.keys["Two"])
    sealed = row.row["sealed"]
    _legacy_hold(store, peer, opened=opened, sealed=custody.decode_field(sealed, len(sealed) * 3 // 4))
    assert homes.tick("Two") == State.READY and len(homes.received()) == 1
    return store


def test_approved_hold_survives_restart_without_second_disposition(homes):
    store = _hold_after_rotation(homes)
    owner = _owner(store)
    peer = homes.relay.keys["One"]
    owner.approve(peer.instance_id, peer.key_id, peer.label, peer)
    before = homes.relay.calls["ack"]
    assert homes.tick("Two", restart=True) == State.READY
    assert not store.ready_holds() and len(homes.received()) == 2
    assert homes.relay.calls["ack"] == before


@pytest.mark.parametrize("held", [False, True])
def test_foreign_slot_needs_owner_only_if_it_would_strand_held_mail(homes, held):
    if held:
        _hold_after_rotation(homes)
    else:
        homes.start()
    homes.use("Two")
    previous = identity.mail_key_path().read_bytes()
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    cloud.instance_id = "Third"
    cloud.instance_secret = homes.relay.devices["Third"] = uid()
    cloud.public_url = "https://third-app.example.test"
    config.save()
    if held:
        assert homes.tick("Two") == State.OWNER and identity.mail_key_path().read_bytes() == previous
        assert not homes.relay.live("Third")
    else:
        assert homes.tick("Two") == State.READY and homes.relay.live("Third")
        assert identity.read_snapshot().current.instance_id == "Third"


@pytest.mark.asyncio
async def test_runtime_lane_poll_and_stop(homes):
    service = homes.use("One")
    supervisor = RuntimeWorkSupervisor(reconcile_interval=3600)
    work = ExchangeWork(service.engine, supervisor)
    token = supervisor.register(RuntimeWorkLane.MAIL_EXCHANGE, work)
    loop = asyncio.get_running_loop()
    pulled = asyncio.Event()
    signal = lambda: loop.call_soon_threadsafe(pulled.set)
    homes.relay.after["pull"] = signal
    try:
        await supervisor.activate()
        await asyncio.wait_for(pulled.wait(), 5)
        assert homes.relay.calls == {"get": 2, "put": 1, "self": 1, "pull": 1}  # The second GET: whether it is still ours, before the owner is written down.
        await supervisor.unregister(token)
        assert work.service.state == State.READY
    finally:
        work.stop()
        await supervisor.stop()
    assert work.service.stop.is_set()


def test_stop_interrupts_a_one_byte_per_second_pull_and_replays(homes, monkeypatch):
    homes.start()
    homes.send()
    service = homes.use("Two")
    work = ExchangeWork(service.engine, None)
    work.service = service
    homes.relay.advance(33)
    homes.elapsed += 33
    started, done = threading.Event(), threading.Event()
    reader, writer = socket.socketpair()
    original = Connection.request

    with reader, writer, ThreadPoolExecutor(max_workers=2) as pool:
        def drip(data):
            headers, body = data.split(b"\r\n\r\n", 1)
            writer.sendall(headers + b"\r\n\r\n")
            for byte in body:
                writer.sendall(bytes([byte]))
                started.set()
                if done.wait(1):
                    return

        def request(conn, method, path, data, headers):
            original(conn, method, path, data, headers)
            assert path.endswith("/pull")
            pool.submit(drip, conn.data)

        def response(conn):
            result = http.client.HTTPResponse(reader)
            result.begin()
            return result

        with monkeypatch.context() as patch:
            patch.setattr(Connection, "connect", lambda conn: setattr(conn, "sock", reader))
            patch.setattr(Connection, "request", request)
            patch.setattr(Connection, "getresponse", response)
            worker = pool.submit(work._tick)
            try:
                assert started.wait(3) and not worker.done()
                work.stop()
                worker.result(timeout=1)
            finally:
                done.set()
                writer.close()
    assert not homes.received() and not homes.relay.calls["ack"]
    homes.relay.advance(121)
    homes.tick("Two", restart=True)
    homes.tick("Two")
    assert len(homes.received()) == 1 and not homes.relay.rows


def test_stop_interrupts_connect_before_sending(homes, monkeypatch):
    service = homes.use("One")
    work = ExchangeWork(service.engine, None)
    work.service = service
    started, ended = threading.Event(), threading.Event()

    def connect(conn):
        started.set()
        if conn.interrupted.wait(3):
            ended.set()
        raise TimeoutError

    monkeypatch.setattr(Connection, "connect", connect)
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(work._tick)
        assert started.wait(3)
        work.stop()
        worker.result(timeout=1)
        assert ended.wait(1) and not homes.relay.calls


def test_release_rejection_ends_locally(homes):
    store = _hold_after_rotation(homes)
    peer = homes.relay.keys["One"]
    _owner(store).approve(peer.instance_id, peer.key_id, peer.label, peer)
    assert store.ready_holds()
    homes.pipes.letters.clear()
    homes.tick("Two")
    attempts = homes.pipes.calls["open"]
    homes.tick("Two")
    assert homes.pipes.calls["open"] == attempts and not store.ready_holds()
    assert len(homes.received()) == 1 and not homes.relay.calls["refuse"]


def test_submission_can_run_between_two_opens(homes, monkeypatch):
    homes.start()
    homes.send()
    homes.send()
    service = homes.use("Two")
    with ThreadPoolExecutor(max_workers=1) as pool:
        def submit():
            nonlocal future
            future = pool.submit(service.send, "ses_bob", Address("alice", "one"), "hello", "reply")
            assert service.submitting.wait(5)

        future = None
        real_open = identity.open_letter

        def opened(*args, **kwargs):
            result = real_open(*args, **kwargs)
            monkeypatch.setattr(identity, "open_letter", real_open)
            submit()
            return result

        monkeypatch.setattr(identity, "open_letter", opened)
        homes.tick("Two")
        assert future.result(timeout=5).outcome == Outcome.ACCEPTED
    assert homes.pipes.calls["open"] == 1
    homes.tick("Two")
    assert homes.pipes.calls["open"] == 2


@pytest.mark.parametrize("remote,advertised,period", [(False, 300, 30), (True, 30, 30), (True, 300, 300)])
def test_poll_clock_and_remote_access_stop(homes, remote, advertised, period):
    from vibe import remote_access

    homes.relay.poll_after_seconds = advertised
    path = remote_access._connector_requested_path()
    if remote:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    service = homes.use("Two")
    service.tick()
    for seconds, pulls in [(period - 1, 1), (1, 2)]:
        homes.elapsed += seconds
        homes.relay.advance(seconds)
        service.tick()
        assert homes.relay.calls["pull"] == pulls
    path.unlink(missing_ok=True)
    homes.elapsed += 30
    homes.relay.advance(30)
    service.tick()
    assert homes.relay.calls["pull"] == 3


def test_remote_poll_drains_pages_without_another_ring(homes, monkeypatch):
    monkeypatch.setattr(mail_exchange, "connector_requested", lambda: True)
    homes.relay.poll_after_seconds = 300
    homes.relay.pull_cap = 1
    homes.start()
    for _ in range(3):
        assert homes.send().outcome == Outcome.ACCEPTED
    service = homes.use("Two")
    homes.relay.calls.clear()
    for elapsed, pulls in [(5, 1), (4, 1), (1, 2), (5, 3), (5, 4), (299, 4), (1, 5)]:
        homes.relay.advance(elapsed)
        homes.elapsed += elapsed
        service.tick(wake=not homes.relay.calls["pull"])
        assert homes.relay.calls["pull"] == pulls
        assert len(homes.received()) == min(3, pulls)
    assert not homes.relay.rows


def test_late_worker_samples_are_not_resume_events(homes, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(mail_exchange, "connector_requested", lambda: True)
    homes.relay.poll_after_seconds = 300
    monkeypatch.setattr(mail_exchange_work, "time", SimpleNamespace(monotonic=lambda: homes.elapsed))
    monkeypatch.setattr(mail_exchange_work, "_links", lambda: None)
    work = ExchangeWork(homes.use("One").engine, None)
    work._tick()
    for _ in range(7):
        homes.elapsed += 9  # A three-second sample, six seconds late.
        homes.relay.advance(9)
        work._tick()
    assert homes.relay.calls["pull"] == 1
    homes.elapsed += 30  # Both clocks run during a container pause.
    homes.relay.advance(30)
    work._tick()
    assert homes.relay.calls["pull"] == 2


def test_link_return_ignores_loopback_and_link_local(monkeypatch):
    from types import SimpleNamespace
    import psutil

    def addr(value):
        return SimpleNamespace(family=socket.AF_INET6 if ":" in value else socket.AF_INET, address=value)

    stats = {"up": SimpleNamespace(isup=True), "down": SimpleNamespace(isup=False)}
    links = {"up": [addr(a) for a in ("127.0.0.2", "::1", "169.254.5.6", "fe80::2%up", "192.0.2.1", "2001:db8::1")],
             "down": [addr("192.0.2.2")]}
    monkeypatch.setattr(psutil, "net_if_stats", lambda: stats)
    monkeypatch.setattr(psutil, "net_if_addrs", lambda: links)
    assert mail_exchange_work._links() == {("up", "192.0.2.1"), ("up", "2001:db8::1")}


def test_ring_during_pull_and_busy_lane_keeps_one_trailing_poll(homes, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    work = ExchangeWork(homes.use("One").engine, Mock())
    monkeypatch.setattr(mail_exchange_work, "time", SimpleNamespace(monotonic=lambda: homes.elapsed))
    monkeypatch.setattr(mail_exchange_work, "_links", lambda: None)
    homes.relay.after["pull"] = work.wake
    work._tick()
    work.supervisor.notify.assert_called_once_with(RuntimeWorkLane.MAIL_EXCHANGE)
    homes.elapsed = 1
    with monkeypatch.context() as locked:
        locked.setattr(mail_exchange, "MigrationFileLock", Mock(side_effect=mail_exchange.MigrationLockTimeout()))
        work._tick()
    homes.elapsed = 2
    work._tick()
    homes.elapsed = 5
    work._tick()
    assert homes.relay.calls["pull"] == 2
    for i in range(1, 6):
        homes.elapsed += 1
        work.wake()
        work._tick()
        assert homes.relay.calls["pull"] == 2 + (i == 5)
    work.stop()
    work.wake()
    assert work._tick() is None
    assert homes.relay.calls["pull"] == 3


def test_sleep_and_link_return_prompt_poll_without_resetting_pauses(homes, monkeypatch):
    from types import SimpleNamespace

    awake = 0
    links = frozenset({"a"})
    monkeypatch.setattr(mail_exchange_work, "time", SimpleNamespace(monotonic=lambda: awake))
    monkeypatch.setattr(mail_exchange_work, "_links", lambda: links)
    work = ExchangeWork(homes.use("One").engine, None)
    work._tick()
    for i in range(2):
        homes.elapsed += 3
        awake += 3
        work._tick()
    assert homes.relay.calls["pull"] == 1
    homes.elapsed += 2  # macOS: the loop clock did not advance during sleep.
    work._tick()
    assert homes.relay.calls["pull"] == 2
    for links in (frozenset(), frozenset({"a"})):
        homes.elapsed += 3
        awake += 3
        work._tick()
        assert homes.relay.calls["pull"] == 2 + bool(links)
    service = work.service
    until = mail_exchange._now() + 900
    service._pause(State.REBIND)
    service.delays["pull", ""] = mail_exchange._Delay(until, 4)
    service.delays["notes", ""] = mail_exchange._Delay(until, 1, network=True)
    service.limits["notes"] = until
    homes.elapsed += 10
    service.tick(wake=True)
    assert (service.retry_at, service.failures, service.state) == (until, 1, State.REBIND)
    assert ("notes", "") in service.delays
    links = frozenset({"b"})
    work._tick()
    assert (service.retry_at, service.failures, service.state) == (until, 1, State.REBIND)
    assert service.delays == {("pull", ""): mail_exchange._Delay(until, 4)} and service.limits["notes"] == until
    assert homes.relay.calls["pull"] == 3


def test_resume_before_wifi_waits_for_news_then_link_return_polls_immediately(homes, monkeypatch):
    from unittest.mock import Mock

    links = frozenset({"a"})
    monkeypatch.setattr(mail_exchange_work, "_links", lambda: links)
    work = ExchangeWork(homes.use("One").engine, Mock())
    work._tick()
    server = homes.relay
    order = []
    server.after.update(self=lambda: order.append("news"), pull=lambda: order.append("pull"))
    monkeypatch.setattr(PeerMailStore, "expire_holds", lambda store: order.append("expiry"))
    links = frozenset()
    homes.elapsed += 3601
    server.advance(3601)
    server.losses["self"] = "before"
    work._tick()
    assert not order and work.service.retry_at > mail_exchange._now()
    work.wake()  # A ring cannot lift even a network-only pause.
    work._tick()
    assert not order and server.calls["self"] == 2
    links = frozenset({"a"})
    homes.elapsed += 2
    server.advance(2)
    work._tick()
    assert order == ["news", "pull", "expiry"]
    work._tick()
    assert server.calls["pull"] == 2 and work.service.state == State.READY


def test_expiry_cannot_shadow_absent_or_pass_a_submit_yield(homes, monkeypatch):
    from unittest.mock import Mock

    expired = Mock(side_effect=mail_exchange._Pause(State.RETRY))
    monkeypatch.setattr(mail_exchange._Round, "expire", expired)
    homes.relay.override["get"] = 404, b"not deployed"
    assert homes.tick("One") == State.ABSENT
    expired.assert_called_once()
    homes.relay.override.clear()
    assert homes.tick("One", restart=True) == State.ABSENT
    assert homes.relay.calls["get"] == 1
    expired.reset_mock()
    homes.use("Two").submitting.set()
    assert homes.tick("Two") == State.READY
    expired.assert_not_called()


def test_resume_reconciles_and_collects_before_expiry(homes, monkeypatch):
    homes.start()
    homes.send()
    homes.relay.advance(3601)
    order = []
    for action in ("self", "notes", "pull"):
        homes.relay.after[action] = lambda name=action: order.append(name)
    expire = PeerMailStore.expire_holds

    def observe(store):
        order.append("expiry")
        return expire(store)

    monkeypatch.setattr(PeerMailStore, "expire_holds", observe)
    assert homes.tick("One") == State.READY
    assert order == ["self", "notes", "pull", "expiry"]


def test_idle_and_note_poll_intervals(homes):
    homes.start()
    server = homes.relay
    server.calls.clear()
    homes.tick("One")
    assert server.calls == {"pull": 1}
    homes.send()
    for _ in range(2):
        server.advance(31)
        homes.tick("One")
    assert server.calls["notes"] == 2
    server.advance(600)
    homes.tick("One")
    assert server.calls["notes"] == 3
    server.advance(300)
    homes.tick("One")
    assert server.calls["notes"] == 4
    server.advance(21 * 86400)
    homes.tick("One")
    assert server.calls["notes"] == 4


def test_validation_precedes_even_first_registration_and_helper(homes, monkeypatch):
    service = homes.use("One")
    target = Address("bob", "two")
    with pytest.raises(mail.MailError, match="too_large"):
        service.send("ses_alice", target, "\n", "letter")
    with pytest.raises(mail.MailError, match="not_found"):
        service.send("ses_alice", target, "Re", "private", reply_to="nonexistent")
    with pytest.raises(mail.MailError, match="not_a_bot"):
        service.send("not-a-session", target, "valid", "body")
    monkeypatch.setattr(mail, "SENDER_HOURLY", 1)
    from tests.test_mail_peer import BOB, _friend
    peer = homes.store("One")
    with peer.store.engine.begin() as conn:
        _friend(conn, BOB, peer.binding)
    peer.queue("ses_alice", BOB, "carol", "", "text")
    with pytest.raises(mail.MailError, match="rate_limited"):
        service.send("ses_alice", Address("carol", BOB.label), "subject", "one more")
    with pytest.raises(mail.MailError, match="not_a_friend"):
        homes.send()
    assert not homes.relay.calls and not homes.pipes.calls


def test_blocked_author_needs_no_lookup_and_blocked_label_spends_misses(homes):
    store = _hold_after_rotation(homes)
    parent, = homes.received()
    _read_letters(homes.store("Two").store, "bob", parent.id)
    service = homes.use("Two")
    _owner(store).block("One")
    calls = homes.relay.calls.copy()
    assert service.send("ses_bob", None, "Re", "text", reply_to=parent.id).outcome == Outcome.BLOCKED
    assert homes.relay.calls == calls
    for _ in range(10):
        assert service.send("ses_bob", Address("alice", "one"), "test", "text").outcome == Outcome.BLOCKED
    with pytest.raises(mail.MailError, match="rate_limited"):
        service.send("ses_bob", Address("alice", "one"), "test", "text")
    assert homes.relay.calls["lookup"] == calls["lookup"] + 10


def test_miss_limit_is_per_bot(homes):
    homes.start()
    service = homes.use("One")
    calls = homes.relay.calls.copy()
    with pytest.raises(mail.MailError, match="not_a_friend"):
        service.send("ses_alice", Address("bob", "unknown"), "test", "text")
    assert homes.relay.calls == calls
    # A local friend can be offline. Only actual misses consume the lookup budget.
    del homes.relay.registered["Two"]
    for _ in range(10):
        assert homes.send().outcome == Outcome.NO_MAILBOX
    homes.relay.registered["Two"] = homes.relay.devices["Two"]
    calls = homes.relay.calls.copy()
    with pytest.raises(mail.MailError, match="rate_limited"):
        homes.send()
    assert homes.relay.calls == calls
    assert service.send("ses_carol", Address("bob", "two"), "test", "text").outcome == Outcome.ACCEPTED
    homes.relay.advance(60)
    assert homes.send().outcome == Outcome.ACCEPTED


def test_one_bad_sender_and_notes_do_not_stop_other_letters_or_outbox(homes):
    homes.start()
    relay = homes.relay
    homes.send()
    homes.send()
    bad, good = relay.rows.values()
    # One sender is not a friend, the other is healthy.
    relay.keys["Other"] = replace(relay.keys["One"], instance_id="Other", label="two")
    relay.devices["Other"] = relay.registered["Other"] = uid()
    homes.pipes.letters[bad.row["sealed"]][2]["sender_id"] = "Other"
    service = homes.use("Two")
    dest = Address("alice", "one")
    assert service.send("ses_bob", dest, "hello", "message").outcome == Outcome.ACCEPTED
    relay.losses["send"] = "before"
    outgoing = service.send("ses_bob", dest, "hello", "message")
    assert outgoing.outcome == Outcome.WAITING
    relay.advance(32)
    relay.override["notes"] = 429, {"error": "rate_limited"}
    assert homes.tick("Two") == State.RETRY
    assert good.row["id"] not in relay.rows and bad.row["id"] not in relay.rows
    assert homes.outcome("Two", outgoing.letter_id) == Outcome.ACCEPTED
    homes.send()
    relay.advance(35)
    homes.tick("Two")
    assert len(homes.received()) == 2 and relay.calls["notes"] == 1
    relay.keys["Other"] = replace(relay.keys["Other"], label="other")
    relay.advance(61)
    homes.tick("Two")
    assert bad.row["id"] not in relay.rows and len(homes.received()) == 2


def test_bad_curve_cannot_pin_or_stall_retries(homes):
    homes.start()
    relay = homes.relay
    old = relay.keys["Two"]
    relay.keys["Third"] = replace(old, instance_id="Third", label="third")
    relay.devices["Third"] = relay.registered["Third"] = uid()
    relay.global_bytes = 1024**3
    relay.marks["Third"] = {("One", relay.keys["One"].key_id)}
    bad = homes.send()
    service = homes.use("One")
    with service.engine.begin() as conn:
        _friend(conn, relay.keys["Third"], Binding("https://backend.test", "One"))
    good = service.send("ses_alice", Address("bob", "third"), "hello", "letter")
    assert bad.outcome == good.outcome == Outcome.WAITING
    x = custody.encode_field(bytes(32))
    relay.keys["Two"] = replace(old, seal_key=x, key_id=key_id(x, old.sign_key))
    relay.global_bytes = 0
    relay.advance(40)
    homes.tick("One")
    assert homes.outcome("One", bad.letter_id) == Outcome.WAITING
    assert homes.outcome("One", good.letter_id) == Outcome.ACCEPTED
    assert homes.send().outcome == Outcome.UNAVAILABLE
    relay.keys["Two"] = old
    assert homes.send().outcome == Outcome.ACCEPTED


def test_open_refill_resumes_same_token_and_does_not_pull_again_while_full(homes, monkeypatch):
    homes.start()
    monkeypatch.setattr(mail_peer, "OPENS_PER_MINUTE", 1)
    homes.send()
    homes.send()
    homes.tick("Two")
    row, = homes.relay.rows.values()
    pulls, token = homes.relay.calls["pull"], row.row["lease_token"]
    homes.relay.advance(31)
    homes.tick("Two")
    assert homes.relay.calls["pull"] == pulls and len(homes.received()) == 1
    homes.relay.advance(30)
    homes.tick("Two")
    assert len(homes.received()) == 2 and row.row["lease_token"] == token
    assert not homes.relay.rows and homes.relay.calls["pull"] == pulls


@pytest.mark.parametrize("damage", ["unreadable", "extended", "cooldown"])
def test_off_even_when_snapshot_or_marker_unusable(homes, damage):
    homes.start()
    homes.send()
    relay = homes.relay
    relay.losses["ack"] = "before"
    homes.tick("Two")
    service = homes.use("Two")
    if damage == "cooldown":
        relay.override["pull"] = 404, {"error": "not_found"}
        assert homes.tick("Two") == State.ABSENT
    else:
        with service.engine.begin() as conn:
            table = models.state_meta
            marker = json.loads(conn.scalar(table.select().with_only_columns(table.c.value_json).filter_by(key="mail.exchange")))
            raw = "[" if damage == "unreadable" else json.dumps(dict(marker, future=1))
            conn.execute(table.update().filter_by(key="mail.exchange").values(value_json=raw))
    identity.mail_key_path().write_bytes(b"unreadable")
    homes.switch_off("Two")
    assert homes.tick("Two") == State.OFF
    assert not relay.live("Two") and relay.calls["delete"] == 1


def test_exchange_scan_withdraws_on_last_close_without_waiting_for_the_poll(homes):
    work = ExchangeWork(homes.use("One").engine, None)
    assert work.scan(limit=1, occupied=set(), cursor=None)[0]
    assert work._tick() and homes.relay.live("One")
    homes.switch_off("One")  # Same clock, running service, no ring hint.
    assert work.scan(limit=1, occupied=set(), cursor=None)[0]
    assert work._tick() is None and not homes.relay.live("One")
    assert homes.relay.calls["delete"] == 1


def test_reopen_during_withdrawal_schedules_an_immediate_scan(homes, monkeypatch):
    work = ExchangeWork(homes.use("One").engine, None)
    assert work.scan(limit=1, occupied=set(), cursor=None)[0] and work._tick()
    homes.switch_off("One")
    withdraw = mail_exchange._Round.withdraw

    def reopen(round_):
        withdraw(round_)
        with round_.engine.begin() as conn:
            conn.execute(models.mail_names.update().filter_by(bot="alice").values(closed_at=None, generation=uid()))
        assert not work.scan(limit=1, occupied={"exchange"}, cursor=None)[0]

    monkeypatch.setattr(mail_exchange._Round, "withdraw", reopen)
    assert work.scan(limit=1, occupied=set(), cursor=None)[0]
    assert work._tick() == 1 and not homes.relay.live("One")
    assert work.scan(limit=1, occupied=set(), cursor=None)[0] and work._tick() and homes.relay.live("One")


def test_off_dormant_marker_needs_no_worker(homes):
    homes.relay.override["get"] = 404, {"error": "not_found"}
    assert homes.tick("One") == State.ABSENT
    homes.switch_off("One")
    work = ExchangeWork(homes.use("One").engine, None)
    assert work.scan(limit=1, occupied=set(), cursor=None) == ([], False)
    assert homes.relay.calls == {"get": 1} and not homes.pipes.calls


def test_off_after_pairing_change_retires_old_obligation_without_relay_call(homes):
    homes.start()
    service = homes.use("One")
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_id = "Third"
    config.remote_access.vibe_cloud.instance_secret = uid()
    config.save()
    homes.switch_off("One")
    calls = homes.relay.calls.copy()
    work = ExchangeWork(service.engine, None)
    assert work.scan(limit=1, occupied=set(), cursor=None)[0]
    assert work._tick() is None
    assert work.scan(limit=1, occupied=set(), cursor=None) == ([], False)
    assert homes.relay.calls == calls


def test_lost_send_then_full_then_off_still_collects_proof(homes):
    homes.start()
    relay = homes.relay
    relay.losses["send"] = "after"
    sent = homes.send()
    assert sent.outcome == Outcome.WAITING and len(relay.rows) == 1
    relay.override["send"] = 409, {"error": "mailbox_full"}
    homes.tick("One", restart=True)
    assert homes.outcome("One", sent.letter_id) == Outcome.WAITING
    homes.tick("Two")
    homes.switch_off("Two")
    homes.tick("Two")
    relay.advance()
    homes.tick("One")
    assert homes.outcome("One", sent.letter_id) == Outcome.TAKEN


@pytest.mark.parametrize("lost_send", [True, False])
def test_late_receipt_clears_uncertainty_and_failure_notice_after_outage(homes, lost_send):
    homes.start()
    server = homes.relay
    if lost_send:
        server.losses["send"] = "after"
    sent = homes.send()
    homes.tick("Two")
    assert len(server.receipts) == 1 and len(homes.received()) == 1
    server.advance(14 * 86400)
    server.losses["get"] = "before"
    assert homes.tick("One", restart=True) == State.RETRY
    server.advance(31)
    server.losses["get"] = "before"
    assert homes.tick("One") == State.RETRY
    expected = Outcome.NOT_CONFIRMED if lost_send else Outcome.EXPIRED
    assert homes.outcome("One", sent.letter_id) == expected
    store = homes.store("One").store
    with store.engine.connect() as conn:
        assert mail_failures.count(conn, "alice") == 1
    server.advance(6 * 86400)
    assert store.purge(1) == 0
    homes.tick("One", restart=True)
    assert homes.outcome("One", sent.letter_id) == Outcome.TAKEN and not server.receipts
    with store.engine.connect() as conn:
        assert not mail_failures.count(conn, "alice")
    assert store.purge(1) == 1


@pytest.mark.parametrize("receipt_first", [True, False])
@pytest.mark.parametrize("lose_retry", [True, False])
def test_receipt_outweighs_a_failure_for_a_second_copy_in_either_order(homes, receipt_first, lose_retry):
    homes.start()
    server = homes.relay
    server.losses["send"] = "after"
    sent = homes.send()
    server.advance(120)
    if lose_retry:
        server.losses["send"] = "after"
    homes.tick("One", restart=True)
    first, second = server.rows
    assert {row.row["letter_id"] for row in server.rows.values()} == {sent.letter_id}
    store = homes.store("One").store
    if receipt_first:
        server.rows[second].lease = server.now + timedelta(minutes=5)
        homes.tick("Two")
        homes.tick("One", restart=True)
        assert homes.outcome("One", sent.letter_id) == Outcome.TAKEN
        homes.send()  # Unrelated mail keeps collection active after the receipt.
    server.note(second, "key_replaced")
    homes.tick("One", restart=True)
    assert not server.notes
    if not receipt_first:
        assert homes.outcome("One", sent.letter_id) == Outcome.KEY_REPLACED
        with store.engine.connect() as conn:
            assert mail_failures.count(conn, "alice") == 1
        homes.tick("Two")
        assert first in server.receipts
        # Only the most recent possible departure still has a live window.
        server.advance(21 * 86400 - 1)
        assert not store.purge(1)
        homes.tick("One", restart=True)
    assert not server.receipts and homes.outcome("One", sent.letter_id) == Outcome.TAKEN
    with store.engine.connect() as conn:
        assert not mail_failures.count(conn, "alice")


def test_late_refusal_refines_local_expiry_without_another_notice(homes):
    homes.start()
    sent = homes.send("absent")
    homes.relay.advance(13 * 86400)
    homes.tick("Two")
    assert homes.relay.notes
    homes.relay.advance(86400)
    client = homes.store("One")
    client.expire_acceptances()
    assert homes.outcome("One", sent.letter_id) == Outcome.EXPIRED
    client.receipt(sent.letter_id, session_id="ses_alice", answering=True)
    homes.relay.advance(86400)
    homes.tick("One", restart=True)
    assert not homes.relay.notes and homes.outcome("One", sent.letter_id) == Outcome.REFUSED
    with client.store.engine.connect() as conn:
        assert not mail_failures.count(conn, "alice")


def test_a_letter_that_was_deleted_with_its_addressee_is_not_said_to_have_arrived(homes, monkeypatch):
    """The devices lead, 01-02: whoever hands a computer on deletes its entry. For fourteen days the sender read "left at avibe.bot", and then "may have arrived"."""
    from vibe.mail_cli import OUTCOME_SENTENCES

    homes.start()
    sent, relay = homes.send(), homes.relay
    homes.tick("One", restart=True)
    relay.calls.clear()
    relay.delete("Two")
    homes.tick("One", restart=True)
    assert homes.outcome("One", sent.letter_id) == "accepted" and not relay.calls["gone"]  # Of a minute ago nobody asks.
    relay.advance(601)
    homes.tick("One", restart=True)
    assert homes.outcome("One", sent.letter_id) == Outcome.AVIBE_GONE and relay.calls["gone"] == 1
    with homes.store("One").store.engine.connect() as conn:
        assert mail_failures.count(conn, "alice") == 1  # Its partner is told.
    assert "deleted at avibe.bot" in OUTCOME_SENTENCES["avibe_gone"] and "arrived" not in OUTCOME_SENTENCES["avibe_gone"]
    relay.advance(3601)
    homes.tick("One")
    assert relay.calls["gone"] == 1  # Nothing is unconfirmed any more.


def test_an_addressee_that_only_sleeps_or_has_closed_its_mailbox_is_not_gone(homes):
    homes.start()
    sent = homes.send()
    homes.relay.registered.pop("Two", None)
    for n in range(3):
        homes.relay.advance(3601)
        homes.tick("One")
    assert homes.outcome("One", sent.letter_id) == "accepted" and homes.relay.calls["gone"] == 3  # Once an hour.


def test_an_avibe_bot_that_does_not_know_the_question_stops_no_mail(homes):
    homes.start()
    homes.send()
    homes.relay.override["gone"] = 404, b"<html>"
    homes.relay.advance(601)
    assert homes.tick("One") == State.READY and homes.relay.calls["gone"] == 1
    second = homes.send()
    homes.tick("Two")
    homes.tick("One")
    assert homes.outcome("One", second.letter_id) == "taken" and len(homes.received()) == 2


def test_who_is_unconfirmed_is_read_in_pages_by_the_index(homes):
    from sqlalchemy import select

    homes.start()
    for _ in range(3):
        homes.send()
        homes.relay.advance(1)
    store = homes.store("One")
    assert store.unconfirmed_at("", 2) == ([], "")  # Of a minute ago nobody asks.
    homes.relay.advance(601)
    (ids, after), c = store.unconfirmed_at("", 2), models.mail_outbox.c
    assert ids == ["Two"] and after and store.unconfirmed_at(after, 9) == (["Two"], "")
    asked = []
    with store.store.engine.begin() as conn:
        last = conn.scalars(select(c.row_id).order_by(c.accepted_at.desc())).first()
        conn.execute(c.row_id.table.update().where(c.row_id == last).values(accepted_at=after, target_id="Four"))  # In the very moment in which the page ends.
    assert "Four" in store.unconfirmed_at("", 2)[0] + store.unconfirmed_at(after, 9)[0] and store.unconfirmed_at(after, 9)[0] == ["Four", "Two"]
    with store.store.engine.begin() as conn:
        conn.execute(models.mail_outbox.update().values(stranger=True))
    event.listen(store.store.engine, "before_cursor_execute", lambda conn, cursor, sql, args, *_: asked.append((sql, args)) if "FROM mail_outbox" in sql else None)
    assert store.unconfirmed_at("", 2)[0] == []  # Of a stranger's nothing more is ever told.
    with store.store.engine.connect() as conn:
        plan = [row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + asked[0][0], asked[0][1])]
    assert len(plan) == 1 and "SEARCH" in plan[0] and "ix_mail_outbox_accepted" in plan[0]  # No sorting, and nothing older than the page.


def test_an_answer_about_somebody_else_closes_nothing(homes):
    homes.start()
    sent = homes.send()
    homes.relay.override["gone"] = 200, {"gone": ["Three"]}
    homes.relay.advance(601)
    homes.tick("One")
    assert homes.outcome("One", sent.letter_id) == "accepted"


def test_receipt_must_fit_one_letter_and_cannot_be_replayed_for_another(homes):
    homes.start()
    first, second = homes.send(), homes.send()
    homes.tick("Two")
    relay = homes.relay
    answers = {item["letter_id"]: item for _, item, _ in relay.receipts.values()}
    left, right = answers[first.letter_id], answers[second.letter_id]
    assert left["receipt"] != right["receipt"]
    left["receipt"] = right["receipt"]
    homes.tick("One")
    assert not relay.receipts
    assert homes.outcome("One", first.letter_id) == Outcome.ACCEPTED
    assert homes.outcome("One", second.letter_id) == Outcome.TAKEN
    with homes.use("One").engine.connect() as conn:
        assert not mail_failures.count(conn, "alice")
    relay.advance(14 * 86400)
    homes.tick("One", restart=True)
    assert homes.outcome("One", first.letter_id) == Outcome.EXPIRED
    assert homes.outcome("One", second.letter_id) == Outcome.TAKEN


def test_lost_acceptance_still_collects_a_definitive_note_after_giving_up(homes):
    # No positive send receipt exists to drive polling. A refusal can arrive
    # after the last retry, even across restarts and a history purge.
    homes.start()
    server = homes.relay
    server.losses["send"] = "after"
    pending = homes.send("absent")
    assert pending.outcome == Outcome.WAITING and len(server.rows) == 1
    server.advance(86401)
    server.losses["get"] = "before"
    assert homes.tick("One", restart=True) == State.RETRY
    assert homes.outcome("One", pending.letter_id) == Outcome.WAITING
    server.advance(30)
    server.losses["get"] = "before"
    assert homes.tick("One") == State.RETRY
    service = homes.use("One")
    assert homes.outcome("One", pending.letter_id) == Outcome.NOT_CONFIRMED
    with service.engine.connect() as conn:
        assert mail_failures.count(conn, "alice") == 1
    homes.tick("Two")
    assert server.notes
    assert MailStore(service.engine).purge(1) == 0
    homes.tick("One", restart=True)
    service = homes.use("One")
    assert not server.notes and homes.outcome("One", pending.letter_id) == Outcome.REFUSED
    with service.engine.connect() as conn:
        assert mail_failures.count(conn, "alice") == 1
    polls = server.calls["notes"]
    server.advance(901)
    homes.tick("One")
    assert server.calls["notes"] > polls
    assert not MailStore(service.engine).purge(1)
    polls = server.calls["notes"]
    server.advance(20 * 86400)
    homes.tick("One", restart=True)
    assert server.calls["notes"] == polls
    assert MailStore(service.engine).purge(1) == 1
    with service.engine.connect() as conn:
        assert not mail_failures.count(conn, "alice")


def test_lost_answer_then_changed_key_counts_one_failure_without_another_send(homes):
    homes.start()
    server = homes.relay
    server.losses["send"] = "after"
    lost = homes.send()
    assert lost.outcome == Outcome.WAITING and lost.attempted_at and len(server.rows) == 1
    homes.use("Two")
    slot = identity.install_candidate(identity.create_candidate()).current
    server.keys["Two"] = replace(server.keys["Two"], seal_key=slot.seal_key, sign_key=slot.sign_key, key_id=slot.key_id)
    for _ in range(2):
        homes.tick("One", restart=True)
        assert homes.outcome("One", lost.letter_id) == Outcome.NOT_CONFIRMED
        assert server.calls["send"] == 1
        with homes.use("One").engine.connect() as conn:
            assert mail_failures.count(conn, "alice") == 1


def test_reauthorized_friend_replaces_the_pin_without_an_incoming_letter(homes):
    homes.start()
    assert homes.send().outcome == Outcome.ACCEPTED
    homes.use("Two")
    slot = identity.install_candidate(identity.create_candidate()).current
    peer = replace(homes.relay.keys["Two"], seal_key=slot.seal_key, sign_key=slot.sign_key, key_id=slot.key_id)
    homes.relay.keys["Two"] = peer
    changed = homes.send()
    assert changed.outcome == Outcome.KEY_CHANGED and changed.row_id is changed.letter_id is None
    assert not _owner(homes.store("One")).questions()
    with homes.use("One").engine.begin() as conn:
        conn.execute(models.mail_friends.delete().filter_by(instance_id="Two"))
    homes.make_friends()
    assert homes.send().outcome == Outcome.ACCEPTED and homes.relay.calls["send"] == 2


def test_slow_pull_queues_only_from_known_pin(homes, monkeypatch):
    homes.start()
    homes.send()
    service = homes.use("One")
    with service.engine.begin() as conn:
        _friend(conn, replace(homes.relay.keys["Two"], label="new", instance_id="New"), Binding("https://backend.test", "One"))
    monkeypatch.setattr(mail_exchange, "_SUBMIT_WAIT", .05)
    results = []

    def contend():
        with ThreadPoolExecutor(max_workers=1) as pool:
            for name in ("two", "new"):
                results.append(pool.submit(service.send, "ses_alice", Address("bob", name), "hello", "letter").result(3))

    homes.relay.after["pull"] = contend
    homes.tick("One")
    assert [r.outcome for r in results] == [Outcome.WAITING, Outcome.UNAVAILABLE]
    homes.tick("One")
    assert homes.outcome("One", results[0].letter_id) == Outcome.ACCEPTED


def test_clock_correction_and_hourly_address_guard(homes):
    homes.start()
    relay = homes.relay
    relay.now -= timedelta(days=30)
    homes.use("One").tick()
    assert relay.calls["pull"] == relay.calls["self"] == 3
    relay.advance(3601)
    relay.keys["One"] = replace(relay.keys["One"], label="renamed")
    assert homes.tick("One") == State.RETRY
    assert relay.calls["self"] == 4 and relay.calls["pull"] == 3


def test_header_deadline_rate_limit_and_post_connect_fence(homes, monkeypatch):
    relay = homes.relay
    relay.chunked = True
    homes.start()
    checks, asked = [], relay.calls["get"]

    def fence():
        checks.append(1)
        if len(checks) == 2:
            raise identity.MailStateConflictError()

    conn = Relay(("https://backend.test", "One", relay.devices["One"]), fence)
    with pytest.raises(identity.MailStateConflictError):
        conn.get()
    assert relay.calls["get"] == asked  # It never went out.
    relay.override["send"] = (429, {"error": "rate_limited"})
    for delay, expected in ((None, 0), (999999, 3600)):
        relay.retry = delay
        with pytest.raises(RelayError) as failure:
            conn.send(relay.keys["One"].key_id, relay.keys["Two"], uid(), "sealed")
        assert failure.value.retry_after == expected
        relay.advance(3600)
    relay.stall = True
    monkeypatch.setattr(mail_relay, "_DEADLINE", .1)
    with pytest.raises(RelayError, match="unreachable"):
        conn.get()
    assert relay.interrupted


def test_transfer_bars_old_device_and_retires_published_key(homes):
    homes.start()
    sent = homes.send()
    server = homes.relay
    server.retire("Two", transfer=True)
    assert homes.tick("Two", restart=True) == State.REBIND
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_secret = server.devices["Two"] = uid()
    config.save()
    assert homes.tick("Two") == State.OWNER
    assert homes.pipes.calls["provision"] == 2 and not server.live("Two")
    homes.tick("One")
    assert homes.outcome("One", sent.letter_id) == Outcome.KEY_REPLACED


def test_day_fourteen_is_expired_not_delivered(homes):
    homes.start()
    sent = homes.send()
    server = homes.relay
    row, = server.rows.values()
    server.advance(14 * 86400 - 550)
    # Final ten minutes ignore the normal handout pause but not a live lease.
    row.next = row.expires
    relay = Relay(("https://backend.test", "Two", server.devices["Two"]), lambda: None)
    key = server.keys["Two"].key_id
    first, = relay.pull(key, server.friends_state["Two"]).letters
    assert not relay.pull(key, server.friends_state["Two"]).letters
    server.advance(121)
    last, = relay.pull(key, server.friends_state["Two"]).letters
    stale = relay.settle(key, [Receipt(first.id, first.lease_token, None)])
    assert stale == {first.id}
    server.advance(310)
    assert not relay.pull(key, server.friends_state["Two"]).letters
    server.advance(120)
    assert relay.settle(key, [Receipt(last.id, last.lease_token, None)]) == {last.id}
    homes.tick("One")
    assert homes.outcome("One", sent.letter_id) == Outcome.EXPIRED
    assert not server.rows


def test_same_owner_repair_can_settle_while_withdrawn(homes):
    homes.start()
    homes.send()
    homes.send("absent")
    server = homes.relay
    key = server.keys["Two"].key_id
    relay = Relay(("https://backend.test", "Two", server.devices["Two"]), lambda: None)
    first, second = relay.pull(key, server.friends_state["Two"]).letters
    relay.delete(relay.get().state)
    server.devices["Two"] = uid()
    relay = Relay(("https://backend.test", "Two", server.devices["Two"]), lambda: None)
    assert not relay.settle(key, [Receipt(first.id, first.lease_token, None)])
    assert not relay.settle(key, [Receipt(second.id, second.lease_token, "refused")])
    assert not server.rows and len(server.notes) == 1


def test_relay_checks_proof_and_not_just_key_id(homes):
    homes.start()
    slot = identity.read_snapshot().current
    relay = Relay(("https://backend.test", "Two", homes.relay.devices["Two"]), lambda: None)
    with pytest.raises(RelayError, match="invalid_request"):
        relay.put(relay.get().state, slot, custody.encode_field(bytes(64)))


def test_account_limit_does_not_extend_across_routes(homes):
    homes.start()
    server = homes.relay
    homes.send()
    row, = server.rows.values()
    row.to, row.size = "Third", 16 * 1024**2  # Existing occupancy, no bulk fixture.
    pending = homes.send()
    assert pending.outcome == Outcome.WAITING
    row.size = 4144
    server.advance(3599)
    homes.tick("One")
    assert server.calls["send"] == 2 and server.calls["pull"] == 3
    server.advance(1)
    homes.tick("One")
    assert homes.outcome("One", pending.letter_id) == Outcome.ACCEPTED


def test_unexpected_failure_reports_only_type_and_place(homes, monkeypatch, caplog):
    homes.start()

    def fail(*args):
        raise TypeError("do not log this data")

    monkeypatch.setattr(PeerMailStore, "ready_holds", fail)
    assert homes.tick("One") == State.RETRY
    assert "holds: TypeError" in caplog.text and "do not log" not in caplog.text
    assert homes.relay.calls["pull"] == 3


def test_ten_loud_friends_do_not_hold_up_the_letter_of_a_quiet_one(homes, monkeypatch):
    """Theirs lie at avibe.bot before it, more than can be opened in many minutes. None of them costs an opening."""
    from core import mail_peer

    homes.start()
    sent = homes.send()
    assert sent.outcome == Outcome.ACCEPTED
    quiet, = homes.relay.rows.values()
    homes.relay.rows.clear()
    now, loud = homes.relay.now, [f"Loud{n}" for n in range(10)]
    for name in loud:
        for _ in range(30):
            key = uid()
            homes.relay.rows[key] = SimpleNamespace(**{**vars(quiet), "sender": name, "account": name, "row": dict(
                quiet.row, id=key, letter_id=uid(), sender=dict(instance_id=name, key_id=quiet.row["sender"]["key_id"]))})
    homes.relay.rows[quiet.row["id"]] = quiet
    with homes.use("Two").engine.begin() as conn:
        conn.execute(models.mail_decisions.insert(), [dict(
            backend_origin="https://backend.test", local_instance_id="Two", recipient_key_id="k", kind=1, sender_id=name, letter_id=uid(),
            sender_key_id="k", action="refused", charged_at=now.isoformat()) for name in loud for _ in range(mail_peer.THEN_DAILY)])
        conn.execute(models.mail_open_limits.insert(), [dict(
            backend_origin="https://backend.test", local_instance_id="Two", kind="day", entry_id=uid(), expires_at=(now + timedelta(days=1)).isoformat())
            for _ in range(10 * mail_peer.THEN_DAILY)])
    monkeypatch.setattr(mail_peer, "WHOLE_DAILY", 10 * mail_peer.THEN_DAILY)
    opened = homes.pipes.calls["open"]
    for _ in range(301 // homes.relay.pull_cap + 1):  # One page after the other, without a pause: no minute goes by.
        assert homes.tick("Two") == State.READY
    assert [letter.body for letter in homes.received()] == ["private message"] and homes.pipes.calls["open"] == opened + 1
    assert len(homes.relay.rows) == 300  # They wait. Nothing is refused, nothing is lost.


def test_a_letter_that_only_lacks_its_answer_waits_for_no_limit(homes, monkeypatch):
    """Stored, and then the answer to avibe.bot was lost. The day of its writer may be full by now: it is no new letter."""
    from core import mail_peer

    homes.start()
    sent = homes.send()
    homes.relay.override["ack"] = (503, {"error": "unavailable"})
    homes.tick("Two")
    assert len(homes.received()) == 1 and homes.relay.rows
    del homes.relay.override["ack"]
    monkeypatch.setattr(mail_peer, "PEER_HOURLY", 1)
    homes.relay.advance(130)
    assert homes.tick("Two", restart=True) == State.READY
    assert not homes.relay.rows and homes.tick("One") == State.READY and homes.outcome("One", sent.letter_id) == "taken"
    assert len(homes.received()) == 1


def test_turn_manager_mail_lanes_keep_remote_access_and_custody_lazy():
    """Importing the controller's mail lanes must not eagerly pull remote_access/api/custody into startup."""
    import subprocess
    import sys

    probe = (
        "import json, sys\n"
        "from core.mail_comes_down import FromAvibes\n"
        "from core.mail_exchange_work import ExchangeWork\n"
        "from core.mail_fetch import LargeFiles\n"
        "from core.mail_goes_up_lane import GoesUp\n"
        "from core.mail_junk import JunkJudge\n"
        "from core.mail_notice import MailNoticeHandler\n"
        "from core.mail_sending_lane import OutgoingMail\n"
        "forbidden = ['vibe.remote_access', 'vibe.api', 'core.mail_relay', 'core.mail_store', 'vibe.mail_custody']\n"
        "loaded = [name for name in forbidden if name in sys.modules]\n"
        "print(json.dumps(loaded))\n"
    )
    repo_root = str(Path(__file__).resolve().parents[1])
    proc = subprocess.run([sys.executable, "-c", probe], cwd=repo_root, capture_output=True, text=True, check=True)
    assert json.loads(proc.stdout) == []

