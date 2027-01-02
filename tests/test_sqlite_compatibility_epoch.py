"""The bridge is conservative; supported future state opens without old startup writes.

Existing preflight tests only refuse unknown stamps. These cases cover the one
intentional relaxation, all shared openers, and real SQLite crash atomicity.
"""
from __future__ import annotations

from contextlib import closing
import atexit
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading

from alembic import command
from alembic.script import ScriptDirectory
import pytest

from storage import importer, migrations
from storage.background import SQLiteBackgroundTaskStore
from storage.db import create_sqlite_engine, dispose_cached_sqlite_engines
from storage.settings_service import SQLiteSettingsService
from tests._fast_sqlite_fixture import memoize_migration_policy
from tests.test_sqlite_migration_preflight import _snapshot

pytestmark = pytest.mark.no_sqlite_template

_BRIDGE_CACHE_LOCK = threading.Lock()
_BRIDGE_GRAPH_CACHE: dict[tuple[str, Path], Path] = {}
_BRIDGE_DB_CACHE: dict[Path, dict[str, Path]] = {}


@pytest.fixture(scope="module", autouse=True)
def _memoize_migration_policy():
    with memoize_migration_policy():
        yield


def _build_bridge_graph(root: Path) -> Path:
    """Build the artificial epoch-1 bridge alembic directory under *root*.

    The marker-only epoch-2 transition is omitted; epoch-3 schema/lifecycle
    effects remain with its marker held at 1 in this artificial graph. Dropping
    later revisions would leave today's schema absent. Actual breaking behavior
    is exercised separately in test_tool_trace_suppression/test_epoch3_writers.
    This source fixture is not evidence about a published historical binary.
    """
    graph = root / "bridge-alembic"
    shutil.copytree(migrations.alembic_dir(), graph, ignore=shutil.ignore_patterns("__pycache__"))
    script = ScriptDirectory.from_config(migrations.alembic_config(root / "historical.sqlite"))
    from storage.migration_policy import classify_migration

    # This graph models the pre-device representation. Do not execute the
    # guarded seal here or reclassify it as additive; cover it on the real graph.
    from storage.device_migration_target import device_boundary
    cut = device_boundary(script)
    assert cut is not None and classify_migration(Path(cut.path)).permitted == 'breaking'
    for successor in script.iterate_revisions('heads', cut.down_revision):
        (graph / 'versions' / Path(successor.path).name).unlink()
    for revision in script.iterate_revisions(cut.down_revision, "20261108_0083"):
        if revision.revision == "20261114_0089":
            path = graph / "versions" / Path(revision.path).name
            source = path.read_text()
            assert "COMPATIBILITY_EPOCH = 3" in source and "advance_compatibility_epoch(conn, 3)" in source
            path.write_text(source.replace("COMPATIBILITY_EPOCH = 3", "COMPATIBILITY_EPOCH = 1").replace(
                "advance_compatibility_epoch(conn, 3)", "advance_compatibility_epoch(conn, 1)",
            ))
        else:
            assert classify_migration(Path(revision.path)).permitted == "additive"
    omitted = script.get_revision("20261108_0083")
    (graph / "versions" / Path(omitted.path).name).unlink()
    for revision in script.walk_revisions():
        if revision.down_revision == omitted.revision:
            path = graph / "versions" / Path(revision.path).name
            source = path.read_text()
            replacement = source.replace(
                f'down_revision = "{omitted.revision}"', f'down_revision = "{omitted.down_revision}"',
            )
            assert replacement != source
            path.write_text(replacement)
    return graph


def _get_bridge_graph(registry_shape: str) -> Path:
    source_dir = migrations.alembic_dir().resolve()
    key = (registry_shape, source_dir)
    if registry_shape == "installed":
        with _BRIDGE_CACHE_LOCK:
            cached = _BRIDGE_GRAPH_CACHE.get(key)
        if cached is not None and cached.is_dir():
            return cached
    root = Path(tempfile.mkdtemp(prefix="avibe-bridge-alembic-"))
    atexit.register(shutil.rmtree, root, True)
    graph = _build_bridge_graph(root)
    if registry_shape == "installed":
        with _BRIDGE_CACHE_LOCK:
            _BRIDGE_GRAPH_CACHE[key] = graph
    return graph


