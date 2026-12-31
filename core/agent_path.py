"""The managed tools every backend puts on an Agent command's PATH."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, MutableMapping
import os
from pathlib import Path
import shutil


def prepend_managed_tools_to_path(
    env: MutableMapping[str, str],
    *,
    base_env: Mapping[str, str],
    working_dir: Path | str | None,
) -> bool:
    """Prepend verified Git, then the managed ripgrep, and add Avibe's own ``vibe``, where the effective PATH lacks them.

    Each tool follows its own module's rules; this is the one composition every
    backend's command environment uses. Returns whether PATH changed.
    """

    from core import git_runtime, ripgrep_runtime

    git_changed = git_runtime.prepend_vendored_git_to_path(env, base_env=base_env, working_dir=working_dir)
    rg_changed = ripgrep_runtime.prepend_managed_ripgrep_to_path(env, base_env=base_env)
    return _add_vibe(env, base_env=base_env) or git_changed or rg_changed


def _add_vibe(env: MutableMapping[str, str], *, base_env: Mapping[str, str]) -> bool:
    """An Agent speaks with ``vibe send``: without it a partner is mute. The service hands its own PATH down, and that lacks the folder
    of the launcher where the service was started by its full path, or where uv had been there before Avibe on Windows (2026-12-31).
    At the end, so that nothing else in that folder comes before what the user has."""
    from vibe.launcher_path import get_running_vibe_path

    path = env["PATH"] if "PATH" in env else base_env.get("PATH", "")
    if path and shutil.which("vibe", path=path):
        return False
    launcher = get_running_vibe_path(search_path="")
    if launcher is None or Path(launcher).name.lower() not in ("vibe", "vibe.exe"):
        return False
    folder = str(Path(launcher).parent)
    env["PATH"] = f"{path}{os.pathsep}{folder}" if path else folder
    return True


async def with_managed_tools(env: dict[str, str]) -> dict[str, str]:
    """The same tools for a Watch or a command Task: the Agent that wrote its command was told that they are there.

    The command's directory is not asked, it may not answer. Without the tools the command runs as it always did.
    """
    changed = dict(env)
    try:
        await asyncio.to_thread(prepend_managed_tools_to_path, changed, base_env=env, working_dir=None)
    except Exception:
        logging.getLogger(__name__).warning("Managed tools could not be put on a background command's PATH", exc_info=True)
        return env
    return changed
