"""Vibey → authenticated turn gateway. Never negotiate or infer the engine contract here."""

from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict
from contextlib import aclosing
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

import httpx

from core.agent_core.messages import AssistantMessage
from core.handlers.model_hub.native_content import PARENT_KEPT_SECONDS, classify, pin_headers
from core.handlers.model_hub.native_error import ReceivedUpstreamError

from ._common import (
    CONNECT_TIMEOUT_S, PROVIDER_SILENCE_TIMEOUT_S, _await_network, _partial_with_error, _unique_json_object, close_opening,
    resolve_served_origin, upload_receipt,
)
from .provider import Done, ProviderError
from .responses_history import HistoryWitness, RecoveryWindow, DeltaOutcome
from .sse import SSEEvent, DEFAULT_MAX_PENDING_LINE_SIZE
from .wire_json import build_request


@dataclass(repr=False)
class Parent:
    route: tuple
    ref: dict
    history: HistoryWitness
    until: float  # The gateway gives its connection up then.


# Across short-lived per-run adapters. Claim atomically, compare-and-swap on terminal. No sockets or grants retained.
_parents: OrderedDict = OrderedDict()
# Denial only: a committed result the gateway could not make a reusable parent, or an answer that was lost.
_HTTP_NEXT = object()


def claim(session):
    old = _parents.pop(session, None)
    token = object()
    _parents[session] = token
    while len(_parents) > 256:
        _parents.popitem(last=False)
    return token, old if isinstance(old, Parent) else None


def forget(session):
    _parents.pop(session, None)


def ineligible(req, wire):
    ep = req.endpoint
    url = urlsplit(ep.base_url)
    content = classify(wire.body, pin_headers(wire.headers), ep.source_id)
    prior = req.thread_observation and _parents.get(req.thread_observation.session_id) is _HTTP_NEXT
    # Inspect canonical history as well as the complete HTTP rendering, before slicing any suffix. The
    # transformer may already have rendered an opaque item portably; that is not native replay evidence.
    # What a finished search left behind is in the rendering, and judged there. One whose record was not kept is not.
    lost = any(isinstance(m, AssistantMessage) and m.hosted_call_unretained for m in req.messages)
    return tuple(bit for bit, failed in (
        ('not_hub', not ep.via_hub), ('no_grant', not ep.native_responses_grant),
        ('scheme', url.scheme not in ('http', 'https')), ('non_loopback', url.hostname not in ('127.0.0.1', '::1')),
        ('url_userinfo', url.username is not None or url.password is not None), ('missing_source', not ep.source_id),
        ('missing_identity', not ep.source_identity), ('portable', ep.portable),
        ('hosted_history', lost), ('unreusable_parent', prior),
    ) if failed) + content.refusals


class FullHTTPHandback(Exception):
    """Nobody has begun an answer: this same live Turn sends the request once in full, over HTTP.

    ``reason``: ``not_sent``, or ``not_begun`` when the provider never began an answer to the write. ``marker`` is the
    gateway's own offer; without one it goes out like the request of a step that had no grant.
    """

    def __init__(self, marker: str | None, reason: str):
        super().__init__()
        self.marker, self.reason = marker, reason


class UpstreamAnswered(Exception):
    def __init__(self, error: ReceivedUpstreamError):
        self.error = error


class Rejected(Exception):
    def __init__(self, outcome, fresh):
        self.outcome, self.fresh = outcome, fresh


async def records(response, cancel):
    """Bound partial lines and preserve exact line/EOF order. Never retain a whole stream."""
    buf = bytearray()
    chunks = response.aiter_bytes().__aiter__()
    while not cancel.cancelled:
        chunk = await _await_network(anext(chunks, b""), cancel, timeout_s=PROVIDER_SILENCE_TIMEOUT_S)
        if not chunk:
            if buf or cancel.cancelled:
                raise ValueError
            return
        for i, part in enumerate(chunk.split(b"\n")):
            if i:
                row = json.loads(bytes(buf).decode("utf8"), object_pairs_hook=_unique_json_object)
                if type(row) is not dict:
                    raise ValueError
                buf.clear()
                yield row
            if len(buf) + len(part) > DEFAULT_MAX_PENDING_LINE_SIZE:
                raise ValueError
            buf.extend(part)
    raise ValueError


