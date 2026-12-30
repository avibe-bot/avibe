"""Readers are projections, never rewrites of the physical Turn or Delivery."""
from __future__ import annotations

import json
from pathlib import Path
import shlex

import pytest

from core.agent_core.ai.provider import Done
from modules.agents.vibey.context import VibeyContextHost
from storage import context_return, message_search_index, messages_service as messages, restore_points
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
from tests.agent_core.fakes import assistant
from tests.test_context_return import _condense, _turn, fork, transcript  # noqa: F401
from tests.test_restore_points import _input, _save, engine, session  # noqa: F401
from tests.test_vibey_agent import _Harness, _owner_settled


def sql(engine, statement, user_context=None):
    return run_read_only_query(statement, db_path=Path(engine.url.database), page_request=None, user_context=user_context).rows


async def test_condensed_bot_roundtrip(engine):
    from scripts.restore_point_guest import exercise
    from config import paths

    # Run only the synthetic in-process scenario here, never a launcher.
    await exercise(paths.get_vibe_remote_dir(), engine, 'roundtrip')


async def test_return_then_dormant_floor_rollback(engine, monkeypatch):
    from config import paths
    from scripts.restore_point_guest import changes, exercise, ledger
    from core.handlers import restore_points as service

    db = Path(engine.url.database)
    for stage in ('seed', 'switch', 'rollback', 'upgrade'):
        before = ledger(db)
        with monkeypatch.context() as patch:
            if stage in ('seed', 'rollback'):
                patch.setattr(service, 'RESTORE_POINT_RETURN_ENABLED', False)
            await exercise(paths.get_vibe_remote_dir(), engine, stage)
        if stage in ('rollback', 'upgrade'):
            changes(stage, before, ledger(db))


@pytest.mark.usefixtures("the_old_way")
async def test_earlier_record_turn_dispatch_and_raw_ledger_share_membership(engine, session, transcript, tmp_path):
    h = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(label))] for label in ('kept', 'abandoned', 'new')])

    async def send(body):
        request = h.request(body)
        await h.agent.handle_message(request)
        _owner_settled(engine, request)
        return request.context.platform_specific['turn_token']

    await send('kept input')
    first = _save(engine, session)
    turn = await send('abandoned input')
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO message_answer_operations VALUES (?, 'p', 'op', 'q', 'f', 'abandoned answer', NULL, NULL)", (session,))
        conn.exec_driver_sql("INSERT INTO show_session_events(id,session_id,event_type,actor,scope,anchor_json,payload_json,"
                             "transcript_text,message_id,delivery_id,created_at) SELECT 'e', ?, 'note', 'human', 'all', '{}', '{}', "
                             "'abandoned annotation', message_id, id, 'now' FROM message_deliveries WHERE turn_id=?", (session, turn))
        conn.exec_driver_sql('INSERT INTO session_turn_replies VALUES (?,?,?)', (turn, 'abandoned reply', 'now'))
        conn.exec_driver_sql('INSERT INTO agent_runs (id,run_type,status,session_id,message,metadata_json,created_at,updated_at) '
                             "VALUES ('r','agent_run','succeeded',?,'abandoned run','{}','now','now')", (session,))
    assert 'abandoned' in str(sql(engine, 'SELECT * FROM turns'))
    switched = context_return.switch(engine, session, first, save_present=True)
    with engine.begin() as conn:
        restore_points.set_enabled(conn, False)
    await send('new input')
    host = VibeyContextHost(engine, environment=lambda sid: {})
    example = host.earlier_record(session, 100).split('For example:\n')[1]
    query = shlex.split(example)[4]
    assert [r['substr(content_text,1,300)'] for r in sql(engine, query)] == ['kept input', 'new input']
    assert sorted((r['input'], r['reply']) for r in sql(engine, 'SELECT * FROM turns')) == [
        ('kept input', 'kept'), ('new input', 'new'),
    ]
    for name in ('messages', 'transcript', 'turns', 'session_turns', 'session_turn_replies', 'message_deliveries',
                 'message_answer_operations', 'show_session_events', 'agent_events', 'agent_runs', 'sessions', 'digests',
                 'cache_requests', 'tool_calls', 'skill_events'):
        assert 'abandoned' not in str(sql(engine, f'SELECT * FROM {name}')), name
    for query in ["SELECT returned('other')", 'SELECT * FROM main.messages', 'SELECT count(*) FROM main.messages',
                  'WITH messages AS (SELECT * FROM main.messages) SELECT * FROM messages',
                  'WITH turns AS (SELECT * FROM main.session_turns) SELECT * FROM turns',
                  'SELECT * FROM main.agent_events', 'SELECT * FROM main.message_deliveries',
                  'SELECT * FROM main.agent_runs', 'SELECT * FROM payload_blobs', 'SELECT * FROM context_versions',
                  'SELECT * FROM main.message_answer_operations', 'SELECT * FROM message_search_documents',
                  'SELECT * FROM context_message_epochs', 'SELECT * FROM context_roots']:
        with pytest.raises(ReadOnlyQueryError, match='prohibited|authorized'):
            sql(engine, query)
    from datetime import datetime, timezone
    from core.handlers.cache_metrics import report
    from vibe.authorization import AuthorizationContext, instance_owner_context
    manager = AuthorizationContext(instance_role='member')  # The same cut for whoever may ask.
    for name in ('messages', 'transcript', 'turns'):
        assert sql(engine, f'SELECT * FROM {name}', manager) == sql(engine, f'SELECT * FROM {name}')
    for creation_window in (False, True):
        report(since=datetime(2026, 1, 1, tzinfo=timezone.utc), until=datetime(2026, 1, 2, tzinfo=timezone.utc),
               session_id=session, model=None, user_context=instance_owner_context(),
               db_path=Path(engine.url.database), creation_window=creation_window)
    plan = sql(engine, "EXPLAIN QUERY PLAN SELECT reply FROM turns WHERE session_id='x'")
    assert any('SEARCH' in r['detail'] and 'ix_messages_turn_id' in r['detail'] for r in plan), plan
    with engine.begin() as conn:
        assert conn.exec_driver_sql('SELECT dispatch_text FROM session_turns WHERE id=?', (turn,)).scalar() == 'abandoned input'
        restore_points.set_enabled(conn, True)
    context_return.switch(engine, session, switched['saved_point_id'], save_present=False)
    assert 'abandoned annotation' in str(sql(engine, 'SELECT * FROM show_session_events'))
    assert sorted(r['input'] for r in sql(engine, 'SELECT * FROM turns')) == ['abandoned input', 'kept input']


