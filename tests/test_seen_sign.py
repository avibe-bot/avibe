"""Seen: the eyes on the last message of his in a chat, from the moment the instance has it."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core import seen
from core.agent_core.ai.provider import Done
from core.agent_core.messages import ToolCallBlock, text
from core.inbox_events import bus
from storage import message_deliveries as store, message_reactions, messages_service, seen_messages
from storage.messages_service import TRANSCRIPT_TYPES, spec_for
from storage.rooms import heard_id, person_of, shown_id
from storage.background_turn_runs import run_update_event_transaction
from storage.db import get_cached_sqlite_engine
from tests.agent_core.fakes import FakeTool, ToolResult, assistant
from tests import test_partner_topic_talk as topics
from tests.test_partner_topic_talk import end
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_stop_keeps_unread import _settle, _steer
from tests.test_vibey_agent import _Harness, _turn, engine, published, session  # noqa: F401
from tests.two_rooms import begin, hear, open_topic, step, wait_here

ANA = "ses_main"


def _now():
    return messages_service.canonical_message_timestamp(datetime.now(timezone.utc).isoformat())


def _eyes(engine, chat):  # noqa: F811
    """The words that wear them, as a page of this chat gets them, and how it stands: it waits, was taken in, was read, is over."""
    with engine.connect() as conn:
        rows = messages_service.list_session_messages(conn, session_id=chat, limit=50)["messages"]
        person = person_of(conn, chat) or chat
        rows += [row for row in store.public_delivery_payloads(store.list_queued(conn, person, include_steering=True), conn, None)
                 if row["session_id"] == chat]
    signed = [(row["text"], next((each for each in ("over", "waits", "read") if row.get("seen_" + each)), "taken")) for row in rows if row.get("seen_at")]
    assert len(signed) <= 1, signed  # Never on two messages of one chat.
    return signed[0] if signed else None


async def _until(check):
    async with asyncio.timeout(5):
        while not check():
            await asyncio.sleep(0.005)


async def test_they_come_with_the_message_and_it_is_read_when_the_request_leaves(engine, session, tmp_path, published):  # noqa: F811
    """MESSAGE-DELIVERY-347: He writes while the partner is at a long step. The eyes stand at once. What the partner goes on
    saying is not about it, until a request has left with it."""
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
    assert session in _standing(engine)
    running = asyncio.create_task(h.agent.handle_message(request))
    await asyncio.wait_for(in_tool.wait(), 5)
    await _until(lambda: _eyes(engine, session) == ("Work", "read"))
    await _steer(h, session, request, "While you are at it")
    assert _eyes(engine, session) == ("While you are at it", "waits")
    go_on.set()
    # The model has not said anything yet, and will not before it is told to.
    await _until(lambda: _eyes(engine, session) == ("While you are at it", "read"))
    await _until(lambda: [row["text"] for name, row in published if name == "message.updated" and row.get("seen_read")] == [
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
    assert _eyes(engine, session) == ("And this", "waits")
    seen.turn_over(engine, session, _turn(request.context))
    assert _eyes(engine, session) == ("And this", "waits")  # It is not gone with the work he stopped.
    with engine.connect() as conn:
        [copy] = [row["id"] for row in store.list_queued(conn, session)]
    await h.agent.handle_message(h.request("And this", queued_id=copy))
    assert _eyes(engine, session) == ("And this", "read")


@pytest.fixture
def chats(partner, management_http):  # noqa: F811
    return get_cached_sqlite_engine(), open_topic(ANA)


async def _heard(engine, chats_and_words, tid="turn_room"):  # noqa: F811
    with engine.begin() as conn:
        rows = [wait_here(conn, chat, words) for chat, words in chats_and_words]
    turn = await begin(engine, rows[0], tid)
    for row in rows[1:]:
        await hear(engine, turn, row)
    return turn, [shown_id(row["id"]) for row in rows]


async def test_each_chat_of_a_partner_has_its_own_and_it_never_goes_back(chats):
    """MESSAGE-DELIVERY-347: A main chat and each topic, though one person hears them all."""
    engine, topic = chats  # noqa: F811
    _, ids = await _heard(engine, [(ANA, "main one"), (topic, "topic one"), (topic, "topic two")])
    assert (_eyes(engine, ANA), _eyes(engine, topic)) == (("main one", "waits"), ("topic two", "waits"))
    # The one before it goes out: that is no word about the later one.
    await seen.inputs_went_out(engine, ids[:2], _now())
    assert (_eyes(engine, ANA), _eyes(engine, topic)) == (("main one", "read"), ("topic two", "waits"))
    # LSYNC-011: the read sign is a projection. It must reach a device
    # that did not hear message.updated, even without another message.
    def stamp():
        with engine.connect() as conn:
            mid = seen_messages.points_at(conn, topic)
            return conn.exec_driver_sql('SELECT seq FROM sync_changes WHERE entity_id=?', (mid,)).scalar_one()

    before = stamp()
    await seen.inputs_went_out(engine, ids[2:], _now())
    assert stamp() > before
    assert (_eyes(engine, ANA), _eyes(engine, topic)) == (("main one", "read"), ("topic two", "read"))
    with engine.connect() as conn:  # What came before a message that was read is behind it.
        assert "earlier" not in seen_messages._held(conn, topic)
    # An older one that goes out once more (a retry after a restart) does not take the eyes back.
    await seen.inputs_went_out(engine, ids[1:2], _now())
    assert _eyes(engine, topic) == ("topic two", "read")


async def test_words_about_something_else_leave_the_eyes_of_a_message_that_waits(chats, ends):
    """MESSAGE-DELIVERY-347: The partner answers the first while his second waits. That answer stands below it, and is none to it."""
    engine, topic = chats  # noqa: F811
    turn, [first] = await _heard(engine, [(topic, "first")])
    await seen.inputs_went_out(engine, [first], _now())
    with engine.begin() as conn:
        second = wait_here(conn, topic, "second")
    await step(engine, turn, "answers", address=topic, words="About the first")
    listed = lambda: topic in _standing(engine)  # noqa: E731
    await seen.inputs_went_out(engine, [first], _now())  # Once more, as after a restart.
    assert _eyes(engine, topic) == ("second", "waits") and listed()
    assert end(engine, turn)
    ends(turn=turn)
    assert _eyes(engine, topic) == ("second", "waits") and listed()  # Nor does the end of that Turn take them.
    later = await begin(engine, second, "turn_later")
    await seen.inputs_went_out(engine, [shown_id(second["id"])], _now())
    assert _eyes(engine, topic) == ("second", "read") and listed()
    await step(engine, later, "answers too", address=topic, words="About the second")
    assert not listed()


@pytest.mark.parametrize("backend", ["claude", "codex", "opencode", "antigravity"])
async def test_a_backend_that_does_not_tell_when_it_reads(chats, ends, monkeypatch, backend):
    """MESSAGE-DELIVERY-347: What its Turn begins with it has taken in: every word of that Turn comes after it. What was put
    into the running Turn may be read late, so its eyes stand until that Turn is over. Never does it say that it has read."""
    engine, topic = chats  # noqa: F811
    monkeypatch.setattr(topics, "start", lambda engine, rows, tid: _claim(engine, rows, tid, backend))
    turn, [first] = await _heard(engine, [(topic, "first")])
    assert _eyes(engine, topic) == ("first", "taken") and topic in _standing(engine)
    with engine.connect() as conn:
        [at] = [row["seen_at"] for row in messages_service.list_session_messages(conn, session_id=topic, limit=5)["messages"] if row.get("seen_at")]
    _says(engine, topic, "About the first")
    with engine.connect() as conn:
        assert at <= conn.exec_driver_sql("SELECT max(created_at) FROM messages WHERE session_id=? AND author='agent'", (topic,)).scalar()
    assert topic not in _standing(engine)

    with engine.begin() as conn:
        second = wait_here(conn, topic, "second")
    await hear(engine, turn, second)
    _says(engine, topic, "Still about the first")
    assert _eyes(engine, topic) == ("second", "waits") and topic in _standing(engine)
    assert end(engine, turn)
    assert [(row["text"], row["seen_over"]) for row in ends(turn=turn)] == [("second", True)]
    assert _eyes(engine, topic) == ("second", "over") and topic not in _standing(engine)


@pytest.mark.parametrize("backend", ["claude", "codex"])
@pytest.mark.parametrize("quicker", [False, True])
async def test_what_joins_a_running_turn_is_read_when_the_program_says_that_it_took_it_in(chats, ends, monkeypatch, backend, quicker):
    """MESSAGE-DELIVERY-347: Before, its eyes only waited until that Turn was over, though the answer was already on its way.
    ``quicker``: the program was, than the record that it has accepted the message."""
    engine, topic = chats  # noqa: F811
    monkeypatch.setattr(topics, "start", lambda engine, rows, tid: _claim(engine, rows, tid, backend))
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda *_, **__: engine)
    turn, _ = await _heard(engine, [(topic, "first")])
    with engine.begin() as conn:
        second = wait_here(conn, topic, "second")
    looked = asyncio.Event()
    monkeypatch.setattr(seen.seen_messages, "joined", lambda conn, ids, real=seen.seen_messages.joined: (real(conn, ids), looked.set())[0])
    if quicker:
        seen.taken_into_the_turn([second["id"]])
        await asyncio.wait_for(looked.wait(), 5)
    await hear(engine, turn, second)
    if not quicker:
        _says(engine, topic, "Still about the first")
        assert _eyes(engine, topic) == ("second", "waits")
        seen.taken_into_the_turn([second["id"]])
    await _until(lambda: _eyes(engine, topic) == ("second", "read"))
    assert topic in _standing(engine)
    _says(engine, topic, "About the second")
    assert topic not in _standing(engine)
    assert end(engine, turn)
    ends(turn=turn)
    assert _eyes(engine, topic) == ("second", "over")


async def test_a_receipt_noted_after_the_turn_is_over_opens_no_eyes(chats, ends, monkeypatch):
    """MESSAGE-DELIVERY-347: Nothing would ever take them away again."""
    engine, topic = chats  # noqa: F811
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda *_, **__: engine)
    turn, _ = await _heard(engine, [(topic, "first")])
    with engine.begin() as conn:
        second = wait_here(conn, topic, "second")
    await hear(engine, turn, second)
    # The Turn ends between the look and the write.
    real = seen.seen_messages.said

    def said(conn, ids):
        monkeypatch.setattr(seen.seen_messages, "said", real)
        found = real(conn, ids)
        assert end(engine, turn)
        ends(turn=turn)
        return found
    monkeypatch.setattr(seen.seen_messages, "said", said)
    await seen._taken_in((second["id"],), _now())
    assert _eyes(engine, topic) == ("second", "over") and topic not in _standing(engine)
    await seen._taken_in((second["id"],), _now())  # Nor one that comes later still.
    assert _eyes(engine, topic) == ("second", "over")


async def test_of_two_taken_in_together_the_later_one_is_waited_for(chats, monkeypatch):
    """MESSAGE-DELIVERY-347: Claude Code echoes both at once, and the record of the second may still be on its way."""
    engine, topic = chats  # noqa: F811
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda *_, **__: engine)
    monkeypatch.setattr(seen, "_NOT_YET", (0, 0.05, 0.05, 0.05))
    turn, _ = await _heard(engine, [(topic, "first")])
    with engine.begin() as conn:
        second, third = wait_here(conn, topic, "second"), wait_here(conn, topic, "third")
    await hear(engine, turn, second)
    looks, real = [], seen.seen_messages.joined

    def joined(conn, ids):
        looks.append(list(ids))
        return real(conn, ids)
    monkeypatch.setattr(seen.seen_messages, "joined", joined)
    task = asyncio.create_task(seen._taken_in((second["id"], third["id"]), _now()))
    await _until(lambda: [third["id"]] in looks)
    assert _eyes(engine, topic) == ("third", "waits")
    await hear(engine, turn, third)
    await asyncio.wait_for(task, 5)
    assert _eyes(engine, topic) == ("third", "read")


async def test_a_program_may_have_said_its_first_word_before_it_is_noted_that_it_has_the_message(chats):
    """MESSAGE-DELIVERY-347: Codex answers the start of its Turn late, and Claude Code reads while it is still written to."""
    engine, topic = chats  # noqa: F811
    with engine.begin() as conn:
        row = wait_here(conn, topic, "first")
    _claim(engine, [row], "turn_quick", "codex")
    _says(engine, topic, "Its first word")
    with engine.begin() as conn:
        assert store.bind_native_start(conn, "turn_quick", expected_version=store.get_turn(conn, "turn_quick")["version"],
                                       runtime_key="runtime", runtime_turn_id="turn_quick", native_turn_id="native")
        store.materialize_start_acceptance(conn, turn_id="turn_quick", evidence={"kind": "accepted"}, handed_at=_now())
    assert _eyes(engine, topic) == ("first", "taken") and topic not in _standing(engine)


def _claim(engine, rows, tid, backend):  # noqa: F811
    with engine.begin() as conn:
        store.claim_start_batch(conn, turn_id=tid, session_id=rows[0]["session_id"], backend=backend, deliveries=rows, dispatch_text=rows[0]["dispatch_text"])
    return tid


def _says(engine, chat, words):  # noqa: F811
    with engine.begin() as conn:
        messages_service.append(conn, scope_id=None, session_id=chat, platform="avibe", author="agent", message_type="result", text=words)


def _standing(engine):  # noqa: F811
    with engine.connect() as conn:
        return seen_messages.standing(conn)


async def test_two_that_become_one_message_keep_the_eyes_of_the_last(chats):
    """The Turn takes both together, and they stand in the chat under the name of the first."""
    engine, _topic = chats  # noqa: F811
    with engine.begin() as conn:
        rows = [wait_here(conn, ANA, words) for words in ("first", "second")]
    assert _eyes(engine, ANA) == ("second", "waits")
    topics.start(engine, rows, "turn_both")
    with engine.connect() as conn:  # A chat that is opened just now shows them as one already.
        claimed = store.public_delivery_payload(store.claimed_workbench_message_payload(conn, "turn_both"), conn)
        assert (claimed["text"], claimed["seen_waits"]) == ("first\nsecond", True)
    with engine.begin() as conn:
        assert topics.accept(conn, "turn_both")
    assert _eyes(engine, ANA) == ("first\nsecond", "waits")
    with engine.connect() as conn:  # It is one, and stands there once.
        assert "earlier" not in seen_messages._held(conn, ANA)
    await seen.inputs_went_out(engine, [rows[0]["id"]], _now())
    assert _eyes(engine, ANA) == ("first\nsecond", "read")


@pytest.mark.parametrize("before, left", [
    ("waits", "waits"), ("not read yet", "waits"), ("read", "read"), ("read meanwhile", "read"), ("begins a Turn of codex", "taken"),
    ("answered", "over"), ("over", "over"), ("over, and it was told", "over"), (None, None)])
async def test_a_message_he_takes_back_gives_the_eyes_to_the_one_before(chats, ends, monkeypatch, before, left):
    """MESSAGE-DELIVERY-347: As that one stands: it may wait too, or be what the partner is at, and then his answer takes them. An answered one gets
    none, nor does one he sent long ago."""
    engine, topic = chats  # noqa: F811
    if before == "waits":
        with engine.begin() as conn:
            wait_here(conn, topic, "first")
    elif before:
        if "codex" in before:
            monkeypatch.setattr(topics, "start", lambda engine, rows, tid: _claim(engine, rows, tid, "codex"))
        turn, ids = await _heard(engine, [(topic, "first")])
        if before in ("read", "answered"):
            await seen.inputs_went_out(engine, ids, _now())
        if before == "answered":
            _says(engine, topic, "Done")
        if before.startswith("over"):
            assert end(engine, turn)
        if before.endswith("told"):
            assert ends(turn=turn)
    with engine.begin() as conn:
        wait_here(conn, open_topic(ANA), "in another chat")
        later = wait_here(conn, topic, "second")
    if before == "read meanwhile":
        await seen.inputs_went_out(engine, ids, _now())
    assert _eyes(engine, topic) == ("second", "waits")
    with engine.begin() as conn:
        assert store.retire_queued(conn, ANA, later["id"])
    assert _eyes(engine, topic) == (("first", left) if left else None)
    if left in ("read", "taken"):
        assert topic in _standing(engine)
        _says(engine, topic, "About the first")
        assert topic not in _standing(engine)


async def test_a_page_is_told_that_the_one_before_is_over(chats, ends, management_http, monkeypatch):  # noqa: F811
    """MESSAGE-DELIVERY-347: It was read, and its Turn ended without a word while his second waited. He takes that one back: a
    page that is open knows the first only as it stood before, and would put the eyes on it for good."""
    from vibe.sse_broker import broker

    engine, topic = chats
    turn, ids = await _heard(engine, [(topic, "first")])
    await seen.inputs_went_out(engine, ids, _now())
    with engine.begin() as conn:
        later = wait_here(conn, topic, "second")
    assert end(engine, turn) and not ends(turn=turn) and _eyes(engine, topic) == ("second", "waits")
    told = []
    monkeypatch.setattr(broker, "publish", lambda name, row: told.append((name, row.get("text"), row.get("seen_over"))))
    management_http()("DELETE", f"/api/sessions/{topic}/queue/{shown_id(later['id'])}")
    assert told == [("message.updated", "first", True), ("queue.updated", None, None)] and topic not in _standing(engine)


async def test_one_that_is_over_goes_out_once_more_in_the_same_turn(chats):
    """It was answered, and he took back the one after it. A later request of that Turn still holds it: no eyes for that."""
    engine, topic = chats  # noqa: F811
    _, ids = await _heard(engine, [(topic, "first")])
    await seen.inputs_went_out(engine, ids, _now())
    _says(engine, topic, "About the first")
    with engine.begin() as conn:
        later = wait_here(conn, topic, "second")
        assert store.retire_queued(conn, ANA, later["id"])
    assert _eyes(engine, topic) == ("first", "over")
    await seen.inputs_went_out(engine, ids, _now())
    assert _eyes(engine, topic) == ("first", "over") and topic not in _standing(engine)


def test_of_three_that_wait_he_may_take_back_any(chats):
    engine, topic = chats  # noqa: F811
    with engine.begin() as conn:
        first, second, third = (wait_here(conn, topic, words) for words in ("first", "second", "third"))
        assert store.retire_queued(conn, ANA, second["id"])
    assert _eyes(engine, topic) == ("third", "waits")
    for each, left in ((third, ("first", "waits")), (first, None)):
        with engine.begin() as conn:
            assert store.retire_queued(conn, ANA, each["id"])
        assert _eyes(engine, topic) == left


async def test_his_queue_on_the_page_gives_the_eyes_back_on_every_device(chats, management_http, monkeypatch):  # noqa: F811
    from vibe.sse_broker import broker

    engine, topic = chats
    _, ids = await _heard(engine, [(topic, "first")])
    await seen.inputs_went_out(engine, ids, _now())
    with engine.begin() as conn:
        later = wait_here(conn, topic, "second")
        since = seen_messages._held(conn, topic)["at"]
    told = []
    monkeypatch.setattr(broker, "publish", lambda name, row: told.append((name, row.get("text"), row.get("seen_read"), row.get("seen_at", "") > since)))
    assert management_http()("DELETE", f"/api/sessions/{topic}/queue/{shown_id(later['id'])}").get_json() == {"removed": True}
    # As from now on: a page believes the later moment, and the eyes had been on the second one since.
    assert told == [("message.updated", "first", True, True), ("queue.updated", None, None, False)]


def test_in_a_list_they_stand_an_hour_where_nobody_is_at_work(chats):
    """MESSAGE-DELIVERY-347: He stopped the partner, or the quota is used up: the message waits, for days perhaps. In the
    chat the eyes stay beside it. A list would say all the time that somebody is at it."""
    engine, topic = chats  # noqa: F811
    with engine.begin() as conn:
        wait_here(conn, topic, "waits")
        assert topic in seen_messages.standing(conn)
        long_ago = messages_service.canonical_message_timestamp((datetime.now(timezone.utc) - timedelta(minutes=61)).isoformat())
        seen_messages._hold(conn, topic, ANA, {**seen_messages._held(conn, topic), "at": long_ago}, long_ago)
        assert topic not in seen_messages.standing(conn)
        work = wait_here(conn, ANA, "something else")
    topics.start(engine, [work], "turn_other")
    assert topic in _standing(engine) and _eyes(engine, topic) == ("waits", "waits")


@pytest.mark.parametrize("given", [{"author": "harness", "source": "harness"}, {"author": "agent", "source": "agent"},
                                   {"message_type": "agent_initiated"}, {"platform": "slack"}, {"id": "msg_x~msg_y"}])
def test_only_a_message_of_his_on_the_page_has_them(chats, given):
    """Nor has what holds the place of one while a quota is used up: it carries his words, and nobody sees it."""
    engine, _topic = chats  # noqa: F811
    given = dict(given)
    with engine.begin() as conn:
        store.insert_delivery(conn, delivery_id=given.pop("id", "dlv_x"), session_id=ANA, priority="p3", state="queued", dispatch_text="x", snapshot=store.message_snapshot(
            **{**dict(scope_id=None, session_id=ANA, platform="avibe", author="user", source="user", text="x"), **given}))
        assert seen_messages._held(conn, ANA) is None and not seen_messages.standing(conn)


def test_the_answer_to_his_send_and_the_queue_say_it(chats, management_http):  # noqa: F811
    """MESSAGE-DELIVERY-347: The page shows them as soon as the instance has the message, and so does every device that reads the queue."""
    _engine, topic = chats
    owner = management_http()
    sent = owner("POST", f"/api/sessions/{topic}/messages", payload={"text": "Here you are"}).get_json()
    assert sent["seen_at"] and sent["seen_waits"] is True and "seen_read" not in sent
    [row] = owner("GET", f"/api/sessions/{topic}/queue").get_json()["queued"]
    assert (row["text"], row["seen_at"], row["seen_waits"]) == ("Here you are", sent["seen_at"], True)
    inbox = owner("GET", "/api/inbox").get_json()
    assert (inbox["seen_by_session"], inbox["seen_waiting"]) == ({topic: sent["seen_at"]}, [topic])


@pytest.fixture
def ends(chats, monkeypatch):
    """A Turn of this Agent ends, as every backend says it. The rows the pages are told of."""
    monkeypatch.setattr(seen, "Thread", lambda target, args, **_: SimpleNamespace(start=lambda: target(*args)))
    listening = []
    monkeypatch.setattr(bus, "subscribe_callback", lambda each, subscribe=bus.subscribe_callback: listening.append(subscribe(each)) or listening[-1])
    seen.listen()

    def ended(session_id=ANA, turn="turn_room"):
        told = []
        sub = bus.subscribe_callback(lambda name, row: told.append(row) if name == "message.updated" else None)
        bus.publish("turn.end", {"session_id": session_id, "turn_id": turn})
        bus.unsubscribe(sub)
        return told
    yield ended
    for each in listening:
        bus.unsubscribe(each)


async def test_where_nothing_came_of_it_the_eyes_are_over_when_the_turn_ends(chats, ends):
    """MESSAGE-DELIVERY-347: He writes in three chats, the partner answers in one. The others need not wait for more."""
    engine, topic = chats  # noqa: F811
    other = open_topic(ANA)
    turn, ids = await _heard(engine, [(ANA, "main"), (topic, "first"), (topic, "thumbs up"), (other, "how far?")])
    for mid in ids:
        await seen.inputs_went_out(engine, [mid], _now())
    await step(engine, turn, "answers", address=other, words="Half way")
    assert not ends("ses_somebody_else")
    assert {(row["text"], row["seen_over"]) for row in ends()} == {("main", True), ("thumbs up", True)}
    # The answered one is over as well, and there is nothing to tell.
    assert [_eyes(engine, chat) for chat in (ANA, topic, other)] == [("main", "over"), ("thumbs up", "over"), ("how far?", "over")]
    assert not ends()  # Once.

    # His next message has the eyes again.
    with engine.begin() as conn:
        more = wait_here(conn, topic, "and now?")
    await hear(engine, turn, more)
    assert _eyes(engine, topic) == ("and now?", "waits")
    await seen.inputs_went_out(engine, [shown_id(more["id"])], _now())
    assert [row["text"] for row in ends()] == ["and now?"] and _eyes(engine, topic) == ("and now?", "over")


async def test_the_end_of_a_turn_leaves_alone_what_the_next_one_has(chats, ends, monkeypatch):
    """The look at the Turn before is not done yet when his next message begins the next one."""
    engine, topic = chats  # noqa: F811
    late = []
    monkeypatch.setattr(seen, "Thread", lambda target, args, **_: SimpleNamespace(start=lambda: late.append(lambda: target(*args))))
    turn, _ = await _heard(engine, [(topic, "one")])
    assert end(engine, turn)
    ends(turn=turn)
    later, [second] = await _heard(engine, [(topic, "two")], "turn_later")
    await seen.inputs_went_out(engine, [second], _now())
    late.pop()()
    assert _eyes(engine, topic) == ("two", "read")
    assert end(engine, later)
    ends(turn=later)
    late.pop()()
    assert _eyes(engine, topic) == ("two", "over")


@pytest.mark.parametrize("answered", [False, True])
async def test_what_a_stop_puts_back_waits_again_also_when_it_had_been_read(chats, ends, answered):
    """MESSAGE-DELIVERY-347: The request had left, and nothing had come of it when he pressed Stop. The message is put back,
    and is in the system as before. Where the partner had begun to answer, it is over."""
    engine, topic = chats  # noqa: F811
    turn, [mid] = await _heard(engine, [(topic, "one")])
    await seen.inputs_went_out(engine, [mid], _now())
    if answered:
        await step(engine, turn, "answers", address=topic, words="Half an")
    with engine.begin() as conn:  # As a Stop carries it (``carry_accepted_inputs``): a copy that nobody sees.
        store.insert_delivery(conn, delivery_id=heard_id(topic, mid) + "~carry", session_id=ANA, priority="p3", state="queued", dispatch_text="one",
                              snapshot=store.message_snapshot(scope_id=None, session_id=ANA, platform="avibe", author="user", source="user", text="one",
                                                              message_type="agent_initiated", room_id=topic))
    assert _eyes(engine, topic) == ("one", "read")
    assert end(engine, turn, outcome="canceled", settled_by="stopped")
    told = ends(turn=turn)
    if answered:
        assert not told and _eyes(engine, topic) == ("one", "over")
    else:
        assert [(row["text"], row["seen_waits"]) for row in told] == [("one", True)] and _eyes(engine, topic) == ("one", "waits")
        assert not ends(turn=turn) and topic in _standing(engine)
    with engine.connect() as conn:
        copy = store.get_delivery(conn, heard_id(topic, mid) + "~carry")
    await begin(engine, copy, "turn_later")
    await seen.inputs_went_out(engine, [copy["id"]], _now())
    assert _eyes(engine, topic) == ("one", "read")


async def test_the_next_turn_may_begin_before_the_end_of_the_last_is_told(chats, ends):
    """He pressed Stop, and the partner is at the message again at once. The list shows the eyes too, not only the chat."""
    engine, topic = chats  # noqa: F811
    turn, [mid] = await _heard(engine, [(topic, "one")])
    await seen.inputs_went_out(engine, [mid], _now())
    with engine.begin() as conn:
        store.insert_delivery(conn, delivery_id=heard_id(topic, mid) + "~carry", session_id=ANA, priority="p3", state="queued", dispatch_text="one",
                              snapshot=store.message_snapshot(scope_id=None, session_id=ANA, platform="avibe", author="user", source="user", text="one",
                                                              message_type="agent_initiated", room_id=topic))
    assert end(engine, turn, outcome="canceled", settled_by="stopped")
    with engine.connect() as conn:
        copy = store.get_delivery(conn, heard_id(topic, mid) + "~carry")
    await begin(engine, copy, "turn_later")
    assert not ends(turn=turn)
    await seen.inputs_went_out(engine, [copy["id"]], _now())
    assert _eyes(engine, topic) == ("one", "read") and topic in _standing(engine)


@pytest.mark.parametrize("read", [True, False])
async def test_a_message_that_is_put_back_after_its_turn_was_called_over_has_the_eyes_again(chats, ends, read):
    """The bus can say that a Turn has ended before the store carries what it left. Where no request had left with the message,
    what the partner said meanwhile is no answer to it."""
    engine, topic = chats  # noqa: F811
    turn, [mid] = await _heard(engine, [(topic, "one")])
    if read:
        await seen.inputs_went_out(engine, [mid], _now())
    else:
        _says(engine, topic, "About something else")
    assert ends(turn=turn) and _eyes(engine, topic) == ("one", "over")
    with engine.begin() as conn:
        store.insert_delivery(conn, delivery_id=heard_id(topic, mid) + "~carry", session_id=ANA, priority="p3", state="queued", dispatch_text="one",
                              snapshot=store.message_snapshot(scope_id=None, session_id=ANA, platform="avibe", author="user", source="user", text="one",
                                                              message_type="agent_initiated", room_id=topic))
    assert _eyes(engine, topic) == ("one", "waits")


async def test_a_reset_leaves_the_eyes_only_on_what_still_waits(chats, ends):
    """MESSAGE-DELIVERY-347: What the partner forgets is no longer being worked on, though no Turn has said so."""
    engine, topic = chats  # noqa: F811
    turn, ids = await _heard(engine, [(ANA, "main"), (topic, "one")])
    await seen.inputs_went_out(engine, ids, _now())
    assert end(engine, turn, outcome="failed", settled_by="recovery")
    with engine.begin() as conn:
        waits = open_topic(ANA)
        wait_here(conn, waits, "waits")
    seen.turn_over(engine, ANA)
    assert [_eyes(engine, chat) for chat in (ANA, topic, waits)] == [("main", "over"), ("one", "over"), ("waits", "waits")]


async def test_what_the_partner_has_is_said_to_be_taken_and_what_he_took_back_is_not(chats, management_http):  # noqa: F811
    """He presses 'take back' in the second the partner takes it, or on a second device after the first."""
    engine, topic = chats
    owner = management_http()
    with engine.begin() as conn:
        one, two = wait_here(conn, topic, "one"), wait_here(conn, topic, "two")

    def take_back(row):
        return owner("DELETE", f"/api/sessions/{topic}/queue/{shown_id(row['id'])}").get_json()

    assert (take_back(two), take_back(two)) == ({"removed": True}, {"removed": False})
    turn = topics.start(engine, [one])
    assert take_back(one) == {"removed": False, "taken": True}
    with run_update_event_transaction(engine) as conn:
        assert topics.accept(conn, turn)
    assert take_back(one) == {"removed": False, "taken": True}


@pytest.mark.parametrize("record", ["broken", "null", "[]", "{}"])
def test_a_sign_costs_no_message(chats, management_http, record):  # noqa: F811
    """MESSAGE-DELIVERY-347: A damaged record stops no message, no taking back and no page. The next message writes it anew."""
    engine, topic = chats
    owner = management_http()

    def damage():
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE runtime_records SET payload_json=? WHERE record_type='seen'", (record,))

    with engine.begin() as conn:
        one = wait_here(conn, topic, "one")
    damage()
    assert owner("GET", "/api/inbox").status_code == owner("GET", f"/api/sessions/{topic}/queue").status_code == 200 and not _standing(engine)
    assert owner("DELETE", f"/api/sessions/{topic}/queue/{shown_id(one['id'])}").get_json() == {"removed": True}
    assert owner("POST", f"/api/sessions/{topic}/messages", payload={"text": "two"}).get_json()["seen_waits"] is True
    assert _eyes(engine, topic) == ("two", "waits")


def test_whatever_goes_wrong_with_it_the_message_is_taken(chats, monkeypatch, caplog):
    engine, topic = chats  # noqa: F811
    monkeypatch.setattr(seen_messages, "_hold", lambda *_: 1 / 0)
    with engine.begin() as conn:
        row = wait_here(conn, topic, "one")
    with engine.connect() as conn:
        assert [each["id"] for each in store.list_queued(conn, ANA)] == [row["id"]]
    assert "where the eyes stand" in caplog.text


@pytest.mark.parametrize("stopped, stands", [(False, "over"), (True, "waits")])
async def test_a_receipt_that_comes_after_the_end_of_its_turn(chats, ends, stopped, stands):
    """MESSAGE-DELIVERY-347: It had been put into the Turn, and only now is that known. The end of the Turn was looked at
    before. What a Stop kept from being read waits again."""
    engine, topic = chats  # noqa: F811
    turn, ids = await _heard(engine, [(topic, "first")])
    await seen.inputs_went_out(engine, ids, _now())
    with engine.begin() as conn:
        second = wait_here(conn, topic, "second")
        assert store.open_steer_attempt(conn, second["id"], expected_version=second["version"], turn_id=turn, attempt_id="late", expected_native_turn_id="native")
    if stopped:
        assert _settle(engine, turn, {"origin": "person_stop"})
    else:
        assert end(engine, turn)
    ends(turn=turn)
    assert _eyes(engine, topic) == ("second", "waits")
    with run_update_event_transaction(engine) as conn:
        assert store.materialize_steer_acceptance(conn, leader_delivery_id=second["id"], expected_attempt_id="late", turn_id=turn, evidence={"kind": "accepted"})
    assert _eyes(engine, topic) == ("second", stands) and (topic in _standing(engine)) is (stands == "waits")


@pytest.mark.parametrize("kind, event, answers", [
    ("result", None, True), ("output", None, True), ("interim", None, True), ("notify", None, False), ("error", None, False),
    ("notify", "quota_wait", False), *((kind, event, True) for kind in TRANSCRIPT_TYPES for event in spec_for(kind)["agentRenderWhenEvents"])])
async def test_a_notice_about_the_turn_is_no_answer(chats, ends, kind, event, answers):
    """It is written as the Agent's, and the page draws it as a small line and not as its words (``chatRowKind``)."""
    engine, topic = chats  # noqa: F811
    _, ids = await _heard(engine, [(topic, "topic one")])
    await seen.inputs_went_out(engine, ids, _now())
    with engine.begin() as conn:
        messages_service.append(conn, scope_id=None, session_id=topic, platform="avibe", author="agent", message_type=kind, text="Words",
                                metadata={"event": event} if event else None)
        assert (topic in seen_messages.standing(conn)) is not answers
    assert bool(ends()) is not answers and _eyes(engine, topic) == ("topic one", "over")


