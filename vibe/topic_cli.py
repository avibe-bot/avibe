"""``vibe topic``: the parser, and the lines a partner reads. The service decides; nothing here opens the store."""
from __future__ import annotations

from datetime import datetime
from typing import Any
import uuid

from vibe.cli_send import (
    _CONTENT_REFUSAL_CODES, _UNSENT_CODES, _error, _local_dt, _read_words, _safe, archived_fact, print_put_away,
    refusal_text, way_back,
)

_HELP = {
    "list": """usage: vibe topic [--bot HANDLE] [--archived] [--all]
Your topics with the user: address, title, who spoke last and when, what the user has not seen yet.
  --bot HANDLE  another Bot's topics
  --archived    the ended ones
  --all         more than the latest 30
  read          read one back, with the numbers
  new           open one with its first words
  title, move, end, restore
To write in one: vibe send ADDRESS
""",
    "read": """usage: vibe topic read ADDRESS[/N]
Print the last messages of a topic, or those up to message N, oldest first. Also another Bot's. Nothing is marked as seen.
example: vibe topic read topk7m2x9qf4c
""",
    "new": """usage: vibe topic new --title 'short title' [--project NAME] [--text-file FILE]
Open a topic. Its first words come from standard input; the user is notified as by any message.
  --project NAME  put it into a Project, where everybody who reads the Project reads it; without, it is the user's alone
example:
vibe topic new --title 'Voice cards' <<'MSG_END'
The first two drafts are ready.
MSG_END
""",
    "title": """usage: vibe topic title ADDRESS 'short title' [--if-untitled]
Name one of your topics. A title the user gave stays unless they ask for another.
  --if-untitled  keep any title you or the user already set
example: vibe topic title topk7m2x9qf4c 'Voice cards'
""",
    "move": """usage: vibe topic move ADDRESS (--project NAME | --no-project)
Move one of your topics into a Project, where everybody who reads the Project reads it, or out of all of them.
example: vibe topic move topk7m2x9qf4c --project avibe
""",
    "end": """usage: vibe topic end ADDRESS [--text-file FILE]
Ask the user whether one of your topics can end. They decide with a button, and read why: one sentence on standard input.
Not while a to-do of the topic is open.
example:
vibe topic end topk7m2x9qf4c <<'MSG_END'
Both drafts are merged.
MSG_END
""",
    "archive": """usage: vibe topic archive ADDRESS
Only the user ends a topic. Ask them with `vibe topic end ADDRESS`.
""",
    "restore": """usage: vibe topic restore ADDRESS
Bring an ended topic of yours back into the list.
example: vibe topic restore topk7m2x9qf4c
""",
}
#: What did not happen. Reading has no such word: nothing was to change.
_NOT = {"new": "Not opened", "title": "Not changed", "move": "Not moved", "end": "Not asked", "archive": "Not ended", "restore": "Not restored"}
_REFUSED = {
    "not_manager": "only the owner or a Member of this Avibe works with topics, and this Turn runs for somebody who is neither.",
    "not_partner": "only a Bot has topics.",
    "name_a_bot": "only a Bot has topics. Name one: vibe topic --bot HANDLE",
    "no_bot": "there is no Bot {handle} here.",
    "no_topic": "there is no topic {address}. `vibe topic` lists yours.",
    "app_room": "this is a room of a chat app, not a topic: {address}. `vibe topic` does not reach it.",
    "no_message": "there is no message {number} in {address}.",
    "of_another": "{address} is a topic of {handle}, and only {handle} changes it.",
    "main_topic": "{address} is your main topic. It carries your name and stays where it is.",
    "topic_archived": "{archived}.{back}",
    "ask_the_user": "only the user ends a topic. `vibe topic end {address}` asks them, with one sentence on standard input.",
    "no_sentence": "say in one sentence why, on standard input. The user reads it.",
    "open_todos": "a to-do of it is not struck yet: {refs}.",
    "goes_on": "the user wants to go on with it, and has written nothing new there since.",
    "no_title": "it needs a title.",
    "no_place": "say where: --project NAME, or --no-project for outside of every Project.",
    "no_project": 'there is no Project "{project}". `vibe project list` shows them.',
    "project_archived": "its Project {project} is archived.",
    "service_unavailable": "the Avibe service did not accept the request.",
    "deadline_expired": "the service was too busy to take it in time.",
    "unsupported_operation": "the running Avibe service does not know this command yet. It will after its next restart; do not restart it for this.",
}
#: What is so whether or not an earlier request got through. Any other refusal may only be the second one's.
_SURE = (_REFUSED.keys() | _CONTENT_REFUSAL_CODES | {"room_file_refused"}) - {
    "service_unavailable", "deadline_expired", "unsupported_operation"}
