"""Creation windows constrain source reads without changing request-start evidence."""

from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

from core.handlers.cache_metrics import report
from storage.cache_window import cache_window_sql, freshness_sql
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
from tests.test_cache_metrics_storage import _response, _session, state_db  # noqa: F401 (shared fixture)
from vibe.authorization import AuthorizationContext, instance_owner_context
from vibe.cli import build_parser, cmd_data_cache


DAY = datetime(2026, 10, 1, tzinfo=timezone.utc)
END = DAY + timedelta(days=1)


def test_day_window_seeks_every_history_source_before_sorting(state_db):
    with sqlite3.connect(state_db) as conn:
        _session(conn)
        for i in range(100):
            _response(conn, str(i), '2026-01-01T00:00:00Z', cache=None, usage=None, context_seq=i + 1)
        conn.create_function('cache_observation', 8, lambda *args: '{}')
        for sql, sources, message_index in [
            (cache_window_sql(DAY, END), 3, 'ix_messages_author_created'),
            (cache_window_sql(DAY, END, session_id='ses-cache'), 3, 'ix_messages_session_created_id (session_id=?'),
            (freshness_sql(DAY, END, None), 1, None),
        ]:
            plan = [row[3] for row in conn.execute('EXPLAIN QUERY PLAN ' + sql)]
            reads = [p for p in plan if 'ix_messages_' in p or 'ix_agent_events_' in p]
            assert len(reads) == sources, plan
            assert all(p.startswith('SEARCH ') and 'created_at>? AND created_at<?' in p for p in reads), plan
            assert not any(p.startswith(('SCAN main.messages', 'SCAN m ', 'SCAN e ', 'SCAN main.agent_events')) for p in plan), plan
            if message_index:
                assert any(message_index in p for p in reads), plan


def test_creation_window_compares_across_edge_and_marks_unseen_legacy_baseline(state_db, capsys):
    since = DAY + timedelta(microseconds=500000)
    until = END + timedelta(microseconds=500000)
    with sqlite3.connect(state_db) as conn:
        _session(conn)
        _session(conn, 'other')
        def row(key, time, seq, *, session='ses-cache', cache=None, usage=100):
            _response(conn, key, time, context_seq=seq, cache=cache, session_id=session,
                      usage={'input_tokens': usage} if usage is not None else None)
        # Same creation second as the lower bound, but before its fractional part.
        row('pred', '2026-10-01T00:00:00Z', 1, usage=75)
        row('legacy', '2026-10-01T00:00:00.5+00:00', 2)
        row('outside-lookback', '2026-09-30T12:00:00Z', 1, session='other')
        row('unseen', '2026-10-01T00:00:01Z', 2, session='other')
        for i, (key, created, start, idle, usage) in enumerate([
            ('long', '2026-10-01T00:01:00Z', -10, 300, 50),  # starts outside, created inside
            ('cold', '2026-10-02T00:00:00Z', 86400, 301, 80),
            ('no-usage', '2026-10-02T00:00:00.499999Z', 86400.1, None, None),
            ('late', '2026-10-02T00:00:00.500000Z', 86400.2, 1, 99),  # starts inside, created outside
        ]):
            row(key, created, i + 3, cache={'version': 1, 'started_at': DAY.timestamp() + start,
                'idle_s': idle, 'lifetime_s': 300, 'previous_input_tokens': 60,
                'causes': [{'kind': 'tools_changed'}]}, usage=usage)
        conn.execute("update messages set metadata_json = ? where id = 'pred'", (json.dumps({'turn_id': 'previous'}),))

    args = build_parser().parse_args(['data', 'cache', '--creation-window', '--since', since.isoformat(),
                                      '--until', until.isoformat(), '--lookback-hours', '1', '--print-sql'])
    assert cmd_data_cache(args) == 0
    sql = capsys.readouterr().out.strip()
    def query(statement):
        return run_read_only_query(statement, db_path=state_db, page_request=None, user_context=instance_owner_context()).rows
    by_id = {r['request_id']: r for r in query('SELECT * FROM (' + sql + ')')}
    assert set(by_id) == {'long', 'legacy', 'cold', 'no-usage', 'unseen'}
    old = {r['request_id']: r for r in query('SELECT * FROM cache_requests')}
    for key, expected in [('long', ('warm', 'active_break', 50)), ('legacy', ('unknown', 'estimated_miss', 75)),
                          ('cold', ('cold', 'active_break', 60)), ('no-usage', ('unknown', 'unknown', 0))]:
        for r in (old[key], by_id[key]):
            assert (r['temperature'], r['classification'], r['missed_prefix_tokens']) == expected
    assert by_id['legacy']['previous_turn_id'] == 'previous'
    assert old['unseen']['classification'] == 'passive_expiry'
    assert (by_id['unseen']['classification'], by_id['unseen']['expected_read_basis'], by_id['unseen']['missed_prefix_tokens']) == (
        'unknown', 'unknown_baseline', None)
    options = dict(since=since, until=until, session_id=None, model=None, db_path=state_db, user_context=instance_owner_context())
    bounded = report(**options, creation_window=True)
    default = report(**options)
    assert bounded['window_clock'].startswith('creation time') and bounded['requests'] == len(by_id)
    assert 'window_clock' not in default and 'lookback_hours' not in default
    # The two clocks can return the same count, but count different requests.
    assert sum(r['input_tokens'] for r in default['routes']) - sum(r['input_tokens'] for r in bounded['routes']) == 99 - 50
    with pytest.raises(ReadOnlyQueryError, match='agent_events'):
        run_read_only_query(sql, db_path=state_db, page_request=None, user_context=AuthorizationContext(instance_role='viewer'))
