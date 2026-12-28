"""``vibe topic end``: its partner asks whether a topic can end, and the user decides with a button that begins no Turn."""
import re

import pytest

from core.message_answers import revision
from storage import message_todos
from tests.test_partner_topic_talk import create, end, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _say
from tests.test_reactions import clock, teller  # noqa: F401
from tests.test_rooms import PERSON
from tests.test_todos_partner import lines, said, todo, turn  # noqa: F401
from tests.test_topic_commands import vibe  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401
from tests.two_rooms import begin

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
        first = said(owner, topic)[-1]
        assert (await vibe("topic", "end", topic, words="The third one too.")).startswith("Asked ")
    second = said(owner, topic)[-1]
    with engine.connect() as conn:
        assert [each["message_id"] for each in message_todos.open_in(conn, [topic])] == [second["id"]]
    # An older card does the same, and then neither waits any more.
    assert press(owner, topic, first, 1).status_code == 200
    with engine.connect() as conn:
        assert not message_todos.open_in(conn, [topic])


async def test_after_he_wanted_to_go_on_it_is_asked_only_once_he_has_written_again(talk, topic, turn):  # noqa: F811
    _, owner, _ = talk
    _, row = await ask(talk, topic, turn)
    async with turn(PERSON) as vibe:  # noqa: F811
        assert press(owner, topic, row, 1).status_code == 200
        assert await vibe("topic", "end", topic, words=WHY) == (
            "Not asked: the user wants to go on with it, and has written nothing new there since.")
    out, _ = await ask(talk, topic, turn, "Now it is done.")  # ``turn`` begins with a word of his there.
    assert out.startswith("Asked ")
