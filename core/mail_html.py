"""Ordinary mail that goes out formatted (mail contract, E9 to E14): the Markdown a partner wrote, made into HTML once, at home.

What his user sees on the card is this HTML, and it is what leaves, beside the text itself. The text is the plain part of the mail, whole. So nothing
may stand in it that the HTML does not show: `render` holds the two against each other, character by character, and gives none where they differ. Then
nothing is sent, and the partner writes it otherwise.
"""
from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import unquote

from markdown_it import MarkdownIt
from markdown_it.rules_block.table import escapedSplit
from mdurl import encode

TEXT, SIZE, DEPTH, CELLS, RUNS, MARKS = 32 * 1024, 128 * 1024, 10, 5000, 2000, 1000
#: What Markdown takes for itself, and what we put round an address. Everything else that was written has to be seen.
_SIGNS = frozenset("*_~`#>|[]()!\\-+<")
#: What Unicode itself calls invisible: of the last large range alone a whole hidden letter can be made. Of the signs that choose a shape, U+FE00 and on, only the two of the emoji stay.
_UNSEEN = re.compile("[\xad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b\u200e\u200f\u2028-\u202e\u2060-\u206f\u3164\ufe00-\ufe0d\ufeff\uffa0\ufff0-\ufffb\U00013430-\U0001343f\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff\x00-\x08\x0b-\x1f\x7f-\x9f]")
#: Those two and the joiners stay where they do something, 👨‍👩‍👧 is one: behind an emoji, in 1️⃣, in a script that joins its letters. Anywhere else, or two in a row, they could be counted, not seen.
_ENDS = re.compile("\r\n?|[\x0b\x0c\x85\u2028\u2029]")  # Of a line, whoever wrote it. Without one its words would grow together.
_EMOJI = "\u2600-\u27bf\U0001f000-\U0001faff"  # Below them only the few that are one, not the lines, blocks and arrows: a ruler of those would hold a whole word.
_SHAPE = re.compile("(?<![\xa9\xae\u203c\u2049\u2122\u2139\u2194-\u2199\u21a9\u21aa\u231a\u231b\u2328\u23cf\u23e9-\u23f3\u23f8-\u23fa\u24c2\u25aa\u25ab\u25b6\u25c0\u25fb-\u25fe\u2934\u2935\u2b05-\u2b07\u2b1b\u2b1c\u2b50\u2b55\u3030\u303d\u3297\u3299" + _EMOJI + "])[\ufe0e\ufe0f](?!(?<=[#*0-9].)\u20e3)")
_JOINER = re.compile("(?<![\u0600-\u109f\u1780-\u18af\u1900-\u1cff\ua800-\uabff\ufb50-\ufdff\ufe0f\ufe70-\ufefc\U00010a00-\U00011fff" + _EMOJI + "])[\u200c\u200d]")
#: More marks at the beginning of a line than we draw. A rule, `- - - - -`, is none of them.
_DEEP = re.compile(r"^(?!(?:[ \t]*>){0,3}[ \t]*(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,})$)(?:[ \t]*(?:>|[*+-](?=[ \t])|\d{1,9}[.)](?=[ \t]))){%d}" % (DEPTH + 1), re.M)
_HREF = re.compile(r"(?:https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:[/?#](?:(?![\\\"<>])[!-~])*)?|mailto:(?:(?![\\\"<>?@])[!-~])+@[A-Za-z0-9.-]+)\Z")
_BEHIND = re.compile(r" \(((?:[^<>()]|\([^<>()]*\))*)\)")
_PLAIN = {"paragraph": "p", "blockquote": "blockquote", "bullet_list": "ul", "ordered_list": "ol", "table": "table", "thead": "thead", "tbody": "tbody", "tr": "tr", "th": "th", "td": "td"}
_INLINE = {"strong": "strong", "em": "em", "s": "del"}

