"""The user's to-do list takes the words of every chat, whichever program answers there, not only a partner's."""
import asyncio
from contextlib import asynccontextmanager

import pytest

from core.agent_core.messages import ToolCallBlock
from core.agent_core.tools.base import CallInstance
from core.speech_route import ENV
from storage import turn_speech
from storage.agent_transcript import SQLiteTranscriptStore
from tests.agent_core.fakes import assistant
from tests.test_every_session_speaks import chat  # noqa: F401
from tests.test_partner_topic_talk import end, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _read
from core.speech_route import shell_call
from tests.test_topic_commands import vibe  # noqa: F401
from tests.two_rooms import begin

pytestmark = pytest.mark.asyncio


@pytest.fixture
def turn(chat, vibe, monkeypatch):  # noqa: F811
    """The Session of the chat at work after a word of the user's, with its real command."""
    engine, owner, wakes, sid = chat
    count = iter(range(99))

    @asynccontextmanager
    async def running():
        n = next(count)
        send(owner, sid, "How far are you?", f"ask{n}")
        tid = await begin(engine, wakes[-1], f"turn_{n}")
        block = ToolCallBlock(f"call{n}", "bash", {"command": "true"})
        entry = await SQLiteTranscriptStore(engine).append_response(sid, assistant("", calls=(block,)), final=False, turn_id=tid)
        monkeypatch.setenv("AVIBE_SESSION_ID", sid)
        with shell_call({}, tid, CallInstance(sid, entry.row_id, entry.context_seq, block.id)) as env:
            monkeypatch.setenv(ENV, env[ENV])
            yield vibe
        monkeypatch.delenv(ENV)
        assert end(engine, tid)

    return running


def listed(owner):
    return owner("GET", "/api/todos").get_json()


def mark(owner, sid, mid, **body):
    return owner("PUT", f"/api/sessions/{sid}/messages/{mid}/todo", payload=body)


async def test_the_agent_puts_its_words_there_and_strikes_them(chat, turn):  # noqa: F811
    engine, owner, _, sid = chat
    async with turn() as run:
        out = await run("send", sid, "--todo", "choose A or B", "--urgent", words="Which one, A or B?")
        row = owner("GET", f"/api/sessions/{sid}/messages").get_json()["messages"][-1]
        ref = f"{sid}/{row['number']}"
        assert out == f"Sent as {ref}, on the user's to-do list, urgent."
        [todo] = listed(owner)["todos"]
        assert (todo["session_id"], todo["partner"], todo["topic"], todo["line"], todo["hurry"], todo["by"]) == (
            sid, None, None, "choose A or B", "urgent", {"kind": "partner"})
        assert todo["agent_backend"] == "vibey" and "title" in todo
        assert await run("send", "--edit", ref, "--todo", "A or B") == f'{ref} now reads "A or B". The message is as it was.'
        assert await run("send", "--done", ref, words="You took A.") == f'Struck: {ref}, "A or B".'
        assert await run("send", "--done", ref + "-7", words="Which?") == f"Not struck: {ref}-7 is no to-do."
    data = listed(owner)
    assert not data["todos"] and [(each["why"], each["struck_by"]) for each in data["struck_today"]] == [("You took A.", {"kind": "partner"})]


@pytest.mark.parametrize("backend", ["vibey", "claude", "codex", "opencode", "antigravity"])
async def test_the_user_marks_a_message_and_words_whichever_program_answers(chat, turn, backend):  # noqa: F811
    engine, owner, _, sid = chat
    async with turn() as run:
        await run("send", sid, words="Take this or this. Both work.")
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET agent_backend=?, title='The login' WHERE id=?", (backend, sid))
    asked, said = owner("GET", f"/api/sessions/{sid}/messages").get_json()["messages"]
    for mid, body in ((said["id"], {}), (said["id"], {"words": {"text": "this", "nth": 1}}), (asked["id"], {})):  # His own words too.
        response = mark(owner, sid, mid, waits=True, **body)
        assert response.status_code == 200 and response.get_json()["changed"], response.text
    rows = listed(owner)["todos"]
    assert [row["line"] for row in rows] == ["Take this or this. Both work.", "this", "How far are you"]
    assert {(row["title"], row["agent_backend"], row["partner"], row["topic"]) for row in rows} == {("The login", backend, None, None)}
    assert owner("PUT", f"/api/sessions/{sid}/messages/{said['id']}/keep", payload={"kept": True}).status_code == 200
    assert owner("GET", "/api/keeps").get_json()["keeps"][0]["agent_backend"] == backend
    assert mark(owner, sid, said["id"], n=1, waits=False).get_json()["changed"]
    assert len(listed(owner)["todos"]) == 2 and len(listed(owner)["struck_today"]) == 1


