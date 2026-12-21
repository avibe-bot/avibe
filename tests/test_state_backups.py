from __future__ import annotations

import errno
import json
import os
import shutil
import sqlite3
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import pytest

from storage import backups
from storage.backups import (
    SQLITE_BACKUP_RETENTION,
    _JSON_BACKUP_RE,
    create_sqlite_migration_backup,
    prune_state_backups,
)
from storage.background import SQLiteBackgroundTaskStore
from storage.importer import _backup_json_state, ensure_sqlite_state
from storage.migrations import run_migrations
from tests.fixtures.post_cut_graph import NEXT, successor  # noqa: F401 -- pytest fixture

def _legacy_json_backup(backups_dir: Path, timestamp: str) -> Path:
    path = backups_dir / f"sqlite-state-migration-{timestamp}"
    path.mkdir(parents=True)
    (path / "manifest.json").write_text(
        json.dumps({"created_at": "2026-07-01T00:00:00+00:00", "files": {}}),
        encoding="utf-8",
    )
    return path


def _legacy_sqlite_backup(backups_dir: Path, name: str) -> Path:
    path = backups_dir / name
    path.write_bytes(b"sqlite backup")
    path.with_name(path.name + "-wal").write_bytes(b"wal")
    path.with_name(path.name + "-shm").write_bytes(b"shm")
    return path


def _table_exists(db_path: Path, table: str) -> bool:
    with sqlite3.connect(db_path) as conn:
        return conn.execute(
            "select 1 from sqlite_master where type = 'table' and name = ?", (table,)
        ).fetchone() is not None


def _sqlite_backup_roots(backups_dir: Path) -> list[str]:
    """Names in the sqlite rollback window.

    Legacy copies keep -wal/-shm companions beside them, and JSON snapshots are
    a separate window with its own bound despite the similar name. Derive that
    exclusion from the module's own pattern rather than restating it here.
    """

    return sorted(
        path.name
        for path in backups_dir.iterdir()
        if not path.name.endswith(("-wal", "-shm")) and not _JSON_BACKUP_RE.fullmatch(path.name)
    )


