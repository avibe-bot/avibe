"""Device-scoped text generation. Never constructs an Agent, tool, Run or Delivery.

The realtime frontend has one fixed internal consultation. The Vibey provider
stream retains an empty tool surface. Durable records are transcripts only; no
record is a resumable job or authorization.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
import re
import time
from uuid import UUID, uuid4

from core.agent_core.ai.provider import Done, ProviderError, TextDelta, ToolCallStart, ToolCallDelta
from core.agent_core.ai.registry import create_adapter
from core.agent_core.ai.provider import ModelRequest
from core.agent_core.cancel import CancelToken
from core.agent_core.messages import AssistantMessage, TextBlock, ThinkingBlock, UserMessage
from core.device_farewell import is_farewell

LEGACY_POLICY = "device_chat_only_v1"
POLICY = "device_voice_chat_v2"


class TargetBotError(ValueError):
    """A configured device target cannot be used; never select a fallback."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class ToolsForbidden(ValueError):
    """A model tried to cross the text-only boundary; nothing was executed."""


class ConsultationFailed(ValueError):
    """A failed Vibey answer keeps the existing terminal sentence-path semantics."""


class ChatStreamInterrupted(ConsultationFailed):
    """An isolated Responses reply stopped after text had begun streaming."""


def identifier(value: object) -> str:
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("invalid_device_identity")
    return value


