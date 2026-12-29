"""Claude Code, Codex, OpenCode and Antigravity on the road of Vibey: who speaks is decided by facts, and where a program
has no step of ours, a word belongs to the Turn its Session has running."""
import json
import re
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.control_requests import new_request
from core.handlers.cli_requests import handle_control_request
from core.speech import spoken
from core.speech_route import TURN, send_room
from storage import message_deliveries as store, projects_service, turn_speech
from storage.background import run_update_event_transaction
from storage.pagination import PageRequest
from tests.test_partner_topic_talk import accept, end, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401


@pytest.fixture(params=turn_speech.OTHER_BACKENDS)
def chat(request, talk, tmp_path, monkeypatch):  # noqa: F811
    engine, owner, wakes = talk
    with engine.begin() as conn:
        project = projects_service.create_project(conn, str(tmp_path), 'Work')
        turn_speech.set_every_session(conn, True)
        turn_speech.set_backend(conn, request.param, True)
    made = owner('POST', '/api/sessions', payload={'agent_backend': request.param, 'project_id': project['id']})
    assert made.status_code in (200, 201), made.text
    sid = made.get_json()['id']
    monkeypatch.setenv('AVIBE_SESSION_ID', sid)
    monkeypatch.setenv('AVIBE_CALLER_BACKEND', request.param)
    monkeypatch.setenv('AVIBE_CALLER_PLATFORM', 'avibe')
    monkeypatch.setattr('core.speech_route._START_CONFIRMED_WITHIN', 0.2)
    return SimpleNamespace(engine=engine, owner=owner, wakes=wakes, sid=sid, backend=request.param)


def begin(chat, text='What is left?', tid='turn_other', taken=True):
    send(chat.owner, chat.sid, text, key=tid)
    with chat.engine.begin() as conn:
        row = store.get_delivery(conn, chat.wakes[-1]['id'])
        store.claim_start_batch(conn, turn_id=tid, session_id=chat.sid, backend=chat.backend, deliveries=[row], dispatch_text=row['dispatch_text'])
        if taken:
            assert accept(conn, tid)
    return tid


def asks(address, key=None, **more):
    return new_request('message.send', {**dict(message='Two things', address=address, queue=False, no_reply=False, speech_call=TURN,
                                               operation_key=key or uuid4().hex), **more})


async def submit(request):
    return (await handle_control_request(SimpleNamespace(config=None), request.to_payload()))['payload']


def while_it_waits(monkeypatch, happens):
    """Only this module's clock: another thread sleeps too. It gives up for its reasons, not because one look was slow."""
    monkeypatch.setattr('core.speech_route._START_CONFIRMED_WITHIN', 60)
    monkeypatch.setattr('core.speech_route.time', SimpleNamespace(monotonic=time.monotonic, sleep=happens))


def said(chat):
    return [(row['author'], row['text']) for row in chat.owner('GET', f'/api/sessions/{chat.sid}/messages').get_json()['messages']]


@pytest.mark.asyncio
async def test_a_command_speaks_in_the_turn_its_session_has_running(chat, published):  # noqa: F811
    refused = dict(ok=False, code='room_no_live_turn', handle=chat.sid)
    assert await submit(asks(chat.sid)) == refused  # Nothing runs, and the next Turn will speak.
    tid = begin(chat)
    first = asks(chat.sid)
    word = await submit(first)
    assert word == dict(ok=True, kind='room', address=chat.sid, number=word['number'])
    assert await submit(first) == word  # Its receipt was lost: the same word, not a second one.
    assert send_room(None, asks('ses_main')) is None  # To somebody else it is a letter.
    assert (await submit(asks(chat.sid, queue=True)))['code'] == 'room_when'
    with chat.engine.connect() as conn:
        assert [each.destination for each in spoken(conn, tid)] == [chat.sid]
    assert end(chat.engine, tid)
    assert said(chat) == [('user', 'What is left?'), ('agent', 'Two things')]
    assert await submit(first) == word and await submit(asks(chat.sid)) == refused


def test_only_with_its_own_key(chat):
    with chat.engine.begin() as conn:
        assert turn_speech.speaks(conn, chat.sid)
        turn_speech.set_backend(conn, chat.backend, False)
        assert not turn_speech.speaks(conn, chat.sid) and turn_speech.snapshot(conn, chat.sid, 'an-acp-agent') == '{}'
    tid = begin(chat)
    with chat.engine.connect() as conn:
        assert not turn_speech.marked(conn, tid)
    assert send_room(None, asks(chat.sid, speech_call=None)) is None  # As before: a letter to itself.


def test_its_shell_and_its_prompt_say_so_only_in_such_a_turn(chat):
    from core.caller_context import AVIBE_SPEECH_CALL_ENV, caller_env_for_platform_payload
    from core.system_prompt_injection import build_system_prompt_injection

    for speaks in (True, False):
        spec = {'agent_session_id': chat.sid, 'vibe_agent_backend': chat.backend, **({'speaks_by_send': True} if speaks else {})}
        assert caller_env_for_platform_payload(spec).get(AVIBE_SPEECH_CALL_ENV) == (TURN if speaks else None)
        prompt = build_system_prompt_injection(backend=chat.backend, context=SimpleNamespace(platform='avibe', platform_specific=spec), names_topics=True)
        assert ('text you output is displayed to the user. In Avibe it is not' in prompt) is (speaks and chat.backend == 'claude')
        assert ('You speak only with `vibe send`' in prompt) is speaks and ('## Silent replies' in prompt) is not speaks
        assert prompt.count(chat.sid) == build_system_prompt_injection(
            backend=chat.backend, context=SimpleNamespace(platform='avibe', platform_specific={**spec, 'speaks_by_send': False})).count(chat.sid)
    assert AVIBE_SPEECH_CALL_ENV not in caller_env_for_platform_payload(
        {'agent_session_id': chat.sid, 'vibe_agent_backend': 'vibey', 'speaks_by_send': True})