def _get_bridge_db_templates(graph: Path) -> dict[str, Path]:
    resolved_graph = graph.resolve()
    with _BRIDGE_CACHE_LOCK:
        cached = _BRIDGE_DB_CACHE.get(resolved_graph)
        if cached is not None and cached["head"].is_file() and cached["rev_0075"].is_file():
            return cached
        root = Path(tempfile.mkdtemp(prefix="avibe-bridge-db-"))
        atexit.register(shutil.rmtree, root, True)
        head_dir = root / "head_state"
        head_db = head_dir / "vibe.sqlite"
        rev_0075 = root / "rev_0075.sqlite"

        importer.ensure_sqlite_state(db_path=head_db, state_dir=head_dir)
        dispose_cached_sqlite_engines()
        importer.reset_ensured_sqlite_state()
        with closing(sqlite3.connect(head_db)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        migrations.run_migrations(rev_0075, revision="20261107_0075")
        dispose_cached_sqlite_engines()
        with closing(sqlite3.connect(rev_0075)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        templates = {"head": head_db, "rev_0075": rev_0075}
        _BRIDGE_DB_CACHE[resolved_graph] = templates
        return templates


@pytest.fixture(autouse=True)
def bridge_graph(monkeypatch, registry_shape):
    """Keep bridge/next-epoch fault cases at epoch 1 with the parent model.

    Self-contained fixture signature (no local helper fixture dependencies) so
    sibling modules such as ``tests/test_sqlite_no_copy.py`` can import
    ``bridge_graph`` directly.
    """
    graph = _get_bridge_graph(registry_shape)
    from tests.fixtures.registry_positions import parent_model_for_fault_graph
    parent_model_for_fault_graph(monkeypatch)
    monkeypatch.setattr(migrations, "alembic_dir", lambda: graph)
    importer._installed_schema_revision.cache_clear()
    importer._installed_schema_epoch.cache_clear()
    yield
    importer._installed_schema_revision.cache_clear()
    importer._installed_schema_epoch.cache_clear()


@pytest.fixture
def bridge_db(tmp_path):
    templates = _get_bridge_db_templates(migrations.alembic_dir())
    path = tmp_path / "state" / "vibe.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(templates["head"], path)
    importer.reset_ensured_sqlite_state()
    dispose_cached_sqlite_engines()
    return path


@pytest.fixture
def bridge_rev_0075_db(tmp_path):
    templates = _get_bridge_db_templates(migrations.alembic_dir())
    path = tmp_path / "vibe.sqlite"
    shutil.copy2(templates["rev_0075"], path)
    dispose_cached_sqlite_engines()
    return path


def _future(path, *, epoch="1", stamp="20990101_9999"):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE alembic_version SET version_num = ?", (stamp,))
        conn.execute("UPDATE state_meta SET value_json = ? WHERE key = 'compatibility_epoch'", (epoch,))
    # Model an older executable's new process, not an unsupported live breaking
    # upgrade under a process whose open decision is already cached.
    dispose_cached_sqlite_engines()


def _open(kind, path):
    if kind == "migration":
        return migrations.run_migrations(path)
    if kind == "bootstrap":
        return migrations.initialize_background_tables(path)
    if kind == "readiness":
        return migrations.background_tables_ready(path)
    if kind == "indexes":
        return migrations.ensure_background_indexes(path)
    if kind in {"ensure", "repair"}:
        return getattr(importer, kind + "_sqlite_state")(db_path=path, state_dir=path.parent)
    if kind == "background":
        store = SQLiteBackgroundTaskStore(path)
        store.close()
    elif kind == "settings":
        store = SQLiteSettingsService(path)
        store.engine.dispose()
    else:
        engine = create_sqlite_engine(path, read_only=kind == "read-only")
        engine.dispose()


OPENERS = ["migration", "bootstrap", "readiness", "indexes", "ensure", "repair", "background", "settings", "read-only"]


@pytest.mark.parametrize("kind", OPENERS)
def test_compatible_future_open_has_no_startup_mutation_or_receipt_adoption(bridge_db, kind):
    _future(bridge_db)
    # If old import/repair runs, it will consume these deliberately absent
    # receipts. Compatibility is the release contract, not old import markers.
    with closing(sqlite3.connect(bridge_db)) as conn, conn:
        conn.execute("DELETE FROM state_meta WHERE key != 'compatibility_epoch'")
        conn.execute("ALTER TABLE agents ADD COLUMN future_optional TEXT")
        conn.execute("ALTER TABLE agents ADD COLUMN future_defaulted INTEGER NOT NULL DEFAULT 7")
    before = _snapshot(bridge_db)
    _open(kind, bridge_db)
    assert _snapshot(bridge_db) == before
    assert importer.validated_sqlite_backup_attempt(bridge_db) is None
    # A compatible open is not a read-only store: ordinary old named-column
    # writes continue to work and new-runtime data survives the reopen.
    engine = create_sqlite_engine(bridge_db)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO state_meta(key, value_json, updated_at) VALUES ('old-writer', '{}', '2026-11-08')"
        )
    engine.dispose()
    assert migrations.preflight_database(bridge_db).compatible_open


@pytest.mark.parametrize("kind", OPENERS)
@pytest.mark.parametrize("epoch", ["6", "true", '"1"', "null", "1.0", "-1", "not-json"])
def test_incompatible_epoch_refuses_every_opener_before_mutation(bridge_db, kind, epoch):
    _future(bridge_db, epoch=epoch)
    before = _snapshot(bridge_db)
    if kind == "readiness":
        assert _open(kind, bridge_db) is False
    else:
        with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match="compatibility_epoch"):
            _open(kind, bridge_db)
    assert _snapshot(bridge_db) == before


