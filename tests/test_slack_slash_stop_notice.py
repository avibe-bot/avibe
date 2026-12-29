"""Tests for the Slack native /stop no-active-session hint (channel & DM, en & zh)
and every unchanged Stop path.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from config.v2_config import SlackConfig
from core.auth import AuthResult
from core.handlers.command_handlers import CommandHandlers
from core.handlers.message_handler import MessageHandler
from modules.im import MessageContext
from modules.im.slack import SlackBot
from vibe.i18n import get_translator

_EXPECTED_SLACK_SLASH = {
    "en": (
        "ℹ️ No active session to stop for this channel. "
        "Slack doesn't say which thread /stop was typed in; "
        'to stop work in a thread, mention Avibe there with "stop".'
    ),
    "zh": (
        "ℹ️ 此频道没有要停止的活动会话。"
        "Slack 不会告诉 Avibe /stop 是在哪个线程里输入的；"
        "要停止线程里的工作，请在那里 @Avibe 并写上「stop」。"
    ),
}
_EXPECTED_PLAIN = {
    "en": "ℹ️ No active session to stop for this channel.",
    "zh": "ℹ️ 此频道没有要停止的活动会话。",
}


def _make_handler(
    *,
    lang: str = "en",
    cancel_result=None,
    owned_turn: bool = False,
    agent_stop=None,
    skip_bot_room: bool = False,
) -> tuple[CommandHandlers, AsyncMock]:
    translator = get_translator(lang)
    gate = SimpleNamespace(
        END_ANSWER_SECONDS=25.0,
        _sqlite_engine=lambda: object(),
        has_quota_wait=AsyncMock(return_value=False),
        _has_active_durable_turn_async=AsyncMock(return_value=owned_turn),
        cancel=AsyncMock(return_value=cancel_result),
    )
    controller = SimpleNamespace(
        session_turns=gate,
        session_handler=SimpleNamespace(
            get_base_session_id=lambda ctx: f"{ctx.platform}_{ctx.channel_id}",
        ),
        resolve_agent_run_target=lambda _ctx, **kw: SimpleNamespace(workdir="/tmp"),
        agent_service=SimpleNamespace(handle_stop=agent_stop or AsyncMock(return_value=False)),
        resolve_agent_for_context=lambda _ctx: "claude",
    )
    handler = CommandHandlers.__new__(CommandHandlers)
    handler.controller = controller
    handler._skip_bot_room = AsyncMock(return_value=skip_bot_room)
    handler._get_session_key = Mock(return_value="slack::C1")
    handler._get_channel_context = lambda ctx: ctx
    handler._t = lambda key, **kwargs: translator(key, **kwargs)
    send = AsyncMock()
    handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=send)
    return handler, send


def _slack_slash_ctx(*, is_dm: bool = False, session_id: str | None = None, suppress: bool = False) -> MessageContext:
    channel = "D123" if is_dm else "C123"
    payload: dict[str, object] = {
        "platform": "slack",
        "trigger_id": "trig_1",
        "command": "stop",
        "is_dm": is_dm,
    }
    if session_id is not None:
        payload["agent_session_id"] = session_id
    if suppress:
        payload["suppress_stop_no_active_notice"] = True
    return MessageContext(
        user_id="U1",
        channel_id=channel,
        platform="slack",
        message_id="trig_1",
        platform_specific=payload,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("is_dm", [False, True], ids=["channel", "dm"])
@pytest.mark.parametrize("path", ["direct", "not_in_flight", "ended_during_stop"])
async def test_slack_native_slash_stop_nothing_to_stop_sends_one_message(monkeypatch, lang, is_dm, path):
    import core.services.agent_run_target as target_mod

    monkeypatch.setattr(target_mod, "find_existing_session_for_context", Mock(return_value=None))
    if path != "direct":
        handler, send = _make_handler(
            lang=lang,
            owned_turn=True,
            cancel_result=(
                {"ok": False, "code": "not_in_flight"} if path == "not_in_flight"
                else {"ok": True, "status": "stale_released", "successor_running": False}
            ),
        )
        ctx = _slack_slash_ctx(is_dm=is_dm, session_id="ses_1")
    else:
        handler, send = _make_handler(lang=lang, owned_turn=False)
        ctx = _slack_slash_ctx(is_dm=is_dm)

    ok = await handler.handle_im_stop(ctx)

    assert ok is False
    assert send.await_count == 1
    assert send.await_args.args[1] == _EXPECTED_SLACK_SLASH[lang]


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["en", "zh"])
@pytest.mark.parametrize("channel_id,is_dm", [("C123", False), ("D123", True)], ids=["channel", "dm"])
async def test_slack_bot_slash_command_entry_reaches_new_notice(monkeypatch, lang, channel_id, is_dm):
    import core.services.agent_run_target as target_mod

    monkeypatch.setattr(target_mod, "find_existing_session_for_context", Mock(return_value=None))
    handler, send = _make_handler(lang=lang, owned_turn=False)
    bot = SlackBot(SlackConfig(bot_token="xoxb-test", app_token="xapp-test"))
    bot.check_authorization = Mock(return_value=AuthResult(allowed=True))
    bot._is_dm_channel = AsyncMock(return_value=is_dm)
    bot.send_slash_response = AsyncMock()
    bot.register_callbacks(on_message=AsyncMock(), on_command={"stop": handler.handle_im_stop})

    await bot._handle_slash_command(
        {
            "command": "/stop",
            "user_id": "U1",
            "channel_id": channel_id,
            "trigger_id": "trig_real",
            "response_url": "https://hooks.slack.test/resp",
            "text": "",
        }
    )

    assert send.await_count == 1
    assert send.await_args.args[1] == _EXPECTED_SLACK_SLASH[lang]


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["en", "zh"])
async def test_slack_text_slash_stop_and_inline_stop_keep_existing_copy(monkeypatch, lang):
    import core.services.agent_run_target as target_mod

    monkeypatch.setattr(target_mod, "find_existing_session_for_context", Mock(return_value=None))
    handler, send = _make_handler(lang=lang, owned_turn=False)

    # Text "/stop" message on Slack (message_id is ts, not trigger_id).
    text_ctx = MessageContext(
        user_id="U1",
        channel_id="C123",
        thread_id="1700000000.000100",
        platform="slack",
        message_id="1700000000.000200",
        platform_specific={"platform": "slack"},
    )
    assert await handler.handle_im_stop(text_ctx) is False
    assert [c.args[1] for c in send.await_args_list] == [_EXPECTED_PLAIN[lang]]

    # Inline "stop" inside a Slack thread.
    translator = get_translator(lang)
    msg_handler = MessageHandler.__new__(MessageHandler)
    msg_handler.controller = SimpleNamespace(
        session_turns=SimpleNamespace(
            END_ANSWER_SECONDS=25.0,
            cancel=AsyncMock(return_value={"ok": False, "code": "not_in_flight"}),
        ),
        agent_service=SimpleNamespace(handle_stop=AsyncMock(return_value=False)),
        resolve_agent_for_context=lambda _ctx: "claude",
    )
    msg_handler.controller.resolve_agent_run_target = lambda _ctx, **kw: SimpleNamespace(workdir="/tmp")
    msg_handler.session_handler = SimpleNamespace(get_base_session_id=lambda _ctx: "slack_T1")
    msg_handler._get_session_key = Mock(return_value="slack::C123")
    msg_handler._t = lambda key, **kwargs: translator(key, **kwargs)
    inline_send = AsyncMock()
    msg_handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=inline_send)
    inline_ctx = MessageContext(
        user_id="U1",
        channel_id="C123",
        thread_id="1700000000.000100",
        platform="slack",
        message_id="1700000000.000300",
        platform_specific={"platform": "slack", "agent_session_id": "ses_1"},
    )
    assert await msg_handler._handle_inline_stop(inline_ctx) is False
    assert [c.args[1] for c in inline_send.await_args_list] == [_EXPECTED_PLAIN[lang]]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "discord", "lark", "wechat"])
async def test_other_platforms_keep_existing_copy(monkeypatch, platform):
    import core.services.agent_run_target as target_mod

    monkeypatch.setattr(target_mod, "find_existing_session_for_context", Mock(return_value=None))
    handler, send = _make_handler(lang="en", owned_turn=False)
    ctx = MessageContext(
        user_id="U1",
        channel_id="C1",
        platform=platform,
        message_id="trig_1",
        platform_specific={"platform": platform, "trigger_id": "trig_1"},
    )
    assert await handler.handle_im_stop(ctx) is False
    assert [c.args[1] for c in send.await_args_list] == [_EXPECTED_PLAIN["en"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_mode", ["durable_turn", "quota_wait", "channel_session"])
async def test_slack_slash_stop_that_stopped_something_adds_nothing(monkeypatch, stop_mode):
    import core.services.agent_run_target as target_mod

    monkeypatch.setattr(target_mod, "find_existing_session_for_context", Mock(return_value=None))
    if stop_mode == "durable_turn":
        handler, send = _make_handler(
            owned_turn=True,
            cancel_result={"ok": True, "status": "cancel_requested", "interrupt_accepted": True},
        )
        ctx = _slack_slash_ctx(session_id="ses_1")
        assert await handler.handle_im_stop(ctx) is True
        assert send.await_count == 0
    elif stop_mode == "quota_wait":
        handler, send = _make_handler(
            owned_turn=True,
            cancel_result={"ok": True, "status": "canceled", "interrupt_accepted": False},
        )
        ctx = _slack_slash_ctx(session_id="ses_1")
        assert await handler.handle_im_stop(ctx) is True
        assert [c.args[1] for c in send.await_args_list] == [get_translator("en")("command.stop.waitCanceled")]
    else:
        handler, send = _make_handler(owned_turn=False, agent_stop=AsyncMock(return_value=True))
        ctx = _slack_slash_ctx()
        assert await handler.handle_im_stop(ctx) is True
        assert send.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["stop_failed", "stop_unknown", "bot_room", "suppressed"])
async def test_slack_slash_stop_failure_bot_room_and_suppressed_unchanged(monkeypatch, case):
    import core.services.agent_run_target as target_mod

    monkeypatch.setattr(target_mod, "find_existing_session_for_context", Mock(return_value=None))
    if case == "stop_failed":
        handler, send = _make_handler(
            owned_turn=True,
            cancel_result={"ok": False, "code": "stop_failed", "reason": "refused", "backend": "claude"},
        )
        assert await handler.handle_im_stop(_slack_slash_ctx(session_id="ses_1")) is False
        assert [c.args[1] for c in send.await_args_list] == [get_translator("en")("error.stopFailed")]
    elif case == "stop_unknown":
        handler, send = _make_handler(
            owned_turn=True,
            cancel_result={"ok": False, "code": "stop_unknown", "reason": "stop_unknown", "backend": "codex"},
        )
        assert await handler.handle_im_stop(_slack_slash_ctx(session_id="ses_1")) is False
        assert [c.args[1] for c in send.await_args_list] == [get_translator("en")("error.stopFailedShort")]
    elif case == "bot_room":
        handler, send = _make_handler(owned_turn=False, skip_bot_room=True)
        assert await handler.handle_im_stop(_slack_slash_ctx()) is None
        assert send.await_count == 0
    else:
        handler, send = _make_handler(owned_turn=False)
        assert await handler.handle_im_stop(_slack_slash_ctx(suppress=True)) is False
        assert send.await_count == 0


def test_existing_no_active_session_copy_is_unchanged():
    assert get_translator("en")("command.stop.noActiveSession") == "No active session to stop for this channel."
    assert get_translator("zh")("command.stop.noActiveSession") == "此频道没有要停止的活动会话。"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("channel_id", "event_type", "require_mention"),
    [
        ("C123", "app_mention", True),
        ("C123", "app_mention", False),
        ("D123", "message", True),
    ],
    ids=["channel_require_mention_on", "channel_require_mention_off", "dm_thread"],
)
async def test_slack_mention_stop_in_thread_reaches_inline_stop(
    monkeypatch, channel_id, event_type, require_mention
):
    from tests.test_slack_dm_mentions import _OfflineWebClient

    monkeypatch.setattr("modules.im.slack.AsyncWebClient", _OfflineWebClient)
    monkeypatch.setattr("core.handlers.message_handler.bound_bot_handle", lambda *_a, **_k: None)

    agent_stop = AsyncMock(return_value=True)
    msg_handler = MessageHandler.__new__(MessageHandler)
    msg_handler.controller = SimpleNamespace(
        config=SimpleNamespace(platform="slack"),
        session_turns=None,
        agent_service=SimpleNamespace(handle_stop=agent_stop),
        agent_auth_service=SimpleNamespace(maybe_consume_setup_reply=AsyncMock(return_value=False)),
        resolve_agent_for_context=lambda _ctx: "claude",
    )
    msg_handler.controller.resolve_agent_run_target = lambda _ctx, **kw: SimpleNamespace(workdir="/tmp")
    msg_handler.session_handler = SimpleNamespace(
        get_base_session_id=lambda ctx: f"slack_{ctx.thread_id}",
    )
    msg_handler._get_session_key = Mock(return_value=f"slack::{channel_id}")
    msg_handler._get_settings_manager = Mock(return_value=None)
    msg_handler._claim_native_human_event = Mock(return_value=True)
    msg_handler._t = lambda key, **kwargs: get_translator("en")(key, **kwargs)
    msg_handler._get_im_client = lambda _ctx: SimpleNamespace(send_message=AsyncMock())

    bot = SlackBot(SlackConfig(bot_token="xoxb-test", app_token="xapp-test", require_mention=require_mention))
    bot.web_client = _OfflineWebClient(token="xoxb-test")
    bot._bot_user_id = "U_BOT"
    bot.check_authorization = Mock(return_value=AuthResult(allowed=True))
    bot._is_dm_channel = AsyncMock(return_value=channel_id.startswith("D"))
    bot.register_callbacks(on_message=msg_handler.handle_user_message, on_command={})

    payload = {
        "team_id": "T1",
        "authorizations": [{"user_id": "U_BOT"}],
        "event": {
            "type": event_type,
            "channel": channel_id,
            "user": "U1",
            "text": "<@U_BOT> stop",
            "thread_ts": "1710000000.000100",
            "ts": "1710000000.000200",
        },
    }
    await bot._handle_event(payload)

    agent_stop.assert_awaited_once()
    req = agent_stop.await_args.args[1]
    assert req.context.channel_id == channel_id
    assert req.context.thread_id == "1710000000.000100"
