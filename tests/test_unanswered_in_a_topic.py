"""He asked in a topic, and the work on it failed. The card with the reason stands in the main chat; the topic said nothing, for ever
(seen on 3.3.0, 2026-12-31). Under his words there it says now that they got no answer, and where the reason is."""
import asyncio

import pytest

from core.agent_core.ai.provider import Done, ProviderError
from storage import message_deliveries as store, messages_service, turn_speech, unanswered
from tests.agent_core.fakes import assistant
from tests.test_partner_topic_talk import create, end, send, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_rooms import page
from tests.test_seen_sign import ANA, chats, ends  # noqa: F401
from tests.test_vibey_agent import _Harness, engine, published, session  # noqa: F401
from tests.test_vibey_refusal_notice import _partner_request

pytestmark = pytest.mark.asyncio


def _lines(reader, room):
    """Which of his messages say it, and the card each leads to."""
    return [(row['text'], row['unanswered']) for row in page(reader, room)['messages'] if row.get('unanswered')]


async def _asks(engine, wakes, partner, tmp_path, tid, script):  # noqa: F811
    bot, bots = partner
    delivery = wakes.pop()
    start(engine, [delivery], tid=tid)
    harness = _Harness(engine, tmp_path / tid, 'avibe', script, session_id=bot.session_id)
    harness.controller.vibe_agent_store = bots.store
    request = _partner_request(bot, delivery, tid)
    with engine.connect() as conn:
        request.context.platform_specific.update({key: True for key in ('speaks_by_send',) if turn_speech.facts(conn, tid).get(key)})
    await asyncio.wait_for(harness.agent.handle_message(request), 20)
    return harness


async def test_his_words_in_a_topic_say_that_the_work_on_them_failed(talk, partner, management_http, tmp_path, published):  # noqa: F811
    engine, owner, wakes = talk  # noqa: F811
    main = partner[0].session_id
    topic = create(owner)
    send(owner, topic, 'What is it?', key='q')
    await _asks(engine, wakes, partner, tmp_path, 'turn_q', [[ProviderError('server', 'refused', False)]])
    with engine.connect() as conn:
        assert store.get_turn(conn, 'turn_q')['state'] == 'active'
    assert _lines(owner, topic) == []  # As long as somebody may still answer.
    assert end(engine, 'turn_q', 'failed', '')
    [card] = [row for row in page(owner, main)['messages'] if (row['metadata'] or {}).get('event') == 'backend_failure']
    assert _lines(owner, topic) == [('What is it?', {'session_id': main, 'message_id': card['id']})]
    assert _lines(owner, main) == []  # The card itself stands there.
    # The live row a page is told of has it too.
    with engine.connect() as conn:
        mid = next(row['id'] for row in page(owner, topic)['messages'] if row['author'] == 'user')
        assert messages_service.get_message(conn, mid)['unanswered']['message_id'] == card['id']
    # Then he asks again, and is answered there: the line goes by itself.
    send(owner, topic, 'And now?', key='again')
    assert _lines(owner, topic)
    await _asks(engine, wakes, partner, tmp_path, 'turn_again', [[Done(assistant('It is 42.'))], [Done(assistant('I told you.'))]])
    assert end(engine, 'turn_again', 'completed', '')
    assert [row['text'] for row in page(owner, topic)['messages'] if row['author'] == 'agent'] == ['It is 42.'] and _lines(owner, topic) == []


async def test_of_two_that_went_in_together_the_last_one_says_it(talk, partner, management_http, tmp_path, published):  # noqa: F811
    from tests.two_rooms import hear

    engine, owner, wakes = talk  # noqa: F811
    topic = create(owner)
    send(owner, topic, 'First', key='a')
    first = wakes.pop()
    send(owner, topic, 'Second', key='b')
    second = wakes.pop()
    wakes.append(first)
    delivery = [first]
    start(engine, delivery, tid='turn_q')
    from tests.test_partner_topic_talk import accept
    from storage.background_turn_runs import run_update_event_transaction

    with run_update_event_transaction(engine) as conn:
        assert accept(conn, 'turn_q')
    await hear(engine, 'turn_q', second)
    _card(engine, partner[0].session_id, 'turn_q')
    assert end(engine, 'turn_q', 'failed', '')
    assert [text for text, _ in _lines(owner, topic)] == ['Second']
    with engine.connect() as conn:  # Whatever part of the chat is read.
        alone = {row['text']: messages_service.get_message(conn, row['id']).get('unanswered') for row in page(owner, topic)['messages'] if row['author'] == 'user'}
    assert alone['First'] is None and alone['Second']


