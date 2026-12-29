"""First-start SQLite publication vs cached writer bindings and early UI session reads."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from config import paths
from core import device_channel_release
from storage import db, importer, migrations
from storage.lock import MigrationFileLock, migration_lock_path_for
from storage.registry_binding import (
    IncompatibleDatabaseRevisionError,
    RegistryBinding,
    ordinary_missing_registry,
)

pytestmark = pytest.mark.no_sqlite_template


def _inode(path: Path) -> tuple[int, int]:
    st = path.stat()
    return (st.st_dev, st.st_ino)


@pytest.mark.parametrize("synchronous_full", [False, True])
def test_cached_identityless_binding_is_replaced_after_first_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, synchronous_full: bool
) -> None:
    """Exp 1: a cached writer binding without identity does not outlive first publication."""
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    target = paths.get_sqlite_state_path()
    assert not target.exists()

    before = db.get_cached_sqlite_engine(synchronous_full=synchronous_full)
    key = (target.expanduser().absolute(), False, True, False, synchronous_full)
    assert db._cached_bindings[key].identity is None

    migrations.run_migrations(target)
    published_inode = _inode(target)

    # An engine handle already held from before publication fails once on check().
    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        with before.connect() as conn:
            conn.exec_driver_sql("SELECT 1").fetchone()

    # The next lookup drops the identity-less binding and selects the published file afresh.
    after = db.get_cached_sqlite_engine(synchronous_full=synchronous_full)
    assert after is not before
    assert db._cached_bindings[key].identity == published_inode
    with after.connect() as conn:
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").fetchall()


@pytest.mark.parametrize("first_full,second_full", [(False, True), (True, False)])
def test_neighbour_durability_identityless_binding_is_dropped_after_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_full: bool, second_full: bool
) -> None:
    """NORMAL/FULL neighbour with identity=None is also dropped when the first DB appears."""
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    target = paths.get_sqlite_state_path()
    assert not target.exists()

    first_before = db.get_cached_sqlite_engine(synchronous_full=first_full)
    first_key = (target.expanduser().absolute(), False, True, False, first_full)
    second_key = (target.expanduser().absolute(), False, True, False, second_full)
    assert db._cached_bindings[first_key].identity is None

    migrations.run_migrations(target)
    published_inode = _inode(target)

    second_after = db.get_cached_sqlite_engine(synchronous_full=second_full)
    assert first_key not in db._cached_engines
    assert first_key not in db._cached_bindings
    assert db._cached_bindings[second_key].identity == published_inode

    first_after = db.get_cached_sqlite_engine(synchronous_full=first_full)
    assert first_after is not first_before
    assert db._cached_bindings[first_key] is db._cached_bindings[second_key]
    with first_after.connect() as conn:
        assert conn.exec_driver_sql("SELECT 1").scalar_one() == 1


def test_inflight_connect_across_first_publication_fails_once_then_next_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exp 1b: an in-flight open_writer waiting on MigrationFileLock fails once; next lookup recovers."""
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    target = paths.get_sqlite_state_path()
    assert not target.exists()

    ui_ready = threading.Event()
    ui_done = threading.Event()
    inflight_errors: list[Exception] = []

    def inflight_caller() -> None:
        engine = db.get_cached_sqlite_engine()
        ui_ready.set()
        try:
            with engine.connect() as conn:
                conn.exec_driver_sql("SELECT 1").fetchone()
        except Exception as exc:
            inflight_errors.append(exc)
        finally:
            ui_done.set()

    with MigrationFileLock(migration_lock_path_for(target), timeout_seconds=None):
        thread = threading.Thread(target=inflight_caller, daemon=True)
        thread.start()
        assert ui_ready.wait(10)
        migrations.run_migrations(target)
    assert ui_done.wait(10)

    assert len(inflight_errors) == 1
    assert isinstance(inflight_errors[0], IncompatibleDatabaseRevisionError)

    recovered = db.get_cached_sqlite_engine()
    with recovered.connect() as conn:
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").fetchall()


