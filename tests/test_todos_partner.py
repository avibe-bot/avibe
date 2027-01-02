"""The partner's half of the user's to-do list, through the real command, the real routes and the one teller."""
import asyncio
from contextlib import asynccontextmanager
import re

import pytest

from core import reactions
from core.caller_context import CallerContext
from core.agent_core.messages import ToolCallBlock, ToolResultMessage, text
from core.agent_core.tools.base import CallInstance
from core.speech_route import ENV, shell_call
from storage import message_deliveries, message_todos, todo_telling
from storage.agent_transcript import SQLiteTranscriptStore
from tests.agent_core.fakes import assistant
from tests.scenarios.permissions.test_cli_invocation_authority import _pair_instance, _snapshot
from tests.test_partner_topic_talk import create, end, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _read, _say
from tests.test_reactions import clock, teller  # noqa: F401
from tests.test_rooms import PERSON, here, page  # noqa: F401
from tests.test_topic_commands import vibe  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401
from tests.two_rooms import begin

ANSWERS = "[This answers your to-do {}, which stands until you strike it: `vibe send --done {}`, why on stdin."


@pytest.fixture
def turn(talk, vibe, monkeypatch):  # noqa: F811
    """``async with turn(room) as vibe``: the partner at work after a word of his there, with its real command."""
    engine, owner, wakes = talk
    count = iter(range(99))

    @asynccontextmanager
    async def running(room):
        n = next(count)
        _say(owner, room, "How far are you?", f"ask{n}")
        tid = await begin(engine, wakes[-1], f"turn_{n}")
        block = ToolCallBlock(f"call{n}", "bash", {"command": "true"})
        entry = await SQLiteTranscriptStore(engine).append_response(PERSON, assistant("", calls=(block,)), final=False, turn_id=tid)
        with shell_call({}, tid, CallInstance(PERSON, entry.row_id, entry.context_seq, block.id)) as env:
            monkeypatch.setenv(ENV, env[ENV])
            yield vibe
        monkeypatch.delenv(ENV)
        assert end(engine, tid)

    return running


def address(room):
    return "main" if room == PERSON else room


def said(owner, room):
    return [row for row in page(owner, room)["messages"] if row["author"] == "agent"]


def todo(engine, row, n=0):
    with engine.connect() as conn:
        return message_todos.of(conn, row["id"], n)


def change(owner, room, row, **body):
    response = owner("PUT", f"/api/sessions/{room}/messages/{row['id']}/todo", payload=body)
    assert response.status_code == 200, response.text
    return response.get_json()


async def lines(engine, wake):
    return [line for line in await asyncio.to_thread(_read, engine, [wake]) if line.startswith(("The user ", "[This answers"))]


async def test_a_message_goes_on_the_list_with_its_words_and_is_struck_with_a_reason(talk, here, turn):  # noqa: F811
    engine, owner, _ = talk
    at = address(here)
    async with turn(here) as vibe:  # noqa: F811
        out = await vibe("send", at, "--todo", "choose  A\nor B", "--urgent", words="Which one, A or B?")
        [row] = said(owner, here)
        ref = f"{at}/{row['number']}"
        assert out == f"Sent as {ref}, on the user's to-do list, urgent."
        assert (row["text"], todo(engine, row)["line"], todo(engine, row)["hurry"]) == ("Which one, A or B?", "choose A or B", "urgent")
        assert re.search(rf'\n  to-do {re.escape(ref)}, urgent: "choose A or B"', "\n" + await vibe("topic"))
        for nothing in ("", " \n", "…"):
            assert await vibe("send", "--done", ref, words=nothing) == "Not struck: say in one sentence why, on standard input. The user can read it."
        assert await vibe("send", "--done", ref, words="You took A.") == f'Struck: {ref}, "choose A or B".'
        assert (todo(engine, row)["state"], todo(engine, row)["why"]) == ("struck", "You took A.")
        assert await vibe("send", "--done", ref, words="Again.") == f"{ref} is struck already."
        assert todo(engine, row)["why"] == "You took A." and "to-do" not in await vibe("topic")


