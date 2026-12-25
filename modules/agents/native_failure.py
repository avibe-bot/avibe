"""Turn-local evidence from typed native CLI frames, never diagnostic text."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class NativeFailure:
    backend: str
    turn_id: str
    reason: str
    reset_at: datetime | None = None


def _turn_id(context: Any) -> str:
    return str((getattr(context, "platform_specific", None) or {}).get("turn_token") or "").strip()


def native_failure_for_context(context: Any) -> NativeFailure | None:
    """A long-lived receiver can change owners. Never return an earlier Turn's failure."""
    failure = getattr(context, "_vibe_native_failure", None)
    if isinstance(failure, NativeFailure) and failure.turn_id == _turn_id(context):
        return failure
    return None


def bind_native_failure(
    context: Any, backend: str, reason: str | None, *, reset_at: datetime | None = None,
) -> str | None:
    """Keep the router's typed reason separate from the optional, exact Turn fact."""
    from modules.agents.model_hub import launch_for_context, turn_mode_for_context

    launch = launch_for_context(context)
    if launch is not None:
        if launch.channel == "hub" or launch.backend != backend:
            return None
    elif turn_mode_for_context(context) == "hub":
        return None
    if reason is not None and (turn_id := _turn_id(context)):
        context._vibe_native_failure = NativeFailure(backend, turn_id, reason, reset_at)
    return reason
