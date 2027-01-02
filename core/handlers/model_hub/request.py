"""Request metadata carried through the frozen EngineAdapter surface."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Final, Mapping

if TYPE_CHECKING:
    from .provenance import HopOrigin
    from .resolver import SourceRecoveryAnnotation

# Caller headers that cross from an agent CLI's request to the local engine.
# Protocol capability headers select request features. ``user-agent`` keeps
# the calling client's identity: the engine forwards it upstream, and some
# Anthropic-compatible gateways rewrite the system prompt of any request that
# does not identify as Claude Code. Without it the upstream sees Avibe's HTTP
# library instead of the agent. Credentials and all other headers stay local.
FORWARDED_CALLER_HEADERS: Final = frozenset(
    {
        "anthropic-beta",
        "anthropic-version",
        "openai-beta",
        "user-agent",
    }
)

# OpenCode names its conversation in ``X-Session-Id`` on every request to a provider that is not
# its own. OpenCode Go refuses a call without a session id, and its engine config
# maps this to the upstream header. The gateway retains it for OpenCode; the
# engine client admits it only for a selected Go source. Other backends drop it.
OPENCODE_SESSION_CALLER_HEADER: Final = "x-session-id"


def forwarded_caller_headers(backend: str) -> frozenset[str]:
    """Caller headers a ``backend``'s request may carry to the engine."""
    if backend == "opencode":
        return FORWARDED_CALLER_HEADERS | {OPENCODE_SESSION_CALLER_HEADER}
    return FORWARDED_CALLER_HEADERS