def test_api_session_and_access_digest_are_readonly_and_create_no_file_before_first_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opening the page on an empty home creates no SQLite file and caches no writer binding."""
    from vibe import ui_server
    from vibe.authorization import AuthorizationContext

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    target = paths.get_sqlite_state_path()
    assert not target.exists()

    # Viewer exercises the actual SQLite project-ACL query inside reader_access_digest.
    viewer = AuthorizationContext(instance_role="viewer", email="viewer@example.com", is_remote=True)

    client = ui_server.app.test_client()
    response = client.get("/api/session")
    assert response.status_code == 200
    body = response.get_json()
    assert body["remote"] is False
    assert "letters" not in body
    assert ui_server._reader_access_digest(viewer) is None

    # No DB or WAL/SHM sidecars created, and no writer binding cached.
    for suffix in ("", "-wal", "-shm", "-journal"):
        assert not Path(f"{target}{suffix}").exists()
    assert db._cached_bindings == {}
    assert db._cached_engines == {}

    # Real first start publishes cleanly, and the next /api/session reads it read-only.
    report = importer.repair_sqlite_state(primary_platform="avibe", include_counts=False)
    assert report.imported is True

    response2 = client.get("/api/session")
    assert response2.status_code == 200
    assert response2.get_json().get("letters") is True
    digest = ui_server._reader_access_digest(viewer)
    assert isinstance(digest, str) and len(digest) == 32
    # Still no writer binding created by /api/session alone.
    assert db._cached_bindings == {}


@pytest.mark.parametrize("mode", ["before_service", "inside_ordinary_missing", "zero_byte"])
def test_preexisting_empty_db_before_service_still_migrates_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Exp 2a/2b/2c: if another writer creates an empty file early, first start still produces a valid DB."""
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    target = paths.get_sqlite_state_path()
    assert not target.exists()

    if mode == "zero_byte":
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
        report = importer.repair_sqlite_state(primary_platform="avibe", include_counts=False)
    elif mode == "before_service":
        with db.get_cached_sqlite_engine().connect() as conn:
            assert conn.exec_driver_sql("SELECT name FROM sqlite_schema").fetchall() == []
        assert target.exists() and target.stat().st_size > 0
        report = importer.repair_sqlite_state(primary_platform="avibe", include_counts=False)
    else:
        with ordinary_missing_registry(target):
            def early_writer() -> list[tuple]:
                with db.get_cached_sqlite_engine().connect() as conn:
                    return conn.exec_driver_sql("SELECT name FROM sqlite_schema").fetchall()

            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(early_writer).result(timeout=10) == []
            assert target.exists() and target.stat().st_size > 0
            report = importer.repair_sqlite_state(primary_platform="avibe", include_counts=False)

    assert report.imported is True
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as ro:
        assert ro.execute("SELECT version_num FROM alembic_version").fetchall()
        assert ro.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


def test_established_binding_with_identity_still_refuses_replaced_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cached binding that ALREADY has an identity must keep refusing any inode swap."""
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    target = paths.get_sqlite_state_path()
    replacement = tmp_path / "replacement.sqlite"
    migrations.run_migrations(target)
    migrations.run_migrations(replacement)

    engine = db.get_cached_sqlite_engine()
    key = (target.expanduser().absolute(), False, True, False, False)
    original_inode = _inode(target)
    assert db._cached_bindings[key].identity == original_inode

    os.replace(replacement, target)
    assert _inode(target) != original_inode

    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        db.get_cached_sqlite_engine()
    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        db.get_cached_sqlite_engine(synchronous_full=True)
    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        with engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1").fetchone()


@pytest.mark.parametrize("foreign_exists", [True, False])
def test_identityless_binding_still_refuses_symlink_redirect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, foreign_exists: bool
) -> None:
    """Redirecting a symlinked state directory while absent must NOT be accepted as first publication."""
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    target_a = dir_a / "vibe.sqlite"
    target_b = dir_b / "vibe.sqlite"
    if foreign_exists:
        migrations.run_migrations(target_b)

    state_link = tmp_path / "state-link"
    state_link.symlink_to(dir_a, target_is_directory=True)
    alias = state_link / "vibe.sqlite"
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: alias)

    db.get_cached_sqlite_engine()
    key = (alias.expanduser().absolute(), False, True, False, False)
    assert db._cached_bindings[key].identity is None
    assert db._cached_bindings[key].path == target_a.resolve()

    state_link.unlink()
    state_link.symlink_to(dir_b, target_is_directory=True)

    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        db.get_cached_sqlite_engine()
    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        db.get_cached_sqlite_engine(synchronous_full=True)


def test_identityless_binding_preserves_original_selection_after_failed_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed preflight must NOT forget the selected directory and accept a later redirect."""
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    target_a = dir_a / "vibe.sqlite"
    target_b = dir_b / "vibe.sqlite"

    future = tmp_path / "future.sqlite"
    migrations.run_migrations(future)
    with closing(sqlite3.connect(future)) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO state_meta(key, value_json, updated_at) VALUES ('compatibility_epoch', '999', 'now')"
        )
        conn.commit()
    migrations.run_migrations(target_b)

    state_link = tmp_path / "state-link"
    state_link.symlink_to(dir_a, target_is_directory=True)
    alias = state_link / "vibe.sqlite"
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: alias)

    db.get_cached_sqlite_engine()
    key = (alias.expanduser().absolute(), False, True, False, False)
    original_binding = db._cached_bindings[key]
    assert original_binding.identity is None

    os.replace(future, target_a)
    with pytest.raises(IncompatibleDatabaseRevisionError):
        db.get_cached_sqlite_engine()

    # The original selection for dir_a is preserved in the cache.
    assert db._cached_bindings[key] is original_binding
    assert original_binding.path == target_a.resolve()

    # Redirecting the symlink to a compatible dir_b afterwards MUST still be refused.
    state_link.unlink()
    state_link.symlink_to(dir_b, target_is_directory=True)
    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        db.get_cached_sqlite_engine()


