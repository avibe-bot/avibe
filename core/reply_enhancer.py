"""Reply parser for silent blocks, file attachments, and quick-reply buttons.

Extracts special syntaxes from agent reply text:

1. **Silent blocks** – ``<silent>...</silent>`` sections that are never forwarded
   to the IM user. If nothing remains after stripping them, no message is sent.

2. **File links** – Markdown links whose URL starts with ``file://``
   e.g. ``[screenshot](file:///tmp/shot.png)``

3. **Quick-reply buttons** – A trailing row of ``[button text]`` tokens
   separated by ``|``. The preferred form starts with a ``---`` separator;
   pipe-separated rows are also accepted without it for compatibility.
   e.g. ``---\\n[👌好的] | [✅提交PR] | [先review一下]``
"""

from __future__ import annotations

import logging
import ntpath
import os
import re
import unicodedata
from bisect import bisect_left
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from markdown_it import MarkdownIt
from markdown_it.common.normalize_url import validateLink as _validate_markdown_link
from markdown_it.common.utils import ESCAPE_CHAR, isStrSpace, unescapeAll
from markdown_it.common.html_re import HTML_TAG_RE
from markdown_it.rules_inline.autolink import AUTOLINK_RE, EMAIL_RE
from markdown_it.rules_inline.autolink import autolink as _commonmark_autolink
from markdown_it.rules_inline.backticks import backtick as _commonmark_backtick
from markdown_it.rules_inline.entity import entity as _commonmark_entity
from markdown_it.rules_inline.html_inline import html_inline as _commonmark_html_inline
from markdown_it.rules_inline.image import image as _commonmark_image
from markdown_it.rules_inline.link import link as _commonmark_link
from markdown_it.rules_inline.state_inline import StateInline
from markdown_it.rules_block.reference import reference as _commonmark_reference
from markdown_it.rules_block.state_block import StateBlock
from markdown_it.token import Token

logger = logging.getLogger(__name__)
# Block consumers use source maps/content/levels, never parsed inline children.
_BLOCK_MARKDOWN = MarkdownIt("commonmark").disable("inline")
_INLINE_MARKDOWN = MarkdownIt("commonmark")
_INLINE_CODE_RANGES_KEY = "avibe_inline_code_ranges"
_INLINE_ANGLE_RANGES_KEY = "avibe_inline_angle_ranges"
_INLINE_SILENT_RANGES_KEY = "avibe_inline_silent_ranges"
_FILE_LINK_CAPTURES_KEY = "avibe_file_link_captures"
_LINK_CAPTURES_KEY = "avibe_link_captures"
_UNIT_CAPTURES_KEY = "avibe_unit_captures"
_DEFINITION_LINES_KEY = "avibe_definition_lines"
_RAW_HTML_CAPTURES_KEY = "avibe_raw_html_captures"


def _track_inline_code(state: StateInline, silent: bool) -> bool:
    """Record source ranges accepted by the CommonMark backtick rule."""
    start = state.pos
    token_count = len(state.tokens)
    matched = _commonmark_backtick(state, silent)
    if (
        matched
        and not silent
        and any(token.type == "code_inline" for token in state.tokens[token_count:])
    ):
        state.env.setdefault(_INLINE_CODE_RANGES_KEY, []).append(
            (start, state.pos)
        )
    return matched


def _skip_inline_angle_token(state: StateInline, silent: bool) -> bool:
    """Skip a prevalidated raw-HTML or autolink token."""
    token_end = state.env.get(_INLINE_ANGLE_RANGES_KEY, {}).get(state.pos)
    if token_end is None or token_end > state.posMax:
        return False
    if not silent:
        state.pending += state.src[state.pos:token_end]
    state.pos = token_end
    return True


def _skip_silent_control(state: StateInline, silent: bool) -> bool:
    """Keep real control contents from influencing inline Markdown parsing."""
    token_end = state.env.get(_INLINE_SILENT_RANGES_KEY, {}).get(state.pos)
    if token_end is None or token_end > state.posMax:
        return False
    if not silent:
        state.pending += state.src[state.pos:token_end]
    state.pos = token_end
    return True


def _validate_file_link_locally(url: str) -> bool:
    """Allow file links only in the reply parser's isolated MarkdownIt."""
    return url.strip().casefold().startswith("file:") or _validate_markdown_link(url)


def _capture_file_link_rule(rule, *, is_image: bool):
    """Wrap a CommonMark rule and record its accepted source ownership."""

    def capture(state: StateInline, silent: bool) -> bool:
        start = state.pos
        token_start = len(state.tokens)
        matched = rule(state, silent)
        if not matched or silent:
            return matched

        href = None
        for token in state.tokens[token_start:]:
            if is_image and token.type == "image":
                href = token.attrGet("src")
                break
            if not is_image and token.type == "link_open":
                href = token.attrGet("href")
                break
        if not isinstance(href, str) or not href.casefold().startswith("file:"):
            return matched

        bracket_start = start + (1 if is_image else 0)
        label_start = bracket_start + 1
        label_end = state.md.helpers.parseLinkLabel(
            state,
            bracket_start,
            not is_image,
        )
        pos = label_end + 1
        if label_end < 0 or pos >= state.posMax or state.src[pos] != "(":
            return matched
        pos += 1
        while pos < state.posMax:
            char = state.src[pos]
            if not isStrSpace(char) and char != "\n":
                break
            pos += 1
        destination_start = pos
        destination = state.md.helpers.parseLinkDestination(
            state.src,
            destination_start,
            state.posMax,
        )
        if not destination.ok:
            return matched
        destination_end = destination.pos
        if state.src[destination_start : destination_start + 1] == "<":
            destination_start += 1
            destination_end -= 1
        state.env.setdefault(_FILE_LINK_CAPTURES_KEY, []).append(
            (
                start,
                state.pos,
                is_image,
                label_start,
                label_end,
                destination_start,
                destination_end,
            )
        )
        return matched

    return capture


def _capture_inline_link(rule):
    """Wrap the CommonMark link rule and record the whole unit it accepted.

    A link is one thing to a reader: a label to tap and an address the tap
    goes to. Recording only the address leaves the brackets around it for
    someone else's parser to pair up, so the label and the offset just past
    the closing ``)`` are recorded with it.
    """

    def capture(state: StateInline, silent: bool) -> bool:
        start = state.pos
        matched = rule(state, silent)
        if not matched or silent:
            return matched
        end = state.pos
        label_end = state.md.helpers.parseLinkLabel(state, start, True)
        pos = label_end + 1
        if label_end < 0 or pos >= state.posMax or state.src[pos] != "(":
            # A reference link (``[label][ref]``) spells no destination of its
            # own, and the renderer this answers for does not read one either.
            return matched
        pos += 1
        while pos < state.posMax and (
            isStrSpace(state.src[pos]) or state.src[pos] == "\n"
        ):
            pos += 1
        destination = state.md.helpers.parseLinkDestination(
            state.src,
            pos,
            state.posMax,
        )
        if destination.ok:
            state.env.setdefault(_LINK_CAPTURES_KEY, []).append(
                (
                    start,
                    end,
                    start + 1,
                    label_end,
                    pos,
                    destination.pos,
                    destination.str,
                )
            )
        return matched

    return capture


_INLINE_MARKDOWN.inline.ruler.disable(["autolink", "html_inline"])
_INLINE_MARKDOWN.inline.ruler.before(
    "backticks",
    "avibe_angle_token",
    _skip_inline_angle_token,
)
_INLINE_MARKDOWN.inline.ruler.before(
    "avibe_angle_token",
    "avibe_silent_control",
    _skip_silent_control,
)
_INLINE_MARKDOWN.inline.ruler.at("backticks", _track_inline_code)

_FILE_LINK_MARKDOWN = MarkdownIt("commonmark")
_FILE_LINK_MARKDOWN.validateLink = _validate_file_link_locally
_FILE_LINK_MARKDOWN.inline.ruler.at(
    "link",
    _capture_file_link_rule(_commonmark_link, is_image=False),
)
_FILE_LINK_MARKDOWN.inline.ruler.at(
    "image",
    _capture_file_link_rule(_commonmark_image, is_image=True),
)

_LINK_MARKDOWN = MarkdownIt("commonmark")
_LINK_MARKDOWN.inline.ruler.at("link", _capture_inline_link(_commonmark_link))


def _capture_markdown_unit(rule, *, is_image: bool = False, is_autolink: bool = False):
    """Wrap a CommonMark link/image/autolink rule and record what it displays.

    A reader is shown a link's label and an image's alt text; the address, the
    title, and the identifier that names a definition are the spelling that
    puts them there, and nothing a reader can be handed goes in them. Which of
    the two a given span is depends entirely on the form the parser matched, so
    the form is read back from the source the parser just accepted: a ``(``
    after the label is an inline destination, a second non-empty ``[`` is an
    explicit reference identifier, and anything else is a collapsed or shortcut
    reference whose label is *also* its identifier - shown to the reader and
    read back by the parser, so it belongs to both and may not be rewritten.

    The spans are recorded for every unit the parser accepts, nested ones
    included, because an image inside a link is two units and only the outer
    one has an end a following sibling can be written after.
    """

    def capture(state: StateInline, silent: bool) -> bool:
        start = state.pos
        matched = rule(state, silent)
        if not matched or silent:
            return matched
        end = state.pos
        if is_autolink:
            # ``<https://example.com>`` is an address that happens to be shown.
            # There is no label beside it to write anything into.
            captured = (start, end, -1, -1, start, end)
        else:
            label_end = state.md.helpers.parseLinkLabel(
                state, start + (1 if is_image else 0), not is_image
            )
            if label_end < 0:
                return matched
            label_start = start + (2 if is_image else 1)
            after = label_end + 1
            following = state.src[after] if after < state.posMax else ""
            if following == "(":
                captured = (start, end, label_start, label_end, after + 1, end - 1)
            elif following == "[" and end - after > 2:
                captured = (start, end, label_start, label_end, after, end)
            else:
                captured = (start, end, -1, -1, start, end)
        state.env.setdefault(_UNIT_CAPTURES_KEY, []).append(captured)
        return matched

    return capture


def _capture_raw_html(state: StateInline, silent: bool) -> bool:
    """Run the CommonMark inline HTML rule and record the span it accepted.

    A tag, comment, processing instruction, declaration or CDATA section is
    handed to the renderer as raw HTML, not as Markdown: nothing inside it is
    ever shown to a reader as a link. Text *between* two tags is ordinary
    inline content and is not part of the span.
    """
    start = state.pos
    matched = _commonmark_html_inline(state, silent)
    if matched and not silent:
        state.env.setdefault(_RAW_HTML_CAPTURES_KEY, []).append((start, state.pos))
    return matched


def _capture_reference_definition(rule):
    """Wrap the CommonMark reference rule and record the lines it swallowed.

    A link reference definition emits no token of its own: the block parser
    reads it, files the address under its identifier, and moves on. The lines
    are still in the source though, and every character of them - identifier,
    address, title - is spelling the reader is never shown.
    """

    def capture(
        state: StateBlock, start_line: int, end_line: int, silent: bool
    ) -> bool:
        matched = rule(state, start_line, end_line, silent)
        if matched and not silent:
            state.env.setdefault(_DEFINITION_LINES_KEY, []).append(
                (start_line, state.line)
            )
        return matched

    return capture