def test_that_the_way_has_changed_stands_above_the_first_input(chat):
    from core.agent_input import SPEAKING_TRANSITION_LINE
    from storage import messages_service
    from tests.test_quotes_both_ways import _read

    with chat.engine.begin() as conn:
        messages_service.append(conn, scope_id=None, session_id=chat.sid, platform='avibe', author='agent', message_type='result', text='The old way', source='agent')
    for tid, told in (('turn_one', True), ('turn_two', False)):
        begin(chat, tid, tid, taken=False)
        lines = _read(chat.engine, chat.wakes[-1:], tid)
        assert (lines[0] == SPEAKING_TRANSITION_LINE) is told
        # It reads the words just once, so their number stands above them although nobody has shown them yet.
        number = int(re.match(rf'\[Topic {chat.sid}/(\d+)\b', lines[int(told)])[1])
        with chat.engine.begin() as conn:
            assert accept(conn, tid)
        assert [row['number'] for row in chat.owner('GET', f'/api/sessions/{chat.sid}/messages').get_json()['messages'] if row['text'] == tid] == [number]
        assert end(chat.engine, tid)


@pytest.mark.asyncio
async def test_its_final_message_and_what_stands_beside_its_work_are_steps_however_long(chat, tmp_path):
    from core.message_output import terminal_turn_output
    from tests.test_vibey_agent import _context, _Harness

    h, ends = _Harness(chat.engine, tmp_path, 'avibe', [], session_id=chat.sid), []
    h.controller.session_turns.on_terminal_result = lambda _context, *, terminal_evidence, **_: ends.append(terminal_evidence)
    for tid, speaks in (('turn_one', True), ('turn_two', False)):
        begin(chat, tid, tid)
        context = _context('avibe', chat.sid, turn_id=tid, delivery_id=chat.wakes[-1]['id'])
        context.platform_specific.update(agent_session_target={'id': chat.sid, 'agent_backend': chat.backend}, vibe_agent_backend=chat.backend,
                                         **({'speaks_by_send': True} if speaks else {}))
        before = said(chat)
        # Long enough that the Web would keep a copy of it for everybody to see.
        beside, final = (f'{what} {tid}. ' + 'It goes on and on. ' * 40 for what in ('Beside', 'Done with'))
        await h.controller.emit_agent_message(context, 'assistant', beside)
        await h.controller.emit_agent_message(context, 'result', final, output=terminal_turn_output())
        assert bool(ends[-1].get('last_words')) is speaks
        kept = [(kind, row['content_text'].strip()) for kind in ('assistant', 'interim', 'result', 'notify') for row in h.rows(kind) if tid in (row['content_text'] or '')]
        shown = [('interim', beside.strip()), ('result', final.strip())]
        assert kept == [('assistant', beside.strip()), *([('assistant', final.strip())] if speaks else shown)]
        assert said(chat)[len(before):] == ([] if speaks else [('agent', text) for _, text in shown])
        end(chat.engine, tid)


@pytest.mark.parametrize('how', ['joins', 'waits'])
def test_his_words_have_their_number_however_they_come_in(chat, how):
    """Beside a running Turn, or as the next one after he has cut that one off."""
    from tests.test_quotes_both_ways import _read

    first = begin(chat, 'Long work', 'turn_first')
    send(chat.owner, chat.sid, 'And this?', key='second')
    with chat.engine.begin() as conn:
        row = store.get_delivery(conn, chat.wakes[-1]['id'])
        if how == 'joins':
            assert store.open_steer_attempt(conn, row['id'], expected_version=row['version'], turn_id=first,
                                            attempt_id='atm_second', expected_native_turn_id='native')
        else:
            store.insert_turn(conn, turn_id='turn_second', session_id=chat.sid, initial_delivery_id=row['id'], state='waiting', backend=chat.backend)
            row = store.cas_delivery(conn, row['id'], expected_version=row['version'], expected_states=(row['state'],), values={
                'state': 'interrupt_waiting', 'turn_id': 'turn_second', 'turn_role': 'initial', 'turn_position': 0})
    if how == 'waits':
        assert end(chat.engine, first, 'canceled', settled_by='stopped')
        with chat.engine.begin() as conn:
            assert store.activate_waiting_successor(conn, turn=store.get_turn(conn, 'turn_second'), delivery=store.get_delivery(conn, row['id']))
    turn = first if how == 'joins' else 'turn_second'
    number = int(re.match(rf'\[Topic {chat.sid}/(\d+)\b', _read(chat.engine, [row], turn)[0])[1])
    with chat.engine.begin() as conn:
        assert (store.materialize_steer_acceptance(conn, leader_delivery_id=row['id'], expected_attempt_id='atm_second', turn_id=first, evidence={})
                if how == 'joins' else accept(conn, turn))
    assert [row['number'] for row in chat.owner('GET', f'/api/sessions/{chat.sid}/messages').get_json()['messages'] if row['text'] == 'And this?'] == [number]


def test_a_letter_of_its_turn_counts_as_said_in_it(chat):
    from storage.agent_mailbox import keep_message
    from storage.agent_messages import speech_call

    token = speech_call.set(TURN)
    try:
        with chat.engine.begin() as conn:
            keep_message(conn, chat.sid, 'ses_main', 'Before it ran')
        tid = begin(chat)
        with chat.engine.begin() as conn:
            kept = keep_message(conn, chat.sid, 'ses_main', 'It is done')
            assert [(word.destination, word.number) for word in spoken(conn, tid)] == [('ses_main', kept['number'])]
            turn_speech.set_backend(conn, chat.backend, False)
        assert end(chat.engine, tid)
        tid = begin(chat, 'turn_before', 'As before')  # Its shell can be older than the switch.
        with chat.engine.begin() as conn:
            keep_message(conn, chat.sid, 'ses_main', 'In a Turn that is answered by its final message')
            assert spoken(conn, tid) == []
    finally:
        speech_call.reset(token)


