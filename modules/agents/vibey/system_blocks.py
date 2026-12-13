"""The exact, tier-selected system string as localized, addressable spans.

Only read the selected prefix. A warm snapshot may have different files, tools,
module order, templates and catalog rows from the live candidate. In particular,
never search for boundaries in the contents of a person's files or instructions.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from core.agent_core.harness.context import text_tokens
from core.prompt_registry import prompt_module
from modules.agents.vibey.instructions import file_frame, project_opening
from modules.agents.vibey.prompt import VIBEY_PREAMBLE, coding_parts
from modules.agents.vibey.prompt_snapshot import Prefix
from storage.prompt_overrides import Override, editable
from vibe.i18n import t


@dataclass(frozen=True)
class SystemBlock:
    id: str
    origin: Literal["builtin", "person"]
    label: str
    hint: str
    source_path: str | None
    chars: int
    estimated_tokens: int
    text: str = field(repr=False)
    # Payload without its frame, suitable for set_override; None for locked blocks.
    edit_text: str | None = field(repr=False)


@dataclass(frozen=True)
class SystemBlocks:
    blocks: tuple[SystemBlock, ...]
    overrides: tuple[Override, ...]
    inert_ids: frozenset[str]
    # Rebuild from the same detached source set, including omitted files, for a
    # hypothetical override set. No caller-supplied path is ever opened.
    candidate: Callable[[Sequence[Override]], Prefix] = field(repr=False)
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

    def add(key: str, text: str, path: str | None = None, *, label: str | None = None, body: str | None = None):
        message = "systemBlocks." + (label or key)
        result.append(SystemBlock(
            key, "person" if editable(key) else "builtin",
            t(message + ".title", language, name=Path(path).name if path else ""), t(message + ".hint", language),
            path, len(text), text_tokens(text), text, body,
        ))

    # The diagnostic coding-rules component deliberately uses generic identity
    # and no rg. Re-render the three real boundaries using the *saved* inputs.
    identity, tools, rules = coding_parts(
        (spec.name for spec in prefix.tools), builtin_agent=parts["agent-identity"].content == VIBEY_PREAMBLE,
        rg=parts["tool-environment"].content == "True",
    )
    head_source = "modules/agents/vibey/prompt.py"
    add("agent-identity", identity, head_source)
    add("available-tools", "\n\n" + tools, head_source)
    add("coding-rules", "\n\n" + rules, head_source)

    # Registry components already include their own spacing. system_prompt strips
    # the joined section just once, at the outside edges.
    modules = [item for item in prefix.components if item.contract_revision is not None]
    tail = "".join(item.content for item in modules).strip()
    start = sum(item.chars for item in result)
    stop = len(prefix.system) - (2 + len(tail) if tail else 0)
    context = prefix.system[start:stop]
    source = "modules/agents/vibey/instructions.py"
    files = [item for item in prefix.components if item.path and item.content.startswith(file_frame(item.path)[0])]
    if not files:
        add("instruction-contract", context, source)
    else:
        # The first frame starts directly after Avibe's fixed opening. Advance
        # over stored spans by length even when file text itself imitates tags.
        opening = "\n\n" + project_opening()
        offset = len(opening)
        add("instruction-contract", opening, source)
        for item in files:
            opening, closing = file_frame(item.path)
            add(item.id, item.content, item.path, label="global-file" if item.global_file else "project-file",
                body=item.content[len(opening):-len(closing)])
            offset += len(item.content)
        add("instruction-close", context[offset:], source)

    for index, item in enumerate(modules):
        module = prompt_module(item.id)
        text = item.content
        body = None
        if editable(item.id):
            (slot,) = module.placeholders
            before, after = module.text().split("{" + slot + "}")
            body = text.removeprefix(before).removesuffix(after)
        if index == 0:
            text = "\n\n" + text.lstrip()
        if index == len(modules) - 1:
            text = text.rstrip()
        add(item.id, text, None if body is not None else module.source_path, body=body)
    if "".join(item.text for item in result) != prefix.system:
        raise ValueError("unavailable")
    return tuple(result)
