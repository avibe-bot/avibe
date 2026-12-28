"""Durable restart-resume evidence for one logical Turn.

The checkpoint is recovery evidence, not a second Turn owner. Ownership remains
in ``session_turns`` and ``message_deliveries``; this record only tells a
backend adapter where committed progress stopped and which exact effects must
not be replayed.
"""

from __future__ import annotations

import json
import hashlib
from typing import Any, Iterable

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, Engine

from config.json_time import json_dumps, utc_now_iso
from storage.models import runtime_records


RECORD_TYPE = "turn_resume_checkpoint"
VERSION = 1
_COMMITTED_STATES = frozenset({"committed_success", "committed_error"})
_EFFECT_STATES = frozenset({"started", *_COMMITTED_STATES})
_SUMMARY_LIMIT = 256
_IDENTITY_LIMIT = 256
_LABEL_LIMIT = 96
MAX_EFFECTS = 32
_OBSOLETE_RESTART_KEYS = frozenset(
    {
        "restart_observations",
        "restart_process",
        "restart_progress_mark",
        "restart_response_seq",
    }
)


def _bounded(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text[:_SUMMARY_LIMIT]


def _identity(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    if len(text) <= _IDENTITY_LIMIT:
        return text
    return f"sha256:{hashlib.sha256(text.encode('utf-8')).hexdigest()}"


def _effect(effect: dict[str, Any]) -> dict[str, Any] | None:
    effect_id = str(_identity(effect.get("effect_id")) or "").strip()
    state = str(effect.get("state") or "").strip()
    if not effect_id or state not in _EFFECT_STATES:
        return None
    normalized = {
        "effect_id": effect_id,
        "state": state,
        "tool": str(effect.get("tool") or "tool")[:_LABEL_LIMIT],
        "risk": str(effect.get("risk") or "unknown")[:_LABEL_LIMIT],
    }
    for key in ("native_call_id", "native_message_id", "native_part_id"):
        if value := _identity(effect.get(key)):
            normalized[key] = value
    for key in ("result_summary", "input_summary"):
        if value := _bounded(effect.get(key)):
            normalized[key] = value
    return normalized


def _merge_effects(
    previous: Iterable[dict[str, Any]],
    current: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for candidate in (*list(previous), *list(current)):
        normalized = _effect(candidate)
        if normalized is None:
            continue
        effect_id = normalized["effect_id"]
        old = merged.get(effect_id)
        if old is None:
            order.append(effect_id)
            merged[effect_id] = normalized
            continue
        if old["state"] in _COMMITTED_STATES and normalized["state"] == "started":
            continue
        merged[effect_id] = {**old, **normalized}
        order.remove(effect_id)
        order.append(effect_id)
    ordered = [merged[effect_id] for effect_id in order]
    if len(ordered) <= MAX_EFFECTS:
        return ordered
    started = [
        effect["effect_id"]
        for effect in ordered
        if effect["state"] == "started"
    ]
    started_ids = set(started)
    if len(started) >= MAX_EFFECTS:
        keep = set(started[-MAX_EFFECTS:])
    else:
        committed_slots = MAX_EFFECTS - len(started)
        committed_ids = [
            effect["effect_id"]
            for effect in ordered
            if effect["state"] in _COMMITTED_STATES
        ]
        keep = started_ids | set(committed_ids[-committed_slots:])
    return [effect for effect in ordered if effect["effect_id"] in keep]


def compact(checkpoint: dict[str, Any]) -> dict[str, Any]:
    """Bound a backend projection before entering SQLite's writer lock."""

    payload = dict(checkpoint)
    effects = payload.get("effects")
    payload["effects"] = _merge_effects(
        [],
        effects if isinstance(effects, list) else [],
    )
    for key in _OBSOLETE_RESTART_KEYS:
        payload.pop(key, None)
    for key in ("model_cursor", "progress_mark", "effects_digest"):
        if key in payload:
            payload[key] = _identity(payload.get(key))
    for key in ("manual_reason",):
        if key in payload:
            payload[key] = _identity(payload.get(key))
    if "manual_required" in payload:
        payload["manual_required"] = bool(payload["manual_required"])
    for key in (
        "observed_effect_count",
        "observed_started_effect_count",
        "observed_committed_effect_count",
    ):
        if key in payload:
            try:
                payload[key] = max(0, int(payload[key]))
            except (TypeError, ValueError):
                payload.pop(key, None)
    return payload


def _decode(payload_json: Any) -> dict[str, Any] | None:
    try:
        payload = json.loads(str(payload_json or "{}"))
    except (TypeError, ValueError, RecursionError):
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("version") != VERSION
        or not str(payload.get("turn_id") or "").strip()
        or not str(payload.get("session_id") or "").strip()
        or not str(payload.get("backend") or "").strip()
    ):
        return None
    effects = payload.get("effects")
    if not isinstance(effects, list):
        return None
    payload = dict(payload)
    payload["effects"] = _merge_effects([], effects)
    for key in _OBSOLETE_RESTART_KEYS:
        payload.pop(key, None)
    return payload


def get_in_connection(conn: Connection, turn_id: str) -> dict[str, Any] | None:
    payload_json = conn.scalar(
        select(runtime_records.c.payload_json).where(
            runtime_records.c.record_type == RECORD_TYPE,
            runtime_records.c.record_key == str(turn_id),
        )
    )
    return _decode(payload_json)


def upsert_in_connection(
    conn: Connection,
    checkpoint: dict[str, Any],
) -> dict[str, Any]:
    turn_id = str(checkpoint.get("turn_id") or "").strip()
    session_id = str(checkpoint.get("session_id") or "").strip()
    backend = str(checkpoint.get("backend") or "").strip()
    if not turn_id or not session_id or not backend:
        raise ValueError("resume checkpoint requires turn_id, session_id, and backend")
    checkpoint = compact(checkpoint)
    previous = get_in_connection(conn, turn_id) or {}
    effects = checkpoint["effects"]
    payload = {
        **previous,
        **checkpoint,
        "version": VERSION,
        "turn_id": turn_id,
        "session_id": session_id,
        "backend": backend,
        "effects": _merge_effects(previous.get("effects", []), effects),
    }
    for key in _OBSOLETE_RESTART_KEYS:
        payload.pop(key, None)
    now = utc_now_iso()
    values = {
        "id": f"runtime::{RECORD_TYPE}::{turn_id}",
        "record_type": RECORD_TYPE,
        "record_key": turn_id,
        "scope_id": None,
        "session_anchor": session_id,
        "workdir": None,
        "payload_json": json_dumps(payload),
        "expires_at": None,
        "created_at": now,
        "updated_at": now,
    }
    stmt = sqlite_insert(runtime_records).values(**values)
    conn.execute(
        stmt.on_conflict_do_update(
            index_elements=[runtime_records.c.record_type, runtime_records.c.record_key],
            set_={
                "session_anchor": stmt.excluded.session_anchor,
                "payload_json": stmt.excluded.payload_json,
                "updated_at": stmt.excluded.updated_at,
            },
        )
    )
    return payload


def delete_in_connection(conn: Connection, turn_id: str) -> bool:
    result = conn.execute(
        delete(runtime_records).where(
            runtime_records.c.record_type == RECORD_TYPE,
            runtime_records.c.record_key == str(turn_id),
        )
    )
    return bool(result.rowcount)


def restart_effects(checkpoint: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Expose crash semantics without weakening the persisted monotonic state.

    A call observed only as ``started`` may have committed its side effect
    before the process died. Adapters must inspect or defer it; they may never
    treat it as not started.
    """

    effects = (checkpoint or {}).get("effects")
    if not isinstance(effects, list):
        return []
    return [
        {
            **effect,
            "state": (
                "started_unknown"
                if effect.get("state") == "started"
                else effect.get("state")
            ),
        }
        for effect in effects
        if isinstance(effect, dict)
    ]


def latest_effect_step(checkpoint: dict[str, Any] | None) -> str:
    """Describe the last bounded effect without claiming whether it completed."""

    effects = restart_effects(checkpoint)
    if not effects:
        return "OpenCode"
    effect = effects[-1]
    tool = str(effect.get("tool") or "tool")
    summary = str(effect.get("input_summary") or "").strip()
    return f"{tool}: {summary}" if summary else tool


class SQLiteTurnResumeCheckpointStore:
    """Small engine-bound facade for checkpoint reads and writes."""

    def __init__(self, engine: Engine):
        self.engine = engine

    def get(self, turn_id: str) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            return get_in_connection(conn, turn_id)

    def upsert(self, checkpoint: dict[str, Any]) -> dict[str, Any]:
        with self.engine.begin() as conn:
            return upsert_in_connection(conn, checkpoint)

    def delete(self, turn_id: str) -> bool:
        with self.engine.begin() as conn:
            return delete_in_connection(conn, turn_id)
