"""Private display history, not model context, for the latest Bot reply."""
from __future__ import annotations

from pathlib import Path

from alembic import command
import pytest

from storage import migrations, models
from storage.db import get_cached_sqlite_engine
from storage.migration_policy import classify_migration_source, startup_migration_problem
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
from tests.test_ui_session_stream import isolated_state  # noqa: F401


_TABLES = ('message_revision_heads', 'message_revisions', 'message_revision_splits')


def test_upgrade_leaves_old_messages_and_writers_intact_and_no_history_is_queryable(isolated_state, tmp_path):
    db = tmp_path / 'state' / 'vibe.sqlite'
    cfg = migrations.alembic_config(db)
    engine = get_cached_sqlite_engine()
    before = '20261221_0136'
    command.downgrade(cfg, before)
    ddl = "SELECT name,sql FROM sqlite_master WHERE tbl_name='messages' AND name NOT LIKE 'message_search_words%' ORDER BY name"
    insert = """INSERT INTO messages(id,platform,author,type,content_json,metadata_json,created_at,updated_at)
                VALUES(?, 'avibe','agent','result','{"text":"old"}','{}','t','t')"""
    with engine.begin() as conn:
        old = conn.exec_driver_sql(ddl).all()
        conn.exec_driver_sql(insert, ('old',))
    command.upgrade(cfg, 'head')
    with engine.begin() as conn:
        upgraded = conn.exec_driver_sql(ddl).all()
        journal = {'sync_message_insert', 'sync_message_update', 'sync_message_move', 'sync_message_delete'}
        assert {name for name, sql in upgraded if name in journal and sql.startswith('CREATE TRIGGER ')} == journal
        assert [row for row in upgraded if row.name not in journal] == old
        assert conn.exec_driver_sql("SELECT content_json FROM messages WHERE id='old'").scalar() == '{"text":"old"}'
        conn.exec_driver_sql(insert, ('prior-writer',))
        for name in _TABLES:
            rows = conn.exec_driver_sql(f'SELECT * FROM {name}')
            assert not rows.all()
            assert set(rows.keys()) == set(models.metadata.tables[name].c.keys())
    for name in _TABLES:
        with pytest.raises(ReadOnlyQueryError, match='prohibited|authorized|denied|protected|private'):
            run_read_only_query(f'SELECT * FROM {name}', db_path=db, page_request=None)
    source = (Path(__file__).parents[1] / 'storage/alembic/versions/20261222_0137_message_revisions.py').read_text()
    assert classify_migration_source(source).permitted == 'additive'
    assert startup_migration_problem(source) is None
    command.downgrade(cfg, before)
    with engine.begin() as conn:
        assert not conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name LIKE 'message_revision%'").first()
        assert conn.exec_driver_sql('SELECT count(*) FROM messages WHERE id IN (\'old\',\'prior-writer\')').scalar() == 2
    command.upgrade(cfg, 'head')
