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
    return room_operation(args, SimpleNamespace(caller_env=env, stores=SimpleNamespace(session_engine=engine)))


def _start(engine, *, platform='avibe', metadata=None):
    with engine.begin() as conn:
        snapshot = deliveries.message_snapshot(scope_id=None, session_id=SID, platform=platform, author='harness',
                                               source='harness', text='wake', metadata=metadata or {})
        deliveries.insert_delivery(conn, delivery_id='wake', session_id=SID, state='queued', priority='p1',
                                   snapshot=snapshot, dispatch_text='wake')
        return _accept(conn, ['wake'])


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
    assert row['content_text'] == row['content']['text'] == ('first', 'second')[winner]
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
    assert after['content_text'] == after['content']['text'] == ''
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
                'generation': 'superseded', 'later': 'superseded'}.get(case, 'inactive')
    assert result['code'] == expected and result['changed'] is False and 'current_ref' not in result
    assert _row(engine, mid)['content_text'] == 'original'
