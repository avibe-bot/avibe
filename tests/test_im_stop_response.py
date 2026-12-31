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
_STOP_FAILED_COPY = {
    "en": "Couldn't confirm that it stopped; it may still be working. Send /new to start a new conversation.",
    "zh": "没能确认它已停下，可能还在做。发 /new 可以重新开始一段对话。",
}
_STOP_FAILED_SHORT_COPY = {
    "en": "Couldn't confirm that it stopped; it may still be working.",
    "zh": "没能确认它已停下，可能还在做。",
}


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
        session_handler=SimpleNamespace(get_base_session_id=lambda _ctx: "telegram_C1"),
        resolve_agent_run_target=lambda _ctx, **kw: SimpleNamespace(workdir="/tmp"),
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
        cancel=cancel,
    )
    controller = SimpleNamespace(
        resolve_agent_run_target=lambda _ctx, **kw: SimpleNamespace(workdir="/tmp"),
        session_turns=manager,
        resolve_agent_for_context=lambda _ctx: "vibey",
        agent_service=SimpleNamespace(handle_stop=AsyncMock(return_value=False)),
    )
    handler = MessageHandler.__new__(MessageHandler)
    handler.controller = controller
    handler.session_handler = SimpleNamespace(
        get_base_session_id=lambda _ctx: "slack_T1",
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


async def invoke_im_stop(gate, sid: str, *, inline: bool) -> None:
    """Invoke the real slash or inline IM Stop handler against ``gate`` for ``sid``."""
    controller = gate.controller
    if getattr(controller, "session_turns", None) is None:
        controller.session_turns = gate
    if getattr(controller, "session_handler", None) is None:
        controller.session_handler = SimpleNamespace(
            get_base_session_id=lambda _ctx: sid,
        )
    controller.resolve_agent_run_target = lambda _ctx, **kw: SimpleNamespace(workdir="/")
    send = AsyncMock()
    if inline:
        handler = MessageHandler.__new__(MessageHandler)
        handler.controller = controller
        handler.session_handler = controller.session_handler
        handler.sessions = SimpleNamespace(get_agent_session_row_id=Mock(return_value=None))
        handler._get_session_key = Mock(return_value="slack::C1")
        handler._t = lambda key, **kwargs: _T(key, **kwargs)
        handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)
        ctx = MessageContext(
            user_id="U1",
            channel_id="C1",
            thread_id="T1",
            message_id="m1",
            platform="slack",
            platform_specific={"agent_session_id": sid},
        )
        await handler._handle_inline_stop(ctx)
        return
    handler = CommandHandlers.__new__(CommandHandlers)
    handler.controller = controller
    handler._skip_bot_room = AsyncMock(return_value=False)
    handler._get_session_key = Mock(return_value="telegram::C1")
    handler._get_channel_context = lambda ctx: ctx
    handler._t = lambda key, **kwargs: _T(key, **kwargs)
    handler.sessions = SimpleNamespace(find_session_for_anchor=Mock(return_value=None))
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)
    ctx = MessageContext(
        user_id="U1",
        channel_id="C1",
        platform="telegram",
        message_id="m1",
        platform_specific={"command": "/stop", "agent_session_id": sid},
    )
    await handler.handle_im_stop(ctx)


@pytest.mark.parametrize(
    "failure_mode",
    ["exception", "stop_failed", "stop_failed_refused"],
)
@pytest.mark.parametrize("fallback_outcome", ["succeeds", "returns_false", "raises"])
async def test_slash_stop_falls_back_on_recoverable_cancel_failure(
    failure_mode, fallback_outcome
):
    cancel_kwargs = {}
    if failure_mode == "exception":
        cancel_kwargs["cancel_side_effect"] = RuntimeError("private fault")
    elif failure_mode == "stop_failed":
        cancel_kwargs["cancel_result"] = {"ok": False, "code": "stop_failed"}
    else:
        cancel_kwargs["cancel_result"] = {"ok": False, "code": "stop_failed", "reason": "refused"}

    if fallback_outcome == "succeeds":
        fallback = AsyncMock(return_value=True)
    elif fallback_outcome == "returns_false":
        fallback = AsyncMock(return_value=False)
    else:
        fallback = AsyncMock(side_effect=RuntimeError("private fallback fault"))

    handler, gate, send = _slash_handler(**cancel_kwargs, handle_stop_mock=fallback)
    ctx = _slash_context()

    ok = await handler.handle_im_stop(ctx)

    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
    fallback.assert_awaited_once_with(ctx, "")
    assert "suppress_stop_no_active_notice" not in ctx.platform_specific
    if fallback_outcome == "succeeds":
        assert ok is True
        assert send.await_count == 0
    else:
        assert ok is False
        assert send.await_count == 1
        sent = send.await_args.args[1]
        assert sent == _STOP_FAILED_SHORT_COPY["en"]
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
        {"ok": False, "code": "stop_unknown", "reason": "stop_unknown"},
        {"ok": False, "code": "stop_unknown", "reason": "receipt_failed", "interrupt_accepted": True},
    ],
    ids=["wait_only", "wait_and_stopped_turn", "stop_unknown", "accepted_interrupt_non_ok"],
)
async def test_slash_stop_never_falls_back_on_unretired_wait_or_accepted_interrupt(
    result,
):
    fallback = AsyncMock(return_value=True)
    handler, gate, send = _slash_handler(cancel_result=result, handle_stop_mock=fallback)
    ctx = _slash_context()

    ok = await handler.handle_im_stop(ctx)

    assert ok is False
    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
    fallback.assert_not_awaited()
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert sent == _STOP_FAILED_SHORT_COPY["en"]
    assert "No active session" not in sent
    assert "{error}" not in sent


async def test_slash_stop_accepted_interrupt_with_ok_uses_normal_ok_path():
    fallback = AsyncMock(return_value=True)
    handler, gate, send = _slash_handler(
        cancel_result={"ok": True, "status": "cancel_requested", "interrupt_accepted": True},
        handle_stop_mock=fallback,
    )
    ctx = _slash_context()

    ok = await handler.handle_im_stop(ctx)

    assert ok is True
    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
    fallback.assert_not_awaited()
    assert send.await_count == 0


@pytest.mark.parametrize("adapter_mode", ["succeeds", "returns_false", "raises_both"])
async def test_slash_stop_real_handle_stop_sends_at_most_one_answer(adapter_mode):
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
        assert sent == _STOP_FAILED_SHORT_COPY["en"]
        assert "No active session" not in sent
        assert "private fault" not in sent


async def test_slash_stop_not_in_flight_keeps_ordinary_no_active_answer():
    agent_stop = AsyncMock(return_value=False)
    handler, gate, send = _slash_handler(
        cancel_result={"ok": False, "code": "not_in_flight"},
        agent_stop=agent_stop,
    )
    ctx = _slash_context()

    ok = await handler.handle_im_stop(ctx)

    assert ok is False
    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
    agent_stop.assert_awaited_once()
    assert send.await_count == 1
    assert _T("command.stop.noActiveSession") in send.await_args.args[1]


async def test_slash_stop_unrecognised_room_skips_gate_and_uses_handle_stop(monkeypatch):
    import core.services.agent_run_target as target_mod

    monkeypatch.setattr(target_mod, "find_existing_session_for_context", Mock(return_value=None))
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


async def test_slash_stop_unrecognised_room_real_handle_stop_reports_adapter_error(monkeypatch):
    import core.services.agent_run_target as target_mod

    monkeypatch.setattr(target_mod, "find_existing_session_for_context", Mock(return_value=None))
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
    assert send.await_args.args[1] == _STOP_FAILED_SHORT_COPY["en"]
    assert "adapter error" not in send.await_args.args[1]


@pytest.mark.parametrize("where", ["gate", "fallback"])
async def test_slash_stop_propagates_cancelled_error(where):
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
async def test_inline_stop_maps_stop_failed_to_error_not_no_active(result):
    handler, cancel, send = _inline_handler(cancel_result=result)
    ctx = _inline_context()

    ok = await handler._handle_inline_stop(ctx)

    # An answered inline stop failure consumes the message so "stop" does not fall through as Agent input.
    assert ok is True
    cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert sent == _STOP_FAILED_SHORT_COPY["en"]
    assert _T("command.stop.noActiveSession") not in sent
    assert "{error}" not in sent


async def test_inline_stop_not_in_flight_keeps_no_active_session():
    handler, cancel, send = _inline_handler(cancel_result={"ok": False, "code": "not_in_flight"})
    ctx = _inline_context()

    consumed = await handler._handle_inline_stop(ctx)

    assert consumed is True
    cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
    assert send.await_count == 1
    assert _T("command.stop.noActiveSession") in send.await_args.args[1]


@pytest.mark.parametrize("missing", [False, True], ids=["stop_failed", "missing_agent"])
async def test_inline_stop_consumes_adapter_failure_without_a_session(missing):
    handler, cancel, send = _inline_handler()
    ctx = _inline_context()
    ctx.platform_specific.pop("agent_session_id")

    async def fail_stop(agent, request):
        if missing:
            raise KeyError(agent)
        request.stop_failure_reason = "refused"
        return False

    handler.controller.agent_service.handle_stop.side_effect = fail_stop
    handler._stream_terminal_error = AsyncMock()
    consumed = await handler._handle_inline_stop(ctx)

    cancel.assert_not_awaited()
    send.assert_awaited_once()
    assert ("not available" if missing else _STOP_FAILED_SHORT_COPY["en"]) in send.await_args.args[1]
    assert consumed is True


@pytest.mark.parametrize(
    "result",
    [
        {"ok": True, "status": "cancel_requested"},
        {"ok": True, "status": "cancel_requested", "interrupt_accepted": True},
    ],
    ids=["ok", "ok_interrupt_accepted"],
)
async def test_inline_stop_ok_sends_nothing(result):
    handler, cancel, send = _inline_handler(cancel_result=result)
    ctx = _inline_context()

    ok = await handler._handle_inline_stop(ctx)

    assert ok is True
    cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
    assert send.await_count == 0


