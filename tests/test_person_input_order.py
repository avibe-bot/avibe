"""MESSAGE-DELIVERY-358: a partner hears ordinary inputs in reservation order."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

from core.im_input import admit_room_input
from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
from core.services.agent_steering import SteerOutcome, result
from core.session_turns import DeliveryRequest, _InFlightTerminalize, _PendingNativeStart
from storage import message_deliveries as store, rooms
from storage.models import agent_sessions, agents
from storage.workbench_sessions_service import create_partner_topic
from tests.test_session_delivery_fsm import _activate, _context, _fsm_schema_template, _row, managers  # noqa: F401

SID = "ses_fsm"


@pytest.fixture(params=["main", "topic"])
def room(managers, request):  # noqa: F811
    """Resolve a real topic and its main chat on the managers' isolated database."""
    manager, _, engine, _, _ = managers
    # Vibey starts carry typed room entries, not the Codex fixture's JSON bag.
    manager._run = AsyncMock(return_value=None)
    with engine.begin() as conn:
        conn.execute(agents.insert().values(
            id="partner", name="FSM", normalized_name="fsm", backend="vibey", enabled=1, source="custom",
            metadata_json='{"bot":{"handle":"fsm"}}', created_at="2026-01-01", updated_at="2026-01-01",
        ))
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == SID).values(
            agent_id="partner", agent_backend="vibey", metadata_json='{"kind":"bot"}',
        ))
        if request.param == "main":
            return SID
        return create_partner_topic(conn, agent_id="partner", title="Orders", project_id=None, opened_from=None)


def _reserve(engine, word, source="web_composer", *, later=False, room=SID):
    with engine.begin() as conn:
        # Neither a client identifier nor the alphabet says which came first.
        did = "msg_z" if word == "Alpha" else "msg_a" + word
        if source == "slack":
            origin = {"platform": "slack", "sender_id": "member", "room": "channel", "message_id": "external",
                      "role": "admin", "is_reply": False, "body_chars": len(word)}
            return admit_room_input(conn, SID, origin, "external", word, did).delivery
        where = rooms.place(conn, room)
        assert where.person == SID
        return admit_input(conn, InputEnvelope(
            session_id=where.person, room_id=where.topic, scope_id=None, sender=InputSender("user", id=source), kind="user",
            provenance=InputProvenance(source=source), dispatch_text=word, text=word, to_bot=True, next_turn=later,
        ), delivery_id=rooms.heard_id(room, did)).delivery


def _send(manager, row):
    return manager.deliver(manager._request_from_delivery(row), context=_context())


def _listen(manager, heard, ids=None):
    async def steer(backend, request):
        heard.append(request.text)
        if ids is not None:
            ids.append(request.input_ids)
        return result(SteerOutcome.ACCEPTED)

    manager._steer = steer


@pytest.mark.parametrize("first,second", [
    ("surface", "web_composer"), ("web_composer", "surface"), ("web_composer", "web_composer"),
    ("slack", "web_composer"), ("web_composer", "slack"),
])
async def test_lookup_finishes_out_of_order(managers, room, first, second):  # noqa: F811
    """MESSAGE-DELIVERY-358: a delayed lookup cannot put a newer input first."""
    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)
    _mark_speech(engine, tid)
    heard, ids = [], []
    _listen(manager, heard, ids)
    older, newer = _reserve(engine, "Alpha", first, room=room), _reserve(engine, "Beta", second, room=room)

    async def delayed_wake():
        await asyncio.sleep(.4)
        await _send(manager, older)

    await asyncio.wait_for(asyncio.gather(delayed_wake(), _send(manager, newer)), 3)
    assert heard == [older["dispatch_text"], newer["dispatch_text"]]
    assert ids == [(older["id"],), (newer["id"],)]  # By these a program's word that it took them in finds his messages.
    assert [_row(engine, r["id"])["state"] for r in (older, newer)] == ["accepted", "accepted"]


def _mark_speech(engine, tid):
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE session_turns SET terminal_evidence_json=? WHERE id=?",
                             ('{"speaks_by_send":true}', tid))


