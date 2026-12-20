"""0129 must be optional for both openers, and sufficient without legacy indexes."""

from contextlib import closing
from pathlib import Path
import sqlite3

from alembic import command
import pytest

from storage import messages_service as service, migrations
from storage.db import create_sqlite_engine
from storage.models import metadata
from storage.settings_service import upsert_scope
from tests.test_mark_read_perf import _capture_sql_and_plans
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
        return dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='messages'"))


def test_fresh_open_indexes_leave_no_free_pages(tmp_path: Path):
    path = tmp_path / "fresh.sqlite"
    migrations.run_migrations(path, revision=_REVISION)
    assert _OPEN <= _indexes(path).keys()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA auto_vacuum").fetchone() == (2,)
        assert db.execute("PRAGMA freelist_count").fetchone() == (0,)


def test_open_indexes_round_trip_and_fresh_metadata(tmp_path: Path):
    path = tmp_path / "upgrade.sqlite"
    migrations.run_migrations(path, revision=_PARENT)
    before = _indexes(path)
    assert _LEGACY | {"ix_messages_session_created"} <= before.keys()
    assert _OPEN.isdisjoint(before)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(_INSERT, ("before", None, None, "result", None))

    fresh = tmp_path / "metadata.sqlite"
    engine = create_sqlite_engine(fresh)
    try:
        metadata.create_all(engine)
    finally:
        engine.dispose()
    model = _indexes(fresh)
    expected = before | {name: model[name] for name in _OPEN}
    decision = migrations.run_migrations(path, revision=_REVISION)
    assert decision.backup_omitted and decision.compatibility_epoch == 4
    assert _indexes(path) == expected
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(_INSERT, ("after", None, None, "assistant", None))
        db.execute("UPDATE messages SET read_at='2' WHERE id='before'")
    cfg = migrations.alembic_config(path)
    command.downgrade(cfg, _PARENT)
    assert _indexes(path) == before
    command.upgrade(cfg, _REVISION)
    assert _indexes(path) == expected
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT id, read_at FROM messages ORDER BY id").fetchall() == [("after", None), ("before", "2")]


def _assert_index_only(conn, sql, params, index):
    # Count only messages cursors: visibility also probes agent_sessions.
    roots = dict(conn.exec_driver_sql("SELECT rootpage, name FROM sqlite_master WHERE tbl_name='messages'").all())
    code = conn.exec_driver_sql("EXPLAIN " + sql, params).all()
    opened = [(r[2], roots[r[3]]) for r in code if r[1] == "OpenRead" and r[3] in roots]
    # Some SQLite versions open a deferred table cursor for the cutoff
    # expression but read the expression and tie-break id from the index.
    assert [name for _, name in opened if name != "messages"] == [index], opened
    for cursor, name in opened:
        if name == "messages":
            assert "coalesce(" in sql and any(r[1] == "DeferredSeek" and r[4] == cursor for r in code), code
            assert not any(r[1] in ("Column", "Rowid", "FinishSeek") and r[2] == cursor for r in code), code


@pytest.mark.parametrize("revision, schema", [
    ("20261220_0127", "legacy"), (_PARENT, "legacy"), (_REVISION, "both"), (_REVISION, "partial"),
])
def test_open_message_plans(tmp_path: Path, revision: str, schema: str):
    path = tmp_path / "plans.sqlite"
    migrations.run_migrations(path, revision=revision)
    suffix = "" if schema == "legacy" else "_open"
    scope_index = "ix_messages_unread_scope" + suffix
    session_index = "ix_messages_unread_session" + suffix
    mark_index = "ix_messages_mark_read" + suffix
    engine = create_sqlite_engine(path)
    try:
        with engine.begin() as conn:
            if schema == "partial":
                for name in _LEGACY:
                    conn.exec_driver_sql(f"DROP INDEX {name}")
            scope = upsert_scope(conn, "avibe", "project", "p", now="1")
            for i in range(64):
                session = f"s{i}"
                _seed_ui_session(conn, session, scope)
                # One pending badge and one pending non-badge; batched read history.
                conn.exec_driver_sql(_INSERT, [
                    (f"{session}_{j}", scope, session, "assistant" if j % 2 else "result", "2" if j >= 2 else None)
                    for j in range(32)
                ])

        def check(fn, index, *args, **kwargs):
            result, plans = _capture_sql_and_plans(engine, lambda c: fn(c, *args, **kwargs))
            probes = [(sql, params, steps) for sql, params, steps in plans if "read_at IS NULL" in sql]
            assert probes, plans
            for sql, params, steps in probes:
                assert "messages.author = 'agent' AND messages.read_at IS NULL" in sql, sql
                assert not any("SCAN messages" in s or "TEMP B-TREE" in s for s in steps), steps
                searches = [s for s in steps if s.startswith("SEARCH messages ")]
                assert searches, steps
                if index != mark_index:
                    assert sql.count("messages.type != 'assistant'") == len(searches), sql
                else:
                    assert "messages.type" not in sql
                    if kwargs.get("until_message_id"):
                        assert "<expr><" in searches[0], steps
                if sql.startswith("UPDATE") or "ORDER BY" in sql:
                    assert f"USING INDEX {mark_index} (session_id=? AND author=? AND read_at=?" in searches[0], steps
                    continue
                if "messages.metadata_json" in sql:
                    # The reserved notice arm reads JSON only after a full session seek.
                    notice = searches.pop()
                    prefix = "platform=? AND type=? AND author=? AND read_at=? AND session_id=?"
                    assert f"INDEX {session_index} ({prefix}" in notice, steps
                    if "UNION ALL" not in sql:
                        assert not searches
                        continue
                # Older SQLite may omit the covering label on expression ranges;
                # check the actual cursor reads below even when the label is present.
                assert len(searches) == 1 and f"INDEX {index} (" in searches[0], steps
                if "coalesce(" not in sql:
                    assert "USING COVERING INDEX" in searches[0], steps
                if "UNION ALL" not in sql:
                    with engine.connect() as conn:
                        _assert_index_only(conn, sql, params, index)
            return result

        for analyzed in (False, True):
            if analyzed:
                with engine.begin() as conn:
                    # Use comparable stat1 estimates on builds with or without
                    # STAT4. The limit exceeds the entire fixture.
                    conn.exec_driver_sql("PRAGMA analysis_limit=10000")
                    conn.exec_driver_sql("ANALYZE")
            by_scope = check(service.unread_counts, scope_index, platform="avibe")
            by_session = check(service.unread_counts_by_session, session_index, platform="avibe")
            assert by_scope == {scope: 64}
            assert by_session == {f"s{i}": 1 for i in range(64)}
            assert check(service.unread_summary, scope_index, platform="avibe") == (by_scope, by_session)
            assert check(service.session_unread_summary, session_index, "s0", platform="avibe") == {
                "unread_count": 1, "first_unread_message_id": "s0_0",
            }
            for until, count in ((None, 2), ("s0_0", 1)):
                assert check(service.has_unread_for_mark_read, mark_index, "s0", until_message_id=until)
                assert check(service.mark_session_read, mark_index, "s0", until_message_id=until) == count
    finally:
        engine.dispose()