async def test_a_to_do_stands_when_the_partner_goes_back_before_it(talk, here, turn):  # noqa: F811
    """Its words leave the main chat with the memory. He still has to do it, and only he or the partner strikes it."""
    from storage import context_return, restore_points
    from tests.test_restore_points import _save

    engine, owner, _ = talk
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
    point = _save(engine, PERSON)
    async with turn(here) as vibe:  # noqa: F811
        await vibe("send", address(here), "--todo", "choose A or B", words="Which one, A or B?")
        [row] = said(owner, here)
    await SQLiteTranscriptStore(engine).append_tool_result(PERSON, ToolResultMessage("call0", "bash", (text("ok"),)), details={}, turn_id="turn_0")
    context_return.switch(engine, PERSON, point, save_present=False)
    assert len(said(owner, here)) == (here != PERSON)
    assert todo(engine, row)["line"] == "choose A or B"
    with engine.connect() as conn:
        assert [each["message_id"] for each in message_todos.listed(conn, None)["todos"]] == [row["id"]]
    async with turn(here) as vibe:  # noqa: F811
        ref = f"{address(here)}/{row['number']}"
        assert ref in await vibe("topic")
        assert await vibe("send", "--done", ref, words="You took A.") == f'Struck: {ref}, "choose A or B".'
    with engine.connect() as conn:
        assert not message_todos.listed(conn, None)["todos"]


async def test_what_was_taken_out_loses_its_mark_by_his_hand_and_gets_no_new_one(talk, turn, clock, teller):  # noqa: F811
    """His lists still show it, so all he can do there works: strike it, hurry it, take it back, keep it no longer, and undo that.
    The partner may wait for the to-do by its number, so it is told of the strike."""
    from storage import context_return, restore_points
    from tests.test_restore_points import _save

    engine, owner, wakes = talk
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
    point = _save(engine, PERSON)
    async with turn(PERSON) as vibe:  # noqa: F811
        await vibe("send", "main", "--todo", "choose A or B", words="Which one, A or B?")
        await vibe("send", "main", words="Something else.")
        row, plain = said(owner, PERSON)
    await SQLiteTranscriptStore(engine).append_tool_result(PERSON, ToolResultMessage("call0", "bash", (text("ok"),)), details={}, turn_id="turn_0")

    def press(message, kind, **body):
        return owner("PUT", f"/api/sessions/{PERSON}/messages/{message['id']}/{kind}", payload=body).status_code

    assert press(row, "keep", kept=True) == 200
    context_return.switch(engine, PERSON, point, save_present=False)
    assert not said(owner, PERSON)
    assert press(plain, "keep", kept=True) == press(plain, "todo", waits=True) == 404
    assert press(row, "todo", waits=True, words={"text": "A or B", "nth": 0}) in (400, 404)
    assert press(row, "todo", hurry="urgent", n=0) == 200 and todo(engine, row)["hurry"] == "urgent"
    for waits, state in ((False, "struck"), (True, "waits"), (False, "struck")):
        assert press(row, "todo", waits=waits, n=0) == 200 and todo(engine, row)["state"] == state
    with engine.connect() as conn:
        assert [each["message_id"] for each in message_todos.keeps(conn, None)["keeps"]] == [row["id"]]
    clock(20)
    await teller()
    assert await lines(engine, wakes[-1]) == [f'The user struck your to-do main/{row["number"]}: "choose A or B".']
    with engine.connect() as conn:
        at = conn.exec_driver_sql("SELECT kept_at FROM message_keeps").scalar()
    assert [press(row, "keep", kept=False), press(row, "keep", kept=True), press(row, "keep", kept=True, at=at)] == [200, 404, 200]
    with engine.connect() as conn:
        assert [each["message_id"] for each in message_todos.keeps(conn, None)["keeps"]] == [row["id"]]
    assert press(row, "keep", kept=False) == 200
    with engine.connect() as conn:
        assert not message_todos.keeps(conn, None)["keeps"] and not message_todos.listed(conn, None)["todos"]


