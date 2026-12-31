"""Emojis on a message: who may put them, who sees them, and what the partner hears of the person's."""
import asyncio
import sqlite3
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from core import reactions
from core.reaction_emojis import AT_HAND, known
from core.session_turns import DeliveryRequest
from storage import message_deliveries as store, message_reactions, messages_service
from storage.agent_session_rows import reserve_write_lock
from storage.background_turn_runs import run_update_event_transaction
from storage.rooms import Place
from tests.test_partner_topic_talk import accept, accept_with_topic_steer, create, end, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _read, _say, _spoken
from tests.test_room_revisions import _call
from tests.test_rooms import PERSON, here, page, shown, waiting  # noqa: F401
from tests.test_session_delivery_fsm import _activate, _context, _fsm_schema_template, managers  # noqa: F401
from tests.test_topic_commands import vibe  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401
from tests.two_rooms import begin, step


@pytest.fixture
def clock(monkeypatch):
    """``clock(6)``: six seconds later."""
    now = [datetime(2026, 12, 26, 13, 0, tzinfo=timezone.utc)]

    def later(seconds):
        now[0] += timedelta(seconds=seconds)
    monkeypatch.setattr(reactions, "_now", lambda: now[0])
    return later


@pytest.fixture
def teller(talk):  # noqa: F811
    from vibe.reaction_teller import ReactionTeller

    engine, *_ = talk
    return lambda: ReactionTeller(lambda: engine).tell()


def _react(who, room, message_id, emoji):
    return who("PUT", f"/api/sessions/{room}/messages/{message_id}/reaction", payload={"emoji": emoji})


def _on(who, room, message_id):
    return next(row for row in page(who, room)["messages"] if row["id"] == message_id).get("reactions", [])


