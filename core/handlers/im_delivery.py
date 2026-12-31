"""Native IM ingress: address an existing Bot home, never an Agent anchor."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection

from config.json_time import json_dumps, utc_now_iso
from config.v2_settings import make_thread_native_id
from core.bots import RESERVED_BOT_HANDLES
from core.folder_health import FolderPool, read_folder
from core.inbound_attachment_lease import InboundAttachmentLease
from storage.agent_session_rows import bot_session_id_for_handle
from core.im_input import admit_bot_im_input
from core.message_context import resolve_context_platform, resolve_context_thread_id
from modules.im import MessageContext
from modules.im.base import FileAttachment
from storage import media_service, message_deliveries
from storage.agent_session_rows import reserve_write_lock, visible_bot_session_agent_id
from storage.db import get_cached_sqlite_engine
from storage.models import agent_sessions, agents, scope_settings, state_meta
from storage.settings_service import make_scope_id, room_handles

logger = logging.getLogger(__name__)


class ChannelNames:
    """Controller-loop cache. A miss never waits for network I/O on the admission path."""

    def __init__(self) -> None:
        self._names: dict[tuple[str, str], tuple[Any, float, str | None]] = {}
        self._pending: dict[tuple[str, str], asyncio.Task] = {}

    async def lookup(self, client: Any, context: MessageContext) -> str | None:
        data = context.platform_specific or {}
        platform = resolve_context_platform(context)
        if data.get("is_dm") or platform == "wechat":
            return None
        if platform == "telegram":
            return data.get("chat_title")
        if client is None or platform not in {"slack", "discord", "lark", "feishu"}:
            return None
        key = (platform, context.channel_id)
        loop = asyncio.get_running_loop()
        cached = self._names.get(key)
        if cached and cached[0] is client and cached[1] > loop.time():
            return cached[2]
        if key in self._pending or len(self._pending) >= 32:
            return None

        async def refresh() -> str | None:
            name = None
            try:
                # Slack Connect may already have fetched the channel during routing.
                lookup = getattr(client, "_get_channel_info_cached", None) if platform == "slack" and not cached else None
                info = await (lookup or client.get_channel_info)(key[1])
                value = info.get("name")
                # Discord and Lark return the ID as a fallback on failure.
                if isinstance(value, str) and value != key[1]:
                    name = value
            except Exception:
                logger.debug("IM channel name unavailable")
            if len(self._names) >= 512:
                self._names.pop(next(iter(self._names)))
            self._names[key] = (client, loop.time() + (60 if name else 5), name)
            return name

        task = self._pending[key] = asyncio.create_task(refresh())
        deadline = loop.call_later(5, task.cancel)

        def finished(_task: asyncio.Task) -> None:
            deadline.cancel()
            self._pending.pop(key, None)

        task.add_done_callback(finished)
        # Let in-memory adapter lookups finish. A suspended lookup only warms the next input.
        await asyncio.sleep(0)
        return task.result() if task.done() and not task.cancelled() else None


# Bot attachments appear in an unquoted file list. Keep only a bounded media
# type, never client-supplied prose or parameters from the IM document.
_MIME_NAME = r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}"
_BOT_MIME = re.compile(rf"{_MIME_NAME}/{_MIME_NAME}")


_PROBES = FolderPool(4, thread_name_prefix="im-media")


@dataclass(frozen=True)
class _PreparedFile:
    name: str
    size: int | None
    mime: str
    metadata: tuple


async def prepare_im_files(
    files: list[FileAttachment], lease: InboundAttachmentLease | None, *, for_bot: bool = False,
) -> list[_PreparedFile] | Exception:
    """Probe before taking the writer. Only an eligible, nonduplicate input needs the result."""
    records = {record.path: record for record in lease.records} if lease else {}
    prepared = []
    for file in files:
        if not file.local_path:
            continue
        # Vibey lists files in a system block. Neither field can start a new line.
        if str(file.local_path).splitlines() != [str(file.local_path)]:
            return ValueError("Invalid IM attachment path")
        if for_bot:
            mime = (file.mimetype or "").partition(";")[0].strip(" \t")
            if not _BOT_MIME.fullmatch(mime):
                mime = "application/octet-stream"
        else:
            mime = " ".join((file.mimetype or "").splitlines())
        path = Path(file.local_path)
        kind = "image" if mime.startswith("image/") else "file"
        probe = partial(media_service.prepare_inbound_file, str(file.local_path), kind, mime, expected=records.get(path))
        try:
            info = await read_folder(path.parent, probe, pool=_PROBES)
        except Exception as exc:
            return exc
        prepared.append(_PreparedFile(file.name, file.size, mime, info))
    # A slower sibling can leave earlier paths stale. Recheck the published
    # batch together, before passing only immutable facts to the transaction.
    if records:
        try:
            await read_folder(next(iter(records)).parent, lease.verify_directory, pool=_PROBES)
        except Exception as exc:
            return exc
    return prepared


def register_im_files(
    conn: Connection, session_id: str, scope_id: str | None, files: list[_PreparedFile] | Exception,
) -> list[dict[str, Any]]:
    if isinstance(files, Exception):
        raise files
    refs = []
    for file in files:
        mime = file.mime
        token = media_service.register(
            conn, scope_id=scope_id, session_id=session_id, kind="image" if mime.startswith("image/") else "file",
            source="im_inbound", local_path=file.metadata[0], file_name=file.name, content_type=mime, prepared=file.metadata,
        )
        refs.append({"token": token, "name": file.name, "mimetype": mime, "size": file.size})
    return refs


def _still_bound(conn: Connection, context: MessageContext, handle: str) -> str | None:
    """A download or name lookup may have raced a rebind, disable, or revocation."""
    platform = resolve_context_platform(context)
    if platform == "feishu":
        platform = "lark"
    sender = make_scope_id(platform, "user", context.user_id)
    dm = (context.platform_specific or {}).get("is_dm")
    room = sender if dm else make_scope_id(platform, "channel", context.channel_id)
    thread = resolve_context_thread_id(context)
    topic = make_scope_id(platform, "thread", make_thread_native_id(context.channel_id, thread)) if thread else None
    rows = {row.scope_id: row for row in conn.execute(
        select(scope_settings.c.scope_id, scope_settings.c.enabled, scope_settings.c.settings_json)
        .where(scope_settings.c.scope_id.in_([sender, room, topic]))
    )}
    route = rows.get(topic) or rows.get(room)
    if not route or not route.enabled:
        return None
    settings = json.loads(route.settings_json)
    if not dm and settings.get("require_bind") and not (sender in rows and rows[sender].enabled):
        return None
    return route.scope_id if room_handles(route.scope_id, settings) == [handle] else None


@dataclass(frozen=True)
class RemovedBotNotice:
    name: str


def _claim_removal(conn: Connection, scope_id: str, handle: str) -> RemovedBotNotice | None:
    # A removal retains the Bot home. Never infer one from unavailability alone.
    if handle in RESERVED_BOT_HANDLES:
        return None
    home, agent = agent_sessions.c, agents.c
    metadata = conn.scalar(
        select(agent.metadata_json).select_from(agent_sessions.join(agents, agent.id == home.agent_id)).where(
            home.id == bot_session_id_for_handle(conn, handle), home.scope_id.is_(None), home.status == "active",
            home.visibility == "foreground", home.agent_backend == "vibey",
            func.json_extract(home.metadata_json, "$.kind") == "bot",
            agent.backend == "vibey", agent.enabled.is_(True), agent.archived_at.is_(None),
        )
    )
    if metadata is None:
        metadata = conn.scalar(
            select(agent.metadata_json).where(
                agent.backend == "vibey",
                func.json_extract(agent.metadata_json, "$.bot.handle") == handle,
                func.json_extract(agent.metadata_json, "$.bot.from_chat").is_not(None),
                func.json_extract(agent.metadata_json, "$.bot.removed_at").is_not(None),
            ).limit(1)
        )
    record = json.loads(metadata or "{}").get("bot")
    if not isinstance(record, dict) or record.get("handle") != handle:
        return None
    name, removed_at = record.get("display_name"), record.get("removed_at")
    if not all(isinstance(value, str) and value.strip() for value in (name, removed_at)):
        return None
    # One slot per effective binding, independent of settings saves. Commit before sending.
    values = dict(value_json=json_dumps([handle, removed_at]), updated_at=utc_now_iso())
    stmt = sqlite_insert(state_meta).values(key=f"im_removed_bot:{scope_id}", **values)
    claimed = conn.execute(stmt.on_conflict_do_update(
        index_elements=[state_meta.c.key], set_=values, where=state_meta.c.value_json != stmt.excluded.value_json,
    ))
    return RemovedBotNotice(name) if claimed.rowcount == 1 else None


def partner_stop_target(context: MessageContext, handle: str) -> bool | RemovedBotNotice:
    """Check the captured partner, not the room's possibly newer route."""
    with get_cached_sqlite_engine().begin() as conn:
        if visible_bot_session_agent_id(conn, bot_session_id_for_handle(conn, handle)):
            return True
        scope = _still_bound(conn, context, handle)
        return (_claim_removal(conn, scope, handle) if scope else None) or False


