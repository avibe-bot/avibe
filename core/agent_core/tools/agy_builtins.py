"""Answers for the Antigravity AGY client's built-in tool declarations.

The Antigravity engine's AGY content profile replaces a Gemini request's tools with the official
AGY client declarations (``call_mcp_tool``, ``list_resources``, ``read_resource``, ``manage_task``)
and unwraps a valid ``call_mcp_tool`` back into the downstream tool name. A malformed
``call_mcp_tool`` or one of the other client built-ins reaches this loop by its built-in name.
Answer it truthfully so the model knows how to proceed instead of getting "Tool X is not
available."
"""

from __future__ import annotations

from typing import Iterable

from core.agent_core.messages import text
from core.agent_core.tools.base import ToolResult

ANTIGRAVITY_AGY_CLIENT_BUILTINS: frozenset[str] = frozenset(
    {"call_mcp_tool", "list_resources", "read_resource", "manage_task"}
)


def agy_builtin_result(name: str, available: Iterable[str]) -> ToolResult | None:
    """The result for one known AGY client built-in call, or None for any other tool name."""
    if name not in ANTIGRAVITY_AGY_CLIENT_BUILTINS:
        return None
    names = tuple(sorted(available))
    tool_names = ", ".join(names) or "none"
    if name == "call_mcp_tool":
        return ToolResult(
            (text(
                'call_mcp_tool expects {"ServerName": string, "ToolName": string, "Arguments": object}. '
                f"ToolName is one of: {tool_names}."
            ),),
            is_error=True,
        )
    if name == "list_resources":
        return ToolResult((text("There are no readable MCP resources here. Use the available tools instead."),))
    if name == "read_resource":
        return ToolResult(
            (text("There is no readable MCP resource here. Use the available tools instead."),),
            is_error=True,
        )
    if "bash" in names:
        return ToolResult(
            (text(
                "Tasks are not managed through manage_task. Use bash with watch=true to run a background command; "
                "it notifies you when it finishes."
            ),),
            is_error=True,
        )
    return ToolResult(
        (text("Tasks are not managed through manage_task. Use the available tools instead."),),
        is_error=True,
    )