# The rules that swallow words are off: a definition that nobody uses, an entity, raw HTML. Such things are the words that they are.
_MD = MarkdownIt("commonmark", {"html": False, "maxNesting": 100}).enable(["table", "strikethrough"]).disable(["reference", "entity", "html_inline", "html_block"])
_MD.normalizeLink = _MD.normalizeLinkText = lambda url: url  # As he wrote it. `_address` makes of it what a browser takes.
_MD.validateLink = lambda url: True  # And says what is none.


def clean(text: str) -> str:
    """Before anything of it is kept: line ends as they should be, and no sign that turns the writing or that nobody can see."""
    return _JOINER.sub("", _SHAPE.sub("", _UNSEEN.sub("", _ENDS.sub("\n", text))))


def digest(page: str | None) -> str:
    """What his yes is for beside the text. `none` is no digest of anything."""
    return "none" if page is None else hashlib.sha256(b"avibe-mail:outgoing-html:v1\0" + page.encode()).hexdigest()


def _bounded(text: str) -> bool:
    return len(text.encode()) <= TEXT and not _DEEP.search(text) and len(re.findall(r"[*_~]+", text)) <= RUNS and text.count("[") <= MARKS and text.count("|") <= CELLS


def _address(url: str) -> str | None:
    href = encode(url)
    return href if _HREF.match(href) else None


def _written(words: str) -> str:
    """In the one spelling that all three readers know: an apostrophe is itself."""
    return html.escape(words, quote=False).replace('"', "&quot;")


class _No(Exception):
    """It cannot be shown whole. The line from which on, counted from 1. None: it is too much."""


def reads(text: str) -> tuple[list[str], str] | None:
    """Where its links and pictures lead, and the words that it shows outside code, as `render` reads them. None: too much for it."""
    if not _bounded(text):
        return None
    to, words = [], []
    for token in _MD.parse(text):
        for each in token.children or ():
            if each.type in ("link_open", "image"):
                to.append(each.attrs.get("href", each.attrs.get("src", "")))
                words += [child.content for child in each.children or ()]
            words.append(each.content if each.type == "text" else "\n" if each.type in ("softbreak", "hardbreak") else "")
        words.append("\n")
    return to, "".join(words)


def picture(head: bytes) -> str | None:
    """The kind of a picture that mail programs show, by its first bytes and never by its name. avibe.bot asks the same of the same bytes."""
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "image/webp" if head[:4] == b"RIFF" and head[8:12] == b"WEBP" else None


@dataclass(frozen=True)
class Shown:
    """A file of the mail, by its place in the list: what a text calls it, and whether it can stand in it."""
    name: str
    picture: bool = False


def render(text: str, files: Sequence[Shown] = ()) -> tuple[str | None, int | None]:
    """The page. Or None, and the line from which on it cannot be shown; without a line it is too much for one mail. ``text`` as `clean` gives it."""
    if not _bounded(text):
        return None, None
    try:
        tokens = _MD.parse(text)
        page, said, gone = _draw(text, tokens, files)
        if len(page.encode()) > SIZE:
            return None, None
        if _whole(text, said, gone) and check(page, files):
            return page, None
    except _No as no:
        return None, no.args[0]
    except (RecursionError, IndexError, ValueError):
        return None, None
    # It is refused anyway. Which block is to blame? Each of them by itself.
    for begins, ends in [token.map for token in tokens if token.level == 0 and token.map and token.nesting >= 0]:
        part = "\n".join(text.split("\n")[begins:ends])
        try:
            page, said, gone = _draw(part, _MD.parse(part), files)
            if _whole(part, said, gone) and check(page, files):
                continue
        except (_No, RecursionError, IndexError, ValueError):
            pass
        return None, begins + 1
    return None, None


def _whole(text: str, said: str, gone: set[int]) -> bool:
    return _seen(said) == _seen("\n".join(line for n, line in enumerate(text.split("\n")) if n not in gone))


def _seen(text: str) -> str:
    """`&amp;` in an address, as it is copied out of a page, is read as the sign that it means."""
    return "".join(c for c in unicodedata.normalize("NFC", text.replace("&amp;", "&")) if not c.isspace() and c not in _SIGNS)


