"""Seen: the sign on the last message of a chat that went out to the model, and on nothing else."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from core import seen
from core.agent_core.ai.provider import Done
from core.agent_core.messages import ToolCallBlock, text
from core.inbox_events import bus
from storage import message_deliveries as store, message_reactions, messages_service, seen_messages
from storage.messages_service import TRANSCRIPT_TYPES, spec_for
from storage.db import get_cached_sqlite_engine
from tests.agent_core.fakes import FakeTool, ToolResult, assistant
from tests.test_partner_topic_talk import end
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_stop_keeps_unread import _settle, _steer
from tests.test_vibey_agent import _Harness, _turn, engine, published, session  # noqa: F401
from tests.two_rooms import begin, hear, open_topic, step, wait_here

ANA = "ses_main"
AT = "2026-12-26T12:00:00.000000Z"


def _now():
    return messages_service.canonical_message_timestamp(datetime.now(timezone.utc).isoformat())


def _signed(engine, chat):  # noqa: F811
    with engine.connect() as conn:
        page = messages_service.list_session_messages(conn, session_id=chat, limit=50)["messages"]
    return [row["text"] for row in page if row.get("seen_at")]


def _over(engine, chat):  # noqa: F811
    with engine.connect() as conn:
        page = messages_service.list_session_messages(conn, session_id=chat, limit=50)["messages"]
    return [row["text"] for row in page if row.get("seen_over")]


async def _until(check):
    async with asyncio.timeout(5):
        while not check():
            await asyncio.sleep(0.005)


async def test_the_sign_comes_when_the_request_leaves_and_a_busy_partner_has_none_before(engine, session, tmp_path, published):  # noqa: F811
    """MESSAGE-DELIVERY-347: The Delivery of a steer is accepted at once. Its words go out with the next request, and only then is it seen."""
    in_tool, go_on, answer = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def tool(_arguments, _ctx):
        in_tool.set()
        await go_on.wait()
        return ToolResult((text("done"),))

    async def silent_at_first(_request, _cancel):
        await answer.wait()
        yield Done(assistant("answer"))

    h = _Harness(engine, tmp_path, "avibe", [
        [Done(assistant("", calls=(ToolCallBlock(id="call_1", name="echo", arguments={}),)))], silent_at_first,
    ], tools=[FakeTool("echo", execute=tool)])
    request = h.request("Work")
    running = asyncio.create_task(h.agent.handle_message(request))
    await asyncio.wait_for(in_tool.wait(), 5)
    await _until(lambda: _signed(engine, session) == ["Work"])
    await _steer(h, session, request, "While you are at it")
    assert _signed(engine, session) == ["Work"]
    go_on.set()
    # The model has not said anything yet, and will not before it is told to.
    await _until(lambda: _signed(engine, session) == ["While you are at it"])
    await _until(lambda: [row["text"] for name, row in published if name == "message.updated" and row.get("seen_at")] == [
        "Work", "While you are at it"])
    answer.set()
    await asyncio.wait_for(running, 5)


async def test_no_answer_is_older_than_the_sign_of_its_message(engine, session, tmp_path, published, monkeypatch):  # noqa: F811
    """MESSAGE-DELIVERY-347: The page tells an answer by its time. Tools run ahead of a slow adapter, so the moment is the loop's own."""
    from modules.agents.vibey import agent as adapter

    ran = asyncio.Event()

    async def tool(_arguments, _ctx):
        ran.set()
        return ToolResult((text("done"),))

    async def slow(*sent):
        await asyncio.wait_for(ran.wait(), 5)
        await seen.inputs_went_out(*sent)

    monkeypatch.setattr(adapter, "inputs_went_out", slow)
    h = _Harness(engine, tmp_path, "avibe", [
        [Done(assistant("", calls=(ToolCallBlock(id="call_1", name="echo", arguments={}),)))], [Done(assistant("answer"))],
    ], tools=[FakeTool("echo", execute=tool)])
    await h.agent.handle_message(h.request("Work"))
    with engine.connect() as conn:
        page = messages_service.list_session_messages(conn, session_id=session, limit=50)["messages"]
        first = conn.exec_driver_sql("SELECT min(created_at) FROM messages WHERE session_id=? AND author='agent'", (session,)).scalar()
    [at] = [row["seen_at"] for row in page if row.get("seen_at")]
    assert at <= first


async def test_what_a_stop_puts_back_is_seen_on_the_message_he_wrote(engine, session, tmp_path, published):  # noqa: F811
    """MESSAGE-DELIVERY-347: The copy that runs again is hidden; a sign on it would be on nothing he sees."""
    entered = asyncio.Event()

    async def first(_request, _cancel):
        entered.set()
        await asyncio.Future()
        yield

    h = _Harness(engine, tmp_path, "avibe", [first, [Done(assistant("answer"))]])
    request = h.request("Work")
    running = asyncio.create_task(h.agent.handle_message(request))
    await asyncio.wait_for(entered.wait(), 5)
    await _steer(h, session, request, "And this")
    assert await h.agent.handle_stop(request)
    await asyncio.wait_for(running, 5)
    assert _settle(engine, _turn(request.context), h.controller.terminal_evidence[0])
    assert _signed(engine, session) == ["Work"]
    with engine.connect() as conn:
        [copy] = [row["id"] for row in store.list_queued(conn, session)]
    await h.agent.handle_message(h.request("And this", queued_id=copy))
    assert _signed(engine, session) == ["And this"]