_UNIT_MARKDOWN = MarkdownIt("commonmark")
# An attachment is written as an ordinary link, and CommonMark's default
# validator refuses ``file:`` outright - so without the reply parser's own
# acceptance rule this scan does not see one at all, and anything placed
# relative to "the enclosing unit" would be placed inside an attachment's label
# instead of after it. That nests a link in a link, which CommonMark does not
# allow: the outer unit stops being a link and its brackets become text the
# reader is shown.
_UNIT_MARKDOWN.validateLink = _validate_file_link_locally
_UNIT_MARKDOWN.inline.ruler.at("link", _capture_markdown_unit(_commonmark_link))
_UNIT_MARKDOWN.inline.ruler.at(
    "image", _capture_markdown_unit(_commonmark_image, is_image=True)
)
_UNIT_MARKDOWN.inline.ruler.at(
    "autolink", _capture_markdown_unit(_commonmark_autolink, is_autolink=True)
)
_UNIT_MARKDOWN.inline.ruler.at("html_inline", _capture_raw_html)

# Definitions are a block-level fact, and the identifiers they file are what
# lets the inline pass tell a reference link from bracketed prose.
_UNIT_BLOCK_MARKDOWN = MarkdownIt("commonmark").disable("inline")
_UNIT_BLOCK_MARKDOWN.validateLink = _validate_file_link_locally
_UNIT_BLOCK_MARKDOWN.block.ruler.at(
    "reference", _capture_reference_definition(_commonmark_reference)
)

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class FileLink:
    """A file reference extracted from agent reply text."""

    label: str  # Markdown link text (e.g. "screenshot")
    path: str  # Absolute local path (e.g. "/tmp/shot.png")
    is_image: bool = False  # True when parsed from ![alt](file://...)


@dataclass
class QuickReplyButton:
    """A quick-reply button extracted from the trailing block."""

    text: str  # Button label / reply text (e.g. "👌好的" or "好的")


@dataclass
class SecretRequest:
    """A ``$<NAME>`` dynamic-ask marker found in agent reply text (Vaults).

    The agent writes ``$<openAiKey>`` to ask the user for a secret; the value is
    filled through a trusted UI channel, never the chat. The marker stays in ``.text``
    so the web transcript can render it as a secure input card; IM replaces it with a
    deep link in the platform formatter.
    """

    name: str


@dataclass
class EnhancedReply:
    """Result of processing an agent reply through the enhancer."""

    text: str  # Cleaned message text (envelopes, file links & button block removed)
    visible_text: str = ""  # Source text after silent controls and envelopes are removed
    files: List[FileLink] = field(default_factory=list)
    buttons: List[QuickReplyButton] = field(default_factory=list)
    secret_requests: List[SecretRequest] = field(default_factory=list)


@dataclass(frozen=True)
class _FileLinkMatch:
    """Small match-compatible value shared by the regex and angle scanner."""

    source: str
    start_offset: int
    end_offset: int
    bang: str
    label: str
    url: str
    label_start_offset: int
    label_end_offset: int
    url_start_offset: int
    url_end_offset: int

    def start(self, group: int | None = None) -> int:
        if group in (None, 0):
            return self.start_offset
        if group == 1:
            return self.start_offset
        if group == 2:
            return self.label_start_offset
        if group == 3:
            return self.url_start_offset
        raise IndexError(group)

    def end(self, group: int | None = None) -> int:
        if group in (None, 0):
            return self.end_offset
        if group == 1:
            return self.start_offset + len(self.bang)
        if group == 2:
            return self.label_end_offset
        if group == 3:
            return self.url_end_offset
        raise IndexError(group)

    def group(self, *groups: int) -> str | tuple[str, ...]:
        values = (self.source, self.bang, self.label, self.url)
        if not groups:
            return self.source
        selected = tuple(values[group] for group in groups)
        return selected[0] if len(selected) == 1 else selected

    def groups(self) -> tuple[str, str, str]:
        return self.bang, self.label, self.url


# ---------------------------------------------------------------------------
# Regex patterns
# ---------------------------------------------------------------------------

# Matches the quick-reply button block at the end of the text.
# A horizontal rule (``---``) on its own line, followed by bracket buttons.
# Accept link-formatted variants defensively because agents routinely wrap a
# quick-reply label in a link — the label stays the payload, the URL is dropped.
# Tolerated link forms: plain Markdown ``[label](https://…)``, Slack-escaped
# ``[label](<https://…>)``, and Slack autolink ``<https://…|label>``. Only
# ``http(s)`` targets count as real links (a bare ``[label](foo)`` is left alone).
# Placeholder targets — ``[label](#)``, ``[label](#anchor)``, ``[label]()`` —
# point nowhere in a chat message, so they are read exactly like a bare
# ``[label]`` token; the link-only guards below apply to real links only.
#
# ``_PLAIN_URL`` allows one level of balanced parentheses (e.g. Wikipedia
# ``…/A_(B)``) like ``_FILE_LINK_RE`` does, so such a URL doesn't truncate at the
# first ``)`` and drop the rest of the button group.
_PLAIN_URL = r"https?://(?:[^()\s]|\([^()]*\))+"
_PLACEHOLDER_TARGET = r"(?:#[^()\s]*)?"
# Optional link wrapper after a ``[label]`` token: ``(<https://…>)``,
# ``(https://…)``, or a placeholder ``(#…)`` / ``()``.
_LINK_SUFFIX = (
    r"(?:\((?:<https?://[^>\n]+>|" + _PLAIN_URL + r"|" + _PLACEHOLDER_TARGET + r")\))?"
)

# Each blank between two tokens has ONE place in the expression. With two, a text that ends in anything else than a
# button is tried in every combination: "---" and a line with 22 footnotes took 0.7 s, two more four times as long,
# and every reply of every backend goes through here on the event loop.
_BUTTON_BLOCK_RE = re.compile(
    r"\n-{3,}[^\S\n]*\n"  # --- separator line
    r"(\s*(?:(?:\[[^\]]+\]" + _LINK_SUFFIX + r"|<https?://[^|>\n]+\|[^>\n]+>)\s*(?:[|｜]\s*)?)+)"  # button tokens
    r"$",  # end of string
)

# Compatibility form for replies that omit the ``---`` line. Keep this more
# restrictive than the preferred form: it must be one trailing line with at
# least two tokens and an explicit pipe, so ordinary ``[bracketed text]`` and
# reference links remain message content.
_BUTTON_LINE_TOKEN = (
    r"(?:\[[^\]\r\n]+\]"
    + _LINK_SUFFIX
    + r"|<https?://[^|>\r\n]+\|[^>\r\n]+>)"
)
_UNSEPARATED_BUTTON_ROW_RE = re.compile(
    r"\r?\n"
    r"([ \t]*"
    + _BUTTON_LINE_TOKEN
    + r"[ \t]*(?:[|｜][ \t]*"
    + _BUTTON_LINE_TOKEN
    + r"[ \t]*)+(?:[|｜][ \t]*)?)"
    r"(?:\r?\n[ \t]*)*$"
)

# Individual button tokens. Link variants are accepted for compatibility only;
# the bracket label (or Slack link text) remains the quick-reply payload.
_BUTTON_TOKEN_RE = re.compile(
    r"\[([^\]]+)\]" + _LINK_SUFFIX + r"|<https?://[^|>\n]+\|([^>\n]+)>"
)

# A block that is *only* plain ``[label](https://…)`` links (one or more, with no
# ``|``/``｜`` separator and no bare/angle/Slack token) is a genuine reference-link
# section, not a button group — see ``_extract_buttons``. Plain links become
# buttons only when an explicit separator or another unambiguous token is present.
# (Detection matches the whole block instead of scanning for ``|``, which a URL
# may itself contain.)
_PLAIN_LINKS_ONLY_RE = re.compile(r"\s*(?:\[[^\]]+\]\(" + _PLAIN_URL + r"\)\s*)+")
_LINK_ONLY_BUTTON_ROW_RE = re.compile(
    r"\s*(?:\[[^\]\r\n]+\]\((?:<https?://[^>\r\n]+>|"
    + _PLAIN_URL
    + r")\)|<https?://[^|>\r\n]+\|[^>\r\n]+>)\s*"
    r"(?:[|｜]\s*(?:\[[^\]\r\n]+\]\((?:<https?://[^>\r\n]+>|"
    + _PLAIN_URL
    + r")\)|<https?://[^|>\r\n]+\|[^>\r\n]+>)\s*)+"
)


def _is_markdown_table_delimiter_line(line: str) -> bool:
    """Return whether *line* is a Markdown table delimiter row."""
    if "|" not in line:
        return False
    cells = line.strip().strip("|").split("|")
    return len(cells) >= 2 and all(
        re.fullmatch(r"\s*:?\-+:?\s*", cell) for cell in cells
    )


def _is_markdown_table_delimiter_before(markdown_mask: str, start: int) -> bool:
    """Return whether a separator-free row belongs to the preceding table."""
    prefix = markdown_mask[:start]
    if prefix.endswith("\n"):
        return False
    lines = prefix.splitlines()
    if not lines or "|" not in lines[-1]:
        return False

    # Walk through contiguous table rows so the final row of a multi-row table
    # is not mistaken for a quick-reply footer.
    index = len(lines) - 1
    while index >= 0 and "|" in lines[index]:
        if _is_markdown_table_delimiter_line(lines[index]):
            return index > 0 and "|" in lines[index - 1]
        index -= 1
    return False


def _markdown_container_level_at(text: str, start: int) -> int:
    """Return the CommonMark container nesting level for a candidate row."""
    newline = re.match(r"\r\n|\r|\n", text[start:])
    if newline is None:
        return 0

    line_offsets = [0]
    line_offsets.extend(
        match.end() for match in re.finditer(r"\r\n|\r|\n", text)
    )
    candidate_position = start + newline.end()
    line_index = bisect_left(line_offsets, candidate_position + 1) - 1
    for token in _BLOCK_MARKDOWN.parse(text):
        if (
            token.type == "inline"
            and token.map is not None
            and token.map[0] <= line_index < token.map[1]
        ):
            return token.level
    return 0

# Silent output blocks are intentionally simple and model-facing. Once a real
# opener is found outside code, its contents are opaque until the closing tag.
_SILENT_OPEN_PREFIX_RE = re.compile(r"<silent\b", re.IGNORECASE)
_SILENT_CLOSE_RE = re.compile(r"</silent\s*>", re.IGNORECASE)
_RAW_HTML_OPEN_TAG_RE = re.compile(
    r"""<[A-Za-z][A-Za-z0-9-]*"""
    r"""(?:[ \t\n\f\r]+[A-Za-z_:][A-Za-z0-9_.:-]*"""
    r"""(?:[ \t\n\f\r]*=[ \t\n\f\r]*"""
    r"""(?:[^"'=<>`\x00-\x20]+|'[^']*'|"[^"]*"))?)*"""
    r"""[ \t\n\f\r]*/?>"""
)
_RAW_HTML_CLOSE_TAG_RE = re.compile(
    r"</[A-Za-z][A-Za-z0-9-]*[ \t\n\f\r]*>"
)

# Dynamic secret-ask markers: ``$<openAiKey>`` (case-preserving shell name). Matched only
# outside fenced/inline code so a marker shown in an example isn't treated as a real
# request — code spans are masked first.
_SECRET_REQUEST_RE = re.compile(r"\$<([A-Za-z_][A-Za-z0-9_]*)>")

