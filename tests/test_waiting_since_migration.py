"""A predecessor's waits survive an upgrade and its INSERT OR REPLACE still works afterwards."""
import sqlite3

from alembic import command
import pytest

from storage import matters, migrations


@pytest.mark.no_sqlite_template
def test_old_wait_writer_before_and_after_upgrade_and_rollback(tmp_path):
    path = tmp_path / 'state.sqlite'
    parent, revision = '20261231_0165', '20270102_0168'
    migrations.run_migrations(path, revision=parent)
    script = migrations._script_directory(migrations.alembic_config(path))
    epoch = migrations.declared_compatibility_epoch(script, {parent})
    assert migrations.is_proven_additive_successor({parent}, {revision}, epoch, script=script)
    old = ("INSERT OR REPLACE INTO session_waits(session_id, key, name, message, address, on_session, on_key, on_number, written_at, authority_json, stranger) "
           "VALUES ('sesB', 'cards', 'cards', 'go', 'sesA/signing', 'sesA', 'signing', NULL, ?, NULL, 0)")
    start, later = '2026-12-29T09:00:00.000+00:00', '2026-12-30T09:00:00.000+00:00'
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO session_matters(session_id, key, name, line, set_at, begun_at) VALUES ('sesA', 'signing', 'signing', 'working', ?, ?)", (start, start))
        conn.execute(old, (start,))
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        assert conn.execute(matters.SOMEBODY_WAITS).fetchone()['waiting_since'] == start
        conn.execute('UPDATE session_waits SET waiting_since = ?', (start,))
        conn.execute(old, (later,))
        assert conn.execute('SELECT waiting_since FROM session_waits').fetchone()[0] is None
        assert conn.execute(matters.SOMEBODY_WAITS).fetchone()['waiting_since'] == later
    command.downgrade(migrations.alembic_config(path), parent)
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT message, written_at FROM session_waits').fetchone() == ('go', later)
        conn.execute(old, (start,))
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT written_at, waiting_since FROM session_waits').fetchone() == (start, None)