@pytest.fixture
def chats(partner, management_http):  # noqa: F811
    return get_cached_sqlite_engine(), open_topic(ANA)


async def test_each_chat_of_a_partner_has_its_own_and_it_never_goes_back(chats):
    """MESSAGE-DELIVERY-347: A main chat and each topic, though one person hears them all."""
    engine, topic = chats  # noqa: F811
    with engine.begin() as conn:
        rows = [wait_here(conn, chat, words) for chat, words in (
            (ANA, "main one"), (topic, "topic one"), (topic, "topic two"))]
    turn = await begin(engine, rows[0])
    for row in rows[1:]:
        await hear(engine, turn, row)
    ids = [row["id"] for row in rows]

    await seen.inputs_went_out(engine, ANA, ids[:2], AT)
    assert (_signed(engine, ANA), _signed(engine, topic)) == (["main one"], ["topic one"])
    await seen.inputs_went_out(engine, ANA, ids[2:], AT)
    assert (_signed(engine, ANA), _signed(engine, topic)) == (["main one"], ["topic two"])
    # An older one that goes out once more (a retry after a restart) does not take the sign back.
    await seen.inputs_went_out(engine, ANA, ids[1:2], AT)
    assert _signed(engine, topic) == ["topic two"]


@pytest.fixture
def ends(chats, monkeypatch):
    """A Turn of this Agent ends, as every backend says it. The rows the pages are told of."""
    monkeypatch.setattr(seen, "_taken", {})
    monkeypatch.setattr(seen, "Thread", lambda target, args, **_: SimpleNamespace(start=lambda: target(*args)))

    def end(session_id=ANA):
        told = []
        sub = bus.subscribe_callback(lambda name, row: told.append(row) if name == "message.updated" else None)
        bus.publish("turn.end", {"session_id": session_id, "turn_id": "any"})
        bus.unsubscribe(sub)
        return told
    return end


async def test_where_nothing_came_of_it_the_eyes_are_over_when_the_turn_ends(chats, ends):
    """MESSAGE-DELIVERY-347: He writes in three chats, the partner answers in one. The others need not wait for more."""
    engine, topic = chats  # noqa: F811
    other = open_topic(ANA)
    with engine.begin() as conn:
        rows = [wait_here(conn, chat, words) for chat, words in ((ANA, "main"), (topic, "first"), (topic, "thumbs up"), (other, "how far?"))]
    turn = await begin(engine, rows[0])
    for row in rows[1:]:
        await hear(engine, turn, row)
    now = datetime.now(timezone.utc).isoformat()
    for row in rows:
        await seen.inputs_went_out(engine, ANA, [row["id"]], now)
    await step(engine, turn, "answers", address=other, words="Half way")
    assert not ends("ses_somebody_else")
    assert {(row["text"], row["seen_over"]) for row in ends()} == {("main", True), ("thumbs up", True)}
    assert (_signed(engine, ANA), _signed(engine, topic), _signed(engine, other)) == (["main"], ["thumbs up"], ["how far?"])
    assert _over(engine, topic) == ["thumbs up"] and _over(engine, other) == ["how far?"]  # Over as well, and nothing to tell.
    assert not ends()  # Once.

    # His next message has the eyes again. What a Stop put back goes out anew, and has them again too.
    with engine.begin() as conn:
        more = wait_here(conn, topic, "and now?")
    await hear(engine, turn, more)
    for _ in range(2):
        await seen.inputs_went_out(engine, ANA, [more["id"]], now)
        assert _signed(engine, topic) == ["and now?"] and not _over(engine, topic)
        assert [row["text"] for row in ends()] == ["and now?"] == _over(engine, topic)


async def test_a_turn_that_ended_leaves_alone_what_the_next_one_has_sent_again(chats, ends, monkeypatch):
    """A Stop put it back, and it goes out anew before the look at the Turn before is done."""
    engine, topic = chats  # noqa: F811
    late = []
    monkeypatch.setattr(seen, "Thread", lambda target, args, **_: SimpleNamespace(start=lambda: late.append(lambda: target(*args))))
    with engine.begin() as conn:
        row = wait_here(conn, topic, "topic one")
    await begin(engine, row)
    await seen.inputs_went_out(engine, ANA, [row["id"]], AT)
    ends()
    await seen.inputs_went_out(engine, ANA, [row["id"]], AT)
    late.pop()()
    assert _signed(engine, topic) == ["topic one"] and not _over(engine, topic)
    ends()
    late.pop()()
    assert _over(engine, topic) == ["topic one"]


@pytest.mark.parametrize("kind, event, answers", [
    ("result", None, True), ("output", None, True), ("interim", None, True), ("notify", None, False), ("error", None, False),
    ("notify", "quota_wait", False), *((kind, event, True) for kind in TRANSCRIPT_TYPES for event in spec_for(kind)["agentRenderWhenEvents"])])