# A message envelope is deliberately line-oriented. Matching is first done against
# the Markdown mask, so examples in fenced or inline code cannot become metadata.
_ENVELOPE_LINE_RE = re.compile(r"^[ \t]*<envelope\b[^\r\n]*(?=\r?$)", re.MULTILINE)
_ENVELOPE_SYNTAX_RE = re.compile(
    r'^[ \t]*<envelope\b(?P<attrs>(?:[ \t]+[A-Za-z_][A-Za-z0-9_-]*="[^"]*")*)[ \t]*/>[ \t]*$'
)
_ENVELOPE_ATTR_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_-]*)="([^"]*)"')
_ENVELOPE_ALLOWED_ATTRS = frozenset({"subject", "closes", "expects", "when"})


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def process_reply(
    text: str,
    *,
    include_quick_replies: bool = True,
    allow_unseparated_quick_replies: bool = True,
    keep_file_links: bool = False,
) -> EnhancedReply:
    """Parse *text* and return an ``EnhancedReply``.

    The returned ``.text`` has envelope/file-link markup converted or removed and
    the trailing button block stripped when quick replies are enabled.

    When *keep_file_links* is True the ``file://`` markdown is left intact in the
    returned text (the links are still reported in ``.files``). The avibe
    workbench needs the links in place so it can rewrite them to media-proxy URLs
    for inline rendering; IM keeps the default (links stripped to plain labels and
    uploaded to the platform separately).

    ``allow_unseparated_quick_replies`` gates only the compatibility syntax;
    explicit ``---`` button blocks retain their existing behavior.
    """
    text, markdown_mask = _strip_silent_blocks_with_mask(text)
    text, markdown_mask = _strip_legacy_envelope(text, markdown_mask)
    visible_text = text
    secret_requests = _extract_secret_requests(text, markdown_mask)
    files = _extract_file_links(text, markdown_mask)
    if keep_file_links or not files:
        text_no_files = text
        mask_no_files = markdown_mask
    else:
        text_no_files, mask_no_files = _strip_file_links_with_mask(
            text,
            markdown_mask,
        )
    if include_quick_replies:
        buttons, text_clean = _extract_buttons(
            text_no_files, mask_no_files, allow_unseparated=allow_unseparated_quick_replies,
        )
    else:
        buttons, text_clean = [], text_no_files
    return EnhancedReply(
        text=text_clean.rstrip(),
        visible_text=visible_text,
        files=files,
        buttons=buttons,
        secret_requests=secret_requests,
    )


def _strip_legacy_envelope(
    text: str, markdown_mask: str
) -> tuple[str, str]:
    """Hide retired declarations for as long as old replies can be displayed.

    A second well-formed line deliberately disables extraction for the whole
    message. Malformed lines remain ordinary message text so an author can see
    and correct them. Never inspect the button grammar before removing the line:
    the declaration may itself contain button labels and separators.
    """
    candidate = _find_envelope_candidate(text, markdown_mask)
    if candidate is None:
        return text, markdown_mask
    start, end = candidate
    # Keep one newline before a bodyless rule: the existing button grammar
    # starts with it. Otherwise remove exactly the declaration's source line.
    after = end + (2 if text.startswith("\r\n", end) else int(text.startswith("\n", end)))
    if start or not text.startswith("---", after):
        end = after
    return text[:start] + text[end:], markdown_mask[:start] + markdown_mask[end:]


def _find_envelope_candidate(
    text: str, markdown_mask: str,
) -> tuple[int, int] | None:
    """Find one valid top-level envelope without mutating its source."""
    if "<envelope" not in markdown_mask:
        return None
    line_offsets = [0]
    line_offsets.extend(match.end() for match in re.finditer(r"\r\n|\r|\n", text))
    block_tokens = _BLOCK_MARKDOWN.parse(text)
    candidate = None
    for masked_match in _ENVELOPE_LINE_RE.finditer(markdown_mask):
        start, end = masked_match.span()
        source_line = text[start:end]
        syntax_match = _ENVELOPE_SYNTAX_RE.fullmatch(source_line)
        if syntax_match is None:
            continue
        candidate_line = bisect_left(line_offsets, start + 1) - 1
        blocked = False
        for token in block_tokens:
            if token.map is None or not (token.map[0] <= candidate_line < token.map[1]):
                continue
            block_start = line_offsets[token.map[0]]
            if token.type == "inline" and token.level > 1:
                blocked = True
                break
            if token.type == "html_block":
                # CommonMark groups adjacent declarations in one HTML block.
                # A valid top-level envelope is not an enclosing HTML example.
                starts_with_envelope = candidate is not None and candidate[0] == block_start
                if token.level > 0 or (block_start < start and not starts_with_envelope):
                    blocked = True
                    break
        if blocked:
            continue
        attrs: dict[str, str] = {}
        duplicate = False
        unknown = False
        for name, value in _ENVELOPE_ATTR_RE.findall(syntax_match.group("attrs")):
            if name in attrs:
                duplicate = True
                break
            if name not in _ENVELOPE_ALLOWED_ATTRS:
                unknown = True
            attrs[name] = value
        subject = _clean_envelope_value(attrs.get("subject", ""))
        closes = _clean_envelope_value(attrs.get("closes", ""))
        if duplicate or unknown or (not subject and not closes):
            continue
        if candidate is not None:
            return None
        candidate = start, end
    return candidate


def _clean_envelope_value(value: str) -> str:
    """Remove controls, invisible formatting, and PUA characters from a title."""
    without_controls = "".join(
        char
        for char in value
        if char.isspace()
        or not (
            unicodedata.category(char) in {"Cc", "Cs", "Co"}
            or (unicodedata.category(char) == "Cf" and char not in {"\u200c", "\u200d"})
        )
    )
    return " ".join(without_controls.split())


def references(text: str) -> Tuple[List[FileLink], List[SecretRequest]]:
    """The files and the requests for a secret in words as they stand: no control is taken out of them first."""
    return (_extract_file_links(text) if "[" in text else []), _extract_secret_requests(text)


def strip_file_links(text: str) -> str:
    """Remove ``file://`` markdown URLs while preserving the surrounding text."""
    files = _extract_file_links(text)
    if not files:
        return text
    return _strip_file_links(text)


def without_file_lines(text: str, shows_title: Callable[..., bool]) -> str:
    """Without the lines that hold nothing but files the app names itself (``shows_title`` of its client): the file follows the
    words, and its name would stand there twice. In a sentence, a list or a table the name belongs to what is said."""
    def named(match) -> bool:
        return all(shows_title(each.label, each.path, is_image=each.is_image) for each in _extract_file_links(match.group()))

    spans = [(match.start(), match.end()) for match in _file_link_matches(text) if named(match)] if "file://" in text else []
    kept: List[str] = []
    at, dropped = 0, False
    for line in text.splitlines(keepends=True):
        links = [(a - at, b - at) for a, b in spans if at <= a and b <= at + len(line)]
        at += len(line)
        rest = line
        for a, b in reversed(links):
            rest = rest[:a] + rest[b:]
        if rest.strip():
            dropped = False
        elif links or dropped and not (kept and kept[-1].strip()):  # The blank line behind it goes along, or two would stand there.
            dropped = True
            continue
        kept.append(line)
    return "".join(kept)


def add_reply_attachments(text: str, links: str) -> str:
    """Add generated file links before an existing trailing quick-reply group."""
    if not links:
        return text
    ranges, mask = _reply_markdown_source(text)
    visible = _remove_ranges(text, ranges) if ranges else text
    body, mask = (
        _trim_blank_boundary_lines_with_mask(visible, _remove_ranges(mask, ranges))
        if ranges else (text, mask)
    )
    body_source = body
    envelope_candidate = _find_envelope_candidate(body_source, mask)
    envelope_range = None
    if envelope_candidate is not None:
        envelope_start, envelope_end = envelope_candidate
        remove_end = envelope_end + (
            2 if body_source.startswith("\r\n", envelope_end)
            else int(body_source.startswith("\n", envelope_end))
        )
        if envelope_start == 0 and body_source.startswith("---", remove_end):
            remove_end = envelope_end
        envelope_range = (envelope_start, remove_end)
        body = _remove_ranges(body_source, [envelope_range])
        mask = _remove_ranges(mask, [envelope_range])
    buttons, prefix = _extract_buttons(body, mask)
    if not buttons:
        return f"{text.rstrip()}\n\n{links}"

    # Insert into the original source so its silent controls and envelope still
    # reach the dispatcher intact. Map the cut through trimming, envelope
    # removal, and silent-control removal.
    cut = len(prefix)
    if envelope_range is not None and envelope_range[0] <= cut:
        cut += envelope_range[1] - envelope_range[0]
    cut += visible.index(body_source)
    for start, end in ranges:
        if start > cut:
            break
        cut += end - start
    return f"{text[:cut].rstrip()}\n\n{links}\n{text[cut:]}"


def strip_silent_blocks(text: str) -> str:
    """Remove silent directives outside Markdown code spans and fences."""
    return _strip_silent_blocks_with_mask(text)[0]


#: A whole envelope is taken in one piece: what its values quote opens nothing.
_CONTROL_RE = re.compile(
    r'(?P<whole><envelope(?:[ \t]+[A-Za-z_][A-Za-z0-9_-]*="[^"\r\n]*")*[ \t]*/>)|<(?:silent|envelope)(?![\w-])',
    re.IGNORECASE,
)
#: The name of a control cut at the very end, down to two letters of it, or its closing tag.
_CUT_CONTROL_NAME_RE = re.compile(
    r"</?(?:si(?:l(?:en?)?)?|en(?:v(?:e(?:l(?:op?)?)?)?)?|(?<=/)(?:silent|envelope)\s*)\Z", re.IGNORECASE
)


def strip_cut_controls(text: str) -> str:
    """What a reader may see of an answer that broke off, which can end anywhere inside a private control.

    From a ``<silent`` or ``<envelope`` that is no complete, well-formed tag, everything goes: better a few
    harmless words lost than a private one shown.
    """
    visible, markdown_mask = _strip_silent_blocks_with_mask(text)
    cut = _cut_reply_control(markdown_mask)
    return visible[:cut.start()].rstrip() if cut else visible


def _cut_reply_control(markdown_mask: str) -> re.Match[str] | None:
    cut = next((control for control in _CONTROL_RE.finditer(markdown_mask) if not control["whole"]), None)
    if cut:
        return cut
    # Only an interrupted name directly against a backtick can be an open
    # inline example. A stray backtick never exempts attributes or private prose.
    cut = _CUT_CONTROL_NAME_RE.search(markdown_mask)
    if cut and cut.start() and markdown_mask[cut.start() - 1] == "`":
        return None
    return cut


