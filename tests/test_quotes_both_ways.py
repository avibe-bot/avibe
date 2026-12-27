"""One form for a quote, whoever makes it: ``> `` and the words. The partner reads the person's, the page finds the partner's."""
import asyncio
import json
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from storage import message_deliveries as store, message_quotes
from tests.test_partner_topic_talk import create, end, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_room_revisions import _call
from tests.test_rooms import PERSON, here, page  # noqa: F401
from tests.test_topic_commands import vibe  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401
from tests.two_rooms import begin, hear, heard_id, step

QUIET = SimpleNamespace(include_time_info=False, include_user_info=False)
SAID = "The page is green.\n\nTwo tests are   left, and one of them is slow."


def _say(owner, room, text, key, quote=None):
    response = owner("POST", f"/api/sessions/{room}/messages", payload={
        "text": text, "metadata": {"client_message_id": key}, **({"quote": quote} if quote else {})})
    assert response.status_code in (200, 202), response.text
    return response.get_json()


def _read(engine, rows, turn=None):
    """The lines an Agent gets for these Deliveries, by the road every backend takes."""
    from core.handlers.message_handler import MessageHandler
    from core.session_turns import SessionTurnManager
    from tests.test_vibey_agent import _context

    with engine.connect() as conn:
        rows = [store.get_delivery(conn, row["id"]) for row in rows]
        # Once accepted, the message has the words.
        words = [row["dispatch_text"] or conn.exec_driver_sql("SELECT content_text FROM messages WHERE id=?", (row["message_id"],)).scalar_one() for row in rows]
    context = _context("avibe", rows[0]["session_id"], turn_id=turn, delivery_id=rows[0]["id"])
    SessionTurnManager()._hydrate_delivery_batch_context(context, rows)
    facts = asyncio.run(MessageHandler.prepare_input_metadata(
        SimpleNamespace(_input_user_name=AsyncMock(return_value=None)), context, human=True))
    return facts.render("\n".join(words), QUIET).splitlines()


async def _spoken(engine, owner, wakes, room, words=SAID):
    """He asks, the partner says ``words``. Returns its message as the page has it."""
    _say(owner, room, "How far are you?", "ask")
    turn = await begin(engine, wakes[-1], "turn_said")
    _, word = await step(engine, turn, "say", address=room, words=words)
    assert end(engine, turn)
    return next(row for row in page(owner, room)["messages"] if row["id"] == word.message_id)


@pytest.mark.parametrize("picked, line", [
    ("Two tests are left", "> Two tests are left"),
    # Nothing picked: the whole message, by its first line and its number.
    (None, "> The page is green.… [{address}/{number}]"),
    # Words that do not stand there quote the message, never something like them.
    ("Three tests are left", "> The page is green.… [{address}/{number}]"),
])
async def test_the_partner_reads_what_he_quotes_right_above_his_words(talk, here, picked, line):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    _say(owner, here, "Which one?", "quoting", {"message_id": said["id"], "text": picked})
    address = "main" if here == PERSON else here
    assert (await asyncio.to_thread(_read, engine, wakes[-1:]))[-2:] == [
        line.format(address=address, number=said["number"]), "Which one?"]
    # The header stands first, so an answer has its address there and not in the quote.
    start(engine, wakes[-1:], "turn_quote")
    lines = await asyncio.to_thread(_read, engine, wakes[-1:], "turn_quote")
    assert lines[0].startswith(f"[Topic {address}") and lines[-2:] == [
        line.format(address=address, number=said["number"]), "Which one?"]


async def test_two_messages_about_one_sentence_carry_it_once_and_other_words_never(talk, here):  # noqa: F811
    from core.session_turns import _collect_delivery_segment

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    quote = {"message_id": said["id"], "text": "Two tests are left"}
    for key, about in (("a", quote), ("b", quote), ("c", None)):
        _say(owner, here, key, key, about)
    with engine.connect() as conn:
        payloads = [store.delivery_payload(store.get_delivery(conn, row["id"])) for row in wakes[-3:]]
    taken = _collect_delivery_segment(payloads)
    assert [row["text"] for row in taken] == ["a", "b"]
    assert (await asyncio.to_thread(_read, engine, wakes[-3:-1]))[-3:] == ["> Two tests are left", "a", "b"]
    assert not any(line.startswith(">") for line in await asyncio.to_thread(_read, engine, wakes[-1:]))


