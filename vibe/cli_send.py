"""Agent command protocol for a single message.send control request."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
from pathlib import Path
import sys
from typing import Any
import unicodedata

_HELP = """usage: vibe send ADDRESS [--text-file FILE] [--no-reply] [--when {now,next,later}]
Send a message to a Bot or a Session of this Avibe. The text comes from standard input.
  ADDRESS           product (a Bot), sesr3l8q5w2n7 (a Session), or product/50414 to answer that message
  --text-file FILE  read the text from a UTF-8 file instead
  --no-reply        no answer and no read receipt wanted
  --when now        joins the running Turn, or starts one (default)
  --when next       waits until the running Turn has ended
  --when later      kept up to 30 days, until the other one reads its inbox; wakes nobody
example:
  vibe send product <<'MSG_END'
  The build is done.
  MSG_END
"""

_PARSE_ERROR = "Not sent: {message}. See `vibe send --help`."
#: Single shared confirmation echo for every ``vibe send`` (Session and partner room alike).
SENT_ECHO = "Sent as {address}/{number}{answering}."


def format_sent_echo(address: str, number: int, *, answers: int | None = None) -> str:
    """Format the ``vibe send`` confirmation line (with optional answered message number)."""
    answering = f", answering {answers}" if type(answers) is int and answers > 0 else ""
    return SENT_ECHO.format(address=str(address or "").strip(), number=number, answering=answering)


def add_send_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("send", help="Send a message to a Bot or Session",
                                   usage=_HELP.splitlines()[0].removeprefix("usage: "), exact_help=_HELP,
                                   plain_error=_PARSE_ERROR, allow_abbrev=False)
    parser.add_argument("address")
    parser.add_argument("extra", nargs="*")
    parser.add_argument("--text-file", metavar="FILE")
    parser.add_argument("--no-reply", action="store_true")
    parser.add_argument("--when", choices=("now", "next", "later"), default="now")


def _safe(text: str) -> str:
    return "".join(" " if ch in "\t\r\n" else "" if unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} else ch for ch in text)


def _local_dt(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError
    dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).astimezone()


def _local_time(value: Any, fmt: str = "%m-%d %H:%M") -> str:
    return _local_dt(value).strftime(fmt)


def _error(line: str) -> int:
    print(_safe(" ".join(line.splitlines())), file=sys.stderr)
    return 1


def refusal_text(
    code: str, name: str, number: str | int | None, error: str = "", bots: Any = None, *, later: bool = False,
) -> str | None:
    if later and (
        code == "unsupported_operation"
        or (code == "invalid_control_request" and error == "Invalid Agent Run arguments")
    ):
        return "the running Avibe service does not know --when later yet. Until Avibe has restarted, send it without."
    handles = [b for b in bots if isinstance(b, str) and b] if isinstance(bots, list) else []
    unknown = (
        f'there is no Bot or Session "{name}" here. The Bots are {", ".join(handles)}; a Session goes by its id.'
        if handles else f'there is no Bot or Session "{name}" here. A Session goes by its id.'
    )
    text = (
        unknown
        if code in {"unknown_address", "bot_not_found", "session_not_found"}
        else f"{number} is not a message from {name} to you. The header of a message shows the address to answer."
        if code == "wrong_answer" and number is not None
        else f"you have not read {number} yet. `vibe inbox read {name}/{number}` shows it."
        if code == "unread_answer" and number is not None
        else {
            "archived": f"{name} is archived.",
            "foreign_address": f'vibe send reaches Bots and Sessions of this Avibe. "{name}" is neither.',
            "empty_message": "there is no text. Give it on standard input or with --text-file.",
            "unsupported_operation": "the running Avibe service does not know `vibe send` yet. Until Avibe has restarted, use `vibe agent run`.",
            "deadline_expired": "the service was too busy to take it in time.",
            "service_unavailable": "the Avibe service did not accept the request.",
            "waiting_for_answer": f"{name} is waiting for your answer, and later wakes nobody. Send it without --when later.",
            "needs_session": "--when later needs a Session, run it from inside one.",
        }.get(code)
    )
    return text if text is not None else error if isinstance(error, str) and error.strip() else None


def _refusal(
    code: str, name: str, number: str | int | None, error: str = "", bots: Any = None, *, later: bool = False,
) -> int | None:
    msg = refusal_text(code, name, number, error, bots, later=later)
    return _error(f"Not sent: {msg}") if msg is not None else None


def _has_caller() -> bool:
    from core.caller_context import caller_context_from_env

    return caller_context_from_env() is not None


def _uncertain(*, later: bool = False) -> int:
    word = "kept" if later else "sent"
    tail = " `vibe outbox --all` shows it if so." if _has_caller() else ""
    return _error(f"Not certain: no clear answer came from the service, so this may have been {word}.{tail}")


def _read_text(text_file: str | None) -> str | int:
    try:
        if text_file in (None, "-"):
            try:
                stream = sys.stdin
                data: str | bytes = "" if stream is None or stream.isatty() else (getattr(stream, "buffer", None) or stream).read()
            except UnicodeDecodeError:
                raise
            except (ValueError, OSError):
                data = ""
        else:
            data = Path(text_file).read_bytes() if text_file else ""
        text = data.decode("utf-8") if isinstance(data, bytes) else data
    except UnicodeDecodeError:
        return _error("Not sent: the text is not UTF-8.")
    except (OSError, ValueError) as exc:
        return _error(f"Not sent: the file cannot be read: {getattr(exc, 'strerror', None) or exc}.")
    return text if text.strip() else _refusal("empty_message", "", None, "")


def _waiting_line(waiting: Any, remaining: Any = 0, *, today: date | None = None) -> str | None:
    if not isinstance(waiting, list):
        return None
    today_date = today or datetime.now().astimezone().date()
    shown = []
    for item in waiting:
        if isinstance(item, dict) and type(item.get("number")) is int and item["number"] > 0:
            try:
                dt = _local_dt(item.get("at"))
                stamp = dt.strftime("%H:%M") if dt.date() == today_date else dt.strftime("%m-%d %H:%M")
                shown.append(f"{item['number']} ({stamp})")
            except (TypeError, ValueError):
                pass
    if not shown:
        return None
    older = f" and {remaining} older" if type(remaining) is int and remaining > 0 else ""
    return f"Still waiting there: {', '.join(shown)}{older}. To take one back: vibe outbox withdraw NUMBER"


def cmd_send(args: argparse.Namespace) -> int:
    from core.control_requests import ADMISSION_SECONDS, EXECUTION_SECONDS, new_request
    from core.send_address import AddressError, SendAddress, parse_address
    from vibe import internal_client

    try:
        address = parse_address(args.address)
    except AddressError as exc:
        if exc.code != "unknown_address":
            return _refusal(exc.code, exc.name, exc.suffix, "")
        address = SendAddress(exc.name)
    if args.extra:
        return _error("Not sent: give one address and nothing behind it. The text goes on standard input or into --text-file.")
    if isinstance(message := _read_text(args.text_file), int):
        return message
    later = args.when == "later"
    arguments = {"address": args.address, "message": message, "no_reply": args.no_reply,
                 **({"later": True} if later else {"queue": args.when == "next"})}
    request = new_request("message.send", arguments)
    try:
        response = internal_client.control_request_sync(request.to_payload(), timeout=ADMISSION_SECONDS + EXECUTION_SECONDS)
    except internal_client.InternalServerUnavailable:
        return _error("Not sent: the Avibe service is not running.")
    except internal_client.InternalServerTimeout:
        return _uncertain(later=later)
    payload = response["payload"]
    if response["execution"] == "execution_unknown":
        return _uncertain(later=later)
    if response["exit_code"]:
        number = address.answers if address.answers is not None else payload.get("number")
        rc = _refusal(payload.get("code", ""), address.name, number, payload.get("error", ""), payload.get("bots"), later=later)
        return _uncertain(later=later) if rc is None else rc
    number = (payload.get("number") if payload.get("kept") is True else None) if later else (
        payload["run"].get("number") if isinstance(payload.get("run"), dict) else None
    )
    if type(number) is not int or number <= 0:
        return _uncertain(later=later)
    answering = f", answering {address.answers}" if address.answers is not None else ""
    print(f"Kept for {address.name} as {number}{answering}, until it reads its inbox."
          if later else format_sent_echo(address.name, number, answers=address.answers))
    when_card = payload.get("when")
    if isinstance(when_card, str) and when_card.strip():
        print(f"{address.name}'s when: {_safe(when_card.strip())}")
    if line := _waiting_line(payload.get("waiting"), payload.get("waiting_remaining", 0)):
        print(line)
    return 0
