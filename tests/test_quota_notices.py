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
    instant = "2033-07-07T03:05:00Z"
    _cut(gate, turn, notice_language=language, reset_at=instant if trusted else None,
         stream_started=True, model_output_possible=True)
    live, = updates
    assert live == _read(other, original)
    with other.connect() as conn:
        owner = quota.pending(conn, SID)
        stored = conn.execute(select(messages.c.content_text, messages.c.content_json).where(messages.c.id == original["id"])).one()
        assert stored.content_text == "original failure" and "quota_continuation" not in json.loads(stored.content_json)
        assert "quota_notice" not in json.loads(stored.content_json)
    field = {"id": owner["id"], "state": "pending", "cut_turn_id": turn, "source": "Fixture", "since": quota.cuts(owner)[-1]["at"]}
    notice_field = {"source": "Fixture", "waiting": True}
    if trusted:
        field["reset_at"] = instant
        notice_field["reset_at"] = instant
    assert live["content"]["quota_continuation"] == field
    assert live["content"]["quota_notice"] == notice_field
    key = "modelHub.recovery.quota_continue" + ("_reset" if trusted else "")
    duration = t("modelHub.recovery.quota_duration_few_minutes", language)
    push_expected = t(key, language, source="Fixture", duration=duration)
    untimed = t("modelHub.recovery.quota_continue", language, source="Fixture")
    assert live["text"] == live["content"]["text"] == untimed and push_expected != key
    with other.connect() as conn:
        from storage import quota_notices

        # Push paths use rounded-up relative duration; Web transcript, Inbox preview, and Find stay timeless.
        assert quota_notices.text_by_id(conn, SID)[original["id"]] == push_expected
        assert messages_service.get_message(conn, original["id"], session_id=SID, plain_quota=False)["text"] == push_expected
    if trusted:
        with other.connect() as conn:
            # Inbox preview and Find stay without a time even while reset_at is future.
            assert messages_service.get_inbox_session(conn, SID)["preview_text"] == untimed
            assert messages_service.find_in_session(conn, session_id=SID, query=untimed)["total"] == 1
            assert messages_service.find_in_session(conn, session_id=SID, query=duration)["total"] == 0
        field.pop("reset_at")
        notice_field.pop("reset_at")
        for now in (boundary, boundary + timedelta(hours=1)):
            clock.now.return_value = now
            current = _read(other, original)
            assert current["content"]["quota_continuation"] == field
            assert current["content"]["quota_notice"] == notice_field
            assert current["text"] == current["content"]["text"] == untimed
            with other.connect() as conn:
                assert messages_service.get_inbox_session(conn, SID)["preview_text"] == untimed
                assert messages_service.find_in_session(conn, session_id=SID, query=untimed)["total"] == 1
    assert asyncio.run(gate.cancel(SID))["ok"]
    assert len(updates) == 2 and updates[-1] == _read(other, original)
    plain = t("modelHub.recovery.quota", language, source="Fixture")
    assert updates[-1]["text"] == updates[-1]["content"]["text"] == plain != original["text"]
    assert "quota_continuation" not in updates[-1]["content"]
    assert updates[-1]["content"]["quota_notice"] == {"source": "Fixture", "waiting": False}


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
    # LSYNC-011: all ends of a moved wait must change for an offline reader,
    # not just the one that happened to be on the live event stream.
    def seq(row):
        with other.connect() as conn:
            return conn.exec_driver_sql("SELECT seq FROM sync_changes WHERE entity_id=? AND message_type='notify'",
                                        (row["id"],)).scalar_one()

    early = _notice(engine, first)
    initial = seq(early)
    owner = early["content"]["quota_continuation"]["id"]
    monkeypatch.setattr(message_mirror, "get_cached_sqlite_engine", lambda: engine)
    later = message_mirror.persist_agent_message(_context(), "notify", "original failure", metadata={
        "event": "backend_failure", "turn_id": first, "failure_id": "newer",
    })
    assert later and later["type"] == "notify" and later["session_id"] == SID
    assert updates[-1] == _read(other, early)
    assert seq(early) > initial
    assert "quota_continuation" not in updates[-1]["content"]
    assert later["content"]["quota_continuation"]["id"] == owner
    second, _ = asyncio.run(_activate(gate, text="different message"))
    new = _notice(engine, second)
    assert "quota_continuation" not in new["content"]
    previous, cut = seq(later), seq(new)
    _cut(gate, second)
    assert seq(later) > previous and seq(new) > cut
    restored, pending = updates[-2:]
    assert restored["id"] == later["id"] and "quota_continuation" not in restored["content"]
    assert pending["id"] == new["id"] and pending["content"]["quota_continuation"]["cut_turn_id"] == second
    assert pending["content"]["quota_continuation"]["id"] == owner
    trial = _claim(gate, _observe(gate))
    assert _read(other, new)["content"]["quota_continuation"]["id"] == owner
    context = _context()
    context.platform_specific["turn_token"] = trial
    cut = seq(new)
    gate.on_native_start(context, backend="codex", runtime_key="runtime", runtime_turn_id="active")
    assert seq(new) > cut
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


