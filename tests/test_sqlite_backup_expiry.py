from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from storage import backups, migrations
from storage.importer import ensure_sqlite_state
from storage.lock import MigrationFileLock, migration_lock_path_for
from storage.migrations import run_migrations
from tests.fixtures.post_cut_graph import NEXT, successor  # noqa: F401


START = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)
READY = START + timedelta(seconds=20)
EXPIRES = READY + timedelta(hours=72)


# Use known pre-bridge revisions for the restore admission checks. The
# lifecycle tests exercise their own notes table, not the device migration.
OLD_REVISION = "20260806_0047"
NEW_REVISION = "20260811_0051"


def _database(tmp_path: Path, *, directory: str = "donn\u00e9es") -> Path:
    target = tmp_path / directory / "vibe.sqlite"
    target.parent.mkdir(exist_ok=True)
    with sqlite3.connect(target) as connection:
        connection.execute("create table alembic_version (version_num text primary key)")
        connection.execute("insert into alembic_version values (?)", (OLD_REVISION,))
        connection.execute("create table notes (body text)")
        connection.execute("insert into notes values (?)", ("caf\u00e9",))
    return target


def _attempt(db_path: Path, *, phase: str = "ready", now: datetime = START, revision: str = NEW_REVISION) -> Path:
    backup = backups.create_sqlite_migration_backup(db_path, to_revisions={revision}, now=now)
    attempt = backups.begin_sqlite_backup_migration(db_path, backup)
    if phase == "migrating":
        return backup
    with sqlite3.connect(db_path) as connection:
        connection.execute("update alembic_version set version_num = ?", (revision,))
    backups.complete_sqlite_backup_migration(db_path, attempt, now=now)
    if phase == "migrated":
        return backup
    assert backups.begin_sqlite_backup_validation(db_path) == attempt
    if phase == "validating":
        return backup
    backups.complete_sqlite_backup_validation(db_path, attempt, now=now + timedelta(seconds=10))
    if phase == "validated":
        return backup
    assert backups.confirm_sqlite_backup_readiness(
        db_path, attempt_id=attempt, expected_revisions={revision}, now=now + timedelta(seconds=20)
    )
    return backup


def _manifest(backup: Path) -> dict:
    return json.loads((backup / "manifest.json").read_text(encoding="utf-8"))


def _write_manifest(backup: Path, manifest: dict) -> None:
    (backup / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


@pytest.mark.parametrize(
    ("moment", "deleted"),
    [
        (EXPIRES - timedelta(microseconds=1), False),
        (EXPIRES, True),
        (EXPIRES + timedelta(days=10), True),
        (EXPIRES.astimezone(timezone(timedelta(hours=8))), True),
    ],
)
def test_expiry_boundary_can_remove_the_last_backup(tmp_path, moment, deleted):
    db_path = _database(tmp_path)
    backup = _attempt(db_path)

    result = backups.expire_sqlite_migration_backups(db_path, now=moment)

    assert backup.exists() is not deleted
    assert result["removed"] == ([backup.name] if deleted else [])
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("select body from notes").fetchall() == [("caf\u00e9",)]
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES + timedelta(days=30))["removed"] == (
        [backup.name] if not deleted else []
    )


def test_restart_does_not_reset_ready_time(tmp_path):
    db_path = _database(tmp_path)
    backup = _attempt(db_path)
    before = _manifest(backup)

    assert not backups.confirm_sqlite_backup_readiness(
        db_path, attempt_id=before["expiry_lifecycle"]["attempt_id"],
        expected_revisions={NEW_REVISION}, now=READY + timedelta(days=2)
    )
    assert _manifest(backup) == before
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES)["removed"] == [backup.name]


def test_count_limit_and_age_expiry_apply_independently(tmp_path):
    db_path = _database(tmp_path)
    copies = [
        _attempt(db_path, now=START + timedelta(hours=index), revision=f"new-{index}")
        for index in range(backups.SQLITE_BACKUP_RETENTION + 2)
    ]
    surviving = [backup for backup in copies if backup.exists()]
    assert surviving == copies[-backups.SQLITE_BACKUP_RETENTION:]
    assert backups.expire_sqlite_migration_backups(db_path, now=READY + timedelta(hours=5))["removed"] == []
    result = backups.expire_sqlite_migration_backups(db_path, now=EXPIRES + timedelta(hours=5))
    assert set(result["removed"]) == {backup.name for backup in surviving}
    assert not any(backup.exists() for backup in copies)


@pytest.mark.parametrize("phase", ["migrating", "migrated", "validating", "validated"])
def test_unconfirmed_attempt_never_expires_by_age(tmp_path, phase):
    db_path = _database(tmp_path)
    backup = _attempt(db_path, phase=phase)

    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES + timedelta(days=90)) == {
        "status": "unconfirmed",
        "removed": [],
    }
    assert backup.exists()


def test_service_with_unrelated_target_cannot_confirm_attempt(tmp_path):
    db_path = _database(tmp_path)
    backup = _attempt(db_path, phase="validated")
    assert not backups.confirm_sqlite_backup_readiness(
        db_path, attempt_id=_manifest(backup)["expiry_lifecycle"]["attempt_id"],
        expected_revisions={"unrelated"}, now=READY
    )
    assert _manifest(backup)["expiry_lifecycle"]["phase"] == "validated"


def test_readiness_cannot_adopt_a_later_attempt_with_the_same_revisions(tmp_path):
    db_path = _database(tmp_path)
    earlier = _attempt(db_path, phase="validated")
    previous_attempt = _manifest(earlier)["expiry_lifecycle"]["attempt_id"]
    later = _attempt(db_path, phase="validated", now=START + timedelta(days=1))

    assert not backups.confirm_sqlite_backup_readiness(
        db_path, attempt_id=previous_attempt, expected_revisions={NEW_REVISION}
    )
    assert _manifest(later)["expiry_lifecycle"]["phase"] == "validated"