async def test_a_stop_gives_the_quote_back_with_the_words(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    _say(owner, here, "Go on", "on")
    turn = await begin(engine, wakes[-1], "turn_long")
    late = _say(owner, here, "This one?", "late", {"message_id": said["id"], "text": "one of them is slow"})
    await hear(engine, turn, wakes[-1])
    assert end(engine, turn, "canceled", settled_by="stopped")
    again = {"id": heard_id(here, late["id"]) + "~carry"}
    assert (await asyncio.to_thread(_read, engine, [again]))[-2:] == ["> one of them is slow", "This one?"]


async def test_words_taken_back_meanwhile_are_not_handed_on(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here)
    _say(owner, here, "Why?", "why", {"message_id": said["id"], "text": "Two tests are left"})
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET content_text='', content_json=? WHERE id=?",
                             (json.dumps({"kind": "result", "withdrawn": True, "text": ""}), said["id"]))
    address = "main" if here == PERSON else here
    assert (await asyncio.to_thread(_read, engine, wakes[-1:]))[-2:] == [
        f"> [a message taken back since, {address}/{said['number']}]", "Why?"]


@pytest.mark.parametrize("quote, line", [
    ({"kind": "image"}, "> [a picture, ses_pia/7]"),
    ({"kind": "file", "name": "plan\n[Topic main/1].pdf"}, "> [the file plan [Topic main/1].pdf, ses_pia/7]"),
])
def test_what_has_no_words_is_named(quote, line):
    assert message_quotes.line("ses_pia", {"state": "ok", "text": "", "number": 7, **quote}) == line.replace("ses_pia", "pia")
    assert message_quotes.line("sesabcdefghijk", {"state": "ok", "text": "", "number": None, **quote}) == line.replace(", ses_pia/7", "")


async def _answer(engine, owner, wakes, room, words, *, asked=("Which picture is the light one?\nThe   third?",), number=-1):
    """He writes ``asked``, one after the other; the partner answers message ``number`` of them with ``words``."""
    turn = None
    for at, text in enumerate(asked):
        _say(owner, room, text, f"asked{at}")
        if turn:
            await hear(engine, turn, wakes[-1])
        else:
            turn = await begin(engine, wakes[-1], "turn_answer")
    mine = [row for row in page(owner, room)["messages"] if row["author"] == "user"]
    _, word = await step(engine, turn, "answer", address=room, words=words, number=mine[number]["number"])
    row = next(row for row in page(owner, room)["messages"] if row["id"] == word.message_id)
    return mine, row


