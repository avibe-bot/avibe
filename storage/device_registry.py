"""Instance-local device/session membership. All revocation writes share the SID ledger."""

from __future__ import annotations

import hashlib
import json
import time

from sqlalchemy import Integer, String, cast, func, literal, or_, select
from sqlalchemy.dialects.sqlite import insert

from core import device_channel_release
from storage.db import get_cached_sqlite_engine
from storage.models import remote_device_deadlines as deadlines
from storage.models import remote_account_refs as account_refs
from storage.models import remote_device_passkey_asks as asks
from storage.models import remote_device_passkeys as passkeys
from storage.models import remote_device_sessions as sessions
from storage import device_activity, device_functions, device_guard, device_health_registry, device_proofs, known_devices
from storage import device_push_registry as device_push
from storage.models import remote_device_push_links as links, state_meta
from vibe.authorization import normalize_instance_role
from vibe.device_metadata import device_key


def _cutoff_key(binding, subject):
    return "cutoff:" + hashlib.sha256(json.dumps([binding, subject]).encode()).hexdigest()


_RETIRED_REGISTRY = "remote_access.retired_registry.v1:"
_RETIRED_EPOCH = "remote_access.retired_epoch.v1:"


def pairing_retired(conn, *, binding=None, epoch=None):
    """Check the durable retirement facts by their exact primary keys."""
    keys = [prefix + value for prefix, value in ((_RETIRED_REGISTRY, binding), (_RETIRED_EPOCH, epoch)) if value]
    return bool(keys) and conn.scalar(select(state_meta.c.key).where(state_meta.c.key.in_(keys)).limit(1)) is not None


def binding_retired(conn, binding):
    return pairing_retired(conn, binding=binding)


def retire_binding(binding, *, epoch=None, now):
    """Before config publication: freeze the old registry and stop its remote deliveries.

    No account sign-out and no Health unpair. Snapshot unattributed remote endpoints
    in this same write transaction, while the new binding cannot yet register.
    A replay after publication must never select endpoints a second time.
    """
    from storage.models import device_session_extensions as ext, web_push_subscriptions as push
    from storage.models import live_activity_trackings as tracks
    from storage import web_push_service

    with get_cached_sqlite_engine().begin() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        # An older writer may already have fenced the registry. Replay still
        # records the epoch before returning, in the same transaction.
        if epoch:
            conn.execute(insert(state_meta).values(key=_RETIRED_EPOCH + epoch, value_json='true', updated_at=str(now))
                         .on_conflict_do_nothing(index_elements=[state_meta.c.key]))
        if device_channel_release.SHIPS_V1:
            from storage.browser_channel_lifecycle import retire_binding_grants

            retire_binding_grants(conn, binding, epoch, now)
        device_proofs.end(conn, now, binding=binding)
        if binding_retired(conn, binding):
            return
        from storage.device_surface_registry import retire_local_epoch

        retire_local_epoch(conn)
        conn.execute(insert(state_meta).values(key=_RETIRED_REGISTRY + binding,
                                               value_json='true', updated_at=str(now)))
        if device_channel_release.SHIPS_V1:
            from storage import device_channel_registry as channel
            channel.revoke(conn, channel.links.c.binding == binding, now)
        web_push_service.record_binding_retirement(conn, binding, now)
        # A rotated phone token may revive a token_gone row, but never across
        # retirement, even if the phone enrolls the same endpoint again.
        revivable = (tracks.c.status == 'stopped') & (tracks.c.stop_reason == 'token_gone')
        conn.execute(tracks.update().where(tracks.c.owner_user_key.like('remote:%'),
                                           (tracks.c.status == 'tracking') | revivable)
                     .values(status='stopped', stop_reason='registration_unavailable', confirmed_at=now,
                             pending_state=None, updated_at=now))
        old_sids = select(sessions.c.session_id).where(sessions.c.binding == binding)
        for endpoint, user_key in conn.execute(select(push.c.endpoint, push.c.user_key).where(
                push.c.user_key.like('remote:%'))).all():
            web_push_service.disable_subscription(conn, endpoint=endpoint, user_key=user_key)
        conn.execute(links.delete().where(links.c.binding == binding))
        conn.execute(account_refs.delete().where(account_refs.c.cookie_binding == binding))
        conn.execute(ext.delete().where(ext.c.session_id.in_(old_sids)))
        known_devices.retire(conn, binding)
        conn.execute(sessions.delete().where(sessions.c.binding == binding))


def retire_every_binding(name, *, now, successor):
    """Retire a binding whose own name cannot be computed any more: whatever this home still files under one.

    ``name`` stands for it, so that remote endpoints which no session accounts for are stopped too. The pairing
    epochs that its browser key and its browser channel still say are retired with it, never the ``successor``'s.
    """
    epochs = set()
    with get_cached_sqlite_engine().begin() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        filed = {binding for column in (sessions.c.binding, links.c.binding, account_refs.c.cookie_binding, passkeys.c.binding, asks.c.binding)
                 for binding in conn.scalars(select(column).distinct())}
        if device_channel_release.SHIPS_V1:
            from storage import browser_channel_lifecycle, device_channel_registry as channel

            filed |= set(conn.scalars(select(channel.links.c.binding).where(channel.links.c.revoked_at.is_(None)).distinct()))
            from vibe.browser_channel_identity import registered_epoch

            if account := browser_channel_lifecycle.read(conn):
                filed.add(account.scope[1])
                epochs.add(account.scope[2])
            epochs.add(registered_epoch())
        device_proofs.end(conn, now)
    # Each call commits by itself. A stop between two of them is safe: the caller's
    # journalled step runs again, whole, and what has been retired stays retired.
    for binding in sorted(filed) + [name]:
        retire_binding(binding, now=now)
    for epoch in epochs - {None, successor}:
        retire_binding(name, epoch=epoch, now=now)


