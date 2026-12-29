"""Host clock policy for the CoreS3 idle link; unknown time is quiet."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
import re
from zoneinfo import ZoneInfo

from tzlocal import get_localzone_name


def _clock(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("invalid quiet time")
    return time.fromisoformat(value)


def _settings(config):
    runtime = getattr(config, "runtime", None)
    return (getattr(runtime, "voice_hardware_timezone", None),
            getattr(runtime, "voice_hardware_quiet_start", "22:00"),
            getattr(runtime, "voice_hardware_quiet_end", "08:00"))


@dataclass(frozen=True)
class QuietHours:
    settings: tuple
    zone: ZoneInfo
    start: time
    end: time

    def daytime(self, config, now=None):
        """The identity of this daytime interval; safe inside a terminal writer.

        A changed configuration is quiet until it can be resolved off the
        writer. Offsets distinguish repeated wall-clock intervals around DST.
        """
        if _settings(config) != self.settings:
            return None
        now = datetime.now(timezone.utc) if now is None else now
        try:
            if now.utcoffset() is None:
                return None
            local = now.astimezone(self.zone)
            current = local.time()
            if self.start == self.end or (self.start <= current < self.end if self.start < self.end
                                          else current >= self.start or current < self.end):
                return None
            day = local.date() - timedelta(days=1) if self.start < self.end and current < self.start else local.date()
        except (ValueError, TypeError, OverflowError):
            return None
        return self.zone.key, self.start, self.end, day, local.utcoffset()


def resolve_quiet_hours(config):
    """Resolve zone files outside the terminal writer and event loop."""
    settings = _settings(config)
    zone, start, end = settings
    try:
        name = get_localzone_name() if zone is None else zone
        if not isinstance(name, str) or not name:
            return None
        return QuietHours(settings, ZoneInfo(name), _clock(start), _clock(end))
    except (ValueError, TypeError, KeyError, OSError, OverflowError):
        return None


def daytime_window(config, now=None):
    policy = resolve_quiet_hours(config)
    return policy.daytime(config, now) if policy is not None else None
