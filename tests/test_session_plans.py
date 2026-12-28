"""What a Session means to do next really happens: by name, once, through the road of its own one-time Tasks."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from core import session_plans as plans
from storage import topic_list_setting
from storage import message_deliveries
from tests.test_partner_topic_talk import create, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401

SID, NOW = 'ses_main', datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc)
SHANGHAI = ZoneInfo('Asia/Shanghai')


def read_time(value):
    from vibe.cli import _normalize_run_at

    return _normalize_run_at(value, 'Asia/Shanghai')


@pytest.fixture
def write(talk):  # noqa: F811
    """The slip's ``next``, with commands that write what the real ones write."""
    engine, *_ = talk
    made = []

    def add(*, name, message, at, plan):
        made.append(name)
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO run_definitions (id, definition_type, name, session_id, session_policy, message, prompt, schedule_type, run_at, timezone, enabled, created_at, updated_at, metadata_json)"
                " VALUES (?, 'scheduled', ?, ?, 'existing', ?, ?, 'at', ?, 'Asia/Shanghai', 1, 'now', 'now', ?)",
                (f'task{len(made)}', name, SID, message, message, at, json.dumps({plans.PLAN: plan})))

    def change(*, task_id, message, at, plan):
        with engine.begin() as conn:
            assert conn.exec_driver_sql("UPDATE run_definitions SET message=?, prompt=?, run_at=?, metadata_json=json_set(metadata_json, '$.plan', json(?)) WHERE id=? AND enabled=1",
                                        (message, message, at, json.dumps(plan), task_id)).rowcount == 1

    def remove(task_id):
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE run_definitions SET deleted_at='now' WHERE id=?", (task_id,))

    def write(now=NOW, turn='turn_0', **next_):
        write.turns += 1
        return plans.keep(engine, SID, turn if turn != 'turn_0' else f'turn_{write.turns}', next_, read_time=read_time, add=add, change=change, remove=remove, now=now)

    write.standing, write.turns = lambda: _standing(engine), 0
    write.engine, write.made = engine, made
    return write


def _standing(engine):
    with engine.connect() as conn:
        return plans.standing(conn, SID)


def _letter(engine, sender, receiver, *, answers=None, delivery=None):
    """A letter between two Sessions, and its number."""
    with engine.begin() as conn:
        run = None
        if delivery:
            run = f'run_{delivery}'
            conn.exec_driver_sql('PRAGMA foreign_keys=OFF')
            conn.exec_driver_sql("INSERT INTO agent_runs (id, run_type, status, session_id, delivery_id, created_at, updated_at, metadata_json) VALUES (?, 'agent_run', 'queued', ?, ?, 'now', 'now', '{}')", (run, receiver, delivery))
        return conn.exec_driver_sql(
            "INSERT INTO agent_messages (sender_session_id, receiver_session_id, wished, reply_wanted, created_at, answers, run_id) VALUES (?, ?, 1, 1, 'now', ?, ?)",
            (sender, receiver, answers, run)).lastrowid


def test_a_plan_is_named_changed_and_dropped(write):
    assert write(quote={'at': '2026-12-28T10:00', 'message': 'Finish the quote'}, other={'at': '2026-12-28T11:00+00:00', 'message': 'x'}) == []
    quote = write.standing()['quote']
    assert (quote['message'], quote['run_at']) == ('Finish the quote', '2026-12-28T10:00:00+08:00')
    # Named again: the words stay when only the time is new, and the time when only the words are.
    assert write(quote={'at': '2026-12-29T09:00'}) == [] and write(quote={'message': 'Send it'}) == []
    assert (write.standing()['quote']['message'], write.standing()['quote']['run_at']) == ('Send it', '2026-12-29T09:00:00+08:00')
    assert write(quote=None, never=None) == [] and list(write.standing()) == ['other']


