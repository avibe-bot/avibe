"""Controller-side room mutations: command authority, receipt and display are one write."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from core.handlers.cli_requests import _command_arguments
from core.message_mirror import persist_agent_message_async
from storage import message_deliveries as deliveries
from storage.db import get_cached_sqlite_engine
from tests.test_revise_latest import _head, _put, bot, isolated_state  # noqa: F401
from tests.test_revision_owner import SID, _accept, _post, queue  # noqa: F401


def _call(engine, ref, text=None, *, session=SID):
    from core.handlers.room_revisions import room_operation

    verb = 'withdraw' if text is None else 'rewrite'
    data = dict(command='room', room_command=verb, ref=ref)
    if text is not None:
        data['text'] = text
    args = _command_arguments(f'room.{verb}', ('room', verb), data)
    env = {'AVIBE_SESSION_ID': session} if session else {}
    stores = SimpleNamespace(session_engine=engine, reply_enhancements=True)
    return room_operation(args, SimpleNamespace(caller_env=env, stores=stores))


def _start(engine, *, platform='avibe', metadata=None, did='wake'):
    with engine.begin() as conn:
        snapshot = deliveries.message_snapshot(scope_id=None, session_id=SID, platform=platform, author='harness',
                                               source='harness', message_type='harness', text='wake', metadata=metadata or {})
        deliveries.insert_delivery(conn, delivery_id=did, session_id=SID, state='queued', priority='p1',
                                   snapshot=snapshot, dispatch_text='wake')
        return _accept(conn, [did])


@pytest.fixture
async def live(bot):
    engine = get_cached_sqlite_engine()
    _put(engine, True)
    row = await persist_agent_message_async(bot, 'result', 'original', quick_replies=['old'], final_reply=True)
    return engine, row['id']


def _row(engine, mid):
    with engine.connect() as conn:
        row = conn.exec_driver_sql('SELECT * FROM messages WHERE id=?', (mid,)).mappings().one()
    return {**row, 'content': json.loads(row['content_json'])}


async def test_private_harness_wake_can_change_main_chat_without_an_offer(live):
    """An old private wake lacks im_origin, unlike a human topic input."""
    engine, mid = live
    did = deliveries.TOPIC_INPUT + deliveries.new_delivery_id()
    turn = _start(engine, did=did, metadata={'scheduled_provenance': {'platform_specific': {'task_trigger_kind': 'task'}}})
    prepared = await _start_facts(engine, turn)
    assert prepared.room_ref is None
    assert _call(engine, f'{mid}@1', 'private')['changed']
    assert _row(engine, mid)['content_text'] == 'private'


async def test_marked_wake_omits_an_otherwise_available_offer(live):
    engine, mid = live
    turn = _start(engine, metadata={'scheduled_provenance': {'platform_specific': {'task_trigger_kind': 'task'}}})
    assert (await _start_facts(engine, turn)).room_ref == f'{mid}@1'
    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE session_turns SET terminal_evidence_json=? WHERE id=?',
                             ('{"speaks_by_send":true}', turn))
    assert (await _start_facts(engine, turn)).room_ref is None


async def test_command_serializes_rewrites_and_replays_only_the_matching_receipt(live):
    """Two different replacements of the same base must not both win or notify twice."""
    engine, mid = live
    _start(engine)
    before = _row(engine, mid)
    base = f'{mid}@1'
    inputs = ('first\n\n---\n[new]', 'second')
    answers = await asyncio.gather(*(asyncio.to_thread(_call, engine, base, text) for text in inputs))
    winner, = [i for i, result in enumerate(answers) if result['ok']]
    assert answers[winner] == dict(ok=True, changed=True, ref=f'{mid}@2', withdrawn=False)
    assert answers[1-winner]['code'] == 'stale' and answers[1-winner]['current_ref'] == f'{mid}@2'
    row = _row(engine, mid)
    assert row['content_text'] == ('first', 'second')[winner]
    assert 'text' not in row['content']
    assert row['content'].get('quick_replies') == (['new'], None)[winner]
    for key in ('id', 'created_at', 'context_seq', 'delivered_at', 'read_at', 'metadata_json'):
        assert row[key] == before[key]
    assert row['content'].get('model') == before['content'].get('model')
    assert _call(engine, base, inputs[winner]) == dict(ok=True, changed=False, replayed=True, ref=f'{mid}@2', withdrawn=False)
    assert _call(engine, f'{mid}@3', 'future')['code'] == 'invalid_request'
    assert _head(engine)['revision'] == 2


async def test_withdrawal_consumes_unread_once_and_no_command_reopens_it(live):
    engine, mid = live
    _start(engine)
    assert _row(engine, mid)['read_at'] is None
    result = _call(engine, f'{mid}@1')
    assert result == dict(ok=True, changed=True, ref=f'{mid}@2', withdrawn=True)
    after = _row(engine, mid)
    assert after['content_text'] == '' and 'text' not in after['content']
    assert after['read_at'] and after['content']['withdrawn'] and after['content']['revised_at']
    assert not after['content'].get('quick_replies')
    assert _call(engine, f'{mid}@1') == {**result, 'changed': False, 'replayed': True}
    assert _call(engine, f'{mid}@2')['code'] == _call(engine, f'{mid}@2', 'again')['code'] == 'superseded'
    assert _row(engine, mid) == after


async def test_owner_reservation_beats_new_edit_but_not_replay(live, queue):
    """Real rewrite + stale Web reservation, before any human row exists."""
    engine, mid = live
    _start(engine)
    assert _call(engine, f'{mid}@1', 'latest')['changed']
    assert (await asyncio.to_thread(_post, mid, held=1)).status_code == 202
    assert _call(engine, f'{mid}@2', 'late')['code'] == 'frozen'
    assert _call(engine, f'{mid}@1', 'latest')['replayed']
    row = _row(engine, mid)
    assert (row['content_text'], row['content']['revision'], row['content']['quick_replies']) == ('original', 3, ['old'])
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT state,newer_revision FROM message_revision_splits WHERE delivery_id=?',
                                    (queue[0],)).one() == ('pending', 2)


async def test_controller_follows_topic_switch_written_by_another_engine(bot):
    from storage.db import create_sqlite_engine

    engine = get_cached_sqlite_engine()
    ui = create_sqlite_engine()
    try:
        assert ui is not engine
        await persist_agent_message_async(bot, 'result', 'while off', final_reply=True)
        _put(ui, True)
        row = await persist_agent_message_async(bot, 'result', 'original', final_reply=True)
        ref = row['id'] + '@1'
        assert _head(engine)['message_id'] == row['id']
        turn = _start(engine, metadata={'scheduled_provenance': {'platform_specific': {'task_trigger_kind': 'task'}}})
        on = await _start_facts(engine, turn)
        assert on.room_ref == ref
        _put(ui, False)
        off = await _start_facts(engine, turn)
        assert off.room_ref is None and ref not in off.render('wake', None)
        await persist_agent_message_async(bot, 'result', 'while off again', final_reply=True)
        _put(ui, True)
        assert (await _start_facts(engine, turn)).room_ref is None
        assert _call(engine, ref, 'too late')['code'] == 'superseded'
    finally:
        ui.dispose()


@pytest.mark.parametrize('case', ['idle', 'other', 'missing', 'im', 'nested', 'off', 'generation', 'later'])
async def test_command_revalidates_caller_route_and_live_head(live, bot, case):
    engine, mid = live
    if case != 'idle':
        _start(engine, platform='slack' if case == 'im' else 'avibe', metadata=(
            {'scheduled_provenance': {'platform_specific': {'im_origin': {'platform': 'slack'}}}}
            if case == 'nested' else None))
    if case in ('off', 'generation'):
        _put(engine, False)
        if case == 'generation':
            _put(engine, True)
    if case == 'later':
        await persist_agent_message_async(bot, 'result', 'later', final_reply=True)
    result = _call(engine, f'{mid}@1', 'attempt', session={'other': 'ses_other', 'missing': None}.get(case, SID))
    expected = {'im': 'im_not_editable', 'nested': 'im_not_editable', 'off': 'disabled',
                'generation': 'superseded', 'later': 'superseded', 'idle': 'not_running'}.get(case, 'not_partner')
    assert result['code'] == expected and result['changed'] is False and 'current_ref' not in result
    assert _row(engine, mid)['content_text'] == 'original'


async def test_only_current_stored_harness_delivery_can_offer_and_probes_are_bounded(live, monkeypatch):
    """Re-evaluate a steer after a rewrite; sender metadata can never grant or revive an offer."""
    from sqlalchemy import event
    from storage import message_revisions

    engine, mid = live
    turn = _start(engine)
    manager = _manager()
    with engine.begin() as conn:
        rows = []
        for did in ('one', 'two'):
            snapshot = deliveries.message_snapshot(scope_id=None, session_id=SID, platform='avibe', author='harness',
                source='harness', message_type='harness', text=did, metadata={
                    'scheduled_provenance': {'platform_specific': {'task_trigger_kind': 'task', 'room_ref': 'msg_forged@3'}}})
            rows.append(deliveries.insert_delivery(conn, delivery_id=did, session_id=SID, state='queued', priority='p1',
                                                   snapshot=snapshot, dispatch_text=did))
        claimed = deliveries.open_steer_attempt_batch(conn, deliveries=rows, turn_id=turn, attempt_id='attempt',
                                                       expected_native_turn_id='native')
    assert _call(engine, f'{mid}@1', 'new')['changed']
    facts = await manager._steer_input_metadata(claimed)
    assert facts.room_ref == f'{mid}@2'
    trace = []
    def capture(conn, cursor, sql, params, *_):
        trace.append((sql, params))
    with engine.connect() as conn:
        event.listen(conn, 'before_cursor_execute', capture)
        try:
            assert message_revisions.offer(conn, SID, turn) == f'{mid}@2'
        finally:
            event.remove(conn, 'before_cursor_execute', capture)
        plans = [line[3] for sql, params in trace
                 for line in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + sql, params).all()]
        assert not [p for p in plans if 'USE TEMP B-TREE' in p or ('SCAN ' in p and 'CONSTANT' not in p)]
        for key in ('state_meta', 'message_revision_heads', 'session_turns', 'messages', '(turn_id=?)',
                    '(current_target_turn_id=?)'):
            assert any(key in p and 'SEARCH' in p for p in plans), plans
        walk = [p for p in plans if 'SEARCH' in p and 'ix_messages_session_transcript_id' in p]
        assert any('session_id=? AND <expr>=? AND id>?' in p for p in walk), plans
        assert any('session_id=? AND <expr>>?' in p for p in walk), plans
        assert len(trace) == 8 and 'ix_messages_session_transcript_id' in trace[-1][0]
    with monkeypatch.context() as patch:
        def lost(*args):
            raise RuntimeError('optional read')
        patch.setattr(message_revisions, 'writer_generation', lost)
        assert (await manager._steer_input_metadata(claimed)).room_ref is None
    assert _call(engine, f'{mid}@2')['withdrawn']
    assert (await manager._steer_input_metadata(claimed)).room_ref is None
    _put(engine, False)
    assert (await manager._steer_input_metadata(claimed)).room_ref is None


def _reserve_show(kind):
    from core.show_session_events import ShowSessionEventStore

    store = ShowSessionEventStore()
    try:
        request = ({'type': 'human.annotation.created', 'annotation': {
            'intent': 'question', 'comment': 'question', 'dispatch': True,
            'anchor': {'kind': 'text-range', 'selector': '#part', 'textQuote': 'part'}}}
            if kind == 'comment' else {'type': 'human.intent.submitted', 'payload': {
                'component': 'decision', 'intent': 'choose', 'value': 'B', 'dispatch': True}})
        return store.append(SID, request, reserve_dispatch=True)['delivery']['id']
    finally:
        store.close()


@pytest.mark.parametrize('kind', ['comment', 'button', 'person_above_result'])
async def test_person_input_suppresses_the_offer_even_when_the_head_is_live(live, bot, queue, kind):
    """The Turn check still catches a callback after a new result *below* the person's input."""
    from storage import message_revisions

    engine, mid = live
    if kind == 'person_above_result':
        assert (await asyncio.to_thread(_post, mid, held=1)).status_code == 202
        with engine.begin() as conn:
            turn = _accept(conn, queue)
        new = await persist_agent_message_async(bot, 'result', 'later', final_reply=True)
        mid = new['id']
        with engine.begin() as conn:
            assert message_revisions.offer(conn, SID, turn) is None
            snapshot = deliveries.message_snapshot(scope_id=None, session_id=SID, platform='avibe', author='harness',
                source='harness', message_type='harness', text='callback', metadata={
                    'scheduled_provenance': {'platform_specific': {'task_trigger_kind': 'callback'}}})
            row = deliveries.insert_delivery(conn, delivery_id='callback', session_id=SID, priority='p1',
                                             state='queued', snapshot=snapshot, dispatch_text='callback')
    else:
        turn = _start(engine, metadata={'scheduled_provenance': {'platform_specific': {'task_trigger_kind': 'task'}}})
        assert (await _start_facts(engine, turn)).room_ref == f'{mid}@1'
        did = _reserve_show(kind)
        with engine.connect() as conn:
            row = deliveries.get_delivery(conn, did)
            assert message_revisions.offer(conn, SID, turn) == f'{mid}@1'
        assert deliveries.scheduled_delivery_provenance(deliveries.delivery_payload(row)) is None
    with engine.begin() as conn:
        claimed = deliveries.open_steer_attempt_batch(conn, deliveries=[row], turn_id=turn, attempt_id='attempt',
                                                       expected_native_turn_id='native')
    assert _head(engine)['message_id'] == mid and not _head(engine)['freeze_delivery_id']
    assert (await _manager()._steer_input_metadata(claimed)).room_ref is None


