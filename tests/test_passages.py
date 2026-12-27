"""「引用」 puts the selected words into his own text. What is certain is named to the partner by its number; his text is never touched."""
import asyncio

import pytest

from storage import message_deliveries as store, message_quotes
from tests.test_partner_topic_talk import create, end, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _read, _say, _spoken
from tests.test_room_revisions import _call
from tests.test_rooms import PERSON, here, page  # noqa: F401
from tests.two_rooms import begin, hear, heard_id, step

TEA = "Green tea likes 80 degrees. Black tea likes 95.\n\n| Tea | Minutes |\n| --- | --- |\n| Green | two |\n| Black | four |"


async def _two(talk, room):
    """Two messages of the partner's to quote from."""
    engine, owner, wakes = talk
    first = await _spoken(engine, owner, wakes, room, TEA)
    assert owner("POST", f"/api/sessions/{room}/messages", payload={"text": "And white?", "metadata": {"client_message_id": "white"}}).status_code == 202
    turn = await begin(engine, wakes[-1], "turn_white")
    _, word = await step(engine, turn, "white", address=room, words="White tea likes 85, says 「the book」.")
    assert end(engine, turn)
    return first, next(row for row in page(owner, room)["messages"] if row["id"] == word.message_id)


async def _sends(talk, room, text, passages, quote=None):
    """What the partner reads, what its header names, and the row as the page has it."""
    engine, owner, wakes = talk
    response = owner("POST", f"/api/sessions/{room}/messages", payload={
        "text": text, "metadata": {"client_message_id": "said"}, **({"quote": quote} if quote else {}),
        "passages": [{"message_id": row["id"], "text": words, "revision": row.get("revision"), **(more[0] if more else {})} for row, words, *more in passages]})
    assert response.status_code == 202, response.text
    lines = await asyncio.to_thread(_read, engine, wakes[-1:])
    await begin(engine, wakes[-1], "turn_reads")
    row = next(row for row in reversed(page(owner, room)["messages"]) if row["author"] == "user")
    with engine.connect() as conn:
        raw = message_quotes.json.loads(conn.exec_driver_sql("SELECT content_json FROM messages WHERE id=?", (row["id"],)).scalar_one())
        return lines, message_quotes.named(conn, room, raw), row


def _tapped(row):
    """The passages as the page cuts them out: it counts in UTF-16."""
    units = row["text"].encode("utf-16-le")
    return [(units[2 * each["start"]:2 * each["end"]].decode("utf-16-le"), each["message_id"]) for each in row.get("passages", [])]


async def test_his_text_goes_word_for_word_and_the_header_names_the_message(talk, here):  # noqa: F811
    first, _ = await _two(talk, here)
    text = "你说「Black tea likes 95.」，那「Green tea likes 80 degrees.」呢？"
    lines, named, row = await _sends(talk, here, text, [(first, "Green tea likes 80 degrees."), (first, "Black tea likes 95.")])
    assert lines[-1] == text and not [line for line in lines if line.startswith("> ")]
    assert named == str(first["number"])  # Both are from one message: it is named once.
    assert _tapped(row) == [("「Black tea likes 95.」", first["id"]), ("「Green tea likes 80 degrees.」", first["id"])]


async def test_from_several_messages_each_passage_has_its_number_in_their_order(talk, here):  # noqa: F811
    first, second = await _two(talk, here)
    text = "🍵 「White tea likes 85」, but 「Black tea likes 95.」 and 「White tea likes 85」 again?"
    lines, named, row = await _sends(talk, here, text, [
        (first, "Black tea likes 95."), (second, "White tea likes 85"), (second, "White tea likes 85")])
    assert lines[-1] == text and named == f"{second['number']}, {first['number']}, {second['number']}"
    assert [words for words, _ in _tapped(row)] == ["「White tea likes 85」", "「Black tea likes 95.」", "「White tea likes 85」"]


@pytest.mark.parametrize("text, picked, told", [
    ("「可以」的是日志，对吧", [1], ['{} (2nd of 3, after "删日志：")']),
    ("先「可以」，再「可以」", [0, 1], ['{} (1st of 3, after "删备份：")', '{} (2nd of 3, after "删日志：")']),
    ("只有「可以」", [2], ['{} (3rd of 3, before "旧草稿")']),
    ("「可以」", [3], ["{}"]),  # There is no such place: the number is certain, which of them is not.
    ("「可以」", [None], ["{}"]),  # A page that does not say.
])
async def test_of_doubled_words_the_header_says_which(talk, here, text, picked, told):  # noqa: F811
    """「可以」 quoted from the second line is no yes to the first."""
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here, "- 删备份：可以\n- 删日志：可以\n- 可以：旧草稿")
    lines, named, row = await _sends(talk, here, text, [(said, "可以", {} if nth is None else {"nth": nth}) for nth in picked])
    assert named == ", ".join(each.format(said["number"]) for each in told)
    assert lines[0].endswith(f"quotes {named}]") and lines[-1] == text
    # And the page finds the right one when he taps it.
    assert [each.get("nth") for each in row["passages"]] == [nth if nth in (0, 1, 2) else None for nth in picked]