def ends_with_words(chat, tid, outcome='completed', words=300, **about):
    """Its program ends the Turn with a last message. What waits for the Session after that, first one first."""
    from core.closing_slip import LAST_WORDS

    with run_update_event_transaction(chat.engine) as conn:
        assert store.terminalize_turn(conn, tid, outcome=outcome, settled_by='done', evidence_kind='result', evidence={
            'result_text': '', LAST_WORDS: words, 'output_provenance': {'turn_id': tid, **about}})['changed']
        return [store.get_delivery(conn, row['id']) for row in store.list_queued(conn, chat.sid)]


def test_an_answer_that_was_only_written_comes_back_once(chat, monkeypatch):
    from tests.test_quotes_both_ways import _read

    tid = begin(chat)
    send(chat.owner, chat.sid, 'And then?', key='later')
    with chat.engine.begin() as conn:
        waits = chat.wakes[-1]['id']
        # Long before this Turn began, and he has pressed for it.
        store.cas_delivery(conn, waits, expected_version=store.get_delivery(conn, waits)['version'], expected_states=('reserved',),
                           values={'state': 'queued', 'priority': 'p1', 'submitted_at': '2026-01-01T00:00:00Z'})
    before = said(chat)
    number = next(row['number'] for row in chat.owner('GET', f'/api/sessions/{chat.sid}/messages').get_json()['messages'] if row['text'] == 'What is left?')
    line, his = ends_with_words(chat, tid)
    assert his['id'] == waits  # The line is about the Turn before, so it comes first.
    with chat.engine.connect() as conn:
        assert store.claimable_fifo_head(conn, chat.sid)['id'] == line['id'] and store.count_queued(conn, chat.sid) == 1
        assert [row['id'] for row in store.list_queued_page(conn, chat.sid, page_request=PageRequest(page=1, limit=9)).items] == [waits]
    monkeypatch.setattr('tests.test_quotes_both_ways.QUIET', SimpleNamespace(include_time_info=True, include_user_info=True))
    above, words = _read(chat.engine, [line], 'turn_back')
    assert words == f'[Nobody reads the final message. To say this to the user: vibe send {chat.sid}/{number}]'
    assert re.fullmatch(r'\[Now: [^,]+\]', above)  # From nobody: it is the system's.
    page = chat.owner('GET', f'/api/sessions/{chat.sid}/messages').get_json()
    assert said(chat) == before and 'Nobody reads' not in str(page)
    with chat.engine.begin() as conn:
        assert line['id'] not in [row['id'] for row in store.list_queued(conn, chat.sid, include_steering=True)]
        store.claim_start_batch(conn, turn_id='turn_back', session_id=chat.sid, backend=chat.backend, deliveries=[line], dispatch_text=line['dispatch_text'])
        assert accept(conn, 'turn_back') and turn_speech.marked(conn, 'turn_back')
    assert said(chat) == before
    assert [row['id'] for row in ends_with_words(chat, 'turn_back')] == [waits]  # Once: it may have had nothing to say.


@pytest.mark.parametrize('ends', ['it cannot be started', 'he stops it'])
def test_a_line_that_was_never_read_does_not_hold_up_what_he_says_next(chat, ends):
    """Nobody sees it in the queue, so nobody could try again or take it away."""
    from core.session_turns import SessionTurnManager

    line, = ends_with_words(chat, begin(chat))
    send(chat.owner, chat.sid, 'And then?', key='later')
    his = chat.wakes[-1]['id']
    with chat.engine.begin() as conn:
        store.cas_delivery(conn, his, expected_version=store.get_delivery(conn, his)['version'], expected_states=('reserved',),
                           values={'state': 'queued', 'priority': 'p1'})  # He has pressed for it.
    manager = SessionTurnManager()
    manager._engine = chat.engine
    starts = 3 if ends == 'it cannot be started' else 1
    for n in range(starts):
        with chat.engine.begin() as conn:
            row = store.claimable_fifo_head(conn, chat.sid)  # Tried again before his words, or it would speak of the wrong last message.
            assert row['id'] == line['id'], n
            store.claim_start_batch(conn, turn_id=f'turn_try{n}', session_id=chat.sid, backend=chat.backend, deliveries=[row], dispatch_text=row['dispatch_text'])
        why = dict(settled_by='no_terminal_result', evidence_kind='definitive_prewrite_failure', evidence={'reason': 'no_terminal_result'}
                   ) if starts == 3 else dict(settled_by='stopped', evidence_kind='stop', evidence={'origin': 'person_stop'})
        assert manager._terminalize_durable_turn(f'turn_try{n}', 'not_written', **why)['changed']
    with chat.engine.connect() as conn:
        assert store.get_delivery(conn, line['id'])['state'] == 'retired'
        assert store.claimable_fifo_head(conn, chat.sid)['id'] == his or store.get_delivery(conn, his)['state'] != 'queued'


def test_a_line_whose_program_went_away_before_it_began_comes_first_again(chat):
    from core.session_turns import SessionTurnManager

    line, = ends_with_words(chat, begin(chat))
    send(chat.owner, chat.sid, 'And then?', key='later')
    his = chat.wakes[-1]['id']
    with chat.engine.begin() as conn:
        store.cas_delivery(conn, his, expected_version=store.get_delivery(conn, his)['version'], expected_states=('reserved',), values={'state': 'queued', 'priority': 'p1'})
        store.claim_start_batch(conn, turn_id='turn_gone', session_id=chat.sid, backend=chat.backend, deliveries=[line], dispatch_text=line['dispatch_text'])
    manager = SessionTurnManager()
    manager._engine = chat.engine
    assert manager._compensate_retired_start_claim('turn_gone')
    with chat.engine.connect() as conn:
        assert store.claimable_fifo_head(conn, chat.sid)['id'] == line['id']