@pytest.mark.parametrize('kind', ['queued', 'member', 'im', 'merged_im', 'topic', 'partner_topic', 'comment', 'button', 'harness'])
async def test_next_task_after_silent_turn_respects_people_below_the_result(live, bot, queue, kind):
    """A new Turn has no person or IM route of its own. Acceptance order, not submission, settles the display."""
    from core.im_input import admit_room_input

    engine, mid = live
    if kind == 'queued':
        assert (await asyncio.to_thread(_post, mid, held=1)).status_code == 202
        mid = (await persist_agent_message_async(bot, 'result', 'later', final_reply=True))['id']
        ids = queue
    elif kind in ('button', 'comment'):
        ids = [_reserve_show(kind)]
    else:
        ids = []
    with engine.begin() as conn:
        if kind in ('member', 'harness', 'merged_im'):
            author = 'user' if kind == 'member' else 'harness'
            snapshot = deliveries.message_snapshot(scope_id=None, session_id=SID, platform='avibe', author=author,
                source=author, author_id='other' if kind == 'member' else None, message_type=author, text='first')
            deliveries.insert_delivery(conn, delivery_id='first', session_id=SID, state='queued', priority='p1',
                                       snapshot=snapshot, dispatch_text='first')
            ids.append('first')
        if kind == 'partner_topic':
            from core.topics import admit_owner_input
            ids.append(admit_owner_input(conn, SID, 'top23456789ab', 'avibe::channel::top23456789ab',
                                         'private', 'external', 'words')['id'])
        if kind in ('im', 'merged_im', 'topic'):
            topic = kind == 'topic'
            origin = {'platform': 'avibe' if topic else 'slack', 'sender_id': 'owner' if topic else 'member',
                      'room': 'channel', 'message_id': 'external', 'role': 'admin', 'is_reply': False, 'body_chars': 5}
            ids.append(admit_room_input(conn, SID, origin, 'external', 'words', 'room', owner_topic=topic).delivery['id'])
        turn = _accept(conn, ids)
        if kind == 'partner_topic':
            from storage import message_revisions
            assert message_revisions.web_only(conn, SID, turn, require_input=True)
            assert not message_revisions.offer(conn, SID, turn)
        assert deliveries.terminalize_turn(conn, turn, outcome='completed', settled_by='terminal_result',
                                           evidence_kind='terminal_result')['changed']
    assert _head(engine)['message_id'] == mid and not _head(engine)['freeze_delivery_id']
    task = _start(engine, metadata={'scheduled_provenance': {'platform_specific': {'task_trigger_kind': 'task'}}})
    ref = f'{mid}@1'
    offer = (await _start_facts(engine, task)).room_ref
    result = _call(engine, ref, 'new')
    if kind in ('harness', 'partner_topic'):
        assert offer == ref and result['changed']
    else:
        assert (offer, result.get('code')) == (None, 'superseded')
        assert _call(engine, ref)['code'] == 'superseded' and _head(engine)['revision'] == 1


