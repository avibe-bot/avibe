"""What came with ordinary mail, as private files beside the database: one directory for each letter.

A directory without a letter goes with the next sweep, whatever removed the letter. Nothing here
unpacks, decodes or runs a file; whose it is and what it says is told where the letter is shown.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import re
import shutil
import struct
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import select

from config import paths
from core.mail import MailError
from core.mail_html import clean
from core.private_fs import ensure_private_directory
from storage.models import mail_friend_work as work, mail_letters as letters, mail_outbox as outbox

SHOWN = 16 * 1024  # Bytes of a letter's text that a partner is shown at once. The rest is one of its files.
PIXELS = 50_000_000  # The largest a phone takes itself. A page can die of a larger one, so that is a file like any other.
_GRACE = 3600
_FILE = re.compile(r"letter_([0-9A-Z]{26})_([0-9]{1,2})")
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


def outgoing_name(wanted: str) -> str:
    """As avibe.bot takes it and somebody else will read it: one plain name of at most a hundred bytes, with its ending. The rules are
    those of its lib/mail/outgoing/letter.ts, and `tests/fixtures/mail_sending_names.json` is what both sides are held to. Asked about its own
    answer it gives the same one."""
    seen = "".join("_" if unicodedata.category(ch) == "Cc" and not ch.isspace() else ch for ch in unicodedata.normalize("NFC", wanted))
    seen = "".join(ch for ch in clean(seen) if unicodedata.category(ch) not in ("Cf", "Cs")).replace("=?", "=_")
    kept = " ".join(seen.split())
    stem, dot, end = kept.rpartition(".")
    if len(kept.encode()) > 100 and stem and len(end.encode()) < 20:
        kept = stem.encode()[:99 - len(end.encode())].decode(errors="ignore").rstrip() + dot + end
    name = _name(kept, set())
    return name if name == wanted else outgoing_name(name)


@contextmanager
def copying():
    """Around whatever is written beside a letter before it is one. That it could not be is a clear no: nothing has gone, and the partner hears what stood in the way."""
    try:
        yield
    except OSError as exc:
        raise MailError("no_room_here" if exc.errno in (errno.ENOSPC, errno.EDQUOT) else "not_copied") from exc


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


def join(uid: str, wanted: str, whole: Path) -> Path:
    """A file that came later gets its name among the others of the letter, and never the place of one of them."""
    used = {there.name.casefold() for there in whole.parent.iterdir()}
    while True:
        place = whole.with_name(_name(wanted, used))
        try:
            os.close(os.open(place, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            break
        except FileExistsError:
            pass  # This disk takes two spellings for one name. The next one has a number.
    os.replace(whole, place)
    return place


def named(token: str) -> tuple[str, int] | None:
    """The letter and the place among its files, if this is the name of such a file on a page. It opens nothing by itself."""
    found = _FILE.fullmatch(token)
    return (found[1], int(found[2])) if found else None


def place(uid: str, file: dict) -> Path:
    """Always in the letter's own directory, whatever its row says."""
    return root().resolve() / uid / Path(file["path"]).name


def shown(uid: str, n: int, file: dict) -> dict:
    """What a page may know of one file. Without `id` it is no longer there."""
    facts = dict(name=file["name"], size=file["size"])
    try:
        with open(place(uid, file), "rb") as data:
            facts["id"], seen = f"letter_{uid}_{n}", picture(data)
    except OSError:
        return facts
    return facts | dict(width=seen[1], height=seen[2]) if seen else facts


def picture(data) -> tuple[str, int, int] | None:
    """Type, width and height by the picture's own first bytes, never by what the mail calls it. Decodes nothing."""
    head = data.read(30)
    if len(head) < 30:
        return None  # No picture is that short, and nothing below has to ask again.
    try:
        if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
            kind, size = "image/png", struct.unpack_from(">II", head, 16)
        elif head[:6] in (b"GIF87a", b"GIF89a"):
            kind, size = "image/gif", _gif(data, head)
        elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            kind, size = "image/webp", _webp(head)
        elif head[:3] == b"\xff\xd8\xff":
            kind, size = "image/jpeg", _jpeg(data)
        else:
            return None
    except struct.error:
        return None
    return (kind, *size) if size and 0 < size[0] * size[1] <= PIXELS else None


def _gif(data, head: bytes):
    """The screen, or the first picture on it where that is larger: decoders make the screen fit."""
    wide, high, flags = struct.unpack_from("<HHB", head, 6)
    data.seek(13 + (6 << (flags & 7) if flags & 0x80 else 0))
    inside = False
    for _ in range(1000):  # Each step is one block. What stands before the picture is a few notes.
        step = data.read(1)
        if inside and step:
            inside = step != b"\0"
            data.seek(step[0], os.SEEK_CUR)
        elif step == b"!":
            inside = bool(data.read(1))
        elif step == b",":
            left, top, width, height = struct.unpack("<HHHH", data.read(8))
            return max(wide, left + width), max(high, top + height)
        else:
            return None
    return None


