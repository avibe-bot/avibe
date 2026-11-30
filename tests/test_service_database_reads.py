"""No existing-file read or deferred handoff may touch an instance DB through an alias."""
from contextlib import nullcontext
import hashlib
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core import audio_asr, managed_skills, show_api, show_git, show_pages
from core.inbound_attachment_lease import LeasedAttachmentRecord, open_leased_attachment_record
from core.live_database_files import LiveDatabaseRead
from modules.agents.vibey import instructions, media
from modules.im import discord, feishu, slack, telegram_api, wechat_cdn
from modules.im.base import FileAttachment, MessageContext
from tests.test_file_browser_database_reads import forbid_open
from vibe import api, project_agents_md, ui_server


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


def test_workspace_readers(protected, tmp_path):
    doc = tmp_path / 'AGENTS.md'
    os.link(protected, doc)
    assert instructions._read(str(doc)) is None
    assert project_agents_md.read_agents_md(tmp_path)['source'] == 'none'
    (tmp_path / 'CLAUDE.md').write_text('neighbour')
    assert project_agents_md.read_agents_md(tmp_path)['content'] == 'neighbour'
    assert api.parse_claude_agent_file(str(doc)) is None
    with pytest.raises(ValueError, match='Unable to read or parse'):
        api._validate_direct_agent_import_path(doc)
    with pytest.raises(ValueError, match='Unable to read or parse'):
        api._parse_agent_import_file(doc, backend='claude')
    git = tmp_path / '.git'
    os.link(protected, git)
    assert instructions._git_paths(str(tmp_path)) is None
    assert show_git._read_git_pointer(git) is None
    git.unlink()
    (tmp_path / 'meta').mkdir()
    (tmp_path / 'meta/HEAD').touch()
    git.write_text('gitdir: meta')
    os.link(protected, tmp_path / 'meta/commondir')
    assert instructions._git_paths(str(tmp_path)) is None
    os.link(protected, tmp_path / 'SKILL.md')
    assert managed_skills.parse_skill_file(tmp_path / 'SKILL.md', priority=(0, 0, 0)) is None
    assert show_pages._read_workspace_file_safely(doc, 128) is None
    os.link(protected, tmp_path / '.show-api.json')
    with pytest.raises(LiveDatabaseRead):
        show_api._declarations(tmp_path)
    assert show_pages._read_workspace_file_safely(tmp_path / 'CLAUDE.md', 128) == b'neighbour'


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
    with ui_server.app.test_request_context('/'):
        assert ui_server._registered_media_response('fixture')[1] == 404
        assert ui_server._show_page_file_response(tmp_path, selected.name).status_code == 404
        ordinary = tmp_path / 'ordinary.png'
        ordinary.write_bytes(data)
        sent = Mock(return_value=SimpleNamespace(headers={}))
        monkeypatch.setattr(ui_server, 'send_file', sent)
        row['local_path'] = str(ordinary)
        ui_server._registered_media_response('fixture')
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
