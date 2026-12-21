"""Argparse surface and human output formatting for ``vibe topic``."""

from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from typing import Any

_READ_VERBS = frozenset({"list", "show"})
_ID_MUTATIONS = frozenset({"send", "rename", "archive", "unarchive", "read"})
_AMBIGUOUS = frozenset({"execution_unknown", "task_command_failed"})
_ESCAPED_CATEGORIES = frozenset({"Cf", "Cc", "Zl", "Zp"})
_ERRORS = {
    "topics_disabled": "Topics are disabled on this instance.",
    "topics_unavailable": "Topics storage is unavailable on this instance.",
    "topic_not_found": "No topic with that id was found.",
    "unknown_bot": "No enabled Bot with that handle exists on this instance.",
    "bot_unavailable": "The target Bot is currently unavailable.",
    "not_bound": "This topic is no longer bound to its Bot.",
    "topic_archived": "This topic is archived; unarchive it before sending messages.",
    "invalid_message": "The message text is empty, invalid UTF-8, or exceeds the size limit.",
    "invalid_cursor": "The pagination cursor or sequence number is invalid.",
    "invalid_limit": "The page limit must be an integer between 1 and 200.",
    "invalid_state": "The topic state must be 'open' or 'archived'.",
    "invalid_title": "The title must be non-empty single-line text of at most 200 characters.",
    "invalid_request": "The topic request is invalid.",
    "owner_only": "This command is available only outside an Agent Session.",
    "service_unavailable": "The local Avibe service is not reachable; the command was not executed.",
}
_OWNED_CODES = frozenset(_ERRORS) | {"execution_unknown"}


def _leaf(verbs: Any, name: str, help_text: str, *, topic_id: bool = False, limit: bool = False) -> argparse.ArgumentParser:
    p = verbs.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
    p.error_help_command = f"vibe topic {name} --help"
    p.add_argument("--json", dest="json", action="store_true", help="Print the result as JSON.")
    if topic_id:
        p.add_argument("id", metavar="ID", help="Topic id.")
    if limit:
        p.add_argument("--limit", type=int, default=50, metavar="N", help="Max items (1-200, default: 50).")
    return p


def add_topic_parser(subparsers: Any) -> None:
    """Register ``vibe topic`` and all subcommands."""
    topic = subparsers.add_parser("topic", help="Manage owner topics with Bots", allow_abbrev=False)
    topic.error_help_command = "vibe topic --help"
    verbs = topic.add_subparsers(dest="topic_command", metavar="{list,show,new,send,rename,archive,unarchive,read}")
    verbs.required = True
    ls = _leaf(verbs, "list", "List topics", limit=True)
    ls.add_argument("--state", choices=("open", "archived"), default="open", help="Filter by topic state (default: open).")
    ls.add_argument("--bot", metavar="HANDLE", help="Filter topics bound to HANDLE.")
    ls.add_argument("--cursor", metavar="TOKEN", help="Pagination cursor from a previous list result.")
    show = _leaf(verbs, "show", "Show messages in a topic (does not mark them read)", topic_id=True, limit=True)
    cursor = show.add_mutually_exclusive_group()
    cursor.add_argument("--before", type=int, metavar="SEQ", help="Show messages before sequence SEQ.")
    cursor.add_argument("--after", type=int, metavar="SEQ", help="Show messages after sequence SEQ.")
    new = _leaf(verbs, "new", "Create a topic and send its opening message")
    new.add_argument("--bot", required=True, metavar="HANDLE", help="Target Bot handle.")
    new.add_argument("--text", required=True, metavar="TEXT", help="Opening message text.")
    send = _leaf(verbs, "send", "Send a message to a topic", topic_id=True)
    send.add_argument("--text", required=True, metavar="TEXT", help="Message text.")
    rename = _leaf(verbs, "rename", "Rename a topic", topic_id=True)
    rename.add_argument("--title", required=True, metavar="TITLE", help="New single-line title (up to 200 chars).")
    _leaf(verbs, "archive", "Archive a topic", topic_id=True)
    _leaf(verbs, "unarchive", "Reopen an archived topic", topic_id=True)
    read = _leaf(verbs, "read", "Mark a topic read through a sequence (monotonic; never moves backwards)", topic_id=True)
    read.add_argument("--seq", type=int, required=True, metavar="N", help="Sequence number to mark read through (monotonic).")


def _escape(value: Any, *, expand_tabs: bool = False) -> str:
    return "".join(
        "    " if expand_tabs and ch == "\t"
        else json.dumps(ch)[1:-1] if unicodedata.category(ch) in _ESCAPED_CATEGORIES
        else ch
        for ch in str(value)
    )


def _quote(text: str) -> str:
    return _escape(json.dumps(text, ensure_ascii=False))


def _uncertain_hint(verb: str) -> str:
    if verb in _READ_VERBS:
        return "The read may be repeated."
    return "Inspect `vibe topic list` before retrying." if verb == "new" else (
        "Inspect `vibe topic show ID` before retrying." if verb in _ID_MUTATIONS else "Inspect topic state before retrying."
    )


