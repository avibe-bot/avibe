"""IM network failures are misses, not deliveries or permanent capability decisions."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from slack_sdk.errors import SlackApiError

from config.v2_config import LarkConfig, SlackConfig
from core.dm_names import DMNames
from modules.im.base import MessageContext
from modules.im.feishu import FeishuBot
from modules.im.slack import SlackBot


@pytest.fixture
def slack():
    bot = SlackBot(SlackConfig(bot_token="test"))
    bot.web_client = AsyncMock()
    return bot


@pytest.fixture
def http(monkeypatch):
    session = MagicMock()
    session.__aenter__.return_value = session
    monkeypatch.setattr(aiohttp, "ClientSession", MagicMock(return_value=session))
    return session


@pytest.fixture
def clock(monkeypatch):
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now)

    def advance(seconds):
        nonlocal now
        now += seconds

    return advance


def api_error(error, status=200):
    response = MagicMock(status_code=status)
    response.get.side_effect = {"ok": False, "error": error}.get
    return SlackApiError("request failed", response)


@pytest.mark.parametrize("status", [204, 302, 403, 503, "timeout", "invalid"])
async def test_slash_response_only_accepts_direct_success(slack, http, caplog, status):
    url = "https://example.invalid/private-response"
    http.post = AsyncMock(return_value=SimpleNamespace(status=status))
    if isinstance(status, str):
        http.post.side_effect = asyncio.TimeoutError(url) if status == "timeout" else aiohttp.InvalidURL(url)
    assert await slack.send_slash_response(url, "ok") is (status == 204)
    assert url not in caplog.text
    if isinstance(status, int) and status != 204:
        assert str(status) in caplog.text
    if status == "timeout":
        assert "timed out" in caplog.text
    kwargs = http.post.call_args.kwargs
    assert kwargs["timeout"].total == 10 and not kwargs["allow_redirects"]
    assert kwargs["json"] == {"text": "ok", "response_type": "ephemeral"}


async def test_rtm_backs_off_then_reconnects_and_resets(slack, http, clock):
    connect = slack.web_client.rtm_connect
    connect.side_effect = [
        asyncio.TimeoutError(),
        OSError(),
        api_error("missing_scope", 503),
        {"ok": False, "error": "ratelimited"},
        {"ok": True, "url": "wss://example.invalid"},
        aiohttp.ClientError(),
        api_error("not_allowed_token_type"),
    ]
    ws = MagicMock(closed=False, close=AsyncMock(), send_json=AsyncMock())
    http.ws_connect = AsyncMock(return_value=ws)
    http.close = AsyncMock()
    for count, delay in enumerate((30, 60, 120, 240), 1):
        assert await slack._ensure_rtm_connection() is None
        clock(delay - 1)
        assert await slack._ensure_rtm_connection() is None
        assert connect.await_count == count
        clock(1)
    assert await slack._ensure_rtm_connection() is ws
    assert await slack.send_typing_indicator(MessageContext(user_id="U", channel_id="C"))
    ws.send_json.assert_awaited_once_with({"id": 1, "type": "typing", "channel": "C"})
    await slack._close_rtm()
    assert await slack._ensure_rtm_connection() is None
    clock(30)
    assert await slack._ensure_rtm_connection() is None
    assert connect.await_count == 7
    clock(3600)
    assert await slack._ensure_rtm_connection() is None
    assert connect.await_count == 7


async def test_typing_does_not_wait_for_or_duplicate_a_cold_connect(slack):
    started = asyncio.Event()

    async def hang():
        started.set()
        await asyncio.Event().wait()

    slack.web_client.rtm_connect.side_effect = hang
    context = MessageContext(user_id="U", channel_id="C")
    try:
        assert not await asyncio.wait_for(slack.send_typing_indicator(context), 1)
        await asyncio.wait_for(started.wait(), 1)
        assert not await slack.send_typing_indicator(context)
        slack.web_client.rtm_connect.assert_awaited_once()
    finally:
        await slack.shutdown()


@pytest.mark.parametrize(
    "error,delay",
    [
        (api_error("ratelimited"), 60),
        (api_error("missing_scope", 429), 60),
        (api_error("internal_error"), 60),
        (api_error("unknown"), 60),
        (api_error("user_not_found"), 21600),
        (api_error("missing_scope"), 21600),
        (asyncio.TimeoutError(), 60),
    ],
)
async def test_slack_dm_name_retries_with_the_adapter(slack, clock, error, delay):
    names = DMNames()
    slack.web_client.users_info.side_effect = [error, {"user": {"id": "U", "name": "Alice"}}]
    assert not await names.lookup(slack, "slack", "U")
    clock(delay - 1)
    assert await slack.get_user_info("U") == {"id": "U"}
    slack.web_client.users_info.assert_awaited_once()
    clock(1)
    assert await names.lookup(slack, "slack", "U") == "Alice"


async def test_dm_name_outer_timeout_also_uses_short_cooldown(monkeypatch, clock, slack):
    names = DMNames()
    slack.web_client.users_info.return_value = {"user": {"id": "U", "name": "Alice"}}
    with monkeypatch.context() as patch:
        patch.setattr("core.dm_names._LOOKUP_SECONDS", 0)
        assert not await names.lookup(slack, "slack", "U")
    clock(59)
    assert not await names.lookup(slack, "slack", "U")
    clock(1)
    assert await names.lookup(slack, "slack", "U") == "Alice"


@pytest.mark.parametrize(
    "status,code,delay",
    [
        (400, 99991400, 60),
        (400, 40003, 60),
        (429, 41050, 60),
        (503, 0, 60),
        (200, 123456, 60),
        (400, 41012, 21600),
        (400, 41050, 21600),
        (403, 99991672, 21600),
    ],
)
async def test_feishu_profile_retry(http, clock, status, code, delay):
    bot = FeishuBot(LarkConfig(app_id="app", app_secret="test"))
    bot._tenant_token = AsyncMock(return_value="token")
    reply = http.get.return_value.__aenter__.return_value
    reply.status = status
    reply.json = AsyncMock(return_value={"code": code})
    assert await bot.get_user_info("U") == {"id": "U"}
    reply.status = 200
    reply.json.return_value = {"code": 0, "data": {"user": {"name": "Alice"}}}
    clock(delay - 1)
    assert await bot.get_user_info("U") == {"id": "U"}
    http.get.assert_called_once()
    clock(1)
    assert (await bot.get_user_info("U"))["display_name"] == "Alice"


async def test_profile_cooldowns_are_per_user_capped_and_clearable(slack, clock):
    fetch = slack.web_client.users_info
    fetch.side_effect = OSError()
    for attempt, delay in enumerate((60, 120, 240, 480, 600, 600), 1):
        assert await slack.get_user_info("U") == {"id": "U"}
        clock(delay - 1)
        assert await slack.get_user_info("U") == {"id": "U"}
        assert fetch.await_count == attempt
        clock(1)
    fetch.side_effect = None
    fetch.return_value = {"user": {"id": "U", "name": "Alice"}}
    assert (await slack.get_user_info("U"))["name"] == "Alice"
    fetch.side_effect = api_error("invalid_auth")
    assert await slack.get_user_info("V") == {"id": "V"}
    assert (await slack.get_user_info("U"))["name"] == "Alice"
    slack.retry_user_info("V")
    slack.retry_user_info("U")
    fetch.side_effect = asyncio.TimeoutError()
    for uid in ("U", "V"):
        assert await slack.get_user_info(uid) == {"id": uid}
    assert fetch.await_count == 10
    clock(60)
    fetch.side_effect = None
    assert (await slack.get_user_info("U"))["name"] == "Alice"
