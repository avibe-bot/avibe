"""The closing slip of Claude Code, Codex, OpenCode and Antigravity: read where the Turn of every program ends.

The owner, 2026-12-30: why only Vibey, treat all alike. How Vibey takes it is in ``tests/test_closing_slip.py``, over the same road.
"""
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from core import closing_slip
from core.speaking_texts import unheard_line
from core.message_output import MessageOutput, stop_output_for, terminal_turn_output
from storage import matters, message_deliveries as store, turn_speech
from storage.background_turn_runs import run_update_event_transaction
from tests.test_other_backends_speak import accept, begin, chat, management_http, partner, said, talk  # noqa: F401
from tests.test_vibey_agent import _context, _Harness

WAITER = 'sesk8m4q2p7x'
pytestmark = pytest.mark.asyncio


@pytest.fixture
def world(chat, tmp_path):  # noqa: F811
    """This Session has the machine in hand, and somebody waits for it."""
    with chat.engine.begin() as conn:
        turn_speech.set_slip(conn, True)
        conn.exec_driver_sql("INSERT INTO agent_sessions (id, agent_backend, agent_variant, session_anchor, native_session_id, status, visibility, pinned, agent_status, metadata_json, created_at, updated_at) "
                             "VALUES (?, 'vibey', 'vibey', 'x', 'x', 'active', 'background', 0, 'idle', '{}', 'n', 'n')", (WAITER,))
        now = datetime.now(timezone.utc)
        matters.hold(conn, chat.sid, 'none', {'machine': 'taken'}, now)
        matters.hold(conn, WAITER, 'none', {'cards': 'drawn'}, now)
        matters.wait(conn, WAITER, 'cards', {'after': f'{chat.sid}/machine', 'message': 'push it'}, now)
    h, ends = _Harness(chat.engine, tmp_path, 'avibe', [], session_id=chat.sid), []
    h.controller.session_turns.on_terminal_result = lambda _context, *, terminal_evidence, is_error, settled_by, **_: ends.append((terminal_evidence, is_error, settled_by))

    def turn(tid='turn_one', text='What is left?', delivery=None, told=True):
        """``told``: he hears something in it, so that its end is about the slip alone."""
        if delivery:
            with chat.engine.begin() as conn:
                store.claim_start_batch(conn, turn_id=tid, session_id=chat.sid, backend=chat.backend, deliveries=[delivery], dispatch_text=delivery['dispatch_text'])
                assert accept(conn, tid)
        else:
            begin(chat, text, tid)
        if told:
            with chat.engine.begin() as conn:
                conn.exec_driver_sql("INSERT INTO agent_messages (room_message_id, sender_session_id, receiver_session_id, wished, held_state, reply_wanted, created_at, sender_turn_id)"
                                     " VALUES (?, ?, ?, 'room', 'room', 0, '9999-12-27T00:00:00Z', ?)", (f'msg_{tid}', chat.sid, chat.sid, tid))
        context = _context('avibe', chat.sid, turn_id=tid, delivery_id=delivery['id'] if delivery else chat.wakes[-1]['id'])
        with chat.engine.connect() as conn:
            facts = turn_speech.facts(conn, tid)
        context.platform_specific.update(agent_session_target={'id': chat.sid, 'agent_backend': chat.backend}, vibe_agent_backend=chat.backend,
                                         **{key: True for key in ('speaks_by_send', 'slip') if facts.get(key)})
        return context

    async def ending(context, final, output=None, **more):
        """Its last message, by the real dispatcher, and the end of the Turn, by the real writer."""
        await h.controller.emit_agent_message(context, 'result', final, output=output or terminal_turn_output(), **more)
        evidence, is_error, settled_by = ends.pop()
        with run_update_event_transaction(chat.engine) as conn:
            store.terminalize_turn(conn, context.platform_specific['turn_token'], outcome='canceled' if settled_by == 'stopped' else 'failed' if is_error else 'completed',
                                   settled_by=settled_by or 'terminal_result', evidence_kind='terminal_result', evidence=evidence)
        return evidence

    def look(sql, *args):
        with chat.engine.connect() as conn:
            return conn.exec_driver_sql(sql, args).all()

    def lines():
        """What waits for the Session as its next input."""
        return [row[0] for row in look("SELECT dispatch_text FROM message_deliveries WHERE session_id=? AND state='queued' AND dedupe_key LIKE 'closing_net:%' ORDER BY submitted_at", chat.sid)]

    def told():
        with chat.engine.connect() as conn:
            return closing_slip.untold(conn, chat.sid, None)

    return SimpleNamespace(h=h, chat=chat, turn=turn, ending=ending, look=look, lines=lines, told=told,
                           woken=lambda: [json.loads(row[0])['words'] for row in look('SELECT facts_json FROM matter_news WHERE session_id=?', WAITER)],
                           in_hand=lambda: dict(map(tuple, look('SELECT key, line FROM session_matters WHERE session_id=? AND ended IS NULL', chat.sid))),
                           steps=lambda: [row['content_text'] for row in h.rows('assistant')])


