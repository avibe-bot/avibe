"""What the user can read in one of a partner's own rooms is no step: new words, a changed message, an emoji.

Product, 2026-12-27: a person does not note in one room that it spoke in another. In a partner's chat about half of all
Turns consisted of that one step. A sending that failed, and a letter to anybody else, stay steps: he sees them nowhere.
"""
import pytest

from core.agent_core.messages import ToolCallBlock, ToolResultMessage, text
from core.agent_core.tools.jobs import CallInstance
from core.workbench_media import prepare_reply_media
from core.speech import speak
from core.tool_activity import Says, says as said
from storage import agent_activity_service as activity, tool_activity_service
from storage.agent_transcript import SQLiteTranscriptStore
from storage.background import run_update_event_transaction
from tests.agent_core.fakes import assistant
from tests.test_partner_topic_talk import create, end, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_tool_activity_projection import _mark
from tests.two_rooms import _running, begin
from vibe.authorization import instance_owner_context

ME = "ses_main"


def says(address, words="Two things.", more=""):
    return f"vibe send {address}{more} <<'M'\n{words}\nM"


@pytest.mark.parametrize(("command", "to"), [
    (says("main"), "main"), (says("main/17"), "main"), (says("ses_main", more=" --no-reply"), "ses_main"), (says("top8w9dtxqmbt/6201", "a\n\nb `c` $d"), "top8w9dtxqmbt"),
    ('vibe send main/3 <<"MSG_END"\nhi\nMSG_END\n', "main"), ("vibe send --no-reply main <<'M'\nM", "main"), ("vibe send main --text-file /work/answer.md", "main"),
    # As partners really write it: with a shorter output.
    ("vibe send main/10674 <<'MSG_END' 2>&1 | tail -1\nhi\nMSG_END", "main"), ("vibe send main <<'M' | head -n 2\nhi\nM\n", "main"),
    ("vibe send main --text-file /tmp/p.md 2>&1 | tail -1", "main"), ("vibe send main <<'M' | tee log\nhi\nM", None), ("vibe send main <<'M' 2>&1 | tail -1; make\nhi\nM", None),
    # Whatever else a command does is work, or can be.
    (says("main") + "\nrm -rf build", None), (says("main") + "\nrm -rf build\nM", None), ("make && " + says("main"), None), (says("main").replace("'M'", "M"), None), (says("main") + " | head -1", None), ("vibe send main < words.md", "main"), ("vibe send main < words.md; make", None),
    ("vibe send --withdraw main/17", None), ("vibe send --edit main/17", None), ("vibe send --react 👍 main/17 <<'M'\nhi\nM", None),
    ("vibe send --react $(make) main/17", None),
    ("vibe send main --when later <<'M'\nhi\nM", None), ("vibe send main --text-file $(make)", None), ("vibe send main", None), ("echo vibe send main", None),
])
def test_only_a_command_that_does_nothing_else_counts_as_words(command, to):
    assert said("bash", {"command": command}) == (Says("words", to) if to else Says("more"))
    assert said("bash", {"command": "make test"}) == Says("more")
    assert said("read", {"command": command}) is None and said("bash", {"command": None}) is None


@pytest.mark.parametrize("command", [
    "vibe send --edit top8w9dtxqmbt/17 <<'M' 2>&1 | tail -1\nhi\nM", "vibe send top8w9dtxqmbt/17 --edit <<'M'\nhi\nM", "vibe send --edit top8w9dtxqmbt/17 --text-file /tmp/p.md",
    "vibe send --react 👍 top8w9dtxqmbt/17", "vibe send top8w9dtxqmbt/17 --react ❤️ 2>&1 | tail -1",
])
def test_a_changed_message_and_an_emoji_are_said_too(command):
    assert said("bash", {"command": command}) == Says("change", "top8w9dtxqmbt")


async def call(engine, tid, *commands, spoken=(), told="Sent as main/9.", person=ME):
    """One response of the partner with these commands. ``spoken``: which of them really said something, and where. ``told``: what
    each command answers; None while it still runs."""
    store = SQLiteTranscriptStore(engine)
    blocks = [ToolCallBlock(f"c{tid}:{n}", "bash", {"command": command}) for n, command in enumerate(commands)]
    entry = await store.append_response(person, assistant("", calls=tuple(blocks)), final=False, turn_id=tid, metadata=_mark())
    for n, where in dict(spoken).items():
        at = CallInstance(person, entry.row_id, entry.context_seq, blocks[n].id)
        with _running(tid, at), run_update_event_transaction(engine) as conn:
            speak(conn, at, where, None, f"Words {n}.", f"key{tid}{n}{entry.context_seq}", prepared=prepare_reply_media("x"))
    for n, block in enumerate(blocks):
        answer = told[n] if isinstance(told, (list, tuple)) else told
        if answer is not None:
            await store.append_tool_result(person, ToolResultMessage(block.id, block.name, (text(answer),)), details={}, turn_id=tid)
    return entry