def registered(conn, binding, subject, sid, now):
    """Whether this instance holds a live row for this binding, subject, and session id."""
    return (
        bool(binding and subject and sid)
        and conn.execute(
            select(sessions.c.session_id).where(
                sessions.c.session_id == sid,
                sessions.c.binding == binding,
                sessions.c.subject == subject,
                sessions.c.cookie_exp > now,
                sessions.c.expires_at > now,
            )
        ).first()
        is not None
    )


def fenced(conn, binding, subject, sid, signed_in, now):
    # Registered sessions at the cutoff have individual tombstones. A fresh
    # login after commit is allowed even in the very same wall-clock second.
    return binding_retired(conn, binding) or (
        conn.execute(
            select(deadlines.c.key)
            .where(
                deadlines.c.key.in_([_cutoff_key(binding, subject), _cutoff_key(binding, None)]),
                deadlines.c.issued_at >= signed_in,
                deadlines.c.expires_at > now,
                ~select(sessions.c.session_id).where(sessions.c.session_id == sid).exists(),
            )
            .limit(1)
        ).first()
        is not None
    )


def _deadline(conn, key, now, expiry):
    stmt = insert(deadlines).values(key=key, issued_at=now, expires_at=expiry)
    conn.execute(
        stmt.on_conflict_do_update(
            index_elements=["key"],
            set_={
                "issued_at": func.max(deadlines.c.issued_at, now),
                "expires_at": func.max(deadlines.c.expires_at, expiry),
            },
        )
    )


def _prune_owner_marks(conn, now):
    """One bounded page of owner sign-out marks, walked by a durable cursor like the tombstones:
    at most 32 candidates are read each time; those past their time, or whose tombstone is gone
    (one an older version pruned alone), are removed."""
    from storage.device_account_signout import OWNER_SIGNED_OUT_PREFIX
    from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX

    cursor_key = "remote_access.owner_mark_gc_cursor.v1"
    cursor = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == cursor_key))
    lower = json.loads(cursor) if cursor else OWNER_SIGNED_OUT_PREFIX
    end = OWNER_SIGNED_OUT_PREFIX[:-1] + chr(ord(OWNER_SIGNED_OUT_PREFIX[-1]) + 1)
    page = conn.execute(
        select(state_meta.c.key, state_meta.c.value_json)
        .where(state_meta.c.key > lower, state_meta.c.key >= OWNER_SIGNED_OUT_PREFIX, state_meta.c.key < end)
        .order_by(state_meta.c.key)
        .limit(32)
    ).all()
    stones = {REVOKED_BROWSER_SESSION_KEY_PREFIX + key[len(OWNER_SIGNED_OUT_PREFIX):]: key for key, _ in page}
    present = set(conn.scalars(select(state_meta.c.key).where(state_meta.c.key.in_(list(stones))))) if stones else set()
    gone = []
    for key, raw in page:
        try:
            value = json.loads(raw)
        except (ValueError, TypeError):
            value = None
        if type(value) is not int or value <= now or REVOKED_BROWSER_SESSION_KEY_PREFIX + key[len(OWNER_SIGNED_OUT_PREFIX):] not in present:
            gone.append(key)
    if gone:
        conn.execute(state_meta.delete().where(state_meta.c.key.in_(gone)))
    if len(page) == 32:
        marker = insert(state_meta).values(key=cursor_key, value_json=json.dumps(page[-1].key), updated_at=str(now))
        conn.execute(marker.on_conflict_do_update(
            index_elements=["key"], set_={"value_json": marker.excluded.value_json, "updated_at": marker.excluded.updated_at}))
    elif cursor:
        conn.execute(state_meta.delete().where(state_meta.c.key == cursor_key))


def prune(conn, now):
    from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX

    keys = (
        conn.execute(
            select(deadlines.c.key).where(deadlines.c.expires_at <= now).order_by(deadlines.c.expires_at).limit(32)
        )
        .scalars()
        .all()
    )
    if keys:
        conn.execute(deadlines.delete().where(deadlines.c.key.in_(keys)))
    # Predecessors only write state_meta. Walk one bounded keyset page, even
    # after a rollback/upgrade, without scanning the lifetime of sign-outs.
    cursor_key = "remote_access.tombstone_gc_cursor.v1"
    cursor = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == cursor_key))
    lower = json.loads(cursor) if cursor else REVOKED_BROWSER_SESSION_KEY_PREFIX
    end = REVOKED_BROWSER_SESSION_KEY_PREFIX[:-1] + chr(ord(REVOKED_BROWSER_SESSION_KEY_PREFIX[-1]) + 1)
    page = conn.execute(
        select(state_meta.c.key, state_meta.c.value_json)
        .where(state_meta.c.key > lower, state_meta.c.key >= REVOKED_BROWSER_SESSION_KEY_PREFIX, state_meta.c.key < end)
        .order_by(state_meta.c.key)
        .limit(32)
    ).all()
    expired = []
    for key, raw in page:
        try:
            value = json.loads(raw)
        except (ValueError, TypeError):
            continue  # malformed revocations remain fail-closed
        if type(value) is int and value <= now:
            expired.append(key)
    if expired:
        conn.execute(state_meta.delete().where(state_meta.c.key.in_(expired)))
    _prune_owner_marks(conn, now)
    if len(page) == 32:
        marker = insert(state_meta).values(key=cursor_key, value_json=json.dumps(page[-1].key), updated_at=str(now))
        conn.execute(
            marker.on_conflict_do_update(
                index_elements=["key"],
                set_={
                    "value_json": marker.excluded.value_json,
                    "updated_at": marker.excluded.updated_at,
                },
            )
        )
    elif cursor:
        conn.execute(state_meta.delete().where(state_meta.c.key == cursor_key))
    from storage.models import device_session_extensions as ext
    expired_sessions = select(sessions.c.session_id).where(sessions.c.expires_at <= now).order_by(
        sessions.c.expires_at, sessions.c.session_id).limit(32)
    conn.execute(account_refs.delete().where(account_refs.c.sid.in_(expired_sessions)))
    conn.execute(ext.delete().where(ext.c.session_id.in_(expired_sessions)))
    conn.execute(sessions.delete().where(sessions.c.session_id.in_(expired_sessions)))
    known_devices.prune(conn, now)