async def test_inline_stop_exception_reports_stop_failed_and_consumes_message():
    handler, cancel, send = _inline_handler(cancel_side_effect=RuntimeError("private boom"))
    ctx = _inline_context()

    ok = await handler._handle_inline_stop(ctx)

    assert ok is True
    cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert sent == _STOP_FAILED_SHORT_COPY["en"]
    assert _T("command.stop.noActiveSession") not in sent
    assert "private boom" not in sent
    assert "{error}" not in sent


@pytest.mark.parametrize("sid_source", ["payload", "anchor"])
@pytest.mark.parametrize(
    "cancel_case",
    ["ok_turn", "ok_wait", "not_in_flight", "quota_wait_not_canceled", "interrupt_accepted"],
)
async def test_slash_stop_routes_through_gate_when_wait_lookup_raises(
    monkeypatch, sid_source, cancel_case
):
    import core.services.agent_run_target as target_mod

    monkeypatch.setattr(
        target_mod,
        "find_existing_session_for_context",
        Mock(return_value={"id": "ses_1"} if sid_source == "anchor" else None),
    )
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

    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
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
        assert sent == _STOP_FAILED_SHORT_COPY["en"]
        assert "No active session" not in sent
        assert "private lookup fault" not in sent


@pytest.mark.parametrize("wait_state", ["lookup_raises", "confirmed_wait"])
@pytest.mark.parametrize("gate_failure", ["exception", "stop_failed", "stop_unknown"])
@pytest.mark.parametrize("fallback_ok", [True, False])
async def test_slash_stop_unretired_wait_risk_never_hides_behind_fallback_success(
    wait_state, gate_failure, fallback_ok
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

    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
    if gate_failure == "stop_unknown":
        fallback.assert_not_awaited()
    else:
        fallback.assert_awaited_once_with(ctx, "")
    assert "suppress_stop_no_active_notice" not in ctx.platform_specific
    assert ok is False
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert sent == _STOP_FAILED_SHORT_COPY["en"]
    assert "No active session" not in sent
    assert "private lookup fault" not in sent
    assert "private cancel fault" not in sent
    assert "{error}" not in sent


async def test_slash_stop_wait_lookup_cancelled_error_propagates():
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
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import SID, _evidence
    from tests.test_session_delivery_fsm import _activate

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        wait_id = quota.pending(conn, SID)["id"]
    if active:
        turn_id, _ = await _activate(gate)
    gate.controller.session_turns = gate
    gate.controller.resolve_agent_for_context = lambda _ctx: "codex"
    handler = MessageHandler.__new__(MessageHandler)
    handler.controller = gate.controller
    handler.session_handler = SimpleNamespace(
        get_base_session_id=lambda _ctx: "slack_T1",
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
    assert ok is True
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert sent == _STOP_FAILED_SHORT_COPY["en"]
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
async def test_slash_stop_wait_only_sends_localized_confirmation_once(lang, expected):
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
    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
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
async def test_slash_stop_active_turn_ok_sends_no_wait_line(result):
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
    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
    fallback.assert_not_awaited()
    assert send.await_count == 0


async def test_slash_stop_wait_only_respects_suppress_notice_flag():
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
    gate.cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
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
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import SID, _evidence
    from tests.test_session_delivery_fsm import _activate

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())

    gate.controller.session_turns = gate
    gate.controller.config = SimpleNamespace(language=lang)
    gate.controller.session_handler = SimpleNamespace(get_base_session_id=lambda _ctx: "telegram_C1")
    gate.controller.resolve_agent_run_target = lambda _ctx, **kw: SimpleNamespace(workdir="/tmp")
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
    from storage import quota_continuations as quota
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import SID, _evidence

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
        conn.exec_driver_sql(
            "CREATE TRIGGER fail_retire AFTER UPDATE ON message_deliveries "
            "WHEN NEW.state='retired' BEGIN SELECT RAISE(ABORT, 'retirement fault'); END"
        )

    gate.controller.session_turns = gate
    gate.controller.config = SimpleNamespace(language="en")
    gate.controller.session_handler = SimpleNamespace(get_base_session_id=lambda _ctx: "telegram_C1")
    gate.controller.resolve_agent_run_target = lambda _ctx, **kw: SimpleNamespace(workdir="/tmp")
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
    assert sent == _STOP_FAILED_SHORT_COPY["en"]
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
    from sqlalchemy import event
    from storage import message_deliveries as store, quota_continuations as quota
    from storage.models import agent_sessions
    from storage.settings_service import upsert_scope
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import SID, _evidence
    from tests.test_session_delivery_fsm import _activate

    has_wait = scenario in {"wait_only", "wait_and_active_turn"}
    has_turn = scenario in {"wait_and_active_turn", "active_turn_only"}

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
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
    gate.controller.session_handler = SimpleNamespace(get_base_session_id=lambda _ctx: "telegram_C1")
    gate.controller.resolve_agent_run_target = lambda _ctx, **kw: SimpleNamespace(workdir="/tmp")
    gate.controller.agent_service.handle_stop = fake_agent_stop

    handler = CommandHandlers.__new__(CommandHandlers)
    handler.controller = gate.controller
    handler.config = gate.controller.config
    handler._skip_bot_room = AsyncMock(return_value=False)
    handler._get_session_key = Mock(return_value="telegram::C1")
    send = AsyncMock()
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)

    def fail_room_lookup(conn, cursor, sql, params, *rest):
        if sql.startswith("SELECT") and "scopes" in sql:
            raise sqlite3.OperationalError("private room lookup fault")

    event.listen(engine, "before_cursor_execute", fail_room_lookup)
    try:
        ctx = _slash_context(session_id=None)
        ok = await handler.handle_im_stop(ctx)
    finally:
        event.remove(engine, "before_cursor_execute", fail_room_lookup)

    assert ok is False
    assert len(interrupted_requests) == 1
    assert "suppress_stop_no_active_notice" not in ctx.platform_specific
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert sent == _STOP_FAILED_SHORT_COPY["en"]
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
    ["unknown_room_idle", "unknown_room_active", "archived_session"],
)
async def test_slash_stop_real_sqlite_empty_lookup_unchanged(
    managers, monkeypatch, case
):
    import core.services.agent_run_target as target_mod
    from storage import message_deliveries as store
    from storage.models import agent_sessions
    from storage.settings_service import upsert_scope
    from tests.test_quota_continuation import SID

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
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

    find_spy = Mock(wraps=target_mod.find_existing_session_for_context)
    monkeypatch.setattr(target_mod, "find_existing_session_for_context", find_spy)

    active = case == "unknown_room_active"
    agent_stop = AsyncMock(return_value=active)
    gate.controller.session_turns = gate
    gate.controller.config = SimpleNamespace(language="en")
    gate.controller.session_handler = SimpleNamespace(
        get_base_session_id=lambda _ctx: "telegram_unknown" if case.startswith("unknown_room") else "telegram_C1",
    )
    gate.controller.resolve_agent_run_target = lambda _ctx, **kw: SimpleNamespace(workdir="/tmp")
    gate.controller.agent_service.handle_stop = agent_stop

    handler = CommandHandlers.__new__(CommandHandlers)
    handler.controller = gate.controller
    handler.config = gate.controller.config
    handler._skip_bot_room = AsyncMock(return_value=False)
    handler._get_session_key = Mock(return_value="telegram::C1")
    send = AsyncMock()
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)

    ctx = _slash_context(session_id=None)
    ok = await handler.handle_im_stop(ctx)

    agent_stop.assert_awaited_once()
    find_spy.assert_called_once()
    assert ok is active
    if active:
        assert send.await_count == 0
    else:
        assert send.await_count == 1
        assert _T("command.stop.noActiveSession") in send.await_args.args[1]
        assert _STOP_FAILED_COPY["en"] not in send.await_args.args[1]


@pytest.mark.parametrize("fallback_mode", ["succeeds", "returns_false", "raises_adapter"])
async def test_slash_stop_base_session_id_exception_reuses_fallback_with_one_error(
    fallback_mode
):
    if fallback_mode == "succeeds":
        agent_stop = AsyncMock(return_value=True)
    elif fallback_mode == "returns_false":
        agent_stop = AsyncMock(return_value=False)
    else:
        agent_stop = AsyncMock(side_effect=RuntimeError("private adapter fault"))

    handler, gate, send = _slash_handler(agent_stop=agent_stop)
    handler.controller.session_handler = SimpleNamespace(
        get_base_session_id=Mock(side_effect=[RuntimeError("private anchor fault"), "telegram_C1"]),
    )
    ctx = _slash_context(session_id=None)

    ok = await handler.handle_im_stop(ctx)

    assert ok is False
    gate.cancel.assert_not_awaited()
    agent_stop.assert_awaited_once()
    assert "suppress_stop_no_active_notice" not in ctx.platform_specific
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert sent == _STOP_FAILED_SHORT_COPY["en"]
    assert _T("command.stop.noActiveSession") not in sent
    assert "private anchor fault" not in sent
    assert "private adapter fault" not in sent


@pytest.mark.parametrize("where", ["find_session", "fallback"])
async def test_slash_stop_room_lookup_cancelled_error_propagates(monkeypatch, where):
    import core.services.agent_run_target as target_mod

    if where == "find_session":
        fallback = AsyncMock(return_value=True)
        handler, gate, send = _slash_handler(handle_stop_mock=fallback)
        monkeypatch.setattr(
            target_mod,
            "find_existing_session_for_context",
            Mock(side_effect=asyncio.CancelledError()),
        )
    else:
        fallback = AsyncMock(side_effect=asyncio.CancelledError())
        handler, gate, send = _slash_handler(handle_stop_mock=fallback)
        monkeypatch.setattr(
            target_mod,
            "find_existing_session_for_context",
            Mock(side_effect=RuntimeError("lookup fault")),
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
async def test_inline_stop_wait_only_sends_localized_confirmation_once(lang, expected):
    handler, cancel, send = _inline_handler(
        cancel_result={"ok": True, "session_id": "ses_1", "status": "canceled"},
    )
    translator = get_translator(lang)
    handler._t = lambda key, **kwargs: translator(key, **kwargs)
    ctx = _inline_context()

    ok = await handler._handle_inline_stop(ctx)

    assert ok is True
    cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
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
async def test_inline_stop_active_turn_or_accepted_interrupt_sends_no_wait_line(result):
    handler, cancel, send = _inline_handler(cancel_result=result)
    ctx = _inline_context()

    ok = await handler._handle_inline_stop(ctx)

    assert ok is True
    cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
    assert send.await_count == 0


async def test_inline_stop_wait_only_send_failure_still_returns_true_without_stop_failed():
    handler, cancel, send = _inline_handler(
        cancel_result={"ok": True, "session_id": "ses_1", "status": "canceled"},
    )
    send.side_effect = RuntimeError("slack send error")
    ctx = _inline_context()

    ok = await handler._handle_inline_stop(ctx)

    assert ok is True
    cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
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
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import SID, _evidence
    from tests.test_session_delivery_fsm import _activate

    gate, _, engine, _, _ = managers
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())

    gate.controller.session_turns = gate
    gate.controller.config = SimpleNamespace(language=lang)
    gate.controller.resolve_agent_for_context = lambda _ctx: "codex"
    handler = MessageHandler.__new__(MessageHandler)
    handler.controller = gate.controller
    handler.config = gate.controller.config
    handler.session_handler = SimpleNamespace(
        get_base_session_id=lambda _ctx: "slack_T1",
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
    assert await handler._handle_inline_stop(ctx) is True
    assert send.await_count == 2
    assert expected_idle in send.await_args.args[1]
    assert expected_wait not in send.await_args.args[1]

    # 3. Active Turn + wait: no extra wait-canceled line.
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=SID, evidence=_evidence())
    await _activate(gate)
    assert await handler._handle_inline_stop(ctx) is True
    assert send.await_count == 2


