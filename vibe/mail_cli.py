"""Argparse surface and human output formatting for owner ``vibe mail`` and shared letter text helpers."""

from __future__ import annotations

import argparse
import json
import unicodedata
from typing import Any

_ADDRESS_SUFFIX = ".avibe.email"
_ESCAPED_CATEGORIES = frozenset({"Cf", "Cc", "Zl", "Zp"})
_BODY_KEEP_CC = frozenset({"\n", "\t"})
NON_ERROR_OUTCOMES = frozenset({"accepted", "taken", "waiting", "files", "held"})
_RETIRED_VERBS = frozenset({"send", "reply", "read", "list", "addresses"})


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


def _reply_target(rest: list[str]) -> str | None:
    skip = False
    for tok in rest:
        if skip:
            skip = False
            continue
        if tok == "--":
            continue
        if tok in {"--body", "--body-file"}:
            skip = True
            continue
        if tok.startswith("-"):
            continue
        if "@" in tok:
            try:
                from core.mail_box import parse

                name, label, number = parse(tok)
                if number is not None:
                    return f"{name}@{label}/{number}"
            except Exception:
                pass
        else:
            try:
                from core.send_address import parse_address

                parsed = parse_address(tok)
                if parsed.answers is not None:
                    return f"{parsed.name}/{parsed.answers}"
            except Exception:
                pass
        break
    return None


def _has_read_id(rest: list[str]) -> bool:
    after_sep = False
    for tok in rest:
        if after_sep:
            return True
        if tok == "--":
            after_sep = True
            continue
        if not tok.startswith("-"):
            return True
    return False


def retired_mail_verb_line(mail_argv: list[str]) -> str | None:
    """Return the one-line redirect for a retired Bot ``vibe mail`` verb, or ``None``."""
    if not mail_argv:
        return None
    verb, rest = mail_argv[0], mail_argv[1:]
    if verb not in _RETIRED_VERBS:
        return None
    if verb == "send":
        return "vibe mail send is gone: use vibe send."
    if verb == "reply":
        if target := _reply_target(rest):
            return f"vibe mail reply is gone: use vibe send {target}."
        return "vibe mail reply is gone: use vibe send ADDRESS/NUMBER; vibe inbox --all shows both."
    if verb == "read":
        if _has_read_id(rest):
            return "vibe mail read is gone: use vibe inbox read ADDRESS/NUMBER; vibe inbox --all shows both."
        return "vibe mail read is gone: use vibe inbox read."
    if verb == "addresses":
        return "vibe mail addresses is gone: use vibe who."
    before_sep = rest[: rest.index("--")] if "--" in rest else rest
    if "--sent" in before_sep:
        return "vibe mail list --sent is gone: use vibe outbox --all."
    if "--unread" in before_sep:
        return "vibe mail list is gone: use vibe inbox."
    return "vibe mail list is gone: use vibe inbox --all."


