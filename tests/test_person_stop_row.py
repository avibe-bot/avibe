"""A person's Stop leaves one quiet row for the page; nothing else reads it, and it never holds up the Stop."""

import asyncio
import json

import pytest
from sqlalchemy import select

from core.backend_failure_retry import has_newer_work
from storage import message_deliveries as store, messages_service, person_stop
from storage.agent_activity_service import list_turn_groups
from storage.models import messages, session_turns, state_meta
from tests.test_partner_topic_steer_order import _steer
from tests.test_partner_topic_talk import (  # noqa: F401
    accept, create, main_delivery, management_http, partner, send, start, talk,
)
from tests.test_person_stop import _stop
from tests.test_session_delivery_fsm import _activate, _fsm_schema_template, managers  # noqa: F401
from vibe.message_types import types_with

SID = "ses_fsm"


def _rows(conn):
    return conn.execute(select(messages).where(messages.c.type == person_stop.STOPPED_TYPE)).mappings().all()


def _visible(conn, sid):
    return (
        messages_service.list_session_messages(conn, session_id=sid, types=messages_service.TRANSCRIPT_TYPES, tail=True),
        messages_service.unread_counts_by_session(conn), messages_service.get_inbox_session(conn, sid),
        messages_service.search_messages(conn, query="primary"), list_turn_groups(conn, session_id=sid),
        store.turn_last_reply(conn, conn.scalar(select(session_turns.c.id))),
    )


def test_one_row_that_no_released_reader_shows(managers):
    gate, _, engine, _, _ = managers
    tid, _ = asyncio.run(_activate(gate))
    with engine.begin() as conn:
        messages_service.append(conn, scope_id=None, session_id=SID, platform="avibe", author="agent",
                                message_type="assistant", text="Looking.", metadata={"turn_id": tid})
        turn = _stop(conn, tid)
        for late in ("completed", "canceled"):  # A second or late ending, also what recovery would write.
            assert not store.terminalize_turn(conn, tid, outcome=late, settled_by="stopped", evidence_kind="late")["changed"]
        row, = _rows(conn)
        shown = _visible(conn, SID)
        assert not has_newer_work(conn, turn)
        conn.execute(messages.delete().where(messages.c.id == row["id"]))
        assert _visible(conn, SID) == shown
    assert person_stop.STOPPED_TYPE not in {*types_with("transcript"), *types_with("searchable"), *types_with("webPush")}
    assert (row["session_id"], row["author"], row["scope_id"]) == (SID, "system", None)
    # No sentence to show, search or hand to a model, and no place in its context.
    assert row["content_text"] is None and row["content_json"] == "{}" and row["context_seq"] is None
    assert json.loads(row["metadata_json"]) == {"stopped_turn_id": tid} and row["read_at"]
    assert row["created_at"] >= turn["terminal_at"]


@pytest.mark.parametrize("outcome,settled_by,control", [
    ("completed", None, {}), ("failed", "result", {}), ("canceled", "agent_run_canceled", {}), ("canceled", "stopped", {}),
    ("canceled", "backend_refresh", {}),
    ("canceled", "stopped", {"control_mode": "replace", "control_receipt_json": '{"origin":"person_stop"}'}),
    ("completed", None, {"control_mode": "stop_only", "control_receipt_json": '{"origin":"person_stop"}'}),
])
def test_other_endings_leave_no_row(managers, outcome, settled_by, control):
    gate, _, engine, _, _ = managers
    tid, _ = asyncio.run(_activate(gate))
    with engine.connect() as conn:
        if control.get("control_mode") == "replace":
            conn.exec_driver_sql("PRAGMA ignore_check_constraints=ON")
        if control:
            conn.execute(session_turns.update().where(session_turns.c.id == tid).values(
                control_state="waiting_terminal", control_receipt_outcome="accepted", **control))
        assert store.terminalize_turn(conn, tid, outcome=outcome, settled_by=settled_by, evidence_kind="fixture")["changed"]
        assert not _rows(conn)


def test_a_failed_row_never_undoes_the_stop(managers, caplog):
    gate, _, engine, _, _ = managers
    tid, _ = asyncio.run(_activate(gate))
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER no_mark BEFORE INSERT ON messages WHEN NEW.type = 'turn_stopped' "
                             "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
    with engine.begin() as conn:
        assert _stop(conn, tid)["terminal_outcome"] == "canceled"
    with engine.connect() as conn:
        assert store.get_turn(conn, tid)["state"] == "terminal" and not _rows(conn)
        # The line the model reads has a step of its own.
        assert conn.scalar(select(state_meta.c.key).where(state_meta.c.key == f"pending_stop:{SID}"))
    assert caplog.text.count("Stop mark failed") == 1


@pytest.mark.parametrize("speaks", [False, True], ids=["answers", "speaks_by_sending"])
@pytest.mark.parametrize("opened_by", ["topic", "chat", "topic_then_chat", "chat_then_topic"])
def test_only_a_partner_that_speaks_by_sending_tells_of_a_stopped_private_topic(talk, opened_by, speaks):  # noqa: F811
    """Its main chat gets the one row, also when only a topic was in the Turn. No topic gets one."""
    engine, owner, wakes = talk
    send(owner, create(owner, "main"))
    chat = main_delivery(engine)
    first, second = (wakes[0], chat) if opened_by.startswith("topic") else (chat, wakes[0])
    tid = start(engine, [first])
    with engine.begin() as conn:
        assert accept(conn, tid)
        if speaks:
            conn.exec_driver_sql("""UPDATE session_turns SET terminal_evidence_json=
                json_set(coalesce(terminal_evidence_json,'{}'),'$.speaks_by_send',json('true')) WHERE id=?""", (tid,))
    if "then" in opened_by:
        _steer(engine, second, tid, 1)
    with engine.begin() as conn:
        assert _stop(conn, tid)["terminal_outcome"] == "canceled"
        assert [row["session_id"] for row in _rows(conn)] == (
            ["ses_main"] if speaks or opened_by == "chat" else [])
