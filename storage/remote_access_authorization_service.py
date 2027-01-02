"""Durable current authorization plus legacy short-lived claims references."""

from __future__ import annotations

import json
import secrets
import time
from contextlib import contextmanager, nullcontext
from typing import Any, Callable, Iterator, Mapping

from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import OperationalError

from storage import loop_writers
from storage.db import get_cached_sqlite_engine, retry_sqlite_write
from storage.models import remote_access_authorizations, state_meta

INSTANCE_BINDING_STATE_META_KEY = "remote_access.instance_binding.v1"
INSTANCE_BINDING_STATE_RECONCILING = "reconciling"
INSTANCE_BINDING_STATE_READY = "ready"
# A durable, USABLE legacy state: the pairing reconciled successfully but the
# control plane never reported a recognized kind. No kind-specific bypass is
# available, and a later authoritative backfill completes it via a normal
# transition.
INSTANCE_BINDING_STATE_PENDING_KIND = "pending_kind"
INSTANCE_BINDING_STATE_INVALID = "invalid"
INSTANCE_BINDING_GENERATION_KEY = "vibe_instance_binding_generation"
INSTANCE_BINDING_LOCK_FILENAME = "remote-access-instance-binding.lock"
# One state_meta row per signed-out browser session, keyed by its id. The value
# is the Unix time after which no cookie of that session can still be valid, so
# the row can be dropped.
REVOKED_BROWSER_SESSION_KEY_PREFIX = "remote_access.revoked_browser_session.v1:"


@contextmanager
def _begin_immediate_transaction(engine) -> Iterator[Any]:
    """Open one SQLite write transaction with BEGIN IMMEDIATE before any read."""

    with engine.begin() as conn:
        loop_writers.mark_write_attempt(conn)
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        yield conn


def store(
    *,
    reference: str,
    instance_id: str,
    subject: str,
    claims: Mapping[str, Any],
    expires_at: int,
    created_at: int,
) -> None:
    from storage.importer import ensure_sqlite_state

    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    claims_json = json.dumps(dict(claims), separators=(",", ":"), sort_keys=True)

    def _write() -> None:
        with _begin_immediate_transaction(engine) as conn:
            conn.execute(
                remote_access_authorizations.delete().where(
                    remote_access_authorizations.c.expires_at <= created_at
                )
            )
            conn.execute(
                remote_access_authorizations.insert().values(
                    id=reference,
                    instance_id=instance_id,
                    subject=subject,
                    claims_json=claims_json,
                    expires_at=expires_at,
                    created_at=created_at,
                )
            )

    retry_sqlite_write(_write)


def _decode_claims(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, str):
        return None
    try:
        claims = json.loads(value)
    except (TypeError, ValueError):
        return None
    return claims if isinstance(claims, dict) else None


def _record_from_row(row: Any) -> dict[str, Any] | None:
    claims = _decode_claims(row.claims_json)
    if claims is None:
        return None
    return {
        "id": row.id,
        "instance_id": row.instance_id,
        "subject": row.subject,
        "email": row.email,
        "scope_kind": row.scope_kind,
        "scope_ref": row.scope_ref,
        "authorization_state": row.authorization_state,
        "claims": claims,
        "expires_at": row.expires_at,
        "created_at": row.created_at,
        "last_checked_at": row.last_checked_at,
        "updated_at": row.updated_at,
    }


def load_reference_record(
    *,
    reference: str,
    instance_id: str,
    subject: str,
    now: int,
    connection=None,
) -> dict[str, Any] | None:
    with (nullcontext(connection) if connection is not None else get_cached_sqlite_engine().connect()) as conn:
        row = conn.execute(
            select(remote_access_authorizations)
            .where(remote_access_authorizations.c.id == reference)
            .where(remote_access_authorizations.c.instance_id == instance_id)
            .where(remote_access_authorizations.c.subject == subject)
            .where(
                or_(
                    remote_access_authorizations.c.scope_kind.is_not(None),
                    remote_access_authorizations.c.expires_at > now,
                )
            )
        ).one_or_none()
    return _record_from_row(row) if row is not None else None


def load(
    *,
    reference: str,
    instance_id: str,
    subject: str,
    now: int,
) -> dict[str, Any] | None:
    record = load_reference_record(
        reference=reference,
        instance_id=instance_id,
        subject=subject,
        now=now,
    )
    return record["claims"] if record is not None else None


