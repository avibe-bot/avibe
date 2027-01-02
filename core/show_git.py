"""Native Git checkpoints for existing Show Page workspaces.

Dormant repository packing runs in a bounded background sweep by default. Set
``AVIBE_SHOW_GIT_DORMANT_SWEEP=0`` before service startup to disable that sweep
without disabling turn-boundary checkpoints.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import psutil

from config import paths
from config.atomic_io import write_atomic
from core.git_binary import ResolvedGit, resolve_git, resolve_vendored_git
from core.ordered_worker import OrderedWorker
from core.process_isolation import KILL_SIGNAL, isolated_subprocess_kwargs, signal_process_tree
from vibe.message_types import input_author_type_pairs

logger = logging.getLogger(__name__)

PRE_TURN = "pre-turn"
POST_TURN = "post-turn"
ADOPT = "adopt"
#: Its time in the Git directory of a topic's page: what is newer in the workspace is not saved yet.
TOPIC_PAGE_SAVED = "avibe-saved"
MAX_COMMITS = 500
MIN_CHECKPOINTS = 5
MAX_GITDIR_BYTES = 200 * 1024 * 1024
MAX_LOOSE_OBJECTS_BEFORE_PACK = 256
MIN_LOOSE_BYTES_FOR_DENSITY = 32 * 1024 * 1024
MAX_LOOSE_BYTES_PER_OBJECT = 2 * 1024 * 1024
SHOW_GIT_DORMANT_SECONDS = 24 * 60 * 60
SHOW_GIT_SWEEP_INITIAL_DELAY_SECONDS = 10 * 60
SHOW_GIT_SWEEP_INTERVAL_SECONDS = 60 * 60
SHOW_GIT_PACK_NICE = 10
SHOW_GIT_PACK_WINDOW_MEMORY = "128m"
SHOW_GIT_DORMANT_SWEEP_ENV = "AVIBE_SHOW_GIT_DORMANT_SWEEP"
STALE_INDEX_LOCK_SECONDS = 5 * 60
GIT_COMMAND_TIMEOUT_SECONDS = 60
MAINTENANCE_QUIET_SECONDS = 10 * 60
GIT_MAINTENANCE_TIMEOUT_SECONDS = 5 * 60
# Queued checkpoints get this long at service stop before the rest are abandoned.
CHECKPOINT_DRAIN_SECONDS = 10.0

# A file exactly 10 MiB is included. Larger files are never sent to Git for staging.
MAX_CHECKPOINT_FILE_BYTES = 10 * 1024 * 1024
_PLATFORM_EXCLUDES = ("node_modules/", "/dist/", ".vite/", ".cache/")
_PACKAGE_MARKERS = ("package.json", "pyproject.toml", "Cargo.toml")
_CHECKPOINT_KINDS = {PRE_TURN, POST_TURN, ADOPT}
_MANAGED_POINTER_PARENT = "show-git"
_SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_LOOSE_FANOUT_PATTERN = re.compile(r"^[0-9a-f]{2}$")
_LOOSE_OBJECT_NAME_PATTERN = re.compile(r"^[0-9a-f]{38}(?:[0-9a-f]{24})?$")
_MAIN_ANCHOR_REF = "refs/avibe/checkpoint-main"
_TURN_STATE_KEY = "_avibe_show_git_checkpoint"
_CHECKPOINT_STATUS_VERSION = 1
TURN_CHECKPOINT_INPUT_AUTHOR_TYPES = (
    *input_author_type_pairs(),
    ("user", "pending"),
    ("harness", "pending"),
)
TURN_CHECKPOINT_INPUT_TYPES = tuple(
    dict.fromkeys(
        message_type
        for _author, message_type in TURN_CHECKPOINT_INPUT_AUTHOR_TYPES
    )
)
_TURN_CHECKPOINT_INPUT_AUTHOR_TYPE_SET = frozenset(
    TURN_CHECKPOINT_INPUT_AUTHOR_TYPES
)
_checkpoint_service_active: bool | None = None
_SCRUBBED_GIT_ENV = {
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_AUTHOR_DATE",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_COMMITTER_DATE",
    "EMAIL",
}
_INPUT_TURN_MESSAGE_TYPES = tuple(
    dict.fromkeys(message_type for _, message_type in input_author_type_pairs())
)


class _MaintenanceInterrupted(Exception):
    """The next turn owns the page; this is not a checkpoint failure."""


class ShowGitError(RuntimeError):
    """A platform Git operation failed."""


@dataclass(frozen=True)
class TurnCheckpointContext:
    message: str = ""
    run_id: str | None = None
    message_id: str | None = None
    turn_id: str | None = None


@dataclass(frozen=True)
class _ActiveTurnCheckpoint:
    context: TurnCheckpointContext
    started_at: str
    turn_id: str | None = None
    #: Pages of topics that were saved at the start. The end asks for them again: only then is a history packed.
    topic_pages: tuple[str, ...] = ()


def _record_checkpoint_service_state(active: bool) -> None:
    global _checkpoint_service_active

    _checkpoint_service_active = active
    status_path = paths.get_show_git_runtime_status_path()
    payload = {
        "version": _CHECKPOINT_STATUS_VERSION,
        "active": active,
        "service_pid": os.getpid(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        write_atomic(status_path, json.dumps(payload, sort_keys=True) + "\n")
    except OSError:
        logger.warning("failed to persist Show Page checkpoint service state", exc_info=True)


def show_git_checkpointing_active() -> bool:
    """Return the checkpoint capability published by the running service."""

    if _checkpoint_service_active is not None:
        return _checkpoint_service_active
    try:
        payload = json.loads(paths.get_show_git_runtime_status_path().read_text(encoding="utf-8"))
        if payload.get("version") != _CHECKPOINT_STATUS_VERSION or payload.get("active") is not True:
            return False
        service_pid = int(payload.get("service_pid") or 0)
        from vibe.runtime import resolve_service_owner_pid

        return service_pid > 0 and resolve_service_owner_pid(include_starting=False) == service_pid
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return False


def _read_git_pointer(pointer: Path) -> Path | None:
    if pointer.is_symlink() or not pointer.is_file():
        return None
    try:
        lines = pointer.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    if len(lines) != 1 or not lines[0].startswith("gitdir: "):
        return None
    raw = lines[0].removeprefix("gitdir: ").strip()
    if not raw:
        return None
    target = Path(raw).expanduser()
    if not target.is_absolute():
        target = pointer.parent / target
    return target.resolve(strict=False)


def _workspace_ownership(workspace: Path, gitdir: Path) -> tuple[bool, bool]:
    pointer = workspace / ".git"
    if not pointer.exists() and not pointer.is_symlink():
        return True, False
    target = _read_git_pointer(pointer)
    if target is None:
        return False, False
    expected = gitdir.resolve(strict=False)
    if target == expected:
        return True, False
    if not target.exists() and target.name == gitdir.name and target.parent.name == _MANAGED_POINTER_PARENT:
        return True, True
    return False, False


def _workspace_is_self_managed(session_id: str) -> bool:
    if not _SESSION_ID_PATTERN.fullmatch(str(session_id or "")):
        return True
    managed, _rewrite_pointer = _workspace_ownership(
        paths.get_show_page_dir(session_id),
        paths.get_show_git_dir(session_id),
    )
    return not managed


def show_history_status(session_id: str) -> dict[str, Any]:
    """Describe this page's history on demand without creating or changing it."""
    if not _SESSION_ID_PATTERN.fullmatch(str(session_id or "")):
        raise ValueError("Invalid Show Page session id")
    return {
        "mode": "self-managed" if _workspace_is_self_managed(session_id) else "managed",
        "checkpointing_active": show_git_checkpointing_active(),
        "git_dir": str(paths.get_show_git_dir(session_id)),
    }


def _single_line(value: Any) -> str:
    without_controls = "".join(" " if ord(char) < 32 or ord(char) == 127 else char for char in str(value or ""))
    return " ".join(without_controls.split())


def sanitize_checkpoint_subject(message: str | None) -> str:
    return _single_line(message)[:72].rstrip() or "checkpoint"


def _checkpoint_message(subject: str, *, session_id: str, run_id: str | None, checkpoint: str) -> str:
    safe_run_id = _single_line(run_id) or "-"
    return (
        f"{subject}\n\n"
        f"Avibe-Session: {session_id}\n"
        f"Avibe-Run: {safe_run_id}\n"
        f"Avibe-Checkpoint: {checkpoint}"
    )