def _seed_scope_settings(conn, scope_id: str, *, workdir: str) -> None:
    from storage.models import scope_settings

    conn.execute(
        scope_settings.insert().values(
            scope_id=scope_id,
            enabled=1,
            role=None,
            workdir=workdir,
            agent_name="codex",
            agent_backend="codex",
            agent_variant="codex",
            model=None,
            reasoning_effort=None,
            require_mention=None,
            settings_version=1,
            settings_json="{}",
            created_at="2026-06-04T05:00:00Z",
            updated_at="2026-06-04T05:00:00Z",
        )
    )


def _db_session_snapshot(engine):
    from sqlalchemy import select
    from storage.models import agent_sessions, scopes

    with engine.connect() as conn:
        session_rows = conn.execute(
            select(agent_sessions.c.id, agent_sessions.c.scope_id, agent_sessions.c.session_anchor)
            .order_by(agent_sessions.c.id)
        ).all()
        scope_ids = sorted(conn.scalars(select(scopes.c.id)).all())
    return (
        len(session_rows),
        len(scope_ids),
        {row.id: (row.scope_id, row.session_anchor) for row in session_rows},
    )


def _platform_im_client_stub(platform: str, send: AsyncMock):
    use_dm_threads = platform in {"slack", "lark"}
    use_msg_id_channel = platform != "telegram"
    use_thread_reply = platform != "wechat"
    return SimpleNamespace(
        send_message=send,
        should_use_thread_for_reply=lambda: use_thread_reply,
        should_use_thread_for_dm_session=lambda: use_dm_threads,
        should_use_message_id_for_channel_session=lambda _ctx=None: use_msg_id_channel,
    )


@pytest.mark.parametrize(
    "case",
    [
        "slack_channel",
        "slack_thread",
        "slack_dm",
        "slack_dm_thread",
        "discord_channel",
        "discord_thread",
        "telegram_group",
        "telegram_topic_no_settings",
        "telegram_topic_with_settings",
        "telegram_topic_legacy_anchor",
        "telegram_dm",
        "lark_thread",
        "wechat_dm",
    ],
)
async def test_im_stop_matches_ordinary_session_across_platforms_without_mutating_db(
    managers, tmp_path, case
):
    from config.v2_settings import make_thread_native_id
    from core.handlers.session_handler import SessionHandler
    from core.message_context import build_context_session_key, resolve_context_thread_id
    from core.services.agent_run_target import resolve_agent_run_target
    from storage import message_deliveries as store, quota_continuations as quota
    from storage.models import agent_sessions
    from storage.settings_service import upsert_scope
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import _evidence

    gate, _, engine, _, _ = managers
    workdir = str(tmp_path)
    now = store.turn_now_iso()

    specs = {
        "slack_channel": (
            "slack",
            ("channel", "C1"),
            None,
            MessageContext(user_id="U1", channel_id="C1", platform="slack", message_id=None, platform_specific={"platform": "slack", "is_dm": False}),
            MessageContext(user_id="U1", channel_id="C1", platform="slack", message_id="trig1", platform_specific={"platform": "slack", "command": "/stop", "trigger_id": "trig1", "is_dm": False}),
            None,
        ),
        "slack_thread": (
            "slack",
            ("channel", "C1"),
            None,
            MessageContext(user_id="U1", channel_id="C1", thread_id="1700.001", message_id="1700.002", platform="slack", platform_specific={"platform": "slack", "is_dm": False}),
            MessageContext(user_id="U1", channel_id="C1", thread_id="1700.001", message_id="trig2", platform="slack", platform_specific={"platform": "slack", "command": "/stop", "trigger_id": "trig2", "is_dm": False}),
            MessageContext(user_id="U1", channel_id="C1", thread_id="1700.001", message_id="1700.003", platform="slack", platform_specific={"platform": "slack", "is_dm": False}),
        ),
        "slack_dm": (
            "slack",
            ("user", "U1"),
            None,
            MessageContext(user_id="U1", channel_id="D1", platform="slack", message_id=None, platform_specific={"platform": "slack", "is_dm": True}),
            MessageContext(user_id="U1", channel_id="D1", platform="slack", message_id="trig3", platform_specific={"platform": "slack", "command": "/stop", "trigger_id": "trig3", "is_dm": True}),
            None,
        ),
        "slack_dm_thread": (
            "slack",
            ("user", "U1"),
            None,
            MessageContext(user_id="U1", channel_id="D1", thread_id="1700.009", message_id="1700.010", platform="slack", platform_specific={"platform": "slack", "is_dm": True}),
            MessageContext(user_id="U1", channel_id="D1", thread_id="1700.009", message_id="trig4", platform="slack", platform_specific={"platform": "slack", "command": "/stop", "trigger_id": "trig4", "is_dm": True}),
            MessageContext(user_id="U1", channel_id="D1", thread_id="1700.009", message_id="1700.011", platform="slack", platform_specific={"platform": "slack", "is_dm": True}),
        ),
        "discord_channel": (
            "discord",
            ("channel", "111"),
            None,
            MessageContext(user_id="U1", channel_id="111", platform="discord", message_id=None, platform_specific={"platform": "discord", "is_dm": False}),
            MessageContext(user_id="U1", channel_id="111", platform="discord", message_id=None, platform_specific={"platform": "discord", "is_dm": False}),
            None,
        ),
        "discord_thread": (
            "discord",
            ("channel", "111"),
            None,
            MessageContext(user_id="U1", channel_id="111", thread_id="222", message_id="333", platform="discord", platform_specific={"platform": "discord", "is_dm": False}),
            MessageContext(user_id="U1", channel_id="111", thread_id="222", message_id=None, platform_specific={"platform": "discord", "is_dm": False}),
            MessageContext(user_id="U1", channel_id="111", thread_id="222", message_id="334", platform="discord", platform_specific={"platform": "discord", "is_dm": False}),
        ),
        "telegram_group": (
            "telegram",
            ("channel", "-1001"),
            None,
            MessageContext(user_id="U1", channel_id="-1001", thread_id=None, message_id="50", platform="telegram", platform_specific={"is_dm": False, "chat_type": "supergroup", "is_forum": False, "is_topic_message": False}),
            MessageContext(user_id="U1", channel_id="-1001", thread_id=None, message_id="51", platform="telegram", platform_specific={"is_dm": False, "chat_type": "supergroup", "is_forum": False, "is_topic_message": False}),
            None,
        ),
        "telegram_topic_no_settings": (
            "telegram",
            ("channel", "-1001"),
            None,
            MessageContext(user_id="U1", channel_id="-1001", thread_id="42", message_id="60", platform="telegram", platform_specific={"is_dm": False, "chat_type": "supergroup", "is_forum": True, "is_topic_message": True}),
            MessageContext(user_id="U1", channel_id="-1001", thread_id="42", message_id="61", platform="telegram", platform_specific={"is_dm": False, "chat_type": "supergroup", "is_forum": True, "is_topic_message": True}),
            MessageContext(user_id="U1", channel_id="-1001", thread_id="42", message_id="62", platform="telegram", platform_specific={"is_dm": False, "chat_type": "supergroup", "is_forum": True, "is_topic_message": True}),
        ),
        "telegram_topic_with_settings": (
            "telegram",
            ("channel", "-1001"),
            ("thread", make_thread_native_id("-1001", "42")),
            MessageContext(user_id="U1", channel_id="-1001", thread_id="42", message_id="70", platform="telegram", platform_specific={"is_dm": False, "chat_type": "supergroup", "is_forum": True, "is_topic_message": True}),
            MessageContext(user_id="U1", channel_id="-1001", thread_id="42", message_id="71", platform="telegram", platform_specific={"is_dm": False, "chat_type": "supergroup", "is_forum": True, "is_topic_message": True}),
            MessageContext(user_id="U1", channel_id="-1001", thread_id="42", message_id="72", platform="telegram", platform_specific={"is_dm": False, "chat_type": "supergroup", "is_forum": True, "is_topic_message": True}),
        ),
        "telegram_topic_legacy_anchor": (
            "telegram",
            ("channel", "-1001"),
            ("thread", make_thread_native_id("-1001", "42")),
            MessageContext(user_id="U1", channel_id="-1001", thread_id="42", message_id="80", platform="telegram", platform_specific={"is_dm": False, "chat_type": "supergroup", "is_forum": True, "is_topic_message": True}),
            MessageContext(user_id="U1", channel_id="-1001", thread_id="42", message_id="81", platform="telegram", platform_specific={"is_dm": False, "chat_type": "supergroup", "is_forum": True, "is_topic_message": True}),
            MessageContext(user_id="U1", channel_id="-1001", thread_id="42", message_id="82", platform="telegram", platform_specific={"is_dm": False, "chat_type": "supergroup", "is_forum": True, "is_topic_message": True}),
        ),
        "telegram_dm": (
            "telegram",
            ("user", "555"),
            None,
            MessageContext(user_id="555", channel_id="555", thread_id=None, message_id="90", platform="telegram", platform_specific={"is_dm": True, "chat_type": "private", "is_forum": False, "is_topic_message": False}),
            MessageContext(user_id="555", channel_id="555", thread_id=None, message_id="91", platform="telegram", platform_specific={"is_dm": True, "chat_type": "private", "is_forum": False, "is_topic_message": False}),
            None,
        ),
        "lark_thread": (
            "lark",
            ("channel", "oc_1"),
            None,
            MessageContext(user_id="ou_1", channel_id="oc_1", thread_id="om_root", message_id="om_1", platform="lark", platform_specific={"platform": "lark", "is_dm": False}),
            MessageContext(user_id="ou_1", channel_id="oc_1", thread_id="om_root", message_id="om_2", platform="lark", platform_specific={"platform": "lark", "is_dm": False}),
            MessageContext(user_id="ou_1", channel_id="oc_1", thread_id="om_root", message_id="om_3", platform="lark", platform_specific={"platform": "lark", "is_dm": False}),
        ),
        "wechat_dm": (
            "wechat",
            ("user", "wx_u1"),
            None,
            MessageContext(user_id="wx_u1", channel_id="wx_u1", thread_id=None, message_id="wx_1", platform="wechat", platform_specific={"platform": "wechat", "is_dm": True}),
            MessageContext(user_id="wx_u1", channel_id="wx_u1", thread_id=None, message_id="wx_2", platform="wechat", platform_specific={"platform": "wechat", "is_dm": True}),
            None,
        ),
    }

    platform, primary_scope, topic_scope, ordinary_ctx, slash_ctx, inline_ctx = specs[case]

    with engine.begin() as conn:
        primary_id = upsert_scope(conn, platform, primary_scope[0], primary_scope[1], now=now)
        _seed_scope_settings(conn, primary_id, workdir=workdir)
        if topic_scope is not None:
            topic_id = upsert_scope(
                conn,
                platform,
                topic_scope[0],
                topic_scope[1],
                now=now,
                parent_scope_id=primary_id,
            )
            _seed_scope_settings(conn, topic_id, workdir=workdir)

    send = AsyncMock()
    im_client = _platform_im_client_stub(platform, send)
    controller = gate.controller
    controller.sqlite_engine = engine
    controller.session_turns = gate
    controller.primary_platform = platform
    controller.config = SimpleNamespace(platform=platform, language="en")
    controller.im_client = im_client
    controller.get_im_client_for_context = lambda _ctx: im_client
    controller.agent_service = SimpleNamespace(
        agents={"codex": object()},
        default_agent="codex",
        _turn_gates={},
        handle_stop=AsyncMock(return_value=False),
    )
    controller._get_session_key = lambda ctx: build_context_session_key(ctx, platform=platform)
    controller.get_cwd = lambda ctx: resolve_agent_run_target(
        ctx, controller=controller, create_session=False
    ).workdir
    controller.resolve_agent_run_target = lambda ctx, base_session_id=None, source="human", create_session=True: (
        resolve_agent_run_target(
            ctx,
            controller=controller,
            base_session_id=base_session_id,
            source=source,
            create_session=create_session,
        )
    )

    session_handler = SessionHandler.__new__(SessionHandler)
    session_handler.controller = controller
    session_handler.config = controller.config
    session_handler.im_client = im_client
    controller.session_handler = session_handler

    # Let the ORDINARY message path create the Session row.
    base_id = session_handler.get_base_session_id(ordinary_ctx)
    target = resolve_agent_run_target(ordinary_ctx, controller=controller, base_session_id=base_id)
    sid = target.agent_session_id
    assert sid

    if case == "telegram_topic_legacy_anchor":
        with engine.begin() as conn:
            conn.execute(
                agent_sessions.update()
                .where(agent_sessions.c.id == sid)
                .values(session_anchor="telegram_42")
            )

    before_snapshot = _db_session_snapshot(engine)

    # /stop must resolve to the exact same Session id without mutating sessions, scopes, or anchors.
    with engine.begin() as conn:
        seed_failed_notice(conn, session_id=sid, evidence=_evidence())

    cmd_handler = CommandHandlers.__new__(CommandHandlers)
    cmd_handler.controller = controller
    cmd_handler.config = controller.config
    cmd_handler.im_client = im_client
    cmd_handler._skip_bot_room = AsyncMock(return_value=False)

    assert await cmd_handler.handle_im_stop(slash_ctx) is True
    assert send.await_count == 1
    assert send.await_args.args[1] == "Stopped. It will not continue when the quota returns."
    with engine.connect() as conn:
        assert quota.pending(conn, sid) is None
    assert _db_session_snapshot(engine) == before_snapshot

    # Typed "stop" (where the platform reaches it) must resolve to the exact same Session id too.
    if inline_ctx is not None:
        assert resolve_context_thread_id(inline_ctx) or inline_ctx.thread_id
        with engine.begin() as conn:
            seed_failed_notice(conn, session_id=sid, evidence=_evidence())

        msg_handler = MessageHandler.__new__(MessageHandler)
        msg_handler.controller = controller
        msg_handler.config = controller.config
        msg_handler.im_client = im_client
        msg_handler.session_handler = session_handler
        msg_handler.sessions = SimpleNamespace()

        send.reset_mock()
        assert await msg_handler._handle_inline_stop(inline_ctx) is True
        assert send.await_count == 1
        assert send.await_args.args[1] == "Stopped. It will not continue when the quota returns."
        with engine.connect() as conn:
            assert quota.pending(conn, sid) is None
        assert _db_session_snapshot(engine) == before_snapshot


