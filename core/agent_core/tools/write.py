"""The ``write`` tool (C-7 section 3).

Ported from Pi ``packages/coding-agent/src/core/tools/write.ts`` (MIT, Copyright
(c) 2025 Mario Zechner); the description and result text are Pi's.
"""

from __future__ import annotations

import contextlib
import hashlib
import errno
import os
import secrets
import stat
from dataclasses import dataclass
from typing import Any, Generator, Mapping, Optional

from core.folder_health import FolderTimeout
from core.live_database_files import LiveDatabaseRead, require_non_database_file
from core.agent_core.tools.args import ToolInputError, error_result, str_arg, text_result
from core.agent_core.tools.base import ToolContext, ToolResult, ToolSpec
from core.agent_core.tools import windows_files
from core.agent_core.tools.paths import (
    KIND_REASON,
    NotRegularFile,
    database_refusal,
    Mutation,
    os_reason,
    resolve_to_cwd,
    target_kind,
)

_WINDOWS = os.name == "nt"

WRITE_DESCRIPTION = (
    "Write content to a file. Creates the file if it doesn't exist, overwrites if it does. Automatically creates "
    "parent directories."
)

WRITE_SCHEMA: Mapping[str, Any] = {
    "type": "object",
    "required": ["path", "content"],
    "properties": {
        "path": {"type": "string", "description": "Path to the file to write (relative or absolute)"},
        "content": {"type": "string", "description": "Content to write to the file"},
    },
}


class WriteTool:
    def __init__(self) -> None:
        self._spec = ToolSpec(name="write", description=WRITE_DESCRIPTION, input_schema=WRITE_SCHEMA)

    @property
    def spec(self) -> ToolSpec:
        return self._spec

    async def execute(self, arguments: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            path = str_arg(arguments, "path")
            content = str_arg(arguments, "content")
            absolute = resolve_to_cwd(path, ctx.cwd)
        except ToolInputError as exc:
            return error_result(str(exc))
        mutation = Mutation(os.path.dirname(absolute))

        def write():
            if ctx.cancel.cancelled:
                return error_result("Operation aborted")
            try:
                refusal = _prepare_target(absolute, mutation)
                if refusal:
                    return error_result(f"Cannot write {path}: {refusal}.")
                if ctx.cancel.cancelled:
                    return error_result("Operation aborted")
                yield from mutation.chunks("tool_write_io", write_bytes(absolute, content.encode("utf-8"), mutation=mutation))
            except LiveDatabaseRead as exc:
                return error_result(database_refusal(exc, 'edit', path))
            except NotReplaceable:
                return error_result(
                    f"Cannot write {path}: its directory is not writable, so the file cannot be replaced safely."
                )
            except FileChanged:
                return error_result(f"Cannot write {path}: it changed while it was being written; write it again.")
            except NotRegularFile as exc:
                return error_result(f"Cannot write {path}: {KIND_REASON[exc.kind]}.")
            except FolderTimeout:
                raise
            except OSError as exc:
                return error_result(f"Cannot write {path}: {os_reason(exc)}.")
            return text_result(f"Successfully wrote to {path}", details={"file_write": write_receipt(absolute, content)})

        return await mutation.run(absolute, path, write)


def write_receipt(path: str, data: bytes | str) -> dict[str, str]:
    """Evidence for this exact successful write, not a later reread somebody else may have changed."""
    return {"path": path, "revision": hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()}


def _prepare_target(absolute: str, mutation: Mutation) -> Optional[str]:
    """Why ``write`` will not replace what ``absolute`` names, or ``None`` once it may.

    The target is what the path names after symlinks: only a writable regular file is replaced; a
    missing target gets its parent directories (also behind a dangling symlink); anything else
    (a directory, FIFO, socket, device, or a file this user cannot write) is left as it is.
    """
    require_non_database_file(absolute)
    target = os.path.realpath(absolute)
    try:
        kind = target_kind(target)
    except FileNotFoundError:
        mutation.check()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        return None
    if kind != "regular":
        return KIND_REASON[kind]
    # A rename checks the directory, not the file, so a read-only file must be refused here.
    if not may_write(target):
        return "permission denied"
    return None


def may_write(path: str) -> bool:
    """Whether this user may write the existing file ``path``: by its mode on POSIX, and on Windows by its
    ACL, which ``os.access`` does not consult there (it sees only the read-only bit)."""
    return windows_files.may_write(path) if _WINDOWS else os.access(path, os.W_OK)


class FileChanged(Exception):
    """The file is no longer the one a read-modify-write read; nothing was written."""


class NotReplaceable(Exception):
    """An existing file in a directory no temp file can be created in; nothing was written.

    Writing it in place could leave it half-written (ENOSPC, a quota), so it is refused.
    """


@dataclass(frozen=True)
class FileIdentity:
    """The file a read-modify-write read, so its result is published only over that same file."""

    path: str  # the realpath that was read
    dev: int
    ino: int
    size: int
    mtime_ns: int
    # Changes on every write and metadata change, and cannot be set back like mtime (rsync -t, tar).
    ctime_ns: int

    @classmethod
    def of(cls, path: str, fd: int) -> "FileIdentity":
        """The identity of the open file ``fd``, which ``path`` names.

        Windows' ``stat`` does not report a change time on every Python (3.10 and 3.11 give the creation time
        as ``st_ctime``), so there it is read from the file itself.
        """
        st = os.fstat(fd)
        ctime_ns = windows_files.change_time_ns(fd) if _WINDOWS else st.st_ctime_ns
        return cls(path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, ctime_ns)

    def matches(self, path: str, st: os.stat_result) -> bool:
        """Whether ``path``, as ``stat`` saw it, is still this file; on Windows it is opened (for its attributes
        alone) to read its change time."""
        if not _WINDOWS:
            return FileIdentity(path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns) == self
        fd = windows_files.open_attributes(path)
        try:
            return FileIdentity.of(path, fd) == self
        finally:
            os.close(fd)


def _check_publishable(path: str, target: str, expected: Optional[FileIdentity]) -> Optional[os.stat_result]:
    """Right before publication: ``path`` still names ``target``, which is absent or a writable regular file
    (for a read-modify-write, the one that was read). Returns its ``stat``, ``None`` when it is absent."""
    current = os.path.realpath(path)
    if current != target:
        raise FileChanged()
    require_non_database_file(current)
    try:
        st = os.stat(current)
    except FileNotFoundError:
        if expected is not None:
            raise FileChanged() from None
        return None
    if not stat.S_ISREG(st.st_mode):
        raise NotRegularFile("directory" if stat.S_ISDIR(st.st_mode) else "other")
    if not may_write(current):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), current)
    if expected is not None and not expected.matches(current, st):
        raise FileChanged()
    return st


