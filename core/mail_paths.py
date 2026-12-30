"""What the text of a mail says of files (mail contract, E15 and E16).

A link or a picture leads to the web or to a file of this very mail, and to nothing else: whoever gets it has no other file. And no path of this computer
leaves it outside code. So the partner writes its text as it writes in a chat, with paths; here each path of a file that goes along becomes the file's name, and
whatever then still leads to this computer, or names a folder of it, is refused, all of it at once. Nothing has been kept by then.
"""
from __future__ import annotations

import os
import re
import sys
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import quote, unquote

from markdown_it.helpers import parseLinkDestination

from config import paths
from core import mail_html
from core.folder_health import read_folder_sync
from core.mail import MailError
from core.reply_enhancer import markdown_link_units, mask_markdown_code

WEB = re.compile(r"(?:https?|mailto):", re.I)
_FILE = re.compile(r"file:(?://(?:localhost)?(?=/))?", re.I)
#: By its form a definition of a link. `[Note]: thanks!` is one too, and in the page all of them are words: one counts only where it leads to a path.
_DEFINITION = re.compile(r"^[ \t>]*\[[^\]\n]+\]:[ \t]*<?([^\s>]+)", re.M)
_TITLE = re.compile(r"""\s+("[^"\n]*"|'[^'\n]*'|\([^()\n]*\))\s*\)""")  # Behind a destination. Nobody would see it.
_LOCAL = re.compile(r"(?:file:|/|~[^\s/\\]*[/\\]|\.\.?/|\\\\|[a-z]:[\\/])", re.I)
_ENDS = r"(?![A-Za-z0-9_\-/]|\.[A-Za-z0-9])"  # So /a/b.png is not found in /a/b.png.bak.
_BEGINS = r"(?<![A-Za-z0-9_.\-/%~])"
_MOST = 12  # Of the places that one refusal names.


@dataclass(frozen=True)
class Enclosed:
    name: str  # What the mail calls it.
    own: str  # The same before a second one of that name got a number.
    path: str  # As it was given, from the root on.
    real: str = ""  # Without the links in it.


def _seen(words: str) -> str:
    """As it stands in the text, which has lost the signs that nobody sees. The disk still has them."""
    return mail_html.clean(unicodedata.normalize("NFC", words))


def _unjoined(words: str) -> str:
    """As the mail calls a file: its name has lost the joiners of an emoji too, 👩\u200d💻.png is two of them there."""
    return "".join(ch for ch in _seen(words) if unicodedata.category(ch) != "Cf")


def _key(path: str) -> str:
    path = _seen(os.path.normpath(path))
    return path.casefold() if sys.platform in ("darwin", "win32") else path


def _same(one: str, other: str) -> bool:
    """The very same file under two names. A folder that does not answer holds nobody up."""
    try:
        return read_folder_sync(Path(one).parent, lambda: os.path.samefile(one, other))
    except (OSError, ValueError):
        return False


def _reals(files: list[Enclosed], folder: str) -> dict[str, str]:
    """Where the paths that are ours lie without the links in them, looked up once. `folder` can be a disk that is gone: then they are what they are."""
    ours = [os.path.expanduser("~"), str(paths.get_state_dir()), folder or os.sep, *(file.path for file in files), *(os.path.dirname(file.path) for file in files)]
    try:
        return read_folder_sync(folder or os.sep, lambda: {path: os.path.realpath(path) for path in ours})
    except (OSError, ValueError):
        return {path: os.path.abspath(path) for path in ours}


def _path(said: str) -> str:
    """What a destination says of a file: without `file://`, and on Windows without the stroke before its drive."""
    path = os.path.expanduser(_FILE.sub("", said))
    return path[1:] if sys.platform == "win32" and re.match(r"/[A-Za-z]:[\\/]", path) else path


