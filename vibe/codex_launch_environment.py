"""Environment repair for Codex launchers that use an env shebang."""

from __future__ import annotations

import os
import shlex
import shutil
from collections.abc import Mapping
from pathlib import Path

from vibe.desktop_runtime import private_desktop_node_bin

_SUPPORTED_ENV_INTERPRETERS = frozenset({"node", "bun"})


def _resolved_command_path(binary: str, env: Mapping[str, str]) -> Path | None:
    expanded = Path(binary).expanduser()
    has_path_separator = os.sep in binary or (
        os.altsep is not None and os.altsep in binary
    )
    if expanded.is_absolute() or has_path_separator:
        return expanded
    resolved = shutil.which(binary, path=env.get("PATH", ""))
    return Path(resolved) if resolved else None


def _env_shebang_interpreter(binary: str, env: Mapping[str, str]) -> str | None:
    path = _resolved_command_path(binary, env)
    if path is None:
        return None
    try:
        with path.open("rb") as handle:
            first_line = (
                handle.readline(512)
                .decode("utf-8", errors="replace")
                .strip()
            )
    except OSError:
        return None
    if not first_line.startswith("#!"):
        return None
    try:
        parts = shlex.split(first_line[2:].strip())
    except ValueError:
        return None
    if not parts or Path(parts[0]).name != "env":
        return None
    arguments = parts[1:]
    if arguments[:1] == ["-S"]:
        arguments = arguments[1:]
    if not arguments or arguments[0] not in _SUPPORTED_ENV_INTERPRETERS:
        return None
    return arguments[0]


def codex_interpreter_path_fallback(
    binary: str,
    base_env: Mapping[str, str] | None = None,
) -> str | None:
    """Return PATH with private Node appended when an env shebang needs it.

    The user's PATH remains first. Bun launchers receive no fallback because
    the Desktop Runtime does not bundle Bun.
    """

    env = dict(os.environ if base_env is None else base_env)
    interpreter = _env_shebang_interpreter(binary, env)
    if interpreter is None or shutil.which(interpreter, path=env.get("PATH", "")):
        return None
    if interpreter != "node":
        return None
    node = private_desktop_node_bin(env)
    if node is None:
        return None
    node_dir = str(node.parent)
    current_path = env.get("PATH", "")
    return os.pathsep.join([entry for entry in (current_path, node_dir) if entry])