def test_identityless_binding_refuses_redirect_or_swap_during_reselection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory redirect or inode swap between _inspect() and candidate selection must be refused."""
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    target_a = dir_a / "vibe.sqlite"
    target_b = dir_b / "vibe.sqlite"
    migrations.run_migrations(target_a)
    migrations.run_migrations(target_b)

    staged_a = tmp_path / "staged_a.sqlite"
    os.replace(target_a, staged_a)

    state_link = tmp_path / "state-link"
    state_link.symlink_to(dir_a, target_is_directory=True)
    alias = state_link / "vibe.sqlite"
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: alias)

    db.get_cached_sqlite_engine()
    os.replace(staged_a, target_a)

    real_binding = db.RegistryBinding
    swapped = False

    def redirect_on_candidate(orig: Path) -> RegistryBinding:
        nonlocal swapped
        if not swapped:
            swapped = True
            state_link.unlink()
            state_link.symlink_to(dir_b, target_is_directory=True)
        return real_binding(orig)

    monkeypatch.setattr(db, "RegistryBinding", redirect_on_candidate)
    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        db.get_cached_sqlite_engine()

    # Also test same-path inode swap (ino1 -> ino2) between _inspect() and candidate selection.
    db.dispose_cached_sqlite_engines()
    monkeypatch.setattr(db, "RegistryBinding", real_binding)
    same_path = tmp_path / "same_path_swap" / "vibe.sqlite"
    staged_1 = tmp_path / "same_swap_1.sqlite"
    staged_2 = tmp_path / "same_swap_2.sqlite"
    migrations.run_migrations(staged_1)
    migrations.run_migrations(staged_2)
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: same_path)

    db.get_cached_sqlite_engine()
    same_path.parent.mkdir(parents=True, exist_ok=True)
    os.replace(staged_1, same_path)
    swapped_same = False

    def swap_inode_on_candidate(orig: Path) -> RegistryBinding:
        nonlocal swapped_same
        if not swapped_same:
            swapped_same = True
            os.replace(staged_2, same_path)
        return real_binding(orig)

    monkeypatch.setattr(db, "RegistryBinding", swap_inode_on_candidate)
    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        db.get_cached_sqlite_engine()


def test_retired_identityless_handle_refuses_to_recreate_after_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After an identity-less binding is retired on refresh, the retained old handle refuses rather than recreating."""
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    target = paths.get_sqlite_state_path()
    assert not target.exists()

    old_engine = db.get_cached_sqlite_engine()
    key = (target.expanduser().absolute(), False, True, False, False)
    old_binding = db._cached_bindings[key]
    assert old_binding.identity is None

    migrations.run_migrations(target)
    live_engine = db.get_cached_sqlite_engine()
    assert live_engine is not old_engine
    assert old_binding._retired is True

    # Move the published DB aside: without _retired, old_engine.open_writer would see absence and recreate it!
    aside = tmp_path / "aside.sqlite"
    os.replace(target, aside)
    assert not target.exists()

    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        with old_engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1").fetchone()
    assert not target.exists()