async def events(response, cancel, attempt, ref, receipt, assembler, req, resolver):
    terminal = disposition = None
    seen = False
    origin = await resolve_served_origin(req.endpoint, response.headers, resolver, gateway=True, cancel=cancel)
    async with aclosing(records(response, cancel)) as rows:
        async for row in rows:
            if disposition is not None:
                raise ValueError
            if set(row) != {"event"}:
                disposition = row
                continue
            if (
                terminal is not None
                or origin is None
                or not origin.verified
                or origin.source_id != req.endpoint.source_id
                or not origin.source_identity
            ):
                raise ValueError
            assembler.set_origin(origin.origin, True, origin.source_id, origin.source_identity)
            event = row["event"]
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise ValueError
            seen = True
            if event["type"] == "response.completed":
                terminal = event
            else:
                if event["type"] in ("response.done", "response.failed", "response.incomplete", "error"):
                    raise ValueError
                yield SSEEvent(json.dumps(event, ensure_ascii=False))
    disposition = disposition or {}
    kind = disposition.get("disposition")
    if kind == "upstream_error":
        if (set(disposition) != {"disposition", "status", "code", "message"} or terminal is not None
                or origin is None or not origin.verified or origin.source_id != req.endpoint.source_id
                or origin.source_identity != req.endpoint.source_identity):
            raise ValueError
        error = ReceivedUpstreamError.read(disposition)
        attempt["outcome"] = kind
        raise UpstreamAnswered(error)
    if (not seen and kind in ("not_sent", "not_begun") and disposition.get("require_fresh_grant") is True
            and set(disposition) == {"disposition", "require_fresh_grant", "http_handback"}):
        marker = disposition["http_handback"]
        if not isinstance(marker, str) or len(marker) != 32 or any(c not in "0123456789abcdef" for c in marker):
            raise ValueError
        attempt["outcome"] = kind
        raise FullHTTPHandback(marker, kind)
    if (
        not seen
        and kind in ("not_sent", "parent_rejected")
        and disposition.keys() <= {"disposition", "require_fresh_grant"}
    ):
        fresh = disposition.get("require_fresh_grant", False)
        if type(fresh) is not bool:
            raise ValueError
        attempt["outcome"] = kind
        raise Rejected(DeltaOutcome.NOT_SENT if kind == "not_sent" else DeltaOutcome.PARENT_REJECTED, fresh)
    no_parent = disposition.get('reusable') is False
    expected = {'disposition', 'parent', 'frame_bytes'} | ({'reusable'} if no_parent else set())
    if set(disposition) != expected or kind != "committed" or terminal is None:
        raise ValueError
    parent, n = disposition["parent"], disposition["frame_bytes"]
    if (
        type(parent) is not dict
        or set(parent) != {"association", "response"}
        or not all(isinstance(v, str) and 0 < len(v) <= 1024 for v in parent.values())
        or type(n) is not int
        or not 0 < n <= 64 << 20
        or terminal["response"].get("status") != "completed"
        or terminal["response"].get("id") != parent["response"]
        or ref
        and (ref["association"] != parent["association"] or ref["response"] == parent["response"])
    ):
        raise ValueError
    receipt.update(parent)
    if no_parent:
        receipt['reusable'] = False
    attempt.update(outcome="committed", engine_create_bytes=n)
    yield SSEEvent(json.dumps(terminal, ensure_ascii=False))


