"""What came with ordinary mail, as private files beside the database: one directory for each letter.

A directory without a letter goes with the next sweep, whatever removed the letter. Nothing here
opens, unpacks or runs a file; whose it is and what it says is told where the letter is shown.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import time
import unicodedata
from pathlib import Path

from sqlalchemy import select

from config import paths
from core.private_fs import ensure_private_directory
from storage.models import mail_letters as letters

SHOWN = 16 * 1024  # Bytes of a letter's text that a partner is shown at once. The rest is one of its files.
_GRACE = 3600
_TAKEN = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?\Z", re.I)  # Names of devices on Windows.
_UNSEEN = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
logger = logging.getLogger(__name__)


def root() -> Path:
    return paths.get_state_dir() / "mail" / "files"


def _name(wanted: str, used: set[str]) -> str:
    """One plain file name, whatever a stranger wrote. Never a path, hidden, an option, or the same twice."""
    kept = "".join("_" if ch in '<>:"/\\|?*' or unicodedata.category(ch) in _UNSEEN else ch for ch in unicodedata.normalize("NFC", wanted))
    kept = kept.strip(" .-~").encode()[:100].decode(errors="ignore").strip(" .-~")
    if not kept or _TAKEN.match(kept):
        kept = f"file_{kept}".rstrip("_")
    stem, dot, end = kept.rpartition(".")
    stem, end = (stem, dot + end) if stem else (kept, "")
    name, n = kept, 1
    while name.casefold() in used:
        n += 1
        name = f"{stem}-{n}{end}"
    used.add(name.casefold())
    return name


def save(uid: str, files, text: str) -> tuple[list[dict], str | None]:
    """What the letter's row says about its files, and where its whole text is if it is a long one."""
    long = len(text.encode()) > SHOWN
    if not files and not long:
        return [], None
    folder = root() / uid
    ensure_private_directory(root())
    ensure_private_directory(folder)
    used: set[str] = set()

    def write(name: str, data: bytes) -> str:
        while True:
            path = folder / _name(name, used)
            try:
                out = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                break
            except FileExistsError:
                pass  # This disk takes two spellings for one name. The next one has a number.
        with open(out, "wb") as file:
            file.write(data)
        return str(path)

    whole = write("letter.txt", text.encode()) if long else None
    return [dict(name=f.name or "file", type=f.type, size=len(f.data), path=write(f.name, f.data)) for f in files], whole


def sweep(engine) -> None:
    """Hourly, outside every lock of the exchange."""
    try:
        old = time.time() - _GRACE
        with os.scandir(root()) as entries:
            names = [e.name for e in entries if e.is_dir(follow_symlinks=False) and e.stat(follow_symlinks=False).st_mtime < old]
    except OSError:
        return
    for start in range(0, len(names), 500):
        some = names[start:start + 500]
        with engine.connect() as conn:
            there = set(conn.scalars(select(letters.c.id).where(letters.c.id.in_(some))))
        for name in set(some) - there:
            shutil.rmtree(root() / name, ignore_errors=True)
            if (root() / name).exists():
                logger.warning("The files of a deleted letter could not be removed yet")