async def test_the_agent_hears_of_it_with_his_next_words_and_can_strike_it(chat, turn):  # noqa: F811
    engine, owner, wakes, sid = chat
    async with turn() as run:
        await run("send", sid, words="The report is ready.")
    said = owner("GET", f"/api/sessions/{sid}/messages").get_json()["messages"][-1]
    before = len(wakes)
    assert mark(owner, sid, said["id"], waits=True).status_code == 200
    ref = f"{sid}/{said['number']}-1"
    async with turn() as run:
        assert len(wakes) == before + 1  # Only his words woke it.
        told = [line for line in await asyncio.to_thread(_read, engine, [wakes[-1]]) if line.startswith("The user put")]
        assert told == [f"The user put your message {sid}/{said['number']} on their to-do list, as {ref}. "
                        f"Settled: `vibe send --done {ref}`, why on stdin. A clearer line: `vibe send --edit {ref} --todo '...'`."]
        assert (await run("send", "--done", ref, words="You have read it.")).startswith(f"Struck: {ref}")
    assert not listed(owner)["todos"]


async def test_a_message_from_before_the_chat_had_numbers_can_be_named_and_struck(chat, turn):  # noqa: F811
    engine, owner, wakes, sid = chat
    async with turn() as run:
        await run("send", sid, words="An old message.")
    old = owner("GET", f"/api/sessions/{sid}/messages").get_json()["messages"][-1]
    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM agent_messages WHERE room_message_id=?", (old["id"],))
    assert mark(owner, sid, old["id"], waits=True).get_json()["changed"]
    number = owner("GET", f"/api/sessions/{sid}/messages").get_json()["messages"][-1]["number"]
    async with turn() as run:
        told = "\n".join(await asyncio.to_thread(_read, engine, [wakes[-1]]))
        assert f"The user put your message {sid}/{number} on their to-do list, as {sid}/{number}-1." in told
        assert (await run("send", "--done", f"{sid}/{number}-1", words="Read.")).startswith("Struck: ")
    assert not listed(owner)["todos"]


async def test_a_mark_is_settled_where_the_final_message_is_still_the_answer(chat, turn):  # noqa: F811
    """There the Agent does not speak with the command, but hears of the mark all the same, and this is how it settles it."""
    engine, owner, wakes, sid = chat
    with engine.begin() as conn:
        turn_speech.set_every_session(conn, False)
    async with turn():
        pass
    asked = owner("GET", f"/api/sessions/{sid}/messages").get_json()["messages"][0]
    assert "number" not in asked and mark(owner, sid, asked["id"], waits=True).get_json()["changed"]
    number = owner("GET", f"/api/sessions/{sid}/messages").get_json()["messages"][0]["number"]
    ref = f"{sid}/{number}-1"
    async with turn() as run:
        assert f"as {ref}." in "\n".join(await asyncio.to_thread(_read, engine, [wakes[-1]]))
        assert (await run("send", "--edit", ref, "--todo", "Answer him")).startswith(f'{ref} now reads "Answer him".')
        assert (await run("send", "--done", ref, words="Answered.")).startswith(f"Struck: {ref}")
    assert not listed(owner)["todos"]


async def test_an_archived_chat_takes_its_rows_along_and_brings_them_back(chat, turn):  # noqa: F811
    engine, owner, _, sid = chat
    async with turn() as run:
        await run("send", sid, "--todo", "choose", words="A or B?")
    mid = owner("GET", f"/api/sessions/{sid}/messages").get_json()["messages"][-1]["id"]
    for status, seen, answer in (("archived", 0, 409), ("active", 1, 200)):
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE agent_sessions SET status=? WHERE id=?", (status, sid))
        assert len(listed(owner)["todos"]) == seen and not listed(owner)["struck_today"]
        assert mark(owner, sid, mid, waits=True).status_code == answer


async def test_who_does_not_manage_has_no_list_there_either(chat, turn, management_http):  # noqa: F811
    engine, owner, _, sid = chat
    async with turn() as run:
        await run("send", sid, "--todo", "choose", words="A or B?")
    mid = owner("GET", f"/api/sessions/{sid}/messages").get_json()["messages"][-1]["id"]
    viewer = management_http("viewer")
    assert viewer("GET", "/api/todos").status_code == 403
    assert mark(viewer, sid, mid, waits=True).status_code == 403


def test_whoever_speaks_reads_of_the_list_in_the_same_words():
    """A partner read of it, any other Session only once the user had marked something himself."""
    from core import speaking_texts

    for slip in (False, True):
        ordinary, partner = (speaking_texts.speaking_section(handle, topics=True, slip=slip) for handle in (None, 'product'))
        assert speaking_texts._TODOS.format(handle='sesabc1234567') in ordinary and speaking_texts._TODOS.format(handle='product') in partner
