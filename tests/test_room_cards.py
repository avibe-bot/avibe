"""A card stands in the room its partner named, else where the user spoke last. What it asks for stays the partner's own."""
import json
import re
from types import SimpleNamespace

import pytest

from storage import topic_list_setting, vault_service
from tests.test_partner_topic_talk import create, end, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from vibe import cli

PERSON = 'ses_main'


@pytest.fixture
def ask(monkeypatch):
    monkeypatch.setenv('AVIBE_SESSION_ID', PERSON)

    def run(name, *options):
        args = cli.build_parser().parse_args(['vault', 'request', name, *options])
        return cli.cmd_vault_request(args)
    return run


def cards(reader, room=None):
    found = reader('GET', '/api/vault/requests' + (f'?session={room}' if room else '')).get_json()['requests']
    return {row['secret_name']: row for row in found}


def test_a_request_is_shown_in_the_topic_its_partner_named(talk, ask, management_http, capsys):  # noqa: F811
    engine, owner, _ = talk
    here, other = create(owner, 'main'), create(owner, 'main')
    assert ask('HERE_KEY', '--topic', here) == 0 and ask('MAIN_KEY') == 0
    assert set(cards(owner, here)) == {'HERE_KEY'} and set(cards(owner, PERSON)) == {'MAIN_KEY'} and not cards(owner, other)
    row = cards(owner)['HERE_KEY']
    # Its place is the topic. The request itself, its outcome and its grant are the partner's.
    assert row['session']['id'] == here and row['requester']['session_id'] == PERSON
    single = vault_service.get_request
    with engine.begin() as conn:
        assert single(conn, row['id'])['session']['id'] == here
        assert vault_service.expire_session_requests(conn, here) == 0

    # Who manages the instance finds it where the Owner does.
    manager = management_http('member')
    assert set(cards(manager, here)) == {'HERE_KEY'} and set(cards(manager, PERSON)) == {'MAIN_KEY'}

    # A topic that is put away, or topics switched off, never takes the card out of sight.
    assert owner('DELETE', f'/api/sessions/{here}').get_json()['status'] == 'archived'
    assert set(cards(owner, PERSON)) == {'HERE_KEY', 'MAIN_KEY'}
    assert ask('LATE_KEY', '--topic', here) != 0
    assert 'LATE_KEY' not in cards(owner) and 'room_not_found' in capsys.readouterr().err
    assert ask('OTHER_KEY', '--topic', other) == 0
    assert set(cards(owner, other)) == {'OTHER_KEY'}
    assert set(cards(owner, PERSON)) == {'HERE_KEY', 'MAIN_KEY'}


def test_a_topic_of_somebody_else_is_refused_before_anybody_is_asked(talk, ask, capsys):  # noqa: F811
    _, owner, _ = talk
    foreign = create(owner)
    for topic in (foreign, 'top0000000000', PERSON):
        assert ask('A_KEY', '--topic', topic) != 0
        assert json.loads(capsys.readouterr().err)['code'] == 'room_not_found'
    assert not cards(owner)



@pytest.mark.asyncio
async def test_a_card_says_whether_its_turn_began_in_the_room_it_stands_in(talk, ask, monkeypatch):  # noqa: F811
    """The page hangs a card on the message that began it. One that began in another room has none here to hang on."""
    from tests.two_rooms import begin

    engine, owner, wakes = talk
    here, other = create(owner, 'main'), create(owner, 'main')
    said = send(owner, here, 'Do this')
    tid = await begin(engine, wakes[0])
    monkeypatch.setenv('AVIBE_CALLER_MESSAGE_ID', wakes[0]['id'])
    assert ask('HERE_KEY', '--topic', here) == 0 and ask('OTHER_KEY', '--topic', other) == 0 and ask('UNNAMED_KEY') == 0
    monkeypatch.delenv('AVIBE_CALLER_MESSAGE_ID')  # Some backends do not say it. The Turn does.
    assert ask('HERE_TOO_KEY', '--topic', here) == 0 and ask('OTHER_TOO_KEY', '--topic', other) == 0
    found = cards(owner)

    def elsewhere(rows):  # Said only when it is so.
        assert not [row for row in rows.values() if row.get('from_elsewhere', True) is not True]
        return {name for name, row in rows.items() if 'from_elsewhere' in row}

    # The partner named no topic for UNNAMED_KEY: it stands where he spoke.
    assert elsewhere(found) == {'OTHER_KEY', 'OTHER_TOO_KEY'} and set(cards(owner, here)) == {'HERE_KEY', 'HERE_TOO_KEY', 'UNNAMED_KEY'}
    assert found['HERE_KEY']['requester']['message_id'] == said['id'] and found['HERE_TOO_KEY']['requester']['turn_id'] == tid
    # Once the topic is put away, the card stands in the main chat, and nothing there began it.
    assert end(engine, tid) and owner('DELETE', f'/api/sessions/{here}').get_json()['status'] == 'archived'
    assert elsewhere(cards(owner, PERSON)) == set(cards(owner, PERSON)) == {'HERE_KEY', 'HERE_TOO_KEY', 'UNNAMED_KEY'}