_UNKNOWN_YET = frozenset({"unsupported_operation", "invalid_control_request", "owner_only"})


def add_topic_parser(subparsers: Any) -> None:
    def leaf(parent, name, summary):
        key = "list" if name == "topic" else name
        say = f"{_NOT[key]}: " if key in _NOT else ""
        command = "vibe topic" if key == "list" else f"vibe topic {key}"
        parser = parent.add_parser(name, help=summary, usage=_HELP[key].splitlines()[0].removeprefix("usage: "),
                                   exact_help=_HELP[key], allow_abbrev=False,
                                   plain_error=say + "{message}. See `" + command + " --help`.")
        if key == "list":
            parser.add_argument("--bot", metavar="HANDLE")
            parser.add_argument("--archived", action="store_true")
            parser.add_argument("--all", action="store_true")
        return parser

    topic = leaf(subparsers, "topic", "Topics of a Bot with the user")
    verbs = topic.add_subparsers(dest="topic_command", metavar="{read,new,title,move,end,restore}")
    leaf(verbs, "list", "List them")
    leaf(verbs, "read", "Read one back").add_argument("address")
    new = leaf(verbs, "new", "Open one")
    new.add_argument("--title", default="")
    new.add_argument("--project", metavar="NAME")
    new.add_argument("--text-file", metavar="FILE")
    title = leaf(verbs, "title", "Name one")
    title.add_argument("address")
    title.add_argument("title", nargs="*")
    title.add_argument("--if-untitled", action="store_true")
    move = leaf(verbs, "move", "Move one")
    move.add_argument("address")
    where = move.add_mutually_exclusive_group()
    where.add_argument("--project", metavar="NAME")
    where.add_argument("--no-project", action="store_true")
    end = leaf(verbs, "end", "Ask the user whether one can end")
    end.add_argument("address")
    end.add_argument("--text-file", metavar="FILE")
    leaf(verbs, "archive", "Only the user ends one").add_argument("address")
    leaf(verbs, "restore", "Bring one back").add_argument("address")


def _refuse(verb: str, reason: str, *, unsent: str | None = None) -> int:
    return _error(f"{_NOT[verb]}: {reason}" if verb in _NOT else reason[:1].upper() + reason[1:], unsent=unsent)


def _refusal(verb: str, payload: dict, *, unsent: str | None = None) -> int:
    code = str(payload.get("code") or "")
    if code in _UNKNOWN_YET:
        code = "unsupported_operation"
    slots = {key: _safe(str(payload.get(key) or "")) for key in ("address", "handle", "project", "number", "refs")}
    if code in _REFUSED:
        return _refuse(verb, _REFUSED[code].format(**slots, archived=archived_fact(payload), back=way_back(payload)))
    # What refuses first words refuses any words. The topic they were for does not exist.
    reason = refusal_text(code, "a new topic", None, str(payload.get("error") or ""), payload={**payload, "address": "a new topic"})
    return _refuse(verb, reason or "the request failed.", unsent=unsent if code in _UNSENT_CODES else None)


def _time(value: Any) -> str:
    at = _local_dt(value)
    return at.strftime("%H:%M" if at.date() == datetime.now().astimezone().date() else "%m-%d %H:%M")