class SessionNotRegistered(RuntimeError):
    """A fresh session could not be recorded under its own new id: it must not be issued."""


# What `record_session` returns when, instead of recording a session, it finished an owner's
# sign-out of the browser's old session.
ENDED = "ended"
# And when the switch for new devices is on and this one is not confirmed: it waits, without a session.
WAITS = "waits"


def _tombstoned(conn, sid, now):
    from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX

    raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == REVOKED_BROWSER_SESSION_KEY_PREFIX + sid))
    if raw is None:
        return False
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return True  # fail closed, as the request check does
    return type(value) is not int or value > now


def _tombstone(conn, sid, expiry, now):
    """Write or raise a session's tombstone; never shorten one."""
    from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX

    stmt = insert(state_meta).values(key=REVOKED_BROWSER_SESSION_KEY_PREFIX + sid, value_json=str(expiry), updated_at=str(now))
    conn.execute(
        stmt.on_conflict_do_update(
            index_elements=["key"],
            set_={"value_json": str(expiry), "updated_at": str(now)},
            where=cast(state_meta.c.value_json, Integer) < expiry,
        )
    )


# What a new session takes over from the session of the same browser it replaces. Everything
# else (role, email, sign-in time, lifetime, account reference) is this login's own.
_DEVICE_FIELDS = ("device_id", "identity_source", "push_id", "described_at", "health_alias_hash", "schedule_alias")
_REPORTED_FIELDS = ("kind", "display_name", "app_version", "system_version")


def _replaced(conn, binding, subject, previous, now):
    """The live row of the session this browser proved it holds, or None. Under the write lock."""
    if not previous or previous["binding"] != binding or previous["subject"] != subject:
        return None
    sid = previous["sid"]
    # The cookie's own deadline, as the request check computes it, not the row's cookie_exp (which
    # another, renewed copy of the cookie may have raised).
    if previous["valid_until"] <= now or _tombstoned(conn, sid, now):
        return None
    row = conn.execute(select(sessions).where(
        sessions.c.session_id == sid, sessions.c.binding == binding, sessions.c.subject == subject,
        sessions.c.cookie_exp > now, sessions.c.expires_at > now,
    )).mappings().first()
    if row is None or fenced(conn, binding, subject, sid, previous["auth_time"], now):
        return None
    return row


def _held(conn, binding, subject, browser, now):
    """The live session that this browser holds and did not show: it lost that cookie and kept the one it is known by.

    Left alone it would stay signed in beside the new one, as a device of its own that no list tells apart."""
    sid = known_devices.held_by(conn, binding, subject, known_devices.browser_hash(browser))
    if not sid or _tombstoned(conn, sid, now):
        return None
    return conn.execute(select(sessions).where(
        sessions.c.session_id == sid, sessions.c.binding == binding, sessions.c.subject == subject,
        sessions.c.cookie_exp > now, sessions.c.expires_at > now,
    )).mappings().first()


def _hand_over(conn, binding, subject, old, new_sid, identity, role, cap, now):
    """Session-level sign-out of `old`, keeping its device row for `new_sid`. No push stop, no
    Health unpair, no settings change, no account sign-out, no signedOut activity."""
    from storage.models import device_session_extensions as ext, web_push_subscriptions as push

    old_sid, device = old["session_id"], old["device_id"]
    # Push: only the old session's own links whose subscription still proves this person's
    # ownership. Never another session's, never an unproven one, no endpoint or state change.
    proven = select(push.c.id).where(
        push.c.id == links.c.subscription_id,
        push.c.user_key == literal("remote:") + links.c.subject,
        push.c.device_id.is_not_distinct_from(links.c.push_id),
    ).exists()
    conn.execute(links.update().where(
        links.c.session_id == old_sid, links.c.binding == binding, links.c.subject == subject,
        links.c.device_id == device, proven,
    ).values(session_id=new_sid, email=identity["email"], login_role=role))
    # Health ticket rate counters move; the schedule principal (old role and groups) does not.
    counters = conn.execute(select(ext.c.ticket_window, ext.c.ticket_attempts)
                            .where(ext.c.session_id == old_sid)).first()
    if counters and (counters.ticket_window is not None or counters.ticket_attempts is not None):
        conn.execute(insert(ext).values(session_id=new_sid, ticket_window=counters.ticket_window,
                                        ticket_attempts=counters.ticket_attempts).on_conflict_do_nothing(index_elements=["session_id"]))
    # Unused pairing codes stay with the session that issued them and are cleared with it.
    pending = device_health_registry.queue_disconnect(conn, binding, subject, device, sids=[old_sid],
                                                      remove_pairing=False, codes_only=True)
    _tombstone(conn, old_sid, cap, now)
    conn.execute(account_refs.delete().where(account_refs.c.sid == old_sid))
    conn.execute(ext.delete().where(ext.c.session_id == old_sid))
    conn.execute(sessions.delete().where(sessions.c.session_id == old_sid))
    return pending