@pytest.mark.parametrize('kind', OPENERS)
def test_archive_reader_opens_epoch_five_without_restamping(bridge_db, kind):
    _future(bridge_db, epoch='5')
    before = _snapshot(bridge_db)
    assert _open(kind, bridge_db) is not False
    assert _snapshot(bridge_db) == before
    assert migrations.preflight_database(bridge_db).compatibility_epoch == 5


@pytest.mark.parametrize("kind", OPENERS)
def test_epoch_three_future_schema_opens_all_readers_without_startup_mutation(bridge_db, kind):
    """The 3.2.6 bridge understands the combined future representation shape.

    The future writer is not present here: the marker and revision are synthetic,
    while the three reference tables contain representative immutable rows. Every
    opener must compatible-open without importing, repairing, stamping, or writing.
    """
    _future(bridge_db, epoch="3", stamp="20990101_0003")
    with closing(sqlite3.connect(bridge_db)) as conn, conn:
        conn.execute(
            "INSERT INTO session_cache_state(session_id, provider, model, record_json) VALUES (?, ?, ?, ?)",
            ("future-session", "anthropic", "claude-test", '{"version":1,"started_at":110}'),
        )
        conn.execute(
            "INSERT INTO skill_catalogs(digest, entries_json) VALUES (?, ?)",
            ("future-digest", "[]"),
        )
        conn.execute(
            "INSERT INTO vault_audit_access_snapshots(id, snapshot) VALUES (?, ?)",
            (1, '{"version":1,"resources":[]}'),
        )
    before = _snapshot(bridge_db)
    _open(kind, bridge_db)
    assert _snapshot(bridge_db) == before
    decision = migrations.preflight_database(bridge_db)
    assert decision.compatible_open and decision.compatibility_epoch == 3


@pytest.mark.parametrize("kind", OPENERS)
def test_epoch_three_marker_on_epoch_two_head_does_not_enable_writer_epoch(bridge_db, kind):
    """A future marker is accepted only for an unknown exact future revision."""
    current_head = ScriptDirectory.from_config(migrations.alembic_config(bridge_db)).get_current_head()
    _future(bridge_db, epoch="3", stamp=current_head)
    before = _snapshot(bridge_db)
    if kind == "readiness":
        assert _open(kind, bridge_db) is False
    else:
        with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match="compatibility_epoch"):
            _open(kind, bridge_db)
    assert _snapshot(bridge_db) == before


