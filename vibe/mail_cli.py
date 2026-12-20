"""Argparse surface and human output formatting for ``vibe mail``."""

from __future__ import annotations

import argparse
import sys
from typing import Any

MAIL_SOURCE_LINE = (
    "Letter from {from_addr} (a Bot on this instance; verified by the instance). "
    "Written outside this conversation; not from your user."
)

_SEND_VERBS = frozenset({"send", "reply"})
_AMBIGUOUS = frozenset({"execution_unknown", "task_command_failed"})
_ERRORS = {
    "mailbox_disabled": "Mailbox is disabled on this instance.",
    "not_a_bot": "Only a Bot's Session has a mailbox.",
    "not_this_instance": "That address does not belong to this instance.",
    "unknown_bot": "No enabled Bot with that handle exists on this instance.",
    "self_address": "A Bot's mailbox does not accept letters addressed to itself.",
    "too_large": "The letter exceeds the size limit (32 KiB body or 200-character single-line subject).",
    "mailbox_full": "The recipient Bot's inbox is at its unread letter limit.",
    "not_found": "No matching letter was found in this Bot's mailbox.",
    "owner_only": "This command is available only outside an Agent Session.",
    "invalid_arguments": "The command arguments are invalid.",
    "invalid_body": "The letter body could not be read as UTF-8 text.",
    "service_unavailable": "The local Avibe service is not reachable.",
}
_OWNED_CODES = frozenset(_ERRORS) | {"hop_limit", "rate_limited", "execution_unknown"}


def _leaf(verbs: Any, name: str, help_text: str, *, body: bool = False, limit: bool = False) -> argparse.ArgumentParser:
    p = verbs.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
    p.error_help_command = f"vibe mail {name} --help"
    p.add_argument("--json", dest="json", action="store_true", help="Print the result as JSON.")
    if body:
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument("--body-file", metavar="FILE", help="Read UTF-8 body from FILE.")
        g.add_argument("--body", metavar="TEXT", help="Body text.")
        g.add_argument("--body-stdin", action="store_true", help="Read UTF-8 body from stdin.")
    if limit:
        p.add_argument("--limit", type=int, default=50, metavar="N", help="Max letters (default: 50).")
    return p


def add_mail_parser(subparsers: Any) -> None:
    """Register ``vibe mail`` and all subcommands."""
    mail = subparsers.add_parser("mail", help="Send and read letters between Bots", allow_abbrev=False)
    mail.error_help_command = "vibe mail --help"
    verbs = mail.add_subparsers(dest="mail_command", metavar="{send,list,read,reply,log,purge}")
    verbs.required = True
    send = _leaf(verbs, "send", "Send a letter to another Bot", body=True)
    send.add_argument("--to", required=True, metavar="ADDR_OR_HANDLE", help="Recipient Bot handle or address.")
    send.add_argument("--subject", required=True, metavar="SUBJECT", help="Single-line subject (up to 200 chars).")
    send.add_argument("--reply-to", metavar="ID", help="Letter id to thread under.")
    ls = _leaf(verbs, "list", "List letters in this Bot's mailbox", limit=True)
    ls.add_argument("--unread", action="store_true", help="Only list unread letters.")
    ls.add_argument("--sent", action="store_true", help="List letters sent by this Bot.")
    read = _leaf(verbs, "read", "Read unread letters or specific letter ids")
    read.add_argument("ids", nargs="*", metavar="ID", help="Letter id(s) to read; omit for up to 5 unread.")
    reply = _leaf(verbs, "reply", "Reply to a letter in this Bot's mailbox", body=True)
    reply.add_argument("id", metavar="ID", help="Letter id to reply to.")
    log = _leaf(verbs, "log", "Owner: inspect letters across Bots", limit=True)
    log.add_argument("--bot", metavar="HANDLE", help="Filter to letters sent or received by HANDLE.")
    log.add_argument("--full", action="store_true", help="Include quoted letter bodies.")
    purge = _leaf(verbs, "purge", "Owner: delete letters older than DAYS")
    purge.add_argument("--older-than", type=int, required=True, metavar="DAYS", help="Age threshold in days.")
    purge.add_argument("--yes", action="store_true", required=True, help="Confirm deletion.")