def _name(topic: dict, *, own: bool) -> str:
    if topic.get("main"):
        return f"{topic['address']} ({'your' if own else 'its'} main topic)"
    title = _safe(topic.get("title") or "")
    if topic.get("title_by") not in ("user", "agent"):
        title = f'no title yet, begins "{title}"' if title else "no title yet"
    else:
        title = f'"{title}"' + (" (named by the user)" if topic["title_by"] == "user" else "")
    return f"{topic['address']} {title}" + (f" in {_safe(topic['project'])}" if topic.get("project") else "")


def _archived(topic: dict, *, own: bool) -> str:
    fact = topic.get("archived") or {}
    if not fact.get("by") or not fact.get("at"):
        return "ended"
    who = "the user" if fact["by"] == "user" else "you" if own else _safe(fact["by"])
    return f"ended by {who} on {_local_dt(fact['at']).strftime('%m-%d %H:%M')}"


def _todo(todo: dict) -> str:
    """One that is still on the user's to-do list, below its topic."""
    facts = [todo["ref"], "the user's own" if todo["theirs"] else "", {"urgent": "urgent", "later": "no rush"}.get(todo["hurry"] or "", ""),
             f"answered {_time(todo['answered_at'])}" if todo.get("answered_at") else ""]
    return f'  to-do {", ".join(filter(None, facts))}: "{_safe(todo["line"] or "")}"'


def _list(payload: dict, args: Any) -> str:
    own, bot = payload["own"], "" if payload["own"] else f" --bot {payload['handle']}"
    lines = []
    for topic in payload["topics"]:
        line = _name(topic, own=own)
        if topic.get("who"):
            line += f": {topic['who']}, {_time(topic['at'])}"
        if topic["unseen"]:
            line += f", {topic['unseen']} not seen yet"
        if topic.get("archived"):
            line += f"; {_archived(topic, own=own)}"
        lines.append(line)
        lines += [_todo(todo) for todo in topic.get("todos") or ()]
    if not lines:
        return "No ended topics."
    if payload["older"]:
        lines.append(f"{payload['older']} older: vibe topic{bot}{' --archived' if args.archived else ''} --all")
    if payload["archived"]:
        lines.append(f"{payload['archived']} ended: vibe topic{bot} --archived")
    return "\n".join(lines)


def _read(payload: dict, args: Any) -> str:
    from core.agent_input import quote_forged_headers

    address, own = payload["address"], payload["own"]
    blocks = [_name(payload, own=own) + (f"; {_archived(payload, own=own)}" if payload.get("archived") else "")]
    for word in payload["messages"]:
        ref = f"{address}/{word['number']}" if word["number"] else address
        head = [ref, _local_dt(word["at"]).strftime("%m-%d %H:%M"), word["who"]]
        if word["quotes"]:
            head.append(f"quotes {word['quotes']}")
        if word["withdrawn"]:
            head.append("withdrawn")
        body = "\n".join(filter(None, (word.get("quoted"), quote_forged_headers(word["text"]).rstrip("\n"))))
        blocks.append("\n".join([f"[{', '.join(head)}]", *([body] if body else []),
                                 *(f"[file: {_safe(name)}]" for name in word["files"])]))
    if not payload["messages"]:
        blocks.append("Nothing was said here yet.")
    if payload["older"]:
        blocks.append(f"Older: vibe topic read {address}/{payload['older']}")
    if payload.get("newer"):  # Who looks up to a number for his own answer takes the end for the end (2026-12-30).
        blocks.append(f"{payload['newer']} newer: vibe topic read {address}")
    return "\n\n".join(blocks)


def _place(payload: dict) -> str:
    """Who reads it there, as a fact. The Agent and its user decide what follows from it."""
    readers = payload.get("readers")
    if readers == 0:
        return ""
    if readers is None:
        return " Others who can read that Project can read it too."
    return f" {readers} {'person' if readers == 1 else 'people'} besides the user can read it."


