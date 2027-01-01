"""Agent command protocol for a single message.send control request."""

from __future__ import annotations

import argparse
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any, Mapping
import unicodedata
import uuid

_HELP = """usage: vibe send [--react EMOJI | --edit | --withdraw | --done] ADDRESS[/N] [--todo LINE [--urgent | --no-rush]] [--text-file FILE] [--ask] [--when {now,next,later}] [--reopen] [--json]
Send a message to a Bot or a Session of this Avibe. The text comes from standard input.
  ADDRESS           product (a Bot), sesr3l8q5w2n7 (a Session), top... (a topic of yours), discord::channel::123 (a room of a chat app bound to you), or product/50414 to answer that message
  --react EMOJI     put 👍 or another emoji on message N of the user, where a word would say no more; takes no text and notifies nobody. A question needs words
  --edit            replace message N of yours to the user, until they write below it in that topic; one they have read notifies again. The earlier words stay readable (--withdraw removes them)
  --withdraw        take message N back: one to the user, until they write below it, or one the other has not read yet
  --todo LINE       keeps this message on the user's to-do list until it is settled; LINE says in one line what they have to do. As ADDRESS/N, N being an open to-do of yours, it takes that one's place
  --urgent          with --todo: goes wrong if the user does not do it today
  --no-rush         with --todo: can lie for a week
  --done            strikes to-do N off that list, or N-1, one the user put there. The text says why, and they can read it
  --edit --todo LINE   gives to-do N-1 a clearer line; takes no text and changes no message
  --text-file FILE  read the text from a UTF-8 file instead
  --ask             you need an answer, and are told if the other sits idle without one
  --when now        joins the running Turn, or starts one (default)
  --when next       waits until the running Turn has ended
  --when later      kept up to 30 days, until the other one reads its inbox; wakes nobody
  --reopen          into a topic that was ended: it comes back to the user, unread
  --json            print one JSON line with address, number, and run_id (null when no Run is created)
example:
  vibe send product <<'MSG_END'
  The build is done.
  MSG_END
"""

_HELP_MAILBOX = _HELP.replace(
    "and run_id (null when no Run is created)", "run_id (null when no Run is created) and, for a letter, outcome: accepted, taken, waiting, waiting_for_your_user or not_certain",
).replace(
    "Send a message to a Bot or a Session of this Avibe.",
    "Send a message to a Bot or a Session of this Avibe, or a letter to another one. To an address that is not among your user's contacts it goes when they press Send.",
).replace(
    "bound to you), or product/50414",
    "bound to you), qa@harbor (on another Avibe), or product/50414",
).replace("the other has not read yet", "the other has not read yet, a letter only until it leaves this Avibe").replace(
    "  --ask             you need an answer, and are told if the other sits idle without one\n",
    "  --from NAME       a letter goes out from this one of your own addresses, not from your default\n"
    "  --file PATH       a file for another Avibe, up to 100 and 2 GB together; give it once for each. The letter goes only when all of them are at avibe.bot\n"
    "  --ask             you need an answer, and are told if the other sits idle without one\n",
)

_HELP_ORDINARY = _HELP_MAILBOX.replace(
    "or a letter to another one.", "a letter to another one, or an ordinary mail.",
).replace(
    "qa@harbor (on another Avibe), or product/50414", "qa@harbor (on another Avibe), li@acme.example (ordinary mail), or product/50414",
).replace(
    "  --file PATH       a file for another Avibe, up to 100 and 2 GB together; give it once for each. The letter goes only when all of them are at avibe.bot\n",
    "  --subject TEXT    what an ordinary mail is about; an answer has one already\n"
    "  --file PATH       a file that goes along; give it once for each: to another Avibe up to 100 and 2 GB\n"
    "                    together, and the letter goes only when all of them are at avibe.bot; by ordinary mail\n                    up to 25 MB together.\n"
    "                    ![words](PATH) in the text of a mail shows that picture there\n",
)

_PARSE_ERROR = "Not sent: {message}. See `vibe send --help`."
#: Single shared confirmation echo for every ``vibe send`` (Session and partner room alike).
SENT_ECHO = "Sent as {address}/{number}{answering}."

#: Room refusal sentences (Piece A / ``speaks_by_send``); every word lives in one catalog.
ROOM_REFUSALS = {
    "room_not_found": "there is no topic {address}.",
    "room_of_another": "{address} is a topic of {handle}, and only {handle} speaks there. To reach {handle}: vibe send {handle}",
    "room_yourself": "{address} is you yourself, the letter would come back. Your chat with the user is {handle}.",
    "room_no_live_turn": "{handle} can speak only while a Turn of {handle} is running.",
    "room_no_live_turn_generic": "this partner can speak only while a Turn of it is running.",
    "room_background": "a command in the background cannot speak in {address}. Send it from the Turn itself.",
    "room_final_is_read": "in this Turn the user sees your final message, in {handle}. Say it in that message.",
    "room_final_is_all": "in this Turn your final message is what counts. Say it in that message.",
    "todo_elsewhere": "the user's to-do list takes messages of your own rooms on the page only. Without --todo this one can go to {address}.",
    "room_stopped": "this Turn was stopped.",
    "room_archived": "{ended}. An answer {who} asked for still belongs in it: send it again with --reopen, and the topic comes back to them with it, unread. Anything else can rest.",
    "room_archived_with_project": "{ended}, and its Project is archived.",
    "room_nothing_to_show": "the message has no words to show.",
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
    "room_not_bound": "{address} is no room of yours. The first line of an input from a chat app shows the address to answer.",
    "room_unready": "{app} is not connected right now.",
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
    "room_nothing_to_show",
    "todo_elsewhere",
})
_UNSENT_LIMIT = 20_000
_UNSENT_CODES = frozenset({"room_background", "room_no_live_turn", "room_no_live_turn_generic", "room_final_is_read"})
_JSON_OUTPUT: ContextVar[bool] = ContextVar("vibe_send_json_output", default=False)
ROOM_UNCERTAIN = (
    "Not certain: no clear answer came from the service. "
    "These words may already stand in {address}; if you send them again, they may stand there twice."
)


