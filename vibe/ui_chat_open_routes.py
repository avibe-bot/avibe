"""The Web UI's one-line report of a chat that opened away from its latest message.

The page keeps an in-memory record of each open (ui/src/lib/chatOpenRecord.ts) and
sends it here only when an open settled away from the bottom with no input from the
person and no deliberate jump. This route accepts numbers, booleans and a fixed set of
names, bounds the body, and writes one line to the service log. It stores nothing and
reads nothing: no message text, titles, message ids or cursors can pass through.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import deque
from typing import Any

from vibe.ui_compat import jsonify, request

#: The body is bounded: a full record is about 2 KB.
MAX_BODY_BYTES = 3072
#: At most one logged report a minute and five a day for the whole instance.
MIN_GAP_SECONDS = 60.0
MAX_PER_DAY = 5
_DAY_SECONDS = 86_400.0
_logged_at: deque[float] = deque(maxlen=MAX_PER_DAY)
_budget_lock = threading.Lock()

_MAX_WRITES = 16
_MAX_FLAGS = 12
_MAX_RESIZES = 10
_INT_LIMIT = 10**9
_EPOCH_MS_LIMIT = 10**13
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

_BROWSER_FAMILIES = {"chrome", "safari", "other", "unknown"}
# Keep in step with ``OpenWriteSite`` and ``OpenFlagReason`` in chatOpenRecord.ts.
_WRITE_SITES = {
    "open-pin",
    "restore-pin",
    "bounce-pin",
    "anchor-hold",
    "takeback",
    "glide",
    "jump",
    "unread-jump",
    "find",
    "reveal",
}
_FLAG_REASONS = {
    "open",
    "person-scroll",
    "scroll-without-input",
    "person-upward-input",
    "person-touch-end",
    "person-disclosure",
    "reached-bottom",
    "glide",
    "jump",
    "unread-jump",
    "find",
    "older-page",
    "sent",
    "historical",
}


def _ui_server():
    from vibe import ui_server

    return ui_server


class _Invalid(Exception):
    def __init__(self, field: str) -> None:
        super().__init__(field)
        self.field = field


def _int(value: Any, field: str, *, low: int = 0, high: int = _INT_LIMIT) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise _Invalid(field)
    return value


def _bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise _Invalid(field)
    return value


def _enum(value: Any, allowed: set[str], field: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise _Invalid(field)
    return value


def _items(payload: dict[str, Any], key: str, limit: int, build) -> list[dict[str, Any]]:
    raw = payload.get(key, [])
    if not isinstance(raw, list) or len(raw) > limit:
        raise _Invalid(key)
    items = []
    for item in raw:
        if not isinstance(item, dict):
            raise _Invalid(key)
        items.append(build(item, key))
    return items


def _write(item: dict[str, Any], key: str) -> dict[str, Any]:
    return {
        "t": _int(item.get("t"), key),
        "site": _enum(item.get("site"), _WRITE_SITES, key),
        "from": _int(item.get("from"), key, low=-_INT_LIMIT),
        "to": _int(item.get("to"), key, low=-_INT_LIMIT),
        "sh": _int(item.get("sh"), key),
        "ch": _int(item.get("ch"), key),
    }


def _flag(item: dict[str, Any], key: str) -> dict[str, Any]:
    return {
        "t": _int(item.get("t"), key),
        "on": _bool(item.get("on"), key),
        "reason": _enum(item.get("reason"), _FLAG_REASONS, key),
    }


def _resize(item: dict[str, Any], key: str) -> dict[str, Any]:
    return {"t": _int(item.get("t"), key), "sh": _int(item.get("sh"), key), "ch": _int(item.get("ch"), key)}


def sanitize_chat_open(payload: Any) -> dict[str, Any]:
    """Return only the allowed fields of a report, or raise ``_Invalid`` naming the bad one."""
    if not isinstance(payload, dict):
        raise _Invalid("payload")
    session_id = payload.get("sessionId")
    if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
        raise _Invalid("sessionId")
    overflow = payload.get("overflow", {})
    if not isinstance(overflow, dict):
        raise _Invalid("overflow")
    return {
        "sessionId": session_id,
        "openedAt": _int(payload.get("openedAt"), "openedAt", high=_EPOCH_MS_LIMIT),
        "browserFamily": _enum(payload.get("browserFamily"), _BROWSER_FAMILIES, "browserFamily"),
        "visibleAtOpen": _bool(payload.get("visibleAtOpen"), "visibleAtOpen"),
        "sinceVisibleMs": _int(payload.get("sinceVisibleMs"), "sinceVisibleMs"),
        "settleMs": _int(payload.get("settleMs"), "settleMs"),
        "fromBottom": _int(payload.get("fromBottom"), "fromBottom"),
        "newestInView": _bool(payload.get("newestInView"), "newestInView"),
        "pinned": _bool(payload.get("pinned"), "pinned"),
        "rows": _int(payload.get("rows"), "rows"),
        "hasOlder": _bool(payload.get("hasOlder"), "hasOlder"),
        # Writes the page made to hold the position while the platform moved the transcript.
        "movingWrites": _int(payload.get("movingWrites", 0), "movingWrites"),
        "writes": _items(payload, "writes", _MAX_WRITES, _write),
        "flags": _items(payload, "flags", _MAX_FLAGS, _flag),
        "resizes": _items(payload, "resizes", _MAX_RESIZES, _resize),
        "overflow": {name: _int(overflow.get(name, 0), "overflow") for name in ("writes", "flags", "resizes")},
    }


def _admit(now: float) -> bool:
    """One report a minute and five a day, whoever sends them (the route runs on a thread pool)."""
    with _budget_lock:
        while _logged_at and now - _logged_at[0] >= _DAY_SECONDS:
            _logged_at.popleft()
        if _logged_at and now - _logged_at[-1] < MIN_GAP_SECONDS:
            return False
        if len(_logged_at) >= MAX_PER_DAY:
            return False
        _logged_at.append(now)
        return True


def chat_open_report():
    """Log one anomalous chat open, numbers and names only."""
    from vibe import __version__

    # The framework has read and parsed the body by now, as it does for every JSON route, so the bound
    # here is on what this route accepts: whatever the length header says (or omits, as a chunked
    # body does), the parsed document must fit.
    declared = request.headers.get("content-length", "")
    payload = request.json
    if (declared.isdigit() and int(declared) > MAX_BODY_BYTES) or (
        isinstance(payload, (dict, list)) and len(json.dumps(payload, separators=(",", ":"))) > MAX_BODY_BYTES
    ):
        return jsonify({"error": "too_large"}), 413
    try:
        sanitized = sanitize_chat_open(payload)
    except _Invalid as err:
        return jsonify({"error": "invalid_field", "field": err.field}), 400
    if not _admit(time.monotonic()):
        return jsonify({"ok": True, "logged": False})
    sanitized["release"] = __version__
    _ui_server().logger.info(
        "chat_open_anomaly %s",
        json.dumps(sanitized, sort_keys=True, separators=(",", ":")),
    )
    return jsonify({"ok": True, "logged": True})


def register_chat_open_routes(app) -> None:
    app.route("/api/ui/chat-open", methods=["POST"])(chat_open_report)
