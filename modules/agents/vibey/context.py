"""What Vibey supplies to C-9 context management (``agent-core-contracts/context.md`` sections 7 and 9).

``VibeyContextHost`` is the loop's ``ContextHost``:

* ``earlier_record`` is the short hint a checkpoint carries in ``<earlier-record>``:
  where the earlier messages are stored and how far they go, one runnable example
  query, and the Session's fork source when it is a fork. Tool outputs are not
  there: the model runs a tool again for them;
* ``render_state`` renders the state a checkpoint carries: the environment's core
  fields (a checkpoint always happens inside a run), bounded by construction;
* ``user_messages`` says which inputs a person typed, and what: the memo's candidates
  are only those (section 7), never a Watch's, a Task's, a callback's, or another
  Session's message, whatever its text says;
* ``skill_contents`` renders skills as ``vibe skill load`` would print them in the
  Session's working directory now, which a checkpoint carries back (section 7).

A skill load is a ``bash`` call to ``vibe skill load``, which writes one
``<skill_content name="...">`` block per skill into the result; ``mark_skill_loads``
records those names in the result's details (``details.skills``), which is how a
checkpoint lists it by name (section 7). The result itself clears like any other.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import replace
from typing import Any, Callable, Collection, Mapping, Optional, Sequence

from sqlalchemy import case, func, select
from sqlalchemy.engine import Engine

from core.agent_core.harness.context import COMMAND_TOOLS, StateRequest, display, example_query, record_place
from core.agent_core.tools.base import Tool, ToolContext, ToolResult, ToolSpec
from core.managed_skills import is_skill_name
from modules.agents.vibey.prompt import ENVIRONMENT_LISTS, EnvironmentValue, instructions_notice_for, render_environment
from storage.models import media_objects, messages

#: Chunk size for primary-key ``IN (...)`` lookups against ``media_objects`` so SQLite variable limits are never hit.
_IMAGE_SIZE_BATCH_SIZE = 500

#: The tags of the block ``vibe skill load`` writes for each skill it loads (``render_skill_content``).
_SKILL_TAG = re.compile(r'<skill_content name="([^"]*)"[^>]*>|</skill_content>')


def _memo_message(text: str, content: str | None) -> str:
    """For attachment-only messages use fixed labels, never a file name, path or model text."""
    if text.strip() or not content:
        return text
    try:
        body = json.loads(content)
    except (ValueError, RecursionError):
        return text
    attachments = body.get("attachments") if isinstance(body, dict) else None
    if not isinstance(attachments, list):
        return text
    labels = []
    for item in attachments:
        if not isinstance(item, dict) or not item:
            continue
        mime = item.get("mime") or item.get("mimetype")
        image = item.get("kind") == "image" or (isinstance(mime, str) and mime.lower().startswith("image/"))
        label = "(a picture)" if image else "(a file)"
        if label not in labels:
            labels.append(label)
    return " ".join(labels) or text


def output_budget(capabilities: Any) -> int:
    """The output the Agent asks for on a route: its own maximum (8,192 when unknown), at most a quarter of the window.

    Many Model Hub definitions list an output maximum as large as the window, and a small route may list none;
    reserving all of it, or the default, would leave no room for the context (C-9 section 1).
    """
    from core.agent_core.harness.context import DEFAULT_CONTEXT_WINDOW, DEFAULT_MAX_OUTPUT_TOKENS

    maximum = capabilities.max_output_tokens
    maximum = DEFAULT_MAX_OUTPUT_TOKENS if maximum is None else maximum
    return min(maximum, (capabilities.context_window or DEFAULT_CONTEXT_WINDOW) // 4)


def budgeted(selection: Any) -> Any:
    """A resolved hop's selection with the output the Agent asks for on it (``output_budget``) as its maximum.

    Applied to every hop the router resolves, the first and each retry, so the budget always fits that hop's window.
    """
    from dataclasses import replace as _replace

    capabilities = selection.capabilities
    # Preserve absence: the loop applies the same quarter-window bound, but a checkpoint can use
    # more room than a conversation on an unknown hop, never on one explicitly limited to 8,192.
    if capabilities.max_output_tokens is None:
        return selection
    return _replace(selection, capabilities=_replace(capabilities, max_output_tokens=output_budget(capabilities)))


class VibeyContextHost:
    """The loop's ``ContextHost`` for Vibey."""

    def __init__(self, engine: Engine, *, environment: Callable[[str], Mapping[str, EnvironmentValue]]) -> None:
        self._engine = engine
        self._environment = environment

    def earlier_record(self, session_id: str, through_seq: int) -> Optional[str]:
        """Where the earlier messages are stored, with one runnable example (``example_query``).

        ``record_place`` holds them and every caller may read it; tool outputs are not there, so the model runs a tool
        again for its output.
        """
        from storage.agent_session_rows import is_bot_session
        from storage.agent_transcript import fork_link

        kept = None
        with self._engine.connect() as conn:
            link = fork_link(conn, session_id)
            if partner := is_bot_session(conn, session_id):  # What it said has no place in its context, so the example ends with the first kept message.
                kept = conn.execute(
                    select(func.coalesce(messages.c.delivered_at, messages.c.created_at))
                    .where(messages.c.session_id == session_id, messages.c.context_seq > int(through_seq))
                    .order_by(messages.c.context_seq).limit(1)
                ).scalar()
        what, topic, look, which = (
            ("what you heard and said, in every topic", "; `topic` says where",
             "of what the user said or you answered, or of the next step, read there first;",
             ", the latest (for one topic add AND topic='top...')")
            if partner else
            ("your inputs and replies", "",
             "of what the user said, or of the next step, read the user's own messages first, in order;", "")
        )
        hint = (
            f"The earlier messages of this conversation ({what}, through context_seq"
            f" {int(through_seq)}) are stored in {record_place(session_id, partner=partner)}{topic}."
            " Tool outputs are not stored there; re-run a tool if you need its output again. When you are unsure of"
            f" the mission, {look} a memo entry's #number is its context_seq."
        )
        example = example_query(session_id, through_seq, partner=partner, until=kept)
        if example is not None:
            hint += f" For example{which}:\n{example}"
        if link is not None:
            hint += f"\nThis Session was forked from {display(link[0])} at context_seq {int(link[1])}."
        return hint

    async def render_state(self, request: StateRequest) -> list[str]:
        fields = self._environment(request.session_id)
        items = [_environment(fields)]
        notice = instructions_notice_for(fields)
        if notice is not None:
            items.append(notice)
        return items

    def user_messages(self, row_ids: Sequence[str]) -> dict[str, str]:
        """A person's text or the kind of what they attached without text (``messages.type = 'user'``);
        every other input type (a Watch's, a Task's, a callback's, another Session's) is absent."""
        if not row_ids:
            return {}
        # Avoid loading the rich transcript payload for messages with text.
        blank = func.trim(func.coalesce(messages.c.content_text, ""), " \t\r\n") == ""
        with self._engine.connect() as conn:
            rows = conn.execute(
                select(messages.c.id, messages.c.content_text, case((blank, messages.c.content_json))).where(
                    messages.c.id.in_(list(row_ids)), messages.c.type == "user"
                )
            ).all()
        return {key: _memo_message(text or "", content) for key, text, content in rows}

    def skill_contents(self, session_id: str, names: Sequence[str]) -> dict[str, tuple[str, str]]:
        """Each of ``names`` as ``vibe skill load`` would print it in the Session's working directory now, with its
        revision (the SHA-256 of that text); one that no longer resolves is absent. The catalog is resolved once."""
        from core.managed_skills import load_skill, render_skill_content, resolve_skills

        cwd = str(self._environment(session_id).get("cwd") or "") or None
        catalog = resolve_skills(cwd, mailbox_session=session_id)
        found: dict[str, tuple[str, str]] = {}
        for name in names:
            skill = load_skill(name, cwd, resolved_skills=catalog)
            if skill is not None:
                content = render_skill_content(skill)
                found[name] = (hashlib.sha256(content.encode("utf-8", "surrogatepass")).hexdigest(), content)
        return found

    def image_sizes(self, tokens: Collection[str]) -> dict[str, int]:
        """Raw stored byte size by media token from ``media_objects`` via primary-key lookup.

        Returns immediately with zero SQL queries when ``tokens`` is empty. Called off the event loop by the loop's
        budgeting path; NULL or negative sizes degrade safely to ``0`` and unknown tokens are omitted.
        """
        if not tokens:
            return {}
        unique = list(dict.fromkeys(token for token in tokens if token))
        if not unique:
            return {}
        sizes: dict[str, int] = {}
        with self._engine.connect() as conn:
            for start in range(0, len(unique), _IMAGE_SIZE_BATCH_SIZE):
                chunk = unique[start : start + _IMAGE_SIZE_BATCH_SIZE]
                rows = conn.execute(
                    select(media_objects.c.token, media_objects.c.size_bytes).where(
                        media_objects.c.token.in_(chunk)
                    )
                ).all()
                for row in rows:
                    sizes[row.token] = max(0, int(row.size_bytes or 0))
        return sizes