@pytest.mark.asyncio
@pytest.mark.parametrize('again', ['quota', 'retry', 'emoji', 'damaged'])
async def test_after_a_cut_a_card_stands_where_he_had_asked(talk, ask, again):  # noqa: F811
    """The Turn that goes on has no words of his. The card went to the main chat, and in his topic he waited beside nothing.

    An emoji he puts on something in the main chat meanwhile does not move it. Where nobody can tell what the Turn carries
    on, he is asked all the same, in the main chat."""
    from storage import message_deliveries as store, messages_service
    from storage.background_turn_runs import run_update_event_transaction
    from storage.models import agent_sessions
    from tests.test_partner_topic_talk import _start_topic, local_owner
    from tests.test_quota_episode import _accept, _fail, _manager
    from tests.two_rooms import begin

    engine, owner, wakes = talk
    if again == 'quota':
        with engine.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == PERSON).values(agent_backend='vibey', model='fixture-model'))
        owner, gate = local_owner(), _manager(engine)
        here = create(owner, 'main')
        send(owner, here, 'Do this')
        context, _ = await _start_topic(gate, engine, PERSON, wakes[0])
        await _fail(gate, context, 0)
        await _accept(gate, PERSON)
    else:
        here = create(owner, 'main')
        send(owner, here, 'Do this')
        turn = await begin(engine, wakes[-1], 'turn_cut')
        with run_update_event_transaction(engine) as conn:
            store.terminalize_turn(conn, turn, outcome='failed', settled_by='terminal_result', evidence_kind='terminal_result', evidence={})
            notice = messages_service.append(
                conn, session_id=PERSON, scope_id=None, platform='avibe', author='agent', source='agent', message_type='notify', text='Failed',
                metadata={'backend': 'vibey', 'event': 'backend_failure', 'turn_id': turn, 'failure_id': 'turn:' + turn})
        assert owner('POST', f'/api/sessions/{PERSON}/messages', payload={'retry_for': notice['id']}).status_code in (200, 202)
        await begin(engine, wakes[-1], 'turn_again')
        if again == 'emoji':
            _an_emoji_joins(engine, 'turn_again')
        if again == 'damaged':
            with engine.begin() as conn:
                assert conn.exec_driver_sql("UPDATE message_deliveries SET delivery_history_json=json_remove(delivery_history_json, "
                                            "'$.events[0].source_turn_id') WHERE turn_id='turn_again' AND "
                                            "json_extract(delivery_history_json, '$.events[0].source_turn_id') IS NOT NULL").rowcount == 1
    assert ask('LATER_KEY') == 0
    asked, other = (PERSON, here) if again == 'damaged' else (here, PERSON)
    assert set(cards(owner, asked)) == {'LATER_KEY'} and not cards(owner, other)


def _an_emoji_joins(engine, turn):
    from storage import message_deliveries as store
    from storage.background_turn_runs import run_update_event_transaction

    with run_update_event_transaction(engine) as conn:
        row = store.insert_delivery(
            conn, delivery_id='emoji', session_id=PERSON, priority='p3', state='queued', dispatch_text='He put an emoji there.',
            snapshot=store.message_snapshot(scope_id=None, session_id=PERSON, platform='avibe', author='user', source='user', message_type='user',
                                            text='He put an emoji there.', metadata={'reaction': True}))
        assert store.open_steer_attempt(conn, row['id'], expected_version=row['version'], turn_id=turn, attempt_id='att_emoji',
                                        expected_native_turn_id='native')
        assert store.materialize_steer_acceptance(conn, leader_delivery_id=row['id'], expected_attempt_id='att_emoji', turn_id=turn,
                                                  evidence={'kind': 'accepted'})


@pytest.mark.asyncio
async def test_a_card_nobody_placed_stands_where_he_spoke_last_in_this_turn(talk, ask, management_http, capsys):  # noqa: F811
    """He waits where he spoke. The command says where that is, and ``--topic`` always wins (owner's rule 6, 2026-12-26)."""
    from tests.two_rooms import begin, hear

    engine, owner, wakes = talk
    here, other = create(owner, 'main'), create(owner, 'main')

    def told(name, *options):
        capsys.readouterr()
        assert ask(name, *options) == 0
        said = json.loads(capsys.readouterr().out)['message']
        return re.match(r'The card stands in (\S+)\. Recorded a request', said)[1]

    async def says(room, text):
        send(owner, room, text, key=text)
        await hear(engine, tid, wakes[-1])

    assert told('IDLE_KEY') == 'main'
    send(owner, here, 'Do this')
    tid = await begin(engine, wakes[0])
    assert told('HERE_KEY') == here and told('NAMED_KEY', '--topic', other) == other
    await says(PERSON, 'And one more thing')
    assert told('MAIN_KEY') == 'main'
    await says(other, 'Look here')
    assert told('OTHER_KEY') == other
    assert set(cards(owner, here)) == {'HERE_KEY'} and set(cards(owner, other)) == {'NAMED_KEY', 'OTHER_KEY'}
    # The Turn began in a topic, so no message of the main chat began this form there: the page has to know.
    assert {name: row.get('from_elsewhere') for name, row in cards(owner, PERSON).items()} == {'IDLE_KEY': None, 'MAIN_KEY': True}
    # Put away, that topic takes no card.
    assert owner('DELETE', f'/api/sessions/{other}').get_json()['status'] == 'archived'
    assert told('AWAY_KEY') == 'main' and 'AWAY_KEY' in cards(owner, PERSON)
    assert end(engine, tid) and told('AFTER_KEY') == 'main'


