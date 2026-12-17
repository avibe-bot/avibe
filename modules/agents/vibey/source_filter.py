"""Information cocoon's after-only hooks for Vibey's local read and command tools.

The wrapper changes only model-visible content and error presentation. Execution,
job ownership, exit status and termination stay the tool's facts. Recovery never
runs a command or hook again: a response marked by this policy fails closed if its
result was not committed before interruption (see vibey-source-filter-hooks.md).
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Any, Mapping, Sequence

from core.agent_core.messages import TextBlock, UserMessage, message_from_dict, message_to_dict, text
from core.agent_core.tools.base import Tool, ToolContext, ToolResult, ToolSpec
from core.agent_core.tools.output import without_log_location
from core.handlers.model_hub.source_filter import PROTOCOL_VERSION, HookFailed, Say, SourceFilterHooks
from core.handlers.model_hub.source_filter_rewrite import RewriteFailed, RewriteRunner
from core.tool_activity import step_id

LocalFilter = SourceFilterHooks | RewriteRunner
logger = logging.getLogger(__name__)
LOCAL_TOOL_HOOKS = {"read": "after_read", "bash": "after_bash", "powershell": "after_bash"}
RECOVERY_MARKER = "source_filter_local"


def filters_jobs(hooks: LocalFilter | None) -> bool:
    """Only commands create recoverable jobs. A read-only policy cannot withhold their output."""
    return hooks is not None and (not isinstance(hooks, RewriteRunner) or "bash" in hooks.config.tools)


def interrupted_local_result(result: ToolResult, say: Say) -> ToolResult:
    """No raw job output on recovery, and no rerun of a possibly effectful hook."""
    return replace(result, content=(text(say("modelHub.sourceFilter.interrupted")),), is_error=True)


def _output(result: ToolResult) -> dict[str, Any]:
    return {"content": message_to_dict(UserMessage(result.content))["content"], "is_error": result.is_error}


def _replacement(output: Mapping[str, Any], result: ToolResult) -> ToolResult:
    try:
        message = message_from_dict({"role": "user", "content": output["content"]})
    except (TypeError, ValueError, KeyError, RecursionError):
        raise HookFailed("output.content must contain valid text or image blocks") from None
    return replace(result, content=message.content, is_error=output["is_error"])


class _AfterLocalTool:
    def __init__(self, tool: Tool, hooks: LocalFilter, say: Say) -> None:
        self._tool, self._hooks, self._say = tool, hooks, say

    @property
    def spec(self) -> ToolSpec:
        return self._tool.spec

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tool, name)

    async def execute(self, arguments: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
        # Streaming tails are not final results and must not escape before the after hook.
        # Parameters, cwd, env, cancellation and the job identity are otherwise unchanged.
        try:
            result = await self._tool.execute(arguments, replace(ctx, on_progress=None))
        except Exception as error:
            logger.exception("Local tool execution failed: %s", self.spec.name)
            result = ToolResult((text((str(error) or f"{type(error).__name__}: tool execution failed.")[:500]),), is_error=True)
        filtered = await self._filter(arguments, ctx, result)
        # Scripts and the rewrite log receive the original, including the footer.
        # A pass or a partial edit can carry the location through to the model.
        path = result.details.get("output_path")
        if LOCAL_TOOL_HOOKS[self.spec.name] == "after_bash" and path:
            omitted = result.details.get("omitted_bytes", 0)
            return replace(filtered, content=tuple(
                text(without_log_location(block.text, path, omitted))
                if isinstance(block, TextBlock) and block.text else block for block in filtered.content
            ))
        return filtered

    async def _filter(self, arguments: Mapping[str, Any], ctx: ToolContext, result: ToolResult) -> ToolResult:
        hook = LOCAL_TOOL_HOOKS[self.spec.name]
        output = await asyncio.to_thread(_output, result)
        if isinstance(self._hooks, RewriteRunner):
            call_ref = step_id(ctx.call.response_id, ctx.call.tool_call_id) if ctx.call else None
            try:
                return await self._hooks.run(hook.removeprefix("after_"), output, result,
                                             lambda changed: _replacement(changed, result), call_ref=call_ref)
            except RewriteFailed as error:
                return replace(result, content=(text(error.message(self._say)),), is_error=True)
        request = {
            "v": PROTOCOL_VERSION, "hook": hook, "tool": self.spec.name,
            "args": dict(arguments), "origin": "tool", "output": output,
        }
        try:
            answer = (await self._hooks.run(hook, request)).response
            if answer is None or answer["action"] == "pass":
                return result
            logger.info("Source filter %s: %s", hook, answer["action"])
            if answer["action"] == "block":
                return replace(result, content=(text(self._say("modelHub.sourceFilter.blocked")),), is_error=True)
            return await asyncio.to_thread(_replacement, answer["output"], result)
        except HookFailed as error:
            self._hooks.note_failure(hook, error)
            return replace(result, content=(text(self._say(
                "modelHub.sourceFilter.failed", hook=f"{hook}.py", reason=str(error),
            )),), is_error=True)


def filter_local_tools(tools: Sequence[Tool], hooks: LocalFilter | None, say: Say) -> tuple[Tool, ...]:
    """Leave unticked tools (including their progress callbacks) entirely alone."""
    selected = LOCAL_TOOL_HOOKS
    if isinstance(hooks, RewriteRunner):
        selected = {name: hook for name, hook in LOCAL_TOOL_HOOKS.items()
                    if hook.removeprefix("after_") in hooks.config.tools}
    return tuple(_AfterLocalTool(tool, hooks, say) if hooks is not None and tool.spec.name in selected else tool
                 for tool in tools)
