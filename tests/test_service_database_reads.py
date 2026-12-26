"""No existing-file read or deferred handoff may touch an instance DB through an alias."""
from contextlib import nullcontext
import hashlib
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core import audio_asr, show_pages
from core.inbound_attachment_lease import LeasedAttachmentRecord, open_leased_attachment_record
from core.live_database_files import LiveDatabaseRead
from modules.agents.vibey import media
from modules.im import discord, feishu, slack, telegram_api, wechat_cdn
from modules.im.base import FileAttachment, MessageContext
from tests.test_file_browser_database_reads import forbid_open
from vibe import api, ui_server


@pytest.fixture(params=['', '-wal', '-shm', '-journal'])
def protected(request, tmp_path, monkeypatch):
    home = tmp_path / 'home'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    (home / 'state').mkdir(parents=True)
    db = home / 'state' / ('vibe.sqlite' + request.param)
    db.write_bytes(b'opaque fixture')  # No SQLite connection or real instance.
    identity = db.stat()
    forbid_open(monkeypatch, {(identity.st_dev, identity.st_ino)})
    return db


def unexpected(*_args, **_kwargs):
    pytest.fail('protected file reached an SDK, write or network handoff')


@pytest.mark.asyncio
async def test_upload_refused_before_sdk_or_network(protected, tmp_path, monkeypatch):
    selected = tmp_path / 'picture'
    os.link(protected, selected)
    file_path = str(selected)
    context = MessageContext('user', 'channel')
    feishu_bot = SimpleNamespace(_get_tenant_token=unexpected)
    slack_bot = SimpleNamespace(_ensure_clients=lambda: None, web_client=SimpleNamespace(files_upload_v2=unexpected))
    discord_bot = SimpleNamespace(_run_on_client_loop=lambda coro: coro, _resolve_target=unexpected)
    monkeypatch.setattr(discord.discord, 'File', unexpected)
    monkeypatch.setattr(telegram_api, 'call_api', unexpected)
    monkeypatch.setattr(wechat_cdn, 'get_upload_url', unexpected)
    for send, bot in [(feishu.FeishuBot.upload_file_from_path, feishu_bot),
                      (feishu.FeishuBot.upload_image_from_path, feishu_bot),
                      (slack.SlackBot.upload_file_from_path, slack_bot),
                      (discord.DiscordBot.upload_file_from_path, discord_bot)]:
        with pytest.raises(LiveDatabaseRead):
            await send(bot, context, file_path)
    with pytest.raises(LiveDatabaseRead):
        await telegram_api.send_multipart_file('', 'sendDocument', {}, file_path, 'document')
    with pytest.raises(LiveDatabaseRead):
        await wechat_cdn._upload_media_to_cdn('', '', '', '', file_path, 1, 'test')


@pytest.mark.asyncio
async def test_sdk_uploads_do_not_reopen_the_persons_file(tmp_path, monkeypatch):
    """Slack reads filenames in its SDK, Discord hands a stream to its network loop."""
    import tempfile
    import aiohttp

    # On Windows TemporaryFile returns a deleting wrapper which isn't an IOBase.
    monkeypatch.setattr(tempfile, 'TemporaryFile', tempfile.NamedTemporaryFile)
    path = tmp_path / 'report.dat'
    content = b'x' * (1024 * 1024) + b'end'
    path.write_bytes(content)
    ctx = MessageContext('user', 'channel')
    upload = AsyncMock(return_value={'file': {'id': 'sent'}})
    bot = SimpleNamespace(_ensure_clients=lambda: None, web_client=SimpleNamespace(files_upload_v2=upload))
    assert await slack.SlackBot.upload_file_from_path(bot, ctx, str(path)) == 'sent'
    assert upload.await_args.kwargs['file'] == content
    assert upload.await_args.kwargs['filename'] == path.name

    streams = []

    async def send(*, file):
        streams.append(file.fp)
        assert file.filename == path.name and file.fp.name != str(path)
        assert file.fp.read() == content
        return SimpleNamespace(id='sent')

    bot = SimpleNamespace(_run_on_client_loop=lambda coro: coro,
                          _resolve_target=AsyncMock(return_value=SimpleNamespace(send=send)))
    assert await discord.DiscordBot.upload_file_from_path(bot, ctx, str(path)) == 'sent'
    assert streams[0].closed and not os.path.exists(streams[0].name)
    with await audio_asr.attachment_stream(path) as stream:
        form = aiohttp.FormData()
        form.add_field('file', stream, filename=path.name)
        assert form().size > len(content)