@pytest.mark.parametrize("damage", ["no-marker", "column", "new-required-column", "index", "symbol", "partial", "mixed", "ancestor"])
def test_epoch_does_not_excuse_inconsistent_schema_or_non_exact_stamps(bridge_db, damage):
    _future(bridge_db)
    with closing(sqlite3.connect(bridge_db)) as conn, conn:
        if damage == "no-marker":
            conn.execute("DELETE FROM state_meta WHERE key = 'compatibility_epoch'")
        elif damage == "column":
            conn.execute("ALTER TABLE agents RENAME COLUMN description TO lost_description")
        elif damage == "new-required-column":
            conn.execute("ALTER TABLE auth_codes ADD COLUMN future_required TEXT NOT NULL")
        elif damage == "index":
            conn.execute("DROP INDEX ix_messages_turn_id")
        elif damage in {"symbol", "partial"}:
            conn.execute("UPDATE alembic_version SET version_num = ?", ("head" if damage == "symbol" else "20990101_999",))
        elif damage == "mixed":
            conn.execute("INSERT INTO alembic_version VALUES ('20261108_0076')")
    before = _snapshot(bridge_db)
    with pytest.raises(migrations.IncompatibleDatabaseRevisionError):
        migrations.run_migrations(bridge_db, revision="20261107_0075" if damage == "ancestor" else "head")
    assert _snapshot(bridge_db) == before


def test_bridge_upgrade_keeps_verified_snapshot_and_same_head_does_not_make_another(tmp_path, bridge_rev_0075_db):
    path = bridge_rev_0075_db
    before = _snapshot(path)["database.sql"]
    migrations.run_migrations(path)
    backups = list((tmp_path / "backups").glob("*/vibe.sqlite"))
    assert len(backups) == 1
    assert _snapshot(backups[0])["database.sql"] == before
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone() == ("1",)
    migrations.run_migrations(path)
    assert list((tmp_path / "backups").glob("*/vibe.sqlite")) == backups
    with pytest.raises(RuntimeError, match="restoring discards writes"):
        command.downgrade(migrations.alembic_config(path), "20261107_0075")


@pytest.mark.parametrize("crash", ["before-commit", "after-commit"])
def test_bridge_schema_stamp_and_epoch_survive_process_crash_as_one_commit(tmp_path, bridge_rev_0075_db, crash):
    path = bridge_rev_0075_db
    graph = tmp_path / "alembic"
    shutil.copytree(migrations.alembic_dir(), graph, ignore=shutil.ignore_patterns("__pycache__"))
    bridge = graph / "versions" / "20261108_0076_compatibility_epoch.py"
    source = bridge.read_text()
    # Add real DDL to the bridge in this isolated graph to catch Python's
    # non-transactional legacy DDL behavior, not just rollback of an INSERT.
    bridge.write_text(source.replace(
        "    advance_compatibility_epoch(op.get_bind(), 1)",
        '    op.execute("CREATE TABLE crash_probe(value TEXT)")\n    advance_compatibility_epoch(op.get_bind(), 1)',
    ))
    result = subprocess.run([sys.executable, "-c", """
import os, sys
from pathlib import Path
from sqlalchemy import Engine, event
from storage import migrations
from pytest import MonkeyPatch
from tests.fixtures.registry_positions import parent_model_for_fault_graph
# A new interpreter does not inherit bridge_graph's historical model.
parent_model_for_fault_graph(MonkeyPatch())
migrations.alembic_dir = lambda: Path(sys.argv[2])
def crash_before_commit(conn, cursor, statement, parameters, context, executemany):
    if sys.argv[3] == 'before-commit' and statement.startswith('UPDATE alembic_version SET') and '20261108_0076' in statement:
        os._exit(71)
event.listen(Engine, 'after_cursor_execute', crash_before_commit)
migrations.run_migrations(Path(sys.argv[1]))
os._exit(72)
""", str(path), str(graph), crash], check=False, capture_output=True, text=True)
    assert result.returncode == (71 if crash == "before-commit" else 72), result.stderr
    with closing(sqlite3.connect(path)) as conn:
        epoch = conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone()
        stamp = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        table = conn.execute("SELECT name FROM sqlite_master WHERE name='crash_probe'").fetchone()
    if crash == "before-commit":
        assert (epoch, stamp, table) == (None, ("20261107_0075",), None)
    else:
        current_head = ScriptDirectory.from_config(migrations.alembic_config(path)).get_current_head()
        assert (epoch, stamp, table) == (("1",), (current_head,), ("crash_probe",))