async def test_his_reaction_stands_at_once_and_is_told_after_five_seconds_as_one_line(talk, here, published, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    before, number = shown(owner, here), len(wakes)
    response = _react(owner, here, said["id"], "👍")
    assert response.status_code == 200 and response.get_json()["reactions"] == [{"emoji": "👍", "by": "user", "mine": True}]
    assert _on(owner, here, said["id"]) == [{"emoji": "👍", "by": "user", "mine": True}]
    clock(4.9)
    assert 0 < await teller() < 0.2 and len(wakes) == number
    clock(0.2)
    assert await teller() is None and len(wakes) == number + 1
    # The partner reads it like a word of his. No page shows it as one, not while it waits and not later.
    line = f'The user put 👍 on your message {said["number"]}: "The page is green.…"'
    assert waiting(owner, here) == [] and (await asyncio.to_thread(_read, engine, wakes[-1:]))[-1] == line
    assert wakes[-1]["priority"] == "p1"
    start(engine, wakes[-1:], "turn_hears")
    lines = await asyncio.to_thread(_read, engine, wakes[-1:], "turn_hears")
    with run_update_event_transaction(engine) as conn:
        assert accept(conn, "turn_hears")
    assert lines[0].startswith("[Topic main" if here == PERSON else f"[Topic {here}") and lines[-1] == line
    assert shown(owner, here) == before
    assert await teller() is None and len(wakes) == number + 1


@pytest.mark.parametrize("then, line", [
    (None, None),
    ("❤️", 'The user put ❤️ on your message {n}: "The page is green.…"'),
])
async def test_what_he_changes_within_the_seconds_is_heard_as_it_is_at_the_end(talk, here, clock, teller, then, line):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    number = len(wakes)
    _react(owner, here, said["id"], "👍")
    clock(3)
    _react(owner, here, said["id"], then)
    clock(3)
    await teller()
    assert len(wakes) == number  # The seconds begin anew with every change.
    clock(3)
    await teller()
    assert [(await asyncio.to_thread(_read, engine, [each]))[-1] for each in wakes[number:]] == ([line.format(n=said["number"])] if line else [])


async def test_taken_back_while_it_still_waits_the_partner_never_hears_of_it(talk, here, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    _react(owner, here, said["id"], "👍")
    clock(6)
    await teller()
    told = wakes[-1]
    _react(owner, here, said["id"], None)
    clock(6)
    await teller()
    with engine.connect() as conn:
        assert store.get_delivery(conn, told["id"])["state"] == "retired"
        assert message_reactions.held(conn, said["id"], message_reactions.OWNER) == {}
    assert wakes[-1]["id"] == told["id"] and _on(owner, here, said["id"]) == []


async def test_taken_back_after_the_partner_heard_it_says_so(talk, here, clock, teller):  # noqa: F811
    """He may have put ✅ on a question. The partner must not go on believing it."""
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    _react(owner, here, said["id"], "✅")
    clock(6)
    await teller()
    turn = await begin(engine, wakes[-1], "turn_heard")
    assert end(engine, turn)
    _react(owner, here, said["id"], None)
    clock(6)
    await teller()
    assert (await asyncio.to_thread(_read, engine, wakes[-1:]))[-1] == (
        f'The user took ✅ back from your message {said["number"]}: "The page is green.…"')


@pytest.mark.parametrize("again, line", [
    ("✅", None),
    ("❤️", 'The user changed ✅ to ❤️ on your message {n}: "The page is green.…"'),
])
async def test_taking_back_that_still_waits_is_itself_taken_back_unheard(talk, here, clock, teller, again, line):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    _react(owner, here, said["id"], "✅")
    clock(6)
    await teller()
    assert end(engine, await begin(engine, wakes[-1], "turn_heard"))
    _react(owner, here, said["id"], None)
    clock(6)
    await teller()
    waits, number = wakes[-1], len(wakes)
    _react(owner, here, said["id"], again)
    clock(6)
    await teller()
    with engine.connect() as conn:
        assert store.get_delivery(conn, waits["id"])["state"] == "retired"
    assert [(await asyncio.to_thread(_read, engine, [each]))[-1] for each in wakes[number:]] == ([line.format(n=said["number"])] if line else [])
    assert [each["emoji"] for each in _on(owner, here, said["id"])] == [again]


async def test_a_turn_that_read_only_an_emoji_owes_no_answer(talk, here, clock, teller):  # noqa: F811
    from core.message_dispatcher import turn_owes_direct_reply
    from modules.im import MessageContext

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    _react(owner, here, said["id"], "👍")
    clock(6)
    await teller()
    context = MessageContext(user_id="person", channel_id=wakes[-1]["session_id"], platform="avibe")
    turn = await begin(engine, wakes[-1], "turn_hears")
    assert not await turn_owes_direct_reply(context, engine, turn)
    assert end(engine, turn)
    _say(owner, here, "And now?", "words")
    assert await turn_owes_direct_reply(context, engine, await begin(engine, wakes[-1], "turn_words"))


async def test_an_ended_topic_takes_his_emoji_and_stays_ended_and_an_archived_project_takes_none(talk, clock, teller, vibe, tmp_path):  # noqa: F811
    from storage import projects_service

    engine, owner, wakes = talk
    with engine.begin() as conn:
        project = projects_service.create_project(conn, str(tmp_path), display_name="Tea")
    room = owner("POST", "/api/sessions", payload={"partner": "main", "project_id": project["id"]}).get_json()["id"]
    said = await _spoken(engine, owner, wakes, room)
    his = next(row for row in page(owner, room)["messages"] if row["author"] == "user")
    assert owner("DELETE", f"/api/sessions/{room}").status_code == 200
    assert _react(owner, room, said["id"], "✅").status_code == 200
    clock(6)
    await teller()
    assert (await asyncio.to_thread(_read, engine, wakes[-1:]))[-1].startswith("The user put ✅ on your message")
    assert owner("GET", f"/api/sessions/{room}").get_json()["status"] == "archived"
    turn = await begin(engine, wakes[-1], "turn_after")
    refused = await vibe("send", "--react", "👍", f"{room}/{his['number']}")
    assert refused.startswith(f"No emoji put there: {room} was ended by the user on ") and f"`vibe topic restore {room}`" in refused
    assert end(engine, turn)
    with engine.begin() as conn:
        projects_service.archive_project(conn, project["id"])
    assert _react(owner, room, said["id"], None).status_code == 403
    assert [each["emoji"] for each in _on(owner, room, said["id"])] == ["✅"] and _on(owner, room, his["id"]) == []


@pytest.mark.parametrize("told", [False, True])
async def test_an_emoji_is_not_a_word_below_the_partners_latest_one(talk, here, clock, teller, vibe, told):  # noqa: F811
    engine, owner, wakes = talk
    older = await _spoken(engine, owner, wakes, here, "An older word.")
    _say(owner, here, "And now?", "now")
    turn = await begin(engine, wakes[-1], "turn_now")
    _, word = await step(engine, turn, "latest", address=here, words="The latest word.")
    _react(owner, here, older["id"], "👍")
    if told:
        clock(6)
        await teller()
    ref = f"{'main' if here == PERSON else here}/{word.number}"
    assert (await vibe("send", "--edit", ref, words="A better one.")).startswith(f"Changed {ref}.")
    _say(owner, here, "Wait.", "wait")
    assert "the user has written below it" in await vibe("send", "--edit", ref, words="Too late.")


@pytest.mark.parametrize("what", ["emoji", "word"])
async def test_an_emoji_does_not_make_the_work_for_another_session_private(talk, clock, teller, what):  # noqa: F811
    from storage.session_delegations import turn_took_person_input

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, PERSON)
    if what == "word":
        _say(owner, PERSON, "A word", "word")
    else:
        _react(owner, PERSON, said["id"], "👍")
        clock(6)
        await teller()
    turn = await begin(engine, wakes[-1], "turn_works")
    with engine.connect() as conn:
        assert turn_took_person_input(conn, turn) is turn_took_person_input(conn, turn, own=True) is (what == "word")


async def test_a_card_stands_where_he_spoke_not_where_he_put_an_emoji(talk, clock, teller):  # noqa: F811
    from storage.rooms import card_topic_unnamed
    from vibe.authorization import instance_owner_context

    engine, owner, wakes = talk
    spoke, elsewhere = create(owner, "main"), create(owner, "main")
    said = await _spoken(engine, owner, wakes, elsewhere)
    _say(owner, spoke, "Please publish it.", "publish")
    word = wakes[-1]
    _react(owner, elsewhere, said["id"], "👍")
    clock(6)
    await teller()
    turn = accept_with_topic_steer(engine, word, wakes[-1])
    with engine.connect() as conn:
        assert card_topic_unnamed(conn, instance_owner_context(), PERSON) == spoke
    assert end(engine, turn)
    _react(owner, elsewhere, said["id"], "✅")
    clock(6)
    await teller()
    await begin(engine, wakes[-1], "turn_yes")
    with engine.connect() as conn:  # He said nothing else: the ✅ is what the partner acts on.
        assert card_topic_unnamed(conn, instance_owner_context(), PERSON) == elsewhere


@pytest.mark.parametrize("waits", ["emojis", "emojis first in line", "a word", "only an emoji"])
def test_his_message_behind_an_emoji_can_be_sent_now(managers, waits):  # noqa: F811
    """No page shows that the emoji waits, so his message is the first one there."""
    manager, _, engine, *_ = managers
    asyncio.run(_activate(manager, text="at work"))

    def words(text):
        return asyncio.run(manager.deliver(DeliveryRequest(session_id="ses_fsm", priority="p3", content=text), context=_context())).delivery_id

    if waits == "a word":
        words("an earlier word")
    else:
        for emoji in ("👍", "🎉"):
            with engine.begin() as conn:
                reserve_write_lock(conn)
                row = reactions._admit(conn, Place("ses_fsm", "ses_fsm"), "ses_fsm", f'The user put {emoji} on your message: "x".',
                                       {"scope_id": None, "author_id": "person", "metadata": {}, "steer": False})
                assert store.cas_delivery(conn, row["id"], expected_version=row["version"], expected_states=("reserved",),
                                          values={"state": "queued", "priority": "p1" if waits == "emojis first in line" else "p3"})
    mine = words("my message") if waits != "only an emoji" else "msg_gone"
    with engine.connect() as conn:
        assert [row["text"] for row in store.list_queued(conn, "ses_fsm", include_steering=True)][-1:] == (["my message"] if mine != "msg_gone" else [])
    result = asyncio.run(asyncio.wait_for(manager.send_now("ses_fsm", expected_delivery_id=mine), 20))
    assert (result.get("code") == "stale_head") is (not waits.startswith("emojis")), result
    with engine.connect() as conn:
        waiting_now = [row["text"] for row in store.list_queued(conn, "ses_fsm")]
        assert sum(text.startswith("The user put") for text in waiting_now) == (0 if waits == "a word" else 2)


def test_the_service_goes_on_while_send_now_waits_for_the_database(managers):  # noqa: F811
    manager, _, engine, *_ = managers
    asyncio.run(_activate(manager, text="at work"))
    mine = [asyncio.run(manager.deliver(DeliveryRequest(session_id="ses_fsm", priority="p3", content=text), context=_context())).delivery_id
            for text in ("an earlier word", "my message")][1]

    async def press():
        other = sqlite3.connect(engine.url.database, isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        pressed = asyncio.create_task(manager.send_now("ses_fsm", expected_delivery_id=mine))
        for _ in range(20):
            await asyncio.sleep(0.01)
        assert not pressed.done()  # It waits, and this went on beside it.
        other.execute("ROLLBACK")
        other.close()
        return await asyncio.wait_for(pressed, 20)

    began = time.monotonic()
    assert asyncio.run(press())["code"] == "stale_head"
    assert time.monotonic() - began < 4


async def test_every_change_is_counted_so_that_an_older_answer_is_told_apart(talk, here, vibe, published, clock, teller):  # noqa: F811
    from vibe import ui_server
    from vibe.authorization import instance_owner_context

    engine, owner, wakes = talk
    turn, his = await _asked(engine, owner, wakes, here)
    _, word = await step(engine, turn, "say", address=here, words="It is.")

    def counts():
        return [row.get("reactions_count") for row in page(owner, here)["messages"] if row["id"] in (his["id"], word.message_id)]

    assert counts() == [None, None]
    assert [_react(owner, here, word.message_id, emoji).get_json()["reactions_count"] for emoji in ("👍", "👍", None)] == [1, 1, 2]
    # Taken back before anybody heard of it, and still the later one of the two.
    assert counts() == [None, 2] and _on(owner, here, word.message_id) == []
    row = next(row for row in page(owner, here)["messages"] if row["id"] == word.message_id)
    live = ui_server._workbench_event_payload_for_context(
        instance_owner_context(), "message.updated", json.dumps({"type": "message.updated", "data": row}))
    assert json.loads(live)["data"]["reactions_count"] == 2
    published.clear()
    await vibe("send", "--react", "👍", f"{'main' if here == PERSON else here}/{his['number']}")
    assert counts() == [1, 2] and [data["reactions_count"] for _, data in published] == [1]
    clock(6)
    assert await teller() is None


async def test_a_request_that_names_no_emoji_takes_none_back(talk):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, PERSON)
    _react(owner, PERSON, said["id"], "👍")
    for payload in ({}, {"revision": 1}, ["👍"]):
        assert owner("PUT", f"/api/sessions/{PERSON}/messages/{said['id']}/reaction", payload=payload).status_code == 400
    assert [each["emoji"] for each in _on(owner, PERSON, said["id"])] == ["👍"]


async def test_exchanged_after_the_partner_heard_it_names_both(talk, here, clock, teller):  # noqa: F811
    """Three times, each heard. Two lines "put" would read as if both stood there."""
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    heard = []
    for n, emoji in enumerate(("🎉", "❤️", "👍", None)):
        _react(owner, here, said["id"], emoji)
        clock(7)
        await teller()
        heard.append((await asyncio.to_thread(_read, engine, wakes[-1:]))[-1].partition(" your message ")[0])
        assert end(engine, await begin(engine, wakes[-1], f"turn_heard_{n}"))
    assert heard == ["The user put 🎉 on", "The user changed 🎉 to ❤️ on", "The user changed ❤️ to 👍 on", "The user took 👍 back from"]


async def test_an_emoji_is_never_put_on_words_he_has_not_seen(talk, here, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    _say(owner, here, "How far are you?", "ask")
    turn = await begin(engine, wakes[-1], "turn_said")
    _, word = await step(engine, turn, "say", address=here, words="Shall I send it on Monday?")
    number = next(row["number"] for row in page(owner, here)["messages"] if row["id"] == word.message_id)
    assert _call(engine, f"{'main' if here == PERSON else here}/{number}", "Shall I send it now?")["ok"]
    url = f"/api/sessions/{here}/messages/{word.message_id}/reaction"
    refused = owner("PUT", url, payload={"emoji": "✅", "revision": 1})
    assert (refused.status_code, refused.get_json()["code"]) == (409, "message_changed") and _on(owner, here, word.message_id) == []
    assert owner("PUT", url, payload={"emoji": "✅", "revision": 2}).status_code == 200
    # Taking his own back needs no words.
    assert owner("PUT", url, payload={"emoji": None, "revision": 1}).status_code == 200 and _on(owner, here, word.message_id) == []


async def test_a_restart_in_between_loses_nothing(talk, clock):  # noqa: F811
    from vibe.reaction_teller import ReactionTeller

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, PERSON)
    _react(owner, PERSON, said["id"], "👍")
    number = len(wakes)
    clock(60)
    after = ReactionTeller(lambda: engine)
    await after.start()
    for _ in range(100):
        await asyncio.sleep(0.02)
        if len(wakes) > number:
            break
    await after.stop()
    assert len(wakes) == number + 1


async def test_who_may_and_on_what(talk, here, management_http):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    other = create(owner, "main")
    assert _react(owner, other, said["id"], "👍").status_code == 404
    assert _react(owner, here, "missing", "👍").status_code == 404
    assert _react(owner, here, said["id"], "🇫🇷").status_code == 400
    viewer = management_http("viewer")
    assert _react(viewer, here, said["id"], "👍").status_code in (403, 404)
    assert _on(owner, here, said["id"]) == []


async def test_a_fresh_install_is_left_alone_until_its_database_is_there(tmp_path, monkeypatch):
    """Looked at before, this server would take the database for missing until it is started again."""
    from storage.db import dispose_cached_sqlite_engines
    from vibe import ui_server

    path = tmp_path / "state" / "vibe.sqlite"
    path.parent.mkdir()
    monkeypatch.setattr("config.paths.get_sqlite_state_path", lambda: path)
    dispose_cached_sqlite_engines(path)
    try:
        assert await ui_server._reaction_teller.tell() is None
        with sqlite3.connect(path) as made:  # The service makes it, in another process.
            made.execute("CREATE TABLE there (id)")
        with ui_server._projects_engine().connect() as conn:
            assert conn.exec_driver_sql("SELECT count(*) FROM there").scalar_one() == 0
    finally:
        dispose_cached_sqlite_engines(path)


def test_it_takes_the_same_role_as_writing_in_the_chat():
    from vibe.authorization import required_instance_role

    writing = required_instance_role("POST", "/api/sessions/ses_x/messages")
    assert required_instance_role("PUT", "/api/sessions/ses_x/messages/msg_1/reaction") == writing
    assert required_instance_role("GET", "/api/sessions/ses_x/messages") != writing


async def test_each_reader_sees_which_one_is_his(talk, clock):  # noqa: F811
    from storage.agent_session_rows import reserve_write_lock
    from storage.rooms import place
    from vibe import ui_server
    from vibe.authorization import AuthorizationContext, instance_owner_context

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, PERSON)
    at_home, on_his_phone = instance_owner_context(), AuthorizationContext(
        subject="cyh", instance_role="owner", instance_access_source="owner", is_remote=True)
    max_ = AuthorizationContext(subject="max", instance_role="owner", instance_access_source="organization_group", is_remote=True)
    # The owner is one person, on whichever device he taps.
    assert message_reactions.person(at_home) == message_reactions.person(on_his_phone) == message_reactions.person(None)
    with engine.begin() as conn:
        reserve_write_lock(conn)
        for context, emoji in ((max_, "🎉"), (on_his_phone, "🎉")):
            assert reactions.put(conn, place(conn, PERSON), PERSON, said["id"], message_reactions.person(context), emoji)
            clock(1)
        # One of each person: another one takes its place.
        assert reactions.put(conn, place(conn, PERSON), PERSON, said["id"], message_reactions.person(at_home), "❤️")
    with engine.connect() as conn:
        row = messages_service.get_message(conn, said["id"])
        for context, mine in ((max_, [True, False]), (at_home, [False, True]), (on_his_phone, [False, True])):
            rows = [{"id": said["id"]}]
            message_reactions.attach(conn, rows, context)
            assert [(each["emoji"], each.get("mine", False)) for each in rows[0]["reactions"]] == list(zip(["🎉", "❤️"], mine))
            assert not [key for each in rows[0]["reactions"] for key in each if key not in ("emoji", "by", "mine")]
    # The live row is written once and made for each reader.
    for context, mine in ((max_, [True, False]), (at_home, [False, True])):
        frame = json.loads(ui_server._workbench_event_payload_for_context(
            context, "message.updated", json.dumps({"type": "message.updated", "data": row})))
        assert [each.get("mine", False) for each in frame["data"]["reactions"]] == mine


