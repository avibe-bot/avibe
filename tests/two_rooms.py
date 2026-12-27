"""The same conversation with a partner, held in its main chat and in a topic.

A partner is one Session with many rooms (``storage.rooms``). What a person can do in
the main chat they can do in a topic, by the same code: a test of the main chat takes
``room`` and runs in both. Posts, reads and page events name the room; the Turn, the
queue and the Delivery belong to the person.
"""
from __future__ import annotations

from contextlib import contextmanager

import pytest

from core.agent_core.messages import ToolCallBlock, ToolResultMessage, text
from core.agent_core.tools.base import CallInstance
from core.agent_input import im_dispatch_text
from core.im_reply import room_message_id
from core.input_admission import AdmissionDecision, InputEnvelope, InputProvenance, InputSender, admit_input
from core.speech import speak
from core.workbench_media import prepare_reply_media
from storage import message_deliveries as store, turn_speech
from storage.agent_session_rows import is_partner_topic
from storage.agent_transcript import SQLiteTranscriptStore
from storage.background_turn_runs import run_update_event_transaction
from storage.rooms import heard_id, shown_id  # noqa: F401
from tests.agent_core.fakes import assistant, user


def open_topic(person: str, *, title: str = "语音卡片", project_id: str | None = None) -> str:
    from storage import topic_list_setting
    from storage.agent_session_rows import visible_bot_session_agent_id
    from storage.db import get_cached_sqlite_engine
    from storage.workbench_sessions_service import create_partner_topic

    with get_cached_sqlite_engine().begin() as conn:
        if not topic_list_setting.enabled(conn):
            topic_list_setting.update_settings(conn, {"enabled": True})
        return create_partner_topic(conn, agent_id=visible_bot_session_agent_id(conn, person), title=title,
                                    project_id=project_id, opened_from=None, title_source="agent")


@pytest.fixture(params=["main", "topic"])
def room(request):
    """``room(person)`` is the id a page has open: the partner's own, or a topic's."""
    return (lambda person: person) if request.param == "main" else open_topic


#: The same test in an ordinary chat, in a partner's main chat, and in a topic with that partner. The file's own
#: ``conversation`` fixture says which, and its Session maker asks ``open_conversation``.
in_every_room = pytest.mark.parametrize("conversation", ["chat", "main", "topic"], indirect=True)
#: What becomes of a Turn, and its quota, is told in the main chat alone (owner, 2026-12-25).
in_main_chats = pytest.mark.parametrize("conversation", ["chat", "main"], indirect=True)


def open_conversation(kind: str, *, project_id: str | None = None) -> str:
    from core.bots import BotService
    from core.vibe_agents import VibeAgentStore
    from vibe.authorization import instance_owner_context

    agents = VibeAgentStore()
    try:
        agents.ensure_builtin_default_agents([])
        with BotService(agents) as bots:
            bots.ensure_main_bot()
            person = bots.create_bot(display_name="Research", handle="research",
                                     authorization_context=instance_owner_context()).session_id
    finally:
        agents.close()
    return person if kind == "main" else open_topic(person, project_id=project_id)


def hearer(room: str) -> str:
    """The Session whose Turn takes what is said here. Of an ordinary chat it is the chat itself."""
    from storage import rooms
    from storage.db import get_cached_sqlite_engine

    with get_cached_sqlite_engine().connect() as conn:
        return rooms.place(conn, room).person or room


def wait_here(conn, room: str, text: str, *, scope_id=None, now=None, state="queued", priority="p3", did=None, metadata=None) -> dict:
    """A person's message in this room that the hearer has not taken yet."""
    from storage import rooms

    where = rooms.place(conn, room)
    person = where.person or room
    did = heard_id(room, did or store.new_delivery_id())
    store.insert_delivery(conn, delivery_id=did, session_id=person, priority=priority, state=state, dispatch_text=text, now=now,
                          snapshot=store.message_snapshot(scope_id=scope_id, session_id=person, platform="avibe",
                                                          author="user", source="user", text=text, room_id=where.topic, metadata=metadata))
    return store.get_delivery(conn, did)