def load_scoped(
    *,
    instance_id: str,
    subject: str,
    scope_kind: str,
    scope_ref: str,
) -> dict[str, Any] | None:
    engine = get_cached_sqlite_engine()
    with engine.connect() as conn:
        return load_scoped_in_transaction(conn, instance_id=instance_id, subject=subject,
                                          scope_kind=scope_kind, scope_ref=scope_ref)


def load_scoped_in_transaction(conn, *, instance_id: str, subject: str, scope_kind: str, scope_ref: str):
    row = conn.execute(
        select(remote_access_authorizations)
        .where(remote_access_authorizations.c.instance_id == instance_id)
        .where(remote_access_authorizations.c.subject == subject)
        .where(remote_access_authorizations.c.scope_kind == scope_kind)
        .where(remote_access_authorizations.c.scope_ref == scope_ref)
    ).one_or_none()
    return _record_from_row(row) if row is not None else None


class InstanceBindingChangedError(RuntimeError):
    """A durable binding generation advanced while this authorization write was in flight."""


def upsert_scoped(
    *,
    reference: str | None,
    instance_id: str,
    subject: str,
    email: str,
    scope_kind: str,
    scope_ref: str,
    authorization_state: str,
    claims: Mapping[str, Any],
    last_checked_at: int,
    updated_at: int,
    expected_binding_generation: int | None = None,
) -> str:
    """Store one current Instance or Show Page context without expiring it.

    When ``expected_binding_generation`` is provided, the compare and the write
    run atomically under the cross-process binding lock (C2): a generation
    that advanced, or a binding still reconciling, refuses the write.
    """

    from storage.importer import ensure_sqlite_state

    ensure_sqlite_state()
    initial_reference = reference or secrets.token_urlsafe(24)
    claims_json = json.dumps(dict(claims), separators=(",", ":"), sort_keys=True)
    engine = get_cached_sqlite_engine()

    def _write() -> str:
        candidate_reference = initial_reference
        values = {
            "id": candidate_reference,
            "instance_id": instance_id,
            "subject": subject,
            "email": email,
            "scope_kind": scope_kind,
            "scope_ref": scope_ref,
            "authorization_state": authorization_state,
            "claims_json": claims_json,
            "expires_at": None,
            "created_at": updated_at,
            "last_checked_at": last_checked_at,
            "updated_at": updated_at,
        }
        # Compare and write share one SQLite writer transaction: that is the
        # cross-process CAS for authorization rows (C2). Generation is monotonic
        # so a peer completing a transition after we captured expected_generation
        # is still refused here.
        with _begin_immediate_transaction(engine) as conn:
            if expected_binding_generation is not None:
                live = _load_binding_state_from_connection(conn)
                live_generation = int((live or {}).get("generation") or 0)
                live_state = (live or {}).get("state")
                if live_generation > int(expected_binding_generation) or (
                    live_state == INSTANCE_BINDING_STATE_RECONCILING
                ):
                    raise InstanceBindingChangedError("instance_binding_changed")
            existing_scope_reference = conn.execute(
                select(remote_access_authorizations.c.id)
                .where(remote_access_authorizations.c.instance_id == instance_id)
                .where(remote_access_authorizations.c.subject == subject)
                .where(remote_access_authorizations.c.scope_kind == scope_kind)
                .where(remote_access_authorizations.c.scope_ref == scope_ref)
            ).scalar_one_or_none()
            if existing_scope_reference is not None:
                conn.execute(
                    update(remote_access_authorizations)
                    .where(remote_access_authorizations.c.id == existing_scope_reference)
                    .values(
                        email=email,
                        authorization_state=authorization_state,
                        claims_json=claims_json,
                        expires_at=None,
                        last_checked_at=last_checked_at,
                        updated_at=updated_at,
                    )
                )
                return str(existing_scope_reference)

            # A released cookie may still point at a random-reference row. Promote
            # that exact row on its first successful refresh so the cookie remains
            # valid and the new durable scope does not collide with its primary key.
            legacy_reference = conn.execute(
                select(
                    remote_access_authorizations.c.instance_id,
                    remote_access_authorizations.c.subject,
                    remote_access_authorizations.c.scope_kind,
                ).where(remote_access_authorizations.c.id == candidate_reference)
            ).one_or_none()
            if (
                legacy_reference is not None
                and legacy_reference.instance_id == instance_id
                and legacy_reference.subject == subject
                and legacy_reference.scope_kind is None
            ):
                conn.execute(
                    update(remote_access_authorizations)
                    .where(remote_access_authorizations.c.id == candidate_reference)
                    .values(**{key: value for key, value in values.items() if key != "id"})
                )
                return candidate_reference
            if legacy_reference is not None:
                candidate_reference = secrets.token_urlsafe(24)
                values["id"] = candidate_reference

            statement = sqlite_insert(remote_access_authorizations).values(**values)
            statement = statement.on_conflict_do_update(
                index_elements=[
                    remote_access_authorizations.c.instance_id,
                    remote_access_authorizations.c.subject,
                    remote_access_authorizations.c.scope_kind,
                    remote_access_authorizations.c.scope_ref,
                ],
                index_where=and_(
                    remote_access_authorizations.c.scope_kind.is_not(None),
                    remote_access_authorizations.c.scope_ref.is_not(None),
                ),
                set_={
                    "email": email,
                    "authorization_state": authorization_state,
                    "claims_json": claims_json,
                    "expires_at": None,
                    "last_checked_at": last_checked_at,
                    "updated_at": updated_at,
                },
            )
            conn.execute(statement)
            stored_reference = conn.execute(
                select(remote_access_authorizations.c.id)
                .where(remote_access_authorizations.c.instance_id == instance_id)
                .where(remote_access_authorizations.c.subject == subject)
                .where(remote_access_authorizations.c.scope_kind == scope_kind)
                .where(remote_access_authorizations.c.scope_ref == scope_ref)
            ).scalar_one()
        return str(stored_reference)

    return retry_sqlite_write(_write)