async def test_a_new_one_takes_the_place_of_the_one_it_names_and_of_no_other(talk, here, turn):  # noqa: F811
    engine, owner, _ = talk
    at = address(here)
    async with turn(here) as vibe:  # noqa: F811
        await vibe("send", at, "--todo", "choose A or B", "--urgent", words="A or B?")
        [first] = said(owner, here)
        asked = next(row for row in page(owner, here)["messages"] if row["author"] == "user")
        out = await vibe("send", f"{at}/{asked['number']}", "--todo", "sign the form", words="Please sign.")
        second = said(owner, here)[-1]
        assert out == f"Sent as {at}/{second['number']}, on the user's to-do list." and todo(engine, first)["state"] == "waits"
        out = await vibe("send", f"{at}/{first['number']}", "--todo", "choose A, B or C", words="There is a C now.")
        third = said(owner, here)[-1]
        assert out == f"Sent as {at}/{third['number']}, on the user's to-do list in place of {first['number']}."
        assert [todo(engine, row)["state"] for row in (first, second, third)] == ["struck", "waits", "waits"]
        assert todo(engine, third)["hurry"] == "urgent"  # Nobody has said that there is time now.
        # An answer without ``--todo`` to its own message strikes nothing.
        await vibe("send", f"{at}/{third['number']}", words="C costs 3 more.")
        assert todo(engine, third)["state"] == "waits"
        # One that is struck has no place to take, and no hurry to hand on.
        await vibe("send", "--done", f"{at}/{third['number']}", words="You took C.")
        out = await vibe("send", f"{at}/{third['number']}", "--todo", "pay for C", words="Please pay.")
        fourth = said(owner, here)[-1]
        assert out == f"Sent as {at}/{fourth['number']}, on the user's to-do list." and todo(engine, fourth)["hurry"] is None


@pytest.mark.parametrize("argv, words, why", [
    (("main", "--todo", " "), "A or B?", "say in one line what the user has to do, as in --todo 'choose A or B'."),
    (("main", "--todo", "x" * 231), "A or B?", "the line of --todo has 231 characters, and 200 is the most. The rest belongs in the message."),
    (("main", "--urgent"), "A or B?", "--urgent and --no-rush go with --todo."),
    (("main", "--todo", "choose", "--urgent", "--no-rush"), "A or B?", "--urgent or --no-rush, not both."),
    (("research", "--todo", "choose"), "A or B?", "the user's to-do list takes messages of your own rooms on the page only. Without --todo this one can go to research."),
    (("slack::channel::C1", "--todo", "choose"), "A or B?",
     "the user's to-do list takes messages of your own rooms on the page only. Without --todo this one can go to slack::channel::C1."),
    (("qa@harbor", "--todo", "choose"), "A or B?", "the user's to-do list takes messages of your own rooms on the page only. Without --todo this one can go to qa@harbor."),
])
async def test_what_is_refused_is_not_sent(talk, turn, argv, words, why):  # noqa: F811
    engine, owner, _ = talk
    async with turn(PERSON) as vibe:  # noqa: F811
        assert await vibe("send", *argv, words=words) == f"Not sent: {why}"
        assert not said(owner, PERSON)
    with engine.connect() as conn:
        assert not message_todos.open_in(conn, [PERSON])
        assert not conn.exec_driver_sql("SELECT 1 FROM agent_runs WHERE prompt='A or B?'").first()