@pytest.mark.parametrize("reason", ["claimed_stop", "stop_after_success", "denied"])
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
    elif reason == "stop_after_success":
        later, _ = asyncio.run(_activate(gate, text="other work"))
        gate._terminalize_durable_turn(later, "completed", settled_by="result", evidence_kind="terminal_result")
        content = _read(other, original)["content"]
        assert content["quota_continuation"]["id"] == seen.delivery_id and "retry_done" not in content
        assert asyncio.run(recovery.cancel(SID, person_stop=True))["ok"]
        assert not _claim(gate, seen)
    else:
        assert not _claim(gate, seen)
    assert len(updates) == 2 and updates[-1] == _read(other, original)
    assert updates[-1]["text"] == "Fixture quota used up." and "quota_continuation" not in updates[-1]["content"]


def test_pending_text_is_searchable_and_is_the_inbox_preview_until_stop(managers, updates, monkeypatch):
    from storage import topic_list
    from tests.test_topic_list import _event
    from vibe.authorization import instance_owner_context

    gate, _, engine, other, _ = managers
    monkeypatch.setattr('vibe.ui_server._projects_engine', lambda: other)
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
            card = messages_service.get_inbox_session(conn, SID)
            assert card['preview_text'] == expected
            line = topic_list.read_row(conn, instance_owner_context(), SID)['row']['sentence']
            assert line['text'] and expected.startswith(line['text'].removesuffix('…'))
            assert card['summary'] == {'text': line['text']}
            assert _event('inbox.session.updated', card)['sentence'] == line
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


@pytest.mark.parametrize("delta,zh_dur,en_dur", [
    (timedelta(minutes=4), "几分钟后", "in a few minutes"),
    (timedelta(minutes=20), "约 20 分钟后", "in about 20 minutes"),
    (timedelta(minutes=59), "约 1 小时后", "in about an hour"),
    (timedelta(hours=1), "约 1 小时后", "in about an hour"),
    (timedelta(hours=1, minutes=10), "约 2 小时后", "in about 2 hours"),
    (timedelta(hours=23, minutes=30), "约 1 天后", "in about a day"),
    (timedelta(days=1), "约 1 天后", "in about a day"),
    (timedelta(days=3), "约 3 天后", "in about 3 days"),
])
def test_relative_reset_duration_rounds_up_in_both_languages_and_utc_server(monkeypatch, delta, zh_dur, en_dur):
    """Push and room sentences always report rounded-up relative duration, never server clock time."""
    import time as time_mod

    from core.handlers.model_hub.provenance import (
        QuotaNotice,
        TurnOutcomeProjectionInput,
        render_turn_outcome_copy,
    )
    from storage import quota_notices

    now = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    monkeypatch.setattr("core.handlers.model_hub.provenance.datetime", clock)
    monkeypatch.setattr("storage.quota_notices.datetime", clock)
    reset_at = now + delta
    projection = TurnOutcomeProjectionInput(
        outcome="exhausted",
        discriminator="final_supply_state",
        quota_notice=QuotaNotice(source="Claude", reset_at=reset_at),
    )
    # Run under UTC server timezone to verify no clock time leaks in either surface.
    monkeypatch.setenv("TZ", "UTC")
    if hasattr(time_mod, "tzset"):
        time_mod.tzset()
    try:
        assert render_turn_outcome_copy(projection, "zh") == f"Claude 额度已用完，{zh_dur}恢复。"
        assert render_turn_outcome_copy(projection, "en") == f"Claude quota used up. Back {en_dur}."
        assert render_turn_outcome_copy(projection, "zh", include_reset_time=False) == "Claude 额度已用完。"
        assert render_turn_outcome_copy(projection, "en", include_reset_time=False) == "Claude quota used up."
        assert quota_notices.waiting_text({"source_label": "Claude", "notice_language": "zh"}, reset_at) == (
            f"Claude 额度已用完，{zh_dur}恢复，届时自动继续。"
        )
        assert quota_notices.waiting_text({"source_label": "Claude", "notice_language": "en"}, reset_at) == (
            f"Claude quota used up. Back {en_dur}; this Session continues by itself then."
        )
    finally:
        monkeypatch.undo()
        if hasattr(time_mod, "tzset"):
            time_mod.tzset()