@pytest.mark.asyncio
@pytest.mark.parametrize('adapter', [slack, discord], ids=['slack', 'discord'])
async def test_upload_rejects_oversize_before_buffering(tmp_path, monkeypatch, adapter):
    from core import attachment_io

    path = tmp_path / 'large'
    path.write_bytes(b'tiny')
    real = attachment_io.open_attachment

    def guarded(p):
        source = real(p)
        source.read = unexpected
        return source

    monkeypatch.setattr(attachment_io, 'open_attachment', guarded)
    monkeypatch.setattr(adapter, '_MAX_UPLOAD_BYTES', 3, raising=False)
    if adapter is slack:
        bot = SimpleNamespace(_ensure_clients=lambda: None, web_client=SimpleNamespace(files_upload_v2=unexpected))
        send = slack.SlackBot.upload_file_from_path
    else:
        bot = SimpleNamespace(_run_on_client_loop=lambda coro: coro, _resolve_target=unexpected)
        send = discord.DiscordBot.upload_file_from_path
    with pytest.raises(OSError):
        await send(bot, MessageContext('user', 'channel'), str(path))


@pytest.mark.asyncio
async def test_neighbouring_file_reaches_upload_handoffs(tmp_path, monkeypatch):
    path = tmp_path / 'photo.png'
    path.write_bytes(b'ordinary upload')
    context = MessageContext('user', 'channel')

    class AtNetwork(Exception):
        pass

    stop = AsyncMock(side_effect=AtNetwork)
    for send in (feishu.FeishuBot.upload_file_from_path, feishu.FeishuBot.upload_image_from_path):
        with pytest.raises(AtNetwork):
            await send(SimpleNamespace(_get_tenant_token=stop), context, str(path))
    slack_bot = SimpleNamespace(_ensure_clients=lambda: None, web_client=SimpleNamespace(files_upload_v2=stop))
    with pytest.raises(AtNetwork):
        await slack.SlackBot.upload_file_from_path(slack_bot, context, str(path))
    discord_bot = SimpleNamespace(_run_on_client_loop=lambda coro: coro, _resolve_target=stop)
    with pytest.raises(AtNetwork):
        await discord.DiscordBot.upload_file_from_path(discord_bot, context, str(path))
    monkeypatch.setattr(telegram_api, 'call_api', stop)
    with pytest.raises(AtNetwork):
        await telegram_api.send_multipart_file('', 'sendDocument', {}, str(path), 'document')
    monkeypatch.setattr(wechat_cdn, 'get_upload_url', stop)
    with pytest.raises(AtNetwork):
        await wechat_cdn._upload_media_to_cdn('', '', '', '', str(path), 1, 'test')
    assert stop.await_count == 6


def test_selected_markdown_refusal(protected, tmp_path):
    doc = tmp_path / 'selected-agent.md'
    os.link(protected, doc)
    assert api.parse_claude_agent_file(str(doc)) is None
    with pytest.raises(ValueError, match='Unable to read or parse'):
        api._validate_direct_agent_import_path(doc)
    with pytest.raises(ValueError, match='Unable to read or parse'):
        api._parse_agent_import_file(doc, backend='claude')


def test_declared_show_icon_refused_for_digest_and_serving(protected, tmp_path, monkeypatch):
    monkeypatch.setattr(show_pages, 'show_page_dir', lambda _: tmp_path)
    (tmp_path / 'index.html').write_text('<link rel="icon" href="./author-selected.png">')
    icon = tmp_path / 'author-selected.png'
    os.link(protected, icon)
    assert show_pages.show_page_icon_version('page') is None
    assert show_pages.read_show_page_icon('page', 'some-version') is None
    icon.unlink()
    icon.write_bytes(b'ordinary')
    version = show_pages.show_page_icon_version('page')
    assert version and show_pages.read_show_page_icon('page', version) == (b'ordinary', 'image/png')


