"""MESSAGE-DELIVERY-343: optional device facts cannot refuse an ordinary input."""

import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import event

from storage import message_deliveries, messages_service
from storage.db import create_sqlite_engine
from storage.models import remote_device_sessions
from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX
from tests.test_bot_user_delivery import _make_bot, _send
from tests.test_input_origins import _input
from tests.test_ui_session_stream import isolated_state  # noqa: F401
from vibe import input_source


@pytest.mark.parametrize(("fault", "error"), [
    ("lookup", "OperationalError"), ("binding", "TypeError"), ("revocation", "OperationalError"),
    ("null_expiry", "ValueError"), ("text_expiry", "ValueError"), ("real_expiry", "ValueError"),
    ("bytes_device", "ValueError"), ("numeric_sid", "ValueError"),
])
def test_origin_failure_still_commits_message_and_delivery(isolated_state, monkeypatch, caplog, fault, error):
    session_id = _make_bot()
    engine = create_sqlite_engine()
    now = int(time.time())
    identity = {"sub": "subject", "_device_binding": "binding", "browser_session_id": "37"}
    context = dict(identity=identity, authorization=SimpleNamespace(is_remote=True, subject="subject"),
                   client_hint="browser", surface_hint=None)
    label = {"type": "mac_app", "surface": "main"}
    with engine.begin() as conn:
        conn.execute(remote_device_sessions.insert().values(
            session_id="37", binding="binding", subject="subject", email="private@example.test", login_role="owner",
            device_id="private-device", identity_source="installation", kind="desktop_app", signed_in_at=now,
            last_active_at=now, cookie_exp=now+600, expires_at=now+600,
        ))
        # Positive control on the same row: neither the origin nor its released label is disabled.
        assert input_source.resolve_input(conn, **context) == input_source.ResolvedInput(label, "private-device")
        if fault in {"text_expiry", "real_expiry", "bytes_device"}:
            values = {"text_expiry": {"cookie_exp": "invalid"}, "real_expiry": {"cookie_exp": now+600.5},
                      "bytes_device": {"device_id": b"private-device"}}[fault]
            conn.execute(remote_device_sessions.update().values(**values))
    if fault == "numeric_sid":
        identity["browser_session_id"] = 37  # SQLite still matches the TEXT key.
    if fault == "binding":
        def fail_binding(conn, binding):
            raise TypeError("private error details")
        monkeypatch.setattr(input_source, "binding_retired", fail_binding)

    resolve = input_source.resolve_input

    def authenticated(conn, **kwargs):
        # Inject the fault on this real admission connection only. NULL cannot be
        # inserted into the current schema; project it as an older row would read.
        def inject(_conn, _cursor, sql, params, _ctx, _many):
            if fault in {"lookup", "null_expiry"} and "FROM remote_device_sessions" in sql:
                column = "absent_column" if fault == "lookup" else "NULL AS cookie_exp"
                sql = sql.replace("remote_device_sessions.cookie_exp", column)
            if fault == "revocation" and REVOKED_BROWSER_SESSION_KEY_PREFIX + "37" in params:
                sql = "SELECT absent_column FROM state_meta WHERE key = ?"
            return sql, params

        event.listen(conn, "before_cursor_execute", inject, retval=True)
        try:
            return resolve(conn, **context)
        finally:
            event.remove(conn, "before_cursor_execute", inject)

    with patch.object(input_source, "resolve_input", authenticated):
        response, _, started = _send(session_id, "ordinary message")
    assert response.status_code in (201, 202), response.get_json()
    assert started and "ordinary message" in started[0]
    with engine.connect() as conn:
        message, = messages_service.list_session_messages(conn, session_id=session_id, types=("user",))["messages"]
        assert message["text"] == "ordinary message"
        assert message["metadata"]["terminal_source"] == (
            {"type": "browser", "surface": "main", "hint": True} if fault == "lookup" else label
        )
        delivery = message_deliveries.get_delivery(conn, response.get_json()["id"])
        assert delivery["message_id"] == message["id"]
        assert "input_device_id" not in message_deliveries.initial_delivery_event(delivery)
    warnings = [r for r in caplog.records if r.name in ("vibe.input_source", "core.input_admission")]
    assert [(r.getMessage(), r.exc_info) for r in warnings] == [(f"input_origin_unavailable error={error}", None)]


def test_shared_admission_drops_non_string_before_required_insert(isolated_state, caplog):
    engine = create_sqlite_engine()
    session_id = _make_bot()
    with engine.begin() as conn:
        _input(conn, session_id, "direct-input", here=b"private-device")
    with engine.connect() as conn:
        delivery = message_deliveries.get_delivery(conn, "direct-input")
        assert "input_device_id" not in message_deliveries.initial_delivery_event(delivery)
    assert [r.getMessage() for r in caplog.records if r.name == "core.input_admission"] == [
        "input_origin_unavailable error=ValueError"
    ]