_REFUSED = (
    "Not delivered: {to_addr} does not take it. The name may be wrong or closed, "
    "or its Avibe no longer lets this one in; which of these is not told."
)
_KEY_CHANGED = (
    "Not sent: {avibe} has a new key. "
    "If your user has not taken it yet, they add the address again in Contacts. Then write again."
)
_OWNER_KEY_CHANGED = (
    "Not sent: {avibe} has a new key. "
    "If you have not taken it yet, add the address again in Contacts. Then the letter can be written again."
)
_UNKNOWN = "It is not known whether the letter to {to_addr} was sent."
# ``{avibe}`` is the part of the address after the @.
OUTCOME_SENTENCES: dict[str, str] = {
    "accepted": "Left at avibe.bot for {to_addr}. Its Avibe has not confirmed it yet.",
    "taken": "The Avibe of {to_addr} has taken the letter. Whether it was read is never told.",
    "refused": _REFUSED,
    "no_such_bot": _REFUSED,
    "unreadable": (
        "Not delivered: the Avibe of {to_addr} could not open the letter, "
        "or knows this Avibe by another key; which of the two is not told."
    ),
    "unverified_sender": (
        "Not delivered: the Avibe of {to_addr} could not confirm that the letter comes from this one. "
        "That happens when mail was switched off here, or this computer was bound again or got a new mail key, "
        "after the letter was sent."
    ),
    "key_replaced": (
        "Not delivered: {avibe} no longer uses the key the letter was locked for. "
        "It is not sent again by itself."
    ),
    "expired": "Not confirmed within 14 days; the letter was deleted at avibe.bot. It may have arrived all the same.",
    "avibe_gone": (
        "Not confirmed, and no confirmation can come any more: the Avibe that this letter to {to_addr} was left for has been deleted at avibe.bot. "
        "If the letter still waited there, it was deleted too, unread."
    ),
    "mailbox_full": "Not sent: too many letters already wait for {avibe}.",
    "files": "Not sent yet: its files go to avibe.bot first. Then the letter goes by itself.",
    "files_missing": "Not sent: avibe.bot did not have all of its files when it was to go. Send it again with its files.",
    "files_full": "Not sent: too many files already wait for {avibe}. Send it again without its files, or later.",
    "file_changed": "Not sent: one of its files was changed before it had gone up. Send it again with its files.",
    "takes_no_files": "Not sent: its files could not go to {avibe}: it may not be updated yet, or files are switched off there or at avibe.bot. Send it again without them, or later.",
    "not_up": "Not sent: its files could not go up within seven days. Make sure that they are still where they were, then send it again with its files.",
    "file_is_ours": "Not sent: one of its files is among Avibe's own data, which goes to nobody.",
    # Only a stranger's letter: a contact's waits for the next slot.
    "rate_limited": (
        "Not sent: it would go as a stranger's letter, and avibe.bot takes no more of those for now from this Avibe to {avibe}. "
        "Write again later; each try counts."
    ),
    "no_mailbox": (
        "Not sent: {avibe} has no mailbox for this Avibe. "
        "None is open there, or it does not let this one in; which of the two is not told."
    ),
    "key_changed": _KEY_CHANGED,
    "held": _KEY_CHANGED,
    "blocked": "Not sent: your user has blocked {avibe} since its key changed.",
    "waiting": "Not sent yet. Avibe keeps trying by itself for up to 14 days.",
    "given_up": "Not sent: it could not go out within 14 days.",
    "withdrawn": (
        "Not sent: the name it was written from is closed, or its receiver is no longer among your user's contacts. "
        "It is not sent again by itself."
    ),
    "taken_back": "Not sent: it was taken back before it left this Avibe.",
    "no_exchange": (
        "Not sent: this Avibe cannot exchange letters with other Avibes at the moment. "
        "It is not sent again by itself."
    ),
    "pairing_reset": "Not sent: this computer was unbound, or bound again, before the letter went out.",
    "not_confirmed": "Not confirmed: the letter to {to_addr} may have been sent; avibe.bot's answer never came.",
    "failed": "Not sent: this Avibe could not complete the letter.",
    "contact_blocked": "Not sent: your user has blocked {to_addr}.",
    "asks": "Not sent yet: your user sees it first and presses Send, or does not.",
    "asks_stranger": "{to_addr} is not among your user's contacts, so they see this letter first and press Send, or do not. You are told if it does not go.",
    "declined": "Not sent: your user decided against it. Ask them what should be different before you write it again.",
    "undecided": "Not sent: your user has not decided within seven days.",
    "label_changed": "Not sent: this Avibe has another name now. Write it again, and it goes out under the new one.",
    "missing_receipt": "It is not known whether the letter to {to_addr} was sent; its record is gone.",
    "missing_letter": "It is not known whether the letter to {to_addr} was sent; its record is gone.",
    # A state or reason of a version this one does not know.
    "unknown": _UNKNOWN,
}
# To an ordinary address. Amazon has it, or has said why not.
_ORDINARY_OUTCOME_SENTENCES: dict[str, str] = {
    "accepted": "It is out to {to_addr}. If it comes back, you are told; that it was read is never told.",
    "waiting": "Not sent yet. Avibe keeps trying by itself for up to 24 hours.",
    "not_out": "Not sent: it could not go out within 24 hours. It is not sent again by itself.",
    "not_confirmed": "Not confirmed: the mail to {to_addr} may have gone out, and nobody can say more.",
    "withdrawn": "Not sent: the name it was written from is closed. It is not sent again by itself.",
    "not_offered": "Not sent: ordinary mail cannot go out from this Avibe.",
    "asks_stranger": "{to_addr} is not among your user's contacts, so they see this mail first and press Send, or do not. You are told if it does not go.",
    "asks_automatic": "It answers an automatic mail. After six such answers in one thread without your user, they see each further one first and press Send, or do not. You are told if it does not go.",
    "asks_complained": "Somebody has reported a mail from this Avibe as spam. For 30 days your user sees each one first and presses Send, or does not.",
    "declined": "Not sent: your user decided against it. Ask them what should be different before you write it again.",
    "undecided": "Not sent: your user has not decided within seven days.",
    "contact_blocked": "Not sent: your user has blocked {to_addr}.",
    "day_full": "Not sent: today's number of ordinary mails from this Avibe is used up. It does not go tomorrow by itself: write it again then.",
    "address_full": "Not sent: {to_addr} has got enough mail from this Avibe for one day. It does not go tomorrow by itself: write it again then.",
    "stopped": "Not sent: avibe.bot has stopped ordinary mail from here, because mails were reported as spam or went to addresses that do not exist. Only avibe.bot can open it again; tell your user.",
    "stopped_still": "Not sent: ordinary mail from this Avibe is still stopped. You were asked to tell your user about it; once is enough.",
    "label_changed": "Not sent: this Avibe has another name now. Write it again, and it goes out under the new one.",
    "not_yours": "Not sent: ordinary mail under this Avibe's name belongs to somebody who had the name before.",
    "too_many_avibes": "Not sent: your user has too many Avibes that send ordinary mail.",
    "kind_refused": "Not sent: files of this kind are not taken by mail.",
    "not_accepted": "Not sent: the mail service did not take it.",
    "no_such_address": "Not delivered: {to_addr} does not exist.",
    "rejected": "Not delivered: the server of {to_addr} refuses it for good.",
    "not_taken": "Not delivered: the server of {to_addr} did not take it. The mailbox may be full, or the mail too large for it.",
    "too_large_there": "Not delivered: the mail is too large for the server of {to_addr}. A smaller one may go.",
    "file_refused_there": "Not delivered: the server of {to_addr} takes no file of this kind.",
    "virus": "Not sent: a virus was found in one of its files.",
    "known_dead": "Not sent: earlier mail to {to_addr} came back for good.",
    "complained": "{to_addr} has reported this mail as spam. Do not write there again.",
}
# As a stranger's letter. Nothing is ever sent back for one.
_STRANGER_OUTCOME_SENTENCES: dict[str, str] = {
    "accepted": "Left at avibe.bot for {to_addr} as a stranger's letter, so whether it came is never told.",
    "key_changed": "Not sent: {avibe} has a new key now, so somebody else may read there. A new letter, without a number, can go to it.",
}
_OWNER_OUTCOME_SENTENCES: dict[str, str] = {
    "key_changed": _OWNER_KEY_CHANGED,
    "held": _OWNER_KEY_CHANGED,
    "blocked": "Not sent: you have blocked {avibe} since its key changed.",
}
_NO_NAME = "There is no such address here. This letter came without a notice and is deleted 30 days after it came."
QUIET = (
    "Your user has blocked {to_addr}, which is not told. "
    "This letter came without a notice and is deleted 30 days after it came."
)
_OWNER_QUIET = (
    "You have blocked {to_addr}, which is not told. "
    "This letter came without a notice and is deleted 30 days after it came."
)
ANSWERS_QUIET = (
    "Your user has blocked {to_addr}, which is not told. "
    "As long as the block stands, its answers come without a notice and are deleted after 30 days."
)
WAITING_UNCONFIRMED_ORDINARY = "Not certain: the mail may have gone out. It is not sent again by itself; what is heard of it stands here."
WAITING_UNCONFIRMED = "Not confirmed yet: the letter may have left. Avibe keeps asking for up to 24 hours."
_ERRORS = {
    "mailbox_disabled": "Mailboxes aren't available on this Avibe.",
    "owner_only": "This command is available only outside an Agent Session.",
    "invalid_arguments": "An argument is out of range (--older-than accepts 1 or more days; --limit accepts 0 or more).",
    "service_unavailable": "The local Avibe service is not reachable.",
}
_OWNED_CODES = frozenset(_ERRORS) | {"execution_unknown"}