def error_message(code: str, verb: str, details: dict) -> str:
    """Return a single-line factual error message without repeating ``code``."""
    if code == "bot_unavailable" and details.get("saved") is True:
        tid = _escape(details["topic_id"]) if details.get("topic_id") else ""
        if tid:
            return f"The message was saved in topic {tid}, but the Bot could not take it now. Do not resend; inspect `vibe topic show {tid}`."
        return "The message was saved, but the Bot could not take it now. Do not resend; inspect the topic before retrying."
    if code == "execution_unknown":
        prefix = "The connection to the local Avibe service ended before a reply arrived"
        if verb in _READ_VERBS:
            return f"{prefix}; the read may be repeated."
        outcomes = {"new": "whether the topic was created or the message was sent is unknown", "send": "whether the message was sent is unknown"}
        outcome = outcomes.get(verb, "whether the update was applied is unknown" if verb in _ID_MUTATIONS else "the outcome is unknown")
        return f"{prefix}; {outcome}. {_uncertain_hint(verb)}"
    return _ERRORS.get(code, "The topic request failed.")


def print_result(verb: str, result: dict) -> None:
    """Print human-readable output for a successful ``vibe topic`` command."""
    if verb == "list":
        items = result.get("topics", ())
        if not items:
            print("No topics.")
            return
        for item in items:
            print(f"{_escape(item['id'])}  {_escape(item['state'])}  @{_escape(item['bot'])}  unread={item['unread']}  msgs={item['message_count']}  {_escape(item['last_message_at'])}  title={_quote(item['title'])}")
        if result.get("next_cursor"):
            print(f"\nnext_cursor: {_escape(result['next_cursor'])}")
    elif verb == "show":
        t, messages = result["topic"], result.get("messages", ())
        print(f"topic: {_escape(t['id'])}  title={_quote(t['title'])}  bot=@{_escape(t['bot'])}  state={_escape(t['state'])}  unread={t['unread']}  messages={t['message_count']}")
        if result.get("has_more_before") and result.get("next_before") is not None:
            print(f"(older messages available: --before {result['next_before']})")
        if not messages:
            print("No messages.")
        for msg in messages:
            sender = msg.get("sender") or {}
            who = f"@{_escape(sender['handle'])}" if sender.get("handle") else _escape(sender.get("name") or sender.get("kind") or "owner")
            reply = f"  in_reply_to={_escape(msg['in_reply_to'])}" if msg.get("in_reply_to") else ""
            print(f"\n#{msg['seq']}  [{_escape(msg['direction'])}]  {who}  {_escape(msg['created_at'])}  id={_escape(msg['id'])}{reply}")
            for line in msg["text"].replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                print(f"  {_escape(line, expand_tabs=True)}")
        if result.get("has_more_after") and result.get("next_after") is not None:
            print(f"\n(newer messages available: --after {result['next_after']})")
    elif verb in ("new", "send"):
        if verb == "new":
            t = result["topic"]
            print(f"topic_id: {_escape(t['id'])}\ntitle: {_quote(t['title'])}\nbot: @{_escape(t['bot'])}")
        msg, dispatch = result["message"], result.get("dispatch")
        print(f"message_id: {_escape(msg['id'])}  seq: {msg['seq']}")
        if isinstance(dispatch, dict) and dispatch.get("session_id"):
            print(f"bot_session_id: {_escape(dispatch['session_id'])}")
    elif verb in ("rename", "archive", "unarchive", "read"):
        t = result["topic"]
        if verb == "rename":
            print(f"topic_id: {_escape(t['id'])}  title={_quote(t['title'])}  title_source={_escape(t['title_source'])}")
        elif verb == "read":
            print(f"topic_id: {_escape(t['id'])}  unread={t['unread']}  messages={t['message_count']}")
        else:
            print(f"topic_id: {_escape(t['id'])}  state={_escape(t['state'])}")


def render_response(args: Any, payload: dict) -> bool:
    """Populate topic error text, render human output, or return False for ``--json``."""
    verb = getattr(args, "topic_command", "") or ""
    if not payload.get("ok"):
        code = str(payload.get("code") or "")
        uncertain = payload.get("execution") == "execution_unknown" or code in _AMBIGUOUS
        if code in _OWNED_CODES:
            err = error_message(code, verb, payload)
        else:
            raw = " ".join(str(payload.get("error", "")).splitlines()).strip()
            if uncertain:
                hint = _uncertain_hint(verb)
                marker = "may be repeated" if verb in _READ_VERBS else "before retrying"
                if raw:
                    err = raw if marker in raw.lower() else f"{raw.rstrip('.')}. {hint}"
                else:
                    lead = "The topic request did not complete." if verb in _READ_VERBS else "The outcome of the topic request is unknown."
                    err = f"{lead} {hint}"
            else:
                err = raw or "The topic request failed."
        payload["error"] = err
        if args.json:
            return False
        safe_code, safe_err = _escape(code), _escape(err)
        print(f"{safe_code}: {safe_err}" if safe_code else safe_err, file=sys.stderr)
        return True
    if args.json:
        return False
    print_result(verb, payload)
    return True
