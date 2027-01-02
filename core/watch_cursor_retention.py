"""Bounded, fail-closed retention for stale files under ``<state>/watch-cursors``.

Background watch scripts (``skills/background-watch-hook/scripts/wait_pr.py`` and
``_github_wait_common.py``) store durable cursor JSON files plus companion
``.lock`` and ``.http-cache.json(.gz)`` files in ``<state>/watch-cursors``. When
a Watch is deleted (``run_definitions.deleted_at IS NOT NULL``), those cursor and
sidecar files are otherwise left behind indefinitely.

Design invariants (fail-closed):
- **Broad live protection, narrow deletion ownership**:
  - *Protection* scans every non-deleted ``run_definitions`` row (enabled, paused,
    or retired-but-resumable Watches and Tasks) linearly across ``command_json``,
    ``shell_command``, ``cwd``, ``prompt``, ``message``, and ``metadata_json``,
    expanding shell wrappers (``bash -lc``, ``env sh -c``, etc.), normalizing
    equivalent path components before case-folding, preserving literal ``.json``
    basenames even beyond recognized flags, and failing closed (zero deletions)
    on any unresolvable dynamic/glob/malformed live reference.
  - *Deletion* requires positive proof: a deleted ``run_definitions`` row
    invoking the managed ``wait_pr.py`` script with an explicit ``--state-file`` /
    ``--cursor-file`` whose resolved parent matches ``cursors_dir``, NO newer
    deleted row for that cursor within ``max_age_seconds`` (honoring the newest
    deletion when names are reused), AND on-disk JSON ``owner`` verification under
    the family lock matching an eligible deleted ``run_definitions.id``.
- **Pinned directory descriptor**: On POSIX, ``cursors_dir`` is opened once with
  ``O_RDONLY | O_DIRECTORY | O_NOFOLLOW`` and every ``stat``, ``open``, and
  ``unlink`` runs strictly via ``dir_fd`` with ``follow_symlinks=False`` /
  ``O_NOFOLLOW``. Platforms without ``dir_fd`` + ``fcntl.flock`` fail closed.
- **Serialized with writers & registrations**:
  - Cooperative registrations in ``storage/background_definitions.py`` hold a
    shared ``flock(LOCK_SH)`` on ``<cursors_dir>/.retention.lock`` across their
    SQLite commit and mark a 1-byte dirty flag.
  - Cleanup acquires non-blocking ``LOCK_EX | LOCK_NB`` on ``<base>.lock`` and
    ``.retention.lock``, verifies neither the dirty flag nor the commit-ordered
    change fence (``PRAGMA data_version`` + ``definition_revisions``) moved
    (releasing locks to run a full live-reference rescan if dirty), verifies
    on-disk ownership and ``mtime <= cutoff`` under lock, unlinks non-lock
    companions first, and unlinks ``<base>.lock`` last while holding the lock.
- **Resumable bounded progress**: A continuation cursor advances past already-
  cleaned prefixes so subsequent passes always reach later stale families.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import gzip
import json
import os
from pathlib import Path
import posixpath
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
RETENTION_REGISTRATION_LOCK = ".retention.lock"

_MAX_CURSOR_JSON_BYTES = 2 * 1024 * 1024
_MAX_CACHE_FILE_BYTES = 16 * 1024 * 1024
_MAX_SHELL_WRAPPER_DEPTH = 3

_STATE_FILE_FLAGS = frozenset({"--state-file", "--cursor-file"})
_MANAGED_WAITER_SCRIPTS = frozenset({"wait_pr.py"})
_SHELL_EXECUTABLES = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_DYNAMIC_FILENAME_CHARS = ("$", "*", "?", "`", "{", "}", "[", "]")
_PROSE_DELIMS = str.maketrans({ch: " " for ch in "()[]{}<>|;,`\"'"})
_COMPANION_SUFFIXES = (".http-cache.json.gz", ".http-cache.json", ".lock")

_LIVE_DEFINITIONS_SQL = text(
    """
    SELECT command_json, shell_command, prompt, message, metadata_json, cwd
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
        OR instr(lower(coalesce(cwd, '')), 'watch-cursors') > 0
        OR instr(lower(coalesce(prompt, '')), 'watch-cursors') > 0
        OR instr(lower(coalesce(prompt, '')), '.json') > 0
        OR instr(lower(coalesce(message, '')), 'watch-cursors') > 0
        OR instr(lower(coalesce(message, '')), '.json') > 0
        OR instr(lower(coalesce(metadata_json, '')), 'watch-cursors') > 0
        OR instr(lower(coalesce(metadata_json, '')), '.json') > 0
      )
    """
)

_DELETED_DEFINITIONS_SQL = text(
    """
    SELECT id, deleted_at, command_json, shell_command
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
class WatchCursorCandidate:
    base: str
    owner_ids: frozenset[str]


