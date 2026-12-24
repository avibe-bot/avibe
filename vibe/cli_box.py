"""Agent command protocol for inbox and outbox control requests."""

from __future__ import annotations

import argparse
import re
import sys
from typing import Any

from vibe.cli_send import _error, _local_time, _safe

_HELP = {
    "inbox.list": """usage: vibe inbox [ADDRESS] [--q WORDS] [--all]
Show what is unread for this Session: from whom, how many, since when; never the text.
  ADDRESS    filter by sender (Bot, Session id, or pattern with *)
  --q WORDS  search messages you have read in the last 30 days
  --all      list messages from the last 30 days instead of unread counts
  read       read unread messages, or one by ADDRESS/NUMBER
example: vibe inbox --all\n""",
    "inbox.read": """usage: vibe inbox read [ADDRESS]
Read unread messages for this Session, or reread one by ADDRESS/NUMBER.
  ADDRESS  sender (product, sesr3l8q5w2n7, or *), or product/50414 for one message
example: vibe inbox read product/50414\n""",
    "outbox.list": """usage: vibe outbox [ADDRESS] [--q WORDS] [--all]
Show what the other one does not have yet, or what could not be delivered.
  ADDRESS    filter by receiver (Bot, Session id, or pattern with *)
  --q WORDS  search what you have sent in the last 30 days
  --all      list all sent messages from the last 30 days
  withdraw   take back a message the other one has not received yet, by NUMBER
example: vibe outbox --all\n""",
    "outbox.withdraw": """usage: vibe outbox withdraw NUMBER
Take back a message the other one has not received yet.
  NUMBER  message number shown by `vibe send` or `vibe outbox`
example: vibe outbox withdraw 50415\n""",
}


def add_box_parsers(subparsers: Any) -> None:
    from vibe.cli import VibeArgumentParser

    def _num(v: str) -> int:
        if re.fullmatch(r"[1-9][0-9]{0,18}", v) and int(v) < 2**63:
            return int(v)
        raise argparse.ArgumentTypeError(f"invalid message number: {v!r}")

    for name, verb, sub_op, summary in (
        ("inbox", "read", "inbox.read", "Show unread and received Session messages"),
        ("outbox", "withdraw", "outbox.withdraw", "Show waiting or sent Session messages"),
    ):
        list_op = f"{name}.list"
        p = subparsers.add_parser(name, help=summary, usage=_HELP[list_op].splitlines()[0][7:],
                                  exact_help=_HELP[list_op], allow_abbrev=False)
        for arg, kw in (("address", {"nargs": "?"}), ("--q", {"metavar": "WORDS"}), ("--all", {"action": "store_true"})):
            p.add_argument(arg, **kw)
        p.set_defaults(box_op=list_op)
        sub = VibeArgumentParser(prog=f"vibe {name} {verb}", usage=_HELP[sub_op].splitlines()[0][7:],
                                 exact_help=_HELP[sub_op], allow_abbrev=False)
        sub.add_argument("address", nargs="?") if verb == "read" else sub.add_argument("number", type=_num, metavar="NUMBER")
        sub.set_defaults(box_op=sub_op)
        base = p.parse_known_args
        p.parse_known_args = lambda a=None, ns=None, _v=verb, _s=sub, _b=base: _s.parse_known_args(a[1:], ns) if a and a[0] == _v else _b(a, ns)


def _name(addr: Any, *, cli: bool = True) -> str:
    if addr is None and cli:
        return "(the CLI)"
    if isinstance(addr, str) and addr:
        return _safe(addr)
    raise ValueError


def _pos(value: Any) -> int:
    if type(value) is int and value > 0:
        return value
    raise ValueError


def _refusal(op: str, payload: dict[str, Any], args: argparse.Namespace) -> int:
    code = payload.get("code")
    if code == "needs_session":
        return _error("This needs a Session: run it from inside one.")
    if code == "already_read":
        return _error(f"Not withdrawn: {_name(payload.get('address'), cli=False)} has it already.")
    if code == "invalid_address":
        return _error(f'Invalid address "{_safe(args.address)}".' if isinstance(getattr(args, "address", None), str) else "Invalid address.")
    if code == "deadline_expired":
        return _error("Not withdrawn: the service was too busy to take it in time." if op == "outbox.withdraw" else "The service was too busy to take it in time.")
    if code == "service_unavailable":
        return _error("Not withdrawn: the Avibe service did not accept the request." if op == "outbox.withdraw" else "The Avibe service did not accept the request.")
    if code in {"not_to_you", "not_yours", "not_delivered"}:
        n = _pos(payload.get("number", getattr(args, "number", None)))
        return _error({"not_to_you": f"There is no message {n} for you.",
                       "not_yours": f"Not withdrawn: {n} is not a message of yours.",
                       "not_delivered": f"Not withdrawn: {n} was not delivered, so there is nothing to take back."}[code])
    detail = next((v for v in (payload.get("error"), code) if isinstance(v, str) and v.strip()), None)
    if detail is not None:
        return _error(f"Not withdrawn: {detail}" if op == "outbox.withdraw" else detail)
    raise ValueError


