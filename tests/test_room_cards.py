"""A card stands in the room its partner named, else in its main chat. What it asks for stays the partner's own."""
import json

import pytest

from storage import topic_list_setting, vault_service
from tests.test_partner_topic_talk import create, talk  # noqa: F401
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
