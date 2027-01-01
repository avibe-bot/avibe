"""Managed hardware input joins ordinary Sessions; audio never owns their work."""
from __future__ import annotations

import asyncio
import re
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
import threading
import time
import unicodedata
from uuid import uuid4

from sqlalchemy import select

from core import async_timeouts
from core import surface_v1 as wire
from core.bots import bot_from_agent, bot_voice, voice_target_refusal
from core.device_farewell import is_quiet_handoff
from core.handlers import device_prompt_cache
from core.handlers.device_chat import identifier
from core.handlers.device_idle import QuietHours, quiet_settings, resolve_quiet_hours
from core.handlers.device_voice_fallback import direct_reply, normalized_utterance
from core.handlers.surface_text import sentences, spoken_text, transcript
from core.runtime_work import land_step
from storage import device_pending, surface_text, voice_hardware_setting
from storage.agent_session_rows import bot_session_id_for_handle, visible_bot_session_agent_id
from storage.db import get_cached_sqlite_engine
from storage.models import agents
from vibe.i18n import t

POLICY = "device_voice_session_v1"
REPLY_MARGIN_SECONDS = .2
WRITE_RETRY_SECONDS = 2
MAX_PENDING_OVERAGES = 2 * device_pending.MAX_PENDING
MAX_OPEN_FENCES = 128
IDLE_WAIT_SECONDS = 5
BADGE_CALIBRATION_SECONDS = 60
LOCAL_ZONE_REFRESH_SECONDS = 60


class _StalePrompt(ValueError):
    """A prepared utterance no longer describes the current partner or pairing."""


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
    speech_stream_started: bool = False
    stream_pcm: bool = False
    stream_first_frame_authorized: bool = False
    result: device_pending.Result | None = None
    news: device_pending.Result | None = None
    playback_id: str | None = None
    notify: bool = False
    retried: bool = False
    requires_recent: bool = False
    daytime_chime: bool = False
    prompt: device_prompt_cache.Prompt | None = None
    prompt_ref: str | None = None
    prompt_key: str | None = None

    @property
    def segments(self):
        return [f"s{i + 1}" for i in range(len(self.parts))]


@dataclass
class PendingOverage:
    expires_at: datetime
    writer: asyncio.Task | None = None


@dataclass
class LiveTurn:
    daytime: tuple | None
    committed_ns: int
    attempted: set[str] = field(default_factory=set)


@dataclass
class Acquisition:
    until: float
    cancelled: threading.Event = field(default_factory=threading.Event)

    def is_set(self):
        # Same-host monotonic deadline survives a wall-clock change. The Store
        # checks this again immediately before replacing the owner file.
        return self.cancelled.is_set() or time.monotonic() >= self.until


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
    unavailable_outputs: dict[tuple[str, str], str] = field(default_factory=dict)
    epoch: str | None = None
    counter: int | None = None
    idle_link: bool = False
    idle: bool = False
    online: bool = False
    quiet_policy: QuietHours | None = None
    quiet_observation: tuple | None = None
    zone_refresh_at: float = 0
    badge_refresh_at: float = 0
    badge_expires_at: datetime | None = None
    loop: asyncio.AbstractEventLoop | None = None
    signal: asyncio.Event = field(default_factory=asyncio.Event)
    live_turns: dict[str, LiveTurn] = field(default_factory=dict)
    refused_stream_notices: dict[tuple[str, str], None] = field(default_factory=dict)


