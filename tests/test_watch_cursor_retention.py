"""Contracts for bounded, fail-closed watch-cursors retention."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

import pytest

from core.controller import _run_agent_core_disk_retention_pass
from core.watch_cursor_retention import (
    DEFAULT_WATCH_CURSOR_PRUNE_BATCH,
    WATCH_CURSOR_RETENTION_S,
    collect_referenced_watch_cursors,
    cursor_family_base,
    extract_referenced_cursor_names,
    prune_watch_cursors,
)
from storage import db as sqlite_db
from storage.models import metadata, run_definitions

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]


def _write_dated(path: Path, text: str, mtime: float) -> int:
    path.write_text(text, encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path.stat().st_size


def test_default_retention_and_family_base_classification() -> None:
    assert WATCH_CURSOR_RETENTION_S == 24 * 3600
    assert DEFAULT_WATCH_CURSOR_PRUNE_BATCH == 512

    assert cursor_family_base("pr-151-review.json") == "pr-151-review.json"
    assert cursor_family_base("pr-151-review.json.lock") == "pr-151-review.json"
    assert cursor_family_base("pr-151-review.json.http-cache.json.gz") == "pr-151-review.json"
    assert cursor_family_base("pr-151-review.json.http-cache.json") == "pr-151-review.json"
    assert cursor_family_base("pr-151-review.json.http-cache.json.gz.lock") == "pr-151-review.json"
    assert cursor_family_base(".pr-151-review.json.abcd1234.tmp") == "pr-151-review.json"
    assert cursor_family_base(".pr-151-review.json.http-cache.json.gz.xy12.tmp") == "pr-151-review.json"

    # Manual backups, hidden files, and unrelated files are never classified as cursor artifacts.
    assert cursor_family_base("pr-151-review.json.repair-backup") is None
    assert cursor_family_base("pr-151-review.json.before-iroh") is None
    assert cursor_family_base("notes.txt") is None
    assert cursor_family_base(".hidden.json") is None
    assert cursor_family_base(".json") is None
    assert cursor_family_base("foo/bar.json") is None
    assert cursor_family_base("..") is None


def test_extract_referenced_cursor_names_handles_argv_spaces_shell_and_windows_paths() -> None:
    rows = [
        (
            json.dumps(["uv", "run", "wait_pr.py", "--state-file", "/Users/a/.avibe/state/watch-cursors/my pr 42.json"]),
            None,
            None,
            None,
            None,
        ),
        (
            None,
            'uv run wait_pr.py --state-file "$HOME/.avibe/state/watch-cursors/pr-99-sesabc.json"',
            None,
            None,
            None,
        ),
        (
            json.dumps(["python", "wait.py", "--state-file", r"C:\Users\bob\.avibe\state\watch-cursors\win-pr-7.json"]),
            None,
            "check watch-cursors/mentioned-in-prompt.json",
            None,
            json.dumps({"cursor": "meta-cursor.json.lock"}),
        ),
    ]
    names = extract_referenced_cursor_names(rows)
    assert "my pr 42.json" in names
    assert "pr-99-sesabc.json" in names
    assert "win-pr-7.json" in names
    assert "mentioned-in-prompt.json" in names
    assert "meta-cursor.json" in names
    assert "meta-cursor.json.lock" in names


def test_prune_watch_cursors_reclaims_stale_families_and_protects_referenced_recent_backups_and_symlinks(
    tmp_path: Path,
) -> None:
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "secret.json"
    now = 1_800_000_000.0
    old = now - 30 * 3600
    recent = now - 2 * 3600
    _write_dated(outside_file, '{"keep": true}', old)

    # 1. Stale unreferenced cursor family (base + lock + http-cache + orphaned tmp) -> all deleted.
    expected_bytes = 0
    expected_bytes += _write_dated(cursors_dir / "pr-old-1.json", '{"cursor": 1}', old)
    expected_bytes += _write_dated(cursors_dir / "pr-old-1.json.lock", "", old)
    expected_bytes += _write_dated(cursors_dir / "pr-old-1.json.http-cache.json.gz", "gzdata", old)
    expected_bytes += _write_dated(cursors_dir / ".pr-old-1.json.deadbeef.tmp", "partial", old)

    # 2. Referenced cursor family (even if old and different case) -> entire family preserved.
    _write_dated(cursors_dir / "PR-Live-2.json", '{"cursor": 2}', old)
    _write_dated(cursors_dir / "PR-Live-2.json.lock", "", old)
    _write_dated(cursors_dir / "PR-Live-2.json.http-cache.json.gz", "gzlive", old)

    # 3. Unreferenced family with old .lock but fresh .json (< 24h) -> entire family preserved.
    _write_dated(cursors_dir / "pr-fresh-3.json", '{"cursor": 3}', recent)
    _write_dated(cursors_dir / "pr-fresh-3.json.lock", "", old)

    # 4. Non-cursor backup, subdirectory, and symlink -> preserved and never followed.
    _write_dated(cursors_dir / "pr-old-1.json.repair-backup", "backup", old)
    _write_dated(cursors_dir / "notes.txt", "notes", old)
    sub = cursors_dir / "__pycache__"
    sub.mkdir()
    _write_dated(sub / "stale.json", "nested", old)
    if sys.platform != "win32":
        (cursors_dir / "pr-link-4.json").symlink_to(outside_file)

    stats = prune_watch_cursors(
        cursors_dir,
        referenced_names={"pr-live-2.json"},
        now=now,
    )

    assert stats.deleted == 4
    assert stats.bytes_reclaimed == expected_bytes
    assert stats.skipped_referenced == 3
    assert stats.skipped_recent == 2
    assert stats.has_more is False
    for removed in (
        "pr-old-1.json",
        "pr-old-1.json.lock",
        "pr-old-1.json.http-cache.json.gz",
        ".pr-old-1.json.deadbeef.tmp",
    ):
        assert not (cursors_dir / removed).exists()
    for preserved in (
        "PR-Live-2.json",
        "PR-Live-2.json.lock",
        "PR-Live-2.json.http-cache.json.gz",
        "pr-fresh-3.json",
        "pr-fresh-3.json.lock",
        "pr-old-1.json.repair-backup",
        "notes.txt",
        "__pycache__/stale.json",
    ):
        assert (cursors_dir / preserved).exists()
    assert outside_file.read_text(encoding="utf-8") == '{"keep": true}'

    # Symlinked root directory is refused fail-closed.
    if sys.platform != "win32":
        link_root = tmp_path / "linked-cursors"
        link_root.symlink_to(cursors_dir, target_is_directory=True)
        link_stats = prune_watch_cursors(link_root, referenced_names=frozenset(), now=now)
        assert link_stats.deleted == 0


@pytest.mark.skipif(fcntl is None, reason="POSIX flock required")
def test_prune_watch_cursors_skips_family_when_lock_is_actively_held(tmp_path: Path) -> None:
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()
    now = 1_800_000_000.0
    old = now - 48 * 3600

    cursor = cursors_dir / "pr-locked-1.json"
    lock_file = cursors_dir / "pr-locked-1.json.lock"
    cache_file = cursors_dir / "pr-locked-1.json.http-cache.json.gz"
    _write_dated(cursor, '{"cursor": 1}', old)
    _write_dated(lock_file, "", old)
    _write_dated(cache_file, "gz", old)

    fd = os.open(lock_file, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stats = prune_watch_cursors(cursors_dir, referenced_names=frozenset(), now=now)
        assert stats.deleted == 0
        assert stats.skipped_locked == 3
        assert cursor.exists() and lock_file.exists() and cache_file.exists()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    # Once unlocked, the stale unreferenced family is cleanly reclaimed.
    stats2 = prune_watch_cursors(cursors_dir, referenced_names=frozenset(), now=now)
    assert stats2.deleted == 3
    assert not cursor.exists() and not lock_file.exists() and not cache_file.exists()


def test_prune_watch_cursors_caps_per_pass_oldest_first_and_drains_with_has_more(tmp_path: Path) -> None:
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()
    now = 1_800_000_000.0

    for idx in range(5):
        # Older idx has older mtime so idx 0, 1 drain first.
        mtime = now - (100 - idx) * 3600
        _write_dated(cursors_dir / f"pr-batch-{idx}.json", f'{{"n": {idx}}}', mtime)
        _write_dated(cursors_dir / f"pr-batch-{idx}.json.lock", "", mtime)

    # Batch cap of 3 deletes two whole families (4 files), never leaving a half-deleted family.
    pass1 = prune_watch_cursors(cursors_dir, referenced_names=frozenset(), max_entries_per_pass=3, now=now)
    assert pass1.deleted == 4
    assert pass1.has_more is True
    assert not (cursors_dir / "pr-batch-0.json").exists()
    assert not (cursors_dir / "pr-batch-0.json.lock").exists()
    assert not (cursors_dir / "pr-batch-1.json").exists()
    assert not (cursors_dir / "pr-batch-1.json.lock").exists()
    assert (cursors_dir / "pr-batch-2.json").exists()

    pass2 = prune_watch_cursors(cursors_dir, referenced_names=frozenset(), max_entries_per_pass=10, now=now)
    assert pass2.deleted == 6
    assert pass2.has_more is False
    assert list(cursors_dir.iterdir()) == []


def test_controller_retention_pass_prunes_deleted_watch_cursors_and_preserves_enabled_paused_retired_and_fails_closed(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    db_path = state_dir / "vibe.sqlite"
    cursors_dir = state_dir / "watch-cursors"
    cursors_dir.mkdir()

    engine = sqlite_db.create_sqlite_engine(db_path)
    metadata.create_all(engine)
    now_iso = "2027-01-01T00:00:00Z"

    with engine.begin() as conn:
        for wid, enabled, deleted_at, retired_at, filename in (
            ("w_enabled", 1, None, None, "pr-enabled.json"),
            ("w_paused", 0, None, None, "pr-paused.json"),
            ("w_retired", 0, None, now_iso, "pr-retired.json"),
            ("w_deleted", 0, now_iso, now_iso, "pr-deleted.json"),
        ):
            conn.execute(
                run_definitions.insert().values(
                    id=wid,
                    definition_type="watch",
                    name=wid,
                    enabled=enabled,
                    command_json=json.dumps(["uv", "run", "wait_pr.py", "--state-file", str(cursors_dir / filename)]),
                    prompt="check",
                    timeout_seconds=60,
                    deleted_at=deleted_at,
                    retired_at=retired_at,
                    metadata_json="{}",
                    created_at=now_iso,
                    updated_at=now_iso,
                )
            )
    with engine.connect() as conn:
        refs = collect_referenced_watch_cursors(conn)
    assert {"pr-enabled.json", "pr-paused.json", "pr-retired.json"} <= refs
    assert "pr-deleted.json" not in refs
    engine.dispose()

    old = time.time() - 48 * 3600
    for name in ("pr-enabled.json", "pr-paused.json", "pr-retired.json", "pr-deleted.json", "pr-orphan.json"):
        _write_dated(cursors_dir / name, "{}", old)
        _write_dated(cursors_dir / f"{name}.lock", "", old)

    # First verify fail-closed when the DB query fails: nothing is deleted.
    monkeypatch.setattr(
        "core.watch_cursor_retention.collect_referenced_watch_cursors",
        lambda _conn: (_ for _ in ()).throw(RuntimeError("db error")),
    )
    try:
        assert _run_agent_core_disk_retention_pass() is False
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)
    assert (cursors_dir / "pr-deleted.json").exists()
    assert (cursors_dir / "pr-orphan.json").exists()

    # Restore query: deleted and orphan cursors + locks are pruned; enabled, paused, and retired stay intact.
    monkeypatch.undo()
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    try:
        assert _run_agent_core_disk_retention_pass() is False
    finally:
        sqlite_db.dispose_cached_sqlite_engines(db_path)

    for kept in ("pr-enabled.json", "pr-paused.json", "pr-retired.json"):
        assert (cursors_dir / kept).exists()
        assert (cursors_dir / f"{kept}.lock").exists()
    for gone in ("pr-deleted.json", "pr-orphan.json"):
        assert not (cursors_dir / gone).exists()
        assert not (cursors_dir / f"{gone}.lock").exists()
