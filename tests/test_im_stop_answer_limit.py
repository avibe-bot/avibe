"""Tests for room Stop answer deadline (END_ANSWER_SECONDS), no stop_unknown fallback,
and non-blocking Stop dispatch on Telegram and WeChat.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from config.v2_config import TelegramConfig, WeChatConfig
from core.auth import AuthResult
from core.handlers.command_handlers import CommandHandlers
from core.handlers.message_handler import MessageHandler
from core.session_turns import SessionTurnManager
from modules.im import MessageContext
from modules.im.telegram import TelegramBot
from modules.im.wechat import WeChatBot
from vibe.i18n import get_translator

_T = get_translator("en")
_STOP_FAILED = _T("error.stopFailed")
_STOP_FAILED_SHORT = _T("error.stopFailedShort")


def _slash_ctx(*, platform: str = "telegram", session_id: str | None = "ses_1") -> MessageContext:
    payload: dict[str, object] = {"command": "/stop"}
    if session_id is not None:
        payload["agent_session_id"] = session_id
    return MessageContext(
        user_id="U1",
        channel_id="C1",
        platform=platform,
        message_id="m1",
        platform_specific=payload,
    )


def _inline_ctx(*, session_id: str | None = "ses_1") -> MessageContext:
    payload: dict[str, object] = {}
    if session_id is not None:
        payload["agent_session_id"] = session_id
    return MessageContext(
        user_id="U1",
        channel_id="C1",
        thread_id="T1",
        platform="slack",
        message_id="m1",
        platform_specific=payload,
    )


def _make_command_handler(
    *,
    cancel_fn,
    owned_turn: bool = True,
    agent_stop=None,
    backend: str = "claude",
    room_backend: str | None = None,
    timeout: float = 0.06,
) -> tuple[CommandHandlers, AsyncMock]:
    gate = SimpleNamespace(
        END_ANSWER_SECONDS=timeout,
        has_quota_wait=AsyncMock(return_value=False),
        _has_active_durable_turn_async=AsyncMock(return_value=owned_turn),
        cancel=cancel_fn,
    )
    controller = SimpleNamespace(
        session_turns=gate,
        session_handler=SimpleNamespace(
            get_base_session_id=lambda _ctx: "telegram_C1",
            get_session_info=lambda _ctx: ("telegram_C1", "/tmp", "telegram_C1:/tmp"),
        ),
        agent_service=SimpleNamespace(handle_stop=agent_stop or AsyncMock(return_value=False)),
        resolve_agent_for_context=lambda _ctx: room_backend or backend,
    )
    handler = CommandHandlers.__new__(CommandHandlers)
    handler.controller = controller
    handler._skip_bot_room = AsyncMock(return_value=False)
    handler._get_session_key = Mock(return_value="telegram::C1")
    handler._get_channel_context = lambda ctx: ctx
    handler._t = lambda key, **kwargs: _T(key, **kwargs)
    send = AsyncMock()
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)
    return handler, send


def _make_message_handler(
    *,
    cancel_fn=None,
    agent_stop=None,
    backend: str = "claude",
    timeout: float = 0.06,
) -> tuple[MessageHandler, AsyncMock]:
    manager = SimpleNamespace(END_ANSWER_SECONDS=timeout, cancel=cancel_fn) if cancel_fn is not None else None
    controller = SimpleNamespace(
        session_turns=manager,
        agent_service=SimpleNamespace(handle_stop=agent_stop or AsyncMock(return_value=False)),
        resolve_agent_for_context=lambda _ctx: backend,
    )
    handler = MessageHandler.__new__(MessageHandler)
    handler.controller = controller
    handler.session_handler = SimpleNamespace(
        get_session_info=lambda _ctx: ("slack_T1", "/tmp", "slack_T1:/tmp"),
    )
    handler._get_session_key = Mock(return_value="slack::C1")
    handler._t = lambda key, **kwargs: _T(key, **kwargs)
    send = AsyncMock()
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)
    return handler, send


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["slash", "inline"])
@pytest.mark.parametrize("backend", ["claude", "codex"])
async def test_room_stop_answers_within_limit_and_late_success_is_silent(monkeypatch, mode, backend):
    monkeypatch.setattr(SessionTurnManager, "END_ANSWER_SECONDS", 0.06)
    release = asyncio.Event()
    cancelled = False
    finished = asyncio.Event()

    async def hanging_cancel(_sid, **_kwargs):
        nonlocal cancelled
        try:
            await release.wait()
            return {"ok": True, "status": "cancel_requested", "interrupt_accepted": True, "backend": backend}
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            finished.set()

    if mode == "slash":
        handler, send = _make_command_handler(
            cancel_fn=hanging_cancel,
            backend=backend,
            room_backend="codex" if backend == "claude" else "claude",
            timeout=0.06,
        )
        ctx = _slash_ctx()
        ctx.platform_specific["agent_session_target"] = {"agent_backend": backend}
        ok = await asyncio.wait_for(handler.handle_im_stop(ctx), timeout=0.5)
        assert ok is False
    else:
        handler, send = _make_message_handler(cancel_fn=hanging_cancel, backend=backend, timeout=0.06)
        ctx = _inline_ctx()
        ctx.platform_specific["agent_session_target"] = {"agent_backend": backend}
        ok = await asyncio.wait_for(handler._handle_inline_stop(ctx), timeout=0.5)
        assert ok is True

    expected = _STOP_FAILED if backend == "claude" else _STOP_FAILED_SHORT
    send.assert_awaited_once_with(ctx, expected)
    assert not cancelled
    assert not finished.is_set()

    # Interrupt succeeds late: background task completes without cancelling and sends NO second line.
    release.set()
    await asyncio.wait_for(finished.wait(), timeout=0.5)
    await asyncio.sleep(0.02)
    assert not cancelled
    assert send.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("late_outcome", ["returns_false", "raises"])
async def test_direct_handle_stop_timeout_suppresses_late_second_sentence(monkeypatch, late_outcome):
    monkeypatch.setattr(SessionTurnManager, "END_ANSWER_SECONDS", 0.05)
    release = asyncio.Event()
    finished = asyncio.Event()
    cancelled = False

    async def slow_adapter(_agent, _req):
        nonlocal cancelled
        try:
            await release.wait()
            if late_outcome == "raises":
                raise RuntimeError("late backend failure")
            return False
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            finished.set()

    handler, send = _make_command_handler(
        cancel_fn=AsyncMock(),
        owned_turn=False,
        agent_stop=slow_adapter,
        backend="claude",
        timeout=0.05,
    )
    ctx = _slash_ctx()

    ok = await asyncio.wait_for(handler.handle_im_stop(ctx), timeout=0.5)
    assert ok is False
    send.assert_awaited_once_with(ctx, _STOP_FAILED_SHORT)

    release.set()
    await asyncio.wait_for(finished.wait(), timeout=0.5)
    await asyncio.sleep(0.02)
    assert not cancelled
    # Never emits noActiveSession or a second error after timeout.
    assert send.await_count == 1


@pytest.mark.asyncio
async def test_never_answering_stop_gives_one_line_per_press(monkeypatch):
    monkeypatch.setattr(SessionTurnManager, "END_ANSWER_SECONDS", 0.04)
    gates: list[asyncio.Event] = []

    async def never_answers(_sid, **_kwargs):
        ev = asyncio.Event()
        gates.append(ev)
        await ev.wait()

    handler, send = _make_command_handler(cancel_fn=never_answers, backend="claude", timeout=0.04)
    ctx = _slash_ctx()
    ctx.platform_specific["agent_session_target"] = {"agent_backend": "claude"}

    assert await asyncio.wait_for(handler.handle_im_stop(ctx), timeout=0.5) is False
    assert send.await_count == 1
    assert await asyncio.wait_for(handler.handle_im_stop(ctx), timeout=0.5) is False
    assert send.await_count == 2
    for ev in gates:
        ev.set()
    await asyncio.sleep(0.02)
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_stop_unknown_never_sends_second_interrupt_via_fallback():
    fallback = AsyncMock(return_value=True)
    handler, send = _make_command_handler(
        cancel_fn=AsyncMock(return_value={"ok": False, "code": "stop_unknown", "reason": "stop_unknown", "backend": "codex"}),
        timeout=1.0,
    )
    handler.handle_stop = fallback
    ctx = _slash_ctx()

    assert await handler.handle_im_stop(ctx) is False
    fallback.assert_not_awaited()
    send.assert_awaited_once_with(ctx, _STOP_FAILED_SHORT)


@pytest.mark.asyncio
async def test_direct_handle_stop_for_page_and_agent_graph_stays_unbounded(monkeypatch):
    monkeypatch.setattr(SessionTurnManager, "END_ANSWER_SECONDS", 0.03)

    async def slow_but_succeeds(_agent, _req):
        await asyncio.sleep(0.08)
        return True

    handler, send = _make_command_handler(
        cancel_fn=AsyncMock(),
        owned_turn=False,
        agent_stop=slow_but_succeeds,
        timeout=0.03,
    )
    ctx = _slash_ctx()

    assert await handler.handle_stop(ctx) is True
    assert send.await_count == 0


def _telegram_bot_for_test() -> TelegramBot:
    bot = TelegramBot(TelegramConfig(bot_token="123456:test-token"))
    bot.check_authorization = Mock(return_value=AuthResult(allowed=True))
    bot.should_allow_plain_bind = Mock(return_value=False)
    bot.send_message = AsyncMock(return_value="sent-1")
    return bot


def _tg_msg_update(update_id: int, text: str) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "chat": {"id": 555, "type": "private"},
            "from": {"id": 42, "first_name": "Pat"},
            "text": text,
        },
    }


@pytest.mark.asyncio
async def test_telegram_stop_releases_person_lock_so_new_answers_at_once_and_messages_keep_order(monkeypatch):
    monkeypatch.setattr("modules.im.telegram.chat_discovery.remember_chat", lambda *a, **k: None)
    monkeypatch.setattr("modules.im.telegram.chat_discovery.remember_thread", lambda *a, **k: None)
    bot = _telegram_bot_for_test()
    stop_started = asyncio.Event()
    stop_release = asyncio.Event()
    new_done = asyncio.Event()
    seen_messages: list[str] = []

    async def on_stop(_ctx, _args):
        stop_started.set()
        await stop_release.wait()

    async def on_new(_ctx, _args):
        new_done.set()

    async def on_message(_ctx, text):
        seen_messages.append(text)

    bot.register_callbacks(on_message=on_message, on_command={"stop": on_stop, "new": on_new})

    bot._spawn_update_task(_tg_msg_update(1, "/stop"))
    await asyncio.wait_for(stop_started.wait(), timeout=2.0)

    # While /stop is still hanging, /new from the same person passes the lock immediately.
    bot._spawn_update_task(_tg_msg_update(2, "/new"))
    await asyncio.wait_for(new_done.wait(), timeout=2.0)
    assert not stop_release.is_set()

    # An ordinary message right behind /stop waits for /stop (never overtakes it).
    order_log: list[str] = []
    first_in_routing = asyncio.Event()
    release_first_routing = asyncio.Event()

    async def slow_topic_route(ctx, _message, text):
        order_log.append(f"enter:{text}")
        if text == "first":
            first_in_routing.set()
            await release_first_routing.wait()
        order_log.append(f"exit:{text}")
        return ctx

    bot._maybe_route_to_forum_topic = slow_topic_route
    bot._spawn_update_task(_tg_msg_update(3, "first"))
    await asyncio.sleep(0.03)
    assert order_log == []

    # Once /stop finishes, ordinary messages proceed in exact order through _handle_scoped_update.
    stop_release.set()
    await asyncio.wait_for(first_in_routing.wait(), timeout=2.0)
    bot._spawn_update_task(_tg_msg_update(4, "second"))
    await asyncio.sleep(0.02)
    assert order_log == ["enter:first"]

    release_first_routing.set()
    await asyncio.wait_for(bot._drain_background_tasks(), timeout=2.0)
    assert order_log == ["enter:first", "exit:first", "enter:second", "exit:second"]
    assert seen_messages == ["first", "second"]


@pytest.mark.asyncio
async def test_telegram_stop_starts_at_once_even_when_message_callback_capacity_is_full(monkeypatch):
    monkeypatch.setattr("modules.im.telegram.chat_discovery.remember_chat", lambda *a, **k: None)
    monkeypatch.setattr("modules.im.telegram.chat_discovery.remember_thread", lambda *a, **k: None)
    bot = _telegram_bot_for_test()
    started = asyncio.Event()

    async def on_stop(_ctx, _args):
        started.set()

    bot.register_callbacks(on_message=AsyncMock(), on_command={"stop": on_stop})
    busy = [asyncio.create_task(asyncio.sleep(9)) for _ in range(bot._MAX_IN_FLIGHT_MESSAGE_CALLBACK_TASKS)]
    bot._message_callback_tasks.update(busy)
    try:
        bot._spawn_update_task(_tg_msg_update(15, "/stop"))
        await asyncio.wait_for(started.wait(), timeout=1.0)
    finally:
        for t in busy:
            t.cancel()
        await asyncio.gather(*busy, return_exceptions=True)


@pytest.mark.asyncio
async def test_telegram_background_stop_fault_sends_sentence(monkeypatch):
    monkeypatch.setattr("modules.im.telegram.chat_discovery.remember_chat", lambda *a, **k: None)
    monkeypatch.setattr("modules.im.telegram.chat_discovery.remember_thread", lambda *a, **k: None)
    bot = _telegram_bot_for_test()

    async def broken_stop(_ctx, _args):
        raise RuntimeError("boom")

    bot.register_callbacks(on_message=AsyncMock(), on_command={"stop": broken_stop})
    bot._spawn_update_task(_tg_msg_update(10, "/stop"))
    await asyncio.wait_for(bot._drain_background_tasks(), timeout=0.5)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[1] == _STOP_FAILED_SHORT


class _MemoryDispositions:
    def __init__(self) -> None:
        self._seen: set[tuple[str, str, str]] = set()

    def has_processed_message(self, scope: str, source: str, mid: str) -> bool:
        return (scope, source, mid) in self._seen

    def try_record_processed_message(self, scope: str, source: str, mid: str) -> bool:
        key = (scope, source, mid)
        if key in self._seen:
            return False
        self._seen.add(key)
        return True


def _wechat_bot_for_test() -> WeChatBot:
    bot = WeChatBot(WeChatConfig(bot_token="tok", base_url="https://ilinkai.weixin.qq.com"))
    bot.check_authorization = Mock(return_value=AuthResult(allowed=True))
    bot.should_allow_plain_bind = Mock(return_value=False)
    bot._send_bind_menu_hint_if_pending = AsyncMock()
    bot.send_message = AsyncMock(return_value="wx-sent")
    bot.sessions = _MemoryDispositions()
    return bot


def _wx_msg(message_id: str, text: str) -> dict:
    return {
        "from_user_id": "wx_u1",
        "message_id": message_id,
        "context_token": "ctok",
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    }


@pytest.mark.asyncio
async def test_wechat_stop_leaves_poll_loop_for_new_preserves_order_dedups_and_cancels_at_shutdown():
    bot = _wechat_bot_for_test()
    stop_calls = 0
    stop_started = asyncio.Event()
    stop_release = asyncio.Event()
    stop_cancelled = asyncio.Event()
    new_done = asyncio.Event()

    async def on_stop(_ctx, _args):
        nonlocal stop_calls
        stop_calls += 1
        stop_started.set()
        try:
            await stop_release.wait()
        except asyncio.CancelledError:
            stop_cancelled.set()
            raise

    async def on_new(_ctx, _args):
        new_done.set()

    ordinary_events: list[str] = []

    async def on_message(ctx, text):
        ordinary_events.append(f"start:{text}")
        await asyncio.sleep(0.02 if text == "one" else 0.0)
        ordinary_events.append(f"admit:{text}")
        ctx.resolve_inbound(received=True)

    bot.register_callbacks(on_message=on_message, on_command={"stop": on_stop, "new": on_new})

    # /stop starts as a tracked task and immediately returns so /new is handled at once.
    await asyncio.wait_for(bot._process_inbound_message(_wx_msg("m-stop", "/stop")), timeout=0.5)
    await asyncio.wait_for(stop_started.wait(), timeout=0.5)
    await asyncio.wait_for(bot._process_inbound_message(_wx_msg("m-new", "/new")), timeout=0.5)
    assert new_done.is_set()
    assert not stop_release.is_set()

    # Delivering the exact same /stop twice is one press.
    await asyncio.wait_for(bot._process_inbound_message(_wx_msg("m-stop", "/stop")), timeout=0.5)
    await asyncio.sleep(0.02)
    assert stop_calls == 1

    # An ordinary message right behind /stop waits for /stop (never overtakes it).
    first_msg = asyncio.create_task(bot._process_inbound_message(_wx_msg("m-1", "one")))
    await asyncio.sleep(0.03)
    assert ordinary_events == []

    # Once /stop finishes, ordinary messages proceed in exact order.
    stop_release.set()
    await asyncio.wait_for(first_msg, timeout=0.5)
    await bot._process_inbound_message(_wx_msg("m-2", "two"))
    assert ordinary_events == ["start:one", "admit:one", "start:two", "admit:two"]

    # Shutdown cancels and drains a still-hanging Stop task quietly.
    stop_release.clear()
    stop_started.clear()
    await asyncio.wait_for(bot._process_inbound_message(_wx_msg("m-stop-2", "/stop")), timeout=0.5)
    await asyncio.wait_for(stop_started.wait(), timeout=0.5)
    await asyncio.wait_for(bot._stop_poll(), timeout=0.5)
    assert stop_cancelled.is_set()
    assert len(bot._stop_tasks) == 0


@pytest.mark.asyncio
async def test_wechat_background_stop_fault_sends_sentence():
    bot = _wechat_bot_for_test()

    async def broken_stop(_ctx, _args):
        raise RuntimeError("wx boom")

    bot.register_callbacks(on_message=AsyncMock(), on_command={"stop": broken_stop})
    await bot._process_inbound_message(_wx_msg("m-fault", "/stop"))
    await asyncio.wait_for(asyncio.gather(*tuple(bot._stop_tasks)), timeout=0.5)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[1] == _STOP_FAILED_SHORT


@pytest.mark.asyncio
async def test_telegram_stop_then_new_on_real_claude_agent_answers_new_with_no_second_stop_line(monkeypatch):
    from modules.agents.claude_agent import ClaudeAgent
    from tests.test_claude_agent_sessions import _StubController

    monkeypatch.setattr("modules.im.telegram.chat_discovery.remember_chat", lambda *a, **k: None)
    monkeypatch.setattr("modules.im.telegram.chat_discovery.remember_thread", lambda *a, **k: None)

    class _HangingClient:
        def __init__(self):
            self.interrupt_started = asyncio.Event()
            self.closed = False

        async def interrupt(self):
            self.interrupt_started.set()
            await asyncio.Event().wait()

        async def disconnect(self):
            self.closed = True

        async def close(self):
            self.closed = True

    stub_controller = _StubController()
    stub_controller.emit_agent_message = AsyncMock()
    claude = ClaudeAgent(stub_controller)
    claude._remove_ack_reaction = AsyncMock()
    claude._remove_specific_pending_reaction = AsyncMock()

    key = "wechat_o9:/tmp/work"
    client = _HangingClient()
    stub_controller.claude_sessions[key] = client
    stub_controller.receiver_tasks[key] = asyncio.create_task(asyncio.Event().wait())
    claude._pending_requests[key] = [SimpleNamespace(context=SimpleNamespace(platform_specific={}), name="old")]

    async def _call_stop(_agent, req):
        return await claude.handle_stop(req)

    bot = _telegram_bot_for_test()
    cmd_handler, cmd_send = _make_command_handler(
        cancel_fn=AsyncMock(),
        owned_turn=False,
        agent_stop=_call_stop,
        backend="claude",
        timeout=5.0,
    )
    cmd_handler.controller.session_turns = None
    cmd_handler.controller.session_handler = SimpleNamespace(
        get_base_session_id=lambda _ctx: "wechat_o9",
        get_working_path=lambda _ctx: "/tmp/work",
        get_session_info=lambda _ctx: ("wechat_o9", "/tmp/work", key),
    )
    cmd_handler._get_im_client = lambda _ctx: bot

    new_replied = asyncio.Event()

    async def handle_new(ctx, _args):
        await claude.clear_sessions("wechat-user")
        await bot.send_message(ctx, "Started a new conversation.")
        new_replied.set()

    bot.register_callbacks(
        on_message=AsyncMock(),
        on_command={"stop": cmd_handler.handle_im_stop, "new": handle_new},
    )

    bot._spawn_update_task(_tg_msg_update(20, "/stop"))
    await asyncio.wait_for(client.interrupt_started.wait(), timeout=2.0)

    # /new arrives while Claude's SDK interrupt is hanging: passes lock + cancels interrupt + replies once.
    bot._spawn_update_task(_tg_msg_update(21, "/new"))
    await asyncio.wait_for(new_replied.wait(), timeout=2.0)
    await asyncio.wait_for(bot._drain_background_tasks(), timeout=2.0)

    assert client.closed is True
    assert cmd_send.await_count == 0
    assert [call.args[1] for call in bot.send_message.await_args_list] == ["Started a new conversation."]


@pytest.mark.asyncio
async def test_slow_lookup_counts_into_single_room_stop_limit():
    cancel = AsyncMock(return_value={"ok": True})
    handler, send = _make_command_handler(cancel_fn=cancel, timeout=0.05)

    async def slow_lookup(*_a, **_k):
        await asyncio.sleep(0.15)
        return True

    gate = handler.controller.session_turns
    gate.has_quota_wait = slow_lookup
    gate._has_active_durable_turn_async = slow_lookup

    ok = await asyncio.wait_for(handler.handle_im_stop(_slash_ctx()), timeout=0.2)
    assert ok is False
    assert send.await_count == 1
    assert send.await_args.args[1] == _STOP_FAILED_SHORT
    await asyncio.sleep(0.2)
    assert send.await_count == 1
    # A preliminary lookup that timed out must never start a fresh cancel against a later Turn.
    cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_late_claude_failure_on_direct_path_emits_no_second_line():
    from modules.agents.claude_agent import ClaudeAgent
    from tests.test_claude_agent_sessions import _StubController

    stub_controller = _StubController()
    stub_controller.emit_agent_message = AsyncMock()
    claude = ClaudeAgent(stub_controller)
    claude._remove_ack_reaction = AsyncMock()
    claude._remove_specific_pending_reaction = AsyncMock()
    key = "wechat_o9:/tmp/work"
    release = asyncio.Event()

    class _FailingClient:
        async def interrupt(self):
            await release.wait()
            raise RuntimeError("Control request timeout: interrupt")

        async def disconnect(self):
            pass

    stub_controller.claude_sessions[key] = _FailingClient()
    stub_controller.receiver_tasks[key] = asyncio.create_task(asyncio.Event().wait())
    claude._pending_requests[key] = [SimpleNamespace(context=SimpleNamespace(platform_specific={}), name="old")]

    async def _call_stop(_agent, req):
        return await claude.handle_stop(req)

    handler, send = _make_command_handler(
        cancel_fn=AsyncMock(),
        owned_turn=False,
        agent_stop=_call_stop,
        backend="claude",
        timeout=0.05,
    )
    handler.controller.session_turns = None
    handler._room_stop_timeout = lambda: 0.05
    handler.controller.session_handler = SimpleNamespace(
        get_base_session_id=lambda _c: "wechat_o9",
        get_working_path=lambda _c: "/tmp/work",
        get_session_info=lambda _c: ("wechat_o9", "/tmp/work", key),
    )

    ok = await asyncio.wait_for(handler.handle_im_stop(_slash_ctx()), timeout=0.25)
    assert ok is False
    assert send.await_count == 1
    assert send.await_args.args[1] == _STOP_FAILED_SHORT

    release.set()
    await asyncio.sleep(0.08)
    assert send.await_count == 1
    assert stub_controller.emit_agent_message.await_count == 0


@pytest.mark.asyncio
async def test_stored_turn_keeps_original_context_object_for_adapter():
    turn_ctx = MessageContext("U", "C", platform="telegram", platform_specific={"turn_token": "T"})
    seen: list[MessageContext] = []

    async def agent_stop(_agent, req):
        seen.append(req.context)
        req.context.platform_specific["_close_after_runtime_pending"] = True
        return True

    box: dict[str, CommandHandlers] = {}

    async def cancel(_sid, **_kwargs):
        turn_ctx.platform_specific["suppress_stop_no_active_notice"] = True
        return {"ok": await box["h"].handle_stop(turn_ctx), "status": "cancel_requested", "interrupt_accepted": True}

    handler, send = _make_command_handler(cancel_fn=cancel, owned_turn=True, agent_stop=agent_stop, backend="codex", timeout=1.0)
    box["h"] = handler

    assert await handler.handle_im_stop(_slash_ctx()) is True
    assert seen == [turn_ctx]
    assert seen[0] is turn_ctx
    assert turn_ctx.platform_specific.get("_close_after_runtime_pending") is True
    assert send.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("not_active", f"ℹ️ {_T('command.stop.noActiveSession')}"),
        ("runtime_unavailable", f"ℹ️ {_T('command.stop.noActiveSession')}"),
        ("interrupt_failed", _STOP_FAILED),
    ],
)
async def test_direct_stop_maps_stale_reasons_to_no_active_and_real_failure_to_stop_failed(reason, expected):
    async def agent_stop(_agent, req):
        req.stop_failure_reason = reason
        return False

    handler, send = _make_command_handler(cancel_fn=AsyncMock(), owned_turn=False, agent_stop=agent_stop, backend="claude", timeout=1.0)
    handler.controller.session_turns = None
    handler._room_stop_timeout = lambda: 1.0

    assert await handler.handle_im_stop(_slash_ctx()) is False
    assert [c.args[1] for c in send.await_args_list] == [expected]


@pytest.mark.asyncio
async def test_say_stop_reopens_mouth_when_first_send_raises():
    attempts: list[str] = []

    async def flaky_send(_ctx, text):
        attempts.append(text)
        if len(attempts) == 1:
            raise RuntimeError("transient send error")

    handler, _ = _make_command_handler(
        cancel_fn=AsyncMock(),
        owned_turn=False,
        agent_stop=AsyncMock(return_value=False),
        backend="claude",
        timeout=1.0,
    )
    handler.controller.session_turns = None
    handler._room_stop_timeout = lambda: 1.0
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=AsyncMock(side_effect=flaky_send))

    assert await handler.handle_im_stop(_slash_ctx()) is False
    assert attempts == [f"ℹ️ {_T('command.stop.noActiveSession')}", _STOP_FAILED_SHORT]


@pytest.mark.asyncio
async def test_telegram_quick_reply_waits_for_active_stop(monkeypatch):
    monkeypatch.setattr("modules.im.telegram.chat_discovery.remember_chat", lambda *a, **k: None)
    monkeypatch.setattr("modules.im.telegram.chat_discovery.remember_thread", lambda *a, **k: None)
    bot = _telegram_bot_for_test()
    bot.answer_callback = AsyncMock()
    stop_started = asyncio.Event()
    stop_release = asyncio.Event()
    events: list[str] = []

    async def on_stop(_ctx, _args):
        stop_started.set()
        await stop_release.wait()
        events.append("stop_done")

    async def on_callback(_ctx, data):
        events.append(f"cb:{data}")

    bot.register_callbacks(on_message=AsyncMock(), on_command={"stop": on_stop}, on_callback_query=on_callback)
    bot._spawn_update_task(_tg_msg_update(30, "/stop"))
    await asyncio.wait_for(stop_started.wait(), timeout=2.0)

    bot._spawn_update_task(
        {
            "update_id": 31,
            "callback_query": {
                "id": "cb1",
                "from": {"id": 42, "first_name": "Pat"},
                "data": "quick_reply:0",
                "message": {"message_id": 29, "chat": {"id": 555, "type": "private"}},
            },
        }
    )
    await asyncio.sleep(0.03)
    assert events == []

    stop_release.set()
    await asyncio.wait_for(bot._drain_background_tasks(), timeout=2.0)
    assert events == ["stop_done", "cb:quick_reply:0"]
