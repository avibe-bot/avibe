"""Uploads stay scoped to their topic; a reply shares a file with its own readers."""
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
    _Harness, _context, accept, consume_topic, create, end, history, management_http, partner, published, send,
    start, steer_main_into_topic, talk,
)
from tests.test_workbench_media import _png_bytes


def upload(owner, sid, name='private.txt', mime='text/plain', data=b'private'):
    url = f'/api/sessions/{sid}/attachments'
    payload = {'name': name, 'mime': mime, 'data': base64.b64encode(data).decode(), 'upload_id': 'u' * 16 + re.sub(r'[^a-zA-Z0-9]', '', name)}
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
    first = post(owner, a, [dict(pic, name='forged', url='/other', local_path='/other'), pic, doc])
    assert first.status_code == 200, first.text
    assert first.get_json()['content']['attachments'] == [pic, doc]
    assert owner('GET', f'/api/sessions/{a}').get_json()['title'] == 'private'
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


def path_of(engine, token):
    with engine.connect() as conn:
        return Path(media_service.get_by_token(conn, token)['local_path'])


def linked_token(text):
    token, = re.findall(r'/api/media/([\w-]+)', text)
    return token


@pytest.mark.asyncio
async def test_showing_a_topic_upload_grants_only_the_destination_chat(talk, management_http, published):
    from core.message_mirror import persist_agent_message_async
    from modules.im import MessageContext
    from storage import messages_service

    engine, owner, wakes = talk
    member = management_http('member')
    a, b = create(owner, 'main'), create(owner, 'main')
    data = _png_bytes(3, 4)
    pic = upload(owner, a, 'diagram.png', 'image/png', data)
    path = path_of(engine, pic['token'])
    link = f'![diagram]({path.as_uri()})'
    assert post(owner, 'ses_main', [pic]).status_code == 400
    assert post(owner, b, [pic]).status_code == 400
    with engine.begin() as conn:
        messages_service.append(conn, scope_id=None, session_id='ses_main', platform='avibe', author='user',
                                message_type='user', text='Show the diagram here')
    context = MessageContext(user_id='workbench', channel_id='ses_main', platform='avibe',
                             platform_specific={'agent_session_id': 'ses_main'})
    await persist_agent_message_async(context, 'result', link)
    rows = member('GET', '/api/sessions/ses_main/messages').get_json()['messages']
    main = linked_token(' '.join(row['text'] for row in rows))
    assert member('GET', f'/api/media/{main}').content == data
    assert_private(engine, owner, member, a, pic['token'])
    with engine.begin() as conn:
        assert media_service.referenced_session_ids(conn, main) == ['ses_main']
        conn.execute(media_objects.update().where(media_objects.c.token == main).values(revoked_at='2026-01-01'))
    await persist_agent_message_async(context, 'result', 'Again: ' + link)
    rows = member('GET', '/api/sessions/ses_main/messages').get_json()['messages']
    again = linked_token(next(row['text'] for row in rows if row['text'].startswith('Again:')))
    assert member('GET', f'/api/media/{main}').status_code == 404
    assert member('GET', f'/api/media/{again}').content == data

    send(owner, b, 'Show the same diagram here')
    tid = start(engine, wakes)
    with engine.begin() as conn:
        assert accept(conn, tid)
    await consume_topic(engine, wakes[0]['id'])
    assert (await reply(engine, 'avibe::channel::' + b, link, turn=tid))['ok']
    assert end(engine, tid)
    second = linked_token(history(engine, b)[-1][1])
    assert len({pic['token'], main, again, second}) == 4
    assert_private(engine, owner, member, b, second)
    assert owner('GET', f'/api/media/{second}').content == data
    assert member('GET', pic['url']).status_code == 404


@pytest.mark.asyncio
async def test_read_for_a_topic_does_not_publish_the_image(talk, partner, management_http, tmp_path, published):
    from core.agent_core.ai.provider import Done
    from core.agent_core.messages import ToolCallBlock
    from core.agent_core.tools.read import ReadTool
    from modules.agents.base import AgentRequest
    from storage import message_deliveries as store
    from tests.agent_core.fakes import assistant
    from tests.test_partner_topic_talk import _as_agent

    engine, owner, wakes = talk
    member = management_http('member')
    bot = partner[1].ensure_main_bot()
    sid = create(owner, 'main')
    send(owner, sid, 'What is on it?')
    delivery, = wakes
    data = _png_bytes(3, 4)
    pic = upload(owner, sid, 'UnshownDiagram.png', 'image/png', data)
    path = path_of(engine, pic['token'])
    read = ToolCallBlock('look', 'read', {'path': str(path)})
    scripts = [[Done(assistant('Checking', calls=(read,)))], [Done(assistant('Checked'))]]
    h = _Harness(engine, tmp_path, 'avibe', scripts, session_id=bot.session_id)
    h.controller.vibe_agent_store = partner[1].store
    h.tools = [ReadTool(image_sink=h.agent.media.image_sink(bot.session_id))]
    tid = start(engine, wakes)
    context = _context('avibe', bot.session_id, turn_id=tid, delivery_id=delivery['id'])
    context.platform_specific.update(store.scheduled_delivery_provenance(store.delivery_payload(delivery))['platform_specific'])
    body = delivery['dispatch_text']
    await h.agent.handle_message(_as_agent(AgentRequest(
        context=context, message=body, user_message=body, working_path=str(bot.directory), base_session_id=bot.session_id,
        composite_session_id=bot.session_id, session_key='avibe::' + bot.session_id, vibe_agent_model='test-model'), bot.agent))
    assert end(engine, tid, text='Checked')
    with engine.connect() as conn:
        snapshot = conn.execute(select(media_objects).where(
            media_objects.c.source == media_service.AGENT_CONTEXT_SOURCE)).mappings().one()
        assert snapshot['session_id'] == bot.session_id
        assert not conn.scalar(select(media_objects.c.token).where(media_objects.c.source == 'agent_reply'))
    token = snapshot['token']
    assert member('GET', f'/api/media/{token}').content == data  # If already known, as for any Bot read.
    assert member('GET', pic['url']).status_code == 404
    forbidden = ('UnshownDiagram', str(path), snapshot['local_path'], pic['token'], token)
    for url in ('/api/sessions', '/api/topic-list', '/api/inbox', '/api/search/messages?q=UnshownDiagram',
                '/api/sessions/ses_main/messages', '/api/sessions/ses_main/activity', '/api/harness/runs'):
        response = member('GET', url)
        assert response.status_code == 200, url
        assert not any(value in response.text for value in forbidden), url
    assert not any(token in str(event) for event in published)
    assert history(engine, sid)[-1] == ('result', 'Checked')