DONE = '{"doing": {"machine": {"done": "free again"}, "quote": "with him"}, "next": {"b": {"after": "sesk8m4q2p7x/cards", "message": "go"}}}'


async def test_what_it_says_is_kept_and_whoever_waited_is_woken(world):
    context = world.turn()
    evidence = await world.ending(context, DONE)
    assert world.woken() == ['free again'] and world.in_hand() == {'quote': 'with him'}
    assert [tuple(row) for row in world.look('SELECT name, message FROM session_waits WHERE session_id=?', world.chat.sid)] == [('b', 'go')]
    assert world.steps() == [] and said(world.chat) == [('user', 'What is left?')]  # Nobody is shown it.
    assert not evidence.get('last_words') and world.lines() == [] and world.told() == []
    assert world.look('SELECT line FROM session_who_lines WHERE session_id=?', world.chat.sid) == [('quote: with him',)]
    # A Turn that ends a second time after a restart does not take it again.
    engine, tid = world.chat.engine, context.platform_specific['turn_token']
    closing_slip.end_of_turn(engine, world.chat.sid, tid, '{"doing": {"quote": {"done": "sent"}}}')
    assert world.in_hand() == {'quote': 'with him'}


async def test_words_beside_it_come_back_and_the_slip_does_not(world):
    evidence = await world.ending(world.turn(told=False), f'It is 42.\n{DONE}')
    assert evidence['last_words'] == len('It is 42.') and world.steps() == ['It is 42.'] and world.woken() == ['free again']
    [line] = world.lines()
    assert line.startswith(unheard_line('HERE').partition('HERE')[0]) and 'doing' not in line


@pytest.mark.parametrize('told', [False, True])
@pytest.mark.parametrize('final', ['{}', DONE, '', '<silent></silent>'])
async def test_who_asked_and_was_told_nothing_is_asked_about_once(world, final, told):
    """"Without running any tools" was obeyed by Codex with a bare slip, 4 of 5 times, and nobody asked it (2026-12-30)."""
    await world.ending(world.turn(told=told), final)
    if told:
        assert world.lines() == []
        return
    [line] = world.lines()
    assert line.startswith(unheard_line('HERE').partition('HERE')[0])
    with world.chat.engine.connect() as conn:
        row = dict(conn.exec_driver_sql("SELECT * FROM message_deliveries WHERE session_id=? AND state='queued'", (world.chat.sid,)).mappings().one())
    await world.ending(world.turn('turn_two', delivery=row, told=False), '{}')
    assert world.lines() == []  # Once: it may have had nothing to say.


async def test_a_wait_that_nothing_would_end_is_its_next_input_and_once(world):
    wrong = '{"doing": {"quote": "with him"}, "next": {"a": {"after": "nobody/x", "message": "x"}}}'
    why = '"nobody/x" is neither a matter of another Session nor a message you sent the user.'
    await world.ending(world.turn(), wrong)
    assert world.lines() == [f'[Nothing would wake you for this in your next. "a": {why} Write it again with what is there, or with null.]']
    assert world.told() == [] and world.in_hand() == {'machine': 'taken', 'quote': 'with him'}  # The rest of it counts.
    with world.chat.engine.connect() as conn:
        row = dict(conn.exec_driver_sql("SELECT * FROM message_deliveries WHERE session_id=? AND state='queued'", (world.chat.sid,)).mappings().one())
    await world.ending(world.turn('turn_two', delivery=row), wrong)
    assert world.lines() == [] and world.told() == [f'Your next "a" was not kept: {why}']


async def test_both_come_back_together(world):
    await world.ending(world.turn(told=False), 'It is 42.\n{"next": {"a": {"after": "nobody/x"},}')
    [line] = world.lines()
    assert line.count('\n') == 1 and 'nobody reads the final message' in line and 'Your last slip was not read' in line
    assert world.told() == []


