"""Exercise the two Bot display writers and the owner-only gate."""
import json

import pytest
from sqlalchemy import event

from core.bots import BotService
from core.message_mirror import persist_agent_message_async
from modules.im import MessageContext
from storage import messages_service
from storage.agent_transcript import SQLiteTranscriptStore
from storage.db import get_cached_sqlite_engine
from tests.test_agent_transcript import _assistant, _user
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.test_ui_session_stream import isolated_state  # noqa: F401


@pytest.fixture
async def bot(isolated_state):
    with BotService() as service:
        service.ensure_main_bot()
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        user = messages_service.append(conn, scope_id=None, session_id='ses_main', platform='avibe',
                                       author='user', source='user', text='go')
    await SQLiteTranscriptStore(engine).consume_input('ses_main', user['id'], _user('go'))
    return MessageContext(user_id='owner', channel_id='ses_main', platform='avibe',
                          platform_specific={'agent_session_id': 'ses_main'})


def _head(engine):
    with engine.connect() as conn:
        return conn.exec_driver_sql("SELECT * FROM message_revision_heads WHERE session_id='ses_main'").mappings().first()


def _put(engine, enabled):
    from storage import topic_list_setting
    topic_list_setting.apply(engine, {'enabled': enabled})


def test_one_topic_switch_for_existing_homes_and_new_activations(management_http):
    from storage import message_revisions, topic_list_setting

    owner = management_http('owner')
    path = '/api/settings/experimental/topic-list'
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        conn.exec_driver_sql('INSERT INTO state_meta VALUES(?,?,?)', (topic_list_setting.KEY, '{"enabled":true,"future":4}', 'now'))
        assert message_revisions.writer_generation(conn) == 'initial'
    assert owner('GET', '/api/session').get_json()['revise_latest']
    with engine.begin() as conn:
        conn.exec_driver_sql('INSERT INTO state_meta VALUES(?,?,?)', ('experimental.revise-latest', '{"enabled":true}', 'now'))
    previous = None
    for enabled in (False, True, True):
        assert owner('PUT', path, payload={'enabled': enabled}).get_json() == {'enabled': enabled}
        for role in ('owner', 'member', 'viewer'):
            flags = management_http(role)('GET', '/api/session').get_json()
            assert flags.get('topic_list', False) is enabled
            assert flags['revise_latest'] is (enabled and role != 'viewer')
        with engine.connect() as conn:
            assert message_revisions.enabled(conn) is enabled
            assert conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key='experimental.revise-latest'").scalar() == '{"enabled":true}'
            assert topic_list_setting.settings(conn)['future'] == 4
            if enabled:
                generation = message_revisions.writer_generation(conn)
                assert generation and generation != 'initial'
                if previous:
                    assert previous == generation
                previous = generation


async def test_off_costs_one_keyed_read_per_bot_writer_and_none_for_ordinary(bot, tmp_path):
    from tests.test_ui_session_stream import _make_session

    engine = get_cached_sqlite_engine()
    store = SQLiteTranscriptStore(engine)
    trace = []

    _, sid = _make_session(tmp_path)
    ordinary = MessageContext(user_id='owner', channel_id=sid, platform='avibe', platform_specific={'agent_session_id': sid})

    def record(conn, cursor, sql, params, *_):
        if 'message_revision' in sql or 'experimental.topic-list' in params or 'experimental.revise-latest' in params:
            trace.append((sql, params))

    event.listen(engine, 'before_cursor_execute', record)
    try:
        await persist_agent_message_async(ordinary, 'result', 'ordinary', final_reply=True)
        assert not trace
        for text in ('cold', 'warm'):
            item = await store.append_response('ses_main', _assistant(text), final=True)
            assert len(trace) == 1
            row = await persist_agent_message_async(bot, 'result', text, existing_row_id=item.row_id)
            assert row['content']['text'] == text
            assert len(trace) == 2 and all('state_meta' in sql and args == ('experimental.topic-list',) for sql, args in trace)
            trace.clear()
    finally:
        event.remove(engine, 'before_cursor_execute', record)
    assert not _head(engine)
    _put(engine, True)
    item = await store.append_response('ses_main', _assistant('new'), final=True)
    assert _head(engine)['message_id'] == item.row_id
    _put(engine, False)
    await store.append_response('ses_main', _assistant('disabled'), final=True)
    await persist_agent_message_async(bot, 'result', 'disabled again', final_reply=True)
    assert _head(engine)['message_id'] == item.row_id


