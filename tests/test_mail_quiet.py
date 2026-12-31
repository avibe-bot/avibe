"""Quiet policy is local to the receiving writer, never a transport decision."""
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
import json
import sqlite3

import pytest
from sqlalchemy import select

from core import inbox_events, mail, mail_notice, mail_quiet
from core.handlers.mail import _send_numbered
from core.mail_exchange import Outcome, State
from core.mail_exchange_work import ExchangeWork
from core.mail_friends import Friends
from storage import models
from tests import mail_relay_double as wire
from tests.test_mail import _read_letters, _unread
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friend_settings import _api
from tests.test_mail_friends import _ask, _next, _only, _rows

DAY = 86400


def _start(homes):
    homes.start()
    book = Friends(homes.store("Two"))
    # make_friends creates pre-authorized pairs, not owner page metadata.
    with book.store.engine.begin() as conn:
        conn.execute(models.mail_friends.update().filter_by(**book.scope).values(
            entry_id="entry", name="alice", nickname="Desk", since=homes.relay.now.isoformat()))
    return book


def _block(homes):
    friend, = _api(homes, "Two")["friends"]
    assert _api(homes, "Two", "block", id=friend["id"]) == {}
    page = _api(homes, "Two")
    blocked, = page["blocked"]
    assert not page["friends"] and blocked["was"] == "friend" and blocked["quiet"] == 0
    assert blocked["id"] == friend["id"]
    assert _api(homes, "Two", "block", 409, id=friend["id"]) == {"error": "changed"}
    assert _api(homes, "Two", "find", address="alice@one")["kind"] == "blocked"
    return blocked["id"]


def _letter(homes, bot="bob"):
    assert homes.send(bot).outcome == Outcome.ACCEPTED
    assert _next(homes, "Two") == State.READY
    return homes.store("Two").store.log(bot=bot, full=True)[0]


def _ordinary(homes):
    from tests.test_mail_peer import OTHER, _from_friend

    return _from_friend(homes.store("Two"), OTHER, to_bot="bob", from_avibe=OTHER.label).arrival


def _count(conn, table):
    return len(conn.execute(select(table)).all())


def test_identical_in_flight_ciphertext_has_identical_wire_outcome_and_timing(homes, monkeypatch):
    book = _start(homes)
    server = homes.relay
    sent = homes.send()
    assert sent.outcome == Outcome.ACCEPTED
    before = book.current()
    row, = server.rows.values()
    assert row.to == "Two"
    pending, notes, receipts = deepcopy((server.rows, server.notes, server.receipts))
    snapshot = sqlite3.connect(":memory:")
    with book.store.engine.connect() as conn:
        conn.connection.driver_connection.backup(snapshot)
    calls = []
    request = wire.Connection.request

    def capture(self, method, path, data, headers):
        request(self, method, path, data, headers)
        calls.append((server.now, method, path, data, self.data))

    lease = wire.uid()
    monkeypatch.setattr(wire, "uid", lambda: lease)
    monkeypatch.setattr(wire.Connection, "request", capture)
    server.advance(135)

    def collect():
        assert homes.tick("Two", restart=True) == State.READY
        assert not server.rows and book.current() == before
        assert any(path.endswith("/ack") for _, _, path, _, _ in calls)
        with book.store.engine.connect() as conn:
            decision = conn.execute(select(models.mail_decisions)).one()
            result = decision.action, decision.reason, decision.receipt, decision.charged_at
        assert len(server.receipts) == 1
        return (list(calls), result, homes.store("One").status(sent.letter_id), deepcopy(server.notes),
                deepcopy(server.receipts), deepcopy(server.marks), server.friends_state.copy(), homes.use("Two").next_pull)

    ordinary = collect()
    assert _unread(book.store, "bob") == 1
    # Rewind the isolated recipient and the double to the same handoff. Block
    # between the real PULL and admission, not before the sender dispatches.
    with book.store.engine.connect() as conn:
        snapshot.backup(conn.connection.driver_connection)
    snapshot.close()
    server.rows, server.notes, server.receipts = pending, notes, receipts
    calls.clear()
    server.after["pull"] = lambda: _block(homes)
    assert collect() == ordinary
    assert _unread(book.store, "bob") == 0 and homes.received()[0].quiet == "blocked"
    assert not _rows(book, "blocked") and not _rows(book, "request")


