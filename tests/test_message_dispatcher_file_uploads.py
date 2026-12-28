import asyncio
import logging
import threading
import sys
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.message_dispatcher import ConsolidatedMessageDispatcher
from core.reply_enhancer import FileLink, process_reply
from modules.im import MessageContext
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import media_objects


class _StubController:
    def __init__(self, *, platform="slack", language="en", public_url=""):
        self.config = SimpleNamespace(
            platform=platform,
            language=language,
            remote_access=SimpleNamespace(
                vibe_cloud=SimpleNamespace(
                    enabled=bool(public_url),
                    public_url=public_url,
                )
            ),
        )


class _StubIMClient:
    def __init__(self):
        self.file_uploads = []
        self.image_uploads = []
        self.video_uploads = []

    async def upload_file_from_path(self, context, file_path, title=None):
        self.file_uploads.append((context.channel_id, file_path, title))

    async def upload_image_from_path(self, context, file_path, title=None):
        self.image_uploads.append((context.channel_id, file_path, title))

    async def upload_video_from_path(self, context, file_path, title=None):
        self.video_uploads.append((context.channel_id, file_path, title))


class _FailingWechatIMClient(_StubIMClient):
    def __init__(self):
        super().__init__()
        self.sent_messages = []

    async def upload_file_from_path(self, context, file_path, title=None):
        self.file_uploads.append((context.channel_id, file_path, title))
        return ""

    async def send_message(self, context, text, parse_mode=None, reply_to=None):
        self.sent_messages.append((context.channel_id, text, parse_mode))
        return "notice-1"


class _SuccessfulWechatIMClient(_FailingWechatIMClient):
    async def upload_file_from_path(self, context, file_path, title=None):
        self.file_uploads.append((context.channel_id, file_path, title))
        return "wc-file-1"


class _NoUploadIMClient:
    """Matches BaseIMClient's default when a transport implements no uploads."""

    def __init__(self):
        self.file_upload_calls = 0

    async def upload_file_from_path(self, context, file_path, title=None):
        self.file_upload_calls += 1
        raise NotImplementedError

    async def upload_image_from_path(self, context, file_path, title=None):
        return await self.upload_file_from_path(context, file_path, title=title)


class _FailingImageUploadIMClient(_StubIMClient):
    async def upload_image_from_path(self, context, file_path, title=None):
        self.image_uploads.append((context.channel_id, file_path, title))
        raise RuntimeError("image endpoint timeout")


class MessageDispatcherFileUploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_silent_link_does_not_pin_the_loop_or_another_upload(self):
        """A file:// path can park even at stat, before an adapter gets the file."""
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        import os

        dispatcher = ConsolidatedMessageDispatcher(_StubController())
        client = _StubIMClient()
        context = MessageContext(user_id='U', channel_id='C1')
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        entered, release = asyncio.Event(), threading.Event()
        loop_thread = threading.current_thread()
        calls = []
        with tempfile.TemporaryDirectory() as tmpdir:
            slow, fast = (Path(tmpdir) / part / 'report.txt' for part in ('slow', 'fast'))
            for file in (slow, fast):
                file.parent.mkdir()
                file.write_text('hello')
            real = os.stat

            def parked(path, *args, **kwargs):
                if str(path) == str(slow):
                    calls.append(threading.current_thread())
                    loop.call_soon_threadsafe(entered.set)
                    if calls[-1] is not loop_thread:
                        release.wait(8)
                return real(path, *args, **kwargs)

            def send(file):
                return dispatcher._upload_file_links(client, context, process_reply(f'[report]({file.as_uri()})').files)

            with patch.object(os, 'stat', parked):
                pending = [asyncio.create_task(send(slow)) for _ in range(20)]
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    self.assertNotIn(loop_thread, calls)
                    await asyncio.wait_for(asyncio.gather(send(fast), asyncio.to_thread(lambda: None)), 2)
                    await asyncio.wait_for(asyncio.gather(*pending), 5)
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(client.file_uploads, [('C1', str(fast.resolve()), 'report.txt')])
                finally:
                    release.set()
                    await asyncio.gather(*pending, return_exceptions=True)

    async def test_angle_wrapped_file_link_is_extracted_and_uploaded(self):
        dispatcher = ConsolidatedMessageDispatcher(_StubController())
        im_client = _StubIMClient()
        context = MessageContext(user_id="U1", channel_id="C1")

        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "报告 (最终).md"
            file_path.write_text("report", encoding="utf-8")
            enhanced = process_reply(f"[下载报告](<file://{file_path}>)")

            self.assertEqual(enhanced.text, "下载报告")
            await dispatcher._upload_file_links(im_client, context, enhanced.files)

        self.assertEqual(
            im_client.file_uploads,
            [("C1", str(file_path.resolve()), "下载报告.md")],
        )
        self.assertEqual(im_client.image_uploads, [])

    async def test_angle_image_link_with_title_is_uploaded_as_image(self):
        dispatcher = ConsolidatedMessageDispatcher(_StubController())
        im_client = _StubIMClient()
        context = MessageContext(user_id="U1", channel_id="C1")

        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "preview & (final).png"
            file_path.write_bytes(b"png")
            escaped_path = (
                str(file_path)
                .replace("&", "&amp;")
                .replace("(", r"\(")
                .replace(")", r"\)")
            )
            enhanced = process_reply(
                f'![preview](<f&#105;le://{escaped_path}> "download") '
                "and [draft](<file:relative.png>)"
            )

            self.assertEqual(enhanced.text, "preview and [draft](<file:relative.png>)")
            self.assertEqual(len(enhanced.files), 1)
            await dispatcher._upload_file_links(im_client, context, enhanced.files)

        self.assertEqual(
            im_client.image_uploads,
            [("C1", str(file_path.resolve()), "preview.png")],
        )

    async def test_legacy_bare_space_image_ignores_malformed_authority(self):
        dispatcher = ConsolidatedMessageDispatcher(_StubController())
        im_client = _StubIMClient()
        context = MessageContext(user_id="U1", channel_id="C1")

        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "preview image.png"
            file_path.write_bytes(b"png")
            malformed = "[bad](<file://[bad/path>)"
            enhanced = process_reply(
                f"![preview](file://{file_path}) and {malformed}"
            )

            self.assertEqual(enhanced.text, f"preview and {malformed}")
            self.assertEqual(len(enhanced.files), 1)
            await dispatcher._upload_file_links(
                im_client,
                context,
                enhanced.files,
            )

        self.assertEqual(
            im_client.image_uploads,
            [("C1", str(file_path.resolve()), "preview.png")],
        )
        self.assertEqual(im_client.file_uploads, [])

    async def test_legacy_bare_space_image_after_malformed_prefix_is_uploaded(self):
        dispatcher = ConsolidatedMessageDispatcher(_StubController())
        im_client = _StubIMClient()
        context = MessageContext(user_id="U1", channel_id="C1")

        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "preview image.png"
            file_path.write_bytes(b"png")
            prefix = "[bad](file:///tmp/My Report "
            enhanced = process_reply(
                f"{prefix}![preview](file://{file_path})"
            )

            self.assertEqual(enhanced.text, f"{prefix}preview")
            self.assertEqual(len(enhanced.files), 1)
            await dispatcher._upload_file_links(
                im_client,
                context,
                enhanced.files,
            )

        self.assertEqual(
            im_client.image_uploads,
            [("C1", str(file_path.resolve()), "preview.png")],
        )
        self.assertEqual(im_client.file_uploads, [])

    async def test_upload_file_link_allows_path_outside_cwd(self):
        dispatcher = ConsolidatedMessageDispatcher(_StubController())
        im_client = _StubIMClient()
        context = MessageContext(user_id="U1", channel_id="C1")

        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "report.txt"
            file_path.write_text("hello", encoding="utf-8")
            resolved_path = str(file_path.resolve())

            await dispatcher._upload_file_links(
                im_client,
                context,
                [FileLink(label="report", path=str(file_path))],
            )

        self.assertEqual(im_client.file_uploads, [("C1", resolved_path, "report.txt")])
        self.assertEqual(im_client.image_uploads, [])

    async def test_upload_image_link_allows_path_outside_cwd(self):
        dispatcher = ConsolidatedMessageDispatcher(_StubController())
        im_client = _StubIMClient()
        context = MessageContext(user_id="U1", channel_id="C1")

        with tempfile.TemporaryDirectory() as tmpdir:
            image_path = Path(tmpdir) / "screenshot.png"
            image_path.write_bytes(b"png")
            resolved_path = str(image_path.resolve())

            await dispatcher._upload_file_links(
                im_client,
                context,
                [FileLink(label="preview", path=str(image_path), is_image=True)],
            )

        self.assertEqual(im_client.file_uploads, [])
        self.assertEqual(im_client.image_uploads, [("C1", resolved_path, "preview.png")])
        self.assertEqual(im_client.video_uploads, [])

    async def test_final_reply_applies_the_bot_reply_admission(self):
        """MESSAGE-DELIVERY-348: the final reply refuses what a Bot's reply tool refuses."""
        import os
        from unittest.mock import patch

        im_client = _StubIMClient()
        context = MessageContext(user_id="U1", channel_id="C1")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            controller = _StubController()
            from config.v2_compat import to_app_config
            from config.v2_config import V2Config

            config = V2Config.default()
            config.runtime.attachment_max_bytes = 10
            controller.config = to_app_config(config)
            dispatcher = ConsolidatedMessageDispatcher(controller)
            for relative, data in (("avibe/state/settings.json", b"{}"), ("work/machine.key", b"k"),
                                   ("work/big.bin", b"x" * 11), ("work/report.txt", b"hello")):
                (root / relative).parent.mkdir(parents=True, exist_ok=True)
                (root / relative).write_bytes(data)
            (root / "work" / "notes.txt").symlink_to(root / "avibe" / "state" / "settings.json")
            links = [FileLink(label="", path=str(root / name)) for name in (
                "avibe/state/settings.json", "work/machine.key", "work/big.bin", "work/notes.txt", "work",
                "work/report.txt",
            )]
            with patch.dict(os.environ, {"AVIBE_HOME": str(root / "avibe")}):
                await dispatcher._upload_file_links(im_client, context, links)
            resolved = str((root / "work" / "report.txt").resolve())

        self.assertEqual(im_client.file_uploads, [("C1", resolved, "report.txt")])

    async def test_upload_video_link_uses_video_channel_even_for_image_syntax(self):
        dispatcher = ConsolidatedMessageDispatcher(_StubController())
        im_client = _StubIMClient()
        context = MessageContext(user_id="U1", channel_id="C1")

        with tempfile.TemporaryDirectory() as tmpdir:
            video_path = Path(tmpdir) / "clip.mp4"
            video_path.write_bytes(b"mp4")
            resolved_path = str(video_path.resolve())

            await dispatcher._upload_file_links(
                im_client,
                context,
                [FileLink(label="preview", path=str(video_path), is_image=True)],
            )

        self.assertEqual(im_client.file_uploads, [])
        self.assertEqual(im_client.image_uploads, [])
        self.assertEqual(im_client.video_uploads, [("C1", resolved_path, "preview.mp4")])

    async def test_wechat_failed_file_upload_sends_public_download_link(self):
        ensure_sqlite_state()
        dispatcher = ConsolidatedMessageDispatcher(
            _StubController(platform="wechat", language="en", public_url="https://alex.avibe.bot")
        )
        im_client = _FailingWechatIMClient()
        context = MessageContext(
            user_id="wx-user",
            channel_id="wx-user",
            platform="wechat",
            platform_specific={"agent_session_id": "ses_1"},
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "report.xlsx"
            file_path.write_bytes(b"xlsx")
            resolved_path = str(file_path.resolve())

            await dispatcher._upload_file_links(
                im_client,
                context,
                [FileLink(label="report", path=str(file_path))],
            )

        self.assertEqual(im_client.file_uploads, [("wx-user", resolved_path, "report.xlsx")])
        self.assertEqual(len(im_client.sent_messages), 1)
        _, notice, parse_mode = im_client.sent_messages[0]
        self.assertEqual(parse_mode, "plain")
        self.assertIn("could not deliver report.xlsx as a WeChat file", notice)
        self.assertIn("after signing in if prompted", notice)
        self.assertIn("https://alex.avibe.bot/api/media/", notice)
        self.assertIn("?download=1", notice)

        engine = create_sqlite_engine()
        with engine.connect() as conn:
            rows = conn.execute(media_objects.select()).mappings().all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["local_path"], resolved_path)
        self.assertEqual(rows[0]["file_name"], "report.xlsx")

    async def test_wechat_silent_folder_gives_one_notice_without_retry_or_public_link(self):
        from unittest.mock import AsyncMock, patch
        from core.folder_health import FolderTimeout

        dispatcher = ConsolidatedMessageDispatcher(_StubController(platform='wechat', language='en'))
        context = MessageContext(user_id='wx-user', channel_id='wx-user', platform='wechat')
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'report.png'
            path.touch()
            links = process_reply(f'![report.png]({path.as_uri()})').files
            for at_check in [True, False]:
                client = _FailingWechatIMClient()
                timeout = FolderTimeout(root, started=True)
                client.upload_image_from_path = AsyncMock(side_effect=timeout)
                with patch.object(dispatcher, '_register_public_file_download_url') as register:
                    if at_check:
                        with patch('core.folder_health.read_folder', side_effect=timeout):
                            await dispatcher._upload_file_links(client, context, links)
                    else:
                        await dispatcher._upload_file_links(client, context, links)
                    register.assert_not_called()
                self.assertEqual(client.upload_image_from_path.await_count, int(not at_check))
                self.assertEqual(client.file_uploads, [])
                self.assertEqual(len(client.sent_messages), 1)
                self.assertIn('could not deliver report.png', client.sent_messages[0][1])
                self.assertNotIn('/api/media/', client.sent_messages[0][1])

    async def test_wechat_successful_file_upload_does_not_send_failure_notice(self):
        ensure_sqlite_state()
        dispatcher = ConsolidatedMessageDispatcher(
            _StubController(platform="wechat", language="en", public_url="https://alex.avibe.bot")
        )
        im_client = _SuccessfulWechatIMClient()
        context = MessageContext(user_id="wx-user", channel_id="wx-user", platform="wechat")

        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "report.xlsx"
            file_path.write_bytes(b"xlsx")
            resolved_path = str(file_path.resolve())

            await dispatcher._upload_file_links(
                im_client,
                context,
                [FileLink(label="report", path=str(file_path))],
            )

        self.assertEqual(im_client.file_uploads, [("wx-user", resolved_path, "report.xlsx")])
        self.assertEqual(im_client.sent_messages, [])

        engine = create_sqlite_engine()
        with engine.connect() as conn:
            rows = conn.execute(media_objects.select()).mappings().all()
        self.assertEqual(rows, [])

    async def test_wechat_failed_file_upload_without_public_url_sends_clear_notice(self):
        dispatcher = ConsolidatedMessageDispatcher(_StubController(platform="wechat", language="en"))
        im_client = _FailingWechatIMClient()
        context = MessageContext(user_id="wx-user", channel_id="wx-user", platform="wechat")

        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = Path(tmpdir) / "report.xlsx"
            file_path.write_bytes(b"xlsx")

            await dispatcher._upload_file_links(
                im_client,
                context,
                [FileLink(label="report", path=str(file_path))],
            )

        self.assertEqual(len(im_client.sent_messages), 1)
        notice = im_client.sent_messages[0][1]
        self.assertIn("could not deliver report.xlsx as a WeChat file", notice)
        self.assertNotIn("/api/media/", notice)

    async def test_image_upload_not_implemented_logs_single_debug_without_warning(self):
        dispatcher = ConsolidatedMessageDispatcher(_StubController(platform="avibe"))
        im_client = _NoUploadIMClient()
        context = MessageContext(user_id="U1", channel_id="C1", platform="avibe")

        with tempfile.TemporaryDirectory() as tmpdir:
            image_path = Path(tmpdir) / "screenshot.png"
            image_path.write_bytes(b"png")

            with self.assertLogs("core.message_dispatcher", level="DEBUG") as logs:
                await dispatcher._upload_file_links(
                    im_client,
                    context,
                    [FileLink(label="preview", path=str(image_path), is_image=True)],
                )

        warnings = [record for record in logs.records if record.levelno >= logging.WARNING]
        debugs = [
            record
            for record in logs.records
            if record.levelno == logging.DEBUG
            and "does not implement file uploads" in record.getMessage()
        ]
        self.assertEqual(warnings, [])
        self.assertEqual(len(debugs), 1)
        self.assertEqual(im_client.file_upload_calls, 1)

    async def test_image_upload_real_error_warns_and_falls_back_to_file_upload(self):
        dispatcher = ConsolidatedMessageDispatcher(_StubController())
        im_client = _FailingImageUploadIMClient()
        context = MessageContext(user_id="U1", channel_id="C1")

        with tempfile.TemporaryDirectory() as tmpdir:
            image_path = Path(tmpdir) / "screenshot.png"
            image_path.write_bytes(b"png")
            resolved_path = str(image_path.resolve())

            with self.assertLogs("core.reply_attachments", level="WARNING") as logs:
                await dispatcher._upload_file_links(
                    im_client,
                    context,
                    [FileLink(label="preview", path=str(image_path), is_image=True)],
                )

        self.assertEqual(len(logs.records), 1)
        self.assertIn("Image upload failed", logs.records[0].getMessage())
        self.assertIn("image endpoint timeout", logs.records[0].getMessage())
        self.assertEqual(im_client.image_uploads, [("C1", resolved_path, "preview.png")])
        self.assertEqual(im_client.file_uploads, [("C1", resolved_path, "preview.png")])


if __name__ == "__main__":
    unittest.main()
