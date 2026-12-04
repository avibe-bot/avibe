"""Read Desktop notification decisions and ask the signed shell for native deliveries."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
from uuid import uuid4

from config.atomic_io import write_atomic

DECISION_LOG_NAME = "notification-decisions.jsonl"
INSPECTION_REQUEST_PREFIX = "notification-inspection-request-"
INSPECTION_RESPONSE_PREFIX = "notification-inspection-response-"
INSPECTION_TIMEOUT_SECONDS = 8.0
INSPECTION_TTL_SECONDS = 15.0
POLL_SECONDS = 0.1


def notification_diagnostics(limit: int, *, directory: Path | None = None) -> dict[str, Any]:
    """Return recent content-free decisions and the signed shell's current deliveries."""

    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    state_directory = desktop_notification_state_dir() if directory is None else directory
    return {
        "ok": True,
        "kind": "desktop_notifications",
        "decisions": _read_decisions(state_directory, limit),
        "delivered": _request_delivered(state_directory, limit),
    }


def desktop_notification_state_dir(
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
    platform: str | None = None,
) -> Path:
    """Resolve the shell's Tauri app-local-data directory."""

    env = os.environ if environ is None else environ
    platform_name = platform or sys.platform
    user_home = Path.home() if home is None else home
    if platform_name == "darwin":
        return user_home / "Library" / "Application Support" / "bot.avibe.desktop"
    if platform_name == "win32":
        local_app_data = str(env.get("LOCALAPPDATA") or "").strip()
        base = Path(local_app_data) if local_app_data else user_home / "AppData" / "Local"
        return base / "bot.avibe.desktop"
    xdg_data_home = str(env.get("XDG_DATA_HOME") or "").strip()
    base = Path(xdg_data_home).expanduser() if xdg_data_home else user_home / ".local" / "share"
    return base / "bot.avibe.desktop"


def _read_decisions(directory: Path, limit: int) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in [
        directory / f"{DECISION_LOG_NAME}.1",
        directory / DECISION_LOG_NAME,
    ]:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (FileNotFoundError, OSError, UnicodeError):
            continue
        for line in lines:
            try:
                value = json.loads(line)
            except (TypeError, ValueError):
                continue
            sanitized = _sanitize_decision(value)
            if sanitized is not None:
                records.append(sanitized)
    return list(reversed(records[-limit:]))


def _sanitize_decision(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        return None
    source = value.get("source")
    if (
        not isinstance(value.get("timestamp"), str)
        or not isinstance(source, dict)
        or not isinstance(source.get("kind"), str)
        or not isinstance(source.get("id"), str)
        or value.get("decision") not in {"delivered", "suppressed", "coalesced"}
        or not isinstance(value.get("reason"), str)
        or not isinstance(value.get("title_category"), str)
    ):
        return None
    return {
        "schema_version": 1,
        "timestamp": value["timestamp"],
        "source": {"kind": source["kind"], "id": source["id"]},
        "decision": value["decision"],
        "reason": value["reason"],
        "title_category": value["title_category"],
    }


def _request_delivered(directory: Path, limit: int) -> dict[str, Any]:
    request_id = str(uuid4())
    now_ms = time.time_ns() // 1_000_000
    request = {
        "schema_version": 1,
        "request_id": request_id,
        "limit": limit,
        "created_at_ms": now_ms,
        "expires_at_ms": now_ms + int(INSPECTION_TTL_SECONDS * 1_000),
    }
    request_path = _inspection_request_path(directory, request_id)
    response_path = _inspection_response_path(directory, request_id)
    try:
        write_atomic(request_path, json.dumps(request, separators=(",", ":")))
    except OSError:
        return {"status": "unavailable", "reason": "request_write_failed", "notifications": []}

    deadline = time.monotonic() + INSPECTION_TIMEOUT_SECONDS
    try:
        while time.monotonic() < deadline:
            response = _read_matching_response(response_path, request_id)
            if response is not None:
                return {
                    "status": response["status"],
                    "generated_at": response.get("generated_at"),
                    "notifications": response.get("notifications", []),
                }
            time.sleep(POLL_SECONDS)
    finally:
        _remove_matching_request(request_path, request_id)
        _remove_matching_response(response_path, request_id)
    return {"status": "unavailable", "reason": "desktop_not_responding", "notifications": []}


def _inspection_request_path(directory: Path, request_id: str) -> Path:
    return directory / f"{INSPECTION_REQUEST_PREFIX}{request_id}.json"


def _inspection_response_path(directory: Path, request_id: str) -> Path:
    return directory / f"{INSPECTION_RESPONSE_PREFIX}{request_id}.json"


def _read_matching_response(path: Path, request_id: str) -> dict[str, Any] | None:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if len(raw) > 512 * 1024:
        return None
    try:
        response = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(response, dict):
        return None
    if (
        response.get("schema_version") != 1
        or response.get("request_id") != request_id
        or response.get("status") not in {"ok", "unsupported", "unavailable"}
        or not isinstance(response.get("notifications"), list)
    ):
        return None
    response["notifications"] = _sanitize_notifications(response["notifications"])
    return response


def _sanitize_notifications(values: list[object]) -> list[dict[str, str]]:
    fields = (
        "identifier",
        "delivered_at",
        "title",
        "subtitle",
        "category_identifier",
        "thread_identifier",
    )
    sanitized = []
    for value in values:
        if not isinstance(value, dict) or any(not isinstance(value.get(field), str) for field in fields):
            continue
        sanitized.append({field: value[field] for field in fields})
    return sanitized


def _remove_matching_request(path: Path, request_id: str) -> None:
    try:
        request = json.loads(path.read_bytes())
    except (OSError, TypeError, ValueError):
        return
    if isinstance(request, dict) and request.get("request_id") == request_id:
        try:
            path.unlink()
        except OSError:
            pass


def _remove_matching_response(path: Path, request_id: str) -> None:
    try:
        response = json.loads(path.read_bytes())
    except (OSError, TypeError, ValueError):
        return
    if isinstance(response, dict) and response.get("request_id") == request_id:
        try:
            path.unlink()
        except OSError:
            pass
