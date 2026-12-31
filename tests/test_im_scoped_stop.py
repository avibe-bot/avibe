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
from modules.im import MessageContext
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

        async def send(text, user=1, thread=10, chat="C1"):
            mid = str(next(ids))
            if thread is None and text.startswith("/"):
                payload = dict(command=text, user_id=str(user), channel_id="C1", trigger_id=mid,
                               team_id="T1", response_url="https://hooks.slack.test/resp")
                req = SimpleNamespace(type="slash_commands", payload=payload, envelope_id=mid)
                socket = SimpleNamespace(send_socket_mode_response=AsyncMock())
                await bot._handle_socket_mode_request(socket, req)
                socket.send_socket_mode_response.assert_awaited_once()
                await asyncio.sleep(0)  # Slack's envelopes each have a task, begun in their order; here the next is sent at once.
            else:
                kind = "app_mention" if text.startswith("<@") else "message"
                event = dict(type=kind, user=str(user), channel=chat, thread_ts=thread, ts=mid, text=text)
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

        async def send(text, user=1, thread=10, chat="group"):
            mentions = [{"key": "@_user_1", "id": {"open_id": "ou_bot"}}] if text.startswith("@_user_1") else []
            await bot._async_handle_message({
                "sender": {"sender_type": "user", "sender_id": {"open_id": str(user)}},
                "message": {"chat_id": "C1", "chat_type": chat, "message_id": str(next(ids)), "mentions": mentions,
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


def _callbacks(owner, monkeypatch, handle, **commands):
    """What the controller really gives an adapter, with ``handle`` in place of a Turn and of the command's own work."""
    async def nothing(*args):
        pass

    async def turn(controller, ctx, text):
        await handle(ctx, text)

    async def stop(ctx, args=""):
        await handle(ctx, "stop")

    class Handler:
        def __init__(self, **own):
            vars(self).update(own)

        def __getattr__(self, name):
            return nothing

    given = {}
    monkeypatch.setattr("core.services.dispatch.dispatch_turn", turn)
    owner.command_handler = Handler(**{"handle_im_stop": stop, **commands})
    owner.settings_handler = owner.message_handler = owner.session_handler = Handler()
    owner.im_client = SimpleNamespace(register_callbacks=lambda **more: given.update(more))
    owner._setup_callbacks()
    return {name: given[name] for name in ("on_message", "on_command")}


@pytest.fixture
def controller(monkeypatch):
    """What really stands between an adapter and the handlers, on a loop of its own. A message with "stop" in it and the command
    are at work until ``release``; ``seen`` is what the handler was done with, by the last word."""
    owner, loop = Controller.__new__(Controller), asyncio.new_event_loop()
    owner._loop, owner._delivery_recovery_complete = loop, asyncio.Event()
    owner._delivery_recovery_complete.set()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    held = SimpleNamespace(entered=[], seen=[], release=threading.Event())

    async def handle(ctx, text):
        held.entered.append(text.split()[-1])
        if "stop" in text:
            await asyncio.to_thread(held.release.wait, 10)
        held.seen.append(text.split()[-1])

    async def over():
        await asyncio.gather(*(asyncio.all_tasks() - {asyncio.current_task()}))

    async def new(ctx, args=""):
        await handle(ctx, "new")

    held.callbacks = _callbacks(owner, monkeypatch, handle, handle_new=new)
    yield held
    held.release.set()
    asyncio.run_coroutine_threadsafe(over(), loop).result(10)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


async def _until(test):
    async def look():
        while not test():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(look(), 5)


@pytest.mark.parametrize("platform,stop,same", [
    ("slack", "stop", {}), ("slack", "<@UBOT> stop", {}), ("discord", "stop", {}), ("discord", "<@7> stop", {}), ("lark", "stop", {}),
    ("slack", "stop", dict(thread=None, chat="D1")), ("slack", "<@UBOT> stop", dict(thread=None)), ("slack", "stop", dict(thread=None)),
    ("lark", "stop", dict(thread=None, chat="p2p")), ("lark", "@_user_1 stop", dict(thread=None)), ("lark", "stop", dict(thread=None)),
    ("slack", "/stop", {}), ("slack", "<@UBOT> /stop", {}), ("slack", "/stop", dict(thread=None)),  # The last is Slack's own command.
    ("discord", "/stop", {}), ("lark", "/stop", {}), ("lark", "@_user_1 /stop", dict(thread=None)),
])
async def test_the_next_message_waits_until_the_controller_has_stopped(platform, stop, same, controller, monkeypatch):
    """The adapter is rid of both at once. Somebody else, another thread, and a sentence with the word in it wait for nothing.
    At the top of a channel or in a direct chat each message has its own id for a thread: a partner hears them all as one."""
    bot, send = _inbox(platform, monkeypatch)
    bot.register_callbacks(**controller.callbacks)
    for words, more in ((stop, same), ("next", same), ("after", same), ("elsewhere", dict(thread=11)), ("somebody", dict(user=2)), ("please stop here", dict(user=3))):
        await asyncio.wait_for(send(words, **more), 5)
    await _until(lambda: len(controller.entered) == 4)
    await asyncio.sleep(0.2)
    assert controller.entered == ["stop", "elsewhere", "somebody", "here"] and controller.seen == ["elsewhere", "somebody"]
    controller.release.set()
    await _until(lambda: len(controller.seen) == 6)
    assert controller.entered[4:] == ["next", "after"] and controller.seen.index("stop") < controller.seen.index("next")


@pytest.mark.parametrize("platform,same", [("slack", {}), ("slack", dict(thread=None)), ("discord", {}), ("lark", {})])
async def test_a_new_chat_passes_a_stop_in_the_controller_and_the_message_behind_both_waits(platform, same, controller, monkeypatch):
    bot, send = _inbox(platform, monkeypatch)
    bot.register_callbacks(**controller.callbacks)
    for words in ("/stop", "/new", "next"):
        await asyncio.wait_for(send(words, **same), 5)
    await _until(lambda: controller.seen == ["new"])
    await asyncio.sleep(0.2)
    assert sorted(controller.entered) == ["new", "stop"]  # Which of the two is first there, nobody promises.
    controller.release.set()
    await _until(lambda: controller.seen == ["new", "stop", "next"])


@pytest.mark.parametrize("control", ["stop", "/stop"])
async def test_telegram_keeps_the_order_in_its_adapter(control, controller, monkeypatch):
    bot, send = _inbox("telegram", monkeypatch)
    bot.register_callbacks(**controller.callbacks)
    for words in (control, "next"):
        await send(words)
    await _until(lambda: controller.entered)
    await asyncio.sleep(0.2)
    assert controller.entered == ["stop"]
    controller.release.set()
    await _until(lambda: controller.seen == ["stop", "next"])
    await bot._drain_background_tasks()


@pytest.mark.parametrize("platform,first,second", [
    ("slack", "stop", "stop"), ("discord", "stop", "/stop"), ("lark", "/stop", "stop"), ("slack", "/stop", "/stop"),
])
async def test_a_stop_that_hangs_in_the_controller_holds_the_next_message_not_for_long(platform, first, second, controller, monkeypatch):
    """A second Stop does not wait for the first, and the message behind both goes on after the time there is."""
    bot, send = _inbox(platform, monkeypatch)
    monkeypatch.setattr(SessionTurnManager, "END_ANSWER_SECONDS", 0.3)
    bot.register_callbacks(**controller.callbacks)
    for words in (first, second, "next"):
        await send(words)
    await _until(lambda: controller.entered == ["stop", "stop", "next"])
    assert controller.seen in ([], ["next"])


@pytest.mark.parametrize("next_comes", ["before it is over", "in the step in which it ends"])
async def test_a_stop_that_waits_for_the_start_of_the_service_is_not_passed(next_comes, monkeypatch):
    """The next message can come just as the recovery ends, and find it done while the Stop is only being woken."""
    owner, seen = Controller.__new__(Controller), []
    owner._loop, owner._delivery_recovery_complete = None, asyncio.Event()
    monkeypatch.setattr(SessionTurnManager, "END_ANSWER_SECONDS", 0.2)  # A recovery may take longer than a Stop is given.

    async def handle(ctx, text):
        await asyncio.sleep(0.05 if text == "stop" else 0)
        seen.append(text)

    on_message = owner._dispatch_im_message_to_controller_loop(handle, wait_for_owner_recovery=True)
    context = MessageContext("U1", "C1", "slack", "10")
    await on_message(context, "stop")
    await asyncio.sleep(0.05)
    assert not seen
    await on_message(context, "next")
    if next_comes == "before it is over":
        await asyncio.sleep(0.4)
        assert not seen
    owner._delivery_recovery_complete.set()
    await _until(lambda: len(seen) == 2)
    assert seen == ["stop", "next"]


async def test_a_message_before_the_stop_does_not_wait_for_it():
    """Both come while the service is starting. Behind the Stop it would begin what he has just stopped."""
    owner, seen = Controller.__new__(Controller), []
    owner._loop, owner._delivery_recovery_complete = None, asyncio.Event()

    async def handle(ctx, text):
        seen.append(text)
        await asyncio.sleep(0.05)

    on_message = owner._dispatch_im_message_to_controller_loop(handle, wait_for_owner_recovery=True)
    context = MessageContext("U1", "C1", "slack", "10")
    for words in ("first", "stop", "next"):
        await on_message(context, words)
        await asyncio.sleep(0)
    owner._delivery_recovery_complete.set()
    await _until(lambda: len(seen) == 3)
    assert seen == ["first", "stop", "next"]


async def test_a_message_behind_two_stops_waits_for_both():
    owner, seen, ends = Controller.__new__(Controller), [], {"1": asyncio.Event(), "2": asyncio.Event()}
    owner._loop = None

    async def handle(ctx, text):
        if text == "stop":
            await ends[ctx.message_id].wait()
        seen.append(ctx.message_id)

    on_message = owner._dispatch_im_message_to_controller_loop(handle)
    for number, words in (("1", "stop"), ("2", "stop"), ("3", "next")):
        await on_message(MessageContext("U1", "C1", "slack", "10", number), words)
    for number, done in (("2", ["2"]), ("1", ["2", "1", "3"])):
        ends[number].set()
        await _until(lambda: len(seen) >= len(done))
        await asyncio.sleep(0.05)
        assert seen == done


async def test_a_stop_that_fails_in_the_controller_lets_the_next_message_go():
    owner, seen = Controller.__new__(Controller), []
    owner._loop = None

    async def handle(ctx, text):
        seen.append(text)
        if text == "stop":
            await asyncio.sleep(0)
            raise RuntimeError("failed to stop")

    on_message = owner._dispatch_im_message_to_controller_loop(handle)
    context = MessageContext("U1", "C1", "slack", "10")
    await on_message(context, "stop")
    await on_message(context, "next")
    await _until(lambda: seen == ["stop", "next"])


@pytest.mark.parametrize("notice", [None, TimeoutError("it may have arrived")])
@pytest.mark.parametrize("platform", ["telegram", "slack", "discord", "lark"])
async def test_a_stop_command_that_fails_is_told_once_and_lets_the_next_message_go(platform, notice, monkeypatch):
    owner, seen, told = Controller.__new__(Controller), [], AsyncMock(side_effect=notice)
    owner._loop = None

    async def handle(ctx, text):
        seen.append(text)
        if text == "stop":
            await asyncio.sleep(0)
            raise RuntimeError("failed to stop")

    bot, send = _inbox(platform, monkeypatch)
    bot.register_callbacks(**_callbacks(owner, monkeypatch, handle, _say_stop_failed=told))
    for words in ("/stop", "next"):
        await send(words)
    await _until(lambda: seen == ["stop", "next"])
    told.assert_awaited_once()
    bot.send_message.assert_not_awaited()


@pytest.mark.parametrize("control,thread", [("stop", 10), ("/stop", 10), ("/stop", None)])
@pytest.mark.parametrize("platform", ["slack", "discord", "lark"])
def test_a_stop_and_the_message_behind_it_outlive_the_connection(platform, control, thread, controller, monkeypatch):
    """The app has its receipts and sends neither again: the end of the connection's loop takes nothing along."""
    async def connection():
        bot, send = _inbox(platform, monkeypatch)
        bot.register_callbacks(**controller.callbacks)
        tasks = []
        for words in (control, "next"):
            tasks.append(asyncio.create_task(send(words, thread=thread)))
            await asyncio.sleep(0.01)
        await _until(lambda: controller.entered)
        await asyncio.wait(tasks, timeout=0.5)

    asyncio.run(connection())  # Its end cancels whatever is left on that loop.
    controller.release.set()
    asyncio.run(_until(lambda: controller.seen == ["stop", "next"]))


@pytest.mark.parametrize("control", ["stop", "/stop"])
async def test_slack_closes_at_once_and_keeps_the_order(control, controller, monkeypatch):
    """A hot removal gives it five seconds, and a Stop may take longer. What Slack itself still has to look up is waited for."""
    bot, _ = _inbox("slack", monkeypatch)
    known = asyncio.Event()

    async def verify_team(*_):
        return await known.wait()

    bot._sender_team_matches = verify_team
    bot.register_callbacks(**controller.callbacks)
    for ts, words in (("11", control), ("12", "next")):
        event = dict(type="message", user="1", channel="C1", thread_ts="10", ts=ts, text=words)
        bot._create_event_task(bot._handle_event(dict(event=event, team_id="T1")))
    closing = asyncio.create_task(bot._drain_event_tasks())
    await asyncio.sleep(0.05)
    assert not closing.done()
    known.set()
    await asyncio.wait_for(closing, 2)
    await _until(lambda: controller.entered)
    assert controller.entered == ["stop"]
    controller.release.set()
    await _until(lambda: controller.seen == ["stop", "next"])