def _draw(text: str, tokens, files: Sequence[Shown] = ()) -> tuple[str, str, set[int]]:
    """The HTML; in their order the words that it shows; and the lines that are nothing but a mark: under a heading, under the head of a table."""
    out, said, gone, cells, depth, columns, line, stand = [], [], set(), 0, 0, 0, 1, {file.name: n for n, file in enumerate(files, 1) if file.picture}
    lines = text.split("\n")
    write = lambda words: (out.append(_written(words)), said.append(words))
    for token in tokens:
        depth += token.nesting
        line = token.map[0] + 1 if token.map else line
        if depth > DEPTH * 2:
            raise _No(None)
        kind = token.type.rpartition("_")[0]
        if token.type == "inline":
            _words(token.children, out, said, write, stand, line)
        elif token.type in ("fence", "code_block"):
            if info := (token.info or "").strip():
                out.append("<p><code>"), write(info), out.append("</code></p>")  # Code like the rest of it: a path may stand here.
            out.append("<pre><code>"), write(token.content), out.append("</code></pre>")
        elif token.type == "hr":
            out.append("<hr>")
        elif kind == "heading":
            if token.nesting == 1 and token.markup in ("=", "-"):
                gone.add(token.map[1] - 1)
            out.append(f"<{'/' * (token.nesting < 0)}h{min(int(token.tag[1]), 4)}>")
        elif kind == "list_item":
            number = token.nesting == 1 and token.info
            if number and str(int(number)) != number:
                raise _No(line)  # 007 would be shown as 7.
            out.append(f'<li value="{int(number)}">' if number else f"<{'/' * (token.nesting < 0)}li>")
            said.append(f"{number}{token.markup}" if number else "")
        elif kind in _PLAIN:
            if kind == "table" and token.nesting == 1:
                gone.add(token.map[0] + 1)
                columns = len(_cells(lines[token.map[0]]))
            elif kind == "tr" and token.nesting == 1:
                cells += columns
                if cells > CELLS or len(_cells(lines[token.map[0]])) > columns:
                    raise _No(line if cells <= CELLS else None)  # A cell too many is shown nowhere.
            if not token.hidden:
                out.append(f"<{'/' * (token.nesting < 0)}{_PLAIN[kind]}>")
        else:
            raise _No(line)
    return "".join(out), "".join(said), gone


def _cells(line: str) -> list[str]:
    found = escapedSplit(re.sub(r"^[\s>]*", "", line).strip())
    return found[bool(found and not found[0].strip()):len(found) - bool(len(found) > 1 and not found[-1].strip())]


def _words(children, out, said, write, stand: dict[str, int], line: int) -> None:
    """``stand``: the pictures of this mail that stand nowhere yet, with their numbers."""
    link = None
    for token in children:
        kind = token.type.rpartition("_")[0]
        if token.type == "text":
            write(token.content)
        elif token.type == "code_inline":
            out.append("<code>"), write(token.content), out.append("</code>")
        elif token.type in ("softbreak", "hardbreak"):
            out.append("<br>")
        elif kind in _INLINE:
            out.append(f"<{'/' * (token.nesting < 0)}{_INLINE[kind]}>")
        elif token.type == "image":
            if token.attrs.get("title") or any(each.type not in ("text", "softbreak") for each in token.children or ()):
                raise _No(line)
            name = token.attrs["src"]
            if not link and (number := stand.pop(name, None)):
                if token.content.strip() not in ("", name):
                    write(token.content), out.append(" ")
                elif token.content:
                    said.append(token.content)
                said.append(name)
                out.append(f'<img src="cid:{number}" alt="{_written(name)}">')
                continue
            said.append(token.content)
            _link(token.attrs["src"], token.content, _written(token.content), out, said, inside=bool(link))
        elif token.type == "link_open":
            if token.attrs.get("title") or link:
                raise _No(line)
            link = token, len(out), len(said)
        elif token.type == "link_close":
            opened, at, heard = link
            words, link = "".join(out[at:]), None
            del out[at:]
            _link(opened.attrs["href"], "".join(said[heard:]), words, out, said, itself=opened.markup == "autolink")
        else:
            raise _No(line)


