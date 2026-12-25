"""Turn-local evidence from typed native CLI frames, never diagnostic text."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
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


def _status_reason(status: Any) -> str:
    if type(status) is int:
        if status == 429:
            return "rate_limited"
        if 500 <= status < 600:
            return "server_error"
    return "unclassified_error"


def codex_failure_reason(error: Any) -> str | None:
    info = error.get("codexErrorInfo") if isinstance(error, dict) else None
    if info is None:
        return None
    if isinstance(info, str):
        return {
            "usageLimitExceeded": "quota_exhausted", "rateLimitExceeded": "rate_limited",
            "serverOverloaded": "server_error", "internalServerError": "server_error",
        }.get(info, "unclassified_error")
    if isinstance(info, dict) and len(info) == 1:
        variant, detail = next(iter(info.items()))
        if variant in {
            "httpConnectionFailed", "responseStreamConnectionFailed", "responseStreamDisconnected",
            "responseTooManyFailedAttempts",
        } and isinstance(detail, dict):
            status = detail.get("httpStatusCode")
            return "network" if status is None else _status_reason(status)
    return "unclassified_error"


def claude_failure_reason(message: Any, rejected: Any) -> tuple[str | None, datetime | None]:
    if rejected is not None:
        from core.handlers.model_hub.retry import provider_quota_reset

        reset = None
        stamp = getattr(rejected, "resets_at", None)
        if type(stamp) is int and getattr(rejected, "rate_limit_type", None) in (
            "five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet", "overage",
        ):
            try:
                reset = provider_quota_reset(datetime.fromtimestamp(stamp, timezone.utc), None, datetime.now(timezone.utc))
            except (OverflowError, OSError, ValueError):
                pass
        return "quota_exhausted", reset
    error = getattr(message, "error", None)
    if isinstance(error, str) and error:
        return {"rate_limit": "rate_limited", "server_error": "server_error"}.get(error, "unclassified_error"), None
    status = getattr(message, "api_error_status", None)
    if status is not None:
        return _status_reason(status), None
    return ("unclassified_error" if error else None), None
