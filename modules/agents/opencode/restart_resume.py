"""Project OpenCode native progress into the shared Turn resume checkpoint."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable

from core.restart_resume import OpenCodeOwnerIdentity


_HIGH_RISK_SHELL = re.compile(
    r"\b(?:git\s+(?:push|merge)|gh\s+(?:pr\s+merge|release)|"
    r"(?:flash|dfu-util|esptool|avrdude)\b|"
    r"(?:send|publish|release|pay|transfer|chmod|chown)\b|"
    r"rm\s+-[^\n]*r)\b",
    re.IGNORECASE,
)
_READ_ONLY_TOOLS = frozenset({"read", "glob", "grep", "search", "list", "webfetch"})
_LOCAL_CHANGE_TOOLS = frozenset({"write", "edit", "patch"})


def _snapshot(poll_info: Any) -> dict[str, Any]:
    value = getattr(poll_info, "processing_indicator", None)
    return value if isinstance(value, dict) else {}


def logical_turn_id(poll_info: Any) -> str:
    steering = _snapshot(poll_info).get("opencode_native_steering")
    if not isinstance(steering, dict):
        return ""
    return str(steering.get("logical_turn_id") or "").strip()


def agent_session_id(poll_info: Any) -> str:
    steering = _snapshot(poll_info).get("opencode_native_steering")
    if isinstance(steering, dict):
        value = str(steering.get("target_session_id") or "").strip()
        if value:
            return value
    return str(getattr(poll_info, "base_session_id", "") or "").strip()


def owner_identity(poll_info: Any) -> OpenCodeOwnerIdentity:
    native_session = str(getattr(poll_info, "opencode_session_id", "") or "").strip()
    generation = str(_snapshot(poll_info).get("opencode_generation_id") or "").strip()
    return OpenCodeOwnerIdentity.create(native_session, generation)


def native_turn_id(poll_info: Any) -> str:
    return owner_identity(poll_info).native_turn_id


def _risk(tool: str, state: dict[str, Any]) -> str:
    lowered = tool.lower()
    if lowered in _READ_ONLY_TOOLS:
        return "read_only"
    if lowered in _LOCAL_CHANGE_TOOLS:
        return "local_change"
    if lowered in {"bash", "shell"}:
        tool_input = state.get("input")
        command = str(
            tool_input.get("command") or ""
            if isinstance(tool_input, dict)
            else tool_input or ""
        )
        return "external_high" if _HIGH_RISK_SHELL.search(command) else "local_change"
    return "unknown"


def _summary(value: Any) -> str | None:
    if value in (None, "", {}, []):
        return None
    try:
        rendered = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError, RecursionError):
        rendered = str(value)
    return rendered[:1000]


def _message_id(message: dict[str, Any]) -> str:
    info = message.get("info")
    return str(info.get("id") or "") if isinstance(info, dict) else ""


def _effects(
    messages: Iterable[dict[str, Any]],
    *,
    native_session_id: str,
    turn_id: str,
) -> list[dict[str, Any]]:
    projected: list[dict[str, Any]] = []
    for message in messages:
        info = message.get("info")
        info = info if isinstance(info, dict) else {}
        message_id = str(info.get("id") or "")
        for part in message.get("parts", []) or []:
            if not isinstance(part, dict) or part.get("type") != "tool":
                continue
            part_id = str(part.get("id") or "")
            call_id = str(part.get("callID") or part_id).strip()
            if not call_id:
                continue
            state = part.get("state")
            state = state if isinstance(state, dict) else {}
            status = str(state.get("status") or "").lower()
            if status in {"completed", "complete", "done"}:
                effect_state = "committed_error" if state.get("error") else "committed_success"
            elif status in {"error", "failed"}:
                effect_state = "committed_error"
            else:
                effect_state = "started"
            tool = str(part.get("tool") or part.get("name") or "tool")
            effect = {
                "effect_id": json.dumps(
                    [native_session_id, turn_id, call_id],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                "native_call_id": call_id,
                "native_message_id": message_id,
                "native_part_id": part_id,
                "tool": tool,
                "state": effect_state,
                "risk": _risk(tool, state),
            }
            if input_summary := _summary(state.get("input")):
                effect["input_summary"] = input_summary
            if result_summary := _summary(
                state.get("output") if "output" in state else state.get("error")
            ):
                effect["result_summary"] = result_summary
            projected.append(effect)
    return projected


def checkpoint(
    poll_info: Any,
    messages: Iterable[dict[str, Any]] = (),
    *,
    baseline_message_ids: Iterable[str] = (),
) -> dict[str, Any] | None:
    turn_id = logical_turn_id(poll_info)
    session_id = agent_session_id(poll_info)
    if not turn_id or not session_id:
        return None
    baseline_ids = {str(message_id) for message_id in baseline_message_ids if message_id}
    rows = [
        message
        for message in messages
        if _message_id(message) not in baseline_ids
    ]
    assistant = [
        message
        for message in rows
        if isinstance(message.get("info"), dict)
        and message["info"].get("role") == "assistant"
        and message["info"].get("id")
    ]
    last_info = assistant[-1]["info"] if assistant else {}
    cursor = str(last_info.get("id") or "")
    native_session = str(getattr(poll_info, "opencode_session_id", "") or "")
    effects = _effects(
        rows,
        native_session_id=native_session,
        turn_id=turn_id,
    )
    progress_shape = {
        "cursor": cursor,
        "completed": bool((last_info.get("time") or {}).get("completed")),
        "finish": last_info.get("finish"),
        "error": bool(last_info.get("error")),
        "effects": [(item["effect_id"], item["state"]) for item in effects],
    }
    progress_mark = hashlib.sha256(
        json.dumps(progress_shape, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    effects_digest = hashlib.sha256(
        json.dumps(effects, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    snapshot = _snapshot(poll_info)
    owner = owner_identity(poll_info)
    return {
        "turn_id": turn_id,
        "session_id": session_id,
        "backend": "opencode",
        "resume_kind": "attach_existing_poll",
        "start_attempt_id": str(snapshot.get("delivery_start_attempt_id") or ""),
        "native_session_id": owner.native_session_id,
        "native_turn_id": owner.native_turn_id,
        "native_generation_id": owner.generation_id,
        "native_protocol": str(snapshot.get("opencode_protocol") or ""),
        "model_cursor": cursor or None,
        "progress_mark": progress_mark,
        "effects_digest": effects_digest,
        "observed_effect_count": len(effects),
        "observed_started_effect_count": sum(
            item["state"] == "started" for item in effects
        ),
        "observed_committed_effect_count": sum(
            item["state"] in {"committed_success", "committed_error"}
            for item in effects
        ),
        "effects": effects,
        "emitted_native_item_ids": sorted(
            str(item) for item in getattr(poll_info, "emitted_assistant_messages", []) if item
        ),
    }


async def persist(
    controller: Any,
    poll_info: Any,
    messages: Iterable[dict[str, Any]] = (),
) -> dict[str, Any] | None:
    """Ask the durable Turn owner to write this adapter's progress projection."""

    projected = checkpoint(poll_info, messages)
    if projected is None:
        return None
    manager = getattr(controller, "session_turns", None)
    writer = getattr(manager, "record_turn_resume_checkpoint", None)
    if not callable(writer):
        return None
    return await writer(projected)