def test_a_plan_that_has_come_and_is_put_off_keeps_its_message(write):
    """The prompt says that a plan named again keeps it, and he puts it off when it has just come."""
    def ends(name, how):
        with write.engine.begin() as conn:
            conn.exec_driver_sql(f"UPDATE run_definitions SET {how} WHERE name = ? AND retired_at IS NULL", (name,))

    came = "enabled = 0, retired_at = '2026-12-28T02:00:00Z', retirement_reason = 'schedule_consumed'"
    assert write(dentist={'at': '2026-12-28T10:00', 'message': 'Remind him of the dentist'}) == []
    ends('dentist', came)
    assert not write.standing() and write(dentist={'at': '2026-12-29T09:00'}) == []
    assert (write.standing()['dentist']['message'], write.standing()['dentist']['run_at']) == ('Remind him of the dentist', '2026-12-29T09:00:00+08:00')
    # The last words count, and new ones over them.
    ends('dentist', came.replace('12-28', '12-29'))
    assert write(dentist={'at': '2026-12-30T09:00', 'message': 'Has he been there?'}) == [] and write.standing()['dentist']['message'] == 'Has he been there?'
    ends('dentist', came.replace('12-28', '12-30'))
    assert write(dentist={'at': '2026-12-31T09:00'}) == [] and write.standing()['dentist']['message'] == 'Has he been there?'
    # A day later it has not just come any more. Dropped after it came, its words are gone too.
    ends('dentist', came.replace('12-28', '12-31'))
    late = NOW + timedelta(days=6)
    assert write(now=late, dentist={'at': '2027-01-05T09:00'}) == ['Your plan "dentist" was not kept: it has no message.']
    assert write(dentist={'at': '2027-01-01T09:00'}) == [] and write(dentist=None) == []
    assert write(dentist={'at': '2027-01-01T09:00'}) == ['Your plan "dentist" was not kept: it has no message.']
    # Nothing is known of a name that never was, of one that was dropped, and of one from the Turn of somebody else.
    assert write(never={'at': '2026-12-31T09:00'}) == ['Your plan "never" was not kept: it has no message.']
    assert write(gone={'at': '2026-12-28T10:00', 'message': 'x'}) == [] and write(gone=None) == []
    ends('gone', came)
    assert write(gone={'at': '2026-12-31T09:00'}) == ['Your plan "gone" was not kept: it has no message.']
    assert write(member={'at': '2026-12-28T10:00', 'message': 'x'}) == []
    ends('member', came + ", metadata_json = json_set(metadata_json, '$.resource_user_context', json('{\"vibe_instance_role\": \"member\"}'))")
    assert write(member={'at': '2026-12-31T09:00'}) == ['Your plan "member" was not kept: it has no message.']
    # An empty message is one that was said.
    assert write(dentist={'message': ' '}) == ['Your plan "dentist" was not kept: it has no message.']


def test_a_change_keeps_what_it_does_not_say_and_stays_the_same_task(write):
    ref = f'sesk8m4q2p7x/{_letter(write.engine, SID, "sesk8m4q2p7x")}'
    other = f'sesk8m4q2p7x/{_letter(write.engine, SID, "sesk8m4q2p7x")}'

    def plan(**said):
        assert write(ask=said) == []
        [found] = write.standing().values()
        return {key: found.get(key) for key in ('id', 'where', 'run_at', 'patient')}

    first = plan(at='2026-12-28T10:00', after=ref, message='x')
    assert first['where'] == ref and not first['patient']
    # Only the time, only the message it waits for: the other one stays.
    later = plan(at='2026-12-28T12:00')
    assert later == {**first, 'run_at': '2026-12-28T12:00:00+08:00'}
    assert plan(after=other) == {**later, 'where': other}
    # Said with null it goes, and without a time of its own it is patient.
    waits = plan(at=None)
    assert waits['patient'] and waits['where'] == other and datetime.fromisoformat(waits['run_at']) == NOW + timedelta(days=7)
    assert plan(message='y') == waits and plan(at='2026-12-28T12:00', after=None) == {**later, 'where': None}
    [line] = write(ask={'at': None})
    assert 'neither a time nor a message' in line and write.standing()['ask']['id'] == first['id'] and len(write.made) == 1


def test_a_plan_that_waits_for_an_answer_is_never_lost(write):
    number = _letter(write.engine, SID, 'sesk8m4q2p7x')
    assert write(ask={'after': f'sesk8m4q2p7x/{number}', 'message': 'Read it'}, both={'after': f'sesk8m4q2p7x/{number}', 'at': '2026-12-28T10:00', 'message': 'Ask again'}) == []
    ask, both = write.standing()['ask'], write.standing()['both']
    assert datetime.fromisoformat(ask['run_at']) == NOW + timedelta(days=7) and ask['patient'] and not both.get('patient')
    assert plans.shown(ask, zone=SHANGHAI) == f'"ask" after sesk8m4q2p7x/{number}'
    assert plans.shown(both, zone=SHANGHAI) == f'"both" 12-28 10:00 or after sesk8m4q2p7x/{number}'
    assert plans.header(ask, came='no answer came', zone=SHANGHAI) == '[Next, written by you 12-27 11:00, not by the user, no answer came]'


@pytest.mark.parametrize('plan,why', [
    ({'message': 'x'}, 'neither a time nor a message'), ({'at': '2026-12-28T10:00'}, 'no message'), ({'at': '2026-12-28T10:00', 'message': '  '}, 'no message'),
    ({'at': '2026-12-27T10:59', 'message': 'x'}, 'time has passed'), ({'at': 'now', 'message': 'x'}, 'no time I can read'),
    ({'at': 'tomorrow', 'message': 'x'}, 'no time I can read'), ({'at': '9999-12-31T23:59:59+00:00', 'message': 'x'}, 'no time I can read'), ({'at': 7, 'message': 'x'}, 'no time I can read'),
    ({'after': 'product/9', 'message': 'x'}, 'no message you have sent'), ({'after': 9, 'message': 'x'}, 'no message you have sent'),
    ({'after': 'nonsense', 'message': 'x'}, 'no message you have sent'), ({'at': '2026-12-28T10:00', 'message': 'x' * 4001}, 'longer than 4000'),
])
def test_what_cannot_be_kept_is_told_and_takes_nothing_else_with_it(write, plan, why):
    [line] = write(bad=plan, good={'at': '2026-12-28T10:00', 'message': 'x'})
    assert line.startswith('Your plan "bad" was not kept: ') and why in line
    assert list(write.standing()) == ['good']