@pytest.mark.asyncio
@pytest.mark.parametrize('unknown', [False, True])
async def test_neither_somebody_else_nor_a_later_turn_moves_his_card(talk, ask, management_http, monkeypatch, unknown):  # noqa: F811
    from storage.vault_crypto import Sealed
    from tests.two_rooms import begin, hear
    from tests.vault_record_helpers import create_fixture_secret

    engine, owner, wakes = talk
    here, other = create(owner, 'main'), create(owner, 'main')
    send(owner, here, 'Do this')
    tid = await begin(engine, wakes[0])
    first = wakes[0]['id']
    # A member says something in the main chat, and it joins the Turn that works for the Owner.
    said = management_http('member')('POST', f'/api/sessions/{PERSON}/messages', payload={'text': 'Me too'})
    assert said.status_code in (200, 202), said.text
    await hear(engine, tid, wakes[-1])
    if unknown:  # Whose snapshot no longer holds is nobody we know, and not the Owner.
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE messages SET metadata_json=json_set(metadata_json,'$.resource_user_context','gone') WHERE id=?",
                                 (wakes[-1]['id'],))
    assert ask('OWNERS_KEY') == 0 and set(cards(owner, here)) == {'OWNERS_KEY'}
    # A command in the background outlives its Turn. The next one works in another topic; this card is still the first one's.
    assert end(engine, tid)
    send(owner, other, 'Next thing', key='next')
    await begin(engine, wakes[-1], 'turn_next')
    monkeypatch.setenv('AVIBE_CALLER_MESSAGE_ID', first)
    assert ask('LATE_KEY') == 0 and set(cards(owner, here)) == {'OWNERS_KEY', 'LATE_KEY'}
    monkeypatch.setenv('AVIBE_CALLER_MESSAGE_ID', wakes[-1]['id'])
    assert ask('NEXT_KEY') == 0 and set(cards(owner, other)) == {'NEXT_KEY'}
    # Nor has a command of a chat app's Turn, of another Session or of a person in a terminal anything to do with it.
    monkeypatch.setenv('AVIBE_CALLER_MESSAGE_ID', '1735000000.123456')
    assert ask('CHAT_APP_KEY') == 0
    monkeypatch.delenv('AVIBE_CALLER_MESSAGE_ID')
    with engine.begin() as conn:
        for name in ('OTHERS_KEY', 'TERMINAL_KEY'):
            create_fixture_secret(conn, name=name, sealed=Sealed('Yw==', 'bg==', '{}'), protection='protected')
    for name, session in (('OTHERS_KEY', 'ses01J8XK5M8T'), ('TERMINAL_KEY', '')):
        monkeypatch.setenv('AVIBE_SESSION_ID', session)
        assert cli.cmd_vault_access(cli.build_parser().parse_args(['vault', 'access', name, '--session-id', PERSON])) == 0
    assert set(cards(owner, other)) == {'NEXT_KEY'} and set(cards(owner, PERSON)) == {'CHAT_APP_KEY', 'OTHERS_KEY', 'TERMINAL_KEY'}


@pytest.mark.asyncio
@pytest.mark.parametrize('role', ['owner', 'member'])
async def test_a_waiting_fetch_says_where_the_card_stands(talk, monkeypatch, capsys, role):  # noqa: F811
    """The waiting client runs outside its caller's authority and opens no database, so the service has to say it."""
    from core.caller_context import CallerContext
    from core.control_requests import new_request, validate_vault_result
    from core.handlers.cli_requests import handle_control_request
    from storage.vault_crypto import Sealed
    from tests.scenarios.permissions.test_cli_invocation_authority import _pair_instance, _snapshot
    from tests.two_rooms import begin
    from tests.vault_record_helpers import create_fixture_secret

    engine, owner, wakes = talk
    here = create(owner, 'main')
    send(owner, here, 'Do this')
    await begin(engine, wakes[0])
    with engine.begin() as conn:
        create_fixture_secret(conn, name='A_KEY', sealed=Sealed('Yw==', 'bg==', '{}'), protection='protected',
                              policy={'allowed_hosts': ['api.example.com']})
    _pair_instance()
    said_by = {**_snapshot('owner'), 'vibe_instance_access_source': 'owner'}  # He is signed in at this instance.
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET metadata_json=json_set(metadata_json,'$.resource_user_context',json(?)) WHERE id=?",
                             (json.dumps(said_by), wakes[0]['id']))
    snapshot = {**_snapshot(role), 'vibe_instance_access_source': 'owner' if role == 'owner' else 'email'}
    caller = CallerContext(session_id=PERSON, is_remote=True, resource_user_context=snapshot, message_id=wakes[0]['id'])
    for key, value in caller.to_env().items():
        monkeypatch.setenv(key, value)
    request = new_request('vault.fetch', {'auth': 'A_KEY', 'url': 'https://api.example.com', 'caller_pid': 1, 'approval_wait': 5})
    answer = validate_vault_result(await handle_control_request(SimpleNamespace(), request.to_payload()), 'vault.fetch')
    # The Owner spoke in the topic. For who else manages the instance it stands in the main chat.
    stands = f"The card stands in {here if role == 'owner' else 'main'}."
    assert answer['payload'].get('hint') == stands  # What it reads that does not wait.
    answers = iter([answer, {'execution': 'completed', 'payload': {'kind': 'error', 'ok': False}, 'exit_code': 1}])
    monkeypatch.setattr(cli, '_vault_control_request', lambda *_a, **_k: next(answers))
    monkeypatch.setattr(cli, '_open_vault_engine', lambda **_: pytest.fail('the client opened the database'))
    cli.cmd_vault_fetch(cli.build_parser().parse_args(['vault', 'fetch', '--auth', 'A_KEY', '--url', 'https://api.example.com']))
    line = capsys.readouterr().err.splitlines()[0]
    assert line.startswith('Waiting for Vault approval') and line.endswith(f'... {stands}')