def resumed_control_cut(previous: str, resumed: str, *, interrupted: bool) -> tuple[int, str]:
    """Return the private span length and a content-free parser checkpoint for another cut."""
    if not any(name in previous.lower() for name in ("<si", "<en")):
        return 0, ""
    visible, mask, open_silent = _control_boundary(previous)
    if open_silent:
        end = _SILENT_CLOSE_RE.search(resumed)
        # The request contains only visible prose. A fresh answer need not finish the
        # hidden block. A new opener owns its own closer, never the previous cut's.
        if _SILENT_OPEN_PREFIX_RE.search(resumed, 0, end.start() if end else len(resumed)):
            return 0, ""
        if not end:
            # Only a completed answer can safely restart with unmarked prose.
            return (len(resumed), "<silent>") if interrupted else (0, "")
        return end.end(), ""
    cut = _cut_reply_control(mask)
    if cut and cut.group().lower().startswith(("<si", "<en")):
        fragment = visible[cut.start():]
        joined = fragment + resumed
        name = "<silent" if fragment.lower().startswith("<si") else "<envelope"
        if name.startswith(joined.lower()):
            return (len(resumed), joined.lower()) if interrupted else (0, "")
        if name == "<envelope":
            if end := resumed_envelope_length(fragment, resumed):
                return end, ""
            if interrupted and (state := _unfinished_envelope(joined)):
                return len(resumed), state
            return 0, ""
        # Complete openers belong to the block parser above. Only a cut
        # before the opening angle closes can consume text from this response.
        if ">" in fragment or not _SILENT_OPEN_PREFIX_RE.match(joined):
            return 0, ""
        angle = joined.find(">")
        if angle < 0:
            return (len(resumed), "<silent ") if interrupted else (0, "")
        if close := _SILENT_CLOSE_RE.search(joined, angle + 1):
            return close.end() - len(fragment), ""
        return len(resumed), "<silent>"
    return 0, ""


def _unfinished_envelope(joined: str) -> str:
    """Represent an unfinished opener by an equivalent prefix without any user data."""
    if not re.match(r"<envelope(?=[ \t/])", joined, re.I):
        return ""
    # Skip completed attributes, including quoted angles. Keep only the grammar
    # position of the last token, never the original attribute name or value.
    rest = joined[len("<envelope"):]
    attrs = re.match(r'(?:[ \t]+[A-Za-z_][A-Za-z0-9_-]*="[^"\r\n]*")*[ \t]*', rest)
    tail = rest[attrs.end():]
    if tail in ("", "/"):
        return "<envelope " + tail
    if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]*(?:=(?:"[^"\r\n]*)?)?', tail):
        if '"' in tail:
            return '<envelope x="'
        return "<envelope x=" if tail.endswith("=") else "<envelope x"
    return ""


def split_cut_envelope(text: str) -> tuple[str, str] | None:
    """Separate a trailing, interrupted envelope from the prose that preceded it."""
    visible, markdown_mask = _strip_silent_blocks_with_mask(text)
    cut = _cut_reply_control(markdown_mask)
    if cut and cut.group().lower().startswith("<en"):
        return visible[:cut.start()], visible[cut.start():]
    return None


def resumed_envelope_length(fragment: str, resumed: str) -> int:
    """How much of a resumed reply belongs to the proven, previously cut envelope."""
    match = _CONTROL_RE.match(fragment + resumed)
    if match is None or not match["whole"] or match.end() <= len(fragment):
        return 0
    end = match.end() - len(fragment)
    if after := re.match(r"[ \t]*(?:\r\n|\n)", resumed[end:]):
        end += after.end()
    return end


def _strip_silent_blocks_with_mask(text: str) -> Tuple[str, str]:
    """Remove controls and retain the original Markdown eligibility mask."""
    visible, mask, _ = _control_boundary(text)
    return visible, mask


def _control_boundary(text: str) -> tuple[str, str, bool]:
    """Remove silent spans from both sources before looking for a trailing control."""
    ranges, markdown_mask = _reply_markdown_source(text)
    if not ranges:
        return text, markdown_mask, False
    start, end = ranges[-1]
    open_silent = end == len(text) and not _SILENT_CLOSE_RE.search(text, text.index(">", start) + 1)
    cleaned = _remove_ranges(text, ranges)
    cleaned_mask = _remove_ranges(markdown_mask, ranges)
    visible, mask = _trim_blank_boundary_lines_with_mask(cleaned, cleaned_mask)
    return visible, mask, open_silent


def _reply_markdown_source(text: str) -> Tuple[List[Tuple[int, int]], str]:
    if not text:
        return [], text
    if "<silent" not in text.lower():
        return [], mask_markdown_code(text)
    return _silent_control_ranges_and_mask(text, _silent_control_candidates(text))


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _extract_file_links(
    text: str,
    markdown_mask: str | None = None,
) -> List[FileLink]:
    """Return ``FileLink`` instances found outside Markdown code."""
    results: List[FileLink] = []
    for match in _file_link_matches(text, markdown_mask):
        bang, label, url = match.groups()
        parsed = _parse_file_uri(url)
        if parsed.scheme.casefold() != "file":
            continue
        path = _file_uri_to_local_path(parsed)
        if not os.path.isabs(path):
            logger.warning("Skipping non-absolute file link: %s", url)
            continue
        results.append(FileLink(label=label, path=path, is_image=(bang == "!")))
    return results


def _file_uri_to_local_path(parsed) -> str:
    """Convert a parsed file URI into a local path for the current OS."""
    # CommonMark pointy destinations permit backslash-escaped angle brackets;
    # those escapes are Markdown syntax, not part of the local filename.
    path = unquote(parsed.path)
    if os.name != "nt":
        return path

    if parsed.netloc:
        return ntpath.normpath(f"//{parsed.netloc}{path}")
    if re.match(r"^/[A-Za-z]:/", path):
        path = path[1:]
    return ntpath.normpath(path)


def _parse_file_uri(value: str):
    """Parse a CommonMark-normalized file destination."""
    return urlparse(value)


def _protect_file_uri_delimiters(value: str) -> str:
    """Keep escaped URI delimiters in the path before CommonMark unescaping."""
    chars: List[str] = []
    cursor = 0
    while cursor < len(value):
        if value[cursor] != "\\":
            chars.append(value[cursor])
            cursor += 1
            continue
        slash_start = cursor
        while cursor < len(value) and value[cursor] == "\\":
            cursor += 1
        slash_count = cursor - slash_start
        if cursor < len(value) and value[cursor] in "?#":
            chars.append("\\" * (slash_count - slash_count % 2))
            chars.append(
                f"%{ord(value[cursor]):02X}"
                if slash_count % 2
                else value[cursor]
            )
            cursor += 1
            continue
        chars.append("\\" * slash_count)
    return "".join(chars)


def _normalize_file_destination(value: str) -> str:
    """Apply markdown-it's strict entity and backslash normalization once."""
    return unescapeAll(_protect_file_uri_delimiters(value))


def _mask_legacy_bare_file_link_spaces(source: str) -> str:
    """Make only legacy bare ``file://`` path spaces parseable by CommonMark.

    The returned source is the same length as the input. MarkdownIt still owns
    link/image syntax and nesting; replacing the spaces only lets it evaluate
    the one historical extension that CommonMark rejects lexically.
    """
    marker = "](file://"
    if marker not in source or " " not in source:
        return source

    masked: List[str] | None = None
    search_start = 0
    while True:
        marker_start = source.find(marker, search_start)
        if marker_start < 0:
            break
        destination_start = marker_start + 2
        cursor = destination_start + len("file://")
        depth = 0
        slash_count = 0
        space_offsets: List[int] = []
        destination_end = -1
        later_marker_start = -1
        while cursor < len(source):
            if source.startswith(marker, cursor):
                later_marker_start = cursor
                break
            char = source[cursor]
            if char in "\t\r\n":
                break
            if char == "\\":
                slash_count += 1
                cursor += 1
                continue

            escaped = slash_count % 2 == 1
            slash_count = 0
            if char == " " and depth >= 0:
                space_offsets.append(cursor)
            elif char == "(" and not escaped:
                depth += 1
            elif char == ")" and not escaped:
                if depth == 0:
                    destination_end = cursor
                    break
                depth -= 1
            cursor += 1

        if later_marker_start >= 0:
            search_start = later_marker_start
            continue
        if destination_end >= 0 and space_offsets:
            title_separator = _legacy_bare_title_separator(
                source,
                destination_start,
                destination_end,
            )
            if title_separator is not None:
                space_offsets = [
                    offset for offset in space_offsets if offset < title_separator
                ]
            if not space_offsets:
                search_start = destination_end + 1
                continue
            if masked is None:
                masked = list(source)
            for offset in space_offsets:
                masked[offset] = "_"
            search_start = destination_end + 1
        elif cursor >= len(source):
            break
        else:
            search_start = cursor + 1

    return "".join(masked) if masked is not None else source


def _legacy_bare_title_separator(
    source: str,
    destination_start: int,
    destination_end: int,
) -> int | None:
    """Return the ASCII-space separator before a standard trailing title."""
    if destination_end <= destination_start + 2:
        return None
    closer = source[destination_end - 1]
    opener = "(" if closer == ")" else closer
    if opener not in "\"'(":
        return None

    cursor = destination_end - 2
    title_start = -1
    while cursor >= destination_start:
        if source[cursor] != opener:
            cursor -= 1
            continue
        slash_start = cursor
        while slash_start > destination_start and source[slash_start - 1] == "\\":
            slash_start -= 1
        if (cursor - slash_start) % 2 == 0:
            title_start = cursor
            break
        cursor = slash_start - 1
    if title_start <= destination_start or source[title_start - 1] != " ":
        return None

    title = _FILE_LINK_MARKDOWN.helpers.parseLinkTitle(
        source,
        title_start,
        destination_end,
    )
    if not title.ok or title.pos != destination_end:
        return None
    separator = title_start - 1
    while separator > destination_start and source[separator - 1] == " ":
        separator -= 1
    return separator


def _inline_file_link_captures(
    content: str,
) -> list[tuple[int, int, bool, int, int, int, int]]:
    """Capture CommonMark links plus the bounded legacy bare-space extension."""
    env: dict = {_FILE_LINK_CAPTURES_KEY: []}
    _FILE_LINK_MARKDOWN.inline.parse(content, _FILE_LINK_MARKDOWN, env, [])
    captures = list(env[_FILE_LINK_CAPTURES_KEY])

    compatibility_source = _mask_legacy_bare_file_link_spaces(content)
    if compatibility_source == content:
        return captures

    compatibility_env: dict = {_FILE_LINK_CAPTURES_KEY: []}
    _FILE_LINK_MARKDOWN.inline.parse(
        compatibility_source,
        _FILE_LINK_MARKDOWN,
        compatibility_env,
        [],
    )
    claimed_spans = {(capture[0], capture[1]) for capture in captures}
    for capture in compatibility_env[_FILE_LINK_CAPTURES_KEY]:
        destination = content[capture[5] : capture[6]]
        if (
            (capture[0], capture[1]) not in claimed_spans
            and content[capture[5] - 1 : capture[5]] != "<"
            and destination.startswith("file://")
            and " " in destination
        ):
            captures.append(capture)
    return captures


def _strip_file_links(text: str) -> str:
    """Replace file links outside Markdown code with their labels."""
    return _strip_file_links_with_mask(text, mask_markdown_code(text))[0]


def _strip_file_links_with_mask(text: str, markdown_mask: str) -> Tuple[str, str]:
    """Replace eligible file links while keeping text and mask aligned."""
    matches = _file_link_matches(text, markdown_mask)
    if not matches:
        return text, markdown_mask

    text_parts: List[str] = []
    mask_parts: List[str] = []
    cursor = 0
    for match in matches:
        text_parts.append(text[cursor : match.start()])
        text_parts.append(match.group(2))
        mask_parts.append(markdown_mask[cursor : match.start()])
        mask_parts.append(match.group(2))
        cursor = match.end()
    text_parts.append(text[cursor:])
    mask_parts.append(markdown_mask[cursor:])
    return "".join(text_parts), "".join(mask_parts)


