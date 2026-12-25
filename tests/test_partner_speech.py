"""Partner speech at the real SQL, reply-tool and publication boundaries."""
from contextlib import contextmanager
import json
import re

import pytest
from sqlalchemy.exc import IntegrityError

from core.agent_core.messages import ToolCallBlock
from core.agent_core.tools.base import CallInstance
from core.im_reply import Refused, room_message_id
from core.message_mirror import persist_agent_message_async
from core.reply_enhancer import process_reply
from core.speech import prior, speak, spoken
from core.workbench_media import prepare_reply_media
from modules.im.base import MessageContext
from storage import messages_service, revision_display, room_numbers
from storage.agent_transcript import SQLiteTranscriptStore
from storage.background_turn_runs import run_update_event_transaction
from tests.agent_core.fakes import assistant
from tests.test_avibe_rooms import reply
from tests.test_partner_topic_talk import accept, consume_topic, create, end, history, main_delivery, send, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401


async def _consume(talk, *, marked=True, main=False):
    engine, owner, wakes = talk
    if main:
        sid = 'ses_main'
        question = main_delivery(engine)
    else:
        sid = create(owner, 'main')
        question = send(owner, sid)
    delivery = question if main else wakes[0]
    tid = start(engine, [delivery])
    with engine.begin() as conn:
        assert accept(conn, tid)
        if marked:
            conn.exec_driver_sql('''UPDATE session_turns SET terminal_evidence_json=
                json_set(coalesce(terminal_evidence_json,'{}'),'$.speaks_by_send',json('true')) WHERE id=?''', (tid,))
    await consume_topic(engine, delivery['id'])
    return tid, sid, question


async def _call(talk, *, marked=True, main=False):
    engine, _, _ = talk
    tid, sid, question = await _consume(talk, marked=marked, main=main)
    block = ToolCallBlock('call', 'bash', {'command': 'true'})
    entry = await SQLiteTranscriptStore(engine).append_response('ses_main', assistant('', calls=(block,)),
                                                               final=False, turn_id=tid)
    return tid, sid, question, CallInstance('ses_main', entry.row_id, entry.context_seq, block.id)


@contextmanager
def _running(tid, call):
    from storage import turn_speech

    turn_speech.begin_call(tid, call)
    try:
        yield
    finally:
        turn_speech.end_call(tid, call)


@pytest.mark.asyncio
@pytest.mark.parametrize('second_in_topic', [False, True])
@pytest.mark.parametrize('stopped', [False, True])
async def test_only_main_words_split_steps_before_quiet_end_or_stop(talk, second_in_topic, stopped):
    from core.agent_core.messages import ToolResultMessage, text
    from storage.agent_activity_service import get_turn_group, list_turn_groups
    from tests.test_person_stop import _stop
    from tests.test_tool_activity_projection import _mark

    engine, owner, _ = talk
    second = create(owner, 'main') if second_in_topic else 'main'
    tid, sid, _ = await _consume(talk, main=True)
    store = SQLiteTranscriptStore(engine)
    words, steps = [], []
    for i, address in enumerate(('main', second, None)):
        command = f'vibe send {address} --message word{i}' if address else 'pwd'
        block = ToolCallBlock(f'call{i}', 'bash', {'command': command})
        entry = await store.append_response(sid, assistant('', calls=(block,)), final=False,
                                            turn_id=tid, metadata=_mark())
        steps.append(f'tool:{entry.row_id}:{block.id}')
        if address:
            call = CallInstance(sid, entry.row_id, entry.context_seq, block.id)
            with _running(tid, call), run_update_event_transaction(engine) as conn:
                word = speak(conn, call, address, None, f'word{i}', f'key{i}')
                words.append(word.message_id)
        await store.append_tool_result(sid, ToolResultMessage(block.id, block.name, (text('ok'),)),
                                       details={}, turn_id=tid)
    if stopped:
        with run_update_event_transaction(engine) as conn:
            assert _stop(conn, tid)['terminal_outcome'] == 'canceled'
    else:
        await store.append_response(sid, assistant('private final'), final=True, turn_id=tid)
        assert end(engine, tid, text='')

    expected = [(words[0], 'before', 'done', steps[:1])]
    if not second_in_topic:
        expected.append((words[1], 'before', 'done', steps[1:2]))
    expected.append((words[0 if second_in_topic else 1], 'after', 'interrupted' if stopped else 'done',
                     steps[1:] if second_in_topic else steps[2:]))
    with engine.connect() as conn:
        from vibe.authorization import AuthorizationContext, instance_owner_context

        delegated = AuthorizationContext(instance_role='owner', instance_access_source='organization_group',
                                         is_remote=True, subject='admin')
        groups = list_turn_groups(conn, session_id=sid)['groups']
        assert len(groups) == len(expected)
        for group, (anchor, position, status, ids) in zip(groups, expected, strict=True):
            assert (group['anchor_message_id'], group['anchor_position'], group['status']) == (anchor, position, status)
            assert not group['open'] and group['steps'] == len(ids)
            detail = get_turn_group(conn, session_id=sid, group_id=group['id'],
                                    authorization_context=instance_owner_context())
            assert [row['id'] for row in detail['rows']] == ids
            for reader in (None, delegated):
                assert not get_turn_group(conn, session_id=sid, group_id=group['id'], authorization_context=reader)['rows']


