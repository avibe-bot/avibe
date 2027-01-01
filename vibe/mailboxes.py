"""Local mailbox settings, for who manages the instance: a person at a page, never an Agent. No custody operations, and one question to avibe.bot: whether it carries letters for this Avibe."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from threading import BoundedSemaphore
from time import monotonic, sleep

from config.v2_config import V2Config
from core import mail, mail_handover, mail_names, mail_sending
from core.inbox_events import publish_mailboxes_updated
from core.mail import instance_label
from core.mail_exchange_work import registered, registration_known
from core.mail_names import letters_released
from storage.agent_session_rows import reserve_write_lock
from storage.db import _is_sqlite_busy, retry_sqlite_write
from vibe.account_session_revoke import pairing_epoch_for_identity
from vibe.authorization import (
    AuthorizationContext, InstanceAuthorizationError, current_invocation_authority, require_manager,
)
from vibe.binding_admission import reset_in_progress
from vibe.system_secrets import remote_config_lock as config_file_lock, request_credentials, resolve_remote_access


_mail_read_admitted_var: ContextVar[bool | None] = ContextVar("avibe_mail_read_admitted", default=None)


@contextmanager
def mail_read_admission(admitted: bool | None):
    """Carry a stream's captured human-mail admission decision across worker threads."""
    token = _mail_read_admitted_var.set(admitted)
    try:
        yield
    finally:
        _mail_read_admitted_var.reset(token)


def is_organization_instance(context: AuthorizationContext | None = None) -> bool:
    """True when the caller or this Avibe's configured pairing is an Organization instance.

    Fails closed on unreadable/corrupt config (only genuine ``FileNotFoundError`` is treated
    as an unpaired local Personal Avibe).
    """
    if context is not None and context.instance_kind == "organization":
        return True
    try:
        cloud = V2Config.read_network(recover=False).remote_access.vibe_cloud
    except FileNotFoundError:
        return False
    except Exception:
        logger.warning("Mailbox: failed to read network config for organization check; failing closed", exc_info=True)
        return True
    return cloud.instance_kind == "organization"


def can_read_letters(context: AuthorizationContext | None) -> bool:
    """True iff a human Personal manager may see letter metadata/previews on this path.

    Honors a stream's captured ``mail_read_admission`` ContextVar and the active HTTP
    request's ``g.mail_human_admitted`` decision (blocking Agent/delegated headers such as
    ``X-Avibe-Session-Id`` or ``X-Avibe-Delegated-Caller``), as well as ambient
    ``current_invocation_authority()``, explicit non-None authority, role/subject checks,
    and Organization exclusion.
    """
    if _mail_read_admitted_var.get() is False:
        return False
    from vibe.ui_compat import _g_var

    http_g = _g_var.get(None)
    if http_g is not None and getattr(http_g, "mail_human_admitted", None) is False:
        return False
    if current_invocation_authority() is not None:
        return False
    if context is None:
        return False
    try:
        require_manager(context)
    except InstanceAuthorizationError:
        return False
    return not is_organization_instance(context)


def authorize(context: AuthorizationContext, local: bool, headers) -> None:
    require_manager(context)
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
        credentials = None if status.error else request_credentials(cloud)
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
    require_manager(context)
    token = None

    def attempt():
        nonlocal token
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
                for bot in bots:  # On an Avibe whose key is known another partner's may still be on its way, as after a new name.
                    if bot["open"] and mail_names.opening(conn, bot["bot"]):
                        bot["registering"] = True
                label = instance_label(config)
                strangers = dict(strangers=True) if mail_names.strangers_released(conn) else {}
                # Before avibe.bot has spoken, and unless it says otherwise, it comes in. `closed` is our own rollout.
                word = mail_names.outside_word(conn) if mail_names.outside_released(conn) else "closed"
                if word != "closed":
                    strangers["outside"] = word or "open"
                    sends = mail_names.sending_released(conn) and mail_sending.told(conn, pairing_epoch_for_identity(*credentials))
                    if sends is not None:  # Not said yet is no "no": the page then says neither.
                        strangers["sending"] = sends
                registering = any(bot["open"] for bot in bots) and not registered(conn, config)
                if why := mail_names.waits(conn):
                    strangers["waits"] = why
                return dict(available=True, avibe=label, bots=bots, **strangers, registering=registering)
            address = instance_label(config) + mail_names.address_suffix(conn)
            if action != "open":
                return mail_names.edit(conn, action, data, label=address)
            result, was, taken = _again(conn, config, data)
            if result is None:
                bot, taken = (data.get(key) if isinstance(data, dict) and isinstance(data.get(key), str) else None for key in ("bot", "name"))
                was = mail_names.names_before(conn, bot, taken)  # Whatever is wrong with the rest, `edit` says it.
                result = mail_names.edit(conn, action, data, told=False)
            token = mail_names.begin_opening(conn, data["bot"], was, address, taken=taken)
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
            _wait(get_engine(), context, data["bot"], token)
            if why := retry_sqlite_write(lambda: _settle(get_engine(), context, data["bot"], token)):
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


def _again(conn, config, data) -> tuple[dict | None, list[dict] | None, str | None]:
    """Pressed once more where it is open here and avibe.bot does not know it: another window waits for it, the page was started anew while he waited, or
    an earlier version has left it like that. This press goes on with it. One that avibe.bot had known never comes this way, for it would be closed
    where the try fails."""
    if not isinstance(data, dict) or data.keys() != {"bot"} or not isinstance(data["bot"], str):
        return None, None, None
    begun = mail_names.opening(conn, data["bot"])
    if not begun and registered(conn, config):
        return None, None, None
    begun = begun or {}
    return mail_names.open_anew(conn, data["bot"]), begun.get("was"), begun.get("taken")


def _wait(engine, context, bot: str, token: str) -> None:
    """An address is shown only when it works. So the one who opens it waits here, with no lock and no connection held in between."""
    until = monotonic() + _WAIT
    while True:
        with owner_access(engine, context, history=True) as (conn, config):
            begun = mail_names.opening(conn, bot)
            if not begun or begun["token"] != token or registration_known(conn, config, instance_label(config)):
                return
            why = mail_names.waits(conn, at_once=True)
        if why in ("pair_again", "other_computer") or monotonic() >= until:  # Those do not end by waiting.
            return
        sleep(.3)


def _settle(engine, context, bot: str, token: str) -> str | None:
    """None: it is open, and its partner has been told, by us or by the service. Else why not, and then the opening is taken back whole and nothing goes
    on behind it. Whatever another press or he himself has made of it meanwhile is theirs."""
    with owner_access(engine, context, write=True) as (conn, config):
        known, begun = registration_known(conn, config, instance_label(config)), mail_names.opening(conn, bot)
        if begun and begun["token"] == token:
            if known:
                mail_names.opened(conn, bot)
                return None
            why = mail_names.waits(conn, at_once=True) or "later"
            mail_names.not_opened(conn, bot)
            return why
        if begun or not known or not mail_names.writer(conn, bot):
            raise mail_names.Refused("changed")
        return None
