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

from core.folder_health import read_folder
from modules.agents.vibey.instructions import _git_paths  # Here, not in the look: loading it takes part of its second.

SETTING = "cleanupPeriodDays"
KEEP_DAYS = 3650  # Claude Code refuses 0; its documentation names this number for long keeping.
_LOOK_SECONDS = 1.0
_UNKNOWN = 0


def _own_days(path: str) -> int | None:
    """The time in one settings file: None if it has none, ``_UNKNOWN`` if that cannot be told."""
    try:
        with open(path, encoding="utf-8") as file:
            days = json.load(file).get(SETTING)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError, AttributeError, RecursionError):
        return _UNKNOWN
    if days is None:
        return None
    whole = type(days) in (int, float) and days >= 1 and days == days // 1
    return int(days) if whole else _UNKNOWN


def _first_own_days(paths: list[str]) -> list[int]:
    """What the files say, the highest first, up to the first that names a time."""
    said = []
    for path in paths:
        if (days := _own_days(path)) is not None:
            said.append(days)
            if days != _UNKNOWN:
                break
    return said


def _project_files(cwd: str, sources: Collection[str], home: str) -> list[str]:
    """The settings files that Claude Code reads for ``cwd``, the one that ranks highest first."""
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
    config = env.get("CLAUDE_CONFIG_DIR") or os.path.join(home, ".claude")

    async def look(root: str, files) -> list[int]:
        try:
            # The start goes on after a second. The disk keeps the three that everybody gives it: at a shorter limit a slow
            # one would be reported as silent, and others who read the same folder would be refused.
            return await asyncio.wait_for(read_folder(root, lambda: _first_own_days(files())), _LOOK_SECONDS)
        except Exception:  # A look that cannot even begin is no reason to fail a start.
            return [_UNKNOWN]

    looks = []
    if "local" in sources or "project" in sources:
        looks.append(look(folder, lambda: _project_files(folder, sources, home)))
    if "user" in sources:
        looks.append(look(config, lambda: [os.path.join(config, "settings.json")]))
    said = [days for found in await asyncio.gather(*looks) for days in found]
    own = next((days for days in said if days != _UNKNOWN), KEEP_DAYS)
    # Below a file that cannot be told, his time still counts if it is the longer one.
    return max(own, KEEP_DAYS) if said[:1] == [_UNKNOWN] else own