def test_prune_state_backups_keeps_bounded_rollbacks_and_unknown_files(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    backups_dir = state_dir / "backups"
    backups_dir.mkdir(parents=True)
    json_backups = [
        _legacy_json_backup(backups_dir, f"2026070{day}T010000Z")
        for day in range(1, 6)
    ]
    sqlite_backups = [
        _legacy_sqlite_backup(backups_dir, f"vibe-pre-0026-repair-2026070{day}T020000Z.sqlite")
        for day in range(1, 5)
    ]
    unknown = backups_dir / "manual-keep.sqlite"
    unknown.write_bytes(b"user managed")
    active_named = [backups_dir / name for name in ("vibe.sqlite", "vibe.sqlite-wal", "vibe.sqlite-shm")]
    for path in active_named:
        path.write_bytes(b"not a managed backup")

    removed = prune_state_backups(backups_dir)

    assert set(removed) == set(json_backups[:2] + sqlite_backups[:2])
    assert all(not path.exists() for path in json_backups[:2])
    assert all(path.exists() for path in json_backups[2:])
    for path in sqlite_backups[:2]:
        assert not path.exists()
        assert not path.with_name(path.name + "-wal").exists()
        assert not path.with_name(path.name + "-shm").exists()
    assert all(path.exists() for path in sqlite_backups[2:])
    assert unknown.read_bytes() == b"user managed"
    assert all(path.exists() for path in active_named)


def test_prune_state_backups_preserves_invalid_or_incomplete_candidates(tmp_path: Path) -> None:
    backups_dir = tmp_path / "backups"
    incomplete = backups_dir / "sqlite-state-migration-20260701T010000Z"
    incomplete.mkdir(parents=True)
    invalid = backups_dir / "avibe-sqlite-migration-20260701T010000Z"
    invalid.mkdir()
    (invalid / "manifest.json").write_text("{}", encoding="utf-8")
    invalid_date = backups_dir / "sqlite-state-migration-20269999T999999Z"
    invalid_date.mkdir()
    (invalid_date / "manifest.json").write_text(
        json.dumps({"created_at": "invalid", "files": {}}),
        encoding="utf-8",
    )

    assert prune_state_backups(backups_dir, json_retention=0, sqlite_retention=0) == []
    assert incomplete.exists()
    assert invalid.exists()
    assert invalid_date.exists()


def _completed_sqlite_backup(root: Path, day: int, *, position: int | None = None) -> Path:
    point = root / f"avibe-sqlite-migration-202607{day:02}T010000Z"
    point.mkdir(mode=0o700)
    (point / "manifest.json").write_text(json.dumps({
        "schema_version": 1, "managed_by": "avibe", "kind": "sqlite-migration", "database": "vibe.sqlite",
        "from_revisions": [str(day if position is None else position)], "backup_sequence": day,
    }), encoding="utf-8")
    (point / "vibe.sqlite").write_bytes(b"upgrade copy")
    return point


def test_startup_prunes_only_owned_sqlite_files(tmp_path, caplog):
    root = tmp_path / "backups"
    root.mkdir()
    live = tmp_path / "vibe.sqlite"
    live.write_bytes(b"live database")
    evicted, kept1, kept2 = [_completed_sqlite_backup(root, day) for day in (1, 2, 3)]
    unrecognized = _completed_sqlite_backup(root, 4)
    (unrecognized / "manifest.json").write_text('{"managed_by":"someone else"}', encoding="utf-8")
    similar = root / "avibe-sqlite-migration-20260701T010000Z-01"
    similar.mkdir(mode=0o700)
    (similar / "vibe.sqlite.tmp").write_bytes(b"not a name Avibe emits")
    wrong_mode = root / "avibe-sqlite-migration-20260701T010000Z-3"
    wrong_mode.mkdir(mode=0o755)
    wrong_mode.chmod(0o755)
    (wrong_mode / "vibe.sqlite.tmp").write_bytes(b"not private")
    partial = root / "avibe-sqlite-migration-20260701T010000Z-2"
    partial.mkdir(mode=0o700)
    for name in ("vibe.sqlite.tmp", "vibe.sqlite.tmp-journal", "vibe.sqlite"):
        (partial / name).write_bytes(b"interrupted copy")
    manual_partial = root / "avibe-sqlite-migration-20260701T010000Z-4"
    manual_partial.mkdir(mode=0o700)
    (manual_partial / "vibe.sqlite.tmp").write_bytes(b"ambiguous")
    (manual_partial / "note.txt").write_text("keep", encoding="utf-8")
    json_copy = _legacy_json_backup(root, "20260701T010000Z")
    flat = _legacy_sqlite_backup(root, "vibe-pre-0026-repair-20260701T020000Z.sqlite")
    for suffix in ("", "-wal", "-shm", "-journal"):
        (tmp_path / ("vibe.sqlite.restoring" + suffix)).write_bytes(b"interrupted restore")
    for name in ("notes.txt", "vibe.sqlite.replaced", "vibe.sqlite.replaced-wal", "vibe.sqlite.replaced.incoming"):
        (evicted / name).write_bytes(b"preserve")
    (evicted / "vibe.sqlite-shm").write_bytes(b"remove")

    assert backups.prune_sqlite_startup_backups(live) == "ok"
    assert live.read_bytes() == b"live database"
    assert set(path.name for path in evicted.iterdir()) == {
        "notes.txt", "vibe.sqlite.replaced", "vibe.sqlite.replaced-wal", "vibe.sqlite.replaced.incoming",
    }
    assert all(path.read_bytes() == b"preserve" for path in evicted.iterdir())
    assert all((point / "vibe.sqlite").exists() for point in (kept1, kept2, unrecognized))
    assert all(path.exists() for path in (similar, wrong_mode, manual_partial, json_copy))
    assert partial.exists() == (os.name == "nt")
    assert not any(root.glob(flat.name + "*"))
    assert not any(tmp_path.glob("vibe.sqlite.restoring*"))
    backups.prune_sqlite_startup_backups(live)
    assert caplog.text.count("Preserving files outside Avibe's SQLite backup inventory") == 1


def test_count_eviction_does_not_follow_or_unlink_symlinks(tmp_path):
    target = tmp_path / "outside"
    target.write_bytes(b"someone else's file")
    root = tmp_path / "backups"
    root.mkdir()
    candidate = _completed_sqlite_backup(root, 1)
    link = candidate / "vibe.sqlite.tmp"
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    fake = root / "avibe-sqlite-migration-20260702T010000Z"
    fake.symlink_to(candidate, target_is_directory=True)
    linked_root = tmp_path / "linked-backups"
    linked_root.symlink_to(root, target_is_directory=True)

    assert prune_state_backups(linked_root, json_retention=None, sqlite_retention=0) == []
    assert (candidate / "vibe.sqlite").exists()
    assert prune_state_backups(root, json_retention=None, sqlite_retention=0) == [candidate]
    assert set(candidate.iterdir()) == {link}
    assert link.is_symlink() and fake.is_symlink()
    assert target.read_bytes() == b"someone else's file"


def test_startup_leaves_inflight_copy_and_restore_staging_under_writer_lock(tmp_path):
    from storage.lock import MigrationFileLock, migration_lock_path_for

    live = tmp_path / "vibe.sqlite"
    live.touch()
    with MigrationFileLock(migration_lock_path_for(live)):
        partial = tmp_path / "backups" / "avibe-sqlite-migration-20260701T010000Z"
        partial.mkdir(parents=True, mode=0o700)
        staged = tmp_path / "vibe.sqlite.restoring"
        (partial / "vibe.sqlite.tmp").write_bytes(b"copy in progress")
        staged.write_bytes(b"staging in progress")
        observed = []
        worker = threading.Thread(target=lambda: observed.append(backups.prune_sqlite_startup_backups(live)))
        worker.start()
        worker.join(timeout=5)
        assert observed == ["busy"]
        assert (partial / "vibe.sqlite.tmp").read_bytes() == b"copy in progress"
        assert staged.read_bytes() == b"staging in progress"


def test_pruning_resumes_after_interruption_before_unlinking_database(tmp_path, monkeypatch):
    live = tmp_path / "vibe.sqlite"
    live.touch()
    root = tmp_path / "backups"
    root.mkdir()
    copy = _completed_sqlite_backup(root, 1)
    wal = copy / "vibe.sqlite-wal"
    wal.write_bytes(b"sidecar")
    notes = copy / "user.txt"
    notes.write_bytes(b"keep")
    original = os.unlink

    def interrupted(path, *args, **kwargs):
        if Path(path).name == "vibe.sqlite":
            raise KeyboardInterrupt
        original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", interrupted)
        with pytest.raises(KeyboardInterrupt):
            prune_state_backups(root, json_retention=None, sqlite_retention=0)
    assert not wal.exists()
    assert not (copy / "manifest.json").exists()
    assert (copy / "vibe.sqlite").exists()
    assert backups.find_restorable_backup(root, written_at_or_after=0) is None
    assert backups.prune_sqlite_startup_backups(live) == "ok"
    assert list(copy.iterdir()) == [notes]


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory descriptor")
def test_count_eviction_does_not_follow_directory_exchanged_after_admission(tmp_path, monkeypatch):
    root = tmp_path / "backups"
    root.mkdir()
    candidate = _completed_sqlite_backup(root, 1)
    renamed = root / "moved"
    live = tmp_path / "vibe.sqlite"
    live.write_bytes(b"live generation")
    original = backups._fsync_directory_fd

    def exchange_after_mark(fd, path):
        original(fd, path)
        if path == candidate and not renamed.exists():
            # Another process exchanges the pathname after the receipt is
            # retired but before the first data unlink.
            candidate.rename(renamed)
            candidate.symlink_to(tmp_path, target_is_directory=True)

    monkeypatch.setattr(backups, "_fsync_directory_fd", exchange_after_mark)
    prune_state_backups(root, json_retention=None, sqlite_retention=0)
    assert live.read_bytes() == b"live generation"
    assert candidate.is_symlink()


def test_startup_decision_cost_is_metadata_only_with_four_sparse_copies(tmp_path, monkeypatch):
    root = tmp_path / "backups"
    root.mkdir()
    live = tmp_path / "vibe.sqlite"
    copies = [_completed_sqlite_backup(root, day, position=day % 2) for day in range(1, 5)]
    for db in [live] + [copy / "vibe.sqlite" for copy in copies]:
        with db.open("wb") as stream:
            stream.truncate(12_000_000_000)
    calls = Counter()
    real_open, real_stat, real_lstat = Path.open, os.stat, os.lstat
    real_scandir, real_listdir = os.scandir, os.listdir

    def count_open(path, *args, **kwargs):
        assert path.name in {"manifest.json", "manifest.json.pruning"}
        calls["open"] += 1
        return real_open(path, *args, **kwargs)

    under_test = str(tmp_path) + os.sep

    def count_stat(path, *args, **kwargs):
        if str(path).startswith(under_test):
            calls["stat"] += 1
        return real_stat(path, *args, **kwargs)

    def count_lstat(path, *args, **kwargs):
        if str(path).startswith(under_test):
            calls["stat"] += 1
        return real_lstat(path, *args, **kwargs)

    def count_scandir(path):
        calls["list"] += 1
        return real_scandir(path)

    def count_listdir(path):
        calls["list"] += 1
        return real_listdir(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", count_open)
        patch.setattr(os, "stat", count_stat)
        patch.setattr(os, "lstat", count_lstat)
        patch.setattr(os, "scandir", count_scandir)
        patch.setattr(os, "listdir", count_listdir)
        assert backups.prune_sqlite_startup_backups(live) == "ok"
    assert sorted(root.iterdir()) == copies
    assert calls["open"] == 4
    assert calls["stat"] <= 100 and calls["list"] <= 3, calls


def test_startup_prunes_backlog_across_bounded_passes(tmp_path):
    root = tmp_path / "backups"
    root.mkdir()
    live = tmp_path / "vibe.sqlite"
    live.touch()
    points = [_completed_sqlite_backup(root, day) for day in range(1, 23)]

    assert backups.prune_sqlite_startup_backups(live) == "more"
    assert 2 < len(list(root.iterdir())) < len(points)
    assert backups.prune_sqlite_startup_backups(live) == "ok"
    assert set(root.iterdir()) == set(points[-2:])


def test_create_sqlite_migration_backup_is_consistent_without_copying_live_sidecars(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    writer = sqlite3.connect(db_path)
    try:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("create table records (value text not null)")
        writer.execute("insert into records values ('preserved')")
        writer.commit()
        assert db_path.with_name("vibe.sqlite-wal").exists()
        backups_dir = state_dir / "backups"
        backups_dir.mkdir()
        oldest = _legacy_sqlite_backup(backups_dir, "vibe-pre-0026-repair-20260708T020000Z.sqlite")
        previous = _legacy_sqlite_backup(backups_dir, "vibe-pre-0026-repair-20260709T020000Z.sqlite")

        backup_dir = create_sqlite_migration_backup(
            db_path,
            to_revisions={"new"},
            now=datetime(2026, 7, 10, 3, 0, tzinfo=timezone.utc),
        )

        with sqlite3.connect(backup_dir / "vibe.sqlite") as backup:
            assert backup.execute("select value from records").fetchone() == ("preserved",)
        manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["managed_by"] == "avibe"
        assert manifest["kind"] == "sqlite-migration"
        assert manifest["from_revisions"] == []
        assert manifest["to_revisions"] == ["new"]
        # Legacy repair copies are part of the same sqlite window, so adding a
        # backup prunes them to the same bound instead of accumulating beside
        # them -- companions included.
        assert not oldest.exists()
        assert not oldest.with_name(oldest.name + "-wal").exists()
        assert previous.exists()
        assert not (backup_dir / "vibe.sqlite-wal").exists()
        assert not (backup_dir / "vibe.sqlite-shm").exists()
        assert db_path.exists()
        assert db_path.with_name("vibe.sqlite-wal").exists()
    finally:
        writer.close()


def test_json_backup_creation_applies_retention(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "settings.json").write_text("{}", encoding="utf-8")

    for _ in range(5):
        _backup_json_state(state_dir)

    assert len(list((state_dir / "backups").glob("sqlite-state-migration-*"))) == 5
    ensure_sqlite_state(db_path=state_dir / "vibe.sqlite", state_dir=state_dir)

    backups = sorted((state_dir / "backups").glob("sqlite-state-migration-*"))
    assert len(backups) == 3
    assert all(json.loads((path / "manifest.json").read_text(encoding="utf-8"))["managed_by"] == "avibe" for path in backups)


def test_failed_json_backup_removes_its_incomplete_directory(monkeypatch, tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "settings.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        "storage.importer.shutil.copy2",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("full")),
    )

    with pytest.raises(OSError, match="full"):
        _backup_json_state(state_dir)

    assert list((state_dir / "backups").iterdir()) == []


def test_failed_sqlite_backup_keeps_existing_rollback_window(monkeypatch, tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    backups_dir = state_dir / "backups"
    backups_dir.mkdir(parents=True)
    db_path = state_dir / "vibe.sqlite"
    db_path.write_bytes(b"not opened")
    existing = [
        _legacy_sqlite_backup(backups_dir, f"vibe-pre-0026-repair-2026070{day}T020000Z.sqlite")
        for day in (8, 9)
    ]
    monkeypatch.setattr("storage.backups.sqlite3.connect", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("full")))

    with pytest.raises(OSError, match="full"):
        create_sqlite_migration_backup(db_path)

    assert all(path.exists() for path in existing)


def test_startup_prunes_only_after_migration_backup_succeeds(monkeypatch, tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    run_migrations(db_path, revision="20260627_0025")
    backups_dir = state_dir / "backups"
    backups_dir.mkdir()
    existing = [
        _legacy_sqlite_backup(backups_dir, f"vibe-pre-0026-repair-2026070{day}T020000Z.sqlite")
        for day in (7, 8, 9)
    ]
    monkeypatch.setattr(
        "storage.migrations.create_sqlite_migration_backup",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("full")),
    )

    with pytest.raises(OSError, match="full"):
        ensure_sqlite_state(db_path=db_path, state_dir=state_dir)

    assert all(path.exists() for path in existing)


def _stamp(path: Path, revision: str) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("create table if not exists alembic_version (version_num varchar(32) not null)")
        conn.execute("delete from alembic_version")
        conn.execute("insert into alembic_version (version_num) values (?)", (revision,))


def _fails_after_committing(db_path: Path, statement: str):
    """An upgrade that commits work and then raises.

    The shape a SQLite table rebuild inside an autocommit block leaves when a
    later check fails: the work is on disk, alembic never stamped, so every
    entry point that touches the store retries it.
    """

    def _upgrade(*args, **kwargs):
        with sqlite3.connect(db_path) as conn:
            conn.execute(statement)
        raise RuntimeError("upgrade failed after committing")

    return _upgrade


def test_repeated_migration_failures_keep_the_rollback_window_bounded(monkeypatch, tmp_path: Path) -> None:
    # A migration that fails is retried, and every service entry point that
    # touches the store retries it once more. Pruning used to be gated on the
    # upgrade and the import that follow, so the one situation that produces
    # attempts without end was also the one where nothing ever reclaimed them.
    # Assert the bound itself rather than a count of attempts: whatever the
    # retry storm does, the window it leaves behind is within the retention
    # bound and every copy in it is restorable.
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    run_migrations(db_path, revision="20260627_0025")
    before_the_storm = _db_contents(db_path)

    def failing_upgrade(*args, **kwargs):
        # Committing before failing is the ordinary shape, not a contrived one:
        # each attempt leaves the database a little further from where the storm
        # started, which is exactly what makes the earliest copy the valuable one
        # and every later copy a worse answer to the same question.
        with sqlite3.connect(db_path) as conn:
            conn.execute("create table if not exists boom (attempt integer)")
            conn.execute("insert into boom (attempt) values ((select count(*) from boom))")
        raise RuntimeError("migration boom")

    monkeypatch.setattr("storage.migrations.command.upgrade", failing_upgrade)

    for _ in range(SQLITE_BACKUP_RETENTION + 3):
        with pytest.raises(RuntimeError, match="migration boom"):
            ensure_sqlite_state(db_path=db_path, state_dir=state_dir)

    surviving = _sqlite_backup_roots(state_dir / "backups")
    assert 0 < len(surviving) <= SQLITE_BACKUP_RETENTION * 2
    for name in surviving:
        with sqlite3.connect(state_dir / "backups" / name / "vibe.sqlite") as backup:
            assert backup.execute("PRAGMA quick_check").fetchone() == ("ok",)
    # Bounded is half the promise. The attempts all copy a database sitting at
    # the same revisions, so a window counting copies fills with them and evicts
    # the one copy taken before the first attempt -- the only one predating
    # whatever the failing migration did on its way down, and the one an operator
    # reaches for. Counting rollback positions instead keeps it here for as long
    # as the storm lasts.
    assert any(
        _db_contents(state_dir / "backups" / name / "vibe.sqlite") == before_the_storm
        for name in surviving
    )


def _db_contents(path: Path) -> list[tuple[str, list[tuple]]]:
    with sqlite3.connect(path) as conn:
        tables = [
            row[0]
            for row in conn.execute("select name from sqlite_master where type = 'table' order by name")
        ]
        return [(table, conn.execute(f'select * from "{table}"').fetchall()) for table in tables]


def test_every_call_holds_the_database_as_it_stands_at_that_call(tmp_path: Path) -> None:
    # The one promise the window makes, stated as a property over however the
    # database moves rather than as a list of the ways it can. That distinction
    # is the whole history of this change: earlier revisions tried to recognise a
    # copy already held and reuse it, ranking copies by wall-clock adjacency,
    # then by the schema transition each attempt recorded, then by a fingerprint
    # of each copy's schema, then by the revision stamp -- and each rule was
    # defeated by a movement that leaves every label a backup can compare exactly
    # as it was. Two of them are exercised below: a migration that commits rows
    # without touching schema or stamp, and an operator restoring a copy and then
    # serving writes under a stamp that never moved.
    db_path = tmp_path / "vibe.sqlite"
    backups_dir = tmp_path / "backups"
    _stamp(db_path, "20260806_0047")
    with sqlite3.connect(db_path) as conn:
        conn.execute("create table payload (value text)")
        conn.execute("insert into payload (value) values ('original')")

    taken: list[Path] = []

    def rollback_point() -> Path:
        backup = create_sqlite_migration_backup(db_path, backups_dir=backups_dir)
        assert _db_contents(backup / "vibe.sqlite") == _db_contents(db_path)
        taken.append(backup)
        return backup

    def write(statement: str) -> None:
        with sqlite3.connect(db_path) as conn:
            conn.execute(statement)

    first = rollback_point()
    write("update payload set value = 'rewritten'")
    rollback_point()
    shutil.copy(first / "vibe.sqlite", db_path)
    write("insert into payload (value) values ('accepted after the restore')")
    rollback_point()
    write("create table added (value text)")
    rollback_point()
    _stamp(db_path, "20260809_0049")
    rollback_point()

    assert len(set(taken)) == len(taken)
    # Two stamps were visited, so the window holds two positions, and of each the
    # first and the last copy taken there. The pre-restore original is the first
    # copy at its position and survives; the copy holding the writes accepted
    # after the restore is the last one there and survives too. Neither rule
    # alone gets both -- that is why the pair is what a position keeps.
    assert set(_sqlite_backup_roots(backups_dir)) == {taken[0].name, taken[3].name, taken[4].name}


def test_the_first_copy_at_a_position_survives_however_the_clock_moves(tmp_path: Path) -> None:
    # A position keeps its first and its last copy, and "first" was read back out
    # of the backup's timestamp -- the same mistake, one layer down, as every
    # rule this change already discarded: a label standing in for a fact only the
    # writer knew. A clock corrected backwards between two attempts dates the
    # later copy earlier, so the retry after a partial migration becomes both the
    # first and the last copy of its position and evicts the clean one it was
    # supposed to bracket. Stated as the property -- the database as it stood
    # when the position was first copied stays restorable -- because the clock
    # can be wrong in more ways than a test can list.
    db_path = tmp_path / "vibe.sqlite"
    backups_dir = tmp_path / "backups"
    _stamp(db_path, "20260806_0047")
    with sqlite3.connect(db_path) as conn:
        conn.execute("create table payload (value text)")
        conn.execute("insert into payload (value) values ('clean')")
    before_the_storm = _db_contents(db_path)

    # Each attempt is stamped earlier than the one before it, and none of them
    # moves the revision, so all three copies belong to one position.
    taken: list[Path] = []
    for moment, damage in (
        (datetime(2026, 8, 6, 12, 0, tzinfo=timezone.utc), "first retry"),
        (datetime(2026, 8, 6, 11, 59, tzinfo=timezone.utc), "second retry"),
        (datetime(2026, 8, 6, 11, 58, tzinfo=timezone.utc), None),
    ):
        taken.append(create_sqlite_migration_backup(db_path, backups_dir=backups_dir, now=moment))
        if damage is not None:
            with sqlite3.connect(db_path) as conn:
                conn.execute("update payload set value = ?", (damage,))

    surviving = _sqlite_backup_roots(backups_dir)
    assert surviving == sorted({taken[0].name, taken[2].name})
    assert any(_db_contents(backups_dir / name / "vibe.sqlite") == before_the_storm for name in surviving)


def _as_pre_sequence_backup(backup_dir: Path) -> Path:
    """Turn a backup into one the previous release would have written.

    Produced by the current writer and then stripped, rather than hand-built, so
    a change to the manifest cannot leave this fixture describing a shape no
    release ever wrote.
    """

    manifest_path = backup_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    del manifest["backup_sequence"]
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return backup_dir


def test_backups_from_before_the_counter_still_come_first(tmp_path: Path) -> None:
    # A window is mixed for exactly as long as it takes the copies an older
    # release wrote to age out, and during that time the counter cannot order it
    # by itself. Falling back to the stamps for the whole group puts the clock
    # back in charge of the one decision it was just taken off -- with a clock
    # corrected backwards, a retry dated earlier than the clean copy from the
    # previous release becomes the first copy of the position and evicts it.
    #
    # The fact that settles it is not in the timestamps: a copy without a
    # counter was written by a release that did not have one, so it precedes
    # every counted copy no matter what either name says.
    db_path = tmp_path / "vibe.sqlite"
    backups_dir = tmp_path / "backups"
    _stamp(db_path, "20260806_0047")
    with sqlite3.connect(db_path) as conn:
        conn.execute("create table payload (value text)")
        conn.execute("insert into payload (value) values ('clean')")
    before_the_storm = _db_contents(db_path)

    from_the_previous_release = _as_pre_sequence_backup(
        create_sqlite_migration_backup(
            db_path, backups_dir=backups_dir, now=datetime(2026, 8, 6, 12, 0, tzinfo=timezone.utc)
        )
    )
    retries: list[Path] = []
    for moment, damage in (
        (datetime(2026, 8, 6, 11, 0, tzinfo=timezone.utc), "first retry"),
        (datetime(2026, 8, 6, 10, 0, tzinfo=timezone.utc), "second retry"),
    ):
        with sqlite3.connect(db_path) as conn:
            conn.execute("update payload set value = ?", (damage,))
        retries.append(create_sqlite_migration_backup(db_path, backups_dir=backups_dir, now=moment))

    surviving = _sqlite_backup_roots(backups_dir)
    assert surviving == sorted({from_the_previous_release.name, retries[-1].name})
    assert any(_db_contents(backups_dir / name / "vibe.sqlite") == before_the_storm for name in surviving)


def test_a_position_dated_in_the_future_does_not_evict_a_newer_one(tmp_path: Path) -> None:
    # The window ranks positions against each other too, and that ranking read
    # the same timestamps. State carried from a machine running ahead is dated
    # into the future permanently, so ranking by the stamp parks it at the top
    # of the window forever and every genuinely newer position falls out beneath
    # it. Same class as the copies inside a position, so it reads the same
    # recorded order.
    db_path = tmp_path / "vibe.sqlite"
    backups_dir = tmp_path / "backups"
    taken: list[Path] = []
    for revision, moment in (
        ("20260806_0047", datetime(2099, 1, 1, tzinfo=timezone.utc)),
        ("20260809_0049", datetime(2026, 8, 9, 1, 0, tzinfo=timezone.utc)),
        ("20260811_0050", datetime(2026, 8, 11, 1, 0, tzinfo=timezone.utc)),
    ):
        _stamp(db_path, revision)
        taken.append(create_sqlite_migration_backup(db_path, backups_dir=backups_dir, now=moment))

    assert _sqlite_backup_roots(backups_dir) == sorted({taken[1].name, taken[2].name})


def test_the_manifest_records_the_revisions_read_from_the_copy(tmp_path: Path) -> None:
    # Callers sample the revisions before handing the work over, and another
    # process can advance the database in between. A manifest describing
    # something other than the copy it sits next to is worse than one that says
    # nothing: an operator reading it to choose a rollback point is told the copy
    # holds a schema it may never have held.
    db_path = tmp_path / "vibe.sqlite"
    backups_dir = tmp_path / "backups"
    _stamp(db_path, "20260811_0050")

    backup_dir = create_sqlite_migration_backup(
        db_path, backups_dir=backups_dir, to_revisions={"20260811_0051"}
    )

    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["from_revisions"] == ["20260811_0050"]
    assert manifest["to_revisions"] == ["20260811_0051"]


def test_the_window_directory_is_durable_before_the_backup_counts(monkeypatch, tmp_path: Path) -> None:
    # Creating the backup directory also adds an entry to its parent. A crash
    # that keeps the upgraded database but loses that entry leaves no rollback
    # point at all, with every fsync this code makes having succeeded.
    #
    # Every attempt syncs, not only the one that created the directory: a
    # directory whose own entry never reached the disk is indistinguishable from
    # a durable one, so an attempt that finds the root already there has learned
    # nothing about it. Skipping the sync then propagates the first attempt's
    # failure through every later attempt, for as long as the window lives.
    synced: list[Path] = []
    monkeypatch.setattr(backups, "_fsync_directory", lambda path: synced.append(Path(path)))
    db_path = tmp_path / "state" / "vibe.sqlite"
    db_path.parent.mkdir()
    _stamp(db_path, "20260806_0047")

    for _attempt in range(2):
        synced.clear()
        create_sqlite_migration_backup(db_path)
        assert db_path.parent in synced


def test_backup_files_are_flushed_through_write_capable_handles(monkeypatch, tmp_path: Path) -> None:
    # `os.fsync` is not a read-only operation everywhere: on Windows it reaches
    # `FlushFileBuffers`, which refuses a handle opened without write access. A
    # read-only descriptor therefore turns every pre-migration backup on that
    # platform into a failed schema upgrade -- the flush is here to make an
    # upgrade safe, so it must not be the thing that stops one. Stated over
    # whatever this code flushes rather than over the call sites it has today.
    #
    # Directories are excluded because they are the opposite case: POSIX refuses
    # to open one for writing, and Windows refuses to open one at all.
    opened: dict[int, tuple[bool, int]] = {}
    flushed: list[tuple[bool, int]] = []
    real_open = os.open
    real_fsync = os.fsync

    def recording_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        opened[fd] = (Path(path).is_dir(), flags)
        return fd

    def recording_fsync(fd):
        if fd in opened:
            flushed.append(opened[fd])
        real_fsync(fd)

    monkeypatch.setattr(os, "open", recording_open)
    monkeypatch.setattr(os, "fsync", recording_fsync)
    db_path = tmp_path / "state" / "vibe.sqlite"
    db_path.parent.mkdir()
    _stamp(db_path, "20260806_0047")

    create_sqlite_migration_backup(db_path)

    file_flushes = [flags for is_dir, flags in flushed if not is_dir]
    assert file_flushes
    assert all(flags & (os.O_WRONLY | os.O_RDWR) for flags in file_flushes)


def test_a_fresh_rollback_point_outlives_copies_dated_after_it(tmp_path: Path) -> None:
    # A clock corrected backwards, or state carried from a machine running
    # ahead, leaves unrelated copies dated after everything the current
    # migration produces -- permanently, since nothing rewrites their names.
    # Ordering alone therefore cannot defend the copy a call has just made, so
    # the call protects it explicitly.
    db_path = tmp_path / "vibe.sqlite"
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    _stamp(db_path, "20260806_0047")
    for index in range(SQLITE_BACKUP_RETENTION + 1):
        _legacy_sqlite_backup(
            backups_dir, f"vibe-pre-002{index}-repair-2099010{index + 1}T020000Z.sqlite"
        )

    fresh = create_sqlite_migration_backup(db_path, backups_dir=backups_dir)

    surviving = _sqlite_backup_roots(backups_dir)
    assert len(surviving) == SQLITE_BACKUP_RETENTION
    assert fresh.name in surviving


def test_new_backup_reaches_stable_storage_before_older_ones_are_deleted(monkeypatch, tmp_path: Path) -> None:
    # A backup that replaces durable copies has to be durable first. If the
    # filesystem is free to persist the deletions while still holding the new
    # rename and manifest in cache, a power loss here leaves no rollback point
    # at all -- the one outcome this whole window exists to prevent.
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    with sqlite3.connect(db_path) as writer:
        writer.execute("create table records (value text not null)")
    backups_dir = state_dir / "backups"
    backups_dir.mkdir()
    for day in (7, 8, 9):
        _legacy_sqlite_backup(backups_dir, f"vibe-pre-0026-repair-2026070{day}T020000Z.sqlite")

    journal: list[tuple[str, Path]] = []
    for name in ("_fsync_file", "_fsync_directory"):
        real = getattr(backups, name)
        monkeypatch.setattr(backups, name, lambda path, _real=real: (journal.append(("fsync", path)), _real(path))[1])
    real_remove = backups._remove_candidate
    monkeypatch.setattr(
        backups,
        "_remove_candidate",
        lambda candidate: (journal.append(("remove", candidate.root)), real_remove(candidate))[1],
    )

    backup_dir = create_sqlite_migration_backup(db_path, now=datetime(2026, 7, 10, 3, 0, tzinfo=timezone.utc))

    removals = [index for index, (action, _) in enumerate(journal) if action == "remove"]
    assert removals, "the prune must have had something to delete for this ordering to mean anything"
    synced = {path for action, path in journal[: removals[0]] if action == "fsync"}
    assert backup_dir / "manifest.json" in synced
    assert backup_dir in synced
    assert backup_dir.parent in synced


def test_storage_failure_while_flushing_deletes_nothing(monkeypatch, tmp_path: Path) -> None:
    # A sync that fails because the disk is full or the device errored says the
    # new copy may not be on it. Swallowing that and pruning anyway deletes
    # durable rollback points in exchange for one that might not exist after the
    # next power loss -- the exact trade this window exists to refuse. A
    # platform that has no directory sync is a different answer and stays quiet.
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    with sqlite3.connect(db_path) as writer:
        writer.execute("create table records (value text not null)")
    backups_dir = state_dir / "backups"
    backups_dir.mkdir()
    existing = [
        _legacy_sqlite_backup(backups_dir, f"vibe-pre-0026-repair-2026070{day}T020000Z.sqlite")
        for day in (7, 8, 9)
    ]

    def _out_of_space(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(backups.os, "fsync", _out_of_space)

    with pytest.raises(OSError) as failure:
        create_sqlite_migration_backup(db_path, now=datetime(2026, 7, 10, 3, 0, tzinfo=timezone.utc))

    assert failure.value.errno == errno.ENOSPC
    assert all(path.exists() for path in existing), "a backup that may not be durable prunes nothing"
    assert not list(backups_dir.glob("avibe-sqlite-migration-*")), "the incomplete backup is cleaned up"


def test_startup_keeps_json_rollbacks_when_new_snapshot_fails(monkeypatch, tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    backups_dir = state_dir / "backups"
    backups_dir.mkdir(parents=True)
    existing = [
        _legacy_json_backup(backups_dir, f"2026070{day}T010000Z")
        for day in range(1, 6)
    ]
    monkeypatch.setattr(
        "storage.importer._backup_json_state",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("full")),
    )

    with pytest.raises(OSError, match="full"):
        ensure_sqlite_state(db_path=state_dir / "vibe.sqlite", state_dir=state_dir)

    assert all(path.exists() for path in existing)


def test_startup_keeps_json_rollbacks_when_import_after_snapshot_fails(monkeypatch, tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    backups_dir = state_dir / "backups"
    backups_dir.mkdir(parents=True)
    existing = [
        _legacy_json_backup(backups_dir, f"2026070{day}T010000Z")
        for day in range(1, 6)
    ]
    monkeypatch.setattr(
        "storage.importer._parse_json_state",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("invalid import")),
    )

    with pytest.raises(ValueError, match="invalid import"):
        ensure_sqlite_state(db_path=state_dir / "vibe.sqlite", state_dir=state_dir)

    assert all(path.exists() for path in existing)


def test_startup_keeps_sqlite_rollbacks_when_import_after_upgrade_fails(monkeypatch, tmp_path: Path, historical_parent_graph) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "vibe.sqlite"
    run_migrations(db_path, revision="20260627_0025")
    backups_dir = state_dir / "backups"
    backups_dir.mkdir()
    existing = [
        _legacy_sqlite_backup(backups_dir, f"vibe-pre-0026-repair-2026070{day}T020000Z.sqlite")
        for day in (7, 8, 9)
    ]
    monkeypatch.setattr(
        "storage.importer._parse_json_state",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("invalid import")),
    )

    with pytest.raises(ValueError, match="invalid import"):
        ensure_sqlite_state(db_path=db_path, state_dir=state_dir)

    # What has to survive a failure is the ability to roll back, not every copy
    # ever made. Asserting the latter reads as the stronger guarantee and is
    # what let a repeated failure accumulate one full database per attempt.
    surviving = _sqlite_backup_roots(backups_dir)
    assert len(surviving) == SQLITE_BACKUP_RETENTION
    assert existing[-1].exists(), "the newest pre-existing rollback must be kept"
    assert any(name.startswith("avibe-sqlite-migration-") for name in surviving), (
        "the backup taken for this attempt is the rollback point for it"
    )


def test_failed_schema_upgrade_keeps_existing_sqlite_rollbacks(monkeypatch, tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "vibe.sqlite"
    db_path.parent.mkdir()
    run_migrations(db_path, revision="20260627_0025")
    backups_dir = db_path.parent / "backups"
    backups_dir.mkdir()
    existing = [
        _legacy_sqlite_backup(backups_dir, f"vibe-pre-0026-repair-2026070{day}T020000Z.sqlite")
        for day in (7, 8, 9)
    ]
    monkeypatch.setattr(
        "storage.migrations.command.upgrade",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("upgrade failed")),
    )

    with pytest.raises(RuntimeError, match="upgrade failed"):
        run_migrations(db_path)

    # Same property as the import-failure case: a rollback point survives the
    # failure, bounded rather than accumulated.
    surviving = _sqlite_backup_roots(backups_dir)
    assert len(surviving) == SQLITE_BACKUP_RETENTION
    assert existing[-1].exists(), "the newest pre-existing rollback must be kept"
    assert any(name.startswith("avibe-sqlite-migration-") for name in surviving), (
        "the backup taken for this attempt is the rollback point for it"
    )


def test_run_migrations_backs_up_only_when_existing_schema_advances(tmp_path: Path, historical_parent_graph) -> None:
    db_path = tmp_path / "state" / "vibe.sqlite"
    db_path.parent.mkdir()

    run_migrations(db_path, revision="20260627_0025")
    assert not list((db_path.parent / "backups").glob("avibe-sqlite-migration-*"))

    run_migrations(db_path)
    first_backups = list((db_path.parent / "backups").glob("avibe-sqlite-migration-*"))
    assert len(first_backups) == 1

    run_migrations(db_path)
    assert list((db_path.parent / "backups").glob("avibe-sqlite-migration-*")) == first_backups


def test_background_store_schema_upgrade_uses_migration_backup(tmp_path: Path, historical_parent_graph) -> None:
    db_path = tmp_path / "state" / "vibe.sqlite"
    db_path.parent.mkdir()
    run_migrations(db_path, revision="20260627_0025")

    store = SQLiteBackgroundTaskStore(db_path)
    store.close()

    backups = list((db_path.parent / "backups").glob("avibe-sqlite-migration-*"))
    assert len(backups) == 1


def test_a_rollback_point_is_offered_only_when_it_was_written_after_the_observation(tmp_path: Path) -> None:
    # The pair `next_backup_sequence` / `find_restorable_backup` exists to answer
    # one question -- did the code I just handed the database to migrate it, and
    # where is the copy it took first -- using only numbers this side wrote and
    # read. Stated as that property over an arbitrary run of copies rather than
    # as a list of the cases, because the cases the earlier designs died on were
    # all cases nobody had listed: a stamp and a schema that stay put across a
    # migration that commits rows and then fails, and a clock corrected backwards
    # between two attempts.
    db_path = tmp_path / "vibe.sqlite"
    backups_dir = tmp_path / "backups"
    _stamp(db_path, "20260806_0047")
    with sqlite3.connect(db_path) as conn:
        conn.execute("create table payload (value text)")
        conn.execute("insert into payload (value) values ('before the observation')")

    before = create_sqlite_migration_backup(db_path, backups_dir=backups_dir)
    watermark = backups.next_backup_sequence(backups_dir)

    # Nothing has been written since the watermark was read, so there is nothing
    # to put back -- the same answer a restart that failed before starting the
    # new version has to get.
    assert backups.find_restorable_backup(backups_dir, written_at_or_after=watermark) is None

    with sqlite3.connect(db_path) as conn:
        conn.execute("update payload set value = 'committed by the first attempt'")
    first_attempt = create_sqlite_migration_backup(
        db_path, backups_dir=backups_dir, now=datetime(2026, 8, 6, 12, 0, tzinfo=timezone.utc)
    )
    assert backups.find_restorable_backup(backups_dir, written_at_or_after=watermark) == first_attempt

    # A retry, dated BEFORE the attempt it follows. The answer moves to it anyway:
    # it holds the rows the first attempt committed, and the earlier copy would
    # silently discard them.
    with sqlite3.connect(db_path) as conn:
        conn.execute("insert into payload (value) values ('committed, then the attempt failed')")
    retry = create_sqlite_migration_backup(
        db_path, backups_dir=backups_dir, now=datetime(2026, 8, 6, 11, 0, tzinfo=timezone.utc)
    )
    assert backups.find_restorable_backup(backups_dir, written_at_or_after=watermark) == retry
    # And the copy from before the window is never the answer, at any watermark
    # at or above it: it predates the observation, so restoring it would throw
    # away work this rollback was never asked about.
    assert before != retry
    assert backups.find_restorable_backup(backups_dir, written_at_or_after=watermark + 1) == retry


def test_a_copy_written_before_the_counter_existed_is_never_offered(tmp_path: Path) -> None:
    # A copy carrying no number was written by a release that did not have one,
    # which places it before any observation this release could have made. Offering
    # it would restore a database from an unknown point in the past and report it
    # as the rollback for this upgrade.
    db_path = tmp_path / "vibe.sqlite"
    backups_dir = tmp_path / "backups"
    _stamp(db_path, "20260806_0047")
    with sqlite3.connect(db_path) as conn:
        conn.execute("create table payload (value text)")
        conn.execute("insert into payload (value) values ('from before the counter')")

    from_the_previous_release = _as_pre_sequence_backup(
        create_sqlite_migration_backup(db_path, backups_dir=backups_dir)
    )

    assert from_the_previous_release.exists()
    assert backups.next_backup_sequence(backups_dir) == 0
    assert backups.find_restorable_backup(backups_dir, written_at_or_after=0) is None


@pytest.mark.parametrize('live_state', ['corrupt', 'newer'])
@pytest.mark.parametrize('shape', [None, 'table', 'column'], ids=['installed', 'table', 'column'])
def test_restore_real_epoch_three_parent_over_unusable_live_main(restore_state_dir, live_state, shape, successor,
                                                                tmp_path, monkeypatch):
    from contextlib import closing
    from storage import migrations
    from storage.device_migration_target import device_boundary

    db = restore_state_dir / 'vibe.sqlite'
    graph = migrations._script_directory(migrations.alembic_config(db))
    parent = device_boundary(graph).down_revision
    run_migrations(db, revision=parent)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(parent,)]
        assert conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchall() == [('3',)]
    point = create_sqlite_migration_backup(db)
    if shape:
        successor(shape)
    if live_state == 'corrupt':
        damaged = b'unreadable live registry, preserve for recovery'
        db.write_bytes(damaged)
    else:
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE alembic_version SET version_num='20991231_9999'")
    displaced = backups.restore_sqlite_backup(point, db)
    assert displaced is not None
    if live_state == 'corrupt':
        assert displaced.read_bytes() == damaged
    else:
        with closing(sqlite3.connect(displaced)) as conn:
            assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [('20991231_9999',)]
    for image in (db, point / 'vibe.sqlite'):
        with closing(sqlite3.connect(image)) as conn:
            assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(parent,)]
            assert conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchall() == [('3',)]
    if (shape, live_state) == ('table', 'corrupt'):
        from config.v2_config import V2Config
        from tests.fixtures.device_fresh_paired import started_pair
        with started_pair(monkeypatch, V2Config.default(), test_root=tmp_path):
            with closing(sqlite3.connect(db)) as conn:
                assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [(NEXT,)]
                assert conn.execute("SELECT name FROM sqlite_schema WHERE name='opener_fixture'").fetchone()


@pytest.mark.parametrize('evidence', ['staged', 'live', 'private'])
def test_successor_restore_still_refuses_cut_evidence(restore_state_dir, successor, evidence):
    from contextlib import closing
    from storage import migrations
    from storage.device_cutover import PHASE_KEY, PRIVATE_SEAL

    db = restore_state_dir / 'vibe.sqlite'
    run_migrations(db, revision='20261201_0106')

    def mark_cut():
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute('INSERT INTO state_meta(key,value_json,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)',
                         (PHASE_KEY, '{}'))

    if evidence == 'staged':
        mark_cut()
    point = create_sqlite_migration_backup(db)
    if evidence == 'live':
        mark_cut()
    if evidence == 'private':
        private = db.parent / 'mobile' / 'mobile.sqlite3'
        private.parent.mkdir()
        with closing(sqlite3.connect(private)) as conn:
            conn.execute(f'CREATE TABLE {PRIVATE_SEAL}(id INTEGER)')
    before = db.read_bytes()
    successor('column')
    reason = 'cannot confirm' if evidence == 'staged' else 'device update has already begun'
    with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match=reason):
        backups.restore_sqlite_backup(point, db)
    assert db.read_bytes() == before
    assert not (point / backups.REPLACED_DATABASE_NAME).exists()