def steps(engine, session=ME):
    """What the chat shows: how many steps, and the text of each. Both roads must say the same."""
    with engine.connect() as conn:
        groups = activity.list_turn_groups(conn, session_id=session, authorization_context=instance_owner_context())["groups"]
        shown = [activity.get_turn_group(conn, session_id=session, group_id=group["id"], authorization_context=instance_owner_context()) for group in groups]
    assert [group["steps"] for group in groups] == [len(group["rows"]) for group in shown]
    return [row["text"] for group in shown for row in group["rows"]]


@pytest.fixture
def chat(talk):  # noqa: F811
    engine, owner, wakes = talk
    send(owner, ME, "What is left?")
    return engine, owner, wakes


@pytest.mark.asyncio
async def test_an_answer_without_work_has_no_line(chat):
    engine, _, wakes = chat
    tid = await begin(engine, wakes[-1])
    await call(engine, tid, says("main/1"), spoken={0: "main"})
    assert steps(engine) == []
    end(engine, tid)
    assert steps(engine) == []


@pytest.mark.asyncio
async def test_what_was_done_is_counted_and_the_words_are_not(chat):
    engine, _, wakes = chat
    tid = await begin(engine, wakes[-1])
    await call(engine, tid, "make test", told="ok")
    await call(engine, tid, says("main/1"), "ls", spoken={0: "main"}, told=("Sent as main/9.", "a"))
    end(engine, tid)
    left = steps(engine)
    assert len(left) == 2 and "make test" in left[0] and "ls" in left[1]


@pytest.mark.asyncio
async def test_what_was_said_in_another_of_its_rooms_is_no_step_either(chat):
    engine, owner, wakes = chat
    topic = create(owner, "main")
    tid = await begin(engine, wakes[-1])
    await call(engine, tid, says(topic), spoken={0: topic}, told=f"Sent as {topic}/9.")
    await call(engine, tid, says(topic), says("main"), spoken={0: topic, 1: "main"}, told=(f"Sent as {topic}/10.", "Sent as main/11."))
    await call(engine, tid, f"vibe send --edit {topic}/9 <<'M'\nbetter\nM", told=f"Changed {topic}/9. The number stays; nobody was notified.")
    await call(engine, tid, f"vibe send --edit {topic}/9 <<'M'\nbetter\nM", told=f"{topic}/9 says that already.")
    await call(engine, tid, "vibe send --react 👍 main/1", told="👍 is on main/1. Nobody was notified.")
    end(engine, tid)
    assert steps(engine) == []


@pytest.mark.asyncio
async def test_a_sending_that_failed_or_went_to_somebody_else_stays(chat):
    engine, owner, wakes = chat
    topic = create(owner, "main")
    tid = await begin(engine, wakes[-1])
    await call(engine, tid, says("main/99"), told="Not sent: 99 is not a message of this chat.")
    await call(engine, tid, f"vibe send --edit {topic}/9 <<'M'\nbetter\nM", told=f"Not changed: this Turn was stopped.\nThe words that were not sent:\nChanged {topic}/9. The number stays; nobody was notified.")
    await call(engine, tid, "vibe send --react 🦖 main/1", told="No emoji put there: that emoji is not in the set the page can show.")
    await call(engine, tid, says("product"), told="Sent as product/12.")
    await call(engine, tid, says("sesk8m4q2p7x"), told="Sent as sesk8m4q2p7x/12.")
    # Two in one response, one of them refused: only the one that stands in the chat is left out.
    await call(engine, tid, says("main/1", "first"), says("main/99", "second"), spoken={0: "main"}, told=("Sent as main/9.", "Not sent: no."))
    # The word in the chat is that of the command that did more than say it.
    await call(engine, tid, "make && " + says("main/1", "fifth"), says("main/97", "sixth"), spoken={0: "main"}, told=("Sent as main/11.", "Not sent: no."))
    # A new topic's first words are on record as well, and are no proof for the sending beside it.
    await call(engine, tid, f"vibe topic new --title Tea <<'M'\nhi\nM", says("main/98", "seventh"), spoken={0: topic}, told=("Opened.", "Not sent: no."))
    # Its own Session id is no room: that is a letter to itself.
    await call(engine, tid, says(ME, "eighth"), told=f"Sent as {ME}/13.")
    # The word that did stand somewhere is that of the other command.
    await call(engine, tid, says("main/98", "third"), says(topic, "fourth"), spoken={1: topic}, told=("Not sent: no.", f"Sent as {topic}/10."))
    end(engine, tid)
    left = steps(engine)
    assert len(left) == 12
    for words, line in zip(("main/99", "better", "🦖", "product", "sesk8m4q2p7x", "second", "fifth", "sixth", "Tea", "seventh", "eighth", "third"), left):
        assert words in line


