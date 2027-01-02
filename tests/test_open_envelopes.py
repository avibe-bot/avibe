"""Downgrade safety for the retired index and adjacent Turn migration."""
from __future__ import annotations

from contextlib import closing
import sqlite3
from pathlib import Path

import pytest
from alembic import command

from storage import migrations
from storage.db import get_cached_sqlite_engine
from storage.migration_policy import classify_migration_source
from storage.models import session_envelopes as envelope_table
from tests.test_inbox_questions import _at
from tests.test_ui_session_stream import isolated_state  # noqa: F401


def test_category_indexes_are_optional_and_round_trip_without_data_change(isolated_state, tmp_path):
    from storage.migration_policy import startup_migration_problem

    source = Path('storage/alembic/versions/20261221_0135_envelope_categories.py').read_text()
    assert startup_migration_problem(source) is None
    assert classify_migration_source(source).permitted == 'additive'
    assert classify_migration_source(source.replace('closed_at IS NULL', 'closed_at IS NOT NULL')).permitted != 'additive'
    engine = get_cached_sqlite_engine()
    cfg = migrations.alembic_config(tmp_path / 'state' / 'vibe.sqlite')
    with engine.begin() as conn:
        conn.execute(envelope_table.insert().values(message_id='ask', session_id='chat', subject='ask', subject_key='ask',
                                                    expects='reply', when_='today', created_at=_at(1)))
        original = conn.execute(envelope_table.select()).all()
    for indexed in (False, True):
        if indexed:
            command.upgrade(cfg, '20261221_0135')
        else:
            command.downgrade(cfg, '20261221_0134')
        with engine.connect() as conn:
            names = {r[1] for r in conn.exec_driver_sql('PRAGMA index_list(session_envelopes)') if r[4]}
            for suffix in ('unanswered', 'answered', 'asks'):
                assert (f'ix_session_envelopes_{suffix}' in names) is indexed
            assert conn.execute(envelope_table.select()).all() == original


def test_answer_time_migration_preserves_old_envelopes_and_adds_no_message_index(isolated_state, tmp_path):
    source = (Path(__file__).parents[1] / 'storage/alembic/versions/20261220_0130_envelope_answer_time.py').read_text()
    assert classify_migration_source(source).permitted == 'additive'
    cfg = migrations.alembic_config(tmp_path / 'state' / 'vibe.sqlite')
    engine = get_cached_sqlite_engine()
    command.downgrade(cfg, '20261220_0129')
    indexes = "SELECT name,sql FROM sqlite_master WHERE type='index' AND tbl_name='messages' ORDER BY name"
    with engine.begin() as conn:
        before = conn.exec_driver_sql(indexes).all()
        conn.exec_driver_sql('''INSERT INTO session_envelopes
            (message_id,session_id,subject,subject_key,expects,when_,created_at)
            VALUES ('m','chat','Old','old','reply','whenever','2026-12-20T00:00:00Z')''')
    command.upgrade(cfg, '20261220_0130')
    with engine.begin() as conn:
        assert conn.exec_driver_sql(indexes).all() == before
    command.upgrade(cfg, 'head')
    with engine.begin() as conn:
        retired = {'ix_messages_session_created', 'ix_messages_platform_session_created_id'}
        assert conn.exec_driver_sql(indexes).all() == [row for row in before if row[0] not in retired]
        assert conn.exec_driver_sql("SELECT subject,answered_at FROM session_envelopes WHERE message_id='m'").one() == ('Old', None)
        assert set(conn.exec_driver_sql('SELECT * FROM session_envelopes LIMIT 0').keys()) == set(envelope_table.c.keys())
        conn.execute(envelope_table.update().values(answered_at=_at(1)))
    command.downgrade(cfg, '20261220_0129')
    with engine.connect() as conn:
        row = conn.exec_driver_sql("SELECT * FROM session_envelopes WHERE message_id='m'").mappings().one()
        assert row['subject'] == 'Old' and 'answered_at' not in row
    command.upgrade(cfg, 'head')


@pytest.mark.no_sqlite_template
def test_turn_end_index_round_trip_preserves_old_turns(tmp_path):
    path = tmp_path / 'turns.sqlite'
    parent, revision = '20261220_0130', '20261221_0131'
    migrations.run_migrations(path, revision=parent)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO session_turns(id,session_id,initial_delivery_id,state,backend,created_at,updated_at,"
                     "terminal_at,terminal_outcome) VALUES('t','s','d','terminal','vibey','a','b','b','not_written')")
    migrations.run_migrations(path, revision=revision)
    with closing(sqlite3.connect(path)) as conn:
        assert [row[2] for row in conn.execute('PRAGMA index_info(ix_session_turns_terminal_session)')] == [
            'terminal_at', 'session_id']
    command.downgrade(migrations.alembic_config(path), parent)
    with closing(sqlite3.connect(path)) as conn:
        assert not conn.execute('PRAGMA index_info(ix_session_turns_terminal_session)').fetchall()
        assert conn.execute('SELECT id,terminal_at FROM session_turns').fetchall() == [('t', 'b')]
