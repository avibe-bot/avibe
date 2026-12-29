"""The files of a letter where they lie on this computer (mail contract, part F, 12 and 13): opened once, summed once, and read again only to be sealed.

A large file is not copied. It stays where it is until the letter has gone, and whatever is sealed later is compared with what was summed now.
"""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path

from config import paths
from core import mail_files
from core.folder_health import read_folder_sync
from core.mail import MailError
from core.mail_enclosed import sum43
from vibe.mail_pieces import LARGEST, PIECE

_CHUNK = 1 << 20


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
    closed = [home, user / ".avibe", paths.get_state_dir(), user / ".avault", user / ".config" / "avault", *(os.environ.get(name) for name in ("AVAULT_HOME", "AVAULT_STORE_DIR"))]
    free = [home / "tmp", home / "screenshots", paths.get_bots_dir(), paths.get_show_pages_dir(), paths.get_attachments_dir(), mail_files.root()]
    found = {}
    for folder, goes in [*((each, False) for each in closed if each), *((each, True) for each in free)]:
        try:
            info = os.stat(folder)
        except OSError:
            continue
        found[info.st_dev, info.st_ino] = goes and found.get((info.st_dev, info.st_ino), True)
    return found


def _goes(real: str) -> bool:
    """The nearest of those folders decides. In none of them: it goes."""
    own = _own_folders()
    for folder in Path(real).parents:
        info = os.stat(folder)
        if (info.st_dev, info.st_ino) in own:
            return own[info.st_dev, info.st_ino]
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


def _opened(path: str) -> int:
    """A folder that does not answer (a Mac asks its user first, a disk is gone) holds nobody up."""
    try:
        return read_folder_sync(Path(path).parent, partial(_open, path), abandon=os.close)
    except (OSError, ValueError) as exc:
        if isinstance(exc, MailError):
            raise
        raise MailError("no_such_file", name=os.path.basename(path)) from None


def take(path: str, room: int = LARGEST) -> Source:
    """Its length and its sums, from one reading. ``room``: how many bytes the letter still has."""
    opened = _opened(path)
    try:
        before, whole, sums, size = os.fstat(opened), sha256(), [], 0
        if before.st_size > room:
            raise MailError("files_too_large", limit=LARGEST)
        with open(opened, "rb", closefd=False, buffering=0) as file:
            while True:
                piece, length = sha256(), 0
                while length < PIECE and (data := file.read(min(_CHUNK, PIECE - length))):
                    piece.update(data)
                    whole.update(data)
                    length += len(data)
                if length or not sums:
                    sums.append(sum43(piece.digest()))
                size += length
                if length < PIECE or size > room:
                    break
        after = os.fstat(opened)
        if size != before.st_size or (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            raise MailError("file_changed", name=os.path.basename(path))  # Somebody still writes it.
        return Source(os.path.abspath(path), size, sum43(whole.digest()), tuple(sums))
    except OSError:
        raise MailError("no_such_file", name=os.path.basename(path)) from None
    finally:
        os.close(opened)


def read(source: Source, place: int) -> bytes:
    """One piece, and only if it is the one that was summed. ``MailError("file_changed")``: then nothing of this letter goes."""
    opened = _opened(source.path)
    try:
        with open(opened, "rb", closefd=False, buffering=0) as file:
            file.seek(place * PIECE)
            parts, left = [], min(PIECE, source.size - place * PIECE)
            while left and (data := file.read(min(_CHUNK, left))):
                parts.append(data)
                left -= len(data)
        found = b"".join(parts)
        if os.fstat(opened).st_size != source.size or sum43(sha256(found).digest()) != source.sums[place]:
            raise MailError("file_changed", name=os.path.basename(source.path))
        return found
    except OSError:
        raise MailError("no_such_file", name=os.path.basename(source.path)) from None
    finally:
        os.close(opened)