def caller_has_mailbox(env: Mapping[str, str] | None = None) -> bool:
    try:
        from config import paths
        from config.v2_config import V2Config
        from core.managed_skills import _has_mailbox
        from vibe import cli
        from vibe.authorization import (
            AuthorizationContext,
            current_invocation_authority,
            require_manager,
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
            require_manager(authority)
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


def _ordinary_mail_goes_out() -> bool:
    """For the help alone. What may be sent is decided by the service."""
    try:
        from config import paths
        from core.mail_names import sending_released
        from core.mail_sending import open_by_word
        from storage.db import get_cached_sqlite_engine

        with get_cached_sqlite_engine(paths.get_sqlite_state_path(), read_only=True).connect() as conn:
            return sending_released(conn) and open_by_word(conn)
    except Exception:
        return False


def add_send_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("send", help="Send a message to a Bot or Session",
                                   usage=_HELP.splitlines()[0].removeprefix("usage: "),
                                   exact_help=lambda: _HELP if not caller_has_mailbox() else _HELP_ORDINARY if _ordinary_mail_goes_out() else _HELP_MAILBOX,
                                   plain_error=_PARSE_ERROR, allow_abbrev=False)
    change = parser.add_mutually_exclusive_group()
    change.add_argument("--edit", action="store_true")
    change.add_argument("--withdraw", action="store_true")
    change.add_argument("--react", metavar="EMOJI")
    change.add_argument("--done", action="store_true")
    parser.add_argument("--todo", metavar="LINE")
    parser.add_argument("--urgent", action="store_true")
    parser.add_argument("--no-rush", action="store_true")
    parser.add_argument("address")
    parser.add_argument("extra", nargs="*", default=[])
    parser.add_argument("--text-file", metavar="FILE")
    parser.add_argument("--subject", metavar="TEXT")
    parser.add_argument("--file", dest="files", action="append", metavar="PATH")
    parser.add_argument("--from", dest="sends_as", metavar="NAME")
    asks = parser.add_mutually_exclusive_group()
    asks.add_argument("--ask", action="store_true")
    #: What nobody has to say any more: only a letter with ``--ask`` wants an answer. A script outside every Session still
    #: says with it that it does not wait for the final message.
    asks.add_argument("--no-reply", action="store_true")
    parser.add_argument("--when", choices=("now", "next", "later"), default="now")
    parser.add_argument("--reopen", action="store_true")
    parser.add_argument("--json", action="store_true")


def _safe(text: str) -> str:
    return "".join(" " if ch in "\t\r\n" else "" if unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} else ch for ch in text)


def _local_dt(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError
    dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).astimezone()


def _local_time(value: Any, fmt: str = "%m-%d %H:%M") -> str:
    return _local_dt(value).strftime(fmt)


def archived_fact(topic: Mapping[str, Any]) -> str:
    """One plain fact about a topic that was put away: by whom and when, as far as that is known."""
    address, by, at = _safe(str(topic.get("address") or "")), topic.get("by"), topic.get("at")
    if not by or not at:
        return f"{address} is ended"
    return f"{address} was ended by {'the user' if by == 'user' else _safe(str(by))} on {_local_time(at)}"


def way_back(topic: Mapping[str, Any]) -> str:
    """The end of such a line: how the reader brings the topic back, or why nobody can."""
    if topic.get("project_archived"):
        return " Its Project is archived."
    return f" `vibe topic restore {_safe(str(topic.get('address') or ''))}` brings it back." if topic.get("restorable") else ""


def print_put_away(payload: Mapping[str, Any]) -> None:
    """After words that were sent: which of the topics they link to are ended."""
    for topic in payload.get("put_away") or ():
        print(f"{archived_fact(topic)}.{way_back(topic)}")


def _success(address: str, number: int, *, run_id: str | None = None, human: str, outcome: str | None = None, note: str | None = None) -> None:
    """``outcome``: how far a letter to another Avibe has come. A number alone does not say that it has left.
    ``note``: what a partner has to know before it speaks to its user, in the words of the plain output."""
    if _JSON_OUTPUT.get():
        print(json.dumps(
            {"address": address, "number": number, "run_id": run_id, **({"outcome": outcome} if outcome else {}), **({"note": note} if note else {})},
            ensure_ascii=False,
            separators=(",", ":"),
        ))
        return
    print(human)


def _error(line: str, *, unsent: str | None = None, code: str = "send_failed") -> int:
    if _JSON_OUTPUT.get():
        from vibe import cli

        cli._print_task_error(cli.TaskCliError(
            _safe(" ".join(line.splitlines())),
            code=code,
            help_command="vibe send --help",
        ))
        return 1
    print(_safe(" ".join(line.splitlines())), file=sys.stderr)
    if unsent is not None:
        body = unsent[:-2] if unsent.endswith("\r\n") else unsent.removesuffix("\n")
        shown = body[:_UNSENT_LIMIT]
        print("The words that were not sent:", file=sys.stderr)
        print(shown, end="" if len(body) > _UNSENT_LIMIT and shown.endswith("\n") else "\n", file=sys.stderr)
        if len(body) > _UNSENT_LIMIT:
            print(f"[Truncated at {_UNSENT_LIMIT} characters; {len(body) - _UNSENT_LIMIT} more omitted.]", file=sys.stderr)
    return 1


def _room_refusal_text(
    code: str, name: str, number: str | int | None, payload: Mapping[str, Any] | None,
) -> str | None:
    data = payload if isinstance(payload, Mapping) else {}
    addr = str(data.get("address") or name or "").strip()
    handle = str(data.get("handle") or "").strip()
    if code == "room_not_found":
        return ROOM_REFUSALS["room_not_found"].format(address=addr)
    if code == "room_of_another":
        return ROOM_REFUSALS["room_of_another"].format(address=addr, handle=handle)
    if code == "room_yourself":
        return ROOM_REFUSALS[code].format(address=addr, handle=handle)
    if code in ("room_no_live_turn", "room_no_live_turn_generic"):
        if code == "room_no_live_turn" and handle:
            return ROOM_REFUSALS["room_no_live_turn"].format(handle=handle)
        return ROOM_REFUSALS["room_no_live_turn_generic"]
    if code == "room_background":
        return ROOM_REFUSALS["room_background"].format(address=handle or addr)
    if code == "room_final_is_read":
        return ROOM_REFUSALS["room_final_is_all" if data.get("background") else code].format(handle=handle or addr)
    if code == "todo_elsewhere":
        return ROOM_REFUSALS["todo_elsewhere"].format(address=name)
    if code == "room_stopped":
        return ROOM_REFUSALS["room_stopped"]
    if code == "room_archived":
        by, at = data.get("by"), data.get("at")
        if not by or not at:
            ended = "this topic was ended"
        else:
            today = _local_dt(at).date() == datetime.now().astimezone().date()
            ended = f"{'the user' if by == 'user' else 'you'} ended this topic {_local_time(at, 'at %H:%M' if today else 'on %m-%d %H:%M')}"
        if "restorable" not in data:
            return f"{ended}."
        return ROOM_REFUSALS["room_archived" if data["restorable"] else "room_archived_with_project"].format(ended=ended, who="they" if by == "user" and at else "the user")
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
    if code in ("room_silent", "room_nothing_to_show"):
        return ROOM_REFUSALS[code]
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
    if code in ("room_unavailable", "room_not_bound", "room_unready"):
        return ROOM_REFUSALS[code].format(address=addr, app=_app(data.get("app")))
    return None


def _app(name: Any) -> str:
    return {"avibe": "the page", "wechat": "WeChat"}.get(name) or (_safe(name).capitalize() if isinstance(name, str) and name else "the chat app")


#: What became of the files of a word that stands there, each named, and why where the app said so.
_LOST_FILES = {
    "lost_files": "But {app} did not take {files}.",
    "unconfirmed": "But {app} did not confirm {files}: it may be there, so do not send it again.",
    "unsent": "Not sent after that: {files}.",
}
#: How long the command waits where files go along: an app takes a big one in minutes.
_FILES_SECONDS = 900.0


