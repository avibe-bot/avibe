from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .base import (
    NativeSessionProvider,
    build_tail_preview,
    derive_first_prompt_title,
    dt_from_ts,
    normalize_title_text,
    parse_json_blob,
)
from .types import BackendSessionTitle, NativeResumeSession

if TYPE_CHECKING:
    from config.v2_sessions import ActivePollInfo

logger = logging.getLogger(__name__)


class OpenCodeNativeStoreBusyError(RuntimeError):
    """Raised when OpenCode's SQLite store is locked and non-waiting fork reads cannot proceed."""


@dataclass(frozen=True)
class OpenCodeForkPoint:
    available: bool
    message_id: str | None = None
    empty_history: bool = False
    after_idle_id: str | None = None


def _v1_step_spans_input(message: dict, input_time: object) -> bool:
    if message.get("role") != "assistant":
        return False
    timing = message.get("time") or {}
    created = timing.get("created")
    if not isinstance(created, (int, float)) or not isinstance(input_time, (int, float)) or created > input_time:
        return False
    completed = timing.get("completed")
    if completed is None:
        return not message.get("finish")
    return isinstance(completed, (int, float)) and completed > input_time


class OpenCodeNativeSessionProvider(NativeSessionProvider):
    agent_name = "opencode"
    _IGNORED_TITLE_PREFIXES = ("New session - ", "Child session - ", "vibe-remote:")

    def __init__(self, db_path: str | None = None):
        self.db_path = Path(db_path).expanduser() if db_path else self.default_db_path()

    @staticmethod
    def default_db_path() -> Path:
        data_home = os.environ.get("XDG_DATA_HOME")
        base = Path(data_home).expanduser() if data_home else Path.home() / ".local" / "share"
        return base / "opencode" / "opencode.db"

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)

    def offline_v2_history(self, native_session_id: str, directory: str) -> list[dict] | None:
        """Read one snapshot. None means no proof; [] means clear with no usable answer."""
        try:
            with closing(self._connect()) as conn:
                conn.execute("PRAGMA query_only = ON")
                conn.execute("BEGIN")
                session = conn.execute(
                    "SELECT directory FROM session_v2 WHERE id = ?", (native_session_id,),
                ).fetchone()
                if not session or session[0] not in self._directory_candidates(directory):
                    return None
                if conn.execute(
                    "SELECT 1 FROM session_inbox WHERE session_id = ? LIMIT 1", (native_session_id,),
                ).fetchone():
                    return None
                rows = conn.execute(
                    "SELECT id, type, data FROM session_message WHERE session_id = ? "
                    "AND type IN ('user','assistant','idle') ORDER BY seq DESC LIMIT 64", (native_session_id,),
                ).fetchall()
                return [{**json.loads(data), "type": kind, "id": mid} for mid, kind, data in reversed(rows)]
        except (sqlite3.Error, ValueError, TypeError):
            return None

    @staticmethod
    def _table_names(conn: sqlite3.Connection) -> set[str]:
        return {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            if row and row[0]
        }

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
        return {
            str(row[1])
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
            if len(row) > 1 and row[1]
        }

    @staticmethod
    def _directory_candidates(working_path: str) -> tuple[str, ...]:
        resolved = os.path.realpath(working_path)
        return tuple(dict.fromkeys((working_path, resolved)))

    def _query_session_table_metadata(
        self,
        conn: sqlite3.Connection,
        table: str,
        store: str,
        working_path: str,
        dir_candidates: tuple[str, ...],
    ) -> list[NativeResumeSession]:
        cols = self._table_columns(conn, table)
        if "id" not in cols or "directory" not in cols:
            return []
        title_col = "title" if "title" in cols else "''"
        created_col = "time_created" if "time_created" in cols else "NULL"
        updated_col = "time_updated" if "time_updated" in cols else "NULL"
        placeholders = ", ".join("?" for _ in dir_candidates)
        where_clauses = [f"directory IN ({placeholders})"]
        if "parent_id" in cols:
            where_clauses.append("parent_id IS NULL")
        if "time_archived" in cols:
            where_clauses.append("time_archived IS NULL")
        query = (
            f"SELECT id, {title_col}, {created_col}, {updated_col} "
            f"FROM {table} "
            f"WHERE {' AND '.join(where_clauses)} "
            "ORDER BY time_updated DESC, id DESC"
            if "time_updated" in cols
            else f"SELECT id, {title_col}, {created_col}, {updated_col} "
            f"FROM {table} "
            f"WHERE {' AND '.join(where_clauses)} "
            "ORDER BY id DESC"
        )
        rows: list[NativeResumeSession] = []
        for session_id, title, created_ms, updated_ms in conn.execute(query, dir_candidates).fetchall():
            created_at = dt_from_ts(created_ms, millis=True)
            updated_at = dt_from_ts(updated_ms, millis=True)
            rows.append(
                NativeResumeSession(
                    agent="opencode",
                    agent_prefix="oc",
                    native_session_id=str(session_id),
                    working_path=working_path,
                    created_at=created_at,
                    updated_at=updated_at,
                    sort_ts=(updated_at or created_at).timestamp() if (updated_at or created_at) else 0.0,
                    locator={"title": str(title or ""), "store": store},
                )
            )
        return rows

    def list_metadata(self, working_path: str) -> list[NativeResumeSession]:
        if not self.db_path.exists():
            return []
        by_id: dict[str, NativeResumeSession] = {}
        dir_candidates = self._directory_candidates(working_path)
        try:
            with closing(self._connect()) as conn:
                tables = self._table_names(conn)
                v2_known_ids: set[str] = set()
                if "session_v2" in tables:
                    v2_cols = self._table_columns(conn, "session_v2")
                    if "id" in v2_cols and "directory" in v2_cols:
                        placeholders = ", ".join("?" for _ in dir_candidates)
                        v2_known_ids = {
                            str(row[0])
                            for row in conn.execute(
                                f"SELECT id FROM session_v2 WHERE directory IN ({placeholders})",
                                dir_candidates,
                            ).fetchall()
                            if row and row[0]
                        }
                    for item in self._query_session_table_metadata(
                        conn, "session_v2", "v2", working_path, dir_candidates
                    ):
                        by_id[item.native_session_id] = item
                if "session" in tables:
                    for item in self._query_session_table_metadata(
                        conn, "session", "v1", working_path, dir_candidates
                    ):
                        if item.native_session_id in v2_known_ids:
                            continue
                        existing = by_id.get(item.native_session_id)
                        if existing is None or item.sort_ts > existing.sort_ts:
                            by_id[item.native_session_id] = item
        except Exception as exc:
            logger.warning("Failed to list OpenCode sessions for %s: %s", working_path, exc)
        return sorted(by_id.values(), key=lambda item: (item.sort_ts, item.native_session_id), reverse=True)

    @staticmethod
    def _v2_assistant_preview(conn: sqlite3.Connection, native_session_id: str) -> str:
        cursor = conn.execute(
            """
            SELECT data
            FROM session_message
            WHERE session_id = ? AND type = 'assistant'
            ORDER BY seq DESC
            LIMIT 20
            """,
            (native_session_id,),
        )
        for (blob,) in cursor.fetchall():
            data = parse_json_blob(blob)
            content = data.get("content")
            if isinstance(content, list):
                for part in reversed(content):
                    if isinstance(part, dict) and part.get("type") == "text":
                        text = str(part.get("text") or "").strip()
                        if text:
                            return text
            text = str(data.get("text") or "").strip()
            if text:
                return text
        return ""

    @staticmethod
    def _v1_assistant_preview(conn: sqlite3.Connection, native_session_id: str) -> str:
        cursor = conn.execute(
            """
            SELECT m.data, p.data
            FROM part p
            JOIN message m ON m.id = p.message_id
            WHERE p.session_id = ?
            ORDER BY p.time_created DESC, p.id DESC
            """,
            (native_session_id,),
        )
        for message_blob, part_blob in cursor.fetchall():
            message_data = parse_json_blob(message_blob)
            if message_data.get("role") != "assistant":
                continue
            part_data = parse_json_blob(part_blob)
            if part_data.get("type") != "text":
                continue
            text = str(part_data.get("text") or "").strip()
            if text:
                return text
        return ""

    def hydrate_preview(self, item: NativeResumeSession) -> NativeResumeSession:
        preview = ""
        if not self.db_path.exists():
            return item
        store = str(item.locator.get("store") or "").strip().lower()
        try:
            with closing(self._connect()) as conn:
                tables = self._table_names(conn)
                has_v2 = "session_message" in tables
                has_v1 = "part" in tables and "message" in tables
                if store == "v2":
                    if has_v2:
                        preview = self._v2_assistant_preview(conn, item.native_session_id)
                elif store == "v1":
                    if has_v1:
                        preview = self._v1_assistant_preview(conn, item.native_session_id)
                else:
                    if has_v2:
                        preview = self._v2_assistant_preview(conn, item.native_session_id)
                    if not preview and has_v1:
                        preview = self._v1_assistant_preview(conn, item.native_session_id)
        except Exception as exc:
            logger.warning("Failed to hydrate OpenCode session %s: %s", item.native_session_id, exc)
        item.last_agent_message = preview
        fallback = str(item.locator.get("title") or item.native_session_id)
        item.last_agent_tail = build_tail_preview(preview or fallback)
        return item

    @staticmethod
    def _v2_running_fork_point(
        conn: sqlite3.Connection,
        native_session_id: str,
        *,
        include_completed_assistant_tail: bool,
    ) -> OpenCodeForkPoint:
        last_row = conn.execute(
            """
            SELECT seq, id, type, data
            FROM session_message
            WHERE session_id = ? AND type IN ('user', 'assistant', 'idle')
            ORDER BY seq DESC
            LIMIT 1
            """,
            (native_session_id,),
        ).fetchone()
        if last_row is None:
            return OpenCodeForkPoint(available=False)
        last_seq, last_id, last_type, last_blob = last_row
        if last_type == "idle":
            # Preserve the idle itself. A child may be forked again during
            # its first turn, when this is still its last settled marker.
            return OpenCodeForkPoint(available=bool(last_id), after_idle_id=last_id)
        if last_type == "assistant" and not include_completed_assistant_tail:
            last_data = parse_json_blob(last_blob)
            if (last_data.get("time") or {}).get("completed") and last_data.get("finish") != "tool-calls":
                return OpenCodeForkPoint(available=False)

        # A steer adds another user row, even after a completed assistant step.
        # Idle ends the whole turn. Before the first idle, Avibe selects a model
        # before sending the prompt. Older imported transcripts can lack both
        # markers; keep their latest-user cut instead of losing prior history.
        marker = None
        for kind in ("idle", "model-switched"):
            marker = conn.execute(
                "SELECT seq FROM session_message WHERE session_id = ? AND type = ? AND seq < ? "
                "ORDER BY seq DESC LIMIT 1",
                (native_session_id, kind, last_seq),
            ).fetchone()
            if marker:
                break
        if marker:
            user_row = conn.execute(
                "SELECT seq, id FROM session_message WHERE session_id = ? AND type = 'user' "
                "AND seq > ? AND seq <= ? ORDER BY seq LIMIT 1",
                (native_session_id, marker[0], last_seq),
            ).fetchone()
        else:
            user_row = conn.execute(
                "SELECT seq, id FROM session_message WHERE session_id = ? AND type = 'user' "
                "AND seq <= ? ORDER BY seq DESC LIMIT 1",
                (native_session_id, last_seq),
            ).fetchone()
        if not user_row or not str(user_row[1] or "").strip():
            return OpenCodeForkPoint(available=False)
        user_seq, user_id = user_row

        prior_row = conn.execute(
            """
            SELECT 1
            FROM session_message
            WHERE session_id = ?
              AND type IN ('user', 'assistant')
              AND seq < ?
            ORDER BY seq DESC
            LIMIT 1
            """,
            (native_session_id, user_seq),
        ).fetchone()
        if prior_row is None:
            return OpenCodeForkPoint(available=True, message_id=None, empty_history=True)
        return OpenCodeForkPoint(available=True, message_id=user_id, empty_history=False)

    def fork_point_after_idle(self, native_session_id: str, idle_id: str) -> OpenCodeForkPoint:
        """Translate an inclusive reservation to the V2 API's exclusive before ID."""
        try:
            with closing(self._connect()) as conn:
                row = conn.execute(
                    """
                    SELECT (
                        SELECT next.id FROM session_message AS next
                        WHERE next.session_id = idle.session_id AND next.seq > idle.seq
                        ORDER BY next.seq LIMIT 1
                    )
                    FROM session_message AS idle
                    WHERE idle.session_id = ? AND idle.id = ? AND idle.type = 'idle'
                    """,
                    (native_session_id, idle_id),
                ).fetchone()
        except sqlite3.Error as exc:
            logger.warning("Failed to resolve OpenCode fork after idle for %s: %s", native_session_id, exc)
            return OpenCodeForkPoint(available=False)
        # A missing anchor is not permission to copy a newer tip.
        if row is None:
            return OpenCodeForkPoint(available=False)
        return OpenCodeForkPoint(available=True, message_id=row[0])

    @staticmethod
    def _v1_running_fork_point(
        conn: sqlite3.Connection,
        native_session_id: str,
        *,
        include_completed_assistant_tail: bool,
        start_attempt_id: str | None = None,
        poll: ActivePollInfo | None = None,
    ) -> OpenCodeForkPoint:
        # V1 has no idle marker. A durable Turn can span a completed answer
        # and a steer, so prefer its original prompt's exact native part.
        if poll:
            poll_attempt = poll.processing_indicator.get("delivery_start_attempt_id")
            if start_attempt_id and poll_attempt and start_attempt_id != poll_attempt:
                poll = None  # A later Turn cannot supply the reserved Turn's baseline.
            else:
                start_attempt_id = start_attempt_id or poll_attempt
        if start_attempt_id:
            from modules.agents.opencode.server import native_part_id_for_attempt

            try:
                part_id = native_part_id_for_attempt(start_attempt_id)
            except ValueError:
                pass  # Older attempts may lack a canonical native identity.
            else:
                row = conn.execute(
                    "SELECT m.id, m.data FROM part p JOIN message m ON m.id = p.message_id "
                    "WHERE p.id = ? AND p.session_id = ?",
                    (part_id, native_session_id),
                ).fetchone()
                if row and row[0] and parse_json_blob(row[1]).get("role") == "user":
                    return OpenCodeForkPoint(available=True, message_id=row[0])
            if poll is None:
                # A claim alone is not evidence that the last native user
                # belongs to it. Preserve the previous interrupted turn.
                return OpenCodeForkPoint(available=False)

        cursor = conn.execute(
            """
            SELECT m.id, m.data, MIN(p.time_created) AS first_seen
            FROM part p
            JOIN message m ON m.id = p.message_id
            WHERE p.session_id = ?
            GROUP BY m.id, m.data
            ORDER BY first_seen ASC, m.id ASC
            """,
            (native_session_id,),
        )
        if poll is not None:
            # During an upgrade the last completed checkpoint can still be
            # V1 while the poll only contains the tail of V2 history. Nothing
            # before a known prior row is part of this prompt.
            prior_ids = set(poll.baseline_message_ids)
            start_ms = int(poll.started_at * 1000)
            found_baseline = start_ms > 0
            first_user = None
            for message_id, blob, first_seen in cursor:
                if message_id in prior_ids or first_seen < start_ms:
                    found_baseline = True
                    first_user = None
                elif found_baseline and first_user is None and parse_json_blob(blob).get("role") == "user":
                    first_user = message_id
            return OpenCodeForkPoint(available=bool(first_user), message_id=first_user)

        messages = [
            (str(message_id or "").strip(), parse_json_blob(message_blob))
            for message_id, message_blob, _first_seen in cursor
        ]
        if not messages:
            return OpenCodeForkPoint(available=False)
        last_message = messages[-1][1]
        if last_message.get("role") == "assistant":
            if (
                (last_message.get("time") or {}).get("completed")
                and last_message.get("finish") != "tool-calls"
                and not include_completed_assistant_tail
            ):
                return OpenCodeForkPoint(available=False)
        elif last_message.get("role") != "user":
            return OpenCodeForkPoint(available=False)

        # Without a saved start, only overlapping output proves a steer.
        # Consecutive inputs or a stopped tool step can span separate turns.
        for index in range(len(messages) - 1, -1, -1):
            message_id, message = messages[index]
            if message.get("role") != "user":
                continue
            input_time = (message.get("time") or {}).get("created")
            if index and _v1_step_spans_input(messages[index - 1][1], input_time):
                continue
            return OpenCodeForkPoint(available=bool(message_id), message_id=message_id or None)
        return OpenCodeForkPoint(available=False)

    def running_fork_point_before_latest_user(
        self,
        native_session_id: str,
        *,
        include_completed_assistant_tail: bool = False,
        protocol: str | None = None,
        start_attempt_id: str | None = None,
        poll: ActivePollInfo | None = None,
        busy_timeout_ms: int | None = None,
        raise_on_busy: bool = False,
    ) -> OpenCodeForkPoint:
        """Return the immutable fork point that excludes the latest user turn."""

        if not self.db_path.exists():
            return OpenCodeForkPoint(available=False)
        normalized_protocol = str(protocol or "").strip().lower() or None
        try:
            with closing(self._connect()) as conn:
                if busy_timeout_ms is not None:
                    conn.execute(f"PRAGMA busy_timeout = {max(0, int(busy_timeout_ms))}")
                tables = self._table_names(conn)
                has_v2 = "session_v2" in tables and "session_message" in tables
                has_v1 = "part" in tables and "message" in tables
                if normalized_protocol == "v2":
                    if not has_v2:
                        return OpenCodeForkPoint(available=False)
                    return self._v2_running_fork_point(
                        conn,
                        native_session_id,
                        include_completed_assistant_tail=include_completed_assistant_tail,
                    )
                if normalized_protocol == "v1":
                    if not has_v1:
                        return OpenCodeForkPoint(available=False)
                    return self._v1_running_fork_point(
                        conn,
                        native_session_id,
                        start_attempt_id=start_attempt_id,
                        poll=poll,
                        include_completed_assistant_tail=include_completed_assistant_tail,
                    )
                if has_v2:
                    has_v2_rows = conn.execute(
                        "SELECT 1 FROM session_message WHERE session_id = ? LIMIT 1",
                        (native_session_id,),
                    ).fetchone()
                    if has_v2_rows is not None:
                        return self._v2_running_fork_point(
                            conn,
                            native_session_id,
                            include_completed_assistant_tail=include_completed_assistant_tail,
                        )
                if has_v1:
                    return self._v1_running_fork_point(
                        conn,
                        native_session_id,
                        start_attempt_id=start_attempt_id,
                        poll=poll,
                        include_completed_assistant_tail=include_completed_assistant_tail,
                    )
        except sqlite3.OperationalError as exc:
            if raise_on_busy and ("locked" in str(exc).lower() or "busy" in str(exc).lower()):
                raise OpenCodeNativeStoreBusyError(str(exc)) from exc
            logger.warning("Failed to read OpenCode fork point for %s: %s", native_session_id, exc)
        except Exception as exc:
            logger.warning("Failed to read OpenCode fork point for %s: %s", native_session_id, exc)
        return OpenCodeForkPoint(available=False)

    @classmethod
    def is_ignored_title(cls, title: str) -> bool:
        return any(title.startswith(prefix) for prefix in cls._IGNORED_TITLE_PREFIXES)

    def get_title(
        self,
        *,
        native_session_id: str,
        working_path: str,
        first_user_message: str = "",
    ) -> BackendSessionTitle | None:
        title = ""
        if self.db_path.exists():
            dir_candidates = self._directory_candidates(working_path)
            placeholders = ", ".join("?" for _ in dir_candidates)
            row = None
            try:
                with closing(self._connect()) as conn:
                    tables = self._table_names(conn)
                    for table in ("session_v2", "session"):
                        if table not in tables:
                            continue
                        row = conn.execute(
                            f"""
                            SELECT title
                            FROM {table}
                            WHERE id = ? AND directory IN ({placeholders})
                            LIMIT 1
                            """,
                            (native_session_id, *dir_candidates),
                        ).fetchone()
                        if row is not None:
                            break
            except Exception as exc:
                logger.warning("Failed to read OpenCode session title %s: %s", native_session_id, exc)
                row = None
            title = normalize_title_text(str(row[0] or "")) if row else ""
        if title and not self.is_ignored_title(title):
            return BackendSessionTitle(title=title, source="backend", confidence="high")
        return derive_first_prompt_title(first_user_message)
