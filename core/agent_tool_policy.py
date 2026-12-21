"""Cross-backend policy for backend-native, session-only background tools.

Some agent backends expose primitives that schedule work inside the CLI process
itself: background subagents, self-scheduled wakeups, in-session cron jobs, and
multi-agent workflows. Their results are delivered only while that process is
alive, so anything still pending when the session ends is lost silently — the
user is never told, and the work is not recorded anywhere Avibe can inspect.

Avibe Harness already provides durable equivalents for every one of them
(``vibe agent run``, ``vibe task add``, ``vibe watch add``), which survive
restarts, record an ``agent_runs`` row, and deliver through a callback. The
system prompt asks agents to prefer the Harness, but instruction alone is not
enough: an agent that reaches for the backend-native tool anyway produces work
that quietly disappears.

A background shell is session-only for the same reason, but its background form
is overwhelmingly used for work that finishes inside the turn, so it is advised
rather than denied: the call proceeds with a note pointing at `vibe watch add`
for anything that might outlive the turn.

This module owns the decision. Backends adapt it to whatever enforcement seam
they have:

- Claude Code: an in-process SDK ``PreToolUse`` hook (see
  ``core/handlers/session_handler.py``), plus ``disallowed_tools`` as a
  name-level backstop.
- Codex / OpenCode: no session-only background primitives exist today, so
  nothing is gated. When one is added, register its tool name here and it is
  covered without touching this logic again.

The policy is intentionally pure — no SDK imports, no I/O — so it can be tested
directly and reused by any backend adapter.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

_HARNESS_HINT = (
    "Avibe Harness records the run in `agent_runs` and delivers the result "
    "through a callback, so it survives a restart."
)


@dataclass(frozen=True)
class ToolPolicyDecision:
    """Outcome of a policy check for one tool call.

    Three shapes: allowed and silent, allowed with ``advice`` attached, or
    denied with a ``reason``. The middle one exists for tools whose background
    form is legitimate inside a turn but lossy across one — a hard block there
    would cost more than it saves.
    """

    allowed: bool
    reason: str = ""
    advice: str = ""

    @property
    def denied(self) -> bool:
        return not self.allowed


ALLOWED = ToolPolicyDecision(allowed=True)


def _deny(reason: str) -> ToolPolicyDecision:
    return ToolPolicyDecision(allowed=False, reason=reason)


def _advise(advice: str) -> ToolPolicyDecision:
    return ToolPolicyDecision(allowed=True, advice=advice)


def runs_in_background(
    tool_name: str,
    tool_input: Optional[Dict[str, Any]] = None,
) -> bool:
    """Whether one tool call detaches from the turn that issued it.

    ``Agent`` runs in the background by default, so only an explicit false is
    synchronous; ``Workflow`` always runs in the background; every other tool
    is foreground unless the call explicitly asks for background.
    """

    flag = tool_input.get("run_in_background") if isinstance(tool_input, dict) else None
    if tool_name == "Workflow":
        return True
    if tool_name == "Agent":
        return flag is not False
    return flag is True


def _check_agent(tool_input: Dict[str, Any]) -> ToolPolicyDecision:
    if not runs_in_background("Agent", tool_input):
        return ALLOWED
    return _deny(
        "A background subagent dies with this agent process and its result is "
        "never delivered.\n"
        "Use the durable Harness instead:\n"
        "  vibe agent run --agent <name> --message-file <path> "
        "--callback-session-id $AVIBE_SESSION_ID\n"
        "A synchronous subagent is still fine — re-call this tool with "
        "run_in_background: false when you need the result in this same turn. "
        "This does not force you to work serially: several synchronous calls "
        "issued in one message run concurrently and all return in that same "
        "turn, so fan-out-and-synthesize needs no background mode. Background "
        "buys only the ability to outlive the turn, which is exactly the part "
        "that gets lost.\n"
        f"{_HARNESS_HINT}"
    )


def _check_schedule_wakeup(tool_input: Dict[str, Any]) -> ToolPolicyDecision:
    # Ending an already-running loop must stay reachable.
    if tool_input.get("stop") is True:
        return ALLOWED
    return _deny(
        "A self-scheduled wakeup is session-only and never fires once this "
        "agent process exits.\n"
        "Use the durable Harness instead:\n"
        "  vibe task add --at <ISO-8601> --message-file - <<'MSG_END'   # one-shot\n"
        "  vibe task add --cron \"<expr>\" --message-file - <<'MSG_END'   # recurring\n"
        '  vibe task add --cron "<expr>" --shell "<cmd>"   (command, no Agent turn)\n'
        "If you are waiting on an external signal rather than a clock, use "
        "`vibe watch add` instead.\n"
        f"{_HARNESS_HINT}"
    )


def _check_cron_create(tool_input: Dict[str, Any]) -> ToolPolicyDecision:
    if tool_input.get("durable") is True:
        return ALLOWED
    return _deny(
        "A non-durable cron job lives only in this session and is gone when "
        "the agent process exits.\n"
        "Use the durable Harness instead:\n"
        "  vibe task add --cron \"<expr>\" --message-file - <<'MSG_END'\n"
        '  vibe task add --cron "<expr>" --shell "<cmd>"   (command, no Agent turn)\n'
        f"{_HARNESS_HINT}"
    )


def _check_bash(tool_input: Dict[str, Any]) -> ToolPolicyDecision:
    # A background shell is session-only too, but unlike the tools above it is
    # overwhelmingly used for work that finishes inside the turn (a build, a
    # push, a test run). Denying all of it would cost more than the occasional
    # lost result, so this advises instead of blocking.
    if not runs_in_background("Bash", tool_input):
        return ALLOWED
    return _advise(
        "This background shell is session-only: it dies with the agent process, "
        "and its output is lost if the session ends before it finishes. That is "
        "fine for work that completes inside this turn. If it may outlive the "
        "turn — a long build, a deploy, a CI or review wait, a remote job — run "
        "it under a durable watch instead:\n"
        "  vibe watch add --name <label> --shell <command> --message-file - <<'MSG_END'\n"
        "Note that `nohup ... &` or a detached `&` inside the command escapes "
        "this check entirely and is never recoverable; prefer the watch."
    )


def _check_workflow(tool_input: Dict[str, Any]) -> ToolPolicyDecision:
    return _deny(
        "A backend-native workflow runs in the background and is scoped to "
        "this agent process, so a workflow still running when the session ends "
        "is lost.\n"
        "Express the orchestration through the Harness instead — one "
        "`vibe agent run` per unit of work, each with "
        "--callback-session-id $AVIBE_SESSION_ID.\n"
        f"{_HARNESS_HINT}"
    )


def _check_antigravity_schedule(tool_input: Dict[str, Any]) -> ToolPolicyDecision:
    return _deny(
        "A backend-native schedule is session-only and stops firing once this "
        "agent process exits.\n"
        "Use the durable Harness instead:\n"
        "  vibe task add --at <ISO-8601> --message-file - <<'MSG_END'   # one-shot\n"
        "  vibe task add --cron \"<expr>\" --message-file - <<'MSG_END'   # recurring\n"
        '  vibe task add --cron "<expr>" --shell "<cmd>"   (command, no Agent turn)\n'
        "If you are waiting on an external signal rather than a clock, use "
        "`vibe watch add` instead.\n"
        f"{_HARNESS_HINT}"
    )


def _check_antigravity_subagent(tool_input: Dict[str, Any]) -> ToolPolicyDecision:
    return _deny(
        "A backend-native subagent dies with this agent process and its result "
        "is never delivered once the session ends.\n"
        "Use the durable Harness instead:\n"
        "  vibe agent run --agent <name> --message-file <path> "
        "--callback-session-id $AVIBE_SESSION_ID\n"
        f"{_HARNESS_HINT}"
    )


# Tool name -> predicate. Registering a name here is all a new backend-native
# background primitive needs; every adapter picks it up automatically.
_SESSION_ONLY_BACKGROUND_TOOLS: Dict[str, Callable[[Dict[str, Any]], ToolPolicyDecision]] = {
    "Agent": _check_agent,
    "Bash": _check_bash,  # advisory only
    "ScheduleWakeup": _check_schedule_wakeup,
    "CronCreate": _check_cron_create,
    "Workflow": _check_workflow,
    "run_workflow": _check_workflow,
    "swarm": _check_antigravity_subagent,
    "schedule": _check_antigravity_schedule,
    "invoke_subagent": _check_antigravity_subagent,
    "define_subagent": _check_antigravity_subagent,
}

# Tools that are session-only under every input, so a name-level deny list is a
# faithful backstop for them. Everything else is excluded because it has a
# legitimate non-background form that only argument inspection can tell apart:
# `Agent` with an explicit false, `CronCreate` with durable, and
# `ScheduleWakeup` with stop — blocking that last one by name would strand an
# already-running loop with no way to end it. `Bash` is excluded because this
# policy never denies it. On a backend without argument-aware enforcement those
# calls go unchecked; that is the honest cost of a name-only backstop, and the
# injected prompt says so rather than claiming a gate that is not there.
ALWAYS_SESSION_ONLY_TOOL_NAMES: Tuple[str, ...] = (
    "Workflow",
    "run_workflow",
    "swarm",
    "schedule",
    "invoke_subagent",
    "define_subagent",
)


def session_only_background_tool_names() -> Tuple[str, ...]:
    """Every tool name this policy inspects, for matcher construction."""
    return tuple(_SESSION_ONLY_BACKGROUND_TOOLS)


def check_tool_call(
    tool_name: str,
    tool_input: Optional[Dict[str, Any]] = None,
) -> ToolPolicyDecision:
    """Decide whether one tool call may proceed.

    Unknown tools and every tool outside the session-only background family are
    allowed unconditionally; this policy only ever acts on a registered name.
    """
    check = _SESSION_ONLY_BACKGROUND_TOOLS.get(tool_name)
    if check is None:
        return ALLOWED
    return check(tool_input or {})
