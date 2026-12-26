"""A partner's word shows which message it answers: on reading, live, and by the same rule about who may read."""
import json

import pytest

from storage import messages_service, topic_list_setting
from storage.db import get_cached_sqlite_engine
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.two_rooms import begin, room, step, wait_here  # noqa: F401

ANA = "ses_main"


@pytest.fixture
def chat(partner, management_http, room):  # noqa: F811
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:  # A partner speaks for itself where topics are on.
        topic_list_setting.update_settings(conn, {"enabled": True})
    return engine, room(ANA)


def _page(engine, chat_id):
    with engine.connect() as conn:
        return messages_service.list_session_messages(conn, session_id=chat_id, limit=50)["messages"]


async def _answered(engine, chat_id):
    with engine.begin() as conn:
        asked = wait_here(conn, chat_id, "Which picture is the light one?\nThe third?")
    turn = await begin(engine, asked)
    number = next(row["number"] for row in _page(engine, chat_id) if row["author"] == "user")
    _, word = await step(engine, turn, "answer", address=chat_id, words="The third.", number=number)
    _, other = await step(engine, turn, "aside", address=chat_id, words="All seven are done.")
    return number, word, other


async def test_an_answer_names_the_message_and_a_word_of_its_own_accord_names_none(chat):
    engine, chat_id = chat
    number, word, other = await _answered(engine, chat_id)
    rows = {row["id"]: row for row in _page(engine, chat_id)}
    quote = rows[word.message_id]["quote"]
    assert (quote["number"], quote["author"], quote["state"], quote["text"], quote["answers"]) == (
        number, "user", "ok", "Which picture is the light one?", True)
    assert "quote" not in rows[other.message_id]


async def test_the_live_event_carries_it_as_the_page_reads_it(chat):
    from vibe import ui_server
    from vibe.authorization import instance_owner_context

    engine, chat_id = chat
    _, word, _ = await _answered(engine, chat_id)
    with engine.connect() as conn:
        row = messages_service.get_message(conn, word.message_id)
    # Buffered frames may carry words of before: they are read again for each reader.
    stale = {**row, "quote": {**row["quote"], "text": "stale"}}
    frame = json.loads(ui_server._workbench_event_payload_for_context(
        instance_owner_context(), "message.new", json.dumps({"type": "message.new", "data": stale})))
    assert frame["data"]["quote"] == row["quote"]


async def test_a_person_cannot_claim_an_answer(chat):
    engine, chat_id = chat
    _, _, other = await _answered(engine, chat_id)
    with engine.begin() as conn:
        mine = next(row for row in _page(engine, chat_id) if row["author"] == "user")
        conn.exec_driver_sql("UPDATE messages SET metadata_json=json_set(metadata_json,'$.answer_to',?) WHERE id=?",
                             (other.message_id, mine["id"]))
    assert all("quote" not in row for row in _page(engine, chat_id) if row["author"] == "user")
