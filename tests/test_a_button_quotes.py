"""Pressing a button is quoting the message it stands on, whole, and saying the button's words (owner, 2026-12-29).

The server makes the quote out of ``quick_reply_for``, so no surface can forget it.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.message_answers import revision
from storage import message_deliveries as store, message_quotes
from tests.test_chat_apps_speak import there  # noqa: F401
from tests.test_partner_topic_talk import create, end, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _read, _say, _spoken
from tests.test_room_revisions import _call
from tests.test_rooms import PERSON, here, page  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401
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
        await begin(engine, wakes[-1], name)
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
    assert lines[0].endswith(f'quotes all of {said["number"]} "Three backups are old.…"]') and lines[-1] == "yes"
    # And the buttons are answered, by the press and not by the quote.
    again = _press(owner, here, said, text="no")
    assert again["already_answered"] and (again["answer"]["choice"], again["answer"]["answer_kind"]) == ("yes", "choice")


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
    waits = page(owner, made["id"])["messages"] + owner("GET", f"/api/sessions/{made['id']}/queue").get_json()["queued"]
    assert next(row for row in waits if row["text"] == "yes")["quote"]["text"] == "Shall I?"


# -- in a chat app -----------------------------------------------------------------------------------------------------
async def _pressed_there(h, engine, sid, app_message, text="Go on"):
    """He presses a button there, by the road every app's own event takes. What the Agent reads of it."""
    from core.handlers.message_handler import MessageHandler
    from core.session_turns import SessionTurnManager
    from modules.im import MessageContext
    from tests.test_quotes_both_ways import QUIET
    from tests.test_vibey_agent import _context

    taken = []

    class Manager:
        async def deliver(self, request, *, context):
            taken.append(request)

    handler = MessageHandler.__new__(MessageHandler)
    handler.session_handler = SimpleNamespace(ensure_agent_session_id=lambda *a, **k: sid)
    handler._input_names = AsyncMock(return_value=("Alex", None))
    handler._report_im_admission = AsyncMock()
    handler._skip_bot_room = AsyncMock(return_value=False)
    handler._get_im_client = lambda context: h.controller.im_client
    handler._t = lambda key, **slots: f"{key} {slots}"
    h.controller.settings_handler = h.controller.command_handler = None
    handler.controller = h.controller

    async def words(context, text):
        await handler._admit_human_delivery(
            manager=Manager(), context=context, dispatch_text=text, display_text=text, processed_files=[], session_key="k", agent_name="codex",
            session_anchor=sid, working_path="/tmp", vibe_agent=None, explicit_subagent=None, downloaded_attachment_paths=[], admission_context={})

    handler.handle_user_message = words
    await handler.handle_callback_query(MessageContext(user_id="u1", channel_id="C1", platform="telegram", message_id=app_message,
                                                       platform_specific={}), f"quick_reply:{text}")
    [request] = taken
    context = _context("telegram", sid, turn_id="turn_pressed", delivery_id=request.delivery_id)
    with engine.connect() as conn:
        rows = [store.get_delivery(conn, request.delivery_id)]
    SessionTurnManager()._hydrate_delivery_batch_context(context, rows)
    facts = await MessageHandler.prepare_input_metadata(SimpleNamespace(_input_user_name=AsyncMock(return_value=None)), context, human=True)
    return facts.render(text, QUIET).splitlines()


@pytest.mark.parametrize("said_by", ["its final message", "a long one", "vibe send"])
async def test_a_press_in_a_chat_app_says_the_same(there, published, said_by):  # noqa: F811
    from core.message_output import terminal_turn_output
    from tests.test_chat_apps_speak import SID, WORDS, ask, begin as begin_there
    from tests.test_other_backends_speak import asks
    from tests.test_vibey_agent import _context

    with_buttons, send = [], there.app.send_markdown_message

    async def noted(context, text, keyboard=None, **kwargs):
        sent = await send(context, text, keyboard=keyboard, **kwargs)
        with_buttons.extend([sent] if keyboard else [])
        return sent

    there.app.send_markdown_message = noted
    tid, _ = begin_there(there)
    if said_by == "vibe send":
        assert (await ask(there, asks(SID, message=WORDS)))["ok"]
    else:
        context = _context("telegram", SID, turn_id=tid, delivery_id="dlv_" + tid)
        words = WORDS.replace("Two things.", "Two things.\n\n" + "And much about each.\n\n" * 400) if said_by == "a long one" else WORDS
        await there.h.controller.emit_agent_message(context, "result", words, output=terminal_turn_output())
    with there.engine.connect() as conn:
        said, number = conn.exec_driver_sql("SELECT m.id, a.number FROM messages m LEFT JOIN agent_messages a ON a.room_message_id=m.id "
                                            "WHERE m.session_id=? AND m.author='agent' AND m.type='result'", (SID,)).one()
    [button_of] = with_buttons
    assert (button_of == "im-1") is (said_by != "a long one")  # In several parts, the last one has them.
    lines = await _pressed_there(there.h, there.engine, SID, button_of)
    words = "Two things.…" if said_by == "a long one" else "Two things."
    assert lines[0].endswith(f'quotes all of {number or said} "{words}"]') and lines[-1] == "Go on"
    # Of a message this instance does not know, its button's words are said alone.
    lines = await _pressed_there(there.h, there.engine, SID, "im-99", "Stop")
    assert not any("quotes" in line for line in lines) and lines[-1] == "Stop"


def test_the_look_for_it_reads_answers_alone_and_bears_a_broken_row(there):
    """It is done while everybody who writes waits: a long Turn has thousands of other rows, and one can be damaged."""
    from tests.test_chat_apps_speak import SID
    from tests.test_inbox_perf import _capture_plans

    add = """INSERT INTO messages(id, session_id, scope_id, platform, author, type, source, content_text, content_json, metadata_json, created_at, updated_at)
        VALUES (?, ?, ?, 'telegram', 'agent', ?, 'agent', 'Two things.', '{}', ?, ?, ?)"""
    with there.engine.begin() as conn:
        for n, (kind, metadata) in enumerate((("result", '{"carried_ids":["im-7"]}'), ("output", '{"carried_ids":["im-8"]}'), ("result", "broken"))):
            conn.exec_driver_sql(add, (f"msg_{n}", SID, there.scope, kind, metadata, f"2026-12-2{n}T00:00:00Z", f"2026-12-2{n}T00:00:00Z"))
    for app_message, mid in (("im-7", "msg_0"), ("im-8", "msg_1"), ("im-9", None)):
        quote, plans = _capture_plans(there.engine, lambda conn: message_quotes.pressed_in_app(conn, SID, "telegram", app_message))
        assert (quote or {}).get("message_id") == mid
        reads = [step for step in plans[0][1] if "messages" in step]
        assert len(reads) == 2 and all("ix_messages_session_type_created_id (session_id=? AND type=?)" in step for step in reads), plans[0]