async def test_tool_results_hydrate_only_visible_context_events(engine, session, transcript):
    from core.agent_core.messages import ToolCallBlock, ToolResultMessage, UserMessage, text
    from tests.test_payload_blobs import _compact_event_row
    from vibe.authorization import AuthorizationContext, InstanceAuthorizationError, instance_owner_context

    owner = instance_owner_context()
    member = AuthorizationContext(is_remote=True, instance_role="member")
    viewer = AuthorizationContext(is_remote=True, instance_role="viewer")
    query = "SELECT id, content_json FROM tool_results ORDER BY context_seq"

    async def add_pair(label):
        await transcript.consume_input(session, _input(engine, session, label), UserMessage((text(label),)))
        calls = [ToolCallBlock(f"{label}-{n}", "read", {}) for n in range(2)]
        await transcript.append_response(session, assistant("", calls=tuple(calls)), final=False)
        expected = []
        for call in calls:
            message = ToolResultMessage(call.id, "read", (text(f"{call.id} 工具\n" * 300),))
            row = await transcript.append_tool_result(session, message, details={"opaque": label})
            with engine.begin() as conn:
                raw = conn.exec_driver_sql("SELECT content_json FROM agent_events WHERE id=?", (row.row_id,)).scalar_one()
                expected.append({"id": row.row_id, "content_json": raw})
                if call == calls[0]:
                    _compact_event_row(conn, row.row_id)
        await transcript.append_response(session, assistant("done"), final=True)
        return expected

    point = _save(engine, session)
    before = await add_pair("abandoned")
    for allowed in (owner, member):
        assert sql(engine, query, allowed) == before
    with pytest.raises(InstanceAuthorizationError):
        sql(engine, query, viewer)
    context_return.switch(engine, session, point, save_present=False)
    after = await add_pair("retained")
    for allowed in (owner, member):
        assert sql(engine, query, allowed) == after
    with pytest.raises(InstanceAuthorizationError):
        sql(engine, query, viewer)
    for allowed in (owner, member):
        for statement in ("SELECT * FROM payload_blobs", "SELECT * FROM main.agent_events",
                          "WITH tool_results AS (SELECT * FROM payload_blobs) SELECT * FROM tool_results"):
            with pytest.raises(ReadOnlyQueryError, match="prohibited|authorized"):
                sql(engine, statement, allowed)