def _git_environment() -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env):
        if key in _SCRUBBED_GIT_ENV or key.startswith("GIT_CONFIG_KEY_") or key.startswith("GIT_CONFIG_VALUE_"):
            env.pop(key, None)
    env.pop("GIT_CONFIG_COUNT", None)
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    return env


def _read_message_text(content_text: Any, content_json: Any) -> str:
    text = str(content_text or "").strip()
    if text:
        return text
    try:
        content = json.loads(content_json or "{}")
    except (TypeError, ValueError):
        return ""
    return str(content.get("text") or "").strip() if isinstance(content, dict) else ""


def _run_id_from_native_message_id(value: Any) -> str | None:
    native_id = str(value or "").strip()
    if not native_id.startswith("agent_run:"):
        return None
    run_id = native_id.removeprefix("agent_run:").strip()
    return run_id or None


def _delivery_snapshot_text(value: Any) -> str:
    try:
        snapshot = json.loads(value or "{}")
    except (TypeError, ValueError):
        return ""
    if not isinstance(snapshot, dict):
        return ""
    return _read_message_text(
        snapshot.get("content_text"),
        snapshot.get("content_json"),
    )


def load_turn_checkpoint_context(
    session_id: str,
    *,
    turn_id: str | None = None,
    after: str | None = None,
) -> TurnCheckpointContext:
    """Read the driving message/run without changing the turn event payload."""

    try:
        from sqlalchemy import func, select, tuple_

        from storage.db import get_cached_sqlite_engine
        from storage.messages_service import transcript_order_value
        from storage.models import (
            agent_runs,
            message_deliveries,
            messages,
            session_turns,
        )

        with get_cached_sqlite_engine().connect() as conn:
            turn_query = select(
                session_turns.c.id,
                session_turns.c.initial_delivery_id,
                session_turns.c.created_at,
                session_turns.c.started_at,
            ).where(session_turns.c.session_id == session_id)
            if turn_id:
                turn_query = turn_query.where(session_turns.c.id == turn_id).limit(1)
            elif after is None:
                turn_query = (
                    turn_query.where(session_turns.c.state.in_(("starting", "active")))
                    .order_by(
                        func.coalesce(
                            session_turns.c.started_at,
                            session_turns.c.created_at,
                        ).desc(),
                        session_turns.c.id.desc(),
                    )
                    .limit(1)
                )
            else:
                turn_query = (
                    turn_query.where(
                        func.coalesce(
                            session_turns.c.started_at,
                            session_turns.c.created_at,
                        )
                        >= after
                    )
                    .order_by(
                        func.coalesce(
                            session_turns.c.started_at,
                            session_turns.c.created_at,
                        ).asc(),
                        session_turns.c.id.asc(),
                    )
                    .limit(1)
                )
            turn = conn.execute(turn_query).first()
            if turn is not None:
                delivery = conn.execute(
                    select(
                        message_deliveries.c.id,
                        message_deliveries.c.message_id,
                        message_deliveries.c.snapshot_json,
                    )
                    .where(
                        message_deliveries.c.id == turn.initial_delivery_id
                    )
                    .limit(1)
                ).first()
                if delivery is not None:
                    run_id = conn.execute(
                        select(agent_runs.c.id)
                        .where(agent_runs.c.delivery_id == delivery.id)
                        .where(agent_runs.c.run_type != "watch_runtime")
                        .order_by(agent_runs.c.created_at, agent_runs.c.id)
                        .limit(1)
                    ).scalar_one_or_none()
                    if delivery.message_id:
                        message_row = conn.execute(
                            select(
                                messages.c.id,
                                messages.c.author,
                                messages.c.type,
                                messages.c.content_text,
                                messages.c.content_json,
                                messages.c.native_message_id,
                            )
                            .where(messages.c.id == delivery.message_id)
                            .limit(1)
                        ).first()
                        if message_row is not None:
                            return TurnCheckpointContext(
                                message=_read_message_text(
                                    message_row.content_text,
                                    message_row.content_json,
                                ),
                                run_id=(
                                    str(run_id)
                                    if run_id is not None
                                    else _run_id_from_native_message_id(
                                        message_row.native_message_id
                                    )
                                ),
                                message_id=str(message_row.id),
                                turn_id=str(turn.id),
                            )
                    return TurnCheckpointContext(
                        message=_delivery_snapshot_text(delivery.snapshot_json),
                        run_id=str(run_id) if run_id is not None else None,
                        message_id=str(delivery.id),
                        turn_id=str(turn.id),
                    )

            active_run = conn.execute(
                select(agent_runs.c.id, agent_runs.c.message, agent_runs.c.prompt)
                .where(agent_runs.c.session_id == session_id)
                .where(agent_runs.c.status.in_(("running", "processing")))
                .where(agent_runs.c.run_type != "watch_runtime")
                .order_by(agent_runs.c.started_at.desc(), agent_runs.c.created_at.desc(), agent_runs.c.id.desc())
                .limit(1)
            ).first()
            if active_run is not None:
                text = str(active_run.message or active_run.prompt or "").strip()
                run_id = str(active_run.id)
                return TurnCheckpointContext(message=text, run_id=run_id, message_id=f"agent_run:{run_id}")

            message_query = select(
                messages.c.id,
                messages.c.author,
                messages.c.type,
                messages.c.content_text,
                messages.c.content_json,
                messages.c.native_message_id,
            ).where(messages.c.session_id == session_id)
            message_order = transcript_order_value(messages)
            if after is None:
                message_query = message_query.order_by(
                    message_order.desc(), messages.c.id.desc()
                ).limit(1)
            else:
                message_query = (
                    message_query.where(
                        tuple_(messages.c.author, messages.c.type).in_(
                            TURN_CHECKPOINT_INPUT_AUTHOR_TYPES
                        )
                    )
                    .where(message_order >= after)
                    .order_by(message_order.asc(), messages.c.id.asc())
                    .limit(1)
                )
            message_row = conn.execute(message_query).first()
            if (
                message_row is None
                or (message_row.author, message_row.type)
                not in _TURN_CHECKPOINT_INPUT_AUTHOR_TYPE_SET
            ):
                return TurnCheckpointContext()
            return TurnCheckpointContext(
                message=_read_message_text(message_row.content_text, message_row.content_json),
                run_id=_run_id_from_native_message_id(message_row.native_message_id),
                message_id=str(message_row.id),
            )
    except Exception:
        logger.debug("show checkpoint metadata lookup failed for session=%s", session_id, exc_info=True)
        return TurnCheckpointContext()


