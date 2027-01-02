"""The files of a letter where they lie on this computer (mail contract, part F, 12 and 13): opened once, summed once, and read again only to be sealed.

A large file is not copied, and never held as a whole. It stays where it is until the letter has gone, and whatever is sealed later is compared with what was summed now.
"""
from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import TypeVar

from config import paths
from core import mail_files
from core.folder_health import read_folder_sync
from core.mail import MailError
from core.mail_enclosed import sum43
from vibe.mail_pieces import LARGEST, PIECE

_T = TypeVar("_T")
_SECONDS = 30.0  # For one piece of 16 MiB: a stick or a disk in the network is slow, but it answers.


@dataclass(frozen=True)
class Source:
    path: str
    size: int
    sha256: str
    sums: tuple[str, ...]  # Of each piece, in their order.


def _own_folders() -> dict[tuple[int, int], bool]:
    """Avibe's own data and the Vault's go nowhere. What a partner works with goes, though it lies in Avibe's folder too: the partners' own folders, pages,
    what its user has put into the chat, and files of other letters. By what they are on the disk and not by their names: those can be written in two ways."""
    home, user = paths.get_vibe_remote_dir(), Path.home()
    closed = [home, user / ".avibe", user / ".vibe_remote", paths.get_state_dir(), user / ".avault", user / ".config" / "avault", *(os.environ.get(name) for name in ("AVAULT_HOME", "AVAULT_STORE_DIR"))]
    free = [home / "tmp", home / "screenshots", paths.get_bots_dir(), paths.get_show_pages_dir(), paths.get_attachments_dir(), mail_files.root()]
    found = {}
    for folder, goes in [*((each, False) for each in closed if each), *((each, True) for each in free)]:
        try:
            info = os.stat(folder)
        except OSError:
            continue
        found[info.st_dev, info.st_ino] = goes and found.get((info.st_dev, info.st_ino), True)
    return found


def _a_copy(folder: Path) -> bool:
    """A backup of Avibe's data, or a home that was moved, wherever it lies: its database and its settings under one folder."""
    return any((folder / each).is_file() for each in ("vibe.sqlite", "state/vibe.sqlite")) and any(
        (folder / each).is_file() for each in ("config/config.json", "creds/config/config.json", "config.json"))


def _our_database(real: str) -> bool:
    """A copy of Avibe's database under any name, known by what is in it: every chat and the Vault's entries. A partner makes one to look something up."""
    with open(real, "rb") as file:
        if file.read(16) != b"SQLite format 3\0":
            return False
    try:
        with closing(sqlite3.connect(Path(real).as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
            return conn.execute("""SELECT 1 FROM sqlite_master WHERE type='table' AND
                name IN ('vault_secrets','archived_sessions','archived_chunks') LIMIT 1""").fetchone() is not None
    except sqlite3.Error:  # Broken, or sealed by somebody: nothing that we could name.
        return False


def _goes(real: str) -> bool:
    """The nearest of those folders decides. In none of them: it goes, unless it is of a copy of them. This keeps a mistake from happening and no more: whoever
    wants to can copy a file to somewhere else first."""
    if os.path.basename(real).startswith("vibe.sqlite") or _our_database(real):
        return False
    own = _own_folders()
    for folder in Path(real).parents:
        info = os.stat(folder)
        if (info.st_dev, info.st_ino) in own:
            return own[info.st_dev, info.st_ino]
        if _a_copy(folder):
            return False
    return True


def _open(path: str) -> int:
    """An ordinary file and nothing else. What is asked is what was opened, not what stood there a moment ago."""
    real = os.path.realpath(path)
    opened = os.open(real, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(opened)
        if not stat.S_ISREG(info.st_mode) or os.path.realpath(real) != real or not os.path.samestat(os.stat(real), info):
            raise OSError
        if not _goes(real):
            raise MailError("file_is_ours", name=os.path.basename(path))
        return opened
    except BaseException:
        os.close(opened)
        raise


def _length(path: str) -> int:
    opened = _open(path)
    try:
        return os.fstat(opened).st_size
    finally:
        os.close(opened)


def _piece(path: str, place: int) -> tuple[tuple[int, ...], bytes]:
    opened = _open(path)
    try:
        with open(opened, "rb", closefd=False, buffering=0) as file:
            file.seek(place * PIECE)
            parts, left = [], PIECE
            while left and (data := file.read(left)):
                parts.append(data)
                left -= len(data)
        info = os.fstat(opened)
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns), b"".join(parts)
    finally:
        os.close(opened)


def small(path: str, limit: int) -> bytes:
    """At most so much of a file, for an ordinary mail: the same question to the same file, and it is not held up either."""
    def whole() -> bytes:
        with open(_open(path), "rb") as file:
            return file.read(limit)

    return read_folder_sync(Path(path).parent, whole)


def _bounded(path: str, ask: Callable[[], _T]) -> _T:
    """A folder that does not answer (a Mac asks its user first, a disk is gone) holds nobody up: opened, read and closed by the one that may be left behind there."""
    try:
        return read_folder_sync(Path(path).parent, ask, timeout=_SECONDS)
    except MailError:
        raise
    except (OSError, ValueError):
        raise MailError("no_such_file", name=os.path.basename(path)) from None


def take(path: str, room: int = LARGEST) -> Source:
    """Its length and its sums, piece by piece. ``room``: how many bytes the letter still has."""
    mark, whole, sums, size = None, sha256(), [], 0
    while mark is None or size < mark[2]:
        now, data = _bounded(path, partial(_piece, path, len(sums)))
        if now[2] > room:
            raise MailError("files_too_large", limit=LARGEST)
        if mark not in (None, now) or len(data) != min(PIECE, now[2] - size):
            raise MailError("file_changed", name=os.path.basename(path))  # Somebody still writes it.
        mark = now
        whole.update(data)
        sums.append(sum43(sha256(data).digest()))
        size += len(data)
    return Source(os.path.abspath(path), size, sum43(whole.digest()), tuple(sums))


def look(source: Source) -> None:
    """Whether it may go, and is still as long as when it was summed. Not a byte of it is read: each piece is compared when it goes, and a hundred files on a slow
    stick would take longer than the partner's call may."""
    if _bounded(source.path, partial(_length, source.path)) != source.size:
        raise MailError("file_changed", name=os.path.basename(source.path))


def read(source: Source, place: int) -> bytes:
    """One piece, and only if it is the one that was summed. ``MailError("file_changed")``: then nothing of this letter goes."""
    now, data = _bounded(source.path, partial(_piece, source.path, place))
    if now[2] != source.size or sum43(sha256(data).digest()) != source.sums[place]:
        raise MailError("file_changed", name=os.path.basename(source.path))
    return data