def _needs_checked_at_update(value: Any, checked_at: int) -> bool:
    return not isinstance(value, int) or isinstance(value, bool) or value != checked_at


def _matching_revision_rows(
    conn,
    *,
    instance_id: str,
    authorization_revision: int,
    checked_at: int,
) -> tuple[list[str], list[str]]:
    rows = conn.execute(
        select(
            remote_access_authorizations.c.id,
            remote_access_authorizations.c.claims_json,
            remote_access_authorizations.c.last_checked_at,
            remote_access_authorizations.c.updated_at,
        )
        .where(remote_access_authorizations.c.instance_id == instance_id)
        .where(remote_access_authorizations.c.scope_kind.is_not(None))
        .where(remote_access_authorizations.c.authorization_state == "current")
    ).all()
    matching_ids: list[str] = []
    update_ids: list[str] = []
    for row in rows:
        claims = _decode_claims(row.claims_json)
        revision = claims.get("vibe_instance_authorization_revision") if claims else None
        if isinstance(revision, int) and not isinstance(revision, bool) and revision == authorization_revision:
            matching_ids.append(row.id)
            if _needs_checked_at_update(row.last_checked_at, checked_at) or _needs_checked_at_update(
                row.updated_at, checked_at
            ):
                update_ids.append(row.id)
    return matching_ids, update_ids


def mark_matching_revision_checked(
    *,
    instance_id: str,
    authorization_revision: int,
    checked_at: int,
) -> int:
    """Extend outage grace only for contexts matching a fresh device watermark."""

    engine = get_cached_sqlite_engine()
    with engine.connect() as conn:
        matching_ids, update_ids = _matching_revision_rows(
            conn,
            instance_id=instance_id,
            authorization_revision=authorization_revision,
            checked_at=checked_at,
        )
    if not matching_ids:
        return 0
    if not update_ids:
        return len(matching_ids)

    def _write() -> int:
        with _begin_immediate_transaction(engine) as conn:
            locked_matching_ids, locked_update_ids = _matching_revision_rows(
                conn,
                instance_id=instance_id,
                authorization_revision=authorization_revision,
                checked_at=checked_at,
            )
            if not locked_matching_ids:
                return 0
            if not locked_update_ids:
                return len(locked_matching_ids)
            conn.execute(
                update(remote_access_authorizations)
                .where(remote_access_authorizations.c.id.in_(locked_update_ids))
                .values(
                    last_checked_at=checked_at,
                    updated_at=checked_at,
                )
            )
            return len(locked_matching_ids)

    return retry_sqlite_write(_write)