@pytest.mark.asyncio
async def test_mixed_turn_final_shares_upload_in_main_until_the_pure_form(
    talk, partner, management_http, tmp_path, published,
):
    from core.agent_core.messages import ToolCallBlock
    from tests.agent_core.fakes import assistant

    engine, owner, wakes = talk
    sid = create(owner)
    doc = upload(owner, sid, 'salary.txt', 'text/plain', b'topsecret')
    assert post(owner, sid, [doc], text='Tidy this up').status_code == 200
    link = path_of(engine, doc['token']).as_uri()
    initial = assistant('working', calls=(ToolCallBlock('c1', 'echo', {'text': 'x'}),))
    await steer_main_into_topic(engine, partner, tmp_path, wakes, initial, f'It is noon. [file]({link})')
    member = management_http('member')
    rows = member('GET', f'/api/sessions/{partner[0].session_id}/messages').get_json()['messages']
    main = linked_token(' '.join(row['text'] for row in rows))
    topic = linked_token(history(engine, sid)[-1][1])
    assert member('GET', f'/api/media/{main}').content == b'topsecret'
    assert member('GET', f'/api/media/{topic}').status_code == 404
    assert member('GET', doc['url']).status_code == 404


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
@pytest.mark.parametrize('declaration', ['', '\n<envelope subject="Ask"/>'])
async def test_topic_tool_hosts_files_once_and_still_refuses_controls(talk, management_http, tmp_path, monkeypatch, declaration):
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
    probes = []
    probe = media_service._probe_image_dimensions

    def checked(*args):
        # An independent writer can still enter when the file header is read.
        with engine.begin() as conn:
            conn.exec_driver_sql('BEGIN IMMEDIATE')
            probes.append(args[-1])
        return probe(*args)

    monkeypatch.setattr(media_service, '_probe_image_dimensions', checked)
    assert (await reply(engine, room, links + '\n$<TOKEN>', turn=tid))['code'] == 'unsupported'
    assert (await reply(engine, 'avibe::channel::other', links, turn=tid))['code'] == 'unsupported'
    if declaration:
        before = history(engine, sid)
        assert (await reply(engine, room, declaration.strip(), turn=tid))['code'] == 'unsupported'
        assert history(engine, sid) == before
    answer = 'Report: ' + links + declaration + '\n---\n[Yes] | [No]'
    assert (await reply(engine, room, answer, turn=tid))['ok']
    assert str(pic) in probes
    assert end(engine, tid, text=links)
    result, = history(engine, sid)[1:]
    match = re.fullmatch(r'Report: !\[plot\]\(/api/media/([^?]+)\?w=3&h=4\) \[notes\]\(/api/media/([^)]+)\)', result[1])
    assert match, result
    with engine.connect() as conn:
        assert set(conn.scalars(select(media_objects.c.token))) == set(match.groups())
    for token in match.groups():
        assert_private(engine, owner, management_http('member'), sid, token)
    with engine.begin() as conn:
        main = rewrite_agent_media(conn, scope_id=None, session_id='ses_main', text=f'[notes]({doc.as_uri()})')
        assert main.startswith('[notes](/api/media/') and match.group(2) not in main
    assert management_http('member')('GET', main.split('](')[1][:-1]).status_code == 200


@pytest.mark.parametrize('name', ['image.png', 'IMG_1234.png', 'Screenshot 2026-01-01.png'])
def test_unnamed_image_has_no_english_title_but_invites_the_partner_once(talk, name):
    from core.agent_input import harness_hints
    from storage import message_deliveries as store

    _, owner, wakes = talk
    sid = create(owner)
    pic = upload(owner, sid, name, 'image/png', _png_bytes(3, 4))
    assert post(owner, sid, [pic]).status_code == 200
    assert not owner('GET', f'/api/sessions/{sid}').get_json()['title']
    send(owner, sid, 'Second')
    first, second = [store.scheduled_delivery_provenance(store.delivery_payload(w))['platform_specific'] for w in wakes]
    assert harness_hints(first) and not harness_hints(second)
