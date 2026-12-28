"""Render Product-owned lines for missed scheduled Agent and Command Tasks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Product-owned Agent lines (CU/strings.json), stored without outer brackets because
# ``core/agent_input.py`` wraps each hint line in ``[...]``.
AGENT_MISSED_ONE = "Scheduled for {due}. It did not run then and Avibe told nobody; this run replaces it, {elapsed} late"
AGENT_MISSED_SEVERAL = (
    "{count} scheduled runs did not happen, from {first_due} to {latest_due}, and Avibe told nobody. This one run replaces all of them"
)
AGENT_ON_TIME_ONE = (
    "This run is on time. The run scheduled for {first_due} before it did not happen. No other run will replace it"
)
AGENT_ON_TIME_SEVERAL = (
    "This run is on time. Before it, {count} scheduled runs did not happen, from {first_due} to {latest_due}. "
    "No other run will replace them"
)

COMMAND_MISSED_ONE_KEY = "harness.task.missedCommandOne"
COMMAND_MISSED_SEVERAL_KEY = "harness.task.missedCommandSeveral"


def _resolve_zone(name: Any) -> tzinfo:
    if isinstance(name, str) and name.strip():
        try:
            return ZoneInfo(name.strip())
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            pass
    return timezone.utc


def _parse_utc_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or ("T" not in text and " " not in text):
        return None
    try:
        instant = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if instant.tzinfo is None:
        return None
    return instant.astimezone(timezone.utc)


def _format_due(instant: datetime, tz: tzinfo) -> str:
    return instant.astimezone(tz).isoformat()


def format_elapsed(delay: timedelta) -> str:
    """Format elapsed lateness: seconds/minutes below two hours, ``H h [M min]`` from two hours on."""
    seconds = max(0, int(delay.total_seconds()))
    if seconds < 120:
        return "1 second" if seconds == 1 else f"{seconds} seconds"
    minutes = seconds // 60
    if minutes < 120:
        return f"{minutes} minutes"
    hours, rem = divmod(minutes, 60)
    return f"{hours} h {rem} min" if rem else f"{hours} h"


def _parse_cron_fire(
    cron_fire: Any,
) -> tuple[datetime, datetime, int, datetime | None, tzinfo] | None:
    if not isinstance(cron_fire, Mapping):
        return None
    first_due = _parse_utc_iso(cron_fire.get("first_due"))
    latest_due = _parse_utc_iso(cron_fire.get("latest_due"))
    missed_count = cron_fire.get("missed_count")
    if first_due is None or latest_due is None or type(missed_count) is not int or missed_count < 1:
        return None
    if missed_count == 1 and first_due != latest_due:
        return None
    if missed_count >= 2 and latest_due <= first_due:
        return None
    raw_live = cron_fire.get("live_due")
    if raw_live is None:
        live_due = None
    else:
        live_due = _parse_utc_iso(raw_live)
        if live_due is None:
            return None
    tz = _resolve_zone(cron_fire.get("timezone"))
    return first_due, latest_due, missed_count, live_due, tz


def render_agent_missed_line(
    facts: Any,
    *,
    now: datetime,
    on_time_limit: timedelta,
) -> str | None:
    """Return one unbracketed missed-schedule hint for a scheduled Agent Run, or ``None`` to keep today's path.

    Only ``cron_fire.notice is True`` with well-formed facts produces a line. An absorbing live run
    (``live_due > latest_due``) uses ``on_time_*`` only when delivered within ``on_time_limit`` of
    ``live_due`` and not ``held_for_restart``; otherwise it reports ``several`` through ``live_due``
    with ``count = missed_count + 1``.
    """
    if not isinstance(facts, Mapping):
        return None
    cron_fire = facts.get("cron_fire")
    if not isinstance(cron_fire, Mapping) or cron_fire.get("notice") is not True:
        return None
    parsed = _parse_cron_fire(cron_fire)
    if parsed is None:
        return None
    first_due, latest_due, missed_count, live_due, tz = parsed
    first_text = _format_due(first_due, tz)
    if live_due is not None and live_due > latest_due:
        held = facts.get("held_for_restart") is True
        if not held and now - live_due <= on_time_limit:
            if missed_count == 1:
                return AGENT_ON_TIME_ONE.format(first_due=first_text)
            return AGENT_ON_TIME_SEVERAL.format(
                count=missed_count,
                first_due=first_text,
                latest_due=_format_due(latest_due, tz),
            )
        return AGENT_MISSED_SEVERAL.format(
            count=missed_count + 1,
            first_due=first_text,
            latest_due=_format_due(live_due, tz),
        )
    if missed_count == 1:
        return AGENT_MISSED_ONE.format(due=first_text, elapsed=format_elapsed(now - first_due))
    return AGENT_MISSED_SEVERAL.format(
        count=missed_count,
        first_due=first_text,
        latest_due=_format_due(latest_due, tz),
    )


def render_command_missed_message(facts: Mapping[str, Any], lang: str = "en") -> str:
    """Return the localized missed-command sentence for stored ``cron_fire`` facts."""
    from vibe.i18n import t

    if not isinstance(facts, Mapping):
        raise ValueError("Invalid missed command facts")
    payload = facts["cron_fire"] if isinstance(facts.get("cron_fire"), Mapping) else facts
    parsed = _parse_cron_fire(payload)
    if parsed is None:
        raise ValueError("Invalid missed command facts")
    first_due, latest_due, missed_count, _live_due, tz = parsed
    language = lang if isinstance(lang, str) and lang else "en"
    first_text = _format_due(first_due, tz)
    if missed_count == 1:
        return t(COMMAND_MISSED_ONE_KEY, lang=language, first_due=first_text)
    return t(
        COMMAND_MISSED_SEVERAL_KEY,
        lang=language,
        count=missed_count,
        first_due=first_text,
        latest_due=_format_due(latest_due, tz),
    )
