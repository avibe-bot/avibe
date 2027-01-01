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

#: How much goes into the first piece, the second, and every later one, and how much each has at least, in Chinese
#: characters. Through avibe.bot a piece takes 0.8 s to make and 0.05 s a character, and 0.18 s a character to say (measured
#: on test-app, 2026-12-31): each is ready before the one before it has ended. The first is waited for, so it is no longer
#: than it has to be.
_ROOM = ((10, 10), (22, 10), (50, 14))
#: The most in any piece: a sentence that is longer is cut, and one that is too short takes the next along up to this.
_MOST = 50
#: A letter of a word takes about a third of the time a Chinese character does; a figure or a capital is said by itself.
_LETTER = 0.35

_END = re.compile(r"(?:[。！？!?；;…]+|\.(?=\s|$))[\"'”’」』）)\]]*\s*")
_PAUSE = re.compile(r"[，、：]\s*|[,:]\s+")
_GAP = re.compile(r"\s+")
_CLOSED = re.compile(r"[。！？!?；;…，,、：:.][\"'”’」』）)\]]*$")


def _one(char: str) -> float:
    return 1 if ord(char) >= 0x2E80 or char.isdigit() or char.isupper() else _LETTER


def _width(text: str) -> float:
    return sum(map(_one, text))


def _fits(text: str) -> int:
    """How many characters of it one piece can hold."""
    room = _MOST
    for n, char in enumerate(text[:MAX_SPEECH_CHARS]):
        room -= _one(char)
        if room < 0:
            return n
    return min(len(text), MAX_SPEECH_CHARS)


#: A UUID, or a run without a hyphen: ``9am-5pm`` and ``claude-3-5-sonnet-20241022`` are names and times joined by one.
_ID = re.compile(r"(?<!\w)(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|\w{7,})(?!\w)", re.ASCII | re.IGNORECASE)


def _unless_id(token: re.Match[str]) -> str:
    """A hash or an id, ``c27d518f4bd2`` or ``msg_0065f3c8``, is no word: said, it is a dozen letters and figures. A name with
    a number in it, ``iPhone18Pro`` or ``rc49_after_rc50``, is one, ``1920x1080px`` a size, ``2h15min30s`` a time."""
    def is_id(part: str) -> bool:
        kinds = [char.isdigit() for char in part]
        turns = sum(a != b for a, b in zip(kinds, kinds[1:]))
        measure = re.match(r"\d+x\d|(\d+d)?(\d+h)?(\d+m(in)?)?(\d+m?s)?$", part)
        return len(part) >= 7 and not measure and (turns >= 3 or turns == 2 and bool(re.fullmatch(r"[0-9a-f]+", part)))

    return "" if token[0].count("-") == 4 or any(map(is_id, token[0].split("_"))) else token[0]


def _sayable(text: str) -> str:
    """Without pictures and arrows, which a voice names or stumbles over, and without ids."""
    text = _ID.sub(_unless_id, text)
    kept = (" " if ord(char) >= 0x2190 and unicodedata.category(char) in {"So", "Sk", "Sm", "Cf", "Mn"} else char for char in text)
    return " ".join("".join(kept).split())


def _sentences(block: str) -> Iterator[str]:
    """A heading or a list item without a full stop gets one, so that the voice pauses after it."""
    if not _CLOSED.search(block):
        block += "。" if any(ord(char) >= 0x2E80 for char in block) else "."
    at = 0
    for end in [*(match.end() for match in _END.finditer(block)), len(block)]:
        while at < end:
            # Too long for one piece: at the last comma that fits, else between two words, else in the middle of the run.
            fits = _fits(block[at:min(end, at + MAX_SPEECH_CHARS)])
            if at + fits < end:
                head = block[at:at + fits]
                fits = next((ends[-1] for each in (_PAUSE, _GAP) if (ends := [match.end() for match in each.finditer(head)])
                             and ends[-1] > fits // 3), fits)
            sentence = block[at:at + fits].strip()
            at += fits
            if any(char.isalnum() for char in sentence):
                yield sentence


def _with(held: str, more: str) -> str:
    return f"{held} {more}" if held and ord(held[-1]) < 0x2E80 else held + more


def pieces(text: str, *, streamed: bool = False) -> list[str]:
    """What is said, in the pieces it is asked for: whole sentences, together as many as the piece has room for. Only the
    first two may end at a comma, so that the first is heard soon and the second is there in time. A page that plays a piece
    while it is being made (``streamed``) waits for none, however long it is, so there they are whole sentences too."""
    out: list[str] = []
    held = ""
    for block in prose_blocks(text, whole=True):
        for rest in _sentences(_sayable(block)) if any(char.isalnum() for char in block) else ():
            while rest:
                comma = _PAUSE.search(rest) if len(out) < 2 and not streamed else None
                part, after = (rest[:comma.end()].strip(), rest[comma.end():].strip()) if comma else (rest, "")
                if any(char.isalnum() for char in part):
                    room, least = _ROOM[2 if streamed else min(len(out), 2)]
                    joined = _with(held, part)
                    if held and (_width(joined) > (room if _width(held) >= least else _MOST) or len(joined) > MAX_SPEECH_CHARS):
                        out.append(held)
                        held = ""
                        continue  # The same words again, by the measure of the next piece.
                    held = joined
                rest = after
    all_pieces = [*out, held] if held else out
    # So little that it is not worth two.
    return [_with(*all_pieces)] if len(all_pieces) == 2 and sum(map(_width, all_pieces)) <= _ROOM[1][0] else all_pieces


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
    from storage.agent_session_rows import bot_handle_for_session
    from storage.rooms import place

    person = place(conn, room).person
    handle = bot_handle_for_session(conn, person)
    return (bot_voice(conn, handle) if handle else None) or DEFAULT_BOT_VOICE


# Whether this Avibe offers it: the last answer of avibe.bot to this instance, kept over a restart.


def _said_path():
    return paths.get_state_dir() / "read-aloud.json"


def heard(instance_id: str, offered: bool) -> None:
    """avibe.bot has answered a report of this instance; a word that is missing is a no, and of a no nothing is kept."""
    if not instance_id:
        return
    if not offered or not _said(instance_id):
        try:
            if offered:
                write_atomic(_said_path(), json.dumps({"instance_id": instance_id}))
            else:
                _said_path().unlink(missing_ok=True)
        except OSError as error:
            logger.warning("Could not keep whether messages can be read aloud: %s", error)


def _said(instance_id: str | None) -> bool:
    try:
        said = json.loads(_said_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(instance_id) and isinstance(said, dict) and said.get("instance_id") == instance_id


def offers(config) -> bool:
    """Whether messages can be read aloud on this Avibe: it is joined to avibe.bot, which has a voice for it."""
    cloud = config.remote_access.vibe_cloud
    return cloud.is_runtime_paired() and _said(cloud.instance_id)
