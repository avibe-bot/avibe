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

    # Who may decide it but not read the topic finds it in the main chat, and learns nothing of the topic.
    member = management_http('member')
    assert set(cards(member, PERSON)) == {'HERE_KEY', 'MAIN_KEY'} and not cards(member, here)
    assert here not in json.dumps(cards(member))

    # A topic that is put away, or topics switched off, never takes the card out of sight.
    assert owner('DELETE', f'/api/sessions/{here}').get_json()['status'] == 'archived'
    assert set(cards(owner, PERSON)) == {'HERE_KEY', 'MAIN_KEY'}
    assert ask('LATE_KEY', '--topic', here) != 0
    assert 'LATE_KEY' not in cards(owner) and 'room_not_found' in capsys.readouterr().err
    assert ask('OTHER_KEY', '--topic', other) == 0
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': False})
    assert set(cards(owner, PERSON)) == {'HERE_KEY', 'MAIN_KEY', 'OTHER_KEY'}


def test_a_topic_of_somebody_else_is_refused_before_anybody_is_asked(talk, ask, capsys):  # noqa: F811
    _, owner, _ = talk
    foreign = create(owner)
    for topic in (foreign, 'top0000000000', PERSON):
        assert ask('A_KEY', '--topic', topic) != 0
        assert json.loads(capsys.readouterr().err)['code'] == 'room_not_found'
    assert not cards(owner)



@pytest.mark.asyncio
async def test_a_card_says_whether_its_turn_began_in_the_room_it_stands_in(talk, ask, management_http, monkeypatch):  # noqa: F811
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

    def elsewhere(rows):  # Said only when it is so. A "no" would tell whoever may not know it that a topic was named.
        assert not [row for row in rows.values() if row.get('from_elsewhere', True) is not True]
        return {name for name, row in rows.items() if 'from_elsewhere' in row}

    # The partner named no topic for UNNAMED_KEY: it stands where he spoke.
    assert elsewhere(found) == {'OTHER_KEY', 'OTHER_TOO_KEY'} and set(cards(owner, here)) == {'HERE_KEY', 'HERE_TOO_KEY', 'UNNAMED_KEY'}
    assert found['HERE_KEY']['requester']['message_id'] == said['id'] and found['HERE_TOO_KEY']['requester']['turn_id'] == tid
    # For who may not read the topic, and once it is put away, the card stands in the main chat, and nothing there began it.
    # He is told the same of each card, whether a topic was named for it or not.
    theirs = cards(management_http('member'), PERSON)
    assert elsewhere(theirs) == set(found) == set(theirs)
    assert end(engine, tid) and owner('DELETE', f'/api/sessions/{here}').get_json()['status'] == 'archived'
    assert elsewhere(cards(owner, PERSON)) == set(cards(owner, PERSON)) == {'HERE_KEY', 'HERE_TOO_KEY', 'UNNAMED_KEY'}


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
async def test_a_waiting_fetch_says_where_the_card_stands_only_to_the_owners_turn(talk, monkeypatch, capsys, role):  # noqa: F811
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
    stands = f'The card stands in {here}.' if role == 'owner' else None
    assert answer['payload'].get('hint') == stands  # What it reads that does not wait.
    answers = iter([answer, {'execution': 'completed', 'payload': {'kind': 'error', 'ok': False}, 'exit_code': 1}])
    monkeypatch.setattr(cli, '_vault_control_request', lambda *_a, **_k: next(answers))
    monkeypatch.setattr(cli, '_open_vault_engine', lambda **_: pytest.fail('the client opened the database'))
    cli.cmd_vault_fetch(cli.build_parser().parse_args(['vault', 'fetch', '--auth', 'A_KEY', '--url', 'https://api.example.com']))
    line = capsys.readouterr().err.splitlines()[0]
    assert line.startswith('Waiting for Vault approval') and line.endswith(f'... {stands}' if stands else ')...')


@pytest.mark.asyncio
@pytest.mark.parametrize('why', ['nobody spoke', 'a member', 'topics off', 'an ordinary chat', 'his own form'])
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
    elif why == 'topics off':
        with engine.begin() as conn:
            topic_list_setting.update_settings(conn, {'enabled': False})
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
    assert ('The card stands in main.' in said) == (why == 'nobody spoke') and here not in said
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
def test_a_card_is_put_into_a_topic_only_for_who_may_read_it(talk, ask, management_http, capsys, role):  # noqa: F811
    """The partner works for whoever spoke to it. A topic he may not see is answered like one that is not there."""
    from storage.vault_crypto import Sealed
    from tests.vault_record_helpers import create_fixture_secret
    from vibe.authorization import AuthorizationContext, invocation_authority

    engine, owner, _ = talk
    here, foreign = create(owner, 'main'), create(owner)
    who = AuthorizationContext(instance_role=role, subject='remote-user', instance_id='inst', is_remote=True,
                               instance_access_source='owner' if role == 'owner' else 'email')
    refused = ['top0000000000', foreign, *([here] if role == 'member' else [])]
    answers = set()
    with invocation_authority(who):  # As ``main`` runs a command of a Turn that he began.
        for topic in refused:
            assert ask('A_KEY', '--topic', topic) != 0
            answers.add(capsys.readouterr().err.replace(topic, 'TOPIC'))
        assert len(answers) == 1 and 'room_not_found' in answers.pop()
        if role == 'owner':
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
    if role == 'owner':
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