async def test_unmarked_turn_leaves_topic_for_next_turn(managers, room):  # noqa: F811
    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE session_turns SET terminal_evidence_json='{}' WHERE id=?", (tid,))
    heard = []
    _listen(manager, heard)
    older = _reserve(engine, "Alpha", room=room)
    await _send(manager, older)
    await asyncio.wait_for(_send(manager, _reserve(engine, "Beta")), 2)
    assert heard == (["Alpha", "Beta"] if room == SID else ["Beta"])
    assert _row(engine, older["id"])["state"] == ("accepted" if room == SID else "queued")


@pytest.mark.parametrize("path", ["pending", "runtime", "restart"])
async def test_serial_consumer_uses_insertion_not_clock(managers, room, path, monkeypatch):  # noqa: F811
    """Only one worker per Session: the predecessor can be beyond its first page."""
    manager, _, engine, _, _ = managers
    if path == "pending":
        context = _context()
        tid = (await manager.deliver(DeliveryRequest(SID, "p3", "start"), context=context)).turn_id
        manager._active_identity = lambda *args: None
    else:
        tid, context = await _activate(manager)
    _mark_speech(engine, tid)
    heard = []
    _listen(manager, heard)
    rows = [_reserve(engine, "Alpha", "slack"), _reserve(engine, "Beta", room=room), _reserve(engine, "C", room=room)]
    with engine.begin() as conn:
        for row, suffix in zip(rows, ["Z", ".700000Z", ".800000Z"]):
            conn.exec_driver_sql("UPDATE message_deliveries SET submitted_at=? WHERE id=?",
                                 ("2026-12-12T10:00:05" + suffix, row["id"]))
    if path == "pending":
        for row in rows:
            assert (await asyncio.wait_for(_send(manager, row), 1)).state == "pending_steer"
        _reservation_clock(monkeypatch, rows[0], 30)
        with engine.begin() as conn:
            assert store.earlier_partner_input(conn, rows[1], tid) == rows[0]["id"]
            turn = store.get_turn(conn, tid)
            assert turn["state"] == "starting"
            assert store.bind_native_start(conn, tid, expected_version=turn["version"], runtime_key="runtime",
                                           runtime_turn_id="active", native_turn_id="native")
        # Recovery can try to drain while the native-start handler prepares
        # the first steer outside the writer. Only that handler may advance.
        reached, release = asyncio.Event(), asyncio.Event()

        async def prepare(batch):
            if batch[0]["id"] == rows[0]["id"]:
                reached.set()
                await release.wait()

        manager._steer_input_metadata = prepare
        drain = asyncio.create_task(manager._run_pending_steers(SID, tid, context))
        try:
            await asyncio.wait_for(reached.wait(), 2)
            await asyncio.wait_for(manager._run_pending_steers(SID, tid, context), 1)
            assert not heard
        finally:
            release.set()
            await asyncio.wait_for(drain, 2)
    elif path == "runtime":
        for expected in rows:
            [observation], _ = manager.scan_runtime_delivery_recovery(limit=1, occupied=frozenset())
            assert observation.delivery_id == expected["id"]
            assert await manager.recover_runtime_delivery_observation(observation)
    else:
        await asyncio.wait_for(manager.recover_durable_delivery_state(SID), 2)
    assert heard == [r["dispatch_text"] for r in rows]


@pytest.mark.parametrize("barrier", ["native", "terminal", "reset"])
async def test_wait_rejoins_turn_lifecycle(managers, barrier):  # noqa: F811
    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)
    heard = []
    _listen(manager, heard)
    older, newer = _reserve(engine, "Alpha"), _reserve(engine, "Beta")

    async def waiting():
        while older["id"] not in manager._input_waiters:
            await asyncio.sleep(.01)

    b = asyncio.create_task(_send(manager, newer))
    release = asyncio.Event()
    try:
        await asyncio.wait_for(waiting(), 2)
        if barrier == "native":
            manager._pending_native_starts[tid] = _PendingNativeStart(
                SID, tid, "runtime", asyncio.create_task(release.wait()), asyncio.Event(),
            )
        elif barrier == "terminal":
            manager._inflight_terminals[tid] = _InFlightTerminalize(tid, SID, None, done=release)
        else:
            manager._resetting_conversations.add(SID)
        with engine.begin() as conn:
            assert store.retire_reserved(conn, SID, older["id"], reason="withdrawn")
        if barrier != "reset":
            await asyncio.sleep(.25)
            assert not heard and not b.done()
    finally:
        release.set()
        outcome = await asyncio.wait_for(b, 2)
    assert outcome.state == ("queued" if barrier == "reset" else "accepted")
    assert heard == ([] if barrier == "reset" else ["Beta"])


