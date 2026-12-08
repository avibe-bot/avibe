"""Current-head unpaired homes must pass the read-only fast probe without repair.

Fresh unpaired homes (and template-cloned isolated homes) deliberately leave
``LEGACY_DEFERRED_CONTEXT_MIGRATION_KEY`` absent so first pairing can still bind
legacy deferred snapshots. When core receipts are valid, the selected home is
unpaired (either absent or unpaired config.json), and no unbound deferred
snapshots exist, startup must prove readiness read-only without taking the
migration lock or bootstrapping a SQLAlchemy engine. Every unproven condition
must still fail closed into ``repair_sqlite_state()``.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest

from config import paths
from config.v2_config import V2Config
from storage import importer, resource_access_service as resources
from storage.db import create_sqlite_engine
from storage.message_deliveries import enqueue_queued
from storage.lock import migration_lock_path_for
from storage.models import agent_sessions

pytestmark = pytest.mark.no_sqlite_template

_LEGACY_METADATA = {
    "resource_user_context": {
        "sub": "fixture-editor",
        "vibe_instance_role": "editor",
        "vibe_instance_id": "fixture-instance",
        "vibe_instance_access_source": "email",
        "claims_issued_at": 1_700_000_000,
    }
}


@pytest.fixture
def current_unpaired_home(tmp_path: Path, monkeypatch, sqlite_db_factory) -> Path:
    """A current-head default home DB with valid core receipts and absent deferred marker."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    db = sqlite_db_factory(paths.get_sqlite_state_path())
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        assert (
            conn.execute(
                "SELECT value_json FROM state_meta WHERE key = ?",
                (resources.LEGACY_DEFERRED_CONTEXT_MIGRATION_KEY,),
            ).fetchone()
            is None
        )
    importer.reset_ensured_sqlite_state()
    return db