@dataclass(frozen=True)
class WatchCursorRetentionPlan:
    referenced_folded: frozenset[str]
    deleted_candidates: tuple[WatchCursorCandidate, ...]
    unresolved_live: bool = False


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
    next_cursor: Optional[str] = None


def _supports_pinned_locking() -> bool:
    return (
        fcntl is not None
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.unlink in os.supports_dir_fd
    )


@contextmanager
def watch_cursor_registration_lock(cursors_dir: str | os.PathLike[str] | None) -> Iterator[None]:
    """Serialize ``run_definitions`` writes with watch-cursor retention without blocking peers.

    Takes a shared ``flock(LOCK_SH)`` on ``<cursors_dir>/.retention.lock`` ONLY if
    ``cursors_dir`` already exists as a non-symlink directory, and ensures the
    1-byte dirty marker is non-empty while holding ``LOCK_SH`` across the SQLite
    commit. Multiple concurrent registrations proceed in parallel; cleanup uses
    ``LOCK_EX | LOCK_NB`` so no deadlock is possible.
    """
    if cursors_dir is None or not _supports_pinned_locking():
        yield
        return
    raw_root = os.fspath(cursors_dir)
    dir_fd: Optional[int] = None
    lock_fd: Optional[int] = None
    try:
        try:
            dir_fd = os.open(raw_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            yield
            return
        try:
            lock_fd = os.open(
                RETENTION_REGISTRATION_LOCK,
                os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                0o600,
                dir_fd=dir_fd,
            )
            fcntl.flock(lock_fd, fcntl.LOCK_SH)
            if os.fstat(lock_fd).st_size == 0:
                os.write(lock_fd, b"1")
        except OSError:
            if lock_fd is not None:
                try:
                    os.close(lock_fd)
                except OSError:
                    pass
                lock_fd = None
        yield
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(lock_fd)
            except OSError:
                pass
        if dir_fd is not None:
            try:
                os.close(dir_fd)
            except OSError:
                pass


def _canonical_cursor_filename(raw_name: str) -> Optional[str]:
    """Validate and normalize a single-component ``<base>.json`` cursor filename, or None."""
    name = raw_name.strip().strip("\"'")
    if not name or "/" in name or "\\" in name or name in (".", "..") or name.startswith("."):
        return None
    lower = name.casefold()
    for suffix in _COMPANION_SUFFIXES:
        if lower.endswith(suffix):
            name = name[: -len(suffix)]
            lower = name.casefold()
            break
    if not lower.endswith(".json") or len(name) <= len(".json") or name.startswith("."):
        return None
    for suffix in _COMPANION_SUFFIXES:
        if lower.endswith(suffix):
            return None
    return name


def _normalize_path_parts(raw_value: str) -> list[str]:
    """Normalize slash separators and ``.``/``..``/``//`` without altering original case."""
    cleaned = raw_value.strip().strip("\"'").replace("\\", "/")
    if not cleaned:
        return []
    # Collapse duplicate slashes, '.', and safe '..' segments in original case.
    norm = posixpath.normpath(cleaned)
    return [part for part in norm.split("/") if part and part != "."]


def _has_dynamic_chars(segment: str) -> bool:
    return any(ch in segment for ch in _DYNAMIC_FILENAME_CHARS)


def _extract_watch_cursor_leaf(raw_value: str, *, allow_bare_dir: bool = False) -> tuple[Optional[str], bool]:
    """Extract a cursor filename by splitting original components before folding.

    Never slices the original string using an offset computed on a casefolded
    copy (which breaks when characters like ``ß`` expand to ``ss``).
    Returns ``(filename, unresolved)``.
    """
    cleaned = raw_value.strip().strip("\"'")
    if not cleaned:
        return None, False
    normalized = cleaned.replace("\\", "/")
    ends_with_slash = normalized.endswith("/")
    parts = _normalize_path_parts(normalized)
    if not parts:
        return None, False

    wc_indices = [i for i, part in enumerate(parts) if part.casefold() == "watch-cursors"]
    if wc_indices:
        wc_idx = wc_indices[-1]
        remainder_parts = parts[wc_idx + 1 :]
        if not remainder_parts:
            if ends_with_slash:
                return None, (not allow_bare_dir)
            return None, (not allow_bare_dir)
        if len(remainder_parts) > 1:
            return None, any(_has_dynamic_chars(p) for p in remainder_parts)
        leaf = remainder_parts[0]
        if _has_dynamic_chars(leaf):
            return None, True
        return _canonical_cursor_filename(leaf), False

    leaf = parts[-1]
    if _has_dynamic_chars(leaf):
        return None, True
    return _canonical_cursor_filename(leaf), False


def _resolve_managed_cursor_target(raw_value: str, *, resolved_cursors_dir: Path) -> Optional[str]:
    """Verify ``raw_value`` resolves directly inside ``resolved_cursors_dir`` and return its cursor filename."""
    cleaned = raw_value.strip().strip("\"'")
    if not cleaned:
        return None
    normalized = cleaned.replace("\\", "/")
    # Expand known home-prefix tokens only when they appear at the start of the path.
    home = os.environ.get("HOME") or str(Path.home())
    if normalized.startswith("~/"):
        normalized = home.rstrip("/") + normalized[1:]
    elif normalized.startswith("$HOME/"):
        normalized = home.rstrip("/") + normalized[len("$HOME") :]
    elif normalized.startswith("${HOME}/"):
        normalized = home.rstrip("/") + normalized[len("${HOME}") :]
    elif "$AVIBE_HOME/" in normalized or "${AVIBE_HOME}/" in normalized:
        avibe_home = os.environ.get("AVIBE_HOME")
        if avibe_home:
            normalized = normalized.replace("${AVIBE_HOME}", avibe_home).replace("$AVIBE_HOME", avibe_home)

    if _has_dynamic_chars(normalized):
        return None

    norm = posixpath.normpath(normalized)
    parent_str, leaf = posixpath.split(norm)
    if not parent_str or not leaf:
        return None
    # Verify parent directory has exact watch-cursors component AND resolves to resolved_cursors_dir.
    parent_parts = [p for p in parent_str.split("/") if p]
    if not parent_parts or parent_parts[-1].casefold() != "watch-cursors":
        return None
    try:
        resolved_parent = Path(parent_str).resolve()
    except OSError:
        return None
    if os.path.normcase(str(resolved_parent)) != os.path.normcase(str(resolved_cursors_dir)):
        return None
    return _canonical_cursor_filename(leaf)


def _shell_tokens_linear(command_text: str) -> tuple[list[str], bool]:
    """Split a shell command string linearly; flag unresolved if quoting fails near watch-cursors."""
    if len(command_text) > 16_384:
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


def _is_shell_c_flag(flag: str) -> bool:
    if not flag.startswith("-") or flag.startswith("--") or len(flag) < 2:
        return False
    return "c" in flag[1:]


def _expand_shell_wrappers(tokens: list[str], *, depth: int = 0) -> tuple[list[str], bool]:
    """Expand nested shell invocations (``bash -lc ...``, ``env sh -c ...``) linearly."""
    if depth >= _MAX_SHELL_WRAPPER_DEPTH or not tokens:
        return tokens, False

    expanded: list[str] = []
    unresolved = False
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if _is_multi_flag_bundle(tok):
            sub_tokens, sub_unres = _shell_tokens_linear(tok)
            sub_expanded, sub_unres2 = _expand_shell_wrappers(sub_tokens, depth=depth + 1)
            expanded.extend(sub_expanded)
            unresolved = unresolved or sub_unres or sub_unres2
            idx += 1
            continue

        expanded.append(tok)
        exe = tok.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        if exe in _SHELL_EXECUTABLES:
            # Scan shell options after the shell executable for `-c` / `-lc` / `-ec`.
            j = idx + 1
            found_script = False
            while j < n:
                opt = tokens[j]
                if opt == "--":
                    break
                if _is_shell_c_flag(opt) and j + 1 < n:
                    # Append intervening shell flags, then replace the script payload with its parsed tokens.
                    expanded.extend(tokens[idx + 1 : j + 1])
                    script_text = tokens[j + 1]
                    sub_tokens, sub_unres = _shell_tokens_linear(script_text)
                    sub_expanded, sub_unres2 = _expand_shell_wrappers(sub_tokens, depth=depth + 1)
                    expanded.extend(sub_expanded)
                    unresolved = unresolved or sub_unres or sub_unres2
                    idx = j + 2
                    found_script = True
                    break
                if opt in ("-o", "+o") and j + 1 < n:
                    j += 2
                    continue
                if opt.startswith("-") or opt.startswith("+"):
                    j += 1
                    continue
                break
            if found_script:
                continue
        idx += 1
    return expanded, unresolved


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
            sub_expanded, sub_unres = _expand_shell_wrappers(str_argv)
            tokens.extend(sub_expanded)
            unresolved = unresolved or sub_unres
        else:
            sub_tokens, sub_unres = _shell_tokens_linear(command_json)
            sub_expanded, sub_unres2 = _expand_shell_wrappers(sub_tokens)
            tokens.extend(sub_expanded)
            unresolved = unresolved or sub_unres or sub_unres2
    if isinstance(shell_command, str) and shell_command:
        sub_tokens, sub_unres = _shell_tokens_linear(shell_command)
        sub_expanded, sub_unres2 = _expand_shell_wrappers(sub_tokens)
        tokens.extend(sub_expanded)
        unresolved = unresolved or sub_unres or sub_unres2
    return tokens, unresolved


def _token_has_watch_cursors_component(raw_value: str) -> bool:
    parts = _normalize_path_parts(raw_value)
    return any(part.casefold() == "watch-cursors" for part in parts)


def _extract_live_command_cursors(
    command_json: Optional[str],
    shell_command: Optional[str],
    *,
    cwd: Optional[str] = None,
) -> tuple[list[str], bool]:
    """Broad live-reference extractor: protects explicit flags, watch-cursors paths, and any literal .json basename."""
    tokens, unresolved = _argv_tokens(command_json, shell_command)
    cwd_in_cursors = bool(isinstance(cwd, str) and cwd and _token_has_watch_cursors_component(cwd))
    found: list[str] = []
    skip_next = False
    for idx, tok in enumerate(tokens):
        if skip_next:
            skip_next = False
            continue
        tok_lower = tok.casefold()

        # Catch unexpanded multi-word wrapper tokens (e.g. `python -c "...watch-cursors/..."`).
        if (" " in tok or "\n" in tok or "\t" in tok) and "watch-cursors" in tok_lower:
            prose_names, prose_unres = _extract_prose_cursors(tok)
            found.extend(prose_names)
            if prose_unres or _has_dynamic_chars(tok):
                unresolved = True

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
            elif _token_has_watch_cursors_component(rhs) or ".json" in rhs.casefold():
                value = rhs
        elif _token_has_watch_cursors_component(tok):
            value = tok
        elif "watch-cursors" in tok_lower and _has_dynamic_chars(tok):
            unresolved = True
            continue
        elif ".json" in tok_lower:
            value = tok

        if value is None:
            continue

        in_cursors_dir = _token_has_watch_cursors_component(value)
        name, val_unres = _extract_watch_cursor_leaf(value, allow_bare_dir=False)
        if val_unres and (in_cursors_dir or explicit_flag or cwd_in_cursors):
            unresolved = True
            continue
        if name is not None:
            found.append(name)
        elif explicit_flag and _has_dynamic_chars(value):
            unresolved = True
    return found, unresolved


def _extract_deleted_managed_cursors(
    command_json: Optional[str],
    shell_command: Optional[str],
    *,
    resolved_cursors_dir: Path,
) -> list[str]:
    """Narrow deletion extractor: ONLY managed ``wait_pr.py`` explicit state files targeting ``resolved_cursors_dir``."""
    tokens, unresolved = _argv_tokens(command_json, shell_command)
    if unresolved or not tokens:
        return []

    has_managed_waiter = any(
        tok.replace("\\", "/").rsplit("/", 1)[-1].casefold() in _MANAGED_WAITER_SCRIPTS
        for tok in tokens
    )
    if not has_managed_waiter:
        return []

    found: list[str] = []
    skip_next = False
    for idx, tok in enumerate(tokens):
        if skip_next:
            skip_next = False
            continue
        tok_lower = tok.casefold()
        value: Optional[str] = None
        if tok_lower in _STATE_FILE_FLAGS:
            if idx + 1 < len(tokens):
                value = tokens[idx + 1]
                skip_next = True
            else:
                return []
        elif "=" in tok:
            flag_part, rhs = tok.split("=", 1)
            if flag_part.casefold() in _STATE_FILE_FLAGS:
                value = rhs
        if value is None:
            continue
        name = _resolve_managed_cursor_target(value, resolved_cursors_dir=resolved_cursors_dir)
        if name is None:
            return []
        found.append(name)
    return found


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

    remainder = " ".join(unquoted_chunks)
    if ".json" in remainder.casefold() or "watch-cursors" in remainder.casefold():
        tokens.extend(remainder.translate(_PROSE_DELIMS).split())

    for tok in tokens:
        tlow = tok.casefold()
        cleaned = tok.strip("()[]{}<>|;,`\"':=.")
        if _token_has_watch_cursors_component(cleaned):
            name, unres = _extract_watch_cursor_leaf(cleaned, allow_bare_dir=True)
            if unres:
                unresolved = True
            elif name is not None:
                found.append(name)
        elif ".json" in tlow:
            parts = _normalize_path_parts(cleaned)
            if parts:
                name = _canonical_cursor_filename(parts[-1])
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
        cwd = row[5] if len(row) > 5 else None
        cmd_names, cmd_unres = _extract_live_command_cursors(cmd_json, shell_cmd, cwd=cwd)
        for name in cmd_names:
            referenced.add(name.casefold())
        unresolved_any = unresolved_any or cmd_unres

        for field in row[2:4]:
            if isinstance(field, str) and field:
                names, unres = _extract_prose_cursors(field)
                for name in names:
                    referenced.add(name.casefold())
                unresolved_any = unresolved_any or unres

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


def collect_live_watch_cursor_references(conn: Any) -> tuple[frozenset[str], bool]:
    """Query all non-deleted ``run_definitions`` and extract protected cursor references."""
    live_rows = conn.execute(_LIVE_DEFINITIONS_SQL).fetchall()
    return extract_live_references(live_rows)


def read_definition_change_fence(conn: Any) -> tuple[Any, ...]:
    """Read a commit-ordered change token for ``run_definitions``.

    Uses SQLite's ``PRAGMA data_version`` combined with the trigger-maintained
    ``definition_revisions`` table (when all 5 triggers are verified present).
    """
    from storage.background_definitions import read_definition_revision

    data_version = conn.exec_driver_sql("PRAGMA data_version").scalar()
    watch_rev = read_definition_revision(conn, "watch")
    sched_rev = read_definition_revision(conn, "scheduled")
    if watch_rev is not None and sched_rev is not None:
        return ("revisions", watch_rev, sched_rev)
    return ("data_version", data_version)


def collect_watch_cursor_retention_plan(
    conn: Any,
    *,
    cursors_dir: str | os.PathLike[str],
    max_age_seconds: float = WATCH_CURSOR_RETENTION_S,
    now: Optional[float] = None,
) -> WatchCursorRetentionPlan:
    """Build a positive-ownership retention plan from ``run_definitions``."""
    now_ts = time.time() if now is None else now
    cutoff = now_ts - max_age_seconds

    referenced_folded, unresolved_live = collect_live_watch_cursor_references(conn)
    if unresolved_live:
        return WatchCursorRetentionPlan(
            referenced_folded=referenced_folded,
            deleted_candidates=(),
            unresolved_live=True,
        )

    try:
        resolved_cursors_dir = Path(os.fspath(cursors_dir)).resolve()
    except OSError:
        return WatchCursorRetentionPlan(
            referenced_folded=referenced_folded,
            deleted_candidates=(),
            unresolved_live=False,
        )

    deleted_rows = conn.execute(_DELETED_DEFINITIONS_SQL).fetchall()
    # Group across ALL deleted rows so a newer deletion always vetoes an older row for the same name.
    vetoed_recent: set[str] = set()
    canonical_name_by_folded: dict[str, str] = {}
    owner_ids_by_folded: dict[str, set[str]] = {}
    order: list[str] = []

    for row_id, deleted_at, cmd_json, shell_cmd in deleted_rows:
        if not isinstance(row_id, str) or not row_id:
            continue
        names = _extract_deleted_managed_cursors(
            cmd_json,
            shell_cmd,
            resolved_cursors_dir=resolved_cursors_dir,
        )
        if not names:
            continue
        del_ts = _parse_iso_timestamp(deleted_at)
        for name in names:
            folded = name.casefold()
            if folded in referenced_folded:
                continue
            if del_ts is None or del_ts > cutoff:
                vetoed_recent.add(folded)
                continue
            if folded not in owner_ids_by_folded:
                canonical_name_by_folded[folded] = name
                owner_ids_by_folded[folded] = set()
                order.append(folded)
            owner_ids_by_folded[folded].add(row_id)

    candidates = tuple(
        WatchCursorCandidate(
            base=canonical_name_by_folded[folded],
            owner_ids=frozenset(owner_ids_by_folded[folded]),
        )
        for folded in order
        if folded not in vetoed_recent and owner_ids_by_folded[folded]
    )
    return WatchCursorRetentionPlan(
        referenced_folded=referenced_folded,
        deleted_candidates=candidates,
        unresolved_live=False,
    )


def _stat_in_dir(dir_fd: int, name: str) -> Optional[os.stat_result]:
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _read_bounded_json_in_dir(
    dir_fd: int,
    name: str,
    *,
    max_bytes: int,
    gzipped: bool = False,
) -> tuple[Optional[dict[str, Any]], Optional[os.stat_result]]:
    """Open ``name`` via pinned ``dir_fd`` without following symlinks, returning ``(payload, stat)``."""
    fd: Optional[int] = None
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None, info
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, info
            chunks.append(chunk)
        raw = b"".join(chunks)
        if gzipped:
            raw = gzip.decompress(raw)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            return None, info
        return parsed, info
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, EOFError):
        return None, None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _is_owned_cursor_payload(payload: dict[str, Any], owner_ids: frozenset[str]) -> bool:
    version = payload.get("version")
    repo = payload.get("repo")
    owner = payload.get("owner")
    return (
        type(version) is int
        and version == 1
        and isinstance(repo, str)
        and bool(repo)
        and isinstance(owner, str)
        and owner in owner_ids
    )


