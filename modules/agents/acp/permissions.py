"""Single-use decisions for a session-bound ACP permission request."""

from collections.abc import Callable, Mapping
from typing import Any

from .client import JSONRPC_METHOD_NOT_FOUND, AcpRpcError


def managed_permission_response(
    method: str,
    params: Mapping[str, Any],
    *,
    session_id: str | None,
    active: bool,
) -> dict[str, Any]:
    """Apply shared tool policy when the runtime peer supplies an actual tool name."""
    from core.agent_tool_policy import check_tool_call

    def denied(tool_call: Mapping[str, Any]) -> bool:
        name, raw_input = tool_call.get("name"), tool_call.get("rawInput")
        return bool(
            isinstance(name, str) and name.strip()
            and check_tool_call(name.strip(), dict(raw_input) if isinstance(raw_input, Mapping) else {}).denied
        )

    return permission_response(method, params, session_id=session_id, active=active, deny_tool=denied)


def permission_response(
    method: str,
    params: Mapping[str, Any],
    *,
    session_id: str | None,
    active: bool,
    deny_tool: Callable[[Mapping[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    if method != "session/request_permission":
        raise AcpRpcError(JSONRPC_METHOD_NOT_FOUND, f"Method not found: {method}")
    tool_call, options = params.get("toolCall"), params.get("options")
    if (
        not session_id or params.get("sessionId") != session_id
        or not isinstance(tool_call, Mapping) or not isinstance(tool_call.get("toolCallId"), str)
        or not tool_call["toolCallId"].strip()
        or not isinstance(options, list) or not options
        or any(not isinstance(option, Mapping) or option.get("kind") not in (
            "allow_once", "allow_always", "reject_once", "reject_always",
        ) or not isinstance(option.get("optionId"), str) or not option["optionId"].strip() for option in options)
    ):
        raise AcpRpcError(-32602, "Invalid session/request_permission shape")
    if not active:
        return {"outcome": {"outcome": "cancelled"}}
    denied = bool(deny_tool and deny_tool(tool_call))
    kind = "reject_once" if denied else "allow_once"
    for option in options:
        if option["kind"] == kind:
            return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
    if denied:
        return {"outcome": {"outcome": "cancelled"}}
    raise AcpRpcError(-32602, "Managed permission request has no allow-once option")