async def _asked(engine, owner, wakes, room, words="Is it done?"):
    """He asked, and the partner is at work on it."""
    _say(owner, room, words, "asked")
    turn = await begin(engine, wakes[-1], "turn_reacts")
    return turn, next(row for row in page(owner, room)["messages"] if row["author"] == "user")


async def test_a_partner_puts_one_on_his_message_and_nothing_rings(talk, here, vibe, published):  # noqa: F811
    engine, owner, wakes = talk
    turn, his = await _asked(engine, owner, wakes, here)
    address = f"{'main' if here == PERSON else here}/{his['number']}"
    unread, rows, number = page(owner, here, "bootstrap")["unread_count"], shown(owner, here), len(wakes)
    published.clear()
    assert await vibe("send", "--react", "👍🏽", address) == f"👍 is on {address}. Nobody was notified."
    assert _on(owner, here, his["id"]) == [{"emoji": "👍", "by": "agent"}]
    assert [(event, data["id"]) for event, data in published] == [("message.updated", his["id"])]
    assert await vibe("send", "--react", "👍", address) == f"👍 is on {address} already."
    assert await vibe("send", "--react", "❤", address) == f"❤️ is on {address}. Nobody was notified."
    assert _on(owner, here, his["id"]) == [{"emoji": "❤️", "by": "agent"}]
    assert (page(owner, here, "bootstrap")["unread_count"], shown(owner, here), len(wakes)) == (unread, rows, number)


