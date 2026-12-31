"""Short first-sentence summary for a topic row on the phone list.

Faithful port of the designer's rule (ui/design: topics/row-layouts/rule):
  1. Keep only the first sentence of the first line with words, up to the first
     。！？ . ! ? (drop the stop unless it is a question or exclamation mark,
     and append no dots after a complete sentence);
  2. At most ``cap`` Chinese characters wide (a wide glyph counts as 1,
     anything else as 0.5);
  3. Beyond ``cap``, cut back to the last comma if that keeps at least half the
     cap, else to the last whole word, ending in … (counted within ``cap``);
  4. Never split a word, number, or address; shorten addresses (a site to its
     host, a file path to its last segment); strip markdown; mark a standalone
     picture as ``kind="image"`` with its alt name kept only when the localized
     prefix (「图片：」 / "Image: ") plus the name fits within ``cap``.

Beyond the designer's prototype function, this module also strips stacked
leading markdown marks, task boxes (``[ ]``/``[x]``/``[X]``) right after a
bullet or number, unclosed ``**``/``~~`` marks, and keeps comma-grouped numbers
together.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal
import unicodedata

SUMMARY_CAP: float = 16.0
#: Width reserved for the wider localized image prefix ("Image: " is 3.5; "图片：" is 3.0).
IMAGE_PREFIX_WIDTH: float = 3.5

SummaryKind = Literal["text", "image"]


@dataclass(frozen=True)
class Summary:
    text: str
    kind: SummaryKind = "text"


_WIDE_RE = re.compile(
    r"[\u2E80-\u9FFF\uAC00-\uD7AF\uF900-\uFAFF\uFE30-\uFE4F\uFF00-\uFFEF\U0001F000-\U0001FAFF]"
)
# What is never split: a URL, a path, a comma-grouped or currency number,
# or a Latin word/number with internal punctuation.
# Explicit ASCII classes match JS `\w` rather than Python's Unicode `\w`.
_ATOM_RE = re.compile(
    r"https?://[^\s，。！？；、）」』>]+"
    r"|(?:~|\.\.?)?/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+/?"
    r"|(?:[$¥€£]\d+(?:,\d{3})*(?!\d)|\d+(?:,\d{3})+(?!\d))[A-Za-z]*(?:[._\-/@#:+%'’~][A-Za-z0-9]+)*"
    r"|[A-Za-z0-9]+(?:[._\-/@#:+%'’~][A-Za-z0-9]+)*"
    r"|\s+|."
)
_SITE_RE = re.compile(r"^https?://")
_PATH_RE = re.compile(r"^(?:~|\.\.?)?/[A-Za-z0-9_.-]+/")

_PICTURE_RE = re.compile(r"^!\[([^\]]*)\]\([^)]*\)$")
_INLINE_IMG_RE = re.compile(r"!\[([^\[\]]*)\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\[\]]+)\]\([^)]+\)")
_MD_REF_LINK_RE = re.compile(r"\[([^\[\]]+)\]\[[^\[\]]*\]")
_MD_BLOCK_PREFIX_RE = re.compile(r"^(?:#{1,6}\s+|>\s+)")
_MD_LIST_PREFIX_RE = re.compile(r"^(?:[-*+]\s+|\d+[.)]\s+)(?:\[[ xX]\](?:\s+|$))?")
_MD_WRAP_RE = re.compile(r"(\*\*|__|~~)(.+?)\1")
_MD_DANGLING_WRAP_RE = re.compile(r"\*\*|~~")
_MD_ITALIC_RE = re.compile(r"\*([^*\s][^*]*?)\*")
_MD_CODE_RE = re.compile(r"`([^`]+)`")

_STOPS = frozenset(("。", "！", "？", "!", "?"))
_KEPT_STOPS = frozenset(("！", "？", "!", "?"))
_COMMAS = frozenset(("，", "、", "；", "：", ",", ";", ":", "—"))
_TRAILING_CLAUSE_RE = re.compile(r"[，、；：,;:—]+$")
_TAIL_PUNCT_OR_SPACE_RE = re.compile(r"^[\s，、；：,;:—]+$")

#: Small English words a cut line should not end on ("… is down from…" reads as a slip).
_ENGLISH_TAILS = frozenset((
    "a", "an", "the", "to", "of", "and", "or", "from", "in", "on", "at",
    "for", "by", "with", "is", "are", "was", "that",
))


def summary_width(text: str) -> float:
    """Width in Chinese characters: a wide glyph is 1, anything else 0.5."""
    return sum(1.0 if _WIDE_RE.match(ch) else 0.5 for ch in text)


def has_word_char(text: str) -> bool:
    """True when ``text`` contains any Unicode letter or number (``[\\p{L}\\p{N}]``)."""
    return any(unicodedata.category(ch)[0] in ("L", "N") for ch in text)


def _is_sentence_start(atom: str) -> bool:
    if not atom:
        return False
    ch = atom[0]
    cat = unicodedata.category(ch)
    return cat == "Lu" or cat[0] == "N" or ch in '"“「' or ("\u2E80" <= ch <= "\u9FFF")


def _is_address(atom: str) -> bool:
    return bool(_SITE_RE.match(atom) or _PATH_RE.match(atom))


def short_address(address: str) -> str:
    """Shorten a URL to its host (with /… if it has a path) or a path to …/<last>."""
    if _SITE_RE.match(address):
        stripped = re.sub(r"^www\.", "", _SITE_RE.sub("", address))
        name, *rest = stripped.split("/")
        return f"{name}/…" if "/".join(rest) else name
    parts = [part for part in address.split("/") if part]
    return f"…/{parts[-1]}" if len(parts) > 1 else address


def _strip_leading_marks(text: str) -> str:
    out = text.lstrip()
    while True:
        nxt = _MD_LIST_PREFIX_RE.sub("", _MD_BLOCK_PREFIX_RE.sub("", out))
        if nxt == out:
            break
        out = nxt
    return out


def strip_markdown_line(line: str) -> str:
    """Remove inline and leading markdown marks from one line while keeping bare URLs/paths."""
    out = _INLINE_IMG_RE.sub(r"\1", line)
    out = _MD_LINK_RE.sub(r"\1", out)
    out = _MD_REF_LINK_RE.sub(r"\1", out)
    out = _strip_leading_marks(out)
    out = _MD_WRAP_RE.sub(r"\2", out)
    out = _MD_DANGLING_WRAP_RE.sub("", out)
    out = _MD_ITALIC_RE.sub(r"\1", out)
    out = _MD_CODE_RE.sub(r"\1", out)
    out = _strip_leading_marks(out)
    return out.strip()


def match_picture_line(line: str) -> str | None:
    """If ``line`` is a standalone markdown image, return its trimmed alt text; else None."""
    match = _PICTURE_RE.match(line.strip())
    return match.group(1).strip() if match else None


def plain_line(text: str) -> tuple[str, str | None]:
    """The first line with words, without markdown; or ``("", alt)`` when that line is a picture."""
    first = ""
    for raw in text.splitlines():
        trimmed = raw.strip()
        if _PICTURE_RE.match(trimmed) or has_word_char(trimmed):
            first = trimmed
            break
    picture = match_picture_line(first)
    if picture is not None:
        return "", picture
    return strip_markdown_line(first), None


def summarize_image(alt: str, *, cap: float = SUMMARY_CAP) -> Summary:
    """Summarize a standalone picture, counting the localized prefix within ``cap``."""
    cleaned = strip_markdown_line(alt)
    budget = cap - IMAGE_PREFIX_WIDTH
    named = cleaned if cleaned and summary_width(cleaned) <= budget else ""
    return Summary(text=named, kind="image")


def _cut_single(atom: str, cap: float) -> str:
    """Fallback only when the very first atom alone exceeds ``cap``."""
    kept: list[str] = []
    width = 0.0
    limit = max(cap - 1.0, 0.0)
    for ch in atom:
        w = 1.0 if _WIDE_RE.match(ch) else 0.5
        if kept and width + w > limit:
            break
        kept.append(ch)
        width += w
    return f"{''.join(kept).rstrip()}…"


def _cut_back(kept: list[str], comma: int, cap: float, overflow_atom: str) -> str:
    if not kept:
        return _cut_single(overflow_atom, cap)
    to_comma = kept[:comma] if comma >= 0 else []
    words = to_comma if to_comma and summary_width("".join(to_comma)) >= cap / 2 else list(kept)
    while len(words) > 1 and (
        summary_width("".join(words).rstrip()) > cap - 1.0
        or bool(_TAIL_PUNCT_OR_SPACE_RE.match(words[-1]))
        or words[-1].lower() in _ENGLISH_TAILS
    ):
        words.pop()
    return f"{''.join(words).rstrip()}…"


def summarize_plain_line(line: str, *, cap: float = SUMMARY_CAP) -> Summary:
    """Apply the sentence-end, address-shortening, and width-cap rule to an already-plain line."""
    atoms = _ATOM_RE.findall(line)
    if len(atoms) == 1 and _is_address(atoms[0]):
        return Summary(text=short_address(atoms[0]))
    kept: list[str] = []
    width = 0.0
    comma = -1
    for at, atom in enumerate(atoms):
        if atom in _STOPS:
            suffix = atom if atom in _KEPT_STOPS else ""
            return Summary(text=f"{''.join(kept).rstrip()}{suffix}")
        if atom == ".":
            nxt = atoms[at + 1] if at + 1 < len(atoms) else None
            after = atoms[at + 2] if at + 2 < len(atoms) else None
            if nxt is None or (nxt.isspace() and (after is None or _is_sentence_start(after))):
                return Summary(text="".join(kept).rstrip())
        shown = short_address(atom) if _is_address(atom) else atom
        wide = summary_width(shown)
        if width + wide > cap:
            return Summary(text=_cut_back(kept, comma, cap, shown))
        kept.append(shown)
        width += wide
        if atom in _COMMAS:
            comma = len(kept) - 1
    return Summary(text=_TRAILING_CLAUSE_RE.sub("", "".join(kept).strip()))


def first_lines(text: str) -> list[tuple[str, str]]:
    """Keep alternatives until a line has words even without its mentions."""
    from core.mention_resolution import omit_mention_markers
    from storage import messages_service

    lines = []
    for line in messages_service._FIND_SECRET_REQ_RE.sub("", text).splitlines():
        if messages_service._FIND_MD_FENCE_RE.match(line) or messages_service._FIND_MD_REF_DEF_RE.match(line):
            continue
        picture = match_picture_line(line)
        if picture is not None:
            lines.append(("image", strip_markdown_line(picture)))
            break
        cleaned = strip_markdown_line(line)
        if cleaned:
            lines.append(("text", cleaned))
            if has_word_char(omit_mention_markers(cleaned)):
                break
    return lines


def message_lines(words: str, kind: str, body: dict) -> list[tuple[str, str]]:
    if words.strip():
        return first_lines(words)
    if kind == 'annotation':
        return [('annotation', '')]
    files = body.get('attachments')
    if isinstance(files, list) and files and isinstance(files[0], dict):
        first = files[0]
        if first.get('kind') == 'image':
            return [('image', '')]
        name = first.get('name')
        if isinstance(name, str) and name.strip():
            return [('file', name)]
    return []


def resolve_names(conn, lines, context, *, previews=(), language=None):
    """One batch for cleaned lines and any full previews, never persisted labels."""
    from core.mention_resolution import (
        ResolvedMentions,
        extract_mail_mention_addresses,
        extract_mention_candidates,
        resolve_mentions_in_conn,
    )

    if conn is None:
        return ResolvedMentions()  # Broadcast: no reader yet.
    texts = [text for candidates in lines for kind, text in candidates if kind != 'file']
    texts.extend(previews)
    found = [extract_mention_candidates(text, include_bare_sessions=True) for text in texts]
    sids, handles, names = ([name for one in found for name in one[kind]] for kind in range(3))
    mail_addrs = [addr for text in texts for addr in extract_mail_mention_addresses(text)]
    return resolve_mentions_in_conn(
        conn,
        session_ids=sids,
        bot_handles=handles,
        agent_names=names,
        mail_addresses=mail_addrs,
        authorization_context=context,
        language=language,
    )


def _literal_line(text: str) -> str:
    return _cut_single(text, SUMMARY_CAP) if summary_width(text) > SUMMARY_CAP else text


def for_reader(lines: list[tuple[str, str]], known) -> dict[str, str] | None:
    """Resolve before cutting: a private name may disappear, or a visible one may be long."""
    from core.mention_resolution import omit_mention_markers, render_mentions_as_text

    signs = None
    for kind, raw in lines:
        if kind == 'file':
            return {'text': _literal_line(raw)}
        if kind == 'annotation':
            return {'text': '', 'kind': kind}
        resolved = omit_mention_markers(render_mentions_as_text(raw, known))
        if kind == "image":
            return {"text": summarize_image(resolved).text, "kind": "image"}
        if has_word_char(resolved):
            return {"text": summarize_plain_line(resolved).text}
        if resolved.strip() and signs is None:
            signs = {'text': _literal_line(resolved.strip())}
    return signs


def summarize(text: str, *, cap: float = SUMMARY_CAP) -> Summary:
    """Summarize raw message text into a short topic-row summary."""
    line, picture = plain_line(text)
    if picture is not None:
        return summarize_image(picture, cap=cap)
    return summarize_plain_line(line, cap=cap)