@pytest.mark.asyncio
@pytest.mark.parametrize('why', ['nobody spoke', 'a member', 'an ordinary chat', 'his own form'])
async def test_a_card_without_a_place_in_a_topic_stands_in_the_chat_as_before(talk, ask, capsys, monkeypatch, why):  # noqa: F811
    from storage import message_deliveries as store
    from storage.vault_crypto import Sealed
    from tests.two_rooms import begin
    from tests.vault_record_helpers import create_fixture_secret
    from vibe.authorization import AuthorizationContext, instance_owner_context, invocation_authority

    engine, owner, wakes = talk
    here = create(owner, 'main')
    who = instance_owner_context()
    if why == 'nobody spoke':
        with engine.begin() as conn:
            wakes.append(store.insert_delivery(
                conn, delivery_id=store.new_delivery_id(), session_id=PERSON, priority='p1', state='queued', dispatch_text='nightly',
                snapshot=store.message_snapshot(scope_id=None, session_id=PERSON, platform='avibe', author='harness',
                                                source='harness', message_type='harness', text='nightly')))
    else:
        send(owner, here, 'Do this')
    await begin(engine, wakes[0])
    if why == 'a member':
        who = AuthorizationContext(instance_role='member', subject='remote-user', instance_id='inst', is_remote=True,
                                   instance_access_source='email')
    elif why == 'an ordinary chat':
        monkeypatch.setenv('AVIBE_SESSION_ID', 'ses01J8XK5M8T')
    if why == 'his own form':  # From the page, not by a command: it stands where he opened it.
        with engine.begin() as conn:
            create_fixture_secret(conn, name='A_KEY', sealed=Sealed('Yw==', 'bg==', '{}'), protection='protected')
        assert owner('POST', '/api/vault/requests/access', payload={'name': 'A_KEY', 'session_id': PERSON}).status_code == 200
        assert cards(owner)['A_KEY']['session']['id'] == PERSON
        return
    with invocation_authority(who):
        assert ask('A_KEY') == 0
    said = json.loads(capsys.readouterr().out)['message']
    assert ('The card stands in main.' in said) == (why in ('nobody spoke', 'a member')) and here not in said
    assert 'A_KEY' in cards(owner) and not cards(owner, here)


def test_a_request_written_by_hand_neither_breaks_the_list_nor_stands_where_it_may_not(talk, ask, management_http):  # noqa: F811
    from storage.models import vault_requests
    from storage.vault_crypto import Sealed
    from tests.vault_record_helpers import create_fixture_secret

    engine, owner, _ = talk
    here, away = create(owner, 'main'), create(owner, 'main')
    assert owner('DELETE', f'/api/sessions/{away}').get_json()['status'] == 'archived'
    with engine.begin() as conn:
        create_fixture_secret(conn, name='HAND_KEY', sealed=Sealed('Yw==', 'bg==', '{}'), protection='protected')

    def post(by=owner, delivery=None, **requester):
        return by('POST', '/api/vault/requests/access', payload={'name': 'HAND_KEY', 'requester': requester, 'delivery': delivery or {}})

    # A topic is a place. It asks for nothing itself, open or put away, in whatever field and by whomever.
    for by in (management_http('member'), management_http('owner', access_source='organization_group'), management_http('owner')):
        for topic in (here, away, f' {here} '):
            assert {post(by, session_id=topic).status_code, post(by, {'session_id': topic}).status_code} <= {403, 409}
    assert not cards(owner)
    # What it says of its origin is anybody's word, and need not be text.
    assert post(session_id=PERSON, topic=here, message_id={'not': 'text'}, turn_id=['nor', 'this']).status_code == 200
    member = management_http('member')
    assert set(cards(owner, here)) == set(cards(owner)) == set(cards(member)) == {'HAND_KEY'}
    # One stored before that stands with the partner.
    for stored in ({'requester': json.dumps({'session_id': here})}, {'requester': None, 'delivery': json.dumps({'session_id': away})}):
        with engine.begin() as conn:
            conn.execute(vault_requests.update().values(**stored))
        assert cards(owner)['HAND_KEY']['session']['id'] == cards(member)['HAND_KEY']['session']['id'] == PERSON


@pytest.mark.parametrize('role', ['owner', 'member'])
def test_a_card_is_put_into_an_open_topic_of_its_partner_alone(talk, ask, management_http, capsys, role):  # noqa: F811
    """For whoever manages the instance. A topic of another partner is answered like one that is not there."""
    from storage.vault_crypto import Sealed
    from tests.vault_record_helpers import create_fixture_secret
    from vibe.authorization import AuthorizationContext, invocation_authority

    engine, owner, _ = talk
    here, foreign = create(owner, 'main'), create(owner)
    who = AuthorizationContext(instance_role=role, subject='remote-user', instance_id='inst', is_remote=True,
                               instance_access_source='owner' if role == 'owner' else 'email')
    refused = ['top0000000000', foreign]
    answers = set()
    with invocation_authority(who):  # As ``main`` runs a command of a Turn that he began.
        for topic in refused:
            assert ask('A_KEY', '--topic', topic) != 0
            answers.add(capsys.readouterr().err.replace(topic, 'TOPIC'))
        assert len(answers) == 1 and 'room_not_found' in answers.pop()
        assert ask('A_KEY', '--topic', here) == 0 and set(cards(owner, here)) == {'A_KEY'}

    # Nor by a request written by hand.
    with engine.begin() as conn:
        create_fixture_secret(conn, name='HAND_KEY', sealed=Sealed('Yw==', 'bg==', '{}'), protection='protected')
    by_hand = management_http(role)

    def post(topic):
        return by_hand('POST', '/api/vault/requests/access', payload={
            'name': 'HAND_KEY', 'session_id': PERSON, 'requester': {'session_id': PERSON, 'topic': topic}})

    said = {(answer.status_code, answer.text) for answer in map(post, refused)}
    assert len(said) == 1 and said.pop()[0] in (403, 409)
    assert 'HAND_KEY' not in cards(owner)
    assert post(here).status_code == 200 and set(cards(owner, here)) == {'A_KEY', 'HAND_KEY'}


