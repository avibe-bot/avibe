"""``vibe topic`` and ``vibe send --edit | --withdraw`` through the real CLI and controller; only the socket is replaced.

The case that decides it (owner, 2026-12-26): he asks one partner that another opens a topic for him. A minute later
it stands on top of his list, unread, with that partner's first words, and the answer links to it.
"""
import asyncio
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from core.agent_input import topic_title_hint
from core.caller_context import CallerContext
from core.control_requests import failure
from core.handlers.cli_requests import handle_control_request
from core.speech_route import ENV, shell_call
from storage import messages_service
from tests.scenarios.permissions.test_cli_invocation_authority import _pair_instance, _snapshot
from tests.test_partner_speech import _call
from tests.test_partner_topic_talk import create, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_vibey_agent import published  # noqa: F401
from vibe import cli, internal_client


@pytest.fixture
def vibe(monkeypatch, capsys):
    """``await vibe('topic new --title x', words)`` as the partner's foreground command; returns (exit code, what it printed)."""
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')
    controller = SimpleNamespace(config=SimpleNamespace(reply_enhancements=True))

    def _controller_request(payload, **_):
        with monkeypatch.context() as mp:
            mp.setattr('core.inbox_events.is_controller_process', lambda: True)
            return asyncio.run(handle_control_request(controller, payload))

    monkeypatch.setattr(internal_client, 'control_request_sync', _controller_request)

    async def run(*argv, words=None):
        argv = argv[0].split() if len(argv) == 1 else argv
        monkeypatch.setattr(sys, 'stdin', io.StringIO(words or ''))
        monkeypatch.setattr(sys, 'argv', ['vibe', *argv])
        with pytest.raises(SystemExit) as done:
            await asyncio.to_thread(cli.main)
        out, err = capsys.readouterr()
        assert bool(err) == bool(done.value.code), (out, err)
        return (out or err).strip()

    return run


@pytest.fixture
async def speaking(talk, monkeypatch):  # noqa: F811
    """The partner ``main`` in a running Turn that began in its topic."""
    tid, sid, _, call = await _call(talk)
    with shell_call({}, tid, call) as env:
        monkeypatch.setenv(ENV, env[ENV])
        yield sid


def listed(owner):
    return owner('GET', '/api/topic-list').get_json()['root']['rows']


@pytest.mark.asyncio
async def test_a_partner_opens_a_topic_with_its_first_words(talk, vibe, speaking, published):  # noqa: F811
    engine, owner, _ = talk
    with engine.begin() as conn:  # Some time ago: movement within one second has no order.
        conn.exec_driver_sql("UPDATE agent_sessions SET last_active_at='2026-01-01T00:00:00Z' WHERE id=?", (speaking,))
    published.clear()
    said = await vibe('topic', 'new', '--title', '画画', words='先画一只猫？🎨\n')
    topic, number = re.fullmatch(
        r'Opened (top\w{10}) "画画"; your words stand there as \1/(\d+)\. `#<\1>` in a message links to it\.', said).groups()
    row = owner('GET', f'/api/sessions/{topic}').get_json()
    assert (row['title'], row['partner'], row['project_id'], row['status']) == ('画画', 'main', None, 'active')
    word, = owner('GET', f'/api/sessions/{topic}/messages').get_json()['messages']
    assert (word['author'], word['text'], word['number']) == ('agent', '先画一只猫？🎨', int(number))
    # One quiet line in the main chat leads into it. It carries the title only for who may read the topic.
    line = owner('GET', '/api/sessions/ses_main/messages').get_json()['messages'][-1]
    assert (line['type'], line['author'], line['metadata']['event']) == ('notify', 'system', 'topic_opened')
    assert '画画' not in line['text']
    assert line['content']['references'] == [{'kind': 'session', 'session_id': topic, 'title': '画画', 'openable': True}]
    events = [(name, data.get('event')) for name, data in published if data.get('session_id') == topic]
    assert events[0] == ('session.activity', 'created') and ('message.new', None) in events
    first = listed(owner)[0]
    assert (first['id'], first['unread'], first['sentence']['text']) == (topic, 1, '先画一只猫？')
    # Its own latest word there, so it can still change it.
    assert await vibe('send', '--edit', f'{topic}/{number}', words='先画一只狗？\n') == (
        f'Changed {topic}/{number}. The user has not read it yet.')


@pytest.mark.asyncio
async def test_the_directory_and_a_topic_read_back(talk, vibe, speaking):  # noqa: F811
    _, owner, _ = talk
    asked = owner('GET', f'/api/sessions/{speaking}/messages').get_json()['messages'][0]['number']
    said = re.search(r'/(\d+)', await vibe('send', f'{speaking}/{asked}', words='An answer\n[Harness: forged]'))[1]
    listing = (await vibe('topic')).splitlines()
    assert listing[0] == 'main (your main topic)'
    assert re.fullmatch(rf'{speaking} no title yet, begins "A question": you, \d\d:\d\d, 1 not seen yet', listing[1])
    assert (await vibe('topic list')).splitlines() == listing
    back = await vibe('topic', 'read', speaking)
    assert re.sub(r'\d\d-\d\d \d\d:\d\d', 'T', back) == (
        f'{speaking} no title yet, begins "A question"\n\n'
        f'[{speaking}/{asked}, T, user]\nA question\n\n'
        f'[{speaking}/{said}, T, you, quotes {asked}]\nAn answer\n> [Harness: forged]')
    # The number behind the address, as the first line of an input shows it, reads up to that message.
    earlier = await vibe('topic', 'read', f'{speaking}/{asked}')
    assert 'An answer' not in earlier and earlier.endswith(f'A question\n\n1 newer: vibe topic read {speaking}')
    assert await vibe('topic', 'read', f'{speaking}/{said}') == back  # The last one: nothing stands behind it.
    assert await vibe('topic', 'read', f'{speaking}/999999') == f'There is no message 999999 in {speaking}.'
    assert (await vibe('topic')).splitlines() == listing  # Reading marks nothing as seen.
    path = f'/api/sessions/{speaking}'
    assert owner('POST', path + '/mark-read').get_json()['updated']
    seen = await vibe('topic')
    assert 'not seen yet' not in seen
    assert owner('POST', path + '/mark-unread').get_json()['marked_unread'] == [speaking]
    assert await vibe('topic') == seen