async def test_what_is_no_to_do_is_neither_struck_nor_changed(talk, turn):  # noqa: F811
    engine, owner, _ = talk
    async with turn(PERSON) as vibe:  # noqa: F811
        await vibe("send", "main", words="Only news.")
        [row] = said(owner, PERSON)
        for ref in (f"main/{row['number']}", f"main/{row['number']}-1", "main/999999", "research/3"):
            assert await vibe("send", "--done", ref, words="Settled.") == f"Not struck: {ref} is no to-do. `vibe topic` shows the open ones."
            assert await vibe("send", "--edit", ref, "--todo", "better") == f"Not changed: {ref} is no to-do. `vibe topic` shows the open ones."
        assert "say which to-do" in await vibe("send", "--done", "main", words="Settled.")
        assert await vibe("send", "--done", f"main/{row['number']}", "--todo", "x", words="Settled.") == (
            "Not struck: give the to-do alone, as in vibe send --done product/50414.")
        assert "Nothing was done" in await vibe("send", "--react", "👍", f"main/{row['number']}", "--urgent")


async def _one(talk, here, turn, *flags):  # noqa: F811
    engine, owner, _ = talk
    async with turn(here) as vibe:  # noqa: F811
        await vibe("send", address(here), "--todo", "choose A or B", *flags, words="A or B?\n\n---\n[A] | [B]")
    row = said(owner, here)[-1]
    return row, f"{address(here)}/{row['number']}"