def write_bytes(path: str, data: bytes, expected: Optional[FileIdentity] = None, *, mutation: Mutation) -> Generator[None, None, None]:
    """Create or replace ``path`` only once ``data`` is completely on disk (C-7 tools.md section 3).

    The temp file sits beside the real target (through symlinks). Replacing a file, it is private while it
    receives the new contents (0600, or an owner-only DACL on Windows); a new file's temp is created with the
    umask default it keeps, so the process umask is never read or changed.

    - A new file is the temp file, renamed into place: a failed write (a full disk, a quota) leaves its
      absence as it was.
    - On POSIX an existing file is replaced the same way: the temp file takes its mode once the contents are
      fsynced, and ``os.replace`` puts it in place, so a failed write leaves the original as it was.
    - On Windows an existing file is rewritten in place (``_rewrite``), so it stays the same file object; the
      temp file only shows the volume has room. A crash in the middle of the rewrite can leave it partly
      written.

    An existing file whose directory does not let a temp file be created is refused
    (``NotReplaceable``) rather than written without the temp file.

    Right before publication, the path must still name the same target, which must be absent or a
    writable regular file, as ``write`` first classified it; with ``expected``, it must also be the very
    file that was read. So a file swapped for a FIFO, a directory, or a read-only file, or a path
    retargeted to another file, is never written behind the result's back. POSIX has no
    compare-and-rename, so a change between that check and the rename is not seen.
    """
    target = os.path.realpath(path)
    try:
        original = os.stat(target)
        mode: Optional[int] = stat.S_IMODE(original.st_mode)
    except FileNotFoundError:
        original = mode = None
    # Short and not derived from the target's name, which may already be at NAME_MAX.
    tmp = os.path.join(os.path.dirname(target), f".avibe-{secrets.token_hex(6)}.tmp")
    try:
        if _WINDOWS and mode is not None:
            fd = windows_files.create_private(tmp)
        else:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            fd = os.open(tmp, flags, 0o600 if mode is not None else 0o666)
    except PermissionError:
        if mode is None:
            raise
        raise NotReplaceable() from None
    try:
        with os.fdopen(fd, "wb") as handle:
            view = memoryview(data)
            while view:
                view = view[handle.write(view[:1024 * 1024]):]
                if view:
                    yield
            handle.flush()
            yield
            mutation.begin_flush()
            os.fsync(handle.fileno())
            mutation.end_flush()
            if mode is not None and not _WINDOWS:
                os.fchmod(handle.fileno(), mode)
        current = _check_publishable(path, target, expected)
        if original is None or current is None:
            if original is not current:
                raise FileChanged()
        elif (not os.path.samestat(original, current) or original.st_size != current.st_size
              or original.st_mtime_ns != current.st_mtime_ns or original.st_ctime_ns != current.st_ctime_ns):
            raise FileChanged()
        if _WINDOWS and current is not None:
            os.unlink(tmp)  # it showed the volume has room
            _rewrite(path, target, expected, data, mutation)
        else:
            mutation.publish()
            os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def _rewrite(path: str, target: str, expected: Optional[FileIdentity], data: bytes, mutation: Mutation) -> None:
    """Rewrite the existing Windows file ``target`` through its own file object: from the start, then cut to length.

    The open does not follow a link, and no other program can write, rename, or delete the file while it is
    held. With it held, the publication checks are made again against it, so the write lands only in the file
    that passed them, whatever the path named between the first check and the open.
    """
    fd = windows_files.open_for_rewriting(target)
    if fd is None:  # the name is a link now
        raise FileChanged()
    try:
        held = FileIdentity.of(target, fd)
        if (expected is not None and held != expected) or _check_publishable(path, target, held) is None:
            raise FileChanged()
        view = memoryview(data)
        mutation.publish()
        while view:
            view = view[os.write(fd, view) :]
        os.ftruncate(fd, len(data))
        # Windows can wait for writeback on the final close as well.
        # It shares the sync deadline, never a second allowance.
        mutation.begin_flush()
        os.fsync(fd)
    finally:
        os.close(fd)
    mutation.end_flush()
