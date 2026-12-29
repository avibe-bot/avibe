"""Owner-only local mailbox settings. No custody operations, and one question to avibe.bot: whether it carries letters for this Avibe."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import BoundedSemaphore
from time import monotonic, sleep

from config.v2_config import V2Config
from core import mail, mail_handover, mail_names, mail_sending
from core.inbox_events import publish_mailboxes_updated
from core.mail import instance_label
from core.mail_exchange_work import registration_known
from core.mail_names import letters_released
from storage.agent_session_rows import reserve_write_lock
from storage.db import _is_sqlite_busy, retry_sqlite_write
from vibe.account_session_revoke import pairing_epoch_for_identity
from vibe.authorization import (
    AuthorizationContext, InstanceAuthorizationError, current_invocation_authority, require_room_owner,
)
from vibe.binding_admission import reset_in_progress
from vibe.system_secrets import remote_config_lock as config_file_lock, resolve_remote_access


def authorize(context: AuthorizationContext, local: bool, headers) -> None:
    require_room_owner(context)
    if (not (context.is_remote or local) or current_invocation_authority() is not None
            or any(key in headers for key in ("X-Avibe-Delegated-Caller", "X-Vibe-Delegated-Change",
                                              "X-Avibe-Session-Id", "X-Vibe-Session-Id", "X-Session-Id",
                                              "X-Avibe-Session", "X-Vibe-Session", "X-Vibe-Show-Token"))):
        raise InstanceAuthorizationError("owner")


def availability(context: AuthorizationContext, config: V2Config | None) -> str | None:
    cloud = config.remote_access.vibe_cloud if config else None
    if context.is_remote and (not cloud or not cloud.instance_id or context.instance_id != cloud.instance_id):
        raise InstanceAuthorizationError("owner")
    if not cloud or not cloud.is_runtime_paired():
        return "not_paired"
    if cloud.instance_kind == "organization" or (context.is_remote and context.instance_kind == "organization"):
        return "not_offered"
    if instance_label(config) == "local":
        return "pair_again"
    if reset_in_progress():
        return "later"
    return None


def _released(conn):
    if not letters_released(conn):
        raise mail_names.Refused("not_offered")


def owner_config(context: AuthorizationContext) -> V2Config:
    try:
        config = V2Config.load(recover=False, persist_migrations=False)
    except FileNotFoundError:
        raise mail_names.Refused("not_paired") from None
    except (ValueError, OSError):
        raise mail_names.Refused("later", 503) from None
    if error := availability(context, config):
        raise mail_names.Refused(error)
    return config


@contextmanager
def owner_access(engine, context, *, write=False, history=False):
    if history:
        # No pool slot while waiting for config; no config lock while reading history.
        with engine.connect() as conn:
            _released(conn)
        with config_file_lock():
            config = owner_config(context)
        with engine.connect() as conn:
            _released(conn)
            yield conn, config
    else:
        with mail.transaction(engine, outer=config_file_lock()) as conn:
            _released(conn)
            if write:
                # Off takes no writer slot. Recheck under the reservation.
                reserve_write_lock(conn)
                _released(conn)
            yield conn, owner_config(context)


logger = logging.getLogger(__name__)
_dials = BoundedSemaphore(2)
_WAIT = 20.0  # Most are registered within ten seconds. With what was asked before it stays below what the page waits for an answer.


def _offered(engine, context) -> None:
    """Asked before a mailbox opens. Without letters at avibe.bot nobody could reach its address, and its card would say for ever that it is
    being registered. Only a clear no counts: where avibe.bot cannot be reached, the mailbox opens and is registered later."""
    from core.mail_relay import Failure, Relay, RelayError

    with owner_access(engine, context, history=True) as (_, config):
        cloud, status = resolve_remote_access(config)
        credentials = None if status.error else cloud.runtime_credentials()
    if not credentials:
        return  # The opening itself says why.
    try:
        relay = Relay(credentials, lambda: None, dial_slots=_dials)
        relay.deadline = monotonic() + 5
        relay.get()
    except ValueError:
        return  # An address or a number of an Avibe that is none.
    except RelayError as exc:
        if exc.code == Failure.ABSENT:
            raise mail_names.Refused("not_offered") from None


def request_mailbox(get_engine, context: AuthorizationContext, action: str, data: dict, *, ring=None) -> tuple[dict, int]:
    """Off-loop. Retry admission and the complete transaction, never its notification."""
    require_room_owner(context)
    was, address, again = [], "", False

    def attempt():
        nonlocal was, address, again
        reading = action in ("list", "suggest")
        with owner_access(get_engine(), context, write=not reading, history=reading) as (conn, config):
            if action == "suggest":
                return {"name": mail_names.suggest(conn, data["bot"])}
            if action == "list":
                cloud, status = resolve_remote_access(config)
                if status.error:
                    raise mail_names.Refused("later", 503)
                credentials = cloud.runtime_credentials()
                if not credentials:
                    raise mail_names.Refused("not_paired")
                bots = mail_names.list_mailboxes(conn, *credentials[:2])
                label = instance_label(config)
                strangers = dict(strangers=True) if mail_names.strangers_released(conn) else {}
                # Before avibe.bot has spoken, and unless it says otherwise, it comes in. `closed` is our own rollout.
                word = mail_names.outside_word(conn) if mail_names.outside_released(conn) else "closed"
                if word != "closed":
                    strangers["outside"] = word or "open"
                    sends = mail_names.sending_released(conn) and mail_sending.told(conn, pairing_epoch_for_identity(*credentials))
                    if sends is not None:  # Not said yet is no "no": the page then says neither.
                        strangers["sending"] = sends
                registering = any(bot["open"] for bot in bots) and not registration_known(conn, config, label)
                if why := mail_names.waits(conn):
                    strangers["waits"] = why
                return dict(available=True, avibe=label, bots=bots, **strangers, registering=registering)
            address = instance_label(config) + mail_names.address_suffix(conn)
            if action == "open" and isinstance(data, dict) and data.keys() == {"bot"} and not registration_known(conn, config, instance_label(config)):
                again = (result := mail_names.open_anew(conn, data["bot"])) is not None
            if action == "open" and not again:
                was = mail_names.as_it_was(conn, data["bot"]) if isinstance(data, dict) and isinstance(data.get("bot"), str) else []
            if not again:
                result = mail_names.edit(conn, action, data, label=address, told=False)
            if action == "open":
                mail_handover.opened(conn, config)
            return result

    def unavailable(reason):
        return {"available": False, "reason": reason, "avibe": None, "bots": []}, 200

    try:
        if action in ("list", "suggest"):
            return attempt(), 200
        if action == "open":
            _offered(get_engine(), context)
        result = retry_sqlite_write(attempt)
    except mail_names.Refused as exc:
        if action == "list":
            return unavailable(exc.body["error"])
        return exc.body, exc.status
    except Exception as exc:
        if not _is_sqlite_busy(exc):
            raise
        return unavailable("later") if action == "list" else ({"error": "later"}, 503)
    if ring is not None:
        try:
            ring.nudge(wake=True)
        except Exception:
            pass  # The edit is committed; neither wake is part of its result.
    status = 200
    if action == "open":
        try:
            registered = _registered(get_engine(), context)
            if why := retry_sqlite_write(lambda: _settle(get_engine(), context, data["bot"], None if again else was, address, registered)):
                result, status = {"error": "not_registered", "why": why}, 409
                if ring is not None:
                    ring.nudge(wake=True)  # Should it be registered at this very moment, avibe.bot is told to forget it.
        except mail_names.Refused as exc:  # Unpaired or switched off while he waited. Its card says that it still opens, and shows no address.
            result, status = exc.body, exc.status
        except Exception as exc:
            logger.warning("Mailbox: whether it is registered could not be settled: %s", type(exc).__name__)
            result, status = {"error": "later"}, 503
    publish_mailboxes_updated()
    return result, status


def _registered(engine, context) -> bool:
    """An address is shown only when it works. So the one who opens it waits here, with no lock and no connection held in between."""
    until = monotonic() + _WAIT
    while True:
        with owner_access(engine, context, history=True) as (conn, config):
            if registration_known(conn, config, instance_label(config)):
                return True
            why = mail_names.waits(conn, at_once=True)
        if why == "pair_again" or monotonic() >= until:  # That does not end by waiting.
            return False
        sleep(.3)


def _settle(engine, context, bot: str, was: list[dict] | None, address: str, registered: bool) -> str | None:
    """Its partner is told, or the opening is taken back whole and nothing goes on behind it. Then: why. Looked at once more under the lock.
    ``was`` None: an earlier version had left it half open, and has told the partner of it. So it is closed, and the partner is told that as well."""
    with owner_access(engine, context, write=True) as (conn, config):
        if not mail_names.writer(conn, bot):
            return None  # Closed again meanwhile, by himself.
        if registered or registration_known(conn, config, instance_label(config)):
            if was is not None:
                mail_names.opened(conn, bot, address)
            return None
        if was is None:
            mail_names.close_mailbox(conn, bot, datetime.now(timezone.utc))
        else:
            mail_names.take_back(conn, bot, was)
        return mail_names.waits(conn, at_once=True) or "later"
