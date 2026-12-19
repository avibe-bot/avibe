"""MESSAGE-DELIVERY-340: Inbox evidence is not authority to answer or approve."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from storage import context_return, inbox_questions, vault_service
from storage.models import agent_runs, message_answer_operations, message_deliveries, messages, state_meta, vault_requests
from tests.test_context_return import _save, _turn, engine, session, transcript  # noqa: F401
from tests.test_inbox_perf import _seed_session
from tests.test_vault_protected_bitcoin import capable_cohort  # noqa: F401
from tests.test_vault_service import _create, vault  # noqa: F401
from vibe.authorization import AuthorizationContext

OWNER = AuthorizationContext(instance_role='owner')
MEMBER = AuthorizationContext(instance_role='member', is_remote=True)
VIEWER = AuthorizationContext(instance_role='viewer', is_remote=True)
NOW = datetime.now(timezone.utc) - timedelta(minutes=1)


def _at(t):
    return (NOW + timedelta(seconds=t)).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def _chat(conn, sid, visibility='foreground', status='active'):
    _seed_session(conn, sid, scope_id=None, title='Chat ' + sid, visibility=visibility, status=status)


def _message(conn, sid, mid, author='agent', t=1, *, content=None, **kwargs):
    if author == 'agent' and content is None:
        content = {'quick_replies': ['yes', 'no']}
    conn.execute(messages.insert().values(
        id=mid, session_id=sid, platform='avibe', author=author, type='result' if author == 'agent' else author,
        content_json=json.dumps(content or {}), metadata_json='{}', created_at=_at(t), updated_at=_at(t), **kwargs,
    ))


def _run(conn, sid, parent, run_id, parent_run_id=None, policy='create'):
    conn.execute(agent_runs.insert().values(
        id=run_id, run_type='agent_run', status='succeeded', session_id=sid, source_kind='agent', source_actor=parent,
        session_policy=policy, parent_run_id=parent_run_id, metadata_json='{}', created_at=_at(0), updated_at=_at(0),
    ))


def test_inbox_member_read_is_visible_questions_only_and_im_taps_have_no_attribution(vault, monkeypatch):
    from vibe import ui_server

    monkeypatch.setattr(ui_server, '_projects_engine', lambda: vault)
    with vault.begin() as conn:
        for sid in ('open', 'stale', 'chosen', 'text', 'archived', 'hidden', 'ses_main'):
            _chat(conn, sid, 'background' if sid == 'hidden' else 'foreground',
                  'archived' if sid == 'archived' else 'active')
            content = {'quick_replies': ['ok', 'x' * 100]}
            if sid in ('chosen', 'text'):
                content['quick_reply_chosen'] = 'ok' if sid == 'chosen' else ''
            _message(conn, sid, sid, content=content, content_text='never expose')
        _message(conn, 'open', 'h', 'harness', 2)
        _message(conn, 'open', 'a', t=3, content={'other': 'body'})
        # Could be an IM button redispatch, could be plain text. Acceptance,
        # not the earlier submission timestamp or inferred intent, settles it.
        _message(conn, 'stale', 'im', 'user', 0, delivered_at=_at(4), content_text='ok')
        with pytest.raises(PermissionError):
            inbox_questions.list_questions(conn, VIEWER)
        assert inbox_questions.list_questions(conn, MEMBER)['questions'][0]['message_id'] == 'open'
    response = ui_server.app.test_client().get('/api/inbox/questions')
    assert response.status_code == 200
    assert response.get_json() == {'ok': True, 'truncated': False, 'questions': [{
        'session_id': 'open', 'session_title': 'Chat open', 'message_id': 'open', 'created_at': _at(1),
        'labels': ['ok', 'x' * 80], 'certainty': {'im_tap': 'unlinked_text', 'intent': 'unknown'},
    }]}


def test_winners_and_human_queue_suppress_only_while_live_and_reads_are_keyed(vault):
    plans = []

    def plan(conn, cursor, statement, parameters, *rest):
        if statement.lstrip().startswith('SELECT'):
            plans.extend(row[3] for row in cursor.execute('EXPLAIN QUERY PLAN ' + statement, parameters))

    with vault.begin() as conn:
        _chat(conn, 'chat')
        _message(conn, 'chat', 'q')
        _message(conn, 'chat', 'q2', t=2)
        _run(conn, 'child', 'chat', 'r')
        _chat(conn, 'child', 'background')
        conn.execute(message_deliveries.insert().values(
            id='d', session_id='chat', priority='p1', state='reserved', snapshot_json='{"author":"harness"}',
            dispatch_sha256='d', snapshot_sha256='s', submitted_at=_at(0), updated_at=_at(0),
        ))
        for mid, delivery in [('q', 'd'), ('q2', None)]:
            conn.execute(message_answer_operations.insert().values(
                session_id='chat', request_id=mid, principal='p', operation_id=mid,
                fingerprint='f', choice='yes', delivery_id=delivery,
            ))
        event.listen(conn, 'before_cursor_execute', plan)
        assert [q['message_id'] for q in inbox_questions.list_questions(conn, OWNER)['questions']] == ['q2']
        conn.execute(message_deliveries.update().values(state='queued', snapshot_json='{"author":"user"}'))
        assert inbox_questions.list_questions(conn, OWNER)['questions'] == []
        conn.execute(message_deliveries.update().values(state='retired'))
        assert len(inbox_questions.list_questions(conn, OWNER)['questions']) == 2
        _message(conn, 'chat', 'user', 'user', 0)
        resolve = inbox_questions.vault_destination(conn, OWNER, None)
        assert resolve('child', 'r') == resolve('child', None) == 'chat'
    for index in ('ix_messages_author_created', 'ix_who_messages_legacy', 'ix_message_answer_operations_winner',
                  'ix_message_deliveries_session_state', 'ix_agent_runs_session_parent_lookup'):
        assert any('SEARCH' in step and index in step for step in plans), plans
    assert not any('SCAN ' in step or 'TEMP B-TREE' in step for step in plans), plans


def test_hard_result_limit_and_physical_window_even_without_buttons(vault, monkeypatch):
    with vault.begin() as conn:
        _chat(conn, 'chat')
        for i in range(101):
            _message(conn, 'chat', str(i))
        result = inbox_questions.list_questions(conn, OWNER)
        assert result['truncated'] and len(result['questions']) == 100
        monkeypatch.setattr(inbox_questions, '_WINDOW', 2)
        for i in range(2):
            _message(conn, 'chat', 'other' + str(i), t=2, content={})
        assert inbox_questions.list_questions(conn, OWNER) == {'ok': True, 'truncated': True, 'questions': []}


async def test_abandoned_branch_neither_answers_nor_asks(engine, session, transcript):
    await _turn(engine, transcript, session, 'first')
    with engine.begin() as conn:
        _message(conn, session, 'kept', t=(datetime.now(timezone.utc) - NOW).total_seconds())
    first = _save(engine, session)
    await _turn(engine, transcript, session, 'abandoned')
    with engine.begin() as conn:
        _message(conn, session, 'gone', t=120)
        assert [q['message_id'] for q in inbox_questions.list_questions(conn, OWNER)['questions']] == ['gone']
    context_return.switch(engine, session, first, save_present=True)
    with engine.connect() as conn:
        assert [q['message_id'] for q in inbox_questions.list_questions(conn, OWNER)['questions']] == ['kept']


def _whiteboard(conn, value):
    conn.execute(state_meta.insert().values(key='experimental.session-whiteboard', value_json=value, updated_at=_at(0)))


@pytest.mark.parametrize('setting', [None, '{', '[]', '{}', '{"enabled":false}', '{"enabled":1}', '{"enabled":"true"}'])
def test_vault_ancestor_requires_explicit_whiteboard_opt_in(vault, setting):
    # A valid dispatch must not change either chat's pending list by default.
    with vault.begin() as conn:
        _chat(conn, 'child', 'background')
        _chat(conn, 'parent')
        _message(conn, 'parent', 'human', 'user')
        _run(conn, 'child', 'parent', 'run')
        request = vault_service.create_provision_request(conn, 'TEST_KEY', requester={'session_id': 'child'})
        if setting is not None:
            _whiteboard(conn, setting)
        origin, = vault_service.list_requests(conn, session='child')
        assert origin['id'] == request['id'] and 'raised_by_session_id' not in origin
        assert vault_service.list_requests(conn, session='parent') == []


def test_risen_bitcoin_summary_keeps_proof_private_and_explicit_viewer_cannot_inherit_owner(capable_cohort):
    from tests import test_vault_protected_bitcoin as bitcoin
    from vibe import api

    bitcoin._create()
    req, _ = bitcoin._request('p2wpkh')
    with api._vault_engine().begin() as conn:
        _whiteboard(conn, '{"enabled":true}')
        _chat(conn, 'original-test-session', 'background')
        _chat(conn, 'parent')
        _message(conn, 'parent', 'human', 'user')
        _run(conn, 'original-test-session', 'parent', 'run')
    listed, = api.get_vault_requests(session='parent', user_context=MEMBER)['requests']
    assert listed['id'] == req['id'] and listed['raised_by_session_id'] == 'original-test-session'
    assert all(listed[key] is None for key in ('session', 'card', 'delivery', 'requester'))
    assert len(json.dumps(listed, separators=(',', ':')).encode()) <= 1024
    assert api.get_vault_requests(session='parent', user_context=VIEWER)['requests'] == []


@pytest.mark.parametrize('case, expected', [
    ('parent', 'parent'), ('grandparent', 'root'), ('several', 'other'), ('creation', 'root'),
    ('no_human', None), ('cycle', None), ('hidden', None), ('missing', None), ('wrong_run', None),
])
def test_pending_vault_one_destination_and_original_approval(vault, case, expected):
    _create(vault, name='DELETE_TEST', protection='protected')
    with vault.begin() as conn:
        _whiteboard(conn, '{"enabled":true}')
        _chat(conn, 'child', 'background')
        _chat(conn, 'root')
        _chat(conn, 'other')
        if case != 'missing':
            _chat(conn, 'parent', status='archived' if case == 'hidden' else 'active')
            _message(conn, 'parent', 'p', 'user' if case == 'parent' else 'harness')
        if case != 'no_human':
            _message(conn, 'root', 'g', 'user')
        _message(conn, 'other', 'o', 'user')
        _run(conn, 'parent', 'root', 'r1')
        _run(conn, 'child', 'parent', 'r2', 'r1')
        _run(conn, 'child', 'other', 'r3', policy='existing')
        if case == 'cycle':
            _run(conn, 'root', 'child', 'r4')
        requester = {'session_id': 'child'}
        if case != 'creation':
            requester['run_id'] = {'several': 'r3', 'wrong_run': 'r1'}.get(case, 'r2')
        req = vault_service.create_delete_request(conn, 'DELETE_TEST', requester=requester)
        origin, = vault_service.list_requests(conn, session='child')
        assert origin['id'] == req['id'] and origin['session']['id'] == 'child'
        assert vault_service.list_requests(conn) == [origin]
        for sid in ('parent', 'root', 'other'):
            listed = vault_service.list_requests(conn, session=sid, user_context=MEMBER)
            assert listed == ([{**origin, 'raised_by_session_id': 'child'}] if sid == expected else [])
            assert not vault_service.list_requests(conn, status=None, session=sid)
        if expected:
            assert not vault_service.list_requests(conn, session=expected, user_context=VIEWER)
        approved = vault_service.approve_delete_request(conn, origin['id'], release_scopes=[])
        assert approved['status'] == 'approved'
        assert not vault_service.list_requests(conn, session='child')
        row = dict(conn.execute(vault_requests.select()).mappings().one())
        assert vault_service.resolve_request_callback(row).session_id == 'child'