def test_new_unconfirmed_attempt_fences_older_expired_backups(tmp_path):
    db_path = _database(tmp_path)
    old = _attempt(db_path)
    newer = backups.create_sqlite_migration_backup(
        db_path, to_revisions={"future"}, now=READY + timedelta(days=4)
    )
    backups.begin_sqlite_backup_migration(db_path, newer)
    # Simulate a migration that committed partial data, but did not advance its stamp.
    with sqlite3.connect(db_path) as connection:
        connection.execute("insert into notes values ('partial change')")

    result = backups.expire_sqlite_migration_backups(db_path, now=EXPIRES + timedelta(days=1))

    assert result["status"] == "unconfirmed"
    assert old.exists() and newer.exists()
    assert not backups.confirm_sqlite_backup_readiness(
        db_path, attempt_id=_manifest(old)["expiry_lifecycle"]["attempt_id"],
        expected_revisions={NEW_REVISION}, now=EXPIRES
    )


def test_failed_metadata_publication_cannot_leave_old_expiry_authority(monkeypatch, tmp_path):
    db_path = _database(tmp_path)
    old = _attempt(db_path)
    newer = backups.create_sqlite_migration_backup(db_path, to_revisions={"future"})
    real_write = backups._write_backup_metadata

    def fail_manifest(path, payload):
        if path == newer / "manifest.json":
            raise OSError("disk full")
        real_write(path, payload)

    monkeypatch.setattr(backups, "_write_backup_metadata", fail_manifest)
    with pytest.raises(OSError, match="disk full"):
        backups.begin_sqlite_backup_migration(db_path, newer)
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES)["status"] == "unconfirmed"
    assert old.exists()


def test_partial_readiness_receipt_is_not_repaired_by_guessing(monkeypatch, tmp_path):
    db_path = _database(tmp_path)
    backup = _attempt(db_path, phase="validated")
    real_write = backups._write_backup_metadata

    def fail_record(path, payload):
        if path == backups._lifecycle_path(db_path):
            raise OSError("disk full")
        real_write(path, payload)

    monkeypatch.setattr(backups, "_write_backup_metadata", fail_record)
    with pytest.raises(OSError, match="disk full"):
        backups.confirm_sqlite_backup_readiness(
            db_path, attempt_id=_manifest(backup)["expiry_lifecycle"]["attempt_id"],
            expected_revisions={NEW_REVISION}, now=READY
        )
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES)["status"] == "unconfirmed"
    assert backup.exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", 2),
        ("schema_version", True),
        ("attempt_id", "invalid"),
        ("phase", "restored"),
        ("phase", []),
        ("phase", {}),
        ("database", "/unrelated/vibe.sqlite"),
        ("database_identity", [False, True]),
        ("backup_name", "../another"),
        ("migration_completed_at", None),
        ("migration_completed_at", "not-a-date"),
        ("validated_at", "2026-09-28T11:59:00+00:00"),
        ("ready_at", "2026-09-28T12:00:20"),
        ("ready_at", "2099-01-01T00:00:00Z"),
        ("ready_at", "2026-09-28T12:00:00Z"),
    ],
)
def test_malformed_expiry_evidence_is_not_deletion_authority(tmp_path, field, value):
    db_path = _database(tmp_path)
    backup = _attempt(db_path)
    manifest = _manifest(backup)
    manifest["expiry_lifecycle"][field] = value
    _write_manifest(backup, manifest)

    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES)["removed"] == []
    assert backup.exists()


@pytest.mark.parametrize("payload", [b"\xff", b'{"phase": []}', b'{"phase": {}}'])
def test_unreadable_or_malformed_sidecar_does_not_block_database_use(tmp_path, payload):
    db_path = _database(tmp_path)
    backup = _attempt(db_path)
    backups._lifecycle_path(db_path).write_bytes(payload)

    assert backups.begin_sqlite_backup_validation(db_path) is None
    assert not backups.confirm_sqlite_backup_readiness(
        db_path, attempt_id=_manifest(backup)["expiry_lifecycle"]["attempt_id"], expected_revisions={NEW_REVISION}
    )
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES)["status"] == "unconfirmed"
    assert backup.exists()


def test_unknown_legacy_json_and_manual_files_are_not_age_expired(tmp_path):
    db_path = _database(tmp_path)
    ready = _attempt(db_path)
    legacy = backups.create_sqlite_migration_backup(db_path, now=START - timedelta(days=300))
    root = ready.parent
    manual = root / "manual-keep.sqlite"
    manual.write_text("user data", encoding="utf-8")
    json_backup = root / "sqlite-state-migration-20260101T000000Z"
    json_backup.mkdir()
    (json_backup / "manifest.json").write_text(
        json.dumps({"created_at": "2026-01-01T00:00:00Z", "files": {}}), encoding="utf-8"
    )

    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES)["removed"] == [ready.name]
    assert legacy.exists()
    assert manual.read_text(encoding="utf-8") == "user data"
    assert json_backup.exists()


@pytest.mark.parametrize("extra_name", [backups.REPLACED_DATABASE_NAME, "operator-notes.txt"])
def test_user_added_or_displaced_content_is_not_age_expired(tmp_path, extra_name):
    db_path = _database(tmp_path)
    backup = _attempt(db_path)
    extra = backup / extra_name
    extra.write_text("not temporary", encoding="utf-8")
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES)["removed"] == []
    assert extra.read_text(encoding="utf-8") == "not temporary"