@dataclass
class VibeyStream:
    """One gateway POST, shared by every re-rendered hop, never sent upstream."""

    patient: bool = False
    last_source: str | None = None  # A single portable thread recovery; never a Source health change.
    early_cut: bool = False
    # Only a previously cut (Source, model) gets full patience on re-entry.
    cut_hops: set[tuple[str, str]] = field(default_factory=set)
    hops: list[dict[str, Any]] = field(default_factory=list)
    waiting_for: str = "free_slot"
    _source: str | None = None
    _attempt: int = 1
    _timer: asyncio.TimerHandle | None = field(default=None, repr=False, compare=False)

    def watch_first_byte(self, source_id: str | None) -> None:
        """One clock for the whole gateway POST, including engine startup and recovery waits."""
        self._source = source_id
        self._timer = asyncio.get_running_loop().call_later(60, self._warn)

    def select_hop(self, source_id: str) -> None:
        self._source = source_id
        self._attempt = len(self.hops) + 1
        self.waiting_for = "free_slot"

    def _warn(self) -> None:
        logging.getLogger(__name__).warning(
            "Vibey waiting 60s for first byte: source=%s attempt=%d waiting_for=%s",
            self._source or "unselected", self._attempt, self.waiting_for,
        )

    def stop_watching(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def headers(self) -> dict[str, str]:
        # Local gateway only. Never let diagnostics overflow a header or
        # publish a truncated chain whose last hop looks like the winner.
        if not self.hops or len(self.hops) > 64:
            return {}
        value = json.dumps(self.hops, separators=(',', ':'))
        return {'x-avibe-stream-hops': value} if len(value) <= 7168 else {}


@dataclass(frozen=True)
class OpeningTurn:
    """The exact Turn a gateway request belongs to, for what only its chat can tell."""

    # All are looked up only where a request is turned away: an ordinary one pays nothing.
    # The first two: a person's message may put one question to a resting Source.
    opened_at: Callable[[], float | None]  # ``provenance.turn_clock``
    began_by_person: Callable[[], Awaitable[bool | None]]
    # Of this backend and model: ``quota_continuations.failed_before``.
    failed_before: Callable[[str, str], Awaitable[datetime | None]]


class ModelHubRequest(dict[str, Any]):
    """Raw request body plus the protocol spoken by the local caller."""

    def __init__(
        self,
        payload: Mapping[str, Any],
        *,
        protocol: str,
        headers: Mapping[str, str] | None = None,
        primary_origin: HopOrigin | None = None,
        pinned_hop: tuple[str, str | None] | None = None,
        pin_identity_claim: Callable[[str, bool], bool] | None = None,
        buffer_responses: bool = False,
        source_probe: bool = False,
        speed: str | None = None,
        routing_effort: str | None = None,
        thread_calls: frozenset[tuple[str,str]] = frozenset(),
        plain_thread_recovery: bool = False,
        vibey_stream: VibeyStream | None = None,
        short_first_byte: bool = False,
        opening_turn: OpeningTurn | None = None,
        own_rests: dict[tuple[str, str], SourceRecoveryAnnotation] | None = None,
    ) -> None:
        super().__init__(payload)
        self.opening_turn = opening_turn
        # Where a Source refuses this request and answers others: a rest nobody else sees (``_refused_alone``).
        self.own_rests = {} if own_rests is None else own_rests
        self.vibey_stream = vibey_stream
        self.buffer_responses = buffer_responses  # gateway owns the uncommitted first stream
        self.protocol = protocol
        self.headers = dict(headers or {})
        # Launch snapshot, not wire JSON. Every retry compares against this
        # origin, even when resolution restarts after cooldown/config changes.
        self.primary_origin = primary_origin
        # The one (Source, model) a Vibey request carrying Source-specific hosted
        # content may be served by: no failover, no recovery wait, no rewrite.
        # A model of None matches no hop.
        self.pinned_hop = pinned_hop
        # Claims the pinned Source's identity digest for the request's turn at
        # final admission: ``(identity, continuation)`` -> whether native
        # content may go there under it. A turn's first claim binds the
        # identity; a continuation needs one already bound.
        self.pin_identity_claim = pin_identity_claim
        # The turn's processing tier: ``"fast"`` asks each attempt for its
        # vendor's fast tier where that exact hop offers one (fast_mode.py).
        self.source_probe = source_probe  # local-only; not part of the wire payload
        self.speed = speed
        self.routing_effort = routing_effort
        self.thread_calls = thread_calls
        self.plain_thread_recovery = plain_thread_recovery
        # Set by the resolver for one Google subscription hop that still has
        # another runnable Source of the same model behind it.
        self.short_first_byte = short_first_byte

    def with_payload(
        self,
        payload: Mapping[str, Any],
        *,
        short_first_byte: bool | None = None,
    ) -> "ModelHubRequest":
        """The same request metadata over another body."""

        return ModelHubRequest(
            payload, protocol=self.protocol, headers=self.headers,
            routing_effort=self.routing_effort,
            primary_origin=self.primary_origin, pinned_hop=self.pinned_hop,
            pin_identity_claim=self.pin_identity_claim, speed=self.speed, thread_calls=self.thread_calls,
            buffer_responses=self.buffer_responses, source_probe=self.source_probe,
            plain_thread_recovery=self.plain_thread_recovery, vibey_stream=self.vibey_stream,
            short_first_byte=self.short_first_byte if short_first_byte is None else short_first_byte,
            opening_turn=self.opening_turn, own_rests=self.own_rests,
        )


_OPAQUE_FIELDS = frozenset({"signature", "thoughtSignature", "thought_signature", "encrypted_content"})


def _plain_metadata(value: Any) -> Any:
    """Remove opaque fields only within protocol-owned extension metadata."""

    if isinstance(value, dict):
        return {key: _plain_metadata(item) for key, item in value.items() if key not in _OPAQUE_FIELDS}
    if isinstance(value, list):
        return [_plain_metadata(item) for item in value]
    return value


def _plain_history(value: Any, *, vibey_input: bool = False) -> Any:
    if isinstance(value, list):
        return [plain for item in value if (plain := _plain_history(item, vibey_input=vibey_input)) is not None]
    if not isinstance(value, dict):
        return value
    kind = value.get("type")
    if kind == "redacted_thinking":
        return None
    if kind == "thinking":
        text = value.get("thinking", value.get("text"))
        return {"type": "text", "text": text} if isinstance(text, str) and text else None
    if kind == "reasoning":
        # Vibey renders a content-only item for its primary, never as a fallback's assistant text.
        if vibey_input and set(value) == {"type", "content"}:
            return None
        # Responses summaries (and visible reasoning content) are readable
        # history, not portable reasoning items. Never replay their item ids.
        texts = [
            {"type": "output_text", "text": part["text"]}
            for field in ("summary", "content")
            for part in (value.get(field) if isinstance(value.get(field), list) else [])
            if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"]
            and not (vibey_input and part.get("type") == "reasoning_text")
        ]
        return {"role": "assistant", "content": texts} if texts else None
    plain = {key: item for key, item in value.items() if key not in _OPAQUE_FIELDS}
    if "functionCall" in value and "thoughtSignature" in value:
        # Gemini 3+ refuses a current-turn call without a signature, and this account's cannot go to another:
        # Google's documented stand-in takes its place, as the engine's Chat translation always wrote.
        from core.agent_core.ai.google import DUMMY_THOUGHT_SIGNATURE

        plain["thoughtSignature"] = DUMMY_THOUGHT_SIGNATURE
    if plain.get("thought") is True:
        # Gemini's readable thought text is ordinary history across origins.
        plain.pop("thought")
    for field in ("content", "parts", "tool_calls"):
        if field in plain:
            plain[field] = _plain_history(plain[field])
    if "extra_content" in plain:
        plain["extra_content"] = _plain_metadata(plain["extra_content"])
    if plain.get("role") == "assistant" and plain.get("content") == [] and not plain.get("tool_calls"):
        # A redacted-only assistant turn has no portable content. Leaving an
        # empty message behind would make an otherwise valid history invalid.
        return None
    # Tool input/arguments/results, schemas, and arbitrary user data are not
    # protocol blocks: a user field named "signature" there must survive.
    return plain


def without_opaque_history(request: Mapping[str, Any]) -> Mapping[str, Any]:
    """Copy a request's history for an unverified/different Vibey hop origin."""

    payload = dict(request)
    for field in ("messages", "input", "contents"):
        if field in payload:
            payload[field] = _plain_history(
                payload[field], vibey_input=field == "input" and isinstance(request, ModelHubRequest),
            )
    if isinstance(request, ModelHubRequest):
        return request.with_payload(payload)
    return payload


# Gemini's generateContent declares a server-side tool as a keyed object (``{"googleSearch": {}}``); the overlay
# names it by the type Google's typed tools give it (``vibey-gemini-native.md`` §4).
GOOGLE_NATIVE_TOOL_TYPES: Final[Mapping[str, str]] = {"googleSearch": "google_search"}


def declared_tool_types(request: Mapping[str, Any]) -> frozenset[str]:
    """The ``type`` of every tool the request declares, a Gemini keyed tool by its overlay type."""

    tools = request.get("tools")
    if not isinstance(tools, list):
        return frozenset()
    return frozenset(
        kind for tool in tools if isinstance(tool, Mapping) and isinstance(kind := tool.get("type"), str)
    ) | frozenset(
        kind for tool in tools if isinstance(tool, Mapping)
        for key, kind in GOOGLE_NATIVE_TOOL_TYPES.items() if key in tool
    )


def replays_history_items(request: Mapping[str, Any], kinds: frozenset[str]) -> bool:
    """Whether the request's history carries an item of one of these ``type`` values, at any depth."""

    pending: list[Any] = [request.get("messages", request.get("input"))]
    while pending:
        value = pending.pop()
        if isinstance(value, Mapping):
            if value.get("type") in kinds:
                return True
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return False
