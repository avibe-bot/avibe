"""Shared process ownership, activation, caller identity and prompt attachments for ACP adapters."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import os
import logging
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote

from config import paths
from config.atomic_io import write_atomic
from core.agent_output import Narration, ToolActivity, emit_output
from .events import AcpUsageUpdate, AcpMessageChunkUpdate, AcpToolCallUpdate, AcpThoughtChunkUpdate
from .activity import _format_tool_activity
from core.agent_input import AgentInputMetadata
from core.caller_context import caller_env_for_platform_payload
from core.live_database_files import require_non_database_file
from core.message_context import resolve_context_platform
from core.runtime_activation import RuntimeActivationIdentity
from core.runtime_ownership import RuntimeResourceTarget, RuntimeSessionBinding, wake_runtime_ownership
from modules.agents.base import AGENT_RUNTIME_TURN_KEY, AgentRequest, BaseAgent, message_with_files

logger = logging.getLogger(__name__)


_IMAGE_MIME_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/svg+xml": ".svg",
}


def _image_extension(raw: bytes, mime_type: str) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    normalized_mime = mime_type.split(";", 1)[0].strip().lower()
    return _IMAGE_MIME_EXTENSIONS.get(normalized_mime, ".png")


def _write_reply_image_bytes(runtime_key: str, encoded_data: str, mime_type: str, namespace: str) -> Path | None:
    payload = encoded_data.strip()
    if payload.startswith("data:") and "," in payload:
        header, payload = payload.split(",", 1)
        if not mime_type and ";" in header:
            mime_type = header[5:].split(";", 1)[0].strip().lower()
    try:
        raw = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        logger.warning("Ignoring invalid base64 image in ACP agent_message_chunk")
        return None
    if not raw:
        return None

    ext = _image_extension(raw, mime_type)
    slug = hashlib.sha256(runtime_key.encode("utf-8")).hexdigest()[:24]
    target_dir = paths.get_attachments_dir() / namespace / slug
    destination = target_dir / f"image-{hashlib.sha256(raw).hexdigest()[:24]}{ext}"
    if destination.is_file():
        return destination.resolve()

    try:
        target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_atomic(destination, raw)
    except OSError as exc:
        logger.warning("Failed to persist ACP reply image: %s", exc)
        return None
    return destination.resolve()


class AcpRuntimeBase(BaseAgent):
    """A runtime key has one process; backend-specific opening and retirement stay with the adapter."""

    def _session_lock(self, runtime_key: str) -> asyncio.Lock:
        lock = self._session_locks.get(runtime_key)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[runtime_key] = lock
        return lock

    def _activation_registry(self):
        return getattr(self.controller, "runtime_activation", None)

    def _attach_activation(self, runtime_key: str) -> RuntimeActivationIdentity | None:
        registry = self._activation_registry()
        if registry is None:
            return None
        return registry.attach(self.name, runtime_key)

    def _retire_activation(self, session: Any) -> None:
        registry = self._activation_registry()
        if registry is None or session.activation is None:
            return
        registry.retire_if_current(session.activation, lambda: True)

    def _caller_env(self, request: AgentRequest) -> dict[str, str]:
        fallback_platform = resolve_context_platform(
            request.context,
            fallback_platform=getattr(self.controller, "primary_platform", None),
        )
        return caller_env_for_platform_payload(
            request.context.platform_specific,
            message=request.context,
            fallback_platform=fallback_platform,
            session_stable_only=True,
        )

    def _resolve_stored_native_session_id(
        self,
        request: AgentRequest,
        *,
        previous_native_session_id: str | None = None,
    ) -> str | None:
        use_backend_anchor = self._uses_namespaced_backend_session(
            request.context,
            subagent_name=request.subagent_name,
        )
        if not use_backend_anchor:
            reserved = self._reserved_native_session_id(request.context, backend=self.name)
            if reserved:
                return reserved

        if previous_native_session_id:
            return previous_native_session_id

        payload = request.context.platform_specific or {}
        if not use_backend_anchor and isinstance(payload.get("agent_session_target"), Mapping):
            # An explicit Workbench target with an empty native_session_id means a
            # fresh session, backend switch, or pending fork — never fall back to
            # an older session-key mapping.
            return None

        session_id_getter = getattr(self.sessions, "get_agent_session_id", None)
        if callable(session_id_getter):
            stored = session_id_getter(request.session_key, request.base_session_id, self.name)
            if isinstance(stored, str) and stored.strip():
                return stored.strip()

        mapping_getter = getattr(self.sessions, "get_agent_session_mapping", None)
        if callable(mapping_getter):
            stored = mapping_getter(request.session_key, self.name, request.base_session_id)
            if isinstance(stored, str) and stored.strip():
                return stored.strip()
        return None

    def _build_prompt_blocks_sync(
        self,
        request: AgentRequest,
        input_metadata: AgentInputMetadata | None,
        *,
        supports_images: bool,
        supports_audio: bool = False,
        supports_media_resources: bool = False,
    ) -> list[dict[str, Any]]:
        media_blocks: list[dict[str, Any]] = []
        text_files = []
        # agy rejects oversized media at session/prompt. Keep larger files as references.
        remaining = 20 * 1024 * 1024

        for attachment in request.files or ():
            mime = (attachment.mimetype or "").partition(";")[0].strip().lower()
            if supports_images and mime.startswith("image/"):
                kind = "image"
            elif supports_audio and mime.startswith("audio/"):
                kind = "audio"
            elif supports_media_resources and (mime.startswith("video/") or mime == "application/pdf"):
                kind = "resource"
            else:
                text_files.append(attachment)
                continue

            raw = attachment.content
            if attachment.local_path:
                try:
                    require_non_database_file(attachment.local_path)
                except OSError:
                    continue  # Never forward a refused path as a textual reference either.
                if not raw:
                    try:
                        with Path(attachment.local_path).open("rb") as stream:
                            raw = stream.read() if kind == "image" else stream.read(remaining + 1)
                    except OSError:
                        raw = None
            if not raw or (kind != "image" and len(raw) > remaining):
                text_files.append(attachment)
                continue
            if kind != "image":
                remaining -= len(raw)
            data = base64.b64encode(raw).decode("ascii")
            if kind == "resource":
                name = quote(Path(attachment.name).name, safe="")
                uri = f"attachment:///{len(media_blocks)}/{name}"
                media_blocks.append({"type": kind, "resource": {"uri": uri, "mimeType": mime, "blob": data}})
            else:
                media_blocks.append({"type": kind, "data": data, "mimeType": mime})

        prompt_text = message_with_files(request.message, text_files or None)
        prompt_text = self.render_input(prompt_text, input_metadata)
        blocks: list[dict[str, Any]] = []
        if prompt_text or not media_blocks:
            blocks.append({"type": "text", "text": prompt_text})
        blocks.extend(media_blocks)
        return blocks

    def runtime_turn_keys(self) -> set[str]:
        return set(self._sessions.keys())

    def runtime_turn_keys_for_session_key(self, session_key: str) -> set[str]:
        agent_map = self.sessions.list_agent_sessions(session_key, self.name)
        session_bases = set(agent_map.keys()) if isinstance(agent_map, Mapping) else set()
        keys: set[str] = set()
        for runtime_key, session in self._sessions.items():
            if session.session_key == session_key or session.base_session_id in session_bases:
                keys.add(runtime_key)
        return keys

    def runtime_activation_identity_for_request(
        self,
        request: Any,
    ) -> RuntimeActivationIdentity | None:
        context = getattr(request, "context", None)
        payload = getattr(context, "platform_specific", None) or {}
        backend_key = str(payload.get("backend_composite_session_id") or "").strip()
        runtime_key = backend_key or str(getattr(request, "composite_session_id", "") or "").strip()
        if runtime_key:
            session = self._sessions.get(runtime_key)
            return session.activation if session is not None else None

        session_key = str(getattr(request, "session_key", "") or "").strip()
        identities = tuple(
            dict.fromkeys(
                session.activation
                for session in self._sessions.values()
                if session_key and session.session_key == session_key and session.activation is not None
            )
        )
        if len(identities) > 1:
            raise ValueError("ambiguous ACP Session route maps to live runtimes")
        return identities[0] if identities else None

    def runtime_activation_identity_for_session_binding(
        self,
        *,
        session_anchor: str,
        workdir: str | None,
    ) -> RuntimeActivationIdentity | None:
        normalized_anchor = str(session_anchor or "").strip()
        normalized_workdir = str(workdir or "").strip()
        if not normalized_anchor:
            return None
        anchor_sessions = [
            session for session in self._sessions.values() if session.base_session_id == normalized_anchor
        ]
        if not anchor_sessions:
            return None
        exact_sessions = [session for session in anchor_sessions if session.workdir == normalized_workdir]
        if len(exact_sessions) != 1:
            raise ValueError("ACP Session binding is ambiguous or changed workdir")
        identity = exact_sessions[0].activation
        if identity is None:
            raise ValueError("ACP runtime generation is not attached")
        return identity

    def _ownership_known_keys(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        sessions = tuple(self._sessions.values())
        activity_keys = tuple(sorted({s.runtime_key for s in sessions if s.runtime_key}))
        route_keys = tuple(sorted({s.session_key for s in sessions if s.session_key}))
        return activity_keys, route_keys

    def _ownership_target(
        self,
        session: Any,
        *,
        known_activity_keys: tuple[str, ...],
        known_route_keys: tuple[str, ...],
    ) -> RuntimeResourceTarget | None:
        if (
            not session.base_session_id
            or not session.agent_session_id
            or not session.workdir
            or not session.session_key
            or not session.runtime_key
        ):
            logger.error(
                "ACP runtime ownership mapping is incomplete for resource=%s",
                session.runtime_key,
            )
            return None
        return RuntimeResourceTarget(
            backend=self.name,
            resource_key=session.runtime_key,
            bindings=(
                RuntimeSessionBinding(
                    session_id=session.agent_session_id,
                    session_anchor=session.base_session_id,
                    workdir=session.workdir,
                    activity_runtime_keys=(session.runtime_key,),
                    fallback_route_keys=(session.session_key,),
                ),
            ),
            known_activity_runtime_keys=known_activity_keys,
            known_fallback_route_keys=known_route_keys,
        )

    def _ownership_targets(
        self,
        sessions: Sequence[Any] | None = None,
    ) -> dict[str, RuntimeResourceTarget]:
        selected = tuple(sessions) if sessions is not None else tuple(self._sessions.values())
        known_activity_keys, known_route_keys = self._ownership_known_keys()
        targets: dict[str, RuntimeResourceTarget] = {}
        for session in selected:
            target = self._ownership_target(
                session,
                known_activity_keys=known_activity_keys,
                known_route_keys=known_route_keys,
            )
            if target is not None:
                targets[session.runtime_key] = target
        return targets

    def runtime_ownership_snapshots(self) -> tuple[Any, ...] | None:
        sessions = tuple(self._sessions.values())
        if not sessions:
            return ()
        targets_by_key = self._ownership_targets(sessions)
        if len(targets_by_key) != len(sessions):
            return None
        provider = getattr(self.controller, "runtime_ownership", None)
        snapshot_many = getattr(provider, "snapshot_many", None)
        if not callable(snapshot_many):
            logger.error("ACP runtime ownership batch provider unavailable")
            return None
        results = tuple(snapshot_many(tuple(targets_by_key.values())))
        if len(results) != len(targets_by_key):
            logger.error("ACP runtime ownership batch returned incomplete results")
            return None
        for result in results:
            wake_runtime_ownership(self.controller, result)
        return results

    def runtime_has_active_turns(self) -> bool:
        return any(
            session.active_turn is not None and not session.active_turn.settled for session in self._sessions.values()
        )

    def backend_alive(self, context: Any) -> Optional[bool]:
        payload = getattr(context, "platform_specific", None) or {}
        runtime_key = str(payload.get(AGENT_RUNTIME_TURN_KEY) or "").strip()
        if not runtime_key:
            return None
        session = self._sessions.get(runtime_key)
        if session is None:
            return None
        return not session.retired and session.client.is_alive

    def capture_backend_liveness(self, context: Any) -> Callable[[], Optional[bool]]:
        payload = getattr(context, "platform_specific", None) or {}
        runtime_key = str(payload.get(AGENT_RUNTIME_TURN_KEY) or "").strip()
        session = self._sessions.get(runtime_key) if runtime_key else None
        if session is None:
            return lambda: None
        return lambda: not session.retired and session.client.is_alive

    def capture_backend_exit_failure(
        self,
        context: Any,
    ) -> Callable[[], tuple[str, str] | None] | None:
        payload = getattr(context, "platform_specific", None) or {}
        runtime_key = str(payload.get(AGENT_RUNTIME_TURN_KEY) or "").strip()
        session = self._sessions.get(runtime_key) if runtime_key else None
        if session is None:
            return None
        return lambda: session.exit_failure

    def record_runtime_turn_start(
        self,
        *,
        runtime_key: str,
        request: AgentRequest | None,
    ) -> None:
        del request
        session = self._sessions.get(runtime_key)
        if session is None:
            return
        now = time.monotonic()
        session.turn_started_at = now
        session.last_activity = now

    async def release_native_runtime(self, request: AgentRequest) -> None:
        runtime_key = self.runtime_turn_key(request)
        targets = [
            key
            for key, session in list(self._sessions.items())
            if key == runtime_key or session.base_session_id == request.base_session_id
        ]
        for key in targets:
            async with self._session_lock(key):
                session = self._sessions.get(key)
                if session is not None:
                    await self._close_session(session, intentional=True, retire_activation=True)

    async def prepare_resume_binding(
        self,
        *,
        base_session_id: str,
        session_key: str,
        working_path: str,
    ) -> None:
        del session_key
        keys = [
            key
            for key, session in list(self._sessions.items())
            if session.base_session_id == base_session_id and session.workdir == working_path
        ]
        for key in keys:
            async with self._session_lock(key):
                session = self._sessions.get(key)
                if session is not None:
                    await self._close_session(session, intentional=True, retire_activation=True)

    async def evict_idle_transports(self, idle_timeout: float) -> int:
        """Evict idle or renewed-epoch runtimes only when durable ownership permits."""
        candidates = [
            session
            for session in list(self._sessions.values())
            if self._idle_eviction_after(session, idle_timeout) is not None
        ]
        if not candidates:
            return 0

        provider = getattr(self.controller, "runtime_ownership", None)
        snapshot_many = getattr(provider, "snapshot_many", None)
        snapshot_one = getattr(provider, "snapshot", None)
        if not callable(snapshot_many) or not callable(snapshot_one):
            logger.error("ACP runtime ownership provider unavailable; skipping idle eviction")
            return 0

        targets_by_key = self._ownership_targets(candidates)
        if not targets_by_key:
            return 0

        results = tuple(await asyncio.to_thread(snapshot_many, tuple(targets_by_key.values())))
        ownership_by_key = {result.resource_key: result for result in results}
        if len(ownership_by_key) != len(targets_by_key):
            logger.error("ACP runtime ownership batch returned incomplete results")
            return 0
        for result in results:
            wake_runtime_ownership(self.controller, result)

        now = time.monotonic()
        expired_keys: list[str] = []
        for session in candidates:
            if session.active_turn is not None and not session.active_turn.settled:
                continue
            ownership = ownership_by_key.get(session.runtime_key)
            if ownership is None or ownership.blocks_reclamation:
                continue
            evict_after = self._idle_eviction_after(session, idle_timeout)
            if evict_after is not None and (now - session.last_activity) >= evict_after:
                expired_keys.append(session.runtime_key)

        evicted = 0
        registry = self._activation_registry()
        for key in expired_keys:
            async with self._session_lock(key):
                session = self._sessions.get(key)
                if session is None or (session.active_turn is not None and not session.active_turn.settled):
                    continue
                target = self._ownership_targets((session,)).get(key)
                if target is None:
                    continue

                reservation = None
                if registry is not None and session.activation is not None:
                    reservation = registry.reserve_retirement(session.activation)
                    if reservation is None:
                        continue

                retired = False
                try:
                    ownership = await asyncio.to_thread(snapshot_one, target)
                    wake_runtime_ownership(self.controller, ownership)
                    evict_after = self._idle_eviction_after(session, idle_timeout)
                    allowed = bool(
                        self._sessions.get(key) is session
                        and (session.active_turn is None or session.active_turn.settled)
                        and not ownership.blocks_reclamation
                        and evict_after is not None
                        and (time.monotonic() - session.last_activity) >= evict_after
                    )
                    if reservation is None:
                        retired = allowed
                    else:
                        retired = bool(registry.finish_retirement(reservation, retire=allowed) and allowed)
                        reservation = None
                finally:
                    if reservation is not None:
                        registry.finish_retirement(reservation, retire=False)

                if not retired:
                    continue
                await self._close_session(session, intentional=True, retire_activation=False)
                evicted += 1
        return evicted

    async def _emit_turn_update(self, session: Any, turn: Any, update: Any) -> None:
        if isinstance(update, AcpUsageUpdate):
            if update.used is not None and update.used > 0:
                note_tokens = getattr(self.controller, "note_session_tokens", None)
                if callable(note_tokens):
                    note_tokens(turn.request.context, total=update.used)
            return

        if isinstance(update, AcpThoughtChunkUpdate):
            if update.text:
                turn.thought_chunks.append(update.text)
                await emit_output(
                    self.controller,
                    turn.request.context,
                    Narration(text=update.text, process_only=True),
                )
            return

        if isinstance(update, AcpToolCallUpdate):
            if turn.reply_chunks:
                pre_tool_text = "".join(turn.reply_chunks).strip()
                if pre_tool_text:
                    turn.reply_chunks.clear()
                    await emit_output(
                        self.controller,
                        turn.request.context,
                        Narration(text=pre_tool_text),
                    )
            state = turn.tool_calls.setdefault(update.tool_call_id, {})
            if update.title is not None:
                state["title"] = update.title
            if update.tool_kind is not None:
                state["tool_kind"] = update.tool_kind
            if update.status is not None:
                state["status"] = update.status
            if update.raw_input is not None:
                state["raw_input"] = update.raw_input
            if update.raw_output is not None:
                state["raw_output"] = update.raw_output
            if update.locations:
                state["locations"] = update.locations
            if update.content:
                state["content"] = update.content
            if update.diffs:
                state["diffs"] = update.diffs
            if state.get("status") not in {"completed", "failed"} or state.get("emitted"):
                return
            state["emitted"] = True
            state["cwd"] = session.workdir
            text, status_label = await asyncio.to_thread(_format_tool_activity, update, dict(state))
            await emit_output(
                self.controller,
                turn.request.context,
                ToolActivity(text=text, status_label=status_label),
            )
            return

        if isinstance(update, AcpMessageChunkUpdate):
            if update.text:
                turn.reply_chunks.append(update.text)
                return
            if update.content.get("type") == "image":
                image_markdown = await self._materialize_reply_image(turn, update.content)
                if image_markdown:
                    if turn.reply_chunks and not turn.reply_chunks[-1].endswith("\n"):
                        turn.reply_chunks.append("\n\n")
                    turn.reply_chunks.append(image_markdown)
            return

    async def _materialize_reply_image(
        self,
        turn: Any,
        content: Mapping[str, Any],
    ) -> str | None:
        raw_data = content.get("data")
        if isinstance(raw_data, str) and raw_data.strip():
            mime_type = str(content.get("mimeType") or content.get("mime_type") or "").strip().lower()
            path = await asyncio.to_thread(
                _write_reply_image_bytes, turn.runtime_key, raw_data, mime_type, self.attachment_namespace
            )
            if path is not None:
                return f"![image]({path.as_uri()})"
            return None

        raw_uri = content.get("uri")
        if isinstance(raw_uri, str) and raw_uri.strip():
            uri = raw_uri.strip()
            if uri.startswith(("file://", "http://", "https://")):
                return f"![image]({uri})"
            if os.path.isabs(uri):
                return f"![image]({Path(uri).as_uri()})"
        return None