async def test_discarded_person_with_later_display_time_does_not_close_the_new_branch(live, bot):
    from storage import context_return, messages_service, restore_points
    from tests.test_restore_points import _save

    engine, _ = live
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
    point = _save(engine, SID)
    with engine.begin() as conn:
        messages_service.append(conn, scope_id=None, session_id=SID, platform='avibe', author='user', source='user',
                                text='discarded', delivered_at='2099-01-01T00:00:00+00:00')
    context_return.switch(engine, SID, point, save_present=False)
    mid = (await persist_agent_message_async(bot, 'result', 'fresh', final_reply=True))['id']
    task = _start(engine, metadata={'scheduled_provenance': {'platform_specific': {'task_trigger_kind': 'task'}}})
    assert (await _start_facts(engine, task)).room_ref == f'{mid}@1'
    assert _call(engine, f'{mid}@1', 'new')['changed']
    with engine.begin() as conn:
        messages_service.append(conn, scope_id=None, session_id=SID, platform='avibe', author='user', source='user',
                                text='on the current branch')
    assert _call(engine, f'{mid}@2')['code'] == 'superseded'


async def test_more_than_500_raw_rows_closes_even_a_harness_only_tail(live):
    from storage import message_revisions

    engine, mid = live
    turn = _start(engine)
    with engine.begin() as conn:
        # The Task itself is row 500. Tie the others with the result to exercise the id range.
        insert = '''INSERT INTO messages(id,session_id,platform,author,type,source,created_at,updated_at,content_json,metadata_json)
            SELECT ?,session_id,platform,'harness','harness','harness',coalesce(delivered_at,created_at),updated_at,'{}','{}'
            FROM messages WHERE id=?'''
        conn.exec_driver_sql(insert, [(f'{mid}_{n}', mid) for n in range(499)])
        assert message_revisions.offer(conn, SID, turn) == f'{mid}@1'
    assert _call(engine, f'{mid}@1', 'allowed')['changed']
    with engine.begin() as conn:
        conn.exec_driver_sql(insert, (f'{mid}_last', mid))
        assert message_revisions.offer(conn, SID, turn) is None
        # Even non-transcript rows count towards the bound, and the SQL
        # itself stops at the overflow marker, not just the Python loop.
        conn.exec_driver_sql("UPDATE messages SET type='assistant',author='agent' WHERE id=?", (f'{mid}_last',))
        assert message_revisions.offer(conn, SID, turn) is None
        conn.exec_driver_sql(insert, (f'{mid}_extra', mid))
        at = message_revisions.display_target(conn, SID, mid).displayed_at
        assert len(conn.exec_driver_sql(message_revisions._WALK, (SID, at, mid, SID, at)).all()) == 501
    assert _call(engine, f'{mid}@2')['code'] == 'superseded'