@pytest.mark.usefixtures("the_old_way")
async def test_kept_internal_turn_is_an_anchor_not_a_chat_bubble(engine, session, transcript, tmp_path):
    h = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('kept answer'))], [Done(assistant('lost answer'))]])

    async def send(value):
        request = h.request(value)
        turn = request.context.platform_specific['turn_token']
        await h.agent.handle_message(request)
        _owner_settled(engine, request)
        # Keep the adapter's accepted Delivery, turn_id and consumed input,
        # but model a technical input excluded by the transcript catalog.
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE messages SET type='agent_initiated' WHERE id=?",
                                 (request.context.platform_specific['delivery_id'],))
        return turn

    kept = await send('kept hidden input')
    point = _save(engine, session)
    lost = await send('lost hidden input')
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO agent_runs(id,run_type,status,session_id,source_kind,source_actor,session_policy,"
                             "message,metadata_json,created_at,updated_at) VALUES ('origin','agent_run','succeeded',?,"
                             "'agent','parent','fork','private copy','{}','now','now')", (session,))
        conn.exec_driver_sql("INSERT INTO agent_runs(id,run_type,status,session_id,delivery_id,metadata_json,created_at,updated_at) "
                             "SELECT 'linked','agent_run','succeeded',session_id,id,'{}','now','now' FROM message_deliveries "
                             "WHERE turn_id=?", (kept,))
    context_return.switch(engine, session, point, save_present=False)
    assert sql(engine, 'SELECT input, reply FROM turns') == [{'input': 'kept hidden input', 'reply': 'kept answer'}]
    assert sql(engine, 'SELECT parent_session_id FROM sessions') == [{'parent_session_id': 'parent'}]
    assert sql(engine, 'SELECT id FROM agent_runs') == [{'id': 'linked'}]
    with engine.connect() as conn:
        for options, expected in (({'around_turn_id': kept}, ['kept answer']), ({'around_turn_id': lost}, []),
                                  ({'around_run_id': 'linked'}, ['kept answer'])):
            page = messages.list_session_messages(conn, session_id=session, types=messages.TRANSCRIPT_TYPES, **options)
            assert [m['text'] for m in page['messages']] == expected


async def test_display_mask_before_windows_limits_index_fallback_and_fork(engine, session, transcript, fork):
    ancient = await _turn(engine, transcript, session, 'common ancient')
    await _turn(engine, transcript, session, 'recent')
    await _condense(transcript, session, 'active memo')
    first = _save(engine, session)
    hidden = await _turn(engine, transcript, session, 'common hidden')
    with engine.begin() as conn:
        late = messages.append(conn, scope_id=None, session_id=session, platform='avibe', native_message_id='native',
                               author='agent', message_type='notify', text='hidden notice')['id']
    saved = context_return.switch(engine, session, first, save_present=True)['saved_point_id']
    # The stored clock/preview can still point outside the returned history.
    # Neither list nor a live card may quote the abandoned branch in its line.
    from storage import topic_list, topic_list_setting
    from tests.test_topic_list import _event
    from vibe.authorization import instance_owner_context

    owner = instance_owner_context()
    topic_list_setting.apply(engine, {'enabled': True})
    with engine.connect() as conn:
        card = messages.get_inbox_session(conn, session)
        assert card['preview_message_id'] == late and card['summary'] is None
        assert topic_list.read_row(conn, owner, session)['row']['sentence'] is None
    event = _event('inbox.session.updated', card, owner)
    assert event['summary'] is None and event['sentence'] is None
    child = fork(session)
    own = _input(engine, child, 'child local')
    suffix = _input(engine, session, 'suffix')
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET created_at='2000-01-01T00:00:00Z' WHERE id=?", (suffix,))
        restore_points.remove(conn, session, first)
        restore_points.set_enabled(conn, False)
    for indexed in (False, True):
        if indexed:
            for _ in range(8):
                status = message_search_index.run_batch(engine)
                if status != 'pending':
                    break
            assert status in ('idle', 'unsupported')
            if status == 'idle':
                for name in ('message_search_fts', 'message_search_fts_data'):
                    with pytest.raises(ReadOnlyQueryError, match='prohibited|authorized|vtable constructor failed'):
                        sql(engine, f'SELECT * FROM {name}')
        with engine.connect() as conn:
            def page(**options):
                return messages.list_session_messages(conn, session_id=session, types=messages.TRANSCRIPT_TYPES, **options)

            assert [m['text'] for m in page()['messages']] == [
                'suffix', 'common ancient', 'answer common ancient', 'recent', 'answer recent',
            ]
            assert [m['id'] for m in messages.list_session_messages(conn, session_id=child)['messages']] == [own]
            assert page(tail=True, limit=1)['messages'][0]['text'] == 'answer recent'
            assert messages.session_unread_summary(conn, session) == {
                'unread_count': 2, 'first_unread_message_id': ancient.row_id,
            }
            for anchor in ({'around_id': hidden.row_id}, {'around_id': late}, {'around_native_id': 'native'}):
                assert page(**anchor) == {'messages': [], 'next_before_id': None, 'next_after_id': None}
            head = page(limit=2)
            for old in ({'before_id': hidden.row_id}, {'after_id': hidden.row_id}):
                assert 'hidden' not in str(page(**old))
            assert len(page(after_id=head['next_after_id'])['messages']) == 3
            assert messages.find_in_session(conn, session_id=session, query='hidden')['total'] == 0
            assert messages.find_in_session(conn, session_id=session, query='common')['total'] == 2
            assert messages.search_messages(conn, query='hidden')['total'] == 0
            hits = messages.search_messages(conn, query='common', limit=1)
            assert hits['total'] == 1 and 'ancient' in json.dumps(hits)
    assert 'hidden' not in str(sql(engine, 'SELECT * FROM transcript'))
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
    context_return.switch(engine, session, saved, save_present=False)
    with engine.connect() as conn:
        assert messages.search_messages(conn, query='hidden')['total'] == 2
        assert messages.search_messages(conn, query='suffix')['total'] == 0
        assert messages.search_messages(conn, query='child local')['total'] == 1
    with engine.begin() as conn:
        conn.exec_driver_sql('DELETE FROM messages WHERE id=?', (late,))
        assert late not in str(messages.list_session_messages(conn, session_id=session))


