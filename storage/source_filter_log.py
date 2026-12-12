"""Private, disposable source-filter history, independent of the transcript and its backups."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterator, TypeVar

from config import paths
from storage.lock import MigrationFileLock

if TYPE_CHECKING:
    from core.handlers.model_hub.source_filter_log import RewriteLogEntry

logger = logging.getLogger(__name__)
FILE_NAME = "source-filter-rewrites.sqlite"
MAX_ENTRIES = 200
MAX_DAYS = 7
MAX_BYTES = 50_000_000
MAX_SIDE_BYTES = 1_000_000

_SCHEMA = """CREATE TABLE IF NOT EXISTS rewrites (
    id TEXT PRIMARY KEY NOT NULL, created_at TEXT NOT NULL, tool TEXT NOT NULL, hook TEXT NOT NULL,
    session_id TEXT NOT NULL, turn_id TEXT, call_ref TEXT, model TEXT NOT NULL, effort TEXT,
    elapsed_ms INTEGER NOT NULL, outcome TEXT NOT NULL, reason TEXT, input_tokens INTEGER,
    output_tokens INTEGER, truncated INTEGER NOT NULL,
    original_text TEXT NOT NULL, rewritten_text TEXT
)"""
# Explicit projection: list and activity lookups must never load either body.
_METADATA = """id, created_at, tool, hook, session_id, turn_id, call_ref, model, effort,
               elapsed_ms, outcome, reason, input_tokens, output_tokens, truncated"""
_T = TypeVar("_T")


class LogUnavailable(Exception):
    """No storage diagnostics or data should cross the API boundary."""


def timestamp(value: str) -> str:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Expected a timestamp with timezone")
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _cutoff() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=MAX_DAYS)).isoformat(timespec="microseconds")


def _private_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PermissionError
    if info.st_mode & 0o600 != 0o600:
        raise PermissionError
    if os.name != "nt" and stat.S_IMODE(info.st_mode) != 0o600:
        path.chmod(0o600)
    return True


def _open_lock(path: Path):
    if not _private_file(path):
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        except FileExistsError:
            if not _private_file(path):
                raise
    return path.open("r+", encoding="utf-8")


def _transaction(path: Path, operation: Callable[[sqlite3.Connection], _T], create: bool) -> _T:
    if not _private_file(path):
        if not create:
            raise FileNotFoundError
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
    # Never let SQLite create a world-readable file. Default rollback journal;
    # FULL auto-vacuum returns deleted pages to the OS at commit, including clear-all.
    uri = path.absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA secure_delete=ON")
        if create:
            db.execute("PRAGMA auto_vacuum=FULL")
        db.execute("BEGIN IMMEDIATE" if create else "BEGIN")
        if create:
            db.execute(_SCHEMA)
            db.execute("CREATE INDEX IF NOT EXISTS rewrite_time ON rewrites(created_at, id)")
        return operation(db)


def _files(path: Path) -> list[Path]:
    # Only these exact filenames belong to this generation. Never glob on deletion.
    parts = [path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm", "")]
    return [part for part in parts if _private_file(part)]


def _quarantine(path: Path) -> Path:
    return path.with_name(path.name + ".corrupt")


def _discard(path: Path) -> None:
    for part in _files(path):
        part.unlink()


@contextmanager
def _locked(*, create: bool = False) -> Iterator[Path | None]:
    """Serialize all opens, replacements and deletions across Web and controller."""
    try:
        path = paths.get_state_dir() / FILE_NAME
        if not create and not _files(path) and not _files(_quarantine(path)):
            yield None
            return
        path.parent.stat()  # Never provision a missing state directory on behalf of a turn.
        with MigrationFileLock(path.with_suffix(".lock"), timeout_seconds=0.25, _handle_opener=_open_lock):
            yield path
    except Exception as exc:
        # Even a SQLite error may include sensitive data.
        logger.warning("Source filter rewrite log unavailable (%s)", type(exc).__name__)
        raise LogUnavailable from None


def _corrupt(exc: sqlite3.DatabaseError) -> bool:
    # SQLITE_CORRUPT or SQLITE_NOTADB only. Python 3.10 lacks error codes.
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xff in (11, 26)
    return str(exc) in {"database disk image is malformed", "file is not a database"}


def _write(path: Path, operation: Callable[[sqlite3.Connection], None], *, create: bool) -> None:
    quarantine = _quarantine(path)
    evidence = _files(quarantine)
    if evidence and max(part.stat().st_mtime for part in evidence) <= time.time() - MAX_DAYS * 86400:
        _discard(quarantine)
    if not create and not _private_file(path):
        return
    try:
        _transaction(path, operation, create)
    except sqlite3.DatabaseError as exc:
        if not _corrupt(exc):
            raise
        # Keep just the latest generation. Move the primary last and start a
        # fresh seven-day evidence window, even if recovery follows a long outage.
        parts = _files(path)
        _discard(quarantine)
        for part in parts:
            os.utime(part, None)
            part.replace(quarantine.with_name(quarantine.name + part.name[len(path.name):]))
        logger.warning("Corrupt source filter rewrite log moved aside")
        if create:
            _transaction(path, operation, create=True)


def _read(operation: Callable[[sqlite3.Connection], _T], *, missing: _T) -> _T:
    with _locked() as path:
        if path is None or not _private_file(path):
            return missing
        return _transaction(path, operation, create=False)


def _prune(db: sqlite3.Connection) -> None:
    db.execute("DELETE FROM rewrites WHERE created_at < ?", (_cutoff(),))
    db.execute("""DELETE FROM rewrites WHERE id IN (
        SELECT id FROM rewrites ORDER BY created_at DESC, id DESC LIMIT -1 OFFSET ?
    )""", (MAX_ENTRIES,))
    # Bound the committed file, not just the bodies. Free pages disappear on commit.
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    while (pages - db.execute("PRAGMA freelist_count").fetchone()[0]) * page_size > MAX_BYTES:
        if not db.execute("DELETE FROM rewrites WHERE id = (SELECT id FROM rewrites ORDER BY created_at, id LIMIT 1)").rowcount:
            break


def maintain() -> None:
    try:
        with _locked() as path:
            if path is not None:
                _write(path, _prune, create=False)
    except LogUnavailable:
        pass  # Independent of other retention policies and their availability.


def _clip(value: str | None) -> tuple[str | None, bool]:
    if value is None:
        return None, False
    raw = value[:MAX_SIDE_BYTES + 1].encode("utf-8")
    if len(raw) <= MAX_SIDE_BYTES:
        return value, False
    return raw[:MAX_SIDE_BYTES].decode("utf-8", errors="ignore"), True


def _record(entry: RewriteLogEntry) -> None:
    original, cut_before = _clip(entry.original_text)
    rewritten, cut_after = _clip(entry.rewritten_text)
    usage = entry.usage

    def insert(db: sqlite3.Connection) -> None:
        db.execute(f"""INSERT INTO rewrites ({_METADATA}, original_text, rewritten_text)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
            entry.id, timestamp(entry.created_at), entry.tool, entry.hook, entry.session_id, entry.turn_id,
            entry.call_ref, entry.model, entry.effort, entry.elapsed_ms, entry.outcome, entry.reason,
            usage["input_tokens"] if usage else None, usage["output_tokens"] if usage else None,
            entry.truncated or cut_before or cut_after, original, rewritten,
        ))
        _prune(db)

    with _locked(create=True) as path:
        assert path is not None
        _write(path, insert, create=True)