def _manager():
    from core.session_turns import SessionTurnManager
    from modules.im import MessageContext
    from tests.test_im_input import _prepare

    manager = SessionTurnManager(SimpleNamespace(), build_context=lambda sid: MessageContext('owner', sid, 'avibe'))
    _prepare(manager)
    return manager


async def _start_facts(engine, turn):
    manager = _manager()
    with engine.connect() as conn:
        inputs = deliveries.initial_deliveries_for_turn(conn, turn)
        row = deliveries.get_turn(conn, turn)
    context = manager._delivery_context(SID)
    manager._prepare_turn_dispatch(context, row, inputs)
    return await manager.controller.message_handler.prepare_input_metadata(context, human=False)


def _continue(conn, turn):
    from storage import quota_continuations as quota
    from tests.test_quota_continuation import _evidence

    assert deliveries.terminalize_turn(conn, turn, outcome='failed', settled_by='result',
                                       evidence_kind='terminal_result', evidence=_evidence(backend='vibey'))['changed']
    owner = quota.pending(conn, SID)
    assert owner and [event['cut_turn_id'] for event in quota.cuts(owner)] == [turn]
    rendered = quota.render(conn, owner, 'en')
    trial = deliveries.new_turn_id()
    deliveries.claim_start_batch(conn, turn_id=trial, session_id=SID, backend='vibey',
                                 deliveries=[{**owner, **rendered}], dispatch_text=rendered['dispatch_text'])
    return trial


