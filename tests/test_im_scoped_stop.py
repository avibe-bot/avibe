"""Ordering at the concurrent IM entry points, before a Turn can admit the next input."""

import asyncio
import json
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from config.v2_config import DiscordConfig, LarkConfig, SlackConfig, TelegramConfig
from core.auth import AuthResult
from core.session_turns import SessionTurnManager
from modules.im.discord import DiscordBot
from modules.im.feishu import FeishuBot
from modules.im.slack import SlackBot
from modules.im.telegram import TelegramBot
from vibe.i18n import get_translator


def _inbox(platform, monkeypatch):
    ids = count(100)
    if platform == "slack":
        bot = SlackBot(SlackConfig(bot_token="xoxb-test", require_mention=False))
        bot._bot_user_id, bot._bot_id, bot._bot_team_id = "UBOT", "B1", "T1"
        bot.send_slash_response = AsyncMock()

        async def send(text, user=1, thread=10):
            mid = str(next(ids))
            if thread is None and text.startswith("/"):
                payload = dict(command=text, user_id=str(user), channel_id="C1", trigger_id=mid,
                               team_id="T1", response_url="https://hooks.slack.test/resp")
                req = SimpleNamespace(type="slash_commands", payload=payload, envelope_id=mid)
                socket = SimpleNamespace(send_socket_mode_response=AsyncMock())
                await bot._handle_socket_mode_request(socket, req)
                socket.send_socket_mode_response.assert_awaited_once()
            else:
                kind = "app_mention" if text.startswith("<@") else "message"
                event = dict(type=kind, user=str(user), channel="C1", thread_ts=thread, ts=mid, text=text)
                await bot._handle_event(dict(event=event, team_id="T1"))
    elif platform == "discord":
        bot = DiscordBot(DiscordConfig(require_mention=False))
        bot.client = SimpleNamespace(user=SimpleNamespace(id=7))
        monkeypatch.setattr("core.message_context.bound_bot_handle", lambda *_: None)

        async def send(text, user=1, thread=10):
            channel = Mock(spec=discord.Thread, parent_id=5, id=thread)
            await bot._on_message_event(SimpleNamespace(
                id=next(ids), author=SimpleNamespace(id=user, bot=False), channel=channel,
                guild=SimpleNamespace(id=2), mentions=[], content=text, attachments=[], reference=None, type=0,
            ))
    elif platform == "lark":
        bot = FeishuBot(LarkConfig(require_mention=False))

        async def send(text, user=1, thread=10):
            await bot._async_handle_message({
                "sender": {"sender_type": "user", "sender_id": {"open_id": str(user)}},
                "message": {"chat_id": "C1", "chat_type": "group", "message_id": str(next(ids)),
                            "root_id": thread, "message_type": "text", "content": json.dumps({"text": text})},
            })
    else:
        bot = TelegramBot(TelegramConfig(bot_token="123:test", require_mention=False))
        monkeypatch.setattr(bot, "_remember_discovered_chat", Mock())

        async def send(text, user=1, thread=10):
            bot._spawn_update_task({"message": {
                "message_id": next(ids), "chat": {"id": -5, "type": "supergroup"},
                "from": {"id": user}, "text": text, "message_thread_id": thread,
            }})

    bot.check_authorization = Mock(return_value=AuthResult(allowed=True))
    bot.send_message = AsyncMock()
    return bot, send


@pytest.mark.parametrize("platform,control,thread", [
    ("slack", "/stop", None), ("slack", "<@UBOT> stop", 10), ("slack", "/stop", 10),
    ("slack", "stop", None), ("discord", "/stop", 10), ("discord", "stop", 10),
    ("lark", "/stop", None), ("lark", "stop", 10), ("telegram", "stop", 10),
])
async def test_only_following_message_in_same_room_waits_for_stop(platform, control, thread, monkeypatch):
    bot, send = _inbox(platform, monkeypatch)
    started, release, bypassed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    seen = []

    async def stop(ctx, args):
        started.set()
        await release.wait()
        seen.append("claimed")

    async def message(ctx, text):
        if text == control:
            await stop(ctx, text)
        else:
            seen.append(text)
            if {"other user", "other thread"} <= set(seen):
                bypassed.set()

    new = asyncio.Event()
    bot.register_callbacks(on_message=message, on_command={"stop": stop, "new": AsyncMock(side_effect=lambda *_: new.set())})
    tasks = [asyncio.create_task(send(control, thread=thread))]
    try:
        await asyncio.wait_for(started.wait(), 1)
        if platform == "slack" and control == "/stop" and thread is None:
            await asyncio.wait_for(asyncio.shield(tasks[0]), 1)  # Socket Mode ack cannot wait for Stop.
        tasks.extend(asyncio.create_task(coro) for coro in (
            send("please stop here", thread=thread), send("/new", thread=thread),
            send("other user", user=2, thread=thread), send("other thread", thread=11),
        ))
        await asyncio.wait_for(asyncio.gather(new.wait(), bypassed.wait()), 1)
        assert sorted(seen) == ["other thread", "other user"]
    finally:
        release.set()
        await asyncio.gather(*tasks)
        if platform == "telegram":
            await bot._drain_background_tasks()
        if platform == "slack":
            await bot._drain_event_tasks()
        await asyncio.gather(*bot._stop_tasks)
    assert seen[-2:] == ["claimed", "please stop here"]


@pytest.mark.parametrize("platform", ["slack", "discord", "lark", "telegram"])
async def test_inline_stop_failure_notifies_once_but_a_sentence_is_ordinary(platform, monkeypatch):
    bot, send = _inbox(platform, monkeypatch)
    delivered = []

    async def message(ctx, text):
        delivered.append((text, asyncio.current_task() in bot._stop_tasks))
        if text == "stop" and ctx.thread_id:
            raise RuntimeError("failed to stop")

    bot.register_callbacks(on_message=message)
    await send("stop")
    await send("please stop here")
    if platform == "telegram":
        await send("stop", thread=None)
        await bot._drain_background_tasks()
        assert ("stop", False) in delivered
    assert ("please stop here", False) in delivered
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[1] == get_translator("en")("error.stopFailedShort")


async def test_slack_stop_is_registered_during_identity_lookup_and_wait_is_bounded(monkeypatch):
    bot, send = _inbox("slack", monkeypatch)
    monkeypatch.setattr(SessionTurnManager, "END_ANSWER_SECONDS", 0.1)
    started, release = asyncio.Event(), asyncio.Event()

    async def verify_team(payload, event, text):
        if text == "stop":
            started.set()
            await release.wait()
        return True

    bot._sender_team_matches = verify_team
    messages = AsyncMock()
    bot.register_callbacks(on_message=messages)
    stop = asyncio.create_task(send("<@UBOT> stop"))
    try:
        await asyncio.wait_for(started.wait(), 1)
        following = asyncio.create_task(send("next"))
        await asyncio.sleep(0)
        messages.assert_not_awaited()
        await asyncio.wait_for(following, 1)
        assert messages.await_args.args[1] == "next"
        assert not stop.done()
    finally:
        release.set()
        await stop