def record_session(binding, identity, role, metadata, *, expires_at, now, fresh, epoch=None, reference=None,
                   account_enroll_before=None, previous=None, owner_signed_out=None, browser=None, origin=None,
                   notify_epoch=None, proof_generation=None, road=None):
    """Record a session. A fresh one may replace `previous`, the same browser's own live session
    (proved by its cookie on this very request), and returns ``(old sid, Health cleanup)`` then.

    `owner_signed_out` is the signed-out session this request's own cookie names (its ``sid`` and
    the cookie's own ``valid_until``). If
    the owner's "sign out this device" ended it and that has not been finished yet, and this
    sign-in is the owner's (``reference`` is only ever the owner's), no session is recorded: the
    mark is used up, avibe.bot's sign-out of this exact account session is queued, and ``ENDED``
    is returned. The old tombstone stays as it is.

    ``browser`` is the private cookie of the browser that signs in, ``origin`` from where it came: the device is
    remembered with its session, and a first coming leaves its mail (for the pairing ``notify_epoch``) in the same write."""
    if not fresh:
        raise PermissionError("session_registration_requires_sign_in")
    sid, subject = identity["browser_session_id"], identity["sub"]
    signed_in = identity["auth_time"]
    engine = get_cached_sqlite_engine()
    replaced = None
    with engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        if binding_retired(conn, binding):
            raise PermissionError('session_revoked')
        # The clock read after the lock: a deadline crossed while waiting counts.
        locked_now = int(time.time())
        # A new session has an id of its own: never the one it replaces, never a signed-out one.
        if (previous and previous["sid"] == sid) or _tombstoned(conn, sid, locked_now):
            raise SessionNotRegistered('session_not_registered')
        if owner_signed_out and reference and epoch and owner_signed_out["valid_until"] > locked_now:
            from storage.device_account_signout import (
                AccountSessionSignedOut, OWNER_SIGNED_OUT_PREFIX, enrolled_elsewhere, revoke_late)
            # The existing refusal comes first, unchanged.
            if account_enroll_before is not None and int(time.time()) >= account_enroll_before:
                raise AccountSessionSignedOut('account_session_signed_out')
            # Used once: a sign-in that comes back with the same old cookie later is an ordinary one.
            # Only a mark still in force, by the clock read after the lock. While a live, not
            # signed-out session here is enrolled with this same account session (the device a
            # sign-out kept, for one), nothing is queued and this sign-in is ordinary.
            if not enrolled_elsewhere(conn, epoch=epoch, subject=subject, reference=reference, now=locked_now) \
                    and conn.execute(state_meta.delete().where(
                    state_meta.c.key == OWNER_SIGNED_OUT_PREFIX + owner_signed_out["sid"],
                    cast(state_meta.c.value_json, Integer) > locked_now)).rowcount == 1:
                revoke_late(conn, epoch=epoch, subject=subject, reference=reference, now=locked_now,
                            proof_generation=proof_generation)
                return ENDED
        # ``road``: the transport key this sign-in came by. The number of a device that has a road of its own is
        # nobody's by another way: nothing is looked up, taken over or written under it then.
        if browser and not device_guard.counts_on(conn, known_devices.browser_hash(browser), road):
            raise SessionNotRegistered('session_not_registered')
        if previous and device_guard.on_another_road(conn, previous["sid"], road):
            previous = None  # It was proved before the lock; it is asked again here.
        old = _replaced(conn, binding, subject, previous, locked_now)
        # The one this browser is known by. Beside the one it shows it is another only where somebody mixed two browsers'
        # cookies; it ends as well, or it would go on with no device written down for it.
        held = _held(conn, binding, subject, browser, locked_now) if browser else None
        if old is None:
            old = held
        source = "session"
        key = device_key(binding, subject, source, sid)
        device = dict(device_id=key, identity_source=source)
        reported = {k: metadata.get(k) for k in _REPORTED_FIELDS}
        if old is not None:
            device = {k: old[k] for k in _DEVICE_FIELDS}
            if old["identity_source"] == "installation":
                reported = {k: old[k] for k in _REPORTED_FIELDS}
        if device_guard.is_on(conn):
            known_as = known_devices.browser_hash(browser) if browser else None
            if not device_guard.admits(conn, binding=binding, subject=subject, browser=known_as,
                                       replaces=old["session_id"] if old is not None else None, now=locked_now, road=road):
                if not known_as:
                    raise SessionNotRegistered('session_not_registered')
                from storage.device_account_signout import AccountSessionSignedOut, refuse_ended
                # Thrown out a moment ago, its page or App comes back at once: nobody is asked about it. One that took
                # longer than what is kept of a sign-out is refused here as it is where a session is written.
                if reference and account_enroll_before is not None and int(time.time()) >= account_enroll_before:
                    raise AccountSessionSignedOut('account_session_signed_out')
                refuse_ended(conn, subject=subject, epoch=epoch, reference=reference)
                device_guard.knock(conn, binding=binding, identity=identity, browser=known_as, device=reported,
                                   origin=origin or known_devices.Origin(), epoch=notify_epoch, now=locked_now, road=road)
                return WAITS
        prune(conn, now)
        written = conn.execute(
            insert(sessions)
            .values(
                session_id=sid,
                binding=binding,
                subject=subject,
                email=identity["email"],
                login_role=role,
                signed_in_at=signed_in,
                last_active_at=now,
                cookie_exp=identity["exp"],
                expires_at=expires_at,
                **device,
                **reported,
            )
            .on_conflict_do_nothing(index_elements=["session_id"])
        )
        if written.rowcount != 1:
            # Not recorded under its own id: issuing it would hand out an unlisted session.
            raise SessionNotRegistered('session_not_registered')
        if reference:
            from storage.device_account_signout import AccountSessionSignedOut, enroll
            if account_enroll_before is not None and int(time.time()) >= account_enroll_before:
                raise AccountSessionSignedOut('account_session_signed_out')
            enroll(conn, sid=sid, subject=subject, binding=binding, epoch=epoch, reference=reference, expires_at=expires_at)
        first = bool(browser) and known_devices.arrive(
            conn, binding=binding, identity=identity, browser=known_devices.browser_hash(browser),
            device={**device, **reported}, origin=origin or known_devices.Origin(), epoch=notify_epoch, now=now,
            replaces=old["session_id"] if old is not None else None)
        device_activity.record(conn, kind='firstSignedIn' if first else 'signedIn', binding=binding, subject=subject,
                               device=device["device_id"], now=now, name=reported["display_name"], origin=origin if first else None)
        if old is not None:
            replaced = old["session_id"], _hand_over(conn, binding, subject, old, sid, identity, role,
                                                     max(old["expires_at"], previous["cap"] if previous else 0), now)
            if held is not None and held["session_id"] != old["session_id"]:
                replaced[1].extend(_hand_over(conn, binding, subject, held, sid, identity, role, held["expires_at"], now))
    return replaced


