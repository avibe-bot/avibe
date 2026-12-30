"""A message read aloud from beginning to end, because somebody pressed 「念出来」 on it.

The page names a message, never words: what is spoken is what the message says, cut into pieces here, and the page asks
for one piece while the one before it plays. avibe.bot says in the answer to the regular report whether this Avibe offers
it at all (``heard``); until it does, nothing offers it and nothing is read.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from typing import Any, Iterator

from sqlalchemy.engine import Connection

from config import paths
from config.atomic_io import write_atomic
from core.handlers.device_voice import MAX_SPEECH_CHARS, prose_blocks

logger = logging.getLogger(__name__)

#: What the cloud is told the speech is for: reading has a share of the month's limit, the voice box keeps the rest.
SPEECH_USE = "read-aloud"

#: How much goes into the first piece, the second, and every later one, in Chinese characters. A piece takes about 0.6 s
#: and 0.04 s a character to make, and 0.18 s a character to say (measured 2026-12-30): so the first is short, for it is
#: waited for, and each is ready before the one before it has ended.
_ROOM = (12, 30, 50)
#: Said before the next one could be there: such a piece takes the sentence after it along.
_SHORT = 7
#: A letter of an alphabet takes about a third of the time a Chinese character does.
_LETTER = 0.35

_END = re.compile(r"(?:[。！？!?；;…]+|\.(?=\s|$))[\"'”’」』）)\]]*\s*")
_PAUSE = re.compile(r"[，、：]\s*|[,:]\s+")
_GAP = re.compile(r"\s+")
_CLOSED = re.compile(r"[。！？!?；;…，,、：:.][\"'”’」』）)\]]*$")


def _width(text: str) -> float:
    return sum(1 if ord(char) >= 0x2E80 else _LETTER for char in text)


def _sayable(text: str) -> str:
    """Without pictures and arrows, which a voice names or stumbles over."""
    kept = (" " if ord(char) >= 0x2190 and unicodedata.category(char) in {"So", "Sk", "Sm", "Cf", "Mn"} else char for char in text)
    return " ".join("".join(kept).split())


def _sentences(block: str) -> Iterator[str]:
    """A heading or a list item without a full stop gets one, so that the voice pauses after it."""
    if not _CLOSED.search(block):
        block += "。" if any(ord(char) >= 0x2E80 for char in block) else "."
    start = 0
    for end in [*(match.end() for match in _END.finditer(block)), len(block)]:
        sentence = block[start:end].strip()
        start = end
        # Too long for one piece: at the last comma that fits, else between two words, else in the middle of the run.
        while _width(sentence) > _ROOM[-1] or len(sentence) > MAX_SPEECH_CHARS:
            fits = next((n for n in range(len(sentence), 0, -1) if n <= MAX_SPEECH_CHARS and _width(sentence[:n]) <= _ROOM[-1]), 1)
            cut = next((max(ends) for each in (_PAUSE, _GAP) if (ends := [match.end() for match in each.finditer(sentence, 0, fits)])
                        and max(ends) > fits // 3), fits)
            yield sentence[:cut].strip()
            sentence = sentence[cut:].strip()
        if any(char.isalnum() for char in sentence):
            yield sentence


def pieces(text: str) -> list[str]:
    """What is said, in the pieces it is asked for: whole sentences, together as many as the piece has room for."""
    out: list[str] = []
    held = ""
    for block in prose_blocks(text, whole=True):
        for sentence in _sentences(_sayable(block)) if any(char.isalnum() for char in block) else ():
            room = _ROOM[min(len(out), len(_ROOM) - 1)]
            joined = f"{held} {sentence}".strip() if held and not (ord(held[-1]) >= 0x2E80) else held + sentence
            full = _width(joined) > (room if _width(held) >= _SHORT else _ROOM[-1]) or len(joined) > MAX_SPEECH_CHARS
            if held and full:
                out.append(held)
                held = sentence
            else:
                held = joined
    return [*out, held] if held else out


def words_of(conn: Connection, text: str, *, authorization_context: Any = None, language: str | None = None) -> str:
    """The message's Markdown with names in place of the marks that point at a partner, a chat or somebody's address."""
    from core.citations import without_citation_markers
    from core.mention_resolution import render_plain_mentions_in_conn
    from core.reply_enhancer import strip_silent_blocks

    def name(match: re.Match[str]) -> str:
        said = render_plain_mentions_in_conn(conn, match[0], authorization_context=authorization_context, language=language)
        # What this reader has no name for is not said: an id is no word.
        return "" if said == match[0] else said.lstrip("@#")

    return re.sub(r"[@#]<[^<>\n]+>|#(?:ses|top)[A-Za-z0-9_-]{4,64}", name, without_citation_markers(strip_silent_blocks(text)))


def voice_in_room(conn: Connection, room: str) -> str:
    """The voice of the partner who speaks here, in its topics too; in any other chat the default."""
    from core.bot_voices import DEFAULT_BOT_VOICE
    from core.bots import bot_voice
    from storage.agent_session_rows import BOT_SESSION_ID_PREFIX, is_bot_session_id
    from storage.rooms import place

    person = place(conn, room).person
    return (bot_voice(conn, person.removeprefix(BOT_SESSION_ID_PREFIX)) if is_bot_session_id(person) else None) or DEFAULT_BOT_VOICE


# Whether this Avibe offers it: the last answer of avibe.bot to this instance, kept over a restart.


def _said_path():
    return paths.get_state_dir() / "read-aloud.json"


def heard(instance_id: str, offered: bool) -> None:
    """avibe.bot has answered a report of this instance; a word that is missing is a no."""
    if instance_id and offered != _said(instance_id):
        try:
            write_atomic(_said_path(), json.dumps({"instance_id": instance_id, "offered": offered}))
        except OSError as error:
            logger.warning("Could not keep whether messages can be read aloud: %s", error)


def _said(instance_id: str | None) -> bool:
    try:
        said = json.loads(_said_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(instance_id) and isinstance(said, dict) and said.get("instance_id") == instance_id and said.get("offered") is True


def offers(config) -> bool:
    """Whether messages can be read aloud on this Avibe: avibe.bot has a voice for it, and its owner has not switched voice
    off. That one switch is about both ways, what is said to it and what it says."""
    return config.audio_asr.enabled and _said(config.remote_access.vibe_cloud.instance_id)