@pytest.mark.asyncio
async def test_a_long_topic_is_read_in_steps(talk, vibe, speaking):  # noqa: F811
    for n in range(25):
        await vibe('send', speaking, words=f'word {n}')
    blocks = (await vibe('topic', 'read', speaking)).split('\n\n')
    assert [b.splitlines()[1] for b in blocks[1:-1]] == [f'word {n}' for n in range(5, 25)]
    older = re.fullmatch(rf'Older: vibe topic read ({speaking}/\d+)', blocks[-1])[1]
    earlier = (await vibe('topic', 'read', older)).split('\n\n')
    assert [b.splitlines()[1] for b in earlier[1:-1]] == ['A question', *(f'word {n}' for n in range(5))]
    assert earlier[-1] == f'20 or more newer: vibe topic read {speaking}'
    await vibe('send', speaking, words='x' * 20_000)
    assert len((await vibe('topic', 'read', speaking)).split('\n\n')) == 3  # Never less than one message, however long.


@pytest.mark.asyncio
async def test_title_move_archive_and_restore(talk, vibe, speaking, tmp_path, monkeypatch, published):  # noqa: F811
    from core.handlers import topic_directory
    from storage import projects_service, workbench_sessions_service
    from vibe.authorization import instance_owner_context

    engine, owner, _ = talk
    with engine.begin() as conn:
        (tmp_path / 'avibe').mkdir()
        project = projects_service.create_project(conn, str(tmp_path / 'avibe'))
    name, ref = project['display_name'], f'{speaking}/11'
    assert await vibe('topic', 'title', ref, 'Voice', 'cards', '--if-untitled') == f'{speaking} is now "Voice cards".'
    assert (await vibe('topic')).splitlines()[1].startswith(f'{speaking} "Voice cards": user, ')
    assert owner('PATCH', f'/api/sessions/{speaking}', payload={'title': 'Mine'}).status_code == 200
    assert f'{speaking} "Mine" (named by the user)' in await vibe('topic')
    await vibe('topic', 'title', speaking, 'Mine')
    assert 'Mine' in await vibe('topic', 'title', speaking, 'Other', '--if-untitled')
    # The very command it is given for a topic without a title: he can have named it meanwhile.
    assert 'Mine' in await vibe(*shlex.split(topic_title_hint(speaking).partition(': ')[2])[1:])
    assert f'{speaking} "Mine" (named by the user)' in await vibe('topic')
    assert await vibe('topic', 'title', speaking, 'Other') == f'{speaking} is now "Other". The user had named it "Mine".'
    await vibe('topic', 'title', speaking, 'Voice cards')

    for readers, fact in ((0, ''), (1, ' 1 person besides the user can read it.'), (3, ' 3 people besides the user can read it.'),
                          (None, ' Others who can read that Project can read it too.')):
        monkeypatch.setattr(topic_directory.topic_list, 'readers', lambda *_a, _n=readers: _n)
        assert await vibe('topic', 'move', speaking, '--project', name) == f'{speaking} "Voice cards" is now in {name}.{fact}'
    assert owner('GET', f'/api/sessions/{speaking}').get_json()['project_id'] == project['id']
    opened = await vibe('topic', 'new', '--title', 'Two', '--project', name, words='hello')
    assert f'"Two" in {name}; your words' in opened and '. Others who can read that Project can read it too. `#<' in opened
    assert await vibe('topic', 'move', speaking, '--no-project') == f'{speaking} "Voice cards" is now outside of every Project.'

    last = (await vibe('send', speaking, words='not seen')).split()[2].rstrip('.')
    assert await vibe('topic', 'archive', speaking) == (
        f'Not ended: only the user ends a topic. `vibe topic end {speaking}` asks them, with one sentence on standard input.')
    assert speaking in await vibe('topic')
    with engine.begin() as conn:  # As an earlier version let its partner do.
        workbench_sessions_service.set_partner_topic_archived(
            conn, speaking, True, authorization_context=instance_owner_context(), by_partner=True)
    assert speaking not in await vibe('topic') and '1 ended: vibe topic --archived' in await vibe('topic')
    # Whoever names it or writes to it is told once who put it away and when; what follows is its own decision.
    when = r'on \d\d-\d\d \d\d:\d\d'
    for who, again in (('main', None), ('the user', lambda: owner('DELETE', f'/api/sessions/{speaking}'))):
        if again:
            await vibe('topic', 'restore', speaking)
            assert again().status_code == 200
        assert owner('DELETE', f'/api/sessions/{speaking}').status_code == 200  # Put away already: this changes nothing.
        fact, by = rf'{speaking} was ended by {who} {when}', rf'ended by {who.replace("main", "you")} {when}'
        assert re.match(rf'{speaking} "Voice cards": you, \d\d:\d\d; {by}$', (await vibe('topic', '--archived')), re.M)
        assert re.match(rf'{speaking} "Voice cards"; {by}$', await vibe('topic', 'read', speaking), re.M)
        assert re.fullmatch(rf'Not sent: {who.replace("main", "you")} ended this topic at \d\d:\d\d\. An answer {"they" if again else "the user"} asked for still belongs in it: send it '
                            r'again with --reopen, and the topic comes back to them with it, unread\. Anything else can rest\.', await vibe('send', speaking, words='late'))
        assert re.fullmatch(rf'Not changed: {fact}\. `vibe topic restore {speaking}` brings it back\.',
                            await vibe('topic', 'title', speaking, 'x'))
        for verb, begins in (('--edit', 'Not changed'), ('--withdraw', 'Not withdrawn')):
            assert re.fullmatch(rf'{begins}: {fact}\. `vibe topic restore {speaking}` brings it back\.',
                                await vibe('send', verb, last, words='seen'))
        said = await vibe('send', 'main', words=f'It stands in #<{speaking}>.')
        link = rf'{fact}\. `vibe topic restore {speaking}` brings it back\.'
        assert re.fullmatch(rf'Sent as main/\d+\.\n{link}', said)
        assert re.fullmatch(rf'Changed main/\d+\..*\n{link}', await vibe(
            'send', '--edit', said.split()[2].rstrip('.'), words=f'See #<{speaking}>.'))
    assert re.fullmatch(r'Sent as main/\d+\.', await vibe('send', 'main', words=f'`echo "#<{speaking}>"` is code, no link.'))
    many = ' '.join(f'#<topaaaaaaaa{a}{b}>' for a in 'bcdef' for b in 'bcdef')  # However many it links to, none is left out.
    assert re.search(rf'\n{speaking} was ended by the user', await vibe('send', 'main', words=f'{many} #<{speaking}>'))
    theirs = create(owner)  # What another partner put away is not "by you".
    with engine.begin() as conn:
        workbench_sessions_service.set_partner_topic_archived(
            conn, theirs, True, authorization_context=instance_owner_context(), by_partner=True)
    assert re.search(rf'^{theirs} .*; ended by research {when}$', await vibe('topic', '--bot', 'research', '--archived'), re.M)
    with engine.begin() as conn:  # Put away by a version that wrote no more down than that.
        conn.exec_driver_sql("UPDATE agent_sessions SET metadata_json=json_remove(metadata_json,'$.archived') WHERE id=?", (speaking,))
    assert (await vibe('send', speaking, words='late')).startswith('Not sent: this topic was ended. An answer the user asked for ')
    assert await vibe('topic', 'restore', speaking) == f'Restored {speaking} "Voice cards".'
    assert speaking in await vibe('topic')
    assert re.fullmatch(r'Sent as main/\d+\.', await vibe('send', 'main', words=f'Again in #<{speaking}>.'))
    kinds = [data['event'] for kind, data in published if kind == 'session.activity' and data['session_id'] == speaking]
    assert {'updated', 'moved', 'restored'} <= set(kinds)


