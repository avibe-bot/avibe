"""Tests for bounded, fail-closed retention of ``<state>/watch-cursors``."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import gzip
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

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    fcntl = None  # type: ignore[assignment]

from core.controller import _run_agent_core_disk_retention_pass
from core.watch_cursor_retention import (
    RETENTION_REGISTRATION_LOCK,
    WatchCursorCandidate,
    WatchCursorRetentionPlan,
    collect_watch_cursor_retention_plan,
    extract_live_references,
    prune_watch_cursors,
    read_definition_change_fence,
    watch_cursor_registration_lock,
)
from storage.background import SQLiteBackgroundTaskStore
from storage.models import metadata

requires_posix_flock = pytest.mark.skipif(
    fcntl is None,
    reason="POSIX fcntl.flock and dir_fd primitives are required",
)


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


def _cursor_bytes(owner: str | None, *, repo: str = "avibe-bot/avibe", pr: int = 1, version: int = 1) -> bytes:
    return json.dumps({"version": version, "repo": repo, "pr": pr, "owner": owner}).encode("utf-8")


def _cache_gz_bytes(owner: str | None, *, version: int = 1) -> bytes:
    return gzip.compress(json.dumps({"version": version, "owner": owner or "", "entries": {}}).encode("utf-8"))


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
    cwd: str | None = None,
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
                id, definition_type, name, command_json, shell_command, cwd,
                prompt, message, metadata_json, enabled, deleted_at, retired_at,
                created_at, updated_at
            ) VALUES (
                :id, 'watch', :id, :command_json, :shell_command, :cwd,
                :prompt, :message, :metadata_json, :enabled, :deleted_at, :retired_at,
                :created_at, :updated_at
            )
            """
        ),
        {
            "id": def_id,
            "command_json": command_json,
            "shell_command": shell_command,
            "cwd": cwd,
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


def test_extract_live_references_preserves_spaces_unicode_wrappers_and_relative_json() -> None:
    rows = [
        # Quoted path with spaces
        (
            json.dumps(["uv", "run", "wait_pr.py", "--state-file", "$HOME/watch-cursors/my pr 42.json"]),
            None,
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
            None,
        ),
        # Windows path with uppercase .JSON
        (
            None,
            r'wait_pr.py --state-file "C:\Users\me\watch-cursors\PR-7.JSON"',
            None,
            None,
            None,
            None,
        ),
        # Equivalent path components (/./ and //) and Unicode ß that expands under casefold()
        (
            json.dumps(["wait_pr.py", "--state-file", "/straße/watch-cursors/./unicode-1.json"]),
            "wait_pr.py --state-file /av/state/watch-cursors//double-slash.json",
            None,
            None,
            None,
            None,
        ),
        # Shell wrapper in shell_command (Codex Round 2 P1) and `env bash -lc` (Astra Round 2 P1)
        (
            json.dumps(["env", "bash", "-lc", "wait_pr.py --state-file /av/state/watch-cursors/env-bash.json --repo demo"]),
            "bash -lc 'wait_pr.py --state-file /state/watch-cursors/shell-wrapped.json --forever'",
            None,
            None,
            None,
            None,
        ),
        # Relative `cat pr-rel.json` with cwd at watch-cursors (Astra Round 2 P1)
        (
            json.dumps(["cat", "pr-rel.json"]),
            None,
            None,
            None,
            None,
            "/av/state/watch-cursors",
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
            None,
        ),
        # Prose with apostrophe + quoted spaced cursor + bare directory mention
        (
            None,
            None,
            None,
            'Don\'t remove "$HOME/watch-cursors/quoted prose 5.json" or files under ~/.avibe/state/watch-cursors/.',
            json.dumps({"cursor": "meta-cursor.json.http-cache.json.gz"}),
            None,
        ),
        # Static helper script inside watch-cursors/ should NOT trip unresolved
        (
            json.dumps(["python3", "/Users/me/.avibe/state/watch-cursors/helper_watch.py"]),
            None,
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
            "unicode-1.json",
            "double-slash.json",
            "env-bash.json",
            "shell-wrapped.json",
            "pr-rel.json",
            "bundled-flags.json",
            "quoted prose 5.json",
            "meta-cursor.json",
        }
    )


@pytest.mark.parametrize(
    "cmd_json,shell_cmd,cwd",
    [
        (None, 'wait_pr.py --state-file "$HOME/watch-cursors/pr-${PR}.json"', None),
        (json.dumps(["wait_pr.py", "--state-file=$HOME/watch-cursors/pr-*.json"]), None, None),
        (None, "wait_pr.py --state-file /av/state/watch-cursors/pr-[12].json", None),
        (None, "wait_pr.py --state-file /av/state/watch-cursors/pr-[0-9].json", None),
        (None, 'wait_pr.py --state-file "$STATE_FILE"', None),
        (None, 'wait_pr.py --state-file "/tmp/watch-cursors/unterminated', None),
        (json.dumps(["wait_pr.py", "--state-file"]), None, None),
        (None, "cat pr-*.json", "/av/state/watch-cursors"),
    ],
)
def test_unresolved_live_reference_and_bracket_globs_fail_closed(
    tmp_path: Path, cmd_json: str | None, shell_cmd: str | None, cwd: str | None
) -> None:
    now = 1_800_000_000.0
    old_deleted = datetime.fromtimestamp(now - 48 * 3600, tz=timezone.utc).isoformat()
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()
    db_path = tmp_path / "vibe.sqlite"
    engine = _make_run_definitions_db(db_path)
    try:
        with engine.begin() as conn:
            _insert_definition(conn, def_id="live-dynamic", command_json=cmd_json, shell_command=shell_cmd, cwd=cwd)
            _insert_definition(
                conn,
                def_id="del-1",
                command_json=json.dumps(["wait_pr.py", "--state-file", str(cursors_dir / "pr-1.json")]),
                deleted_at=old_deleted,
            )
        with engine.connect() as conn:
            plan = collect_watch_cursor_retention_plan(conn, cursors_dir=cursors_dir, now=now)
        assert plan.unresolved_live is True
        assert plan.deleted_candidates == ()

        target = _touch_age(cursors_dir / "pr-1.json", 48 * 3600, now=now, content=_cursor_bytes("del-1"))
        stats = prune_watch_cursors(cursors_dir, plan=plan, now=now)
        assert stats.deleted == 0
        assert target.exists()
    finally:
        engine.dispose()


def test_distinguishes_managed_ownership_from_mentions_and_honors_newest_deletion(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    old_deleted = datetime.fromtimestamp(now - 48 * 3600, tz=timezone.utc).isoformat()
    recent_deleted = datetime.fromtimestamp(now - 60, tz=timezone.utc).isoformat()
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()
    other_cursors = tmp_path / "other" / "watch-cursors"
    other_cursors.mkdir(parents=True)
    not_cursors = tmp_path / "not-watch-cursors"
    not_cursors.mkdir()

    db_path = tmp_path / "vibe.sqlite"
    engine = _make_run_definitions_db(db_path)
    try:
        with engine.begin() as conn:
            # 1. Valid managed deleted waiter targeting exact cursors_dir -> eligible
            _insert_definition(
                conn,
                def_id="del-valid",
                command_json=json.dumps(["uv", "run", "wait_pr.py", "--state-file", str(cursors_dir / "pr-100.json")]),
                deleted_at=old_deleted,
            )
            # 2. Non-waiter mentions (`cat`, `echo`) and wrong directory (`other/watch-cursors`, `not-watch-cursors`) -> NOT eligible
            _insert_definition(
                conn,
                def_id="del-cat",
                shell_command=f"cat {not_cursors / 'notes.json'}",
                deleted_at=old_deleted,
            )
            _insert_definition(
                conn,
                def_id="del-echo",
                shell_command=f"echo {cursors_dir / 'notes2.json'}",
                deleted_at=old_deleted,
            )
            _insert_definition(
                conn,
                def_id="del-other-dir",
                command_json=json.dumps(["wait_pr.py", "--state-file", str(other_cursors / "notes3.json")]),
                deleted_at=old_deleted,
            )
            # 3. Reused name: one old deleted row + one just-deleted row -> newest deletion vetoes whole family!
            _insert_definition(
                conn,
                def_id="del-reused-old",
                command_json=json.dumps(["wait_pr.py", "--state-file", str(cursors_dir / "pr-reused.json")]),
                deleted_at=old_deleted,
            )
            _insert_definition(
                conn,
                def_id="del-reused-new",
                command_json=json.dumps(["wait_pr.py", "--state-file", str(cursors_dir / "pr-reused.json")]),
                deleted_at=recent_deleted,
            )
            # 4. Managed deleted waiter targeting pr-mismatch.json (but disk file has different owner / non-cursor content)
            _insert_definition(
                conn,
                def_id="del-mismatch",
                command_json=json.dumps(["wait_pr.py", "--state-file", str(cursors_dir / "pr-mismatch.json")]),
                deleted_at=old_deleted,
            )
            # 5. Retired (non-deleted) watch -> protected
            _insert_definition(
                conn,
                def_id="retired-1",
                enabled=0,
                retired_at=old_deleted,
                command_json=json.dumps(["wait_pr.py", "--state-file", str(cursors_dir / "pr-retired.json")]),
            )

        with engine.connect() as conn:
            plan = collect_watch_cursor_retention_plan(conn, cursors_dir=cursors_dir, now=now)
        assert plan.unresolved_live is False
        assert {c.base for c in plan.deleted_candidates} == {"pr-100.json", "pr-mismatch.json"}

        if fcntl is None:
            return

        # Disk setup
        _touch_age(cursors_dir / "pr-100.json", 48 * 3600, now=now, content=_cursor_bytes("del-valid"))
        _touch_age(cursors_dir / "pr-100.json.lock", 48 * 3600, now=now, content=b"")
        _touch_age(cursors_dir / "pr-100.json.http-cache.json.gz", 48 * 3600, now=now, content=_cache_gz_bytes("del-valid"))

        # Must ALL survive
        survive = [
            _touch_age(cursors_dir / "notes.json", 96 * 3600, now=now, content=b'{"note": 1}'),
            _touch_age(cursors_dir / "notes2.json", 96 * 3600, now=now, content=b'{"note": 2}'),
            _touch_age(cursors_dir / "notes3.json", 96 * 3600, now=now, content=_cursor_bytes("del-other-dir")),
            _touch_age(cursors_dir / "pr-reused.json", 96 * 3600, now=now, content=_cursor_bytes("del-reused-old")),
            _touch_age(cursors_dir / "pr-mismatch.json", 96 * 3600, now=now, content=_cursor_bytes("some-other-watch")),
            _touch_age(cursors_dir / "pr-retired.json", 96 * 3600, now=now, content=_cursor_bytes("retired-1")),
            _touch_age(cursors_dir / "pr-151.backup.json", 96 * 3600, now=now),
            _touch_age(cursors_dir / ".pr-151.json.saved.tmp", 96 * 3600, now=now),
            _touch_age(cursors_dir / "x.json.lock.lock", 96 * 3600, now=now),
        ]

        stats = prune_watch_cursors(cursors_dir, plan=plan, now=now)
        assert stats.deleted == 3
        assert stats.skipped_invalid == 1
        assert not (cursors_dir / "pr-100.json").exists()
        assert not (cursors_dir / "pr-100.json.lock").exists()
        assert not (cursors_dir / "pr-100.json.http-cache.json.gz").exists()
        for p in survive:
            assert p.exists(), f"{p.name} must not be deleted"
    finally:
        engine.dispose()


def test_fails_closed_when_pinned_locking_unavailable(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()
    target = _touch_age(cursors_dir / "pr-win.json", 48 * 3600, now=now, content=_cursor_bytes("del-1"))
    plan = WatchCursorRetentionPlan(
        referenced_folded=frozenset(),
        deleted_candidates=(WatchCursorCandidate("pr-win.json", frozenset({"del-1"})),),
        unresolved_live=False,
    )
    with patch("core.watch_cursor_retention._supports_pinned_locking", return_value=False):
        stats = prune_watch_cursors(cursors_dir, plan=plan, now=now)
    assert stats.deleted == 0
    assert target.exists()


@requires_posix_flock
def test_pinned_root_rejects_symlink_root_and_symlink_members(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = _touch_age(outside / "victim.json", 96 * 3600, now=now, content=_cursor_bytes("del-1"))

    symlink_root = tmp_path / "watch-cursors-link"
    symlink_root.symlink_to(outside)

    plan = WatchCursorRetentionPlan(
        referenced_folded=frozenset(),
        deleted_candidates=(WatchCursorCandidate("victim.json", frozenset({"del-1"})),),
        unresolved_live=False,
    )
    stats = prune_watch_cursors(symlink_root, plan=plan, now=now)
    assert stats.deleted == 0
    assert outside_file.exists()

    # Symlinked lock inside a real root must fail closed without following symlink.
    real_root = tmp_path / "watch-cursors"
    real_root.mkdir()
    target = _touch_age(real_root / "sym-family.json", 96 * 3600, now=now, content=_cursor_bytes("del-2"))
    outside_lock = _touch_age(outside / "real.lock", 96 * 3600, now=now, content=b"")
    (real_root / "sym-family.json.lock").symlink_to(outside_lock)

    plan2 = WatchCursorRetentionPlan(
        referenced_folded=frozenset(),
        deleted_candidates=(WatchCursorCandidate("sym-family.json", frozenset({"del-2"})),),
        unresolved_live=False,
    )
    stats2 = prune_watch_cursors(real_root, plan=plan2, now=now)
    assert stats2.deleted == 0
    assert stats2.skipped_locked == 1
    assert target.exists()
    assert outside_lock.exists()


@requires_posix_flock
def test_active_lock_and_recent_companion_protect_entire_family(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()

    a_json = _touch_age(cursors_dir / "pr-a.json", 48 * 3600, now=now, content=_cursor_bytes("del-a"))
    a_lock = _touch_age(cursors_dir / "pr-a.json.lock", 48 * 3600, now=now, content=b"")
    a_cache = _touch_age(cursors_dir / "pr-a.json.http-cache.json.gz", 48 * 3600, now=now, content=_cache_gz_bytes("del-a"))

    b_json = _touch_age(cursors_dir / "pr-b.json", 48 * 3600, now=now, content=_cursor_bytes("del-b"))
    b_lock = _touch_age(cursors_dir / "pr-b.json.lock", 48 * 3600, now=now, content=b"")
    b_cache = _touch_age(cursors_dir / "pr-b.json.http-cache.json.gz", 60, now=now, content=_cache_gz_bytes("del-b"))

    plan = WatchCursorRetentionPlan(
        referenced_folded=frozenset(),
        deleted_candidates=(
            WatchCursorCandidate("pr-a.json", frozenset({"del-a"})),
            WatchCursorCandidate("pr-b.json", frozenset({"del-b"})),
        ),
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


@requires_posix_flock
def test_wait_pr_and_http_cache_fail_closed_when_lock_acquisition_fails(tmp_path: Path) -> None:
    wait_pr = _load_wait_script("wait_pr")
    common = _load_wait_script("_github_wait_common")

    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()
    cursor = cursors_dir / "pr-sym.json"
    outside_lock = tmp_path / "outside.lock"
    outside_lock.write_bytes(b"")
    # Symlinked lock makes O_NOFOLLOW fail -> wait_pr MUST raise StatePersistenceError, NOT write unlocked!
    (cursors_dir / "pr-sym.json.lock").symlink_to(outside_lock)

    with pytest.raises(wait_pr.StatePersistenceError):
        wait_pr._write_state_file(str(cursor), repo="avibe-bot/avibe", pr_number=1)
    assert not cursor.exists()

    # HTTP cache MUST skip optional write/remove when lock acquisition fails, NOT race unlocked!
    cache_path = cursors_dir / "pr-sym.json.http-cache.json.gz"
    cache = common.ResponseCache()
    cache.store("https://api.github.com/test", '"etag"', {"ok": True})
    cache.save_file(cache_path, owner="w1", token_fingerprint="fp")
    assert not cache_path.exists()

    cache_path.write_bytes(b"existing")
    common.ResponseCache.remove_file(cache_path)
    assert cache_path.exists()


@requires_posix_flock
def test_wait_pr_and_http_cache_serialize_with_pruner_and_retry_detached_lock(tmp_path: Path) -> None:
    wait_pr = _load_wait_script("wait_pr")
    common = _load_wait_script("_github_wait_common")

    now = 1_800_000_000.0
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()
    cursor = _touch_age(cursors_dir / "pr-55.json", 48 * 3600, now=now, content=_cursor_bytes("del-55"))
    lock = _touch_age(cursors_dir / "pr-55.json.lock", 48 * 3600, now=now, content=b"")
    cache_path = cursors_dir / "pr-55.json.http-cache.json.gz"

    plan = WatchCursorRetentionPlan(
        referenced_folded=frozenset(),
        deleted_candidates=(WatchCursorCandidate("pr-55.json", frozenset({"del-55"})),),
        unresolved_live=False,
    )
    with wait_pr._state_file_lock(cursor):
        stats = prune_watch_cursors(cursors_dir, plan=plan, now=now)
    assert stats.deleted == 0
    assert stats.skipped_locked == 1
    assert cursor.exists()

    with common._http_cache_lock(cache_path) as locked:
        assert locked is True
        stats2 = prune_watch_cursors(cursors_dir, plan=plan, now=now)
    assert stats2.deleted == 0
    assert stats2.skipped_locked == 1
    assert cursor.exists()

    # Detached-lock retry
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


@requires_posix_flock
def test_resumes_beyond_already_cleaned_prefix_on_deadline(tmp_path: Path) -> None:
    now = 1_800_000_000.0
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()
    # First candidate is already gone; second is stale on disk.
    stale = _touch_age(cursors_dir / "pr-stale.json", 48 * 3600, now=now, content=_cursor_bytes("del-2"))

    plan = WatchCursorRetentionPlan(
        referenced_folded=frozenset(),
        deleted_candidates=(
            WatchCursorCandidate("pr-already-gone.json", frozenset({"del-1"})),
            WatchCursorCandidate("pr-stale.json", frozenset({"del-2"})),
        ),
        unresolved_live=False,
    )

    # Pass 1 hits deadline immediately after inspecting the absent prefix.
    ticks = iter([100.0, 200.0, 200.0])
    with patch("core.watch_cursor_retention.time.monotonic", side_effect=lambda: next(ticks, 200.0)):
        stats1 = prune_watch_cursors(cursors_dir, plan=plan, max_time_s=0.01, now=now)
    assert stats1.deleted == 0
    assert stats1.has_more is True
    assert stats1.next_cursor == "pr-already-gone.json"
    assert stale.exists()

    # Pass 2 resumes from stats1.next_cursor -> starts directly at pr-stale.json and deletes it!
    ticks2 = iter([100.0, 200.0, 200.0])
    with patch("core.watch_cursor_retention.time.monotonic", side_effect=lambda: next(ticks2, 200.0)):
        stats2 = prune_watch_cursors(
            cursors_dir,
            plan=plan,
            start_after=stats1.next_cursor,
            max_time_s=0.01,
            now=now,
        )
    assert stats2.deleted == 1
    assert not stale.exists()


def test_linear_extraction_handles_huge_delimiter_free_payload_fast() -> None:
    huge = "a" * 200_000 + " pr-1.json " + "b" * 200_000
    t0 = time.monotonic()
    refs, unresolved = extract_live_references([(None, None, huge, huge, None, None)])
    elapsed = time.monotonic() - t0
    assert unresolved is False
    assert "pr-1.json" in refs
    assert elapsed < 0.25


@requires_posix_flock
def test_registration_lock_and_commit_ordered_fence_catch_backdated_retarget(tmp_path: Path) -> None:
    """Even when a concurrent retarget writes an older updated_at timestamp, cleanup still protects the cursor."""
    db_path = tmp_path / "vibe.sqlite"
    engine = _make_run_definitions_db(db_path)
    cursors_dir = tmp_path / "watch-cursors"
    cursors_dir.mkdir()

    now_dt = datetime.now(timezone.utc)
    old_deleted = (now_dt - timedelta(hours=48)).isoformat()
    newer_ts = (now_dt - timedelta(hours=1)).isoformat()
    backdated_ts = (now_dt - timedelta(hours=24)).isoformat()
    now_ts = time.time()

    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            _insert_definition(
                conn,
                def_id="del-race",
                command_json=json.dumps(["wait_pr.py", "--state-file", str(cursors_dir / "pr-race.json")]),
                deleted_at=old_deleted,
                updated_at=newer_ts,
            )
            _insert_definition(
                conn,
                def_id="del-stale",
                command_json=json.dumps(["wait_pr.py", "--state-file", str(cursors_dir / "pr-stale.json")]),
                deleted_at=old_deleted,
                updated_at=old_deleted,
            )
            _insert_definition(
                conn,
                def_id="paused-target",
                enabled=0,
                command_json=json.dumps(["wait_pr.py", "--state-file", str(cursors_dir / "pr-other.json")]),
                updated_at=backdated_ts,
            )

        _touch_age(cursors_dir / "pr-race.json", 48 * 3600, now=now_ts, content=_cursor_bytes("del-race"))
        _touch_age(cursors_dir / "pr-stale.json", 48 * 3600, now=now_ts, content=_cursor_bytes("del-stale"))
        _touch_age(cursors_dir / "pr-stale.json.lock", 48 * 3600, now=now_ts, content=b"")

        # Retarget paused-target to pr-race.json with a BACKDATED updated_at (< MAX(updated_at)) right before prune.
        real_prune = prune_watch_cursors

        def _racy_prune(*args, **kwargs):
            with watch_cursor_registration_lock(cursors_dir), engine.begin() as wconn:
                wconn.execute(
                    text("UPDATE run_definitions SET command_json = :cmd, updated_at = :u WHERE id = 'paused-target'"),
                    {
                        "cmd": json.dumps(["wait_pr.py", "--state-file", str(cursors_dir / "pr-race.json")]),
                        "u": backdated_ts,
                    },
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
        assert not (cursors_dir / "pr-stale.json").exists()
        assert not (cursors_dir / "pr-stale.json.lock").exists()

        # Verify SQLiteBackgroundTaskStore._upsert_definition sets the dirty flag under .retention.lock.
        store = SQLiteBackgroundTaskStore(db_path)
        try:
            retention_lock = cursors_dir / RETENTION_REGISTRATION_LOCK
            retention_lock.write_bytes(b"")
            assert retention_lock.stat().st_size == 0
            store.upsert_watch(
                {
                    "id": "watch-store-test",
                    "name": "watch-store-test",
                    "session_id": None,
                    "command": ["wait_pr.py", "--state-file", str(cursors_dir / "pr-new.json")],
                    "shell_command": None,
                    "cwd": str(tmp_path),
                    "mode": "forever",
                    "enabled": False,
                    "metadata": {},
                    "created_at": newer_ts,
                    "updated_at": newer_ts,
                }
            )
            assert retention_lock.stat().st_size > 0
            with engine.connect() as conn:
                assert read_definition_change_fence(conn)[0] in ("revisions", "data_version")
        finally:
            store.close()
    finally:
        engine.dispose()
