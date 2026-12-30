"""One private reminder per conversation, not a second delivery of a message."""
from contextlib import closing
from pathlib import Path
import sqlite3
from statistics import median
from timeit import repeat

from alembic import command
import pytest
from sqlalchemy import select

from core import web_push_notifications as push
from storage import messages_service as service, migrations, topic_list_setting
from storage.db import create_sqlite_engine, get_cached_sqlite_engine
from storage.migration_policy import classify_migration
from storage.models import agent_sessions, messages
from tests.test_mark_read_perf import _capture_sql_and_plans
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.test_topic_list import _chat, _event
from tests.two_rooms import in_every_room, open_conversation
from vibe.sse_broker import broker


@pytest.fixture
def conversation(request, management_http):  # noqa: F811
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        if request.param == 'chat':
            return request.param, _chat(conn)
    return request.param, open_conversation(request.param)


@in_every_room
def test_reminder_across_devices(conversation, management_http, monkeypatch):  # noqa: F811
    room, sid = conversation
    category = "session" if room == "chat" else "bot"
    engine = get_cached_sqlite_engine()
    first, second = management_http('owner'), management_http('owner')
    path = f'/api/sessions/{sid}/'
    events, badges = [], []
    monkeypatch.setattr(broker, 'publish', lambda kind, data: events.append((kind, data)))
    monkeypatch.setattr(push, 'schedule_badge_reconciliation', lambda *args: badges.append(args))

    def post(action, **body):
        response = first('POST', path + action, payload=body or None)
        assert response.status_code == 200, response.get_json()
        return response.get_json()

    def append(conn):
        return service.append(conn, scope_id=None, session_id=sid, platform='avibe', author='agent',
                              message_type='result', text='Answer')['id']

    def stamps():
        with engine.connect() as conn:
            clocks = conn.execute(select(agent_sessions.c.updated_at, agent_sessions.c.last_active_at)
                                  .where(agent_sessions.c.id == sid)).one()
            return tuple(clocks), dict(conn.execute(select(messages.c.id, messages.c.read_at)
                                                    .where(messages.c.session_id == sid)).all())

    def check(n):
        inbox = second('GET', '/api/inbox?unread_only=1').get_json()
        assert inbox['marked_unread'] == ([sid] if n else [])
        assert inbox['badge_total'] == inbox['unread_total'] == n
        assert inbox['unread_by_session'] == ({sid: n} if n else {})
        assert inbox['unread_by_category'][category] == n
        assert inbox['category_by_session'] == ({sid: category} if n else {})
        with engine.connect() as conn:
            for unread_only in (True, False):
                cards = service.list_inbox_sessions(conn, topics=True, unread_only=unread_only)['sessions']
                assert [c['unread_count'] for c in cards if c['session_id'] == sid] == ([] if unread_only and not n else [n])
            assert push._badge_count_for_user_key(conn, user_key='local', contexts={}, preferences={}) == n
        if room != 'main':
            tree = second('GET', '/api/topic-list').get_json()
            assert tree['root']['unread'] == n
            assert tree['unread_projects'] == ({sid: None} if n else {})
            assert next(row['unread'] for row in tree['root']['rows'] if row['id'] == sid) == n

    assert post('mark-unread')['updated'] == 0
    with engine.begin() as conn:
        mid = append(conn)
    assert post('mark-unread')['updated'] == 0
    assert not second('GET', '/api/inbox').get_json()['marked_unread']
    assert post('mark-read')['updated'] == 1
    before = stamps()
    assert before[1][mid]
    for cutoff in ({}, {'until_message_id': mid}):
        events.clear()
        badges.clear()
        result = post('mark-unread')
        assert result['updated'] == 1 and result['marked_unread'] == [sid]
        assert result['category_by_session'] == {sid: category}
        assert post('mark-unread') == {**result, 'updated': 0}
        assert len(badges) == 1
        [(kind, data)] = events
        assert kind == 'inbox.unread.changed' and data['delta'] == 1
        assert data['category_by_session'] == {sid: category}
        projected = _event(kind, data)
        assert projected['category_by_session'] == {sid: category}
        assert projected['marked_unread'] == [sid] and projected['unread_by_session'] == {sid: 1}
        assert post('mark-read', mark_read=False, on_screen=[mid])['updated'] == 0
        assert post('mark-read', mark_read=False, seen_revisions=[])['marked_unread'] == [sid]
        check(1)
        with engine.connect() as conn:
            assert service.session_unread_summary(conn, sid, topics=True) == {'unread_count': 0, 'first_unread_message_id': None}
        read = post('mark-read', **cutoff)
        assert read['updated'] == 1 and read['category_by_session'] == {}
        assert events[-1][1]['marked_unread'] == [] and events[-1][1]['delta'] == -1
        check(0)
        assert stamps() == before

    assert post('mark-unread')['updated'] == 1
    if room == 'chat':
        from storage.workbench_sessions_service import archive_session
        with engine.begin() as conn:
            archive_session(conn, sid)
        assert post('mark-unread')['updated'] == 0
        assert second('GET', '/api/inbox').get_json()['marked_unread'] == []
        assert second('GET', '/api/inbox').get_json()['badge_total'] == 0
        assert first('POST', path + 'restore').status_code == 200
        check(1)
    with engine.begin() as conn:
        for _ in range(3):
            append(conn)
    check(3)
    assert post('mark-unread')['updated'] == 0
    assert post('mark-read')['updated'] == 3
    assert stamps()[1][mid] == before[1][mid]
    check(0)