def test_the_line_has_the_authority_and_the_place_of_who_asked(chat):
    """The answer to it goes where he asked: into a room of a chat app, or on the page."""
    asker = {'instance_role': 'member', 'user_key': 'u7'}
    tid = begin(chat)
    with chat.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET platform='telegram', metadata_json=json_set(metadata_json,'$.resource_user_context',json(?)) WHERE session_id=? AND author='user'",
                             (json.dumps(asker), chat.sid))
    line, = ends_with_words(chat, tid)
    heard = store.delivery_payload(line)
    assert heard['metadata']['resource_user_context'] == asker and heard['platform'] == 'telegram'


def test_somebody_called_like_a_line_of_the_system_stays_somebody(chat, monkeypatch):
    from tests.test_quotes_both_ways import _read

    monkeypatch.setattr('tests.test_quotes_both_ways.QUIET', SimpleNamespace(include_time_info=False, include_user_info=True))
    tid = begin(chat)
    with chat.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET author_id='u7', author_name='closing_net' WHERE session_id=? AND author='user'", (chat.sid,))
    assert 'from' in _read(chat.engine, [chat.wakes[-1]], tid)[0]


def joins(chat, tid, text):
    """He writes on while the Turn runs, and the program takes it in."""
    send(chat.owner, chat.sid, text, key='joins')
    with chat.engine.begin() as conn:
        row = store.get_delivery(conn, chat.wakes[-1]['id'])
        opened = store.open_steer_attempt(conn, row['id'], expected_version=row['version'], turn_id=tid, attempt_id='joins',
                                          expected_native_turn_id=store.get_turn(conn, tid)['native_turn_id'])
        assert store.mark_attempt_receipt(conn, row['id'], expected_version=opened['version'], outcome='accepted', receipt={})
        assert store.materialize_steer_acceptance(conn, leader_delivery_id=row['id'], expected_attempt_id='joins', turn_id=tid, evidence={})


def test_the_line_names_the_last_of_his_questions(chat):
    tid = begin(chat, 'The first question')
    joins(chat, tid, 'The second one')
    numbers = {row['text']: row['number'] for row in chat.owner('GET', f'/api/sessions/{chat.sid}/messages').get_json()['messages']}
    line, = ends_with_words(chat, tid)
    assert line['dispatch_text'].endswith(f"vibe send {chat.sid}/{numbers['The second one']}]"), (line['dispatch_text'], numbers)


@pytest.mark.parametrize('why', ['a word was sent', 'it failed', 'nobody asked', 'it has an answer on a page', 'he put the chat away'])
@pytest.mark.asyncio
async def test_words_that_are_not_lost_do_not_come_back(chat, published, monkeypatch, why):  # noqa: F811
    if why == 'nobody asked':  # A Watch that found nothing may end in silence.
        with chat.engine.begin() as conn:
            row = store.insert_delivery(conn, delivery_id='dlv_watch', session_id=chat.sid, priority='p3', state='queued', dispatch_text='Look again', snapshot=store.message_snapshot(
                scope_id=None, session_id=chat.sid, platform='avibe', author='harness', source='harness', message_type='harness', text='Look again'))
            store.claim_start_batch(conn, turn_id='turn_other', session_id=chat.sid, backend=chat.backend, deliveries=[row], dispatch_text='Look again')
            assert accept(conn, 'turn_other')
    else:
        begin(chat)
    if why == 'a word was sent':
        assert (await submit(asks(chat.sid)))['ok']
    if why == 'he put the chat away':
        with chat.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE agent_sessions SET status='archived' WHERE id=?", (chat.sid,))
    if why == 'it has an answer on a page':
        monkeypatch.setattr('core.closing_slip.reached_nobody', lambda *_, **__: False)
    assert ends_with_words(chat, 'turn_other', 'failed' if why == 'it failed' else 'completed') == []


@pytest.mark.asyncio
@pytest.mark.parametrize('about, text, asked', [([], '', True), (['run_letter'], '', True), (['run_script'], '', False), (None, '', False),
                                               (None, 'All green.', True), (None, '<silent>nothing to say</silent>', False)])
async def test_words_given_before_an_empty_end_are_words_too(chat, tmp_path, about, text, asked):
    """Claude goes on by itself about something in the background: its words go first, and its Turn ends without any."""
    from core.closing_slip import LAST_WORDS
    from core.message_output import MessageOutput
    from tests.test_vibey_agent import _context, _Harness

    now = '2026-12-28T00:00:00Z'
    with chat.engine.begin() as conn:
        for run, kind, actor in (('run_letter', 'agent', 'ses_main'), ('run_script', 'cli', None)):
            conn.exec_driver_sql("INSERT INTO agent_runs (id, run_type, status, session_id, source_kind, source_actor, created_at, updated_at, metadata_json) "
                                 "VALUES (?, 'agent_run', 'running', ?, ?, ?, ?, ?, '{}')", (run, chat.sid, kind, actor, now, now))
    tid = begin(chat)
    h = _Harness(chat.engine, tmp_path, 'avibe', [], session_id=chat.sid)
    context = _context('avibe', chat.sid, turn_id=tid, delivery_id=chat.wakes[-1]['id'])
    context.platform_specific.update(agent_session_target={'id': chat.sid, 'agent_backend': chat.backend}, vibe_agent_backend=chat.backend, speaks_by_send=True)
    await h.controller.emit_agent_message(context, 'result', text, output=MessageOutput(
        completes_turn=True, completes_run=False, metadata={} if about is None else {LAST_WORDS: about}))
    assert h.controller.terminal_evidence[-1].get('last_words') == (len(text) or True if asked else None)


def by_itself(chat, tid, author='harness'):
    """A Turn nobody asked for: its program goes on with something it had in the background, or he put an emoji somewhere."""
    with chat.engine.begin() as conn:
        row = store.insert_delivery(conn, delivery_id='dlv_' + tid, session_id=chat.sid, priority='p3', state='queued', dispatch_text='', snapshot=store.message_snapshot(
            scope_id=None, session_id=chat.sid, platform='avibe', author=author, source='agent_initiated' if author == 'harness' else 'user',
            message_type='agent_initiated', text='It goes on', metadata={'reaction': True} if author == 'user' else {}))
        store.claim_start_batch(conn, turn_id=tid, session_id=chat.sid, backend=chat.backend, deliveries=[row], dispatch_text='')
        assert accept(conn, tid)
    return tid