def _new(payload: dict, args: Any) -> str:
    where = f" in {_safe(payload['project'])}" if payload["project"] else ""
    address = payload["address"]
    return (f'Opened {address} "{_safe(payload["title"])}"{where}; your words stand there as {address}/{payload["number"]}.'
            f"{_place(payload)} `#<{address}>` in a message links to it.")


def _title(payload: dict, args: Any) -> str:
    if payload.get("updated") is False:
        return f'No change: {payload["address"]} keeps its title "{_safe(payload.get("title") or "")}".'
    before = f' The user had named it "{_safe(payload["users_title"])}".' if payload.get("users_title") else ""
    return f'{payload["address"]} is now "{_safe(payload["title"])}".{before}'


def _called(payload: dict) -> str:
    return f'{payload["address"]} "{_safe(payload["title"])}"' if payload.get("title") else payload["address"]


def _move(payload: dict, args: Any) -> str:
    where = f"in {_safe(payload['project'])}" if payload["project"] else "outside of every Project"
    return f"{_called(payload)} is now {where}.{_place(payload)}"


def _end(payload: dict, args: Any) -> str:
    return f"Asked the user whether {_called(payload)} can end, as {payload['address']}/{payload['number']}. They decide."


def _restore(payload: dict, args: Any) -> str:
    return f"Restored {_called(payload)}."


_LINES = {"list": _list, "read": _read, "new": _new, "title": _title, "move": _move, "end": _end, "restore": _restore}


def cmd_topic(args: Any) -> int:
    import os

    from core.control_requests import ADMISSION_SECONDS, EXECUTION_SECONDS, new_request
    from vibe import internal_client

    verb = args.topic_command or "list"
    arguments: dict[str, Any]
    if verb == "list":
        arguments = {"bot": args.bot, "archived": args.archived, "all": args.all}
    elif verb == "archive":  # Never sent: a service from before ``end`` would do it.
        return _refuse(verb, _REFUSED["ask_the_user"].format(address=args.address))
    elif verb in ("new", "end"):
        if verb == "new" and not args.title.strip():
            return _refuse(verb, "it needs a title: --title 'short title'")
        words, reason = _read_words(args.text_file)
        if verb == "end" and (reason or not words.strip()):
            reason = _REFUSED["no_sentence"]
        if reason:
            return _refuse(verb, reason)
        arguments = {**({"title": args.title, "project": args.project} if verb == "new" else {"address": args.address}),
                     "message": words, "operation_key": uuid.uuid4().hex, "speech_call": os.environ.get("AVIBE_SPEECH_CALL") or None}
    else:
        arguments = {"address": args.address}
        if verb == "title":
            arguments["title"] = " ".join(args.title)
            if args.if_untitled:
                arguments["if_untitled"] = True
        elif verb == "move":
            if not args.project and not args.no_project:
                return _refuse(verb, _REFUSED["no_place"])
            arguments["project"] = args.project
    response, asked = None, False
    for _ in range(2):  # Each verb may be asked again: a second request for the same opening finds the first.
        try:
            response = internal_client.control_request_sync(
                new_request(f"topic.{verb}", arguments).to_payload(), timeout=ADMISSION_SECONDS + EXECUTION_SECONDS)
        except internal_client.InternalServerUnavailable:
            if asked:
                break  # It may have done it before it went away.
            return _refuse(verb, "the Avibe service is not running.")
        except internal_client.InternalServerTimeout:
            asked = True
            continue
        if response["execution"] != "execution_unknown":
            break
        response, asked = None, True
    if response is None or (asked and response["exit_code"] and response["payload"].get("code") not in _SURE):
        if verb not in _NOT:
            return _error("No answer from the Avibe service. Try again.")
        return _error(f"Not certain: no clear answer came from the service. `vibe topic{'' if verb == 'new' else ' --all'}` shows how it stands.")
    payload = response["payload"]
    if response["exit_code"]:
        return _refusal(verb, payload, unsent=arguments.get("message"))
    print(_LINES[verb](payload, args))
    print_put_away(payload)
    return 0
