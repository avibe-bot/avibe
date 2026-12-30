"""Ordering at the concurrent IM entry points, before a Turn can admit the next input."""

import asyncio
import json
import threading
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from config.v2_config import DiscordConfig, LarkConfig, SlackConfig, TelegramConfig
from core.auth import AuthResult
from core.controller import Controller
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


@pytest.fixture
def to_controller():
    """What really stands between an adapter and the message handler: the controller, on a loop of its own."""
    controller, loop = Controller.__new__(Controller), asyncio.new_event_loop()
    controller._loop = loop
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield controller._dispatch_im_message_to_controller_loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


async def _until(test):
    async def look():
        while not test():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(look(), 5)


@pytest.mark.parametrize("platform,stop", [
    ("slack", "stop"), ("slack", "<@UBOT> stop"), ("discord", "stop"), ("discord", "<@7> stop"), ("lark", "stop"), ("telegram", "stop"),
])
async def test_a_stop_is_over_only_when_the_controller_has_stopped(platform, stop, to_controller, monkeypatch):
    """It is handed to another loop there. The next message in the room waits for the Stop, not for the handing over."""
    bot, send = _inbox(platform, monkeypatch)
    release, seen = threading.Event(), []

    async def handle(ctx, text):
        if "stop" in text:
            await asyncio.to_thread(release.wait, 10)
        seen.append(text.split()[-1])

    bot.register_callbacks(on_message=to_controller(handle))
    try:
        both = [asyncio.create_task(send(stop)), asyncio.create_task(send("next"))]
        await asyncio.wait_for(send("elsewhere", thread=11), 5)
        await _until(lambda: "elsewhere" in seen)
        await asyncio.sleep(0.2)
        assert seen == ["elsewhere"]
    finally:
        release.set()
    await asyncio.wait_for(asyncio.gather(*both), 5)
    await _until(lambda: len(seen) == 3)
    assert seen == ["elsewhere", "stop", "next"]


@pytest.mark.parametrize("platform", ["slack", "discord", "lark"])
async def test_a_stop_that_fails_in_the_controller_says_so_once(platform, to_controller, monkeypatch):
    bot, send = _inbox(platform, monkeypatch)

    async def handle(ctx, text):
        raise RuntimeError("failed to stop")

    bot.register_callbacks(on_message=to_controller(handle))
    await asyncio.wait_for(send("stop"), 5)
    await asyncio.wait_for(send("please stop here"), 5)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[1] == get_translator("en")("error.stopFailedShort")


@pytest.mark.parametrize("platform", ["slack", "discord", "lark"])
async def test_a_stop_that_hangs_in_the_controller_holds_no_other_stop_and_the_next_message_not_for_long(platform, to_controller, monkeypatch):
    bot, send = _inbox(platform, monkeypatch)
    monkeypatch.setattr(SessionTurnManager, "END_ANSWER_SECONDS", 0.1)
    release, seen = threading.Event(), []

    async def handle(ctx, text):
        seen.append(text)
        if text == "stop":
            await asyncio.to_thread(release.wait, 10)

    bot.register_callbacks(on_message=to_controller(handle))
    try:
        stops = [asyncio.create_task(send("stop")) for _ in range(2)]
        await _until(lambda: seen == ["stop", "stop"])
        await asyncio.wait_for(send("next"), 5)
        await _until(lambda: seen == ["stop", "stop", "next"])
        assert not any(task.done() for task in stops)
    finally:
        release.set()
    await asyncio.wait_for(asyncio.gather(*stops), 5)


async def test_slack_has_its_receipt_while_the_controller_is_still_stopping(to_controller, monkeypatch):
    """Without it within three seconds Slack sends the event again."""
    bot, _ = _inbox("slack", monkeypatch)
    release, entered = threading.Event(), threading.Event()

    async def handle(ctx, text):
        entered.set()
        await asyncio.to_thread(release.wait, 10)

    bot.register_callbacks(on_message=to_controller(handle))
    event = dict(type="message", user="1", channel="C1", thread_ts="10", ts="11", text="stop")
    socket = SimpleNamespace(send_socket_mode_response=AsyncMock())
    try:
        await asyncio.wait_for(bot._handle_socket_mode_request(
            socket, SimpleNamespace(type="events_api", payload=dict(event=event, team_id="T1"), envelope_id="e1")), 5)
        await _until(entered.is_set)
        socket.send_socket_mode_response.assert_awaited_once()
        assert bot._stop_tasks
    finally:
        release.set()
    await bot._drain_event_tasks()


@pytest.fixture
def slow_stop(to_controller):
    """A Stop the controller is at: ``entered``, then as long as nobody releases it, then ``stopped``."""
    held = SimpleNamespace(entered=threading.Event(), release=threading.Event(), stopped=threading.Event())

    async def handle(ctx, text):
        held.entered.set()
        await asyncio.to_thread(held.release.wait, 10)
        held.stopped.set()

    held.on_message = to_controller(handle)
    yield held
    held.release.set()


@pytest.mark.parametrize("platform", ["slack", "discord", "lark"])
def test_a_stop_goes_on_in_the_controller_when_the_connection_ends(platform, slow_stop, monkeypatch):
    """Its claim is spent, so nobody would press it again: the connection's loop takes nothing of it along."""
    async def connection():
        bot, send = _inbox(platform, monkeypatch)
        bot.register_callbacks(on_message=slow_stop.on_message)
        stop = asyncio.create_task(send("stop"))
        await _until(slow_stop.entered.is_set)
        assert not stop.done()

    asyncio.run(connection())  # Its end cancels whatever is left on that loop.
    slow_stop.release.set()
    assert slow_stop.stopped.wait(5)


@pytest.mark.parametrize("handed_over", [True, False])
async def test_slack_closes_without_waiting_for_a_stop_the_controller_has(handed_over, slow_stop, monkeypatch):
    """A hot removal gives it five seconds. One that is not handed over yet still is."""
    bot, _ = _inbox("slack", monkeypatch)
    bot._stop_event, asked, known = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def verify_team(*_):
        asked.set()
        await known.wait()
        return True

    bot._sender_team_matches = verify_team
    bot.register_callbacks(on_message=slow_stop.on_message)
    bot._create_event_task(bot._handle_event(dict(team_id="T1", event=dict(
        type="message", user="1", channel="C1", thread_ts="10", ts="11", text="stop"))))
    await asyncio.wait_for(asked.wait(), 5)
    if handed_over:
        known.set()
        await _until(slow_stop.entered.is_set)
    bot._stop_event.set()
    drained = asyncio.create_task(bot._drain_event_tasks())
    if not handed_over:
        await asyncio.sleep(0.05)
        assert not drained.done()
        known.set()
    await asyncio.wait_for(drained, 2)
    await _until(slow_stop.entered.is_set)
    assert not slow_stop.stopped.is_set()
    slow_stop.release.set()
    assert await asyncio.to_thread(slow_stop.stopped.wait, 5)