def revoke_browser_session(
    session_id: str,
    *,
    expires_at: int,
    now: int,
    logout: bool = False,
    account: bool = False,
    proof_generation: str | None = None,
    proof: tuple[str, str] | None = None,
    binding: str | None = None,
    subject: str | None = None,
    on_revoked: Callable[[], None] | None = None,
    road: str | None = None,
) -> bool:
    """Commit the session tombstone first; return whether scoped Health cleanup is deferred.

    ``road``: the transport key by which whoever signs out came, None by any other way. A session that does not count
    there for its road alone (``device_guard.on_another_road``) ends nothing: its device keeps it."""
    from storage import device_guard, device_registry, device_health_registry

    _ensure_sqlite_state()
    engine = get_cached_sqlite_engine()

    def _write():
        with _begin_immediate_transaction(engine) as conn:
            locked_now = max(now, int(time.time()))
            if device_guard.on_another_road(conn, session_id, road):
                return [], False
            pending, revoked = device_registry._revoke_sid_live(
                conn,
                session_id,
                expires_at,
                locked_now,
                logout=logout,
                account=account,
                proof_generation=proof_generation,
                proof=proof,
                binding=binding,
                subject=subject,
            )
            device_registry.prune(conn, locked_now)
            return pending, revoked

    pending, revoked = retry_sqlite_write(_write)
    if revoked and on_revoked is not None:
        on_revoked()
    return bool(device_health_registry.finish_pending(engine, pending))


def browser_session_is_revoked(
    session_id: str,
    *,
    now: int,
    binding: str,
    subject: str,
    auth_time: int,
    road: str | None,
) -> bool:
    with get_cached_sqlite_engine().connect() as conn:
        return _session_revoked(conn, session_id, now, binding, subject, auth_time, strict=False, road=road)


def _session_revoked(conn, session_id, now, binding, subject, auth_time, *, strict, road):
    """Whether this session is over. Only one in this instance's own register ever began.

    ``road``: the transport key by which whoever shows the session came, None by any other way (``device_guard.holds``)."""
    from storage.device_guard import holds
    from storage.device_registry import fenced, registered

    if not registered(conn, binding, subject, session_id, now) or not holds(conn, session_id, road):
        return True
    raw = conn.scalar(select(state_meta.c.value_json).where(
        state_meta.c.key == REVOKED_BROWSER_SESSION_KEY_PREFIX + session_id
    ))
    if fenced(conn, binding, subject, session_id, auth_time, now):
        return True
    if raw is None:
        return False
    try:
        expires_at = json.loads(raw)
        if type(expires_at) is not int:
            raise ValueError("invalid session revocation")
    except (TypeError, ValueError):
        if strict:
            raise
        return True
    return expires_at > now


def live_authority_rows(conn, identity: Mapping[str, Any], now: int):
    """The canonical session, binding and claims inputs in the caller's read snapshot."""
    instance, subject = identity['instance_id'], identity['sub']
    revoked = _session_revoked(conn, identity['browser_session_id'], now, identity['_device_binding'],
                               subject, identity['auth_time'], strict=True, road=identity.get('_road'))
    binding = _load_binding_state_from_connection(conn)
    if binding and binding['state'] == INSTANCE_BINDING_STATE_INVALID:
        raise ValueError('invalid instance binding')
    reference = identity.get('authorization_ref')
    record = None
    if reference:
        record = load_reference_record(reference=reference, instance_id=instance, subject=subject,
                                       now=now, connection=conn)
    else:
        record = load_scoped_in_transaction(conn, instance_id=instance, subject=subject,
                                            scope_kind='instance', scope_ref=instance)
    return revoked, binding, record


def delete_for_instance(instance_id: str) -> int:
    engine = get_cached_sqlite_engine()

    def _write() -> int:
        with _begin_immediate_transaction(engine) as conn:
            result = conn.execute(
                remote_access_authorizations.delete().where(
                    remote_access_authorizations.c.instance_id == instance_id
                )
            )
            return int(result.rowcount or 0)

    return retry_sqlite_write(_write)


def _decode_binding_state(value: Any) -> dict[str, Any] | None:
    """Decode one state row, rejecting malformed values instead of guessing."""

    if not isinstance(value, str):
        return None
    try:
        payload = json.loads(value)
        if not isinstance(payload, dict):
            return None
        state = payload.get("state")
        if state not in {
            INSTANCE_BINDING_STATE_RECONCILING,
            INSTANCE_BINDING_STATE_READY,
            INSTANCE_BINDING_STATE_PENDING_KIND,
        }:
            return None
        instance_id = payload.get("instance_id")
        if not isinstance(instance_id, str) or not instance_id.strip():
            return None
        instance_kind = payload.get("instance_kind")
        if instance_kind not in {None, "personal", "organization"}:
            return None
        if state == INSTANCE_BINDING_STATE_READY and instance_kind is None:
            return None
        generation = int(payload.get("generation"))
        raw_schema_version = payload.get("schema_version")
        if raw_schema_version is None:
            schema_version = 1
        else:
            schema_version = int(raw_schema_version)
            if schema_version != 1:
                return None
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if generation <= 0:
        return None
    return {
        "schema_version": schema_version,
        "state": state,
        "instance_id": instance_id.strip(),
        "instance_kind": instance_kind,
        "generation": generation,
        "updated_at": payload.get("updated_at"),
    }


