"""Agent command protocol for a single message.send control request."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
import os
from pathlib import Path
import sys
from typing import Any, Mapping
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

_HELP_MAILBOX = _HELP.replace(
    "Send a message to a Bot or a Session of this Avibe.",
    "Send a message to a Bot or a Session of this Avibe, or a letter to a friend on another one.",
).replace(
    "sesr3l8q5w2n7 (a Session), or product/50414",
    "sesr3l8q5w2n7 (a Session), qa@harbor (a friend on another Avibe), or product/50414",
)

_PARSE_ERROR = "Not sent: {message}. See `vibe send --help`."
#: Single shared confirmation echo for every ``vibe send`` (Session and partner room alike).
SENT_ECHO = "Sent as {address}/{number}{answering}."


def caller_has_mailbox(env: Mapping[str, str] | None = None) -> bool:
    try:
        from config import paths
        from config.v2_config import V2Config
        from core.managed_skills import _has_mailbox
        from vibe import cli
        from vibe.authorization import (
            AuthorizationContext,
            current_invocation_authority,
            require_room_owner,
        )

        capture = cli._PARSER_CAPTURE.get() if env is None else None
        if env is not None:
            source: Mapping[str, str] = env
            authority = cli._cli_invocation_authority(source)
        elif capture is not None and capture.caller_env is not None:
            source = capture.caller_env
            authority = cli._cli_invocation_authority(source)
        else:
            source = os.environ
            authority = current_invocation_authority()
            if authority is None:
                authority = cli._cli_invocation_authority(source)
        session = (source.get("AVIBE_SESSION_ID") or "").strip()
        if not session:
            return False
        if authority is not None:
            require_room_owner(authority)
        config = V2Config.load(recover=False, persist_migrations=False)
        cloud = config.remote_access.vibe_cloud
        ctx = authority or AuthorizationContext()
        if cloud.instance_kind == "organization" or (ctx.is_remote and ctx.instance_kind == "organization"):
            return False
        if ctx.is_remote and (not cloud.instance_id or ctx.instance_id != cloud.instance_id):
            return False
        return _has_mailbox(session, paths.get_sqlite_state_path())
    except Exception:
        return False


def format_sent_echo(address: str, number: int, *, answers: int | None = None) -> str:
    """Format the ``vibe send`` confirmation line (with optional answered message number)."""
    answering = f", answering {answers}" if type(answers) is int and answers > 0 else ""
    return SENT_ECHO.format(address=str(address or "").strip(), number=number, answering=answering)


def add_send_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("send", help="Send a message to a Bot or Session",
                                   usage=_HELP.splitlines()[0].removeprefix("usage: "),
                                   exact_help=lambda: _HELP_MAILBOX if caller_has_mailbox() else _HELP,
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


def _try_read_text(text_file: str | None) -> tuple[str | None, str | None]:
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
        return None, "Not sent: the text is not UTF-8."
    except (OSError, ValueError) as exc:
        return None, f"Not sent: the file cannot be read: {getattr(exc, 'strerror', None) or exc}."
    if text.strip():
        return text, None
    return None, f"Not sent: {refusal_text('empty_message', '', None, '')}"


def _read_text(text_file: str | None) -> str | int:
    text, err = _try_read_text(text_file)
    return _error(err) if err is not None else text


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


def _is_letter_address(raw: str) -> bool:
    name = raw.strip().partition("/")[0]
    return "@" in name and not name.startswith("@")


def _letter_refusal(payload: dict[str, Any], raw_address: str) -> int | None:
    from vibe.mail_cli import OUTCOME_SENTENCES, _quote_subject, _shown_addr, outcome_sentence

    code = payload.get("code", "")
    if code in {"not_offered", "instance_access_forbidden"}:
        return _refusal("foreign_address", raw_address, None, "")
    base_addr = payload.get("address") or raw_address.strip().partition("/")[0]
    shown = _shown_addr(base_addr)
    avibe = _shown_addr(payload.get("avibe") or shown.rpartition("@")[2])
    if code == "this_avibe":
        if payload.get("own"):
            return _error(f"Not sent: {shown} is your own address.")
        bot = payload.get("bot")
        if isinstance(bot, str) and bot:
            safe_bot = _shown_addr(bot)
            return _error(f"Not sent: {shown} is {safe_bot}, on this Avibe: `vibe send {safe_bot}`.")
        return _error(f"Not sent: nobody on this Avibe has the address {shown}.")
    if code == "hop_limit":
        hops = payload.get("hops")
        max_hops = payload.get("max_hops") if type(payload.get("max_hops")) is int and payload["max_hops"] > 0 else 6
        if type(hops) is int and hops > 0:
            return _error(
                f"Not sent: this would be answer {hops} in a chain of answers; {max_hops} are allowed. "
                "A new letter without a number starts afresh."
            )
        return _error(
            f"Not sent: this letter exceeds the chain limit; {max_hops} answers are allowed. "
            "A new letter without a number starts afresh."
        )
    if code == "rate_limited":
        retry = payload.get("retry_after")
        if type(retry) is int and retry >= 0:
            unit = "second" if retry == 1 else "seconds"
            return _error(f"Not sent: the sending rate limit has been reached; the next slot opens in {retry} {unit}.")
        return _error("Not sent: the sending rate limit has been reached.")
    if code in {"wrong_answer", "unread_answer"}:
        number = payload.get("number") if payload.get("number") is not None else raw_address.strip().partition("/")[2]
        return _refusal(code, shown, number, "")
    if code in {"invalid_address", "bare_avibe"}:
        bad = _quote_subject(raw_address)
        return _error(f"Not sent: {bad} is not an address. One on another Avibe looks like qa@harbor.")
    fixed = {
        "not_a_bot": "only a Bot can have a mailbox.",
        "no_own_mailbox": "you have no mailbox. Your user can open one on your card.",
        "not_a_friend": f'{avibe} is not a friend of this Avibe. `vibe who add {shown} --say "why"` proposes it to your user.',
        "asked": f"{avibe} has not agreed to be friends yet.",
        "too_large": "the text is longer than 32 KiB.",
        "no_text": "there is no text. Give it on standard input or with --text-file.",
        "not_paired": "this Avibe has to be paired with avibe.bot again first; only your user can do that.",
        "pair_again": "this Avibe has to be paired with avibe.bot again first; only your user can do that.",
        "later": "this Avibe's pairing is being changed right now. Try again later.",
        "reply_name_closed": (
            f"the letter came to {_shown_addr(payload.get('name') or 'that address')}, "
            "and that is no longer a name of yours. An answer never goes out under another name."
        ),
    }.get(code)
    if fixed is not None:
        return _error(f"Not sent: {fixed}")
    if isinstance(code, str) and code in OUTCOME_SENTENCES:
        sentence = outcome_sentence(code, str(base_addr))
        if sentence.startswith(("Not confirmed", "It is not known")):
            number = payload.get("number")
            if type(number) is int and number > 0:
                print(f"Not certain: {shown}/{number} may have been sent. `vibe outbox` shows what is known.")
                return 0
            return _uncertain()
        if sentence.startswith("Not delivered:"):
            return _error(sentence)
        detail = sentence.removeprefix("Not sent:").lstrip()
        return _error(f"Not sent: {detail}")
    return _refusal(code, shown, payload.get("number"), payload.get("error", ""), payload.get("bots"))


def _send_letter(args: argparse.Namespace) -> int:
    from core.control_requests import ADMISSION_SECONDS, EXECUTION_SECONDS, OPERATION_WAIT_SECONDS, new_request
    from vibe import internal_client
    from vibe.mail_cli import ANSWERS_QUIET, _shown_addr

    if args.extra:
        return _error("Not sent: give one address and nothing behind it. The text goes on standard input or into --text-file.")
    if args.when != "now" or args.no_reply:
        return _error("Not sent: --when and --no-reply are for Bots and Sessions of this Avibe, not for letters.")
    message, err = _try_read_text(args.text_file)
    if err is not None:
        if not caller_has_mailbox():
            from core.send_address import AddressError, parse_address

            try:
                parse_address(args.address)
            except AddressError as exc:
                if exc.code != "unknown_address":
                    return _refusal(exc.code, exc.name, exc.suffix, "")
        return _error(err)
    request = new_request("letter.send", {"address": args.address, "message": message})
    wait = OPERATION_WAIT_SECONDS.get("letter.send") or OPERATION_WAIT_SECONDS.get("mail.send") or 90.0
    try:
        response = internal_client.control_request_sync(request.to_payload(), timeout=ADMISSION_SECONDS + EXECUTION_SECONDS + wait)
    except internal_client.InternalServerUnavailable:
        return _error("Not sent: the Avibe service is not running.")
    except internal_client.InternalServerTimeout:
        return _uncertain()
    if response["execution"] == "execution_unknown":
        return _uncertain()
    payload = response["payload"]
    if response["exit_code"] or not payload.get("ok"):
        if payload.get("code") in {"not_offered", "instance_access_forbidden"}:
            from core.send_address import AddressError, parse_address

            try:
                parse_address(args.address)
            except AddressError as exc:
                if exc.code == "foreign_address":
                    return _refusal("foreign_address", exc.name, exc.suffix, "")
            return _send_local(args, message=message)
        rc = _letter_refusal(payload, args.address)
        return _uncertain() if rc is None else rc
    number = payload.get("number")
    outcome = payload.get("outcome")
    if type(number) is not int or number <= 0 or not isinstance(outcome, str):
        return _uncertain()
    shown = _shown_addr(payload.get("address") or args.address.strip().partition("/")[0])
    answers = payload.get("answers")
    answering = f", answering {answers}" if type(answers) is int and answers > 0 else ""
    if outcome == "accepted":
        line = f"{format_sent_echo(shown, number, answers=answers)} It waits at avibe.bot for that Avibe, for up to 14 days."
    elif outcome == "taken":
        line = format_sent_echo(shown, number, answers=answers)
    elif outcome == "waiting" and payload.get("attempted_at"):
        line = (
            f"Not certain: avibe.bot gave no clear answer, so {shown}/{number} may have been sent. "
            "This Avibe keeps asking for up to 24 hours; `vibe outbox` shows what becomes of it."
        )
    elif outcome == "waiting":
        line = f"Kept as {shown}/{number}{answering}: it could not go out yet. This Avibe keeps trying by itself for up to 14 days."
    elif outcome in {"not_confirmed", "unknown"}:
        line = f"Not certain: {shown}/{number} may have been sent. `vibe outbox` shows what is known."
    else:
        return _uncertain()
    print(line)
    if payload.get("answers_quiet") is True:
        print(ANSWERS_QUIET.format(avibe=shown.rpartition("@")[2]))
    return 0


def _send_local(args: argparse.Namespace, *, message: str | None = None) -> int:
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
    if message is None and isinstance(message := _read_text(args.text_file), int):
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
    if line := _waiting_line(payload.get("waiting"), payload.get("waiting_remaining", 0)):
        print(line)
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    if _is_letter_address(args.address) and (not (args.extra or args.when != "now" or args.no_reply) or caller_has_mailbox()):
        return _send_letter(args)
    return _send_local(args)
