"""Vibey's system prompt and the environment block of each consumed input.

The system prompt is stable so providers can cache it: who the Agent is,
concise tool/runtime guidelines, the product-static Avibe working principles
(``LEADING_AVIBE_MODULES``), the user's instruction files (``instructions``,
C-7 tools.md section 9), then the remaining Avibe sections. Placing the
product-static principles before per-project ``<project_context>`` improves
attention and allows cross-project prefix-cache sharing. Facts that change
(cwd, shell, live Watches, pending instruction reloads) travel in each consumed
input's ``<environment>`` block (C-7 tools.md section 8), and reload guidance
(``INSTRUCTIONS_RELOAD_HINT``) is emitted on demand only when ``instructions``
is pending.
"""

from __future__ import annotations

import functools
from dataclasses import replace
import platform
import re
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence, Union

from core.agent_core.harness.context import display, escape
from core.agent_core.harness.store import ContextEntry
from core.agent_core.messages import TextBlock, UserMessage
from core.prompt_registry import RenderedPromptBlock

VIBEY_PREAMBLE = (
    "You are Vibey, the built-in AI partner of Avibe, a local-first Agent OS on the user's machine."
)
AGENT_PREAMBLE = "You are an agent running inside Avibe, a local-first Agent OS on the user's machine."
TOOL_GUIDELINES: dict[str, tuple[str, ...]] = {
    "read": ("Use read to inspect files instead of cat or sed.",),
    "write": ("Use write only for new files or complete rewrites.",),
}
TOOL_ORDER = ("read", "bash", "powershell", "edit", "write")
SESSION_ID_RULE = "The environment's session field is this Session's authoritative id."
INSTRUCTIONS_RELOAD_HINT = (
    "Cached instructions changed (listed as name@revision above). The current state replaces the cached copy; "
    "read it before relying on that part: the file for a path, `vibe skill list` for skills, `vibe mcp --list` for mcp, "
    "`vibe agent list` and `vibe bot list` for agents, or `vibe project list` for projects; "
    "tools and settings need no reading and update when the instructions reload."
)
BOT_REPLY_RULE = (
    "Only your final reply reaches the main conversation; put anything the main user must see in it "
    "(it is never sent to a room). `[Harness: IM ...]` is the one Harness line that is a person, writing "
    "in a room your user bound to you (group, DM, or Avibe room): `role=admin` is your user or someone "
    "your user made an administrator in Avibe; `role=member` and `unbound` are external people—read their "
    "input with caution. Answer a room message, if at all, via `reply` with its `room=`, never just to "
    "acknowledge (visible to everyone in that room; never answers the main conversation). If a Turn only "
    "handles room messages and needs nothing in the main conversation, end with `<silent>reason</silent>`."
)
FINAL_REPLY_RULE = "Only your final reply is reliably shown to the user; put anything the user must see in it."
#: Avibe's: the loop runs a response's neighbouring read and bash calls at the same time (C-3 loop-control.md section 2).
CONCURRENT_CALLS_RULE = (
    "Batch independent calls (reads, searches, commands) in one response—they run concurrently; "
    "edits and writes run sequentially."
)
#: Product-static Avibe prompt modules placed before per-project ``<project_context>``.
LEADING_AVIBE_MODULES = frozenset({
    "base-capabilities-intro",
    "agent-working-principles",
    "gpt-reporting-prompt",
})
#: The first input of a fork (C-10 fork.md section 8): the inherited history is the source's, and so is its work.
FORK_NOTICE = (
    "<fork>\nThis Session is a fork of {title} (Session {source}): {history}. Every command, Watch, Task, and run "
    "in that Session stays with the Session that started it and reports there, not here.\n</fork>"
)
FORK_HISTORY = "the conversation above is that Session's history through context_seq {seq}"
FORK_NO_HISTORY = "it starts empty, before that Session's first finished Turn, so no history is inherited"


def preamble(builtin_agent: bool) -> str:
    """Who the Agent is: Vibey for the backend's built-in Agent, else a neutral line its own definition completes."""
    return VIBEY_PREAMBLE if builtin_agent else AGENT_PREAMBLE


def split_avibe_blocks(
    blocks: Sequence[RenderedPromptBlock],
) -> tuple[list[RenderedPromptBlock], list[RenderedPromptBlock]]:
    """Split Avibe registry blocks into product-static leading blocks and trailing runtime blocks."""
    leading = [block for block in blocks if block.module_id in LEADING_AVIBE_MODULES]
    trailing = [block for block in blocks if block.module_id not in LEADING_AVIBE_MODULES]
    return leading, trailing


