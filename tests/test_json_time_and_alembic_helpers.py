"""Unit tests for config/json_time.py and storage/alembic/helpers.py."""

from __future__ import annotations

import re
import warnings
from datetime import datetime, timezone

import pytest
import sqlalchemy as sa

from config import json_time
from storage.alembic.helpers import column_names, index_names, table_exists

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


def test_alembic_helpers_on_in_memory_sqlite_engine_and_connection() -> None:
    engine = sa.create_engine("sqlite:///:memory:")

    assert table_exists(engine, "demo") is False
    assert column_names(engine, "demo") == set()
    assert index_names(engine, "demo") == set()

    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE demo ("
                "id INTEGER PRIMARY KEY, "
                "title TEXT NOT NULL, "
                "slug TEXT UNIQUE, "
                "status TEXT"
                ")"
            )
        )
        assert table_exists(conn, "demo") is True
        assert table_exists(conn, "missing_table") is False
        assert column_names(conn, "demo") == {"id", "title", "slug", "status"}
        assert column_names(conn, "missing_table") == set()
        # Inline UNIQUE constraint creates sqlite_autoindex_* which must be excluded.
        assert index_names(conn, "demo") == set()
        assert index_names(conn, "missing_table") == set()

        conn.execute(sa.text("CREATE INDEX idx_demo_status ON demo(status)"))
        conn.execute(sa.text("CREATE UNIQUE INDEX uq_demo_title ON demo(title)"))
        conn.execute(
            sa.text("CREATE INDEX idx_demo_partial ON demo(status) WHERE status IS NOT NULL")
        )
        conn.execute(
            sa.text("CREATE UNIQUE INDEX uq_demo_lower_title ON demo(lower(title))")
        )
        conn.execute(
            sa.text(
                "CREATE INDEX idx_demo_expr_partial ON demo(lower(title), status) "
                "WHERE status IS NOT NULL"
            )
        )
        with warnings.catch_warnings():
            warnings.simplefilter("error", sa.exc.SAWarning)
            assert index_names(conn, "demo") == {
                "idx_demo_status",
                "uq_demo_title",
                "idx_demo_partial",
                "uq_demo_lower_title",
                "idx_demo_expr_partial",
            }

        conn.execute(sa.text("ALTER TABLE demo ADD COLUMN extra TEXT"))
        conn.execute(sa.text("DROP INDEX idx_demo_status"))
        assert column_names(conn, "demo") == {"id", "title", "slug", "status", "extra"}
        with warnings.catch_warnings():
            warnings.simplefilter("error", sa.exc.SAWarning)
            assert index_names(conn, "demo") == {
                "uq_demo_title",
                "idx_demo_partial",
                "uq_demo_lower_title",
                "idx_demo_expr_partial",
            }

    # Verify Engine-level introspection after commit as well, with zero SAWarnings.
    assert table_exists(engine, "demo") is True
    assert column_names(engine, "demo") == {"id", "title", "slug", "status", "extra"}
    with warnings.catch_warnings():
        warnings.simplefilter("error", sa.exc.SAWarning)
        assert index_names(engine, "demo") == {
            "uq_demo_title",
            "idx_demo_partial",
            "uq_demo_lower_title",
            "idx_demo_expr_partial",
        }

    with engine.begin() as conn:
        conn.execute(sa.text("DROP TABLE demo"))
        assert table_exists(conn, "demo") is False
        assert column_names(conn, "demo") == set()
        assert index_names(conn, "demo") == set()
