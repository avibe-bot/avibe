"""The words of a message as its bubble shows them (``ui/src/components/ui/markdown.tsx``).

What is a mark and what is a letter depends on where it stands, so the Markdown parser decides and no pattern does.
Both sides are held to ``ui/src/lib/shownWords.fixture.json``.
"""
from functools import cache
import re

#: Emphasis beside Chinese punctuation and a single tilde: marks to the page, letters to CommonMark.
#: Up to the next such mark and no further, so a text full of them costs no more than another.
_LEFT_OVER = re.compile(r'(\*{1,2})(?=\S)([^*]+)(?<=\S)\1|(~{1,2})(?=\S)([^~]+)(?<=\S)\3')
_SECRET_REQUEST = re.compile(r'\$<[A-Za-z_][A-Za-z0-9_]*>')
_TASK = re.compile(r'\[[ xX]\]\s+')
_KEPT = re.compile('\ue000([0-9]+)\ue001')


@cache
def _parser():
    from markdown_it import MarkdownIt

    return MarkdownIt('commonmark').enable('table').disable('text_join')  # Keeps an escaped mark apart from a mark.


def _line(children):
    parts, kept, mention = [], [], False
    for token in children or []:
        if token.type in ('code_inline', 'text_special'):
            parts.append(f'\ue000{len(kept)}\ue001')
            kept.append(token.content)
        elif token.type in ('text', 'html_inline'):
            parts.append(token.content)
        elif token.type in ('softbreak', 'hardbreak'):
            parts.append('\n')
        elif token.type == 'image' and not str(token.attrs.get('src', '')).startswith('/api/media/'):
            parts.append(_line(token.children))
        elif token.type == 'link_open' and token.markup == 'autolink' and parts and parts[-1].endswith(('@', '#')):
            parts.append('<')  # ``@<bot:name>`` is a mention, no address.
            mention = True
        elif token.type == 'link_close' and mention:
            parts.append('>')
            mention = False
    text = _LEFT_OVER.sub(lambda at: at[2] or at[4], _SECRET_REQUEST.sub('', ''.join(parts)))
    return _KEPT.sub(lambda at: kept[int(at[1])] if int(at[1]) < len(kept) else at[0], text)


def shown_words(text):
    out, before = [], ('', '')
    for token in _parser().parse(text):
        if token.type in ('fence', 'code_block', 'html_block'):
            out.append(token.content + '\n')
        elif token.type == 'inline':
            words = _line(token.children)
            box = _TASK.match(words) if before == ('list_item_open', 'paragraph_open') else None
            out.append(words[box.end():] if box else words)
        elif token.type in ('td_open', 'th_open') and before[1] != 'tr_open':
            out.append(' | ')
        elif token.type in ('paragraph_close', 'heading_close', 'tr_close'):
            out.append('\n')
        before = before[1], token.type
    return ''.join(out)