@pytest.mark.asyncio
async def test_media_refusal_does_not_repair_or_send(protected, tmp_path, monkeypatch):
    data = b'image'
    selected = tmp_path / (hashlib.sha256(data).hexdigest() + '.png')
    os.link(protected, selected)
    engine = SimpleNamespace(connect=lambda: nullcontext(None))
    snapshots = media.MediaSnapshots(engine, tmp_path)
    row = {'local_path': str(selected), 'content_type': 'image/png'}
    monkeypatch.setattr(media.media_service, 'get_by_token', lambda *_: row)
    monkeypatch.setattr(snapshots, 'snapshot', unexpected)
    with pytest.raises(media.MediaUnavailable):
        await snapshots.load('fixture')
    with pytest.raises(LiveDatabaseRead):
        await snapshots.snapshot_file(str(selected), 'image/png', session_id='test')
    with pytest.raises(LiveDatabaseRead):
        snapshots._store(data, 'image/png')
    assert selected.samefile(protected)
    assert not list(tmp_path.glob('.*.tmp'))
    monkeypatch.setattr(ui_server, '_projects_engine', lambda: engine)
    monkeypatch.setattr(ui_server, '_request_can_read_media_row', lambda *_: True)
    monkeypatch.setattr(ui_server, 'send_file', unexpected)
    monkeypatch.setattr(ui_server, 'MediaFileResponse', unexpected)
    with ui_server.app.test_request_context('/'):
        assert (await ui_server._registered_media_response('fixture'))[1] == 404
        assert ui_server._show_page_file_response(tmp_path, selected.name).status_code == 404
        ordinary = tmp_path / 'ordinary.png'
        ordinary.write_bytes(data)
        sent = Mock(return_value=SimpleNamespace(headers={}))
        monkeypatch.setattr(ui_server, 'send_file', sent)
        monkeypatch.setattr(ui_server, 'MediaFileResponse', sent)
        row['local_path'] = str(ordinary)
        await ui_server._registered_media_response('fixture')
        ui_server._show_page_file_response(tmp_path, ordinary.name)
        assert [call.args[0] for call in sent.call_args_list] == [ordinary, ordinary]


@pytest.mark.asyncio
async def test_asr_does_not_submit_protected_audio(protected, tmp_path, monkeypatch):
    from config.v2_config import AudioAsrConfig

    selected = tmp_path / 'clip.ogg'
    os.link(protected, selected)
    asr = audio_asr.AudioAsrService(SimpleNamespace(audio_asr=AudioAsrConfig()))
    runtime = SimpleNamespace(instance_id='test', device_secret='dummy')
    monkeypatch.setattr(asr, '_runtime_config', lambda: runtime)
    monkeypatch.setattr(audio_asr.aiohttp, 'ClientSession', unexpected)
    attachment = FileAttachment('clip.ogg', 'audio/ogg', local_path=str(selected))
    assert audio_asr.detect_audio_mime_from_file(selected) is None
    with pytest.raises(audio_asr.AudioAsrProtocolError, match='composer audio file is unavailable'):
        await asr.transcribe_voice_segment(attachment, dictation_id='test', sequence=0, overlap_ms=0,
                                           final=True, finalize_only=False, receipts=[], before='', after='')
    session = SimpleNamespace(post=unexpected)
    assert await asr._transcribe_one(session, runtime, attachment, time.monotonic() + 10) is None


def test_registration_refuses_before_dedup_probe_or_new_reference(protected, tmp_path, monkeypatch):
    import imagesize
    from sqlalchemy import create_engine, select
    from storage import media_service
    from storage.models import media_objects, media_object_references

    selected = tmp_path / 'image.png'
    selected.write_bytes(b'ordinary')
    engine = create_engine('sqlite://')
    with engine.begin() as conn:
        media_objects.create(conn)
        media_object_references.create(conn)
        def register(session):
            return media_service.register(conn, scope_id=None, session_id=session, kind='image',
                                          source='agent_reply', local_path=str(selected))
        monkeypatch.setattr(imagesize, 'get', lambda _: (2, 3))
        token = register('original')
        selected.unlink()
        os.link(protected, selected)
        monkeypatch.setattr(imagesize, 'get', unexpected)
        # Make the pre-existing token a dedup candidate, not just a fresh-registration case.
        st = selected.stat()
        conn.execute(media_objects.update().where(media_objects.c.token == token).values(
            size_bytes=st.st_size, mtime_ns=st.st_mtime_ns))
        for session in ('original', 'other'):
            with pytest.raises(LiveDatabaseRead):
                register(session)
        assert conn.execute(select(media_objects.c.token)).scalars().all() == [token]
        assert conn.execute(select(media_object_references.c.session_id)).scalars().all() == ['original']
    engine.dispose()