def _leads(written: str, files: list[Enclosed], folder: str) -> int | str | None:
    """The place of the file in the mail's list, `web`, `two` for a name that two of them have, or None: nowhere, for whoever gets it."""
    said = [each for each in dict.fromkeys((written.strip(), unquote(written.strip()))) if each]
    if any(WEB.match(each) for each in said):
        return "web"
    for each in said:
        named = [n for n, file in enumerate(files) if _seen(each) in (file.own, _seen(os.path.basename(file.path)))]
        if named:
            return named[0] if len(named) == 1 else "two"
    at = [os.path.join(folder or os.sep, _path(each)) for each in said if "\0" not in each]
    for path in at:
        same = [n for n, file in enumerate(files) if _key(path) in (_key(file.path), _key(file.real))]
        if same:  # Of two whose names differ only by a sign that nobody sees the text does not say which.
            return same[0] if len({files[n].real for n in same}) == 1 else "two"
    # Another way to it: by the same name, or from a folder that was opened for this mail anyway. Nothing else of this computer is touched.
    near = {_key(each) for each in (folder or os.sep, *(os.path.dirname(form) for file in files for form in (file.path, file.real)))}
    found = next((n for path in at for n, file in enumerate(files) if (_key(os.path.dirname(path)) in near or _key(os.path.basename(path)) == _key(os.path.basename(file.path))) and _same(path, file.path)), None)
    if found is not None:
        return found
    # Last, for it is no name that anybody has here: as the mail calls it. Two files can differ by a joiner alone.
    named = [n for n, file in enumerate(files) if file.own in map(_unjoined, said)]
    return named[0] if len(named) == 1 else "two" if named else None


def _places(text: str) -> list[tuple[int, int, str, str]] | None:
    """Each destination of a link or a picture: from where to where, what it says to a reader of Markdown, and of what: `link`, `picture`, or `whole` where
    there is nothing else, `<file:///a.png>`.
    None: they lie across one another, or are cut out otherwise than they were found. Then nobody changes anything by them."""
    found = []
    for one in markdown_link_units(text):
        if text[one.start] not in "![<" or text[one.end - 1] not in ")]>":
            return None
        ends = one.label_end if one.label_start >= 0 else one.start + 1 + (text[one.start] == "!")  # Of no words at all nobody says where they are.
        if text[one.start] == "<":
            said = text[one.start + 1:one.end - 1]
            found.append((one.start, one.end, said if ":" in said else f"mailto:{said}", "whole"))
        elif text[ends:ends + 2] == "](":
            at = ends + 2
            while at < one.end and text[at] in " \t\n":
                at += 1
            to = parseLinkDestination(text, at, one.end - 1)
            empty = not to.ok and not text[at:one.end - 1].strip()
            if not to.ok and not empty:
                return None
            found.append((at, at if empty else to.pos, text[one.start:one.end] if empty else to.str, "picture" if text[one.start] == "!" else "link"))
    found.sort()
    return found if all(before[1] <= after[0] for before, after in zip(found, found[1:])) else None


def _forms(file: Enclosed) -> set[str]:
    home, both = os.path.expanduser("~").rstrip(os.sep), {file.path, os.path.abspath(file.path), file.real}
    both |= {"~" + path[len(home):] for path in both if home and path.startswith(home + os.sep)}
    both |= {_seen(path) for path in both}
    both |= {unicodedata.normalize(form, path) for path in both for form in ("NFC", "NFD")}
    both |= {quote(os.fsencode(path)) for path in both}
    return both | {start + path for path in both if path.startswith("/") for start in ("file://", "file://localhost", "file:")}


def _named(text: str, files: list[Enclosed]) -> str:
    """Outside code each path of a file that goes along, in plain words too, becomes its name. The longest first: one may begin like another."""
    names = {form: file.name for file in files for form in _forms(file)}
    if not names:
        return text
    paths_ = re.compile(_BEGINS + "(?:" + "|".join(re.escape(form) for form in sorted(names, key=len, reverse=True)) + ")" + _ENDS)
    parts, at = [], 0
    for found in paths_.finditer(mask_markdown_code(text)):
        parts += [text[at:found.start()], names[found[0]]]
        at = found.end()
    return "".join([*parts, text[at:]])


def _plain(path: str) -> str:
    return _seen(path).replace("\\", "/").casefold()