def _replace_file_links(text: str, replacement) -> str:
    """Replace eligible file-link destinations while preserving Markdown syntax."""
    matches = _file_link_matches(text)
    if not matches:
        return text
    parts: List[str] = []
    cursor = 0
    for match in matches:
        parts.append(text[cursor : match.start(3)])
        parts.append(replacement(match))
        cursor = match.end(3)
    parts.append(text[cursor:])
    return "".join(parts)


def _inline_source_offsets(
    text: str,
    start: int,
    end: int,
    content: str,
) -> dict[int, int]:
    """Map container-stripped inline content offsets to source offsets."""
    source_lines: List[Tuple[int, str]] = []
    line_start = start
    for match in re.finditer(r"\r\n|\r|\n", text[start:end]):
        line_end = start + match.start()
        source_lines.append((line_start, text[line_start:line_end]))
        line_start = start + match.end()
    source_lines.append((line_start, text[line_start:end]))

    offsets: dict[int, int] = {}
    source_index = 0
    content_offset = 0
    for content_line in content.split("\n"):
        for candidate_index in range(source_index, len(source_lines)):
            absolute_start, source_line = source_lines[candidate_index]
            normalized_source_line = source_line.replace("\x00", "\ufffd")
            relative_start = normalized_source_line.find(content_line)
            if relative_start < 0:
                continue
            for relative_offset in range(len(content_line) + 1):
                offsets[content_offset + relative_offset] = (
                    absolute_start + relative_start + relative_offset
                )
            source_index = candidate_index + 1
            break
        content_offset += len(content_line) + 1
    return offsets


def _map_file_link_capture(
    capture: tuple[int, int, bool, int, int, int, int],
    offsets: dict[int, int],
) -> tuple[int, int, bool, int, int, int, int] | None:
    """Translate one inline-token capture back to the original source."""
    start, end, is_image, label_start, label_end, url_start, url_end = capture
    boundaries = (start, end - 1, label_start, label_end, url_start, url_end)
    if any(boundary not in offsets for boundary in boundaries):
        return None
    return (
        offsets[start],
        offsets[end - 1] + 1,
        is_image,
        offsets[label_start],
        offsets[label_end],
        offsets[url_start],
        offsets[url_end],
    )


def _file_link_matches(
    text: str,
    markdown_mask: str | None = None,
) -> List[_FileLinkMatch]:
    """Return file links accepted by CommonMark and the local-path policy."""
    code_ranges, inline_ranges, _ = _markdown_block_ranges(text)
    captures: list[tuple[int, int, bool, int, int, int, int]] = []
    for source_start, source_end, content in inline_ranges:
        inline_captures = _inline_file_link_captures(content)
        if not inline_captures:
            continue
        offsets = _inline_source_offsets(
            text,
            source_start,
            source_end,
            content,
        )
        for capture in inline_captures:
            mapped = _map_file_link_capture(capture, offsets)
            if mapped is not None:
                captures.append(mapped)

    if markdown_mask is not None:
        for source_start, source_end in code_ranges:
            if "[" not in markdown_mask[source_start:source_end]:
                continue
            for capture in _inline_file_link_captures(
                text[source_start:source_end]
            ):
                captures.append(
                    (
                        source_start + capture[0],
                        source_start + capture[1],
                        capture[2],
                        source_start + capture[3],
                        source_start + capture[4],
                        source_start + capture[5],
                        source_start + capture[6],
                    )
                )

    candidates: List[_FileLinkMatch] = []
    captures = sorted(
        captures,
        key=lambda capture: (capture[0], -capture[1]),
    )
    for capture in captures:
        (
            start,
            end,
            is_image,
            label_start,
            label_end,
            url_start,
            url_end,
        ) = capture
        opener_end = start + (2 if is_image else 1)
        if (
            markdown_mask is not None
            and markdown_mask[start:opener_end] != text[start:opener_end]
        ):
            continue
        normalized_url = _normalize_file_destination(text[url_start:url_end])
        try:
            parsed = _parse_file_uri(normalized_url)
        except ValueError:
            continue
        path = _file_uri_to_local_path(parsed)
        if parsed.scheme.casefold() != "file" or not os.path.isabs(path):
            continue
        candidates.append(
            _FileLinkMatch(
                source=text[start:end],
                start_offset=start,
                end_offset=end,
                bang="!" if is_image else "",
                label=text[label_start:label_end],
                url=normalized_url,
                label_start_offset=label_start,
                label_end_offset=label_end,
                url_start_offset=url_start,
                url_end_offset=url_end,
            )
        )
    matches: List[_FileLinkMatch] = []
    covered_until = 0
    for candidate in candidates:
        if candidate.start() < covered_until:
            continue
        matches.append(candidate)
        covered_until = candidate.end()
    return matches


def _extract_secret_requests(
    text: str,
    markdown_mask: str | None = None,
) -> List[SecretRequest]:
    """Return ordered, de-duplicated ``$<NAME>`` markers found outside code spans."""
    if not text or "$<" not in text:
        return []
    masked = markdown_mask if markdown_mask is not None else mask_markdown_code(text)
    out: List[SecretRequest] = []
    seen: set[str] = set()
    for match in _SECRET_REQUEST_RE.finditer(masked):
        name = match.group(1)
        if name not in seen:
            seen.add(name)
            out.append(SecretRequest(name=name))
    return out


@dataclass(frozen=True)
class InlineLink:
    """One CommonMark inline link, located in the source that spells it."""

    start: int  # source offset of the opening ``[``
    end: int  # source offset just past the closing ``)``
    label_start: int  # source offset the label text begins at
    label_end: int  # source offset just past the label text
    destination_start: int  # source offset the destination begins at
    destination_end: int  # source offset just past the destination
    destination: str  # the destination a Markdown reader resolves


@dataclass(frozen=True)
class MarkdownUnit:
    """One CommonMark link or image, split into what is shown and what is not.

    ``label_start``/``label_end`` are the span a reader is shown - a link's
    label, an image's alt text - and are ``-1`` when the unit displays nothing
    that is not also its own spelling. ``data_start``/``data_end`` are the span
    that only the parser reads: a destination and its title, an explicit
    reference identifier, an autolink's address, or the dual-use label of a
    collapsed or shortcut reference. They are ``-1`` when the unit spells none.
    """

    start: int  # source offset the unit begins at (``[`` or ``!`` or ``<``)
    end: int  # source offset just past the unit
    label_start: int
    label_end: int
    data_start: int
    data_end: int


def _unclaimed_line_ranges(
    text: str,
    inline_ranges: List[Tuple[int, int, str]],
    code_ranges: List[Tuple[int, int]],
) -> List[Tuple[int, int, str]]:
    """Lines no inline-capable block claimed, offered one at a time.

    CommonMark hands some lines to no inline parser at all: a link reference
    definition is swallowed whole by the block parser, and an HTML block is
    passed through as raw source. The Web renderer shows what its own parser
    makes of those, but the IM converters downstream are line scanners that
    read a link wherever the characters appear -- Slack's turned a footnote
    definition's address into a link to a different site -- so a consumer that
    has to protect a link has to be able to see one there.

    Reading those lines individually is exactly the resolution the consumer
    reads them at. Lines a code block owns stay out: a fenced example is not a
    link on any surface, and that is the behaviour it already has. Lines a
    block already claimed stay out too, so a code span written across two of
    them is still one code span -- reading each line alone would find a link
    inside it that no reader is shown.
    """
    claimed = [(start, end) for start, end, _content in inline_ranges]
    claimed.extend(code_ranges)
    unclaimed: List[Tuple[int, int, str]] = []
    line_start = 0
    bounds = [
        (match.start(), match.end()) for match in re.finditer(r"\r\n|\r|\n", text)
    ]
    bounds.append((len(text), len(text)))
    for line_end, next_start in bounds:
        line = text[line_start:line_end]
        if "](" in line and not any(
            start <= line_start and line_end <= end for start, end in claimed
        ):
            unclaimed.append((line_start, line_end, line))
        line_start = next_start
    return unclaimed


def inline_links(text: str) -> List[InlineLink]:
    """Locate every CommonMark inline link, whole unit included.

    The destination is the one a Markdown reader resolves, so a backslash
    escape or a character reference spelled inside it reads the same here as it
    does in the browser, and a title is left out of it because it is not part
    of the address. The spans are where that link was written, which is what a
    platform pass needs in order to re-spell it in its own dialect. Reference
    links are left out on purpose: they spell no destination of their own.

    The scan covers the blocks CommonMark parses inline plus the lines it hands
    to nobody, so a link written in a footnote definition or an HTML block is
    found -- see ``_unclaimed_line_ranges``. The two overlap nowhere, and what
    comes back is sorted and non-overlapping, so a caller may splice on these
    offsets in one pass.
    """
    if not text or "](" not in text:
        return []
    code_ranges, inline_ranges, _ = _markdown_block_ranges(text)
    links: List[InlineLink] = []
    for source_start, source_end, content in (
        *inline_ranges,
        *_unclaimed_line_ranges(text, inline_ranges, code_ranges),
    ):
        env: dict = {}
        _LINK_MARKDOWN.inline.parse(content, _LINK_MARKDOWN, env, [])
        captures = env.get(_LINK_CAPTURES_KEY)
        if not captures:
            continue
        offsets = _inline_source_offsets(
            text,
            source_start,
            source_end,
            content,
        )
        for capture in captures:
            located = [offsets.get(relative) for relative in capture[:-1]]
            if any(offset is None for offset in located):
                continue
            links.append(InlineLink(*located, capture[-1]))
    links.sort(key=lambda link: link.start)
    spliceable: List[InlineLink] = []
    cursor = 0
    for link in links:
        # Nested links cannot happen in CommonMark, but a capture that mapped
        # back to an overlapping span would splice the text twice; skipping is
        # the one behaviour that always leaves the source readable.
        if link.start < cursor:
            continue
        spliceable.append(link)
        cursor = link.end
    return spliceable


def _map_unit_capture(
    capture: tuple[int, int, int, int, int, int],
    offsets: dict[int, int],
) -> MarkdownUnit | None:
    """Translate one inline-token unit capture back to the original source."""
    start, end, label_start, label_end, data_start, data_end = capture
    located: List[int] = []
    for span_start, span_end in (
        (start, end),
        (label_start, label_end),
        (data_start, data_end),
    ):
        if span_start < 0 or span_start >= span_end:
            # An empty destination (``[a]()``) names no span to protect, and a
            # unit that shows no label of its own already said so with ``-1``.
            located.extend((-1, -1))
            continue
        if span_start not in offsets or span_end - 1 not in offsets:
            return None
        located.extend((offsets[span_start], offsets[span_end - 1] + 1))
    if located[0] < 0:
        return None
    return MarkdownUnit(*located)


