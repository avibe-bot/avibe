"""Named mail operations on the controller's store worker."""

from __future__ import annotations

import re
from argparse import Namespace
from dataclasses import asdict

from sqlalchemy.engine import Engine

from core import mail_notice
from core.mail import MAX_HOPS, MAX_SUBJECT_CHARS, READ_BATCH, MailError, MailStore


def _execute(store: MailStore, session_id: str, args: Namespace) -> dict:
    verb = args.mail_command
    bot = store.caller(session_id, owner=verb in {"log", "purge"})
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
    if verb == "reply":
        parents = store.list_for(bot, letter_id=args.id)
        if not parents:
            raise MailError("not_found")
        parent = parents[0]
        to, reply_to = parent.from_bot, parent.id
        subject = "Re: " + re.sub(r"^(?:re:\s*)+", "", parent.subject, flags=re.IGNORECASE)
        subject = subject[:MAX_SUBJECT_CHARS]
    else:
        to, subject, reply_to = args.to, args.subject, args.reply_to
    sent = store.create(session_id, to, subject, args.body, reply_to=reply_to)
    mail_notice.notify_arrival(store.engine, sent.to_bot)
    return {"id": sent.id, "message_id": sent.message_id, "hops": sent.hops}


def execute_mail(engine: Engine, session_id: str, args: Namespace) -> dict:
    try:
        result = _execute(MailStore(engine), session_id, args)
    except MailError as exc:
        details = {}
        if exc.retry_after is not None:
            details["retry_after"] = exc.retry_after
        if exc.hops is not None:
            details.update(hops=exc.hops, max_hops=MAX_HOPS)
        return {"schema_version": 1, "ok": False, "kind": "error", "code": exc.code, **details}
    except LookupError:
        return {"schema_version": 1, "ok": False, "kind": "error", "code": "not_found"}
    return {"schema_version": 1, "ok": True, "kind": f"mail.{args.mail_command}", **result}