def test_a_wrong_message_does_not_cost_the_time(write):
    """He moved it to Wednesday and was told so. The plan said besides that it waits for HIS message, and stayed on Monday
    until its next input (probe, 2026-12-27)."""
    assert write(quote={'at': '2026-12-28T10:00', 'message': 'make the sheet'}) == []
    [line] = write(quote={'at': '2026-12-30T10:00', 'after': 'product/331'}, turn='turn_2')
    assert line == 'Your plan "quote" has its new time. Its "after" was left out: "product/331" is no message you have sent.'
    [plan] = write.standing().values()
    assert plan['run_at'].startswith('2026-12-30') and plan['message'] == 'make the sheet' and 'after' not in plan
    # Without a time beside it nothing of it can be done.
    [line] = write(quote={'after': 'product/331'}, turn='turn_3')
    assert line.startswith('Your plan "quote" was not kept: ') and write.standing()['quote']['run_at'].startswith('2026-12-30')
    # One that waits for a right message goes on waiting for it.
    mine = f"sesk8m4q2p7x/{_letter(write.engine, SID, 'sesk8m4q2p7x')}"
    assert write(quote={'after': mine}, turn='turn_4') == []
    write(quote={'at': '2026-12-31T10:00', 'after': 'product/331'}, turn='turn_5')
    assert write.standing()['quote']['where'] == mine and write.standing()['quote']['run_at'].startswith('2026-12-31')


def test_there_is_a_bound_and_it_is_told(write):
    assert write(**{f'p{n}': {'at': '2026-12-28T10:00', 'message': 'x'} for n in range(plans.MOST)}) == []
    [line] = write(more={'at': '2026-12-28T10:00', 'message': 'x'}, p1={'at': '2026-12-28T12:00'})
    assert 'you have 20 plans already' in line and len(write.standing()) == plans.MOST


def test_one_that_fails_takes_no_other_with_it_and_a_flood_is_told(write):
    def fails(**plan):
        raise OSError(28, 'No space left on device') if plan['name'] == 'disk' else ValueError('Only the owner may do this.')

    plan = {'at': '2026-12-28T10:00', 'message': 'x'}
    assert plans.keep(write.engine, SID, 'turn_1', {'disk': plan, 'right': plan}, read_time=read_time, add=fails, change=fails, remove=fails, now=NOW) == [
        'Your plan "disk" was not kept: Avibe could not write it.', 'Your plan "right" was not kept: Only the owner may do this.']
    lines = write(**{f'p{n}': None for n in range(10_000)})
    assert lines == ['Of your 10000 plans only the first 40 were read.']


def test_an_answer_is_known_by_its_number_and_a_persons_by_its_room(write, talk):  # noqa: F811
    engine, owner, wakes = talk
    mine, other = _letter(engine, SID, 'sesk8m4q2p7x'), _letter(engine, SID, 'sesk8m4q2p7x')
    here, elsewhere = create(owner, 'main'), create(owner, 'main')
    with engine.begin() as conn:
        said = conn.exec_driver_sql("INSERT INTO agent_messages (room_message_id, sender_session_id, receiver_session_id, wished, held_state, reply_wanted, created_at) VALUES ('msg_x', ?, ?, 'room', 'room', 0, '2026-12-27T00:00:00.400000Z')", (SID, here)).lastrowid
    assert write(letter={'after': f'sesk8m4q2p7x/{mine}', 'message': 'a'}, room={'after': f'{here}/{said}', 'message': 'b'}, timed={'at': '2026-12-28T10:00', 'message': 'c'}) == []

    def answered(*deliveries):
        with engine.connect() as conn:
            return [plan['name'] for plan in plans._answered(conn, SID, list(deliveries))]

    send(owner, elsewhere, 'About something else', key='one')
    send(owner, here, 'Yes', key='two')
    assert answered(wakes[0]['id']) == [] and answered(wakes[1]['id']) == ['room']
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE message_deliveries SET submitted_at = '2026-12-26T23:59:00Z' WHERE id = ?", (wakes[1]['id'],))
    assert answered(wakes[1]['id']) == []  # He had said that before he was asked.
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE message_deliveries SET submitted_at = '2026-12-27T00:00:00.399999Z' WHERE id = ?", (wakes[1]['id'],))
    assert answered(wakes[1]['id']) == []  # In the same second, where more is known.
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE message_deliveries SET submitted_at = '2026-12-27T00:00:00Z' WHERE id = ?", (wakes[1]['id'],))
    for number, found in ((other, []), (mine, ['letter'])):
        delivery = wakes[0]['id'] if number == other else wakes[1]['id']
        _letter(engine, 'sesk8m4q2p7x', SID, answers=number, delivery=delivery)
        assert [name for name in answered(delivery) if name == 'letter'] == found