def _load_binding_state_from_connection(conn) -> dict[str, Any] | None:
    raw = conn.execute(
        select(state_meta.c.value_json).where(
            state_meta.c.key == INSTANCE_BINDING_STATE_META_KEY
        )
    ).scalar_one_or_none()
    if raw is None:
        return None
    decoded = _decode_binding_state(raw)
    if decoded is not None:
        return decoded
    # Keep corruption distinguishable from a never-initialized install. Any
    # caller that sees this value must fail closed until a transition repairs it.
    return {
        "schema_version": 0,
        "state": INSTANCE_BINDING_STATE_INVALID,
        "instance_id": None,
        "instance_kind": None,
        "generation": 0,
        "updated_at": None,
    }


def _ensure_sqlite_state() -> None:
    from storage.importer import ensure_sqlite_state

    ensure_sqlite_state()


def _binding_file_lock():
    from config import paths
    from storage.lock import MigrationFileLock

    return MigrationFileLock(paths.get_state_dir() / INSTANCE_BINDING_LOCK_FILENAME)


@contextmanager
def instance_binding_lock() -> Iterator[None]:
    """Serialize binding transitions across controller and UI processes."""

    _ensure_sqlite_state()
    with _binding_file_lock():
        yield


def load_instance_binding_state(*, ensure: bool = True) -> dict[str, Any] | None:
    """Read the durable binding epoch shared by UI and controller processes."""

    if ensure:
        _ensure_sqlite_state()
        engine = get_cached_sqlite_engine()
    else:
        from config import paths

        db_path = paths.get_sqlite_state_path()
        try:
            db_path.stat()
        except FileNotFoundError:
            # Admission may inspect a fresh install before shared initialization.
            # Its legacy no-row result must not create a database just to read it.
            return None
        # Also used by service hot paths: retain pooled checkout rather than
        # rebuilding the engine on each authority check.
        engine = get_cached_sqlite_engine(db_path, read_only=True, binding_read=True)
    try:
        with engine.connect() as conn:
            return _load_binding_state_from_connection(conn)
    except OperationalError as exc:
        # A pre-migration process may not have created state_meta yet. Treat
        # that as a legacy no-row install; callers that need a durable write
        # use the default ``ensure=True`` path and will still fail closed on a
        # real storage error.
        if not ensure and "no such table" in str(exc).lower():
            return None
        raise


def _validate_transition_identity(
    *,
    instance_id: str,
    instance_kind: str | None,
) -> tuple[str, str | None]:
    if not isinstance(instance_id, str) or not instance_id.strip():
        raise ValueError("instance_id_required")
    if instance_kind not in {None, "personal", "organization"}:
        raise ValueError("instance_kind_required")
    return instance_id.strip(), instance_kind


def _binding_payload(
    *,
    state: str,
    instance_id: str,
    instance_kind: str | None,
    generation: int,
) -> tuple[dict[str, Any], str]:
    now = str(int(time.time()))
    payload = {
        "schema_version": 1,
        "state": state,
        "instance_id": instance_id,
        "instance_kind": instance_kind,
        "generation": int(generation),
        "updated_at": now,
    }
    return payload, now


def _write_binding_state(conn, payload: Mapping[str, Any], updated_at: str) -> None:
    encoded = json.dumps(dict(payload), separators=(",", ":"), sort_keys=True)
    statement = sqlite_insert(state_meta).values(
        key=INSTANCE_BINDING_STATE_META_KEY,
        value_json=encoded,
        updated_at=updated_at,
    )
    conn.execute(
        statement.on_conflict_do_update(
            index_elements=[state_meta.c.key],
            set_={"value_json": encoded, "updated_at": updated_at},
        )
    )


