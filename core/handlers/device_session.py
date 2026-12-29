"""Managed hardware input joins ordinary Sessions; audio never owns their work."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
import time
from uuid import uuid4

from sqlalchemy import select

from core import surface_v1 as wire
from core.bots import bot_from_agent, bot_session_id, voice_target_refusal
from core.handlers.device_chat import identifier
from core.handlers.surface_text import sentences, spoken_text, transcript
from core.runtime_work import land_step
from storage import surface_text, voice_hardware_setting
from storage.agent_session_rows import visible_bot_session_agent_id
from storage.db import get_cached_sqlite_engine
from storage.models import agents
from vibe.i18n import t

POLICY = "device_voice_session_v1"
MAX_PENDING = 128
REPLY_MARGIN_SECONDS = .2


@dataclass(frozen=True)
class Binding:
    launch: object
    binding_id: str
    generation: int
    bot: str
    bot_agent_id: str
    kind: str = "voice_hardware"
    display_name: str = "CoreS3"

    @property
    def surface_id(self):
        # Separate from bearer Surface identifiers, stable across managed launches.
        return "hardware:" + self.binding_id


@dataclass
class Pending:
    request_id: str
    delivery_id: str
    settled_outputs: set[tuple[str, str]] = field(default_factory=set)
    unavailable_outputs: set[tuple[str, str]] = field(default_factory=set)


@dataclass
class Envelope:
    request_id: str
    source_request_id: str | None
    outputs: tuple[tuple[str, str], ...]
    parts: tuple[str, ...]
    has_notice: bool = False
    phase: str = "prepared"

    @property
    def segments(self):
        return [f"s{i + 1}" for i in range(len(self.parts))]


@dataclass
class Conversation:
    id: str
    binding: Binding
    requests: set[str] = field(default_factory=set)
    envelope: Envelope | None = None
    closed: bool = False
    unheard_request: str | None = None
    retry_cued: bool = False
    display_name: str | None = None


class DeviceSessions:
    def __init__(self, controller, listeners, wakes):
        self.controller, self.listeners, self.wakes = controller, listeners, wakes
        self.conversations: dict[str, Conversation] = {}
        self.pending: dict[Binding, dict[str, Pending]] = {}

    def _agent(self, conn, bot):
        from core.vibe_agents import VibeAgentStore

        aid = visible_bot_session_agent_id(conn, bot_session_id(bot))
        row = conn.execute(select(agents).where(agents.c.id == aid)).mappings().one_or_none() if aid else None
        agent = VibeAgentStore._from_row(row) if row else None
        if agent is None or voice_target_refusal(agent) is not None or bot_from_agent(agent) is None:
            raise ValueError("device_session_unavailable")
        return aid

    @contextmanager
    def _bound(self, peer, binding=None, *, binding_id=None, generation=None, write=False, deadline=None):
        """Lock order: plugin binding lock, then SQLite. Management never waits on IPC.

        The launcher verifier performs no inverse management-lock acquisition.
        Both binding comparison and durable reservation share this critical section.
        """
        from avibe_device.v2 import Store

        launch = self.listeners.verify_peer(peer)
        if binding is not None:
            if binding.launch != launch:
                raise ValueError("device_session_unavailable")
            binding_id, generation = binding.binding_id, binding.generation
        store = Store(launch.root)
        # Pool checkout, engine initialization and PRAGMA setup happen before
        # holding the plugin's lock. Only a short writer attempt is made inside.
        with get_cached_sqlite_engine(synchronous_full=write).connect() as conn:
            old_timeout = None
            if write:
                old_timeout = conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
                conn.exec_driver_sql("PRAGMA busy_timeout = 10")
                conn.rollback()
            try:
                with store._locked(deadline=deadline):
                    if self.listeners.verify_peer(peer) != launch:
                        raise ValueError("device_session_unavailable")
                    row = store._read()
                    current = row["binding"]
                    if (not current or current.get("confirmed_at") is None
                            or current["binding_id"] != binding_id or row["generation"] != generation):
                        raise ValueError("device_session_unavailable")
                    with conn.begin():
                        conn.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")
                        if not voice_hardware_setting.enabled(conn):
                            raise ValueError("device_session_unavailable")
                        aid = self._agent(conn, current["bot"])
                        actual = Binding(launch, binding_id, generation, current["bot"], aid)
                        if binding is not None and actual != binding:
                            raise ValueError("device_session_unavailable")
                        yield conn, actual
            finally:
                if old_timeout is not None:
                    from sqlalchemy.exc import SQLAlchemyError

                    try:
                        conn.exec_driver_sql(f"PRAGMA busy_timeout = {int(old_timeout)}")
                        conn.rollback()
                    except SQLAlchemyError:
                        # A connection that cannot restore its settings must
                        # not enter the shared pool. Never undo a committed handoff.
                        conn.invalidate()

    async def open(self, peer, args):
        if (set(args) != {"action", "device_id", "binding_id", "generation"}
                or args["device_id"] != args["binding_id"] or type(args["generation"]) is not int):
            raise ValueError("invalid_device_request")
        def resolve():
            with self._bound(peer, binding_id=args["binding_id"], generation=args["generation"]) as (conn, binding):
                return binding, surface_text.registry.current_display_name(conn, binding)
        binding, name = await asyncio.to_thread(resolve)
        # One active audio conversation per hardware binding. Reconnect preserves
        # same-epoch pending work but never revives a retired connection's receipt.
        for key, old in list(self.conversations.items()):
            if old.binding.launch.model == binding.launch.model:
                old.closed = True
                self.conversations.pop(key)
        for old in list(self.pending):
            if old.launch.model == binding.launch.model and old != binding:
                self.pending.pop(old)
        conversation = Conversation(str(uuid4()), binding, display_name=name)
        self.conversations[conversation.id] = conversation
        self.pending.setdefault(binding, {})
        return {"conversation_id": conversation.id, "execution_policy": POLICY, "device_control": True}

    def _conversation(self, cid):
        conversation = self.conversations.get(identifier(cid))
        if conversation is None or conversation.closed:
            raise ValueError("device_session_unavailable")
        return conversation

    async def check(self, peer, conversation):
        def check():
            with self._bound(peer, conversation.binding):
                pass
        await asyncio.to_thread(check)
        if conversation.closed:
            raise ValueError("device_session_unavailable")

    async def close(self, peer, cid):
        conversation = self._conversation(cid)
        await self.check(peer, conversation)
        conversation.closed = True
        self.conversations.pop(cid, None)

    async def device_control(self, peer, cid, rid, text, output):
        """Own only this capture's confirmation; no partner work or durable history."""
        from avibe_device.sentence import is_complete_sentence

        conversation = self._conversation(cid)
        await self.check(peer, conversation)
        identifier(rid)
        if (any(not isinstance(value, str) or not value.strip() or len(value) > 120 for value in (text, output))
                or not is_complete_sentence(output) or len(list(sentences(output))) != 1):
            raise ValueError("invalid_device_request")
        if conversation.envelope is not None:
            raise ValueError("device_playback_pending")
        if rid in conversation.requests:
            raise ValueError("invalid_device_request")
        if len(conversation.requests) >= 128:
            raise ValueError("device_request_limit")
        conversation.requests.add(rid)
        conversation.envelope = Envelope(rid, None, (), (output,))
        return {"request_id": rid, "segment_id": "s1"}

    async def submit(self, peer, conversation, request_id, text, *, deadline=None):
        rid, text = transcript({"type": "input.text", "request_id": request_id, "text": text})
        pending = self.pending[conversation.binding]
        if rid not in conversation.requests and len(conversation.requests) >= 128:
            raise ValueError("device_request_limit")
        def reserve():
            from storage.db import _is_sqlite_busy

            until = time.monotonic() + min(2, max(0, deadline - time.time()) if deadline is not None else 2)
            while True:
                if time.monotonic() >= until:
                    raise ValueError("deadline_expired" if deadline is not None else "device_session_busy")
                try:
                    with self._bound(peer, conversation.binding, write=True, deadline=until) as (conn, binding):
                        if deadline is not None and time.time() >= deadline:
                            raise ValueError("deadline_expired")
                        reserved = surface_text.reserve_in(conn, binding, rid, text,
                            origin={"origin": "voice_hardware", "policy": "can_act",
                                    "launch_id": binding.launch.launch_id})
                        if deadline is not None and time.time() >= deadline:
                            raise ValueError("deadline_expired")
                    return reserved
                except Exception as error:
                    if not _is_sqlite_busy(error):
                        raise
                # No Store lock or SQLite connection survives this retry gap.
                time.sleep(min(.02, max(0, until - time.monotonic())))
        step, cancelled = await land_step(asyncio.to_thread(reserve))
        state, created = step.result()
        # Handoff is synchronous after the atomic reservation, including when
        # disconnect arrived during that reservation. It owns no audio waiter.
        if created:
            pending[rid] = Pending(rid, state["original_delivery_id"])
            protected = {item.envelope.source_request_id for item in self.conversations.values()
                         if item.binding == conversation.binding and item.envelope is not None}
            while len(pending) > MAX_PENDING:
                oldest = next((key for key in pending if key not in protected), None)
                if oldest is None:
                    break
                # This is only a bounded replay window. Durable requests and
                # Web output survive; an exact retry cannot reinsert this key.
                pending.pop(oldest)
        if state["dispatch_pending"]:
            if not self.wakes.submit(bot_session_id(conversation.binding.bot), state["delivery_id"]):
                raise ValueError("device_session_busy")
        conversation.requests.add(rid)
        if cancelled:
            raise asyncio.CancelledError
        return state, rid in pending

    async def read(self, peer, conversation, rid):
        def read():
            with self._bound(peer, conversation.binding) as (conn, binding):
                status = surface_text._status(conn, binding, rid)
                page = surface_text._output_page(conn, binding, status, 0)
                name = surface_text.registry.current_display_name(conn, binding)
                return status, page, name
        result = await asyncio.to_thread(read)
        if conversation.closed:
            raise ValueError("device_session_unavailable")
        return result

    def _copy(self, key, **values):
        return t("device." + key, getattr(self.controller.config, "language", "en"), **values)

    def _reply(self, conversation, rid, state, page, name):
        """One lifecycle decision for immediate speech, notices and recovery.

        Output pages already enforce recipient attribution. A committed row does
        not make an unfinished or failed Turn successful, including later input
        steered into that Turn.
        """
        if state.get("state") == "retired":
            return None, "sessionNotFinished"
        if state["completed"]:
            if state.get("outcome") == "canceled":
                return None, "sessionCancelled"
            if state.get("outcome") != "completed":
                return None, "sessionNotFinished"
            projection = self._project(conversation, rid, page, name)
            if projection:
                return projection, None
            return None, ("sessionResultInWeb" if any(row["text"].strip() for row in page["outputs"])
                          else "sessionNoSpokenResult")
        if state.get("turn_id") and state.get("stream_request_id") != rid:
            return None, "sessionSteer"
        return None, "sessionTransition"

    def _project(self, conversation, rid, page, name):
        import hashlib
        from avibe_device.sentence import is_complete_sentence

        pending = self.pending[conversation.binding].get(rid)
        if pending is None or not page["outputs_complete"]:
            return None
        parts, outputs = [], []
        for output in page["outputs"]:
            prose = spoken_text(output["text"], name, conversation.binding.bot)
            # Presentation names may change while an envelope is playing.
            # A receipt identifies the committed content, not that rendering.
            revision = hashlib.sha256(output["text"].encode("utf-8")).hexdigest()
            key = output["output_id"], revision
            if key in pending.settled_outputs or key in pending.unavailable_outputs or not prose:
                continue
            chunks = [part for _, _, part in sentences(prose)]
            if (not chunks or any(len(part) > 120 or not is_complete_sentence(part) for part in chunks)
                    or len(parts) + len(chunks) > 2
                    or sum(map(len, parts + chunks)) > 120):
                # Do not truncate a result that might put its number, negation or
                # outcome outside the spoken prefix. Full text remains in Web.
                return None
            parts.extend(chunks)
            outputs.append(key)
        return (tuple(parts), tuple(outputs)) if parts else None

    async def answer(self, peer, cid, rid, text, emit, *, deadline=None):
        conversation = self._conversation(cid)
        await self.check(peer, conversation)
        identifier(rid)
        if conversation.envelope is not None:
            raise ValueError("device_playback_pending")
        if not isinstance(text, str):
            raise ValueError("invalid_device_request")
        recovery_command = " ".join(text.split()).rstrip("。！？.!?").strip().casefold()
        explicit_recovery = recovery_command in {"read the previous result", "读一下之前的结果"}
        if not text.strip() or explicit_recovery:
            remaining = None if deadline is None else max(0, deadline + 4 - time.time() - REPLY_MARGIN_SECONDS)
            async with asyncio.timeout(remaining):
                return await self.recover(peer, conversation, rid, emit, explicit=explicit_recovery)
        state, eligible = await self.submit(peer, conversation, rid, text, deadline=deadline)
        started = time.monotonic()
        until = started + 4
        if deadline is not None:
            until = min(until, started + max(0, deadline + 4 - time.time() - REPLY_MARGIN_SECONDS))
        selection = None
        name = conversation.display_name or conversation.binding.bot
        parts = (self._copy("sessionTransition", name=name),)
        while eligible:
            if time.monotonic() >= until:
                break
            try:
                async with asyncio.timeout_at(until):
                    state, page, current_name = await self.read(peer, conversation, rid)
            except TimeoutError:
                break
            name = current_name or name
            conversation.display_name = name
            selection, key = self._reply(conversation, rid, state, page, name)
            parts = selection[0] if selection else (self._copy(key, name=name),)
            if selection or state["completed"] or key == "sessionSteer":
                break
            await asyncio.sleep(min(.05, max(0, until - time.monotonic())))
        else:
            # A duplicate originating in an older launch cannot regain speech.
            return {"request_id": rid, "outcome": "silent"}
        notice = self._copy("sessionEarlierReady")
        has_notice = False
        remaining = until - time.monotonic()
        if (sum(1 for part in parts for _ in sentences(part)) < 2
                and sum(map(len, parts)) + len(notice) <= 120 and remaining > 0):
            try:
                # Optional old-result lookup cannot consume a fresh reply's
                # processing budget. Omit the notice on a slow read.
                async with asyncio.timeout(min(.1, remaining)):
                    for original in tuple(self.pending[conversation.binding]):
                        if original == rid:
                            continue
                        older_state, older_page, older_name = await self.read(peer, conversation, original)
                        if self._reply(conversation, original, older_state, older_page, older_name)[0]:
                            # This receipt names only the new answer.
                            parts = (*parts, notice)
                            has_notice = True
                            break
            except TimeoutError:
                pass
        envelope = Envelope(rid, rid if selection else None, selection[1] if selection else (), tuple(parts),
                            has_notice=has_notice)
        conversation.envelope = envelope
        for segment, part in zip(envelope.segments, envelope.parts):
            await self.check(peer, conversation)
            await emit({"event": "sentence", "at_ns": time.monotonic_ns(), "segment_id": segment, "text": part})
        return {"request_id": rid}

    async def recover(self, peer, conversation, rid, emit, *, explicit=False):
        outcome = None
        for original in tuple(self.pending[conversation.binding]):
            state, page, name = await self.read(peer, conversation, original)
            projection, _ = self._reply(conversation, original, state, page, name)
            if projection:
                parts, outputs = projection
                envelope = Envelope(rid, original, outputs, parts)
                break
        else:
            if explicit:
                envelope = Envelope(rid, None, (), (self._copy("sessionNoPending"),))
            elif conversation.unheard_request != rid or conversation.retry_cued:
                return {"request_id": rid, "outcome": "silent"}
            else:
                conversation.retry_cued = True
                envelope = Envelope(rid, None, (), (self._copy("sessionNotHeard"),))
                outcome = "not_heard"
        conversation.envelope = envelope
        for segment, part in zip(envelope.segments, envelope.parts):
            await self.check(peer, conversation)
            await emit({"event": "sentence", "at_ns": time.monotonic_ns(), "segment_id": segment, "text": part})
        return {"request_id": rid, **({"outcome": outcome} if outcome else {})}

    async def _envelope(self, peer, cid, rid, segments):
        conversation = self._conversation(cid)
        await self.check(peer, conversation)
        envelope = conversation.envelope
        if (envelope is None or envelope.request_id != rid or segments != envelope.segments):
            raise ValueError("device_playback_mismatch")
        return conversation, envelope

    async def playback_unavailable(self, peer, cid, rid, segments, reason):
        conversation, envelope = await self._envelope(peer, cid, rid, segments)
        if envelope.phase != "prepared" or reason not in {"audio_too_long", "invalid_speech"}:
            raise ValueError("device_playback_mismatch")
        # A combined package can exceed the audio budget while the answer alone
        # fits. Ordinary recovery preserves that answer and never adds a notice.
        if envelope.source_request_id and not envelope.has_notice:
            pending = self.pending[conversation.binding].get(envelope.source_request_id)
            if pending:
                pending.unavailable_outputs.update(envelope.outputs)
        conversation.envelope = None

    async def playback(self, peer, cid, rid, segments, *, phase="drained"):
        conversation, envelope = await self._envelope(peer, cid, rid, segments)
        if phase == "started" and envelope.phase == "prepared":
            # This freezes eligibility before wire playback, never a heard receipt.
            envelope.phase = "started"
            return
        if phase != "drained" or envelope.phase != "started":
            raise ValueError("device_playback_mismatch")
        if envelope.source_request_id:
            pending = self.pending[conversation.binding].get(envelope.source_request_id)
            if pending:
                pending.settled_outputs.update(envelope.outputs)
        conversation.envelope = None
        if envelope.source_request_id:
            state, page, name = await self.read(peer, conversation, envelope.source_request_id)
            pending = self.pending[conversation.binding].get(envelope.source_request_id)
            if (state["completed"] and pending and not pending.unavailable_outputs
                    and self._reply(conversation, envelope.source_request_id, state, page, name)[0] is None):
                self.pending[conversation.binding].pop(envelope.source_request_id, None)