@pytest.mark.parametrize("source", ["surface", "web_composer"])
async def test_one_slow_lookup_among_six_words(managers, source):  # noqa: F811
    """SURFACE-PULL-012: later and earlier wakes race one delayed reservation."""
    manager, _, engine, _, _ = managers
    await _activate(manager)
    heard = []
    _listen(manager, heard)
    rows = [_reserve(engine, f"word-{i}", source) for i in range(6)]

    async def wake(index):
        if index == 2:
            await asyncio.sleep(.4)
        await _send(manager, rows[index])

    await asyncio.wait_for(asyncio.gather(*(wake(i) for i in (0, 1, 2, 5, 4, 3))), 4)
    assert heard == [row["dispatch_text"] for row in rows]


@pytest.mark.parametrize("phase", ["preparing", "receipt", "refused", "unknown", "deadline"])
async def test_handoff_does_not_invert_or_replay(managers, phase, monkeypatch):  # noqa: F811
    manager, _, engine, _, _ = managers
    await _activate(manager)
    older, newer = _reserve(engine, "Alpha"), _reserve(engine, "Beta")
    reached, release = asyncio.Event(), asyncio.Event()
    heard = []

    async def prepare(rows):
        if phase == "preparing" and rows[0]["id"] == older["id"]:
            reached.set()
            await release.wait()

    async def steer(backend, request):
        heard.append(request.text)
        if request.text == "Alpha" and phase != "preparing":
            reached.set()
            await release.wait()
            if phase in ("refused", "unknown"):
                return result(SteerOutcome(phase))
        return result(SteerOutcome.ACCEPTED)

    manager._steer_input_metadata, manager._steer = prepare, steer
    manager.INPUT_ORDER_SECONDS = .25 if phase == "deadline" else 5
    a = asyncio.create_task(_send(manager, older))
    await asyncio.wait_for(reached.wait(), 2)
    _reservation_clock(monkeypatch, older, 30)
    b = asyncio.create_task(_send(manager, newer))
    try:
        if phase == "deadline":
            await asyncio.wait_for(b, 2)
            assert heard == ["Alpha", "Beta"] and not a.done()
        else:
            await asyncio.sleep(.1)
            assert _row(engine, newer["id"])["state"] == "reserved"
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(a, b), 2)
    assert heard == ["Alpha", "Beta"]
    assert _row(engine, newer["id"])["state"] == "accepted"


def _reservation_clock(monkeypatch, row, seconds):
    """Advance Avibe's wall clock, never the monotonic per-caller timeout."""
    stamp = store.initial_delivery_event(row)["at"]
    reserved = datetime.fromisoformat(stamp.replace("Z", "+00:00"))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=timezone.utc):
            return (reserved + timedelta(seconds=seconds)).astimezone(tz)

    monkeypatch.setattr(store, "datetime", Clock)


async def test_dead_reservation_stops_holding_five_sends(managers, room, monkeypatch):  # noqa: F811
    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)
    _mark_speech(engine, tid)
    heard = []
    _listen(manager, heard)
    older = _reserve(engine, "Alpha", room=room)
    _reservation_clock(monkeypatch, older, 9)

    async def five():
        for i in range(5):
            row = _reserve(engine, f"w{i}", room=room)
            assert (await _send(manager, row)).state == "accepted"

    async def cross_cutoff():
        while older["id"] not in manager._input_waiters:
            await asyncio.sleep(.01)
        assert not heard
        _reservation_clock(monkeypatch, older, 10)

    # The first waiter must notice expiry without a wake. The next four
    # must not each start a fresh five-second wait on the same dead sender.
    await asyncio.wait_for(asyncio.gather(five(), cross_cutoff()), 2)
    assert _row(engine, older["id"])["state"] == "reserved"
    await manager.recover_durable_delivery_state(SID)
    await _send(manager, older)
    assert heard == ["w0", "w1", "w2", "w3", "w4", "Alpha"]