async def test_that_he_struck_it_wakes_the_partner_and_the_rest_waits_for_his_words(talk, here, turn, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    since = len(wakes)
    change(owner, here, row, n=0, waits=False)
    clock(3)
    change(owner, here, row, n=0, waits=True)  # He thinks better of it.
    clock(20)
    assert await teller() is None and len(wakes) == since
    change(owner, here, row, n=0, hurry="urgent")
    change(owner, here, row, waits=True)  # The whole message, his own.
    clock(600)
    assert await teller() is None and len(wakes) == since  # Nobody is woken, and nobody waits for it.
    _say(owner, here, "Something else", "else")
    told = await lines(engine, wakes[-1])
    assert told == [f"The user marked the to-do {ref} as urgent.",
                    f"The user put your message {ref} on their to-do list, as {ref}-1. Settled: `vibe send --done {ref}-1`, why on stdin. "
                    f"A clearer line: `vibe send --edit {ref}-1 --todo '...'`."]
    assert end(engine, await begin(engine, wakes[-1], "turn_reads"))
    change(owner, here, row, n=1, waits=False)
    change(owner, here, row, n=0, waits=False)
    clock(6)
    await teller()
    assert len(wakes) == since + 2 and await lines(engine, wakes[-1]) == [f'The user struck your to-do {ref}: "choose A or B".']
    assert end(engine, await begin(engine, wakes[-1], "turn_struck"))
    change(owner, here, row, n=0, waits=True)
    clock(6)
    await teller()
    assert await lines(engine, wakes[-1]) == [f"The user put your to-do {ref} back on their list (urgent)."]


async def test_words_he_chose_are_named_and_get_a_clearer_line(talk, here, turn, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    async with turn(here) as vibe:  # noqa: F811
        await vibe("send", address(here), words="I need two things: the form from the bank, and a date.")
    row = said(owner, here)[-1]
    ref = f"{address(here)}/{row['number']}"
    change(owner, here, row, waits=True, words={"text": "the form from the bank", "nth": 0})
    change(owner, here, row, n=1, hurry="later")
    _say(owner, here, "Well", "well")
    [told] = await lines(engine, wakes[-1])
    assert told.startswith(f'The user put "the form from the bank" in your message {ref} on their to-do list, as {ref}-1 (no rush). Settled: ')
    async with turn(here) as vibe:  # noqa: F811
        assert await vibe("send", "--edit", f"{ref}-1", "--todo", "ask the bank for the form") == (
            f'{ref}-1 now reads "ask the bank for the form". The message is as it was.')
        assert f"  to-do {ref}-1, the user's own, no rush: \"ask the bank for the form\"" in (await vibe("topic")).splitlines()
        assert said(owner, here)[-1]["text"] == row["text"]
        assert await vibe("send", "--done", f"{ref}-1", words="It is here.") == f'Struck: {ref}-1, "ask the bank for the form".'
    # What the partner did itself nobody tells it.
    clock(600)
    since = len(wakes)
    _say(owner, here, "And now?", "now")
    assert await teller() is None and len(wakes) == since + 1 and await lines(engine, wakes[-1]) == []


@pytest.mark.parametrize('cold_topic', [True, False])
async def test_cold_partner_delivery_does_not_reopen_a_topic_todo(talk, turn, cold_topic):  # noqa: F811
    from pathlib import Path
    from tests.test_archive_reads import freeze

    engine, owner, wakes = talk
    room = create(owner, 'main')
    row, _ = await _one(talk, room, turn)
    _say(owner, room, 'Maybe A', 'part', {'message_id': row['id'], 'text': 'A or B'})
    await lines(engine, wakes[-1])
    before = todo(engine, row)
    assert before['state'] == 'answered'
    path = Path(engine.url.database)
    if cold_topic:
        freeze(path, room)
    cold = freeze(path, PERSON, kinds=('message_deliveries',))
    assert todo(engine, row) == before
    with engine.connect() as conn:
        assert message_todos.listed(conn, None)['todos'][0]['answered_at'] == before['answered_at']
        cold.unlink()
        data = message_todos.listed(conn, None)
        assert data['archive_unavailable']['affected_session_ids'] == [room]


async def test_every_input_that_answers_it_names_it_until_it_is_struck(talk, here, turn):  # noqa: F811
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    line = ANSWERS.format(ref, ref)
    _say(owner, here, "Something else", "else")
    assert await lines(engine, wakes[-1]) == []
    _say(owner, here, "Maybe A", "part", {"message_id": row["id"], "text": "A or B"})
    [told] = await lines(engine, wakes[-1])
    assert told.startswith(line) and todo(engine, row)["state"] == "answered"
    _say(owner, here, "Let me think", "think", {"message_id": row["id"], "text": None})
    [told] = await lines(engine, wakes[-1])
    assert told.startswith(line) and todo(engine, row)["state"] == "answered"
    async with turn(here) as vibe:  # noqa: F811
        assert re.search(rf'  to-do {re.escape(ref)}, answered \d\d:\d\d: "choose A or B"', await vibe("topic"))
    # As the page sends it. Its buttons still count below newer words, which is what he comes back for from the list.
    pressed = owner("POST", f"/api/sessions/{here}/messages", payload={"text": "A", "metadata": {"quick_reply_for": row["id"]}})
    assert pressed.status_code in (200, 202), pressed.text
    [told] = await lines(engine, wakes[-1])
    assert told.startswith(line)  # That he was undecided first does not leave the answer that counts without it.
    async with turn(here) as vibe:  # noqa: F811
        await vibe("send", "--done", ref, words="A it is.")
    _say(owner, here, "Good", "good", {"message_id": row["id"], "text": None})
    assert await lines(engine, wakes[-1]) == []


async def test_a_fault_in_it_keeps_nobodys_words_back(talk, turn, monkeypatch):  # noqa: F811
    engine, owner, wakes = talk
    row, _ = await _one(talk, PERSON, turn)

    def broken(*_):
        raise RuntimeError("broken")

    monkeypatch.setattr(message_todos, "answered_in", broken)
    _say(owner, PERSON, "A", "a", {"message_id": row["id"], "text": None})
    assert await lines(engine, wakes[-1]) == []


async def test_an_earlier_version_passes_its_entries_by(talk, turn, clock):  # noqa: F811
    engine, owner, _ = talk
    from storage import message_reactions

    row, _ = await _one(talk, PERSON, turn)
    assert owner("PUT", f"/api/sessions/{PERSON}/messages/{row['id']}/reaction", payload={"emoji": "👍"}).status_code == 200
    assert owner("PUT", f"/api/sessions/{PERSON}/messages/{row['id']}/reaction", payload={"emoji": None}).status_code == 200
    change(owner, PERSON, row, n=0, waits=False)
    assert owner("PUT", f"/api/sessions/{PERSON}/messages/{row['id']}/reaction", payload={"emoji": "👍"}).status_code == 200
    with engine.connect() as conn:
        assert [each[2] for each in message_reactions.owed(conn)] == ["owner"]
        assert [each[2] for each in todo_telling.owed(conn)] == ["todo:0"]
        # What stands under "reaction:" it reads as people and their emojis, also for the ones at hand in the menu.
        assert not conn.exec_driver_sql("SELECT 1 FROM runtime_records WHERE id LIKE 'reaction:%' AND record_type LIKE 'todo%'").first()
    assert owner("PUT", f"/api/sessions/{PERSON}/messages/{row['id']}/reaction", payload={"emoji": None}).status_code == 200
    with engine.connect() as conn:
        assert [each[2] for each in todo_telling.owed(conn)] == ["todo:0"] and not list(message_reactions.owed(conn))
        assert reactions.next_due(conn) == pytest.approx(5.0) and message_deliveries.active_turn(conn, PERSON) is None


async def test_a_change_from_a_worker_wakes_the_waiter(monkeypatch):
    """The route of the list runs in a thread. Set from there, an event of the loop wakes nobody until something else does."""
    from threading import Thread

    from vibe.reaction_teller import ReactionTeller

    teller_, looks = ReactionTeller(lambda: None), []
    looked = asyncio.Event()

    async def tell():
        looks.append(1)
        looked.set()

    monkeypatch.setattr(teller_, "tell", tell)
    teller_.wake()  # Before it has begun there is nobody to wake, and it looks by itself.
    await teller_.start()
    await asyncio.wait_for(looked.wait(), 5)
    await asyncio.sleep(0)
    looked.clear()
    loop, handed = asyncio.get_running_loop(), []
    really = loop.call_soon_threadsafe
    monkeypatch.setattr(loop, "call_soon_threadsafe", lambda what, *args, **kw: (handed.append(what), really(what, *args, **kw))[1])
    # Whether a sleeping loop wakes by luck, for a timer of somebody else, says nothing. That it was asked to does.
    worker = Thread(target=teller_.wake)
    worker.start()
    worker.join()
    assert handed == [teller_._changed.set]
    try:
        await asyncio.wait_for(looked.wait(), 5)
    finally:
        await teller_.stop()
    assert len(looks) == 2


async def test_struck_in_the_very_turn_that_has_read_of_it(talk, here, turn, clock, teller):  # noqa: F811
    """The line has gone out with his words, and these are read: nothing above them can be changed, and nothing has to be."""
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    change(owner, here, row, n=0, hurry="urgent")
    async with turn(here) as vibe:  # noqa: F811
        assert await lines(engine, wakes[-1]) == [f"The user marked the to-do {ref} as urgent."]
        assert await vibe("send", "--done", ref, words="Settled.") == f'Struck: {ref}, "choose A or B".'
    clock(600)
    since = len(wakes)
    assert await teller() is None and len(wakes) == since


async def test_an_emoji_and_a_strike_are_told_in_an_input_each(talk, here, turn, clock, teller):  # noqa: F811
    """An earlier version that takes the emoji back while the input waits knows nothing of the other half."""
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    since = len(wakes)
    assert owner("PUT", f"/api/sessions/{here}/messages/{row['id']}/reaction", payload={"emoji": "👍"}).status_code == 200
    change(owner, here, row, n=0, waits=False)
    clock(6)
    await teller()
    told = [await lines(engine, wake) for wake in wakes[since:]]
    assert sorted(len(each) for each in told) == [1, 1] and [f'The user struck your to-do {ref}: "choose A or B".'] in told


async def test_what_another_person_undoes_leaves_its_neighbour_to_who_did_it(talk, turn, clock, teller):  # noqa: F811
    """Two strikes of one person wait in one input. Another one undoes the first: the second is still told, in the name and with the rights of who did it."""
    from core import todos
    from storage.background import run_update_event_transaction
    from storage.rooms import place

    engine, owner, wakes = talk
    first, _ = await _one(talk, PERSON, turn)
    second, ref = await _one(talk, PERSON, turn)
    for row in (first, second):
        change(owner, PERSON, row, n=0, waits=False)
    clock(6)
    await teller()
    assert len(await lines(engine, wakes[-1])) == 2
    with run_update_event_transaction(engine) as conn:
        before = todos.state(message_todos.of(conn, first["id"], 0), 0)
        mine = todo_telling.held(conn, second["id"], "todo:0")["speaker"]
        assert message_todos.put(conn, PERSON, first["id"], 0, by="remote:mara")
        todos.changed(conn, place(conn, PERSON), PERSON, first["id"], 0, before, "remote:mara", {**mine, "author_id": "mara"})
        [(*_, left)] = todo_telling.owed(conn)
        assert left["owed"]["speaker"] == mine and mine["author_id"] != "mara"
    clock(12)
    await teller()
    assert await lines(engine, wakes[-1]) == [f'The user struck your to-do {ref}: "choose A or B".']


async def test_a_session_that_has_no_chat_of_the_web_strikes_nothing(talk, turn, monkeypatch):  # noqa: F811
    engine, owner, _ = talk
    row, ref = await _one(talk, PERSON, turn)
    async with turn(PERSON) as vibe:  # noqa: F811
        with monkeypatch.context() as other:
            other.setattr("storage.turn_speech.in_web_chat", lambda *_: False)
            assert (await vibe("send", "--done", ref, words="Settled.")).startswith("Not struck: ")
    assert todo(engine, row)["state"] == "waits"


@pytest.mark.parametrize("told_first", [False, True])
async def test_put_back_and_made_urgent_in_one_go_still_wakes(talk, here, turn, clock, teller, told_first):  # noqa: F811
    """It believes that its to-do was struck. How much of a hurry it has now does not make that wait for his next words."""
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    change(owner, here, row, n=0, waits=False)
    clock(6)
    await teller()
    assert end(engine, await begin(engine, wakes[-1], "turn_struck"))
    change(owner, here, row, n=0, waits=True)
    if told_first:  # As an input of its own, and nobody has begun with it.
        clock(6)
        await teller()
    since = len(wakes)
    change(owner, here, row, n=0, hurry="urgent")
    clock(12)
    await teller()
    assert len(wakes) == since + 1 and await lines(engine, wakes[-1]) == [f"The user put your to-do {ref} back on their list (urgent)."]


async def test_once_it_has_read_that_it_stands_again_a_hurry_wakes_nobody(talk, here, turn, clock, teller):  # noqa: F811
    """It has read so above his words, and the teller has not looked since: what it believes is what it has read."""
    engine, owner, wakes = talk
    row, ref = await _one(talk, here, turn)
    change(owner, here, row, n=0, waits=False)
    clock(6)
    await teller()
    assert end(engine, await begin(engine, wakes[-1], "turn_struck"))
    change(owner, here, row, n=0, waits=True)
    _say(owner, here, "By the way", "way")
    assert await lines(engine, wakes[-1]) == [f"The user put your to-do {ref} back on their list."]
    assert end(engine, await begin(engine, wakes[-1], "turn_way"))
    since = len(wakes)
    change(owner, here, row, n=0, hurry="urgent")
    clock(600)
    assert await teller() is None and len(wakes) == since
    _say(owner, here, "And this", "this")
    assert await lines(engine, wakes[-1]) == [f"The user marked the to-do {ref} as urgent."]


@pytest.mark.parametrize("beside", [False, True])
async def test_struck_before_it_reads_that_it_stands_again(talk, here, turn, clock, teller, beside):  # noqa: F811
    """The notice waits as an input of its own while it is at work. Read after its own strike it would send it back to what is
    settled. What stands there beside another notice stays, for that one has to be told."""
    engine, owner, wakes = talk
    (row, ref), (other, _) = await _one(talk, here, turn), await _one(talk, here, turn)
    change(owner, here, row, n=0, waits=False)
    clock(6)
    await teller()
    assert end(engine, await begin(engine, wakes[-1], "turn_struck"))
    async with turn(here) as vibe:  # noqa: F811
        change(owner, here, row, n=0, waits=True)
        if beside:
            change(owner, here, other, n=0, waits=False)
        since = len(wakes)
        clock(12)
        await teller()
        assert len(wakes) == since + 1
        assert (await vibe("send", "--done", ref, words="It was settled.")).startswith("Struck: ")
        with engine.connect() as conn:
            assert message_deliveries.words_of_his(conn, wakes[-1]["id"]) == ("waits" if beside else "back")


async def test_what_a_partner_does_there_reaches_the_page(talk, here, turn, published, monkeypatch):  # noqa: F811
    """It does so in the service, and browsers listen to the page's process: without the bus he would see it after a reload."""
    monkeypatch.setattr("core.inbox_events._CONTROLLER_PROCESS", True)
    engine, owner, _ = talk

    def told():
        events = [data for name, data in published if name == "todos.changed"]
        published.clear()
        return events

    async with turn(here) as vibe:  # noqa: F811
        published.clear()
        await vibe("send", address(here), "--todo", "choose A or B", words="A or B?")
        assert told() == [{"session_id": here}]
        ref = f"{address(here)}/{said(owner, here)[-1]['number']}"
        await vibe("send", "--edit", ref, "--todo", "choose A or B by noon")
        assert told() == [{"session_id": here}]
        await vibe("send", "--done", ref, words="You took A.")
        assert told() == [{"session_id": here}]
        await vibe("send", "--done", ref, words="Again.")
        assert told() == []


@pytest.mark.parametrize("role", ["member", "viewer"])
async def test_a_turn_of_a_member_strikes_and_words_anew_as_it_puts_in(talk, turn, monkeypatch, role):  # noqa: F811
    engine, owner, _ = talk
    row, ref = await _one(talk, PERSON, turn)
    async with turn(PERSON) as vibe:  # noqa: F811
        _pair_instance()
        for key, value in CallerContext(session_id=PERSON, is_remote=True, resource_user_context={
                **_snapshot(role), "vibe_instance_access_source": "email"}).to_env().items():
            monkeypatch.setenv(key, value)
        changed = await vibe("send", "--edit", ref, "--todo", "choose A or B by noon")
        struck = await vibe("send", "--done", ref, words="You took A.")
    if role == "member":
        assert changed.startswith(f"{ref} now reads ") and struck.startswith("Struck: ") and todo(engine, row)["state"] == "struck"
    else:
        why = "this Turn runs for somebody who is neither the owner nor a Member of this Avibe."
        assert (changed, struck, todo(engine, row)["state"]) == (f"Not changed: {why}", f"Not struck: {why}", "waits")


def test_a_fault_of_the_waits_costs_no_strike(talk, monkeypatch):  # noqa: F811
    from storage import matters, message_reactions, message_todos

    def broken(*_, **__):
        raise RuntimeError('a fault of ours')

    monkeypatch.setattr(matters, 'let_go', broken)
    with talk[0].begin() as conn:
        message_todos.put(conn, PERSON, 'msg', 0, by=message_reactions.AGENT, line='choose')
        assert message_todos.strike(conn, 'msg', 0, by=message_reactions.AGENT)


async def test_a_word_whose_number_once_failed_gets_the_partners_with_its_mark(talk, here, turn):  # noqa: F811
    engine, owner, _ = talk
    row, _ = await _one(talk, here, turn)
    sender = "SELECT sender_session_id FROM agent_messages WHERE room_message_id=?"
    with engine.begin() as conn:
        before = conn.exec_driver_sql(sender, (row["id"],)).scalar_one()
        conn.exec_driver_sql("DELETE FROM agent_messages WHERE room_message_id=?", (row["id"],))
    change(owner, here, row, waits=True)
    with engine.connect() as conn:
        assert conn.exec_driver_sql(sender, (row["id"],)).scalar_one() == before == PERSON