@pytest.fixture
def partner_run(talk):  # noqa: F811
    """A Turn of the main partner that ends, with the stores its own commands would use."""
    from core.scheduled_tasks import ScheduledTaskStore, TaskExecutionStore
    from core.vibe_agents import VibeAgentStore
    from modules.agents.vibey.agent import VibeyAgent

    engine, *_ = talk
    agents = VibeAgentStore()
    controller = SimpleNamespace(vibe_agent_store=agents, watch_service=None, cli_control_stores=None, scheduled_task_service=SimpleNamespace(
        store=ScheduledTaskStore(), request_store=TaskExecutionStore()))
    agent = SimpleNamespace(_engine=engine, controller=controller, _turn_environment=lambda request, cwd: {'AVIBE_SESSION_ID': SID})
    turns = iter(range(99))
    yield engine, controller, lambda **next_: VibeyAgent._keep_plans(
        agent, SimpleNamespace(session_id=SID, turn_id=f'turn_end{next(turns)}', request=None, cwd=''), next_)
    agents.close()


def test_a_plan_is_set_by_the_command_of_the_session_itself(partner_run):
    engine, controller, keep = partner_run
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec='minutes')
    assert keep(quote={'at': tomorrow, 'message': 'Finish the quote'}, bad={'message': 'x'}) == [
        'Your plan "bad" was not kept: it has neither a time nor a message to wait for.']
    [task] = controller.scheduled_task_service.store.list_tasks()
    assert (task.name, task.session_id, task.schedule_type, task.prompt or task.message) == ('quote', SID, 'at', 'Finish the quote')
    # What a Task set by command would carry as well: who it runs for.
    assert task.metadata[plans.PLAN]['name'] == 'quote' and task.metadata.get('created_by') == controller.scheduled_task_service.store.get_task(task.id).metadata.get('created_by')
    first = task.id
    assert keep(quote={'message': 'Send it'}) == []
    [task] = controller.scheduled_task_service.store.list_tasks()
    assert task.id == first and (task.prompt or task.message) == 'Send it' and task.enabled
    assert keep(quote=None) == [] and controller.scheduled_task_service.store.list_tasks() == []