def describe_self(binding, subject, sid, report, now):
    """At most one PK update per minute; a sign-out can never re-create a row."""
    with get_cached_sqlite_engine().begin() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        return describe_in_transaction(conn, binding, subject, sid, report, now)


def describe_in_transaction(conn, binding, subject, sid, report, now):
    values = dict(report)
    installation = values.pop("installation_id")
    key = device_key(binding, subject, "installation", installation)
    values.update(device_id=key, identity_source="installation")
    target = (
        sessions.c.session_id == sid,
        sessions.c.binding == binding,
        sessions.c.subject == subject,
        sessions.c.expires_at > now,
    )
    stmt = sessions.update().where(
        *target,
        (sessions.c.identity_source != 'installation') | (sessions.c.device_id == key),
        sessions.c.described_at.is_(None) | (sessions.c.described_at <= now - 60),
        or_(*(sessions.c[k].is_distinct_from(v) for k, v in values.items())),
    ).values(**values, described_at=now)
    previous = conn.scalar(select(sessions.c.device_id).where(*target))
    if conn.execute(stmt).rowcount:
        known_devices.renamed(conn, sid, device_id=key, kind=values["kind"], display_name=values["display_name"])
        runs = known_devices.continues(conn, sid, now) if previous != key else None
        if runs is not None:  # Before its entries are filed under the same id.
            device_activity.not_the_first(conn, binding=binding, subject=subject, device=previous)
        device_functions.promote(conn,binding,subject,previous,key,sid)
        for run in runs or ():
            _hand_over(conn, binding, subject, run, sid, run, run["login_role"], run["expires_at"], now)
        conn.execute(links.update().where(links.c.session_id == sid, links.c.binding == binding,
                                          links.c.subject == subject).values(device_id=key))
        return 200
    row = conn.execute(select(sessions).where(*target)).mappings().first()
    if not row:
        return 404
    if all(row[k] == v for k, v in values.items()):
        return 200
    return 409 if row['identity_source'] == 'installation' and row['device_id'] != key else 429


def session_kind(binding: str, subject: str, sid: str) -> str | None:
    """The registered device kind of this one live session, not its identifiers or version."""
    with get_cached_sqlite_engine().connect() as conn:
        return conn.scalar(select(sessions.c.kind).where(
            sessions.c.binding == binding, sessions.c.subject == subject, sessions.c.session_id == sid,
            sessions.c.expires_at > int(time.time()),
        ))


def touch(session_id, now, cookie_exp):
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(
            sessions.update()
            .where(
                sessions.c.session_id == session_id,
                (sessions.c.cookie_exp < cookie_exp) | (sessions.c.last_active_at < now - 300),
            )
            .values(
                last_active_at=func.max(sessions.c.last_active_at, now),
                cookie_exp=func.max(sessions.c.cookie_exp, cookie_exp),
            )
        )
        known_devices.touch(conn, session_id, now)


def begin_push_change(conn, identity, *, now):
    """Serialize a remote push registration with device sign-out before it can re-enable delivery."""
    if identity is None:
        return True
    conn.exec_driver_sql("BEGIN IMMEDIATE")
    return (
        conn.execute(
            select(sessions.c.session_id).where(
                sessions.c.session_id == identity["browser_session_id"],
                sessions.c.binding == identity["_device_binding"],
                sessions.c.subject == identity["sub"],
                sessions.c.expires_at > now,
            )
        ).first()
        is not None
    )