def _markdown_units(
    text: str,
) -> Tuple[List[MarkdownUnit], List[Tuple[int, int]], List[Tuple[int, int]]]:
    """Every link/image unit CommonMark accepts, its definition lines, raw HTML.

    The units come back sorted outermost-first at each offset, so the first one
    that contains a given span is the one a sibling has to be written after.
    The raw HTML spans are the inline tags and the HTML blocks the parser hands
    through verbatim; neither is Markdown a reader is shown.
    """
    if not text or ("[" not in text and "<" not in text):
        return [], [], []
    code_ranges, inline_ranges, blocking = _markdown_block_ranges(text)
    raw_html = [span for span in blocking if span not in code_ranges]
    block_env: dict = {}
    _UNIT_BLOCK_MARKDOWN.parse(text, block_env)
    references = block_env.get("references") or {}
    line_offsets = [0]
    line_offsets.extend(
        match.end() for match in re.finditer(r"\r\n|\r|\n", text)
    )
    definitions: List[Tuple[int, int]] = []
    for start_line, end_line in block_env.get(_DEFINITION_LINES_KEY, []):
        start = line_offsets[start_line]
        end = (
            line_offsets[end_line] if end_line < len(line_offsets) else len(text)
        )
        definitions.append((start, end))

    units: List[MarkdownUnit] = []
    for source_start, source_end, content in inline_ranges:
        # The identifiers the block pass filed are what lets a reference link
        # resolve here; without them CommonMark reads ``[a][b]`` as prose, and
        # so would this.
        inline_env: dict = {"references": references}
        _UNIT_MARKDOWN.inline.parse(content, _UNIT_MARKDOWN, inline_env, [])
        captures = inline_env.get(_UNIT_CAPTURES_KEY)
        html_captures = inline_env.get(_RAW_HTML_CAPTURES_KEY)
        if not captures and not html_captures:
            continue
        offsets = _inline_source_offsets(text, source_start, source_end, content)
        for html_start, html_end in html_captures or ():
            if html_start in offsets and html_end - 1 in offsets:
                raw_html.append((offsets[html_start], offsets[html_end - 1] + 1))
        for capture in captures or ():
            mapped = _map_unit_capture(capture, offsets)
            if mapped is not None:
                units.append(mapped)
    units.sort(key=lambda unit: (unit.start, -unit.end))
    return units, definitions, raw_html


def markdown_display_labels(text: str) -> str:
    """Render link/image labels without any destination or reference definition.

    Use the same source ranges as delivery, including nested images, file links,
    balanced parentheses, and reference links. Never reconstruct a URL from text.
    """
    if "[" not in text:
        return text
    units, definitions, _ = _markdown_units(text)
    hidden = list(definitions)
    for unit in units:
        if unit.label_start >= 0:
            hidden.extend(((unit.start, unit.label_start), (unit.label_end, unit.end)))
        elif unit.data_start > unit.start:
            # A valid empty label (including ![](url)) shows none of its source.
            hidden.append((unit.start, unit.end))
    parts = []
    pos = 0
    for start, end in _merged_ranges(hidden):
        parts.append(text[pos:start])
        pos = end
    return "".join((*parts, text[pos:]))


def markdown_link_units(text: str) -> List[MarkdownUnit]:
    """Locate every CommonMark link and image, nested ones included."""
    return _markdown_units(text)[0]