def _environment(fields: Mapping[str, EnvironmentValue]) -> str:
    """The environment's core fields, bounded by construction (section 7): no Watches or plans, and each field displayed as
    every input's block displays it (``render_environment``)."""
    return render_environment({name: value for name, value in fields.items() if name not in ENVIRONMENT_LISTS})


class _SkillLoadMarking:
    """``bash`` that records the skills ``vibe skill load`` wrote into a successful result (``details.skills``)."""

    def __init__(self, tool: Tool) -> None:
        self._tool = tool

    @property
    def spec(self) -> ToolSpec:
        return self._tool.spec

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tool, name)

    async def execute(self, arguments: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
        result = await self._tool.execute(arguments, ctx)
        if result.is_error:
            return result
        # The record is the result itself: each top-level block names one skill it loaded, whatever the command
        # looked like. Blocks are balanced, so an example tag inside a skill's body is never taken for a load.
        output = "".join(getattr(block, "text", None) or "" for block in result.content)
        names: list[str] = []
        depth = 0
        for tag in _SKILL_TAG.finditer(output):
            if tag.group(1) is None:
                depth = max(0, depth - 1)
                continue
            # Only a name `vibe skill load` can load: any command's output can carry a tag like it.
            if depth == 0 and is_skill_name(name := html.unescape(tag.group(1))):
                names.append(name)
            depth += 1
        names = list(dict.fromkeys(names))
        if not names:
            return result
        details = {**dict(result.details or {}), "skills": [{"name": name} for name in names]}
        return replace(result, details=details)


def mark_skill_loads(tools: Sequence[Tool]) -> tuple[Tool, ...]:
    """The tools with the command tool (``bash``, ``powershell`` on Windows) recording the skills it loads, which a
    checkpoint lists by name (section 7)."""
    return tuple(_SkillLoadMarking(tool) if tool.spec.name in COMMAND_TOOLS else tool for tool in tools)