class SQLiteRewriteLogSink:
    async def record(self, entry: RewriteLogEntry) -> None:
        # Await for backpressure and read-after-record consistency. Both locks
        # have short timeouts; even a stalled filesystem cannot hold up a turn.
        try:
            await asyncio.wait_for(asyncio.to_thread(_record, entry), timeout=1)
        except LogUnavailable:
            pass
        except Exception as exc:
            logger.warning("Source filter rewrite log unavailable (%s)", type(exc).__name__)


def _entry(row: sqlite3.Row) -> dict:
    result = dict(row)
    inputs, outputs = result.pop("input_tokens"), result.pop("output_tokens")
    result["usage"] = None if inputs is None else {"input_tokens": inputs, "output_tokens": outputs}
    result["truncated"] = bool(result["truncated"])
    return result


def list_entries(*, limit: int = 50, cursor: tuple[str, str] | None = None,
                 session_id: str | None = None, tool: str | None = None, outcome: str | None = None) -> dict:
    empty = {"entries": [], "next_cursor": None, "count": 0, "bytes": 0,
             "max_entries": MAX_ENTRIES, "max_days": MAX_DAYS}

    def page(db: sqlite3.Connection) -> dict:
        cutoff = _cutoff()
        count = db.execute("SELECT count(*) FROM rewrites WHERE created_at >= ?", (cutoff,)).fetchone()[0]
        sql = f"SELECT {_METADATA} FROM rewrites WHERE created_at >= ?"
        params = [cutoff]
        for key, value in (("session_id", session_id), ("tool", tool), ("outcome", outcome)):
            if value is not None:
                sql += f" AND {key} = ?"
                params.append(value)
        if cursor:
            sql += " AND (created_at, id) < (?, ?)"
            params.extend(cursor)
        rows = db.execute(sql + " ORDER BY created_at DESC, id DESC LIMIT ?", (*params, limit + 1)).fetchall()
        entries = [_entry(row) for row in rows[:limit]]
        next_cursor = None
        if len(rows) > limit:
            next_cursor = f"{entries[-1]['created_at']}|{entries[-1]['id']}"
        return {**empty, "entries": entries, "count": count, "next_cursor": next_cursor}

    with _locked() as path:
        if path is None:
            return empty
        result = _transaction(path, page, create=False) if _private_file(path) else empty
        result["bytes"] = sum(part.stat().st_size for part in _files(path) + _files(_quarantine(path)))
        return result