def test_concurrent_first_writer_creation_prevents_eviction_to_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If an existing engine creates inode A while a lookup refreshes, a later swap to B is refused."""
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    target = paths.get_sqlite_state_path()
    replacement = tmp_path / "replacement.sqlite"
    migrations.run_migrations(replacement)

    first_engine = db.get_cached_sqlite_engine()
    key = (target.expanduser().absolute(), False, True, False, False)
    first_binding = db._cached_bindings[key]
    assert first_binding.identity is None

    # First publish B at target so refresh_identity sees B, while hooking _create_sqlite_engine
    # to simulate first_binding already having established a distinct identity A before swap.
    real_create = db._create_sqlite_engine
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(replacement, target)
    b_inode = _inode(target)

    # Simulate first_binding establishing a different inode A during candidate admission.
    def establish_other_identity_during_admission(orig, *, read_only, binding=None, **kwargs):
        eng = real_create(orig, read_only=read_only, binding=binding, **kwargs)
        with first_binding._state_lock:
            first_binding.identity = (b_inode[0], b_inode[1] + 999999)
        return eng

    monkeypatch.setattr(db, "_create_sqlite_engine", establish_other_identity_during_admission)
    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        db.get_cached_sqlite_engine()
    assert db._cached_bindings[key] is first_binding

    # Also verify a real successful concurrent open_writer establishes identity cleanly and
    # subsequent replacement is refused.
    db.dispose_cached_sqlite_engines()
    monkeypatch.setattr(db, "_create_sqlite_engine", real_create)
    target2 = tmp_path / "real_creator" / "vibe.sqlite"
    replacement2 = tmp_path / "replacement2.sqlite"
    migrations.run_migrations(replacement2)
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: target2)

    eng2 = db.get_cached_sqlite_engine()
    key2 = (target2.expanduser().absolute(), False, True, False, False)
    assert db._cached_bindings[key2].identity is None
    with eng2.connect() as conn:
        conn.exec_driver_sql("SELECT 1").fetchone()
    inode_a = _inode(target2)
    assert db._cached_bindings[key2].identity == inode_a

    os.replace(replacement2, target2)
    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        db.get_cached_sqlite_engine()


def test_prewarmed_missing_readonly_pool_still_runs_preflight_on_first_appearance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prewarming read_only=True before DB exists (like account_signout_worker) must not bypass preflight."""
    from vibe import ui_server

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    target = paths.get_sqlite_state_path()
    assert not target.exists()

    # Simulate startup worker calling get_cached_sqlite_engine(read_only=True) on an empty home.
    ro_missing = db.get_cached_sqlite_engine(read_only=True)
    with pytest.raises(Exception):
        with ro_missing.connect() as conn:
            conn.exec_driver_sql("SELECT 1").fetchone()

    # Publish a head DB with supported epoch and state_meta intact, but missing a required index.
    broken = tmp_path / "broken.sqlite"
    migrations.run_migrations(broken)
    with closing(sqlite3.connect(broken)) as conn:
        conn.execute("DROP INDEX ix_message_deliveries_turn")
        conn.commit()
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(broken, target)

    # Direct connect on the old prewarmed handle (WITHOUT another lookup) must fail closed.
    with pytest.raises(IncompatibleDatabaseRevisionError, match="not present at selection"):
        with ro_missing.connect() as conn:
            conn.exec_driver_sql("SELECT 1").fetchone()

    # Direct read_only lookup must reject the broken schema via preflight_database.
    with pytest.raises(IncompatibleDatabaseRevisionError, match="missing required index"):
        db.get_cached_sqlite_engine(read_only=True)

    # /api/session must NOT read letters from that rejected database.
    resp = ui_server.app.test_client().get("/api/session")
    assert resp.status_code == 200
    assert "letters" not in resp.get_json()


