"""Argparse surface, input reading, and output shaping for ``vibe room``."""

from __future__ import annotations

import os
import sys
from typing import Any, Mapping

from core.message_output import DEFAULT_RESULT_MAX_CHARS
from core.room_texts import DONE, HELP, REFUSED, REPLAYED

MAX_TEXT_FILE_BYTES = 8 * 1024 * 1024


class RoomRefusalError(Exception):
    """Local client-side refusal carrying a ready-to-print ``vibe room`` payload."""

    def __init__(self, payload: dict[str, Any]):
        super().__init__(payload.get("code", "room_refusal"))
        self.payload = payload


class _TextFileTooLargeError(Exception):
    """Raised when ``--text-file`` exceeds ``MAX_TEXT_FILE_BYTES``."""


def add_room_parser(subparsers: Any) -> None:
    """Register ``vibe room`` (unlisted in top-level ``vibe --help``) and its subcommands."""
    room = subparsers.add_parser(
        "room",
        usage="vibe room {rewrite,withdraw} ...",
        exact_help=HELP["room"],
        allow_abbrev=False,
    )
    room.error_help_command = "vibe room --help"
    verbs = room.add_subparsers(dest="room_command", metavar="{rewrite,withdraw}")
    verbs.required = True

    rewrite = verbs.add_parser(
        "rewrite",
        usage="vibe room rewrite REF --text-file PATH",
        exact_help=HELP["rewrite"],
        allow_abbrev=False,
    )
    rewrite.error_help_command = "vibe room rewrite --help"
    rewrite.add_argument("ref", metavar="REF")
    rewrite.add_argument("--text-file", dest="text_file", required=True, metavar="PATH")

    withdraw = verbs.add_parser(
        "withdraw",
        usage="vibe room withdraw REF",
        exact_help=HELP["withdraw"],
        allow_abbrev=False,
    )
    withdraw.error_help_command = "vibe room withdraw --help"
    withdraw.add_argument("ref", metavar="REF")


def _strip_one_final_newline(text: str) -> str:
    if text.endswith("\r\n"):
        return text[:-2]
    if text.endswith("\n"):
        return text[:-1]
    return text