async def test_visible_before_mirror_is_not_editable_and_freeze_survives_promotion(bot, monkeypatch):
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        conn.exec_driver_sql('INSERT INTO state_meta VALUES(?,?,?)', ('experimental.topic-list', '{"enabled":true}', 'now'))
    item = await SQLiteTranscriptStore(engine).append_response('ses_main', _assistant('model words'), final=True)
    pending = _head(engine)
    assert pending and pending['state'] == 'pending' and pending['revision'] is None
    with engine.begin() as conn:
        before = conn.exec_driver_sql('SELECT * FROM messages WHERE id=?', (item.row_id,)).mappings().one()
        conn.exec_driver_sql("UPDATE message_revision_heads SET freeze_delivery_id='reply' WHERE session_id='ses_main'")
    await persist_agent_message_async(bot, 'result', 'display', existing_row_id=item.row_id,
                                      quick_replies=['Yes', 'No'], final_reply=True)
    head = _head(engine)
    assert (head['message_id'], head['revision'], head['freeze_delivery_id']) == (item.row_id, 1, 'reply')
    with engine.connect() as conn:
        row = conn.exec_driver_sql('SELECT * FROM messages WHERE id=?', (item.row_id,)).mappings().one()
        for key in ('created_at', 'delivered_at', 'read_at', 'context_seq'):
            assert before[key] == row[key]
        body = json.loads(row['content_json'])
        assert body.pop('model') == json.loads(before['content_json'])['model']
        assert row['content_text'] == 'display'
        assert body == {'kind': 'result', 'revision': 1, 'withdrawn': False,
                        'revised_at': None, 'quick_replies': ['Yes', 'No']}
        snapshot = conn.exec_driver_sql('SELECT display_json FROM message_revisions').scalar_one()
        assert json.loads(snapshot) == {**body, 'text': 'display'}
    _put(engine, False)
    published = []
    monkeypatch.setattr('core.message_mirror._publish_event', lambda topic, *_: published.append(topic))
    assert await persist_agent_message_async(bot, 'result', 'replay', existing_row_id=item.row_id) is None
    assert 'inbox.session.updated' not in published
    with engine.connect() as conn:
        visible = messages_service.get_message(conn, item.row_id)
        assert visible['text'] == 'display'
        assert 'revision' not in visible['content']
        assert conn.exec_driver_sql('SELECT count(*) FROM message_revisions').scalar_one() == 1


async def test_unsupported_speech_closes_without_falling_back_or_editing_an_im_result(bot):
    engine = get_cached_sqlite_engine()
    _put(engine, True)
    store = SQLiteTranscriptStore(engine)
    older = await store.append_response('ses_main', _assistant('older'), final=True)
    for reason, text, kwargs in [
        ('attachment', 'see file', {'has_files': True}),
        ('media', '![photo](/api/media/one)', {}),
        ('card', 'a card', {'metadata': {'card': {'kind': 'summary'}}}),
        ('vault_marker', 'a request', {'has_secrets': True}),
        (None, 'not final', {'final_reply': False}),
    ]:
        row = await persist_agent_message_async(bot, 'result', text, **{'final_reply': True, **kwargs})
        blocked = _head(engine)
        assert blocked['message_id'] == row['id'] and blocked['state'] == 'unsupported'
        assert blocked['reason'] == reason and blocked['revision'] is None
    await persist_agent_message_async(bot, 'result', 'older', existing_row_id=older.row_id, final_reply=True)
    assert _head(engine) == blocked
    bot.platform_specific['bot_im_origins'] = [{'platform': 'slack'}]
    await persist_agent_message_async(bot, 'result', 'via IM', final_reply=True)
    assert _head(engine)['state'] == 'unsupported'
    with engine.connect() as conn:
        assert not conn.exec_driver_sql('SELECT 1 FROM message_revisions').first()