@pytest.mark.parametrize('case, comes', [
    ('as much as an emoji says', False), ('no emoji', True), ('a report', True), ('nobody knows how long', True), ('on another message', True), ('put there before it went on by itself', True),
    ('he said two things', True), ('a question', True), ('eine Frage？', True)])
def test_an_emoji_of_its_own_on_what_he_said_last_is_its_answer(chat, case, comes):
    """After "thank you", or where a thumbs-up was asked for. Where it is not certain, it is asked: that costs a moment, and an
    answer that was only written is lost, whatever emoji stands there."""
    from tests.test_every_session_speaks import _react

    first = begin(chat, {'a question': 'What is the port? Thanks', 'eine Frage？': '端口是多少？'}.get(case, 'Thank you'), 'turn_first')
    if case == 'he said two things':  # The emoji stands on the second one, and the answer to the first was only written.
        joins(chat, first, 'Thanks')
    number = chat.owner('GET', f'/api/sessions/{chat.sid}/messages').get_json()['messages'][-1]['number']
    assert case == 'no emoji' or _react(chat.engine, chat.sid, f'{chat.sid}/{number}')['ok']
    ending = dict(tid=first, words=True if case == 'nobody knows how long' else 71)
    if case == 'a report':
        ending['words'] = 201
    elif case == 'on another message':
        assert end(chat.engine, first)
        ending['tid'] = begin(chat, 'And then?', 'turn_next')
    elif case == 'put there before it went on by itself':
        assert end(chat.engine, first)
        ending |= dict(tid=by_itself(chat, 'turn_own'), origin_turn=first)
    assert bool(ends_with_words(chat, **ending)) is comes


def test_what_its_program_found_by_itself_is_his_where_he_had_asked_for_it(chat):
    """Over as many Turns as it goes on by itself, and with the place and the authority of his question."""
    first = begin(chat, 'Tell me when the tests are through', 'turn_first')
    with chat.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET platform='telegram', metadata_json=json_set(metadata_json,'$.resource_user_context',json(?)) WHERE session_id=? AND author='user'",
                             (json.dumps({'user_key': 'u7'}), chat.sid))
    assert end(chat.engine, first)
    with run_update_event_transaction(chat.engine) as conn:  # It looks, and has nothing to say yet.
        store.terminalize_turn(conn, by_itself(chat, 'turn_looks'), outcome='completed', settled_by='done', evidence_kind='result',
                               evidence={'result_text': '', 'output_provenance': {'turn_id': 'turn_looks', 'origin_turn': first}})
        assert not store.list_queued(conn, chat.sid)
    line, = ends_with_words(chat, by_itself(chat, 'turn_own'), origin_turn='turn_looks')
    heard = store.delivery_payload(line)
    assert re.fullmatch(rf'\[Nobody reads the final message\. To say this to the user: vibe send {chat.sid}(/\d+)?\]', line['dispatch_text'])
    assert heard['metadata']['resource_user_context'] == {'user_key': 'u7'} and heard['platform'] == 'telegram'


@pytest.mark.parametrize('words, comes', [(200, True), (199, False), (True, False)])
def test_what_a_watch_brings_that_he_asked_for_comes_back_too(chat, words, comes):
    first = begin(chat, 'Tell me when the tests are through', 'turn_first')
    assert end(chat.engine, first)
    tid = by_itself(chat, 'turn_watch')
    with chat.engine.begin() as conn:
        now = conn.exec_driver_sql('SELECT created_at FROM session_turns WHERE id=?', (first,)).scalar()
        conn.exec_driver_sql("INSERT INTO run_definitions (id, definition_type, session_id, enabled, created_at, updated_at, metadata_json) "
                             "VALUES ('w', 'watch', ?, 0, ?, ?, '{}')", (chat.sid, now, now))
        conn.exec_driver_sql("INSERT INTO agent_runs (id, definition_id, run_type, status, source_kind, session_id, delivery_id, created_at, updated_at, metadata_json) "
                             "VALUES ('w', 'w', 'watch', 'running', 'watch', ?, ?, ?, ?, '{}')", (chat.sid, 'dlv_' + tid, now, now))
    lines = ends_with_words(chat, tid, words=words)
    assert [bool(re.search(rf'vibe send {chat.sid}(/\d+)?\]$', line['dispatch_text'])) for line in lines] == [True] * comes
    if comes:  # Once: what the line alone began is not asked again.
        with chat.engine.begin() as conn:
            store.claim_start_batch(conn, turn_id='turn_back', session_id=chat.sid, backend=chat.backend, deliveries=lines, dispatch_text=lines[0]['dispatch_text'])
            assert accept(conn, 'turn_back')
        assert ends_with_words(chat, 'turn_back') == []


@pytest.mark.parametrize('about', ['a watch', 'nobody knows what', 'an emoji'])
def test_what_nobody_asked_for_does_not_come_back(chat, about):
    asked = {}
    if about == 'a watch':
        with chat.engine.begin() as conn:
            row = store.insert_delivery(conn, delivery_id='dlv_watch', session_id=chat.sid, priority='p3', state='queued', dispatch_text='Look again', snapshot=store.message_snapshot(
                scope_id=None, session_id=chat.sid, platform='avibe', author='harness', source='harness', message_type='harness', text='Look again'))
            store.claim_start_batch(conn, turn_id='turn_watch', session_id=chat.sid, backend=chat.backend, deliveries=[row], dispatch_text='Look again')
            assert accept(conn, 'turn_watch')
        assert end(chat.engine, 'turn_watch')
        asked = {'origin_turn': 'turn_watch'}
    assert ends_with_words(chat, by_itself(chat, 'turn_own', 'user' if about == 'an emoji' else 'harness'), **asked) == []


