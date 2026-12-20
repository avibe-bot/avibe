"""Focused checks for the E3 whiteboard mechanics and read-only measurements."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import sqlite3
from types import SimpleNamespace

from sqlalchemy import create_engine

from core.services.digest_question import question, validate
from modules.agents.vibey.instructions import project_context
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
        {"subject": "L" * 70, "expects": "read", "when": "whenever", "created_at": None},
    ]).text
    slot = [ln for ln in text.splitlines() if ln.startswith('Your open envelopes')]
    # A bare "3h" reads as a deadline, "only you can close them" is false (the user clears rows too), and a
    # model told nothing about closing may claim it closed a row. A cut subject says so; no date does not crash.
    assert slot == [
        'Your open envelopes (rows on the user\'s board; they stay until you or the user close them): '
        '"Choose the release path" (reply, blocked, 2h ago); "' + 'L' * 59 + '…" (read, whenever, 0s ago). '
        'In notes, name any that is no longer true; this digest closes none.'
    ]


def test_digest_wrapper_example_is_valid_json_and_asks_for_nothing_it_removed():
    """The prompt says 'exactly this shape': a trailing comma teaches a model invalid JSON (every digest 'repaired')."""
    text = question(datetime(2026, 12, 20, tzinfo=timezone.utc), None, "English").text
    start = text.index('{"doing"')
    example = json.loads(text[start:text.index('\n\ndoing is one line')])
    assert example['refs'][0]['relation'] == 'waits-on'
    assert 'still ask' not in text and 'wait on or are blocked on, and what changed' in text


def test_earlier_digest_block_does_not_reteach_attention_or_asks():
    now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    previous = validate('{"doing":"x","state":"needs-owner","attention":"urgent","refs":['
                        '{"relation":"asks","ref":"owner","text":"which way?"},'
                        '{"relation":"waits-on","ref":"external","text":"CI"}],"changed":[],"notes":""}')
    previous['finished_at'] = '2026-12-20T11:00:00+00:00'
    block = question(now, previous, "English").text.split('written ', 1)[1].split('\n', 1)[1].split('\n\n', 1)[0]
    earlier = json.loads(block)
    assert 'attention' not in earlier
    assert [r['relation'] for r in earlier['refs']] == ['waits-on']
    # The reader still stores both for the older digests that carry them.
    assert previous['attention'] == 'urgent' and previous['refs'][0]['relation'] == 'asks'


def test_needs_owner_without_an_owner_ref_is_not_a_warning():
    """`asks` is no longer requested, so a needs-owner digest cannot be faulted for lacking one."""
    result = validate('{"doing":"Waiting for a decision","state":"needs-owner","refs":[],"changed":[],"notes":""}')
    assert result['warnings'] == []


def test_message_envelope_module_is_the_decided_text():
    """The module is the Agent-facing contract; a stray blank line or edit changes every Session's cached prefix."""
    from pathlib import Path

    module = Path('core/prompts/message-envelope.md').read_text(encoding='utf-8')
    heading, body = module.split('\n', 1)
    assert heading == '## Message envelope'
    assert body == (
        'A message worth finding later may end with one line, above any buttons:\n'
        '<envelope subject="one line that stands alone" expects="reply|read" when="blocked|today|whenever" '
        'closes="an earlier subject"/>\n'
        "subject and closes are each optional; one is needed. Avibe removes the line and lists the message on the "
        "user's board under its subject, labelled reply (default: an answer is wanted) or read (news needing no "
        "answer); the same subject again updates its row. A row closes only when the user clears it or a later "
        "envelope of yours names it in closes, the earlier subject word for word; an answer or a button tap does "
        "not, and a row you leave alone stays as it is. With both, one row opens and another closes (answered, or "
        "changed: the new subject is true now); closes alone only closes. when: blocked = all your work stopped "
        "until they answer; today = needed in a day or two; whenever = no deadline (default). One envelope per "
        "message; two questions share one subject. Most messages carry none.\n"
    )