def _webp(head: bytes):
    if head[12:16] == b"VP8X":
        return tuple(int.from_bytes(head[at:at + 3], "little") + 1 for at in (24, 27))
    if head[12:16] == b"VP8L" and head[20] == 0x2F:
        bits, = struct.unpack_from("<I", head, 21)
        return (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
    if head[12:16] == b"VP8 " and head[23:26] == b"\x9d\x01\x2a":
        return tuple(side & 0x3FFF for side in struct.unpack_from("<HH", head, 26))
    return None


def _jpeg(data):
    data.seek(2)
    turned = None
    for _ in range(1000):  # Each step is one segment. The size stands in the one that begins the frame.
        mark, kind, length = struct.unpack(">BBH", data.read(4))
        if mark != 0xFF or length < 2:
            return None
        if 0xC0 <= kind <= 0xCF and kind not in (0xC4, 0xC8, 0xCC):
            _, high, wide = struct.unpack(">BHH", data.read(5))
            return (high, wide) if turned else (wide, high)
        if kind not in (0xC4, 0xCC, 0xDB, 0xDD, 0xFE) and not 0xE0 <= kind <= 0xEF:
            return None  # A marker without a length, or a byte to fill up: a decoder goes on elsewhere than we would.
        if kind == 0xE1 and turned is None:
            turned = _turned(data.read(length - 2))
        else:
            data.seek(length - 2, os.SEEK_CUR)
    return None


def _turned(notes: bytes) -> bool | None:
    """Whether the camera lay on its side: a phone writes every upright photo lying, and that it is to be turned.
    None when these notes are not the camera's. No more is read of them."""
    if notes[:6] != b"Exif\0\0":
        return None
    order = {b"II*\0": "<", b"MM\0*": ">"}.get(notes[6:10])
    if not order:
        return False
    try:
        at = 6 + struct.unpack_from(order + "I", notes, 10)[0]
        for n in range(min(struct.unpack_from(order + "H", notes, at)[0], 500)):
            tag, form, count, value = struct.unpack_from(order + "HHIH", notes, at + 2 + 12 * n)
            if tag == 0x0112:
                return form == 3 and count == 1 and 5 <= value <= 8
    except struct.error:
        pass
    return False


def _halves(engine) -> None:
    """What lies half here of a file that nobody waits for any more: this Avibe was unbound, its days ended within a piece, a hard end came between two steps.
    Whoever waits for one has a row, so no way out of waiting has to remember it."""
    from core.mail_comes_down import AVIBES
    from core.mail_fetch import ORDINARY

    try:
        found = [path for path in root().glob("*/.coming-*") if path.lstat().st_mtime < time.time() - _GRACE]
    except OSError:
        return
    if not found:
        return
    with engine.connect() as conn:
        rows = conn.execute(select(work.c.slot, work.c.payload_json).where(
            work.c.backend_origin == "", work.c.local_instance_id == "", work.c.kind.in_((ORDINARY.kind, AVIBES.kind)))).all()
    waits = set()
    for row in rows:
        try:
            waits.update(f"{row.slot}/.coming-{n}" for n in json.loads(row.payload_json)["want"])
        except (ValueError, KeyError, TypeError):  # Of one that cannot be read nothing is known, so what lies there of it stays.
            waits.update(f"{path.parent.name}/{path.name}" for path in found if path.parent.name == row.slot)
    for path in found:
        if f"{path.parent.name}/{path.name}" not in waits:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("What lies half here of a file could not be removed yet")


def sweep(engine) -> None:
    """Hourly, outside every lock of the exchange."""
    _halves(engine)
    try:
        old = time.time() - _GRACE
        with os.scandir(root()) as entries:
            names = [e.name for e in entries if e.is_dir(follow_symlinks=False) and e.stat(follow_symlinks=False).st_mtime < old]
    except OSError:
        return
    for start in range(0, len(names), 500):
        some = names[start:start + 500]
        with engine.connect() as conn:
            there = set(conn.scalars(select(letters.c.id).where(letters.c.id.in_(some)))) - set(conn.scalars(
                select(outbox.c.row_id).where(outbox.c.row_id.in_(some), outbox.c.reason == "taken_back")))  # Its words are gone too.
        for name in set(some) - there:
            shutil.rmtree(root() / name, ignore_errors=True)
            if (root() / name).exists():
                logger.warning("The files of a deleted letter could not be removed yet")