def test_the_way_of_the_turn_before_is_one_step(chat):
    """It is looked up while the writer's lock is held, and a chat has thousands of Turns."""
    with chat.engine.connect() as conn:
        plan = [row[3] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + turn_speech.LAST_TURN, (chat.sid,))]
    assert len(plan) == 1 and 'ix_session_turns_session_created (session_id=?)' in plan[0]


def test_it_is_asked_for_no_slip(chat):
    with chat.engine.begin() as conn:
        turn_speech.set_slip(conn, True)
    tid = begin(chat)
    with chat.engine.connect() as conn:
        assert turn_speech.marked(conn, tid) and not turn_speech.facts(conn, tid).get('slip')


def test_the_number_given_ahead_is_the_one_its_message_has(chat):
    from storage import room_numbers
    from storage.agent_session_rows import reserve_write_lock

    row = {'id': 'msg_ahead', 'session_id': chat.sid, 'platform': 'avibe', 'scope_id': None, 'author': 'user', 'type': 'user', 'created_at': '2026-12-28T00:00:00Z'}
    with chat.engine.begin() as conn:
        reserve_write_lock(conn)
        room_numbers.reserve(conn, chat.sid, row['id'])
        ahead = room_numbers.number_for(conn, chat.sid, row['id'])
        room_numbers.record(conn, row)
        assert ahead and row['number'] == ahead


@pytest.mark.asyncio
async def test_an_answer_that_does_not_end_its_turn_is_a_step_too_and_counts_as_delivered(chat, tmp_path):
    """Words that join while a program is answering, or a second answer of its own: it says the first one, and goes on."""
    from core.message_output import MessageOutput
    from tests.test_vibey_agent import _context, _Harness

    h = _Harness(chat.engine, tmp_path, 'avibe', [], session_id=chat.sid)
    tid = begin(chat)
    context = _context('avibe', chat.sid, turn_id=tid, delivery_id=chat.wakes[-1]['id'])
    context.platform_specific.update(agent_session_target={'id': chat.sid, 'agent_backend': chat.backend}, vibe_agent_backend=chat.backend, speaks_by_send=True)
    before = said(chat)
    for _ in range(2):  # Read again after a restart: the same answer, not a second one.
        assert await h.controller.emit_agent_message(context, 'result', 'The first answer.', output=MessageOutput(
            completes_turn=False, completes_run=False, idempotency_key='native_7'))
    assert await h.controller.emit_agent_message(context, 'result', 'Another one.', output=MessageOutput(completes_turn=False, completes_run=False))
    assert [row['content_text'] for row in h.rows('assistant')] == ['The first answer.', 'Another one.'] and not h.rows('result')
    assert said(chat) == before
    # Nor what it says about something it had in the background.
    assert await h.controller.emit_agent_message(context, 'result', 'The server is up.', output=MessageOutput(detached=True, completes_run=False, records_run_output=False))
    assert said(chat) == before and [row['content_text'] for row in h.rows('assistant')][-1] == 'The server is up.'


@pytest.mark.asyncio
async def test_nothing_is_said_in_a_turn_that_may_never_have_begun(chat, monkeypatch):
    """A command left over from the Turn before finds the next one claimed, but its program has not confirmed the start."""
    from core import speech_route
    from storage.agent_mailbox import keep_message
    from storage.agent_messages import speech_call

    tid = begin(chat, taken=False)
    monkeypatch.setattr(speech_route, '_START_CONFIRMED_WITHIN', 0)
    refused = await submit(asks(chat.sid))
    assert not refused['ok'] and said(chat) == []
    token = speech_call.set(TURN)
    try:
        with chat.engine.begin() as conn:
            keep_message(conn, chat.sid, 'ses_main', 'From before')
            assert not spoken(conn, tid)
    finally:
        speech_call.reset(token)
    monkeypatch.setattr(speech_route, '_START_CONFIRMED_WITHIN', 5)
    waits = []

    def slept(_):
        waits.append(1)
        with chat.engine.begin() as conn:
            assert accept(conn, tid)

    while_it_waits(monkeypatch, slept)  # Its first command was quicker than the record of its start.
    assert (await submit(asks(chat.sid)))['ok'] and waits == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize('spoke', [True, False])
async def test_a_turn_a_program_begins_by_itself_goes_on_as_the_one_before(chat, spoke, monkeypatch):
    """Its prompt and its shell are those of the Turn before, whatever the switch says by now."""
    from tests.test_session_delivery_fsm import _Controller
    from tests.test_vibey_agent import _context
    from core.session_turns import SessionTurnManager

    with chat.engine.begin() as conn:
        turn_speech.set_backend(conn, chat.backend, not spoke)
    controller = _Controller()
    controller.resolve_agent_for_context = lambda _: chat.backend
    manager = SessionTurnManager(controller)
    context = _context('avibe', chat.sid, turn_id='turn_own', delivery_id='')
    context.platform_specific.update(agent_session_target={'id': chat.sid, 'agent_backend': chat.backend}, vibe_agent_backend=chat.backend,
                                     **({'speaks_by_send': True} if spoke else {}))
    if spoke:  # Its first command can come before its Turn is open, and nothing else runs.
        while_it_waits(monkeypatch, lambda _: manager.register_agent_initiated_turn(context))
        assert (await submit(asks(chat.sid)))['ok'] and ('agent', 'Two things') in said(chat)
    else:
        assert manager.register_agent_initiated_turn(context) is True
    with chat.engine.connect() as conn:
        assert turn_speech.marked(conn, 'turn_own') is spoke and not turn_speech.facts(conn, 'turn_own').get('pending')
        assert turn_speech.begun_by_its_program(conn, 'turn_own')
    for task in [turn.task for turn in manager.in_flight.values()]:
        task.cancel()