def test_the_topics_of_a_project_put_away_keep_no_card(talk, ask, tmp_path):  # noqa: F811
    from storage import projects_service

    engine, owner, _ = talk
    with engine.begin() as conn:
        project = projects_service.create_project(conn, str(tmp_path))['id']
    here = owner('POST', '/api/sessions', payload={'partner': 'main', 'project_id': project}).get_json()['id']
    assert ask('HERE_KEY', '--topic', here) == 0 and set(cards(owner, here)) == {'HERE_KEY'}
    with engine.begin() as conn:
        projects_service.archive_project(conn, project)
    assert set(cards(owner, PERSON)) == {'HERE_KEY'} and ask('LATE_KEY', '--topic', here) != 0


def test_a_handover_gets_its_topic_without_touching_older_ones(tmp_path):
    import sqlite3
    from pathlib import Path

    from alembic import command
    from storage import migrations
    from storage.migration_policy import classify_migration_source, startup_migration_problem

    parent, revision = '20261225_0148', '20261226_0149'
    source = (Path(__file__).parents[1] / f'storage/alembic/versions/{revision}_browser_handover_topic.py').read_text()
    assert classify_migration_source(source).permitted == 'additive' and startup_migration_problem(source) is None
    path = tmp_path / 'cards.db'
    migrations.run_migrations(path, revision=parent)

    def add(db, table, row_id, **extra):
        needed = {row[1]: row_id for row in db.execute(f'PRAGMA table_info({table})') if row[3] and row[4] is None}
        values = {**needed, 'id': row_id, **extra}
        db.execute(f"INSERT INTO {table} ({','.join(values)}) VALUES ({','.join('?' * len(values))})", list(values.values()))

    tables = ('browser_handover_requests', 'browser_handover_grants')
    with sqlite3.connect(path) as db:
        for table in tables:
            add(db, table, 'before')
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        for table in tables:
            add(db, table, 'after', topic_id='topk7m2x9qf4c')
            add(db, table, 'older-version')
    command.downgrade(migrations.alembic_config(path), parent)
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        for table in tables:
            assert dict(db.execute(f'SELECT id, topic_id FROM {table}')) == {
                'before': None, 'after': 'topk7m2x9qf4c', 'older-version': None}


@pytest.mark.asyncio
async def test_a_topic_has_a_show_page_and_its_marks_are_said_there(talk, management_http, monkeypatch):  # noqa: F811
    from core import closing_slip
    from core.show_session_events import ShowSessionEventStore
    from tests.test_rooms import page, shown, waiting
    from tests.two_rooms import begin, heard_id
    from vibe import ui_server

    monkeypatch.setattr('vibe.permissions.resolve_current_instance_ownership', lambda **_: {'instance_id': None, 'status': 'unbound'})
    engine, owner, wakes = talk
    here = create(owner, 'main')
    assert owner('POST', f'/api/show-pages/{here}/ensure', payload={}).get_json()['session_id'] == here
    assert owner('GET', f'/api/show-pages/{here}').status_code == 200
    assert owner('GET', '/api/sessions/' + here + '/bootstrap').status_code == 200
    for command in ('path', 'status', 'marks'):
        assert cli.build_parser().parse_args(['show', command, '--topic', here]).topic == here
    # Who only reads the instance learns nothing of it, not even that it is there.
    viewer = management_http('viewer')
    assert [viewer('GET', f'/api/show-pages/{sid}').status_code for sid in (here, 'top0000000000')] == [403, 403]
    assert viewer('GET', f'/show/{here}/').status_code == 404
    assert here not in viewer('GET', '/api/show-pages').text
    for manager in (management_http('member'), management_http('owner')):
        assert here in manager('GET', '/api/show-pages').text

    # The same event in a partner's main chat and in its topic.
    for room in (PERSON, here):
        store = ShowSessionEventStore()
        try:
            event = store.append(room, {'type': 'human.annotation.created', 'annotation': {
                'intent': 'question', 'comment': 'Why this part?', 'dispatch': True,
                'anchor': {'kind': 'text-range', 'selector': '#part', 'textQuote': 'part'}}}, reserve_dispatch=True)
            shown_as = event['delivery']['id']
            assert not shown_as.startswith('topic:') and event['delivery_id'] == shown_as
            await ui_server._run_show_event_dispatch(event)
            wake = wakes.pop()
            assert (wake['session_id'], wake['room_id'], wake['id']) == (
                PERSON, None if room == PERSON else room, heard_id(room, shown_as))
            assert waiting(owner, room) == []
            tid = await begin(engine, wake, f'turn_{room}')
            with engine.connect() as conn:
                assert closing_slip.reached_nobody(conn, tid)
            # The command the partner is given with the mark answers it, on the page it stands on.
            [command] = [line.split(' --message-file')[0].split()[1:] for line in wake['dispatch_text'].splitlines() if ' show reply ' in line]
            with monkeypatch.context() as partner:
                partner.setenv('AVIBE_SESSION_ID', PERSON)
                partner.setattr(cli, '_prewarm_show_page_session_best_effort', lambda *a, **k: None)
                assert cli.cmd_show_reply(cli.build_parser().parse_args([*command, '--message', 'Because'])) == 0
            assert [reply['body'] for reply in store.active_marks(room)] == ['Because']
            with engine.connect() as conn:
                assert not closing_slip.reached_nobody(conn, tid)  # It stands where he asked, also on a topic's page.
            [mark] = [row for row in page(owner, room)['messages'] if row['id'] == shown_as]  # The answer stands there too.
            assert (mark['type'], mark['text']) == ('annotation', 'Why this part?')
            settled = store.get_event(room, event['id'])
            assert settled['message_id'] == shown_as and settled['message']['id'] == shown_as
            assert end(engine, tid)
        finally:
            store.close()
    assert shown(owner, PERSON) == shown(owner, here) == [('annotation', 'Why this part?'), ('annotation', 'Because')]