def _is_owned_cache_payload(
    payload: dict[str, Any],
    owner_ids: frozenset[str],
    *,
    require_owner: bool,
) -> bool:
    version = payload.get("version")
    owner = payload.get("owner")
    if type(version) is not int or version != 1:
        return False
    if isinstance(owner, str) and owner:
        return owner in owner_ids
    return not require_owner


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


def _acquire_retention_lock_ex_nb(dir_fd: int) -> Optional[int]:
    """Acquire non-blocking exclusive ``flock`` on stable ``.retention.lock``."""
    fd: Optional[int] = None
    try:
        fd = os.open(
            RETENTION_REGISTRATION_LOCK,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
            dir_fd=dir_fd,
        )
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fd_info = os.fstat(fd)
        path_info = os.stat(RETENTION_REGISTRATION_LOCK, dir_fd=dir_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(fd_info.st_mode)
            or not stat.S_ISREG(path_info.st_mode)
            or fd_info.st_dev != path_info.st_dev
            or fd_info.st_ino != path_info.st_ino
        ):
            _release_lock_fd(fd, dir_fd=dir_fd, unlink_name=None)
            return None
        return fd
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


def _rotate_candidates(
    candidates: tuple[WatchCursorCandidate, ...],
    start_after: Optional[str],
) -> list[WatchCursorCandidate]:
    if not start_after or not candidates:
        return list(candidates)
    folded = start_after.casefold()
    for idx, cand in enumerate(candidates):
        if cand.base.casefold() == folded:
            return list(candidates[idx + 1 :]) + list(candidates[: idx + 1])
    return list(candidates)


