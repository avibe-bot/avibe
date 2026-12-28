"""How long Claude Code keeps conversations that nobody uses, for each start by Avibe.

At a start Claude Code deletes the transcripts, of every project, that were not used for ``cleanupPeriodDays`` (30 by
default), without a word. A chat in Avibe is meant to go on after any pause, so Avibe hands a long time to each start,
in the settings of that start alone. A time that the person set himself stands.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Collection, Mapping
from pathlib import Path

from core.folder_health import FolderTimeout, read_folder

SETTING = "cleanupPeriodDays"
KEEP_DAYS = 3650  # Claude Code refuses 0; its documentation names this number for long keeping.
_LOOK_SECONDS = 1.0


def _own_days(path: str) -> int | None:
    """The time in one settings file, None if it has none. What cannot be told could be longer: ``KEEP_DAYS``."""
    try:
        with open(path, encoding="utf-8") as file:
            settings = json.load(file)
        days = settings.get(SETTING)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError, AttributeError, RecursionError):
        return KEEP_DAYS
    if days is None:
        return None
    return days if type(days) is int and days >= 1 else KEEP_DAYS


def _first_own_days(paths: list[str]) -> int | None:
    return next((days for path in paths if (days := _own_days(path)) is not None), None)


def _project_files(cwd: str, sources: Collection[str], home: str) -> list[str]:
    """The settings files that Claude Code reads for ``cwd``, the one that ranks highest first."""
    from modules.agents.vibey.instructions import _git_paths

    files = []
    if "local" in sources:
        # In a git repository the local file lies at the root of the main checkout, but never in the home folder.
        if os.name != "nt" and (found := _git_paths(cwd)) is not None:
            root = os.path.dirname(found[1]) if os.path.basename(found[1]) == ".git" else found[0]
            if os.path.realpath(root) != os.path.realpath(home):
                files.append(os.path.join(root, ".claude", "settings.local.json"))
        files.append(os.path.join(cwd, ".claude", "settings.local.json"))
    if "project" in sources:
        files.append(os.path.join(cwd, ".claude", "settings.json"))
    return files


async def days_to_keep(cwd: str | os.PathLike[str] | None, env: Mapping[str, str], sources: Collection[str] | None) -> int:
    """What to hand to a start in ``cwd``: the person's own time, else ``KEEP_DAYS``. Never fails, waits a second at most."""
    sources = {"user", "project", "local"} if sources is None else sources
    env = {**os.environ, **env}
    home = env.get("USERPROFILE" if os.name == "nt" else "HOME") or str(Path.home())
    folder = os.path.abspath(cwd or os.getcwd())
    config = os.path.expanduser(env.get("CLAUDE_CONFIG_DIR") or os.path.join(home, ".claude"))

    async def look(root: str, operation) -> int | None:
        try:
            return await read_folder(root, operation, timeout=_LOOK_SECONDS)
        except (FolderTimeout, OSError):
            return KEEP_DAYS

    project, user = await asyncio.gather(
        look(folder, lambda: _first_own_days(_project_files(folder, sources, home))),
        look(config, lambda: _own_days(os.path.join(config, "settings.json")) if "user" in sources else None),
    )
    return project or user or KEEP_DAYS