class ShowGitRepository:
    def __init__(
        self,
        session_id: str,
        git: ResolvedGit,
        *,
        workspace: Path | None = None,
        gitdir: Path | None = None,
    ) -> None:
        if not _SESSION_ID_PATTERN.fullmatch(str(session_id or "")):
            raise ValueError("invalid Show Page session id")
        self.session_id = session_id
        self.git = git
        self.workspace = workspace or paths.get_show_page_dir(session_id)
        self.gitdir = gitdir or paths.get_show_git_dir(session_id)
        self.hooks_dir = self.gitdir / "avibe-empty-hooks"
        self.interrupted = threading.Event()
        self.cleanup_tip: str | None = None

    def checkpoint(self, checkpoint: str, *, message: str = "", run_id: str | None = None) -> bool:
        if checkpoint not in {PRE_TURN, POST_TURN}:
            raise ValueError(f"unsupported checkpoint kind: {checkpoint}")
        if not self.workspace.is_dir():
            return False

        managed, rewrite_pointer = self._workspace_ownership()
        initialized = self._ensure_repository()
        self._remove_stale_index_lock()
        self._ensure_platform_config()
        self._ensure_empty_hooks_dir()
        self._ensure_platform_excludes()
        if managed:
            self._ensure_pointer(rewrite=rewrite_pointer)
        self._reattach_main()
        self._restore_forward_main()

        if initialized or not self._has_commits():
            created = self._commit_all(
                "adopt existing workspace",
                run_id=run_id,
                checkpoint=ADOPT,
                allow_empty=True,
            )
        else:
            subject = "out-of-band changes" if checkpoint == PRE_TURN else sanitize_checkpoint_subject(message)
            created = self._commit_all(subject, run_id=run_id, checkpoint=checkpoint, allow_empty=False)

        self._record_main_anchor()
        return created

    def _workspace_ownership(self) -> tuple[bool, bool]:
        return _workspace_ownership(self.workspace, self.gitdir)

    def _ensure_repository(self) -> bool:
        valid = (self.gitdir / "HEAD").is_file() and (self.gitdir / "objects").is_dir()
        if valid:
            return False
        self.gitdir.parent.mkdir(parents=True, exist_ok=True)
        result = self._run_raw(
            ["init", "--bare", str(self.gitdir)],
            timeout=GIT_COMMAND_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            raise ShowGitError(result.stderr.strip() or "failed to initialize Show Page checkpoint repository")
        self._run_checked(["symbolic-ref", "HEAD", "refs/heads/main"])
        return True

    def _ensure_platform_config(self) -> None:
        self._run_checked(["config", "core.bare", "false"])

    def _ensure_empty_hooks_dir(self) -> None:
        if self.hooks_dir.is_symlink() or (self.hooks_dir.exists() and not self.hooks_dir.is_dir()):
            self.hooks_dir.unlink()
        self.hooks_dir.mkdir(parents=True, exist_ok=True)
        for child in self.hooks_dir.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()

    def _ensure_platform_excludes(self) -> None:
        exclude = self.gitdir / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        try:
            existing = exclude.read_bytes() if exclude.exists() else b""
        except OSError as exc:
            raise ShowGitError(f"failed to read checkpoint excludes: {exc}") from exc
        # Only migrate the contiguous rules appended by earlier versions.
        # A standalone dist/ elsewhere may be the user's own ignore rule.
        updated = re.sub(
            rb"(?m)^(node_modules/\r?\n)dist/(?=\r?\n\.vite/\r?$)", rb"\1/dist/", existing, count=1,
        )
        existing_lines = set(updated.splitlines())
        missing = [pattern.encode() for pattern in _PLATFORM_EXCLUDES if pattern.encode() not in existing_lines]
        if missing:
            if updated and not updated.endswith(b"\n"):
                updated += b"\n"
            updated += b"\n".join(missing) + b"\n"
        if updated != existing:
            write_atomic(exclude, updated)

    def _ensure_pointer(self, *, rewrite: bool) -> None:
        pointer = self.workspace / ".git"
        if pointer.exists() or pointer.is_symlink():
            if not rewrite:
                return
            if pointer.is_symlink() or not pointer.is_file():
                return
        write_atomic(pointer, f"gitdir: {self.gitdir.resolve(strict=False)}\n")

    def _remove_stale_index_lock(self) -> None:
        lock = self.gitdir / "index.lock"
        try:
            age = time.time() - lock.stat().st_mtime
        except OSError:
            return
        if age <= STALE_INDEX_LOCK_SECONDS:
            return
        try:
            lock.unlink()
        except OSError:
            logger.warning("failed to remove stale Show Page checkpoint index lock: %s", lock, exc_info=True)

    def _reattach_main(self) -> None:
        current = self._run(["symbolic-ref", "-q", "HEAD"], check=False)
        if current.returncode == 0 and current.stdout.strip() == "refs/heads/main":
            return
        self._run_checked(["symbolic-ref", "HEAD", "refs/heads/main"])

    def _restore_forward_main(self) -> None:
        anchor = self._run(["rev-parse", "--verify", _MAIN_ANCHOR_REF], check=False)
        if anchor.returncode != 0:
            return
        anchor_oid = anchor.stdout.strip()
        current = self._run(["rev-parse", "--verify", "refs/heads/main"], check=False)
        if current.returncode != 0:
            self._run_checked(["update-ref", "refs/heads/main", anchor_oid])
            return
        current_oid = current.stdout.strip()
        ancestry = self._run(["merge-base", "--is-ancestor", anchor_oid, current_oid], check=False)
        if ancestry.returncode == 0:
            return
        if ancestry.returncode != 1:
            raise ShowGitError(ancestry.stderr.strip() or "failed to verify Show Page checkpoint ancestry")
        self._run_checked(["update-ref", "refs/heads/main", anchor_oid, current_oid])

    def _record_main_anchor(self) -> None:
        head = self._run_checked(["rev-parse", "refs/heads/main"]).stdout.strip()
        self._run_checked(["update-ref", _MAIN_ANCHOR_REF, head])

    def _has_commits(self) -> bool:
        return self._run(["rev-parse", "--verify", "HEAD"], check=False).returncode == 0

    def _snapshot_candidates(self, *, initial: bool) -> list[str]:
        # Preserve cached stat data on clean turns; reset only Avibe's index
        # if it has incidental staged edits. Never touch a user's own index.
        if initial:
            self._run_checked(["read-tree", "--empty"])
        else:
            staged = self._run(["diff-index", "--cached", "--quiet", "HEAD"], check=False)
            if staged.returncode == 1:
                self._run_checked(["read-tree", "HEAD"])
            elif staged.returncode:
                raise ShowGitError(staged.stderr.strip() or "failed to inspect Show checkpoint index")
        # ls-files --modified can run clean filters on entire legacy blobs
        # before the size check. Use the raw worktree diff for tracked paths.
        names = self._run_checked(["ls-files", "-z", "--others", "--exclude-standard"]).stdout
        if not initial:
            names += self._run_checked(["diff-files", "--name-only", "--no-renames", "--no-ext-diff", "-z"]).stdout
        return list(dict.fromkeys(name for name in names.split("\0") if name))

    def _stage_snapshot(self, *, initial: bool) -> bool:
        names = self._snapshot_candidates(initial=initial)
        if not names:
            return False
        ignore_case = self._run_checked(
            ["config", "--bool", "--default=false", "--get", "core.ignorecase"],
        ).stdout.strip() == "true"
        directories: set[Path] = set()
        package_outputs: set[Path] = set()
        updates = []
        removals = []
        for name in names:
            folders = (name.lower() if ignore_case else name).split("/")[:-1]
            # Check unconditional ignores even if an ancestor was deleted.
            if any(f"{folder}/" in _PLATFORM_EXCLUDES for folder in folders):
                continue
            parts = name.split("/")
            path = self.workspace
            try:
                # A tracked child can still be listed after a directory was
                # replaced with a symlink. Never stat through that link.
                for part, folder in zip(parts[:-1], folders):
                    path = path / part
                    if path in package_outputs:
                        break
                    if path not in directories:
                        # Unlike caches, dist can also be a source directory.
                        if folder == "dist" and (
                            path.parent == self.workspace
                            or any((path.parent / marker).is_file() for marker in _PACKAGE_MARKERS)
                        ):
                            package_outputs.add(path)
                            break
                        if not stat.S_ISDIR(path.lstat().st_mode):
                            raise NotADirectoryError
                        directories.add(path)
                if path in package_outputs:
                    continue
                path = path / parts[-1]
                metadata = path.lstat()
            except (FileNotFoundError, NotADirectoryError):
                removals.append(name)
                continue
            if stat.S_ISREG(metadata.st_mode) and metadata.st_size > MAX_CHECKPOINT_FILE_BYTES:
                continue
            if stat.S_ISDIR(metadata.st_mode):
                if (path / ".git").exists():
                    logger.warning("Skipping nested Git repository in Show checkpoint: %r", name)
                    continue
                # Tracked file replaced with a directory; its children are
                # separate candidates. Never recursively stage a directory.
                removals.append(name)
                continue
            updates.append(name)

        # Literal, NUL-separated filenames: no pathspec expansion or argv limit.
        if removals:
            self._run_checked(["update-index", "--force-remove", "-z", "--stdin"], input_text="\0".join(removals) + "\0")
        if updates:
            self._run_checked(
                ["update-index", "--add", "--remove", "--replace", "-z", "--stdin"],
                input_text="\0".join(updates) + "\0",
            )
        return bool(updates or removals)

    def _commit_all(self, subject: str, *, run_id: str | None, checkpoint: str, allow_empty: bool) -> bool:
        if checkpoint not in _CHECKPOINT_KINDS:
            raise ValueError(f"unsupported commit checkpoint kind: {checkpoint}")
        # Porcelain commit refreshes the entire index and can run a clean
        # filter on an excluded tracked video. Publish just the staged tree.
        parent = ""
        previous_tree = ""
        if not allow_empty:
            parent, previous_tree = self._run_checked(["rev-parse", "HEAD", "HEAD^{tree}"]).stdout.splitlines()
        if not self._stage_snapshot(initial=allow_empty) and not allow_empty:
            return False
        tree = self._run_checked(["write-tree"]).stdout.strip()
        if tree == previous_tree:
            return False
        command = ["commit-tree", tree]
        if parent:
            command.extend(["-p", parent])
        message = _checkpoint_message(subject, session_id=self.session_id, run_id=run_id, checkpoint=checkpoint)
        commit = self._run_checked(command, input_text=message + "\n").stdout.strip()
        self._run_checked(["update-ref", "refs/heads/main", commit, parent])
        return True

    def maintain(self) -> None:
        """Run after a completed turn, with exclusive access to this page's checkpoints."""
        if not self.gitdir.is_dir() or not self._has_commits():
            return
        count_result = self._run_checked(["rev-list", "--count", "refs/heads/main"])
        try:
            commit_count = int(count_result.stdout.strip())
        except ValueError:
            commit_count = 0
        stats = self._gitdir_stats()
        loose_stats = self._loose_object_stats()
        if stats is None or loose_stats is None:
            return
        size, loose_objects = stats
        loose_bytes, loose_count, _oldest_loose = loose_stats
        loose_objects = max(loose_objects, loose_count)
        under_limits = commit_count <= MAX_COMMITS and size <= MAX_GITDIR_BYTES
        needs_loose_pack = (
            loose_objects >= MAX_LOOSE_OBJECTS_BEFORE_PACK
            or (
                loose_bytes >= MIN_LOOSE_BYTES_FOR_DENSITY
                and loose_bytes // max(loose_objects, 1) >= MAX_LOOSE_BYTES_PER_OBJECT
            )
        )
        if under_limits and not needs_loose_pack and not self.cleanup_tip:
            return
        # Old and new packs can coexist. If we cannot establish headroom,
        # leave the original chain alone and retry after a later turn.
        try:
            if shutil.disk_usage(self.gitdir).free < size + max(size // 4, 64 * 1024 * 1024):
                return
        except OSError:
            return

        if self._has_remote():
            if not under_limits or needs_loose_pack:
                self._collect_history(prune=False, consolidate=not under_limits)
            return
        if self.cleanup_tip:
            # Cancellation after publication: retry cleanup, not the rewrite.
            # Don't apply an old request to a replacement repository or a merge.
            if self._run(["merge-base", "--is-ancestor", self.cleanup_tip, "refs/heads/main"], check=False).returncode:
                self.cleanup_tip = None
            elif not self._run_checked(["rev-list", "--min-parents=2", "--max-count=1", "refs/heads/main"]).stdout:
                self._finish_trim()
                stats = self._gitdir_stats()
                if stats is None:
                    return
                size, loose_objects = stats
                under_limits = commit_count <= MAX_COMMITS and size <= MAX_GITDIR_BYTES
                if under_limits:
                    return
                needs_loose_pack = False
        if under_limits:
            if needs_loose_pack:
                self._collect_history(prune=False)
            return
        if size > MAX_GITDIR_BYTES:
            # Consolidate existing packs before deciding whether retention must
            # rewrite history. `-A -d` keeps unreachable objects loose.
            self._collect_history(prune=False, consolidate=True)
            stats = self._gitdir_stats()
            if stats is None:
                return
            size, loose_objects = stats
            if commit_count <= MAX_COMMITS and size <= MAX_GITDIR_BYTES:
                return
            needs_loose_pack = False
        if not self._trim_local_history() and needs_loose_pack:
            self._collect_history(prune=False)

    def _has_remote(self) -> bool:
        # The bundled Git disables `remote`. Read all remote subsections, including
        # repository includes and worktree config (global/system config is scrubbed).
        # A direct URL upstream need not have a named remote. Treat even
        # ambiguous tracking settings as a reason to keep the original chain.
        pattern = r"^(remote\..+\.|remote\.pushdefault$|branch\..+\.(pushremote|remote)$)"
        remotes = self._run(["config", "--name-only", "--get-regexp", pattern], check=False)
        if remotes.returncode == 0:
            return True
        if remotes.returncode != 1:
            raise ShowGitError(remotes.stderr.strip() or "failed to check Show Page checkpoint remotes")
        for directory in (self.gitdir / "remotes", self.gitdir / "branches"):
            try:
                if any(directory.iterdir()):
                    return True
            except FileNotFoundError:
                pass
        tracking = self._run_checked(["for-each-ref", "--count=1", "--format=%(refname)", "refs/remotes/"])
        return bool(tracking.stdout)

    def pack_loose_objects(self, *, consolidate: bool = False) -> None:
        """Pack loose objects only; never trim commits, refs, reflogs, or unreachable objects."""
        if not self.gitdir.is_dir() or not self._has_commits():
            return
        stats = self._gitdir_stats()
        loose_stats = self._loose_object_stats()
        if stats is None or loose_stats is None:
            return
        size, _loose_objects = stats
        _loose_bytes, loose_count, _oldest_loose = loose_stats
        if not consolidate and loose_count == 0:
            return
        try:
            if shutil.disk_usage(self.gitdir).free < size + max(size // 4, 64 * 1024 * 1024):
                return
        except OSError:
            return
        self._pack_loose_objects(consolidate=consolidate)

    def _pack_loose_objects(self, *, consolidate: bool) -> None:
        command = [
            "-c", "pack.threads=1",
            "-c", f"pack.windowMemory={SHOW_GIT_PACK_WINDOW_MEMORY}",
            "repack",
        ]
        if consolidate:
            command.append("-A")
        command.append("-d")
        self._run_checked(command, timeout=GIT_MAINTENANCE_TIMEOUT_SECONDS, nice=SHOW_GIT_PACK_NICE)

    def _collect_history(self, *, prune: bool, consolidate: bool = False) -> None:
        if not prune:
            self.pack_loose_objects(consolidate=consolidate)
            return
        self._run_checked(
            [
                "-c", "gc.reflogExpire=never",
                "-c", "gc.reflogExpireUnreachable=never",
                "-c", "gc.worktreePruneExpire=never",
                "-c", "pack.threads=1",
                "-c", f"pack.windowMemory={SHOW_GIT_PACK_WINDOW_MEMORY}",
                "gc", "--prune=now",
            ],
            timeout=GIT_MAINTENANCE_TIMEOUT_SECONDS,
        )

    def _trim_local_history(self) -> bool:
        # Only linear checkpoint chains can be rebuilt without losing merge semantics.
        main = "refs/heads/main"
        limit = max(MAX_COMMITS, MIN_CHECKPOINTS)
        ids = self._run_checked(["rev-list", f"--max-count={limit + 1}", main]).stdout.splitlines()
        if len(ids) <= MIN_CHECKPOINTS:
            return False
        tip = ids[0]
        if self._run_checked(["rev-list", "--min-parents=2", "--max-count=1", tip]).stdout:
            return False

        # --no-walk counts the specified commits and their distinct trees/blobs,
        # not the ancestors we would drop. Disk usage is an estimate before repacking.
        low, high = MIN_CHECKPOINTS, min(limit, len(ids))
        while low < high:
            count = (low + high + 1) // 2
            usage = self._run_checked(["rev-list", "--objects", "--disk-usage", "--no-walk", *ids[:count]])
            if int(usage.stdout) <= MAX_GITDIR_BYTES:
                low = count
            else:
                high = count - 1
        if low == len(ids):
            return False

        new_tip = self._rebuild_tail(tip, low)
        if self._has_remote():  # One may have been added during the rebuild.
            return False
        # Publish together: a crash between independent writes could cause recovery
        # to move main back to the pre-trim chain at the next checkpoint.
        self._run_checked(
            ["update-ref", "--stdin"],
            input_text=f"update {main} {new_tip} {tip}\nupdate {_MAIN_ANCHOR_REF} {new_tip}\n",
        )
        self.cleanup_tip = new_tip
        self._finish_trim()
        return True

    def _finish_trim(self) -> None:
        for ref in ("HEAD", "refs/heads/main", _MAIN_ANCHOR_REF):
            if self._run(["reflog", "exists", ref], check=False).returncode == 0:
                self._run_checked(["reflog", "expire", "--expire=never", "--expire-unreachable=now", ref])
        self._collect_history(prune=True)
        self.cleanup_tip = None

    def _rebuild_tail(self, tip: str, count: int) -> str:
        # Git commit fields cannot contain NUL. Keep multiline messages and their
        # trailing newlines; the oldest retained checkpoint has no parent.
        log = self._run_checked(
            [
                "log", "--no-show-signature", "--no-notes", "--reverse", "-z", f"--max-count={count}",
                "--format=%T%x00%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%B", tip,
            ]
        )
        fields = log.stdout.removesuffix("\0").split("\0")
        if len(fields) != count * 8:
            raise ShowGitError("failed to read Show Page checkpoint history")
        parent = ""
        for first in range(0, len(fields), 8):
            tree, author, email, date, committer, contact, timestamp, message = fields[first:first + 8]
            command = ["commit-tree", tree]
            if parent:
                command.extend(["-p", parent])
            parent = self._run(
                command, check=True, input_text=message,
                commit_env={
                    "GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": email, "GIT_AUTHOR_DATE": date,
                    "GIT_COMMITTER_NAME": committer, "GIT_COMMITTER_EMAIL": contact, "GIT_COMMITTER_DATE": timestamp,
                },
            ).stdout.strip()
        return parent

    def _gitdir_stats(self) -> tuple[int, int] | None:
        """Return ``(total_bytes, loose_object_count)`` in one pass over ``self.gitdir``."""
        try:
            size = 0
            loose_objects = 0
            # Track directory kind: 0 = gitdir root, 1 = objects/, 2 = objects/xx/, 3 = other.
            stack: list[tuple[str, int]] = [(os.fspath(self.gitdir), 0)]
            while stack:
                directory, kind = stack.pop()
                with os.scandir(directory) as entries:
                    for entry in entries:
                        self._check_interrupted()
                        if entry.is_dir(follow_symlinks=False):
                            if kind == 0 and entry.name == "objects":
                                child_kind = 1
                            elif kind == 1 and _LOOSE_FANOUT_PATTERN.fullmatch(entry.name):
                                child_kind = 2
                            else:
                                child_kind = 3
                            stack.append((entry.path, child_kind))
                        elif entry.is_file(follow_symlinks=False):
                            size += entry.stat(follow_symlinks=False).st_size
                            if kind == 2 and _LOOSE_OBJECT_NAME_PATTERN.fullmatch(entry.name):
                                loose_objects += 1
                        elif entry.is_symlink() and not entry.is_dir(follow_symlinks=True):
                            size += entry.stat(follow_symlinks=True).st_size
            return size, loose_objects
        except OSError:
            return None

    def _loose_object_stats(self) -> tuple[int, int, float] | None:
        """Return loose bytes, loose object count, and the oldest loose mtime."""
        try:
            size = 0
            count = 0
            oldest = time.time()
            objects = self.gitdir / "objects"
            with os.scandir(objects) as fanouts:
                for fanout in fanouts:
                    if not fanout.is_dir(follow_symlinks=False) or not _LOOSE_FANOUT_PATTERN.fullmatch(fanout.name):
                        continue
                    with os.scandir(fanout.path) as entries:
                        for entry in entries:
                            self._check_interrupted()
                            if not entry.is_file(follow_symlinks=False) or not _LOOSE_OBJECT_NAME_PATTERN.fullmatch(entry.name):
                                continue
                            stat = entry.stat(follow_symlinks=False)
                            size += stat.st_size
                            count += 1
                            oldest = min(oldest, stat.st_mtime)
            return size, count, oldest
        except OSError:
            return None

    def _base_command(self) -> list[str]:
        return [
            str(self.git.path),
            "-c",
            "user.name=avibe-checkpoint",
            "-c",
            "user.email=checkpoint@avibe.local",
            "-c",
            "commit.gpgsign=false",
            "-c",
            f"core.hooksPath={self.hooks_dir}",
            "-c",
            "gc.auto=0",
        ]

    def _check_interrupted(self) -> None:
        if self.interrupted.is_set():
            raise _MaintenanceInterrupted

    def _open_pack_files(self, pid: int) -> dict[Path, os.stat_result]:
        # pack-objects can leave an incomplete tmp_pack_* on SIGTERM. Never
        # sweep the directory: match the actual writer and recheck the inode.
        owned: dict[Path, os.stat_result] = {}
        try:
            directory = (self.gitdir / "objects/pack").resolve()
            for child in psutil.Process(pid).children(recursive=True):
                if os.getpgid(child.pid) != pid:
                    continue
                for opened in child.open_files():
                    path = Path(opened.path)
                    if path.parent == directory and re.fullmatch(r"tmp_(pack|idx)_[A-Za-z0-9]{6}", path.name):
                        owned[path] = path.lstat()
        except (OSError, RuntimeError, psutil.Error):
            logger.debug("Could not identify all temporary Git packs", exc_info=True)
        return owned

    def _run_interruptible(
        self, command: list[str], env: dict[str, str], timeout: int, *, packing: bool
    ) -> subprocess.CompletedProcess[str]:
        deadline = time.monotonic() + timeout
        with subprocess.Popen(
            command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            errors="surrogateescape", **isolated_subprocess_kwargs(),
        ) as process:
            while not self.interrupted.is_set() and time.monotonic() < deadline:
                try:
                    stdout, stderr = process.communicate(timeout=0.01)
                except subprocess.TimeoutExpired:
                    continue
                return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)

            owned = self._open_pack_files(process.pid) if packing else {}
            signal_process_tree(process, signal.SIGTERM, logger, "Show Git maintenance")
            try:
                process.communicate(timeout=0.5)
            except subprocess.TimeoutExpired:
                signal_process_tree(process, KILL_SIGNAL, logger, "Show Git maintenance")
                process.communicate()
            for path, original in owned.items():
                try:
                    if os.path.samestat(original, path.lstat()):
                        path.unlink()
                except FileNotFoundError:
                    pass  # Git already moved or removed it.
            self._check_interrupted()
            raise subprocess.TimeoutExpired(command, timeout)

    def _run_raw(
        self,
        args: list[str],
        *,
        timeout: int,
        input_text: str | None = None,
        commit_env: dict[str, str] | None = None,
        interruptible: bool = False,
        packing: bool = False,
        nice: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self._check_interrupted()
        command = [*self._base_command(), *args]
        if nice is not None and os.name == "posix":
            command = ["nice", "-n", str(nice), *command]
        env = {**_git_environment(), "LC_ALL": "C", **(commit_env or {})}
        try:
            # Never signal a ref transaction. Yield between the short writes;
            # only the potentially long history walks and packs need polling.
            if os.name == "posix" and (packing or interruptible):
                return self._run_interruptible(command, env, timeout, packing=packing)
            # Text mode normalizes CR/LF in filenames, even with Git's -z.
            # Decode only after capture so paths round-trip byte for byte.
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                input=input_text.encode("utf-8", "surrogateescape") if input_text is not None else None,
                env=env,
                timeout=timeout,
            )
            return subprocess.CompletedProcess(
                result.args, result.returncode,
                result.stdout.decode("utf-8", "surrogateescape"),
                result.stderr.decode("utf-8", "surrogateescape"),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ShowGitError(f"failed to execute Git checkpoint command: {exc}") from exc

    def _run(
        self,
        args: list[str],
        *,
        check: bool,
        timeout: int = GIT_COMMAND_TIMEOUT_SECONDS,
        input_text: str | None = None,
        commit_env: dict[str, str] | None = None,
        nice: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        git_subcommand = next((arg for arg in args if arg in {"repack", "gc"}), "")
        result = self._run_raw(
            [f"--git-dir={self.gitdir}", f"--work-tree={self.workspace}", *args],
            timeout=timeout,
            input_text=input_text,
            commit_env=commit_env,
            interruptible=args[0] in {"rev-list", "log", "count-objects", "merge-base"},
            packing=git_subcommand in {"repack", "gc"},
            nice=nice,
        )
        if check and result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or f"git {' '.join(args)} failed"
            raise ShowGitError(detail)
        return result

    def _run_checked(
        self,
        args: list[str],
        *,
        timeout: int = GIT_COMMAND_TIMEOUT_SECONDS,
        input_text: str | None = None,
        nice: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return self._run(args, check=True, timeout=timeout, input_text=input_text, nice=nice)


_UNSET = object()


def _dormant_sweep_enabled_from_env() -> bool:
    value = os.environ.get(SHOW_GIT_DORMANT_SWEEP_ENV, "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def _workspace_has_content(workspace: Path) -> bool:
    """Return whether a Show workspace has content beyond its user Git pointer."""
    try:
        return any(child.name != ".git" for child in workspace.iterdir())
    except OSError:
        return False


def _show_workspace_is_checkpointable(session_id: str) -> bool:
    workspace = paths.get_show_page_dir(session_id)
    gitdir = paths.get_show_git_dir(session_id)
    return gitdir.is_dir() or _workspace_has_content(workspace)


def _topic_pages(session_id: str) -> list[str]:
    from storage.db import get_cached_sqlite_engine
    from storage.rooms import topic_pages

    try:
        with get_cached_sqlite_engine().connect() as conn:
            return topic_pages(conn, session_id)
    except Exception:
        logger.exception("Could not tell which topics of session=%s have a Show Page", session_id)
        return []


def _changed_since_saved(session_id: str) -> bool:
    """A look at the files instead of Git: a partner can have many topics, and each start of a Turn waits for this."""
    workspace = paths.get_show_page_dir(session_id)
    try:
        since = (paths.get_show_git_dir(session_id) / TOPIC_PAGE_SAVED).stat().st_mtime_ns
    except OSError:
        return _workspace_has_content(workspace)
    if since > time.time_ns():
        return True  # The clock was set back. Until it has caught up, nothing would look new.
    folders = [workspace]
    try:
        while folders:
            folder = folders.pop()
            changed = folder.stat()  # A file taken away leaves its trace here.
            if max(changed.st_mtime_ns, changed.st_ctime_ns) >= since:
                return True
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name == ".git" or f"{entry.name}/" in _PLATFORM_EXCLUDES:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        folders.append(Path(entry.path))
                        continue
                    changed = entry.stat(follow_symlinks=False)
                    if max(changed.st_mtime_ns, changed.st_ctime_ns) >= since:
                        return True
    except FileNotFoundError:
        return workspace.is_dir()
    return False


def _bot_handle_for_checkpoint(session_id: str) -> str | None:
    """Resolve the Bot handle for ``session_id``, including promoted chats keeping their ``ses…`` ID."""
    from core.bots import bot_handle_for_session_id
    from storage.agent_session_rows import bot_handle_for_session, may_be_bot_session
    from storage.db import get_cached_sqlite_engine

    try:
        engine = get_cached_sqlite_engine()
        if may_be_bot_session(engine, session_id):
            with engine.connect() as conn:
                resolved = bot_handle_for_session(conn, session_id)
            if resolved:
                return resolved
    except Exception:
        pass
    return bot_handle_for_session_id(session_id)


def _bot_directory_for_session(session_id: str) -> Path | None:
    """A Bot Session's Avibe-managed directory (``~/.avibe/bots/<handle>/``), when it exists.

    Never returns a promoted chat's user Project/custom workdir so ``BotGitRepository`` never
    runs ``git init`` / ``git add -A`` / ``git commit`` inside a user's own source repository.
    """
    from core.bots import bot_directory

    handle = _bot_handle_for_checkpoint(session_id)
    if handle is None:
        return None
    directory = bot_directory(handle)
    return directory if directory.is_dir() else None


def _show_checkpoint_source_exists(session_id: str) -> bool:
    return (
        paths.get_show_page_dir(session_id).is_dir()
        or paths.get_show_git_dir(session_id).is_dir()
        or _bot_directory_for_session(session_id) is not None
    )


class ShowGitCheckpointService:
    """Turn-boundary subscriber owned by the Controller process.

    The same boundaries give a Bot's directory its automatic history (``core.bot_git``): a Bot Session's Turn is
    committed before it starts and after it ends, in the same ordered worker.

    The bus delivers turn events on the controller loop. The subscriber records
    them there and runs snapshots and message links on an ordered worker (#2734).
    A separate worker maintains one idle repository at a time. Same-page work
    interrupts maintenance and runs in order once Git has released the page.
    Order is kept per event: a Turn's PRE_TURN snapshot runs before its POST_TURN
    one, and before the next Turn's. A Turn's dispatch waits for its own PRE_TURN
    snapshot (``wait_for_turn_start``) before the prompt reaches the backend, so
    the snapshot still precedes the agent's first edit.

    A topic has no Turns of its own: its page is saved at those of its partner, whichever room the Turn worked for.
    """

    def __init__(self, git: ResolvedGit | None | object = _UNSET) -> None:
        self._git = git
        self._git_lock = threading.Lock()
        self._bus: Any = None
        self._subscription_id: int | None = None
        # Read and written only by the worker.
        self._active_turns: dict[str, _ActiveTurnCheckpoint] = {}
        self._open_bus_turns: set[str] = set()
        self._worker = OrderedWorker("show-git-checkpoints")
        self._maintenance = OrderedWorker("show-git-maintenance")
        # Protect admission only. No Git, disk access or Future waits under this lock.
        self._admission = threading.Lock()
        self._latest: dict[str, Future[None]] = {}
        self._scheduled: dict[str, ShowGitRepository] = {}
        self._maintaining: str | None = None
        # Only accessed by the maintenance worker, across fresh POST repositories.
        self._cleanup_tips: dict[str, str] = {}
        self._deferred: list[tuple[Future[None], Callable[..., object], tuple[Any, ...]]] = []
        self._stopping = False
        # Each Session's latest PRE_TURN job, until its dispatch has waited for it.
        self._pre_turn_jobs: dict[str, Future[None]] = {}
        # Of that job, the snapshots of its topics' pages. The worker writes it before the job is done.
        self._topic_pre_turn_jobs: dict[str, list[Future[None]]] = {}
        # The same worker orders inbound linking before checkpoint reads. Its
        # outcome is retained for the dispatch waiter, even without a Show page.
        self._message_link_jobs: dict[str, Future[None]] = {}
        self._sweep_stop = threading.Event()
        self._sweep_thread: threading.Thread | None = None
        self._dormant_sweep_enabled = True

    @property
    def git(self) -> ResolvedGit | None:
        # Discovery can spawn xcode-select. Cache even a negative result.
        with self._git_lock:
            if self._git is _UNSET:
                self._git = resolve_git()
            return self._git if isinstance(self._git, ResolvedGit) else None

    @git.setter
    def git(self, value: ResolvedGit | None) -> None:
        with self._git_lock:
            self._git = value

    @property
    def enabled(self) -> bool:
        return isinstance(self.git, ResolvedGit)

    def start(self, event_bus: Any = None) -> None:
        if self._subscription_id is not None:
            return
        if not self.enabled:
            _record_checkpoint_service_state(False)
            return
        if event_bus is None:
            from core.inbox_events import bus as event_bus

        self._stopping = False
        self._bus = event_bus
        self._subscription_id = event_bus.subscribe_callback(self._handle_event)
        _record_checkpoint_service_state(True)
        self._sweep_stop.clear()
        self._dormant_sweep_enabled = _dormant_sweep_enabled_from_env()
        if not self._dormant_sweep_enabled:
            return
        self._sweep_thread = threading.Thread(
            target=self._dormant_sweep_loop,
            name="show-git-dormant-sweep",
            daemon=True,
        )
        self._sweep_thread.start()

    async def refresh_managed_git(self) -> bool:
        """Adopt a repaired runtime on the controller loop without probing system Git."""
        git = await asyncio.to_thread(resolve_vendored_git)
        if git is not None and not self._stopping:
            self.git = git
            self.start()
            return True
        return False

    def stop(self) -> None:
        global _checkpoint_service_active

        if self._bus is not None and self._subscription_id is not None:
            self._bus.unsubscribe(self._subscription_id)
        self._bus = None
        self._subscription_id = None
        self._sweep_stop.set()
        # Skip pending maintenance and give snapshots one shared shutdown budget.
        deadline = time.monotonic() + CHECKPOINT_DRAIN_SECONDS
        with self._admission:
            self._stopping = True
            self._latest.clear()
            for repo in self._scheduled.values():
                repo.interrupted.set()
            self._scheduled.clear()
        if not self._maintenance.drain(CHECKPOINT_DRAIN_SECONDS):
            with self._admission:
                abandoned, self._deferred = self._deferred, []
            for job, _, _ in abandoned:
                job.cancel()
        self._worker.drain(max(0, deadline - time.monotonic()))
        self._active_turns.clear()
        self._open_bus_turns.clear()
        self._pre_turn_jobs.clear()
        self._topic_pre_turn_jobs.clear()
        self._message_link_jobs.clear()
        _record_checkpoint_service_state(False)
        _checkpoint_service_active = None

    def _submit(self, session_id: str, fn: Callable[..., object], *args: Any) -> Future[None]:
        job: Future[None] = Future()
        with self._admission:
            self._latest[session_id] = job
            if repo := self._scheduled.pop(session_id, None):
                repo.interrupted.set()
            if self._maintaining == session_id:
                self._deferred.append((job, fn, args))
            else:
                self._worker.submit(self._run_job, session_id, job, fn, args, future=job)
        return job

    def _run_job(self, session_id: str, job: Future[None], fn: Callable[..., object], args: tuple[Any, ...]) -> None:
        # Only a successful page POST_TURN returns a repository to maintain.
        result = None
        try:
            result = fn(*args)
        finally:
            with self._admission:
                if self._latest.get(session_id) is job:
                    del self._latest[session_id]
                    if not self._stopping and isinstance(result, ShowGitRepository):
                        self._scheduled[session_id] = result
                        deadline = time.monotonic() + MAINTENANCE_QUIET_SECONDS
                        self._maintenance.submit(self._maintain, result, deadline)

    def _maintain(self, repo: ShowGitRepository, deadline: float, pack_only: bool = False) -> None:
        # Equal quiet intervals mean FIFO submission is already deadline order.
        # A cancelled slot wakes immediately; no per-page timers or loop waits.
        if repo.interrupted.wait(max(0, deadline - time.monotonic())):
            return
        session_id = repo.session_id
        with self._admission:
            if self._scheduled.get(session_id) is not repo:
                return
            self._maintaining = session_id
        repo.cleanup_tip = self._cleanup_tips.pop(session_id, None)
        try:
            repo.pack_loose_objects() if pack_only else repo.maintain()
        except _MaintenanceInterrupted:
            pass  # The next successful POST schedules a fresh attempt.
        except Exception:
            logger.exception("Show Page history maintenance failed for session=%s", session_id)
        finally:
            if repo.cleanup_tip:
                self._cleanup_tips[session_id] = repo.cleanup_tip
            # Restore original order before accepting new work for the same page.
            with self._admission:
                self._scheduled.pop(session_id, None)
                self._maintaining = None
                for pending, fn, args in self._deferred:
                    self._worker.submit(self._run_job, session_id, pending, fn, args, future=pending)
                self._deferred.clear()

    def _dormant_sweep_loop(self) -> None:
        if self._sweep_stop.wait(SHOW_GIT_SWEEP_INITIAL_DELAY_SECONDS):
            return
        while not self._sweep_stop.is_set():
            try:
                self._queue_dormant_pack()
            except Exception:
                logger.exception("Dormant Show Git sweep iteration failed")
            if self._sweep_stop.wait(SHOW_GIT_SWEEP_INTERVAL_SECONDS):
                return

    def _read_sweep_cursor(self) -> str | None:
        try:
            payload = json.loads(paths.get_show_git_maintenance_cursor_path().read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        cursor = payload.get("session_id") if isinstance(payload, dict) else None
        return cursor if isinstance(cursor, str) else None

    def _write_sweep_cursor(self, session_id: str) -> None:
        path = paths.get_show_git_maintenance_cursor_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, json.dumps({"version": 1, "session_id": session_id}, separators=(",", ":")) + "\n")

    @staticmethod
    def _dormant_gitdir(gitdir: Path, now: float) -> bool:
        # `git pack-refs` removes the loose main ref. Use packed-refs as the
        # last-change marker rather than silently excluding an otherwise idle
        # repository from the bounded sweep.
        for ref_path in (gitdir / "refs" / "heads" / "main", gitdir / "packed-refs"):
            try:
                return now - ref_path.stat().st_mtime >= SHOW_GIT_DORMANT_SECONDS
            except OSError:
                continue
        return False

    def _queue_dormant_pack(self) -> None:
        parent = paths.get_show_git_dir("ses_sweep").parent
        try:
            gitdirs = sorted(
                (path for path in parent.iterdir() if path.is_dir() and path.name.endswith(".git")),
                key=lambda path: path.name,
            )
        except OSError:
            return
        if not gitdirs:
            return
        names = [path.name[:-4] for path in gitdirs]
        cursor = self._read_sweep_cursor()
        start = (names.index(cursor) + 1) % len(names) if cursor in names else 0
        now = time.time()
        for offset in range(len(gitdirs)):
            path = gitdirs[(start + offset) % len(gitdirs)]
            session_id = path.name[:-4]
            if not _SESSION_ID_PATTERN.fullmatch(session_id) or not self._dormant_gitdir(path, now):
                continue
            repo = ShowGitRepository(session_id, self.git, gitdir=path)
            with self._admission:
                if (
                    self._stopping
                    or session_id in self._open_bus_turns
                    or session_id in self._latest
                    or session_id in self._scheduled
                    or self._maintaining == session_id
                ):
                    continue
                self._scheduled[session_id] = repo
            try:
                self._write_sweep_cursor(session_id)
                self._maintenance.submit(self._maintain, repo, time.monotonic(), True)
            except Exception:
                with self._admission:
                    if self._scheduled.get(session_id) is repo:
                        self._scheduled.pop(session_id, None)
                        repo.interrupted.set()
                logger.exception("Could not queue dormant Show Git maintenance for session=%s", session_id)
                return
            return

    @staticmethod
    def _turn_state(context: Any) -> dict[str, Any] | None:
        state = (getattr(context, "platform_specific", None) or {}).get(_TURN_STATE_KEY)
        return state if isinstance(state, dict) else None

    @staticmethod
    def _existing_session_id(controller: Any, context: Any) -> str | None:
        session_id = controller._session_id_from_context(context)
        if session_id:
            return session_id
        payload = getattr(context, "platform_specific", None) or {}
        base_session_id = str(payload.get("turn_base_session_id") or "").strip()
        finder = getattr(getattr(controller, "sessions", None), "find_session_for_anchor", None)
        if not base_session_id or not callable(finder):
            return None
        try:
            row = finder(controller._get_session_key(context), base_session_id)
        except Exception:
            logger.debug("Show checkpoint session lookup failed", exc_info=True)
            return None
        session_id = str(row.get("id") or "").strip() if row else ""
        if not session_id:
            return None
        updated = dict(payload)
        updated["agent_session_id"] = session_id
        context.platform_specific = updated
        return session_id

    def _queue_message_link(self, context: Any, session_id: str) -> bool:
        platform = str(getattr(context, "platform", None) or "").strip()
        message_id = str(getattr(context, "message_id", None) or "").strip()
        if not platform or platform == "avibe" or not message_id:
            return False
        from core.message_mirror import scope_id_for_context

        scope_id = scope_id_for_context(context)
        # Capture scalar inputs on the owning loop. The worker never receives or
        # mutates the live context, and never publishes bus lifecycle events.
        self._message_link_jobs[session_id] = self._submit(
            session_id, self._link_message, platform, message_id, session_id, scope_id
        )
        return True

    @staticmethod
    def _link_message(platform: str, message_id: str, session_id: str, scope_id: str | None = None) -> None:
        from core.message_mirror import link_inbound_message_session

        if not link_inbound_message_session(
            platform=platform, native_message_id=message_id, session_id=session_id, scope_id=scope_id
        ):
            # Terminal-only hooks may have no dispatch waiter. Log here as well
            # as keeping the failure on the Future consumed by turn-start waits.
            logger.error("Show checkpoint inbound message link failed for session=%s", session_id)
            raise RuntimeError("Show checkpoint inbound message link failed")

    def begin_turn(self, controller: Any, context: Any) -> None:
        """Publish checkpoint start from the shared backend execution boundary."""

        if self._bus is None:
            return
        state = self._turn_state(context)
        if state is None or state.get("ended"):
            state = {"start_observed": False, "ended": False}
        if state.get("start_observed"):
            return
        payload = dict(getattr(context, "platform_specific", None) or {})
        payload[_TURN_STATE_KEY] = state
        context.platform_specific = payload
        session_id = self._existing_session_id(controller, context)
        if not session_id:
            # A first-ever turn can bind its session only after backend dispatch.
            # Keep the state on the context so terminal delivery can lazily adopt
            # a workspace created during that turn.
            return
        # Our lifecycle queues the link before PRE_TURN. A path-owned start may
        # already be queued, but those durable Turns read their Delivery snapshot
        # in load_turn_checkpoint_context, independent of legacy IM backfill.
        owns_bus_lifecycle = session_id not in self._open_bus_turns
        state = {
            **state,
            "start_observed": True,
            "start_session_id": session_id,
            "owns_bus_lifecycle": owns_bus_lifecycle,
            "message_link_scheduled": self._queue_message_link(context, session_id),
        }
        payload = dict(context.platform_specific or {})
        payload[_TURN_STATE_KEY] = state
        context.platform_specific = payload
        # Workbench and /internal/dispatch may already have published their UI
        # lifecycle before backend execution reached this shared boundary.
        if owns_bus_lifecycle:
            turn_id = str(payload.get("turn_token") or "").strip()
            event = {"session_id": session_id}
            if turn_id:
                event["turn_id"] = turn_id
            self._bus.publish("turn.start", event)

    def end_turn(self, context: Any) -> None:
        """Publish checkpoint end from the shared terminal-result boundary."""

        state = self._turn_state(context)
        if self._bus is None or state is None or state.get("ended"):
            return
        payload = dict(getattr(context, "platform_specific", None) or {})
        session_id = str(payload.get("agent_session_id") or state.get("start_session_id") or "").strip()
        message_link_scheduled = bool(state.get("message_link_scheduled"))
        if session_id and not message_link_scheduled:
            message_link_scheduled = self._queue_message_link(context, session_id)
        payload[_TURN_STATE_KEY] = {**state, "ended": True, "message_link_scheduled": message_link_scheduled}
        # A terminal-only link is still ordered ahead of the POST_TURN read and
        # logs exhausted failure on the worker even when no start waiter exists.
        self._message_link_jobs.pop(session_id, None)
        context.platform_specific = payload
        if session_id and (not state.get("start_observed") or state.get("owns_bus_lifecycle")):
            turn_id = str(payload.get("turn_token") or "").strip()
            event = {"session_id": session_id}
            if turn_id:
                event["turn_id"] = turn_id
            self._bus.publish("turn.end", event)

    async def wait_for_turn_start(self, session_id: str) -> bool:
        """Wait for this Session's link and PRE_TURN snapshot off the loop.

        False reports an exhausted link; legacy inbound remains best-effort and
        must not prevent backend dispatch. Stop lands the link write, but keeps
        the existing cancellable wait for git (whose worker continues in order).
        """
        from core.runtime_work import answer_caught_cancellation, land_step

        link = self._message_link_jobs.get(session_id)
        job = self._pre_turn_jobs.get(session_id)
        linked = True
        try:
            if link is not None:
                step, cancelled = await land_step(asyncio.wrap_future(link))
                if cancelled:
                    answer_caught_cancellation(step)
                if step.exception() is not None:
                    logger.error(
                        "Show checkpoint turn-start work failed for session=%s", session_id, exc_info=step.exception()
                    )
                    linked = False
            if job is not None:
                # Stop may leave git running, but must not cancel the snapshot
                # against which the ordered POST_TURN checkpoint is compared.
                await asyncio.shield(asyncio.wrap_future(job))
                for kept in self._topic_pre_turn_jobs.pop(session_id, ()):
                    await asyncio.shield(asyncio.wrap_future(kept))
            return linked
        finally:
            if job is not None and self._pre_turn_jobs.get(session_id) is job:
                del self._pre_turn_jobs[session_id]
            if link is not None and self._message_link_jobs.get(session_id) is link:
                del self._message_link_jobs[session_id]

    def _handle_event(self, event_type: str, data: Any) -> None:
        if event_type not in {"turn.start", "turn.end"} or not isinstance(data, dict):
            return
        session_id = str(data.get("session_id") or "").strip()
        if not _SESSION_ID_PATTERN.fullmatch(session_id):
            return
        if event_type == "turn.start":
            self._open_bus_turns.add(session_id)
        else:
            self._open_bus_turns.discard(session_id)
        turn_id = str(data.get("turn_id") or "").strip() or None
        if (
            event_type == "turn.start"
            and not _show_checkpoint_source_exists(session_id)
        ):
            # A first path-owned lifecycle event can precede workspace creation.
            # Avoid queuing a PRE_TURN job that would observe files created later
            # in the same turn; content enumeration remains worker-only.
            return
        if event_type == "turn.start":
            started_at = datetime.now(timezone.utc).isoformat()
            self._pre_turn_jobs[session_id] = self._submit(
                session_id, self._checkpoint_turn_start, session_id, turn_id, started_at
            )
        else:
            self._submit(session_id, self._checkpoint_turn_end, session_id, turn_id)

    def _checkpoint_turn_start(self, session_id: str, turn_id: str | None, started_at: str) -> None:
        try:
            context = (
                load_turn_checkpoint_context(session_id, turn_id=turn_id)
                if turn_id
                else load_turn_checkpoint_context(session_id)
            )
            changed = tuple(page for page in _topic_pages(session_id) if _changed_since_saved(page))
            self._active_turns[session_id] = _ActiveTurnCheckpoint(
                context=context,
                started_at=started_at,
                turn_id=turn_id or context.turn_id,
                topic_pages=changed,
            )
            self._topic_pre_turn_jobs[session_id] = self._save_topic_pages(changed, PRE_TURN, run_id=context.run_id)
            self._checkpoint_bot_directory(session_id, PRE_TURN, run_id=context.run_id)
            if _show_workspace_is_checkpointable(session_id):
                self._repository(session_id).checkpoint(PRE_TURN, run_id=context.run_id)
        except Exception:
            logger.exception("Show Page checkpoint failed at turn.start for session=%s", session_id)

    def _checkpoint_turn_end(self, session_id: str, turn_id: str | None) -> ShowGitRepository | None:
        try:
            active = self._active_turns.pop(session_id, None)
            if active is None and not _show_checkpoint_source_exists(session_id):
                return None
            if active is None:
                context = (
                    load_turn_checkpoint_context(session_id, turn_id=turn_id)
                    if turn_id
                    else load_turn_checkpoint_context(session_id)
                )
                start_context = TurnCheckpointContext()
            else:
                start_context = active.context
                context = (
                    TurnCheckpointContext()
                    if start_context.message_id is not None
                    else load_turn_checkpoint_context(
                        session_id,
                        turn_id=active.turn_id,
                    )
                    if active.turn_id
                    else load_turn_checkpoint_context(
                        session_id,
                        after=active.started_at,
                    )
                )
            run_id = start_context.run_id or context.run_id
            message = start_context.message if start_context.message_id is not None else context.message
            saved = active.topic_pages if active else ()
            changed = [page for page in _topic_pages(session_id) if page in saved or _changed_since_saved(page)]
            self._save_topic_pages(changed, POST_TURN, message=message, run_id=run_id)
            self._checkpoint_bot_directory(session_id, POST_TURN, message=message, run_id=run_id)
            if _show_workspace_is_checkpointable(session_id):
                repo = self._repository(session_id)
                repo.checkpoint(POST_TURN, message=message, run_id=run_id)
                return repo
        except Exception:
            logger.exception("Show Page checkpoint failed at turn.end for session=%s", session_id)
        return None

    def _save_topic_pages(self, pages: Iterable[str], checkpoint: str, **commit: Any) -> list[Future[None]]:
        """Each as a job of its own page, so that it is in order with the page's maintenance."""
        return [self._submit(page, self._save_topic_page, page, checkpoint, commit) for page in pages]

    def _save_topic_page(self, page: str, checkpoint: str, commit: dict[str, Any]) -> ShowGitRepository | None:
        try:
            repo, began = self._repository(page), time.time_ns()
            repo.checkpoint(checkpoint, **commit)
            saved = repo.gitdir / TOPIC_PAGE_SAVED
            saved.touch()
            os.utime(saved, ns=(began, began))
            return repo if checkpoint == POST_TURN else None
        except Exception:
            logger.exception("Show Page checkpoint failed at %s for the topic page %s", checkpoint, page)
            return None

    def _checkpoint_bot_directory(
        self, session_id: str, checkpoint: str, *, message: str = "", run_id: str | None = None
    ) -> None:
        """Commit a Bot Session's directory; a failure here never blocks the Show Page checkpoint."""
        from core.bot_git import BotGitRepository
        from core.bots import bot_directory

        handle = _bot_handle_for_checkpoint(session_id)
        directory = bot_directory(handle) if handle is not None else None
        if directory is None or not directory.is_dir() or handle is None or not isinstance(self.git, ResolvedGit):
            return
        try:
            BotGitRepository(handle, directory, self.git).checkpoint(
                checkpoint, session_id=session_id, message=message, run_id=run_id
            )
        except Exception:
            logger.exception("Bot directory checkpoint failed at %s for session=%s", checkpoint, session_id)

    def _repository(self, session_id: str) -> ShowGitRepository:
        if not isinstance(self.git, ResolvedGit):
            raise ShowGitError("Git is unavailable")
        return ShowGitRepository(session_id, self.git)
