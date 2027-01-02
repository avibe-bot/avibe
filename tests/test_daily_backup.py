"""The copy a program layer needs: taken from a database that is in use, and complete."""

from __future__ import annotations

import shutil
import sqlite3
import sys
import threading
from contextlib import closing
from datetime import date, datetime, timedelta

import pytest

from storage import daily_backup

NOW = datetime(2026, 12, 31, 18, 0, 0)
REAL_PLATFORM = sys.platform


def free(monkeypatch, gigabytes):
    monkeypatch.setattr(daily_backup.shutil, "disk_usage", lambda path: type("Usage", (), {"free": gigabytes << 30}))


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(daily_backup.paths, "get_state_backups_dir", lambda: tmp_path / "backups")
    monkeypatch.setattr(daily_backup.sys, "platform", "linux")
    free(monkeypatch, 100)
    if sys.platform != "darwin":
        # Hosted runners' disks cannot clone; the order of the two copies is what is tested.
        monkeypatch.setattr(daily_backup, "_clone_file", lambda source, target: shutil.copyfile(source, target))
    database = tmp_path / "vibe.sqlite"
    with closing(sqlite3.connect(database)) as conn:
        conn.executescript(
            "PRAGMA journal_mode = WAL; CREATE TABLE alembic_version (version_num TEXT);"
            "INSERT INTO alembic_version VALUES ('0162'); CREATE TABLE pairs (left INTEGER, right INTEGER);"
        )
    return database


def rows(path):
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return conn.execute("SELECT count(*), sum(left), sum(right) FROM pairs").fetchone()