@pytest.mark.parametrize('path', ['append', 'committed', 'promote'])
@pytest.mark.parametrize('enabled', [False, True])
async def test_mirror_never_announces_a_lost_write_at_any_later_statement(bot, monkeypatch, path, enabled):
    """An optional read can lose the entire transaction before a later statement starts another."""
    from itertools import count
    import sqlite3
    from core.inbox_events import bus

    engine = get_cached_sqlite_engine()
    _put(engine, enabled)
    options = {}
    if path == 'committed':
        item = await SQLiteTranscriptStore(engine).append_response('ses_main', _assistant('model'), final=True)
        options['existing_row_id'] = item.row_id
    elif path == 'promote':
        options['native_message_id'] = 'receipt'
        bot.platform_specific['suppress_delivery'] = True
        assert await persist_agent_message_async(bot, 'result', 'local', metadata={'delivery_suppressed': True}, **options)
        del bot.platform_specific['suppress_delivery']

    effects = []
    monkeypatch.setattr(bus, 'publish', lambda topic, data: effects.append(topic))
    monkeypatch.setattr('core.web_push_notifications.maybe_notify_inbox_message', lambda *_: effects.append('push'))
    text = 'outward reply'

    def arm(conn, cursor, sql, params, *_):
        nonlocal writer
        if writer is None and sql.lstrip().upper().startswith(('INSERT INTO MESSAGES ', 'UPDATE MESSAGES ')) and text in params:
            writer = conn

    def fail(conn, cursor, sql, params, *_):
        nonlocal position, hit
        if conn is writer and not hit:
            position += 1
            if position == target:
                hit = ' '.join(sql.split())[:100]
                conn.connection.driver_connection.rollback()
                raise sqlite3.OperationalError('disk I/O error')

    event.listen(engine, 'after_cursor_execute', arm)
    event.listen(engine, 'before_cursor_execute', fail)
    try:
        # Each rollback leaves the same input for the next attempt. The first
        # target past the last statement must really commit, publish and push.
        for target in count(1):
            writer, position, hit, errors = None, 0, None, []
            _put(engine, enabled)
            row = await persist_agent_message_async(bot, 'result', text, final_reply=True, quick_replies=['Yes'],
                metadata={'turn_id': 'turn-x'}, error_sink=errors, **options)
            with engine.connect() as conn:
                stored = conn.exec_driver_sql('SELECT id FROM messages WHERE content_text=?', (text,)).scalar_one_or_none()
            assert writer is not None and position
            if not hit:
                assert not errors and stored == row['id']
                assert 'message.new' in effects and 'inbox.session.updated' in effects and 'push' in effects
                break
            assert stored is None and row is None and errors and not effects, (target, hit, effects)
    finally:
        event.remove(engine, 'after_cursor_execute', arm)
        event.remove(engine, 'before_cursor_execute', fail)


async def test_native_promotion_and_retries_do_not_replace_a_newer_head_or_reset_buttons(bot):
    engine = get_cached_sqlite_engine()
    _put(engine, True)
    native = {'native_message_id': 'receipt', 'final_reply': True}
    bot.platform_specific['suppress_delivery'] = True
    local = await persist_agent_message_async(bot, 'result', 'local', metadata={'delivery_suppressed': True}, **native)
    assert not _head(engine)
    del bot.platform_specific['suppress_delivery']
    receipt = await persist_agent_message_async(bot, 'result', 'sent', quick_replies=['Yes'], **native)
    assert receipt['id'] == local['id'] and _head(engine)['message_id'] == local['id']
    with engine.begin() as conn:
        assert messages_service.set_quick_reply_chosen(conn, 'ses_main', receipt['id'], 'Yes')
        messages_service.mark_session_read(conn, 'ses_main')
    await persist_agent_message_async(bot, 'assistant', 'internal')
    await persist_agent_message_async(bot, 'toolcall', 'step')
    assert _head(engine)['message_id'] == receipt['id']
    newer = await persist_agent_message_async(bot, 'notify', 'newer')
    assert await persist_agent_message_async(bot, 'result', 'replayed', **native) is None
    assert _head(engine)['message_id'] == newer['id']
    with engine.connect() as conn:
        assert messages_service.get_quick_reply_chosen(conn, 'ses_main', receipt['id']) == 'Yes'
        assert conn.exec_driver_sql('SELECT count(*) FROM message_revisions').scalar_one() == 1


async def test_a_chat_held_back_has_no_head_and_reenable_never_reopens_pending(bot, tmp_path):
    from tests.test_ui_session_stream import _make_session

    engine = get_cached_sqlite_engine()
    _put(engine, True)
    _, sid = _make_session(tmp_path)
    ordinary = MessageContext(user_id='owner', channel_id=sid, platform='avibe', platform_specific={'agent_session_id': sid})
    row = await persist_agent_message_async(ordinary, 'result', 'dispatcher return', final_reply=True)
    assert row['session_id'] == sid
    with engine.connect() as conn:
        assert not conn.exec_driver_sql('SELECT 1 FROM message_revision_heads').first()
    item = await SQLiteTranscriptStore(engine).append_response('ses_main', _assistant('one'), final=True)
    old = _head(engine)
    _put(engine, False)
    _put(engine, True)
    await persist_agent_message_async(bot, 'result', 'one', existing_row_id=item.row_id, final_reply=True)
    assert _head(engine) == old
    # What a Session says is its own to change, whatever Agent it has at the time (Product, 2026-12-27).
    bot.platform_specific['resolved_vibe_agent'] = {'id': 'another'}
    row = await persist_agent_message_async(bot, 'result', 'different Agent', final_reply=True)
    head = _head(engine)
    assert head['message_id'] == row['id'] and head['state'] == 'live' and head['author_agent_id'] == 'another'
    assert head['generation'] != old['generation']


