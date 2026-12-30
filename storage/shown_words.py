"""The words of a message as its bubble shows them (``ui/src/components/ui/markdown.tsx``).

What is a mark and what is a letter depends on where it stands, so the Markdown parser decides and no pattern does.
Both sides are held to ``ui/src/lib/shownWords.fixture.json``.
"""
from functools import cache, lru_cache
import re
import unicodedata

#: Rewritten by the page before it reads any Markdown: a mention becomes a name, a request for a secret a card.
_MENTION = re.compile(r'[@#]<[^<>\n]+>')
_SECRET_REQUEST = re.compile(r'\$<[A-Za-z_][A-Za-z0-9_]*>')
#: The box of a task, where the source has it: code, an escape or bold text only look like one.
_TASK = re.compile(r'\[[\sxX]\]\s+')


#: The rest of an address in plain text, up to a space, a tag or a Chinese letter. No mark counts in it, but the ones
#: at its end are not part of it.
_ADDRESS = re.compile(r'(?<![A-Za-z])https?$')
_ITS_REST = re.compile(r'://[^\s<\u0080-\U0010ffff]*[^\s<\u0080-\U0010ffff?!.,:*_~\'")]')


def _wide(letter):
    return unicodedata.east_asian_width(letter) in 'WFH' and unicodedata.category(letter) != 'So'


def _before_markdown(state, silent):
    found = _MENTION.match(state.src, state.pos)
    if not found and (secret := state.env['asks'] and _SECRET_REQUEST.match(state.src, state.pos)):
        state.pos = secret.end()
        return True
    if not found:
        return False
    if not silent:
        state.pending += found[0]
    state.pos = found.end()
    return True


def _address(state, silent):
    if state.src[state.pos] != ':' or not _ADDRESS.search(state.src, max(0, state.pos - 6), state.pos):
        return False
    rest = _ITS_REST.match(state.src, state.pos)
    if not rest:
        return False
    if not silent:
        state.pending += rest[0]
    state.pos = rest.end()
    return True


def _emphasis(state, silent):
    """Stars beside Chinese letters and marks open and close as ``remark-cjk-friendly`` has it."""
    from markdown_it.common.utils import isMdAsciiPunct, isPunctChar
    from markdown_it.rules_inline.emphasis import tokenize

    if silent or state.src[state.pos] != '*':
        return tokenize(state, silent)
    scan = type(state).scanDelims

    def scan_delims(start, split):
        found = scan(state, start, split)
        end = start + found.length
        before = state.src[start - 1] if start else ' '
        after = state.src[end] if end < state.posMax else ' '
        if not _wide(before) and not _wide(after):
            return found
        mark_before, mark_after = (not _wide(one) and (isMdAsciiPunct(ord(one)) or isPunctChar(one)) for one in (before, after))
        return found._replace(
            can_open=not after.isspace() and (not mark_after or before.isspace() or mark_before or _wide(before)),
            can_close=not before.isspace() and (not mark_before or after.isspace() or mark_after or _wide(after)))

    state.scanDelims = scan_delims
    try:
        return tokenize(state, silent)
    finally:
        del state.scanDelims


@cache
def _parser():
    from markdown_it import MarkdownIt

    parser = MarkdownIt('commonmark', {'strikethrough_single_tilde': False}).enable(['table', 'strikethrough'])
    parser.inline.ruler.at('emphasis', _emphasis)
    parser.inline.ruler.after('text', 'before_markdown', _before_markdown)
    parser.inline.ruler.after('before_markdown', 'address', _address)
    return parser


def _line(children):
    parts = []
    for token in children or []:
        if token.type in ('text', 'code_inline', 'html_inline'):
            parts.append(token.content)
        elif token.type in ('softbreak', 'hardbreak'):
            parts.append('\n')
        elif token.type == 'image' and (source := str(token.attrs.get('src') or '')) and not source.startswith('/api/media/'):
            parts.append(f'🖼 {_line(token.children) or source}')
    return ''.join(parts)


def shown_links(text):
    """(is it a picture, its address) of all its bubble links to and shows, as the page reads them. An example in code is none."""
    if '[' not in text and 'avibe-secret:' not in text:
        return []
    return [(token.type == 'image', str(token.attrs.get('src') or token.attrs.get('href') or ''))
            for block in _parser().parse(text, {'asks': False}) for token in block.children or () if token.type in ('image', 'link_open')]


def shown_files(text):
    """The tokens of the hosted files and pictures its bubble shows."""
    return {re.split('[/?#]', address[len('/api/media/'):], maxsplit=1)[0] for _, address in shown_links(text) if address.startswith('/api/media/')}


@lru_cache(maxsize=256)
def shown_words(text, asks=False):
    """``asks``: in a partner's words ``$<NAME>`` is a card, and no text."""
    out, before = [], ('', '')
    for token in _parser().parse(text, {'asks': asks}):
        if token.type in ('fence', 'code_block', 'html_block'):
            out.append(token.content + '\n')
        elif token.type == 'inline':
            words = _line(token.children)
            task = before == ('list_item_open', 'paragraph_open') and _TASK.match(token.content)
            box = _TASK.match(words) if task else None
            out.append(words[box.end():] if box else words)
        elif token.type in ('td_open', 'th_open') and before[1] != 'tr_open':
            out.append(' | ')
        elif token.type in ('paragraph_close', 'heading_close', 'tr_close'):
            out.append('\n')
        before = before[1], token.type
    return ''.join(out)