def _begin_instance_binding_transition_locked(
    conn,
    *,
    instance_id: str,
    instance_kind: str | None,
) -> dict[str, Any]:
    instance_id, instance_kind = _validate_transition_identity(
        instance_id=instance_id,
        instance_kind=instance_kind,
    )
    existing = _load_binding_state_from_connection(conn)
    if (
        existing is not None
        and existing["state"] == INSTANCE_BINDING_STATE_READY
        and existing["instance_id"] == instance_id
        and existing["instance_kind"] == instance_kind
    ):
        return {
            "generation": existing["generation"],
            "changed": False,
            "previous": existing,
            "state": INSTANCE_BINDING_STATE_READY,
        }
    if (
        existing is not None
        and existing["state"]
        in {INSTANCE_BINDING_STATE_RECONCILING, INSTANCE_BINDING_STATE_PENDING_KIND}
        and existing["instance_id"] == instance_id
        and existing["instance_kind"] == instance_kind
    ):
        return {
            "generation": existing["generation"],
            "changed": True,
            "previous": existing,
            "state": INSTANCE_BINDING_STATE_RECONCILING,
        }
    generation = (int(existing["generation"]) if existing is not None else 0) + 1
    payload, now = _binding_payload(
        state=INSTANCE_BINDING_STATE_RECONCILING,
        instance_id=instance_id,
        instance_kind=instance_kind,
        generation=generation,
    )
    _write_binding_state(conn, payload, now)
    return {
        "generation": generation,
        "changed": True,
        "previous": existing,
        "state": INSTANCE_BINDING_STATE_RECONCILING,
    }


def begin_instance_binding_transition(
    *,
    instance_id: str,
    instance_kind: str | None,
) -> dict[str, Any]:
    """Commit a fail-closed ``reconciling`` epoch before derived work starts."""

    _ensure_sqlite_state()
    with _binding_file_lock():
        engine = get_cached_sqlite_engine()

        def _write() -> dict[str, Any]:
            with _begin_immediate_transaction(engine) as conn:
                return _begin_instance_binding_transition_locked(
                    conn,
                    instance_id=instance_id,
                    instance_kind=instance_kind,
                )

        return retry_sqlite_write(_write)


def _invalidate_instance_binding_authorizations_locked(
    conn,
    *,
    instance_id: str,
    previous_instance_id: str | None = None,
    keep_reference_for_revalidation: bool = True,
    bootstrap_kind: str | None = None,
) -> int:
    ids = {
        value.strip()
        for value in (instance_id, previous_instance_id or "")
        if isinstance(value, str) and value.strip()
    }
    if not ids:
        return 0
    predicate = remote_access_authorizations.c.instance_id.in_(ids)
    if keep_reference_for_revalidation:
        auth = remote_access_authorizations.c
        predicate = and_(predicate, auth.authorization_state.is_not("revoked"))
        if bootstrap_kind is not None:
            # The first local witness of the existing pairing isn't a new pairing.
            # Leave a matching current grant (including its check time) untouched.
            kind = case((func.json_valid(auth.claims_json), func.json_extract(auth.claims_json, "$.vibe_instance_kind")))
            predicate = and_(predicate, or_(auth.authorization_state.is_not("current"), kind.is_not(bootstrap_kind)))
        result = conn.execute(
            update(remote_access_authorizations)
            .where(predicate)
            .values(authorization_state="stale", updated_at=int(time.time()))
        )
    else:
        result = conn.execute(delete(remote_access_authorizations).where(predicate))
    return int(result.rowcount or 0)


def invalidate_instance_binding_authorizations(
    *,
    instance_id: str,
    previous_instance_id: str | None = None,
    keep_reference_for_revalidation: bool = True,
) -> int:
    """Invalidate every cached authorization derived from an Instance binding."""

    _ensure_sqlite_state()
    with _binding_file_lock():
        engine = get_cached_sqlite_engine()

        def _write() -> int:
            with _begin_immediate_transaction(engine) as conn:
                return _invalidate_instance_binding_authorizations_locked(
                    conn,
                    instance_id=instance_id,
                    previous_instance_id=previous_instance_id,
                    keep_reference_for_revalidation=keep_reference_for_revalidation,
                )

        return retry_sqlite_write(_write)


def _complete_instance_binding_transition_locked(
    conn,
    *,
    instance_id: str,
    instance_kind: str,
    generation: int,
) -> bool:
    if instance_kind not in {"personal", "organization"}:
        return False
    existing = _load_binding_state_from_connection(conn)
    if (
        existing is None
        or existing["state"] != INSTANCE_BINDING_STATE_RECONCILING
        or existing["instance_id"] != instance_id
        or existing["instance_kind"] not in {None, instance_kind}
        or existing["generation"] != int(generation)
    ):
        return False
    # Publishing ready is itself a binding event: bump generation so any
    # in-flight authorization write that captured the reconciling generation
    # CAS-fails instead of landing under the new ready binding.
    payload, now = _binding_payload(
        state=INSTANCE_BINDING_STATE_READY,
        instance_id=instance_id,
        instance_kind=instance_kind,
        generation=int(generation) + 1,
    )
    _write_binding_state(conn, payload, now)
    return True