def test_system_blocks_name_the_envelope_module_in_both_languages(monkeypatch, tmp_path):
    """With the switch on the editor lists the module; a missing i18n entry would show the raw key."""
    from core.prompt_registry import join_prompt_blocks
    from modules.agents.vibey.prompt import system_prompt
    from modules.agents.vibey.prompt_snapshot import SnapshotStore, candidate_prefix, decide
    from modules.agents.vibey.system_blocks import split_system
    from tests.test_vibey_system_blocks import _shape

    monkeypatch.setattr('core.system_prompt_injection._session_whiteboard_enabled', lambda context: True)
    tools, files, sections = _shape(monkeypatch, 'web')
    system = system_prompt([t.spec.name for t in tools], join_prompt_blocks(sections), builtin_agent=True,
                           rg=True, project_context=project_context(files))
    prefix = candidate_prefix(tools, SimpleNamespace(hosted_tools={}), sections, files, builtin_agent=True, rg=True)
    snapshots = SnapshotStore(tmp_path)
    assert snapshots.save('s', decide(None, prefix, now=1., route=('route',), checkpoint_seq=0, cold=False).state,
                          snapshot=True)
    stored = snapshots.load('s').snapshot.prefix
    titles = {}
    for language in ('en', 'zh'):
        blocks = split_system(stored, language)
        assert ''.join(b.text for b in blocks) == system
        assert all(b.label and b.hint and 'systemBlocks.' not in b.label + b.hint for b in blocks)
        titles[language] = {b.id: b.label for b in blocks}['message-envelope-prompt']
    assert titles['en'] != titles['zh']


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
             'expects': 'reply', 'when': 'blocked', 'answered_at': '2026-12-30T00:00:00Z'},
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
    assert line == ['  open envelopes: "Old \'call\'" (reply, blocked, 12-30 01:08, 2d ago, answered)'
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


def _who_row(**extra):
    return dict(
        {'ref': '#<sesaaaaaaaaaa>', 'title': 'T', 'state': 'idle', 'state_age_seconds': 60, 'from': None,
         'own_line': None, 'doing': 'Goal', 'last': None, 'project': None, 'started_at': None,
         'last_active_at': None, 'waits': []}, **extra)


def test_open_envelopes_line_is_the_callers_and_the_one_session_not_every_row_of_all():
    """`vibe who --all` lists many Sessions: a peer's envelope subjects there are noise (and its rows are not the reader's)."""
    from vibe.who_output import _session, render

    mine = [{'subject': 'Mine', 'expects': 'reply', 'when': 'today', 'age_seconds': 60}]
    others = [{'subject': 'Theirs', 'expects': 'reply', 'when': 'today', 'age_seconds': 60}]
    assert not any('open envelopes' in ln for ln in _session(_who_row(open_envelopes=others)))
    assert any('open envelopes' in ln for ln in _session(_who_row(open_envelopes=others), show_open_envelopes=True))
    snapshot = {
        'hours': 6, 'you': _who_row(open_envelopes=mine), 'waiting_on_you': [], 'waiting_on_you_more': 0,
        'waiting_on_you_is_lower_bound': False, 'dispatched': [], 'waiting_on': {'waits': []},
        'sessions': {'yours': [_who_row(ref='#<sesbbbbbbbbbb>', open_envelopes=others)]}, 'remaining': 0,
    }
    text = render(snapshot)
    assert '"Mine"' in text and 'Theirs' not in text
    assert '"Theirs"' in render({'session': _who_row(open_envelopes=others)})


def test_session_id_view_omits_attention_unless_the_digest_has_one():
    """A digest that never said `attention` is stored as `none`; printing `| none` shows a field nobody asked for."""
    from vibe.who_output import _digest_full

    def view(attention):
        digest = {
            'has_digest': True, 'state': 'ready', 'cooldown_left_seconds': 0, 'currency': 'fresh', 'age_seconds': 60,
            'finished_at': '2026-12-20T10:00:00Z', 'attention': attention, 'refs': [], 'warnings': [],
            'tags': {'doing': 'Working', 'state': 'advancing', 'changed': '', 'notes': ''},
        }
        return '\n'.join(_digest_full({'digest': digest, 'session_id': 'ses1'}))

    assert 'advancing' in view('none') and 'advancing |' not in view('none') and '| none' not in view('none')
    assert 'advancing |' not in view(None)
    assert 'advancing | soon' in view('soon')


def test_waits_cap_open_envelopes_and_name_them_as_open_envelopes(tmp_path, monkeypatch):
    """Each unanswered row adds an item; 100 rows must not become a 7 KB line of `waits:`."""
    from core.services.who import Roster
    from storage import envelopes
    from tests.test_open_envelopes import _ask
    from tests.test_inbox_questions import _chat, NOW

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    engine = create_engine('sqlite://')
    metadata.create_all(engine)
    with engine.begin() as conn:
        _chat(conn, 'worker')
        for n in range(5):
            _ask(conn, 'worker', f'q{n}', t=n + 1, subject=f'Question {n}')
        session_digest.update_settings(conn, {'enabled': True})
        waits = Roster(conn, 'worker', NOW).detail('worker')['waits']
        assert [w for w in waits if 'nvelope' in w or w.startswith('+')] == [
            'open envelope "Question 4"', 'open envelope "Question 3"', 'open envelope "Question 2"', '+2 more',
        ], waits
        # A full first page of read-only rows leaves all older replies unshown.
        for n in range(100):
            _ask(conn, 'worker', f'read{n}', t=n + 6, expects='read')
        waits = Roster(conn, 'worker', NOW).detail('worker')['waits']
        assert waits == ['+5 more']
        for n in range(3):
            envelopes.record_answer(conn, 'worker', f'q{n}')
        assert Roster(conn, 'worker', NOW).detail('worker')['waits'] == ['+2 more']
    engine.dispose()


def test_answer_line_marks_a_cut_subject_and_first_line_with_an_ellipsis():
    """A cut subject looks whole; an Agent copying it into `closes` fails silently unless the cut shows."""
    from core.agent_input import answer_reference, input_answer

    created = '2026-12-20T10:00:00Z'
    whole = answer_reference(created, 'x', subject='S' * 80)
    assert whole['subject'] == 'S' * 80
    cut = answer_reference(created, 'x', subject='S' * 81)
    assert cut['subject'] == 'S' * 79 + '…' and len(cut['subject']) == 80
    line = answer_reference(created, 'long\n' + 'y' * 90)['first_line']
    assert line == 'long'
    line = answer_reference(created, '继' * 90)['first_line']
    assert line == '继' * 79 + '…'
    assert input_answer({'answers_message': 'm', '_answer_reference': cut}) == cut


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