def test_antigravity_refused_image_not_forwarded_as_path(protected, tmp_path):
    from modules.agents.antigravity.agent import AntigravityAgent

    selected = tmp_path / 'photo.png'
    os.link(protected, selected)
    ordinary = tmp_path / 'other.png'
    ordinary.write_bytes(b'abc')
    request = SimpleNamespace(message='review', files=[
        FileAttachment('photo.png', 'image/png', local_path=str(selected)),
        FileAttachment('other.png', 'image/png', local_path=str(ordinary)),
        FileAttachment('memory.png', 'image/png', content=b'abc'),
    ])
    agent = SimpleNamespace(render_input=lambda text, _: text)
    blocks = AntigravityAgent._build_prompt_blocks_sync(agent, request, None, supports_images=True)
    assert blocks == [{'type': 'text', 'text': 'review'}, *[{'type': 'image', 'data': 'YWJj', 'mimeType': 'image/png'}] * 2]


@pytest.mark.asyncio
async def test_dispatch_refusal_has_no_retry_registration_or_notice(protected, tmp_path, monkeypatch):
    from core.message_dispatcher import ConsolidatedMessageDispatcher
    from core.live_database_files import DatabaseReadDenied
    from tests.test_message_dispatcher_file_uploads import _StubController

    dispatcher = ConsolidatedMessageDispatcher(_StubController(platform='wechat'))
    monkeypatch.setattr(dispatcher, '_register_public_file_download_url', unexpected)
    client = SimpleNamespace(upload_image_from_path=unexpected, upload_file_from_path=unexpected, send_message=unexpected)
    path = tmp_path / 'photo.png'
    os.link(protected, path)
    link = SimpleNamespace(path=str(path), label='photo', is_image=True)
    ctx = MessageContext('user', 'room', platform='wechat')
    await dispatcher._upload_file_links(client, ctx, [link])
    # Even if the selected file passed the dispatcher check, a later refusal at
    # the adapter is terminal (including indeterminate protected identity).
    path.unlink()
    path.touch()
    client.upload_image_from_path = AsyncMock(side_effect=DatabaseReadDenied())
    await dispatcher._upload_file_links(client, ctx, [link])
    client.upload_image_from_path.assert_awaited_once()


@pytest.mark.parametrize('is_image', [True, False], ids=['image', 'file'])
@pytest.mark.asyncio
async def test_wechat_cdn_preserves_late_read_denial(is_image, tmp_path, monkeypatch):
    from core.live_database_files import DatabaseReadDenied
    from core.message_dispatcher import ConsolidatedMessageDispatcher
    from modules.im.wechat import WeChatBot, WeChatConfig
    from tests.test_message_dispatcher_file_uploads import _StubController

    dispatcher = ConsolidatedMessageDispatcher(_StubController(platform='wechat'))
    bot = WeChatBot(WeChatConfig(bot_token='test'))
    selected = tmp_path / 'ordinary.png'
    selected.touch()  # The dispatcher admits it. Refusal occurs later at the CDN byte reader.
    refused = AsyncMock(side_effect=DatabaseReadDenied())
    monkeypatch.setattr(wechat_cdn, 'attachment_bytes', refused)
    monkeypatch.setattr(wechat_cdn, 'get_upload_url', unexpected)
    monkeypatch.setattr(dispatcher, '_register_public_file_download_url', unexpected)
    monkeypatch.setattr(bot, 'send_message', unexpected)
    link = SimpleNamespace(path=str(selected), label='attachment', is_image=is_image)
    await dispatcher._upload_file_links(bot, MessageContext('user', 'room', platform='wechat'), [link])
    refused.assert_called_once_with(selected)


@pytest.mark.skipif(os.name != 'posix', reason='retained directory-fd leases')
def test_lease_open_uses_retained_directory(protected, tmp_path):
    file = tmp_path / 'attachment'
    os.link(protected, file)
    st = file.stat()
    record = LeasedAttachmentRecord(file.name, 'image/png', st.st_size, st.st_size, file, st.st_dev, st.st_ino, '')
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(ValueError, match='leased attachment is unavailable'):
            open_leased_attachment_record(directory, record)
    finally:
        os.close(directory)
