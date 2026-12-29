"""Large history must not mean hydrating old questions or adding work to the Inbox."""
from datetime import datetime, timedelta, timezone
from itertools import islice, product
from statistics import median
from time import perf_counter

from storage import message_todos
from storage.agent_session_rows import SESSION_ID_ALPHABET
from tests.test_inbox_perf import _capture_plans
from tests.test_partner_topic_talk import create, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from vibe.authorization import instance_owner_context


def test_only_open_and_recent_rows_reach_message_history(talk):  # noqa: F811
    engine, owner, _ = talk
    topic = create(owner, 'main')
    ids = ['top2222222'+''.join(t) for t in islice(product(SESSION_ID_ALPHABET, repeat=3), 5000)]
    old = (datetime.now(timezone.utc) - timedelta(days=365)).isoformat()
    with engine.begin() as conn:
        conn.exec_driver_sql('''INSERT INTO agent_sessions(id,session_anchor,title,native_session_id,agent_backend,agent_variant,
            status,visibility,metadata_json,created_at,updated_at,last_active_at)
            SELECT ?,?,?,?,agent_backend,agent_variant,status,visibility,metadata_json,created_at,updated_at,last_active_at
            FROM agent_sessions WHERE id=?''', [(sid, sid, sid, sid, topic) for sid in ids])
        conn.exec_driver_sql('''INSERT INTO messages(id,session_id,platform,author,type,source,content_text,content_json,metadata_json,
            created_at,updated_at) VALUES(?,?,'avibe','agent','output','agent','Read this line.','{}','{}',?,?)''',
            [('msg_'+sid, sid, old, old) for sid in ids])
        conn.exec_driver_sql('''INSERT INTO message_deliveries(id,session_id,room_id,state,priority,snapshot_sha256,dispatch_sha256,
            submitted_at,updated_at,snapshot_json,dispatch_text)
            VALUES(?,'ses_main',?,'queued','p1','hash','hash',?,?,'{}','yes')''', [('answer_'+sid, sid, old, old) for sid in ids])

    def read(path):
        times = []
        for _ in range(4):
            start = perf_counter()
            response = owner('GET', path)
            times.append(1000*(perf_counter()-start))
            assert response.status_code == 200, response.text[:300]
        return median(times[1:]), response.get_json()

    before, _ = read('/api/inbox')
    with engine.begin() as conn:
        conn.exec_driver_sql('''INSERT INTO message_todos(message_id,session_id,n,put_by,put_at,answered_delivery_id)
            VALUES(?,?,0,'agent',?,?)''', [('msg_'+sid, sid, old, 'answer_'+sid) for sid in ids])
        conn.exec_driver_sql('''INSERT INTO message_todos(message_id,session_id,n,put_by,put_at)
            VALUES(?,?,1,'owner',?)''', [('msg_'+sid, sid, old) for sid in ids[:200]])
    after, _ = read('/api/inbox')
    elapsed, data = read('/api/todos')
    assert len(data['todos']) == 200
    _, plans = _capture_plans(engine, lambda conn: message_todos.listed(conn, instance_owner_context()))
    marks, = [plan for sql, plan in plans if 'FROM message_todos t' in sql]
    history, = [(sql, plan) for sql, plan in plans if 'FROM messages INDEXED BY' in sql]
    assert history[0].count('?') < 250 and any('SEARCH messages' in part for part in history[1])
    assert any('ix_todos_open' in part for part in marks) and any('ix_todos_struck' in part for part in marks)
    assert any('SEARCH d ' in part for part in marks)
    answered, lookup = _capture_plans(engine, lambda conn: message_todos.answered_in(conn, ['answer_'+ids[0]]))
    assert answered == ['msg_'+ids[0]]
    assert len(lookup) == 1 and any('SEARCH message_todos USING INDEX ix_todos_answered' in part for part in lookup[0][1])
    _, press = _capture_plans(engine, lambda conn: message_todos.remember(
        conn, ids[0], 'answer_'+ids[0], 'msg_'+ids[0], None, [], button=True))
    assert press and all(any('SEARCH message_todos' in part and 'message_id=?' in part for part in plan)
                         for _, plan in press)
    print(f'GET /api/todos {elapsed:.2f} ms; Inbox {before:.2f} -> {after:.2f} ms; {marks}; {history[1]}')
