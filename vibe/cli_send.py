"""Agent command protocol for a single message.send control request."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
import os
from pathlib import Path
import sys
from typing import Any, Mapping
import unicodedata
import uuid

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

#: Room refusal sentences (Piece A / ``speaks_by_send``); every word lives in one catalog.
ROOM_REFUSALS = {
    "room_not_found": "there is no topic {address}.",
    "room_no_live_turn": "{handle} can speak only while a Turn of {handle} is running.",
    "room_no_live_turn_generic": "this partner can speak only while a Turn of it is running.",
    "room_background": "a command in the background cannot speak in {address}. Send it from the Turn itself.",
    "room_stopped": "this Turn was stopped.",
    "room_archived": "topic {address} is archived.",
    "room_wrong_answer": "{number} is not a message in {address}. The first line of an input shows the address to answer.",
    "room_too_long": "the message is too long; the limit is {limit} characters.",
    "room_too_long_generic": "the message is too long.",
    "room_silent": "a message cannot contain <silent>. To say nothing, send nothing.",
    "room_secret_request": "{address} cannot show a request for a secret. Ask for it in {handle}, or with `vibe vault request`.",
    "room_secret_request_generic": "{address} cannot show a request for a secret. Ask for it with `vibe vault request`.",
    "room_when": "--when is for messages to Sessions. Send to {address} without it.",
    "room_file_unavailable": "{file} was not found or could not be read.",
    "room_file_other": "{file} cannot be attached ({reason}).",
    "room_unavailable": "the message could not be saved. Try again.",
    "room_old_service": "the running Avibe service does not know this way of speaking yet. It will after its next restart; do not restart it for this.",
}
#: Refusal codes that rest strictly on the message words/flags themselves (safe to report after an unclear first try).
_CONTENT_REFUSAL_CODES = frozenset({
    "room_too_long",
    "room_silent",
    "room_secret_request",
    "room_when",
    "room_wrong_answer",
    "empty_message",
})
ROOM_UNCERTAIN = (
    "Not certain: no clear answer came from the service. "
    "These words may already stand in {address}; if you send them again, they may stand there twice."
)


def format_sent_echo(address: str, number: int, *, answers: int | None = None) -> str:
    """Format the ``vibe send`` confirmation line (with optional answered message number)."""
    answering = f", answering {answers}" if type(answers) is int and answers > 0 else ""
    return SENT_ECHO.format(address=str(address or "").strip(), number=number, answering=answering)


def add_send_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("send", help="Send a message to a Bot or Session",
                                   usage=_HELP.splitlines()[0].removeprefix("usage: "), exact_help=_HELP,
                                   plain_error=_PARSE_ERROR, allow_abbrev=False)
    parser.add_argument("address")
    parser.add_argument("extra", nargs="*", default=[])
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


def _room_refusal_text(
    code: str, name: str, number: str | int | None, payload: Mapping[str, Any] | None,
) -> str | None:
    data = payload if isinstance(payload, Mapping) else {}
    addr = str(data.get("address") or name or "").strip()
    handle = str(data.get("handle") or "").strip()
    if code == "room_not_found":
        return ROOM_REFUSALS["room_not_found"].format(address=addr)
    if code == "room_no_live_turn":
        if handle:
            return ROOM_REFUSALS["room_no_live_turn"].format(handle=handle)
        return ROOM_REFUSALS["room_no_live_turn_generic"]
    if code == "room_background":
        return ROOM_REFUSALS["room_background"].format(address=handle or addr)
    if code == "room_stopped":
        return ROOM_REFUSALS["room_stopped"]
    if code == "room_archived":
        return ROOM_REFUSALS["room_archived"].format(address=addr)
    if code == "room_wrong_answer":
        ref = data.get("number")
        if ref is None:
            ref = number
        if ref is not None and addr:
            return ROOM_REFUSALS["room_wrong_answer"].format(number=ref, address=addr)
    if code == "room_too_long":
        limit = data.get("limit")
        if type(limit) is int and limit > 0:
            return ROOM_REFUSALS["room_too_long"].format(limit=limit)
        return ROOM_REFUSALS["room_too_long_generic"]
    if code == "room_silent":
        return ROOM_REFUSALS["room_silent"]
    if code == "room_secret_request":
        if handle:
            return ROOM_REFUSALS["room_secret_request"].format(address=addr, handle=handle)
        return ROOM_REFUSALS["room_secret_request_generic"].format(address=addr)
    if code == "room_when":
        return ROOM_REFUSALS["room_when"].format(address=addr)
    if code == "room_file_refused":
        file_path = str(data.get("file") or "").strip() or "a file"
        reason = str(data.get("reason") or "").strip()
        if reason in {"unavailable", "not_registered"}:
            return ROOM_REFUSALS["room_file_unavailable"].format(file=file_path)
        return ROOM_REFUSALS["room_file_other"].format(file=file_path, reason=reason or "refused")
    if code == "room_unavailable":
        return ROOM_REFUSALS["room_unavailable"]
    return None


def refusal_text(
    code: str,
    name: str,
    number: str | int | None,
    error: str = "",
    bots: Any = None,
    *,
    later: bool = False,
    payload: Mapping[str, Any] | None = None,
    speech_call: bool = False,
) -> str | None:
    if later and not speech_call and (
        code == "unsupported_operation"
        or (code == "invalid_control_request" and error == "Invalid Agent Run arguments")
    ):
        return "the running Avibe service does not know --when later yet. Until Avibe has restarted, send it without."
    if speech_call and code == "invalid_control_request" and error == "Invalid Agent Run arguments":
        return ROOM_REFUSALS["room_old_service"]
    if (room_msg := _room_refusal_text(code, name, number, payload)) is not None:
        return room_msg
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
    code: str,
    name: str,
    number: str | int | None,
    error: str = "",
    bots: Any = None,
    *,
    later: bool = False,
    payload: Mapping[str, Any] | None = None,
    speech_call: bool = False,
) -> int | None:
    msg = refusal_text(
        code, name, number, error, bots, later=later, payload=payload, speech_call=speech_call,
    )
    return _error(f"Not sent: {msg}") if msg is not None else None


def _has_caller() -> bool:
    from core.caller_context import caller_context_from_env

    return caller_context_from_env() is not None


def _uncertain(*, later: bool = False, room_address: str | None = None) -> int:
    if room_address:
        return _error(ROOM_UNCERTAIN.format(address=room_address))
    word = "kept" if later else "sent"
    tail = " `vibe outbox --all` shows it if so." if _has_caller() else ""
    return _error(f"Not certain: no clear answer came from the service, so this may have been {word}.{tail}")


def _is_own_room_target(target_name: str, speech_call: str) -> bool:
    if not speech_call or not target_name:
        return False
    from core.bots import bot_handle_for_session_id
    from core.caller_context import caller_context_from_env
    from storage.agent_session_rows import is_partner_topic

    if is_partner_topic(target_name):
        return True
    caller = caller_context_from_env()
    own_handle = bot_handle_for_session_id(caller.session_id) if caller is not None else None
    return bool(own_handle and target_name == own_handle)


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

    speech_call = os.environ.get("AVIBE_SPEECH_CALL", "")
    raw_suffix: str | None = None
    try:
        address = parse_address(args.address)
    except AddressError as exc:
        # Inside a partner's live Turn (AVIBE_SPEECH_CALL), let the server's
        # core/send_address.py parse partner topics (top...) and old msg_... ids;
        # still refuse obvious foreign IM/mail addresses locally.
        raw_name, _, suffix = args.address.strip().partition("/")
        if speech_call and (
            (exc.code == "foreign_address" and "::" not in raw_name and "@" not in raw_name)
            or exc.code == "wrong_answer"
        ):
            address = SendAddress(raw_name)
            raw_suffix = suffix or None
        elif exc.code != "unknown_address":
            return _refusal(exc.code, exc.name, exc.suffix, "")
        else:
            address = SendAddress(exc.name)
    if args.extra:
        return _error("Not sent: give one address and nothing behind it. The text goes on standard input or into --text-file.")
    if isinstance(message := _read_text(args.text_file), int):
        return message
    later = args.when == "later"
    arguments: dict[str, Any] = {
        "address": args.address,
        "message": message,
        "no_reply": args.no_reply,
        **({"later": True} if later else {"queue": args.when == "next"}),
    }
    if speech_call:
        arguments["operation_key"] = uuid.uuid4().hex
        arguments["speech_call"] = speech_call
    room_target = address.name if _is_own_room_target(address.name, speech_call) else None
    attempts = 2 if room_target else 1
    response = None
    for attempt in range(attempts):
        request = new_request("message.send", arguments)
        try:
            response = internal_client.control_request_sync(
                request.to_payload(), timeout=ADMISSION_SECONDS + EXECUTION_SECONDS,
            )
        except internal_client.InternalServerUnavailable:
            if attempt > 0:
                return _uncertain(later=later, room_address=room_target)
            return _error("Not sent: the Avibe service is not running.")
        except internal_client.InternalServerTimeout:
            if attempt + 1 < attempts:
                continue
            return _uncertain(later=later, room_address=room_target)
        if response["execution"] == "execution_unknown":
            if attempt + 1 < attempts:
                continue
            return _uncertain(later=later, room_address=room_target)
        break
    assert response is not None
    payload = response["payload"]
    if response["exit_code"]:
        code = payload.get("code", "")
        if attempt > 0 and code not in _CONTENT_REFUSAL_CODES:
            return _uncertain(later=later, room_address=room_target)
        number: str | int | None = address.answers if address.answers is not None else raw_suffix
        if number is None:
            number = payload.get("number")
        rc = _refusal(
            code,
            address.name,
            number,
            payload.get("error", ""),
            payload.get("bots"),
            later=later,
            payload=payload,
            speech_call=bool(speech_call),
        )
        return _uncertain(later=later, room_address=room_target) if rc is None else rc
    if payload.get("kind") == "room":
        room_addr, room_num = payload.get("address"), payload.get("number")
        if not isinstance(room_addr, str) or not room_addr or type(room_num) is not int or room_num <= 0:
            return _uncertain(later=later, room_address=room_target)
        print(format_sent_echo(room_addr, room_num))
        return 0
    number = (payload.get("number") if payload.get("kept") is True else None) if later else (
        payload["run"].get("number") if isinstance(payload.get("run"), dict) else None
    )
    if type(number) is not int or number <= 0:
        return _uncertain(later=later, room_address=room_target)
    answering = f", answering {address.answers}" if address.answers is not None else ""
    print(f"Kept for {address.name} as {number}{answering}, until it reads its inbox."
          if later else format_sent_echo(address.name, number, answers=address.answers))
    if line := _waiting_line(payload.get("waiting"), payload.get("waiting_remaining", 0)):
        print(line)
    return 0