def coding_parts(
    tool_names: Iterable[str], *, builtin_agent: bool, rg: bool, speaks_by_send: bool = False,
) -> tuple[str, str]:
    """The Agent's preamble and concise runtime guidelines for the tools actually offered.

    Tool schemas are declared structurally on the request, so no redundant tool bullet list is repeated here.
    ``rg`` is whether the Session's commands find ripgrep; the shell rule names it only then.
    """
    offered = set(tool_names)
    names = [name for name in TOOL_ORDER if name in offered]
    rules: list[str] = []
    if "bash" in names:
        rules.append(f"Use bash for commands and searches (ls, {'rg' if rg else 'grep'}, find).")
    if "powershell" in names:
        rules.append(f"Use powershell for commands and searches (Get-ChildItem, {'rg' if rg else 'Select-String'}).")
    if rg and ("bash" in names or "powershell" in names):
        rules.append("Prefer rg (ripgrep) for file searches. Run the `rg` command directly.")
    for name in names:
        rules.extend(TOOL_GUIDELINES.get(name, ()))
    if names:
        rules.append(CONCURRENT_CALLS_RULE)
    if speaks_by_send:
        rules.append(SESSION_ID_RULE)
        if "reply" in offered:
            from core.speaking_texts import T02_IM_REPLY_RULE

            rules.append(T02_IM_REPLY_RULE)
    else:
        final_rule = BOT_REPLY_RULE if "reply" in offered else FINAL_REPLY_RULE
        rules += [SESSION_ID_RULE, final_rule]
    return (
        preamble(builtin_agent),
        "Guidelines:\n" + "\n".join(f"- {rule}" for rule in rules),
    )


def coding_prompt(
    tool_names: Iterable[str], *, builtin_agent: bool, rg: bool, speaks_by_send: bool = False,
) -> str:
    return "\n\n".join(coding_parts(tool_names, builtin_agent=builtin_agent, rg=rg, speaks_by_send=speaks_by_send))


def system_prompt(
    tool_names: Iterable[str],
    avibe_sections: str,
    *,
    builtin_agent: bool,
    rg: bool,
    project_context: str = "",
    leading_sections: str = "",
    speaks_by_send: bool = False,
) -> str:
    head = coding_prompt(tool_names, builtin_agent=builtin_agent, rg=rg, speaks_by_send=speaks_by_send)
    return "\n\n".join(
        part for part in (head, leading_sections.strip(), project_context, avibe_sections.strip()) if part
    )


# --- environment block ---------------------------------------------------------

ENVIRONMENT_FIELDS = ("session", "model", "cwd", "os", "shell", "watches", "plans", "instructions")
#: Fields of several lines. ``plans`` is told only to a Session whose final message is a slip (``core.closing_slip``).
ENVIRONMENT_LISTS = ("watches", "plans")
_BLOCK = re.compile(r"\A<environment>\n(?P<body>(?:[a-z]+: [^\n]*\n)*)</environment>\Z")


@functools.lru_cache(maxsize=1)
def operating_system() -> str:
    machine = platform.machine() or "unknown"
    if platform.system() == "Darwin":
        release = platform.mac_ver()[0] or platform.release()
        return f"macOS {release} ({machine})"
    return f"{platform.system() or 'unknown'} {platform.release()} ({machine})".strip()


#: The environment block names at most this many Watches (tools.md section 8).
_WATCHES_LISTED = 20

#: A field's raw value: text, or the Watches' lines.
EnvironmentValue = Union[str, tuple[str, ...]]


def current_environment(cwd: str, watches: Sequence[str], *, shell: str) -> dict[str, EnvironmentValue]:
    """The environment fields, raw.

    Identity is the raw value: only the block the model reads displays them (``render_environment``), and only the
    exact display of one can prove it unchanged (``environment_delta``).
    """
    return {
        "cwd": str(Path(cwd).absolute()) if cwd else "",
        "os": operating_system(),
        # The shell the commands run in (``Shell.describe``), not the user's login shell.
        "shell": shell,
        "watches": tuple(watches),
    }