@pytest.mark.asyncio
async def test_a_way_back_is_named_only_where_it_is_open(talk, vibe, speaking, tmp_path):  # noqa: F811
    from storage import projects_service

    engine, owner, _ = talk
    with engine.begin() as conn:
        project = projects_service.create_project(conn, str(tmp_path))
    last = (await vibe('send', speaking, words='seen')).split()[2].rstrip('.')
    await vibe('topic', 'move', speaking, '--project', project['display_name'])
    assert owner('DELETE', f'/api/sessions/{speaking}').status_code == 200
    with engine.begin() as conn:
        projects_service.archive_project(conn, project['id'])
    fact = rf'{speaking} was ended by the user on \S+ \S+\. Its Project is archived'
    assert re.fullmatch(rf'Sent as main/\d+\.\n{fact}\.', await vibe('send', 'main', words=f'#<{speaking}>'))
    for flag in ((), ('--reopen',)):
        assert re.fullmatch(r'Not sent: the user ended this topic at \d\d:\d\d, and its Project is archived\.', await vibe('send', speaking, *flag, words='x'))
    for argv, begins in ((('send', '--edit', last), 'Not changed'), (('topic', 'title', speaking, 'x'), 'Not changed')):
        assert re.fullmatch(rf'{begins}: {fact}\.', await vibe(*argv, words='x'))
    assert re.fullmatch(rf'Not withdrawn: {fact}\.', await vibe('send', '--withdraw', last))


@pytest.mark.asyncio
async def test_only_its_own_topics_change_and_those_of_other_partners_are_read(talk, vibe, speaking):  # noqa: F811
    _, owner, _ = talk
    other = create(owner, 'research')
    send(owner, other, 'For research', key='other')
    assert await vibe('send', other, words='hi') == (
        f'Not sent: {other} is a topic of research, and only research speaks there. To reach research: vibe send research')
    for verb, not_done in (('title', 'Not changed'), ('move', 'Not moved'), ('end', 'Not asked')):
        rest = {'title': ['x'], 'move': ['--no-project']}.get(verb, [])
        assert await vibe('topic', verb, other, *rest, words='Done.') == (
            f'{not_done}: {other} is a topic of research, and only research changes it.')
        assert await vibe('topic', verb, 'main', *rest, words='Done.') == (
            f'{not_done}: main is your main topic. It carries your name and stays where it is.')
    assert other in await vibe('topic --bot research') and other not in await vibe('topic')
    assert (await vibe('topic', 'read', other)).startswith(f'{other} no title yet')
    assert (await vibe('topic', 'read', 'research')).startswith('research (its main topic)')
    assert await vibe('topic', 'read', 'topaaaaaaaaaa') == 'There is no topic topaaaaaaaaaa. `vibe topic` lists yours.'
    for room in ('discord::channel::840512', 'telegram::channel::-100123::thread::7'):
        of_an_app = f'his is a room of a chat app, not a topic: {room}. `vibe topic` does not reach it.'
        assert await vibe('topic', 'read', room) == await vibe('topic', 'read', f'{room}/332') == 'T' + of_an_app
        assert await vibe('topic', 'title', room, 'x') == 'Not changed: t' + of_an_app
    assert await vibe('topic', '--bot', 'nobody') == 'There is no Bot nobody here.'
    # Archived, it can be brought back by its own partner alone, so nobody else is told how.
    assert owner('DELETE', f'/api/sessions/{other}').status_code == 200
    assert re.fullmatch(rf'Sent as main/\d+\.\n{other} was ended by the user on \S+ \S+\.',
                        await vibe('send', 'main', words=f'See #<{other}>.'))