def prune_watch_cursors(
    cursors_dir: str | os.PathLike[str],
    *,
    plan: WatchCursorRetentionPlan,
    read_change_fence: Optional[Callable[[], Any]] = None,
    initial_change_fence: Any = None,
    refresh_live_references: Optional[Callable[[], tuple[frozenset[str], bool, Any]]] = None,
    start_after: Optional[str] = None,
    max_age_seconds: float = WATCH_CURSOR_RETENTION_S,
    max_entries_per_pass: int = DEFAULT_WATCH_CURSOR_PRUNE_BATCH,
    max_time_s: float = DEFAULT_WATCH_CURSOR_PRUNE_TIME_S,
    now: Optional[float] = None,
) -> WatchCursorPruneStats:
    """Prune positively-owned deleted cursor families inside pinned ``cursors_dir``.

    Fails closed when ``plan.unresolved_live`` is True, when ``dir_fd``/``flock``
    primitives are unavailable, when ``cursors_dir`` is a symlink, when on-disk
    JSON ownership does not match an eligible deleted ``run_definitions.id``, or
    when any companion file is locked, recent, non-regular, or newly referenced.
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
        next_cursor: Optional[str] = None
        last_inspected: Optional[str] = None

        live_refs = set(plan.referenced_folded)
        current_fence = initial_change_fence
        ordered = _rotate_candidates(plan.deleted_candidates, start_after)
        total_candidates = len(ordered)

        for index, candidate in enumerate(ordered):
            if deleted >= max_entries_per_pass or (index > 0 and time.monotonic() >= deadline):
                has_more = True
                next_cursor = last_inspected
                break

            base = candidate.base
            last_inspected = base
            canonical = _canonical_cursor_filename(base)
            if canonical is None or canonical != base or not candidate.owner_ids:
                skipped_invalid += 1
                continue

            if base.casefold() in live_refs:
                skipped_referenced += 1
                continue

            lock_name = f"{base}.lock"
            cache_gz_name = f"{base}.http-cache.json.gz"
            cache_raw_name = f"{base}.http-cache.json"
            all_names = (base, cache_gz_name, cache_raw_name, lock_name)

            # Fast existence probe via pinned dir_fd so already-cleaned deleted rows cost zero locks/writes.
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

            # Optimistic lock-check / unlock-rescan loop (max 2 attempts per candidate).
            abort_pass = False
            for _attempt in range(2):
                acquired = _acquire_pinned_lock(dir_fd, lock_name)
                if acquired is None:
                    skipped_locked += 1
                    break

                lock_fd, created_lock = acquired
                unlink_lock_on_exit: Optional[str] = lock_name if created_lock else None
                retention_fd = _acquire_retention_lock_ex_nb(dir_fd)
                if retention_fd is None:
                    _release_lock_fd(lock_fd, dir_fd=dir_fd, unlink_name=unlink_lock_on_exit)
                    skipped_locked += 1
                    break

                needs_refresh = False
                try:
                    # 1. Check cooperative registration dirty flag under LOCK_EX on .retention.lock.
                    try:
                        if os.fstat(retention_fd).st_size > 0:
                            os.ftruncate(retention_fd, 0)
                            needs_refresh = True
                    except OSError:
                        needs_refresh = True

                    # 2. Check commit-ordered DB change fence (catches external/raw SQLite writes).
                    if not needs_refresh and read_change_fence is not None:
                        try:
                            observed_fence = read_change_fence()
                        except Exception:
                            abort_pass = True
                            break
                        if observed_fence != current_fence:
                            needs_refresh = True

                    if needs_refresh:
                        # Release locks before running the SQL rescan so registrations are never blocked.
                        pass
                    else:
                        if base.casefold() in live_refs:
                            skipped_referenced += 1
                            break

                        # 3. Verify on-disk ownership, file type, and mtime <= cutoff under BOTH locks.
                        to_unlink_non_lock: list[tuple[str, int]] = []
                        lock_size = 0
                        family_invalid = False
                        family_recent = False
                        base_present = False
                        cache_present = False

                        base_stat = None
                        try:
                            base_stat = _stat_in_dir(dir_fd, base)
                        except OSError:
                            family_invalid = True

                        if not family_invalid and base_stat is not None:
                            base_present = True
                            if stat.S_ISLNK(base_stat.st_mode) or not stat.S_ISREG(base_stat.st_mode):
                                family_invalid = True
                            elif base_stat.st_mtime > cutoff:
                                family_recent = True
                            else:
                                payload, read_stat = _read_bounded_json_in_dir(
                                    dir_fd, base, max_bytes=_MAX_CURSOR_JSON_BYTES, gzipped=False
                                )
                                if payload is None or read_stat is None:
                                    family_invalid = True
                                elif read_stat.st_mtime > cutoff:
                                    family_recent = True
                                elif not _is_owned_cursor_payload(payload, candidate.owner_ids):
                                    family_invalid = True
                                else:
                                    to_unlink_non_lock.append((base, int(read_stat.st_size)))

                        for cname, is_gz in ((cache_gz_name, True), (cache_raw_name, False)):
                            if family_invalid or family_recent:
                                break
                            try:
                                cstat = _stat_in_dir(dir_fd, cname)
                            except OSError:
                                family_invalid = True
                                break
                            if cstat is None:
                                continue
                            cache_present = True
                            if stat.S_ISLNK(cstat.st_mode) or not stat.S_ISREG(cstat.st_mode):
                                family_invalid = True
                                break
                            if cstat.st_mtime > cutoff:
                                family_recent = True
                                break
                            cpayload, cread_stat = _read_bounded_json_in_dir(
                                dir_fd, cname, max_bytes=_MAX_CACHE_FILE_BYTES, gzipped=is_gz
                            )
                            if cpayload is None or cread_stat is None:
                                family_invalid = True
                                break
                            if cread_stat.st_mtime > cutoff:
                                family_recent = True
                                break
                            if not _is_owned_cache_payload(
                                cpayload, candidate.owner_ids, require_owner=(not base_present)
                            ):
                                family_invalid = True
                                break
                            to_unlink_non_lock.append((cname, int(cread_stat.st_size)))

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
                                elif not base_present and not cache_present and linfo.st_size != 0:
                                    # Orphan lock without JSON owner proof must be an empty 0-byte lock file.
                                    family_invalid = True
                                else:
                                    lock_size = int(linfo.st_size)

                        if family_invalid:
                            skipped_invalid += 1
                            break
                        if family_recent:
                            skipped_recent += 1
                            break

                        # 4. Unlink non-lock companions first, then lock last while holding both locks.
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
                        break
                finally:
                    _release_lock_fd(retention_fd, dir_fd=dir_fd, unlink_name=None)
                    _release_lock_fd(lock_fd, dir_fd=dir_fd, unlink_name=unlink_lock_on_exit)

                if abort_pass:
                    break

                if needs_refresh:
                    if refresh_live_references is None:
                        skipped_referenced += 1
                        break
                    try:
                        refreshed_refs, refreshed_unres, new_fence = refresh_live_references()
                    except Exception:
                        abort_pass = True
                        break
                    live_refs = set(refreshed_refs)
                    current_fence = new_fence
                    if refreshed_unres:
                        abort_pass = True
                        break
                    if base.casefold() in live_refs:
                        skipped_referenced += 1
                        break
                    # Loop once more to re-acquire locks and verify cleanliness.
                    continue

            if abort_pass:
                break

            if index + 1 < total_candidates and (deleted >= max_entries_per_pass or time.monotonic() >= deadline):
                has_more = True
                next_cursor = last_inspected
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
            next_cursor=next_cursor,
        )
    finally:
        os.close(dir_fd)
