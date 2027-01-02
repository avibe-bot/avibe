"""Bounded, fail-closed retention for stale files under ``<state>/watch-cursors``.

Background watch scripts (``skills/background-watch-hook/scripts/wait_pr.py`` and
``_github_wait_common.py``) store durable cursor JSON files plus companion
``.lock`` and ``.http-cache.json(.gz)`` files in ``<state>/watch-cursors``. When
a Watch is deleted (``run_definitions.deleted_at IS NOT NULL``), those cursor and
sidecar files are otherwise left behind indefinitely.

Design invariants (fail-closed):
- **Positive ownership only**: Only cursor basenames explicitly referenced as a
  ``watch-cursors`` state file by a deleted ``run_definitions`` row
  (``deleted_at IS NOT NULL`` and older than ``max_age_seconds``) are eligible.
  Unrelated files, manual backups, subdirectories, and ambiguous artifacts are
  never touched.
- **Complete live reference protection**: Every non-deleted ``run_definitions``
  row (enabled, paused, or retired-but-resumable Watches and Tasks) is parsed
  linearly (no backtracking regex, case-insensitive). If any non-deleted row
  contains an unresolvable dynamic ``watch-cursors`` reference (shell variable
  or glob in the filename, or malformed shell quoting), the entire pass aborts
  fail-closed with zero deletions.
- **Pinned directory descriptor**: On POSIX, the ``watch-cursors`` root is opened
  once with ``O_RDONLY | O_DIRECTORY | O_NOFOLLOW`` and every ``stat``, ``open``,
  and ``unlink`` runs strictly via ``dir_fd`` with ``follow_symlinks=False`` /
  ``O_NOFOLLOW``. Platforms without ``dir_fd`` + ``fcntl.flock`` fail closed.
- **Serialized with writers & registrations**: Cleanup acquires non-blocking
  ``flock(LOCK_EX | LOCK_NB)`` on ``<base>.lock`` (verifying exact inode match),
  rechecks concurrent ``run_definitions`` registrations under the lock, re-verifies
  all companion files' type and ``mtime <= cutoff`` under the lock, unlinks
  non-lock companions first, and unlinks ``<base>.lock`` last while holding the
  lock. Waiter scripts verify the locked inode after ``flock`` and retry if detached.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import json
import os
import shlex
import stat
import time
from typing import Any, Optional

from sqlalchemy import text

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl.flock
    fcntl = None  # type: ignore[assignment]

WATCH_CURSOR_RETENTION_S = 24 * 3600
DEFAULT_WATCH_CURSOR_PRUNE_BATCH = 512
DEFAULT_WATCH_CURSOR_PRUNE_TIME_S = 5.0

_STATE_FILE_FLAGS = frozenset({"--state-file", "--cursor-file"})
_SHELL_EXECUTABLES = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_DYNAMIC_FILENAME_CHARS = ("$", "*", "?", "`", "{", "}")
_PROSE_DELIMS = str.maketrans({ch: " " for ch in "()[]{}<>|;,`\"'"})
_COMPANION_SUFFIXES = (".http-cache.json.gz", ".http-cache.json", ".lock")

_LIVE_DEFINITIONS_SQL = text(
    """
    SELECT command_json, shell_command, prompt, message, metadata_json
    FROM run_definitions
    WHERE deleted_at IS NULL
      AND (
        instr(lower(coalesce(command_json, '')), 'watch-cursors') > 0
        OR instr(lower(coalesce(command_json, '')), '.json') > 0
        OR instr(lower(coalesce(command_json, '')), '--state-file') > 0
        OR instr(lower(coalesce(command_json, '')), '--cursor-file') > 0
        OR instr(lower(coalesce(shell_command, '')), 'watch-cursors') > 0
        OR instr(lower(coalesce(shell_command, '')), '.json') > 0
        OR instr(lower(coalesce(shell_command, '')), '--state-file') > 0
        OR instr(lower(coalesce(shell_command, '')), '--cursor-file') > 0
        OR instr(lower(coalesce(prompt, '')), 'watch-cursors') > 0
        OR instr(lower(coalesce(prompt, '')), '.json') > 0
        OR instr(lower(coalesce(message, '')), 'watch-cursors') > 0
        OR instr(lower(coalesce(message, '')), '.json') > 0
        OR instr(lower(coalesce(metadata_json, '')), 'watch-cursors') > 0
        OR instr(lower(coalesce(metadata_json, '')), '.json') > 0
      )
    """
)

_WATERMARK_SQL = text("SELECT MAX(updated_at), MAX(rowid) FROM run_definitions")

_LIVE_DELTA_SQL = text(
    """
    SELECT updated_at, rowid, command_json, shell_command, prompt, message, metadata_json
    FROM run_definitions
    WHERE deleted_at IS NULL
      AND (updated_at >= :since_updated_at OR rowid > :since_rowid)
    """
)

_DELETED_DEFINITIONS_SQL = text(
    """
    SELECT deleted_at, command_json, shell_command
    FROM run_definitions
    WHERE deleted_at IS NOT NULL
      AND (
        instr(lower(coalesce(command_json, '')), 'watch-cursors') > 0
        OR instr(lower(coalesce(shell_command, '')), 'watch-cursors') > 0
      )
    ORDER BY deleted_at ASC, id ASC
    """
)


@dataclass(frozen=True)
class WatchCursorRetentionPlan:
    referenced_folded: frozenset[str]
    deleted_candidates: tuple[str, ...]
    unresolved_live: bool = False
    snapshot_max_updated_at: Optional[str] = None
    snapshot_max_rowid: int = 0


@dataclass(frozen=True)
class WatchCursorPruneStats:
    scanned: int = 0
    deleted: int = 0
    bytes_reclaimed: int = 0
    skipped_referenced: int = 0
    skipped_recent: int = 0
    skipped_locked: int = 0
    skipped_invalid: int = 0
    has_more: bool = False


def _supports_pinned_locking() -> bool:
    return (
        fcntl is not None
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.unlink in os.supports_dir_fd
    )


def _canonical_cursor_filename(raw_name: str) -> Optional[str]:
    """Validate and normalize a single-component ``<base>.json`` cursor filename, or None."""
    name = raw_name.strip().strip("\"'")
    if not name or "/" in name or "\\" in name or name in (".", "..") or name.startswith("."):
        return None
    lower = name.casefold()
    # Strip at most one known companion suffix (.lock / .http-cache.json(.gz)), never chained arbitrary locks.
    for suffix in _COMPANION_SUFFIXES:
        if lower.endswith(suffix):
            name = name[: -len(suffix)]
            lower = name.casefold()
            break
    if not lower.endswith(".json") or len(name) <= len(".json") or name.startswith("."):
        return None
    # Reject chained companion suffixes like ``x.json.lock.lock`` or ``x.json.http-cache.json.lock``.
    for suffix in _COMPANION_SUFFIXES:
        if lower.endswith(suffix):
            return None
    return name


def _extract_watch_cursor_leaf(raw_value: str, *, allow_bare_dir: bool = False) -> tuple[Optional[str], bool]:
    """Extract a cursor filename from a path/flag value. Returns ``(filename, unresolved)``."""
    cleaned = raw_value.strip().strip("\"'")
    if not cleaned:
        return None, False
    normalized = cleaned.replace("\\", "/")
    lower = normalized.casefold()
    marker = "watch-cursors/"
    idx = lower.rfind(marker)
    if idx != -1:
        remainder = normalized[idx + len(marker) :]
        if not remainder:
            # Bare directory reference like "~/.avibe/state/watch-cursors/".
            return None, (not allow_bare_dir)
        if "/" in remainder:
            # Nested path under watch-cursors/: only unresolved if dynamic.
            return None, any(ch in remainder for ch in _DYNAMIC_FILENAME_CHARS)
        if any(ch in remainder for ch in _DYNAMIC_FILENAME_CHARS):
            return None, True
        # Static non-JSON scripts (e.g. .sh/.py) inside watch-cursors/ are never pruned anyway.
        return _canonical_cursor_filename(remainder), False

    # Bare filename or path without literal "watch-cursors/" (e.g. --state-file=my pr 42.json or C:\dir\PR.JSON).
    leaf = normalized.rsplit("/", 1)[-1]
    if any(ch in leaf for ch in _DYNAMIC_FILENAME_CHARS):
        return None, True
    return _canonical_cursor_filename(leaf), False


def _shell_tokens_linear(command_text: str) -> tuple[list[str], bool]:
    """Split a shell command string linearly; flag unresolved if quoting fails near watch-cursors."""
    if len(command_text) > 16_384:
        # Guard against pure-Python shlex taking seconds on adversarial huge strings.
        lower = command_text.casefold()
        unresolved = "watch-cursors" in lower or "--state-file" in lower or "--cursor-file" in lower
        return command_text.translate(_PROSE_DELIMS).split(), unresolved
    try:
        lexer = shlex.shlex(command_text, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        return list(lexer), False
    except ValueError:
        lower = command_text.casefold()
        unresolved = "watch-cursors" in lower or "--state-file" in lower or "--cursor-file" in lower
        return command_text.split(), unresolved


def _is_multi_flag_bundle(arg: str) -> bool:
    """Detect legacy argv elements where multiple CLI flags were jammed into one string."""
    if not arg.startswith("-") or " " not in arg:
        return False
    lower = arg.casefold()
    if any(lower.startswith(f"{flag}=") for flag in _STATE_FILE_FLAGS):
        return False
    return " --" in arg or " -" in arg


def _argv_tokens(command_json: Optional[str], shell_command: Optional[str]) -> tuple[list[str], bool]:
    tokens: list[str] = []
    unresolved = False
    if isinstance(command_json, str) and command_json:
        try:
            parsed = json.loads(command_json)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, list):
            str_argv = [arg for arg in parsed if isinstance(arg, str)]
            exe = str_argv[0].replace("\\", "/").rsplit("/", 1)[-1].casefold() if str_argv else ""
            shell_script_indices: set[int] = set()
            if exe in _SHELL_EXECUTABLES:
                for idx, arg in enumerate(str_argv[1:-1], start=1):
                    if arg.startswith("-") and "c" in arg[1:] and idx + 1 < len(str_argv):
                        shell_script_indices.add(idx + 1)
            for idx, arg in enumerate(str_argv):
                if idx in shell_script_indices or _is_multi_flag_bundle(arg):
                    sub_tokens, sub_unres = _shell_tokens_linear(arg)
                    tokens.extend(sub_tokens)
                    unresolved = unresolved or sub_unres
                else:
                    tokens.append(arg)
        else:
            sub_tokens, sub_unres = _shell_tokens_linear(command_json)
            tokens.extend(sub_tokens)
            unresolved = unresolved or sub_unres
    if isinstance(shell_command, str) and shell_command:
        sub_tokens, sub_unres = _shell_tokens_linear(shell_command)
        tokens.extend(sub_tokens)
        unresolved = unresolved or sub_unres
    return tokens, unresolved


def _extract_command_cursors(
    command_json: Optional[str],
    shell_command: Optional[str],
    *,
    require_watch_cursors_dir: bool,
) -> tuple[list[str], bool]:
    tokens, unresolved = _argv_tokens(command_json, shell_command)
    found: list[str] = []
    skip_next = False
    for idx, tok in enumerate(tokens):
        if skip_next:
            skip_next = False
            continue
        tok_lower = tok.casefold()
        value: Optional[str] = None
        explicit_flag = False
        if tok_lower in _STATE_FILE_FLAGS:
            if idx + 1 < len(tokens):
                value = tokens[idx + 1]
                skip_next = True
                explicit_flag = True
            else:
                unresolved = True
                continue
        elif "=" in tok:
            flag_part, rhs = tok.split("=", 1)
            if flag_part.casefold() in _STATE_FILE_FLAGS:
                value = rhs
                explicit_flag = True
            elif "watch-cursors/" in rhs.casefold() or "watch-cursors\\" in rhs.casefold():
                value = rhs
        elif "watch-cursors/" in tok_lower or "watch-cursors\\" in tok_lower:
            value = tok
        elif "watch-cursors" in tok_lower and any(ch in tok for ch in _DYNAMIC_FILENAME_CHARS):
            unresolved = True
            continue

        if value is None:
            continue
        val_norm = value.replace("\\", "/").casefold()
        in_cursors_dir = "watch-cursors/" in val_norm
        if require_watch_cursors_dir and not in_cursors_dir:
            continue
        name, val_unres = _extract_watch_cursor_leaf(value, allow_bare_dir=False)
        if val_unres and (in_cursors_dir or explicit_flag):
            unresolved = True
            continue
        if name is not None:
            found.append(name)
    return found, unresolved


def _extract_json_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            _extract_json_strings(v, out)
    elif isinstance(value, list):
        for v in value:
            _extract_json_strings(v, out)


def _extract_prose_cursors(text_value: str) -> tuple[list[str], bool]:
    """Linearly scan prose/metadata text for cursor filename references using C-level splits."""
    lower = text_value.casefold()
    if ".json" not in lower and "watch-cursors" not in lower:
        return [], False
    found: list[str] = []
    unresolved = False

    # 1. Extract double-quoted segments linearly so spaced filenames stay intact,
    #    without pure-Python character-by-character shlex overhead.
    tokens: list[str] = []
    quote_parts = text_value.split('"')
    unquoted_chunks: list[str] = []
    for idx, part in enumerate(quote_parts):
        if idx % 2 == 1 and idx + 1 < len(quote_parts):
            seg = part.strip()
            if seg and (".json" in seg.casefold() or "watch-cursors" in seg.casefold()):
                tokens.append(seg)
            else:
                unquoted_chunks.append(part)
        else:
            unquoted_chunks.append(part)

    # 2. Linearly split remaining text on whitespace & punctuation delimiters.
    remainder = " ".join(unquoted_chunks)
    if ".json" in remainder.casefold() or "watch-cursors" in remainder.casefold():
        tokens.extend(remainder.translate(_PROSE_DELIMS).split())

    for tok in tokens:
        tlow = tok.casefold()
        if "watch-cursors/" in tlow or "watch-cursors\\" in tlow:
            cleaned = tok.strip("()[]{}<>|;,`\"':=.")
            name, unres = _extract_watch_cursor_leaf(cleaned, allow_bare_dir=True)
            if unres:
                unresolved = True
            elif name is not None:
                found.append(name)
        elif ".json" in tlow:
            cleaned = tok.strip("()[]{}<>|;,`\"':=.")
            leaf = cleaned.replace("\\", "/").rsplit("/", 1)[-1]
            name = _canonical_cursor_filename(leaf)
            if name is not None:
                found.append(name)
    return found, unresolved


def extract_live_references(rows: Iterable[Sequence[Optional[str]]]) -> tuple[frozenset[str], bool]:
    """Extract casefolded cursor names referenced by non-deleted definitions and whether any are unresolved."""
    referenced: set[str] = set()
    unresolved_any = False
    for row in rows:
        if not row:
            continue
        cmd_json = row[0] if len(row) > 0 else None
        shell_cmd = row[1] if len(row) > 1 else None
        cmd_names, cmd_unres = _extract_command_cursors(cmd_json, shell_cmd, require_watch_cursors_dir=False)
        for name in cmd_names:
            referenced.add(name.casefold())
        unresolved_any = unresolved_any or cmd_unres

        # Prompt & message prose.
        for field in row[2:4]:
            if isinstance(field, str) and field:
                names, unres = _extract_prose_cursors(field)
                for name in names:
                    referenced.add(name.casefold())
                unresolved_any = unresolved_any or unres

        # Structured metadata_json strings.
        meta_raw = row[4] if len(row) > 4 else None
        if isinstance(meta_raw, str) and meta_raw:
            try:
                parsed = json.loads(meta_raw)
            except (ValueError, TypeError):
                names, unres = _extract_prose_cursors(meta_raw)
                for name in names:
                    referenced.add(name.casefold())
                unresolved_any = unresolved_any or unres
            else:
                strings: list[str] = []
                _extract_json_strings(parsed, strings)
                for s in strings:
                    names, unres = _extract_prose_cursors(s)
                    for name in names:
                        referenced.add(name.casefold())
                    unresolved_any = unresolved_any or unres
    return frozenset(referenced), unresolved_any


def _parse_iso_timestamp(raw: Any) -> Optional[float]:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def collect_watch_cursor_retention_plan(
    conn: Any,
    *,
    max_age_seconds: float = WATCH_CURSOR_RETENTION_S,
    now: Optional[float] = None,
) -> WatchCursorRetentionPlan:
    """Build a positive-ownership retention plan from ``run_definitions``."""
    now_ts = time.time() if now is None else now
    cutoff = now_ts - max_age_seconds

    wm_row = conn.execute(_WATERMARK_SQL).fetchone()
    snapshot_max_updated_at = wm_row[0] if wm_row and isinstance(wm_row[0], str) else None
    snapshot_max_rowid = int(wm_row[1]) if wm_row and wm_row[1] is not None else 0

    live_rows = conn.execute(_LIVE_DEFINITIONS_SQL).fetchall()
    referenced_folded, unresolved_live = extract_live_references(live_rows)
    if unresolved_live:
        return WatchCursorRetentionPlan(
            referenced_folded=referenced_folded,
            deleted_candidates=(),
            unresolved_live=True,
            snapshot_max_updated_at=snapshot_max_updated_at,
            snapshot_max_rowid=snapshot_max_rowid,
        )

    deleted_rows = conn.execute(_DELETED_DEFINITIONS_SQL).fetchall()
    seen_folded: set[str] = set()
    candidates: list[str] = []
    for deleted_at, cmd_json, shell_cmd in deleted_rows:
        del_ts = _parse_iso_timestamp(deleted_at)
        if del_ts is None or del_ts > cutoff:
            continue
        names, _unres = _extract_command_cursors(cmd_json, shell_cmd, require_watch_cursors_dir=True)
        for name in names:
            folded = name.casefold()
            if folded in referenced_folded or folded in seen_folded:
                continue
            seen_folded.add(folded)
            candidates.append(name)

    return WatchCursorRetentionPlan(
        referenced_folded=referenced_folded,
        deleted_candidates=tuple(candidates),
        unresolved_live=False,
        snapshot_max_updated_at=snapshot_max_updated_at,
        snapshot_max_rowid=snapshot_max_rowid,
    )


def collect_live_watch_cursor_delta(
    conn: Any,
    *,
    since_updated_at: Optional[str],
    since_rowid: int,
) -> tuple[frozenset[str], bool, Optional[str], int]:
    """Read live ``run_definitions`` inserted or updated since the snapshot watermark."""
    if since_updated_at is None:
        live_rows = conn.execute(_LIVE_DEFINITIONS_SQL).fetchall()
        wm_row = conn.execute(_WATERMARK_SQL).fetchone()
        refs, unres = extract_live_references(live_rows)
        new_u = wm_row[0] if wm_row and isinstance(wm_row[0], str) else None
        new_r = int(wm_row[1]) if wm_row and wm_row[1] is not None else since_rowid
        return refs, unres, new_u, new_r

    delta_rows = conn.execute(
        _LIVE_DELTA_SQL,
        {"since_updated_at": since_updated_at, "since_rowid": since_rowid},
    ).fetchall()
    if not delta_rows:
        return frozenset(), False, since_updated_at, since_rowid

    new_updated_at = since_updated_at
    new_rowid = since_rowid
    payload_rows: list[Sequence[Optional[str]]] = []
    for row in delta_rows:
        row_u, row_id = row[0], row[1]
        if isinstance(row_u, str) and (new_updated_at is None or row_u > new_updated_at):
            new_updated_at = row_u
        if row_id is not None and int(row_id) > new_rowid:
            new_rowid = int(row_id)
        payload_rows.append(row[2:7])
    refs, unres = extract_live_references(payload_rows)
    return refs, unres, new_updated_at, new_rowid


def _stat_in_dir(dir_fd: int, name: str) -> Optional[os.stat_result]:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _acquire_pinned_lock(dir_fd: int, lock_name: str) -> Optional[tuple[int, bool]]:
    """Acquire non-blocking exclusive ``flock`` on ``lock_name`` inside ``dir_fd``.

    Returns ``(fd, created_lock)`` or ``None`` if locked, symlinked, racing, or
    unreadable. Never unlinks a lock file unless this caller holds ``LOCK_EX`` on
    its verified inode.
    """
    created_lock = False
    fd: Optional[int] = None
    try:
        try:
            fd = os.open(lock_name, os.O_RDWR | os.O_NOFOLLOW, dir_fd=dir_fd)
        except FileNotFoundError:
            fd = os.open(
                lock_name,
                os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=dir_fd,
            )
            created_lock = True

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fd_info = os.fstat(fd)
        path_info = os.stat(lock_name, dir_fd=dir_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(fd_info.st_mode)
            or not stat.S_ISREG(path_info.st_mode)
            or fd_info.st_dev != path_info.st_dev
            or fd_info.st_ino != path_info.st_ino
        ):
            _release_lock_fd(fd, dir_fd=dir_fd, unlink_name=None)
            return None
        return fd, created_lock
    except OSError:
        if fd is not None:
            _release_lock_fd(fd, dir_fd=dir_fd, unlink_name=None)
        return None


def _release_lock_fd(fd: int, *, dir_fd: int, unlink_name: Optional[str] = None) -> None:
    if unlink_name is not None:
        try:
            os.unlink(unlink_name, dir_fd=dir_fd)
        except OSError:
            pass
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def prune_watch_cursors(
    cursors_dir: str | os.PathLike[str],
    *,
    plan: WatchCursorRetentionPlan,
    recheck_unreferenced: Optional[Callable[[str], bool]] = None,
    max_age_seconds: float = WATCH_CURSOR_RETENTION_S,
    max_entries_per_pass: int = DEFAULT_WATCH_CURSOR_PRUNE_BATCH,
    max_time_s: float = DEFAULT_WATCH_CURSOR_PRUNE_TIME_S,
    now: Optional[float] = None,
) -> WatchCursorPruneStats:
    """Prune positively-owned deleted cursor families inside pinned ``cursors_dir``.

    Fails closed when ``plan.unresolved_live`` is True, when ``dir_fd``/``flock``
    primitives are unavailable, when ``cursors_dir`` is a symlink, or when any
    companion file is locked, recent, non-regular, or newly referenced.
    """
    if (
        plan is None
        or plan.unresolved_live
        or not plan.deleted_candidates
        or max_entries_per_pass <= 0
        or max_time_s <= 0
        or max_age_seconds < 0
        or not _supports_pinned_locking()
    ):
        return WatchCursorPruneStats()

    raw_root = os.fspath(cursors_dir)
    try:
        dir_fd = os.open(raw_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return WatchCursorPruneStats()

    try:
        root_info = os.fstat(dir_fd)
        if not stat.S_ISDIR(root_info.st_mode):
            return WatchCursorPruneStats()

        now_ts = time.time() if now is None else now
        cutoff = now_ts - max_age_seconds
        deadline = time.monotonic() + max_time_s

        scanned = 0
        deleted = 0
        bytes_reclaimed = 0
        skipped_referenced = 0
        skipped_recent = 0
        skipped_locked = 0
        skipped_invalid = 0
        has_more = False

        candidates = plan.deleted_candidates
        for index, base in enumerate(candidates):
            if deleted >= max_entries_per_pass or (index > 0 and time.monotonic() >= deadline):
                has_more = True
                break

            canonical = _canonical_cursor_filename(base)
            if canonical is None or canonical != base:
                skipped_invalid += 1
                continue

            if base.casefold() in plan.referenced_folded:
                skipped_referenced += 1
                continue

            lock_name = f"{base}.lock"
            non_lock_names = (base, f"{base}.http-cache.json.gz", f"{base}.http-cache.json")
            all_names = (*non_lock_names, lock_name)

            # Fast existence probe via pinned dir_fd so already-cleaned deleted rows cost zero writes.
            any_present = False
            probe_invalid = False
            for fname in all_names:
                try:
                    info = _stat_in_dir(dir_fd, fname)
                except OSError:
                    probe_invalid = True
                    break
                if info is not None:
                    any_present = True
            if probe_invalid:
                skipped_invalid += 1
                continue
            if not any_present:
                continue

            scanned += 1
            acquired = _acquire_pinned_lock(dir_fd, lock_name)
            if acquired is None:
                skipped_locked += 1
                continue

            lock_fd, created_lock = acquired
            unlink_lock_on_exit: Optional[str] = lock_name if created_lock else None
            try:
                # Re-verify under the family lock that no concurrent registration now owns this cursor.
                if recheck_unreferenced is not None:
                    try:
                        still_unreferenced = bool(recheck_unreferenced(base))
                    except Exception:
                        still_unreferenced = False
                    if not still_unreferenced:
                        skipped_referenced += 1
                        continue

                # Re-verify every existing companion file's type and age under the lock.
                to_unlink_non_lock: list[tuple[str, int]] = []
                lock_size = 0
                family_invalid = False
                family_recent = False

                for fname in non_lock_names:
                    try:
                        info = _stat_in_dir(dir_fd, fname)
                    except OSError:
                        family_invalid = True
                        break
                    if info is None:
                        continue
                    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                        family_invalid = True
                        break
                    if info.st_mtime > cutoff:
                        family_recent = True
                        break
                    to_unlink_non_lock.append((fname, int(info.st_size)))

                if not family_invalid and not family_recent and not created_lock:
                    try:
                        linfo = _stat_in_dir(dir_fd, lock_name)
                    except OSError:
                        family_invalid = True
                    else:
                        if linfo is None or stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode):
                            family_invalid = True
                        elif linfo.st_mtime > cutoff:
                            family_recent = True
                        else:
                            lock_size = int(linfo.st_size)

                if family_invalid:
                    skipped_invalid += 1
                    continue
                if family_recent:
                    skipped_recent += 1
                    continue

                # Delete non-lock companions first, then unlink lock last while still holding LOCK_EX.
                for fname, fsize in to_unlink_non_lock:
                    try:
                        os.unlink(fname, dir_fd=dir_fd)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        if exc.errno in (errno.EACCES, errno.EPERM, errno.EBUSY):
                            skipped_locked += 1
                        else:
                            skipped_invalid += 1
                        continue
                    deleted += 1
                    bytes_reclaimed += fsize

                # Unlink the lock file itself while still holding flock; waiter scripts retry detached locks.
                try:
                    os.unlink(lock_name, dir_fd=dir_fd)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    if exc.errno in (errno.EACCES, errno.EPERM, errno.EBUSY):
                        skipped_locked += 1
                    else:
                        skipped_invalid += 1
                else:
                    if not created_lock:
                        deleted += 1
                        bytes_reclaimed += lock_size
                unlink_lock_on_exit = None
            finally:
                _release_lock_fd(lock_fd, dir_fd=dir_fd, unlink_name=unlink_lock_on_exit)

            if index + 1 < len(candidates) and (deleted >= max_entries_per_pass or time.monotonic() >= deadline):
                has_more = True
                break

        return WatchCursorPruneStats(
            scanned=scanned,
            deleted=deleted,
            bytes_reclaimed=bytes_reclaimed,
            skipped_referenced=skipped_referenced,
            skipped_recent=skipped_recent,
            skipped_locked=skipped_locked,
            skipped_invalid=skipped_invalid,
            has_more=has_more,
        )
    finally:
        os.close(dir_fd)