@pytest.mark.asyncio
async def test_replay_after_archive_without_a_live_call_is_receipt_only(talk, published):
    engine, owner, _ = talk
    tid, sid, question, call = await _call(talk)
    args = call, sid, question['number'], 'private answer', 'invocation'
    with _running(tid, call), run_update_event_transaction(engine) as conn:
        result = speak(conn, *args)
        assert result.answers == question['number']
        assert result.ref == f'{sid}/{result.number}'
        assert not [r for _, r in published if r.get('id') == result.message_id]
    assert owner('DELETE', f'/api/sessions/{sid}').status_code == 200
    engine.dispose()
    before = list(published)
    with run_update_event_transaction(engine) as conn:
        assert prior(conn, *args) == speak(conn, *args) == result
        assert spoken(conn, tid) == [result]
        with pytest.raises(Refused, match='room_unavailable'):
            prior(conn, call, sid, question['number'], 'other', 'invocation')
    assert published == before
    assert history(engine, sid) == [('user', 'A question'), ('result', 'private answer')]


@pytest.mark.asyncio
async def test_marked_stop_and_failed_stamp_leave_no_word_or_effect(talk, published):
    engine, _, _ = talk
    tid, sid, _, call = await _call(talk)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE session_turns SET control_mode='stop_only', control_state='interrupting' WHERE id=?", (tid,))
    with _running(tid, call):
        with pytest.raises(Refused, match='room_stopped'), run_update_event_transaction(engine) as conn:
            speak(conn, call, sid, None, 'refused', 'one')
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE session_turns SET control_mode=NULL, control_state='reconciling' WHERE id=?", (tid,))
            conn.exec_driver_sql("""CREATE TRIGGER fail_stamp BEFORE UPDATE OF sender_turn_id ON agent_messages
                                 BEGIN SELECT RAISE(ABORT, 'no stamp'); END""")
        before = list(published)
        with pytest.raises(IntegrityError, match='no stamp'), run_update_event_transaction(engine) as conn:
            speak(conn, call, sid, None, 'not stored', 'two')
        assert before == published
    with engine.connect() as conn:
        assert not spoken(conn, tid)
    assert history(engine, sid) == [('user', 'A question')]


@pytest.mark.asyncio
async def test_unmarked_late_reply_survives_unavailable_number(talk):
    engine, owner, wakes = talk
    sid = create(owner, 'main')
    send(owner, sid)
    tid = start(engine, wakes)
    with engine.begin() as conn:
        accept(conn, tid)
    await consume_topic(engine, wakes[0]['id'])
    assert end(engine, tid, text='first')
    with engine.begin() as conn:
        conn.exec_driver_sql("""CREATE TRIGGER refuse_number BEFORE INSERT ON agent_messages
                             BEGIN SELECT RAISE(ABORT, 'no number'); END""")
    receipt = await reply(engine, 'avibe::channel::' + sid, 'late', turn=tid)
    assert receipt['ok'] and receipt['message_id']
    assert history(engine, sid) == [('user', 'A question'), ('result', 'first'), ('result', 'late')]


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['turn_stopped', 'notify', 'harness'])
async def test_system_lines_are_neither_numbered_nor_answerable(talk, kind):
    engine, _, _ = talk
    tid, _, _, call = await _call(talk)
    with engine.begin() as conn:
        row = messages_service.append(conn, scope_id=None, session_id='ses_main', platform='avibe', author='system',
                                      message_type=kind, text='not a word')
        assert 'number' not in row and room_numbers.number_for(conn, 'ses_main', row['id']) is None
    with _running(tid, call), pytest.raises(Refused, match='room_wrong_answer'), run_update_event_transaction(engine) as conn:
        speak(conn, call, 'main', row['id'], 'not sent', 'key')


