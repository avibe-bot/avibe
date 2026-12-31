"""The files of a letter between two Avibes, as the letter names them (mail contract, part F, 6 and 7).

They do not travel in the letter. It ends in a block that says of each its length, the sum of the whole of it and its name, and that block is signed and
sealed with the letter. An older version knows nothing of it and shows it as what it is: the end of a text, which says that files came along.
"""
from __future__ import annotations

import json
import re
import unicodedata
from base64 import urlsafe_b64decode, urlsafe_b64encode
from dataclasses import dataclass

from sqlalchemy import case, func, select

from core import mail_files
from core.mail import MAX_BODY_BYTES, MailError
from vibe.mail_pieces import LARGEST, PIECE, sealed_length

MOST, BYTES = 100, LARGEST
_HEAD = "-- \nIf you can read this line, the files of this letter did not come. Update this Avibe, then ask for them again:\n"
_LINE = re.compile(r"- (0|[1-9][0-9]{0,9}) ([A-Za-z0-9_-]{43}) ([^\n]+)")
_BLOCK = re.compile(r"(?:\A|\n\n)" + re.escape(_HEAD) + r"((?:" + _LINE.pattern + r")(?:\n" + _LINE.pattern + r")*)\Z")
_TO_THE_END = re.compile(r"(?:- [^\n]*\n)*(?:-(?: [^\n]*)?)?")  # Nothing but files behind that line, the last of them perhaps cut short.


@dataclass(frozen=True)
class Enclosed:
    name: str
    size: int
    sha256: str  # Of the whole file, as 43 signs.


def sum43(digest: bytes) -> str:
    return urlsafe_b64encode(digest).decode().rstrip("=")


def lies(size: int) -> int:
    """How long a file of that size is where it waits: in sealed pieces, each padded."""
    return sum(sealed_length(min(PIECE, size - at)) for at in range(0, size, PIECE) or [0])


def _sound(files: list[Enclosed]) -> bool:
    return (0 < len(files) <= MOST and sum(file.size for file in files) <= BYTES and len({unicodedata.normalize("NFC", file.name.casefold()) for file in files}) == len(files)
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


def facts(body: str, opened) -> str | None:
    """What stands beside a letter that came with files: which, until when, for which pair of ours they were sealed, and the very pair that signed the letter. A
    piece counts from that pair alone. None: the end of the letter is text, as with every other one."""
    files = came(body, list(opened.files.lengths))[1] if opened.files else []
    # In the shape that the large files of an ordinary mail have, so that one lane and one page know both (`mail_fetch.Road`).
    return json.dumps(dict(files=[], later=dict(
        letter=opened.letter_id, until=opened.files.until, key=opened.recipient_key_id,
        sender=[opened.sender_id, opened.sender_seal_key, opened.sender_sign_key, opened.sender_key_id],
        files=[dict(n=n, name=file.name, size=file.size, type="application/octet-stream", sha256=file.sha256, pieces=list(range(max(1, -(-file.size // PIECE)))))
               for n, file in enumerate(files)])), ensure_ascii=False) if files else None


def ours(files: list[tuple[str, int]]) -> str:
    """The same beside a letter of ours: its files by name and size, and where each lies beside it. So no page has to read a letter to know that it has some."""
    return json.dumps(dict(files=[dict(name=name, size=size, path=name) for name, size in files]), ensure_ascii=False)


def of(body: str, enclosed: str | None) -> tuple[str, list[Enclosed]]:
    """The text of a letter and its files, for whoever shows it. Only what stands beside a letter makes files of its end."""
    return apart(body) if enclosed else (body, [])


def beginning(start: str, enclosed: str | None) -> str:
    """For a line that shows how a letter begins. ``start``: all of it or some hundred signs. A letter of files alone begins with their names. Who quotes such an
    end in his text has written text: after the real one there are files to the last line."""
    text, head, rest = start.rpartition(_HEAD) if enclosed else ("", "", "")
    if not head or not _TO_THE_END.fullmatch(rest):
        return start
    return text.rstrip() or ", ".join(name for _, _, name in _LINE.findall(rest))


def told(c):
    """In SQL: which files of a letter of ours nobody fetched in seven days, as it stands there, or null."""
    return func.json_extract(case((func.json_valid(c.enclosed), c.enclosed)), "$.unfetched")


def unfetched(c):
    return told(c).is_not(None)


def words(c):
    """The text of a letter without that end and the names of its files, in SQL, for whoever looks for words: a sum is none. SQL finds only the first such line.
    Where somebody quotes one in his text there are two, and then all of it is looked through: a sum too many is found there, but no word is lost."""
    at = func.instr(c.body, _HEAD)
    alone = func.instr(func.substr(c.body, at + len(_HEAD)), _HEAD) == 0
    text, names = case(((at > 0) & alone, func.substr(c.body, 1, at - 1)), else_=c.body), ""
    for part in ("$.files", "$.later.files"):  # What lies beside it, and what is still to come.
        each = func.json_each(case((func.json_valid(c.enclosed), c.enclosed)), part).table_valued("value")
        names = select(func.coalesce(func.group_concat(func.json_extract(each.c.value, "$.name"), "\n"), "")).select_from(each).scalar_subquery() + "\n" + names
    return case((c.enclosed.is_not(None), text + "\n" + names), else_=c.body)