def attach_push(conn, identity, subscription):
    if not identity or not subscription:
        return
    sid, subject = identity["browser_session_id"], identity["sub"]
    if subscription["user_key"] != "remote:" + subject:
        return
    push_id = subscription["device_id"]
    row = conn.execute(
        select(
            sessions.c.binding,
            sessions.c.identity_source,
            sessions.c.push_id,
            sessions.c.device_id,
            sessions.c.email,
            sessions.c.login_role,
        ).where(sessions.c.session_id == sid, sessions.c.subject == subject)
    ).first()
    if not row:
        return
    key = row.device_id
    if push_id and row.push_id != push_id:
        values = {"push_id": push_id}
        if row.identity_source != "installation":
            key = device_key(row.binding, subject, "push", push_id)
            values.update(identity_source="push", device_id=key)
        conn.execute(sessions.update().where(sessions.c.session_id == sid).values(**values))
        device_functions.promote(conn,row.binding,subject,row.device_id,key,sid)
        known_devices.renamed(conn, sid, device_id=key)
    device_push.attest(conn, subscription, sid, row.binding, subject, key, row.email, row.login_role)


def list_devices(binding, subject, *, owner, caller, now, paths=None, conn=None):
    if conn is None:
        with get_cached_sqlite_engine().connect() as reader:
            reader.exec_driver_sql('BEGIN')
            return list_devices(binding, subject, owner=owner, caller=caller, now=now, paths=paths, conn=reader)
    from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX

    stmt = select(sessions).where(
        sessions.c.binding == binding,
        sessions.c.cookie_exp > now,
        sessions.c.expires_at > now,
        ~select(state_meta.c.key)
        .where(state_meta.c.key == literal(REVOKED_BROWSER_SESSION_KEY_PREFIX) + sessions.c.session_id)
        .exists(),
    )
    if not owner:
        stmt = stmt.where(sessions.c.subject == subject)
    rows = conn.execute(stmt).mappings().all()
    grouped = {}
    for row in sorted(rows, key=lambda r: (-r["last_active_at"], r["session_id"])):
        item = grouped.setdefault(
            row["device_id"],
            {
                "id": row["device_id"],
                "kind": row["kind"],
                "display_name": row["display_name"],
                "account": {
                    "subject": row["subject"], "email": row["email"],
                    "login_role": normalize_instance_role(row["login_role"]),
                },
                "app_version": row["app_version"],
                "system_version": row["system_version"],
                "signed_in_at": row["signed_in_at"],
                "last_active_at": row["last_active_at"],
                "current_path": None,
                "push_only": False,
                "current": False,
                "capabilities": {"push_enabled": False},
            },
        )
        if paths:
            path = paths.get((row["subject"], row["session_id"]))
            current = item["current_path"]
            if path and (not current or (current["kind"] == "tunnel" and path["kind"] != "tunnel")):
                item["current_path"] = path
        item["current"] |= row["session_id"] == caller
    first = known_devices.first_comings(conn, [row["session_id"] for row in rows]) if rows else {}
    for row in rows:
        if row["session_id"] in first:
            grouped[row["device_id"]].setdefault("first_seen", first[row["session_id"]])
    device_push.join_devices(conn, grouped, binding, subject, owner)
    # A channel bearer outlives the browser cookie and does not require push.
    # Preserve the owner's Settings revocation path without inventing a session,
    # address, sign-in time, push subscription or current login role.
    if device_channel_release.SHIPS_V1 and owner and binding and not binding_retired(conn, binding):
        from storage import device_channel_registry as channel
        from storage.browser_account_links import BROWSER_DEVICE_ID_PREFIX
        c = channel.links.c
        predicate = (c.binding == binding) & c.credential_hash.is_not(None)
        if caller:
            predicate &= c.subject == subject
        for linked in channel.read_links(conn, predicate, now):
            if linked['link_state'] != 'usable':
                continue
            # Account-linked browsers keep their type after disable. The
            # generated prefix selects candidates; the scoped registry still
            # proves the kind, and legacy phone listings use their old SQL.
            may_be_browser = (device_channel_release.browser_account_channel_enabled()
                              or linked['device_id'].startswith(BROWSER_DEVICE_ID_PREFIX))
            if may_be_browser and channel._link_kind(conn, linked) == 'browser_extension':
                kind, display_name = 'browser_extension', linked['display_name']
                # One that waits, or was refused, is not in: it stands among those who wait.
                if not device_guard.link_admits(conn, binding=binding, subject=linked['subject'], link_epoch=linked['epoch'], now=now):
                    continue
            else:
                kind, display_name = 'iphone_app', linked['display_name'] or 'iPhone'
            grouped.setdefault(linked['device_id'], dict(
                id=linked['device_id'], kind=kind, display_name=display_name,
                account={'subject': linked['subject'], 'email': '', 'login_role': None},
                app_version=None, system_version=None, signed_in_at=None, last_active_at=None,
                current_path=None, current=False, push_only=False, capabilities={'push_enabled': False},
            ))
    return list(grouped.values())


