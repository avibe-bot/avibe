"""``vibe topic end``: its partner asks whether a topic can end, and the user decides with a button that begins no Turn."""
import re
from types import SimpleNamespace

import pytest

from core.control_requests import new_request
from core.handlers.cli_requests import handle_control_request
from core.message_answers import revision
from storage import message_todos, messages_service, todo_telling
from storage.workbench_sessions_service import set_partner_topic_archived
from tests.test_inbox_perf import _capture_plans
from tests.test_partner_topic_talk import create, end, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _say
from tests.test_reactions import clock, teller  # noqa: F401
from tests.test_rooms import PERSON
from tests.test_topic_lifecycle_lines import broker_events  # noqa: F401
from tests.test_todos_partner import change, lines, said, todo, turn  # noqa: F401
from tests.test_topic_commands import vibe  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401
from tests.two_rooms import begin
from vibe import internal_client
from vibe.authorization import instance_owner_context

WHY = "Both drafts are merged."


@pytest.fixture
def topic(talk):  # noqa: F811
    return create(talk[1], "main")


def press(owner, topic, row, place, *, from_a_notice=False):
    options = row["content"]["quick_replies"]
    return owner("POST", f"/api/sessions/{topic}/messages", payload={
        "text": options[place], "metadata": {"quick_reply_for": row["id"]},
        **({"revision": revision(options), "operation_id": f"press{place}{row['number']}"} if from_a_notice else {})})


def listed(owner):
    return [row["id"] for row in owner("GET", "/api/topic-list").get_json()["root"]["rows"]]


async def ask(talk, topic, turn, why=WHY):  # noqa: F811
    _, owner, _ = talk
    async with turn(topic) as vibe:  # noqa: F811
        out = await vibe("topic", "end", topic, words=why)
    return out, said(owner, topic)[-1] if said(owner, topic) else None


async def test_cold_question_is_restored_in_its_topic_before_validation(talk, topic, turn):  # noqa: F811
    from pathlib import Path
    from tests.test_archive_reads import freeze

    engine, owner, wakes = talk
    _, row = await ask(talk, topic, turn)
    before = len(wakes)
    freeze(Path(engine.url.database), topic)
    answer = press(owner, topic, row, 0, from_a_notice=True)
    assert answer.status_code == 200 and answer.get_json()['answer']['outcome'] == 'accepted'
    assert len(wakes) == before and topic not in listed(owner)


@pytest.mark.parametrize("place", [0, 1], ids=["he ends it", "he goes on"])
async def test_he_decides_and_nobody_is_woken(talk, topic, turn, clock, teller, place):  # noqa: F811
    engine, owner, wakes = talk
    out, row = await ask(talk, topic, turn)
    assert re.fullmatch(rf"Asked the user whether {topic}.* can end, as {topic}/{row['number']}\. They decide\.", out)
    assert row["text"].endswith(WHY) and len(row["content"]["quick_replies"]) == 2
    on_the_list = todo(engine, row)
    assert (on_the_list["kind"], on_the_list["state"]) == ("ending", "waits")
    assert row["content"]["end_topic"] == {"why": WHY}  # What the page draws its card from, not from the words.
    _say(owner, topic, "One more thing", "more")  # Something newer below it does not make the question a stale one.
    assert end(engine, await begin(engine, wakes[-1], "turn_more"))
    since = len(wakes)
    answer = press(owner, topic, row, place, from_a_notice=place == 0)
    assert answer.status_code == 200 and answer.get_json()["answer"]["outcome"] == "accepted", answer.text
    assert press(owner, topic, row, 1 - place).status_code == 409
    card = next(each for each in said(owner, topic) if each["id"] == row["id"])["content"]
    assert card["end_topic"]["why"] == WHY and card["end_topic"]["ended"] is (place == 0) and card["end_topic"]["at"]
    assert card["quick_reply_chosen"] == card["quick_replies"][place]
    clock(600)
    assert await teller() is None and len(wakes) == since
    assert todo(engine, row)["state"] != "waits" and (topic in listed(owner)) is (place == 1)
    # Its partner reads it with his next words, where he goes on: of an ended topic that is the main chat.
    _say(owner, PERSON if place == 0 else topic, "Well then", "then")
    assert await lines(engine, wakes[-1]) == [
        f"The user ended the topic {topic}." if place == 0 else f"The user wants to go on with the topic {topic}."]


