"""Which emojis can be put on a message: any one the avatar picker has, but no flag, which some systems spell in letters.

``vibe/data/reaction_emojis.json`` is the one list. The server reads it here, and the page is built with it
(``ui/scripts/emojiCatalog.ts``, ``ui/src/lib/atHand.ts``), so the two cannot differ. It was taken from Emojibase, its groups up to Emoji 15.1: a
newer one is not yet on every phone, and stands there as an empty box.
"""
from __future__ import annotations

from importlib import resources
import json

_LIST = json.loads(resources.files("vibe").joinpath("data", "reaction_emojis.json").read_text(encoding="utf-8"))
#: The ones in the menu of somebody who has used none yet.
AT_HAND = tuple(_LIST["at_hand"])
#: It says "seen", and the page puts it there by itself.
EYES = "👀"

#: A skin tone and the mark that asks for a picture change nothing about which emoji is meant.
_IGNORED = {0xFE0F: None, **{tone: None for tone in range(0x1F3FB, 0x1F400)}}


def _bare(emoji: str) -> str:
    return emoji.strip().translate(_IGNORED)


_KNOWN = {_bare(emoji): emoji for group in _LIST["emojis"].values() for emoji in group.split()}


def known(emoji: object) -> str | None:
    """The emoji as the list writes it, or None."""
    return _KNOWN.get(_bare(emoji)) if isinstance(emoji, str) else None
