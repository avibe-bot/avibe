"""A Stop ends one piece of work. What the partner had not read when it came is answered next, once."""

import asyncio

import pytest
from sqlalchemy import select

from core.agent_core.ai.provider import Done, ThinkingDelta
from core.agent_core.messages import ToolCallBlock, text
from core.services.agent_steering import ActiveSteerTarget, SteerOutcome, SteerRequest
from storage import message_deliveries as store
from storage.models import agent_sessions, messages, session_turns
from tests.agent_core.fakes import FakeTool, ToolResult, assistant
from tests.test_delegation_safety_net import _accept, _send, _steer_turn, harness  # noqa: F401
from tests.test_vibey_agent import _Harness, _turn, engine, published, session  # noqa: F401


def _settle(engine, turn_id, evidence, **values):  # noqa: F811
    with engine.begin() as conn:
        conn.execute(session_turns.update().where(session_turns.c.id == turn_id).values(
            control_state="waiting_terminal", control_mode="stop_only", control_receipt_outcome="accepted",
            control_receipt_json='{"origin":"person_stop","kind":"stop_receipt"}',
        ))
        ending = {"outcome": "canceled", "settled_by": "stopped", "evidence_kind": "terminal_result", **values}
        return store.terminalize_turn(conn, turn_id, evidence=evidence, **ending)["changed"]


def _waiting(engine, sid):  # noqa: F811
    with engine.connect() as conn:
        return [row["text"] for row in store.list_queued(conn, sid)]


async def _steer(h, sid, request, body, *, accept=True):
    turn_id, native = _turn(request.context), h.controller.started[0]
    delivery_id, attempt_id = h.open_steer(body, turn_id, native)
    receipt = await h.agent.steer_active_turn(
        SteerRequest(sid, turn_id, native, body, attempt_id=attempt_id),
        ActiveSteerTarget("runtime", turn_id, request.context, request, h.agent),
    )
    assert receipt.outcome is SteerOutcome.ACCEPTED
    if accept:
        h.accept_steer(delivery_id, attempt_id, turn_id)
    return lambda: h.accept_steer(delivery_id, attempt_id, turn_id)


@pytest.mark.parametrize("answering", [True, False], ids=["thinks", "no_word_yet"])
@pytest.mark.parametrize("word", [True, False], ids=["the_run_says_it", "killed"])
async def test_read_is_what_the_model_had_begun_to_answer(engine, session, tmp_path, published, answering, word):  # noqa: F811
    """MESSAGE-DELIVERY-346: The first input it had read stops with the work, and the second, said while it thought, does not."""
    in_tool, go_on, thinking = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def tool(_arguments, _ctx):
        in_tool.set()
        await go_on.wait()
        return ToolResult((text("done"),))

    async def second(_request, _cancel):
        if answering:
            yield ThinkingDelta(0, "Hm")
        thinking.set()
        await asyncio.Future()

    h = _Harness(engine, tmp_path, "avibe", [
        [Done(assistant("", calls=(ToolCallBlock(id="call_1", name="echo", arguments={}),)))], second,
        [Done(assistant("answer"))],
    ], tools=[FakeTool("echo", execute=tool)])
    request = h.request("Work")
    running = asyncio.create_task(h.agent.handle_message(request))
    await asyncio.wait_for(in_tool.wait(), 5)
    await _steer(h, session, request, "During the tool")
    go_on.set()
    await asyncio.wait_for(thinking.wait(), 5)
    await _steer(h, session, request, "While thinking")
    assert await h.agent.handle_stop(request)
    await asyncio.wait_for(running, 5)
    evidence = h.controller.terminal_evidence[0]
    if not word:
        evidence = {}
    assert _settle(engine, _turn(request.context), evidence)
    # Not sure is not read: without the run's own word the committed responses decide.
    expected = ["While thinking"] if answering and word else ["During the tool", "While thinking"]
    assert _waiting(engine, session) == expected
    assert not _settle(engine, _turn(request.context), evidence)  # Pressed twice.
    assert _waiting(engine, session) == expected

    with engine.connect() as conn:
        waiting = [row["id"] for row in store.list_queued(conn, session)]
    for body, delivery_id in zip(expected, waiting):
        h.provider.scripts.append([Done(assistant("answer"))])
        await h.agent.handle_message(h.request(body, queued_id=delivery_id))
    wire = str(h.provider.requests[-1].messages)
    assert [wire.count(body) for body in ("During the tool", "While thinking")] == [1, 1]
    # A Stop of the work it has become ends it for good.
    assert _waiting(engine, session) == []