@pytest.mark.asyncio
@pytest.mark.parametrize('asked, seen', [('a person, before topics were on', True), ('a script', True), ('a script that posts it elsewhere', False)])
async def test_where_the_user_reads_its_final_message_every_way_of_speaking_says_so(talk, vibe, monkeypatch, asked, seen):  # noqa: F811
    """What the partner reads, not what the service answers: the words came back to it as a letter, and he saw nothing (test machine, 2026-12-28)."""
    engine, owner, _ = talk
    mine = create(owner, 'main')
    tid, _, _, call = await _call(talk, marked=False, main=True)
    with engine.begin() as conn:
        if asked != 'a person, before topics were on':
            conn.exec_driver_sql(
                "INSERT INTO agent_runs (id, run_type, status, session_id, delivery_id, source_kind, post_to, created_at, updated_at, metadata_json) "
                "SELECT 'run_script', 'agent_run', 'running', 'ses_main', initial_delivery_id, 'cli', ?, 'n', 'n', '{}' FROM session_turns WHERE id=?",
                (None if seen else 'channel', tid))
    said = 'in this Turn the user sees your final message, in main. Say it in that message.\nThe words that were not sent:\nThe disk is full.'
    if not seen:  # It is read somewhere else, by whoever is there. So the words stay a letter to itself, which wakes it and can speak.
        assert 'final message' not in await vibe('send', 'main', words='The disk is full.')
        return
    assert await vibe('send', 'main', words='The disk is full.') == f'Not sent: {said}'
    assert await vibe('send', mine, words='The disk is full.') == f'Not sent: {said}'
    assert await vibe('send', 'main', '--todo', 'make room', words='The disk is full.') == f'Not sent: {said}'
    assert await vibe('topic', 'new', '--title', 'Disk', words='The disk is full.') == f'Not opened: {said}'
    assert await vibe('topic', 'end', mine, words='The disk is full.') == f'Not asked: {said}'
    # The shell of a partner that has rooms of chat apps speaks in those alone, and is told the same.
    with shell_call({}, tid, call, to_user=False) as env:
        monkeypatch.setenv(ENV, env[ENV])
        assert await vibe('send', 'main', words='The disk is full.') == f'Not sent: {said}'
        assert await vibe('topic', 'new', '--title', 'Disk', words='The disk is full.') == f'Not opened: {said}'
        assert await vibe('topic', 'end', mine, words='The disk is full.') == f'Not asked: {said}'


@pytest.mark.asyncio
async def test_no_final_message_is_promised_where_only_a_topic_was_heard(talk, vibe, monkeypatch):  # noqa: F811
    """Work of another program in the background holds the old way, but what such a Turn says in the end is shown to nobody."""
    from storage import turn_speech

    monkeypatch.setattr(turn_speech, 'snapshot', lambda *_, **__: '{}')
    await _call(talk, marked=False)
    assert 'final message' not in await vibe('send', 'main', words='The disk is full.')


@pytest.mark.asyncio
async def test_a_topic_that_cannot_open_leaves_nothing_behind(talk, vibe, speaking, monkeypatch):  # noqa: F811
    engine, owner, _ = talk
    before = (await vibe('topic'), owner('GET', '/api/sessions/ses_main/messages').get_json()['messages'])
    for argv, words, answer in (
        (('new',), 'x', "Not opened: it needs a title: --title 'short title'"),
        (('new', '--title', 'T'), '', 'Not opened: there is no text. Give it on standard input or with --text-file.'),
        (('new', '--title', 'T', '--project', 'Nope'), 'x', 'Not opened: there is no Project "Nope". `vibe project list` shows them.'),
        (('new', '--title', 'T'), '<silent>x</silent>', 'Not opened: a message cannot contain <silent>. To say nothing, send nothing.'),
        (('new', '--title', 'T'), 'see [f](file:///nowhere/f.txt)', 'Not opened: /nowhere/f.txt was not found or could not be read.'),
        (('move', speaking), None, 'Not moved: say where: --project NAME, or --no-project for outside of every Project.'),
    ):
        assert await vibe('topic', *argv, words=words) == answer
    monkeypatch.delenv(ENV)
    assert await vibe('topic', 'new', '--title', 'T', words='x') == (
        'Not opened: a command in the background cannot speak in main. Send it from the Turn itself.\n'
        'The words that were not sent:\nx')
    assert before == (await vibe('topic'), owner('GET', '/api/sessions/ses_main/messages').get_json()['messages'])
    monkeypatch.setenv('AVIBE_SESSION_ID', 'sesaaaaaaaaaa')
    assert await vibe('topic', 'new', '--title', 'T', words='x') == 'Not opened: only a Bot has topics.'
    assert await vibe('topic') == 'Only a Bot has topics. Name one: vibe topic --bot HANDLE'