def _turn_row(engine, tid, at, **values):
    """A Turn of the Session as it stands in the table, whatever else a real one would need."""
    with engine.begin() as conn:
        conn.exec_driver_sql('PRAGMA foreign_keys=OFF')
        conn.exec_driver_sql('PRAGMA ignore_check_constraints=ON')
        columns = conn.exec_driver_sql('PRAGMA table_info(session_turns)').all()
        row = {column[1]: ('{}' if 'json' in column[1] else 0 if 'INT' in column[2].upper() else 'x') for column in columns if column[3] and column[4] is None}
        row.update(id=tid, session_id=SID, initial_delivery_id='x', state='terminal', backend='vibey', terminal_outcome='completed', created_at=at.isoformat().replace('+00:00', 'Z'))
        row.update(values)
        conn.exec_driver_sql(f"INSERT INTO session_turns ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))


def _waits(write, **who):
    """Two plans for one answer that has come, and the input that carries it."""
    number = _letter(write.engine, SID, 'sesk8m4q2p7x')
    assert write(ask={'after': f'sesk8m4q2p7x/{number}', 'message': 'Then order it'}, tell={'after': f'sesk8m4q2p7x/{number}', 'at': '2026-12-28T10:00', 'message': 'Tell him'}) == []
    with write.engine.begin() as conn:
        for key, value in who.items():
            conn.exec_driver_sql("UPDATE run_definitions SET metadata_json = json_set(metadata_json, '$.resource_user_context', json(?)) WHERE name = ?", (json.dumps(value), key))
    _letter(write.engine, 'sesk8m4q2p7x', SID, answers=number, delivery='dlv_answer')
    _turn_row(write.engine, 'turn_now', datetime.now(timezone.utc) - timedelta(seconds=1))
    return SimpleNamespace(
        look=lambda *ids: _look(write.engine, ids), again=lambda message: _look(write.engine, ['dlv_first'], message_id=message, accepted_by='turn_now'),
        accept=lambda *ids: _accepts(write.engine, ids))


def _look(engine, ids, **accepted):
    with engine.connect() as conn:
        return plans.before(conn, SID, list(ids), zone=SHANGHAI, **accepted)


def _accepts(engine, ids):
    with engine.begin() as conn:
        plans.take_over(conn, SID, list(ids), 'msg_merged')


TELL, ORDER = '[Next, written by you 12-27 11:00, not by the user]\nTell him\n', '[Next, written by you 12-27 11:00, not by the user]\nThen order it\n'


def test_every_plan_of_an_answer_comes_before_it_and_only_there(write):
    answer = _waits(write)
    # Looked at as often as somebody likes: only the Turn that accepts the answer takes the plans.
    assert answer.look('dlv_other') == [] and answer.look('dlv_first', 'dlv_answer') == answer.look('dlv_answer') == [TELL, ORDER]
    assert len(write.standing()) == 2 and answer.again('msg_merged') == []
    answer.accept('dlv_first', 'dlv_answer')
    assert write.standing() == {} and answer.look('dlv_answer') == []
    # Several inputs become one message. Read again after a restart it still has them, by whichever of them, and no other one has.
    assert answer.again('msg_merged') == [TELL, ORDER] and answer.again('msg_other') == []


def test_a_plan_of_somebody_with_less_rights_is_not_told_in_anothers_turn(write):
    answer = _waits(write, ask={'sub': 'm1', 'vibe_instance_role': 'member'}, tell={'sub': 'o1', 'vibe_instance_role': 'owner'})
    assert answer.look('dlv_answer') == [TELL]
    answer.accept('dlv_answer')
    [ask] = write.standing().values()  # It comes now, as its own Task, with its own rights.
    assert datetime.fromisoformat(ask['run_at']) <= datetime.now(timezone.utc) and ask['of']['sub'] == 'm1'
    assert plans.alone(ask, zone=SHANGHAI) == '[Next, written by you 12-27 11:00, not by the user, the answer came]'
    assert answer.again('msg_merged') == [TELL]


def test_the_answer_is_found_from_the_input_on(write):
    """A partner has thousands of letters: none of them is walked through for an answer."""
    from sqlalchemy import event

    answer, seen = _waits(write), []
    event.listen(write.engine, 'before_cursor_execute', listen := lambda conn, cursor, statement, parameters, *_: seen.append((statement, parameters)))
    try:
        answer.look('dlv_answer')
        answer.accept('dlv_answer')
        assert write(turn='turn_now', gone=None, new={'at': '2026-12-31T09:00'}) == ['Your plan "new" was not kept: it has no message.']
    finally:
        event.remove(write.engine, 'before_cursor_execute', listen)
    with write.engine.connect() as conn:
        came = [row[3] for statement, parameters in seen if 'AS ended' in statement for row in conn.exec_driver_sql(f'EXPLAIN QUERY PLAN {statement}', parameters)]
        # What ended since yesterday, and nothing of all that ever did.
        assert [step.partition('pending ')[2] for step in came if step.startswith('SEARCH')] == [
            '(session_id=? AND enabled=? AND deleted_at=? AND retired_at>?)', '(session_id=? AND enabled=? AND deleted_at>?)'], came
        steps = [row[3] for statement, parameters in seen if statement.startswith(('SELECT', 'UPDATE')) for row in conn.exec_driver_sql(f'EXPLAIN QUERY PLAN {statement}', parameters)]
    assert steps and not [step for step in steps if step.startswith('SCAN') and not step.startswith(('SCAN d ', 'SCAN w ', 'SCAN json_each'))], steps
    assert not [step for step in steps if 'ix_agent_messages_in' in step], steps  # All the letters it ever got.
    # Nor through all the Tasks it ever had: only those that stand, and those written since a Turn began.
    assert not [step for step in steps if 'run_definitions' in step and not any(bound in step for bound in (
        '(session_id=? AND enabled=? AND deleted_at=? AND retired_at', '(session_id=? AND enabled=? AND deleted_at>?)', '(updated_at>?)', '(id=?)'))], steps


@pytest.mark.parametrize('state,days', [('queued', 0), ('claimed', 0), ('accepted', 0), ('queued', 2)])  # Days since it moved.
def test_the_clock_waits_while_the_answer_is_on_its_way(write, state, days):
    """Else both would bring the plan: the input that is being prepared, and the Task that is due. One that is stuck stops nothing."""
    answer = _waits(write)
    ask = write.standing()['ask']
    with write.engine.begin() as conn:
        conn.exec_driver_sql('PRAGMA foreign_keys=OFF')
        conn.exec_driver_sql('PRAGMA ignore_check_constraints=ON')
        columns = conn.exec_driver_sql('PRAGMA table_info(message_deliveries)').all()
        row = {column[1]: ('{}' if 'json' in column[1] else 0 if 'INT' in column[2].upper() else 'x') for column in columns if column[3] and column[4] is None}
        row.update(id='dlv_answer', session_id=SID, state=state, submitted_at='2026-12-01T00:00:00Z', updated_at=f'{NOW - timedelta(days=days):%Y-%m-%dT%H:%M:%SZ}')
        conn.exec_driver_sql(f"INSERT INTO message_deliveries ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
        due = plans.put_off(conn, SID, ask['id'], NOW)
    later = write.standing()['ask']
    if state == 'accepted' or days:
        assert not due and later == ask
    else:
        assert due and datetime.fromisoformat(later['run_at']) == NOW + timedelta(minutes=1) and not later.get('held') and later['patient']
        assert sorted(answer.look('dlv_answer')) == sorted([TELL, ORDER])


def test_a_turn_that_ends_again_after_a_restart_sets_nothing_twice(write):
    """Also when its plan has come meanwhile: the name alone would set it a second time."""
    number = _letter(write.engine, SID, 'sesk8m4q2p7x')
    plan = {'after': f'sesk8m4q2p7x/{number}', 'message': 'Read it'}
    _turn_row(write.engine, 'turn_a', NOW - timedelta(minutes=5))
    assert write(turn='turn_a', ask=plan) == []
    with write.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE run_definitions SET enabled = 0, retired_at = 'now'")  # A week later the clock took it.
    assert write(turn='turn_a', ask=plan) == [] and write.standing() == {} and len(write.made) == 1
    assert write(turn='turn_b', ask=plan) == [] and len(write.standing()) == 1  # Another Turn means it anew.


@pytest.fixture
def turns(write):
    """Turns that began from a plan of the Session or from something outside, minutes after ``NOW``."""
    engine = write.engine

    def run(conn, name, *, own, status, delivery):
        conn.exec_driver_sql("INSERT INTO run_definitions (id, definition_type, session_id, enabled, created_at, updated_at, retired_at, metadata_json) VALUES (?, 'scheduled', ?, 0, 'n', 'n', 'n', ?)",
                             (f'def{name}', SID, json.dumps({plans.PLAN: {'name': 'x'}} if own else {})))
        conn.exec_driver_sql("INSERT INTO agent_runs (id, definition_id, run_type, status, session_id, delivery_id, created_at, updated_at, metadata_json) VALUES (?, ?, 'scheduled', ?, ?, ?, 'n', 'n', '{}')",
                             (f'run{name}', f'def{name}', status, SID, delivery))

    def turn(n, *, own):
        with engine.begin() as conn:
            conn.exec_driver_sql('PRAGMA foreign_keys=OFF')
            conn.exec_driver_sql('PRAGMA ignore_check_constraints=ON')
            run(conn, n, own=own, status='succeeded', delivery=f'did{n}')
        _turn_row(engine, f'turn{n}', NOW + timedelta(minutes=n), initial_delivery_id=f'did{n}')

    def joins(n, *, own):
        with engine.begin() as conn:
            conn.exec_driver_sql('PRAGMA foreign_keys=OFF')
            conn.exec_driver_sql('PRAGMA ignore_check_constraints=ON')
            run(conn, f'{n}joined{own}', own=own, status='succeeded', delivery=f'joined{n}{own}')
            columns = conn.exec_driver_sql('PRAGMA table_info(message_deliveries)').all()
            values = {row[1]: ('{}' if 'json' in row[1] else 0 if 'INT' in row[2].upper() else 'x') for row in columns if row[3] and row[4] is None}
            values.update(id=f'joined{n}{own}', session_id=SID, turn_id=f'turn{n}', state='accepted')
            conn.exec_driver_sql(f"INSERT INTO message_deliveries ({','.join(values)}) VALUES ({','.join('?' * len(values))})", tuple(values.values()))

    def waits(name):
        with engine.begin() as conn:
            conn.exec_driver_sql('PRAGMA foreign_keys=OFF')
            run(conn, name, own=True, status='queued', delivery=None)

    def held(minutes):
        with engine.connect() as conn:
            until = plans.held_until(conn, SID, NOW + timedelta(minutes=minutes))
        return until and (until - NOW).total_seconds() / 60

    turn.joins, turn.waits, turn.held = joins, waits, held
    return turn


def test_a_session_that_wakes_itself_again_and_again_is_slowed_never_stopped(write, turns):
    for n in range(4):
        turns(n, own=True)
    assert turns.held(5) is None
    turns(4, own=True)
    assert turns.held(5) == 64 and turns.held(65) is None  # One an hour behind the fifth.
    assert turns.held(-600) is None  # A clock that was set back holds nothing longer than that.
    turns.joins(4, own=True)
    assert turns.held(5) == 64  # Another plan of its own is nothing from outside.
    turns.joins(4, own=False)
    assert turns.held(5) is None
    turns(5, own=False)  # He, a Session, a Task, a Watch.
    assert turns.held(6) is None


def test_two_that_come_at_once_do_not_both_slip_through(turns):
    for n in range(4):
        turns(n, own=True)
    turns.waits('first')
    assert turns.held(5) == 65


@pytest.mark.parametrize('early', [True, False])
def test_a_plan_is_put_off_where_it_would_be_queued(partner_run, turns, early):
    """In that very transaction, by the store the scheduler uses. It stays the same Task and says so."""
    engine, controller, keep = partner_run
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec='minutes')
    assert keep(quote={'at': tomorrow, 'message': 'Finish the quote'}) == []
    [task] = controller.scheduled_task_service.store.list_tasks()
    for n in range(5 if early else 4):
        turns(n, own=True)
    with engine.begin() as conn:
        conn.exec_driver_sql('UPDATE session_turns SET created_at = ?', (datetime.now(timezone.utc).isoformat(),))
    queued = controller.scheduled_task_service.request_store.enqueue_task_run(
        task.id, source_kind='scheduler', task=task, suppress_scheduler_successor=True, expected_run_at=task.run_at,
        expected_timezone=task.timezone, expected_updated_at=task.updated_at, expected_job_id='job')
    controller.scheduled_task_service.store.load()
    left = _standing(engine)
    if not early:
        assert queued is not None and left == {}
        return
    assert queued is None and left['quote']['id'] == task.id and left['quote']['held'].startswith('held until ')
    assert timedelta(minutes=58) < datetime.fromisoformat(left['quote']['run_at']) - datetime.now(timezone.utc) <= timedelta(hours=1, seconds=1)
    # Held it can be changed and dropped as any other.
    assert keep(quote={'message': 'Send it'}) == [] and _standing(engine)['quote']['held'] == left['quote']['held']
    assert keep(quote=None) == [] and _standing(engine) == {}


@pytest.mark.parametrize('on', [True, False])
def test_with_the_key_off_no_input_changes_for_a_plan_that_stands(write, talk, on):  # noqa: F811
    """The road every input takes to a Turn. Off, a plan waits for its time."""
    from core.session_turns import SessionTurnManager
    from modules.im import MessageContext
    from storage import turn_speech
    from tests.test_partner_topic_talk import accept, start

    engine, owner, wakes = talk
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        turn_speech.set_slip(conn, on)
    here = create(owner, 'main')
    with engine.begin() as conn:
        said = conn.exec_driver_sql("INSERT INTO agent_messages (room_message_id, sender_session_id, receiver_session_id, wished, held_state, reply_wanted, created_at) VALUES ('msg_x', ?, ?, 'room', 'room', 0, '2026-12-27T00:00:00.400000Z')", (SID, here)).lastrowid
    assert write(ask={'after': f'{here}/{said}', 'message': 'Then order it'}) == []
    send(owner, here, 'Yes, the blue one')
    tid = start(engine, wakes)
    manager = SessionTurnManager(SimpleNamespace())
    manager._engine = engine

    def lines():
        context = MessageContext(user_id='u', channel_id=SID, platform='avibe', platform_specific={'agent_session_id': SID})
        with engine.connect() as conn:
            row = message_deliveries.get_delivery(conn, wakes[0]['id'])
        manager._hydrate_delivery_batch_context(context, [row])
        return context.platform_specific.get('plan_lines')

    if on:
        [line] = lines()
        assert line.startswith('[Next, written by you 12-27 ') and line.endswith(']\nThen order it\n')
        assert list(write.standing()) == ['ask'] and lines() == (line,)  # Preparing an input writes nothing.
        with engine.begin() as conn:
            assert accept(conn, tid)
        # Read again after a restart. A plan that was made since is not this input's: he said that before it.
        assert write.standing() == {} and lines() == (line,)
        assert write(new={'after': f'{here}/{said}', 'message': 'Something else'}) == []
        assert lines() == (line,) and list(write.standing()) == ['new']
    else:
        assert lines() is None and list(write.standing()) == ['ask']


@pytest.mark.parametrize('fault', ['take_over', 'told_with', 'statement', 'metadata'])
def test_his_message_never_hangs_on_a_plan(write, talk, monkeypatch, fault):  # noqa: F811
    """The gate deputy's scene: whatever goes wrong with the plan, the Turn accepts the input, and the plan stands."""
    from core import closing_slip
    from storage import turn_speech
    from tests.test_partner_topic_talk import accept, start

    engine, owner, wakes = talk
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        turn_speech.set_slip(conn, True)
    here = create(owner, 'main')
    with engine.begin() as conn:
        said = conn.exec_driver_sql("INSERT INTO agent_messages (room_message_id, sender_session_id, receiver_session_id, wished, held_state, reply_wanted, created_at) VALUES ('msg_x', ?, ?, 'room', 'room', 0, '2026-12-27T00:00:00Z')", (SID, here)).lastrowid
    assert write(ask={'after': f'{here}/{said}', 'message': 'Then order it'}) == []
    send(owner, here, 'Yes, the blue one')
    tid = start(engine, wakes)

    def breaks(conn, *_):
        conn.exec_driver_sql("UPDATE run_definitions SET message = 'half done'")
        conn.exec_driver_sql('SELECT nothing FROM nowhere') if fault == 'statement' else {}['of']

    if fault == 'metadata':
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE run_definitions SET metadata_json = json_set(metadata_json, '$.resource_user_context', 'no object')")
    else:
        monkeypatch.setattr(closing_slip if fault == 'told_with' else plans, 'told_with' if fault == 'told_with' else 'take_over', breaks)
    with engine.begin() as conn:
        assert accept(conn, tid)
    with engine.connect() as conn:
        assert message_deliveries.get_delivery(conn, wakes[0]['id'])['state'] == 'accepted' and message_deliveries.get_turn(conn, tid)['state'] == 'active'
    assert write.standing()['ask']['message'] == 'Then order it'


def test_an_old_answer_on_its_way_and_the_clock_never_share_a_plan(write, talk):  # noqa: F811
    """His answer lay for days until he pressed Retry. Between its preparation and its acceptance the plan is due."""
    from storage import turn_speech
    from tests.test_partner_topic_talk import accept, start

    engine, owner, wakes = talk
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        turn_speech.set_slip(conn, True)
    here = create(owner, 'main')
    with engine.begin() as conn:
        said = conn.exec_driver_sql("INSERT INTO agent_messages (room_message_id, sender_session_id, receiver_session_id, wished, held_state, reply_wanted, created_at) VALUES ('msg_x', ?, ?, 'room', 'room', 0, '2026-01-01T00:00:00Z')", (SID, here)).lastrowid
    assert write(ask={'after': f'{here}/{said}', 'message': 'Then order it'}) == []
    send(owner, here, 'Yes, the blue one')
    answer, plan = wakes[0]['id'], write.standing()['ask']['id']

    def due():
        with engine.begin() as conn:
            return not plans.put_off(conn, SID, plan)

    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE message_deliveries SET submitted_at = '2026-01-02T00:00:00Z', updated_at = '2026-01-02T00:00:00Z' WHERE id = ?", (answer,))
        lies = message_deliveries.get_delivery(conn, answer)
    assert due()  # It lies there and waits for him: the plan comes by itself.
    tid = start(engine, [lies])
    with engine.connect() as conn:
        [words] = plans.before(conn, SID, [answer])
    assert 'Then order it' in words and not due()
    with engine.begin() as conn:
        assert accept(conn, tid)
        message = message_deliveries.get_delivery(conn, answer)['message_id']
        assert plans.before(conn, SID, [answer], message_id=message, accepted_by=tid) == [words]
    assert write.standing() == {}


def test_a_brake_that_fails_lets_the_plan_come(partner_run, monkeypatch):
    """Else it would be due, fail and be due again, without a pause."""
    engine, controller, keep = partner_run
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec='minutes')
    assert keep(quote={'at': tomorrow, 'message': 'x'}) == []
    [task] = controller.scheduled_task_service.store.list_tasks()
    monkeypatch.setattr(plans, 'held_until', lambda *_: {}['turns'])
    assert controller.scheduled_task_service.request_store.enqueue_task_run(
        task.id, source_kind='scheduler', task=task, suppress_scheduler_successor=True, expected_run_at=task.run_at,
        expected_timezone=task.timezone, expected_updated_at=task.updated_at, expected_job_id='job') is not None
    assert _standing(engine) == {}


