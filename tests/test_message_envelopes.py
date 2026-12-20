from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from alembic import command
from sqlalchemy import event, select

from core.message_dispatcher import ConsolidatedMessageDispatcher
from core.message_output import MessageOutput
from core.message_mirror import persist_agent_message
from core.reply_enhancer import process_reply
from core.web_push_notifications import maybe_notify_inbox_message
from modules.agents.codex.agent import CodexAgent
from modules.im import MessageContext
from storage import messages_service, migrations, session_envelopes as store, sessions_service
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, messages, session_envelopes
from tests.test_reply_enhancer_platform import _StubController
from tests.test_ui_session_stream import _make_session


@pytest.fixture()
def engine(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    return get_cached_sqlite_engine()


@pytest.fixture()
def ctx(engine, tmp_path):
    _, session_id = _make_session(tmp_path)
    return MessageContext(
        user_id="owner", channel_id="proj_stream", platform="avibe", message_id=None,
        platform_specific={"agent_session_id": session_id},
    )


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("position", range(4))
def test_remove_envelope_before_buttons_even_between_rule_and_labels(position, newline):
    # Real titles contain button syntax. Neither those tokens nor the declaration
    # sitting inside the block should change which buttons are offered.
    for subject in ("[WIP] a | b", "Yes"):
        lines = ["body", "---", "[Yes] | [No]"]
        lines.insert(position, f'<envelope subject="{subject}" closes="[Old] x | y"/>')
        parsed = process_reply(newline.join(lines) + newline)
        assert parsed.text.strip() == "body"
        assert [b.text for b in parsed.buttons] == ["Yes", "No"]
        assert parsed.envelope == {
            "subject": subject, "closes": "[Old] x | y", "expects": "reply", "when": "whenever",
        }


@pytest.mark.parametrize("source", [
    '```\n<envelope subject="code"/>\n```',
    '`example\n<envelope subject="inline"/>\nend`',
    'body\n<envelope expects="reply"/>',
    'body\n<envelope closes="   " subject=""/>',
    'body\n<envelope subject="broken"',
    'body\n<envelope subject="a"b"/>',
    'body\n<envelope subject="x" subject="y"/>',
    'body\n<envelope subject="one"/>\n<envelope closes="two"/>',
    '<envelope closes="Old"/>\n<envelope subject="Next"/>',
    '<envelope closes="Old"/>\r\n<envelope subject="Next"/>',
])
def test_examples_malformed_or_multiple_declarations_remain_verbatim(source):
    parsed = process_reply(source)
    assert parsed.envelope is None
    assert parsed.text == source


def test_normalize_controls_and_whitespace_then_cap_both_titles_and_default_unknown_values():
    title = "  x\t y\x00  " + "a" * 150
    parsed = process_reply(f'body\n<envelope subject="{title}" closes="{title}" expects="none" when="soon"/>')
    assert parsed.text == "body"
    assert parsed.envelope == {
        "subject": "x y " + "a" * 116, "closes": "x y " + "a" * 116, "expects": "reply", "when": "whenever",
    }


def _mirror(ctx, line):
    parsed = process_reply("body\n" + line)
    return persist_agent_message(ctx, "result", parsed.text, envelope=parsed.envelope)["id"]


def test_only_matching_open_subjects_close_and_author_links_survive_later_closes(ctx, engine):
    first = _mirror(ctx, '<envelope subject="First question" when="today"/>')
    second = _mirror(ctx, '<envelope subject="New" closes="FIRST   question" expects="read"/>')
    third = _mirror(ctx, '<envelope subject="new" closes="NEW"/>')
    other = _mirror(ctx, '<envelope subject="Other" closes="Missing"/>')
    fourth = _mirror(ctx, '<envelope subject="other" closes="Not open"/>')
    already_closed = _mirror(ctx, '<envelope closes="First question"/>')
    last = _mirror(ctx, '<envelope closes="New"/>')
    with engine.connect() as conn:
        rows = {row.message_id: row for row in conn.execute(select(session_envelopes))}
        declarations = {row.id: json.loads(row.content_json)["envelope"] for row in conn.execute(select(messages))}
    assert "closes_matched" not in declarations[first]
    for key in (second, third, last):
        assert declarations[key]["closes_matched"] is True
    # fourth superseded Other, but not the subject its explicit close named.
    for key in (other, fourth, already_closed):
        assert declarations[key]["closes_matched"] is False
    assert set(rows) == {first, second, third, other, fourth}
    assert rows[second].expects == "read" and rows[first].when_ == "today"
    for key, closer in ((first, second), (second, third), (third, last), (other, fourth)):
        assert rows[key].closed_at and rows[key].closed_by == "author"
        assert rows[key].closed_by_message_id == closer
    assert rows[fourth].closed_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("body, level, background, owner", [
    ("Done.", "normal", False, "assistant"),
    ("Done.", "normal", True, "assistant"),
    ("Done.", "process", False, "assistant"),
    ("Details. " * 80, "normal", False, "interim"),
], ids=["short", "suppressed", "process", "interim"])
async def test_web_narration_has_one_envelope_owner_even_without_a_bubble(ctx, engine, body, level, background, owner):
    # The interim threshold is presentation only. Neither row may lose the
    # declaration, and a second write would supersede the genuine owner.
    old = _mirror(ctx, '<envelope subject="Old"/>')
    ctx.platform_specific["suppress_delivery"] = background
    dispatcher = ConsolidatedMessageDispatcher(_StubController("avibe"))
    await dispatcher.emit_agent_message(ctx, "assistant", body + '\n<envelope subject="Next" closes="Old"/>', level=level)
    with engine.connect() as conn:
        copies = conn.execute(select(messages).where(messages.c.id != old)).all()
        rows = {row.subject: row for row in conn.execute(select(session_envelopes))}
    assert all("<envelope" not in row.content_text for row in copies)
    [receipt] = [row for row in copies if "envelope" in json.loads(row.content_json)]
    assert receipt.type == owner
    assert json.loads(receipt.content_json)["envelope"]["closes_matched"] is True
    assert rows["Old"].closed_by_message_id == rows["Next"].message_id == receipt.id
    assert rows["Next"].closed_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, kind, level", [
    ("avibe", "result", "normal"), ("telegram", "result", "normal"),
    ("avibe", "assistant", "normal"), ("avibe", "assistant", "silent"),
])
async def test_silent_close_lands_off_loop_without_post_push_or_blank_message(ctx, engine, platform, kind, level, monkeypatch):
    # Calling record() directly cannot detect a content-free early return or a
    # lock wait on the controller loop. Observe the real mirror transaction.
    ctx.platform = platform
    _mirror(ctx, '<envelope subject="Old"/>')
    controller = _StubController(platform)
    dispatcher = ConsolidatedMessageDispatcher(controller)
    writers = []
    record = store.record

    def observe(*args, **kwargs):
        writers.append(threading.get_ident())
        return record(*args, **kwargs)

    monkeypatch.setattr(store, "record", observe)
    with patch("core.web_push_notifications.maybe_notify_inbox_message") as notify:
        await dispatcher.emit_agent_message(ctx, kind, '<envelope closes="Old"/>', level=level)
        notify.assert_not_called()
    assert writers and threading.get_ident() not in writers
    assert not controller.im_client.sent_messages and not controller.im_client.sent_button_messages
    with engine.connect() as conn:
        assert conn.execute(select(messages.c.content_text)).scalars().all() == ["body"]
        row = conn.execute(select(session_envelopes)).one()
    assert row.closed_by == "author" and row.closed_by_message_id is None