def _activate(conn, trial):
    assert deliveries.bind_native_start(conn, trial, expected_version=deliveries.get_turn(conn, trial)['version'],
                                        runtime_key='runtime', runtime_turn_id=trial, native_turn_id='native')
    accepted, = deliveries.materialize_start_acceptance(conn, turn_id=trial, evidence={'kind': 'test'})
    assert accepted['snapshot_json'] is None
    return accepted


@pytest.mark.parametrize('text', ['replacement', None], ids=['rewrite', 'withdraw'])
async def test_pending_quota_notice_is_not_an_editable_reply(live, text):
    from storage import messages_service, quota_continuations as quota
    from tests.test_quota_continuation import _evidence

    engine, mid = live
    turn = _start(engine)
    with engine.begin() as conn:
        deliveries.terminalize_turn(conn, turn, outcome='failed', settled_by='result',
                                    evidence_kind='terminal_result', evidence=_evidence(backend='vibey'))
        notice = messages_service.append(conn, session_id=SID, scope_id=None, platform='avibe', author='agent',
            source='agent', message_type='notify', text='failed', metadata={
                'event': 'backend_failure', 'turn_id': turn, 'failure_id': f'turn:{turn}'})
        wait = quota.pending(conn, SID)
        assert wait and wait['state'] == 'queued'

    _start(engine, did='other-task')
    assert _call(engine, f'{mid}@1', text)['changed']
    assert _call(engine, f"{notice['id']}@1", text)['code'] == 'not_yours'
    with engine.connect() as conn:
        assert quota.pending(conn, SID) == wait
        ending = messages_service.get_message(conn, notice['id'], session_id=SID)
        assert ending['content']['quota_continuation']['id'] == wait['id']
        assert 'revision' not in ending['content']


@pytest.mark.parametrize('im,cuts', [(True, 1), (True, 2), (False, 1), (False, 2), (False, 9)])
async def test_quota_cut_inherits_the_input_route_for_offer_command_and_receipt(live, bot, im, cuts):
    """A quota fact has no IM label. Recuts must follow the cut, not just the latest fact."""
    engine, mid = live
    turn = _start(engine, metadata={'scheduled_provenance': {'platform_specific': (
        {'im_origin': {'platform': 'slack'}} if im else {'task_trigger_kind': 'task'})}})
    for _ in range(cuts):
        with engine.begin() as conn:
            turn = _continue(conn, turn)
        claimed = await _start_facts(engine, turn)
        with engine.begin() as conn:
            accepted = _activate(conn, turn)
    eligible = not im and cuts <= 8
    expected = f'{mid}@1' if eligible else None
    recovered = await _start_facts(engine, turn)
    assert claimed.room_ref == recovered.room_ref == expected
    assert 'room_ref' not in str(accepted)
    result = _call(engine, f'{mid}@1', 'new')
    assert (result.get('code'), result['changed']) == (None if eligible else 'im_not_editable', eligible)
    await persist_agent_message_async(bot, 'result', 'later', final_reply=True, metadata={'turn_id': turn})
    assert _head(engine)['state'] == ('live' if eligible else 'unsupported')


