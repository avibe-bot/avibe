"""Pressing a button is quoting the message it stands on, whole, and saying the button's words (owner, 2026-12-29).

The server makes the quote out of ``quick_reply_for``, so no surface can forget it.
"""
import asyncio
import json

import pytest

from core.message_answers import revision
from storage import message_quotes
from tests.test_partner_topic_talk import create, end, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _read, _say, _spoken
from tests.test_room_revisions import _call
from tests.test_rooms import PERSON, here, page  # noqa: F401
from tests.two_rooms import begin, step

ASKED = "Three backups are old.\n\nShall I delete them?\n---\n[yes]|[no]"


def _press(owner, room, row, *, bound=False, text="yes", **metadata):
    """As the page and the pet send it, or bound to its question, as the Inbox, a notification and the App do."""
    more = {"operation_id": "press", "revision": revision(["yes", "no"])} if bound else {}
    response = owner("POST", f"/api/sessions/{room}/messages", payload={
        "text": text, "metadata": {"quick_reply_for": row["id"], **metadata}, **more})
    assert response.status_code in (200, 202), response.text
    return response.get_json()


def _his(owner, room):
    return [row for row in page(owner, room)["messages"] if row["author"] == "user"][-1]


@pytest.mark.parametrize("bound", [False, True])
async def test_it_is_the_very_quote_he_makes_himself(talk, here, bound):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here, ASKED)

    async def told(name):
        start(engine, wakes[-1:], name)
        lines = await asyncio.to_thread(_read, engine, wakes[-1:], name)
        row = _his(owner, here)
        assert end(engine, name)
        return [line.replace(f"/{row['number']}", "/N", 1) for line in lines], row["quote"]

    pressed = _press(owner, here, said, bound=bound)
    assert (pressed.get("quote") or {}).get("message_id") == said["id"]  # The page has it with the answer to its request.
    lines, quote = await told("turn_press")
    _say(owner, here, "yes", "quoting", {"message_id": said["id"], "text": None})
    assert (lines, quote) == await told("turn_quote")
    assert quote["state"] == "ok" and quote["text"] == "Three backups are old." and quote["more"]
    assert lines[0].endswith(f'quotes all of {said["number"]} "Three backups…"]') and lines[-1] == "yes"
    chosen = next(row for row in page(owner, here)["messages"] if row["id"] == said["id"])["content"]
    assert (chosen["quick_reply_chosen"], chosen["quick_reply_answer_kind"]) == ("yes", "choice")


async def test_what_hangs_above_his_box_stays_there(talk, here):  # noqa: F811
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here, ASKED)
    his = _his(owner, here)
    draft = owner("GET", f"/api/sessions/{here}/draft").get_json()
    saved = owner("PUT", f"/api/sessions/{here}/draft", payload={
        "text": "And this", "expected_updated_at": draft.get("updated_at"), "quote": {"message_id": his["id"], "text": None}})
    assert saved.status_code == 200, saved.text
    assert _press(owner, here, said)["quote"]["message_id"] == said["id"]
    draft = owner("GET", f"/api/sessions/{here}/draft").get_json()
    assert draft["text"] == "And this" and draft["quote"]["message_id"] == his["id"]


@pytest.mark.parametrize("then", ["changed", "taken back"])
async def test_it_quotes_the_words_he_had_before_him(talk, here, then):  # noqa: F811
    """The partner changed them in the moment he pressed."""
    engine, owner, wakes = talk
    _say(owner, here, "How far are you?", "ask")
    turn = await begin(engine, wakes[-1], "turn_said")
    _, word = await step(engine, turn, "say", address=here, words=ASKED)
    said = next(row for row in page(owner, here)["messages"] if row["id"] == word.message_id)
    new = "All backups go.\n---\n[yes]|[no]" if then == "changed" else None
    assert _call(engine, f"{'main' if here == PERSON else here}/{said['number']}", new)["ok"]
    pressed = _press(owner, here, said, held_revision={"message_id": said["id"], "revision": 1})
    assert pressed["quote"]["state"] == "ok" and pressed["quote"]["text"] == "Three backups are old."


async def test_words_that_answer_no_button_there_quote_nothing(talk, here):  # noqa: F811
    """An old page sends the label of a button that is gone. Its message says something else by now."""
    engine, owner, wakes = talk
    said = await _spoken(engine, owner, wakes, here, ASKED)
    assert "quote" not in _press(owner, here, said, text="later")
    with engine.connect() as conn:
        [snapshot] = conn.exec_driver_sql("SELECT coalesce(d.snapshot_json, '') || coalesce(m.content_json, '') FROM message_deliveries d "
                                          "LEFT JOIN messages m ON m.id=d.message_id WHERE d.id=?", (wakes[-1]["id"],)).scalars()
    assert message_quotes.KEY not in snapshot


@pytest.mark.parametrize("kind", ["result", "output", "interim"])
def test_whatever_kind_of_message_has_the_buttons(talk, kind):  # noqa: F811
    """In a chat of another program an answer can stand there as one of several, with its buttons."""
    from storage import messages_service

    engine, owner, _ = talk
    made = owner("POST", "/api/sessions", payload={"agent_backend": "codex", "project_id": None}).get_json()
    with engine.begin() as conn:
        row = messages_service.append(conn, scope_id=None, session_id=made["id"], platform="avibe", author="agent", message_type=kind,
                                      text="Shall I?", content={"quick_replies": ["yes", "no"]}, source="agent")
    assert _press(owner, made["id"], row)["quote"]["message_id"] == row["id"]
    assert json.loads(json.dumps(_his_waiting(owner, made["id"])))["quote"]["text"] == "Shall I?"


def _his_waiting(owner, room):
    rows = page(owner, room)["messages"] + owner("GET", f"/api/sessions/{room}/queue").get_json()["queued"]
    return next(row for row in rows if row["text"] == "yes")
