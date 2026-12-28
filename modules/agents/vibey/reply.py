"""Send only to an explicitly addressed IM room; never emit a Turn output."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import replace
import errno
import json
import re
from typing import Any

from sqlalchemy.engine import Engine

from core.agent_core.messages import text
from core.agent_core.tools.base import ToolContext, ToolResult, ToolSpec
from core.folder_health import FolderTimeout
from core.im_input import _NATIVE_ID
from core.im_reply import Refused, claim, destination, parse_room
from core.live_database_files import DatabaseReadDenied
from core.reply_attachments import AttachmentRefused, admit_file, supports_uploads, upload, upload_limit
from core.reply_enhancer import process_reply, strip_silent_blocks
from modules.im.base import RoomNotBound
from modules.im.one_try import refusal


def _failure(exc: Exception) -> dict:
    # Only a definite rejection allows the model to consider sending again.
    # Never echo SDK exceptions containing request URLs or headers.
    if isinstance(exc, RoomNotBound):
        return {"ok": False, "code": "not_bound"}
    reason = refusal(exc)
    return {"ok": False, "code": "uncertain"} if reason is None else {"ok": False, "code": "failed", "reason": reason}


def _without_broadcast(platform: str, body: str) -> str:
    if platform == "lark":
        return re.sub(r'''<(?=at\s+[^>]*?\bid\s*=\s*['"]?all\b)''', "＜", body, flags=re.I)
    return body


_REASONS = {
    "unknown_thread": "That thread or message is not known in this room; use ids from an IM line of the room.",
    "unknown_reply_to": "That thread or message is not known in this room; use ids from an IM line of the room.",
    "attachment_refused": "Nothing was sent: a file was refused (see files). Drop or replace it and send again.",
    "attachments_unsupported": "This room cannot receive files; nothing was sent.",
}


class _FilesIncomplete(Exception):
    """Every text part arrived, and at least one file did not (see ``files``)."""


def _definite(exc: Exception) -> bool:
    return _failure(exc)["code"] == "failed"


def receipt_result(receipt: dict) -> ToolResult:
    return ToolResult((text(json.dumps(receipt, ensure_ascii=False)),), is_error=not receipt["ok"])


class ReplyTool:
    spec = ToolSpec(
        "reply",
        "Send into a room bound to you: text, and files as `![](file:///abs/path)` or `[label](file:///abs/path)` "
        "links (a label stays in the text), sent after the text. `room` is an IM line's `room=` verbatim (thread "
        "included), `reply_to` its `message=` id; never invent either. Not for acknowledging. After `uncertain`, "
        "or `failed` with `parts_sent`, some text may have arrived: do not resend. `files` gives each file's "
        "status: send again only those `failed` or `not_sent`, as links with empty labels and no other text. "
        "After `not_bound`, `unknown_thread`, `unknown_reply_to` or `invalid_room`, do not guess another address.",
        {"type": "object", "properties": {key: {"type": "string"} for key in ("room", "text", "reply_to")},
         "required": ["room", "text"], "additionalProperties": False},
    )

    def __init__(self, controller, engine: Engine, session_id: str, live: Callable[[], bool]) -> None:
        self.controller = controller
        self.engine = engine
        self.session_id = session_id
        self.live = live

    async def execute(self, arguments: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
        call = ctx.call
        if not call or call.session_id != self.session_id or not self.live() or ctx.cancel.cancelled:
            return receipt_result({"ok": False, "code": "bot_unavailable"})
        previous = await asyncio.to_thread(claim, self.engine, call)
        if previous:
            return receipt_result(previous)
        sent, files = [], []
        try:
            receipt = await self._send(arguments, ctx, sent, files)
        except _FilesIncomplete:
            uncertain = any(entry["status"] == "uncertain" for entry in files)
            receipt = {"ok": False, "code": "uncertain" if uncertain else "failed"}
            if not uncertain:
                receipt["reason"] = "Send again only the files marked failed or not_sent, without the text."
        except Refused as exc:
            receipt = {"ok": False, "code": str(exc)}
            if str(exc) in _REASONS:
                receipt["reason"] = _REASONS[str(exc)]
        except Exception as exc:
            receipt = _failure(exc)
        if sent and not receipt["ok"]:
            receipt.update(message_id=sent[0], parts_sent=len(sent))
        if files:
            receipt["files"] = files
        await asyncio.to_thread(claim, self.engine, call, receipt)
        return receipt_result(receipt)

    async def _send(self, arguments: Mapping[str, Any], ctx: ToolContext, sent: list[str], files: list[dict]) -> dict:
        room = parse_room(arguments.get("room", ""))
        body = arguments["text"].strip() if isinstance(arguments.get("text"), str) else ""
        reply_to = arguments.get("reply_to")
        if "reply_to" in arguments and (not isinstance(reply_to, str) or not _NATIVE_ID.fullmatch(reply_to)):
            raise Refused("unknown_reply_to")
        if not body or strip_silent_blocks(body) != body:
            raise Refused("unsupported")
        parsed = process_reply("\n" + body)
        if parsed.buttons or parsed.secret_requests:
            raise Refused("unsupported")
        # File links go as attachments, their labels stay in the text: the final reply's rule.
        body = (parsed.text if parsed.files else parsed.visible_text).strip()
        if not body and not parsed.files:
            raise Refused("unsupported")
        files.extend({"file": link.path, "status": "not_sent"} for link in parsed.files)
        platform = room.platform
        body = _without_broadcast(platform, body)
        target = await asyncio.to_thread(destination, self.engine, self.session_id, room, reply_to)
        # Validate the requested message above, but send and report the same native
        # parent. Slack and Lark address the thread root, not a nested reply.
        threaded = platform in {"slack", "lark"}
        if threaded:
            parent = target.thread_id or reply_to
        elif platform == "telegram":
            parent = reply_to
        else:
            parent = None
        client = self.controller.im_clients.get(platform)
        if not client or not self.controller.is_im_transport_ready(platform):
            raise Refused("platform_unavailable")
        # Files go where the text goes: into the thread a Slack or Lark reply opens.
        file_target = replace(target, thread_id=parent) if threaded and parent else target
        if platform == "telegram" and parent:
            file_target = replace(target, platform_specific={**(target.platform_specific or {}), "reply_to": parent})
        admitted = await self._admit(parsed.files, client, file_target, files)

        async def still_open() -> None:
            current = await asyncio.to_thread(destination, self.engine, self.session_id, room, reply_to)
            if current.channel_id != target.channel_id:
                raise Refused("not_bound")
            if ctx.cancel.cancelled or not self.live():
                raise Refused("bot_unavailable")
            if self.controller.im_clients.get(platform) is not client or not self.controller.is_im_transport_ready(platform):
                raise Refused("platform_unavailable")

        if body:
            if platform == "wechat":
                body = await asyncio.to_thread(client.format_markdown, body)
            splitter = self.controller.message_dispatcher.split_room_reply
            chunks = await asyncio.to_thread(splitter, target, body)
        else:
            chunks = []
        for chunk in chunks:
            await still_open()
            mid = await client.send_message(target, chunk, parse_mode="markdown", reply_to=parent)
            if not mid:
                raise Refused("uncertain")
            sent.append(str(mid))
        for entry, file in zip(files, admitted):
            await still_open()
            await self._upload(client, file_target, file, entry)
        if any(entry["status"] != "sent" for entry in files):
            raise _FilesIncomplete()
        receipt = {"ok": True, "room": room.to_key()}
        if sent:
            receipt["message_id"] = sent[0]
        if len(sent) > 1:
            receipt["parts"] = len(sent)
        if reply_to:
            receipt["reply_to_applied"] = parent == reply_to
            if threaded:
                receipt["threaded"] = True
        if platform == "wechat" and sent and sent[0].startswith("wc-"):
            receipt["message_id_native"] = False
        return receipt

    async def _admit(self, links, client, target, files: list[dict]) -> list:
        """Every file passes before anything is sent; a refusal names the file and why."""
        if not links:
            return []
        if not supports_uploads(client, target):
            raise Refused("attachments_unsupported")
        limit = upload_limit(client, target, getattr(self.controller, "config", None))
        admitted = []
        for link, entry in zip(links, files):
            try:
                admitted.append(await admit_file(link, max_bytes=limit))
                continue
            except AttachmentRefused as exc:
                entry.update(status="refused", reason=exc.reason)
                if exc.reason == "too_large":
                    entry.update(size=exc.size, limit=exc.limit)
            except FolderTimeout:
                entry.update(status="refused", reason="unavailable")
            except (OSError, ValueError):
                entry.update(status="refused", reason="unreadable")
        if len(admitted) != len(links):
            raise Refused("attachment_refused")
        return admitted

    @staticmethod
    async def _upload(client, target, file, entry: dict) -> None:
        try:
            # An uncertain image upload may have arrived: never send it once more as a file.
            native = await upload(client, target, file, image_as_file=_definite)
        except DatabaseReadDenied:
            entry.update(status="refused", reason="protected_path")
            return
        except FolderTimeout:
            entry.update(status="failed", reason="unavailable")
            return
        except NotImplementedError:
            entry.update(status="failed", reason="unsupported")
            return
        except Exception as exc:
            if isinstance(exc, OSError) and exc.errno == errno.EFBIG:
                entry.update(status="refused", reason="too_large")  # It grew past the limit after admission.
                return
            failure = _failure(exc)
            if failure["code"] == "not_bound":
                raise Refused("not_bound") from None
            entry["status"] = failure["code"]
            if "reason" in failure:
                entry["reason"] = failure["reason"]
            return
        if not native:
            entry["status"] = "uncertain"
            return
        entry.update(status="sent", id=str(native))