@pytest.mark.parametrize("binding_read", [False, True])
def test_readonly_pool_rebuilds_on_inode_replacement_never_reusing_old_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binding_read: bool
) -> None:
    """Warming a pooled read-only connection to A then replacing with B must never return A's data."""
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    target = paths.get_sqlite_state_path()
    db_a = tmp_path / "db_a.sqlite"
    db_b = tmp_path / "db_b.sqlite"
    migrations.run_migrations(db_a)
    migrations.run_migrations(db_b)
    # Use rollback-journal mode with distinct state_meta flags so an open handle to A stays readable as A.
    for path, val in ((db_a, "false"), (db_b, "true")):
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute(
                "INSERT OR REPLACE INTO state_meta(key, value_json, updated_at) VALUES ('letters.preview', ?, 'now')",
                (val,),
            )
            conn.commit()
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(db_a, target)

    # Warm a physical pooled connection to A (no writer cached yet).
    ro_a = db.get_cached_sqlite_engine(read_only=True, binding_read=binding_read)
    with ro_a.connect() as conn:
        assert conn.exec_driver_sql(
            "SELECT value_json FROM state_meta WHERE key='letters.preview'"
        ).scalar_one() == "false"

    # Replace A with B at the same pathname, and even populate _checked_sqlite_paths for B via a writer.
    os.replace(db_b, target)
    writer_b = db.get_cached_sqlite_engine()
    with writer_b.connect() as conn:
        assert conn.exec_driver_sql(
            "SELECT value_json FROM state_meta WHERE key='letters.preview'"
        ).scalar_one() == "true"

    # Next read-only lookup must drop A's pool and rebuild for B, never handing back A's open handle.
    ro_b = db.get_cached_sqlite_engine(read_only=True, binding_read=binding_read)
    assert ro_b is not ro_a
    with ro_b.connect() as conn:
        assert conn.exec_driver_sql(
            "SELECT value_json FROM state_meta WHERE key='letters.preview'"
        ).scalar_one() == "true"


def test_deferred_readonly_connect_refuses_file_replaced_before_first_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An un-warmed read-only handle selected on A must refuse physical connect if B replaces A."""
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    target = paths.get_sqlite_state_path()
    db_b = tmp_path / "db_b.sqlite"
    migrations.run_migrations(target)
    migrations.run_migrations(db_b)

    ro_a = db.get_cached_sqlite_engine(read_only=True)
    # Replace A with B BEFORE ro_a opens its first physical connection.
    os.replace(db_b, target)
    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        with ro_a.connect() as conn:
            conn.exec_driver_sql("SELECT 1").fetchone()


def test_established_writer_binding_fences_readonly_session_reads_on_redirect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An established writer bound to dir_a must fence read-only /api/session reads if redirected to dir_b."""
    from vibe import ui_server
    from vibe.authorization import AuthorizationContext

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    target_a = dir_a / "vibe.sqlite"
    target_b = dir_b / "vibe.sqlite"
    migrations.run_migrations(target_a)
    migrations.run_migrations(target_b)

    state_link = tmp_path / "state-link"
    state_link.symlink_to(dir_a, target_is_directory=True)
    alias = state_link / "vibe.sqlite"
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: alias)

    # Establish writer binding on dir_a.
    db.get_cached_sqlite_engine()
    # Redirect alias to compatible dir_b.
    state_link.unlink()
    state_link.symlink_to(dir_b, target_is_directory=True)

    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        db.get_cached_sqlite_engine(alias, read_only=True)

    viewer = AuthorizationContext(instance_role="viewer", email="viewer@example.com", is_remote=True)
    assert ui_server._reader_access_digest(viewer) is None
    resp = ui_server.app.test_client().get("/api/session")
    assert resp.status_code == 200
    assert "letters" not in resp.get_json()


