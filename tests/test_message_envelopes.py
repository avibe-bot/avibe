from __future__ import annotations

import json
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import select

from core.message_dispatcher import ConsolidatedMessageDispatcher
from core.message_mirror import persist_agent_message
from core.reply_enhancer import process_reply
from modules.im import MessageContext
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import messages, session_envelopes
from storage import migrations


@pytest.fixture()
def isolated_state(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    yield tmp_path


def test_envelope_parser_strips_three_button_placements_and_keeps_buttons():
    cases = (
        'body\n<envelope subject="x"/>',
        'body\n<envelope subject="x"/>\n---\n[Yes] | [No]',
        'body\n---\n[Yes] | [No]\n<envelope subject="x"/>',
    )
    for source in cases:
        parsed = process_reply(source)
        assert parsed.text == "body"
        expected_buttons = ["Yes", "No"] if "---" in source else []
        assert [button.text for button in parsed.buttons] == expected_buttons
        assert parsed.envelope == {"subject": "x", "expects": "reply", "when": "whenever"}


def test_envelope_parser_accepts_crlf_and_keeps_code_examples_malformed_and_two_lines_visible():
    parsed = process_reply('body\r\n<envelope subject="x"/>\r\n')
    assert parsed.text == "body"
    assert parsed.envelope == {"subject": "x", "expects": "reply", "when": "whenever"}

    code = process_reply("```\n<envelope subject=\"code\"/>\n```")
    assert code.envelope is None
    assert "<envelope" in code.text

    for source in (
        'body\n<envelope expects="reply"/>',
        'body\n<envelope subject="broken"',
        'body\n<envelope subject="one"/>\n<envelope subject="two"/>',
    ):
        parsed = process_reply(source)
        assert parsed.envelope is None
        assert parsed.text == source


def test_envelope_parser_supports_closes_only_and_open_plus_close():
    only_close = process_reply('body\n<envelope closes="Old question"/>')
    assert only_close.text == "body"
    assert only_close.envelope == {
        "closes": "Old question",
        "expects": "reply",
        "when": "whenever",
    }
    both = process_reply(
        'body\n<envelope subject="New question" closes="Old question" expects="read"/>'
    )
    assert both.envelope == {
        "subject": "New question",
        "closes": "Old question",
        "expects": "read",
        "when": "whenever",
    }


def test_envelope_parser_normalizes_fallbacks_and_cuts_values():
    subject = "  " + "x " * 100 + "\x00  "
    parsed = process_reply(
        f'<envelope subject="{subject}" expects="none" when="soon" closes=" old   title "/>'
    )
    assert parsed.envelope["subject"] == ("x " * 100).strip()[:120]
    assert parsed.envelope["expects"] == "reply"
    assert parsed.envelope["when"] == "whenever"
    assert parsed.envelope["closes"] == "old title"

    malformed = process_reply('body\n<envelope expects="reply" when="today"/>')
    assert malformed.envelope is None
    assert malformed.text == 'body\n<envelope expects="reply" when="today"/>'


def _session_context(tmp_path: Path) -> tuple[MessageContext, str]:
    from tests.test_ui_session_stream import _make_session

    _scope_id, session_id = _make_session(tmp_path)
    return MessageContext(
        user_id="owner",
        channel_id="proj_stream",
        platform="avibe",
        message_id=None,
        platform_specific={"agent_session_id": session_id},
    ), session_id


def test_persisted_envelope_stores_clean_text_content_and_write_time_closure(isolated_state):
    ctx, session_id = _session_context(isolated_state)
    first = process_reply('Ask now\n<envelope subject="First question" when="today"/>')
    persist_agent_message(ctx, "result", first.text, envelope=first.envelope)
    second = process_reply('Changed ask\n<envelope subject="New question" closes="First question"/>')
    persist_agent_message(ctx, "result", second.text, envelope=second.envelope)
    close_only = process_reply('<envelope closes="New question"/>')
    from storage import session_envelopes as envelope_store
    with create_sqlite_engine().begin() as conn:
        envelope_store.record(
            conn,
            message_id=None,
            session_id=session_id,
            envelope=close_only.envelope,
            created_at="2026-12-20T10:00:00.000000Z",
        )

    engine = create_sqlite_engine()
    with engine.connect() as conn:
        rows = conn.execute(
            select(messages).where(messages.c.session_id == session_id, messages.c.author == "agent")
        ).mappings().all()
        envelopes = conn.execute(
            select(session_envelopes)
            .where(session_envelopes.c.session_id == session_id)
            .order_by(session_envelopes.c.created_at, session_envelopes.c.message_id)
        ).mappings().all()

    assert [row["content_text"] for row in rows] == ["Ask now", "Changed ask"]
    assert json.loads(rows[0]["content_json"])["envelope"]["subject"] == "First question"
    assert json.loads(rows[1]["content_json"])["envelope"]["closes"] == "First question"
    assert len(envelopes) == 2
    assert envelopes[0]["closed_by"] == "author"
    assert envelopes[0]["closed_by_message_id"] == rows[1]["id"]
    assert envelopes[1]["closed_by"] == "author"
    assert envelopes[1]["closed_by_message_id"] is None
    assert all(row["closed_at"] is not None for row in envelopes)


def test_closes_unknown_or_closed_subject_is_ignored_and_same_subject_supersedes(isolated_state):
    ctx, session_id = _session_context(isolated_state)
    from storage import session_envelopes as envelope_store
    first = process_reply('<envelope subject="Same"/>')
    persist_agent_message(ctx, "result", "one", envelope=first.envelope)
    second = process_reply('<envelope subject="Same" closes="Missing"/>')
    persist_agent_message(ctx, "result", "two", envelope=second.envelope)
    third = process_reply('<envelope closes="Same"/>')
    with create_sqlite_engine().begin() as conn:
        envelope_store.record(
            conn, message_id=None, session_id=session_id, envelope=third.envelope,
            created_at="2026-12-20T10:00:01.000000Z",
        )
    with create_sqlite_engine().connect() as conn:
        rows = conn.execute(select(session_envelopes).where(session_envelopes.c.session_id == session_id).order_by(session_envelopes.c.created_at)).mappings().all()
    assert len(rows) == 2
    assert rows[0]["closed_by"] == "author"
    assert rows[0]["closed_by_message_id"] == rows[1]["message_id"]
    assert rows[1]["closed_at"] is not None


def test_envelope_only_closure_creates_no_message_row(isolated_state):
    ctx, session_id = _session_context(isolated_state)
    first = process_reply('<envelope subject="Old"/>')
    persist_agent_message(ctx, "result", "open", envelope=first.envelope)
    close_only = process_reply('<envelope closes="Old"/>')
    from storage import session_envelopes as envelope_store
    with create_sqlite_engine().begin() as conn:
        envelope_store.record(
            conn, message_id=None, session_id=session_id, envelope=close_only.envelope,
            created_at="2026-12-20T10:00:02.000000Z",
        )
    with create_sqlite_engine().connect() as conn:
        messages_rows = conn.execute(select(messages).where(messages.c.session_id == session_id)).all()
        envelope_row = conn.execute(select(session_envelopes).where(session_envelopes.c.subject_key == "old")).mappings().one()
    assert len(messages_rows) == 1
    assert envelope_row["closed_by"] == "author"
    assert envelope_row["closed_by_message_id"] is None


@pytest.mark.asyncio
async def test_dispatcher_envelope_only_closure_is_silent_on_web(isolated_state):
    from tests.test_reply_enhancer_platform import _StubController

    ctx, session_id = _session_context(isolated_state)
    first = process_reply('<envelope subject="Old"/>')
    persist_agent_message(ctx, "result", "open", envelope=first.envelope)
    controller = _StubController("avibe")
    dispatcher = ConsolidatedMessageDispatcher(controller)

    await dispatcher.emit_agent_message(ctx, "result", '<envelope closes="Old"/>')

    engine = create_sqlite_engine()
    with engine.connect() as conn:
        messages_rows = conn.execute(select(messages).where(messages.c.session_id == session_id)).mappings().all()
        envelope_row = conn.execute(select(session_envelopes).where(session_envelopes.c.subject_key == "old")).mappings().one()
    assert [row["content_text"] for row in messages_rows] == ["open"]
    assert controller.im_client.sent_messages == []
    assert controller.im_client.sent_button_messages == []
    assert envelope_row["closed_by"] == "author"
    assert envelope_row["closed_by_message_id"] is None


@pytest.mark.asyncio
async def test_im_chunking_removes_envelope_before_each_chunk():
    from tests.test_reply_enhancer_platform import _StubController

    controller = _StubController("telegram")
    dispatcher = ConsolidatedMessageDispatcher(controller)
    context = MessageContext(user_id="owner", channel_id="C1", platform="telegram")
    body = "chunk body " * 900

    await dispatcher.emit_agent_message(
        context,
        "result",
        body + '\n<envelope subject="Chunk ask" when="today"/>',
    )

    assert len(controller.im_client.sent_messages) > 1
    assert all("<envelope" not in text for _channel, text, _mode in controller.im_client.sent_messages)
    assert "chunk body" in controller.im_client.sent_messages[0][1]


@pytest.mark.asyncio
async def test_envelope_with_buttons_is_not_content_free():
    from tests.test_reply_enhancer_platform import _StubController

    controller = _StubController("telegram")
    dispatcher = ConsolidatedMessageDispatcher(controller)
    context = MessageContext(user_id="owner", channel_id="C1", platform="telegram")

    await dispatcher.emit_agent_message(
        context,
        "result",
        '<envelope subject="Choose"/>\n---\n[Yes] | [No]',
    )

    assert len(controller.im_client.sent_button_messages) == 1
    assert controller.im_client.sent_button_messages[0][1].strip() == "---\n[Yes] | [No]"


def test_message_without_envelope_keeps_content_shape(isolated_state):
    ctx, _session_id = _session_context(isolated_state)
    persist_agent_message(ctx, "result", "plain")
    engine = create_sqlite_engine()
    with engine.connect() as conn:
        row = conn.execute(select(messages).where(messages.c.author == "agent")).mappings().one()
    assert row["content_text"] == "plain"
    assert json.loads(row["content_json"]) == {"kind": "result", "text": "plain"}


def test_migration_up_and_down_preserves_the_additive_boundary(isolated_state):
    path = isolated_state / "state" / "vibe.sqlite"
    command.downgrade(migrations.alembic_config(path), "20261220_0127")
    with create_sqlite_engine(path).connect() as conn:
        assert conn.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_envelopes'"
        ).scalar() is None
    command.upgrade(migrations.alembic_config(path), "head")
    with create_sqlite_engine(path).connect() as conn:
        assert conn.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_envelopes'"
        ).scalar() == 1
        columns = [row[1] for row in conn.exec_driver_sql("PRAGMA table_info(session_envelopes)")]
    assert "closes" not in columns
    assert "replaces" not in columns
    assert "closed_by_message_id" in columns


def test_envelope_open_indexes_are_used(isolated_state):
    engine = create_sqlite_engine()
    with engine.connect() as conn:
        plans = conn.exec_driver_sql(
            "EXPLAIN QUERY PLAN SELECT message_id FROM session_envelopes "
            "WHERE session_id = ? AND closed_at IS NULL ORDER BY created_at, message_id",
            ("missing",),
        ).fetchall()
    details = " ".join(row[3] for row in plans)
    assert "ix_session_envelopes_open_session" in details