def _partly(payload: Mapping[str, Any], reason: str) -> str:
    app, there, parts = _app(payload.get("app")), payload.get("there"), payload.get("parts")
    if payload.get("stopped"):
        rest = "the rest was not sent, because " + {
            "room_stopped": "this Turn was stopped", "room_unready": f"{app} is not connected any more",
        }.get(payload["stopped"], "the room is no longer yours")
    else:
        rest = f"{app} refused the next one ({reason})" if payload.get("reason") else f"{app} did not confirm the next one"
    files = f" Its files were not sent: {', '.join(_safe(name) for name in names)}." if (names := payload.get("unsent")) else ""
    return f"Not all of it is there: {app} has the first {there} of {parts} parts, and {rest}. Do not send those again.{files}"


def _not_confirmed(app: Any) -> int:
    """A chat app gave no clear answer. The word is committed, so sending it again could say it twice."""
    return _error(f"Not certain: {_app(app)} did not confirm this message. It may have arrived, so do not send it again.")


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
    unsent: str | None = None,
) -> int | None:
    msg = refusal_text(
        code, name, number, error, bots, later=later, payload=payload, speech_call=speech_call,
    )
    return _error(
        f"Not sent: {msg}",
        unsent=unsent if code in _UNSENT_CODES else None,
        code=code or "send_failed",
    ) if msg is not None else None


def _has_caller() -> bool:
    from core.caller_context import caller_context_from_env

    return caller_context_from_env() is not None


def _nameless() -> bool:
    """OpenCode runs this for Avibe and did not say for which chat: one before 1.1.50 cannot, and it does not for a helper of its
    own. Taken for a terminal, the words would stand in the chat as the user's, and come back to the Agent as an order of his."""
    from core.caller_context import OPENCODE_CONTEXT_ENV

    return bool(os.environ.get(OPENCODE_CONTEXT_ENV)) and not _has_caller()


def _nobody_there() -> int:
    """The command of an Agent runs on while Avibe stops and starts. In a terminal the service is simply not running."""
    from core.words_of_a_command import NOBODY_THERE

    return _error(NOBODY_THERE if _has_caller() else "Not sent: the Avibe service is not running.")


def _uncertain(*, later: bool = False, room_address: str | None = None) -> int:
    if room_address:
        return _error(ROOM_UNCERTAIN.format(address=room_address), code="execution_unknown")
    word = "kept" if later else "sent"
    tail = " `vibe outbox --all` shows it if so." if _has_caller() else ""
    return _error(
        f"Not certain: no clear answer came from the service, so this may have been {word}.{tail}",
        code="execution_unknown",
    )


def _read_words(text_file: str | None) -> tuple[str, str | None]:
    """The words given on standard input or in a file, or why there are none."""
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
        from vibe.cli_text import closed, file_text, lost_on_the_way
        typed = text_file in (None, "-", "/dev/stdin")
        if typed and (lost := lost_on_the_way(data)):
            return "", lost
        text = file_text(data, "stdin" if typed else "--text-file")
        if typed:
            text, broken = closed(text)
            if broken:
                return "", broken
    except UnicodeDecodeError:
        return "", "the text is not UTF-8."
    except (OSError, ValueError) as exc:
        return "", f"the file cannot be read: {getattr(exc, 'strerror', None) or exc}."
    return (text, None) if text.strip() else ("", refusal_text("empty_message", "", None, ""))


def _read_text(text_file: str | None) -> str | int:
    text, reason = _read_words(text_file)
    return _error(f"Not sent: {reason}") if reason else text


def _waiting_line(address: str, waiting: Any, remaining: Any = 0, *, today: date | None = None) -> str | None:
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
    return f"Still waiting there: {', '.join(shown)}{older}. To take one back: vibe send --withdraw {address}/NUMBER"


def _is_letter_address(raw: str) -> bool:
    name = raw.strip().partition("/")[0]
    return "@" in name and "::" not in name and not name.startswith("@")


#: Why the text of a mail cannot go as it is: one sentence for each reason, with all the places it is about.
_MENTIONS = {
    "nowhere": "{what}: no file of this mail. Add --file with its path and keep the same path in the text, write an address of the web with https://, or take the link out.",
    "two": "{what}: two files have this name. Write the whole path in the text, or rename one of them.",
    "title": "{what}: a title of a link or a picture is not shown. Put it into the words, or leave it out.",
    "no_link": "{what}: this is no link. Write [words](PATH), or ![words](PATH) for a picture, and a path with spaces in < >, as in [plan](</tmp/my plan.pdf>).",
    "folder": "{what}: a path of this computer. Leave it out, or write it as code.",
    "subject": "{what}: a path of this computer, in the subject. Leave it out.",
    "room": "the text and its files are too large together. A smaller file or a shorter text may go.",
    "tangled": "a link stands inside the words of a picture. Write one after the other.",
}


#: Where every place has been looked at and nothing but the form is wrong. Not where a path may be of a file that was never given: what goes along is his to say.
_MEND = " Mend the mail, not your user's file, and send it again with every --file; your user need not be asked."


def _mentions(places) -> str:
    found: dict[str, list[str]] = {}
    for place in places if isinstance(places, list) else ():
        if isinstance(place, dict) and place.get("why") in (*_MENTIONS, "bare"):
            found.setdefault(place["why"], []).append(_safe(str(place.get("what") or ""))[:200])
    if "bare" in found and not (line := found["bare"][0]).isdecimal():
        return "Not sent, and nothing is kept: this is too much for the text of one mail: over a thousand [ (those in code count too), thousands of stars, underscores or table cells, or lists over ten levels deep. Send it as a file, with --file; your user need not be asked."
    if "bare" in found:
        return (f"Not sent, and nothing is kept: this text cannot be shown formatted, from line {line} on. "
                "The usual causes: a title on a picture or link, bold or code in the words of a picture, a table row with a cell too many, a list number like 01. (write 01\\.). What has to stand as it is goes into a block of code." + _MEND)
    return "Not sent, and nothing is kept. " + " ".join(_MENTIONS[why].format(what=" | ".join(what)) for why, what in found.items()) + (_MEND if found.keys() == {"title"} else "")


def _beside(payload: dict[str, Any]) -> str:
    """What a partner has to know of a mail that went, or waits, as it is."""
    pictures, code = ([_safe(str(each)) for each in payload.get(key) or ()] for key in ("no_pictures", "code_lines"))
    said = f" {', '.join(pictures)} goes along as a file and is not shown in the text: only a readable PNG, JPEG, GIF or WebP of at most 50 megapixels is." if pictures else ""
    return said + (f" These lines go as they stand, with a path of this computer: {' | '.join(code)}" if code else "")


