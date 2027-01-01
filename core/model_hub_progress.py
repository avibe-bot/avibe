"""Read-only presentation of live Model Hub recovery; never owns a retry."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from core.handlers.model_hub.resolver import parse_model_hub_timestamp
from core.handlers.model_hub.retry import ENGINE_DOES_NOT_START
from vibe.i18n import t


ENGINE_MISSING_LONG_WAIT_SECONDS = 600


def recovery_snapshot(controller: Any, turn_id: str | None) -> list[dict]:
    if not isinstance(turn_id, str) or not turn_id.strip():
        return []
    waits = getattr(getattr(controller, "model_hub_runtime", None), "own_sign_in_waits", None)
    if isinstance(waits, dict) and (wait := waits.get(turn_id.strip())) is not None:
        return [dict(wait)]
    gateway = getattr(controller, "model_hub_turn_gateway", None)
    read = getattr(getattr(gateway, "correlation", None), "recovery_snapshot", None)
    if not callable(read):
        return []
    return read(turn_id.strip())


def waits_for_the_engine(controller: Any) -> dict[str, bool]:
    """Each Session with a running Turn, and whether that Turn waits for an engine that does not start."""

    in_flight = getattr(getattr(controller, "session_turns", None), "in_flight", {})
    return {
        session_id: any(wait.get("reason") == ENGINE_DOES_NOT_START for wait in recovery_snapshot(
            controller, (getattr(entry.context, "platform_specific", None) or {}).get("turn_token"),
        ))
        for session_id, entry in tuple(in_flight.items()) if not entry.task.done()
    }


def only_waits_for_the_engine(controller: Any) -> bool:
    """Whether a restart would interrupt nobody's work: no command of a Task runs, and no Turn but those that wait."""

    scheduler = getattr(controller, "scheduled_task_service", None)
    return not getattr(scheduler, "commands_running", 0) and all(waits_for_the_engine(controller).values())


def publish_recovery_changed(controller: Any, turn_id: str) -> None:
    """Invalidate the existing Session read projection, without chat delivery."""

    from core.inbox_events import bus

    manager = getattr(controller, "session_turns", None)
    for session_id, entry in tuple(getattr(manager, "in_flight", {}).items()):
        if entry.task.done():
            continue
        payload = getattr(entry.context, "platform_specific", None) or {}
        if payload.get("turn_token") == turn_id:
            bus.publish(
                "session.activity",
                {"session_id": session_id, "event": "model_recovery"},
            )


def recovery_status_text(
    controller: Any,
    turn_id: str | None,
    language: str,
    *,
    now: datetime | None = None,
) -> str | None:
    """Debounce a status label for an existing IM bubble; emit no messages."""

    observed_at = now or datetime.now(timezone.utc)
    for snapshot in recovery_snapshot(controller, turn_id):
        started_at = snapshot.get("started_at")
        if not isinstance(started_at, str):
            continue
        try:
            age = (observed_at - parse_model_hub_timestamp(started_at)).total_seconds()
        except (ValueError, OverflowError):
            continue
        if age < 5:
            continue
        phase = snapshot.get("phase")
        if snapshot.get("reason") == "engine_has_no_room":
            return t("modelHub.recovery.engine_has_no_room", language)
        if snapshot.get("reason") in {"engine_missing", "engine_is_replaced"}:
            if age >= ENGINE_MISSING_LONG_WAIT_SECONDS:
                return t("modelHub.recovery.engine_missing_long", language)
            return t(f"modelHub.recovery.{snapshot['reason']}", language)
        if phase == "attempting":
            return t("modelHub.recovery.attempting", language)
        if phase != "waiting":
            continue
        no_start = snapshot.get("reason") == ENGINE_DOES_NOT_START
        retry_at = snapshot.get("next_eligible_at")
        if isinstance(retry_at, str):
            try:
                remaining = (parse_model_hub_timestamp(retry_at) - observed_at).total_seconds()
            except (ValueError, OverflowError):
                remaining = 0
            if remaining > 0 and no_start:
                minutes = math.ceil(remaining / 60)
                if minutes > 60:
                    return t("modelHub.recovery.engine_does_not_start_hours", language, hours=math.ceil(minutes / 60))
                return t("modelHub.recovery.engine_does_not_start_minutes", language, minutes=minutes)
            if remaining > 0:
                seconds = math.ceil(remaining)
                if seconds >= 90:  # Rounded up, as the page does (ui/src/lib/modelHubRecovery.ts).
                    return t("modelHub.recovery.waiting_minutes", language, minutes=math.ceil(seconds / 60))
                return t("modelHub.recovery.waiting", language, seconds=seconds)
        if no_start:
            return t("modelHub.recovery.engine_does_not_start", language)
        # A read-side clock can establish eligibility, never actual recovery.
        return t("modelHub.recovery.pending", language)
    return None