async def test_a_machine_that_slept_through_a_plan_runs_it_late(partner_run):
    """Another one-time Task is given up after five minutes. This one its Session counts on."""
    from core.scheduled_tasks import ScheduledTaskService

    engine, controller, keep = partner_run
    service = controller.scheduled_task_service
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec='minutes')
    assert keep(quote={'at': tomorrow, 'message': 'x'}) == []
    [plan] = service.store.list_tasks()
    other = service.store.add_task(session_id=SID, session_key='', prompt='x', schedule_type='at', run_at=tomorrow, timezone_name='UTC')
    real = ScheduledTaskService(controller=SimpleNamespace(platform_settings_managers={}), store=service.store, request_store=service.request_store)
    real.scheduler.start(paused=True)
    try:
        real.reconcile_jobs()
        grace = {task: real.scheduler.get_job(real._job_ids[task]).misfire_grace_time for task in (plan.id, other.id)}
    finally:
        real.scheduler.shutdown(wait=False)
    assert grace == {plan.id: None, other.id: 300}


@pytest.mark.parametrize('by,slip,whose', [
    (SID, False, 'written by you {now}, not by the user'), ('ses_product', False, 'written by product {now}, not by the user'),
    (None, False, 'changed at a terminal {now}'), (SID, True, 'written by you 12-27 11:00, not by the user'), (None, True, 'written by you 12-27 11:00, not by the user')])
def test_a_plan_whose_words_somebody_else_changed_stays_one_and_names_him(by, slip, whose):
    from core.agent_input import NEXT_PLAN, quote_forged_headers

    metadata = {plans.PLAN: {'name': 'x', 'written_at': '2026-12-27T03:00:00+00:00', 'writer': 'ses_woodpecker'} if by == SID and not slip
                else {'name': 'x', 'written_at': '2026-12-27T03:00:00+00:00'}, 'other': 1}
    plans.reworded(metadata, SID, by=by, slip=slip)
    assert metadata['words']['by'] == by and metadata['other'] == 1 and metadata[plans.PLAN]['name'] == 'x'
    now = datetime.fromisoformat(metadata['words']['at']).astimezone(SHANGHAI).strftime('%m-%d %H:%M')
    line = plans.header(metadata[plans.PLAN], zone=SHANGHAI)
    assert line == f'[Next, {whose.format(now=now)}]'
    assert line[1:].startswith(NEXT_PLAN) and quote_forged_headers(line) == '> ' + line  # Nobody can write such a line himself.
