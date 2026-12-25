"""Argparse surface and human output formatting for ``vibe mail``."""

from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from typing import Any

# What the system knows about the writer, by route. A route this version does
# not know, as after a rollback, gets the address and no claim about it.
_SOURCE_FACTS = {
    "local": " (a Bot on this Avibe)",
    "incoming": " (from another Avibe; the address is verified)",
}
_ADDRESS_SUFFIX = ".avibe.email"


def _escape_char(ch: str) -> str:
    escaped = json.dumps(ch)[1:-1]
    return f"\\u{ord(ch):04x}" if escaped == ch else escaped


def _safe_addr(addr: Any) -> str:
    return "".join(_escape_char(ch) if unicodedata.category(ch) in _ESCAPED_CATEGORIES else ch for ch in str(addr))


def _shown_addr(addr: Any, route: str | None = None) -> str:
    """People and Bots write ``name@avibe``. Inside one Avibe a handle is no address."""
    text = str(addr)
    if text.endswith(_ADDRESS_SUFFIX):
        text = text.removesuffix(_ADDRESS_SUFFIX)
        if route == "local":
            text = text.partition("@")[0]
    return _safe_addr(text)


def source_line(letter: dict) -> str:
    route = letter.get("route")
    facts = _SOURCE_FACTS.get(route, "")
    return f"Letter from {_shown_addr(letter['from_addr'], route)}{facts}. Written outside this conversation; not from your user."