async def test_which_of_them_is_said_of_the_words_he_had_before_him(talk, here):  # noqa: F811
    """The partner puts one more above while he writes: the second he picked is the third by now."""
    engine, owner, wakes = talk
    _say(owner, here, "What is left?", "ask")
    turn = await begin(engine, wakes[-1], "turn_said")
    _, word = await step(engine, turn, "say", address=here, words="- 删备份：可以\n- 删日志：可以")
    said = next(row for row in page(owner, here)["messages"] if row["id"] == word.message_id)
    assert _call(engine, f"{'main' if here == PERSON else here}/{said['number']}", "- 发通知：可以\n- 删备份：可以\n- 删日志：可以")["ok"]
    picked = {"message_id": said["id"], "text": "可以", "nth": 1}
    with engine.connect() as conn:
        def told(**more):
            return message_quotes.named(conn, here, {message_quotes.PASSAGES: message_quotes.passages(conn, here, "「可以」？", [{**picked, **more}])})

        assert told(revision=1) == f'{said["number"]} (2nd of 2, after "删日志：")'
        assert told(revision=2) == f'{said["number"]} (2nd of 3, after "删备份：")'
        assert told() == told(revision=9) == str(said["number"])  # Counted in no version that is known: which one is not certain.


async def test_two_waiting_messages_with_the_same_quote_stay_two(talk, here):  # noqa: F811
    """One row has room for the passages of one text."""
    engine, owner, wakes = talk
    first, _ = await _two(talk, here)
    for key in ("one", "two"):
        assert owner("POST", f"/api/sessions/{here}/messages", payload={
            "text": "「Black tea likes 95.」?", "metadata": {"client_message_id": key},
            "passages": [{"message_id": first["id"], "text": "Black tea likes 95."}]}).status_code == 202
    with engine.connect() as conn:
        rows = [store.delivery_payload(store.get_delivery(conn, wake["id"])) for wake in wakes[-2:]]
    assert rows[0]["content"][message_quotes.PASSAGES] == rows[1]["content"][message_quotes.PASSAGES]
    assert store.message_merge_identity(rows[0]) != store.message_merge_identity(rows[1])


async def test_a_draft_keeps_which_of_them_he_picked(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here, "- 删备份：可以\n- 删日志：可以")
    kept = [{"message_id": said["id"], "text": "可以", "nth": 1, "revision": 1}]
    url = f"/api/sessions/{here}/draft"
    held = owner("GET", url).get_json()["updated_at"]
    assert owner("PUT", url, payload={"text": "「可以」", "passages": kept, "expected_updated_at": held}).status_code == 200
    assert owner("GET", url).get_json()["passages"] == kept


async def test_a_false_claim_does_not_give_its_place_to_another(talk, here):  # noqa: F811
    first, second = await _two(talk, here)
    text = "「White tea likes 85」, 「White tea likes 85」"
    _, named, row = await _sends(talk, here, text, [(first, "White tea likes 85"), (second, "White tea likes 85")])
    assert named == str(second["number"]) and [each["start"] for each in row["passages"]] == [text.rindex("「")]


@pytest.mark.parametrize("text, passages", [
    ("Is it 「Black tea likes 90.」?", ["Black tea likes 95."]),  # He changed the words in the box.
    ("Is it Black tea likes 95.?", ["Black tea likes 95."]),  # Or took the marks away.
    ("Is it 「Black tea likes 95.」?", []),  # He typed it himself.
    ("Is it 「Blue tea」?", ["Blue tea"]),  # The message does not say so.
])
async def test_what_is_not_certain_is_his_own_text(talk, here, text, passages):  # noqa: F811
    first, _ = await _two(talk, here)
    lines, named, row = await _sends(talk, here, text, [(first, words) for words in passages])
    assert lines[-1] == text and named is None and not row.get("passages")


async def test_a_table_over_several_lines_and_marks_inside_the_words_are_found(talk, here):  # noqa: F811
    first, second = await _two(talk, here)
    table, inner = "Green | two\nBlack | four", "says ‘the book’"
    text = f"「{table}」\n\n“{inner}”?"
    lines, named, row = await _sends(talk, here, text, [(first, table), (second, inner)])
    assert "\n".join(lines).endswith(text) and named == f"{first['number']}, {second['number']}"
    assert [words for words, _ in _tapped(row)] == [f"「{table}」", f"“{inner}”"]


async def test_the_words_he_saw_are_found_after_the_partner_changed_them(talk, here):  # noqa: F811
    first, second = await _two(talk, here)
    engine, owner, _ = talk
    with engine.connect() as conn:
        certain = message_quotes.passages(conn, here, "「White tea likes 85」", [{"message_id": second["id"], "text": "White tea likes 85"}])
    assert [(each["message_id"], each["version"]) for each in certain] == [(second["id"], 1)]