def test_a_note_on_the_page_of_an_ended_topic_brings_it_back(talk, monkeypatch, tmp_path):  # noqa: F811
    from core.show_session_events import ShowSessionEventError, ShowSessionEventStore
    from storage import projects_service
    from tests.test_rooms import shown, waiting

    monkeypatch.setattr('vibe.permissions.resolve_current_instance_ownership', lambda **_: {'instance_id': None, 'status': 'unbound'})
    engine, owner, wakes = talk
    with engine.begin() as conn:
        project = projects_service.create_project(conn, str(tmp_path))
    here = owner('POST', '/api/sessions', payload={'partner': 'main', 'project_id': project['id']}).get_json()['id']
    assert owner('POST', f'/api/show-pages/{here}/ensure', payload={}).status_code == 200
    told = []
    monkeypatch.setattr('vibe.sse_broker.broker.publish', lambda kind, data: told.append((kind, data.get('event'))))

    monkeypatch.setattr('vibe.ui_server._show_event_write_authorized', lambda sid: True)  # The page's own token.

    def note(key, dispatch):
        return owner('POST', f'/show/{here}/__show/events', payload={'id': key, 'type': 'human.annotation.created', 'annotation': {
            'intent': 'comment', 'comment': key, 'dispatch': dispatch, 'anchor': {'kind': 'text-range', 'selector': '#part', 'textQuote': 'part'}}})

    def status():
        return owner('GET', f'/api/sessions/{here}').get_json()['status']
    for key, dispatch in (('show_evt_asked', True), ('show_evt_noted', False)):
        assert owner('DELETE', f'/api/sessions/{here}').status_code == 200 and status() == 'archived'
        told.clear()
        answer = note(key, dispatch)
        assert answer.status_code in (200, 201, 202) and 'restored' not in answer.text
        assert status() == 'active' and ('session.activity', 'restored') in told
        assert len(waiting(owner, here)) == 0 or dispatch
    assert [row['room_id'] for row in wakes] == [here] and shown(owner, here)[-1] == ('annotation', 'show_evt_noted')
    assert owner('DELETE', f'/api/sessions/{here}').status_code == 200
    assert note('show_evt_noted', False).status_code in (200, 201) and status() == 'archived'  # The page asks again: no new word.
    store = ShowSessionEventStore()
    try:
        with pytest.raises(ShowSessionEventError, match='This topic was ended'):  # The partner has `vibe send --reopen`.
            store.append(here, {'type': 'assistant.mark.created', 'mark': {'body': 'Look', 'anchor': {'kind': 'page'}}})
    finally:
        store.close()
    with engine.begin() as conn:
        projects_service.archive_project(conn, project['id'])
    assert note('show_evt_late', True).status_code >= 400 and len(wakes) == 1