def _end_functions(conn,binding,subject,device,now,sids,keep,actor,actor_subject,*,visible, codes_only=False, name=None):
    from storage.models import device_function_settings as settings
    pending = device_health_registry.queue_disconnect(conn, binding, subject, device, sids=sids,
                                                      remove_pairing=visible and not keep, codes_only=codes_only)
    if not keep:
        if device_channel_release.SHIPS_V1:
            from storage.device_legacy_attach import detach
            detach(conn, binding, subject, device, now)
        conn.execute(settings.delete().where(settings.c.binding==binding,settings.c.subject==subject,settings.c.device_id==device))
    device_activity.record(conn,kind='signedOut',binding=binding,subject=subject,device=device,now=now,
                           actor=actor,actor_subject=actor_subject,name=name)
    return pending


def _revoke_sid_live(conn, sid, expiry, now, *, logout=False, account=False, proof=None, binding=None, subject=None,
                     proof_generation=None):
    """Revoke one live registered session row; return ``(pending_health_cleanup, revoked)``.

    ``account``: the avibe.bot sign-in it was made with ends as well, where it is known (only the owner's ever is)."""
    where = [
        sessions.c.session_id == sid,
        sessions.c.cookie_exp > now,
        sessions.c.expires_at > now,
    ]
    if binding is not None:
        where.append(sessions.c.binding == binding)
    if subject is not None:
        where.append(sessions.c.subject == subject)
    row = conn.execute(select(sessions).where(*where)).mappings().first()
    if not row:
        if logout and proof is not None:
            device_proofs.end(conn, now, cookie=proof)
        return [], False
    if logout:
        device_proofs.end(conn, now, sid=sid, cookie=proof)
    _tombstone(conn, sid, expiry, now)
    sibling = conn.scalar(select(sessions.c.session_id).where(sessions.c.binding==row['binding'],
        sessions.c.subject==row['subject'],sessions.c.device_id==row['device_id'],sessions.c.session_id!=sid,
        sessions.c.cookie_exp>now,sessions.c.expires_at>now).limit(1))
    if not sibling:
        if device_channel_release.SHIPS_V1:
            from storage import device_channel_registry as channel
            channel.revoke(conn, (channel.links.c.binding == row['binding']) & (channel.links.c.subject == row['subject'])
                           & (channel.links.c.device_id == row['device_id']), now)
        device_push.stop_targets(conn,row['binding'],row['subject'],False,sid,row['device_id'],None,None,now)
    pending = _end_functions(conn,row['binding'],row['subject'],row['device_id'],now,[sid],bool(sibling),row['device_id'],row['subject'],
                             visible=True,name=row['display_name'])
    known_devices.signed_out_itself(conn, sid)
    from storage.models import device_session_extensions as ext
    if account:
        from storage.device_account_signout import end_with
        end_with(conn, sid, now, proof_generation)
    conn.execute(account_refs.delete().where(account_refs.c.sid == sid))
    conn.execute(ext.delete().where(ext.c.session_id == sid))
    conn.execute(sessions.delete().where(sessions.c.session_id == sid))
    return pending, True


def revoke_sid(conn, sid, expiry, now, *, logout=False, proof=None, binding=None, subject=None):
    pending, _revoked = _revoke_sid_live(
        conn, sid, expiry, now, logout=logout, proof=proof, binding=binding, subject=subject,
    )
    return pending