async def test_a_notice_about_the_turn_is_no_answer(chats, ends, kind, event, answers):
    """It is written as the Agent's, and the page draws it as a small line and not as its words (``chatRowKind``)."""
    engine, topic = chats  # noqa: F811
    with engine.begin() as conn:
        row = wait_here(conn, topic, "topic one")
    await begin(engine, row)
    await seen.inputs_went_out(engine, ANA, [row["id"]], _now())
    with engine.begin() as conn:
        messages_service.append(conn, scope_id=None, session_id=topic, platform="avibe", author="agent", message_type=kind, text="Words",
                                metadata={"event": event} if event else None)
        assert (topic in seen_messages.standing(conn)) is not answers
    assert bool(ends()) is not answers and _over(engine, topic) == ["topic one"]


async def test_the_lists_are_told_where_the_eyes_stand_and_nobody_more_than_may_read(chats, ends, management_http):  # noqa: F811
    """The same as an open chat shows, one map beside the unread counts."""
    engine, topic = chats  # noqa: F811
    answered, liked, unread = open_topic(ANA), open_topic(ANA), open_topic(ANA)
    with engine.begin() as conn:
        rows = [wait_here(conn, chat, words) for chat, words in (
            (ANA, "main"), (topic, "waits"), (answered, "how far?"), (liked, "thanks"), (unread, "not sent yet"))]
    turn = await begin(engine, rows[0])
    for row in rows[1:]:
        await hear(engine, turn, row)
    now = _now()
    for row in rows[:4]:
        await seen.inputs_went_out(engine, ANA, [row["id"]], now)
    await step(engine, turn, "answers", address=answered, words="Half way")
    with engine.begin() as conn:
        message_reactions.write(conn, liked, seen_messages._held(conn, liked)["message_id"], message_reactions.AGENT, {"emoji": "👍", "at": now}, now)

    def told(**reader):
        with engine.connect() as conn:
            return messages_service.seen_by_session(conn, topics=True, **reader)

    assert told() == {ANA: now, topic: now} == management_http()("GET", "/api/inbox").get_json()["seen_by_session"]
    assert told(hidden_session_ids=[ANA]) == {topic: now}
    assert told(scope_ids=[]) == {topic: now}  # Who reads the topics alone.
    with engine.connect() as conn:
        assert messages_service.seen_by_session(conn, topics=False, scope_ids=[]) == {}
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id=?", (topic,))
    assert told() == {ANA: now}
    ends()
    assert told() == {}


@pytest.mark.parametrize("another", [False, True])
async def test_after_a_crash_nothing_is_known_and_the_eyes_stay_beside_the_message_alone(chats, ends, another):
    """In a list they would say for days that somebody is at it: there they stand while the Turn that took it in runs."""
    engine, topic = chats  # noqa: F811
    with engine.begin() as conn:
        row = wait_here(conn, topic, "topic one")
    turn = await begin(engine, row)
    await seen.inputs_went_out(engine, ANA, [row["id"]], _now())

    def listed():
        with engine.connect() as conn:
            return topic in seen_messages.standing(conn)

    assert listed()
    seen._taken.clear()  # As a new process begins.
    assert not ends() and _signed(engine, topic) == ["topic one"] and not _over(engine, topic)
    assert end(engine, turn, outcome="failed", settled_by="recovery")
    if another:
        with engine.begin() as conn:
            later = wait_here(conn, open_topic(ANA), "something else")
        await begin(engine, later, "turn_later")
    assert not listed() and _signed(engine, topic) == ["topic one"]


async def test_reading_and_moving_the_pointer_use_keys(chats):
    """MESSAGE-DELIVERY-347: Both are on the path of every message: bounded by the work in hand, never by the history."""
    engine, _topic = chats  # noqa: F811
    with engine.begin() as conn:
        row = wait_here(conn, ANA, "main one")
    await begin(engine, row)
    now, statements = _now(), []
    from sqlalchemy import event

    def note(_conn, _cursor, statement, parameters, _context, _many):
        statements.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", note)
    try:
        with engine.begin() as conn:
            seen_messages.said(conn, ["msg_a", "msg_b~carry"])
            # A message that is gone by now gets no sign, and leaves none behind.
            assert not seen_messages.went_out(conn, ANA, "msg_a", now)
            seen_messages._hold(conn, ANA, {"message_id": "msg_b", "at": now}, now)
            assert seen_messages.standing(conn) == {ANA: now} and seen_messages.over(conn, ANA, "msg_b", now)
            seen_messages.attach(conn, [{"id": "msg_a", "session_id": ANA, "author": "user"}])
    finally:
        event.remove(engine, "before_cursor_execute", note)
    reads = [each for each in statements if each[0].lstrip().upper().startswith("SELECT")]
    assert len(reads) >= 5
    with engine.connect() as conn:
        for statement, parameters in reads:
            plan = " ".join(row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters))
            assert "SEARCH" in plan and "SCAN" not in plan, (statement, plan)