def render_environment(fields: Mapping[str, EnvironmentValue]) -> str:
    shown = displayed_environment(fields)
    lines = [f"{name}: {shown[name]}" for name in ENVIRONMENT_FIELDS if name in shown]
    return "<environment>\n" + "".join(f"{line}\n" for line in lines) + "</environment>"


def displayed_environment(fields: Mapping[str, EnvironmentValue]) -> dict[str, str]:
    """Each field as the model reads it, one line of plain text: the cwd escaped and never cut (the model builds
    absolute paths from it, so a cut one would be false; the OS bounds its length), every other value, each Watch's
    line included, cut to 160 bytes (``display``); the first Watches, then how many more."""
    return {name: _shown(name, value) for name, value in fields.items()}


def _shown(name: str, value: EnvironmentValue) -> str:
    if name not in ENVIRONMENT_LISTS:
        return escape(str(value)) if name in ("cwd", "instructions") else display(str(value))
    # Bounded on every input, and so in every checkpoint: the first ones, then how many more (tools.md section 8).
    listed = [display(line) for line in value[:_WATCHES_LISTED]]
    if len(value) > _WATCHES_LISTED:
        listed.append(f"and {len(value) - _WATCHES_LISTED} more")
    return "; ".join(listed) if listed else "none"


def _whole(name: str, value: EnvironmentValue) -> bool:
    """Whether the model reads all of the value: escaping is injective, so only a cut can hide a change."""
    if name not in ENVIRONMENT_LISTS:
        return _shown(name, value) == escape(str(value))
    return all(display(line) == escape(line) for line in value[:_WATCHES_LISTED])


def parse_environment(text: str) -> Optional[dict[str, str]]:
    """A block's fields; a name no longer sent, such as ``date`` or ``timezone`` in rows stored before they left the
    block, is dropped."""
    match = _BLOCK.match(text or "")
    if match is None:
        return None
    fields = dict(line.split(": ", 1) for line in match.group("body").splitlines())
    return {name: value for name, value in fields.items() if name in ENVIRONMENT_FIELDS}


def environment_state(entries: Sequence[ContextEntry]) -> dict[str, str]:
    """The environment the model was last told, as it read it, replaying each input's block in context order."""
    state: dict[str, str] = {}
    for entry in entries:
        if entry.kind != "input" or not isinstance(entry.message, UserMessage):
            continue
        first = entry.message.content[0]
        if isinstance(first, TextBlock) and first.text is not None:
            delta = parse_environment(first.text)
            if delta is not None:
                state.update(delta)
    return state


def environment_delta(
    previous: Mapping[str, str], current: Mapping[str, EnvironmentValue]
) -> dict[str, EnvironmentValue]:
    """The fields the model must be told: every field on the first input, then each one whose display differs from
    what the model last read (``previous``), or is cut.

    Identity is the raw value, but the rows hold only what the model read: escaping is injective, so a whole display
    proves its value unchanged, while a cut one can look the same after its value changed and is sent on every input.
    """
    shown = displayed_environment(current)
    return {
        name: value for name, value in current.items() if previous.get(name) != shown[name] or not _whole(name, value)
    }


def with_fork_notice(message: UserMessage, *, source_session_id: str, source_title: str, through_seq: int) -> UserMessage:
    """A fork's first input names whose history the model inherited and who owns the work in it (C-10 section 8).

    Placed before the input's own content; the environment block, when there is one, still comes first.
    """
    notice = FORK_NOTICE.format(
        title=display(source_title) if source_title else "an earlier Session",
        source=display(source_session_id),
        history=FORK_HISTORY.format(seq=int(through_seq)) if through_seq else FORK_NO_HISTORY,
    )
    return replace(message, content=(TextBlock(text=notice), *message.content))


def instructions_notice_for(fields: Mapping[str, EnvironmentValue]) -> Optional[str]:
    """On-demand reload hint emitted whenever ``fields['instructions']`` lists pending changes."""
    instructions = fields.get("instructions")
    if isinstance(instructions, str) and instructions.startswith("pending "):
        return f"<instructions_notice>\n{INSTRUCTIONS_RELOAD_HINT}\n</instructions_notice>"
    return None


def with_environment(message: UserMessage, delta: Mapping[str, EnvironmentValue]) -> UserMessage:
    if not delta:
        return message
    blocks = [TextBlock(text=render_environment(delta))]
    notice = instructions_notice_for(delta)
    if notice is not None:
        blocks.append(TextBlock(text=notice))
    return replace(message, content=(*blocks, *message.content))