@pytest.mark.parametrize('damage', ['missing', 'malformed'])
async def test_unverifiable_quota_path_is_never_web_authority(live, damage):
    """A missing or unreadable edge cannot leave a continuation holding Web authority."""
    engine, mid = live
    turn = _start(engine)
    with engine.begin() as conn:
        trial = _continue(conn, turn)
        accepted = _activate(conn, trial)
        history = json.loads(accepted['delivery_history_json'])
        cut, = [e for e in history['events'] if e.get('kind') == 'quota_continuation']
        cut['cut_turn_id'] = {'missing': 'absent', 'malformed': []}[damage]
        conn.exec_driver_sql('UPDATE message_deliveries SET delivery_history_json=? WHERE id=?',
                             (json.dumps(history), accepted['id']))
    assert (await _start_facts(engine, trial)).room_ref is None
    assert _call(engine, f'{mid}@1', 'edit')['code'] == 'im_not_editable'


@pytest.mark.parametrize('path', ['cycle', 'direct_first', 'direct_last'])
async def test_check_each_reachable_web_turn_once(live, path):
    """A joined wait can name both an earlier cut and a re-cut of it, in either order."""
    engine, mid = live
    root = _start(engine)
    with engine.begin() as conn:
        via = _continue(conn, root)
        _activate(conn, via)
        trial = _continue(conn, via)
        accepted = _activate(conn, trial)
        history = json.loads(accepted['delivery_history_json'])
        cut, = [e for e in history['events'] if e.get('kind') == 'quota_continuation']
        other = {**cut, 'cut_turn_id': trial if path == 'cycle' else root}
        history['events'].insert(0 if path == 'direct_first' else len(history['events']), other)
        conn.exec_driver_sql('UPDATE message_deliveries SET delivery_history_json=? WHERE id=?',
                             (json.dumps(history), accepted['id']))
    assert (await _start_facts(engine, trial)).room_ref == f'{mid}@1'
    assert _call(engine, f'{mid}@1', 'edit')['changed']


@pytest.mark.parametrize('path', ['stopped', 'outage', 'restart', 'refused', 'retry_wake', 'retry_fact'])
async def test_im_route_survives_carry_requeue_and_failure_retry(live, path):
    """A new Delivery or Turn must not erase IM provenance, including on a retry fact."""
    from storage import messages_service
    from tests.backend_failure_retry_helpers import reserve_failure_retry

    engine, mid = live
    fact = path == 'retry_fact'
    turn = _start(engine)
    with engine.begin() as conn:
        snapshot = deliveries.message_snapshot(scope_id=None, session_id=SID, platform='avibe', author='harness',
            source='harness', message_type='harness', text='other', metadata={
                'scheduled_provenance': {'platform_specific': {'im_origin': {'platform': 'slack'}}}})
        if fact:
            # An initiating IM request is not carried on an ordinary failure.
            # Retry gets only a continuation fact, without the room's origin.
            deliveries.terminalize_turn(conn, turn, outcome='failed', settled_by='result', evidence_kind='test')
            row = deliveries.insert_delivery(conn, delivery_id='other', session_id=SID, state='queued', priority='p1',
                                             snapshot=snapshot, dispatch_text='other')
            turn = deliveries.new_turn_id()
            deliveries.claim_start_batch(conn, turn_id=turn, session_id=SID, backend='vibey',
                                         deliveries=[row], dispatch_text='other')
            _activate(conn, turn)
        else:
            row = deliveries.insert_delivery(conn, delivery_id='other', session_id=SID, state='steering', priority='p1',
                snapshot=snapshot, dispatch_text='other', current_attempt_id='a', current_attempt_kind='steer',
                current_target_turn_id=turn, current_expected_native_turn_id='native')
        if path == 'refused':
            row = deliveries.record_definitive_attempt(conn, row['id'], expected_version=row['version'],
                expected_states=('steering',), outcome='refused', next_state='queued')
        elif not fact:
            deliveries.materialize_acceptance(conn, delivery_id='other', expected_attempt_id='a',
                                               turn_id=turn, evidence={'kind': 'test'})
        stopped = path == 'stopped'
        evidence = {'output_provenance': {'unprocessed_model_route_failure': True}} if path == 'outage' else {}
        deliveries.terminalize_turn(conn, turn, outcome='canceled' if stopped else 'failed',
            settled_by='stopped' if stopped else 'result', evidence_kind='runtime_gone' if path == 'restart' else 'terminal_result',
            evidence=evidence)
        if path == 'retry_wake' or fact:
            notice = messages_service.append(conn, scope_id=None, session_id=SID, platform='avibe', author='agent',
                source='agent', message_type='notify', text='failed', metadata={
                    'event': 'backend_failure', 'backend': 'vibey', 'turn_id': turn, 'failure_id': f'turn:{turn}'})
            row = reserve_failure_retry(conn, notice)
            binding = deliveries.failure_retry_binding(row)
            assert binding['source_turn_id'] == turn and bool(binding.get('carry_wake')) != fact
        elif path != 'refused':
            row = deliveries.get_delivery(conn, 'other~carry')
            assert deliveries.turn_carry(row)['source_turn_id'] == turn
        _accept(conn, [row['id']])
    assert _call(engine, f'{mid}@1', 'new')['code'] == 'im_not_editable'