@pytest.mark.parametrize('sealed_evidence', [False, True])
def test_unstamped_rollback_point_requires_no_cut_evidence(restore_state_dir, sealed_evidence):
    from contextlib import closing
    from storage.device_cutover import MAIN_TABLES, PREFIX
    from storage.migrations import IncompatibleDatabaseRevisionError

    db = restore_state_dir / 'vibe.sqlite'
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('CREATE TABLE payload(value TEXT)')
        conn.execute("INSERT INTO payload VALUES ('before')")
        if sealed_evidence:
            conn.execute(f'CREATE TABLE {PREFIX}{next(iter(MAIN_TABLES))}(id TEXT)')
    point = create_sqlite_migration_backup(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE payload SET value='after'")
    if sealed_evidence:
        with pytest.raises(IncompatibleDatabaseRevisionError, match='This backup cannot be restored'):
            backups.restore_sqlite_backup(point, db)
        expected = 'after'
    else:
        assert backups.restore_sqlite_backup(point, db) is not None
        expected = 'before'
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        assert conn.execute('SELECT value FROM payload').fetchall() == [(expected,)]
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name IN ('alembic_version','state_meta')").fetchall()


@pytest.mark.parametrize("role", ["service", "ui"])
def test_restore_fixture_excludes_ambient_processes(monkeypatch, request, role):
    from types import SimpleNamespace

    from tests.fake_pid_helpers import fake_pid
    from vibe import runtime

    # Another lane's child can exit between reading its argv and its home.
    # An unverified candidate must still block real offline maintenance.
    pid = fake_pid()
    if role == "service":
        argv = ["python", str(runtime.get_service_main_path())]
        reason = "service process"
    else:
        argv = ["python", "-c", "from vibe.ui_server import run_ui_server; run_ui_server()"]
        reason = "Web UI"
    child = SimpleNamespace(pid=pid, info={"pid": pid, "cmdline": argv}, environ=lambda: {})
    monkeypatch.setattr(runtime.psutil, "process_iter", lambda attrs: iter([child]))
    monkeypatch.setattr(runtime, "pid_alive", lambda candidate: candidate == pid)
    with pytest.raises(runtime.OfflineMaintenanceUnavailable, match=reason):
        with runtime.offline_maintenance():
            pytest.fail("could not verify the candidate's home")

    # Install the fixture *after* seeding the ambient process table.
    db = request.getfixturevalue("restore_state_dir") / "vibe.sqlite"
    _stamp(db, "20260806_0047")
    point = create_sqlite_migration_backup(db)
    assert backups.restore_sqlite_backup(point, db) is not None


def test_restoring_a_rollback_point_destroys_neither_side(restore_state_dir: Path) -> None:
    # A restore is a swap, and the property is that both sides survive it. The
    # database being rolled back FROM is the only copy of whatever the failing
    # version committed, and the restore's own outcome can turn out to be the bad
    # one, so neither the live database nor the rollback point may be consumed to
    # produce the other.
    db_path = restore_state_dir / "vibe.sqlite"
    backups_dir = restore_state_dir / "backups"
    _stamp(db_path, "20260806_0047")
    with sqlite3.connect(db_path) as conn:
        conn.execute("create table payload (value text)")
        conn.execute("insert into payload (value) values ('before the upgrade')")

    rollback_point = create_sqlite_migration_backup(db_path, backups_dir=backups_dir)
    point_contents = _db_contents(rollback_point / "vibe.sqlite")

    # The failing version migrates: new schema, new rows, new stamp.
    with sqlite3.connect(db_path) as conn:
        conn.execute("create table added_by_the_new_version (value text)")
        conn.execute("insert into payload (value) values ('written by the new version')")
    _stamp(db_path, "20260811_0051")
    forward_contents = _db_contents(db_path)

    from storage.db import get_cached_sqlite_engine

    def pooled_values():
        with get_cached_sqlite_engine(db_path, read_only=True).connect() as reader:
            return reader.exec_driver_sql("select value from payload order by rowid").scalars().all()

    assert pooled_values() == ["before the upgrade", "written by the new version"]
    replaced = backups.restore_sqlite_backup(rollback_point, db_path)

    assert pooled_values() == ["before the upgrade"]
    assert _db_contents(db_path) == point_contents
    assert replaced == rollback_point / backups.REPLACED_DATABASE_NAME
    assert _db_contents(replaced) == forward_contents
    assert _db_contents(rollback_point / "vibe.sqlite") == point_contents
    assert oct(db_path.stat().st_mode)[-3:] == "600"


def test_a_restore_leaves_no_journal_from_the_displaced_generation(restore_state_dir: Path) -> None:
    # The sidecars are not tidiness. A `-wal` left beside the restored file
    # belongs to the database that was displaced, and SQLite would replay it into
    # the restored one and call the result consistent -- a rollback that reports
    # success while handing back the schema it was rolling back from.
    db_path = restore_state_dir / "vibe.sqlite"
    backups_dir = restore_state_dir / "backups"
    _stamp(db_path, "20260806_0047")
    with sqlite3.connect(db_path) as conn:
        conn.execute("create table payload (value text)")
        conn.execute("insert into payload (value) values ('before the upgrade')")
    rollback_point = create_sqlite_migration_backup(db_path, backups_dir=backups_dir)
    point_contents = _db_contents(rollback_point / "vibe.sqlite")

    with sqlite3.connect(db_path) as conn:
        conn.execute("pragma journal_mode = wal")
        conn.execute("create table added_by_the_new_version (value text)")
    assert db_path.with_name(db_path.name + "-wal").exists()

    replaced = backups.restore_sqlite_backup(rollback_point, db_path)

    assert not db_path.with_name(db_path.name + "-wal").exists()
    assert not db_path.with_name(db_path.name + "-shm").exists()
    assert _db_contents(db_path) == point_contents
    # Moved rather than deleted: the displaced generation keeps its own log, so
    # what the new version committed is still readable beside it.
    assert replaced is not None and replaced.exists()


def test_a_restore_over_a_missing_database_leaves_no_orphan_journal(restore_state_dir: Path) -> None:
    # Same rule, on the branch that has nothing to displace. A migration can end
    # with the live name holding no database and its log still beside it, and a
    # log is paired to a database by name -- SQLite validates the log's own
    # checksum chain, not the database it was written for. Renaming the rollback
    # point in over that name therefore hands the failed generation's tail to the
    # older database, and SQLite replays it and reports a recovered database:
    # back comes exactly what the rollback was removing, in the one code path
    # that only ever runs when something has already gone wrong.
    db_path = restore_state_dir / "vibe.sqlite"
    backups_dir = restore_state_dir / "backups"
    _stamp(db_path, "20260806_0047")
    with sqlite3.connect(db_path) as conn:
        conn.execute("create table payload (value text)")
        conn.execute("insert into payload (value) values ('before the upgrade')")
    rollback_point = create_sqlite_migration_backup(db_path, backups_dir=backups_dir)
    point_contents = _db_contents(rollback_point / "vibe.sqlite")

    with sqlite3.connect(db_path) as conn:
        conn.execute("pragma journal_mode = wal")
        conn.execute("create table added_by_the_new_version (value text)")
    orphans = [db_path.with_name(db_path.name + suffix) for suffix in ("-wal", "-shm")]
    assert [orphan.name for orphan in orphans if orphan.exists()] == [orphan.name for orphan in orphans]
    db_path.unlink()

    replaced = backups.restore_sqlite_backup(rollback_point, db_path)

    assert replaced is None
    assert [orphan.name for orphan in orphans if orphan.exists()] == []
    assert _db_contents(db_path) == point_contents


def test_a_restore_that_cannot_be_staged_leaves_the_database_alone(restore_state_dir: Path) -> None:
    # The replacement is copied and verified before anything about the live
    # database changes, so a rollback point that turns out to be unreadable costs
    # nothing. The alternative -- displace first, then discover it -- leaves the
    # machine with no database at all, which is the failure this whole change
    # exists to prevent.
    db_path = restore_state_dir / "vibe.sqlite"
    backups_dir = restore_state_dir / "backups"
    _stamp(db_path, "20260806_0047")
    with sqlite3.connect(db_path) as conn:
        conn.execute("create table payload (value text)")
        conn.execute("insert into payload (value) values ('the only copy')")
    rollback_point = create_sqlite_migration_backup(db_path, backups_dir=backups_dir)
    live_contents = _db_contents(db_path)

    (rollback_point / "vibe.sqlite").write_bytes(b"not a database at all")

    with pytest.raises(sqlite3.DatabaseError):
        backups.restore_sqlite_backup(rollback_point, db_path)

    assert _db_contents(db_path) == live_contents
    assert not (rollback_point / backups.REPLACED_DATABASE_NAME).exists()
    assert not db_path.with_name(db_path.name + ".restoring").exists()


@pytest.mark.parametrize("eligible_older", [False, True])
@pytest.mark.parametrize("missing_source", [False, True])
def test_failed_restore_names_only_the_next_eligible_older_copy(restore_state_dir, eligible_older, missing_source):
    # Sequence, not a reversed clock or the live revision, orders suggestions.
    # Known-failed copies and copies newer than the requested point are excluded;
    # even an eligible suggestion must never trigger an automatic second restore.
    db_path = restore_state_dir / "vibe.sqlite"
    copies = []
    # Two known pre-cut stamps; sequence, not revision, orders the copies.
    for index, revision in enumerate(("20260806_0047",) * 2 + ("20260811_0051",) * 2):
        _stamp(db_path, revision)
        copies.append(create_sqlite_migration_backup(
            db_path, now=datetime(2026, 8, 4 - index, tzinfo=timezone.utc)
        ))
    oldest, failed, requested, newer = copies
    for point in (failed,) if eligible_older else (oldest, failed):
        (point / "vibe.sqlite").write_bytes(b"corrupt older candidate")
        with pytest.raises(sqlite3.DatabaseError):
            backups.restore_sqlite_backup(point, db_path)
    if missing_source:
        (requested / "vibe.sqlite").unlink()
    else:
        (requested / "vibe.sqlite").write_bytes(b"corrupt requested candidate")
    before = db_path.read_bytes()
    sidecars = [db_path.with_name(db_path.name + suffix) for suffix in ("-wal", "-shm")]
    for sidecar in sidecars:
        sidecar.write_bytes(b"live generation sidecar")

    with pytest.raises(sqlite3.DatabaseError) as caught:
        backups.restore_sqlite_backup(requested, db_path)

    message = str(caught.value)
    assert str(requested) in message
    if eligible_older:
        assert f"Next older managed candidate: {oldest}" in message
        assert "integrity and binary compatibility are not proven" in message
        assert "discards newer writes" in message
    else:
        assert "No older eligible managed backup" in message
    assert str(failed) not in message
    assert str(newer) not in message
    assert "No older backup was restored" in message
    assert db_path.read_bytes() == before
    assert all(sidecar.read_bytes() == b"live generation sidecar" for sidecar in sidecars)
    assert not list(requested.parent.glob("*/vibe.sqlite.replaced"))
    assert not db_path.with_name(db_path.name + ".restoring").exists()


@pytest.mark.parametrize(
    ("failure", "previous"),
    [("fsync", "deferred"), ("disk-full", "deferred"), ("disk-full", "passed"), ("disk-full", "failed")],
)
def test_staging_io_failure_preserves_actual_backup_verification(restore_state_dir, monkeypatch, failure, previous):
    # Target I/O faults must neither disqualify a healthy copy nor erase known
    # corruption. Exercise every prior-result class, not only a fresh clone.
    db_path = restore_state_dir / "vibe.sqlite"
    _stamp(db_path, "20260806_0047")

    def clone(source, destination, *, strict=False, binding=None):
        if binding is not None:
            assert source == binding.path and binding.check() is not None
        if previous == "passed":
            return False  # Exercise a real online-copy verification at creation.
        shutil.copyfile(source, destination)
        return True

    monkeypatch.setattr(backups, "_try_clone_sqlite_snapshot", clone)
    older = create_sqlite_migration_backup(db_path)
    if previous == "failed":
        conn = sqlite3.connect(db_path)
        try:
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
            page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='alembic_version'").fetchone()[0]
        finally:
            conn.close()
        with (older / "vibe.sqlite").open("r+b") as stream:
            stream.seek((page - 1) * page_size)
            stream.write(b"\x00")
        with pytest.raises(sqlite3.DatabaseError):
            backups.restore_sqlite_backup(older, db_path)
    prior = json.loads((older / "manifest.json").read_text())["verification"]
    assert prior["status"] == previous
    _stamp(db_path, "20260811_0051")
    damaged = create_sqlite_migration_backup(db_path)
    before = db_path.read_bytes()
    connect = sqlite3.connect
    fsync = backups._fsync_file

    def full_destination(path, *args, **kwargs):
        conn = connect(path, *args, **kwargs)
        if str(path).endswith(".restoring"):
            conn.execute("PRAGMA max_page_count=1")
        return conn

    def failed_fsync(path):
        if path.name.endswith(".restoring"):
            raise OSError(errno.EIO, "target disk I/O error")
        fsync(path)

    with monkeypatch.context() as patch:
        if failure == "disk-full":
            patch.setattr(backups.sqlite3, "connect", full_destination)
        else:
            patch.setattr(backups, "_fsync_file", failed_fsync)
        with pytest.raises((OSError, sqlite3.DatabaseError), match="retry this same backup") as caught:
            backups.restore_sqlite_backup(older, db_path)
    assert "Next older" not in str(caught.value)
    result = json.loads((older / "manifest.json").read_text())["verification"]
    if previous in {"passed", "failed"}:
        assert result == prior
    else:
        assert result["status"] == ("passed" if failure == "fsync" else "incomplete")
    assert db_path.read_bytes() == before
    (damaged / "vibe.sqlite").write_bytes(b"actually corrupt")
    with pytest.raises(sqlite3.DatabaseError) as caught:
        backups.restore_sqlite_backup(damaged, db_path)
    if previous == "failed":
        assert "No older eligible managed backup" in str(caught.value)
    else:
        assert f"Next older managed candidate: {older}" in str(caught.value)
    assert db_path.read_bytes() == before
    assert not list(older.parent.glob("*/vibe.sqlite.replaced"))


def test_repeated_restores_to_one_rollback_point_do_not_grow_the_window(restore_state_dir: Path) -> None:
    # A displaced database is a full copy, so it needs a bound like every other
    # copy in this directory. It gets the one that already exists by living inside
    # the rollback point it came from: a second restore to the same point replaces
    # the first displacement instead of accumulating beside it, and pruning the
    # point takes it along. Otherwise a machine retrying an upgrade adds one copy
    # of the database per attempt -- the exact growth this window was bounded to
    # stop.
    db_path = restore_state_dir / "vibe.sqlite"
    backups_dir = restore_state_dir / "backups"
    _stamp(db_path, "20260806_0047")
    with sqlite3.connect(db_path) as conn:
        conn.execute("create table payload (value text)")
        conn.execute("insert into payload (value) values ('before the upgrade')")
    rollback_point = create_sqlite_migration_backup(db_path, backups_dir=backups_dir)

    for attempt in ("first attempt", "second attempt"):
        with sqlite3.connect(db_path) as conn:
            conn.execute("insert into payload (value) values (?)", (attempt,))
        backups.restore_sqlite_backup(rollback_point, db_path)

    displaced = [path.name for path in rollback_point.iterdir() if backups.REPLACED_DATABASE_NAME in path.name]
    assert displaced == [backups.REPLACED_DATABASE_NAME]
    # The last attempt's database is the one kept, and it is the one that held
    # the most work.
    assert ("second attempt",) in _db_contents(rollback_point / backups.REPLACED_DATABASE_NAME)[1][1]


@pytest.mark.usefixtures("offline_restore_processes")
@pytest.mark.parametrize("linking_available", [True, False], ids=["same-filesystem", "cross-filesystem"])
def test_no_rename_a_swap_performs_can_cost_the_live_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linking_available: bool
) -> None:
    # The property: at no point during a restore does the machine have no
    # database, and no copy of anyone's data is destroyed before its replacement
    # is complete. Both are claims about the instants in between, so the test
    # interrupts the swap at the instants they can be violated -- a rename that
    # fails, which is what a crash, a full disk, or a killed process looks like
    # from here.
    #
    # Every rename it performs, not the first one. Failing only the earliest is
    # how a swap passed this while its LAST rename ran with the live log already
    # deleted: everything the database had committed since its last checkpoint
    # was gone the moment that rename failed, and no assertion here was looking.
    # So the restore runs once per rename, with that rename failing, and the loop
    # ends when there is no rename left to fail -- which makes the coverage
    # complete by construction rather than by a list someone has to maintain.
    #
    # Run on both filesystem layouts, because the property is about the machine
    # and not about the fast path. A state directory on its own mount refuses the
    # hard link, and an implementation that answers that refusal by MOVING the
    # live database has already broken the property before anything fails: from
    # then until the rename, `vibe.sqlite` does not exist. That is not a rarity
    # to accept -- it is the recovery step of a failed upgrade, running on a
    # machine that is already down.
    real_replace = os.replace
    real_link = os.link

    def refuse_link(*args, **kwargs):
        raise OSError(errno.EXDEV, "cross-device link")

    renames = 0
    while True:
        renames += 1
        root = tmp_path / f"failing-rename-{renames}"
        monkeypatch.setenv("AVIBE_HOME", str(root))
        root = root / "state"
        root.mkdir(parents=True)
        db_path = root / "vibe.sqlite"
        _stamp(db_path, "20260806_0047")
        with sqlite3.connect(db_path) as conn:
            conn.execute("create table payload (value text)")
            conn.execute("insert into payload (value) values ('before the upgrade')")
        rollback_point = create_sqlite_migration_backup(db_path, backups_dir=root / "backups")
        if not linking_available:
            monkeypatch.setattr(backups.os, "link", refuse_link)

        with sqlite3.connect(db_path) as conn:
            conn.execute("insert into payload (value) values ('first attempt')")
        backups.restore_sqlite_backup(rollback_point, db_path)
        displaced = rollback_point / backups.REPLACED_DATABASE_NAME
        assert ("first attempt",) in _db_contents(displaced)[1][1]

        with sqlite3.connect(db_path) as conn:
            conn.execute("insert into payload (value) values ('second attempt')")
        # A write-ahead log belonging to the live generation, which the swap has
        # to take a copy of and only then clear: it is the file SQLite would
        # otherwise replay into whatever database arrives under this name next,
        # and it holds everything committed since the last checkpoint.
        db_path.with_name(db_path.name + "-wal").write_bytes(b"live write-ahead log")

        countdown = [renames]

        def fail_the_nth_rename(src, dst, *args, _countdown=countdown, **kwargs):
            _countdown[0] -= 1
            if _countdown[0] == 0:
                raise OSError(errno.EIO, "interrupted")
            return real_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(backups.os, "replace", fail_the_nth_rename)
        try:
            backups.restore_sqlite_backup(rollback_point, db_path)
            interrupted = False
        except OSError:
            interrupted = True
        finally:
            monkeypatch.setattr(backups.os, "replace", real_replace)
            monkeypatch.setattr(backups.os, "link", real_link)

        if not interrupted:
            # This restore had fewer renames left than the one being failed, so
            # every rename the swap performs has now been failed exactly once.
            break

        # The database the machine is running on is still there, still complete,
        # and still with the write-ahead log that holds the rest of it.
        assert db_path.exists()
        # Check before reopening SQLite: some SQLite builds discard the synthetic
        # (non-WAL-formatted) sentinel when the connection reads the database.
        assert db_path.with_name(db_path.name + "-wal").read_bytes() == b"live write-ahead log"
        assert ("second attempt",) in _db_contents(db_path)[1][1]
        # And whatever the rollback point holds under the displaced name is a
        # whole generation: the previous displacement until the new one is
        # complete on disk, the new one after that. Which of the two depends on
        # how far the swap got, and both are complete answers. What would not be
        # is a displacement deleted to make room for one that never landed.
        assert displaced.is_file()
        assert _db_contents(displaced)[1][1] in (
            [("before the upgrade",), ("first attempt",)],
            [("before the upgrade",), ("second attempt",)],
        )

    # The database out, its log out, the replacement in. Asserted so that a swap
    # rewritten to do less can no longer satisfy the loop above by having nothing
    # left to interrupt.
    assert renames > 3


