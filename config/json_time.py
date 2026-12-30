"""Shared UTC timestamp and compact JSON helpers.

Placed in ``config/`` so ``storage/``, ``core/``, ``vibe/``, and ``modules/``
can import these primitives without circular dependencies.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "json_dumps",
    "json_loads",
    "parse_iso_datetime",
    "utc_now",
    "utc_now_iso",
    "utc_now_iso_z",
]


def utc_now() -> datetime:
    """Return the current UTC instant as a timezone-aware ``datetime``."""
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    """Return the current UTC instant in ISO-8601 format with ``+00:00`` suffix."""
    return datetime.now(timezone.utc).isoformat()


def utc_now_iso_z(*, timespec: str | None = None) -> str:
    """Return the current UTC instant in ISO-8601 format with a trailing ``Z``.

    When *timespec* is provided (for example ``"seconds"`` or
    ``"microseconds"``), it is forwarded to :meth:`datetime.isoformat`.
    """
    now = datetime.now(timezone.utc)
    iso = now.isoformat() if timespec is None else now.isoformat(timespec=timespec)
    return iso.replace("+00:00", "Z")


def parse_iso_datetime(value: str) -> datetime:
    """Read ISO timestamps without imposing a timezone on naive values.

    Python 3.10 needs the extended offset spelling even for our own Z stamps.
    Leave date-only inputs, validation and exceptions to the native parser.
    """
    if sys.version_info < (3, 11) and isinstance(value, str):
        if len(value) > 11 and value.endswith("Z"):
            value = value[:-1] + "+00:00"
        elif len(value) > 15 and value[-5] in "+-" and value[-4:].isdigit():
            value = value[:-2] + ":" + value[-2:]
    return datetime.fromisoformat(value)


def json_dumps(value: Any) -> str:
    """Serialize *value* as compact UTF-8 JSON."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def json_loads(value: Any, default: Any) -> Any:
    """Decode *value* from JSON, returning *default* when empty or invalid."""
    if not value:
        return default
    if type(value) is str:
        if value == "{}":
            return {}
        if value == "[]":
            return []
    try:
        return json.loads(value)
    except (TypeError, ValueError, RecursionError):
        return default