async def test_the_lists_are_told_where_the_eyes_stand_and_nobody_more_than_may_read(chats, ends, management_http):  # noqa: F811
    """The same as an open chat shows, one map beside the unread counts."""
    engine, topic = chats  # noqa: F811
    answered, liked = open_topic(ANA), open_topic(ANA)
    turn, ids = await _heard(engine, [(ANA, "main"), (topic, "waits"), (answered, "how far?"), (liked, "thanks")])
    now = _now()
    await seen.inputs_went_out(engine, ids, now)
    await step(engine, turn, "answers", address=answered, words="Half way")
    with engine.begin() as conn:
        message_reactions.write(conn, liked, seen_messages._held(conn, liked)["message_id"], message_reactions.AGENT, {"emoji": "👍", "at": now}, now)

    def told(**reader):
        with engine.connect() as conn:
            return {chat: pointer["at"] for chat, pointer in messages_service.seen_by_session(conn, topics=True, **reader).items()}

    assert told() == {ANA: now, topic: now} == management_http()("GET", "/api/inbox").get_json()["seen_by_session"]
    assert told(hidden_session_ids=[ANA]) == {topic: now}
    assert told(scope_ids=[]) == {topic: now}  # Who reads the topics alone.
    with engine.connect() as conn:
        assert messages_service.seen_by_session(conn, topics=False, scope_ids=[]) == {}
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id=?", (topic,))
    assert told() == {ANA: now}
    assert end(engine, turn)
    ends(turn=turn)
    assert told() == {}


