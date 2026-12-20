"""Focused checks for the E3 whiteboard mechanics and read-only measurements."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import sqlite3

from sqlalchemy import create_engine

from core.services.digest_question import question, validate
from storage import session_digest
from storage.models import metadata


REPORT = importlib.util.module_from_spec(
    importlib.util.spec_from_file_location("whiteboard_report", "scripts/whiteboard_report.py")
)
assert REPORT.__spec__ and REPORT.__spec__.loader
REPORT.__spec__.loader.exec_module(REPORT)


def test_digest_wrapper_subtracts_attention_and_asks_but_reader_keeps_compatibility():
    text = question(datetime(2026, 12, 20, tzinfo=timezone.utc), None, "English").text
    assert '"attention"' not in text
    assert '"relation": "asks"' not in text
    current = validate('{"doing":"testing","state":"advancing","refs":[],"changed":[],"notes":""}')
    assert current['warnings'] == [] and current['attention'] == 'none'
    parsed = validate('{"doing":"still waiting","state":"needs-owner","attention":"soon",'
                      '"refs":[{"relation":"asks","ref":"owner","text":"which way?"}]}')
    assert parsed["attention"] == "soon"
    assert parsed["refs"][0]["relation"] == "asks"


def test_digest_question_hands_in_bounded_open_envelopes():
    now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    text = question(now, None, "English", [
        {"subject": "Choose the release path", "expects": "reply", "when": "blocked",
         "created_at": "2026-12-20T10:00:00Z"},
    ]).text
    assert 'Your open envelopes (rows on the user\'s board; only you can close them):' in text
    assert '"Choose the release path" (reply, blocked, 2h)' in text


def test_answer_and_open_envelope_share_the_harness_clock(monkeypatch):
    """A UTC year boundary catches a roster or answer using the storage date instead of the local date."""
    import time

    import pytest

    from core.agent_input import AgentInputMetadata, answer_reference
    from core.services import who

    if not hasattr(time, 'tzset'):
        pytest.skip('requires process timezone support')
    instant = datetime(2026, 12, 31, 19, 23, 45, tzinfo=timezone.utc)
    created_at = '2026-12-31T19:23:45Z'
    try:
        with monkeypatch.context() as tz:
            tz.setenv('TZ', 'UTC-05:45')
            time.tzset()
            answer = answer_reference(created_at, 'body', subject='topic')
            metadata = AgentInputMetadata(answer=answer)
            header, reference, _ = metadata.render('ok', None, now=instant.astimezone()).splitlines()
            row = who._open_envelope({
                'message_id': 'm1', 'created_at': created_at, 'subject': 'topic',
                'expects': 'reply', 'when': 'today',
            }, instant + timedelta(days=2))
    finally:
        time.tzset()
    assert header == '[Now: 2027-01-01 01:08:45 UTC+05:45]'
    assert row['sent_time'] == answer['time'] == '01-01 01:08'
    assert row['sent_time'] in reference
    assert row['age_seconds'] == 2 * 86400


def test_who_prints_open_envelopes_with_sent_time_in_the_instance_zone(monkeypatch):
    """The line carries the same clock and zone as the [Now: ...] header; switch-off output stays byte for byte."""
    import time

    import pytest

    from core.services import who
    from vibe.who_output import render

    if not hasattr(time, 'tzset'):
        pytest.skip('requires process timezone support')
    now = datetime(2026, 12, 31, 19, 23, 45, tzinfo=timezone.utc)

    def items():
        return [
            {'message_id': 'm1', 'created_at': '2026-12-29T19:23:45Z', 'subject': 'Old "call"',
             'expects': 'reply', 'when': 'blocked'},
            {'message_id': 'm2', 'created_at': '2026-12-31T16:23:45Z', 'subject': 'Fresh',
             'expects': 'read', 'when': 'whenever'},
        ]

    def row(**extra):
        return dict(
            ref='#<sesaaaaaaaaaa>', title='T', state='idle', state_age_seconds=60, **{'from': None},
            own_line=None, doing='Goal', last=None, project=None, started_at=None, last_active_at=None,
            waits=[], **extra,
        )

    def text(r):
        return render({'session': r})

    try:
        with monkeypatch.context() as tz:
            tz.setenv('TZ', 'UTC-05:45')
            time.tzset()
            on = text(row(open_envelopes=[who._open_envelope(i, now) for i in items()]))
            off = text(row())
    finally:
        time.tzset()
    line = [ln for ln in on.splitlines() if 'open envelopes' in ln]
    assert line == ['  open envelopes: "Old \'call\'" (reply, blocked, 12-30 01:08, 2d ago)'
                    ' · "Fresh" (read, whenever, 12-31 22:08, 3h ago)']
    assert [ln for ln in on.splitlines() if ln not in line] == off.splitlines()
    assert 'envelope' not in off
    # A backend that sends no sent_time keeps today's line apart from the word "ago".
    legacy = text(row(open_envelopes=[{'subject': 'x', 'expects': 'reply', 'when': 'today', 'age_seconds': 3600}]))
    assert '  open envelopes: "x" (reply, today, 1h ago)' in legacy


def test_enabled_at_is_written_once_and_keeps_unknown_sections(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "state.sqlite"))
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?)",
            ("experimental.session-whiteboard", json.dumps({"enabled": False, "future": {"x": 1}}), "now"),
        )
        first = session_digest.update_settings(conn, {"enabled": True})
        second = session_digest.update_settings(conn, {"enabled": True})
    engine.dispose()
    assert first["enabled_at"] == second["enabled_at"]
    assert first["future"] == {"x": 1}


def test_roster_waits_use_unanswered_rows_and_indexed_queue_counts(tmp_path, monkeypatch):
    """Board state alone doesn't prove the roster excludes answered rows or batches queue counts."""
    from sqlalchemy import event
    from core.services.who import Roster
    from storage import envelopes
    from storage.models import message_deliveries
    from tests.test_open_envelopes import _ask
    from tests.test_inbox_questions import _chat, NOW, _at

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    engine = create_engine('sqlite://')
    metadata.create_all(engine)
    with engine.begin() as conn:
        _chat(conn, 'worker')
        _ask(conn, 'worker', 'pending', t=1)
        _ask(conn, 'worker', 'done', t=2)
        _ask(conn, 'worker', 'notice', t=3, expects='read')
        for n in range(2):
            conn.execute(message_deliveries.insert().values(
                id=f'queued{n}', session_id='worker', priority='p1', state='queued', snapshot_json='{}',
                dispatch_sha256='d', snapshot_sha256='s', submitted_at=_at(4), updated_at=_at(4),
            ))
        off = Roster(conn, 'worker', NOW).detail('worker')
        assert 'open_envelopes' not in off and 'queued_inputs' not in off['waits_detail']
        session_digest.update_settings(conn, {'enabled': True})
        envelopes.record_answer(conn, 'worker', 'done')
        plans = []

        def capture(connection, cursor, sql, params, *args):
            if sql.startswith('SELECT session_id, count(*) FROM message_deliveries'):
                plans.extend(row[3] for row in cursor.execute('EXPLAIN QUERY PLAN ' + sql, params))

        event.listen(conn, 'before_cursor_execute', capture)
        on = Roster(conn, 'worker', NOW).detail('worker')
        assert any('SEARCH' in p and 'session_id=? AND state=?' in p for p in plans), plans
        assert [item['message_id'] for item in on['open_envelopes']] == ['notice', 'done', 'pending']
        assert on['waits_detail']['queued_inputs'] == 2
        assert on['waits_detail']['reply_envelopes'] == ['pending']
        session_digest.update_settings(conn, {'enabled': False})
        assert Roster(conn, 'worker', NOW).detail('worker') == off
    engine.dispose()