def test_identityless_binding_refuses_orphan_recovery_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zero-byte DB with an orphan -wal sidecar at the absent path is still refused."""
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    target = paths.get_sqlite_state_path()

    db.get_cached_sqlite_engine()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.touch()
    Path(f"{target}-wal").write_bytes(b"orphan-wal")

    with pytest.raises(IncompatibleDatabaseRevisionError, match="recovery files present"):
        db.get_cached_sqlite_engine()


def test_twenty_concurrent_requests_around_first_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twenty concurrent callers racing across publication: at most transient in-flight failure, then all succeed."""
    from vibe import ui_server

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    target = paths.get_sqlite_state_path()
    assert not target.exists()

    # Pre-seed an identity-less cached writer binding before publication starts.
    db.get_cached_sqlite_engine()

    # Hold the migration lock so the 20 workers race the real first publication rather
    # than creating an empty file before run_migrations acquires the lock.
    lock_held = threading.Event()
    transient_failures: list[Exception] = []
    unexpected_failures: list[Exception] = []

    def worker(idx: int) -> None:
        assert lock_held.wait(timeout=10)
        if idx % 2 == 0:
            # Read-only /api/session path: 503 while migration lock is held, 200 outside it, never 500.
            resp = ui_server.app.test_client().get("/api/session")
            if resp.status_code not in (200, 503):
                unexpected_failures.append(RuntimeError(f"session status {resp.status_code}"))
            return
        try:
            engine = db.get_cached_sqlite_engine(synchronous_full=(idx % 4 == 1))
            with engine.connect() as conn:
                conn.exec_driver_sql("SELECT 1").fetchone()
        except IncompatibleDatabaseRevisionError as exc:
            # Expected at most once for an in-flight call racing publication.
            transient_failures.append(exc)
        except Exception as exc:
            unexpected_failures.append(exc)

    def publisher() -> None:
        with MigrationFileLock(migration_lock_path_for(target), timeout_seconds=None):
            lock_held.set()
            migrations.run_migrations(target)

    with ThreadPoolExecutor(max_workers=21) as pool:
        futures = [pool.submit(publisher), *(pool.submit(worker, i) for i in range(20))]
        for fut in futures:
            fut.result(timeout=30)

    assert unexpected_failures == []
    # After publication, twenty fresh requests all succeed cleanly.
    for i in range(20):
        eng = db.get_cached_sqlite_engine(synchronous_full=(i % 2 == 1))
        with eng.connect() as conn:
            assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").fetchall()
    assert ui_server.app.test_client().get("/api/session").get_json().get("letters") is True


def test_two_real_processes_service_publishes_while_page_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two real processes: a builder child runs repair_sqlite_state while the page process queries across it."""
    from vibe import ui_server

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    home = tmp_path / "two-proc-home"
    home.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(home))
    monkeypatch.setenv("AVIBE_ALLOW_DEV_STATE_MIGRATION", "1")
    db.dispose_cached_sqlite_engines()
    importer.reset_ensured_sqlite_state()

    target = paths.get_sqlite_state_path()
    assert not target.exists()

    # 1. Before child starts: page asks /api/session (must create no file) AND takes a cached writer engine.
    client = ui_server.app.test_client()
    r0 = client.get("/api/session")
    assert r0.status_code == 200
    assert "letters" not in r0.get_json()
    assert not target.exists()

    pre_engine = db.get_cached_sqlite_engine()
    key = (target.expanduser().absolute(), False, True, False, False)
    assert db._cached_bindings[key].identity is None

    # 2. Real second process runs repair_sqlite_state() (service first start), draining output to files
    #    and bounding the wait with an explicit deadline and guaranteed reap in finally.
    env = {
        **os.environ,
        "AVIBE_HOME": str(home),
        "AVIBE_ALLOW_DEV_STATE_MIGRATION": "1",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
    }
    child_code = (
        "from storage.importer import repair_sqlite_state; "
        "r = repair_sqlite_state(primary_platform='avibe', include_counts=False); "
        "assert r.imported is True, r"
    )
    stdout_path = tmp_path / "child.stdout"
    stderr_path = tmp_path / "child.stderr"
    with stdout_path.open("w", encoding="utf-8") as out_fh, stderr_path.open("w", encoding="utf-8") as err_fh:
        proc = subprocess.Popen(
            [sys.executable, "-c", child_code],
            env=env,
            stdout=out_fh,
            stderr=err_fh,
        )
        try:
            deadline = time.monotonic() + 30.0
            while proc.poll() is None:
                if time.monotonic() >= deadline:
                    raise AssertionError("child repair_sqlite_state timed out after 30s")
                resp = client.get("/api/session")
                assert resp.status_code in (200, 503)
                time.sleep(0.02)
            returncode = proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

    assert returncode == 0, (
        f"child failed: rc={returncode} stdout={stdout_path.read_text(encoding='utf-8')!r} "
        f"stderr={stderr_path.read_text(encoding='utf-8')!r}"
    )
    assert target.exists()

    # 3. After the other process published the DB: the stale engine handle fails once,
    #    and the very next get_cached_sqlite_engine() + /api/session succeed with the published inode.
    with pytest.raises(IncompatibleDatabaseRevisionError, match="changed since selection"):
        with pre_engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1").fetchone()

    live_engine = db.get_cached_sqlite_engine()
    assert db._cached_bindings[key].identity == _inode(target)
    with live_engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").fetchall()
    r_after = client.get("/api/session")
    assert r_after.status_code == 200
    assert r_after.get_json().get("letters") is True
