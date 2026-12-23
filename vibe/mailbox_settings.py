"""Owner-only Web side of the mailbox switch and replacement decision."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
from uuid import uuid4

from sqlalchemy.engine import Engine

from config.v2_config import V2Config, config_file_lock
from core import mail_state
from core.mail_state import Decision, Observation, digest
from storage.agent_session_rows import reserve_write_lock
from storage.db import _is_sqlite_busy, retry_sqlite_write
from storage.device_registry import pairing_retired
from storage.models import state_meta
from storage.state_switches import _enabled
from vibe import avault_authorization, internal_client, mail_identity as identity
from vibe.authorization import AuthorizationContext, InstanceAuthorizationError, require_room_owner
from vibe.binding_admission import reset_in_progress
from vibe.sse_broker import broker

_LATER = ({"error": "later"}, 503)


def _switch(engine, context, enabled):
    require_room_owner(context)
    with config_file_lock(), engine.begin() as conn:
        if context.is_remote:
            cloud = V2Config.read_network(recover=False).remote_access.vibe_cloud
            if not cloud.instance_id or context.instance_id != cloud.instance_id:
                raise InstanceAuthorizationError("owner")
        if enabled is not None:
            reserve_write_lock(conn)
        row = conn.execute(mail_state.SWITCH_ROW).first()
        was_on = bool(row and _enabled(row.value_json))
        if enabled is None or was_on == enabled:
            return was_on, False
        if reset_in_progress():
            return None, False
        # A unique generation also fences Off/On in the same clock tick.
        mail_state.save(conn, mail_state.SWITCH, {"enabled": enabled, "generation": uuid4().hex})
        if not enabled:
            try:
                job = mail_state.read(conn)
            except (TypeError, ValueError, RecursionError):
                # Off must still be available after a downgrade or a damaged
                # journal. Directory reconciliation does not need a decision.
                job = None
            if not job or not job.working or job.phase == "asked":
                conn.execute(state_meta.delete().filter_by(key=mail_state.JOURNAL))
        return enabled, True


def _answer(enabled, line=None, *, seen=None, working=False, result=None):
    return dict(enabled=enabled, line=line, seen=seen, working=working, result=result), 200


def _resolve(engine, context, view, seen, *, consume):
    require_room_owner(context)
    post = seen is not None
    with config_file_lock():
        config = V2Config.load(recover=False)
        cloud = config.remote_access.vibe_cloud
        if context.is_remote and (not cloud.instance_id or context.instance_id != cloud.instance_id):
            raise InstanceAuthorizationError("owner")
        if reset_in_progress():
            return _LATER, False
        managed = cloud.instance_kind == "organization"
        paired = cloud.is_runtime_paired()
        try:
            scope = identity._scope(config) if cloud.runtime_credentials() else None
        except (ValueError, identity.MailIdentityUnavailableError):
            scope = None
        pairing = digest(asdict(scope)) if scope else None
        with engine.begin() as conn:
            if post:
                reserve_write_lock(conn)
            row = conn.execute(mail_state.SWITCH_ROW).first()
            if not row or not _enabled(row.value_json):
                return (({}, 409) if post else _answer(False)), False
            if not scope:
                line = "not_offered" if managed else "pair"
                if paired:
                    line = "allow" if avault_authorization.authorization_required() else None
                return (({}, 409) if post else _answer(True, line)), False
            if pairing_retired(conn, binding=scope.device_binding, epoch=scope.pairing_epoch):
                return (({}, 409) if post else _answer(True)), False
            job = mail_state.read(conn)
            if job and job.pairing != pairing:
                job = None
            if post and job and job.seen == seen:
                return ({}, 202), False
            if view is None:
                if post:
                    return _LATER, False
                if job and job.working and job.seen:
                    return _answer(True, job.line, working=True), False
                return _answer(True), False
            if view.pairing != pairing or view.version != digest(tuple(row)):
                view = Observation()
            if view.seen:
                try:
                    revision = identity.revision(scope, identity._read_file(damaged_ok=True))
                except (OSError, identity.MailIdentityUnavailableError):
                    revision = None
                if revision != view.revision:
                    view = Observation()
            if post:
                if ((job and job.working) or seen != view.seen or view.line not in ("key_gone", "letters_left")
                        or view.cause not in ("missing", "unreadable", "foreign", "orphan", "retired")):
                    return ({}, 409), False
                Decision.ask(view).save(conn)
                return ({}, 202), True
            line = "not_offered" if managed and view.line == "pair_again" else view.line
            if job and job.working and job.seen:
                if line not in ("allow", "pair_again", "not_offered", "unreadable"):
                    line = job.line
                return _answer(True, line, working=True), False
            result = None
            if job and consume and job.phase == "unchanged":
                reserve_write_lock(conn)
                if job == mail_state.read(conn) and row == conn.execute(mail_state.SWITCH_ROW).first():
                    replace(job, phase="done").save(conn)
                    result = "unchanged"
            if job and job.seen and view.seen == job.seen:
                line, view = None, Observation()
            return _answer(True, line, seen=view.seen, result=result), False


async def request_mailbox(engine: Engine, context: AuthorizationContext, *, enabled: bool | None = None,
                          seen: str | None = None):
    async def transaction(operation):
        return await asyncio.to_thread(retry_sqlite_write, operation)

    async def changed():
        broker.publish(mail_state.UPDATED, {})
        await asyncio.to_thread(internal_client.wake_mail_exchange)

    try:
        active, update = await transaction(lambda: _switch(engine, context, enabled))
        if update:
            await changed()
        if active is None:
            return _LATER
        if not active:
            return ({}, 409) if seen is not None else _answer(False)
        try:
            snapshot = await asyncio.wait_for(internal_client.mail_state(), timeout=2)
            view = Observation(**snapshot)
        except Exception:
            view = None
        answer, update = await transaction(lambda: _resolve(engine, context, view, seen, consume=enabled is None))
        if update:
            await changed()
        return answer
    except Exception as exc:
        if not _is_sqlite_busy(exc):
            raise
        return _LATER