@pytest.mark.no_sqlite_template
def test_upgrade_and_mark_index_at_scale(tmp_path, capsys):
    parent, head = '20261227_0152', '20261228_0153'
    file = Path(__file__).parents[1] / 'storage/alembic/versions/20261228_0153_mark_unread.py'
    assert classify_migration(file).permitted == 'additive'
    path = tmp_path / 'old.sqlite'
    migrations.run_migrations(path, revision=parent)
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany('''INSERT INTO agent_sessions(id,agent_backend,agent_variant,session_anchor,native_session_id,
            status,metadata_json,created_at,updated_at) VALUES(?,'codex','default',?,'','active','{}','1','1')''',
                       [(f'chat-{i}', str(i)) for i in range(5000)])
        db.execute('''INSERT INTO messages(id,session_id,platform,author,type,content_text,content_json,
            metadata_json,created_at,updated_at,read_at)
            SELECT id,id,'avibe','agent','result','done','{}','{}','1','1','2' FROM agent_sessions''')
    cfg = migrations.alembic_config(path)
    migrations.run_migrations(path, revision=head)
    command.downgrade(cfg, parent)
    with closing(sqlite3.connect(path)) as db:
        assert 'marked_unread_at' not in {r[1] for r in db.execute('PRAGMA table_info(agent_sessions)')}
        assert db.execute('SELECT count(*) FROM messages WHERE read_at="2"').fetchone() == (5000,)
    command.upgrade(cfg, head)
    engine = create_sqlite_engine(path)
    try:
        with engine.begin() as conn:
            assert conn.scalar(select(agent_sessions.c.id).where(agent_sessions.c.marked_unread_at.is_not(None))) is None
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == 'chat-42').values(marked_unread_at='3'))
        for analyzed in (False, True):
            if analyzed:
                with engine.begin() as conn:
                    conn.exec_driver_sql('ANALYZE')
            for include in (False, True):
                def count(conn):
                    return service.unread_counts_by_session(conn, platform='avibe', include_marks=include)
                result, plans = _capture_sql_and_plans(engine, count)
                assert result == ({'chat-42': 1} if include else {})
                steps = [s for _, _, plan in plans for s in plan]
                assert not any(s.startswith(('SCAN agent_sessions', 'SCAN messages')) for s in steps), steps
                if include:
                    assert any('SEARCH agent_sessions' in s and 'ix_agent_sessions_marked' in s for s in steps), steps
                with engine.connect() as conn:
                    ms = 1000 * median(repeat(lambda: count(conn), number=1, repeat=15))
                with capsys.disabled():
                    print(f'5000 chats {analyzed=} {include=} median={ms:.3f}ms plan={steps}', flush=True)
    finally:
        engine.dispose()