def test_whiteboard_report_arithmetic_has_after_baseline_and_shares(tmp_path):
    path = tmp_path / "vibe.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE state_meta(key TEXT PRIMARY KEY, value_json TEXT);
        CREATE TABLE cache_requests(session_id TEXT, started_at TEXT, at TEXT,
            cache_read_tokens INTEGER, fresh_input_tokens INTEGER, input_tokens INTEGER);
        CREATE TABLE messages(id TEXT PRIMARY KEY, session_id TEXT, created_at TEXT,
            metadata_json TEXT, content_json TEXT, author TEXT DEFAULT 'agent');
        CREATE TABLE session_envelopes(message_id TEXT PRIMARY KEY, session_id TEXT, subject TEXT,
            subject_key TEXT, expects TEXT, when_ TEXT, created_at TEXT, closed_at TEXT,
            closed_by TEXT, closed_by_message_id TEXT, answered_at TEXT);
        CREATE TABLE session_digest_runs(id TEXT PRIMARY KEY, session_id TEXT, started_at TEXT,
            finished_at TEXT, outcome TEXT, model TEXT, fresh_tokens INTEGER, cache_read_tokens INTEGER,
            cache_write_tokens INTEGER, output_tokens INTEGER, seconds REAL, open_rows_handed_in INTEGER);
        CREATE TABLE message_answer_operations(session_id TEXT, principal TEXT, operation_id TEXT,
            request_id TEXT, fingerprint TEXT, choice TEXT, delivery_id TEXT, receipt_json TEXT);
    """)
    conn.execute("INSERT INTO state_meta VALUES (?,?)", (
        "experimental.session-whiteboard", json.dumps({"enabled": True, "enabled_at": "2026-12-10T00:00:00Z"}),
    ))
    day = datetime(2026, 12, 12, 12).astimezone()
    before = day - timedelta(days=4)
    conn.executemany("INSERT INTO cache_requests VALUES (?,?,?,?,?,?)", [
        ("before", before.isoformat(), before.isoformat(), 0, 100, 100),
        ("after", day.isoformat(), day.isoformat(), 100, 20, 120),
    ])
    conn.execute("INSERT INTO messages VALUES (?,?,?,?,?,'agent')", (
        "m1", "after", day.isoformat(), "{}",
        json.dumps({"envelope": {"subject": "A long enough decision", "closes": "old", "closes_matched": False}}),
    ))
    # A closes-only message creates no envelope row; count that attempt, but not a successful close.
    conn.executemany("INSERT INTO messages VALUES (?,?,?,'{}',?,'agent')", [
        (mid, "after", stamp.isoformat(),
         json.dumps({"envelope": {"closes": "old", "closes_matched": matched}}))
        for mid, stamp, matched in [("silent", day, False), ("matched", day, True), ("prior", before, False)]
    ])
    conn.execute("INSERT INTO session_envelopes VALUES (?,?,?,?,?,?,?,?,?,?,NULL)", (
        "m1", "after", "A long enough decision", "a long enough decision", "reply", "today",
        day.isoformat(), None, None, None,
    ))
    # Count by close date even when admission predates the window; cap the evidence, not the count.
    answered = datetime(2026, 12, 12, 10).astimezone()
    earlier = (answered - timedelta(days=2)).isoformat()
    conn.executemany(
        "INSERT INTO session_envelopes (message_id, subject, created_at, closed_at, closed_by, answered_at) "
        "VALUES (?,?,?,?,?,?)",
        [(str(i), f"Subject {i}", earlier, (answered + timedelta(minutes=i)).isoformat(),
          "owner" if i == 22 else "author", answered.isoformat()) for i in range(-1, 23)],
    )
    conn.execute("INSERT INTO session_digest_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
        "r1", "after", day.isoformat(), (day + timedelta(seconds=3)).isoformat(), "ready", "m",
        20, 100, 3, 4, 3.0, 1,
    ))
    # Only undelivered typed stale receipts count, once per operation, on the question's local day.
    conn.execute("INSERT INTO messages VALUES (?,?,?,?,?,'agent')", (
        "m2", "before", before.isoformat(), "{}", "{}",
    ))
    conn.executemany(
        "INSERT INTO message_answer_operations (session_id, operation_id, request_id, delivery_id, receipt_json) "
        "VALUES (?,?,?,?,?)",
        [
            (session, op, request, delivery, json.dumps({"outcome": outcome, "answer_kind": kind}))
            for session, op, request, delivery, outcome, kind in [
                ("after", "op-1", "m1", None, "stale", "text"),
                ("after", "op-2", "m1", None, "stale", "text"),
                ("after", "op-3", "m1", None, "stale", "choice"),
                ("after", "op-4", "m1", None, "already_handled", "text"),
                ("after", "op-5", "m1", "delivery", "stale", "text"),
                ("before", "op-6", "m2", None, "stale", "text"),
            ]
        ],
    )
    # The HTTP boundary strips the raw hint and writes terminal_source; only a bound Board answer retains its distinction.
    conn.executemany("INSERT INTO messages VALUES (?,?,?,?,'{}','user')", [
        (f'input-{i}', 'after', day.isoformat(), json.dumps({'quick_reply_for': 'm1', **metadata}))
        for i, metadata in enumerate([
            {'input_surface': 'board', 'terminal_source': {'type': 'browser', 'surface': 'main'}},
            *({'terminal_source': {'type': 'browser', 'surface': surface}}
              for surface in ('main', 'mini', 'ask_vibey', 'notification_reply')),
            {'terminal_source': {'type': 'unknown'}},
        ])
    ])
    # Questions and responses cross reporting windows. The answer and dismissal are not baseline events.
    conn.execute("INSERT INTO session_envelopes VALUES (?,?,?,?,?,?,?,?,?,?,NULL)", (
        'older', 'after', 'Old', 'old', 'read', 'today', before.isoformat(), day.isoformat(), 'owner', None,
    ))
    conn.execute("INSERT INTO messages VALUES (?,?,?,?,'{}','user')", (
        'answer', 'after', day.isoformat(), json.dumps({'answers_message': 'older', 'input_surface': 'board'}),
    ))
    conn.execute("INSERT INTO messages VALUES (?,?,?,?,'{}','user')", (
        'later', 'after', (day + timedelta(days=1)).isoformat(), json.dumps({'quick_reply_for': 'm1'}),
    ))
    conn.execute("UPDATE session_envelopes SET subject=? WHERE message_id='m1'", ('中' + 'a' * 59,))
    conn.commit()
    report = REPORT.report_window(conn, datetime(2026, 12, 12).date(), datetime(2026, 12, 12).date(),
                                 "2026-12-10T00:00:00Z")
    baseline = REPORT.report_window(conn, datetime(2026, 12, 3).date(), datetime(2026, 12, 9).date(), "baseline")
    conn.close()
    assert report["envelopes"]["count"] == 3  # opening declaration + two closes-only declarations
    assert report['envelopes']['closes_characters'] == 9
    assert report['envelopes']['long_subjects'] == 1
    assert report["parts"]["envelopes"] == report["envelopes"]["by_day"]["2026-12-12"]["estimated_tokens"]
    assert report["envelopes"]["closes_matched_false"] == 2
    assert report["envelopes"]["closes_matched_false_by_day"] == {"2026-12-12": 2}
    assert baseline["envelopes"]["closes_matched_false_by_day"] == {"2026-12-08": 1}
    assert report["envelopes"]["author_closes_after_answer"] == 21
    assert baseline["envelopes"]["author_closes_after_answer"] == 0
    assert report["envelopes"]["recent_author_closes_after_answer"] == [
        {"subject": f"Subject {i}", "answered_at": answered.isoformat(),
         "closed_at": (answered + timedelta(minutes=i)).isoformat()} for i in range(21, 1, -1)
    ]
    assert report["digest_runs"]["runs"] == 1
    # Both owner closures (the read above and row 22) fall in the interaction window.
    assert report['envelopes']['input_surface'] == {'board': 4, 'chat': 4, 'unknown': 1}
    assert report['envelopes']['rows'] == {'opened': 1, 'dismissed': 2, 'answered': 1, 'tapped': 6}
    assert not any(baseline['envelopes']['rows'].values())
    assert report["answers"]["stale_bound_replies"] == 2
    assert report["answers"]["stale_by_day"] == {"2026-12-12": 2}
    assert report["answers"]["stale_by_session"] == {"after": 2}
    assert baseline["answers"]["stale_by_day"] == {"2026-12-08": 1}
    assert report['parts']['answers'] == REPORT.token_count('[Answers: your message of MM-DD HH:MM, "..."]')
    assert report["answers"]["stale_day_basis"] == "request_message_created_at"
    assert report["prompt"]["cached_tokens"] > 0
    assert baseline["prompt"]["requests"] == 1
    assert abs(sum(report["share"].values()) - 1.0) < 1e-9