async def test_dispatcher_records_only_the_final_and_preserves_its_button_block(bot, monkeypatch):
    from core.message_output import MessageOutput
    from tests.test_message_dispatcher_turn_end import _Controller

    engine = get_cached_sqlite_engine()
    _put(engine, True)
    controller = _Controller('avibe')
    controller.config.reply_enhancements = True
    monkeypatch.setattr('core.web_push_notifications.maybe_notify_inbox_message', lambda *_: None)
    await controller.emit_agent_message(bot, 'result', 'not yet final', output=MessageOutput(completes_turn=False))
    assert _head(engine)['state'] == 'unsupported'
    item = await SQLiteTranscriptStore(engine).append_response('ses_main', _assistant('model'), final=True)
    await controller.emit_agent_message(bot, 'result', 'Ready?\n---\n[Yes] | [No]',
                                        output=MessageOutput(completes_turn=True, persisted_row_id=item.row_id))
    assert _head(engine)['revision'] == 1
    with engine.connect() as conn:
        snapshot = json.loads(conn.exec_driver_sql('SELECT display_json FROM message_revisions').scalar_one())
        assert snapshot['quick_replies'] == ['Yes', 'No'] and snapshot['text'] == 'Ready?'


@pytest.mark.parametrize('platform,metadata', [
    ('slack', {}),
    ('avibe', {'scheduled_provenance': {'platform_specific': {'im_origin': {'platform': 'slack'}}}}),
    ('avibe', {'merged_harness_sources': [{}, {'im_origin': {'platform': 'slack'}}]}),
])
async def test_web_turn_steered_by_im_is_not_editable_after_its_delivery_snapshot_is_gone(bot, platform, metadata):
    from storage import message_deliveries as deliveries
    from tests.test_bot_user_delivery import _start_active_turn

    engine = get_cached_sqlite_engine()
    _put(engine, True)
    turn = _start_active_turn(engine, 'ses_main', backend='vibey')
    with engine.begin() as conn:
        snapshot = deliveries.message_snapshot(scope_id=None, session_id='ses_main', platform=platform,
                                               author='user', source='harness', text='steer', metadata=metadata)
        deliveries.insert_delivery(conn, delivery_id='steer', session_id='ses_main', state='steering',
                                   priority='p1', snapshot=snapshot, dispatch_text='steer', current_attempt_id='a',
                                   current_attempt_kind='steer', current_target_turn_id=turn,
                                   current_expected_native_turn_id='native-turn')
        accepted = deliveries.materialize_acceptance(conn, delivery_id='steer', expected_attempt_id='a',
                                                     turn_id=turn, evidence={'kind': 'test'})
        assert accepted['snapshot_json'] is None
    await persist_agent_message_async(bot, 'result', 'mixed', final_reply=True, metadata={'turn_id': turn})
    assert _head(engine)['state'] == 'unsupported'


async def test_promoted_silent_error_closes_only_earlier_replies(bot):
    engine = get_cached_sqlite_engine()
    _put(engine, True)
    store = SQLiteTranscriptStore(engine)
    await persist_agent_message_async(bot, 'result', 'first', final_reply=True)
    silent = await store.append_response('ses_main', _assistant(''), final=True, replied=True)
    assert _head(engine)['state'] == 'live'
    await persist_agent_message_async(bot, 'error', 'failed', existing_row_id=silent.row_id)
    assert _head(engine)['state'] == 'unsupported'
    delayed = await store.append_response('ses_main', _assistant(''), final=True, replied=True)
    newer = await persist_agent_message_async(bot, 'result', 'second', final_reply=True)
    await persist_agent_message_async(bot, 'error', 'delayed', existing_row_id=delayed.row_id)
    assert _head(engine)['message_id'] == newer['id']