def test_symlink_backup_root_is_not_traversed(tmp_path):
    db_path = _database(tmp_path)
    backup = _attempt(db_path)
    actual_root = tmp_path / "external"
    backup.parent.rename(actual_root)
    backup.parent.symlink_to(actual_root, target_is_directory=True)
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES)["removed"] == []
    assert (actual_root / backup.name).exists()


@pytest.mark.parametrize("publication_evidence", [None, "browser-publication.json", "browser-publication-v2.json", "browser-channel-key.json"])
def test_restore_revokes_all_prior_expiry_and_preserves_displaced_writes(restore_state_dir, publication_evidence):
    from storage import browser_publication

    db_path = _database(restore_state_dir, directory=".")
    old = _attempt(db_path)
    latest = _attempt(db_path, now=START + timedelta(days=1))
    with sqlite3.connect(db_path) as connection:
        connection.execute("insert into notes values ('after backup')")
    if publication_evidence:
        db_path.with_name(publication_evidence).write_text("prior browser registration", encoding="utf-8")

    displaced = backups.restore_sqlite_backup(old, db_path)

    assert displaced is not None
    assert browser_publication._restore_path(db_path).is_file() == (publication_evidence is not None)
    with sqlite3.connect(displaced) as connection:
        assert connection.execute("select body from notes where body = 'after backup'").fetchone()
    assert _manifest(old)["expiry_lifecycle"]["phase"] == "restored"
    assert _manifest(latest)["expiry_lifecycle"]["phase"] == "restored"
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES + timedelta(days=10))["removed"] == []
    assert not backups.confirm_sqlite_backup_readiness(
        db_path, attempt_id=_manifest(old)["expiry_lifecycle"]["attempt_id"], expected_revisions={OLD_REVISION}
    )


@pytest.mark.no_sqlite_template
def test_restore_without_prior_browser_publication_allows_first_enable(restore_state_dir, monkeypatch):
    import main as service

    from core import device_channel_release
    from storage import browser_publication
    from tests.ui_server_test_helpers import _save_config, csrf_headers
    from vibe import browser_channel_setting as setting, runtime, ui_server

    db_path = restore_state_dir / "vibe.sqlite"
    run_migrations(db_path, revision=OLD_REVISION)
    backup = _attempt(db_path)
    assert backups.restore_sqlite_backup(backup, db_path) is not None
    assert not browser_publication._restore_path(db_path).exists()

    runtime.acquire_service_instance_lock()
    try:
        service.prepare_sqlite_state(SimpleNamespace(platform="avibe"))
    finally:
        runtime.release_service_instance_lock()
    _save_config(restore_state_dir.parent, paired=True)
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", None)
    device_channel_release.configure_browser_channel_at_startup()
    client = ui_server.app.test_client()
    saved = client.put("/api/settings/browser-extension", json={"enabled": True}, headers=csrf_headers(client))
    assert saved.status_code == 200 and saved.get_json()["activation"] == "restart_required"
    assert "blocked" not in saved.get_json()
    device_channel_release.configure_browser_channel_at_startup()
    assert device_channel_release.start_browser_controller() is not None
    assert setting.read_settings().blocked == "publication_pairing_verifying"
    journal = browser_publication._read()
    assert journal.proposed is None and journal.ack is None and journal.put is None


def test_browser_restore_marker_failure_cleans_staging_without_replacing_database(restore_state_dir, monkeypatch):
    from storage import browser_publication

    db_path = _database(restore_state_dir, directory=".")
    backup = _attempt(db_path)
    db_path.with_name("browser-channel-key.json").write_text("prior browser registration", encoding="utf-8")
    source = backup / "vibe.sqlite"
    before = db_path.read_bytes(), source.read_bytes()

    def refuse_marker(path, _data, *, require_directory_sync):
        assert require_directory_sync and path == browser_publication._restore_path(db_path)
        raise OSError("browser restore marker disk full")

    monkeypatch.setattr(browser_publication, "write_atomic", refuse_marker)
    with pytest.raises(OSError, match="browser restore marker disk full"):
        backups.restore_sqlite_backup(backup, db_path)
    assert (db_path.read_bytes(), source.read_bytes()) == before
    assert not list(db_path.parent.glob(f"{db_path.name}.restoring*"))
    assert not (backup / backups.REPLACED_DATABASE_NAME).exists()


@pytest.mark.parametrize(('side', 'reason'), [
    ('incoming', 'unknown-revision'), ('incoming', 'partial-cut-evidence'), ('live', 'partial-cut-evidence'),
    ('incoming', 'receipt-only'), ('live', 'receipt-only'),
])
def test_restore_phase_refusal_holds_expiry_without_promoting(restore_state_dir, side, reason):
    from contextlib import closing
    from storage.migrations import IncompatibleDatabaseRevisionError

    db = _database(restore_state_dir, directory=".")
    backup = _attempt(db)
    source = backup / "vibe.sqlite"
    with closing(sqlite3.connect(db if side == "live" else source)) as conn:
        if reason == "unknown-revision":
            conn.execute("UPDATE alembic_version SET version_num='unknown'")
        elif reason == 'receipt-only':
            from storage.device_cutover import PHASE_KEY
            conn.execute('CREATE TABLE state_meta(key TEXT PRIMARY KEY, value_json TEXT)')
            conn.execute('INSERT INTO state_meta VALUES (?, ?)', (PHASE_KEY, '{}'))
        else:
            conn.execute("CREATE TABLE device_sealed_system_schedule_attempts (id INTEGER)")
        conn.commit()
    before = db.read_bytes(), source.read_bytes()
    with pytest.raises(IncompatibleDatabaseRevisionError):
        backups.restore_sqlite_backup(backup, db)
    assert (db.read_bytes(), source.read_bytes()) == before
    assert not (backup / backups.REPLACED_DATABASE_NAME).exists()
    assert _manifest(backup)["expiry_lifecycle"]["phase"] == "restoring"
    assert backups.expire_sqlite_migration_backups(db, now=EXPIRES)["removed"] == []
    assert source.is_file()