def _read_bounded_bytes(stream: Any, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while total <= max_bytes:
        chunk = stream.read(max_bytes - total + 1)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _read_bounded_text(stream: Any, max_bytes: int) -> str:
    chunks: list[str] = []
    total = 0
    while total <= max_bytes:
        chunk = stream.read(max_bytes - total + 1)
        if not chunk:
            break
        try:
            encoded_len = len(chunk.encode("utf-8", errors="strict"))
        except UnicodeEncodeError as exc:
            raise UnicodeDecodeError("utf-8", b"", 0, 1, str(exc)) from exc
        total += encoded_len
        if total > max_bytes:
            raise _TextFileTooLargeError()
        chunks.append(chunk)
    return "".join(chunks)


def read_text_file(path: str) -> str:
    """Read bounded raw bytes from ``path`` or stdin (``-``), decode strict UTF-8, strip one final newline.

    Unreadable or oversized files raise ``TaskCliError`` (in the style of ``--message-file``); invalid UTF-8
    raises ``UnicodeDecodeError``.
    """
    from vibe.cli import TaskCliError

    def read_failed(detail: str, cause: BaseException | None = None) -> TaskCliError:
        err = TaskCliError(
            f"failed to read text file: {detail}",
            code="text_file_read_failed",
            help_command="vibe room rewrite --help",
            details={"text_file": path},
        )
        if cause is not None:
            err.__cause__ = cause
        return err

    if not path:
        raise read_failed("path is empty")
    stdin = sys.stdin
    if (path == "-" and stdin is not None and getattr(stdin, "isatty", lambda: False)()) or (
        path == "/dev/stdin" and os.isatty(0)
    ):
        raise TaskCliError(
            f"--text-file {path} reads standard input, which is a terminal here; "
            "pipe the text or write a heredoc (<<'MSG_END' ... MSG_END).",
            code="text_file_read_failed",
            help_command="vibe room rewrite --help",
            details={"text_file": path},
        )

    cap = MAX_TEXT_FILE_BYTES
    if path == "-":
        if stdin is None:
            text = ""
        else:
            buf = getattr(stdin, "buffer", None)
            if buf is not None:
                try:
                    raw_bytes = _read_bounded_bytes(buf, cap)
                except OSError as exc:
                    raise read_failed(str(exc), exc) from exc
                if len(raw_bytes) > cap:
                    raise read_failed("larger than 8 MB")
                text = raw_bytes.decode("utf-8", errors="strict")
            else:
                try:
                    text = _read_bounded_text(stdin, cap)
                except OSError as exc:
                    raise read_failed(str(exc), exc) from exc
                except _TextFileTooLargeError as exc:
                    raise read_failed("larger than 8 MB", exc) from exc
    else:
        try:
            with open(path, "rb") as stream:
                raw_bytes = _read_bounded_bytes(stream, cap)
        except (OSError, ValueError) as exc:
            raise read_failed(str(exc), exc) from exc
        if len(raw_bytes) > cap:
            raise read_failed("larger than 8 MB")
        text = raw_bytes.decode("utf-8", errors="strict")

    return _strip_one_final_newline(text)


def invalid_utf8_payload(ref: str) -> dict[str, Any]:
    """Local refusal payload when ``--text-file`` bytes are not valid UTF-8."""
    return {
        "schema_version": 1,
        "ok": False,
        "kind": "error",
        "changed": False,
        "code": "invalid_text",
        "reason": "not_utf8",
        "ref": ref,
        "message": REFUSED["invalid_text.not_utf8"],
    }


def too_long_payload(ref: str, *, count: int, limit: int = DEFAULT_RESULT_MAX_CHARS) -> dict[str, Any]:
    """Local refusal payload when normalized text exceeds ``DEFAULT_RESULT_MAX_CHARS``."""
    return {
        "schema_version": 1,
        "ok": False,
        "kind": "error",
        "changed": False,
        "code": "invalid_text",
        "reason": "too_long",
        "count": count,
        "limit": limit,
        "ref": ref,
        "message": REFUSED["invalid_text.too_long"].format(count=count, limit=limit),
    }


def prepare_rewrite_text(path: str, *, ref: str) -> str:
    """Read, strictly decode, strip one final newline, and enforce the character limit locally."""
    try:
        text = read_text_file(path)
    except UnicodeDecodeError as exc:
        raise RoomRefusalError(invalid_utf8_payload(ref)) from exc
    if len(text) > DEFAULT_RESULT_MAX_CHARS:
        raise RoomRefusalError(too_long_payload(ref, count=len(text), limit=DEFAULT_RESULT_MAX_CHARS))
    return text


def _refusal_template(payload: Mapping[str, Any], *, marked: bool = False) -> str | None:
    code = payload.get("code")
    if code == "invalid_text":
        reason = payload.get("reason")
        return REFUSED.get(f"invalid_text.{reason}") if isinstance(reason, str) else None
    if isinstance(code, str) and not code.startswith("invalid_text."):
        if marked:
            from core.speaking_texts import T08_ROOM_REFUSED

            if code in T08_ROOM_REFUSED:
                return T08_ROOM_REFUSED[code]
        return REFUSED.get(code)
    return None


def _refusal_slots(payload: Mapping[str, Any], *, fallback_ref: str | None) -> dict[str, Any]:
    slots: dict[str, Any] = {}
    ref_value = payload.get("ref")
    if isinstance(ref_value, str) and ref_value:
        slots["ref"] = ref_value
    elif isinstance(fallback_ref, str) and fallback_ref:
        slots["ref"] = fallback_ref
    current_ref = payload.get("current_ref")
    if isinstance(current_ref, str) and current_ref:
        slots["current_ref"] = current_ref
    for key in ("count", "limit"):
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            slots[key] = value
    return slots


def format_response(
    verb: str,
    response: Mapping[str, Any],
    *,
    ref: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Shape a control response for ``vibe room`` with Product's sentence in ``message``."""
    payload = response.get("payload")
    body = dict(payload) if isinstance(payload, Mapping) else {}
    execution = response.get("execution") or body.get("execution")
    schema_version = body.get("schema_version", 1)

    if body.get("ok") is True:
        out = {
            "schema_version": schema_version,
            "ok": True,
            "kind": body.get("kind") or f"room.{verb}",
            **body,
        }
        marked = out.pop("speaks_by_send", False) is True
        verb_key = "withdrawn" if out.get("withdrawn", verb == "withdraw") else "rewritten"
        if marked:
            from core.speaking_texts import T08_ROOM_DONE, T08_ROOM_REPLAYED

            table = T08_ROOM_REPLAYED if out.get("replayed") is True else T08_ROOM_DONE
        else:
            table = REPLAYED if out.get("replayed") is True else DONE
        result_ref = out.get("ref")
        if isinstance(result_ref, str) and result_ref:
            out["message"] = table[verb_key].format(ref=result_ref)
        return out, 0

    marked = body.get("speaks_by_send") is True
    code = body.get("code")
    if execution == "execution_unknown" or code == "execution_unknown":
        out = {
            "schema_version": schema_version,
            "ok": False,
            "kind": "error",
            "changed": None,
            "code": "execution_unknown",
            "message": REFUSED["execution_unknown"],
        }
        if "ref" in body:
            out["ref"] = body["ref"]
        return out, 1

    if code == "service_unavailable" or (code == "deadline_expired" and execution == "not_executed"):
        service_msg = REFUSED["service_unavailable"]
        if marked:
            from core.speaking_texts import T08_ROOM_REFUSED

            service_msg = T08_ROOM_REFUSED["service_unavailable"]
        out = {
            "schema_version": schema_version,
            "ok": False,
            "kind": "error",
            "changed": False,
            "code": "service_unavailable",
            "message": service_msg,
        }
        if "ref" in body:
            out["ref"] = body["ref"]
        return out, 1

    if code == "deadline_expired":
        out = {
            "schema_version": schema_version,
            "ok": False,
            "kind": "error",
            "changed": None,
            "code": "execution_unknown",
            "message": REFUSED["execution_unknown"],
        }
        if "ref" in body:
            out["ref"] = body["ref"]
        return out, 1

    out = {
        "schema_version": schema_version,
        "ok": False,
        "kind": "error",
        **body,
    }
    out.pop("speaks_by_send", None)
    template = _refusal_template(out, marked=marked)
    if template is not None:
        try:
            out["message"] = template.format(**_refusal_slots(out, fallback_ref=ref))
        except (KeyError, ValueError):
            pass
    return out, 1