def complete_instance_binding_transition(
    *,
    instance_id: str,
    instance_kind: str,
    generation: int,
) -> bool:
    """Publish a reconciled binding epoch after all derived work succeeds."""

    _ensure_sqlite_state()
    with _binding_file_lock():
        engine = get_cached_sqlite_engine()

        def _write() -> bool:
            with _begin_immediate_transaction(engine) as conn:
                return _complete_instance_binding_transition_locked(
                    conn,
                    instance_id=instance_id,
                    instance_kind=instance_kind,
                    generation=generation,
                )

        return retry_sqlite_write(_write)


def reconcile_instance_binding(
    *,
    instance_id: str,
    instance_kind: str | None,
    reconcile: Callable[[], Any] | None = None,
    previous_instance_id: str | None = None,
    hold_config_lock: bool = True,
    bootstrap: bool = False,
) -> dict[str, Any]:
    """Run one serialized identity transition and publish ``ready`` last.

    A callback failure deliberately leaves the committed ``reconciling`` row
    in place. Callers must treat the returned ``ok=False`` as fail-closed and
    retry from the next heartbeat.
    """

    instance_id, instance_kind = _validate_transition_identity(
        instance_id=instance_id,
        instance_kind=instance_kind,
    )
    # Canonical lock order (C2): SQLite initialization FIRST, then the
    # cross-process config lock. Never acquire config_file_lock while
    # ensure_sqlite_state / migration.lock may still be needed.
    _ensure_sqlite_state()

    def run() -> dict[str, Any]:
        engine = get_cached_sqlite_engine()
        with _binding_file_lock():
            return _reconcile_instance_binding_locked(
                engine,
                instance_id=instance_id,
                instance_kind=instance_kind,
                reconcile=reconcile,
                previous_instance_id=previous_instance_id,
                bootstrap=bootstrap,
            )

    if not hold_config_lock:
        return run()
    from vibe.system_secrets import remote_config_lock as config_file_lock

    with config_file_lock():
        return run()


def _reconcile_instance_binding_locked(
    engine,
    *,
    instance_id: str,
    instance_kind: str | None,
    reconcile: Callable[[], Any] | None,
    previous_instance_id: str | None,
    bootstrap: bool,
) -> dict[str, Any]:
    def _begin_and_invalidate() -> tuple[dict[str, Any], int]:
        with _begin_immediate_transaction(engine) as conn:
            transition = _begin_instance_binding_transition_locked(
                conn,
                instance_id=instance_id,
                instance_kind=instance_kind,
            )
            previous = transition.get("previous")
            previous_id = previous.get("instance_id") if isinstance(previous, Mapping) else None
            if previous_instance_id and previous_instance_id != instance_id:
                previous_id = previous_instance_id
            invalidated = (
                _invalidate_instance_binding_authorizations_locked(
                    conn,
                    instance_id=instance_id,
                    previous_instance_id=previous_id,
                    bootstrap_kind=instance_kind if bootstrap and previous is None and not previous_id else None,
                )
                if transition["changed"]
                else 0
            )
            return transition, invalidated

    transition, invalidated = retry_sqlite_write(_begin_and_invalidate)
    if not transition["changed"]:
        return {
            **transition,
            "ok": True,
            "ready": True,
            "invalidated": 0,
        }

    try:
        if reconcile is not None:
            reconcile()
    except Exception as exc:
        return {
            **transition,
            "ok": False,
            "ready": False,
            "invalidated": invalidated,
            "error": str(exc),
        }

    if instance_kind is None:
        # A supported legacy no-kind pairing must stay USABLE: publish the
        # durable pending_kind state instead of parking in fail-closed
        # reconciling. A later authoritative backfill runs a new transition.
        def _publish_pending_kind() -> None:
            with _begin_immediate_transaction(engine) as conn:
                existing = _load_binding_state_from_connection(conn)
                if (
                    existing is not None
                    and existing["state"] == INSTANCE_BINDING_STATE_RECONCILING
                    and existing["instance_id"] == instance_id
                    and existing["generation"] == int(transition["generation"])
                ):
                    payload, now = _binding_payload(
                        state=INSTANCE_BINDING_STATE_PENDING_KIND,
                        instance_id=instance_id,
                        instance_kind=None,
                        generation=transition["generation"],
                    )
                    _write_binding_state(conn, payload, now)

        retry_sqlite_write(_publish_pending_kind)
        return {
            **transition,
            "ok": True,
            "ready": False,
            "invalidated": invalidated,
            "pending": True,
        }

    def _complete() -> bool:
        with _begin_immediate_transaction(engine) as conn:
            return _complete_instance_binding_transition_locked(
                conn,
                instance_id=instance_id,
                instance_kind=instance_kind,
                generation=transition["generation"],
            )

    completed = retry_sqlite_write(_complete)
    if not completed:
        return {
            **transition,
            "ok": False,
            "ready": False,
            "invalidated": invalidated,
            "error": "binding_generation_changed",
        }
    return {
        **transition,
        "generation": int(transition["generation"]) + 1,
        "ok": True,
        "ready": True,
        "invalidated": invalidated,
    }