def _folders(files: list[Enclosed], folder: str, reals: dict[str, str]) -> list[re.Pattern]:
    """Those that may stand nowhere: his home, Avibe's own, that of the command, those of the files. `/` is none. One of a single level could be a word in an
    address of the web, so it counts only where a word begins."""
    here = [os.path.expanduser("~"), str(paths.get_state_dir()), folder, *(os.path.dirname(file.path) for file in files)]
    found = {_plain(form).rstrip("/") for each in here if each for form in (os.path.abspath(each), reals[each])}
    deep = {each: len([part for part in each.split("/") if part and not part.endswith(":")]) for each in found}
    begins = r"(?:(?<![a-z0-9_.\-/%~])|(?<=file://))"
    return [re.compile((begins if deep[each] == 1 else "") + re.escape(each) + r"(?![a-z0-9_\-]|\.[a-z0-9])") for each in sorted(found, key=len, reverse=True) if deep[each]]


def _where(text: str, folders: list[re.Pattern]) -> list[str]:
    """The words in which such a folder stands, as they were written: also with %20, and inside another address."""
    stands = lambda said: any(folder.search(_plain(each)) for each in (said, unquote(said), unquote(unquote(said))) for folder in folders)
    found = [word.strip("()[]<>\"'，。、；：,;") for word in re.findall(r"\S+", text) if stands(word)]
    # A folder with a space in its name lies in more than one word.
    return found or [line.strip() for line in text.split("\n") if stands(line)]


@dataclass(frozen=True)
class Settled:
    text: str  # As it is kept, shown and sent.
    drawn: frozenset[str] = frozenset()  # The files that it wants to show as pictures.
    code: tuple[str, ...] = ()  # The lines of code in it that name a folder of this computer. They go as they stand, and the partner is told.


def settle(text: str, subject: str, files: list[Enclosed], folder: str) -> Settled:
    """``text``: `mail_html.clean` has had it. ``folder``: where the command was given."""
    wrong: list[tuple[str, str]] = []
    reals, places = _reals(files, folder), _places(text)
    files = [replace(file, real=reals[file.path]) for file in files]
    if places is None:
        raise MailError("mentions", places=[dict(why="tangled", what="")])
    parts, at, drawn = [], 0, set()
    for start, end, said, what in places:
        if what != "whole" and (title := _TITLE.match(text, end)):
            wrong.append(("title", title[1]))
        to = _leads(said, files, folder)
        if to in (None, "two"):
            wrong.append((to or "nowhere", said))
        elif to != "web":
            name = files[to].name
            parts += [text[at:start], f"<{name}>" if re.search(r"[\s()]", name) and what != "whole" else name]
            at = end
            if what == "picture":
                drawn.add(name)
    text = _named("".join([*parts, text[at:]]), files)

    bare = mask_markdown_code(text)
    wrong += [("nowhere", to) for to in _DEFINITION.findall(bare) if _LOCAL.match(to)]
    names, known = {file.name for file in files}, {said for _, said in wrong}
    read = mail_html.reads(text)  # The reader that makes the page. None: too much for it, and there will be no page.
    if read is None:
        left = list(bare)
        for unit in markdown_link_units(text):
            left[unit.start:unit.end] = " " * (unit.end - unit.start)
        read = [], "".join(left)
    wrong += [("nowhere", each) for each in read[0] if each not in names and each not in known and not any(WEB.match(form.strip()) for form in (each, unquote(each)))]
    wrong += [("no_link", found[0]) for found in re.finditer(r"!\[[^\[\]\n]*\]\[[^\[\]\n]*\]", read[1])]  # A picture by a definition would arrive as these words.
    if "](" in read[1]:
        wrong += [("no_link", found[0].strip()) for found in re.finditer(r"!?\[[^\[\]\n]*\]\([^\n)]{0,180}\)?", read[1])] or [("no_link", "](")]
    folders = _folders(files, folder, reals)  # Looked for as it is written and as it will be read: marks inside a path are not seen there.
    wrong += [("folder", each) for each in _where(bare, folders) or _where(read[1], folders) if not any(what and (what in each or each in what) for _, what in wrong)] + [("subject", each) for each in _where(subject, folders)]
    if wrong:
        raise MailError("mentions", places=[dict(why=why, what=what[:200]) for why, what in dict.fromkeys(wrong)][:_MOST])
    code = [line.strip()[:200] for line, plain in zip(text.split("\n"), bare.split("\n")) if line != plain and _where(line, folders)]
    return Settled(text, frozenset(drawn), tuple(code[:_MOST]))
