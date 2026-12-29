"""MESSAGE-DELIVERY-358: a partner hears ordinary inputs in reservation order."""

import asyncio

import pytest
from sqlalchemy import event

from core.im_input import admit_room_input
from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
from core.services.agent_steering import SteerOutcome, result
from storage import message_deliveries as store
from tests.test_session_delivery_fsm import _activate, _context, _fsm_schema_template, _row, managers  # noqa: F401

SID = "ses_fsm"


def _reserve(engine, word, source="web_composer", *, later=False):
    with engine.begin() as conn:
        # Neither a client identifier nor the alphabet says which came first.
        did = "msg_z" if word == "Alpha" else "msg_a" + word
        if source == "slack":
            origin = {"platform": "slack", "sender_id": "member", "room": "channel", "message_id": "external",
                      "role": "admin", "is_reply": False, "body_chars": len(word)}
            return admit_room_input(conn, SID, origin, "external", word, did).delivery
        return admit_input(conn, InputEnvelope(
            session_id=SID, scope_id=None, sender=InputSender("user", id=source), kind="user",
            provenance=InputProvenance(source=source), dispatch_text=word, text=word, to_bot=True, next_turn=later,
        ), delivery_id=did).delivery


def _send(manager, row):
    return manager.deliver(manager._request_from_delivery(row), context=_context())


def _listen(manager, heard):
    async def steer(backend, request):
        heard.append(request.text)
        return result(SteerOutcome.ACCEPTED)

    manager._steer = steer


@pytest.mark.parametrize("first,second", [
    ("surface", "web_composer"), ("web_composer", "surface"), ("web_composer", "web_composer"),
    ("slack", "web_composer"), ("web_composer", "slack"),
])
async def test_lookup_finishes_out_of_order(managers, first, second):  # noqa: F811
    manager, _, engine, _, _ = managers
    await _activate(manager)
    heard = []
    _listen(manager, heard)
    older, newer = _reserve(engine, "Alpha", first), _reserve(engine, "Beta", second)

    async def delayed_wake():
        await asyncio.sleep(.4)
        await _send(manager, older)

    await asyncio.wait_for(asyncio.gather(delayed_wake(), _send(manager, newer)), 3)
    assert heard == [older["dispatch_text"], newer["dispatch_text"]]
    assert [_row(engine, r["id"])["state"] for r in (older, newer)] == ["accepted", "accepted"]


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
async def test_handoff_does_not_invert_or_replay(managers, phase):  # noqa: F811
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
    assert any("SEARCH message_deliveries" in line and "session_id=? AND state=?" in line for line in plan), plan
    assert not any("SCAN " in line or "TEMP B-TREE" in line for line in plan), plan