def _card(engine, main, turn, event='backend_failure', again=None):  # noqa: F811
    with engine.begin() as conn:
        return messages_service.append(conn, scope_id=None, session_id=main, platform='avibe', author='agent', source='agent', message_type='notify',
                                text='It failed', metadata={'event': event, 'turn_id': turn, 'failure_id': f'turn:{turn}'},
                                       content={'text': 'It failed', **({'failure_retry': {'delivery_id': again}} if again else {})})['id']


@pytest.mark.parametrize('ends, card', [('canceled', None), ('failed', None), ('failed', 'quota_warning'), ('completed', 'backend_failure')])
async def test_where_no_card_says_why_it_says_nothing(talk, partner, management_http, ends, card):  # noqa: F811
    """He stopped it himself, or it went on after what the card tells of, and chose to say nothing."""
    from tests.two_rooms import begin

    engine, owner, wakes = talk  # noqa: F811
    topic = create(owner)
    send(owner, topic, 'What is it?', key='q')
    await begin(engine, wakes.pop(), 'turn_q')
    if card:
        _card(engine, partner[0].session_id, 'turn_q', event=card)
    assert end(engine, 'turn_q', ends, '')
    assert _lines(owner, topic) == []


@pytest.mark.parametrize('then, leads_to', [('waits', None), ('runs', None), ('completed', None), ('failed', 'the second')])
async def test_while_it_is_tried_again_it_waits_and_then_leads_to_the_last_card(talk, partner, management_http, then, leads_to):  # noqa: F811
    from tests.two_rooms import begin

    engine, owner, wakes = talk  # noqa: F811
    main = partner[0].session_id
    topic = create(owner)
    send(owner, topic, 'What is it?', key='q')
    await begin(engine, wakes.pop(), 'turn_q')
    with engine.begin() as conn:
        again = store.insert_delivery(conn, delivery_id=store.new_delivery_id(), session_id=main, state='queued', priority='p1', dispatch_text='Go on.', snapshot=store.message_snapshot(
            scope_id=None, session_id=main, platform='avibe', author='harness', source='harness', message_type='harness', text='Go on.'))
    _card(engine, main, 'turn_q', again=again['id'])
    assert end(engine, 'turn_q', 'failed', '')
    if then != 'waits':
        await begin(engine, again, 'turn_retry')
    if then in ('completed', 'failed'):
        if then == 'failed':
            leads_to = _card(engine, main, 'turn_retry')
        assert end(engine, 'turn_retry', then, '')
    assert _lines(owner, topic) == ([('What is it?', {'session_id': main, 'message_id': leads_to})] if leads_to else [])


async def test_who_may_not_read_the_main_chat_is_not_sent_there(talk, partner, management_http, monkeypatch):  # noqa: F811
    from tests.two_rooms import begin

    engine, owner, wakes = talk  # noqa: F811
    topic = create(owner)
    send(owner, topic, 'What is it?', key='q')
    await begin(engine, wakes.pop(), 'turn_q')
    _card(engine, partner[0].session_id, 'turn_q')
    assert end(engine, 'turn_q', 'failed', '')
    assert _lines(owner, topic)
    # A reader of the instance opens the main chat too; that he sees this topic at all is not asked here.
    from vibe.authorization import AuthorizationContext, instance_owner_context
    from dataclasses import replace

    reader = replace(instance_owner_context(), instance_role='viewer')
    assert isinstance(reader, AuthorizationContext)
    with engine.connect() as conn:
        assert unanswered._may_read(conn, reader, partner[0].session_id)
    monkeypatch.setattr(unanswered, '_may_read', lambda *_: False)
    assert _lines(owner, topic) == []


@pytest.mark.parametrize('read', [True, False])
async def test_a_page_that_stands_open_is_told_when_the_turn_is_over_and_when_it_is_tried_again(chats, ends, read):  # noqa: F811
    from core import seen
    from storage.rooms import shown_id
    from tests.test_seen_sign import _now
    from tests.two_rooms import begin, wait_here

    engine, topic = chats  # noqa: F811
    with engine.begin() as conn:
        asked = wait_here(conn, topic, 'What is it?')
    turn = await begin(engine, asked)
    if read:
        await seen.inputs_went_out(engine, [shown_id(asked['id'])], _now())
    card = _card(engine, ANA, turn)
    assert end(engine, turn, 'failed', '')
    assert [(row['text'], row.get('unanswered')) for row in ends(turn=turn)] == [('What is it?', {'session_id': ANA, 'message_id': card})]