def _next_graph(tmp_path, monkeypatch, body, *, epoch=None):
    graph = tmp_path / "next-alembic"
    shutil.copytree(migrations.alembic_dir(), graph, ignore=shutil.ignore_patterns("__pycache__"))
    config = migrations.alembic_config(tmp_path / "next.sqlite")
    config.set_main_option("script_location", str(graph))
    down_revision = ScriptDirectory.from_config(config).get_current_head()
    (graph / "versions" / "20261109_0077_next.py").write_text(
        "from alembic import op\nimport sqlalchemy as sa\n"
        "revision = '20261109_0077'\n"
        f"down_revision = {down_revision!r}\n"
        "branch_labels = None\ndepends_on = None\nMIGRATION_COMPATIBILITY = 'breaking'\n"
        + (f"COMPATIBILITY_EPOCH = {epoch}\n" if epoch is not None else "")
        + "def upgrade():\n" + body + "\ndef downgrade():\n    pass\n"
    )
    monkeypatch.setattr(migrations, "alembic_dir", lambda: graph)


@pytest.mark.parametrize('registry_shape', ['installed', 'table', 'column'], indirect=True)
def test_known_forward_epoch_upgrade_does_not_require_new_columns_before_migration(bridge_db, tmp_path, monkeypatch):
    from sqlalchemy import Column, String, Table
    from storage.models import metadata

    # New models require a table which a real bridge database cannot yet have.
    # The old preflight compared against these models *before* migrating it.
    old_cfg = migrations.alembic_config(tmp_path / "released.sqlite")
    table = Table("epoch_extension", metadata, Column("value", String))
    try:
        _next_graph(tmp_path, monkeypatch, '    op.create_table("epoch_extension", sa.Column("value", sa.String()))\n')
        # The existing release guard must still be able to construct the old
        # release's graph with today's env.py and models before upgrading it.
        command.upgrade(old_cfg, "head")
        migrations.run_migrations(bridge_db)
        assert migrations.preflight_database(bridge_db).compatibility_epoch == 1
        with closing(sqlite3.connect(bridge_db)) as conn:
            assert conn.execute("SELECT value FROM epoch_extension").fetchall() == []
    finally:
        metadata.remove(table)


@pytest.mark.parametrize("escape", [
    '    op.execute("COMMIT")\n',
    '    with op.get_context().autocommit_block():\n        op.execute("SELECT 1")\n',
    '    op.get_bind().connection.driver_connection.executescript("CREATE TABLE escaped(id INTEGER);")\n',
    '    op.execute("PRAGMA foreign_keys=OFF")\n',
    '    op.drop_table("epoch_parent")\n',
])
def test_new_migrations_cannot_escape_the_schema_stamp_epoch_transaction(bridge_db, tmp_path, monkeypatch, escape):
    with closing(sqlite3.connect(bridge_db)) as conn, conn:
        conn.executescript(
            "CREATE TABLE epoch_parent(id INTEGER PRIMARY KEY);"
            "CREATE TABLE epoch_child(parent_id INTEGER REFERENCES epoch_parent(id) ON DELETE CASCADE);"
            "INSERT INTO epoch_parent VALUES (1); INSERT INTO epoch_child VALUES (1);"
        )
    _next_graph(tmp_path, monkeypatch, '    op.execute("CREATE TABLE atomic_probe(id INTEGER)")\n' + escape)
    before = _snapshot(bridge_db)["database.sql"]
    with pytest.raises(Exception, match="not authorized"):
        migrations.run_migrations(bridge_db)
    assert _snapshot(bridge_db)["database.sql"] == before


@pytest.mark.parametrize("declared, written", [(2, 1), (None, 2), (6, 6)])
def test_epoch_mismatch_or_unsupported_target_rolls_back_before_commit(bridge_db, tmp_path, monkeypatch, declared, written):
    _next_graph(
        tmp_path, monkeypatch,
        f'    op.execute("UPDATE state_meta SET value_json = \'{written}\' WHERE key = \'compatibility_epoch\'")\n',
        epoch=declared,
    )
    before = _snapshot(bridge_db)["database.sql"]
    with pytest.raises((RuntimeError, ValueError), match="compatibility_epoch"):
        migrations.run_migrations(bridge_db)
    assert _snapshot(bridge_db)["database.sql"] == before


