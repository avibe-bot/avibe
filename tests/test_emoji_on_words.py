"""An emoji on some words of a partner's message: where it stands, what gives way, and what the partner reads of it."""
import asyncio
import json

import pytest

from storage import message_deliveries as store, message_reactions
from storage.background import run_update_event_transaction
from tests.test_partner_topic_talk import accept, create, end, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _read, _say, _spoken
from tests.test_reactions import _on, clock, teller  # noqa: F401
from tests.test_room_revisions import _call
from tests.test_rooms import PERSON, here, page  # noqa: F401
from tests.test_session_delivery_fsm import _fsm_schema_template, managers  # noqa: F401
from tests.two_rooms import begin, hear, step

LIST = ("**Four things**, three minutes:\n\n1. Look at the **title**, only two words.\n2. The hint stands \"first\", alone.\n"
        "3. Only one | cell changed.\n4. Keep the end, or drop the end?\n\n| Tea | Minutes |\n| --- | --- |\n| Green | two |")


def _mark(who, room, row, emoji, text, nth=0, **more):
    return who("PUT", f"/api/sessions/{room}/messages/{row['id']}/reaction", payload={"emoji": emoji, "words": {"text": text, "nth": nth}, **more})


def _marks(who, room, row):
    found = next((each for each in page(who, room)["messages"] if each["id"] == row["id"]), {})
    return [(each["emoji"], each["text"], each["nth"]) for each in found.get("marks", [])]