def _merged_ranges(ranges: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Sort and coalesce spans so a masking pass can walk them once."""
    merged: List[Tuple[int, int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _reference_identifier_ranges(
    text: str,
    units: List[MarkdownUnit],
    transparent: "re.Pattern[str]",
) -> List[Tuple[int, int]]:
    """Label runs that are a reference identifier once *transparent* text goes.

    A collapsed or shortcut reference names its definition with the very
    characters it shows, so CommonMark reads one run as both - and accepts the
    unit at all only when that run matches an identifier the block pass filed.
    Text the caller replaces before anyone reads the reply is not part of that
    identifier, but the parser cannot know it: ``[Docs <marker>][]`` matches no
    definition, so the run stops being a unit and the marker inside it looks
    like ordinary label text. It is not - writing a citation there spends the
    link the definition was about to give the reader, and leaves the brackets
    beside it in the message.

    Asking the same parser the same question with that text blanked to spaces
    puts the run back in the answer: every offset still lines up, and a
    reference identifier normalises away the blanks exactly as it would have
    ignored the marker. Runs inside a unit the text already parses as are left
    alone - CommonMark has no link inside a link, so a bracket run in a label
    is shown text and nothing more.
    """
    blanked = transparent.sub(
        lambda match: " " * (match.end() - match.start()), text
    )
    ranges: List[Tuple[int, int]] = []
    for candidate in markdown_link_units(blanked):
        dual_use = (
            candidate.label_start < 0
            and candidate.data_start == candidate.start
            and candidate.data_end == candidate.end
        )
        if not dual_use:
            continue
        if any(
            unit.start <= candidate.start and candidate.end <= unit.end
            for unit in units
        ):
            continue
        ranges.append((candidate.start, candidate.end))
    return ranges


def _markdown_data_ranges(
    text: str, transparent: Optional["re.Pattern[str]"] = None
) -> List[Tuple[int, int]]:
    """The source spans CommonMark reads but never shows anyone."""
    units, definitions, raw_html = _markdown_units(text)
    ranges = [
        (unit.data_start, unit.data_end) for unit in units if unit.data_start >= 0
    ]
    ranges.extend(definitions)
    ranges.extend(raw_html)
    if transparent is not None and transparent.search(text):
        ranges.extend(_reference_identifier_ranges(text, units, transparent))
    return _merged_ranges(ranges)


def hidden_block_ranges(text: str) -> List[Tuple[int, int]]:
    """The source ranges delivery removes: this reply's ``<silent>`` controls.

    ``mask_hidden_and_code`` answers "would a reader be shown this offset as
    prose"; a consumer that has to count what the reader is actually handed
    needs the hidden half on its own, because a code example survives delivery
    and a silent block does not.
    """
    if not text or "<silent" not in text.lower():
        return []
    ranges, _ = _silent_control_ranges_and_mask(
        text, _silent_control_candidates(text)
    )
    return ranges


# The characters micromark's ``normalizeUri`` leaves alone. Everything else it
# percent-encodes when it turns a parsed destination into an href.
_URI_SAFE_RE = re.compile(r"[!#$&-;=?-Z_a-z~]")
# ``%`` followed by two ASCII alphanumerics is kept as an existing escape.
_URI_ESCAPE_RE = re.compile(r"%[0-9A-Za-z]{2}")


def percent_encode(char: str) -> str:
    """Percent-encode one character the way ``encodeURIComponent`` would."""
    if "\ud800" <= char <= "\udfff":
        # A lone surrogate is unrepresentable; the renderer substitutes U+FFFD,
        # so writing anything else would not survive it.
        char = "\ufffd"
    return "".join(f"%{byte:02X}" for byte in char.encode("utf-8", "replace"))


def spell_uri(value: str) -> str:
    """Spell a destination the way the Web Markdown consumer spells it.

    The rule is micromark's ``normalizeUri``: the Web Markdown component's
    URI-spelling rule for the destination it has already resolved, reused here
    to write the destinations of Slack's resolved inline links. It does not
    speak for every renderer in this product. A character outside the safe set
    becomes its percent escape, and a ``%`` that already starts one is left
    alone so ``%3E`` stays ``%3E`` instead of becoming ``%253E``. A ``%`` that
    starts nothing - ``%b``, or a ``%`` at the end - is data, and is written
    ``%25``. That is not a repair policy chosen here: it is what that consumer
    does, and a destination spelled any other way names a different path.

    Malformed-looking escapes are not repaired, because that rule does not
    read them: ``%zz`` and ``%2g`` are two ASCII alphanumerics after a ``%``
    and survive verbatim, which is what the renderer produces for them too.

    Nothing about this is a claim that two spellings of an address are the
    same page - the destination is simply written the way the consumer writes
    it, so both arrive at whatever that spelling names.
    """
    out: List[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char == "%":
            existing = _URI_ESCAPE_RE.match(value, index)
            if existing:
                out.append(existing.group(0))
                index = existing.end()
                continue
            out.append("%25")
        elif _URI_SAFE_RE.fullmatch(char):
            out.append(char)
        else:
            out.append(percent_encode(char))
        index += 1
    return "".join(out)


def resolve_character_references(text: str) -> str:
    """Resolve CommonMark character references outside code, exactly once.

    The other half of ``unescape_markdown``: a backslash and a character
    reference are the two ways a Markdown author writes a character the reader
    must see rather than syntax the parser must read. An IM dialect resolves
    neither the same way - Slack knows three references and shows the rest
    verbatim - so a label that said ``&copy;`` reached the reader as six
    characters instead of ``©``.

    Which spellings are references, and what each one stands for, are the
    parser's questions, so the parser's own inline rule answers both: the
    rule is run at each candidate offset and the token it pushes carries the
    text a reader is shown. A near-enough pattern paired with a decoding
    utility is a different grammar wearing the same name - the inline rule
    reads at most seven decimal or six hexadecimal digits and shows U+FFFD for
    a code point it recognizes but cannot encode, while ``unescapeAll`` takes
    eight of either and keeps the spelling, so ``&#0;`` and ``&#00000038;``
    would each come out as the opposite of what the reader sees.

    Resolving is one pass, not a loop: ``&amp;copy;`` is the text ``&copy;`` to
    a Markdown reader, and resolving what that produced would turn it into
    ``©`` - a character the source never wrote. Code is left alone through the
    shared mask, and so is a reference that would reach out of prose into it,
    because a reference is only one where the parser reads prose.

    Call this only where Markdown has actually been interpreted. Text a
    backslash escape protected is NOT a reference: hold it behind a placeholder
    (``hold_markdown_escapes``) and restore it after, so the escaped spelling
    and the real reference stay two different strings.
    """
    if not text or "&" not in text:
        return text
    masked = mask_markdown_code(text)
    # The state carries the source the rule reads and collects the token it
    # pushes; the rule consults no other part of it, so one state is reused
    # across candidates with its output cleared between them.
    tokens: List[Token] = []
    state = StateInline(text, _INLINE_MARKDOWN, {}, tokens)
    parts: List[str] = []
    cursor = 0
    candidate = masked.find("&")
    while candidate != -1:
        tokens.clear()
        state.tokens_meta.clear()
        state.pos = candidate
        state.posMax = len(text)
        resolved = _commonmark_entity(state, False)
        if resolved and masked[candidate : state.pos] == text[candidate : state.pos]:
            parts.append(text[cursor:candidate])
            parts.append(tokens[-1].content)
            cursor = state.pos
            candidate = masked.find("&", cursor)
        else:
            candidate = masked.find("&", candidate + 1)
    if not parts:
        return text
    parts.append(text[cursor:])
    return "".join(parts)


def unescape_markdown(text: str, *, replace=None) -> str:
    """Resolve CommonMark backslash escapes outside code, autolinks and HTML.

    No IM dialect understands a CommonMark escape, so a ``\\_`` that made the
    Web reader see ``_`` reaches an IM reader with the backslash still showing
    -- and Telegram and Slack go further and read the escaped character as
    markup of their own. Resolving the escapes before a platform formatter
    runs hands each dialect the character the reader was meant to see;
    ``replace`` lets that formatter hide the character from its own pass.
    """
    if not text or "\\" not in text:
        return text
    masked = mask_markdown_code(text)
    terminators = {
        "-->": _substring_positions(masked, "-->"),
        "?>": _substring_positions(masked, "?>"),
        "]]>": _substring_positions(masked, "]]>"),
        ">": _substring_positions(masked, ">"),
    }
    parts: List[str] = []
    cursor = 0
    index = 0
    while index < len(text):
        char = masked[index]
        if char == "\\" and ESCAPE_CHAR.match(masked, index):
            parts.append(text[cursor:index])
            character = text[index + 1]
            parts.append(replace(character) if replace else character)
            index += 2
            cursor = index
            continue
        if char == "<":
            # An escaped ``<`` never opened one of these, and the branch above
            # already consumed it -- so reaching here means a real token start.
            token_end = _autolink_end(masked, index, terminators[">"])
            if token_end is None:
                token_end = _raw_html_end(masked, index, terminators)
            if token_end is not None:
                index = token_end
                continue
        index += 1
    parts.append(text[cursor:])
    return "".join(parts)


def mask_markdown_code(text: str) -> str:
    """Blank Markdown code regions without changing string offsets.

    The result is the same length as *text*, so a consumer that must act on a
    literal marker only where CommonMark reads it as prose can run its own
    pattern over the mask and apply the offsets to the original source. Two
    features need exactly that: this module's ``$<NAME>`` secret requests and
    ``core.citations``' citation markers. Both have to leave a marker shown
    inside a code example alone, and neither can afford to re-derive fence,
    indented-code, and code-span lexing from patterns of its own.
    """
    if not any(marker in text for marker in ("`", "~~~", "    ", "\t")):
        return text
    ranges, _ = _markdown_code_ranges(text)
    if not ranges:
        return text

    return _mask_ranges(text, ranges)


def mask_hidden_and_code(text: str) -> str:
    """Blank code regions *and* silent blocks without changing string offsets.

    ``mask_markdown_code`` answers "would CommonMark read this as code"; a
    consumer that rewrites what the user will actually see needs the other half
    too, because a silent block is removed before delivery. Numbering or
    rewriting a marker inside one would spend a citation index on text nobody
    reads and, worse, lift its URL out of the block that was meant to hide it.
    Masking both here means the marker leaves with its block, untouched.
    """
    if not text:
        return text
    if "<silent" not in text.lower():
        return mask_markdown_code(text)
    candidates = _silent_control_candidates(text)
    ranges, markdown_mask = _silent_control_ranges_and_mask(text, candidates)
    if not ranges:
        return markdown_mask
    return _mask_ranges(markdown_mask, ranges)


def mask_citation_slots(
    text: str, *, transparent: Optional["re.Pattern[str]"] = None
) -> str:
    """Blank everything a citation cannot be written into, offsets preserved.

    ``mask_hidden_and_code`` answers "will a reader be shown this offset"; a
    consumer that has to *place* something needs the rest of that question
    answered too, because a marker can be shown and still have nowhere to put a
    link. ``[a](https://x/\ue200cite\ue202turn0view0\ue201)`` shows the marker
    text to nobody: it is part of an address, and a link written into it would
    silently send the reader somewhere else. The same is true of a title, of the
    identifier that names a link reference definition, of the definition itself,
    of an autolink's address, which is its own label, and of raw HTML - a
    comment, a tag's attributes, an HTML block - which the renderer passes
    through without reading a link out of it.

    So the two halves compose: code and hidden blocks from the existing mask,
    then the slots the parser reads without showing. Both preserve every source
    offset, so a consumer still matches its own pattern against the mask and
    splices into the original source.

    *transparent* is the caller's own text - its markers, its handles on them -
    which stands in the reply now and will not when a reader sees it. It is
    matched nowhere else; it only stops a marker sitting in a collapsed or
    shortcut reference from hiding the identifier that run also is.
    """
    if not text:
        return text
    masked = mask_hidden_and_code(text)
    ranges = _markdown_data_ranges(text, transparent)
    if not ranges:
        return masked
    return _mask_ranges(masked, ranges)


def _markdown_code_ranges(
    text: str,
) -> Tuple[List[Tuple[int, int]], List[Tuple[int, int]]]:
    """Return code ranges and block ranges that can suppress later parsing."""
    if not any(marker in text for marker in ("`", "~~~", "    ", "\t")):
        return [], []
    block_ranges, inline_source_ranges, blocking_ranges = (
        _markdown_block_ranges(text)
    )
    ranges = sorted(
        [*block_ranges, *_inline_code_ranges(text, inline_source_ranges)]
    )
    return ranges, blocking_ranges


def _mask_ranges(text: str, ranges: List[Tuple[int, int]]) -> str:
    """Blank ranges while preserving newlines and every source offset."""

    parts: List[str] = []
    cursor = 0
    for start, end in ranges:
        if start < cursor:
            continue
        parts.append(text[cursor:start])
        parts.append(re.sub(r"[^\r\n]", " ", text[start:end]))
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _neutralize_ranges(text: str, ranges: List[Tuple[int, int]]) -> str:
    """Replace ranges with plain text while preserving newlines and offsets."""
    parts: List[str] = []
    cursor = 0
    for start, end in ranges:
        if start < cursor:
            continue
        parts.append(text[cursor:start])
        parts.append(re.sub(r"[^\r\n]", "x", text[start:end]))
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _silent_control_candidates(text: str) -> List[Tuple[int, int]]:
    """Return every lexical opener before applying Markdown eligibility."""
    candidates: List[Tuple[int, int]] = []
    cursor = 0
    for prefix in _SILENT_OPEN_PREFIX_RE.finditer(text):
        if prefix.start() < cursor:
            continue
        closing_angle = text.find(">", prefix.end())
        if closing_angle < 0:
            break
        token_end = closing_angle + 1
        candidates.append((prefix.start(), token_end))
        cursor = token_end
    return candidates


def _silent_closing_candidates(text: str) -> List[Tuple[int, int]]:
    """Return every lexical closing tag in source order."""
    return [match.span() for match in _SILENT_CLOSE_RE.finditer(text)]


def _silent_ranges_for_openers(
    text: str,
    openers: List[Tuple[int, int]],
) -> List[Tuple[int, int]]:
    """Pair confirmed openers while treating each real control as opaque."""
    ranges: List[Tuple[int, int]] = []
    closers = _silent_closing_candidates(text)
    closer_index = 0
    covered_until = 0
    for start, opener_end in openers:
        if start < covered_until:
            continue
        while (
            closer_index < len(closers)
            and closers[closer_index][0] < opener_end
        ):
            closer_index += 1
        has_closing = closer_index < len(closers)
        if has_closing:
            end = closers[closer_index][1]
            closer_index += 1
        else:
            end = len(text)
        ranges.append((start, end))
        covered_until = end
        if not has_closing:
            break
    return ranges


def _silent_control_ranges_and_mask(
    text: str,
    candidates: List[Tuple[int, int]],
) -> Tuple[List[Tuple[int, int]], str]:
    """Resolve controls with hidden contents opaque to block Markdown.

    A real control can start an HTML block or contain a fence that suppresses
    later code parsing. Reparse a same-length source with confirmed controls
    hidden and uncertain tags neutralized, preserving code delimiters and source
    offsets. A final batch refinement bounds adversarial unmatched-fence chains.
    """
    code_ranges, block_ranges = _markdown_code_ranges(text)
    controls, _ = _partition_ranges_by_start(candidates, code_ranges)
    parsed_controls: List[Tuple[int, int]] = []

    for _ in range(2):
        control_ranges = _silent_ranges_for_openers(text, controls)
        _, invalid_blocks = _partition_ranges_by_start(
            block_ranges,
            control_ranges,
        )
        if not invalid_blocks:
            break

        stable_controls, uncertain_controls = _partition_ranges_by_start(
            controls,
            invalid_blocks,
        )
        trigger_starts = _container_starts_for_range_starts(
            control_ranges,
            invalid_blocks,
        )
        confirmed_controls = sorted(
            [
                *stable_controls,
                *(
                    control
                    for control in uncertain_controls
                    if control[0] in trigger_starts
                ),
            ]
        )
        _, provisional_openers = _partition_ranges_by_start(
            candidates,
            invalid_blocks,
        )
        _, provisional_closers = _partition_ranges_by_start(
            _silent_closing_candidates(text),
            invalid_blocks,
        )
        confirmed_ranges = _silent_ranges_for_openers(
            text,
            confirmed_controls,
        )
        provisional_tags, _ = _partition_ranges_by_start(
            sorted({*provisional_openers, *provisional_closers}),
            confirmed_ranges,
        )
        opaque_source = _mask_ranges(text, confirmed_ranges)
        opaque_source = _neutralize_ranges(opaque_source, provisional_tags)
        code_ranges, block_ranges = _markdown_code_ranges(opaque_source)
        parsed_controls = confirmed_controls
        discovered, _ = _partition_ranges_by_start(candidates, code_ranges)
        controls = sorted({*confirmed_controls, *discovered})

    control_ranges = _silent_ranges_for_openers(text, controls)
    _, invalid_blocks = _partition_ranges_by_start(
        block_ranges,
        control_ranges,
    )
    if invalid_blocks:
        _, provisional_candidates = _partition_ranges_by_start(
            candidates,
            invalid_blocks,
        )
        provisional = sorted(
            {
                *controls,
                *provisional_candidates,
            }
        )
        provisional_ranges = _silent_ranges_for_openers(text, provisional)
        opaque_source = _mask_ranges(text, provisional_ranges)
        code_ranges, _ = _markdown_code_ranges(opaque_source)
        parsed_controls = provisional
        discovered, _ = _partition_ranges_by_start(candidates, code_ranges)
        controls = sorted({*controls, *discovered})

    if parsed_controls and parsed_controls != controls:
        control_ranges = _silent_ranges_for_openers(text, controls)
        opaque_source = _mask_ranges(text, control_ranges)
        code_ranges, _ = _markdown_code_ranges(opaque_source)
    return _silent_ranges_for_openers(text, controls), _mask_ranges(
        text,
        code_ranges,
    )


def _container_starts_for_range_starts(
    containers: List[Tuple[int, int]],
    ranges: List[Tuple[int, int]],
) -> set[int]:
    """Return starts of sorted containers covering any sorted range start."""
    starts: set[int] = set()
    container_index = 0
    for source_range in ranges:
        position = source_range[0]
        while (
            container_index < len(containers)
            and containers[container_index][1] <= position
        ):
            container_index += 1
        if (
            container_index < len(containers)
            and containers[container_index][0] <= position
            and position < containers[container_index][1]
        ):
            starts.add(containers[container_index][0])
    return starts


def _partition_ranges_by_start(
    ranges: List[Tuple[int, int]],
    containers: List[Tuple[int, int]],
) -> Tuple[List[Tuple[int, int]], List[Tuple[int, int]]]:
    """Partition start-sorted ranges by start-sorted container membership."""
    outside: List[Tuple[int, int]] = []
    inside: List[Tuple[int, int]] = []
    container_index = 0
    for source_range in ranges:
        position = source_range[0]
        while (
            container_index < len(containers)
            and containers[container_index][1] <= position
        ):
            container_index += 1
        if (
            container_index < len(containers)
            and containers[container_index][0] <= position
            and position < containers[container_index][1]
        ):
            inside.append(source_range)
        else:
            outside.append(source_range)
    return outside, inside


def _remove_ranges(text: str, ranges: List[Tuple[int, int]]) -> str:
    """Remove sorted, non-overlapping character ranges from *text*."""
    parts: List[str] = []
    cursor = 0
    for start, end in ranges:
        parts.append(text[cursor:start])
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _trim_blank_boundary_lines_with_mask(text: str, mask: str) -> Tuple[str, str]:
    """Apply text-derived boundary trimming to an aligned Markdown mask."""
    lines = text.splitlines(keepends=True)
    mask_lines = mask.splitlines(keepends=True)
    start = 0
    end = len(lines)
    while start < end and not lines[start].strip(" \t\r\n"):
        start += 1
    while end > start and not lines[end - 1].strip(" \t\r\n"):
        end -= 1
    cleaned = "".join(lines[start:end]).rstrip("\r\n")
    cleaned_mask = "".join(mask_lines[start:end])[: len(cleaned)]
    return cleaned, cleaned_mask


def _markdown_block_ranges(
    text: str,
) -> Tuple[
    List[Tuple[int, int]],
    List[Tuple[int, int, str]],
    List[Tuple[int, int]],
]:
    """Return code, inline-capable, and parser-blocking source ranges."""
    line_offsets = [0]
    line_offsets.extend(
        match.end() for match in re.finditer(r"\r\n|\r|\n", text)
    )
    code_ranges: List[Tuple[int, int]] = []
    inline_ranges: List[Tuple[int, int, str]] = []
    blocking_ranges: List[Tuple[int, int]] = []
    for token in _BLOCK_MARKDOWN.parse(text):
        if token.map is None:
            continue
        start_line, end_line = token.map
        start = line_offsets[start_line]
        end = line_offsets[end_line] if end_line < len(line_offsets) else len(text)
        if token.type in {"fence", "code_block"}:
            code_ranges.append((start, end))
            blocking_ranges.append((start, end))
        elif token.type == "html_block":
            first_line_end = (
                line_offsets[start_line + 1]
                if start_line + 1 < len(line_offsets)
                else len(text)
            )
            html_start = text.find("<", start, first_line_end)
            blocking_ranges.append(
                (html_start if html_start >= 0 else start, end)
            )
        elif token.type == "inline":
            inline_ranges.append((start, end, token.content))
    return code_ranges, inline_ranges, blocking_ranges


def _inline_code_ranges(
    text: str,
    inline_source_ranges: List[Tuple[int, int, str]],
) -> List[Tuple[int, int]]:
    """Return inline code spans from CommonMark inline-capable blocks."""
    ranges: List[Tuple[int, int]] = []
    for source_start, source_end, content in inline_source_ranges:
        ranges.extend(
            _inline_code_ranges_in_block(
                text,
                source_start,
                source_end,
                content,
            )
        )
    return ranges


def _inline_code_ranges_in_block(
    text: str,
    start: int,
    end: int,
    content: str,
) -> List[Tuple[int, int]]:
    """Map CommonMark inline-code ranges back to the original source."""
    if start >= end or not content:
        return []
    env: dict = {
        _INLINE_ANGLE_RANGES_KEY: dict(_inline_angle_token_ranges(content)),
    }
    silent_candidates = _silent_control_candidates(content)
    env[_INLINE_SILENT_RANGES_KEY] = {
        start: end
        for start, end in _silent_ranges_for_openers(
            content,
            silent_candidates,
        )
    }
    _INLINE_MARKDOWN.inline.parse(
        content,
        _INLINE_MARKDOWN,
        env,
        [],
    )
    backtick_offsets = _inline_backtick_source_offsets(
        text,
        start,
        end,
        content,
    )
    ranges: List[Tuple[int, int]] = []
    for range_start, range_end in env.get(_INLINE_CODE_RANGES_KEY, []):
        source_start = backtick_offsets.get(range_start)
        source_last = backtick_offsets.get(range_end - 1)
        if source_start is not None and source_last is not None:
            ranges.append((source_start, source_last + 1))
    return ranges


def _inline_backtick_source_offsets(
    text: str,
    start: int,
    end: int,
    content: str,
) -> dict[int, int]:
    """Map backticks in container-stripped inline content to source offsets."""
    source_lines: List[Tuple[int, str]] = []
    line_start = start
    for match in re.finditer(r"\r\n|\r|\n", text[start:end]):
        line_end = start + match.start()
        source_lines.append((line_start, text[line_start:line_end]))
        line_start = start + match.end()
    if line_start <= end:
        source_lines.append((line_start, text[line_start:end]))

    offsets: dict[int, int] = {}
    source_index = 0
    content_offset = 0
    for content_line in content.split("\n"):
        if "`" in content_line:
            for candidate_index in range(source_index, len(source_lines)):
                absolute_start, source_line = source_lines[candidate_index]
                normalized_source_line = source_line.replace("\x00", "\ufffd")
                matched_start = normalized_source_line.find(content_line)
                relative_start = matched_start if matched_start >= 0 else None
                if relative_start is None:
                    first_backtick = content_line.find("`")
                    source_backtick = normalized_source_line.find("`")
                    if (
                        source_backtick >= 0
                        and normalized_source_line[source_backtick:].startswith(
                            content_line[first_backtick:]
                        )
                    ):
                        relative_start = source_backtick - first_backtick
                if relative_start is None:
                    continue
                for relative_offset, char in enumerate(content_line):
                    if char == "`":
                        offsets[content_offset + relative_offset] = (
                            absolute_start + relative_start + relative_offset
                        )
                source_index = candidate_index + 1
                break
        elif source_index < len(source_lines):
            source_index += 1
        content_offset += len(content_line) + 1
    return offsets


def _inline_angle_token_ranges(text: str) -> List[Tuple[int, int]]:
    """Return raw-HTML and autolink ranges without repeated suffix scans."""
    ranges: List[Tuple[int, int]] = []
    terminators = {
        "-->": _substring_positions(text, "-->"),
        "?>": _substring_positions(text, "?>"),
        "]]>": _substring_positions(text, "]]>"),
        ">": _substring_positions(text, ">"),
    }
    cursor = 0
    while (start := text.find("<", cursor)) >= 0:
        token_end = _autolink_end(text, start, terminators[">"])
        if token_end is None:
            token_end = _raw_html_end(text, start, terminators)
        if token_end is None:
            cursor = start + 1
            continue
        ranges.append((start, token_end))
        cursor = token_end
    return ranges


def _substring_positions(text: str, needle: str) -> List[int]:
    """Return delimiter positions in one forward pass."""
    positions: List[int] = []
    cursor = 0
    while (position := text.find(needle, cursor)) >= 0:
        positions.append(position)
        cursor = position + len(needle)
    return positions


def _next_position(positions: List[int], minimum: int) -> int | None:
    """Return the first indexed delimiter at or after *minimum*."""
    index = bisect_left(positions, minimum)
    return positions[index] if index < len(positions) else None


def _autolink_end(
    text: str,
    start: int,
    closing_angles: List[int],
) -> int | None:
    """Return the end of a valid CommonMark URI or email autolink."""
    closing = _next_position(closing_angles, start + 1)
    if closing is None or text.find("<", start + 1, closing) >= 0:
        return None
    value = text[start + 1:closing]
    if AUTOLINK_RE.match(value):
        normalized = _INLINE_MARKDOWN.normalizeLink(value)
    elif EMAIL_RE.match(value):
        normalized = _INLINE_MARKDOWN.normalizeLink("mailto:" + value)
    else:
        return None
    return closing + 1 if _INLINE_MARKDOWN.validateLink(normalized) else None


def _raw_html_end(
    text: str,
    start: int,
    terminators: dict[str, List[int]],
) -> int | None:
    """Return the end of a valid CommonMark inline raw-HTML token."""
    tag = _RAW_HTML_OPEN_TAG_RE.match(text, start)
    closing_tag = _RAW_HTML_CLOSE_TAG_RE.match(text, start)
    tag_ends = [
        match.end()
        for match in (tag, closing_tag)
        if match is not None
    ]
    if tag_ends:
        return max(tag_ends)

    closer = None
    if text.startswith("<!-->", start):
        closer = start + 5
    elif text.startswith("<!--->", start):
        closer = start + 6
    elif text.startswith("<!--", start):
        position = _next_position(terminators["-->"], start + 4)
        closer = position + 3 if position is not None else None
    elif text.startswith("<?", start):
        position = _next_position(terminators["?>"], start + 2)
        closer = position + 2 if position is not None else None
    elif text.startswith("<![CDATA[", start):
        position = _next_position(terminators["]]>"], start + 9)
        closer = position + 3 if position is not None else None
    elif (
        start + 2 < len(text)
        and text.startswith("<!", start)
        and text[start + 2].isalpha()
    ):
        position = _next_position(terminators[">"], start + 3)
        closer = position + 1 if position is not None else None

    if closer is None:
        return None
    match = HTML_TAG_RE.match(text[start:closer])
    return closer if match is not None and match.end() == closer - start else None


def button_block(text: str) -> str:
    """The block behind a ``---`` line that a text ends with, as it stands there; empty without one."""
    match = _BUTTON_BLOCK_RE.search(text) if "\n---" in text else None
    return match.group() if match else ""


def _extract_buttons(
    text: str,
    markdown_mask: str | None = None,
    *,
    allow_unseparated: bool = True,
) -> Tuple[List[QuickReplyButton], str]:
    """Extract trailing quick-reply buttons and return ``(buttons, cleaned_text)``."""
    mask = markdown_mask if markdown_mask is not None else mask_markdown_code(text)
    pattern = _BUTTON_BLOCK_RE
    masked_match = pattern.search(mask)
    if masked_match is None and allow_unseparated:
        pattern = _UNSEPARATED_BUTTON_ROW_RE
        masked_match = pattern.search(mask)
    if masked_match is None:
        return [], text
    m = pattern.fullmatch(
        text,
        masked_match.start(),
        masked_match.end(),
    )
    if m is None:
        return [], text

    if pattern is _UNSEPARATED_BUTTON_ROW_RE and not text[: m.start()].strip():
        return [], text

    if pattern is _UNSEPARATED_BUTTON_ROW_RE:
        code_ranges, _, blocking_ranges = _markdown_block_ranges(text)
        html_block_ranges = [
            source_range
            for source_range in blocking_ranges
            if source_range not in code_ranges
        ]
        if any(start <= m.start(1) < end for start, end in html_block_ranges):
            return [], text
        if _markdown_container_level_at(text, m.start()) > 1:
            return [], text

    if pattern is _UNSEPARATED_BUTTON_ROW_RE and _is_markdown_table_delimiter_before(
        mask, m.start()
    ):
        return [], text

    block = m.group(1)
    if pattern is _UNSEPARATED_BUTTON_ROW_RE and _LINK_ONLY_BUTTON_ROW_RE.fullmatch(
        block.strip()
    ):
        return [], text
    # A block made up solely of plain Markdown links with no ``|``/``｜``
    # separator is a genuine reference-link section (``---\n[Release notes](…)``,
    # possibly several on their own lines), not a button group — leave the text
    # untouched. Plain links become buttons only alongside a separator or another
    # unambiguous token (bare ``[label]`` / angle / Slack link).
    if _PLAIN_LINKS_ONLY_RE.fullmatch(block.strip()):
        return [], text

    buttons: List[QuickReplyButton] = []
    for bracket_label, slack_label in _BUTTON_TOKEN_RE.findall(block):
        label = bracket_label or slack_label
        label = label.strip()
        if label:
            buttons.append(QuickReplyButton(text=label))

    if not buttons:
        return [], text

    if pattern is _UNSEPARATED_BUTTON_ROW_RE and len(buttons) > 5:
        return [], text

    if pattern is _UNSEPARATED_BUTTON_ROW_RE and len(buttons) < 2:
        return [], text

    # Enforce a reasonable upper bound on button count
    buttons = buttons[:5]

    cleaned = text[: m.start()]
    return buttons, cleaned


def strip_quick_reply_buttons(text: str) -> str:
    """Remove a trailing quick-reply row while preserving all other markup."""
    _, cleaned = _extract_buttons(text)
    return cleaned