def test_private_change_does_not_pull_but_a_dirty_grant_does(homes, monkeypatch):
    from core import mail_exchange_work

    book = _start(homes)
    monkeypatch.setattr(mail_exchange_work, "_links", lambda: None)
    monkeypatch.setattr(mail_exchange_work, "time", SimpleNamespace(monotonic=lambda: homes.elapsed))
    lane = ExchangeWork(book.store.engine, None)
    lane._tick()
    # Past the pull quiet window but before the scheduled poll. A mistaken
    # wake on a private edit would now reach the relay.
    homes.elapsed += 5
    homes.relay.advance(5)
    before = homes.relay.calls.copy()
    uid = _block(homes)
    lane.hint()
    lane._tick()
    assert homes.relay.calls == before
    _api(homes, "Two", "unblock", id=uid)
    book.remove("One", _only(book).request)
    lane.hint()
    lane._tick()
    assert homes.relay.calls["friends"] > before["friends"]


def test_an_older_avibe_that_is_blocked_asks_again_and_hears_nothing(homes):
    from tests.test_mail_friends import older_asks

    _, two = _ask(homes)
    two.add(homes.relay.keys["One"], "alice")
    _next(homes, "Two")
    _next(homes, "Two")
    _block(homes)
    sends = homes.relay.calls["send"]
    older_asks(homes)
    for _ in range(2):
        _next(homes, "Two")
    assert not _rows(two, "incoming") and not _rows(two, "yes") and _only(two).blocked_at and homes.relay.calls["send"] == sends + 1


def test_quiet_is_history_but_absent_at_every_unread_boundary(homes, monkeypatch):
    book = _start(homes)
    store = book.store
    _block(homes)
    changes, wakes = [], []
    monkeypatch.setattr(inbox_events, "publish_mail_friends_updated", lambda: changes.append(True))
    monkeypatch.setattr(mail_notice, "notify_arrival", lambda *args: wakes.append(args))
    assert homes.send("bob").outcome == Outcome.ACCEPTED
    changes.clear()  # Only the receiving side's quiet-letter arrival is asserted below.
    assert _next(homes, "Two") == State.READY
    first = store.log(bot="bob", full=True)[0]
    assert first.quiet == "blocked" and first.read_at is None
    assert changes == [True] and not wakes
    assert store.log(bot="bob", full=True) == [first]
    assert _unread(store, "bob") == 0
    assert not _read_letters(store, "bob")
    with store.engine.begin() as conn:
        assert not mail._has_unread(conn, "bob") and mail._unread_count(conn, "bob") == 0
        assert not mail_notice._latest_unread_letter(conn, "bob")
        assert not mail_notice._next_notice(conn, "bob") and not mail_notice._reserve(conn, "bob")
        assert not conn.scalar(select(models.runtime_records.c.id).filter_by(id=mail._notice_id("bob")))
    ordinary = _ordinary(homes)
    newest = _letter(homes)
    assert _read_letters(store, "bob", newest.id)[0].quiet == "blocked"
    assert _unread(store, "bob") == 1
    with store.engine.connect() as conn:
        assert mail_notice._next_notice(conn, "bob") == mail._notice_id("bob")
        assert mail_notice._latest_unread_letter(conn, "bob") == {"date": ordinary.date, "id": ordinary.id}
        assert not mail_notice._has_newer_unread_letter(conn, "bob", {"date": ordinary.date, "id": ordinary.id})
    assert [row.id for row in _read_letters(store, "bob")] == [ordinary.id]
    with pytest.raises(LookupError):
        _read_letters(store, "carol", newest.id)


