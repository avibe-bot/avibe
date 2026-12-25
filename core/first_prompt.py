"""Shared boundary for titles derived from the first message, not explicit names."""

from unicodedata import category

FIRST_TITLE_LIMIT = 40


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

    # Unspaced scripts and long first words: back up over a split emoji or accent.
    end = limit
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
    return text[:end]
