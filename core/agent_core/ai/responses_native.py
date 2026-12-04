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

from core.handlers.model_hub.native_error import ReceivedUpstreamError

from ._common import CONNECT_TIMEOUT_S, PROVIDER_SILENCE_TIMEOUT_S, _await_network, _unique_json_object, close_opening, resolve_served_origin, upload_receipt
from .provider import Done, ProviderError
from .responses_history import HistoryWitness, RecoveryWindow, DeltaOutcome
from .sse import SSEEvent, DEFAULT_MAX_PENDING_LINE_SIZE


@dataclass(repr=False)
class Parent:
    route: tuple
    ref: dict
    history: HistoryWitness


# Across short-lived per-run adapters. Claim atomically, compare-and-swap on terminal. No sockets or grants retained.
_parents: OrderedDict = OrderedDict()


def claim(session):
    old = _parents.pop(session, None)
    token = object()
    _parents[session] = token
    while len(_parents) > 256:
        _parents.popitem(last=False)
    return token, old if isinstance(old, Parent) else None


def forget(session):
    _parents.pop(session, None)


def admitted(req, wire):
    ep = req.endpoint
    url = urlsplit(ep.base_url)
    return (
        ep.via_hub
        and ep.native_responses_grant
        and url.scheme in ("http", "https")
        and url.hostname in ("127.0.0.1", "::1")
        and not url.username
        and not url.password
        and ep.source_id
        and ep.source_identity
        and not ep.portable
        and all(t.get("type") == "function" for t in wire.body.get("tools", []))
        and not any(k.lower().startswith("x-avibe-pin") for k in wire.headers)
    )


class FullHTTPHandback(Exception):
    """A clean terminal offered one full HTTP attempt for this same live Turn."""

    def __init__(self, marker: str):
        super().__init__()
        self.marker = marker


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
    if (not seen and kind == "not_sent" and disposition.get("require_fresh_grant") is True
            and set(disposition) == {"disposition", "require_fresh_grant", "http_handback"}):
        marker = disposition["http_handback"]
        if not isinstance(marker, str) or len(marker) != 32 or any(c not in "0123456789abcdef" for c in marker):
            raise ValueError
        attempt["outcome"] = kind
        raise FullHTTPHandback(marker)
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
    if set(disposition) != {"disposition", "parent", "frame_bytes"} or kind != "committed" or terminal is None:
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
    attempt.update(outcome="committed", engine_create_bytes=n)
    yield SSEEvent(json.dumps(terminal, ensure_ascii=False))


async def drive(client, req, wire, cancel, assembler, translate, render_reply, resolver):
    obs, full, ep = req.thread_observation, wire.body, req.endpoint
    session = obs.session_id
    owner, prev = claim(session)
    route = (ep.base_url, ep.model_id, ep.source_id, ep.source_identity, obs.carry_projection)
    try:
        offset = (
            await asyncio.to_thread(prev.history.append_offset, full)
            if prev and prev.route == route and not obs.ordinary_retry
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
            else "history_changed"
        )
        window = RecoveryWindow()
        while not cancel.cancelled:
            body = {**full, "input": full["input"][offset:]} if parent else full
            packet = await _await_network(
                asyncio.to_thread(
                    client.build_request,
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
                            if e.message.stop_reason in ("stop", "tool_use") and not e.message.hosted_call_unretained:
                                witness = await asyncio.to_thread(HistoryWitness.record, full, render_reply(e.message))
                                if witness and _parents.get(session) is owner and not cancel.cancelled:
                                    _parents[session] = Parent(route, receipt, witness)
                            yield e
                            return
                        if isinstance(e, ProviderError):
                            raise ValueError
                        window.seal()
                        yield e
                raise ValueError
            except UpstreamAnswered as received:
                error = received.error
                classified = assembler.error(error.message, code=error.code, status=error.status or None)
                # Even a 429 or 503 is evidence of a write, not permission to replay or resume it.
                yield replace(classified, message=error.message, retryable=False, continuable=False)
                return
            except FullHTTPHandback:
                if not cancel.cancelled and _parents.get(session) is owner and reason != "parent_rejected":
                    raise
                yield (assembler.aborted(cancel.reason) if cancel.cancelled else
                       assembler.error("Native Responses request was not admitted", kind="invalid_request"))
                return
            except Rejected as reject:
                if (reject.outcome is not DeltaOutcome.PARENT_REJECTED
                        or not window.finish(reject.outcome, was_delta=parent is not None, same_route=not reject.fresh)
                        or _parents.get(session) is not owner or cancel.cancelled):
                    # An unmarked refusal (stale grant or concurrent owner) is never replay permission.
                    yield (assembler.aborted(cancel.reason) if cancel.cancelled else
                           assembler.error("Native Responses request was not admitted", kind="invalid_request"))
                    return
                parent = None
                reason = attempt["outcome"]
            finally:
                await close_opening(opening)
        yield assembler.aborted(cancel.reason)
    except FullHTTPHandback:
        raise
    except Exception:
        # No automatic replay, even if a disconnect ordinarily looks transient. No peer text or IDs in receipts.
        yield (
            assembler.aborted(cancel.reason)
            if cancel.cancelled
            else assembler.error("Native Responses delivery could not be confirmed", kind="invalid_request")
        )
    finally:
        if _parents.get(session) is owner:
            forget(session)
