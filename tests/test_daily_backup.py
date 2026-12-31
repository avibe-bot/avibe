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
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return conn.execute("SELECT count(*), sum(left), sum(right) FROM pairs").fetchone()


def test_a_copy_made_under_writes_and_checkpoints_is_one_committed_moment(home):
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
            count, left, right = rows(copy)
            assert left == right and (count == 0 or left == count * (count + 1) // 2)
    finally:
        stop.set()
        writer.join()
    assert failures == []
    assert not list(copy.parent.glob(".*")) and not list(copy.parent.glob("*-wal"))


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


def test_one_copy_a_day_and_the_last_two_are_kept(home):
    for day in range(10):
        daily_backup.make_copy(now=NOW + timedelta(days=day), source=home)
    names = sorted(path.name for path in daily_backup.daily_backup_dir().iterdir())
    assert names == [f"{(date(2026, 12, 31) + timedelta(days=day)).isoformat()}.sqlite" for day in range(8, 10)]
    assert daily_backup.has_copy_of(date(2027, 1, 9)) and not daily_backup.has_copy_of(date(2027, 1, 10))
    first = daily_backup.make_copy(now=NOW + timedelta(days=9), source=home)
    written = first.stat().st_mtime_ns
    assert daily_backup.make_copy(now=NOW + timedelta(days=9), source=home).stat().st_mtime_ns == written


def test_a_disk_that_fills_up_gets_its_space_back_and_a_full_one_gets_no_copy(home, monkeypatch):
    kept = lambda: sorted(path.name for path in daily_backup.daily_backup_dir().iterdir())  # noqa: E731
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
    with pytest.raises(daily_backup.DailyBackupError, match="less than 10 GB"):
        daily_backup.make_copy(now=NOW, source=home)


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
    for name in (".2026-12-30.sqlite.partial", ".2026-12-30-180000-before-7301-a.sqlite.partial-wal"):
        (directory / name).write_bytes(b"half")
    made = daily_backup.make_copy(now=NOW, source=home)
    assert list(directory.iterdir()) == [made]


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