async def test_every_message_of_a_chat_has_emojis_of_its_own(talk, here, vibe, clock, teller):  # noqa: F811
    """His on two of the partner's, both still owed, and the partner's on two of his, all in one chat."""
    engine, owner, wakes = talk
    turn, his = await _asked(engine, owner, wakes, here)
    _, first = await step(engine, turn, "say", address=here, words="The page is green.")
    assert end(engine, turn)
    _say(owner, here, "And the build?", "more")
    turn = await begin(engine, wakes[-1], "turn_more")
    _, second = await step(engine, turn, "again", address=here, words="The build is green too.")
    more = [row for row in page(owner, here)["messages"] if row["author"] == "user"][-1]
    assert more["id"] != his["id"]
    room = "main" if here == PERSON else here
    for word, emoji in ((first, "👍"), (second, "🎉")):
        assert _react(owner, here, word.message_id, emoji).status_code == 200
    for row in (his, more):
        assert await vibe("send", "--react", "👍", f"{room}/{row['number']}") == f"👍 is on {room}/{row['number']}. Nobody was notified."
    clock(6)
    assert await teller() is None
    lines = await asyncio.to_thread(_read, engine, wakes[-1:])  # One input for both.
    assert [line for line in lines if line.startswith("The user put")] == [
        f'The user put 👍 on your message {first.number}: "The page is green."',
        f'The user put 🎉 on your message {second.number}: "The build is green too."']
    on = {row["id"]: [each["emoji"] for each in row.get("reactions", [])] for row in page(owner, here)["messages"]}
    assert (on[first.message_id], on[second.message_id], on[his["id"]], on[more["id"]]) == (["👍"], ["🎉"], ["👍"], ["👍"])