def test_interleaved_read_decodes_each_version_once_without_per_row_queries(monkeypatch):
    from storage.context_visibility import Membership
    from storage.context_boundary import Boundary
    from unittest.mock import Mock

    # Ten tiny fake versions expose the cache cliff without a load test.
    monkeypatch.setattr(Membership, '_saved', Mock(return_value=({'kept'}, set())))
    db = Mock()
    mask = Membership(db)
    mask.cut = lambda sid: Boundary(sid, 5, 'event', sid)
    for _ in range(2):
        for i in range(10):
            assert mask.message(str(i), 'kept', None)
            assert not mask.message(str(i), 'lost', 2)
    assert mask._saved.call_count == 10
    db.execute.assert_not_called()


async def test_read_snapshot_is_pinned_before_first_return_and_never_cached(engine, session, transcript, monkeypatch):
    from storage import context_visibility
    from tests.test_vibey_agent import _SCOPES, _insert_session

    with engine.begin() as conn:
        _insert_session(conn, 'unreturned', _SCOPES['avibe'])
    await _turn(engine, transcript, 'unreturned', 'sibling')
    await _turn(engine, transcript, session, 'first')
    first = _save(engine, session)
    await _turn(engine, transcript, session, 'later')
    original = context_visibility.has_returns

    def switch_after_check(db):
        result = original(db)
        assert not result
        monkeypatch.setattr(context_visibility, 'has_returns', original)
        context_return.switch(engine, session, first, save_present=False)
        return result

    with engine.connect() as conn:
        monkeypatch.setattr(context_visibility, 'has_returns', switch_after_check)
        assert 'later' in str(messages.list_session_messages(conn, session_id=session))
        assert 'later' not in str(messages.list_session_messages(conn, session_id=session))
        with monkeypatch.context() as patch:
            def forbidden(*args, **kwargs):
                pytest.fail('a sibling without a return should not call the membership function')
            patch.setattr(context_visibility.Membership, 'message', forbidden)
            assert messages.session_unread_summary(conn, 'unreturned')['unread_count'] == 1
        # A bad version cannot make the reader fall back to the unfiltered ledger.
        with engine.begin() as writer:
            writer.exec_driver_sql("UPDATE context_versions SET body=X'00'")
        with pytest.raises(ReadOnlyQueryError):
            sql(engine, 'SELECT * FROM messages')