async def deliver_bot_input(manager, row: dict, *, has_attachments: bool = False):
    """Only the durable reservation supplies facts to the permanent Session."""
    request = manager._request_from_delivery(row, has_attachments=has_attachments)
    execution = await asyncio.to_thread(manager._delivery_context, row["session_id"])
    return await manager.deliver(request, context=execution)


def reserve_bot_input(
    context: MessageContext, handle: str, text: str, sender_name: str, files: list[_PreparedFile] | Exception,
    *, channel_name: str | None = None,
) -> dict[str, Any] | RemovedBotNotice | None:
    """Only a delivery dict takes ownership of the input and its media."""
    delivery_id = message_deliveries.new_delivery_id()
    with get_cached_sqlite_engine().begin() as conn:
        reserve_write_lock(conn)
        session_id = bot_session_id_for_handle(conn, handle)
        scope_id = _still_bound(conn, context, handle)
        if not scope_id:
            logger.info("Skipping unavailable Bot or changed IM binding for %s", session_id)
            return None
        if not visible_bot_session_agent_id(conn, session_id):
            notice = _claim_removal(conn, scope_id, handle)
            if notice is None:
                logger.info("Skipping unavailable Bot or changed IM binding for %s", session_id)
            return notice
        refs = register_im_files(conn, session_id, None, files)
        row = admit_bot_im_input(conn, context, session_id=session_id, sender_name=sender_name,
                                 channel_name=channel_name, text=text, attachments=refs, delivery_id=delivery_id).delivery
        if row["id"] != delivery_id:
            conn.rollback()  # A duplicate doesn't own its new downloads or their media rows.
            return None
        return row