@pytest.mark.asyncio
async def test_stale_silent_close_does_not_apply_to_newer_open_row(ctx, engine, monkeypatch):
    _mirror(ctx, '<envelope subject="Old"/>')
    newer = _mirror(ctx, '<envelope subject="Old"/>')
    dispatcher = ConsolidatedMessageDispatcher(_StubController("avibe"))
    monkeypatch.setattr(dispatcher, "_is_current_runtime_turn", lambda _context: False)

    await dispatcher.emit_agent_message(ctx, "assistant", '<envelope closes="Old"/>', level="silent")

    with engine.connect() as conn:
        current = conn.execute(
            select(session_envelopes).where(session_envelopes.c.message_id == newer)
        ).one()
        assert conn.execute(select(messages.c.content_text)).scalars().all() == ["body", "body"]
    assert current.closed_at is None


@pytest.mark.asyncio
async def test_silent_subject_does_not_open_or_supersede_a_live_ask(ctx, engine):
    old = _mirror(ctx, '<envelope subject="Old"/>')
    draft = persist_agent_message(ctx, "assistant", "draft")["id"]
    hidden = persist_agent_message(
        ctx, "assistant", "", envelope=process_reply('<envelope subject="Old"/>').envelope,
        existing_row_id=draft,
    )
    with engine.connect() as conn:
        rows = conn.execute(select(session_envelopes)).all()
    assert hidden is None
    assert len(rows) == 1 and rows[0].message_id == old and rows[0].closed_at is None




