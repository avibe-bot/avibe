"""One short question to a model through Model Hub, outside every Session: no tools, no history, lowest effort.

Runs in the controller process, which owns the Model Hub gateway.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: Reasoning efforts from lowest to highest; a model's lowest is the first of these it supports.
_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_MAX_OUTPUT_TOKENS = 2048


def lowest_effort(efforts: Any) -> Optional[str]:
    """The lowest reasoning effort a model supports, or None when it takes none."""
    offered = [str(effort) for effort in efforts or () if str(effort).strip()]
    for effort in _EFFORT_ORDER:
        if effort in offered:
            return effort
    return offered[0] if offered else None


async def ask(controller: Any, *, model: str, purpose: str, system: str, prompt: str, budget_seconds: float) -> Optional[str]:
    """The answer, or None: no route, an error, or nothing in time. ``purpose`` names the caller in logs and measurements."""
    store = getattr(controller, "vibe_agent_store", None)
    runtime = getattr(controller, "model_hub_runtime", None)
    if store is None or runtime is None or not model:
        return None
    scope = f"vibey:{purpose.replace('_', '-')}:{uuid.uuid4().hex[:12]}"
    receipts: list[dict[str, Any]] = []
    try:
        return await asyncio.wait_for(
            _stream(runtime, model, scope, system=system, prompt=prompt, receipts=receipts), timeout=budget_seconds)
    except asyncio.TimeoutError:
        logger.info("The %s model did not answer within %.0f seconds", purpose, budget_seconds)
        return None
    except Exception:
        logger.info("The %s model had no usable route", purpose, exc_info=True)
        return None
    finally:
        retire = getattr(runtime, "retire_process_scope", None)
        if callable(retire):
            try:
                retire("vibey", scope)
            except Exception:
                logger.debug("Could not retire the %s model scope", purpose, exc_info=True)
        if receipts:
            # No Session owns this POST. Submit only scalars, independently of the answer or a timeout.
            # A busy store finishes on its worker; never hold the caller waiting for a DB lock.
            write = asyncio.get_running_loop().run_in_executor(None, _record_uploads, store, purpose, receipts)
            await asyncio.wait({write}, timeout=0.05)


def _record_uploads(store: Any, purpose: str, receipts: list[dict[str, Any]]) -> None:
    from storage import agent_events_service

    try:
        with store.engine.begin() as conn:
            agent_events_service.append(
                conn, scope_id=None, session_id=None, platform="avibe", backend="vibey",
                event_type=f"{purpose}_request", visibility="audit",
                content={"cache": {"version": 1, "successful_wires": receipts}},
            )
    except Exception:
        logger.warning("Could not record the %s request measurement", purpose)


async def _stream(
    runtime: Any, model: str, scope: str, *, system: str, prompt: str, receipts: list[dict[str, Any]],
) -> Optional[str]:
    from core.agent_core.ai.provider import ModelRequest, ProviderError, TextDelta
    from core.agent_core.cancel import CancelToken
    from core.agent_core.harness.context import output_tokens
    from core.agent_core.messages import TextBlock, UserMessage
    from modules.agents.vibey.models import registry_providers, selection_from_hop

    launch = await runtime.resolve("vibey", model, process_scope=scope)
    selection = selection_from_hop(launch.to_hop_resolution())
    capabilities = selection.capabilities
    effort = lowest_effort(capabilities.reasoning_efforts) if capabilities.supports_reasoning is not False else None
    request = ModelRequest(
        endpoint=selection.endpoint,
        system=system,
        messages=(UserMessage(content=(TextBlock(text=prompt),)),),
        tools=(),
        max_tokens=output_tokens(capabilities, _MAX_OUTPUT_TOKENS),
        reasoning_effort=effort,
        cache="none",
        successful_wires=receipts,
    )
    adapter = registry_providers(media_loader=None)(selection.endpoint.protocol)
    text: list[str] = []
    try:
        async for event in adapter.stream(request, CancelToken()):
            if isinstance(event, TextDelta):
                text.append(event.delta)
            elif isinstance(event, ProviderError):
                return None
    finally:
        close = getattr(adapter, "aclose", None)
        if close is not None:
            await close()
    return "".join(text)
