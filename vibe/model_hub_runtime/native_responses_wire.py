"""Strict engine-only Responses control stream. Provider data is nested and can never acknowledge a write."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from websockets.asyncio.client import connect

from websockets.exceptions import WebSocketException

from core.handlers.model_hub.async_owner import run_owned_in_thread
from core.handlers.model_hub.native_error import ReceivedUpstreamError
from core.handlers.model_hub.responses_sockets import (
    AmbiguousWrite, CommittedResponse, NATIVE_PROTOCOL, NotSent, PROVIDER_SILENCE_TIMEOUT_S,
)


class _NoRedirect(connect):
    def process_redirect(self, exc):
        return exc


_QUIET = logging.Logger("native-responses-transport", level=logging.CRITICAL + 1)
_QUIET.propagate = False


async def dial(route):
    # This is the same local OS-user trust boundary, listener and token as EngineClient.
    # Never let a redirect or ambient proxy choose a second recipient for the token.
    try:
        uri = urlsplit(route.connection.base_url)
        if (
            uri.scheme != "http"
            or uri.netloc != f"127.0.0.1:{uri.port}"
            or not uri.port
            or uri.path
            or uri.query
            or uri.fragment
        ):
            raise NotSent
        return await _NoRedirect(
            f"ws://{uri.netloc}/v1/responses",
            subprotocols=[NATIVE_PROTOCOL],
            additional_headers={
                "Authorization": "Bearer " + route.connection.gateway_token,
                "X-Responses-Prefix": route.prefix,
                "X-Responses-Model": route.routed_model,
            },
            proxy=None,
            compression=None,
            logger=_QUIET,
            open_timeout=4,
            close_timeout=1,
            # The library would ping and hang up after 20 seconds without an answer, also when it is we who stand still
            # and do not read it. An engine that is gone closes the line; one that is silent has its own bound.
            ping_interval=None,
            max_queue=2,
            max_size=16 << 20,
        )
    except (WebSocketException, OSError, ValueError, asyncio.TimeoutError):
        raise NotSent from None


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


async def decode(raw):
    if not isinstance(raw, str):
        raise ValueError
    obj = await run_owned_in_thread(lambda: json.loads(raw, object_pairs_hook=_object))
    if not isinstance(obj, dict):
        raise ValueError
    return obj


@dataclass(frozen=True, repr=False)
class Ready:
    generation: str
    auth_index: str
    registration_epoch: int
    credential_version: int
    model: str

    @classmethod
    def read(cls, frame, model):
        keys = ("generation", "auth_index", "registration_epoch", "credential_version", "model")
        values = cls(*(frame[k] for k in keys))
        if (
            not isinstance(values.generation, str)
            or str(UUID(values.generation)) != values.generation
            or not isinstance(values.auth_index, str)
            or not 0 < len(values.auth_index) <= 256
            or any(
                type(n) is not int or not 0 <= n < 2**64 for n in (values.registration_epoch, values.credential_version)
            )
            or values.model != model
        ):
            raise ValueError
        return values


async def negotiate(work, sock, route):
    work.attach(sock)
    try:
        raw = await asyncio.wait_for(sock.recv(), 4)
        if not isinstance(raw, str) or len(raw) > 4096:
            raise ValueError
        frame = await decode(raw)
        if (frame.keys() != {"type", "capability", "engine_version", "generation", "auth_index",
                            "registration_epoch", "credential_version", "model"}
                or frame["type"] != "native.ready" or frame["capability"] != NATIVE_PROTOCOL
                or frame["engine_version"] != route.engine_version):
            raise ValueError
        return Ready.read(frame, route.routed_model)
    except (KeyError, TypeError, ValueError, RecursionError, WebSocketException, OSError, asyncio.TimeoutError):
        raise NotSent from None


async def submit(work, body, ready: Ready, parent, recheck):
    event_id = str(uuid4())
    if (
        not isinstance(body.get("input"), list)
        or body.keys()
        & {
            "previous_response_id",
            "conversation",
            "event_id",
            "type",
            "generate",
            "stream_id",
            "background",
            "client_metadata",
        }
        or body.get("store", False) is not False
    ):
        raise NotSent
    frame = {**body, "type": "response.create", "model": ready.model, "event_id": event_id, "store": False}
    if parent is not None:
        frame["previous_response_id"] = parent.response
    await work.send_create(frame, recheck=recheck)
    return event_id


async def observe(work, event_id, ready: Ready, parent, emit, recheck, first_wait=PROVIDER_SILENCE_TIMEOUT_S):
    visible = False
    terminal = None
    try:
        while True:
            frame = await decode(await work.receive(PROVIDER_SILENCE_TIMEOUT_S if visible else first_wait))
            if frame["event_id"] != event_id:
                raise ValueError
            kind = frame["type"]
            if kind == "native.upstream_error":
                if terminal is not None or set(frame) != {"type", "event_id", "status", "code", "message"}:
                    raise ValueError
                return ReceivedUpstreamError.read(frame)
            if kind == "native.rejected":
                if set(frame) != {"type", "event_id", "disposition"}:
                    raise ValueError
                reason = frame["disposition"]
                if not visible and reason == "not_begun":
                    # Written, but the provider refused it first or the line ended before any answer.
                    return {"disposition": reason}
                if not visible and (reason == "not_sent" or (reason == "parent_rejected" and parent is not None)):
                    return {"disposition": reason, **({"require_fresh_grant": True} if reason == "not_sent" else {})}
                raise ValueError
            if kind == "native.committed":
                if (
                    not terminal
                    or frame["response_id"] != terminal
                    or Ready.read(frame, ready.model) != ready
                    or type(frame["frame_bytes"]) is not int
                    or not 0 < frame["frame_bytes"] <= 64 << 20
                ):
                    raise ValueError
                await recheck()
                ref = work.commit(
                    terminal, CommittedResponse(ready.auth_index, ready.model, ready.generation, terminal)
                )
                if not ref:
                    raise ValueError
                return {
                    "disposition": "committed",
                    "parent": {"association": ref.association, "response": ref.response},
                    "frame_bytes": frame["frame_bytes"],
                }
            if kind != "native.event" or terminal is not None:
                raise ValueError
            data = frame["event"]
            kind = data["type"]
            if (
                not isinstance(kind, str)
                or not kind.startswith("response.")
                or kind in ("response.failed", "response.incomplete")
            ):
                raise ValueError
            if kind == "response.completed":
                response = data["response"]
                terminal = response["id"]
                if response["status"] != "completed" or not isinstance(terminal, str) or not 0 < len(terminal) <= 1024:
                    raise ValueError
            visible = True
            await emit(data)
    except (KeyError, TypeError, ValueError, RecursionError, WebSocketException, OSError) as error:
        raise AmbiguousWrite("closed" if isinstance(error, (WebSocketException, OSError)) else "unreadable") from None
