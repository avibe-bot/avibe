"""The existing failure Message is the live, cancellable quota ending."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from importlib import import_module
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy import event, select

from core import inbox_events, internal_server, message_mirror
from storage import message_deliveries as store
from storage import messages_service, quota_continuations as quota
from storage.models import messages
from tests.test_quota_continuation import SID, _claim, _cut, _evidence, _observe
from tests.test_session_delivery_fsm import _activate, _context, _fsm_schema_template, managers  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import internal_client
from vibe.i18n import t


def _notice(engine, turn_id, *, failure_id="backend-event"):
    with engine.begin() as conn:
        return messages_service.append(
            conn, session_id=SID, scope_id=None, platform="avibe", author="agent", source="agent",
            message_type="notify", text="original failure", metadata={
                "event": "backend_failure", "turn_id": turn_id, "failure_id": failure_id,
            },
        )


def _read(engine, row):
    with engine.connect() as conn:
        return messages_service.get_message(conn, row["id"], session_id=SID)


@pytest.fixture
def updates(monkeypatch):
    rows = []
    monkeypatch.setattr(inbox_events.bus, "publish", lambda event, row: rows.append(row) if event == "message.updated" else None)
    return rows


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("trusted", [False, True])
def test_notice_before_terminal_is_projected_after_commit_and_plain_after_stop(managers, updates, language, trusted, monkeypatch):
    gate, _, engine, other, _ = managers
    turn, _ = asyncio.run(_activate(gate))
    original = _notice(engine, turn)
    assert not updates and "quota_continuation" not in original["content"]
    boundary = datetime(2033, 7, 7, 3, 5, tzinfo=timezone.utc)
    clock = Mock(wraps=datetime)
    monkeypatch.setattr("storage.quota_notices.datetime", clock)
    clock.now.return_value = boundary - timedelta(microseconds=1)
    reset = boundary.astimezone()
    instant = "2033-07-07T03:05:00Z"
    _cut(gate, turn, notice_language=language, reset_at=instant if trusted else None,
         stream_started=True, model_output_possible=True)
    live, = updates
    assert live == _read(other, original)
    with other.connect() as conn:
        owner = quota.pending(conn, SID)
        stored = conn.execute(select(messages.c.content_text, messages.c.content_json).where(messages.c.id == original["id"])).one()
        assert stored.content_text == "original failure" and "quota_continuation" not in json.loads(stored.content_json)
    field = {"id": owner["id"], "state": "pending", "cut_turn_id": turn, "source": "Fixture", "since": quota.cuts(owner)[-1]["at"]}
    if trusted:
        field["reset_at"] = instant
    assert live["content"]["quota_continuation"] == field
    key = "modelHub.recovery.quota_continue" + ("_reset" if trusted else "")
    expected = t(key, language, source="Fixture", month=reset.month if language == "zh" else reset.strftime("%b"),
                 day=reset.day, time=reset.strftime("%H:%M"))
    assert live["text"] == live["content"]["text"] == expected and expected != key
    if trusted:
        with other.connect() as conn:
            assert messages_service.get_inbox_session(conn, SID)["preview_text"] == expected
        field.pop("reset_at")
        untimed = t("modelHub.recovery.quota_continue", language, source="Fixture")
        for now in (boundary, boundary + timedelta(hours=1)):
            clock.now.return_value = now
            current = _read(other, original)
            assert current["content"]["quota_continuation"] == field
            assert current["text"] == current["content"]["text"] == untimed
            with other.connect() as conn:
                assert messages_service.get_inbox_session(conn, SID)["preview_text"] == untimed
                assert messages_service.find_in_session(conn, session_id=SID, query=untimed)["total"] == 1
    assert asyncio.run(gate.cancel(SID))["ok"]
    assert len(updates) == 2 and updates[-1] == _read(other, original)
    plain = t("modelHub.recovery.quota", language, source="Fixture")
    assert updates[-1]["text"] == updates[-1]["content"]["text"] == plain != original["text"]
    assert "quota_continuation" not in updates[-1]["content"]


def test_elapsed_reset_with_real_clock_keeps_the_pending_notice_and_preview(managers, updates):
    # A mocked now() accepting any arguments misses a naive/aware comparison failure.
    gate, _, engine, other, _ = managers
    turn, _ = asyncio.run(_activate(gate))
    original = _notice(engine, turn)
    elapsed = datetime.now(timezone.utc) - timedelta(seconds=5)
    _cut(gate, turn, notice_language="en", reset_at=elapsed.isoformat())
    current = _read(other, original)
    expected = t("modelHub.recovery.quota_continue", "en", source="Fixture")
    assert current["text"] == current["content"]["text"] == expected
    field = current["content"]["quota_continuation"]
    assert field["state"] == "pending" and "reset_at" not in field
    with other.connect() as conn:
        assert messages_service.get_inbox_session(conn, SID)["preview_text"] == expected


def test_late_notice_join_and_consumption_move_one_action(managers, updates, monkeypatch):
    gate, _, engine, other, _ = managers
    first, _ = asyncio.run(_activate(gate))
    _cut(gate, first)
    early = _notice(engine, first)
    owner = early["content"]["quota_continuation"]["id"]
    monkeypatch.setattr(message_mirror, "get_cached_sqlite_engine", lambda: engine)
    later = message_mirror.persist_agent_message(_context(), "notify", "original failure", metadata={
        "event": "backend_failure", "turn_id": first, "failure_id": "newer",
    })
    assert later and later["type"] == "notify" and later["session_id"] == SID
    assert updates[-1] == _read(other, early)
    assert "quota_continuation" not in updates[-1]["content"]
    assert later["content"]["quota_continuation"]["id"] == owner
    second, _ = asyncio.run(_activate(gate, text="different message"))
    new = _notice(engine, second)
    assert "quota_continuation" not in new["content"]
    _cut(gate, second)
    restored, pending = updates[-2:]
    assert restored["id"] == later["id"] and "quota_continuation" not in restored["content"]
    assert pending["id"] == new["id"] and pending["content"]["quota_continuation"]["cut_turn_id"] == second
    assert pending["content"]["quota_continuation"]["id"] == owner
    trial = _claim(gate, _observe(gate))
    assert _read(other, new)["content"]["quota_continuation"]["id"] == owner
    context = _context()
    context.platform_specific["turn_token"] = trial
    gate.on_native_start(context, backend="codex", runtime_key="runtime", runtime_turn_id="active")
    with engine.connect() as conn:
        assert store.get_delivery(conn, owner)["state"] == "accepted"
    assert updates[-1] == _read(other, new) and updates[-1]["text"] == pending["text"]
    assert "quota_continuation" not in updates[-1]["content"]
    assert not quota.cancel_queued(engine, SID, owner)


def test_exact_cancel_over_web_and_controller_repeat_stale_and_unavailable(managers, updates, monkeypatch):
    from core.control_ipc import ControlIpcClientEndpoint
    from tests.test_internal_server import _build_controller_double
    from vibe import ui_server

    gate, ipc_gate, engine, other, _ = managers
    controller = _build_controller_double()
    controller.session_turns = ipc_gate
    monkeypatch.setattr(inbox_events, "_CONTROLLER_PROCESS", False)
    monkeypatch.setattr(internal_server, "get_cached_sqlite_engine", lambda: engine)
    app = internal_server.create_app(controller)
    monkeypatch.setattr(internal_client, "_resolve_endpoint_async", AsyncMock(return_value=ControlIpcClientEndpoint("unix")))
    monkeypatch.setattr(ui_server, "_projects_engine", lambda: engine)
    monkeypatch.setattr(internal_client, "_async_transport", lambda _: httpx.ASGITransport(app=app))
    client = ui_server.app.test_client()
    headers = csrf_headers(client)

    def post(owner):
        return client.post(f"/api/sessions/{SID}/quota-continuations/{owner}/cancel", headers=headers)

    turn, _ = asyncio.run(_activate(gate))
    notice = _notice(engine, turn)
    _cut(gate, turn)
    owner = _observe(gate).delivery_id
    with monkeypatch.context() as unavailable:
        unavailable.setattr(internal_client, "cancel_quota_continuation", AsyncMock(side_effect=internal_client.InternalServerUnavailable))
        assert post(owner).status_code == 503
    assert post("wrong").status_code == 409
    assert _observe(gate).delivery_id == owner
    # The Workbench Cancel on a wait is a person's Stop control, like its Stop button.
    actors, cancel_queued = [], quota.cancel_queued
    monkeypatch.setattr(quota, "cancel_queued", lambda *a, **k: actors.append(k.get("stopped_by")) or cancel_queued(*a, **k))
    for _ in range(2):
        response = post(owner)
        assert response.status_code == 200 and response.get_json() == {"ok": True, "status": "canceled"}
    assert actors == ["person"] * 2
    assert len(updates) == 2 and updates[-1] == _read(other, notice)
    assert updates[-1]["id"] == notice["id"] and updates[-1]["text"] == "Fixture quota used up."
    assert "quota_continuation" not in updates[-1]["content"]
    next_turn, _ = asyncio.run(_activate(gate))
    _cut(gate, next_turn)
    successor = _observe(gate).delivery_id
    assert successor != owner and post(owner).status_code == 409 and _observe(gate).delivery_id == successor
    trial = _claim(gate, _observe(gate))
    context = _context()
    context.platform_specific["turn_token"] = trial
    gate.on_native_start(context, backend="codex", runtime_key="active", runtime_turn_id="running")
    assert post(successor).status_code == 409
    with other.connect() as conn:
        assert store.get_delivery(conn, successor)["state"] == "accepted"
        assert store.active_turn(conn, SID)["id"] == trial


@pytest.mark.parametrize("reason", ["claimed_stop", "superseded", "denied"])
def test_retirement_without_materialization_clears_the_live_ending(managers, updates, reason):
    gate, recovery, engine, other, _ = managers
    turn, _ = asyncio.run(_activate(gate))
    original = _notice(engine, turn)
    if reason == "denied":
        with engine.begin() as conn:
            source = store.get_turn(conn, turn)["initial_delivery_id"]
            conn.execute(messages.update().where(messages.c.id == source).values(
                metadata_json=json.dumps({"resource_user_context": {"source": "remote", "can_chat": False}}),
            ))
    _cut(gate, turn)
    seen = _observe(recovery)
    if reason == "claimed_stop":
        assert _claim(recovery, seen)
        assert asyncio.run(recovery.cancel(SID))["ok"]
    else:
        if reason == "superseded":
            later, _ = asyncio.run(_activate(gate, text="other work"))
            gate._terminalize_durable_turn(later, "completed", settled_by="result", evidence_kind="terminal_result")
            assert "quota_continuation" not in _read(other, original)["content"]
            with engine.connect() as conn:
                assert quota.pending(conn, SID)  # The next scan has not retired the stale marker yet.
        assert not _claim(gate, seen)
    assert len(updates) == 2 and updates[-1] == _read(other, original)
    assert updates[-1]["text"] == "Fixture quota used up." and "quota_continuation" not in updates[-1]["content"]


def test_pending_text_is_searchable_and_is_the_inbox_preview_until_stop(managers, updates):
    gate, _, engine, other, _ = managers
    turn, _ = asyncio.run(_activate(gate))
    original = _notice(engine, turn)
    _cut(gate, turn, reset_at="2033-07-07T03:05:00")
    live = _read(other, original)
    assert "reset_at" not in live["content"]["quota_continuation"]
    with engine.begin() as conn:
        conn.execute(messages.update().where(messages.c.id == original["id"]).values(content_json=json.dumps({
            "text": original["text"], "quota_continuation": {"id": "not-an-owner"},
        })))
    for pending in (True, False):
        if not pending:
            assert asyncio.run(gate.cancel(SID))["ok"]
        expected = live["text"] if pending else "Fixture quota used up."
        with other.connect() as conn:
            for query, count in (("continues by itself", int(pending)), (original["text"], 0), (expected, 1)):
                assert messages_service.find_in_session(conn, session_id=SID, query=query)["total"] == count
            assert messages_service.get_inbox_session(conn, SID)["preview_text"] == expected
        assert ("quota_continuation" in _read(other, original)["content"]) is pending


def test_withdrawn_preview_uses_the_preceding_cut_and_preserves_detail(managers, updates):
    gate, _, engine, other, _ = managers
    tid, _ = asyncio.run(_activate(gate))
    original = _notice(engine, tid)
    detail = "private provider reason"
    with engine.begin() as conn:
        conn.execute(messages.update().where(messages.c.id == original["id"]).values(
            metadata_json=json.dumps({**original["metadata"], "local_error_detail": detail})))
    _cut(gate, tid, stream_started=True, model_output_possible=True)
    assert asyncio.run(gate.cancel(SID))["ok"]
    with engine.begin() as conn:
        latest = messages_service.append(conn, session_id=SID, scope_id=None, platform="avibe", author="agent",
                                         source="agent", message_type="result", text="withdrawn answer")
        assert messages_service.get_inbox_session(conn, SID)["preview_text"] == "withdrawn answer"
        conn.execute(messages.update().where(messages.c.id == latest["id"]).values(
            content_text="", content_json=json.dumps({"withdrawn": True})))
    with other.connect() as conn:
        assert messages_service.get_inbox_session(conn, SID)["preview_text"] == "Fixture quota used up."
        row = messages_service.get_message(conn, original["id"], include_local_error_detail=True)
        assert row["metadata"]["local_error_detail"] == detail and detail not in row["text"]
        assert "local_error_detail" not in messages_service.get_message(conn, original["id"])["metadata"]


def test_failed_wait_lookup_keeps_the_stored_notice_and_preview(managers, updates, monkeypatch, caplog):
    gate, _, engine, other, _ = managers
    turn, _ = asyncio.run(_activate(gate))
    original = _notice(engine, turn)
    _cut(gate, turn)
    assert _read(other, original)["content"]["quota_continuation"]
    monkeypatch.setattr(quota, "pending", Mock(side_effect=RuntimeError("private fault")))
    current = _read(other, original)
    assert current["text"] == original["text"] and "quota_continuation" not in current["content"]
    with other.connect() as conn:
        assert messages_service.get_inbox_session(conn, SID)["preview_text"] == original["text"]
        assert messages_service.find_in_session(conn, session_id=SID, query=original["text"])["total"] == 1
    assert "private fault" not in caplog.text


def test_only_the_linked_failure_is_projected_and_lookups_are_by_turn(managers, updates):
    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        conn.exec_driver_sql(import_module("storage.alembic.versions.20261012_0064_messages_turn_id_index").CREATE_INDEX_SQL)
    plans = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT") and "json_valid(metadata_json)" in statement and "messages.author" in statement:
            plans.extend(row[3] for row in cursor.connection.execute("EXPLAIN QUERY PLAN " + statement, parameters))

    turn, _ = asyncio.run(_activate(gate))
    linked = _notice(engine, turn)
    unrelated = _notice(engine, turn, failure_id="unrelated")
    gate._terminalize_durable_turn(turn, "failed", settled_by="result", evidence_kind="terminal_result", evidence={
        **_evidence(), "output_provenance": {"turn_failure_notification": {"failure_id": "backend-event"}},
    })
    live, = updates
    assert live["id"] == linked["id"] and live["content"]["quota_continuation"]["cut_turn_id"] == turn
    assert "quota_continuation" not in _read(engine, unrelated)["content"]
    assert _read(engine, unrelated)["text"] == "original failure"
    assert plans and all("SEARCH messages USING INDEX ix_messages_turn_id" in plan for plan in plans), plans
