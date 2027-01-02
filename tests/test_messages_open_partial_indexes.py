"""0129 must do no work and both released Message index shapes must stay usable."""

from contextlib import closing
from pathlib import Path
import sqlite3

from alembic import command
from alembic.script import ScriptDirectory
import pytest
import sqlalchemy as sa

from scripts import migration_release_guard as guard
from storage import messages_service as service, migrations
from storage.db import create_sqlite_engine
from storage.migration_policy import classify_migration
from storage.models import metadata
from storage.settings_service import upsert_scope
from tests.test_storage_slimming_api import slim_api  # noqa: F401
from tests.test_unread_counts_and_mark_read_perf import _seed_ui_session

pytestmark = pytest.mark.no_sqlite_template
_PARENT = "20261220_0128"
_REVISION = "20261220_0129"
_LEGACY = {"ix_messages_unread_scope", "ix_messages_unread_session", "ix_messages_mark_read"}
_OPEN = {name + "_open" for name in _LEGACY}
_INSERT = (
    "INSERT INTO messages (id, scope_id, session_id, platform, author, type, content_json, metadata_json, "
    "created_at, updated_at, read_at) VALUES (?, ?, ?, 'avibe', 'agent', ?, '{}', '{}', '1', '1', ?)"
)


def _indexes(path):
    with closing(sqlite3.connect(path)) as db:
        return {name: (sql, page) for name, sql, page in db.execute(
            "SELECT name, sql, rootpage FROM sqlite_master WHERE type='index' AND tbl_name='messages'"
        )}


def test_fresh_bootstrap_and_metadata_have_only_legacy_paths(tmp_path: Path):
    path = tmp_path / "fresh.sqlite"
    migrations.run_migrations(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA auto_vacuum").fetchone() == (2,)
        assert db.execute("PRAGMA freelist_count").fetchone() == (0,)
    fresh = tmp_path / "metadata.sqlite"
    engine = create_sqlite_engine(fresh)
    try:
        metadata.create_all(engine)
    finally:
        engine.dispose()
    for db_path in (path, fresh):
        names = _indexes(db_path).keys()
        assert _LEGACY | {"ix_messages_session_created_id"} <= names
        assert _OPEN.isdisjoint(names)


def test_0129_emits_no_sql_in_either_direction(tmp_path: Path):
    path = tmp_path / "upgrade.sqlite"
    migrations.run_migrations(path, revision="20261217_0122")  # 3.2.14
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(_INSERT, ("before", None, None, "result", None))
    migrations.run_migrations(path, revision=_PARENT)
    cfg = migrations.alembic_config(path)
    revision = ScriptDirectory.from_config(cfg).get_revision(_REVISION)
    assert classify_migration(revision.path).permitted == "additive"
    before = _indexes(path)
    assert _OPEN.isdisjoint(before)
    # Count statements, not elapsed time: even a fast in-memory scan is a regression.
    statements = []

    def capture(conn, cursor, sql, *args):
        statements.append(sql)

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", capture)
    try:
        revision.module.upgrade()
        revision.module.downgrade()
        assert statements == []
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", capture)
    decision = migrations.run_migrations(path, revision=_REVISION)
    assert decision.backup_omitted and decision.compatibility_epoch == 4
    assert guard.stamped_revision(path) == _REVISION
    assert _indexes(path) == before
    command.downgrade(cfg, _PARENT)
    assert _indexes(path) == before
    migrations.run_migrations(path)
    retired = {"ix_messages_session_created", "ix_messages_platform_session_created_id"}
    expected_head = {k: v for k, v in before.items() if k not in retired}
    assert _indexes(path) == expected_head
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT id FROM messages").fetchall() == [("before",)]


def test_rc7_message_reads_and_slim_health(tmp_path: Path, request):
    # Start from the actual released graph before slim_api calls ensure_sqlite_state.
    tag = "gh-v3.2.15rc7"
    if tag not in guard.release_tag_names():
        pytest.skip("requires the released rc7 writer")
    tree = tmp_path / "rc7"
    guard._released_tree(tag, tree)
    guard._released_writer(tree, tmp_path, "initialize")
    path = tmp_path / "state/vibe.sqlite"
    assert guard.stamped_revision(path) == _REVISION
    before = _indexes(path)
    assert _OPEN | _LEGACY <= before.keys()
    connect, opened = request.getfixturevalue("slim_api")
    assert opened == path and migrations.background_tables_ready(path)
    with closing(sqlite3.connect(path)) as db:
        assert migrations._compatible_schema_problem(db) is None
    engine = create_sqlite_engine(path)
    try:
        with engine.begin() as conn:
            scope = upsert_scope(conn, "avibe", "project", "p", now="1")
            _seed_ui_session(conn, "s0", scope)
            conn.exec_driver_sql(_INSERT, [(kind, scope, "s0", kind, None) for kind in ("result", "assistant")])
            assert service.unread_summary(conn, platform="avibe") == ({scope: 1}, {"s0": 1})
            assert service.has_unread_for_mark_read(conn, "s0")
            assert service.mark_session_read(conn, "s0") == 2
            assert not service.has_unread_for_mark_read(conn, "s0")
            assert service.unread_summary(conn, platform="avibe") == ({}, {})
    finally:
        engine.dispose()
    response = connect("member")("GET", "/api/storage/slim")
    assert response.status_code == 200 and response.get_json()["state"] == "healthy"
    retired = {"ix_messages_session_created", "ix_messages_platform_session_created_id"}
    expected_head = {k: v for k, v in before.items() if k not in retired}
    assert _indexes(path) == expected_head