@pytest.mark.parametrize('before', [True, False])
def test_while_something_runs_in_the_background_the_way_stays_as_it_was(chat, before):
    """The program is not started anew then, so it keeps its prompt: switched meanwhile, he is answered as it was told."""
    from storage.models import runtime_records
    from storage.session_activities import ACTIVITY_RECORD_TYPE

    with chat.engine.begin() as conn:
        turn_speech.set_backend(conn, chat.backend, before)
    begin(chat, 'Start the server', 'turn_first')
    assert end(chat.engine, 'turn_first')
    now = '2026-12-28T00:00:00Z'
    with chat.engine.begin() as conn:
        turn_speech.set_backend(conn, chat.backend, not before)
        conn.execute(runtime_records.insert().values(id='activity', record_type=ACTIVITY_RECORD_TYPE, session_anchor=chat.sid, workdir='/tmp', created_at=now,
                                                     updated_at=now, payload_json='{"phase":"active","activity":{}}', record_key='activity'))
    begin(chat, 'How is it?', 'turn_second')
    assert end(chat.engine, 'turn_second')
    with chat.engine.begin() as conn:
        assert turn_speech.marked(conn, 'turn_second') is before
        conn.execute(runtime_records.delete())
    begin(chat, 'And now?', 'turn_third')
    with chat.engine.connect() as conn:
        assert turn_speech.marked(conn, 'turn_third') is not before


@pytest.mark.asyncio
@pytest.mark.parametrize('background', [False, True])
async def test_it_is_told_that_its_final_message_is_read_also_while_something_runs_in_the_background(chat, background):
    """The way of the next Turn hangs on that work. What the user sees of this one does not."""
    from storage.models import runtime_records
    from storage.session_activities import ACTIVITY_RECORD_TYPE

    now = '2026-12-28T00:00:00Z'
    with chat.engine.begin() as conn:
        turn_speech.set_backend(conn, chat.backend, False)
    tid = begin(chat, 'Start the server', 'turn_shown')
    with chat.engine.begin() as conn:
        assert not turn_speech.marked(conn, tid)
        turn_speech.set_backend(conn, chat.backend, True)
        conn.exec_driver_sql("INSERT INTO agent_runs (id, run_type, status, session_id, source_kind, created_at, updated_at, metadata_json) "
                             "VALUES ('run_script', 'agent_run', 'queued', ?, 'cli', ?, ?, '{}')", (chat.sid, now, now))
        if background:
            conn.execute(runtime_records.insert().values(id='activity', record_key='activity', record_type=ACTIVITY_RECORD_TYPE, session_anchor=chat.sid,
                                                         workdir='/tmp', created_at=now, updated_at=now, payload_json='{"phase":"active","activity":{}}'))
    refused = dict(ok=False, code='room_final_is_read', handle=chat.sid)
    bare = {key: value for key, value in asks(chat.sid).arguments.items() if key not in ('speech_call', 'operation_key')}  # A shell without the way.
    assert await submit(asks(chat.sid)) == await submit(new_request('message.send', bare)) == refused
    with chat.engine.connect() as conn:
        assert turn_speech.final_is_read(conn, chat.sid, [dict(task_execution_id='run_script', source_kind='cli')])


@pytest.mark.asyncio
@pytest.mark.parametrize('speaks', [True, False])
async def test_a_command_waits_for_the_turn_it_was_given_in_and_for_no_other(chat, monkeypatch, speaks):
    """While it waits for the record of the start, that Turn is stopped and he writes something else."""
    from core import speech_route

    first = begin(chat, 'Old', 'turn_old', taken=False)

    def slept(_):
        with chat.engine.begin() as conn:
            assert accept(conn, first)
        assert end(chat.engine, first, 'canceled', settled_by='stopped')
        with chat.engine.begin() as conn:
            turn_speech.set_backend(conn, chat.backend, speaks)
        begin(chat, 'New', 'turn_new')

    while_it_waits(monkeypatch, slept)
    refused = await submit(asks(chat.sid))
    assert not refused['ok'] and refused['code'] == 'room_no_live_turn'  # And no letter to itself either.
    assert said(chat) == [('user', 'Old'), ('user', 'New')]


@pytest.mark.asyncio
async def test_where_nothing_runs_a_command_does_not_wait_for_what_he_writes_next(chat, monkeypatch):
    from core import speech_route

    while_it_waits(monkeypatch, lambda _: begin(chat, 'New', 'turn_new'))
    assert not (await submit(asks(chat.sid)))['ok'] and said(chat) == [('user', 'New')]


@pytest.mark.parametrize('spoke, held, waiting, goes_on', [
    (True, False, [], True), (True, False, ['its own'], True), (True, False, ['his'], False), (True, True, [], False), (False, False, [], False)])
def test_what_claude_does_by_itself_opens_its_turn_at_once(spoke, held, waiting, goes_on):
    from modules.agents.claude_agent import ClaudeAgent

    agent = SimpleNamespace(_buffered_assistant_messages={'key': ['a frame']} if held else {},
                            _pending_requests={'key': [SimpleNamespace(_claude_synthetic_owner=each == 'its own') for each in waiting]})
    context = SimpleNamespace(platform_specific={'speaks_by_send': True} if spoke else None)
    assert ClaudeAgent._goes_on_by_itself(agent, context, 'key') is goes_on


@pytest.mark.asyncio
async def test_a_start_that_is_recorded_between_two_looks_is_not_missed(chat, monkeypatch):
    """One look decides. A second one could see what the first did not, and give up on a Turn that has just begun."""
    tid, real = begin(chat, taken=False), turn_speech.of_a_shell
    looks = []

    def look(conn, sid):
        seen = real(conn, sid)
        if not looks:
            looks.append(seen)
            with chat.engine.begin() as other:
                assert accept(other, tid)
        return seen

    monkeypatch.setattr(turn_speech, 'of_a_shell', look)
    monkeypatch.setattr('core.speech_route._START_CONFIRMED_WITHIN', 60)
    assert (await submit(asks(chat.sid)))['ok'] and looks == [(tid, False)]