def test_failed_restore_does_not_keep_an_old_expiry_clock(monkeypatch, restore_state_dir):
    db_path = _database(restore_state_dir, directory=".")
    backup = _attempt(db_path)

    def fail_swap(*args, **kwargs):
        raise OSError("restore failed")

    monkeypatch.setattr(backups, "_swap_live_database", fail_swap)
    with pytest.raises(OSError, match="restore failed"):
        backups.restore_sqlite_backup(backup, db_path)
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES)["status"] == "unconfirmed"
    assert backup.exists()


@pytest.mark.parametrize("phase", ["migrating", "validating"])
@pytest.mark.parametrize("wrong_revision", [False, True])
def test_lifecycle_completion_checks_target_without_full_scan(tmp_path, monkeypatch, phase, wrong_revision):
    # Expiry still needs an exact target and completed phases, not repeated
    # physical scans of the live DB. Existing phase tests do not bound I/O.
    db_path = _database(tmp_path)
    backup = _attempt(db_path, phase=phase)
    attempt = _manifest(backup)["expiry_lifecycle"]["attempt_id"]
    with sqlite3.connect(db_path) as conn:
        conn.execute("update alembic_version set version_num = ?", ("wrong" if wrong_revision else NEW_REVISION,))
    connect = sqlite3.connect
    checks = []

    def no_scan_connect(*args, **kwargs):
        conn = connect(*args, **kwargs)

        def authorize(action, first, second, *_):
            if action == sqlite3.SQLITE_PRAGMA and first.lower() in {"quick_check", "integrity_check"}:
                checks.append(first)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(authorize)
        return conn

    monkeypatch.setattr(backups.sqlite3, "connect", no_scan_connect)
    complete = backups.complete_sqlite_backup_migration if phase == "migrating" else backups.complete_sqlite_backup_validation
    if wrong_revision:
        with pytest.raises(sqlite3.DatabaseError, match="recorded target revisions"):
            complete(db_path, attempt)
        assert _manifest(backup)["expiry_lifecycle"]["phase"] == phase
    else:
        complete(db_path, attempt)
        assert _manifest(backup)["expiry_lifecycle"]["phase"] == ("migrated" if phase == "migrating" else "validated")
    assert checks == []


@pytest.mark.parametrize("corrupt", [False, True])
def test_restore_records_fresh_verification_without_reauthorizing_expiry(restore_state_dir, monkeypatch, corrupt):
    # A prior pass is not permanent restore permission. Recheck the actual staged
    # copy, persist this result, and retain all evidence on either outcome.
    db_path = _database(restore_state_dir, directory=".")
    backup = _attempt(db_path)
    backups.restore_sqlite_backup(backup, db_path)
    assert _manifest(backup)["verification"]["status"] == "passed"
    if corrupt:
        (backup / "vibe.sqlite").write_bytes(b"damaged since previous verification")
    before = db_path.read_bytes()
    swap = backups._swap_live_database

    def checked_swap(*args, **kwargs):
        assert not corrupt
        assert _manifest(backup)["verification"]["status"] == "passed"
        assert _manifest(backup)["verification"]["stage"] == "restore"
        return swap(*args, **kwargs)

    monkeypatch.setattr(backups, "_swap_live_database", checked_swap)
    if corrupt:
        with pytest.raises(sqlite3.DatabaseError, match="Live database was not swapped"):
            backups.restore_sqlite_backup(backup, db_path)
        assert db_path.read_bytes() == before
    else:
        backups.restore_sqlite_backup(backup, db_path)
    assert _manifest(backup)["verification"]["status"] == ("failed" if corrupt else "passed")
    assert _manifest(backup)["expiry_lifecycle"]["phase"] == "restored"
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES)["removed"] == []


@pytest.mark.parametrize("corrupt", [False, True])
def test_restore_receipt_failure_prevents_swap(restore_state_dir, monkeypatch, corrupt):
    # Publishing a pass is part of promotion: an I/O failure must leave both
    # generations intact, not swap and then report an ambiguous failure.
    db_path = _database(restore_state_dir, directory=".")
    backup = _attempt(db_path)
    before = db_path.read_bytes()
    if corrupt:
        (backup / "vibe.sqlite").write_bytes(b"corrupt backup")
    write = backups._write_backup_metadata

    def fail_result(path, payload):
        if payload.get("verification", {}).get("stage") == "restore":
            raise OSError("receipt disk full")
        write(path, payload)

    monkeypatch.setattr(backups, "_write_backup_metadata", fail_result)
    monkeypatch.setattr(backups, "_swap_live_database", lambda *a, **k: pytest.fail("swapped without receipt"))
    with pytest.raises(sqlite3.DatabaseError if corrupt else OSError, match="receipt disk full") as caught:
        backups.restore_sqlite_backup(backup, db_path)
    if corrupt:
        assert "Refusing SQLite rollback point" in str(caught.value)
        assert "Could not record this verification result" in str(caught.value)
    assert db_path.read_bytes() == before
    assert not db_path.with_name(db_path.name + ".restoring").exists()
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES)["removed"] == []


def test_expiry_defers_when_migration_lock_is_owned_by_another_thread(tmp_path):
    db_path = _database(tmp_path)
    backup = _attempt(db_path)
    acquired = threading.Event()
    release = threading.Event()

    def hold_lock():
        with MigrationFileLock(migration_lock_path_for(db_path), timeout_seconds=None):
            acquired.set()
            assert release.wait(10)

    worker = threading.Thread(target=hold_lock)
    worker.start()
    try:
        assert acquired.wait(10)
        assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES)["status"] == "busy"
        assert backup.exists()
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive()