def _files_refusal(code: str, payload: dict[str, Any], avibe: str) -> str | None:
    """Why the files of a letter to another Avibe do not go."""
    from vibe.mail_cli import _quote_subject

    name = _quote_subject(str(payload.get("name") or ""))
    return {
        "too_many_files": f"at most {payload.get('limit')} files go with one letter. More of them go as one archive.",
        "files_too_large": "the files of one letter are at most 2 GB together.",
        "no_such_file": f"the file {name} cannot be read.",
        "no_room_here": "there is no room on this computer to keep the files beside the letter. Once there is, send it again.",
        "not_copied": "this computer could not keep the files beside the letter. Send it again, and if that happens twice, tell your user.",
        "file_is_ours": f"{name} is among Avibe's own data, which goes to nobody.",
        "file_changed": f"{name} was changed while it was read. Send it when nobody writes it any more.",
        "ends_like_files": "the text ends like the list of files that Avibe itself puts under a letter. Change its last lines.",
        "no_room_for_files": f"the names of so many files leave room for only {payload.get('left')} bytes of text. Write less, or send fewer files.",
        "vault_too_old": "this Avibe's Vault has to be updated before files can go. You can send the letter without them.",
        "vault_silent": "this Avibe's Vault does not answer just now. Try again in a minute.",
        "takes_no_files": f"files cannot go to {avibe} now: it may not be updated yet, or files are switched off there or at avibe.bot. You can send the letter without them.",
        "files_off": "sending files to other Avibes is switched off on this one. You can send the letter without them.",
        "program_to_stranger": f"{name} is a program, and programs go only to your user's contacts and to your user's own Avibes. Send the letter without it.",
    }.get(code)


def _going_up(payload: dict[str, Any], *, asks: bool = False) -> str:
    """Of a letter that waits for its files, or whose files wait for his yes. First that nothing has been sent: a partner that takes this for "sent" says so."""
    from vibe.cli_box import _size

    count, size = payload.get("files"), payload.get("size")
    if type(count) is not int or type(size) is not int:
        return ""
    one = count == 1
    files, it = f"{'its file' if one else f'its {count} files'} ({_size(size)}) {'goes' if one else 'go'} to avibe.bot first", "it" if one else "them"
    said = f" Once they press Send, {files}, and the letter after {it}." if asks else f", not sent yet: {files}, then the letter goes by itself. You are told if it does not go."
    if payload.get("stay") is True:
        said += (f" Until then leave {'the file where it is' if one else 'the files where they are'} and do not change {it}."
                 " `vibe outbox` says \"Not sent yet\" for as long as that lasts.")
    if programs := payload.get("programs"):
        said += f" Programs ({', '.join(_quote(str(name)) for name in programs)}) arrive only if the user there has you in their contacts; the letter arrives all the same."
    return said


def _quote(name: str) -> str:
    from vibe.mail_cli import _quote_subject

    return _quote_subject(name)