async def _start_blocked_prewrite_turn(gate, sid: str, monkeypatch) -> str:
    """Start a real durable Turn paused in ``starting`` prewrite phase until canceled."""
    from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, set_dispatch_phase
    from core.services.dispatch import TurnDispatchOutcome
    from core.session_turns import DeliveryRequest, SessionTurnManager
    from tests.test_session_delivery_fsm import _context

    gate._run = SessionTurnManager._run.__get__(gate, SessionTurnManager)
    gate.controller.emit_agent_message = AsyncMock()
    gate.controller.scheduled_task_service = SimpleNamespace(
        settle_agent_runs_without_result=lambda *_args, **_kwargs: None,
    )
    entered = asyncio.Event()

    async def blocked_prewrite(_controller, dispatch_context, *_args, **_kwargs):
        set_dispatch_phase(dispatch_context, DISPATCH_PHASE_PREWRITE)
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return TurnDispatchOutcome(
                error=None,
                settled_by=None,
                backend_dispatch_attempted=False,
            )

    monkeypatch.setattr("core.session_turns.dispatch_turn_with_outcome", blocked_prewrite)
    admission = await gate.deliver(
        DeliveryRequest(sid, "p3", "working", source="harness"),
        context=_context(sid),
    )
    assert admission.turn_id
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    return admission.turn_id


@pytest.mark.parametrize("has_topic_settings", [False, True], ids=["channel_scope", "topic_settings_scope"])
@pytest.mark.parametrize("state", ["wait_only", "wait_and_active_turn", "starting_turn"])
@pytest.mark.parametrize("entry", ["slash", "inline"])
async def test_telegram_topic_stop_handles_wait_active_turn_and_starting_turn(
    managers, monkeypatch, tmp_path, has_topic_settings, state, entry
):
    from config.v2_settings import make_thread_native_id
    from core.handlers.session_handler import SessionHandler
    from core.message_context import build_context_session_key
    from core.services.agent_run_target import resolve_agent_run_target
    from core.session_turns import DeliveryRequest
    from storage import message_deliveries as store, quota_continuations as quota
    from storage.settings_service import upsert_scope
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import _evidence
    from tests.test_session_delivery_fsm import _activate, _context

    gate, _, engine, _, _ = managers
    workdir = str(tmp_path)
    now = store.turn_now_iso()

    with engine.begin() as conn:
        channel_scope_id = upsert_scope(conn, "telegram", "channel", "-1001", now=now)
        _seed_scope_settings(conn, channel_scope_id, workdir=workdir)
        if has_topic_settings:
            topic_scope_id = upsert_scope(
                conn,
                "telegram",
                "thread",
                make_thread_native_id("-1001", "42"),
                now=now,
                parent_scope_id=channel_scope_id,
            )
            _seed_scope_settings(conn, topic_scope_id, workdir=workdir)

    send = AsyncMock()
    im_client = _platform_im_client_stub("telegram", send)
    controller = gate.controller
    controller.sqlite_engine = engine
    controller.session_turns = gate
    controller.primary_platform = "telegram"
    controller.config = SimpleNamespace(platform="telegram", language="en")
    controller.im_client = im_client
    controller.get_im_client_for_context = lambda _ctx: im_client
    controller.agent_service = SimpleNamespace(
        agents={"codex": object()},
        default_agent="codex",
        _turn_gates={},
        handle_stop=AsyncMock(return_value=False),
    )
    controller._get_session_key = lambda ctx: build_context_session_key(ctx, platform="telegram")
    controller.get_cwd = lambda ctx: resolve_agent_run_target(
        ctx, controller=controller, create_session=False
    ).workdir
    controller.resolve_agent_run_target = lambda ctx, base_session_id=None, source="human", create_session=True: (
        resolve_agent_run_target(
            ctx,
            controller=controller,
            base_session_id=base_session_id,
            source=source,
            create_session=create_session,
        )
    )

    session_handler = SessionHandler.__new__(SessionHandler)
    session_handler.controller = controller
    session_handler.config = controller.config
    session_handler.im_client = im_client
    controller.session_handler = session_handler

    def _tg_topic_ctx(msg_id: str) -> MessageContext:
        return MessageContext(
            user_id="U1",
            channel_id="-1001",
            thread_id="42",
            message_id=msg_id,
            platform="telegram",
            platform_specific={
                "is_dm": False,
                "chat_type": "supergroup",
                "chat_title": "Forum",
                "is_forum": True,
                "is_topic_message": True,
            },
        )

    ordinary = _tg_topic_ctx("100")
    sid = resolve_agent_run_target(
        ordinary,
        controller=controller,
        base_session_id=session_handler.get_base_session_id(ordinary),
    ).agent_session_id
    assert sid
    before_snapshot = _db_session_snapshot(engine)

    turn_id = None
    if state in {"wait_only", "wait_and_active_turn"}:
        with engine.begin() as conn:
            seed_failed_notice(conn, session_id=sid, evidence=_evidence())
    if state == "wait_and_active_turn":
        turn_ctx = _context(sid)
        admitted = await gate.deliver(
            DeliveryRequest(session_id=sid, priority="p3", content="primary"),
            context=turn_ctx,
        )
        assert admitted.turn_id
        turn_id = admitted.turn_id
        turn_ctx.platform_specific["turn_token"] = turn_id
        turn_ctx.platform_specific["agent_runtime_turn_token"] = f"runtime-{turn_id}"
        gate._active_identity = lambda _backend, _session_id, logical_id: (
            logical_id,
            f"native-{logical_id}",
        )
        gate.on_native_start(
            turn_ctx,
            backend="codex",
            runtime_key=f"runtime-key-{turn_id}",
            runtime_turn_id=f"runtime-{turn_id}",
        )
    elif state == "starting_turn":
        turn_id = await _start_blocked_prewrite_turn(gate, sid, monkeypatch)

    stop_ctx = _tg_topic_ctx("101")
    if entry == "slash":
        cmd_handler = CommandHandlers.__new__(CommandHandlers)
        cmd_handler.controller = controller
        cmd_handler.config = controller.config
        cmd_handler.im_client = im_client
        cmd_handler._skip_bot_room = AsyncMock(return_value=False)
        ok = await cmd_handler.handle_im_stop(stop_ctx)
    else:
        msg_handler = MessageHandler.__new__(MessageHandler)
        msg_handler.controller = controller
        msg_handler.config = controller.config
        msg_handler.im_client = im_client
        msg_handler.session_handler = session_handler
        msg_handler.sessions = SimpleNamespace()
        ok = await msg_handler._handle_inline_stop(stop_ctx)

    assert ok is True
    assert _db_session_snapshot(engine) == before_snapshot
    with engine.connect() as conn:
        assert quota.pending(conn, sid) is None
        if state == "wait_only":
            assert send.await_count == 1
            assert send.await_args.args[1] == "Stopped. It will not continue when the quota returns."
            assert store.active_turn(conn, sid) is None
        elif state == "wait_and_active_turn":
            assert send.await_count == 0
            assert store.get_turn(conn, turn_id)["control_receipt_outcome"] == "accepted"
        else:
            assert send.await_count == 0
            stopped_turn = store.get_turn(conn, turn_id)
            assert stopped_turn["state"] == "terminal"
            assert stopped_turn["terminal_outcome"] == "not_written"
            assert stopped_turn["settled_by"] == "stopped"
            assert store.active_turn(conn, sid) is None


