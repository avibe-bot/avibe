"""IM response mapping for slash /stop and inline 'stop'."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.handlers.command_handlers import CommandHandlers
from core.handlers.message_handler import MessageHandler
from modules.im import MessageContext
from tests.test_session_delivery_fsm import _fsm_schema_template, managers  # noqa: F401
from vibe.i18n import get_translator

_T = get_translator("en")


def _slash_context(*, session_id: str | None = "ses_1") -> MessageContext:
    payload = {"command": "/stop"}
    if session_id is not None:
        payload["agent_session_id"] = session_id
    return MessageContext(
        user_id="U1",
        channel_id="C1",
        platform="telegram",
        message_id="m1",
        platform_specific=payload,
    )


def _slash_handler(
    *,
    cancel_result=None,
    cancel_side_effect=None,
    owned_wait: bool = False,
    wait_side_effect=None,
    owned_turn: bool = True,
    handle_stop_mock: AsyncMock | None = None,
    agent_stop: AsyncMock | None = None,
    anchor_session: dict | None = None,
) -> tuple[CommandHandlers, SimpleNamespace, AsyncMock]:
    gate = SimpleNamespace(
        _sqlite_engine=lambda: object(),
        has_quota_wait=AsyncMock(return_value=owned_wait, side_effect=wait_side_effect),
        _has_active_durable_turn_async=AsyncMock(return_value=owned_turn),
        cancel=AsyncMock(return_value=cancel_result, side_effect=cancel_side_effect),
    )
    controller = SimpleNamespace(
        session_turns=gate,
        session_handler=SimpleNamespace(
            get_base_session_id=lambda _ctx: "telegram_C1",
            get_session_info=lambda _ctx: ("telegram_C1", "/tmp", "telegram_C1:/tmp"),
        ),
        agent_service=SimpleNamespace(handle_stop=agent_stop or AsyncMock(return_value=False)),
        resolve_agent_for_context=lambda _ctx: "vibey",
    )
    handler = CommandHandlers.__new__(CommandHandlers)
    handler.controller = controller
    handler._skip_bot_room = AsyncMock(return_value=False)
    handler._get_session_key = Mock(return_value="telegram::C1")
    handler._get_channel_context = lambda ctx: ctx
    handler._t = lambda key, **kwargs: _T(key, **kwargs)
    handler.sessions = SimpleNamespace(find_session_for_anchor=Mock(return_value=anchor_session))
    send = AsyncMock()
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)
    if handle_stop_mock is not None:
        handler.handle_stop = handle_stop_mock
    return handler, gate, send


def _inline_handler(
    *,
    cancel_result=None,
    cancel_side_effect=None,
) -> tuple[MessageHandler, AsyncMock, AsyncMock]:
    cancel = AsyncMock(return_value=cancel_result, side_effect=cancel_side_effect)
    manager = SimpleNamespace(
        _sqlite_engine=lambda: object(),
        cancel=cancel,
    )
    controller = SimpleNamespace(
        session_turns=manager,
        resolve_agent_for_context=lambda _ctx: "vibey",
        agent_service=SimpleNamespace(handle_stop=AsyncMock(return_value=False)),
    )
    handler = MessageHandler.__new__(MessageHandler)
    handler.controller = controller
    handler.session_handler = SimpleNamespace(
        get_session_info=lambda _ctx: ("slack_T1", "/tmp", "slack_T1:/tmp"),
    )
    handler.sessions = SimpleNamespace(get_agent_session_row_id=Mock(return_value=None))
    handler._get_session_key = Mock(return_value="slack::C1")
    handler._t = lambda key, **kwargs: _T(key, **kwargs)
    send = AsyncMock()
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)
    return handler, cancel, send


def _inline_context() -> MessageContext:
    return MessageContext(
        user_id="U1",
        channel_id="C1",
        thread_id="T1",
        message_id="m1",
        platform="slack",
        platform_specific={"agent_session_id": "ses_1"},
    )


@pytest.fixture
def enable_quota(monkeypatch):
    import storage.state_switches as switches

    monkeypatch.setattr(switches, "quota_auto_continue_enabled", lambda _engine: True)


@pytest.mark.parametrize(
    "failure_mode",
    ["exception", "stop_failed", "stop_failed_refused", "stop_unknown"],
)
@pytest.mark.parametrize("fallback_outcome", ["succeeds", "returns_false", "raises"])
async def test_slash_stop_falls_back_on_recoverable_cancel_failure(
    enable_quota, failure_mode, fallback_outcome
):
    cancel_kwargs = {}
    if failure_mode == "exception":
        cancel_kwargs["cancel_side_effect"] = RuntimeError("private fault")
    elif failure_mode == "stop_failed":
        cancel_kwargs["cancel_result"] = {"ok": False, "code": "stop_failed"}
    elif failure_mode == "stop_failed_refused":
        cancel_kwargs["cancel_result"] = {"ok": False, "code": "stop_failed", "reason": "refused"}
    else:
        cancel_kwargs["cancel_result"] = {"ok": False, "code": "stop_unknown", "reason": "stop_unknown"}

    if fallback_outcome == "succeeds":
        fallback = AsyncMock(return_value=True)
    elif fallback_outcome == "returns_false":
        fallback = AsyncMock(return_value=False)
    else:
        fallback = AsyncMock(side_effect=RuntimeError("private fallback fault"))

    handler, gate, send = _slash_handler(**cancel_kwargs, handle_stop_mock=fallback)
    ctx = _slash_context()

    ok = await handler.handle_im_stop(ctx)

    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True)
    fallback.assert_awaited_once_with(ctx, "")
    assert "suppress_stop_no_active_notice" not in ctx.platform_specific
    if fallback_outcome == "succeeds":
        assert ok is True
        assert send.await_count == 0
    else:
        assert ok is False
        assert send.await_count == 1
        sent = send.await_args.args[1]
        assert "Error sending stop command:" in sent
        assert "No active session" not in sent
        assert "private fault" not in sent
        assert "private fallback fault" not in sent
        assert "{error}" not in sent


@pytest.mark.parametrize(
    "result",
    [
        {"ok": False, "code": "stop_failed", "reason": "quota_wait_not_canceled"},
        {
            "ok": False,
            "code": "stop_failed",
            "reason": "quota_wait_not_canceled",
            "interrupt_accepted": True,
        },
        {"ok": False, "code": "stop_unknown", "reason": "receipt_failed", "interrupt_accepted": True},
    ],
    ids=["wait_only", "wait_and_stopped_turn", "accepted_interrupt_non_ok"],
)
async def test_slash_stop_never_falls_back_on_unretired_wait_or_accepted_interrupt(
    enable_quota, result
):
    fallback = AsyncMock(return_value=True)
    handler, gate, send = _slash_handler(cancel_result=result, handle_stop_mock=fallback)
    ctx = _slash_context()

    ok = await handler.handle_im_stop(ctx)

    assert ok is False
    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True)
    fallback.assert_not_awaited()
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert "Error sending stop command:" in sent
    assert "No active session" not in sent
    assert "{error}" not in sent


async def test_slash_stop_accepted_interrupt_with_ok_uses_normal_ok_path(enable_quota):
    fallback = AsyncMock(return_value=True)
    handler, gate, send = _slash_handler(
        cancel_result={"ok": True, "status": "cancel_requested", "interrupt_accepted": True},
        handle_stop_mock=fallback,
    )
    ctx = _slash_context()

    ok = await handler.handle_im_stop(ctx)

    assert ok is True
    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True)
    fallback.assert_not_awaited()
    assert send.await_count == 0


@pytest.mark.parametrize("adapter_mode", ["succeeds", "returns_false", "raises_both"])
async def test_slash_stop_real_handle_stop_sends_at_most_one_answer(enable_quota, adapter_mode):
    if adapter_mode == "succeeds":
        agent_stop = AsyncMock(return_value=True)
        cancel_result = {"ok": False, "code": "stop_failed", "reason": "refused"}
        cancel_side_effect = None
    elif adapter_mode == "returns_false":
        agent_stop = AsyncMock(return_value=False)
        cancel_result = {"ok": False, "code": "stop_failed", "reason": "refused"}
        cancel_side_effect = None
    else:
        agent_stop = AsyncMock(side_effect=RuntimeError("private fault"))

        async def p0_then_unknown(_sid, *, person_stop=False):
            captured = _slash_context()
            captured.platform_specific["suppress_stop_no_active_notice"] = True
            assert await handler.handle_stop(captured) is False
            return {"ok": False, "code": "stop_unknown", "reason": "stop_unknown"}

        cancel_result = None
        cancel_side_effect = p0_then_unknown

    handler, _, send = _slash_handler(
        cancel_result=cancel_result,
        cancel_side_effect=cancel_side_effect,
        agent_stop=agent_stop,
    )
    ctx = _slash_context()

    ok = await handler.handle_im_stop(ctx)

    assert "suppress_stop_no_active_notice" not in ctx.platform_specific
    if adapter_mode == "succeeds":
        assert ok is True
        assert send.await_count == 0
    else:
        assert ok is False
        assert send.await_count == 1
        sent = send.await_args.args[1]
        assert "Error sending stop command:" in sent
        assert "No active session" not in sent
        assert "private fault" not in sent


async def test_slash_stop_not_in_flight_keeps_ordinary_no_active_answer(enable_quota):
    agent_stop = AsyncMock(return_value=False)
    handler, gate, send = _slash_handler(
        cancel_result={"ok": False, "code": "not_in_flight"},
        agent_stop=agent_stop,
    )
    ctx = _slash_context()

    ok = await handler.handle_im_stop(ctx)

    assert ok is False
    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True)
    agent_stop.assert_awaited_once()
    assert send.await_count == 1
    assert _T("command.stop.noActiveSession") in send.await_args.args[1]


async def test_slash_stop_unrecognised_room_skips_gate_and_uses_handle_stop(enable_quota):
    fallback = AsyncMock(return_value=False)
    handler, gate, send = _slash_handler(
        anchor_session=None,
        handle_stop_mock=fallback,
    )
    ctx = _slash_context(session_id=None)

    ok = await handler.handle_im_stop(ctx)

    assert ok is False
    gate.cancel.assert_not_awaited()
    fallback.assert_awaited_once_with(ctx, "")
    assert send.await_count == 0


async def test_slash_stop_unrecognised_room_real_handle_stop_reports_adapter_error(enable_quota):
    agent_stop = AsyncMock(side_effect=RuntimeError("adapter error"))
    handler, gate, send = _slash_handler(
        anchor_session=None,
        agent_stop=agent_stop,
    )
    ctx = _slash_context(session_id=None)

    ok = await handler.handle_im_stop(ctx)

    assert ok is False
    gate.cancel.assert_not_awaited()
    assert send.await_count == 1
    assert "Error sending stop command:" in send.await_args.args[1]


@pytest.mark.parametrize("where", ["gate", "fallback"])
async def test_slash_stop_propagates_cancelled_error(enable_quota, where):
    if where == "gate":
        fallback = AsyncMock(return_value=True)
        handler, _, send = _slash_handler(
            cancel_side_effect=asyncio.CancelledError(),
            handle_stop_mock=fallback,
        )
    else:
        fallback = AsyncMock(side_effect=asyncio.CancelledError())
        handler, _, send = _slash_handler(
            cancel_result={"ok": False, "code": "stop_failed"},
            handle_stop_mock=fallback,
        )
    ctx = _slash_context()

    with pytest.raises(asyncio.CancelledError):
        await handler.handle_im_stop(ctx)

    assert send.await_count == 0
    assert "suppress_stop_no_active_notice" not in ctx.platform_specific
    if where == "gate":
        fallback.assert_not_awaited()
    else:
        fallback.assert_awaited_once_with(ctx, "")


@pytest.mark.parametrize(
    "result",
    [
        {"ok": False, "code": "stop_failed", "reason": "quota_wait_not_canceled"},
        {"ok": False, "code": "stop_failed", "reason": "refused"},
        {"ok": False, "code": "stop_failed"},
        {"ok": False, "code": "stop_unknown", "reason": "stop_unknown"},
    ],
    ids=["quota_wait_not_canceled", "stop_failed_refused", "stop_failed_bare", "stop_unknown"],
)
async def test_inline_stop_maps_stop_failed_to_error_not_no_active(enable_quota, result):
    handler, cancel, send = _inline_handler(cancel_result=result)
    ctx = _inline_context()

    ok = await handler._handle_inline_stop(ctx)

    assert ok is False
    cancel.assert_awaited_once_with("ses_1", person_stop=True)
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert "Error sending stop command:" in sent
    assert _T("command.stop.noActiveSession") not in sent
    assert "{error}" not in sent


async def test_inline_stop_not_in_flight_keeps_no_active_session(enable_quota):
    handler, cancel, send = _inline_handler(cancel_result={"ok": False, "code": "not_in_flight"})
    ctx = _inline_context()

    ok = await handler._handle_inline_stop(ctx)

    assert ok is False
    cancel.assert_awaited_once_with("ses_1", person_stop=True)
    assert send.await_count == 1
    assert _T("command.stop.noActiveSession") in send.await_args.args[1]


@pytest.mark.parametrize(
    "result",
    [
        {"ok": True, "status": "cancel_requested"},
        {"ok": True, "status": "cancel_requested", "interrupt_accepted": True},
    ],
    ids=["ok", "ok_interrupt_accepted"],
)
async def test_inline_stop_ok_sends_nothing(enable_quota, result):
    handler, cancel, send = _inline_handler(cancel_result=result)
    ctx = _inline_context()

    ok = await handler._handle_inline_stop(ctx)

    assert ok is True
    cancel.assert_awaited_once_with("ses_1", person_stop=True)
    assert send.await_count == 0


async def test_inline_stop_exception_reports_stop_failed_and_returns_false(enable_quota):
    handler, cancel, send = _inline_handler(cancel_side_effect=RuntimeError("private boom"))
    ctx = _inline_context()

    ok = await handler._handle_inline_stop(ctx)

    assert ok is False
    cancel.assert_awaited_once_with("ses_1", person_stop=True)
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert "Error sending stop command:" in sent
    assert _T("command.stop.noActiveSession") not in sent
    assert "private boom" not in sent
    assert "{error}" not in sent


@pytest.mark.parametrize("sid_source", ["payload", "anchor"])
@pytest.mark.parametrize(
    "cancel_case",
    ["ok_turn", "ok_wait", "not_in_flight", "quota_wait_not_canceled", "interrupt_accepted"],
)
async def test_slash_stop_routes_through_gate_when_wait_lookup_raises(
    enable_quota, sid_source, cancel_case
):
    cancel_results = {
        "ok_turn": {"ok": True, "status": "cancel_requested"},
        "ok_wait": {"ok": True, "status": "canceled"},
        "not_in_flight": {"ok": False, "code": "not_in_flight"},
        "quota_wait_not_canceled": {
            "ok": False,
            "code": "stop_failed",
            "reason": "quota_wait_not_canceled",
        },
        "interrupt_accepted": {
            "ok": False,
            "code": "stop_unknown",
            "reason": "receipt_failed",
            "interrupt_accepted": True,
        },
    }
    fallback = AsyncMock(return_value=True)
    handler, gate, send = _slash_handler(
        wait_side_effect=RuntimeError("private lookup fault"),
        cancel_result=cancel_results[cancel_case],
        handle_stop_mock=fallback,
        anchor_session={"id": "ses_1"} if sid_source == "anchor" else None,
    )
    ctx = _slash_context(session_id="ses_1" if sid_source == "payload" else None)

    ok = await handler.handle_im_stop(ctx)

    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True)
    if cancel_case == "ok_turn":
        assert ok is True
        fallback.assert_not_awaited()
        assert send.await_count == 0
    elif cancel_case == "ok_wait":
        assert ok is True
        fallback.assert_not_awaited()
        assert send.await_count == 1
        assert send.await_args.args[1] == "Stopped. It will not continue when the quota returns."
    elif cancel_case == "not_in_flight":
        assert ok is True
        fallback.assert_awaited_once_with(ctx, "")
        assert send.await_count == 0
    else:
        assert ok is False
        fallback.assert_not_awaited()
        assert send.await_count == 1
        sent = send.await_args.args[1]
        assert "Error sending stop command:" in sent
        assert "No active session" not in sent
        assert "private lookup fault" not in sent


@pytest.mark.parametrize("wait_state", ["lookup_raises", "confirmed_wait"])
@pytest.mark.parametrize("gate_failure", ["exception", "stop_failed", "stop_unknown"])
@pytest.mark.parametrize("fallback_ok", [True, False])
async def test_slash_stop_unretired_wait_risk_never_hides_behind_fallback_success(
    enable_quota, wait_state, gate_failure, fallback_ok
):
    cancel_kwargs = {}
    if gate_failure == "exception":
        cancel_kwargs["cancel_side_effect"] = RuntimeError("private cancel fault")
    elif gate_failure == "stop_failed":
        cancel_kwargs["cancel_result"] = {"ok": False, "code": "stop_failed", "reason": "refused"}
    else:
        cancel_kwargs["cancel_result"] = {"ok": False, "code": "stop_unknown", "reason": "stop_unknown"}

    fallback = AsyncMock(return_value=fallback_ok)
    handler, gate, send = _slash_handler(
        owned_wait=(wait_state == "confirmed_wait"),
        wait_side_effect=RuntimeError("private lookup fault") if wait_state == "lookup_raises" else None,
        owned_turn=False,
        handle_stop_mock=fallback,
        **cancel_kwargs,
    )
    ctx = _slash_context()

    ok = await handler.handle_im_stop(ctx)

    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True)
    fallback.assert_awaited_once_with(ctx, "")
    assert "suppress_stop_no_active_notice" not in ctx.platform_specific
    assert ok is False
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert "Error sending stop command:" in sent
    assert "No active session" not in sent
    assert "private lookup fault" not in sent
    assert "private cancel fault" not in sent
    assert "{error}" not in sent


async def test_slash_stop_flag_off_skips_gate_with_known_sid(monkeypatch):
    import storage.state_switches as switches

    monkeypatch.setattr(switches, "quota_auto_continue_enabled", lambda _engine: False)
    fallback = AsyncMock(return_value=False)
    handler, gate, send = _slash_handler(
        wait_side_effect=AssertionError("has_quota_wait must not run with switch off"),
        handle_stop_mock=fallback,
    )
    ctx = _slash_context(session_id="ses_1")

    ok = await handler.handle_im_stop(ctx)

    assert ok is False
    gate.has_quota_wait.assert_not_awaited()
    gate.cancel.assert_not_awaited()
    fallback.assert_awaited_once_with(ctx, "")
    assert send.await_count == 0


async def test_slash_stop_wait_lookup_cancelled_error_propagates(enable_quota):
    fallback = AsyncMock(return_value=True)
    handler, gate, send = _slash_handler(
        wait_side_effect=asyncio.CancelledError(),
        handle_stop_mock=fallback,
    )
    ctx = _slash_context()

    with pytest.raises(asyncio.CancelledError):
        await handler.handle_im_stop(ctx)

    gate.cancel.assert_not_awaited()
    fallback.assert_not_awaited()
    assert send.await_count == 0


@pytest.mark.parametrize("active", [False, True])
async def test_inline_stop_real_sqlite_failed_wait_retirement_reports_error_and_keeps_wait(
    managers, active
):
    from storage import message_deliveries as store, quota_continuations as quota
    from storage.models import state_meta
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import SID, _evidence
    from tests.test_session_delivery_fsm import _activate

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        conn.execute(
            state_meta.insert().values(
                key="experimental.quota_auto_continue",
                value_json='{"enabled":true}',
                updated_at=store.turn_now_iso(),
            )
        )
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        wait_id = quota.pending(conn, SID)["id"]
    if active:
        turn_id, _ = await _activate(gate)
    gate.controller.session_turns = gate
    gate.controller.resolve_agent_for_context = lambda _ctx: "codex"
    handler = MessageHandler.__new__(MessageHandler)
    handler.controller = gate.controller
    handler.session_handler = SimpleNamespace(
        get_session_info=lambda _ctx: ("slack_T1", "/tmp", "slack_T1:/tmp"),
    )
    handler.sessions = SimpleNamespace(get_agent_session_row_id=Mock(return_value=None))
    handler._get_session_key = Mock(return_value="slack::C1")
    handler._t = lambda key, **kwargs: _T(key, **kwargs)
    send = AsyncMock()
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)
    ctx = MessageContext(
        user_id="U1",
        channel_id="C1",
        thread_id="T1",
        message_id="m1",
        platform="slack",
        platform_specific={"agent_session_id": SID},
    )

    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER fail_retire AFTER UPDATE ON message_deliveries "
            "WHEN NEW.state='retired' BEGIN SELECT RAISE(ABORT, 'retirement fault'); END"
        )
    ok = await handler._handle_inline_stop(ctx)
    assert ok is False
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert "Error sending stop command:" in sent
    assert _T("command.stop.noActiveSession") not in sent
    assert "retirement fault" not in sent
    with engine.begin() as conn:
        assert quota.pending(conn, SID)["id"] == wait_id
        conn.exec_driver_sql("DROP TRIGGER fail_retire")
        if active:
            assert store.get_turn(conn, turn_id)["control_receipt_outcome"] == "accepted"

    assert await handler._handle_inline_stop(ctx) is True
    assert send.await_count == (1 if active else 2)
    if not active:
        assert send.await_args.args[1] == "Stopped. It will not continue when the quota returns."
    with engine.connect() as conn:
        assert quota.pending(conn, SID) is None
        assert store.get_delivery(conn, wait_id)["state"] == "retired"


@pytest.mark.parametrize(
    ("lang", "expected"),
    [
        ("en", "Stopped. It will not continue when the quota returns."),
        ("zh", "已停止，额度恢复后不会自动继续。"),
    ],
)
async def test_slash_stop_wait_only_sends_localized_confirmation_once(enable_quota, lang, expected):
    fallback = AsyncMock(return_value=True)
    handler, gate, send = _slash_handler(
        owned_wait=True,
        owned_turn=False,
        cancel_result={"ok": True, "session_id": "ses_1", "status": "canceled"},
        handle_stop_mock=fallback,
    )
    translator = get_translator(lang)
    handler._t = lambda key, **kwargs: translator(key, **kwargs)
    channel_ctx = _slash_context()
    handler._get_channel_context = Mock(return_value=channel_ctx)
    ctx = _slash_context()

    ok = await handler.handle_im_stop(ctx)

    assert ok is True
    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True)
    fallback.assert_not_awaited()
    handler._get_channel_context.assert_called_once_with(ctx)
    send.assert_awaited_once_with(channel_ctx, expected)


@pytest.mark.parametrize(
    "result",
    [
        {"ok": True, "session_id": "ses_1", "status": "cancel_requested"},
        {"ok": True, "session_id": "ses_1", "status": "cancel_requested", "interrupt_accepted": True},
        {"ok": True, "session_id": "ses_1", "status": "stale_released"},
    ],
    ids=["cancel_requested", "interrupt_accepted", "stale_released"],
)
async def test_slash_stop_active_turn_ok_sends_no_wait_line(enable_quota, result):
    fallback = AsyncMock(return_value=True)
    handler, gate, send = _slash_handler(
        owned_wait=False,
        owned_turn=True,
        cancel_result=result,
        handle_stop_mock=fallback,
    )
    ctx = _slash_context()

    ok = await handler.handle_im_stop(ctx)

    assert ok is True
    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True)
    fallback.assert_not_awaited()
    assert send.await_count == 0


async def test_slash_stop_wait_only_respects_suppress_notice_flag(enable_quota):
    fallback = AsyncMock(return_value=True)
    handler, gate, send = _slash_handler(
        owned_wait=True,
        owned_turn=False,
        cancel_result={"ok": True, "session_id": "ses_1", "status": "canceled"},
        handle_stop_mock=fallback,
    )
    ctx = _slash_context()
    ctx.platform_specific["suppress_stop_no_active_notice"] = True

    ok = await handler.handle_im_stop(ctx)

    assert ok is True
    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True)
    fallback.assert_not_awaited()
    assert send.await_count == 0


@pytest.mark.parametrize(
    ("lang", "expected_wait", "expected_idle"),
    [
        (
            "en",
            "Stopped. It will not continue when the quota returns.",
            "No active session to stop for this channel.",
        ),
        (
            "zh",
            "已停止，额度恢复后不会自动继续。",
            "此频道没有要停止的活动会话。",
        ),
    ],
)
async def test_slash_stop_real_sqlite_wait_only_then_repeat_and_active_turn(
    managers, lang, expected_wait, expected_idle
):
    from storage import message_deliveries as store, quota_continuations as quota
    from storage.models import state_meta
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import SID, _evidence
    from tests.test_session_delivery_fsm import _activate

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        conn.execute(
            state_meta.insert().values(
                key="experimental.quota_auto_continue",
                value_json='{"enabled":true}',
                updated_at=store.turn_now_iso(),
            )
        )
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())

    gate.controller.session_turns = gate
    gate.controller.config = SimpleNamespace(language=lang)
    gate.controller.session_handler = SimpleNamespace(
        get_base_session_id=lambda _ctx: "telegram_C1",
        get_session_info=lambda _ctx: ("telegram_C1", "/tmp", "telegram_C1:/tmp"),
    )
    gate.controller.agent_service.handle_stop = AsyncMock(return_value=False)

    handler = CommandHandlers.__new__(CommandHandlers)
    handler.controller = gate.controller
    handler.config = gate.controller.config
    handler._skip_bot_room = AsyncMock(return_value=False)
    handler._get_session_key = Mock(return_value="telegram::C1")
    handler.sessions = SimpleNamespace(find_session_for_anchor=Mock(return_value=None))
    send = AsyncMock()
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)

    ctx = _slash_context(session_id=SID)

    # 1. Wait-only /stop retires the wait and sends the localized confirmation once.
    assert await handler.handle_im_stop(ctx) is True
    assert send.await_count == 1
    assert send.await_args.args[1] == expected_wait

    # 2. Repeated /stop after retirement falls back to ordinary noActiveSession, not the wait line.
    assert await handler.handle_im_stop(ctx) is False
    assert send.await_count == 2
    assert expected_idle in send.await_args.args[1]
    assert expected_wait not in send.await_args.args[1]

    # 3. Active Turn + wait: Turn end answers as before, so no extra wait-canceled line.
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
    await _activate(gate)
    assert await handler.handle_im_stop(ctx) is True
    assert send.await_count == 2


async def test_slash_stop_real_sqlite_failed_wait_retirement_never_sends_wait_line(managers):
    from storage import message_deliveries as store, quota_continuations as quota
    from storage.models import state_meta
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import SID, _evidence

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        conn.execute(
            state_meta.insert().values(
                key="experimental.quota_auto_continue",
                value_json='{"enabled":true}',
                updated_at=store.turn_now_iso(),
            )
        )
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        conn.exec_driver_sql(
            "CREATE TRIGGER fail_retire AFTER UPDATE ON message_deliveries "
            "WHEN NEW.state='retired' BEGIN SELECT RAISE(ABORT, 'retirement fault'); END"
        )

    gate.controller.session_turns = gate
    gate.controller.config = SimpleNamespace(language="en")
    gate.controller.session_handler = SimpleNamespace(
        get_base_session_id=lambda _ctx: "telegram_C1",
        get_session_info=lambda _ctx: ("telegram_C1", "/tmp", "telegram_C1:/tmp"),
    )
    gate.controller.agent_service.handle_stop = AsyncMock(return_value=False)

    handler = CommandHandlers.__new__(CommandHandlers)
    handler.controller = gate.controller
    handler.config = gate.controller.config
    handler._skip_bot_room = AsyncMock(return_value=False)
    handler._get_session_key = Mock(return_value="telegram::C1")
    handler.sessions = SimpleNamespace(find_session_for_anchor=Mock(return_value=None))
    send = AsyncMock()
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)

    ctx = _slash_context(session_id=SID)
    assert await handler.handle_im_stop(ctx) is False
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert "Error sending stop command:" in sent
    assert "Stopped. It will not continue when the quota returns." not in sent
    with engine.connect() as conn:
        assert quota.pending(conn, SID) is not None


@pytest.mark.parametrize(
    "scenario",
    ["wait_only", "wait_and_active_turn", "active_turn_only", "nothing_running"],
)
async def test_slash_stop_real_sqlite_room_lookup_exception_falls_back_and_reports_stop_failed(
    managers, scenario
):
    """When room lookup raises on real SQLite, fallback runs once via real handle_stop
    and always answers with ONE error.stopFailed (never noActiveSession, never 0, never 2)."""
    import sqlite3
    from contextlib import closing
    from pathlib import Path
    from sqlalchemy import event
    from storage import message_deliveries as store, quota_continuations as quota
    from storage.models import agent_sessions, state_meta
    from storage.sessions_service import SQLiteSessionsService
    from storage.settings_service import upsert_scope
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import SID, _evidence
    from tests.test_session_delivery_fsm import _activate

    has_wait = scenario in {"wait_only", "wait_and_active_turn"}
    has_turn = scenario in {"wait_and_active_turn", "active_turn_only"}

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        conn.execute(
            state_meta.insert().values(
                key="experimental.quota_auto_continue",
                value_json='{"enabled":true}',
                updated_at=store.turn_now_iso(),
            )
        )
        scope_id = upsert_scope(
            conn,
            "telegram",
            "channel",
            "C1",
            now=store.turn_now_iso(),
        )
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == SID)
            .values(scope_id=scope_id, session_anchor="telegram_C1")
        )
        wait_id = None
        if has_wait:
            seed_failed_notice(conn, session_id=SID, evidence=_evidence())
            wait_id = quota.pending(conn, SID)["id"]

    turn_id = None
    if has_turn:
        turn_id, _ = await _activate(gate)

    interrupted_requests = []

    async def fake_agent_stop(agent_name, request):
        interrupted_requests.append((agent_name, request))
        return has_turn

    gate.controller.session_turns = gate
    gate.controller.config = SimpleNamespace(language="en")
    gate.controller.session_handler = SimpleNamespace(
        get_base_session_id=lambda _ctx: "telegram_C1",
        get_session_info=lambda _ctx: ("telegram_C1", "/tmp", "telegram_C1:/tmp"),
    )
    gate.controller.agent_service.handle_stop = fake_agent_stop

    db_path = Path(engine.url.database)
    with closing(SQLiteSessionsService(db_path)) as sessions_service:
        handler = CommandHandlers.__new__(CommandHandlers)
        handler.controller = gate.controller
        handler.config = gate.controller.config
        handler._skip_bot_room = AsyncMock(return_value=False)
        handler._get_session_key = Mock(return_value="telegram::C1")
        handler.sessions = SimpleNamespace(
            find_session_for_anchor=lambda scope_key, anchor: sessions_service.find_session_for_anchor(
                scope_key=scope_key,
                session_anchor=anchor,
            )
        )
        send = AsyncMock()
        handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)

        def fail_room_lookup(conn, cursor, sql, params, *rest):
            if sql.startswith("SELECT") and "scopes" in sql:
                raise sqlite3.OperationalError("private room lookup fault")

        event.listen(sessions_service.engine, "before_cursor_execute", fail_room_lookup)
        try:
            ctx = _slash_context(session_id=None)
            ok = await handler.handle_im_stop(ctx)
        finally:
            event.remove(sessions_service.engine, "before_cursor_execute", fail_room_lookup)

    assert ok is False
    assert len(interrupted_requests) == 1
    assert "suppress_stop_no_active_notice" not in ctx.platform_specific
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert "Error sending stop command:" in sent
    assert _T("command.stop.noActiveSession") not in sent
    assert "Stopped. It will not continue when the quota returns." not in sent
    assert "private room lookup fault" not in sent
    assert "{error}" not in sent

    with engine.connect() as conn:
        if has_wait:
            assert quota.pending(conn, SID)["id"] == wait_id
            assert store.get_delivery(conn, wait_id)["state"] == "queued"
        else:
            assert quota.pending(conn, SID) is None
        if has_turn:
            assert store.active_turn(conn, SID)["id"] == turn_id
        else:
            assert store.active_turn(conn, SID) is None


@pytest.mark.parametrize(
    "case",
    ["unknown_room_idle", "unknown_room_active", "archived_session", "switch_off", "switch_read_fails"],
)
async def test_slash_stop_real_sqlite_empty_lookup_and_switch_off_unchanged(
    managers, monkeypatch, case
):
    from contextlib import closing
    from pathlib import Path
    import storage.state_switches as switches
    from storage import message_deliveries as store
    from storage.models import agent_sessions, state_meta
    from storage.sessions_service import SQLiteSessionsService
    from storage.settings_service import upsert_scope
    from tests.test_quota_continuation import SID

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        if case != "switch_off":
            conn.execute(
                state_meta.insert().values(
                    key="experimental.quota_auto_continue",
                    value_json='{"enabled":true}',
                    updated_at=store.turn_now_iso(),
                )
            )
        scope_id = upsert_scope(
            conn,
            "telegram",
            "channel",
            "C1",
            now=store.turn_now_iso(),
        )
        if case == "archived_session":
            conn.execute(
                agent_sessions.update()
                .where(agent_sessions.c.id == SID)
                .values(scope_id=scope_id, session_anchor="telegram_C1", status="archived")
            )

    if case == "switch_read_fails":
        monkeypatch.setattr(
            switches,
            "quota_auto_continue_enabled",
            Mock(side_effect=RuntimeError("switch read fault")),
        )

    active = case == "unknown_room_active"
    agent_stop = AsyncMock(return_value=active)
    gate.controller.session_turns = gate
    gate.controller.config = SimpleNamespace(language="en")
    gate.controller.session_handler = SimpleNamespace(
        get_base_session_id=lambda _ctx: "telegram_unknown" if case.startswith("unknown_room") else "telegram_C1",
        get_session_info=lambda _ctx: ("telegram_C1", "/tmp", "telegram_C1:/tmp"),
    )
    gate.controller.agent_service.handle_stop = agent_stop

    db_path = Path(engine.url.database)
    with closing(SQLiteSessionsService(db_path)) as sessions_service:
        find_spy = Mock(
            side_effect=lambda scope_key, anchor: sessions_service.find_session_for_anchor(
                scope_key=scope_key,
                session_anchor=anchor,
            )
        )
        handler = CommandHandlers.__new__(CommandHandlers)
        handler.controller = gate.controller
        handler.config = gate.controller.config
        handler._skip_bot_room = AsyncMock(return_value=False)
        handler._get_session_key = Mock(return_value="telegram::C1")
        handler.sessions = SimpleNamespace(find_session_for_anchor=find_spy)
        send = AsyncMock()
        handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)

        ctx = _slash_context(session_id=None)
        ok = await handler.handle_im_stop(ctx)

    agent_stop.assert_awaited_once()
    if case in {"switch_off", "switch_read_fails"}:
        find_spy.assert_not_called()
    else:
        find_spy.assert_called_once()
    assert ok is active
    if active:
        assert send.await_count == 0
    else:
        assert send.await_count == 1
        assert _T("command.stop.noActiveSession") in send.await_args.args[1]
        assert "Error sending stop command:" not in send.await_args.args[1]


@pytest.mark.parametrize("fallback_mode", ["succeeds", "returns_false", "raises_adapter"])
async def test_slash_stop_base_session_id_exception_reuses_fallback_with_one_error(
    enable_quota, fallback_mode
):
    if fallback_mode == "succeeds":
        agent_stop = AsyncMock(return_value=True)
    elif fallback_mode == "returns_false":
        agent_stop = AsyncMock(return_value=False)
    else:
        agent_stop = AsyncMock(side_effect=RuntimeError("private adapter fault"))

    handler, gate, send = _slash_handler(agent_stop=agent_stop)
    handler.controller.session_handler = SimpleNamespace(
        get_base_session_id=Mock(side_effect=RuntimeError("private anchor fault")),
        get_session_info=lambda _ctx: ("telegram_C1", "/tmp", "telegram_C1:/tmp"),
    )
    ctx = _slash_context(session_id=None)

    ok = await handler.handle_im_stop(ctx)

    assert ok is False
    gate.cancel.assert_not_awaited()
    agent_stop.assert_awaited_once()
    assert "suppress_stop_no_active_notice" not in ctx.platform_specific
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert "Error sending stop command:" in sent
    assert _T("command.stop.noActiveSession") not in sent
    assert "private anchor fault" not in sent
    assert "private adapter fault" not in sent


@pytest.mark.parametrize("where", ["find_session", "fallback"])
async def test_slash_stop_room_lookup_cancelled_error_propagates(enable_quota, where):
    if where == "find_session":
        fallback = AsyncMock(return_value=True)
        handler, gate, send = _slash_handler(handle_stop_mock=fallback)
        handler.sessions = SimpleNamespace(
            find_session_for_anchor=Mock(side_effect=asyncio.CancelledError())
        )
    else:
        fallback = AsyncMock(side_effect=asyncio.CancelledError())
        handler, gate, send = _slash_handler(handle_stop_mock=fallback)
        handler.sessions = SimpleNamespace(
            find_session_for_anchor=Mock(side_effect=RuntimeError("lookup fault"))
        )
    ctx = _slash_context(session_id=None)

    with pytest.raises(asyncio.CancelledError):
        await handler.handle_im_stop(ctx)

    gate.cancel.assert_not_awaited()
    assert send.await_count == 0
    assert "suppress_stop_no_active_notice" not in ctx.platform_specific
    if where == "find_session":
        fallback.assert_not_awaited()
    else:
        fallback.assert_awaited_once_with(ctx, "")


@pytest.mark.parametrize(
    ("lang", "expected"),
    [
        ("en", "Stopped. It will not continue when the quota returns."),
        ("zh", "已停止，额度恢复后不会自动继续。"),
    ],
)
async def test_inline_stop_wait_only_sends_localized_confirmation_once(enable_quota, lang, expected):
    handler, cancel, send = _inline_handler(
        cancel_result={"ok": True, "session_id": "ses_1", "status": "canceled"},
    )
    translator = get_translator(lang)
    handler._t = lambda key, **kwargs: translator(key, **kwargs)
    ctx = _inline_context()

    ok = await handler._handle_inline_stop(ctx)

    assert ok is True
    cancel.assert_awaited_once_with("ses_1", person_stop=True)
    send.assert_awaited_once_with(ctx, expected)


@pytest.mark.parametrize(
    "result",
    [
        {"ok": True, "session_id": "ses_1", "status": "cancel_requested"},
        {"ok": True, "session_id": "ses_1", "status": "cancel_requested", "interrupt_accepted": True},
        {"ok": True, "session_id": "ses_1", "status": "canceled", "interrupt_accepted": True},
        {"ok": True, "session_id": "ses_1", "status": "stale_released"},
    ],
    ids=["cancel_requested", "interrupt_accepted", "canceled_with_interrupt_accepted", "stale_released"],
)
async def test_inline_stop_active_turn_or_accepted_interrupt_sends_no_wait_line(enable_quota, result):
    handler, cancel, send = _inline_handler(cancel_result=result)
    ctx = _inline_context()

    ok = await handler._handle_inline_stop(ctx)

    assert ok is True
    cancel.assert_awaited_once_with("ses_1", person_stop=True)
    assert send.await_count == 0


async def test_inline_stop_wait_only_send_failure_still_returns_true_without_stop_failed(enable_quota):
    handler, cancel, send = _inline_handler(
        cancel_result={"ok": True, "session_id": "ses_1", "status": "canceled"},
    )
    send.side_effect = RuntimeError("slack send error")
    ctx = _inline_context()

    ok = await handler._handle_inline_stop(ctx)

    assert ok is True
    cancel.assert_awaited_once_with("ses_1", person_stop=True)
    assert send.await_count == 1


@pytest.mark.parametrize(
    ("lang", "expected_wait", "expected_idle"),
    [
        (
            "en",
            "Stopped. It will not continue when the quota returns.",
            "No active session to stop for this channel.",
        ),
        (
            "zh",
            "已停止，额度恢复后不会自动继续。",
            "此频道没有要停止的活动会话。",
        ),
    ],
)
async def test_inline_stop_real_sqlite_wait_only_then_repeat_and_active_turn(
    managers, lang, expected_wait, expected_idle
):
    from storage import message_deliveries as store
    from storage.models import state_meta
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import SID, _evidence
    from tests.test_session_delivery_fsm import _activate

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        conn.execute(
            state_meta.insert().values(
                key="experimental.quota_auto_continue",
                value_json='{"enabled":true}',
                updated_at=store.turn_now_iso(),
            )
        )
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())

    gate.controller.session_turns = gate
    gate.controller.config = SimpleNamespace(language=lang)
    gate.controller.resolve_agent_for_context = lambda _ctx: "codex"
    handler = MessageHandler.__new__(MessageHandler)
    handler.controller = gate.controller
    handler.config = gate.controller.config
    handler.session_handler = SimpleNamespace(
        get_session_info=lambda _ctx: ("slack_T1", "/tmp", "slack_T1:/tmp"),
    )
    handler.sessions = SimpleNamespace(get_agent_session_row_id=Mock(return_value=None))
    handler._get_session_key = Mock(return_value="slack::C1")
    send = AsyncMock()
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)
    ctx = MessageContext(
        user_id="U1",
        channel_id="C1",
        thread_id="T1",
        message_id="m1",
        platform="slack",
        platform_specific={"agent_session_id": SID},
    )

    # 1. Wait-only inline 'stop' retires the wait and sends the localized confirmation once.
    assert await handler._handle_inline_stop(ctx) is True
    assert send.await_count == 1
    assert send.await_args.args == (ctx, expected_wait)

    # 2. Repeated inline 'stop' sends ordinary noActiveSession, not the wait line.
    assert await handler._handle_inline_stop(ctx) is False
    assert send.await_count == 2
    assert expected_idle in send.await_args.args[1]
    assert expected_wait not in send.await_args.args[1]

    # 3. Active Turn + wait: no extra wait-canceled line.
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
    await _activate(gate)
    assert await handler._handle_inline_stop(ctx) is True
    assert send.await_count == 2