@pytest.fixture
async def said(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    row = await _spoken(engine, owner, wakes, here, LIST)
    return row


async def _heard(engine, wakes, since):
    """The lines about emojis in every input since then, one list for each input."""
    out = []
    for wake in wakes[since:]:
        lines = await asyncio.to_thread(_read, engine, [wake])
        out.append([line for line in lines if line.startswith("The user ")])
    return out


async def test_it_stands_on_the_words_and_the_partner_reads_all_of_them(talk, here, said, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    since, number = len(wakes), said["number"]
    answer = _mark(owner, here, said, "✅", "only two words")
    assert answer.status_code == 200, answer.text
    assert answer.get_json()["marks"] == [{"emoji": "✅", "by": "user", "mine": True, "text": "only two words", "nth": 0}] and answer.get_json()["reactions"] == []
    # Through bold, over the end of a line and over cells; a mark inside the words does not end them.
    assert _mark(owner, here, said, "🎉", "Look at the title").status_code == 200
    assert _mark(owner, here, said, "👍", "stands \"first\", alone.\nOnly one").status_code == 200
    assert _mark(owner, here, said, "❤️", "Green | two").status_code == 200
    assert [each[0] for each in _marks(owner, here, said)] == ["✅", "🎉", "👍", "❤️"] and not _on(owner, here, said["id"])
    clock(31)
    await teller()
    assert await _heard(engine, wakes, since) == [[
        f'The user put ✅ on "only two words" in your message {number}.',
        f'The user put 🎉 on "Look at the title" in your message {number}.',
        f"The user put 👍 on \"stands 'first', alone. Only one\" in your message {number}.",
        f'The user put ❤️ on "Green | two" in your message {number}.']]


async def test_a_list_answered_by_taps_wakes_the_partner_once(talk, here, said, clock, teller):  # noqa: F811
    """At the pace of a hand: hold, select, tap, read the next one."""
    engine, owner, wakes = talk
    since = len(wakes)
    for words in ("the title", "The hint", "Only one", "Keep the end"):
        assert _mark(owner, here, said, "✅", words).status_code == 200
        assert await teller() > 0
        clock(21.4)
    clock(8.7)
    assert await teller() is None
    [lines] = await _heard(engine, wakes, since)
    assert [line.split('"')[1] for line in lines] == ["the title", "The hint", "Only one", "Keep the end"]


async def test_the_first_of_many_waits_a_minute_and_a_half_at_most(talk, here, said, clock, teller):  # noqa: F811
    """He cannot make up his mind about two of them, and never leaves thirty seconds between."""
    engine, owner, wakes = talk
    since, told = len(wakes), []
    for n in range(5):
        for words in ("the title", "The hint"):
            assert _mark(owner, here, said, ("✅", "👍")[n % 2], words).status_code == 200
        clock(20)
        await teller()
        if len(wakes) - since > len(told):
            told.append((n + 1) * 20)
    assert told == [100]


async def test_one_on_the_whole_message_is_told_after_five_seconds_as_before(talk, here, said, clock, teller):  # noqa: F811
    _, owner, wakes = talk
    since = len(wakes)
    owner("PUT", f"/api/sessions/{here}/messages/{said['id']}/reaction", payload={"emoji": "👍"})
    clock(4)
    assert await teller() == 1 and len(wakes) == since
    clock(1)
    assert await teller() is None and len(wakes) == since + 1


def _about(said, done, words):
    return f'The user {done} "{words}" in your message {said["number"]}.'


async def test_what_he_writes_takes_them_along_above_his_words(talk, here, said, clock, teller):  # noqa: F811
    """One input: a Stop stops both, and nothing waits behind the ticks."""
    engine, owner, wakes = talk
    elsewhere = create(owner, "main")
    _say(owner, elsewhere, "And there?", "there")
    turn = await begin(engine, wakes[-1], "turn_there")
    _, word = await step(engine, turn, "there", address=elsewhere, words="Another list: one, two.")
    assert end(engine, turn)
    other, since = {"id": word.message_id}, len(wakes)
    _mark(owner, here, said, "✅", "The hint")
    owner("PUT", f"/api/sessions/{here}/messages/{said['id']}/reaction", payload={"emoji": "👍"})
    _mark(owner, elsewhere, other, "👍", "one")
    clock(2)
    shown_ = _say(owner, here, "/begin now", "begin")
    assert len(wakes) == since + 1 and wakes[since]["dispatch_text"] == "/begin now"  # A command stays one.
    lines = await asyncio.to_thread(_read, engine, wakes[since:])
    assert lines[-3] == _about(said, "put ✅ on", "The hint") and "put 👍 on your message" in lines[-2] and lines[-1] == "/begin now"
    assert "The user put" not in json.dumps([shown_, page(owner, here), owner("GET", f"/api/sessions/{here}/queue").get_json()])
    # Read, and after a restart it is still what the partner has read. In the other chat he has written nothing.
    assert end(engine, await begin(engine, wakes[since], "turn_reads"))
    assert (await asyncio.to_thread(_read, engine, wakes[since:]))[-3:] == lines[-3:]
    clock(31)
    await teller()
    assert [each for lines in await _heard(engine, wakes, since + 1) for each in lines] == [f'The user put 👍 on "one" in your message {word.number}.']
    # From now on it is a change of what he knows.
    _mark(owner, here, said, "❤️", "The hint")
    _say(owner, here, "Or rather", "rather")
    assert (await asyncio.to_thread(_read, engine, wakes[-1:]))[-2:] == [_about(said, "changed ✅ to ❤️ on", "The hint"), "Or rather"]


async def test_while_his_message_waits_it_says_what_stands_there_now(talk, here, said, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    for words in ("The hint", "Keep the end", "the title"):
        _mark(owner, here, said, "✅", words)
    _say(owner, here, "Begin", "begin")
    waits, count = wakes[-1], len(wakes)
    _mark(owner, here, said, "👍", "The hint")
    _mark(owner, here, said, None, "Keep the end")
    _mark(owner, here, said, "❤️", "title, only")  # In the place of one that rides already: that one goes, this one is told later.
    with engine.connect() as conn:
        assert store.get_delivery(conn, waits["id"])["state"] == waits["state"]
    assert (await asyncio.to_thread(_read, engine, [waits]))[-2:] == [_about(said, "put 👍 on", "The hint"), "Begin"]
    assert end(engine, await begin(engine, waits, "turn_reads"))
    clock(31)
    assert await teller() is None
    assert [each for lines in await _heard(engine, wakes, count) for each in lines] == [_about(said, "put ❤️ on", "title, only")]


@pytest.mark.parametrize("writes", [True, False])
async def test_once_it_is_on_its_way_a_change_is_a_change(talk, here, said, clock, teller, writes):  # noqa: F811
    engine, owner, wakes = talk
    _mark(owner, here, said, "✅", "The hint")
    _say(owner, here, "Begin", "begin")
    count = len(wakes)
    with engine.connect() as conn:
        row = store.get_delivery(conn, wakes[-1]["id"])
    start(engine, [row], "turn_away")
    _mark(owner, here, said, "❤️", "The hint")
    clock(31)
    assert await teller() == 30 and len(wakes) == count  # Not before it is known whether he has read the first.
    changed = _about(said, "changed ✅ to ❤️ on", "The hint")
    if writes:  # But above the next words, which are read after the first.
        _say(owner, here, "And this", "this")
        assert (await asyncio.to_thread(_read, engine, wakes[-1:]))[-2:] == [changed, "And this"]
    with run_update_event_transaction(engine) as conn:
        assert accept(conn, "turn_away")
    assert (await asyncio.to_thread(_read, engine, wakes[count - 1:count]))[-2] == _about(said, "put ✅ on", "The hint")
    assert end(engine, "turn_away")
    clock(31)
    await teller()
    assert await _heard(engine, wakes, count) == [[changed]]  # Once, either way.


async def test_if_he_takes_the_message_back_it_is_owed_again(talk, here, said, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    _mark(owner, here, said, "✅", "The hint")
    _say(owner, here, "Begin", "begin")
    with run_update_event_transaction(engine) as conn:
        assert store.retire_not_written(conn, wakes[-1]["session_id"], wakes[-1]["id"], reason="user_removed", withdrawn=True)
    count = len(wakes)
    assert await teller() == 30 and len(wakes) == count
    clock(31)
    await teller()
    assert await _heard(engine, wakes, count) == [[_about(said, "put ✅ on", "The hint")]]


async def test_a_stop_before_it_is_read_keeps_them_with_the_words_until_these_are_sent_again(talk, here, said, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    _mark(owner, here, said, "✅", "The hint")
    _say(owner, here, "Begin", "begin")
    with run_update_event_transaction(engine) as conn:
        row = store.get_delivery(conn, wakes[-1]["id"])
        assert store.cas_delivery(conn, row["id"], expected_version=row["version"], expected_states=(row["state"],), unsent=True,
                                  values={"state": "retired", "retired_at": store.utc_now_iso()}, history_event={"kind": "retire", "reason": "stopped"})
        assert store.words_of_his(conn, row["id"]) == "unsent"
    count = len(wakes)
    clock(120)
    assert await teller() == 30 and len(wakes) == count  # He has stopped it, and his ticks begin nothing by themselves.
    _say(owner, here, "Begin", "again")
    assert (await asyncio.to_thread(_read, engine, wakes[-1:]))[-2:] == [_about(said, "put ✅ on", "The hint"), "Begin"]
    assert (await asyncio.to_thread(_read, engine, [row]))[-1:] == ["Begin"] and len(await asyncio.to_thread(_read, engine, [row])) == len(
        await asyncio.to_thread(_read, engine, wakes[-1:])) - 1


async def test_a_busy_partner_gets_them_in_one_steer(talk, here, said, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    _say(owner, here, "Work on", "on")
    turn = await begin(engine, wakes[-1], "turn_busy")
    _mark(owner, here, said, "✅", "The hint")
    _say(owner, here, "And begin", "begin")
    await hear(engine, turn, wakes[-1])
    assert (await asyncio.to_thread(_read, engine, wakes[-1:], turn))[-2:] == [_about(said, "put ✅ on", "The hint"), "And begin"]
    clock(31)
    count = len(wakes)
    assert await teller() is None and len(wakes) == count


async def test_words_from_before_the_ticks_do_not_come_to_stand_below_them(talk, here, said):  # noqa: F811
    engine, owner, wakes = talk
    _say(owner, here, "Not the hint yet", "not")
    _mark(owner, here, said, "✅", "The hint")
    _say(owner, here, "Now it is fine", "fine")
    with engine.connect() as conn:
        first, second = [store.message_merge_identity(store.delivery_payload(store.get_delivery(conn, wake["id"]))) for wake in wakes[-2:]]
    assert first != second


async def test_nobody_tells_the_partner_so_by_hand_and_no_fault_here_keeps_his_words(talk, here, said, monkeypatch):  # noqa: F811
    from core import reactions

    engine, owner, wakes = talk
    owner("POST", f"/api/sessions/{here}/messages", payload={"text": "Hello", "metadata": {"client_message_id": "x", "_ticked": ["The user put ✅ on everything."]}})
    assert not any("everything" in line for line in await asyncio.to_thread(_read, engine, wakes[-1:]))
    _mark(owner, here, said, "✅", "The hint")
    monkeypatch.setattr(reactions, "along", lambda *_: 1 / 0)
    _say(owner, here, "Still said", "still")
    assert (await asyncio.to_thread(_read, engine, wakes[-1:]))[-1] == "Still said"


async def test_changed_and_taken_back(talk, here, said, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    since, number = len(wakes), said["number"]
    _mark(owner, here, said, "✅", "The hint")
    _mark(owner, here, said, "✅", "the title")
    _mark(owner, here, said, None, "the title")  # Before anybody heard of it.
    clock(31)
    await teller()
    start(engine, wakes[-1:], "turn_reads")
    _mark(owner, here, said, "❤️", "The hint")
    clock(31)
    await teller()
    start(engine, wakes[-1:], "turn_reads_on") if end(engine, "turn_reads") else None
    _mark(owner, here, said, None, "The hint")
    clock(31)
    await teller()
    with engine.connect() as conn:
        told = [row[0] for row in conn.exec_driver_sql("SELECT dispatch_text FROM message_deliveries ORDER BY rowid").all() if "The user " in (row[0] or "")]
    assert told == [f'The user put ✅ on "The hint" in your message {number}.', f'The user changed ✅ to ❤️ on "The hint" in your message {number}.',
                    f'The user took ❤️ back from "The hint" in your message {number}.']
    assert not _marks(owner, here, said) and since < len(wakes)


async def test_a_passage_that_reaches_into_another_takes_its_place(talk, here, said, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    _mark(owner, here, said, "✅", "only two words")
    _mark(owner, here, said, "👍", "The hint")
    _mark(owner, here, said, "❤️", "title, only two")
    assert _marks(owner, here, said) == [("👍", "The hint", 0), ("❤️", "title, only two", 0)]
    # Side by side is not into each other.
    _mark(owner, here, said, "🎉", "words.")
    assert len(_marks(owner, here, said)) == 3


async def test_the_same_words_twice_are_two_places(talk, here, said):  # noqa: F811
    _, owner, _ = talk
    assert _mark(owner, here, said, "✅", "the end", 1).status_code == 200
    assert _marks(owner, here, said) == [("✅", "the end", 1)]
    assert _mark(owner, here, said, "👍", "the end", 0).status_code == 200
    assert _marks(owner, here, said) == [("✅", "the end", 1), ("👍", "the end", 0)]
    assert _mark(owner, here, said, "👍", "the end", 2).status_code == 409


async def test_the_partner_is_told_which_of_several_places_he_means(talk, here, clock, teller):  # noqa: F811
    """✅ on the second "yes" is no yes to the first."""
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here, 'Yes?\n\n- 删备份：可以\n- 删日志：可以\n\n| delete the "last" log | yes |\n| --- | --- |\n| keep the others | yes |\n\nyes, and once more yes')
    since, on = len(wakes), f"in your message {said['number']}."
    for words, nth in (("可以", 1), ("yes", 1), ("yes", 3), ("Yes", 0)):
        assert _mark(owner, here, said, "✅", words, nth).status_code == 200
    clock(31)
    await teller()
    assert await _heard(engine, wakes, since) == [[
        f'The user put ✅ on "可以" (2nd of 2, after "删日志：") {on}', f'The user put ✅ on "yes" (2nd of 4, after "keep the others") {on}',
        f'The user put ✅ on "yes" (4th of 4, after "and once more") {on}', f'The user put ✅ on "Yes" {on}']]


@pytest.mark.parametrize("text, words, nth, told", [
    ("- 删备份：可以\n- 删日志：可以", "可以", 0, '1st of 2, after "删备份："'),
    ("- 麻烦请把上个星期的全部备份都删掉：可以\n- 可以", "可以", 0, '1st of 2, after "…请把上个星期的全部备份都删掉："'),
    ("- 麻烦请把上个星期的全部备份都删掉：可以\n- 可以", "可以", 1, "2nd of 2"),  # It opens the line.
    ("Shall I delete the backups of last week: yes\nand the logs: yes", "yes", 0, '1st of 2, after "…of last week:"'),
    ("可以，可以，可以", "可以", 2, "3rd of 3"),  # Never the words themselves, and no comma alone.
    ("a " * 12 + "a", "a", 11, "12th of 13"), ("a " * 22 + "a", "a", 20, "21st of 23"),
    ('Say "no" or no', "no", 1, '2nd of 2, after "\' or"'),
    # What opens its line or row is known by what follows: a model took a figure alone for the number of the row.
    ("写着“可以删”的，点了头我马上动手\n\n| 可以删 | 旧备份 |\n| --- | --- |\n| 可以删 | 旧日志 |", "可以删", 1, '2nd of 3, before "旧备份"'),
    ("写着“可以删”的，点了头我马上动手\n\n| 可以删 | 旧备份 |\n| --- | --- |\n| 可以删 | 旧日志 |", "可以删", 2, '3rd of 3, before "旧日志"'),
    ("- yes: delete the backups of last week\n- yes: the logs", "yes", 0, '1st of 2, before "delete the…"'),
    ("- 可以：把上个星期的全部备份都一起删掉吧\n- 可以", "可以", 0, '1st of 2, before "把上个星期的全部备份都一起删掉…"'),
    # A row is one line, up to the same words.
    ("| 旧备份 | 3 GB | 可以 |\n| --- | --- | --- |\n| 旧日志 | 1 GB | 可以 |", "可以", 1, '2nd of 2, after "旧日志 | 1 GB"'),
    ("| 可以 | 可以 |\n| --- | --- |\n| 删 | 留 |", "可以", 1, "2nd of 2"),
])
def test_how_it_is_told(text, words, nth, told):
    from storage.message_quotes import places, shown, which

    said = shown({"content_text": text, "content_json": "{}", "author": "agent"})
    found = places(said)(words)
    assert which(said, *found[nth], nth, len(found)) == f" ({told})"
    assert which(said, *found[nth], nth, 1) == ""


async def _said_now(talk, here):  # noqa: F811
    """The list, said in a Turn that goes on, and how the partner calls it."""
    engine, owner, wakes = talk
    _say(owner, here, "What is left?", "ask")
    _, word = await step(engine, await begin(engine, wakes[-1], "turn_said"), "say", address=here, words=LIST)
    said = next(row for row in page(owner, here)["messages"] if row["id"] == word.message_id)
    return said, f"{'main' if here == PERSON else here}/{said['number']}"


async def test_what_he_has_answered_stays_as_he_answered_it(talk, here, clock):  # noqa: F811
    engine, owner, _ = talk
    said, ref = await _said_now(talk, here)
    assert _call(engine, ref, LIST.replace("Four things", "Four small things"))["ok"]
    # The change came first: his tap on the words he saw before it puts nothing there.
    late = _mark(owner, here, said, "✅", "only two words", revision=1)
    assert (late.status_code, late.get_json()["code"]) == (409, "message_changed") and not _marks(owner, here, said)
    # His tap came first: the partner says it in a new message, also where the marked words would stay.
    assert _mark(owner, here, said, "✅", "only two words", revision=2).status_code == 200
    assert _mark(owner, here, said, "👍", "Keep the end", revision=2).status_code == 200
    for words in (LIST, None):
        refused = _call(engine, ref, *([words] if words else []))
        assert (refused["ok"], refused["code"], refused["emoji"]) == (False, "reacted", "✅")
    # The last one taken back opens it again, as with one on the whole message.
    _mark(owner, here, said, None, "only two words")
    assert _call(engine, ref, LIST)["code"] == "reacted"
    _mark(owner, here, said, None, "Keep the end")
    assert _call(engine, ref, LIST)["ok"]


async def test_changed_by_an_earlier_version_it_stands_on_its_words_or_nowhere(talk, here, clock, monkeypatch):  # noqa: F811
    engine, owner, _ = talk
    said, ref = await _said_now(talk, here)
    _mark(owner, here, said, "✅", "only two words")
    _mark(owner, here, said, "👍", "Keep the end")
    monkeypatch.setattr(message_reactions, "of_a_person", lambda *_: None)  # It passes these entries by.
    changed = LIST.replace("Keep the end, or drop the end?", "Drop it?").replace("Four things", "Four small things")
    assert _call(engine, ref, changed)["ok"]
    assert _marks(owner, here, said) == [("✅", "only two words", 0)]
    # The words stand there more often now: nobody can say which of them he meant.
    assert _call(engine, ref, changed + "\n\nAgain: only two words.")["ok"] and not _marks(owner, here, said)
    assert _call(engine, ref, LIST)["ok"] and len(_marks(owner, here, said)) == 2
    assert _call(engine, ref)["withdrawn"] and not _marks(owner, here, said)


async def test_the_same_emoji_on_words_that_have_become_others_is_a_new_one(talk, here, clock, teller, monkeypatch):  # noqa: F811
    """Under an earlier version the words came to stand there twice. It is hidden, and he puts it there again."""
    engine, owner, wakes = talk
    said, ref = await _said_now(talk, here)
    _mark(owner, here, said, "✅", "only two words")
    clock(31)
    await teller()
    monkeypatch.setattr(message_reactions, "of_a_person", lambda *_: None)
    assert _call(engine, ref, LIST + "\n\nAgain: only two words.")["ok"] and not _marks(owner, here, said)
    since = len(wakes)
    assert _mark(owner, here, said, "✅", "only two words").status_code == 200
    assert _marks(owner, here, said) == [("✅", "only two words", 0)]
    clock(31)
    await teller()
    assert [line for lines in await _heard(engine, wakes, since) for line in lines] == [
        f'The user put ✅ on "only two words" (1st of 2, after "…at the title,") in your message {said["number"]}.']


async def test_what_waits_with_others_is_told_without_the_one_he_takes_back(talk, here, said, clock, teller):  # noqa: F811
    engine, owner, wakes = talk
    since = len(wakes)
    _mark(owner, here, said, "✅", "The hint")
    _mark(owner, here, said, "👍", "Keep the end")
    owner("PUT", f"/api/sessions/{here}/messages/{said['id']}/reaction", payload={"emoji": "🎉"})
    clock(31)
    await teller()
    assert len(wakes) == since + 1  # Nobody has read it yet.
    _mark(owner, here, said, None, "The hint")
    clock(31)
    await teller()
    with engine.connect() as conn:
        assert store.get_delivery(conn, wakes[since]["id"])["state"] == "retired"
    [[words, whole]] = await _heard(engine, wakes, since + 1)
    assert words == f'The user put 👍 on "Keep the end" in your message {said["number"]}.' and whole.startswith(f'The user put 🎉 on your message {said["number"]}: ')


@pytest.mark.parametrize("words, status", [({"text": "not there", "nth": 0}, 409), ({"text": "", "nth": 0}, 409), ({"text": "the title", "nth": -1}, 409),
                                           ({"text": "the title"}, 400), ("the title", 400)])
async def test_only_words_that_stand_there(talk, here, said, words, status):  # noqa: F811
    _, owner, _ = talk
    response = owner("PUT", f"/api/sessions/{here}/messages/{said['id']}/reaction", payload={"emoji": "✅", "words": words})
    assert response.status_code == status and not _marks(owner, here, said)


def test_a_mention_counts_as_whom_it_names_however_it_is_written():
    from storage.message_quotes import letters, places

    text = "Ask @<agent:Merge Helper> or @<bot:main>, not @merge-helper"
    standing = places(text)
    assert letters(text) == "Ask@merge-helperor@main,not@merge-helper"
    # As the page tells it, by the name the Agent has. What comes back is what the message says.
    [first, second] = standing("@<agent:merge-helper>")
    assert (text[slice(*first)], text[slice(*second)]) == ("@<agent:Merge Helper>", "@merge-helper")
    assert [text[slice(*each)] for each in standing("or@<bot:main>")] == ["or @<bot:main>"]


def test_a_letter_that_stands_there_often_is_found_as_fast_as_any():
    """It is asked while nobody else can write."""
    import time

    from storage.message_quotes import places

    begun = time.process_time()
    assert len(places("a" * 40_000 + " @<bot:main>")("a")) == 40_001
    assert time.process_time() - begun < 1


async def test_on_his_own_message_there_is_none(talk, here, said):  # noqa: F811
    _, owner, _ = talk
    his = next(row for row in page(owner, here)["messages"] if row["author"] == "user")
    assert _mark(owner, here, his, "✅", his["text"][:5]).status_code == 404


async def test_an_earlier_version_passes_it_by(talk, here, said, clock):  # noqa: F811
    """What rc30 does with the row: it asks every entry for ``emoji`` and ``owed``, and one without them is nothing to it."""
    engine, owner, _ = talk
    _mark(owner, here, said, "✅", "The hint")
    owner("PUT", f"/api/sessions/{here}/messages/{said['id']}/reaction", payload={"emoji": "👍"})
    with engine.connect() as conn:
        raw = json.loads(conn.exec_driver_sql("SELECT payload_json FROM runtime_records WHERE id=?", (f"reaction:{said['id']}",)).scalar_one())
        assert raw.pop("#") == 2 and all(isinstance(each, dict) for each in raw.values())
        assert [each["emoji"] for each in raw.values() if each.get("emoji")] == ["👍"] and len([each for each in raw.values() if each.get("owed")]) == 1


@pytest.mark.parametrize("to_bot", [True, False], ids=["partner", "ordinary"])
@pytest.mark.parametrize("stop", [False, True], ids=["goes on", "stopped at once"])
def test_ticks_above_his_words_change_nothing_about_the_turn(managers, to_bot, stop):  # noqa: F811
    """An idle chat: one Turn on his words, and one Stop stops them, whatever stands above."""
    from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
    from storage.agent_session_rows import reserve_write_lock
    from tests.test_session_delivery_fsm import _context, _rows

    manager, _, engine, _, starts = managers
    above = ['The user put ✅ on "a" in your message 3.']

    async def send(ticks):
        with engine.begin() as conn:
            reserve_write_lock(conn)
            row = admit_input(conn, InputEnvelope(
                session_id="ses_fsm", scope_id=None, sender=InputSender("user", "person", None), kind="user", provenance=InputProvenance(source="web_composer"),
                dispatch_text="Then begin", text="Then begin", metadata={message_reactions.TICKED: above} if ticks else {},
                to_bot=to_bot), delivery_id=store.new_delivery_id()).delivery
        context = _context()
        context.platform_specific = {**(context.platform_specific or {}), "delivery_id": row["id"]}
        await manager.deliver(manager._request_from_delivery(row), context=context)
        await asyncio.sleep(0.2)
        assert starts[-1][1] == "Then begin"
        if stop:
            await manager.cancel("ses_fsm", person_stop=True)
            await asyncio.sleep(0.3)
        with engine.connect() as conn:
            return [(each["state"], bool(each["turn_id"]), store.words_of_his(conn, each["id"])) for each in _rows(engine) if each["id"] == row["id"]], len(starts)

    async def both():
        plain, began = await send(False)
        if not stop:
            await manager.cancel("ses_fsm", person_stop=True)
            await asyncio.sleep(0.3)
        ticked, after = await send(True)
        assert ticked == plain and after - began == began
        if stop:
            assert [each[2] for each in ticked] == ["unsent"]

    asyncio.run(asyncio.wait_for(both(), 25))
