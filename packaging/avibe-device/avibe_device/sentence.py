"""Shared completion rule for projected and received speech, without rewriting it."""
from __future__ import annotations


def is_complete_sentence(text: object) -> bool:
    """Accept punctuation followed only by closing quotes retained by the splitter."""
    if not isinstance(text, str):
        return False
    ending = text.rstrip().rstrip('"”’」』')
    return bool(ending) and ending[-1] in "。！？.!?"