@pytest.mark.parametrize("read", [(), (1,), (0, 1, 2)])
def test_unblock_preserves_explicit_reads_and_notifies_once_only_for_unread(homes, monkeypatch, read):
    book = _start(homes)
    uid = _block(homes)
    kept = [_letter(homes) for _ in range(3)]
    store = book.store
    assert _api(homes, "Two")["blocked"][0]["quiet"] == 3
    partner = {"bot": "bob", "name": "bob"}
    assert _api(homes, "Two", "quiet") == dict(count=3, senders=[dict(
        id=uid, avibe="one", address="alice@one", name="Desk", to=[partner], letters=3, last=kept[-1].date,
        reason="blocked", newest=kept[-1].id)])
    view = _api(homes, "Two", "letter", id=kept[0].id)
    assert view == dict(id=kept[0].id, address="alice@one", name="Desk", to=partner, at=kept[0].date, verified=True,
                        reason="blocked", friend=True, first=True, subject="subject", text="private message", more=2, older=None,
                        gone_at=(mail._now() - timedelta(seconds=270) + timedelta(days=30)).isoformat(),
                        gone_on=(mail._now() - timedelta(seconds=270) + timedelta(days=30)).date().isoformat())
    assert not _api(homes, "Two", "letter", id=kept[-1].id)["first"]
    assert all(row.read_at is None for row in store.log())
    seen = [_read_letters(store, "bob", kept[i].id)[0] for i in read]
    pending = [letter.id for i, letter in enumerate(kept) if i not in read]
    events = []
    monkeypatch.setattr(inbox_events, "publish_mail_friends_updated", lambda: events.append(True))
    assert _api(homes, "Two", "unblock", id=uid) == {}
    assert events == [True] and _api(homes, "Two", "quiet") == {"count": 0, "senders": []}
    assert _api(homes, "Two")["friends"][0]["id"] == uid
    assert _unread(store, "bob") == len(pending)
    by_id = {row.id: row for row in store.log()}
    for prior in seen:
        assert by_id[prior.id].read_at == prior.read_at and by_id[prior.id].read_by_session == "ses_bob"
    with store.engine.begin() as conn:
        assert _count(conn, models.runtime_records) == int(bool(pending))
        assert mail_notice._next_notice(conn, "bob") == (mail._notice_id("bob") if pending else None)
        assert not conn.scalar(select(models.mail_friend_work.c.id).filter_by(kind="quiet"))
    assert [row.id for row in _read_letters(store, "bob")] == pending
    assert all(not row.quiet for row in store.log()) and not _only(book).blocked_at


def test_the_line_counts_only_reachable_letters_and_the_older_one_skips_a_hand_over(homes):
    _start(homes)
    _block(homes)
    first, middle, last = [_letter(homes) for _ in range(3)]

    def link(item):
        view = _api(homes, "Two", "letter", id=item.id)
        return view["older"], view["more"]

    assert link(last) == (middle.id, 2) and link(middle) == (first.id, 2)
    _api(homes, "Two", "hand_over", id=middle.id)
    assert _api(homes, "Two", "letter", 409, id=middle.id) == {"error": "changed"}
    assert link(last) == (first.id, 1) and link(first) == (None, 1)


def test_hand_over_is_atomic_only_for_the_named_partner_and_only_once(homes, monkeypatch):
    book = _start(homes)
    _block(homes)
    row, other = _letter(homes), _letter(homes, "carol")
    _read_letters(book.store, "bob", row.id)
    numbers = models.mail_numbers
    with book.store.engine.begin() as conn:
        conn.execute(numbers.delete().filter_by(row_id=row.id))  # Quiet history from before numbering.
        other_number = conn.scalar(select(numbers.c.number).filter_by(row_id=other.id))
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise RuntimeError("notice failed")

        patch.setattr(mail, "_arm_notice", fail)
        with pytest.raises(RuntimeError, match="notice failed"):
            _api(homes, "Two", "hand_over", id=row.id)
    assert _api(homes, "Two", "quiet")["count"] == 2 and not _unread(book.store, "bob")
    with book.store.engine.connect() as conn:
        assert not conn.scalar(select(numbers.c.number).filter_by(row_id=row.id))
    assert _api(homes, "Two", "hand_over", id=row.id) == {}
    assert _unread(book.store, "bob") == 1 and _only(book).blocked_at
    with book.store.engine.connect() as conn:
        assert conn.scalar(select(numbers.c.number).filter_by(row_id=other.id)) == other_number
        assert conn.scalar(select(numbers.c.number).filter_by(row_id=row.id)) == other_number + 1
    assert _api(homes, "Two", "hand_over", 409, id=row.id) == {"error": "changed"}
    assert _api(homes, "Two", "letter", 409, id=row.id) == {"error": "changed"}
    with book.store.engine.begin() as conn:
        table = models.agents
        conn.execute(table.update().where(table.c.metadata_json.contains('"handle": "carol"')).values(enabled=False))
    assert _api(homes, "Two", "hand_over", 409, id=other.id) == {"error": "no_partner"}
    assert _api(homes, "Two", "quiet")["count"] == 1 and not _unread(book.store, "carol")
    assert _api(homes, "Two", "unblock", id=_only(book).entry_id) == {}
    assert book.store.log(bot="carol")[0].quiet is None
    with book.store.engine.connect() as conn:
        assert not conn.scalar(select(models.runtime_records.c.id).filter_by(id=mail._notice_id("carol")))
        assert mail_notice._next_notice(conn, "bob") == mail._notice_id("bob")


