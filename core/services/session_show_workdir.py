"""Follow only a Session's own generated Show workspace after a home move."""
from __future__ import annotations

import os
import stat
from pathlib import Path

from sqlalchemy import Connection, select

from config import paths
from storage.agent_session_rows import SESSION_ID_ALPHABET, try_reserve_write_lock
from storage.bot_session_paths import current_home_spellings, former_home_parts
from storage.models import agent_sessions


def relocated_show_workdir(conn: Connection, session_id: str, stored: object) -> str | None:
    """Return None to keep the ordinary reader, never to recreate a missing former Show workspace."""
    # At reservation the caller selects any explicit cwd *before* this random id is allocated.
    if (not isinstance(stored, str) or session_id not in stored or not session_id.startswith("ses")
            or len(session_id) != 13 or any(c not in SESSION_ID_ALPHABET for c in session_id[3:])):
        return None
    home = paths.get_vibe_remote_dir()
    parts = former_home_parts(stored, current_home_spellings(home))
    start = next((i for i in range(1, len(parts) - 1) if parts[i:i + 2] == ("show", session_id)), None)
    if start is None:
        return None

    unusable = f"agent session {session_id} workdir is not usable: {stored}"
    if os.path.isabs(stored):
        try:
            os.stat(stored)  # Only existence, never discover or walk a former home.
        except (FileNotFoundError, PermissionError, NotADirectoryError):
            # The former account may deny traversal, or an ancestor may now be a file.
            pass
        except OSError as exc:
            raise RuntimeError(unusable) from exc
        else:
            return None  # Including an existing non-directory: preserve the original reader's error.

    destination = home
    for part in parts[start:]:
        # A foreign path component must remain exactly one ordinary component on this host.
        child = Path(part)
        if child.parts != (part,) or child.anchor or (os.name == "nt" and child.is_reserved()):
            raise RuntimeError(unusable)
        destination /= part
        try:
            info = destination.lstat()
        except OSError as exc:
            raise RuntimeError(unusable) from exc
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise RuntimeError(unusable)

    result = str(destination)
    if try_reserve_write_lock(conn):
        # Re-read on the very connection which chose this Session, under its writer reservation.
        condition = agent_sessions.c.id == session_id
        saved = conn.execute(select(agent_sessions.c.workdir, agent_sessions.c.status).where(condition)).first()
        if saved is None or saved.status == "archived":
            raise LookupError(f"agent session target does not exist: {session_id}")
        if saved.workdir == stored:
            conn.execute(agent_sessions.update().where(condition).values(workdir=result))
        elif saved.workdir != result:
            raise RuntimeError(unusable)
    return result
