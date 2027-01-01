"""Stable registry and export contract for Avibe-authored prompt modules."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping


PROMPT_CATALOG_SCHEMA = "avibe-prompt-catalog/1"
_PROMPT_ROOT = Path(__file__).with_name("prompts")
_NAMED_PLACEHOLDER_PATTERN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


@dataclass(frozen=True)
class PromptModule:
    """One author-maintained Markdown module and its composition boundary."""

    id: str
    title: str
    filename: str
    leading_newlines: int = 0
    trailing_newlines: int = 0
    placeholders: tuple[str, ...] = ()

    @property
    def source_path(self) -> str:
        return f"core/prompts/{self.filename}"

    def source(self) -> str:
        return _read_prompt_source(self.filename)

    def text(self) -> str:
        return "\n" * self.leading_newlines + self.source() + "\n" * self.trailing_newlines

    def render(self, values: Mapping[str, object]) -> str:
        missing = [name for name in self.placeholders if name not in values]
        unexpected = sorted(set(values) - set(self.placeholders))
        if missing or unexpected:
            raise ValueError(
                f"Prompt module {self.id!r} values do not match its placeholders: "
                f"missing={missing!r}, unexpected={unexpected!r}"
            )
        template = self.text()
        authored = set(_NAMED_PLACEHOLDER_PATTERN.findall(template))
        if authored != set(self.placeholders):
            raise RuntimeError(
                f"Prompt module {self.id!r} source does not match its declared placeholders: "
                f"authored={sorted(authored)!r}, declared={sorted(self.placeholders)!r}"
            )
        return _NAMED_PLACEHOLDER_PATTERN.sub(lambda match: str(values[match.group(1)]), template)

    def export(self, *, order: int) -> dict[str, Any]:
        source = self.source()
        stable = {
            "id": self.id,
            "title": self.title,
            "source_path": self.source_path,
            "source": source,
            "leading_newlines": self.leading_newlines,
            "trailing_newlines": self.trailing_newlines,
            "placeholders": list(self.placeholders),
        }
        revision = _stable_digest(stable)
        return {**stable, "order": order, "revision": revision}


# What only one family of models reads, by its vendor (``vibe.models_dev_catalog.model_vendor``). The common text is written for
# the flagship models and never grows for another family; first the system mends a fault, or one line at the moment it happens
# (the owner, 2026-12-30). Each entry says what it is for and which probe shows it. With the family's next generation the probe
# runs without the section, and if it passes, the section is deleted.
FAMILY_SECTIONS: dict[str, str] = {
    # Meant against: GPT hedges, and lists what it has checked instead of giving its judgment (#3182).
    # Probe: the situations #3182 describes, with and without; does the report lead to a decision? No result is on record.
    # With it, where Vibey asks for a closing slip, one line more (``GPT_CHECKPOINT``).
    "openai": "gpt-reporting-prompt",
    # Makes rarer, and does not cure: told "I have changed my price list, no answer needed", DeepSeek V4 Flash changed the user's
    # website or put it live, unasked.
    # Probe (2026-12-30): five such notices in a made-up shop whose site then shows the old figure, and five orders to change it.
    # Unasked in 8 of 10 chats without the section, in 3 of 10 with it; the orders were carried out in 5 of 5 either way. Opus 5.6,
    # GPT-6.3 and Gemini 4 Neon as they are: 0 of 15. Delete it if the next model does so in at most 1 of 10 without it.
    "deepseek": "deepseek-news-prompt",
}

# For GPT alone, whose Session condenses its memory with us (Vibey) and ends its Turns on a closing slip. That rule stands in the
# system prompt and wins over the request to condense: GPT-6.3 handed in its slip in place of its memory, or packed the memory into
# it as one line, 23 of 343 times in real chats (2026-12-29 to 2027-01-01). Naming the slip in the request cured nothing, 0 of 5.
# Probe (2027-01-01): the product's own request to condense a six-part ledger, effort low. Without the line 0 of 5 wrote a
# checkpoint, with it 10 of 10; Opus 5.6 and Gemini 4 Neon do not need it. Delete it if the next GPT writes one in 9 of 10 without it.
GPT_CHECKPOINT = "A <context-checkpoint-request> comes from the system: your final message is then the checkpoint it asks for, not the slip."

# One composition order for production, debug export, and Studio. Optional
# branches occupy their real insertion point; omitted blocks leave no placeholder.
# Change this only to deliberately change prompt order, never for a UI-only sort.
PROMPT_MODULES: tuple[PromptModule, ...] = (
    PromptModule("runtime-snapshot-open", "Codex Runtime Snapshot Start", "runtime-snapshot-open.md", trailing_newlines=2),
    PromptModule("base-capabilities-intro", "Base Capabilities Intro", "base-capabilities-intro.md", trailing_newlines=2),
    PromptModule("agent-working-principles", "Agent Working Principles", "agent-working-principles.md", trailing_newlines=2),
    # At most one of these, by the family of the model the Turn runs on (``FAMILY_SECTIONS``).
    PromptModule("gpt-reporting-prompt", "GPT Reporting", "gpt-reporting.md", trailing_newlines=2),
    PromptModule("deepseek-news-prompt", "DeepSeek: News Is Not a Request", "deepseek-news.md", trailing_newlines=2),
    # A Bot's own sections (docs/plans/bots.md): byte-stable for every Turn of the Bot and for its forks.
    PromptModule("bot-identity-prompt", "You Are a Bot", "bot-identity.md", trailing_newlines=2, placeholders=("display_name", "handle", "role_sentence", "session_id")),
    PromptModule("bot-memory-prompt", "Bot Memory", "bot-memory.md", trailing_newlines=2),
    PromptModule("bot-main-prompt", "The Main Bot", "bot-main.md", trailing_newlines=2),
    PromptModule("bot-harness-prompt", "Bot: How You Work", "bot-harness.md", trailing_newlines=2),
    PromptModule("session-start-prompt", "Session Start Prompt", "session-start.md", trailing_newlines=2, placeholders=("default_session_id",)),
    PromptModule("forked-session-prompt", "Forked Session Prompt", "forked-session.md", trailing_newlines=2, placeholders=("source_session_id", "default_session_id")),
    PromptModule("base-capabilities-body", "Base Capabilities Body", "base-capabilities.md", trailing_newlines=1),
    PromptModule("skills-prompt", "Skills Usage", "skills.md", leading_newlines=2, trailing_newlines=2),
    PromptModule("show-pages-prompt", "Show Pages Prompt", "show-pages.md", leading_newlines=1, trailing_newlines=1),
    PromptModule("quick-replies-prompt", "Quick Replies Prompt", "quick-replies.md", leading_newlines=1, trailing_newlines=1),
    PromptModule("vault-routing-prompt", "Vault Routing Prompt", "vault.md", leading_newlines=1, trailing_newlines=1),
    PromptModule("harness-routing-prompt", "Harness Routing Prompt", "harness.md", leading_newlines=1, trailing_newlines=1),
    PromptModule("harness-agents-prompt", "Harness Agents Prompt", "harness-agents.md", placeholders=("bots_rows", "enabled_agents_rows", "own_work")),
    # Two leading newlines: the Agents block before it ends without one.
    PromptModule("projects-prompt", "Projects Prompt", "projects-prompt.md", leading_newlines=2, trailing_newlines=1, placeholders=("project_catalog",)),
    PromptModule("project-context-prompt", "Project Context and History Prompt", "project-context.md", leading_newlines=1, trailing_newlines=1),
    PromptModule("mcp-capabilities-prompt", "MCP Capabilities", "mcp.md", leading_newlines=1, trailing_newlines=1),
    PromptModule("mcp-pagination-prompt", "MCP Discovery Pagination", "mcp-pagination.md", trailing_newlines=1),
    PromptModule("mcp-catalog", "Available MCP Servers", "mcp-catalog.md", trailing_newlines=1, placeholders=("server_rows",)),
    PromptModule("mcp-more-notice", "MCP Next Page", "mcp-more.md", trailing_newlines=1, placeholders=("next_page",)),
    PromptModule("skills-manual-prompt", "Explicit Skill Requests", "skills-manual.md", leading_newlines=2),
    PromptModule("skills-catalog-heading", "Available Skills Heading", "skills-catalog-heading.md", leading_newlines=2, trailing_newlines=1),
    PromptModule("skills-pagination-prompt", "Skills Discovery Pagination", "skills-pagination.md", trailing_newlines=1),
    PromptModule("skills-catalog", "Available Skills", "skills-catalog.md", placeholders=("skill_rows",)),
    PromptModule("skills-more-notice", "Skills Next Page", "skills-more.md", placeholders=("next_page",)),
    PromptModule("session-title-prompt", "Session Title Prompt", "session-title.md", leading_newlines=1, trailing_newlines=1),
    PromptModule("agent-instructions", "Agent Custom Instructions", "agent-instructions.md", leading_newlines=2, placeholders=("agent_instructions",)),
    PromptModule("runtime-snapshot-close", "Codex Runtime Snapshot End", "runtime-snapshot-close.md", leading_newlines=1),
)

_MODULES_BY_ID = {module.id: module for module in PROMPT_MODULES}
_MODULE_ORDER = {module.id: index for index, module in enumerate(PROMPT_MODULES)}
if len(_MODULES_BY_ID) != len(PROMPT_MODULES):  # pragma: no cover - import-time invariant
    raise RuntimeError("Avibe prompt module ids must be unique")
if len({module.filename for module in PROMPT_MODULES}) != len(PROMPT_MODULES):  # pragma: no cover
    raise RuntimeError("Avibe prompt module files must be unique")


@lru_cache(maxsize=None)
def _read_prompt_source(filename: str) -> str:
    path = _PROMPT_ROOT / filename
    source = path.read_text(encoding="utf-8")
    if "\x00" in source:
        raise RuntimeError(f"Prompt module contains a NUL byte: {path}")
    if not source.endswith("\n"):
        raise RuntimeError(f"Prompt module must end with one file newline: {path}")
    return source[:-1]


def prompt_module(module_id: str) -> PromptModule:
    try:
        return _MODULES_BY_ID[module_id]
    except KeyError as exc:
        raise KeyError(f"Unknown Avibe prompt module: {module_id}") from exc


def prompt_text(module_id: str) -> str:
    return prompt_module(module_id).text()


def render_prompt(module_id: str, **values: object) -> str:
    return prompt_module(module_id).render(values)


@dataclass(frozen=True)
class RenderedPromptBlock:
    """One production-rendered block, addressable by the source catalog."""

    module_id: str
    text: str

    def export(self) -> dict[str, str]:
        module = prompt_module(self.module_id)
        return {"id": self.module_id, "source_path": module.source_path, "text": self.text}


def render_prompt_block(module_id: str, **values: object) -> RenderedPromptBlock:
    return RenderedPromptBlock(module_id, render_prompt(module_id, **values))


def join_prompt_blocks(blocks: list[RenderedPromptBlock]) -> str:
    return "".join(block.text for block in blocks)


def order_prompt_blocks(blocks: list[RenderedPromptBlock]) -> list[RenderedPromptBlock]:
    """Compose selected production blocks in the source catalog's single order."""
    return sorted(blocks, key=lambda block: _MODULE_ORDER[block.module_id])


def runtime_snapshot_blocks(blocks: list[RenderedPromptBlock]) -> list[RenderedPromptBlock]:
    return [render_prompt_block("runtime-snapshot-open"), *blocks, render_prompt_block("runtime-snapshot-close")]


def export_prompt_catalog() -> dict[str, Any]:
    modules = [module.export(order=index) for index, module in enumerate(PROMPT_MODULES)]
    catalog_revision = _stable_digest({"schema": PROMPT_CATALOG_SCHEMA, "modules": modules})
    return {
        "schema": PROMPT_CATALOG_SCHEMA,
        "catalog_revision": catalog_revision,
        "modules": modules,
    }


def _stable_digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