def test_sending_and_replying_answer_the_writer_without_revealing_private_state_on_wire(homes):
    book = _start(homes)
    uid = _block(homes)
    row = _letter(homes)
    service = homes.use("Two")
    target = mail.Address("alice", "one")
    denied = _send_numbered(service, book.store, "ses_bob", target, "body", row.id, 1)
    assert denied["code"] == "unread_answer"
    _read_letters(book.store, "bob", row.id)
    for parent in (None, row.id):
        answer = _send_numbered(service, book.store, "ses_bob", target, "body", parent, 1 if parent else None)
        assert answer["ok"] and answer["answers_quiet"] is True
    _api(homes, "Two", "unblock", id=uid)
    result = _send_numbered(service, book.store, "ses_bob", target, "body", None, None)
    assert result["ok"] and "answers_quiet" not in result and not _only(book).blocked_at


def test_expiry_is_sparse_and_exact_with_no_late_release_or_lost_replay_evidence(homes):
    book = _start(homes)
    uid = _block(homes)
    first = _letter(homes)
    later = _letter(homes)
    with book.store.engine.connect() as conn:
        due = mail_quiet.due(mail._now()).compile(conn, compile_kwargs={"literal_binds": True})
        plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + str(due)).all()
        assert any("SEARCH mail_friend_work USING INDEX ix_mail_friend_work_due" in row[3] for row in plan)
    homes.relay.advance(30 * DAY - 136)
    book.expire()
    assert _api(homes, "Two", "quiet")["count"] == 2
    homes.relay.advance(1)
    assert _api(homes, "Two", "hand_over", 409, id=first.id) == {"error": "changed"}
    assert _api(homes, "Two", "unblock", id=uid) == {}
    book.expire()
    assert [letter.id for letter in book.store.log()] == [later.id]
    assert _unread(book.store, "bob") == 1
    with book.store.engine.connect() as conn:
        assert conn.scalars(select(models.mail_numbers.c.row_id)).all() == [later.id]
        assert _count(conn, models.mail_peer_refs) == 1 and _count(conn, models.mail_decisions) == 2
        assert not conn.scalar(select(models.mail_friend_work.c.id).filter_by(kind="quiet"))


def test_purge_removes_private_deadline_with_its_letter(homes):
    book = _start(homes)
    _block(homes)
    _letter(homes)
    homes.relay.advance(2 * DAY)
    assert book.store.purge(1) == 1
    with book.store.engine.connect() as conn:
        assert not conn.scalar(select(models.mail_friend_work.c.id).filter_by(kind="quiet"))
        assert not conn.scalar(select(models.mail_peer_refs.c.row_id))


