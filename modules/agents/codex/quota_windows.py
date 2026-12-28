"""A Codex Turn supplies the refusal; only its own process can supply the time."""

from __future__ import annotations

import time
from datetime import datetime, timezone

from core.handlers.model_hub.retry import provider_quota_reset


def refused_turn(method, params):
    turn = params.get("turn") or {}
    if method == "error" and params.get("willRetry") is False:
        turn_id, error = params.get("turnId"), params.get("error")
    elif method == "turn/completed" and isinstance(turn, dict) and turn.get("status") == "failed":
        turn_id, error = turn.get("id"), turn.get("error")
    else:
        return None
    return turn_id if isinstance(error, dict) and error.get("codexErrorInfo") == "usageLimitExceeded" else None


def _latest_reset(snapshots) -> datetime | None:
    now = datetime.now(timezone.utc)
    resets = []
    for snapshot in snapshots:
        reason = snapshot.get("rateLimitReachedType")
        if snapshot.get("spendControlReached") or reason not in (None, "rate_limit_reached"):
            return None
        if not reason:
            continue
        before = len(resets)
        for key in ("primary", "secondary"):
            window = snapshot.get(key) or {}
            used = window.get("usedPercent")
            if type(used) is not int or used < 100:
                continue
            seconds = window.get("resetsAt")
            if type(seconds) is not int:
                return None
            reset = provider_quota_reset(datetime.fromtimestamp(seconds, timezone.utc), None, now)
            if not reset:
                return None
            resets.append(reset)
        if before == len(resets):
            return None
    return max(resets, default=None)


class Windows:
    def __init__(self):
        self.latest = {}
        self.epoch = object()

    def observe(self, method, params):
        if method == "account/updated":
            self.epoch = object()
            self.latest.clear()
        elif method == "account/rateLimits/updated" and isinstance(snapshot := params.get("rateLimits"), dict):
            key = snapshot.get("limitId")
            if key is None or isinstance(key, str):
                self.latest[key] = params.pop("_received_at", None) or time.monotonic(), snapshot

    def attach(self, context):
        token, identity = getattr(context, "_native_quota_account", (None, None))
        epoch, start = getattr(context, "_codex_window_start", (None, None))
        if not identity or epoch is not self.epoch or getattr(context, "_codex_checked", None) == token:
            return
        context._codex_checked = token
        try:
            context._codex_window_reset = _latest_reset(value for at, value in self.latest.values() if at >= start)
        except (AttributeError, OverflowError, OSError, TypeError, ValueError):
            context._codex_window_reset = None
