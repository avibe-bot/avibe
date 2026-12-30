"""The voices a Bot can speak with when its answers are read aloud.

A voice belongs to the Bot, not to the device that plays it. Its record stores one only once somebody has chosen;
until then the default is in force, so a later default reaches every Bot nobody has touched.
``ui/src/lib/botVoices.ts`` shows the same voices (``tests/test_bots.py`` compares the two).
"""

from __future__ import annotations

from typing import Any, Mapping

#: Id at the provider, and what it is called in English and like: for the CLI's help, in the order the page shows
#: them. In Chinese they are 龙安欢, 龙安灵心, 龙安风悦 and 许南川.
BOT_VOICES: Mapping[str, str] = {
    "longanhuan_v3.1": "Huan: female, cheerful",
    "longanlingxin_v3.1": "Lingxin: female, gentle",
    "longanfengyue_v3.1": "Fengyue: female, even and natural",
    "xunanchuan_v3.1": "Nanchuan: male, warm and deep",
}
DEFAULT_BOT_VOICE = "longanlingxin_v3.1"


def voice_in_force(chosen: Any) -> str:
    """The voice a Bot speaks with: the one chosen, or the default for none and for one this version does not know."""
    return chosen if isinstance(chosen, str) and chosen in BOT_VOICES else DEFAULT_BOT_VOICE