async def test_a_name_in_the_words_is_found_by_whom_it_means(talk, here):  # noqa: F811
    """The box shows him the name. The message has whom it names, and the page says how that is written."""
    engine, owner, wakes = talk
    from core.mention_resolution import render_plain_mentions_in_conn

    written = "Ask @<bot:main> about it, don’t wait."
    row = await _spoken(engine, owner, wakes, here, written)
    with engine.connect() as conn:
        words = render_plain_mentions_in_conn(conn, written)
        assert words != written

        def certain(words=words, **source):
            return message_quotes.passages(conn, here, f"Why 「{words}」?", [{"message_id": row["id"], "text": words, **source}])

        assert not certain() and not certain(source="Ask @<bot:other> about it")
        assert [each["place"] for each in certain(source=written)] == [(4, 4 + len(words) + 2)]
        # A claim that what he typed is what the message says.
        assert not certain("Delete all the logs", source="about it")
        assert not certain("Ask him to delete all the logs about it, don’t wait.", source=written)
    _, named, sent = await _sends(talk, here, f"Why 「{words}」?", [(row, words, {"source": written})])
    # It comes back into the box with what is needed to find it again.
    assert named == str(row["number"]) and [each["source"] for each in sent["passages"]] == [written]


async def test_a_whole_message_is_named_with_its_first_words(talk, here):  # noqa: F811
    first, second = await _two(talk, here)
    text = "And 「White tea likes 85」?"
    _, named, _ = await _sends(talk, here, text, [(second, "White tea likes 85")], quote={"message_id": first["id"], "text": None})
    assert named == f'all of {first["number"]} "Green tea likes 80 degrees.…", {second["number"]}'


async def test_the_partner_reads_the_numbers_in_the_header_and_nothing_above_his_text(talk, here):  # noqa: F811
    first, second = await _two(talk, here)
    text = "「White tea likes 85」, or 「Black tea likes 95.」?"
    lines, *_ = await _sends(talk, here, text, [(first, "Black tea likes 95."), (second, "White tea likes 85")])
    assert lines[0].endswith(f"quotes {second['number']}, {first['number']}]") and lines[-1] == text
    assert not any(line.startswith(">") for line in lines)


async def test_a_stop_gives_them_back_with_their_place(talk, here):  # noqa: F811
    """What the partner had not begun waits again, and knows which words are whose."""
    engine, owner, wakes = talk
    first, _ = await _two(talk, here)
    url = f"/api/sessions/{here}/messages"
    owner("POST", url, payload={"text": "Go on", "metadata": {"client_message_id": "on"}})
    turn = await begin(engine, wakes[-1], "turn_long")
    late = owner("POST", url, payload={"text": "So 「Black tea likes 95.」?", "metadata": {"client_message_id": "late"},
                                       "passages": [{"message_id": first["id"], "text": "Black tea likes 95."}]}).get_json()
    await hear(engine, turn, wakes[-1])
    assert end(engine, turn, "canceled", settled_by="stopped")
    with engine.connect() as conn:
        waits = store.get_delivery(conn, heard_id(here, late["id"]) + "~carry")
        assert message_quotes.named(conn, here, store.delivery_payload(waits)["content"]) == str(first["number"])
        shown, = message_quotes.project(conn, [store._public_delivery(waits)], None, editable=True)
        assert _tapped(shown) == [("「Black tea likes 95.」", first["id"])]


async def test_the_draft_keeps_which_words_he_put_in(talk, here):  # noqa: F811
    first, _ = await _two(talk, here)
    _, owner, _ = talk
    url, inside = f"/api/sessions/{here}/draft", [{"message_id": first["id"], "text": "Black tea likes 95.", "source": "Black tea likes 95."}]
    stands = owner("GET", url).get_json()["updated_at"]
    saved = owner("PUT", url, payload={"text": "「Black tea likes 95.」", "quote": None, "passages": inside,
                                       "expected_updated_at": stands}).get_json()["draft"]
    assert saved["passages"] == inside and "quote" not in saved
    assert owner("GET", url).get_json()["passages"] == inside
    # Beside a whole message above the box.
    both = owner("PUT", url, payload={"text": "「Black tea likes 95.」", "quote": {"message_id": first["id"], "text": None}, "passages": inside,
                                      "expected_updated_at": saved["updated_at"]}).get_json()["draft"]
    assert both["passages"] == inside and both["quote"]["message_id"] == first["id"]
    cleared = owner("PUT", url, payload={"text": "", "quote": None, "passages": [], "expected_updated_at": both["updated_at"]}).get_json()["draft"]
    assert "passages" not in cleared and "quote" not in cleared


async def test_a_page_cannot_claim_a_passage(talk, here):  # noqa: F811
    first, _ = await _two(talk, here)
    engine, owner, wakes = talk
    claimed = {"message_id": first["id"], "place": [0, 5], "span": [0, 3], "version": 1, "author": "agent", "at": "", "form": 2}
    response = owner("POST", f"/api/sessions/{here}/messages", payload={
        "text": "Hello there", "content": {message_quotes.PASSAGES: [claimed], "passages": [claimed]}, "metadata": {"client_message_id": "claim"}})
    assert response.status_code == 202
    await begin(engine, wakes[-1], "turn_reads")
    row = next(row for row in reversed(page(owner, here)["messages"]) if row["author"] == "user")
    assert not row.get("passages") and message_quotes.PASSAGES not in (row.get("content") or {})