def instance_binding_generation(
    *,
    instance_id: str,
    instance_kind: str,
    conn=None,
) -> int | None:
    state = load_instance_binding_state() if conn is None else _load_binding_state_from_connection(conn)
    if (
        state is None
        or state["state"] != INSTANCE_BINDING_STATE_READY
        or state["instance_id"] != instance_id
        or state["instance_kind"] != instance_kind
    ):
        return None
    return int(state["generation"])


def current_instance_binding_generation(*, ensure: bool = True) -> int:
    """Return the durable generation any process can compare against.

    Missing state is generation 0 (a never-initialized install). A corrupt
    or reconciling row still exposes its generation so a stale writer can
    refuse to reverse a newer transition.
    """

    state = load_instance_binding_state(ensure=ensure)
    if state is None:
        return 0
    try:
        return int(state.get("generation") or 0)
    except (TypeError, ValueError):
        return 0


def _bootstrap_deferred_migration() -> None:
    """Run the deferred-context migration for one bootstrap transition."""

    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.resource_access_service import (
        RESOURCE_BINDING_STATE_UNAVAILABLE,
        RESOURCE_BINDING_STATUS_KEY,
        migrate_legacy_deferred_resource_contexts,
    )

    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()

    def _write() -> dict[str, Any]:
        with _begin_immediate_transaction(engine) as connection:
            return migrate_legacy_deferred_resource_contexts(connection)

    result = retry_sqlite_write(_write)
    if result.get(RESOURCE_BINDING_STATUS_KEY) == RESOURCE_BINDING_STATE_UNAVAILABLE:
        raise RuntimeError("legacy_deferred_context_provenance_unavailable")


def binding_is_ready_for_pairing(
    *,
    instance_id: str | None,
    instance_kind: str | None,
    ensure: bool = False,
    bootstrap: bool = False,
) -> bool:
    """True only when the durable binding is ready for this pairing.

    A missing row is compatible ONLY for a no-kind legacy pairing. A known
    configured kind without a validated durable row is an upgrade artifact:
    with ``bootstrap=True`` (authorization consumers) it earns a validated
    row through one real transition; otherwise it fails closed.
    ``pending_kind`` is the durable usable legacy state; once a row exists,
    ``reconciling`` / ``invalid`` / mismatched identity means the kind is
    unavailable to every consumer until reconciliation succeeds.
    """

    current_id = (instance_id or "").strip()
    current_kind = instance_kind if instance_kind in {"personal", "organization"} else None
    state = load_instance_binding_state(ensure=ensure)
    if state is None:
        # Stay compatible for the legacy no-kind pairing; a known kind with
        # no validated binding row (the server may have reclassified while
        # this install was offline) is bootstrapped or fails closed.
        if current_kind is None:
            return True
        if not bootstrap or not current_id:
            return False
        try:
            result = reconcile_instance_binding(
                instance_id=current_id,
                instance_kind=current_kind,
                reconcile=_bootstrap_deferred_migration,
                bootstrap=True,
            )
        except Exception:
            return False
        return bool(result.get("ok") and result.get("ready"))
    if state.get("state") == INSTANCE_BINDING_STATE_PENDING_KIND:
        # Usable legacy state: no kind bypass is claimable anyway.
        return current_kind is None and (
            not current_id or state.get("instance_id") == current_id
        )
    if state.get("state") in {INSTANCE_BINDING_STATE_RECONCILING, INSTANCE_BINDING_STATE_INVALID}:
        return False
    if state.get("state") != INSTANCE_BINDING_STATE_READY:
        return False
    if current_kind is None:
        # Legacy/invalid no-kind pairing stays usable (fail-open).
        return True
    return (
        bool(current_id)
        and state.get("instance_id") == current_id
        and state.get("instance_kind") == current_kind
    )
