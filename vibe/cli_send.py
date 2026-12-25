"""Agent command protocol for a single message.send control request."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
from typing import Any
import unicodedata

_HELP = """usage: vibe send ADDRESS [--text-file FILE] [--no-reply] [--when {now,next}]
Send a message to a Bot or a Session of this Avibe. The text comes from standard input.
  ADDRESS            product (a Bot), sesr3l8q5w2n7 (a Session), or product/50414 to answer that message
  --text-file FILE   read the text from a UTF-8 file instead
  --no-reply         no answer and no read receipt wanted
  --when {now,next}  now: joins the running Turn, or starts one (default); next: waits until the running Turn has ended
example:
  vibe send product <<'MSG_END'
  The build is done.
  MSG_END
"""


_PARSE_ERROR = "Not sent: {message}. See `vibe send --help`."


def add_send_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("send", help="Send a message to a Bot or Session",
                                   usage=_HELP.splitlines()[0].removeprefix("usage: "), exact_help=_HELP,
                                   plain_error=_PARSE_ERROR, allow_abbrev=False)
    parser.add_argument("address")
    parser.add_argument("extra", nargs="*")
    parser.add_argument("--text-file", metavar="FILE")
    parser.add_argument("--no-reply", action="store_true")
    parser.add_argument("--when", choices=("now", "next"), default="now")


def _safe(text: str) -> str:
    return "".join(" " if ch in "\t\r\n" else "" if unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} else ch for ch in text)


def _error(line: str) -> int:
    print(_safe(" ".join(line.splitlines())), file=sys.stderr)
    return 1


def refusal_text(code: str, name: str, number: str | int | None, error: str = "", bots: Any = None) -> str | None:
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
        else {
            "archived": f"{name} is archived.",
            "foreign_address": f'vibe send reaches Bots and Sessions of this Avibe. "{name}" is neither.',
            "empty_message": "there is no text. Give it on standard input or with --text-file.",
            "unsupported_operation": "the running Avibe service does not know `vibe send` yet. Until Avibe has restarted, use `vibe agent run`.",
            "deadline_expired": "the service was too busy to take it in time.",
            "service_unavailable": "the Avibe service did not accept the request.",
        }.get(code)
    )
    return text if text is not None else error if isinstance(error, str) and error.strip() else None


def _refusal(code: str, name: str, number: str | int | None, error: str = "", bots: Any = None) -> int | None:
    msg = refusal_text(code, name, number, error, bots)
    return _error(f"Not sent: {msg}") if msg is not None else None


def _uncertain() -> int:
    return _error("Not certain: no clear answer came from the service, so this may have been sent.")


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
    request = new_request("message.send", {
        "address": args.address, "message": message, "queue": args.when == "next", "no_reply": args.no_reply,
    })
    try:
        response = internal_client.control_request_sync(request.to_payload(), timeout=ADMISSION_SECONDS + EXECUTION_SECONDS)
    except internal_client.InternalServerUnavailable:
        return _error("Not sent: the Avibe service is not running.")
    except internal_client.InternalServerTimeout:
        return _uncertain()
    payload = response["payload"]
    if response["execution"] == "execution_unknown":
        return _uncertain()
    if response["exit_code"]:
        number = address.answers if address.answers is not None else payload.get("number")
        rc = _refusal(payload.get("code", ""), address.name, number, payload.get("error", ""), payload.get("bots"))
        return _uncertain() if rc is None else rc
    run = payload.get("run")
    number = run.get("number") if isinstance(run, dict) else None
    if type(number) is not int or number <= 0:
        return _uncertain()
    answering = f", answering {address.answers}" if address.answers is not None else ""
    print(f"Sent to {address.name} as {number}{answering}.")
    return 0