async def drive(client, req, wire, cancel, assembler, translate, render_reply, resolver):
    obs, full, ep = req.thread_observation, wire.body, req.endpoint
    session = obs.session_id
    owner, prev = claim(session)
    route = (ep.base_url, ep.model_id, ep.source_id, ep.source_identity, obs.carry_projection)
    try:
        # Asked for a parent it has given up, the gateway costs the whole conversation over HTTP, and once more for the
        # new connection after it.
        rested = prev is not None and time.monotonic() >= prev.until
        offset = (
            await asyncio.to_thread(prev.history.append_offset, full)
            if prev and prev.route == route and not rested and not obs.ordinary_retry
            else None
        )
        parent = prev.ref if offset is not None else None
        reason = (
            "exact_append"
            if parent
            else "ordinary_retry"
            if obs.ordinary_retry
            else "no_parent"
            if not prev
            else "route_changed"
            if prev.route != route
            else "parent_rested"
            if rested
            else "history_changed"
        )
        window = RecoveryWindow()
        while not cancel.cancelled:
            body = {**full, "input": full["input"][offset:]} if parent else full
            packet = await _await_network(
                asyncio.to_thread(
                    build_request, client.build_request,
                    "POST",
                    wire.url + "/native",
                    headers={**wire.headers, "x-avibe-responses-grant": ep.native_responses_grant},
                    timeout=httpx.Timeout(None, connect=CONNECT_TIMEOUT_S),
                    json={"parent": parent, "request": body},
                ),
                cancel,
            )
            if packet is None or cancel.cancelled:
                break
            if req.image_trial and req.image_trial.body and req.image_trial.body.over(len(packet.content)):
                yield ProviderError("overflow", "request_too_large", False, oversized_bytes=len(packet.content))
                return
            attempt = {
                "mode": "continue" if parent else "recovery" if offset is not None or obs.ordinary_retry else "create",
                "reason": reason,
                "input_items": len(body["input"]),
                "client_body_bytes": len(packet.content),
                "engine_create_bytes": None,
                "outcome": "unknown",
            }
            obs.attempts.append(attempt)
            receipt = {}
            sent_at_us = time.time_ns() // 1000
            opening = asyncio.create_task(client.send(packet, stream=True, follow_redirects=False))
            try:
                if req.on_upload is not None:
                    await req.on_upload()
                resp = await _await_network(opening, cancel)
                if resp is None:
                    break
                if (
                    resp.status_code != 200
                    or resp.headers.get("content-type", "").split(";")[0].strip() != "application/x-ndjson"
                ):
                    raise ValueError
                async with (
                    aclosing(events(resp, cancel, attempt, parent, receipt, assembler, req, resolver)) as stream,
                    aclosing(translate(stream)) as translated,
                ):
                    async for e in translated:
                        if isinstance(e, Done):
                            if not receipt or cancel.cancelled:
                                raise ValueError
                            if req.successful_wires is not None:
                                # A clean commit matched this endpoint's verified served origin before Done.
                                req.successful_wires.append(
                                    upload_receipt(
                                        len(packet.content),
                                        sent_at_us,
                                        ep.source_id,
                                        resp.headers,
                                        gateway=True,
                                        custom_resolver=resolver is not None,
                                    )
                                )
                            if receipt.get('reusable') is False or e.message.hosted_summary or e.message.hosted_call_unretained:
                                if _parents.get(session) is owner:
                                    _parents[session] = _HTTP_NEXT
                            elif e.message.stop_reason in ("stop", "tool_use"):
                                witness = await asyncio.to_thread(HistoryWitness.record, full, render_reply(e.message))
                                if witness and _parents.get(session) is owner and not cancel.cancelled:
                                    _parents[session] = Parent(route, receipt, witness, time.monotonic() + PARENT_KEPT_SECONDS)
                            yield e
                            return
                        if isinstance(e, ProviderError):
                            raise ValueError
                        window.seal()
                        yield e
                raise ValueError
            except UpstreamAnswered as received:
                # As after an error inside an ordinary stream: its kind decides whether the Turn asks again, over HTTP.
                error = received.error
                if _parents.get(session) is owner:
                    _parents[session] = _HTTP_NEXT
                # What an incomplete answer means (its length, a filter) only the ordinary road tells.
                kind = "network" if error.code == "incomplete" else None
                yield _partial_with_error(replace(
                    assembler.error(error.message, kind=kind, code=error.code, status=error.status or None),
                    message=error.message,
                ))
                return
            except FullHTTPHandback:
                # HTTP is the last send. No answer has begun, whether the parent was forgotten before or not.
                if cancel.cancelled or _parents.get(session) is not owner:
                    raise ValueError from None
                raise
            except Rejected as reject:
                if reject.outcome is DeltaOutcome.NOT_SENT and reject.fresh and not cancel.cancelled and _parents.get(session) is owner:
                    # The grant is stale and nothing was sent. A step has its grant before it composes its request, and a
                    # compaction in between asks for grants of its own, for minutes.
                    raise FullHTTPHandback(None, "not_sent") from None
                if (reject.outcome is not DeltaOutcome.PARENT_REJECTED
                        or not window.finish(reject.outcome, was_delta=parent is not None, same_route=not reject.fresh)
                        or _parents.get(session) is not owner or cancel.cancelled):
                    # Perhaps an earlier request of this Session is still ending. Never sent again here: it was not
                    # answered, and like after a lost answer the Turn asks again, over HTTP.
                    raise ValueError from None
                parent = None
                reason = attempt["outcome"]
            finally:
                await close_opening(opening)
        yield assembler.aborted(cancel.reason)
    except FullHTTPHandback:
        raise
    except Exception:
        # A lost answer is what a dropped ordinary stream is: no tool of it has run, and the Turn asks again, over
        # HTTP. No peer text or IDs in receipts.
        if not cancel.cancelled and _parents.get(session) is owner:
            _parents[session] = _HTTP_NEXT
        yield (
            assembler.aborted(cancel.reason)
            if cancel.cancelled
            else _partial_with_error(assembler.error("Native Responses delivery could not be confirmed", kind="network"))
        )
    finally:
        if _parents.get(session) is owner:
            forget(session)