@pytest.mark.parametrize("with_config", [False, True], ids=["missing-config", "unpaired-config"])
def test_unpaired_home_fast_probe_is_read_only_and_preserves_first_pairing(
    current_unpaired_home: Path,
    monkeypatch,
    hold_migration_lock_elsewhere,
    with_config: bool,
) -> None:
    from vibe.remote_access import _transition_instance_binding

    db = current_unpaired_home
    if with_config:
        V2Config.default().save()
    else:
        assert not paths.get_config_path().exists()

    def forbidden(*args, **kwargs):
        pytest.fail("unpaired fast-probe entered the write-capable repair path")

    statements: list[str] = []
    connect = sqlite3.connect

    def read_only_connect(database, *args, **kwargs):
        assert str(database).endswith("?mode=ro")
        assert kwargs["uri"] is True
        assert kwargs["timeout"] == 0
        conn = connect(database, *args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    outcome: list[importer.MigrationImportReport] = []
    errors: list[BaseException] = []

    def initialize() -> None:
        try:
            outcome.append(importer.ensure_sqlite_state(db_path=db, state_dir=db.parent))
        except BaseException as exc:
            errors.append(exc)

    with monkeypatch.context() as scoped:
        for name in (
            "MigrationFileLock",
            "run_migrations",
            "create_sqlite_engine",
            "repair_sqlite_state",
            "begin_sqlite_backup_validation",
            "complete_sqlite_backup_validation",
            "prune_state_backups",
        ):
            scoped.setattr(importer, name, forbidden)
        with closing(connect(db)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            scoped.setattr(importer.sqlite3, "connect", read_only_connect)
            with hold_migration_lock_elsewhere(migration_lock_path_for(db)):
                worker = threading.Thread(target=initialize, daemon=True)
                worker.start()
                worker.join(10)
                assert not worker.is_alive(), "unpaired fast-probe waited for migration lock"
            writer.rollback()

    assert errors == []
    assert len(outcome) == 1
    assert outcome[0].db_path == db
    assert outcome[0].imported is False
    assert outcome[0].counts == {}
    assert not any(sql.startswith(("BEGIN", "COMMIT")) for sql in statements)

    with closing(connect(db)) as conn:
        for table in ("run_definitions", "agent_runs", "message_deliveries"):
            query = next(sql for sql in statements if f"FROM {table} INDEXED BY" in sql)
            plan = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {query}")]
            assert any(f"SEARCH {table} USING INDEX" in step for step in plan)
        assert (
            conn.execute(
                "SELECT value_json FROM state_meta WHERE key = ?",
                (resources.LEGACY_DEFERRED_CONTEXT_MIGRATION_KEY,),
            ).fetchone()
            is None
        )

    # First pairing in the same process must still bind a legacy snapshot and seal work.
    with closing(connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO run_definitions(id, definition_type, enabled, metadata_json, created_at, updated_at) "
            "VALUES ('legacy', 'scheduled', 1, ?, 'now', 'now')",
            (json.dumps(_LEGACY_METADATA),),
        )
    config = V2Config.default()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.instance_id = "fixture-instance"
    cloud.instance_kind = "personal"
    cloud.instance_secret = "synthetic-secret"
    config.save()
    assert _transition_instance_binding(instance_id=cloud.instance_id, instance_kind=cloud.instance_kind)["ready"]
    with closing(connect(db)) as conn:
        assert importer.completed_sqlite_imports(conn)
        (payload,) = conn.execute("SELECT metadata_json FROM run_definitions WHERE id = 'legacy'").fetchone()
        assert json.loads(payload)["resource_user_context"]["vibe_instance_kind"] == "personal"


@pytest.mark.parametrize(
    "reason",
    [
        "non_default_path",
        "paired_ready",
        "paired_partial",
        "corrupt_config",
        "unbound_definition_snapshot",
        "unbound_run_snapshot",
        "unbound_delivery_snapshot",
        "malformed_snapshot_json",
        "missing_required_index",
        "missing_provision_receipt",
    ],
)
def test_unpaired_fast_probe_fails_closed_for_unproven_state(
    current_unpaired_home: Path,
    tmp_path: Path,
    monkeypatch,
    sqlite_db_factory,
    reason: str,
) -> None:
    db = current_unpaired_home
    if reason == "non_default_path":
        V2Config.default().save()
        db = sqlite_db_factory(tmp_path / "other" / "vibe.sqlite")
    elif reason == "paired_ready":
        config = V2Config.default()
        cloud = config.remote_access.vibe_cloud
        cloud.enabled = True
        cloud.instance_id = "fixture-instance"
        cloud.instance_kind = "personal"
        cloud.instance_secret = "synthetic-secret"
        config.save()
    elif reason == "paired_partial":
        config = V2Config.default()
        config.remote_access.vibe_cloud.instance_id = "fixture-instance"
        config.save()
    elif reason == "corrupt_config":
        cfg_path = paths.get_config_path()
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text("{broken", encoding="utf-8")
    elif reason == "unbound_definition_snapshot":
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                "INSERT INTO run_definitions(id, definition_type, enabled, metadata_json, created_at, updated_at) "
                "VALUES ('legacy-def', 'scheduled', 1, ?, 'now', 'now')",
                (json.dumps(_LEGACY_METADATA),),
            )
    elif reason == "unbound_run_snapshot":
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                "INSERT INTO agent_runs(id, run_type, status, metadata_json, created_at, updated_at) "
                "VALUES ('legacy-run', 'hook_send', 'pending', ?, 'now', 'now')",
                (json.dumps(_LEGACY_METADATA),),
            )
    elif reason == "unbound_delivery_snapshot":
        engine = create_sqlite_engine(db)
        try:
            with engine.begin() as conn:
                conn.execute(
                    agent_sessions.insert().values(
                        id="ses-legacy",
                        agent_backend="codex",
                        agent_variant="default",
                        session_anchor="anchor-legacy",
                        native_session_id="native-legacy",
                        status="active",
                        metadata_json="{}",
                        created_at="now",
                        updated_at="now",
                    )
                )
                enqueue_queued(
                    conn,
                    scope_id=None,
                    session_id="ses-legacy",
                    text="queued",
                    metadata=_LEGACY_METADATA,
                    now="2026-08-20T00:00:00Z",
                )
        finally:
            engine.dispose()
    elif reason == "malformed_snapshot_json":
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                "INSERT INTO run_definitions(id, definition_type, enabled, metadata_json, created_at, updated_at) "
                "VALUES ('bad-json', 'scheduled', 1, '{not-json', 'now', 'now')"
            )
    elif reason == "missing_required_index":
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DROP INDEX ix_message_deliveries_recovery_owner")
    elif reason == "missing_provision_receipt":
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DELETE FROM state_meta WHERE key = ?", (importer.PROVISION_EXPIRY_MARKER,))

    config_files_before = set(paths.get_config_dir().rglob("*")) if paths.get_config_dir().exists() else set()
    assert importer.probe_current_sqlite_state(db) is False
    config_files_after = set(paths.get_config_dir().rglob("*")) if paths.get_config_dir().exists() else set()
    assert config_files_after == config_files_before

    class RepairRequired(Exception):
        pass

    def require_repair(**kwargs):
        raise RepairRequired

    monkeypatch.setattr(importer, "repair_sqlite_state", require_repair)
    with pytest.raises(RepairRequired):
        importer.ensure_sqlite_state(db_path=db, state_dir=db.parent)


def test_upgrade_copy_waiver_still_rejects_missing_config(current_unpaired_home: Path) -> None:
    """Missing config.json never waives an additive upgrade rollback copy."""
    db = current_unpaired_home
    assert not paths.get_config_path().exists()
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0)) as conn:
        assert resources.unpaired_deferred_import_is_noop(conn, db) is False
        assert importer.completed_sqlite_imports(conn, additive_upgrade_db=db) is False
        assert resources.unpaired_deferred_import_is_noop(conn, db, allow_missing_config=True) is True