@pytest.mark.parametrize("action", ["hand_over", "unblock"])
def test_release_starts_one_notice_cycle_even_when_the_last_notice_was_for_a_newer_letter(homes, monkeypatch, action):
    book = _start(homes)
    uid = _block(homes)
    ten = (homes.relay.now + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    homes.relay.now = ten - timedelta(seconds=135)
    quiet = _letter(homes)
    assert quiet.date == ten.isoformat()
    homes.relay.advance(3600)
    newer = _ordinary(homes)
    assert newer.date == (ten + timedelta(hours=1)).isoformat()
    monkeypatch.setattr(mail_notice, "_admit", lambda conn, bot, text, uid: {"delivery_id": uid})
    marker = select(models.runtime_records).filter_by(id=mail._notice_id("bob"))
    with book.store.engine.begin() as conn:
        assert mail_notice._reserve(conn, "bob")
        row = conn.execute(marker).one()
        assert row.record_type == mail.NOTICE_DELIVERED
        boundary = json.loads(row.payload_json)["cycle_last_letter"]
        assert boundary == {"date": newer.date, "id": newer.id}
    terminal = (ten + timedelta(hours=1, minutes=1)).isoformat()
    homes.relay.advance(3600)
    assert _api(homes, "Two", action, id=uid if action == "unblock" else quiet.id) == {}
    with book.store.engine.connect() as conn:
        assert not mail_notice._has_newer_unread_letter(conn, "bob", boundary, terminal_at=terminal)
        row = conn.execute(marker).one()
        assert row.record_type == mail.NOTICE_WAITING and row.updated_at == (ten + timedelta(hours=2)).isoformat()
        assert mail_notice._next_notice(conn, "bob") == mail._notice_id("bob")
        assert mail._unread_count(conn, "bob") == 2


def test_day_thirty_in_a_paused_round_does_not_require_friend_exchange(homes):
    book = _start(homes)
    _block(homes)
    row = _letter(homes)
    homes.relay.advance(30 * DAY)
    # The same missing-deployment response as the ordinary expiry test:
    # identity cannot be registered, so the Friends worker cannot run.
    homes.relay.override["get"] = 404, b"not deployed"
    assert homes.tick("Two", restart=True) == State.ABSENT
    assert all(r.id != row.id for r in book.store.log(bot="bob"))
    with book.store.engine.connect() as conn:
        assert not conn.scalar(select(models.mail_peer_refs.c.row_id))
        assert not conn.scalar(select(models.mail_friend_work.c.id).filter_by(kind="quiet"))


@pytest.mark.parametrize("interrupt", ["busy", "stop", "pause"])
def test_open_name_while_unpaired_expires_locally_after_a_fenced_or_busy_scan(homes, monkeypatch, interrupt):
    from config.v2_config import V2Config
    from storage import agent_session_rows

    book = _start(homes)
    _block(homes)
    letter = _letter(homes)
    config = V2Config.load()
    config.remote_access.vibe_cloud.enabled = False
    config.save()
    engine = book.store.engine
    calls = homes.relay.calls.copy()
    lane = ExchangeWork(engine, None)
    homes.relay.advance(30 * DAY - 1)
    assert lane.scan(limit=1, occupied=set(), cursor=None) == ([], False)
    assert book.store.log()[0].id == letter.id
    homes.relay.advance(1)
    held = []
    reserve = agent_session_rows.reserve_write_lock

    def interrupted(conn):
        held.append(True)
        if interrupt == "busy":
            raise sqlite3.OperationalError("database is locked")
        reserve(conn)
        if interrupt == "stop":
            lane.stop()
        else:
            conn.execute(models.state_meta.update().filter_by(key="letters.preview").values(value_json="false"))

    with monkeypatch.context() as patch:
        patch.setattr(agent_session_rows, "reserve_write_lock", interrupted)
        assert lane.scan(limit=1, occupied=set(), cursor=None) == ([], False)
    assert held == [True] and lane.service is None
    with engine.begin() as conn:
        assert conn.scalar(select(models.mail_letters.c.quiet).filter_by(id=letter.id)) == "blocked"
        if interrupt == "pause":
            conn.execute(models.state_meta.update().filter_by(key="letters.preview").values(value_json="true"))
    next_lane = ExchangeWork(engine, None)
    assert next_lane.scan(limit=1, occupied=set(), cursor=None) == ([], False)
    assert not book.store.log() and next_lane.service is None and homes.relay.calls == calls


def test_stale_quiet_work_cannot_remove_a_released_letters_reply_reference(homes):
    book = _start(homes)
    _block(homes)
    row = _letter(homes)
    with book.store.engine.begin() as conn:
        conn.execute(models.mail_letters.update().filter_by(id=row.id).values(quiet=None))
    homes.relay.advance(30 * DAY)
    book.expire()
    with book.store.engine.connect() as conn:
        assert conn.scalar(select(models.mail_peer_refs.c.row_id)) == row.id
        assert conn.scalar(select(models.mail_letters.c.id)) == row.id
        assert not conn.scalar(select(models.mail_friend_work.c.id).filter_by(kind="quiet"))
