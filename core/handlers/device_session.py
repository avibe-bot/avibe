"""Managed hardware input joins ordinary Sessions; audio never owns their work."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
import threading
import time
from uuid import uuid4

from sqlalchemy import select

from core import surface_v1 as wire
from core.bots import bot_from_agent, bot_session_id, voice_target_refusal
from core.handlers.device_chat import identifier
from core.handlers.device_voice_fallback import direct_reply, normalized_utterance
from core.handlers.surface_text import sentences, spoken_text, transcript
from core.runtime_work import land_step
from storage import device_pending, surface_text, voice_hardware_setting
from storage.agent_session_rows import visible_bot_session_agent_id
from storage.db import get_cached_sqlite_engine
from storage.models import agents
from vibe.i18n import t

POLICY = "device_voice_session_v1"
REPLY_MARGIN_SECONDS = .2
WRITE_RETRY_SECONDS = 2


class _WriterBusy(Exception):
    """BEGIN IMMEDIATE failed before any mutation in this attempt."""


def _retry_writer(operation, deadline):
    budget = WRITE_RETRY_SECONDS if deadline is None else min(WRITE_RETRY_SECONDS, max(0, deadline - time.time()))
    until = time.monotonic() + budget
    while True:
        if time.monotonic() >= until:
            raise ValueError("deadline_expired" if deadline is not None and time.time() >= deadline else "device_session_busy")
        try:
            return operation(until)
        except _WriterBusy:
            # BEGIN failed and the connection and Store flock have been released.
            time.sleep(min(.02, max(0, until - time.monotonic())))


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
class Envelope:
    request_id: str
    source_request_id: str | None
    outputs: tuple[tuple[str, str], ...]
    parts: tuple[str, ...]
    phase: str = "prepared"
    result: device_pending.Result | None = None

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
    unavailable_outputs: set[tuple[str, str]] = field(default_factory=set)


class DeviceSessions:
    def __init__(self, controller, listeners, wakes):
        self.controller, self.listeners, self.wakes = controller, listeners, wakes
        self.conversations: dict[str, Conversation] = {}

    def _agent(self, conn, bot):
        from core.vibe_agents import VibeAgentStore

        aid = visible_bot_session_agent_id(conn, bot_session_id(bot))
        row = conn.execute(select(agents).where(agents.c.id == aid)).mappings().one_or_none() if aid else None
        agent = VibeAgentStore._from_row(row) if row else None
        if agent is None or voice_target_refusal(agent) is not None or bot_from_agent(agent) is None:
            raise ValueError("device_session_unavailable")
        return aid

    @contextmanager
    def _bound(self, peer, binding=None, *, binding_id=None, generation=None, write=False, deadline=None, conversation=None, after_read=None, cancelled=None):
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
        with get_cached_sqlite_engine(synchronous_full=write, read_only=not write).connect() as conn:
            old_timeout = None
            if write:
                old_timeout = conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
                conn.exec_driver_sql("PRAGMA busy_timeout = 10")
                conn.rollback()
            try:
                with store._locked(deadline=deadline, cancelled=cancelled):
                    if conversation is not None and conversation.closed:
                        raise ValueError("device_session_unavailable")
                    if self.listeners.verify_peer(peer) != launch:
                        raise ValueError("device_session_unavailable")
                    row = store._read()
                    current = row["binding"]
                    if (not current or current.get("confirmed_at") is None
                            or current["binding_id"] != binding_id or row["generation"] != generation):
                        raise ValueError("device_session_unavailable")
                    with conn.begin():
                        try:
                            conn.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")
                        except Exception as error:
                            from storage.db import _is_sqlite_busy

                            if write and _is_sqlite_busy(error):
                                raise _WriterBusy from error
                            raise
                        if not voice_hardware_setting.enabled(conn):
                            raise ValueError("device_session_unavailable")
                        aid = self._agent(conn, current["bot"])
                        actual = Binding(launch, binding_id, generation, current["bot"], aid)
                        if binding is not None and actual != binding:
                            raise ValueError("device_session_unavailable")
                        yield conn, actual
                    if after_read is not None:
                        # The read transaction finished successfully; the Store
                        # flock still serializes publication with drain writers.
                        after_read()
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
        cancelled = threading.Event()
        publishing = threading.Lock()
        candidate = None
        published = False

        def publish():
            nonlocal published
            if cancelled.is_set():
                return
            if self.listeners.verify_peer(peer) != candidate.binding.launch:
                raise ValueError("device_session_unavailable")
            with publishing:
                if cancelled.is_set():
                    return
                for key, old in list(self.conversations.items()):
                    if old.binding.launch.model == candidate.binding.launch.model:
                        old.closed = True
                        self.conversations.pop(key)
                self.conversations[candidate.id] = candidate
                published = True

        def resolve():
            nonlocal candidate
            with self._bound(peer, binding_id=args["binding_id"], generation=args["generation"],
                             after_read=publish, cancelled=cancelled) as (conn, binding):
                candidate = Conversation(str(uuid4()), binding, display_name=self._display_name(conn, binding))
            return candidate

        def revoke():
            from avibe_device.v2 import Store

            with Store(candidate.binding.launch.root)._locked():
                if self.conversations.get(candidate.id) is candidate:
                    candidate.closed = True
                    self.conversations.pop(candidate.id)

        task = asyncio.create_task(asyncio.to_thread(resolve))
        try:
            conversation = await asyncio.shield(task)
        except BaseException:
            with publishing:
                cancelled.set()
                acquired = published
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            if acquired:
                # Only a published candidate needs a landed cleanup. A newer
                # owner is never touched, even if it wins the Store lock first.
                step, _ = await land_step(asyncio.to_thread(revoke))
                step.result()
            # A blocked read that never published can finish on its worker.
            # The cancellation fence prevents it from replacing the owner.
            raise
        return {"conversation_id": conversation.id, "execution_policy": POLICY, "device_control": True}

    def _conversation(self, cid):
        conversation = self.conversations.get(identifier(cid))
        if conversation is None or conversation.closed:
            raise ValueError("device_session_unavailable")
        return conversation

    async def check(self, peer, conversation):
        def check():
            with self._bound(peer, conversation.binding, conversation=conversation):
                pass
        await asyncio.to_thread(check)
        if conversation.closed:
            raise ValueError("device_session_unavailable")

    async def close(self, peer, cid):
        conversation = self._conversation(cid)
        def close():
            with self._bound(peer, conversation.binding, conversation=conversation):
                conversation.closed = True
                self.conversations.pop(cid, None)
        await asyncio.to_thread(close)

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
        if rid not in conversation.requests and len(conversation.requests) >= 128:
            raise ValueError("device_request_limit")
        def reserve(until):
            with self._bound(peer, conversation.binding, write=True, deadline=until, conversation=conversation) as (conn, binding):
                if deadline is not None and time.time() >= deadline:
                    raise ValueError("deadline_expired")
                from avibe_device.v2 import Store

                store = Store(binding.launch.root)
                protected = conversation.envelope.source_request_id if conversation.envelope else None
                state, created = device_pending.reserve(conn, store, binding, rid, text, protected=protected)
                eligible = created or device_pending.contains(conn, store, binding, rid)
                name = self._display_name(conn, binding)
                if deadline is not None and time.time() >= deadline:
                    raise ValueError("deadline_expired")
            return state, eligible, name
        step, cancelled = await land_step(asyncio.to_thread(_retry_writer, reserve, deadline))
        state, eligible, conversation.display_name = step.result()
        # Handoff is synchronous after the atomic reservation, including when
        # disconnect arrived during that reservation. It owns no audio waiter.
        if state["dispatch_pending"]:
            if not self.wakes.submit(bot_session_id(conversation.binding.bot), state["delivery_id"]):
                raise ValueError("device_session_busy")
        conversation.requests.add(rid)
        if cancelled:
            raise asyncio.CancelledError
        return state, eligible

    def _language(self):
        return getattr(self.controller.config, "language", "en")

    def _display_name(self, conn, binding):
        return surface_text.registry.current_display_name(conn, binding, language=self._language())

    def _copy(self, key, **values):
        return t("device." + key, self._language(), **values)

    @staticmethod
    def _project(outputs, name, bot, unavailable=frozenset()):
        import hashlib
        from avibe_device.sentence import is_complete_sentence

        parts, covered, skipped = [], [], []
        for output in outputs:
            prose = spoken_text(output["text"], name, bot)
            key = output["output_id"], hashlib.sha256(output["text"].encode("utf-8")).hexdigest()
            if not prose:
                skipped.append(key)
                continue
            if key in unavailable:
                return None
            chunks = [part for _, _, part in sentences(prose)]
            if (not chunks or any(len(part) > 120 or not is_complete_sentence(part) for part in chunks)
                    or len(parts) + len(chunks) > 2 or sum(map(len, parts + chunks)) > 120):
                return None
            parts.extend(chunks)
            covered.append(key)
        return device_pending.Projection(tuple(parts), tuple(covered), tuple(skipped)) if parts else None

    async def recovery_results(self, peer, conversation):
        def read():
            from avibe_device.v2 import Store

            with self._bound(peer, conversation.binding, conversation=conversation) as (conn, binding):
                name = self._display_name(conn, binding)
                return device_pending.awaiting_wake(conn, Store(binding.launch.root), binding,
                    lambda outputs: self._project(outputs, name, binding.bot, conversation.unavailable_outputs))
        results = await asyncio.to_thread(read)
        if conversation.closed:
            raise ValueError("device_session_unavailable")
        return results

    async def answer(self, peer, cid, rid, text, emit, *, deadline=None):
        conversation = self._conversation(cid)
        await self.check(peer, conversation)
        identifier(rid)
        if conversation.envelope is not None:
            raise ValueError("device_playback_pending")
        if not isinstance(text, str):
            raise ValueError("invalid_device_request")
        words = normalized_utterance(text)
        explicit_recovery = words in {"read the previous result", "读一下之前的结果"}
        if not text.strip() or explicit_recovery:
            remaining = None if deadline is None else max(0, deadline + 4 - time.time() - REPLY_MARGIN_SECONDS)
            async with asyncio.timeout(remaining):
                return await self.recover(peer, conversation, rid, emit, explicit=explicit_recovery)
        reply = direct_reply(words)
        if reply is None:
            state, eligible = await self.submit(peer, conversation, rid, text, deadline=deadline)
            if not eligible:
                # A retry without a current durable window cannot regain speech.
                # An eligible cross-launch retry may confirm ongoing handoff,
                # but never creates work or speaks a completed result here.
                return {"request_id": rid, "outcome": "silent"}
            if state["completed"] and state.get("outcome") == "completed":
                return {"request_id": rid, "outcome": "silent"}
            if state["state"] == "retired" or state["completed"]:
                reply = self._copy("sessionNotFinished")
            else:
                name = " ".join(conversation.display_name.split())
                reply = self._copy("sessionHandoff", name=name)
                if not name or len(reply) > 120 or len(list(sentences(reply))) != 1:
                    reply = self._copy("sessionHandoffGeneric")
        await self._speak(peer, conversation, Envelope(rid, None, (), (reply,)), emit)
        return {"request_id": rid}

    async def _speak(self, peer, conversation, envelope, emit):
        conversation.envelope = envelope
        for segment, part in zip(envelope.segments, envelope.parts):
            await self.check(peer, conversation)
            await emit({"event": "sentence", "at_ns": time.monotonic_ns(), "segment_id": segment, "text": part})

    async def recover(self, peer, conversation, rid, emit, *, explicit=False):
        outcome = None
        for result in await self.recovery_results(peer, conversation):
            envelope = Envelope(rid, result.request_id, result.outputs, result.parts, result=result)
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
        await self._speak(peer, conversation, envelope, emit)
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
        if envelope.source_request_id:
            conversation.unavailable_outputs.update(envelope.outputs)
        conversation.envelope = None

    async def playback(self, peer, cid, rid, segments, *, phase="drained", deadline=None):
        conversation, envelope = await self._envelope(peer, cid, rid, segments)
        if phase == "started" and envelope.phase == "prepared":
            # This freezes eligibility before wire playback, never a heard receipt.
            envelope.phase = "started"
            return
        if phase != "drained" or envelope.phase != "started":
            raise ValueError("device_playback_mismatch")
        if envelope.result is not None:
            def settle(until):
                from avibe_device.v2 import Store

                with self._bound(peer, conversation.binding, write=True, deadline=until, conversation=conversation) as (conn, binding):
                    if time.monotonic() >= until:
                        raise ValueError("deadline_expired")
                    if conversation.envelope is not envelope or envelope.phase != "started":
                        return False
                    active = device_pending.Envelope(envelope.result, conversation.id, "", envelope.request_id,
                                                     envelope.request_id, tuple(envelope.segments))
                    receipt = device_pending.Envelope(envelope.result, cid, "", rid, rid, tuple(segments))
                    name = self._display_name(conn, binding)
                    settled = device_pending.settle(conn, Store(binding.launch.root), binding, active, receipt,
                        phase=phase, playable=lambda outputs: self._project(outputs, name, binding.bot,
                                                                            conversation.unavailable_outputs))
                    if time.monotonic() >= until:
                        raise ValueError("deadline_expired")
                    return settled
            try:
                step, cancelled = await land_step(asyncio.to_thread(_retry_writer, settle, deadline))
                step.result()
                if cancelled:
                    raise asyncio.CancelledError
            finally:
                if conversation.envelope is envelope:
                    conversation.envelope = None
        else:
            conversation.envelope = None