@pytest.mark.parametrize("entry", ["slash", "inline"])
async def test_stop_on_unknown_thread_does_not_create_session_row(managers, tmp_path, entry):
    from core.handlers.session_handler import SessionHandler
    from core.message_context import build_context_session_key
    from core.services.agent_run_target import resolve_agent_run_target
    from storage import message_deliveries as store
    from storage.settings_service import upsert_scope

    gate, _, engine, _, _ = managers
    now = store.turn_now_iso()
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, "slack", "channel", "C_EMPTY", now=now)
        _seed_scope_settings(conn, scope_id, workdir=str(tmp_path))

    send = AsyncMock()
    im_client = _platform_im_client_stub("slack", send)
    controller = gate.controller
    controller.sqlite_engine = engine
    controller.session_turns = gate
    controller.primary_platform = "slack"
    controller.config = SimpleNamespace(platform="slack", language="en")
    controller.im_client = im_client
    controller.get_im_client_for_context = lambda _ctx: im_client
    controller.agent_service = SimpleNamespace(
        agents={"codex": object()},
        default_agent="codex",
        _turn_gates={},
        handle_stop=AsyncMock(return_value=False),
    )
    controller._get_session_key = lambda ctx: build_context_session_key(ctx, platform="slack")
    controller.get_cwd = lambda ctx: resolve_agent_run_target(
        ctx, controller=controller, create_session=False
    ).workdir
    controller.resolve_agent_run_target = lambda ctx, base_session_id=None, source="human", create_session=True: (
        resolve_agent_run_target(
            ctx,
            controller=controller,
            base_session_id=base_session_id,
            source=source,
            create_session=create_session,
        )
    )
    session_handler = SessionHandler.__new__(SessionHandler)
    session_handler.controller = controller
    session_handler.config = controller.config
    session_handler.im_client = im_client
    controller.session_handler = session_handler

    before_snapshot = _db_session_snapshot(engine)
    ctx = MessageContext(
        user_id="U1",
        channel_id="C_EMPTY",
        thread_id="1700.999",
        message_id="1700.999",
        platform="slack",
        platform_specific={"platform": "slack", "is_dm": False},
    )

    if entry == "slash":
        cmd_handler = CommandHandlers.__new__(CommandHandlers)
        cmd_handler.controller = controller
        cmd_handler.config = controller.config
        cmd_handler.im_client = im_client
        cmd_handler._skip_bot_room = AsyncMock(return_value=False)
        assert await cmd_handler.handle_im_stop(ctx) is False
    else:
        msg_handler = MessageHandler.__new__(MessageHandler)
        msg_handler.controller = controller
        msg_handler.config = controller.config
        msg_handler.im_client = im_client
        msg_handler.session_handler = session_handler
        msg_handler.sessions = SimpleNamespace()
        assert await msg_handler._handle_inline_stop(ctx) is True
    assert send.await_count == 1
    assert _T("command.stop.noActiveSession") in send.await_args.args[1]
    assert _db_session_snapshot(engine) == before_snapshot


@pytest.mark.parametrize(
    "case",
    [
        "lookup_failed",
        "wait_lookup_then_cancel_raises",
        "confirmed_wait_then_cancel_raises",
        "confirmed_wait_then_stop_failed",
    ],
)
async def test_slash_stop_failure_line_never_leaks_not_active_when_wait_may_exist(
    case
):
    async def claude_like_not_active(_agent_name, request):
        request.stop_failure_reason = "not_active"
        return False

    if case == "lookup_failed":
        handler, _, send = _slash_handler(agent_stop=AsyncMock(side_effect=claude_like_not_active))
        handler.controller.session_handler = SimpleNamespace(
            get_base_session_id=Mock(side_effect=[RuntimeError("lookup fault"), "telegram_C1"]),
        )
        ctx = _slash_context(session_id=None)
    elif case == "wait_lookup_then_cancel_raises":
        handler, _, send = _slash_handler(
            wait_side_effect=RuntimeError("wait lookup fault"),
            cancel_side_effect=RuntimeError("cancel fault"),
            agent_stop=AsyncMock(side_effect=claude_like_not_active),
        )
        ctx = _slash_context(session_id="ses_1")
    elif case == "confirmed_wait_then_cancel_raises":
        handler, _, send = _slash_handler(
            owned_wait=True,
            owned_turn=False,
            cancel_side_effect=RuntimeError("cancel fault"),
            agent_stop=AsyncMock(side_effect=claude_like_not_active),
        )
        ctx = _slash_context(session_id="ses_1")
    else:
        handler, _, send = _slash_handler(
            owned_wait=True,
            owned_turn=False,
            cancel_result={"ok": False, "code": "stop_failed"},
            agent_stop=AsyncMock(side_effect=claude_like_not_active),
        )
        ctx = _slash_context(session_id="ses_1")

    ok = await handler.handle_im_stop(ctx)

    assert ok is False
    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert sent == _STOP_FAILED_SHORT_COPY["en"]
    assert "stop_failed" not in sent
    assert "not_active" not in sent


@pytest.mark.parametrize("state", ["starting_turn", "nothing_running", "cancelled"])
async def test_slash_stop_active_turn_lookup_exception_routes_through_gate_cancel(
    managers, monkeypatch, state
):
    from core.session_turns import DeliveryRequest
    from storage import message_deliveries as store
    from tests.test_quota_continuation import SID
    from tests.test_session_delivery_fsm import _context

    gate, _, engine, _, _ = managers

    turn_id = None
    if state == "starting_turn":
        turn_id = await _start_blocked_prewrite_turn(gate, SID, monkeypatch)

    gate.controller.session_turns = gate
    gate.controller.config = SimpleNamespace(language="en")
    gate.controller.session_handler = SimpleNamespace(get_base_session_id=lambda _ctx: "telegram_C1")
    gate.controller.resolve_agent_run_target = lambda _ctx, **kw: SimpleNamespace(workdir="/tmp")
    gate.controller.agent_service.handle_stop = AsyncMock(return_value=False)

    if state == "cancelled":
        monkeypatch.setattr(
            gate,
            "_has_active_durable_turn_async",
            AsyncMock(side_effect=asyncio.CancelledError()),
        )
    else:
        monkeypatch.setattr(
            gate,
            "_has_active_durable_turn_async",
            AsyncMock(side_effect=RuntimeError("active turn read fault")),
        )

    handler = CommandHandlers.__new__(CommandHandlers)
    handler.controller = gate.controller
    handler.config = gate.controller.config
    handler._skip_bot_room = AsyncMock(return_value=False)
    handler._get_session_key = Mock(return_value="telegram::C1")
    send = AsyncMock()
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)
    ctx = _slash_context(session_id=SID)

    if state == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await handler.handle_im_stop(ctx)
        assert send.await_count == 0
        return

    ok = await handler.handle_im_stop(ctx)

    if state == "starting_turn":
        assert ok is True
        assert send.await_count == 0
        with engine.connect() as conn:
            stopped_turn = store.get_turn(conn, turn_id)
            assert stopped_turn["state"] == "terminal"
            assert stopped_turn["terminal_outcome"] == "not_written"
            assert stopped_turn["settled_by"] == "stopped"
            assert store.active_turn(conn, SID) is None
    else:
        assert ok is False
        assert send.await_count == 1
        assert _T("command.stop.noActiveSession") in send.await_args.args[1]


