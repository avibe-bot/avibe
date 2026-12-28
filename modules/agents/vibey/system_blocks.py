"""The exact, tier-selected system string as localized, addressable spans.

Only read the selected prefix. A warm snapshot may have different files, tools,
module order, templates and catalog rows from the live candidate. In particular,
never search for boundaries in the contents of a person's files or instructions.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from core.agent_core.harness.context import text_tokens
from core.prompt_registry import prompt_module
from modules.agents.vibey.instructions import file_frame, project_opening
from modules.agents.vibey.prompt import (
    APP_ROOMS, FINAL_REPLY_RULE, LEADING_AVIBE_MODULES, ROOMS_FINAL_RULE, VIBEY_PREAMBLE, coding_parts,
)
from modules.agents.vibey.prompt_snapshot import Prefix
from vibe.i18n import t

SourceKind = Literal["instruction_file", "skills_catalog", "mcp_catalog", "agent_instructions"]
_PERSON_MODULES: dict[str, SourceKind] = {
    "skills-catalog": "skills_catalog",
    "mcp-catalog": "mcp_catalog",
    "agent-instructions": "agent_instructions",
}


@dataclass(frozen=True)
class SystemBlock:
    id: str
    origin: Literal["builtin", "person"]
    label: str
    hint: str
    source_kind: SourceKind | None
    source_path: str | None
    chars: int
    estimated_tokens: int
    text: str = field(repr=False)
    global_file: bool = False


@dataclass(frozen=True)
class SystemBlocks:
    blocks: tuple[SystemBlock, ...]
    # A return resets route clocks, so Save needs the fresh prefix as well as the selected one.
    candidate: Prefix = field(repr=False)
    selected: Prefix = field(repr=False)
    route: tuple[str, ...] = field(repr=False)


def split_system(prefix: Prefix, language: str) -> tuple[SystemBlock, ...]:
    """Also works on version-one snapshots written before the editor existed."""
    try:
        return _split_system(prefix, language)
    except (KeyError, ValueError):
        # Old snapshots can refer to retired modules or lack current component IDs.
        raise ValueError("unavailable") from None


def _split_system(prefix: Prefix, language: str) -> tuple[SystemBlock, ...]:
    parts = {item.id: item for item in prefix.components}
    result = []

    def add(
        key: str,
        text: str,
        path: str | None,
        *,
        label: str | None = None,
        kind: SourceKind | None = None,
        global_file: bool = False,
    ):
        message = "systemBlocks." + (label or key)
        result.append(SystemBlock(
            key, "person" if kind else "builtin",
            t(message + ".title", language, name=Path(path).name if path else ""), t(message + ".hint", language),
            kind, path, len(text), text_tokens(text), text, global_file=global_file,
        ))

    def add_modules(group):
        for index, item in enumerate(group):
            module = prompt_module(item.id)
            kind = _PERSON_MODULES.get(item.id)
            text = item.content
            if index == 0:
                text = "\n\n" + text.lstrip()
            if index == len(group) - 1:
                text = text.rstrip()
            add(item.id, text, None if kind else module.source_path, kind=kind)

    # The diagnostic coding-rules component deliberately uses generic identity
    # and no rg. Re-render the real boundaries using the *saved* inputs.
    said = parts["coding-rules"].content
    identity, rules = coding_parts(
        (spec.name for spec in prefix.tools), builtin_agent=parts["agent-identity"].content == VIBEY_PREAMBLE,
        rg=parts["tool-environment"].content == "True",
        speaks_by_send=not (FINAL_REPLY_RULE in said or ROOMS_FINAL_RULE in said), app_rooms=APP_ROOMS in said,
    )
    head_source = "modules/agents/vibey/prompt.py"
    add("agent-identity", identity, head_source)
    add("coding-rules", "\n\n" + rules, head_source)

    # Registry components already include their own spacing. Product-static
    # leading modules sit before <project_context>; the rest follow it.
    modules = [item for item in prefix.components if item.contract_revision is not None]
    leading = [item for item in modules if item.id in LEADING_AVIBE_MODULES]
    trailing = [item for item in modules if item.id not in LEADING_AVIBE_MODULES]
    add_modules(leading)

    tail = "".join(item.content for item in trailing).strip()
    start = sum(item.chars for item in result)
    stop = len(prefix.system) - (2 + len(tail) if tail else 0)
    context = prefix.system[start:stop]
    source = "modules/agents/vibey/instructions.py"
    files = [item for item in prefix.components if item.path and item.content.startswith(file_frame(item.path)[0])]
    if not files:
        if context:
            add("instruction-contract", context, source)
    else:
        # The first frame starts directly after Avibe's fixed opening. Advance
        # over stored spans by length even when file text itself imitates tags.
        opening = "\n\n" + project_opening()
        offset = len(opening)
        add("instruction-contract", opening, source)
        for item in files:
            add(item.id, item.content, item.path, label="global-file" if item.global_file else "project-file",
                kind="instruction_file", global_file=item.global_file)
            offset += len(item.content)
        add("instruction-close", context[offset:], source)

    add_modules(trailing)
    if "".join(item.text for item in result) != prefix.system:
        raise ValueError("unavailable")
    return tuple(result)