def test_past_or_missing_reset_and_plain_quota_notice_fields_for_page(managers, updates, monkeypatch):
    """Plain quota notices expose future reset_at for the page while keeping Inbox preview and Find timeless."""
    from core.handlers.model_hub.provenance import (
        QuotaNotice,
        TurnOutcomeProjectionInput,
        render_turn_outcome_copy,
    )

    now = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)
    prov_clock = Mock(wraps=datetime)
    prov_clock.now.return_value = now
    monkeypatch.setattr("core.handlers.model_hub.provenance.datetime", prov_clock)
    for bad_reset in (None, now, now - timedelta(minutes=5)):
        proj = TurnOutcomeProjectionInput(
            outcome="exhausted",
            discriminator="final_supply_state",
            quota_notice=QuotaNotice(source="Claude", reset_at=bad_reset),
        )
        assert render_turn_outcome_copy(proj, "zh") == "Claude 额度已用完。"
        assert render_turn_outcome_copy(proj, "en") == "Claude quota used up."

    gate, _, engine, other, _ = managers
    boundary = datetime(2033, 7, 7, 3, 5, tzinfo=timezone.utc)
    clock = Mock(wraps=datetime)
    monkeypatch.setattr("storage.quota_notices.datetime", clock)
    clock.now.return_value = boundary - timedelta(hours=1, minutes=10)
    instant = "2033-07-07T03:05:00Z"

    # Canceled wait while reset_at is still future: plain line carries reset_at for the page; preview/find stay untimed.
    turn, _ = asyncio.run(_activate(gate))
    original = _notice(engine, turn)
    _cut(gate, turn, notice_language="zh", reset_at=instant, stream_started=True, model_output_possible=True)
    assert asyncio.run(gate.cancel(SID))["ok"]
    canceled = _read(other, original)
    assert canceled["text"] == "Fixture 额度已用完。"
    assert "quota_continuation" not in canceled["content"]
    assert canceled["content"]["quota_notice"] == {"source": "Fixture", "waiting": False, "reset_at": instant}
    with other.connect() as conn:
        assert messages_service.get_inbox_session(conn, SID)["preview_text"] == "Fixture 额度已用完。"
        assert messages_service.find_in_session(conn, session_id=SID, query="Fixture 额度已用完。")["total"] == 1

    # Non-wait plain quota failure (stored timeless, metadata from emit_backend_failure):
    with engine.begin() as conn:
        plain_row = messages_service.append(
            conn, session_id=SID, scope_id=None, platform="avibe", author="agent", source="agent",
            message_type="notify", text="Team 额度已用完。",
            metadata={
                "event": "backend_failure",
                "failure_id": "turn:no-wait",
                "quota_notice": {"source": "Team", "language": "zh", "reset_at": instant},
            },
        )
    assert plain_row["text"] == "Team 额度已用完。"
    assert plain_row["content"]["quota_notice"] == {"source": "Team", "waiting": False, "reset_at": instant}
    assert "quota_notice" not in plain_row["metadata"]
    with other.connect() as conn:
        stored_text = conn.execute(select(messages.c.content_text).where(messages.c.id == plain_row["id"])).scalar_one()
        assert stored_text == "Team 额度已用完。"
        assert messages_service.get_inbox_session(conn, SID)["preview_text"] == "Team 额度已用完。"
        assert messages_service.find_in_session(conn, session_id=SID, query="2 小时")["total"] == 0
        assert messages_service.find_in_session(conn, session_id=SID, query="Team 额度已用完。")["total"] == 1
        # Search over all chats days later sees only the timeless stored text, never a stale duration.
        clock.now.return_value = boundary + timedelta(days=3)
        assert messages_service.search_messages(conn, query="2 小时", types=("notify",))["total"] == 0
        found = messages_service.search_messages(conn, query="Team 额度已用完。", types=("notify",))
        assert found["total"] == 1 and found["sessions"][0]["matches"][0]["id"] == plain_row["id"]
    # Once reset_at passes, page field drops reset_at too.
    clock.now.return_value = boundary
    expired = _read(other, plain_row)
    assert expired["content"]["quota_notice"] == {"source": "Team", "waiting": False}