async def test_slash_stop_preserves_computed_anchor_with_pinned_workdir(
    managers, tmp_path
):
    from core.handlers.session_handler import SessionHandler
    from core.message_context import build_context_session_key
    from core.services.agent_run_target import resolve_agent_run_target
    from storage import message_deliveries as store
    from storage.models import agent_sessions
    from storage.settings_service import upsert_scope

    gate, _, engine, _, _ = managers
    default_dir = tmp_path / "default"
    pinned_dir = tmp_path / "pinned"
    default_dir.mkdir()
    pinned_dir.mkdir()
    now = store.turn_now_iso()

    with engine.begin() as conn:
        scope_id = upsert_scope(conn, "telegram", "channel", "-1001", now=now)
        _seed_scope_settings(conn, scope_id, workdir=str(default_dir))

    send = AsyncMock()
    im_client = _platform_im_client_stub("telegram", send)
    stop_requests = []

    async def capture_stop(agent_name, request):
        stop_requests.append((agent_name, request))
        return True

    controller = gate.controller
    controller.sqlite_engine = engine
    controller.session_turns = gate
    controller.primary_platform = "telegram"
    controller.config = SimpleNamespace(platform="telegram", language="en")
    controller.im_client = im_client
    controller.get_im_client_for_context = lambda _ctx: im_client
    controller.agent_service = SimpleNamespace(
        agents={"codex": object(), "claude": object()},
        default_agent="codex",
        _turn_gates={},
        handle_stop=capture_stop,
    )
    controller._get_session_key = lambda ctx: build_context_session_key(ctx, platform="telegram")
    controller.get_cwd = lambda ctx: resolve_agent_run_target(
        ctx, controller=controller, create_session=False
    ).workdir
    controller.resolve_agent_run_target = lambda ctx, base_session_id=None, source="human", create_session=True: (
        resolve_agent_run_target(
            ctx,
            controller=controller,
            base_session_id=base_session_id,
            source=source,
            create_session=create_session,
        )
    )
    controller.resolve_agent_for_context = lambda ctx: (
        ((ctx.platform_specific or {}).get("agent_run_target") or {}).get("agent_backend") or "codex"
    )

    session_handler = SessionHandler.__new__(SessionHandler)
    session_handler.controller = controller
    session_handler.config = controller.config
    session_handler.im_client = im_client
    controller.session_handler = session_handler

    ordinary = MessageContext(
        user_id="U1",
        channel_id="-1001",
        thread_id=None,
        message_id="50",
        platform="telegram",
        platform_specific={
            "is_dm": False,
            "chat_type": "supergroup",
            "is_forum": False,
            "is_topic_message": False,
        },
    )
    sid = resolve_agent_run_target(
        ordinary,
        controller=controller,
        base_session_id=session_handler.get_base_session_id(ordinary),
    ).agent_session_id
    assert sid
    with engine.begin() as conn:
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == sid)
            .values(workdir=str(pinned_dir), agent_backend="claude", agent_variant="claude")
        )
    before_snapshot = _db_session_snapshot(engine)

    # Fresh /stop with a distinct message_id must preserve
    # the channel anchor so it hits the pinned workdir/backend without creating a row.
    slash_ctx = MessageContext(
        user_id="U1",
        channel_id="-1001",
        thread_id=None,
        message_id="999",
        platform="telegram",
        platform_specific={
            "is_dm": False,
            "chat_type": "supergroup",
            "is_forum": False,
            "is_topic_message": False,
        },
    )
    cmd_handler = CommandHandlers.__new__(CommandHandlers)
    cmd_handler.controller = controller
    cmd_handler.config = controller.config
    cmd_handler.im_client = im_client
    cmd_handler._skip_bot_room = AsyncMock(return_value=False)

    assert await cmd_handler.handle_im_stop(slash_ctx) is True
    assert len(stop_requests) == 1
    agent_name, request = stop_requests[0]
    assert agent_name == "claude"
    assert request.base_session_id == "telegram_-1001"
    assert request.working_path == str(pinned_dir)
    assert request.composite_session_id == f"telegram_-1001:{pinned_dir}"
    assert _db_session_snapshot(engine) == before_snapshot


def _room_context(platform: str, *, session_id: str | None = "ses_1", command: str | None = "/stop") -> MessageContext:
    payload: dict[str, object] = {}
    if command is not None:
        payload["command"] = command
    if session_id is not None:
        payload["agent_session_id"] = session_id
    return MessageContext(
        user_id="U1",
        channel_id="C1",
        thread_id="T1",
        platform=platform,
        message_id="m_stop_1",
        platform_specific=payload,
    )


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("platform", ["slack", "telegram"])
@pytest.mark.parametrize("backend", ["claude", "codex", None])
@pytest.mark.parametrize(
    "place",
    [
        "slash_direct_failure",
        "slash_fallback_failure",
        "handle_stop_exception",
        "slash_joined_interrupt",
        "inline_cancel_failure",
        "inline_exception",
        "inline_joined_interrupt",
    ],
)
async def test_failed_and_joined_room_stop_sends_one_localized_sentence_and_logs_cause(
    lang, platform, backend, place, caplog
):
    translator = get_translator(lang)
    ctx = _room_context(platform)
    caplog.set_level("WARNING")
    backend_field = {"backend": backend} if backend is not None else {}

    if place == "slash_direct_failure":
        handler, _, send = _slash_handler(
            cancel_result={
                "ok": False,
                "code": "stop_failed",
                "reason": "quota_wait_not_canceled",
                **backend_field,
            },
        )
        # Room's current setting is the opposite backend, proving the stopped work's backend wins.
        handler.controller.resolve_agent_for_context = lambda _c: "claude" if backend == "codex" else "codex"
        handler._t = lambda key, **kw: translator(key, **kw)
        assert await handler.handle_im_stop(ctx) is False
        expected_log = "quota_wait_not_canceled"
        expected_copy = _STOP_FAILED_COPY[lang] if backend == "claude" else _STOP_FAILED_SHORT_COPY[lang]
    elif place == "slash_fallback_failure":
        async def claude_not_active(_agent, req):
            req.stop_failure_reason = "not_active"
            return False

        handler, _, send = _slash_handler(
            cancel_result={"ok": False, "code": "stop_failed", "reason": "refused", **backend_field},
            agent_stop=AsyncMock(side_effect=claude_not_active),
        )
        handler.controller.resolve_agent_for_context = lambda _c: "claude" if backend == "codex" else "codex"
        handler._t = lambda key, **kw: translator(key, **kw)
        assert await handler.handle_im_stop(ctx) is False
        expected_log = "not_active"
        expected_copy = _STOP_FAILED_COPY[lang] if backend == "claude" else _STOP_FAILED_SHORT_COPY[lang]
    elif place == "handle_stop_exception":
        if backend is not None:
            ctx.platform_specific["agent_session_target"] = {"agent_backend": backend}
        handler, _, send = _slash_handler(
            agent_stop=AsyncMock(side_effect=RuntimeError("SELECT secret_sql FROM turns")),
        )
        handler.controller.resolve_agent_for_context = lambda _c: "claude"
        handler._t = lambda key, **kw: translator(key, **kw)
        assert await handler.handle_stop(ctx) is False
        expected_log = "SELECT secret_sql FROM turns"
        expected_copy = _STOP_FAILED_COPY[lang] if backend == "claude" else _STOP_FAILED_SHORT_COPY[lang]
    elif place == "slash_joined_interrupt":
        handler, _, send = _slash_handler(
            cancel_result={
                "ok": True,
                "status": "cancel_requested",
                "joined_existing_interrupt": True,
                **backend_field,
            },
        )
        handler.controller.resolve_agent_for_context = lambda _c: "claude" if backend == "codex" else "codex"
        handler._t = lambda key, **kw: translator(key, **kw)
        assert await handler.handle_im_stop(ctx) is True
        expected_log = "joined an unconfirmed interrupt"
        expected_copy = _STOP_FAILED_COPY[lang] if backend == "claude" else _STOP_FAILED_SHORT_COPY[lang]
    elif place == "inline_cancel_failure":
        handler, _, send = _inline_handler(
            cancel_result={
                "ok": False,
                "code": "stop_failed",
                "reason": "refused_by_backend",
                **backend_field,
            },
        )
        handler.controller.resolve_agent_for_context = lambda _c: "claude" if backend == "codex" else "codex"
        handler._t = lambda key, **kw: translator(key, **kw)
        assert await handler._handle_inline_stop(ctx) is True
        expected_log = "refused_by_backend"
        expected_copy = _STOP_FAILED_COPY[lang] if backend == "claude" else _STOP_FAILED_SHORT_COPY[lang]
    elif place == "inline_exception":
        handler, _, send = _inline_handler(
            cancel_side_effect=RuntimeError("SQLITE_BUSY_INTERNAL"),
        )
        handler.controller.resolve_agent_for_context = lambda _c: "claude"
        handler._t = lambda key, **kw: translator(key, **kw)
        assert await handler._handle_inline_stop(ctx) is True
        expected_log = "SQLITE_BUSY_INTERNAL"
        expected_copy = _STOP_FAILED_SHORT_COPY[lang]
    else:
        handler, _, send = _inline_handler(
            cancel_result={
                "ok": True,
                "status": "cancel_requested",
                "joined_existing_interrupt": True,
                **backend_field,
            },
        )
        handler.controller.resolve_agent_for_context = lambda _c: "claude" if backend == "codex" else "codex"
        handler._t = lambda key, **kw: translator(key, **kw)
        assert await handler._handle_inline_stop(ctx) is True
        expected_log = "joined an unconfirmed interrupt"
        expected_copy = _STOP_FAILED_COPY[lang] if backend == "claude" else _STOP_FAILED_SHORT_COPY[lang]

    assert send.await_count == 1
    sent = send.await_args.args[1]
    assert sent == expected_copy
    assert "❌" not in sent
    if expected_copy == _STOP_FAILED_SHORT_COPY[lang]:
        assert "/new" not in sent
    for leak in (
        "stop_failed",
        "stop_unknown",
        "not_active",
        "quota_wait_not_canceled",
        "refused_by_backend",
        "SELECT secret_sql",
        "SQLITE_BUSY_INTERNAL",
    ):
        assert leak not in sent
    assert expected_log in caplog.text


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("platform", ["slack", "telegram"])
@pytest.mark.parametrize("text", ["stop", "/stop"])
@pytest.mark.parametrize("backend", ["claude", "codex"])
@pytest.mark.parametrize(
    "mode",
    ["stop_failed", "stop_unknown", "joined_existing_interrupt", "cancel_raises"],
)
async def test_incoming_inline_stop_message_after_failure_sends_one_answer_and_no_agent_input(
    lang, platform, text, backend, mode, monkeypatch
):
    translator = get_translator(lang)
    if mode == "cancel_raises":
        cancel = AsyncMock(side_effect=RuntimeError("transport fault"))
        expected = _STOP_FAILED_SHORT_COPY[lang]
    elif mode == "joined_existing_interrupt":
        cancel = AsyncMock(
            return_value={
                "ok": True,
                "status": "cancel_requested",
                "joined_existing_interrupt": True,
                "backend": backend,
            }
        )
        expected = _STOP_FAILED_COPY[lang] if backend == "claude" else _STOP_FAILED_SHORT_COPY[lang]
    else:
        cancel = AsyncMock(return_value={"ok": False, "code": mode, "reason": mode, "backend": backend})
        expected = _STOP_FAILED_COPY[lang] if backend == "claude" else _STOP_FAILED_SHORT_COPY[lang]

    deliver = AsyncMock()
    manager = SimpleNamespace(cancel=cancel, deliver=deliver)
    agent_handle_message = AsyncMock()
    send = AsyncMock()

    controller = SimpleNamespace(
        config=SimpleNamespace(platform=platform, language=lang),
        session_turns=manager,
        # Room's current setting intentionally opposite to the stopped Turn's backend.
        resolve_agent_for_context=lambda _ctx: "claude" if backend == "codex" else "codex",
        agent_service=SimpleNamespace(
            handle_stop=AsyncMock(return_value=False),
            handle_message=agent_handle_message,
        ),
        agent_auth_service=SimpleNamespace(),
        im_client=SimpleNamespace(send_message=send, formatter=None),
        settings_manager=SimpleNamespace(),
    )
    handler = MessageHandler.__new__(MessageHandler)
    handler.controller = controller
    handler.config = controller.config
    handler.im_client = controller.im_client
    handler.settings_manager = controller.settings_manager
    handler.sessions = SimpleNamespace(
        get_agent_session_row_id=Mock(return_value=None),
        is_message_already_processed=Mock(return_value=False),
    )
    handler.session_handler = SimpleNamespace(
        get_base_session_id=lambda _ctx: f"{platform}_T1",
    )
    handler._get_session_key = Mock(return_value=f"{platform}::C1")
    handler._t = lambda key, **kw: translator(key, **kw)
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)
    handler._claim_native_human_event = Mock(return_value=True)
    handler._is_duplicate_human_delivery = Mock(return_value=False)
    handler._prepare_turn_context = AsyncMock(side_effect=AssertionError("must not prepare a new turn"))

    import core.handlers.message_handler as mh_mod

    monkeypatch.setattr(mh_mod, "bound_bot_handle", lambda _ctx, _sm: None)

    ctx = _room_context(platform, command=None)
    result = await handler._handle_turn(ctx, text, source=MessageHandler.TURN_SOURCE_HUMAN)

    assert result is None
    cancel.assert_awaited_once_with("ses_1", person_stop=True, wait_for_interrupt=True)
    assert send.await_count == 1
    assert send.await_args.args[1] == expected
    deliver.assert_not_awaited()
    agent_handle_message.assert_not_awaited()
    handler._prepare_turn_context.assert_not_awaited()


