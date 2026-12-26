"""Handle suggestions for new Bots (``docs/plans/bots.md`` D2).

1. An ASCII display name is normalized (``Researcher`` to ``researcher``).
2. Otherwise the main Bot's model, at its lowest reasoning effort, proposes an English codename from the display
   name and role through Model Hub, accepted only if it is a valid handle. The request waits at most 5 seconds.
3. Without a usable model answer, the display name is transliterated with ``anyascii`` (``小爱`` to ``xiaoai``).
4. A collision adds ``-2`` (and so on), skipping reserved handles.

The model call runs in the controller process, which owns the Model Hub gateway (``propose_handle_with_model``,
reached over the internal socket); the Web server falls back to transliteration whenever it cannot get an answer.
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from core.bots import (
    HANDLE_SOURCE_MODEL,
    HANDLE_SOURCE_TRANSLITERATION,
    ascii_name_handle,
    fallback_handle_base,
    free_handle,
    model_handle,
)
from core.quick_ask import ask, lowest_effort as lowest_effort

MODEL_BUDGET_SECONDS = 5.0
_SYSTEM = (
    "You choose a handle for a new member of the user's team of AI assistants. "
    "Reply with one short English codename and nothing else: 2 to 24 characters, lowercase letters, digits, and "
    "hyphens, starting with a letter. Prefer a familiar abbreviation or a short English word for the role, for "
    "example cso for a chief security officer, or researcher."
)


def needs_model(display_name: str) -> bool:
    """Whether D2 step 2 applies: the display name does not normalize to a handle by itself."""
    return ascii_name_handle(display_name) is None


async def propose_handle_with_model(
    controller: Any, *, display_name: str, role: str = "", budget_seconds: float = MODEL_BUDGET_SECONDS
) -> Optional[str]:
    """The main Bot's model's codename for a new Bot, or None: no route, no answer in time, or no valid handle."""
    store = getattr(controller, "vibe_agent_store", None)
    if store is None:
        return None
    main = await asyncio.to_thread(store.get_main_bot_agent)
    answer = await ask(
        controller, model=str(getattr(main, "model", None) or "").strip(), purpose="bot_handle", system=_SYSTEM,
        prompt=f"Display name: {display_name}\nRole: {role.strip() or '(none)'}", budget_seconds=budget_seconds)
    return model_handle(answer) if answer else None


def suggest_handle(conn: Any, *, display_name: str, proposal: Optional[str]) -> tuple[str, str]:
    """A free handle and its source (``model`` or ``transliteration``) for a new Bot."""
    ascii_handle = ascii_name_handle(display_name)
    if ascii_handle is not None:
        return free_handle(conn, ascii_handle), HANDLE_SOURCE_TRANSLITERATION
    accepted = model_handle(proposal) if proposal else None
    if accepted is not None:
        return free_handle(conn, accepted), HANDLE_SOURCE_MODEL
    return free_handle(conn, fallback_handle_base(display_name)), HANDLE_SOURCE_TRANSLITERATION
