"""Unit tests for config/json_time.py and migrated-module timestamp parity."""

from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest

from config import json_time

_ISO_Z_MICROSECONDS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
_ISO_Z_SECONDS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class _FrozenDatetime(datetime):
    current: datetime = datetime(2026, 12, 12, 15, 4, 5, 123456, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):  # noqa: ANN001 - matches datetime.now signature
        if tz is None:
            return cls.current.replace(tzinfo=None)
        return cls.current.astimezone(tz)


def test_utc_now_returns_aware_utc_datetime() -> None:
    now = json_time.utc_now()
    assert isinstance(now, datetime)
    assert now.tzinfo is timezone.utc


def test_utc_now_iso_preserves_plus_zero_offset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(json_time, "datetime", _FrozenDatetime)

    _FrozenDatetime.current = datetime(2026, 12, 12, 15, 4, 5, 123456, tzinfo=timezone.utc)
    iso = json_time.utc_now_iso()
    assert iso == "2026-12-12T15:04:05.123456+00:00"
    assert not iso.endswith("Z")
    assert datetime.fromisoformat(iso) == _FrozenDatetime.current

    _FrozenDatetime.current = datetime(2026, 12, 12, 15, 4, 5, 0, tzinfo=timezone.utc)
    assert json_time.utc_now_iso() == "2026-12-12T15:04:05+00:00"


def test_utc_now_iso_z_default_and_timespecs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(json_time, "datetime", _FrozenDatetime)

    _FrozenDatetime.current = datetime(2026, 12, 12, 15, 4, 5, 123456, tzinfo=timezone.utc)
    assert json_time.utc_now_iso_z() == "2026-12-12T15:04:05.123456Z"
    assert json_time.utc_now_iso_z(timespec="microseconds") == "2026-12-12T15:04:05.123456Z"
    assert json_time.utc_now_iso_z(timespec="seconds") == "2026-12-12T15:04:05Z"

    # Zero microseconds: default omits fractional part, microseconds pads to 6 digits,
    # and seconds matches strftime("%Y-%m-%dT%H:%M:%SZ") byte-for-byte.
    _FrozenDatetime.current = datetime(2026, 12, 12, 15, 4, 5, 0, tzinfo=timezone.utc)
    assert json_time.utc_now_iso_z() == "2026-12-12T15:04:05Z"
    assert json_time.utc_now_iso_z(timespec="microseconds") == "2026-12-12T15:04:05.000000Z"
    assert json_time.utc_now_iso_z(timespec="seconds") == _FrozenDatetime.current.strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        ("2026-12-30T12:00:00Z", "2026-12-30T12:00:00+00:00"),
        ("2026-12-30T12:00:00.123Z", "2026-12-30T12:00:00.123000+00:00"),
        ("2026-12-30T12:00:00.001234Z", "2026-12-30T12:00:00.001234+00:00"),
        ("2026-12-30T12:00:00+0000", "2026-12-30T12:00:00+00:00"),
        ("2026-12-30T12:00:00.123456-0330", "2026-12-30T12:00:00.123456-03:30"),
        ("2026-12-30T12:00:00+05:45", "2026-12-30T12:00:00+05:45"),
        ("2026-12-30T12:00:00", "2026-12-30T12:00:00"),
    ],
)
def test_read_iso_timestamp_preserves_precision_and_offset(stamp: str, expected: str) -> None:
    assert json_time.parse_iso_datetime(stamp).isoformat() == expected


def test_read_iso_timestamp_does_not_repair_bad_input() -> None:
    with pytest.raises(ValueError):
        json_time.parse_iso_datetime("2026-12-30Z")
    with pytest.raises(TypeError):
        json_time.parse_iso_datetime(None)


def test_json_dumps_compact_utf8() -> None:
    payload = {"z": 1, "a": ["你好", True, None]}
    encoded = json_time.json_dumps(payload)
    assert encoded == '{"z":1,"a":["你好",true,null]}'


@pytest.mark.parametrize(
    ("raw", "default", "expected"),
    [
        (None, {"fallback": True}, {"fallback": True}),
        ("", [], []),
        ("{}", {"fallback": True}, {}),
        ("[]", {"fallback": True}, []),
        ('{"k":"你好","n":2}', {}, {"k": "你好", "n": 2}),
        ("[1,2,3]", {}, [1, 2, 3]),
        ("42", {}, 42),
        ('"plain"', {}, "plain"),
        ("false", True, False),
        ("0", 99, 0),
        ("null", {"fallback": True}, None),
        (b'{"bytes":true}', {}, {"bytes": True}),
        ("{invalid json", {"fallback": True}, {"fallback": True}),
        ("not-json", None, None),
        (b"\xff\xfe", {"fallback": True}, {"fallback": True}),
        (12345, {"fallback": True}, {"fallback": True}),
    ],
)
def test_json_loads_cases(raw: object, default: object, expected: object) -> None:
    assert json_time.json_loads(raw, default) == expected


def test_json_loads_fast_paths_return_fresh_containers() -> None:
    first_dict = json_time.json_loads("{}", {})
    first_dict["mutated"] = True
    assert json_time.json_loads("{}", {}) == {}

    first_list = json_time.json_loads("[]", [])
    first_list.append("mutated")
    assert json_time.json_loads("[]", []) == []


def test_migrated_module_format_parity() -> None:
    from core import chat_discovery
    from storage import messages_service, projects_service, sessions_service, web_push_service
    from vibe import permissions

    assert _ISO_Z_MICROSECONDS_RE.match(messages_service._utc_now_iso())
    assert _ISO_Z_SECONDS_RE.match(projects_service._utc_now_iso())
    assert _ISO_Z_SECONDS_RE.match(web_push_service._utc_now_iso())
    assert sessions_service._utc_now_iso().endswith("+00:00")
    assert permissions._utc_now_iso().endswith("Z")
    # core.chat_discovery retains its type-enforcing _json_loads contract.
    assert chat_discovery._json_loads("[1,2]", {}) == {}