async def test_a_partner_is_told_why_not(talk, here, vibe):  # noqa: F811
    engine, owner, wakes = talk
    turn, his = await _asked(engine, owner, wakes, here)
    room = "main" if here == PERSON else here
    _, own = await step(engine, turn, "say", address=here, words="Nearly.")
    other = create(owner)  # A topic of another partner.
    for emoji, ref, reason in (
        ("👀", f"{room}/{his['number']}", "👀 says that you have seen it"),
        ("🇫🇷", f"{room}/{his['number']}", "Any single one will do, but no flag"),
        ("👍", f"{room}/{own.number}", f"{room}/{own.number} is not a message of the user"),
        ("👍", f"{room}/999999", "is not a message of the user"),
        ("👍", f"{other}/1", "is not a message of the user"),
        ("👍", room, "say which message"),
    ):
        said = await vibe("send", "--react", emoji, ref)
        assert said.startswith("No emoji put there: ") and reason in said, said
    assert end(engine, turn)
    assert "while a Turn of yours is running" in await vibe("send", "--react", "👍", f"{room}/{his['number']}")
    assert _on(owner, here, his["id"]) == []


@pytest.mark.parametrize("message", ["/msg_006639406cc668a8a9498a2", "/751"])
async def test_a_session_whose_messages_have_no_numbers_is_told_so(talk, vibe, monkeypatch, message):  # noqa: F811
    monkeypatch.setenv("AVIBE_SESSION_ID", "sesq7m2x9kf5d")
    assert await vibe("send", "--react", "👍", "sesq7m2x9kf5d" + message) == "No emoji put there: messages of this chat have no numbers yet."