def sign_out(binding, subject, *, owner, caller, device_id, now, lifetime, host_epoch=None, delegate=False, receipt_scope=None,
             prepare=None, by_owner=False, retired_channel_devices=None, open_source=None, address_change=False, actor=None,
             proof_generation=None):
    """One atomic selection + revocation; None device means the caller's bulk scope.

    ``prepare(conn)`` runs first inside the same transaction, while the rows this
    call will delete are still readable (the address change snapshots them). ``actor`` names who did it where that
    is neither the caller's device nor this computer (``link``: the link in the mail about a new device).
    """
    stmt = select(sessions.c.session_id, sessions.c.expires_at).where(
        sessions.c.binding == binding,
        sessions.c.expires_at > now,
    )
    channel_writer = device_channel_release.SHIPS_V1
    if channel_writer:
        from storage.device_channel_registry import settings_writer
        transaction = settings_writer()
    else:
        transaction = get_cached_sqlite_engine().begin()
    with transaction as conn:
        if not channel_writer:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        if prepare is not None:
            prepare(conn)
        keeper = None
        if caller:
            keeper = conn.execute(
                select(sessions.c.device_id, sessions.c.push_id).where(
                    sessions.c.session_id == caller,
                    sessions.c.binding == binding,
                    sessions.c.subject == subject,
                    sessions.c.expires_at > now,
                )
            ).first()
            if not keeper:
                raise PermissionError("session_revoked")
        if device_id is None:
            _deadline(conn, _cutoff_key(binding, subject), now, now + lifetime)
            if caller:
                stmt = stmt.where(sessions.c.subject == subject, sessions.c.session_id != caller)
        else:
            stmt = stmt.where(sessions.c.device_id == device_id)
            if not owner:
                stmt = stmt.where(sessions.c.subject == subject)
        rows = conn.execute(stmt.with_only_columns(sessions.c.session_id, sessions.c.cookie_exp,
                            sessions.c.device_id,sessions.c.subject,sessions.c.display_name)).all()
        ids = [r.session_id for r in rows]
        names = {(r.device_id, r.subject): r.display_name for r in rows}
        visible_count = sum(r.cookie_exp > now for r in rows)
        stopped = device_push.stop_targets(
            conn,
            binding,
            subject,
            owner,
            caller,
            device_id,
            keeper.device_id if keeper else None,
            keeper.push_id if keeper else None,
            now,
        )
        retired = ()
        if device_channel_release.SHIPS_V1:
            from storage import device_channel_registry as channel
            retired = channel.end_signed_scope(conn, binding, subject, owner=owner, caller=caller, device_id=device_id,
                                               keeper_device=keeper.device_id if keeper else None, now=now)
        from storage.device_account_signout import stage
        results = stage(conn, binding=binding, actor=subject, delegate=delegate, caller=caller,
                        keeper_device=keeper.device_id if keeper else None, target=device_id,
                        selection=stmt.whereclause, push_devices=stopped, now=now, receipt_scope=receipt_scope,
                        proof_generation=proof_generation)
        keys = {(r.device_id, r.subject) for r in rows}
        if channel_writer:
            from storage.device_legacy_attach import detach
            # The push attestation outlives the cookie. Reuse the sign-out's
            # actual selection; an unattributed subscription has no account.
            for target, account in stopped.keys() - keys:
                if account is not None and not (device_id is None and keeper and target == keeper.device_id):
                    detach(conn, binding, account, target, now)
        from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX
        # Match list_devices' live-session predicate, excluding push-only and revoked rows.
        visible_rows = stmt.with_only_columns(sessions.c.device_id, sessions.c.subject, sessions.c.email).where(
            sessions.c.cookie_exp > now, ~select(state_meta.c.key).where(
                state_meta.c.key == literal(REVOKED_BROWSER_SESSION_KEY_PREFIX) + sessions.c.session_id
            ).exists())
        # Use the same representative account as list_devices. Local administrative
        # access can fence any target, but is not proof of Health ownership.
        device_accounts = {}
        for target, account, email in conn.execute(visible_rows.order_by(sessions.c.last_active_at.desc(), sessions.c.session_id)):
            device_accounts.setdefault(target, (account, email))
        visible = {(target, account) for target, (account, _) in device_accounts.items() if caller}
        if host_epoch and not caller:
            from storage.device_health_owner_checks import queue
            for target, (account, email) in device_accounts.items():
                queue(conn, binding=binding, epoch=host_epoch, subject=account, device=target, email=email, now=now)
        pending = []
        for target, account in keys:
            keep = device_id is None and keeper is not None and target == keeper.device_id
            pending.extend(_end_functions(conn, binding, account, target, now, ids, keep,
                           actor or (keeper.device_id if keeper else 'host'), subject, visible=(target, account) in visible, codes_only=not caller,
                           name=names.get((target, account))))
        if device_id is None:
            device_proofs.end(conn, now, binding=binding, keeper=caller, subject=subject, address=address_change)
        elif ids:
            device_proofs.end(conn, now, selected=stmt)
        if ids:
            from storage.remote_access_authorization_service import REVOKED_BROWSER_SESSION_KEY_PREFIX

            key = literal(REVOKED_BROWSER_SESSION_KEY_PREFIX) + sessions.c.session_id
            # One indexed pass per ledger, not three DB round-trips per device.
            expiry = sessions.c.expires_at
            tombstones = insert(state_meta).from_select(
                ["key", "value_json", "updated_at"],
                stmt.with_only_columns(key, cast(expiry, String), literal(str(now))),
            )
            conn.execute(
                tombstones.on_conflict_do_update(
                    index_elements=["key"],
                    set_={
                        "value_json": tombstones.excluded.value_json,
                        "updated_at": str(now),
                    },
                    where=cast(state_meta.c.value_json, Integer) < cast(tombstones.excluded.value_json, Integer),
                )
            )
            if by_owner:
                # The owner's own "sign out this device" of a session with no account reference, whose
                # avibe.bot sign-in it could not end: one later owner sign-in from this browser may
                # finish it (`record_session`). Lives as long as the tombstone.
                from storage.device_account_signout import OWNER_SIGNED_OUT_PREFIX
                mark = literal(OWNER_SIGNED_OUT_PREFIX) + sessions.c.session_id
                unreferenced = ~select(account_refs.c.sid).where(account_refs.c.sid == sessions.c.session_id).exists()
                conn.execute(insert(state_meta).from_select(
                    ["key", "value_json", "updated_at"],
                    stmt.with_only_columns(mark, cast(expiry, String), literal(str(now))).where(unreferenced),
                ).on_conflict_do_nothing(index_elements=["key"]))
            from storage.models import device_session_extensions as ext
            selected_ids = stmt.with_only_columns(sessions.c.session_id)
            conn.execute(account_refs.delete().where(account_refs.c.sid.in_(selected_ids)))
            conn.execute(ext.delete().where(ext.c.session_id.in_(selected_ids)))
            conn.execute(sessions.delete().where(stmt.whereclause))
        if address_change:
            known_devices.address_changed(conn, ids, binding=binding, now=now)
        else:
            # The same choice as `stmt`, over every device remembered and not only those with a session.
            for row in known_devices.forget(conn, ids, binding=binding, device_id=device_id, keep=caller if device_id is None else None, now=now,
                                            subject=subject if (caller if device_id is None else not owner) else None):
                known_devices.tell_ended(conn, row, now=now, actor=actor or (keeper.device_id if keeper else 'host'), actor_subject=subject)
        prune(conn, now)
    from vibe.account_signout_worker import notify_committed
    notify_committed()
    if retired_channel_devices is not None:
        retired_channel_devices.update(row['device_id'] for row in retired)
    selection = {'open_source': open_source} if open_source is not None else {}
    deferred = device_health_registry.finish_pending(get_cached_sqlite_engine(), pending, **selection)
    return ids, visible_count, results, deferred