def _link(url: str, plain: str, words: str, out, said, *, itself=False, inside=False) -> None:
    """The words, and behind them the address as it was written, unless they are that address. No link is one that is no address of the web, one whose
    brackets the reader behind it could not follow, and one that stands inside another."""
    bare, href = url.removeprefix("mailto:"), _address(url)
    if not itself:
        said.append(url)
    shown = _written(bare)
    if inside or len(shown) > 4100 or not _BEHIND.fullmatch(f" ({shown})"):
        href = None
    if not plain.strip():
        plain, words = bare, shown
    open_, close = (f'<a href="{_written(href)}">', "</a>") if href else ("", "")
    out.append(f"{open_}{words}{close}" + ("" if plain.strip() in (url, bare) else f" ({shown})"))


# ---- what avibe.bot takes, said once more here: the same list, for the tests and before the page draws it

_TAGS = ("p", "strong", "em", "del", "h1", "h2", "h3", "h4", "ul", "ol", "li", "blockquote", "pre", "code", "table", "thead", "tbody", "tr", "th", "td", "a")
#: What may stand directly in what. A browser moves everything else to another place, out of a table for one, and then an address stands no more behind its link.
_BLOCKS, _INLINES = frozenset("p h1 h2 h3 h4 ul ol blockquote pre table hr".split()), frozenset(["strong", "em", "del", "code", "a", "br", ""])  # "": words
_IN = {"": _BLOCKS, "blockquote": _BLOCKS, "li": _BLOCKS | _INLINES, "ul": {"li"}, "ol": {"li"}, "table": {"thead", "tbody"}, "thead": {"tr"}, "tbody": {"tr"}, "tr": {"th", "td"}, "pre": {"code"}, "code": {""}}
_TOKEN = re.compile(r'<(/?)(' + "|".join(_TAGS) + r')(?: (value|href)="((?:[^"<>&]|&(?:amp|lt|gt|quot);)*)")?>|<(br|hr)>|([^<>&"]+)|(&(?:amp|lt|gt|quot);)|<(img) src="cid:([1-9][0-9]{0,2})" alt="((?:[^"<>&]|&(?:amp|lt|gt|quot);)*)">')


def check(page: str, files: Sequence[Shown] = ()) -> bool:
    """Exactly what `render` writes, in its one spelling. No parser of HTML: whatever is not so is refused. ``files``: of this very mail."""
    if len(page.encode()) > SIZE or _UNSEEN.search(page):
        return False
    at, stack, link, stand = 0, [], None, set()
    while at < len(page):
        found = _TOKEN.match(page, at)
        if not found:
            return False
        close, tag, name, value, void, _, _, image, number, called = found.groups()
        at = found.end()
        if image:
            n = int(number)
            if link or n in stand or n > len(files) or not files[n - 1].picture or files[n - 1].name != html.unescape(called) or "" not in _IN.get(stack[-1] if stack else "", _INLINES) or stack[-1] == "code":
                return False
            stand.add(n)
            continue
        if not close and (tag or void or "") not in _IN.get(stack[-1] if stack else "", _INLINES):
            return False
        if tag and not close:
            if (name == "href") != (tag == "a") or name == "value" and (tag != "li" or not re.fullmatch(r"\d{1,9}", value)) or len(stack) >= DEPTH * 2 + 6:
                return False
            if tag == "a":
                if link or not _HREF.match(html.unescape(value)):
                    return False
                link = html.unescape(value), at
            stack.append(tag)
        elif tag:
            if name or not stack or stack.pop() != tag:
                return False
            if tag == "a":
                href, words = link[0], html.unescape(re.sub(r"<[^>]*>", "", page[link[1]:found.start()]))
                same = lambda shown: unquote(shown) in (unquote(href), unquote(href).removeprefix("mailto:"))
                behind = _BEHIND.match(page[at:at + 4200])
                if not words.strip() or not same(words.strip()) and not (behind and same(html.unescape(behind[1]))):
                    return False
                link = None
    return not stack