@pytest.mark.asyncio
@pytest.mark.parametrize('chat', ['opencode'], indirect=True)
async def test_a_turn_that_is_watched_again_after_a_restart_goes_on_as_it_began(chat, tmp_path):
    from core.message_output import terminal_turn_output
    from modules.agents.opencode.poll_loop import restored_context_from_poll_info, restored_request_from_poll_info
    from tests.test_opencode_restore_polls import _build_agent, _make_poll
    from tests.test_vibey_agent import _Harness

    h = _Harness(chat.engine, tmp_path, 'avibe', [], session_id=chat.sid)
    tid = begin(chat)
    with chat.engine.begin() as conn:
        turn_speech.set_backend(conn, 'opencode', False)  # Whatever the switch says by now.
    poll = _make_poll(platform='avibe', base_session_id=chat.sid, opencode_session_id='oc-1')
    poll.processing_indicator = {'platform': 'avibe', 'channel_id': chat.sid, 'opencode_native_steering': {'target_session_id': chat.sid, 'logical_turn_id': tid}}
    agent, *_ = _build_agent({'oc-1': poll})
    for context in (restored_context_from_poll_info(poll), restored_request_from_poll_info(agent, poll).context):
        assert context.platform_specific['speaks_by_send'] is True and context.platform_specific['vibe_agent_backend'] == 'opencode'
    before = said(chat)
    await h.controller.emit_agent_message(context, 'result', 'The final message.', output=terminal_turn_output())
    assert said(chat) == before and [row['content_text'] for row in h.rows('assistant')] == ['The final message.']


@pytest.mark.asyncio
@pytest.mark.parametrize('posts', [False, True])
async def test_a_script_reads_the_final_message_also_while_something_runs_in_the_background(chat, tmp_path, monkeypatch, posts):
    """Its Turn keeps the way of the program that is at work, but a script has no address, and a Task may post elsewhere."""
    from core.citations import CitationBundle
    from core.message_output import terminal_turn_output
    from core.session_turns import SessionTurnManager
    from storage.background import SQLiteBackgroundTaskStore
    from storage.models import runtime_records
    from storage.session_activities import ACTIVITY_RECORD_TYPE
    from tests.test_vibey_agent import _context, _Harness
    from vibe import cli

    begin(chat, 'Start the server', 'turn_first')
    assert end(chat.engine, 'turn_first')
    now = '2026-12-28T00:00:00Z'
    send(chat.owner, chat.sid, 'A script asks', key='script')
    with chat.engine.begin() as conn:
        conn.execute(runtime_records.insert().values(id='activity', record_key='activity', record_type=ACTIVITY_RECORD_TYPE, session_anchor=chat.sid, workdir='/tmp',
                                                     created_at=now, updated_at=now, payload_json='{"phase":"active","activity":{}}'))
        row = store.get_delivery(conn, chat.wakes[-1]['id'])
        conn.exec_driver_sql("INSERT INTO agent_runs (id, run_type, status, session_id, delivery_id, source_kind, created_at, updated_at, metadata_json) "
                             "VALUES ('run_script', 'agent_run', 'running', ?, ?, 'cli', ?, ?, '{}')", (chat.sid, row['id'], now, now))
        if posts:
            conn.exec_driver_sql("UPDATE agent_runs SET post_to='channel' WHERE id='run_script'")
        store.claim_start_batch(conn, turn_id='turn_script', session_id=chat.sid, backend=chat.backend, deliveries=[row], dispatch_text=row['dispatch_text'])
        assert turn_speech.marked(conn, 'turn_script')
    h = _Harness(chat.engine, tmp_path, 'avibe', [], session_id=chat.sid)
    turns = SessionTurnManager()
    turns._engine = chat.engine
    h.controller.session_turns.accepted_agent_run_ids_for_turn = turns.accepted_agent_run_ids_for_turn

    async def is_written(turn):  # A quick program is done before its start is on record, and with it its Runs.
        with chat.engine.begin() as conn:
            assert turn != 'turn_script' or accept(conn, turn)

    h.controller.session_turns._join_pending_native_start = is_written
    monkeypatch.setattr('core.message_dispatcher.materialize_citations', lambda text, sources: text.replace('[1]', '(its source)') if sources else text)
    context = _context('avibe', chat.sid, turn_id='turn_script', delivery_id=row['id'])
    context.platform_specific.update(agent_session_target={'id': chat.sid, 'agent_backend': chat.backend}, vibe_agent_backend=chat.backend, speaks_by_send=True,
                                     task_trigger_kind='agent_run', task_execution_id='run_script', accepted_agent_run_ids=['run_of_a_letter', 'run_script'],
                                     # Every Run has a place its result would go to; only one that was told to posts it there.
                                     delivery_override={'channel_id': chat.sid, 'platform': 'avibe', 'user_id': 'u1'})
    before = said(chat)
    sources = None if posts else CitationBundle(citations=(), markers=(), sources=())
    await h.controller.emit_agent_message(context, 'result', 'It is up.' if posts else 'It is up [1].', output=terminal_turn_output(), citations=sources)
    assert [row for row in said(chat)[len(before):] if row[0] == 'agent'] == ([('agent', 'It is up.')] if posts else [])
    assert not h.controller.terminal_evidence[-1].get('last_words')  # Somebody has them.
    runs = SQLiteBackgroundTaskStore()
    try:
        run = runs.get_run('run_script')
        assert run['status'] == 'succeeded' and run['result_text'] == ('It is up.' if posts else 'It is up (its source).')
        with chat.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE messages SET type='harness', author='harness' WHERE id=?", (row['id'],))
        shown = cli._cli_run_result_payload(runs, run)
        assert 'note' not in shown
    finally:
        runs.close()
    # The next one its program begins by itself. Claude's context is older than the Turn, and still names that Run.
    assert end(chat.engine, 'turn_script')
    begin(chat, 'And then', 'turn_next')
    context.platform_specific.update(turn_token='turn_next', delivery_id=chat.wakes[-1]['id'])
    before = said(chat)
    await h.controller.emit_agent_message(context, 'result', 'By itself.', output=terminal_turn_output())
    assert said(chat) == before