async def test_named_operations_have_closed_inputs_and_replay_after_turn_end(live):
    """Exercise the service registry, not just the client double or the handler in isolation."""
    import time
    from core.control_requests import ControlRequest
    from core.handlers.cli_requests import handle_control_request

    engine, mid = live
    turn = _start(engine)
    controller = SimpleNamespace()

    async def send(verb, *, session=SID, base=1, **extra):
        args = dict(command='room', room_command=verb, ref=f'{mid}@{base}', **extra)
        request = ControlRequest(f'room.{verb}', args, {'AVIBE_SESSION_ID': session}, '', time.time() + 10)
        response = await handle_control_request(controller, request.to_payload())
        return response['payload']

    for verb, extra in [('rewrite', {}), ('rewrite', {'text': 4}), ('rewrite', {'text_file': '-'}),
                        ('withdraw', {'session_id': SID}), ('withdraw', {'text': 'ignored'})]:
        assert await send(verb, **extra) == {'ok': False, 'changed': False, 'code': 'invalid_request'}
    first = await send('rewrite', text='next')
    assert first == dict(ok=True, changed=True, ref=f'{mid}@2', withdrawn=False)
    assert (await send('withdraw', base=2))['withdrawn']
    with engine.begin() as conn:
        deliveries.terminalize_turn(conn, turn, outcome='failed', settled_by='result', evidence_kind='test')
    assert await send('rewrite', text='next') == {**first, 'changed': False, 'replayed': True}
    assert (await send('rewrite', text='different'))['code'] == 'not_running'
    assert (await send('rewrite', text='next', session='ses_other'))['code'] == 'not_partner'
    assert _row(engine, mid)['content']['withdrawn']


async def test_reply_setting_at_command_time_controls_button_parsing(live):
    """The CLI has no authority to override the controller's live quick-reply setting."""
    from core.control_requests import new_request
    from core.handlers.cli_requests import handle_control_request

    engine, mid = live
    _start(engine)
    controller = SimpleNamespace(config=SimpleNamespace(reply_enhancements=False))
    text = 'question\n\n---\n[yes]'
    for base, enabled in [(1, False), (2, True)]:
        controller.config.reply_enhancements = enabled
        args = dict(command='room', room_command='rewrite', ref=f'{mid}@{base}', text=text)
        payload = new_request('room.rewrite', args).to_payload()
        payload['caller_env'] = {'AVIBE_SESSION_ID': SID}
        assert (await handle_control_request(controller, payload))['payload']['changed']
        row = _row(engine, mid)
        assert row['content_text'] == ('question' if enabled else text)
        assert 'text' not in row['content']
        assert row['content'].get('quick_replies') == (['yes'] if enabled else None)


@pytest.mark.parametrize('text', ['\t\x00\x01\x7f\u200b\u200e\u2066 ', '<silent>hidden</silent>\n---\n[yes]'])
async def test_no_display_content_after_removing_controls_or_silent_blocks(live, text):
    engine, mid = live
    _start(engine)
    assert _call(engine, f'{mid}@1', text) == dict(ok=False, changed=False, code='invalid_text', reason='empty')
    assert _row(engine, mid)['content_text'] == 'original'


async def test_scope_is_rechecked_even_for_a_committed_receipt(live):
    """Revocation or a foreign target must not become a stale-ref or replay oracle."""
    engine, mid = live
    _start(engine)
    ref = f'{mid}@1'
    assert _call(engine, ref, 'new')['changed']
    assert _call(engine, 'msg_unknown@1', 'new') == dict(ok=False, changed=False, code='not_yours', ref='msg_unknown@1')
    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE agents SET enabled=0 WHERE id=?', (_head(engine)['author_agent_id'],))
    assert _call(engine, ref, 'new') == dict(ok=False, changed=False, code='not_partner', ref=ref)
    assert _call(engine, ref, 'different')['code'] == 'not_partner'


async def test_unsupported_source_never_graduates_by_command(live, bot):
    engine, _ = live
    _start(engine)
    row = await persist_agent_message_async(bot, 'result', 'file', final_reply=True, has_files=True)
    assert _head(engine)['reason'] == 'attachment'
    assert _call(engine, row['id'] + '@1', 'plain')['code'] == 'unsupported_content'
    assert _row(engine, row['id'])['content_text'] == 'file'


