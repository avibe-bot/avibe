import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from config.v2_config import AudioAsrConfig, LarkConfig
from core.audio_asr import AudioAsrService
from core.auth import AuthResult
from modules.im.base import FileDownloadResult

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


from modules.im.feishu import FeishuBot


class FeishuPostMessageTests(unittest.IsolatedAsyncioTestCase):
    def _make_bot(self) -> FeishuBot:
        return FeishuBot(LarkConfig(app_id="app-id", app_secret="app-secret"))

    def test_extract_post_text_handles_language_wrapped_content(self):
        bot = self._make_bot()
        text = bot._extract_post_text(
            {
                "zh_cn": {
                    "title": "日报",
                    "content": [
                        [{"tag": "text", "text": "hello"}],
                        [{"tag": "img", "image_key": "img_123"}],
                    ],
                }
            }
        )

        self.assertEqual(text, "日报\nhello\n[image]")

    def test_extract_post_images_handles_language_wrapped_content(self):
        bot = self._make_bot()
        attachments = bot._extract_post_images(
            "om_123",
            {
                "zh_cn": {
                    "content": [
                        [{"tag": "img", "image_key": "img_123"}],
                        [{"tag": "text", "text": "hello"}],
                    ]
                }
            },
        )

        self.assertIsNotNone(attachments)
        assert attachments is not None
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0].name, "img_123.image")
        self.assertEqual(
            attachments[0].url,
            "https://open.feishu.cn/open-apis/im/v1/messages/om_123/resources/img_123?type=image",
        )

    async def test_async_handle_message_keeps_text_and_images_for_wrapped_post(self):
        bot = self._make_bot()
        bot.check_authorization = lambda **kwargs: AuthResult(allowed=True, is_dm=True)
        bot.dispatch_text_command = AsyncMock(return_value=False)
        bot.on_message_callback = AsyncMock()

        event_data = {
            "sender": {
                "sender_type": "user",
                "sender_id": {"open_id": "ou_user"},
            },
            "message": {
                "chat_id": "oc_chat",
                "chat_type": "p2p",
                "message_id": "om_123",
                "message_type": "post",
                "content": json.dumps(
                    {
                        "zh_cn": {
                            "title": "日报",
                            "content": [
                                [{"tag": "text", "text": "hello"}],
                                [{"tag": "img", "image_key": "img_123"}],
                            ],
                        }
                    }
                ),
            },
        }

        await bot._async_handle_message(event_data)

        bot.on_message_callback.assert_awaited_once()
        args = bot.on_message_callback.await_args.args
        context, text = args
        self.assertEqual(text, "日报\nhello\n[image]")
        self.assertFalse(context.is_original_human_text)
        self.assertIsNotNone(context.files)
        assert context.files is not None
        self.assertEqual(len(context.files), 1)
        self.assertEqual(context.files[0].name, "img_123.image")
        self.assertIs(context.is_original_human_attachment, False)

    async def test_native_file_message_publishes_lark_attachment_fact(self):
        bot = self._make_bot()
        bot.check_authorization = lambda **kwargs: AuthResult(allowed=True, is_dm=True)
        bot.dispatch_text_command = AsyncMock(return_value=False)
        bot.on_message_callback = AsyncMock()
        event_data = {
            "sender": {
                "sender_type": "user",
                "sender_id": {"open_id": "ou_user"},
            },
            "message": {
                "chat_id": "oc_chat",
                "chat_type": "p2p",
                "message_id": "om_file",
                "message_type": "file",
                "content": json.dumps(
                    {"file_key": "file-key", "file_name": "report.pdf"}
                ),
            },
        }

        await bot._async_handle_message(event_data)

        bot.on_message_callback.assert_awaited_once()
        context = bot.on_message_callback.await_args.args[0]
        self.assertEqual(context.platform, "lark")
        self.assertIs(context.is_original_human_attachment, True)

    async def test_active_thread_requires_fresh_mention_when_require_mention_enabled(self):
        bot = FeishuBot(LarkConfig(app_id="app-id", app_secret="app-secret", require_mention=True))
        bot._bot_open_id = "ou_bot"
        bot.check_authorization = lambda **kwargs: AuthResult(allowed=True, is_dm=False)
        bot.dispatch_text_command = AsyncMock(return_value=False)
        bot.on_message_callback = AsyncMock()

        class _Sessions:
            def is_thread_active(self, _user_id, _chat_id, _root_id):
                return True

            def is_thread_active_for_user(self, _user_id, _chat_id, _root_id):
                return False

        class _SettingsManager:
            sessions = _Sessions()

            def get_require_mention(self, _chat_id, global_default=False):
                return global_default

        bot.set_settings_manager(_SettingsManager())

        await bot._async_handle_message(
            {
                "sender": {
                    "sender_type": "user",
                    "sender_id": {"open_id": "ou_user"},
                },
                "message": {
                    "chat_id": "oc_chat",
                    "chat_type": "group",
                    "message_id": "om_child",
                    "root_id": "om_root",
                    "message_type": "text",
                    "content": json.dumps({"text": "@colleague take a look"}),
                    "mentions": [{"key": "@colleague", "id": {"open_id": "ou_colleague"}}],
                },
            }
        )

        bot.on_message_callback.assert_not_awaited()

    async def test_scheduled_active_thread_still_bypasses_mention_requirement(self):
        bot = FeishuBot(LarkConfig(app_id="app-id", app_secret="app-secret", require_mention=True))
        bot._bot_open_id = "ou_bot"
        bot.check_authorization = lambda **kwargs: AuthResult(allowed=True, is_dm=False)
        bot.dispatch_text_command = AsyncMock(return_value=False)
        bot.on_message_callback = AsyncMock()

        class _Sessions:
            def is_thread_active(self, _user_id, _chat_id, _root_id):
                return True

            def is_thread_active_for_user(self, user_id, chat_id, root_id):
                return user_id == "scheduled" and chat_id == "oc_chat" and root_id == "om_root"

        class _SettingsManager:
            sessions = _Sessions()

            def get_require_mention(self, _chat_id, global_default=False):
                return global_default

        bot.set_settings_manager(_SettingsManager())

        await bot._async_handle_message(
            {
                "sender": {
                    "sender_type": "user",
                    "sender_id": {"open_id": "ou_user"},
                },
                "message": {
                    "chat_id": "oc_chat",
                    "chat_type": "group",
                    "message_id": "om_child",
                    "root_id": "om_root",
                    "message_type": "text",
                    "content": json.dumps({"text": "scheduled follow-up context"}),
                    "mentions": [],
                },
            }
        )

        bot.on_message_callback.assert_awaited_once()
        self.assertEqual(bot.on_message_callback.await_args.args[1], "scheduled follow-up context")