def test_replaced_database_cannot_inherit_previous_expiry_receipts(tmp_path):
    db_path = _database(tmp_path)
    backup = _attempt(db_path)
    replacement = db_path.with_name("replacement.sqlite")
    with sqlite3.connect(db_path) as source, sqlite3.connect(replacement) as target:
        source.backup(target)
    replacement.replace(db_path)

    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES)["status"] == "unconfirmed"
    assert backup.exists()


def test_cancelled_expiry_does_not_delete(tmp_path):
    db_path = _database(tmp_path)
    backup = _attempt(db_path)
    cancelled = threading.Event()
    cancelled.set()
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES, cancel_event=cancelled)["status"] == "cancelled"
    assert backup.exists()


@pytest.mark.parametrize("same_target", [False, True], ids=['crosses-cut', 'same-target'])
@pytest.mark.parametrize("fresh_service", [False, True])
def test_real_migration_import_and_service_readiness_enable_expiry(monkeypatch, tmp_path, fresh_service, same_target, request):
    from types import SimpleNamespace

    import main as service_main
    from config import paths
    from storage.importer import probe_current_sqlite_state, reset_ensured_sqlite_state
    from vibe import runtime

    if same_target:
        # Keep the same historical graph and model through both import and service readiness.
        request.getfixturevalue('historical_parent_graph')
        from core import device_channel_release
        monkeypatch.setattr(device_channel_release, 'SHIPS_V1', False)

    state_dir = tmp_path / "state"
    db_path = state_dir / "vibe.sqlite"
    state_dir.mkdir()
    from contextlib import nullcontext
    from tests.fixtures.registry_positions import installed_head, parent_writer_context
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: db_path)
    monkeypatch.setattr(paths, "get_state_dir", lambda: state_dir)
    with nullcontext() if same_target else parent_writer_context(monkeypatch, tmp_path):
        run_migrations(db_path, revision="20260627_0025")
        ensure_sqlite_state(db_path=db_path, state_dir=state_dir, primary_platform="avibe")
        record = json.loads(backups._lifecycle_path(db_path).read_text(encoding="utf-8"))
        backup = state_dir / "backups" / record["backup_name"]
        assert record["phase"] == "validated"
        assert backups.expire_sqlite_migration_backups(db_path)["status"] == "unconfirmed"
        if fresh_service:
            # The earlier process completed its own graph, not the service's next revision.
            with sqlite3.connect(db_path) as connection:
                connection.execute(
                    "INSERT OR REPLACE INTO state_meta (key, value_json, updated_at) VALUES (?, ?, ?)",
                    (
                        "migrations.legacy_deferred_resource_contexts.v1",
                        json.dumps({"state": "completed", "schema_version": 3, "instance_id": "synthetic-instance"}),
                        START.isoformat(),
                    ),
                )
            reset_ensured_sqlite_state()
            assert probe_current_sqlite_state(db_path)

    # Startup needs exact-attempt validation, not diagnostic history counts.
    # The earlier CLI/import path above still produces its ordinary report.
    monkeypatch.setattr(
        "storage.importer._current_counts",
        lambda conn: pytest.fail("service startup scanned diagnostic row counts"),
    )
    # The real runtime owner, not a synthetic "healthy" flag, confirms readiness.
    runtime.acquire_service_instance_lock()
    try:
        service_main.prepare_sqlite_state(SimpleNamespace(platform="avibe"))
        runtime.mark_service_instance_started()
        receipt = _manifest(backup)['expiry_lifecycle']
        if not same_target:
            with sqlite3.connect(db_path) as connection:
                assert connection.execute('SELECT version_num FROM alembic_version').fetchall() == [(installed_head(),)]
                assert connection.execute('PRAGMA quick_check').fetchone() == ('ok',)
            assert receipt['attempt_id'] == record['attempt_id'] and receipt['to_revisions'] == ['20261201_0106']
            assert receipt['phase'] == 'validated' and 'ready_at' not in receipt
            assert backups.expire_sqlite_migration_backups(db_path, now=datetime.now(timezone.utc) + timedelta(days=7)) == {
                'status': 'unconfirmed', 'removed': []}
            assert backup.is_dir()
            return
        ready = datetime.fromisoformat(receipt['ready_at'])
        runtime.mark_service_instance_started()
        assert datetime.fromisoformat(_manifest(backup)["expiry_lifecycle"]["ready_at"]) == ready
        assert backups.expire_sqlite_migration_backups(db_path, now=ready + timedelta(hours=72))["removed"] == [
            backup.name
        ]
    finally:
        runtime.release_service_instance_lock()
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)


@pytest.fixture
def pre_parent(tmp_path, monkeypatch):
    from config import paths
    from vibe import device_cutover_handoff as handoff

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    db = paths.get_sqlite_state_path()
    assert db.resolve().is_relative_to(tmp_path.resolve()) and not db.exists()
    run_migrations(db, revision='20260627_0025')
    return db


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('shape', [None, 'table', 'column'], ids=['installed', 'table', 'column'])
@pytest.mark.parametrize('device,sweep', [('ready', None), ('waiting', None), ('unusable', None),
                                          ('waiting', 'refused'), ('waiting', 'batch'), ('waiting', 'cancel')])
