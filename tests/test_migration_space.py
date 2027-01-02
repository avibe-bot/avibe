"""Low-space admission must precede even implicit read/write-open checkpoints."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from storage import backups, importer, migration_space as space, migrations
from storage.db import create_sqlite_engine, dispose_cached_sqlite_engines

pytestmark = pytest.mark.no_sqlite_template


@pytest.fixture
def old_db(tmp_path, monkeypatch):
    path = tmp_path / "state" / "vibe.sqlite"
    migrations.run_migrations(path, revision="20261112_0088")
    # These tests own conservative/unproven admission. The proven epoch-3
    # clone-first exception is covered separately in test_epoch3_low_space.
    monkeypatch.setattr(migrations, "VERIFIED_PREDECESSOR_EPOCH", None)
    # Keep a writer open to leave committed pages in WAL. Admission may update
    # SHM/lock bookkeeping but must not change main/WAL or backup evidence.
    keeper = sqlite3.connect(path)
    keeper.execute("PRAGMA journal_mode=WAL")
    keeper.execute("PRAGMA wal_autocheckpoint=0")
    keeper.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES ('space-test',?,'now')", ('"' + "x" * 20000 + '"',))
    keeper.commit()
    assert Path(str(path) + "-wal").stat().st_size > 0
    yield path
    keeper.close()


def protected_bytes(path):
    files = [path, Path(str(path) + "-wal"), Path(str(path) + "-journal"), path.with_name("." + path.name + ".backup-lifecycle.json")]
    files += [p for p in (path.parent / "backups").rglob("*") if p.is_file()]
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files if p.exists()}


def free(monkeypatch, available):
    monkeypatch.setattr(space.shutil, "disk_usage", lambda _: SimpleNamespace(free=available))


@pytest.mark.parametrize("existing_backup", [False, True])
@pytest.mark.parametrize("entry", ["migration", "repair", "factory", "factory_after_read", "backup"])
def test_low_disk_refuses_before_checkpoint_backup_or_directory_creation(old_db, tmp_path, monkeypatch, entry, existing_backup):
    root = old_db.parent / "backups"
    assert not root.exists()
    if existing_backup:
        root.mkdir()
        (root / "sqlite-retained.sqlite").write_bytes(b"retained fixture backup")
        old_db.with_name("." + old_db.name + ".backup-lifecycle.json").write_text('{"version":1,"retain":"fixture"}')
    before = protected_bytes(old_db)
    free(monkeypatch, 1)
    def forbidden(*args, **kwargs):
        pytest.fail("capacity refusal reached mutating path")
    monkeypatch.setattr(backups, "_try_clone_sqlite_snapshot", forbidden)
    monkeypatch.setattr(backups, "prune_state_backups", forbidden)
    monkeypatch.setattr(migrations.command, "upgrade", forbidden)
    monkeypatch.setattr(importer, "_ensure_sqlite_target_dirs", forbidden)
    override = tmp_path / "other" / "backups"
    with pytest.raises(space.InsufficientMigrationSpaceError, match="Free at least") as error:
        if entry == "migration":
            migrations.run_migrations(old_db)
        elif entry == "repair":
            importer.repair_sqlite_state(db_path=old_db, state_dir=old_db.parent)
        elif entry.startswith("factory"):
            dispose_cached_sqlite_engines()
            if entry == "factory_after_read":
                readonly = create_sqlite_engine(old_db, read_only=True)
                with readonly.connect() as conn:
                    conn.exec_driver_sql("SELECT count(*) FROM alembic_version").scalar_one()
                readonly.dispose()
            create_sqlite_engine(old_db)
        else:
            backups.create_sqlite_migration_backup(old_db, backups_dir=override)
    assert protected_bytes(old_db) == before
    assert root.exists() == existing_backup and not override.parent.exists()
    assert "conservative reserve" in str(error.value)
    assert error.value.plan.required_bytes > 0


def test_threshold_is_aggregate_and_exact_bytes_are_accepted(old_db, monkeypatch):
    plan = space.plan_space(old_db, migration=True, coordinated=True)
    assert plan.catalog_reference_rows == 0
    assert plan.temporary_bytes == 0
    assert plan.required_bytes > plan.backup_bytes
    free(monkeypatch, plan.backup_bytes)
    with pytest.raises(space.InsufficientMigrationSpaceError):
        space.plan_space(old_db, migration=True, coordinated=True).require()
    free(monkeypatch, plan.required_bytes)
    space.plan_space(old_db, migration=True, coordinated=True).require()
    free(monkeypatch, plan.required_bytes - 1)
    with pytest.raises(space.InsufficientMigrationSpaceError, match="Free at least 0.01 GB"):
        space.plan_space(old_db, migration=True, coordinated=True).require()


def test_reference_count_matches_guarded_migration_index(old_db):
    cases = [
        ({"entries_ref": "a" * 64}, 1),
        ({"entries_ref": "b" * 64, "entries": None}, 0),
        ({"entries_ref": "c" * 64, "entries": []}, 0),
        ({"entries_ref": "d" * 63}, 0),
        ({"entries_ref": "E" * 64}, 0),
        ({"entries_ref": 7}, 0),
        (None, 0),
        (["a" * 64], 0),
    ]
    with sqlite3.connect(old_db) as conn:
        for i, (body, _) in enumerate(cases):
            conn.execute("INSERT INTO agent_events(id,platform,event_type,visibility,content_json,metadata_json,created_at,updated_at) "
                         "VALUES (?,'test','skill.catalog_result','trace',?,'{}','now','now')", (str(i), json.dumps(body)))
        conn.execute("INSERT INTO agent_events(id,platform,event_type,visibility,content_json,metadata_json,created_at,updated_at) "
                     "VALUES ('bad','test','skill.catalog_result','trace','not json','{}','now','now')")
    plan = space.plan_space(old_db, migration=True, coordinated=True)
    assert plan.catalog_reference_rows == sum(expected for _, expected in cases)
    assert plan.temporary_bytes > 0
    with closing(sqlite3.connect(f"{old_db.as_uri()}?mode=ro", uri=True)) as conn:
        import importlib
        boundary = importlib.import_module(space._BOUNDARY_MODULE)
        query = ("EXPLAIN QUERY PLAN SELECT count(*) FROM agent_events INDEXED BY ix_agent_events_skill_created_id "
                 "WHERE visibility = 'trace' AND event_type IN ('skill.catalog_result', 'skill.load_result') "
                 f"AND ({boundary._PREDICATE})")
        detail = "\n".join(row[-1] for row in conn.execute(query))
        assert "USING INDEX ix_agent_events_skill_created_id" in detail


def test_readonly_ready_and_current_future_opens_do_not_need_upgrade_space(tmp_path, monkeypatch):
    path = tmp_path / "current.sqlite"
    migrations.run_migrations(path)
    free(monkeypatch, 0)
    assert migrations.run_migrations(path).backup_revisions is None
    assert migrations.background_tables_ready(path)
    engine = create_sqlite_engine(path)
    engine.dispose()
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE alembic_version SET version_num='20991231_9999'")
    dispose_cached_sqlite_engines()
    assert migrations.run_migrations(path).compatible_open
    engine = create_sqlite_engine(path)
    engine.dispose()


def test_readonly_old_schema_query_is_not_an_upgrade(old_db, monkeypatch):
    free(monkeypatch, 0)
    before = protected_bytes(old_db)
    # The predecessor lacks newer additive tables; a read-only query can still
    # open it without upgrading or spending migration capacity.
    assert not migrations.background_tables_ready(old_db)
    engine = create_sqlite_engine(old_db, read_only=True)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").scalar_one() == "2"
    engine.dispose()
    assert protected_bytes(old_db) == before


def test_standalone_backup_always_reserves_full_logical_copy(old_db, monkeypatch):
    plan = space.plan_space(old_db)
    assert plan.backup_bytes == old_db.stat().st_size + Path(str(old_db) + "-wal").stat().st_size
    assert plan.database_workspace_bytes >= Path(str(old_db) + "-wal").stat().st_size
    free(monkeypatch, plan.required_bytes - 1)
    monkeypatch.setattr(backups, "_try_clone_sqlite_snapshot", lambda *args: pytest.fail("clone cannot waive reserve"))
    with pytest.raises(space.InsufficientMigrationSpaceError):
        backups.create_sqlite_migration_backup(old_db)


def test_unreadable_capacity_fails_closed_instead_of_inventing_free_bytes(old_db, monkeypatch):
    def denied(_):
        raise OSError("fixture quota reading unavailable")
    monkeypatch.setattr(space.shutil, "disk_usage", denied)
    with pytest.raises(space.MigrationSpaceCheckError, match="could not be verified"):
        space.plan_space(old_db).require()


def test_sqlite_temp_order_uses_sqlite_tmpdir_before_tmpdir(tmp_path, monkeypatch):
    first, second = tmp_path / "sqlite", tmp_path / "python"
    first.mkdir()
    second.mkdir()
    monkeypatch.setenv("SQLITE_TMPDIR", str(first))
    monkeypatch.setenv("TMPDIR", str(second))
    with closing(sqlite3.connect(":memory:")) as conn:
        assert space._sqlite_temp_directory(conn) == first


def test_unknown_pool_sharing_checks_all_role_reserve_against_every_path(old_db, tmp_path, monkeypatch):
    # Same-device aliases cannot cause the caller to spend reported free bytes
    # twice; lowest reading wins (also conservative for path-specific quotas).
    destination = tmp_path / "backup-volume"
    destination.mkdir()
    before = space.plan_space(old_db, backups_dir=destination, migration=True)
    assert before.temporary_bytes > 0
    monkeypatch.setattr(space.shutil, "disk_usage", lambda p: SimpleNamespace(
        free=before.required_bytes - 1 if p == destination else before.required_bytes * 10,
    ))
    with pytest.raises(space.InsufficientMigrationSpaceError):
        space.plan_space(old_db, backups_dir=destination, migration=True).require()


def _crashed_database(tmp_path, *, wal):
    path = tmp_path / "crashed.sqlite"
    migrations.run_migrations(path, revision="20261112_0088")
    # No live keeper: this is the close-checkpoint risk the RO guard prevents.
    subprocess.run([sys.executable, "-c", """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