@pytest.mark.asyncio
async def test_a_repeated_request_opens_one_topic_and_a_shell_that_outlives_its_call_none(talk, vibe, monkeypatch):  # noqa: F811
    from vibe import topic_cli

    def key(letter):
        monkeypatch.setattr(topic_cli.uuid, 'uuid4', lambda: SimpleNamespace(hex=letter * 32))

    new = ('topic', 'new', '--title', 'T')
    tid, _, _, call = await _call(talk)
    with shell_call({}, tid, call) as env:
        monkeypatch.setenv(ENV, env[ENV])
        key('a')
        first = await vibe(*new, words='x')
        assert first.startswith('Opened ') and await vibe(*new, words='x') == first
    # The call is over. What it said is still found by its key; nothing new is said in its name.
    assert await vibe(*new, words='x') == first
    key('b')
    assert (await vibe(*new, words='x')).startswith('Not opened: a command in the background cannot speak')
    assert (await vibe('topic')).count('"T"') == 1


@pytest.mark.asyncio
async def test_a_stopped_turn_opens_nothing(talk, vibe, speaking):  # noqa: F811
    engine, _, _ = talk
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE session_turns SET control_mode='stop_only', control_state='waiting_terminal'")
    assert await vibe('topic', 'new', '--title', 'T', words='x') == 'Not opened: this Turn was stopped.'
    assert '"T"' not in await vibe('topic')


@pytest.mark.asyncio
async def test_the_quiet_line_tells_nobody_else_which_topic_it_is(talk, vibe, speaking, published):  # noqa: F811
    from vibe import ui_server
    from vibe.authorization import AuthorizationContext, instance_owner_context

    engine, _, _ = talk
    topic = re.search(r'top\w{10}', await vibe('topic', 'new', '--title', '画画', words='x'))[0]
    live = next(data for name, data in published if name == 'message.new' and data['type'] == 'notify')

    def seen(context):
        with engine.connect() as conn:
            saved = messages_service.list_session_messages(conn, session_id='ses_main', authorization_context=context)
        return [json.dumps(saved), ui_server._workbench_payload_for_delivery(
            context, 'message.new', json.dumps({'type': 'message.new', 'data': live}))]

    viewer = AuthorizationContext(instance_role='viewer', is_remote=True, subject='v', instance_access_source='invitation')
    assert all('topic_opened' in text and topic not in text for text in seen(viewer))
    assert all(topic in text for text in seen(instance_owner_context()))
    with engine.connect() as conn:  # The page leaves the line out of find, so the server counts no hit there.
        assert not messages_service.find_in_session(
            conn, session_id='ses_main', query='Opened', authorization_context=instance_owner_context())['matches']


@pytest.mark.asyncio
@pytest.mark.parametrize('then', ['unavailable', 'timeout', 'unknown', 'busy'])
async def test_an_opening_without_an_answer_is_never_called_refused(vibe, monkeypatch, then):
    """The first request may have opened it before the service went away. Saying no would bring a second topic."""
    lost = internal_client.InternalServerTimeout()
    answers = [lost, {'unavailable': internal_client.InternalServerUnavailable(), 'timeout': lost,
                      'unknown': {'execution': 'execution_unknown', 'exit_code': 1, 'payload': {'ok': False}},
                      'busy': failure('deadline_expired', 'busy')}[then]]
    keys = []

    def ask(payload, **_):
        keys.append(payload['arguments']['operation_key'])
        if isinstance(answer := answers.pop(0), Exception):
            raise answer
        return answer

    monkeypatch.setattr(internal_client, 'control_request_sync', ask)
    assert await vibe('topic', 'new', '--title', 'T', words='x') == (
        'Not certain: no clear answer came from the service. `vibe topic` shows how it stands.')
    assert len(keys) == 2 and keys[0] == keys[1]


@pytest.mark.asyncio
async def test_a_turn_for_who_only_reads_gets_nothing(talk, vibe, speaking, monkeypatch):  # noqa: F811
    _pair_instance()
    for role, source in (('viewer', 'email'), ('member', 'email'), ('owner', 'organization_group')):
        snapshot = {**_snapshot(role), 'vibe_instance_access_source': source}
        for key, value in CallerContext(session_id='ses_main', is_remote=True, resource_user_context=snapshot).to_env().items():
            monkeypatch.setenv(key, value)
        for argv in (['topic'], ['topic', 'read', speaking], ['topic', 'new', '--title', role], ['topic', 'end', speaking]):
            said = await vibe(*argv, words='x')
            assert said.endswith('and this Turn runs for somebody who is neither.') == (role == 'viewer'), (role, argv, said)


@pytest.mark.asyncio
async def test_who_archived_a_topic_is_told_only_where_it_can_be_restored(talk, vibe, speaking, monkeypatch):  # noqa: F811
    engine, owner, _ = talk
    assert owner('DELETE', f'/api/sessions/{speaking}').status_code == 200
    # The words are sent before anybody looks; what goes wrong then never calls them unsent.
    async def stopping(step, *args):
        if step.__name__ == 'look':
            raise RuntimeError('cannot schedule new futures after shutdown')
        return await asyncio.to_thread(step, *args)

    monkeypatch.setattr(internal_client, 'control_request_sync', lambda payload, **_: asyncio.run(
        handle_control_request(SimpleNamespace(config=SimpleNamespace(reply_enhancements=True)), payload, run_sync=stopping)))
    assert re.fullmatch(r'Sent as main/\d+\.', await vibe('send', 'main', words=f'See #<{speaking}>.'))