def test_direct_service_backup_expires_from_ordinary_readiness(monkeypatch, pre_parent, successor, shape, device, sweep):
    import main as service
    from vibe import device_cutover_handoff as handoff, runtime

    db = pre_parent
    if shape:
        successor(shape)
    head = migrations._script_directory(migrations.alembic_config(db)).get_current_head()
    if sweep:
        older = _attempt(db, revision='20260627_0025', now=datetime.now(timezone.utc) - timedelta(days=1))
    if device == 'unusable':
        with sqlite3.connect(db) as conn:
            conn.execute('INSERT OR REPLACE INTO state_meta (key,value_json,updated_at) VALUES (?,?,?)',
                         (handoff.UNUSABLE_KEY, 'true', START.isoformat()))
    # Only the census result is injected. The service owns its real migration,
    # staging child, readiness callback, lifecycle and expiry sweep.
    monkeypatch.setattr(handoff, '_drained', lambda previous, deadline, **_: device != 'waiting')
    try:
        with service._shipping_preparation() as prepare:
            prepare(SimpleNamespace(platform='avibe'))
            assert prepare.device_storage.state == device
        record = json.loads(backups._lifecycle_path(db).read_text(encoding='utf-8'))
        copy = db.parent / 'backups' / record['backup_name']
        assert record['phase'] == 'migrated' and record['to_revisions'] == ['20261201_0106']
        assert 'ready_at' not in record and _manifest(copy)['expiry_lifecycle'] == record
        with sqlite3.connect(db) as conn:
            assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(head,)]
        before = datetime.now(timezone.utc)
        runtime.mark_service_instance_started()
        after = datetime.now(timezone.utc)
        settled = _manifest(copy)['expiry_lifecycle']
        ready = datetime.fromisoformat(settled['ready_at'])
        assert before <= ready <= after and settled['attempt_id'] == record['attempt_id']
        assert settled['phase'] == 'ready' and settled['service_final_revision'] == head
        runtime.mark_service_instance_started()
        assert _manifest(copy)['expiry_lifecycle'] == settled
        deadline = ready + timedelta(hours=72)
        if not sweep:
            assert not backups.expire_sqlite_migration_backups(db, now=deadline - timedelta(microseconds=1))['removed']
        else:
            stop = threading.Event()
            removed = backups._remove_candidate
            attempted = []
            def interrupt(candidate):
                attempted.append(candidate.root)
                assert candidate.root == older
                if sweep == 'refused':
                    return False
                if sweep == 'cancel':
                    stop.set()
                return removed(candidate)
            with monkeypatch.context() as interrupted:
                interrupted.setattr(backups, '_remove_candidate', interrupt)
                if sweep == 'batch':
                    interrupted.setattr(backups, '_SQLITE_PRUNE_BATCH', 1)
                result = backups.expire_sqlite_migration_backups(db, now=deadline, cancel_event=stop)
            assert attempted == [older]
            assert result == {'status': {'refused':'deferred','cancel':'cancelled','batch':'more'}[sweep],
                              'removed': [] if sweep == 'refused' else [older.name]}
            assert _manifest(copy)['expiry_lifecycle'] == settled
        assert copy.is_dir()
        expected = [older.name, copy.name] if sweep == 'refused' else [copy.name]
        assert backups.expire_sqlite_migration_backups(db, now=deadline)['removed'] == expected
        assert not copy.exists()
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