async def test_verbatim_offer_placeholder_is_not_a_replacement(live):
    """Copying the offered heredoc without editing it must leave the reply intact."""
    from core.room_texts import OFFER

    engine, mid = live
    _start(engine)
    ref = f'{mid}@1'
    lines = OFFER.format(ref=ref).splitlines()
    placeholder = lines[lines.index('REWRITE_END') - 1]
    for text in (placeholder, f' \t{placeholder}\r\n'):
        assert _call(engine, ref, text) == dict(ok=False, changed=False, code='invalid_request')
    assert _head(engine)['revision'] == 1 and _row(engine, mid)['content_text'] == 'original'
    assert _call(engine, ref, f'Example: {placeholder}')['changed']


async def test_command_rejects_unrepresentable_displays_before_touching_the_head(live):
    """Only the controller can prevent bypassing the client's file and text checks."""
    engine, mid = live
    _start(engine)
    for text, reason in [('  ', 'empty'), ('\n---\n[yes]', 'empty'), ('---\n[yes]', 'empty'), ('<silent>no</silent>', 'empty'),
                         ('\udfff', 'not_utf8'), ('a' * 30001, 'too_long')]:
        answer = _call(engine, f'{mid}@1', text)
        assert (answer['code'], answer['reason']) == ('invalid_text', reason)
    assert (answer['count'], answer['limit']) == (30001, 30000)
    for text in ['[file](file:///file)', '![image](https://example.test)', '/api/media/x', '$<key>']:
        assert _call(engine, f'{mid}@1', text)['code'] == 'unsupported_content'
    for value in ['@1', f'{mid}@0', f'{mid}@9223372036854775808', f'{mid}@01', f'{mid}@1\n']:
        assert _call(engine, value)['code'] == 'invalid_request'
    assert _head(engine)['revision'] == 1 and _row(engine, mid)['content_text'] == 'original'


@pytest.mark.parametrize('read_first', [False, True])
async def test_controller_publishes_one_committed_display_and_consumes_only_real_unread(live, monkeypatch, read_first):
    """Neither an exact retry nor an already read withdrawal can decrement again."""
    from core import inbox_events
    from storage import messages_service

    engine, mid = live
    _start(engine)
    events = []
    monkeypatch.setattr(inbox_events, 'is_controller_process', lambda: True)
    monkeypatch.setattr(inbox_events.bus, 'publish', lambda topic, data: events.append((topic, data)))
    assert _call(engine, f'{mid}@1', 'changed')['changed']
    assert [topic for topic, _ in events] == ['message.updated', 'inbox.session.updated']
    assert events[0][1]['revision'] == 2 and events[0][1]['text'] == 'changed'
    assert _row(engine, mid)['read_at'] is None
    if read_first:
        with engine.begin() as conn:
            messages_service.mark_session_read(conn, SID)
    events.clear()
    assert _call(engine, f'{mid}@2')['changed']
    assert _call(engine, f'{mid}@2')['replayed']
    expected = ['message.updated', 'inbox.session.updated']
    assert [topic for topic, _ in events] == (expected if read_first else expected + ['inbox.unread.changed'])
    if not read_first:
        assert events[-1][1]['delta'] == -1
    with engine.begin() as conn:
        assert not messages_service.mark_session_read(conn, SID)


async def test_aborted_writes_and_lost_commit_ack_are_distinct(live, monkeypatch):
    """A rollback has no receipt or publish; ambiguous completion can be replayed exactly."""
    from core import revision_events

    engine, mid = live
    _start(engine)
    events = []
    with engine.begin() as conn:
        conn.exec_driver_sql("""CREATE TRIGGER abort_change BEFORE UPDATE ON message_revision_heads
            BEGIN SELECT RAISE(ROLLBACK, 'abort'); END""")
    with monkeypatch.context() as scoped:
        scoped.setattr(revision_events, 'publish', lambda *a, **kw: events.append(kw))
        assert _call(engine, f'{mid}@1', 'edit')['code'] == 'service_unavailable'
        assert not events and _row(engine, mid)['content_text'] == 'original'
        with engine.begin() as conn:
            assert conn.exec_driver_sql('SELECT count(*) FROM message_revisions').scalar_one() == 1
            conn.exec_driver_sql('DROP TRIGGER abort_change')
        def lost(*args, **kwargs):
            raise OSError('lost after commit')
        scoped.setattr(revision_events, 'publish', lost)
        assert _call(engine, f'{mid}@1', 'edit') == dict(ok=False, changed=None, code='execution_unknown')
        _put(engine, False)
        assert _call(engine, f'{mid}@1', 'edit') == dict(ok=True, changed=False, replayed=True,
                                                       ref=f'{mid}@2', withdrawn=False)
        assert _call(engine, f'{mid}@1', 'other')['code'] == 'disabled'
        assert _row(engine, mid)['content']['revision'] == 2