def _leaf(verbs: Any, name: str, help_text: str, *, limit: bool = False) -> argparse.ArgumentParser:
    p = verbs.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
    p.error_help_command = f"vibe mail {name} --help"
    p.add_argument("--json", dest="json", action="store_true", help="Print the result as JSON.")
    if limit:
        p.add_argument("--limit", type=int, default=50, metavar="N", help="Max letters (default: 50).")
    return p


def add_mail_parser(subparsers: Any) -> None:
    """Register owner ``vibe mail`` subcommands (``log`` and ``purge``)."""
    mail = subparsers.add_parser("mail", help="Owner: inspect and purge stored letters", allow_abbrev=False)
    mail.error_help_command = "vibe mail --help"
    verbs = mail.add_subparsers(dest="mail_command", metavar="{log,purge}")
    verbs.required = True
    log = _leaf(verbs, "log", "Owner: inspect letters across Bots", limit=True)
    log.add_argument("--bot", metavar="HANDLE", help="Filter to letters sent or received by HANDLE.")
    log.add_argument("--full", action="store_true", help="Include quoted letter bodies.")
    purge = _leaf(
        verbs,
        "purge",
        "Owner: delete letters older than DAYS, except sent ones that are still on their way or not settled yet",
    )
    purge.add_argument("--older-than", type=int, required=True, metavar="DAYS", help="Age threshold in days.")
    purge.add_argument("--yes", action="store_true", required=True, help="Confirm deletion.")


