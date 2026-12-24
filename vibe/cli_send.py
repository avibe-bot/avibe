"""Agent command protocol for a single message.send control request."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
from typing import Any
import unicodedata

from core.send_address import AddressError, SendAddress, parse_address

_HELP = """usage: vibe send ADDRESS [--text-file FILE] [--no-reply] [--when {now,next,later}]
Send a message to a Bot or a Session of this Avibe. The text comes from standard input.
  ADDRESS           product (a Bot), sesr3l8q5w2n7 (a Session), or product/50414 to answer that message
  --text-file FILE  read the text from a UTF-8 file instead
  --no-reply        no answer and no read receipt wanted
  --when now        joins the running Turn, or starts one (default)
  --when next       waits until the running Turn has ended
  --when later      kept until the other one reads its inbox; wakes nobody
example:
  vibe send product <<'MSG_END'
  The build is done.
  MSG_END
"""


def add_send_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("send", help="Send a message to a Bot or a Session of this Avibe.",
                                   usage=_HELP.splitlines()[0].removeprefix("usage: "), exact_help=_HELP, allow_abbrev=False)
    parser.add_argument("address")
    parser.add_argument("extra", nargs="*")
    parser.add_argument("--text-file", metavar="FILE")
    parser.add_argument("--no-reply", action="store_true")
    parser.add_argument("--when", choices=("now", "next", "later"), default="now")


def _safe(text: str) -> str:
    return "".join(" " if ch in "\t\r\n" else "" if unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} else ch for ch in text)


def _error(line: str) -> int:
    print(_safe(" ".join(line.splitlines())), file=sys.stderr)
    return 1


def _refusal(code: str, name: str, number: str | int | None, error: str = "") -> int | None:
    text = (
        f'there is no Bot or Session "{name}" here. `vibe who --all` lists them.'
        if code in {"unknown_address", "bot_not_found", "session_not_found"}
        else f"you have not read {number} yet. `vibe inbox read {name}/{number}` shows it."
        if code == "unread_answer" and number is not None
        else {
            "archived": f"{name} is archived.",
            "wrong_answer": f"{number} is not a message from {name} to you. The header of a message shows the address to answer.",
            "foreign_address": f'vibe send reaches Bots and Sessions of this Avibe. "{name}" is neither.',
            "empty_message": "there is no text. Give it on standard input or with --text-file.",
            "unsupported_operation": "the running Avibe service does not know `vibe send` yet. Until Avibe has restarted, use `vibe agent run`.",
            "waiting_for_answer": f"{name} waits for an answer from you, and later would wake nobody.",
            "needs_session": "--when later needs a Session, run it from inside one.",
        }.get(code)
    )
    msg = text if text is not None else error if isinstance(error, str) and error.strip() else None
    return _error(f"Not sent: {msg}") if msg is not None else None


def _uncertain(address: SendAddress, *, later: bool = False) -> int:
    if later:
        return _error("Not certain: no clear answer came from the service, so this may have been kept. `vibe outbox --all` shows it if so.")
    # Only a lost reply needs a local lookup. Never bootstrap, migrate or
    # resubmit. Do not guess the kind of an ambiguous name from its spelling.
    from core.bots import bot_session_id
    from storage.db import sqlite_engine_scope

    line = "Not certain: no clear answer came from the service, so this may have been sent."
    try:
        with sqlite_engine_scope(read_only=True) as engine, engine.connect() as conn:
            target = address.target(conn)
    except Exception:
        return _error(line)
    receiver = target.get("session_id") or bot_session_id(target["bot"])
    return _error(f"{line} Look for it in `vibe runs list --session-id {receiver}` before you send it again.")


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
    from vibe import internal_client

    try:
        address = parse_address(args.address)
    except AddressError as exc:
        return _refusal(exc.code, exc.name, exc.suffix, "")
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
        return _uncertain(address, later=later)
    payload = response["payload"]
    if response["execution"] == "execution_unknown":
        return _uncertain(address, later=later)
    if response["exit_code"]:
        number = address.answers if address.answers is not None else payload.get("number")
        rc = _refusal(payload.get("code", ""), address.name, number, payload.get("error", ""))
        return _uncertain(address, later=later) if rc is None else rc
    number = (payload.get("number") if payload.get("kept") is True else None) if later else (
        payload["run"].get("number") if isinstance(payload.get("run"), dict) else None
    )
    if type(number) is not int or number <= 0:
        return _uncertain(address, later=later)
    answering = f", answering {address.answers}" if address.answers is not None else ""
    print(f"Kept for {address.name} as {number}{answering}. It wakes nobody: {address.name} sees with its next input that something is unread."
          if later else f"Sent to {address.name} as {number}{answering}.")
    if isinstance(when := payload.get("when"), str) and when:
        print(f"{address.name} on when to write to it: {_safe(when)}")
    return 0
