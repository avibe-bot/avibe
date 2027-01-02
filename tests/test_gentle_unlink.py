"""Tests for incremental background-priority file deletion (storage/gentle_unlink.py)."""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest

from storage import backups, gentle_unlink as gu


def test_gentle_unlink_small_file_unlinks_directly_without_truncate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "small.sqlite"
    target.write_bytes(b"x" * 1024)
    truncates: list[int] = []
    monkeypatch.setattr(gu.os, "ftruncate", lambda fd, size: truncates.append(size))

    assert gu.gentle_unlink(target, threshold_bytes=4096, chunk_bytes=512, pause_seconds=0) is True
    assert not target.exists()
    assert truncates == []


def test_gentle_unlink_large_file_renames_first_then_truncates_in_chunks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "2027-01-01.sqlite"
    target.write_bytes(b"A" * 5000)

    events: list[tuple[str, object]] = []
    real_replace = os.replace
    real_ftruncate = os.ftruncate

    def tracked_replace(src, dst):
        events.append(("replace", (Path(src).name, Path(dst).name)))
        return real_replace(src, dst)

    def tracked_ftruncate(fd, size):
        # The original backup name must already be gone before any truncation starts.
        assert not target.exists()
        events.append(("ftruncate", size))
        return real_ftruncate(fd, size)

    monkeypatch.setattr(gu.os, "replace", tracked_replace)
    monkeypatch.setattr(gu.os, "ftruncate", tracked_ftruncate)
    monkeypatch.setattr(gu.time, "sleep", lambda s: events.append(("sleep", s)))

    assert gu.gentle_unlink(target, threshold_bytes=2048, chunk_bytes=1500, pause_seconds=0.01) is True
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []

    assert events[0][0] == "replace"
    src_name, dst_name = events[0][1]
    assert src_name == "2027-01-01.sqlite"
    assert dst_name.startswith(gu.DELETING_PREFIX)
    trunc_sizes = [val for kind, val in events if kind == "ftruncate"]
    assert trunc_sizes == [3500, 2000, 500, 0]
    sleeps = [val for kind, val in events if kind == "sleep"]
    assert sleeps == [0.01, 0.01, 0.01]


def test_gentle_unlink_never_truncates_symlink_target(tmp_path: Path) -> None:
    real = tmp_path / "real.sqlite"
    real.write_bytes(b"important" * 1000)
    link = tmp_path / "link.sqlite"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks unavailable in this environment")

    assert gu.gentle_unlink(link, threshold_bytes=10, chunk_bytes=10, pause_seconds=0) is True
    assert not link.exists() and not link.is_symlink()
    assert real.read_bytes() == b"important" * 1000


def test_gentle_unlink_unlinks_multiply_hardlinked_files_without_truncating(tmp_path: Path) -> None:
    payload = b"retained-snapshot-bytes" * 400
    a = tmp_path / "backup_a.sqlite"
    b = tmp_path / "retained_link.sqlite"
    a.write_bytes(payload)
    os.link(a, b)
    assert a.stat().st_nlink == 2

    assert gu.gentle_unlink(a, threshold_bytes=100, chunk_bytes=128, pause_seconds=0) is True
    assert not a.exists()
    assert b.read_bytes() == payload
    assert b.stat().st_nlink == 1


def test_sweep_deleting_files_finishes_interrupted_truncation_and_ignores_other_files(tmp_path: Path) -> None:
    keep = tmp_path / "2027-01-03.sqlite"
    keep.write_bytes(b"live-copy")
    half = tmp_path / f"{gu.DELETING_PREFIX}2027-01-01.sqlite.999.12345"
    half.write_bytes(b"half-truncated" * 500)
    unrelated_dir = tmp_path / f"{gu.DELETING_PREFIX}subdir"
    unrelated_dir.mkdir()

    removed = gu.sweep_deleting_files(tmp_path, threshold_bytes=100, chunk_bytes=512, pause_seconds=0)
    assert removed == 1
    assert not half.exists()
    assert keep.read_bytes() == b"live-copy"
    assert unrelated_dir.is_dir()