def _letter_refusal(payload: dict[str, Any], raw_address: str) -> int | None:
    from vibe.mail_cli import OUTCOME_SENTENCES, _ORDINARY_OUTCOME_SENTENCES, _quote_subject, _shown_addr, outcome_sentence

    code = payload.get("code", "")
    if code in {"not_offered", "instance_access_forbidden"} and not payload.get("ordinary"):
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
    if code == "rate_limited" and type(payload.get("day")) is int and type(payload.get("retry_after")) is int:
        now = datetime.now(timezone.utc)
        # The whole minute after it, in the time of that moment: the clock may be changed until then.
        until = (now + timedelta(seconds=payload["retry_after"] + 59)).astimezone()
        ahead = (until.date() - now.astimezone().date()).days
        when = f"{until:%H:%M}" + ("" if not ahead else " tomorrow" if ahead == 1 else f" on {until:%Y-%m-%d}")
        return _error(f"Not sent: {payload['day']} letters to {shown} in one day is the limit. The next one can go at {when}. "
                      "If this goes back and forth without your user, tell them.")
    if code == "rate_limited" and payload.get("stranger") is not True:
        retry = payload.get("retry_after")
        if type(retry) is int and retry >= 0:
            unit = "second" if retry == 1 else "seconds"
            return _error(f"Not sent: the sending rate limit has been reached; the next slot opens in {retry} {unit}.")
        return _error("Not sent: the sending rate limit has been reached.")
    if code in {"wrong_answer", "unread_answer"}:
        number = payload.get("number") if payload.get("number") is not None else raw_address.strip().partition("/")[2]
        return _refusal(code, shown, number, "")
    if (payload.get("letter_files") or "." not in avibe) and (said := _files_refusal(code, payload, avibe)):
        return _error(f"Not sent: {said}")
    if code == "mentions":
        return _error(_mentions(payload.get("places")))
    if code in {"invalid_address", "bare_avibe"}:
        bad = _quote_subject(raw_address)
        return _error(f"Not sent: {bad} is not an address. One on another Avibe looks like qa@harbor.")
    if payload.get("ordinary") and code not in ("not_confirmed", "unknown"):
        number = payload.get("number")
        return _error(f"{outcome_sentence(code, str(base_addr))} It is {shown}/{number} in `vibe outbox --all`.")
    if code in _ORDINARY_OUTCOME_SENTENCES and code != "not_confirmed" and "." in avibe:
        return _error(outcome_sentence(code, str(base_addr)))
    fixed = {
        "outside_address": "ordinary mail comes in here, but none can be sent yet.",
        "only_ordinary": "--subject is for ordinary mail; a letter to another Avibe has none. Say in its first line what it is about.",
        "no_subject": "an ordinary mail needs a subject: --subject 'What it is about'.",
        "too_many_waiting": f"{payload.get('limit')} letters and mails of yours already wait for your user to press Send. Let them look at those first.",
        "unproven_answer": f"nothing proves that {shown} wrote that mail, so it cannot be answered. To write to them anew: `vibe send {shown} --subject 'What it is about'`.",
        "too_many_files": f"at most {payload.get('limit')} files go with one mail.",
        "files_too_large": f"the files are larger than {(payload.get('limit') or 0) // 1_000_000} MB together.",
        "no_such_file": f"the file {_quote_subject(str(payload.get('name')))} cannot be read.",
        "file_is_ours": f"{_quote_subject(str(payload.get('name')))} is among Avibe's own data, which goes to nobody.",
        "no_room_here": "there is no room on this computer to keep the files beside the letter. Once there is, send it again.",
        "not_copied": "this computer could not keep the files beside the letter. Send it again, and if that happens twice, tell your user.",
        "not_a_bot": "only a Bot can have a mailbox.",
        "not_your_address": f"--from takes one of your own open addresses: {', '.join(_shown_addr(name) for name in payload.get('names') or ())}.",
        "no_own_mailbox": "you have no mailbox. Your user can open one on your card.",
        "office_name": f"no mail goes out under the name {_quote_subject(str(payload.get('name')))}. Your user can add another name on your page in Contacts and switch on “Default sending address” (默认发件地址) for it.",
        "not_a_friend": f'{shown} is not among your user\'s contacts. `vibe who add {shown} --say "why"` proposes it to them.',
        "too_large": "the text is longer than 32 KiB.",
        "no_text": "there is no text. Give it on standard input or with --text-file.",
        "not_paired": "this computer has to be bound to avibe.bot again first; only your user can do that.",
        "pair_again": "this computer has to be bound to avibe.bot again first; only your user can do that.",
        "later": "this computer's binding is being changed right now. Try again later.",
        "reply_name_closed": (
            f"the letter came to {_shown_addr(payload.get('name') or 'that address')}, "
            "and that is no longer a name of yours. An answer never goes out under another name."
        ),
    }.get(code)
    if fixed is not None:
        return _error(f"Not sent: {fixed}")
    if isinstance(code, str) and code in OUTCOME_SENTENCES:
        sentence = outcome_sentence(code, str(base_addr), stranger=payload.get("stranger") is True)
        if sentence.startswith(("Not confirmed", "It is not known")):
            number = payload.get("number")
            if type(number) is int and number > 0:
                _success(
                    shown,
                    number,
                    run_id=None,
                    outcome="not_certain",
                    human=f"Not certain: {shown}/{number} may have been sent. `vibe outbox` shows what is known.",
                )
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
    from vibe.mail_cli import ANSWERS_QUIET, _shown_addr, outcome_sentence

    if args.extra:
        return _error("Not sent: give one address and nothing behind it. The text goes on standard input or into --text-file.")
    if args.when != "now" or args.ask or args.no_reply:
        return _error("Not sent: --when and --ask are for Bots and Sessions of this Avibe, not for letters.")
    message, reason = _read_words(args.text_file)
    if reason:
        if not caller_has_mailbox():
            from core.send_address import AddressError, parse_address

            try:
                parse_address(args.address)
            except AddressError as exc:
                if exc.code != "unknown_address":
                    return _refusal(exc.code, exc.name, exc.suffix, "")
        return _error(f"Not sent: {reason}")
    # Read by the service, so the whole path. Only what is there: an older service knows none of them.
    # As the service reads it (``core.mail_box.parse``): an Avibe's address may be written out, and an answer names a number behind it.
    ordinary = "." in args.address.lower().rpartition("@")[2].partition("/")[0].removesuffix(".avibe.email")
    files: list = [os.path.abspath(name) for name in args.files or ()]
    if files and not ordinary:
        from core import mail_goes_up
        from core.mail import MailError

        if mail_goes_up.OPEN:
            try:
                files = mail_goes_up.summed(files)
            except MailError as exc:
                return _letter_refusal({"code": exc.code, "address": args.address.partition("/")[0], "letter_files": True, **exc.details}, args.address)
    more = {**({"subject": args.subject} if args.subject else {}), **({"files": files} if files else {}),
            **({"sends_as": args.sends_as} if args.sends_as is not None else {}), **({"folder": os.getcwd()} if ordinary or files and isinstance(files[0], dict) else {})}
    request = new_request("letter.send", {"address": args.address, "message": message, **more})
    wait = OPERATION_WAIT_SECONDS.get("letter.send") or 90.0
    try:
        response = internal_client.control_request_sync(request.to_payload(), timeout=ADMISSION_SECONDS + EXECUTION_SECONDS + wait)
    except internal_client.InternalServerUnavailable:
        return _nobody_there()
    except internal_client.InternalServerTimeout:
        return _uncertain()
    if response["execution"] == "execution_unknown":
        return _uncertain()
    payload = response["payload"]
    if response["exit_code"] or not payload.get("ok"):
        if payload.get("code") in {"not_offered", "instance_access_forbidden"} and not payload.get("ordinary"):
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
    if outcome not in {"accepted", "taken", "waiting", "files", "not_confirmed", "unknown", "asks"}:
        return _uncertain()
    if outcome == "asks":
        stands = payload.get("stands_in")
        # Before the reason: a partner that reads only the first line would tell its user the whole mail once more.
        kind, parts = ("mail", "receiver, subject, the whole text and the files") if payload.get("ordinary") else ("letter", f"receiver{',' if payload.get('files') else ' and'} the whole text{' and the files' if payload.get('files') else ''}")
        line = (f"Your user gets this {kind} on a card in Avibe{f', in {_shown_addr(stands)}' if stands else ''}: {parts} stand there, so do not repeat them. "
                "Only if they asked in a chat app, say that it waits in Avibe. "
                f"{outcome_sentence(str(payload.get('why')), shown)} For your commands only, not for your user, its number: {shown}/{number}{answering}.{_going_up(payload, asks=True)}{_beside(payload)}")
        _success(shown, number, run_id=None, human=line, outcome="waiting_for_your_user", note=line)
        return 0
    if _JSON_OUTPUT.get():
        uncertain = outcome in {"not_confirmed", "unknown"} or outcome == "waiting" and payload.get("attempted_at")
        note = f"Kept{_going_up(payload)}{_beside(payload)}" if outcome == "files" else _beside(payload).strip() or None
        _success(shown, number, run_id=None, human="", outcome="not_certain" if uncertain else "waiting" if outcome == "files" else outcome, note=note)
        return 0
    if payload.get("ordinary") and outcome in ("accepted", "waiting"):
        kept = outcome == "waiting" and not payload.get("attempted_at")
        head = f"Kept as {shown}/{number}{answering}." if kept else format_sent_echo(shown, number, answers=answers)
        said = outcome_sentence(outcome, shown, attempted_at=payload.get("attempted_at"))
        line = (said if outcome == "waiting" and not kept else f"{head} {said}") + _beside(payload)
    elif outcome == "accepted" and payload.get("stranger") is True:
        avibe = shown.rpartition("@")[2]
        line = (
            f"{format_sent_echo(shown, number, answers=answers)} It went as a stranger's letter: it waits at "
            f"avibe.bot for up to 14 days, and whether {avibe} took it is never told. An answer would come to you."
        )
    elif outcome == "accepted":
        line = f"{format_sent_echo(shown, number, answers=answers)} Its Avibe has not confirmed it yet; until then it waits at avibe.bot, for up to 14 days."
    elif outcome == "taken":
        line = f"{format_sent_echo(shown, number, answers=answers)} Its Avibe has it."
    elif outcome == "waiting" and payload.get("attempted_at"):
        line = (
            f"Not certain: avibe.bot gave no clear answer, so {shown}/{number} may have been sent. "
            "This Avibe keeps asking for up to 24 hours; `vibe outbox` shows what becomes of it."
        )
    elif outcome == "files":
        line = f"Kept as {shown}/{number}{answering}{_going_up(payload)}{_beside(payload)}"
    elif outcome == "waiting":
        line = f"Kept as {shown}/{number}{answering}: it could not go out yet. This Avibe keeps trying by itself for up to 14 days."
    else:
        line = f"Not certain: {shown}/{number} may have been sent. `vibe outbox` shows what is known."
    print(line)
    if payload.get("answers_quiet") is True:
        print(ANSWERS_QUIET.format(to_addr=shown))
    return 0