async def _activate_with_backend(gate, engine, backend: str) -> str:
    from storage.models import session_turns
    from tests.test_session_delivery_fsm import _activate

    tid, _ = await _activate(gate)
    with engine.begin() as conn:
        conn.execute(session_turns.update().where(session_turns.c.id == tid).values(backend=backend))
    return tid


def _build_real_room_stop_press(gate, lang: str, platform: str, entry: str, monkeypatch):
    send = AsyncMock()
    translator = get_translator(lang)
    gate.controller.session_turns = gate
    gate.controller.config = SimpleNamespace(platform=platform, language=lang)
    # Current room setting intentionally disagrees with any codex/claude test Turn.
    gate.controller.resolve_agent_for_context = lambda _c: "claude"
    if entry == "slash":
        handler = CommandHandlers.__new__(CommandHandlers)
        handler.controller = gate.controller
        handler.config = gate.controller.config
        handler._skip_bot_room = AsyncMock(return_value=False)
        handler._get_session_key = Mock(return_value=f"{platform}::C1")
        handler._get_channel_context = lambda c: c
        handler._t = lambda key, **kw: translator(key, **kw)
        handler._get_im_client = lambda _c: SimpleNamespace(send_message=send)

        async def press(mid: str) -> None:
            ctx = _room_context(platform, session_id="ses_fsm")
            ctx.message_id = mid
            await handler.handle_im_stop(ctx)
    else:
        import core.handlers.message_handler as mh_mod

        monkeypatch.setattr(mh_mod, "bound_bot_handle", lambda _ctx, _sm: None)
        handler = MessageHandler.__new__(MessageHandler)
        handler.controller = gate.controller
        handler.config = gate.controller.config
        handler.im_client = SimpleNamespace(send_message=send, formatter=None)
        handler.settings_manager = SimpleNamespace()
        handler.sessions = SimpleNamespace(
            get_agent_session_row_id=Mock(return_value=None),
            is_message_already_processed=Mock(return_value=False),
        )
        handler.session_handler = SimpleNamespace(
            get_base_session_id=lambda _c: f"{platform}_T1",
        )
        handler._get_session_key = Mock(return_value=f"{platform}::C1")
        handler._t = lambda key, **kw: translator(key, **kw)
        handler._get_im_client = lambda _c: SimpleNamespace(send_message=send)
        handler._claim_native_human_event = Mock(return_value=True)
        handler._is_duplicate_human_delivery = Mock(return_value=False)
        handler._prepare_turn_context = AsyncMock(side_effect=AssertionError("must not dispatch stop as input"))
        gate.controller.agent_auth_service = SimpleNamespace()

        async def press(mid: str, text: str = "stop") -> None:
            ctx = _room_context(platform, session_id="ses_fsm", command=None)
            ctx.message_id = mid
            assert await handler._handle_turn(ctx, text, source=MessageHandler.TURN_SOURCE_HUMAN) is None
            handler._prepare_turn_context.assert_not_awaited()
    return press, send


@pytest.mark.parametrize("platform", ["slack", "telegram"])
@pytest.mark.parametrize("text", ["stop", "/stop"])
async def test_inline_stop_is_not_agent_input_whether_idle_or_active(managers, platform, text, monkeypatch):
    gate, _, engine, _, starts = managers
    press, send = _build_real_room_stop_press(gate, "en", platform, "inline", monkeypatch)
    signal = gate.controller.command_handler.handle_stop

    await press("idle", text)
    send.assert_awaited_once()
    assert send.await_args.args[1] == f"ℹ️ {_T('command.stop.noActiveSession')}"
    signal.assert_not_awaited()
    assert not starts

    await _activate_with_backend(gate, engine, "codex")
    send.reset_mock()
    await press("active", text)
    signal.assert_awaited_once()
    send.assert_not_awaited()
    assert len(starts) == 1


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("platform", ["slack", "telegram"])
@pytest.mark.parametrize("entry", ["slash", "inline"])
async def test_joined_room_stops_stay_silent_when_first_interrupt_accepts_late(
    managers, lang, platform, entry, monkeypatch
):
    gate, _, engine, _, _ = managers
    await _activate_with_backend(gate, engine, "claude")
    # A durable join requires the first press to claim before signaling.
    gate._probe_stop_writer = AsyncMock(return_value=None)
    entered, release, both_joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_deliver = gate.deliver
    joins = 0

    async def late_accept(_ctx):
        entered.set()
        await release.wait()
        return True

    async def observe(*args, **kwargs):
        nonlocal joins
        result = await original_deliver(*args, **kwargs)
        if result.reason == "joined_unconfirmed_interrupt":
            joins += 1
            if joins == 2:
                both_joined.set()
        return result

    signal = gate.controller.command_handler.handle_stop = AsyncMock(side_effect=late_accept)
    gate.deliver = observe
    press, send = _build_real_room_stop_press(gate, lang, platform, entry, monkeypatch)

    first = asyncio.create_task(press("m_first"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        followers = asyncio.gather(press("m_second"), press("m_third"))
        await asyncio.wait_for(both_joined.wait(), 3)
        assert not followers.done()
        release.set()
        await asyncio.wait_for(followers, 2)
    finally:
        release.set()
        await first

    assert send.await_count == 0
    signal.assert_awaited_once()


@pytest.mark.parametrize("entry", ["slash", "inline"])
async def test_room_stops_wait_silently_for_an_early_interrupt_to_accept(managers, entry, monkeypatch):
    gate, _, engine, _, _ = managers
    tid = await _activate_with_backend(gate, engine, "claude")
    gate._probe_stop_writer = AsyncMock(side_effect=asyncio.TimeoutError)
    entered, release, both_waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()

    # A busy writer means the signal goes out under the Turn lock, before
    # there is a durable claim to join. Observe both followers at that lock.
    waiting = 0

    async def observe_acquire():
        nonlocal waiting
        waiting += 1
        if waiting == 2:
            both_waiting.set()
        return await acquire()

    async def late_accept(_ctx):
        entered.set()
        await release.wait()
        return True

    signal = gate.controller.command_handler.handle_stop = AsyncMock(side_effect=late_accept)
    press, send = _build_real_room_stop_press(gate, "en", "slack", entry, monkeypatch)
    presses = [asyncio.create_task(press("m_first"))]
    try:
        await asyncio.wait_for(entered.wait(), 3)
        lock = gate._stop_locks[tid]
        assert lock.locked()
        acquire = lock.acquire
        monkeypatch.setattr(lock, "acquire", observe_acquire)
        presses.extend(asyncio.create_task(press(mid)) for mid in ("m_second", "m_third"))
        await asyncio.wait_for(both_waiting.wait(), 3)
        assert not any(task.done() for task in presses)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*presses), 2)

    if note := gate._early_stops.get(tid):
        await asyncio.wait_for(asyncio.shield(note.task), 3)
    send.assert_not_awaited()
    signal.assert_awaited_once()