async def test_words_he_put_an_emoji_on_are_not_changed_under_it(talk, here, vibe, clock):  # noqa: F811
    engine, owner, wakes = talk
    turn, his = await _asked(engine, owner, wakes, here)
    _, own = await step(engine, turn, "say", address=here, words="Shall I publish it on Monday?")
    _react(owner, here, own.message_id, "✅")
    ref = f"{'main' if here == PERSON else here}/{own.number}"
    said = await vibe("send", "--edit", ref, words="Shall I publish it today?")
    assert said == "Not changed: the user has put ✅ on it. Say it in a new message."


def test_the_set():
    assert all(known(emoji) == emoji for emoji in (*AT_HAND, "🧭", "🧑‍🚀", "❤️‍🔥", "🏁"))
    assert not any(known(emoji) for emoji in ("👀", "🇫🇷", "👍👍", "ok", "", None))
    assert known("👍🏿") == "👍" and known("❤") == "❤️" and known(" ✅ ") == "✅"


def test_the_partner_is_told_of_it_in_one_sentence():
    from core.speaking_texts import speaking_section

    section = speaking_section("product", topics=True)
    assert "`vibe send --react 👍 product/50433` puts an emoji on a message where a word would say no more; it notifies nobody. What came out differently than asked needs words." in section
    assert "--react" not in speaking_section("product")