@pytest.mark.parametrize('role', ['owner', 'member', 'viewer'])
def test_a_partner_works_on_the_page_of_a_topic_only_for_who_may_read_it(talk, monkeypatch, capsys, role):  # noqa: F811
    from core.show_pages import ShowPageError, ShowPageStore
    from vibe.authorization import AuthorizationContext, invocation_authority

    monkeypatch.setattr('vibe.permissions.resolve_current_instance_ownership', lambda **_: {'instance_id': None, 'status': 'unbound'})
    monkeypatch.setattr(cli, '_prewarm_show_page_session_best_effort', lambda *a, **k: None)
    monkeypatch.setenv('AVIBE_SESSION_ID', PERSON)
    engine, owner, _ = talk
    here = create(owner, 'main')
    assert owner('PATCH', f'/api/sessions/{here}', payload={'title': 'Trip to Kyoto'}).status_code == 200
    assert owner('POST', f'/api/show-pages/{here}/ensure', payload={}).status_code == 200
    who = AuthorizationContext(instance_role=role, subject='remote-user', instance_id='inst', is_remote=True,
                               instance_access_source='owner' if role == 'owner' else 'email')
    may = role != 'viewer'
    with invocation_authority(who):
        for command in (['path'], ['status'], ['marks'], ['mark', 'intro', '--message', 'Look'],
                        ['annotate', '--on'], ['update', '--visibility', 'public']):
            args = cli.build_parser().parse_args(['show', *command, '--topic', here])
            code = getattr(cli, f'cmd_show_{command[0]}')(args)
            said = capsys.readouterr()
            assert (code == 0) == may and ('room_not_found' in said.err) == (not may), (command, said)
            if command[0] in ('path', 'status'):  # It tells the page of one topic from that of another, and from its main one.
                assert ('"topic": "Trip to Kyoto"' in said.out) == may and 'Kyoto' not in said.err
        if may:
            assert cli.cmd_show_path(cli.build_parser().parse_args(['show', 'path'])) == 0 and '"topic"' not in capsys.readouterr().out
    # Its own open topics only: no page appears for another partner's, an unknown or an archived one.
    away = create(owner, 'main')
    assert owner('DELETE', f'/api/sessions/{away}').get_json()['status'] == 'archived'
    others = (create(owner), 'top0000000000', away)
    with invocation_authority(who):
        for topic in others:
            for option in ('--topic', *(['--session-id'] if topic != 'top0000000000' else [])):
                assert cli.cmd_show_path(cli.build_parser().parse_args(['show', 'path', option, topic])) != 0
                assert 'room_not_found' in capsys.readouterr().err
    store = ShowPageStore()
    try:
        assert store.get(here).visibility == ('public' if may else 'private')
        assert not any(store.get(topic) for topic in others)
        if not may:  # Nor past the door of the commands.
            with pytest.raises(ShowPageError):
                store.update_visibility(here, 'public', user_context=who)
    finally:
        store.close()


#: Who manages the instance beside its Owner, and who only reads it.
MANAGERS = (('member', 'email'), ('owner', 'organization_group'))


def test_who_only_reads_the_instance_finds_a_topics_page_by_no_way(talk, management_http, monkeypatch):  # noqa: F811
    from core.show_pages import ShowPageStore
    from storage.db import get_cached_sqlite_engine
    from vibe.show_live_authority import ShowFence

    monkeypatch.setattr('vibe.permissions.resolve_current_instance_ownership', lambda **_: {'instance_id': None, 'status': 'unbound'})
    engine, owner, _ = talk
    here, bare = create(owner, 'main'), create(owner, 'main')
    assert owner('PATCH', f'/api/sessions/{here}', payload={'title': 'Private matter'}).status_code == 200
    assert owner('POST', f'/api/show-pages/{here}/ensure', payload={}).status_code == 200
    assert owner('POST', '/api/dock/pins', payload={'session_id': here}).status_code == 200
    assert here in owner('GET', '/api/dock').text
    store = ShowPageStore()
    try:
        share = store.update_visibility(here, 'public').share_id
        link = f'/p/{share}/'
        me = owner('GET', f'{link}__show/me').get_json()
        assert me['canAnnotate'] and me['writeToken']
        reader = management_http('viewer')
        # A public page is read by everybody. A mark on it would be said in the topic.
        me = reader('GET', f'{link}__show/me').get_json()
        assert not me['canAnnotate'] and not me.get('writeToken')
        for visibility in ('limited', 'private'):
            with engine.begin() as conn:
                conn.exec_driver_sql('UPDATE show_pages SET access_mode=? WHERE session_id=?', (visibility, here))
            for path in (link, '/api/dock', '/api/show-pages', f'/show/{here}/', f'/api/show-pages/{here}/access'):
                answer = reader('GET', path)
                told = answer.text + str(answer.headers.get('Location'))
                assert here not in told.replace(path, '') and 'Private matter' not in told, (visibility, path)
                assert path in ('/api/dock', '/api/show-pages') or answer.status_code in (401, 403, 404), (path, answer.status_code)
            # Whether there is a page, or a pin, is answered alike: for this topic, and one that has neither.
            for ask in (lambda topic: reader('POST', '/api/dock/pins', payload={'session_id': topic}),
                        lambda topic: reader('DELETE', f'/api/dock/pins/{topic}')):
                told = [ask(topic) for topic in (here, bare)]
                assert told[0].status_code == told[1].status_code and told[0].text == told[1].text, told
            # The pin is still there for the Owner, below.
        for role, source in (*MANAGERS, ('owner', None)):
            owner = management_http(role, access_source=source)
            assert owner('GET', f'/api/show-pages/{here}').status_code == 200 and here in owner('GET', '/api/dock').text

        # A public Show Page stays live for its link; a private link answers identically to a nonexistent link.
        store.update_visibility(here, 'public')

        def live():
            with get_cached_sqlite_engine().connect() as conn:
                return ShowFence(here, share_id=share)._resource_allowed(conn)

        assert live() and store.get_by_share_id(share).visibility == 'public'
        store.update_visibility(here, 'private')

        def answers():
            stranger = management_http('viewer')
            return [[(answer.status_code, answer.text.replace(one, 'LINK')) for answer in (
                stranger('GET', f'/p/{one}'), stranger('GET', f'/p/{one}/'))] for one in (share, 'no-such-link')]

        assert answers()[0] == answers()[1]
    finally:
        store.close()


