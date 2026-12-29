"""Who waits for whom: a Session keeps what it has in hand by name, others wait for it, and whoever waits is told when it ends.

Owner's yes 2026-12-29, on the scene of rc36: eight Sessions waited for one release lead, who did not know it.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from core.agent_input import AgentInputMetadata, harness_hint, harness_source
from core.handlers.matter_news import MatterNews
from core.runtime_work import RuntimeWorkItem
from core.session_turns import capture_scheduled_provenance
from storage import matters, message_deliveries
from storage.models import agent_runs
from tests.test_delegation_safety_net import harness  # noqa: F401

NOW = datetime(2026, 12, 29, 8, 0, tzinfo=timezone.utc)
LEAD, DESIGN, WRITER = 'sesA', 'sesB', 'sesC'


@pytest.fixture
def h(harness):  # noqa: F811
    harness.lane = MatterNews(harness.service)
    busy(harness, LEAD)
    return harness


def busy(h, sid, on=True):
    """A Watch of his stands, as it always does with a lead."""
    with h.engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM run_definitions WHERE id = 'w'")
        if on:
            conn.exec_driver_sql("INSERT INTO run_definitions (id, definition_type, session_id, enabled, created_at, updated_at, metadata_json) "
                                 "VALUES ('w', 'watch', ?, 1, '2026-12-29T09:00:00Z', '2026-12-29T09:00:00Z', '{}')", (sid,))


def turn(conn, sid, tid, *, at=NOW, state='terminal', began=None):
    """A Turn of this Session; ``began``: the Session whose letter it began with."""
    stamp = at.strftime('%Y-%m-%dT%H:%M:%SZ')
    conn.exec_driver_sql(
        "INSERT INTO message_deliveries (id, session_id, priority, state, dispatch_text, snapshot_json, snapshot_sha256, dispatch_sha256, delivery_history_json, version, submitted_at, updated_at) "
        "VALUES (?, ?, 'p3', 'retired', 'x', '{}', '', '', '{\"version\":1,\"events\":[]}', 1, ?, ?)", (f'd_{tid}', sid, stamp, stamp))
    conn.exec_driver_sql(
        "INSERT INTO session_turns (id, session_id, initial_delivery_id, state, backend, runtime_key, start_attempt_id, start_receipt_outcome, dispatch_text, dispatch_sha256, start_receipt_json, "
        "terminal_evidence_json, control_receipt_json, version, created_at, updated_at, started_at, terminal_at, terminal_outcome) "
        "VALUES (?, ?, ?, ?, 'vibey', 'k', ?, 'accepted', 'x', '', '{}', '{}', '{}', 1, ?, ?, ?, ?, ?)",
        (tid, sid, f'd_{tid}', state, f'att_{tid}', stamp, stamp, stamp, *((stamp, 'completed') if state == 'terminal' else (None, None))))
    if began:
        conn.exec_driver_sql("INSERT INTO agent_runs (id, run_type, status, source_kind, source_actor, session_id, delivery_id, created_at, updated_at, metadata_json) "
                             "VALUES (?, 'agent_run', 'succeeded', 'agent', ?, ?, ?, ?, ?, '{}')", (f'r_{tid}', began, sid, f'd_{tid}', stamp, stamp))
    return tid


def hold(h, sid, doing, *, tid=None, at=NOW):
    with h.engine.begin() as conn:
        return matters.hold(conn, sid, tid or 'none', doing, at)


def wait(h, sid, name, after, message='push it', *, at=NOW, **more):
    with h.engine.begin() as conn:
        matters.wait(conn, sid, name, {'after': after, 'message': message}, at, **more)


async def told(h):
    """Every input the lane makes now: to whom, the line above it, and what follows, as an Agent reads it."""
    known = {row.id for row in h.engine.connect().execute(agent_runs.select()).all()}
    for _ in range(9):
        items, _ = h.lane.scan(limit=8, occupied=frozenset(), cursor=None)
        if not items:
            break
        for item in items:
            assert isinstance(item, RuntimeWorkItem) and await h.lane.process(item)
    with h.engine.connect() as conn:
        rows = [row for row in conn.execute(agent_runs.select().order_by(agent_runs.c.created_at)).mappings() if row['id'] not in known]
    news = []
    for row in rows:
        spec = {'task_trigger_kind': 'agent_run', 'source_kind': row['source_kind'], 'source_actor': row['source_actor'], **json.loads(row['metadata_json'])}
        label, hint = harness_source(spec), harness_hint(spec)
        first, rest = AgentInputMetadata(harness_source=label, harness_hints=(hint,) if hint else (), speaks_by_send=True).render(
            row['prompt'], SimpleNamespace(include_time_info=False, include_user_info=True)).split('\n', 1)
        assert first == f'[Harness: {label}]'
        news.append((row['session_id'], label, rest))
    return news


@pytest.mark.asyncio
@pytest.mark.parametrize('how,line', [('done', 'rc36 of sesA is done: "signed, the test machine is free"'), ('dropped', 'rc36 of sesA was dropped: "signed, the test machine is free"')])
async def test_everybody_who_waits_is_woken_once_with_both_facts(h, how, line):
    hold(h, LEAD, {'rc36': 'signing the Mac build', 'test machine': 'taken'})
    wait(h, DESIGN, 'dark cards', 'sesA/rc36', 'push it, then onto test-app')
    wait(h, WRITER, 'walk', 'sesA/RC36', 'walk it')
    assert await told(h) == []
    hold(h, LEAD, {'rc36': {how: 'signed,  the test machine is free'}})
    news = await told(h)
    assert [(sid, above) for sid, above, _ in news] == [(DESIGN, line), (WRITER, line)]
    assert news[0][2].startswith('[Next, written by you 12-29 ') and news[0][2].endswith(', not by the user]\npush it, then onto test-app')  # No quotation.
    hold(h, LEAD, {'rc36': {how: 'signed'}})  # Said again by habit.
    assert await told(h) == []
    with h.engine.connect() as conn:
        assert not matters.waits(conn, DESIGN) and [row['name'] for row in matters.in_hand(conn, LEAD)] == ['test machine']


@pytest.mark.asyncio
async def test_a_wait_is_kept_only_for_what_is_there_and_the_refusal_names_what_is(h):
    hold(h, LEAD, {'rc36': 'signing', 'test machine': 'taken'})
    with h.engine.begin() as conn:
        for after, why in (('sesA/rc35', 'sesA has only these in hand: sesA/rc36, sesA/test machine'), ('sesC/x', 'sesC has nothing in hand by name; write to it instead'),
                           ('nobody/x', '"nobody/x" is neither a matter of another Session nor a message you sent the user'), ('sesB/x', '"sesB/x" is your own; it wakes nobody'),
                           ('sesB/77', '"sesB/77" is your own; it wakes nobody'), (None, 'it does not say what it waits for')):
            with pytest.raises(matters.WrongName) as refused:
                matters.wait(conn, DESIGN, 'cards', {'after': after, 'message': 'go'}, NOW)
            assert str(refused.value) == why
        assert not matters.waits(conn, DESIGN)


@pytest.mark.asyncio
async def test_who_names_what_has_just_ended_is_woken_at_once(h):
    hold(h, LEAD, {'rc36': 'signing'})
    hold(h, LEAD, {'rc36': {'done': 'out'}})
    wait(h, DESIGN, 'cards', 'sesA/rc36')
    assert [(sid, above) for sid, above, _ in await told(h)] == [(DESIGN, 'rc36 of sesA is done: "out"')]
    hold(h, LEAD, {'rc36': 'again, a second build'})  # A new one of the same name is in hand.
    wait(h, DESIGN, 'cards', 'sesA/rc36')
    assert await told(h) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('wrote', [False, True])
async def test_done_and_nobody_waits_is_told_to_whoever_asked(h, wrote):
    """Unless the maker has written to him since."""
    from tests.test_agent_messages import _send

    with h.engine.begin() as conn:
        turn(conn, LEAD, 'asked', began=WRITER)
    hold(h, LEAD, {'fix': 'reading the code'}, tid='asked')
    if wrote:
        _send(h.engine, 'report', sender=LEAD, receiver=WRITER)
        with h.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE agent_messages SET created_at = ?", ((NOW + timedelta(minutes=1)).isoformat(),))
            conn.exec_driver_sql("UPDATE agent_runs SET status = 'succeeded'")
    hold(h, LEAD, {'fix': {'done': 'merged'}}, at=NOW + timedelta(minutes=2))
    assert [(sid, above) for sid, above, _ in await told(h)] == ([] if wrote else [(WRITER, 'fix of sesA is done: "merged"; nobody waits for it')])
    hold(h, LEAD, {'fix': {'done': 'merged'}}, tid='asked', at=NOW + timedelta(minutes=3))  # Said again by habit.
    assert await told(h) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('ended,watches,asks', [(9, True, False), (10, True, True), (0, False, True)])
async def test_the_maker_is_asked_once_where_somebody_waits(h, ended, watches, asks):
    """After ten Turns with the same words, or when he does nothing any more. A Watch of a lead always stands, so he never is idle."""
    with h.engine.begin() as conn:
        turn(conn, LEAD, 'first')
    busy(h, LEAD, watches)
    hold(h, LEAD, {'rc36': 'signing', 'nobody waits for this': 'x'}, tid='first')
    wait(h, DESIGN, 'cards', 'sesA/rc36')
    with h.engine.begin() as conn:
        for n in range(ended):
            turn(conn, LEAD, f'later_{n}', at=NOW + timedelta(minutes=n + 1))
    assert [(sid, above) for sid, above, _ in await told(h)] == ([(LEAD, '1 is waiting for your rc36, which still says "signing"')] if asks else [])
    with h.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_runs SET status = 'succeeded'")
        for n in range(20, 40):
            turn(conn, LEAD, f'later_{n}', at=NOW + timedelta(minutes=n + 1))
    assert len(await told(h)) == (0 if asks else 1)  # Once for each matter.
    assert h.lane.scan(limit=8, occupied=frozenset(), cursor=None) == ([], False)  # And then it is not looked at again.


@pytest.mark.asyncio
@pytest.mark.parametrize('minutes,asks', [(0, False), (29, False), (31, True)])
async def test_a_maker_is_left_alone_for_half_an_hour(h, minutes, asks):
    """He has just written where it stands, and the one question would be spent on that."""
    ended = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    with h.engine.begin() as conn:
        turn(conn, LEAD, 'long ago')
        turn(conn, LEAD, 'last', at=ended)
    busy(h, LEAD, False)
    hold(h, LEAD, {'rc36': 'signing'}, tid='last', at=ended)
    wait(h, DESIGN, 'cards', 'sesA/rc36')
    assert [sid for sid, _, _ in await told(h)] == [LEAD] * asks


@pytest.mark.asyncio
async def test_new_words_are_an_answer_to_the_question_before_it_is_asked(h):
    with h.engine.begin() as conn:
        for n in range(12):
            turn(conn, LEAD, f't{n}', at=NOW + timedelta(minutes=n))
    hold(h, LEAD, {'rc36': 'signing'}, tid='t0')
    wait(h, DESIGN, 'cards', 'sesA/rc36')
    hold(h, LEAD, {'rc36': 'uploading'}, tid='t11', at=NOW + timedelta(minutes=11))
    assert await told(h) == []


@pytest.mark.asyncio
async def test_a_maker_who_waits_for_somebody_himself_is_not_asked(h):
    busy(h, LEAD, False)
    hold(h, LEAD, {'rc36': 'waits for the walk'})
    hold(h, WRITER, {'walk': 'x'})
    wait(h, LEAD, 'rc36', 'sesC/walk')
    wait(h, DESIGN, 'cards', 'sesA/rc36')
    assert [sid for sid, _, _ in await told(h)] == [WRITER]  # Who rests at the end of the line is the one to ask.


@pytest.mark.asyncio
async def test_a_circle_is_told_to_everybody_in_it_and_only_where_it_is_one(h):
    hold(h, LEAD, {'rc36': 'needs the cards'})
    hold(h, DESIGN, {'cards': 'needs the machine', 'other': 'x'})
    wait(h, LEAD, 'rc36', 'sesB/cards')
    wait(h, DESIGN, 'other', 'sesA/rc36')  # Not the matter the lead waits for: no circle that anybody could be sure of.
    with h.engine.begin() as conn:
        assert matters.circles(conn, DESIGN, NOW) == 0
    wait(h, DESIGN, 'cards', 'sesA/rc36')
    with h.engine.begin() as conn:
        assert matters.circles(conn, DESIGN, NOW) == 1
        assert [row['name'] for row in matters.waits(conn, DESIGN)] == ['other'] and not matters.waits(conn, LEAD)
    line = 'nobody goes on here, each waits for the next: sesB/cards -> sesA/rc36'
    assert sorted((sid, above) for sid, above, _ in await told(h)) == [(LEAD, line), (DESIGN, line)]


@pytest.mark.asyncio
async def test_who_waits_for_a_session_that_is_put_away_is_told(h):
    from storage.workbench_sessions_service import archive_session

    hold(h, LEAD, {'rc36': 'signing'})
    hold(h, DESIGN, {'cards': 'x'})
    wait(h, DESIGN, 'cards', 'sesA/rc36')
    wait(h, LEAD, 'cards', 'sesB/cards')
    with h.engine.begin() as conn:
        archive_session(conn, LEAD)
        assert not matters.in_hand(conn, LEAD) and not matters.waits(conn, LEAD)
    assert [(sid, above) for sid, above, _ in await told(h)] == [(DESIGN, 'sesA is put away, and rc36 with it')]


def test_the_maker_hears_how_many_wait_and_again_only_when_they_are_more(h):
    hold(h, LEAD, {'rc36': 'signing'})
    wait(h, DESIGN, 'cards', 'sesA/rc36')
    with h.engine.begin() as conn:
        assert matters.waiting_lines(conn, LEAD) == ['[1 is waiting for your rc36]']
        matters.take_over(conn, LEAD, [], 'msg_1')
        assert matters.waiting_lines(conn, LEAD) == []
        matters.wait(conn, WRITER, 'walk', {'after': 'sesA/rc36', 'message': 'walk it'}, NOW)
        assert matters.waiting_lines(conn, LEAD) == ['[2 are waiting for your rc36]']


def test_named_again_it_keeps_what_is_not_said_and_null_drops_it(h):
    hold(h, LEAD, {'rc36': 'signing', 'rc37': 'x'})
    wait(h, DESIGN, 'cards', 'sesA/rc36', 'push it')
    with h.engine.begin() as conn:
        matters.wait(conn, DESIGN, 'Cards', {'after': 'sesA/rc37'}, NOW)
        assert [(row['name'], row['message'], row['on_key']) for row in matters.waits(conn, DESIGN)] == [('cards', 'push it', 'rc37')]
        matters.wait(conn, DESIGN, 'cards', {'message': 'walk it'}, NOW)
        assert [(row['message'], row['on_key']) for row in matters.waits(conn, DESIGN)] == [('walk it', 'rc37')]
        matters.wait(conn, DESIGN, 'cards', None, NOW)
        assert not matters.waits(conn, DESIGN) and matters.waiting_for(conn, LEAD) == {}


@pytest.mark.parametrize('value', [3, ['x'], {'done': 'x', 'dropped': 'y'}, {'status': 'x'}, {'done': 3}])
def test_what_is_neither_a_line_nor_an_end_is_told_and_changes_nothing(h, value):
    hold(h, LEAD, {'rc36': 'signing'})
    assert hold(h, LEAD, {'rc36': value}) == ['"rc36" in doing was not kept: write one line, or {"done": "…"} or {"dropped": "…"}.']
    with h.engine.connect() as conn:
        assert [row['line'] for row in matters.in_hand(conn, LEAD)] == ['signing']


def test_the_look_for_who_waits_goes_by_the_waits(h):
    with h.engine.connect() as conn:
        plan = [row[3] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + matters.SOMEBODY_WAITS)]
    assert any('ix_waits_matter' in step for step in plan) and not any('SCAN m' in step or 'SCAN t' in step for step in plan), plan


@pytest.mark.asyncio
async def test_each_news_is_an_input_of_its_own(h):
    """What a Session told itself stands under the matter it wrote it for, and never under another."""
    hold(h, LEAD, {'rc36': 'signing', 'machine': 'taken'})
    wait(h, DESIGN, 'cards', 'sesA/rc36')
    wait(h, DESIGN, 'walk', 'sesA/machine', 'walk it')
    hold(h, LEAD, {'rc36': {'done': 'signed'}, 'machine': {'done': 'free'}})
    assert len(await told(h)) == 2
    with h.engine.connect() as conn:
        spec = [json.loads(row) for row in conn.execute(agent_runs.select().with_only_columns(agent_runs.c.metadata_json).where(agent_runs.c.source_actor == 'matter')).scalars()]

    def identity(name, facts):
        context = SimpleNamespace(message_id=None, platform_specific={'task_trigger_kind': 'agent_run', **facts})
        return message_deliveries.message_merge_identity({'id': name, 'metadata': {'scheduled_provenance': capture_scheduled_provenance(context)}})

    assert identity('one', spec[0]) != identity('two', spec[1])
    plain = [{key: value for key, value in each.items() if key != 'matter'} for each in spec]
    assert identity('one', plain[0]) == identity('two', plain[1])  # It is the matter that keeps them apart.