def _retained_direct_copy(db):
    record = json.loads(backups._lifecycle_path(db).read_text())
    copy = db.parent / 'backups' / record['backup_name']
    assert record['to_revisions'] == ['20261201_0106'] and record['phase'] == 'migrated'
    assert 'ready_at' not in record and _manifest(copy)['expiry_lifecycle'] == record
    return copy, record


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('lost', ['identity', 'unknown-stamp', 'multiple-stamps', 'epoch'])
def test_successor_readiness_requires_same_database_and_known_graph(pre_parent, successor, lost):
    import main as service
    from vibe import runtime

    db = pre_parent
    successor('table')
    try:
        with service._shipping_preparation() as prepare:
            assert prepare(SimpleNamespace(platform='avibe')).direct_backup_edge is not None
        copy, record = _retained_direct_copy(db)
        if lost == 'identity':
            replacement = db.with_name('replacement.sqlite')
            with closing(sqlite3.connect(db)) as src, closing(sqlite3.connect(replacement)) as dst:
                src.backup(dst)
            replacement.replace(db)
        else:
            with sqlite3.connect(db) as conn:
                if lost == 'unknown-stamp':
                    conn.execute("UPDATE alembic_version SET version_num='20991231_9999'")
                elif lost == 'multiple-stamps':
                    conn.execute("INSERT INTO alembic_version VALUES ('20261201_0107')")
                else:
                    conn.execute("UPDATE state_meta SET value_json='3' WHERE key='compatibility_epoch'")
        runtime.mark_service_instance_started()
        assert runtime.service_instance_started(os.getpid())
        assert _retained_direct_copy(db) == (copy, record)
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('first', ['failed-successor', 'non-service'])
def test_next_start_does_not_adopt_another_attempt(pre_parent, successor, monkeypatch, first):
    from alembic import op
    import main as service
    from vibe import runtime

    db = pre_parent
    installed_head = migrations._script_directory(migrations.alembic_config(db)).get_current_head()
    successor('table')
    if first == 'failed-successor':
        create = op.create_table

        def fail_successor(table, *args, **kwargs):
            if table == 'opener_fixture':
                raise RuntimeError('interrupted successor')
            return create(table, *args, **kwargs)

        try:
            with monkeypatch.context() as fault, service._shipping_preparation() as prepare:
                fault.setattr(op, 'create_table', fail_successor)
                with pytest.raises(RuntimeError, match='interrupted successor'):
                    prepare(SimpleNamespace(platform='avibe'))
        finally:
            runtime.release_service_instance_lock()
        stopped_at = installed_head
    else:
        stopped_at = '20261201_0106'
        assert run_migrations(db, revision=stopped_at).direct_backup_edge is None
        with pytest.raises(migrations.ServiceUpdatePending):
            ensure_sqlite_state(primary_platform='avibe')
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(stopped_at,)]
    copy, record = _retained_direct_copy(db)
    try:
        with service._shipping_preparation() as prepare:
            assert prepare(SimpleNamespace(platform='avibe')).direct_backup_edge is None
        runtime.mark_service_instance_started()
        with sqlite3.connect(db) as conn:
            assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(NEXT,)]
        assert _retained_direct_copy(db) == (copy, record)
        assert not backups.expire_sqlite_migration_backups(db, now=datetime.now(timezone.utc) + timedelta(days=7))['removed']
        assert copy.is_dir()
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
def test_direct_backup_is_not_adopted_after_start_dies_before_readiness(monkeypatch, tmp_path):
    import os
    import subprocess
    import sys
    from types import SimpleNamespace

    import main as service
    from config import paths
    from vibe import runtime

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    db = paths.get_sqlite_state_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    run_migrations(db, revision='20260627_0025')
    # No finally/lock release or readiness callback in the first interpreter.
    code = '''
import os
from types import SimpleNamespace
import main
from vibe import runtime
runtime.acquire_service_instance_lock()
report = main.prepare_sqlite_state(SimpleNamespace(platform='avibe'))
assert report.direct_backup_edge is not None
os._exit(73)
'''
    child = subprocess.run([sys.executable, '-c', code], cwd=Path(__file__).resolve().parents[1],
                           env=os.environ.copy(), capture_output=True, text=True, timeout=45)
    assert child.returncode == 73, child.stderr
    record = json.loads(backups._lifecycle_path(db).read_text(encoding='utf-8'))
    copy = db.parent / 'backups' / record['backup_name']
    assert record['phase'] == 'migrated' and 'ready_at' not in record
    from tests.fixtures.registry_positions import installed_head
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(installed_head(),)]
    runtime.acquire_service_instance_lock()
    try:
        service.prepare_sqlite_state(SimpleNamespace(platform='avibe'))
        runtime.mark_service_instance_started()
        assert _manifest(copy)['expiry_lifecycle'] == record
        assert backups.expire_sqlite_migration_backups(db, now=datetime.now(timezone.utc) + timedelta(days=7)) == {
            'status': 'unconfirmed', 'removed': []}
        assert copy.is_dir()
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('lost', ['manifest', 'final-stamp'])
def test_direct_start_does_not_recover_expiry_authority_after_proof_loss(tmp_path, monkeypatch, lost):
    from types import SimpleNamespace
    import main as service
    from config import paths
    from vibe import runtime

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    db = paths.get_sqlite_state_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    run_migrations(db, revision='20260627_0025')
    runtime.acquire_service_instance_lock()
    try:
        report = service.prepare_sqlite_state(SimpleNamespace(platform='avibe'))
        assert report.direct_backup_edge is not None
        record = json.loads(backups._lifecycle_path(db).read_text(encoding='utf-8'))
        copy = db.parent / 'backups' / record['backup_name']
        manifest = copy / 'manifest.json'
        if lost == 'manifest':
            manifest.rename(copy / 'held.json')
        else:
            with sqlite3.connect(db) as conn:
                conn.execute('UPDATE alembic_version SET version_num=?', ('20261201_0106',))
        runtime.mark_service_instance_started()
        if lost == 'manifest':
            (copy / 'held.json').rename(manifest)
        else:
            with sqlite3.connect(db) as conn:
                conn.execute('UPDATE alembic_version SET version_num=?', ('20261201_0107',))
        runtime.confirm_pending_sqlite_backup_readiness()
        assert _manifest(copy)['expiry_lifecycle'] == record
        assert not backups.expire_sqlite_migration_backups(db, now=datetime.now(timezone.utc) + timedelta(days=7))['removed']
        assert copy.is_dir()
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.usefixtures('historical_parent_graph')
def test_busy_readiness_retries_on_maintenance_without_renewing_clock(monkeypatch, tmp_path):
    from config import paths
    from core.controller import Controller
    from vibe import runtime

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    run_migrations(db_path, revision="20260627_0025")
    report = ensure_sqlite_state(db_path=db_path, state_dir=state_dir, primary_platform="avibe")
    assert report.backup_attempt_id
    record = json.loads(backups._lifecycle_path(db_path).read_text(encoding="utf-8"))
    backup = state_dir / "backups" / record["backup_name"]
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: db_path)
    acquired = threading.Event()
    release = threading.Event()

    def hold_lock():
        with MigrationFileLock(migration_lock_path_for(db_path), timeout_seconds=None):
            acquired.set()
            assert release.wait(10)

    worker = threading.Thread(target=hold_lock)
    worker.start()
    runtime.acquire_service_instance_lock()
    try:
        assert acquired.wait(10)
        runtime.mark_service_instance_started()
        pending = runtime._PENDING_SQLITE_BACKUP_READINESS
        assert pending is not None
        original_ready_at = pending[-1]
        assert _manifest(backup)["expiry_lifecycle"]["phase"] == "validated"
        release.set()
        worker.join(10)
        real_expiry = backups.expire_sqlite_migration_backups
        observed = []

        def expiry_after_deadline(path, **kwargs):
            observed.append(_manifest(backup)["expiry_lifecycle"]["ready_at"])
            return real_expiry(path, now=original_ready_at + timedelta(hours=72), **kwargs)

        monkeypatch.setattr(backups, "expire_sqlite_migration_backups", expiry_after_deadline)
        controller = Controller.__new__(Controller)
        assert controller._run_sqlite_backup_expiry_pass()["removed"] == [backup.name]
        assert observed == [original_ready_at.isoformat()]
        assert runtime._PENDING_SQLITE_BACKUP_READINESS is None
    finally:
        release.set()
        worker.join(10)
        runtime.release_service_instance_lock()
    assert not worker.is_alive()


