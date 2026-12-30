"""A partner has one chat for good: where its history cannot be read, it offers the reset, and then it answers again.

The Turn owner, delivery recovery, Vibey, the page's routes and the store are real; only the provider is scripted.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from core.agent_core.ai.provider import Done, ProviderError
from storage import messages_service
from tests.agent_core.fakes import assistant
from tests.test_model_hub_needs_person_launch import LiveInvokeHandle, RawOutcomeKind, _Chat, _answers, _outcome, _source
from tests.test_model_hub_vibey_consumer import _vibey_service
from tests.test_partner_topic_talk import local_owner, send
from tests.test_rooms import page
from tests.test_vibey_agent import _SCOPES, SESSION, _Harness, _insert_session, engine, session  # noqa: F401
from tests.two_rooms import open_conversation, open_topic
from vibe import internal_client
from vibe.i18n import t

PARTNER = t("vibeyAgent.error.historyUnreadablePartner", "en")
ORDINARY = t("vibeyAgent.error.historyUnreadable", "en", backend="Vibey")


#: The rows of one Turn that used a tool, by their place in the context, and the table each stands in.
ROWS = {"his message": (1, "messages"), "a tool step": (2, "messages"), "a tool result": (3, "agent_events"), "an answer": (4, "messages")}
_USES_A_TOOL = (
    b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function",'
    b'"function":{"name":"read","arguments":"{}"}}]},"finish_reason":null}]}\n\n'
    b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\ndata: [DONE]\n\n')


def _damage(engine, sid, seq=2, table="messages"):  # noqa: F811
    with engine.begin() as conn:
        changed = conn.execute(text(f"UPDATE {table} SET content_json='{{' WHERE session_id=:sid AND context_seq=:seq"),
                               {"sid": sid, "seq": seq})
        assert changed.rowcount == 1


def _shown(engine, sid):  # noqa: F811
    with engine.connect() as conn:
        return messages_service.list_session_messages(conn, session_id=sid)["messages"]


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("room, damaged", [
    *(("main chat", row) for row in ROWS), ("topic", "an answer"), ("ordinary chat", "an answer"),
])
def test_it_is_said_once_and_after_the_reset_the_partner_answers(engine, session, tmp_path, monkeypatch, room, damaged):  # noqa: F811
    monkeypatch.setattr(internal_client, "dispatch_async", AsyncMock(return_value={"status_code": 202, "body": {"ok": True}}))
    owner = local_owner()
    person = SESSION if room == "ordinary chat" else open_conversation("main")
    here = open_topic(person) if room == "topic" else person
    source = _source("src_works00001", "Work", protocol="openai_chat")
    chat = _Chat(engine, tmp_path, _vibey_service(tmp_path, [source]), session_id=person)
    chat.service.adapter.live_handles.append(LiveInvokeHandle(
        _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source.id), (_USES_A_TOOL,)))
    # A partner's answer stands in its final message alone here, so it is asked for it once more; an ordinary chat shows it.
    a_turn = 1 if room == "ordinary chat" else 2
    for _ in range(2 * a_turn):
        _answers(chat.service, source)
    asked = chat.service.adapter.requests

    async def say(words):
        await asyncio.to_thread(send, owner, here, words, key=words)
        await chat.settled()

    async def scenario():
        await say("hello")
        assert len(asked) == 1 + a_turn
        _damage(engine, person, *ROWS[damaged])
        for count, words in enumerate(("first", "second"), start=1):
            await say(words)
            told = [row for row in _shown(engine, person) if row["metadata"].get("event") == "backend_failure"]
            sentence = {"main chat": f"❌ {PARTNER}", "topic": f"{PARTNER} {t('partnerTopic.notSent', 'en')}",
                        "ordinary chat": f"❌ {ORDINARY}"}[room]
            assert [row["text"] for row in told] == [sentence] * count
            assert {row["metadata"]["error_kind"] for row in told} == {"TranscriptError"}  # The page's Reset button reads it.
            queued = (await asyncio.to_thread(page, owner, here, "queue"))["queued"]
            assert [(row["text"], row["unsent"]) for row in queued] == [("first", True), ("second", True)][:count]
            assert len(chat.starts) == 1 + count and not chat.held()
        assert len(asked) == 1 + a_turn
        if room == "ordinary chat":
            return
        before = {sid: _shown(engine, sid) for sid in {person, here}}
        agent = chat.controller.agent_service.agents["vibey"]
        assert (await agent.reset_conversation(person, notice="Conversation reset"))["ok"]
        await say("the next one")
        assert len(asked) == 1 + 2 * a_turn and "the next one" in str(asked[-1]) and len(chat.starts) == 4
        # As the sentence says: the messages stay, also those of a topic.
        for sid, rows in before.items():
            assert [row["id"] for row in _shown(engine, sid)][: len(rows)] == [row["id"] for row in rows]

    async def run():
        try:
            await scenario()
        finally:
            await chat.gateway.close()

    asyncio.run(run())


async def test_a_look_that_fails_costs_only_the_words(engine, session, tmp_path, monkeypatch):  # noqa: F811
    with engine.begin() as conn:
        _insert_session(conn, "ses_main", _SCOPES["avibe"])
    talk = _Harness(engine, tmp_path, "avibe", [[Done(assistant("hi"))]], session_id="ses_main")
    await talk.agent.handle_message(talk.request("hello"))
    _damage(engine, "ses_main")
    talk.new_agent()

    def fails(*_args):
        raise OSError("disk")

    monkeypatch.setattr("modules.agents.vibey.agent.is_bot_session", fails)
    await talk.agent.handle_message(talk.request("and now?"))
    assert _shown(engine, "ses_main")[-1]["text"] == f"❌ {ORDINARY}"
    assert talk.controller.terminals[-1]["is_error"] is True


async def test_a_partner_whose_chat_is_too_long_reads_as_before(engine, session, tmp_path):  # noqa: F811
    with engine.begin() as conn:
        _insert_session(conn, "ses_main", _SCOPES["avibe"])
    too_long = [ProviderError("overflow", "prompt is too long", False, status=400)]
    talk = _Harness(engine, tmp_path, "avibe", [[Done(assistant("hi"))], [Done(assistant(""))], *[too_long] * 6], session_id="ses_main")
    await talk.agent.handle_message(talk.request("hello"))
    await talk.agent.handle_message(talk.request("and now?"))
    assert _shown(engine, "ses_main")[-1]["text"] == f"❌ {t('vibeyAgent.error.contextExhausted', 'en')}"
