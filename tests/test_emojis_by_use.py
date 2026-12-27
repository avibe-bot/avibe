"""The five emojis in a person's menu are the ones this person uses, wherever they were put."""
import json

from core import reactions
from core.reaction_emojis import AT_HAND
from storage.background import run_update_event_transaction
from tests.test_emoji_on_words import _mark, said  # noqa: F401
from tests.test_partner_topic_talk import create, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_reactions import _react, clock, teller  # noqa: F401
from tests.test_rooms import here  # noqa: F401


def _put(engine, *rows):
    """(who, emoji, when) of messages in other chats, by the store's own writer."""
    from storage import message_reactions

    with run_update_event_transaction(engine) as conn:
        for at, (who, emoji) in enumerate(rows):
            when = f"2026-12-20T{at // 60:02}:{at % 60:02}:00.000000Z"
            message_reactions.write(conn, "topother", f"m{at:04}", who, {"emoji": emoji, "at": when}, when)


def _hand(who, person="owner"):
    return who("GET", "/api/inbox").get_json()["at_hand"]


async def test_the_most_used_come_first_and_the_usual_ones_fill_up(talk, here, said, clock):  # noqa: F811
    engine, owner, _ = talk
    assert _hand(owner) == list(AT_HAND)
    _put(engine, *[("owner", each) for each in "🔥 👏 🔥 🎉 👏 🎉 🔥".split()], ("agent", "🚀"), ("agent", "🚀"), ("remote:max", "🚀"))
    # Three times, and of two used as often the one used last.
    assert _hand(owner) == ["🔥", "🎉", "👏", "👍", "❤️"]
    # On words and on a whole message alike; the answer to a tap tells the new row.
    for words in ("The hint", "the title"):
        answer = _mark(owner, here, said, "👏", words)
    assert answer.get_json()["at_hand"] == ["👏", "🔥", "🎉", "👍", "❤️"] == _hand(owner)
    # What he takes back is not counted.
    for words in ("The hint", "the title"):
        answer = _mark(owner, here, said, None, words)
    assert answer.get_json()["at_hand"] == ["🔥", "🎉", "👏", "👍", "❤️"]
    assert _react(owner, here, said["id"], "✅").get_json()["at_hand"] == ["🔥", "🎉", "👏", "✅", "👍"]


async def test_only_the_last_fifty_count_and_only_what_can_still_be_drawn(talk):  # noqa: F811
    engine, owner, _ = talk
    _put(engine, *[("owner", "🔥")] * 60, *[("owner", "🧭")] * 5, *[("owner", "😂")] * 26, *[("owner", "👏")] * 5)
    with engine.connect() as conn:
        assert reactions.at_hand(conn, "owner") == ["😂", "🔥", "👏", "👍", "❤️"]


async def test_a_broken_row_costs_nobody_his_inbox(talk, here, said, caplog):  # noqa: F811
    engine, owner, _ = talk
    _put(engine, ("owner", "🔥"), ("owner", "👏"))
    for broken in ('{"owner": 7}', '["owner"]', '{"owner": '):
        with run_update_event_transaction(engine) as conn:
            conn.exec_driver_sql("UPDATE runtime_records SET payload_json=? WHERE id='reaction:m0001'", (broken,))
        caplog.clear()
        assert _hand(owner) == list(AT_HAND)
        assert "emojis at hand" in caplog.text
    assert _react(owner, here, said["id"], "✅").get_json()["at_hand"] == list(AT_HAND)  # It is put there all the same.


async def test_what_a_partner_puts_does_not_crowd_his_out(talk):  # noqa: F811
    engine, _, _ = talk
    _put(engine, ("owner", "🔥"), ("owner", "👏"), ("owner", "🔥"), *[("agent", "👍")] * 400)
    with engine.connect() as conn:
        assert reactions.at_hand(conn, "owner")[:2] == ["🔥", "👏"]


async def test_everybody_has_his_own(talk):  # noqa: F811
    engine, _, _ = talk
    _put(engine, ("owner", "🔥"), ("remote:max", "👏"))
    with engine.connect() as conn:
        assert [reactions.at_hand(conn, who)[0] for who in ("owner", "remote:max", "remote:eva")] == ["🔥", "👏", "👍"]


def test_it_reads_no_more_than_the_newest_rows(talk):  # noqa: F811
    from sqlalchemy import event

    engine, _, _ = talk
    _put(engine, *[("owner", "🔥")] * 900)
    seen = []

    def note(_conn, _cursor, statement, parameters, _context, _many):
        seen.append((statement, parameters))

    with engine.connect() as conn:
        event.listen(engine, "before_cursor_execute", note)
        try:
            assert reactions.at_hand(conn, "owner")[0] == "🔥"
        finally:
            event.remove(engine, "before_cursor_execute", note)
        [(statement, parameters)] = seen
        assert "LIMIT" in statement and {200, 2000} <= set(parameters)
        plan = json.dumps([row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)])
        assert "SCAN runtime_records" not in plan and "TEMP B-TREE" not in plan, plan  # Neither reads nor sorts all there are.


def test_the_page_and_the_instance_begin_with_the_same_five():
    from pathlib import Path

    page = (Path(__file__).parents[1] / "ui/src/lib/reactionEmojis.ts").read_text(encoding="utf-8")
    assert "AT_HAND = [" + ", ".join(f"'{each}'" for each in AT_HAND) + "]" in page
