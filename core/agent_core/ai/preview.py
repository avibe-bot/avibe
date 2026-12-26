"""Read-only provider preparation, using the adapters' production wire builders.

This prepares the first HTTP request only. It never opens a client, sends a
request, retries, or follows an Anthropic pause. Authentication remains in the
in-memory WireRequest; callers must not serialize it to a diagnostic artifact.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

import httpx

from core.agent_core.ai._common import WireRequest, endpoint_origin, prepare_messages
from core.agent_core.ai.provider import MediaLoader, ModelRequest, ProviderError
from core.agent_core.ai.wire_json import build_request
from core.agent_core.cancel import CancelToken


@dataclass(frozen=True)
class WirePreview:
    wire: WireRequest = field(repr=False)
    body: bytes = field(repr=False)
    body_sha256: str


async def preview_wire_request(
    request: ModelRequest, *, gateway: bool = False, media_loader: MediaLoader | None = None,
    session_id: str | None = None,
) -> WirePreview | ProviderError:
    """Compile without sending; use HTTPX's JSON encoder, as ``build_request`` does.

    The input must already have passed the Agent's context-transition check.
    Media is loaded through the same immutable snapshot loader as a real send.
    """
    from core.agent_core.ai import anthropic, google, openai_chat, openai_responses

    builders = {
        "anthropic": anthropic.wire_request,
        "openai_responses": openai_responses.wire_request,
        "openai_chat": openai_chat.wire_request,
        "google": google.wire_request,
    }
    protocol = request.endpoint.protocol
    builder = builders.get(protocol)
    if builder is None:
        raise ValueError(f"Unsupported preview protocol: {protocol}")
    prepared = await prepare_messages(
        request.messages, target=endpoint_origin(request.endpoint),
        supports_images=request.supports_images, protocol=protocol,
        media_loader=media_loader, cancel=CancelToken(), endpoint=request.endpoint,
        speaks_by_send=request.speaks_by_send,
    )
    if isinstance(prepared, ProviderError):
        return prepared
    wire = builder(request, prepared.messages, gateway=gateway, loaded_images=prepared.loaded_images)
    if protocol == "anthropic" and session_id:
        from core.agent_core.ai import message_threads as threads

        # Inspect, never claim, the Session's single-use node. Preview must not disable a live continuation.
        wire = (
            await threads.plan_send(
                wire,
                request.endpoint,
                gateway=gateway,
                session=session_id,
                parent=threads.parent_entry(session_id, claim=False)[0],
                carry_projection=request.thread_observation.carry_projection if request.thread_observation else "",
                repair=bool(prepared.hosted_render_omitted),
            )
        ).wire
    # AsyncClient.build_request delegates JSON serialization to Request, too.
    # No client construction (or environment/proxy/credential lookup) is needed.
    body = build_request(httpx.Request, "POST", wire.url, headers=wire.headers, json=wire.body).content
    return WirePreview(wire, body, hashlib.sha256(body).hexdigest())
