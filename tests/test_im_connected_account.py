"""Connection lifecycle, not stored settings, owns the IM account snapshot."""

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from config.v2_config import DiscordConfig, SlackConfig, TelegramConfig, V2Config
from config.v2_settings import SettingsStore
from modules.im import connected_account, telegram_api
from modules.im.discord import DiscordBot
from modules.im.multi import MultiIMClient
from modules.im.slack import SlackBot, SocketModeClient
from modules.im.telegram import TelegramBot
from modules.im.wechat import WeChatBot, WeChatConfig


@pytest.fixture(autouse=True)
def no_config_write(monkeypatch):
    config, settings = Mock(), Mock()
    monkeypatch.setattr(V2Config, "save", config)
    monkeypatch.setattr(SettingsStore, "save", settings)
    yield
    config.assert_not_called()
    settings.assert_not_called()


async def test_slack_socket_replacement_refreshes_identity_without_a_message(monkeypatch, caplog):
    caplog.set_level("INFO", logger="modules.im.slack")
    bot = SlackBot(SlackConfig(bot_token="fake", app_token="fake"))
    monkeypatch.setattr("modules.im.slack.resolve_proxy", lambda _: None)

    def init(socket, **kwargs):
        socket.closed = socket.stale = False

    async def connect(socket):
        socket.current_session = SimpleNamespace(closed=False)

    async def disconnect(socket):
        socket.current_session.closed = True

    monkeypatch.setattr(SocketModeClient, "__init__", init)
    monkeypatch.setattr(SocketModeClient, "connect", connect)
    monkeypatch.setattr(SocketModeClient, "disconnect", disconnect)
    auth = AsyncMock(side_effect=[
        {"ok": True, "team": "Acme\nLabs\u202e", "team_id": "T1", "user": "A" * 10000,
         "bot_id": "B1", "user_id": "U1", "url": "not public"},
        RuntimeError("unavailable"), {"ok": True, "team": "Other", "user": "Bot"},
    ])
    bot.web_client = SimpleNamespace(auth_test=auth)
    bot._ensure_clients()
    socket = bot.socket_client
    await socket.connect()
    assert await bot._get_bot_user_id() == "U1"
    auth.assert_awaited_once()
    account = bot.connected_account.copy()
    assert datetime.fromisoformat(account.pop("verified_at")).tzinfo
    assert account == {"platform": "slack", "workspace_name": "Acme Labs", "workspace_id": "T1",
                       "bot_name": "A" * 80, "bot_id": "B1"}
    socket.current_session.closed = True
    assert bot.connected_account is None
    await socket.connect()
    await bot._account.wait_for_identity()
    assert bot.connected_account is None
    await socket.connect()
    await bot._account.wait_for_identity()
    assert bot.connected_account["workspace_name"] == "Other"
    await socket.disconnect()
    assert bot.connected_account is None
    assert auth.await_count == 3
    assert caplog.messages.count("Slack Socket Mode: disconnected") == 3
    assert caplog.messages.count("Slack Socket Mode: connected (new session)") == 3


async def test_telegram_poll_continues_on_timeout_and_refreshes_after_recovery(monkeypatch):
    bot = TelegramBot(TelegramConfig(bot_token="fake"))
    monkeypatch.setattr(bot, "_sync_command_menu", AsyncMock())
    monkeypatch.setattr(connected_account, "_LOOKUP_SECONDS", 0.1)
    polling = asyncio.Event()
    calls = 0

    async def identity(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.Event().wait()
        return {"ok": True, "result": {"id": 11, "username": "avibe", "first_name": "Helper"}}

    polls = 0

    async def poll(*args, **kwargs):
        nonlocal polls
        polls += 1
        if polls == 1:
            polling.set()
            await bot._account.wait_for_identity()
            raise OSError("offline")
        if polls == 2:
            return {"result": []}
        await asyncio.Event().wait()

    monkeypatch.setattr(telegram_api, "get_me", identity)
    monkeypatch.setattr(telegram_api, "get_updates", poll)
    run = asyncio.create_task(bot._run())
    try:
        await asyncio.wait_for(polling.wait(), 1)
        assert bot.connected_account is None
        assert bot._is_command_for_other_bot("/start@someone_else")
        async def recovered():
            while not bot.connected_account:
                await asyncio.sleep(0.01)
        await asyncio.wait_for(recovered(), 5)
        assert calls == 2
        assert bot.connected_account["bot_username"] == "avibe"
        assert bot.connected_account["bot_name"] == "Helper"
        assert bot.connected_account["bot_id"] == "11"
    finally:
        bot.stop()
        await run
    assert bot.connected_account is None


async def test_telegram_recovers_routing_after_timeout_while_poll_stays_healthy(monkeypatch):
    bot = TelegramBot(TelegramConfig(bot_token="fake"))
    monkeypatch.setattr(bot, "_sync_command_menu", AsyncMock())
    monkeypatch.setattr(connected_account, "_LOOKUP_SECONDS", 0.01)
    monkeypatch.setattr(connected_account, "_IDENTITY_RETRY_SECONDS", 0.01)
    polling, recovered = asyncio.Event(), asyncio.Event()
    calls = 0

    async def identity(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.Event().wait()
        await asyncio.sleep(0.03)  # A valid routing lookup can outlive the optional status budget.
        recovered.set()
        return {"result": {"username": "helper", "id": 11}}

    async def poll(*args, **kwargs):
        polling.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(telegram_api, "get_me", identity)
    monkeypatch.setattr(telegram_api, "get_updates", poll)
    run = asyncio.create_task(bot._run())
    try:
        await asyncio.wait_for(polling.wait(), 1)
        await asyncio.wait_for(recovered.wait(), 1)
        assert not bot._is_command_for_other_bot("/start@helper")
        assert bot._is_command_for_other_bot("/start@other")
        assert bot._is_explicitly_addressed({"reply_to_message": {"from": {"id": 11}}}, "hello", [])
        assert bot.connected_account is None
        assert calls == 2
    finally:
        bot.stop()
        await run


async def test_discord_ready_resume_and_stop_and_no_inferred_wechat_name(monkeypatch, caplog):
    caplog.set_level("INFO", logger="modules.im.discord")
    client = SimpleNamespace(user=SimpleNamespace(name="First", id=13), add_view=Mock())
    monkeypatch.setattr("modules.im.discord.discord.Client", lambda **kw: client)
    discord = DiscordBot(DiscordConfig(bot_token="fake"))
    wechat = WeChatBot(WeChatConfig(bot_token="fake", base_url="https://example.invalid"))
    multi = MultiIMClient({"discord": discord, "wechat": wechat}, primary_platform="discord")
    multi.register_callbacks()
    await client.on_ready()
    await wechat._on_ready()
    assert list(multi.connected_accounts()) == ["discord"]
    assert multi.connected_accounts()["discord"]["bot_username"] == "First"
    await client.on_disconnect()
    assert multi.connected_accounts() == {}
    client.user.name = "Second"
    await client.on_resumed()
    assert multi.connected_accounts()["discord"]["bot_username"] == "Second"
    assert [msg for msg in caplog.messages if msg.startswith("Discord gateway:")] == [
        "Discord gateway: connected (new session)", "Discord gateway: disconnected", "Discord gateway: session resumed",
    ]
    discord.stop()
    assert multi.connected_accounts() == {}