def _surfaces(engine, published, mid, tid, editable):
    from vibe.authorization import AuthorizationContext
    from vibe.ui_server import _workbench_payload_for_delivery

    live, = [data for key, data in published if key == 'message.new' and data.get('id') == mid]
    frame = json.dumps({'type': 'message.new', 'data': live})
    with engine.connect() as conn:
        stored = dict(conn.exec_driver_sql('SELECT * FROM messages WHERE id=?', (mid,)).mappings().one())
        metadata = stored['metadata_json'] = json.loads(stored['metadata_json'])
        stored['content_json'] = json.loads(stored['content_json'])
        assert metadata['turn_id'] == tid
        views = {'stored': stored}
        for role in ('owner', 'viewer'):
            context = AuthorizationContext(instance_role=role)
            page = messages_service.list_session_messages(conn, session_id='ses_main', authorization_context=context)
            loaded, = [row for row in page['messages'] if row['id'] == mid]
            event = json.loads(_workbench_payload_for_delivery(context, 'message.new', frame))['data']
            for surface, row in [('live', event), ('reload', loaded)]:
                assert row['metadata']['turn_id'] == tid and row['number'] == live['number']
                assert set(revision_display.FIELDS).isdisjoint(row['content'])
                if editable and role == 'owner':
                    assert row['revision'] == 1
                else:
                    assert set(revision_display.FIELDS).isdisjoint(row)
                views[role, surface] = row
    # Only generated identities (including the media registration and Turn),
    # creation clocks and counter positions vary. Neither fixture has a footer.
    for row in views.values():
        for key in ('id', 'native_message_id', 'number', 'created_at', 'updated_at'):
            if key in row:
                assert row[key]
                del row[key]
        (metadata if row is stored else row['metadata'])['turn_id'] = '<turn>'
        for container, key in ((row, 'content_text' if row is stored else 'text'),
                               (row['content_json'] if row is stored else row['content'], 'text')):
            if key in container:
                container[key] = re.sub(r'/api/media/[\w-]+', '/api/media/ID', container[key])
    return views


@pytest.mark.asyncio
async def test_explicit_word_does_not_make_an_im_turn_editable(talk, published):
    from storage.message_revisions import web_only

    engine, _, _ = talk
    tid, _, direct, call = await _call(talk, main=True)
    with _running(tid, call), run_update_event_transaction(engine) as conn:
        assert web_only(conn, 'ses_main', tid, require_input=True)
        changed = conn.exec_driver_sql('''UPDATE messages SET metadata_json=json_set(metadata_json,
            '$.scheduled_provenance.platform_specific.im_origin', 'mail') WHERE id=(
            SELECT message_id FROM message_deliveries WHERE id=?)''', (direct['id'],))
        assert changed.rowcount == 1 and not web_only(conn, 'ses_main', tid, require_input=True)
        word = speak(conn, call, 'main', None, 'explicit', 'key')
    views = _surfaces(engine, published, word.message_id, tid, False)
    assert 'revision' not in views['stored']['content_json']


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['plain', 'marker', 'file', 'buttons'])
async def test_main_word_matches_an_ordinary_final(talk, tmp_path, published, kind):
    engine, _, _ = talk
    path = tmp_path / 'notes.txt'
    path.write_text('notes')
    body = {'plain': 'Done', 'marker': 'Please supply $<TOKEN>', 'file': f'[notes]({path.as_uri()})',
            'buttons': 'Choose\n\n---\n[Yes] | [No]'}[kind]
    parsed = process_reply(body, keep_file_links=True)
    old_tid = start(engine, [main_delivery(engine)], tid='ordinary')
    with engine.begin() as conn:
        assert accept(conn, old_tid)
    context = MessageContext(user_id='owner', channel_id='ses_main', platform='avibe',
                             platform_specific={'agent_session_id': 'ses_main', 'turn_token': old_tid})
    old = await persist_agent_message_async(context, 'result', parsed.text, final_reply=True,
        metadata={'turn_id': old_tid}, native_message_id=room_message_id(),
        quick_replies=[b.text for b in parsed.buttons] or None, has_files=bool(parsed.files),
        has_secrets=bool(parsed.secret_requests))
    editable = kind in ('plain', 'buttons')
    expected = _surfaces(engine, published, old['id'], old_tid, editable)
    assert end(engine, old_tid)
    tid, _, _, call = await _call(talk, main=True)
    prepared = prepare_reply_media(body)
    with _running(tid, call), run_update_event_transaction(engine) as conn:
        word = speak(conn, call, 'main', None, body, 'key', prepared=prepared)
    with engine.connect() as conn:
        assert spoken(conn, tid) == [word]
        assert word.ref == f'main/{word.number}'
        new = messages_service.get_message(conn, word.message_id, session_id='ses_main')
        assert new['type'] == 'result' and new['author'] == 'agent' and new['number'] == word.number
        if kind == 'file':
            assert '/api/media/' in new['text'] and 'file://' not in new['text']
        if kind == 'buttons':
            assert new['content']['quick_replies'] == ['Yes', 'No']
        if kind == 'marker':
            assert '$<TOKEN>' in new['text']
    assert _surfaces(engine, published, word.message_id, tid, editable) == expected
