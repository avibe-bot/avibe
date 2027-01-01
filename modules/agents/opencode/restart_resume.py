"""Project OpenCode native progress into the shared Turn resume checkpoint."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any, Iterable

from storage.opencode_owner import native_id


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


def native_turn_id(poll_info: Any) -> str:
    native_session = str(getattr(poll_info, "opencode_session_id", "") or "").strip()
    generation = str(_snapshot(poll_info).get("opencode_generation_id") or "").strip()
    return native_id(native_session, generation)


async def interrupted_prompt(server: Any, session: str, directory: str, generation: str, attempt: str) -> bool:
    """A stopped generation, not failure to bind it. V1 has no durable prompt inbox."""
    from .client import native_message_id_for_attempt, writes_stable_v1_message_id
    from .server import recorded_attempt_stopped

    if (not writes_stable_v1_message_id(server) or generation == server.generation_id
            or not await asyncio.to_thread(recorded_attempt_stopped, generation, attempt)):
        return False
    user = native_message_id_for_attempt(attempt)
    conversation = await server.get_session(session, directory, raise_on_error=True)
    if (not conversation or conversation.get("id") != session or conversation.get("directory") != directory
            or conversation.get("parentID") or (conversation.get("time") or {}).get("archived")):
        return False
    history = await server.list_messages(session, directory)
    ids = [item["info"]["id"] for item in history]
    if not all(ids) or len(ids) != len(set(ids)) or user not in ids:
        return False
    prompt, *responses = history[ids.index(user):]
    if (not responses or prompt["info"].get("role") != "user" or prompt["info"].get("sessionID") != session
            or not any(p.get("type") == "text" and p.get("id") == "prt_" + attempt[4:] for p in prompt["parts"])):
        return False
    for response in responses:
        info = response["info"]
        if (info.get("role") != "assistant" or info.get("parentID") != user or info.get("sessionID") != session
                or info.get("error") or info.get("finish") not in (None, "tool-calls")):
            return False
        tools = [p for p in response["parts"] if p.get("type") == "tool"]
        if not tools or any(not p.get("callID") or p.get("tool") in (None, "task", "question") for p in tools):
            return False
        if response is not responses[-1]:
            if any(p["state"]["status"] not in ("completed", "error") for p in tools):
                return False
        elif (len(tools) != 1 or tools[0]["state"]["status"] != "running"
              or tools[0]["tool"] != "bash" or not tools[0]["state"].get("input", {}).get("command")
              or any(p.get("type") == "text" and p.get("text") for p in response["parts"])):
            return False
    if not await asyncio.to_thread(recorded_attempt_stopped, generation, attempt, response=responses[-1]):
        return False
    status = await server.get_session_status(session, directory)
    return status is None or status.get("type") == "idle"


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
    return {
        "turn_id": turn_id,
        "session_id": session_id,
        "backend": "opencode",
        "resume_kind": "attach_existing_poll",
        "start_attempt_id": str(snapshot.get("delivery_start_attempt_id") or ""),
        "native_session_id": native_session,
        "native_turn_id": native_turn_id(poll_info),
        "native_generation_id": str(snapshot.get("opencode_generation_id") or ""),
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