@pytest.mark.parametrize("intermediate", [False, True])
@pytest.mark.parametrize("mutation", ["annotation", "default", "namespace", "inside-upgrade"])
def test_mutable_python_epoch_cannot_weaken_any_revision_commit(bridge_db, tmp_path, monkeypatch, mutation, intermediate):
    with closing(sqlite3.connect(bridge_db)) as conn, conn:
        conn.execute("CREATE TABLE epoch_probe(value TEXT)")
        conn.execute("INSERT INTO epoch_probe VALUES ('before')")
    body = (
        '    op.create_index("uq_epoch_probe", "epoch_probe", ["value"], unique=True)\n'
        '    from storage.compatibility import advance_compatibility_epoch\n'
        '    advance_compatibility_epoch(op.get_bind(), COMPATIBILITY_EPOCH)\n'
    )
    if mutation == "inside-upgrade":
        body = '    globals()["COMPATIBILITY_EPOCH"] = 1\n' + body
    _next_graph(tmp_path, monkeypatch, body, epoch=2)
    version = migrations.alembic_dir() / "versions" / "20261109_0077_next.py"
    source = version.read_text()
    if mutation == "annotation":
        source = source.replace("COMPATIBILITY_EPOCH = 2", 'COMPATIBILITY_EPOCH: globals().__setitem__("COMPATIBILITY_EPOCH", 1) = 2')
        # Python 3.14 defers annotation evaluation; force the same mutation in
        # that interpreter while retaining the eager 3.10-3.13 reproduction.
        source += '\nglobals().get("__annotate__", lambda _format: None)(1)\n'
    elif mutation == "default":
        source += '\ndef helper(unused=globals().__setitem__("COMPATIBILITY_EPOCH", 1)):\n    pass\n'
    elif mutation == "namespace":
        source += '\nglobals().update(COMPATIBILITY_EPOCH=1)\n'
    version.write_text(source)
    if intermediate:
        (version.parent / "20261110_0078_after.py").write_text(
            "from alembic import op\nrevision = '20261110_0078'\ndown_revision = '20261109_0077'\n"
            "MIGRATION_COMPATIBILITY = 'additive'\ndef upgrade():\n"
            '    op.create_index("ix_after_probe", "epoch_probe", ["value"])\n'
        )
    before = _snapshot(bridge_db)["database.sql"]
    with pytest.raises(RuntimeError, match="compatibility_epoch does not match"):
        migrations.run_migrations(bridge_db)
    assert _snapshot(bridge_db)["database.sql"] == before
    # The old write contract still works; even an intermediate restrictive
    # migration did not commit under the old epoch before a later head failed.
    with closing(sqlite3.connect(bridge_db)) as conn, conn:
        conn.execute("INSERT INTO epoch_probe VALUES ('before')")


def test_sqlite_busy_is_not_misdiagnosed_as_an_incompatible_epoch(bridge_db, monkeypatch):
    from sqlalchemy.exc import OperationalError

    dispose_cached_sqlite_engines()
    connect = sqlite3.connect
    with closing(connect(bridge_db)) as writer:
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("BEGIN EXCLUSIVE")
        monkeypatch.setattr(migrations.sqlite3, "connect", lambda *args, **kw: connect(*args, **{**kw, "timeout": 0.01}))
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            migrations.preflight_database(bridge_db)
        with pytest.raises(OperationalError, match="locked"):
            create_sqlite_engine(bridge_db)
        writer.rollback()


@pytest.mark.parametrize("epoch", ["2", "true", "null", '"1"'])
def test_same_head_fast_probe_cannot_bypass_epoch_refusal(bridge_db, epoch):
    current_head = ScriptDirectory.from_config(migrations.alembic_config(bridge_db)).get_current_head()
    _future(bridge_db, stamp=current_head, epoch=epoch)
    assert not importer.probe_current_sqlite_state(bridge_db)
    before = _snapshot(bridge_db)
    with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match="compatibility_epoch"):
        importer.ensure_sqlite_state(db_path=bridge_db, state_dir=bridge_db.parent)
    assert _snapshot(bridge_db) == before