class _OlderPolicy:
    id = "default"

    def decide(self, envelope):
        return AdmissionDecision("steer", self.id, store.OWNER_TOPIC_REASON)


def said_before_the_one_road(conn, person: str, topic: str, text: str) -> dict:
    """The owner's words in a topic as an older version wrote them down, in a chat app's envelope. Such rows are still read.

    ``topic`` is a partner's topic (``top…``) or a room of the first experiment (``top_…``), whose words had no mark of their own.
    """
    room, mid = f"avibe::channel::{topic}", room_message_id()
    floor = conn.exec_driver_sql("SELECT coalesce(max(context_seq),0) FROM messages WHERE session_id=?", (person,)).scalar()
    origin = {"platform": "avibe", "room": room, "channel_id": topic, "message_id": mid, "topic": "Files", "context_floor": floor,
              "sender_id": "owner", "sender_name": "Owner", "role": "admin", "is_reply": False, "body_chars": len(text)}
    native = store.native_dedupe_key("avibe", mid, scope_id=room)
    envelope = InputEnvelope(
        person, None, InputSender("harness"), "harness", InputProvenance("im", origin="harness", native_message_id=native),
        text=text, dispatch_text=im_dispatch_text(origin, text), to_bot=True,
        metadata={"scheduled_provenance": {"platform_specific": {"im_origin": origin}}})
    prefix = store.TOPIC_INPUT if is_partner_topic(topic) else ""
    return admit_input(conn, envelope, delivery_id=prefix + store.new_delivery_id(),
                       dedupe_key=store.native_dedupe_key("avibe", native), policy=_OlderPolicy()).delivery


async def hear(engine, tid, delivery):
    """The partner takes the message into its running Turn, and into its memory."""
    with run_update_event_transaction(engine) as conn:
        row = store.get_delivery(conn, delivery['id'])
        if row['state'] == 'queued' or row['state'] == 'reserved':
            assert store.open_steer_attempt(conn, row['id'], expected_version=row['version'], turn_id=tid,
                                            attempt_id='att' + row['id'], expected_native_turn_id='native')
            assert store.materialize_steer_acceptance(conn, leader_delivery_id=row['id'], expected_attempt_id='att' + row['id'],
                                                      turn_id=tid, evidence={'kind': 'accepted'})
        mid = store.get_delivery(conn, row['id'])['message_id']
    await SQLiteTranscriptStore(engine).consume_input(delivery['session_id'], mid, user(delivery['dispatch_text']))


async def begin(engine, delivery, tid='turn_room'):
    from tests.test_partner_topic_talk import accept, start

    with engine.connect() as conn:
        delivery = store.get_delivery(conn, delivery['id'])
    start(engine, [delivery], tid)
    with run_update_event_transaction(engine) as conn:
        assert accept(conn, tid)
    await hear(engine, tid, delivery)
    return tid


@contextmanager
def _running(tid, call):
    turn_speech.begin_call(tid, call)
    try:
        yield
    finally:
        turn_speech.end_call(tid, call)


async def step(engine, tid, name, *, address=None, words=None, number=None, person='ses_main'):
    """One tool call of the partner; with an address it speaks there. Returns the step's id and the word."""
    from tests.test_tool_activity_projection import _mark

    handle = person.removeprefix('ses_')
    transcript = SQLiteTranscriptStore(engine)
    block = ToolCallBlock(name, 'bash', {'command': name})
    entry = await transcript.append_response(person, assistant('', calls=(block,)), final=False, turn_id=tid, metadata=_mark())
    word = None
    if address:
        prepared = prepare_reply_media(words)
        call = CallInstance(person, entry.row_id, entry.context_seq, block.id)
        with _running(tid, call), run_update_event_transaction(engine) as conn:
            word = speak(conn, call, handle if address == person else address, number, words, name, prepared=prepared)
    await transcript.append_tool_result(person, ToolResultMessage(block.id, block.name, (text('ok'),)), details={}, turn_id=tid)
    return f'tool:{entry.row_id}:{block.id}', word