@pytest.mark.parametrize('role,source', [('owner', 'owner'), *MANAGERS, ('viewer', 'email')])
def test_the_live_stream_and_the_dock_keep_a_topics_page_from_who_only_reads(talk, monkeypatch, tmp_path, role, source):  # noqa: F811
    """In a shared Project everybody reads the topic. Its page is for who manages the instance, also as an event and as a place in the Dock."""
    from core import dock_store
    from storage import projects_service
    from vibe.authorization import AuthorizationContext, instance_owner_context
    from vibe.ui_server import _workbench_payload_for_delivery

    monkeypatch.setattr('vibe.permissions.resolve_current_instance_ownership', lambda **_: {'instance_id': None, 'status': 'unbound'})
    engine, owner, _ = talk
    with engine.begin() as conn:
        pid = projects_service.create_project(conn, str(tmp_path))['id']
    here = owner('POST', '/api/sessions', payload={'partner': 'main', 'project_id': pid}).get_json()['id']
    assert owner('POST', f'/api/show-pages/{here}/ensure', payload={}).status_code == 200
    assert owner('POST', '/api/dock/pins', payload={'session_id': here}).status_code == 200
    who = AuthorizationContext(instance_role=role, subject='remote-user', instance_id='inst', is_remote=True, instance_access_source=source)
    his = role != 'viewer'

    def hears(kind, **data):
        event = json.dumps({'type': kind, 'data': {'session_id': here, 'scope_id': None, **data}})
        return _workbench_payload_for_delivery(who, kind, event) is not None

    assert hears('session.activity', event='updated', title='Shared matter')
    assert hears('show.event', type='human.annotation.created', payload={'comment': 'Private mark'}) == his
    assert hears('session.activity', event='show_event') == his

    whole = dock_store.load_dock(user_context=instance_owner_context())
    seen = dock_store.load_dock(user_context=who)
    assert (f'show:{here}' in seen['order']) == his
    if role == 'owner':  # He may order his Dock as he sees it.
        known = [*dock_store._visible_builtin_ids(who), *(f"show:{pin['session_id']}" for pin in seen['pins'])]  # As the page sends it.
        dock_store.set_dock_order(list(reversed(seen['order'])), known=known, user_context=who)
        after = dock_store.load_dock(user_context=instance_owner_context())
        assert sorted(after['order']) == sorted(whole['order']) and after['pins'] == whole['pins']
        if not his:
            for topic in (here, 'topk7m2x9qf4c'):  # Pinned or not: one answer.
                with pytest.raises(dock_store.DockError) as refused:
                    dock_store.set_dock_order([*seen['order'], f'show:{topic}'], user_context=who)
                assert refused.value.code == 'invalid_order'


@pytest.mark.parametrize('dispatch', [True, False])
def test_a_reader_writes_nothing_into_a_topic_through_its_public_page(talk, monkeypatch, dispatch):  # noqa: F811
    from core.show_session_events import ShowSessionEventError, ShowSessionEventStore
    from tests.test_rooms import shown
    from vibe.authorization import AuthorizationContext

    monkeypatch.setattr('vibe.permissions.resolve_current_instance_ownership', lambda **_: {'instance_id': None, 'status': 'unbound'})
    _, owner, wakes = talk
    here = create(owner, 'main')
    assert owner('POST', f'/api/show-pages/{here}/ensure', payload={}).status_code == 200
    store = ShowSessionEventStore()
    try:
        who = AuthorizationContext(instance_role='viewer', subject='remote-user', instance_id='inst', is_remote=True,
                                   instance_access_source='email')
        with pytest.raises(ShowSessionEventError) as refused:
            store.append(here, {'type': 'human.annotation.created', 'annotation': {
                'intent': 'question', 'comment': 'From outside', 'dispatch': dispatch,
                'anchor': {'kind': 'text-range', 'selector': '#part', 'textQuote': 'part'}}},
                reserve_dispatch=dispatch, authorization_context=who)
        assert refused.value.code == 'session_not_found'
        assert store.list(here)['events'] == [] and shown(owner, here) == [] and not wakes
    finally:
        store.close()


def test_vault_inject_card_stands_in_named_topic(talk, monkeypatch, tmp_path, capsys):  # noqa: F811
    """`vibe vault inject --topic` routes its approval card like its seven neighbours."""
    from storage.vault_crypto import Sealed
    from tests.vault_record_helpers import create_fixture_secret

    engine, owner, _ = talk
    here = create(owner, 'main')
    foreign = create(owner)
    ended = create(owner, 'main')
    assert owner('DELETE', f'/api/sessions/{ended}').get_json()['status'] == 'archived'
    with engine.begin() as conn:
        create_fixture_secret(conn, name='INJECT_KEY', sealed=Sealed('Yw==', 'bg==', '{}'), protection='protected')
    monkeypatch.setenv('AVIBE_SESSION_ID', PERSON)

    out_path = str(tmp_path / 'out.env')
    for bad in (foreign, ended, 'top0000000000'):
        capsys.readouterr()
        args = cli.build_parser().parse_args(['vault', 'inject', '--env', 'INJECT_KEY', '--out', out_path, '--topic', bad])
        assert cli.cmd_vault_inject(args) == 1
        assert json.loads(capsys.readouterr().err)['code'] == 'room_not_found'
    assert not cards(owner)

    capsys.readouterr()
    args = cli.build_parser().parse_args(['vault', 'inject', '--env', 'INJECT_KEY', '--out', out_path, '--topic', here])
    assert args.topic == here
    assert cli.cmd_vault_inject(args) == 1
    payload = json.loads(capsys.readouterr().err)
    assert payload['code'] == 'approval_required'
    assert payload['hint'] == f'The card stands in {here}.'
    assert set(cards(owner, here)) == {'INJECT_KEY'}
    row = cards(owner)['INJECT_KEY']
    assert row['session']['id'] == here and row['requester']['session_id'] == PERSON