def test_unreserved_quota_cut_without_quota_notice_metadata_preserves_stronger_blocker(managers, updates):
    """A recorded quota_cut without a reserved wait or quota_notice metadata must never mask a blocker or legacy text."""
    gate, _, engine, other, _ = managers
    turn, _ = asyncio.run(_activate(gate))
    blocker = "Backup needs a new sign-in in Models."
    with engine.begin() as conn:
        notice = messages_service.append(
            conn, session_id=SID, scope_id=None, platform="avibe", author="agent", source="agent",
            message_type="notify", text=blocker,
            metadata={"event": "backend_failure", "turn_id": turn, "failure_id": "turn:blocker"},
        )
    gate._terminalize_durable_turn(turn, "failed", settled_by="result", evidence_kind="terminal_result")
    with engine.begin() as conn:
        settled = store.get_turn(conn, turn)
        evidence = store._json_object(settled["terminal_evidence_json"])
        evidence["ending"] = {
            "cause": "quota_cut",
            "turn_id": turn,
            "at": settled["terminal_at"],
            "source_label": "Fixture",
            "notice_language": "en",
            "reset_at": "2033-07-07T03:05:00Z",
        }
        conn.execute(
            store.session_turns.update()
            .where(store.session_turns.c.id == turn)
            .values(terminal_evidence_json=json.dumps(evidence))
        )
    row = _read(other, notice)
    assert row["text"] == blocker
    assert "quota_notice" not in row["content"]
    assert "quota_continuation" not in row["content"]
    with other.connect() as conn:
        assert messages_service.get_inbox_session(conn, SID)["preview_text"] == blocker
        assert messages_service.find_in_session(conn, session_id=SID, query=blocker)["total"] == 1


def test_deferred_room_notice_without_wait_rebuilds_from_cut_not_stale_stored_text(managers, updates, monkeypatch):
    """A room notice sent after its wait ended must never replay a stale relative duration."""
    from storage import quota_episode

    gate, _, engine, _, _ = managers
    boundary = datetime(2033, 7, 7, 3, 5, tzinfo=timezone.utc)
    clock = Mock(wraps=datetime)
    monkeypatch.setattr("storage.quota_notices.datetime", clock)
    clock.now.return_value = boundary - timedelta(minutes=20)
    instant = "2033-07-07T03:05:00Z"

    turn, _ = asyncio.run(_activate(gate))
    _cut(gate, turn, notice_language="zh", reset_at=instant, stream_started=True, model_output_possible=True)
    assert asyncio.run(gate.cancel(SID))["ok"]
    with engine.begin() as conn:
        pending_row = messages_service.append(
            conn, session_id=SID, scope_id=None, platform="slack", author="agent", source="agent",
            message_type="quota_pending", text="Fixture 额度已用完，约 2 小时后恢复。",
            metadata={"event": "backend_failure", "turn_id": turn, "failure_id": "f1"},
        )
        effect = {"due": turn, "mid": pending_row["id"], "room": ["slack", "C1", ""], "failure": "f1"}
        quota_episode._put_due(conn, turn, {"sid": SID, "mid": pending_row["id"], "effect": effect})
    monkeypatch.setattr(quota_episode, "matches_room", lambda conn, sid, room: True)
    # Still 20 min ahead: freshly computed relative duration, not the stale stored "约 2 小时后".
    assert quota_episode.claim_room(engine, SID, effect) == "Fixture 额度已用完，约 20 分钟后恢复。"
    # Hours later (past reset_at): plain sentence without a time.
    clock.now.return_value = boundary + timedelta(hours=2)
    assert quota_episode.claim_room(engine, SID, effect) == "Fixture 额度已用完。"