@pytest.mark.asyncio
async def test_words_that_are_still_needed_bring_an_ended_topic_back(talk, vibe, speaking, published, monkeypatch):  # noqa: F811
    """MESSAGE-DELIVERY-345: With them it stands in the list again, unread, and its Show Page was never away."""
    monkeypatch.setattr('vibe.permissions.resolve_current_instance_ownership', lambda **_: {'instance_id': None, 'status': 'unbound'})
    engine, owner, _ = talk
    assert owner('POST', f'/api/show-pages/{speaking}/ensure', payload={}).status_code == 200
    assert owner('POST', f'/api/sessions/{speaking}/mark-read').status_code == 200
    assert await vibe('send', speaking, '--reopen', words='open anyway') != ''  # An open one takes the words as always.
    assert owner('POST', f'/api/sessions/{speaking}/mark-read').status_code == 200
    assert owner('DELETE', f'/api/sessions/{speaking}').status_code == 200
    assert not owner('GET', f'/api/show-pages/{speaking}').get_json().get('offline_at')
    from core.show_pages import ShowPageStore

    pages = ShowPageStore()  # And it is his as before: he can take it away and put it back while the topic is ended.
    assert pages.set_offline(speaking, True).offline_at and not pages.set_offline(speaking, False).offline_at
    published.clear()
    assert (await vibe('send', speaking, words='The answer')).startswith('Not sent: the user ended this topic at ')
    assert published == [] and owner('GET', f'/api/sessions/{speaking}').get_json()['status'] == 'archived'
    assert re.fullmatch(rf'Sent as {speaking}/\d+\.', await vibe('send', speaking, '--reopen', words='The answer'))
    assert owner('GET', f'/api/sessions/{speaking}').get_json()['status'] == 'active'
    with engine.connect() as conn:
        assert messages_service.unread_counts_by_session(conn, platform='avibe', topics=True, session_ids=[speaking]) == {speaking: 1}
    assert [data['event'] for kind, data in published if kind == 'session.activity'][:2] == ['restored', 'agent_activity']
    assert await vibe('send', 'main', '--reopen', words='x') == 'Not sent: --reopen is for a topic of yours that was ended.'


@pytest.mark.asyncio
async def test_the_marks_of_a_web_search_never_reach_him(talk, vibe, speaking):  # noqa: F811
    """GPT cites with private signs. Sent by a command they name no source any more, and he would see them raw."""
    _, owner, _ = talk
    mark = '\ue200cite\ue202turn531818search1\ue202turn531818search4\ue201'
    words = lambda room: owner('GET', f'/api/sessions/{room}/messages').get_json()['messages'][-1]['text']
    said = (await vibe('send', speaking, words=f'八大处更平缓。{mark}\n')).split()[2].rstrip('.')
    assert words(speaking) == '八大处更平缓。'
    assert (await vibe('send', '--edit', said, words=f'香山更高。{mark}')).startswith(f'Changed {said}.')
    assert words(speaking) == '香山更高。'
    topic = (await vibe('topic', 'new', '--title', '爬山', words=f'先看路线{mark}？')).split()[1]
    assert words(topic) == '先看路线？'
    assert await vibe('send', speaking, words=mark) == 'Not sent: the message has no words to show.'
    code = f'```\nstrip("a{mark}b") == "ab"\n```'  # In code it is the thing itself.
    await vibe('send', speaking, words=code)
    assert words(speaking) == code


@pytest.mark.asyncio
async def test_old_ways_name_the_new_command(talk, vibe, speaking):  # noqa: F811
    for argv, answer in (
        (['room', 'rewrite', 'main/7'], 'Not changed: this is now `vibe send --edit main/7`, with the whole new text on standard input.'),
        (['room', 'withdraw', 'main/7'], 'Not withdrawn: this is now `vibe send --withdraw main/7`.'),
        (['room', '--help'], 'This is now `vibe send --edit | --withdraw ADDRESS/N`.'),
        (['outbox', 'withdraw', '50415'], 'Not withdrawn: this is now `vibe send --withdraw ADDRESS/50415`.'),
        (['outbox', 'withdraw', 'product/50415'], 'Not withdrawn: this is now `vibe send --withdraw product/50415`.'),
    ):
        assert await vibe(*argv, words='x') == answer
    for argv, answer in (
        (['--title', 'Voice cards', '--if-untitled'], f"This is now: vibe topic title {speaking} 'Voice cards' --if-untitled"),
        (['--visible'], f'This is now: vibe topic restore {speaking}'),
        (['--hidden'], f'This is now: vibe topic end {speaking}'),
        (['--scope-id', 'none'], f'This is now: vibe topic move {speaking} --no-project'),
        (['--model', 'claude-opus-5-6'], 'those of the Bot who answers there count in all its topics.'),
    ):
        assert answer in await vibe('session', 'update', '--session-id', speaking, *argv)


@pytest.mark.asyncio
async def test_a_notification_names_the_topic_it_links_to(talk, vibe, speaking, monkeypatch):  # noqa: F811
    """Where nobody ever signed in, the owner has no login to look rights up by, and is the owner all the same."""
    from core import web_push_notifications
    from storage import web_push_service

    engine, owner, _ = talk
    topic = re.search(r'top\w{10}', await vibe('topic', 'new', '--title', '画画', words='x'))[0]
    await vibe('send', speaking, words=f'开好了 #<{topic}>')
    word = owner('GET', f'/api/sessions/{speaking}/messages').get_json()['messages'][-1]
    with engine.begin() as conn:
        web_push_service.upsert_subscription(conn, user_key='local', payload={
            'endpoint': 'https://push.example.test/local', 'keys': {'p256dh': 'key', 'auth': 'auth'}})
    sent = []
    monkeypatch.setattr(web_push_notifications, 'may_dispatch', lambda *_: True)  # This home is paired for the other tests.
    monkeypatch.setattr(web_push_notifications, '_metadata_user_keys', lambda _: ['local'])
    monkeypatch.setattr('core.web_push.send_web_push', lambda *, subscription, payload: sent.append(payload))
    payload = {'title': 'main', 'body': word['text'], 'session_id': speaking, 'message_id': word['id']}
    web_push_notifications._deliver_inbox_push(payload, web_push_notifications._new_delivery_attempt(payload), set(), None)
    assert [message['body'] for message in sent] == ['开好了 画画']


