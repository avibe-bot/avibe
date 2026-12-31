"""Typed Surface links in the device registry's serialized writer and retirement fence."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from config.v2_config import V2Config
from core import surface_v1 as wire
from storage import device_channel_registry as registry, device_registry
from storage.agent_session_rows import visible_bot_session_agent_id
from storage.db import get_cached_sqlite_engine
from storage.migrations import DatabaseDiskFullError, UnsafeDefaultStateMigrationError
from storage.models import (
    agents,
    device_surface_credentials as credentials,
    device_surface_invitations as invitations,
    device_surface_links as links,
    device_surface_requests as requests,
    state_meta,
)
from storage.registry_binding import IncompatibleDatabaseRevisionError
from vibe.account_session_revoke import pairing_epoch
from vibe import desktop_local_instance
from vibe.network_position import BindingState, binding_state
from vibe.system_secrets import remote_config_lock

_INSTANCE = "device_surface.instance.v1"
_LOCAL_EPOCH = "device_surface.local_epoch.v1"
_LOCAL_OWNER = "local:owner"


@dataclass(frozen=True)
class Link:
    surface_id: str
    owner_subject: str
    instance_id: str
    pairing_epoch: str
    kind: str
    display_name: str
    bot: str
    bot_agent_id: str
    generation: int
    manifest: dict

    def public(self) -> dict:
        return {"surface_id": self.surface_id, "kind": self.kind, "display_name": self.display_name,
                "target": wire.target(self.bot), "manifest": wire.manifest()}


@contextmanager
def _storage_errors():
    from core.mobile_health_contract import ChannelRegistryUnavailable

    try:
        yield
    except (OSError, ValueError, SQLAlchemyError, sqlite3.Error, ChannelRegistryUnavailable,
            IncompatibleDatabaseRevisionError, UnsafeDefaultStateMigrationError,
            DatabaseDiskFullError, desktop_local_instance.LocalInstanceError):
        # DB exceptions may contain SQL parameters. The caller only receives a fixed code.
        raise wire.SurfaceError("surface_registry_unavailable", 503) from None


def retire_local_epoch(conn) -> None:
    # Inside the existing binding-retirement transaction. Preserves the installation ID.
    conn.execute(state_meta.delete().where(state_meta.c.key == _LOCAL_EPOCH))


def _meta(conn, key, *, create: bool, now: int) -> str | None:
    raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == key))
    if raw is not None:
        value = json.loads(raw)
        if not registry.usable_epoch(value):
            raise ValueError("invalid Surface registry anchor")
        return value
    if create:
        value = uuid4().hex
        conn.execute(state_meta.insert().values(key=key, value_json=json.dumps(value), updated_at=str(now)))
        return value
    return None


def _owner(conn, now: int, *, create: bool) -> registry.Owner | None:
    try:
        config = V2Config.read_network(recover=False)
    except FileNotFoundError:
        config = V2Config.default()
    state = binding_state(config)
    if state is BindingState.UNAVAILABLE:
        raise wire.SurfaceError("surface_registry_unavailable", 503)
    if state is BindingState.BOUND:
        from vibe.remote_access import device_binding

        epoch = pairing_epoch(config)
        if not epoch:
            raise wire.SurfaceError("surface_registry_unavailable", 503)
        # Older reset writers persisted only the registry-binding tombstone.
        # Both exact keys must fence a restored config after an upgrade.
        if device_registry.pairing_retired(conn, binding=device_binding(config), epoch=epoch):
            raise wire.SurfaceError("surface_unauthorized", 401)
    else:
        epoch = _meta(conn, _LOCAL_EPOCH, create=create, now=now)
    instance = _meta(conn, _INSTANCE, create=create, now=now)
    return registry.Owner(instance, instance, _LOCAL_OWNER, epoch) if instance and epoch else None


def _scope(owner: registry.Owner) -> dict:
    return {"instance_id": owner.instance, "pairing_epoch": owner.pairing_epoch, "owner_subject": owner.subject}


@contextmanager
def _write(*, create: bool = False):
    with _storage_errors(), remote_config_lock(), registry.settings_writer() as conn:
        now = int(time.time())
        yield conn, _owner(conn, now, create=create), now


def _registered_bot(conn, bot: str) -> str | None:
    from storage.agent_session_rows import bot_session_id_for_handle

    return visible_bot_session_agent_id(conn, bot_session_id_for_handle(conn, bot))


def _used_credential(conn, digest: str) -> bool:
    return conn.scalar(select(credentials.c.digest).where(credentials.c.digest == digest)) is not None


def _issue(conn, owner, now, *, surface_id, generation, kind, display_name, bot, bot_agent_id, credential_digest):
    conn.execute(invitations.delete().where(invitations.c.expires_at <= now))
    pending = conn.scalar(select(invitations.c.digest).where(invitations.c.credential_digest == credential_digest))
    if pending is not None or _used_credential(conn, credential_digest):
        raise wire.SurfaceError("credential_already_used", 409)
    if conn.scalar(select(func.count()).select_from(invitations)) >= wire.MAX_INVITATIONS:
        raise wire.SurfaceError("invitation_limit", 429)
    code = secrets.token_urlsafe(32)
    expires = now + wire.INVITATION_TTL
    conn.execute(invitations.insert().values(
        digest=registry.digest(code), credential_digest=credential_digest, **_scope(owner),
        surface_id=surface_id, generation=generation, kind=kind, display_name=display_name,
        bot=bot, bot_agent_id=bot_agent_id, expires_at=expires,
    ))
    return {"code": code, "expires_at": expires}


def issue(kind: str, display_name: str, bot: str, digest: str) -> dict:
    with _write(create=True) as (conn, owner, now):
        bot_agent_id = _registered_bot(conn, bot)
        if bot_agent_id is None:
            raise wire.SurfaceError("bot_unavailable", 409)
        return _issue(conn, owner, now, surface_id="sf_" + uuid4().hex, generation=0,
                      kind=kind, display_name=display_name, bot=bot, bot_agent_id=bot_agent_id,
                      credential_digest=digest)


def _get_link(conn, owner, surface_id):
    if owner is not None:
        return conn.execute(select(links).filter_by(surface_id=surface_id, **_scope(owner))).mappings().one_or_none()
    return None


def issue_rotation(surface_id: str, digest: str) -> dict:
    with _write() as (conn, owner, now):
        row = _get_link(conn, owner, surface_id)
        if row is None or row["revoked_at"] is not None:
            raise wire.SurfaceError("surface_not_found", 404)
        return _issue(conn, owner, now, surface_id=surface_id, generation=row["generation"],
                      kind=row["kind"], display_name=row["display_name"], bot=row["bot"],
                      bot_agent_id=row["bot_agent_id"], credential_digest=digest)


def _link(row) -> Link:
    try:
        manifest = json.loads(row["manifest"])
        compatible = (isinstance(manifest, dict) and manifest.get("protocol") == wire.PROTOCOL
                      and manifest.get("credential_policy") == wire.CREDENTIAL_POLICY
                      and type(manifest.get("credential_generation")) is int
                      and manifest["credential_generation"] == row["generation"])
    except (TypeError, ValueError, RecursionError):
        compatible = False
    if not compatible:
        raise wire.SurfaceError("surface_unauthorized", 401)
    installation = desktop_local_instance._installation_id()
    if not installation or manifest.get("installation_id") != installation:
        raise wire.SurfaceError("surface_unauthorized", 401)
    return Link(row["surface_id"], row["owner_subject"], row["instance_id"], row["pairing_epoch"],
                row["kind"], row["display_name"], row["bot"], row["bot_agent_id"], row["generation"], manifest)


def _credential_manifest(generation: int) -> str:
    # Old writers can rotate a link but cannot inherit this policy generation.
    return json.dumps({"protocol": wire.PROTOCOL, "credential_policy": wire.CREDENTIAL_POLICY,
                       "credential_generation": generation,
                       "installation_id": desktop_local_instance.ensure_installation_id()})


def _pending_invitation(conn, code_digest: str, digest: str, now: int):
    row = conn.execute(select(invitations).where(
        invitations.c.digest == code_digest, invitations.c.expires_at > now,
    )).mappings().one_or_none()
    if row is None or not hmac.compare_digest(row["credential_digest"], digest):
        raise wire.SurfaceError("invalid_invitation", 401)
    return row


def precheck_redeem(code: str, digest: str) -> str:
    """Refuse guesses without taking the config lock or reserving the writer."""
    code_digest = registry.digest(code)
    with _storage_errors(), get_cached_sqlite_engine(read_only=True).connect() as conn:
        _pending_invitation(conn, code_digest, digest, int(time.time()))
    return code_digest


def redeem(code_digest: str, digest: str) -> Link:
    with _write() as (conn, owner, now):
        if owner is None:
            raise wire.SurfaceError("invalid_invitation", 401)
        invitation = _pending_invitation(conn, code_digest, digest, now)
        if any(invitation[key] != value for key, value in _scope(owner).items()) or _used_credential(conn, digest):
            raise wire.SurfaceError("invalid_invitation", 401)
        surface_id = invitation["surface_id"]
        generation = invitation["generation"]
        if _registered_bot(conn, invitation["bot"]) != invitation["bot_agent_id"]:
            raise wire.SurfaceError("invalid_invitation", 401)
        if generation:
            row = _get_link(conn, owner, surface_id)
            if row is None or row["revoked_at"] is not None or row["generation"] != generation:
                raise wire.SurfaceError("invalid_invitation", 401)
            conn.execute(links.update().where(links.c.surface_id == surface_id)
                         .values(generation=generation + 1, last_seen=now,
                                 manifest=_credential_manifest(generation + 1)))
        else:
            conn.execute(links.insert().values(
                surface_id=surface_id, **_scope(owner), kind=invitation["kind"],
                display_name=invitation["display_name"], bot=invitation["bot"],
                bot_agent_id=invitation["bot_agent_id"], generation=1, created_at=now,
                last_seen=now, manifest=_credential_manifest(1),
            ))
        conn.execute(credentials.insert().values(digest=digest, surface_id=surface_id, generation=generation + 1))
        conn.execute(invitations.delete().where(invitations.c.surface_id == surface_id))
        return _link(_get_link(conn, owner, surface_id))


def revoke(surface_id: str) -> dict:
    with _write() as (conn, owner, now):
        row = _get_link(conn, owner, surface_id)
        if row is None:
            raise wire.SurfaceError("surface_not_found", 404)
        revoked_at = row["revoked_at"]
        if revoked_at is None:
            revoked_at = now
            conn.execute(links.update().where(links.c.surface_id == surface_id).values(revoked_at=now))
            conn.execute(invitations.delete().where(invitations.c.surface_id == surface_id))
        return {"surface_id": surface_id, "revoked_at": revoked_at}


def _usable(conn, row, generation, now) -> bool:
    if row is None or row["revoked_at"] is not None or row["generation"] != generation:
        return False
    cutoff = registry.idle_cutoff(row["last_seen"], now)
    return cutoff is not None and cutoff > now and _registered_bot(conn, row["bot"]) == row["bot_agent_id"]


def authenticate(bearer: str) -> Link:
    with _storage_errors(), get_cached_sqlite_engine(read_only=True).connect() as conn:
        now = int(time.time())
        credential = conn.execute(select(credentials).filter_by(digest=registry.digest(bearer))).mappings().one_or_none()
        if credential is not None:
            owner = _owner(conn, now, create=False)
            row = _get_link(conn, owner, credential["surface_id"])
            if _usable(conn, row, credential["generation"], now):
                return _link(row)
    raise wire.SurfaceError("surface_unauthorized", 401)


def check(link: Link, *, touch: bool = False) -> None:
    if touch:
        with _write() as (conn, owner, now):
            _check(conn, owner, link, now)
            _touch(conn, link, now)
    else:
        with _storage_errors(), get_cached_sqlite_engine(read_only=True).connect() as conn:
            now = int(time.time())
            _check(conn, _owner(conn, now, create=False), link, now)


def record_open(link: Link) -> str:
    """Record activity and load the current presentation name of the bound Bot."""
    with _write() as (conn, owner, now):
        _check(conn, owner, link, now)
        display_name = current_display_name(conn, link)
        _touch(conn, link, now)
        return display_name


def current_display_name(conn, link: Link, *, language: str = "en") -> str:
    """Resolve presentation without changing the stable routing identity."""
    from core.bots import bot_display_name
    from core.vibe_agents import VibeAgentStore

    agent = conn.execute(select(agents).where(agents.c.id == link.bot_agent_id)).mappings().one()
    display_name = bot_display_name(VibeAgentStore._from_row(agent), language)
    if not display_name:
        raise wire.SurfaceError("bot_unavailable", 409)
    return display_name


def _touch(conn, link: Link, now: int) -> None:
    conn.execute(links.update().where(links.c.surface_id == link.surface_id).values(last_seen=now))


def _check(conn, owner, link, now) -> None:
    row = _get_link(conn, owner, link.surface_id)
    if not _usable(conn, row, link.generation, now):
        raise wire.SurfaceError("surface_unauthorized", 401)
    _link(row)


@dataclass(frozen=True)
class RequestClaim:
    created: bool
    delivery_id: str | None = None
    turn_id: str | None = None


@contextmanager
def request_reader(link: Link):
    """Validate a link in a consistent read snapshot without taking the writer."""
    with _storage_errors(), get_cached_sqlite_engine(read_only=True).connect() as conn:
        conn.exec_driver_sql("BEGIN")
        now = int(time.time())
        _check(conn, _owner(conn, now, create=False), link, now)
        yield conn


@contextmanager
def request_transaction(link: Link):
    """Revalidate the link under the writer used to claim a request and attach its Delivery."""
    with _write() as (conn, owner, now):
        _check(conn, owner, link, now)
        yield conn


def claim_request(conn, link: Link, request_id: str, *, target: dict, payload: dict) -> RequestClaim:
    """Claim normalized semantics inside request_transaction, before any executable work.

    The caller supplies the resolved target and normalized input, including the input type.
    The stable Surface ID scopes replay across connections and credential rotations.
    """
    if not isinstance(request_id, str) or not wire.REQUEST_ID.fullmatch(request_id):
        raise wire.SurfaceError("invalid_request_id")
    identity = json.dumps([link.bot_agent_id, target, payload], sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, allow_nan=False).encode("utf-8")
    digest = hashlib.sha256(identity).hexdigest()
    key = {"surface_id": link.surface_id, "request_id": request_id}
    existing = conn.execute(select(requests).filter_by(**key)).mappings().one_or_none()
    if existing is not None:
        if not hmac.compare_digest(existing["payload_digest"], digest):
            raise wire.SurfaceError("request_conflict", 409)
        return RequestClaim(False, existing["delivery_id"], existing["turn_id"])
    conn.execute(requests.insert().values(**key, payload_digest=digest, created_at=int(time.time())))
    return RequestClaim(True)