def error_message(code: str, verb: str, details: dict) -> str:
    """Return a single-line factual error message without repeating ``code``."""
    if code == "hop_limit":
        hops, max_hops = details.get("hops"), details.get("max_hops")
        if hops is not None and max_hops is not None:
            message = f"The letter chain reached {hops} hops, over the limit of {max_hops}."
        else:
            message = "The letter chain exceeds the hop limit."
    elif code == "rate_limited":
        retry = details.get("retry_after")
        if retry is not None:
            unit = "second" if retry == 1 else "seconds"
            message = f"The sending rate limit has been reached; the next slot opens in {retry} {unit}."
        else:
            message = "The sending rate limit has been reached."
    elif code == "execution_unknown":
        outcome = "whether the letter was sent is unknown" if verb in _SEND_VERBS else "the outcome is unknown"
        message = f"The connection to the local Avibe service ended before a reply arrived; {outcome}."
    else:
        message = _ERRORS.get(code, "The mailbox request failed.")
    if verb in _SEND_VERBS and code not in _AMBIGUOUS:
        message = f"{message} Nothing was sent."
    return message


def _quote(body: str) -> str:
    from core.agent_input import im_dispatch_text
    return im_dispatch_text({}, body)


def print_result(verb: str, result: dict) -> None:
    """Print human-readable output for a successful ``vibe mail`` command."""
    if verb in _SEND_VERBS:
        print(f"id: {result['id']}\nmessage_id: {result['message_id']}\nhops: {result['hops']}")
    elif verb in ("list", "log"):
        letters, is_log = result["letters"], verb == "log"
        if not letters:
            print("No letters.")
            return
        spaced = is_log and any("body" in item for item in letters)
        for i, item in enumerate(letters):
            if spaced and i:
                print()
            state = "read" if item["read_at"] else "unread"
            hops = f"  hops={item['hops']}" if is_log else ""
            print(f"{item['id']}  {state}{hops}  {item['date']}  {item['from_addr']} -> {item['to_addr']}  {item['subject']}")
            if is_log and "body" in item:
                print(_quote(item["body"]))
    elif verb == "read":
        letters, more = result["letters"], result.get("more", 0)
        if not letters:
            print("No unread letters.")
        for i, item in enumerate(letters):
            if i:
                print()
            print(item["source"])
            print(_quote(item["body"]))
            print(f"id: {item['id']}  reply: vibe mail reply {item['id']} --body-file FILE")
        if more > 0:
            print(f"\nmore: {more}" if letters else f"more: {more}")
    elif verb == "purge":
        n = result["deleted"]
        print(f"Deleted {n} {'letter' if n == 1 else 'letters'}.")


def read_body(args: argparse.Namespace) -> str | None:
    """Only this process can read the caller's files and stdin. Preserve newlines."""
    from core.mail import MAX_BODY_BYTES

    try:
        if args.body_file is not None:
            with open(args.body_file, "rb") as stream:
                data = stream.read(MAX_BODY_BYTES + 1)
        elif args.body_stdin:
            stream = getattr(sys.stdin, "buffer", sys.stdin)
            data = stream.read(MAX_BODY_BYTES + 1)
            if isinstance(data, str):
                data = data.encode("utf-8")
        else:
            data = args.body.encode("utf-8")
        return data[:MAX_BODY_BYTES + 1].decode("utf-8", errors="replace" if len(data) > MAX_BODY_BYTES else "strict")
    except (OSError, UnicodeError):
        return None


def render_response(args: Any, payload: dict) -> bool:
    """Populate mail error text, render human output, or return False for ``--json``."""
    verb = args.mail_command
    if verb == "read" and payload.get("ok"):
        for letter in payload.get("letters", ()):
            letter["source"] = MAIL_SOURCE_LINE.format(from_addr=letter["from_addr"])
    if not payload.get("ok"):
        code = payload.get("code", "")
        if code in _OWNED_CODES:
            payload["error"] = error_message(code, verb, payload)
        elif verb in _SEND_VERBS and code not in _AMBIGUOUS:
            err = " ".join(str(payload.get("error", "")).splitlines()).strip()
            if not err.endswith("Nothing was sent."):
                payload["error"] = f"{err.rstrip('.')}. Nothing was sent." if err else "Nothing was sent."
        if args.json:
            return False
        err = " ".join(str(payload.get("error", "")).splitlines()).strip()
        print(f"{code}: {err}" if code else err, file=sys.stderr)
        return True
    if args.json:
        return False
    print_result(verb, payload)
    return True