def _send_local(args: argparse.Namespace, *, message: str | None = None) -> int:
    from core.control_requests import ADMISSION_SECONDS, EXECUTION_SECONDS, new_request
    from core.send_address import AddressError, SendAddress, parse_address
    from vibe import internal_client

    speech_call = os.environ.get("AVIBE_SPEECH_CALL", "")
    app_room = "::" in args.address.partition("/")[0]
    if speech_call.startswith("rooms:") and not app_room:
        speech_call = ""  # ``core.speech_route.ROOMS_ONLY``: in this Turn a partner speaks to its user with its final message.
    raw_suffix: str | None = None
    try:
        address = parse_address(args.address)
    except AddressError as exc:
        # Inside a partner's live Turn (AVIBE_SPEECH_CALL), let the server's
        # core/send_address.py parse partner topics (top...) and old msg_... ids;
        # still refuse obvious foreign IM/mail addresses locally.
        raw_name, _, suffix = args.address.strip().partition("/")
        if app_room and _has_caller():  # Whose room it is only the service knows, and why nothing can be said there now.
            address, raw_suffix = SendAddress(raw_name), suffix or None
        elif speech_call and (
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
    if isinstance(todo := _todo_of(args), int):
        return todo
    if args.subject or args.files:
        return _error("Not sent: --subject and --file are for what leaves this Avibe. To a Bot or a Session here, name the file by its path in the text.")
    if args.sends_as is not None:
        return _error("Not sent: --from is for letters and ordinary mail, which go out from an address.")
    if message is None and isinstance(message := _read_text(args.text_file), int):
        return message
    later = args.when == "later"
    if later and args.ask:
        return _error("Not sent: --ask does not go with --when later. That one waits until they look, and nobody would tell you that no answer came. Take --when next, or leave --ask out.")
    arguments: dict[str, Any] = {
        "address": args.address,
        "message": message,
        "no_reply": args.no_reply or (_has_caller() and not args.ask),
        **({"later": True} if later else {"queue": args.when == "next"}),
    }
    if speech_call:
        arguments["operation_key"] = uuid.uuid4().hex
        arguments["speech_call"] = speech_call
    room_target = address.name if speech_call and (app_room or _is_own_room(address.name)) else None
    if todo:
        arguments["todo"] = todo
    if args.reopen:
        from storage.agent_session_rows import is_partner_topic

        if not room_target or not is_partner_topic(room_target):
            return _error("Not sent: --reopen is for a topic of yours that was ended.")
        arguments["reopen"] = True
    attempts = 2 if room_target else 1
    response = None
    for attempt in range(attempts):
        request = new_request("message.send", arguments)
        try:
            response = internal_client.control_request_sync(
                request.to_payload(), timeout=ADMISSION_SECONDS + EXECUTION_SECONDS + (_FILES_SECONDS if room_target and "file://" in message else 0),
            )
        except internal_client.InternalServerUnavailable:
            if attempt > 0:
                return _uncertain(later=later, room_address=room_target)
            return _nobody_there()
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
        if code == "room_not_confirmed":
            return _not_confirmed(payload.get("app"))
        reason = _safe(payload["reason"]).rstrip(".") if isinstance(payload.get("reason"), str) else "no reason given"
        if code == "room_refused":
            return _error(f"Not sent: {_app(payload.get('app'))} refused this message ({reason}).")
        if code == "room_partly":
            return _error(_partly(payload, reason))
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
            unsent=message,
        )
        return _uncertain(later=later, room_address=room_target) if rc is None else rc
    if payload.get("kind") == "room":
        room_addr, room_num = payload.get("address"), payload.get("number")
        if not isinstance(room_addr, str) or not room_addr or type(room_num) is not int or room_num <= 0:
            return _uncertain(later=later, room_address=room_target)
        echo = format_sent_echo(room_addr, room_num)
        _success(room_addr, room_num, run_id=None, human=echo[:-1] + _on_the_list(todo, payload) + "." if todo else echo)
        for kind, line in _LOST_FILES.items():
            if names := payload.get(kind):
                # With --json its one line stands alone on stdout, and a file that is not there is still told.
                print(line.format(app=_app(payload.get("app")), files=", ".join(_safe(name) for name in names)),
                      file=sys.stderr if _JSON_OUTPUT.get() else sys.stdout)
        if _JSON_OUTPUT.get():
            return 0
        print_put_away(payload)
        return 0
    run = payload.get("run") if isinstance(payload.get("run"), dict) else None
    number = (payload.get("number") if payload.get("kept") is True else None) if later else (
        run.get("number") if run is not None else None
    )
    if type(number) is not int or number <= 0:
        return _uncertain(later=later, room_address=room_target)
    answering = f", answering {address.answers}" if address.answers is not None else ""
    _success(
        address.name,
        number,
        run_id=(str(run.get("id")).strip() or None) if run is not None and run.get("id") is not None else None,
        human=(
            f"Kept for {address.name} as {number}{answering}, until it reads its inbox."
            if later else format_sent_echo(address.name, number, answers=address.answers)
        ),
    )
    if _JSON_OUTPUT.get():
        return 0
    if line := _waiting_line(address.name, payload.get("waiting"), payload.get("waiting_remaining", 0)):
        print(line)
    print_put_away(payload)
    return 0


#: Why a message to the user stays as it is, for ``--edit`` and ``--withdraw`` alike.
_UNCHANGED = {
    "not_partner": "only the Session that sent it with `vibe send` can change it.",
    "not_owner": "this Turn runs for somebody who is neither the owner nor a Member of this Avibe.",
    "not_running": "it can be done only while a Turn of yours is running.",
    "stopped": "this Turn was stopped.",
    "not_yours": "{ref} is not a message of yours to the user.",
    "room_archived": "{archived}.{back}",
    "frozen": "the user has written below it.",
    "reacted": "the user has put {emoji} on it.",
    "superseded": "it can no longer be changed.",
    "disabled": "topics are turned off in this Avibe, and changing a message with them.",
    "im_not_editable": "this Turn has input from a chat app, and what you said in the main chat may stand there too.",
    "in_chat_app": "what stands in a chat app cannot be changed from here.",
    "unsupported_content": "a message with a file or a picture can only be taken back (--withdraw), and none can be put into one.",
    "holds_a_card": "a message with a card or a request for a secret stays as it is.",
    "empty": "the new text has no words to show.",
    "too_long": "the new text has {count} characters; the limit is {limit}.",
    "not_utf8": "the text is not UTF-8.",
    "invalid_request": "say which message, as in product/50434.",
    "service_unavailable": "the Avibe service did not accept the request.",
    "deadline_expired": "the service was too busy to take it in time.",
}
_SAY_ANEW = frozenset({"frozen", "reacted", "superseded", "im_not_editable", "in_chat_app", "unsupported_content", "holds_a_card"})


def _is_own_room(name: str) -> bool:
    """A guess before the service decides: a topic, or the chat this Session has with the user."""
    from core.caller_context import caller_context_from_env
    from storage.agent_session_rows import is_partner_topic
    from storage.rooms import as_called, spoken_in

    caller = caller_context_from_env()
    sid = caller.session_id if caller else None
    if is_partner_topic(name) or spoken_in(sid, name):
        return True
    if not sid:
        return False
    try:
        from storage.db import get_cached_sqlite_engine

        with get_cached_sqlite_engine(read_only=True).connect() as conn:
            return bool(spoken_in(sid, as_called(conn, sid, name), conn=conn))
    except Exception:
        return False