@pytest.mark.asyncio
async def test_detached_silent_close_survives_a_stale_runtime_guard(ctx, engine, monkeypatch):
    old = _mirror(ctx, '<envelope subject="Old"/>')
    dispatcher = ConsolidatedMessageDispatcher(_StubController("avibe"))
    monkeypatch.setattr(dispatcher, "_is_current_runtime_turn", lambda _context: False)

    await dispatcher.emit_agent_message(
        ctx, "result", '<envelope closes="Old"/>', level="normal",
        output=MessageOutput(detached=True),
    )

    with engine.connect() as conn:
        row = conn.execute(select(session_envelopes).where(session_envelopes.c.message_id == old)).one()
    assert row.closed_by == "author"

@pytest.mark.parametrize("precommitted", [False, True])
def test_replaying_a_close_preserves_the_original_match_without_closing_a_new_ask(ctx, engine, precommitted):
    _mirror(ctx, '<envelope subject="Old"/>')
    ctx.platform_specific["suppress_delivery"] = True
    envelope = process_reply('<envelope closes="Old"/>').envelope
    kwargs = {"native_message_id": "close-replay", "envelope": envelope}
    if precommitted:
        kwargs["existing_row_id"] = persist_agent_message(ctx, "assistant", "draft")["id"]
    first = persist_agent_message(ctx, "result", "done", **kwargs, metadata={"delivery_suppressed": True})
    assert first["content"]["envelope"]["closes_matched"] is True
    ctx.platform_specific["suppress_delivery"] = False
    newer = _mirror(ctx, '<envelope subject="Old"/>')
    replay = persist_agent_message(ctx, "result", "done", **kwargs)
    assert replay["id"] == first["id"] and replay["content"]["envelope"]["closes_matched"] is True
    with engine.connect() as conn:
        assert conn.scalar(select(session_envelopes.c.message_id).where(session_envelopes.c.closed_at.is_(None))) == newer


@pytest.mark.asyncio
async def test_codex_result_keeps_title_out_of_inbox_and_push(ctx, engine):
    controller = _StubController("avibe")
    controller.emit_agent_message = ConsolidatedMessageDispatcher(controller).emit_agent_message
    controller.config.show_duration = False
    agent = CodexAgent(controller, None, registered_runtime=False)
    with patch("core.web_push_notifications.maybe_notify_inbox_message"):
        await agent.emit_result_message(ctx, 'Ready?\n<envelope subject="Ship"/>\n---\n[Yes] | [No]')
    with engine.connect() as conn:
        row = conn.execute(select(messages)).one()
        inbox = messages_service.get_inbox_session(conn, row.session_id)
        message = messages_service.get_message(conn, row.id)
    assert row.content_text == inbox["preview_text"] == "Ready?"
    content = json.loads(row.content_json)
    assert content["quick_replies"] == ["Yes", "No"] and content["envelope"]["subject"] == "Ship"
    with patch("core.web_push_notifications.threading.Thread") as sender:
        maybe_notify_inbox_message(message, inbox)
        assert sender.call_args.kwargs["args"][0]["body"] == "Ready?"


@pytest.mark.asyncio
async def test_im_chunks_are_clean_and_share_one_stored_envelope(ctx, engine):
    ctx.platform = "telegram"
    controller = _StubController("telegram")
    dispatcher = ConsolidatedMessageDispatcher(controller)
    body = "chunk body " * 900
    await dispatcher.emit_agent_message(ctx, "result", body + '\n<envelope subject="Chunk ask" when="today"/>')
    assert len(controller.im_client.sent_messages) > 1
    assert all("<envelope" not in text for _, text, _ in controller.im_client.sent_messages)
    with engine.connect() as conn:
        row = conn.execute(select(messages)).one()
        assert conn.execute(select(session_envelopes.c.message_id)).scalar_one() == row.id
    assert row.content_text == body.rstrip()
    assert json.loads(row.content_json)["envelope"]["subject"] == "Chunk ask"


@pytest.mark.asyncio
async def test_envelope_with_buttons_is_not_content_free(ctx):
    ctx.platform = "telegram"
    controller = _StubController("telegram")
    await ConsolidatedMessageDispatcher(controller).emit_agent_message(
        ctx, "result", '<envelope subject="Choose"/>\n---\n[Yes] | [No]',
    )
    [(_, body, _, keyboard)] = controller.im_client.sent_button_messages
    assert "<envelope" not in body
    assert [button.text for row in keyboard.buttons for button in row] == ["Yes", "No"]