async def test_what_stands_beside_its_work_counts_at_once_and_is_no_step(world):
    context, emit = world.turn(), world.h.controller.emit_agent_message
    await emit(context, 'assistant', 'I look.\n{"doing": {"machine": {"done": "free again"}}, "next": {"b": {"after": "sesk8m4q2p7x/cards", "message": "go"}}}')
    await emit(context, 'assistant', '{"doing": {"quote": "reading"}}')
    await emit(context, 'assistant', 'The answer is {"a": 1}.')  # Other JSON is part of the words.
    # An answer that does not end the Turn: his next words had joined.
    assert await emit(context, 'result', '{"doing": {"quote": "asked"}}', output=MessageOutput(completes_turn=False, completes_run=False, idempotency_key='native_7'))
    assert world.woken() == ['free again'] and world.in_hand() == {'quote': 'asked'} and world.steps() == ['I look.', 'The answer is {"a": 1}.']
    assert world.look('SELECT 1 FROM session_waits WHERE session_id=?', world.chat.sid) == []  # What it waits for, with its end.
    await world.ending(context, '')
    assert [tuple(row) for row in world.look('SELECT name, message FROM session_waits WHERE session_id=?', world.chat.sid)] == [('b', 'go')]
    assert world.told() == []


@pytest.mark.parametrize('said_last', [DONE, '{"doing": {"machine": {"done": "fr', ''], ids=['whole', 'half', 'nothing'])
@pytest.mark.parametrize('how', ['stopped', 'failed'])
async def test_of_a_turn_that_was_cut_nothing_is_taken_and_nothing_half_is_shown(world, how, said_last):
    """Not what its last text says, whole or half, nor what it had said before of what it would wait for: the work was not done."""
    context = world.turn()
    await world.h.controller.emit_agent_message(context, 'assistant', 'I look.\n{"next": {"b": {"after": "sesk8m4q2p7x/cards", "message": "go"}}}')
    await world.h.controller.emit_agent_message(context, 'assistant', 'I look on.\n{"doing": {"machine": {"do')
    output = stop_output_for(None) if how == 'stopped' else terminal_turn_output()
    await world.ending(context, said_last, output=output, is_error=how == 'failed', level='silent')
    assert world.woken() == [] and world.in_hand() == {'machine': 'taken'} and world.lines() == [] and world.told() == []
    assert world.steps() == ['I look.', 'I look on.'] and world.look('SELECT 1 FROM session_waits WHERE session_id=?', world.chat.sid) == []


async def test_who_ends_as_ever_is_told_once(world):
    for n, told in enumerate(([closing_slip.NEWS], [])):
        await world.ending(world.turn(f'turn_{n}', f'Question {n}'), '<silent>Noted.</silent>')
        assert world.told() == told
        with world.chat.engine.begin() as conn:
            closing_slip.told_with(conn, world.chat.sid, f'msg_{n}')
    assert world.lines() == []


async def test_what_a_script_reads_is_no_slip(world, monkeypatch):
    monkeypatch.setattr(world.h.controller.message_dispatcher, '_who_waits_for_the_end', lambda *_: (False, True))
    evidence = await world.ending(world.turn(), DONE)
    assert evidence['result_text'] == DONE and world.woken() == [] and world.lines() == []


@pytest.mark.parametrize('wrote_one', [False, True])
async def test_without_the_switch_what_looks_like_one_is_an_answer_but_for_who_wrote_them_before(world, wrote_one):
    if wrote_one:
        await world.ending(world.turn('turn_before', 'Before'), '{"doing": {"quote": "with him"}}')
    with world.chat.engine.begin() as conn:
        turn_speech.set_slip(conn, False)
    evidence = await world.ending(world.turn('turn_after', 'As JSON, please', told=False), '{"doing": "report"}')
    assert bool(evidence.get('last_words')) is bool(world.lines()) is (not wrote_one)  # Without it a bare end says that there is nothing to say.
    assert world.steps() == ([] if wrote_one else ['{"doing": "report"}']) and 'report' not in world.in_hand().values()