def test_migration_backup_pruning_truncates_nothing_and_sweep_stops_on_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "state" / "vibe.sqlite"
    src.parent.mkdir(parents=True)
    with closing(sqlite3.connect(src)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        db.execute("INSERT INTO alembic_version(version_num) VALUES ('v0')")
        db.execute("CREATE TABLE pad (b BLOB)")
        db.executemany("INSERT INTO pad VALUES (?)", [(b"x" * 65536,) for _ in range(20)])
        db.commit()

    monkeypatch.setattr(gu, "GENTLE_UNLINK_THRESHOLD_BYTES", 1 << 20)
    monkeypatch.setattr(gu, "GENTLE_UNLINK_CHUNK_BYTES", 1 << 18)
    monkeypatch.setattr(gu, "GENTLE_UNLINK_PAUSE_SECONDS", 0)
    cuts: list[int] = []
    real_ftruncate = os.ftruncate
    cancel = threading.Event()

    def tracked_cut(fd: int, size: int) -> None:
        cuts.append(size)
        real_ftruncate(fd, size)
        if len(cuts) == 3:
            cancel.set()

    monkeypatch.setattr(gu.os, "ftruncate", tracked_cut)

    backups_dir = src.parent / "backups"
    for k in range(5):
        with closing(sqlite3.connect(src)) as db:
            db.execute("UPDATE alembic_version SET version_num = ?", (f"v{k}",))
            db.commit()
        created = backups.create_sqlite_migration_backup(
            src,
            backups_dir=backups_dir,
            to_revisions={f"v{k + 1}"},
        )
        assert created.is_dir()
        backups.prune_state_backups(backups_dir, json_retention=None)

    assert not cuts
    discarded = [p for p in backups_dir.iterdir() if p.name.startswith(gu.DELETING_PREFIX)]
    assert len(discarded) == 3
    assert len([p for p in backups_dir.iterdir() if p.is_dir()]) == 2

    backups.sweep_discarded(src, cancel)
    assert len(cuts) == 3
    assert len([p for p in backups_dir.iterdir() if p.name.startswith(gu.DELETING_PREFIX)]) == 3

    backups.sweep_discarded(src)
    assert not [p for p in backups_dir.iterdir() if p.name.startswith(gu.DELETING_PREFIX)]
    assert src.exists()


def test_nothing_is_unlinked_while_we_hold_it_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "x.sqlite"
    target.write_bytes(b"a" * 5000)
    held: set[int] = set()
    real_open, real_close, real_unlink = os.open, os.close, Path.unlink

    def tracked_open(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        held.add(fd)
        return fd

    def tracked_close(fd: int) -> None:
        held.discard(fd)
        real_close(fd)

    def tracked_unlink(self: Path, *args, **kwargs):
        assert not held, "Windows refuses to unlink a file while a handle to it is still open"
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(gu.os, "open", tracked_open)
    monkeypatch.setattr(gu.os, "close", tracked_close)
    monkeypatch.setattr(Path, "unlink", tracked_unlink)

    assert gu.gentle_unlink(target, threshold_bytes=100, chunk_bytes=1000, pause_seconds=0) is True
    assert not target.exists()


def test_sweeper_persists_directory_entry_before_truncating(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    discarded = tmp_path / f"{gu.DELETING_PREFIX}old.sqlite.1.abcd"
    discarded.write_bytes(b"z" * 4096)
    events: list[str] = []
    real_ftruncate = os.ftruncate

    monkeypatch.setattr(gu, "_fsync_dir_best_effort", lambda _d: events.append("fsync_dir"))
    monkeypatch.setattr(gu.os, "ftruncate", lambda fd, size: (events.append("ftruncate"), real_ftruncate(fd, size)))

    assert gu.sweep_deleting_files(tmp_path, threshold_bytes=100, chunk_bytes=1024, pause_seconds=0) == 1
    assert not discarded.exists()
    assert events[0] == "fsync_dir"
    assert "ftruncate" in events[1:]


def test_offline_restore_reclaims_discarded_staging_before_and_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    target = state / "vibe.sqlite"
    with closing(sqlite3.connect(target)) as db:
        db.execute("CREATE TABLE t (x INT)")
        db.execute("INSERT INTO t VALUES (1)")
        db.commit()
    backup_dir = state / "backups" / "sqlite-migration-test"
    backup_dir.mkdir(parents=True)
    with closing(sqlite3.connect(backup_dir / "vibe.sqlite")) as db:
        db.execute("CREATE TABLE t (x INT)")
        db.execute("INSERT INTO t VALUES (2)")
        db.commit()
    (backup_dir / "manifest.json").write_text('{"schema_version": 1}\n', encoding="utf-8")

    monkeypatch.setattr(gu, "GENTLE_UNLINK_THRESHOLD_BYTES", 100)
    monkeypatch.setattr(gu, "GENTLE_UNLINK_CHUNK_BYTES", 1024)
    monkeypatch.setattr(gu, "GENTLE_UNLINK_PAUSE_SECONDS", 0)

    # Plant both a stale .restoring file and a previously discarded .deleting.* remnant.
    stale = state / "vibe.sqlite.restoring"
    stale.write_bytes(b"s" * 4096)
    prev_discarded = state / f"{gu.DELETING_PREFIX}vibe.sqlite.restoring.99.abcd"
    prev_discarded.write_bytes(b"d" * 4096)

    seen_deleting_during_backup: list[list[str]] = []
    real_connect = backups.sqlite3.connect

    def checking_connect(arg, *a, **kw):
        if Path(str(arg)) == stale:
            seen_deleting_during_backup.append(
                [p.name for p in state.iterdir() if p.name.startswith(gu.DELETING_PREFIX)]
            )
        return real_connect(arg, *a, **kw)

    monkeypatch.setattr(backups.sqlite3, "connect", checking_connect)
    backups._restore_sqlite_backup_locked(backup_dir, target)
    assert seen_deleting_during_backup == [[]]
    assert not [p for p in state.iterdir() if p.name.startswith(gu.DELETING_PREFIX)]
    with closing(sqlite3.connect(target)) as db:
        assert db.execute("SELECT x FROM t").fetchall() == [(2,)]

    # Also verify a failed offline restore reclaims its own partial staging copy without masking the error.
    monkeypatch.setattr(backups.sqlite3, "connect", real_connect)
    monkeypatch.setattr(backups, "_fsync_file", lambda _p: (_ for _ in ()).throw(OSError("simulated disk full")))
    with pytest.raises(OSError, match="simulated disk full"):
        backups._restore_sqlite_backup_locked(backup_dir, target)
    assert not stale.exists()
    assert not [p for p in state.iterdir() if p.name.startswith(gu.DELETING_PREFIX)]