async def test_a_steer_taken_in_while_the_stop_settles_still_runs(engine, session, tmp_path, published):  # noqa: F811
    """MESSAGE-DELIVERY-346: Its receipt arrives when the Turn has already ended."""
    entered = asyncio.Event()

    async def first(_request, _cancel):
        entered.set()
        await asyncio.Future()
        yield

    h = _Harness(engine, tmp_path, "avibe", [first])
    request = h.request("Work")
    running = asyncio.create_task(h.agent.handle_message(request))
    await entered.wait()
    receipt = await _steer(h, session, request, "Late", accept=False)
    assert await h.agent.handle_stop(request)
    async with asyncio.timeout(5):
        while not h.controller.terminal_evidence:
            await asyncio.sleep(0.01)
    assert _settle(engine, _turn(request.context), h.controller.terminal_evidence[0])
    assert _waiting(engine, session) == []
    receipt()
    assert _waiting(engine, session) == ["Late"]
    await asyncio.wait_for(running, 5)


@pytest.mark.parametrize("ending", [
    {"outcome": "failed", "settled_by": None, "evidence_kind": "restart_runtime_missing"},
    {"outcome": "failed", "settled_by": "terminal_result"},
    {"outcome": "completed", "settled_by": "terminal_result"},
])
def test_a_stop_that_another_ending_overtook_keeps_the_words(harness, ending):  # noqa: F811
    """MESSAGE-DELIVERY-346: Killed after the Stop, broken off, or finished in the same moment: he asked for the Stop all the same."""
    h = harness
    turn = _accept(h, _send(h), finish=False)
    _steer_words(h, turn, "Mine")
    assert _settle(h.engine, turn, {}, **ending)
    assert _waiting(h.engine, "sesB") == ["Mine"]


def _steer_words(h, turn, body, *, now=None, **values):
    with h.engine.begin() as conn:
        row = store.insert_delivery(
            conn, delivery_id="dlv_" + body, session_id="sesB", priority="p1", state="queued", dispatch_text=body,
            snapshot=store.message_snapshot(**{
                "scope_id": None, "session_id": "sesB", "platform": "avibe", "author": "user", "source": "user",
                "message_type": "user", "text": body, **values,
            }), now=now,
        )
        _steer_turn(conn, turn, [row])


def _consume(h, message_id, seq):
    with h.engine.begin() as conn:
        conn.execute(messages.update().where(messages.c.id == message_id).values(context_seq=seq))


def test_a_letter_and_his_words_keep_their_order_and_a_read_letter_does_not_return(harness):  # noqa: F811
    """MESSAGE-DELIVERY-346: The letter it had read was stopped with the work, as its sender learns."""
    h = harness
    read, unread = _send(h, sender="sesA"), _send(h, sender="sesC")
    turn = _accept(h, _send(h, sender="sesD"), finish=False)
    _accept(h, read, into_turn=turn, finish=False)
    _consume(h, "msg_" + read.id, 2)
    _accept(h, unread, into_turn=turn, finish=False)
    _steer_words(h, turn, "Mine", now="2099-01-01T00:00:01Z")
    _steer_words(h, turn, "Pressed", now="2099-01-01T00:00:02Z", author="harness", source="harness", message_type="harness", author_name="show_intent")
    assert _settle(h.engine, turn, {"output_provenance": {"read_through": 2}})
    with h.engine.connect() as conn:
        waiting = [(row["id"], row["type"], row["metadata"].get("turn_carry")) for row in store.list_queued(conn, "sesB")]
    assert waiting == [
        (f"msg_{unread.id}~carry", "harness", "stopped"),
        # His own words stand in the chat already. The copy is read, not shown.
        ("dlv_Mine~carry", "agent_initiated", None), ("dlv_Pressed~carry", "agent_initiated", None),
    ]


@pytest.mark.parametrize("case", ["archived", "failed", "native"])
def test_what_stays_as_it_was(harness, case):  # noqa: F811
    """MESSAGE-DELIVERY-346: No Stop, no chat to go on in, or a backend that cannot say what it had read."""
    h = harness
    turn = _accept(h, _send(h), finish=False)
    with h.engine.begin() as conn:
        if case == "archived":
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == "sesB").values(status="archived"))
        if case == "native":
            conn.execute(session_turns.update().where(session_turns.c.id == turn).values(backend="codex"))
    _steer_words(h, turn, "Mine")
    if case == "failed":
        with h.engine.begin() as conn:
            store.terminalize_turn(conn, turn, outcome="failed", settled_by="terminal_result", evidence_kind="terminal_result")
    else:
        assert _settle(h.engine, turn, {})
    assert _waiting(h.engine, "sesB") == []
    with h.engine.connect() as conn:
        assert "carry_envelope" not in store.get_delivery(conn, "dlv_Mine")["delivery_history_json"]
        assert conn.scalar(select(messages.c.content_text).where(messages.c.id == "dlv_Mine")) == "Mine"