@pytest.mark.parametrize('cut', ['reset', 'return'])
async def test_a_context_cut_removes_edit_authority_without_reopening_old_history(bot, cut):
    from storage import context_return, restore_points
    from tests.test_restore_points import _save

    engine = get_cached_sqlite_engine()
    _put(engine, True)
    store = SQLiteTranscriptStore(engine)
    item = await store.append_response('ses_main', _assistant('one'), final=True)
    await persist_agent_message_async(bot, 'result', 'one', existing_row_id=item.row_id, final_reply=True)
    assert _head(engine)['state'] == 'live'
    if cut == 'reset':
        assert (await store.reset_conversation('ses_main', notice='reset'))['changed']
    else:
        with engine.begin() as conn:
            restore_points.set_enabled(conn, True)
        point = _save(engine, 'ses_main')
        await persist_agent_message_async(bot, 'result', 'two', final_reply=True)
        context_return.switch(engine, 'ses_main', point, save_present=False)
    assert _head(engine) is None
    fresh = await persist_agent_message_async(bot, 'result', 'fresh', final_reply=True)
    head = _head(engine)
    assert head['message_id'] == fresh['id'] and head['state'] == 'live'
    assert bool(head['root_event_id']) is (cut == 'return')


def test_reclaiming_an_empty_former_bot_drops_its_dangling_pointer(isolated_state):
    from sqlalchemy import select
    from storage import sessions_service
    from storage.models import agent_sessions, message_revision_heads
    from tests.test_vibey_agent import _insert_session

    with get_cached_sqlite_engine().begin() as conn:
        sid = 'ses_removed'
        _insert_session(conn, sid, None)
        conn.execute(message_revision_heads.insert().values(session_id=sid, message_id='gone', author_agent_id='old',
                                                           generation='old', state='pending'))
        assert sessions_service._delete_agent_session_rows(
            conn, select(agent_sessions.c.id).where(agent_sessions.c.id == sid),
            reclaim_mode=sessions_service.RECLAIM_PAUSE, reclaim_reason=None,
        ) == 1
        assert not conn.execute(select(message_revision_heads).where(message_revision_heads.c.session_id == sid)).first()


async def test_vibey_receipt_plans_and_recovery_ranges_never_walk_history(bot):
    engine = get_cached_sqlite_engine()
    _put(engine, True)
    statements = []

    def capture(conn, cursor, sql, params, *_):
        if (('message_revision_heads h JOIN' in sql
             or 'experimental.topic-list' in params or 'main.agent_events INDEXED BY' in sql
             or 'FROM message_deliveries d' in sql or sql.startswith('SELECT agent_sessions.scope_id, agent_sessions.visibility')
             or 'UPDATE messages SET content_json=json_set' in sql)):
            statements.append((sql, params))

    event.listen(engine, 'before_cursor_execute', capture)
    try:
        item = await SQLiteTranscriptStore(engine).append_response('ses_main', _assistant('one'), final=True)
        await persist_agent_message_async(bot, 'result', 'one', existing_row_id=item.row_id, final_reply=True,
                                          metadata={'turn_id': 'turn'})
        silent = await SQLiteTranscriptStore(engine).append_response('ses_main', _assistant(''), final=True, replied=True)
        await persist_agent_message_async(bot, 'error', 'failed', existing_row_id=silent.row_id)
    finally:
        event.remove(engine, 'before_cursor_execute', capture)
    assert _head(engine)['state'] == 'unsupported'
    statements.extend([
        ('SELECT display_json FROM message_revisions WHERE message_id=? AND revision=?', (item.row_id, 1)),
        ('SELECT receipt_json FROM message_revisions WHERE op_key=?', ('op',)),
        ('SELECT * FROM message_revision_splits WHERE delivery_id=?', ('d',)),
        ('SELECT * FROM message_revision_splits WHERE state=? ORDER BY delivery_id LIMIT 10', ('pending',)),
        ('SELECT * FROM message_revision_heads WHERE revising_until<=? ORDER BY revising_until,session_id LIMIT 10', ('now',)),
    ])
    plans = []
    with engine.connect() as conn:
        for sql, params in statements:
            plan = [r[3] for r in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, params)]
            assert not any('SCAN ' in step or 'TEMP B-TREE' in step for step in plan), plan
            plans.extend(plan)
    for key in ('state_meta', 'agent_sessions', 'ix_agent_events_session_type_context_seq',
                'messages', 'message_revision_heads', 'message_revisions',
                'ix_message_deliveries_current_target_turn', 'ix_message_revision_splits_pending', 'ix_message_revision_heads_expiry'):
        assert any('SEARCH ' in step and key in step for step in plans), plans
    # Both the full and the partial UNIQUE index begin with turn_id.
    assert any('SEARCH d ' in step and '(turn_id=?)' in step for step in plans), plans