async def test_slow_im_sender_keeps_its_local_reservation(managers):  # noqa: F811
    manager, _, engine, _, _ = managers
    await _activate(manager)
    heard = []
    _listen(manager, heard)
    older = _reserve(engine, "Alpha", "slack")
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE message_deliveries SET submitted_at=? WHERE id=?",
                             ("2000-01-01T00:00:00Z", older["id"]))
    newer = _reserve(engine, "Beta")

    async def delayed_wake():
        await asyncio.sleep(3)
        await _send(manager, older)

    await asyncio.wait_for(asyncio.gather(delayed_wake(), _send(manager, newer)), 6)
    assert heard == [older["dispatch_text"], "Beta"]


@pytest.mark.parametrize("fate", ["withdrawn", "abandoned", "restart", "next", "stop"])
async def test_no_dead_sender_holds_the_partner(managers, fate):  # noqa: F811
    manager, restarted, engine, _, _ = managers
    await _activate(manager)
    heard = []
    for owner in (manager, restarted):
        _listen(owner, heard)
        owner._active_identity = manager._active_identity
    older = _reserve(engine, "Alpha", later=fate == "next")
    newer = _reserve(engine, "Beta")
    if fate == "restart":
        # Released IM rows can tie on time; lexical ID order is Beta, Alpha.
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE message_deliveries SET submitted_at=? WHERE state='reserved'",
                                 (older["submitted_at"],))
        restarted.INPUT_ORDER_SECONDS = .2
    manager.INPUT_ORDER_SECONDS = .25 if fate == "abandoned" else 5
    b = asyncio.create_task(_send(manager, newer))
    try:
        if fate in ("withdrawn", "stop", "restart"):
            await asyncio.sleep(.1)
            assert not heard
        if fate == "withdrawn":
            with engine.begin() as conn:
                assert store.retire_reserved(conn, SID, older["id"], reason="withdrawn")
        if fate == "stop":
            assert (await asyncio.wait_for(manager.cancel(SID, person_stop=True), 1))["ok"]
            manager.controller.command_handler.handle_stop.assert_awaited_once()
            with engine.begin() as conn:
                store.retire_reserved(conn, SID, older["id"], reason="withdrawn")
        if fate == "restart":
            await restarted.recover_durable_delivery_state(SID)
        await asyncio.wait_for(b, 2)
    finally:
        b.cancel()
        await asyncio.gather(b, return_exceptions=True)
    if fate == "stop":
        assert _row(engine, newer["id"])["state"] != "retired"
        return
    if fate in ("abandoned", "restart", "withdrawn"):
        # A late original wake must respect recovery, withdrawal or the timeout.
        await _send(manager, older)
    assert heard == {"abandoned": ["Beta", "Alpha"], "restart": ["Alpha", "Beta"]}.get(fate, ["Beta"])


async def test_one_input_adds_only_a_live_index_probe(managers):  # noqa: F811
    manager, _, engine, _, _ = managers
    await _activate(manager)
    row = _reserve(engine, "Alpha")
    _listen(manager, [])
    probes = []

    def capture(conn, cursor, sql, params, context, many):
        if "rowid AS seq" in sql:
            probes.append((sql, params))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        await _send(manager, row)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    [(sql, params)] = probes
    with engine.connect() as conn:
        plan = [r[-1] for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
    # SQLite may choose either composite index. Both keys must bound the same search.
    assert any(
        "SEARCH message_deliveries" in line and "session_id=?" in line and "state=?" in line for line in plan
    ), plan
    assert not any("SCAN " in line or "TEMP B-TREE" in line or "MULTI-INDEX OR" in line for line in plan), plan