@pytest.mark.asyncio
async def test_while_it_runs_it_is_not_shown_and_a_cut_one_is(chat):
    engine, _, wakes = chat
    tid = await begin(engine, wakes[-1])
    await call(engine, tid, says("main/1"), told=None)
    assert steps(engine) == []
    end(engine, tid, outcome="failed")
    assert len(steps(engine)) == 1  # Nobody knows what became of it, and no word stands in the chat.


@pytest.mark.asyncio
async def test_nothing_of_it_is_announced_live_and_a_failed_one_is(chat, monkeypatch):
    from core import message_mirror

    engine, _, wakes = chat
    announced = []
    monkeypatch.setattr("core.inbox_events.bus.publish", lambda kind, data: announced.append(data))
    tid = await begin(engine, wakes[-1])
    good = await call(engine, tid, says("main/1"), spoken={0: "main"})
    bad = await call(engine, tid, says("main/99"), told="Not sent: no.")
    with engine.connect() as conn:
        for entry, shown in ((good, 0), (bad, 1)):
            announced.clear()
            for step in tool_activity_service.response_steps(conn, session_id=ME, response_ids=(entry.row_id,)):
                message_mirror._publish_activity_event(step)
            assert len(announced) == shown


@pytest.mark.asyncio
async def test_no_look_at_the_words_where_nobody_said_anything(chat, monkeypatch):
    engine, _, wakes = chat
    tid = await begin(engine, wakes[-1])
    await call(engine, tid, "make test", says("product"), told=("ok", "Sent as product/3."))
    with engine.connect() as conn:
        steps_ = tool_activity_service.response_steps(conn, session_id=ME, response_ids=())
        assert steps_ == []
        monkeypatch.setattr(conn, "execute", lambda *_: (_ for _ in ()).throw(AssertionError("a read")))
        assert tool_activity_service.own_words(conn, ME, [{"response_id": "r", "says": Says("words", "product"), "turn_id": tid}, {"response_id": "r", "says": None, "turn_id": tid}]) == set()


@pytest.mark.asyncio
async def test_a_session_that_is_no_partner_keeps_its_steps(chat, tmp_path):
    """It has no handle, and a tool that says nothing has no address: the two are not the same."""
    from storage import projects_service

    engine, owner, wakes = chat
    with engine.begin() as conn:
        project = projects_service.create_project(conn, str(tmp_path), "Work")
    sid = owner("POST", "/api/sessions", payload={"agent_backend": "vibey", "project_id": project["id"]}).get_json()["id"]
    send(owner, sid, "Do it")
    tid = await begin(engine, wakes[-1], "turn_ordinary")
    await call(engine, tid, "make test", told=None, person=sid)
    left = steps(engine, sid)
    assert len(left) == 1 and "make test" in left[0]
    await call(engine, tid, says(sid), told=None, person=sid)
    assert len(steps(engine, sid)) == 1
    # A partner's topic is not its own: that is a letter to somebody else.
    await call(engine, tid, says("top8w9dtxqmbt"), told="Sent as top8w9dtxqmbt/3.", person=sid)
    assert len(steps(engine, sid)) == 2


@pytest.mark.asyncio
async def test_the_words_are_sought_by_their_turn(chat):
    """Not through all that was ever said in this chat: it is asked for every live step."""
    from sqlalchemy import event

    engine, _, wakes = chat
    tid = await begin(engine, wakes[-1])
    entry = await call(engine, tid, says("main/1"), spoken={0: "main"})
    asked = []
    with engine.connect() as conn:
        event.listen(conn, "before_cursor_execute", lambda _c, _cur, statement, params, *_: asked.append((statement, params)))
        tool_activity_service.response_steps(conn, session_id=ME, response_ids=(entry.row_id,))
        (statement, params), = [each for each in asked if "sender_turn_id" in each[0]]
        for known in (False, True):  # As in a young database, and once SQLite has counted its rows.
            if known:
                conn.exec_driver_sql("ANALYZE")
            plan = "\n".join(row[3] for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN /* {known} */ " + statement, params))
            assert "ix_agent_messages_turn (sender_turn_id=?)" in plan and "SCAN w" not in plan, plan
