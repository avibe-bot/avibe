"""Tests for bounded, fail-closed retention of ``<state>/watch-cursors``."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text

from core.controller import _run_agent_core_disk_retention_pass
from core.watch_cursor_retention import (
    WatchCursorRetentionPlan,
    collect_live_watch_cursor_delta,
    collect_watch_cursor_retention_plan,
    extract_live_references,
    prune_watch_cursors,
)
from storage.models import metadata


def _load_wait_script(name: str):
    scripts_dir = Path(__file__).resolve().parents[1] / "skills" / "background-watch-hook" / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    module_name = f"_test_{name.replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(module_name, scripts_dir / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _touch_age(path: Path, age_seconds: float, *, now: float, content: bytes = b"{}") -> Path:
    path.write_bytes(content)
    ts = now - age_seconds
    os.utime(path, (ts, ts))
    return path


def _make_run_definitions_db(db_path: Path):
    engine = create_engine(f"sqlite:///{db_path}")
    metadata.create_all(engine)
    return engine


def _insert_definition(
    conn,
    *,
    def_id: str,
    command_json: str | None = None,
    shell_command: str | None = None,
    prompt: str | None = None,
    message: str | None = None,
    metadata_json: str = "{}",
    enabled: int = 1,
    deleted_at: str | None = None,
    retired_at: str | None = None,
    updated_at: str = "2026-12-30T00:00:00+00:00",
) -> None:
    conn.execute(
        text(
            """
            INSERT INTO run_definitions (
                id, definition_type, name, command_json, shell_command,
                prompt, message, metadata_json, enabled, deleted_at, retired_at,
                created_at, updated_at
            ) VALUES (
                :id, 'watch', :id, :command_json, :shell_command,
                :prompt, :message, :metadata_json, :enabled, :deleted_at, :retired_at,
                :created_at, :updated_at
            )
            """
        ),
        {
            "id": def_id,
            "command_json": command_json,
            "shell_command": shell_command,
            "prompt": prompt,
            "message": message,
            "metadata_json": metadata_json,
            "enabled": enabled,
            "deleted_at": deleted_at,
            "retired_at": retired_at,
            "created_at": updated_at,
            "updated_at": updated_at,
        },
    )


def test_extract_live_references_preserves_spaces_flags_windows_and_case() -> None:
    rows = [
        # Quoted path with spaces
        (
            json.dumps(["uv", "run", "wait_pr.py", "--state-file", "$HOME/watch-cursors/my pr 42.json"]),
            None,
            None,
            None,
            None,
        ),
        # Relative --state-file= with spaces
        (
            json.dumps(["uv", "run", "wait_pr.py", "--state-file=rel pr 99.json"]),
            None,
            None,
            None,
            None,
        ),
        # Windows path with uppercase .JSON
        (
            None,
            r'wait_pr.py --state-file "C:\Users\me\watch-cursors\PR-7.JSON"',
            None,
            None,
            None,
        ),
        # bash -lc inline script containing a real cursor + shell variables unrelated to cursor name
        (
            json.dumps(
                [
                    "bash",
                    "-lc",
                    'rc=1; wait_pr.py --state-file /tmp/watch-cursors/bash-wrapped.json; rc=$?; exit "$rc"',
                ]
            ),
            None,
            None,
            None,
            None,
        ),
        # Legacy multi-flag bundled argv element
        (
            json.dumps(
                [
                    "uv",
                    "run",
                    "wait_pr.py",
                    "--repo avibe-bot/avibe --state-file /tmp/watch-cursors/bundled-flags.json --workflow lint",
                ]
            ),
            None,
            None,
            None,
            None,
        ),
        # Prose with apostrophe + quoted spaced cursor + bare directory mention
        (
            None,
            None,
            None,
            'Don\'t remove "$HOME/watch-cursors/quoted prose 5.json" or files under ~/.avibe/state/watch-cursors/.',
            json.dumps({"cursor": "meta-cursor.json.http-cache.json.gz"}),
        ),
        # Static helper script inside watch-cursors/ should NOT trip unresolved
        (
            json.dumps(["python3", "/Users/me/.avibe/state/watch-cursors/helper_watch.py"]),
            None,
            None,
            None,
            None,
        ),
    ]
    refs, unresolved = extract_live_references(rows)
    assert unresolved is False
    assert refs == frozenset(
        {
            "my pr 42.json",
            "rel pr 99.json",
            "pr-7.json",
            "bash-wrapped.json",
            "bundled-flags.json",
            "quoted prose 5.json",
            "meta-cursor.json",
        }
    )


@pytest.mark.parametrize(
    "cmd_json,shell_cmd",
    [
        (None, 'wait_pr.py --state-file "$HOME/watch-cursors/pr-${PR}.json"'),
        (json.dumps(["wait_pr.py", "--state-file=$HOME/watch-cursors/pr-*.json"]), None),
        (None, 'wait_pr.py --state-file "$STATE_FILE"'),
        (None, 'wait_pr.py --state-file "/tmp/watch-cursors/unterminated'),
        (json.dumps(["wait_pr.py", "--state-file"]), None),
    ],
)
def test_unresolved_live_reference_fails_closed(tmp_path: Path, cmd_json: str | None, shell_cmd: str | None) -> None:
    now = 1_800_000_000.0
    old_deleted = datetime.fromtimestamp(now - 48 * 3600, tz=timezone.utc).isoformat()
    db_path = tmp_path / "vibe.sqlite"
    engine = _make_run_definitions_db(db_path)
    try:
        with engine.begin() as conn:
            _insert_definition(conn, def_id="live-dynamic", command_json=cmd_json, shell_command=shell_cmd)
            _insert_definition(
                conn,
                def_id="del-1",
                command_json=json.dumps(["wait_pr.py", "--state-file", "/tmp/watch-cursors/old-1.json"]),
                deleted_at=old_deleted,
            )
        with engine.connect() as conn:
            plan = collect_watch_cursor_retention_plan(conn, now=now)
        assert plan.unresolved_live is True
        assert plan.deleted_candidates == ()

        cursors_dir = tmp_path / "watch-cursors"
        cursors_dir.mkdir()
        target = _touch_age(cursors_dir / "old-1.json", 48 * 3600, now=now)
        stats = prune_watch_cursors(cursors_dir, plan=plan, now=now)
        assert stats.deleted == 0
        assert target.exists()
    finally:
        engine.dispose()


def test_positive_ownership_preserves_untracked_user_and_retired_files(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    old_deleted = datetime.fromtimestamp(now - 48 * 3600, tz=timezone.utc).isoformat()
    recent_deleted = datetime.fromtimestamp(now - 3600, tz=timezone.utc).isoformat()
    db_path = tmp_path / "vibe.sqlite"
    engine = _make_run_definitions_db(db_path)
    try:
        with engine.begin() as conn:
            # Eligible deleted watch (> 24h)
            _insert_definition(
                conn,
                def_id="del-old",
                command_json=json.dumps(["wait_pr.py", "--state-file", "$HOME/.avibe/state/watch-cursors/pr-100.json"]),
                deleted_at=old_deleted,
            )
            # Recently deleted watch (< 24h) -> must NOT be pruned yet
            _insert_definition(
                conn,
                def_id="del-recent",
                command_json=json.dumps(["wait_pr.py", "--state-file", "$HOME/.avibe/state/watch-cursors/pr-101.json"]),
                deleted_at=recent_deleted,
            )
            # Retired (non-deleted) watch -> must remain protected for resume
            _insert_definition(
                conn,
                def_id="retired-1",
                enabled=0,
                retired_at=old_deleted,
                command_json=json.dumps(["wait_pr.py", "--state-file", "$HOME/.avibe/state/watch-cursors/pr-102.json"]),
            )
            # Deleted watch whose cursor is reused by a live watch (different case) -> protected
            _insert_definition(
                conn,
                def_id="del-reused",
                command_json=json.dumps(["wait_pr.py", "--state-file", "$HOME/.avibe/state/watch-cursors/pr-103.json"]),
                deleted_at=old_deleted,
            )
            _insert_definition(
                conn,
                def_id="live-reused",
                enabled=0,
                command_json=json.dumps(["wait_pr.py", "--state-file", r"C:\state\watch-cursors\PR-103.JSON"]),
            )

        with engine.connect() as conn:
            plan = collect_watch_cursor_retention_plan(conn, now=now)
        assert plan.unresolved_live is False
        assert plan.deleted_candidates == ("pr-100.json",)

        cursors_dir = tmp_path / "watch-cursors"
        cursors_dir.mkdir()
        # Eligible family
        _touch_age(cursors_dir / "pr-100.json", 48 * 3600, now=now, content=b'{"v":1}')
        _touch_age(cursors_dir / "pr-100.json.lock", 48 * 3600, now=now, content=b"")
        _touch_age(cursors_dir / "pr-100.json.http-cache.json.gz", 48 * 3600, now=now, content=b"gzdata")

        # Ambiguous / user / non-owned / retired / recent files: ALL must survive
        protected = [
            _touch_age(cursors_dir / "notes.json", 96 * 3600, now=now),
            _touch_age(cursors_dir / "pr-151.backup.json", 96 * 3600, now=now),
            _touch_age(cursors_dir / ".pr-151.json.saved.tmp", 96 * 3600, now=now),
            _touch_age(cursors_dir / "x.json.lock.lock", 96 * 3600, now=now),
            _touch_age(cursors_dir / "pr-101.json", 96 * 3600, now=now),
            _touch_age(cursors_dir / "pr-102.json", 96 * 3600, now=now),
            _touch_age(cursors_dir / "pr-103.json", 96 * 3600, now=now),
        ]

        stats = prune_watch_cursors(cursors_dir, plan=plan, now=now)
        assert stats.deleted == 3
        assert stats.bytes_reclaimed == len(b'{"v":1}') + len(b"gzdata")
        assert not (cursors_dir / "pr-100.json").exists()
        assert not (cursors_dir / "pr-100.json.lock").exists()
        assert not (cursors_dir / "pr-100.json.http-cache.json.gz").exists()
        for p in protected:
            assert p.exists(), f"{p.name} should never be deleted"
    finally:
        engine.dispose()


def test_pinned_root_rejects_symlink_root_and_symlink_members(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = _touch_age(outside / "victim.json", 96 * 3600, now=now)

    symlink_root = tmp_path / "watch-cursors-link"
    symlink_root.symlink_to(outside)

    plan = WatchCursorRetentionPlan(
        referenced_folded=frozenset(),
        deleted_candidates=("victim.json",),
        unresolved_live=False,
    )
    stats = prune_watch_cursors(symlink_root, plan=plan, now=now)
    assert stats.deleted == 0
    assert outside_file.exists()

    # Symlinked lock or member inside a real root must skip the whole family (never follow lock symlink).
    real_root = tmp_path / "watch-cursors"
    real_root.mkdir()
    target = _touch_age(real_root / "sym-family.json", 96 * 3600, now=now)
    outside_lock = _touch_age(outside / "real.lock", 96 * 3600, now=now)
    (real_root / "sym-family.json.lock").symlink_to(outside_lock)

    plan2 = WatchCursorRetentionPlan(
        referenced_folded=frozenset(),
        deleted_candidates=("sym-family.json",),
        unresolved_live=False,
    )
    stats2 = prune_watch_cursors(real_root, plan=plan2, now=now)
    assert stats2.deleted == 0
    assert stats2.skipped_locked == 1
    assert target.exists()
    assert outside_lock.exists()


def test_active_lock_and_recent_companion_protect_entire_family(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()

    # Family A: lock is actively held -> skip entire family
    a_json = _touch_age(cursors_dir / "pr-a.json", 48 * 3600, now=now)
    a_lock = _touch_age(cursors_dir / "pr-a.json.lock", 48 * 3600, now=now)
    a_cache = _touch_age(cursors_dir / "pr-a.json.http-cache.json.gz", 48 * 3600, now=now)

    # Family B: main json is old, but http-cache is fresh -> skip entire family
    b_json = _touch_age(cursors_dir / "pr-b.json", 48 * 3600, now=now)
    b_lock = _touch_age(cursors_dir / "pr-b.json.lock", 48 * 3600, now=now)
    b_cache = _touch_age(cursors_dir / "pr-b.json.http-cache.json.gz", 60, now=now)

    plan = WatchCursorRetentionPlan(
        referenced_folded=frozenset(),
        deleted_candidates=("pr-a.json", "pr-b.json"),
        unresolved_live=False,
    )

    fd = os.open(a_lock, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stats = prune_watch_cursors(cursors_dir, plan=plan, now=now)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert stats.deleted == 0
    assert stats.skipped_locked == 1
    assert stats.skipped_recent == 1
    for p in (a_json, a_lock, a_cache, b_json, b_lock, b_cache):
        assert p.exists()


def test_recheck_unreferenced_blocks_concurrent_registration_under_lock(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()
    _touch_age(cursors_dir / "pr-raced.json", 48 * 3600, now=now)
    _touch_age(cursors_dir / "pr-raced.json.lock", 48 * 3600, now=now)
    _touch_age(cursors_dir / "pr-free.json", 48 * 3600, now=now)

    plan = WatchCursorRetentionPlan(
        referenced_folded=frozenset(),
        deleted_candidates=("pr-raced.json", "pr-free.json"),
        unresolved_live=False,
    )

    checked: list[str] = []

    def _recheck(name: str) -> bool:
        checked.append(name)
        return name != "pr-raced.json"

    stats = prune_watch_cursors(cursors_dir, plan=plan, recheck_unreferenced=_recheck, now=now)
    assert checked == ["pr-raced.json", "pr-free.json"]
    assert stats.skipped_referenced == 1
    assert stats.deleted == 1
    assert (cursors_dir / "pr-raced.json").exists()
    assert (cursors_dir / "pr-raced.json.lock").exists()
    assert not (cursors_dir / "pr-free.json").exists()
    # Temporary lock created for pr-free.json must not be left behind
    assert not (cursors_dir / "pr-free.json.lock").exists()


def test_wait_pr_and_http_cache_serialize_with_pruner_and_retry_detached_lock(tmp_path: Path) -> None:
    wait_pr = _load_wait_script("wait_pr")
    common = _load_wait_script("_github_wait_common")

    now = 1_800_000_000.0
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()
    cursor = _touch_age(cursors_dir / "pr-55.json", 48 * 3600, now=now, content=b'{"version":1}')
    lock = _touch_age(cursors_dir / "pr-55.json.lock", 48 * 3600, now=now, content=b"")
    cache_path = cursors_dir / "pr-55.json.http-cache.json.gz"

    # 1. Holding _state_file_lock blocks pruner from deleting the cursor.
    plan = WatchCursorRetentionPlan(
        referenced_folded=frozenset(),
        deleted_candidates=("pr-55.json",),
        unresolved_live=False,
    )
    with wait_pr._state_file_lock(cursor):
        stats = prune_watch_cursors(cursors_dir, plan=plan, now=now)
    assert stats.deleted == 0
    assert stats.skipped_locked == 1
    assert cursor.exists()

    # 2. Holding _http_cache_lock blocks pruner from deleting the family.
    with common._http_cache_lock(cache_path):
        stats2 = prune_watch_cursors(cursors_dir, plan=plan, now=now)
    assert stats2.deleted == 0
    assert stats2.skipped_locked == 1
    assert cursor.exists()

    # 3. Detached-lock retry: while thread 1 holds lock and unlinks it, wait_pr._state_file_lock
    #    must NOT return with the detached inode — it must retry and lock the live pathname inode.
    lock_held = threading.Event()
    proceed_unlink = threading.Event()
    waiter_ino: list[tuple[int, int]] = []

    def _holder() -> None:
        fd = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            lock_held.set()
            proceed_unlink.wait(timeout=5)
            os.unlink(lock)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _waiter() -> None:
        lock_held.wait(timeout=5)
        with wait_pr._state_file_lock(cursor):
            # Inside the lock, lock_path must exist and match a fresh writer write.
            st = os.lstat(lock)
            waiter_ino.append((st.st_dev, st.st_ino))

    t1 = threading.Thread(target=_holder)
    t2 = threading.Thread(target=_waiter)
    t1.start()
    t2.start()
    lock_held.wait(timeout=5)
    time.sleep(0.05)
    proceed_unlink.set()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert len(waiter_ino) == 1
    assert lock.exists()
    assert (os.lstat(lock).st_dev, os.lstat(lock).st_ino) == waiter_ino[0]


def test_bounded_batch_and_deadline_still_make_progress(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()
    names = [f"pr-{i}.json" for i in range(5)]
    for name in names:
        _touch_age(cursors_dir / name, 48 * 3600, now=now)

    plan = WatchCursorRetentionPlan(
        referenced_folded=frozenset(),
        deleted_candidates=tuple(names),
        unresolved_live=False,
    )

    # Even with a tiny deadline that expires after the first candidate, at least one family progresses.
    ticks = iter([100.0, 100.0, 200.0, 200.0])
    with patch("core.watch_cursor_retention.time.monotonic", side_effect=lambda: next(ticks, 200.0)):
        stats = prune_watch_cursors(cursors_dir, plan=plan, max_time_s=0.01, now=now)
    assert stats.deleted >= 1
    assert stats.has_more is True

    # Remaining files are drained in subsequent bounded passes.
    stats2 = prune_watch_cursors(cursors_dir, plan=plan, max_entries_per_pass=2, now=now)
    assert stats2.deleted == 2
    assert stats2.has_more is True
    stats3 = prune_watch_cursors(cursors_dir, plan=plan, max_entries_per_pass=10, now=now)
    assert stats3.deleted == 2
    assert stats3.has_more is False


def test_linear_extraction_handles_huge_delimiter_free_payload_fast() -> None:
    huge = "a" * 200_000 + " pr-1.json " + "b" * 200_000
    t0 = time.monotonic()
    refs, unresolved = extract_live_references([(None, None, huge, huge, None)])
    elapsed = time.monotonic() - t0
    assert unresolved is False
    assert "pr-1.json" in refs
    assert elapsed < 0.5


def test_delta_query_observes_concurrent_insert_and_update(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    old_deleted = datetime.fromtimestamp(now - 48 * 3600, tz=timezone.utc).isoformat()
    db_path = tmp_path / "vibe.sqlite"
    engine = _make_run_definitions_db(db_path)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            _insert_definition(
                conn,
                def_id="del-1",
                command_json=json.dumps(["wait_pr.py", "--state-file", "/tmp/watch-cursors/pr-1.json"]),
                deleted_at=old_deleted,
                updated_at="2026-12-30T00:00:00+00:00",
            )
            _insert_definition(
                conn,
                def_id="paused-1",
                enabled=0,
                command_json=json.dumps(["wait_pr.py", "--state-file", "/tmp/watch-cursors/pr-other.json"]),
                updated_at="2026-12-30T00:00:00+00:00",
            )

        with engine.connect() as reader:
            v0 = reader.exec_driver_sql("PRAGMA data_version").scalar()
            plan = collect_watch_cursor_retention_plan(reader, now=now)
            reader.rollback()
            assert "pr-1.json" in plan.deleted_candidates

            # Concurrent connection retargets paused-1 to pr-1.json
            with engine.begin() as writer:
                writer.execute(
                    text(
                        """
                        UPDATE run_definitions
                        SET command_json = :cmd, updated_at = :u
                        WHERE id = 'paused-1'
                        """
                    ),
                    {
                        "cmd": json.dumps(["wait_pr.py", "--state-file", "/tmp/watch-cursors/pr-1.json"]),
                        "u": "2026-12-31T00:00:00+00:00",
                    },
                )

            v1 = reader.exec_driver_sql("PRAGMA data_version").scalar()
            assert v1 != v0
            delta_refs, delta_unres, new_u, new_r = collect_live_watch_cursor_delta(
                reader,
                since_updated_at=plan.snapshot_max_updated_at,
                since_rowid=plan.snapshot_max_rowid,
            )
            reader.rollback()
            assert delta_unres is False
            assert "pr-1.json" in delta_refs
            assert new_u == "2026-12-31T00:00:00+00:00"
            assert new_r >= plan.snapshot_max_rowid
    finally:
        engine.dispose()


def test_controller_maintenance_prunes_deleted_cursors_and_detects_concurrent_registration(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "vibe.sqlite"
    engine = _make_run_definitions_db(db_path)
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()

    now_dt = datetime.now(timezone.utc)
    old_deleted = (now_dt - timedelta(hours=48)).isoformat()
    now_ts = time.time()

    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            _insert_definition(
                conn,
                def_id="del-keep-race",
                command_json=json.dumps(["wait_pr.py", "--state-file", f"{cursors_dir}/pr-race.json"]),
                deleted_at=old_deleted,
                updated_at=old_deleted,
            )
            _insert_definition(
                conn,
                def_id="del-prune",
                command_json=json.dumps(["wait_pr.py", "--state-file", f"{cursors_dir}/pr-stale.json"]),
                deleted_at=old_deleted,
                updated_at=old_deleted,
            )

        _touch_age(cursors_dir / "pr-race.json", 48 * 3600, now=now_ts)
        _touch_age(cursors_dir / "pr-stale.json", 48 * 3600, now=now_ts)
        _touch_age(cursors_dir / "pr-stale.json.lock", 48 * 3600, now=now_ts)
        _touch_age(cursors_dir / "notes.json", 48 * 3600, now=now_ts)

        # Inject a concurrent live registration right before prune_watch_cursors executes.
        real_prune = prune_watch_cursors

        def _racy_prune(*args, **kwargs):
            with engine.begin() as wconn:
                _insert_definition(
                    wconn,
                    def_id="live-concurrent",
                    enabled=0,
                    command_json=json.dumps(["wait_pr.py", "--state-file", f"{cursors_dir}/pr-race.json"]),
                    updated_at=(now_dt + timedelta(seconds=1)).isoformat(),
                )
            return real_prune(*args, **kwargs)

        with (
            patch("core.controller.paths.get_state_dir", return_value=tmp_path),
            patch("core.controller.paths.get_sqlite_state_path", return_value=db_path),
            patch("core.controller.sqlite_db.get_cached_sqlite_engine", return_value=engine),
            patch("core.watch_cursor_retention.prune_watch_cursors", side_effect=_racy_prune),
        ):
            _run_agent_core_disk_retention_pass()

        assert (cursors_dir / "pr-race.json").exists()
        assert (cursors_dir / "notes.json").exists()
        assert not (cursors_dir / "pr-stale.json").exists()
        assert not (cursors_dir / "pr-stale.json.lock").exists()
    finally:
        engine.dispose()
