"""Private, Session-scoped edits. The caller owns the transaction and edit fence."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from pathlib import PurePosixPath, PureWindowsPath
from typing import Literal

from sqlalchemy.engine import Connection

logger = logging.getLogger(__name__)
MAX_TEXT_BYTES = 65_536
MAX_ID_BYTES = 8_192
_PERSON_MODULES = frozenset({"skills-catalog", "mcp-catalog", "agent-instructions"})
_LIST = (
    "SELECT block_id,action,text,created_at FROM session_prompt_overrides "
    "WHERE session_id=? ORDER BY block_id"
)


def editable(block_id: str) -> bool:
    # A file ID is only ever compared with discovered paths. Never open one from storage.
    return block_id in _PERSON_MODULES or (
        block_id.startswith("file:") and (PurePosixPath(block_id[5:]).is_absolute() or PureWindowsPath(block_id[5:]).is_absolute())
    )


def _check_string(value: object, limit: int) -> None:
    if not isinstance(value, str) or "\x00" in value or not value.strip():
        raise ValueError("invalid_change")
    try:
        if len(value) > limit or len(value.encode("utf-8")) > limit:
            raise ValueError("limit")
    except UnicodeEncodeError:
        raise ValueError("invalid_change") from None


def _check_block(block_id: str) -> None:
    _check_string(block_id, MAX_ID_BYTES)
    if not editable(block_id):
        raise ValueError("locked_block")


def _check_target(conn: Connection, session_id: str) -> None:
    target = conn.exec_driver_sql(
        "SELECT agent_backend,status FROM agent_sessions WHERE id=?", (session_id,),
    ).first()
    if not target or target.agent_backend != "vibey":
        raise ValueError("not_vibey")
    if target.status != "active":
        raise ValueError("archived")


@dataclass(frozen=True)
class Override:
    block_id: str
    action: Literal["replace", "remove"]
    text: str | None = field(repr=False)
    created_at: str

    def __post_init__(self) -> None:
        _check_block(self.block_id)
        _check_string(self.created_at, 128)
        if self.action == "replace":
            _check_string(self.text, MAX_TEXT_BYTES)
        elif self.action != "remove" or self.text is not None:
            raise ValueError("invalid_change")


def list_overrides(conn: Connection, session_id: str) -> tuple[Override, ...]:
    """Strict read for editing. A failed read must not look like an empty edit set."""
    return tuple(Override(*row) for row in conn.exec_driver_sql(_LIST, (session_id,)))


def set_override(
    conn: Connection, session_id: str, block_id: str, action: Literal["replace", "remove"], text: str | None = None,
) -> None:
    row = Override(block_id, action, text, datetime.now(timezone.utc).isoformat())
    _check_target(conn, session_id)
    conn.exec_driver_sql(
        "INSERT INTO session_prompt_overrides(session_id,block_id,action,text,created_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(session_id,block_id) DO UPDATE SET action=excluded.action,text=excluded.text,"
        "created_at=excluded.created_at",
        (session_id, block_id, action, text, row.created_at),
    )


def clear_override(conn: Connection, session_id: str, block_id: str) -> None:
    _check_block(block_id)
    _check_target(conn, session_id)
    conn.exec_driver_sql("DELETE FROM session_prompt_overrides WHERE session_id=? AND block_id=?", (session_id, block_id))


def restore(conn: Connection, session_id: str, overrides: tuple[Override, ...]) -> None:
    """Restore exactly the saved marker (including timestamps), never a caller-supplied set."""
    _check_target(conn, session_id)
    if list_overrides(conn, session_id) == overrides:
        return
    conn.exec_driver_sql("DELETE FROM session_prompt_overrides WHERE session_id=?", (session_id,))
    if overrides:
        conn.exec_driver_sql(
            "INSERT INTO session_prompt_overrides(session_id,block_id,action,text,created_at) VALUES (?,?,?,?,?)",
            [(session_id, row.block_id, row.action, row.text, row.created_at) for row in overrides],
        )


def release_session(conn: Connection, session_id: str) -> None:
    try:
        conn.exec_driver_sql("DELETE FROM session_prompt_overrides WHERE session_id=?", (session_id,))
    except Exception:
        logger.warning("Optional Session prompt store unavailable during cleanup")