async def test_an_emoji_decides_nothing(talk, topic, turn):  # noqa: F811
    """Its two buttons do. Gone pale it would leave his list after three days, with nothing decided."""
    engine, owner, _ = talk
    _, row = await ask(talk, topic, turn)
    assert owner("PUT", f"/api/sessions/{topic}/messages/{row['id']}/reaction", payload={"emoji": "👍"}).status_code == 200
    assert todo(engine, row)["state"] == "waits"
    assert press(owner, topic, row, 1).status_code == 200


async def test_a_members_choice_answers_the_whole_mark_in_their_own_name(talk, topic, turn, management_http):  # noqa: F811
    _, owner, _ = talk
    _, row = await ask(talk, topic, turn)
    path = f"/api/sessions/{topic}/messages/{row['id']}/todo"
    assert owner("PUT", path, payload={"waits": True}).get_json()["todo"]["n"] == 1
    member = management_http("member")
    assert press(member, topic, row, 1).status_code == 200
    for client in (member, owner):
        data = client("GET", "/api/todos").get_json()
        mark, = data["todos"]
        decision, = data["struck_today"]
        assert mark["answered_at"] and mark["answered_by"] == decision["struck_by"]
        assert (mark["answered_by"]["kind"] == "me") is (client is member)


async def test_struck_off_his_list_it_means_that_he_goes_on(talk, topic, turn, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    _, row = await ask(talk, topic, turn)
    since = len(wakes)
    answer = owner("PUT", f"/api/sessions/{topic}/messages/{row['id']}/todo", payload={"n": 0, "waits": False})
    assert answer.status_code == 200, answer.text
    card = said(owner, topic)[-1]["content"]
    assert card["end_topic"]["ended"] is False and card["quick_reply_chosen"] == card["quick_replies"][1] and topic in listed(owner)
    clock(600)
    assert await teller() is None and len(wakes) == since and press(owner, topic, row, 0).status_code == 409
    _say(owner, topic, "Well then", "then")
    assert await lines(engine, wakes[-1]) == [f"The user wants to go on with the topic {topic}."]


async def test_what_keeps_it_from_asking(talk, topic, turn):  # noqa: F811
    engine, owner, _ = talk
    async with turn(topic) as vibe:  # noqa: F811
        for nothing in ("", " \n", "…"):
            assert await vibe("topic", "end", topic, words=nothing) == "Not asked: say in one sentence why, on standard input. The user reads it."
        assert (await vibe("topic", "end", "main", words=WHY)).startswith("Not asked: main is your main topic.")
        await vibe("send", topic, "--todo", "choose A or B", words="A or B?")
        row = said(owner, topic)[-1]
        ref = f"{topic}/{row['number']}"
        assert await vibe("topic", "end", topic, words=WHY) == f"Not asked: a to-do of it is not struck yet: {ref}."
        await vibe("send", "--done", ref, words="You took A.")
        assert (await vibe("topic", "archive", topic)) == (
            f"Not ended: only the user ends a topic. `vibe topic end {topic}` asks them, with one sentence on standard input.")
        assert topic in listed(owner) and said(owner, topic)[-1]["id"] == row["id"]
        assert (await vibe("topic", "end", topic, words=WHY)).startswith("Asked ")

@pytest.mark.parametrize("where", ["the older card", "the newer card", "the list"])
async def test_one_decision_settles_every_card_of_the_question(talk, topic, turn, clock, teller, published, where):  # noqa: F811
    from vibe.sse_broker import broker

    engine, owner, wakes = talk
    _, first = await ask(talk, topic, turn)
    change(owner, topic, first, n=0, hurry="urgent")  # Nobody needs to hear of a card that has given way.
    async with turn(PERSON) as vibe:  # noqa: F811
        await vibe("topic", "end", topic, words="The third one too.")
    second = said(owner, topic)[-1]
    with engine.connect() as conn:
        assert not todo_telling.held(conn, first["id"], "todo:0")
        assert [each["message_id"] for each in message_todos.open_in(conn, [topic])] == [second["id"]]
    shown = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(broker, "publish", lambda name, payload: shown.append(payload["id"]) if name == "message.updated" else None)
        if where == "the list":
            change(owner, topic, second, n=0, waits=False)
        else:
            assert press(owner, topic, first if where == "the older card" else second, 1).status_code == 200
    assert {first["id"], second["id"]} <= set(shown)
    cards = {row["id"]: row["content"] for row in said(owner, topic)}
    facts = [cards[row["id"]]["end_topic"] for row in (first, second)]
    assert [each["ended"] for each in facts] == [False, False] and facts[0]["at"] == facts[1]["at"]
    for row in (first, second):
        for place in (0, 1):
            late = press(owner, topic, row, place)
            assert (late.status_code, late.get_json()["answer"]["choice"]) == (409, row["content"]["quick_replies"][1])
        # A page that is behind cannot put it back, or make it urgent.
        for stale in ({"waits": True}, {"hurry": "later"}):
            answer = owner("PUT", f"/api/sessions/{topic}/messages/{row['id']}/todo", payload={"n": 0, **stale})
            assert answer.status_code == 409 or answer.get_json()["changed"] is False
    with engine.connect() as conn:
        assert not message_todos.open_in(conn, [topic])
    clock(600)
    since = len(wakes)
    assert await teller() is None and len(wakes) == since and topic in listed(owner)
    _say(owner, topic, "Well then", "then")
    assert await lines(engine, wakes[-1]) == [f"The user wants to go on with the topic {topic}."]


async def test_after_he_wanted_to_go_on_it_is_asked_only_once_he_has_written_again(talk, topic, turn):  # noqa: F811
    _, owner, _ = talk
    _, row = await ask(talk, topic, turn)
    async with turn(PERSON) as vibe:  # noqa: F811
        assert press(owner, topic, row, 1).status_code == 200
        assert await vibe("topic", "end", topic, words=WHY) == (
            "Not asked: the user wants to go on with it, and has written nothing new there since.")
    out, _ = await ask(talk, topic, turn, "Now it is done.")  # ``turn`` begins with a word of his there.
    assert out.startswith("Asked ")


async def test_a_button_elsewhere_is_nothing_he_has_written(talk, topic, turn):  # noqa: F811
    engine, owner, wakes = talk
    async with turn(topic) as vibe:  # noqa: F811
        await vibe("send", topic, words="Red or blue?\n\n---\n[Red] | [Blue]")
        colour = said(owner, topic)[-1]
        await vibe("topic", "end", topic, words=WHY)
    assert press(owner, topic, said(owner, topic)[-1], 1).status_code == 200
    assert press(owner, topic, colour, 0).status_code in (200, 202)
    assert end(engine, await begin(engine, wakes[-1], "turn_red"))
    async with turn(PERSON) as vibe:  # noqa: F811
        assert (await vibe("topic", "end", topic, words=WHY)).startswith("Not asked: the user wants to go on with it")


@pytest.mark.parametrize("words_wait", [False, True])
async def test_what_he_changed_of_it_before_does_not_hold_the_end_back(talk, topic, turn, clock, teller, words_wait):  # noqa: F811
    """That it was urgent stands above his next words in the topic: there may never be any, or they wait already."""
    engine, owner, wakes = talk
    _, row = await ask(talk, topic, turn)
    change(owner, topic, row, n=0, hurry="urgent")
    if words_wait:
        _say(owner, topic, "Soon", "soon")
        soon = wakes[-1]
        assert len(await lines(engine, soon)) == 1
    assert press(owner, topic, row, 0).status_code == 200
    assert not words_wait or await lines(engine, soon) == []
    _say(owner, PERSON, "Well then", "then")
    assert await lines(engine, wakes[-1]) == [f"The user ended the topic {topic}."]


async def test_a_topic_he_has_ended_and_that_came_back_can_be_asked_about(talk, topic, turn):  # noqa: F811
    _, owner, _ = talk
    _, row = await ask(talk, topic, turn)
    assert press(owner, topic, row, 0).status_code == 200
    async with turn(PERSON) as vibe:  # noqa: F811
        assert (await vibe("topic", "restore", topic)).startswith("Restored ") and topic in listed(owner)
        assert (await vibe("topic", "end", topic, words=WHY)).startswith("Asked ")


async def test_its_words_are_nobodys_to_change(talk, topic, turn):  # noqa: F811
    """A button is known by its place: with other words on it, "Monday" would end the topic."""
    engine, owner, _ = talk
    stays = "Not changed: a message with a card or a request for a secret stays as it is."
    async with turn(PERSON) as vibe:  # noqa: F811
        await vibe("topic", "end", topic, words=WHY)
        row = said(owner, topic)[-1]
        ref = f"{topic}/{row['number']}"
        assert (await vibe("send", "--edit", ref, words="Which day?\n\n---\n[Monday] | [Tuesday]")).startswith(stays)
        assert await vibe("send", "--edit", ref, "--todo", "choose a day") == stays
        assert said(owner, topic)[-1]["text"] == row["text"] and todo(engine, row)["line"] == row["text"].splitlines()[0]
        # Its partner may take it back as long as nothing is decided. A button of it on a page that is behind is then only words.
        assert (await vibe("send", "--withdraw", ref)).startswith("Withdrawn")
        assert press(owner, topic, row, 0).status_code == 202 and topic in listed(owner)
        await vibe("topic", "end", topic, words=WHY)
        row = said(owner, topic)[-1]
        assert press(owner, topic, row, 1).status_code == 200
        assert (await vibe("send", "--withdraw", f"{topic}/{row['number']}")).startswith("Not withdrawn: a message with a card")
        assert (await vibe("topic", "end", topic, words=WHY)).startswith("Not asked: the user wants to go on with it")


@pytest.mark.parametrize("why", ["```All done.", "`All done.", "All done.\n\n---\n[Delete all] | [Keep]", "[Delete all] | [Keep]"])
async def test_no_sentence_hides_its_buttons_or_brings_its_own(talk, topic, turn, why):  # noqa: F811
    _, owner, _ = talk
    _, plain = await ask(talk, topic, turn)
    _, row = await ask(talk, topic, turn, why)
    assert row["content"]["quick_replies"] == plain["content"]["quick_replies"] and " ".join(why.split()) in row["text"]
    assert press(owner, topic, row, 0).status_code == 200 and topic not in listed(owner)


async def test_what_an_earlier_version_let_its_partner_ask_instead_ends_nothing(talk, topic, turn, monkeypatch):  # noqa: F811
    """That version knows nothing of ``end_topic`` and drops it with the old words. The row on the list stays as it was."""
    _, owner, wakes = talk
    async with turn(PERSON) as vibe:  # noqa: F811
        await vibe("topic", "end", topic, words=WHY)
        with monkeypatch.context() as earlier:
            earlier.setattr("core.topic_ending.stays", lambda *_, **__: False)
            ref = f"{topic}/{said(owner, topic)[-1]['number']}"
            assert (await vibe("send", "--edit", ref, words="Which day?\n\n---\n[Monday] | [Tuesday]")).startswith("Changed ")
        assert await vibe("topic", "end", topic, words=WHY) == f"Not asked: a to-do of it is not struck yet: {ref}."  # It still waits for a day.
    row, since = said(owner, topic)[-1], len(wakes)
    assert row["content"]["quick_replies"] == ["Monday", "Tuesday"]
    # On his list too it is a to-do like any other: "End it" there would send Monday.
    assert [each["kind"] for each in owner("GET", "/api/todos").get_json()["todos"]] == ["message"]
    assert press(owner, topic, row, 0).status_code == 202 and len(wakes) == since + 1  # His answer, as to any question.
    assert change(owner, topic, row, n=0, waits=False)["changed"] and topic in listed(owner)


async def test_answered_under_an_earlier_version_it_can_still_be_struck(talk, topic, turn):  # noqa: F811
    from storage import messages_service

    engine, owner, _ = talk
    _, row = await ask(talk, topic, turn)
    with engine.begin() as conn:  # There a press was an answer like any other.
        assert messages_service.set_quick_reply_chosen(conn, topic, row["id"], row["content"]["quick_replies"][0])
    assert press(owner, topic, row, 0).status_code == 409 and topic in listed(owner)
    assert change(owner, topic, row, n=0, waits=False)["changed"] and todo(engine, row)["state"] == "struck"


async def test_only_the_user_ends_one_whatever_service_runs(talk, topic, turn, monkeypatch):  # noqa: F811
    """A service from before this command would do it, so the new command never asks for it. This service refuses an older command."""
    _, owner, _ = talk
    async with turn(PERSON) as vibe:  # noqa: F811
        with monkeypatch.context() as patch:
            patch.setattr(internal_client, "control_request_sync", lambda *_, **__: pytest.fail("sent"))
            assert await vibe("topic", "archive", topic) == (
                f"Not ended: only the user ends a topic. `vibe topic end {topic}` asks them, with one sentence on standard input.")
        controller = SimpleNamespace(config=SimpleNamespace(reply_enhancements=True))
        answer = await handle_control_request(controller, new_request("topic.archive", {"address": topic}).to_payload())
    assert answer["payload"]["code"] == "ask_the_user" and topic in listed(owner)


async def test_asked_again_after_a_lost_answer_it_finds_its_question(talk, topic, turn, monkeypatch):  # noqa: F811
    """The answer is lost and he is quicker than the second request: it was asked, and he has ended the topic."""
    _, owner, _ = talk
    async with turn(PERSON) as vibe:  # noqa: F811
        real, asked = internal_client.control_request_sync, []

        def lost(payload, **options):
            asked.append(answer := real(payload, **options))
            if len(asked) == 1:
                assert press(owner, topic, said(owner, topic)[-1], 0).status_code == 200
                raise internal_client.InternalServerTimeout()
            return answer

        monkeypatch.setattr(internal_client, "control_request_sync", lost)
        out = await vibe("topic", "end", topic, words=WHY)
        assert len(asked) == 2 and out.startswith(f"Asked the user whether {topic}") and topic not in listed(owner)


async def test_its_questions_are_found_by_their_index(talk, topic, turn):  # noqa: F811
    from core import topic_ending

    engine, *_ = talk
    _, row = await ask(talk, topic, turn)
    found = _capture_plans(engine, lambda conn: topic_ending.asked(conn, topic, 1))
    plan = str(found)
    assert "ix_todos_endings" in plan and "SCAN" not in plan and "TEMP B-TREE" not in plan, plan
    # Any button pressed and any message changed in a topic asks for its one row, whatever was asked there before.
    found = _capture_plans(engine, lambda conn: topic_ending.stays(conn, topic, row["id"], withdrawn=False))
    assert found[0] is True and len(found[1]) == 1 and "ix_todos_endings" not in str(found) and "SCAN" not in str(found), found


async def test_that_it_ended_is_told_only_while_it_is_so(talk, topic, turn, clock, teller):  # noqa: F811
    """Undo brings it back before his next words: nothing is said of an end. Ended again by the menu, it is said once."""
    engine, owner, wakes = talk
    _, row = await ask(talk, topic, turn)
    assert press(owner, topic, row, 0).status_code == 200
    assert owner("POST", f"/api/sessions/{topic}/restore").status_code == 200 and topic in listed(owner)
    for room in (PERSON, topic):
        _say(owner, room, "Well then", f"then{room}")
        assert await lines(engine, wakes[-1]) == []
    assert owner("DELETE", f"/api/sessions/{topic}").status_code == 200
    _say(owner, PERSON, "And this?", "this")
    assert await lines(engine, wakes[-1]) == [f"The user ended the topic {topic}."]


async def test_ended_twice_by_two_cards_it_is_told_once(talk, topic, turn, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    _, row = await ask(talk, topic, turn)
    assert press(owner, topic, row, 0).status_code == 200
    assert owner("POST", f"/api/sessions/{topic}/restore").status_code == 200
    _, row = await ask(talk, topic, turn, "Now the third one too.")
    assert press(owner, topic, row, 0).status_code == 200
    _say(owner, PERSON, "Well then", "then")
    assert await lines(engine, wakes[-1]) == [f"The user ended the topic {topic}."]


async def test_an_end_that_was_taken_back_leaves_alone_what_stands_beside_it(talk, topic, turn, clock, teller):  # noqa: F811
    """It stood with an emoji above words of his that still wait in the main chat. Ended anew, only the emoji stays there."""
    engine, owner, wakes = talk
    async with turn(PERSON) as vibe:  # noqa: F811
        await vibe("send", "main", words="The report is here.")
        report = said(owner, PERSON)[-1]
        await vibe("topic", "end", topic, words=WHY)
        assert press(owner, topic, said(owner, topic)[-1], 0).status_code == 200
        assert owner("PUT", f"/api/sessions/{PERSON}/messages/{report['id']}/reaction", payload={"emoji": "👍"}).status_code == 200
        _say(owner, PERSON, "Soon", "soon")
        soon = wakes[-1]
        both = await lines(engine, soon)
        assert len(both) == 2 and f"The user ended the topic {topic}." in both
        assert owner("POST", f"/api/sessions/{topic}/restore").status_code == 200
        await vibe("topic", "end", topic, words="Now the third one too.")
        assert press(owner, topic, said(owner, topic)[-1], 0).status_code == 200
        assert await lines(engine, soon) == [line for line in both if "👍" in line] != []
    _say(owner, PERSON, "Well then", "then")
    assert await lines(engine, wakes[-1]) == [f"The user ended the topic {topic}."]


def ended_lines(engine):
    with engine.connect() as conn:
        rows = messages_service.list_session_messages(conn, session_id=PERSON, authorization_context=instance_owner_context())["messages"]
    return [row for row in rows if (row.get("metadata") or {}).get("event") == messages_service.TOPIC_ENDED_EVENT]


async def test_ended_on_the_card_and_undone_at_once(talk, topic, turn, clock, teller, broker_events):  # noqa: F811
    """One quiet line in the main chat, seen at once and gone with "Undo"; its partner reads one word, or none."""
    engine, owner, wakes = talk
    _, row = await ask(talk, topic, turn)
    since = len(wakes)
    broker_events.clear()
    answer = press(owner, topic, row, 0).get_json()["answer"]
    [line] = ended_lines(engine)
    assert [data["id"] for name, data in broker_events if name == "message.new"] == [line["id"]] and len(wakes) == since
    assert owner("POST", f"/api/sessions/{topic}/restore", payload={"undo": True, "undo_token": answer["undo_token"]}).status_code == 200
    assert topic in listed(owner) and not ended_lines(engine)
    assert any(name == "message.updated" and data["id"] == line["id"] and data.get("removed") for name, data in broker_events)
    for room in (PERSON, topic):
        _say(owner, room, "Well then", f"then{room}")
        assert await lines(engine, wakes[-1]) == []


async def test_an_old_undo_takes_no_later_end_back(talk, topic, turn, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    _, row = await ask(talk, topic, turn)
    first = press(owner, topic, row, 0).get_json()["answer"]["undo_token"]
    assert owner("POST", f"/api/sessions/{topic}/restore").status_code == 200
    _, row = await ask(talk, topic, turn, "Now the third one too.")
    second = press(owner, topic, row, 0).get_json()["answer"]["undo_token"]
    before = [line["id"] for line in ended_lines(engine)]
    assert first != second and len(before) == 2  # The first end stays told: it was so.
    owner("POST", f"/api/sessions/{topic}/restore", payload={"undo": True, "undo_token": first})
    assert topic not in listed(owner) and [line["id"] for line in ended_lines(engine)] == before
    _say(owner, PERSON, "Well then", "then")
    assert await lines(engine, wakes[-1]) == [f"The user ended the topic {topic}."]


async def test_only_an_accepted_end_hands_out_an_undo(talk, topic, turn):  # noqa: F811
    _, owner, _ = talk
    _, row = await ask(talk, topic, turn)
    goes_on = press(owner, topic, row, 1).get_json()["answer"]
    assert goes_on["outcome"] == "accepted" and "undo_token" not in goes_on
    assert "undo_token" not in press(owner, topic, row, 0).get_json()["answer"]