@pytest.mark.parametrize("what,lost", [("👍", False), ("A word", True)])
async def test_a_turn_begun_by_an_emoji_owes_him_no_word(talk, clock, teller, what, lost):  # noqa: F811
    """The partner tells another Session, and closes in prose. Only where he had said something is that lost on him."""
    from core import closing_slip

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, PERSON)
    if lost:
        _say(owner, PERSON, what, "word")
    else:
        _react(owner, PERSON, said["id"], what)
        clock(6)
        await teller()
    turn = await begin(engine, wakes[-1], "turn_after")
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO agent_messages (sender_session_id, receiver_session_id, wished, reply_wanted, created_at, sender_turn_id) "
                             "VALUES (?, 'sesk8m4q2p7x', 'now', 0, '2026-12-27T00:00:00Z', ?)", (PERSON, turn))
        assert (closing_slip.bring_back(conn, PERSON, turn) is not None) is lost


@pytest.mark.parametrize("words,length,lost", [("See you tomorrow.", 40, False), ("See you tomorrow.", 500, True), ("Shall we take the red one?", 40, True)])
async def test_the_partners_emoji_on_his_words_is_an_answer(talk, here, vibe, words, length, lost):  # noqa: F811
    """In a topic too, where the partner has a copy of his message and the emoji stands on the one he sees. Behind it a short
    last text says no more; a long one, or a question of his, is another matter."""
    from core import closing_slip

    engine, owner, wakes = talk
    turn, his = await _asked(engine, owner, wakes, here, words)
    with engine.connect() as conn:
        assert closing_slip.lost(conn, turn, length)[0]
    ref = f"{'main' if here == PERSON else here}/{his['number']}"
    assert "👍" in await vibe("send", "--react", "👍", ref)
    with engine.connect() as conn:
        assert closing_slip.lost(conn, turn, length)[0] is lost