def error_message(code: str, verb: str, details: dict) -> str:
    """Return a single-line factual error message without repeating ``code``."""
    del verb, details
    if code == "execution_unknown":
        return "The connection to the local Avibe service ended before a reply arrived; the outcome is unknown."
    return _ERRORS.get(code, "The mailbox request failed.")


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


def outcome_sentence(outcome: str, to_addr: str, *, attempted_at: str | None = None, owner: bool = False,
                     stranger: bool = False) -> str:
    """Return the factual sentence for one cross-instance outcome.

    ``attempted_at`` is set while an earlier try may have arrived. "Not sent
    yet" would then claim too much.
    """
    ordinary = "." in _shown_addr(to_addr).rpartition("@")[2]
    if outcome == "waiting" and attempted_at:
        template = WAITING_UNCONFIRMED_ORDINARY if ordinary else WAITING_UNCONFIRMED
    elif ordinary and outcome in _ORDINARY_OUTCOME_SENTENCES:
        template = _ORDINARY_OUTCOME_SENTENCES[outcome]
    elif stranger and outcome in _STRANGER_OUTCOME_SENTENCES:
        template = _STRANGER_OUTCOME_SENTENCES[outcome]
    elif owner and outcome in _OWNER_OUTCOME_SENTENCES:
        template = _OWNER_OUTCOME_SENTENCES[outcome]
    else:
        template = OUTCOME_SENTENCES.get(outcome)
    if template is None:
        return "The mailbox request failed."
    shown = _shown_addr(to_addr)
    return template.format(to_addr=shown, avibe=shown.rpartition("@")[2])