class FeishuCardLayoutTests(unittest.TestCase):
    def _make_bot(self) -> FeishuBot:
        return FeishuBot(LarkConfig(app_id="app-id", app_secret="app-secret"))

    def test_multi_button_row_uses_flow_column_set(self):
        bot = self._make_bot()
        card = json.loads(
            bot._build_card_json(
                "pick one",
                [
                    [
                        {"text": "A", "callback_data": "quick_reply:A"},
                        {"text": "B", "callback_data": "quick_reply:B"},
                    ]
                ],
            )
        )

        column_set = card["body"]["elements"][1]
        self.assertEqual(column_set["tag"], "column_set")
        # ``flow`` lets a full row wrap to the next line on narrow screens, and
        # ``auto`` widths size each column to its button so wrapping works.
        self.assertEqual(column_set["flex_mode"], "flow")
        self.assertEqual([c["width"] for c in column_set["columns"]], ["auto", "auto"])
        self.assertNotIn("weight", column_set["columns"][0])

    def test_single_button_row_fills_width(self):
        bot = self._make_bot()
        card = json.loads(
            bot._build_card_json(
                "confirm",
                [[{"text": "OK", "callback_data": "quick_reply:OK"}]],
            )
        )

        button = card["body"]["elements"][1]
        self.assertEqual(button["tag"], "button")
        self.assertEqual(button["width"], "fill")

    def test_chunked_remainder_single_button_stays_in_flow_column_set(self):
        # 4 buttons chunk to rows of [3, 1]; the trailing lone button must render
        # as a flow column_set (auto width, left-aligned), not a full-width
        # ``fill`` button that would clash with the row of three above it.
        bot = self._make_bot()
        card = json.loads(
            bot._build_card_json(
                "pick",
                [
                    [
                        {"text": "A", "callback_data": "quick_reply:A"},
                        {"text": "B", "callback_data": "quick_reply:B"},
                        {"text": "C", "callback_data": "quick_reply:C"},
                    ],
                    [{"text": "D", "callback_data": "quick_reply:D"}],
                ],
            )
        )

        rows = card["body"]["elements"][1:]
        self.assertEqual([e["tag"] for e in rows], ["column_set", "column_set"])
        self.assertEqual(len(rows[1]["columns"]), 1)
        self.assertEqual(rows[1]["columns"][0]["width"], "auto")
        self.assertEqual(rows[1]["flex_mode"], "flow")


