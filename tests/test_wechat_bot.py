import asyncio
from concurrent.futures import Future
import json
import logging
import unittest
from unittest.mock import AsyncMock
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.atomic_io import write_atomic
from config.v2_settings import SettingsStore, UserSettings
from core.auth import AuthResult
from modules.im import InlineButton, InlineKeyboard, MessageContext
from modules.im.wechat import WeChatBot, WeChatConfig, _get_updates_error_code
from modules.im import wechat_api as wechat_api_module
from modules.settings_manager import SettingsManager


class WeChatBotTests(unittest.IsolatedAsyncioTestCase):
    def _make_bot(self) -> WeChatBot:
        bot = WeChatBot(WeChatConfig(bot_token="token", base_url="https://ilinkai.weixin.qq.com"))
        setattr(bot.config, "cdn_base_url", "https://novac2c.cdn.weixin.qq.com/c2c")
        return bot

    def test_extract_text_reads_text_item_and_voice_text(self):
        msg = {
            "item_list": [
                {"type": 1, "text_item": {"text": "hello"}},
                {"type": 3, "voice_item": {"text": "world", "playtime": 2300}},
            ]
        }

        self.assertEqual(WeChatBot._extract_text(msg), "hello [Voice 2.3s] world")

    def test_extract_text_appends_quoted_message_title(self):
        msg = {
            "item_list": [
                {
                    "type": 1,
                    "text_item": {"text": "look at this"},
                    "ref_msg": {"title": "quoted image summary"},
                }
            ]
        }

        self.assertEqual(WeChatBot._extract_text(msg), "look at this\n[Quoted message: quoted image summary]")

    def test_sync_cursor_skips_unchanged_writes_and_retries_failure(self):
        """Polling the same cursor (also after restart) must not rewrite it.

        The API timeout test already returns the previous cursor; it never checks
        the adapter's disk writes or that a failed save remains retryable.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("modules.im.wechat.get_state_dir", return_value=Path(tmpdir)):
                bot = self._make_bot()
                bot._sync_buf = "cursor-a"
                bot._save_sync_buf()
                restored = self._make_bot()
                restored._load_sync_buf()
                self.assertEqual(restored._sync_buf, "cursor-a")
                with patch("modules.im.wechat.write_atomic", side_effect=AssertionError("unchanged cursor wrote")) as write:
                    bot._save_sync_buf()
                    restored._save_sync_buf()
                    write.assert_not_called()

                restored._sync_buf = "cursor-b"
                path = Path(tmpdir) / "wechat_sync_buf.json"
                with patch("config.atomic_io.replace_snapshot", side_effect=OSError("disk full")) as publish:
                    restored._save_sync_buf()
                    self.assertEqual(json.loads(path.read_text()), {"sync_buf": "cursor-a"})
                    publish.assert_called_once()
                restored._save_sync_buf()
                self.assertEqual(json.loads(path.read_text()), {"sync_buf": "cursor-b"})
                with patch("modules.im.wechat.write_atomic", side_effect=AssertionError("saved cursor wrote again")) as write:
                    restored._save_sync_buf()
                    write.assert_not_called()

    def test_normalize_poll_timeout_clamps_values(self):
        self.assertEqual(WeChatBot._normalize_poll_timeout("70000"), 60000)
        self.assertEqual(WeChatBot._normalize_poll_timeout("1000"), 5000)
        self.assertEqual(WeChatBot._normalize_poll_timeout("abc"), 35000)

    def test_get_updates_error_code_prefers_errcode(self):
        self.assertEqual(_get_updates_error_code({"errcode": -14, "errmsg": "session timeout"}), -14)
        self.assertIsNone(_get_updates_error_code({"ret": 0}))

    def test_wechat_api_metadata_matches_current_openclaw_weixin_interface(self):
        self.assertEqual(wechat_api_module.CHANNEL_VERSION, "2.4.3")
        self.assertEqual(wechat_api_module.ILINK_APP_ID, "bot")
        self.assertEqual(wechat_api_module.ILINK_APP_CLIENT_VERSION, 132099)
        with patch("vibe.__version__", "3.0.3.dev102+g5a817be5f"):
            self.assertEqual(
                wechat_api_module._build_base_info(),
                {"channel_version": "2.4.3", "bot_agent": "Avibe/3.0.3.dev102+g5a817be5f OpenClaw/2.4.3"},
            )
        self.assertEqual(
            wechat_api_module._build_common_headers(),
            {"iLink-App-Id": "bot", "iLink-App-ClientVersion": "132099"},
        )

    def test_wechat_api_bot_agent_sanitizes_version(self):
        self.assertEqual(wechat_api_module._safe_product_version("3.0.3 dev/102"), "3.0.3_dev_102")

    async def test_wechat_api_get_updates_adds_long_poll_timeout_grace(self):
        captured = {}

        class _Response:
            ok = True
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def text(self):
                return '{"ret": 0, "msgs": [], "get_updates_buf": "buf-2"}'

        class _Session:
            def __init__(self, timeout):
                captured["timeout"] = timeout.total

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def post(self, url, data=None, headers=None):
                captured["url"] = url
                captured["headers"] = headers
                captured["data"] = data
                return _Response()

        with patch("modules.im.wechat_api.aiohttp.ClientSession", side_effect=lambda timeout: _Session(timeout)):
            result = await wechat_api_module.get_updates(
                "https://wechat.example.com",
                "token",
                "buf-1",
                timeout_ms=35_000,
            )

        self.assertEqual(result["get_updates_buf"], "buf-2")
        self.assertEqual(captured["timeout"], 40.0)
        self.assertTrue(captured["url"].endswith("/ilink/bot/getupdates"))
        self.assertEqual(captured["headers"]["iLink-App-Id"], "bot")
        self.assertEqual(captured["headers"]["iLink-App-ClientVersion"], "132099")
        self.assertNotIn("Content-Length", captured["headers"])
        self.assertEqual(json.loads(captured["data"])["base_info"]["channel_version"], "2.4.3")

    async def test_wechat_api_get_updates_poll_logs_are_debug(self):
        class _Response:
            ok = True
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def text(self):
                return '{"ret": 0, "msgs": [], "get_updates_buf": "buf-2"}'

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def post(self, url, data=None, headers=None):
                return _Response()

        with patch("modules.im.wechat_api.aiohttp.ClientSession", side_effect=lambda timeout: _Session()):
            with self.assertLogs("modules.im.wechat_api", level="DEBUG") as captured:
                await wechat_api_module.get_updates(
                    "https://wechat.example.com",
                    "token",
                    "buf-1",
                    timeout_ms=35_000,
                )

        self.assertTrue(captured.records)
        self.assertTrue(
            all(record.levelno == logging.DEBUG for record in captured.records),
            [record.getMessage() for record in captured.records],
        )

    async def test_wechat_api_get_updates_returns_empty_response_on_timeout(self):
        class _TimeoutingRequest:
            async def __aenter__(self):
                raise TimeoutError()

            async def __aexit__(self, exc_type, exc, tb):
                return False

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def post(self, url, data=None, headers=None):
                return _TimeoutingRequest()

        with patch("modules.im.wechat_api.aiohttp.ClientSession", side_effect=lambda timeout: _Session()):
            result = await wechat_api_module.get_updates(
                "https://wechat.example.com",
                "token",
                "buf-1",
                timeout_ms=35_000,
            )

        self.assertEqual(result, {"ret": 0, "msgs": [], "get_updates_buf": "buf-1"})

    async def test_wechat_api_fetch_keeps_non_long_poll_timeout_unchanged(self):
        captured = {}

        class _Response:
            ok = True
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def text(self):
                return '{"ret": 0}'

        class _Session:
            def __init__(self, timeout):
                captured["timeout"] = timeout.total

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def post(self, url, data=None, headers=None):
                captured["headers"] = headers
                return _Response()

        with patch("modules.im.wechat_api.aiohttp.ClientSession", side_effect=lambda timeout: _Session(timeout)):
            result = await wechat_api_module._api_fetch(
                "https://wechat.example.com",
                "ilink/bot/test",
                {"hello": "world"},
                token="token",
                timeout_ms=15_000,
            )

        self.assertEqual(result, {"ret": 0})
        self.assertEqual(captured["timeout"], 15.0)
        self.assertEqual(captured["headers"]["iLink-App-Id"], "bot")
        self.assertEqual(captured["headers"]["iLink-App-ClientVersion"], "132099")

    async def test_wechat_api_notify_start_uses_current_metadata(self):
        captured = {}

        class _Response:
            ok = True
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def text(self):
                return '{"ret": 0}'

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def post(self, url, data=None, headers=None):
                captured["url"] = url
                captured["data"] = data
                captured["headers"] = headers
                return _Response()

        with patch("modules.im.wechat_api.aiohttp.ClientSession", side_effect=lambda timeout: _Session()):
            result = await wechat_api_module.notify_start("https://wechat.example.com", "token")

        self.assertEqual(result, {"ret": 0})
        self.assertTrue(captured["url"].endswith("/ilink/bot/msg/notifystart"))
        self.assertEqual(json.loads(captured["data"])["base_info"]["channel_version"], "2.4.3")
        self.assertEqual(captured["headers"]["iLink-App-Id"], "bot")
        self.assertEqual(captured["headers"]["iLink-App-ClientVersion"], "132099")

    async def test_wechat_api_qr_fetch_posts_current_interface_metadata(self):
        captured = {}

        class _Response:
            ok = True
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def json(self, content_type=None):
                captured["content_type"] = content_type
                return {"qrcode": "qr-token", "qrcode_img_content": "https://wechat.example.com/qr"}

        class _Session:
            def __init__(self, timeout):
                captured["timeout_total"] = timeout.total

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def post(self, url, data=None, headers=None):
                captured["url"] = url
                captured["data"] = data
                captured["headers"] = headers
                return _Response()

        with patch("modules.im.wechat_api.aiohttp.ClientSession", side_effect=lambda timeout: _Session(timeout)):
            result = await wechat_api_module.get_bot_qrcode(
                "https://wechat.example.com",
                "3",
                local_token_list=["token-1"],
            )

        self.assertEqual(result["qrcode"], "qr-token")
        self.assertTrue(captured["url"].endswith("/ilink/bot/get_bot_qrcode?bot_type=3"))
        self.assertEqual(json.loads(captured["data"]), {"local_token_list": ["token-1"]})
        self.assertEqual(captured["headers"]["iLink-App-Id"], "bot")
        self.assertEqual(captured["headers"]["iLink-App-ClientVersion"], "132099")
        self.assertEqual(captured["content_type"], None)
        self.assertEqual(captured["timeout_total"], 30.0)

    async def test_wechat_api_qr_status_uses_current_interface_headers_and_timeout(self):
        captured = {}

        class _Response:
            ok = True
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def text(self):
                return '{"status": "wait"}'

        class _Session:
            def __init__(self, timeout):
                captured["timeout"] = timeout.total

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def get(self, url, headers=None):
                captured["url"] = url
                captured["headers"] = headers
                return _Response()

        with patch("modules.im.wechat_api.aiohttp.ClientSession", side_effect=lambda timeout: _Session(timeout)):
            result = await wechat_api_module.get_qrcode_status(
                "https://wechat.example.com",
                "qr token",
                verify_code="1234",
                timeout_ms=3000,
            )

        self.assertEqual(result, {"status": "wait"})
        self.assertEqual(captured["timeout"], 3.0)
        self.assertIn("qrcode=qr%20token", captured["url"])
        self.assertIn("verify_code=1234", captured["url"])
        self.assertEqual(captured["headers"], {"iLink-App-Id": "bot", "iLink-App-ClientVersion": "132099"})

    async def test_get_user_info_does_not_invent_a_name(self):
        bot = self._make_bot()

        result = await bot.get_user_info("o9cq80wPgvrwjnEYWkG_55au4v8Q@im.wechat")

        self.assertEqual(result, {"id": "o9cq80wPgvrwjnEYWkG_55au4v8Q@im.wechat", "platform": "wechat"})

    async def test_send_typing_indicator_fetches_typing_ticket(self):
        bot = self._make_bot()
        context = MessageContext(user_id="user-1", channel_id="user-1", platform_specific={"context_token": "ctx-1"})

        with patch(
            "modules.im.wechat.wechat_api.get_config",
            new=AsyncMock(return_value={"ret": 0, "typing_ticket": "ticket-1"}),
        ) as mock_cfg:
            with patch("modules.im.wechat.wechat_api.send_typing", new=AsyncMock(return_value=True)) as mock_typing:
                result = await bot.send_typing_indicator(context)

        self.assertTrue(result)
        mock_cfg.assert_awaited_once()
        mock_typing.assert_awaited_once()

    async def test_clear_typing_indicator_uses_cached_ticket(self):
        bot = self._make_bot()
        context = MessageContext(user_id="user-1", channel_id="user-1", platform_specific={"context_token": "ctx-1"})
        bot._typing_tickets[("user-1", "ctx-1")] = "ticket-1"

        with patch("modules.im.wechat.wechat_api.send_typing", new=AsyncMock(return_value=True)) as mock_typing:
            result = await bot.clear_typing_indicator(context)

        self.assertTrue(result)
        args = mock_typing.await_args.args  # type: ignore[union-attr]
        self.assertEqual(args[3], "ticket-1")

    async def test_notify_connection_state_is_best_effort(self):
        bot = self._make_bot()

        with patch("modules.im.wechat_api.notify_start", new=AsyncMock(return_value={"ret": 0})) as start:
            await bot._notify_connection_state("start")

        start.assert_awaited_once_with("https://ilinkai.weixin.qq.com", "token")

        with patch("modules.im.wechat_api.notify_stop", new=AsyncMock(side_effect=RuntimeError("offline"))):
            await bot._notify_connection_state("stop")

    async def test_notify_connection_state_sends_stop_once(self):
        bot = self._make_bot()

        with patch("modules.im.wechat_api.notify_start", new=AsyncMock(return_value={"ret": 0})):
            await bot._notify_connection_state("start")

        with patch("modules.im.wechat_api.notify_stop", new=AsyncMock(return_value={"ret": 0})) as stop:
            await bot._notify_connection_state("stop")
            await bot._notify_connection_state("stop")

        stop.assert_awaited_once_with("https://ilinkai.weixin.qq.com", "token")

    async def test_process_inbound_message_dispatches_allowed_message(self):
        bot = self._make_bot()
        bot.check_authorization = lambda **kwargs: AuthResult(allowed=True, is_dm=True)
        bot.dispatch_text_command = AsyncMock(return_value=False)
        bot._process_media_items = AsyncMock(return_value=None)
        bot.on_message_callback = AsyncMock()

        msg = {
            "message_id": "mid-1",
            "from_user_id": "user-1",
            "context_token": "ctx-1",
            "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
        }

        await bot._process_inbound_message(msg)
        await asyncio.gather(*tuple(bot._message_callback_tasks))

        bot.on_message_callback.assert_awaited_once()
        args = bot.on_message_callback.await_args.args  # type: ignore[union-attr]
        self.assertEqual(args[0].user_id, "user-1")
        self.assertTrue(args[0].is_original_human_text)
        self.assertEqual(args[1], "hi")

    async def test_process_inbound_message_marks_quoted_text_nonordinary(self):
        bot = self._make_bot()
        bot.check_authorization = lambda **kwargs: AuthResult(allowed=True, is_dm=True)
        bot.dispatch_text_command = AsyncMock(return_value=False)
        bot._process_media_items = AsyncMock(return_value=None)
        bot.on_message_callback = AsyncMock()

        await bot._process_inbound_message(
            {
                "message_id": "mid-quoted",
                "from_user_id": "user-1",
                "item_list": [
                    {
                        "type": "TEXT",
                        "text_item": {"text": "reply"},
                        "ref_msg": {"title": "quoted"},
                    }
                ],
            }
        )
        await asyncio.gather(*tuple(bot._message_callback_tasks))

        context = bot.on_message_callback.await_args.args[0]  # type: ignore[union-attr]
        self.assertFalse(context.is_original_human_text)

    async def test_direct_voice_and_video_publish_ordinary_attachment_fact(self):
        bot = self._make_bot()
        bot.check_authorization = lambda **kwargs: AuthResult(allowed=True, is_dm=True)
        bot.dispatch_text_command = AsyncMock(return_value=False)
        bot.on_message_callback = AsyncMock()
        message = {
            "message_id": "mid-media",
            "from_user_id": "user-1",
            "item_list": [
                {
                    "type": 3,
                    "voice_item": {
                        "media": {"encrypt_query_param": "voice-query"}
                    },
                },
                {
                    "type": 5,
                    "video_item": {
                        "media": {"encrypt_query_param": "video-query"}
                    },
                },
            ],
        }

        await bot._process_inbound_message(message)
        await asyncio.gather(*tuple(bot._message_callback_tasks))

        context = bot.on_message_callback.await_args.args[0]  # type: ignore[union-attr]
        self.assertIs(context.is_original_human_attachment, True)
        self.assertEqual([file.mimetype for file in context.files or []], ["audio/silk", "video/mp4"])

    async def test_clearing_the_bind_menu_hint_keeps_a_concurrent_admin_change(self):
        """The hint is runtime bookkeeping: clearing it must not write back the bot's cached copy of the user."""
        SettingsStore.reset_instance()
        store = SettingsStore.get_instance()
        store.set_users_for_platform(
            "wechat",
            {"user-1": UserSettings(display_name="WeChat User", is_admin=True, pending_bind_menu_hint=True)},
        )
        store.save()
        bot = self._make_bot()
        bot.set_settings_manager(SettingsManager(platform="wechat"))
        bot.check_authorization = lambda **kwargs: AuthResult(allowed=True, is_dm=True)
        bot.dispatch_text_command = AsyncMock(return_value=False)
        bot._process_media_items = AsyncMock(return_value=None)
        bot.on_message_callback = AsyncMock()
        bot.send_message = AsyncMock(return_value="wc-hint")
        # The Web settings process demotes the user after the bot loaded it.
        web = SettingsStore()
        try:
            web.set_admin("user-1", False, platform="wechat")
        finally:
            web.close()

        await bot._process_inbound_message({
            "message_id": "mid-hint-admin",
            "from_user_id": "user-1",
            "context_token": "ctx-1",
            "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
        })
        await asyncio.gather(*tuple(bot._message_callback_tasks))

        bot.send_message.assert_awaited_once()
        reread = SettingsStore()
        try:
            user = reread.get_user("user-1", platform="wechat")
        finally:
            reread.close()
        self.assertEqual((user.is_admin, user.pending_bind_menu_hint), (False, False))  # type: ignore[union-attr]

    async def test_process_inbound_message_sends_pending_bind_menu_hint_once(self):
        SettingsStore.reset_instance()
        store = SettingsStore.get_instance()
        store.set_users_for_platform(
            "wechat",
            {
                "user-1": UserSettings(
                    display_name="WeChat User",
                    enabled=True,
                    pending_bind_menu_hint=True,
                )
            },
        )
        store.save()

        bot = self._make_bot()
        bot.set_settings_manager(SettingsManager(platform="wechat"))
        bot.check_authorization = lambda **kwargs: AuthResult(allowed=True, is_dm=True)
        bot.dispatch_text_command = AsyncMock(return_value=False)
        bot._process_media_items = AsyncMock(return_value=None)
        bot.on_message_callback = AsyncMock()
        bot.send_message = AsyncMock(return_value="wc-hint")

        msg = {
            "message_id": "mid-hint-1",
            "from_user_id": "user-1",
            "context_token": "ctx-1",
            "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
        }

        await bot._process_inbound_message(msg)
        await asyncio.gather(*tuple(bot._message_callback_tasks))

        bot.send_message.assert_awaited_once()
        self.assertIn("/start", bot.send_message.await_args.args[1])  # type: ignore[union-attr]
        bot.on_message_callback.assert_awaited_once()
        self.assertEqual(bot.on_message_callback.await_args.args[1], "hi")  # type: ignore[union-attr]
        user = SettingsStore.get_instance().get_user("user-1", platform="wechat")
        self.assertIsNotNone(user)
        self.assertFalse(user.pending_bind_menu_hint)  # type: ignore[union-attr]

        bot.send_message.reset_mock()
        bot.on_message_callback.reset_mock()
        second_msg = {
            "message_id": "mid-hint-2",
            "from_user_id": "user-1",
            "context_token": "ctx-2",
            "item_list": [{"type": 1, "text_item": {"text": "again"}}],
        }

        await bot._process_inbound_message(second_msg)
        await asyncio.gather(*tuple(bot._message_callback_tasks))

        bot.send_message.assert_not_awaited()
        bot.on_message_callback.assert_awaited_once()
        self.assertEqual(bot.on_message_callback.await_args.args[1], "again")  # type: ignore[union-attr]

    async def test_process_inbound_message_sends_pending_bind_menu_hint_before_command(self):
        SettingsStore.reset_instance()
        store = SettingsStore.get_instance()
        store.set_users_for_platform(
            "wechat",
            {
                "user-1": UserSettings(
                    display_name="WeChat User",
                    enabled=True,
                    pending_bind_menu_hint=True,
                )
            },
        )
        store.save()

        bot = self._make_bot()
        bot.set_settings_manager(SettingsManager(platform="wechat"))
        bot.check_authorization = lambda **kwargs: AuthResult(allowed=True, is_dm=True)
        bot._process_media_items = AsyncMock(return_value=None)
        bot.send_message = AsyncMock(return_value="wc-hint")
        bot.dispatch_text_command = AsyncMock(return_value=True)
        bot.on_message_callback = AsyncMock()

        msg = {
            "message_id": "mid-hint-command",
            "from_user_id": "user-1",
            "context_token": "ctx-1",
            "item_list": [{"type": 1, "text_item": {"text": "/start"}}],
        }

        await bot._process_inbound_message(msg)

        bot.send_message.assert_awaited_once()
        self.assertIn("/start", bot.send_message.await_args.args[1])  # type: ignore[union-attr]
        bot.dispatch_text_command.assert_awaited_once()
        bot.on_message_callback.assert_not_called()

    async def test_process_inbound_message_keeps_pending_bind_menu_hint_after_send_failure(self):
        SettingsStore.reset_instance()
        store = SettingsStore.get_instance()
        store.set_users_for_platform(
            "wechat",
            {
                "user-1": UserSettings(
                    display_name="WeChat User",
                    enabled=True,
                    pending_bind_menu_hint=True,
                )
            },
        )
        store.save()

        bot = self._make_bot()
        bot.set_settings_manager(SettingsManager(platform="wechat"))
        bot.check_authorization = lambda **kwargs: AuthResult(allowed=True, is_dm=True)
        bot.dispatch_text_command = AsyncMock(return_value=False)
        bot._process_media_items = AsyncMock(return_value=None)
        bot.on_message_callback = AsyncMock()
        bot.send_message = AsyncMock(side_effect=RuntimeError("temporary send failure"))

        msg = {
            "message_id": "mid-hint-fail",
            "from_user_id": "user-1",
            "context_token": "ctx-1",
            "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
        }

        await bot._process_inbound_message(msg)
        await asyncio.gather(*tuple(bot._message_callback_tasks))

        bot.send_message.assert_awaited_once()
        bot.on_message_callback.assert_awaited_once()
        self.assertEqual(bot.on_message_callback.await_args.args[1], "hi")  # type: ignore[union-attr]
        user = SettingsStore.get_instance().get_user("user-1", platform="wechat")
        self.assertIsNotNone(user)
        self.assertTrue(user.pending_bind_menu_hint)  # type: ignore[union-attr]

    async def test_process_inbound_message_persists_context_token(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict("os.environ", {"AVIBE_HOME": tmpdir}):
                bot = self._make_bot()
                bot.check_authorization = lambda **kwargs: AuthResult(allowed=True, is_dm=True)
                bot.dispatch_text_command = AsyncMock(return_value=False)
                bot._process_media_items = AsyncMock(return_value=None)

                bot.on_message_callback = AsyncMock()
                msg = {
                    "message_id": "mid-token-1",
                    "from_user_id": "user-1",
                    "context_token": "ctx-persisted",
                    "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
                }

                await bot._process_inbound_message(msg)

                cache_path = Path(tmpdir) / "state" / "wechat_context_tokens.json"
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertEqual(data["tokens"]["user-1"]["context_token"], "ctx-persisted")

                restored = self._make_bot()
                restored._load_context_tokens()
                self.assertEqual(restored._get_context_token_for_user("user-1"), "ctx-persisted")

    async def test_an_unchanged_token_costs_no_write(self):
        """A message writes to disk only when it changes what is on disk.

        ``_remember_context_token`` is reached from the WeChat polling loop for
        every inbound message carrying a token, and a user's token is the same
        message after message. That was merely wasteful while the write was a
        bare temp-file rename; through ``write_atomic`` each redundant one is an
        fsync of the payload and of the state directory, sitting between a batch
        of messages and their replies.
        """

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict("os.environ", {"AVIBE_HOME": tmpdir}):
                bot = self._make_bot()
                with patch("modules.im.wechat.write_atomic", wraps=write_atomic) as writes:
                    for _ in range(3):
                        bot._remember_context_token("user-1", "ctx-1")
                    self.assertEqual(writes.call_count, 1)

                    # A rotated token and a second user each change the document.
                    bot._remember_context_token("user-1", "ctx-2")
                    bot._remember_context_token("user-2", "ctx-9")
                    self.assertEqual(writes.call_count, 3)

                # Nor does a restarted process that reads back those same tokens.
                restored = self._make_bot()
                restored._load_context_tokens()
                with patch("modules.im.wechat.write_atomic") as writes:
                    restored._remember_context_token("user-1", "ctx-2")
                    writes.assert_not_called()

                cache_path = Path(tmpdir) / "state" / "wechat_context_tokens.json"
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertEqual(data["tokens"]["user-1"]["context_token"], "ctx-2")
                self.assertEqual(data["tokens"]["user-2"]["context_token"], "ctx-9")

    async def test_a_failed_save_is_retried_rather_than_latched_shut(self):
        """The skip compares against what reached disk, not against intent.

        Comparing against the in-memory map instead would record a write that
        never happened, and every later message carrying that same token would
        then be skipped as redundant — one transient ``ENOSPC`` losing the token
        for good.
        """

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict("os.environ", {"AVIBE_HOME": tmpdir}):
                bot = self._make_bot()
                with patch("modules.im.wechat.write_atomic", side_effect=OSError("no space left on device")):
                    bot._remember_context_token("user-1", "ctx-1")

                bot._remember_context_token("user-1", "ctx-1")

                cache_path = Path(tmpdir) / "state" / "wechat_context_tokens.json"
                data = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertEqual(data["tokens"]["user-1"]["context_token"], "ctx-1")

    async def test_proactive_dm_prepare_refusal_reports_context_without_replaying(self):
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict("os.environ", {"AVIBE_HOME": tmpdir}):
            bot = self._make_bot()
            user = "private-recipient"
            bot._remember_context_token(user, "private-context")
            observed_at = bot._context_token_observed_at[user]
            with (
                patch("modules.im.wechat.time.time", return_value=observed_at + 30 * 3600),
                patch(
                    "modules.im.wechat.wechat_api.send_message",
                    new=AsyncMock(side_effect=[{"ret": -2, "errmsg": "prepare failed"}, {"message_id": "ok"}]),
                ) as send,
                self.assertLogs("modules.im.wechat", level="WARNING") as logs,
            ):
                self.assertIsNone(await bot.send_dm(user, "**私**"))
                send.assert_awaited_once()
                self.assertEqual(bot._get_context_token_for_user(user), "private-context")
                bot._remember_context_token(user, "new-context")
                self.assertEqual(await bot.send_dm(user, "next notification"), "ok")
                self.assertEqual(send.await_args.args[3], "new-context")

        self.assertEqual(len(logs.output), 1)
        record = logs.output[0]
        for expected in ("code=-2", "prepare failed", "context_recorded_age_hours=30.0", "text_bytes=3", "inbound"):
            self.assertIn(expected, record)
        for private in (user, "private-context", "私"):
            self.assertNotIn(private, record)

    async def test_send_dm_reuses_persisted_context_token(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict("os.environ", {"AVIBE_HOME": tmpdir}):
                bot = self._make_bot()
                bot._remember_context_token("user-1", "ctx-persisted")

                restored = self._make_bot()
                with patch("modules.im.wechat.wechat_api.send_message", new=AsyncMock(return_value={})) as mock_send:
                    result = await restored.send_dm("user-1", "hello")

        self.assertIsNotNone(result)
        mock_send.assert_awaited_once()
        self.assertEqual(mock_send.await_args.args[3], "ctx-persisted")  # type: ignore[union-attr]

    async def test_process_inbound_message_does_not_block_commands_behind_running_callback(self):
        bot = self._make_bot()
        bot.check_authorization = lambda **kwargs: AuthResult(allowed=True, is_dm=True)
        bot._process_media_items = AsyncMock(return_value=None)

        callback_started = asyncio.Event()
        release_callback = asyncio.Event()

        async def running_callback(context, _text: str):
            context.resolve_inbound(received=True)
            callback_started.set()
            await release_callback.wait()

        async def dispatch_command(_context, text: str, allow_plain_bind: bool = False) -> bool:
            return text == "/new"

        bot.on_message_callback = running_callback
        bot.dispatch_text_command = AsyncMock(side_effect=dispatch_command)

        normal_msg = {
            "message_id": "mid-1",
            "from_user_id": "user-1",
            "context_token": "ctx-1",
            "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
        }
        command_msg = {
            "message_id": "mid-2",
            "from_user_id": "user-1",
            "context_token": "ctx-1",
            "item_list": [{"type": 1, "text_item": {"text": "/new"}}],
        }

        await asyncio.wait_for(bot._process_inbound_message(normal_msg), timeout=1)
        self.assertTrue(callback_started.is_set())

        second_task = asyncio.create_task(bot._process_inbound_message(command_msg))
        await asyncio.sleep(0)
        self.assertTrue(second_task.done())

        dispatched_texts = [call.args[1] for call in bot.dispatch_text_command.await_args_list]
        self.assertEqual(dispatched_texts, ["hi", "/new"])

        release_callback.set()
        await asyncio.gather(*tuple(bot._message_callback_tasks))

    async def test_process_media_items_falls_back_to_referenced_media(self):
        bot = self._make_bot()
        context = MessageContext(user_id="user-1", channel_id="user-1", files=[])
        msg = {
            "item_list": [
                {
                    "type": 1,
                    "text_item": {"text": "please review"},
                    "ref_msg": {
                        "title": "screenshot",
                        "message_item": {
                            "type": 2,
                            "image_item": {
                                "media": {
                                    "encrypt_query_param": "ref-param",
                                    "aes_key": "ref-key",
                                }
                            },
                        },
                    },
                }
            ]
        }

        await bot._process_media_items(msg, context)

        self.assertIsNotNone(context.files)
        self.assertEqual(len(context.files or []), 1)
        attachment = (context.files or [])[0]
        self.assertEqual(attachment.url, "ref-param")

    async def test_process_inbound_message_sends_denial_for_unauthorized_user(self):
        bot = self._make_bot()
        bot.check_authorization = lambda **kwargs: AuthResult(
            allowed=False,
            denial="unbound_dm",
            is_dm=True,
        )
        bot.dispatch_text_command = AsyncMock(return_value=False)
        bot._process_media_items = AsyncMock(return_value=None)
        bot.send_message = AsyncMock(return_value="wc-1")
        bot.on_message_callback = AsyncMock()

        msg = {
            "message_id": "mid-2",
            "from_user_id": "user-2",
            "context_token": "ctx-2",
            "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
        }

        await bot._process_inbound_message(msg)

        bot.send_message.assert_awaited_once()
        bot.on_message_callback.assert_not_called()

    async def test_download_file_to_path_uses_encrypt_query_param_and_image_aeskey(self):
        bot = self._make_bot()

        file_info = {
            "name": "wechat_image.jpg",
            "url": "encrypted-param",
            "cdn_info": {"encrypt_query_param": "encrypted-param"},
            "wechat_item": {"aeskey": "00112233445566778899aabbccddeeff"},
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            target_path = str(Path(tmpdir) / "wechat-test-image.bin")
            async def download_to_path(_base, _query, _key, target, **_kwargs):
                Path(target).write_bytes(b"img")
                return 3

            with patch(
                "modules.im.wechat._wechat_cdn_mod.download_and_decrypt_to_path",
                new=AsyncMock(side_effect=download_to_path),
            ) as mock_dl:
                result = await bot.download_file_to_path(file_info, target_path)

        self.assertTrue(result.success)
        mock_dl.assert_awaited_once()
        args = mock_dl.await_args.args  # type: ignore[union-attr]
        self.assertEqual(args[0], "https://novac2c.cdn.weixin.qq.com/c2c")
        self.assertEqual(args[1], "encrypted-param")
        self.assertTrue(isinstance(args[2], str) and len(args[2]) > 0)
        self.assertEqual(args[3], Path(target_path))

    async def test_download_file_to_path_uses_voice_media_aes_key(self):
        bot = self._make_bot()

        file_info = {
            "name": "wechat_voice.silk",
            "url": "voice-param",
            "cdn_info": {"encrypt_query_param": "voice-param", "aes_key": "dm9pY2Uta2V5"},
            "wechat_item": {},
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            target_path = str(Path(tmpdir) / "wechat-test-voice.bin")
            async def download_to_path(_base, _query, _key, target, **_kwargs):
                Path(target).write_bytes(b"voice")
                return 5

            with patch(
                "modules.im.wechat._wechat_cdn_mod.download_and_decrypt_to_path",
                new=AsyncMock(side_effect=download_to_path),
            ) as mock_dl:
                result = await bot.download_file_to_path(file_info, target_path)

        self.assertTrue(result.success)
        args = mock_dl.await_args.args  # type: ignore[union-attr]
        self.assertEqual(
            args,
            (
                "https://novac2c.cdn.weixin.qq.com/c2c",
                "voice-param",
                "dm9pY2Uta2V5",
                Path(target_path),
            ),
        )

    async def test_upload_image_from_path_uses_cdn_workflow(self):
        bot = self._make_bot()
        context = MessageContext(user_id="user-1", channel_id="user-1", platform_specific={"context_token": "ctx-1"})

        with tempfile.TemporaryDirectory() as tmpdir:
            image_path = Path(tmpdir) / "photo.png"
            image_path.write_bytes(b"png")
            cdn_meta = {"encrypt_query_param": "p", "aes_key": "k", "file_size": 3, "file_size_ciphertext": 16}
            with patch(
                "modules.im.wechat.wechat_cdn.upload_image_to_cdn", new=AsyncMock(return_value=cdn_meta)
            ) as mock_upload:
                with patch("modules.im.wechat.wechat_api.send_message", new=AsyncMock(return_value={})) as mock_send:
                    result = await bot.upload_image_from_path(context, str(image_path))

        self.assertTrue(result.startswith("wc-img-"))
        mock_upload.assert_awaited_once()
        mock_send.assert_awaited_once()
        sent_items = mock_send.await_args.args[4]  # type: ignore[union-attr]
        self.assertEqual(sent_items[0]["image_item"]["media"]["encrypt_query_param"], "p")
        self.assertEqual(sent_items[0]["image_item"]["media"]["aes_key"], "k")
        self.assertEqual(sent_items[0]["image_item"]["media"]["encrypt_type"], 1)
        self.assertEqual(sent_items[0]["image_item"]["mid_size"], 16)

    async def test_send_message_accepts_empty_success_response(self):
        bot = self._make_bot()
        context = MessageContext(user_id="user-1", channel_id="user-1", platform_specific={"context_token": "ctx-1"})

        with patch("modules.im.wechat.wechat_api.send_message", new=AsyncMock(return_value={})):
            result = await bot.send_message(context, "hello")

        self.assertTrue(result.startswith("wc-"))

    async def test_send_message_marks_session_expired_on_explicit_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict("os.environ", {"AVIBE_HOME": tmpdir}):
                bot = self._make_bot()
                context = MessageContext(
                    user_id="user-1",
                    channel_id="user-1",
                    platform_specific={"context_token": "ctx-1"},
                )
                bot._remember_context_token("user-1", "ctx-1")

                with patch(
                    "modules.im.wechat.wechat_api.send_message",
                    new=AsyncMock(return_value={"errcode": -14, "errmsg": "session timeout"}),
                ):
                    with self.assertRaises(RuntimeError):
                        await bot.send_message(context, "hello")

                cache_path = Path(tmpdir) / "state" / "wechat_context_tokens.json"
                data = json.loads(cache_path.read_text(encoding="utf-8"))

        self.assertTrue(bot._session_expired_logged)
        self.assertEqual(data["tokens"], {})

    async def test_upload_file_from_path_uses_cdn_workflow(self):
        bot = self._make_bot()
        context = MessageContext(user_id="user-1", channel_id="user-1", platform_specific={"context_token": "ctx-1"})

        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "report.pdf"
            file_path.write_bytes(b"pdf")
            cdn_meta = {"encrypt_query_param": "p", "aes_key": "k", "file_size": 3}
            with patch(
                "modules.im.wechat.wechat_cdn.upload_file_to_cdn", new=AsyncMock(return_value=cdn_meta)
            ) as mock_upload:
                with patch("modules.im.wechat.wechat_api.send_message", new=AsyncMock(return_value={})) as mock_send:
                    result = await bot.upload_file_from_path(context, str(file_path), title="report.pdf")

        self.assertTrue(result.startswith("wc-file-"))
        mock_upload.assert_awaited_once()
        mock_send.assert_awaited_once()
        sent_items = mock_send.await_args.args[4]  # type: ignore[union-attr]
        self.assertEqual(sent_items[0]["file_item"]["media"]["encrypt_query_param"], "p")
        self.assertEqual(sent_items[0]["file_item"]["media"]["aes_key"], "k")
        self.assertEqual(sent_items[0]["file_item"]["media"]["encrypt_type"], 1)
        self.assertEqual(sent_items[0]["file_item"]["file_name"], "report.pdf")
        self.assertEqual(sent_items[0]["file_item"]["len"], "3")

    async def test_upload_file_from_path_routes_video_to_native_video_message(self):
        bot = self._make_bot()
        context = MessageContext(user_id="user-1", channel_id="user-1", platform_specific={"context_token": "ctx-1"})

        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "clip.mp4"
            file_path.write_bytes(b"mp4")
            cdn_meta = {"encrypt_query_param": "p", "aes_key": "k", "file_size_ciphertext": 12}
            with patch(
                "modules.im.wechat.wechat_cdn.upload_file_to_cdn", new=AsyncMock(return_value=cdn_meta)
            ) as mock_upload:
                with patch("modules.im.wechat.wechat_api.send_message", new=AsyncMock(return_value={})) as mock_send:
                    result = await bot.upload_file_from_path(context, str(file_path), title="clip.mp4")

        self.assertTrue(result.startswith("wc-video-"))
        sent_items = mock_send.await_args.args[4]  # type: ignore[union-attr]
        self.assertEqual(sent_items[0]["type"], 5)
        self.assertEqual(sent_items[0]["video_item"]["media"]["encrypt_query_param"], "p")
        self.assertEqual(sent_items[0]["video_item"]["video_size"], 12)
        self.assertEqual(mock_upload.await_args.kwargs["media_type"], 2)  # type: ignore[union-attr]

    async def test_upload_image_from_path_preserves_send_rejection(self):
        bot = self._make_bot()
        context = MessageContext(user_id="user-1", channel_id="user-1", platform_specific={"context_token": "ctx-1"})

        with tempfile.TemporaryDirectory() as tmpdir:
            image_path = Path(tmpdir) / "photo.png"
            image_path.write_bytes(b"png")
            cdn_meta = {"encrypt_query_param": "p", "aes_key": "k", "file_size": 3, "file_size_ciphertext": 16}
            with patch("modules.im.wechat.wechat_cdn.upload_image_to_cdn", new=AsyncMock(return_value=cdn_meta)):
                with patch(
                    "modules.im.wechat.wechat_api.send_message",
                    new=AsyncMock(return_value={"ret": 500, "errmsg": "bad media"}),
                ):
                    from modules.im.base import SendRejected

                    with self.assertRaises(SendRejected):
                        await bot.upload_image_from_path(context, str(image_path))

    async def test_shutdown_times_out_without_cancelling_transport_completion(self):
        bot = self._make_bot()
        bot._loop = asyncio.get_running_loop()
        bot._stop_event = asyncio.Event()
        stopped = bot._stopped = Future()  # The transport never acknowledges stop.
        with patch("modules.im.wechat._SHUTDOWN_WAIT_SECONDS", 0.05):
            with self.assertLogs("modules.im.wechat", level="WARNING") as logs:
                await asyncio.wait_for(bot.shutdown(), timeout=1)
        self.assertTrue(bot._stop_event.is_set())
        self.assertIn("transport did not stop", logs.output[0])
        self.assertFalse(stopped.done())
        stopped.set_result(None)  # A late transport exit can still publish completion.

    async def test_shutdown_skips_absent_closed_and_finished_transports(self):
        bot = self._make_bot()
        with patch("modules.im.wechat.asyncio.wrap_future") as wrap:
            await bot.shutdown()  # Never started.
            bot._loop = asyncio.new_event_loop()
            bot._loop.close()
            bot._stop_event = asyncio.Event()
            bot._stopped = Future()
            await bot.shutdown()  # Gone before publishing completion.
            bot._loop = asyncio.get_running_loop()
            bot._stopped.set_result(None)
            await bot.shutdown()  # Finished, loop still alive.
            wrap.assert_not_called()

    async def test_startup_does_not_emit_false_session_warning_or_call_non_ilink_urls(self):
        captured_urls: list[str] = []
        timeouts = []

        class _Response:
            ok = True
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def text(self):
                return '{"ret": 0}'

            async def json(self):
                return {"ret": 0}

        class _Session:
            def __init__(self, *args, **kwargs):
                timeouts.append(kwargs["timeout"].total)

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def post(self, url, *args, **kwargs):
                captured_urls.append(str(url))
                return _Response()

            def get(self, url, *args, **kwargs):
                captured_urls.append(str(url))
                return _Response()

        async def _stop_immediately() -> None:
            assert bot._stop_event is not None
            bot._stop_event.set()

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict("os.environ", {"AVIBE_HOME": tmpdir}):
                bot = self._make_bot()
                with patch("modules.im.wechat_api.aiohttp.ClientSession", side_effect=_Session):
                    with patch("modules.im.wechat.aiohttp.ClientSession", side_effect=_Session):
                        with patch.object(bot, "_poll_loop", new=_stop_immediately):
                            with self.assertLogs("modules.im.wechat", level="INFO") as captured:
                                await bot._run_until_stopped()

        messages = [record.getMessage() for record in captured.records]
        self.assertFalse(
            any("session is not active" in message for message in messages),
            messages,
        )
        self.assertTrue(
            any("session health is reported by the first poll" in message for message in messages),
            messages,
        )
        self.assertEqual([url.rsplit("/", 1)[1] for url in captured_urls], ["notifystart", "notifystop"])
        self.assertEqual(timeouts, [10, 1.5])
        for url in captured_urls:
            self.assertIn("/ilink/bot/", url, url)
            self.assertNotIn("getLoginStatus", url)
            self.assertNotIn("getQRCode", url)
            self.assertNotIn("getconfig", url)

    async def test_send_message_rejects_empty_recipient_without_http(self):
        bot = self._make_bot()
        for recipient in (None, ""):
            context = MessageContext(
                user_id=recipient,  # type: ignore[arg-type]
                channel_id="channel-1",
                platform_specific={"context_token": "ctx-1"},
            )
            with patch(
                "modules.im.wechat.wechat_api.send_message",
                new=AsyncMock(return_value={}),
            ) as mock_send:
                with patch("modules.im.wechat_api.aiohttp.ClientSession") as mock_session:
                    with self.assertRaises(ValueError) as raised:
                        await bot.send_message(context, "hello")
            self.assertIn("empty", str(raised.exception).lower())
            self.assertIn("recipient", str(raised.exception).lower())
            mock_send.assert_not_awaited()
            mock_session.assert_not_called()

    async def test_send_message_with_buttons_rejects_empty_recipient_without_http(self):
        bot = self._make_bot()
        context = MessageContext(
            user_id="",
            channel_id="channel-1",
            platform_specific={"context_token": "ctx-1"},
        )
        keyboard = InlineKeyboard(buttons=[[InlineButton(text="A", callback_data="a")]])
        with patch(
            "modules.im.wechat.wechat_api.send_message",
            new=AsyncMock(return_value={}),
        ) as mock_send:
            with self.assertRaises(ValueError) as raised:
                await bot.send_message_with_buttons(context, "hello", keyboard)
        self.assertIn("empty recipient", str(raised.exception).lower())
        mock_send.assert_not_awaited()

    async def test_send_message_passes_valid_recipient_through_as_to_user_id(self):
        bot = self._make_bot()
        recipient = "o9cq800wPaRTvvjcyu2rceLrVCpg@im.wechat"
        context = MessageContext(
            user_id=recipient,
            channel_id=recipient,
            platform_specific={"context_token": "ctx-1"},
        )
        with patch(
            "modules.im.wechat.wechat_api.send_message",
            new=AsyncMock(return_value={}),
        ) as mock_send:
            result = await bot.send_message(context, "hello")

        self.assertTrue(result.startswith("wc-"))
        mock_send.assert_awaited_once()
        self.assertEqual(mock_send.await_args.args[2], recipient)  # type: ignore[union-attr]

    async def test_file_and_typing_paths_reject_empty_recipient_without_http(self):
        bot = self._make_bot()
        context = MessageContext(
            user_id="",
            channel_id="channel-1",
            platform_specific={"context_token": "ctx-1"},
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = str(Path(tmpdir) / "note.txt")
            Path(file_path).write_text("x", encoding="utf-8")
            with patch("modules.im.wechat.wechat_api.send_message", new=AsyncMock()) as mock_send:
                with patch("modules.im.wechat.wechat_cdn.upload_file_to_cdn", new=AsyncMock()) as mock_file:
                    with patch("modules.im.wechat.wechat_cdn.upload_image_to_cdn", new=AsyncMock()) as mock_image:
                        with patch("modules.im.wechat.wechat_api.get_config", new=AsyncMock()) as mock_config:
                            with patch("modules.im.wechat.wechat_api.send_typing", new=AsyncMock()) as mock_typing:
                                for action in (
                                    lambda: bot.send_typing_indicator(context),
                                    lambda: bot.clear_typing_indicator(context),
                                    lambda: bot.upload_file_from_path(context, file_path),
                                    lambda: bot.upload_image_from_path(context, file_path),
                                    lambda: bot.upload_video_from_path(context, file_path),
                                ):
                                    with self.assertRaises(ValueError) as raised:
                                        await action()
                                    self.assertIn("empty recipient", str(raised.exception).lower())

        mock_send.assert_not_awaited()
        mock_file.assert_not_awaited()
        mock_image.assert_not_awaited()
        mock_config.assert_not_awaited()
        mock_typing.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