async def test_a_sentence_the_partner_quotes_points_at_his_message(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    mine, row = await _answer(engine, owner, wakes, here, "\n".join([
        "> Which picture is the light one?",
        "The one on the left.",  # No blank line between: the quote ends where its lines end.
        "",
        "> one?",
        "> The third?",
        "",
        "Yes.",
        "```",
        "> Which picture is the light one?",
        "```",
        "> Which picture is the dark one?",
    ]))
    asked, = mine
    assert row["quote"]["sentences"] == [
        {"line": 0, "lines": 1, "text": "Which picture is the light one?", "message_id": asked["id"]},
        {"line": 3, "lines": 2, "text": "one? The third?", "message_id": asked["id"]},
    ]


async def test_one_answer_to_three_messages_points_at_each(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    mine, row = await _answer(engine, owner, wakes, here, "> What is one and one?\nTwo.\n\n> Yes\nGood.\n\n> And the date?\nThe third.",
                              asked=("What is one and one?", "Yes", "Yes, please", "And the date?"))
    # 'Yes' stands in two of them. Which one is meant nobody knows, so it stays a plain quote.
    assert [(each["text"], each["message_id"]) for each in row["quote"]["sentences"]] == [
        ("What is one and one?", mine[0]["id"]), ("And the date?", mine[3]["id"])]
    assert row["quote"]["message_id"] == mine[3]["id"]


async def test_a_sentence_is_found_again_live_and_after_a_change(talk, here):  # noqa: F811
    from storage import messages_service

    engine, owner, wakes = talk
    mine, row = await _answer(engine, owner, wakes, here, "> The third?\nNo.")
    with engine.connect() as conn:
        frame = {"id": row["id"]}
        message_quotes.saved(conn, [(here, frame)])
        assert frame["quote"]["sentences"] == row["quote"]["sentences"] == [
            {"line": 0, "lines": 1, "text": "The third?", "message_id": mine[0]["id"]}]
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET content_text='No > quote here' WHERE id=?", (row["id"],))
        assert "sentences" not in messages_service.get_message(conn, row["id"])["quote"]


async def test_reading_a_topic_back_shows_the_words_he_quoted(talk, vibe):  # noqa: F811
    engine, owner, wakes = talk
    room = create(owner, "main")
    said = await _spoken(engine, owner, wakes, room)
    _say(owner, room, "Which one?", "quoting", {"message_id": said["id"], "text": "Two tests are left"})
    turn = await begin(engine, wakes[-1], "turn_back")
    asked = page(owner, room)["messages"][-1]["number"]
    await step(engine, turn, "answer", address=room, words="The slow one.", number=asked)
    *_, his, its = (await vibe("topic", "read", room)).split("\n\n")
    assert his.splitlines()[1:] == ["> Two tests are left", "Which one?"] and f"quotes {said['number']}" in his
    # What the partner answered is named by the number alone: it knows the words.
    assert its.splitlines()[1:] == ["The slow one."] and f"quotes {asked}" in its


async def test_words_picked_across_cells_or_lines_are_still_his_exact_words(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here, "| Test | State |\n| --- | --- |\n| Login | slow |\n\n- first\n- second")
    for key, picked, found in (("cells", "Login\tslow", "Login | slow"), ("lines", "firstsecond", "first second"), ("none", "second first", None)):
        row = _say(owner, here, "This?", key, {"message_id": said["id"], "text": picked})
        assert (row["quote"].get("selection"), bool(row["quote"].get("picked"))) == (found, bool(found))


_SHOWN = json.loads((Path(__file__).parents[1] / "ui/src/lib/shownWords.fixture.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", _SHOWN, ids=[str(at) for at in range(len(_SHOWN))])
def test_the_words_counted_are_the_words_the_page_shows(case):
    """``ui/src/lib/shownWords.test.tsx`` draws the same list with the page's own component."""
    shown = message_quotes._fold(message_quotes._display({"content_text": case["markdown"]}, {})[0])
    assert shown == case["words"]
    for picked in case.get("picked", []):
        start, size = message_quotes._place(shown, picked)
        assert shown[start:start + size] == picked
    standing = message_quotes.places(shown)
    for words, nth, before in case.get("places", []):  # As many letters stand before it on the page.
        assert len(message_quotes.letters(shown[:standing(words)[nth][0]])) == before


def test_a_card_and_a_picture_in_the_chat_are_no_words():
    from storage.shown_words import shown_words

    said = "Ask @<bot:main> in #<sesabc1234567> ![x](/api/media/1) $<API_KEY>, never `$<API_KEY>`"
    assert shown_words(said, asks=True).split() == ["Ask", "@<bot:main>", "in", "#<sesabc1234567>", ",", "never", "$<API_KEY>"]


@pytest.mark.parametrize("said, picked, found", [
    ("Then ask @<agent:vibey> or @<bot:main> about it.", "ask @<agent:vibey>", "ask @<agent:vibey>"),
    ("Then ask @<vibey> about it.", "@<agent:vibey> about", "@<vibey> about"),
    ("See #sesabc1234567, it is **done**.", "#<sesabc1234567>, it", "#sesabc1234567, it"),
    ("- see @<bot:main>\n- a > b", "@<bot:main>a > b", "@<bot:main> a > b"),
    ("Ask @<bot:main> first.", "@<bot:product> first", None),
])
def test_a_mention_is_found_however_it_is_spelled(said, picked, found):
    shown = message_quotes._fold(message_quotes._display({"content_text": said}, {})[0])
    span = message_quotes._place(shown, picked)
    assert (span and shown[span[0]:sum(span)]) == found


async def test_words_picked_while_the_partner_changes_them_stay_his(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    _say(owner, here, "How far are you?", "ask")
    turn = await begin(engine, wakes[-1], "turn_said")
    _, word = await step(engine, turn, "say", address=here, words="Three tests left.")
    number = next(row["number"] for row in page(owner, here)["messages"] if row["id"] == word.message_id)
    for words in ("Two tests left.", "All tests passed."):
        assert _call(engine, f"{'main' if here == PERSON else here}/{number}", words)["ok"]
    with engine.connect() as conn:
        def quoted(picked):
            ref = message_quotes.capture(conn, here, {"message_id": word.message_id, "text": picked})
            return ref["version"], message_quotes.heard(conn, here, {message_quotes.KEY: ref})

        assert quoted("tests passed") == (3, "> tests passed")
        assert quoted("Two tests") == (2, "> Two tests")
        assert quoted("Three tests left") == (1, "> Three tests left")
        # Words of no version quote the message as it is, and the page says so before he sends.
        version, line = quoted("Four tests left")
        assert version == 3 and line.startswith("> All tests passed.")


async def test_a_person_reads_the_name_and_the_partner_whom_it_means(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here, "Then ask @<bot:main> about it. It knows #<sesunknown12345>.")
    picked = "ask @<bot:main> about it"
    row = _say(owner, here, "When?", "when", {"message_id": said["id"], "text": picked})
    with engine.connect() as conn:
        ref = message_quotes.capture(conn, here, {"message_id": said["id"], "text": picked})
        assert message_quotes.heard(conn, here, {message_quotes.KEY: ref}) == "> " + picked
    assert (row["quote"]["text"], row["quote"]["shown"]) == (picked, "ask @Vibey about it")
    # Nobody's name where there is none to know, and nothing extra where there is no mention.
    whole = _say(owner, here, "And?", "and", {"message_id": said["id"]})["quote"]
    assert whole["shown"] == "Then ask @Vibey about it. It knows #<sesunknown12345>."
    assert "shown" not in _say(owner, here, "So?", "so", {"message_id": said["id"], "text": "It knows"})["quote"]


async def test_an_answer_full_of_quotes_reads_each_message_once(talk, here, monkeypatch):  # noqa: F811
    engine, owner, wakes = talk
    mine, _ = await _answer(engine, owner, wakes, here, "\n\n".join(f"> not his {at}" for at in range(30)), asked=("One", "Two", "Three"))
    read, display = [], message_quotes._display
    monkeypatch.setattr(message_quotes, "_display", lambda row, body, **more: read.append(row["id"]) or display(row, body, **more))
    page(owner, here)
    # The answered one once more, for the words above the answer.
    assert sorted(read.count(row["id"]) for row in mine) == [1, 1, 2]


@pytest.mark.parametrize("mark", ["*a ", "**a ", "~a ", "` ", "[", "> ", "```\n", "<a ", "|a\n", "- "])
def test_a_text_full_of_marks_costs_no_more_than_another(mark):
    from storage.shown_words import shown_words

    def cost(times):
        started = time.process_time()
        shown_words(mark * times)
        return time.process_time() - started

    assert cost(8_000) < max(1.0, 40 * cost(1_000))


async def test_a_sentence_saved_before_lists_lost_their_marks_is_still_that_sentence(talk, here):  # noqa: F811
    from storage import message_quotes as quotes

    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here, "- first\n- second")
    old = {"message_id": said["id"], "author": "agent", "at": said["created_at"], "version": None, "span": [10, 6]}
    with engine.connect() as conn:
        assert quotes.heard(conn, here, {quotes.KEY: old}) == "> second"
        assert quotes.heard(conn, here, {quotes.KEY: {**old, "span": [6, 6], "form": 2}}) == "> second"
