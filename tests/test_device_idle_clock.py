"""Quiet policy without a listener, IO, or a real clock dependency."""
from datetime import datetime, timezone

import pytest
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config.v2_config import V2Config
from core.handlers.device_idle import daytime_window, quiet_settings, resolve_quiet_hours


def config(zone, start="22:00", end="08:00"):
    payload = V2Config.default()._persisted_payload()
    payload["runtime"].update(voice_hardware_timezone=zone, voice_hardware_quiet_start=start,
                              voice_hardware_quiet_end=end)
    return V2Config.from_payload(payload)


def utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


@pytest.mark.parametrize("instant, daytime", [
    ("2026-12-29T01:59:59", False), ("2026-12-29T02:00:00", False),
    ("2026-12-29T02:14:59", False), ("2026-12-29T02:15:00", True),
    ("2026-12-29T16:14:59", True), ("2026-12-29T16:15:00", False),
    ("2026-12-29T18:30:00", False), ("2026-12-30T02:15:00", True),
])
def test_fractional_zone_cross_midnight_and_exact_boundaries(instant, daytime):
    cfg = config("Asia/Kathmandu")
    assert bool(daytime_window(cfg, utc(instant))) is daytime


def test_dst_fall_back_and_spring_forward():
    cfg = config("America/New_York")
    assert not daytime_window(cfg, utc("2026-03-08T11:59:59"))
    assert daytime_window(cfg, utc("2026-03-08T12:00:00"))
    assert not daytime_window(cfg, utc("2026-11-01T12:59:59"))
    assert daytime_window(cfg, utc("2026-11-01T13:00:00"))
    # An opportunity from a previous daytime interval cannot reappear if the
    # local clock traverses a configurable quiet boundary and then folds back.
    cfg = config("America/New_York", "01:30", "02:30")
    first = daytime_window(cfg, utc("2026-11-01T05:15:00"))
    assert first and not daytime_window(cfg, utc("2026-11-01T05:30:00"))
    second = daytime_window(cfg, utc("2026-11-01T06:15:00"))
    assert second and second != first


def test_non_crossing_quiet_window_retains_same_daytime_across_midnight():
    cfg = config("UTC", "08:00", "22:00")
    assert not daytime_window(cfg, utc("2026-12-29T08:00:00"))
    evening = daytime_window(cfg, utc("2026-12-29T22:00:00"))
    assert evening and evening == daytime_window(cfg, utc("2026-12-30T07:59:59"))
    assert not daytime_window(cfg, utc("2026-12-30T08:00:00"))
    assert evening != daytime_window(cfg, utc("2026-12-30T22:00:00"))


@pytest.mark.parametrize("zone,start,end", [
    ("invalid/zone", "22:00", "08:00"), ("", "22:00", "08:00"),
    ("UTC", "25:00", "08:00"), ("UTC", "22:00", None),
    ("UTC", "22:00", "22:00"), (True, "22:00", "08:00"),
])
def test_bad_optional_settings_round_trip_but_never_enable_audio(zone, start, end):
    cfg = config(zone, start, end)
    reloaded = V2Config.from_payload(cfg._persisted_payload())
    assert reloaded.runtime.voice_hardware_timezone == zone
    assert reloaded.runtime.voice_hardware_quiet_start == start
    assert reloaded.runtime.voice_hardware_quiet_end == end
    assert not daytime_window(reloaded, utc("2026-12-29T12:00:00"))


def test_missing_host_zone_does_not_fall_back_to_utc(monkeypatch):
    cfg = config(None)
    monkeypatch.setattr("core.handlers.device_idle._host_zone_name", lambda: None)
    assert not daytime_window(cfg, utc("2026-12-29T12:00:00"))

    def unavailable():
        raise ZoneInfoNotFoundError("unknown host zone")

    monkeypatch.setattr("core.handlers.device_idle._host_zone_name", unavailable)
    assert not daytime_window(cfg, utc("2026-12-29T12:00:00"))


def test_resolved_policy_needs_no_zone_lookup_at_commit_and_fences_changed_config(monkeypatch):
    cfg = config(None)
    monkeypatch.setattr("core.handlers.device_idle._host_zone_name", lambda: "Asia/Kathmandu")
    policy = resolve_quiet_hours(quiet_settings(cfg))
    def unexpected():
        pytest.fail("zone resolution inside a terminal write")
    monkeypatch.setattr("core.handlers.device_idle._host_zone_name", unexpected)
    assert policy.daytime(cfg, utc("2026-12-29T08:00:00"))
    assert not policy.daytime(cfg, datetime(2026, 12, 29, 12))
    cfg.runtime.voice_hardware_quiet_end = "bad"
    assert not policy.daytime(cfg, utc("2026-12-29T08:00:00"))


@pytest.mark.parametrize("name", [None, "Asia/Tokyo"])
def test_unproven_system_reload_does_not_accept_utc_fallback(monkeypatch, name):
    monkeypatch.setattr("core.handlers.device_idle.reload_localzone", lambda: ZoneInfo("UTC"))
    monkeypatch.setattr("core.handlers.device_idle.get_localzone_name", lambda: name)
    assert not daytime_window(config(None), utc("2026-12-29T12:00:00"))
