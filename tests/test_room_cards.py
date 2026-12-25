"""A card stands in the room its partner named, else in its main chat. What it asks for stays the partner's own."""
import json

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
    assert ask('HERE_KEY', '--topic', here) == 0 and ask('OTHER_KEY', '--topic', other) == 0 and ask('MAIN_KEY') == 0
    monkeypatch.delenv('AVIBE_CALLER_MESSAGE_ID')  # Some backends do not say it. The Turn does.
    assert ask('HERE_TOO_KEY', '--topic', here) == 0 and ask('OTHER_TOO_KEY', '--topic', other) == 0
    found = cards(owner)

    def elsewhere(rows):  # Said only when it is so. A "no" would tell whoever may not know it that a topic was named.
        assert not [row for row in rows.values() if row.get('from_elsewhere', True) is not True]
        return {name for name, row in rows.items() if 'from_elsewhere' in row}

    # The partner forgot to name the topic for MAIN_KEY: it stands in the main chat, and nothing there began it.
    assert elsewhere(found) == {'OTHER_KEY', 'OTHER_TOO_KEY', 'MAIN_KEY'} and set(cards(owner, PERSON)) == {'MAIN_KEY'}
    assert found['HERE_KEY']['requester']['message_id'] == said['id'] and found['HERE_TOO_KEY']['requester']['turn_id'] == tid
    # For who may not read the topic, and once it is put away, the card stands in the main chat, and nothing there began it.
    # He is told the same of each card, whether a topic was named for it or not.
    theirs = cards(management_http('member'), PERSON)
    assert elsewhere(theirs) == set(found) == set(theirs)
    assert end(engine, tid) and owner('DELETE', f'/api/sessions/{here}').get_json()['status'] == 'archived'
    assert elsewhere(cards(owner, PERSON)) == set(cards(owner, PERSON)) == {'HERE_KEY', 'HERE_TOO_KEY', 'MAIN_KEY'}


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
