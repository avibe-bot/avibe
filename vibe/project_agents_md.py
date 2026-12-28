"""Read/write a project's ``AGENTS.md`` with a ``CLAUDE.md`` fallback.

The workbench lets a user edit the project-level ``AGENTS.md`` straight from the
Web UI. ``AGENTS.md`` is the canonical agent-instructions file; ``CLAUDE.md`` is
the legacy / Claude-specific name. To keep both tool families working off one
source of truth, the editor offers an optional "migrate ``CLAUDE.md`` into
``AGENTS.md`` and symlink them" toggle:

- **Read** prefers ``AGENTS.md``; when it is missing it falls back to the
  ``CLAUDE.md`` content so an existing project is not shown an empty editor.
- **Save** always writes ``AGENTS.md``. When the symlink toggle is on, it makes
  ``CLAUDE.md`` a symlink pointing at ``AGENTS.md`` — *replacing a real
  ``CLAUDE.md`` file if present*. That is safe because the file's content was
  already read into the editor (and thus written into ``AGENTS.md``) before the
  replacement, so the two are unified rather than losing data.

The functions here are deliberately pure filesystem helpers that operate on an
already-resolved project directory, so the HTTP layer only handles project-id
resolution and the symlink reconciliation stays unit-testable in isolation.
"""

from __future__ import annotations

from contextlib import closing
import errno
import os
from pathlib import Path
import secrets

from config.atomic_io import write_atomic
from core.agent_core.tools.paths import Mutation
from core.agent_core.tools.write import write_bytes
from core.file_browser_work import step
from core.live_database_files import is_link_resolution_loop

AGENTS_FILENAME = "AGENTS.md"
CLAUDE_FILENAME = "CLAUDE.md"


def _claude_points_to_agents(claude: Path) -> bool:
    """Either direction counts. A broken pair is not a shared text."""
    agents = claude.parent / AGENTS_FILENAME
    try:
        return (agents.is_symlink() or claude.is_symlink()) and agents.samefile(claude)
    except OSError:
        return False


def _is_regular_file(path: Path) -> bool:
    """A separate real file that migration would replace, not shared instructions."""
    return path.is_file() and not path.is_symlink() and not _claude_points_to_agents(path)


def read_agents_md(project_dir: Path) -> dict:
    """Return the editor seed for ``project_dir``.

    ``source`` is ``"agents"`` / ``"claude"`` / ``"none"`` so the UI can show a
    "loaded from CLAUDE.md" notice when the content came from the fallback.
    """
    agents = project_dir / AGENTS_FILENAME
    claude = project_dir / CLAUDE_FILENAME
    if agents.is_file():
        content, source = agents.read_text(encoding="utf-8"), "agents"
    elif claude.is_file():
        content, source = claude.read_text(encoding="utf-8"), "claude"
    else:
        content, source = "", "none"
    return {
        "content": content,
        "source": source,
        "symlinked": _claude_points_to_agents(claude),
        "claude_is_regular_file": _is_regular_file(claude),
    }


class _EditorSave(Mutation):
    def publish(self) -> None:
        step(publish=True)


def save_agents_md(project_dir: Path, content: str, symlink: bool) -> dict:
    """Write ``AGENTS.md`` and reconcile the ``CLAUDE.md`` symlink to ``symlink``.

    Invariant: this only ever creates, re-points, or removes a *symlink* named
    ``CLAUDE.md`` — except when ``symlink`` is on, where a real ``CLAUDE.md`` is
    intentionally replaced by the symlink (its content is preserved in
    ``AGENTS.md``, written just above). Toggling off never deletes a real file.
    """
    agents = project_dir / AGENTS_FILENAME
    claude = project_dir / CLAUDE_FILENAME
    step(publish=True)
    data = content.replace("\n", os.linesep).encode("utf-8")
    try:
        with closing(write_bytes(str(agents), data, mutation=_EditorSave(str(project_dir)))) as chunks:
            for _ in chunks:
                step()
    except OSError as exc:
        # An old migration closed a loop. Replace only the broken entry, not its referent.
        if (not is_link_resolution_loop(exc) or not agents.is_symlink() or not claude.is_symlink()
                or claude.parent / claude.readlink() != agents):
            raise
        write_atomic(agents, data, before_replace=lambda: step(publish=True))
        symlink = True

    migrated = False
    symlink_error: str | None = None
    if symlink:
        # Ensure CLAUDE.md -> AGENTS.md; idempotent when already so. Build the
        # new link under a temp name and atomically swap it in, so a failed
        # os.symlink (e.g. unprivileged Windows) never deletes the original
        # CLAUDE.md without leaving a replacement behind.
        if not _claude_points_to_agents(claude):
            was_regular = _is_regular_file(claude)
            tmp = claude.with_name(f'.{CLAUDE_FILENAME}.{secrets.token_hex(8)}.tmp')
            try:
                step(publish=True)
                os.symlink(AGENTS_FILENAME, tmp)  # relative target, sibling file
                try:
                    if agents.read_bytes() != data or (claude.exists() and agents.samefile(claude)):
                        raise OSError(errno.EAGAIN, os.strerror(errno.EAGAIN))
                    step(publish=True)
                    os.replace(tmp, claude)
                finally:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                migrated = was_regular
            except OSError as err:  # e.g. unprivileged Windows symlink
                symlink_error = str(err)
    else:
        # Only remove the CLAUDE.md -> AGENTS.md link this feature manages; a
        # foreign symlink or a real CLAUDE.md file is left untouched.
        if claude.is_symlink() and claude.parent / claude.readlink() == agents:
            try:
                step(publish=True)
                claude.unlink()
            except OSError as err:
                symlink_error = str(err)

    return {
        "symlinked": _claude_points_to_agents(claude),
        "claude_is_regular_file": _is_regular_file(claude),
        "migrated": migrated,
        "symlink_error": symlink_error,
    }
