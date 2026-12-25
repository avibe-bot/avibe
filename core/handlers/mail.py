"""Named mail operations on the controller's store worker."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import re
from argparse import Namespace
from dataclasses import asdict
from time import monotonic as _monotonic
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.engine import Engine

from config.v2_config import V2Config
from core import mail, mail_box, mail_names, mail_notice
from core.bots import is_valid_handle
from core.mail import (
    _LABEL,
    _SUFFIX,
    MAX_HOPS,
    MAX_SUBJECT_CHARS,
    READ_BATCH,
    Address,
    MailError,
    MailStore,
    instance_label,
)
from vibe.mail_cli import NON_ERROR_OUTCOMES

_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
# Headroom above _SUBMIT_BUDGET so an exchange send plus IPC response finishes inside the CLI timeout.
_REMOTE_SEND_MARGIN_SECONDS = 10.0


def _remote_queue_budget(verb: str) -> float:
    from core.control_requests import EXECUTION_SECONDS, OPERATION_WAIT_SECONDS
    from core.mail_exchange import _SUBMIT_BUDGET

    # Up to ADMISSION_SECONDS of the client's timeout may already have elapsed before _execute runs.
    wait = OPERATION_WAIT_SECONDS.get(f"mail.{verb}") or 0.0
    return max(0.0, wait + EXECUTION_SECONDS - _SUBMIT_BUDGET - _REMOTE_SEND_MARGIN_SECONDS)


def _resolve_send_target(to: str, current_label: str) -> tuple[str, Address | None]:
    """Classify ``--to`` as local (returns ``None``) or remote (returns ``Address``)."""
    if "@" in to:
        normalized = to.translate(_ASCII_LOWER)
        bot, _, domain = normalized.partition("@")
        label = domain.removesuffix(_SUFFIX)
        if not _LABEL.fullmatch(label):
            raise MailError("invalid_address")
        local = label in (current_label, "local")
        if not (local and is_valid_handle(bot)):
            try:
                mail_names.check_name(bot)
            except mail_names.Refused:
                raise MailError("invalid_address") from None
        # Local ownership is resolved under the same writer as delivery.
        address = Address(bot, label)
        return (str(address), None) if local else (normalized, address)
    if to.translate(_ASCII_LOWER).endswith(_SUFFIX):
        raise MailError("bare_avibe", to=to)
    return to, None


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


def _deliver_remote(
    exchange: Any,
    session_id: str,
    target: Address | None,
    fallback_to_addr: str,
    subject: str,
    body: str,
    reply_to: str | None,
    verb: str,
    *,
    queued_at: float | None = None,
    queue_budget: float | None = None,
) -> dict:
    if exchange is None:
        return _no_exchange(fallback_to_addr)
    if queued_at is not None and queue_budget is not None and _monotonic() - queued_at >= queue_budget:
        return _no_exchange(fallback_to_addr)
    try:
        outcome_result = exchange.send(session_id, target, subject, body, reply_to=reply_to)
    except (MailError, LookupError) as exc:
        return _error_response(exc)
    code = outcome_result.outcome.value
    letter_id = outcome_result.row_id or outcome_result.letter_id
    to_addr = getattr(outcome_result, "to_addr", None) or fallback_to_addr
    if code in NON_ERROR_OUTCOMES:
        payload = {"schema_version": 1, "ok": True, "kind": f"mail.{verb}", "outcome": code, "to_addr": to_addr}
        if getattr(outcome_result, "answers_quiet", False):
            payload["answers_quiet"] = True
        if code == "waiting":
            payload["attempted_at"] = getattr(outcome_result, "attempted_at", None)
        if letter_id:
            payload["id"] = letter_id
        return payload
    payload = {"schema_version": 1, "ok": False, "kind": "error", "code": code, "outcome": code, "to_addr": to_addr}
    if letter_id:
        payload["id"] = letter_id
    return payload


def _numbered(store, session_id, args):
    from vibe.mailboxes import availability
    authority = mail_box.owner()
    with store.engine.connect() as conn:
        if not mail_names.letters_released(conn):
            raise MailError("not_offered")
    try:
        config = store.config or V2Config.load(recover=False, persist_migrations=False)
    except (OSError, ValueError):
        raise MailError("not_paired") from None
    if reason := availability(authority, config):
        raise MailError(reason)
    bot = store.require_writer(session_id)
    name, label, answer = mail_box.parse(args.address)
    target = Address(name, label)
    with store._connection(history=True) as conn:
        if label in (instance_label(config), "local"):
            local = mail_names.recipient(conn, name)
            raise MailError("this_avibe", bot=local, own=local == bot)
        parent = mail_box.parent(conn, bot, f"{name}@{label}", answer) if answer else None
    return target, parent, answer


def _send_numbered(exchange, store, sid, target, body, parent, answer, **queue):
    # Runs on the mail-send worker, including the read after the exchange commit.
    reply = _deliver_remote(exchange, sid, target, str(target), "", body, parent, "send", **queue)
    address = reply.get("to_addr", str(target)).removesuffix(mail._SUFFIX)
    code = reply.get("outcome") or reply.get("code")
    fields = dict(address=address)
    if uid := reply.get("id"):
        try:
            with store._connection(history=True) as conn:
                bot = mail._sender(conn, sid)
                number = conn.scalar(select(mail.mail_numbers.c.number).join_from(
                    mail.mail_numbers, mail.letters, mail.letters.c.id == mail.mail_numbers.c.row_id,
                ).where(mail.letters.c.id == uid, mail.letters.c.route == "outgoing", mail.letters.c.from_bot == bot))
        except (MailError, SQLAlchemyError):
            number = None
        if number is None:
            # The exchange may have committed. Never turn a lost receipt into a refusal.
            return dict(ok=True, outcome="unknown", **fields)
        fields["number"] = number
    if code not in ("accepted", "taken", "waiting", "not_confirmed", "unknown"):
        if answer and code == "unread_answer":
            return dict(ok=False, code=code, address=address, number=answer)
        if answer and code in ("not_found", "reply_address"):
            return dict(ok=False, code="wrong_answer", address=address, number=answer)
        for key in ("hops", "max_hops", "retry_after", "name"):
            if key in reply:
                fields[key] = reply[key]
        return dict(ok=False, code=code, avibe=target.label, **fields)
    if answer:
        fields["answers"] = answer
    for key in ("attempted_at", "answers_quiet"):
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
):
    verb = args.mail_command
    if verb in ("propose", "retract"):
        from vibe.mail_friends import propose
        return propose(store, session_id, args)
    if verb == "letter":
        try:
            target, parent, answer = _numbered(store, session_id, args)
        except MailError as exc:
            if exc.code == "mailbox_disabled":
                return _error_response(MailError("not_offered"))
            address = args.address.partition("/")[0]
            return {**_error_response(exc), "address": address, "avibe": address.partition("@")[2].removesuffix(mail._SUFFIX)}
        deliver = functools.partial(_send_numbered, exchange, store, session_id, target, args.message, parent, answer)
        return _submit(deliver, str(target), "send", defer_remote, send_executor)
    if verb == "addresses":
        return {"addresses": store.addresses(session_id)}
    if verb in ("send", "reply"):
        bot = store.require_writer(session_id)
    else:
        bot = store.caller(session_id, owner=verb in {"log", "purge"}, history=True)
    if verb == "purge":
        # The argument decoder validates types, not argparse's required flags.
        if not args.yes or args.older_than <= 0:
            raise MailError("invalid_arguments")
        try:
            return {"deleted": store.purge(args.older_than)}
        except OverflowError:
            raise MailError("invalid_arguments") from None
    if verb in {"log", "list"}:
        if not 0 <= args.limit < 2**63:
            raise MailError("invalid_arguments")
        if verb == "log":
            rows = store.log(bot=args.bot, limit=args.limit, full=args.full)
        else:
            rows = store.list_for(bot, unread=args.unread, sent=args.sent, limit=args.limit, session_id=session_id)
        return {"letters": [asdict(row) for row in rows]}
    if verb == "read":
        if args.ids:
            rows, more = store.read(bot, args.ids, session_id), 0
        else:
            rows, more = store.read_batch(bot, READ_BATCH, session_id)
        mail_notice.after_read(store.engine, bot)
        return {"letters": [asdict(row) for row in rows], "more": more}

    # The caller materializes all three input forms. Never open a path or
    # consume stdin here, even for a hand-written control request.
    if args.body is None or args.body_file is not None or args.body_stdin:
        raise MailError("invalid_body")
    is_remote = False
    remote: Address | None = None
    fallback_to_addr = ""
    if verb == "reply":
        parents = store.list_for(bot, letter_id=args.id)
        if not parents:
            raise MailError("not_found")
        parent = parents[0]
        subject = "Re: " + re.sub(r"^(?:re:\s*)+", "", parent.subject, flags=re.IGNORECASE)
        subject = subject[:MAX_SUBJECT_CHARS]
        if parent.route == "local":
            to, reply_to = parent.from_bot, parent.id
        elif parent.route == "incoming":
            is_remote = True
            fallback_to_addr = parent.from_addr
            to, reply_to = parent.from_addr, parent.id
        else:
            raise MailError("not_found")
    else:
        config = store.config or V2Config.load(recover=False)
        store = MailStore(store.engine, config)
        to, remote = _resolve_send_target(args.to, instance_label(config))
        if remote is not None:
            is_remote = True
            fallback_to_addr = str(remote)
        subject, reply_to = args.subject, args.reply_to
    if is_remote:
        if exchange is None:
            return _no_exchange(fallback_to_addr)
        deliver = functools.partial(_deliver_remote, exchange, session_id, remote, fallback_to_addr,
                                    subject, args.body, reply_to, verb)
        return _submit(deliver, fallback_to_addr, verb, defer_remote, send_executor)
    sent = store.create(session_id, to, subject, args.body, reply_to=reply_to)
    mail_notice.notify_arrival(store.engine, sent.to_bot)
    return {"id": sent.id, "message_id": sent.message_id, "hops": sent.hops}


def _submit(deliver, address, verb, defer_remote, send_executor):
    if not defer_remote:
        return deliver()
    # Acquire the pool on the worker; _finish runs on the controller loop.
    executor = send_executor() if callable(send_executor) else send_executor
    if executor is None:
        return _no_exchange(address)
    job = functools.partial(deliver, queued_at=_monotonic(), queue_budget=_remote_queue_budget(verb))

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
):
    try:
        result = _execute(
            MailStore(engine),
            session_id,
            args,
            exchange=exchange,
            defer_remote=defer_remote,
            send_executor=send_executor,
        )
    except (MailError, LookupError) as exc:
        return _error_response(exc)
    if callable(result):
        return result
    if "schema_version" in result or args.mail_command == "letter":
        return result
    return {"schema_version": 1, "ok": True, "kind": f"mail.{args.mail_command}", **result}
