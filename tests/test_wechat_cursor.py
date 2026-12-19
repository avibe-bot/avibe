"""WeChat polling through the durable IM gate (MESSAGE-DELIVERY-338)."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from core.handlers import im_delivery
from core.handlers.message_handler import MessageHandler
from core.vibe_agents import AgentUnavailableError
from modules.im import wechat
from modules.im.wechat import WeChatBot, WeChatConfig
from modules.settings_manager import SettingsManager
from storage.models import message_deliveries
from tests.test_im_bot_delivery import app  # noqa: F401
from tests.test_message_handler_typing import _StubController, _StubSessionHandler
from tests.test_scope_bot_routing import patch, store  # noqa: F401
from tests.test_session_delivery_fsm import _fsm_schema_template, managers  # noqa: F401


def message(mid, user="pat"):
    return {"from_user_id": user, "message_id": mid, "item_list": [{"type": 1, "text_item": {"text": mid}}]}


@pytest.fixture
def wire(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(wechat, "_SHORT_RETRY_SECONDS", 0)
    monkeypatch.setattr(WeChatBot, "_notify_connection_state", AsyncMock())
    cursors = []

    async def updates(_url, _token, cursor, **kwargs):
        cursors.append(cursor)
        if cursor == "next" or len(cursors) > 8:
            raise asyncio.CancelledError
        return {"get_updates_buf": "next", "msgs": batch}

    batch = [message("one"), message("two")]
    monkeypatch.setattr(wechat.wechat_api, "get_updates", updates)
    return batch, cursors


def client(callback):
    bot = WeChatBot(WeChatConfig(bot_token="token"))
    bot._stop_event = asyncio.Event()
    bot.on_message_callback = callback
    bot._load_sync_buf()
    return bot


@pytest.mark.asyncio
async def test_restart_replays_interrupted_batch_through_bot_admission(wire, app, store, monkeypatch):
    _, cursors = wire
    store.add_user("pat", "Pat", platform="wechat")
    patch({"platform": "wechat", "scope": "user", "id": "pat"}, routing={"bot_handle": "main"})
    app.message_handler.settings_manager = SettingsManager(platform="wechat")
    started, release = asyncio.Event(), asyncio.Event()
    reserve = im_delivery.reserve_bot_input
    attempts = []

    def flaky_reserve(context, *args, **kwargs):
        attempts.append(context.message_id)
        if len(attempts) == 1:
            raise OSError("temporary write failure")
        return reserve(context, *args, **kwargs)

    monkeypatch.setattr(im_delivery, "reserve_bot_input", flaky_reserve)

    async def receive(context, text):
        if len(attempts) == 1:
            started.set()
            await release.wait()
        await app.message_handler.handle_user_message(context, text)

    first = client(receive)
    first._sync_buf = "old"
    first._save_sync_buf()
    poll = asyncio.create_task(first._poll_loop())
    await asyncio.wait_for(started.wait(), 3)
    poll.cancel()
    release.set()
    await asyncio.wait_for(poll, 3)
    assert first._sync_buf == "old"
    assert attempts == ["one", "one"]
    await asyncio.gather(*first._message_callback_tasks)
    second = client(receive)
    assert second._sync_buf == "old"
    await asyncio.wait_for(second._poll_loop(), 3)
    assert cursors == ["old", "old", "old", "next"]
    assert attempts == ["one", "one", "two"]  # first Delivery found before re-admission
    with store._service.engine.connect() as conn:
        assert len(conn.scalars(select(message_deliveries.c.id)).all()) == 2
    await asyncio.gather(*second._message_callback_tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,attempts,notices,deliveries", [
    ("disabled", 1, [1], 0), ("missing", 1, [1], 0), ("transient", 2, [], 1), ("persistent", 5, [5], 0),
])
async def test_agent_failure_reported_only_on_terminal_attempt(
    wire, managers, monkeypatch, failure, attempts, notices, deliveries,
):
    batch, cursors = wire
    batch.pop()
    manager, _, engine, _, _ = managers
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: engine)
    controller = _StubController(platform="wechat", ack_mode="typing", typing_result=True)
    controller.session_turns = manager
    handler = MessageHandler(controller)
    sessions = _StubSessionHandler()
    handler.set_session_handler(sessions)
    if failure in {"disabled", "missing"}:
        error = AgentUnavailableError("unavailable", agent_name="demo", reason=failure)
        sessions.get_session_info = Mock(side_effect=error)
    else:
        errors = [OSError("busy"), "ses_fsm"] if failure == "transient" else OSError("busy")
        sessions.ensure_agent_session_id = Mock(side_effect=errors)
    reported = []
    handler._emit_agent_dispatch_failure = AsyncMock(side_effect=lambda *_: reported.append(len(cursors)))
    bot = client(handler.handle_user_message)
    await asyncio.wait_for(bot._poll_loop(), 3)
    await asyncio.gather(*bot._message_callback_tasks)
    assert reported == notices
    assert cursors == [""] * attempts + ["next"]
    with engine.connect() as conn:
        assert len(conn.scalars(select(message_deliveries.c.id)).all()) == deliveries


@pytest.mark.asyncio
async def test_retry_only_failed_item_then_skip_poison_and_finish_batch(wire, caplog):
    batch, cursors = wire
    batch[:] = [message("ok"), message("bad"), message("ok", "another"), message("ok")]
    calls = []

    async def receive(context, text):
        calls.append((context.user_id, text))
        if text == "bad" or (context.user_id == "another" and calls.count(("another", text)) == 1):
            raise OSError("not received")

    bot = client(receive)
    await asyncio.wait_for(bot._poll_loop(), 2)
    assert cursors == [""] * 6 + ["next"]
    assert calls == [("pat", "ok")] + [("pat", "bad")] * 5 + [("another", "ok")] * 2
    assert "Skipping WeChat message after 5" in caplog.text
    assert client(receive)._sync_buf == "next"


@pytest.mark.asyncio
async def test_completed_command_and_denial_are_not_reinterpreted_on_restart(wire, store):
    batch, _ = wire
    batch[:] = [message("/new"), message("denied", "lee"), message("two")]
    store.add_user("pat", "Pat", platform="wechat")
    command, denial = AsyncMock(), AsyncMock()
    entered = asyncio.Event()

    async def interrupted(context, text):
        entered.set()
        await asyncio.Event().wait()

    def configured(callback):
        bot = client(callback)
        bot.set_settings_manager(SettingsManager(platform="wechat"))
        bot.on_command_callbacks = {"new": command}
        bot.send_message = denial
        return bot

    first = configured(interrupted)
    poll = asyncio.create_task(first._poll_loop())
    await asyncio.wait_for(entered.wait(), 2)
    poll.cancel()
    await asyncio.wait_for(poll, 3)
    store.add_user("lee", "Lee", platform="wechat")
    received = AsyncMock()
    await asyncio.wait_for(configured(received)._poll_loop(), 2)
    command.assert_awaited_once()
    denial.assert_awaited_once()
    assert [call.args[1] for call in received.await_args_list] == ["two"]


@pytest.mark.asyncio
async def test_cancelled_callback_retries_without_consuming_poison_budget(wire):
    batch, cursors = wire
    batch.insert(0, {"message_id": "no-sender"})
    receive = AsyncMock(side_effect=[asyncio.CancelledError] * 5 + [None, None])
    await asyncio.wait_for(client(receive)._poll_loop(), 2)
    assert cursors == [""] * 6 + ["next"]
    assert [call.args[1] for call in receive.await_args_list] == ["one"] * 6 + ["two"]


@pytest.mark.asyncio
@pytest.mark.parametrize("hang", [False, True])
async def test_stop_waits_for_receive_but_not_forever(wire, monkeypatch, hang):
    monkeypatch.setattr(wechat, "_RECEIVE_DRAIN_SECONDS", 0.1, raising=False)
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    seen = []

    async def receive(context, text):
        started.set()
        await release.wait()
        seen.append(text)
        finished.set()

    bot = client(receive)
    run = asyncio.create_task(bot._run_until_stopped())
    await asyncio.wait_for(started.wait(), 2)
    bot.stop()
    await asyncio.sleep(0.01)
    assert not run.done()
    if not hang:
        release.set()
    await asyncio.wait_for(run, 1)
    assert finished.is_set() == (not hang)
    assert seen == ([] if hang else ["one"])
    assert not bot._sync_buf and not client(receive)._sync_buf