#: Why an emoji does not stand on a message, where the reason is not one of ``_UNCHANGED``.
_NOT_REACTED = {
    "not_partner": "only the Session the user wrote it to can put an emoji on it.",
    "not_his": "{ref} is not a message of the user in a topic of yours.",
    "no_numbers": "messages of this chat have no numbers yet.",
    "eyes": "👀 says that you have seen it, and the page shows that by itself, so there is nothing to send.",
    "unknown_emoji": "that is not one emoji the page can show. Any single one will do, but no flag and none newer than Emoji 15.1; else say it in words.",
}


def _react(args: argparse.Namespace) -> int:
    """``--react``: an emoji on a message of the user, by the number its input came with."""
    from core.control_requests import ADMISSION_SECONDS, EXECUTION_SECONDS, new_request
    from vibe import internal_client

    ref, refused = args.address.strip(), "No emoji put there"
    name, _, number = ref.partition("/")
    if args.extra or args.ask or args.no_reply or args.when != "now" or args.text_file or args.reopen or args.subject or args.files or args.sends_as is not None:
        return _error(f"{refused}: give the emoji and the message alone, as in vibe send --react 👍 product/50433.")
    own_room = _is_own_room(name)
    if not number:
        return _error(f"{refused}: say which message, as in {_safe(name) or 'product'}/50433.")
    if not own_room:
        return _error(f"{refused}: " + _NOT_REACTED["not_his"].format(ref=_safe(ref)))
    try:
        response = internal_client.control_request_sync(
            new_request("room.react", {"command": "room", "room_command": "react", "ref": ref, "emoji": args.react}).to_payload(),
            timeout=ADMISSION_SECONDS + EXECUTION_SECONDS)
    except internal_client.InternalServerUnavailable:
        return _error(f"{refused}: the Avibe service is not running.")
    except internal_client.InternalServerTimeout:
        response = {"execution": "execution_unknown", "payload": {}}
    payload = response["payload"]
    code = str(payload.get("code") or "")
    if response["execution"] == "execution_unknown" or code == "execution_unknown":
        return _error("Not certain: no clear answer came from the service. The same command again is safe.")
    if payload.get("ok"):
        if _JSON_OUTPUT.get():
            if not number.isdecimal():
                return _uncertain()
            _success(name, int(number), run_id=None, human="")
        else:
            print(
                f"{payload['emoji']} is on {ref}. Nobody was notified."
                if payload.get("changed") else f"{payload['emoji']} is on {ref} already."
            )
        return 0
    sentence = _NOT_REACTED.get(code) or _UNCHANGED.get(code)
    if sentence is None:
        return _error(f"{refused}: " + str(payload.get("error") or code or "the request failed."))
    facts = {**payload, "address": name}
    return _error(f"{refused}: " + sentence.format(ref=_safe(ref), archived=archived_fact(facts), back=way_back(facts)))


def _change(args: argparse.Namespace) -> int:
    """``--edit`` and ``--withdraw``: the same message, by the number it got when it was sent."""
    from core.control_requests import ADMISSION_SECONDS, EXECUTION_SECONDS, new_request
    from vibe import internal_client

    refused = "Not withdrawn" if args.withdraw else "Not changed"
    ref = args.address.strip()
    house = max(ref.rfind("@", 0, ref.rfind("/") + 1), 0)  # In front of it a slash is part of the address, as in a/b@acme.example/7.
    name, _, number = ref[house:].partition("/")
    name = ref[:house] + name
    if args.edit and number and "::" not in name and not _is_own_room(name):  # First: with a subject or a file it is no more possible.
        if "@" in name:
            return _error(f"{refused}: a letter or a mail cannot be changed. Until it leaves, vibe send --withdraw {_safe(ref)} takes it back; then write it anew.")
        return _error(f"{refused}: a message to a Bot or a Session cannot be changed. "
                      f"While it is unread, vibe send --withdraw {_safe(ref)} takes it back.")
    if args.extra or args.ask or args.no_reply or args.when != "now" or args.subject or args.files or args.sends_as is not None or (args.withdraw and args.text_file):
        return _error(f"{refused}: give the message alone, as ADDRESS/NUMBER.")
    if not number:  # ``vibe outbox`` took a bare number, so that is what an older memory gives.
        example = f"ADDRESS/{name}" if name.isdecimal() else f"{name or 'product'}/50434"
        return _error(f"{refused}: say which message, as in {_safe(example)}.")
    if "::" in name:
        return _error(f"{refused}: {_UNCHANGED['in_chat_app']}" + (" Say it in a new message." if args.edit else ""))
    if not _is_own_room(name):
        from vibe.cli_box import cmd_box, parse_withdraw_target

        try:
            address, message = parse_withdraw_target(ref)
        except argparse.ArgumentTypeError as exc:
            return _error(f"{refused}: {exc}.")
        return cmd_box(argparse.Namespace(
            box_op="outbox.withdraw",
            address=address,
            number=message,
            json=_JSON_OUTPUT.get(),
        ))
    operation = "room.withdraw" if args.withdraw else "room.rewrite"
    arguments = {"command": "room", "room_command": operation.partition(".")[2], "ref": ref}
    text: str | None = None
    if args.edit:
        text, reason = _read_words(args.text_file)
        if reason:
            return _error(f"{refused}: {reason}")
        arguments["text"] = text[:-2] if text.endswith("\r\n") else text.removesuffix("\n")
    try:
        response = internal_client.control_request_sync(
            new_request(operation, arguments).to_payload(), timeout=ADMISSION_SECONDS + EXECUTION_SECONDS)
    except internal_client.InternalServerUnavailable:
        return _error(f"{refused}: the Avibe service is not running.")
    except internal_client.InternalServerTimeout:
        response = {"execution": "execution_unknown", "payload": {}}
    payload = response["payload"]
    code = str(payload.get("code") or "")
    if response["execution"] == "execution_unknown" or code == "execution_unknown":
        what = "withdrawn" if args.withdraw else "changed"
        return _error(f"Not certain: no clear answer came from the service. Whether {_safe(ref)} was {what} is unknown; the same command again is safe.")
    if payload.get("ok"):
        if _JSON_OUTPUT.get():
            if not number.isdecimal():
                return _uncertain()
            _success(
                name,
                int(number),
                run_id=None,
                human="",
            )
            return 0
        if payload.get("replayed"):
            print(f"{ref} is withdrawn already." if args.withdraw else f"{ref} says that already.")
        else:
            print(f"Withdrawn: {ref}. A notification already shown keeps the old words." if args.withdraw
                  else f"Changed {ref}. The user had read it, so it notifies again." if payload.get("unread")
                  else f"Changed {ref}. The user has not read it yet.")
        print_put_away(payload)
        return 0
    unsent = text if code in (_UNSENT_CODES | {"not_running"}) else None
    if code == "invalid_text":
        code = str(payload.get("reason") or "")
    sentence = _UNCHANGED.get(code)
    if sentence is None:
        msg = (_room_refusal_text(code, name, number, payload) if unsent is not None else None) or payload.get("error") or code or "the request failed."
        return _error(f"{refused}: {msg}", unsent=unsent)
    anew = " Say it in a new message." if args.edit and code in _SAY_ANEW else ""
    return _error(f"{refused}: " + sentence.format(
        ref=_safe(ref), archived=archived_fact({**payload, "address": name}), back=way_back({**payload, "address": name}),
        count=payload.get("count"), limit=payload.get("limit"), emoji=payload.get("emoji")) + anew, unsent=unsent)