@pytest.mark.parametrize("another", [False, True])
async def test_after_a_crash_the_eyes_stay_beside_the_message_alone(chats, ends, another):
    """Nobody says that the Turn has ended. In a list they stand while the Turn that took the message in runs. The next Turn
    of this Agent that ends well closes it."""
    engine, topic = chats  # noqa: F811
    turn, ids = await _heard(engine, [(topic, "topic one")])
    await seen.inputs_went_out(engine, ids, _now())
    assert topic in _standing(engine)
    assert end(engine, turn, outcome="failed", settled_by="recovery")
    if another:
        await _heard(engine, [(open_topic(ANA), "something else")], "turn_later")
    assert topic not in _standing(engine) and _eyes(engine, topic) == ("topic one", "read")
    if another:
        assert end(engine, "turn_later")
        assert "topic one" in [row["text"] for row in ends(turn="turn_later")] and _eyes(engine, topic) == ("topic one", "over")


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
            seen_messages._hold(conn, ANA, ANA, {"message_id": "msg_c", "at": now, "over": True}, now)
            assert not seen_messages.went_out(conn, ANA, "msg_a", now)
            waits = wait_here(conn, ANA, "waits")
            assert not seen_messages.went_out(conn, ANA, row["id"], now)
            assert ANA in seen_messages.standing(conn) and not seen_messages.turn_over(conn, ANA, None)
            seen_messages.taken_back(conn, waits)
            assert ANA not in seen_messages.standing(conn)
            seen_messages.attach(conn, [{"id": "msg_a", "session_id": ANA, "author": "user"}])
    finally:
        event.remove(engine, "before_cursor_execute", note)
    reads = [each for each in statements if each[0].lstrip().upper().startswith("SELECT")]
    assert len(reads) >= 5
    with engine.connect() as conn:
        for statement, parameters in reads:
            plan = " ".join(row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters))
            assert "SEARCH" in plan and "SCAN" not in plan, (statement, plan)
            # After every Turn the chats of its Agent alone are looked at.
            assert ("ix_runtime_records_scope_anchor" in plan) is ("session_anchor = ?" in statement), (statement, plan)
    assert any("session_anchor = ?" in statement for statement, _ in reads)
