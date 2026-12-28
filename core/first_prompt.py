"""Where a text is cut: for a title made of the first message, and for the first words a message is recalled by."""

from unicodedata import category, east_asian_width

FIRST_TITLE_LIMIT = 40
#: A message named to a partner by its number brings its first words: 15 characters, or 30 letters where they are narrow.
FIRST_WORDS_WIDTH = 30


def first_prompt_title(text: str, *, limit: int = FIRST_TITLE_LIMIT) -> str:
    """Prefer a word boundary unless it costs more than half the title budget."""
    prefix = text[:max(0, limit)]
    if not prefix or len(text) <= limit:
        return prefix
    if prefix[-1].isspace() or text[limit].isspace():
        return prefix.rstrip()
    words = prefix.rsplit(None, 1)
    # One early space before an unspaced sentence must not cost most of the title.
    if len(words) == 2 and len(words[0]) >= limit // 2:
        return words[0]

    # Unspaced scripts and long first words.
    return text[:_whole(text, limit)]


def _whole(text: str, end: int) -> int:
    """Back up over an emoji or an accented letter that ``end`` would split."""
    while end and (
        category(text[end]).startswith("M") or "\u200d" in text[end - 1:end + 1]
        or "\U0001f3fb" <= text[end] <= "\U0001f3ff"  # skin tone
        or "\U000e0020" <= text[end] <= "\U000e007f"  # flag tags
    ):
        end -= 1
    if end and "\U0001f1e6" <= text[end] <= "\U0001f1ff":  # Regional indicators pair from the left.
        start = end
        while start and "\U0001f1e6" <= text[start - 1] <= "\U0001f1ff":
            start -= 1
        end -= (end - start) % 2
    return end


def first_words(text) -> str:
    """The first line that has words, short, for a line of the system: ``"``, brackets and backslashes are replaced, what
    cannot be seen is left out. No word, letter or emoji is cut in half, and ``…`` says that there is more. '' if none."""
    lines = filter(None, map(_seen, str(text or "").splitlines()))
    line = next(lines, "")
    end, width = 0, 0
    # What has no width of its own, an accent or a joiner, is counted too: there may be any number of them.
    while end < min(len(line), 4 * FIRST_WORDS_WIDTH) and (width := width + _width(line[end])) <= FIRST_WORDS_WIDTH:
        end += 1
    if end < len(line):
        start = end
        while start and _in_a_word(line[start - 1]) and _in_a_word(line[start]):
            start -= 1
        end = _whole(line, start if start >= end // 2 else end)  # A long word has to be cut, or little would be left.
    short = line[:end].rstrip()
    more = "…" if short and (len(short) < len(line) or next(lines, "")) else ""
    return short.translate(str.maketrans({'"': "'", "[": "(", "]": ")", "\\": "/"})) + more


def _seen(line: str) -> str:
    """What can be seen of a line, a little more than is ever shown of it. '' when that is nothing."""
    line = "".join(c for c in line.lstrip()[:20 * FIRST_WORDS_WIDTH] if c in "\u200c\u200d" or category(c) not in ("Cc", "Cf", "Zl", "Zp"))
    return line.strip().strip("\u200c\u200d") if any(_width(c) and not c.isspace() for c in line) else ""


def _width(letter: str) -> int:
    return 0 if category(letter)[0] == "M" or letter in "\u200c\u200d" else 2 if east_asian_width(letter) in "WF" else 1


def _in_a_word(letter: str) -> bool:
    return not letter.isspace() and _width(letter) < 2