@pytest.mark.usefixtures('historical_parent_graph')
def test_service_cannot_adopt_another_process_validation(monkeypatch, tmp_path):
    from config import paths
    from storage.importer import reset_ensured_sqlite_state
    from vibe import runtime

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    run_migrations(db_path, revision="20260627_0025")
    ensure_sqlite_state(db_path=db_path, state_dir=state_dir, primary_platform="avibe")
    reset_ensured_sqlite_state()
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: db_path)
    runtime.acquire_service_instance_lock()
    try:
        runtime.mark_service_instance_started()
        record = json.loads(backups._lifecycle_path(db_path).read_text(encoding="utf-8"))
        assert record["phase"] == "validated"
        assert runtime._PENDING_SQLITE_BACKUP_READINESS is None
    finally:
        runtime.release_service_instance_lock()


@pytest.mark.parametrize("phase", ["migrated", "validating", "validated"])
@pytest.mark.parametrize("receipt", ["manifest", "sidecar"])
@pytest.mark.usefixtures('historical_parent_graph')
def test_optional_receipt_failure_retains_backup_without_failing_startup(monkeypatch, tmp_path, phase, receipt):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    run_migrations(db_path, revision="20260627_0025")
    real_write = backups._write_backup_metadata
    failures = []

    def fail_receipt(path, payload):
        lifecycle = payload.get("expiry_lifecycle", payload)
        is_manifest = path.name == "manifest.json"
        if lifecycle.get("phase") == phase and is_manifest == (receipt == "manifest"):
            failures.append(path)
            raise OSError("disk full while publishing optional receipt")
        real_write(path, payload)

    monkeypatch.setattr(backups, "_write_backup_metadata", fail_receipt)
    report = ensure_sqlite_state(db_path=db_path, state_dir=state_dir, primary_platform="avibe")

    assert report.db_path == db_path
    assert failures
    record = json.loads(backups._lifecycle_path(db_path).read_text(encoding="utf-8"))
    backup = state_dir / "backups" / record["backup_name"]
    assert not backups.confirm_sqlite_backup_readiness(
        db_path, attempt_id=record["attempt_id"], expected_revisions=record["to_revisions"]
    )
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES + timedelta(days=90))["removed"] == []
    assert backup.exists()
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)


def test_initial_fence_failure_aborts_before_sql_changes(monkeypatch, tmp_path):
    from storage import migrations

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    run_migrations(db_path, revision="20260627_0025")
    real_write = backups._write_backup_metadata

    def fail_fence(path, payload):
        if path == backups._lifecycle_path(db_path):
            raise OSError("cannot invalidate prior expiry authority")
        real_write(path, payload)

    def unexpected_upgrade(*args, **kwargs):
        pytest.fail("The database must not change before the blocking record is durable")

    monkeypatch.setattr(backups, "_write_backup_metadata", fail_fence)
    monkeypatch.setattr(migrations.command, "upgrade", unexpected_upgrade)
    with pytest.raises(OSError, match="cannot invalidate"):
        run_migrations(db_path)
    with sqlite3.connect(db_path) as connection:
        assert backups._stamped_revisions(connection) == ("20260627_0025",)


@pytest.mark.usefixtures('historical_parent_graph')
def test_relocated_backup_directory_keeps_upgrades_working_without_age_expiry(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    run_migrations(db_path, revision="20260627_0025")
    external = tmp_path / "external-backups"
    external.mkdir()
    (state_dir / "backups").symlink_to(external, target_is_directory=True)

    report = ensure_sqlite_state(db_path=db_path, state_dir=state_dir, primary_platform="avibe")

    assert report.db_path == db_path
    copies = [entry for entry in external.iterdir() if entry.name.startswith("avibe-sqlite-migration-")]
    assert len(copies) == 1
    assert "expiry_lifecycle" not in _manifest(copies[0])
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES + timedelta(days=90))["removed"] == []
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)


@pytest.mark.usefixtures('historical_parent_graph')
def test_import_failure_keeps_migrated_backup_unconfirmed(monkeypatch, tmp_path):
    from storage import importer

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    run_migrations(db_path, revision="20260627_0025")

    def fail_import(*args, **kwargs):
        raise RuntimeError("data import failed")

    monkeypatch.setattr(importer, "_parse_json_state", fail_import)
    with pytest.raises(RuntimeError, match="data import failed"):
        ensure_sqlite_state(db_path=db_path, state_dir=state_dir, primary_platform="avibe")
    record = json.loads(backups._lifecycle_path(db_path).read_text(encoding="utf-8"))
    assert record["phase"] == "validating"
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES + timedelta(days=30))["removed"] == []
    assert not backups.confirm_sqlite_backup_readiness(
        db_path, attempt_id=record["attempt_id"], expected_revisions=record["to_revisions"]
    )


def test_real_failed_migration_cannot_gain_readiness_from_unchanged_revision(monkeypatch, tmp_path):
    from storage import migrations

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    run_migrations(db_path, revision="20260627_0025")

    def fail_upgrade(*args, **kwargs):
        with sqlite3.connect(db_path) as connection:
            connection.execute("create table partial_write (value text)")
        raise RuntimeError("partial migration")

    monkeypatch.setattr(migrations.command, "upgrade", fail_upgrade)
    with pytest.raises(RuntimeError, match="partial migration"):
        run_migrations(db_path)
    record = json.loads(backups._lifecycle_path(db_path).read_text(encoding="utf-8"))
    assert record["phase"] == "migrating"
    assert not backups.confirm_sqlite_backup_readiness(
        db_path, attempt_id=record["attempt_id"], expected_revisions=record["to_revisions"]
    )
    assert backups.expire_sqlite_migration_backups(db_path, now=EXPIRES + timedelta(days=30))["removed"] == []