def detail(entry_id: str) -> dict | None:
    def get(db: sqlite3.Connection) -> dict | None:
        row = db.execute(f"SELECT {_METADATA}, original_text, rewritten_text FROM rewrites "
                         "WHERE id = ? AND created_at >= ?", (entry_id, _cutoff())).fetchone()
        return _entry(row) if row else None

    return _read(get, missing=None)


def delete(entry_id: str | None) -> int:
    def remove(db: sqlite3.Connection) -> int:
        if entry_id is None:
            return db.execute("DELETE FROM rewrites").rowcount
        return db.execute("DELETE FROM rewrites WHERE id = ?", (entry_id,)).rowcount

    with _locked() as path:
        if path is None:
            return 0
        deleted = 0
        if _private_file(path):
            try:
                deleted = _transaction(path, remove, create=False)
            except sqlite3.DatabaseError as exc:
                if entry_id is not None or not _corrupt(exc):
                    raise
                logger.warning("Owner cleared a corrupt source filter rewrite log")
        if entry_id is None:
            _discard(path)
            _discard(_quarantine(path))
        return deleted


def by_call(session_id: str, call_ref: str | None, tool: str | None, at: str | None) -> dict:
    miss = {"entry": None, "match": None}

    def lookup(db: sqlite3.Connection) -> dict:
        sql = f"SELECT {_METADATA} FROM rewrites WHERE created_at >= ? AND session_id = ?"
        args = (_cutoff(), session_id)
        if call_ref:
            row = db.execute(sql + " AND call_ref = ? ORDER BY created_at DESC, id DESC LIMIT 1",
                             (*args, call_ref)).fetchone()
            if row:
                return {"entry": _entry(row), "match": "exact"}
        if tool and at:
            # Without an identity, offer only a single unambiguous nearby candidate.
            rows = db.execute(sql + " AND call_ref IS NULL AND tool = ? "
                              "AND abs((julianday(?) - julianday(created_at)) * 86400 - elapsed_ms / 1000.0) <= 30 LIMIT 2",
                              (*args, tool, at)).fetchall()
            if len(rows) == 1:
                return {"entry": _entry(rows[0]), "match": "approximate"}
        return miss

    return _read(lookup, missing=miss)