def test_a_copy_made_under_writes_and_checkpoints_is_one_committed_moment(home, tmp_path):
    stop, failures = threading.Event(), []

    def write():
        try:
            with closing(sqlite3.connect(home, timeout=20, isolation_level=None)) as conn:
                conn.execute("PRAGMA wal_autocheckpoint = 3")
                number = 0
                # A moment between two writes, as every real writer leaves one: SQLite does not queue, and whoever
                # waits sleeps up to 100 ms between two tries. Without a gap the copy may find none for its 10 s.
                while not stop.wait(0.001):
                    number += 1
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute("INSERT INTO pairs VALUES (?, 0)", (number,))
                    conn.execute("UPDATE pairs SET right = left WHERE left = ?", (number,))
                    conn.execute("COMMIT")
                    conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.Error as exc:
            failures.append(exc)

    writer = threading.Thread(target=write)
    writer.start()
    try:
        for minute in range(12):
            copy = daily_backup.make_copy(before="7301-0123456789ab", now=NOW + timedelta(minutes=minute), source=home)
            assert not list(copy.parent.glob(".*.partial*")) and not list(copy.parent.glob("*-shm"))
            # Open in a separate directory with its sibling -wal so verification never touches the backup dir.
            check_dir = tmp_path / f"check_{minute}"
            check_dir.mkdir()
            shutil.copyfile(copy, check_dir / "vibe.sqlite")
            copy_wal = copy.with_name(f"{copy.name}-wal")
            if copy_wal.exists():
                shutil.copyfile(copy_wal, check_dir / "vibe.sqlite-wal")
            count, left, right = rows(check_dir / "vibe.sqlite")
            assert left == right and (count == 0 or left == count * (count + 1) // 2)
    finally:
        stop.set()
        writer.join()
    assert failures == []
    daily_backup.keep_room()
    assert not list(copy.parent.glob(".*")) and not list(copy.parent.glob("*-shm"))


def test_copy_keeps_wal_beside_main_without_replay_and_missing_wal_shows_gap(home, tmp_path, monkeypatch):
    fsynced: list[str] = []
    real_fsync = daily_backup._fsync_file

    def tracked_fsync(path):
        fsynced.append(path.name)
        return real_fsync(path)

    monkeypatch.setattr(daily_backup, "_fsync_file", tracked_fsync)
    with closing(sqlite3.connect(home)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.execute("INSERT INTO pairs VALUES (1, 1)")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        # Row 2 lives ONLY in the WAL — never checkpointed into main.
        conn.execute("INSERT INTO pairs VALUES (2, 2)")
        conn.commit()

        copy = daily_backup.make_copy(now=NOW, source=home)
        copy_wal = copy.with_name(f"{copy.name}-wal")
        assert copy_wal.is_file() and copy_wal.stat().st_size > 0
        assert not copy.with_name(f"{copy.name}-shm").exists()
        # Only the cloned WAL is fsynced before publishing — never the multi-GB main file.
        assert any(name.endswith("-wal") for name in fsynced)
        assert not any(name.endswith(".partial") or name.endswith(".sqlite") for name in fsynced)

        # Copying BOTH main + -wal into another directory recovers every committed row cleanly.
        both_dir = tmp_path / "recover_both"
        both_dir.mkdir()
        shutil.copyfile(copy, both_dir / "vibe.sqlite")
        shutil.copyfile(copy_wal, both_dir / "vibe.sqlite-wal")
        assert rows(both_dir / "vibe.sqlite") == (2, 3, 3)

        # Contrast: copying ONLY the main file without -wal proves the WAL was NOT replayed into main.
        main_only_dir = tmp_path / "recover_main_only"
        main_only_dir.mkdir()
        shutil.copyfile(copy, main_only_dir / "vibe.sqlite")
        assert rows(main_only_dir / "vibe.sqlite") == (1, 1, 1)


def test_a_copy_of_a_linked_database_has_what_is_only_in_its_wal(home, tmp_path):
    link = tmp_path / "state" / "vibe.sqlite"
    link.parent.mkdir()
    link.symlink_to(home)
    with closing(sqlite3.connect(home)) as conn:  # Open, so that the WAL stays.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.execute("INSERT INTO pairs VALUES (7, 7)")
        conn.commit()
        assert rows(daily_backup.make_copy(now=NOW, source=link)) == (1, 7, 7)


def _backup_dbs(directory):
    return sorted(path.name for path in directory.iterdir() if path.name.endswith(".sqlite"))


def test_one_copy_a_day_and_the_last_two_are_kept(home):
    for day in range(10):
        daily_backup.make_copy(now=NOW + timedelta(days=day), source=home)
    daily_backup.keep_room()
    directory = daily_backup.daily_backup_dir()
    assert _backup_dbs(directory) == [f"{(date(2026, 12, 31) + timedelta(days=day)).isoformat()}.sqlite" for day in range(8, 10)]
    # Retired days also had their -wal sidecars removed cleanly (no orphan WALs or .deleting.* leftovers).
    for entry in directory.iterdir():
        assert entry.name.startswith(("2027-01-08.sqlite", "2027-01-09.sqlite"))
    assert daily_backup.has_copy_of(date(2027, 1, 9)) and not daily_backup.has_copy_of(date(2027, 1, 10))
    first = daily_backup.make_copy(now=NOW + timedelta(days=9), source=home)
    written = first.stat().st_mtime_ns
    assert daily_backup.make_copy(now=NOW + timedelta(days=9), source=home).stat().st_mtime_ns == written


def test_a_disk_that_fills_up_gets_its_space_back_and_a_full_one_gets_no_copy(home, monkeypatch):
    kept = lambda: _backup_dbs(daily_backup.daily_backup_dir())  # noqa: E731
    daily_backup.keep_room()  # No copy yet, and nothing to do.
    for day in range(3):
        newest = daily_backup.make_copy(now=NOW + timedelta(days=day), source=home)
    daily_backup.keep_room()
    assert len(kept()) == 2
    free(monkeypatch, 15)
    daily_backup.keep_room()
    assert kept() == [newest.name]
    free(monkeypatch, 100)
    before = daily_backup.make_copy(before="7301-0123456789ab", now=NOW + timedelta(days=2, hours=3), source=home)
    free(monkeypatch, 15)
    daily_backup.keep_room()
    assert kept() == [before.name]  # The one right before the change is the newest of that day.
    free(monkeypatch, 5)
    daily_backup.keep_room()
    assert kept() == []
    assert list(daily_backup.daily_backup_dir().iterdir()) == []
    with pytest.raises(daily_backup.DailyBackupError, match="less than 10 GB"):
        daily_backup.make_copy(now=NOW, source=home)


def test_failed_new_copy_never_deletes_existing_copies_and_deleting_remnants_are_swept(home, monkeypatch):
    day1 = daily_backup.make_copy(now=NOW, source=home)
    day2 = daily_backup.make_copy(now=NOW + timedelta(days=1), source=home)
    directory = daily_backup.daily_backup_dir()

    # Simulate an interrupted chunked deletion from an earlier crash: must never be listed as a backup.
    half = directory / ".deleting.2026-12-29.sqlite.999.deadbeef"
    half.write_bytes(b"half")
    assert not daily_backup.has_copy_of(date(2026, 12, 29))
    assert _backup_dbs(directory) == [day1.name, day2.name]

    # keep_room sweeps .deleting.* even when plenty of disk space is free.
    daily_backup.keep_room()
    assert not half.exists()

    # If creating day3 fails while disk has room, day1 and day2 MUST both remain intact.
    def fail_clone(source, target):
        raise OSError(5, "injected disk error")

    monkeypatch.setattr(daily_backup, "_clone_file", fail_clone)
    with pytest.raises(daily_backup.DailyBackupError, match="injected disk error"):
        daily_backup.make_copy(now=NOW + timedelta(days=2), source=home)
    assert day1.exists() and day2.exists()


def test_no_copy_leaves_nothing_behind_and_says_why(home, monkeypatch):
    def broken(source, target):
        target.write_bytes(b"half")
        raise OSError(45, "not supported")

    monkeypatch.setattr(daily_backup, "_clone_file", broken)
    with pytest.raises(daily_backup.DailyBackupError, match="not supported"):
        daily_backup.make_copy(now=NOW, source=home)
    assert list(daily_backup.daily_backup_dir().iterdir()) == []


@pytest.mark.skipif(REAL_PLATFORM != "darwin", reason="Time Machine is a Mac's")
def test_time_machine_does_not_take_every_copy_for_a_new_database(home, monkeypatch):
    import plistlib
    import subprocess

    monkeypatch.setattr(daily_backup.sys, "platform", "darwin")
    directory = daily_backup.make_copy(now=NOW, source=home).parent
    value = subprocess.run(["/usr/bin/xattr", "-px", daily_backup._NOT_BACKED_UP, str(directory)], capture_output=True, text=True, check=True)
    assert plistlib.loads(bytes.fromhex(value.stdout)) == "com.apple.backupd"


def test_what_a_copy_that_was_cut_off_left_is_removed_by_the_next(home):
    directory = daily_backup.daily_backup_dir()
    directory.mkdir(parents=True)
    for name in (
        ".2026-12-30.sqlite.partial",
        ".2026-12-30-180000-before-7301-a.sqlite.partial-wal",
        "2026-12-28.sqlite-wal",
        ".deleting.2026-12-27.sqlite.123.abcd",
    ):
        (directory / name).write_bytes(b"half")
    made = daily_backup.make_copy(now=NOW, source=home)
    # make_copy only retires leftovers fast under the lock; keep_room finishes sweeping outside the lock.
    assert _backup_dbs(directory) == [made.name]
    assert not (directory / "2026-12-28.sqlite-wal").exists()
    daily_backup.keep_room()
    assert not list(directory.glob(".*"))


def test_make_copy_before_defers_truncation_to_keep_room_outside_daily_lock(home, monkeypatch):
    from storage import gentle_unlink as gu
    from storage.lock import MigrationFileLock

    directory = daily_backup.daily_backup_dir()
    # Two existing pre-change copies; the oldest will be retired when the third is made.
    c1 = daily_backup.make_copy(before="7301-a", now=NOW, source=home)
    c2 = daily_backup.make_copy(before="7301-b", now=NOW + timedelta(minutes=1), source=home)
    # Make c1 large enough to trigger chunked truncation under lowered threshold.
    monkeypatch.setattr(gu, "GENTLE_UNLINK_THRESHOLD_BYTES", 2048)
    monkeypatch.setattr(gu, "GENTLE_UNLINK_CHUNK_BYTES", 1024)
    monkeypatch.setattr(gu, "GENTLE_UNLINK_PAUSE_SECONDS", 0.0)
    c1.write_bytes(b"X" * 4096)

    truncates: list[int] = []
    real_ftruncate = gu.os.ftruncate
    in_truncate = threading.Event()
    proceed = threading.Event()

    def tracked_ftruncate(fd, size):
        truncates.append(size)
        in_truncate.set()
        assert proceed.wait(5)
        return real_ftruncate(fd, size)

    monkeypatch.setattr(gu.os, "ftruncate", tracked_ftruncate)

    # 1. make_copy(before=...) returns immediately with c1 renamed to .deleting.* and NOT yet truncated!
    c3 = daily_backup.make_copy(before="7301-c", now=NOW + timedelta(minutes=2), source=home)
    assert not c1.exists() and c2.exists() and c3.exists()
    deleting = [p for p in directory.iterdir() if p.name.startswith(gu.DELETING_PREFIX) and "7301-a" in p.name]
    assert len(deleting) == 1
    assert deleting[0].stat().st_size == 4096
    assert truncates == []

    # 2. While keep_room() is truncating outside .daily.lock, another caller can immediately take .daily.lock!
    sweeper = threading.Thread(target=daily_backup.keep_room)
    sweeper.start()
    try:
        assert in_truncate.wait(5)
        with MigrationFileLock(directory.with_name(".daily.lock"), timeout_seconds=0):
            pass
    finally:
        proceed.set()
        sweeper.join(5)
    assert not sweeper.is_alive()
    assert truncates  # Actually chunk-truncated during keep_room()
    assert not list(directory.glob(f"{gu.DELETING_PREFIX}*"))


def test_two_that_want_the_same_copy_at_once_get_one_whole_copy(home, monkeypatch):
    clone, inside, most = daily_backup.clone_live_database, [0], [0]

    def slow(source, target):
        inside[0] += 1
        most[0] = max(most[0], inside[0])
        clone(source, target)
        inside[0] -= 1

    monkeypatch.setattr(daily_backup, "clone_live_database", slow)
    made, together = [], threading.Barrier(4)

    def one(before):
        together.wait()
        made.append(daily_backup.make_copy(before=before, now=NOW, source=home))

    threads = [threading.Thread(target=one, args=(before,)) for before in (None, None, "7301-a", None)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert (len(made), len(set(made)), most) == (4, 2, [1])
    assert all(rows(path) for path in set(made))


def test_restore_sqlite_backup_recovers_wal_only_row_from_cloned_backup(tmp_path, monkeypatch):
    from config import paths as config_paths
    from storage import backups
    from vibe import runtime

    home_dir = tmp_path / "home"
    state_dir = home_dir / "state"
    state_dir.mkdir(parents=True)
    db_path = state_dir / "vibe.sqlite"
    monkeypatch.setenv("AVIBE_HOME", str(home_dir))
    monkeypatch.setattr(config_paths, "get_vibe_remote_dir", lambda: home_dir)
    monkeypatch.setattr(config_paths, "get_state_dir", lambda: state_dir)
    monkeypatch.setattr(config_paths, "get_state_backups_dir", lambda: state_dir / "backups")
    monkeypatch.setattr(config_paths, "get_sqlite_state_path", lambda: db_path)
    monkeypatch.setattr(daily_backup.sys, "platform", "linux")
    monkeypatch.setattr(daily_backup, "_clone_file", shutil.copyfile)

    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(
            "PRAGMA journal_mode = WAL;"
            "CREATE TABLE alembic_version (version_num TEXT);"
            "INSERT INTO alembic_version VALUES ('20261112_0087');"
            "CREATE TABLE pairs (left INTEGER, right INTEGER);"
            "INSERT INTO pairs VALUES (1, 1);"
        )
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.execute("INSERT INTO pairs VALUES (2, 2)")
        conn.commit()
        backup_dir = state_dir / "backups" / "avibe-sqlite-migration-20261231T180000Z"
        backup_dir.mkdir(parents=True)
        daily_backup.clone_live_database(db_path, backup_dir / "vibe.sqlite")
        assert (backup_dir / "vibe.sqlite-wal").is_file()
        (backup_dir / "manifest.json").write_text(
            '{"schema_version":1,"managed_by":"avibe","kind":"sqlite-migration","created_at":"2026-12-31T18:00:00+00:00","database":"vibe.sqlite","from_revisions":["20261112_0087"],"to_revisions":["20261112_0088"],"copy_method":"filesystem_clone"}\n',
            encoding="utf-8",
        )
        # Mutate live DB after backup so restore must bring back the exact cloned WAL state.
        conn.execute("DELETE FROM pairs")
        conn.commit()

    monkeypatch.setattr(runtime, "offline_maintenance", lambda: closing(type("C", (), {"close": lambda self: None})()))
    monkeypatch.setattr(backups, "_check_restore_boundaries", lambda *_a, **_kw: None)
    backups.restore_sqlite_backup(backup_dir, db_path)
    assert rows(db_path) == (2, 3, 3)
    assert not (backup_dir / "vibe.sqlite-shm").exists()


def test_migration_backup_sweeps_deleting_remnants_when_live_clone_verify_fails(tmp_path, monkeypatch):
    from storage import backups, gentle_unlink as gu

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(
            "PRAGMA journal_mode = WAL;"
            "CREATE TABLE alembic_version (version_num TEXT);"
            "INSERT INTO alembic_version VALUES ('20261112_0087');"
            "CREATE TABLE pairs (left INTEGER, right INTEGER);"
            "INSERT INTO pairs VALUES (1, 1);"
        )
        conn.commit()

    # Lower threshold so clone_live_database's finally renames staged to .deleting.* on failure.
    monkeypatch.setattr(gu, "GENTLE_UNLINK_THRESHOLD_BYTES", 1024)
    monkeypatch.setattr(gu, "GENTLE_UNLINK_CHUNK_BYTES", 1024)
    monkeypatch.setattr(gu, "GENTLE_UNLINK_PAUSE_SECONDS", 0.0)
    monkeypatch.setattr(daily_backup, "_clone_file", shutil.copyfile)
    monkeypatch.setattr(backups, "supports_filesystem_clone", lambda *_a, **_kw: True)
    monkeypatch.setattr(backups, "_try_clone_sqlite_snapshot", lambda *_a, **_kw: False)

    real_connect = daily_backup.sqlite3.connect
    failed_once = [False]

    def fail_ro_verify(target, *args, **kwargs):
        if isinstance(target, str) and ".partial?mode=ro" in target and not failed_once[0]:
            failed_once[0] = True
            raise sqlite3.DatabaseError("injected read-only verify failure")
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(daily_backup.sqlite3, "connect", fail_ro_verify)
    backup_dir = backups.create_sqlite_migration_backup(
        db_path,
        backups_dir=state_dir / "backups",
        to_revisions=["20261112_0088"],
        clone_first=True,
        fallback_migration_space={"backup_bytes": 1, "working_bytes": 1},
    )
    assert failed_once == [True]
    assert not list(backup_dir.glob(f"{gu.DELETING_PREFIX}*"))
    assert sorted(p.name for p in backup_dir.iterdir()) == ["manifest.json", "vibe.sqlite"]


def test_prune_sweeps_quota_eviction_before_evicting_kept_copy_under_disk_pressure(home, monkeypatch):
    from storage import gentle_unlink as gu

    directory = daily_backup.daily_backup_dir()
    d1 = daily_backup.make_copy(now=NOW, source=home)
    d2 = daily_backup.make_copy(now=NOW + timedelta(days=1), source=home)
    # Simulate 19 GiB free while 3rd copy is made; sweeping d1 restores free space to 22 GiB (> 20 GiB floor).
    free_gb = [19]
    monkeypatch.setattr(daily_backup.shutil, "disk_usage", lambda _p: type("Usage", (), {"free": free_gb[0] << 30}))
    monkeypatch.setattr(gu, "GENTLE_UNLINK_THRESHOLD_BYTES", 1024)
    monkeypatch.setattr(gu, "GENTLE_UNLINK_CHUNK_BYTES", 1024)
    monkeypatch.setattr(gu, "GENTLE_UNLINK_PAUSE_SECONDS", 0.0)
    d1.write_bytes(b"Q" * 4096)

    real_sweep = daily_backup.sweep_deleting_files

    def sweep_frees_space(path, **kwargs):
        n = real_sweep(path, **kwargs)
        if n > 0:
            free_gb[0] = 22
        return n

    monkeypatch.setattr(daily_backup, "sweep_deleting_files", sweep_frees_space)

    # make_copy makes d3, retires ONLY quota-excess d1 (leaving d2 + d3 intact until d1 is swept!).
    d3 = daily_backup.make_copy(now=NOW + timedelta(days=2), source=home)
    assert not d1.exists() and d2.exists() and d3.exists()

    # keep_room sweeps d1 -> free space rises to 22 GiB -> d2 is NOT prematurely evicted!
    daily_backup.keep_room()
    assert _backup_dbs(directory) == [d2.name, d3.name]
    assert not list(directory.glob(f"{gu.DELETING_PREFIX}*"))