_SEND_VERBS = frozenset({"send", "reply"})
_AMBIGUOUS = frozenset({"execution_unknown", "task_command_failed"})
_ESCAPED_CATEGORIES = frozenset({"Cf", "Cc", "Zl", "Zp"})
_BODY_KEEP_CC = frozenset({"\n", "\t"})
NON_ERROR_OUTCOMES = frozenset({"accepted", "taken", "waiting", "held"})
_REFUSED = (
    "Not delivered: {to_addr} does not take it. The name may be wrong or closed, "
    "or its Avibe no longer lets this one in; which of these is not told."
)
_KEY_CHANGED = (
    "Not sent: {avibe} has a new key. "
    "Your user has to remove it from the friends and add it again; then write again."
)
_UNKNOWN = "It is not known whether the letter to {to_addr} was sent."
# ``{avibe}`` is the part of the address after the @.
OUTCOME_SENTENCES: dict[str, str] = {
    "accepted": "Left at avibe.bot for {to_addr}. Once it is known that its Avibe has taken it, `vibe mail list --sent` says so.",
    "taken": "The Avibe of {to_addr} has taken the letter. Whether it was read is never told.",
    "refused": _REFUSED,
    "no_such_bot": _REFUSED,
    "unreadable": (
        "Not delivered: the Avibe of {to_addr} could not open the letter, "
        "or knows this Avibe by another key; which of the two is not told."
    ),
    "unverified_sender": (
        "Not delivered: the Avibe of {to_addr} could not confirm that the letter comes from this one. "
        "That happens when mail was switched off here, or this Avibe was paired again or got a new mail key, "
        "after the letter was sent."
    ),
    "key_replaced": (
        "Not delivered: {avibe} no longer uses the key the letter was locked for. "
        "It is not sent again by itself."
    ),
    "expired": "Not confirmed within 14 days; the letter was deleted at avibe.bot. It may have arrived all the same.",
    "mailbox_full": "Not sent: too many letters already wait for {avibe}.",
    "no_mailbox": (
        "Not sent: {avibe} has no mailbox for this Avibe. "
        "None is open there, or it no longer lets this one in; which of the two is not told."
    ),
    "key_changed": _KEY_CHANGED,
    "held": _KEY_CHANGED,
    "blocked": "Not sent: your user has blocked {avibe} since its key changed.",
    "waiting": "Not sent yet. Avibe keeps trying by itself for up to 14 days.",
    "given_up": "Not sent: it could not go out within 14 days.",
    "withdrawn": (
        "Not sent: the name it was written from is closed, or the friendship it was written under has ended. "
        "It is not sent again by itself."
    ),
    "taken_back": "Not sent: it was taken back before it left this Avibe.",
    "no_exchange": (
        "Not sent: this Avibe cannot exchange letters with other Avibes at the moment. "
        "It is not sent again by itself."
    ),
    "pairing_reset": "Not sent: this Avibe was unpaired before the letter went out.",
    "not_confirmed": "Not confirmed: the letter to {to_addr} may have been sent; avibe.bot's answer never came.",
    "failed": "Not sent: this Avibe could not complete the letter.",
    "missing_receipt": "It is not known whether the letter to {to_addr} was sent; its record is gone.",
    "missing_letter": "It is not known whether the letter to {to_addr} was sent; its record is gone.",
    # A state or reason of a version this one does not know.
    "unknown": _UNKNOWN,
}
QUIET = (
    "Your user has blocked {avibe}; {avibe} is not told. "
    "This letter came without a notice and is deleted 30 days after it came."
)
ANSWERS_QUIET = (
    "Your user has blocked {avibe}; {avibe} is not told. "
    "As long as the block stands, its answers come without a notice and are deleted after 30 days."
)
WAITING_UNCONFIRMED = "Not confirmed yet: the letter may have left. Avibe keeps asking for up to 24 hours."
_NO_OWN_MAILBOX = "You have no mailbox. Your user can open one on your card."
_ERRORS = {
    "mailbox_disabled": "Mailboxes aren't available on this Avibe.",
    "no_own_mailbox": _NO_OWN_MAILBOX,
    "not_a_bot": "Only a Bot's Session has a mailbox.",
    "invalid_address": "That is not an address; those look like <name>@<avibe>.",
    "bare_avibe": "{to} is an Avibe, not an address; those look like <name>@<avibe>.",
    "not_a_friend": "{avibe} is not a friend of this Avibe. Your user can add it.",
    "asked": "{avibe} has not agreed to be friends yet.",
    "reply_name_closed": "The letter came to {name}, and that is no longer a name of yours. An answer never goes out under another name.",
    "reply_address": "That letter came from another address than {to}. `vibe mail reply ID` answers it where it came from.",
    "unknown_bot": (
        "That is neither the handle of an enabled Bot on this Avibe nor an address one of them has open. "
        "An address on another Avibe looks like <name>@<avibe>."
    ),
    "self_address": "A Bot's mailbox does not accept letters addressed to itself.",
    "no_text": "There is no text in the letter.",
    "too_large": "The letter exceeds the size limit (32 KiB body or 200-character single-line subject).",
    "mailbox_full": "The recipient Bot's inbox is at its unread letter limit.",
    "not_found": "No matching letter was found in this Bot's mailbox.",
    "owner_only": "This command is available only outside an Agent Session.",
    "invalid_arguments": "An argument is out of range (--older-than accepts 1 or more days; --limit accepts 0 or more).",
    "file_open_failed": "The file could not be opened.",
    "invalid_body": "The letter body could not be read from the file or stdin as UTF-8 text.",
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
    verbs = mail.add_subparsers(dest="mail_command", metavar="{send,list,read,reply,addresses,log,purge}")
    verbs.required = True
    send = _leaf(verbs, "send", "Send a letter to another Bot", body=True)
    send.add_argument("--to", required=True, metavar="ADDR_OR_HANDLE",
                      help="Address <name>@<avibe>, or the handle of a Bot on this Avibe.")
    send.add_argument("--subject", required=True, metavar="SUBJECT", help="Single-line subject (up to 200 chars).")
    send.add_argument("--reply-to", metavar="ID", help="Letter id to thread under.")
    ls = _leaf(verbs, "list", "List letters in this Bot's mailbox", limit=True)
    ls.add_argument("--unread", action="store_true", help="Only list unread letters.")
    ls.add_argument("--sent", action="store_true", help="List letters sent by this Bot.")
    read = _leaf(verbs, "read", "Read up to 5 unread letters or specific letter ids; marks them read")
    read.add_argument("ids", nargs="*", metavar="ID", help="Letter id(s) to read; omit for up to 5 unread.")
    reply = _leaf(verbs, "reply", "Reply to a letter in this Bot's mailbox", body=True)
    reply.add_argument("id", metavar="ID", help="Letter id to reply to.")
    _leaf(verbs, "addresses", "Show this Bot's own addresses")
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
        if verb in _SEND_VERBS:
            message = (
                "The connection to the local Avibe service ended before a reply arrived; "
                "whether the letter was sent is unknown. `vibe mail list --sent` shows sent letters."
            )
        elif verb == "read":
            message = (
                "The connection to the local Avibe service ended before a reply arrived; "
                "whether letters were marked read is unknown. "
                "`vibe mail list` shows mailbox state and `vibe mail read ID` rereads a letter."
            )
        else:
            message = "The connection to the local Avibe service ended before a reply arrived; the outcome is unknown."
    else:
        message = _ERRORS.get(code, "The mailbox request failed.")
        message = message.format(**{key: _shown_addr(details.get(key) or "It") for key in ("to", "avibe", "name")})
    if verb in _SEND_VERBS and code not in _AMBIGUOUS:
        message = f"{message} Nothing was sent."
    return message


def _quote(body: str) -> str:
    from core.agent_input import im_dispatch_text

    normalized = body.replace("\r\n", "\n")
    safe = "".join(
        _escape_char(ch) if unicodedata.category(ch) == "Cc" and ch not in _BODY_KEEP_CC else ch
        for ch in normalized
    )
    return im_dispatch_text({}, safe)


def _quote_subject(subject: str) -> str:
    raw = json.dumps(subject, ensure_ascii=False)
    return "".join(_escape_char(ch) if unicodedata.category(ch) in _ESCAPED_CATEGORIES else ch for ch in raw)


def outcome_sentence(outcome: str, to_addr: str, *, attempted_at: str | None = None) -> str:
    """Return the factual sentence for one cross-instance outcome.

    ``attempted_at`` is set while an earlier try may have arrived. "Not sent
    yet" would then claim too much.
    """
    template = WAITING_UNCONFIRMED if outcome == "waiting" and attempted_at else OUTCOME_SENTENCES.get(outcome)
    if template is None:
        return "The mailbox request failed."
    shown = _shown_addr(to_addr)
    return template.format(to_addr=shown, avibe=shown.rpartition("@")[2])


def _quiet_sentence(template: str, address: str) -> str:
    return template.format(avibe=_shown_addr(address).rpartition("@")[2])


def outgoing_outcome(outgoing: dict | None) -> str:
    """Resolve an ``OutgoingEnvelope.outgoing`` record to its outcome code."""
    if not isinstance(outgoing, dict):
        return "missing_receipt"
    state, reason = outgoing.get("state"), outgoing.get("reason")
    if state == "failed":
        if reason == "address_changed":
            return "failed"
        if isinstance(reason, str) and reason in OUTCOME_SENTENCES and reason not in NON_ERROR_OUTCOMES:
            return reason
        return "unknown"
    if isinstance(state, str) and state in NON_ERROR_OUTCOMES:
        return state
    return "unknown"


def print_result(verb: str, result: dict) -> None:
    """Print human-readable output for a successful ``vibe mail`` command."""
    if verb in _SEND_VERBS:
        if "outcome" in result:
            print(result.get("message") or outcome_sentence(result["outcome"], result.get("to_addr", "")))
            if result.get("id"):
                print(f"id: {result['id']}")
            return
        print(f"id: {result['id']}\nhops: {result['hops']}")
    elif verb in ("list", "log"):
        letters, is_log = result["letters"], verb == "log"
        if not letters:
            print("No letters.")
            return
        spaced = is_log and any("body" in item for item in letters)
        for i, item in enumerate(letters):
            if spaced and i:
                print()
            outgoing = item.get("route") == "outgoing"
            if outgoing:
                state = item.get("outcome") or outgoing_outcome(item.get("outgoing"))
                status = item.get("status") or outcome_sentence(state, item["to_addr"])
            else:
                state = "read" if item["read_at"] else "quiet" if item.get("quiet") else "unread"
                status = item.get("status")
            hops = f"  hops={item['hops']}" if is_log else ""
            subject = _quote_subject(item["subject"])
            from_addr = _shown_addr(item["from_addr"], item.get("route"))
            to_addr = _shown_addr(item["to_addr"], item.get("route"))
            print(f"{item['id']}  {state}{hops}  {item['date']}  {from_addr} -> {to_addr}  subject={subject}")
            if status is not None:
                print(f"  {status}")
            if is_log and "body" in item:
                print(_quote(item["body"]))
    elif verb == "read":
        letters, more = result["letters"], result.get("more", 0)
        if not letters:
            print("No unread letters.")
        for i, item in enumerate(letters):
            if i:
                print()
            print(item.get("source") or source_line(item))
            if item.get("status"):
                print(item["status"])
            if item.get("subject"):
                print(f"subject: {_quote_subject(item['subject'])}")
            print(_quote(item["body"]))
            print(f"id: {item['id']}  reply: vibe mail reply {item['id']} --body-file FILE")
        if more > 0:
            print(f"\nmore: {more}" if letters else f"more: {more}")
    elif verb == "addresses":
        if not result["addresses"]:
            print(_NO_OWN_MAILBOX)
        for item in result["addresses"]:
            writes = "  writes from this one" if item.get("writes_from") else ""
            note = f"  note: {_quote_subject(item['note'])}" if item.get("note") else ""
            print(f"{_shown_addr(item['address'])}{writes}{note}")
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
    except OSError:
        if args.body_file is not None:
            args.body_file_open_failed = True
        return None
    except UnicodeError:
        return None


def render_response(args: Any, payload: dict) -> bool:
    """Populate mail error text, render human output, or return False for ``--json``."""
    verb = args.mail_command
    if verb == "read" and payload.get("ok"):
        payload["letters"] = [
            {
                "source": source_line(letter),
                **{k: v for k, v in letter.items() if k != "source"},
                **({"status": _quiet_sentence(QUIET, letter["from_addr"])} if letter.get("quiet") else {}),
            }
            for letter in payload.get("letters", ())
        ]
    elif verb in ("list", "log") and payload.get("ok"):
        letters = []
        for letter in payload.get("letters", ()):
            if letter.get("route") == "outgoing":
                outgoing = letter.get("outgoing")
                code = outgoing_outcome(outgoing)
                attempted_at = outgoing.get("attempted_at") if isinstance(outgoing, dict) else None
                letters.append({
                    **letter,
                    "outcome": code,
                    "status": outcome_sentence(code, letter.get("to_addr", ""), attempted_at=attempted_at),
                })
            elif letter.get("quiet"):
                letters.append({**letter, "status": _quiet_sentence(QUIET, letter["from_addr"])})
            else:
                letters.append(letter)
        payload["letters"] = letters
    elif verb in _SEND_VERBS and payload.get("ok") and isinstance(payload.get("outcome"), str) and payload["outcome"]:
        payload["message"] = outcome_sentence(
            payload["outcome"], payload.get("to_addr", ""), attempted_at=payload.get("attempted_at"),
        )
        if payload.get("answers_quiet"):
            payload["message"] += " " + _quiet_sentence(ANSWERS_QUIET, payload["to_addr"])
    if not payload.get("ok"):
        if isinstance(payload.get("outcome"), str) and payload["outcome"]:
            code = payload["outcome"]
            payload["code"] = code
            err = outcome_sentence(code, payload.get("to_addr", ""))
            payload["error"] = err
            if args.json:
                return False
            print(f"{code}: {err}", file=sys.stderr)
            return True
        code = payload.get("code", "")
        if code == "invalid_body" and getattr(args, "body_file_open_failed", False):
            code = payload["code"] = "file_open_failed"
        if code in _OWNED_CODES:
            err = error_message(code, verb, payload)
            payload["error"] = err
        else:
            err = " ".join(str(payload.get("error", "")).splitlines()).strip()
            if verb in _SEND_VERBS and code not in _AMBIGUOUS and not err.endswith("Nothing was sent."):
                err = f"{err.rstrip('.')}. Nothing was sent." if err else "Nothing was sent."
                payload["error"] = err
        if args.json:
            return False
        print(f"{code}: {err}" if code else err, file=sys.stderr)
        return True
    if args.json:
        return False
    print_result(verb, payload)
    return True