wal = sys.argv[2] == 'wal'
conn.execute('PRAGMA journal_mode=' + ('WAL' if wal else 'DELETE'))
conn.execute('PRAGMA wal_autocheckpoint=0')
conn.execute('CREATE TABLE crash_fixture(data BLOB)')
conn.commit()
conn.execute('PRAGMA cache_size=1')
conn.execute('BEGIN IMMEDIATE')
conn.execute("UPDATE alembic_version SET version_num='uncommitted'" if not wal else "SELECT 1")
for _ in range(20):
    conn.execute('INSERT INTO crash_fixture VALUES (zeroblob(8192))')
if wal:
    conn.commit()
os._exit(0)
""", str(path), "wal" if wal else "journal"], check=True)
    return path


@pytest.mark.parametrize("wal", [True, False])
def test_crash_left_wal_or_hot_journal_refuses_without_recovery(tmp_path, monkeypatch, wal):
    path = _crashed_database(tmp_path, wal=wal)
    monkeypatch.setattr(migrations, "VERIFIED_PREDECESSOR_EPOCH", None)
    before = protected_bytes(path)
    free(monkeypatch, 1)
    with pytest.raises(space.InsufficientMigrationSpaceError):
        migrations.run_migrations(path)
    assert protected_bytes(path) == before
    assert not (path.parent / "backups").exists()


def test_explicit_readonly_factory_never_recovers_hot_journal(tmp_path):
    from sqlalchemy.exc import DBAPIError
    path = _crashed_database(tmp_path, wal=False)
    before = protected_bytes(path)
    with pytest.raises(DBAPIError):
        create_sqlite_engine(path, read_only=True)
    assert protected_bytes(path) == before


def test_recovered_attempt_retains_generic_policy_and_reports_later_deficit(tmp_path, monkeypatch):
    path = _crashed_database(tmp_path, wal=False)
    real_plan = space.plan_space
    calls = []
    def tracked(*args, **kwargs):
        calls.append(kwargs.get("coordinated", False))
        return real_plan(*args, **kwargs)
    monkeypatch.setattr(space, "plan_space", tracked)
    # Admission to crash recovery succeeds, then a competing disk user consumes
    # capacity. The second error must acknowledge completed recovery explicitly.
    readings = iter([10**12] * 3 + [0] * 10)
    monkeypatch.setattr(space.shutil, "disk_usage", lambda _: SimpleNamespace(free=next(readings)))
    with pytest.raises(space.InsufficientMigrationSpaceError, match="crash recovery already completed"):
        migrations.run_migrations(path)
    assert calls == [False, False]
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "20261112_0088"
    assert not (path.parent / "backups").exists()


def test_non_recovery_errors_cannot_authorize_readwrite_fallback(tmp_path):
    path = tmp_path / "vibe.sqlite"
    path.with_name(path.name + "-journal").write_bytes(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7")
    for message in ("database is locked", "database disk image is malformed", "disk I/O error"):
        assert not migrations._needs_hot_journal_recovery(sqlite3.OperationalError(message), path)
    legacy = sqlite3.OperationalError("attempt to write a readonly database")
    assert migrations._needs_hot_journal_recovery(legacy, path)  # Python 3.10 journal-aware fallback.
    legacy.sqlite_errorcode = 8
    assert not migrations._needs_hot_journal_recovery(legacy, path)


def test_late_failure_is_not_relabelled_as_premutation_refusal(old_db, monkeypatch):
    free(monkeypatch, 10**15)
    monkeypatch.setattr(migrations, "create_sqlite_migration_backup", lambda *args, **kwargs: None)
    monkeypatch.setattr(migrations, "begin_sqlite_backup_migration", lambda *args: None)
    def full(*args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(migrations.command, "upgrade", full)
    with pytest.raises(sqlite3.OperationalError, match="database or disk is full"):
        migrations.run_migrations(old_db)


def test_supports_filesystem_clone_checks_same_volume_inode_and_platform(tmp_path, monkeypatch):
    import ctypes

    db = tmp_path / "state" / "vibe.sqlite"
    db.parent.mkdir()
    db.write_bytes(b"")
    other_backups = tmp_path / "other-vol" / "backups"
    other_backups.mkdir(parents=True)

    real_stat = Path.stat
    resolved_db = db.resolve()
    resolved_other = other_backups.resolve()

    # Cross-device backups cannot clone even on a clone-capable OS.
    def fake_stat_other_vol(self, *args, **kwargs):
        st = real_stat(self, *args, **kwargs)
        if self == resolved_other:
            return SimpleNamespace(st_dev=st.st_dev + 9999, st_size=st.st_size, st_mode=st.st_mode)
        return st

    monkeypatch.setattr(Path, "stat", fake_stat_other_vol)
    monkeypatch.setattr(space, "_darwin_volume_supports_clone", lambda _: True)
    monkeypatch.setattr(space, "_linux_volume_supports_clone", lambda _: True)
    monkeypatch.setattr(space.sys, "platform", "darwin")
    assert space.supports_filesystem_clone(db) is True
    assert space.supports_filesystem_clone(db, backups_dir=other_backups) is False

    # Single-file bind mount from another device into a clone-capable dir must fail closed.
    def fake_stat_bind_mount(self, *args, **kwargs):
        st = real_stat(self, *args, **kwargs)
        if self == resolved_db:
            return SimpleNamespace(st_dev=st.st_dev + 8888, st_size=st.st_size, st_mode=st.st_mode)
        return st

    monkeypatch.setattr(Path, "stat", fake_stat_bind_mount)
    assert space.supports_filesystem_clone(db) is False
    monkeypatch.setattr(Path, "stat", real_stat)

    # Missing source file fails closed.
    assert space.supports_filesystem_clone(tmp_path / "state" / "missing.sqlite") is False

    # Linux superblock magic allowlist: Btrfs/Bcachefs admitted, OCFS2/ext4 rejected.
    monkeypatch.undo()
    for magic, expected in (
        (0x9123683E, True),   # BTRFS_SUPER_MAGIC
        (0xCA451A4E, True),   # BCACHEFS_STATFS_MAGIC
        (0x7461636F, False),  # OCFS2_SUPER_MAGIC (optional refcount feature)
        (0xEF53, False),      # EXT4_SUPER_MAGIC
    ):
        def fake_statfs(_path, buf, _magic=magic):
            ctypes.c_ulong.from_buffer(buf).value = _magic
            return 0

        fake_libc = SimpleNamespace(statfs=fake_statfs)
        monkeypatch.setattr(space.ctypes, "CDLL", lambda *_a, **_kw: fake_libc)
        assert space._linux_volume_supports_clone(db.parent) is expected

    # Unsupported OS fails closed.
    monkeypatch.setattr(space.sys, "platform", "win32")
    assert space.supports_filesystem_clone(db) is False


def test_clone_backed_plan_caps_large_db_workspace_and_preserves_wal_and_floor(tmp_path, monkeypatch):
    db = tmp_path / "state" / "vibe.sqlite"
    db.parent.mkdir()
    db.write_bytes(b"")
    wal = tmp_path / "state" / "vibe.sqlite-wal"
    wal.write_bytes(b"")

    gib = 1024**3
    mib = 1024**2
    real_stat = Path.stat
    resolved_db = db.resolve()
    resolved_wal = wal.resolve()

    def fake_sizes(main_bytes: int, wal_bytes: int):
        def _stat(self, *args, **kwargs):
            st = real_stat(self, *args, **kwargs)
            if self == resolved_db:
                return SimpleNamespace(st_size=main_bytes, st_dev=st.st_dev, st_mode=st.st_mode)
            if self == resolved_wal:
                return SimpleNamespace(st_size=wal_bytes, st_dev=st.st_dev, st_mode=st.st_mode)
            return st
        return _stat

    free(monkeypatch, 35 * gib)

    # 26.3 GiB DB + 10 MiB WAL: full-copy demands ~145 GiB, clone-backed demands ~4.4 GiB.
    monkeypatch.setattr(Path, "stat", fake_sizes(int(26.3 * gib), 10 * mib))
    full_plan = space.plan_space(db, migration=True, clone_backed=False)
    clone_plan = space.plan_space(db, migration=True, clone_backed=True)
    assert full_plan.required_bytes > 140 * gib
    assert clone_plan.backup_bytes == 0
    assert 4 * gib < clone_plan.required_bytes < 5 * gib
    clone_plan.require()
    with pytest.raises(space.InsufficientMigrationSpaceError):
        full_plan.require()

    # Large 10 GiB WAL is never capped: journals stay accounted for in full.
    monkeypatch.setattr(Path, "stat", fake_sizes(26 * gib, 10 * gib))
    wal_plan = space.plan_space(db, migration=True, clone_backed=True)
    assert wal_plan.database_workspace_bytes == 12 * gib
    assert wal_plan.required_bytes > 15 * gib

    # Tiny DB still enforces the >=256 MiB floor before any mutation.
    monkeypatch.setattr(Path, "stat", fake_sizes(mib, 0))
    free(monkeypatch, 1)
    with pytest.raises(space.InsufficientMigrationSpaceError):
        space.plan_space(db, migration=True, clone_backed=True).require()


def test_non_epoch3_clone_first_migration_succeeds_below_full_copy_reserve(tmp_path, monkeypatch):
    import shutil

    db = tmp_path / "state" / "vibe.sqlite"
    migrations.run_migrations(db, revision="20261112_0087")
    full_plan = space.plan_space(db, migration=True, clone_backed=False)
    clone_plan = space.plan_space(db, migration=True, clone_backed=True)
    assert clone_plan.required_bytes < full_plan.required_bytes

    # Available space fits clone-backed reserve, but NOT the full 5.5x copy reserve.
    free(monkeypatch, clone_plan.required_bytes)
    monkeypatch.setattr(backups.sys, "platform", "darwin")
    monkeypatch.setattr(space, "supports_filesystem_clone", lambda *a, **kw: True)
    monkeypatch.setattr(backups, "_clone_file", shutil.copyfile)

    decision = migrations.preflight_for_write(db, revision="20261112_0088")
    assert decision.clone_first_backup is True
    assert decision.allow_backup_omission is False

    result = migrations.run_migrations(db, revision="20261112_0088")
    assert result.backup_omitted is False
    manifests = list((db.parent / "backups").glob("*/manifest.json"))
    assert len(manifests) == 1
    assert json.loads(manifests[0].read_text())["copy_method"] == "filesystem_clone"
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("20261112_0088",)


def test_non_epoch3_clone_fallback_refuses_without_omitting_backup_or_running_ddl(tmp_path, monkeypatch):
    import errno
    from storage import daily_backup

    db = tmp_path / "state" / "vibe.sqlite"
    migrations.run_migrations(db, revision="20261112_0087")
    full_plan = space.plan_space(db, migration=True, clone_backed=False)
    clone_plan = space.plan_space(db, migration=True, clone_backed=True)
    assert clone_plan.required_bytes < full_plan.required_bytes

    free(monkeypatch, clone_plan.required_bytes)
    monkeypatch.setattr(backups.sys, "platform", "darwin")
    monkeypatch.setattr(space, "supports_filesystem_clone", lambda *a, **kw: True)

    def fail_enotsup(_src, _dst):
        raise OSError(errno.ENOTSUP, "fixture clone unsupported at runtime")

    monkeypatch.setattr(backups, "_clone_file", fail_enotsup)
    monkeypatch.setattr(daily_backup, "_clone_file", fail_enotsup)
    monkeypatch.setattr(migrations.command, "upgrade", lambda *a, **kw: pytest.fail("DDL ran without backup"))

    with pytest.raises(space.InsufficientMigrationSpaceError) as exc_info:
        migrations.run_migrations(db, revision="20261112_0088")

    # Must report nothing_changed=False honestly WITHOUT falsely asserting crash recovery ran.
    assert exc_info.value.startup_refusal["nothing_changed"] is False
    assert "crash recovery" not in str(exc_info.value).lower()
    assert "clone preparation" in str(exc_info.value).lower()
    assert not list((db.parent / "backups").glob("avibe-sqlite-*"))
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("20261112_0087",)
        assert conn.execute("SELECT 1 FROM state_meta WHERE key='storage.epoch3_backup_skipped'").fetchone() is None


def test_linux_btrfs_nocow_einval_falls_back_to_online_copy_when_space_fits(tmp_path, monkeypatch):
    import errno
    from storage import daily_backup

    db = tmp_path / "state" / "vibe.sqlite"
    migrations.run_migrations(db, revision="20261112_0087")
    full_plan = space.plan_space(db, migration=True, clone_backed=False)

    free(monkeypatch, full_plan.required_bytes)
    monkeypatch.setattr(backups.sys, "platform", "linux")
    monkeypatch.setattr(space, "supports_filesystem_clone", lambda *a, **kw: True)

    def fail_einval(_src, _dst):
        raise OSError(errno.EINVAL, "Btrfs NODATASUM mismatch")

    monkeypatch.setattr(backups, "_clone_file", fail_einval)
    monkeypatch.setattr(daily_backup, "_clone_file", fail_einval)

    result = migrations.run_migrations(db, revision="20261112_0088")
    assert result.backup_omitted is False
    manifests = list((db.parent / "backups").glob("*/manifest.json"))
    assert len(manifests) == 1
    assert json.loads(manifests[0].read_text())["copy_method"] == "sqlite_online_backup"
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("20261112_0088",)


@pytest.mark.parametrize("kind", ["idle", "reading"])
def test_clone_first_migrates_beside_open_external_reader_and_captures_wal(tmp_path, monkeypatch, kind):
    import shutil
    from storage import daily_backup

    db = tmp_path / "state" / "vibe.sqlite"
    migrations.run_migrations(db, revision="20261112_0087")
    keeper = sqlite3.connect(db)
    try:
        keeper.execute("PRAGMA journal_mode=WAL")
        keeper.execute("PRAGMA wal_autocheckpoint=0")
        keeper.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES ('wal-only','\"present\"','now')")
        keeper.commit()
        assert Path(str(db) + "-wal").stat().st_size > 0

        full_plan = space.plan_space(db, migration=True, clone_backed=False)
        clone_plan = space.plan_space(db, migration=True, clone_backed=True)
        assert clone_plan.required_bytes < full_plan.required_bytes
        free(monkeypatch, clone_plan.required_bytes)
        monkeypatch.setattr(backups.sys, "platform", "darwin")
        monkeypatch.setattr(space, "supports_filesystem_clone", lambda *a, **kw: True)
        monkeypatch.setattr(backups, "_clone_file", shutil.copyfile)
        monkeypatch.setattr(daily_backup, "_clone_file", shutil.copyfile)

        hold_script = (
            "import sqlite3, sys, time\n"
            "c = sqlite3.connect('file:%s?mode=ro' % sys.argv[1], uri=True)\n"
            "if sys.argv[2] == 'reading':\n"
            "    c.isolation_level = None\n"
            "    c.execute('BEGIN')\n"
            "c.execute('SELECT count(*) FROM alembic_version').fetchall()\n"
            "print('ready', flush=True)\n"
            "time.sleep(30)\n"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", hold_script, str(db), kind],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert child.stdout is not None and child.stdout.readline() == "ready\n"
            result = migrations.run_migrations(db, revision="20261112_0088")
            assert result.backup_omitted is False
        finally:
            child.kill()
            child.wait()
    finally:
        keeper.close()

    manifests = list((db.parent / "backups").glob("*/manifest.json"))
    assert len(manifests) == 1
    assert json.loads(manifests[0].read_text())["copy_method"] == "filesystem_clone"
    backup_db = manifests[0].parent / "vibe.sqlite"
    assert sorted(p.name for p in manifests[0].parent.iterdir()) == ["manifest.json", "vibe.sqlite", "vibe.sqlite-wal"]
    with closing(sqlite3.connect(f"file:{backup_db}?mode=ro", uri=True)) as bconn:
        assert bconn.execute("SELECT value_json FROM state_meta WHERE key='wal-only'").fetchone() == ('"present"',)
        assert bconn.execute("SELECT version_num FROM alembic_version").fetchone() == ("20261112_0087",)
        assert bconn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("20261112_0088",)


def test_unproven_epoch3_edge_keeps_full_coordinated_plan(old_db, monkeypatch):
    monkeypatch.setattr(space, "supports_filesystem_clone", lambda *a, **kw: True)
    decision = migrations.preflight_database(old_db, revision="20261114_0089", read_only=True)
    assert decision.allow_backup_omission is False
    assert decision.clone_first_backup is False


def test_live_clone_fails_closed_when_wal_clone_hits_io_error(tmp_path, monkeypatch):
    import errno
    import shutil
    from storage import daily_backup

    db = tmp_path / "state" / "vibe.sqlite"
    migrations.run_migrations(db, revision="20261112_0087")
    with closing(sqlite3.connect(db)) as keeper:
        keeper.execute("PRAGMA journal_mode=WAL")
        keeper.execute("PRAGMA wal_autocheckpoint=0")
        keeper.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES ('wal-eio','\"lost?\"','now')")
        keeper.commit()
        assert Path(str(db) + "-wal").stat().st_size > 0

        def fail_on_wal(src, dst):
            if str(src).endswith("-wal"):
                raise OSError(errno.EIO, "injected WAL read error")
            shutil.copyfile(src, dst)

        monkeypatch.setattr(daily_backup, "_clone_file", fail_on_wal)
        target = tmp_path / "out.sqlite"
        with pytest.raises(daily_backup.DailyBackupError, match="OSError"):
            daily_backup.clone_live_database(db, target)
        assert not target.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 0o700 failed-dir remnant fingerprint")
def test_prune_removes_interrupted_live_clone_staging_and_preserves_foreign_file(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db = state_dir / "vibe.sqlite"
    db.write_bytes(b"")
    backups_dir = state_dir / "backups"
    backups_dir.mkdir()

    # 1. Failed migration dir (mode 0700, matching backup_dir.mkdir(mode=0o700)) with only
    #    interrupted live-clone partial files -> pruned cleanly on startup maintenance pass.
    failed = backups_dir / "avibe-sqlite-migration-20261201T000000Z"
    failed.mkdir(mode=0o700)
    for name in (".vibe.sqlite.tmp.partial", ".vibe.sqlite.tmp.partial-wal", ".vibe.sqlite.tmp.partial-shm"):
        (failed / name).write_bytes(b"partial")

    # 2. Failed dir with a foreign file beside the partial files -> preserved untouched.
    foreign = backups_dir / "avibe-sqlite-migration-20261201T000001Z"
    foreign.mkdir(mode=0o700)
    (foreign / ".vibe.sqlite.tmp.partial").write_bytes(b"partial")
    (foreign / "notes.txt").write_bytes(b"keep me")

    assert backups.prune_sqlite_startup_backups(db) == "ok"
    assert not failed.exists()
    assert foreign.exists()
    assert (foreign / "notes.txt").exists()


def test_non_clone_volume_keeps_full_copy_reserve_before_wal_checkpoint(tmp_path, monkeypatch):
    db = tmp_path / "state" / "vibe.sqlite"
    migrations.run_migrations(db, revision="20261112_0087")
    with closing(sqlite3.connect(db)) as keeper:
        keeper.execute("PRAGMA journal_mode=WAL")
        keeper.execute("PRAGMA wal_autocheckpoint=0")
        keeper.execute("INSERT INTO state_meta(key,value_json,updated_at) VALUES ('k','\"v\"','now')")
        keeper.commit()
        assert Path(str(db) + "-wal").stat().st_size > 0
        full_plan = space.plan_space(db, migration=True, clone_backed=False)
        clone_plan = space.plan_space(db, migration=True, clone_backed=True)
        assert clone_plan.required_bytes < full_plan.required_bytes

        before = protected_bytes(db)
        free(monkeypatch, clone_plan.required_bytes)
        monkeypatch.setattr(space, "supports_filesystem_clone", lambda *a, **kw: False)
        monkeypatch.setattr(
            backups, "_try_clone_sqlite_snapshot", lambda *a, **kw: pytest.fail("non-clone volume tried clone")
        )

        with pytest.raises(space.InsufficientMigrationSpaceError) as exc_info:
            migrations.run_migrations(db, revision="20261112_0088")
        assert exc_info.value.startup_refusal["nothing_changed"] is True
        assert protected_bytes(db) == before
