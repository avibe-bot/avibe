from __future__ import annotations

import json
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import select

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


def test_envelope_parser_code_examples_malformed_and_two_lines_stay_visible():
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


def test_envelope_parser_normalizes_fallbacks_and_cuts_subject():
    subject = "  " + "x " * 100 + "\x00  "
    parsed = process_reply(
        f'<envelope subject="{subject}" expects="later" when="soon" replaces=" old   title "/>'
    )
    assert parsed.envelope["subject"] == ("x " * 100).strip()[:120]
    assert parsed.envelope["expects"] == "reply"
    assert parsed.envelope["when"] == "whenever"
    assert parsed.envelope["replaces"] == "old title"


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
    second = process_reply('Changed ask\n<envelope subject="New question" replaces="First question"/>')
    persist_agent_message(ctx, "result", second.text, envelope=second.envelope)
    withdrawn = process_reply('Withdraw\n<envelope subject="New question" expects="none"/>')
    persist_agent_message(ctx, "result", withdrawn.text, envelope=withdrawn.envelope)

    engine = create_sqlite_engine()
    with engine.connect() as conn:
        rows = conn.execute(
            select(messages).where(messages.c.session_id == session_id, messages.c.author == "agent")
        ).mappings().all()
        envelopes = conn.execute(
            select(session_envelopes).where(session_envelopes.c.session_id == session_id)
        ).mappings().all()

    assert [row["content_text"] for row in rows] == ["Ask now", "Changed ask", "Withdraw"]
    assert json.loads(rows[0]["content_json"])["envelope"]["subject"] == "First question"
    assert len(envelopes) == 2
    assert envelopes[0]["closed_by"] == "superseded"
    assert envelopes[1]["closed_by"] == "withdrawn"
    assert all(row["closed_at"] is not None for row in envelopes)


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