def test_message_without_envelope_keeps_content_shape(ctx, engine):
    persist_agent_message(ctx, "result", "plain")
    with engine.connect() as conn:
        row = conn.execute(select(messages)).one()
    assert row.content_text == "plain"
    assert json.loads(row.content_json) == {"kind": "result", "text": "plain"}


def test_hard_deleted_session_drops_index_rows_without_waiting_for_maintenance(ctx, engine):
    sid = ctx.platform_specific["agent_session_id"]
    with engine.begin() as conn:
        store.record(conn, message_id="gone", session_id=sid, envelope={"subject": "x"}, created_at="2026-01-01")
        sessions_service._delete_agent_session_rows(
            conn, select(agent_sessions.c.id).where(agent_sessions.c.id == sid),
            reclaim_mode=sessions_service.RECLAIM_PAUSE, reclaim_reason=None,
        )
        assert conn.execute(select(agent_sessions.c.id)).first() is None
        assert conn.execute(select(session_envelopes)).first() is None


def test_maintenance_advances_past_a_live_page_and_expires_only_old_closes(ctx, engine, monkeypatch):
    monkeypatch.setattr(store, "DELETE_BATCH_ROWS", 1)
    live = _mirror(ctx, '<envelope subject="live"/>')
    sid = ctx.platform_specific["agent_session_id"]
    with engine.begin() as conn:
        for name, closed in (("orphan", None), ("old", "2026-01-01"), ("recent", "2026-12-19")):
            conn.execute(session_envelopes.insert().values(
                message_id=name, session_id=sid, subject=name, subject_key=name, expects="reply",
                when_="today", created_at="9999-01-01" if not closed else closed, closed_at=closed,
            ))
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    cursor = store.maintain(engine, now=now)
    assert cursor[1] == live
    with engine.connect() as conn:
        assert set(conn.execute(select(session_envelopes.c.message_id)).scalars()) == {live, "orphan", "recent"}
    cursor = store.maintain(engine, now=now, cursor=cursor)
    assert store.maintain(engine, now=now, cursor=cursor) is None
    with engine.connect() as conn:
        assert set(conn.execute(select(session_envelopes.c.message_id)).scalars()) == {live, "recent"}


def test_migration_up_and_down_preserves_the_additive_boundary(engine, tmp_path):
    path = tmp_path / "state" / "vibe.sqlite"
    command.downgrade(migrations.alembic_config(path), "20261220_0127")
    with engine.connect() as conn:
        assert not conn.exec_driver_sql("PRAGMA table_info(session_envelopes)").all()
    command.upgrade(migrations.alembic_config(path), "head")
    with engine.connect() as conn:
        assert {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(session_envelopes)")} == set(session_envelopes.c.keys())


def test_author_close_seeks_each_subject_instead_of_scanning_the_sessions_open_history(engine):
    # Read-order indexes alone leave subject_key as a filter. Explain the actual
    # two-key UPDATE emitted by the writer, not a hand-maintained approximation.
    statements = []
    with engine.begin() as conn:
        @event.listens_for(conn, "before_cursor_execute")
        def capture(_conn, _cursor, sql, params, _context, _many):
            if sql.startswith("UPDATE session_envelopes "):
                statements.append((sql, params))

        store.record(conn, session_id="s", message_id="m", created_at="2026-12-20T00:00:00Z",
                     envelope={"subject": "Next", "closes": "Old"})
        [(sql, params)] = statements
        plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all()
    details = " ".join(row[3] for row in plan)
    assert "SEARCH session_envelopes USING INDEX ix_session_envelopes_open_subject" in details.replace("COVERING ", "")
    assert "session_id=? AND closed_at=? AND subject_key=? AND created_at<?" in details


@pytest.mark.parametrize("predicate, index", [
    ("session_id = 's' AND closed_at IS NULL", "ix_session_envelopes_open_session"),
    ("closed_at IS NULL", "ix_session_envelopes_open"),
    ("closed_at IS NULL AND (created_at, message_id) > ('2026', 'm')", "ix_session_envelopes_open"),
])
def test_open_pages_seek_without_sorting_history(engine, predicate, index):
    with engine.connect() as conn:
        plan = conn.exec_driver_sql(
            f"EXPLAIN QUERY PLAN SELECT message_id FROM session_envelopes WHERE {predicate} "
            "ORDER BY created_at, message_id LIMIT 500"
        ).all()
    details = " ".join(row[3] for row in plan)
    assert "SEARCH" in details and index + " " in details and "TEMP B-TREE" not in details