def _render(op: str, payload: dict[str, Any], args: argparse.Namespace) -> str:
    if op == "outbox.withdraw":
        n, already, name = _pos(payload["number"]), payload["already"], _name(payload.get("address"), cli=False)
        if type(already) is not bool:
            raise ValueError
        return f"Withdrawn already: {n} to {name}.\n" if already else f"Withdrawn: {n} to {name}. It was not read.\n"
    empty = "Nothing found.\n" if args.address is not None else "Nothing unread.\n"
    if op == "inbox.read":
        items, rem = payload["items"], payload["remaining"]
        if not isinstance(items, list) or type(rem) is not int or rem < 0 or (rem and not items):
            raise ValueError
        if not items:
            return empty
        blocks = [f"[{_name(i.get('address'))}/{_pos(i['number'])}, {_local_time(i['at'])}]\n{i['text']}"
                  + ("" if i["text"].endswith("\n") else "\n") for i in items if isinstance(i["text"], str)]
        if len(blocks) != len(items):
            raise ValueError
        return "\n".join(blocks) + (f"\n{rem} more unread: `vibe inbox read` again.\n" if rem else "")
    has_q = bool((args.q or "").strip())
    if op == "inbox.list" and not args.all and not has_q:
        unread, senders = payload["unread"], payload["senders"]
        if type(unread) is not int or unread < 0 or not isinstance(senders, list) or bool(unread) != bool(senders):
            raise ValueError
        rows = [(_name(s.get("address")), _pos(s["count"]), _local_time(s["since"])) for s in senders]
        return ("\n".join([f"{unread} unread.", *(f"{n:<{max(len(r[0]) for r in rows)}}  {c}, since {t}" for n, c, t in rows)]) + "\n") if rows else empty
    items = payload["items"]
    if not isinstance(items, list):
        raise ValueError
    rows = [(str(_pos(i["number"])), _local_time(i["at"]), _name(i.get("address")), _safe(i["state"]).replace("_", " "), _safe(i["text"]) if i.get("text") else "")
            for i in items if isinstance(i["state"], str) and i["state"] and (i.get("text") is None or isinstance(i["text"], str))]
    if len(rows) != len(items):
        raise ValueError
    if rows:
        sw = max(8 if op == "inbox.list" else 13, *(len(r[3]) for r in rows))
        nw, aw = max(len(r[0]) for r in rows), max(len(r[2]) for r in rows)
        lines = [f"{n:>{nw}}  {t}  {a:<{aw}}  {s:<{sw}}  {x}" if x else f"{n:>{nw}}  {t}  {a:<{aw}}  {s}" for n, t, a, s, x in rows]
    else:
        lines = ["Nothing open." if op == "outbox.list" and not args.all and not has_q and args.address is None else "Nothing found."]
    if op == "inbox.list" and has_q:
        if type(u := payload.get("unsearched")) is not int or u < 0:
            raise ValueError
        if u > 0:
            lines.append(f"{u} unread message{' was' if u == 1 else 's were'} not searched.")
    return "\n".join(lines) + "\n"


def cmd_box(args: argparse.Namespace) -> int:
    from core.control_requests import ADMISSION_SECONDS, EXECUTION_SECONDS, new_request
    from vibe import internal_client

    op = args.box_op
    arguments = {"number": args.number} if op == "outbox.withdraw" else {"address": args.address} if op == "inbox.read" else {"address": args.address, "q": args.q, "all": args.all}
    try:
        response = internal_client.control_request_sync(new_request(op, arguments).to_payload(), timeout=ADMISSION_SECONDS + EXECUTION_SECONDS)
        if response["execution"] == "execution_unknown":
            raise ValueError
        if response["exit_code"]:
            return _refusal(op, response["payload"], args)
        sys.stdout.write(_render(op, response["payload"], args))
        return 0
    except internal_client.InternalServerUnavailable:
        return _error("Not withdrawn: the Avibe service is not running." if op == "outbox.withdraw" else "The Avibe service is not running.")
    except (internal_client.InternalServerTimeout, KeyError, TypeError, ValueError):
        return _error({"inbox.read": "Not certain: no clear answer came from the service. `vibe inbox read` and `vibe inbox --all` show what became of it.",
                       "outbox.withdraw": "Not certain: no clear answer came from the service. `vibe outbox --all` shows what became of it."}.get(op, "No answer from the Avibe service. Try again."))