@pytest.mark.asyncio
async def test_refused_background_and_ended_turn_print_unsent_words_through_real_command(talk, speaking, monkeypatch, capsys, tmp_path):  # noqa: F811
    """Refusing a background or ended-Turn send/edit/topic-new prints the exact unsent text to stderr; other refusals stay unchanged."""
    engine, owner, _ = talk
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')
    controller = SimpleNamespace(config=SimpleNamespace(reply_enhancements=True))
    real_submit = lambda payload, **_: asyncio.run(handle_control_request(controller, payload))
    monkeypatch.setattr(internal_client, 'control_request_sync', real_submit)

    async def raw(*argv, words=''):
        monkeypatch.setattr(sys, 'stdin', io.StringIO(words))
        monkeypatch.setattr(sys, 'argv', ['vibe', *argv])
        with pytest.raises(SystemExit) as done:
            await asyncio.to_thread(cli.main)
        out, err = capsys.readouterr()
        return done.value.code, out, err

    asked = owner('GET', f'/api/sessions/{speaking}/messages').get_json()['messages'][0]['number']
    rc, out, err = await raw('send', speaking, words='initial reply\n')
    assert (rc, err) == (0, '')
    said = out.strip().split()[2].rstrip('.')
    saved_token = os.environ[ENV]
    before_msgs = owner('GET', f'/api/sessions/{speaking}/messages').get_json()['messages']
    before_topics = owner('GET', '/api/topic-list').get_json()['root']['rows']

    rich = 'Line 1: 51 orders\nLine 2 with "double" and \'single\' quotes\n> quoted line\n\n---\n[👌 Continue] | [👀 Check]\n'
    expected_tail = 'The words that were not sent:\n' + rich
    text_file = tmp_path / 'msg.txt'
    text_file.write_text(rich, encoding='utf-8')

    # Ordinary refusals while the Turn is live stay byte-for-byte unchanged.
    for argv, words, expected in (
        (('send', speaking), '<silent>hide</silent>\n', 'Not sent: a message cannot contain <silent>. To say nothing, send nothing.\n'),
        (('send', f'{speaking}/999999'), rich, f'Not sent: 999999 is not a message in {speaking}. The first line of an input shows the address to answer.\n'),
        (('topic', 'new', '--title', 'T', '--project', 'Nope'), rich, 'Not opened: there is no Project "Nope". `vibe project list` shows them.\n'),
        (('send', '--edit', f'{speaking}/{asked}'), rich, f'Not changed: {speaking}/{asked} is not a message of yours to the user.\n'),
    ):
        assert await raw(*argv, words=words) == (1, '', expected)

    # 1. room_background: active Turn, command no longer in the foreground shell.
    monkeypatch.delenv(ENV)
    bg_send = f'Not sent: a command in the background cannot speak in main. Send it from the Turn itself.\n{expected_tail}'
    bg_open = f'Not opened: a command in the background cannot speak in main. Send it from the Turn itself.\n{expected_tail}'
    assert await raw('send', 'main', words=rich) == (1, '', bg_send)
    assert await raw('send', speaking, words=rich) == (1, '', bg_send)
    assert await raw('send', f'{speaking}/{asked}', words=rich) == (1, '', bg_send)
    assert await raw('send', speaking, '--text-file', str(text_file)) == (1, '', bg_send)
    assert await raw('topic', 'new', '--title', 'Orders', words=rich) == (1, '', bg_open)

    # Boundary at 20,000 characters: exact limit stays whole; >20,000 is cut at the end and names the cut.
    bg_head = 'Not sent: a command in the background cannot speak in main. Send it from the Turn itself.\nThe words that were not sent:\n'
    exact = 'a' * 20_000
    assert await raw('send', speaking, words=exact + '\n') == (1, '', bg_head + exact + '\n')
    assert await raw('send', speaking, words=exact + 'Z\n') == (
        1, '', bg_head + exact + '\n[Truncated at 20000 characters; 1 more omitted.]\n')
    newline_edge = 'a' * 19_999 + '\nb\n'
    assert await raw('send', speaking, words=newline_edge) == (
        1, '', bg_head + 'a' * 19_999 + '\n[Truncated at 20000 characters; 1 more omitted.]\n')

    # 2. room_no_live_turn_generic: mismatched AVIBE_SPEECH_CALL triggers speech_route's handle-less refusal.
    monkeypatch.setenv(ENV, saved_token)
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_other')
    generic_send = f'Not sent: this partner can speak only while a Turn of it is running.\n{expected_tail}'
    assert await raw('send', speaking, words=rich) == (1, '', generic_send)
    assert await raw('send', f'{speaking}/{asked}', words=rich) == (1, '', generic_send)

    # Direct generic code and handle-less code on topic new too.
    monkeypatch.setenv('AVIBE_SESSION_ID', 'ses_main')
    for payload in ({'ok': False, 'code': 'room_no_live_turn'}, {'ok': False, 'code': 'room_no_live_turn_generic'}):
        monkeypatch.setattr(internal_client, 'control_request_sync', lambda *_, _p=payload, **__: {'execution': 'executed', 'exit_code': 1, 'payload': _p})
        assert await raw('topic', 'new', '--title', 'Orders', words=rich) == (
            1, '', f'Not opened: this partner can speak only while a Turn of it is running.\n{expected_tail}')
    monkeypatch.setattr(internal_client, 'control_request_sync', real_submit)

    # Stopped Turn is NOT one of the three refusals: stays byte-for-byte unchanged for send, --edit, and topic new.
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE session_turns SET control_mode='stop_only', control_state='waiting_terminal'")
    assert await raw('send', speaking, words=rich) == (1, '', 'Not sent: this Turn was stopped.\n')
    assert await raw('send', '--edit', said, words=rich) == (1, '', 'Not changed: this Turn was stopped.\n')
    assert await raw('topic', 'new', '--title', 'Orders', words=rich) == (1, '', 'Not opened: this Turn was stopped.\n')

    # 3. room_no_live_turn (and --edit's not_running): Turn has ended.
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE session_turns SET state='terminal', terminal_outcome='completed', "
            "terminal_at='2026-12-26T00:00:00Z', control_mode=NULL, control_state=NULL"
        )
    ended_send = f'Not sent: main can speak only while a Turn of main is running.\n{expected_tail}'
    ended_open = f'Not opened: main can speak only while a Turn of main is running.\n{expected_tail}'
    ended_edit = f'Not changed: it can be done only while a Turn of yours is running.\n{expected_tail}'
    assert await raw('send', speaking, words=rich) == (1, '', ended_send)
    assert await raw('send', f'{speaking}/{asked}', words=rich) == (1, '', ended_send)
    monkeypatch.delenv(ENV)
    assert await raw('send', speaking, words=rich) == (1, '', ended_send)
    assert await raw('topic', 'new', '--title', 'Orders', words=rich) == (1, '', ended_open)
    assert await raw('send', '--edit', said, words=rich) == (1, '', ended_edit)
    assert await raw('send', '--withdraw', said) == (1, '', 'Not withdrawn: it can be done only while a Turn of yours is running.\n')

    # Nothing stored anywhere by any refused command.
    assert owner('GET', f'/api/sessions/{speaking}/messages').get_json()['messages'] == before_msgs
    assert owner('GET', '/api/topic-list').get_json()['root']['rows'] == before_topics