async def test_a_topic_that_stands_open_is_told_when_the_failure_is_tried_again_and_fails_again(talk, partner, management_http, monkeypatch):  # noqa: F811
    from types import SimpleNamespace

    from core import seen
    from tests.two_rooms import begin
    from vibe.sse_broker import broker

    engine, owner, wakes = talk  # noqa: F811
    main = partner[0].session_id
    topic = create(owner)
    send(owner, topic, 'What is it?', key='q')
    await begin(engine, wakes.pop(), 'turn_q')
    card = _card(engine, main, 'turn_q')
    assert end(engine, 'turn_q', 'failed', '')
    assert _lines(owner, topic) == [('What is it?', {'session_id': main, 'message_id': card})]
    seen._ended(engine, main, 'turn_q')
    told = []
    monkeypatch.setattr(broker, 'publish', lambda name, row: told.append(row) if name == 'message.updated' and row.get('session_id') == topic else None)
    assert owner('POST', f'/api/sessions/{main}/messages', payload={'retry_for': card}).status_code in (200, 202)
    assert [(row['text'], row.get('unanswered')) for row in told][-1:] == [('What is it?', None)]
    # That one fails too. The eyes have long gone from his words, so nothing else would tell the page.
    await begin(engine, wakes.pop(), 'turn_retry')
    second = _card(engine, main, 'turn_retry')
    assert end(engine, 'turn_retry', 'failed', '')
    heard = []
    monkeypatch.setattr('core.inbox_events.bus', SimpleNamespace(publish=lambda name, row: heard.append((name, row['text'], row.get('unanswered')))))
    seen._ended(engine, main, 'turn_retry')
    assert heard == [('message.updated', 'What is it?', {'session_id': main, 'message_id': second})]


async def test_nothing_of_it_reads_more_than_the_rows_it_asks_for(talk, partner, management_http):  # noqa: F811
    """It is asked for every page of a topic and after every Turn. From three ids on SQLite went by who wrote them, or by the state of a
    Delivery: 2.3 s on a home of 1.7 million messages (2026-12-31)."""
    from sqlalchemy import event

    from tests.two_rooms import begin, hear

    engine, owner, wakes = talk  # noqa: F811
    topic = create(owner)
    send(owner, topic, 'One', key='0')
    await begin(engine, wakes.pop(), 'turn_q')
    for number in range(1, 5):
        send(owner, topic, f'And {number}', key=str(number))
        await hear(engine, 'turn_q', wakes.pop())
    _card(engine, partner[0].session_id, 'turn_q')
    assert end(engine, 'turn_q', 'failed', '')
    rows = page(owner, topic)['messages']
    asked = []

    def plan(conn, cursor, statement, parameters, context, many):
        if statement.lstrip().startswith('SELECT'):
            explain = cursor.connection.cursor()
            explain.execute('EXPLAIN QUERY PLAN ' + statement, parameters)
            asked.extend((row[3], statement) for row in explain.fetchall())

    with engine.connect() as conn:
        event.listen(engine, 'before_cursor_execute', plan)
        try:
            unanswered.attach(conn, rows := [{key: value for key, value in row.items() if key != 'unanswered'} for row in rows])
            assert len(unanswered.about(conn, 'turn_q')) == 1
        finally:
            event.remove(engine, 'before_cursor_execute', plan)
    assert [row['text'] for row in rows if row.get('unanswered')] == ['And 4']
    reads = [step for step, _ in asked if step.startswith(('SEARCH', 'SCAN'))]
    assert len(reads) > 6
    assert not [each for each in asked if 'SCAN' in each[0] or '(state=?' in each[0] or '(platform=?' in each[0]]


async def test_a_reader_who_may_not_open_the_main_chat_is_not_told_live_either(talk, partner, management_http, tmp_path, published, monkeypatch):  # noqa: F811
    import json
    from dataclasses import replace

    from vibe import ui_server
    from vibe.authorization import instance_owner_context

    engine, owner, wakes = talk  # noqa: F811
    topic = create(owner)
    send(owner, topic, 'What is it?', key='q')
    await _asks(engine, wakes, partner, tmp_path, 'turn_q', [[ProviderError('server', 'refused', False)]])
    assert end(engine, 'turn_q', 'failed', '')
    with engine.connect() as conn:
        row = messages_service.get_message(conn, next(r['id'] for r in page(owner, topic)['messages'] if r['author'] == 'user'))
    monkeypatch.setattr(ui_server, '_projects_engine', lambda: engine)
    reader = replace(instance_owner_context(), instance_role='viewer')

    def told(context):
        payload = ui_server._workbench_event_payload_for_context(context, 'message.updated', json.dumps({'type': 'message.updated', 'data': row}))
        return json.loads(payload)['data'].get('unanswered')

    assert told(instance_owner_context()) == row['unanswered']
    monkeypatch.setattr(unanswered, '_may_read', lambda conn, context, main: context is None or context.instance_role != 'viewer')
    assert told(reader) is None