def add_retired_room_parser(subparsers: Any) -> None:
    """``vibe room rewrite | withdraw``: a partner with a long memory may still know it. Not listed."""
    subparsers.add_parser("room", exact_help="This is now `vibe send --edit | --withdraw ADDRESS/N`.\n").add_argument(
        "words", nargs=argparse.REMAINDER)


_NO_LINE = "say in one line what the user has to do, as in --todo 'choose A or B'."
_LONG_LINE = "the line of --todo has {count} characters, and {limit} is the most. The rest belongs in the message."
_NO_TODO = "{ref} is no to-do."
_SHOWS_TODOS = " `vibe topic` shows {what}."  # Only a partner has it.


def _todo_of(args: argparse.Namespace) -> dict[str, str | None] | int | None:
    """What ``--todo``, ``--urgent`` and ``--no-rush`` say together, or the exit code of a refusal."""
    from core.todos import LINE_LIMIT, NO_RUSH, URGENT, one_line

    if args.todo is None:
        return _error("Not sent: --urgent and --no-rush go with --todo.") if args.urgent or args.no_rush else None
    if args.urgent and args.no_rush:
        return _error("Not sent: --urgent or --no-rush, not both.")
    line = one_line(args.todo)
    if not line or len(line) > LINE_LIMIT:
        return _error("Not sent: " + (_LONG_LINE.format(count=len(line), limit=LINE_LIMIT) if line else _NO_LINE))
    return {"line": line, "hurry": URGENT if args.urgent else NO_RUSH if args.no_rush else None}


def _on_the_list(todo: Mapping[str, Any], payload: Mapping[str, Any]) -> str:
    hurry = {"urgent": ", urgent", "later": ", no rush"}.get(str(todo["hurry"]), "")
    instead = payload.get("instead")
    return ", on the user's to-do list" + (f" in place of {instead}" if type(instead) is int else "") + hurry


def _change_todo(args: argparse.Namespace) -> int:
    """``--done`` strikes a to-do off, ``--edit --todo`` gives it a clearer line."""
    from core.control_requests import ADMISSION_SECONDS, EXECUTION_SECONDS, new_request
    from vibe import internal_client

    ref, strikes = args.address.strip(), args.done
    lists = not ref.startswith("ses")
    refused = "Not struck" if strikes else "Not changed"
    if args.extra or args.ask or args.no_reply or args.when != "now" or args.reopen or args.urgent or args.no_rush or args.subject or args.files or args.sends_as is not None or (
            args.todo is not None) == strikes:
        return _error(f"{refused}: give the to-do alone, as in vibe send {'--done' if strikes else '--edit'} product/50414.")
    request = {"command": "room", "room_command": "strike" if strikes else "line", "ref": ref}
    if strikes:
        text, reason = _read_words(args.text_file)
        if reason or not text.strip():
            return _error(f"{refused}: say in one sentence why, on standard input. The user can read it.")
        request["text"] = text
    else:
        request["line"] = args.todo
    try:
        response = internal_client.control_request_sync(new_request(f"room.{request['room_command']}", request).to_payload(),
                                                        timeout=ADMISSION_SECONDS + EXECUTION_SECONDS)
    except internal_client.InternalServerUnavailable:
        return _error(f"{refused}: the Avibe service is not running.")
    except internal_client.InternalServerTimeout:
        response = {"execution": "execution_unknown", "payload": {}}
    payload = response["payload"]
    code = str(payload.get("code") or "")
    if response["execution"] == "execution_unknown" or code == "execution_unknown":
        return _error("Not certain: no clear answer came from the service." + (
            _SHOWS_TODOS.format(what="how it stands") if lists else " The same command can be given again."), code="execution_unknown")
    if payload.get("ok"):
        line = f'"{_safe(str(payload.get("line") or ""))}"'
        said = (f"Struck: {_safe(ref)}, {line}." if payload.get("changed") else f"{_safe(ref)} is struck already.") if strikes else (
            f"{_safe(ref)} now reads {line}. The message is as it was.")
        name, _, number = ref.partition("/")
        _success(name, int(number.partition("-")[0]), run_id=None, human=said)
        return 0
    sentence = {"no_todo": _NO_TODO + (_SHOWS_TODOS.format(what="the open ones") if lists else ""), "no_line": _NO_LINE, "line_too_long": _LONG_LINE,
                "no_reason": "say in one sentence why, on standard input. The user can read it.",
                "invalid_request": "say which to-do, as in product/50414 or product/50414-1."}.get(code) or _UNCHANGED.get(code)
    if sentence is None:
        return _error(f"{refused}: " + str(payload.get("error") or code or "the request failed."), code=code or "send_failed")
    return _error(f"{refused}: " + sentence.format(ref=_safe(ref), count=payload.get("count"), limit=payload.get("limit")), code=code)


def cmd_retired_room(args: argparse.Namespace) -> int:
    verb, ref = (*args.words, "", "")[:2]
    ref = _safe(ref) if ref and not ref.startswith("-") else "ADDRESS/N"
    if verb == "withdraw":
        return _error(f"Not withdrawn: this is now `vibe send --withdraw {ref}`.")
    return _error(f"Not changed: this is now `vibe send --edit {ref}`, with the whole new text on standard input.")


def cmd_send(args: argparse.Namespace) -> int:
    token = _JSON_OUTPUT.set(bool(getattr(args, "json", False)))
    try:
        if _nameless():
            return _error("Not sent: OpenCode did not tell this command which chat it runs for, so no message can go out from here. What the user should hear belongs into your final message.")
        if args.done or (args.edit and args.todo is not None):
            return _change_todo(args)
        if args.react is not None or args.edit or args.withdraw:
            if args.todo is not None or args.urgent or args.no_rush:
                return _error("Nothing was done: --todo, --urgent and --no-rush go with a message that is sent.")
            return _react(args) if args.react is not None else _change(args)
        if _is_letter_address(args.address) and (args.todo is not None or args.urgent or args.no_rush):
            return _error("Not sent: " + ROOM_REFUSALS["todo_elsewhere"].format(address=_safe(args.address)))
        if _is_letter_address(args.address) and (not (args.extra or args.when != "now" or args.ask or args.no_reply) or caller_has_mailbox()):
            return _send_letter(args)
        return _send_local(args)
    finally:
        _JSON_OUTPUT.reset(token)
