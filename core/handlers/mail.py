"""Named mail operations on the controller's store worker."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
from argparse import Namespace
from dataclasses import asdict
from time import monotonic as _monotonic
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.engine import Engine

from config.v2_config import V2Config
from core import mail, mail_box, mail_goes_up, mail_names
from core.citations import without_citation_markers
from core.mail import (
    MAX_HOPS,
    Address,
    MailError,
    MailStore,
    instance_label,
)

logger = logging.getLogger(__name__)

# Headroom above _SUBMIT_BUDGET so an exchange send plus IPC response finishes inside the CLI timeout.
_REMOTE_SEND_MARGIN_SECONDS = 10.0

# Known refusals before storage. Never forward a new code as a lost receipt.
_UNQUEUED = frozenset({
    "not_offered", "not_a_bot", "no_own_mailbox", "invalid_address", "outside_address", "not_a_friend", "no_text",
    "too_large", "reply_name_closed", "unproven_answer", "unread_answer", "hop_limit", "rate_limited", "blocked", "key_changed",
    "no_mailbox", "mailbox_full", "no_exchange", "not_paired", "pair_again", "later", "instance_access_forbidden", "too_many_waiting", "contact_blocked",
    "not_your_address",
    # With files.
    "too_many_files", "files_too_large", "no_such_file", "file_is_ours", "file_changed", "mentions", "ends_like_files", "no_room_for_files", "vault_too_old", "vault_silent",
    "takes_no_files", "files_off", "program_to_stranger", "no_room_here", "not_copied",
})


def _remote_queue_budget() -> float:
    from core.control_requests import EXECUTION_SECONDS, OPERATION_WAIT_SECONDS
    from core.mail_exchange import _SUBMIT_BUDGET

    # Up to ADMISSION_SECONDS of the client's timeout may already have elapsed before _execute runs.
    wait = OPERATION_WAIT_SECONDS["letter.send"] or 0.0
    return max(0.0, wait + EXECUTION_SECONDS - _SUBMIT_BUDGET - _REMOTE_SEND_MARGIN_SECONDS)


def _error_response(exc: Exception) -> dict:
    if isinstance(exc, MailError):
        details = dict(exc.details)
        if exc.retry_after is not None:
            details["retry_after"] = exc.retry_after
        if exc.hops is not None:
            details.update(hops=exc.hops, max_hops=MAX_HOPS)
        return {"schema_version": 1, "ok": False, "kind": "error", "code": exc.code, **details}
    if isinstance(exc, LookupError):
        return {"schema_version": 1, "ok": False, "kind": "error", "code": "not_found"}
    raise exc


def _no_exchange(to_addr: str) -> dict:
    return {
        "schema_version": 1,
        "ok": False,
        "kind": "error",
        "code": "no_exchange",
        "outcome": "no_exchange",
        "to_addr": to_addr,
    }


def _admitted(store, session_id):
    """The pairing, if this caller has a mailbox to write from."""
    from vibe.mailboxes import availability
    authority = mail_box.manager()
    with store.engine.connect() as conn:
        if not mail_names.letters_released(conn):
            raise MailError("not_offered")
    try:
        config = store.config or V2Config.load(recover=False, persist_migrations=False)
    except (OSError, ValueError):
        raise MailError("not_paired") from None
    if reason := availability(authority, config):
        raise MailError(reason)
    return config, store.require_writer(session_id)


def _numbered(store, config, bot, name, label, answer):
    target = Address(name, label)
    with store._connection(history=True) as conn:
        if label in (instance_label(config), "local"):
            local = mail_names.recipient(conn, name)
            raise MailError("this_avibe", bot=local, own=local == bot)
        parent = mail_box.parent(conn, bot, f"{name}@{label}", answer) if answer else None
    return target, parent, answer


_ORDINARY_WAIT = 25.0


def _topic(store, sid, begun) -> tuple[str | None, str | None]:
    """The topic where its user spoke last in the Turn that writes, so where he waits: should he be asked, the card stands there.
    And the same as the partner reads it. Looked up here, while it is known who calls."""
    from storage import rooms
    from storage.resource_access_service import resolve_resource_access_context

    reader = resolve_resource_access_context()
    with store._connection(history=True) as conn:
        topic = rooms.card_topic_unnamed(conn, reader, sid, begun)
        return topic, rooms.card_stands_in(conn, reader, sid, topic)


def _send_ordinary(exchange, store, config, sid, address, answer, args, place=(None, None), *, queued_at=None, queue_budget=None):
    """Kept here first, then its own lane takes it. Most are out within seconds, so that is waited for."""
    from core import mail_sending

    if exchange is None or (queued_at is not None and _monotonic() - queued_at >= queue_budget):
        return dict(ok=False, code="no_exchange", address=address)
    told: dict = {}
    try:
        uid = mail_sending.write(store, config, sid, address, args.message, subject=getattr(args, "subject", None),
                                 files=getattr(args, "files", None) or (), answers=answer, topic=place[0], sends_as=getattr(args, "sends_as", None),
                                 folder=getattr(args, "folder", None) or "", told=told)
    except (MailError, LookupError) as exc:
        reply = _error_response(exc)
        if answer and reply["code"] == "not_found":
            reply["code"] = "wrong_answer"
        return {**reply, "address": address, **(dict(number=answer) if answer else {})}
    # Two at a time wait, as for a friend's receipt: the letters between Avibes go through the same few workers.
    slot = exchange._receipt_waits.acquire(blocking=False)
    until = _monotonic() + (_ORDINARY_WAIT if slot else 0)
    try:
        while True:
            with store._connection(history=True) as conn:
                number, state, reason, attempted, bot, known = conn.execute(mail_sending.standing(uid)).one()
            if state != "waiting" or known in ("uncertain", "asks") or _monotonic() >= until or exchange.stop.wait(.25):
                break
    finally:
        if slot:
            exchange._receipt_waits.release()
    fields = dict(address=address, number=number, ordinary=True, **told)
    if state == "failed":
        store.acknowledge_failure(bot, sid, uid)  # He reads it right here.
        return dict(ok=False, code=reason, **fields)
    if known == "asks":
        return dict(ok=True, outcome="asks", why=reason, stands_in=place[1], **fields, **(dict(answers=answer) if answer else {}))
    return dict(ok=True, outcome=state, **fields, **(dict(answers=answer) if answer else {}), **(dict(attempted_at=attempted) if attempted else {}))


def _packed(store, config, args):
    """The files of a letter, looked at and set down before the letter is written. None: it has none."""
    files = getattr(args, "files", None)
    return mail_goes_up.pack(store, config, files, args.message, getattr(args, "folder", None) or "") if files else (None, args.message, {})


def _send_numbered(exchange, store, sid, target, body, parent, answer, place=lambda: (None, None), sends_as=None, packed=None, *, queued_at=None, queue_budget=None):
    # Runs on the mail-send worker, including the read after the exchange commit.
    address = str(target)
    if exchange is None or (queued_at is not None and _monotonic() - queued_at >= queue_budget):
        return dict(ok=False, code="no_exchange", avibe=target.label, address=address.removesuffix(mail._SUFFIX))
    uid = parcel = None
    beside: dict = {}
    try:
        if packed:
            parcel, body, beside = packed()
        result = exchange.send(sid, target, "", body, reply_to=parent, topic=lambda: place()[0], sends_as=sends_as, **(dict(parcel=parcel) if parcel else {}))
    except (MailError, LookupError) as exc:
        reply = _error_response(exc)
        code = reply["code"]
    else:
        code = result.outcome.value
        uid = result.row_id or result.letter_id
        address = result.to_addr or address
        reply = {}
        if result.answers_quiet:
            reply["answers_quiet"] = True
        if result.stranger:
            reply["stranger"] = True
        if code == "waiting":
            reply["attempted_at"] = result.attempted_at
    address = address.removesuffix(mail._SUFFIX)
    fields = dict(address=address)
    if parcel and not uid and (stands := mail_goes_up.unpack(store, parcel.uid)):  # It is written, and only the answer was lost on the way.
        uid, code = parcel.uid, stands if stands == "files" else "unknown"
    if parcel and uid:
        size = sum(source.size for source in parcel.sources)
        fields.update(beside, files=len(parcel.sources), size=size, stay=size > mail_goes_up.COPIED)
    if uid:
        try:
            with store._connection(history=True) as conn:
                bot = mail._sender(conn, sid)
                receipt = mail.numbered(bot, False).where(mail.letters.c.id == uid)
                number = conn.scalar(receipt.with_only_columns(mail.mail_numbers.c.number))
                if parcel:
                    fields["programs"] = mail_goes_up.programs(conn, uid, parcel.names)
        except (MailError, SQLAlchemyError):
            number = None
        if number is None:
            # The exchange may have committed. Never turn a lost receipt into a refusal.
            return dict(ok=True, outcome="unknown", **fields)
        fields["number"] = number
    elif code == "mailbox_disabled":
        return _error_response(MailError("not_offered"))
    elif answer and code in ("not_found", "reply_address"):
        return dict(ok=False, code="wrong_answer", address=address, number=answer)
    elif code not in _UNQUEUED:
        code = "no_exchange"
    if code not in ("accepted", "taken", "waiting", "files", "asks", "not_confirmed", "unknown"):
        if answer and code == "unread_answer":
            return dict(ok=False, code=code, address=address, number=answer)
        for key in ("hops", "max_hops", "retry_after", "name", "names", "stranger", "limit", "places", "left"):
            if key in reply:
                fields[key] = reply[key]
        return dict(ok=False, code=code, avibe=target.label, **fields)
    if answer:
        fields["answers"] = answer
    if code == "asks":
        return dict(ok=True, outcome=code, why="asks_stranger", stands_in=place()[1], **fields)
    for key in ("attempted_at", "answers_quiet", "stranger"):
        if key in reply:
            fields[key] = reply[key]
    return dict(ok=True, outcome=code, **fields)


def _execute(
    store: MailStore,
    session_id: str,
    args: Namespace,
    *,
    exchange: Any = None,
    defer_remote: bool = False,
    send_executor: Any = None,
    begun: str | None = None,
):
    verb = args.mail_command
    if verb in ("propose", "retract"):
        from vibe.mail_friends import propose
        topic = None
        if verb == "propose":
            try:
                topic = _topic(store, session_id, begun)[0]
            except Exception as exc:  # The card then stands in the partner's main chat. The proposal is what counts.
                logger.warning("The topic for a proposal: %s", type(exc).__name__)
        return propose(store, session_id, args, topic=topic)
    if verb == "letter":
        args.message = without_citation_markers(args.message)
        try:
            config, bot = _admitted(store, session_id)
            name, label, answer = mail_box.parse(args.address)
            if "." in label:
                deliver = functools.partial(_send_ordinary, exchange, store, config, session_id, f"{name}@{label}", answer, args, _topic(store, session_id, begun))
                return _submit(deliver, f"{name}@{label}", defer_remote, send_executor)
            files = getattr(args, "files", None)
            if getattr(args, "subject", None) or files and not (mail_goes_up.OPEN and all(isinstance(each, dict) for each in files)):
                raise MailError("only_ordinary")
            target, parent, answer = _numbered(store, config, bot, name, label, answer)
        except MailError as exc:
            if exc.code == "mailbox_disabled":
                return _error_response(MailError("not_offered"))
            address = args.address.partition("/")[0]
            return {**_error_response(exc), "address": address, "avibe": address.partition("@")[2].removesuffix(mail._SUFFIX)}
        # Only a letter to an Avibe that is no friend gets a card. All others go their way without this, as whoever calls is known only here.
        place = functools.cache(functools.partial(contextvars.copy_context().run, _topic, store, session_id, begun))
        packed = functools.partial(contextvars.copy_context().run, _packed, store, config, args) if files else None
        deliver = functools.partial(_send_numbered, exchange, store, session_id, target, args.message, parent, answer, place, getattr(args, "sends_as", None), packed)
        return _submit(deliver, str(target), defer_remote, send_executor)
    if verb not in ("log", "purge"):
        raise MailError("invalid_arguments")
    authority = mail_box.history_manager()
    try:
        config = store.config or V2Config.load(recover=False, persist_migrations=False)
    except FileNotFoundError:
        config = None
    except Exception:
        # Fail closed on unreadable/corrupt config (never treat it as unpaired Personal).
        raise MailError("later") from None
    cloud = config.remote_access.vibe_cloud if config else None
    if authority.is_remote and (not cloud or not cloud.instance_id or authority.instance_id != cloud.instance_id):
        from vibe.authorization import InstanceAuthorizationError
        raise InstanceAuthorizationError("owner")
    is_org = (cloud is not None and cloud.instance_kind == "organization") or authority.instance_kind == "organization"
    is_true_owner = authority.is_instance_owner and (
        not authority.is_remote or authority.instance_access_source == "owner"
    )
    if is_org and not is_true_owner:
        raise MailError("not_offered")
    store.caller(session_id, owner=True, history=True)
    if verb == "purge":
        # The argument decoder validates types, not argparse's required flags.
        if not args.yes or args.older_than <= 0:
            raise MailError("invalid_arguments")
        try:
            return {"deleted": store.purge(args.older_than)}
        except OverflowError:
            raise MailError("invalid_arguments") from None
    if not 0 <= args.limit < 2**63:
        raise MailError("invalid_arguments")
    rows = store.log(bot=args.bot, limit=args.limit, full=args.full)
    return {"letters": [asdict(row) for row in rows]}


def _submit(deliver, address, defer_remote, send_executor):
    if not defer_remote:
        return deliver()
    # Acquire the pool on the worker; _finish runs on the controller loop.
    executor = send_executor() if callable(send_executor) else send_executor
    if executor is None:
        return _no_exchange(address)
    job = functools.partial(deliver, queued_at=_monotonic(), queue_budget=_remote_queue_budget())

    async def _finish():
        try:
            future = asyncio.get_running_loop().run_in_executor(executor, contextvars.copy_context().run, job)
        except RuntimeError:
            return _no_exchange(address)
        return await future

    return _finish


def execute_mail(
    engine: Engine,
    session_id: str,
    args: Namespace,
    *,
    exchange: Any = None,
    defer_remote: bool = False,
    send_executor: Any = None,
    begun: str | None = None,
):
    try:
        result = _execute(
            MailStore(engine),
            session_id,
            args,
            exchange=exchange,
            defer_remote=defer_remote,
            send_executor=send_executor,
            begun=begun,
        )
    except (MailError, LookupError) as exc:
        return _error_response(exc)
    if callable(result):
        return result
    if "schema_version" in result or args.mail_command == "letter":
        return result
    return {"schema_version": 1, "ok": True, "kind": f"mail.{args.mail_command}", **result}
