"""The files of a letter between two Avibes, as the letter names them (mail contract, part F, 6 and 7).

They do not travel in the letter. It ends in a block that says of each its length, the sum of the whole of it and its name, and that block is signed and
sealed with the letter. An older version knows nothing of it and shows it as what it is: the end of a text, which says that files came along.
"""
from __future__ import annotations

import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from dataclasses import dataclass

from core import mail_files
from core.mail import MAX_BODY_BYTES, MailError

MOST, BYTES = 100, 2_000_000_000
PIECE = 16 << 20
_HEAD = "-- \nFiles sent with this letter. An Avibe that is up to date fetches them:\n"
_LINE = re.compile(r"- (0|[1-9][0-9]{0,9}) ([A-Za-z0-9_-]{43}) ([^\n]+)")
_BLOCK = re.compile(r"(?:\A|\n\n)" + re.escape(_HEAD) + r"((?:" + _LINE.pattern + r")(?:\n" + _LINE.pattern + r")*)\Z")


@dataclass(frozen=True)
class Enclosed:
    name: str
    size: int
    sha256: str  # Of the whole file, as 43 signs.


def sum43(digest: bytes) -> str:
    return urlsafe_b64encode(digest).decode().rstrip("=")


def lies(size: int) -> int:
    """How long a file of that size is where it waits: in sealed pieces, each padded, so it says nothing of who sent it."""
    pieces = [min(PIECE, size - at) for at in range(0, size, PIECE)] or [0]
    return sum(48 + 65_536 * -(-(314 + piece) // 65_536) for piece in pieces)


def _sound(files: list[Enclosed]) -> bool:
    return (0 < len(files) <= MOST and sum(file.size for file in files) <= BYTES and len({file.name.casefold() for file in files}) == len(files)
            and all(file.name == mail_files.outgoing_name(file.name) and sum43(urlsafe_b64decode(file.sha256 + "=")) == file.sha256 for file in files))


def written(text: str, files: list[Enclosed]) -> str:
    """The text of the letter as it is signed. What does not fit is told before anything of it is kept."""
    if apart(text)[1]:
        raise MailError("ends_like_files")  # Nobody makes files appear by writing them.
    if not files:
        return text
    if len(files) > MOST:
        raise MailError("too_many_files", limit=MOST)
    if sum(file.size for file in files) > BYTES:
        raise MailError("files_too_large", limit=BYTES)
    if not _sound(files):
        raise ValueError
    block = _HEAD + "\n".join(f"- {file.size} {file.sha256} {file.name}" for file in files)
    text = text.rstrip()
    whole = f"{text}\n\n{block}" if text else block
    if len(whole.encode()) > MAX_BODY_BYTES:
        raise MailError("no_room_for_files", left=max(0, MAX_BODY_BYTES - len(block.encode()) - 2))
    return whole


def apart(body: str) -> tuple[str, list[Enclosed]]:
    """The text, and the files that its end names. Exactly this spelling at the very end; anything else is text."""
    found = _BLOCK.search(body)
    if not found:
        return body, []
    files = [Enclosed(name, int(size), digest) for size, digest, name in _LINE.findall(found[1])]
    return (body[:found.start()], files) if _sound(files) else (body, [])


def came(body: str, lengths: list[int] | None) -> tuple[str, list[Enclosed]]:
    """Of a letter that has arrived. ``lengths``: how long the files are that avibe.bot has for it. Only what both say counts; else the end is a text like any other."""
    text, files = apart(body)
    return (text, files) if files and [lies(file.size) for file in files] == lengths else (body, [])