@dataclass
class Conversation:
    id: str
    device_id: str
    bot_id: str
    model: str
    bot_handle: str
    display_name: str
    records: list[dict] = field(default_factory=list)
    messages: list = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    task: asyncio.Task | None = None
    closed: bool = False
    realtime: object | None = None
    save_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class DeviceChat:
    """One host-owned conversation. Restart never restores an executable context."""

    def __init__(self, controller):
        from config.paths import get_state_dir
        from core.handlers.device_realtime import RealtimeCooldown

        self.realtime_cooldown = RealtimeCooldown()
        self.controller = controller
        self.root = get_state_dir() / "device-voice"
        self.active: Conversation | None = None
        self.lifecycle = asyncio.Lock()

    async def _save(self, conversation: Conversation) -> None:
        from config.atomic_io import write_atomic

        async with conversation.save_lock:
            document = json.dumps({
                "version": 2, "policy": POLICY, "source": "device_voice", "conversation_id": conversation.id,
                "device_id": conversation.device_id, "bot": conversation.bot_handle, "bot_id": conversation.bot_id,
                "model": conversation.model, "closed": conversation.closed, "turns": conversation.records,
            }, ensure_ascii=False)

            def save():
                self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
                write_atomic(self.root / f"{conversation.id}.json", document)

            from core.runtime_work import land_step

            step, cancelled = await land_step(asyncio.to_thread(save))
            step.result()
            if cancelled:
                raise asyncio.CancelledError

    async def open(self, device_id: str, bot_handle: str = "main") -> str:
        async with self.lifecycle:
            return await self._open(device_id, bot_handle)

    async def target(self, bot_handle: str = "main"):
        from core.bots import bot_from_agent, list_bots_in, voice_target_refusal

        if not isinstance(bot_handle, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", bot_handle):
            raise TargetBotError("device_target_invalid")
        store = self.controller.vibe_agent_store
        if bot_handle == "main":
            agent = await asyncio.to_thread(store.get_main_bot_agent)
        else:
            def resolve_handle():
                # Use the canonical Bot catalog, without its recent-use sort:
                # that sort reads shared session activity, which voice excludes.
                with store.engine.connect() as conn:
                    return next((bot.agent for bot in list_bots_in(conn) if bot.handle == bot_handle), None)

            agent = await asyncio.to_thread(resolve_handle)
            if agent is None and await asyncio.to_thread(store.get, bot_handle) is not None:
                # Diagnostic only: an Agent name is never a fallback target.
                raise TargetBotError("device_target_not_bot")
        if agent is None:
            raise TargetBotError("device_target_missing")
        refusal = voice_target_refusal(agent)
        if refusal == "device_target_disabled":
            raise TargetBotError(refusal)
        bot = bot_from_agent(agent)
        if bot is None or bot.handle != bot_handle:
            raise TargetBotError("device_target_not_bot")
        if refusal is not None:
            raise TargetBotError(refusal)
        return bot

    async def _open(self, device_id: str, bot_handle: str) -> str:
        from core.bots import bot_display_name

        bot = await self.target(bot_handle)
        agent = bot.agent
        if not all(callable(getattr(getattr(self.controller, "model_hub_runtime", None), name, None))
                   for name in ("resolve_hop", "settle_turn", "retire_process_scope")):
            raise ValueError("device_chat_model_unavailable")
        # The single device process may have crashed. A fresh connection retires
        # its previous generation; it never adopts its transcript or pending work.
        if self.active is not None:
            await self._close(self.active.id)
        conversation = Conversation(str(uuid4()), device_id, agent.id, agent.model,
                                    bot.handle, bot_display_name(agent, "en") or bot.handle)
        try:
            await self._save(conversation)
        except asyncio.CancelledError:
            conversation.closed = True
            await self._save(conversation)
            raise
        self.active = conversation
        return conversation.id

    async def close_device(self, device_id: str) -> None:
        """Recover an open whose successful response the device process lost."""
        async with self.lifecycle:
            if self.active is not None and self.active.device_id == device_id:
                await self._close(self.active.id)

    async def close(self, conversation_id: str) -> None:
        async with self.lifecycle:
            await self._close(conversation_id)

    async def _close(self, conversation_id: str) -> None:
        conversation = self.active
        if conversation is None or conversation.id != identifier(conversation_id):
            return
        conversation.closed = True
        if conversation.task is not None and conversation.task is not asyncio.current_task():
            conversation.task.cancel()
            await asyncio.gather(conversation.task, return_exceptions=True)
        if conversation.realtime is not None:
            await conversation.realtime.close()
        for record in conversation.records:
            if record.get("playback_status") == "pending":
                record["playback_status"] = "interrupted"
            if record["status"] == "fallback_pending":
                record["status"] = "incomplete"
        await self._save(conversation)
        if self.active is conversation:
            self.active = None

    def history(self, conversation_id: str | None) -> dict:
        if conversation_id is None:
            return {"conversations": [path.stem for path in sorted(self.root.glob("*.json"))]}
        value = json.loads((self.root / f"{identifier(conversation_id)}.json").read_text())
        if (value.get("version"), value.get("policy")) not in {(1, LEGACY_POLICY), (2, POLICY)}:
            raise ValueError("device_chat_record_unsupported")
        return value

    def _begin(self, conversation_id, request_id, *, fallback=False):
        conversation = self.active
        identifier(conversation_id)
        identifier(request_id)
        if (conversation is None or conversation.id != conversation_id or conversation.closed
                or conversation.task is not None):
            raise ValueError("device_chat_not_active")
        previous = conversation.records[-1] if conversation.records else None
        if (fallback and previous and previous["request_id"] == request_id
                and previous["status"] == "fallback_pending"):
            record = previous
            record.update(status="pending", route="fallback", fallback=True)
        else:
            if request_id in conversation.seen or len(conversation.seen) >= 128:
                raise ValueError("device_chat_not_active")
            conversation.seen.add(request_id)
            record = {"request_id": request_id, "input": None, "status": "pending",
                      "route": "legacy" if fallback else "realtime", "handoff": False,
                      "post_response_handoff": False, "fallback": False, "vibey_output": None,
                      "segments": [], "spoken_transcript": None, "spoken_transcript_complete": False,
                      "confirmed_spoken_text": "", "playback_status": "pending"}
            conversation.records.append(record)
        conversation.task = asyncio.current_task()
        return conversation, record

    def fallback_record(self, conversation_id, request_id):
        conversation = self.active
        if (conversation is None or conversation.id != identifier(conversation_id) or conversation.closed
                or not conversation.records or conversation.records[-1]["request_id"] != identifier(request_id)
                or conversation.records[-1]["status"] != "fallback_pending"):
            raise ValueError("device_chat_not_active")
        return conversation, conversation.records[-1]

    async def transcribed(self, conversation_id, request_id, text):
        conversation, record = self.fallback_record(conversation_id, request_id)
        record.update(input=text, route="fallback", fallback=True)
        words = re.sub(r"[\s。！？,.!?，、…]", "", text)
        if not words or is_farewell(text):
            record.update(status="farewell" if words else "not_heard", output="",
                          playback_status="pending" if record["segments"] else "not_played")
        await self._save(conversation)

    async def start_fallback(self, conversation_id, request_id):
        conversation, record = self.fallback_record(conversation_id, request_id)
        record.update(route="fallback", fallback=True)
        await self._save(conversation)

    async def segment(self, request_id, event, emit, *, source="vibey"):
        conversation = self.active
        if conversation is None or not conversation.records or conversation.records[-1]["request_id"] != request_id:
            raise ValueError("device_chat_not_active")
        record = conversation.records[-1]
        segment_id = "s" + str(len(record["segments"]) + 1)
        record["segments"].append({"id": segment_id, "text": event["text"], "source": source})
        await self._save(conversation)
        await emit({**event, "segment_id": segment_id})

    async def device_control(self, conversation_id, request_id, text, output):
        if any(not isinstance(value, str) or not value.strip() or len(value) > 120 for value in (text, output)):
            raise ValueError("invalid_device_request")
        conversation, record = self._begin(conversation_id, request_id, fallback=True)
        try:
            segment_id = "s" + str(len(record["segments"]) + 1)
            record.update(input=text, output=output, route="device_control", status="completed")
            record["segments"].append({"id": segment_id, "text": output, "source": "device_control"})
            await self._save(conversation)
            return {"segment_id": segment_id}
        finally:
            conversation.task = None

    async def playback(self, conversation_id, request_id, segment_ids):
        conversation = self.active
        if (conversation is None or conversation.id != identifier(conversation_id) or conversation.closed
                or not conversation.records or conversation.records[-1]["request_id"] != identifier(request_id)):
            raise ValueError("device_chat_not_active")
        record = conversation.records[-1]
        known = [segment["id"] for segment in record["segments"]]
        if (not isinstance(segment_ids, list) or not segment_ids or len(segment_ids) > 64
                or any(not isinstance(value, str) or value not in known for value in segment_ids)
                or len(set(segment_ids)) != len(segment_ids)
                or segment_ids != [value for value in known if value in segment_ids]
                or record["playback_status"] != "pending"
                or record["status"] not in {"completed", "refused", "farewell", "not_heard", "fallback_pending"}):
            raise ValueError("invalid_device_request")
        record["played_segments"] = segment_ids
        realtime_ids = [segment["id"] for segment in record["segments"] if segment["source"] == "realtime"]
        realtime_played = any(identity in segment_ids for identity in realtime_ids)
        realtime_complete = (realtime_played and "realtime_transcript" in record
                             and all(identity in segment_ids for identity in realtime_ids))
        confirmed = ([record["realtime_transcript"]] if realtime_complete else []) + [
            segment["text"] for segment in record["segments"]
            if segment["id"] in segment_ids and segment["source"] != "realtime"
        ]
        record["confirmed_spoken_text"] = "".join(confirmed)
        record["spoken_transcript_complete"] = not realtime_played or realtime_complete
        record["spoken_transcript"] = record["confirmed_spoken_text"] if record["spoken_transcript_complete"] else None
        record["playback_status"] = "drained"
        if record["status"] == "fallback_pending":
            record["status"] = "incomplete"
        await self._save(conversation)

    async def voice_turn(self, conversation_id, request_id, audio, emit):
        from core.handlers.device_realtime import RealtimeSession
        from core.handlers.device_voice import MAX_AUDIO_BYTES, VoiceUpstreamFailure, stream_answer
        from vibe.i18n import t

        if not isinstance(audio, str) or len(audio) > MAX_AUDIO_BYTES * 4 // 3 + 4:
            raise ValueError("invalid_audio")
        wav = base64.b64decode(audio, validate=True)
        conversation, record = self._begin(conversation_id, request_id)
        consultation = None
        transition = ""

        async def bridge():
            nonlocal transition
            transition = t("device.consultVibey", getattr(self.controller.config, "language", "en"))
            await self.segment(request_id, {"event": "sentence", "text": transition,
                                           "at_ns": time.monotonic_ns()}, emit, source="transition")

        async def projected(event):
            if event["event"] == "sentence":
                await self.segment(request_id, event, emit)
            else:
                await emit(event)

        async def consult(question):
            async def generate(on_text):
                return await self._generate(conversation, str(uuid4()), question, on_text=on_text)
            try:
                record["vibey_output"] = await stream_answer(
                    self, {"conversation_id": conversation_id, "request_id": request_id, "text": question},
                    projected, generate=generate,
                )
            except ChatStreamInterrupted:
                raise
            except Exception:
                raise ConsultationFailed("device_chat_unavailable") from None

        async def response(value):
            nonlocal consultation
            record["realtime_transcript"] = value.transcript
            await emit({"event": "realtime_response", "at_ns": value.response_at_ns})
            if value.transcript:
                await emit({"event": "first_text", "at_ns": value.response_at_ns})
            if value.question is not None:
                record["handoff"] = True
                if not value.has_audio:
                    await bridge()
                consultation = asyncio.create_task(consult(value.question))

        async def audio_segment(wav, first_audio_at_ns):
            # A PCM boundary has no word alignment. Final transcript attribution
            # happens only when all corresponding segments are confirmed drained.
            await self.segment(request_id, {
                "event": "audio", "text": "", "audio": base64.b64encode(wav).decode("ascii"),
                "at_ns": first_audio_at_ns,
            }, emit, source="realtime")

        try:
            await self._save(conversation)
            if conversation.realtime is None:
                conversation.realtime = RealtimeSession(
                    self.controller.config,
                    f"You are {conversation.display_name[:80]}. Speak concise, natural Chinese. "
                    "This isolated voice conversation can only chat and suggest. "
                    "It cannot execute actions, access files, grant approval or use shared memory.",
                    cooldown=self.realtime_cooldown,
                )
            text, value = await conversation.realtime.turn(request_id, wav, response, audio_segment)
            record["input"] = text
            if value.question is None and re.search(r"(?i)(?<![a-z])vibey(?![a-z])", text):
                record.update(handoff=True, post_response_handoff=True)
                await bridge()
                consultation = asyncio.create_task(consult(text))
            if consultation is not None:
                await consultation
            if conversation.closed:
                raise ValueError("device_chat_closed")
            if record["vibey_output"]:
                conversation.realtime.save_context(request_id, record["vibey_output"], transition=transition)
            record.update(status="completed", output=record["vibey_output"] or value.transcript)
            conversation.messages.extend([("user", text), ("assistant", record["output"])])
            conversation.messages = conversation.messages[-16:]
            words = re.sub(r"[\s。！？,.!?，、…]", "", text)
            outcome = "farewell" if is_farewell(text) else "played" if words else "not_heard"
            return {"request_id": request_id, "outcome": outcome}
        except ConsultationFailed:
            record["status"] = "refused"
            if conversation.realtime is not None:
                await conversation.realtime.close()
            raise
        except asyncio.CancelledError:
            record["status"] = "fallback_pending"
            if conversation.realtime is not None:
                await conversation.realtime.close()
            raise
        except Exception as error:
            record["status"] = "fallback_pending"
            if conversation.realtime is not None:
                await conversation.realtime.close()
            if isinstance(error, VoiceUpstreamFailure):
                raise
            if isinstance(error, asyncio.TimeoutError):
                raise VoiceUpstreamFailure("timeout") from None
            if isinstance(error, OSError):
                raise VoiceUpstreamFailure("network") from None
            raise ValueError("device_realtime_unavailable") from None
        finally:
            if consultation is not None:
                consultation.cancel()
                await asyncio.gather(consultation, return_exceptions=True)
            try:
                await self._save(conversation)
            finally:
                conversation.task = None

    async def answer(self, conversation_id: str, request_id: str, text: str, *, on_text=None) -> str:
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError("invalid_device_text")
        conversation, record = self._begin(conversation_id, request_id, fallback=True)
        record["input"] = text
        try:
            await self._save(conversation)
            answer = await asyncio.wait_for(self._generate(conversation, request_id, text, on_text=on_text), 45)
            if conversation.closed:
                raise ValueError("device_chat_closed")
            record.update(status="completed", output=answer, vibey_output=answer)
            # Only plain text from this conversation is reused. No opaque/tool
            # history, filesystem instructions or shared Bot messages enter here.
            conversation.messages.extend([("user", text), ("assistant", answer)])
            conversation.messages = conversation.messages[-16:]
            return answer
        except (ToolsForbidden, ChatStreamInterrupted):
            raise
        except Exception:
            # Provider/config errors never expose credentials or response bodies.
            raise ValueError("device_chat_unavailable") from None
        finally:
            if record["status"] == "pending":
                record["status"] = "refused"
            try:
                await self._save(conversation)
            finally:
                conversation.task = None

    async def _generate(self, conversation: Conversation, request_id: str, text: str, *, on_text=None) -> str:
        from modules.agents.vibey.models import selection_from_hop
        from core.agent_core.messages import Origin

        hub = self.controller.model_hub_runtime
        scope = "device-chat:" + conversation.id
        turn_id = "device-chat:" + request_id
        adapter = None
        cancel = CancelToken()
        try:
            hop = await hub.resolve_hop(conversation.model, process_scope=scope, turn_id=turn_id)
            selection = selection_from_hop(hop)
            # Explicitly erase provider-native declarations as well as local tools.
            endpoint = replace(selection.endpoint, hosted_tools={})
            origin = Origin(endpoint.provider, endpoint.protocol, endpoint.model_id)
            messages = tuple(
                UserMessage((TextBlock(content),)) if role == "user" else
                AssistantMessage((TextBlock(content),), origin, "stop")
                for role, content in conversation.messages
            ) + (UserMessage((TextBlock(text),)),)
            request = ModelRequest(
                endpoint=endpoint, tools=(), messages=messages, max_tokens=512,
                system=(
                    f"You are {conversation.display_name}.\n"
                    "This is an isolated device conversation. Speak natural, concise Chinese, "
                    "give the answer first, and use one or two short complete sentences. "
                    "For casual conversation, simply chat without tools. "
                    "You can only converse and suggest; you cannot execute actions, access files, delegate, or grant approval. "
                    "For requests to do work, tell the user to send the specific task in signed-in Avibe Web. "
                    "Never claim that saying confirm here authorizes or performs an action."
                ),
            )
            adapter = create_adapter(endpoint.protocol, gateway=True)
            streamed_chars = 0
            async with aclosing(adapter.stream(request, cancel)) as events:
                async for event in events:
                    if isinstance(event, (ToolCallStart, ToolCallDelta)):
                        raise ToolsForbidden("device_chat_tools_forbidden")
                    if isinstance(event, ProviderError):
                        if (on_text is not None and streamed_chars and endpoint.protocol == "openai_responses"
                                and event.kind in {"interrupted", "network", "overloaded"}):
                            raise ChatStreamInterrupted("chat_interrupted")
                        raise ValueError("device_chat_response_refused")
                    if isinstance(event, TextDelta) and event.delta:
                        streamed_chars += len(event.delta)
                        if streamed_chars > 8000:
                            raise ValueError("invalid_device_answer")
                        if on_text is not None:
                            await on_text(event.delta)
                    if isinstance(event, Done):
                        message = event.message
                        if message.stop_reason == "tool_use" or any(
                            not isinstance(block, (TextBlock, ThinkingBlock)) for block in message.content
                        ):
                            raise ToolsForbidden("device_chat_tools_forbidden")
                        if message.stop_reason != "stop":
                            raise ValueError("device_chat_response_refused")
                        answer = "".join(block.text or "" for block in message.content if isinstance(block, TextBlock)).strip()
                        if not answer or len(answer) > 8000:
                            raise ValueError("invalid_device_answer")
                        return answer
            raise ValueError("missing_device_answer")
        finally:
            cancel.cancel()
            try:
                if adapter is not None:
                    await adapter.aclose()
            finally:
                try:
                    pending = hub.settle_turn(turn_id, settled_by=POLICY, ts=datetime.now(timezone.utc).isoformat())
                    if pending is not None:
                        await pending
                finally:
                    hub.retire_process_scope("vibey", scope, terminal_turn_id=turn_id)