@pytest.mark.parametrize("language,timeless,timed_20m,stale_query", [
    ("zh", "Fixture 额度已用完。", "Fixture 额度已用完，约 20 分钟后恢复。", "20 分钟"),
    ("en", "Fixture quota used up.", "Fixture quota used up. Back in about 20 minutes.", "20 minutes"),
])
def test_unreserved_deferred_room_notice_after_restart_computes_duration_and_stores_timeless(
    managers, updates, monkeypatch, language, timeless, timed_20m, stale_query,
):
    """Even without a reserved wait, a stored timeless room notice carries metadata.quota_notice for send-time duration."""
    from storage import quota_episode, quota_notices

    gate, _, engine, other, _ = managers
    boundary = datetime(2033, 7, 7, 3, 5, tzinfo=timezone.utc)
    clock = Mock(wraps=datetime)
    monkeypatch.setattr("storage.quota_notices.datetime", clock)
    clock.now.return_value = boundary - timedelta(minutes=20)
    instant = "2033-07-07T03:05:00Z"

    turn, _ = asyncio.run(_activate(gate))
    gate._terminalize_durable_turn(turn, "failed", settled_by="result", evidence_kind="terminal_result")
    with engine.begin() as conn:
        pending_row = messages_service.append(
            conn, session_id=SID, scope_id=None, platform="slack", author="agent", source="agent",
            message_type="quota_pending", text=timeless,
            metadata={
                "event": "backend_failure",
                "turn_id": turn,
                "failure_id": "f-unreserved",
                "quota_notice": {"source": "Fixture", "language": language, "reset_at": instant},
            },
        )
        effect = {"due": turn, "mid": pending_row["id"], "room": ["slack", "C1", ""], "failure": "f-unreserved"}
        quota_episode._put_due(conn, turn, {"sid": SID, "mid": pending_row["id"], "effect": effect})
    monkeypatch.setattr(quota_episode, "matches_room", lambda conn, sid, room: True)

    assert quota_episode.claim_room(engine, SID, effect) == timed_20m
    # Hours later after restart: past reset -> timeless, never stale duration.
    clock.now.return_value = boundary + timedelta(hours=3)
    assert quota_episode.claim_room(engine, SID, effect) == timeless
    # If send-time formatting fails, falls back to the stored timeless sentence (never empty/None).
    clock.now.return_value = boundary - timedelta(minutes=20)
    with monkeypatch.context() as broken:
        broken.setattr("core.handlers.model_hub.provenance.quota_reset_duration", Mock(side_effect=RuntimeError("boom")))
        assert quota_notices.send_plain_text({"source": "Fixture", "language": language, "reset_at": instant}) is None
    # Stored content_text remains timeless across all-chat search days later.
    with other.connect() as conn:
        stored = conn.execute(select(messages.c.content_text).where(messages.c.id == pending_row["id"])).scalar_one()
        assert stored == timeless and stale_query not in stored


@pytest.mark.parametrize("language,timeless,timed_2h", [
    ("zh", "Team 额度已用完。", "Team 额度已用完，约 2 小时后恢复。"),
    ("en", "Team quota used up.", "Team quota used up. Back in about 2 hours."),
])
def test_emit_backend_failure_stores_timeless_and_attaches_quota_notice_for_both_platforms(
    monkeypatch, language, timeless, timed_2h,
):
    """emit_backend_failure always emits/stores timeless quota copy and attaches metadata.quota_notice."""
    from types import SimpleNamespace

    from core.backend_failure import emit_backend_failure
    from core.handlers.model_hub.provenance import QuotaNotice, TurnOutcomeProjectionInput
    from storage import quota_notices

    now = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc)
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    monkeypatch.setattr("storage.quota_notices.datetime", clock)
    reset_at = now + timedelta(hours=1, minutes=10)
    projection = TurnOutcomeProjectionInput(
        outcome="exhausted",
        discriminator="final_supply_state",
        quota_notice=QuotaNotice(source="Team", reset_at=reset_at),
    )

    for platform in ("avibe", "slack"):
        emitted = []

        async def emit_agent_message(context, message_type, text, **kwargs):
            emitted.append((message_type, text, kwargs))
            return "m1"

        controller = SimpleNamespace(
            config=SimpleNamespace(language=language),
            primary_platform=platform,
            shutdown_requested=False,
            agent_auth_service=None,
            model_hub_turn_gateway=SimpleNamespace(
                correlation=SimpleNamespace(terminal_projection=lambda tid, backend: projection)
            ),
            emit_agent_message=emit_agent_message,
        )
        ctx = _context()
        ctx.platform = platform
        ctx.platform_specific["turn_token"] = "trn_store"
        asyncio.run(emit_backend_failure(controller, ctx, "codex", "raw error"))
        notify_type, notify_text, notify_kwargs = emitted[0]
        assert notify_type == "notify" and notify_text == timeless
        meta = notify_kwargs["output"].metadata["quota_notice"]
        assert meta == {"source": "Team", "language": language, "reset_at": reset_at.isoformat()}
        assert quota_notices.send_plain_text(meta) == timed_2h
