"""SQLite write-lock, BEGIN IMMEDIATE, and retry guarantees for remote_access_authorization_service.

Protects:
1. ``mark_matching_revision_checked`` acquires zero SQLite write locks on no-op
   calls (0 matching rows, or matching rows already at exact ``checked_at``) while
   preserving exact return-count and clock-rollback reconciliation semantics so
   organization outage grace (``last_checked_at <= now``) heals immediately.
2. Every write transaction in ``storage.remote_access_authorization_service``
   acquires ``BEGIN IMMEDIATE`` before any read (eliminating DEFERRED
   read-to-write ``SQLITE_BUSY_SNAPSHOT`` upgrades and CAS TOCTOU races) and
   retries transient ``SQLITE_BUSY`` contention via ``retry_sqlite_write``.
3. Security invariants survive retry unchanged: ``InstanceBindingChangedError``
   is never retried and is still raised if a competing writer advances binding
   generation before retry; ``revoke_browser_session`` commits its tombstone
   before calling ``finish_pending`` exactly once.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event

from config import paths
from storage import db, device_health_registry, importer, remote_access_authorization_service as svc


@pytest.fixture()
def isolated_auth_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    db.dispose_cached_sqlite_engines()
    importer.ensure_sqlite_state()
    yield paths.get_sqlite_state_path()
    db.dispose_cached_sqlite_engines()


def _force_zero_busy_timeout(engine) -> None:
    """Make any write-lock contention raise SQLITE_BUSY immediately and deterministically."""

    @event.listens_for(engine, "connect")
    def _set_zero(dbapi_connection, _connection_record) -> None:
        dbapi_connection.execute("PRAGMA busy_timeout = 0")

    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA busy_timeout = 0")


def _record_sql_statements(engine) -> list[str]:
    statements: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _on_execute(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(" ".join(statement.strip().split()))

    return statements


def _seed_scoped(
    *,
    subject: str = "user-1",
    instance_id: str = "inst_123",
    revision: int = 41,
    authorization_state: str = "current",
    last_checked_at: int,
    updated_at: int | None = None,
) -> str:
    return svc.upsert_scoped(
        reference=None,
        instance_id=instance_id,
        subject=subject,
        email=f"{subject}@example.com",
        scope_kind="instance",
        scope_ref=instance_id,
        authorization_state=authorization_state,
        claims={"vibe_instance_authorization_revision": revision},
        last_checked_at=last_checked_at,
        updated_at=last_checked_at if updated_at is None else updated_at,
    )


def test_mark_matching_revision_checked_noop_takes_zero_write_locks_under_live_writer(
    isolated_auth_db: Path,
) -> None:
    now = int(time.time())
    _seed_scoped(subject="match", revision=41, authorization_state="current", last_checked_at=now)
    _seed_scoped(subject="stale-rev", revision=40, authorization_state="current", last_checked_at=now - 100)
    _seed_scoped(subject="revoked", revision=41, authorization_state="revoked", last_checked_at=now - 100)

    engine = db.get_cached_sqlite_engine()
    _force_zero_busy_timeout(engine)
    statements = _record_sql_statements(engine)

    holder = sqlite3.connect(isolated_auth_db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        # 1. Zero matching rows (wrong instance / wrong revision) -> 0 write locks.
        assert svc.mark_matching_revision_checked(
            instance_id="inst_other",
            authorization_revision=41,
            checked_at=now + 60,
        ) == 0
        assert svc.mark_matching_revision_checked(
            instance_id="inst_123",
            authorization_revision=999,
            checked_at=now + 60,
        ) == 0

        # 2. Matching current row already at exact checked_at -> returns 1 with 0 write locks.
        assert svc.mark_matching_revision_checked(
            instance_id="inst_123",
            authorization_revision=41,
            checked_at=now,
        ) == 1
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    assert not any(stmt.upper().startswith(("BEGIN IMMEDIATE", "UPDATE", "INSERT", "DELETE")) for stmt in statements)
    row = svc.load_scoped(instance_id="inst_123", subject="match", scope_kind="instance", scope_ref="inst_123")
    assert row is not None
    assert row["last_checked_at"] == now
    assert row["updated_at"] == now


def test_mark_matching_revision_checked_heals_future_timestamp_after_clock_rollback(
    isolated_auth_db: Path,
) -> None:
    """A system clock rollback leaves stored last_checked_at in the future (e.g., 1060 vs now=1000).
    A fresh matching check at 1000 must rewrite last_checked_at/updated_at to 1000 so
    organization outage grace (_authorization_within_grace) returns True again."""
    from vibe import remote_access

    _seed_scoped(
        subject="rolled-back",
        revision=41,
        authorization_state="current",
        last_checked_at=1060,
        updated_at=1060,
    )
    before = svc.load_scoped(
        instance_id="inst_123",
        subject="rolled-back",
        scope_kind="instance",
        scope_ref="inst_123",
    )
    assert before is not None
    assert before["last_checked_at"] == 1060
    assert remote_access._authorization_within_grace(before, now=1000) is False

    assert svc.mark_matching_revision_checked(
        instance_id="inst_123",
        authorization_revision=41,
        checked_at=1000,
    ) == 1

    after = svc.load_scoped(
        instance_id="inst_123",
        subject="rolled-back",
        scope_kind="instance",
        scope_ref="inst_123",
    )
    assert after is not None
    assert after["last_checked_at"] == 1000
    assert after["updated_at"] == 1000
    assert remote_access._authorization_within_grace(after, now=1000) is True

    # Once reconciled to 1000, repeated checks at 1000 take 0 write locks under live contention.
    engine = db.get_cached_sqlite_engine()
    _force_zero_busy_timeout(engine)
    statements = _record_sql_statements(engine)
    holder = sqlite3.connect(isolated_auth_db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        assert svc.mark_matching_revision_checked(
            instance_id="inst_123",
            authorization_revision=41,
            checked_at=1000,
        ) == 1
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert not any(stmt.upper().startswith(("BEGIN IMMEDIATE", "UPDATE", "INSERT", "DELETE")) for stmt in statements)


def test_mark_matching_revision_checked_retries_under_contention_and_uses_begin_immediate(
    isolated_auth_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = int(time.time())
    _seed_scoped(subject="match", revision=41, authorization_state="current", last_checked_at=now)

    engine = db.get_cached_sqlite_engine()
    _force_zero_busy_timeout(engine)
    statements = _record_sql_statements(engine)

    holder = sqlite3.connect(isolated_auth_db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    pauses: list[float] = []

    def _release_on_first_retry(delay: float) -> None:
        pauses.append(delay)
        if holder.in_transaction:
            holder.execute("ROLLBACK")

    monkeypatch.setattr(db.time, "sleep", _release_on_first_retry)
    try:
        updated = svc.mark_matching_revision_checked(
            instance_id="inst_123",
            authorization_revision=41,
            checked_at=now + 60,
        )
    finally:
        if holder.in_transaction:
            holder.execute("ROLLBACK")
        holder.close()

    assert updated == 1
    assert pauses == [db.SQLITE_WRITE_RETRY_DELAYS[0]]

    # Write transaction must start with BEGIN IMMEDIATE before its locked SELECT and UPDATE.
    begin_indices = [idx for idx, stmt in enumerate(statements) if stmt == "BEGIN IMMEDIATE"]
    update_indices = [idx for idx, stmt in enumerate(statements) if stmt.startswith("UPDATE remote_access_authorizations")]
    assert len(begin_indices) == 2  # failed contended attempt + successful retry
    assert len(update_indices) == 1
    assert begin_indices[-1] < update_indices[0]
    locked_selects = [
        idx
        for idx, stmt in enumerate(statements)
        if begin_indices[-1] < idx < update_indices[0] and stmt.startswith("SELECT ")
    ]
    assert len(locked_selects) == 1

    row = svc.load_scoped(instance_id="inst_123", subject="match", scope_kind="instance", scope_ref="inst_123")
    assert row is not None
    assert row["last_checked_at"] == now + 60
    assert row["updated_at"] == now + 60


def test_mark_matching_revision_checked_rechecks_under_lock_and_reconciles_divergent_rows(
    isolated_auth_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = int(time.time())
    _seed_scoped(subject="becomes-stale", revision=41, authorization_state="current", last_checked_at=now)

    engine = db.get_cached_sqlite_engine()
    _force_zero_busy_timeout(engine)

    holder = sqlite3.connect(isolated_auth_db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")

    def _invalidate_and_commit_on_retry(_delay: float) -> None:
        if holder.in_transaction:
            holder.execute(
                "UPDATE remote_access_authorizations SET authorization_state = 'stale' "
                "WHERE instance_id = 'inst_123' AND subject = 'becomes-stale'"
            )
            holder.execute("COMMIT")

    monkeypatch.setattr(db.time, "sleep", _invalidate_and_commit_on_retry)
    try:
        # Read-only pre-check saw the current row, but the concurrent commit invalidated it
        # before our BEGIN IMMEDIATE retry acquired the lock -> zero TOCTOU overwrite.
        assert svc.mark_matching_revision_checked(
            instance_id="inst_123",
            authorization_revision=41,
            checked_at=now + 60,
        ) == 0
    finally:
        if holder.in_transaction:
            holder.execute("ROLLBACK")
        holder.close()

    stale_row = svc.load_scoped(
        instance_id="inst_123",
        subject="becomes-stale",
        scope_kind="instance",
        scope_ref="inst_123",
    )
    assert stale_row is not None
    assert stale_row["authorization_state"] == "stale"
    assert stale_row["last_checked_at"] == now

    # Mixed rows: one already at checked_at, one ahead (clock rollback), one behind ->
    # reconciles both divergent rows to checked_at, leaves the exact row unchanged,
    # and returns total matching current count.
    _seed_scoped(subject="exact", revision=42, authorization_state="current", last_checked_at=now + 50, updated_at=now + 50)
    _seed_scoped(subject="ahead", revision=42, authorization_state="current", last_checked_at=now + 100, updated_at=now + 100)
    _seed_scoped(subject="behind", revision=42, authorization_state="current", last_checked_at=now, updated_at=now + 80)

    assert svc.mark_matching_revision_checked(
        instance_id="inst_123",
        authorization_revision=42,
        checked_at=now + 50,
    ) == 3

    exact = svc.load_scoped(instance_id="inst_123", subject="exact", scope_kind="instance", scope_ref="inst_123")
    ahead = svc.load_scoped(instance_id="inst_123", subject="ahead", scope_kind="instance", scope_ref="inst_123")
    behind = svc.load_scoped(instance_id="inst_123", subject="behind", scope_kind="instance", scope_ref="inst_123")
    assert exact is not None and exact["last_checked_at"] == now + 50 and exact["updated_at"] == now + 50
    assert ahead is not None and ahead["last_checked_at"] == now + 50 and ahead["updated_at"] == now + 50
    assert behind is not None and behind["last_checked_at"] == now + 50 and behind["updated_at"] == now + 50


def test_upsert_scoped_retries_contention_uses_begin_immediate_and_preserves_cas(
    isolated_auth_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = int(time.time())
    started = svc.begin_instance_binding_transition(instance_id="inst_123", instance_kind="organization")
    assert svc.complete_instance_binding_transition(
        instance_id="inst_123",
        instance_kind="organization",
        generation=started["generation"],
    )
    live_gen = svc.current_instance_binding_generation()
    assert live_gen >= 2

    engine = db.get_cached_sqlite_engine()
    _force_zero_busy_timeout(engine)
    statements = _record_sql_statements(engine)

    # 1. Transient writer contention retries cleanly and leads with BEGIN IMMEDIATE.
    holder = sqlite3.connect(isolated_auth_db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    pauses: list[float] = []

    def _release_on_retry(delay: float) -> None:
        pauses.append(delay)
        if holder.in_transaction:
            holder.execute("ROLLBACK")

    monkeypatch.setattr(db.time, "sleep", _release_on_retry)
    try:
        ref = svc.upsert_scoped(
            reference="ref-contended",
            instance_id="inst_123",
            subject="user-cas",
            email="user-cas@example.com",
            scope_kind="instance",
            scope_ref="inst_123",
            authorization_state="current",
            claims={"vibe_instance_authorization_revision": 41},
            last_checked_at=now,
            updated_at=now,
            expected_binding_generation=live_gen,
        )
    finally:
        if holder.in_transaction:
            holder.execute("ROLLBACK")
        holder.close()

    assert ref == "ref-contended"
    assert pauses == [db.SQLITE_WRITE_RETRY_DELAYS[0]]
    assert statements[0] == "BEGIN IMMEDIATE"
    assert statements.count("BEGIN IMMEDIATE") == 2

    # 2. InstanceBindingChangedError must NOT be retried.
    pauses.clear()
    with pytest.raises(svc.InstanceBindingChangedError):
        svc.upsert_scoped(
            reference=None,
            instance_id="inst_123",
            subject="user-stale",
            email="user-stale@example.com",
            scope_kind="instance",
            scope_ref="inst_123",
            authorization_state="current",
            claims={"vibe_instance_authorization_revision": 41},
            last_checked_at=now,
            updated_at=now,
            expected_binding_generation=live_gen - 1,
        )
    assert pauses == []

    # 3. If a competing writer advances binding generation while we wait to retry,
    # the retried attempt re-checks live generation under BEGIN IMMEDIATE and rejects it.
    holder2 = sqlite3.connect(isolated_auth_db, isolation_level=None)
    holder2.execute("BEGIN IMMEDIATE")
    pauses.clear()

    def _advance_binding_and_commit(delay: float) -> None:
        pauses.append(delay)
        if holder2.in_transaction:
            payload, updated_at = svc._binding_payload(
                state=svc.INSTANCE_BINDING_STATE_READY,
                instance_id="inst_123",
                instance_kind="personal",
                generation=live_gen + 1,
            )
            import json

            holder2.execute(
                "UPDATE state_meta SET value_json = ?, updated_at = ? WHERE key = ?",
                (json.dumps(payload, separators=(",", ":"), sort_keys=True), updated_at, svc.INSTANCE_BINDING_STATE_META_KEY),
            )
            holder2.execute("COMMIT")

    monkeypatch.setattr(db.time, "sleep", _advance_binding_and_commit)
    try:
        with pytest.raises(svc.InstanceBindingChangedError):
            svc.upsert_scoped(
                reference=None,
                instance_id="inst_123",
                subject="user-raced",
                email="user-raced@example.com",
                scope_kind="instance",
                scope_ref="inst_123",
                authorization_state="current",
                claims={"vibe_instance_authorization_revision": 41},
                last_checked_at=now,
                updated_at=now,
                expected_binding_generation=live_gen,
            )
    finally:
        if holder2.in_transaction:
            holder2.execute("ROLLBACK")
        holder2.close()

    assert pauses == [db.SQLITE_WRITE_RETRY_DELAYS[0]]
    assert svc.load_scoped(instance_id="inst_123", subject="user-raced", scope_kind="instance", scope_ref="inst_123") is None


def test_revoke_browser_session_retries_commit_then_runs_finish_pending_once(
    isolated_auth_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from storage import device_registry

    now = int(time.time())
    engine = db.get_cached_sqlite_engine()
    binding, subject = "binding-contended", "user-contended"
    device_registry.record_session(
        binding,
        {
            "browser_session_id": "sid-contended",
            "sub": subject,
            "email": "contended@example.com",
            "auth_time": now,
            "exp": now + 3600,
        },
        "owner",
        {"kind": "browser"},
        expires_at=now + 7200,
        now=now,
        fresh=True,
    )
    assert svc.browser_session_is_revoked(
        "sid-contended", now=now, binding=binding, subject=subject, auth_time=now, road=None
    ) is False
    _force_zero_busy_timeout(engine)

    finish_calls: list[tuple[Any, Any, bool]] = []

    def _spy_finish_pending(call_engine, pending):
        # Tombstone MUST already be committed and visible to readers before finish_pending runs.
        already_revoked = svc.browser_session_is_revoked(
            "sid-contended", now=now, binding=binding, subject=subject, auth_time=now, road=None
        )
        finish_calls.append((call_engine, list(pending), already_revoked))
        return False

    monkeypatch.setattr(device_health_registry, "finish_pending", _spy_finish_pending)

    holder = sqlite3.connect(isolated_auth_db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    pauses: list[float] = []

    def _release_on_retry(delay: float) -> None:
        pauses.append(delay)
        if holder.in_transaction:
            holder.execute("ROLLBACK")

    monkeypatch.setattr(db.time, "sleep", _release_on_retry)
    try:
        deferred = svc.revoke_browser_session(
            "sid-contended", expires_at=now + 3600, now=now, binding=binding, subject=subject
        )
    finally:
        if holder.in_transaction:
            holder.execute("ROLLBACK")
        holder.close()

    assert deferred is False
    assert pauses == [db.SQLITE_WRITE_RETRY_DELAYS[0]]
    assert len(finish_calls) == 1
    assert finish_calls[0][2] is True
    assert svc.browser_session_is_revoked(
        "sid-contended", now=now, binding=binding, subject=subject, auth_time=now, road=None
    ) is True


def test_revoke_browser_session_rechecks_deadline_after_lock_across_subsecond_boundary(
    isolated_auth_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import select
    from storage import device_registry
    from storage.models import state_meta

    base = int(time.time())
    clock = {"now": base + 0.9}
    monkeypatch.setattr(svc.time, "time", lambda: clock["now"])
    engine = db.get_cached_sqlite_engine()
    binding, subject, sid = "binding-subsecond", "user-subsecond", "sid-subsecond"
    device_registry.record_session(
        binding,
        {
            "browser_session_id": sid,
            "sub": subject,
            "email": "subsecond@example.com",
            "auth_time": base,
            "exp": base + 1,
        },
        "owner",
        {"kind": "browser"},
        expires_at=base + 3600,
        now=base,
        fresh=True,
    )
    _force_zero_busy_timeout(engine)

    holder = sqlite3.connect(isolated_auth_db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")

    def _cross_boundary_and_release(_delay: float) -> None:
        clock["now"] = base + 1.1
        if holder.in_transaction:
            holder.execute("ROLLBACK")

    monkeypatch.setattr(db.time, "sleep", _cross_boundary_and_release)
    published: list[str] = []
    try:
        deferred = svc.revoke_browser_session(
            sid,
            expires_at=base + 3600,
            now=base,
            binding=binding,
            subject=subject,
            on_revoked=lambda: published.append(sid),
        )
    finally:
        if holder.in_transaction:
            holder.execute("ROLLBACK")
        holder.close()

    assert deferred is False
    assert published == []
    with engine.connect() as conn:
        assert conn.scalar(
            select(state_meta.c.key).where(state_meta.c.key == svc.REVOKED_BROWSER_SESSION_KEY_PREFIX + sid)
        ) is None


def test_all_other_authorization_writers_use_begin_immediate_and_retry_busy(
    isolated_auth_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = int(time.time())
    engine = db.get_cached_sqlite_engine()
    _force_zero_busy_timeout(engine)
    statements = _record_sql_statements(engine)

    def _run_under_transient_lock(fn):
        statements.clear()
        holder = sqlite3.connect(isolated_auth_db, isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        pauses: list[float] = []

        def _release(delay: float) -> None:
            pauses.append(delay)
            if holder.in_transaction:
                holder.execute("ROLLBACK")

        monkeypatch.setattr(db.time, "sleep", _release)
        try:
            result = fn()
        finally:
            if holder.in_transaction:
                holder.execute("ROLLBACK")
            holder.close()
        assert pauses == [db.SQLITE_WRITE_RETRY_DELAYS[0]]
        assert statements[0] == "BEGIN IMMEDIATE"
        assert statements.count("BEGIN IMMEDIATE") >= 2
        return result

    _run_under_transient_lock(
        lambda: svc.store(
            reference="legacy-ref-1",
            instance_id="inst_123",
            subject="user-1",
            claims={"role": "owner"},
            expires_at=now + 600,
            created_at=now,
        )
    )
    assert svc.load(reference="legacy-ref-1", instance_id="inst_123", subject="user-1", now=now) == {"role": "owner"}

    started = _run_under_transient_lock(
        lambda: svc.begin_instance_binding_transition(instance_id="inst_123", instance_kind="organization")
    )
    assert started["state"] == svc.INSTANCE_BINDING_STATE_RECONCILING

    invalidated = _run_under_transient_lock(
        lambda: svc.invalidate_instance_binding_authorizations(instance_id="inst_123")
    )
    assert invalidated == 1

    completed = _run_under_transient_lock(
        lambda: svc.complete_instance_binding_transition(
            instance_id="inst_123",
            instance_kind="organization",
            generation=started["generation"],
        )
    )
    assert completed is True

    # reconcile_instance_binding: transition to pending_kind (instance_kind=None) and back to personal.
    pending_result = _run_under_transient_lock(
        lambda: svc.reconcile_instance_binding(
            instance_id="inst_pending",
            instance_kind=None,
            hold_config_lock=False,
        )
    )
    assert pending_result["ok"] is True and pending_result["pending"] is True

    ready_result = _run_under_transient_lock(
        lambda: svc.reconcile_instance_binding(
            instance_id="inst_123",
            instance_kind="personal",
            hold_config_lock=False,
        )
    )
    assert ready_result["ok"] is True and ready_result["ready"] is True

    deleted = _run_under_transient_lock(lambda: svc.delete_for_instance("inst_123"))
    assert deleted == 1

    # _bootstrap_deferred_migration retries cleanly under contention and leads with BEGIN IMMEDIATE.
    from storage import resource_access_service

    monkeypatch.setattr(
        resource_access_service,
        "migrate_legacy_deferred_resource_contexts",
        lambda _conn: {resource_access_service.RESOURCE_BINDING_STATUS_KEY: resource_access_service.RESOURCE_BINDING_STATE_SEALED},
    )
    _run_under_transient_lock(svc._bootstrap_deferred_migration)