class FeishuAudioMessageTests(unittest.IsolatedAsyncioTestCase):
    def _make_bot(self, **config_kwargs) -> FeishuBot:
        bot = FeishuBot(LarkConfig(app_id="app-id", app_secret="app-secret", **config_kwargs))
        bot._bot_open_id = "ou_bot"
        bot.check_authorization = lambda **kwargs: AuthResult(allowed=True, is_dm=kwargs.get("is_dm", False))
        bot.dispatch_text_command = AsyncMock(return_value=False)
        bot.on_message_callback = AsyncMock()
        return bot

    @staticmethod
    def _audio_event(
        *,
        chat_type: str = "p2p",
        message_id: str = "om_audio_1",
        file_key: str = "file_v3_voice",
        duration: int = 2000,
        mentions: list | None = None,
    ) -> dict:
        message = {
            "chat_id": "oc_chat",
            "chat_type": chat_type,
            "message_id": message_id,
            "message_type": "audio",
            "content": json.dumps({"file_key": file_key, "duration": duration}),
        }
        if mentions is not None:
            message["mentions"] = mentions
        return {
            "sender": {
                "sender_type": "user",
                "sender_id": {"open_id": "ou_user"},
            },
            "message": message,
        }

    def test_extract_audio_attachment_uses_file_resource_url_and_asr_compatible_metadata(self):
        bot = self._make_bot(domain="lark")
        attachments = bot._extract_file_attachments(
            "om_audio_url",
            {"file_key": "file_v3_voice", "duration": 2000},
            "audio",
        )

        self.assertIsNotNone(attachments)
        assert attachments is not None
        self.assertEqual(len(attachments), 1)
        attachment = attachments[0]
        self.assertEqual(attachment.name, "file_v3_voice.opus")
        self.assertEqual(attachment.mimetype, "audio/opus")
        self.assertEqual(
            attachment.url,
            "https://open.larksuite.com/open-apis/im/v1/messages/om_audio_url/resources/file_v3_voice?type=file",
        )
        asr = AudioAsrService(SimpleNamespace(audio_asr=AudioAsrConfig()))
        self.assertTrue(asr.is_audio_attachment(attachment))

    async def test_direct_chat_audio_message_is_delivered_with_attachment(self):
        bot = self._make_bot()

        await bot._async_handle_message(self._audio_event(chat_type="p2p", message_id="om_audio_dm"))

        bot.on_message_callback.assert_awaited_once()
        context, text = bot.on_message_callback.await_args.args
        self.assertEqual(text, "")
        self.assertIsNotNone(context.files)
        assert context.files is not None
        self.assertEqual(len(context.files), 1)
        self.assertEqual(context.files[0].name, "file_v3_voice.opus")
        self.assertEqual(context.files[0].mimetype, "audio/opus")
        self.assertEqual(
            context.files[0].url,
            "https://open.feishu.cn/open-apis/im/v1/messages/om_audio_dm/resources/file_v3_voice?type=file",
        )

    async def test_group_audio_message_without_bot_mention_is_ignored_when_mention_required(self):
        bot = self._make_bot(require_mention=True)

        await bot._async_handle_message(
            self._audio_event(
                chat_type="group",
                message_id="om_audio_group_no_mention",
                mentions=[],
            )
        )

        bot.on_message_callback.assert_not_awaited()

    async def test_group_audio_message_with_bot_mention_is_delivered(self):
        bot = self._make_bot(require_mention=True)

        await bot._async_handle_message(
            self._audio_event(
                chat_type="group",
                message_id="om_audio_group_mention",
                mentions=[{"key": "@_user_1", "id": {"open_id": "ou_bot"}}],
            )
        )

        bot.on_message_callback.assert_awaited_once()
        context, text = bot.on_message_callback.await_args.args
        self.assertEqual(text, "")
        self.assertIsNotNone(context.files)
        assert context.files is not None
        self.assertEqual(len(context.files), 1)
        self.assertEqual(
            context.files[0].url,
            "https://open.feishu.cn/open-apis/im/v1/messages/om_audio_group_mention/resources/file_v3_voice?type=file",
        )

    async def test_audio_message_reaches_agent_when_asr_is_disabled(self):
        from tests.test_message_handler_typing import MessageHandler, _StubController

        bot = self._make_bot()
        await bot._async_handle_message(self._audio_event(chat_type="p2p", message_id="om_audio_asr_off"))
        bot.on_message_callback.assert_awaited_once()
        context, text = bot.on_message_callback.await_args.args

        downloaded_urls: list[str | None] = []

        class _DownloadingFeishuIMClient:
            def __init__(self):
                self.sent_messages: list[str] = []
                self.formatter = SimpleNamespace(format_error=lambda msg: msg)

            def should_use_thread_for_reply(self):
                return False

            async def prepare_turn_context(self, ctx, source):
                return ctx

            async def get_user_info(self, user_id):
                return {"display_name": user_id}

            async def download_file_to_path(self, file_info, target_path):
                downloaded_urls.append(file_info.get("url"))
                # Ogg-encapsulated Opus signature (OggS) as sent by Feishu voice messages.
                Path(target_path).write_bytes(b"OggS\x00\x02" + b"\x00" * 32)
                return FileDownloadResult(True)

            async def send_message(self, ctx, msg, parse_mode=None, reply_to=None):
                self.sent_messages.append(msg)
                return "msg-1"

        controller = _StubController(platform="lark", ack_mode="message", typing_result=True)
        controller.config.audio_asr = AudioAsrConfig(enabled=False)
        controller.config.language = "en"
        controller._get_lang = lambda: controller.config.language
        controller.im_client = _DownloadingFeishuIMClient()
        controller.audio_asr_service = AudioAsrService(controller.config)

        handler = MessageHandler(controller)

        class _SessionHandler:
            @staticmethod
            def get_session_info(ctx, source="human"):
                return ("base", "/tmp", "base:/tmp")

            @staticmethod
            def should_allocate_scheduled_anchor(ctx, source="human"):
                return False

        handler.set_session_handler(_SessionHandler())

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("config.paths.get_attachments_dir", return_value=Path(tmpdir).resolve()):
                await handler.handle_user_message(context, text)

        self.assertEqual(
            downloaded_urls,
            ["https://open.feishu.cn/open-apis/im/v1/messages/om_audio_asr_off/resources/file_v3_voice?type=file"],
        )
        self.assertEqual(len(controller.agent_service.requests), 1)
        request = controller.agent_service.requests[0][1]
        self.assertEqual(request.message, "")
        self.assertEqual(len(request.files), 1)
        self.assertEqual(request.files[0].name, "file_v3_voice.ogg")
        self.assertEqual(request.files[0].mimetype, "audio/ogg")
        self.assertTrue(controller.audio_asr_service.is_audio_attachment(request.files[0]))
        self.assertFalse(any("Voice transcript" in msg for msg in controller.im_client.sent_messages))


if __name__ == "__main__":
    unittest.main()