@pytest.mark.parametrize('late', ['another Turn runs', 'it was stopped'])
@pytest.mark.parametrize('kind', ['result', 'assistant'])
async def test_what_comes_too_late_ends_nothing(world, monkeypatch, late, kind):
    context = world.turn()
    if late == 'it was stopped':
        with run_update_event_transaction(world.chat.engine) as conn:
            store.terminalize_turn(conn, 'turn_one', outcome='canceled', settled_by='stopped', evidence_kind='terminal_result', evidence={})
    else:
        monkeypatch.setattr(world.h.controller.message_dispatcher, '_is_current_runtime_turn', lambda *_: False)
    await world.h.controller.emit_agent_message(context, kind, f'Done.\n{DONE}', output=terminal_turn_output() if kind == 'result' else None)
    assert world.woken() == [] and world.in_hand() == {'machine': 'taken'} and not any('doing' in step for step in world.steps())


async def test_a_restart_between_the_slip_and_the_end_loses_no_line(world):
    """The program hands its last text over a second time: the slip counts once, and the Session still hears that its wait was refused."""
    context, wrong = world.turn(), '{"doing": {"machine": {"done": "free again"}}, "next": {"a": {"after": "nobody/x", "message": "x"}}}'
    first = closing_slip.end_of_turn(world.chat.engine, world.chat.sid, 'turn_one', wrong)
    evidence = await world.ending(context, wrong)
    assert evidence['in_vain'] == first.in_vain and world.lines() == [first.in_vain] and world.woken() == ['free again'] and world.told() == []


@pytest.mark.parametrize('final,shown', [
    ('It is 42.\n{"doing": {"quote": "with him"}}', 'It is 42.'), ('{"doing": {"quote": "with him"}}', 'quote: with him'), ('{"answer": 42}', '{"answer": 42}')])
async def test_one_written_by_habit_is_not_shown_where_somebody_reads_the_text(world, final, shown):
    """A script's letter began the Turn, so it was asked for no slip; its memory has a hundred."""
    context = world.turn()
    for key in ('speaks_by_send', 'slip'):
        del context.platform_specific[key]
    await world.ending(context, final)
    assert said(world.chat)[-1] == ('agent', shown) and world.woken() == [] and world.in_hand() == {'machine': 'taken'}


async def test_it_reads_the_same_words_and_only_where_it_is_asked(world):
    from core.speaking_texts import CLOSING_SLIP
    from core.system_prompt_injection import build_system_prompt_injection

    def prompt(**facts):
        spec = {'agent_session_id': world.chat.sid, 'vibe_agent_backend': world.chat.backend, **facts}
        return build_system_prompt_injection(backend=world.chat.backend, context=SimpleNamespace(platform='avibe', platform_specific=spec), names_topics=True,
                                             enabled_agents=[SimpleNamespace(name='vibey', backend='vibey', description='x', model=None)])

    words = CLOSING_SLIP.format()
    assert words in prompt(speaks_by_send=True, slip=True) and words not in prompt(speaks_by_send=True) and words not in prompt(slip=True)
    assert 'vibe who set' in prompt(speaks_by_send=True) and 'vibe who set' not in prompt(speaks_by_send=True, slip=True)


async def test_a_turn_it_begins_by_itself_is_asked_as_the_one_before(world):
    with world.chat.engine.begin() as conn:
        for before in ({'speaks_by_send': True, 'slip': True}, {'speaks_by_send': True}, {'slip': True}, {}):
            facts = json.loads(turn_speech.as_it_goes_on(before))
            assert facts == (before if before.get('speaks_by_send') else {})
    await world.ending(world.turn(), DONE)
    with world.chat.engine.connect() as conn:
        assert turn_speech.facts(conn, 'turn_one')['slip'] is True  # It is still known when the Turn is over.
        assert json.loads(turn_speech._as_before(conn, world.chat.sid)) == {'speaks_by_send': True, 'slip': True}


async def test_a_stop_while_it_waits_for_the_lock_takes_the_slip_with_it(world, monkeypatch):
    """The Turn is asked again under the writer's lock: with a busy database a Stop can be written in between."""
    from storage import agent_session_rows

    world.turn()
    lock, stops = agent_session_rows.reserve_write_lock, [1]

    def stopped_first(conn):
        lock(conn)
        if stops:
            stops.pop()
            store.terminalize_turn(conn, 'turn_one', outcome='canceled', settled_by='stopped', evidence_kind='terminal_result', evidence={})

    monkeypatch.setattr(agent_session_rows, 'reserve_write_lock', stopped_first)
    closing_slip.end_of_turn(world.chat.engine, world.chat.sid, 'turn_one', DONE)
    assert world.woken() == [] and world.in_hand() == {'machine': 'taken'} and world.told() == []
