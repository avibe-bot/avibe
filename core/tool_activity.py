"""Tool-step presentation from committed Vibey context, never from execution replay.

The versioned response capability is the adoption boundary. This pure projection
is shared by Activity's durable/live readers and the read-only SQL view. Storage
supplies only the response's own context interval; provider ids alone are not
call identities. Legacy/non-Vibey traces remain their own presentation source.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, NamedTuple
from urllib.parse import quote

from core.agent_core.hosted_continuations import pending_hosted
from core.agent_core.messages import (
    PROTOCOLS,
    STOP_REASONS,
    AssistantMessage,
    HostedToolBlock,
    ToolCallBlock,
    ToolResultMessage,
    message_from_dict,
)
from core.hosted_activity import hosted_line, native_activities, proxy_activity
from core.reply_enhancer import strip_silent_blocks

PROJECTION_KEY = "tool_projection"
SOURCE_KEY = "tool_call_source"
PROJECTION_VERSION = 1
ACTIVITY_FIELDS = ("order_micros", "order_index", "status", "started_at", "ended_at", "duration_ms")

_ASSISTANT_SUMMARY_KEYS = frozenset(
    {"role", "content", "origin", "stop_reason", "usage", "error_message", "source_identity"}
)
_ORIGIN_KEYS = frozenset({"provider", "api", "model"})
_USAGE_REQUIRED_KEYS = frozenset(
    {"input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"}
)
_USAGE_ALLOWED_KEYS = _USAGE_REQUIRED_KEYS | frozenset({"reasoning_tokens"})
_TOOL_CALL_KEYS = frozenset({"type", "id", "name", "arguments", "native_id", "signature"})
_TEXT_SIMPLE_KEYS = frozenset({"type", "text"})
_THINKING_SIMPLE_KEYS = frozenset({"type", "text", "signature"})


def private_topic_reply(name, arguments):
    if name != 'reply':
        return False
    from storage.agent_session_rows import is_partner_topic
    room = str(arguments.get('room') or '').strip()
    return room.startswith('avibe::channel::') and is_partner_topic(room.split('::')[2])


#: One ``vibe send`` and nothing else but a shorter output: new words, a changed message, or an emoji.
_CUT = r"(?:\ 2>&1)?(?:\ *\|\ *(?:head|tail)\ -(?:n\ ?)?[0-9]+)?\ *"
_HOW = r"(?:--no-reply|--edit|--react\ [^\s'\"$`;|&<>()]+)"
_SAYS = re.compile(
    rf"""\s*vibe\ send\ (?P<before>{_HOW}\ )?(?P<to>[A-Za-z][\w-]*)(?:/[1-9][0-9]*)?(?P<behind>\ {_HOW})?
    (?:{_CUT}|(?P<file>\ --text-file\ |\ *<\ *)[\w./~-]+{_CUT}|\ *<<\ *(?P<q>['"])(?P<end>\w+)(?P=q){_CUT}\n(?:(?!(?P=end)(?:\n|\Z)).*\n)*(?P=end))\s*""", re.X)


class Says(NamedTuple):
    """What a command says, and where: ``words``, a ``change`` of what stands there, or ``more``, whatever else it does."""

    how: str
    to: str = ""

    @property
    def in_topic(self) -> bool:
        from storage.agent_session_rows import is_partner_topic

        return is_partner_topic(self.to)


def says(name: str, arguments: Mapping[str, Any]) -> Says | None:
    """Whether a command does nothing but say something to somebody; None for a tool that cannot speak."""
    command = arguments.get("command") if name in ("bash", "powershell") else None
    if not isinstance(command, str):
        return None
    said = _SAYS.fullmatch(command)
    flags = f"{said['before'] or ''}{said['behind'] or ''}" if said else ""
    if not said or bool(said["file"] or said["end"]) == ("--react" in flags):  # Words come from somewhere, an emoji needs none.
        return Says("more")
    return Says("change" if "--edit" in flags or "--react" in flags else "words", said["to"])


def _reject_nonfinite_json(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _fast_summary_calls(model_msg: dict[str, Any]) -> list[tuple[int, str, bool]] | None:
    """Validate a JSON-decoded non-hosted AssistantMessage dict without deepcopy.

    Returns ``[(order_index, call_id, is_native), ...]`` when every field satisfies
    ``message_from_dict``'s exact invariants, or ``None`` so the caller falls back
    to ``message_from_dict`` (hosted blocks, hosted_summary, refs/citations,
    redacted thinking, or any non-standard/malformed shape).
    """
    if not (model_msg.keys() <= _ASSISTANT_SUMMARY_KEYS):
        return None
    stop_reason = model_msg.get("stop_reason")
    if type(stop_reason) is not str or stop_reason not in STOP_REASONS:
        return None
    origin = model_msg.get("origin")
    if type(origin) is not dict or origin.keys() != _ORIGIN_KEYS:
        return None
    provider = origin["provider"]
    api = origin["api"]
    model = origin["model"]
    if (
        type(provider) is not str
        or not provider
        or type(model) is not str
        or not model
        or type(api) is not str
        or api not in PROTOCOLS
    ):
        return None
    if "error_message" in model_msg:
        err = model_msg["error_message"]
        if type(err) is not str or not err:
            return None
    if "source_identity" in model_msg:
        source_identity = model_msg["source_identity"]
        if type(source_identity) is not str or not source_identity:
            return None
    if "usage" in model_msg:
        usage = model_msg["usage"]
        if type(usage) is not dict or not (_USAGE_REQUIRED_KEYS <= usage.keys() <= _USAGE_ALLOWED_KEYS):
            return None
        for count in usage.values():
            if type(count) is not int or count < 0:
                return None

    calls: list[tuple[int, str, bool]] = []
    for index, block in enumerate(model_msg["content"]):
        if type(block) is not dict:
            return None
        kind = block.get("type")
        if kind == "tool_call":
            if not (block.keys() <= _TOOL_CALL_KEYS):
                return None
            call_id = block.get("id")
            name = block.get("name")
            arguments = block.get("arguments")
            if (
                type(call_id) is not str
                or not call_id
                or type(name) is not str
                or not name
                or type(arguments) is not dict
            ):
                return None
            if "native_id" in block and (type(block["native_id"]) is not str or not block["native_id"]):
                return None
            if "signature" in block and (type(block["signature"]) is not str or not block["signature"]):
                return None
            if not private_topic_reply(name, arguments):
                calls.append((index, call_id, False))
        elif kind == "thinking":
            if not (block.keys() <= _THINKING_SIMPLE_KEYS) or type(block.get("text")) is not str:
                return None
            if "signature" in block and (type(block["signature"]) is not str or not block["signature"]):
                return None
        elif kind == "text":
            if block.keys() != _TEXT_SIMPLE_KEYS or type(block.get("text")) is not str:
                return None
        else:
            return None
    return calls


def project_response_summary(
    *,
    row_id: str,
    created_at: str | None,
    context_seq: Any,
    metadata: Mapping[str, Any],
    model_message_raw: Any,
) -> list[dict[str, Any]]:
    """Lightweight summary projection for ``list_turn_groups`` (no tool_result or formatting).

    Emits the exact same step identities, response anchors, timestamps, and order
    keys as ``project_response``, while skipping
    tool-result settlement, formatter rendering, and media resolution that
    group summaries never consume.
    """
    if capability(metadata) is None or context_seq is None or not model_message_raw:
        return []
    from_json_str = isinstance(model_message_raw, str)
    if from_json_str:
        try:
            model_msg = json.loads(model_message_raw, parse_constant=_reject_nonfinite_json)
        except (ValueError, TypeError):
            return []
    else:
        model_msg = model_message_raw
    if type(model_msg) is not dict or model_msg.get("role") != "assistant":
        return []
    raw_content = model_msg.get("content")
    if type(raw_content) is not list:
        return []
    if not any(type(block) is dict and block.get("type") in ("tool_call", "hosted_tool") for block in raw_content):
        return []

    calls = _fast_summary_calls(model_msg) if from_json_str else None
    if calls is None:
        try:
            message = message_from_dict(model_msg)
        except (ValueError, TypeError, KeyError, AttributeError):
            return []
        if not isinstance(message, AssistantMessage):
            return []
        calls = []
        deferred: dict[str, HostedToolBlock] | None = None
        for index, block in enumerate(message.content):
            if isinstance(block, ToolCallBlock):
                if not private_topic_reply(block.name, block.arguments):
                    calls.append((index, block.id, False))
            elif isinstance(block, HostedToolBlock):
                if deferred is None:
                    deferred = pending_hosted(message)
                if block.id not in deferred:
                    calls.append((index, block.id, True))

    if not calls:
        return []
    clock = response_clock(row_id, created_at or "")
    turn_id = metadata.get("turn_id")
    return [
        {
            "id": step_id(row_id, call_id),
            "turn_id": turn_id,
            "created_at": created_at,
            "response_id": row_id,
            "order_micros": clock + (-1 if is_native else 1),
            "order_index": index,
            "context_seq": context_seq,
            "says": None if is_native else _said_at(raw_content[index]),
        }
        for index, call_id, is_native in calls
    ]


def _said_at(block: Mapping[str, Any]) -> Says | None:
    return says(block.get("name"), object_value(block.get("arguments")))


def object_value(value: Any) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


def capability(metadata: Any) -> dict | None:
    value = object_value(metadata).get(PROJECTION_KEY)
    if (isinstance(value, dict) and type(value.get("version")) is int
            and value["version"] == PROJECTION_VERSION and value.get("backend") == "vibey"):
        return value
    return None


def source_link(response_id: str, call_id: str) -> dict:
    return {"version": PROJECTION_VERSION, "response_id": response_id, "call_id": call_id}


def step_id(response_id: str, call_id: str) -> str:
    return f"tool:{response_id}:{quote(call_id, safe='')}"


def linked_step(metadata: Any) -> str | None:
    source = object_value(metadata).get(SOURCE_KEY)
    if (isinstance(source, dict) and type(source.get("version")) is int
            and source["version"] == PROJECTION_VERSION
            and isinstance(source.get("response_id"), str) and source["response_id"]
            and isinstance(source.get("call_id"), str) and source["call_id"]):
        return step_id(source["response_id"], source["call_id"])
    return None


def relative_to(cwd: str) -> Callable[[str], str]:
    """The same path shortening used by the live IM tool formatter."""
    def relative(path: str) -> str:
        absolute = os.path.abspath(os.path.join(cwd, os.path.expanduser(path)) if cwd else os.path.expanduser(path))
        if not cwd:
            return absolute
        try:
            shown = os.path.relpath(absolute, cwd)
        except ValueError:
            return absolute
        return absolute if shown.startswith(os.path.join(os.pardir, os.pardir)) else shown
    return relative


def formatter_for(platform: str):
    from modules.im.formatters.avibe_formatter import AvibeFormatter
    from modules.im.formatters.discord_formatter import DiscordFormatter
    from modules.im.formatters.feishu_formatter import FeishuFormatter
    from modules.im.formatters.slack_formatter import SlackFormatter
    from modules.im.formatters.telegram_formatter import TelegramFormatter
    from modules.im.formatters.wechat_formatter import WeChatFormatter

    return {"discord": DiscordFormatter, "feishu": FeishuFormatter, "lark": FeishuFormatter,
            "slack": SlackFormatter, "telegram": TelegramFormatter, "wechat": WeChatFormatter}.get(platform, AvibeFormatter)()


def response_clock(row_id: str, created_at: str) -> int:
    if len(row_id) >= 19 and row_id[3] == "_":
        try:
            return int(row_id[4:19], 16)
        except ValueError:
            pass
    try:
        stamp = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        return int(stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).timestamp() * 1_000_000)
    except (TypeError, ValueError):
        return 0


def is_open_turn(turn: Mapping[str, Any] | None) -> bool:
    """Whether ``turn`` is a live, non-terminal durable Turn."""
    state = turn.get("state") if isinstance(turn, Mapping) else None
    return bool(state) and state != "terminal"


def apply_open_call_start_fallback(
    step: Mapping[str, Any],
    *,
    open_turn: bool,
) -> dict[str, Any]:
    """Fall back ``started_at`` to ``created_at`` for an open call in an open Turn.

    ``project_response()`` stays pure raw evidence (no fabricated timestamps); read-only
    diagnostic and Activity surfaces apply this zero-write fallback so a mid-command call
    whose ``ToolStarted`` did not write SQLite still exposes when the call was issued
    without altering ``status`` (``pending``) or fabricating timestamps on terminal,
    settled, or unknown calls.
    """
    if not open_turn or step.get("status") != "pending" or step.get("started_at") is not None:
        return dict(step)
    fallback = step.get("created_at")
    if not fallback:
        return dict(step)
    updated = {**step, "started_at": fallback}
    content = step.get("content")
    if isinstance(content, Mapping):
        activity = content.get("activity")
        if isinstance(activity, Mapping):
            updated["content"] = {**content, "activity": {**activity, "started_at": fallback}}
    return updated


def project_response(
    row: Mapping[str, Any], results: list[dict], turn: Mapping[str, Any] | None = None,
    *, formatters: dict[str, Any] | None = None,
) -> list[dict]:
    """Event-shaped steps, with explicit ordering and no assumed tool start.

    ``results`` contains only this Session's rows between this response and the
    next response, in context order. It never includes a fork child's settlement.
    Malformed/unknown response shapes retain their real compatibility traces.
    """
    metadata = object_value(row.get("metadata_json"))
    cap = capability(metadata)
    if cap is None or row.get("context_seq") is None:
        return []
    try:
        message = message_from_dict(object_value(row.get("content_json"))["model"]["message"])
    except (ValueError, TypeError, KeyError, AttributeError):
        return []
    if not isinstance(message, AssistantMessage):
        return []
    platform = str(cap.get("platform") or row.get("platform") or "avibe")
    if formatters is None:
        formatter = formatter_for(platform)
    else:
        if platform not in formatters:
            formatters[platform] = formatter_for(platform)
        formatter = formatters[platform]
    states = object_value(cap.get("calls"))
    settled = {}
    for result in results:
        payload = object_value(result.get("content_json"))
        try:
            parsed = message_from_dict(payload.get("message") or {})
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        if isinstance(parsed, ToolResultMessage):
            details = object_value(payload.get("details"))
            if parsed.hosted is not None and details.get("hosted_route_switch") == "native_interrupted":
                parsed = replace(parsed, hosted=replace(parsed.hosted, route_switch="native_interrupted"))
            settled.setdefault(parsed.tool_call_id, (parsed, result, details))
    names = object_value(cap.get("source_names"))
    native = {activity.call_id: activity for activity in native_activities(message, source_names=names.get, response_id=row["id"])}
    clock = response_clock(row["id"], row.get("created_at") or "")
    projected = []
    for index, block in enumerate(message.content):
        if not isinstance(block, (ToolCallBlock, HostedToolBlock)):
            continue
        is_native = isinstance(block, HostedToolBlock)
        if not is_native and private_topic_reply(block.name, block.arguments):
            continue
        call_id = block.id
        state = object_value(states.get(call_id))
        activity = native.get(call_id) if is_native else None
        if is_native and activity is None:
            # Deferred hosted exchanges are not display calls (same rule as IM).
            continue
        started = state.get("started_at")
        ended = None
        duration = state.get("duration_ms")
        result = settled.get(call_id) if not is_native else None
        media_tokens = object_value(metadata.get("hosted_media")) if is_native else {}
        if result is not None:
            media_tokens = object_value(object_value(result[1].get("metadata_json")).get("hosted_media"))
        if activity is not None:
            interrupted = activity.status == "incomplete" or (
                activity.status == "pending" and (activity.interruption or (turn and turn.get("state") == "terminal"))
            )
            status = "interrupted" if interrupted else activity.status
        elif result is not None:
            parsed, result_row, details = result
            status = "failed" if parsed.is_error else "completed"
            if details.get("recovered") and parsed.is_error:
                status = "interrupted"
            ended = state.get("ended_at") or result_row.get("created_at")
            if parsed.hosted is not None:
                call_names = object_value(state.get("source_names"))
                source_states = state.get("source_states")
                activity = proxy_activity(
                    block, parsed.hosted, source_names=call_names.get,
                    source_state=source_states.get if isinstance(source_states, dict) else None,
                    duration_ms=duration,
                )
        elif turn and turn.get("state") == "terminal":
            status = "interrupted"
        else:
            status = "running" if started else "pending" if turn and turn.get("state") else "unknown"
        if activity is not None:
            text = hosted_line(activity, str(cap.get("language") or "en"), escape=formatter.escape_special_chars)
            hosted = activity.to_payload()
            # The same retained-window retry evidence used for legacy native cards.
            if is_native and activity.interruption and cap.get("retried"):
                hosted["retried"] = True
        else:
            text = formatter.format_toolcall(block.name, dict(block.arguments), get_relative_path=relative_to(str(cap.get("cwd") or "")))
            hosted = None
        if "<silent" in text.lower():
            text = strip_silent_blocks(text)
        if not text.strip():
            continue
        facts = {
            "order_micros": clock + (-1 if is_native else 1), "order_index": index,
            "status": status, "started_at": started, "ended_at": ended, "duration_ms": duration,
        }
        projected.append({
            "id": step_id(row["id"], call_id), "session_id": row.get("session_id"),
            "scope_id": row.get("scope_id"), "platform": row.get("platform"),
            "agent_name": row.get("author_name"), "backend": "vibey", "event_type": "tool_call",
            "visibility": "trace", "turn_id": metadata.get("turn_id"), "text": text,
            "created_at": row.get("created_at"), "updated_at": ended or started or row.get("created_at"),
            "content": {"kind": "toolcall", "activity": facts, **({"hosted": hosted} if hosted else {})},
            "metadata": {SOURCE_KEY: source_link(row["id"], call_id),
                         **({"turn_id": metadata["turn_id"]} if metadata.get("turn_id") else {}),
                         **({"precedes_message_id": row["id"]} if is_native else {})},
            "response_id": row["id"], "call_id": call_id, "context_seq": row["context_seq"],
            "name": block.tool if is_native else block.name,
            "_media_tokens": media_tokens,
            "arguments": None if is_native else dict(block.arguments),
            "says": None if is_native else says(block.name, block.arguments),
            **facts,
        })
    return projected