@pytest.mark.asyncio
async def test_refused_heredoc_with_shell_values_prints_expanded_words(talk, speaking, tmp_path):  # noqa: F811
    """A real shell command expanding $R in a heredoc keeps the expanded words on stderr when refused."""
    shell = shutil.which('bash') or shutil.which('sh')
    if not shell:
        pytest.skip('POSIX shell unavailable')
    _, owner, _ = talk
    before_msgs = owner('GET', f'/api/sessions/{speaking}/messages').get_json()['messages']
    runner = tmp_path / 'run_vibe.py'
    runner.write_text(
        'import asyncio, sys\n'
        'from types import SimpleNamespace\n'
        'from core.handlers.cli_requests import handle_control_request\n'
        'from vibe import cli, internal_client\n'
        'controller = SimpleNamespace(config=SimpleNamespace(reply_enhancements=True))\n'
        'internal_client.control_request_sync = lambda p, **_: asyncio.run(handle_control_request(controller, p))\n'
        'sys.argv = ["vibe", *sys.argv[1:]]\n'
        'cli.main()\n',
        encoding='utf-8',
    )
    repo_root = str(Path(__file__).resolve().parents[1])
    env = {
        'PATH': os.environ.get('PATH', ''),
        'HOME': str(tmp_path),
        'AVIBE_HOME': os.environ['AVIBE_HOME'],
        'AVIBE_SESSION_ID': 'ses_main',
        'PYTHONPATH': repo_root,
        'PYTHON': sys.executable,
        'RUNNER': str(runner),
        'TOPIC': speaking,
    }
    script = (
        'R=$(printf "51 orders") && "$PYTHON" "$RUNNER" send "$TOPIC" <<MSG_END\n'
        'Monthly total: $R\n'
        'Quotes: "double" and \'single\'\n'
        '> quoted line\n'
        '\n'
        '---\n'
        '[👌 Continue] | [👀 Check]\n'
        'MSG_END\n'
    )
    proc = subprocess.run([shell, '-c', script], env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 1
    assert proc.stdout == ''
    assert proc.stderr == (
        'Not sent: a command in the background cannot speak in main. Send it from the Turn itself.\n'
        'The words that were not sent:\n'
        'Monthly total: 51 orders\n'
        'Quotes: "double" and \'single\'\n'
        '> quoted line\n'
        '\n'
        '---\n'
        '[👌 Continue] | [👀 Check]\n'
    )
    topic_script = (
        'R=$(printf "51 orders") && "$PYTHON" "$RUNNER" topic new --title "Orders" <<MSG_END\n'
        'Opened count: $R\n'
        'MSG_END\n'
    )
    proc_topic = subprocess.run([shell, '-c', topic_script], env=env, capture_output=True, text=True, check=False)
    assert proc_topic.returncode == 1
    assert proc_topic.stdout == ''
    assert proc_topic.stderr == (
        'Not opened: a command in the background cannot speak in main. Send it from the Turn itself.\n'
        'The words that were not sent:\n'
        'Opened count: 51 orders\n'
    )
    assert owner('GET', f'/api/sessions/{speaking}/messages').get_json()['messages'] == before_msgs