def test_the_displaced_generation_is_durable_before_the_live_path_commits(
    restore_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The same invariant as the test above, stated against power loss instead of
    # against an exception. A rename is visible to this process the moment it
    # returns and durable only once its directory is synced, so the two are
    # different instants and a crash can land between them. If both syncs waited
    # until after the live commit, a machine losing power there would come back
    # with the restored database at the live path and the directory entry naming
    # the displaced generation still only in cache -- and that generation holds
    # everything the failed release committed and exists nowhere else, because the
    # rollback point is a copy of an OLDER database, not of that one.
    #
    # Read back from what the swap actually did rather than from a list of files
    # to check: every rename into the rollback point must be durable before the
    # live rename, whichever renames those turn out to be. A sidecar added later
    # is covered without editing this test, which is the point -- the `-shm` and
    # `-wal` pair is a SQLite detail that has changed before.
    db_path = restore_state_dir / "vibe.sqlite"
    backups_dir = restore_state_dir / "backups"
    _stamp(db_path, "20260806_0047")
    with sqlite3.connect(db_path) as conn:
        conn.execute("create table payload (value text)")
        conn.execute("insert into payload (value) values ('before the upgrade')")
    rollback_point = create_sqlite_migration_backup(db_path, backups_dir=backups_dir)

    # A live generation with a write-ahead log, so the swap has sidecars to
    # displace and not just the database.
    with sqlite3.connect(db_path) as conn:
        conn.execute("pragma journal_mode = wal")
        conn.execute("insert into payload (value) values ('written by the new version')")
    assert db_path.with_name(db_path.name + "-wal").exists()

    real_replace = os.replace
    journal: list[tuple[str, Path]] = []

    def record_replace(src, dst, *args, **kwargs):
        result = real_replace(src, dst, *args, **kwargs)
        journal.append(("rename", Path(dst)))
        return result

    def record_fsync_file(path: Path) -> None:
        journal.append(("sync file", Path(path)))

    def record_fsync_directory(path: Path) -> None:
        journal.append(("sync dir", Path(path)))

    monkeypatch.setattr(backups.os, "replace", record_replace)
    monkeypatch.setattr(backups, "_fsync_file", record_fsync_file)
    monkeypatch.setattr(backups, "_fsync_directory", record_fsync_directory)

    backups.restore_sqlite_backup(rollback_point, db_path)

    live_commit = journal.index(("rename", db_path))
    into_the_point = [
        path for operation, path in journal[:live_commit]
        if operation == "rename" and path.parent == rollback_point and path.name != "manifest.json"
    ]
    # The swap displaced something, so the ordering below is a claim about real
    # renames rather than a vacuous one over an empty list.
    assert into_the_point

    for displaced in into_the_point:
        assert journal.index(("sync file", displaced)) < live_commit
    assert journal.index(("sync dir", rollback_point)) < live_commit
    # And the directory sync comes after the renames it is there to persist:
    # syncing it earlier records entries that do not exist yet.
    last_displacement = max(journal.index(("rename", path)) for path in into_the_point)
    assert any(
        operation == ("sync dir", rollback_point)
        for operation in journal[last_displacement + 1:live_commit]
    )