@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("platform", ["slack", "telegram"])
@pytest.mark.parametrize("entry", ["slash", "inline"])
@pytest.mark.parametrize("backend", ["claude", "codex"])
@pytest.mark.parametrize("outcome", ["timeout", "fault"])
async def test_joined_room_stops_answer_once_per_press_on_hang_or_wait_fault_with_backend_copy(
    managers, lang, platform, entry, backend, outcome, monkeypatch
):
    from sqlalchemy import event

    gate, _, engine, _, _ = managers
    await _activate_with_backend(gate, engine, backend)
    # Exercise the durable join's deadline or read fault, not the early signal.
    gate._probe_stop_writer = AsyncMock(return_value=None)
    entered, release = asyncio.Event(), asyncio.Event()

    async def hanging_interrupt(_ctx):
        entered.set()
        await release.wait()
        return True

    def fail_wait_read(conn, cursor, sql, *args):
        if sql.startswith("SELECT session_turns.control_state, session_turns.control_receipt_outcome"):
            raise RuntimeError("wait lookup fault")

    if outcome == "timeout":
        monkeypatch.setattr("core.session_turns._ROOM_STOP_JOIN_WAIT_SECONDS", 0.08)
    else:
        event.listen(engine, "before_cursor_execute", fail_wait_read)

    signal = gate.controller.command_handler.handle_stop = AsyncMock(side_effect=hanging_interrupt)
    press, send = _build_real_room_stop_press(gate, lang, platform, entry, monkeypatch)
    # Flip room's current setting away from the stopped Turn's backend to prove the Turn's backend decides.
    gate.controller.resolve_agent_for_context = lambda _c: "claude" if backend == "codex" else "codex"
    expected = _STOP_FAILED_COPY[lang] if backend == "claude" else _STOP_FAILED_SHORT_COPY[lang]

    first = asyncio.create_task(press("m_first"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await press("m_second")
        assert send.await_count == 1
        assert send.await_args.args[1] == expected

        await press("m_third")
        assert send.await_count == 2
        assert send.await_args.args[1] == expected
    finally:
        release.set()
        if outcome == "fault":
            event.remove(engine, "before_cursor_execute", fail_wait_read)
        await first

    # Once the first Stop accepted, a later press stays silent; only one interrupt was signaled.
    assert send.await_count == 2
    await press("m_after_accepted")
    assert send.await_count == 2
    signal.assert_awaited_once()


@pytest.mark.parametrize("platform", ["slack", "telegram"])
@pytest.mark.parametrize("entry", ["slash", "inline_stop", "inline_slash_stop"])
async def test_bot_bound_room_denies_unverified_stop_without_agent_fallback(platform, entry, monkeypatch):
    import core.handlers.base as base_mod
    import core.handlers.message_handler as mh_mod

    monkeypatch.setattr(base_mod, "bound_bot_handle", lambda _ctx, _sm: "main")
    monkeypatch.setattr(mh_mod, "bound_bot_handle", lambda _ctx, _sm: "main")

    send = AsyncMock()
    cancel = AsyncMock(return_value={"ok": False, "code": "stop_failed"})
    deliver = AsyncMock()
    deliver_bot = AsyncMock()
    agent_stop = AsyncMock(return_value=False)
    controller = SimpleNamespace(
        config=SimpleNamespace(platform=platform, language="zh"),
        im_client=SimpleNamespace(send_message=send, formatter=None),
        settings_manager=SimpleNamespace(),
        session_turns=SimpleNamespace(cancel=cancel, deliver=deliver),
        agent_service=SimpleNamespace(handle_stop=agent_stop),
        agent_auth_service=SimpleNamespace(),
    )

    controller.message_handler = SimpleNamespace(_claim_native_human_event=Mock(return_value=True))
    cmd = controller.command_handler = CommandHandlers.__new__(CommandHandlers)
    cmd.controller = controller
    cmd.config = controller.config
    cmd.im_client = controller.im_client
    cmd.settings_manager = controller.settings_manager
    if entry == "slash":
        ctx = _room_context(platform, session_id="ses_bot")
        assert await cmd.handle_im_stop(ctx) is False
    else:
        mh = MessageHandler.__new__(MessageHandler)
        mh.controller = controller
        mh.config = controller.config
        mh.im_client = controller.im_client
        mh.settings_manager = controller.settings_manager
        mh.sessions = SimpleNamespace(is_message_already_processed=Mock(return_value=False))
        mh._deliver_bot_input = deliver_bot
        mh._is_duplicate_human_delivery = Mock(return_value=False)
        mh._prepare_turn_context = AsyncMock(side_effect=AssertionError("must not dispatch"))
        ctx = _room_context(platform, session_id="ses_bot", command=None)
        text = "stop" if entry == "inline_stop" else "/stop"
        assert await mh._handle_turn(ctx, text, source=MessageHandler.TURN_SOURCE_HUMAN) is None

    assert [c.args[1] for c in send.await_args_list] == ["只有这台 Avibe 里标为管理员的人能让我停下。所有者可以在「设置」的「私聊」里改。"]
    cancel.assert_not_awaited()
    agent_stop.assert_not_awaited()
    deliver.assert_not_awaited()
    deliver_bot.assert_not_awaited()



@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("backend", ["claude", "codex"])
@pytest.mark.parametrize("entry", ["slash", "inline"])
@pytest.mark.parametrize("behind", ["nothing", "person", "task"])
async def test_room_stop_whose_turn_ended_by_itself_says_so_once(managers, lang, backend, entry, behind, monkeypatch):
    """The answer ended between the press and the signal. What runs next is not his Stop's, and is not broken."""
    from core.session_turns import DeliveryRequest
    from tests.test_session_delivery_fsm import _context
    from tests.test_workbench_stop_wait import SID, _active, _bind, _queue_task

    gate, _, engine, _, starts = managers
    await _active(gate, backend)
    old, _ = starts.pop()
    if behind == "task":
        _queue_task(engine)
    elif behind == "person":
        queued = await gate.deliver(DeliveryRequest(session_id=SID, priority="p3", content="Next"), context=_context())
        assert queued.state == "queued"
    probe = gate._probe_stop_writer

    async def finish():
        monkeypatch.setattr(gate, "_probe_stop_writer", probe)
        await gate._terminalize_durable_turn_async(old, "completed", settled_by="result", evidence_kind="terminal_result")
        await gate._resume_post_terminal(SID)
        if behind != "nothing":
            await _bind(gate, backend, _context(), starts[0][0], "next")

    monkeypatch.setattr(gate, "_probe_stop_writer", finish)
    signal = gate.controller.command_handler.handle_stop
    press, send = _build_real_room_stop_press(gate, lang, "telegram", entry, monkeypatch)
    await press("m_first")
    text = get_translator(lang)
    expected = f"ℹ️ {text('command.stop.noActiveSession')}" if behind == "nothing" else text("error.stopFailedShort")
    assert [call.args[1] for call in send.await_args_list] == [expected]
    signal.assert_not_awaited()
    if behind != "nothing":
        # A second press stops the work that runs now, without a second sentence of this kind.
        await press("m_second")
        signal.assert_awaited_once()
        assert signal.await_args.args[0].platform_specific["turn_token"] == starts[0][0]
        assert send.await_count == 1


@pytest.mark.parametrize("entry", ["slash", "inline"])
async def test_room_stop_before_the_message_was_written_stays_as_it_is(managers, entry, monkeypatch):
    """This Stop worked, although its status is "stale_released" and the requeued message runs again."""
    from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, set_dispatch_phase
    from core.services.dispatch import TurnDispatchOutcome
    from core.session_turns import DeliveryRequest
    from tests.test_session_delivery_fsm import _context

    gate, _, _, _, _ = managers
    entered, results = asyncio.Event(), []

    async def blocked(_controller, context, *_args, **_kwargs):
        set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return TurnDispatchOutcome(error=None, settled_by=None, backend_dispatch_attempted=False)

    capture = gate._run
    monkeypatch.setattr("core.session_turns.dispatch_turn_with_outcome", blocked)
    monkeypatch.setattr(gate, "_run", type(gate)._run.__get__(gate))
    await gate.deliver(DeliveryRequest(session_id="ses_fsm", priority="p3", content="early"), context=_context())
    await asyncio.wait_for(entered.wait(), 3)
    gate._run = capture
    cancel = gate.cancel

    async def watched(*args, **kwargs):
        results.append(await cancel(*args, **kwargs))
        return results[-1]

    gate.cancel = watched
    press, send = _build_real_room_stop_press(gate, "en", "telegram", entry, monkeypatch)
    await press("m_early")
    assert (results[0]["status"], results[0]["reason"]) == ("stale_released", "prewrite_canceled")
    assert send.await_count == 0


@pytest.mark.parametrize("entry", ["slash", "inline"])
async def test_room_stop_whose_program_is_gone_stays_as_it_is(managers, entry, monkeypatch):
    gate, _, engine, _, _ = managers
    await _activate_with_backend(gate, engine, "codex")
    gate._active_identity = lambda *_: None
    gate.controller.command_handler.handle_stop = AsyncMock(return_value=False)
    cancel, results = gate.cancel, []

    async def watched(*args, **kwargs):
        results.append(await cancel(*args, **kwargs))
        return results[-1]

    gate.cancel = watched
    press, send = _build_real_room_stop_press(gate, "en", "telegram", entry, monkeypatch)
    await press("m_gone")
    assert (results[0]["status"], results[0]["reason"]) == ("stale_released", "runtime_gone")
    assert send.await_count == 0


@pytest.mark.parametrize("successor", [True, False])
@pytest.mark.parametrize("entry", ["slash", "inline"])
async def test_late_room_stop_respects_the_suppress_flag(entry, successor):
    result = {"ok": True, "session_id": "ses_1", "status": "stale_released", "successor_running": successor}
    if entry == "slash":
        handler, _, send = _slash_handler(cancel_result=result)
        ctx = _slash_context()
        ctx.platform_specific["suppress_stop_no_active_notice"] = True
        await handler.handle_im_stop(ctx)
    else:
        handler, _, send = _inline_handler(cancel_result=result)
        ctx = _inline_context()
        ctx.platform_specific["suppress_stop_no_active_notice"] = True
        assert await handler._handle_inline_stop(ctx) is True
    assert send.await_count == 0
