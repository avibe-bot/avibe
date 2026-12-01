"""Single-use decisions for a session-bound ACP permission request."""

from collections.abc import Callable, Mapping
from typing import Any

from .client import JSONRPC_METHOD_NOT_FOUND, AcpRpcError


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
