"""Turn-local evidence from typed native CLI frames, never diagnostic text."""

from __future__ import annotations

import json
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


def codex_history_refused(error: Any) -> bool:
    """Whether OpenAI refused a history another account encrypted (openai/codex#13724). Codex hands on its answer."""
    try:
        return json.loads(error["message"])["error"]["code"] == "invalid_encrypted_content"
    except (KeyError, TypeError, ValueError):
        return False


def _claude_subscription_reset(rejected: Any) -> datetime | None:
    from core.handlers.model_hub.retry import provider_quota_reset

    stamp = getattr(rejected, "resets_at", None)
    raw = getattr(rejected, "raw", None)
    if (
        type(stamp) is not int
        or getattr(rejected, "rate_limit_type", None) not in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet")
        or getattr(rejected, "overage_status", None) not in (None, "rejected")
        or getattr(rejected, "is_using_overage", False)
        or (isinstance(raw, dict) and (raw.get("isUsingOverage") or raw.get("is_using_overage")))
    ):
        return None
    try:
        return provider_quota_reset(datetime.fromtimestamp(stamp, timezone.utc), None, datetime.now(timezone.utc))
    except (OverflowError, OSError, ValueError):
        return None


def claude_failure_reason(
    message: Any, rejected: Any, *, answered: bool = False,
) -> tuple[str | None, datetime | None]:
    # A window can be rejected while paid overage continues the Turn. A
    # different terminal error is not evidence that quota ended that work.
    error = getattr(message, "error", None)
    status = getattr(message, "api_error_status", None)
    if error and error != "rate_limit":
        return ("server_error" if error == "server_error" else "unclassified_error"), None
    status_reason = _status_reason(status) if status is not None else None
    if status_reason is not None and status_reason != "rate_limited":
        return status_reason, None
    rate_limited = error == "rate_limit" or status_reason == "rate_limited"
    if not rate_limited and (
        getattr(message, "terminal_reason", None) not in (None, "", "completed")
        or getattr(message, "subtype", None) not in (None, "", "success", "error", "failed")
    ):
        return "unclassified_error", None
    if rejected is not None and (rate_limited or not answered):
        return "quota_exhausted", _claude_subscription_reset(rejected)
    return ("rate_limited" if rate_limited else None), None