class DeviceSessions:
    def __init__(self, controller, listeners, wakes):
        self.controller, self.listeners, self.wakes = controller, listeners, wakes
        self.conversations: dict[str, Conversation] = {}
        self._owners_lock = threading.RLock()
        self._acquisitions: dict[tuple, Acquisition] = {}
        self._pending_overages: dict[tuple[str, int, str, str], PendingOverage] = {}
        self._overage_version = 0
        self._revoked_opens: dict[tuple, float] = {}
        self._open_fenced_until = 0.0

    def _agent(self, conn, bot):
        from core.vibe_agents import VibeAgentStore

        aid = visible_bot_session_agent_id(conn, bot_session_id_for_handle(conn, bot))
        row = conn.execute(select(agents).where(agents.c.id == aid)).mappings().one_or_none() if aid else None
        agent = VibeAgentStore._from_row(row) if row else None
        if agent is None or voice_target_refusal(agent) is not None or bot_from_agent(agent) is None:
            raise ValueError("device_session_unavailable")
        return aid

    @contextmanager
    def _bound(self, peer, binding=None, *, binding_id=None, generation=None, write=False, deadline=None,
               conversation=None, after_read=None, cancelled=None):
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
        epoch = conversation.epoch if conversation is not None else None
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
                    owner = current.get("connection") if current else None
                    if (not current or current.get("confirmed_at") is None
                            or current["binding_id"] != binding_id or row["generation"] != generation
                            or (epoch is not None and (not isinstance(owner, dict) or owner.get("epoch") != epoch))):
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

    @staticmethod
    def _acquisition_key(launch, device_id, generation, counter, epoch):
        if (type(generation) is not int or type(counter) is not int or counter <= 0
                or not isinstance(device_id, str) or not re.fullmatch(r"[0-9a-f]{32}", device_id)):
            raise ValueError("invalid_device_request")
        return launch, device_id, generation, counter, identifier(epoch)

    @staticmethod
    def _open_until(value):
        from avibe_device.host import OPEN_SECONDS

        if type(value) not in (int, float) or not 0 <= value <= time.monotonic() + OPEN_SECONDS:
            raise ValueError("invalid_device_request")
        return value

    def _prune_open_fences(self, now):
        for key, until in tuple(self._revoked_opens.items()):
            if until <= now:
                del self._revoked_opens[key]

    def _register_open(self, key, acquisition):
        with self._owners_lock:
            now = time.monotonic()
            self._prune_open_fences(now)
            if (acquisition.is_set() or key in self._revoked_opens or key in self._acquisitions
                    or now < self._open_fenced_until or len(self._acquisitions) >= MAX_OPEN_FENCES):
                raise ValueError("device_session_unavailable")
            self._acquisitions[key] = acquisition

    async def open(self, peer, args, *, launch=None, deadline=None):
        from avibe_device.v2 import Store

        base = {"action", "device_id", "binding_id", "generation"}
        modern = set(args) == base | {"epoch", "counter", "idle", "open_until"}
        if (set(args) != base and not modern or args["device_id"] != args["binding_id"]
                or type(args["generation"]) is not int
                or (modern and (type(args["counter"]) is not int or type(args["idle"]) is not bool))):
            raise ValueError("invalid_device_request")
        epoch = identifier(args["epoch"]) if modern else None
        idle = modern and args["idle"]
        key = None
        if modern:
            launch = launch if launch is not None else await asyncio.to_thread(self.listeners.verify_peer, peer)
            key = self._acquisition_key(launch, args["binding_id"], args["generation"], args["counter"], epoch)
            until = self._open_until(args["open_until"])
            if deadline is not None:
                until = min(until, time.monotonic() + deadline - time.time())
            acquisition = Acquisition(until)
            self._register_open(key, acquisition)
            cancelled = acquisition
        else:
            cancelled = threading.Event()
        loop = asyncio.get_running_loop()
        publishing = threading.Lock()
        candidate = None
        acquiring = False
        published = False
        policy = settings = None

        def publish():
            nonlocal acquiring, published
            if cancelled.is_set():
                return
            if (self.listeners.verify_peer(peer) != candidate.binding.launch
                    or modern and candidate.binding.launch != launch):
                raise ValueError("device_session_unavailable")
            with publishing:
                if cancelled.is_set():
                    return
                acquiring = modern
            try:
                if modern:
                    # Still under _bound's Store flock. The last cancellation
                    # fence is before the atomic owner-file replacement.
                    binding = candidate.binding
                    Store(binding.launch.root)._activate_locked({
                        "binding_id": binding.binding_id, "generation": binding.generation,
                        "bot": binding.bot, "counter": args["counter"]}, epoch, cancelled=cancelled)
                with publishing, self._owners_lock:
                    if not modern and cancelled.is_set():
                        return
                    if not modern and any(old.epoch is not None and old.binding.launch == candidate.binding.launch
                                          and not old.closed for old in self.conversations.values()):
                        raise ValueError("device_session_unavailable")
                    # The modern Store epoch is now authoritative, even if the
                    # caller lost its response. Never resurrect the old epoch.
                    for key, old in list(self.conversations.items()):
                        if old.binding.launch.model == candidate.binding.launch.model:
                            old.closed = True
                            old.online = False
                            self.conversations.pop(key)
                    if not cancelled.is_set():
                        self.conversations[candidate.id] = candidate
                        published = True
                    else:
                        candidate.closed = True
            finally:
                with publishing:
                    acquiring = False

        def resolve():
            nonlocal candidate
            with self._bound(peer, binding_id=args["binding_id"], generation=args["generation"],
                             after_read=publish, cancelled=cancelled) as (conn, binding):
                candidate = Conversation(str(uuid4()), binding, display_name=self._display_name(conn, binding),
                                         epoch=epoch, counter=args.get("counter"), idle_link=idle, quiet_policy=policy,
                                         quiet_observation=settings, zone_refresh_at=time.monotonic() + LOCAL_ZONE_REFRESH_SECONDS,
                                         loop=loop)
            return candidate

        def revoke():
            with Store(candidate.binding.launch.root)._locked():
                with self._owners_lock:
                    if self.conversations.get(candidate.id) is candidate:
                        candidate.closed = True
                        candidate.online = False
                        self.conversations.pop(candidate.id)

        task = None
        try:
            # Register before any timezone or database worker can stall. An
            # exact close can revoke even an open whose response has no cid.
            if idle:
                settings = quiet_settings(self.controller.config)
                policy = await asyncio.to_thread(resolve_quiet_hours, settings)
            if cancelled.is_set():
                raise ValueError("device_session_unavailable")
            task = asyncio.create_task(asyncio.to_thread(resolve))
            conversation = await asyncio.shield(task)
            if modern and (cancelled.is_set() or not published or conversation.closed):
                raise ValueError("device_session_unavailable")
        except BaseException:
            with publishing:
                (acquisition.cancelled if modern else cancelled).set()
                committing = acquiring
            if task is not None:
                task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
                if committing:
                    # Only an owner-file acquisition already in progress must
                    # finish its cancellation/commit decision on the worker.
                    await land_step(task)
            with publishing:
                acquired = published
            if acquired:
                step, _ = await land_step(asyncio.to_thread(revoke))
                step.result()
            raise
        finally:
            if key is not None:
                with self._owners_lock:
                    if self._acquisitions.get(key) is acquisition:
                        del self._acquisitions[key]
        return {"conversation_id": conversation.id, "execution_policy": POLICY, "device_control": True}

    def voice(self, launch):
        """The voice of the partner this listener's open conversation is with; None when none is open."""
        with self._owners_lock:
            bot = next((c.binding.bot for c in self.conversations.values()
                        if c.binding.launch == launch and not c.closed), None)
        if bot is None:
            return None
        with get_cached_sqlite_engine(read_only=True).connect() as conn:
            return bot_voice(conn, bot)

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
        await self._close_owner(peer, self._conversation(cid))

    async def _close_owner(self, peer, conversation):
        from avibe_device.v2 import Store

        cid = conversation.id

        def close():
            # Cleanup can still remove its own memory after unpair or off.
            # No current binding or SQLite access is needed to revoke it.
            launch = self.listeners.verify_peer(peer)
            if launch != conversation.binding.launch:
                raise ValueError("device_session_unavailable")
            with Store(launch.root)._locked():
                with self._owners_lock:
                    if self.conversations.get(cid) is conversation:
                        conversation.closed = True
                        conversation.online = False
                        self.conversations.pop(cid)
        await asyncio.to_thread(close)

    async def close_epoch(self, peer, device_id, generation, counter, epoch, open_until, *, launch=None):
        launch = launch if launch is not None else await asyncio.to_thread(self.listeners.verify_peer, peer)
        key = self._acquisition_key(launch, device_id, generation, counter, epoch)
        until = self._open_until(open_until)
        with self._owners_lock:
            now = time.monotonic()
            self._prune_open_fences(now)
            pending = self._acquisitions.get(key)
            if pending is not None:
                pending.cancelled.set()
            # A close can reach the Controller before its open has passed IPC
            # authentication. Remember precisely that candidate until its
            # original admission expires, never a counter range.
            if until > now:
                if key in self._revoked_opens or len(self._revoked_opens) < MAX_OPEN_FENCES:
                    self._revoked_opens[key] = max(until, self._revoked_opens.get(key, 0))
                else:
                    # Do not evict a still-live fence. Refuse new acquisitions
                    # for this short overflow window; existing owners/acquires
                    # are unaffected.
                    self._open_fenced_until = max(self._open_fenced_until, until)
            candidates = [c for c in self.conversations.values()
                          if (c.binding.launch, c.binding.binding_id, c.binding.generation, c.counter, c.epoch) == key]
        for conversation in candidates:
            # A newer acquire may replace it before this cleanup gets flock.
            # The cleanup removes only the object it found, never another owner.
            if not conversation.closed:
                await self._close_owner(peer, conversation)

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
            def resolve_sid():
                with get_cached_sqlite_engine(read_only=True).connect() as conn:
                    return bot_session_id_for_handle(conn, conversation.binding.bot)

            target_sid = await asyncio.to_thread(resolve_sid)
            if not self.wakes.submit(target_sid, state["delivery_id"]):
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

    def _bound_projector(self, conn, binding, conversation=None):
        name = self._display_name(conn, binding)

        def project(outputs):
            mail_names = surface_text.mail_names_in(conn, outputs)
            unavailable = conversation.unavailable_outputs if conversation is not None else None
            return self._project(outputs, name, binding.bot, unavailable, mail_names=mail_names)

        return project

    @staticmethod
    def _project(outputs, name, bot, unavailable=None, *, mail_names=None):
        import hashlib
        from avibe_device.sentence import is_complete_sentence

        parts, covered, skipped = [], [], []
        unavailable = unavailable or {}
        for output in outputs:
            prose = (spoken_text(output["text"], name, bot, mail_names)
                     if mail_names else spoken_text(output["text"], name, bot))
            key = output["output_id"], hashlib.sha256(output["text"].encode("utf-8")).hexdigest()
            if not prose:
                skipped.append(key)
                continue
            if unavailable.get(key) == "invalid_speech":
                return None
            chunks = [part for _, _, part in sentences(prose)]
            if not chunks or any(not is_complete_sentence(part) for part in chunks):
                return None
            parts.extend(chunks)
            covered.append(key)
        over_budget = len(parts) > 2 or sum(map(len, parts)) > 120
        return device_pending.Projection(tuple(parts) if not over_budget else (), tuple(covered),
                                         tuple(skipped), over_budget) if covered else None

    async def recovery_results(self, peer, conversation, *, include_news=False):
        def read():
            from avibe_device.v2 import Store

            with self._bound(peer, conversation.binding, conversation=conversation) as (conn, binding):
                return device_pending.awaiting_wake(conn, Store(binding.launch.root), binding,
                    self._bound_projector(conn, binding, conversation), include_news=include_news)
        while True:
            version = self._overage_version
            results = await asyncio.to_thread(read)
            if conversation.closed:
                raise ValueError("device_session_unavailable")
            if version == self._overage_version:
                break
            # A marker can land while the reader still has an old SQLite
            # snapshot. Reread before trusting that snapshot to select audio.
        self._expire_overages()
        projected = []
        for item in results:
            pending = self._pending_overage(conversation.binding, item)
            if pending is not None:
                self._queue_overage(peer, conversation.binding, item, pending)
                if not include_news:
                    continue
                item = replace(item, parts=(), over_budget=True)
            projected.append(item)
        return tuple(projected)

    async def answer(self, peer, cid, rid, text, emit, *, deadline=None):
        conversation = self._conversation(cid)
        await self.check(peer, conversation)
        identifier(rid)
        if conversation.envelope is not None:
            raise ValueError("device_playback_pending")
        if not isinstance(text, str):
            raise ValueError("invalid_device_request")
        words = normalized_utterance(text)
        explicit_recovery = words in {"read the previous result", "read it", "读一下之前的结果", "读一下"}
        if not text.strip() or explicit_recovery:
            remaining = None if deadline is None else max(0, deadline + 4 - time.time() - REPLY_MARGIN_SECONDS)
            async with async_timeouts.timeout(remaining):
                return await self.recover(peer, conversation, rid, emit, explicit=explicit_recovery)
        reply = direct_reply(words)
        envelope = None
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
            elif is_quiet_handoff(text):
                # The original words are already admitted; only omit the acknowledgment.
                return {"request_id": rid, "outcome": "silent"}
            else:
                name = " ".join(conversation.display_name.split())
                envelope = self._fixed(rid, "sessionHandoff", name=name)
                reply = envelope.parts[0]
                if not name or len(reply) > 120 or len(list(sentences(reply))) != 1:
                    envelope = self._fixed(rid, "sessionHandoffGeneric")
        await self._speak(peer, conversation, envelope or Envelope(rid, None, (), (reply,)), emit)
        return {"request_id": rid}

    def _fixed(self, rid, kind, *, name=None, news=None):
        language = self._language()
        values = {"name": name} if name is not None else {}
        reply = t("device." + kind, language, **values)
        return Envelope(rid, None, (), (reply,), news=news, notify=news is not None,
                        prompt=device_prompt_cache.Prompt(kind, language, name), prompt_ref=uuid4().hex)

    async def _prompt_identity(self, peer, conversation, envelope):
        from core.audio_asr import AudioAsrService

        config = self.controller.config
        runtime = await AudioAsrService(config).runtime_config(require_asr=False)
        if runtime is None:
            raise ValueError("voice_unavailable")

        def read():
            with self._bound(peer, conversation.binding, conversation=conversation) as (conn, binding):
                prompt = envelope.prompt
                if self._language() != prompt.language:
                    raise _StalePrompt("speech_withheld")
                if prompt.name is not None and " ".join(self._display_name(conn, binding).split()) != prompt.name:
                    raise _StalePrompt("speech_withheld")
                voice = bot_voice(conn, binding.bot)
                scope = device_prompt_cache.scope(config, runtime)
                return voice, device_prompt_cache.key_for(binding, prompt, envelope.parts[0], voice, scope)

        identity = await asyncio.to_thread(read)
        if (conversation.closed or conversation.envelope is not envelope or self.controller.config is not config
                or (envelope.prompt_key is not None and envelope.prompt_key != identity[1])):
            raise _StalePrompt("speech_withheld")
        return identity, runtime

    async def _prompt_current(self, peer, conversation, envelope):
        if envelope.prompt_key is None:
            return True
        try:
            await self._prompt_identity(peer, conversation, envelope)
        except _StalePrompt:
            return False
        return True

    async def prompt_speech(self, peer, reference, text):
        from core.handlers.device_voice import cloud_audio

        if not isinstance(reference, str):
            raise ValueError("invalid_device_request")
        with self._owners_lock:
            match = next(((c, c.envelope) for c in self.conversations.values()
                          if c.envelope and c.envelope.prompt_ref == reference), None)
        if match is None:
            raise ValueError("speech_withheld")
        conversation, envelope = match
        if envelope.phase != "prepared" or envelope.parts != (text,) or envelope.prompt is None:
            raise ValueError("speech_withheld")
        (voice, key), runtime = await self._prompt_identity(peer, conversation, envelope)
        if envelope.phase != "prepared":
            raise ValueError("speech_withheld")
        envelope.prompt_key = key
        payload = await cloud_audio(self.controller.config, "speech", text, voice=voice, prompt_key=key, runtime=runtime)
        await self._prompt_identity(peer, conversation, envelope)
        if envelope.phase != "prepared":
            raise ValueError("speech_withheld")
        return payload

    async def _speak(self, peer, conversation, envelope, emit):
        conversation.envelope = envelope
        for segment, part in zip(envelope.segments, envelope.parts):
            await self.check(peer, conversation)
            event = {"event": "sentence", "at_ns": time.monotonic_ns(), "segment_id": segment, "text": part}
            if envelope.prompt_ref:
                event["prompt_ref"] = envelope.prompt_ref
            await emit(event)

    async def recover(self, peer, conversation, rid, emit, *, explicit=False):
        outcome = None
        requires_recent = conversation.idle_link and not explicit
        for result in await self.recovery_results(peer, conversation):
            if requires_recent and not result.recent_at(device_pending.utc_now()):
                continue
            envelope = Envelope(rid, result.request_id, result.outputs, result.parts, result=result,
                                requires_recent=requires_recent)
            break
        else:
            if explicit:
                envelope = Envelope(rid, None, (), (self._copy("sessionNoPending"),))
            elif conversation.unheard_request != rid or conversation.retry_cued:
                return {"request_id": rid, "outcome": "silent"}
            else:
                conversation.retry_cued = True
                envelope = self._fixed(rid, "sessionNotHeard")
                outcome = "not_heard"
        await self._speak(peer, conversation, envelope, emit)
        return {"request_id": rid, **({"outcome": outcome} if outcome else {})}

    async def speech_stream_source(self, peer, cid, rid, segment):
        """Bind one synthesis to the already selected, single-part wake envelope."""
        conversation, envelope = await self._envelope(peer, cid, rid, [segment])
        if (conversation.epoch is None or envelope.notify or envelope.phase != "prepared"
                or getattr(envelope, "prompt_ref", None) is not None):
            raise ValueError("speech_withheld")

        async def authorize(*, current=True, pcm=False):
            await self.check(peer, conversation)
            if ((current and not await self._can_start_audio(peer, conversation, envelope, stream=True))
                    or conversation.closed or conversation.envelope is not envelope
                    or envelope.phase not in {"prepared", "started"}):
                raise ValueError("speech_withheld")
            if pcm:
                envelope.stream_pcm = True

        async def overage():
            # This is evidence from an admitted, validated provider stream.
            # Record it before another owner check or cancellable await.
            await self._withhold_playback(peer, conversation, envelope, "audio_too_long", deadline=None)

        await authorize(current=False)
        if envelope.speech_stream_started or envelope.phase != "prepared":
            raise ValueError("speech_withheld")
        envelope.speech_stream_started = True
        return envelope.parts[0], authorize, overage

    async def _envelope(self, peer, cid, rid, segments):
        conversation = self._conversation(cid)
        await self.check(peer, conversation)
        envelope = conversation.envelope
        if (envelope is None or envelope.request_id != rid or segments != envelope.segments):
            raise ValueError("device_playback_mismatch")
        return conversation, envelope

    def _read_current_result(self, peer, conversation, selected):
        from avibe_device.v2 import Store

        with self._bound(peer, conversation.binding, conversation=conversation) as (conn, binding):
            return device_pending.current_result(conn, Store(binding.launch.root), binding, selected.request_id,
                self._bound_projector(conn, binding, conversation))

    async def playback_unavailable(self, peer, cid, rid, segments, reason, *, deadline=None):
        conversation, envelope = await self._envelope(peer, cid, rid, segments)
        if reason == "speech_withheld" and envelope.speech_stream_started and envelope.phase in {"prepared", "started"}:
            self._clear_withheld(conversation, envelope)
            return
        if envelope.phase != "prepared" or reason not in {"audio_too_long", "invalid_speech"}:
            raise ValueError("device_playback_mismatch")
        await self._withhold_playback(peer, conversation, envelope, reason, deadline=deadline)

    @staticmethod
    def _overage_key(binding, selected):
        return binding.binding_id, binding.generation, selected.request_id, selected.rendered_revision

    def _pending_overage(self, binding, selected):
        if not self._pending_overages or selected is None or selected.over_budget:
            return None
        return self._pending_overages.get(self._overage_key(binding, selected))

    def _expire_overages(self):
        now = device_pending.utc_now()
        for key, pending in tuple(self._pending_overages.items()):
            if pending.expires_at <= now:
                del self._pending_overages[key]
                self._overage_version += 1

    def _remember_overage(self, binding, selected):
        self._expire_overages()
        key = self._overage_key(binding, selected)
        pending = self._pending_overages.get(key)
        if pending is None:
            if len(self._pending_overages) >= MAX_PENDING_OVERAGES:
                del self._pending_overages[next(iter(self._pending_overages))]
            self._pending_overages[key] = pending = PendingOverage(selected.expires_at)
            self._overage_version += 1
        return pending

    def _queue_overage(self, peer, binding, selected, pending, *, deadline=None):
        if pending.writer is not None:
            return pending.writer
        key = self._overage_key(binding, selected)

        def mark(until):
            from avibe_device.v2 import Store

            # This content fact survives a connection closing or changing.
            # The writer still requires the same binding and rendering.
            with self._bound(peer, binding, write=True, deadline=until) as (conn, current_binding):
                if time.monotonic() >= until:
                    raise ValueError("deadline_expired")
                return device_pending.mark_audio_too_long(conn, Store(binding.launch.root), current_binding,
                    selected, self._bound_projector(conn, current_binding))

        async def write():
            try:
                step, _ = await land_step(asyncio.to_thread(_retry_writer, mark, deadline))
                if step.result() and self._pending_overages.get(key) is pending:
                    del self._pending_overages[key]
                    self._overage_version += 1
            finally:
                pending.writer = None

        pending.writer = asyncio.create_task(write())
        # A failed detached write leaves the content fact available for a
        # later scan to retry. A caller still waiting gets the same error.
        pending.writer.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return pending.writer

    async def _withhold_playback(self, peer, conversation, envelope, reason, *, deadline):
        envelope.phase = "withheld"  # No new playback, even if the write waits.
        try:
            if envelope.result is not None and reason == "audio_too_long":
                pending = self._remember_overage(conversation.binding, envelope.result)
                writer = self._queue_overage(peer, conversation.binding, envelope.result, pending, deadline=deadline)
                await asyncio.shield(writer)
            elif envelope.source_request_id and reason == "invalid_speech":
                conversation.unavailable_outputs.update(dict.fromkeys(envelope.outputs, reason))
        finally:
            if conversation.envelope is envelope:
                conversation.envelope = None
            if envelope.notify:
                if envelope.news is not None or reason == "invalid_speech":
                    self._retire(conversation, envelope.result or envelope.news)
                conversation.signal.set()

    def _clear_withheld(self, conversation, envelope):
        if conversation.envelope is envelope:
            if envelope.speech_stream_started and (selected := envelope.result) is not None:
                with self._owners_lock:
                    refused = conversation.refused_stream_notices
                    refused[selected.turn_id, selected.request_id] = None
                    if len(refused) > device_pending.MAX_PENDING:
                        refused.pop(next(iter(refused)))
                    self._retire(conversation, selected)
            conversation.envelope = None
            if conversation.idle_link:
                conversation.signal.set()

    async def _can_start_audio(self, peer, conversation, envelope, *, stream=False):
        if not await self._prompt_current(peer, conversation, envelope):
            return False
        if envelope.notify:
            return await self.idle_validate(peer, conversation.id, envelope.request_id)
        if envelope.result is None:
            return True
        current = await asyncio.to_thread(self._read_current_result, peer, conversation, envelope.result)
        return (current == envelope.result
                and (not stream or current.parts == envelope.parts)
                and (not envelope.requires_recent or (stream and envelope.stream_first_frame_authorized)
                     or current.recent_at(device_pending.utc_now())))

    async def playback(self, peer, cid, rid, segments, *, phase="drained", deadline=None, playback_id=None):
        conversation, envelope = await self._envelope(peer, cid, rid, segments)
        check_first_frame = envelope.notify or envelope.requires_recent
        if phase == "started" and envelope.phase == "prepared":
            # This freezes eligibility before wire playback, never a heard receipt.
            if conversation.epoch is not None:
                playback_id = identifier(playback_id)
            if not await self._can_start_audio(peer, conversation, envelope, stream=envelope.stream_pcm):
                if envelope.notify:
                    raise ValueError("device_playback_mismatch")
                self._clear_withheld(conversation, envelope)
                raise ValueError("speech_withheld")
            if conversation.closed or conversation.envelope is not envelope or envelope.phase != "prepared":
                raise ValueError("device_playback_mismatch")
            envelope.playback_id = playback_id
            envelope.phase = "started"
            return check_first_frame
        if phase == "stream_frame":
            if not envelope.stream_pcm or envelope.phase != "started" or envelope.playback_id != playback_id:
                raise ValueError("device_playback_mismatch")
            if (not await self._can_start_audio(peer, conversation, envelope, stream=True)
                    or conversation.closed or conversation.envelope is not envelope or envelope.phase != "started"):
                raise ValueError("speech_withheld")
            # Only first-frame wire admission freezes the recentness check.
            envelope.stream_first_frame_authorized = True
            return
        if phase == "first_frame":
            if not check_first_frame or envelope.phase != "started" or envelope.playback_id != playback_id:
                raise ValueError("device_playback_mismatch")
            if not await self._can_start_audio(peer, conversation, envelope):
                raise ValueError("speech_withheld")
            if conversation.closed or conversation.envelope is not envelope or envelope.phase != "started":
                raise ValueError("device_playback_mismatch")
            return
        if (phase != "drained" or envelope.phase != "started"
                or envelope.playback_id != playback_id):
            raise ValueError("device_playback_mismatch")
        settled = False
        if envelope.result is not None:
            def settle(until):
                from avibe_device.v2 import Store

                with self._bound(peer, conversation.binding, write=True, deadline=until, conversation=conversation) as (conn, binding):
                    if time.monotonic() >= until:
                        raise ValueError("deadline_expired")
                    if conversation.envelope is not envelope or envelope.phase != "started":
                        return False
                    epoch = conversation.epoch or conversation.id
                    notification = envelope.request_id if envelope.notify else ""
                    active = device_pending.Envelope(envelope.result, epoch, notification,
                                                     envelope.playback_id or envelope.request_id,
                                                     envelope.request_id, tuple(envelope.segments))
                    receipt = device_pending.Envelope(envelope.result, conversation.epoch or cid,
                                                       rid if envelope.notify else "", playback_id or rid, rid, tuple(segments))
                    # The deadline bounds writer admission, not the commit of
                    # an acquired and fully verified drain receipt.
                    return device_pending.settle(conn, Store(binding.launch.root), binding, active, receipt, phase=phase)
            try:
                step, cancelled = await land_step(asyncio.to_thread(_retry_writer, settle, deadline))
                settled = step.result()
                if cancelled:
                    raise asyncio.CancelledError
            finally:
                if conversation.envelope is envelope:
                    conversation.envelope = None
        else:
            conversation.envelope = None
        selected = envelope.result or envelope.news
        if selected is not None:
            self._retire(conversation, selected)
        if conversation.idle_link:
            conversation.signal.set()
        return settled

    def _daytime(self, conversation, now=None):
        policy = conversation.quiet_policy
        return policy.daytime(self.controller.config, now) if policy is not None else None

    def before_terminal(self, session_id):
        """Snapshot a positively online epoch before the terminal write."""
        with get_cached_sqlite_engine(read_only=True).connect() as conn:
            from storage.agent_session_rows import bot_handle_for_session

            handle = bot_handle_for_session(conn, session_id)
        if not handle:
            return None
        with self._owners_lock:
            for conversation in self.conversations.values():
                if (conversation.online and not conversation.closed
                        and conversation.binding.bot == handle):
                    return conversation, self._daytime(conversation)
        return None

    def after_terminal(self, token, turn_id):
        """Memory only. Loss of this signal leaves the result awaiting wake."""
        if token is None:
            return
        conversation, window = token
        with self._owners_lock:
            if (conversation.closed or not conversation.online
                    or self.conversations.get(conversation.id) is not conversation):
                return
            # A day opportunity cannot survive an intervening quiet interval.
            # A recent same-device result may instead qualify in quiet hours.
            if self._daytime(conversation) != window:
                window = None
            refused = {rid for tid, rid in conversation.refused_stream_notices if tid == turn_id}
            conversation.live_turns[turn_id] = LiveTurn(window, time.monotonic_ns(), attempted=refused)
            if len(conversation.live_turns) > device_pending.MAX_PENDING:
                conversation.live_turns.pop(next(iter(conversation.live_turns)))
        conversation.loop.call_soon_threadsafe(conversation.signal.set)

    @staticmethod
    def _allowed(recent, day, opportunity):
        return recent or day is not None and day == opportunity.daytime

    def _retire(self, conversation, selected):
        with self._owners_lock:
            opportunity = conversation.live_turns.get(selected.turn_id)
            if opportunity is not None:
                opportunity.attempted.add(selected.request_id)

    async def idle_connected(self, peer, cid):
        conversation = self._conversation(cid)
        await self.check(peer, conversation)
        with self._owners_lock:
            if not conversation.idle_link or conversation.online or conversation.closed:
                raise ValueError("device_session_unavailable")
            conversation.online = True
            conversation.idle = True
        conversation.signal.set()

    async def idle_transition(self, peer, cid, *, idle):
        conversation = self._conversation(cid)
        await self.check(peer, conversation)
        if not conversation.online or conversation.idle == idle or conversation.envelope is not None:
            raise ValueError("device_session_unavailable")
        conversation.idle = idle
        conversation.requests.clear()
        conversation.unheard_request = None
        conversation.retry_cued = False
        if idle:
            conversation.signal.set()

    async def _refresh_quiet_policy(self, conversation, *, for_send=False):
        settings = quiet_settings(self.controller.config)
        if (settings == conversation.quiet_observation
                and (settings[0] is not None or not for_send and time.monotonic() < conversation.zone_refresh_at)):
            return
        policy = await asyncio.to_thread(resolve_quiet_hours, settings)
        if not conversation.closed and settings == quiet_settings(self.controller.config):
            conversation.quiet_policy = policy
            conversation.quiet_observation = settings
            conversation.zone_refresh_at = time.monotonic() + LOCAL_ZONE_REFRESH_SECONDS

    @staticmethod
    def _badge_delay(conversation):
        delay = conversation.badge_refresh_at - time.monotonic()
        if conversation.badge_expires_at is not None:
            delay = min(delay, (conversation.badge_expires_at - device_pending.utc_now()).total_seconds())
        return delay

    async def idle_wait(self, peer, cid):
        conversation = self._conversation(cid)
        await self.check(peer, conversation)
        if not conversation.online or not conversation.idle:
            raise ValueError("device_session_unavailable")
        await self._refresh_quiet_policy(conversation)
        delay = self._badge_delay(conversation)
        if delay > 0 and not conversation.signal.is_set():
            try:
                await asyncio.wait_for(conversation.signal.wait(), min(delay, IDLE_WAIT_SECONDS))
            except asyncio.TimeoutError:
                pass
        # Liveness waits do not consume the signal. Only the scan clears it,
        # before taking its snapshot, so a racing commit or wake cannot lose it.
        return conversation.signal.is_set() or self._badge_delay(conversation) <= 0

    @staticmethod
    def _fits_daytime_notification(part: str) -> bool:
        if len(part) <= 12:
            return True
        # Keep mixed and other scripts in the short tier. Punctuation and spaces
        # count toward the length without determining the script.
        return len(part) <= 55 and all(
            char.isascii() or not char.isalnum()
            or unicodedata.name(char, "").startswith(("LATIN ", "FULLWIDTH LATIN "))
            for char in part
        )

    async def idle_status(self, peer, cid, *, allow_offer=True):
        conversation = self._conversation(cid)
        if not conversation.online or (allow_offer and not conversation.idle) or conversation.envelope is not None:
            raise ValueError("device_session_unavailable")
        conversation.signal.clear()
        results = await self.recovery_results(peer, conversation, include_news=True)
        conversation.badge_refresh_at = time.monotonic() + BADGE_CALIBRATION_SECONDS
        conversation.badge_expires_at = min((item.expires_at for item in results), default=None)
        if not allow_offer:
            return {"count": len(results)}
        selected = opportunity = None
        now = device_pending.utc_now()
        day = self._daytime(conversation, now)
        with self._owners_lock:
            for item in results:
                live = conversation.live_turns.get(item.turn_id)
                if not live or item.request_id in live.attempted:
                    continue
                recent = item.recent_at(now)
                if not self._allowed(recent, day, live):
                    live.attempted.add(item.request_id)
                elif selected is None:
                    selected, opportunity, selected_recent = item, live, recent
        if selected is None:
            return {"count": len(results)}
        rid = str(uuid4())
        if (selected_recent and not selected.over_budget and len(selected.parts) == 1
                and (day is None or self._fits_daytime_notification(selected.parts[0]))):
            envelope = Envelope(rid, selected.request_id, selected.outputs, selected.parts, result=selected,
                                notify=True, requires_recent=True)
        else:
            envelope = await self._completion_notice(peer, conversation, rid, selected)
            if conversation.closed or not conversation.idle or conversation.envelope is not None:
                raise ValueError("device_session_unavailable")
        conversation.envelope = envelope
        return {"count": len(results), "offer": self._offer_payload(envelope, opportunity)}

    async def _completion_notice(self, peer, conversation, rid, selected):
        from avibe_device.sentence import is_complete_sentence

        # The partner or localized default name can change while work runs.
        def render():
            with self._bound(peer, conversation.binding, conversation=conversation) as (conn, binding):
                name = " ".join(self._display_name(conn, binding).split())
                envelope = self._fixed(rid, "sessionCompletedNotice", name=name, news=selected)
                notice = envelope.parts[0]
                if not name or len(notice) > 120 or len(list(sentences(notice))) != 1 or not is_complete_sentence(notice):
                    return self._fixed(rid, "sessionCompletedNoticeGeneric", news=selected)
                return envelope

        return await asyncio.to_thread(render)

    @staticmethod
    def _offer_payload(envelope, opportunity):
        offer = {"notify_id": envelope.request_id, "kind": "result" if envelope.result else "notice",
                 "text": envelope.parts[0], "segment_ids": envelope.segments, "committed_ns": opportunity.committed_ns}
        if envelope.prompt_ref:
            offer["prompt_ref"] = envelope.prompt_ref
        return offer

    async def _current_offer(self, peer, cid, rid):
        conversation = self._conversation(cid)
        envelope = conversation.envelope
        if not conversation.online or not conversation.idle or not envelope or not envelope.notify or envelope.request_id != rid:
            return None
        selected = envelope.result or envelope.news
        with self._owners_lock:
            live = conversation.live_turns.get(selected.turn_id)
            if live is None or selected.request_id in live.attempted:
                return None

        # Resolve the zone before reading current durable eligibility. A voice
        # off write can commit while that worker is still resolving the zone.
        await self._refresh_quiet_policy(conversation, for_send=True)
        while True:
            version = self._overage_version
            current = await asyncio.to_thread(self._read_current_result, peer, conversation, selected)
            if version == self._overage_version:
                break
        if self._pending_overage(conversation.binding, current) is not None:
            current = replace(current, parts=(), over_budget=True)
        if current != selected:
            return None
        with self._owners_lock:
            if (conversation.closed or not conversation.online or not conversation.idle
                    or conversation.envelope is not envelope or envelope.request_id != rid
                    or conversation.live_turns.get(selected.turn_id) is not live
                    or selected.request_id in live.attempted):
                return None
        now = device_pending.utc_now()
        return conversation, envelope, selected, live, selected.recent_at(now), self._daytime(conversation, now)

    async def idle_notify_authorize(self, peer, cid, rid, allow_notice):
        current = await self._current_offer(peer, cid, rid)
        if current is None:
            return {"valid": False}
        conversation, envelope, selected, live, recent, day = current
        if envelope.phase != "prepared" or not self._allowed(recent, day, live):
            return {"valid": False}
        if envelope.requires_recent and not recent:
            if not allow_notice or envelope.retried:
                return {"valid": False}
            # The original daytime opportunity is still current and nothing
            # has gone to the board. Replace this preparation only once.
            notice = await self._completion_notice(peer, conversation, rid, selected)
            if (conversation.closed or not conversation.idle or conversation.envelope is not envelope
                    or envelope.phase != "prepared" or envelope.request_id != rid):
                return {"valid": False}
            conversation.envelope = notice
            return {"valid": False, "notice": self._offer_payload(notice, live)}
        if not await self._prompt_current(peer, conversation, envelope):
            return {"valid": False}
        # A still-recent fixed notice can cross into quiet hours; only
        # result content has the additional daytime chime restriction.
        envelope.daytime_chime = envelope.result is not None and day is not None
        return {"valid": True}

    async def idle_validate(self, peer, cid, rid):
        current = await self._current_offer(peer, cid, rid)
        if current is None:
            return False
        _, envelope, _, live, recent, day = current
        return (self._allowed(recent, day, live) and (not envelope.requires_recent or recent)
                and (not envelope.daytime_chime or day is not None))

    async def idle_retry(self, peer, cid, rid):
        conversation = self._conversation(cid)
        await self.check(peer, conversation)
        envelope = conversation.envelope
        if (not conversation.idle or not envelope or not envelope.notify or envelope.request_id != rid
                or envelope.phase != "prepared" or envelope.retried):
            raise ValueError("device_playback_mismatch")
        envelope.retried = True
        envelope.request_id = str(uuid4())
        return envelope.request_id

    async def idle_release(self, peer, cid, rid, *, retire=False):
        conversation = self._conversation(cid)
        await self.check(peer, conversation)
        envelope = conversation.envelope
        if not envelope or not envelope.notify or envelope.request_id != rid:
            raise ValueError("device_playback_mismatch")
        if retire:
            self._retire(conversation, envelope.result or envelope.news)
            conversation.signal.set()
        # The listener has not sent tts/start, even if it obtained the host's
        # pre-playback marker. Releasing never settles any output.
        conversation.envelope = None
