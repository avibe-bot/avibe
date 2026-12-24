"""Topic files are readable by the owner and executable by the permanent Bot."""
import base64
from pathlib import Path
import re
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from core.handlers.message_handler import MessageHandler
from core.session_turns import SessionTurnManager
from core.workbench_media import resolve_attachment_specs, rewrite_agent_media
from storage import media_service, topic_list_setting
from storage.models import media_objects
from tests.test_avibe_rooms import reply
from tests.test_partner_topic_talk import (  # noqa: F401
    _Harness, _context, accept, consume_topic, create, end, history, management_http, partner, send, start, talk,
)
from tests.test_workbench_media import _png_bytes


def upload(owner, sid, name='private.txt', mime='text/plain', data=b'private'):
    url = f'/api/sessions/{sid}/attachments'
    payload = {'name': name, 'mime': mime, 'data': base64.b64encode(data).decode(), 'upload_id': 'u' * 16 + name.split('.')[0]}
    first = owner('POST', url, payload=payload)
    assert first.status_code == 201, first.text
    again = owner('POST', url, payload=payload)
    assert again.status_code == 200 and again.get_json() == first.get_json()
    return first.get_json()


def post(owner, sid, files, *, text='', voice=False):
    metadata = {'client_message_id': 'same'}
    if voice:
        metadata['input'] = 'voice'
    return owner('POST', f'/api/sessions/{sid}/messages', payload={
        'text': text, 'metadata': metadata, 'content': {'attachments': files}})


def assert_private(engine, owner, member, sid, token):
    with engine.connect() as conn:
        assert media_service.referenced_session_ids(conn, token) == [sid]
        assert not resolve_attachment_specs(conn, session_id='ses_main', attachments=[{'token': token}])
    assert owner('GET', f'/api/media/{token}').status_code == 200
    assert member('GET', f'/api/media/{token}').status_code == 404


@pytest.mark.asyncio
async def test_file_only_upload_retry_merged_execution_and_image_recovery(talk, management_http, tmp_path):
    engine, owner, wakes = talk
    member = management_http('member')
    a, b = create(owner, 'main'), create(owner, 'main')
    assert member('POST', f'/api/sessions/{a}/attachments', payload={}).status_code == 404
    pic = upload(owner, a, 'photo.png', 'image/png', _png_bytes(3, 4))
    doc, other = upload(owner, a), upload(owner, b)
    assert post(owner, b, [doc]).status_code == 400 and not wakes
    assert post(owner, 'ses_main', [doc]).status_code == 400 and not wakes
    first = post(owner, a, [pic, doc])
    assert first.status_code == 200, first.text
    assert first.get_json()['content']['attachments'] == [pic, doc]
    again = post(owner, a, [dict(pic, width=88), doc])
    assert again.get_json()['id'] == first.get_json()['id']
    assert wakes.pop() == wakes[0] and len(history(engine, a)) == 1
    assert post(owner, b, [other], text='look').status_code == 200
    manager = SessionTurnManager()
    ctx = _context('avibe', 'ses_main', turn_id='turn_topic', delivery_id=wakes[0]['id'])
    manager._hydrate_delivery_batch_context(ctx, wakes)
    assert [f.media_token for f in ctx.files] == [r['token'] for r in (pic, doc, other)]
    path = Path(ctx.files[1].local_path)
    assert path.read_bytes() == b'private'
    with engine.begin() as conn:
        link = f'[download]({path.as_uri()})'
        assert rewrite_agent_media(conn, scope_id=None, session_id='ses_main', text=link) == '[download]()'
        assert rewrite_agent_media(conn, scope_id=None, session_id=a, text=link) == f"[download]({doc['url']})"
    tid = start(engine, wakes)
    with engine.begin() as conn:
        assert accept(conn, tid)
    h = _Harness(engine, tmp_path, 'avibe', [], session_id='ses_main')
    recovered, = h.agent._unconsumed_inputs('ses_main', turn_id=tid)
    assert [f.local_path for f in recovered[2]] == [f.local_path for f in ctx.files]
    rendered = await h.agent._render_input('ses_main', 'look', recovered[2], None)
    snapshot = rendered.content[-1].media_token
    for sid, token in ((a, pic['token']), (a, doc['token']), (b, other['token']), (a, snapshot)):
        assert_private(engine, owner, member, sid, token)
    assert end(engine, tid)
    assert 'private.txt' not in member('GET', '/api/sessions/ses_main/messages').text
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': False})
    assert owner('GET', doc['url']).status_code == 404
    assert owner('POST', f'/api/sessions/{a}/attachments', payload={}).status_code == 404


@pytest.mark.asyncio
async def test_voice_metadata_reaches_topic_and_partner_not_just_display(talk, monkeypatch):
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    doc = upload(owner, sid)
    row = post(owner, sid, [doc], text='dictated', voice=True).get_json()
    assert row['metadata']['input'] == 'voice'
    ctx = _context('avibe', 'ses_main', turn_id='turn_topic', delivery_id=wakes[0]['id'])
    controller = Mock()
    controller.message_handler.prepare_input_metadata = MessageHandler.prepare_input_metadata.__get__(controller)
    manager = SessionTurnManager(controller, build_context=lambda sid: ctx)
    steer = AsyncMock()
    monkeypatch.setattr(manager, '_steer', steer)
    monkeypatch.setattr(manager, '_finish_steer', AsyncMock())
    monkeypatch.setattr(manager, '_publish_queue_update', Mock())
    await manager._send_steer_batch('vibey', wakes, logical_turn_id='turn_topic', native_turn_id='native',
                                    attempt_id='attempt', context=ctx)
    request = steer.await_args.args[1]
    assert request.input_metadata.voice and request.input_metadata.harness_source
    assert request.files[0].media_token == doc['token']
    assert post(owner, sid, [doc], text='dictated').get_json()['id'] != row['id']
    assert len(history(engine, sid)) == 2


@pytest.mark.asyncio
async def test_topic_tool_hosts_files_once_and_still_refuses_controls(talk, management_http, tmp_path):
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    room = 'avibe::channel::' + sid
    send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        accept(conn, tid)
    await consume_topic(engine, wakes[0]['id'])
    pic, doc = tmp_path / 'plot.png', tmp_path / 'notes.txt'
    pic.write_bytes(_png_bytes(3, 4))
    doc.write_text('notes')
    links = f'![plot]({pic.as_uri()}) [notes]({doc.as_uri()})'
    for bad in ('$<TOKEN>', '<envelope subject="Ask"/>'):
        assert (await reply(engine, room, links + '\n' + bad, turn=tid))['code'] == 'unsupported'
    assert (await reply(engine, 'avibe::channel::other', links, turn=tid))['code'] == 'unsupported'
    assert (await reply(engine, room, links + '\n---\n[Yes] | [No]', turn=tid))['ok']
    assert end(engine, tid, text=links)
    result, = history(engine, sid)[1:]
    match = re.fullmatch(r'!\[plot\]\(/api/media/([^?]+)\?w=3&h=4\) \[notes\]\(/api/media/([^)]+)\)', result[1])
    assert match, result
    with engine.connect() as conn:
        assert set(conn.scalars(select(media_objects.c.token))) == set(match.groups())
    for token in match.groups():
        assert_private(engine, owner, management_http('member'), sid, token)