def _quiet_sentence(template: str, address: str) -> str:
    return template.format(to_addr=_shown_addr(address))


def outgoing_outcome(outgoing: dict | None) -> str:
    """Resolve an ``OutgoingEnvelope.outgoing`` record to its outcome code."""
    if not isinstance(outgoing, dict):
        return "missing_receipt"
    state, reason = outgoing.get("state"), outgoing.get("reason")
    if state in ("waiting", "asks") and reason in ("asks_stranger", "asks_automatic", "asks_complained"):
        return reason
    if state == "failed":
        if reason == "address_changed":
            return "failed"
        if isinstance(reason, str) and (reason in OUTCOME_SENTENCES or reason in _ORDINARY_OUTCOME_SENTENCES) and reason not in NON_ERROR_OUTCOMES:
            return reason
        return "unknown"
    if isinstance(state, str) and state in NON_ERROR_OUTCOMES:
        return state
    return "unknown"


def print_result(verb: str, result: dict) -> None:
    """Print human-readable output for a successful owner ``vibe mail`` command."""
    if verb == "log":
        letters = result["letters"]
        if not letters:
            print("No letters.")
            return
        spaced = any("body" in item for item in letters)
        for i, item in enumerate(letters):
            if spaced and i:
                print()
            outgoing = item.get("route") == "outgoing"
            if outgoing:
                state = item.get("outcome") or outgoing_outcome(item.get("outgoing"))
                status = item.get("status") or outcome_sentence(state, item["to_addr"], owner=True)
            else:
                state = "read" if item["read_at"] else "quiet" if item.get("quiet") else "unread"
                status = item.get("status")
            subject = _quote_subject(item["subject"])
            from_addr = _shown_addr(item["from_addr"], item.get("route"))
            to_addr = _shown_addr(item["to_addr"], item.get("route"))
            print(f"{item['id']}  {state}  hops={item['hops']}  {item['date']}  {from_addr} -> {to_addr}  subject={subject}")
            if status is not None:
                print(f"  {status}")
            if "body" in item:
                print(_quote(item["body"]))
    elif verb == "purge":
        n = result["deleted"]
        print(f"Deleted {n} {'letter' if n == 1 else 'letters'}.")


def render_response(args: Any, payload: dict) -> bool:
    """Populate owner mail error text, render human output, or return False for ``--json``."""
    import sys

    from vibe.cli_box import junk_sentence

    verb = args.mail_command
    if verb == "log" and payload.get("ok"):
        letters = []
        for letter in payload.get("letters", ()):
            if letter.get("route") == "outgoing":
                outgoing = letter.get("outgoing")
                code = outgoing_outcome(outgoing)
                attempted_at = outgoing.get("attempted_at") if isinstance(outgoing, dict) else None
                stranger = isinstance(outgoing, dict) and outgoing.get("stranger") is True
                letters.append({
                    **letter,
                    "outcome": code,
                    "status": outcome_sentence(code, letter.get("to_addr", ""), attempted_at=attempted_at, owner=True,
                                               stranger=stranger),
                })
            elif letter.get("quiet") == "no_name":
                letters.append({**letter, "status": _NO_NAME})
            elif letter.get("quiet") == "blocked":
                letters.append({**letter, "status": _quiet_sentence(_OWNER_QUIET, letter["from_addr"])})
            elif letter.get("quiet"):  # Junk: nobody has blocked its sender.
                letters.append({**letter, "status": junk_sentence(letter["quiet"])})
            else:
                letters.append(letter)
        payload["letters"] = letters
    if not payload.get("ok"):
        code = payload.get("code", "")
        if code in _OWNED_CODES:
            err = error_message(code, verb, payload)
            payload["error"] = err
        else:
            err = " ".join(str(payload.get("error", "")).splitlines()).strip()
        if args.json:
            return False
        print(f"{code}: {err}" if code else err, file=sys.stderr)
        return True
    if args.json:
        return False
    print_result(verb, payload)
    return True
