"""Read-only side requests on a confirmed parent upload. No Turn or gateway credentials retained."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import aclosing
from dataclasses import dataclass, field, replace
import hashlib
import json
from time import monotonic
from typing import Callable, Literal
import weakref

import httpx

from core.agent_core.agent.side_question import Guards, Rejected
from core.agent_core.ai._common import hosted_start
from core.agent_core.ai.provider import Done, ModelRequest, ProviderError
from core.agent_core.ai.registry import create_adapter
from core.agent_core.cancel import CancelToken
from core.handlers.model_hub.provenance import HopOrigin
from core.handlers.model_hub.request import ModelHubRequest, forwarded_caller_headers


@dataclass(frozen=True)
class Prefix:
    request: ModelRequest  # Adapter settings only. The rendered input is in wire.
    wire: bytes
    address: bytes
    context_seq: int
    projection: str
    model: str
    input_tokens: int | None = None
    captured_at: float = field(default_factory=lambda: monotonic(), compare=False)


_IDLE_TTL_SECONDS = 900.0
_MAX_SESSIONS = 256
_MAX_REQUEST_BYTES = 32 * 1024**2
_MAX_TOTAL_BYTES = 128 * 1024**2


@dataclass(frozen=True)
class TooLarge:
    size_bytes: int
    cap_bytes: int


CaptureMiss = TooLarge | Literal['source_changed', 'evicted']


class SentRequests:
    """Controller-local, bounded by bytes AND Session count. No second serialization or disk write."""

    def __init__(self):
        self.latest: OrderedDict[str, Prefix] = OrderedDict()
        # Bound misses separately so a refused upload never evicts a usable prefix.
        self.misses: OrderedDict[str, CaptureMiss] = OrderedDict()
        self.size = 0

    def prune_expired(self, now: float | None = None) -> int:
        # Re-uploads move to the tail; reads and late usage never renew a wire.
        cutoff = (monotonic() if now is None else now) - _IDLE_TTL_SECONDS
        before = len(self.latest)
        while self.latest:
            sid, prefix = next(iter(self.latest.items()))
            if prefix.captured_at > cutoff:
                break
            self._discard(sid, 'evicted')
        return before - len(self.latest)

    def get(self, sid: str) -> Prefix | None:
        self.prune_expired()
        return self.latest.get(sid)

    def forget(self, sid: str) -> None:
        self.misses.pop(sid, None)
        if old := self.latest.pop(sid, None):
            self.size -= len(old.wire)

    def _discard(self, sid: str, reason: CaptureMiss) -> None:
        self.forget(sid)
        self.misses[sid] = reason
        if len(self.misses) > _MAX_SESSIONS:
            self.misses.popitem(last=False)

    def capture(self, sid: str, model: str, request: ModelRequest, seq: int, projection: str) -> tuple[Callable, Callable]:
        self.prune_expired()
        ep = request.endpoint
        captured: weakref.ReferenceType[Prefix] | None = None

        async def uploaded(body: bytes, source: str | None) -> None:
            nonlocal captured
            if not source or source != ep.source_id or not ep.source_identity:
                self._discard(sid, 'source_changed')
                return
            if len(body) > _MAX_REQUEST_BYTES:
                self._discard(sid, TooLarge(len(body), _MAX_REQUEST_BYTES))
                return
            address = (await asyncio.to_thread(hashlib.sha256, body)).digest()
            if (old := self.get(sid)) and old.address == address:
                body = old.wire
            self.forget(sid)
            endpoint = replace(ep, request_headers={}, token='unbound', base_url='http://side.invalid',
                               native_responses_grant=None, native_responses_refusal=None)
            tail = replace(request, endpoint=endpoint, system='', tools=(), messages=(), cache='none',
                           thread_observation=None, successful_wires=None, on_upload=None)
            self.latest[sid] = prefix = Prefix(tail, body, address, seq, projection, model)
            captured = weakref.ref(prefix)  # A lingering usage callback must not pin evicted wire.
            self.size += len(body)
            while len(self.latest) > _MAX_SESSIONS or self.size > _MAX_TOTAL_BYTES:
                self._discard(next(iter(self.latest)), 'evicted')

        def measured(input_tokens: int) -> None:
            # Parent usage arrives after the upload, possibly after eviction or reset.
            if captured is not None and (prefix := captured()) is not None and self.get(sid) is prefix:
                self.latest[sid] = replace(prefix, input_tokens=input_tokens)

        return uploaded, measured


def _append(parent: bytes, tail: bytes, protocol: str, guards: Guards) -> dict:
    body, extra = json.loads(parent), json.loads(tail)
    key = {'openai_responses': 'input', 'google': 'contents'}.get(protocol, 'messages')
    if 'thread' in body or 'previous_response_id' in body or not body.get(key):
        raise Rejected('stale_request')
    # The adapter renders only the new messages. Preserve the original history, including cache
    # breakpoints, image bytes, opaque blocks and the leading developer/system message.
    added = extra[key]
    if protocol == 'openai_chat' and added and added[0] == {'role': 'system', 'content': ''}:
        added = added[1:]
    body[key].extend(added)
    if not guards.lock_prefix:
        body.pop('tools', None)
        body.pop('tool_choice', None)
    if guards.disable_tools and body.get('tools'):
        body['tool_choice'] = {'type': 'none'} if protocol == 'anthropic' else 'none'
    return body


class _Body(httpx.AsyncByteStream):
    def __init__(self, service, resolved):
        self.service = service
        self.resolved = resolved

    async def __aiter__(self):
        async for chunk in self.resolved.handle.stream:
            yield chunk

    async def aclose(self):
        if not self.resolved:
            return
        result, self.resolved = self.resolved, None
        handle = result.handle
        await handle.close_stream()
        outcome = await handle.outcome() if handle.outcome_available else None
        await self.service._meter_call(source_id=result.source_id, model_id=result.model_id,
                                       observed=handle.observed, outcome=outcome)
        await self.service.settle_handle_outcome(
            result, outcome, termination_origin='upstream_terminal' if outcome else 'downstream_cancel',
            record_attempt=lambda *_: None,
        )


# Only route ids, never a request or credential. Survives settings toggles until process exit.
_no_tool_misses: set[tuple[str, str]] = set()


class SideTransport(httpx.AsyncBaseTransport):
    """Adapter codec, but direct to Hub admission: no gateway Turn, buffered replay or recovery walk."""

    def __init__(self, service, prefix: Prefix):
        self.service = service
        self.prefix = prefix
        self.admitted = False
        self.attempted = False
        self.cut = False
        self.guards = Guards()
        self.choice_sent = False

    def _admitted(self, *_):
        self.admitted = True

    def _cut(self):
        self.cut = True
        raise Rejected('vendor_cut')

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.attempted:
            raise Rejected('model', 'refused')  # No adapter-internal retry, continuation or portable repair.
        self.attempted = True
        ep = self.prefix.request.endpoint
        payload = await asyncio.to_thread(_append, self.prefix.wire, request.content, ep.protocol, self.guards)
        self.choice_sent = self.guards.disable_tools and bool(payload.get('tools'))
        origin = HopOrigin(ep.provider, ep.protocol, ep.model_id, ep.source_id, ep.source_identity)
        result = await self.service.resolve(
            backend='vibey', model_id=self.prefix.model, stream=True, supply_channel='hub',
            attempt_observer=self._admitted,
            request=ModelHubRequest(
                payload, protocol=ep.protocol, primary_origin=origin, pinned_hop=(ep.source_id, ep.model_id),
                pin_identity_claim=lambda identity, continuation: not continuation and identity == ep.source_identity,
                routing_effort=self.prefix.request.reasoning_effort, single_attempt=True,
                headers={k: v for k, v in request.headers.items() if k in forwarded_caller_headers('vibey')},
            ),
        )
        if result.outcome is not None or not result.handle or result.handle.stream is None:
            raise Rejected('model', 'refused')
        return httpx.Response(200, headers={**origin.response_headers(), 'content-type': 'text/event-stream'},
                              stream=_Body(self.service, result))

    async def send(self, tail: tuple, guards: Guards):
        self.attempted = False
        self.choice_sent = False
        ep = self.prefix.request.endpoint
        route = (ep.source_id, ep.model_id)
        self.guards = replace(guards, disable_tools=False) if route in _no_tool_misses else guards
        request = replace(self.prefix.request, messages=tail)
        token = hosted_start.set(self._cut if guards.cut_hosted else None)
        try:
            async with httpx.AsyncClient(transport=self, trust_env=False) as client:
                adapter = create_adapter(request.endpoint.protocol, client=client, gateway=True)
                async with aclosing(adapter.stream(request, CancelToken())) as stream:
                    async for event in stream:
                        if self.cut:
                            break
                        if isinstance(event, Done):
                            # Compare just the first send, not usage inflated by a tool refusal.
                            # Missing most of the parent is a conservative signal, not proof
                            # of causation: expiry can disable this optional guard too.
                            usage = event.message.usage
                            if (self.choice_sent and len(tail) == 1 and usage is not None and self.prefix.input_tokens
                                    and 2 * usage.cache_read_tokens < self.prefix.input_tokens):
                                _no_tool_misses.add(route)
                            return event.message
                        if isinstance(event, ProviderError):
                            break
        finally:
            hosted_start.reset(token)
        if self.cut:
            raise Rejected('vendor_cut')
        raise Rejected('model', 'refused')
