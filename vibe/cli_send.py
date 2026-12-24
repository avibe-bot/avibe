"""Agent command protocol for a single message.send control request."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
from typing import Any

from core.send_address import AddressError, SendAddress, parse_address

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


def add_send_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("send", help="Send a message to a Bot or a Session of this Avibe.",
                                   usage=_HELP.splitlines()[0].removeprefix("usage: "), exact_help=_HELP, allow_abbrev=False)
    parser.add_argument("address")
    parser.add_argument("extra", nargs="*")
    parser.add_argument("--text-file", metavar="FILE")
    parser.add_argument("--no-reply", action="store_true")
    parser.add_argument("--when", choices=("now", "next"), default="now")


def _error(line: str) -> int:
    print(" ".join(line.splitlines()), file=sys.stderr)
    return 1


def _refusal(code: str, name: str, number: str | int | None, error: str) -> int:
    if code in {"unknown_address", "bot_not_found", "session_not_found"}:
        error = f'there is no Bot or Session "{name}" here. `vibe who --all` lists them.'
    elif code == "archived":
        error = f"{name} is archived."
    elif code == "wrong_answer":
        error = f"{number} is not a message from {name} to you. The header of a message shows the address to answer."
    elif code == "foreign_address":
        error = f'vibe send reaches Bots and Sessions of this Avibe. "{name}" is neither.'
    elif code == "empty_message":
        error = "there is no text. Give it on standard input or with --text-file."
    elif code == "unsupported_operation":
        error = "the running Avibe service does not know `vibe send` yet. Until Avibe has restarted, use `vibe agent run`."
    return _error(f"Not sent: {error}")


def _uncertain(address: SendAddress) -> int:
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
    request = new_request("message.send", {
        "address": args.address, "message": message, "queue": args.when == "next", "no_reply": args.no_reply,
    })
    try:
        response = internal_client.control_request_sync(request.to_payload(), timeout=ADMISSION_SECONDS + EXECUTION_SECONDS)
    except internal_client.InternalServerUnavailable:
        return _error("Not sent: the Avibe service is not running.")
    except internal_client.InternalServerTimeout:
        return _uncertain(address)
    payload = response["payload"]
    if response["execution"] == "execution_unknown":
        return _uncertain(address)
    if response["exit_code"]:
        error = payload.get("error")
        if not isinstance(error, str) or not error.strip():
            return _uncertain(address)
        return _refusal(payload.get("code", ""), address.name, address.answers, error)
    run = payload.get("run")
    number = run.get("number") if isinstance(run, dict) else None
    if type(number) is not int or number <= 0:
        return _uncertain(address)
    answering = f", answering {address.answers}" if address.answers is not None else ""
    print(f"Sent to {address.name} as {number}{answering}.")
    return 0
